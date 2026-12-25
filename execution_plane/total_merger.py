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

from copy import deepcopy
import json
import logging
import re
import threading
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from se_contracts.seam_governance import (
    STATIC_PREVIEW_ID,
    STATIC_SEAM_CHECKPOINT_ID,
    ERR_SEAM_RECEIPTS_MISSING_OR_FAILED,
    ERR_SEAM_REWORK_LIMIT_REACHED,
    SeamReceiptStatus,
    compute_runner_env_digest,
)
from se_contracts.contracts_builder import build_asset_schemas_contract, build_state_events_contract
from se_contracts.git_sandbox import GitSandbox
from se_contracts.hashing import stable_json_sha256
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
    EVENT_SEAM_REWORK_LIMIT,
    EVENT_SEAM_VERIFY_FAILED,
    EVENT_SEAM_VERIFY_PASSED,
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
    candidate_ref_for,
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
    OrchestratorError,
    SessionState,
    StateEventsContract,
    TaskKind,
)
from se_contracts.seam_runner import (
    pack_tree_archive,
    run_seam_checkpoint,
    seam_runner_code_digest,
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
    _blob_digest,
    _git_bytes,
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
from .release_evidence import (
    build_candidate_receipt, build_withdrawal_receipt, create_verified_tag, optional_withdrawal_paths,
    previous_writers, verify_release_history, verify_scenario_binding,
    RELEASE_ENTRY_ENGINES, run_release_entry, verify_entry_evidence,
)
from .release_contract import ReleaseContract
from .html_release_entry import run_html_entry
from se_contracts.release_plan import (
    approved_scenario_files, published_acceptance_evidence, require_frozen_context)
from se_contracts.write_scope import get_scenario_dir
from se_contracts.write_scope import is_path_allowed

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


def scenario_replay_outcomes(check_records):
    """QA-FINAL 场景回放判定：返回 (blocking_reasons, notes)。

    无 SYS 时 level1 给 NOT_APPLICABLE/NONE——不适用而非失败，只记 note；
    有 SYS 时 NOT_RUN/FAIL/非 REAL 仍是 blocking（mock 模式下调用方再
    降级为 release_blocker）。PASS/REAL 不产生任何条目。
    """
    blocking, notes = [], []
    for rec in check_records:
        if not str(rec.check_id).endswith("SCENARIO.REPLAY"):
            continue
        if rec.result == "NOT_APPLICABLE":
            notes.append(f"scenario_replay_not_applicable:{rec.check_id}")
        elif rec.run_mode != "REAL" or rec.result != "PASS":
            blocking.append(
                f"scenario_replay_not_real:{rec.check_id}:{rec.result}/{rec.run_mode}")
    return blocking, notes


# ---------------------------------------------------------------------------
# QA-FINAL verdict three-state (F19 / P0-4)
# ---------------------------------------------------------------------------
# PASS       -- QA-FINAL actually ran and passed.
# REJECT     -- QA-FINAL actually ran and judged the product not passing
#               (genuine L1/build/L2-QA failure): rework is warranted.
# NO_VERDICT -- QA-FINAL could not produce a verdict: prerequisites failed
#               before L2 QA executed (release_gate_error), or the QA model
#               call failed in transport (disconnect/timeout/429/5xx).
#               NO_VERDICT is retryable / resumable and must never be
#               recorded as ``l2_qa_not_passed`` or bounced to producers
#               as a product defect.  ``passed``/``blocking_reasons`` keep
#               their legacy meaning for backward compatibility.

QA_VERDICT_PASS = "PASS"
QA_VERDICT_REJECT = "REJECT"
QA_VERDICT_NO_VERDICT = "NO_VERDICT"

_TRANSPORT_REASONS = frozenset({
    "timeout", "connection_error", "transport_error", "qa_transport_error",
    "rate_limited", "rate_limit", "too_many_requests",
})
_TRANSPORT_MARKERS = (
    "timeout", "timed out", "connection", "disconnect", "transport",
    "rate limit", "rate_limit", "too many requests", "429",
    "断连", "超时", "限流", "连接失败", "连接重置",
)


def is_qa_transport_error(error: Any) -> bool:
    """True when a QA model failure is transport-class (P0-4).

    Accepts the ``l2_error`` dict recorded by QA-FINAL, an exception, or a
    plain message.  Structured signals win: ``details.reason`` in the
    transport set, or ``details.upstream_status`` 429/5xx (mirroring
    ``se_llm.http_client.is_retryable_http_error``).  Format/JSON defects
    (``invalid_model_json`` etc.) are *not* transport failures.
    """
    if error is None:
        return False
    if isinstance(error, (TimeoutError, ConnectionError)):
        return True
    details: Dict[str, Any] = {}
    message = ""
    if isinstance(error, dict):
        details = error.get("details") if isinstance(error.get("details"), dict) else {}
        message = str(error.get("message") or "")
        code = str(error.get("error_code") or "")
    else:
        details = getattr(error, "details", None) or {}
        if not isinstance(details, dict):
            details = {}
        message = str(getattr(error, "message", "") or error)
        code = str(getattr(error, "code", "") or "")
    reason = str(details.get("reason") or "").strip().lower()
    if reason in _TRANSPORT_REASONS:
        return True
    if reason in ("invalid_model_json", "invalid_findings", "response_error"):
        return False
    status = details.get("upstream_status", details.get("status_code"))
    try:
        status_int = int(status) if status is not None else None
    except (TypeError, ValueError):
        status_int = None
    if status_int is not None:
        return status_int == 429 or 500 <= status_int < 600
    if reason == "http_error":
        return False  # non-429/5xx HTTP errors are not transport retries
    haystack = f"{code} {message}".lower()
    if any(marker in haystack for marker in _TRANSPORT_MARKERS):
        return True
    return bool(re.search(r"\bhttp 5\d\d\b", haystack))


def _backfill_outcome_is_machine_failure(outcome: Any) -> bool:
    """audit_backfill 复验 outcome 是否机器类失败（NO_VERDICT/传输），可重试。

    只认结构化信号：failure.code 在 MACHINE_FAILURE_CODES 内、failure
    标记 machine_failure/retryable、或 evidence 明示 verdict=NO_VERDICT。
    语义 TECH_REJECTED 一律不重试——其 failure 文本含哈希/数值子串
    （如 502/429）曾被旧 transportish 文本匹配误判，连重试 5 次白烧
    真 API 且拆掉已激活组（2026-12-21 resume3b 现场）。
    """
    failure = getattr(outcome, "failure", None)
    if failure is None:
        return False
    if isinstance(failure, dict):
        code = str(failure.get("code") or "")
        evidence = failure.get("evidence") if isinstance(failure.get("evidence"), dict) else {}
        if evidence.get("retryable") is False:
            return False
        return bool(
            code in MACHINE_FAILURE_CODES
            or failure.get("machine_failure")
            or failure.get("retryable")
            or str(evidence.get("verdict") or "").upper() == QA_VERDICT_NO_VERDICT
        )
    evidence = getattr(failure, "evidence", None)
    evidence = evidence if isinstance(evidence, dict) else {}
    if evidence.get("retryable") is False:
        return False
    return bool(
        str(getattr(failure, "code", "") or "") in MACHINE_FAILURE_CODES
        or getattr(failure, "machine_failure", False)
        or getattr(failure, "retryable", False)
        or str(evidence.get("verdict") or "").upper() == QA_VERDICT_NO_VERDICT
    )


def _backfill_exception_is_machine_failure(exc: BaseException) -> bool:
    """audit_backfill 复验抛出的异常是否机器类失败（NO_VERDICT/传输）。

    verify_package 对机器失败抛 IntegrationError（code 在
    MACHINE_FAILURE_CODES）；QA 模型传输失败经 OrchestratorError
    ERR_L2_QA_MODEL_FAILED + is_qa_transport_error 结构化判定；
    原生连接/超时异常按类型判定。禁止再对异常文本做数字子串匹配。
    """
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    code = str(getattr(exc, "code", "") or "")
    details = getattr(exc, "evidence", None) or getattr(exc, "details", None) or {}
    if details.get("retryable") is False:
        return False
    if code in MACHINE_FAILURE_CODES:
        return True
    if code == "ERR_L2_QA_MODEL_FAILED":
        return is_qa_transport_error(exc)
    return False


_EVIDENCE_DRIFT_ERRORS = {
    "verification_evidence.checks 与回执 verification_summary.checks 不一致",
    "evidence_sha256 与 verification_evidence 摘要不一致",
}


def _delegated_evidence_ref_drift_only(
    audit_errors: Any, delegated: Any, verification_evidence: Any,
) -> bool:
    """委托回执证据是否仅 evidence_ref 漂移（dirty 复验覆盖证据所致）。

    旧批次 dirty 复验曾把新 verification_evidence 覆盖进回执而委托
    回执不重签：checks 的 name/status 全同、全 PASS，仅 evidence_ref
    （含本次运行摘要）变化，evidence_sha256 随之不一致。此形态下
    回执的身份绑定（授权/候选/manifest/commit/tree）仍可全验，
    且须有原生 release_receipt 全验兜底才可兼容（调用方保证）；
    任一 check 增删、改名、状态变化或其它校验错误一律不兼容。
    """
    if not isinstance(audit_errors, (list, tuple)) or not audit_errors:
        return False
    if not set(audit_errors) <= _EVIDENCE_DRIFT_ERRORS:
        return False
    if not isinstance(delegated, dict) or not isinstance(verification_evidence, dict):
        return False
    summary_checks = ((delegated.get("verification_summary") or {}).get("checks")
                      if isinstance(delegated.get("verification_summary"), dict) else None)
    current_checks = verification_evidence.get("checks")
    if not isinstance(summary_checks, list) or not isinstance(current_checks, list):
        return False
    if len(summary_checks) != len(current_checks) or not summary_checks:
        return False
    for old, new in zip(summary_checks, current_checks):
        if not isinstance(old, dict) or not isinstance(new, dict):
            return False
        if old.get("name") != new.get("name") or old.get("status") != "PASS" \
                or new.get("status") != "PASS":
            return False
        if {k: v for k, v in old.items() if k != "evidence_ref"} != \
                {k: v for k, v in new.items() if k != "evidence_ref"}:
            return False
    return True


def qa_final_verdict(
    *, passed: bool, blocking_reasons: Sequence[str],
    release_gate_error: Optional[Dict[str, Any]] = None,
    l2_error: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Derive the three-state QA-FINAL verdict from legacy report fields.

    A not-executed prerequisite or a transport failure means QA-FINAL
    issued no judgement at all, so the verdict is NO_VERDICT even when
    other blockers (e.g. L1) are also recorded -- they stay in
    ``blocking_reasons`` for the resumed run to re-judge.  REJECT is
    reserved for a QA-FINAL that actually executed and judged not-pass.
    """
    transport = is_qa_transport_error(l2_error) if l2_error else False
    prerequisites_failed = bool(release_gate_error)
    l2_executed = not prerequisites_failed and not transport and not (
        l2_error and str(l2_error.get("error_code") or "") == "ERR_TOTAL_QA_PREREQUISITES")
    if passed:
        return {"verdict": QA_VERDICT_PASS, "retryable": False,
                "l2_qa_executed": True, "verdict_reason": "qa_final_passed"}
    if prerequisites_failed or transport:
        return {
            "verdict": QA_VERDICT_NO_VERDICT, "retryable": True,
            "l2_qa_executed": False,
            "verdict_reason": ("qa_prerequisites_not_executed"
                               if prerequisites_failed else "l2_qa_transport_failed"),
        }
    return {"verdict": QA_VERDICT_REJECT, "retryable": False,
            "l2_qa_executed": l2_executed,
            "verdict_reason": "qa_final_rejected"}


# ---------------------------------------------------------------------------
# TECH revision early cutoff (P0-5 minimal)
# ---------------------------------------------------------------------------
# When a bootstrap/TECH package is revised, downstream merged groups were
# unconditionally dirtied (and, at the service layer, their deliveries
# cleared for re-production).  Minimal early cutoff: if the revision's
# *interface surface* -- contract/generated/registry/binding/harness files
# plus the ST_/EVT_/IN_ symbol set declared in artifact texts -- is
# byte-identical to the superseded package's, downstream groups keep
# MERGED (delivery preserved, no re-production, no re-verify).  Any
# interface change, or an unknown surface (blob-only artifacts without
# text), falls back to the conservative DIRTY + reverify-only path.
# Boundary: non-interface runtime changes inside TECH are not re-verified
# per downstream group under cutoff; QA-FINAL still verifies the whole
# tree before release, so the release gate is not weakened.

_INTERFACE_PATH_MARKERS = (
    "contracts/", "game/src/generated/", "game/tests/scenarios/",
    "tech_profile", "state_events", "asset_schemas", "modules_registry",
    "module_binding", "_system.json", "replay_harness", "scenario_replay",
)
_SYMBOL_RE = re.compile(r"\b(?:ST|EVT|IN)_[A-Z0-9_]+\b")


def interface_surface(payload: Any) -> Optional[Dict[str, Any]]:
    """Interface surface of a stored package payload, or None if unknown."""
    artifacts = (payload or {}).get("artifacts") if isinstance(payload, dict) else None
    if not isinstance(artifacts, dict) or not artifacts:
        return None
    files: Dict[str, str] = {}
    symbols: Set[str] = set()
    saw_text = False
    for artifact in artifacts.values():
        if not isinstance(artifact, dict):
            return None
        for entry in artifact.get("files") or []:
            if not isinstance(entry, dict) or not entry.get("path"):
                return None
            path = str(entry["path"]).replace("\\", "/")
            if any(marker in path for marker in _INTERFACE_PATH_MARKERS):
                files[path] = str(entry.get("sha256") or "")
            text = entry.get("text")
            if isinstance(text, str):
                saw_text = True
                symbols.update(_SYMBOL_RE.findall(text))
    if not saw_text and not files:
        return None  # blob-only package: surface unknown, stay conservative
    surface = {"files": files, "symbols": sorted(symbols)}
    surface["sha256"] = stable_json_sha256(surface)
    return surface


def early_cutoff_decision(old_payload: Any, new_payload: Any) -> Dict[str, Any]:
    """P0-5: may downstream groups skip dirtying for this TECH revision?"""
    old = interface_surface(old_payload)
    new = interface_surface(new_payload)
    if old is None or new is None:
        return {"cutoff": False, "reason": "interface_surface_unknown",
                "old_interface_sha256": (old or {}).get("sha256"),
                "new_interface_sha256": (new or {}).get("sha256")}
    if old["sha256"] == new["sha256"]:
        return {"cutoff": True, "reason": "interface_surface_unchanged",
                "old_interface_sha256": old["sha256"],
                "new_interface_sha256": new["sha256"]}
    changed_symbols = sorted(set(old["symbols"]) ^ set(new["symbols"]))
    changed_files = sorted(
        p for p in {*old["files"], *new["files"]}
        if old["files"].get(p) != new["files"].get(p))
    return {"cutoff": False, "reason": "interface_surface_changed",
            "old_interface_sha256": old["sha256"],
            "new_interface_sha256": new["sha256"],
            "changed_symbols": changed_symbols[:20],
            "changed_interface_files": changed_files[:20]}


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
        release_contracts=None,
        release_plan_provider=None,
        require_published_plan=False,
        check_config_provider=None,
        machine_failure_retries=1,
        max_seam_rework_attempts=2,
        seam_env_provider=None,
        seam_build_smoke_runner=None,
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
        self.release_contracts = deepcopy(release_contracts if release_contracts is not None else [])
        self.release_plan_provider = release_plan_provider
        self.require_published_plan = require_published_plan
        self.check_config_provider = check_config_provider
        # 机器失败（L2 QA 模型失败/工作树等）有界自动重触发次数：包回
        # QUEUED 后无人再调 run_merge 是 HTML 真跑的死等点，故在同一次
        # run_merge 内重试；默认 1 次额外尝试，耗尽仍抛机器失败、包保持
        # QUEUED 可由运营再次 receive 重触发。设 0 关闭。
        self.machine_failure_retries = max(0, int(machine_failure_retries))
        self.max_seam_rework_attempts = max(1, int(max_seam_rework_attempts))
        self.seam_env_provider = seam_env_provider
        self.seam_build_smoke_runner = seam_build_smoke_runner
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

    def write_scope_base(self, project_id, spec_version, scope):
        git = self._git(project_id, spec_version)
        if not (git.repo_dir / ".git").exists():
            return {}
        head = main_head(git)
        paths = _git_bytes(git, ["ls-tree", "-r", "--name-only", "-z", head]).decode("utf-8")
        return {path: _blob_digest(git, head, path) for path in paths.split("\x00")
                if path and is_path_allowed(path, scope)}

    def _release_contract(self, project_id, spec_version, *, required=True, plan=None):
        if not isinstance(self.release_contracts, list):
            raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "发布审批配置必须为列表。")
        options = [item for item in self.release_contracts if isinstance(item, dict)
                   and (item.get("project_id"), item.get("spec_version")) == (project_id, spec_version)]
        if not options and not required:
            return None
        if len(options) != 1:
            raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "必须有唯一的运营审批发布配置。",
                                   {"reason": "release_contract_missing_or_ambiguous"})
        try:
            contract = ReleaseContract.model_validate(options[0])
        except ValueError as exc:
            raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "运营审批发布配置无效。",
                                   {"reason": "release_contract_invalid", "validation": str(exc)}) from exc
        if plan is None:
            plan = self._current_plan(project_id, spec_version)
        published = plan.get("published_plan")
        if self.require_published_plan and not published:
            raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "正式发布须有 L2 发布的权威计划。",
                                   {"reason": "published_plan_missing"})
        if published:
            authoritative = published["groups"]
            required_groups = [gid for gid, entry in authoritative.items() if entry["required"]]
            optional_groups = [gid for gid, entry in authoritative.items() if not entry["required"]]
            if (set(contract.required_groups) != set(required_groups)
                    or set(contract.optional_groups) != set(optional_groups)
                    or contract.engine != published["acceptance"]["engine"]):
                raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "运营审批与 L2 分组或引擎冲突。",
                                       {"reason": "release_plan_changed"})
        groups = set(contract.required_groups + contract.optional_groups)
        if published and plan.get("acceptance_revisions") and plan.get("graph_sha256") != contract.plan_sha256:
            revisions = plan["acceptance_revisions"]
            current = plan["graph_sha256"]
            approved = contract.plan_sha256
            cursor = approved
            predecessors = []
            for revision in revisions:
                if revision["from_plan_sha256"] == cursor:
                    predecessors.append(cursor)
                    cursor = revision["to_plan_sha256"]
            if predecessors and cursor == current == published.get("plan_sha256"):
                contract = contract.model_copy(update={
                    "plan_sha256": current,
                    "superseded_plan_sha256s": sorted(set(contract.superseded_plan_sha256s) | set(predecessors)),
                })
        if (not plan or plan.get("revoked") or plan.get("graph_sha256") != contract.plan_sha256
                or set(plan.get("groups") or {}) != groups):
            raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "审批配置与当前执行计划不一致。",
                                   {"reason": "release_plan_changed", "approved_plan": contract.plan_sha256,
                                    "current_plan": (plan or {}).get("graph_sha256")})
        return contract

    # -- SYS scenario approval (approved-by-plan) -------------------------------
    # 场景在合流验证时著写，运营跑前无法预批准文件哈希（死锁）。运营批准
    # 已发布计划+handoff（acceptance.scenarios="approved-by-plan"）时，
    # 场景集在合流回执里逐文件记哈希、发布门核对回执与 head 一致；
    # contract 逐文件预批准哈希（scenario_files 非空）时保持旧严格口径。

    def _acceptance_evidence(self, project_id, spec_version):
        return published_acceptance_evidence(
            self._current_plan(project_id, spec_version).get("published_plan"))

    def _frozen_scenarios(self, project_id, spec_version, session, bundle, synthetic):
        published = self._current_plan(project_id, spec_version).get("published_plan")
        if synthetic:
            raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "正式验收需要真实交接上下文。",
                                   {"reason": "synthetic_context"})
        try:
            files = require_frozen_context(published, session, bundle)
            if self.check_config_provider is not None:
                current = self.check_config_provider(session, bundle)
                evidence = published_acceptance_evidence(published)
                basis = published["acceptance"]["acceptance_basis"]
                if (current["config_sha256"] != evidence["check_config_sha256"]
                        or (evidence.get("acceptance_contract_sha256")
                            and current["checks"] != basis["deterministic_checks"])):
                    raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "检查配置已偏离验收计划。",
                                           {"reason": "check_config_drift"})
            return files
        except OrchestratorError as exc:
            raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, exc.message,
                                   {"reason": exc.code}) from exc

    def _effective_scenario_contract(self, project_id, spec_version, contract):
        published = self._current_plan(project_id, spec_version).get("published_plan")
        files = approved_scenario_files(published)
        if files is None:
            raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "缺少 L2 批准的验收场景。",
                                   {"reason": "approved_scenarios_missing"})
        approved = {path: file["sha256"] for path, file in files.items()}
        if contract.scenario_files and contract.scenario_files != approved:
            raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "运营场景清单与 L2 批准物冲突。",
                                   {"reason": "scenario_contract_drift"})
        return contract.model_copy(update={
            "scenario_files": approved, "scenario_sha256": stable_json_sha256(approved),
        })

    def _bind_acceptance_receipt(self, receipt, contract, project_id, spec_version, outcome):
        receipt["release_binding"] = contract.identity
        receipt["acceptance_basis_sha256"] = self._acceptance_evidence(project_id, spec_version)["acceptance_basis_sha256"]
        receipt["task_evidence_sha256"] = stable_json_sha256({
            "l1": outcome.l1_reports, "l2": outcome.l2_reports,
        })
        receipt.pop("receipt_sha256", None)
        receipt["receipt_sha256"] = stable_json_sha256(receipt)

    def _run_with_machine_retry(self, fn):
        """机器类失败有界重触发：fn 抛 MACHINE_FAILURE_CODES 时重试。

        包在 _verify_and_merge 内已回 QUEUED 并 bump attempt；重试即再次
        验证同一包（L2 QA 模型瞬时失败可自愈）。非机器失败不重试。
        """
        retries = 0
        while True:
            try:
                return fn()
            except IntegrationError as exc:
                if exc.code not in MACHINE_FAILURE_CODES or retries >= self.machine_failure_retries:
                    raise
                retries += 1
                logger.warning(
                    "total merge machine failure %s, auto-retry %s/%s",
                    exc.code, retries, self.machine_failure_retries)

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
                "merged_at": merging_merged_at or utc_now_iso(),
                "verification_mode": merging_mode,
            }
        return {
            "check_version": CHECK_VERSION,
            "project_id": project_id,
            "spec_version": spec_version,
            "rework_generation": self._rework_generation(self.store.get_integration(project_id, spec_version)),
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
                        delta = run_git(self._git(project_id, spec_version), [
                            "diff", "--name-only", "--no-renames", base, commit, "--",
                            ".", f":(exclude){TOTAL_MANIFEST_FILENAME}"])
                        cutoff = {"cutoff": not bool(delta.strip()), "reason": "candidate_tree_delta",
                                  "base_commit": base, "candidate_commit": commit}
                    except IntegrationError:
                        pass
            elif is_bootstrap:
                cutoff = early_cutoff_decision(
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
        self._maybe_auto_complete(project_id, spec_version)
        return {"superseded": superseded, "dirty_groups": dirtied,
                "early_cutoff_groups": early_cutoff_groups,
                "early_cutoff": cutoff, "graph_source": graph_source}

    def _maybe_auto_complete(self, project_id: str, spec_version: str) -> bool:
        row = self.store.get_integration(project_id, spec_version)
        if not row or row.get("completion"):
            return False
        if row.get("state") == TotalIntegrationState.REWORK.value:
            # reject_total 后旧包仍是 MERGED（改版包合入时才 SUPERSEDED）：
            # 清单表面齐全也不能自动完成，否则 reconcile / run_qa_final 会
            # 在改版合入前于旧 head 上重组 completion、重跑 QA，静默跳过
            # 返工。改版合入的 _after_merge_bookkeeping 先把 REWORK 翻回
            # COLLECTING 再调本函数，故正常改版收尾不受影响。
            return False
        expected = row.get("expected_groups")
        if not expected:
            return False
        blockers, missing, merged_count = self._completion_blockers(project_id, spec_version)
        if blockers or missing or not merged_count:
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

        merged_at = utc_now_iso()
        qa_config = self._qa_config()
        published = self._current_plan(project_id, spec_version).get("published_plan")
        frozen = (self._frozen_scenarios(project_id, spec_version, sess, bund, synthetic)
                  if approved_scenario_files(published) is not None
                  or (self.require_published_plan and not is_mock_qa_config(qa_config)) else None)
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
                independent_receipt = build_candidate_receipt(
                    git, row, outcome, group_entry, artifacts, remove_paths,
                    previous_writers(git, outcome.integration_base, packages,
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
        # Phase 1 (v2.4 R5-2): persist promotion_pending intent BEFORE Git fast-forward.
        if not row.get("promotion_pending"):
            row = self.store.update_package(
                project_id, spec_version, row["group_id"], row["package_sha256"],
                promotion_pending=True,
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
        # Phase 3 (v2.4 R5-2): single SQLite transaction marks MERGED, clears
        # promotion_pending, updates head, supersedes ALL old-head seam rows,
        # and creates PENDING rows for ready checkpoints on the new head.
        new_head_commit: Optional[str] = None
        new_head_tree: Optional[str] = None
        if (git.repo_dir / ".git").exists():
            try:
                new_head_commit = main_head(git)
                new_head_tree = head_tree(git, new_head_commit)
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
        self._emit(
            project_id, spec_version, EVENT_TOTAL_PACKAGE_MERGED,
            {"group_id": row["group_id"], "package_sha256": row["package_sha256"],
             "candidate_commit": row.get("candidate_commit"), "merged_at": merged_at,
             "approved_by": approved_by, "dirty_groups": bookkeeping["dirty_groups"],
             "delegation_receipt": bool(extra.get("merge_audit_receipt")),
             "superseded_seam_receipts": committed["superseded_seam_receipts"],
             "pending_seam_checkpoints": committed["pending_checkpoints"]},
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
        qa_config = self._qa_config()
        published = self._current_plan(project_id, spec_version).get("published_plan")
        frozen = (self._frozen_scenarios(project_id, spec_version, sess, bund, synthetic)
                  if approved_scenario_files(published) is not None
                  or (self.require_published_plan and not is_mock_qa_config(qa_config)) else None)
        original_commit = row.get("candidate_commit")
        original_receipt = self._stored_receipt(row)
        try:
            outcome = verify_package(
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

    # -- completion -----------------------------------------------------------------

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
            if self.require_published_plan and not is_mock_qa_config(self._qa_config()) and not plan.get("published_plan"):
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
        formal = self.require_published_plan and not is_mock_qa_config(self._qa_config())
        if formal and approved_scenario_files(plan.get("published_plan")) is None:
            blockers["APPROVED_ACCEPTANCE_BASIS_REQUIRED"] = []
            return blockers, [], 0
        expected = sorted(self._planned_groups(plan))
        if not expected:
            blockers["PLAN_UNAVAILABLE"] = []
            return blockers, [], 0
        contract = self._release_contract(project_id, spec_version, required=False, plan=plan)
        if formal and contract is None:
            blockers["RELEASE_CONTRACT_REQUIRED"] = []
            return blockers, expected, 0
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

    def _release_withdrawals(self, project_id, spec_version):
        return [event["payload"] for event in self.store.list_events(
            project_id, spec_version, event_type="total_optional_withdrawal", limit=None)]

    def _backfill_release_receipts(self, project_id, spec_version, contract, session, bundle, config):
        plan = self.release_plan_provider(project_id, spec_version)
        revisions = {item["from_plan_sha256"]: item["change_id"]
                     for item in (plan or {}).get("acceptance_revisions", [])}
        if not contract.audit_backfill and not revisions:
            return
        git = self._git(project_id, spec_version)
        head = clean_head(git)
        acceptance = self._acceptance_evidence(project_id, spec_version) or {}
        packages = self.store.list_packages(project_id, spec_version)
        on_main = run_git(git, ["rev-list", "--first-parent", "--reverse", head]).splitlines()
        by_commit = {row.get("candidate_commit"): row for row in packages}
        if set(contract.audit_backfill) - set(on_main[1:]):
            raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "审批的回填提交不在当前合流履历。",
                                   {"reason": "backfill_candidate_unverifiable"})
        for commit in on_main[1:]:
            row = by_commit.get(commit)
            entry = ((row or {}).get("payload") or {}).get("group_entry") or {}
            grant_graph = (entry.get("release_authorization") or {}).get("graph_sha256")
            change_id = revisions.get(grant_graph) if grant_graph in contract.superseded_plan_sha256s else None
            audit_id = contract.audit_backfill.get(commit) or (f"CCR-{change_id}" if change_id else None)
            if not audit_id:
                continue
            if row is None or row["status"] not in {"MERGED", "SUPERSEDED"}:
                raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "审计回填找不到原合流候选。",
                                       {"reason": "backfill_candidate_unverifiable", "candidate_commit": commit})
            original = row.get("receipt") or {}
            independent = original.get("release_receipt") or {}
            if (contract.binding_matches(independent.get("release_binding"))
                    and independent.get("acceptance_basis_sha256") == acceptance.get("acceptance_basis_sha256")
                    and independent.get("task_evidence_sha256")):
                continue
            gid = row["group_id"]
            group_entry, artifacts, original_session, original_bundle, synthetic, _ = self._package_context(
                project_id, spec_version, row)
            current_manifest = ((plan.get("dispatched") or {}).get(gid) or {}).get("manifest") or {}
            authorization = group_entry.get("release_authorization")
            if not authorization:
                v6 = group_entry.get("v6") or {}
                delegated = original.get("merge_audit_receipt") or {}
                audit = validate_merge_audit_receipt(
                    delegated, original.get("verification_evidence"), group_id=gid,
                    authorization_id=current_manifest.get("authorization_id"),
                    revision_seq=current_manifest.get("revision_seq"), task_ids=v6.get("task_ids"),
                    candidate_id=row.get("candidate_id"), manifest_sha256=stable_json_sha256(current_manifest),
                    target_branch=(v6.get("delegation") or {}).get("target_branch"),
                )
                if (current_manifest.get("authorization_id") and audit["valid"]
                        and delegated.get("git_commit_sha") == commit
                        and delegated.get("git_tree_sha") == row["candidate_tree"]):
                    authorization = {
                        "authorization_id": current_manifest["authorization_id"],
                        "revision_seq": current_manifest.get("revision_seq"),
                        "graph_sha256": current_manifest.get("graph_sha256"),
                        "manifest_sha256": stable_json_sha256(current_manifest),
                    }
            # 原授权核验两条等价路径：
            # 1) 组未重派单：原授权 manifest 与当前派单 manifest 摘要一致；
            # 2) 组已重派单（计划迁移后新 authorization/revision/graph）：
            #    当前 manifest 必然与原授权不同，改按合流当时留下的证据链
            #    核验原授权——graph 须在运营契约承认的 superseded 链内
            #    （与 build_candidate_receipt 同一口径）、任务范围与当前
            #    published_plan 逐项一致、v6 上下文与原授权一致，且在场的
            #    委托合流回执/原生发布回执须全部按原授权校验通过（至少
            #    一件在场）。任一在场证据校验失败即不可核验，不跳过。
            matches_current = bool(
                current_manifest and authorization
                and authorization.get("manifest_sha256") == stable_json_sha256(current_manifest))
            original_chain = False
            if authorization and authorization.get("authorization_id") and not matches_current:
                v6 = group_entry.get("v6") or {}
                published_group = (((plan.get("published_plan") or {}).get("groups") or {})
                                   .get(gid) or {})
                graph_ok = authorization.get("graph_sha256") in {
                    contract.plan_sha256, *contract.superseded_plan_sha256s}
                scope_ok = bool(
                    gid in contract.required_groups + contract.optional_groups
                    and published_group.get("task_ids")
                    and set(published_group["task_ids"])
                    == {str(t) for t in group_entry.get("task_ids") or []})
                v6_ok = not v6 or (
                    v6.get("authorization_id") == authorization.get("authorization_id")
                    and v6.get("revision_seq") == authorization.get("revision_seq")
                    and v6.get("artifact_manifest_sha256")
                    == authorization.get("manifest_sha256"))
                delegated = original.get("merge_audit_receipt") or {}
                delegated_ok = None
                if delegated:
                    audit = validate_merge_audit_receipt(
                        delegated, original.get("verification_evidence"), group_id=gid,
                        authorization_id=authorization.get("authorization_id"),
                        revision_seq=authorization.get("revision_seq"),
                        task_ids=v6.get("task_ids") or group_entry.get("task_ids"),
                        candidate_id=row.get("candidate_id"),
                        manifest_sha256=authorization.get("manifest_sha256"),
                        target_branch=(v6.get("delegation") or {}).get("target_branch"),
                    )
                    delegated_ok = bool(
                        audit["valid"]
                        and delegated.get("git_commit_sha") == commit
                        and delegated.get("git_tree_sha") == row["candidate_tree"]
                        and delegated.get("integration_base") == row.get("integration_base"))
                native_ok = None
                if independent:
                    native_ok = bool(
                        independent.get("authorization") == authorization
                        and independent.get("group_id") == gid
                        and independent.get("package_sha256") == row["package_sha256"]
                        and independent.get("candidate_id") == row.get("candidate_id")
                        and independent.get("candidate_commit") == commit
                        and independent.get("candidate_tree") == row.get("candidate_tree")
                        and independent.get("integration_base") == row.get("integration_base")
                        and independent.get("receipt_sha256") == stable_json_sha256(
                            {k: v for k, v in independent.items() if k != "receipt_sha256"}))
                if delegated_ok is False and native_ok and _delegated_evidence_ref_drift_only(
                        audit.get("errors"), delegated, original.get("verification_evidence")) \
                        and delegated.get("git_commit_sha") == commit \
                        and delegated.get("git_tree_sha") == row["candidate_tree"] \
                        and delegated.get("integration_base") == row.get("integration_base"):
                    # 旧批次兼容：dirty 复验覆盖 verification_evidence
                    # 致委托回执仅 evidence_ref 漂移；身份绑定全验 +
                    # 原生回执全验兜底，不免核验（见 helper 说明）。
                    delegated_ok = True
                evidence = [ok for ok in (delegated_ok, native_ok) if ok is not None]
                original_chain = bool(
                    graph_ok and scope_ok and v6_ok and evidence and all(evidence))
            if (not authorization or not authorization.get("authorization_id")
                    or not (matches_current or original_chain)
                    or head_tree(git, commit) != row.get("candidate_tree")
                    or synthetic or original.get("verification_mode") != "real"):
                raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "原提交或原授权无法审计核验，须重建候选。",
                                       {"reason": "backfill_authorization_unverifiable", "candidate_commit": commit,
                                        "group_id": gid})
            verify_session, verify_bundle = session or original_session, bundle or original_bundle
            frozen = self._frozen_scenarios(project_id, spec_version, verify_session, verify_bundle, synthetic)
            effective_contract = self._effective_scenario_contract(project_id, spec_version, contract)
            verify_scenario_binding(git, head, effective_contract.scenario_files, complete=False)
            repro_key = stable_json_sha256({"audit_backfill": commit, **contract.identity})
            try:
                # Audit-backfill reverification retry: only machine-class
                # (NO_VERDICT/transport) failures retry, up to 5 attempts,
                # judged structurally (_backfill_*_is_machine_failure).
                # Semantic TECH_REJECTED never retries. Each failure is
                # logged so the cause is visible in run logs.
                outcome = None
                for attempt in range(1, 6):
                    try:
                        outcome = verify_package(
                            self._manager, git, self._verify_root(project_id, spec_version),
                            (session or original_session).model_copy(deep=True), bundle or original_bundle,
                            group_entry=group_entry, artifacts=artifacts, package_sha256=repro_key,
                            candidate_id=row["candidate_id"], qa_config=config, blob_store=self.blob_store,
                            approved_scenarios=frozen,
                            published_plan=(plan or {}).get("published_plan") if frozen is not None else None,
                        )
                    except Exception as exc:  # QA transport raises, not outcome
                        text = str(exc)
                        print(f"[backfill] {gid} attempt {attempt}/5 exception={text[:600]}",
                              flush=True)
                        # 只重试机器类（NO_VERDICT/传输）失败，结构化判定；
                        # 语义失败与文本含数字子串一律不重试。
                        if attempt == 5 or not _backfill_exception_is_machine_failure(exc):
                            raise
                        continue
                    if outcome.verdict == "TECH_ACCEPTED" and outcome.verification_mode == "real":
                        break
                    failure_text = str(getattr(outcome, "failure", "") or "")
                    print(f"[backfill] {gid} attempt {attempt}/5 verdict={outcome.verdict} "
                          f"mode={outcome.verification_mode} failure={failure_text[:6000]}",
                          flush=True)
                    # 语义 TECH_REJECTED/SUSPENDED 不重试：重试只会重复同一
                    # 判定并白烧真 API；机器类失败才进入下一 attempt。
                    if not _backfill_outcome_is_machine_failure(outcome):
                        break
                if outcome.verdict != "TECH_ACCEPTED" or outcome.verification_mode != "real":
                    raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "旧候选未通过当前审批场景复验。",
                                           {"reason": "backfill_reverification_failed", "candidate_commit": commit,
                                            "group_id": gid, "verdict": outcome.verdict,
                                            "verification_mode": outcome.verification_mode,
                                            "failure": str(getattr(outcome, "failure", "") or "")[:2000]})
                reverified_commit = outcome.candidate_commit
                outcome.candidate_commit = commit
                outcome.candidate_tree = row["candidate_tree"]
                outcome.integration_base = row["integration_base"]
                outcome.managed_outputs = sorted(
                    set(original.get("managed_outputs") or [])
                    | set(getattr(outcome, "managed_outputs", None) or []))
                outcome.tree_files = {**(original.get("tree_files") or {}),
                                      **(getattr(outcome, "tree_files", None) or {})}
                proof = build_candidate_receipt(
                    git, row, outcome, {**group_entry, "release_authorization": authorization},
                    artifacts, [], previous_writers(
                        git, row["integration_base"], packages,
                        extra_receipts=self._release_withdrawals(project_id, spec_version)),
                    contract=effective_contract, reverified_commit=reverified_commit,
                )
                self._bind_acceptance_receipt(proof, contract, project_id, spec_version, outcome)
            finally:
                git._run_git(["update-ref", "-d", candidate_ref_for(gid, repro_key)])
            proof.pop("receipt_sha256")
            proof.update(origin="audit_backfill", audit_id=audit_id,
                         reverified_against=head, original_receipt_sha256=stable_json_sha256(original))
            proof["receipt_sha256"] = stable_json_sha256(proof)
            row = self.store.update_package(
                project_id, spec_version, gid, row["package_sha256"],
                receipt={**original, "release_receipt": proof,
                         "backfill_previous_receipt": original,
                         "l1_reports": outcome.l1_reports, "l2_reports": outcome.l2_reports,
                         "backfill_original_authorization": authorization,
                         "backfill_verification": outcome.verification},
            )
            packages = [row if item.get("candidate_commit") == commit else item for item in packages]

    def _withdraw_failed_optionals(self, project_id, spec_version, contract):
        git = self._git(project_id, spec_version)
        packages = self.store.list_packages(project_id, spec_version)
        latest = self._latest_by_group(packages)
        plan = self.release_plan_provider(project_id, spec_version)
        for gid in contract.optional_groups:
            failed = latest.get(gid) or {}
            if failed.get("status") not in {"REJECTED", "SUSPENDED_REQ_DEFECT"}:
                continue
            head = clean_head(git)
            if not any(row["group_id"] == gid and row.get("candidate_commit")
                       and is_ancestor(git, row["candidate_commit"], head) for row in packages):
                continue
            failure_sha = stable_json_sha256({"package": failed["package_sha256"],
                                              "failure": failed.get("failure")})
            withdrawals = self._release_withdrawals(project_id, spec_version)
            if any(receipt["group_id"] == gid and receipt["failure_sha256"] == failure_sha
                   and is_ancestor(git, receipt["candidate_commit"], head) for receipt in withdrawals):
                self._supersede_withdrawn(project_id, spec_version, git, head, packages, gid)
                continue
            downstream, _source = self._downstream_closure(
                project_id, spec_version, gid, plan.get("groups"))
            if any((latest.get(dep) or {}).get("status") == TotalPackageStatus.MERGED.value
                   for dep in downstream):
                raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "失败的可选组已有合流依赖方，不能安全撤除。",
                                       {"reason": "optional_withdrawal_has_dependents", "group_id": gid})
            history = verify_release_history(git, head, packages, extra_receipts=withdrawals)
            sources = optional_withdrawal_paths(history, gid)
            verify_root = self._verify_root(project_id, spec_version)
            verify_root.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(prefix="optional-withdrawal-", dir=verify_root, ignore_cleanup_errors=True) as temp:
                checkout = Path(temp) / "wt"
                if not git.create_worktree(checkout, head):
                    raise IntegrationError(ERR_WORKTREE_CREATE, "无法创建可选组撤除检出。")
                try:
                    for path, source in sources.items():
                        if source:
                            run_git(git, ["--literal-pathspecs", "restore", "--source", source,
                                          "--staged", "--worktree", "--", path], cwd=checkout)
                        elif (checkout / path).is_file():
                            run_git(git, ["--literal-pathspecs", "rm", "--", path], cwd=checkout)
                    manifest_path = checkout / TOTAL_MANIFEST_FILENAME
                    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                    manifest["packages"] = [entry for entry in manifest["packages"] if entry["group_id"] != gid]
                    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                                             encoding="utf-8", newline="\n")
                    run_git(git, ["add", "--", TOTAL_MANIFEST_FILENAME], cwd=checkout)
                    run_git(git, ["commit", "--allow-empty", "-m", f"Withdraw failed optional group {gid}"],
                            cwd=checkout)
                    commit = run_git(git, ["rev-parse", "HEAD"], cwd=checkout)
                    receipt = build_withdrawal_receipt(git, gid, head, commit, sources, contract, failure_sha)
                    self.store.add_event(project_id, spec_version, "total_optional_withdrawal",
                                         receipt, source=TOTAL_EVENT_SOURCE)
                    publish_candidate(git, candidate_commit=commit, candidate_tree=receipt["candidate_tree"],
                                      integration_base=head)
                finally:
                    git.remove_worktree(checkout)
            self._sync_head(project_id, spec_version)
            self._supersede_withdrawn(project_id, spec_version, git, commit, packages, gid)

    def _supersede_withdrawn(self, project_id, spec_version, git, head, packages, group_id):
        for row in packages:
            if (row["group_id"] == group_id and row["status"] in {"MERGED", "DIRTY"}
                    and row.get("candidate_commit") and is_ancestor(git, row["candidate_commit"], head)):
                self.store.update_package(
                    project_id, spec_version, group_id, row["package_sha256"],
                    status=TotalPackageStatus.SUPERSEDED.value, promotion_pending=False,
                )

    def _release_gate(self, project_id, spec_version, git, head, *, engine=None):
        contract = self._release_contract(project_id, spec_version)
        if contract.engine not in RELEASE_ENTRY_ENGINES or (engine and engine != contract.engine):
            raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "所选引擎没有匹配的真实入口发布验收。",
                                   {"reason": "release_entry_unsupported", "engine": engine or contract.engine})
        packages = self.store.list_packages(project_id, spec_version)
        latest = self._latest_by_group(packages)
        missing = [gid for gid in contract.required_groups
                   if (latest.get(gid) or {}).get("status") != TotalPackageStatus.MERGED.value]
        if missing:
            raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "必需组尚未全部合流。",
                                   {"reason": "required_groups_incomplete", "missing_groups": missing})
        history = verify_release_history(git, head, packages,
                                         extra_receipts=self._release_withdrawals(project_id, spec_version))
        approved_groups = set(contract.required_groups + contract.optional_groups)
        current_plan = self.release_plan_provider(project_id, spec_version)
        published = current_plan.get("published_plan") or {}
        effective = self._effective_scenario_contract(project_id, spec_version, contract)
        acceptance_evidence = published_acceptance_evidence(published)
        group_task_evidence = {}
        withdrawals = self._release_withdrawals(project_id, spec_version)
        for gid in contract.optional_groups:
            failed = latest.get(gid) or {}
            if failed.get("status") == TotalPackageStatus.MERGED.value:
                continue
            if not any(row["group_id"] == gid and row.get("candidate_commit")
                       and is_ancestor(git, row["candidate_commit"], head) for row in packages):
                continue
            failed_identity = stable_json_sha256({"package": failed.get("package_sha256"),
                                                  "failure": failed.get("failure")})
            if not any(receipt["group_id"] == gid and receipt["failure_sha256"] == failed_identity
                       and receipt["receipt_sha256"] in history["receipts"] for receipt in withdrawals):
                raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "失败的可选组尚未安全撤除。",
                                       {"reason": "optional_withdrawal_required", "group_id": gid})
        for gid, row in latest.items():
            if row["status"] != TotalPackageStatus.MERGED.value:
                continue
            receipt = row.get("receipt") or {}
            independent = receipt.get("release_receipt") or {}
            dispatch = (current_plan.get("dispatched") or {}).get(gid) or {}
            manifest = dispatch.get("manifest") or {}
            authorization = independent.get("authorization") or {}
            # audit_backfill 回执绑定原授权（重派单后与当前 manifest
            # 必然不同）：以回填时核验过的 backfill_original_authorization
            # 为准（verify_release_history 已校验一致），不要求等于
            # 当前派单；原生回执仍须绑定当前 manifest。
            if independent.get("origin") == "audit_backfill":
                authorization_ok = bool(
                    authorization
                    and authorization == receipt.get("backfill_original_authorization"))
            else:
                authorization_ok = bool(
                    manifest.get("authorization_id")
                    and authorization.get("authorization_id") == manifest["authorization_id"]
                    and authorization.get("manifest_sha256") == stable_json_sha256(manifest))
            # 历史 rework_stop 已被 L2 TECH_ACCEPTED 当前包 supersede
            # 时不阻断发布门（与 _completion_blockers 同口径，波69/79）。
            _audit = ((dispatch.get("delivery") or {}).get("e8_audit") or {})
            _accepted = (_audit.get("status") == "TECH_ACCEPTED"
                         and _audit.get("package_sha256") == row["package_sha256"])
            if (gid not in approved_groups or not row.get("candidate_commit")
                    or (dispatch.get("rework_stop") and not _accepted)
                    or any(old.get("package_sha256") == row["package_sha256"]
                           for old in dispatch.get("revoked_deliveries") or [])
                    or independent.get("receipt_sha256") not in history["receipts"]
                    or not contract.binding_matches(independent.get("release_binding"))
                    or not authorization_ok
                    or receipt.get("verification_mode") != "real"):
                raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "组缺少绑定当前审批的有效合流回执。",
                                       {"reason": "active_candidate_receipt_invalid", "group_id": gid})
            l1 = receipt.get("l1_reports") or {}
            l2 = receipt.get("l2_reports") or {}
            tasks = published["groups"][gid]["task_ids"]
            task_sha = stable_json_sha256({"l1": l1, "l2": l2})
            if (independent.get("acceptance_basis_sha256") != acceptance_evidence["acceptance_basis_sha256"]
                    or independent.get("task_evidence_sha256") != task_sha
                    or any(l1.get(tid, {}).get("passed") is not True
                           or l2.get(tid, {}).get("decision") != "PASS" for tid in tasks)):
                raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "组验收证据缺失或与当前依据不符。",
                                       {"reason": "group_task_evidence_invalid", "group_id": gid})
            group_task_evidence[gid] = task_sha
            v6 = ((((row.get("payload") or {}).get("group_entry") or {}).get("v6")) or {})
            if is_delegated(v6):
                audit_receipt = receipt.get("merge_audit_receipt") or {}
                audit = validate_merge_audit_receipt(
                    audit_receipt, receipt.get("verification_evidence"), group_id=gid,
                    authorization_id=v6.get("authorization_id"), revision_seq=v6.get("revision_seq"),
                    task_ids=v6.get("task_ids"), candidate_id=row.get("candidate_id"),
                    manifest_sha256=v6.get("artifact_manifest_sha256"),
                    target_branch=v6["delegation"]["target_branch"],
                )
                drift_compat = (
                    independent.get("origin") == "audit_backfill"
                    and _delegated_evidence_ref_drift_only(
                        audit.get("errors"), audit_receipt,
                        receipt.get("verification_evidence")))
                if ((not audit["valid"] and not drift_compat)
                        or audit_receipt.get("git_commit_sha") != row["candidate_commit"]
                        or audit_receipt.get("git_tree_sha") != row["candidate_tree"]):
                    raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "委托合流回执无效。",
                                           {"reason": "delegated_receipt_invalid", "group_id": gid})
        active_tasks = {tid for gid, row in latest.items()
                        if row["status"] == TotalPackageStatus.MERGED.value
                        for tid in published["groups"][gid]["task_ids"]}
        active_scenarios = {f"{get_scenario_dir(task['req_id'])}index.yaml"
                            for task in published["acceptance"]["acceptance_basis"]["task_acceptance"]["tasks"]
                            if task["task_id"] in active_tasks and task["kind"] == "SYS" and task["req_id"]}
        verify_scenario_binding(
            git, head, {path: effective.scenario_files[path] for path in sorted(active_scenarios)}, complete=True)
        gate = {**contract.identity, "plan_version": published["plan_version"],
                "history_sha256": stable_json_sha256(history), "history_receipts": history["receipts"],
                "acceptance_evidence": acceptance_evidence,
                "acceptance_basis_sha256": acceptance_evidence["acceptance_basis_sha256"],
                "group_task_evidence": group_task_evidence}
        return contract, gate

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
                seam_limit = blockers.get("SEAM_REWORK_LIMIT_REACHED") or []
                seam_missing = blockers.get("SEAM_RECEIPTS_MISSING_OR_FAILED") or []
                if seam_limit and len(blockers) == 1:
                    raise IntegrationError(
                        ERR_SEAM_REWORK_LIMIT_REACHED,
                        f"QA-FINAL 前置不满足：接缝检查点连续返工达上限 {seam_limit}。",
                        {"blocking_checkpoints": seam_limit, "blockers": blockers},
                    )
                if seam_missing and len(blockers) == 1:
                    raise IntegrationError(
                        ERR_SEAM_RECEIPTS_MISSING_OR_FAILED,
                        f"QA-FINAL 前置不满足：当前 head 缺少必需的接缝 PASS 回执 {seam_missing}。",
                        {"blocking_checkpoints": seam_missing, "blockers": blockers},
                    )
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
            config = self._qa_config()
            if not is_mock_qa_config(config):
                contract = self._release_contract(project_id, spec_version, required=False)
                if contract:
                    current_session, current_bundle, synthetic = self._qa_context(
                        project_id, spec_version, sess_in, bund_in)
                    try:
                        self._frozen_scenarios(project_id, spec_version, current_session, current_bundle, synthetic)
                    except IntegrationError:
                        # The locked runner records the context rejection as the QA report.
                        pass
                    else:
                        self._backfill_release_receipts(
                            project_id, spec_version, contract, current_session, current_bundle, config)
                        self._withdraw_failed_optionals(project_id, spec_version, contract)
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
        qa_config = self._qa_config()
        is_mock = is_mock_qa_config(qa_config)
        context_error = None
        if not is_mock:
            try:
                self._frozen_scenarios(project_id, spec_version, sess, bund, synthetic)
            except IntegrationError as exc:
                context_error = exc
        packages = self.store.list_packages(project_id, spec_version)
        latest = self._latest_by_group(packages)
        current_plan = self._current_plan(project_id, spec_version)
        groups = (current_plan.get("published_plan") or {}).get("groups") or {}
        # A formal scope can omit only explicitly optional groups. The release
        # gate independently requires every required group and audits withdrawals.
        omitted_tasks = {tid for gid, entry in groups.items() if entry.get("required") is False
                         and (latest.get(gid) or {}).get("status") != TotalPackageStatus.MERGED.value
                         for tid in entry["task_ids"]}
        if is_mock:
            merged_tasks = {tid for row in latest.values() if row["status"] == TotalPackageStatus.MERGED.value
                            for tid in ((row.get("payload") or {}).get("group_entry") or {}).get("task_ids", [])}
            if merged_tasks:
                omitted_tasks = set(sess.tasks) - merged_tasks
        scoped_out_sys = []
        for tid in sorted(omitted_tasks):
            task = sess.tasks.get(tid)
            if task is not None and task.kind == TaskKind.SYS:
                scoped_out_sys.append(tid)
                del sess.tasks[tid]
        qa_task = sess.tasks["QA-FINAL"]
        upstream_mock_groups = sorted({
            r["group_id"] for r in packages
            if r["status"] == TotalPackageStatus.MERGED.value
            and (r.get("receipt") or {}).get("verification_mode") == "mock"
        })

        verify_root = self._verify_root(project_id, spec_version)
        verify_root.mkdir(parents=True, exist_ok=True)
        l2_error: Optional[Dict[str, Any]] = None
        deliverable_audit: Dict[str, Any] = {}
        release_evidence = None
        release_gate_error = None
        with TemporaryDirectory(prefix="total-qafinal-", dir=verify_root, ignore_cleanup_errors=True) as temp:
            checkout = Path(temp) / "wt"
            if not git.create_worktree(checkout, head_commit):
                raise IntegrationError(
                    ERR_WORKTREE_CREATE, "无法创建 QA-FINAL 隔离检出。", {"head_commit": head_commit}
                )
            try:
                if not is_mock:
                    try:
                        if context_error is not None:
                            raise context_error
                        engine = getattr(sess.tech_profile, "engine_plugin_id", None)
                        if not engine:
                            raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "正式终检缺少引擎选择。",
                                                   {"reason": "release_engine_missing"})
                        contract, gate = self._release_gate(project_id, spec_version, git, head_commit, engine=engine)
                        entry, steps = run_release_entry(checkout, contract)
                        from .release_evidence import entry_verification_strength

                        release_evidence = {**gate, "engine": engine, "head_commit": head_commit,
                                            "head_tree": head_tree_value, "entry": entry,
                                            "entry_result": "PASS", "steps": steps,
                                            "verification_strength": entry_verification_strength(engine)}
                    except IntegrationError as exc:
                        release_gate_error = {"reason": exc.evidence.get("reason", exc.code),
                                              "detail": str(exc), "evidence": exc.evidence}
                    except Exception as exc:
                        release_gate_error = {"reason": "real_entry_failed", "detail": str(exc)}
                    if release_gate_error:
                        print(f"[qa-final] release_gate_error={str(release_gate_error)[:4000]}",
                              flush=True)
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
                if release_gate_error:
                    # F19: prerequisites failed before L2 QA could run.
                    # Record NO_VERDICT explicitly -- never fabricate an
                    # L2 QA FAIL / l2_qa_not_passed for a QA that did not
                    # execute.  Entry/gate detail rides in
                    # release_gate_error on the report and event.
                    l2_error = {
                        "error_code": "ERR_TOTAL_QA_PREREQUISITES",
                        "message": "终检前置证据校验失败，L2 QA 未执行（NO_VERDICT）。",
                        "details": release_gate_error,
                    }
                    logger.warning(
                        "QA-FINAL prerequisites failed, L2 QA not executed "
                        "[%s]: %s", project_id, release_gate_error)
                    l2_rep = Level2Report(
                        decision="SKIPPED",
                        reviewer_model=str((qa_config or {}).get("model") or "l2-qa"),
                        findings=[],
                        notes=("L2 QA 未执行：终检前置证据校验失败"
                               f"（{release_gate_error.get('reason')}）："
                               f"{release_gate_error.get('detail', '')}"),
                    )
                else:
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
                        if is_qa_transport_error(l2_error):
                            # P0-4: transport failure is NO_VERDICT,
                            # retryable/resumable, not a product reject.
                            logger.warning(
                                "QA-FINAL L2 QA transport failed (NO_VERDICT) "
                                "[%s]: %s", project_id, l2_error["message"])
                            l2_rep = Level2Report(
                                decision="SKIPPED",
                                reviewer_model=str(
                                    (qa_config or {}).get("model") or "l2-qa"),
                                findings=[],
                                notes=(f"L2 QA 传输失败，未产生判定（NO_VERDICT，"
                                       f"可重试/续复验）：{l2_error['message']}"),
                            )
                        else:
                            logger.warning("QA-FINAL L2 QA failed [%s]: %s",
                                           project_id, l2_error["message"])
                            l2_rep = Level2Report(
                                decision="FAIL",
                                reviewer_model=str(
                                    (qa_config or {}).get("model") or "l2-qa"),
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

        acceptance_evidence = self._acceptance_evidence(project_id, spec_version)
        if acceptance_evidence and not acceptance_evidence["legacy_plan"] \
                and not acceptance_evidence["acceptance_basis_valid"]:
            blocking.append("acceptance_basis_mismatch")
        elif acceptance_evidence and acceptance_evidence["legacy_plan"]:
            notes.append("legacy_published_plan: 发布计划无 acceptance_basis，"
                         "最终报告未绑定统一验收判据摘要")
        if not l1_rep.passed:
            blocking.append("l1_checks_failed")
            failed = [r for r in l1_rep.check_records if r.result not in ("PASS",)]
            print("[qa-final] l1_failed=" + str(
                [(r.check_id, r.result, str(getattr(r, 'detail', ''))[:300],
                  str(getattr(r, 'evidence', ''))[:500]) for r in failed])[:6000],
                flush=True)
        if release_gate_error:
            blocking.append(release_gate_error["reason"])
            blocking.append("qa_final_no_verdict")
            notes.append(
                "qa_final_no_verdict: 终检前置失败，L2 QA 未执行；"
                f"release_gate_error={release_gate_error}")
        if not bs_ok:
            blocking.append("build_smoke_failed")
        if l2_rep.decision != "PASS":
            if release_gate_error:
                pass  # F19: not executed != QA judged not-passed
            elif l2_error and is_qa_transport_error(l2_error):
                blocking.append("l2_qa_transport_failed")
                blocking.append("qa_final_no_verdict")
                notes.append(
                    "qa_final_no_verdict: L2 QA 传输失败（断连/超时/限流/5xx），"
                    "未产生判定；可重试/续复验，不打回生产者。")
            else:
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
        replay_blocking, replay_notes = scenario_replay_outcomes(l1_rep.check_records)
        notes.extend(replay_notes)
        for reason in replay_blocking:
            mark_mock_only(reason)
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
        release_blockers = list(dict.fromkeys([*blocking, *release_blockers]))
        release_eligible = bool(passed and verification_mode == "real" and not release_blockers)
        verdict_info = qa_final_verdict(
            passed=passed, blocking_reasons=blocking,
            release_gate_error=release_gate_error, l2_error=l2_error)
        if verdict_info["verdict"] == QA_VERDICT_NO_VERDICT:
            # NO_VERDICT never releases and never counts as QA rejection.
            release_eligible = False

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
            release_evidence=release_evidence,
            release_gate_error=release_gate_error,
            # F19/P0-4 three-state verdict (extra fields, backward
            # compatible: passed/blocking_reasons keep legacy meaning).
            verdict=verdict_info["verdict"],
            verdict_reason=verdict_info["verdict_reason"],
            retryable=verdict_info["retryable"],
            l2_qa_executed=verdict_info["l2_qa_executed"],
            acceptance_evidence=acceptance_evidence,
            acceptance_basis_sha256=(acceptance_evidence or {}).get("acceptance_basis_sha256"),
            plan_sha256=(acceptance_evidence or {}).get("plan_sha256"),
            check_config_sha256=(acceptance_evidence or {}).get("check_config_sha256"),
            **({"check_version": acceptance_evidence["check_version"]}
               if acceptance_evidence and acceptance_evidence.get("check_version") else {}),
            **({"l2_error": l2_error} if l2_error else {}),
        )
        if passed:
            next_state = TotalIntegrationState.AWAITING_TOTAL_ACCEPTANCE.value
            self.store.update_integration(
                project_id, spec_version,
                qa_final_report=report.model_dump(mode="json"),
                state=next_state,
                head_commit=head_commit, head_tree=head_tree_value,
            )
        elif verdict_info["verdict"] == QA_VERDICT_NO_VERDICT:
            # NO_VERDICT: QA produced no judgement, so producers are not
            # bounced and completion is retained -- run_qa_final can be
            # re-run directly (续复验) once prerequisites/transport heal.
            # The report still binds head+generation, so accept_total
            # cannot use it (passed=False, state != AWAITING).
            next_state = TotalIntegrationState.COLLECTING.value
            self.store.update_integration(
                project_id, spec_version,
                qa_final_report=report.model_dump(mode="json"),
                state=next_state,
                head_commit=head_commit, head_tree=head_tree_value,
            )
        else:
            # Back to COLLECTING for rework; completion cleared so a revised
            # package set must re-complete (manifest auto re-triggers on merge,
            # declared mode needs a fresh declare_complete).
            next_state = TotalIntegrationState.COLLECTING.value
            self.store.update_integration(
                project_id, spec_version,
                qa_final_report=report.model_dump(mode="json"),
                completion=None,
                state=next_state,
                head_commit=head_commit, head_tree=head_tree_value,
            )
        self._emit(
            project_id, spec_version, EVENT_QA_FINAL_COMPLETED,
            {"passed": passed, "release_eligible": release_eligible,
             "verdict": verdict_info["verdict"],
             "verdict_reason": verdict_info["verdict_reason"],
             "retryable": verdict_info["retryable"],
             "l2_qa_executed": verdict_info["l2_qa_executed"],
             "release_gate_error": release_gate_error,
             "l2_error": l2_error,
             "verification_mode": verification_mode, "head_commit": head_commit,
             "blocking_reasons": blocking, "release_blockers": release_blockers,
             "state": next_state,
             "triggered_by": triggered_by},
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
            independent = receipt.get("release_receipt") or {}
            receipts.append(
                PackageReceiptIndexEntry(
                    group_id=pkg["group_id"],
                    package_sha256=pkg["package_sha256"],
                    candidate_id=pkg.get("candidate_id"),
                    status=TotalPackageStatus(pkg["status"]),
                    candidate_commit=pkg.get("candidate_commit"),
                    verification_mode=receipt.get("verification_mode"),
                    merged_at=receipt.get("merged_at"),
                    **({"release_receipt_sha256": independent["receipt_sha256"],
                        "release_receipt_origin": independent["origin"]} if independent else {}),
                )
            )
        commits = {(entry.group_id, entry.package_sha256): entry.candidate_commit
                   for entry in receipts}
        for package in manifest.get("packages") or []:
            commit = commits.get((package.get("group_id"), package.get("package_sha256")))
            if commit:
                package["candidate_commit"] = commit
        tree_archive_ref: Optional[str] = None
        tree_archive_sha256: Optional[str] = None
        if self.blob_store is not None and head_commit:
            repo_dir = self.repo_path(project_id, spec_version)
            if (repo_dir / ".git").exists():
                try:
                    tree_archive_ref, tree_archive_sha256 = pack_tree_archive(
                        repo_dir, head_commit, self.blob_store
                    )
                except Exception as exc:
                    logger.warning(
                        "pack_tree_archive failed (%s/%s): %s", project_id, spec_version, exc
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
            tree_archive_ref=tree_archive_ref,
            tree_archive_sha256=tree_archive_sha256,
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
                except Exception as exc:
                    logger.warning("Failed to validate persisted FinalDelivery [project=%s]: %s", project_id, exc)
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
            if clean_head(git) != head_commit or head_tree(git, head_commit) != report.head_tree:
                raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "发布树已变化，必须重新终检。")
            evidence = (report.model_extra or {}).get("release_evidence") or {}
            if self.check_config_provider is not None:
                sess, bund, synthetic = self._qa_context(project_id, spec_version, None, None)
                self._frozen_scenarios(project_id, spec_version, sess, bund, synthetic)
            contract, gate = self._release_gate(project_id, spec_version, git, head_commit,
                                                engine=evidence.get("engine"))
            try:
                verify_entry_evidence(contract, evidence, gate, head_commit, report.head_tree)
            except Exception:
                raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "缺少当前发布树的真实入口通过证据。",
                                       {"reason": "real_entry_evidence_missing_or_stale"})
            if getattr(report, "acceptance_basis_sha256", None) != gate["acceptance_basis_sha256"]:
                raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "终检报告的验收依据已变化。")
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
            delivery = self._build_final_delivery(
                project_id, spec_version, release_tag=tag
            )
            delivery_data = delivery.model_dump(mode="json")
            delivery_data["accepted_by"] = approved_by
            delivery_data["audit_id"] = audit_id
            delivery_data["accepted_at"] = utc_now_iso()
            delivery_data["release_receipt"] = {
                "plan_sha256": getattr(report, "plan_sha256", None),
                "acceptance_basis_sha256": getattr(report, "acceptance_basis_sha256", None),
                "rework_generation": generation,
                "head_commit": head_commit,
                "head_tree": report.head_tree,
                "release_tag": tag,
                "qa_final_sha256": stable_json_sha256(report.model_dump(mode="json")),
            }
            if delivery.head_commit != head_commit or delivery.head_tree != report.head_tree:
                raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "发布记录与终检树不一致。")
            if self._release_contract(project_id, spec_version).identity != contract.identity:
                raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "运营审批已变化，须重新终检。")
            if not existing:
                create_verified_tag(git, tag, head_commit)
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
            # F19: retain the QA-FINAL report as an audit snapshot instead
            # of clearing it -- the failure root cause (incl.
            # release_gate_error / entry detail) must stay queryable after
            # reject.  Safety: state=REWORK + completion cleared + the
            # report's older rework_generation mean accept_total and
            # run_qa_final cannot reuse it; snapshot marks it stale.
            qa_snapshot = row.get("qa_final_report") \
                if isinstance(row.get("qa_final_report"), dict) else None
            self.store.update_integration(
                project_id, spec_version,
                completion=None, final_delivery=None,
                rework_generation=generation,
                state=TotalIntegrationState.REWORK.value,
            )
            self._emit(
                project_id, spec_version, EVENT_TOTAL_REJECTED,
                {"rejected_by": rejected_by, "reason": reason, "audit_id": audit_id,
                 "rework_generation": generation,
                 "qa_final_report_retained": qa_snapshot is not None,
                 "qa_final_verdict": (qa_snapshot or {}).get("verdict"),
                 "qa_final_blocking_reasons":
                     (qa_snapshot or {}).get("blocking_reasons"),
                 "release_gate_error": (qa_snapshot or {}).get("release_gate_error"),
                 "qa_final_report_sha256": (
                     stable_json_sha256(qa_snapshot) if qa_snapshot else None)},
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
            # v2.4 R5-2: recover pending/missing seams after crash window B
            # (or after Phase 3 replay in window A).
            try:
                self.run_pending_seams(project_id, spec_version, session=sess, bundle=bund)
            except Exception as exc:
                logger.warning("reconcile run_pending_seams failed (%s/%s): %s", project_id, spec_version, exc)
            self._maybe_auto_complete(project_id, spec_version)
            return self._snapshot(project_id, spec_version)

    # -- seam verification ledger (v2.4 §4.1, §4.4) -----------------------------------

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
            seam_runner_code_digest=str(env.get("seam_runner_code_digest") or seam_runner_code_digest()),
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
        checkpoints = published.get("seam_checkpoints")
        if not isinstance(checkpoints, list):
            checkpoints = basis.get("seam_checkpoints")
        if not isinstance(checkpoints, list) or not checkpoints:
            return None
        basis_sha = str(acceptance.get("acceptance_basis_sha256") or "")
        if not basis_sha:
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
                    seam_receipt = run_seam_checkpoint(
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
                # 摘要投影带上验收证据引用，L2 完成投影据此与本地计划对齐。
                raw_report = row["qa_final_report"]
                raw_evidence = raw_report.get("acceptance_evidence") \
                    if isinstance(raw_report.get("acceptance_evidence"), dict) else {}
                qa_summary.update({
                    # F19/P0-4: three-state verdict + gate detail in the
                    # projection; stale marks a retained pre-rework audit
                    # snapshot (reject_total no longer clears the report).
                    "verdict": raw_report.get("verdict") or (
                        QA_VERDICT_PASS if raw_report.get("passed")
                        else QA_VERDICT_REJECT),
                    "verdict_reason": raw_report.get("verdict_reason"),
                    "retryable": bool(raw_report.get("retryable")),
                    "l2_qa_executed": raw_report.get("l2_qa_executed"),
                    "release_gate_error": raw_report.get("release_gate_error"),
                    "stale": int(raw_report.get("rework_generation") or 0)
                        != self._rework_generation(row),
                    "current_rework_generation": self._rework_generation(row),
                    "plan_version": raw_evidence.get("plan_version"),
                    "check_version": raw_report.get("check_version"),
                    "plan_sha256": raw_report.get("plan_sha256") or raw_evidence.get("plan_sha256"),
                    "acceptance_basis_sha256": raw_report.get("acceptance_basis_sha256")
                        or raw_evidence.get("acceptance_basis_sha256"),
                    "check_config_sha256": raw_report.get("check_config_sha256")
                        or raw_evidence.get("check_config_sha256"),
                    "legacy_plan": raw_evidence.get("legacy_plan"),
                })
            except Exception:
                qa_summary = None
        head_commit = row.get("head_commit")
        delivery = None
        if row.get("state") in (
            TotalIntegrationState.AWAITING_TOTAL_ACCEPTANCE.value,
            TotalIntegrationState.RELEASED.value,
        ):
            delivery = self.final_delivery(project_id, spec_version)
        cur_tree = str(row.get("head_tree") or "")
        seam_receipts = (
            self.store.list_seam_receipts(project_id, spec_version, head_tree_sha256=cur_tree)
            if cur_tree else []
        )
        package_summaries = [
            {
                "group_id": gid,
                "status": pkg.get("status"),
                "package_sha256": pkg.get("package_sha256"),
                "merge_revision": int(pkg.get("merge_revision") or 0),
                "promotion_pending": bool(pkg.get("promotion_pending")),
                "attempt": int(pkg.get("attempt") or 0),
                "merged_at": pkg.get("merged_at"),
                "failure": pkg.get("failure"),
            }
            for gid, pkg in sorted(latest.items())
        ]
        comp_blockers: Dict[str, List[str]] = {}
        missing_expected: List[str] = []
        if row.get("state") != TotalIntegrationState.RELEASED.value:
            try:
                comp_blockers, missing_expected, _ = self._completion_blockers(project_id, spec_version)
            except Exception:
                comp_blockers, missing_expected = {}, []
        return IntegrationSnapshot(
            state=TotalIntegrationState(row.get("state") or "COLLECTING"),
            rework_generation=self._rework_generation(row),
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
            seam_receipts=seam_receipts,
            completion_blockers=comp_blockers,
            missing_expected_groups=missing_expected,
            packages=package_summaries,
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
