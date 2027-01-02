"""Internal mixin for ``orchestrator.engine``: Pilot gate, budget reservation, E1 group dispatch, and execution channel sync mixin."""

from __future__ import annotations

import json
import yaml
from copy import deepcopy
from typing import Any, Dict, List, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request
from uuid import uuid4

from se_llm.http_client import open_http_request as _open_http_request

from se_contracts.hashing import DELIVERY_INDEX_FIELDS
from se_contracts.schemas import (
    BudgetState,
    OrchestratorError,
    ProjectState,
    SessionState,
    TaskKind,
    TaskRecord,
    TaskStatus,
)

from ._engine_helpers import (
    _ScenarioAuthoringRequired,
    _eng,
    heal_pending_rework_tasks,
    is_l3_reject_total_rework,
)


def urlopen(req, timeout=30.0):
    """Wrapper delegating to se_llm.open_http_request so loopback bypasses system proxy."""
    return _open_http_request(req, timeout=timeout)


class _EngineDispatchMixin:
    """Pilot gate, budget reservation, E1 group dispatch, and execution channel sync mixin."""

    def _pilot_gate_snapshot(
        self,
        session: SessionState,
        state: Dict[str, Any],
        architecture: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Evaluate the expansion gate for a loaded E1/E8 state (read-only)."""
        plan = state.get("plan") if isinstance(state, dict) else {}
        plan = plan if isinstance(plan, dict) else {}
        plan_groups = plan.get("groups") if isinstance(plan.get("groups"), dict) else {}
        pilot = plan.get("pilot") if isinstance(plan.get("pilot"), dict) else None
        profile = architecture.get("pilot_profile") if isinstance(architecture, dict) else None
        tasks = getattr(session, "tasks", {}) or {}
        task_states: Dict[str, str] = {}
        task_decisions: Dict[str, Optional[str]] = {}
        task_hours: Dict[str, float] = {}
        task_attempts: Dict[str, int] = {}
        task_waived: Dict[str, bool] = {}
        for tid, task in tasks.items():
            key = str(tid)
            task_states[key] = str(getattr(getattr(task, "state", None), "value", getattr(task, "state", "")) or "PENDING")
            dk = getattr(task, "decision_kind", None)
            if dk is not None:
                task_decisions[key] = str(getattr(dk, "value", dk))
            try:
                task_hours[key] = float(getattr(task, "estimate_hours", 0.0) or 0.0)
            except (TypeError, ValueError):
                task_hours[key] = 0.0
            try:
                task_attempts[key] = int(getattr(task, "attempts_failed", 0) or 0)
            except (TypeError, ValueError):
                task_attempts[key] = 0
            skip = getattr(task, "skip", None)
            task_waived[key] = bool(getattr(skip, "waiver", False))
        # 已核验的生效回执可覆盖回填重交付的 WAITING_VERIFY 投影；保留
        # 明确的任务失败或待裁决状态。
        for gid, entry in plan_groups.items():
            dispatch = (state.get("dispatched") or {}).get(gid) or {}
            if dispatch.get("status") == "MILESTONE_ACTIVE" and dispatch.get("receipt"):
                for tid in (entry or {}).get("task_ids") or []:
                    if task_states.get(tid) == "WAITING_VERIFY":
                        task_states[tid] = "SUCCEEDED"
        group_kinds = {
            str(gid): str((entry or {}).get("group_kind") or "production")
            for gid, entry in plan_groups.items()
            if isinstance(entry, dict)
        }
        expansion = pilot.get("expansion_group_ids") if isinstance(pilot, dict) else None
        return _eng().evaluate_pilot_gate(
            profile if isinstance(profile, dict) else None,
            pilot,
            all_group_ids=[str(g) for g in plan_groups],
            group_kinds=group_kinds,
            dispatched=state.get("dispatched") if isinstance(state.get("dispatched"), dict) else {},
            task_states=task_states,
            task_decisions=task_decisions,
            task_hours=task_hours,
            task_attempts=task_attempts,
            task_waived=task_waived,
            expansion_group_ids=expansion if isinstance(expansion, list) and expansion else None,
        )

    def get_pilot_gate(self, project_id: str) -> Dict[str, Any]:
        """Read-only expansion-gate snapshot for a project (API / tests / UI)."""
        with self._lock:
            session = self._load_session(project_id)
            bundle = self._get_bundle(session)
            state = self._load_e1_e8_state(session, bundle)
            architecture = self._get_architecture(project_id, session.spec_version)
            return self._pilot_gate_snapshot(session, state, architecture)

    def _task_satisfied(self, task: Optional[TaskRecord]) -> bool:
        if task is None:
            return False
        return task.state == TaskStatus.SUCCEEDED or (
            task.state == TaskStatus.SKIPPED and task.skip.waiver is True
        )

    def _budget_usage_exhausted(self, budget: BudgetState) -> Tuple[bool, str]:
        if budget.cost_cap > 0 and budget.cost_used >= budget.cost_cap:
            return True, f"项目费用已达上限 ({budget.cost_used:.4f} / {budget.cost_cap:.4f})"
        if budget.calls_cap > 0 and budget.calls_used >= budget.calls_cap:
            return True, f"模型调用次数已达上限 ({budget.calls_used} / {budget.calls_cap})"
        return False, ""

    def _release_group_budget_reservation(
        self, session: SessionState, state: Dict[str, Any], group_id: str
    ) -> None:
        rec = (state.get("dispatched") or {}).get(group_id) or {}
        reserved = rec.get("budget_reserved") or {}
        if not reserved or reserved.get("settled"):
            return
        self.guard.settle_dispatch(
            session.budget,
            reserved_calls=int(reserved.get("calls", 0) or 0),
            reserved_cost=float(reserved.get("cost", 0.0) or 0.0),
        )
        reserved["settled"] = True

    @staticmethod
    def _is_valid_carried_credential(cred: Any) -> bool:
        if not isinstance(cred, dict):
            return False
        if not str(cred.get("from_spec_version") or "").strip():
            return False
        if not str(cred.get("candidate_commit") or "").strip():
            return False
        file_hashes = cred.get("file_hashes")
        if not isinstance(file_hashes, dict) or not file_hashes:
            return False
        return all(
            isinstance(p, str) and bool(p.strip()) and isinstance(h, str) and len(h.strip()) == 64
            for p, h in file_hashes.items()
        )

    def _downgrade_carried_tasks_locked(
        self,
        session: SessionState,
        state: Dict[str, Any],
        task_ids: List[str],
        *,
        reason: str,
        code: str = "CARRIED_REUSE_FALLBACK",
    ) -> None:
        carried_store = state.get("carried_reused_tasks")
        for tid in task_ids:
            t = session.tasks.get(tid)
            if t is None:
                continue
            if t.state == TaskStatus.SUCCEEDED and getattr(t, "delta_tag", None) == "REUSED":
                t.state = TaskStatus.READY
                t.delta_tag = "DIRTY_RERUN"
                t.last_commit = None
                t.artifacts = []
                if isinstance(carried_store, dict):
                    carried_store.pop(tid, None)
        msg = f"{code}: {reason}"
        if msg not in session.warnings:
            session.warnings.append(msg)
        self._emit(
            session,
            "CONSISTENCY_WARNING",
            payload={"code": code, "task_ids": list(task_ids), "message": msg},
        )

    def _reconcile_carried_and_waived_groups_locked(
        self,
        session: SessionState,
        bundle: Any,
        state: Dict[str, Any],
        plan_groups: Dict[str, Any],
        active_groups: set[str],
        *,
        group_id: Optional[str] = None,
    ) -> set[str]:
        """Activate verified fully-reused/waived groups or queue L3 carried-baseline grants.

        - Fully waived groups (all tasks ``SKIPPED(waiver=True)``) activate in both modes.
        - Fully reused groups in ``orchestrator`` mode verify every file SHA-256 on ``main``
          before projecting ``MILESTONE_ACTIVE``; mismatch downgrades to ``DIRTY_RERUN``.
        - Fully reused groups in ``execution`` mode NEVER self-activate on L2; they are
          returned in ``carried_execution_candidates`` so L2 dispatches a 0-Token carried
          grant to L3 and waits for L3's verified ``carried_merge_receipt``.
        """
        carried_execution_candidates: set[str] = set()
        carried_store = state.get("carried_reused_tasks") if isinstance(state.get("carried_reused_tasks"), dict) else {}
        state_dirty = False
        progressed = True
        while progressed:
            progressed = False
            for gid, entry in sorted(plan_groups.items()):
                if gid in active_groups:
                    continue
                if any(dep not in active_groups for dep in (entry.get("depends_on") or [])):
                    continue
                tids = list(entry.get("task_ids") or [])
                if not tids:
                    continue
                if not all(_eng().is_task_reused_or_waived(session.tasks.get(tid)) for tid in tids):
                    continue
                reused_tids = [
                    tid for tid in tids
                    if session.tasks[tid].state == TaskStatus.SUCCEEDED
                    and getattr(session.tasks[tid], "delta_tag", None) == "REUSED"
                ]
                if not reused_tids:
                    # Fully waived group (all SKIPPED with waiver=True): no files to materialize.
                    now_iso = _eng().utc_now_iso()
                    state["dispatched"][gid] = {
                        "group_id": gid,
                        "group_kind": entry.get("group_kind", "production"),
                        "status": "MILESTONE_ACTIVE",
                        "waived": True,
                        "task_ids": tids,
                        "activated_at": now_iso,
                        "budget_reserved": {"calls": 0, "cost": 0.0, "settled": True},
                    }
                    active_groups.add(gid)
                    self._emit(
                        session,
                        "E8_MILESTONE_ACTIVE",
                        payload={"group_id": gid, "waived": True, "task_ids": tids},
                    )
                    state_dirty = True
                    progressed = True
                    continue

                # Fully reused group: validate L2 credentials first (fail-closed, never fake-green).
                missing_creds = [
                    tid for tid in reused_tids
                    if not self._is_valid_carried_credential(carried_store.get(tid))
                ]
                if missing_creds:
                    self._downgrade_carried_tasks_locked(
                        session,
                        state,
                        reused_tids,
                        reason=f"复用组 {gid} 缺少完整提交/哈希凭证 ({missing_creds})，已强制重跑。",
                        code="CARRIED_REUSE_EVIDENCE_MISSING",
                    )
                    state_dirty = True
                    continue

                if self.integration_owner == "orchestrator":
                    main_ws = self.workspace_mgr.main_workspace(session.project_id)
                    verified_hashes: Dict[str, str] = {}
                    mismatch_detail = ""
                    for tid in reused_tids:
                        cred = carried_store[tid]
                        for rel_path, expected_sha in (cred.get("file_hashes") or {}).items():
                            full = (main_ws / rel_path).resolve()
                            if not full.is_file():
                                mismatch_detail = f"主仓库缺少复用文件 {rel_path}"
                                break
                            actual_sha = _eng().compute_file_sha256(full)
                            if actual_sha != expected_sha:
                                mismatch_detail = f"复用文件 {rel_path} 哈希漂移 ({actual_sha[:12]} != {expected_sha[:12]})"
                                break
                            verified_hashes[rel_path] = actual_sha
                        if mismatch_detail:
                            break
                    if mismatch_detail:
                        self._downgrade_carried_tasks_locked(
                            session,
                            state,
                            reused_tids,
                            reason=f"复用组 {gid} 主仓库校验未通过: {mismatch_detail}",
                            code="CARRIED_REUSE_HASH_MISMATCH",
                        )
                        state_dirty = True
                        continue

                    first_cred = carried_store[reused_tids[0]]
                    from_spec = str(state.get("carried_from_spec") or first_cred.get("from_spec_version") or "")
                    commit_ref = str(first_cred.get("candidate_commit") or "")
                    now_iso = _eng().utc_now_iso()
                    state["dispatched"][gid] = {
                        "group_id": gid,
                        "group_kind": entry.get("group_kind", "production"),
                        "status": "MILESTONE_ACTIVE",
                        "carried_baseline": True,
                        "carried_from_spec": from_spec,
                        "task_ids": tids,
                        "reused_task_ids": list(reused_tids),
                        "activated_at": now_iso,
                        "budget_reserved": {"calls": 0, "cost": 0.0, "settled": True},
                        "receipt": {
                            "verdict": "TECH_ACCEPTED",
                            "status": "MILESTONE_ACTIVE",
                            "group_id": gid,
                            "candidate_commit": commit_ref,
                            "tree_files": verified_hashes,
                            "carried_from_spec": from_spec,
                            "verification_mode": "carried_baseline",
                        },
                    }
                    active_groups.add(gid)
                    self._emit(
                        session,
                        "E8_MILESTONE_ACTIVE",
                        payload={
                            "group_id": gid,
                            "carried_baseline": True,
                            "carried_from_spec": from_spec,
                            "candidate_commit": commit_ref,
                        },
                    )
                    state_dirty = True
                    progressed = True
                else:
                    # integration_owner == "execution": NEVER self-activate on L2.
                    if group_id and gid != group_id:
                        continue
                    cur = state["dispatched"].get(gid) or {}
                    if cur.get("status") in (None, "", "TECH_REJECTED", "REWORK_REQUESTED", "DISPATCH_REJECTED"):
                        carried_execution_candidates.add(gid)

        if state_dirty:
            self._refresh_dependencies_locked(session)
            self._save_e1_e8_state(session.project_id, state)
            self.store.save_session(session)
        return carried_execution_candidates

    def _verify_carried_merge_receipt(
        self,
        session: SessionState,
        state: Dict[str, Any],
        gid: str,
        disp: Dict[str, Any],
        payload: Dict[str, Any],
        arts: Dict[str, Any],
    ) -> Tuple[bool, str]:
        receipt = payload.get("carried_merge_receipt")
        if not isinstance(receipt, dict):
            return False, "缺少 carried_merge_receipt"
        expected_sha = str(receipt.get("receipt_sha256") or "")
        body = {k: v for k, v in receipt.items() if k != "receipt_sha256"}
        if not expected_sha or _eng().stable_json_sha256(body) != expected_sha:
            return False, "carried_merge_receipt 摘要校验失败"
        if (
            receipt.get("project_id") != session.project_id
            or receipt.get("spec_version") != session.spec_version
            or receipt.get("group_id") != gid
            or receipt.get("authorization_id") != disp.get("authorization_id")
            or receipt.get("revision_seq") != disp.get("revision_seq")
        ):
            return False, "carried_merge_receipt 项目/版本/组/授权身份不匹配"
        expected_from = str(disp.get("carried_from_spec") or state.get("carried_from_spec") or session.parent_version or "")
        if expected_from and receipt.get("from_spec_version") != expected_from:
            return False, f"from_spec_version 不匹配 ({receipt.get('from_spec_version')} != {expected_from})"
        commit = str(receipt.get("candidate_commit") or "")
        tree = str(receipt.get("candidate_tree") or "")
        if not (commit and len(commit) >= 7 and all(c in "0123456789abcdef" for c in commit.lower())):
            return False, "candidate_commit 无效"
        if not (tree and len(tree) >= 7 and all(c in "0123456789abcdef" for c in tree.lower())):
            return False, "candidate_tree 无效"
        verified_hashes = receipt.get("verified_file_hashes")
        tree_files = receipt.get("tree_files")
        if not isinstance(verified_hashes, dict) or not isinstance(tree_files, dict):
            return False, "缺少 verified_file_hashes 或 tree_files"
        carried_store = state.get("carried_reused_tasks") if isinstance(state.get("carried_reused_tasks"), dict) else {}
        reused_tids = list(disp.get("reused_task_ids") or [])
        if not reused_tids:
            reused_tids = [
                tid for tid in (disp.get("task_ids") or [])
                if tid in session.tasks and getattr(session.tasks[tid], "delta_tag", None) == "REUSED"
            ]
        reported_tids = set(receipt.get("reused_task_ids") or [])
        if not reused_tids or not set(reused_tids) <= reported_tids:
            return False, "reused_task_ids 覆盖不完整"
        for tid in reused_tids:
            cred = carried_store.get(tid)
            if not self._is_valid_carried_credential(cred):
                return False, f"L2 缺少 {tid} 复用凭证"
            art_files = {
                str(f.get("path")): str(f.get("sha256"))
                for f in ((arts.get(tid) or {}).get("files") or [])
                if isinstance(f, dict) and f.get("path")
            }
            for rel_path, expected_file_sha in (cred.get("file_hashes") or {}).items():
                if verified_hashes.get(rel_path) != expected_file_sha:
                    return False, f"复用文件 {rel_path} verified_file_hashes 不匹配"
                if tree_files.get(rel_path) != expected_file_sha:
                    return False, f"复用文件 {rel_path} 未落盘至目标树或哈希漂移"
                if art_files.get(rel_path) != expected_file_sha:
                    return False, f"交付附件 {rel_path} 哈希与复用凭证不匹配"
        return True, ""

    def _try_reload_l3_binding(
        self,
        project_id: str,
        session: SessionState,
        state: Dict[str, Any],
        pending: Dict[str, Any],
    ) -> Tuple[bool, Optional[Dict[str, Any]]]:
        """Attempt one-shot L3 pre-merge binding reconciliation after a stale HTTP 409.

        When L2 switches engine (``force_new_project`` / G1 engine change), L3's
        ``_loaded_projects.json`` may still hold the previous pre-merge engine or
        ``plan_sha256`` binding. Returns ``(True, response_body)`` only when L3
        responds with HTTP 200 OK; any error (older L3 404, already-merged 409,
        network timeout) fails gracefully and returns ``(False, None)``.
        """
        channel = getattr(self, "channel", None)
        if channel is None:
            return False, None
        base_url = str(getattr(channel, "base_url", "") or "").rstrip("/")
        mode = str(getattr(channel, "mode", "") or "").lower()
        if not base_url and mode != "http":
            return False, None
        has_merged = any(
            isinstance(rec, dict) and rec.get("status") in ("MILESTONE_ACTIVE", "TECH_ACCEPTED")
            for rec in (state.get("dispatched") or {}).values()
        )
        if has_merged:
            return False, None

        attachment = pending.get("attachment") if isinstance(pending.get("attachment"), dict) else {}
        handoff_dir = str(attachment.get("handoff_dir") or session.handoff_dir or "")
        engine_plugin_id = attachment.get("engine_plugin_id") or (
            session.tech_profile.engine_plugin_id if session.tech_profile is not None else None
        )
        current_plan_sha256 = (
            ((attachment.get("published_plan") or {}).get("plan_sha256"))
            or (((state.get("plan") or {}).get("published_plan") or {}).get("plan_sha256"))
        )
        api_base = str(getattr(channel, "_api_base", "") or "").rstrip("/")
        if not api_base:
            if not base_url:
                return False, None
            api_base = f"{base_url}/api" if base_url.endswith("/execution") else f"{base_url}/execution/api"
        url = f"{api_base}/projects/{quote(str(project_id), safe='')}/reload-binding"
        body = {
            "handoff_dir": handoff_dir,
            "engine_plugin_id": engine_plugin_id,
            "plan_sha256": current_plan_sha256,
        }
        try:
            req = Request(
                url,
                data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json", "Accept": "application/json"},
                method="POST",
            )
            with urlopen(req, timeout=8.0) as resp:
                status = getattr(resp, "status", None)
                if status is None:
                    status = resp.getcode()
                raw = resp.read()
                if int(status or 0) != 200:
                    return False, None
                parsed: Dict[str, Any] = {}
                if raw:
                    try:
                        loaded = json.loads(raw.decode("utf-8"))
                        if isinstance(loaded, dict):
                            parsed = loaded
                    except Exception:
                        parsed = {}
                return True, parsed
        except HTTPError as exc:
            try:
                exc.close()
            except Exception:
                pass
            _eng().logger.info(
                "L3 reload-binding declined [project=%s http=%s url=%s]",
                project_id,
                exc.code,
                url,
            )
            return False, None
        except (URLError, TimeoutError, ConnectionError, OSError) as exc:
            _eng().logger.info(
                "L3 reload-binding skipped [project=%s url=%s]: %s",
                project_id,
                url,
                exc,
            )
            return False, None
        except Exception as exc:
            _eng().logger.warning(
                "L3 reload-binding unexpected error [project=%s url=%s]: %s",
                project_id,
                url,
                exc,
            )
            return False, None

    def dispatch_ready_groups(self, project_id: str, *, group_id: Optional[str] = None) -> Dict[str, Any]:
        """Lock QA acceptance scenarios for SYS tasks, then issue E1_DISPATCH authorizations to L3.

        Direct Python callers keep the synchronous contract (all ready groups dispatched before
        returning). Scenario authoring is the only phase that may run outside ``self._lock``:
        missing scenarios surface through an internal sentinel, are authored under a per-project
        authoring mutex, then the locked pass is re-entered so the dispatch decision is always
        recomputed against fresh session/state.
        """
        authored: Dict[str, Dict[str, Any]] = {}
        while True:
            try:
                result = self._dispatch_ready_groups_locked(project_id, group_id=group_id, authored=authored)
                failures = [res["failure"] for res in authored.values() if "failure" in res]
                if failures:
                    result["scenario_authoring_errors"] = failures
                    for failure in failures:
                        result.setdefault("dispatch_blockers", {}).setdefault(
                            failure["group_id"], {"stage": "scenario_authoring"}
                        ).setdefault("failures", []).append(failure)
                return result
            except _ScenarioAuthoringRequired as need:
                self._author_scenarios_for_dispatch(need, authored)

    def _dispatch_ready_groups_locked(
        self, project_id: str, *, group_id: Optional[str], authored: Dict[str, Dict[str, Any]]
    ) -> Dict[str, Any]:
        with self._lock:
            session = self._load_session(project_id)
            if session.project_state != ProjectState.RUNNING:
                raise OrchestratorError("ERR_PROJECT_NOT_RUNNING", f"项目处于 {session.project_state.value}，无法派发 E1。")
            bundle = self._get_bundle(session)
            state = self._load_e1_e8_state(session, bundle)
            # 第 8 项：已落盘的待发事件（发送后回包丢失/进程中断）必须能重送，
            # 不受新派单预算守卫拦截——其预算预留已在首次发送前持久化。
            pending_gids = {
                gid
                for gid, rec in state["dispatched"].items()
                if rec.get("status") == "DISPATCH_PENDING"
                and isinstance(rec.get("pending_event"), dict)
                and gid in state["plan"]["groups"]
                and (not group_id or gid == group_id)
            }
            ok_budget, budget_reason = self.guard.can_dispatch(session.budget)
            budget_blocked = not ok_budget
            if budget_blocked and not pending_gids:
                exhausted, exhaustion_reason = self._budget_usage_exhausted(session.budget)
                if exhausted:
                    session.project_state = _eng().transition_project_state(session.project_state, ProjectState.PAUSED)
                    self._send_execution_control(
                        project_id,
                        session.spec_version,
                        action="PAUSE",
                        reason=exhaustion_reason,
                        decided_by="orchestrator",
                    )
                    self.store.save_session(session)
                    self._emit(session, "BUDGET_EXHAUSTED", payload={"reason": exhaustion_reason})
                    return {"dispatched_groups": [], "paused": True, "reason": exhaustion_reason}
                # 剩余预算已被在途组预留，不要把项目误判为预算耗尽；
                # 继续走就绪判定以返回各组真实阻断原因（依赖未就绪优先 readiness，
                # 就绪组才标记 budget），真正派发时仍受 budget_blocked 拦截。

            if state.get("paused_by_control"):
                return {"dispatched_groups": [], "paused": True}

            self._refresh_dependencies_locked(session)
            if (
                self._acceptance_governance_config().get("executable_xinteg_enabled")
                and self._activate_xintegr_locked(session, e1_state=state)
            ):
                self._refresh_dependencies_locked(session)
                self.store.save_session(session)
            plan_groups = state["plan"]["groups"]
            architecture = self._get_architecture(project_id, session.spec_version)
            desc_state = self._descoping_state(project_id, session.spec_version) if architecture is not None else None
            active_groups = {
                gid for gid, rec in state["dispatched"].items() if rec.get("status") == "MILESTONE_ACTIVE"
            }
            carried_execution_candidates = self._reconcile_carried_and_waived_groups_locked(
                session,
                bundle,
                state,
                plan_groups,
                active_groups,
                group_id=group_id,
            )
            _dispatched_for_budget = state.get("dispatched") or {}

            def _is_unfinished_plan_group(pgid: str, pentry: Any) -> bool:
                rec = _dispatched_for_budget.get(pgid) or {}
                if isinstance(rec, dict):
                    if rec.get("status") == "MILESTONE_ACTIVE":
                        return False
                    if rec.get("cancelled") or rec.get("canceled"):
                        return False
                    if str(rec.get("status") or "").upper() in {
                        "CANCELLED", "CANCELED", "ABANDONED", "REVOKED",
                    }:
                        return False
                if isinstance(pentry, dict) and (pentry.get("cancelled") or pentry.get("canceled")):
                    return False
                group_tids = list((pentry or {}).get("task_ids") or []) if isinstance(pentry, dict) else []
                if group_tids and all(
                    _eng().is_task_reused_or_waived(session.tasks.get(_tid))
                    or (
                        session.tasks.get(_tid) is not None
                        and session.tasks[_tid].state == TaskStatus.SKIPPED
                    )
                    for _tid in group_tids
                ):
                    return False
                return True

            remaining_unfinished_groups = sum(
                1
                for _pgid, _pentry in plan_groups.items()
                if _is_unfinished_plan_group(_pgid, _pentry)
            )
            # R-02 vertical slice gate: until the pilot slice passes its exit criteria,
            # expansion groups MUST NOT receive new dispatch authorization through
            # this normal entry. Already-emitted pending events are re-sent below
            # (authorization already exists) so work in flight is never stranded.
            pilot_gate = self._pilot_gate_snapshot(session, state, architecture)
            pilot_blocked_gids: set = set()
            if pilot_gate is not None and not pilot_gate.get("allowed"):
                pilot_blocked_gids = {str(g) for g in (pilot_gate.get("blocked_groups") or [])}

            blockers: Dict[str, Any] = {}
            candidates: List[Dict[str, Any]] = []
            for gid, entry in sorted(plan_groups.items()):
                if group_id and gid != group_id:
                    continue
                if gid in pending_gids:
                    # 待发重送：授权已发出（或可能已发出），任务状态已是 RUNNING，
                    # 不再走就绪/尝试次数检查，原样重送落盘的待发事件。
                    candidates.append(entry)
                    continue
                # Failed tasks block their entire group for this invocation only.
                if any("failure" in authored.get(tid, {}) for tid in entry["task_ids"]):
                    continue
                cur = state["dispatched"].get(gid)
                cur_rework = (
                    cur.get("rework")
                    if isinstance(cur, dict) and isinstance(cur.get("rework"), dict)
                    else {}
                )
                is_rework_reauth = bool(
                    isinstance(cur, dict)
                    and (
                        is_l3_reject_total_rework(cur)
                        or (
                            str(cur.get("status") or "") in (
                                "REWORK_REQUESTED", "DISPATCH_REJECTED",
                            )
                            and bool(cur.get("rework_task_ids"))
                        )
                    )
                )
                if gid in pilot_blocked_gids and not is_rework_reauth:
                    # R-02 expansion gate guards new expansion grants only: a
                    # legal rework re-authorization of an already approved
                    # group must not deadlock behind pilot tasks being reworked.
                    blockers[gid] = {"stage": "pilot", "reason": pilot_gate.get("reason")}
                    # 扩面组在切片通过前不获得授权（不是隐藏：返回明确状态/停因）。
                    continue
                if gid in carried_execution_candidates:
                    # Batch B (#09): 全复用组在 integration_owner=execution 模式下必须
                    # 发送 0-Token 复用基线物化授权至 L3，由 L3 验真物化并回传
                    # carried_merge_receipt 后才置 MILESTONE_ACTIVE，不走普通 LLM 预算。
                    candidates.append(entry)
                    continue
                if cur and cur.get("status") not in (
                    "TECH_REJECTED", "REWORK_REQUESTED", "DISPATCH_REJECTED",
                ):
                    continue
                rework_ids = set(cur.get("rework_task_ids") or []) if cur else set()
                replaces_inflight = bool(
                    cur and (
                        cur.get("criteria_change_id")
                        or (
                            cur.get("status") == "REWORK_REQUESTED"
                            and (
                                cur_rework.get("source") == "l3_reject_total"
                                or bool(cur.get("rework_task_ids"))
                            )
                        )
                    )
                )
                is_ready = _eng().group_is_ready(
                    session, entry, active_groups, rework_ids=rework_ids or None,
                    replaces_inflight=replaces_inflight,
                )
                if not is_ready:
                    blockers[gid] = {
                        "stage": "readiness",
                        "missing_active_groups": sorted(set(entry.get("depends_on", [])) - active_groups),
                        "task_states": {t: session.tasks[t].state.value if t in session.tasks else "MISSING"
                                        for t in entry["task_ids"]},
                    }
                    continue
                if budget_blocked:
                    blockers[gid] = {"stage": "budget", "reason": budget_reason}
                    continue
                max_attempts = self._max_attempts()
                if any(
                    (session.tasks.get(tid) is not None)
                    and session.tasks[tid].attempts_failed >= max_attempts
                    for tid in (rework_ids or entry["task_ids"])
                ):
                    blockers[gid] = {"stage": "attempts", "limit": max_attempts,
                                     "attempts": {t: session.tasks[t].attempts_failed for t in entry["task_ids"]}}
                    continue
                candidates.append(entry)

            # 正式未冻结批次（新批次或旧批次迁移）即使暂无就绪候选，也要
            # 先著写场景并返回批准提案，否则批准入口永远等不到（联调组
            # 就绪时才暴露，届时合流已被冻结门拦死）。
            _formal_unfrozen = (self.integration_owner == "execution"
                                and not self.is_mock_mode()
                                and _eng().approved_scenario_files(
                                    state["plan"].get("published_plan")) is None)
            if not candidates and not _formal_unfrozen:
                result: Dict[str, Any] = {"dispatched_groups": []}
                if blockers:
                    result["dispatch_blockers"] = blockers
                if pilot_gate is not None and not pilot_gate.get("allowed"):
                    result.update(
                        {
                            "status": pilot_gate.get("status"),
                            "reason": pilot_gate.get("reason"),
                            "blocked_groups": sorted(pilot_blocked_gids),
                            "pilot_gate": pilot_gate,
                        }
                    )
                return result

            # v6: CPM-aware dispatch order (lowest slack first) when the architecture plan is active.
            if architecture is not None:
                def _group_priority(entry: Dict[str, Any]) -> Any:
                    keys = [
                        _eng().dispatch_priority_key(session.tasks[tid], session.lead_pillars)
                        for tid in entry["task_ids"]
                        if tid in session.tasks
                    ]
                    return (min(keys) if keys else (1e9, 9, 99, entry["group_id"]), entry["group_id"])

                candidates.sort(key=_group_priority)

            # Lock-independent QA scenarios must exist on main for SYS tasks in candidates before
            # dispatching E1. Detection happens here under the lock; actual authoring (possibly a
            # slow LLM call) happens outside it via the _ScenarioAuthoringRequired sentinel.
            qa_cfg = self.qa_registry.get_qa_spec()
            scenario_map: Dict[str, List[Dict[str, Any]]] = {}
            missing_authoring: List[Dict[str, Any]] = []
            formal = self.integration_owner == "execution" and not self.is_mock_mode()
            published = state["plan"].get("published_plan")
            frozen = _eng().approved_scenario_files(published) if formal else None
            if frozen is not None:
                _eng().require_frozen_context(published, session, bundle)
                local_check_config = _eng().build_project_check_config(session, bundle, self.config, self.base_dir)
                basis = _eng().published_acceptance_evidence(published)
                if local_check_config["config_sha256"] != basis["check_config_sha256"]:
                    raise OrchestratorError("ERR_ACCEPTANCE_CHECK_DRIFT", "检查配置已变更，请重新批准验收版本。")
            author_groups = plan_groups.values() if formal and frozen is None else candidates
            for entry in author_groups:
                if entry["group_id"] in pending_gids:
                    continue  # 待发事件内容已锁定，重送不重新著场景
                for tid in entry["task_ids"]:
                    task = session.tasks[tid]
                    if task.kind == TaskKind.SYS and task.req_id:
                        if frozen is not None:
                            rel = f"{_eng().get_scenario_dir(task.req_id)}index.yaml"
                            scenario_map[tid] = yaml.safe_load(frozen[rel]["content"])["scenarios"]
                            continue
                        main_root = self.workspace_mgr.main_workspace(project_id)
                        sys_item = next(
                            d for d in bundle.system_requirements.stage_deliverables if d.req_id == task.req_id
                        )
                        assert session.state_events is not None
                        # L2-3: a scenario bundle written for an older --spec-version is
                        # stale and must be re-authored (coverage-grounded) before E1.
                        inspection = _eng().inspect_scenario_bundle(
                            main_root,
                            sys_item,
                            session.state_events,
                            spec_version=session.spec_version,
                        )
                        existing_sc = inspection["scenarios"] if inspection["fresh"] else []
                        if existing_sc:
                            scenario_map[tid] = [s.model_dump(mode="json") for s in existing_sc]
                        elif tid in authored and "specs" in authored[tid]:
                            # Already authored earlier in this call but nothing landed on disk:
                            # reuse the returned specs instead of invoking the LLM again.
                            task.scenario_paths = authored[tid]["rels"]
                            scenario_map[tid] = [s.model_dump(mode="json") for s in authored[tid]["specs"]]
                        elif tid not in authored:
                            missing_authoring.append(
                                {
                                    "group_id": entry["group_id"],
                                    "task_id": tid,
                                    "req_id": task.req_id,
                                    "sys_item": sys_item,
                                    "reason": inspection["reason"],
                                }
                            )
            if missing_authoring:
                assert session.state_events is not None
                raise _ScenarioAuthoringRequired(
                    project_id=project_id,
                    workspace=self.workspace_mgr.main_workspace(project_id),
                    bundle=bundle,
                    state_events=session.state_events,
                    qa_cfg=qa_cfg,
                    is_mock_mode=self.is_mock_mode(),
                    spec_version=session.spec_version,
                    items=missing_authoring,
                )

            if formal and frozen is None:
                if any("failure" in result for result in authored.values()):
                    return {"dispatched_groups": [], "paused": False, "scenario_approval_required": True}
                files = self._scenario_approval_files(session, bundle, plan_groups)
                return {"dispatched_groups": [], "paused": False, "scenario_approval_required": True,
                        "manifest_sha256": _eng().stable_json_sha256(files),
                        "scenario_files": {path: file["sha256"] for path, file in files.items()},
                        "dispatch_blockers": blockers}

            _, head_commit, _, _ = self._git_head_and_tree(project_id)
            dispatched_ids: List[str] = []
            budget_limited = budget_blocked
            budget_limit_reason = budget_reason if budget_blocked else ""

            dispatch_errors = []

            reconcile_attempted = False

            def send_pending(record):
                nonlocal reconcile_attempted
                pending = record["pending_event"]
                last_exc: Optional[Exception] = None
                for attempt in range(2):
                    try:
                        self.channel.send_event(
                            project_id, session.spec_version, "group_dispatched",
                            pending["payload"], attachment=pending.get("attachment") or {},
                            event_id=pending["event_id"], emitted_at=pending.get("emitted_at"),
                        )
                        if attempt == 1:
                            record["binding_reconciled_at"] = _eng().utc_now_iso()
                        record.pop("last_dispatch_error", None)
                        return True
                    except Exception as exc:
                        last_exc = exc
                        http_status = (
                            exc.details.get("http_status")
                            if isinstance(exc, OrchestratorError) and isinstance(exc.details, dict)
                            else None
                        )
                        is_conflict = (
                            http_status == 409
                            or (getattr(exc, "code", None) == "ERR_EXEC_CONFLICT" and http_status is None)
                        )
                        if attempt == 0 and not reconcile_attempted and is_conflict:
                            reconcile_attempted = True
                            reloaded, reload_resp = self._try_reload_l3_binding(
                                project_id, session, state, pending
                            )
                            if reloaded:
                                _eng().logger.info(
                                    "L3 pre-merge binding auto-reconciled [project=%s group=%s]; retrying E1 dispatch",
                                    project_id,
                                    record["group_id"],
                                )
                                self._emit(
                                    session,
                                    "L3_BINDING_AUTO_RECONCILED",
                                    payload={
                                        "group_id": record["group_id"],
                                        "event_id": pending["event_id"],
                                        "engine_plugin_id": (pending.get("attachment") or {}).get("engine_plugin_id"),
                                        "plan_sha256": ((pending.get("attachment") or {}).get("published_plan") or {}).get("plan_sha256"),
                                        "reloaded": True,
                                        **({"response": self.guard.redact_obj(reload_resp)} if isinstance(reload_resp, dict) and reload_resp else {}),
                                    },
                                )
                                continue
                        break
                assert last_exc is not None
                err_code = getattr(last_exc, "code", type(last_exc).__name__)
                err_msg = str(last_exc)[:1000]
                is_channel_mismatch = err_code == "ERR_EXEC_CHANNEL" and "不匹配" in err_msg
                http_status = last_exc.details.get("http_status") if isinstance(last_exc, OrchestratorError) else None
                deterministic_reject = (
                    is_channel_mismatch
                    or err_code == "ERR_EXEC_CHANNEL"
                    or http_status in (400, 409, 422)
                    or (err_code == "ERR_EXEC_CONFLICT" and http_status is None)
                )
                error = self.guard.redact_obj({
                    "group_id": record["group_id"], "event_id": pending["event_id"],
                    "authorization_id": record["authorization_id"], "at": _eng().utc_now_iso(),
                    "code": err_code,
                    "message": err_msg, "retryable": not is_channel_mismatch and not deterministic_reject,
                    "http_status": http_status,
                })
                _eng().logger.warning(
                    "E1 派单失败 [project=%s group=%s code=%s]: %s",
                    project_id,
                    record["group_id"],
                    error["code"],
                    error["message"],
                )
                record["last_dispatch_error"] = error
                dispatch_errors.append(error)
                if deterministic_reject:
                    # 确定性业务/协议拒绝：不再永久停在 DISPATCH_PENDING 锁死预留，
                    # 标记为显式失败态并立即释放该组预算预留；网络超时/5xx 瞬态
                    # 仍保留 DISPATCH_PENDING 以支持重启后同事件重送。
                    record["status"] = "DISPATCH_REJECTED"
                    record["dispatch_rejected_at"] = _eng().utc_now_iso()
                    record.pop("pending_event", None)
                    for _tid in record.get("task_ids") or []:
                        _t = session.tasks.get(_tid)
                        if _t is not None and _t.state == TaskStatus.RUNNING:
                            _t.state = TaskStatus.READY
                    if record.get("carried_baseline"):
                        self._downgrade_carried_tasks_locked(
                            session,
                            state,
                            list(record.get("task_ids") or []),
                            reason=f"L3 拒绝复用基线物化 ({err_code}): {err_msg}",
                            code="CARRIED_BASELINE_REJECTED_FALLBACK_RERUN",
                        )
                    self._release_group_budget_reservation(
                        session, state, str(record.get("group_id") or "")
                    )
                self._save_e1_e8_state(project_id, state)
                self.store.save_session(session)
                self._emit(session, "E1_GROUP_DISPATCH_FAILED", payload=error)
                return False

            for idx, entry in enumerate(candidates):
                if entry["group_id"] in pending_gids:
                    # 重送落盘的待发事件：复用事件 ID 与授权 ID，不重复预留预算。
                    # 执行层已接单时按 event_id/授权判重，未接单时正常建单。
                    gid = entry["group_id"]
                    rec = state["dispatched"][gid]
                    # v6.3 selective rework: a resent rework dispatch must not
                    # flip already-approved siblings back to RUNNING.
                    resent_rework_ids = set(rec.get("rework_task_ids") or [])
                    for tid in entry["task_ids"]:
                        if resent_rework_ids and tid not in resent_rework_ids:
                            continue
                        if tid in session.tasks and not _eng().is_task_reused_or_waived(session.tasks[tid]):
                            session.tasks[tid].state = TaskStatus.RUNNING
                    if not send_pending(rec):
                        continue
                    rec["status"] = "DISPATCHED"
                    rec.pop("pending_event", None)
                    rec["resent_at"] = _eng().utc_now_iso()
                    dispatched_ids.append(gid)
                    self._emit(
                        session,
                        "E1_GROUP_DISPATCHED",
                        payload={"group_id": gid, "group_kind": entry.get("group_kind"), "task_ids": entry["task_ids"], "authorization_id": rec.get("authorization_id"), "resent": True},
                    )
                    self._save_e1_e8_state(project_id, state)
                    self.store.save_session(session)
                    continue
                gid = entry["group_id"]
                is_full_carried = gid in carried_execution_candidates
                carried_store = state.get("carried_reused_tasks") if isinstance(state.get("carried_reused_tasks"), dict) else {}
                raw_reused_tids = [
                    tid for tid in entry["task_ids"]
                    if tid in session.tasks
                    and session.tasks[tid].state == TaskStatus.SUCCEEDED
                    and getattr(session.tasks[tid], "delta_tag", None) == "REUSED"
                ]
                reused_tids: List[str] = []
                for _rtid in raw_reused_tids:
                    _cred = carried_store.get(_rtid)
                    if self._is_valid_carried_credential(_cred):
                        reused_tids.append(_rtid)
                    else:
                        self._downgrade_carried_tasks_locked(
                            session,
                            state,
                            [_rtid],
                            reason=f"复用任务 {_rtid} 缺少完整哈希/提交凭证，已降级重跑。",
                            code="CARRIED_REUSE_EVIDENCE_MISSING",
                        )
                        is_full_carried = False

                if is_full_carried:
                    slice_calls = 0
                    slice_cost = 0.0
                else:
                    candidates_left = max(1, len(candidates) - idx)
                    denom = max(candidates_left, remaining_unfinished_groups)
                    if session.budget.calls_cap > 0:
                        calls_left = session.budget.calls_cap - session.budget.calls_used - session.budget.calls_reserved
                    else:
                        calls_left = 2000
                    if session.budget.cost_cap > 0:
                        cost_left = round(
                            session.budget.cost_cap - session.budget.cost_used - session.budget.cost_reserved, 6
                        )
                    else:
                        cost_left = 50.0
                    if calls_left <= 0 or cost_left <= 0:
                        budget_limited = True
                        budget_limit_reason = "项目剩余预算已被在途任务预留"
                        break
                    slice_calls = max(1, int(calls_left) // denom)
                    slice_cost = round(float(cost_left) / denom, 6)
                    if slice_cost <= 0.0:
                        # 极小剩余预算下也保持正数份额（不超过剩余预算），避免
                        # reserve_dispatch 被 0 成本绕过或切片检查失真。
                        slice_cost = min(round(float(cost_left), 6), 0.000001)
                        if slice_cost <= 0.0:
                            slice_cost = float(cost_left) if cost_left > 0 else 0.000001
                    ok_reserve, reserve_reason = self.guard.reserve_dispatch(
                        session.budget, est_calls=slice_calls, est_cost=slice_cost
                    )
                    if not ok_reserve:
                        budget_limited = True
                        budget_limit_reason = reserve_reason
                        break
                auth_id = str(uuid4())
                task_contexts: Dict[str, Any] = {}
                write_scopes: Dict[str, List[str]] = {}
                prev_rec = state["dispatched"].get(entry["group_id"]) or {}
                prev_status = str(prev_rec.get("status") or "")
                accepted_authorization_id = (
                    prev_rec.get("accepted_authorization_id")
                    or prev_rec.get("rework_previous_authorization_id")
                )
                if prev_rec.get("authorization_id") and prev_status != "DISPATCH_REJECTED":
                    # A converted failed greenfield re-dispatch may still carry
                    # the rejected auth in authorization_id; prefer the explicit
                    # L3-accepted auth recorded from the revocation receipt.
                    if not (
                        prev_status == "REWORK_REQUESTED"
                        and prev_rec.get("rework_previous_authorization_id")
                        and accepted_authorization_id
                    ):
                        accepted_authorization_id = prev_rec["authorization_id"]
                last_delivery_meta = (
                    prev_rec.get("last_delivery_meta")
                    or prev_rec.get("delivery_meta")
                )
                last_delivery_meta = (
                    deepcopy(last_delivery_meta)
                    if isinstance(last_delivery_meta, dict) and last_delivery_meta
                    else None
                )
                rework_ids = set(prev_rec.get("rework_task_ids") or [])
                prev_l2_reports = _eng()._l2_reports_from_receipt(prev_rec.get("receipt"))
                if not prev_l2_reports:
                    prev_l2_reports = prev_rec.get("previous_l2_reports")
                for tid in entry["task_ids"]:
                    task = session.tasks[tid]
                    policy = (entry.get("item_policies") or {}).get(tid) or {}
                    scope = list(policy.get("write_scope") or task.writable_paths)
                    write_scopes[tid] = scope
                    active_seam_contract = self._load_acceptance_contract(state)
                    seam_constraints = _eng().build_seam_constraints_for_task(
                        active_seam_contract, tid, group_id=gid
                    )
                    ctx = _eng().pack_task_context(session, bundle, task, scenario_payloads=scenario_map.get(tid, []),
                                            published_plan=state["plan"].get("published_plan"),
                                            seam_constraints_readonly=seam_constraints or None)
                    ctx["writable_paths"] = scope
                    task_contexts[tid] = ctx
                    # v6.3 + Batch B (#09): only actionable tasks enter RUNNING;
                    # already-approved rework siblings, REUSED+SUCCEEDED tasks,
                    # and SKIPPED(waiver) tasks keep their satisfied states.
                    if (
                        not is_full_carried
                        and not _eng().is_task_reused_or_waived(task)
                        and (not rework_ids or tid in rework_ids)
                    ):
                        task.state = TaskStatus.RUNNING

                budget_slice = {
                    "calls_cap": slice_calls,
                    "cost_cap": slice_cost,
                    "per_attempt_call_cap": session.budget.per_attempt_call_cap,
                }
                manifest_payload = {
                    "authorization_id": auth_id,
                    "revision_seq": state["plan"]["revision_seq"],
                    "groups": [entry],
                }
                e1_payload = {
                    "group_id": gid,
                    "group_kind": entry.get("group_kind", "production"),
                    "authorization_id": auth_id,
                    "revision_seq": state["plan"]["revision_seq"],
                    "manifest": manifest_payload,
                    "budget_slice": budget_slice,
                    "reuse_groups": entry.get("reuse_groups", []),
                }
                carried_from_spec = ""
                if reused_tids:
                    carried_from_spec = str(
                        state.get("carried_from_spec")
                        or session.parent_version
                        or (carried_store.get(reused_tids[0]) or {}).get("from_spec_version")
                        or ""
                    )
                    e1_payload["reused_task_ids"] = sorted(reused_tids)
                    e1_payload["carried_baseline"] = {
                        "from_spec_version": carried_from_spec,
                        "reused_task_ids": sorted(reused_tids),
                        "full_group_reused": bool(is_full_carried),
                    }
                arch_directive = quality_directives = None
                if architecture is not None and desc_state is not None:
                    arch_directive = _eng().build_architecture_directive(architecture, entry["task_ids"])
                    quality_directives = _eng().descoping_mod.quality_directives(
                        architecture, desc_state, task_ids=list(entry["task_ids"])
                    )
                    e1_payload["architecture_directive"] = arch_directive
                    e1_payload["quality_directives"] = quality_directives
                if architecture is not None or self._delegation_config()["mode"] == "delegated":
                    e1_payload["delivery_directive"] = _eng().build_delivery_directive(
                        group_id=gid,
                        group_kind=str(entry.get("group_kind", "production")),
                        task_ids=list(entry["task_ids"]),
                        spec_version=session.spec_version,
                        spec_commit=str(head_commit or ""),
                        architecture_directive=arch_directive,
                        quality_directives=quality_directives,
                        config=self.config,
                    )
                    e1_payload["capabilities"] = ["delivery-directive/v1"]
                    if arch_directive is not None:
                        e1_payload["capabilities"][:0] = ["arch-directive/v1", "quality-directives/v1"]
                if rework_ids:
                    prev_evidence = (
                        ((prev_rec.get("receipt") or {}).get("failure") or {}).get("evidence") or {}
                        if isinstance(prev_rec.get("receipt"), dict)
                        else {}
                    )
                    e1_payload["rework_directive"] = {
                        "task_ids": sorted(rework_ids),
                        "failed_task_ids": sorted(rework_ids),
                        "l2_feedback": (
                            prev_rec.get("rework_feedback")
                            or prev_evidence.get("l2_feedback")
                            or {}
                        ),
                    }
                    prev_rework = (
                        prev_rec.get("rework")
                        if isinstance(prev_rec.get("rework"), dict)
                        else {}
                    )
                    if prev_rework.get("release_rework_id"):
                        # previous_authorization_id must be the authorization L3
                        # actually accepted (receipt-bound), never a failed
                        # DISPATCH_REJECTED authorization_id.
                        previous_auth = (
                            prev_rec.get("rework_previous_authorization_id")
                            or prev_rework.get("previous_authorization_id")
                            or accepted_authorization_id
                        )
                        if not previous_auth and prev_status != "DISPATCH_REJECTED":
                            previous_auth = prev_rec.get("authorization_id")
                        directive = {
                            "release_rework_id": prev_rework["release_rework_id"],
                            "rework_generation": prev_rework.get("rework_generation"),
                        }
                        if previous_auth:
                            directive["previous_authorization_id"] = previous_auth
                        e1_payload["rework_directive"].update(directive)
                    if prev_rec.get("criteria_change_id"):
                        e1_payload["rework_directive"]["criteria_change_id"] = prev_rec["criteria_change_id"]
                tech_commit = None if entry.get("group_kind") == "bootstrap" else (
                    session.tasks["TECH-001"].last_commit if "TECH-001" in session.tasks and session.tasks["TECH-001"].last_commit else head_commit
                )
                ext_tasks: Dict[str, Any] = {}
                for ext_id in entry.get("external_tasks") or []:
                    et = session.tasks.get(ext_id)
                    if et and et.last_commit:
                        ext_tasks[ext_id] = {
                            "commit": et.last_commit,
                            "artifacts": [a.model_dump(mode="json") for a in et.artifacts],
                        }
                attachment = {
                    "handoff_dir": session.handoff_dir,
                    "engine_plugin_id": (
                        session.tech_profile.engine_plugin_id if session.tech_profile is not None else None
                    ),
                    "engine_selection_source": (
                        session.tech_profile.engine_selection_source if session.tech_profile is not None else None
                    ),
                    "baseline": _eng().stable_json_sha256(
                        {
                            "canonical_sha256": session.canonical_sha256,
                            "contracts": session.contract_sha256,
                            "tech_base": tech_commit,
                        }
                    ),
                    "head_commit": head_commit,
                    "tech_commit": tech_commit,
                    "external_tasks": ext_tasks,
                    "write_scopes": write_scopes,
                    "task_contexts": task_contexts,
                }
                if reused_tids:
                    attachment["carried_reused_tasks"] = {
                        tid: deepcopy(carried_store[tid]) for tid in reused_tids
                    }
                    if carried_from_spec:
                        attachment["parent_version"] = carried_from_spec
                if state["plan"].get("published_plan"):
                    attachment["published_plan"] = state["plan"]["published_plan"]
                elif state["plan"].get("architecture_hash"):
                    production = {
                        group_id: {"gdd_ref": group["gdd_ref"], "task_ids": group["task_ids"]}
                        for group_id, group in state["plan"]["groups"].items()
                        if group["group_kind"] == "production"
                    }
                    attachment["grouping_projection"] = {
                        "groups": production,
                        "task_edges": {
                            tid: state["plan"]["task_edges"][tid]
                            for group in production.values() for tid in group["task_ids"]
                        },
                    }
                # 第 8 项：按任务组先持久化待发事件（含事件 ID、授权 ID、
                # 整封 payload/attachment 与预算预留），再发送。回包丢失或
                # 后续组出错时，磁盘上已有记录，重送复用同一事件/授权，
                # 执行层判重而非拒绝新授权；逐组落盘，不再批量保存。
                event_id = str(uuid4())
                emitted_at = _eng().utc_now_iso()
                record = {
                    "group_id": gid,
                    "group_kind": entry.get("group_kind", "production"),
                    "gdd_ref": entry.get("gdd_ref"),
                    "architecture_module_id": entry.get("architecture_module_id"),
                    "authorization_id": auth_id,
                    "event_id": event_id,
                    "revision_seq": state["plan"]["revision_seq"],
                    **({"acceptance_binding": {
                        "plan_sha256": attachment["published_plan"]["plan_sha256"],
                        "acceptance_basis_sha256":
                            attachment["published_plan"]["acceptance"]["acceptance_basis_sha256"],
                    }} if (attachment.get("published_plan", {}).get("acceptance", {}).get(
                        "acceptance_basis", {}).get("acceptance_contract")) else {}),
                    "status": "DISPATCH_PENDING",
                    "dispatched_at": emitted_at,
                    "budget_slice": budget_slice,
                    "budget_reserved": {
                        "calls": slice_calls,
                        "cost": slice_cost,
                        "settled": bool(is_full_carried),
                    },
                    "baseline": attachment["baseline"],
                    "task_ids": list(entry["task_ids"]),
                    **(
                        {"accepted_authorization_id": accepted_authorization_id}
                        if accepted_authorization_id else {}
                    ),
                    **(
                        {"last_delivery_meta": last_delivery_meta}
                        if last_delivery_meta else {}
                    ),
                    **({"reused_task_ids": sorted(reused_tids)} if reused_tids else {}),
                    **(
                        {"carried_baseline": True, "carried_from_spec": carried_from_spec}
                        if is_full_carried
                        else {}
                    ),
                    **({"rework_task_ids": sorted(rework_ids)} if rework_ids else {}),
                    **(
                        {"previous_l2_reports": prev_l2_reports}
                        if isinstance(prev_l2_reports, dict) and prev_l2_reports
                        else {}
                    ),
                    "pending_event": {
                        "event_id": event_id,
                        "emitted_at": emitted_at,
                        "payload": e1_payload,
                        "attachment": attachment,
                    },
                }
                state["dispatched"][gid] = record
                self._save_e1_e8_state(project_id, state)
                self.store.save_session(session)
                # 发送异常时无法区分「未送达」与「已接单但回包丢失」：
                # 保留 DISPATCH_PENDING 与预算预留，下次派发原样重送，
                # 不释放预留、不换新授权。
                if not send_pending(record):
                    continue
                record["status"] = "DISPATCHED"
                record.pop("pending_event", None)
                dispatched_ids.append(gid)
                self._emit(
                    session,
                    "E1_GROUP_DISPATCHED",
                    payload={"group_id": gid, "group_kind": entry.get("group_kind"), "task_ids": entry["task_ids"], "authorization_id": auth_id},
                )
                self._save_e1_e8_state(project_id, state)
                self.store.save_session(session)

            self._save_e1_e8_state(project_id, state)
            self.store.save_session(session)
            result: Dict[str, Any] = {"dispatched_groups": dispatched_ids}
            if blockers:
                result["dispatch_blockers"] = blockers
            if dispatch_errors:
                result["dispatch_errors"] = dispatch_errors
            if budget_limited:
                result.update({"budget_limited": True, "budget_reason": budget_limit_reason, "reason": budget_limit_reason})
            if pilot_gate is not None and not pilot_gate.get("allowed"):
                result["status"] = pilot_gate.get("status")
                result["reason"] = pilot_gate.get("reason")
                result["blocked_groups"] = sorted(pilot_blocked_gids)
                result["pilot_gate"] = pilot_gate
            return result

    def _reject_incoming_message(
        self,
        project_id: str,
        spec_version: str,
        msg_or_id: Any,
        reason: str,
    ) -> bool:
        """Persistently quarantine a protocol-valid but business-invalid L3 message."""
        event = msg_or_id.get("event") if isinstance(msg_or_id, dict) else None
        event_id = (
            (event.get("event_id") if isinstance(event, dict) else None)
            or (msg_or_id.get("event_id") if isinstance(msg_or_id, dict) else None)
            or (msg_or_id if isinstance(msg_or_id, str) else None)
        )
        if not event_id:
            return False
        reject = getattr(self.channel, "reject_incoming", None)
        if callable(reject):
            try:
                reject(project_id, spec_version, msg_or_id, reason)
                return True
            except Exception as exc:
                _eng().logger.warning(
                    "reject_incoming failed [project=%s event=%s]: %s",
                    project_id,
                    event_id,
                    exc,
                )
        request_fn = getattr(self.channel, "_request", None)
        mark_fn = getattr(self.channel, "_mark_acked", None)
        if callable(request_fn):
            try:
                request_fn(
                    "POST",
                    f"/projects/{project_id}/execution/protocol/reject",
                    {"event_id": event_id, "reason": reason[:500]},
                )
                if callable(mark_fn):
                    sequence = msg_or_id.get("sequence") if isinstance(msg_or_id, dict) else None
                    mark_fn(project_id, spec_version, event_id, sequence if type(sequence) is int else None)
                return True
            except Exception as exc:
                _eng().logger.warning(
                    "protocol/reject RPC failed [project=%s event=%s]: %s",
                    project_id,
                    event_id,
                    exc,
                )
        # Fail-closed: never fall back to ack_incoming when rejection fails,
        # otherwise a business-invalid L3 message would be silently dropped.
        _eng().logger.warning(
            "Unable to quarantine rejected L3 message [project=%s event=%s]; leaving un-acked",
            project_id,
            event_id,
        )
        return False

    def sync_execution(self, project_id: str) -> Dict[str, Any]:
        """Poll E8/E12, then auto-redispatch groups bounced by reject_total (P1-2).

        Redispatch runs outside the sync lock: dispatch may author scenarios
        (slow LLM call) and must not hold ``self._lock`` across it. A group
        that cannot redispatch yet (project not RUNNING, budget, readiness)
        is recorded in ``rework_redispatched`` instead of failing the sync;
        its REWORK_REQUESTED state stays for the next dispatch pass.
        """
        result = self._sync_execution_locked(project_id)
        rework_groups = [str(g) for g in (result.get("rework_groups") or [])]
        for gid in (result.get("recovery_redispatch_groups") or []):
            if gid not in rework_groups:
                rework_groups.append(gid)
        if rework_groups:
            redispatched: Dict[str, Any] = {}
            for gid in rework_groups:
                try:
                    outcome = self.dispatch_ready_groups(project_id, group_id=gid)
                    redispatched[gid] = {
                        "dispatched_groups": outcome.get("dispatched_groups") or [],
                        "dispatch_blockers": outcome.get("dispatch_blockers") or {},
                        "dispatch_errors": outcome.get("dispatch_errors") or [],
                    }
                except OrchestratorError as exc:
                    redispatched[gid] = {"error": exc.code, "message": exc.message}
                except Exception as exc:  # 重派失败不拖垮已完成的同步
                    redispatched[gid] = {"error": type(exc).__name__, "message": str(exc)}
            result["rework_redispatched"] = redispatched
        return result

    def _sync_execution_locked(self, project_id: str) -> Dict[str, Any]:
        """Poll incoming E8 deliveries & E12 status reports from ExecutionChannel."""
        with self._lock:
            session = self._load_session(project_id)
            bundle = self._get_bundle(session)
            state = self._load_e1_e8_state(session, bundle)
            messages, errors = self.channel.poll_incoming(project_id, session.spec_version)
            seen_ids: Dict[str, str] = state.setdefault("seen_event_ids", {})
            rejected_messages: Dict[str, Dict[str, Any]] = state.setdefault("rejected_messages", {})
            received_deliveries: List[str] = []
            ignored_deliveries: List[str] = []
            received_reports = 0
            duplicates = 0

            # 协议层已隔离的毒消息：记录审计并通知 L3 持久标记 rejected，避免反复拉取。
            for perr in list(errors):
                if isinstance(perr, dict) and perr.get("rejected") and perr.get("event_id"):
                    peid = str(perr["event_id"])
                    rejected_messages.setdefault(
                        peid,
                        {"reason": str(perr.get("reason") or "协议校验失败"), "at": _eng().utc_now_iso()},
                    )
                    self._reject_incoming_message(
                        project_id, session.spec_version, peid, str(perr.get("reason") or "协议校验失败")
                    )

            def _reject_business(msg: Dict[str, Any], eid: str, digest: str, reason: str) -> None:
                errors.append({"event_id": eid, "reason": reason, "rejected": True})
                if eid:
                    rejected_messages[eid] = {"digest": digest, "reason": reason, "at": _eng().utc_now_iso()}
                self._reject_incoming_message(project_id, session.spec_version, msg, reason)

            buffered_seam_batches: List[Tuple[str, str, List[Any]]] = []
            for msg in messages:
                ev = msg["event"]
                eid = str(ev.get("event_id") or "")
                digest = str(msg.get("digest") or _eng().stable_json_sha256(ev))
                if eid and eid in seen_ids:
                    if seen_ids[eid] != digest:
                        _reject_business(msg, eid, digest, "远程消息 ID 已绑定其他内容")
                        continue
                    duplicates += 1
                    self.channel.ack_incoming(project_id, session.spec_version, msg)
                    continue

                etype = ev["event_type"]
                payload = ev["payload"]
                attachment = msg.get("attachment") or {}
                if etype == "task_package_delivered":
                    gid = str(payload.get("group_id") or "")
                    disp = state["dispatched"].get(gid)
                    if gid not in state["plan"]["groups"] or not disp:
                        _reject_business(msg, eid, digest, f"未知或未派发的执行组: {gid}")
                        continue
                    if not payload.get("authorization_id") or payload.get("authorization_id") != disp.get("authorization_id"):
                        _reject_business(msg, eid, digest, "E8 交付 authorization_id 与派单授权不匹配")
                        continue
                    binding = disp.get("acceptance_binding")
                    if binding and (payload.get("revision_seq") != disp["revision_seq"]
                                    or any(payload.get(k) != v for k, v in binding.items())):
                        _reject_business(msg, eid, digest, "E8 交付验收依据或计划版本与派单不匹配")
                        continue
                    if payload.get("pending_criteria_changes"):
                        state.setdefault("l3_delivery_pending_criteria_changes", {})[gid] = deepcopy(
                            payload.get("pending_criteria_changes"))
                    arts = attachment.get("artifacts") or {}
                    try:
                        import hashlib
                        from se_contracts.protocol import decode_artifact_entry

                        if not isinstance(arts, dict) or not arts:
                            raise ValueError("E8 交付缺少 artifacts 附件")
                        for tid, art in arts.items():
                            for fentry in art.get("files") or []:
                                raw = decode_artifact_entry(fentry, blob_store=self.channel.blob_store)
                                if hashlib.sha256(raw).hexdigest() != str(fentry.get("sha256") or ""):
                                    raise ValueError(f"交付文件摘要损坏: {fentry.get('path')}")
                        # Require and verify the complete candidate package index.
                        required_pkg = (*DELIVERY_INDEX_FIELDS, "package_sha256")
                        missing_pkg = [k for k in required_pkg if k not in payload]
                        if missing_pkg:
                            raise ValueError(f"E8 交付缺少候选包字段: {missing_pkg}")
                        if not _eng().delivery_index_matches(payload):
                            raise ValueError("E8 交付 package_sha256 校验失败")
                        if "package_revision" in payload and (
                                type(payload["package_revision"]) is not int or payload["package_revision"] < 0):
                            raise ValueError("E8 交付 package_revision 无效")
                    except Exception as exc:
                        _reject_business(msg, eid, digest, str(exc))
                        continue

                    previous = disp.get("delivery_meta") or {}
                    revision = payload.get("package_revision", 0)
                    if (payload["package_sha256"] == previous.get("package_sha256")
                            or (previous.get("package_sha256") and "package_revision" in payload
                                and revision <= previous.get("package_revision", -1))):
                        # Receipt re-issue for the same package (manifest
                        # binding repair, wave51-60 TG-M03): the pending
                        # payload may lack merge_audit_receipt while the
                        # re-emitted delivery carries it.  Refresh the
                        # pending payload instead of dedup-swallowing it.
                        pending = state["pending_deliveries"].get(gid) or {}
                        old_payload = pending.get("delivery_payload") or {}
                        if (disp.get("status") not in ("MILESTONE_ACTIVE", "TECH_ACCEPTED", "REWORK_REQUESTED")
                                and bool(pending)
                                and payload.get("merge_audit_receipt")
                                and not old_payload.get("merge_audit_receipt")):
                            state["pending_deliveries"][gid] = {
                                "delivery_payload": payload,
                                "artifacts": arts,
                                "received_at": _eng().utc_now_iso(),
                            }
                            disp["status"] = "DELIVERED"
                            received_deliveries.append(gid)
                            self._emit(session, "E8_DELIVERY_RECEIVED",
                                       payload={"group_id": gid,
                                                "receipt_reissued": True})
                            if eid:
                                seen_ids[eid] = digest
                            self._save_e1_e8_state(project_id, state)
                            self.channel.ack_incoming(
                                project_id, session.spec_version, msg)
                            continue
                        ignored_deliveries.append(gid)
                        if eid:
                            seen_ids[eid] = digest
                        self._save_e1_e8_state(project_id, state)
                        self.channel.ack_incoming(project_id, session.spec_version, msg)
                        continue
                    # 缺回执补发例外：L2 主动请求补发的同一候选包
                    # （带回执）不是新返工，rework_stop 不得拦截，
                    # 否则补发链在 sync 处被自己拒收（波65-67 实证）。
                    _resend_req = disp.get("receipt_resend_requested") or {}
                    _is_requested_resend = (
                        _resend_req.get("package_sha256") == payload.get("package_sha256")
                        and _resend_req.get("candidate_id") == payload.get("candidate_id")
                        and bool(payload.get("merge_audit_receipt")))
                    if disp.get("rework_stop") and not _is_requested_resend:
                        _reject_business(msg, eid, digest, "E8 返工已停止，须由 L2 重新授权")
                        continue
                    if disp.get("status") in ("MILESTONE_ACTIVE", "REWORK_REQUESTED"):
                        ignored_deliveries.append(gid)
                        if eid:
                            seen_ids[eid] = digest
                        self._save_e1_e8_state(project_id, state)
                        self.channel.ack_incoming(project_id, session.spec_version, msg)
                        continue
                    if previous and disp.get("receipt"):
                        disp.setdefault("previous_receipts", []).append(disp.pop("receipt"))
                    state["pending_deliveries"][gid] = {
                        "delivery_payload": payload,
                        "artifacts": arts,
                        "received_at": _eng().utc_now_iso(),
                    }
                    disp["status"] = "DELIVERED"
                    disp.pop("pending_event", None)
                    disp["delivery_meta"] = {
                        "candidate_id": payload.get("candidate_id"),
                        "package_sha256": payload.get("package_sha256"),
                        "manifest_sha256": payload.get("manifest_sha256"),
                        "baseline": payload.get("baseline"),
                        "package_revision": revision,
                    }
                    if disp.get("carried_baseline") and isinstance(payload.get("carried_merge_receipt"), dict):
                        ok_carried, carried_reason = self._verify_carried_merge_receipt(
                            session, state, gid, disp, payload, arts
                        )
                        if not ok_carried:
                            self._downgrade_carried_tasks_locked(
                                session,
                                state,
                                list(disp.get("task_ids") or []),
                                reason=f"复用基线回执校验失败: {carried_reason}",
                                code="CARRIED_MERGE_RECEIPT_INVALID",
                            )
                            disp["status"] = "TECH_REJECTED"
                            _reject_business(msg, eid, digest, f"复用基线回执校验失败: {carried_reason}")
                            continue
                        carried_receipt = deepcopy(payload["carried_merge_receipt"])
                        disp["status"] = "MILESTONE_ACTIVE"
                        disp.pop("pending_event", None)
                        disp["receipt"] = carried_receipt
                        disp["carried_merge_receipt"] = carried_receipt
                        disp["activated_at"] = carried_receipt.get("merged_at") or _eng().utc_now_iso()
                        disp["delivery_meta"] = {
                            "candidate_id": payload.get("candidate_id"),
                            "package_sha256": payload.get("package_sha256"),
                            "manifest_sha256": payload.get("manifest_sha256"),
                            "baseline": payload.get("baseline"),
                            "package_revision": revision,
                        }
                        for tid in state["plan"]["groups"][gid]["task_ids"]:
                            if tid in session.tasks and session.tasks[tid].state == TaskStatus.SUCCEEDED:
                                session.tasks[tid].last_commit = carried_receipt["candidate_commit"]
                        received_deliveries.append(gid)
                        self._emit(
                            session,
                            "E8_MILESTONE_ACTIVE",
                            payload={
                                "group_id": gid,
                                "carried_baseline": True,
                                "carried_from_spec": carried_receipt.get("from_spec_version"),
                                "candidate_commit": carried_receipt.get("candidate_commit"),
                            },
                        )
                        if eid:
                            seen_ids[eid] = digest
                        self._save_e1_e8_state(project_id, state)
                        self.store.save_session(session)
                        try:
                            self.channel.ack_incoming(project_id, session.spec_version, msg)
                        except Exception as exc:
                            errors.append({"event_id": eid, "reason": f"ACK 落盘失败: {exc}"})
                        continue
                    for tid in state["plan"]["groups"][gid]["task_ids"]:
                        if tid in session.tasks and not (
                            session.tasks[tid].state == TaskStatus.SKIPPED
                            and bool(getattr(getattr(session.tasks[tid], "skip", None), "waiver", False))
                        ):
                            session.tasks[tid].state = TaskStatus.WAITING_VERIFY
                    received_deliveries.append(gid)
                    self._emit(session, "E8_DELIVERY_RECEIVED", payload={"group_id": gid})
                elif etype == "execution_integration_receipt":
                    expected = (state["plan"].get("published_plan") or {}).get("plan_sha256")
                    if (ev["emitted_by"] != "execution" or not expected
                            or payload.get("project_id") != project_id
                            or payload.get("spec_version") != session.spec_version
                            or (payload.get("plan") or {}).get("graph_sha256") != expected
                            or type(payload.get("serial")) is not int or payload["serial"] <= 0):
                        _reject_business(msg, eid, digest, "总工程对账回执与当前发布计划或会话不符")
                        continue
                    prior = state.get("last_l3_integration_receipt") or {}
                    if ((prior.get("plan") or {}).get("graph_sha256") != expected
                            or payload["serial"] > prior.get("serial", 0)):
                        state["last_l3_integration_receipt"] = payload
                elif etype == "criteria_change_request":
                    from se_contracts.acceptance_contract import (
                        advance_acceptance_plan, check_envelope, validate_change_request,
                    )

                    request = payload.get("request")
                    gid = payload.get("group_id")
                    grant = state["dispatched"].get(gid) or {}
                    binding = grant.get("acceptance_binding") or {}
                    task_id = request.get("task_id") if isinstance(request, dict) else None
                    try:
                        if (ev["emitted_by"] != "execution" or not binding
                                or payload.get("authorization_id") != grant.get("authorization_id")
                                or payload.get("revision_seq") != grant.get("revision_seq")
                                or any(payload.get(k) != v for k, v in binding.items())
                                or task_id not in (grant.get("task_ids") or [])
                                or payload.get("request_sha256") != _eng().stable_json_sha256(request)):
                            raise ValueError("CCR 当前授权或证据摘要不匹配")
                        published = state["plan"].get("published_plan")
                        grant_plan = published
                        if binding["plan_sha256"] != published["plan_sha256"]:
                            grant_plan = (state.get("acceptance_plan_history") or {}).get(binding["plan_sha256"])
                        item = validate_change_request(request, grant_plan, task_id)
                        # L2 独立回查 L3 随 CCR 上报的产物摘要与失败检查快照，防止只验请求形状。
                        if "evidence_files" in payload or "failed_checks" in payload:
                            known_files = payload.get("evidence_files")
                            known_failed = payload.get("failed_checks")
                            if not isinstance(known_files, dict) or not isinstance(known_failed, list):
                                raise ValueError("CCR 证据快照格式无效")
                            failed_set = {str(c) for c in known_failed}
                            for ref in request.get("evidence") or []:
                                if (known_files.get(ref.get("path")) != ref.get("sha256")
                                        or ref.get("check_id") not in failed_set):
                                    raise ValueError(
                                        "CCR 证据与 L3 上报的文件摘要或失败检查不符")
                        requests = state.setdefault("criteria_change_requests", {})
                        prior = requests.get(request["request_id"])
                        if prior is not None and any(prior.get(k) != payload.get(k) for k in (
                                "request_sha256", "authorization_id", "group_id")):
                            raise ValueError("CCR 请求 ID 已绑定其他内容")
                        if prior is None:
                            task = session.tasks[task_id]
                            received_at = _eng().utc_now_iso()
                            finding = (check_envelope(published, request, item, task.kind.value)
                                       if grant_plan is published else "stale_basis")
                            record = {**payload, "status": "AWAITING_DECISION",
                                      "base_spec_version": session.spec_version,
                                      "received_at": received_at, "envelope_check": finding}
                            if (finding == "target_in_envelope"
                                    and session.project_state == ProjectState.RUNNING
                                    and grant.get("status") == "DISPATCHED"
                                    and gid not in state["pending_deliveries"]):
                                advanced = advance_acceptance_plan(
                                    published, request, task.kind.value, at=received_at,
                                    group_id=gid, authorization_id=grant["authorization_id"])
                                state.setdefault("acceptance_plan_history", {})[published["plan_sha256"]] = published
                                state["plan"].update(published_plan=advanced, revision_seq=advanced["plan_version"])
                                self._release_group_budget_reservation(session, state, gid)
                                grant.update(status="REWORK_REQUESTED", rework_task_ids=[task_id],
                                             criteria_change_id=request["request_id"])
                                grant.pop("pending_event", None)
                                task.state = TaskStatus.FAILED
                                record.update(status="APPROVED", auto_approver="L2_ENVELOPE_POLICY/v1",
                                              plan_sha256_after=advanced["plan_sha256"],
                                              acceptance_basis_sha256_after=
                                                  advanced["acceptance"]["acceptance_basis_sha256"])
                            requests[request["request_id"]] = record
                        self._maybe_escalate_l1_contradiction(
                            session, state, request["request_id"])
                    except (ValueError, OrchestratorError) as exc:
                        _reject_business(msg, eid, digest, str(exc))
                        continue
                elif etype == "execution_status_report":
                    state["last_e12_report"] = payload
                    received_reports += 1
                    # Reconcile L3 reported usage if provided
                    rep_budget = (payload.get("capacity") or {}).get("budget") or {}
                    reported_calls = int(rep_budget.get("calls_used") or 0)
                    reported_cost = float(rep_budget.get("cost_used") or 0.0)
                    if reported_calls > session.budget.calls_used:
                        session.budget.calls_used = reported_calls
                    if reported_cost > session.budget.cost_used:
                        session.budget.cost_used = round(reported_cost, 6)
                    exhausted, reason = self._budget_usage_exhausted(session.budget)
                    if exhausted and session.project_state == ProjectState.RUNNING:
                        session.project_state = _eng().transition_project_state(session.project_state, ProjectState.PAUSED)
                        self._send_execution_control(
                            project_id,
                            session.spec_version,
                            action="PAUSE",
                            reason=reason,
                            decided_by="orchestrator",
                        )
                        self._emit(session, "BUDGET_EXHAUSTED", payload={"reason": reason})
                    # Buffer E12 seam_receipts until after _sync_l3_integration_qa_state refreshes authoritative head_tree.
                    if isinstance(payload.get("seam_receipts"), list) and payload["seam_receipts"]:
                        buffered_seam_batches.append((
                            eid,
                            str(payload.get("head_tree") or ""),
                            list(payload["seam_receipts"]),
                        ))
                    try:
                        desc_outcome = self._maybe_auto_descope_locked(session, payload)
                        if desc_outcome is not None:
                            state["last_descoping_outcome"] = {
                                "status": desc_outcome.get("status"),
                                "proposal_id": desc_outcome.get("proposal_id"),
                                "applied_count": len(desc_outcome.get("applied") or []),
                                "pending_count": len(desc_outcome.get("pending") or []),
                                "gap_before_hours": desc_outcome.get("gap_before_hours"),
                                "gap_after_hours": desc_outcome.get("gap_after_hours"),
                                "residual_gap_hours": desc_outcome.get("residual_gap_hours"),
                                "available_hours": desc_outcome.get("available_hours"),
                                "estimated_remaining_hours": desc_outcome.get("estimated_remaining_hours"),
                                "message": desc_outcome.get("message"),
                            }
                    except Exception as exc:
                        errors.append({"event_id": eid, "reason": f"减重规划失败: {exc}"})
                if eid:
                    seen_ids[eid] = digest
                self._save_e1_e8_state(project_id, state)
                self.store.save_session(session)
                try:
                    self.channel.ack_incoming(project_id, session.spec_version, msg)
                except Exception as exc:
                    errors.append({"event_id": eid, "reason": f"ACK 落盘失败: {exc}"})

            for _rid, _entry in list((state.get("criteria_change_requests") or {}).items()):
                if (isinstance(_entry, dict)
                        and _entry.get("status") == "AWAITING_DECISION"
                        and isinstance(_entry.get("request"), dict)
                        and _entry["request"].get("change_type") == "L1_CHANGE"):
                    try:
                        self._maybe_escalate_l1_contradiction(session, state, _rid)
                    except Exception as exc:
                        errors.append({"reason": f"L1 矛盾回流评估失败: {exc}"})
            if self._reconcile_l1_criteria_changes(session, state):
                self._save_e1_e8_state(project_id, state)
            self._save_e1_e8_state(project_id, state)
            self.store.save_session(session)
            # 同一校验器消费共享目录的签名回执或 HTTP 快照。
            l3_qa_sync = None
            _prev_rework = state.get("l3_rework_sync") or {}
            _rework_marker_before = (_prev_rework.get("synced_at"),
                                     tuple(_prev_rework.get("groups") or []),
                                     _prev_rework.get("rework_generation"))
            try:
                l3_qa_sync = self._sync_l3_integration_qa_state(project_id, session, state)
            except Exception as exc:  # 快照同步失败绝不影响投递/回执同步主流程
                _eng().logger.warning("L3 QA 状态同步失败 [project=%s]: %s", project_id, exc)
            if buffered_seam_batches:
                auth_tree_fallback = str(
                    (state.get("l3_integration") or {}).get("head_tree")
                    or state.get("last_authoritative_head_tree")
                    or ((state.get("last_l3_integration_receipt") or {}).get("integration") or {}).get("head_tree")
                    or ""
                )
                for _b_eid, _b_tree, _b_receipts in buffered_seam_batches:
                    try:
                        _eff_tree = _b_tree or auth_tree_fallback
                        if not _eff_tree:
                            raise ValueError("缺少权威 head_tree，拒绝以自报回执树哈希自证。")
                        state["last_seam_audit"] = self._audit_and_project_seam_receipts_locked(
                            session,
                            state,
                            _b_receipts,
                            head_tree_sha256=_eff_tree,
                            require_real=not self.is_mock_mode(),
                        )
                    except Exception as exc:
                        errors.append({"event_id": _b_eid, "reason": f"接缝回执审计失败: {exc}"})
                self._save_e1_e8_state(project_id, state)
                self.store.save_session(session)
            if l3_qa_sync is not None and l3_qa_sync.get("changed"):
                self._save_e1_e8_state(project_id, state)
            confirmed, pending = (
                self.channel.outbox_status()
                if hasattr(self.channel, "outbox_status")
                else (0, 0)
            )
            result = {
                "received": len(received_deliveries) + received_reports,
                "duplicates": duplicates,
                "confirmed": confirmed,
                "pending": pending,
                "received_deliveries": received_deliveries,
                "ignored_deliveries": ignored_deliveries,
                "integration_owner": self.integration_owner,
                "received_status_reports": received_reports,
                "rejected_count": len(rejected_messages),
                "errors": errors,
            }
            if l3_qa_sync is not None:
                result["project_state"] = session.project_state.value
                result["l3_qa_sync"] = l3_qa_sync
                result["l3_projection_issues"] = state.get("l3_projection_issues") or {}
                result["projection_recovery"] = l3_qa_sync.get("projection_recovery") or []
                result["recovery_redispatch_groups"] = (
                    l3_qa_sync.get("recovery_redispatch_groups") or [])
            _rework_sync = state.get("l3_rework_sync") or {}
            _rework_marker_after = (_rework_sync.get("synced_at"),
                                    tuple(_rework_sync.get("groups") or []),
                                    _rework_sync.get("rework_generation"))
            if _rework_sync.get("synced_at") and _rework_marker_after != _rework_marker_before:
                result["rework_groups"] = list(_rework_sync.get("groups") or [])
            # Idempotent self-heal for projects already synced before the fix:
            # a group may already be REWORK_REQUESTED with failed rework tasks
            # while L3 still reports rework_authorization_required.  Re-collect
            # those groups from the fresh projection issues, normalize stale
            # FAILED rework tasks to READY, and re-dispatch this sync pass.
            if l3_qa_sync is not None:
                _issues = (
                    state.get("l3_projection_issues")
                    if isinstance(state.get("l3_projection_issues"), dict)
                    else {}
                )
                projection_rework = [
                    str(_gid)
                    for _gid, _grant in (state.get("dispatched") or {}).items()
                    if isinstance(_grant, dict)
                    and isinstance(_issues.get(_gid), dict)
                    and str(_issues[_gid].get("reason") or "") == "rework_authorization_required"
                    and is_l3_reject_total_rework(_grant)
                ]
                if projection_rework:
                    healed = heal_pending_rework_tasks(
                        session, state.get("dispatched") or {}, projection_rework)
                    if healed:
                        self.store.save_session(session)
                        result["rework_healed_tasks"] = healed
                    result["rework_groups"] = sorted(
                        set(result.get("rework_groups", ())) | set(projection_rework))
            criteria_rework = [gid for gid, grant in state["dispatched"].items()
                               if ((grant.get("criteria_change_id") and grant.get("status") == "REWORK_REQUESTED")
                                   or ((grant.get("pending_event") or {}).get("payload") or {}).get(
                                       "rework_directive", {}).get("criteria_change_id"))]
            if criteria_rework:
                result["rework_groups"] = sorted(set(result.get("rework_groups", ())) | set(criteria_rework))
            state["last_sync"] = {
                "at": _eng().utc_now_iso(),
                "received": result["received"],
                "duplicates": duplicates,
                "confirmed": confirmed,
                "pending": pending,
                "ignored_deliveries": ignored_deliveries,
                "integration_owner": self.integration_owner,
                "errors": errors,
            }
            self._save_e1_e8_state(project_id, state)
            return result
