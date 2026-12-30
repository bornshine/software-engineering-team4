"""Package submission, verification, merge promotion, dirty reverify, and seam ledger mixin for TotalMerger."""

from __future__ import annotations

from copy import deepcopy
import json
import logging
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from se_contracts.integration import (
    ERR_BASE_CHANGED,
    ERR_TOTAL_PACKAGE_NOT_FOUND,
    ERR_TOTAL_STATE_CONFLICT,
    ERR_WORKTREE_CREATE,
    EVENT_SEAM_REWORK_LIMIT,
    EVENT_SEAM_VERIFY_FAILED,
    EVENT_SEAM_VERIFY_PASSED,
    EVENT_TOTAL_MERGE_REJECTED,
    EVENT_TOTAL_MERGE_VERIFIED,
    EVENT_TOTAL_PACKAGE_MERGED,
    EVENT_TOTAL_PACKAGE_SUBMITTED,
    MACHINE_FAILURE_CODES,
    TOTAL_EVENT_SOURCE,
    IntegrationError,
    MergeReceipt,
    PackageFailure,
    TotalIntegrationState,
    TotalPackageRef,
    TotalPackageStatus,
    candidate_ref_for,
)
from se_contracts.schemas import HandoffBundle, SessionState
from se_contracts.seam_governance import (
    STATIC_PREVIEW_ID,
    STATIC_SEAM_CHECKPOINT_ID,
    SeamReceiptStatus,
    compute_runner_env_digest,
)

from ._merger_helpers import (
    _coerce_bundle,
    _coerce_session,
    _tm,
    _validate_id,
    _validate_sha,
)
from .total_adapter import is_delegated

logger = logging.getLogger("execution_plane.total_merger")


class _TotalMergerVerifyMixin:
    """Package submission, verification/promotion, dirty reverify, and seam verification ledger."""

    def _check_package_replay(self, integration, row):
        if not self._rework_generation(integration):
            return
        gid = row["group_id"]
        plan = self._current_plan(row["project_id"], row["spec_version"])
        group = ((plan or {}).get("dispatched") or {}).get(gid) or {}
        revoked = group.get("revoked_deliveries") or []
        if (any(item.get("package_sha256") == row["package_sha256"] for item in revoked)
                or row["status"] == TotalPackageStatus.SUPERSEDED.value
                or (integration["state"] == TotalIntegrationState.REWORK.value
                    and row["status"] == TotalPackageStatus.MERGED.value and not group)):
            raise IntegrationError(ERR_TOTAL_STATE_CONFLICT, "返工后不得复用旧交付包。",
                                   {"group_id": gid, "package_sha256": row["package_sha256"]})

    def submit_package(
        self,
        project_id: str,
        spec_version: str,
        group_id: str,
        package_sha256: str,
        candidate_id: Optional[str] = None,
        *,
        submitted_by: str = TOTAL_EVENT_SOURCE,
        group_entry: Optional[Dict[str, Any]] = None,
        artifacts: Optional[Dict[str, Any]] = None,
        session=None,
        bundle=None,
        plan_groups: Optional[Dict[str, Any]] = None,
    ) -> TotalPackageRef:
        _validate_id(project_id, "project_id")
        _validate_id(spec_version, "spec_version")
        _validate_id(group_id, "group_id")
        _validate_sha(package_sha256)
        sess = _coerce_session(session)
        bund = _coerce_bundle(bundle)
        with self._lock_for(project_id, spec_version):
            integration = self._ensure_integration(
                project_id, spec_version, session=sess, bundle=bund
            )
            if integration.get("state") == TotalIntegrationState.RELEASED.value:
                raise IntegrationError(
                    ERR_TOTAL_STATE_CONFLICT,
                    "总工程已 RELEASED，同 spec_version 不再接受新包（改版请走新 spec 或 reject 流程）。",
                    {"group_id": group_id, "state": integration.get("state")},
                )
            entry = dict(group_entry or {})
            entry.setdefault("group_id", group_id)
            payload = self._payload_dict(
                group_entry=entry if group_entry is not None else None,
                artifacts=artifacts, plan_groups=plan_groups,
                session=sess, bundle=bund, submitted_by=submitted_by,
            )
            existing = self.store.get_package(project_id, spec_version, group_id, package_sha256)
            if existing is not None:
                self._check_package_replay(integration, existing)
                if candidate_id and not existing.get("candidate_id"):
                    existing = self.store.update_package(
                        project_id, spec_version, group_id, package_sha256,
                        candidate_id=candidate_id,
                    )
                existing = self._merge_payload(existing, payload)
                return self._ref(existing)
            prior = [
                r for r in self.store.list_packages(project_id, spec_version)
                if r["group_id"] == group_id
            ]
            row, created = self.store.insert_package(
                {
                    "project_id": project_id,
                    "spec_version": spec_version,
                    "group_id": group_id,
                    "package_sha256": package_sha256,
                    "candidate_id": candidate_id,
                    "merge_revision": len(prior),
                    "status": TotalPackageStatus.QUEUED.value,
                    "payload": payload,
                }
            )
            if created:
                self._invalidate_completion(project_id, spec_version, f"new package {group_id}")
                self._emit(
                    project_id, spec_version, EVENT_TOTAL_PACKAGE_SUBMITTED,
                    {"group_id": group_id, "package_sha256": package_sha256,
                     "candidate_id": candidate_id, "submitted_by": submitted_by,
                     "merge_revision": row.get("merge_revision")},
                )
            return self._ref(row)

    def run_merge(
        self,
        project_id: str,
        spec_version: str,
        group_id: str,
        package_sha256: Optional[str] = None,
        *,
        group_entry: Optional[Dict[str, Any]] = None,
        artifacts: Optional[Dict[str, Any]] = None,
        session=None,
        bundle=None,
        plan_groups: Optional[Dict[str, Any]] = None,
    ) -> MergeReceipt:
        _validate_id(project_id, "project_id")
        _validate_id(spec_version, "spec_version")
        _validate_id(group_id, "group_id")
        if package_sha256 is not None:
            _validate_sha(package_sha256)
        sess_in = _coerce_session(session)
        bund_in = _coerce_bundle(bundle)
        with self._lock_for(project_id, spec_version):
            integration = self._ensure_integration(
                project_id, spec_version, session=sess_in, bundle=bund_in
            )
            if integration.get("state") == TotalIntegrationState.RELEASED.value:
                raise IntegrationError(
                    ERR_TOTAL_STATE_CONFLICT, "总工程已 RELEASED，不能再合流。",
                    {"group_id": group_id},
                )
            row = self._select_package(project_id, spec_version, group_id, package_sha256)
            self._check_package_replay(integration, row)
            payload_in = self._payload_dict(
                group_entry=group_entry, artifacts=artifacts, plan_groups=plan_groups,
                session=sess_in, bundle=bund_in, submitted_by=TOTAL_EVENT_SOURCE,
            )
            row = self._merge_payload(row, payload_in)
            status = row["status"]

            if status == TotalPackageStatus.MERGED.value:
                receipt = self._stored_receipt(row)
                if receipt is not None:
                    return receipt
                raise IntegrationError(
                    ERR_TOTAL_STATE_CONFLICT, "包已 MERGED 但回执缺失。", {"group_id": group_id}
                )
            if status == TotalPackageStatus.SUPERSEDED.value:
                raise IntegrationError(
                    ERR_TOTAL_STATE_CONFLICT, "包已被改版取代（SUPERSEDED），不能再合流。",
                    {"group_id": group_id, "package_sha256": row["package_sha256"]},
                )
            if status == TotalPackageStatus.SUSPENDED_REQ_DEFECT.value:
                receipt = self._stored_receipt(row)
                if receipt is not None:
                    return receipt
            if status == TotalPackageStatus.REJECTED.value:
                failure = row.get("failure") or {}
                if failure.get("code") != ERR_BASE_CHANGED:
                    receipt = self._stored_receipt(row)
                    if receipt is not None:
                        return receipt
                # BASE_CHANGED: fall through and re-verify against the new head.
            if status == TotalPackageStatus.VERIFYING.value and row.get("promotion_pending"):
                if self.require_human_approval:
                    receipt = self._stored_receipt(row)
                    if receipt is not None:
                        return receipt
                return self._publish_pending(project_id, spec_version, row, approved_by=None)
            if status == TotalPackageStatus.DIRTY.value:
                return self._reverify_dirty(project_id, spec_version, row)

            # Stale-package guard: a newer package for this group already merged.
            packages = self.store.list_packages(project_id, spec_version)
            for other in packages:
                if (
                    other["group_id"] == group_id
                    and other["package_sha256"] != row["package_sha256"]
                    and other["status"] == TotalPackageStatus.MERGED.value
                    and int(other.get("merge_revision") or 0) > int(row.get("merge_revision") or 0)
                ):
                    raise IntegrationError(
                        ERR_TOTAL_STATE_CONFLICT,
                        "该组已有更新的包合流，旧包不能再合流（stale package）。",
                        {"group_id": group_id, "package_sha256": row["package_sha256"],
                         "merged_package_sha256": other["package_sha256"]},
                    )
            return self._run_with_machine_retry(
                lambda: self._verify_and_merge(project_id, spec_version, row))

    def _select_package(
        self, project_id: str, spec_version: str, group_id: str,
        package_sha256: Optional[str],
    ) -> Dict[str, Any]:
        if package_sha256:
            row = self.store.get_package(project_id, spec_version, group_id, package_sha256)
        else:
            row = self.store.find_package(
                project_id, spec_version, group_id,
                statuses=[
                    TotalPackageStatus.QUEUED.value,
                    TotalPackageStatus.VERIFYING.value,
                    TotalPackageStatus.DIRTY.value,
                ],
            ) or self.store.find_package(project_id, spec_version, group_id)
        if row is None:
            raise IntegrationError(
                ERR_TOTAL_PACKAGE_NOT_FOUND,
                f"总合流包不存在：{group_id}/{str(package_sha256)[:12]}",
                {"group_id": group_id, "package_sha256": package_sha256},
            )
        return row

    def _package_context(
        self, project_id: str, spec_version: str, row: Dict[str, Any]
    ) -> Tuple[Dict[str, Any], Dict[str, Any], SessionState, HandoffBundle, bool, Optional[Dict[str, Any]]]:
        payload = row.get("payload") or {}
        group_entry = dict(payload.get("group_entry") or {})
        group_entry.setdefault("group_id", row["group_id"])
        group_entry["group_kind"] = str(group_entry.get("group_kind") or "production").lower()
        artifacts = payload.get("artifacts") or {}
        if not isinstance(artifacts, dict) or not artifacts:
            raise IntegrationError(
                ERR_TOTAL_STATE_CONFLICT,
                "包载荷缺少 artifacts，无法合流（submit/run 时须传 artifacts）。",
                {"group_id": row["group_id"], "package_sha256": row["package_sha256"]},
            )
        if not group_entry.get("task_ids"):
            group_entry["task_ids"] = sorted(
                t for t in artifacts if not str(t).startswith("SYS-LND-")
            )
        sess = _coerce_session(payload.get("session"))
        bund = _coerce_bundle(payload.get("bundle"))
        sess, synthetic_session = _tm().ensure_session(
            project_id, spec_version, sess, group_entry=group_entry, artifacts=artifacts
        )
        sess = sess.model_copy(deep=True)
        for tid in group_entry.get("task_ids") or []:
            _tm().ensure_task(sess, str(tid), group_entry=group_entry, artifact=artifacts.get(str(tid)))
        gdd_ref = group_entry.get("gdd_ref")
        if gdd_ref and group_entry.get("group_kind") != "bootstrap":
            _tm().ensure_task(sess, f"INTEG-{gdd_ref}", group_entry=group_entry)
        bund, synthetic_bundle = _tm().ensure_bundle(project_id, spec_version, bund, sess)
        if not synthetic_bundle:
            # Existing queued candidates and dirty retries bypass production.
            # Keep the submitted payload immutable for replay and auditing.
            from .service import _normalize_sys_artifact
            artifacts = deepcopy(artifacts)
            for tid, artifact in artifacts.items():
                if isinstance(artifact, dict):
                    _normalize_sys_artifact(sess.tasks.get(tid), bund, artifact, self.blob_store, session=sess)
        return (
            group_entry, artifacts, sess, bund,
            synthetic_session or synthetic_bundle, payload.get("plan_groups"),
        )

    def _verify_and_merge(
        self, project_id: str, spec_version: str, row: Dict[str, Any]
    ) -> MergeReceipt:
        group_entry, artifacts, sess, bund, synthetic, plan_groups = self._package_context(
            project_id, spec_version, row
        )
        # Revision replacement: files owned only by the currently-merged older
        # package of this group (and by no other merged group) are removed.
        packages = self.store.list_packages(project_id, spec_version)
        new_paths = {
            str(f.get("path"))
            for artifact in artifacts.values() if isinstance(artifact, dict)
            for f in (artifact.get("files") or []) if isinstance(f, dict)
        }
        other_owned: Set[str] = set()
        remove_paths: List[str] = []
        for other in packages:
            if other["status"] != TotalPackageStatus.MERGED.value:
                continue
            receipt = other.get("receipt") or {}
            owned = set((receipt.get("tree_files") or {}).keys()) - set(
                receipt.get("managed_outputs") or []
            )
            if other["group_id"] == row["group_id"] and other["package_sha256"] != row["package_sha256"]:
                remove_paths.extend(sorted(owned - new_paths))
            elif other["group_id"] != row["group_id"]:
                other_owned |= owned
        remove_paths = [p for p in remove_paths if p not in other_owned]

        merged_at = _tm().utc_now_iso()
        qa_config = self._qa_config(project_id)
        published = self._current_plan(project_id, spec_version).get("published_plan")
        frozen = (self._frozen_scenarios(project_id, spec_version, sess, bund, synthetic)
                  if _tm().approved_scenario_files(published) is not None
                  or (self.require_published_plan and not _tm().is_mock_qa_config(qa_config)) else None)
        manifest = self._manifest_payload(
            project_id, spec_version, merging=row, merging_merged_at=merged_at,
            merging_mode="mock" if _tm().is_mock_qa_config(qa_config) else "real",
        )
        row = self.store.update_package(
            project_id, spec_version, row["group_id"], row["package_sha256"],
            status=TotalPackageStatus.VERIFYING.value, promotion_pending=False,
        )
        try:
            outcome = _tm().verify_package(
                self._manager, self._git(project_id, spec_version),
                self._verify_root(project_id, spec_version), sess, bund,
                group_entry=group_entry, artifacts=artifacts,
                package_sha256=row["package_sha256"], candidate_id=row.get("candidate_id"),
                qa_config=qa_config, blob_store=self.blob_store,
                manifest_payload=manifest, remove_paths=remove_paths,
                synthetic_context=synthetic, approved_scenarios=frozen,
                published_plan=published if frozen is not None else None,
            )
        except IntegrationError as exc:
            if exc.code in MACHINE_FAILURE_CODES:
                self.store.update_package(
                    project_id, spec_version, row["group_id"], row["package_sha256"],
                    status=TotalPackageStatus.QUEUED.value,
                    attempt=int(row.get("attempt") or 0) + 1,
                    failure=PackageFailure(
                        code=exc.code, detail=str(exc), evidence=dict(exc.evidence or {}),
                        retryable=True, machine_failure=True,
                    ).model_dump(mode="json"),
                )
            raise

        independent_receipt = None
        if outcome.verdict == "TECH_ACCEPTED" and outcome.verification_mode == "real":
            git = self._git(project_id, spec_version)
            try:
                release_contract = self._release_contract(
                    project_id, spec_version, required=False)
                effective_contract = (self._effective_scenario_contract(project_id, spec_version, release_contract)
                                      if release_contract is not None else None)
                independent_receipt = _tm().build_candidate_receipt(
                    git, row, outcome, group_entry, artifacts, remove_paths,
                    _tm().previous_writers(git, outcome.integration_base, packages,
                                     extra_receipts=self._release_withdrawals(project_id, spec_version)),
                    contract=effective_contract,
                )
                if release_contract is not None:
                    self._bind_acceptance_receipt(independent_receipt, release_contract, project_id, spec_version, outcome)
            except IntegrationError as exc:
                if exc.code in MACHINE_FAILURE_CODES:
                    self.store.update_package(
                        project_id, spec_version, row["group_id"], row["package_sha256"],
                        status=TotalPackageStatus.QUEUED.value,
                    )
                    raise
                outcome.verdict = "TECH_REJECTED"
                outcome.failure = PackageFailure(code=exc.code, detail=str(exc), evidence=exc.evidence)

        if outcome.verdict == "SUSPENDED_REQ_DEFECT":
            receipt = self._receipt_from_outcome(
                row, outcome, status=TotalPackageStatus.SUSPENDED_REQ_DEFECT
            )
            self.store.update_package(
                project_id, spec_version, row["group_id"], row["package_sha256"],
                status=TotalPackageStatus.SUSPENDED_REQ_DEFECT.value,
                integration_base=outcome.integration_base,
                receipt=receipt.model_dump(mode="json"),
                failure=outcome.failure.model_dump(mode="json") if outcome.failure else None,
            )
            self._emit(
                project_id, spec_version, EVENT_TOTAL_MERGE_REJECTED,
                {"group_id": row["group_id"], "package_sha256": row["package_sha256"],
                 "status": "SUSPENDED_REQ_DEFECT", "code": "REQUIREMENT_DEFECT",
                 **({"cross_scope_upstream_findings":
                     list(outcome.cross_scope_upstream_findings)}
                    if outcome.cross_scope_upstream_findings else {})},
            )
            return receipt

        if outcome.verdict != "TECH_ACCEPTED":
            receipt = self._receipt_from_outcome(
                row, outcome, status=TotalPackageStatus.REJECTED
            )
            self.store.update_package(
                project_id, spec_version, row["group_id"], row["package_sha256"],
                status=TotalPackageStatus.REJECTED.value,
                integration_base=outcome.integration_base,
                receipt=receipt.model_dump(mode="json"),
                failure=outcome.failure.model_dump(mode="json") if outcome.failure else None,
            )
            self._emit(
                project_id, spec_version, EVENT_TOTAL_MERGE_REJECTED,
                {"group_id": row["group_id"], "package_sha256": row["package_sha256"],
                 "status": "REJECTED",
                 "code": outcome.failure.code if outcome.failure else None,
                 **({"cross_scope_upstream_findings":
                     list(outcome.cross_scope_upstream_findings)}
                    if outcome.cross_scope_upstream_findings else {})},
            )
            return receipt

        # Verified. Persist receipt + promotion intent BEFORE fast-forward (§8).
        pending = self.require_human_approval
        receipt = self._receipt_from_outcome(
            row, outcome,
            status=TotalPackageStatus.VERIFYING if pending else TotalPackageStatus.MERGED,
            merged_at=None if pending else merged_at,
            promotion_pending=pending,
        )
        row = self.store.update_package(
            project_id, spec_version, row["group_id"], row["package_sha256"],
            status=TotalPackageStatus.VERIFYING.value,
            integration_base=outcome.integration_base,
            candidate_commit=outcome.candidate_commit,
            candidate_tree=outcome.candidate_tree,
            receipt={**receipt.model_dump(mode="json"),
                     **({"release_receipt": independent_receipt} if independent_receipt else {})},
            failure=None,
            promotion_pending=pending,
        )
        self._emit(
            project_id, spec_version, EVENT_TOTAL_MERGE_VERIFIED,
            {"group_id": row["group_id"], "package_sha256": row["package_sha256"],
             "candidate_commit": outcome.candidate_commit,
             "verification_mode": outcome.verification_mode,
             "promotion_pending": pending,
             **({"cross_scope_upstream_findings":
                 list(outcome.cross_scope_upstream_findings)}
                if outcome.cross_scope_upstream_findings else {})},
        )
        if pending:
            return receipt
        return self._publish_pending(
            project_id, spec_version, row, approved_by=None, merged_at=merged_at,
            plan_groups=plan_groups,
        )

    def _publish_pending(
        self,
        project_id: str,
        spec_version: str,
        row: Dict[str, Any],
        *,
        approved_by: Optional[str],
        audit_id: Optional[str] = None,
        merged_at: Optional[str] = None,
        plan_groups: Optional[Dict[str, Any]] = None,
    ) -> MergeReceipt:
        receipt = self._stored_receipt(row)
        if receipt is None or not row.get("candidate_commit"):
            raise IntegrationError(
                ERR_TOTAL_STATE_CONFLICT, "包没有已验证的候选提交，不能快进。",
                {"group_id": row["group_id"]},
            )
        # Phase 1 (v2.4 R5-2): persist promotion_pending intent BEFORE Git fast-forward.
        if not row.get("promotion_pending"):
            row = self.store.update_package(
                project_id, spec_version, row["group_id"], row["package_sha256"],
                promotion_pending=True,
            )
        git = self._git(project_id, spec_version)
        try:
            _tm().publish_candidate(
                git,
                candidate_commit=row["candidate_commit"],
                candidate_tree=row.get("candidate_tree") or "",
                integration_base=row.get("integration_base") or "",
                tree_files=receipt.tree_files,
            )
        except IntegrationError as exc:
            if exc.code in MACHINE_FAILURE_CODES:
                self.store.update_package(
                    project_id, spec_version, row["group_id"], row["package_sha256"],
                    attempt=int(row.get("attempt") or 0) + 1,
                )
                raise
            failure_evidence = dict(exc.evidence or {})
            v6 = ((row.get("payload") or {}).get("group_entry") or {}).get("v6") or {}
            if is_delegated(v6):
                # Delegated merge conflict: stop and report, never force.
                failure_evidence.setdefault("delegation_error", "MERGE_CONFLICT")
                failure_evidence.setdefault(
                    "conflicting_paths",
                    failure_evidence.get("paths") or failure_evidence.get("files") or [],
                )
            failure = PackageFailure(
                code=exc.code, detail=str(exc), evidence=failure_evidence
            )
            receipt = receipt.model_copy(
                update={
                    "status": TotalPackageStatus.REJECTED,
                    "verdict": "TECH_REJECTED",
                    "merged_at": None,
                    "promotion_pending": False,
                    "failure": failure,
                }
            )
            self.store.update_package(
                project_id, spec_version, row["group_id"], row["package_sha256"],
                status=TotalPackageStatus.REJECTED.value, promotion_pending=False,
                receipt=receipt.model_dump(mode="json"),
                failure=failure.model_dump(mode="json"),
            )
            self._emit(
                project_id, spec_version, EVENT_TOTAL_MERGE_REJECTED,
                {"group_id": row["group_id"], "package_sha256": row["package_sha256"],
                 "status": "REJECTED", "code": exc.code},
            )
            return receipt

        merged_at = merged_at or receipt.merged_at or _tm().utc_now_iso()
        receipt = receipt.model_copy(
            update={
                "status": TotalPackageStatus.MERGED,
                "verdict": "TECH_ACCEPTED",
                "merged_at": merged_at,
                "promotion_pending": False,
                "failure": None,
            }
        )
        extra = dict(receipt.model_extra or {})
        if approved_by:
            extra["approved_by"] = approved_by
            extra["audit_id"] = audit_id
        # v6 delegated delivery: the merge has landed, so mint the
        # merge-audit-receipt now (it needs the merged commit/tree).
        # The total baseline repo keeps its internal ``main`` checkout;
        # The configured delivery branch points at the merged commit so
        # the receipt's target_branch names a real reachable branch in
        # this repo.  Nothing is pushed and GitHub main is never touched.
        group_entry = (row.get("payload") or {}).get("group_entry") or {}
        v6 = group_entry.get("v6") or {}
        if v6:
            policy = v6.get("delegation") or {}
            extra["delegation"] = {
                "effective_mode": policy.get("effective_mode"),
                "target_branch": policy.get("target_branch"),
                "directive_target_branch": policy.get("directive_target_branch"),
                "refused": bool(policy.get("refused")),
                "refusal_code": policy.get("refusal_code"),
                "refusal_reason": policy.get("refusal_reason"),
            }
        if is_delegated(v6):
            evidence = extra.get("verification_evidence")
            try:
                if not isinstance(evidence, dict):
                    raise ValueError("verification_evidence 缺失（旧包/未走委托自检）")
                audit_receipt = _tm().build_merge_audit_receipt(
                    v6=v6, group_id=row["group_id"],
                    candidate_id=row.get("candidate_id"),
                    task_ids=v6.get("task_ids") or group_entry.get("task_ids") or [],
                    integration_base=row.get("integration_base") or "",
                    git_commit_sha=row.get("candidate_commit") or "",
                    git_tree_sha=row.get("candidate_tree") or "",
                    merged_at=merged_at,
                    verification_evidence=evidence,
                )
                audit = _tm().validate_merge_audit_receipt(
                    audit_receipt, evidence, group_id=row["group_id"],
                    authorization_id=v6.get("authorization_id"),
                    revision_seq=v6.get("revision_seq"),
                    task_ids=audit_receipt["task_ids"],
                    candidate_id=row.get("candidate_id"),
                    manifest_sha256=v6.get("artifact_manifest_sha256"),
                    target_branch=policy["target_branch"],
                )
                if not audit["valid"]:
                    raise ValueError("回执自审未通过：" + "；".join(audit["errors"]))
            except ValueError as exc:
                # Preserve the reason so L2 can handle the receipt-less delivery.
                extra["delegation"] = {
                    **extra.get("delegation", {}),
                    "receipt_status": "not_generated",
                    "receipt_error": str(exc),
                }
                extra.pop("merge_audit_receipt", None)
            else:
                ok, detail = git._run_git([
                    "update-ref", f"refs/heads/{policy['target_branch']}", row["candidate_commit"],
                ])
                if ok:
                    extra["merge_audit_receipt"] = audit_receipt
                    extra["verification_evidence"] = evidence
                    extra["delegation"]["receipt_status"] = "generated"
                else:
                    extra.pop("merge_audit_receipt", None)
                    extra["delegation"].update(receipt_status="not_generated", receipt_error=detail)
        # Phase 3 (v2.4 R5-2): single SQLite transaction marks MERGED, clears
        # promotion_pending, updates head, supersedes ALL old-head seam rows,
        # and creates PENDING rows for ready checkpoints on the new head.
        new_head_commit: Optional[str] = None
        new_head_tree: Optional[str] = None
        if (git.repo_dir / ".git").exists():
            try:
                new_head_commit = _tm().main_head(git)
                new_head_tree = _tm().head_tree(git, new_head_commit)
            except IntegrationError:
                new_head_commit = row.get("candidate_commit")
                new_head_tree = row.get("candidate_tree")
        seam_ctx = self._seam_plan_context(project_id, spec_version)
        ready_checkpoints: List[Dict[str, Any]] = []
        group_revisions: Dict[str, int] = {}
        basis_sha: Optional[str] = None
        runner_env_digest: Optional[str] = None
        if seam_ctx is not None:
            basis_sha = seam_ctx["basis_sha256"]
            runner_env_digest = seam_ctx["runner_env_digest"]
            ready_checkpoints, group_revisions = self._ready_seam_checkpoints(
                project_id,
                spec_version,
                seam_ctx["checkpoints"],
                include_merged_group=row["group_id"],
            )
        committed = self.store.commit_package_merge_and_seams(
            project_id,
            spec_version,
            row["group_id"],
            row["package_sha256"],
            receipt={**receipt.model_dump(mode="json"), **extra},
            new_head_commit=new_head_commit,
            new_head_tree=new_head_tree,
            acceptance_basis_sha256=basis_sha,
            runner_env_digest=runner_env_digest,
            ready_checkpoints=ready_checkpoints,
            group_revisions=group_revisions,
        )
        row = committed["package"]
        if plan_groups is None:
            plan_groups = (row.get("payload") or {}).get("plan_groups")
        bookkeeping = self._after_merge_bookkeeping(
            project_id, spec_version, row, plan_groups=plan_groups
        )
        if bookkeeping["dirty_groups"] or bookkeeping["superseded"]:
            extra.update(bookkeeping)
            self.store.update_package(
                project_id, spec_version, row["group_id"], row["package_sha256"],
                receipt={**receipt.model_dump(mode="json"), **extra},
            )
        receipt = MergeReceipt.model_validate({**receipt.model_dump(mode="json"), **extra})
        cross_scope_audit = (
            extra.get("cross_scope_upstream_findings")
            or (receipt.model_extra or {}).get("cross_scope_upstream_findings")
            or []
        )
        self._emit(
            project_id, spec_version, EVENT_TOTAL_PACKAGE_MERGED,
            {"group_id": row["group_id"], "package_sha256": row["package_sha256"],
             "candidate_commit": row.get("candidate_commit"), "merged_at": merged_at,
             "approved_by": approved_by, "dirty_groups": bookkeeping["dirty_groups"],
             "delegation_receipt": bool(extra.get("merge_audit_receipt")),
             "superseded_seam_receipts": committed["superseded_seam_receipts"],
             "pending_seam_checkpoints": committed["pending_checkpoints"],
             **({"cross_scope_upstream_findings": list(cross_scope_audit)}
                if cross_scope_audit else {})},
        )
        if seam_ctx is not None and committed["pending_checkpoints"]:
            try:
                payload = row.get("payload") or {}
                self.run_pending_seams(
                    project_id,
                    spec_version,
                    session=payload.get("session"),
                    bundle=payload.get("bundle"),
                )
            except Exception as exc:
                logger.warning(
                    "post-merge seam execution deferred (%s/%s): %s",
                    project_id, spec_version, exc,
                )
        return receipt

    def approve_merge(
        self,
        project_id: str,
        spec_version: str,
        group_id: str,
        package_sha256: str,
        *,
        approved_by: str,
        audit_id: Optional[str] = None,
    ) -> MergeReceipt:
        _validate_id(project_id, "project_id")
        _validate_id(spec_version, "spec_version")
        _validate_id(group_id, "group_id")
        _validate_sha(package_sha256)
        with self._lock_for(project_id, spec_version):
            integration = self._ensure_integration(project_id, spec_version)
            row = self._select_package(project_id, spec_version, group_id, package_sha256)
            self._check_package_replay(integration, row)
            if row["status"] == TotalPackageStatus.MERGED.value:
                receipt = self._stored_receipt(row)
                if receipt is not None:
                    return receipt
            if not (row["status"] == TotalPackageStatus.VERIFYING.value and row.get("promotion_pending")):
                raise IntegrationError(
                    ERR_TOTAL_STATE_CONFLICT,
                    "包不在待人工批准快进状态（promotion_pending）。",
                    {"group_id": group_id, "status": row["status"]},
                )
            return self._publish_pending(
                project_id, spec_version, row, approved_by=approved_by, audit_id=audit_id
            )

    def _reverify_dirty(
        self, project_id: str, spec_version: str, row: Dict[str, Any]
    ) -> MergeReceipt:
        """Re-verify a DIRTY (already-merged) package against the new head.

        The full pipeline re-runs on a candidate worktree (landing the same
        files over the new head), but no commit is fast-forwarded and the
        deterministic candidate ref is restored to the original merged
        commit afterwards. Pass -> back to MERGED (dirty cleared); artifact
        failure -> REJECTED/SUSPENDED for adjudication; machine failure ->
        stays DIRTY, attempt+1, raises.
        """
        group_entry, artifacts, sess, bund, synthetic, _plan = self._package_context(
            project_id, spec_version, row
        )
        qa_config = self._qa_config(project_id)
        published = self._current_plan(project_id, spec_version).get("published_plan")
        frozen = (self._frozen_scenarios(project_id, spec_version, sess, bund, synthetic)
                  if _tm().approved_scenario_files(published) is not None
                  or (self.require_published_plan and not _tm().is_mock_qa_config(qa_config)) else None)
        original_commit = row.get("candidate_commit")
        original_receipt = self._stored_receipt(row)
        try:
            outcome = _tm().verify_package(
                self._manager, self._git(project_id, spec_version),
                self._verify_root(project_id, spec_version), sess, bund,
                group_entry=group_entry, artifacts=artifacts,
                package_sha256=row["package_sha256"], candidate_id=row.get("candidate_id"),
                qa_config=qa_config, blob_store=self.blob_store,
                manifest_payload=None, remove_paths=None, synthetic_context=synthetic,
                approved_scenarios=frozen,
                published_plan=published if frozen is not None else None,
            )
        except IntegrationError as exc:
            if exc.code in MACHINE_FAILURE_CODES:
                self.store.update_package(
                    project_id, spec_version, row["group_id"], row["package_sha256"],
                    attempt=int(row.get("attempt") or 0) + 1,
                )
            raise
        finally:
            if original_commit:
                git = self._git(project_id, spec_version)

                git._run_git(
                    ["update-ref", candidate_ref_for(row["group_id"], row["package_sha256"]),
                     original_commit]
                )
        reverified_at = _tm().utc_now_iso()
        if outcome.verdict == "TECH_ACCEPTED":
            receipt = self._receipt_from_outcome(
                row, outcome, status=TotalPackageStatus.MERGED,
                merged_at=(original_receipt.merged_at if original_receipt else None),
            )
            receipt = receipt.model_copy(
                update={
                    "candidate_commit": original_commit,
                    "candidate_tree": row.get("candidate_tree"),
                    "integration_base": row.get("integration_base"),
                    "tree_files": (original_receipt.tree_files if original_receipt else getattr(outcome, "tree_files", None)),
                    "managed_outputs": (original_receipt.managed_outputs if original_receipt else getattr(outcome, "managed_outputs", None)),
                }
            )
            extra = dict(receipt.model_extra or {})
            # The original delegated audit receipt stays authoritative
            # for the original merge commit; reverify does not re-mint.
            # verification_evidence 必须与原委托回执成对保留：新复验
            # 证据覆盖它会使 evidence_sha256/checks 与回执不一致，
            # QA-FINAL 回填核验整组误判不可核验（2026-12-21 现场）。
            # 本次复验证据另存 reverified_verification_evidence。
            original_extra = dict(original_receipt.model_extra or {}) if original_receipt else {}
            if "verification_evidence" in original_extra:
                if extra.get("verification_evidence") != original_extra["verification_evidence"]:
                    extra["reverified_verification_evidence"] = extra.get("verification_evidence")
                extra["verification_evidence"] = original_extra["verification_evidence"]
                if "delegation_evidence_sha256" in original_extra:
                    extra["delegation_evidence_sha256"] = original_extra["delegation_evidence_sha256"]
            for key in ("merge_audit_receipt", "delegation", "release_receipt",
                        "backfill_original_authorization", "backfill_verification"):
                if key in original_extra and key not in extra:
                    extra[key] = original_extra[key]
            if original_receipt and (extra.get("release_receipt") or {}).get("task_evidence_sha256"):
                extra["reverified_task_evidence"] = {"l1": receipt.l1_reports, "l2": receipt.l2_reports}
                receipt = receipt.model_copy(update={"l1_reports": original_receipt.l1_reports,
                                                     "l2_reports": original_receipt.l2_reports})
            extra["reverified_at"] = reverified_at
            extra["reverify_base"] = outcome.integration_base
            self.store.update_package(
                project_id, spec_version, row["group_id"], row["package_sha256"],
                status=TotalPackageStatus.MERGED.value, failure=None,
                receipt={**receipt.model_dump(mode="json"), **extra},
            )
            self._emit(
                project_id, spec_version, EVENT_TOTAL_MERGE_VERIFIED,
                {"group_id": row["group_id"], "package_sha256": row["package_sha256"],
                 "reverify": True, "reverified_at": reverified_at},
            )
            self._maybe_auto_complete(project_id, spec_version)
            return MergeReceipt.model_validate({**receipt.model_dump(mode="json"), **extra})

        status = (
            TotalPackageStatus.SUSPENDED_REQ_DEFECT
            if outcome.verdict == "SUSPENDED_REQ_DEFECT"
            else TotalPackageStatus.REJECTED
        )
        receipt = self._receipt_from_outcome(
            row, outcome, status=status,
            merged_at=(original_receipt.merged_at if original_receipt else None),
        )
        receipt = receipt.model_copy(
            update={"candidate_commit": original_commit, "candidate_tree": row.get("candidate_tree")}
        )
        extra = dict(receipt.model_extra or {})
        original_extra = dict(original_receipt.model_extra or {}) if original_receipt else {}
        for key in ("release_receipt", "backfill_original_authorization", "backfill_verification"):
            if key in original_extra:
                extra[key] = original_extra[key]
        extra["reverified_at"] = reverified_at
        extra["reverify_failed"] = True
        self.store.update_package(
            project_id, spec_version, row["group_id"], row["package_sha256"],
            status=status.value,
            receipt={**receipt.model_dump(mode="json"), **extra},
            failure=outcome.failure.model_dump(mode="json") if outcome.failure else None,
        )
        self._emit(
            project_id, spec_version, EVENT_TOTAL_MERGE_REJECTED,
            {"group_id": row["group_id"], "package_sha256": row["package_sha256"],
             "status": status.value, "reverify": True,
             "code": outcome.failure.code if outcome.failure else None},
        )
        return MergeReceipt.model_validate({**receipt.model_dump(mode="json"), **extra})

    def _current_runner_env_digest(
        self,
        project_id: str,
        spec_version: str,
        basis: Optional[Dict[str, Any]] = None,
    ) -> str:
        env: Dict[str, Any] = {}
        if callable(self.seam_env_provider):
            try:
                env = dict(self.seam_env_provider(project_id, spec_version) or {})
            except Exception as exc:
                logger.warning("seam_env_provider failed (%s/%s): %s", project_id, spec_version, exc)
        if not env.get("build_smoke_config_sha256"):
            reg = (basis or {}).get("check_registry") or {}
            env["build_smoke_config_sha256"] = str(reg.get("check_config_sha256") or "")
        engine = str((basis or {}).get("engine") or "html")
        return compute_runner_env_digest(
            seam_runner_code_digest=str(env.get("seam_runner_code_digest") or _tm().seam_runner_code_digest()),
            build_smoke_config_sha256=str(env.get("build_smoke_config_sha256") or ""),
            harness_template_version=str(env.get("harness_template_version") or "harness/v1"),
            engine_toolchain_version=str(env.get("engine_toolchain_version") or f"{engine}/v1"),
        )

    def _seam_plan_context(self, project_id: str, spec_version: str) -> Optional[Dict[str, Any]]:
        plan = self._current_plan(project_id, spec_version)
        published = plan.get("published_plan")
        if not isinstance(published, dict):
            return None
        acceptance = published.get("acceptance") or {}
        basis = acceptance.get("acceptance_basis")
        if not isinstance(basis, dict):
            return None
        has_pub_cp = "seam_checkpoints" in published
        has_basis_cp = "seam_checkpoints" in basis
        if not has_pub_cp and not has_basis_cp:
            return None
        checkpoints = published.get("seam_checkpoints") if has_pub_cp else basis.get("seam_checkpoints")
        if has_pub_cp and not isinstance(checkpoints, list):
            if has_basis_cp and isinstance(basis.get("seam_checkpoints"), list):
                logger.warning(
                    "seam_checkpoints in published_plan malformed (type=%s), falling back to acceptance_basis [%s/%s]",
                    type(checkpoints).__name__, project_id, spec_version,
                )
                checkpoints = basis.get("seam_checkpoints")
            else:
                logger.warning(
                    "seam_checkpoints malformed (type=%s) in published_plan/acceptance_basis [%s/%s]",
                    type(checkpoints).__name__, project_id, spec_version,
                )
                return None
        if not isinstance(checkpoints, list) or not checkpoints:
            logger.warning(
                "seam_checkpoints present but empty or invalid (type=%s) [%s/%s]",
                type(checkpoints).__name__, project_id, spec_version,
            )
            return None
        basis_sha = str(acceptance.get("acceptance_basis_sha256") or "")
        if not basis_sha:
            logger.warning(
                "seam_checkpoints present but acceptance_basis_sha256 missing [%s/%s]",
                project_id, spec_version,
            )
            return None
        contract_summary = basis.get("seam_contract") or basis.get("acceptance_contract") or {}
        seam_clauses = list(contract_summary.get("seam_clauses") or [])
        return {
            "published_plan": published,
            "basis": basis,
            "basis_sha256": basis_sha,
            "checkpoints": checkpoints,
            "seam_clauses": seam_clauses,
            "runner_env_digest": self._current_runner_env_digest(project_id, spec_version, basis),
        }

    def _ready_seam_checkpoints(
        self,
        project_id: str,
        spec_version: str,
        checkpoints: Sequence[Dict[str, Any]],
        *,
        include_merged_group: Optional[str] = None,
    ) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
        packages = self.store.list_packages(project_id, spec_version)
        latest = self._latest_by_group(packages)
        merged_groups = {
            gid
            for gid, r in latest.items()
            if r.get("status") == TotalPackageStatus.MERGED.value
        }
        if include_merged_group:
            merged_groups.add(include_merged_group)
        revs = {
            gid: int((r.get("merge_revision") or 0))
            for gid, r in latest.items()
            if gid in merged_groups
        }
        ready: List[Dict[str, Any]] = []
        for cp in checkpoints:
            if not isinstance(cp, dict) or not cp.get("checkpoint_id"):
                continue
            triggers = [str(g) for g in (cp.get("trigger_groups") or [])]
            if not triggers or all(g in merged_groups for g in triggers):
                ready.append(cp)
        # An optional preview is redundant once its required full scan is ready.
        if any(cp.get("required", True) and cp.get("checkpoint_id") == STATIC_SEAM_CHECKPOINT_ID for cp in ready):
            ready = [cp for cp in ready if cp["checkpoint_id"] != STATIC_PREVIEW_ID or cp.get("required", True)]
        return ready, revs

    def _latest_session_bundle(
        self,
        project_id: str,
        spec_version: str,
        session: Any = None,
        bundle: Any = None,
    ) -> Tuple[Optional[SessionState], Optional[HandoffBundle]]:
        sess = _coerce_session(session)
        bund = _coerce_bundle(bundle)
        if sess is not None and bund is not None:
            return sess, bund
        for pkg in reversed(self.store.list_packages(project_id, spec_version)):
            payload = pkg.get("payload") or {}
            if sess is None and payload.get("session") is not None:
                sess = _coerce_session(payload.get("session"))
            if bund is None and payload.get("bundle") is not None:
                bund = _coerce_bundle(payload.get("bundle"))
            if sess is not None and bund is not None:
                break
        return sess, bund

    def _seam_evidence_dir(self, project_id: str, spec_version: str) -> Path:
        d = self._base_dir(project_id, spec_version) / "seam_evidence"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def list_seam_receipts(
        self,
        project_id: str,
        spec_version: str,
        *,
        current_head_only: bool = True,
    ) -> List[Dict[str, Any]]:
        integ = self.store.get_integration(project_id, spec_version) or {}
        if current_head_only:
            cur_tree = str(integ.get("head_tree") or "")
            if not cur_tree:
                return []
            return self.store.list_seam_receipts(
                project_id, spec_version, head_tree_sha256=cur_tree
            )
        return self.store.list_seam_receipts(project_id, spec_version)

    def run_pending_seams(
        self,
        project_id: str,
        spec_version: str,
        *,
        session: Any = None,
        bundle: Any = None,
        replay_cmd: Optional[str] = None,
        force_retry_failed: bool = False,
    ) -> List[Dict[str, Any]]:
        """Execute pending (or retryable) static seam checkpoints on the current head."""
        _validate_id(project_id, "project_id")
        _validate_id(spec_version, "spec_version")
        with self._lock_for(project_id, spec_version):
            seam_ctx = self._seam_plan_context(project_id, spec_version)
            if seam_ctx is None:
                return []
            integ = self.store.get_integration(project_id, spec_version)
            if not integ or not integ.get("head_commit") or not integ.get("head_tree"):
                return []
            cur_commit = str(integ["head_commit"])
            cur_tree = str(integ["head_tree"])
            basis_sha = seam_ctx["basis_sha256"]
            env_digest = seam_ctx["runner_env_digest"]
            self.store.supersede_old_head_seam_receipts(project_id, spec_version, cur_tree)
            ready, revs = self._ready_seam_checkpoints(
                project_id, spec_version, seam_ctx["checkpoints"]
            )
            if not ready:
                return []
            sess, bund = self._latest_session_bundle(
                project_id, spec_version, session=session, bundle=bundle
            )
            if sess is None or bund is None:
                return []
            git = self._git(project_id, spec_version)
            results: List[Dict[str, Any]] = []
            # Look for cached build_smoke ONLY on matching head_tree & runner_env_digest.
            cached_bs: Optional[Dict[str, Any]] = None
            for pkg in reversed(self.store.list_packages(project_id, spec_version)):
                if pkg.get("status") != TotalPackageStatus.MERGED.value:
                    continue
                rec = pkg.get("receipt") or {}
                if (
                    pkg.get("candidate_tree") == cur_tree
                    and isinstance(rec.get("build_smoke"), dict)
                    and rec.get("runner_env_digest") == env_digest
                ):
                    cached_bs = rec["build_smoke"]
                    break
            for cp in ready:
                cp_id = str(cp.get("checkpoint_id") or "")
                row, _ = self.store.ensure_seam_receipt_pending(
                    project_id,
                    spec_version,
                    cp_id,
                    cur_tree,
                    basis_sha,
                    env_digest,
                    head_commit=cur_commit,
                    group_revisions=revs,
                    retry_failed=force_retry_failed,
                )
                if row["status"] == SeamReceiptStatus.PASS.value:
                    results.append(row)
                    continue
                if row["status"] != SeamReceiptStatus.PENDING.value:
                    results.append(row)
                    continue
                checkout = self._verify_root(project_id, spec_version) / f"seam-{cp_id}-{cur_tree[:8]}"
                try:
                    if not git.create_worktree(checkout, cur_commit):
                        raise IntegrationError(
                            ERR_WORKTREE_CREATE, f"无法创建接缝校验工作树：{cp_id}", {"checkpoint_id": cp_id}
                        )
                    rework_attempt = self.store.seam_rework_attempts(
                        project_id, spec_version, cp_id, basis_sha, exclude_head_tree_sha256=cur_tree
                    )
                    # Stage G2-frozen seam scenarios if present in acceptance_basis/v3.
                    frozen_files = (
                        ((seam_ctx["basis"].get("scenario_approval") or {}).get("files")) or {}
                    )
                    approved_sc_digests: Optional[Dict[str, str]] = None
                    if isinstance(frozen_files, dict) and frozen_files:
                        approved_sc_digests = {}
                        for cl in seam_ctx["seam_clauses"]:
                            if cl.get("seam_tier") != "replay_scenario" or cl.get("deferred_reason"):
                                continue
                            for raw_rel in cl.get("scenario_paths") or []:
                                rel = str(raw_rel or "").replace("\\", "/").lstrip("./")
                                entry = frozen_files.get(rel)
                                if isinstance(entry, dict) and isinstance(entry.get("content"), str):
                                    approved_sc_digests[rel] = str(entry.get("sha256") or "")
                                    dst = checkout / rel
                                    if not dst.is_file():
                                        dst.parent.mkdir(parents=True, exist_ok=True)
                                        dst.write_bytes(entry["content"].encode("utf-8"))
                    effective_replay_cmd = replay_cmd
                    if not effective_replay_cmd:
                        harness = getattr(getattr(sess, "tech_profile", None), "runtime_harness", None) or {}
                        effective_replay_cmd = str(harness.get("scenario_replay") or "").strip() or None
                    pending_reqs = set()
                    if cp_id == STATIC_PREVIEW_ID and not cp.get("required", True):
                        for gid, group in seam_ctx["published_plan"]["groups"].items():
                            if gid not in revs:
                                for tid in group.get("task_ids", []):
                                    pending_reqs.add(getattr(sess.tasks.get(tid), "req_id", None) or tid)
                    seam_receipt = _tm().run_seam_checkpoint(
                        checkout,
                        pending_reqs=pending_reqs,
                        project_id=project_id,
                        spec_version=spec_version,
                        checkpoint=cp,
                        seam_clauses=seam_ctx["seam_clauses"],
                        head_commit=cur_commit,
                        head_tree_sha256=cur_tree,
                        acceptance_basis_sha256=basis_sha,
                        runner_env_digest=env_digest,
                        session=sess,
                        bundle=bund,
                        group_revisions=revs,
                        cached_build_smoke=cached_bs,
                        build_smoke_runner=self.seam_build_smoke_runner,
                        approved_scenario_digests=approved_sc_digests,
                        replay_cmd=effective_replay_cmd,
                        attempt=int(row.get("attempt") or 1),
                        rework_attempt=rework_attempt,
                        run_mode="REAL",
                    )
                    receipt_dict = seam_receipt.model_dump(mode="json")
                    ev_path = self._seam_evidence_dir(project_id, spec_version) / f"{seam_receipt.receipt_id}.json"
                    ev_path.write_text(
                        json.dumps(receipt_dict, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                        encoding="utf-8",
                    )
                    updated = self.store.record_seam_receipt_result(
                        project_id,
                        spec_version,
                        cp_id,
                        cur_tree,
                        basis_sha,
                        env_digest,
                        status=seam_receipt.status,
                        verdict=seam_receipt.verdict or "FAIL",
                        seam_runner_code_digest=seam_receipt.seam_runner_code_digest,
                        check_records=[r.model_dump(mode="json") for r in seam_receipt.check_records],
                        receipt=receipt_dict,
                        evidence_archive_path=seam_receipt.evidence_archive_path,
                        verified_at=seam_receipt.verified_at,
                        group_revisions=revs,
                        scenario_digests=seam_receipt.scenario_digests,
                    )
                    results.append(updated)
                    if seam_receipt.status == SeamReceiptStatus.PASS:
                        self._emit(
                            project_id, spec_version, EVENT_SEAM_VERIFY_PASSED,
                            {"checkpoint_id": cp_id, "receipt_id": seam_receipt.receipt_id,
                             "head_tree_sha256": cur_tree, "runner_env_digest": env_digest},
                        )
                    else:
                        self._emit(
                            project_id, spec_version, EVENT_SEAM_VERIFY_FAILED,
                            {"checkpoint_id": cp_id, "receipt_id": seam_receipt.receipt_id,
                             "head_tree_sha256": cur_tree, "runner_env_digest": env_digest,
                             "rework_attempt": rework_attempt,
                             "check_records": [r.model_dump(mode="json") for r in seam_receipt.check_records]},
                        )
                        total_failed_rounds = self.store.seam_rework_attempts(
                            project_id, spec_version, cp_id, basis_sha
                        )
                        if total_failed_rounds >= self.max_seam_rework_attempts:
                            self._emit(
                                project_id, spec_version, EVENT_SEAM_REWORK_LIMIT,
                                {"checkpoint_id": cp_id, "failed_rounds": total_failed_rounds,
                                 "max_seam_rework_attempts": self.max_seam_rework_attempts},
                            )
                finally:
                    git.remove_worktree(checkout)
            return results
