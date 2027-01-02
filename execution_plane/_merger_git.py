"""Baseline repo, package bookkeeping, completion gates, and crash recovery mixin for TotalMerger."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple
from uuid import uuid4

from se_contracts.contracts_builder import build_asset_schemas_contract, build_state_events_contract
from se_contracts.hashing import stable_json_sha256
from se_contracts.integration import (
    CHECK_VERSION,
    ERR_BASE_CHANGED,
    ERR_TOTAL_DIRTY_PACKAGES,
    ERR_TOTAL_NOT_COMPLETE,
    ERR_TOTAL_STATE_CONFLICT,
    EVENT_TOTAL_COMPLETION_DECLARED,
    EVENT_TOTAL_PACKAGE_MERGED,
    EVENT_TOTAL_PACKAGE_SUPERSEDED,
    EVENT_TOTAL_REJECTED,
    TOTAL_EVENT_SOURCE,
    TOTAL_MANIFEST_FILENAME,
    CompletionMode,
    CompletionRecord,
    IntegrationError,
    IntegrationSnapshot,
    MergeReceipt,
    PackageFailure,
    TotalIntegrationState,
    TotalPackageRef,
    TotalPackageStatus,
    candidate_ref_for,
)
from se_contracts.schemas import HandoffBundle, SessionState, StateEventsContract
from se_contracts.seam_governance import (
    ERR_SEAM_RECEIPTS_MISSING_OR_FAILED,
    ERR_SEAM_REWORK_LIMIT_REACHED,
    SeamReceiptStatus,
)
from se_contracts.write_scope import is_path_allowed

from ._merger_helpers import (
    _BLOCKING_STATUSES,
    _coerce_bundle,
    _coerce_session,
    _tm,
    _validate_id,
)
from .total_verify import VerifyOutcome

logger = logging.getLogger("execution_plane.total_merger")


class _TotalMergerGitMixin:
    """Repo baseline, package bookkeeping, completion blockers, and crash reconcile."""

    def _ensure_integration(
        self,
        project_id: str,
        spec_version: str,
        *,
        session: Optional[SessionState] = None,
        bundle: Optional[HandoffBundle] = None,
    ) -> Dict[str, Any]:
        repo = self.repo_path(project_id, spec_version)
        row = self.store.ensure_integration(project_id, spec_version, str(repo))
        git = self._git(project_id, spec_version)
        if (repo / ".git").exists():
            try:
                head = _tm().main_head(git)
            except IntegrationError:
                head = None
            if head:
                if row.get("head_commit") != head:
                    row = self.store.update_integration(
                        project_id, spec_version,
                        head_commit=head, head_tree=_tm().head_tree(git, head), repo_path=str(repo),
                    )
                return self._maybe_init_expected_groups(project_id, spec_version, row=row)
        self._init_baseline(project_id, spec_version, session=session, bundle=bundle)
        row = self.store.get_integration(project_id, spec_version) or row
        return self._maybe_init_expected_groups(project_id, spec_version, row=row)

    def _init_baseline(
        self,
        project_id: str,
        spec_version: str,
        *,
        session: Optional[SessionState] = None,
        bundle: Optional[HandoffBundle] = None,
    ) -> str:
        repo = self.repo_path(project_id, spec_version)
        repo.mkdir(parents=True, exist_ok=True)
        self._verify_root(project_id, spec_version).mkdir(parents=True, exist_ok=True)
        git = self._git(project_id, spec_version)
        if not (repo / ".git").exists():
            ok, _ = git._run_git(["init", "-b", "main"])
            if not ok:
                _tm().run_git(git, ["init"])
                git._run_git(["checkout", "-b", "main"])
        for key, value in (
            ("user.name", "SE Total Merger"),
            ("user.email", "total-merger@se.local"),
            ("core.autocrlf", "false"),
            ("core.quotepath", "false"),
        ):
            git._run_git(["config", key, value])

        sess, synthetic_session = _tm().ensure_session(project_id, spec_version, session)
        sess = sess.model_copy(deep=True)
        contracts_note = "session"
        if sess.state_events is None or sess.asset_schemas is None:
            if bundle is not None:
                contracts_note = "bundle-derived (se_contracts.contracts_builder)"
                if sess.state_events is None:
                    sess.state_events, _ = build_state_events_contract(bundle)
                if sess.asset_schemas is None:
                    sess.asset_schemas = build_asset_schemas_contract()
            else:
                contracts_note = "minimal synthetic (no session/bundle at baseline init)"
                if sess.state_events is None:
                    sess.state_events = StateEventsContract(source_sha256="0" * 64)
                if sess.asset_schemas is None:
                    sess.asset_schemas = build_asset_schemas_contract()
        self._manager.write_contracts_to_main(sess, workspace=repo)
        self._manager.regenerate_shared_generated_files(sess, workspace=repo)
        manifest = {
            "check_version": CHECK_VERSION,
            "project_id": project_id,
            "spec_version": spec_version,
            "packages": [],
            "baseline": {
                "initialized_at": _tm().utc_now_iso(),
                "contracts": contracts_note,
                "synthetic_session": synthetic_session,
            },
        }
        (repo / TOTAL_MANIFEST_FILENAME).write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        gitignore = repo / ".gitignore"
        if not gitignore.exists():
            gitignore.write_text(
                ".godot/\nnode_modules/\npackage-lock.json\n",
                encoding="utf-8",
            )
        _tm().run_git(git, ["add", "-A"])
        _tm().run_git(git, ["commit", "--allow-empty", "-m", f"[{spec_version}] total-integration baseline"])
        head = _tm().main_head(git)
        self.store.update_integration(
            project_id, spec_version,
            head_commit=head, head_tree=_tm().head_tree(git, head), repo_path=str(repo),
        )
        return head

    def _sync_head(self, project_id: str, spec_version: str) -> Tuple[Optional[str], Optional[str]]:
        git = self._git(project_id, spec_version)
        if not (git.repo_dir / ".git").exists():
            return None, None
        try:
            head = _tm().main_head(git)
        except IntegrationError:
            return None, None
        tree = _tm().head_tree(git, head)
        row = self.store.get_integration(project_id, spec_version)
        if row and (row.get("head_commit") != head or row.get("head_tree") != tree):
            self.store.update_integration(
                project_id, spec_version, head_commit=head, head_tree=tree
            )
        return head, tree

    @staticmethod
    def _ref(row: Dict[str, Any]) -> TotalPackageRef:
        return TotalPackageRef(
            project_id=row["project_id"],
            spec_version=row["spec_version"],
            group_id=row["group_id"],
            package_sha256=row["package_sha256"],
            candidate_id=row.get("candidate_id"),
            merge_revision=int(row.get("merge_revision") or 0),
            status=TotalPackageStatus(row["status"]),
            integration_base=row.get("integration_base"),
            candidate_commit=row.get("candidate_commit"),
            candidate_tree=row.get("candidate_tree"),
            attempt=int(row.get("attempt") or 0),
            submitted_at=row.get("submitted_at"),
            updated_at=row.get("updated_at"),
        )

    @staticmethod
    def _payload_dict(
        *,
        group_entry: Optional[Dict[str, Any]],
        artifacts: Optional[Dict[str, Any]],
        plan_groups: Optional[Dict[str, Any]],
        session: Optional[SessionState],
        bundle: Optional[HandoffBundle],
        submitted_by: str,
    ) -> Dict[str, Any]:
        return {
            "group_entry": group_entry,
            "artifacts": artifacts,
            "plan_groups": plan_groups,
            "session": session.model_dump(mode="json") if session is not None else None,
            "bundle": bundle.model_dump(mode="json") if bundle is not None else None,
            "submitted_by": submitted_by,
        }

    def _merge_payload(self, row: Dict[str, Any], incoming: Dict[str, Any]) -> Dict[str, Any]:
        """Fill/refresh stored payload parts from a later call; persist if changed."""
        stored = dict(row.get("payload") or {})
        if (row.get("receipt") or {}).get("release_receipt"):
            for key in ("group_entry", "artifacts"):
                if incoming.get(key) is not None and incoming[key] != stored.get(key):
                    if row.get("status") == TotalPackageStatus.DIRTY.value:
                        # DIRTY 复验以存量载荷为准：上游改版后授权/
                        # group_entry 变化是标脏的常态，不得在复验前
                        # 被不可变检查拦死（2026-12-21 波41 实证）。
                        incoming = {**incoming, key: None}
                        continue
                    raise IntegrationError(ERR_TOTAL_STATE_CONFLICT, "已经核验的候选授权及产物不可变。",
                                           {"group_id": row["group_id"], "field": key})
        changed = False
        for key, value in incoming.items():
            if value is not None and stored.get(key) != value:
                stored[key] = value
                changed = True
        if changed:
            row = self.store.update_package(
                row["project_id"], row["spec_version"], row["group_id"],
                row["package_sha256"], payload=stored,
            )
        else:
            row = {**row, "payload": stored}
        return row

    @staticmethod
    def _latest_by_group(packages: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
        latest: Dict[str, Dict[str, Any]] = {}
        for row in packages:  # list_packages is submitted_at ascending
            latest[row["group_id"]] = row
        return latest

    def _blockers(
        self, project_id: str, spec_version: str
    ) -> Tuple[Dict[str, List[str]], List[Dict[str, Any]]]:
        packages = self.store.list_packages(project_id, spec_version)
        blockers: Dict[str, List[str]] = {}
        for group_id, row in sorted(self._latest_by_group(packages).items()):
            if row["status"] in _BLOCKING_STATUSES:
                blockers.setdefault(row["status"], []).append(group_id)
        return blockers, packages

    def _manifest_payload(
        self,
        project_id: str,
        spec_version: str,
        *,
        merging: Optional[Dict[str, Any]] = None,
        merging_merged_at: Optional[str] = None,
        merging_mode: Optional[str] = None,
    ) -> Dict[str, Any]:
        packages = self.store.list_packages(project_id, spec_version)
        entries: Dict[str, Dict[str, Any]] = {}
        for row in packages:
            if row["status"] != TotalPackageStatus.MERGED.value:
                continue
            receipt = row.get("receipt") or {}
            entries[row["group_id"]] = {
                "group_id": row["group_id"],
                "package_sha256": row["package_sha256"],
                "candidate_id": row.get("candidate_id"),
                "candidate_commit": row.get("candidate_commit"),
                "merged_at": receipt.get("merged_at"),
                "verification_mode": receipt.get("verification_mode"),
            }
        if merging is not None:
            # The candidate cannot embed its own Git object ID. Its retained
            # ref resolves to the verified commit as soon as verification ends.
            entries[merging["group_id"]] = {
                "group_id": merging["group_id"],
                "package_sha256": merging["package_sha256"],
                "candidate_id": merging.get("candidate_id"),
                "candidate_ref": candidate_ref_for(merging["group_id"], merging["package_sha256"]),
                "merged_at": merging_merged_at or _tm().utc_now_iso(),
                "verification_mode": merging_mode,
            }
        return {
            "check_version": CHECK_VERSION,
            "project_id": project_id,
            "spec_version": spec_version,
            "rework_generation": self._rework_generation(self.store.get_integration(project_id, spec_version)),
            "packages": [entries[g] for g in sorted(entries)],
            "updated_at": _tm().utc_now_iso(),
        }

    def _receipt_from_outcome(
        self,
        row: Dict[str, Any],
        outcome: VerifyOutcome,
        *,
        status: TotalPackageStatus,
        merged_at: Optional[str] = None,
        promotion_pending: bool = False,
    ) -> MergeReceipt:
        verdict = {
            TotalPackageStatus.MERGED: "TECH_ACCEPTED",
            TotalPackageStatus.VERIFYING: "TECH_ACCEPTED",
            TotalPackageStatus.REJECTED: "TECH_REJECTED",
            TotalPackageStatus.SUSPENDED_REQ_DEFECT: "SUSPENDED_REQ_DEFECT",
            TotalPackageStatus.DIRTY: "TECH_ACCEPTED",
        }.get(status, "TECH_REJECTED")
        data: Dict[str, Any] = {
            "check_version": CHECK_VERSION,
            "verdict": verdict,
            "status": status,
            "project_id": row["project_id"],
            "spec_version": row["spec_version"],
            "group_id": row["group_id"],
            "candidate_id": row.get("candidate_id"),
            "package_sha256": row["package_sha256"],
            "merge_revision": int(row.get("merge_revision") or 0),
            "integration_base": outcome.integration_base,
            "candidate_commit": outcome.candidate_commit,
            "candidate_tree": outcome.candidate_tree,
            "tree_files": getattr(outcome, "tree_files", None),
            "managed_outputs": getattr(outcome, "managed_outputs", None),
            "verification": outcome.verification,
            "verification_mode": outcome.verification_mode,
            "merged_at": merged_at,
            "promotion_pending": promotion_pending,
            "failure": outcome.failure,
            "l1_reports": outcome.l1_reports,
            "l2_reports": outcome.l2_reports,
            "build_smoke": outcome.build_smoke,
            "build_smoke_log_path": outcome.build_smoke_log_path,
            "synthetic_context": outcome.synthetic_context,
        }
        if outcome.requirement_defects:
            data["requirement_defects"] = outcome.requirement_defects
        if getattr(outcome, "cross_scope_upstream_findings", None):
            data["cross_scope_upstream_findings"] = list(
                outcome.cross_scope_upstream_findings
            )
        if getattr(outcome, "delegation_evidence", None):
            # v6 delegated self-check evidence, persisted with the receipt
            # so the audit receipt can be minted at publish time (and
            # after a restart / human-approval hold).
            data["verification_evidence"] = outcome.delegation_evidence
            data["delegation_evidence_sha256"] = outcome.delegation_evidence_sha256
        return MergeReceipt(**data)

    @staticmethod
    def _stored_receipt(row: Dict[str, Any]) -> Optional[MergeReceipt]:
        receipt = row.get("receipt")
        if not isinstance(receipt, dict) or not receipt:
            return None
        try:
            return MergeReceipt.model_validate(receipt)
        except Exception:
            return None

    def _downstream_closure(
        self,
        project_id: str,
        spec_version: str,
        group_id: str,
        plan_groups: Optional[Dict[str, Any]],
    ) -> Tuple[Set[str], str]:
        """Groups depending (transitively) on group_id, + graph source note."""
        graph: Dict[str, List[str]] = {}
        source = "plan_groups"
        if plan_groups:
            for gid, entry in plan_groups.items():
                deps = (entry or {}).get("depends_on") or []
                graph[str(gid)] = [str(d) for d in deps]
        else:
            source = "group_entry.depends_on (direct+transitive over submitted packages only)"
            for row in self.store.list_packages(project_id, spec_version):
                entry = (row.get("payload") or {}).get("group_entry") or {}
                deps = entry.get("depends_on") or []
                if deps:
                    graph[row["group_id"]] = [str(d) for d in deps]
        dependents: Dict[str, List[str]] = {}
        for gid, deps in graph.items():
            for dep in deps:
                dependents.setdefault(dep, []).append(gid)
        seen: Set[str] = set()
        stack = list(dependents.get(group_id, []))
        while stack:
            current = stack.pop()
            if current in seen or current == group_id:
                continue
            seen.add(current)
            stack.extend(dependents.get(current, []))
        return seen, source

    def _after_merge_bookkeeping(
        self,
        project_id: str,
        spec_version: str,
        merged_row: Dict[str, Any],
        *,
        plan_groups: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Supersede older group packages, dirty merged downstream, auto-complete.

        P0-5 minimal early cutoff: a bootstrap/TECH revision whose
        interface surface is unchanged does not dirty downstream groups
        (they stay MERGED, delivery preserved); otherwise downstream is
        DIRTY with ``reverify_only`` evidence (re-verify, never
        re-produce).  See ``early_cutoff_decision`` for the boundary.
        """
        packages = self.store.list_packages(project_id, spec_version)
        superseded: List[str] = []
        superseded_rows: List[Dict[str, Any]] = []
        for row in packages:
            if (
                row["group_id"] == merged_row["group_id"]
                and row["package_sha256"] != merged_row["package_sha256"]
                and row["status"] in (TotalPackageStatus.MERGED.value, TotalPackageStatus.DIRTY.value)
            ):
                self.store.update_package(
                    project_id, spec_version, row["group_id"], row["package_sha256"],
                    status=TotalPackageStatus.SUPERSEDED.value, promotion_pending=False,
                )
                superseded.append(row["package_sha256"])
                superseded_rows.append(row)
                self._emit(
                    project_id, spec_version, EVENT_TOTAL_PACKAGE_SUPERSEDED,
                    {"group_id": row["group_id"], "package_sha256": row["package_sha256"],
                     "superseded_by": merged_row["package_sha256"]},
                )
        downstream, graph_source = self._downstream_closure(
            project_id, spec_version, merged_row["group_id"], plan_groups
        )
        dirtied: List[str] = []
        early_cutoff_groups: List[str] = []
        cutoff: Optional[Dict[str, Any]] = None
        merged_entry = (merged_row.get("payload") or {}).get("group_entry") or {}
        is_bootstrap = (
            str(merged_entry.get("group_kind") or "").lower() == "bootstrap"
            or merged_row["group_id"] == "TG-BOOTSTRAP-TECH"
            or any(str(t).startswith("TECH")
                   for t in (merged_entry.get("task_ids") or []))
        )
        if downstream and superseded_rows:
            published = self._current_plan(project_id, spec_version).get("published_plan") or {}
            basis = (published.get("acceptance") or {}).get("acceptance_basis") or {}
            if basis.get("acceptance_contract"):
                base = merged_row.get("integration_base")
                commit = merged_row.get("candidate_commit")
                cutoff = {"cutoff": False, "reason": "candidate_delta_unverified"}
                if base and commit:
                    try:
                        delta = _tm().run_git(self._git(project_id, spec_version), [
                            "diff", "--name-only", "--no-renames", base, commit, "--",
                            ".", f":(exclude){TOTAL_MANIFEST_FILENAME}"])
                        cutoff = {"cutoff": not bool(delta.strip()), "reason": "candidate_tree_delta",
                                  "base_commit": base, "candidate_commit": commit}
                    except IntegrationError:
                        pass
            elif is_bootstrap:
                cutoff = _tm().early_cutoff_decision(
                    superseded_rows[-1].get("payload"), merged_row.get("payload"))
        if downstream:
            latest = self._latest_by_group(self.store.list_packages(project_id, spec_version))
            for gid in sorted(downstream):
                row = latest.get(gid)
                if row and row["status"] == TotalPackageStatus.MERGED.value:
                    if cutoff and cutoff.get("cutoff"):
                        # Interface unchanged: keep MERGED, delivery intact.
                        early_cutoff_groups.append(gid)
                        continue
                    evidence: Dict[str, Any] = {
                        "check_id": "TOTAL.DIRTY",
                        "upstream_group": merged_row["group_id"],
                        "graph_source": graph_source,
                        # 复验清脏语义：下游只对新 head 复验，不重生产、
                        # 不清 delivery（service 层据此路由 receive 复验）。
                        "reverify_only": True,
                    }
                    if cutoff:
                        evidence["early_cutoff"] = cutoff
                    self.store.update_package(
                        project_id, spec_version, gid, row["package_sha256"],
                        status=TotalPackageStatus.DIRTY.value,
                        failure=PackageFailure(
                            code="TOTAL_DIRTY_DOWNSTREAM",
                            detail=f"上游组 {merged_row['group_id']} 已改版合流，本组须对新 head 复验（只复验、不重生产）。",
                            evidence=evidence,
                        ).model_dump(mode="json"),
                    )
                    dirtied.append(gid)
        if early_cutoff_groups:
            self._emit(
                project_id, spec_version, "total_early_cutoff",
                {"group_id": merged_row["group_id"],
                 "early_cutoff_groups": early_cutoff_groups,
                 "early_cutoff": cutoff},
            )
        integration = self.store.get_integration(project_id, spec_version) or {}
        if integration.get("state") == TotalIntegrationState.REWORK.value:
            self.store.update_integration(
                project_id, spec_version, state=TotalIntegrationState.COLLECTING.value
            )
        self._maybe_init_expected_groups(project_id, spec_version)
        self._maybe_auto_complete(project_id, spec_version)
        return {"superseded": superseded, "dirty_groups": dirtied,
                "early_cutoff_groups": early_cutoff_groups,
                "early_cutoff": cutoff, "graph_source": graph_source}

    def _maybe_auto_complete(self, project_id: str, spec_version: str) -> bool:
        row = self._maybe_init_expected_groups(project_id, spec_version)
        if not row or row.get("completion"):
            return False
        if row.get("state") == TotalIntegrationState.REWORK.value:
            # reject_total 后旧包仍是 MERGED（改版包合入时才 SUPERSEDED）：
            # 清单表面齐全也不能自动完成，否则 reconcile / run_qa_final 会
            # 在改版合入前于旧 head 上重组 completion、重跑 QA，静默跳过
            # 返工。改版合入的 _after_merge_bookkeeping 先把 REWORK 翻回
            # COLLECTING 再调本函数，故正常改版收尾不受影响。
            return False
        qa_report = row.get("qa_final_report")
        if isinstance(qa_report, dict):
            qa_passed = qa_report.get("passed")
            qa_verdict = str(qa_report.get("verdict") or "").strip().upper()
            if qa_passed is False or qa_verdict == "REJECT":
                cur_gen = self._rework_generation(row)
                try:
                    rep_gen = int(qa_report.get("rework_generation") or 0)
                except (TypeError, ValueError):
                    rep_gen = 0
                cur_head = str(row.get("head_commit") or "").strip()
                rep_head = str(qa_report.get("head_commit") or "").strip()
                same_head = (bool(cur_head) and cur_head == rep_head) or (not cur_head and not rep_head)
                if rep_gen == cur_gen and same_head:
                    # 当前 head 与当前返工代次已有一份未过期的失败终检报告：
                    # 必须停留在 COLLECTING 等待人工查看问题明细并 reject_total
                    # 或显式 declare_complete，严禁在 reconcile/启服时静默翻回
                    # QA_FINAL_RUNNING。
                    return False
        expected = row.get("expected_groups")
        if not expected:
            return False
        blockers, missing, merged_count = self._completion_blockers(project_id, spec_version)
        if blockers or missing or not merged_count:
            return False
        completion = CompletionRecord(
            mode=CompletionMode.MANIFEST, by=TOTAL_EVENT_SOURCE, at=_tm().utc_now_iso(),
            rework_generation=self._rework_generation(row),
        )
        self.store.update_integration(
            project_id, spec_version,
            completion=completion.model_dump(mode="json"),
            state=TotalIntegrationState.QA_FINAL_RUNNING.value,
        )
        self._emit(
            project_id, spec_version, EVENT_TOTAL_COMPLETION_DECLARED,
            {"mode": CompletionMode.MANIFEST.value, "by": TOTAL_EVENT_SOURCE,
             "expected_groups": list(expected)},
        )
        return True

    @staticmethod
    def _rework_generation(row: Optional[Dict[str, Any]]) -> int:
        try:
            return int((row or {}).get("rework_generation") or 0)
        except (TypeError, ValueError):
            return 0

    def invalidate_for_rework(
        self, project_id: str, spec_version: str, *, reason: str = "",
        rework_id: Optional[str] = None,
    ) -> int:
        """Bind a rework decision to the release gate (fix412 item 6).

        Bumps the rework generation and clears the completion record, so a
        QA-FINAL report produced before the rework -- even one bound to the
        same Git head -- no longer satisfies ``accept_total``.  Only a fresh
        completion + QA-FINAL under the new generation restores release.
        Returns the new generation (current one when already RELEASED or no
        integration row exists yet).
        """
        _validate_id(project_id, "project_id")
        _validate_id(spec_version, "spec_version")
        with self._lock_for(project_id, spec_version):
            row = self.store.get_integration(project_id, spec_version)
            if not row or row.get("state") == TotalIntegrationState.RELEASED.value:
                return self._rework_generation(row)
            generation = self._rework_generation(row) + 1
            fields: Dict[str, Any] = {
                "rework_generation": generation, "completion": None,
            }
            if row.get("completion") or row.get("state") in (
                TotalIntegrationState.QA_FINAL_RUNNING.value,
                TotalIntegrationState.AWAITING_TOTAL_ACCEPTANCE.value,
            ):
                fields["state"] = TotalIntegrationState.REWORK.value
            self.store.update_integration(project_id, spec_version, **fields)
            self._emit(
                project_id, spec_version, EVENT_TOTAL_REJECTED,
                {"reason": reason, "rework_id": rework_id,
                 "rework_generation": generation, "source": "rework_invalidation"},
            )
            logger.info(
                "total rework generation -> %s (%s/%s): %s",
                generation, project_id, spec_version, reason,
            )
            return generation

    def _invalidate_completion(self, project_id: str, spec_version: str, reason: str) -> None:
        row = self.store.get_integration(project_id, spec_version)
        if row and (row.get("completion") or row.get("state") in (
            TotalIntegrationState.QA_FINAL_RUNNING.value,
            TotalIntegrationState.AWAITING_TOTAL_ACCEPTANCE.value,
        )):
            self.store.update_integration(
                project_id, spec_version,
                completion=None, state=TotalIntegrationState.COLLECTING.value,
                rework_generation=self._rework_generation(row) + 1,
            )
            logger.info("total completion invalidated (%s/%s): %s", project_id, spec_version, reason)

    def _current_plan(self, project_id, spec_version):
        return (self.release_plan_provider(project_id, spec_version) if self.release_plan_provider else None) or {}

    @staticmethod
    def _planned_groups(plan):
        if not plan or plan.get("revoked"):
            return {}
        published = plan.get("published_plan")
        if not published:
            return plan.get("groups") or {}
        groups = published.get("groups") or {}
        return groups if set(groups) == set(plan.get("groups") or {}) else {}

    def _maybe_init_expected_groups(
        self,
        project_id: str,
        spec_version: str,
        *,
        row: Optional[Dict[str, Any]] = None,
        plan: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Persist expected_groups from the authoritative published plan when NULL.

        Only a non-revoked published plan with a valid group list is eligible.
        A previously persisted list (manual ``set_expected_groups`` override)
        is never overwritten.
        """
        row = row if row is not None else self.store.get_integration(project_id, spec_version)
        if not row or row.get("expected_groups") is not None:
            return row
        if plan is None:
            plan = self._current_plan(project_id, spec_version)
        if not isinstance(plan, dict) or plan.get("revoked") or not isinstance(plan.get("published_plan"), dict):
            return row
        planned = self._planned_groups(plan)
        if not isinstance(planned, dict) or not planned:
            return row
        try:
            groups = [_validate_id(str(gid), "expected_group") for gid in sorted(planned)]
        except IntegrationError:
            return row
        updated = self.store.update_integration(
            project_id, spec_version, expected_groups=groups
        )
        logger.info(
            "total expected_groups auto-initialized from published plan (%s/%s): %s",
            project_id, spec_version, groups,
        )
        return updated

    def set_expected_groups(
        self,
        project_id: str,
        spec_version: str,
        expected_groups: Optional[Sequence[str]],
    ) -> IntegrationSnapshot:
        _validate_id(project_id, "project_id")
        _validate_id(spec_version, "spec_version")
        if (not isinstance(expected_groups, (list, tuple)) or not expected_groups
                or not all(isinstance(g, str) for g in expected_groups)):
            raise IntegrationError(ERR_TOTAL_STATE_CONFLICT, "交付组清单必须为非空组 ID 数组。")
        groups = [_validate_id(g, "expected_group") for g in expected_groups]
        with self._lock_for(project_id, spec_version):
            plan = self._current_plan(project_id, spec_version)
            if self.require_published_plan and not _tm().is_mock_qa_config(self._qa_config(project_id)) and not plan.get("published_plan"):
                raise IntegrationError(ERR_TOTAL_STATE_CONFLICT, "正式完成范围须由 L2 发布计划确定。")
            planned = set(self._planned_groups(plan))
            if set(groups) != planned or len(groups) != len(planned):
                raise IntegrationError(ERR_TOTAL_STATE_CONFLICT, "交付组清单必须与完整执行计划一致。",
                                       {"missing_expected": sorted(planned - set(groups)),
                                        "unexpected_groups": sorted(set(groups) - planned)})
            self._ensure_integration(project_id, spec_version)
            self.store.update_integration(
                project_id, spec_version, expected_groups=groups
            )
            self._maybe_auto_complete(project_id, spec_version)
            return self._snapshot(project_id, spec_version)

    def _completion_blockers(
        self, project_id: str, spec_version: str
    ) -> Tuple[Dict[str, List[str]], List[str], int]:
        blockers, packages = self._blockers(project_id, spec_version)
        # The persisted list only opts into automatic completion. Without
        # an approved optional exemption every planned group must merge.
        plan = self._current_plan(project_id, spec_version)
        formal = self.require_published_plan and not _tm().is_mock_qa_config(self._qa_config(project_id))
        approved_scenarios = _tm().approved_scenario_files(plan.get("published_plan"))
        if formal and approved_scenarios is None:
            blockers["APPROVED_ACCEPTANCE_BASIS_REQUIRED"] = []
        expected = sorted(self._planned_groups(plan))
        if not expected:
            blockers["PLAN_UNAVAILABLE"] = []
            contract = None
        else:
            contract = None
            if not (formal and approved_scenarios is None):
                contract = self._release_contract(
                    project_id, spec_version, required=False, plan=plan
                )
                if formal and contract is None:
                    blockers["RELEASE_CONTRACT_REQUIRED"] = []
        if contract and plan.get("published_plan"):
            expected = contract.required_groups
            optional = set(contract.optional_groups)
            blockers = {status: [gid for gid in groups if gid not in optional]
                        for status, groups in blockers.items()}
            blockers = {status: groups for status, groups in blockers.items() if groups}
        latest = self._latest_by_group(packages)
        # One revised group can leave REWORK while other revoked groups
        # still point at their previous merged revisions.
        for gid, group in (plan.get("dispatched") or {}).items():
            # L2 已 TECH_ACCEPTED 当前合流包时，历史 rework_stop
            # （如缺回执收敛停止）已被接受结论 supersede，不得再
            # 阻断 declare_complete（波69 TG-M03 实证）。
            _audit = ((group.get("delivery") or {}).get("e8_audit") or {})
            _accepted = (_audit.get("status") == "TECH_ACCEPTED"
                         and _audit.get("package_sha256")
                         == (group.get("delivery") or {}).get("package_sha256"))
            if gid in expected and group.get("rework_stop") and not _accepted:
                blockers.setdefault("REWORK_STOPPED", []).append(gid)
            if gid in latest and any(item.get("package_sha256") == latest[gid]["package_sha256"]
                                     for item in group.get("revoked_deliveries") or []):
                del latest[gid]
        missing = [
            g for g in expected
            if (latest.get(g) or {}).get("status") != TotalPackageStatus.MERGED.value
        ]
        merged_count = sum(
            1 for r in latest.values() if r["status"] == TotalPackageStatus.MERGED.value
        )
        # v2.4 R3-3 / R5-2: verify independent seam ledger for current head & runner_env_digest.
        seam_ctx = self._seam_plan_context(project_id, spec_version)
        if seam_ctx is not None:
            required_cps = [
                cp for cp in seam_ctx["checkpoints"]
                if isinstance(cp, dict) and cp.get("required", True) is not False
            ]
            if required_cps:
                integ = self.store.get_integration(project_id, spec_version) or {}
                cur_tree = str(integ.get("head_tree") or "")
                missing_or_failed: List[str] = []
                limit_reached: List[str] = []
                for cp in required_cps:
                    cp_id = str(cp.get("checkpoint_id") or "")
                    rec = self.store.get_seam_receipt(
                        project_id,
                        spec_version,
                        cp_id,
                        cur_tree,
                        seam_ctx["basis_sha256"],
                        seam_ctx["runner_env_digest"],
                    ) if cur_tree else None
                    if rec is not None and rec.get("status") == SeamReceiptStatus.PASS.value:
                        continue
                    missing_or_failed.append(cp_id)
                    if rec is not None and rec.get("status") == SeamReceiptStatus.FAILED.value:
                        prior_failed = self.store.seam_rework_attempts(
                            project_id, spec_version, cp_id, seam_ctx["basis_sha256"]
                        )
                        if prior_failed >= self.max_seam_rework_attempts:
                            limit_reached.append(cp_id)
                if limit_reached:
                    blockers["SEAM_REWORK_LIMIT_REACHED"] = sorted(limit_reached)
                elif missing_or_failed:
                    blockers["SEAM_RECEIPTS_MISSING_OR_FAILED"] = sorted(missing_or_failed)
        return blockers, missing, merged_count

    def _raise_if_blocked(self, project_id: str, spec_version: str, action: str) -> None:
        blockers, missing, merged_count = self._completion_blockers(project_id, spec_version)
        dirty = blockers.get(TotalPackageStatus.DIRTY.value) or []
        seam_limit = blockers.get("SEAM_REWORK_LIMIT_REACHED") or []
        seam_missing = blockers.get("SEAM_RECEIPTS_MISSING_OR_FAILED") or []
        other = {
            k: v
            for k, v in blockers.items()
            if k not in (TotalPackageStatus.DIRTY.value, "SEAM_REWORK_LIMIT_REACHED", "SEAM_RECEIPTS_MISSING_OR_FAILED")
        }
        if seam_limit and not other and not dirty and not missing:
            raise IntegrationError(
                ERR_SEAM_REWORK_LIMIT_REACHED,
                f"{action} 前置不满足：接缝检查点连续返工达上限 {seam_limit}，请人工升级或导出 change_request/v2。",
                {"blocking_checkpoints": seam_limit, "blockers": blockers},
            )
        if seam_missing and not other and not dirty and not missing:
            raise IntegrationError(
                ERR_SEAM_RECEIPTS_MISSING_OR_FAILED,
                f"{action} 前置不满足：当前 head 缺少必需的接缝 PASS 回执 {seam_missing}。",
                {"blocking_checkpoints": seam_missing, "blockers": blockers},
            )
        if dirty and not other and not missing and not seam_missing and not seam_limit:
            raise IntegrationError(
                ERR_TOTAL_DIRTY_PACKAGES,
                f"{action} 前置不满足：下游组标脏待复验 {dirty}。",
                {"blocking_groups": dirty, "blockers": blockers},
            )
        if blockers or missing or merged_count == 0:
            raise IntegrationError(
                ERR_TOTAL_NOT_COMPLETE,
                f"{action} 前置不满足：阻塞组 {blockers}，清单未合流 {missing}"
                + ("，尚无已合流包。" if merged_count == 0 else "。"),
                {"blocking_groups": sorted({g for gs in blockers.values() for g in gs}),
                 "blockers": blockers, "missing_expected": missing,
                 "merged_count": merged_count},
            )

    def declare_complete(
        self, project_id: str, spec_version: str, *, declared_by: str
    ) -> IntegrationSnapshot:
        _validate_id(project_id, "project_id")
        _validate_id(spec_version, "spec_version")
        with self._lock_for(project_id, spec_version):
            row = self._ensure_integration(project_id, spec_version)
            if row.get("state") == TotalIntegrationState.RELEASED.value:
                raise IntegrationError(
                    ERR_TOTAL_STATE_CONFLICT, "总工程已 RELEASED。", {"state": row.get("state")}
                )
            if row.get("state") == TotalIntegrationState.REWORK.value:
                raise IntegrationError(ERR_TOTAL_NOT_COMPLETE, "打回后须先合入返工包。")
            self._raise_if_blocked(project_id, spec_version, "declare_complete")
            existing = row.get("completion")
            if existing and int(existing.get("rework_generation") or 0) == self._rework_generation(row):
                return self._snapshot(project_id, spec_version)
            # A completion from an older rework generation is stale: fall
            # through and record a fresh one under the current generation.
            completion = CompletionRecord(
                mode=CompletionMode.DECLARED, by=declared_by, at=_tm().utc_now_iso(),
                rework_generation=self._rework_generation(row),
            )
            self.store.update_integration(
                project_id, spec_version,
                completion=completion.model_dump(mode="json"),
                state=TotalIntegrationState.QA_FINAL_RUNNING.value,
            )
            self._emit(
                project_id, spec_version, EVENT_TOTAL_COMPLETION_DECLARED,
                {"mode": CompletionMode.DECLARED.value, "by": declared_by},
            )
            return self._snapshot(project_id, spec_version)

    def reconcile(self, project_id: str, spec_version: str, *, session=None, bundle=None) -> IntegrationSnapshot:
        _validate_id(project_id, "project_id")
        _validate_id(spec_version, "spec_version")
        sess = _coerce_session(session)
        bund = _coerce_bundle(bundle)
        with self._lock_for(project_id, spec_version):
            self._ensure_integration(project_id, spec_version, session=sess, bundle=bund)
            git = self._git(project_id, spec_version)
            # Clean stale verify worktrees (§8).
            verify_root = self._verify_root(project_id, spec_version)
            if verify_root.is_dir():
                for entry in list(verify_root.iterdir()):
                    if entry.is_dir():
                        git.remove_worktree(entry)
            git._run_git(["worktree", "prune"])
            head_commit, _tree = self._sync_head(project_id, spec_version)

            for row in self.store.list_packages(project_id, spec_version):
                status = row["status"]
                try:
                    if status == TotalPackageStatus.VERIFYING.value and row.get("candidate_commit") and (
                            row.get("promotion_pending")
                            or (head_commit and _tm().is_ancestor(git, row["candidate_commit"], head_commit))):
                        if head_commit and _tm().is_ancestor(git, row["candidate_commit"], head_commit):
                            self._publish_pending(project_id, spec_version, row, approved_by=None)
                        elif row.get("promotion_pending") and self.require_human_approval:
                            pass  # human-approval hold: reconcile must not fast-forward
                        elif row.get("integration_base") == head_commit:
                            self._publish_pending(project_id, spec_version, row, approved_by=None)
                        else:
                            failure = PackageFailure(
                                code=ERR_BASE_CHANGED,
                                detail="重启恢复：候选基线已漂移，须重新合流。",
                                evidence={"expected": row.get("integration_base"),
                                          "actual": head_commit, "check_id": "PACKAGE.GIT_TREE"},
                            )
                            receipt = self._stored_receipt(row)
                            if receipt is not None:
                                receipt = receipt.model_copy(update={
                                    "status": TotalPackageStatus.REJECTED,
                                    "verdict": "TECH_REJECTED",
                                    "merged_at": None,
                                    "promotion_pending": False,
                                    "failure": failure,
                                })
                            self.store.update_package(
                                project_id, spec_version, row["group_id"], row["package_sha256"],
                                status=TotalPackageStatus.REJECTED.value, promotion_pending=False,
                                receipt=receipt.model_dump(mode="json") if receipt else row.get("receipt"),
                                failure=failure.model_dump(mode="json"),
                            )
                    elif status == TotalPackageStatus.VERIFYING.value:
                        self.store.update_package(
                            project_id, spec_version, row["group_id"], row["package_sha256"],
                            status=TotalPackageStatus.QUEUED.value,
                            attempt=int(row.get("attempt") or 0) + 1, failure=None,
                        )
                    elif status == TotalPackageStatus.MERGED.value and row.get("candidate_commit") and head_commit:
                        if not _tm().is_ancestor(git, row["candidate_commit"], head_commit):
                            self.store.update_package(
                                project_id, spec_version, row["group_id"], row["package_sha256"],
                                status=TotalPackageStatus.DIRTY.value,
                                failure=PackageFailure(
                                    code=ERR_BASE_CHANGED,
                                    detail="重启恢复：已合流候选不在总工程 head 历史中，标脏待复验。",
                                    evidence={"candidate_commit": row["candidate_commit"],
                                              "head_commit": head_commit,
                                              "check_id": "PACKAGE.GIT_TREE"},
                                ).model_dump(mode="json"),
                            )
                except IntegrationError as exc:
                    # Machine trouble during recovery: leave state as-is for the
                    # next reconcile; never wedge the snapshot path.
                    logger.warning(
                        "reconcile package %s failed (%s): %s", row["group_id"], exc.code, exc
                    )
            head_commit, _tree = self._sync_head(project_id, spec_version)
            row = self.store.get_integration(project_id, spec_version) or {}
            if row.get("state") == TotalIntegrationState.QA_FINAL_RUNNING.value and not row.get("completion"):
                self.store.update_integration(
                    project_id, spec_version, state=TotalIntegrationState.COLLECTING.value
                )
            if row.get("state") == TotalIntegrationState.AWAITING_TOTAL_ACCEPTANCE.value:
                report = row.get("qa_final_report") or {}
                if report.get("head_commit") != head_commit:
                    self.store.update_integration(
                        project_id, spec_version, completion=None,
                        state=TotalIntegrationState.COLLECTING.value,
                    )
            # v2.4 R5-2: recover pending/missing seams after crash window B
            # (or after Phase 3 replay in window A).
            try:
                self.run_pending_seams(project_id, spec_version, session=sess, bundle=bund)
            except Exception as exc:
                logger.warning("reconcile run_pending_seams failed (%s/%s): %s", project_id, spec_version, exc)
            self._maybe_init_expected_groups(project_id, spec_version)
            self._maybe_auto_complete(project_id, spec_version)
            return self._snapshot(project_id, spec_version)

    def read_parent_verified_blobs(
        self,
        project_id: str,
        parent_version: str,
        *,
        source_group_id: str,
        candidate_commit: Optional[str],
        file_hashes: Dict[str, str],
        allowed_scope: Sequence[str],
        managed_audit_out: Optional[Dict[str, Dict[str, Any]]] = None,
        managed_outputs_out: Optional[Set[str]] = None,
    ) -> Tuple[Dict[str, bytes], str, str]:
        """Read and SHA-256-verify reused task files from a MERGED parent_version repo.

        Returns ``(path_to_bytes, verified_commit, parent_verification_mode)``.
        Raises ``IntegrationError`` on any unmerged group, non-ancestor commit,
        write-scope violation, missing file, or SHA-256 mismatch (never fake-greens).
        """
        _validate_id(project_id, "project_id")
        _validate_id(parent_version, "parent_version")
        _validate_id(source_group_id, "source_group_id")
        if not isinstance(file_hashes, dict) or not file_hashes:
            raise IntegrationError(
                ERR_TOTAL_STATE_CONFLICT,
                f"复用任务缺少 file_hashes 凭证 (parent={parent_version}, group={source_group_id})。",
            )
        scope = [str(p) for p in (allowed_scope or []) if str(p).strip()]
        if not scope:
            raise IntegrationError(
                ERR_TOTAL_STATE_CONFLICT,
                f"复用任务缺少授权写域 (parent={parent_version}, group={source_group_id})。",
            )
        parent_repo = self.repo_path(project_id, parent_version)
        if not (parent_repo / ".git").exists():
            raise IntegrationError(
                ERR_TOTAL_STATE_CONFLICT,
                f"父版本 {parent_version} 总工程仓库不存在，无法物化复用基线。",
                {"parent_version": parent_version, "source_group_id": source_group_id},
            )
        parent_pkg = self.store.find_package(
            project_id,
            parent_version,
            source_group_id,
            statuses=[TotalPackageStatus.MERGED.value],
        )
        if parent_pkg is None:
            raise IntegrationError(
                ERR_TOTAL_STATE_CONFLICT,
                f"父版本 {parent_version} 未合流来源组 {source_group_id}（禁止复用 solo_only/未合流产物）。",
                {"parent_version": parent_version, "source_group_id": source_group_id},
            )
        parent_git = self._git(project_id, parent_version)
        parent_head = _tm().main_head(parent_git)
        commit_ref = str(candidate_commit or parent_pkg.get("candidate_commit") or "").strip()
        if not commit_ref or not _tm().is_ancestor(parent_git, commit_ref, parent_head):
            raise IntegrationError(
                ERR_TOTAL_STATE_CONFLICT,
                f"父版本 {parent_version} 复用提交 {commit_ref or '<empty>'} 不在主分支历史中。",
                {"parent_version": parent_version, "candidate_commit": commit_ref, "parent_head": parent_head},
            )
        parent_receipt = (
            parent_pkg.get("receipt") if isinstance(parent_pkg.get("receipt"), dict) else {}
        )
        parent_tree_files = parent_pkg.get("tree_files") if isinstance(parent_pkg.get("tree_files"), dict) else (
            parent_receipt.get("tree_files")
            if isinstance(parent_receipt.get("tree_files"), dict)
            else {}
        )
        raw_parent_managed = (
            parent_pkg.get("managed_outputs")
            if parent_pkg.get("managed_outputs") is not None
            else parent_receipt.get("managed_outputs")
        )
        if isinstance(raw_parent_managed, dict):
            parent_managed = {
                str(path) for path in raw_parent_managed.keys() if str(path)
            }
        elif isinstance(raw_parent_managed, (list, tuple, set)):
            parent_managed = {str(path) for path in raw_parent_managed if str(path)}
        else:
            parent_managed = set()
        if managed_outputs_out is not None:
            managed_outputs_out.update(parent_managed)
        blobs: Dict[str, bytes] = {}
        for rel_path, expected_sha in sorted(file_hashes.items()):
            norm_path = str(rel_path).replace("\\", "/").lstrip("./")
            if not is_path_allowed(norm_path, scope):
                raise IntegrationError(
                    "ERR_CARRIED_SCOPE_VIOLATION",
                    f"复用文件路径越界: {norm_path} 不在写域 {scope} 内。",
                    {"path": norm_path, "write_scope": scope},
                )
            raw = _tm()._git_bytes(parent_git, ["show", f"{commit_ref}:{norm_path}"])
            actual_sha = hashlib.sha256(raw).hexdigest()
            if actual_sha != str(expected_sha):
                # Historical compatibility: an older E8 receipt recorded the
                # pre-merge artifact hash for a TotalMerger-managed file
                # (e.g. game/package.json normalized by harness injection).
                # Accept ONLY when the path is explicitly a parent managed
                # output AND the actual parent Git blob strictly equals the
                # parent package's authoritative post-merge tree_files hash
                # (tampered parent blobs still fail closed).
                parent_tree_sha = str(parent_tree_files.get(norm_path) or "")
                if (
                    norm_path in parent_managed
                    and parent_tree_sha
                    and actual_sha == parent_tree_sha
                ):
                    if managed_audit_out is not None:
                        managed_audit_out[norm_path] = {
                            "path": norm_path,
                            "declared_expected_sha256": str(expected_sha),
                            "parent_merged_sha256": actual_sha,
                            "parent_tree_files_sha256": parent_tree_sha,
                            "reason": "parent_managed_output_premerge_hash_compat",
                        }
                else:
                    raise IntegrationError(
                        "ERR_CARRIED_HASH_MISMATCH",
                        f"复用基线文件哈希不匹配: {norm_path} (expected={expected_sha}, actual={actual_sha})。",
                        {
                            "path": norm_path,
                            "expected": expected_sha,
                            "actual": actual_sha,
                            "parent_managed_output": norm_path in parent_managed,
                            "parent_tree_files_sha256": parent_tree_sha or None,
                        },
                    )
            blobs[norm_path] = raw
        parent_receipt = parent_pkg.get("receipt") if isinstance(parent_pkg.get("receipt"), dict) else {}
        vmode = str(parent_receipt.get("verification_mode") or "real")
        return blobs, commit_ref, vmode

    def materialize_carried_group(
        self,
        project_id: str,
        spec_version: str,
        *,
        parent_version: str,
        group_id: str,
        group_entry: Dict[str, Any],
        carried_reused_tasks: Dict[str, Dict[str, Any]],
        plan_groups: Optional[Dict[str, Any]] = None,
        session: Optional[SessionState] = None,
        bundle: Optional[HandoffBundle] = None,
        authorization_id: Optional[str] = None,
        revision_seq: int = 1,
        package_sha256: Optional[str] = None,
        candidate_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Controlled cross-version baseline materialization for a fully reused group.

        Copies ONLY SHA-256-verified files within each reused task's authorized
        write scope from ``parent_version``'s merged total-integration Git repo
        into ``spec_version``'s repo, commits with a genuine ``release_receipt``,
        records ``MERGED`` in ``total_packages``, and returns a signed-digest
        ``carried_merge_receipt``.
        """
        _validate_id(project_id, "project_id")
        _validate_id(spec_version, "spec_version")
        _validate_id(parent_version, "parent_version")
        _validate_id(group_id, "group_id")
        if parent_version == spec_version:
            raise IntegrationError(
                ERR_TOTAL_STATE_CONFLICT,
                f"复用基线物化拒绝同版本自引用: {spec_version}",
            )
        if not isinstance(carried_reused_tasks, dict) or not carried_reused_tasks:
            raise IntegrationError(
                ERR_TOTAL_STATE_CONFLICT,
                f"复用基线物化缺少 carried_reused_tasks: {group_id}",
            )
        sess = _coerce_session(session)
        bund = _coerce_bundle(bundle)
        auth_id = str(authorization_id or uuid4())

        with self._lock_for(project_id, spec_version):
            # Step 1: Verify EVERY parent file BEFORE touching target_repo.
            verified_blobs: Dict[str, Tuple[str, bytes, str]] = {}
            verified_file_hashes: Dict[str, str] = {}
            parent_vmodes: Set[str] = set()
            managed_audit: Dict[str, Dict[str, Any]] = {}
            parent_managed_outputs: Set[str] = set()
            policies = group_entry.get("item_policies") if isinstance(group_entry.get("item_policies"), dict) else {}
            for tid, cred in sorted(carried_reused_tasks.items()):
                if not isinstance(cred, dict):
                    raise IntegrationError(ERR_TOTAL_STATE_CONFLICT, f"无效复用凭证: {tid}")
                source_gid = str(cred.get("source_group_id") or group_id)
                pol_scope = (policies.get(tid) or {}).get("write_scope") if isinstance(policies.get(tid), dict) else None
                cred_scope = cred.get("write_scope")
                allowed_scope = list(pol_scope or cred_scope or [])
                blobs, _verified_commit, vmode = self.read_parent_verified_blobs(
                    project_id,
                    parent_version,
                    source_group_id=source_gid,
                    candidate_commit=cred.get("candidate_commit"),
                    file_hashes=cred.get("file_hashes") or {},
                    allowed_scope=allowed_scope,
                    managed_audit_out=managed_audit,
                    managed_outputs_out=parent_managed_outputs,
                )
                parent_vmodes.add(vmode)
                for norm_path, raw in blobs.items():
                    sha = hashlib.sha256(raw).hexdigest()
                    if norm_path in verified_blobs and verified_blobs[norm_path][2] != sha:
                        raise IntegrationError(
                            "ERR_CARRIED_PATH_CONFLICT",
                            f"复用基线物化存在路径冲突: {norm_path}",
                        )
                    verified_blobs[norm_path] = (tid, raw, sha)
                    verified_file_hashes[norm_path] = sha

            pkg_sha = str(
                package_sha256
                or stable_json_sha256({
                    "carried_from_spec": parent_version,
                    "group_id": group_id,
                    "verified_file_hashes": verified_file_hashes,
                })
            )
            existing = self.store.get_package(project_id, spec_version, group_id, pkg_sha)
            if existing is not None and existing.get("status") == TotalPackageStatus.MERGED.value:
                stored_carried = (existing.get("receipt") or {}).get("carried_merge_receipt")
                if isinstance(stored_carried, dict) and stored_carried.get("from_spec_version") == parent_version:
                    return {
                        "carried_merge_receipt": stored_carried,
                        "package_sha256": pkg_sha,
                        "candidate_id": existing.get("candidate_id"),
                        "idempotent": True,
                    }

            # Step 2: Ensure target repo baseline exists & snapshot old_head.
            self._ensure_integration(project_id, spec_version, session=sess, bundle=bund)
            repo = self.repo_path(project_id, spec_version)
            target_git = self._git(project_id, spec_version)
            old_head = _tm().main_head(target_git)
            existing_packages = self.store.list_packages(project_id, spec_version)
            prev_writers = _tm().previous_writers(target_git, old_head, existing_packages)

            # Build declared artifact metadata (recording base_sha256 for any existing baseline file).
            by_tid_files: Dict[str, List[Dict[str, Any]]] = {tid: [] for tid in sorted(carried_reused_tasks)}
            for norm_path in sorted(verified_blobs):
                tid, raw, sha = verified_blobs[norm_path]
                before_sha = _tm()._blob_digest(target_git, old_head, norm_path)
                entry_meta: Dict[str, Any] = {
                    "path": norm_path,
                    "sha256": sha,
                    "bytes": len(raw),
                }
                if before_sha is not None:
                    entry_meta["base_sha256"] = before_sha
                by_tid_files[tid].append(entry_meta)
            artifacts_payload = {
                tid: {
                    "artifact_id": tid,
                    "version": 1,
                    "files": files_list,
                }
                for tid, files_list in by_tid_files.items()
            }

            cand_id = str(candidate_id or uuid4())
            merged_at = _tm().utc_now_iso()
            vmode = "mock" if "mock" in parent_vmodes else (next(iter(parent_vmodes)) if parent_vmodes else "real")
            current_plan = self._current_plan(project_id, spec_version)
            group_entry_copy = dict(group_entry)
            if not group_entry_copy.get("release_authorization"):
                group_entry_copy["release_authorization"] = {
                    "authorization_id": auth_id,
                    "revision_seq": int(revision_seq),
                    "graph_sha256": current_plan.get("graph_sha256"),
                    "carried_from_spec": parent_version,
                }

            # Step 3: Materialize verified files, regenerate connectors & manifest, commit atomically.
            try:
                for norm_path in sorted(verified_blobs):
                    _tid, raw, _sha = verified_blobs[norm_path]
                    dest = (repo / norm_path).resolve()
                    if not dest.is_relative_to(repo.resolve()):
                        raise IntegrationError("ERR_CARRIED_SCOPE_VIOLATION", f"非法目标路径: {norm_path}")
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(raw)

                sess_eff, _synthetic = _tm().ensure_session(project_id, spec_version, sess)
                self._manager.regenerate_shared_generated_files(sess_eff, workspace=repo)
                manifest_obj = self._manifest_payload(
                    project_id,
                    spec_version,
                    merging={"group_id": group_id, "package_sha256": pkg_sha, "candidate_id": cand_id},
                    merging_merged_at=merged_at,
                    merging_mode=vmode,
                )
                (repo / TOTAL_MANIFEST_FILENAME).write_text(
                    json.dumps(manifest_obj, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8",
                )
                _tm().run_git(target_git, ["add", "-A"])
                _tm().run_git(
                    target_git,
                    ["commit", "--allow-empty", "-m", f"[{spec_version}] carry reused baseline {group_id} from {parent_version}"],
                )
                new_head = _tm().main_head(target_git)
                new_tree = _tm().head_tree(target_git, new_head)
                tree_files = _tm().tree_files_of_commit(target_git, new_head)

                managed_outputs = sorted(set(
                    [p for p in (TOTAL_MANIFEST_FILENAME, *_tm().GENERATED_PATHS)
                     if p in tree_files]
                    + [p for p in parent_managed_outputs if p in tree_files]
                ))
                verification = [
                    {
                        "check_id": "CARRIED.BASELINE.HASH",
                        "result": "PASS",
                        "detail": (
                            f"从 {parent_version} 验真物化 {len(verified_file_hashes)} 个复用文件"
                            + (
                                f"；受管文件历史预合流哈希兼容 {len(managed_audit)} 项"
                                if managed_audit else ""
                            )
                        ),
                        **({"evidence": {
                            "managed_output_authority_fallbacks": dict(managed_audit)
                        }} if managed_audit else {}),
                    }
                ]
                outcome = VerifyOutcome(
                    verdict="TECH_ACCEPTED",
                    integration_base=old_head,
                    candidate_commit=new_head,
                    candidate_tree=new_tree,
                    tree_files=tree_files,
                    managed_outputs=managed_outputs,
                    verification=verification,
                    verification_mode=vmode,
                    synthetic_context=False,
                )
                row_stub = {
                    "project_id": project_id,
                    "spec_version": spec_version,
                    "group_id": group_id,
                    "package_sha256": pkg_sha,
                    "candidate_id": cand_id,
                    "merge_revision": 1,
                    "integration_base": old_head,
                    "candidate_commit": new_head,
                    "candidate_tree": new_tree,
                }
                contract = self._release_contract(project_id, spec_version, required=False, plan=current_plan)
                release_receipt = _tm().build_candidate_receipt(
                    target_git,
                    row_stub,
                    outcome,
                    group_entry_copy,
                    artifacts_payload,
                    set(),
                    prev_writers,
                    contract=contract,
                )
            except Exception:
                # Roll back repo cleanly to old_head on any error before DB persistence.
                target_git._run_git(["reset", "--hard", old_head])
                target_git._run_git(["clean", "-fd"])
                raise

            receipt_body = {
                "schema_version": "carried_merge_receipt/v1",
                "project_id": project_id,
                "spec_version": spec_version,
                "from_spec_version": parent_version,
                "group_id": group_id,
                "authorization_id": auth_id,
                "revision_seq": int(revision_seq),
                "candidate_id": cand_id,
                "package_sha256": pkg_sha,
                "reused_task_ids": sorted(carried_reused_tasks.keys()),
                "integration_base": old_head,
                "candidate_commit": new_head,
                "candidate_tree": new_tree,
                "verified_file_hashes": dict(verified_file_hashes),
                "tree_files": dict(tree_files),
                "managed_outputs": list(managed_outputs),
                "managed_output_authority_fallbacks": dict(managed_audit),
                "merged_at": merged_at,
                "verification_mode": vmode,
            }
            carried_merge_receipt = {
                **receipt_body,
                "receipt_sha256": stable_json_sha256(receipt_body),
            }
            merge_receipt = self._receipt_from_outcome(
                row_stub,
                outcome,
                status=TotalPackageStatus.MERGED,
                merged_at=merged_at,
                promotion_pending=False,
            )
            receipt_dict = merge_receipt.model_dump(mode="json")
            receipt_dict["release_receipt"] = release_receipt
            receipt_dict["carried_merge_receipt"] = carried_merge_receipt
            receipt_dict["carried_from_spec"] = parent_version

            payload_obj = self._payload_dict(
                group_entry=group_entry_copy,
                artifacts=artifacts_payload,
                plan_groups=plan_groups,
                session=sess,
                bundle=bund,
                submitted_by="carried_baseline",
            )
            pkg_record = {
                "project_id": project_id,
                "spec_version": spec_version,
                "group_id": group_id,
                "package_sha256": pkg_sha,
                "candidate_id": cand_id,
                "merge_revision": 1,
                "status": TotalPackageStatus.MERGED.value,
                "integration_base": old_head,
                "candidate_commit": new_head,
                "candidate_tree": new_tree,
                "receipt": receipt_dict,
                "failure": None,
                "payload": payload_obj,
                "promotion_pending": False,
                "attempt": 1,
            }
            row_saved, created = self.store.insert_package(pkg_record)
            if not created:
                row_saved = self.store.update_package(
                    project_id,
                    spec_version,
                    group_id,
                    pkg_sha,
                    candidate_id=cand_id,
                    merge_revision=1,
                    status=TotalPackageStatus.MERGED.value,
                    integration_base=old_head,
                    candidate_commit=new_head,
                    candidate_tree=new_tree,
                    receipt=receipt_dict,
                    failure=None,
                    payload=payload_obj,
                    promotion_pending=False,
                )
            self.store.update_integration(
                project_id,
                spec_version,
                head_commit=new_head,
                head_tree=new_tree,
            )
            self._emit(
                project_id,
                spec_version,
                EVENT_TOTAL_PACKAGE_MERGED,
                {
                    "group_id": group_id,
                    "package_sha256": pkg_sha,
                    "candidate_id": cand_id,
                    "candidate_commit": new_head,
                    "carried_from_spec": parent_version,
                    "carried_baseline": True,
                },
            )
            self._after_merge_bookkeeping(
                project_id,
                spec_version,
                row_saved,
                plan_groups=plan_groups,
            )
            return {
                "carried_merge_receipt": carried_merge_receipt,
                "package_sha256": pkg_sha,
                "candidate_id": cand_id,
                "idempotent": False,
            }
