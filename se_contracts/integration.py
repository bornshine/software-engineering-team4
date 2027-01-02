"""Total-merger integration contract shared by L2/L3 (bornshinenew, scheme §3.1/§4/§5.4/§7).

This module is the frozen interface contract for the execution-plane total merger.
It contains ONLY contract material -- constants, state enums, DTO shapes, error codes
and the ``TotalMergerProtocol`` method signatures. It holds no business state machine
and performs no I/O; the state machine lives in ``execution_plane/total_merger.py``
(implementer B), service wiring in ``execution_plane/service.py`` (C), the legacy
orchestrator switch + frontend in D, tests in E.

Ownership ruling (scheme §11.3): exactly one writer owns the total-project baseline.
``DEFAULT_INTEGRATION_OWNER`` is ``"execution"``; the orchestrator E8 receive /
activate / QA-FINAL path is legacy-only and must refuse with
``ERR_INTEGRATION_OWNER_DISABLED`` while owner=execution (never dual-write).

Error type: reuse ``se_contracts.protocol.IntegrationError`` (re-exported here, same
class object) -- do not define a second integration error class. Raise it as
``IntegrationError(code, detail, evidence_dict)`` with ``code`` one of the
``ERR_*`` constants below (values are the wire strings; several intentionally reuse
the pre-existing E8 codes so evidence catalogues / rework mapping keep working).

DTO style follows ``se_contracts.schemas`` (pydantic ``BaseModel`` + ``str, Enum``).
Reference DTOs forbid unknown fields; evidence-carrying DTOs (``MergeReceipt`` /
``QaFinalReport`` / ``FinalDelivery``) allow extra fields so L1/L2/build-smoke
evidence payloads can ride along without a contract bump, while every field the
frontend / rework / tests rely on is named explicitly below.
"""

from __future__ import annotations

from enum import Enum
from typing import Any, Dict, List, Literal, Optional, Protocol, Sequence, Tuple

from pydantic import BaseModel, ConfigDict, Field

from .protocol import IntegrationError

__all__ = [
    "CHECK_VERSION",
    "TOTAL_MERGER_CHECK_VERSION",
    "QA_FINAL_REPORT_SCHEMA_VERSION",
    "TOTAL_MANIFEST_FILENAME",
    "CANDIDATE_REF_PREFIX",
    "RELEASE_TAG_PREFIX",
    "INTEGRATION_OWNER_EXECUTION",
    "INTEGRATION_OWNER_ORCHESTRATOR",
    "DEFAULT_INTEGRATION_OWNER",
    "INTEGRATION_OWNERS",
    "EVENT_TOTAL_PACKAGE_SUBMITTED",
    "EVENT_TOTAL_MERGE_VERIFIED",
    "EVENT_TOTAL_MERGE_REJECTED",
    "EVENT_TOTAL_PACKAGE_MERGED",
    "EVENT_TOTAL_PACKAGE_SUPERSEDED",
    "EVENT_TOTAL_COMPLETION_DECLARED",
    "EVENT_QA_FINAL_COMPLETED",
    "EVENT_TOTAL_ACCEPTED",
    "EVENT_TOTAL_REJECTED",
    "TOTAL_INTEGRATION_EVENTS",
    "TOTAL_EVENT_SOURCE",
    "DELIVERY_DELIVERED",
    "DELIVERY_TECH_ACCEPTED",
    "DELIVERY_MILESTONE_ACTIVE",
    "DELIVERY_TECH_REJECTED",
    "DELIVERY_STATUSES",
    "TotalIntegrationState",
    "TotalPackageStatus",
    "CompletionMode",
    "VerificationMode",
    "MergeVerdict",
    "ERR_INTEGRATION_OWNER_DISABLED",
    "ERR_BASE_CHANGED",
    "ERR_CANDIDATE_CHANGED",
    "ERR_REQUIREMENT_DEFECT",
    "ERR_TOTAL_PACKAGE_NOT_FOUND",
    "ERR_TOTAL_STATE_CONFLICT",
    "ERR_TOTAL_NOT_COMPLETE",
    "ERR_TOTAL_DIRTY_PACKAGES",
    "ERR_TOTAL_QA_FINAL_STALE",
    "ERR_TOTAL_QA_FINAL_NOT_PASSED",
    "ERR_TOTAL_MOCK_NOT_RELEASABLE",
    "ERR_TOTAL_QA_CONFIG_UNAVAILABLE",
    "ERR_MERGE_VERIFY",
    "ERR_GIT_ERROR",
    "ERR_WORKTREE_CREATE",
    "ERR_PROJECT_DIRTY",
    "MACHINE_FAILURE_CODES",
    "IntegrationError",
    "TotalPackageRef",
    "PackageFailure",
    "MergeReceipt",
    "QaFinalReport",
    "CompletionRecord",
    "PackageReceiptIndexEntry",
    "FinalDelivery",
    "PackageCounts",
    "IntegrationSnapshot",
    "TotalMergerProtocol",
    "candidate_ref_for",
    "release_tag_for",
    "short_commit",
]

# ---------------------------------------------------------------------------
# Versions / well-known names
# ---------------------------------------------------------------------------

#: Check/contract version stamped on total-merger receipts and snapshots.
#: NOTE: intentionally NOT re-exported from ``se_contracts/__init__.py`` -- that
#: package-level ``CHECK_VERSION`` already belongs to ``check_registry``.
CHECK_VERSION = "total-merger/v1"
TOTAL_MERGER_CHECK_VERSION = CHECK_VERSION

#: Existing QA-FINAL report schema (orchestrator/engine.py), kept unchanged.
QA_FINAL_REPORT_SCHEMA_VERSION = "qa_final_report/v2"

#: Merge manifest committed into the total-project repo root (scheme §5.1).
TOTAL_MANIFEST_FILENAME = ".se-total.json"

#: Candidate refs are deterministic: ``refs/total-candidates/<group_id>/<sha12>``.
CANDIDATE_REF_PREFIX = "refs/total-candidates/"

#: Release tag on total acceptance: ``release/<spec_version>`` (scheme §5.4).
RELEASE_TAG_PREFIX = "release/"

# ---------------------------------------------------------------------------
# Integration owner (single-writer switch, scheme §3.3/§11.3)
# ---------------------------------------------------------------------------

INTEGRATION_OWNER_EXECUTION = "execution"
INTEGRATION_OWNER_ORCHESTRATOR = "orchestrator"
DEFAULT_INTEGRATION_OWNER = INTEGRATION_OWNER_EXECUTION
INTEGRATION_OWNERS = frozenset({INTEGRATION_OWNER_EXECUTION, INTEGRATION_OWNER_ORCHESTRATOR})

# ---------------------------------------------------------------------------
# Event types (scheme §4.1; written to execution_events, source="execution",
# never routed to the remote outbox by default)
# ---------------------------------------------------------------------------

EVENT_TOTAL_PACKAGE_SUBMITTED = "total_package_submitted"
EVENT_TOTAL_MERGE_VERIFIED = "total_merge_verified"
EVENT_TOTAL_MERGE_REJECTED = "total_merge_rejected"
EVENT_TOTAL_PACKAGE_MERGED = "total_package_merged"
EVENT_TOTAL_PACKAGE_SUPERSEDED = "total_package_superseded"
EVENT_TOTAL_COMPLETION_DECLARED = "total_completion_declared"
EVENT_QA_FINAL_COMPLETED = "qa_final_completed"
EVENT_TOTAL_ACCEPTED = "total_accepted"
EVENT_TOTAL_REJECTED = "total_rejected"
EVENT_SEAM_VERIFY_PASSED = "total_seam_verify_passed"
EVENT_SEAM_VERIFY_FAILED = "total_seam_verify_failed"
EVENT_SEAM_REWORK_LIMIT = "total_seam_rework_limit"

TOTAL_INTEGRATION_EVENTS = (
    EVENT_TOTAL_PACKAGE_SUBMITTED,
    EVENT_TOTAL_MERGE_VERIFIED,
    EVENT_TOTAL_MERGE_REJECTED,
    EVENT_TOTAL_PACKAGE_MERGED,
    EVENT_TOTAL_PACKAGE_SUPERSEDED,
    EVENT_TOTAL_COMPLETION_DECLARED,
    EVENT_QA_FINAL_COMPLETED,
    EVENT_TOTAL_ACCEPTED,
    EVENT_TOTAL_REJECTED,
    EVENT_SEAM_VERIFY_PASSED,
    EVENT_SEAM_VERIFY_FAILED,
    EVENT_SEAM_REWORK_LIMIT,
)

#: ``source`` value for every total-integration event.
TOTAL_EVENT_SOURCE = "execution"

# ---------------------------------------------------------------------------
# Group delivery projection values (scheme §4.1): the existing four-value
# ``delivery.status`` vocabulary is kept, semantics remapped to total merger.
#   DELIVERED        = submitted to the total merger (QUEUED/VERIFYING)
#   TECH_ACCEPTED    = total-merge verification passed, awaiting fast-forward
#                      (transient in auto mode)
#   MILESTONE_ACTIVE = merged into the total project (MERGED)
#   TECH_REJECTED    = bounced by the total merger (REJECTED /
#                      SUSPENDED_REQ_DEFECT -- fine grain in TotalPackageStatus)
# ---------------------------------------------------------------------------

DELIVERY_DELIVERED = "DELIVERED"
DELIVERY_TECH_ACCEPTED = "TECH_ACCEPTED"
DELIVERY_MILESTONE_ACTIVE = "MILESTONE_ACTIVE"
DELIVERY_TECH_REJECTED = "TECH_REJECTED"
DELIVERY_STATUSES = (
    DELIVERY_DELIVERED,
    DELIVERY_TECH_ACCEPTED,
    DELIVERY_MILESTONE_ACTIVE,
    DELIVERY_TECH_REJECTED,
)

# ---------------------------------------------------------------------------
# State enums (scheme §4.1 table values, verbatim)
# ---------------------------------------------------------------------------


class TotalIntegrationState(str, Enum):
    """Total-project lifecycle state (``total_integration.state``)."""

    COLLECTING = "COLLECTING"
    QA_FINAL_RUNNING = "QA_FINAL_RUNNING"
    AWAITING_TOTAL_ACCEPTANCE = "AWAITING_TOTAL_ACCEPTANCE"
    RELEASED = "RELEASED"
    REWORK = "REWORK"


class TotalPackageStatus(str, Enum):
    """Per-package merge status (``total_packages.status``)."""

    QUEUED = "QUEUED"
    VERIFYING = "VERIFYING"
    MERGED = "MERGED"
    REJECTED = "REJECTED"
    SUSPENDED_REQ_DEFECT = "SUSPENDED_REQ_DEFECT"
    SUPERSEDED = "SUPERSEDED"
    DIRTY = "DIRTY"


class CompletionMode(str, Enum):
    """How completion was signalled (scheme §5.4 dual channel)."""

    MANIFEST = "manifest"  # expected_groups all MERGED -> auto trigger
    DECLARED = "declared"  # god pressed declare_complete


#: Honest evidence labelling (anti false-green): mock evidence is never
#: release-eligible.
VerificationMode = Literal["mock", "real"]

#: Receipt verdict vocabulary, identical to the legacy E8 receipt verdicts.
MergeVerdict = Literal["TECH_ACCEPTED", "TECH_REJECTED", "SUSPENDED_REQ_DEFECT"]

# ---------------------------------------------------------------------------
# Error codes (values are wire strings carried in IntegrationError.code and in
# PackageFailure.code / total_packages.failure JSON)
# ---------------------------------------------------------------------------

#: Legacy orchestrator path called while integration_owner=execution (or the
#: total merger called while owner=orchestrator). Structured refusal, no writes.
ERR_INTEGRATION_OWNER_DISABLED = "INTEGRATION_OWNER_DISABLED"
#: Total-project head moved under a candidate; package must re-merge (existing E8 code).
ERR_BASE_CHANGED = "BASE_CHANGED"
#: Frozen candidate commit/tree no longer matches the receipt (existing E8 code).
ERR_CANDIDATE_CHANGED = "CANDIDATE_CHANGED"
#: Independent QA raised a requirement defect; package is SUSPENDED_REQ_DEFECT
#: and escalated to god (lower-the-bar / abandon), never a G3 CR (scheme §5.2.6).
ERR_REQUIREMENT_DEFECT = "REQUIREMENT_DEFECT"
ERR_TOTAL_PACKAGE_NOT_FOUND = "TOTAL_PACKAGE_NOT_FOUND"
#: Operation not allowed in the current TotalIntegrationState / package status.
ERR_TOTAL_STATE_CONFLICT = "TOTAL_STATE_CONFLICT"
#: declare_complete / run_qa_final preconditions unmet (queued/verifying/
#: rejected-unhandled packages remain, or expected manifest incomplete).
ERR_TOTAL_NOT_COMPLETE = "TOTAL_NOT_COMPLETE"
#: DIRTY downstream packages block QA-FINAL / total acceptance (scheme §5.3).
ERR_TOTAL_DIRTY_PACKAGES = "TOTAL_DIRTY_PACKAGES"
#: Total-project head changed or went dirty during QA-FINAL (report is stale).
ERR_TOTAL_QA_FINAL_STALE = "TOTAL_QA_FINAL_STALE"
#: accept_total attempted without a passed, head-bound QA-FINAL report.
ERR_TOTAL_QA_FINAL_NOT_PASSED = "TOTAL_QA_FINAL_NOT_PASSED"
#: accept_total attempted on mock QA-FINAL evidence. Mock is a unit-test /
#: debug double only: it may park at AWAITING_TOTAL_ACCEPTANCE but can never
#: RELEASE or tag; a real-API QA-FINAL (verification_mode=real,
#: release_eligible=True, passed) is required.
ERR_TOTAL_MOCK_NOT_RELEASABLE = "TOTAL_MOCK_NOT_RELEASABLE"
#: Live pool would have to fall back to mock total QA (unconfigured mock
#: total_qa slot in live mode, or qa_config provider failure). Refused
#: outright instead of silently producing mock evidence in a live run.
ERR_TOTAL_QA_CONFIG_UNAVAILABLE = "TOTAL_QA_CONFIG_UNAVAILABLE"
#: Fast-forward / post-merge verification mismatch (existing E8 code).
ERR_MERGE_VERIFY = "MERGE_VERIFY"
ERR_GIT_ERROR = "GIT_ERROR"
ERR_WORKTREE_CREATE = "WORKTREE_CREATE"
ERR_PROJECT_DIRTY = "PROJECT_DIRTY"

#: Machine-class failures (scheme §6): retryable by re-running the merge
#: (attempt+1), never counted as rework adjudication or god-reject warnings.
#: Everything else is artifact-class and enters rework adjudication.
MACHINE_FAILURE_CODES = frozenset(
    {
        ERR_GIT_ERROR,
        ERR_WORKTREE_CREATE,
        ERR_PROJECT_DIRTY,
        "E8_L2_QA_MODEL_FAILED",
        "INTEG_IO",
    }
)

# ---------------------------------------------------------------------------
# DTOs
# ---------------------------------------------------------------------------


class TotalPackageRef(BaseModel):
    """Identity + status of one submitted package (one ``total_packages`` row).

    Idempotency key is ``(project_id, spec_version, group_id, package_sha256)``:
    resubmitting the same key returns the existing record/receipt unchanged;
    a new ``package_sha256`` for the same group is a revision (scheme §5.3).
    """

    model_config = ConfigDict(extra="forbid")

    project_id: str
    spec_version: str
    group_id: str
    package_sha256: str
    candidate_id: Optional[str] = None
    merge_revision: int = 0
    status: TotalPackageStatus = TotalPackageStatus.QUEUED
    integration_base: Optional[str] = None
    candidate_commit: Optional[str] = None
    candidate_tree: Optional[str] = None
    attempt: int = 0
    submitted_at: Optional[str] = None
    updated_at: Optional[str] = None

    @property
    def idempotency_key(self) -> Tuple[str, str, str, str]:
        return (self.project_id, self.spec_version, self.group_id, self.package_sha256)

    def candidate_ref(self) -> str:
        return candidate_ref_for(self.group_id, self.package_sha256)


class PackageFailure(BaseModel):
    """Structured failure evidence (``total_packages.failure`` JSON shape)."""

    model_config = ConfigDict(extra="allow")

    code: str
    detail: str = ""
    evidence: Dict[str, Any] = Field(default_factory=dict)
    #: True when re-running the merge as-is may succeed (machine-class).
    retryable: bool = False
    #: True for machine-class failures: no rework adjudication, no warnings.
    machine_failure: bool = False


class MergeReceipt(BaseModel):
    """Result of one total-merge attempt (``total_packages.receipt`` JSON shape).

    Field names deliberately mirror the legacy E8 receipt
    (``orchestrator/e8_receiver.receive_e8_package``) so rework evidence
    catalogues and frontend rendering carry over. Extra evidence payloads
    (``l1_reports`` / ``l2_reports`` / ``build_smoke`` / ``deliverable_audit``
    / ``build_smoke_log_path`` ...) may ride along as extra fields.

    ``status`` is the fine-grained package status after the attempt;
    ``verdict`` is the legacy three-value projection:
    MERGED/TECH_ACCEPTED-pending -> TECH_ACCEPTED, REJECTED -> TECH_REJECTED,
    SUSPENDED_REQ_DEFECT -> SUSPENDED_REQ_DEFECT.
    """

    model_config = ConfigDict(extra="allow")

    check_version: str = CHECK_VERSION
    verdict: MergeVerdict
    status: TotalPackageStatus
    project_id: str
    spec_version: str
    group_id: str
    candidate_id: Optional[str] = None
    package_sha256: str
    merge_revision: int = 0
    integration_base: Optional[str] = None
    candidate_commit: Optional[str] = None
    candidate_tree: Optional[str] = None
    #: path -> sha256 for every file in the candidate tree (tamper evidence).
    tree_files: Dict[str, str] = Field(default_factory=dict)
    #: Merger-generated connector files (module_binding / generated indices).
    managed_outputs: List[str] = Field(default_factory=list)
    #: Structured check records (PACKAGE.DIGEST / GIT_TREE / INTEG.BUILD.SMOKE ...).
    verification: List[Dict[str, Any]] = Field(default_factory=list)
    verification_mode: VerificationMode = "mock"
    merged_at: Optional[str] = None
    #: True only when the human-approval switch holds a verified candidate
    #: before fast-forward (verdict=TECH_ACCEPTED, status=VERIFYING,
    #: merged_at=None, candidate_commit/tree set). False in auto mode.
    promotion_pending: bool = False
    failure: Optional[PackageFailure] = None


def _l2_report_mapping(raw: Any) -> Dict[str, Any]:
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return raw
    model_dump = getattr(raw, "model_dump", None)
    if callable(model_dump):
        try:
            data = model_dump(mode="json")
        except TypeError:
            data = model_dump()
        return data if isinstance(data, dict) else {}
    legacy_dump = getattr(raw, "dict", None)
    if callable(legacy_dump):
        try:
            data = legacy_dump()
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}
    return {}


def _l2_text(value: Any, limit: int) -> str:
    if value is None:
        return ""
    return str(value)[:limit]


def _l2_first_text(item: Dict[str, Any], keys: Sequence[str], limit: int) -> str:
    for key in keys:
        value = item.get(key)
        if value is not None and str(value).strip() != "":
            return _l2_text(value, limit)
    return ""


def _project_l2_report(raw: Any) -> Dict[str, Any]:
    """Project structured L2 QA review details into the compact QA-FINAL summary.

    Tolerant to dict or Pydantic ``Level2Report`` inputs and to both the canonical
    ``category/path/detail/suggested_fix`` keys and the internal ``VerifyFinding``
    field names (``failure_category/failing_symbol_or_path/fix_hint``).
    """
    data = _l2_report_mapping(raw)
    if not data:
        return {
            "reviewer_model": None,
            "l2_decision": None,
            "l2_summary": "",
            "l2_notes": [],
            "l2_findings": [],
        }
    reviewer = _l2_first_text(data, ("reviewer_model", "model"), 200)
    decision = _l2_first_text(data, ("decision", "l2_decision"), 80)
    summary_text = _l2_first_text(data, ("summary", "l2_summary"), 600)
    raw_notes = data.get("notes", data.get("l2_notes"))
    notes: List[str] = []
    if isinstance(raw_notes, str):
        if raw_notes.strip():
            notes = [_l2_text(raw_notes, 300)]
    elif isinstance(raw_notes, (list, tuple)):
        for entry in raw_notes:
            if entry is None:
                continue
            text = _l2_text(entry, 300)
            if text.strip():
                notes.append(text)
            if len(notes) >= 10:
                break
    raw_findings = data.get("findings", data.get("l2_findings"))
    if isinstance(raw_findings, dict):
        raw_findings = [raw_findings]
    findings: List[Dict[str, str]] = []
    if isinstance(raw_findings, (list, tuple)):
        for raw_item in raw_findings:
            item = _l2_report_mapping(raw_item)
            if not item:
                continue
            findings.append({
                "ac_id": _l2_first_text(item, ("ac_id", "acId", "acceptance_criterion_id"), 200),
                "category": _l2_first_text(item, ("category", "failure_category", "defect_type", "type"), 120),
                "severity": _l2_first_text(item, ("severity", "level", "result", "defect_type"), 80),
                "path": _l2_first_text(item, ("path", "failing_symbol_or_path", "file", "file_path"), 300),
                "detail": _l2_first_text(
                    item, ("detail", "message", "summary", "description", "evidence"), 500),
                "evidence": _l2_first_text(
                    item, ("evidence", "evidence_text", "detail", "message", "summary", "description"), 400),
                "suggested_fix": _l2_first_text(
                    item, ("suggested_fix", "fix_hint", "suggestion", "fix", "recommendation"), 400),
                "suspect_upstream_task_id": _l2_first_text(
                    item, ("suspect_upstream_task_id", "suspect_upstream", "upstream_task_id"), 200),
            })
            if len(findings) >= 25:
                break
    return {
        "reviewer_model": reviewer or None,
        "l2_decision": decision or None,
        "l2_summary": summary_text,
        "l2_notes": notes,
        "l2_findings": findings,
    }


class QaFinalReport(BaseModel):
    """QA-FINAL report bound to the total-project head (scheme §5.4).

    Same field vocabulary as the legacy ``qa_final_report/v2`` payload.
    ``passed`` may be true on mock evidence for unit-test/debug purposes,
    but then ``release_eligible`` must be false and ``accept_total`` must
    refuse it (ERR_TOTAL_MOCK_NOT_RELEASABLE): mock evidence never
    releases. Extra evidence
    (``l1_report`` / ``build_smoke`` / ``l2_report`` / ``deliverable_audit`` /
    ``engine_selection`` / ``build_smoke_log_path`` ...) rides as extra fields.
    """

    model_config = ConfigDict(extra="allow")

    schema_version: str = QA_FINAL_REPORT_SCHEMA_VERSION
    check_version: str = CHECK_VERSION
    project_id: str
    spec_version: str
    head_commit: Optional[str] = None
    head_tree: Optional[str] = None
    passed: bool = False
    release_eligible: bool = False
    blocking_reasons: List[str] = Field(default_factory=list)
    release_blockers: List[str] = Field(default_factory=list)
    verification_notes: List[str] = Field(default_factory=list)
    verification_mode: VerificationMode = "mock"
    # Rework generation this report was produced under (fix412 item 6):
    # any rework after QA-FINAL bumps the integration generation, so a
    # report bound to the same head but an older generation must not pass
    # the release gate.
    rework_generation: int = 0
    upstream_mock_groups: List[str] = Field(default_factory=list)
    stale_reason: Optional[str] = None
    verified_at: Optional[str] = None
    visual_report: Optional[Dict[str, Any]] = None

    def summary(self) -> Dict[str, Any]:
        """Compact projection for ``snapshot.integration.qa_final``."""
        summary = {
            "schema_version": self.schema_version,
            "head_commit": self.head_commit,
            "head_commit_short": short_commit(self.head_commit),
            "head_tree": self.head_tree,
            "passed": self.passed,
            "release_eligible": self.release_eligible,
            "verification_mode": self.verification_mode,
            "rework_generation": self.rework_generation,
            "blocking_reasons": list(self.blocking_reasons),
            "release_blockers": list(self.release_blockers),
            "verified_at": self.verified_at,
        }
        # Preserve the QA-FINAL L2 error payload (dict / str / None) in the
        # compact projection so L2/L3 and Studio can surface why L2 QA failed
        # instead of dropping it during summary projection.
        l2_error = getattr(self, "l2_error", None)
        if l2_error is None and isinstance(getattr(self, "model_extra", None), dict):
            l2_error = self.model_extra.get("l2_error")
        summary["l2_error"] = l2_error
        l2_report = getattr(self, "l2_report", None)
        if l2_report is None and isinstance(getattr(self, "model_extra", None), dict):
            l2_report = self.model_extra.get("l2_report")
        summary.update(_project_l2_report(l2_report))
        return summary


class CompletionRecord(BaseModel):
    """Completion signal record (``total_integration.completion`` JSON shape)."""

    model_config = ConfigDict(extra="forbid")

    mode: CompletionMode
    by: str
    at: str
    # Rework generation at completion time (fix412 item 6); a completion
    # from an older generation does not satisfy QA-FINAL/release gates.
    rework_generation: int = 0


class PackageReceiptIndexEntry(BaseModel):
    """One row of the final-delivery per-package receipt index."""

    model_config = ConfigDict(extra="allow")

    group_id: str
    package_sha256: str
    candidate_id: Optional[str] = None
    status: TotalPackageStatus
    candidate_commit: Optional[str] = None
    verification_mode: Optional[VerificationMode] = None
    merged_at: Optional[str] = None


class FinalDelivery(BaseModel):
    """The complete game handed to god for total acceptance (scheme §5.4).

    Ready when QA-FINAL has passed on the current head; ``release_tag`` is set
    only after ``accept_total``. ``manifest`` is the parsed ``.se-total.json``
    content (merged package list) as committed at ``head_commit``.
    """

    model_config = ConfigDict(extra="allow")

    check_version: str = CHECK_VERSION
    project_id: str
    spec_version: str
    repo_path: str
    head_commit: Optional[str] = None
    head_tree: Optional[str] = None
    manifest_path: str = TOTAL_MANIFEST_FILENAME
    manifest: Dict[str, Any] = Field(default_factory=dict)
    qa_final_report: Optional[QaFinalReport] = None
    package_receipts: List[PackageReceiptIndexEntry] = Field(default_factory=list)
    release_tag: Optional[str] = None
    #: Cross-host reproducible tree archive stored in ArtifactBlobStore (v2.4 R5-5).
    tree_archive_ref: Optional[str] = None
    tree_archive_sha256: Optional[str] = None


class PackageCounts(BaseModel):
    """Per-status package counters for the snapshot projection."""

    model_config = ConfigDict(extra="forbid")

    queued: int = 0
    verifying: int = 0
    merged: int = 0
    rejected: int = 0
    suspended_req_defect: int = 0
    superseded: int = 0
    dirty: int = 0


class IntegrationSnapshot(BaseModel):
    """``snapshot.integration`` projection shape (scheme §7).

    ``snapshot_projection()`` returns ``IntegrationSnapshot(...).to_projection()``
    -- a plain JSON dict with exactly these keys. Before any package is
    submitted the projection still has this shape (state=COLLECTING, zero
    counts, head fields None); it never raises for an unknown project.
    The screen (big-board) projection is a whitelist subset of this dict:
    state + counts + expected progress + qa_final summary, no paths/receipts.
    """

    model_config = ConfigDict(extra="forbid")

    check_version: str = CHECK_VERSION
    owner: str = DEFAULT_INTEGRATION_OWNER
    state: TotalIntegrationState = TotalIntegrationState.COLLECTING
    head_commit: Optional[str] = None
    head_commit_short: Optional[str] = None
    head_tree: Optional[str] = None
    rework_generation: int = 0
    counts: PackageCounts = Field(default_factory=PackageCounts)
    #: Total-task manifest (None until set; entry point undecided, scheme §5.4).
    expected_groups: Optional[List[str]] = None
    expected_merged: int = 0
    expected_total: int = 0
    completion: Optional[CompletionRecord] = None
    #: QaFinalReport.summary() dict, or None before the first QA-FINAL.
    qa_final: Optional[Dict[str, Any]] = None
    #: Present only when ready for / past total acceptance.
    final_delivery: Optional[FinalDelivery] = None
    #: Independent seam verification receipts for the current head (empty for v1/v2).
    seam_receipts: List[Dict[str, Any]] = Field(default_factory=list)
    #: Current completion blockers & missing expected groups for UI observability.
    completion_blockers: Dict[str, List[str]] = Field(default_factory=dict)
    missing_expected_groups: List[str] = Field(default_factory=list)
    #: Latest per-group total-merge status summary (status/dirty/promotion_pending/failure).
    packages: List[Dict[str, Any]] = Field(default_factory=list)

    def to_projection(self) -> Dict[str, Any]:
        data = self.model_dump(mode="json")
        if data.get("head_commit") and not data.get("head_commit_short"):
            data["head_commit_short"] = short_commit(data["head_commit"])
        if not data.get("seam_receipts"):
            data.pop("seam_receipts", None)
        if not data.get("completion_blockers"):
            data.pop("completion_blockers", None)
        if not data.get("missing_expected_groups"):
            data.pop("missing_expected_groups", None)
        if not data.get("packages"):
            data.pop("packages", None)
        return data


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def candidate_ref_for(group_id: str, package_sha256: str) -> str:
    """Deterministic candidate ref: ``refs/total-candidates/<group_id>/<sha12>``."""
    return f"{CANDIDATE_REF_PREFIX}{group_id}/{str(package_sha256)[:12]}"


def release_tag_for(spec_version: str) -> str:
    return f"{RELEASE_TAG_PREFIX}{spec_version}"


def short_commit(commit: Optional[str]) -> Optional[str]:
    """12-char short hash for display (None/empty -> None)."""
    if not commit:
        return None
    return str(commit)[:12]


# ---------------------------------------------------------------------------
# Total merger service-facing protocol (B implements, C calls)
# ---------------------------------------------------------------------------


class TotalMergerProtocol(Protocol):
    """Method contract between ``execution_plane/service.py`` (C, caller) and
    ``execution_plane/total_merger.py`` (B, implementer).

    General rules for every method:
    - Per-project serialisation (lock + state_revision CAS) is B-internal;
      callers may invoke from any thread.
    - Timestamps are UTC ISO strings; ids are validated safe identifiers.
    - Artifact-class verification failure is reported in-band (receipt with
      status REJECTED / SUSPENDED_REQ_DEFECT + ``failure``), never raised.
      ``IntegrationError`` is raised only for machine-class failures
      (``MACHINE_FAILURE_CODES``), owner-disabled, not-found and
      state/precondition conflicts named per method.
    - Every state transition emits the matching ``EVENT_TOTAL_*`` /
      ``EVENT_QA_FINAL_COMPLETED`` event with source ``"execution"``; event
      persistence itself is wired by C (service) or B's store, not here.
    """

    def submit_package(
        self,
        project_id: str,
        spec_version: str,
        group_id: str,
        package_sha256: str,
        candidate_id: Optional[str] = None,
        *,
        submitted_by: str = TOTAL_EVENT_SOURCE,
    ) -> TotalPackageRef:
        """Register a god-approved candidate package as QUEUED (scheme §5.2.1).

        Idempotent on (project_id, spec_version, group_id, package_sha256):
        resubmitting returns the existing ref with its current status (an
        already-MERGED package returns MERGED, never re-merges). A new
        package_sha256 for an already-MERGED group registers a revision
        package; the old one becomes SUPERSEDED only after the revision
        merges successfully (§5.3). Does not run verification.
        """
        ...

    def run_merge(
        self,
        project_id: str,
        spec_version: str,
        group_id: str,
        package_sha256: Optional[str] = None,
    ) -> MergeReceipt:
        """Verify one QUEUED package and fast-forward the total project (§5.2).

        ``package_sha256=None`` selects the group's current QUEUED package.
        All checks pass -> candidate commit fast-forwarded, receipt
        status=MERGED / verdict=TECH_ACCEPTED, ``merged_at`` set. If the
        human-approval switch holds the verified candidate before
        fast-forward, the receipt instead has verdict=TECH_ACCEPTED,
        status=VERIFYING, promotion_pending=True, merged_at=None and
        candidate_commit/tree set; a later run_merge/activate completes it.
        Artifact failure -> receipt status=REJECTED, total head untouched.
        Requirement defect -> status=SUSPENDED_REQ_DEFECT,
        failure.code=ERR_REQUIREMENT_DEFECT. Base drift -> status=REJECTED,
        failure.code=ERR_BASE_CHANGED. Re-running an already-MERGED package
        returns the stored receipt unchanged (idempotent).
        Raises IntegrationError: ERR_TOTAL_PACKAGE_NOT_FOUND,
        ERR_TOTAL_STATE_CONFLICT (e.g. project RELEASED), machine codes.
        """
        ...

    def set_expected_groups(
        self,
        project_id: str,
        spec_version: str,
        expected_groups: Optional[Sequence[str]],
    ) -> IntegrationSnapshot:
        """Set/clear the total-task manifest (scheme §5.4, §7 action).

        When the manifest becomes fully MERGED, completion auto-triggers
        (mode=manifest) exactly as if declared. Returns the new snapshot.
        """
        ...

    def declare_complete(
        self,
        project_id: str,
        spec_version: str,
        *,
        declared_by: str,
    ) -> IntegrationSnapshot:
        """God declares all packages submitted (completion mode=declared).

        Preconditions: no QUEUED/VERIFYING package, no unhandled REJECTED /
        SUSPENDED_REQ_DEFECT package, no DIRTY package. On violation raises
        IntegrationError ERR_TOTAL_NOT_COMPLETE (or ERR_TOTAL_DIRTY_PACKAGES)
        with evidence listing the blocking groups; state unchanged.
        Success records completion and moves COLLECTING -> QA_FINAL_RUNNING
        readiness (QA-FINAL itself runs via run_qa_final). Idempotent when
        already declared/complete.
        """
        ...

    def run_qa_final(
        self,
        project_id: str,
        spec_version: str,
        *,
        triggered_by: str = TOTAL_EVENT_SOURCE,
    ) -> QaFinalReport:
        """Run QA-FINAL on an isolated checkout of the total head (§5.4).

        Requires completion (manifest-complete or declared) and no DIRTY
        packages; otherwise raises ERR_TOTAL_NOT_COMPLETE /
        ERR_TOTAL_DIRTY_PACKAGES. Report is bound to head_commit/head_tree;
        head movement during the run yields passed=False with
        stale_reason set (ERR_TOTAL_QA_FINAL_STALE semantics, in-band).
        Passed -> state AWAITING_TOTAL_ACCEPTANCE; failed -> back to
        COLLECTING for rework. Mock evidence (explicit mock mode / unit-test
        double only): passed may be True but release_eligible=False and it
        can never be accepted. A live pool whose total_qa slot is still
        mock is refused (ERR_TOTAL_QA_CONFIG_UNAVAILABLE), never silently
        downgraded. Emits EVENT_QA_FINAL_COMPLETED.
        """
        ...

    def accept_total(
        self,
        project_id: str,
        spec_version: str,
        *,
        approved_by: str,
        audit_id: Optional[str] = None,
    ) -> FinalDelivery:
        """God total acceptance (second-level gate): RELEASED + release tag.

        Requires state AWAITING_TOTAL_ACCEPTANCE and a QA-FINAL report bound
        to the current head with passed=True, verification_mode="real" and
        release_eligible=True (real-API evidence only); mock evidence raises
        ERR_TOTAL_MOCK_NOT_RELEASABLE and the state stays
        AWAITING_TOTAL_ACCEPTANCE. Tags ``release/<spec_version>`` and
        returns the FinalDelivery with ``release_tag`` set. Re-accepting an
        already-RELEASED total is idempotent (stored delivery returned, tag
        never moved). Emits EVENT_TOTAL_ACCEPTED.
        """
        ...

    def reject_total(
        self,
        project_id: str,
        spec_version: str,
        *,
        rejected_by: str,
        reason: str = "",
        audit_id: Optional[str] = None,
    ) -> IntegrationSnapshot:
        """God bounces the total delivery: state -> REWORK (scheme §5.4).

        Rework adjudication / group reopening stays with C's existing
        ``reject_release`` path; this method only records the total-level
        rejection (completion cleared, qa_final kept for audit) so revised
        packages can re-merge via submit_package/run_merge and QA-FINAL can
        run again. Emits EVENT_TOTAL_REJECTED.
        """
        ...

    def reconcile(self, project_id: str, spec_version: str) -> IntegrationSnapshot:
        """Restart recovery (scheme §8): VERIFYING -> QUEUED, verified-but-
        not-fast-forwarded packages completed or bounced BASE_CHANGED,
        stale verify worktrees cleaned. Safe to call repeatedly."""
        ...

    def snapshot_projection(self, project_id: str, spec_version: str) -> Dict[str, Any]:
        """Return ``snapshot.integration`` dict (IntegrationSnapshot shape).

        Never raises for an uninitialised project: returns COLLECTING with
        zero counts and null head/completion/qa_final/final_delivery.
        """
        ...
