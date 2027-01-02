"""Internal mixin for ``orchestrator.engine``: Rework convergence, E8 package reception, milestone activation, and QA-FINAL mixin."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from se_contracts.hashing import DELIVERY_INDEX_FIELDS
from se_contracts.integration import (
    ERR_INTEGRATION_OWNER_DISABLED,
    INTEGRATION_OWNER_EXECUTION,
    INTEGRATION_OWNER_ORCHESTRATOR,
)
from se_contracts.protocol import IntegrationError
from se_contracts.schemas import (
    ArtifactFile,
    ArtifactManifest,
    DecisionKind,
    Level2Report,
    OrchestratorError,
    ProjectState,
    SessionState,
    TaskStatus,
)

from ._engine_helpers import (
    DEFAULT_REWORK_MAX_ROUNDS,
    DEFAULT_REWORK_NO_PROGRESS_ROUNDS,
    RETRYABLE_E8_FAILURE_CODES,
    REWORK_STOP_NO_PROGRESS,
    REWORK_STOP_ROUNDS_EXHAUSTED,
    REWORK_STOP_TASK_ATTEMPTS,
    _eng,
    _serialized_operation,
)


class _EngineReceptionMixin:
    """Rework convergence, E8 package reception, milestone activation, and QA-FINAL mixin."""

    def _plan_rework_convergence(
        self,
        *,
        session: SessionState,
        rec_entry: Dict[str, Any],
        group_entry: Dict[str, Any],
        evidence: Dict[str, Any],
        artifacts: Optional[Dict[str, Any]],
        failure_code: str,
        failed_task_ids: List[str],
        max_attempts: int,
        cfg: Dict[str, int],
        group_id: str,
        now_iso: str,
    ) -> Dict[str, Any]:
        """记录一轮非基础设施类返工拒绝，判定是否停止（轮次上限 / 无进展 / 单任务穷尽）。"""
        max_rounds = int(cfg.get("max_rounds") or DEFAULT_REWORK_MAX_ROUNDS)
        no_progress_rounds = int(cfg.get("no_progress_rounds") or DEFAULT_REWORK_NO_PROGRESS_ROUNDS)
        conv = rec_entry.get("rework_convergence")
        if not isinstance(conv, dict):
            conv = {"round": 0, "history": [], "stall_streak": 0, "stopped": False, "budget_generation": 1}
            rec_entry["rework_convergence"] = conv
        if not isinstance(conv.get("history"), list):
            conv["history"] = []
        failed_sorted = sorted({str(t) for t in (failed_task_ids or []) if str(t)})
        existing_stop = conv.get("stop") if isinstance(conv.get("stop"), dict) else None
        if existing_stop is None and isinstance(rec_entry.get("rework_stop"), dict):
            existing_stop = rec_entry["rework_stop"]
        if conv.get("stopped") or existing_stop is not None:
            # 已停止后重复收到的旧交付不再计数、不再重复升级。
            stop = dict(existing_stop or {})
            stop.setdefault("stop_code", REWORK_STOP_TASK_ATTEMPTS)
            stop.setdefault("reason", "max_attempts")
            stop["already_stopped"] = True
            round_now = int(conv.get("round") or 0)
            return {
                "round": round_now,
                "summary": {
                    "round": round_now,
                    "max_rounds": max_rounds,
                    "no_progress_rounds": no_progress_rounds,
                    "stall_streak": int(conv.get("stall_streak") or 0),
                    "progress": False,
                    "failure_code": failure_code,
                    "failed_task_ids": failed_sorted,
                    "stopped": True,
                    "stop_code": stop.get("stop_code"),
                    "stop_reason": stop.get("reason"),
                    "detail": stop.get("detail"),
                    "already_stopped": True,
                },
                "stop": stop,
                "already_stopped": True,
            }

        round_no = int(conv.get("round") or 0) + 1
        signature = _eng()._e8_failure_signature(evidence, failed_sorted, failure_code)
        signature_digest = _eng().stable_json_sha256(signature)
        fingerprint = _eng()._e8_delivery_file_fingerprint(artifacts, failed_sorted)
        files = fingerprint["files"]
        files_digest = fingerprint["digest"]
        file_scope = fingerprint["scope"]
        prev = conv.get("previous") if isinstance(conv.get("previous"), dict) else None
        prev_files = conv.get("last_files") if isinstance(conv.get("last_files"), dict) else {}
        changed_files: List[str] = []
        if prev is not None:
            changed_files = [
                key for key in sorted(set(files) | set(prev_files))
                if files.get(key) != prev_files.get(key)
            ]
        same_failure = bool(prev is not None and prev.get("signature_digest") == signature_digest)
        same_files = bool(
            prev is not None
            and prev.get("files_digest") == files_digest
            and prev.get("file_scope") == file_scope
        )
        progress = True if prev is None else not (same_failure and same_files)
        prev_streak = int(conv.get("stall_streak") or 0)
        stall_streak = 0 if progress else prev_streak + 1
        existing_failed = [tid for tid in failed_sorted if tid in session.tasks]
        exhausted = bool(existing_failed) and all(
            (session.tasks[tid].attempts_failed + 1) >= max(1, int(max_attempts))
            for tid in existing_failed
        )

        stop: Optional[Dict[str, Any]] = None
        if round_no >= max_rounds:
            stop = {
                "stop_code": REWORK_STOP_ROUNDS_EXHAUSTED,
                "reason": "max_rounds",
                "block_project": True,
                "detail": (
                    f"执行组 {group_id} 返工已达轮次上限 {round_no}/{max_rounds}"
                    f"（失败码 {failure_code or 'unknown'}），停止自动返工并升级人工裁定。"
                ),
            }
        elif stall_streak >= no_progress_rounds:
            stop = {
                "stop_code": REWORK_STOP_NO_PROGRESS,
                "reason": "no_progress",
                "block_project": True,
                "detail": (
                    f"执行组 {group_id} 连续 {stall_streak} 轮返工无实质进展"
                    f"（失败签名与失败任务文件内容均未变化；第 {round_no} 轮，失败码 {failure_code or 'unknown'}），"
                    "停止自动返工并升级人工裁定。"
                ),
            }
        elif exhausted:
            stop = {
                "stop_code": REWORK_STOP_TASK_ATTEMPTS,
                "reason": "max_attempts",
                "block_project": False,
                "detail": (
                    f"执行组 {group_id} 的失败任务已达单任务尝试上限（max_attempts={max_attempts}，"
                    f"第 {round_no} 轮，失败码 {failure_code or 'unknown'}），停止自动返工，等待人工裁定。"
                ),
            }

        history = list(conv.get("history") or [])
        history.append(
            {
                "round": round_no,
                "failure_code": failure_code,
                "failed_task_ids": failed_sorted,
                "signature": signature,
                "signature_digest": signature_digest,
                "files_digest": files_digest,
                "file_scope": file_scope,
                "changed_files": changed_files[:50],
                "changed_files_total": len(changed_files),
                "progress": progress,
                "stall_streak": stall_streak,
                "at": now_iso,
                "stopped": stop is not None,
                "stop_code": (stop or {}).get("stop_code"),
                "stop_reason": (stop or {}).get("reason"),
            }
        )
        conv["history"] = history[-20:]
        conv["round"] = round_no
        conv["stall_streak"] = stall_streak
        conv["max_rounds"] = max_rounds
        conv["no_progress_rounds"] = no_progress_rounds
        conv["previous"] = {
            "signature_digest": signature_digest,
            "files_digest": files_digest,
            "file_scope": file_scope,
        }
        conv["last_files"] = files
        conv["updated_at"] = now_iso

        if stop is not None:
            will_block = bool(stop.get("block_project")) and session.project_state in (
                ProjectState.RUNNING,
                ProjectState.PAUSED,
            )
            stop.update(
                {
                    "block_project": will_block,
                    "project_state": ProjectState.BLOCKED.value if will_block else session.project_state.value,
                    "group_id": group_id,
                    "round": round_no,
                    "max_rounds": max_rounds,
                    "no_progress_rounds": no_progress_rounds,
                    "stall_streak": stall_streak,
                    "failure_code": failure_code,
                    "failed_task_ids": failed_sorted,
                    "task_ids": list(rec_entry.get("task_ids") or group_entry.get("task_ids") or []),
                    "signature_digest": signature_digest,
                    "files_digest": files_digest,
                    "changed_files": changed_files[:50],
                    "changed_files_total": len(changed_files),
                    "at": now_iso,
                    "already_stopped": False,
                }
            )
            conv["stopped"] = True
            conv["stop"] = stop
            rec_entry["rework_stop"] = stop
        else:
            conv["stopped"] = False
            conv.pop("stop", None)
            rec_entry.pop("rework_stop", None)

        return {
            "round": round_no,
            "summary": {
                "round": round_no,
                "max_rounds": max_rounds,
                "no_progress_rounds": no_progress_rounds,
                "stall_streak": stall_streak,
                "progress": progress,
                "failure_code": failure_code,
                "failed_task_ids": failed_sorted,
                "failure_signature_digest": signature_digest,
                "files_digest": files_digest,
                "file_scope": file_scope,
                "changed_files": changed_files[:50],
                "changed_files_total": len(changed_files),
                "stopped": stop is not None,
                "stop_code": (stop or {}).get("stop_code"),
                "stop_reason": (stop or {}).get("reason"),
                "detail": (stop or {}).get("detail") or "",
            },
            "stop": stop,
            "already_stopped": False,
        }

    def _finalize_rework_convergence_stop(
        self,
        project_id: str,
        session: SessionState,
        state: Dict[str, Any],
        group_id: str,
        stop: Dict[str, Any],
        evidence_rel: Optional[str],
    ) -> None:
        """落地停止：BLOCKED 终态（组级停止）、持久升级记录、向 L3 发 PAUSE 意图。"""
        rec = state["dispatched"].get(group_id)
        conv: Any = None
        if isinstance(rec, dict):
            rec.pop("rework_task_ids", None)
            rec.pop("rework_feedback", None)
            conv = rec.get("rework_convergence")
            if isinstance(conv, dict):
                conv["stop"] = stop
                if stop.get("block_project"):
                    conv["project_state"] = ProjectState.BLOCKED.value
            rec["rework_stop"] = stop
        conv_store = state.get("rework_convergence")
        if not isinstance(conv_store, dict):
            conv_store = {}
            state["rework_convergence"] = conv_store
        if isinstance(conv, dict):
            conv_store[group_id] = conv
        elif isinstance(conv_store.get(group_id), dict):
            conv_store[group_id]["stop"] = stop
            if stop.get("block_project"):
                conv_store[group_id]["project_state"] = ProjectState.BLOCKED.value
        if stop.get("block_project") and session.project_state in (ProjectState.RUNNING, ProjectState.PAUSED):
            session.project_state = _eng().transition_project_state(session.project_state, ProjectState.BLOCKED)
            stop["project_state"] = session.project_state.value
        escalations = state.get("escalations")
        if not isinstance(escalations, list):
            escalations = []
            state["escalations"] = escalations
        record = {
            "kind": "rework_convergence",
            "group_id": group_id,
            "stop_code": stop.get("stop_code"),
            "reason": stop.get("reason"),
            "detail": stop.get("detail"),
            "round": stop.get("round"),
            "max_rounds": stop.get("max_rounds"),
            "no_progress_rounds": stop.get("no_progress_rounds"),
            "stall_streak": stop.get("stall_streak"),
            "failed_task_ids": list(stop.get("failed_task_ids") or []),
            "project_state": session.project_state.value,
            "evidence_path": evidence_rel,
            "at": stop.get("at") or _eng().utc_now_iso(),
            "requires_human": True,
        }
        escalations.append(record)
        del escalations[:-20]
        state["last_escalation"] = record
        if stop.get("block_project"):
            try:
                self._send_execution_control(
                    project_id,
                    session.spec_version,
                    action="PAUSE",
                    reason=f"返工收敛停止[{stop.get('stop_code')}]: {stop.get('detail')}",
                    decided_by="orchestrator",
                )
            except Exception as exc:  # 控制消息发送失败不能回滚已决定的停止状态
                errors = state.get("control_errors")
                if not isinstance(errors, list):
                    errors = []
                    state["control_errors"] = errors
                errors.append(
                    {
                        "at": _eng().utc_now_iso(),
                        "action": "PAUSE",
                        "reason": "rework_convergence_stop",
                        "error": self.guard.redact_text(str(exc))[:300],
                    }
                )
                del errors[:-20:]

    def _reset_rework_convergence_budget(self, state: Dict[str, Any], *, group_id: Optional[str] = None) -> bool:
        """人工 resume / G2 retry 后重置收敛预算（保留 history 与 escalations 供审计）。"""
        changed = False
        seen: set = set()
        conv_store = state.get("rework_convergence") if isinstance(state.get("rework_convergence"), dict) else {}
        dispatched = state.get("dispatched") if isinstance(state.get("dispatched"), dict) else {}
        if group_id is not None:
            gids = [group_id]
        else:
            gids = sorted(set(dispatched) | set(conv_store), key=str)
        for gid in gids:
            rec = dispatched.get(gid) if isinstance(dispatched.get(gid), dict) else {}
            for conv in (rec.get("rework_convergence"), conv_store.get(gid)):
                if not isinstance(conv, dict) or id(conv) in seen:
                    continue
                seen.add(id(conv))
                conv["round"] = 0
                conv["stall_streak"] = 0
                conv["stopped"] = False
                conv["budget_generation"] = int(conv.get("budget_generation") or 1) + 1
                conv["resumed_at"] = _eng().utc_now_iso()
                for _k in ("stop", "previous", "last_files", "project_state"):
                    conv.pop(_k, None)
                changed = True
            if rec.get("rework_stop") is not None:
                rec.pop("rework_stop", None)
                changed = True
        return changed

    def _emit_rework_convergence_events(
        self, session: SessionState, stop: Dict[str, Any], evidence_rel: Optional[str]
    ) -> None:
        """人工升级事件：返工停止原因、升级请求、BLOCKED 状态迁移（SSE 监听者同样收到）。"""
        payload = {
            "group_id": stop.get("group_id"),
            "stop_code": stop.get("stop_code"),
            "reason": stop.get("reason"),
            "detail": stop.get("detail"),
            "round": stop.get("round"),
            "max_rounds": stop.get("max_rounds"),
            "no_progress_rounds": stop.get("no_progress_rounds"),
            "stall_streak": stop.get("stall_streak"),
            "failure_code": stop.get("failure_code"),
            "failed_task_ids": stop.get("failed_task_ids") or [],
            "signature_digest": stop.get("signature_digest"),
            "files_digest": stop.get("files_digest"),
            "changed_files": stop.get("changed_files") or [],
            "changed_files_total": stop.get("changed_files_total"),
            "project_state": session.project_state.value,
            "requires_human": True,
            "evidence_path": evidence_rel,
        }
        self._emit(session, "REWORK_CONVERGENCE_STOPPED", payload=payload)
        self._emit(
            session,
            "HUMAN_ESCALATION_REQUIRED",
            payload={"kind": "rework_convergence", **payload},
        )
        if stop.get("block_project"):
            self._emit(
                session,
                "PROJECT_STATE_CHANGED",
                payload={
                    "project_state": session.project_state.value,
                    "reason": stop.get("stop_code"),
                    "group_id": stop.get("group_id"),
                    "requires_human": True,
                },
            )

    @_serialized_operation("e8_receive")
    def receive_e8_package(
        self,
        project_id: str,
        group_id: str,
        *,
        delivery_payload: Optional[Dict[str, Any]] = None,
        artifacts: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Run L2 independent E8 technical reception (isolated worktree -> L1 -> build/smoke -> L2 QA).

        When L3 owns the merge, E8 audits the delegated receipt and returns
        a technical rejection for deliveries that lack a valid receipt.
        The orchestrator owner can still run the legacy rebuild and merge.
        """
        with self._lock:
            session = self._load_session(project_id)
            bundle = self._get_bundle(session)
            state = self._load_e1_e8_state(session, bundle)
            group_entry = state["plan"]["groups"].get(group_id)
            if group_entry is None:
                raise OrchestratorError("ERR_EXEC_CONFLICT", f"未知执行组: {group_id}")
            dispatch_rec = state["dispatched"].get(group_id)
            if not dispatch_rec:
                raise OrchestratorError("ERR_EXEC_CONFLICT", f"执行组 {group_id} 尚未派发，不能接收 E8 交付。")
            if dispatch_rec.get("status") == "REWORK_REQUESTED":
                raise OrchestratorError(
                    "ERR_EXEC_CONFLICT",
                    f"执行组 {group_id} 已进入 REWORK_REQUESTED（待重新授权/派发），拒绝接收旧授权交付。",
                )
            if dispatch_rec.get("status") == "MILESTONE_ACTIVE":
                receipt = dispatch_rec.get("receipt")
                if receipt and (delivery_payload is None or (
                        isinstance(delivery_payload, dict)
                        and receipt.get("package_sha256") == delivery_payload.get("package_sha256"))):
                    return receipt
                raise OrchestratorError("ERR_EXEC_CONFLICT", f"执行组 {group_id} 已生效，不能重新接收旧交付。")
            previous_l2_reports = _eng()._l2_reports_from_receipt(dispatch_rec.get("receipt"))
            if not previous_l2_reports:
                previous_l2_reports = dispatch_rec.get("previous_l2_reports")
            if delivery_payload is None or artifacts is None:
                pending = state["pending_deliveries"].get(group_id)
                if not pending:
                    delegation = self._delegation_config()
                    if delegation["mode"] != "delegated":
                        # 旧式 E8 接收才受 integration_owner 门禁；委托模式下
                        # pending 为空只是「回执尚未同步到 L2」（总合流未合流/
                        # 被拒时执行层不发 task_package_delivered），与
                        # l2_keeps_e8_gate 无关（该开关只决定无回执时能否走
                        # L2 旧门兜底，且仅 owner=orchestrator 时成立）。
                        # 此前默认 l2_keeps_e8_gate=True 会在此误报旧路径禁用，
                        # 掩盖总合流拒收的真实原因。
                        self._require_legacy_integration_owner("receive_e8_package", group_id)
                    raise OrchestratorError(
                        "ERR_EXEC_CONFLICT",
                        f"执行组 {group_id} 尚未收到 E8 交付包：pending_deliveries 为空，"
                        "委托回执未同步到 L2（先 sync_execution；若总合流已拒收，"
                        "执行层不会发出 task_package_delivered，需先走返工/裁决）。",
                        {
                            "group_id": group_id,
                            "integration_owner": self.integration_owner,
                            "delegation_mode": delegation["mode"],
                            "l2_keeps_e8_gate": delegation["l2_keeps_e8_gate"],
                            "pending_deliveries": sorted(state["pending_deliveries"].keys()),
                        },
                    )
                delivery_payload = pending["delivery_payload"]
                artifacts = pending["artifacts"]
            if not isinstance(delivery_payload, dict) or not isinstance(artifacts, dict):
                raise OrchestratorError("ERR_SCHEMA_INVALID", "E8 交付负载格式无效。")
            if delivery_payload.get("group_id") != group_id:
                raise OrchestratorError("ERR_EXEC_CONFLICT", "E8 交付 group_id 与接收执行组不匹配。")
            auth_id = str(delivery_payload.get("authorization_id") or "")
            expected_auth = str(dispatch_rec.get("authorization_id") or "")
            if not auth_id or auth_id != expected_auth:
                raise OrchestratorError("ERR_EXEC_CONFLICT", "E8 交付 authorization_id 与派单授权不匹配。")
            binding = dispatch_rec.get("acceptance_binding")
            if binding and (delivery_payload.get("revision_seq") != dispatch_rec["revision_seq"]
                            or any(delivery_payload.get(k) != v for k, v in binding.items())):
                raise OrchestratorError("ERR_EXEC_CONFLICT", "E8 交付验收依据或计划版本与派单不匹配。")
            required_pkg = (*DELIVERY_INDEX_FIELDS, "package_sha256")
            missing_pkg = [k for k in required_pkg if k not in delivery_payload]
            if missing_pkg:
                raise OrchestratorError("ERR_EXEC_CONFLICT", f"E8 交付缺少候选包字段: {missing_pkg}")
            if not _eng().delivery_index_matches(delivery_payload):
                raise OrchestratorError("ERR_EXEC_CONFLICT", "E8 交付 package_sha256 校验失败。")
            spec_version = session.spec_version
            package_sha256 = delivery_payload["package_sha256"]
            current_digest = (dispatch_rec.get("delivery_meta") or {}).get("package_sha256")
            if current_digest and current_digest != package_sha256:
                raise OrchestratorError("ERR_EXEC_CONFLICT", "E8 交付已被新的候选包替换。")
            qa_cfg = self.qa_registry.get_qa_spec()
            is_mock = self.is_mock_mode()
            policy = _eng().resolve_integration_policy(self.config)
            require_real_e8 = bool(policy.get("checks", {}).get("require_real_e8", False))
            enforce_e8_audit = bool(policy.get("checks", {}).get("deliverable_audit_at_e8", False))
            delivery_mode = _eng()._delivery_verification_mode(artifacts)
            # QA 模型配置为 mock 不再连带关闭真实构建/冒烟验收（仅显式测试模式可跳过）。
            # 但若交付物本身明确标记为 MockWorker 产出（MOCK PRODUCED / verification_mode=mock），
            # --mock 调试链路使用 mock 口径接收：回执固定 verification_mode=mock、release_eligible=false，
            # G4 仍拒绝发布；真实模式（非 mock）始终遵循配置，不泄漏该豁免。
            if is_mock and delivery_mode == "mock":
                require_real_e8 = False
            elif is_mock and not self._allow_mock_test_verification():
                require_real_e8 = True

        # v6 delegated delivery: L3 self-verifies + merges + commits and returns merge_audit_receipt.
        # L2 audits the receipt (binding + evidence digest + git ground truth) and skips rebuild/merge.
        delegation_cfg = self._delegation_config()
        delegated_receipt: Optional[Dict[str, Any]] = None
        delegated_error: Optional[str] = None
        delegated_error_code = ""
        if delegation_cfg["mode"] == "delegated":
            raw_receipt = delivery_payload.get("merge_audit_receipt")
            delegation = delivery_payload.get("delegation")
            if (raw_receipt is None and isinstance(delegation, dict)
                    and delegation.get("receipt_status") == "remint_failed"):
                delegated_error = "执行层补发时重铸 merge_audit_receipt 失败"
                delegated_error_code = "DELEGATED_RECEIPT_REMINT_FAILED"
            elif raw_receipt is not None:
                evidence = delivery_payload.get("verification_evidence")
                mock_audit = delivery_mode == "mock" or (
                    isinstance(evidence, dict) and evidence.get("verification_mode") == "mock"
                )
                if mock_audit and not (is_mock and self._allow_mock_test_verification()):
                    delegated_error = "委托回执不能用于 mock 产出交付"
                    delegated_error_code = "DELEGATED_RECEIPT_INVALID"
                else:
                    try:
                        delegated_receipt = self._delegated_receipt_from_delivery(
                            session, group_id, group_entry, dispatch_rec, delivery_payload, artifacts
                        )
                        if mock_audit:
                            delegated_receipt.update(release_eligible=False, self_check_mode="mock")
                    except OrchestratorError as exc:
                        delegated_error = str(getattr(exc, "message", exc))
                        delegated_error_code = "DELEGATED_RECEIPT_INVALID"
            elif self.integration_owner == INTEGRATION_OWNER_EXECUTION or (
                not delegation_cfg["l2_keeps_e8_gate"] and delegation_cfg.get("require_receipt", True)
            ):
                delegated_error = "当前配置要求执行层提供 merge_audit_receipt 与 verification_evidence"
                delegated_error_code = "DELEGATED_RECEIPT_REQUIRED"

        if self.integration_owner == INTEGRATION_OWNER_EXECUTION and delegation_cfg["mode"] != "delegated":
            delegated_error = "当前合流归执行层，旧式 E8 接收需要配置 integration_owner=orchestrator"
            delegated_error_code = ERR_INTEGRATION_OWNER_DISABLED

        # Run isolated worktree verification outside lock
        if delegated_receipt is not None:
            receipt = delegated_receipt
        elif delegated_error is not None:
            receipt = {
                "verdict": "TECH_REJECTED",
                "group_id": group_id,
                "candidate_id": delivery_payload.get("candidate_id"),
                "package_sha256": delivery_payload.get("package_sha256"),
                "failure": {
                    "code": delegated_error_code or "DELEGATED_RECEIPT_INVALID",
                    "detail": delegated_error,
                    "evidence": {"delegation_mode": delegation_cfg["mode"]},
                },
            }
            if delegated_error_code == "DELEGATED_RECEIPT_REMINT_FAILED":
                receipt["failure"]["evidence"]["receipt_errors"] = delegation.get("receipt_errors") or []
            elif delegated_error_code == "DELEGATED_RECEIPT_REQUIRED":
                # 拒收方最清楚缺什么：显式请求 L3 补发同一候选包并
                # 带上 merge_audit_receipt + verification_evidence。
                # L3 收到后清 v6_delivered_emitted_for 标记，reconcile
                # 即补发；L2 侧同时清 delivery_meta（见下方落盘段），
                # 使补发包按新交付刷新 pending，不被同包去重吞掉。
                receipt["retryable"] = True
                receipt["resend_request"] = {
                    "kind": "merge_audit_receipt",
                    "group_id": group_id,
                    "candidate_id": delivery_payload.get("candidate_id"),
                    "package_sha256": delivery_payload.get("package_sha256"),
                    "reason": "DELEGATED_RECEIPT_REQUIRED",
                }
                receipt["failure"]["evidence"]["resend_request"] = receipt["resend_request"]
        else:
            try:
                receipt = _eng().receive_e8_package(
                    self.workspace_mgr,
                    session,
                    bundle,
                    group_entry=group_entry,
                    delivery_payload=delivery_payload,
                    artifacts=artifacts,
                    blob_store=self.channel.blob_store,
                    qa_config=qa_cfg,
                    is_mock_mode=is_mock,
                    require_real_e8=require_real_e8,
                    enforce_deliverable_audit=enforce_e8_audit,
                    previous_l2_reports=previous_l2_reports if isinstance(previous_l2_reports, dict) else None,
                    published_plan=(state.get("plan") or {}).get("published_plan"),
                )
            except IntegrationError as exc:
                receipt = {
                    "verdict": "TECH_REJECTED",
                    "group_id": group_id,
                    "candidate_id": delivery_payload.get("candidate_id"),
                    "package_sha256": delivery_payload.get("package_sha256"),
                    "failure": {"code": exc.code, "detail": str(exc), "evidence": exc.evidence},
                }
            except Exception as exc:
                self._record_runtime_error(project_id, "e8_receive", exc)
                receipt = {
                    "verdict": "TECH_REJECTED",
                    "group_id": group_id,
                    "candidate_id": delivery_payload.get("candidate_id"),
                    "package_sha256": delivery_payload.get("package_sha256"),
                    "failure": {
                        "code": "E8_VERIFY_INTERNAL_ERROR",
                        "detail": self.guard.redact_text(str(exc)),
                        "evidence": {"error_type": type(exc).__name__},
                    },
                    "retryable": True,
                }

        with self._lock:
            session = self._load_session(project_id)
            if session.spec_version != spec_version:
                raise OrchestratorError("ERR_EXEC_CONFLICT", "E8 验收期间需求版本已变化。")
            bundle = self._get_bundle(session)
            state = self._load_e1_e8_state(session, bundle)
            rec_entry = state["dispatched"].get(group_id) or {}
            current_digest = (rec_entry.get("delivery_meta") or {}).get("package_sha256")
            if rec_entry.get("authorization_id") != auth_id or (current_digest and current_digest != package_sha256):
                raise OrchestratorError("ERR_EXEC_CONFLICT", "E8 验收期间派单授权或候选包已变化。")
            existing_receipt = rec_entry.get("receipt") or {}
            if (existing_receipt.get("package_sha256") == package_sha256
                    and existing_receipt.get("verdict") == "TECH_ACCEPTED"
                    and receipt.get("verdict") == "TECH_ACCEPTED"
                    and existing_receipt.get("integration_base") == receipt.get("integration_base")):
                return existing_receipt
            # L2-6: 收敛状态以顶层 state["rework_convergence"][gid] 为权威存档——dispatch 重新派发
            # 会整体替换 state["dispatched"][gid] 记录，计数/停止标记不能只挂在收件记录上。
            conv_store = state.get("rework_convergence")
            if not isinstance(conv_store, dict):
                conv_store = {}
                state["rework_convergence"] = conv_store
            stored_conv = conv_store.get(group_id)
            if isinstance(stored_conv, dict):
                rec_entry["rework_convergence"] = stored_conv
                if isinstance(stored_conv.get("stop"), dict):
                    rec_entry["rework_stop"] = stored_conv["stop"]
            elif isinstance(rec_entry.get("rework_convergence"), dict):
                conv_store[group_id] = rec_entry["rework_convergence"]
            verdict = receipt["verdict"]
            if delivery_mode == "mock" and verdict == "TECH_ACCEPTED" and delegated_receipt is None:
                # Mock 产出必须如实标记为 mock 验收，永远不可发布（G4 将据此拒绝）。
                receipt["verification_mode"] = "mock"
                receipt["release_eligible"] = False
                receipt["verification_notes"] = ["mock_produced_artifacts"]
            now_iso = _eng().utc_now_iso()
            dmeta = rec_entry.get("delivery_meta") or {}
            receipt["status"] = verdict
            receipt.setdefault("authorization_id", rec_entry.get("authorization_id"))
            receipt.setdefault("revision_seq", rec_entry.get("revision_seq", state["plan"]["revision_seq"]))
            # manifest/baseline 以本次实际接收的 delivery_payload 为准，
            # dmeta 兜底：缺回执拒收会清 delivery_meta，二次拒收回执
            # 若丢这两字段，L3 绑定校验直接拒收补发请求（波62 实证）。
            for _k in ("manifest_sha256", "baseline"):
                if delivery_payload.get(_k) is not None:
                    receipt.setdefault(_k, delivery_payload[_k])
                elif dmeta.get(_k) is not None:
                    receipt.setdefault(_k, dmeta[_k])
            receipt.setdefault("managed_outputs", {})
            if verdict == "TECH_ACCEPTED":
                receipt.setdefault("accepted_at", now_iso)
            else:
                receipt.setdefault("rejected_at", now_iso)
            # L2-6: 先计入本轮返工并判定收敛（轮次上限 / 无进展 / 单任务穷尽），
            # 结果写入 receipt 后再落 E8_RECEIPT 证据，保证证据与回执一致。
            conv_plan: Optional[Dict[str, Any]] = None
            conv_stop: Optional[Dict[str, Any]] = None
            conv_already_stopped = False
            failure: Dict[str, Any] = {}
            failure_code = ""
            retryable_infra = False
            if verdict == "TECH_REJECTED":
                failure = receipt.get("failure") if isinstance(receipt.get("failure"), dict) else {}
                failure_code = str(failure.get("code") or "")
                retryable_infra = bool(receipt.get("retryable")) or failure_code in RETRYABLE_E8_FAILURE_CODES
                if not retryable_infra:
                    evidence_obj = failure.get("evidence") if isinstance(failure.get("evidence"), dict) else {}
                    conv_plan = self._plan_rework_convergence(
                        session=session,
                        rec_entry=rec_entry,
                        group_entry=group_entry,
                        evidence=evidence_obj,
                        artifacts=artifacts,
                        failure_code=failure_code,
                        failed_task_ids=_eng()._failure_rework_task_ids(evidence_obj, group_entry["task_ids"]),
                        max_attempts=self._max_attempts(),
                        cfg=_eng()._rework_convergence_config(self.config),
                        group_id=group_id,
                        now_iso=now_iso,
                    )
                    conv_stop = conv_plan.get("stop") if isinstance(conv_plan, dict) else None
                    conv_already_stopped = bool(conv_plan.get("already_stopped")) if isinstance(conv_plan, dict) else False
                    receipt["rework_convergence"] = conv_plan["summary"]
                    if isinstance(rec_entry.get("rework_convergence"), dict):
                        state.setdefault("rework_convergence", {})[group_id] = rec_entry["rework_convergence"]
                    if conv_stop is not None:
                        receipt["rework_stop"] = conv_stop
                        if conv_stop.get("block_project"):
                            receipt["project_state"] = ProjectState.BLOCKED.value
            evidence_rel = self.store.write_evidence_json(
                project_id, "E8_RECEIPT", f"e8_{group_id}_{package_sha256[:12]}_{verdict.lower()}.json", receipt
            )
            receipt["evidence_path"] = evidence_rel
            rec_entry["status"] = verdict
            rec_entry["receipt"] = receipt
            rec_entry["candidate_commit"] = receipt.get("candidate_commit")
            rec_entry["integration_base"] = receipt.get("integration_base")
            if (receipt.get("failure") or {}).get("code") == "DELEGATED_RECEIPT_REQUIRED":
                # 清 delivery_meta 并留补发请求记录：L3 补发的同包
                # （带回执）到达时 sync 按新交付刷新 pending，而非被
                # package_sha256 去重吞掉（波55-60 补发链断点）。
                rec_entry.pop("delivery_meta", None)
                rec_entry["receipt_resend_requested"] = {
                    **(receipt.get("resend_request") or {}),
                    "requested_at": now_iso,
                }
            elif (receipt.get("failure") or {}).get("code") == "DELEGATED_RECEIPT_REMINT_FAILED":
                rec_entry.pop("receipt_resend_requested", None)
            # Keep pending_deliveries until MILESTONE_ACTIVE so operator can re-run receive after dirty/base drift!

            if verdict == "TECH_REJECTED":
                failure = receipt.get("failure") if isinstance(receipt.get("failure"), dict) else {}
                failure_code = str(failure.get("code") or "")
                retryable_infra = bool(receipt.get("retryable")) or failure_code in RETRYABLE_E8_FAILURE_CODES
                if retryable_infra:
                    receipt["retryable"] = True
                    for tid in group_entry["task_ids"]:
                        task = session.tasks.get(tid)
                        if task is not None and task.state in (TaskStatus.WAITING_VERIFY, TaskStatus.RUNNING):
                            task.state = TaskStatus.WAITING_VERIFY
                    rec_entry["retryable_failure"] = {"code": failure_code, "at": now_iso}
                    event_type = "E8_L2_QA_MODEL_FAILED" if failure_code == "E8_L2_QA_MODEL_FAILED" else "E8_TECH_RETRYABLE_ERROR"
                    evidence = failure.get("evidence") if isinstance(failure.get("evidence"), dict) else {}
                    self._emit(
                        session,
                        event_type,
                        payload={
                            "group_id": group_id,
                            "error_code": failure_code,
                            "detail": str(failure.get("detail") or "")[:1000],
                            "l2_errors": evidence.get("l2_errors") or {},
                            "retryable": True,
                        },
                    )
                else:
                    max_attempts = self._max_attempts()
                    evidence = failure.get("evidence") if isinstance(failure.get("evidence"), dict) else {}
                    failed_ids = set(_eng()._failure_rework_task_ids(evidence, group_entry["task_ids"]))
                    rec_entry["rework_task_ids"] = [tid for tid in group_entry["task_ids"] if tid in failed_ids]
                    rec_entry["rework_feedback"] = (
                        evidence.get("l2_feedback") if isinstance(evidence.get("l2_feedback"), dict) else {}
                    )
                    for tid in group_entry["task_ids"]:
                        if tid in session.tasks:
                            task = session.tasks[tid]
                            if tid in failed_ids:
                                task.attempts_failed += 1
                                if conv_stop is not None or task.attempts_failed >= max_attempts:
                                    task.state = TaskStatus.WAITING_DECISION
                                    task.decision_kind = DecisionKind.RETRY_EXHAUSTED
                                else:
                                    task.state = TaskStatus.FAILED
                                    _eng().add_rework_delay(task, self.config)
                            else:
                                # v6.3: preserve approved siblings inside this authorization;
                                # L3 keeps their artifacts and only re-produces failed_ids.
                                task.state = TaskStatus.WAITING_VERIFY
                    if conv_stop is not None:
                        # 收敛停止：不再下发可自动重试的失败任务范围，失败任务挂起等人工裁定。
                        rec_entry.pop("rework_task_ids", None)
                        rec_entry.pop("rework_feedback", None)
            elif verdict == "SUSPENDED_REQ_DEFECT":
                for item in receipt.get("requirement_defects") or []:
                    tid = item["task_id"]
                    if tid in session.tasks:
                        session.tasks[tid].state = TaskStatus.WAITING_DECISION
                        session.tasks[tid].decision_kind = DecisionKind.REQUIREMENT_DEFECT
            else:
                # A new accepted receipt supersedes any previous partial-rework scope.
                rec_entry.pop("receipt_resend_requested", None)
                rec_entry.pop("rework_task_ids", None)
                rec_entry.pop("rework_feedback", None)
                # 已验收的组结束本轮返工收敛周期（后续 delta 重新计预算）。
                rec_entry.pop("rework_stop", None)
                rec_entry.pop("rework_convergence", None)
                if isinstance(state.get("rework_convergence"), dict):
                    state["rework_convergence"].pop(group_id, None)
                # Check if any task in this group requires human SPOT_CHECK
                for tid in group_entry["task_ids"]:
                    t = session.tasks.get(tid)
                    if t and _eng().should_require_spot_check(t.kind, self.config):
                        t.state = TaskStatus.WAITING_DECISION
                        t.decision_kind = DecisionKind.SPOT_CHECK
                    elif t:
                        t.state = TaskStatus.WAITING_VERIFY

            self._release_group_budget_reservation(session, state, group_id)
            if conv_stop is not None and not conv_already_stopped:
                self._finalize_rework_convergence_stop(
                    project_id, session, state, group_id, conv_stop, evidence_rel
                )
            self.channel.send_event(project_id, session.spec_version, "task_package_tech_result", receipt, actor="orchestrator")
            self._save_e1_e8_state(project_id, state)
            self._refresh_cpm_locked(session)
            self.store.save_session(session)
            if conv_stop is not None and not conv_already_stopped:
                self._emit_rework_convergence_events(session, conv_stop, evidence_rel)
            self._emit(session, f"E8_{verdict}", payload={"group_id": group_id, "evidence_path": evidence_rel})
            return receipt

    def activate_milestone(
        self,
        project_id: str,
        group_id: str,
        *,
        integration_commit: Optional[str] = None,
        integration_base: Optional[str] = None,
        actor: str = "human_director",
    ) -> Dict[str, Any]:
        """Human milestone approval: fast-forward main, mark tasks SUCCEEDED, unlock downstream & INTEG.

        Legacy publish/merge activation only runs when
        integration_owner=orchestrator; under owner=execution a
        delegated_receipt milestone may still activate (git ground-truth
        re-audit only, no publish/merge), anything else raises
        ERR_INTEGRATION_OWNER_DISABLED.
        """
        with self._lock:
            session = self._load_session(project_id)
            bundle = self._get_bundle(session)
            state = self._load_e1_e8_state(session, bundle)
            rec_entry = state["dispatched"].get(group_id)
            if self.integration_owner != INTEGRATION_OWNER_ORCHESTRATOR and not (
                rec_entry
                and rec_entry.get("status") == "TECH_ACCEPTED"
                and str((rec_entry.get("receipt") or {}).get("verification_mode") or "")
                == "delegated_receipt"
            ):
                self._require_legacy_integration_owner(
                    "activate_milestone", group_id
                )
            if not rec_entry or rec_entry.get("status") != "TECH_ACCEPTED":
                raise OrchestratorError("ERR_EXEC_CONFLICT", f"执行组 {group_id} 尚未通过 E8 技术接收，无法生效。")
            group_entry = state["plan"]["groups"].get(group_id) or {}
            receipt = rec_entry["receipt"]
            if str(receipt.get("verification_mode") or "") != "delegated_receipt":
                self._require_legacy_integration_owner("activate_milestone", group_id)
            if (
                receipt.get("verification_mode") == "mock" or receipt.get("self_check_mode") == "mock"
            ) and not (self._allow_mock_test_verification() or self.is_mock_mode()):
                raise OrchestratorError(
                    "ERR_EXEC_CONFLICT",
                    "当前非显式测试模式，Mock 模式的 E8 回执不可生效，请以真实验收重新接收。",
                )
            # 人工抽检门禁：组内存在待抽检任务时禁止直接生效，必须先经 G2 显式放行。
            pending_spot = [
                tid
                for tid in group_entry.get("task_ids", [])
                if tid in session.tasks
                and session.tasks[tid].state == TaskStatus.WAITING_DECISION
                and session.tasks[tid].decision_kind == DecisionKind.SPOT_CHECK
            ]
            if pending_spot:
                raise OrchestratorError(
                    "ERR_GATE_NOT_READY",
                    f"执行组 {group_id} 有待人工抽检任务 {pending_spot}，需先经 G2 approve_spot_check 放行后才能生效。",
                    {"group_id": group_id, "pending_spot_check": pending_spot},
                )
            if integration_commit and receipt.get("candidate_commit") != integration_commit:
                raise OrchestratorError("ERR_EXEC_CONFLICT", "候选提交哈希与技术回执不符。")
            if integration_base and receipt.get("integration_base") != integration_base:
                raise OrchestratorError("ERR_EXEC_CONFLICT", "集成基线与技术回执不符。")

            if str(receipt.get("verification_mode") or "") == "delegated_receipt":
                # v6: execution layer already merged & committed; L2 only re-audits git ground truth
                # and never re-runs publish/merge for delegated deliveries.
                git_ok, git_err = self._verify_delegated_git_ground_truth(project_id, receipt, spec_version=session.spec_version)
                if not git_ok:
                    raise OrchestratorError("ERR_EXEC_CONFLICT", f"委托交付 Git 复核失败: {git_err}", {"git_error": git_err})
                merged_commit = str(receipt.get("git_commit_sha") or receipt.get("candidate_commit") or "")
            else:
                try:
                    merged_commit = _eng().publish_e8_package(self.workspace_mgr, session, receipt)
                except IntegrationError as exc:
                    raise OrchestratorError("ERR_EXEC_CONFLICT", str(exc), exc.evidence) from exc

            self._release_group_budget_reservation(session, state, group_id)
            rec_entry["status"] = "MILESTONE_ACTIVE"
            rec_entry["activated_at"] = _eng().utc_now_iso()
            rec_entry["approved_by"] = actor
            state["pending_deliveries"].pop(group_id, None)

            group_entry = state["plan"]["groups"][group_id]
            tree_files = receipt.get("tree_files") or {}
            for tid in group_entry["task_ids"]:
                t = session.tasks.get(tid)
                if t is not None:
                    t.state = TaskStatus.SUCCEEDED
                    t.decision_kind = None
                    t.last_commit = merged_commit
                    t.artifacts = [
                        ArtifactFile(path=p, sha256=sha)
                        for p, sha in sorted(tree_files.items())
                        if any(p.startswith(w.rstrip("/") + "/") or p == w.rstrip("/") for w in t.writable_paths)
                    ]

            # Option 2B: when ALL groups for a GDD module are MILESTONE_ACTIVE, mark INTEG-<gdd_ref> SUCCEEDED!
            gdd_ref = group_entry.get("gdd_ref")
            if group_entry.get("group_kind") != "bootstrap" and gdd_ref:
                mod_groups = [
                    gid
                    for gid, g in state["plan"]["groups"].items()
                    if g.get("group_kind") != "bootstrap" and g.get("gdd_ref") == gdd_ref
                ]
                if mod_groups and all((state["dispatched"].get(mg) or {}).get("status") == "MILESTONE_ACTIVE" for mg in mod_groups):
                    integ_task = session.tasks.get(f"INTEG-{gdd_ref}")
                    if integ_task is not None:
                        integ_task.state = TaskStatus.SUCCEEDED
                        integ_task.last_commit = merged_commit
                        binding_rel = f"game/src/modules/{gdd_ref.lower()}/module_binding.json"
                        if binding_rel in tree_files:
                            integ_task.artifacts = [ArtifactFile(path=binding_rel, sha256=tree_files[binding_rel])]

            self._refresh_dependencies_locked(session)
            xintegr_activated = self._activate_xintegr_locked(session, merged_commit, e1_state=state)
            if xintegr_activated:
                self._refresh_dependencies_locked(session)
            self._refresh_cpm_locked(session)
            milestone_payload = {
                "group_id": group_id,
                "authorization_id": rec_entry.get("authorization_id"),
                "revision_seq": rec_entry.get("revision_seq", state["plan"]["revision_seq"]),
                "status": "MILESTONE_ACTIVE",
                "milestone_id": group_entry["checkpoint"],
                "candidate_id": receipt.get("candidate_id"),
                "package_sha256": receipt.get("package_sha256"),
                "manifest_sha256": receipt.get("manifest_sha256"),
                "baseline": receipt.get("baseline"),
                "candidate_commit": merged_commit,
                "candidate_tree": receipt.get("candidate_tree"),
                "integration_base": receipt["integration_base"],
                "verification": receipt.get("verification", []),
                "accepted_at": receipt.get("accepted_at"),
                "tree_files": receipt.get("tree_files", {}),
                "managed_outputs": receipt.get("managed_outputs", {}),
                "check_version": receipt.get("check_version"),
                "activated_at": rec_entry["activated_at"],
                "approved_by": actor,
                "audit_id": f"milestone-{group_id}-{rec_entry['activated_at']}",
                "xintegr_activated": xintegr_activated,
            }
            self.channel.send_event(project_id, session.spec_version, "project_review_result", milestone_payload, actor=actor)
            self._save_e1_e8_state(project_id, state)
            self.store.save_session(session)
            self._emit(session, "E8_MILESTONE_ACTIVE", payload=milestone_payload)
            return milestone_payload

    @_serialized_operation("qa_final")
    def run_qa_final(self, project_id: str) -> Dict[str, Any]:
        """Independent L2 QA-FINAL verifier (zero Worker!): full-project L1 + build/smoke + L2 QA -> AWAITING_RELEASE.

        Legacy path: only runs when integration_owner=orchestrator (see
        receive_e8_package); otherwise raises ERR_INTEGRATION_OWNER_DISABLED.
        """
        self._require_legacy_integration_owner("run_qa_final")
        with self._lock:
            session = self._load_session(project_id)
            if session.project_state not in (ProjectState.RUNNING, ProjectState.QA_FAILED):
                raise OrchestratorError("ERR_PROJECT_NOT_RUNNING", f"项目状态为 {session.project_state.value}，无法执行 QA-FINAL。")
            qa_task = session.tasks.get("QA-FINAL")
            if qa_task is None:
                raise OrchestratorError("ERR_TASK_NOT_FOUND", "项目缺少 QA-FINAL 节点。")
            unmet = [
                dep for dep in qa_task.depends_on if not self._task_satisfied(session.tasks.get(dep))
            ]
            if unmet:
                raise OrchestratorError("ERR_QA_FINAL_NOT_READY", f"前置模块联调尚未全部完成: {unmet}")
            bundle = self._get_bundle(session)
            _, head_commit, head_tree, _ = self._git_head_and_tree(project_id)
            qa_cfg = self.qa_registry.get_qa_spec()
            is_mock = self.is_mock_mode()
            # 上游执行组若是以 mock 回执接收/生效的，整条交付链就是 mock 产物：
            # 即使此刻 L2 QA 已切到 live，QA-FINAL 也必须如实标记为 mock 且不可发布。
            e1e8_state = self._load_e1_e8_state(session, bundle)
            mock_groups = _eng()._mock_verified_groups(e1e8_state)
            qa_published_plan = (e1e8_state.get("plan") or {}).get("published_plan")
            qa_task.state = TaskStatus.WAITING_VERIFY
            self.store.save_session(session)

        # Execute full-project verification on a clean read-only checkout of main
        l2_error: Optional[Dict[str, Any]] = None
        deliverable_audit: Dict[str, Any] = {}
        reviewed_files: List[str] = []
        with self.workspace_mgr.isolated_checkout(project_id, head_commit or "HEAD", prefix="qafinal-") as checkout_dir:
            manifest = ArtifactManifest(task_id="QA-FINAL", attempt=1, files=[])
            from se_contracts.acceptance_contract import frozen_numeric_grounding_mode

            l1_rep = _eng().run_level1_checks(
                session,
                bundle,
                qa_task,
                manifest,
                checkout_dir,
                [],
                is_mock_mode=is_mock,
                numeric_grounding_mode=frozen_numeric_grounding_mode(qa_published_plan),
            )
            bs_ok, bs_rec, bs_log = self.workspace_mgr.run_build_and_smoke(
                session,
                target_dir=checkout_dir,
                stage="QA_FINAL_REPORT",
                target_id="QA-FINAL",
                attempt=1,
                is_mock_mode=is_mock,
                candidate_commit=head_commit,
                candidate_tree=head_tree,
                integration_base=head_commit,
                # QA-FINAL 全量验证恒传 None（不套用单组 SE_SMOKE_REQ_IDS 作用域）。
                smoke_req_ids=None,
            )
            reviewed_files = sorted(
                p.relative_to(checkout_dir).as_posix()
                for p in checkout_dir.rglob("*")
                if p.is_file()
                and p.parts
                and p.relative_to(checkout_dir).parts[0] in ("game", "contracts")
                and ".git" not in p.parts
            )
            deliverable_audit = _eng().audit_deliverable(session, checkout_dir)
            qa_ctx = _eng().pack_task_context(session, bundle, qa_task, published_plan=qa_published_plan)
            try:
                l2_rep = _eng().run_level2_qa(
                    qa_task,
                    qa_ctx,
                    l1_rep,
                    bundle,
                    checkout_dir,
                    changed_files=reviewed_files,
                    is_mock_mode=is_mock,
                    qa_config=qa_cfg,
                )
            except Exception as exc:
                l2_error = {
                    "error_code": getattr(exc, "code", type(exc).__name__),
                    "message": self.guard.redact_text(getattr(exc, "message", str(exc))),
                    "details": self.guard.redact_obj(getattr(exc, "details", {}) or {}),
                }
                _eng().logger.warning("QA-FINAL L2 model call failed [project=%s]: %s", project_id, l2_error["message"])
                l2_rep = Level2Report(
                    decision="FAIL",
                    reviewer_model=str(qa_cfg.get("model") or "l2-qa"),
                    findings=[],
                    notes=f"L2 QA 模型调用失败：{l2_error['message']}",
                )

        verification_mode = "mock" if (is_mock or mock_groups) else "real"
        blocking_reasons: List[str] = []
        release_blockers: List[str] = []
        verification_notes: List[str] = []

        def _mark_mock_only(reason: str) -> None:
            # Mock/非真实证据：在 --mock 调试模式下只影响 release_eligible，不阻断调试用 passed；
            # 真实模式（或 live 编排混入 mock 上游）仍作为 passed 阻断项，避免假绿。
            if is_mock:
                release_blockers.append(reason)
            else:
                blocking_reasons.append(reason)

        if not l1_rep.passed:
            blocking_reasons.append("l1_checks_failed")
        if not bs_ok:
            blocking_reasons.append("build_smoke_failed")
        if l2_rep.decision != "PASS":
            blocking_reasons.append("l2_qa_not_passed")
        if is_mock:
            release_blockers.append("mock_mode_not_release_eligible")
            verification_notes.append("mock_mode_debug_verification: passed 仅用于设计者调试，不可发布")
        if mock_groups:
            _mark_mock_only(
                "upstream_mock_verification:" + ",".join(sorted(mock_groups)[:4])
            )
        if any(rec.result == "NOT_RUN" for rec in l1_rep.check_records):
            blocking_reasons.append("l1_check_not_run")
        if l1_rep.manual_required:
            blocking_reasons.append(
                "l1_manual_required:" + ",".join(str(x) for x in l1_rep.manual_required[:3])
            )
        scenario_records = [
            rec for rec in l1_rep.check_records if str(rec.check_id).endswith("SCENARIO.REPLAY")
        ]
        for rec in scenario_records:
            if rec.result == "NOT_APPLICABLE":
                verification_notes.append(f"scenario_replay_not_applicable:{rec.check_id}")
                continue
            if rec.run_mode != "REAL" or rec.result != "PASS":
                _mark_mock_only(
                    f"scenario_replay_not_real:{rec.check_id}:{rec.result}/{rec.run_mode}"
                )
        if bs_rec.result != "PASS" or bs_rec.run_mode != "REAL":
            _mark_mock_only(f"build_smoke_not_real:{bs_rec.result}/{bs_rec.run_mode}")
        if str(l2_rep.reviewer_model or "").lower().startswith("mock"):
            _mark_mock_only("l2_qa_mock_reviewer")
        if not reviewed_files or len(reviewed_files) == 0:
            blocking_reasons.append("l2_qa_reviewed_zero_files")
        for err in deliverable_audit.get("errors") or []:
            blocking_reasons.append(f"deliverable:{err}")
        profile = session.tech_profile
        engine_selection = {
            "engine_plugin_id": getattr(profile, "engine_plugin_id", None),
            "source": getattr(profile, "engine_selection_source", None),
            "reason": getattr(profile, "engine_selection_reason", None),
            "valid": bool(
                profile is not None
                and getattr(profile, "engine_plugin_id", None)
                and getattr(profile, "engine_selection_source", None)
                not in (None, "", "auto_builtin_fallback", "legacy_default")
                and deliverable_audit.get("checks", {}).get("engine_plugin_registered") is True
            ),
        }
        if not engine_selection["valid"]:
            blocking_reasons.append("engine_selection_not_traceable")
        passed = bool(
            l1_rep.passed
            and bs_ok
            and l2_rep.decision == "PASS"
            and not blocking_reasons
        )
        release_eligible = bool(
            passed and verification_mode == "real" and not release_blockers
        )
        report_payload = {
            "schema_version": "qa_final_report/v2",
            "project_id": project_id,
            "spec_version": session.spec_version,
            "head_commit": head_commit,
            "head_tree": head_tree,
            "passed": passed,
            "release_eligible": release_eligible,
            "blocking_reasons": blocking_reasons,
            "release_blockers": release_blockers,
            "verification_notes": verification_notes,
            "verification_mode": verification_mode,
            "upstream_mock_groups": sorted(mock_groups),
            "e7_e8_cannot_replace_qa_final_or_g4": True,
            "l1_report": l1_rep.model_dump(mode="json"),
            "build_smoke": bs_rec.model_dump(mode="json"),
            "build_smoke_log_path": bs_log,
            "l2_report": l2_rep.model_dump(mode="json"),
            "l2_reviewed_files_count": len(reviewed_files),
            "deliverable_audit": deliverable_audit,
            "engine_selection": engine_selection,
            "verified_at": _eng().utc_now_iso(),
        }
        if l2_error is not None:
            report_payload["l2_error"] = l2_error

        with self._lock:
            session = self._load_session(project_id)
            qa_task = session.tasks["QA-FINAL"]
            _, current_head, current_tree, clean = self._git_head_and_tree(project_id)
            if passed and (
                not clean
                or current_head != head_commit
                or current_tree != head_tree
            ):
                passed = False
                report_payload["passed"] = False
                report_payload["release_eligible"] = False
                report_payload["blocking_reasons"] = [*blocking_reasons, "main_changed_or_dirty_during_qa_final"]
                report_payload["stale_reason"] = "main_changed_or_dirty_during_qa_final"
            report_ref = self.store.write_evidence_json(
                project_id, "QA_FINAL_REPORT", f"qa_final_{session.spec_version}.json", report_payload
            )
            session.qa_final_report_ref = report_ref
            state = self._load_e1_e8_state(session, bundle)
            qa_state = state.get("qa_final") if isinstance(state.get("qa_final"), dict) else {}
            state["qa_final"] = qa_state
            if passed:
                qa_task.state = TaskStatus.SUCCEEDED
                qa_task.last_commit = head_commit
                session.project_state = _eng().transition_project_state(session.project_state, ProjectState.AWAITING_RELEASE)
                qa_state.clear()
                qa_state.update(
                    {
                        "passed": True,
                        "report_ref": report_ref,
                        "blocking_reasons": [],
                        "at": _eng().utc_now_iso(),
                    }
                )
                state.pop("qa_final_failure", None)
            else:
                qa_task.state = TaskStatus.FAILED
                qa_task.attempts_failed += 1
                # L2-6: 终检失败是显式项目终态，不再停留 RUNNING；人工 resume / G2 retry / 重跑 QA-FINAL 获得新预算。
                if session.project_state in (ProjectState.RUNNING, ProjectState.PAUSED, ProjectState.QA_FAILED):
                    session.project_state = _eng().transition_project_state(session.project_state, ProjectState.QA_FAILED)
                failed_at = _eng().utc_now_iso()
                failure_record: Dict[str, Any] = {
                    "passed": False,
                    "reason": "qa_final_failed",
                    "detail": "QA-FINAL 未通过：" + (", ".join(report_payload.get("blocking_reasons", [])) or "unknown"),
                    "report_ref": report_ref,
                    "blocking_reasons": list(report_payload.get("blocking_reasons", [])),
                    "l2_error": l2_error,
                    "failed_at": failed_at,
                    "project_state": session.project_state.value,
                    "requires_human": True,
                }
                qa_state.clear()
                qa_state.update(failure_record)
                state["qa_final_failure"] = failure_record
                escalations = state.get("escalations")
                if not isinstance(escalations, list):
                    escalations = []
                    state["escalations"] = escalations
                esc = {
                    "kind": "qa_final_failure",
                    "reason": "qa_final_failed",
                    "detail": failure_record["detail"],
                    "blocking_reasons": failure_record["blocking_reasons"],
                    "report_ref": report_ref,
                    "l2_error": l2_error,
                    "project_state": session.project_state.value,
                    "requires_human": True,
                    "at": failed_at,
                }
                escalations.append(esc)
                del escalations[:-20]
                state["last_escalation"] = esc
            self._save_e1_e8_state(project_id, state)
            self._refresh_cpm_locked(session)
            self.store.save_session(session)
            if l2_error is not None:
                self._emit(
                    session,
                    "QA_FINAL_L2_MODEL_FAILED",
                    task_id="QA-FINAL",
                    payload={"error": l2_error, "report_ref": report_ref},
                )
            if not passed:
                self._emit(
                    session,
                    "QA_FINAL_FAILED",
                    task_id="QA-FINAL",
                    payload={
                        "passed": False,
                        "reason": "qa_final_failed",
                        "report_ref": report_ref,
                        "project_state": session.project_state.value,
                        "blocking_reasons": report_payload.get("blocking_reasons", []),
                        "requires_human": True,
                    },
                )
                self._emit(
                    session,
                    "HUMAN_ESCALATION_REQUIRED",
                    task_id="QA-FINAL",
                    payload={
                        "kind": "qa_final_failure",
                        "reason": "qa_final_failed",
                        "detail": "QA-FINAL 未通过：" + (", ".join(report_payload.get("blocking_reasons", [])) or "unknown"),
                        "report_ref": report_ref,
                        "blocking_reasons": report_payload.get("blocking_reasons", []),
                        "project_state": session.project_state.value,
                        "requires_human": True,
                    },
                )
            self._emit(
                session,
                "QA_FINAL_COMPLETED",
                task_id="QA-FINAL",
                payload={
                    "passed": passed,
                    "report_ref": report_ref,
                    "project_state": session.project_state.value,
                    "blocking_reasons": report_payload.get("blocking_reasons", []),
                    **({"l2_error": l2_error} if l2_error is not None else {}),
                },
            )
            self._emit(
                session,
                "PROJECT_STATE_CHANGED",
                payload={
                    "project_state": session.project_state.value,
                    "reason": "qa_final_passed" if passed else "qa_final_failed",
                },
            )
            result: Dict[str, Any] = {
                "passed": passed,
                "release_eligible": report_payload["release_eligible"],
                "verification_mode": verification_mode,
                "report_ref": report_ref,
                "project_state": session.project_state.value,
                "report": report_payload,
            }
            if l2_error is not None:
                result["l2_error"] = l2_error
            return result
