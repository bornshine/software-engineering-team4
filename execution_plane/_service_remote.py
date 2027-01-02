"""Remote spool/HTTP bridge sync, authorization renewal, plan migration, and delivery/receipt import mixin."""

from __future__ import annotations

import copy
import json
import logging
from contextlib import closing
from uuid import UUID, uuid4

from se_contracts.hashing import delivery_index_matches, delivery_index_sha256, stable_json_sha256
from se_contracts.integration import INTEGRATION_OWNER_EXECUTION
from se_contracts.limits import MAX_AUTO_AUTHORIZATION_RENEWALS
from se_contracts.release_plan import l3_task_edges
from se_contracts.schemas import ArtifactFile, OrchestratorError, TaskKind, TaskStatus
from se_contracts.write_scope import intersect_write_scopes, is_path_allowed

from .revision import artifact_input, fingerprint_items
from .rework import active_freezes
from ._service_helpers import (
    MUTABLE_PROJECT_STATES,
    _feedback_list,
    require,
)
from ._service_prompts import _svc

logger = logging.getLogger("execution_plane.service")


class _ServiceRemoteMixin:
    """Remote protocol bridge, E1/E8 delivery & receipt ingestion, and plan migration adoption."""

    @staticmethod
    def _preserve_qa_final_rework_checklists(new_group, old_group):
        """Carry persisted QA-FINAL rework checklists across L2 re-authorization.

        ``_apply_rework_carryover`` rebuilds items from the fresh dispatch, so
        fields it does not know about (including the persisted QA-FINAL
        checklist) would otherwise be dropped before the next production round.
        """
        if not isinstance(new_group, dict) or not isinstance(old_group, dict):
            return new_group
        old_items = old_group.get("items") if isinstance(old_group.get("items"), dict) else {}
        new_items = new_group.get("items") if isinstance(new_group.get("items"), dict) else {}
        for tid, new_item in new_items.items():
            if not isinstance(new_item, dict):
                continue
            old_item = old_items.get(tid)
            if not isinstance(old_item, dict):
                continue
            checklist = old_item.get("qa_final_rework_checklist")
            if checklist:
                new_item["qa_final_rework_checklist"] = copy.deepcopy(checklist)
        return new_group

    def remote_role(self, session):
        key = (session.project_id, session.spec_version)
        if self.remote and self._remote_owns_key(key):
            self.remote.match(key)
            return self.remote.role
        return None

    def _remote_owns_key(self, key):
        if not self.remote:
            return False
        owns = getattr(self.remote, "owns_key", None)
        if owns is not None:
            return bool(owns(key))
        return key == (self.remote.project_id, self.remote.spec_version)

    @staticmethod
    def _remote_context(session):
        return stable_json_sha256({
            "handoff": session.canonical_sha256,
            "contracts": session.contract_sha256,
            "tech_profile": session.tech_profile.model_dump(mode="json", exclude={"confirmed_at", "confirmed_by"}),
        })

    def _grant_fields(self, session, group, entry):
        return {"baseline": group["baseline"], "context_sha256": self._remote_context(session),
                "tech_commit": session.tasks["TECH-001"].last_commit,
                "write_scopes": {tid: item["write_scope"] for tid, item in group["items"].items()},
                "external_tasks": {tid: {"commit": session.tasks[tid].last_commit,
                                         "artifacts": [f.model_dump(mode="json") for f in session.tasks[tid].artifacts]}
                                   for tid in entry["external_tasks"]}}

    @staticmethod
    def _remote_context_with_source(session, selection_source: str):
        tp = session.tech_profile.model_dump(mode="json", exclude={"confirmed_at", "confirmed_by"})
        tp["engine_selection_source"] = selection_source
        contracts = dict(session.contract_sha256 or {})
        contracts["tech_profile.yaml"] = stable_json_sha256(tp)
        return stable_json_sha256({
            "handoff": session.canonical_sha256,
            "contracts": contracts,
            "tech_profile": tp,
        })

    def _baseline_matches(self, session, group):
        if self.remote_role(session) == "execution":
            if group.get("remote_context_sha256"):
                if group["remote_context_sha256"] == self._remote_context(session):
                    return True
                # v6.2: a v2 grant may have been issued against a tech
                # profile whose engine_selection_source differs from the
                # one this session now reports; accept any known source
                # spelling of the same context.
                if group.get("v2_remote_grant"):
                    stored_src = group.get("engine_selection_source")
                    candidates = ([stored_src] if isinstance(stored_src, str)
                                  and stored_src.strip() else [])
                    for alt_src in (*candidates,
                        "studio_handoff",
                        "l3_handoff_explicit",
                        "l3_registry_default",
                        "l2_g1_confirmed",
                        "l1_handoff",
                        "auto_builtin_fallback",
                    ):
                        if self._remote_context_with_source(session, alt_src) == group["remote_context_sha256"]:
                            return True
                return False
            # Group dispatched locally before the HTTP bridge was attached
            # (additive transport): fall through to local baseline check.
        if group["baseline"] == _svc().integration_baseline(session):
            return True
        # Total-merger mode: TECH-001 commit is derived after BOOTSTRAP
        # merges, so groups dispatched before that carry the bootstrap
        # (tech_base=None) fingerprint.  tech_base is only a fingerprint
        # here (scheme §11.1), not a merge precondition.
        return (self.integration_owner == INTEGRATION_OWNER_EXECUTION
                and group["baseline"] == _svc().integration_baseline(session, is_bootstrap=True))

    @staticmethod
    def _upstream_matches(group, active):
        return all(gid in active and all(active[gid].get(k) == v for k, v in receipt.items())
                   for gid, receipt in group["upstream"].items())

    @staticmethod
    def _group_artifacts_digest(group):
        snapshot = {}
        for tid, item in sorted((group.get("items") or {}).items()):
            versions = item.get("versions") if isinstance(item, dict) else None
            last = versions[-1] if isinstance(versions, list) and versions else {}
            snapshot[tid] = (last or {}).get("sha256") if isinstance(last, dict) else None
        return stable_json_sha256(snapshot)

    def _verify_upstream_renewal_receipt(self, dep, receipt, group):
        """校验上游回执真实性；不可验证的回执绝不能触发自动重签。"""
        if not isinstance(receipt, dict):
            return False
        audit_receipt = receipt.get("merge_audit_receipt")
        evidence = receipt.get("verification_evidence")
        if isinstance(audit_receipt, dict):
            from .total_adapter import validate_merge_audit_receipt

            try:
                audit = validate_merge_audit_receipt(
                    audit_receipt,
                    group_id=dep,
                    authorization_id=str(audit_receipt.get("authorization_id") or ""),
                    revision_seq=audit_receipt.get("revision_seq"),
                    task_ids=audit_receipt.get("task_ids") or [],
                    verification_evidence=evidence,
                )
            except Exception:
                return False
            return bool(audit.get("valid"))
        expected_sha = receipt.get("receipt_sha256")
        if not isinstance(expected_sha, str) or len(expected_sha) != 64:
            return False
        body = {k: receipt.get(k) for k in ("package_sha256", "candidate_commit", "milestone_id")}
        if not body.get("package_sha256"):
            return False
        return expected_sha == stable_json_sha256(body)

    def _try_auto_renew_expired_authorization(
        self, session, plan, group, active, *, db=None, key=None
    ):
        """授权过期/上游回执漂移自愈：仅上游回执变更真实、本组产物未变且范围未扩大时自动重签。"""
        audit = group.setdefault("recovery_audit", [])
        attempts = group.setdefault("authorization_recovery_attempts", {})
        gid = group.get("group_id", "")
        key_name = f"{gid}:authorization_expired"
        digest = self._group_artifacts_digest(group)
        baseline = group.get("authorization_artifacts_sha256")
        artifacts_unchanged = baseline is None or baseline == digest
        upstream_changes = {}
        receipts_valid = True
        for dep, expected in (group.get("upstream") or {}).items():
            current = active.get(dep) if isinstance(active, dict) else None
            if not isinstance(current, dict):
                receipts_valid = False
                continue
            changed_fields = {k: {"before": expected.get(k), "after": current.get(k)}
                              for k in set(expected) | {k2 for k2 in ("package_sha256", "candidate_commit", "milestone_id") if k2 in current}
                              if expected.get(k) != current.get(k)}
            if changed_fields:
                upstream_changes[dep] = changed_fields
                if not self._verify_upstream_renewal_receipt(dep, current, group):
                    receipts_valid = False
        scope_unchanged = set(group.get("items") or {}) == set(group.get("task_ids") or group.get("items") or {})
        reason = None
        if not upstream_changes:
            reason = "upstream_receipt_unchanged"
        elif not receipts_valid:
            reason = "upstream_receipt_unverifiable"
        elif not artifacts_unchanged:
            reason = "artifacts_changed"
        elif not scope_unchanged:
            reason = "authorization_scope_changed"
        if reason is not None:
            record = {
                "actor": "system_auto_recovery", "action": "escalate_human",
                "reason": reason, "group_id": gid, "human_required": True,
                "upstream_changes": upstream_changes, "at": _svc().utc_now_iso(),
            }
            if count := int(attempts.get(key_name, 0)):
                record["attempts"] = count
            group["authorization_recovery_escalation"] = record
            audit.append(record)
            if db is not None and key is not None:
                self._emit(db, key, group, "authorization_renewal_escalated", record,
                           actor="system_auto_recovery")
            return False
        count = int(attempts.get(key_name, 0))
        if count >= MAX_AUTO_AUTHORIZATION_RENEWALS:
            record = {
                "actor": "system_auto_recovery", "action": "escalate_human",
                "reason": "auto_renewal_limit_exceeded", "group_id": gid,
                "attempts": count, "human_required": True, "at": _svc().utc_now_iso(),
            }
            group["authorization_recovery_escalation"] = record
            audit.append(record)
            if db is not None and key is not None:
                self._emit(db, key, group, "authorization_renewal_escalated", record,
                           actor="system_auto_recovery")
            return False
        before = {"upstream": copy.deepcopy(group.get("upstream")),
                  "authorization_artifacts_sha256": baseline}
        group["authorization_artifacts_sha256"] = digest
        self._pin_upstream(group, active)
        attempts[key_name] = count + 1
        record = {
            "actor": "system_auto_recovery", "action": "auto_renew_authorization",
            "reason": "upstream_receipt_changed_artifacts_unchanged",
            "group_id": gid, "attempt": count + 1, "before": before,
            "after": {"upstream": copy.deepcopy(group.get("upstream")),
                      "authorization_artifacts_sha256": digest},
            "upstream_changes": upstream_changes, "at": _svc().utc_now_iso(),
        }
        audit.append(record)
        if db is not None and key is not None:
            self._emit(db, key, group, "authorization_auto_renewed", record,
                       actor="system_auto_recovery")
        return True

    def _group_waiting(self, session, entry, active):
        if self.remote_role(session) == "execution":
            # The authority already verified legacy predecessors before issuing E1.
            return [gid for gid in entry["depends_on"] if gid not in active]
        return _svc().group_blockers(session, entry, active)

    def dead_letters(self, session):
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT file, reason, failed_at, attempts FROM execution_dead_letters "
                "WHERE project_id=? AND spec_version=? ORDER BY failed_at, file",
                (session.project_id, session.spec_version))
            return [{"file": f, "reason": r, "failed_at": t, "attempts": n} for f, r, t, n in rows]

    def sync_remote(self, session, bundle, *, replay_file=None):
        key = (session.project_id, session.spec_version)
        require(self.remote and self.remote_role(session), "此项目未配置 E1/E8 远程试点。")
        if getattr(self.remote, "http_bridge", False):
            require(replay_file is None, "HTTP 桥不使用 spool 死信。")
            with closing(self._connect()) as db:
                pending = db.execute(
                    "SELECT COUNT(*) FROM execution_remote_outbox WHERE project_id=? AND spec_version=? "
                    "AND acknowledged=0",
                    key,
                ).fetchone()[0]
            return {"role": self.remote.role, "received": 0, "duplicates": 0,
                    "confirmed": 0, "pending": pending, "errors": [], "http_bridge": True}
        errors, received, duplicates = [], 0, 0
        with closing(self._connect()) as db:
            blocked = dict(db.execute(
                "SELECT file, fingerprint FROM execution_dead_letters WHERE project_id=? AND spec_version=?", key))
            paths = self.remote.incoming()
            if replay_file is not None:
                paths = [p for p in paths if p.name == replay_file and p.name in blocked]
                require(bool(paths), "死信或原始消息不存在。")
            for path in paths:
                fingerprint = None
                try:
                    stat = path.stat()
                    fingerprint = f"{stat.st_ino}:{stat.st_size}:{stat.st_mtime_ns}:{stat.st_ctime_ns}"
                    if replay_file is None and blocked.get(path.name) == fingerprint:
                        continue
                    sequence, event, attachment, digest = self.remote.decode(path, key)
                    with db:
                        db.execute("BEGIN IMMEDIATE")
                        replay = self._receive_remote(db, key, session, bundle, sequence, event, attachment, digest)
                    # The inbox record, state and audit event have committed.
                    self._flush_total_rework_invalidations()
                    self._flush_carried_materializations()
                    duplicates += int(replay)
                    received += int(not replay)
                    self.remote.ack(path, key, event["event_id"], digest)
                except Exception as exc:
                    reason = exc.message if isinstance(exc, OrchestratorError) else str(exc)
                    reason = self.guard.redact_obj({"reason": reason})["reason"]
                    errors.append({"file": path.name, "reason": reason})
                    with db:
                        db.execute(
                            "INSERT INTO execution_dead_letters VALUES (?,?,?,?,?,?,1) "
                            "ON CONFLICT(project_id,spec_version,file) DO UPDATE SET "
                            "fingerprint=excluded.fingerprint, reason=excluded.reason, "
                            "failed_at=excluded.failed_at, attempts=attempts+1",
                            (*key, path.name, fingerprint, reason, _svc().utc_now_iso()))
                else:
                    if path.name in blocked:
                        with db:
                            db.execute("DELETE FROM execution_dead_letters WHERE project_id=? "
                                       "AND spec_version=? AND file=?", (*key, path.name))
            try:
                confirmed = self.remote.publish(db, key, errors)
            except (OSError, ValueError) as exc:
                errors.append({"reason": str(exc)})
                confirmed = 0
            pending = db.execute("SELECT COUNT(*) FROM execution_remote_outbox WHERE project_id=? AND spec_version=? "
                                 "AND acknowledged=0", key).fetchone()[0]
            result = {"role": self.remote.role, "received": received, "duplicates": duplicates,
                      "confirmed": confirmed, "pending": pending, "errors": errors,
                      "degraded": bool(errors), "dead_letter_count": db.execute(
                          "SELECT COUNT(*) FROM execution_dead_letters WHERE project_id=? AND spec_version=?",
                          key).fetchone()[0]}
            with db:
                db.execute(
                    "INSERT INTO execution_remote_sync VALUES (?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(project_id, spec_version) DO UPDATE SET "
                    "synced_at=excluded.synced_at, received=excluded.received, duplicates=excluded.duplicates, "
                    "confirmed=excluded.confirmed, pending=excluded.pending, errors=excluded.errors",
                    (*key, _svc().utc_now_iso(), received, duplicates, confirmed, pending,
                     json.dumps(self.guard.redact_obj(errors), ensure_ascii=False)),
                )
        return result

    def _adopt_plan_migration(self, plan, published, session, bundle, *, grant_group_id=None):
        """旧批次场景冻结迁移：新计划须以 supersedes 链指向当前已接单计划，
        组与任务边逐项不变、冻结上下文有效，才采用新 published_plan。
        已派发组授权不变（graph 旧摘要由发布契约 superseded 清单承认，
        回执靠 audit_backfill 按冻结场景复验重建）。"""
        frozen = (plan or {}).get("published_plan") or {}
        approval = (((published.get("acceptance") or {}).get("acceptance_basis") or {})
                    .get("scenario_approval") or {})
        old_contract = ((frozen.get("acceptance") or {}).get("acceptance_basis") or {}).get("acceptance_contract") or {}
        new_contract = ((published.get("acceptance") or {}).get("acceptance_basis") or {}).get("acceptance_contract") or {}
        old_changes = old_contract.get("change_log") or []
        new_changes = new_contract.get("change_log") or []
        if new_changes != old_changes:
            from se_contracts.acceptance_contract import apply_recorded_acceptance_change

            require(len(new_changes) == len(old_changes) + 1 and new_changes[:-1] == old_changes,
                    "CCR 计划须按代次逐次采用。")
            change = new_changes[-1]
            if change.get("kind") == "MIGRATION_REPUBLISH":
                from se_contracts.acceptance_contract import apply_recorded_acceptance_change

                expected = apply_recorded_acceptance_change(frozen, change, None)
                require(expected == published,
                        "迁移重发布改变了未记录的验收项或版本链。")
                _svc().require_frozen_context(published, session, bundle)
                plan.setdefault("plan_migrations", []).append({
                    "from_plan_sha256": frozen.get("plan_sha256"),
                    "to_plan_sha256": published.get("plan_sha256"),
                    "plan_version": published.get("plan_version"),
                    "migration_change_id": change.get("change_id"),
                    "adopted_at": _svc().utc_now_iso()})
                plan["published_plan"] = published
                plan["graph_sha256"] = published["plan_sha256"]
                plan["revision_seq"] = published["plan_version"]
                return plan
            require(change["group_id"] == grant_group_id, "CCR 升版必须随对应组的新 E1 发送。")
            group = plan["dispatched"].get(change["group_id"]) or {}
            task = session.tasks[change["task_id"]]
            if change.get("kind") == "withdrawal":
                require(bool(group)
                        and change["authorization_id"] == group["manifest"]["authorization_id"],
                        "撤回升版缺少对应的原执行授权。")
                expected = apply_recorded_acceptance_change(frozen, change, task.kind.value)
                require(expected == published, "撤回升版改变了范围、批准场景或验收项。")
                _svc().require_frozen_context(published, session, bundle)
                group["acceptance_redispatch"] = {
                    "change_id": change["change_id"], "task_id": change["task_id"]}
                plan.setdefault("acceptance_revisions", []).append({
                    "from_plan_sha256": frozen["plan_sha256"],
                    "to_plan_sha256": published["plan_sha256"],
                    "change_id": change["change_id"],
                })
                plan["published_plan"] = published
                plan["graph_sha256"] = published["plan_sha256"]
                plan["revision_seq"] = published["plan_version"]
                return plan
            ccr = (group.get("criteria_change_requests") or {}).get(change["change_id"])
            require(ccr is not None and ccr["status"] == "AWAITING_DECISION" and not group.get("delivery")
                    and change["request"] == ccr["request"]
                    and change["authorization_id"] == group["manifest"]["authorization_id"],
                    "CCR 升版缺少对应的原执行授权及待裁决请求。")
            expected = apply_recorded_acceptance_change(frozen, change, task.kind.value)
            require(expected == published, "CCR 升版改变了包络外的计划、批准场景或验收项。")
            _svc().require_frozen_context(published, session, bundle)
            ccr.update(status="APPROVED", decision=change)
            group["acceptance_redispatch"] = {"change_id": change["change_id"], "task_id": change["task_id"]}
            plan.setdefault("acceptance_revisions", []).append({
                "from_plan_sha256": frozen["plan_sha256"], "to_plan_sha256": published["plan_sha256"],
                "change_id": change["change_id"],
            })
            plan["published_plan"] = published
            plan["graph_sha256"] = published["plan_sha256"]
            plan["revision_seq"] = published["plan_version"]
            return plan
        require(approval.get("supersedes_plan_sha256") == frozen.get("plan_sha256")
                and published.get("groups") == frozen.get("groups")
                # 旧计划任务边含 XINTEG 节点，新发布投影已剔除：按 L3
                # 生产边比对，XINTEG 差异不算任务图变更。
                and published.get("task_edges") == l3_task_edges(frozen.get("task_edges")),
                "计划迁移 supersedes 链或组/任务边不符，拒绝采用。")
        _svc().adopt_published_plan_graph(session, published)
        if self.integration_owner == "execution" and not self.force_mock:
            _svc().require_frozen_context(published, session, bundle)
        plan.setdefault("plan_migrations", []).append({
            "from_plan_sha256": frozen.get("plan_sha256"),
            "to_plan_sha256": published.get("plan_sha256"),
            "plan_version": published.get("plan_version"),
            "adopted_at": _svc().utc_now_iso()})
        plan["published_plan"] = published
        plan["graph_sha256"] = published["plan_sha256"]
        plan["revision_seq"] = published["plan_version"]
        return plan

    def _receive_remote(self, db, key, session, bundle, sequence, event, attachment, digest):
        event_id = event["event_id"]
        previous = db.execute("SELECT digest FROM execution_remote_inbox WHERE project_id=? AND spec_version=? "
                              "AND event_id=?", (*key, event_id)).fetchone()
        if previous:
            require(previous[0] == digest, "远程消息 ID 已绑定其他内容。")
            return True
        plan = self._load(db, key)
        payload = event["payload"]
        kind = event["event_type"]
        published = attachment.get("published_plan") if kind == "group_dispatched" else None
        if published is not None:
            require(event["emitted_by"] == "orchestrator", "发布计划必须经 L2 签发。")
            _svc().adopt_published_plan_graph(session, published)
            if self.integration_owner == "execution" and not self.force_mock:
                _svc().require_frozen_context(published, session, bundle)
            frozen = (plan or {}).get("published_plan")
            if frozen is not None and frozen != published:
                plan = self._adopt_plan_migration(plan, published, session, bundle,
                                                  grant_group_id=payload.get("group_id"))
                frozen = published
            require(frozen is not None or not (plan or {}).get("dispatched"), "本地旧派单不可转作正式授权。")
            manifest_groups = (payload.get("manifest") or {}).get("groups")
            require(manifest_groups == [published["groups"].get(payload.get("group_id"))]
                    and payload.get("group_id") in published["groups"]
                    and payload.get("revision_seq") == published["plan_version"],
                    "E1 授权组、任务、依赖或版本与 L2 发布计划不符。")
            if frozen is None:
                plan = {"published_plan": published, "dispatched": {}}
                plan.update(self._draft(session, bundle, plan))
        elif kind == "group_dispatched" and (plan or {}).get("published_plan"):
            require(False, "正式 E1 派单缺少 L2 发布计划。")
        projection = attachment.get("grouping_projection") if kind == "group_dispatched" else None
        draft = None
        if projection is not None:
            require(event["emitted_by"] == "orchestrator" and self._template(session) is None,
                    "E1 模块分组与授权方或本地模板不匹配。")
            existing = (plan or {}).get("grouping_projection")
            require(existing is None or existing == projection, "E1 模块分组已变化。")
            if existing is None:
                draft = _svc().build_execution_plan(session, bundle, grouping_projection=projection,
                                             overlays=(plan or {}).get("overlays"))
                if plan is not None:
                    for gid in plan["dispatched"]:
                        old = plan["groups"][gid]
                        require(draft["groups"].get(gid) == old and all(
                            draft["task_edges"][tid] == plan["task_edges"][tid] for tid in old["task_ids"]
                        ), "E1 模块分组改变了既有派单。")
                    plan.update({k: v for k, v in draft.items() if k != "revision_seq"})
        if draft is None or plan is not None:
            draft = self._draft(session, bundle, plan)
        if kind == "execution_control":
            require(event["emitted_by"] == "orchestrator", "控制指令必须由编排器签发。")
            ctrl_action = payload.get("action")
            plan = plan or {**draft, "dispatched": {}}
            if ctrl_action == "ADOPT_PLAN_MIGRATION":
                published = attachment.get("published_plan")
                require(isinstance(published, dict), "计划迁移指令缺少 published_plan。")
                if (plan.get("published_plan") or {}).get("plan_sha256") != published.get("plan_sha256"):
                    plan = self._adopt_plan_migration(plan, published, session, bundle)
            elif ctrl_action in {"REJECT_CRITERIA_CHANGE", "APPROVE_CRITERIA_CHANGE"}:
                decision = attachment.get("criteria_change_decision") or {}
                target = plan["dispatched"].get(decision.get("group_id")) or {}
                request = (target.get("criteria_change_requests") or {}).get(decision.get("request_id"))
                require(request is not None
                        and request["request_sha256"] == decision.get("request_sha256")
                        and decision.get("authorization_id") == target["manifest"]["authorization_id"],
                        "CCR 决议与请求或当前授权不符。")
                require(request.get("decision") in (None, decision), "CCR 已有其他决议。")
                if request.get("decision") is None:
                    new_status = "APPROVED" if ctrl_action == "APPROVE_CRITERIA_CHANGE" else "REJECTED"
                    request.update(status=new_status, decision=decision)
                    target["state_revision"] += 1
            elif ctrl_action == "PAUSE":
                plan["paused_by_orchestrator"] = True
                plan["pause_reason"] = str(payload.get("reason") or "编排器暂停派单")
                plan.pop("paused_by_cancel_inflight", None)
            elif ctrl_action == "RESUME":
                plan["paused_by_orchestrator"] = False
                plan.pop("pause_reason", None)
                plan.pop("paused_by_cancel_inflight", None)
                for g in plan["dispatched"].values():
                    g.pop("cancelled_inflight", None)
            elif ctrl_action == "CANCEL_INFLIGHT":
                # 可恢复的在途取消（由 L2 cancel_running 触发）：回收全部在途 EXECUTING claim，
                # 递增 authorization_generation 令旧 lease 失效，并写入可恢复暂停标记
                # paused_by_orchestrator=True（绝不设置永久 plan["revoked"]=True）。
                plan["paused_by_orchestrator"] = True
                plan["pause_reason"] = str(payload.get("reason") or "已取消当前在途执行任务")
                plan["paused_by_cancel_inflight"] = True
                plan["authorization_generation"] = (
                    int(plan.get("authorization_generation") or 0) + 1)
                for g in plan["dispatched"].values():
                    had_inflight = False
                    for item in g["items"].values():
                        if item.get("claim") is not None or item.get("state") == "EXECUTING":
                            had_inflight = True
                        item["claim"] = None
                        if item["state"] == "EXECUTING":
                            item["state"] = "QUEUED"
                            item["state_revision"] += 1
                    if had_inflight and not g.get("delivery"):
                        g["cancelled_inflight"] = True
                    g["state_revision"] += 1
            elif ctrl_action == "REVOKE_SPEC":
                plan["revoked"] = True
                plan.pop("paused_by_cancel_inflight", None)
                # New authorization generation: claims stamped with the old
                # generation can neither be re-claimed nor submitted.
                plan["authorization_generation"] = (
                    int(plan.get("authorization_generation") or 0) + 1)
                for g in plan["dispatched"].values():
                    for item in g["items"].values():
                        item["claim"] = None
                        if item["state"] == "EXECUTING":
                            item["state"] = "QUEUED"
                            item["state_revision"] += 1
                    g["state_revision"] += 1
            elif ctrl_action == "REWORK_TASK":
                target_tasks = set(payload.get("target_task_ids") or [])
                reason = str(payload.get("reason") or "编排器要求返工")
                rework_hit = False
                for g in plan["dispatched"].values():
                    hit = False
                    for item in g["items"].values():
                        if item["task_id"] in target_tasks or item.get("source_task_id") in target_tasks:
                            item["state"] = "REJECTED_BY_GOD"
                            item["feedback"] = _feedback_list(reason)
                            item["claim"] = None
                            item["autorun_retry_count"] = 0
                            item.pop("last_ai_error", None)
                            item["state_revision"] += 1
                            hit = True
                    if hit:
                        rework_hit = True
                        if g.get("delivery"):
                            g.setdefault("revoked_deliveries", []).append({**g["delivery"], "revoked_at": _svc().utc_now_iso(), "reason": reason})
                            g["delivery"] = None
                        self._invalidate_candidate(db, key, g)
                        g["state_revision"] += 1
                if rework_hit:
                    # Same-head old QA-FINAL must not pass the release gate:
                    # bump the rework generation (flushed to the total
                    # merger after this transaction commits).
                    plan["rework_generation"] = int(plan.get("rework_generation") or 0) + 1
                    self._queue_total_rework_invalidation(key, reason)
            else:
                raise OrchestratorError("ERR_EXEC_CONFLICT", f"未知控制指令: {ctrl_action}")
            self._emit(db, key, None, kind, {}, received_event=event)
            self._save(db, key, plan)
            db.execute("INSERT INTO execution_remote_inbox VALUES (?,?,?,?)", (*key, event_id, digest))
            return False
        if kind == "execution_status_report":
            plan = plan or {**draft, "dispatched": {}}
            plan["last_e12_report"] = payload
            self._emit(db, key, None, kind, {}, received_event=event)
            self._save(db, key, plan)
            db.execute("INSERT INTO execution_remote_inbox VALUES (?,?,?,?)", (*key, event_id, digest))
            return False
        gid = payload.get("group_id")
        require(isinstance(gid, str) and gid in draft["groups"], "远程消息的执行组不存在。")
        require(not plan or draft["graph_sha256"] == plan["graph_sha256"], "当前任务图已改变。")
        plan = plan or {**draft, "dispatched": {}}
        group = plan["dispatched"].get(gid)
        active = self._confirmed_active(session, plan)
        if kind == "group_dispatched":
            # 若仅因 CANCEL_INFLIGHT 暂停（非永久 REVOKE_SPEC、非显式 PAUSE），同版本收到
            # 合法新一轮派单时自动解除暂停并继续接单。
            if (
                not plan.get("revoked")
                and plan.get("paused_by_cancel_inflight")
                and event.get("emitted_by") == "orchestrator"
            ):
                plan["paused_by_orchestrator"] = False
                plan.pop("pause_reason", None)
                plan.pop("paused_by_cancel_inflight", None)
            # 接单 gate (item 4): a paused/revoked plan takes no new grants.
            self._require_not_paused_or_revoked(plan, "接单")
            replaced_group = group
            auth = payload.get("authorization_id")
            grant_sha = stable_json_sha256({"payload": payload, "attachment": attachment})
            require(not group or auth not in (group.get("superseded_authorizations") or []),
                    "E1 授权已被更新的派单替代。")
            # 第 8 项：同一组、同一授权 ID、同一修订的重送（编排层丢回包后
            # 复用落盘待发事件）是重复接单，判重返回，不重复建单也不拒绝。
            # 换新授权的重派仍走下方 redispatchable 校验。
            if (
                group is not None
                and event["emitted_by"] == "orchestrator"
                and payload.get("authorization_id") == group["manifest"]["authorization_id"]
                and payload.get("revision_seq") == group["manifest"]["revision_seq"]
            ):
                require(not group.get("grant_sha256") or group["grant_sha256"] == grant_sha,
                        "E1 授权 ID 已绑定不同派单内容。")
                db.execute("INSERT INTO execution_remote_inbox VALUES (?,?,?,?)", (*key, event_id, digest))
                return True
            change = (group or {}).get("acceptance_redispatch")
            directive = payload.get("rework_directive") or {}
            changes = (((published or {}).get("acceptance") or {}).get("acceptance_basis") or {}).get(
                "acceptance_contract", {}).get("change_log") or []
            if change:
                require(bool(changes) and changes[-1]["group_id"] == gid
                        and directive.get("criteria_change_id") == change["change_id"]
                        and directive.get("failed_task_ids") == [change["task_id"]],
                        "CCR 后的新授权必须与已批准的调标范围一致。")
            valid_spec_upgrade = bool(
                session.parent_version
                and session.parent_version != session.spec_version
                and not plan.get("revoked")
                and (
                    bundle.diff_summary is None
                    or (
                        bundle.diff_summary.from_version == session.parent_version
                        and bundle.diff_summary.to_version == session.spec_version
                    )
                )
            )
            require(
                (not session.parent_version or valid_spec_upgrade)
                and (group is None or change or self._redispatchable_group(group)),
                "已有授权或规格升级，请使用新的试点通道。",
            )
            require(event["emitted_by"] == "orchestrator" and not self._group_waiting(session, draft["groups"][gid], active),
                    "授权方或上游生效回执不符。")
            prior_delivery = (replaced_group or {}).get("delivery") or {}
            revocation = (replaced_group or {}).get("release_rework_receipt")
            if revocation:
                directive = payload.get("rework_directive") or {}
                require(directive.get("release_rework_id") == revocation["rework_id"]
                        and directive.get("previous_authorization_id") == revocation["authorization_id"]
                        and directive.get("rework_generation") == revocation["rework_generation"]
                        and set(directive.get("failed_task_ids") or ()) == set(revocation["task_ids"]),
                        "E1 返工授权与本组撤回回执不符。")
            elif not change and (prior_delivery.get("e8_audit") or {}).get("status") != "TECH_REJECTED":
                upgrade_ignored = set()
                if valid_spec_upgrade:
                    carried_ids = set((attachment.get("carried_reused_tasks") or {}).keys()) | set(
                        payload.get("reused_task_ids") or ()
                    )
                    for _tid in draft["groups"][gid]["task_ids"]:
                        _t = session.tasks.get(_tid)
                        if _t is None:
                            continue
                        if (
                            _tid in carried_ids
                            or getattr(_t, "delta_tag", None) in ("REUSED", "DIRTY_RERUN", "NEW", "RETAINED")
                            or (_t.state == TaskStatus.SKIPPED and bool(getattr(getattr(_t, "skip", None), "waiver", False)))
                        ):
                            upgrade_ignored.add(_tid)
                self._require_unowned_tasks(session, [draft["groups"][gid]], ignore_task_ids=upgrade_ignored)
            entry = draft["groups"][gid]
            is_v2_grant = isinstance(attachment.get("task_contexts"), dict)
            is_bootstrap = entry.get("group_kind") == "bootstrap"
            auth_tasks = dict(session.tasks)
            if not is_v2_grant:
                external = attachment.get("external_tasks")
                require(isinstance(external, dict) and external.keys() == set(entry["external_tasks"]),
                        "E1 外部前置任务集合不符。")
                for tid, reference in external.items():
                    require(isinstance(reference, dict) and isinstance(reference.get("commit"), str)
                            and bool(reference["commit"]) and isinstance(reference.get("artifacts"), list),
                            "E1 外部前置证据无效。")
                    auth_tasks[tid] = auth_tasks[tid].model_copy(update={
                        "last_commit": reference["commit"],
                        "artifacts": [ArtifactFile.model_validate(file) for file in reference["artifacts"]],
                    })
            else:
                external = attachment.get("external_tasks") or {}
                for tid, reference in external.items():
                    if tid in auth_tasks and isinstance(reference, dict) and reference.get("commit"):
                        auth_tasks[tid] = auth_tasks[tid].model_copy(update={
                            "last_commit": str(reference["commit"]),
                            "artifacts": [ArtifactFile.model_validate(file) for file in (reference.get("artifacts") or [])],
                        })
            tech_commit = attachment.get("tech_commit") or attachment.get("head_commit")
            if not is_bootstrap:
                require(isinstance(tech_commit, str) and 4 <= len(tech_commit) <= 64
                        and all(c in "0123456789abcdef" for c in tech_commit)
                        and ("TECH-001" not in external or external["TECH-001"]["commit"] == tech_commit),
                        "E1 技术工程提交无效。")
                if "TECH-001" in auth_tasks:
                    auth_tasks["TECH-001"] = auth_tasks["TECH-001"].model_copy(update={"last_commit": tech_commit})
            authorized_context = session.model_copy(update={"tasks": auth_tasks})
            group = self._dispatch(authorized_context, bundle, plan, entry, active)
            require(isinstance(auth, str) and str(UUID(auth)) == auth and not any(g["manifest"]["authorization_id"] == auth
                    for g in plan["dispatched"].values()), "远程授权 ID 无效。")
            group["manifest"]["authorization_id"] = auth
            group["grant_sha256"] = grant_sha
            acceptance = (published or {}).get("acceptance") or {}
            if (acceptance.get("acceptance_basis") or {}).get("acceptance_contract"):
                from se_contracts.acceptance_contract import contract_context
                from se_contracts.context import filter_compile_warnings_for_task

                contexts = attachment.get("task_contexts") or {}
                for tid in entry["task_ids"]:
                    ctx = contexts.get(tid) or {}
                    expected = contract_context(published, tid)
                    task_ref = session.tasks.get(tid) if isinstance(getattr(session, "tasks", None), dict) else None
                    req_id = getattr(task_ref, "req_id", None) or ctx.get("req_id")
                    for field_name, value in expected.items():
                        if field_name == "acceptance_contract_compile_warnings":
                            # L2 packs task contexts with compile warnings filtered to
                            # current-task + global scope; compare against the same
                            # filtered view (or the unfiltered contract warnings) while
                            # every other acceptance contract field stays strict.
                            filtered = filter_compile_warnings_for_task(
                                value, task_id=tid, req_id=req_id,
                            )
                            observed_warnings = ctx.get(field_name)
                            require(
                                observed_warnings == filtered or observed_warnings == value,
                                f"E1 验收契约与发布计划不符: {tid}",
                            )
                        else:
                            require(ctx.get(field_name) == value,
                                    f"E1 验收契约与发布计划不符: {tid}")
                group["acceptance_binding"] = {
                    "plan_sha256": published["plan_sha256"],
                    "acceptance_basis_sha256": acceptance["acceptance_basis_sha256"],
                }
            require(type(payload.get("revision_seq")) is int and payload["revision_seq"] == plan["revision_seq"],
                    "E1 计划修订不一致。")
            if is_v2_grant:
                if draft.get("grouping_projection") is not None:
                    manifest = payload.get("manifest") or {}
                    groups = manifest.get("groups") or []
                    require(len(groups) == 1 and set(groups[0].get("task_ids") or []) == set(entry["task_ids"])
                            and groups[0].get("depends_on") == entry["depends_on"],
                            "E1 模块任务或跨组依赖与本地任务图不一致。")
                ws_map = attachment.get("write_scopes") or {}
                require(isinstance(ws_map, dict) and set(entry["task_ids"]) <= set(ws_map.keys()), "E1 写域声明不完整。")
                for tid in entry["task_ids"]:
                    scopes = ws_map.get(tid)
                    require(isinstance(scopes, list) and bool(scopes)
                            and all(is_path_allowed(p, session.tasks[tid].writable_paths) for p in scopes),
                            f"E1 写域超出编排上限: {tid}")
                    # Persist authorized ∩ local scope (item 5): generation
                    # prompts, produce checks and package verification all
                    # read item["write_scope"], so narrowing it here is what
                    # keeps out-of-authorization artifacts from being
                    # accepted under the wider local scope.
                    item = group["items"][tid]
                    narrowed = intersect_write_scopes(scopes, item["write_scope"])
                    require(bool(narrowed),
                            f"E1 授权写域与本地写域无交集: {tid}")
                    item["authorized_write_scope"] = list(scopes)
                    item["write_scope"] = narrowed
                for tid, fingerprint in fingerprint_items(group).items():
                    group["items"][tid]["input_fingerprint"] = fingerprint
                group["remote_context_sha256"] = self._remote_context(session)
                group["v2_remote_grant"] = True
                # F10：派发时的 engine_selection_source 随组落盘；重启重建
                # SessionState 时即使来源拼写是自定义值（如 driver 名），
                # 基线比对也能按派发口径复原，不再误判 baseline_matches。
                group["engine_selection_source"] = (
                    session.tech_profile.engine_selection_source
                    if session.tech_profile else None)
            else:
                from .total_adapter import strip_manifest_v3_keys
                require(stable_json_sha256(strip_manifest_v3_keys(payload.get("manifest")))
                        == stable_json_sha256(group["manifest"])
                        and attachment == self._grant_fields(authorized_context, group, entry),
                        "E1 规格、计划修订、契约或写域不一致。")
                group["remote_context_sha256"] = attachment["context_sha256"]
                group["engine_selection_source"] = (
                    attachment.get("engine_selection_source")
                    or (session.tech_profile.engine_selection_source
                        if session.tech_profile else None))
            if replaced_group is not None:
                self._apply_rework_carryover(
                    group, replaced_group, payload.get("rework_directive")
                )
                self._preserve_qa_final_rework_checklists(group, replaced_group)
                if change:
                    group["criteria_change_requests"] = copy.deepcopy(replaced_group["criteria_change_requests"])
            self._merge_guidance_notes(group, attachment)
            # new-SE v6: parse + persist the four E1 top-level directives
            # (plan v3 manifest extras included).  Absent directives ->
            # group carries no "v6" key and legacy behaviour is unchanged.
            from .total_adapter import parse_e1_directives
            self._apply_v6_directives(
                group, parse_e1_directives(payload, attachment), session
            )
            # 第 9 项：E1 budget_slice 按授权持久化，容量/预算检查据此
            # 收紧上限（旧逻辑直接丢弃，独立服务回落默认 2000 次）。
            registered_slice = self._register_authorization_budget(
                db, key, auth,
                payload.get("budget_slice") or attachment.get("budget_slice"),
            )
            if registered_slice:
                group["budget_slice"] = registered_slice
            carried_meta = payload.get("carried_baseline") if isinstance(payload.get("carried_baseline"), dict) else {}
            carried_creds = (
                attachment.get("carried_reused_tasks")
                if isinstance(attachment.get("carried_reused_tasks"), dict)
                else {}
            )
            if carried_creds:
                full_reused = bool(carried_meta.get("full_group_reused"))
                hydrated_tids, _hydrated_arts = self._hydrate_carried_reused_items(
                    db,
                    key,
                    session,
                    bundle,
                    plan,
                    group,
                    carried_creds,
                    full_group_reused=full_reused,
                )
                from_spec = str(
                    carried_meta.get("from_spec_version")
                    or attachment.get("parent_version")
                    or session.parent_version
                    or ""
                )
                group["carried_from_spec"] = from_spec
                group["carried_reused_task_ids"] = sorted(hydrated_tids)
                if full_reused:
                    waived_tids = {
                        tid for tid in entry["task_ids"]
                        if tid in session.tasks
                        and session.tasks[tid].state == TaskStatus.SKIPPED
                        and bool(getattr(getattr(session.tasks[tid], "skip", None), "waiver", False))
                    }
                    require(
                        set(entry["task_ids"]) <= (set(hydrated_tids) | waived_tids),
                        "全复用组存在未通过验真的复用任务，拒绝激活。",
                    )
                    package = self._package_index(group)
                    pkg_sha = delivery_index_sha256(package)
                    cand_id = str(uuid4())
                    delivered_arts = {
                        tid: item["versions"][-1]
                        for tid, item in group["items"].items()
                        if item.get("versions")
                    }
                    merger = self._get_total_merger() if hasattr(self, "_get_total_merger") else None
                    if self.integration_owner == INTEGRATION_OWNER_EXECUTION and merger is not None:
                        # Defer TotalMerger SQLite write until after BEGIN IMMEDIATE commits
                        # (avoids SQLite write-lock deadlock and lets TotalMerger read the
                        # newly committed v1.1.0 execution_plans row).
                        group["carried_materialization_pending"] = {
                            "from_spec": from_spec,
                            "group_entry": {
                                **entry,
                                "release_authorization": {
                                    "authorization_id": auth,
                                    "revision_seq": plan["revision_seq"],
                                    "graph_sha256": plan.get("graph_sha256"),
                                    "carried_from_spec": from_spec,
                                },
                            },
                            "carried_reused_tasks": copy.deepcopy(carried_creds),
                            "plan_groups": copy.deepcopy(plan.get("groups")),
                            "authorization_id": auth,
                            "revision_seq": plan["revision_seq"],
                            "package": package,
                            "package_sha256": pkg_sha,
                            "candidate_id": cand_id,
                            "artifacts": delivered_arts,
                        }
                        pending_q = getattr(self, "_pending_carried_materializations", None)
                        if pending_q is None:
                            pending_q = []
                            self._pending_carried_materializations = pending_q
                        pending_q.append((key, gid, session, bundle))
                    else:
                        merged_at = _svc().utc_now_iso()
                        first_cred = next(iter(carried_creds.values()))
                        verified_hashes = {
                            f["path"]: f["sha256"]
                            for item in group["items"].values()
                            if item.get("versions")
                            for f in item["versions"][-1].get("files") or []
                        }
                        receipt_body = {
                            "schema_version": "carried_merge_receipt/v1",
                            "project_id": session.project_id,
                            "spec_version": session.spec_version,
                            "from_spec_version": from_spec,
                            "group_id": gid,
                            "authorization_id": auth,
                            "revision_seq": int(plan["revision_seq"]),
                            "candidate_id": cand_id,
                            "package_sha256": pkg_sha,
                            "reused_task_ids": sorted(hydrated_tids),
                            "integration_base": str(first_cred.get("candidate_commit") or ""),
                            "candidate_commit": str(first_cred.get("candidate_commit") or ""),
                            "candidate_tree": str(first_cred.get("candidate_tree") or first_cred.get("candidate_commit") or ""),
                            "verified_file_hashes": dict(verified_hashes),
                            "tree_files": dict(verified_hashes),
                            "merged_at": merged_at,
                            "verification_mode": str(first_cred.get("verification_mode") or "carried_baseline"),
                        }
                        carried_receipt = {
                            **receipt_body,
                            "receipt_sha256": stable_json_sha256(receipt_body),
                        }
                        group["candidate"] = {**package, "candidate_id": cand_id, "package_sha256": pkg_sha}
                        group["delivery"] = {
                            **group["candidate"],
                            "status": "MILESTONE_ACTIVE",
                            "delivered_at": carried_receipt["merged_at"],
                            "activated_at": carried_receipt["merged_at"],
                            "milestone_id": group["checkpoint"],
                            "candidate_commit": carried_receipt["candidate_commit"],
                            "candidate_tree": carried_receipt["candidate_tree"],
                            "integration_base": carried_receipt["integration_base"],
                            "tree_files": carried_receipt["tree_files"],
                            "carried_from_spec": from_spec,
                            "carried_merge_receipt": carried_receipt,
                            "total_package_status": "MERGED",
                            "total_submission": "submitted",
                            "v6_delivered_emitted_for": pkg_sha,
                        }
                        self._emit(
                            db,
                            key,
                            group,
                            "task_package_delivered",
                            {
                                **group["delivery"],
                                "status": "DELIVERED",
                                "carried_merge_receipt": carried_receipt,
                            },
                            "execution",
                            "human_director",
                            attachment={"artifacts": delivered_arts},
                        )
            plan["dispatched"][gid] = group
        else:
            require(group is not None and sequence > group.get("remote_event_seq", 0)
                    and type(payload.get("revision_seq")) is int and not group.get("abandoned")
                    and not group.get("pending_review")
                    and not any(old.get("package_sha256") == payload.get("package_sha256")
                                for old in group.get("revoked_deliveries") or [])
                    and (group["manifest"]["authorization_id"], group["manifest"]["revision_seq"])
                    == (payload.get("authorization_id"), payload.get("revision_seq"))
                    and (group.get("v2_remote_grant") or self._baseline_matches(session, group))
                    and self._upstream_matches(group, active)
                    and not self._group_waiting(session, draft["groups"][gid], active),
                    "授权已变化、已撤回或不再具备接收资格。")
            if kind == "task_package_delivered":
                require(session.project_state in MUTABLE_PROJECT_STATES
                        and event["emitted_by"] == "human_director", "E8 交付必须经过任务包终验。")
                require(not any(gid in block["affected_groups"] for block in active_freezes(plan)), "执行组处于冻结状态。")
                self._import_delivery(session, bundle, group, payload, attachment)
            else:
                self._import_receipt(group, event, attachment)
                if kind == "task_package_tech_result" and payload.get("status") == "TECH_ACCEPTED":
                    # 接受结论 supersede 历史返工停止标记。
                    group.pop("rework_stop", None)
                if kind == "task_package_tech_result" and payload.get("status") == "TECH_REJECTED":
                    stop = payload.get("rework_stop")
                    if isinstance(stop, dict) and stop.get("stop_code"):
                        group["rework_stop"] = copy.deepcopy(stop)
                    # L2 因缺委托回执拒收并请求补发（波48-60 TG-M03
                    # 补发链最后一环）：清 once-per-package 标记，
                    # reconcile 随即补发带回执的同一交付包。仅当请求
                    # 仅对绑定当前已合流候选包的补发请求清标记，
                    # 伪造/错包请求不触发。
                    resend = payload.get("resend_request")
                    delivery = group.get("delivery") or {}
                    if (isinstance(resend, dict)
                            and resend.get("kind") == "merge_audit_receipt"
                            and resend.get("package_sha256") == delivery.get("package_sha256")
                            and resend.get("candidate_id") == delivery.get("candidate_id")
                            and delivery.get("status") == "MILESTONE_ACTIVE"):
                        delivery.pop("v6_delivered_emitted_for", None)
                        delivery["receipt_resend_requested_at"] = _svc().utc_now_iso()
                        # 立即补发，不等下一次 reconcile：autorun 的
                        # reconcile 可能先于 inbox 导入执行，拖到下一波
                        # L2 会重复拒收并撞 marker 校验（波64 实证）。
                        self._emit_v6_delivered(db, key, group, session)
            group["state_revision"] += 1
        group["remote_event_seq"] = sequence
        self._emit(db, key, group, kind, {}, received_event=event)
        self._save(db, key, plan)
        db.execute("INSERT INTO execution_remote_inbox VALUES (?,?,?,?)", (*key, event_id, digest))
        return False

    def _import_delivery(self, session, bundle, group, payload, attachment):
        require(not group["candidate"] and not group["delivery"] and payload.get("status") == "DELIVERED"
                and isinstance(payload.get("delivered_at"), str) and bool(payload["delivered_at"]),
                "执行组已有交付或交付状态无效。")
        artifacts = attachment.get("artifacts")
        require(isinstance(artifacts, dict) and artifacts.keys() == group["items"].keys(), "远程必需交付项不完整。")
        blob_store = getattr(self.remote, "blob_store", None)
        for tid, item in group["items"].items():
            artifact = artifacts[tid]
            require(isinstance(artifact, dict) and artifact.get("artifact_id") == tid
                    and type(artifact.get("version")) is int and artifact["version"] > 0
                    and isinstance(artifact.get("producer"), str) and bool(artifact["producer"])
                    and isinstance(artifact.get("checks"), list) and bool(artifact["checks"])
                    and all(isinstance(c, dict) and c.get("result") == "PASS" for c in artifact["checks"])
                    and isinstance(artifact.get("bindings"), list)
                    and isinstance(artifact.get("files"), list) and bool(artifact["files"]), "远程产物结构或证据无效。")
            for file in artifact["files"]:
                has_text = isinstance(file.get("text"), str)
                has_b64 = isinstance(file.get("base64"), str) or isinstance(file.get("content_b64"), str)
                has_ref = isinstance(file.get("storage_ref"), str) and bool(file["storage_ref"])
                require(isinstance(file, dict) and isinstance(file.get("path"), str)
                        and isinstance(file.get("sha256"), str)
                        and (has_text or has_b64 or has_ref),
                        "远程产物文件结构无效。")
                decoded = _svc().artifact_bytes(file, blob_store=blob_store)
                require("bytes" not in file or file["bytes"] == len(decoded), "远程二进制文件长度不符。")
                if has_ref and not has_text and not has_b64:
                    # Keep storage_ref intact; also allow downstream hash checks via blob_store
                    pass
            if not item.get("derived"):
                task = session.tasks[item["source_task_id"]]
                audio_events = (next(len(req.trigger_event_ids) for req in bundle.audio_requirements.stage_deliverables
                                     if req.req_id == task.req_id) if task.kind == TaskKind.AUD else 0)
                engine_id = (
                    getattr(session.tech_profile, "engine_plugin_id", None)
                    if session.tech_profile is not None
                    else None
                )
                needed, _ = _svc().mock_output_paths(
                    task.kind.value,
                    task.req_id or task.task_id,
                    audio_events=audio_events,
                    engine_plugin_id=engine_id,
                )
                require(set(needed) <= {file["path"] for file in artifact["files"]}, "远程产物缺少必需输出。")
            claimed_items = payload.get("items")
            claimed = claimed_items.get(tid) if isinstance(claimed_items, dict) else None
            require(isinstance(claimed, dict) and type(claimed.get("state_revision")) is int
                    and claimed["state_revision"] > 0, "远程件审批修订无效。")
            item.update(state="APPROVED", state_revision=claimed["state_revision"], versions=[artifact])
        for item in group["items"].values():
            artifact = item["versions"][-1]
            require(artifact.get("input_sha256") == artifact_input(group, item), "远程产物输入指纹过期。")
            self._validate_remote_landing(group, item, artifact)
        package = self._package_index(group)
        candidate_id = payload.get("candidate_id")
        require(isinstance(candidate_id, str) and str(UUID(candidate_id)) == candidate_id
                and delivery_index_matches(payload, package)
                and all(payload.get(k) == v for k, v in package.items()), "远程包摘要或候选索引不符。")
        revision_fields = {key: payload[key] for key in ("package_revision", "merge_revision") if key in payload}
        group["candidate"] = {**package, **revision_fields, "candidate_id": candidate_id,
                              "package_sha256": payload["package_sha256"]}
        group["delivery"] = {**group["candidate"], "status": "DELIVERED",
                             "delivered_at": payload.get("delivered_at")}
        if payload.get("pending_criteria_changes"):
            group["delivery"]["pending_criteria_changes"] = copy.deepcopy(
                payload.get("pending_criteria_changes"))

    @staticmethod
    def _validate_remote_landing(group, item, artifact):
        bindings = artifact["bindings"]
        if not item.get("derived"):
            require(not bindings, "未授权落地绑定。")
            return
        source = group["items"][item["source_task_id"]]["versions"][-1]
        expected = {"source_task_id": item["source_task_id"], "source_version": source["version"],
                    "source_sha256": source["sha256"],
                    "references": [{"path": f["path"], "sha256": f["sha256"]} for f in source["files"]]}
        files = artifact["files"]
        require(bindings == [expected] and len(files) == 1 and files[0]["path"] == f'{item["write_scope"][0]}index.json'
                and json.loads(_svc().artifact_bytes(files[0])) == expected, "远程落地索引未绑定已经批准的源件。")

    @staticmethod
    def _import_receipt(group, event, attachment):
        delivery = group["delivery"]
        payload = event["payload"]
        bound = {"candidate_id", "package_sha256", "manifest_sha256", "baseline"}
        # 缺回执补发请求只以 candidate+package 绑定：L2 手里的
        # manifest/baseline 可能正是漂移前的旧值（波61-62 TG-M03
        # 实证），要求四字段全等会把补发请求本身拒之门外。
        resend = payload.get("resend_request")
        if (event["event_type"] == "task_package_tech_result"
                and payload.get("status") == "TECH_REJECTED"
                and isinstance(resend, dict)
                and resend.get("kind") == "merge_audit_receipt"
                and resend.get("candidate_id") == (delivery or {}).get("candidate_id")
                and resend.get("package_sha256") == (delivery or {}).get("package_sha256")):
            bound = {"candidate_id", "package_sha256"}
        require(not attachment and delivery and all(payload.get(k) == delivery[k] for k in bound),
                "E8 回执未绑定当前交付。")
        if delivery["status"] == "MILESTONE_ACTIVE":
            # 补发请求处理中 marker 已清、补发包在途时，L2 重复发来
            # 的同一拒收回执应幂等接受，不得以 marker 不符拒收。
            resend_pending = bool(delivery.get("receipt_resend_requested_at")) and isinstance(
                payload.get("resend_request"), dict)
            require(group.get("v6") and (delivery.get("v6_delivered_emitted_for") == delivery["package_sha256"]
                                         or resend_pending),
                    "E8 回执未绑定执行层合流交付。")
            if event["event_type"] == "task_package_tech_result":
                require(event["emitted_by"] == "orchestrator" and payload.get("status") in {
                    "TECH_ACCEPTED", "TECH_REJECTED",
                }, "委托 E8 技术回执无效。")
                if payload["status"] == "TECH_ACCEPTED":
                    require(delivery.get("merge_audit_receipt") and all(payload.get(field) == delivery.get(field)
                            for field in ("candidate_commit", "candidate_tree", "integration_base")),
                            "委托 E8 回执的 Git 基线不匹配。")
                delivery["e8_audit"] = dict(payload)
            else:
                require(event["emitted_by"] == "human_director" and payload.get("status") == "MILESTONE_ACTIVE"
                        and (delivery.get("e8_audit") or {}).get("status") == "TECH_ACCEPTED"
                        and payload.get("candidate_commit") == delivery.get("candidate_commit"),
                        "委托 E8 生效回执无效。")
                delivery["remote_activation_event"] = event["event_id"]
            return
        technical = {"candidate_commit", "candidate_tree", "integration_base", "verification", "accepted_at",
                     "tree_files", "managed_outputs", "check_version"}
        status = payload.get("status")
        if event["event_type"] == "task_package_tech_result":
            require(event["emitted_by"] == "orchestrator" and status in {"TECH_ACCEPTED", "TECH_REJECTED", "SUSPENDED_REQ_DEFECT"},
                    "技术接收回执无效。")
            if status == "TECH_ACCEPTED":
                require(technical <= payload.keys() and all(isinstance(payload.get(k), str) and payload[k]
                        for k in ("candidate_commit", "candidate_tree", "integration_base", "accepted_at"))
                        and isinstance(payload["verification"], list) and all(
                            isinstance(row, dict) and {"result", "detail"} <= row.keys() for row in payload["verification"]),
                        "技术回执未绑定集成提交及基线。")
                files = payload["tree_files"]
                managed = set(payload.get("managed_outputs") or {})
                require(isinstance(files, dict) and all(path in managed or files.get(path) == sha
                        for item in delivery["items"].values() for path, sha in item["files"].items()),
                        "技术回执的候选树文件摘要与交付不符。")
            elif status == "TECH_REJECTED":
                failure = payload.get("failure")
                require(isinstance(failure, dict) and {"code", "detail", "evidence"} <= failure.keys()
                        and isinstance(failure["evidence"], dict), "技术拒收回执缺少失败证据。")
            for field in technical | {"failure", "rejected_at", "requirement_defects"}:
                delivery.pop(field, None)
            delivery.update({k: payload[k] for k in (technical | {"failure", "rejected_at", "requirement_defects"}) & payload.keys()})
            if status == "TECH_REJECTED" and isinstance(payload.get("failure"), dict):
                _svc()._inject_e8_failure_feedback(group, payload["failure"])
        else:
            require(event["emitted_by"] == "human_director" and status == "MILESTONE_ACTIVE"
                    and delivery["status"] == "TECH_ACCEPTED" and all(payload.get(k) == delivery[k] for k in technical)
                    and (payload.get("milestone_id") == group["checkpoint"] or group.get("v2_remote_grant"))
                    and payload.get("approved_by") == "human_director"
                    and isinstance(payload.get("activated_at"), str) and bool(payload["activated_at"]),
                    "生效回执未绑定当前技术接收和里程碑审批。")
            delivery.update(milestone_id=payload.get("milestone_id") or group["checkpoint"], approved_by=payload["approved_by"],
                            activated_at=payload["activated_at"], remote_activation_event=event["event_id"])
        delivery["status"] = status

    def receive_protocol_event(self, session, bundle, event, attachment):
        """Ingest one L2 protocol event pushed over the HTTP bridge."""
        key = (session.project_id, session.spec_version)
        require(self.remote and getattr(self.remote, "http_bridge", False),
                "HTTP 协议桥未启用。")
        require(self.remote_role(session) == "execution", "当前执行项目未绑定 HTTP 协议角色。")
        digest = self.remote.decode_event(event, attachment, key)
        stored_event = {k: v for k, v in event.items() if k != "mac"} if isinstance(event, dict) else event
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                sequence = db.execute(
                    "SELECT COALESCE(MAX(seq), 0) + 1 FROM execution_events "
                    "WHERE project_id=? AND spec_version=?",
                    key,
                ).fetchone()[0]
                replay = self._receive_remote(db, key, session, bundle, sequence, stored_event, attachment, digest)
                db.commit()
            except Exception:
                db.rollback()
                raise
        self._flush_total_rework_invalidations()
        self._flush_carried_materializations()
        return {"received": not replay, "duplicate": bool(replay), "sequence": sequence,
                "event_id": event["event_id"]}

    def _flush_carried_materializations(self):
        """Materialize queued full-reused groups in TotalMerger outside SQLite BEGIN IMMEDIATE."""
        pending_q = getattr(self, "_pending_carried_materializations", None)
        if not pending_q:
            return
        batch = list(pending_q)
        pending_q.clear()
        merger = self._get_total_merger() if hasattr(self, "_get_total_merger") else None
        for key, gid, session, bundle in batch:
            with closing(self._connect()) as db:
                plan = self._load(db, key)
            group = (plan or {}).get("dispatched", {}).get(gid)
            pending = (group or {}).get("carried_materialization_pending")
            if not isinstance(pending, dict) or merger is None:
                continue
            try:
                mat = merger.materialize_carried_group(
                    key[0],
                    key[1],
                    parent_version=pending["from_spec"],
                    group_id=gid,
                    group_entry=pending["group_entry"],
                    carried_reused_tasks=pending["carried_reused_tasks"],
                    plan_groups=pending.get("plan_groups"),
                    session=session,
                    bundle=bundle,
                    authorization_id=pending["authorization_id"],
                    revision_seq=pending["revision_seq"],
                    package_sha256=pending["package_sha256"],
                    candidate_id=pending["candidate_id"],
                )
            except Exception as exc:
                # Materialization failed (e.g. hash mismatch / unmerged parent):
                # remove the pending grant so L2 falls back cleanly to dirty rerun.
                with closing(self._connect()) as db, db:
                    db.execute("BEGIN IMMEDIATE")
                    plan_cur = self._load(db, key)
                    if plan_cur and gid in (plan_cur.get("dispatched") or {}):
                        plan_cur["dispatched"].pop(gid, None)
                        self._save(db, key, plan_cur)
                raise OrchestratorError("ERR_EXEC_CONFLICT", f"复用基线物化失败 ({gid}): {exc}") from exc

            carried_receipt = mat["carried_merge_receipt"]
            with closing(self._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                plan_cur = self._load(db, key)
                if not plan_cur or gid not in (plan_cur.get("dispatched") or {}):
                    continue
                g_cur = plan_cur["dispatched"][gid]
                g_cur.pop("carried_materialization_pending", None)
                pkg_sha = pending["package_sha256"]
                cand_id = pending["candidate_id"]
                g_cur["candidate"] = {**pending["package"], "candidate_id": cand_id, "package_sha256": pkg_sha}
                g_cur["delivery"] = {
                    **g_cur["candidate"],
                    "status": "MILESTONE_ACTIVE",
                    "delivered_at": carried_receipt["merged_at"],
                    "activated_at": carried_receipt["merged_at"],
                    "milestone_id": g_cur["checkpoint"],
                    "candidate_commit": carried_receipt["candidate_commit"],
                    "candidate_tree": carried_receipt["candidate_tree"],
                    "integration_base": carried_receipt["integration_base"],
                    "tree_files": carried_receipt["tree_files"],
                    "carried_from_spec": pending["from_spec"],
                    "carried_merge_receipt": carried_receipt,
                    "total_package_status": "MERGED",
                    "total_submission": "submitted",
                    "v6_delivered_emitted_for": pkg_sha,
                }
                g_cur["state_revision"] += 1
                self._emit(
                    db,
                    key,
                    g_cur,
                    "task_package_delivered",
                    {
                        **g_cur["delivery"],
                        "status": "DELIVERED",
                        "carried_merge_receipt": carried_receipt,
                    },
                    "execution",
                    "human_director",
                    attachment={"artifacts": pending["artifacts"]},
                )
                self._save(db, key, plan_cur)

    def poll_protocol_events(self, session, after_seq=0, limit=100):
        """Return unacknowledged execution-side protocol messages for L2 (has_more + optional mac)."""
        key = (session.project_id, session.spec_version)
        require(self.remote and getattr(self.remote, "http_bridge", False),
                "HTTP 协议桥未启用。")
        require(self.remote_role(session) == "execution", "当前执行项目未绑定 HTTP 协议角色。")
        limit = max(1, min(int(limit), 100))
        after_seq = max(0, int(after_seq))
        out = []
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT seq, event, attachment FROM execution_remote_outbox "
                "WHERE project_id=? AND spec_version=? AND acknowledged=0 AND COALESCE(rejected,0)=0 AND seq>? "
                "ORDER BY seq LIMIT ?",
                (*key, after_seq, limit + 1),
            ).fetchall()
        has_more = len(rows) > limit
        rows = rows[:limit]
        protocol_key = getattr(self.remote, "protocol_key", None)
        for seq, event_json, attachment_json in rows:
            event = json.loads(event_json)
            attachment = json.loads(attachment_json)
            attachment = self.remote.inline_attachments(attachment)
            if protocol_key:
                event = _svc().sign_event_envelope(event, attachment, protocol_key)
            digest = stable_json_sha256({"event": event, "attachment": attachment})
            out.append({"sequence": seq, "event": event, "attachment": attachment, "digest": digest})
        return {
            "messages": out,
            "has_more": has_more,
            "next_after_seq": out[-1]["sequence"] if out else after_seq,
        }

    def ack_protocol_event(self, session, event_id):
        """Acknowledge an execution-side protocol message after L2 persistence."""
        key = (session.project_id, session.spec_version)
        require(self.remote and getattr(self.remote, "http_bridge", False),
                "HTTP 协议桥未启用。")
        require(isinstance(event_id, str) and event_id, "缺少 event_id。")
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                "SELECT seq, event FROM execution_remote_outbox "
                "WHERE project_id=? AND spec_version=? AND acknowledged=0",
                key,
            ).fetchall()
            for seq, event_json in rows:
                try:
                    event = json.loads(event_json)
                except ValueError:
                    continue
                if event.get("event_id") == event_id:
                    db.execute("UPDATE execution_remote_outbox SET acknowledged=1 WHERE seq=?", (seq,))
                    return {"acknowledged": True, "sequence": seq}
        return {"acknowledged": False}

    def reject_protocol_event(self, session, event_id, reason=""):
        """Persistently quarantine an execution-side outbox message (poison-message isolation)."""
        key = (session.project_id, session.spec_version)
        require(self.remote and getattr(self.remote, "http_bridge", False),
                "HTTP 协议桥未启用。")
        require(isinstance(event_id, str) and event_id, "缺少 event_id。")
        reason_text = str(reason or "")[:500]
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                "SELECT seq, event FROM execution_remote_outbox "
                "WHERE project_id=? AND spec_version=? AND acknowledged=0",
                key,
            ).fetchall()
            for seq, event_json in rows:
                try:
                    event = json.loads(event_json)
                except ValueError:
                    continue
                if event.get("event_id") == event_id:
                    db.execute(
                        "UPDATE execution_remote_outbox SET acknowledged=1, rejected=1, reject_reason=? WHERE seq=?",
                        (reason_text, seq),
                    )
                    return {"rejected": True, "acknowledged": True, "sequence": seq, "reason": reason_text}
        return {"rejected": False, "acknowledged": False}
