"""State persistence, capacity/budget, schedule pressure, snapshot, reconcile, and screen mixin for ExecutionService."""

from __future__ import annotations

import copy
import json
import logging
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple
from uuid import uuid4

from se_contracts.hashing import stable_json_sha256
from se_contracts.integration import (
    INTEGRATION_OWNER_EXECUTION,
    IntegrationSnapshot,
    TOTAL_INTEGRATION_EVENTS,
)
from se_contracts.protocol import IntegrationError
from se_contracts.schemas import OrchestratorError, ProjectState, TaskKind, TaskStatus

from .capacity import build_station_board
from .integ_runtime import plan_extension_added_groups
from .remote import ROUTES
from .rework import active_freezes, downstream
from .schedule_pressure import validate_available_hours
from ._service_helpers import (
    MUTABLE_PROJECT_STATES,
    _feedback_list,
    _roster_is_live,
    blockers,
    group_disciplines,
    human_review,
    progress,
    require,
)
from ._service_prompts import INTERFACE_VERSION, _svc

logger = logging.getLogger("execution_plane.service")


def _pause_projection(plan: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Normalized pause/authorization meta shared by light and full snapshots."""
    source = plan if isinstance(plan, dict) else {}
    raw_reason = source.get("pause_reason")
    pause_reason = str(raw_reason) if raw_reason not in (None, "") else None
    return {
        "paused": bool(source.get("paused_by_orchestrator")),
        "pause_reason": pause_reason,
        "paused_by_cancel_inflight": bool(source.get("paused_by_cancel_inflight")),
        "authorization_revoked": bool(source.get("revoked")),
    }


def _compact_plan_usage_stub(plan: Dict[str, Any]) -> Dict[str, Any]:
    """Keep only capacity/station-board relevant fields from another project's plan."""
    dispatched_stub: Dict[str, Any] = {}
    for gid, group in (plan.get("dispatched") or {}).items():
        if not isinstance(group, dict):
            continue
        if group.get("abandoned"):
            dispatched_stub[gid] = {"abandoned": True, "items": {}}
            continue
        items_stub: Dict[str, Any] = {}
        for tid, item in (group.get("items") or {}).items():
            if not isinstance(item, dict):
                continue
            state = item.get("state")
            if state not in ("EXECUTING", "PENDING_GOD"):
                continue
            entry: Dict[str, Any] = {"state": state, "discipline": item.get("discipline")}
            if state == "EXECUTING":
                claim = item.get("claim")
                if isinstance(claim, dict) and claim.get("expires_at") is not None:
                    entry["claim"] = {"expires_at": claim["expires_at"]}
            elif item.get("pending_since") is not None:
                entry["pending_since"] = item["pending_since"]
            items_stub[tid] = entry
        if items_stub:
            dispatched_stub[gid] = {"items": items_stub}
    return {"dispatched": dispatched_stub}


_LIGHT_WEIGHT_EVIDENCE_STR_MAX = 700
_LIGHT_WEIGHT_REQUIREMENT_DEFECT_LIMIT = 5
_LIGHT_WEIGHT_CROSS_SCOPE_LIMIT = 10
_LIGHT_WEIGHT_EVIDENCE_FIELDS = (
    "task_id", "group_id", "ac_id", "defect_type", "failure_category",
    "evidence", "requirement_quote", "fix_hint", "failing_symbol_or_path",
    "suspect_upstream_task_id", "owner_group_id", "failing_path",
)


def _compact_light_evidence_entry(entry: Any) -> Optional[Dict[str, Any]]:
    """保留需求缺陷/跨写域 finding 的关键字段，截断长文本，不恢复全量重对象。"""
    if not isinstance(entry, dict):
        return None
    nested = entry.get("finding") if isinstance(entry.get("finding"), dict) else None
    sources = (entry, nested) if nested is not None else (entry,)
    out: Dict[str, Any] = {}
    for src in sources:
        if not isinstance(src, dict):
            continue
        for key in _LIGHT_WEIGHT_EVIDENCE_FIELDS:
            if key in out:
                continue
            val = src.get(key)
            if val is None or isinstance(val, (dict, list)):
                continue
            text = str(val).strip()
            if text:
                out[key] = text[:_LIGHT_WEIGHT_EVIDENCE_STR_MAX]
    return out or None


def _compact_light_failure_evidence(
    ev: Any, payload: Any = None
) -> Dict[str, Any]:
    """轻量投影保留精简后的 requirement_defects[:5] 与 cross_scope_upstream_findings[:10]。"""
    out: Dict[str, Any] = {}
    if isinstance(ev, dict) and isinstance(ev.get("findings"), list):
        out["findings"] = [None] * len(ev["findings"])

    def _collect(key: str, limit: int) -> List[Dict[str, Any]]:
        collected: List[Dict[str, Any]] = []
        seen: set[str] = set()
        for src in (ev, payload):
            if not isinstance(src, dict):
                continue
            raw = src.get(key)
            if not isinstance(raw, list):
                continue
            for item in raw:
                if len(collected) >= limit:
                    return collected
                compact = _compact_light_evidence_entry(item)
                if compact is None:
                    continue
                marker = json.dumps(compact, ensure_ascii=False, sort_keys=True)
                if marker in seen:
                    continue
                seen.add(marker)
                collected.append(compact)
        return collected

    req_defects = _collect(
        "requirement_defects", _LIGHT_WEIGHT_REQUIREMENT_DEFECT_LIMIT
    )
    if req_defects:
        out["requirement_defects"] = req_defects
    cross_scope = _collect(
        "cross_scope_upstream_findings", _LIGHT_WEIGHT_CROSS_SCOPE_LIMIT
    )
    if cross_scope:
        out["cross_scope_upstream_findings"] = cross_scope
    return out


class _ServiceStateMixin:
    """SQLite plan persistence, budget/capacity/pressure, snapshot, reconcile, and screen readouts."""

    @staticmethod
    def _load(db, key):
        row = db.execute(
            "SELECT state FROM execution_plans WHERE project_id=? AND spec_version=?", key
        ).fetchone()
        return json.loads(row[0]) if row else None

    @staticmethod
    def _legacy(db, key):
        row = db.execute(
            "SELECT state FROM execution_groups WHERE project_id=? AND spec_version=?", key
        ).fetchone()
        return json.loads(row[0]) if row else None

    def _save(self, db, key, plan):
        db.execute(
            "INSERT INTO execution_plans VALUES (?,?,?) ON CONFLICT(project_id,spec_version) DO UPDATE SET state=excluded.state",
            (*key, json.dumps(plan, ensure_ascii=False)),
        )
        cache = getattr(self, "_plan_usage_cache", None)
        if cache is not None:
            cache.pop(key, None)
        gens = getattr(self, "_save_gens", None)
        if gens is None:
            gens = {}
            self._save_gens = gens
        gens[key] = gens.get(key, 0) + 1

    def _other_plan_usage_stubs(self, db, current_key) -> List[Dict[str, Any]]:
        """Load compact capacity-only stubs for other projects, cached by event signature."""
        cache = getattr(self, "_plan_usage_cache", None)
        if cache is None:
            cache = {}
            self._plan_usage_cache = cache
        rows = db.execute("SELECT project_id, spec_version FROM execution_plans").fetchall()
        stubs: List[Dict[str, Any]] = []
        live_keys = set()
        for pid, spec in rows:
            other_key = (pid, spec)
            if other_key == current_key:
                continue
            live_keys.add(other_key)
            ev_row = db.execute(
                "SELECT COALESCE(MAX(seq), 0), COUNT(*) FROM execution_events "
                "WHERE project_id=? AND spec_version=?",
                other_key,
            ).fetchone()
            ev_sig = (int(ev_row[0] or 0), int(ev_row[1] or 0))
            cached = cache.get(other_key)
            if cached is not None and cached[0] == ev_sig:
                stubs.append(cached[1])
                continue
            state_row = db.execute(
                "SELECT state FROM execution_plans WHERE project_id=? AND spec_version=?",
                other_key,
            ).fetchone()
            if not state_row or not state_row[0]:
                continue
            try:
                other = json.loads(state_row[0])
            except ValueError:
                continue
            if not isinstance(other, dict) or not isinstance(other.get("dispatched"), dict):
                continue
            stub = _compact_plan_usage_stub(other)
            cache[other_key] = (ev_sig, stub)
            stubs.append(stub)
        for stale_key in [k for k in cache if k != current_key and k not in live_keys]:
            cache.pop(stale_key, None)
        return stubs

    def _draft(self, session, bundle, plan=None):
        published = (plan or {}).get("published_plan")
        if published is not None:
            _svc().adopt_published_plan_graph(session, published)
            groups = copy.deepcopy(published["groups"])
            owners = {tid: gid for gid, entry in groups.items() for tid in entry["task_ids"]}
            for gid, entry in groups.items():
                entry["external_tasks"] = sorted({dep for tid in entry["task_ids"]
                                                   for dep in published["task_edges"][tid] if dep not in owners})
                entry.setdefault("sample_rates", {})
                entry.setdefault("sample_seed", 0)
            return {"groups": groups, "task_edges": published["task_edges"],
                    "graph_sha256": published["plan_sha256"], "revision_seq": published["plan_version"],
                    "template": None, "demo": False, "overlays": {"task": [], "group": []},
                    "max_items": 60}
        template = self._template(session)
        draft = _svc().build_execution_plan(session, bundle, template=template, overlays=(plan or {}).get("overlays"),
                                     grouping_projection=(plan or {}).get("grouping_projection"))
        if (plan and draft.get("legacy_sha256") == plan["graph_sha256"]
                and plan.get("template") in (None, draft["template"])):
            draft["graph_sha256"] = plan["graph_sha256"]
        if plan and plan["graph_sha256"] != draft["graph_sha256"]:
            # 纯增组扩展（如新增 TG-INTEG-RUNTIME 联调组）：既有组条目与任务边
            # 逐项不变时采用新计划，已派发/已合入组原样保留，不冻结整条链；
            # 任何对既有面的改动仍走「任务图已变化」拒绝路径。采用只改内存
            # 中的 plan，下一次命令落盘时持久化（snapshot 只读不落盘）。
            added = plan_extension_added_groups(plan, draft)
            if added:
                plan.setdefault("extensions", []).append({
                    "added_groups": added,
                    "from_graph_sha256": plan["graph_sha256"],
                    "to_graph_sha256": draft["graph_sha256"],
                })
                plan.update(
                    groups=draft["groups"], task_edges=draft["task_edges"],
                    template=draft["template"], graph_sha256=draft["graph_sha256"],
                    revision_seq=int(plan.get("revision_seq") or 1) + 1,
                )
        return draft

    def _template(self, session):
        template = self.templates.get((session.project_id, session.spec_version))
        if template is None and session.project_id in self.template_projects:
            raise OrchestratorError("ERR_EXEC_CONFIG", f"{session.project_id} {session.spec_version} 没有明确授权的执行模板。")
        return template

    def preflight_template(self, bundle, graph):
        if graph.project_id in self.template_projects:
            prospective = SimpleNamespace(project_id=graph.project_id, spec_version=graph.spec_version,
                                          tasks={task.task_id: task for task in graph.tasks})
            self._draft(prospective, bundle)

    @staticmethod
    def _usage_totals(db, key):
        """Persisted (calls_used, cost_used, calls_cap, cost_cap) for a project/spec.

        Caps sum the per-authorization E1 budget slices registered for this
        project/spec; ``None`` cap means no authorization slice was ever
        registered (local dispatch), so the session/config cap governs.
        """
        row = db.execute(
            "SELECT COALESCE(SUM(calls_used),0), COALESCE(SUM(cost_used),0),"
            " SUM(calls_cap), SUM(cost_cap) FROM execution_usage"
            " WHERE project_id=? AND spec_version=?",
            key,
        ).fetchone()
        return int(row[0]), float(row[1]), row[2], row[3]

    def _register_authorization_budget(self, db, key, authorization_id, budget_slice):
        """Persist an E1 budget slice against its authorization (idempotent).

        Called inside the caller's transaction when a group_dispatched grant
        is accepted, so the cap survives session/service rebuilds instead of
        falling back to the standalone default (2000 calls).
        """
        if not isinstance(budget_slice, dict) or not authorization_id:
            return None
        calls_cap = budget_slice.get("calls_cap")
        cost_cap = budget_slice.get("cost_cap")
        calls_cap = int(calls_cap) if type(calls_cap) is int and calls_cap > 0 else None
        cost_cap = float(cost_cap) if isinstance(cost_cap, (int, float)) and cost_cap > 0 else None
        if calls_cap is None and cost_cap is None:
            return None
        db.execute(
            "INSERT INTO execution_usage(project_id,spec_version,authorization_id,"
            "calls_used,cost_used,calls_cap,cost_cap,updated_at) VALUES (?,?,?,0,0,?,?,?)"
            " ON CONFLICT(project_id,spec_version,authorization_id) DO UPDATE SET"
            " calls_cap=excluded.calls_cap, cost_cap=excluded.cost_cap,"
            " updated_at=excluded.updated_at",
            (*key, str(authorization_id), calls_cap, cost_cap, time.time()),
        )
        return {"calls_cap": calls_cap, "cost_cap": cost_cap,
                "per_attempt_call_cap": budget_slice.get("per_attempt_call_cap")}

    def _effective_budget_session(self, db, session):
        """Session copy whose budget reflects persisted usage + authorized caps.

        Used = max(in-memory session, persisted): record_usage updates both,
        so max avoids double counting while a rebuilt session (used=0, cap
        back to the 2000 default) still sees the persisted totals and the
        tighter E1 slice cap.
        """
        key = (session.project_id, session.spec_version)
        calls_used, cost_used, calls_cap, cost_cap = self._usage_totals(db, key)
        budget = session.budget
        update = {
            "calls_used": max(int(budget.calls_used), calls_used),
            "cost_used": max(float(budget.cost_used), cost_used),
        }
        if calls_cap:
            update["calls_cap"] = min(int(budget.calls_cap), int(calls_cap)) \
                if budget.calls_cap > 0 else int(calls_cap)
        if cost_cap:
            update["cost_cap"] = min(float(budget.cost_cap), float(cost_cap)) \
                if budget.cost_cap > 0 else float(cost_cap)
        if all(getattr(budget, name) == value for name, value in update.items()):
            return session
        return session.model_copy(update={"budget": budget.model_copy(update=update)})

    def _capacity(self, db, session, current, *, other_plans=None):
        if db is None:
            # Direct callers (tests / in-memory paths) may pass no
            # connection; open our own so persisted usage/leases count.
            with closing(self._connect()) as own_db:
                return self._capacity(own_db, session, current, other_plans=other_plans)
        with self._budget_lock:
            # 有效租约是执行层全局容量：汇总 DB 中全部计划（其他项目、
            # 其他规格）的未过期 claim，不再依赖 workspace_mgr 是否存在
            # （独立服务 workspace_mgr=None 时旧逻辑漏算其他项目）。
            # 当前计划用内存版（可能尚未落盘），其余用紧凑缓存 stub（避免反复解析大 JSON）。
            plans = [current] if current else []
            if other_plans is None:
                other_plans = self._other_plan_usage_stubs(db, (session.project_id, session.spec_version))
            plans.extend(other_plans)
            effective = self._effective_budget_session(db, session)
            result = _svc().capacity_snapshot(plans, effective, self.guard, self.capacity_limits, time.time(),
                                       current=current, template=self.templates.get((session.project_id, session.spec_version)))
            result["mock_submissions"] = (current or {}).get("mock_submissions", 0)
            return result

    def _report_capacity(self, db, key, plan, capacity, group=None, session=None):
        signature = stable_json_sha256([_svc().capacity_signature(capacity), capacity["mock_submissions"]])
        sent = False
        if plan.get("reported_capacity_sha256") != signature:
            plan["reported_capacity_sha256"] = signature
            self._emit(db, key, group, "exec_status", capacity)
            sent = True
        # 每条 command 后（本函数是 command/replan/total/sync 的共同尾巴）
        # 检查调度压力：estimated > available 才自动发 E12 压力报告。
        # 容量签名未变也要检查（工时口径与容量口径独立）；压力报告发出
        # 时返回 True，让调用方落盘 plan 里的节流状态。
        if session is not None and self._maybe_emit_schedule_pressure(
            db, key, session, plan, trigger="command", capacity=capacity
        ):
            sent = True
        return sent

    def _resolve_available_hours(self, explicit):
        """Available-hours resolution: explicit argument > service config.

        An invalid *explicit* value raises ``ValueError`` (operator input
        must be surfaced, e.g. HTTP 400).  An invalid *configured* value
        (only possible if the attribute was mutated after construction,
        which validates) is treated as unconfigured: legacy report only.
        Returns ``None`` when no availability is configured at all.
        """
        if explicit is not None:
            return validate_available_hours(explicit)
        configured = getattr(self, "schedule_available_hours", None)
        if configured is None:
            return None
        try:
            return validate_available_hours(configured)
        except ValueError:
            logger.warning("schedule_available_hours 配置非法，按未配置处理: %r", configured)
            return None

    def _pressure_last_sent(self, key, plan):
        """Latest throttle record from memory and/or the persisted plan."""
        with self._schedule_pressure_lock:
            memory = self._schedule_pressure_sent.get(key)
        persisted = (plan or {}).get("schedule_pressure_report")
        candidates = [
            record for record in (memory, persisted)
            if isinstance(record, dict) and isinstance(record.get("signature"), str)
            and isinstance(record.get("sent_at"), (int, float))
        ]
        return max(candidates, key=lambda record: record["sent_at"]) if candidates else None

    def _pressure_suppressed(self, key, plan, signature, *, force=False, now=None):
        """Same-signature throttle: 1h normally, 60s even under ``force``."""
        last = self._pressure_last_sent(key, plan)
        if not last or last["signature"] != signature:
            return False
        window = (
            _svc().SCHEDULE_PRESSURE_FORCE_DEDUP_SECONDS if force
            else _svc().SCHEDULE_PRESSURE_THROTTLE_SECONDS
        )
        return (time.time() if now is None else now) - float(last["sent_at"]) < window

    def _record_pressure_sent(self, key, plan, signature, trigger):
        record = {"signature": signature, "sent_at": time.time(), "trigger": trigger}
        with self._schedule_pressure_lock:
            self._schedule_pressure_sent[key] = record
        if isinstance(plan, dict):
            # 落盘副本：随调用方既有的 plan 保存一起持久化（command 尾巴 /
            # emit_status_report 内显式 _save）；内存副本保证本进程内即使
            # 某条路径没落盘也不会重复发送。
            plan["schedule_pressure_report"] = dict(record)

    def _status_report_base(self, db, session, plan, capacity=None):
        return {
            "project_id": session.project_id,
            "spec_version": session.spec_version,
            "reported_at": _svc().utc_now_iso(),
            "capacity": capacity if capacity is not None else self._capacity(db, session, plan),
            "paused": bool((plan or {}).get("paused_by_orchestrator")),
            "active_freezes": len(list(active_freezes(plan))) if plan else 0,
        }

    def _maybe_emit_schedule_pressure(self, db, key, session, plan, *, trigger,
                                      capacity=None, note=None):
        """Auto-trigger: emit an E12 pressure report iff estimated > available.

        Never raises: a pressure-report failure must not break the command
        / warning flow that triggered the check.  Returns True iff a
        report was emitted.
        """
        try:
            available = self._resolve_available_hours(None)
            if available is None:
                return False
            pressure = _svc().build_schedule_pressure(
                session, plan, available,
                note=note if note is not None else f"auto:{trigger}",
            )
            if pressure["estimated_remaining_hours"] <= pressure["available_hours"]:
                return False
            signature = _svc().schedule_pressure_signature(pressure)
            if self._pressure_suppressed(key, plan, signature):
                return False
            report = {**self._status_report_base(db, session, plan, capacity), **pressure}
            self._emit(db, key, None, "execution_status_report", report,
                       source="execution", actor="execution")
            self._record_pressure_sent(key, plan, signature, trigger)
            return True
        except Exception:
            logger.exception("E12 调度压力自动报告失败（trigger=%s），已忽略", trigger)
            return False

    @staticmethod
    def _active(plan):
        return {
            gid: group["delivery"] for gid, group in plan["dispatched"].items()
            if group["delivery"] and group["delivery"]["status"] == "MILESTONE_ACTIVE"
        }

    def _confirmed_active(self, session, plan):
        active = self._active(plan)
        if not active:
            return active
        if self.integration_owner == INTEGRATION_OWNER_EXECUTION:
            # Downstream unlock follows the total-project baseline: a group
            # counts as active only while the total merger reports it MERGED
            # (DIRTY / superseded packages drop out until re-verified).
            merger = self._get_total_merger()
            if merger is None:
                # Merger module not delivered yet: fall back to the delivery
                # projection so pre-integration flows keep working.  This is
                # explicit in snapshot.integration.available=False.
                return active
            try:
                merged = merger.merged_groups(session.project_id, session.spec_version)
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning("total merger merged_groups failed: %s", exc)
                return {}
            return {gid: receipt for gid, receipt in active.items() if gid in set(merged or ())}
        if self.remote_role(session) == "execution":
            return {gid: receipt for gid, receipt in active.items() if receipt.get("remote_activation_event")}
        if self.workspace_mgr is None:
            return {}
        git = self.workspace_mgr.git_for(session.project_id)
        if not (git.repo_dir / ".git").is_dir():
            return {}
        return {
            gid: receipt for gid, receipt in active.items()
            if (not self.e8_check_config or (receipt.get("production_evidence_required") and receipt.get("e8_evidence")))
            and git._run_git(["merge-base", "--is-ancestor", receipt["candidate_commit"], "refs/heads/main"])[0]
        }

    def _sync_bootstrap_tech(self, session, plan, bundle=None):
        """Owner=execution: BOOTSTRAP merged into total project satisfies TECH-001.

        Legacy flow relied on orchestrator activate writing TECH-001
        SUCCEEDED+last_commit into session; total-merger mode has no such
        write-back, so derive it from the total baseline (scheme §11.1:
        downstream unlock/completion look at total merger, not session).
        """
        if self.integration_owner != INTEGRATION_OWNER_EXECUTION or not plan:
            return
        tech = session.tasks.get("TECH-001")
        if tech is None or (tech.state == TaskStatus.SUCCEEDED and tech.last_commit
                            and session.state_events):
            return
        groups = plan.get("groups", {})
        dispatched = plan.get("dispatched", {})
        boot_ids = [gid for gid, e in groups.items() if e.get("group_kind") == "bootstrap"]
        merged = set()
        merger = self._get_total_merger()
        if merger is not None:
            try:
                merged = set(merger.merged_groups(session.project_id, session.spec_version) or ())
            except Exception:
                merged = set()
        active_boot = [gid for gid in boot_ids if gid in merged or
                       ((dispatched.get(gid) or {}).get("delivery") or {}).get("status") == "MILESTONE_ACTIVE"]
        if not active_boot:
            return
        # Stable bootstrap commit (not current head): group baselines embed
        # tech.last_commit, so it must not drift as later groups merge.
        commit = ((dispatched.get(active_boot[0]) or {}).get("delivery") or {}).get("candidate_commit")
        if not commit and merger is not None:
            try:
                proj = merger.snapshot_projection(session.project_id, session.spec_version)
                for entry in ((proj.get("final_delivery") or {}).get("package_receipts") or []):
                    if entry.get("group_id") == active_boot[0]:
                        commit = entry.get("candidate_commit")
            except Exception:
                commit = None
        tech.state = TaskStatus.SUCCEEDED
        if commit:
            tech.last_commit = commit
        if not session.state_events and bundle is not None:
            try:
                from se_contracts.contracts_builder import build_state_events_contract
                session.state_events, _ = build_state_events_contract(bundle)
            except Exception as exc:
                logger.warning("Failed to rebuild state_events contract [project=%s]: %s", session.project_id, exc)

    @staticmethod
    def _events(db, key, since, limit=100):
        return [
            {"seq": seq, **json.loads(event)}
            for seq, event in db.execute(
                "SELECT seq, event FROM execution_events WHERE project_id=? AND spec_version=? "
                "AND seq>? ORDER BY seq LIMIT ?", (*key, since, limit)
            )
        ]

    def read_events(self, session, since):
        with closing(self._connect()) as db:
            return self._events(db, (session.project_id, session.spec_version), since)

    def pending_release_rework(self, session):
        if not self.database.exists():
            return None
        with closing(self._connect()) as db:
            plan = self._load(db, (session.project_id, session.spec_version))
        rework = (plan or {}).get("release_rework")
        if rework and not any(gate.gate_id == "G4" and gate.payload.get("execution_rework_id") == rework["rework_id"]
                              for gate in session.gate_decisions):
            return rework
        return None

    def reject_release(self, session, rejected, actor, note, payload, *, scoped=False,
                       integration_generation=None):
        if not self.database.exists():
            return None
        key = (session.project_id, session.spec_version)
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            plan = self._load(db, key)
            if not plan:
                return None
            direct, affected, rebuild_all, source_ids, reset = _svc().release_rework(
                plan, session, rejected, scoped=scoped)
            if not affected:
                return None
            rework = {"rework_id": str(uuid4()), "task_ids": sorted(reset), "source_ids": sorted(source_ids),
                      "affected_groups": sorted(affected), "payload": payload, "decided_at": _svc().utc_now_iso(),
                      "decided_by": actor, "note": note}
            generation = (integration_generation if type(integration_generation) is int
                          else int(plan.get("rework_generation") or 0) + 1)
            rework["rework_generation"] = generation
            for gid in sorted(affected & plan["dispatched"].keys()):
                self._reopen_release_group(db, key, plan["dispatched"][gid], None if gid in rebuild_all else direct, rework)
            self._emit(db, key, None, "project_release_rework", rework, "orchestrator", actor)
            plan["release_rework"] = rework
            # Bind the rework to the release gate (item 6): the plan-side
            # generation mirrors the merger bump flushed after commit, so
            # a same-head QA-FINAL from before the rework cannot release.
            plan["rework_generation"] = generation
            self._save(db, key, plan)
        if integration_generation is None:
            self._queue_total_rework_invalidation(
                key, note or "封版退回返工", rework_id=rework["rework_id"])
            self._flush_total_rework_invalidations()
        return rework

    def _reopen_release_group(self, db, key, group, direct, rework):
        affected = set(group["items"]) if direct is None else set(group["items"]) & direct
        children = {tid: item["downstream_intra"] for tid, item in group["items"].items()}
        affected |= set().union(*(downstream(tid, children) for tid in affected))
        delivery = group["delivery"]
        if delivery and delivery["status"] == "MILESTONE_ACTIVE":
            group.setdefault("revoked_deliveries", []).append({**delivery, "revoked_at": rework["decided_at"],
                                                                "rework_id": rework["rework_id"]})
        self._invalidate_candidate(db, key, group)
        group.update(delivery=None, pending_review=None, upstream={})
        group["package_revision"] = max(
            int(group.get("package_revision") or 0), int((delivery or {}).get("package_revision") or 0),
            int(group.get("merge_revision") or 0)) + 1
        group["manifest"]["groups"][0]["approved_upstream"] = {}
        if group.get("acceptance_binding"):
            group["release_rework_receipt"] = {
                **group["acceptance_binding"],
                "rework_id": rework["rework_id"],
                "rework_generation": rework["rework_generation"],
                "authorization_id": group["manifest"]["authorization_id"],
                "task_ids": sorted({group["items"][tid]["source_task_id"] for tid in affected}),
                "revoked_package_sha256": (delivery or {}).get("package_sha256"),
            }
        group["state_revision"] += 1
        for tid in sorted(affected):
            item = group["items"][tid]
            if item["state"] in {"WAITING_DISPOSITION", "ABANDONED"}:
                continue
            item.update(claim=None, feedback=_feedback_list(rework["note"] or "G4 封版退回"))
            item["autorun_retry_count"] = 0
            item.pop("last_ai_error", None)
            self._transition(db, key, group, item, "QUEUED", rework["decided_by"], rework_id=rework["rework_id"])
        self._emit(db, key, group, "release_delivery_revoked", {
            "rework_id": rework["rework_id"], "affected_items": sorted(affected),
            "candidate_commit": delivery.get("candidate_commit") if delivery else None,
        }, "orchestrator", rework["decided_by"])
        for row in progress(group):
            group["snapshot_seq"] += 1
            self._emit(db, key, group, "part_completed", {**row, "snapshot_seq": group["snapshot_seq"]})

    def reset_project(self, project_id):
        cache = getattr(self, "_plan_usage_cache", None)
        if cache is not None:
            for k in [k for k in cache if k[0] == project_id]:
                cache.pop(k, None)
        gens = getattr(self, "_save_gens", None)
        if gens is not None:
            for k in [k for k in gens if k[0] == project_id]:
                gens[k] = gens[k] + 1
        if not self.database.exists():
            return
        with closing(self._connect()) as db, db:
            db.execute("DELETE FROM execution_groups WHERE project_id=?", (project_id,))
            db.execute("DELETE FROM execution_plans WHERE project_id=?", (project_id,))
            db.execute("DELETE FROM execution_commands WHERE project_id=?", (project_id,))
            db.execute("DELETE FROM execution_usage WHERE project_id=?", (project_id,))
            db.execute("DELETE FROM execution_events WHERE project_id=?", (project_id,))

    def _lightweight_integration_projection(self, db, key) -> dict:
        merger = self._get_total_merger()
        if merger is None:
            proj = IntegrationSnapshot(owner=self.integration_owner).to_projection()
            return {
                "owner": self.integration_owner,
                "available": False,
                "state": proj.get("state"),
                "counts": proj.get("counts") or {},
                "packages": [],
            }
        store = getattr(merger, "store", None)
        store_db_path = getattr(store, "db_path", None)
        same_db = False
        if store_db_path is not None:
            try:
                same_db = Path(store_db_path).resolve() == Path(self.database).resolve()
            except Exception:
                same_db = False
        if same_db:
            try:
                row = db.execute(
                    "SELECT state FROM total_integration WHERE project_id=? AND spec_version=?",
                    key,
                ).fetchone()
                if row is None:
                    proj = IntegrationSnapshot(owner=self.integration_owner).to_projection()
                    return {
                        "owner": self.integration_owner,
                        "available": True,
                        "state": proj.get("state"),
                        "counts": proj.get("counts") or {},
                        "packages": [],
                    }
                counts = {
                    "queued": 0,
                    "verifying": 0,
                    "merged": 0,
                    "rejected": 0,
                    "suspended_req_defect": 0,
                    "superseded": 0,
                    "dirty": 0,
                }
                status_map = {
                    "QUEUED": "queued",
                    "VERIFYING": "verifying",
                    "MERGED": "merged",
                    "REJECTED": "rejected",
                    "SUSPENDED_REQ_DEFECT": "suspended_req_defect",
                    "SUPERSEDED": "superseded",
                    "DIRTY": "dirty",
                }
                latest: Dict[str, Tuple[str, Optional[str]]] = {}
                for gid, status, failure_raw in db.execute(
                    "SELECT group_id, status, "
                    "CASE WHEN status IN ('REJECTED', 'SUSPENDED_REQ_DEFECT') THEN failure ELSE NULL END "
                    "FROM total_packages WHERE project_id=? AND spec_version=? "
                    "ORDER BY submitted_at, rowid",
                    key,
                ):
                    st = str(status or "")
                    field_name = status_map.get(st)
                    if field_name:
                        counts[field_name] += 1
                    latest[str(gid)] = (st, failure_raw)
                packages_out = []
                for gid in sorted(latest):
                    st, failure_raw = latest[gid]
                    if st not in ("REJECTED", "SUSPENDED_REQ_DEFECT"):
                        continue
                    failure_obj = None
                    if failure_raw:
                        try:
                            parsed = json.loads(failure_raw)
                            if isinstance(parsed, dict):
                                ev = parsed.get("evidence")
                                ev_out = _compact_light_failure_evidence(ev, parsed)
                                failure_obj = {
                                    "code": parsed.get("code"),
                                    "detail": str(parsed.get("detail") or "")[:1200],
                                    **({"evidence": ev_out} if ev_out else {}),
                                }
                        except (TypeError, ValueError):
                            failure_obj = None
                    packages_out.append({
                        "group_id": gid,
                        "status": st,
                        "failure": failure_obj,
                    })
                return {
                    "owner": self.integration_owner,
                    "available": True,
                    "state": str(row[0] or "COLLECTING"),
                    "counts": counts,
                    "packages": packages_out,
                }
            except Exception as exc:
                logger.warning("lightweight integration projection failed, falling back: %s", exc)
        full_proj = self._integration_projection(db, key)
        packages_out = []
        for p in (full_proj.get("packages") or []):
            if not isinstance(p, dict):
                continue
            pst = str(p.get("status") or "")
            if pst not in ("REJECTED", "SUSPENDED_REQ_DEFECT"):
                continue
            fail = p.get("failure") if isinstance(p.get("failure"), dict) else None
            failure_obj = None
            if fail is not None:
                ev = fail.get("evidence")
                ev_out = _compact_light_failure_evidence(ev, fail)
                failure_obj = {
                    "code": fail.get("code"),
                    "detail": str(fail.get("detail") or "")[:1200],
                    **({"evidence": ev_out} if ev_out else {}),
                }
            packages_out.append({
                "group_id": p.get("group_id"),
                "status": pst,
                "failure": failure_obj,
            })
        return {
            "owner": full_proj.get("owner", self.integration_owner),
            "available": bool(full_proj.get("available")),
            "state": full_proj.get("state"),
            "counts": full_proj.get("counts") or {},
            "packages": packages_out,
        }

    def snapshot(self, session, bundle, *, include_heavy: bool = True):
        key = (session.project_id, session.spec_version)
        with closing(self._connect()) as db, db:
            db.execute("BEGIN")
            return self._snapshot(db, key, session, bundle, include_heavy=include_heavy)

    def _snapshot(self, db, key, session, bundle, *, include_heavy: bool = True):
        role = self.remote_role(session)
        plan = self._load(db, key)
        pause_meta = _pause_projection(plan)
        plan_paused = pause_meta["paused"]
        plan_revoked = pause_meta["authorization_revoked"]
        with self._budget_lock:
            other_stubs = self._other_plan_usage_stubs(db, key)
        capacity = self._capacity(db, session, plan, other_plans=other_stubs)
        cursor = db.execute(
            "SELECT COALESCE(MAX(seq), 0) FROM execution_events WHERE project_id=? AND spec_version=?", key
        ).fetchone()[0]
        draft, plan_error = None, None
        try:
            draft = self._draft(session, bundle, plan)
        except OrchestratorError as exc:
            plan_error = exc.message
        if plan and draft and draft["graph_sha256"] != plan["graph_sha256"]:
            plan_error = "任务图或计划配置已变化，已派发的执行计划保持原版本。"
        graph = plan or draft or {"groups": {}, "revision_seq": 0}
        dispatched = graph.get("dispatched", {})
        active = self._confirmed_active(session, plan) if plan else {}
        self._sync_bootstrap_tech(session, plan, bundle)
        frozen = list(active_freezes(graph))
        mutable = (session.project_state in MUTABLE_PROJECT_STATES or role == "execution") and not plan_error
        ownership = self._ownership_blocker(session, graph["groups"].values()) if plan is None and not plan_error else None
        entries = []
        for gid, entry in graph["groups"].items():
            missing = (self._group_waiting(session, entry, active) if gid in dispatched else
                       _svc().group_blockers(session, entry, active)) if not plan_error else []
            frozen_by = [block["block_id"] for block in frozen if gid in block["affected_groups"]]
            waiting_capacity = _svc().capacity_reasons(capacity, group_disciplines(entry)) if gid not in dispatched else []
            entry_ownership = None if gid in dispatched or plan_error else ownership or self._ownership_blocker(session, [entry])
            policies = entry.get("item_policies", {})
            entries.append({
                **entry,
                "expected_items": len(entry["task_ids"]) + sum(
                    policies.get(tid, {}).get("landing", "required" if session.tasks[tid].kind == TaskKind.NAR else "none") == "required"
                    for tid in entry["task_ids"]),
                "blockers": missing,
                "freeze_reasons": frozen_by,
                "capacity_wait": waiting_capacity,
                "ownership_blocker": entry_ownership,
                "freeze_causes": [block for block in frozen if block["block_id"] in frozen_by],
                "status": "FROZEN" if frozen_by else
                ("ABANDONED" if dispatched[gid].get("abandoned") else "BLOCKED" if missing else
                 (dispatched[gid]["delivery"] or {}).get("status", "DISPATCHED")) if gid in dispatched
                else "OWNERSHIP_BLOCKED" if entry_ownership else "BLOCKED" if missing
                else "WAITING_AUTHORIZATION" if role == "execution" else "READY",
                "can_dispatch": (role != "execution" and not missing and not waiting_capacity and not frozen_by
                                 and (gid not in dispatched or self._redispatchable_group(dispatched.get(gid)))
                                 and not entry_ownership and not plan_error
                                 and _svc().dispatch_blocker(session, allow_bootstrap=(entry.get("group_kind") == "bootstrap")) is None),
            })
        to_show = list(dispatched.values())
        if not include_heavy:
            groups_out = {}
            for group in to_show:
                gid = group["group_id"]
                still_waiting = self._group_waiting(session, graph["groups"][gid], active) if not plan_error else []
                matches = self._baseline_matches(session, group)
                group_mutable = (
                    mutable and matches and not still_waiting
                    and not group.get("release_rework_receipt")
                    and not group.get("abandoned")
                    and not any(gid in block["affected_groups"] for block in frozen)
                )
                deliv = group.get("delivery")
                if isinstance(deliv, dict):
                    deliv_out = {"status": deliv.get("status")} if deliv else {}
                else:
                    deliv_out = deliv
                pr = group.get("pending_review")
                pr_out = {"reason": pr.get("reason"), "stage": pr.get("stage")} if isinstance(pr, dict) else None
                manifest = group.get("manifest")
                manifest_out = {"authorization_id": manifest.get("authorization_id")} if isinstance(manifest, dict) else None
                items_out = {}
                for tid, item in (group.get("items") or {}).items():
                    if not isinstance(item, dict):
                        continue
                    item_state = str(item.get("state") or "")
                    need_review_detail = item_state == "PENDING_GOD" and not deliv_out and not pr_out
                    versions = item.get("versions") or []
                    current = versions[-1] if versions else None
                    art_out = None
                    if current:
                        if need_review_detail:
                            checks = current.get("checks") or []
                            ai_rev = next(
                                (c for c in checks if isinstance(c, dict) and c.get("check_id") == "AI.REVIEW.v1"),
                                None,
                            )
                            art_out = {
                                "version": current.get("version"),
                                "sha256": current.get("sha256"),
                                "checks": (
                                    [{"check_id": "AI.REVIEW.v1", "detail": ai_rev.get("detail"), "message": ai_rev.get("message")}]
                                    if ai_rev is not None else []
                                ),
                                "files": [
                                    {
                                        "path": f["path"],
                                        "kind": self._classify_artifact_file(f["path"], has_text=("text" in f)),
                                    }
                                    for f in (current.get("files") or [])
                                    if isinstance(f, dict) and f.get("path")
                                ],
                            }
                        else:
                            art_out = {
                                "version": current.get("version"),
                                "sha256": current.get("sha256"),
                            }
                    can_claim_raw = self._can_claim(group, item)
                    cap_wait = _svc().capacity_reasons(capacity, (item["discipline"],)) if can_claim_raw else []
                    ae = item.get("last_ai_error")
                    ae_out = None
                    if isinstance(ae, dict):
                        ae_details = ae.get("details")
                        ae_out = {
                            "model": ae.get("model"),
                            "message": ae.get("message"),
                            "error_code": ae.get("error_code"),
                            "retryable": bool(ae.get("retryable")),
                            **({"verdict": ae.get("verdict")} if ae.get("verdict") is not None else {}),
                            **({"details": {"model": ae_details.get("model")}} if isinstance(ae_details, dict) else {}),
                        }
                    blocking_raw = item.get("blocking")
                    blocking_out = None
                    if (
                        (isinstance(blocking_raw, dict) and blocking_raw and not blocking_raw.get("resolved_at"))
                        or item_state == "WAITING_DISPOSITION"
                    ):
                        blk_src = blocking_raw if isinstance(blocking_raw, dict) else {}
                        blocking_out = {
                            "block_id": blk_src.get("block_id"),
                            "kind": blk_src.get("kind"),
                            "reason": str(blk_src.get("reason") or ""),
                            "gate": blk_src.get("gate"),
                            "round": blk_src.get("round"),
                            "blocked_since": blk_src.get("blocked_since"),
                        }
                    diag_summary = None
                    if (
                        item_state in (
                            "WAITING_DISPOSITION", "SCREEN_REJECTED", "QUEUED", "REJECTED_BY_GOD",
                        )
                        or blocking_out or ae_out
                    ):
                        from ._service_review import build_item_diagnostic_summary

                        diag_view = dict(item)
                        if isinstance(current, dict):
                            diag_view["artifact"] = current
                        diag_summary = build_item_diagnostic_summary(
                            diag_view,
                            max_highlights=3,
                            group_rejection=group.get("last_total_rejection"),
                        )
                    item_out = {
                        "task_id": item.get("task_id", tid),
                        "title": item.get("title"),
                        "discipline": item.get("discipline"),
                        "state": item.get("state"),
                        "rigidity": item.get("rigidity"),
                        "sampled": bool(item.get("sampled")),
                        "can_claim": (
                            role != "orchestrator" and can_claim_raw
                            and not cap_wait
                            and not plan_paused
                            and not plan_revoked
                        ),
                        "artifact": art_out,
                        "last_ai_error": ae_out,
                        "autorun_retry_count": int(item.get("autorun_retry_count") or 0),
                        "machine_failure_streak": int(item.get("machine_failure_streak") or 0),
                    }
                    if blocking_out is not None:
                        item_out["blocking"] = blocking_out
                    if diag_summary is not None:
                        item_out["diagnostic_summary"] = diag_summary
                    if need_review_detail:
                        item_out["state_revision"] = item.get("state_revision")
                        item_out["acceptance_criteria"] = item.get("acceptance_criteria") or []
                    items_out[tid] = item_out
                groups_out[gid] = {
                    "group_id": gid,
                    "mutable": bool(group_mutable),
                    "delivery": deliv_out,
                    "pending_review": pr_out,
                    "state_revision": group.get("state_revision"),
                    "manifest": manifest_out,
                    "items": items_out,
                }
            integration_proj = self._lightweight_integration_projection(db, key)
            plan_groups_out = [
                {
                    "group_id": entry.get("group_id"),
                    "can_dispatch": entry.get("can_dispatch"),
                    "title": entry.get("title"),
                    "checkpoint": entry.get("checkpoint"),
                    "disciplines": entry.get("disciplines"),
                    "disciplines_present": entry.get("disciplines_present"),
                    "task_ids": entry.get("task_ids"),
                    "item_policies": entry.get("item_policies"),
                }
                for entry in entries
            ]
            return {
                "interface_version": INTERFACE_VERSION,
                "integration_owner": self.integration_owner,
                "integration": integration_proj,
                "project_id": key[0],
                "project_name": getattr(session, "project_name", "") or key[0],
                "spec_version": key[1],
                "worker_mode": "api" if not self.force_mock and _roster_is_live(self._roster(db, key[0])[1]) else "deterministic_mock",
                "autorun_max_item_retries": int(getattr(self, "autorun_max_item_retries", 3)),
                "paused": plan_paused,
                "pause_reason": pause_meta["pause_reason"],
                "paused_by_cancel_inflight": pause_meta["paused_by_cancel_inflight"],
                "authorization_revoked": plan_revoked,
                "last_event_seq": cursor,
                # Keep /live-status budget projection identical between full and
                # light snapshots without shipping the heavy station board.
                "capacity": {"budget": dict((capacity or {}).get("budget") or {})},
                "groups": groups_out,
                "plan": {
                    "groups": plan_groups_out,
                    "revision_seq": graph["revision_seq"],
                    "error": plan_error,
                },
            }
        for group in to_show:
            still_waiting = self._group_waiting(session, graph["groups"][group["group_id"]], active) if not plan_error else []
            matches = self._baseline_matches(session, group)
            group["baseline_matches"] = matches
            group["upstream_receipts_match"] = self._upstream_matches(group, active)
            group["authorization_blocker"] = (
                "rework_authorization_required" if group.get("release_rework_receipt") else
                "baseline_drift" if not matches else
                "upstream_receipt_drift" if role and not group["upstream_receipts_match"] else None
            )
            if not matches and (not role or (
                    role == "execution" and self.integration_owner == INTEGRATION_OWNER_EXECUTION)):
                group["current_baseline"] = _svc().integration_baseline(session)
            group["mutable"] = (mutable and matches and not still_waiting
                                and not group.get("release_rework_receipt")
                                and not group.get("abandoned")
                                and not any(group["group_id"] in block["affected_groups"] for block in frozen))
            group["evidence_catalog"] = _svc().evidence_catalog(group)
            group["progress"] = progress(group)
            group["blockers"] = blockers(group)
            for item in group["items"].values():
                current = item["versions"][-1] if item["versions"] else None
                if current:
                    item["artifact"] = {
                        **current,
                        "files": [
                            {
                                "path": f["path"],
                                "sha256": f["sha256"],
                                "bytes": int(f.get("bytes") or len((f.get("text") or "").encode("utf-8"))),
                                "kind": self._classify_artifact_file(f["path"], has_text=("text" in f)),
                                "preview": f["text"][:6000] if "text" in f else f'二进制产物 · {f.get("bytes", 0)} 字节',
                            }
                            for f in current["files"]
                        ],
                    }
                item["capacity_wait"] = _svc().capacity_reasons(capacity, (item["discipline"],)) if self._can_claim(group, item) else []
                item["can_claim"] = (role != "orchestrator" and self._can_claim(group, item)
                                     and not item["capacity_wait"]
                                     and not plan_paused
                                     and not plan_revoked)
                item_state = str(item.get("state") or "")
                blocking_raw = item.get("blocking")
                has_blocking = (
                    isinstance(blocking_raw, dict) and bool(blocking_raw)
                    and not blocking_raw.get("resolved_at")
                )
                ae_raw = item.get("last_ai_error")
                if (
                    item_state in (
                        "WAITING_DISPOSITION", "SCREEN_REJECTED", "QUEUED", "REJECTED_BY_GOD",
                    )
                    or has_blocking
                    or isinstance(ae_raw, dict)
                ):
                    from ._service_review import build_item_diagnostic_summary

                    item["diagnostic_summary"] = build_item_diagnostic_summary(
                        item,
                        max_highlights=3,
                        group_rejection=group.get("last_total_rejection"),
                    )
                raw_versions = item.get("versions") or []
                version_history = []
                for ver in raw_versions:
                    if not isinstance(ver, dict):
                        continue
                    v_checks = [c for c in (ver.get("checks") or []) if isinstance(c, dict)]
                    v_reviews = [c for c in v_checks if c.get("check_id") == "AI.REVIEW.v1"]
                    ai_review_res = str(v_reviews[-1].get("result") or "") if v_reviews else ""
                    failed_cnt = sum(1 for c in v_checks if c.get("result") == "FAIL")
                    v_files = [f for f in (ver.get("files") or []) if isinstance(f, dict)]
                    v_mode = str(ver.get("verification_mode") or "")
                    v_restored = ver.get("restored_from") if isinstance(ver.get("restored_from"), dict) else None
                    version_history.append({
                        "version": ver.get("version"),
                        "sha256": str(ver.get("sha256") or "")[:16],
                        "created_at": ver.get("created_at"),
                        "verification_mode": v_mode,
                        "file_count": len(v_files),
                        "file_paths": [str(f.get("path") or "") for f in v_files if f.get("path")],
                        "ai_review_result": ai_review_res,
                        "failed_check_count": failed_cnt,
                        "restorable": bool(v_mode == "real" and ai_review_res == "PASS"),
                        "restored_from_version": v_restored.get("version") if v_restored else None,
                    })
                item["version_history"] = version_history
                del item["versions"]
            group["timeline"] = [
                {"seq": seq, **json.loads(event)}
                for seq, event in db.execute(
                    "SELECT seq, event FROM execution_events WHERE project_id=? AND spec_version=? "
                    "AND json_extract(event, '$.payload.authorization_id')=? ORDER BY seq DESC LIMIT 40",
                    (*key, group["manifest"]["authorization_id"]),
                )
            ]
        legacy = self._legacy(db, key)
        history = []
        for spec, state in db.execute("SELECT spec_version,state FROM execution_plans WHERE project_id=? ORDER BY rowid DESC", (key[0],)):
            historical = json.loads(state)
            for gid, group in historical["dispatched"].items():
                receipts = list(group.get("revoked_deliveries", []))
                current = group["delivery"]
                if spec != key[1] and current and current["status"] == "MILESTONE_ACTIVE":
                    receipts.append(current)
                history.extend({"spec_version": spec, "group_id": gid, **{field: receipt.get(field) for field in
                                ("package_sha256", "candidate_commit", "milestone_id", "activated_at", "revoked_at")}}
                               for receipt in receipts)
        remote_status = None
        if role and self.remote:
            confirmed, total = db.execute(
                "SELECT SUM(acknowledged=1), COUNT(*) FROM execution_remote_outbox WHERE project_id=? AND spec_version=?",
                key,
            ).fetchone()
            confirmed, total = int(confirmed or 0), int(total or 0)
            inbox_count = db.execute(
                "SELECT COUNT(*) FROM execution_remote_inbox WHERE project_id=? AND spec_version=?", key
            ).fetchone()[0]
            sync_row = db.execute(
                "SELECT synced_at, received, duplicates, confirmed, pending, errors FROM execution_remote_sync "
                "WHERE project_id=? AND spec_version=?", key
            ).fetchone()
            remote_status = {
                "role": role,
                "project_id": key[0],
                "spec_version": key[1],
                "mode": "http" if getattr(self.remote, "http_bridge", False) else "spool",
                "channel_id": getattr(self.remote, "channel_id", "http-bridge/v1"),
                "connected": True,
                "outbox": {"confirmed": confirmed, "pending": total - confirmed},
                "inbox_count": int(inbox_count),
                "last_sync": ({
                    "at": sync_row[0], "received": sync_row[1], "duplicates": sync_row[2],
                    "confirmed": sync_row[3], "pending": sync_row[4], "errors": json.loads(sync_row[5]),
                } if sync_row else None),
            }
        integration_proj = self._integration_projection(db, key)
        all_plans = ([plan] if plan else []) + list(other_stubs)
        station_board = build_station_board(
            all_plans,
            plan or graph,
            session,
            self.capacity_limits,
            time.time(),
            integration=integration_proj,
            template=self.templates.get(key),
        )
        return {
            "interface_version": INTERFACE_VERSION,
            "integration_owner": self.integration_owner,
            "integration": integration_proj,
            **({"remote_role": role, "remote": remote_status} if role else {}),
            "project_id": key[0],
            "project_name": getattr(session, "project_name", "") or key[0],
            "spec_version": key[1],
            "worker_mode": "api" if not self.force_mock and _roster_is_live(self._roster(db, key[0])[1]) else "deterministic_mock",
            "autorun_max_item_retries": int(getattr(self, "autorun_max_item_retries", 3)),
            "e8_mode": "real" if self.e8_check_config else "pilot",
            "capacity": capacity,
            "station_board": station_board,
            "historical_deliveries": history,
            "can_dispatch": any(entry["can_dispatch"] for entry in entries),
            "dispatch_blocker": _svc().dispatch_blocker(session),
            "mutable": bool(mutable),
            # R-01 链式自动推进的组间安全闸门（只读投影；暂停/撤销仍由既有命令写入）。
            "paused": plan_paused,
            "pause_reason": pause_meta["pause_reason"],
            "paused_by_cancel_inflight": pause_meta["paused_by_cancel_inflight"],
            "authorization_revoked": plan_revoked,
            "last_event_seq": cursor,
            "group": to_show[0] if to_show else None,
            "groups": {group["group_id"]: group for group in to_show},
            "plan": {"groups": entries, "revision_seq": graph["revision_seq"], "demo": graph.get("demo", False),
                     "ownership_blocker": ownership,
                     "template": graph.get("template") or (draft or {}).get("template"),
                     "graph_sha256": graph.get("graph_sha256"), "error": plan_error,
                     "overlays": graph.get("overlays", {}), "last_revision": graph.get("last_revision"),
                     "can_replan": bool(not role and plan and mutable and session.project_state in (ProjectState.RUNNING, ProjectState.PAUSED))},
            "legacy": {"group_id": legacy["group_id"], "delivery_status": (legacy["delivery"] or {}).get("status")}
            if legacy else None,
        }

    def reconcile(self, session, bundle=None, *, recovery_only=False,
                  merger_reconcile=True):
        """Startup/periodic recovery: merger reconcile, due freezes, projection.

        ``recovery_only`` skips plan creation and the capacity report but
        still processes due freezes and promotes merged-package projections
        (第 10 项：启动与定期流程都走这里).  ``merger_reconcile=False``
        skips the heavy total-merger reconcile on periodic ticks.
        """
        if not self.database.exists() and (recovery_only or session.project_id not in self.template_projects):
            return set(), []
        key = (session.project_id, session.spec_version)
        if recovery_only:
            # 无已落盘计划就没有可恢复的投影/冻结；也避免启动对账为
            # 从未派发的项目误建总工程。
            with closing(self._connect()) as db:
                if not self._load(db, key):
                    return set(), []
        if (merger_reconcile and self.integration_owner == INTEGRATION_OWNER_EXECUTION
                and self.database.exists()):
            # Total-merger crash recovery (scheme §8) runs outside the service
            # write transaction: the merger owns its tables in the same DB
            # file and must not contend with BEGIN IMMEDIATE below.
            merger = self._get_total_merger()
            if merger is not None:
                try:
                    _result, buffer = self._run_merger_call(key, lambda: self._call_merger(
                        merger, "reconcile", key[0], key[1], session=session, bundle=bundle))
                    for event_key, event_type, payload, actor in buffer:
                        self.record_total_event(event_type, payload, project_id=(event_key or key)[0],
                                                spec_version=(event_key or key)[1], actor=actor)
                except IntegrationError as exc:
                    logger.warning("total merger reconcile failed [project=%s]: %s", key[0], exc)
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            plan = self._load(db, key)
            if not plan:
                if recovery_only:
                    return set(), []
                previous = self._load(db, (key[0], session.parent_version)) if bundle else None
                if not previous and session.project_id not in self.template_projects:
                    return set(), []
                draft = self._draft(session, bundle)
                if not draft["groups"] or self._ownership_blocker(session, draft["groups"].values()):
                    return set(), []
                plan = {**draft, "dispatched": {}}
                if previous:
                    plan.update(revision_seq=previous["revision_seq"] + 1,
                        last_revision={"from_revision": previous["revision_seq"],
                                          "to_revision": previous["revision_seq"] + 1,
                                          "from_spec_version": session.parent_version,
                                          "affected_groups": sorted(draft["groups"]), "dirty_ids": [],
                                          "reused_ids": [], "revoked_claim_ids": [], "retained_claim_ids": []})
                    self._emit(db, key, None, "execution_plan_revised", plan["last_revision"], "orchestrator", "orchestrator")
                self._save(db, key, plan)
            if plan.get("published_plan"):
                # A restarted L3 rebuilds its session from the handoff, while
                # L2-only checkpoints (XINTEG-*) and architecture hard edges
                # only live in the published plan.  Mirror them back before
                # recovery consumes the plan graph.
                try:
                    _svc().adopt_published_plan_graph(session, plan["published_plan"])
                except OrchestratorError as exc:
                    logger.warning("published plan graph mirror failed [project=%s]: %s",
                                   key[0], exc)
            now = time.time()
            for group in plan["dispatched"].values():
                # 到期冻结属于恢复流程：启动/定期 reconcile 都要处理，
                # recovery_only 也不例外（旧逻辑 recovery_only 跳过冻结）。
                for item in group["items"].values():
                    block = item.get("blocking")
                    if block and not block.get("resolved_at") and not block.get("frozen_at") and block.get("freeze_due_at") and now >= block["freeze_due_at"]:  # 硬闸/NO_VERDICT block 无 freeze_due_at（2026-12-21 reconcile KeyError 实证）
                        block["frozen_at"] = _svc().utc_now_iso()
                        self._emit(db, key, group, "downstream_frozen", {**block, "downstream_frozen": True})
                        self._save(db, key, plan)
                delivery = group["delivery"]
                if self.integration_owner == INTEGRATION_OWNER_EXECUTION:
                    if (delivery and delivery.get("status") == "MILESTONE_ACTIVE"
                            and (delivery.get("v6_delivered_emitted_for")
                                 != delivery.get("package_sha256")
                                 or (delivery.get("delegation") or {}).get("receipt_status")
                                 == "invalid_not_emitted"
                                 or self._last_delivered_lacked_receipt(
                                     db, key, group))):
                        # 合流投影已落盘但 task_package_delivered 未发出
                        # （崩溃窗口/旧状态）：补发委托回执，否则 L2
                        # pending_deliveries 永远为空、receive 无从审起。
                        # _emit_v6_delivered 自带 once-per-package marker。
                        if self._emit_v6_delivered(db, key, group, session):
                            group["state_revision"] += 1
                            self._save(db, key, plan)
                    if delivery and delivery.get("status") in {"DELIVERED", "TECH_ACCEPTED"}:
                        merger = self._get_total_merger()
                        # 按交付包摘要对账：只有当前 delivery 的
                        # package_sha256 本身已 MERGED 才提升投影，
                        # 同组旧包已合流不能误升新包（第 10 项）。
                        package_merged = False
                        if merger is not None:
                            try:
                                if hasattr(merger, "package_status"):
                                    package_merged = merger.package_status(
                                        key[0], key[1], group["group_id"],
                                        delivery.get("package_sha256"),
                                    ) == "MERGED"
                                else:
                                    package_merged = group["group_id"] in set(
                                        merger.merged_groups(key[0], key[1]) or ())
                            except Exception as exc:  # pragma: no cover - defensive
                                logger.warning("total merger package_status failed: %s", exc)
                        if package_merged:
                            # Crash window: merger fast-forwarded but the plan
                            # save never landed.  Promote the projection;
                            # receipt fields already on delivery are kept,
                            # and a v6 audit receipt is backfilled from the
                            # merger store so delivered can still be emitted.
                            if merger is not None and hasattr(merger, "package_receipt"):
                                stored = merger.package_receipt(
                                    key[0], key[1], group["group_id"],
                                    delivery.get("package_sha256"),
                                )
                                if stored:
                                    for field in ("candidate_commit", "candidate_tree",
                                                  "integration_base", "verification_mode",
                                                  "merge_audit_receipt",
                                                  "verification_evidence", "delegation"):
                                        if stored.get(field) is not None and not delivery.get(field):
                                            delivery[field] = stored[field]
                            delivery.update(
                                status="MILESTONE_ACTIVE",
                                milestone_id=group["checkpoint"],
                                activated_at=delivery.get("activated_at") or _svc().utc_now_iso(),
                                total_package_status="MERGED",
                            )
                            delivery.pop("promotion_pending", None)
                            self._emit_v6_delivered(db, key, group, session)
                            group["state_revision"] += 1
                            self._save(db, key, plan)
                    continue
                if not delivery or not delivery.get("promotion_pending"):
                    continue
                pending = delivery.get("promotion_pending")
                if (
                    not isinstance(pending, dict)
                    or not str(pending.get("approved_by") or "").strip()
                    or not str(pending.get("audit_id") or "").strip()
                ):
                    # 不再凭空以 human_director 完成激活：缺少显式人工批准/审计编号时拒绝。
                    self._tech_rejected(
                        db,
                        key,
                        group,
                        IntegrationError(
                            "HUMAN_APPROVAL_REQUIRED",
                            "里程碑激活缺少显式人工批准（approved_by + audit_id）。",
                        ),
                    )
                    delivery.pop("promotion_pending", None)
                    self._save(db, key, plan)
                    continue
                try:
                    is_boot = group["manifest"]["groups"][0].get("group_kind") == "bootstrap"
                    require(group["baseline"] == _svc().integration_baseline(session, is_bootstrap=is_boot), "技术基线已变化，须重新验收。")
                    self._verify_production_e8(session, bundle, plan, group)
                    require(self.e8_adapter is not None, "独立执行层不负责 E8 主干合入，请由编排器完成。")
                    self.e8_adapter.publish_package(self.workspace_mgr, session, delivery)
                except IntegrationError as exc:
                    self._tech_rejected(db, key, group, exc)
                except OrchestratorError as exc:
                    self._tech_rejected(db, key, group, IntegrationError("TECH_BASE_CHANGED", exc.message))
                else:
                    approver = str(pending["approved_by"])
                    audit_id = str(pending["audit_id"])
                    delivery.update(
                        status="MILESTONE_ACTIVE",
                        milestone_id=group["checkpoint"],
                        activated_at=_svc().utc_now_iso(),
                        approved_by=approver,
                        approval_audit_id=audit_id,
                    )
                    self._emit(db, key, group, "project_review_result", delivery, "orchestrator", approver)
                    group["state_revision"] += 1
                delivery.pop("promotion_pending")
                self._save(db, key, plan)
            if not recovery_only and self._report_capacity(db, key, plan, self._capacity(db, session, plan), session=session):
                self._save(db, key, plan)
            active = self._confirmed_active(session, plan)
            return (
                {tid for entry in plan["groups"].values() for tid in entry["task_ids"]}
                | {tid for block in active_freezes(plan) for tid in block["affected_tasks"]},
                [group for gid, group in plan["dispatched"].items() if gid in active],
            )

    def _emit(self, db, key, group, event_type, payload, source="execution", actor="execution", *, attachment=None,
              received_event=None):
        if group and event_type == "task_package_delivered" and group.get("acceptance_binding"):
            payload = {**payload, **group["acceptance_binding"]}
        event = {
            "event_id": str(uuid4()),
            "event_type": event_type,
            "interface_version": INTERFACE_VERSION,
            "source": source,
            "project_id": key[0],
            "spec_version": key[1],
            "emitted_at": _svc().utc_now_iso(),
            "emitted_by": actor,
            "payload": ({
                "group_id": group["group_id"],
                "authorization_id": group["manifest"]["authorization_id"],
                "revision_seq": group["manifest"]["revision_seq"],
            } if group else {}) | payload,
        }
        if received_event is not None:
            event = received_event
        encoded = json.dumps(event, ensure_ascii=False)
        row = db.execute(
            "INSERT INTO execution_events(project_id,spec_version,event) VALUES (?,?,?)",
            (*key, encoded),
        )
        if (received_event is None and event_type not in TOTAL_INTEGRATION_EVENTS
                and self.remote and self._remote_owns_key(key)
                and source == self.remote.role and event_type in ROUTES[source]):
            db.execute("INSERT INTO execution_remote_outbox (seq, project_id, spec_version, event, attachment, acknowledged) VALUES (?,?,?,?,?,0)",
                       (row.lastrowid, *key, encoded, json.dumps(attachment or {}, ensure_ascii=False)))
        return event["event_id"]

    def emit_control(self, session, bundle, payload: dict) -> str:
        """Emit an E1_CONTROL command (PAUSE/RESUME/REVOKE_SPEC/REWORK_TASK) from L2 to L3."""
        key = (session.project_id, session.spec_version)
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            return self._emit(db, key, None, "execution_control", payload, source="orchestrator", actor="orchestrator")

    def emit_status_report(self, session, bundle, available_hours=None, note=None,
                           force=False) -> dict:
        """Emit an E12 execution_status_report from L3 to L2.

        The legacy fields (capacity / paused / active_freezes) are always
        present.  When an availability figure resolves (explicit
        ``available_hours`` argument > ``schedule_available_hours``
        service config), the schedule-pressure fields are flattened into
        the same payload for the L2 descoping engine.  With no
        availability configured the report stays legacy-only, exactly as
        before.  An invalid explicit ``available_hours`` raises
        ``ValueError`` and nothing is emitted.

        Same-signature throttling applies to the pressure fields: within
        1 hour of an identical pressure report they are suppressed (the
        legacy report is still emitted); ``force=True`` bypasses the 1h
        window but not the 60s same-signature dedup.  The returned dict
        is the emitted payload plus ``pressure_included`` /
        ``pressure_suppressed`` flags (return-only, not on the wire).
        """
        if note is not None and not isinstance(note, str):
            raise ValueError(f"note 必须是字符串或 None，收到 {note!r}")
        available = self._resolve_available_hours(available_hours)
        key = (session.project_id, session.spec_version)
        # Read seam receipts BEFORE opening the BEGIN IMMEDIATE transaction
        # (and never lazily construct TotalStore/DDL inside a write txn).
        seam_receipts_payload: Optional[List[Dict[str, Any]]] = None
        merger = self._total_merger
        if merger is not None and hasattr(merger, "list_seam_receipts"):
            try:
                seam_rows = merger.list_seam_receipts(key[0], key[1], current_head_only=True)
                if seam_rows:
                    seam_receipts_payload = [
                        r.get("receipt") or r for r in seam_rows if isinstance(r, dict)
                    ]
            except Exception:
                seam_receipts_payload = None
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            plan = self._load(db, key)
            report = self._status_report_base(db, session, plan)
            pressure_included = pressure_suppressed = False
            if available is not None:
                pressure = _svc().build_schedule_pressure(
                    session, plan, available,
                    note=note[:2000] if note is not None else None,
                )
                signature = _svc().schedule_pressure_signature(pressure)
                if self._pressure_suppressed(key, plan, signature, force=bool(force)):
                    pressure_suppressed = True
                else:
                    report = {**report, **pressure}
                    pressure_included = True
            if seam_receipts_payload:
                report = {**report, "seam_receipts": seam_receipts_payload}
            self._emit(db, key, None, "execution_status_report", report, source="execution", actor="execution")
            if pressure_included:
                self._record_pressure_sent(key, plan, signature, "manual")
                if plan is not None:
                    # Persist the throttle record; plan was loaded inside
                    # this IMMEDIATE transaction, so no concurrent writer
                    # can be clobbered.
                    self._save(db, key, plan)
            return {**report,
                    "pressure_included": pressure_included,
                    "pressure_suppressed": pressure_suppressed}

    @staticmethod
    def _classify_artifact_file(path: str, *, has_text: bool) -> str:
        low = str(path or "").lower()
        if low.endswith((".svg", ".png", ".jpg", ".jpeg", ".webp", ".gif")):
            return "image"
        if low.endswith((".wav", ".mp3", ".ogg", ".flac", ".m4a")):
            return "audio"
        if low.endswith((".html", ".htm")):
            return "html"
        if low.endswith((".ts", ".tsx", ".js", ".jsx", ".py", ".cs", ".cpp", ".gd", ".glsl", ".css", ".json", ".yaml", ".yml")):
            return "code"
        if has_text or low.endswith((".md", ".txt", ".csv", ".xml")):
            return "text"
        return "binary"

    def read_artifact_file(
        self,
        session,
        *,
        group_id: str,
        task_id: str,
        rel_path: str,
        version: Optional[int] = None,
    ) -> Tuple[bytes, str]:
        """Read raw bytes + MIME type for a produced artifact file so the UI can visually inspect/play it."""
        import mimetypes

        key = (session.project_id, session.spec_version)
        with closing(self._connect()) as db:
            plan = self._load(db, key)
            if not plan:
                raise OrchestratorError("ERR_NOT_FOUND", "当前项目尚未生成执行计划。")
            group = (plan.get("dispatched") or {}).get(group_id)
            if not group:
                raise OrchestratorError("ERR_NOT_FOUND", f"未找到已派发任务组: {group_id}")
            item = (group.get("items") or {}).get(task_id)
            if not item:
                raise OrchestratorError("ERR_NOT_FOUND", f"未找到任务项: {task_id}")
            versions = item.get("versions") or []
            if not versions:
                raise OrchestratorError("ERR_NOT_FOUND", f"任务 {task_id} 尚未产出文件。")
            target_art = None
            if version is not None:
                target_art = next((v for v in versions if int(v.get("version") or 0) == int(version)), None)
            if target_art is None:
                target_art = versions[-1]
            entry = next((f for f in (target_art.get("files") or []) if f.get("path") == rel_path), None)
            if not entry:
                raise OrchestratorError("ERR_NOT_FOUND", f"未找到产出文件: {rel_path}")
            blob_store = getattr(self.remote, "blob_store", None)
            raw = _svc().artifact_bytes(entry, blob_store=blob_store)
            low = rel_path.lower()
            if low.endswith(".svg"):
                mime = "image/svg+xml; charset=utf-8"
            elif low.endswith(".wav"):
                mime = "audio/wav"
            elif low.endswith(".png"):
                mime = "image/png"
            elif low.endswith((".jpg", ".jpeg")):
                mime = "image/jpeg"
            elif low.endswith(".webp"):
                mime = "image/webp"
            elif low.endswith((".html", ".htm")):
                mime = "text/html; charset=utf-8"
            elif low.endswith((".json", ".yaml", ".yml", ".ts", ".js", ".py", ".md", ".txt", ".css")):
                mime = "text/plain; charset=utf-8"
            else:
                guessed, _ = mimetypes.guess_type(rel_path)
                mime = guessed or "application/octet-stream"
            return raw, mime

    def screen_snapshot(self, session, bundle) -> dict:
        """Read-only projection for the /screen big-screen view.

        The screen is a display-only surface: it must never expose write
        credentials or mutable execution state (claim tokens, claim
        generations, artifact bodies, item revisions). Only fields that the
        screen renders are projected here; anything new must be added to this
        whitelist explicitly instead of forwarding the full item.
        """
        snap = self.snapshot(session, bundle)
        groups = snap["groups"]
        out_groups = []
        events = []
        for entry in snap["plan"]["groups"]:
            group = groups.get(entry["group_id"], {})
            items = []
            for item in (group.get("items") or {}).values():
                items.append({
                    "task_id": item["task_id"], "title": getattr(session.tasks.get(item["task_id"]), "title", None) or ("叙事落地接入" if item["task_id"].startswith("SYS-LND-") else item["task_id"]),
                    "discipline": item.get("discipline"),
                    "state": item.get("state"),
                    "rigidity": item.get("rigidity"),
                    "sampled": bool(item.get("sampled")),
                    "human_review": human_review(item),
                })
            if not items:
                policies = entry.get("item_policies", {})
                for tid in entry.get("task_ids", []):
                    pol = policies.get(tid, {})
                    items.append({"task_id": tid, "title": getattr(session.tasks.get(tid), "title", None) or tid, "discipline": None, "state": "WAITING",
                                  "rigidity": pol.get("rigidity", "AUTO"), "sampled": False,
                                  "human_review": pol.get("rigidity") == "RIGID"})
            for ev in group.get("timeline", [])[:10]:
                events.append({"seq": ev.get("seq"), "type": ev.get("event_type") or ev.get("type"),
                               "group_id": entry["group_id"],
                               "task_id": (ev.get("payload") or {}).get("task_id"),
                               "at": ev.get("emitted_at") or ev.get("at")})
            out_groups.append({
                "group_id": entry["group_id"], "status": entry["status"],
                "depends_on": entry["depends_on"], "total": entry["expected_items"],
                "progress": group.get("progress", []), "items": items,
            })
        events.sort(key=lambda e: e.get("seq") or 0, reverse=True)
        integration = snap.get("integration") or {}
        qa_final = integration.get("qa_final") or {}
        # Whitelist subset only: state/counts/expected progress/QA summary/
        # recent total-merge events.  No repo path, no receipt bodies.
        screen_integration = {
            "owner": integration.get("owner"),
            "available": bool(integration.get("available")),
            "state": integration.get("state"),
            "counts": integration.get("counts"),
            "head_commit_short": integration.get("head_commit_short"),
            "expected_merged": integration.get("expected_merged"),
            "expected_total": integration.get("expected_total"),
            "qa_final": ({
                "passed": qa_final.get("passed"),
                "release_eligible": qa_final.get("release_eligible"),
                "verification_mode": qa_final.get("verification_mode"),
                "head_commit_short": qa_final.get("head_commit_short"),
                "verified_at": qa_final.get("verified_at"),
            } if qa_final else None),
            "recent_events": [
                {"seq": ev.get("seq"), "type": ev.get("type"), "group_id": ev.get("group_id"),
                 "status": ev.get("status"), "at": ev.get("at")}
                for ev in integration.get("recent_events") or []
            ],
        }
        return {
            "project_id": session.project_id,
            "project_name": getattr(session, "project_name", "") or session.project_id,
            "spec_version": snap["spec_version"],
            "worker_mode": snap["worker_mode"], "last_event_seq": snap["last_event_seq"],
            "autorun_max_item_retries": snap.get("autorun_max_item_retries", int(getattr(self, "autorun_max_item_retries", 3))),
            "plan_revision": snap["plan"]["revision_seq"], "capacity": snap.get("capacity"),
            "station_board": snap.get("station_board"),
            "integration": screen_integration,
            "groups": out_groups, "events": events[:15],
        }
