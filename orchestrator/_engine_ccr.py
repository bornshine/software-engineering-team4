"""Internal mixin for ``orchestrator.engine``: Criteria change request (CCR) adjudication, independent review, L1 escalation, and change request mixin."""

from __future__ import annotations

from copy import deepcopy
from typing import Any, Dict, List, Optional, Set
from uuid import uuid4

from se_contracts.acceptance_contract import DEFAULT_L1_RETRY_THRESHOLD, L1_ESCALATION_TRIGGER_SOURCE
from se_contracts.schemas import OrchestratorError, SessionState, TaskStatus

from ._engine_helpers import _eng


class _EngineCcrMixin:
    """Criteria change request (CCR) adjudication, independent review, L1 escalation, and change request mixin."""

    def criteria_change_requests(self, project_id: str) -> Dict[str, Any]:
        with self._lock:
            session = self._load_session(project_id)
            state = self._load_e1_e8_state(session)
            if self._reconcile_l1_criteria_changes(session, state):
                self._save_e1_e8_state(project_id, state)
                self.store.save_session(session)
            return dict(state.get("criteria_change_requests") or {})

    def _reconcile_l1_criteria_changes(self, session: SessionState, state: Dict[str, Any]) -> bool:
        """Close L1_CHANGE CCRs when their Delta RFC is approved/rejected or L1 revises."""
        changed = False
        outcomes = state.get("l1_delta_rfc_outcomes") or {}
        for rid, entry in list((state.get("criteria_change_requests") or {}).items()):
            if not isinstance(entry, dict):
                continue
            request = entry.get("request") if isinstance(entry.get("request"), dict) else {}
            if (request.get("change_type") != "L1_CHANGE"
                    or entry.get("status") not in ("AWAITING_DECISION", "APPROVED_PENDING_SCENARIO_G2")):
                continue
            escalation = entry.get("delta_rfc_change_request") or {}
            cr_id = escalation.get("change_request_id")
            outcome = outcomes.get(cr_id) if cr_id else None
            if isinstance(outcome, dict):
                if outcome.get("decision") == "APPROVE":
                    handoff_version = str(outcome.get("new_spec_version") or session.spec_version)
                    entry.update(
                        status="RESOLVED",
                        resolution={
                            "outcome": "DELTA_RFC_APPROVED",
                            "change_request_id": cr_id,
                            "handoff_version": handoff_version,
                            "actor": outcome.get("actor") or "",
                            "reason": outcome.get("reason") or "",
                            "resolved_at": outcome.get("recorded_at") or _eng().utc_now_iso(),
                        },
                        resolved_by_l1=True,
                    )
                    entry.pop("decision", None)
                    self._emit(session, "CRITERIA_CHANGE_RESOLVED_BY_DELTA_RFC", payload={
                        "request_id": rid, "change_request_id": cr_id,
                        "handoff_version": handoff_version,
                    })
                    changed = True
                elif outcome.get("decision") == "REJECT":
                    decision = {
                        "request_id": rid, "group_id": entry.get("group_id"),
                        "authorization_id": entry.get("authorization_id"),
                        "request_sha256": entry.get("request_sha256"),
                        "actor": outcome.get("actor") or "delta_rfc",
                        "reason": outcome.get("reason") or "Delta RFC 驳回",
                        "decided_at": outcome.get("recorded_at") or _eng().utc_now_iso(),
                        "resolution": "DELTA_RFC_REJECTED",
                        "change_request_id": cr_id,
                    }
                    entry.update(status="REJECTED", decision=decision,
                                 resolution={"outcome": "DELTA_RFC_REJECTED",
                                             "change_request_id": cr_id})
                    self._emit(session, "CRITERIA_CHANGE_REJECTED_BY_DELTA_RFC", payload={
                        "request_id": rid, "change_request_id": cr_id})
                    changed = True
            elif (entry.get("base_spec_version")
                    and entry.get("base_spec_version") != session.spec_version):
                entry.update(
                    status="RESOLVED",
                    resolution={
                        "outcome": "DELTA_RFC_APPROVED",
                        "handoff_version": session.spec_version,
                        "previous_handoff_version": entry.get("base_spec_version"),
                        "resolved_at": _eng().utc_now_iso(),
                        "auto_detected": True,
                    },
                    resolved_by_l1=True,
                )
                self._emit(session, "CRITERIA_CHANGE_RESOLVED_BY_DELTA_RFC", payload={
                    "request_id": rid, "change_request_id": cr_id,
                    "handoff_version": session.spec_version,
                })
                changed = True
        return changed

    def record_delta_rfc_outcome(
        self, project_id: str, change_request_id: str, *,
        decision: str, new_spec_version: str = "", actor: str = "", reason: str = "",
    ) -> Dict[str, Any]:
        """Record L1 Delta RFC approval/rejection and close linked L1_CHANGE CCRs."""
        if decision not in {"APPROVE", "REJECT"}:
            raise OrchestratorError("ERR_SCHEMA_INVALID", "Delta RFC 结论必须是 APPROVE 或 REJECT。")
        with self._lock:
            session = self._load_session(project_id)
            state = self._load_e1_e8_state(session)
            outcome = {
                "change_request_id": change_request_id, "decision": decision,
                "new_spec_version": new_spec_version or session.spec_version,
                "actor": actor or "", "reason": reason or "",
                "recorded_at": _eng().utc_now_iso(),
            }
            state.setdefault("l1_delta_rfc_outcomes", {})[change_request_id] = outcome
            changed = self._reconcile_l1_criteria_changes(session, state)
            self._save_e1_e8_state(project_id, state)
            self.store.save_session(session)
            self._emit(session, "DELTA_RFC_OUTCOME_RECORDED", payload=outcome)
            entries = {rid: entry for rid, entry in (state.get("criteria_change_requests") or {}).items()
                       if isinstance(entry, dict)
                       and (entry.get("delta_rfc_change_request") or {}).get("change_request_id")
                       == change_request_id}
            return {"outcome": outcome, "reconciled": changed,
                    "criteria_change_requests": deepcopy(entries)}

    def _l1_retry_threshold(self, project_id: str) -> int:
        raw = self.config.get("l1_escalation") if isinstance(self.config, dict) else None
        if isinstance(raw, dict) and isinstance(raw.get(project_id), dict):
            cfg = raw[project_id]
        elif isinstance(raw, dict):
            cfg = raw
        else:
            cfg = {}
        value = cfg.get("retry_threshold", cfg.get("default_retry_threshold",
                                                    DEFAULT_L1_RETRY_THRESHOLD))
        if type(value) is not int or not 1 <= value <= 50:
            return DEFAULT_L1_RETRY_THRESHOLD
        return value

    def _maybe_escalate_l1_contradiction(
        self, session: SessionState, state: Dict[str, Any], request_id: str
    ) -> Optional[Dict[str, Any]]:
        entry = (state.get("criteria_change_requests") or {}).get(request_id)
        if not isinstance(entry, dict):
            return None
        request = entry.get("request") if isinstance(entry.get("request"), dict) else {}
        if (entry.get("status") != "AWAITING_DECISION"
                or request.get("change_type") != "L1_CHANGE"):
            return entry.get("delta_rfc_change_request")
        if entry.get("delta_rfc_change_request"):
            return entry["delta_rfc_change_request"]
        task_id = str(request.get("task_id") or "")
        task = session.tasks.get(task_id)
        if task is None:
            return None
        threshold = self._l1_retry_threshold(session.project_id)
        try:
            observed = max(int(request.get("attempt_count") or 0),
                           int(getattr(task, "attempts_failed", 0) or 0))
        except (TypeError, ValueError):
            observed = 0
        if observed < threshold:
            return None
        evidence = deepcopy(request.get("evidence") if isinstance(request.get("evidence"), list) else [])
        evidence_sha = _eng().stable_json_sha256(evidence)
        dedupe_key = _eng().stable_json_sha256({
            "task_id": task_id, "ac_id": request.get("ac_id"),
            "source_req_id": request.get("source_req_id"),
            "source_ac_id": request.get("source_ac_id"),
            "original_standard": request.get("original_standard"),
            "proposed_standard": request.get("proposed_standard"),
        })
        dedupe = state.setdefault("l1_delta_rfc_dedupe", {})
        escalations = state.setdefault("l1_delta_rfc_escalations", {})
        now = _eng().utc_now_iso()
        reason = (
            f"L1 验收意图矛盾（CCR {request_id}，任务 {task_id} / {request.get('ac_id')} "
            f"已尝试 {observed} 次，达到阈值 {threshold}）：{request.get('reproduction') or ''}"
        ).strip()
        prior_id = dedupe.get(dedupe_key)
        if prior_id:
            record = {
                "change_request_id": prior_id,
                "trigger_source": L1_ESCALATION_TRIGGER_SOURCE,
                "deduped": True,
                "threshold": threshold,
                "observed_retries": observed,
                "trigger_reason": reason,
                "evidence": evidence,
                "evidence_sha256": evidence_sha,
                "task_id": task_id,
                "ac_id": request.get("ac_id"),
                "source_req_id": request.get("source_req_id"),
                "source_ac_id": request.get("source_ac_id"),
                "ccr_request_id": request_id,
                "human_l1_approval_required": True,
                "recorded_at": now,
            }
            escalations[request_id] = record
            entry["delta_rfc_change_request"] = record
            entry["l1_human_approval_required"] = True
            self._emit(session, "CRITERIA_CHANGE_ESCALATION_DEDUPED", payload={
                "request_id": request_id, "change_request_id": prior_id,
                "dedupe_key": dedupe_key,
            })
            return record
        audit = {
            "trigger_reason": reason,
            "evidence": evidence,
            "evidence_sha256": evidence_sha,
            "threshold": threshold,
            "observed_retries": observed,
            "ccr_request_id": request_id,
            "task_id": task_id,
            "ac_id": request.get("ac_id"),
            "source_req_id": request.get("source_req_id"),
            "source_ac_id": request.get("source_ac_id"),
            "human_l1_approval_required": True,
        }
        cr = _eng().build_and_export_change_request(
            session,
            self.store,
            trigger_source=L1_ESCALATION_TRIGGER_SOURCE,
            impacted_req_ids=[str(request.get("source_req_id") or task.req_id or task_id)],
            problem_statement=reason,
            requested_delta=(
                f"{request.get('proposed_standard')}"
                f"（等价/替代验证：{request.get('replacement_verification')}）"
            ),
            audit_metadata=audit,
        )
        record = {
            **audit,
            "change_request_id": cr.request_id,
            "trigger_source": L1_ESCALATION_TRIGGER_SOURCE,
            "processed_at": now,
        }
        dedupe[dedupe_key] = cr.request_id
        escalations[request_id] = record
        entry["delta_rfc_change_request"] = record
        entry["l1_human_approval_required"] = True
        self._emit(session, "CRITERIA_CHANGE_ESCALATED_L1", payload=record)
        return record

    def _independent_reviewers_for(self, project_id: str) -> Optional[Set[str]]:
        raw = self.config.get("independent_reviewers") if isinstance(self.config, dict) else None
        if isinstance(raw, dict):
            raw = raw.get(project_id)
        if raw is None:
            return None
        if not isinstance(raw, list) or any(
                not isinstance(item, str) or not item.strip() for item in raw):
            raise OrchestratorError(
                "ERR_CONFIG_INVALID", "independent_reviewers 必须是独立复核主体名单。")
        return {item.strip().lower() for item in raw}

    def adjudicate_criteria_change(
        self, project_id: str, request_id: str, *,
        actor: str = "", signature: str = "", decision: str = "", reason: str = "",
        request_sha256: str = "", expected_plan_sha256: str = "",
        expected_acceptance_basis_sha256: str = "", authorization_id: str = "",
        group_id: str = "", approval_mode: str = "", auto_approver: str = "",
    ) -> Dict[str, Any]:
        """Human-signed general CCR adjudication (approve/reject, sealed to request digest)."""
        with self._lock:
            session = self._load_session(project_id)
            bundle = self._get_bundle(session)
            state = self._load_e1_e8_state(session, bundle)
            entry = (state.get("criteria_change_requests") or {}).get(request_id)
            if not isinstance(entry, dict):
                raise OrchestratorError("ERR_CRITERIA_ADJUDICATION_STALE", "找不到此 CCR。")
            if entry.get("status") != "AWAITING_DECISION":
                raise OrchestratorError(
                    "ERR_CRITERIA_ADJUDICATION_STALE", "该 CCR 已有决议，旧裁决不得复用。")
            plan = (state.get("plan") or {}).get("published_plan")
            if not isinstance(plan, dict):
                raise OrchestratorError("ERR_CRITERIA_ADJUDICATION_STALE", "缺少当前发布计划。")
            grant = (state.get("dispatched") or {}).get(entry.get("group_id")) or {}
            binding = grant.get("acceptance_binding") or {}
            if (grant.get("authorization_id") != entry.get("authorization_id")
                    or binding.get("plan_sha256") != plan.get("plan_sha256")
                    or binding.get("acceptance_basis_sha256")
                    != (plan.get("acceptance") or {}).get("acceptance_basis_sha256")):
                raise OrchestratorError(
                    "ERR_CRITERIA_ADJUDICATION_STALE", "裁决依据或派单授权与当前计划不一致。")
            if group_id and group_id != entry.get("group_id"):
                raise OrchestratorError(
                    "ERR_CRITERIA_ADJUDICATION_UNAUTHORIZED", "裁决未绑定受影响任务组。")
            if authorization_id and authorization_id != grant.get("authorization_id"):
                raise OrchestratorError(
                    "ERR_CRITERIA_ADJUDICATION_UNAUTHORIZED", "裁决未绑定当前组授权。")
            request = entry.get("request") if isinstance(entry.get("request"), dict) else {}
            task_id = str(request.get("task_id") or "")
            task = session.tasks.get(task_id)
            if task is None:
                raise OrchestratorError("ERR_CRITERIA_ADJUDICATION_STALE", "CCR 指向的任务不存在。")
            if not entry.get("envelope_check"):
                from se_contracts.acceptance_contract import check_envelope, validate_change_request

                item = validate_change_request(request, plan, task_id)
                entry["envelope_check"] = check_envelope(plan, request, item, task.kind.value)
            at = _eng().utc_now_iso()
            adjudication = {
                "actor": actor, "signature": signature, "decision": decision,
                "reason": reason, "request_sha256": request_sha256,
                "expected_plan_sha256": expected_plan_sha256 or plan.get("plan_sha256"),
                "expected_acceptance_basis_sha256": expected_acceptance_basis_sha256
                    or (plan.get("acceptance") or {}).get("acceptance_basis_sha256"),
                "approval_mode": approval_mode, "auto_approver": auto_approver,
            }
            _item, record = _eng().normalize_human_adjudication(
                plan, request, adjudication, task.kind.value, task_id=task_id,
                group_id=entry["group_id"], at=at, approval_mode=approval_mode,
                auto_approver=auto_approver)
            if record["decision"] == "REJECT":
                decision_record = {
                    "request_id": request_id, "group_id": entry["group_id"],
                    "authorization_id": entry["authorization_id"],
                    "request_sha256": entry["request_sha256"],
                    "actor": record["actor"], "signature": record["signature"],
                    "reason": record["reason"], "decided_at": at,
                    "adjudication": deepcopy(record),
                    "approval_mode": "human_adjudication",
                }
                entry.update(status="REJECTED", adjudication=record,
                             decision=decision_record)
                state.setdefault("criteria_change_adjudications", {})[request_id] = deepcopy(record)
                self._save_e1_e8_state(project_id, state)
                self.store.save_session(session)
                self._send_execution_control(
                    project_id, session.spec_version, action="REJECT_CRITERIA_CHANGE",
                    decided_by=record["actor"], reason=record["reason"],
                    attachment={"criteria_change_decision": decision_record})
                self._emit(session, "CRITERIA_CHANGE_ADJUDICATED", payload={
                    "request_id": request_id, "decision": "REJECT",
                    "actor": record["actor"], "request_sha256": record["request_sha256"],
                })
                return {"request_id": request_id, "status": "REJECTED",
                        "adjudication": record, "decision": decision_record}
            if record["requires_scenario_refreeze"]:
                decision_record = {
                    "request_id": request_id, "group_id": entry["group_id"],
                    "authorization_id": entry["authorization_id"],
                    "request_sha256": entry["request_sha256"],
                    "actor": record["actor"], "signature": record["signature"],
                    "reason": record["reason"], "decided_at": at,
                    "adjudication": deepcopy(record),
                    "approval_mode": "human_adjudication",
                    "effective_via": "g2_scenario_refreeze",
                }
                entry.update(status="APPROVED_PENDING_SCENARIO_G2",
                             adjudication=record, decision=decision_record,
                             requires_scenario_refreeze=True)
                state.setdefault("criteria_change_adjudications", {})[request_id] = deepcopy(record)
                state.setdefault("pending_scenario_adjudications", {})[request_id] = deepcopy(
                    decision_record)
                self._save_e1_e8_state(project_id, state)
                self.store.save_session(session)
                self._emit(session, "CRITERIA_CHANGE_ADJUDICATED", payload={
                    "request_id": request_id,
                    "decision": "APPROVE_PENDING_SCENARIO_G2",
                    "actor": record["actor"],
                    "request_sha256": record["request_sha256"],
                })
                return {"request_id": request_id,
                        "status": "APPROVED_PENDING_SCENARIO_G2",
                        "adjudication": record, "decision": decision_record}
            advanced = _eng().apply_human_adjudication_plan(
                plan, request, adjudication, task.kind.value, at=at,
                group_id=entry["group_id"], authorization_id=grant["authorization_id"],
                approval_mode=approval_mode, auto_approver=auto_approver)
            change_entry = advanced["acceptance"]["acceptance_basis"][
                "acceptance_contract"]["change_log"][-1]
            state.setdefault("acceptance_plan_history", {})[plan["plan_sha256"]] = plan
            state["plan"].update(published_plan=advanced, revision_seq=advanced["plan_version"])
            self._release_group_budget_reservation(session, state, entry["group_id"])
            grant.update(status="REWORK_REQUESTED", rework_task_ids=[task_id],
                         criteria_change_id=request_id)
            grant.pop("pending_event", None)
            state.setdefault("pending_deliveries", {}).pop(entry["group_id"], None)
            task.state = TaskStatus.FAILED
            out_of_envelope = request.get("change_type") == "RELAX_OUT_OF_ENVELOPE"
            decision_record = {
                "request_id": request_id, "group_id": entry["group_id"],
                "authorization_id": entry["authorization_id"],
                "request_sha256": entry["request_sha256"],
                "actor": record["actor"], "signature": record["signature"],
                "reason": record["reason"], "decided_at": at,
                "adjudication": deepcopy(record),
                "approval_mode": "human_adjudication",
                "out_of_envelope_human_approved": out_of_envelope,
                "reauthorization_required": out_of_envelope,
                "old_acceptance_invalidated": out_of_envelope,
            }
            state.setdefault("criteria_change_adjudications", {})[request_id] = deepcopy(record)
            entry.update(
                status="APPROVED", adjudication=record, decision=decision_record,
                approved_by=record["actor"], approval_mode="human_adjudication",
                out_of_envelope_human_approved=out_of_envelope,
                reauthorization_required=out_of_envelope,
                plan_sha256_after=advanced["plan_sha256"],
                acceptance_basis_sha256_after=
                    advanced["acceptance"]["acceptance_basis_sha256"],
                change_log_entry=deepcopy(change_entry))
            if out_of_envelope:
                entry["reauthorization"] = {
                    "required": True, "group_id": entry["group_id"],
                    "plan_sha256_after": advanced["plan_sha256"],
                    "old_acceptance_invalidated": True,
                }
                grant["criteria_reauthorization_required"] = True
            self._save_e1_e8_state(project_id, state)
            self.store.save_session(session)
            self._send_execution_control(
                project_id, session.spec_version, action="APPROVE_CRITERIA_CHANGE",
                decided_by=record["actor"], reason=record["reason"],
                attachment={"criteria_change_decision": decision_record})
            self._emit(session, "CRITERIA_CHANGE_ADJUDICATED", payload={
                "request_id": request_id, "decision": "APPROVE",
                "actor": record["actor"], "request_sha256": record["request_sha256"],
                "plan_sha256": advanced["plan_sha256"],
                "plan_version": advanced["plan_version"],
                "out_of_envelope_human_approved": out_of_envelope,
            })
            return {
                "request_id": request_id, "status": "APPROVED",
                "adjudication": record, "decision": decision_record,
                "plan_sha256": advanced["plan_sha256"],
                "plan_version": advanced["plan_version"],
                "acceptance_basis_sha256":
                    advanced["acceptance"]["acceptance_basis_sha256"],
            }

    def review_criteria_change(
        self, project_id: str, request_id: str, review: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Independent review verdict for a CCR currently marked requires_independent_review."""
        if not isinstance(review, dict):
            raise OrchestratorError("ERR_CRITERIA_REVIEW_INVALID", "复核请求体无效。")
        with self._lock:
            session = self._load_session(project_id)
            bundle = self._get_bundle(session)
            state = self._load_e1_e8_state(session, bundle)
            entry = (state.get("criteria_change_requests") or {}).get(request_id)
            if not isinstance(entry, dict):
                raise OrchestratorError("ERR_CRITERIA_REVIEW_STALE", "找不到此 CCR。")
            if entry.get("status") != "AWAITING_DECISION":
                raise OrchestratorError(
                    "ERR_CRITERIA_REVIEW_STALE", "该 CCR 已有决议，旧裁决不得复用。")
            if entry.get("envelope_check") != "requires_independent_review":
                raise OrchestratorError(
                    "ERR_CRITERIA_REVIEW_OUT_OF_SCOPE",
                    f"该 CCR 不在独立复核范围: {entry.get('envelope_check')}。")
            plan = (state.get("plan") or {}).get("published_plan")
            if not isinstance(plan, dict):
                raise OrchestratorError("ERR_CRITERIA_REVIEW_STALE", "缺少当前发布计划。")
            grant = (state.get("dispatched") or {}).get(entry.get("group_id")) or {}
            binding = grant.get("acceptance_binding") or {}
            if (grant.get("authorization_id") != entry.get("authorization_id")
                    or binding.get("plan_sha256") != plan.get("plan_sha256")
                    or binding.get("acceptance_basis_sha256")
                    != (plan.get("acceptance") or {}).get("acceptance_basis_sha256")):
                raise OrchestratorError(
                    "ERR_CRITERIA_REVIEW_STALE", "复核依据或派单授权与当前计划不一致。")
            request = entry.get("request") if isinstance(entry.get("request"), dict) else {}
            task_id = str(request.get("task_id") or "")
            task = session.tasks.get(task_id)
            if task is None:
                raise OrchestratorError("ERR_CRITERIA_REVIEW_STALE", "CCR 指向的任务不存在。")
            reviewer = review.get("reviewer")
            allowed = self._independent_reviewers_for(project_id)
            reviewer_key = reviewer.strip().lower() if isinstance(reviewer, str) else ""
            if not allowed:
                self._emit(session, "CRITERIA_REVIEW_UNCONFIGURED", payload={
                    "project_id": project_id, "request_id": request_id,
                    "reason": "independent_reviewers_unconfigured",
                    "message": "未配置独立复核主体名单，已禁用独立复核批准。",
                })
                raise OrchestratorError(
                    "ERR_CRITERIA_REVIEW_UNAUTHORIZED",
                    "未配置 independent_reviewers 独立复核名单，已禁用独立复核批准。")
            if reviewer_key not in allowed:
                raise OrchestratorError(
                    "ERR_CRITERIA_REVIEW_UNAUTHORIZED", "复核主体不在独立复核名单。")
            if reviewer_key and any(
                    reviewer_key == str(tid).lower()
                    for tid in (grant.get("task_ids") or [entry.get("request", {}).get("task_id")])):
                raise OrchestratorError(
                    "ERR_CRITERIA_REVIEW_UNAUTHORIZED", "执行组成员不能复核自己的 CCR。")
            at = _eng().utc_now_iso()
            _item, record = _eng().normalize_independent_review(
                plan, request, review, task.kind.value, task_id=task_id,
                group_id=entry["group_id"], at=at)
            if record["decision"] == "REJECT":
                decision = {
                    "request_id": request_id, "group_id": entry["group_id"],
                    "authorization_id": entry["authorization_id"],
                    "request_sha256": entry["request_sha256"],
                    "actor": record["reviewer"], "reason": record["reason"],
                    "decided_at": at, "review": deepcopy(record),
                }
                entry.update(status="REJECTED", review=record, decision=decision)
                state.setdefault("independent_review_decisions", {})[request_id] = deepcopy(record)
                self._save_e1_e8_state(project_id, state)
                self.store.save_session(session)
                self._send_execution_control(
                    project_id, session.spec_version, action="REJECT_CRITERIA_CHANGE",
                    decided_by=record["reviewer"], reason=record["reason"],
                    attachment={"criteria_change_decision": decision})
                self._emit(session, "CRITERIA_CHANGE_REVIEWED", payload={
                    "request_id": request_id, "decision": "REJECT",
                    "reviewer": record["reviewer"],
                    "plan_sha256": plan["plan_sha256"],
                    "acceptance_basis_sha256":
                        plan["acceptance"]["acceptance_basis_sha256"],
                })
                return {"request_id": request_id, "status": "REJECTED", "review": record}
            advanced = _eng().apply_independent_review_plan(
                plan, request, review, task.kind.value, at=at,
                group_id=entry["group_id"], authorization_id=grant["authorization_id"])
            change_entry = advanced["acceptance"]["acceptance_basis"][
                "acceptance_contract"]["change_log"][-1]
            record = change_entry["review"]
            state.setdefault("acceptance_plan_history", {})[plan["plan_sha256"]] = plan
            state["plan"].update(published_plan=advanced, revision_seq=advanced["plan_version"])
            self._release_group_budget_reservation(session, state, entry["group_id"])
            grant.update(status="REWORK_REQUESTED", rework_task_ids=[task_id],
                         criteria_change_id=request_id)
            grant.pop("pending_event", None)
            state.setdefault("pending_deliveries", {}).pop(entry["group_id"], None)
            task.state = TaskStatus.FAILED
            state.setdefault("independent_review_decisions", {})[request_id] = deepcopy(record)
            entry.update(
                status="APPROVED", review=record,
                approved_by=record["reviewer"], approval_mode="independent_review",
                plan_sha256_after=advanced["plan_sha256"],
                acceptance_basis_sha256_after=
                    advanced["acceptance"]["acceptance_basis_sha256"])
            self._save_e1_e8_state(project_id, state)
            self.store.save_session(session)
            self._emit(session, "CRITERIA_CHANGE_REVIEWED", payload={
                "request_id": request_id, "decision": "APPROVE",
                "reviewer": record["reviewer"],
                "plan_sha256": advanced["plan_sha256"],
                "acceptance_basis_sha256":
                    advanced["acceptance"]["acceptance_basis_sha256"],
            })
            return {
                "request_id": request_id, "status": "APPROVED", "review": record,
                "plan_sha256": advanced["plan_sha256"],
                "plan_version": advanced["plan_version"],
                "acceptance_basis_sha256":
                    advanced["acceptance"]["acceptance_basis_sha256"],
            }

    def withdraw_criteria_change(
        self,
        project_id: str,
        request_id: str,
        *,
        actor: str = "",
        signature: str = "",
        reason: str = "",
        expected_plan_sha256: str = "",
        expected_acceptance_basis_sha256: str = "",
        authorization_id: str = "",
        group_id: str = "",
        approval_mode: str = "",
        auto_approver: str = "",
    ) -> Dict[str, Any]:
        """Human-signed versioned withdrawal of a change that has already taken effect."""
        _eng().require_human_signature(
            actor, signature, action="版本化撤回",
            code="ERR_CRITERIA_WITHDRAWAL_SIGNATURE",
            approval_mode=approval_mode, auto_approver=auto_approver)
        if not isinstance(reason, str) or not reason.strip():
            raise OrchestratorError("ERR_CRITERIA_WITHDRAWAL_INVALID", "撤回需要有效理由。")
        with self._lock:
            session = self._load_session(project_id)
            bundle = self._get_bundle(session)
            state = self._load_e1_e8_state(session, bundle)
            entry = (state.get("criteria_change_requests") or {}).get(request_id)
            if not isinstance(entry, dict):
                raise OrchestratorError("ERR_CRITERIA_WITHDRAWAL_STALE", "找不到已批准 CCR。")
            if entry.get("status") == "WITHDRAWN" or entry.get("withdrawal"):
                raise OrchestratorError("ERR_CRITERIA_WITHDRAWAL_STALE", "该变更已经撤回。")
            if entry.get("status") != "APPROVED":
                raise OrchestratorError("ERR_CRITERIA_WITHDRAWAL_STALE", "只有已生效变更可撤回。")
            plan = (state.get("plan") or {}).get("published_plan")
            if not isinstance(plan, dict):
                raise OrchestratorError("ERR_CRITERIA_WITHDRAWAL_INVALID", "缺少当前发布计划。")
            acceptance = plan.get("acceptance") or {}
            if (expected_plan_sha256 != plan.get("plan_sha256")
                    or expected_acceptance_basis_sha256
                    != acceptance.get("acceptance_basis_sha256")):
                raise OrchestratorError(
                    "ERR_CRITERIA_WITHDRAWAL_STALE", "撤回引用了旧计划或旧验收依据。")
            if (entry.get("plan_sha256_after")
                    and entry["plan_sha256_after"] != plan.get("plan_sha256")):
                raise OrchestratorError(
                    "ERR_CRITERIA_WITHDRAWAL_STALE", "目标变更已非当前生效版本，须按当前依据重新裁决。")
            if not group_id or group_id != entry.get("group_id"):
                raise OrchestratorError(
                    "ERR_CRITERIA_WITHDRAWAL_UNAUTHORIZED", "撤回未绑定受影响任务组。")
            grant = (state.get("dispatched") or {}).get(group_id) or {}
            if not authorization_id or authorization_id != grant.get("authorization_id"):
                raise OrchestratorError(
                    "ERR_CRITERIA_WITHDRAWAL_UNAUTHORIZED", "撤回未绑定当前组授权。")
            request = entry.get("request") if isinstance(entry.get("request"), dict) else {}
            task_id = str(request.get("task_id") or "")
            ac_id = str(request.get("ac_id") or "")
            if not task_id or not ac_id:
                raise OrchestratorError("ERR_CRITERIA_WITHDRAWAL_INVALID", "CCR 缺少任务或验收项。")
            withdrawal_id = str(uuid4())
            at = _eng().utc_now_iso()
            advanced = _eng().apply_withdrawal_plan(
                plan, withdrawal_id=withdrawal_id, withdraws_change_id=request_id,
                task_id=task_id, group_id=group_id, ac_id=ac_id,
                authorization_id=authorization_id, at=at, actor=actor,
                signature=signature, reason=reason,
                expected_previous_plan_sha256=plan["plan_sha256"],
                expected_previous_basis_sha256=acceptance["acceptance_basis_sha256"])
            change_entry = advanced["acceptance"]["acceptance_basis"][
                "acceptance_contract"]["change_log"][-1]
            state.setdefault("acceptance_plan_history", {})[plan["plan_sha256"]] = plan
            state["plan"].update(published_plan=advanced, revision_seq=advanced["plan_version"])
            self._release_group_budget_reservation(session, state, group_id)
            grant.update(status="REWORK_REQUESTED", rework_task_ids=[task_id],
                         criteria_change_id=withdrawal_id)
            grant.pop("pending_event", None)
            state.setdefault("pending_deliveries", {}).pop(group_id, None)
            task = session.tasks.get(task_id)
            if task is not None:
                task.state = TaskStatus.FAILED
            withdrawal_record = {
                **change_entry,
                "plan_sha256_after": advanced["plan_sha256"],
                "acceptance_basis_sha256_after":
                    advanced["acceptance"]["acceptance_basis_sha256"],
                "authority": "human_signed",
            }
            entry.update(status="WITHDRAWN", withdrawal=withdrawal_record)
            state.setdefault("criteria_change_withdrawals", {})[withdrawal_id] = withdrawal_record
            self._save_e1_e8_state(project_id, state)
            self.store.save_session(session)
            self._emit(session, "CRITERIA_CHANGE_WITHDRAWN", payload={
                "request_id": request_id, "withdrawal_id": withdrawal_id,
                "actor": change_entry["actor"], "group_id": group_id,
                "authorization_id": authorization_id,
                "plan_sha256": advanced["plan_sha256"],
                "acceptance_basis_sha256":
                    advanced["acceptance"]["acceptance_basis_sha256"],
                "human_signed": True,
            })
            return {
                "request_id": request_id, "status": "WITHDRAWN",
                "withdrawal": withdrawal_record,
                "plan_sha256": advanced["plan_sha256"],
                "plan_version": advanced["plan_version"],
                "acceptance_basis_sha256":
                    advanced["acceptance"]["acceptance_basis_sha256"],
            }

    def reject_criteria_change(self, project_id: str, request_id: str, actor: str, reason: str) -> Dict[str, Any]:
        if not actor or not reason:
            raise OrchestratorError("ERR_SCHEMA_INVALID", "CCR 裁决需要签名和理由。")
        with self._lock:
            session = self._load_session(project_id)
            state = self._load_e1_e8_state(session)
            entry = (state.get("criteria_change_requests") or {}).get(request_id)
            if entry is None:
                raise OrchestratorError("ERR_SCHEMA_INVALID", "找不到此 CCR。")
            prior = entry.get("decision")
            if entry.get("status") == "APPROVED":
                raise OrchestratorError("ERR_EXEC_CONFLICT", "已生效的调标须走版本化撤回。")
            if prior and (prior["actor"], prior["reason"]) != (actor, reason):
                raise OrchestratorError("ERR_EXEC_CONFLICT", "CCR 已有其他决议。")
            decision = prior or {"request_id": request_id, "group_id": entry["group_id"],
                                 "authorization_id": entry["authorization_id"],
                                 "request_sha256": entry["request_sha256"],
                                 "actor": actor, "reason": reason, "decided_at": _eng().utc_now_iso()}
            entry.update(status="REJECTED", decision=decision)
            self._save_e1_e8_state(project_id, state)
            # Retrying the same decision resends the same immutable content.
            self._send_execution_control(
                project_id, session.spec_version, action="REJECT_CRITERIA_CHANGE",
                decided_by=actor, reason=reason, attachment={"criteria_change_decision": decision})
            return entry

    def create_change_request(
        self,
        project_id: str,
        *,
        trigger_source: str = "playtest_feedback",
        impacted_req_ids: Optional[List[str]] = None,
        problem_statement: str = "",
        requested_delta: str = "",
    ):
        with self._lock:
            session = self._load_session(project_id)
            cr = _eng().build_and_export_change_request(
                session,
                self.store,
                trigger_source=trigger_source,
                impacted_req_ids=list(impacted_req_ids or []),
                problem_statement=problem_statement or "变更请求",
                requested_delta=requested_delta or problem_statement or "按反馈微调",
            )
            self.store.save_session(session)
            return cr
