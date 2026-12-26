"""Internal mixin for ``orchestrator.engine``: Gate decisions (G1-G4), G2 scenario authoring/approval/rewrite, and acceptance/seam audit mixin."""

from __future__ import annotations

import json
import threading
import yaml
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Dict, Iterable, List, Optional, Set

from se_contracts.acceptance_contract import L1_ESCALATION_TRIGGER_SOURCE
from se_contracts.release_plan import GOVERNED_BASIS_SCHEMA_VERSION
from se_contracts.schemas import (
    DecisionKind,
    GateDecision,
    OrchestratorError,
    ProjectState,
    SessionState,
    TaskKind,
    TaskStatus,
    TechProfile,
)
from se_contracts.seam_governance import AcceptanceContractV1, SeamReceiptStatus

from ._engine_helpers import _eng


class _EngineGatesMixin:
    """Gate decisions (G1-G4), G2 scenario authoring/approval/rewrite, and acceptance/seam audit mixin."""

    def _send_execution_control(
        self,
        project_id: str,
        spec_version: str,
        *,
        action: str,
        reason: str = "",
        decided_by: str = "orchestrator",
        target_spec_version: Optional[str] = None,
        target_group_ids: Optional[Iterable[str]] = None,
        target_task_ids: Optional[Iterable[str]] = None,
        budget_remaining: Optional[Dict[str, Any]] = None,
        attachment: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Send an L3 control instruction with a fixed protocol issuer.

        The envelope ``emitted_by`` is always ``"orchestrator"`` because L3
        enforces that only the orchestrator may issue control instructions.
        The human decision-maker stays auditable in ``payload.decided_by``.
        """
        payload = _eng().build_control_event_payload(
            action=action,
            reason=reason,
            target_spec_version=target_spec_version,
            target_group_ids=target_group_ids,
            target_task_ids=target_task_ids,
            budget_remaining=budget_remaining,
        )
        payload["decided_by"] = str(decided_by or "orchestrator")
        return self.channel.send_event(
            project_id,
            spec_version,
            "execution_control",
            payload,
            attachment=attachment,
            actor="orchestrator",
        )

    def apply_gate_decision(self, project_id: str, gate: str, body: Dict[str, Any]) -> SessionState:
        gate_u = gate.upper()
        raw_action = str(body.get("action") or body.get("option") or "rework")
        if (gate_u == "G4" and self.integration_owner == "execution"
                and (raw_action != "reject_tasks" or not self.is_mock_mode())):
            return self._apply_execution_g4(project_id, body)
        if gate_u == "G2" and raw_action == "rewrite_scenario":
            # Rewriting a QA acceptance scenario may call a slow authoring LLM. Author outside the
            # project lock, then re-acquire it for the state transition / E1 bookkeeping.
            return self._apply_g2_rewrite_scenario(project_id, body)
        nested_payload = body.get("payload") if isinstance(body.get("payload"), dict) else {}
        auto_dispatch = gate_u == "G1" and bool(body.get("auto_dispatch") or nested_payload.get("auto_dispatch"))
        session = self._apply_gate_decision_locked(project_id, gate, body)
        if auto_dispatch:
            # Dispatch outside the gate-decision lock so slow scenario authoring does not block
            # other requests on this project (dispatch_ready_groups acquires its own lock).
            try:
                self.dispatch_ready_groups(project_id)
                session = self._load_session(project_id)
            except Exception as exc:
                self._record_runtime_error(project_id, "g1_auto_dispatch", exc)
        return session

    def _apply_execution_g4(self, project_id, body):
        session = self._load_session(project_id)
        request = getattr(self.channel, "_request", None)
        if self.channel.mode != "http" or not callable(request):
            self._require_legacy_integration_owner("G4")
        nested = body.get("payload") if isinstance(body.get("payload"), dict) else {}
        action = str(body.get("action") or body.get("option") or "approve_release")
        actor = str(body.get("actor") or nested.get("actor") or "").strip()
        audit_id = str(body.get("audit_id") or nested.get("audit_id") or "").strip()
        if not actor or not audit_id:
            raise OrchestratorError("ERR_SCHEMA_INVALID", "G4 需要批准人和审计编号。")
        command = {"spec_version": session.spec_version, "actor": actor, "audit_id": audit_id,
                   "command_id": _eng().stable_json_sha256([session.spec_version, action, audit_id])}
        if action in {"approve_release", "sign_release"}:
            endpoint = "accept_total"
        elif action == "reject_tasks":
            endpoint = "reject_total"
            command["reason"] = str(body.get("note") or nested.get("note") or "")
            command["rejected_task_ids"] = list(body.get("task_ids") or nested.get("task_ids") or [])
            if not command["rejected_task_ids"]:
                raise OrchestratorError("ERR_SCHEMA_INVALID", "G4 退回需要指定任务。")
        else:
            raise OrchestratorError("ERR_GATE_INVALID_ACTION", f"不支持的 G4 动作: {action}")
        response = request("POST", f"/projects/{project_id}/execution/{endpoint}", command)
        result = response.get("integration_action") or {}
        if result.get("status") not in {"RELEASED", "REWORK"}:
            raise OrchestratorError("ERR_EXEC_CONFLICT", "L3 未完成 G4 操作。", result)
        self.sync_execution(project_id)
        return self._load_session(project_id)

    def _apply_gate_decision_locked(self, project_id: str, gate: str, body: Dict[str, Any]) -> SessionState:
        gate = gate.upper()
        with self._lock:
            session = self._load_session(project_id)
            bundle = self._get_bundle(session)
            actor = str(body.get("actor") or "human_director")
            note = str(body.get("note") or "")

            if gate == "G2" and body.get("action") == "approve_scenarios":
                return self._approve_scenarios(session, bundle, actor, note, body.get("manifest_sha256"))

            if gate == "G1":
                if session.project_state != ProjectState.AWAITING_TECH_CONFIRM:
                    raise OrchestratorError("ERR_GATE_INVALID_STATE", f"当前项目状态 {session.project_state.value} 不能执行 G1 确认。")
                nested_payload = body.get("payload") if isinstance(body.get("payload"), dict) else {}
                raw_tp = body.get("tech_profile") if isinstance(body.get("tech_profile"), dict) else nested_payload.get("tech_profile")
                req_plugin_id = str(
                    body.get("engine_plugin_id")
                    or (raw_tp.get("engine_plugin_id") if isinstance(raw_tp, dict) else "")
                    or ""
                ).strip()
                base_tp = session.tech_profile
                old_engine_plugin_id = str(getattr(base_tp, "engine_plugin_id", "") or "").strip() if base_tp is not None else ""
                # P1-3: 引擎缺失明确报错，不默认 web-canvas-ts/HTML。
                if base_tp is None and not req_plugin_id:
                    raise OrchestratorError(
                        "ERR_ENGINE_PLUGIN_MISSING",
                        "G1 确认缺少引擎信息：项目无 tech_profile 且请求未指定 "
                        "engine_plugin_id；请显式选择引擎插件。")
                if req_plugin_id and (base_tp is None or req_plugin_id != getattr(base_tp, "engine_plugin_id", "")):
                    base_tp = _eng().propose_tech_profile(
                        bundle,
                        engine_plugin_id=req_plugin_id,
                        engine_config=(raw_tp.get("engine_config") if isinstance(raw_tp, dict) else None),
                        selection_source="g1_explicit_request",
                    )
                if isinstance(raw_tp, dict):
                    merged = {**base_tp.model_dump(mode="json"), **raw_tp}
                    if req_plugin_id:
                        merged["engine_plugin_id"] = req_plugin_id
                        if not raw_tp.get("engine_selection_source") or raw_tp.get("engine_selection_source") in (
                            "auto_builtin_fallback",
                            "legacy_default",
                        ):
                            merged["engine_selection_source"] = "g1_explicit_request"
                            merged["engine_selection_reason"] = f"G1 显式指定引擎插件 {req_plugin_id}"
                    session.tech_profile = TechProfile.model_validate(merged)
                else:
                    session.tech_profile = base_tp
                cur_source = str(getattr(session.tech_profile, "engine_selection_source", "") or "").strip()
                if cur_source in ("", "auto_builtin_fallback", "legacy_default"):
                    confirmed_eid = str(getattr(session.tech_profile, "engine_plugin_id", "") or "").strip()
                    if not confirmed_eid:
                        raise OrchestratorError(
                            "ERR_ENGINE_PLUGIN_MISSING",
                            "G1 确认的 tech_profile 缺少 engine_plugin_id；"
                            "请显式选择引擎插件，不默认 HTML。")
                    session.tech_profile.engine_selection_source = "g1_explicit_request"
                    session.tech_profile.engine_selection_reason = (
                        f"G1 显式指定引擎插件 {req_plugin_id}"
                        if req_plugin_id
                        else f"G1 人工确认引擎插件 {confirmed_eid}"
                    )
                if not str(getattr(session.tech_profile, "engine_plugin_id", "") or "").strip():
                    raise OrchestratorError(
                        "ERR_ENGINE_PLUGIN_MISSING",
                        "G1 确认的 tech_profile 缺少 engine_plugin_id；"
                        "请显式选择引擎插件，不默认 HTML。")
                session.tech_profile.confirmed_at = _eng().utc_now_iso()
                session.tech_profile.confirmed_by = actor
                self.workspace_mgr.write_contracts_to_main(session)
                main_ws = self.workspace_mgr.main_workspace(project_id)
                for fname in ("tech_profile.yaml", "state_events.json", "asset_schemas.json"):
                    fp = main_ws / "contracts" / fname
                    if fp.is_file():
                        session.contract_sha256[fname] = _eng().compute_file_sha256(fp)
                git = self.workspace_mgr.git_for(project_id)
                commit, sync_ok = git.commit_all(
                    f"[{session.spec_version}] G1: confirm tech profile and lock contracts",
                    spec_version=session.spec_version,
                )
                if not sync_ok:
                    session.git_sync_pending = True
                if commit:
                    session.git_commits.append(commit)
                session.project_state = _eng().transition_project_state(session.project_state, ProjectState.RUNNING)
                new_engine_plugin_id = str(getattr(session.tech_profile, "engine_plugin_id", "") or "").strip()
                engine_changed = bool(old_engine_plugin_id and new_engine_plugin_id and new_engine_plugin_id != old_engine_plugin_id)
                if engine_changed:
                    _eng().refresh_task_writable_paths(session.tasks, new_engine_plugin_id)
                self._refresh_dependencies_locked(session)
                session.gate_decisions.append(
                    GateDecision(gate_id="G1", target=project_id, option="APPROVE_TECH_PROFILE", note=note, decided_by=actor, decided_at=_eng().utc_now_iso())
                )
                if engine_changed:
                    e1_path = self._e1_e8_state_path(project_id)
                    if e1_path.is_file():
                        try:
                            prior_e1 = json.loads(e1_path.read_text(encoding="utf-8"))
                        except Exception:
                            prior_e1 = {}
                        if not prior_e1.get("dispatched"):
                            e1_path.unlink(missing_ok=True)
                self._load_e1_e8_state(session, bundle)
                self.store.save_session(session)
                self._emit(
                    session,
                    "GATE_G1_CONFIRMED",
                    payload={
                        "actor": actor,
                        "project_state": "RUNNING",
                        "engine_plugin_id": session.tech_profile.engine_plugin_id,
                        "engine_selection_source": session.tech_profile.engine_selection_source,
                        "engine_selection_reason": session.tech_profile.engine_selection_reason,
                    },
                )
                return session

            if gate == "G2":
                task_id = str(body.get("task_id") or body.get("target") or "")
                raw_action = str(body.get("action") or body.get("option") or "rework")
                action_alias = {
                    "retry_with_guidance": "rework",
                    "reject": "rework",
                    "reject_dispute": "rework",
                    "reject_upstream": "rework",
                    "undo_skip": "rework",
                    "approve": "approve_spot_check",
                    "skip_with_waiver": "skip_waive",
                    "skip_and_block": "skip_block",
                }
                action = action_alias.get(raw_action, raw_action)
                task = session.tasks.get(task_id)
                if task is None:
                    raise OrchestratorError("ERR_TASK_NOT_FOUND", f"未找到任务: {task_id}")
                if action in ("rework", "retry"):
                    if task.state not in (TaskStatus.FAILED, TaskStatus.WAITING_DECISION, TaskStatus.BLOCKED, TaskStatus.SKIPPED):
                        raise OrchestratorError(
                            "ERR_GATE_INVALID_STATE",
                            f"任务 {task_id} 当前状态 {task.state.value} 不能发起返工/重试。",
                        )
                    guidance = str(body.get("guidance") or note or "G2 人工裁定返工")
                    task.guidance_notes.append(guidance)
                    task.state = TaskStatus.READY
                    task.decision_kind = None
                    task.attempts_failed = 0
                    task.attempt_epoch += 1
                    _eng().add_rework_delay(task, self.config)
                    self._send_execution_control(
                        project_id,
                        session.spec_version,
                        action="REWORK_TASK",
                        reason=guidance,
                        decided_by=actor,
                        target_task_ids=[task_id],
                    )
                elif action == "approve_spot_check":
                    if task.decision_kind != DecisionKind.SPOT_CHECK:
                        raise OrchestratorError("ERR_GATE_INVALID_STATE", f"任务 {task_id} 未处于抽检挂起状态。")
                    task.decision_kind = None
                    task.state = TaskStatus.SUCCEEDED
                elif action in ("skip_waive", "skip_block"):
                    task.state = TaskStatus.SKIPPED
                    task.skip.waiver = (action == "skip_waive")
                    task.decision_kind = None
                else:
                    raise OrchestratorError("ERR_GATE_INVALID_ACTION", f"不支持的 G2 动作: {action}")

                if action in ("rework", "retry", "rewrite_scenario"):
                    state = self._load_e1_e8_state(session, bundle)
                    changed_group = False
                    for gid, group_entry in state["plan"]["groups"].items():
                        if task_id not in (group_entry.get("task_ids") or []):
                            continue
                        rec = state["dispatched"].get(gid)
                        # L2-6: 人工 G2 retry 为该组重新授予收敛预算（保留历史与升级记录）。
                        if self._reset_rework_convergence_budget(state, group_id=gid):
                            changed_group = True
                        if rec and rec.get("status") != "MILESTONE_ACTIVE":
                            rec["status"] = "REWORK_REQUESTED"
                            rec["revoked_at"] = _eng().utc_now_iso()
                            rec.pop("pending_event", None)  # revoked: never resend persisted pending event
                            state["pending_deliveries"].pop(gid, None)
                            self._release_group_budget_reservation(session, state, gid)
                            changed_group = True
                    if session.project_state == ProjectState.BLOCKED:
                        # 人工已对受阻任务给出 G2 处置：解除项目级 BLOCKED，恢复自动编排。
                        session.project_state = _eng().transition_project_state(session.project_state, ProjectState.RUNNING)
                        changed_group = True
                    if changed_group:
                        self._save_e1_e8_state(project_id, state)

                self._refresh_dependencies_locked(session)
                self._refresh_cpm_locked(session)
                session.gate_decisions.append(
                    GateDecision(gate_id="G2", target=task_id, option=action, note=note, decided_by=actor, decided_at=_eng().utc_now_iso())
                )
                self.store.save_session(session)
                self._emit(session, "GATE_G2_DECIDED", task_id=task_id, payload={"action": action, "actor": actor})
                return session

            if gate == "G3":
                nested = body.get("payload") if isinstance(body.get("payload"), dict) else {}
                task_id = str(body.get("task_id") or body.get("target") or "")
                if task_id and task_id not in session.tasks:
                    raise OrchestratorError("ERR_TASK_NOT_FOUND", f"未找到任务: {task_id}")
                summary = str(body.get("summary") or nested.get("problem_statement") or note or "E8 独立验收发现需求缺陷")
                requested_delta = str(body.get("requested_delta") or nested.get("requested_delta") or summary)
                affected = list(body.get("affected_req_ids") or ([task_id] if task_id else []))
                raw_source = str(body.get("trigger_source") or nested.get("trigger_source") or "playtest_feedback")
                valid_sources = {
                    "playtest_feedback", "visual_first_frame", "scope_cut", "new_chapter",
                    L1_ESCALATION_TRIGGER_SOURCE,
                }
                trigger_source = raw_source if raw_source in valid_sources else "playtest_feedback"
                cr = _eng().build_and_export_change_request(
                    session,
                    self.store,
                    trigger_source=trigger_source,
                    impacted_req_ids=affected,
                    problem_statement=summary,
                    requested_delta=requested_delta,
                )
                session.gate_decisions.append(
                    GateDecision(gate_id="G3", target=task_id or project_id, option="EXPORT_CR", note=cr.request_id, decided_by=actor, decided_at=_eng().utc_now_iso())
                )
                self.store.save_session(session)
                self._emit(session, "GATE_G3_CR_EXPORTED", task_id=task_id or None, payload={"request_id": cr.request_id})
                return session

            if gate == "G4":
                if session.project_state != ProjectState.AWAITING_RELEASE:
                    raise OrchestratorError("ERR_GATE_INVALID_STATE", f"当前状态 {session.project_state.value} 不能执行 G4 封版门禁。")
                nested = body.get("payload") if isinstance(body.get("payload"), dict) else {}
                raw_action = str(body.get("action") or body.get("option") or "approve_release")
                action = "approve_release" if raw_action == "sign_release" else raw_action
                if action == "approve_release":
                    qa_task = session.tasks.get("QA-FINAL")
                    if not qa_task or qa_task.state != TaskStatus.SUCCEEDED:
                        raise OrchestratorError("ERR_GATE_NOT_READY", "QA-FINAL 尚未通过，禁止 G4 封版签字。")
                    report_ref = session.qa_final_report_ref
                    if not report_ref:
                        raise OrchestratorError("ERR_GATE_NOT_READY", "缺少 QA-FINAL 验收报告，禁止 G4 封版签字。")
                    project_root = self.store.project_dir(project_id).resolve()
                    report_path = (project_root / report_ref).resolve()
                    if not report_path.is_relative_to(project_root) or not report_path.is_file():
                        raise OrchestratorError("ERR_GATE_NOT_READY", "QA-FINAL 验收报告不存在或路径非法。")
                    qa_report = json.loads(report_path.read_text(encoding="utf-8"))
                    _, report_head, report_tree, clean = self._git_head_and_tree(project_id)
                    if not clean or not report_head:
                        raise OrchestratorError("ERR_GATE_NOT_READY", "主工程工作区不干净或无法读取 HEAD，禁止 G4 封版。")
                    if (
                        qa_report.get("passed") is not True
                        or qa_report.get("project_id") != project_id
                        or qa_report.get("spec_version") != session.spec_version
                        or qa_report.get("head_commit") != report_head
                        or qa_report.get("head_tree") != report_tree
                        or qa_task.last_commit != report_head
                    ):
                        raise OrchestratorError("ERR_GATE_NOT_READY", "QA-FINAL 验收报告未绑定当前主工程版本，请重新验收。")
                    verification_mode = qa_report.get("verification_mode")
                    release_blockers = qa_report.get("release_blockers") or []
                    if verification_mode != "real" or release_blockers:
                        raise OrchestratorError(
                            "ERR_RELEASE_REQUIRES_REAL_VERIFICATION",
                            "G4 封版必须基于真实验收报告（verification_mode=real），Mock/仿真验收禁止发布。",
                            {
                                "verification_mode": verification_mode,
                                "release_blockers": release_blockers,
                            },
                        )
                    if _eng()._qa_report_has_not_run(qa_report):
                        raise OrchestratorError("ERR_GATE_NOT_READY", "生产验收报告必须来自真实检查且不得包含 NOT_RUN。")
                    non_real = _eng()._qa_report_non_real_checks(qa_report)
                    if non_real:
                        raise OrchestratorError(
                            "ERR_GATE_NOT_READY",
                            "生产验收报告包含非真实/未通过检查，禁止封版: " + "; ".join(non_real[:4]),
                            {"issues": non_real},
                        )
                    if qa_report.get("release_eligible") is not True:
                        reasons = qa_report.get("blocking_reasons") or ["验收报告未标记为可发布（release_eligible 非 true）"]
                        raise OrchestratorError(
                            "ERR_GATE_NOT_READY",
                            "QA-FINAL 报告标记为不可发布（release_eligible=false）: " + "; ".join(str(x) for x in reasons[:4]),
                            {"blocking_reasons": reasons},
                        )
                    audit = qa_report.get("deliverable_audit")
                    if not isinstance(audit, dict) or audit.get("passed") is not True:
                        errs = (audit or {}).get("errors") if isinstance(audit, dict) else ["缺少交付物审计"]
                        raise OrchestratorError(
                            "ERR_GATE_NOT_READY",
                            "交付物真实性审计未通过，禁止封版: " + "; ".join(str(x) for x in (errs or [])[:4]),
                            {"deliverable_audit": audit},
                        )
                    engine_sel = qa_report.get("engine_selection")
                    if not isinstance(engine_sel, dict) or engine_sel.get("valid") is not True:
                        raise OrchestratorError(
                            "ERR_GATE_NOT_READY",
                            "引擎插件选型不可追溯或未显式确认，禁止封版。",
                            {"engine_selection": engine_sel},
                        )
                    state = self._load_e1_e8_state(session, bundle)
                    upstream_mock = _eng()._mock_verified_groups(state)
                    if upstream_mock:
                        raise OrchestratorError(
                            "ERR_RELEASE_REQUIRES_REAL_VERIFICATION",
                            "存在以 Mock 回执接收/生效的执行组，禁止封版: " + ", ".join(upstream_mock[:4]),
                            {"verification_mode": "mock", "mock_groups": upstream_mock},
                        )
                    unmerged = []
                    for gid, grp in state["plan"]["groups"].items():
                        if (state["dispatched"].get(gid) or {}).get("status") == "MILESTONE_ACTIVE":
                            continue
                        grp_tasks = [session.tasks[tid] for tid in grp.get("task_ids", []) if tid in session.tasks]
                        if grp_tasks and all(
                            t.state == TaskStatus.SKIPPED and t.skip.waiver is True for t in grp_tasks
                        ):
                            continue
                        unmerged.append(gid)
                    if unmerged:
                        raise OrchestratorError("ERR_GATE_NOT_READY", f"存在尚未生效的执行组，禁止 G4 封版: {unmerged}")
                    git = self.workspace_mgr.git_for(project_id)
                    tag_name = f"spec/{session.spec_version}"
                    git.tag_release(tag_name)
                    session.project_state = _eng().transition_project_state(session.project_state, ProjectState.RELEASED)
                    session.gate_decisions.append(
                        GateDecision(gate_id="G4", target=project_id, option="APPROVE_RELEASE", note=tag_name, decided_by=actor, decided_at=_eng().utc_now_iso())
                    )
                    self.store.save_session(session)
                    self._emit(session, "GATE_G4_RELEASED", payload={"tag": tag_name, "actor": actor})
                    return session

                if action == "reject_tasks":
                    rejected_ids = list(body.get("task_ids") or nested.get("task_ids") or [])
                    if not rejected_ids:
                        raise OrchestratorError("ERR_SCHEMA_INVALID", "G4 退回必须指定至少一个 task_ids。")
                    closure = self._downstream_closure(session, set(rejected_ids))
                    state = self._load_e1_e8_state(session, bundle)
                    affected_groups = [
                        gid
                        for gid, grp in state["plan"]["groups"].items()
                        if closure.intersection(grp["task_ids"])
                    ]
                    for tid in closure:
                        t = session.tasks.get(tid)
                        if t is not None:
                            t.state = TaskStatus.READY if tid in rejected_ids else TaskStatus.PENDING
                            t.decision_kind = None
                            t.attempts_failed = 0
                            t.attempt_epoch += 1
                    for gid in affected_groups:
                        rec = state["dispatched"].get(gid)
                        if rec:
                            rec["status"] = "REWORK_REQUESTED"
                            rec["revoked_at"] = _eng().utc_now_iso()
                            rec.pop("pending_event", None)  # revoked: never resend persisted pending event
                            state["pending_deliveries"].pop(gid, None)
                            self._release_group_budget_reservation(session, state, gid)
                    self._save_e1_e8_state(project_id, state)
                    session.qa_final_report_ref = None
                    session.project_state = _eng().transition_project_state(session.project_state, ProjectState.RUNNING)
                    self._send_execution_control(
                        project_id,
                        session.spec_version,
                        action="REWORK_TASK",
                        reason=note or "G4 封版审阅退回返工",
                        decided_by=actor,
                        target_group_ids=affected_groups,
                        target_task_ids=sorted(closure),
                    )
                    self._refresh_dependencies_locked(session)
                    self._refresh_cpm_locked(session)
                    session.gate_decisions.append(
                        GateDecision(gate_id="G4", target=project_id, option="REJECT_TASKS", note=note, decided_by=actor, decided_at=_eng().utc_now_iso())
                    )
                    self.store.save_session(session)
                    self._emit(
                        session,
                        "GATE_G4_REJECTED",
                        payload={"rejected_ids": rejected_ids, "affected_groups": affected_groups, "actor": actor},
                    )
                    return session
                raise OrchestratorError("ERR_GATE_INVALID_ACTION", f"不支持的 G4 动作: {action}")

            raise OrchestratorError("ERR_GATE_UNKNOWN", f"未知门禁: {gate}")

    def _apply_g2_rewrite_scenario(self, project_id: str, body: Dict[str, Any]) -> SessionState:
        """G2 ``rewrite_scenario``: author the revised QA scenario outside the project lock."""
        actor = str(body.get("actor") or "human_director")
        note = str(body.get("note") or "")
        task_id = str(body.get("task_id") or body.get("target") or "")

        # Phase 1 (locked): validate and snapshot inputs for the authoring call.
        with self._lock:
            session = self._load_session(project_id)
            bundle = self._get_bundle(session)
            state = self._load_e1_e8_state(session, bundle)
            if (self.integration_owner == "execution" and state["dispatched"]
                    and _eng().approved_scenario_files(state["plan"].get("published_plan")) is not None):
                raise OrchestratorError("ERR_ACCEPTANCE_BATCH_ACTIVE", "已派发的场景保持固定，请通过新需求版本重新批准。")
            task = session.tasks.get(task_id)
            if task is None:
                raise OrchestratorError("ERR_TASK_NOT_FOUND", f"未找到任务: {task_id}")
            if task.kind != TaskKind.SYS or not task.req_id:
                raise OrchestratorError("ERR_GATE_INVALID_STATE", "仅系统任务支持重写独立验收场景。")
            req_id = task.req_id
            sys_item = next(d for d in bundle.system_requirements.stage_deliverables if d.req_id == req_id)
            assert session.state_events is not None
            state_events = session.state_events
            qa_cfg = self.qa_registry.get_qa_spec()
            is_mock_mode = self.is_mock_mode()
            spec_version = session.spec_version
            handoff_sha256 = session.canonical_sha256

        # Phase 2 (no project/global lock): slow authoring LLM / deterministic fallback.
        force_revision_note = note or "G2 人工裁定重写验收场景"
        with self._scenario_author_lock_for(project_id), TemporaryDirectory(prefix="se-g2-scenarios-") as directory:
            sc_errors: List[str] = []
            _sc_specs, sc_rels = _eng().author_scenarios_for_sys(
                bundle,
                sys_item,
                state_events,
                Path(directory),
                spec_version=spec_version,
                is_mock_mode=is_mock_mode,
                qa_config=qa_cfg,
                force_revision_note=force_revision_note,
                error_out=sc_errors,
            )
            revised_files = {path: _eng().canonical_file_bytes(Path(directory) / path).decode("utf-8") for path in sc_rels}

        # Phase 3 (locked): apply the G2 decision against fresh state.
        with self._lock:
            session = self._load_session(project_id)
            bundle = self._get_bundle(session)
            if (session.spec_version, session.canonical_sha256) != (spec_version, handoff_sha256):
                raise OrchestratorError("ERR_ACCEPTANCE_CONTEXT_DRIFT", "场景作者化期间需求已变化。")
            state = self._load_e1_e8_state(session, bundle)
            if (self.integration_owner == "execution" and state["dispatched"]
                    and _eng().approved_scenario_files(state["plan"].get("published_plan")) is not None):
                raise OrchestratorError("ERR_ACCEPTANCE_BATCH_ACTIVE", "场景作者化期间已有正式派发授权。")
            task = session.tasks.get(task_id)
            if task is None:
                raise OrchestratorError("ERR_TASK_NOT_FOUND", f"未找到任务: {task_id}")
            if sc_errors:
                self._emit(
                    session,
                    "SCENARIO_AUTHOR_FALLBACK",
                    task_id=task_id,
                    payload={"errors": sc_errors, "fallback": "deterministic_revision"},
                )
            root = self.workspace_mgr.main_workspace(project_id)
            for path, content in revised_files.items():
                target = root / path
                target.parent.mkdir(parents=True, exist_ok=True)
                _eng().atomic_write_text(target, content)
            task.scenario_paths = sc_rels
            task.decision_kind = None
            task.state = TaskStatus.READY
            git = self.workspace_mgr.git_for(project_id)
            c, _ = git.commit_all(
                f"[{session.spec_version}] G2 rewrite scenarios for {task.req_id}", spec_version=session.spec_version
            )
            if c:
                session.git_commits.append(c)
            changed_group = False
            for gid, group_entry in state["plan"]["groups"].items():
                if task_id not in (group_entry.get("task_ids") or []):
                    continue
                rec = state["dispatched"].get(gid)
                if rec and rec.get("status") != "MILESTONE_ACTIVE":
                    rec["status"] = "REWORK_REQUESTED"
                    rec["revoked_at"] = _eng().utc_now_iso()
                    rec.pop("pending_event", None)  # revoked: never resend persisted pending event
                    state["pending_deliveries"].pop(gid, None)
                    self._release_group_budget_reservation(session, state, gid)
                    changed_group = True
            if changed_group:
                self._save_e1_e8_state(project_id, state)
            self._refresh_dependencies_locked(session)
            self._refresh_cpm_locked(session)
            session.gate_decisions.append(
                GateDecision(
                    gate_id="G2",
                    target=task_id,
                    option="rewrite_scenario",
                    note=note,
                    decided_by=actor,
                    decided_at=_eng().utc_now_iso(),
                )
            )
            self.store.save_session(session)
            self._emit(session, "GATE_G2_DECIDED", task_id=task_id, payload={"action": "rewrite_scenario", "actor": actor})
            return session

    def _max_attempts(self) -> int:
        policy = self.config.get("policy") if isinstance(self.config, dict) else {}
        try:
            return max(1, int((policy or {}).get("max_attempts", 3)))
        except (TypeError, ValueError):
            return 3

    def _pilot_gate_mode(self) -> str:
        """Operator switch for the vertical-slice expansion gate (R-02).

        The gate is ON by default (``"auto"``) for architecture plans that carry a
        ``pilot_profile``. Only an explicit configuration value ``off``
        (``dag_architect.pilot_gate=off``; legacy alias ``architecture.pilot_gate``)
        disables it; LLM/plan output can never turn the gate off.
        """
        cfg = self.config if isinstance(self.config, dict) else {}
        raw: Any = None
        for key in ("dag_architect", "architecture"):
            block = cfg.get(key)
            if isinstance(block, dict) and block.get("pilot_gate") is not None:
                raw = block.get("pilot_gate")
                break
        if raw is None:
            return "auto"
        val = str(getattr(raw, "value", raw)).strip().lower()
        return "off" if val in ("off", "false", "0", "disabled", "none") else "auto"

    def _acceptance_governance_config(self) -> Dict[str, Any]:
        """Read ``acceptance_governance`` config (defaults to legacy v2 when absent)."""
        cfg = self.config if isinstance(self.config, dict) else {}
        block = cfg.get("acceptance_governance")
        if not isinstance(block, dict):
            return {
                "new_project_basis_version": "acceptance-basis/v2",
                "executable_xinteg_enabled": False,
                "max_seam_rework_attempts": 2,
                "auto_reopen_high_confidence_only": False,
            }
        return {
            "new_project_basis_version": str(block.get("new_project_basis_version") or "acceptance-basis/v2"),
            "executable_xinteg_enabled": bool(block.get("executable_xinteg_enabled", False)),
            "max_seam_rework_attempts": max(1, int(block.get("max_seam_rework_attempts", 2))),
            "auto_reopen_high_confidence_only": bool(block.get("auto_reopen_high_confidence_only", False)),
        }

    def prepare_seam_scenarios_for_project(
        self,
        project_id: str,
        *,
        checkpoint_id: str = "XINTEG-REPLAY-01",
    ) -> Dict[str, Any]:
        """Author ``seam_scenario/v1`` files for ``system_interaction_matrix`` clauses (A1)."""
        from se_contracts.check_registry import get_registered_numeric_probes
        from se_contracts.scenario_runner import author_seam_scenarios_for_matrix

        with self._lock:
            session = self._load_session(project_id)
            bundle = self._get_bundle(session)
            state = self._load_e1_e8_state(session, bundle)
            contract = self._load_acceptance_contract(state)
            plan_groups = (state.get("plan") or {}).get("groups") or {}
            arch = self._get_architecture(project_id, session.spec_version)
            if contract is None:
                contract = _eng().compile_acceptance_contract(
                    session,
                    bundle,
                    plan_groups,
                    architecture=arch,
                    registered_numeric_probes=get_registered_numeric_probes(),
                )
            workdir = self.workspace_mgr.main_workspace(project_id)
            qa_cfg = self.qa_registry.get_qa_spec()
            state_events = session.state_events
            is_mock = self.is_mock_mode()
            contract_rev = contract.contract_revision
        # Author LLM seam scenarios outside self._lock to avoid blocking the engine.
        with self._scenario_author_lock_for(project_id):
            active = author_seam_scenarios_for_matrix(
                workdir,
                bundle,
                contract,
                state_events,
                checkpoint_id=checkpoint_id,
                qa_config=qa_cfg,
                is_mock_mode=is_mock,
            )
        with self._lock:
            session = self._load_session(project_id)
            bundle = self._get_bundle(session)
            state = self._load_e1_e8_state(session, bundle)
            plan_groups = (state.get("plan") or {}).get("groups") or {}
            arch = self._get_architecture(project_id, session.spec_version)
            latest_contract = self._load_acceptance_contract(state) or contract
            if active:
                latest_contract = _eng().compile_acceptance_contract(
                    session,
                    bundle,
                    plan_groups,
                    architecture=arch,
                    registered_numeric_probes=get_registered_numeric_probes(),
                    active_seam_scenarios=active,
                    contract_revision=max(latest_contract.contract_revision, contract_rev),
                )
            state["acceptance_contract"] = latest_contract.model_dump(mode="json")
            self._save_e1_e8_state(project_id, state)
            return {
                "project_id": project_id,
                "active_seam_scenarios": active,
                "contract_revision": latest_contract.contract_revision,
            }

    @staticmethod
    def _effective_basis_schema_version(state: Dict[str, Any]) -> str:
        published = ((state.get("plan") or {}).get("published_plan")) or {}
        basis = (published.get("acceptance") or {}).get("acceptance_basis") or {}
        if isinstance(basis, dict) and basis.get("schema_version"):
            return str(basis["schema_version"])
        return str(state.get("basis_schema_version") or "acceptance-basis/v2")

    @staticmethod
    def _build_criteria_fidelity_summary(e1_state: Dict[str, Any]) -> Dict[str, Any]:
        """Summarize the single authoritative ``criteria_change_requests`` ledger."""
        auth_reqs = e1_state.get("criteria_change_requests")
        auth_values = [v for v in auth_reqs.values() if isinstance(v, dict)] if isinstance(auth_reqs, dict) else []
        pending_requests = sum(
            1 for v in auth_values if str(v.get("status") or "") in ("AWAITING_DECISION", "APPROVED_PENDING_SCENARIO_G2")
        )
        approved_requests = sum(1 for v in auth_values if str(v.get("status") or "") == "APPROVED")
        auto_approved_requests = sum(
            1
            for v in auth_values
            if str(v.get("status") or "") == "APPROVED"
            and (
                str(v.get("approval_mode") or "").lower() == "auto"
                or bool(v.get("auto_approver"))
                or str((v.get("decision") or {}).get("approval_mode") or "").lower() == "auto"
                or bool((v.get("decision") or {}).get("auto_approver"))
            )
        )
        withdrawn_requests = sum(1 for v in auth_values if str(v.get("status") or "") == "WITHDRAWN")
        rejected_requests = sum(1 for v in auth_values if str(v.get("status") or "") == "REJECTED")
        resolved_requests = sum(1 for v in auth_values if str(v.get("status") or "") == "RESOLVED")
        published = ((e1_state.get("plan") or {}).get("published_plan") or {})
        pub_contract = ((published.get("acceptance") or {}).get("acceptance_basis") or {}).get("acceptance_contract")
        raw_change_log = pub_contract.get("change_log") if isinstance(pub_contract, dict) else None
        change_log_count = len(raw_change_log) if isinstance(raw_change_log, (list, dict)) else 0
        return {
            "total_requests": len(auth_values),
            "pending_requests": pending_requests,
            "approved_requests": approved_requests,
            "auto_approved_requests": auto_approved_requests,
            "withdrawn_requests": withdrawn_requests,
            "rejected_requests": rejected_requests,
            "resolved_requests": resolved_requests,
            "change_log_count": change_log_count,
        }

    def get_acceptance_contract(self, project_id: str) -> Dict[str, Any]:
        """Read-only acceptance contract & seam governance summary."""
        with self._lock:
            session = self._load_session(project_id)
            bundle = self._get_bundle(session)
            state = self._load_e1_e8_state(session, bundle)
            published = (state.get("plan") or {}).get("published_plan") or {}
            basis = (published.get("acceptance") or {}).get("acceptance_basis") or {}
            task_contract = basis.get("acceptance_contract") or state.get("acceptance_contract")
            seam_contract = self._get_acceptance_contract_raw(state) or basis.get("seam_contract")
            return {
                "project_id": project_id,
                "spec_version": session.spec_version,
                "basis_schema_version": self._effective_basis_schema_version(state),
                "acceptance_contract": task_contract or seam_contract,
                "seam_contract": seam_contract,
                "g2_reapproval_required": bool(state.get("g2_reapproval_required", False)),
                "fidelity_summary": self._build_criteria_fidelity_summary(state),
            }

    def get_seam_receipts(self, project_id: str) -> Dict[str, Any]:
        """Read-only seam receipts + ``FaultLocalizer`` diagnoses for failed checkpoints (A2)."""
        from .fault_localizer import diagnose_failure

        with self._lock:
            session = self._load_session(project_id)
            bundle = self._get_bundle(session)
            state = self._load_e1_e8_state(session, bundle)
            gov_cfg = self._acceptance_governance_config()
            verified = dict(state.get("verified_seam_receipts") or {})
            latest = dict(state.get("latest_seam_receipts") or {})
            merged_receipts: Dict[str, Dict[str, Any]] = {}
            for cp_id, rec in verified.items():
                if isinstance(rec, dict):
                    merged_receipts[cp_id] = dict(rec)
            for cp_id, rec in latest.items():
                if isinstance(rec, dict):
                    merged_receipts[cp_id] = dict(rec)
            diagnoses: Dict[str, Dict[str, Any]] = {}
            for cp_id, rec in merged_receipts.items():
                if str(rec.get("status") or "").upper() in ("FAILED", "FAIL"):
                    diagnoses[cp_id] = diagnose_failure(
                        scope_id=cp_id,
                        session=session,
                        bundle=bundle,
                        e1_state=state,
                        seam_receipt=rec,
                        auto_reopen_high_confidence_only=bool(gov_cfg.get("auto_reopen_high_confidence_only", False)),
                    )
            return {
                "project_id": project_id,
                "spec_version": session.spec_version,
                "basis_schema_version": self._effective_basis_schema_version(state),
                "receipts": merged_receipts,
                "verified_seam_receipts": verified,
                "diagnoses": diagnoses,
            }

    def export_change_request_v2(self, project_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Manual ``change_request/v2`` export carrying proven capabilities & failure evidence (A0b/A2)."""
        from .change_request import build_and_export_change_request_v2

        with self._lock:
            session = self._load_session(project_id)
            bundle = self._get_bundle(session)
            state = self._load_e1_e8_state(session, bundle)
            receipts = list((state.get("latest_seam_receipts") or {}).values())
            for cp_id, vrec in (state.get("verified_seam_receipts") or {}).items():
                if not any(isinstance(r, dict) and r.get("checkpoint_id") == cp_id for r in receipts):
                    receipts.append(vrec)
            cr = build_and_export_change_request_v2(
                session,
                self.store,
                impacted_req_ids=list(payload.get("impacted_req_ids") or payload.get("affected_req_ids") or []),
                problem_statement=str(payload.get("problem_statement") or payload.get("summary") or "验证升级变更请求"),
                requested_delta=str(payload.get("requested_delta") or payload.get("summary") or "请基于能力边界做最小修订"),
                trigger_source=str(payload.get("trigger_source") or "verification_escalation"),
                e1_state=state,
                seam_receipts=receipts,
                escalation_context=payload.get("escalation_context"),
                unachievable_or_conflicting=payload.get("unachievable_or_conflicting"),
                capability_boundary=payload.get("capability_boundary"),
                l2_adjustment_history=payload.get("l2_adjustment_history"),
                recommended_l1_options=payload.get("recommended_l1_options"),
            )
            self.store.save_session(session)
            return {"change_request": cr.model_dump(mode="json")}

    def get_criteria_change_governance_summary(self, project_id: str) -> Dict[str, Any]:
        """Single authoritative CCR fidelity summary & published contract change_log."""
        with self._lock:
            session = self._load_session(project_id)
            bundle = self._get_bundle(session)
            state = self._load_e1_e8_state(session, bundle)
            published = (state.get("plan") or {}).get("published_plan") or {}
            pub_contract = ((published.get("acceptance") or {}).get("acceptance_basis") or {}).get("acceptance_contract")
            raw_log = pub_contract.get("change_log") if isinstance(pub_contract, dict) else None
            change_log = list(raw_log) if isinstance(raw_log, list) else (list(raw_log.values()) if isinstance(raw_log, dict) else [])
            revision = None
            if isinstance(pub_contract, dict):
                revision = pub_contract.get("revision") if pub_contract.get("revision") is not None else pub_contract.get("contract_revision")
            if revision is None:
                compiled = self._get_acceptance_contract_raw(state)
                if isinstance(compiled, dict):
                    revision = compiled.get("contract_revision")
            return {
                "fidelity_summary": self._build_criteria_fidelity_summary(state),
                "change_log": change_log,
                "acceptance_contract_revision": revision,
            }

    @staticmethod
    def _get_acceptance_contract_raw(state: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Single read entrypoint; falls back to legacy ``seam_acceptance_contract`` key on old state."""
        raw = state.get("acceptance_contract") or state.get("seam_acceptance_contract")
        return raw if isinstance(raw, dict) else None

    @staticmethod
    def _load_acceptance_contract(state: Dict[str, Any]) -> Optional[AcceptanceContractV1]:
        raw = _eng().OrchestratorEngine._get_acceptance_contract_raw(state)
        if not isinstance(raw, dict):
            return None
        try:
            return AcceptanceContractV1.model_validate(raw)
        except Exception:
            return None

    def _audit_and_project_seam_receipts_locked(
        self,
        session: SessionState,
        state: Dict[str, Any],
        seam_receipts: List[Dict[str, Any]],
        *,
        head_tree_sha256: str,
        expected_group_revisions: Optional[Dict[str, int]] = None,
        require_real: bool = True,
    ) -> Dict[str, Any]:
        """Inner locked implementation of L2 Layer 1 + Layer 2 seam receipt audit."""
        published = (state.get("plan") or {}).get("published_plan") or {}
        acceptance = published.get("acceptance") or {}
        basis = acceptance.get("acceptance_basis") or {}
        basis_sha = str(acceptance.get("acceptance_basis_sha256") or "")
        trusted = list(basis.get("trusted_seam_runner_digests") or [])
        checkpoints = {
            str(cp.get("checkpoint_id")): cp
            for cp in (published.get("seam_checkpoints") or basis.get("seam_checkpoints") or [])
            if isinstance(cp, dict) and cp.get("checkpoint_id")
        }
        seam_clauses = list((((basis.get("seam_contract") or basis.get("acceptance_contract")) or {}).get("seam_clauses")) or [])
        approved_files = ((basis.get("scenario_approval") or {}).get("files")) or {}
        approved_scenario_digests: Dict[str, str] = {}
        if isinstance(approved_files, dict):
            for _rel, _meta in approved_files.items():
                if isinstance(_meta, dict) and _meta.get("sha256"):
                    _norm = str(_rel or "").replace("\\", "/").lstrip("./")
                    approved_scenario_digests[_norm] = str(_meta["sha256"])
        accepted: List[str] = []
        rejected: List[Dict[str, Any]] = []
        for raw in seam_receipts or []:
            if not isinstance(raw, dict):
                continue
            cp_id = str(raw.get("checkpoint_id") or "")
            if cp_id:
                state.setdefault("latest_seam_receipts", {})[cp_id] = dict(raw)
            cp = checkpoints.get(cp_id)
            if cp is None:
                rejected.append({"checkpoint_id": cp_id, "code": "ERR_SEAM_RECEIPT_INCOMPLETE",
                                 "errors": [f"未知接缝检查点：{cp_id}"]})
                continue
            ok, err_code, errs = _eng().audit_seam_receipt(
                raw,
                checkpoint=cp,
                seam_clauses=seam_clauses,
                trusted_seam_runner_digests=trusted,
                expected_head_tree=head_tree_sha256,
                expected_basis_sha256=basis_sha,
                expected_group_revisions=expected_group_revisions,
                approved_scenario_digests=approved_scenario_digests or None,
                require_real=require_real,
            )
            if not ok:
                rejected.append({"checkpoint_id": cp_id, "code": err_code, "errors": errs})
                self._emit(session, "SEAM_RECEIPT_REJECTED", payload={
                    "checkpoint_id": cp_id, "code": err_code, "errors": errs,
                })
                continue
            accepted.append(cp_id)
            state.setdefault("verified_seam_receipts", {})[cp_id] = {
                "receipt_id": raw.get("receipt_id"),
                "head_tree_sha256": head_tree_sha256,
                "runner_env_digest": raw.get("runner_env_digest"),
                "seam_runner_code_digest": raw.get("seam_runner_code_digest"),
                "group_revisions": dict(raw.get("group_revisions") or {}),
                "status": SeamReceiptStatus.PASS.value,
                "verified_at": raw.get("verified_at"),
            }
            task = session.tasks.get(cp_id)
            if task is not None:
                task.state = TaskStatus.SUCCEEDED
                task.last_commit = str(raw.get("head_commit") or task.last_commit or "")
            self._emit(session, "XINTEG_VERIFIED", task_id=cp_id, payload={
                "node_id": cp_id,
                "receipt_id": raw.get("receipt_id"),
                "head_tree_sha256": head_tree_sha256,
                "seam_runner_code_digest": raw.get("seam_runner_code_digest"),
                "verification_mode": "seam_receipt_audited",
                "verified_by": "orchestrator_audit",
            })
        return {"accepted": accepted, "rejected": rejected}

    def audit_and_project_seam_receipts(
        self,
        project_id: str,
        seam_receipts: List[Dict[str, Any]],
        *,
        head_tree_sha256: str,
        expected_group_revisions: Optional[Dict[str, int]] = None,
        require_real: bool = True,
    ) -> Dict[str, Any]:
        """L2 Layer 1 + Layer 2 audit of L3-reported seam receipts and XINTEG projection."""
        with self._lock:
            session = self._load_session(project_id)
            state = self._load_e1_e8_state(session)
            result = self._audit_and_project_seam_receipts_locked(
                session,
                state,
                seam_receipts,
                head_tree_sha256=head_tree_sha256,
                expected_group_revisions=expected_group_revisions,
                require_real=require_real,
            )
            self._save_e1_e8_state(project_id, state)
            self.store.save_session(session)
            return result

    def _scenario_author_lock_for(self, project_id: str) -> threading.Lock:
        with self._scenario_author_locks_guard:
            lock = self._scenario_author_locks.get(project_id)
            if lock is None:
                lock = threading.Lock()
                self._scenario_author_locks[project_id] = lock
            return lock

    def _scenario_approval_files(self, session, bundle, groups):
        root = self.workspace_mgr.main_workspace(session.project_id)
        reqs = {d.req_id: d for d in bundle.system_requirements.stage_deliverables}
        files = {}
        with TemporaryDirectory(prefix="se-approve-scenarios-") as directory:
            staging = Path(directory)
            for tid in sorted({tid for entry in groups.values() for tid in entry["task_ids"]}):
                task = session.tasks[tid]
                if task.kind != TaskKind.SYS or not task.req_id:
                    continue
                rel = f"{_eng().get_scenario_dir(task.req_id)}index.yaml"
                target = staging / rel
                try:
                    content = _eng().canonical_file_bytes(root / rel)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(content)
                    inspection = _eng().inspect_scenario_bundle(
                        staging, reqs[task.req_id], session.state_events, spec_version=session.spec_version)
                except (FileNotFoundError, UnicodeError) as exc:
                    raise OrchestratorError("ERR_ACCEPTANCE_SCENARIO_MISSING", f"{tid} 缺少有效场景。") from exc
                if not inspection["fresh"] or not inspection["scenarios"]:
                    raise OrchestratorError("ERR_ACCEPTANCE_SCENARIO_MISSING", f"{tid} 缺少有效场景。")
                files[rel] = {"content": content.decode("utf-8"), "sha256": _eng().compute_file_sha256(target)}
        # A0b-1: include required non-deferred seam_scenario/v1 files in G2 approval manifest.
        e1_path = self._e1_e8_state_path(session.project_id)
        if e1_path.is_file():
            try:
                e1_data = json.loads(e1_path.read_text(encoding="utf-8"))
                contract_raw = (
                    self._get_acceptance_contract_raw(e1_data)
                    or (
                        (((e1_data.get("plan") or {}).get("published_plan") or {}).get("acceptance") or {})
                        .get("acceptance_basis", {})
                        .get("seam_contract")
                    )
                )
            except Exception:
                contract_raw = None
            if isinstance(contract_raw, dict):
                for sc in contract_raw.get("seam_clauses") or []:
                    if (
                        not isinstance(sc, dict)
                        or sc.get("seam_tier") != "replay_scenario"
                        or sc.get("required", True) is False
                        or sc.get("deferred_reason")
                    ):
                        continue
                    for raw_rel in sc.get("scenario_paths") or []:
                        rel = str(raw_rel or "").replace("\\", "/").lstrip("./")
                        if not rel or rel in files:
                            continue
                        try:
                            content = _eng().canonical_file_bytes(root / rel)
                            _eng().load_seam_scenarios_from_paths(
                                root, [rel], checkpoint_id=str(sc.get("checkpoint_id") or "") or None
                            )
                        except Exception as exc:
                            raise OrchestratorError(
                                "ERR_ACCEPTANCE_SCENARIO_MISSING",
                                f"接缝条款 {sc.get('seam_id')} 缺少有效接缝场景 {rel}：{exc}",
                            ) from exc
                        files[rel] = {
                            "content": content.decode("utf-8"),
                            "sha256": _eng().compute_file_sha256(root / rel),
                        }
        return files

    def _approve_scenarios(self, session, bundle, actor, note, manifest_sha256):
        state = self._load_e1_e8_state(session, bundle)
        plan = state["plan"]
        files = self._scenario_approval_files(session, bundle, plan["groups"])
        if manifest_sha256 != _eng().stable_json_sha256(files):
            raise OrchestratorError("ERR_ACCEPTANCE_SCENARIO_DRIFT", "审批摘要与当前场景不一致。")
        old_plan = plan.get("published_plan") or {}
        existing = _eng().approved_scenario_files(old_plan)
        # 接缝摘要、检查点和可信运行器同源恢复，已冻结但丢字段的计划也须重发。
        basis = old_plan.get("acceptance", {}).get("acceptance_basis", {})
        seam = basis.get("seam_contract")
        checkpoints = basis.get("seam_checkpoints")
        digests = basis.get("trusted_seam_runner_digests")
        compiled = self._load_acceptance_contract(state)
        restore_seams = not (seam and checkpoints and digests) and bool(
            compiled or seam or checkpoints or digests or old_plan.get("seam_checkpoints")
            or self._acceptance_governance_config().get("new_project_basis_version")
            == GOVERNED_BASIS_SCHEMA_VERSION)
        check_config = _eng().build_project_check_config(session, bundle, self.config, self.base_dir)
        evidence = _eng().published_acceptance_evidence(plan.get("published_plan")) or {}
        pending_scenario = [
            (rid, entry) for rid, entry in (state.get("criteria_change_requests") or {}).items()
            if isinstance(entry, dict)
            and entry.get("status") == "APPROVED_PENDING_SCENARIO_G2"]
        if (existing == files and evidence.get("check_config_sha256") == check_config["config_sha256"]
                and evidence.get("handoff_sha256") == session.canonical_sha256
                and not pending_scenario and not restore_seams
                and (not seam or old_plan.get("seam_checkpoints") == checkpoints)):
            return session
        # 旧批次迁移：计划从未冻结（existing 为 None）但已有派发时，允许
        # 一次性批准当前场景并记录 supersedes 链；已冻结计划变更场景仍须
        # 新需求版本（批次内判据不可漂移）。旧组回执靠 audit_backfill 按
        # 冻结场景复验重建，不静默沿用旧绑定。
        # 场景内容不变（existing==files）时也允许重冻结：检查配置口径
        # 修正后 basis 须更新，场景判据本身未漂移，supersedes 链续记。
        # 冻结场景引用当前契约外输入（旧注册表派生 ID bug）时判据客观无效，
        # 允许纠正迁移：新场景须经著写校验，旧组靠 audit_backfill 复验。
        # P1-4: 通用结构判据（契约外引用/事件模式不完整），游戏专属的
        # “事件须由特定 mode 触发”规则经项目配置注入，引擎不写死标识符。
        _migration_cfg = self.config.get("scenario_migration") if isinstance(self.config, dict) else None
        _event_mode_requirements = (
            _migration_cfg.get("event_mode_requirements")
            if isinstance(_migration_cfg, dict) else None
        )
        _existing_invalid = False
        if existing:
            _se = session.state_events
            for _f in existing.values():
                _scenarios = (yaml.safe_load(_f["content"]) or {}).get("scenarios", [])
                if _eng().frozen_scenario_invalid(
                    _scenarios,
                    contract_inputs={i.id for i in _se.inputs} if _se else set(),
                    contract_events={e.id for e in _se.events} if _se else set(),
                    contract_states={st.id for st in _se.states} if _se else set(),
                    event_mode_requirements=_event_mode_requirements,
                ):
                    _existing_invalid = True
                    break
        _pending_allowed_paths: Set[str] = set()
        if pending_scenario and isinstance(existing, dict):
            for _rid, _entry in pending_scenario:
                _req = _entry.get("request") if isinstance(_entry.get("request"), dict) else {}
                _tid = str(_req.get("task_id") or "")
                _task = session.tasks.get(_tid)
                if _task is not None and _task.req_id:
                    _pending_allowed_paths.add(f"{_eng().get_scenario_dir(_task.req_id)}index.yaml")
            for _rel in set(existing) | set(files):
                if _rel in _pending_allowed_paths:
                    continue
                if existing.get(_rel) != files.get(_rel):
                    from se_contracts.write_scope import is_seam_scenario_path
                    if not is_seam_scenario_path(_rel):
                        raise OrchestratorError(
                            "ERR_ACCEPTANCE_BATCH_ACTIVE",
                            f"待冻结 CCR 仅允许修改相关场景文件，拒绝无关变更：{_rel}",
                        )
        migrating = bool(state["dispatched"]) and (
            existing is None or existing == files or _existing_invalid or bool(pending_scenario))
        if state["dispatched"] and not migrating:
            raise OrchestratorError(
                "ERR_ACCEPTANCE_BATCH_ACTIVE", "已有派发授权，请通过新需求版本重新批准并验收。")
        plan["revision_seq"] += 1
        approval = {"version": plan["revision_seq"], "approved_by": actor, "approved_at": _eng().utc_now_iso(),
                    "manifest_sha256": manifest_sha256, "files": files}
        if migrating:
            approval["supersedes_plan_sha256"] = old_plan.get("plan_sha256")
            approval["migrated_dispatched_groups"] = sorted(state["dispatched"])
        seam_args = {}
        if restore_seams:
            if compiled is None:
                from se_contracts.check_registry import get_registered_numeric_probes

                compiled = _eng().compile_acceptance_contract(
                    session, bundle, plan["groups"],
                    architecture=self._get_architecture(session.project_id, session.spec_version),
                    registered_numeric_probes=get_registered_numeric_probes(),
                )
                state["acceptance_contract"] = compiled.model_dump(mode="json")
            if seam and seam.get("contract_sha256") != compiled.contract_sha256():
                raise OrchestratorError("ERR_ACCEPTANCE_CONTRACT_DRIFT", "无法按原接缝契约恢复检查点和运行器摘要。")
            seam = compiled.summary()
            checkpoints = compiled.seam_checkpoints
            digests = compiled.trusted_seam_runner_digests
        elif (
            compiled is not None
            and isinstance(seam, dict)
            and compiled.contract_revision > int(seam.get("contract_revision") or 0)
        ):
            seam = compiled.summary()
            checkpoints = compiled.seam_checkpoints
            digests = compiled.trusted_seam_runner_digests
        if seam:
            seam_args = dict(acceptance_contract=seam, seam_checkpoints=checkpoints,
                             trusted_seam_runner_digests=digests)
        old_contract = basis.get("acceptance_contract")
        compile_intent = not migrating or bool(old_contract)
        migration = None
        if compile_intent and old_contract:
            migration = {
                "actor": actor, "signature": manifest_sha256,
                "reason": "G2 场景冻结迁移重发布：保留验收契约变更链并追加 MIGRATION_REPUBLISH",
                "at": approval["approved_at"],
            }
        plan["published_plan"] = _eng().publish_plan(
            session, {**plan, "task_edges": _eng().l3_task_edges(plan["task_edges"])}, bundle=bundle,
            check_config=check_config,
            scenario_approval=approval,
            compile_intent=compile_intent,
            envelope_policy=(self.config.get("envelope_policy") or {}).get(session.project_id),
            previous_contract=old_contract if compile_intent else None,
            migration=migration, **seam_args)
        published_now = plan["published_plan"]
        _basis_final = ((published_now.get("acceptance") or {}).get("acceptance_basis")) or {}
        if isinstance(_basis_final, dict) and _basis_final.get("schema_version"):
            state["basis_schema_version"] = str(_basis_final["schema_version"])
        state["g2_reapproval_required"] = False
        for rid, entry in pending_scenario:
            adj = entry.get("adjudication") or {}
            decision_record = {
                **(entry.get("decision") or {}),
                "effective_via": "g2_scenario_refreeze",
                "g2_manifest_sha256": manifest_sha256,
                "plan_sha256_after": published_now["plan_sha256"],
                "acceptance_basis_sha256_after":
                    published_now["acceptance"]["acceptance_basis_sha256"],
                "refrozen_at": approval["approved_at"],
            }
            entry.update(
                status="APPROVED", decision=decision_record,
                approval_mode="human_adjudication",
                requires_scenario_refreeze=False,
                effective_via="g2_scenario_refreeze",
                plan_sha256_after=published_now["plan_sha256"],
                acceptance_basis_sha256_after=
                    published_now["acceptance"]["acceptance_basis_sha256"],
                g2_manifest_sha256=manifest_sha256)
            state.setdefault("scenario_refreeze_decisions", {})[rid] = deepcopy(
                decision_record)
            request = entry.get("request") if isinstance(entry.get("request"), dict) else {}
            gid = entry.get("group_id")
            grant = (state.get("dispatched") or {}).get(gid)
            if grant is not None:
                grant.update(status="REWORK_REQUESTED",
                             rework_task_ids=[request.get("task_id")],
                             criteria_change_id=rid)
                grant.pop("pending_event", None)
                state.setdefault("pending_deliveries", {}).pop(gid, None)
                self._release_group_budget_reservation(session, state, gid)
            _req_tid = request.get("task_id")
            if _req_tid and _req_tid in session.tasks:
                _rt = session.tasks[_req_tid]
                if _rt.state in (TaskStatus.RUNNING, TaskStatus.WAITING_VERIFY, TaskStatus.SUCCEEDED):
                    _rt.state = TaskStatus.FAILED
            self._emit(session, "CRITERIA_CHANGE_ADJUDICATED", payload={
                "request_id": rid, "decision": "APPROVE",
                "effective_via": "g2_scenario_refreeze",
                "actor": adj.get("actor") or decision_record.get("actor"),
                "plan_sha256": published_now["plan_sha256"],
            })
            self._send_execution_control(
                session.project_id, session.spec_version,
                action="APPROVE_CRITERIA_CHANGE",
                decided_by=adj.get("actor") or "human_director",
                reason=adj.get("reason") or "G2 场景重新冻结后生效",
                attachment={"criteria_change_decision": decision_record})
        state["pending_scenario_adjudications"] = {
            rid: rec for rid, rec in (state.get("pending_scenario_adjudications") or {}).items()
            if rid not in {e[0] for e in pending_scenario}}
        self._save_e1_e8_state(session.project_id, state)
        session.gate_decisions.append(GateDecision(
            gate_id="G2", target=session.project_id, option="approve_scenarios",
            note=note, decided_by=actor, decided_at=approval["approved_at"]))
        self.store.save_session(session)
        self._emit(session, "ACCEPTANCE_SCENARIOS_APPROVED", payload={
            "manifest_sha256": manifest_sha256, "plan_version": plan["revision_seq"], "actor": actor})
        if migrating:
            # L3 已接单旧计划：同步迁移指令，L3 校验 supersedes 链后采用
            # 新 published_plan（组/任务边不变），否则新派单与合流全被拒。
            self._send_execution_control(
                session.project_id, session.spec_version,
                action="ADOPT_PLAN_MIGRATION",
                reason="旧批次场景冻结迁移：批准当前场景，组与任务边不变",
                decided_by=actor,
                attachment={"published_plan": plan["published_plan"]})
        return session

    def _author_scenarios_for_dispatch(
        self, need: "_ScenarioAuthoringRequired", authored: Dict[str, Dict[str, Any]]
    ) -> None:
        """Author missing QA scenarios WITHOUT holding the project lock.

        Only the per-project authoring mutex is held, which serializes concurrent scenario
        authors for the same project without blocking unrelated reads/health requests. The
        project lock is re-acquired briefly to re-check current files and to persist results.
        """
        project_id = need.project_id
        with self._scenario_author_lock_for(project_id):
            with self._lock:
                still_missing: List[Dict[str, Any]] = []
                for item in need.items:
                    if item["task_id"] in authored:
                        continue
                    # Another author (or a previous pass of this call) already wrote these scenarios.
                    # L2-3: only a bundle whose meta spec_version matches the current
                    # session is fresh; stale scenarios still need re-authoring.
                    inspection = _eng().inspect_scenario_bundle(
                        need.workspace,
                        item["sys_item"],
                        need.state_events,
                        spec_version=need.spec_version,
                    )
                    if inspection["fresh"] and inspection["scenarios"]:
                        continue
                    still_missing.append(item)
                if not still_missing:
                    return
            results: List[Dict[str, Any]] = []
            author_exc: Optional[BaseException] = None
            try:
                for item in still_missing:
                    sc_errors: List[str] = []
                    try:
                        sc_specs, sc_rels = _eng().author_scenarios_for_sys(
                            need.bundle,
                            item["sys_item"],
                            need.state_events,
                            need.workspace,
                            spec_version=need.spec_version,
                            is_mock_mode=need.is_mock_mode,
                            qa_config=need.qa_cfg,
                            error_out=sc_errors,
                        )
                    except Exception as exc:
                        tid = item["task_id"]
                        failure = {
                            "group_id": item["group_id"],
                            "task_id": tid,
                            "req_id": item["req_id"],
                            "spec_version": need.spec_version,
                            "code": exc.code if isinstance(exc, OrchestratorError) else type(exc).__name__,
                            "message": exc.message if isinstance(exc, OrchestratorError) else str(exc),
                            "errors": sc_errors,
                        }
                        authored[tid] = {"failure": failure}
                        with self._lock:
                            self._emit(self._load_session(project_id), "SCENARIO_AUTHOR_FAILED",
                                       task_id=tid, payload=failure)
                        continue
                    results.append(
                        {
                            "task_id": item["task_id"],
                            "specs": sc_specs,
                            "rels": sc_rels,
                            "errors": sc_errors,
                            "reason": str(item.get("reason") or ""),
                        }
                    )
            except BaseException as exc:  # persist completed work, then propagate as before
                author_exc = exc
            finally:
                if results:
                    with self._lock:
                        session = self._load_session(project_id)
                        for res in results:
                            tid = res["task_id"]
                            task = session.tasks.get(tid)
                            if task is not None:
                                task.scenario_paths = res["rels"]
                            if res["errors"]:
                                self._emit(
                                    session,
                                    "SCENARIO_AUTHOR_FALLBACK",
                                    task_id=tid,
                                    payload={"errors": res["errors"], "fallback": "deterministic"},
                                )
                            self._emit(
                                session,
                                "SCENARIO_AUTHORED",
                                task_id=tid,
                                payload={
                                    "paths": res["rels"],
                                    "count": len(res["specs"]),
                                    "refresh_reason": res.get("reason") or "",
                                },
                            )
                            authored[tid] = res
                        self.store.save_session(session)
                        git = self.workspace_mgr.git_for(project_id)
                        c_sc, ok_sc = git.commit_all(
                            f"[{session.spec_version}] scenarios: lock independent QA scenarios before E1",
                            spec_version=session.spec_version,
                        )
                        if not ok_sc:
                            session.git_sync_pending = True
                        if c_sc:
                            session.git_commits.append(c_sc)
                        self.store.save_session(session)
            if author_exc is not None:
                raise author_exc
