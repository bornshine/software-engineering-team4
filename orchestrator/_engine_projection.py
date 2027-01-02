"""Internal mixin for ``orchestrator.engine``: Delegated git ground-truth verification, L3 completion projection, recovery, and integration QA sync mixin."""

from __future__ import annotations

from copy import deepcopy
from typing import Any, Dict, List, Optional, Tuple

from se_contracts.schemas import OrchestratorError, ProjectState, SessionState, TaskStatus

from ._engine_helpers import _eng, heal_pending_rework_tasks, is_l3_reject_total_rework


class _EngineProjectionMixin:
    """Delegated git ground-truth verification, L3 completion projection, recovery, and integration QA sync mixin."""

    def _delegation_config(self) -> Dict[str, Any]:
        return _eng().normalize_delegation_config(self.config)

    def _verify_delegated_git_ground_truth(
        self, project_id: str, receipt: Dict[str, Any], *, spec_version: Optional[str] = None,
        target_branch: Optional[str] = None
    ) -> Tuple[bool, str]:
        """Deterministic git audit of an execution-layer receipt (commit/tree/base/branch reachability)."""
        commit = str(receipt.get("git_commit_sha") or "")
        tree = str(receipt.get("git_tree_sha") or "")
        base = str(receipt.get("integration_base") or "")
        branch = target_branch or str(receipt.get("target_branch") or "main")
        if not (commit and tree and base):
            return False, "回执缺少 git_commit_sha / git_tree_sha / integration_base"
        try:
            root = self.config.get("delegated_git_root")
            if root and spec_version:
                total_root = (self.base_dir / root).resolve()
                repo = (total_root / project_id / spec_version / "repo").resolve()
                if not repo.is_relative_to(total_root):
                    return False, "执行层合流仓库路径越界"
                git = _eng().GitSandbox(repo)
            else:
                git = self.workspace_mgr.git_for(project_id)
            repo_dir = git.repo_dir
        except Exception as exc:  # pragma: no cover - defensive
            return False, f"无法定位项目 Git 沙箱: {exc}"
        if not (repo_dir / ".git").is_dir():
            return False, "项目 Git 沙箱不存在，无法核验执行层自报的合流提交"

        def run(args: List[str]) -> Tuple[bool, str]:
            try:
                ok, out = git._run_git(args)
            except Exception as exc:  # pragma: no cover - defensive
                return False, str(exc)
            return bool(ok), str(out or "").strip()

        ok, _ = run(["cat-file", "-e", f"{commit}^{{commit}}"])
        if not ok:
            return False, f"git_commit_sha 不存在于项目仓库: {commit}"
        ok, actual_tree = run(["rev-parse", f"{commit}^{{tree}}"])
        if not ok or actual_tree != tree:
            return False, "git_tree_sha 与执行层提交的真实 tree 不一致"
        ok, _ = run(["merge-base", "--is-ancestor", base, commit])
        if not ok:
            return False, "integration_base 不是执行层提交的祖先（历史被改写或基线不符）"
        target_ref = f"refs/heads/{branch}"
        ok, _ = run(["rev-parse", "--verify", target_ref])
        if not ok:
            return False, f"目标分支不存在: {branch}"
        ok, _ = run(["merge-base", "--is-ancestor", commit, target_ref])
        if not ok:
            return False, f"执行层声称合流的提交尚未进入目标分支 {branch}"
        return True, ""

    def _delegated_receipt_from_delivery(
        self,
        session: SessionState,
        group_id: str,
        group_entry: Dict[str, Any],
        dispatch_rec: Dict[str, Any],
        delivery_payload: Dict[str, Any],
        artifacts: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Validate ``merge_audit_receipt`` + evidence + git ground truth and build an E8 receipt.

        Raises OrchestratorError("ERR_EXEC_CONFLICT", ...) when the receipt is present but invalid.
        """
        raw = delivery_payload.get("merge_audit_receipt")
        evidence = delivery_payload.get("verification_evidence")
        result = _eng().validate_merge_audit_receipt(
            raw,
            group_id=group_id,
            authorization_id=str(dispatch_rec.get("authorization_id") or ""),
            revision_seq=dispatch_rec.get("revision_seq", 0),
            task_ids=list(group_entry.get("task_ids") or []),
            group_kind=str(group_entry.get("group_kind") or "production"),
            baseline=delivery_payload.get("integration_base") or delivery_payload.get("baseline"),
            manifest_sha256=delivery_payload.get("manifest_sha256"),
            candidate_id=delivery_payload.get("candidate_id"),
            verification_evidence=evidence,
            config=self.config,
        )
        if not result["valid"]:
            raise OrchestratorError(
                "ERR_EXEC_CONFLICT",
                "委托回执校验失败: " + "; ".join(result["errors"][:8]),
                {"receipt_errors": result["errors"]},
            )
        rc = result["receipt"]
        git_ok, git_err = self._verify_delegated_git_ground_truth(session.project_id, rc, spec_version=session.spec_version)
        if not git_ok:
            raise OrchestratorError("ERR_EXEC_CONFLICT", f"委托回执 Git 核验失败: {git_err}", {"git_error": git_err})
        tree_files: Dict[str, str] = {}
        for _tid, art in (artifacts or {}).items():
            if not isinstance(art, dict):
                continue
            for f in art.get("files") or []:
                if isinstance(f, dict) and isinstance(f.get("path"), str) and isinstance(f.get("sha256"), str):
                    tree_files[f["path"]] = f["sha256"]
        checks = rc["verification_summary"].get("checks") or []
        return {
            "verdict": "TECH_ACCEPTED",
            "verification_mode": "delegated_receipt",
            "self_verified": True,
            "group_id": group_id,
            "candidate_id": rc["candidate_id"],
            "package_sha256": delivery_payload.get("package_sha256"),
            "manifest_sha256": delivery_payload.get("manifest_sha256"),
            "baseline": delivery_payload.get("baseline"),
            "candidate_commit": rc["git_commit_sha"],
            "candidate_tree": rc["git_tree_sha"],
            "integration_base": rc["integration_base"],
            "target_branch": rc["target_branch"],
            "merged_by": rc["merged_by"],
            "merged_at": rc["merged_at"],
            "git_commit_sha": rc["git_commit_sha"],
            "git_tree_sha": rc["git_tree_sha"],
            "tree_files": tree_files,
            "merge_revision": delivery_payload.get("merge_revision"),
            "verification": [
                {
                    "name": c.get("name"),
                    "status": c.get("status"),
                    "evidence_ref": c.get("evidence_ref"),
                    "source": "execution_layer",
                }
                for c in checks
            ],
            "verification_summary": rc["verification_summary"],
            "merge_audit_receipt": rc,
            "evidence_sha256": rc["evidence_sha256"],
            "artifact_manifest_sha256": rc["artifact_manifest_sha256"],
            "accepted_at": _eng().utc_now_iso(),
            "release_eligible": True,
            "verification_notes": ["delegated_receipt_audited", "l2_e8_build_and_merge_skipped"],
        }

    def _git_head_and_tree(self, project_id: str) -> Tuple[Optional[str], Optional[str], Optional[str], bool]:
        git = self.workspace_mgr.git_for(project_id)
        if not (git.repo_dir / ".git").is_dir():
            return None, None, None, False
        ok_b, branch = git._run_git(["symbolic-ref", "--short", "HEAD"])
        ok_h, head = git._run_git(["rev-parse", "HEAD"])
        ok_t, tree = git._run_git(["rev-parse", "HEAD^{tree}"])
        ok_s, status_out = git._run_git(["status", "--porcelain", "--untracked-files=all"])
        return (
            branch.strip() if ok_b else None,
            head.strip() if ok_h else None,
            tree.strip() if ok_t else None,
            bool(ok_s and not status_out.strip()),
        )

    def _settle_released_projection_groups(
        self,
        project_id: str,
        session: SessionState,
        state: Dict[str, Any],
        snap_groups: Optional[Dict[str, Any]],
        target: ProjectState,
        now_iso: str,
    ) -> bool:
        """Settle valid pending L3 deliveries once L2 projects authoritative completion.

        When L3 has already reached ``AWAITING_TOTAL_ACCEPTANCE``/``RELEASED``
        and its ``qa_final_report`` + ``release_receipt`` passed L2 validation,
        any group whose L3 delivery is ``MILESTONE_ACTIVE`` and whose pending
        E8 delivery is a valid ``_activation_settleable_pending`` (e.g. the
        last ``TG-INTEG-RUNTIME`` group) is projected to ``MILESTONE_ACTIVE``
        and its stale ``activation_pending_e8_settlement`` marker removed.

        Non-authoritative states never call this helper, so real unsettled
        deliveries outside completion still escalate/report as before.
        """
        if target not in (ProjectState.AWAITING_RELEASE, ProjectState.RELEASED):
            return False
        if not isinstance(snap_groups, dict) or not snap_groups:
            return False
        dispatched = state.get("dispatched") if isinstance(state.get("dispatched"), dict) else {}
        pending_map = (
            state.get("pending_deliveries")
            if isinstance(state.get("pending_deliveries"), dict)
            else {}
        )
        issues = state.get("l3_projection_issues") if isinstance(state.get("l3_projection_issues"), dict) else {}
        changed = False
        settled: List[str] = []
        tasks_map = getattr(session, "tasks", None)
        tasks_map = tasks_map if isinstance(tasks_map, dict) else {}
        for raw_gid, group in snap_groups.items():
            gid = str(raw_gid)
            if not isinstance(group, dict):
                continue
            grant = dispatched.get(gid)
            if not isinstance(grant, dict):
                continue
            delivery = group.get("delivery") if isinstance(group.get("delivery"), dict) else {}
            if str(delivery.get("status") or "") != "MILESTONE_ACTIVE":
                continue
            current_issue = issues.get(gid)
            if isinstance(current_issue, dict) and str(current_issue.get("reason") or "") not in (
                "", "activation_pending_e8_settlement",
            ):
                # Never erase a real drift/rework projection issue here.
                continue
            if not self._activation_settleable_pending(gid, grant, group, state):
                continue
            if str(grant.get("status") or "") != "MILESTONE_ACTIVE":
                grant["status"] = "MILESTONE_ACTIVE"
                grant["activated_at"] = now_iso
                grant["approved_by"] = "l3_authoritative_completion"
                grant["audit_id"] = f"milestone-{gid}-{now_iso}"
                grant["activation_projection"] = {
                    "source": "l3_authoritative_release",
                    "package_sha256": delivery.get("package_sha256"),
                    "projected_at": now_iso,
                }
                changed = True
            pending_rec = pending_map.get(gid) if isinstance(pending_map.get(gid), dict) else {}
            pending_payload = pending_rec.get("delivery_payload") if isinstance(pending_rec, dict) else {}
            merge_receipt = (
                pending_payload.get("merge_audit_receipt")
                if isinstance(pending_payload, dict)
                else None
            )
            if not isinstance(merge_receipt, dict) and isinstance(
                delivery.get("merge_audit_receipt"), dict
            ):
                merge_receipt = delivery.get("merge_audit_receipt")
            merged_commit = str(
                (merge_receipt or {}).get("git_commit_sha")
                or (merge_receipt or {}).get("candidate_commit")
                or delivery.get("candidate_commit")
                or ""
            )
            group_entry = ((state.get("plan") or {}).get("groups") or {}).get(gid) or {}
            for raw_tid in group_entry.get("task_ids") or []:
                task = tasks_map.get(str(raw_tid))
                if task is None:
                    continue
                if getattr(task, "state", None) != TaskStatus.SUCCEEDED:
                    task.state = TaskStatus.SUCCEEDED
                    changed = True
                if getattr(task, "decision_kind", None) is not None:
                    task.decision_kind = None
                    changed = True
                if merged_commit and getattr(task, "last_commit", None) != merged_commit:
                    task.last_commit = merged_commit
                    changed = True
            try:
                self._release_group_budget_reservation(session, state, gid)
            except Exception as exc:  # pragma: no cover - defensive projection cleanup
                _eng().logger.warning(
                    "结算已发布组预算预留失败 [group=%s]: %s", gid, exc
                )
            if pending_map.pop(gid, None) is not None:
                changed = True
            if self._resolve_projection_escalations_locked(session, state, gid, now_iso):
                changed = True
            settled.append(gid)
        if settled:
            if isinstance(state.get("l3_projection_issues"), dict):
                for gid in settled:
                    if state["l3_projection_issues"].pop(gid, None) is not None:
                        changed = True
            pending_settlement = state.get("projection_pending_settlement")
            if isinstance(pending_settlement, dict):
                for gid in settled:
                    for key in [
                        k for k in pending_settlement if str(k).startswith(f"{gid}:")
                    ]:
                        pending_settlement.pop(key, None)
                        changed = True
                if not pending_settlement:
                    state.pop("projection_pending_settlement", None)
        return changed

    def _project_l3_completion(
        self, project_id: str, session: SessionState, state: Dict[str, Any],
        integration: Dict[str, Any], qa: Optional[Dict[str, Any]],
        summary: Dict[str, Any], now_iso: str,
        snap_groups: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """把 L3 完成态投影回 L2（只读投影 + 报告引用，L3 报告为完成权威）。"""
        integ_state = str(integration.get("state") or "")
        target = (ProjectState.RELEASED if integ_state == "RELEASED"
                  else ProjectState.AWAITING_RELEASE)
        delivery = integration.get("final_delivery") \
            if isinstance(integration.get("final_delivery"), dict) else {}
        full_report = delivery.get("qa_final_report") \
            if isinstance(delivery.get("qa_final_report"), dict) else {}
        qa = qa or {}
        head_commit = qa.get("head_commit") or full_report.get("head_commit") \
            or integration.get("head_commit")
        head_tree = qa.get("head_tree") or full_report.get("head_tree") \
            or integration.get("head_tree")
        evidence = full_report.get("acceptance_evidence") \
            if isinstance(full_report.get("acceptance_evidence"), dict) else {}
        acceptance_evidence = {
            "plan_sha256": qa.get("plan_sha256") or full_report.get("plan_sha256")
                           or evidence.get("plan_sha256"),
            "acceptance_basis_sha256": qa.get("acceptance_basis_sha256")
                or full_report.get("acceptance_basis_sha256")
                or evidence.get("acceptance_basis_sha256"),
            "check_config_sha256": qa.get("check_config_sha256")
                or evidence.get("check_config_sha256"),
            "check_version": qa.get("check_version") or full_report.get("check_version")
                             or evidence.get("check_version"),
            "legacy_plan": evidence.get("legacy_plan"),
        }
        local_evidence = _eng().published_acceptance_evidence(
            ((state.get("plan") or {}).get("published_plan")))
        if local_evidence:
            acceptance_evidence["local_plan_sha256"] = local_evidence.get("plan_sha256")
            acceptance_evidence["local_acceptance_basis_sha256"] = \
                local_evidence.get("acceptance_basis_sha256")
            acceptance_evidence["acceptance_basis_matches_local_plan"] = bool(
                acceptance_evidence["acceptance_basis_sha256"]
                and acceptance_evidence["acceptance_basis_sha256"]
                == local_evidence.get("acceptance_basis_sha256"))
        dedup = _eng().stable_json_sha256({
            "state": integ_state, "head_commit": head_commit, "head_tree": head_tree,
            "verified_at": qa.get("verified_at") or full_report.get("verified_at"),
            "rework_generation": qa.get("rework_generation")
                                 if qa.get("rework_generation") is not None
                                 else full_report.get("rework_generation"),
            "release_tag": delivery.get("release_tag"),
            "acceptance_basis_sha256": acceptance_evidence["acceptance_basis_sha256"],
        })
        previous = state.get("l3_completion") \
            if isinstance(state.get("l3_completion"), dict) else {}
        if previous.get("dedup") == dedup and session.project_state == target:
            settle_changed = self._settle_released_projection_groups(
                project_id, session, state, snap_groups, target, now_iso
            )
            if settle_changed:
                self._save_e1_e8_state(project_id, state)
                self.store.save_session(session)
            state["l3_integration"] = {**summary, "qa_final_passed": True,
                                       "completion_projected": True}
            return {"changed": False, "failed": False, "completed": True,
                    "state": integ_state, "qa_final_passed": True,
                    "project_state": session.project_state.value, "dedup": dedup}
        eligible = (ProjectState.RUNNING, ProjectState.PAUSED, ProjectState.QA_FAILED,
                    ProjectState.AWAITING_RELEASE, ProjectState.RELEASED)
        ignored_reason = None
        if session.project_state not in eligible:
            # 人工终态/增量中（BLOCKED/APPLYING_DELTA 等）：只记录投影不抢状态。
            ignored_reason = "l2_state_" + session.project_state.value
        elif session.project_state == ProjectState.RELEASED and target != ProjectState.RELEASED:
            ignored_reason = "l2_already_released"
        if ignored_reason:
            return {"changed": False, "state": integ_state, "ignored_reason": ignored_reason,
                    "project_state": session.project_state.value}
        # A0b-1 (v2.4 R4-4 & R5-5): mandatory L2 local independent re-run of HARD
        # replay_scenario seams before projecting RELEASED when seam checkpoints exist.
        local_pub = (state.get("plan") or {}).get("published_plan") or {}
        local_basis = ((local_pub.get("acceptance") or {}).get("acceptance_basis") or {})
        has_local_seams = bool(local_pub.get("seam_checkpoints") or local_basis.get("seam_checkpoints") or local_basis.get("seam_contract"))
        if target == ProjectState.RELEASED and has_local_seams:
            l3_receipts = (integration.get("seam_receipts") or delivery.get("seam_receipts")
                           or qa.get("seam_receipts") or full_report.get("seam_receipts") or [])
            harness = getattr(getattr(session, "tech_profile", None), "runtime_harness", None) or {}
            rerun_ok, rerun_err_code, rerun_detail = _eng().l2_independent_rerun_hard_replay_seams(
                project_id=project_id,
                spec_version=session.spec_version,
                delivery={**delivery, "head_tree": head_tree or delivery.get("head_tree")},
                published_plan=local_pub,
                l3_seam_receipts=l3_receipts,
                session=session,
                bundle=self._get_bundle(session),
                replay_cmd=str(harness.get("scenario_replay") or "").strip() or None,
                blob_store=getattr(self.channel, "blob_store", None),
            )
            if not rerun_ok:
                state["l2_seam_rerun_disagreement"] = {
                    "at": now_iso,
                    "error_code": rerun_err_code,
                    "detail": rerun_detail,
                }
                self._emit(session, "L2_SEAM_RERUN_DISAGREEMENT", payload={
                    "error_code": rerun_err_code,
                    "detail": rerun_detail,
                })
                self._save_e1_e8_state(project_id, state)
                return {
                    "changed": False,
                    "failed": True,
                    "rejected": True,
                    "error_code": rerun_err_code,
                    "detail": rerun_detail,
                    "project_state": session.project_state.value,
                }
            state["l2_seam_rerun_passed"] = {
                "at": now_iso,
                "checked_checkpoints": rerun_detail.get("checked_checkpoints") or [],
            }
        report_payload = {
            **full_report,
            "schema_version": full_report.get("schema_version") or qa.get("schema_version"),
            "project_id": project_id,
            "spec_version": session.spec_version,
            "head_commit": head_commit,
            "head_tree": head_tree,
            "passed": True,
            "release_eligible": qa.get("release_eligible",
                                       full_report.get("release_eligible")),
            "verification_mode": qa.get("verification_mode")
                                 or full_report.get("verification_mode"),
            "blocking_reasons": list(qa.get("blocking_reasons")
                                     or full_report.get("blocking_reasons") or []),
            "release_blockers": list(qa.get("release_blockers")
                                     or full_report.get("release_blockers") or []),
            "verified_at": qa.get("verified_at") or full_report.get("verified_at"),
            "source": "l3_execution_snapshot",
            "integration_state": integ_state,
            "release_tag": delivery.get("release_tag"),
            "acceptance_evidence": acceptance_evidence,
            "acceptance_basis_sha256": acceptance_evidence["acceptance_basis_sha256"],
            "plan_sha256": acceptance_evidence["plan_sha256"],
        }
        report_ref = self.store.write_evidence_json(
            project_id, "QA_FINAL_REPORT",
            f"qa_final_{session.spec_version}_{dedup[:12]}.json", report_payload)
        projection: Dict[str, Any] = {
            "passed": True,
            "completed": True,
            "source": "l3_execution_snapshot",
            "integration_state": integ_state,
            "project_state": target.value,
            "report_ref": report_ref,
            "head_commit": head_commit,
            "head_tree": head_tree,
            "verified_at": report_payload["verified_at"],
            "rework_generation": qa.get("rework_generation")
                                 if qa.get("rework_generation") is not None
                                 else full_report.get("rework_generation"),
            "release_tag": delivery.get("release_tag"),
            "acceptance_evidence": acceptance_evidence,
            "acceptance_basis_sha256": acceptance_evidence["acceptance_basis_sha256"],
            "plan_sha256": acceptance_evidence["plan_sha256"],
            "dedup": dedup,
            "synced_at": now_iso,
        }
        if previous and previous.get("dedup") != dedup:
            state.setdefault("l3_completion_history", []).append(previous)
        state["l3_completion"] = projection
        state["qa_final"] = {**projection, "blocking_reasons": []}
        state["l3_integration"] = {**summary, "qa_final_passed": True,
                                   "completion_projected": True,
                                   "l3_completion": projection}
        state.pop("qa_final_failure", None)
        # 状态链逐级走 FSM：PAUSED->RUNNING->AWAITING_RELEASE->RELEASED。
        chain = []
        if session.project_state == ProjectState.PAUSED:
            chain.append(ProjectState.RUNNING)
        if target in (ProjectState.AWAITING_RELEASE, ProjectState.RELEASED) \
                and session.project_state != ProjectState.AWAITING_RELEASE \
                and session.project_state != ProjectState.RELEASED:
            chain.append(ProjectState.AWAITING_RELEASE)
        if target == ProjectState.RELEASED \
                and session.project_state != ProjectState.RELEASED:
            chain.append(ProjectState.RELEASED)
        for step in chain:
            session.project_state = _eng().transition_project_state(session.project_state, step)
        qa_task = session.tasks.get("QA-FINAL")
        if qa_task is not None:
            qa_task.state = TaskStatus.SUCCEEDED
            if head_commit:
                qa_task.last_commit = head_commit
        session.qa_final_report_ref = report_ref
        self._settle_released_projection_groups(
            project_id, session, state, snap_groups, target, now_iso
        )
        self.store.save_session(session)
        self._save_e1_e8_state(project_id, state)
        self._emit(session, "QA_FINAL_PASSED", task_id="QA-FINAL", payload={
            "passed": True, "source": "l3_execution_snapshot",
            "integration_state": integ_state,
            "project_state": session.project_state.value,
            "report_ref": report_ref, "head_commit": head_commit,
            "acceptance_basis_sha256": acceptance_evidence["acceptance_basis_sha256"],
            "plan_sha256": acceptance_evidence["plan_sha256"],
        })
        self._emit(session, "PROJECT_STATE_CHANGED", payload={
            "project_state": session.project_state.value,
            "reason": "l3_qa_final_passed" if target == ProjectState.AWAITING_RELEASE
                      else "l3_released",
            "source": "l3_execution_snapshot",
        })
        return {"changed": True, "failed": False, "completed": True,
                "state": integ_state, "qa_final_passed": True,
                "project_state": session.project_state.value,
                "report_ref": report_ref, "dedup": dedup}

    @staticmethod
    def _projection_artifacts_digest(group):
        items = group.get("items") if isinstance(group.get("items"), dict) else {}
        snapshot = {}
        for tid, item in sorted(items.items()):
            versions = item.get("versions") if isinstance(item, dict) else None
            last = versions[-1] if isinstance(versions, list) and versions else {}
            snapshot[tid] = (last or {}).get("sha256") if isinstance(last, dict) else None
        return _eng().stable_json_sha256(snapshot), set(items)

    def _projection_receipt_verified(self, gid, grant, snap_group, state):
        """Validate an upstream receipt with existing receipt audit; return (changed, valid, digest)."""
        delivery = snap_group.get("delivery") if isinstance(snap_group.get("delivery"), dict) else {}
        receipt = snap_group.get("upstream_receipt") or delivery.get("merge_audit_receipt")
        evidence = (snap_group.get("upstream_receipt_evidence")
                    or delivery.get("verification_evidence"))
        if not isinstance(receipt, dict):
            return False, False, None
        baseline = (
            snap_group.get("integration_base")
            or delivery.get("integration_base")
            or delivery.get("baseline")
            or snap_group.get("baseline")
        )
        manifest_sha256 = snap_group.get("manifest_sha256") or delivery.get("manifest_sha256")
        candidate_id = snap_group.get("candidate_id") or delivery.get("candidate_id")
        try:
            audit = _eng().validate_merge_audit_receipt(
                receipt,
                group_id=gid,
                authorization_id=str(receipt.get("authorization_id") or grant.get("authorization_id") or ""),
                revision_seq=grant.get("revision_seq", receipt.get("revision_seq")),
                task_ids=receipt.get("task_ids") or grant.get("task_ids") or [],
                group_kind=str(grant.get("group_kind") or "production"),
                baseline=baseline,
                manifest_sha256=manifest_sha256,
                candidate_id=candidate_id,
                verification_evidence=evidence,
                config=self.config,
            )
        except Exception:
            return False, False, None
        if not audit.get("valid"):
            return False, False, None
        digest = _eng().stable_json_sha256(audit["receipt"])
        previous = (state.get("l3_projection_receipts") or {}).get(gid)
        return digest != previous, True, digest

    @staticmethod
    def _rework_receipt_valid_for_plan(group, grant, local):
        """Whether the group's release_rework_receipt is strictly bound to the current L2 plan."""
        receipt = group.get("release_rework_receipt") if isinstance(group, dict) else None
        if not isinstance(receipt, dict) or not receipt:
            return False
        binding = grant.get("acceptance_binding") if isinstance(grant, dict) else None
        binding = binding if isinstance(binding, dict) else {}
        plan_sha = binding.get("plan_sha256") or (local or {}).get("plan_sha256")
        basis_sha = binding.get("acceptance_basis_sha256") or (local or {}).get("acceptance_basis_sha256")
        if not plan_sha or not basis_sha:
            return False
        if receipt.get("plan_sha256") != plan_sha or receipt.get("acceptance_basis_sha256") != basis_sha:
            return False
        if not str(receipt.get("rework_id") or "").strip():
            return False
        if type(receipt.get("rework_generation")) is not int:
            return False
        return True

    def _activation_settleable_pending(self, gid, grant, snap_group, state) -> bool:
        """Whether a MILESTONE_ACTIVE L3 delivery is an un-settled E8 pending delivery.

        Only a matching, audited ``merge_audit_receipt`` bound to the current
        grant/task scope counts as the transient
        ``activation_pending_e8_settlement`` state. Missing pending data,
        invalid receipts, package/scope/authorization drift all return False so
        the caller still raises a real human escalation.
        """
        pending_map = state.get("pending_deliveries")
        pending = pending_map.get(gid) if isinstance(pending_map, dict) else None
        if not isinstance(pending, dict):
            return False
        payload = pending.get("delivery_payload")
        if not isinstance(payload, dict):
            return False
        receipt = payload.get("merge_audit_receipt")
        if not isinstance(receipt, dict):
            return False
        if str(payload.get("group_id") or "") != str(gid):
            return False
        expected_auth = str(grant.get("authorization_id") or "")
        observed_auth = str(payload.get("authorization_id") or receipt.get("authorization_id") or "")
        if expected_auth and observed_auth and observed_auth != expected_auth:
            return False
        delivery = snap_group.get("delivery") if isinstance(snap_group.get("delivery"), dict) else {}
        snap_pkg = str(delivery.get("package_sha256") or "")
        pending_pkg = str(payload.get("package_sha256") or receipt.get("package_sha256") or "")
        if snap_pkg and pending_pkg and snap_pkg != pending_pkg:
            return False
        if not snap_pkg and not pending_pkg:
            return False
        try:
            _, task_ids = self._projection_artifacts_digest(snap_group)
        except Exception:
            return False
        expected_tasks = {str(t) for t in (grant.get("task_ids") or receipt.get("task_ids") or [])}
        if not expected_tasks or set(task_ids) != expected_tasks:
            return False
        snap_receipt = delivery.get("merge_audit_receipt")
        if isinstance(snap_receipt, dict):
            for field in ("candidate_id", "git_commit_sha", "git_tree_sha", "evidence_sha256"):
                if snap_receipt.get(field) and receipt.get(field) and snap_receipt[field] != receipt[field]:
                    return False
        try:
            audit = _eng().validate_merge_audit_receipt(
                receipt,
                group_id=str(gid),
                authorization_id=str(payload.get("authorization_id") or receipt.get("authorization_id") or expected_auth),
                revision_seq=payload.get("revision_seq", receipt.get("revision_seq")),
                task_ids=sorted(expected_tasks),
                group_kind=str(grant.get("group_kind") or "production"),
                baseline=payload.get("integration_base") or payload.get("baseline"),
                manifest_sha256=payload.get("manifest_sha256"),
                candidate_id=payload.get("candidate_id"),
                verification_evidence=payload.get("verification_evidence"),
                config=self.config,
            )
        except Exception:
            return False
        return bool(isinstance(audit, dict) and audit.get("valid"))

    def _resolve_projection_escalations_locked(
        self, session, state, group_id: str, now_iso: str
    ) -> bool:
        """Mark projection escalations resolved once a group is truly MILESTONE_ACTIVE."""
        changed = False

        def _resolve_container(container: Any) -> None:
            nonlocal changed
            if not isinstance(container, dict):
                return
            for key, rec in list(container.items()):
                if not isinstance(rec, dict):
                    continue
                key_matches = str(key).startswith(f"{group_id}:")
                rec_matches = str(rec.get("group_id") or "") == group_id
                if not (key_matches or rec_matches):
                    continue
                if rec.get("resolved_at") and rec.get("human_required") is False:
                    continue
                rec["human_required"] = False
                rec["resolved_at"] = now_iso
                rec["resolved_by"] = "e8_milestone_active"
                rec["action"] = "resolved"
                changed = True

        _resolve_container(state.get("projection_escalations"))
        grant = (state.get("dispatched") or {}).get(group_id)
        if isinstance(grant, dict):
            _resolve_container(grant.get("projection_escalations"))
        attempts = state.get("projection_recovery_attempts")
        if isinstance(attempts, dict):
            for key in list(attempts):
                if str(key).startswith(f"{group_id}:"):
                    attempts.pop(key, None)
                    changed = True
        pending_settlement = state.get("projection_pending_settlement")
        if isinstance(pending_settlement, dict):
            for key in list(pending_settlement):
                if str(key).startswith(f"{group_id}:"):
                    pending_settlement.pop(key, None)
                    changed = True
        return changed

    def _recover_l3_projection_issues(self, session, state, issues, snap_groups, snap, now_iso):
        """检测→告警→限次自动恢复→审计；越界或超限升级人工。"""
        result = {"changed": False, "audit": [], "redispatch_groups": []}
        alerts = state.setdefault("l3_projection_alerts", {})
        baselines = state.setdefault("l3_projection_baselines", {})
        attempts = state.setdefault("projection_recovery_attempts", {})
        escalations = state.setdefault("projection_escalations", {})
        audit_log = state.setdefault("projection_recovery_audit", [])
        receipts = state.setdefault("l3_projection_receipts", {})
        for gid, issue in sorted((issues or {}).items()):
            reason = str(issue.get("reason") or "")
            key = f"{gid}:{reason}"
            if reason == "activation_pending_e8_settlement":
                # L3 已完成合流但 L2 尚未 settle 的瞬态：仅登记待结算状态，
                # 不告警、不升级人工。真正卡死由缺失/非法 pending 或 scope
                # 越界在 activation_not_projected 分支继续升级。
                pending_settlement = state.setdefault("projection_pending_settlement", {})
                marker = issue.get("package_sha256")
                if (pending_settlement.get(key) or {}).get("package_sha256") != marker:
                    pending_settlement[key] = {
                        "group_id": gid, "reason": reason,
                        "package_sha256": marker, "detected_at": now_iso,
                    }
                    result["changed"] = True
                continue
            alert_marker = _eng().stable_json_sha256(issue)
            if (alerts.get(key) or {}).get("marker") != alert_marker:
                alerts[key] = {"group_id": gid, "reason": reason, "marker": alert_marker,
                               "at": now_iso, "issue": deepcopy(issue)}
                result["changed"] = True
                try:
                    self._emit(session, "L3_PROJECTION_ISSUE_DETECTED", payload={
                        "group_id": gid, "issue": deepcopy(issue), "key": key})
                except Exception as exc:
                    _eng().logger.warning("Failed to emit L3_PROJECTION_ISSUE_DETECTED [group=%s]: %s", gid, exc)
            grant = (state.get("dispatched") or {}).get(gid)
            snap_group = snap_groups.get(gid) if isinstance(snap_groups, dict) else None
            if not isinstance(grant, dict):
                continue
            if reason == "rework_authorization_required":
                grant_status = str(grant.get("status") or "")
                raw_receipt = (
                    snap_group.get("release_rework_receipt")
                    if isinstance(snap_group, dict)
                    else None
                )
                receipt = raw_receipt if isinstance(raw_receipt, dict) else {}
                rework_pending = (
                    grant_status == "REWORK_REQUESTED"
                    or is_l3_reject_total_rework(grant)
                )
                snapshot_rework = isinstance(snap_group, dict) and bool(
                    receipt or snap_group.get("rework_scope")
                )
                if rework_pending or snapshot_rework:
                    # Legal pending rework re-authorization state: never fall
                    # through to the generic unhandled_projection_issue branch.
                    # Clear any stale human escalation left by the old buggy
                    # path (including an old authorization_drift escalation from
                    # a failed re-dispatch) so already-stuck projects self-heal.
                    _local_pub = (state.get("plan") or {}).get("published_plan")
                    _local_ev = (
                        _eng().published_acceptance_evidence(_local_pub) or {}
                        if _local_pub else {}
                    )
                    receipt_ok = bool(receipt) and self._rework_receipt_valid_for_plan(
                        snap_group, grant, _local_ev)
                    for _container in (escalations, grant.get("projection_escalations")):
                        if not isinstance(_container, dict):
                            continue
                        for _ek in list(_container):
                            _stale = _container.get(_ek)
                            _same_group = str(_ek).startswith(f"{gid}:") or (
                                isinstance(_stale, dict)
                                and str(_stale.get("group_id") or "") == gid
                            )
                            if not _same_group:
                                continue
                            _reason_part = str(_ek).split(":", 1)[-1]
                            _drift_key = _reason_part in {
                                "authorization_drift", "upstream_receipt_drift"}
                            if not (
                                _ek == key
                                or _reason_part == "rework_authorization_required"
                                or (_drift_key and (receipt_ok or not receipt))
                            ):
                                continue
                            if (isinstance(_stale, dict) and _stale.get("human_required")
                                    and not _stale.get("resolved_at")):
                                _stale["human_required"] = False
                                _stale["resolved_at"] = now_iso
                                _stale["resolved_by"] = "rework_authorization_redispatch"
                                _stale["action"] = "resolved"
                                result["changed"] = True
                    # Item 29: a group already DISPATCHED / DELIVERED /
                    # MILESTONE_ACTIVE in L2 can stay skipped forever when L3
                    # still holds a release_rework_receipt locking that old
                    # authorization_id (integration.state may already have
                    # moved to COLLECTING after a sibling rework merged).
                    # Detect the stale lock from L3's snapshot and re-open the
                    # group as REWORK_REQUESTED so dispatch issues a brand new
                    # authorization_id.  Never gated on integration.state.
                    receipt_gen = receipt.get("rework_generation")
                    receipt_auth = str(receipt.get("authorization_id") or "")
                    grant_auth = str(grant.get("authorization_id") or "")
                    accepted_auth = str(grant.get("accepted_authorization_id") or "")
                    synced_gen = grant.get("rework_synced_generation")
                    auth_matches = bool(receipt_auth) and receipt_auth in {
                        grant_auth, accepted_auth}
                    stale_lock = bool(receipt) and (
                        auth_matches
                        or (grant_status == "DISPATCH_REJECTED" and receipt_ok)
                        or (
                            type(receipt_gen) is int
                            and (not isinstance(synced_gen, int)
                                 or synced_gen < receipt_gen)
                        )
                    )
                    group_tids = [
                        str(t) for t in (grant.get("task_ids") or []) if str(t)
                    ]
                    receipt_tids = sorted({
                        str(t) for t in (receipt.get("task_ids") or []) if str(t)
                    })
                    if receipt_tids:
                        rework_tids = list(receipt_tids)
                    else:
                        group_tid_set = set(group_tids)
                        blockers = (
                            [str(b) for b in (snap_group.get("blockers") or []) if str(b)]
                            if isinstance(snap_group, dict) else []
                        )
                        scope_ids: List[str] = []
                        if (isinstance(snap_group, dict)
                                and isinstance(snap_group.get("rework_scope"), dict)):
                            scope_ids = [
                                str(t)
                                for t in (snap_group["rework_scope"].get("task_ids") or [])
                                if str(t)
                            ]
                        rework_tids = [
                            t for t in blockers
                            if t in group_tid_set
                            and (not scope_ids or t in set(scope_ids))
                        ]
                        if not rework_tids:
                            rework_tids = [
                                str(t) for t in (grant.get("rework_task_ids") or [])
                                if str(t)
                            ]
                        if not rework_tids:
                            rework_tids = [
                                str(t)
                                for t in ((grant.get("rework") or {}).get("task_ids") or [])
                                if str(t)
                            ]
                        if not rework_tids:
                            rework_tids = list(group_tids)
                    integration_state = str(
                        ((snap or {}).get("integration") or {}).get("state") or ""
                    )
                    convert = stale_lock and grant_status in (
                        "DISPATCHED", "DELIVERED", "MILESTONE_ACTIVE", "TECH_ACCEPTED",
                        "DISPATCH_REJECTED",
                    )
                    refresh = rework_pending and stale_lock and bool(receipt)
                    session_dirty = False
                    if convert:
                        # Release any unsettled old reservation before the
                        # re-dispatch reserves a fresh slice (no double-charge).
                        self._release_group_budget_reservation(session, state, gid)
                        grant["status"] = "REWORK_REQUESTED"
                        grant["rework_task_ids"] = list(rework_tids)
                        grant["rework"] = {
                            "source": "l3_reject_total",
                            "integration_state": integration_state,
                            "rework_generation": (
                                receipt_gen if type(receipt_gen) is int else None
                            ),
                            "release_rework_id": receipt.get("rework_id"),
                            "task_ids": list(rework_tids),
                            "previous_status": grant_status,
                            "synced_at": now_iso,
                            **({"previous_authorization_id": receipt_auth}
                               if receipt_auth else {}),
                        }
                        if receipt_auth:
                            grant["accepted_authorization_id"] = receipt_auth
                            grant["rework_previous_authorization_id"] = receipt_auth
                            if grant_status == "DISPATCH_REJECTED":
                                # The rejected authorization never landed at L3;
                                # the effective L3 grant is still the receipt's.
                                grant["authorization_id"] = receipt_auth
                        if type(receipt_gen) is int:
                            grant["rework_synced_generation"] = receipt_gen
                        grant.pop("pending_event", None)
                        state.setdefault("pending_deliveries", {}).pop(gid, None)
                        result["changed"] = True
                        session_dirty = True
                        try:
                            self._emit(session, "GROUP_REWORK_SYNCED", payload={
                                "group_id": gid,
                                "task_ids": list(rework_tids),
                                "previous_status": grant_status,
                                "integration_state": integration_state,
                                "rework_generation": (
                                    receipt_gen if type(receipt_gen) is int else None
                                ),
                                "source": "l3_reject_total",
                            })
                        except Exception as exc:
                            _eng().logger.warning(
                                "Failed to emit GROUP_REWORK_SYNCED [group=%s]: %s",
                                gid, exc)
                    elif refresh:
                        # Already REWORK_REQUESTED but the grant metadata does
                        # not yet mirror L3's release_rework_receipt: refresh it
                        # so the new E1 rework_directive validates on L3.
                        rework = (
                            grant.get("rework")
                            if isinstance(grant.get("rework"), dict) else {}
                        )
                        self._release_group_budget_reservation(session, state, gid)
                        grant["rework"] = {
                            **rework,
                            "source": "l3_reject_total",
                            "integration_state": (
                                rework.get("integration_state") or integration_state
                            ),
                            "rework_generation": (
                                receipt_gen if type(receipt_gen) is int
                                else rework.get("rework_generation")
                            ),
                            "release_rework_id": (
                                receipt.get("rework_id")
                                or rework.get("release_rework_id")
                            ),
                            "task_ids": list(rework_tids),
                            **({"previous_authorization_id": receipt_auth}
                               if receipt_auth else {}),
                        }
                        grant["rework_task_ids"] = list(rework_tids)
                        if receipt_auth:
                            grant["accepted_authorization_id"] = receipt_auth
                            grant["rework_previous_authorization_id"] = receipt_auth
                        if type(receipt_gen) is int:
                            grant["rework_synced_generation"] = receipt_gen
                        grant.pop("pending_event", None)
                        result["changed"] = True
                        session_dirty = True
                    if rework_pending or convert:
                        healed = heal_pending_rework_tasks(
                            session, state.get("dispatched") or {}, [gid])
                        if healed:
                            session_dirty = True
                            result["changed"] = True
                        if session_dirty:
                            self.store.save_session(session)
                        if gid not in result["redispatch_groups"]:
                            result["redispatch_groups"].append(gid)
                        recovery_map = grant.get("projection_recovery")
                        if not isinstance(recovery_map, dict):
                            recovery_map = {}
                            grant["projection_recovery"] = recovery_map
                        _prior = recovery_map.get(key)
                        if not (isinstance(_prior, dict)
                                and _prior.get("action") == "accept_rework_authorization_pending"):
                            record = {
                                "group_id": gid, "reason": reason,
                                "attempt": int(attempts.get(key, 0)) + 1,
                                "action": "accept_rework_authorization_pending",
                                "actor": "system_auto_recovery",
                                "at": now_iso,
                                "before": deepcopy(issue),
                                "after": {
                                    "status": grant.get("status"),
                                    "rework_generation": (
                                        receipt_gen if type(receipt_gen) is int else None
                                    ),
                                    "rework_task_ids": list(
                                        grant.get("rework_task_ids") or []),
                                },
                                "issue_key": key,
                            }
                            recovery_map[key] = {
                                "action": record["action"],
                                "at": now_iso,
                                "actor": record["actor"],
                            }
                            audit_log.append(record)
                            result["audit"].append(record)
                            result["changed"] = True
                            try:
                                self._emit(
                                    session, "L3_PROJECTION_AUTO_RECOVERED", payload=record)
                            except Exception as exc:
                                _eng().logger.warning(
                                    "Failed to emit L3_PROJECTION_AUTO_RECOVERED "
                                    "[group=%s]: %s", gid, exc)
                    continue
            if not isinstance(snap_group, dict):
                continue
            existing_escalation = (grant.get("projection_escalations") or {}).get(key)
            if (isinstance(existing_escalation, dict)
                    and existing_escalation.get("human_required")
                    and not existing_escalation.get("resolved_at")):
                continue
            count = int(attempts.get(key, 0))
            if count >= self.PROJECTION_RECOVERY_LIMIT:
                escalations[key] = {
                    "group_id": gid, "reason": reason, "attempts": count,
                    "escalated_at": now_iso, "human_required": True,
                    "action": "suspended_pending_human",
                }
                grant.setdefault("projection_escalations", {})[key] = deepcopy(escalations[key])
                result["changed"] = True
                try:
                    self._emit(session, "L3_PROJECTION_ESCALATED", payload=escalations[key])
                except Exception as exc:
                    _eng().logger.warning("Failed to emit L3_PROJECTION_ESCALATED [group=%s]: %s", gid, exc)
                continue
            artifacts_digest, task_ids = self._projection_artifacts_digest(snap_group)
            baseline = baselines.get(gid)
            if baseline is None:
                baselines[gid] = {"artifacts_sha256": artifacts_digest,
                                  "task_ids": sorted(task_ids), "recorded_at": now_iso}
                artifacts_unchanged = not (snap_group.get("delivery") or {})
                result["changed"] = True
            else:
                artifacts_unchanged = baseline.get("artifacts_sha256") == artifacts_digest
            expected_tasks = {str(t) for t in (grant.get("task_ids") or [])}
            scope_unchanged = bool(expected_tasks) and set(task_ids) == expected_tasks
            action = None
            before = deepcopy(issue)
            escalated_reason = None
            if reason == "activation_not_projected":
                delivery = snap_group.get("delivery") or {}
                receipt = grant.get("receipt") if isinstance(grant.get("receipt"), dict) else {}
                activation_approved = (receipt.get("verdict") == "TECH_ACCEPTED"
                                       and bool(grant.get("approved_by") or grant.get("activated_at")))
                if (delivery.get("status") == "MILESTONE_ACTIVE" and scope_unchanged
                        and activation_approved):
                    action = "project_activation"
                    before_status = grant.get("status")
                    grant.update(status="MILESTONE_ACTIVE", rejected_at=None)
                    grant["activation_projection"] = {
                        "package_sha256": delivery.get("package_sha256"),
                        "milestone_id": delivery.get("milestone_id"),
                        "projected_at": now_iso,
                        "source": "l3_projection_snapshot",
                    }
                    before = {"status": before_status, **before}
                    self._resolve_projection_escalations_locked(session, state, gid, now_iso)
                elif not activation_approved:
                    if self._activation_settleable_pending(gid, grant, snap_group, state):
                        # 带合法 merge_audit_receipt 的待结算交付：交给
                        # _auto_settle_delegated_deliveries 正常 receive+activate，
                        # 避免正常合流前先打出 human_required 假警报。
                        state.setdefault("projection_pending_settlement", {})[key] = {
                            "group_id": gid,
                            "reason": "activation_pending_e8_settlement",
                            "package_sha256": issue.get("package_sha256"),
                            "detected_at": now_iso,
                        }
                        result["changed"] = True
                        continue
                    escalated_reason = "activation_requires_e8_human_activation"
                else:
                    escalated_reason = "activation_projection_out_of_bounds"
            elif reason in {"authorization_drift", "upstream_receipt_drift"}:
                changed, valid, digest = self._projection_receipt_verified(
                    gid, grant, snap_group, state)
                if not valid:
                    escalated_reason = "upstream_receipt_unverifiable"
                elif not changed:
                    escalated_reason = "upstream_receipt_unchanged"
                elif not artifacts_unchanged:
                    escalated_reason = "artifacts_changed"
                elif not scope_unchanged:
                    escalated_reason = "authorization_scope_changed"
                else:
                    action = "resign_or_redispatch_same_scope"
                    receipts[gid] = digest
                    before = {"status": grant.get("status"),
                              "authorization_id": grant.get("authorization_id"),
                              "task_ids": sorted(expected_tasks)}
                    grant.update(status="REWORK_REQUESTED",
                                 rework_task_ids=sorted(expected_tasks),
                                 projection_resign_reason=reason)
                    grant.pop("pending_event", None)
                    state.setdefault("pending_deliveries", {}).pop(gid, None)
                    self._release_group_budget_reservation(session, state, gid)
                    for _tid in expected_tasks:
                        _t = session.tasks.get(_tid)
                        if _t is not None and _t.state in (TaskStatus.RUNNING, TaskStatus.WAITING_VERIFY):
                            _t.state = TaskStatus.FAILED
                    self.store.save_session(session)
                    grants = grant.setdefault("projection_recovery", {})
                    grants[key] = {"action": action, "at": now_iso,
                                   "actor": "system_auto_recovery"}
                    result["redispatch_groups"].append(gid)
            elif reason == "baseline_drift":
                changed, valid, digest = self._projection_receipt_verified(
                    gid, grant, snap_group, state)
                if valid and changed and artifacts_unchanged and scope_unchanged:
                    action = "auto_rebind_projection_baseline"
                    receipts[gid] = digest
                    before = {"baseline_sha256": grant.get("baseline_sha256")}
                    grant["baseline_sha256"] = _eng().stable_json_sha256({
                        "plan_sha256": (snap.get("plan") or {}).get("graph_sha256"),
                        "group_id": gid, "artifacts_sha256": artifacts_digest})
                    grant["baseline_auto_rebound"] = {"at": now_iso,
                                                      "source": "upstream_receipt_verified"}
                else:
                    escalated_reason = ("artifacts_changed" if not artifacts_unchanged
                                        else "scope_changed" if not scope_unchanged
                                        else "upstream_receipt_unverifiable_or_unchanged")
            else:
                escalated_reason = "unhandled_projection_issue"
            if action is None and escalated_reason:
                record = {
                    "group_id": gid, "reason": reason, "attempt": count,
                    "escalated_at": now_iso, "human_required": True,
                    "action": "escalate_human", "detail": escalated_reason,
                    "actor": "system_auto_recovery",
                }
                escalations[key] = record
                grant.setdefault("projection_escalations", {})[key] = deepcopy(record)
                audit_log.append(record)
                result["audit"].append(record)
                result["changed"] = True
                try:
                    self._emit(session, "L3_PROJECTION_ESCALATED", payload=record)
                except Exception as exc:
                    _eng().logger.warning("Failed to emit L3_PROJECTION_ESCALATED [group=%s]: %s", gid, exc)
                continue
            if action is None:
                continue
            attempts[key] = count + 1
            record = {
                "group_id": gid, "reason": reason, "attempt": count + 1,
                "action": action, "actor": "system_auto_recovery",
                "at": now_iso, "before": before,
                "after": {"reason": reason, "artifacts_sha256": artifacts_digest},
                "issue_key": key,
            }
            audit_log.append(record)
            result["audit"].append(record)
            result["changed"] = True
            try:
                self._emit(session, "L3_PROJECTION_AUTO_RECOVERED", payload=record)
            except Exception as exc:
                _eng().logger.warning("Failed to emit L3_PROJECTION_AUTO_RECOVERED [group=%s]: %s", gid, exc)
        return result

    def _sync_l3_integration_qa_state(
        self, project_id: str, session: SessionState, state: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        """L2-6 + P0 完成权威: integration_owner=execution 时以 L3 终检报告为准同步 L2 状态。

        HTTP 提供只读快照，共享目录使用有序签名回执；不可达或旧执行层返回 None。
        不改变 sync 的既有结果。失败：L3 QA-FINAL FAILED 回流 COLLECTING/REWORK 时把
        L2 从 RUNNING/PAUSED 转入 QA_FAILED 并产生人工升级事件；同一失败（dedup 相同）
        只升级一次，人工 resume/G2 后记为已确认（ack），新失败轮次才再触发。
        完成：L3 passed 且进入 AWAITING_TOTAL_ACCEPTANCE 时把 L2 投影为
        AWAITING_RELEASE，L3 RELEASED 时投影为 RELEASED，并保存只读完成投影
        （state["l3_completion"]）与 QA-FINAL 报告引用（evidence 文件 +
        session.qa_final_report_ref），含 acceptance_basis 证据与本地发布计划
        的一致性标记——正式路径不再等待 legacy run_qa_final 的 AWAITING_RELEASE。
        仅 passed=True 但 L3 仍 COLLECTING（未达完成态）不投影，避免假完成。
        """
        if self.integration_owner != "execution":
            return None
        now_iso = _eng().utc_now_iso()
        _cleanup_changed = False
        for _gid, _grant in (state.get("dispatched") or {}).items():
            if isinstance(_grant, dict) and _grant.get("status") == "MILESTONE_ACTIVE":
                if self._resolve_projection_escalations_locked(session, state, str(_gid), now_iso):
                    _cleanup_changed = True
        if _cleanup_changed:
            self._save_e1_e8_state(project_id, state)
        request = getattr(self.channel, "_request", None)
        if callable(request) and getattr(self.channel, "mode", "") == "http":
            try:
                snap = request("GET", f"/projects/{project_id}/execution")
            except Exception:
                return None
        else:
            snap = state.get("last_l3_integration_receipt")
        if not isinstance(snap, dict):
            return None
        if str(snap.get("spec_version") or "") != str(session.spec_version):
            return None
        if snap.get("project_id", project_id) != project_id:
            return None
        integration = snap.get("integration") if isinstance(snap.get("integration"), dict) else {}
        if not integration:
            return None
        owner = str(integration.get("owner") or snap.get("integration_owner") or "").strip().lower()
        if owner != "execution":
            return None
        qa = integration.get("qa_final") if isinstance(integration.get("qa_final"), dict) else None
        integ_state = str(integration.get("state") or "")
        summary: Dict[str, Any] = {
            "owner": owner,
            "state": integ_state,
            "head_commit": integration.get("head_commit"),
            "head_commit_short": integration.get("head_commit_short"),
            "head_tree": integration.get("head_tree"),
            "synced_at": now_iso,
            "qa_final": qa,
            "spec_version": session.spec_version,
        }
        if integration.get("head_tree"):
            state["last_authoritative_head_tree"] = str(integration["head_tree"])
        published = (state.get("plan") or {}).get("published_plan")
        local = _eng().published_acceptance_evidence(published) or {}
        generation = (qa or {}).get("rework_generation")
        verified_at = (qa or {}).get("verified_at")
        previous = state.get("l3_qa_cursor") or {}
        projected = state.get("l3_completion") or {}
        plan_sha = ((snap.get("plan") or {}).get("graph_sha256"))
        current_generation = integration.get("rework_generation")
        projection_issues = {}
        snap_groups = snap.get("groups") if isinstance(snap.get("groups"), dict) else {}
        for gid, group in snap_groups.items():
            if not isinstance(group, dict):
                continue
            grant = state["dispatched"].get(gid) or {}
            delivery = group.get("delivery") or {}
            observed_auth = (group.get("manifest") or {}).get("authorization_id")
            expected_auth = grant.get("authorization_id")
            valid_rework_receipt = self._rework_receipt_valid_for_plan(
                group, grant, local)
            group_blocker = str(group.get("authorization_blocker") or "")
            raw_rework_receipt = group.get("release_rework_receipt")
            if valid_rework_receipt and (
                group_blocker == "rework_authorization_required"
                or (isinstance(raw_rework_receipt, dict) and raw_rework_receipt)
            ):
                # A legal release_rework_receipt bound to the current plan takes
                # priority over authorization_drift: a previous failed
                # re-dispatch may have overwritten L2's authorization_id while
                # L3 still holds the old grant + revocation receipt.  Route to the
                # rework re-authorization flow instead of a permanent human lock.
                projection_issues[gid] = {"reason": "rework_authorization_required"}
            elif expected_auth and observed_auth and expected_auth != observed_auth:
                projection_issues[gid] = {"reason": "authorization_drift",
                                          "expected_authorization_id": expected_auth,
                                          "observed_authorization_id": observed_auth}
            elif delivery.get("status") == "MILESTONE_ACTIVE" and grant.get("status") != "MILESTONE_ACTIVE":
                package_sha = delivery.get("package_sha256")
                if (
                    str(grant.get("status") or "") not in ("MILESTONE_ACTIVE", "TECH_ACCEPTED")
                    and self._activation_settleable_pending(gid, grant, group, state)
                ):
                    projection_issues[gid] = {
                        "reason": "activation_pending_e8_settlement",
                        "package_sha256": package_sha,
                    }
                else:
                    projection_issues[gid] = {"reason": "activation_not_projected",
                                              "package_sha256": package_sha}
            elif group.get("authorization_blocker"):
                projection_issues[gid] = {"reason": group["authorization_blocker"]}
            elif (
                isinstance(group.get("release_rework_receipt"), dict)
                and group.get("release_rework_receipt")
                and str(grant.get("status") or "") in (
                    "REWORK_REQUESTED", "DISPATCHED", "DELIVERED",
                    "MILESTONE_ACTIVE", "TECH_ACCEPTED",
                )
            ):
                # Some execution snapshots carry the release rework receipt
                # without filling authorization_blocker.  Treat it the same
                # as an explicit rework_authorization_required report so the
                # old authorization lock is never silently skipped.
                projection_issues[gid] = {"reason": "rework_authorization_required"}
        pending_settlement = state.get("projection_pending_settlement")
        if isinstance(pending_settlement, dict):
            active_pending_keys = {
                f"{gid}:{issue.get('reason')}"
                for gid, issue in projection_issues.items()
                if issue.get("reason") == "activation_pending_e8_settlement"
            }
            for _key in list(pending_settlement):
                if _key not in active_pending_keys:
                    pending_settlement.pop(_key, None)
                    _cleanup_changed = True
        if _cleanup_changed:
            self._save_e1_e8_state(project_id, state)
        state["l3_projection_issues"] = projection_issues
        recovery = self._recover_l3_projection_issues(
            session, state, projection_issues, snap_groups, snap, now_iso)
        if recovery.get("changed"):
            self._save_e1_e8_state(project_id, state)
        if recovery.get("redispatch_groups"):
            summary["recovery_redispatch_groups"] = recovery["redispatch_groups"]
        if recovery.get("audit"):
            summary["projection_recovery"] = recovery["audit"]
        _recovery_meta = {
            "projection_recovery": list(summary.get("projection_recovery") or []),
            "recovery_redispatch_groups": list(summary.get("recovery_redispatch_groups") or []),
        }
        if _eng().approved_scenario_files(published) is not None:
            if plan_sha != local.get("plan_sha256"):
                return {"changed": False, "state": integ_state, "ignored_reason": "execution_plan_drift",
                        "expected_plan_sha256": local.get("plan_sha256"), "observed_plan_sha256": plan_sha,
                        **_recovery_meta}
            projection_identity = state.get("l3_reconciliation") or {}
            if (projection_identity.get("plan_sha256") == plan_sha
                    and type(current_generation) is int
                    and current_generation < projection_identity["generation"]):
                return {"changed": False, "state": integ_state, "ignored_reason": "stale_execution_snapshot",
                        **_recovery_meta}
            if type(current_generation) is int:
                state["l3_reconciliation"] = {"plan_sha256": plan_sha, "generation": current_generation}
        if (session.project_state == ProjectState.AWAITING_RELEASE
                and integ_state in {"REWORK", "COLLECTING", "QA_FINAL_RUNNING"}
                and _eng().approved_scenario_files(published) is not None
                and plan_sha == projected.get("plan_sha256") == local.get("plan_sha256")
                and type(current_generation) is int
                and current_generation > projected.get("rework_generation", current_generation)):
            state.setdefault("l3_completion_history", []).append(projected)
            state.pop("l3_completion", None)
            state.pop("qa_final", None)
            session.qa_final_report_ref = None
            session.tasks["QA-FINAL"].state = TaskStatus.PENDING
            session.project_state = _eng().transition_project_state(session.project_state, ProjectState.RUNNING)
            self.store.save_session(session)
            state["l3_integration"] = summary
            self._emit(session, "PROJECT_STATE_CHANGED", payload={
                "project_state": session.project_state.value, "reason": "l3_release_rework"})
            if qa is None or generation != current_generation:
                return {"changed": True, "failed": False, "state": integ_state,
                        "project_state": session.project_state.value, **_recovery_meta}
        # P1-2: reject_total 打回事件作为一等状态同步到 L2 dispatched
        # （REWORK_REQUESTED + rework 记录），判据见 apply_l3_rework_sync。
        # 同步结果记入 state["l3_rework_sync"] 并发事件，sync_execution
        # 据此在锁外自动重派被打回组，不再靠人工发现后手动 dispatch。
        _rework_transitions = _eng().apply_l3_rework_sync(
            state["dispatched"],
            snap_groups,
            integration_state=integ_state,
            rework_generation=current_generation,
            synced_at=now_iso,
        )
        if _rework_transitions:
            for _tr in _rework_transitions:
                self._release_group_budget_reservation(session, state, _tr["group_id"])
                for _tid in _tr["task_ids"]:
                    if _tid in session.tasks:
                        session.tasks[_tid].state = TaskStatus.READY
                self._emit(session, "GROUP_REWORK_SYNCED", payload={
                    "group_id": _tr["group_id"],
                    "task_ids": _tr["task_ids"],
                    "previous_status": _tr["previous_status"],
                    "integration_state": integ_state,
                    "rework_generation": current_generation
                    if type(current_generation) is int else None,
                    "source": "l3_reject_total",
                })
            state["l3_rework_sync"] = {
                "groups": [t["group_id"] for t in _rework_transitions],
                "transitions": _rework_transitions,
                "integration_state": integ_state,
                "rework_generation": current_generation
                if type(current_generation) is int else None,
                "synced_at": now_iso,
            }
            summary["rework_groups"] = [t["group_id"] for t in _rework_transitions]
            self.store.save_session(session)
            self._save_e1_e8_state(project_id, state)
        ignored = None
        if (qa is None or qa.get("verification_mode") != "real"
                or _eng().approved_scenario_files(published) is None):
            ignored = "formal_qa_report_required"
        elif not self.is_mock_mode() and local.get("check_config_sha256") != _eng().build_project_check_config(
                session, self._get_bundle(session), self.config, self.base_dir)["config_sha256"]:
            ignored = "check_config_drift"
        elif (any(qa.get(key) != local.get(key) for key in (
                    "plan_sha256", "plan_version", "acceptance_basis_sha256", "check_config_sha256"))
                or local.get("handoff_sha256") != session.canonical_sha256
                or qa.get("head_commit") != integration.get("head_commit")
                or qa.get("head_tree") != integration.get("head_tree")
                or type(generation) is not int or generation != qa.get("current_rework_generation")
                or generation != current_generation
                or not verified_at):
            ignored = "qa_evidence_drift"
        elif (previous.get("plan_sha256") == local["plan_sha256"]
                and (generation, verified_at) < (previous["generation"], previous["verified_at"])):
            ignored = "stale_qa_report"
        elif qa.get("passed") is True and integ_state in ("AWAITING_TOTAL_ACCEPTANCE", "RELEASED"):
            delivery = integration.get("final_delivery") or {}
            full_report = delivery.get("qa_final_report") or {}
            release_receipt = delivery.get("release_receipt") or {}
            if (qa.get("release_eligible") is not True or full_report.get("passed") is not True
                    or any(full_report.get(key) != qa.get(key) for key in (
                        "plan_sha256", "acceptance_basis_sha256", "head_commit", "head_tree",
                        "rework_generation", "verified_at"))
                    or (integ_state == "RELEASED" and (
                        not delivery.get("release_tag")
                        or delivery["release_tag"] != release_receipt.get("release_tag")
                        or release_receipt.get("qa_final_sha256") != _eng().stable_json_sha256(full_report)
                        or any(release_receipt.get(key) != qa.get(key) for key in (
                            "plan_sha256", "acceptance_basis_sha256", "head_commit", "head_tree",
                            "rework_generation"))))):
                ignored = "completion_receipt_invalid"
        if ignored:
            return {"changed": False, "state": integ_state, "ignored_reason": ignored, **_recovery_meta}
        state["l3_qa_cursor"] = {"plan_sha256": local["plan_sha256"], "generation": generation,
                                 "verified_at": verified_at}
        if qa is None or qa.get("passed") is not False:
            # P0 完成态回写：passed + L3 完成态（待总验收/已发布）才投影，
            # 单纯 passed 但仍 COLLECTING 保持旧行为（不假完成）。
            if integ_state in ("AWAITING_TOTAL_ACCEPTANCE", "RELEASED") and qa.get("passed") is True:
                _comp = self._project_l3_completion(
                    project_id, session, state, integration, qa, summary, now_iso,
                    snap_groups=snap_groups,
                )
                if isinstance(_comp, dict):
                    return {**_comp, **_recovery_meta}
                return _comp
            state["l3_integration"] = {
                **summary,
                "qa_final_passed": qa.get("passed") if isinstance(qa, dict) else None,
            }
            return {
                "changed": False,
                "failed": False,
                "state": integ_state,
                "qa_final_passed": qa.get("passed") if isinstance(qa, dict) else None,
                **_recovery_meta,
            }

        blocking = [str(x) for x in (qa.get("blocking_reasons") or [])]
        dedup = _eng().stable_json_sha256(
            {
                "state": integ_state,
                "head_commit": qa.get("head_commit") or integration.get("head_commit"),
                "head_tree": qa.get("head_tree") or integration.get("head_tree"),
                "verified_at": qa.get("verified_at"),
                "rework_generation": qa.get("rework_generation"),
                "blocking": blocking,
                "release_blockers": list(qa.get("release_blockers") or []),
            }
        )
        # 人工已对“同一失败”做过 resume/G2：不把人工恢复后的 RUNNING/PAUSED 立即打回 QA_FAILED。
        if session.project_state in (ProjectState.RUNNING, ProjectState.PAUSED) and state.get("l3_qa_failure_ack") == dedup:
            state["l3_integration"] = {**summary, "qa_final_failed": True, "acknowledged": True}
            return {
                "changed": False,
                "failed": True,
                "state": integ_state,
                "qa_final_passed": False,
                "acknowledged": True,
                **_recovery_meta,
            }
        if session.project_state == ProjectState.QA_FAILED and state.get("l3_qa_failure_notified") == dedup:
            state["l3_integration"] = {**summary, "qa_final_failed": True}
            return {"changed": False, "failed": True, "state": integ_state, "qa_final_passed": False, **_recovery_meta}
        if session.project_state == ProjectState.AWAITING_RELEASE and integ_state in {"COLLECTING", "REWORK"}:
            if projected.get("verified_at") and verified_at > projected["verified_at"]:
                state.setdefault("l3_completion_history", []).append(projected)
                state.pop("l3_completion", None)
                session.qa_final_report_ref = None
                session.project_state = _eng().transition_project_state(session.project_state, ProjectState.RUNNING)
        if session.project_state not in (ProjectState.RUNNING, ProjectState.PAUSED, ProjectState.QA_FAILED):
            # 已给出人工终态（BLOCKED/RELEASED/AWAITING_RELEASE/APPLYING_DELTA）：只记录证据不改状态。
            state["l3_integration"] = {**summary, "qa_final_failed": True}
            return {
                "changed": False,
                "failed": True,
                "state": integ_state,
                "qa_final_passed": False,
                "ignored_reason": "l2_state_" + session.project_state.value,
                **_recovery_meta,
            }
        if session.project_state != ProjectState.QA_FAILED:
            session.project_state = _eng().transition_project_state(session.project_state, ProjectState.QA_FAILED)
        failure_record: Dict[str, Any] = {
            "passed": False,
            "reason": "qa_final_failed_in_execution_plane",
            "detail": (
                "执行层终检（QA-FINAL）未通过，L3 已回流 COLLECTING/返工；"
                "L2 转入 QA_FAILED 等待人工裁定：" + (", ".join(blocking) or "unknown")
            ),
            "source": "l3_execution_snapshot",
            "integration_state": integ_state,
            "report_ref": None,
            "qa_final": qa,
            "blocking_reasons": blocking,
            "release_blockers": list(qa.get("release_blockers") or []),
            "head_commit": qa.get("head_commit") or integration.get("head_commit"),
            "verified_at": qa.get("verified_at"),
            "rework_generation": qa.get("rework_generation"),
            "detected_at": now_iso,
            "project_state": session.project_state.value,
            "requires_human": True,
            "dedup": dedup,
        }
        state["qa_final_failure"] = failure_record
        state["qa_final"] = failure_record
        state["l3_qa_failure_notified"] = dedup
        state["l3_integration"] = {**summary, "qa_final_failed": True}
        escalations = state.get("escalations")
        if not isinstance(escalations, list):
            escalations = []
            state["escalations"] = escalations
        esc = {
            "kind": "qa_final_failure",
            "reason": failure_record["reason"],
            "source": "l3_execution_snapshot",
            "detail": failure_record["detail"],
            "blocking_reasons": blocking,
            "release_blockers": failure_record["release_blockers"],
            "integration_state": integ_state,
            "head_commit": failure_record["head_commit"],
            "verified_at": failure_record["verified_at"],
            "project_state": session.project_state.value,
            "requires_human": True,
            "at": now_iso,
        }
        escalations.append(esc)
        del escalations[:-20]
        state["last_escalation"] = esc
        self.store.save_session(session)
        self._save_e1_e8_state(project_id, state)
        self._emit(
            session,
            "QA_FINAL_FAILED",
            task_id="QA-FINAL",
            payload={
                "passed": False,
                "reason": failure_record["reason"],
                "source": "l3_execution_snapshot",
                "integration_state": integ_state,
                "project_state": session.project_state.value,
                "blocking_reasons": blocking,
                "release_blockers": failure_record["release_blockers"],
                "head_commit": failure_record["head_commit"],
                "verified_at": failure_record["verified_at"],
                "requires_human": True,
            },
        )
        self._emit(
            session,
            "HUMAN_ESCALATION_REQUIRED",
            task_id="QA-FINAL",
            payload={
                "kind": "qa_final_failure",
                "reason": failure_record["reason"],
                "source": "l3_execution_snapshot",
                "detail": failure_record["detail"],
                "integration_state": integ_state,
                "blocking_reasons": blocking,
                "project_state": session.project_state.value,
                "requires_human": True,
            },
        )
        self._emit(
            session,
            "PROJECT_STATE_CHANGED",
            payload={
                "project_state": session.project_state.value,
                "reason": "qa_final_failed",
                "source": "l3_execution_snapshot",
                "requires_human": True,
            },
        )
        return {
            "changed": True,
            "failed": True,
            "state": integ_state,
            "qa_final_passed": False,
            "project_state": session.project_state.value,
            "dedup": dedup,
            **_recovery_meta,
        }
