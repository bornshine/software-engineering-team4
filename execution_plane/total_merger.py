"""Total-task merger state machine (scheme §3.2/§5/§6/§8, implementer B).

The execution plane's single writer of the total-project baseline
(``<state_root>/total_integration/<project_id>/<spec_version>/repo``, branch
``main``; verify worktrees in the sibling ``verify_worktrees/``). Small task
packages that passed god's first-level acceptance are merged incrementally:
candidate worktree -> deterministic connectors -> L1/INTEG/build-smoke/
independent QA (``total_verify``) -> fast-forward, or bounced whole with
adjudication evidence (total head untouched). Completion is dual-channel
(expected-groups manifest fully MERGED, or god's ``declare_complete``), then
QA-FINAL runs here and the complete game goes to god's total acceptance
(``accept_total`` -> RELEASED + ``release/<spec_version>`` tag, or
``reject_total`` -> REWORK and revised packages re-merge as replacements).

Interface is the coordinator-frozen B/C surface (superset of
``se_contracts.integration.TotalMergerProtocol``); semantics follow that
protocol's docstrings plus the frozen conventions:

- ``submit_package`` persists the full payload (group_entry / artifacts /
  plan_groups / session / bundle JSON) so ``run_merge`` after a restart needs
  only ``(project_id, spec_version, group_id, package_sha256)``.
- Artifact-class failure is in-band (REJECTED / SUSPENDED_REQ_DEFECT receipt,
  ``failure.evidence`` carries check_id, failing paths and findings verbatim
  for rework adjudication); machine-class failure raises IntegrationError,
  requeues the package and bumps ``attempt``. Requirement defects suspend
  for god (lower-the-bar / abandon), never emit a CR.
- ``require_human_approval=True`` holds a verified candidate at
  promotion_pending until ``approve_merge``; default auto fast-forwards.
- Mock is a unit-test/debug double only. ``accept_total`` requires a
  real-API QA-FINAL report (passed, verification_mode="real",
  release_eligible=True) to reach RELEASED + tag; mock evidence parks at
  AWAITING_TOTAL_ACCEPTANCE and accept is refused with
  ERR_TOTAL_MOCK_NOT_RELEASABLE. A live pool whose total_qa slot is still
  mock is refused at merge/QA-FINAL time (ERR_TOTAL_QA_CONFIG_UNAVAILABLE)
  instead of silently falling back to mock evidence.
- Revision packages replace in a new commit (old exclusive files deleted,
  connectors regenerated, full verification); the old package becomes
  SUPERSEDED and merged downstream groups (depends_on closure) go DIRTY
  until ``run_merge`` re-verifies them against the new head (no re-landing
  commit, no duplicate merge).

WorkspaceManager adaptation: constructed once with
``workspace_root=<state_root>/total_integration`` / ``state_root=<state_root>``
so its contained-workspace checks accept total verify worktrees; git work
goes through ``GitSandbox`` bound to the repo path directly (see
``total_verify`` module docstring). Evidence-log writing is passed through
unchanged (C injects the redacting writer).
"""

from __future__ import annotations

import json
import logging
import re
import threading
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from se_contracts.contracts_builder import build_asset_schemas_contract, build_state_events_contract
from se_contracts.git_sandbox import GitSandbox
from se_contracts.integration import (
    CHECK_VERSION,
    ERR_BASE_CHANGED,
    ERR_TOTAL_DIRTY_PACKAGES,
    ERR_TOTAL_MOCK_NOT_RELEASABLE,
    ERR_TOTAL_NOT_COMPLETE,
    ERR_TOTAL_PACKAGE_NOT_FOUND,
    ERR_TOTAL_QA_CONFIG_UNAVAILABLE,
    ERR_TOTAL_QA_FINAL_NOT_PASSED,
    ERR_TOTAL_STATE_CONFLICT,
    ERR_WORKTREE_CREATE,
    EVENT_QA_FINAL_COMPLETED,
    EVENT_TOTAL_ACCEPTED,
    EVENT_TOTAL_COMPLETION_DECLARED,
    EVENT_TOTAL_MERGE_REJECTED,
    EVENT_TOTAL_MERGE_VERIFIED,
    EVENT_TOTAL_PACKAGE_MERGED,
    EVENT_TOTAL_PACKAGE_SUBMITTED,
    EVENT_TOTAL_PACKAGE_SUPERSEDED,
    EVENT_TOTAL_REJECTED,
    MACHINE_FAILURE_CODES,
    TOTAL_EVENT_SOURCE,
    TOTAL_MANIFEST_FILENAME,
    CompletionMode,
    CompletionRecord,
    FinalDelivery,
    IntegrationError,
    IntegrationSnapshot,
    MergeReceipt,
    PackageCounts,
    PackageFailure,
    PackageReceiptIndexEntry,
    QaFinalReport,
    TotalIntegrationState,
    TotalPackageRef,
    TotalPackageStatus,
    release_tag_for,
    short_commit,
)
from se_contracts.integration_workspace import WorkspaceManager
from se_contracts.level1 import run_level1_checks
from se_contracts.level2_qa import run_level2_qa
from se_contracts.schemas import (
    SAFE_IDENTIFIER_RE,
    ArtifactManifest,
    HandoffBundle,
    Level2Report,
    SessionState,
    StateEventsContract,
)

from .total_adapter import (
    build_merge_audit_receipt,
    is_delegated,
    validate_merge_audit_receipt,
)
from .total_store import TotalStore, utc_now_iso
from .total_verify import (
    GENERATED_PATHS,
    VerifyOutcome,
    _pack_context_safe,
    clean_head,
    ensure_bundle,
    ensure_session,
    ensure_task,
    head_tree,
    is_ancestor,
    is_mock_qa_config,
    main_head,
    publish_candidate,
    run_git,
    tree_files_of_commit,
    verify_package,
)

__all__ = ["TotalMerger"]

logger = logging.getLogger("execution_plane.total_merger")

_SHA_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{7,127}$")
_BLOCKING_STATUSES = ("QUEUED", "VERIFYING", "REJECTED", "SUSPENDED_REQ_DEFECT", "DIRTY")


def _validate_id(value: str, field: str) -> str:
    if not isinstance(value, str) or not SAFE_IDENTIFIER_RE.fullmatch(value) or ".." in value:
        raise IntegrationError(
            ERR_TOTAL_STATE_CONFLICT, f"{field} 非法标识符：{value!r}", {"field": field, "value": value}
        )
    return value


def _validate_sha(value: str) -> str:
    if not isinstance(value, str) or not _SHA_RE.fullmatch(value):
        raise IntegrationError(
            ERR_TOTAL_STATE_CONFLICT, f"package_sha256 非法：{value!r}", {"value": value}
        )
    return value


def _coerce_session(value: Any) -> Optional[SessionState]:
    if value is None or isinstance(value, SessionState):
        return value
    if isinstance(value, dict):
        return SessionState.model_validate(value)
    return None


def _coerce_bundle(value: Any) -> Optional[HandoffBundle]:
    if value is None or isinstance(value, HandoffBundle):
        return value
    if isinstance(value, dict):
        return HandoffBundle.model_validate(value)
    return None


class TotalMerger:
    """Single-writer total-project merger; see module docstring."""

    def __init__(
        self,
        state_root,
        *,
        db_path=None,
        require_human_approval: bool = False,
        qa_config: Optional[Dict[str, Any]] = None,
        qa_config_provider: Optional[Callable[[], Optional[Dict[str, Any]]]] = None,
        evidence_log_writer: Optional[Callable[[str, str, str], str]] = None,
        blob_store=None,
        event_sink: Optional[Callable[[str, str, str, Dict[str, Any]], None]] = None,
        deliverable_auditor: Optional[Callable[[SessionState, Path], Dict[str, Any]]] = None,
    ) -> None:
        self.state_root = Path(state_root).resolve()
        self.state_root.mkdir(parents=True, exist_ok=True)
        self.total_root = self.state_root / "total_integration"
        self.total_root.mkdir(parents=True, exist_ok=True)
        self.store = TotalStore(Path(db_path) if db_path else self.state_root / "execution.sqlite3")
        self.require_human_approval = bool(require_human_approval)
        self.qa_config = qa_config
        self.qa_config_provider = qa_config_provider
        self.blob_store = blob_store
        self.event_sink = event_sink
        self.deliverable_auditor = deliverable_auditor
        # Manager only supplies connector generation / contracts / build-smoke;
        # its workspace layout is not used (GitSandbox binds the repo directly).
        self._manager = WorkspaceManager(
            self.total_root, self.state_root, evidence_log_writer=evidence_log_writer
        )
        self._locks: Dict[Tuple[str, str], threading.RLock] = {}
        self._locks_guard = threading.Lock()

    # -- plumbing -------------------------------------------------------------

    def _lock_for(self, project_id: str, spec_version: str) -> threading.RLock:
        key = (project_id, spec_version)
        with self._locks_guard:
            return self._locks.setdefault(key, threading.RLock())

    def _base_dir(self, project_id: str, spec_version: str) -> Path:
        return self.total_root / project_id / spec_version

    def repo_path(self, project_id: str, spec_version: str) -> Path:
        _validate_id(project_id, "project_id")
        _validate_id(spec_version, "spec_version")
        return self._base_dir(project_id, spec_version) / "repo"

    def _verify_root(self, project_id: str, spec_version: str) -> Path:
        return self._base_dir(project_id, spec_version) / "verify_worktrees"

    def _git(self, project_id: str, spec_version: str) -> GitSandbox:
        return GitSandbox(self.repo_path(project_id, spec_version))

    def _qa_config(self) -> Optional[Dict[str, Any]]:
        """Resolve QA config, refusing any live->mock silent fallback.

        Provider failure raises (never falls back to a static/absent config
        that would quietly become mock evidence), and a config that declares
        a live pool while marking QA as mock (unconfigured mock total_qa
        slot) is refused outright. Explicit mock -- no config at all (unit
        tests constructing the merger directly) or a config declaring
        pool_mode=mock -- stays allowed and is labelled mock downstream.
        """
        if self.qa_config_provider is not None:
            try:
                config = self.qa_config_provider()
            except IntegrationError:
                raise
            except Exception as exc:
                raise IntegrationError(
                    ERR_TOTAL_QA_CONFIG_UNAVAILABLE,
                    f"total_qa 配置读取失败，拒绝回落 mock 证据：{exc}",
                    {"reason": "qa_config_provider_failed"},
                ) from exc
        else:
            config = self.qa_config
        if isinstance(config, dict) and config:
            pool_mode = str(config.get("pool_mode") or "").strip().lower()
            if config.get("mock_blocked_in_live") or (
                pool_mode == "live" and is_mock_qa_config(config)
            ):
                raise IntegrationError(
                    ERR_TOTAL_QA_CONFIG_UNAVAILABLE,
                    str(config.get("blocked_reason") or "")
                    or "live 模式下 total_qa 仍为 mock（未配置真实 QA）；"
                    "请为 total_qa 配置真实 API 后再合流/终检，mock 证据不可发布。",
                    {"reason": "mock_total_qa_in_live", "pool_mode": pool_mode or "live",
                     "adapter": config.get("adapter"), "model": config.get("model")},
                )
        return config

    def _emit(self, project_id: str, spec_version: str, event_type: str, payload: Dict[str, Any]) -> None:
        body = {"source": TOTAL_EVENT_SOURCE, **payload}
        try:
            self.store.add_event(project_id, spec_version, event_type, body, source=TOTAL_EVENT_SOURCE)
        except Exception as exc:
            logger.warning("total event persist failed (%s): %s", event_type, exc)
        if self.event_sink is not None:
            try:
                self.event_sink(project_id, spec_version, event_type, body)
            except Exception as exc:
                logger.warning("total event_sink failed (%s): %s", event_type, exc)

    # -- baseline ---------------------------------------------------------------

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
                head = main_head(git)
            except IntegrationError:
                head = None
            if head:
                if row.get("head_commit") != head:
                    row = self.store.update_integration(
                        project_id, spec_version,
                        head_commit=head, head_tree=head_tree(git, head), repo_path=str(repo),
                    )
                return row
        self._init_baseline(project_id, spec_version, session=session, bundle=bundle)
        return self.store.get_integration(project_id, spec_version) or row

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
                run_git(git, ["init"])
                git._run_git(["checkout", "-b", "main"])
        for key, value in (
            ("user.name", "SE Total Merger"),
            ("user.email", "total-merger@se.local"),
            ("core.autocrlf", "false"),
            ("core.quotepath", "false"),
        ):
            git._run_git(["config", key, value])

        sess, synthetic_session = ensure_session(project_id, spec_version, session)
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
                "initialized_at": utc_now_iso(),
                "contracts": contracts_note,
                "synthetic_session": synthetic_session,
            },
        }
        (repo / TOTAL_MANIFEST_FILENAME).write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        run_git(git, ["add", "-A"])
        run_git(git, ["commit", "--allow-empty", "-m", f"[{spec_version}] total-integration baseline"])
        head = main_head(git)
        self.store.update_integration(
            project_id, spec_version,
            head_commit=head, head_tree=head_tree(git, head), repo_path=str(repo),
        )
        return head

    def _sync_head(self, project_id: str, spec_version: str) -> Tuple[Optional[str], Optional[str]]:
        git = self._git(project_id, spec_version)
        if not (git.repo_dir / ".git").exists():
            return None, None
        try:
            head = main_head(git)
        except IntegrationError:
            return None, None
        tree = head_tree(git, head)
        row = self.store.get_integration(project_id, spec_version)
        if row and (row.get("head_commit") != head or row.get("head_tree") != tree):
            self.store.update_integration(
                project_id, spec_version, head_commit=head, head_tree=tree
            )
        return head, tree

    # -- package helpers ----------------------------------------------------------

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
            # The merging package's own candidate_commit cannot be inside the
            # commit that creates it; it is backfilled by the next merge and
            # is authoritative in the store / final-delivery receipt index.
            entries[merging["group_id"]] = {
                "group_id": merging["group_id"],
                "package_sha256": merging["package_sha256"],
                "candidate_id": merging.get("candidate_id"),
                "candidate_commit": None,
                "merged_at": merging_merged_at or utc_now_iso(),
                "verification_mode": merging_mode,
            }
        return {
            "check_version": CHECK_VERSION,
            "project_id": project_id,
            "spec_version": spec_version,
            "packages": [entries[g] for g in sorted(entries)],
            "updated_at": utc_now_iso(),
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
            "tree_files": outcome.tree_files,
            "managed_outputs": outcome.managed_outputs,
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
        """Supersede older group packages, dirty merged downstream, auto-complete."""
        packages = self.store.list_packages(project_id, spec_version)
        superseded: List[str] = []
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
                self._emit(
                    project_id, spec_version, EVENT_TOTAL_PACKAGE_SUPERSEDED,
                    {"group_id": row["group_id"], "package_sha256": row["package_sha256"],
                     "superseded_by": merged_row["package_sha256"]},
                )
        downstream, graph_source = self._downstream_closure(
            project_id, spec_version, merged_row["group_id"], plan_groups
        )
        dirtied: List[str] = []
        if downstream:
            latest = self._latest_by_group(self.store.list_packages(project_id, spec_version))
            for gid in sorted(downstream):
                row = latest.get(gid)
                if row and row["status"] == TotalPackageStatus.MERGED.value:
                    self.store.update_package(
                        project_id, spec_version, gid, row["package_sha256"],
                        status=TotalPackageStatus.DIRTY.value,
                        failure=PackageFailure(
                            code="TOTAL_DIRTY_DOWNSTREAM",
                            detail=f"上游组 {merged_row['group_id']} 已改版合流，本组须对新 head 复验。",
                            evidence={"check_id": "TOTAL.DIRTY", "upstream_group": merged_row["group_id"],
                                      "graph_source": graph_source},
                        ).model_dump(mode="json"),
                    )
                    dirtied.append(gid)
        integration = self.store.get_integration(project_id, spec_version) or {}
        if integration.get("state") == TotalIntegrationState.REWORK.value:
            self.store.update_integration(
                project_id, spec_version, state=TotalIntegrationState.COLLECTING.value
            )
        self._maybe_auto_complete(project_id, spec_version)
        return {"superseded": superseded, "dirty_groups": dirtied, "graph_source": graph_source}

    def _maybe_auto_complete(self, project_id: str, spec_version: str) -> bool:
        row = self.store.get_integration(project_id, spec_version)
        if not row or row.get("completion"):
            return False
        if row.get("state") == TotalIntegrationState.REWORK.value:
            # reject_total 后旧包仍是 MERGED（改版包合入时才 SUPERSEDED）：
            # 清单表面齐全也不能自动完成，否则 reconcile / run_qa_final 会
            # 在改版合入前于旧 head 上重组 completion、重跑 QA，静默跳过
            # 返工。改版合入的 _after_merge_bookkeeping 先把 REWORK 翻回
            # COLLECTING 再调本函数，故正常改版收尾不受影响；显式
            # declare_complete 仍是人工出口，不在此拦截。
            return False
        expected = row.get("expected_groups")
        if not expected:
            return False
        blockers, packages = self._blockers(project_id, spec_version)
        if blockers:
            return False
        latest = self._latest_by_group(packages)
        if not all(
            (latest.get(g) or {}).get("status") == TotalPackageStatus.MERGED.value
            for g in expected
        ):
            return False
        completion = CompletionRecord(
            mode=CompletionMode.MANIFEST, by=TOTAL_EVENT_SOURCE, at=utc_now_iso(),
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

    # -- submit -------------------------------------------------------------------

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

    # -- merge ----------------------------------------------------------------------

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
                    and str(other.get("submitted_at") or "") > str(row.get("submitted_at") or "")
                ):
                    raise IntegrationError(
                        ERR_TOTAL_STATE_CONFLICT,
                        "该组已有更新的包合流，旧包不能再合流（stale package）。",
                        {"group_id": group_id, "package_sha256": row["package_sha256"],
                         "merged_package_sha256": other["package_sha256"]},
                    )
            return self._verify_and_merge(project_id, spec_version, row)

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
        sess, synthetic_session = ensure_session(
            project_id, spec_version, sess, group_entry=group_entry, artifacts=artifacts
        )
        sess = sess.model_copy(deep=True)
        for tid in group_entry.get("task_ids") or []:
            ensure_task(sess, str(tid), group_entry=group_entry, artifact=artifacts.get(str(tid)))
        gdd_ref = group_entry.get("gdd_ref")
        if gdd_ref and group_entry.get("group_kind") != "bootstrap":
            ensure_task(sess, f"INTEG-{gdd_ref}", group_entry=group_entry)
        bund, synthetic_bundle = ensure_bundle(project_id, spec_version, bund, sess)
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

        merged_at = utc_now_iso()
        qa_config = self._qa_config()
        manifest = self._manifest_payload(
            project_id, spec_version, merging=row, merging_merged_at=merged_at,
            merging_mode="mock" if is_mock_qa_config(qa_config) else "real",
        )
        row = self.store.update_package(
            project_id, spec_version, row["group_id"], row["package_sha256"],
            status=TotalPackageStatus.VERIFYING.value, promotion_pending=False,
        )
        try:
            outcome = verify_package(
                self._manager, self._git(project_id, spec_version),
                self._verify_root(project_id, spec_version), sess, bund,
                group_entry=group_entry, artifacts=artifacts,
                package_sha256=row["package_sha256"], candidate_id=row.get("candidate_id"),
                qa_config=qa_config, blob_store=self.blob_store,
                manifest_payload=manifest, remove_paths=remove_paths,
                synthetic_context=synthetic,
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
                 "status": "SUSPENDED_REQ_DEFECT", "code": "REQUIREMENT_DEFECT"},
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
                 "code": outcome.failure.code if outcome.failure else None},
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
            receipt=receipt.model_dump(mode="json"), failure=None,
            promotion_pending=pending,
        )
        self._emit(
            project_id, spec_version, EVENT_TOTAL_MERGE_VERIFIED,
            {"group_id": row["group_id"], "package_sha256": row["package_sha256"],
             "candidate_commit": outcome.candidate_commit,
             "verification_mode": outcome.verification_mode,
             "promotion_pending": pending},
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
        git = self._git(project_id, spec_version)
        try:
            publish_candidate(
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

        merged_at = merged_at or receipt.merged_at or utc_now_iso()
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
                audit_receipt = build_merge_audit_receipt(
                    v6=v6, group_id=row["group_id"],
                    candidate_id=row.get("candidate_id"),
                    task_ids=v6.get("task_ids") or group_entry.get("task_ids") or [],
                    integration_base=row.get("integration_base") or "",
                    git_commit_sha=row.get("candidate_commit") or "",
                    git_tree_sha=row.get("candidate_tree") or "",
                    merged_at=merged_at,
                    verification_evidence=evidence,
                )
                audit = validate_merge_audit_receipt(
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
        row = self.store.update_package(
            project_id, spec_version, row["group_id"], row["package_sha256"],
            status=TotalPackageStatus.MERGED.value, promotion_pending=False,
            receipt={**receipt.model_dump(mode="json"), **extra}, failure=None,
        )
        self._sync_head(project_id, spec_version)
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
        self._emit(
            project_id, spec_version, EVENT_TOTAL_PACKAGE_MERGED,
            {"group_id": row["group_id"], "package_sha256": row["package_sha256"],
             "candidate_commit": row.get("candidate_commit"), "merged_at": merged_at,
             "approved_by": approved_by, "dirty_groups": bookkeeping["dirty_groups"],
             "delegation_receipt": bool(extra.get("merge_audit_receipt"))},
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
            self._ensure_integration(project_id, spec_version)
            row = self._select_package(project_id, spec_version, group_id, package_sha256)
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
        original_commit = row.get("candidate_commit")
        original_receipt = self._stored_receipt(row)
        try:
            outcome = verify_package(
                self._manager, self._git(project_id, spec_version),
                self._verify_root(project_id, spec_version), sess, bund,
                group_entry=group_entry, artifacts=artifacts,
                package_sha256=row["package_sha256"], candidate_id=row.get("candidate_id"),
                qa_config=self._qa_config(), blob_store=self.blob_store,
                manifest_payload=None, remove_paths=None, synthetic_context=synthetic,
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
                from se_contracts.integration import candidate_ref_for

                git._run_git(
                    ["update-ref", candidate_ref_for(row["group_id"], row["package_sha256"]),
                     original_commit]
                )
        reverified_at = utc_now_iso()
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
                    "tree_files": (original_receipt.tree_files if original_receipt else outcome.tree_files),
                    "managed_outputs": (original_receipt.managed_outputs if original_receipt else outcome.managed_outputs),
                }
            )
            extra = dict(receipt.model_extra or {})
            # The original delegated audit receipt stays authoritative
            # for the original merge commit; reverify does not re-mint.
            for key in ("merge_audit_receipt", "verification_evidence", "delegation"):
                original_extra = dict(original_receipt.model_extra or {}) if original_receipt else {}
                if key in original_extra and key not in extra:
                    extra[key] = original_extra[key]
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

    # -- completion -----------------------------------------------------------------

    def set_expected_groups(
        self,
        project_id: str,
        spec_version: str,
        expected_groups: Optional[Sequence[str]],
    ) -> IntegrationSnapshot:
        _validate_id(project_id, "project_id")
        _validate_id(spec_version, "spec_version")
        groups = None
        if expected_groups is not None:
            groups = [_validate_id(str(g), "expected_group") for g in expected_groups]
            groups = list(dict.fromkeys(groups))
        with self._lock_for(project_id, spec_version):
            self._ensure_integration(project_id, spec_version)
            self.store.update_integration(
                project_id, spec_version, expected_groups=groups
            )
            if groups:
                self._maybe_auto_complete(project_id, spec_version)
            return self._snapshot(project_id, spec_version)

    def _completion_blockers(
        self, project_id: str, spec_version: str
    ) -> Tuple[Dict[str, List[str]], List[str], int]:
        blockers, packages = self._blockers(project_id, spec_version)
        row = self.store.get_integration(project_id, spec_version) or {}
        expected = row.get("expected_groups") or []
        latest = self._latest_by_group(packages)
        missing = [
            g for g in expected
            if (latest.get(g) or {}).get("status") != TotalPackageStatus.MERGED.value
        ]
        merged_count = sum(
            1 for r in latest.values() if r["status"] == TotalPackageStatus.MERGED.value
        )
        return blockers, missing, merged_count

    def _raise_if_blocked(self, project_id: str, spec_version: str, action: str) -> None:
        blockers, missing, merged_count = self._completion_blockers(project_id, spec_version)
        dirty = blockers.get(TotalPackageStatus.DIRTY.value) or []
        other = {k: v for k, v in blockers.items() if k != TotalPackageStatus.DIRTY.value}
        if dirty and not other and not missing:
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
            existing = row.get("completion")
            if existing and int(existing.get("rework_generation") or 0) == self._rework_generation(row):
                return self._snapshot(project_id, spec_version)
            # A completion from an older rework generation is stale: fall
            # through and record a fresh one under the current generation.
            self._raise_if_blocked(project_id, spec_version, "declare_complete")
            completion = CompletionRecord(
                mode=CompletionMode.DECLARED, by=declared_by, at=utc_now_iso(),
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

    # -- QA-FINAL ---------------------------------------------------------------------

    def run_qa_final(
        self,
        project_id: str,
        spec_version: str,
        *,
        triggered_by: str = TOTAL_EVENT_SOURCE,
        session=None,
        bundle=None,
    ) -> QaFinalReport:
        _validate_id(project_id, "project_id")
        _validate_id(spec_version, "spec_version")
        sess_in = _coerce_session(session)
        bund_in = _coerce_bundle(bundle)
        with self._lock_for(project_id, spec_version):
            row = self._ensure_integration(
                project_id, spec_version, session=sess_in, bundle=bund_in
            )
            if row.get("state") == TotalIntegrationState.RELEASED.value:
                raise IntegrationError(
                    ERR_TOTAL_STATE_CONFLICT, "总工程已 RELEASED，不能再跑 QA-FINAL。", {}
                )
            completion = row.get("completion")
            if completion and int(completion.get("rework_generation") or 0) != self._rework_generation(row):
                # Stale completion from before a rework: it must not carry
                # QA-FINAL (or the release gate) under the new generation.
                self.store.update_integration(
                    project_id, spec_version, completion=None,
                    state=TotalIntegrationState.COLLECTING.value,
                )
                row = self.store.get_integration(project_id, spec_version) or row
            if not row.get("completion"):
                self._maybe_auto_complete(project_id, spec_version)
                row = self.store.get_integration(project_id, spec_version) or row
            if not row.get("completion"):
                blockers, missing, merged_count = self._completion_blockers(
                    project_id, spec_version
                )
                dirty = blockers.get(TotalPackageStatus.DIRTY.value) or []
                if dirty and len(blockers) == 1:
                    raise IntegrationError(
                        ERR_TOTAL_DIRTY_PACKAGES,
                        f"QA-FINAL 前置不满足：下游组标脏待复验 {dirty}。",
                        {"blocking_groups": dirty, "blockers": blockers},
                    )
                raise IntegrationError(
                    ERR_TOTAL_NOT_COMPLETE,
                    "QA-FINAL 前置不满足：尚未完成（清单未齐且未宣布交完）或存在阻塞包。",
                    {"blocking_groups": sorted({g for gs in blockers.values() for g in gs}),
                     "blockers": blockers, "missing_expected": missing,
                     "merged_count": merged_count},
                )
            self._raise_if_blocked(project_id, spec_version, "run_qa_final")
            # Refuse live->mock QA fallback before any state change, so a
            # blocked config leaves the integration untouched (not stuck in
            # QA_FINAL_RUNNING).
            self._qa_config()
            self.store.update_integration(
                project_id, spec_version,
                state=TotalIntegrationState.QA_FINAL_RUNNING.value,
            )
            return self._run_qa_final_locked(
                project_id, spec_version, triggered_by=triggered_by,
                session=sess_in, bundle=bund_in,
            )

    def _qa_context(
        self, project_id: str, spec_version: str,
        session: Optional[SessionState], bundle: Optional[HandoffBundle],
    ) -> Tuple[SessionState, HandoffBundle, bool]:
        if session is None or bundle is None:
            for row in reversed(self.store.list_packages(project_id, spec_version)):
                payload = row.get("payload") or {}
                if session is None:
                    session = _coerce_session(payload.get("session"))
                if bundle is None:
                    bundle = _coerce_bundle(payload.get("bundle"))
                if session is not None and bundle is not None:
                    break
        sess, synthetic_session = ensure_session(project_id, spec_version, session)
        sess = sess.model_copy(deep=True)
        ensure_task(sess, "QA-FINAL")
        bund, synthetic_bundle = ensure_bundle(project_id, spec_version, bundle, sess)
        return sess, bund, synthetic_session or synthetic_bundle

    def _run_qa_final_locked(
        self, project_id: str, spec_version: str, *,
        triggered_by: str, session: Optional[SessionState], bundle: Optional[HandoffBundle],
    ) -> QaFinalReport:
        git = self._git(project_id, spec_version)
        # Stamp the report with the generation QA started under; a rework
        # landing mid-QA bumps the generation and the report goes stale.
        rework_generation = self._rework_generation(
            self.store.get_integration(project_id, spec_version))
        head_commit = clean_head(git)  # dirty total repo: machine-class, retryable
        head_tree_value = head_tree(git, head_commit)
        sess, bund, synthetic = self._qa_context(project_id, spec_version, session, bundle)
        # Scope QA-FINAL replay to SYS tasks of MERGED groups: completion
        # may be declared over a subset (expected manifest / god declares),
        # and unmerged SYS impls are absent from the total repo by design.
        # Excluded SYS tasks are recorded in the report, not silently passed.
        merged_task_ids: set = set()
        for row in self.store.list_packages(project_id, spec_version):
            if row["status"] == TotalPackageStatus.MERGED.value:
                entry = (row.get("payload") or {}).get("group_entry") or {}
                merged_task_ids.update(str(t) for t in (entry.get("task_ids") or []))
        scoped_out_sys = []
        if merged_task_ids:
            for tid, task in list(sess.tasks.items()):
                if getattr(task, "kind", None) is not None and str(task.kind).endswith("SYS") \
                        and tid not in merged_task_ids:
                    scoped_out_sys.append(tid)
                    del sess.tasks[tid]
        qa_task = sess.tasks["QA-FINAL"]
        qa_config = self._qa_config()
        is_mock = is_mock_qa_config(qa_config)
        packages = self.store.list_packages(project_id, spec_version)
        upstream_mock_groups = sorted({
            r["group_id"] for r in packages
            if r["status"] == TotalPackageStatus.MERGED.value
            and (r.get("receipt") or {}).get("verification_mode") == "mock"
        })

        verify_root = self._verify_root(project_id, spec_version)
        verify_root.mkdir(parents=True, exist_ok=True)
        l2_error: Optional[Dict[str, Any]] = None
        deliverable_audit: Dict[str, Any] = {}
        with TemporaryDirectory(prefix="total-qafinal-", dir=verify_root) as temp:
            checkout = Path(temp) / "wt"
            if not git.create_worktree(checkout, head_commit):
                raise IntegrationError(
                    ERR_WORKTREE_CREATE, "无法创建 QA-FINAL 隔离检出。", {"head_commit": head_commit}
                )
            try:
                manifest = ArtifactManifest(task_id="QA-FINAL", attempt=1, files=[])
                l1_rep = run_level1_checks(
                    sess, bund, qa_task, manifest, checkout, [], is_mock_mode=is_mock
                )
                bs_ok, bs_rec, bs_log = self._manager.run_build_and_smoke(
                    sess, target_dir=checkout, stage="QA_FINAL_REPORT",
                    target_id="QA-FINAL", attempt=1, is_mock_mode=is_mock,
                    candidate_commit=head_commit, candidate_tree=head_tree_value,
                    integration_base=head_commit,
                )
                reviewed_files = sorted(
                    p.relative_to(checkout).as_posix()
                    for p in checkout.rglob("*")
                    if p.is_file()
                    and p.relative_to(checkout).parts
                    and p.relative_to(checkout).parts[0] in ("game", "contracts")
                    and ".git" not in p.parts
                )
                if self.deliverable_auditor is not None:
                    try:
                        deliverable_audit = dict(self.deliverable_auditor(sess, checkout) or {})
                    except Exception as exc:
                        deliverable_audit = {"passed": False, "errors": [f"auditor failed: {exc}"]}
                qa_ctx = _pack_context_safe(sess, bund, qa_task)
                try:
                    l2_rep = run_level2_qa(
                        qa_task, qa_ctx, l1_rep, bund, checkout,
                        changed_files=reviewed_files, is_mock_mode=is_mock,
                        qa_config=qa_config or {},
                    )
                except Exception as exc:
                    l2_error = {
                        "error_code": getattr(exc, "code", type(exc).__name__),
                        "message": getattr(exc, "message", str(exc)),
                        "details": getattr(exc, "details", {}) or {},
                    }
                    logger.warning("QA-FINAL L2 QA failed [%s]: %s", project_id, l2_error["message"])
                    l2_rep = Level2Report(
                        decision="FAIL",
                        reviewer_model=str((qa_config or {}).get("model") or "l2-qa"),
                        findings=[],
                        notes=f"L2 QA 模型调用失败：{l2_error['message']}",
                    )
            finally:
                git.remove_worktree(checkout)

        l2_mock = str(l2_rep.reviewer_model or "").lower().startswith("mock") or "mock" in str(
            l2_rep.reviewer_model or ""
        ).lower()
        verification_mode = "mock" if (is_mock or upstream_mock_groups or l2_mock) else "real"
        blocking: List[str] = []
        release_blockers: List[str] = []
        notes: List[str] = []
        if synthetic:
            notes.append("synthetic_context: session/bundle 缺失，终检使用合成最小上下文")
        if scoped_out_sys:
            notes.append(
                "qa_scope: 终检范围限于已合入总工程的 SYS，未合入 SYS 不在终检范围: "
                + ",".join(scoped_out_sys))

        def mark_mock_only(reason: str) -> None:
            # Mock evidence only bars release in mock mode; mixed into a real
            # run it blocks passed outright (legacy engine parity).
            if is_mock:
                release_blockers.append(reason)
            else:
                blocking.append(reason)

        if not l1_rep.passed:
            blocking.append("l1_checks_failed")
        if not bs_ok:
            blocking.append("build_smoke_failed")
        if l2_rep.decision != "PASS":
            blocking.append("l2_qa_not_passed")
        if is_mock:
            release_blockers.append("mock_mode_not_release_eligible")
            notes.append("mock_mode_debug_verification: passed 仅为单元测试/调试替身证据，不可发布（release_eligible=False）")
            notes.append(
                "accept_policy: mock 报告最多停在 AWAITING_TOTAL_ACCEPTANCE，accept_total 必须拒绝"
                "（TOTAL_MOCK_NOT_RELEASABLE）；发布须真 API QA-FINAL 报告 passed 且 "
                "verification_mode=real 且 release_eligible=True。"
            )
        if upstream_mock_groups:
            mark_mock_only("upstream_mock_verification:" + ",".join(upstream_mock_groups[:4]))
        if any(rec.result == "NOT_RUN" for rec in l1_rep.check_records):
            blocking.append("l1_check_not_run")
        if l1_rep.manual_required:
            blocking.append(
                "l1_manual_required:" + ",".join(str(x) for x in l1_rep.manual_required[:3])
            )
        for rec in l1_rep.check_records:
            if str(rec.check_id).endswith("SCENARIO.REPLAY") and (
                rec.run_mode != "REAL" or rec.result != "PASS"
            ):
                mark_mock_only(f"scenario_replay_not_real:{rec.check_id}:{rec.result}/{rec.run_mode}")
        if bs_rec.result != "PASS" or bs_rec.run_mode != "REAL":
            mark_mock_only(f"build_smoke_not_real:{bs_rec.result}/{bs_rec.run_mode}")
        if l2_mock:
            mark_mock_only("l2_qa_mock_reviewer")
        if not reviewed_files:
            blocking.append("l2_qa_reviewed_zero_files")
        if deliverable_audit and not deliverable_audit.get("passed", True):
            for err in deliverable_audit.get("errors") or ["deliverable_audit_failed"]:
                # Frozen convention: real blocks passed; mock only release.
                if verification_mode == "real":
                    blocking.append(f"deliverable:{err}")
                else:
                    release_blockers.append(f"deliverable:{err}")
        profile = sess.tech_profile
        engine_selection = {
            "engine_plugin_id": getattr(profile, "engine_plugin_id", None),
            "source": getattr(profile, "engine_selection_source", None),
            "reason": getattr(profile, "engine_selection_reason", None),
            "valid": bool(
                profile is not None
                and getattr(profile, "engine_plugin_id", None)
                and getattr(profile, "engine_selection_source", None)
                not in (None, "", "auto_builtin_fallback", "legacy_default")
                and (not deliverable_audit
                     or deliverable_audit.get("checks", {}).get("engine_plugin_registered") is True)
            ),
        }
        if not engine_selection["valid"]:
            if verification_mode == "real":
                blocking.append("engine_selection_not_traceable")
            else:
                release_blockers.append("engine_selection_not_traceable")

        passed = bool(l1_rep.passed and bs_ok and l2_rep.decision == "PASS" and not blocking)
        stale_reason: Optional[str] = None
        try:
            current_head = main_head(git)
            current_tree = head_tree(git, current_head)
            dirty = run_git(git, ["status", "--porcelain", "--untracked-files=all"])
        except IntegrationError:
            current_head, current_tree, dirty = None, None, "unknown"
        if current_head != head_commit or current_tree != head_tree_value or dirty:
            stale_reason = "main_changed_or_dirty_during_qa_final"
            if "main_changed_or_dirty_during_qa_final" not in blocking:
                blocking.append("main_changed_or_dirty_during_qa_final")
            passed = False
        release_eligible = bool(passed and verification_mode == "real" and not release_blockers)

        report = QaFinalReport(
            project_id=project_id,
            spec_version=spec_version,
            head_commit=head_commit,
            head_tree=head_tree_value,
            passed=passed,
            release_eligible=release_eligible,
            blocking_reasons=blocking,
            release_blockers=release_blockers,
            verification_notes=notes,
            verification_mode=verification_mode,  # type: ignore[arg-type]
            rework_generation=rework_generation,
            upstream_mock_groups=upstream_mock_groups,
            stale_reason=stale_reason,
            verified_at=utc_now_iso(),
            l1_report=l1_rep.model_dump(mode="json"),
            build_smoke=bs_rec.model_dump(mode="json"),
            build_smoke_log_path=bs_log,
            l2_report=l2_rep.model_dump(mode="json"),
            l2_reviewed_files_count=len(reviewed_files),
            deliverable_audit=deliverable_audit,
            engine_selection=engine_selection,
            triggered_by=triggered_by,
            synthetic_context=synthetic,
            scoped_out_sys_tasks=scoped_out_sys,
            **({"l2_error": l2_error} if l2_error else {}),
        )
        if passed:
            self.store.update_integration(
                project_id, spec_version,
                qa_final_report=report.model_dump(mode="json"),
                state=TotalIntegrationState.AWAITING_TOTAL_ACCEPTANCE.value,
                head_commit=head_commit, head_tree=head_tree_value,
            )
        else:
            # Back to COLLECTING for rework; completion cleared so a revised
            # package set must re-complete (manifest auto re-triggers on merge,
            # declared mode needs a fresh declare_complete).
            self.store.update_integration(
                project_id, spec_version,
                qa_final_report=report.model_dump(mode="json"),
                completion=None,
                state=TotalIntegrationState.COLLECTING.value,
                head_commit=head_commit, head_tree=head_tree_value,
            )
        self._emit(
            project_id, spec_version, EVENT_QA_FINAL_COMPLETED,
            {"passed": passed, "release_eligible": release_eligible,
             "verification_mode": verification_mode, "head_commit": head_commit,
             "blocking_reasons": blocking, "triggered_by": triggered_by},
        )
        return report

    # -- total acceptance ---------------------------------------------------------------

    def _build_final_delivery(
        self, project_id: str, spec_version: str, *, release_tag: Optional[str] = None
    ) -> FinalDelivery:
        row = self.store.get_integration(project_id, spec_version) or {}
        head_commit, head_tree_value = self._sync_head(project_id, spec_version)
        manifest: Dict[str, Any] = {}
        manifest_path = self.repo_path(project_id, spec_version) / TOTAL_MANIFEST_FILENAME
        if manifest_path.is_file():
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                manifest = {}
        report = None
        if isinstance(row.get("qa_final_report"), dict):
            try:
                report = QaFinalReport.model_validate(row["qa_final_report"])
            except Exception:
                report = None
        receipts = []
        for pkg in self.store.list_packages(project_id, spec_version):
            if pkg["status"] not in (
                TotalPackageStatus.MERGED.value, TotalPackageStatus.DIRTY.value
            ):
                continue
            receipt = pkg.get("receipt") or {}
            receipts.append(
                PackageReceiptIndexEntry(
                    group_id=pkg["group_id"],
                    package_sha256=pkg["package_sha256"],
                    candidate_id=pkg.get("candidate_id"),
                    status=TotalPackageStatus(pkg["status"]),
                    candidate_commit=pkg.get("candidate_commit"),
                    verification_mode=receipt.get("verification_mode"),
                    merged_at=receipt.get("merged_at"),
                )
            )
        return FinalDelivery(
            project_id=project_id,
            spec_version=spec_version,
            repo_path=str(self.repo_path(project_id, spec_version)),
            head_commit=head_commit,
            head_tree=head_tree_value,
            manifest=manifest if isinstance(manifest, dict) else {},
            qa_final_report=report,
            package_receipts=receipts,
            release_tag=release_tag,
        )

    def final_delivery(self, project_id: str, spec_version: str) -> Optional[FinalDelivery]:
        _validate_id(project_id, "project_id")
        _validate_id(spec_version, "spec_version")
        with self._lock_for(project_id, spec_version):
            row = self.store.get_integration(project_id, spec_version)
            if not row:
                return None
            if row.get("state") == TotalIntegrationState.RELEASED.value and isinstance(
                row.get("final_delivery"), dict
            ):
                try:
                    return FinalDelivery.model_validate(row["final_delivery"])
                except Exception:
                    pass
            if row.get("state") == TotalIntegrationState.AWAITING_TOTAL_ACCEPTANCE.value:
                return self._build_final_delivery(project_id, spec_version)
            return None

    def accept_total(
        self, project_id: str, spec_version: str, *,
        approved_by: str, audit_id: Optional[str] = None,
    ) -> FinalDelivery:
        _validate_id(project_id, "project_id")
        _validate_id(spec_version, "spec_version")
        with self._lock_for(project_id, spec_version):
            row = self._ensure_integration(project_id, spec_version)
            if row.get("state") == TotalIntegrationState.RELEASED.value:
                stored = self.final_delivery(project_id, spec_version)
                if stored is not None:
                    return stored
            if row.get("state") != TotalIntegrationState.AWAITING_TOTAL_ACCEPTANCE.value:
                raise IntegrationError(
                    ERR_TOTAL_STATE_CONFLICT,
                    "总工程不在待总验收状态（须先 QA-FINAL 通过）。",
                    {"state": row.get("state")},
                )
            report_data = row.get("qa_final_report")
            report = None
            if isinstance(report_data, dict):
                try:
                    report = QaFinalReport.model_validate(report_data)
                except Exception:
                    report = None
            head_commit, _tree = self._sync_head(project_id, spec_version)
            if report is None or not report.passed or report.head_commit != head_commit:
                raise IntegrationError(
                    ERR_TOTAL_QA_FINAL_NOT_PASSED,
                    "QA-FINAL 报告未通过或未绑定当前 head，不能总验收。",
                    {"report_head": report.head_commit if report else None,
                     "head_commit": head_commit,
                     "passed": report.passed if report else None},
                )
            generation = self._rework_generation(row)
            completion = row.get("completion") or {}
            if (report.rework_generation != generation
                    or int(completion.get("rework_generation") or 0) != generation):
                # Rework after QA-FINAL invalidates the old acceptance even
                # when the Git head never moved (fix412 item 6).
                raise IntegrationError(
                    ERR_TOTAL_QA_FINAL_NOT_PASSED,
                    "QA-FINAL 报告属于返工前的旧世代，不能总验收；"
                    "须在新世代重新完成并重跑 QA-FINAL。",
                    {"reason": "rework_generation_mismatch",
                     "report_rework_generation": report.rework_generation,
                     "completion_rework_generation": completion.get("rework_generation"),
                     "rework_generation": generation,
                     "head_commit": head_commit},
                )
            if report.verification_mode != "real" or report.upstream_mock_groups:
                # Mock evidence is a unit-test/debug double only: it parks at
                # AWAITING_TOTAL_ACCEPTANCE and can never RELEASE or tag.
                raise IntegrationError(
                    ERR_TOTAL_MOCK_NOT_RELEASABLE,
                    "mock QA-FINAL 证据不可发布，不能总验收；"
                    "须配置真实 total_qa 并以真 API 重跑 QA-FINAL"
                    "（verification_mode=real 且 release_eligible=True）后再 accept。",
                    {"verification_mode": report.verification_mode,
                     "release_eligible": report.release_eligible,
                     "release_blockers": report.release_blockers,
                     "upstream_mock_groups": report.upstream_mock_groups,
                     "state": row.get("state"), "head_commit": head_commit},
                )
            if not report.release_eligible or report.release_blockers:
                raise IntegrationError(
                    ERR_TOTAL_QA_FINAL_NOT_PASSED,
                    "真实模式 QA-FINAL 报告不可发布（release_eligible=False），不能总验收。",
                    {"release_blockers": report.release_blockers,
                     "verification_mode": report.verification_mode,
                     "release_eligible": report.release_eligible},
                )
            tag = release_tag_for(spec_version)
            git = self._git(project_id, spec_version)
            # Never move an existing release tag: same target is a no-op,
            # a different target is a conflict for a human to resolve.
            ok, existing = git._run_git(["rev-parse", "-q", "--verify", f"refs/tags/{tag}^{{commit}}"])
            existing = existing.strip() if ok else ""
            if existing and head_commit and existing != head_commit:
                raise IntegrationError(
                    ERR_TOTAL_STATE_CONFLICT,
                    f"release tag {tag} 已存在且指向 {existing[:12]}，拒绝移动到 {head_commit[:12]}。",
                    {"release_tag": tag, "tag_commit": existing, "head_commit": head_commit},
                )
            if not existing:
                run_git(git, ["tag", tag, head_commit or "HEAD"])
            delivery = self._build_final_delivery(
                project_id, spec_version, release_tag=tag
            )
            delivery_data = delivery.model_dump(mode="json")
            delivery_data["accepted_by"] = approved_by
            delivery_data["audit_id"] = audit_id
            delivery_data["accepted_at"] = utc_now_iso()
            self.store.update_integration(
                project_id, spec_version,
                state=TotalIntegrationState.RELEASED.value,
                final_delivery=delivery_data,
            )
            self._emit(
                project_id, spec_version, EVENT_TOTAL_ACCEPTED,
                {"approved_by": approved_by, "audit_id": audit_id, "release_tag": tag,
                 "head_commit": head_commit,
                 "verification_mode": report.verification_mode,
                 "release_eligible": report.release_eligible},
            )
            return FinalDelivery.model_validate(delivery_data)

    def reject_total(
        self, project_id: str, spec_version: str, *,
        rejected_by: str, reason: str = "", audit_id: Optional[str] = None,
    ) -> IntegrationSnapshot:
        _validate_id(project_id, "project_id")
        _validate_id(spec_version, "spec_version")
        with self._lock_for(project_id, spec_version):
            row = self._ensure_integration(project_id, spec_version)
            if row.get("state") == TotalIntegrationState.RELEASED.value:
                raise IntegrationError(
                    ERR_TOTAL_STATE_CONFLICT,
                    "总工程已 RELEASED，不能打回（改版请走新 spec_version）。", {},
                )
            generation = self._rework_generation(row) + 1
            self.store.update_integration(
                project_id, spec_version,
                completion=None,
                rework_generation=generation,
                state=TotalIntegrationState.REWORK.value,
            )
            self._emit(
                project_id, spec_version, EVENT_TOTAL_REJECTED,
                {"rejected_by": rejected_by, "reason": reason, "audit_id": audit_id,
                 "rework_generation": generation},
            )
            return self._snapshot(project_id, spec_version)

    # -- reconcile ------------------------------------------------------------------------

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
                            or (head_commit and is_ancestor(git, row["candidate_commit"], head_commit))):
                        if head_commit and is_ancestor(git, row["candidate_commit"], head_commit):
                            receipt = self._stored_receipt(row)
                            merged_at = (receipt.merged_at if receipt else None) or utc_now_iso()
                            if receipt is not None:
                                receipt = receipt.model_copy(update={
                                    "status": TotalPackageStatus.MERGED,
                                    "verdict": "TECH_ACCEPTED",
                                    "merged_at": merged_at,
                                    "promotion_pending": False,
                                })
                            self.store.update_package(
                                project_id, spec_version, row["group_id"], row["package_sha256"],
                                status=TotalPackageStatus.MERGED.value, promotion_pending=False,
                                receipt=receipt.model_dump(mode="json") if receipt else row.get("receipt"),
                                failure=None,
                            )
                            self._emit(
                                project_id, spec_version, EVENT_TOTAL_PACKAGE_MERGED,
                                {"group_id": row["group_id"],
                                 "package_sha256": row["package_sha256"],
                                 "reconciled": True, "merged_at": merged_at},
                            )
                            self._after_merge_bookkeeping(
                                project_id, spec_version,
                                self.store.get_package(project_id, spec_version, row["group_id"], row["package_sha256"]) or row,
                                plan_groups=(row.get("payload") or {}).get("plan_groups"),
                            )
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
                        if not is_ancestor(git, row["candidate_commit"], head_commit):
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
            self._maybe_auto_complete(project_id, spec_version)
            return self._snapshot(project_id, spec_version)

    # -- projections / queries ---------------------------------------------------------------

    def _snapshot(self, project_id: str, spec_version: str) -> IntegrationSnapshot:
        row = self.store.get_integration(project_id, spec_version)
        if row is None:
            return IntegrationSnapshot()
        packages = self.store.list_packages(project_id, spec_version)
        counts = PackageCounts()
        for pkg in packages:
            field_name = {
                "QUEUED": "queued", "VERIFYING": "verifying", "MERGED": "merged",
                "REJECTED": "rejected", "SUSPENDED_REQ_DEFECT": "suspended_req_defect",
                "SUPERSEDED": "superseded", "DIRTY": "dirty",
            }.get(pkg["status"])
            if field_name:
                setattr(counts, field_name, getattr(counts, field_name) + 1)
        expected = row.get("expected_groups")
        latest = self._latest_by_group(packages)
        expected_merged = sum(
            1 for g in (expected or [])
            if (latest.get(g) or {}).get("status") == TotalPackageStatus.MERGED.value
        )
        completion = None
        if isinstance(row.get("completion"), dict):
            try:
                completion = CompletionRecord.model_validate(row["completion"])
            except Exception:
                completion = None
        qa_summary = None
        if isinstance(row.get("qa_final_report"), dict):
            try:
                qa_summary = QaFinalReport.model_validate(row["qa_final_report"]).summary()
            except Exception:
                qa_summary = None
        head_commit = row.get("head_commit")
        delivery = None
        if row.get("state") in (
            TotalIntegrationState.AWAITING_TOTAL_ACCEPTANCE.value,
            TotalIntegrationState.RELEASED.value,
        ):
            delivery = self.final_delivery(project_id, spec_version)
        return IntegrationSnapshot(
            state=TotalIntegrationState(row.get("state") or "COLLECTING"),
            head_commit=head_commit,
            head_commit_short=short_commit(head_commit),
            head_tree=row.get("head_tree"),
            counts=counts,
            expected_groups=list(expected) if expected is not None else None,
            expected_merged=expected_merged,
            expected_total=len(expected or []),
            completion=completion,
            qa_final=qa_summary,
            final_delivery=delivery,
        )

    def snapshot_projection(self, project_id: str, spec_version: str) -> Dict[str, Any]:
        try:
            _validate_id(project_id, "project_id")
            _validate_id(spec_version, "spec_version")
        except IntegrationError:
            return IntegrationSnapshot().to_projection()
        with self._lock_for(project_id, spec_version):
            return self._snapshot(project_id, spec_version).to_projection()

    def recent_events(self, project_id: str, spec_version: str, limit: int = 20) -> List[Dict[str, Any]]:
        _validate_id(project_id, "project_id")
        _validate_id(spec_version, "spec_version")
        return self.store.list_events(project_id, spec_version, limit=limit)

    def merged_groups(self, project_id: str, spec_version: str) -> Set[str]:
        _validate_id(project_id, "project_id")
        _validate_id(spec_version, "spec_version")
        return {
            r["group_id"]
            for r in self.store.list_packages(project_id, spec_version)
            if r["status"] == TotalPackageStatus.MERGED.value
        }

    def is_merged(self, project_id: str, spec_version: str, group_id: str) -> bool:
        return group_id in self.merged_groups(project_id, spec_version)

    def package_status(
        self, project_id: str, spec_version: str, group_id: str,
        package_sha256: Optional[str] = None,
    ) -> Optional[str]:
        """Stored total-package status (MERGED/DIRTY/...), if the row exists.

        The receipt dict is not updated when a merged package is dirtied by
        an upstream revision, so callers that must distinguish MERGED from
        DIRTY (service-layer reverify routing) read the row status here.
        """
        _validate_id(project_id, "project_id")
        _validate_id(spec_version, "spec_version")
        _validate_id(group_id, "group_id")
        if package_sha256:
            row = self.store.get_package(project_id, spec_version, group_id, package_sha256)
        else:
            row = self.store.find_package(project_id, spec_version, group_id)
        return str(row["status"]) if row else None

    def package_receipt(
        self, project_id: str, spec_version: str, group_id: str,
        package_sha256: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Stored MergeReceipt dict (incl. v6 audit receipt extras), if any."""
        _validate_id(project_id, "project_id")
        _validate_id(spec_version, "spec_version")
        _validate_id(group_id, "group_id")
        if package_sha256:
            row = self.store.get_package(project_id, spec_version, group_id, package_sha256)
        else:
            row = self.store.find_package(project_id, spec_version, group_id)
        if not row or not isinstance(row.get("receipt"), dict):
            return None
        return dict(row["receipt"])

    def head_commit(self, project_id: str, spec_version: str) -> Optional[str]:
        _validate_id(project_id, "project_id")
        _validate_id(spec_version, "spec_version")
        with self._lock_for(project_id, spec_version):
            head, _tree = self._sync_head(project_id, spec_version)
            if head:
                return head
            row = self.store.get_integration(project_id, spec_version)
            return row.get("head_commit") if row else None
