from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, PrivateAttr

from app.models.governance import (
    CandidateCheckRequest,
    RecoveryActionRequest,
    RecoveryInfo,
    TaskCandidateResponse,
)

L3Status = Literal[
    "IDLE",
    "READY",
    "RUNNING",
    "AWAITING_MANUAL_REVIEW",
    "AWAITING_RELEASE_GATE",
    "RELEASED",
    "BLOCKED",
]
VerdictTruth = Literal["real", "mock", "none"]


class MechanicalCheckItem(BaseModel):
    name: str
    passed: bool
    detail: str


class IndependentQAResult(BaseModel):
    passed: bool
    reviewer_model_id: str
    reviewer_family: str
    cross_family_verified: bool
    summary: str
    defects: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    review_blocked: str = ""
    # Structured defects: [{file, requirement_id, severity, evidence}].
    # Used for precise ownership attribution of rework (TWK-04).
    defect_items: list[dict[str, str]] = Field(default_factory=list)
    spec_defect_suspected: bool = False


class SeamCheckResult(BaseModel):
    passed: bool
    checked_exports: int
    missing_imports: list[str] = Field(default_factory=list)
    missing_assets: list[str] = Field(default_factory=list)
    detail: str = ""


class TaskExecutionRecord(BaseModel):
    _patch_error: str = PrivateAttr(default="")
    task_id: str
    group_id: str
    discipline: str
    title: str
    status: Literal[
        "pending",
        "running",
        "passed",
        "rework",
        "awaiting_manual_review",
        "merged",
        "blocked",
    ] = "pending"
    current_version: int = 0
    history_versions: list[int] = Field(default_factory=list)
    files_written: list[str] = Field(default_factory=list)
    asset_ids: list[str] = Field(default_factory=list)
    model_used: str = ""
    rework_count: int = 0
    last_error_fingerprint: str = ""
    consecutive_same_error: int = 0
    last_feedback: str = ""
    manual_review_note: str = ""
    # Artifact version that was produced when this task was last accepted.
    # Kept for audit and used by rollback/release invalidation.
    accepted_artifact_version: int = 0
    # ST-01 / ST-04 / HUM-04 / TWK-03: candidate snapshots are produced away
    # from the live workspace, inspected and only promoted after approval.
    candidate_id: str = ""
    candidate_version: int = 1
    candidate_fingerprint: str = ""
    candidate_files: list[str] = Field(default_factory=list)
    candidate_dir: str = ""
    approved_candidate_version: int = 0
    approved_candidate_fingerprint: str = ""
    auto_qa_passed: bool | None = None
    review_status: Literal["none", "awaiting", "approved", "rejected", "stale"] = "none"
    stale: bool = False
    stale_reason: str = ""
    stale_since: str = ""
    source_spec_version: str = ""
    source_revision_id: str = ""
    execution_mode: Literal["standard", "micro_tweak"] = "standard"
    open_tweak_order_id: str = ""


class MergeAndVerifyReceipt(BaseModel):
    receipt_id: str = ""
    transaction_id: str = ""
    group_id: str
    wave_index: int
    merged: bool
    actual_minutes: float
    snapshot_version: int
    mechanical_checks: list[MechanicalCheckItem] = Field(default_factory=list)
    independent_qa: IndependentQAResult | None = None
    seam_check: SeamCheckResult | None = None
    produced_files: list[str] = Field(default_factory=list)
    preview_ready: bool = False
    preview_url: str = ""
    circuit_breaker_tripped: bool = False
    technical_block: Literal[
        "", "naming_repair_exhausted", "retry_exhausted", "acceptance_review_required", "merge_rejected"
    ] = ""
    failed_candidate_id: str = ""
    error_summary: str = ""
    artifact_version: int = 0
    workspace_fingerprint: str = ""
    completed_at: str
    source_spec_version: str = ""
    source_revision_id: str = ""
    merged_candidate_ids: list[str] = Field(default_factory=list)
    task_versions: dict[str, int] = Field(default_factory=dict)
    # TWK-07/08: which scoped micro-tweak orders this merge execution fulfilled.
    micro_tweak_order_ids: list[str] = Field(default_factory=list)
    receipt_kind: Literal["merge", "rollback", "reverify", "placeholder"] = "merge"
    # HUM-06 / ST-04 / CON-07: audit marker for legacy receipts whose evidence
    # binding was completed by the controlled migration
    # (L3Engine.backfill_legacy_evidence_binding). Native receipts are bound at
    # merge time; backfilled receipts keep their original QA conclusions and
    # mechanical checks untouched and record the verified basis here.
    evidence_binding: Literal["native", "backfilled"] = "native"
    backfilled_at: str = ""
    backfill_basis: str = ""

    @property
    def is_technical_block(self) -> bool:
        return not self.merged and not self.circuit_breaker_tripped and (
            bool(self.technical_block)
            # Existing receipts used the repair heading instead of a field.
            or self.error_summary.startswith("【命名修复清单（")
        )


class ArtifactEntry(BaseModel):
    rel_path: str
    kind: Literal["svg", "wav", "code", "json", "html", "other"]
    size_bytes: int
    group_id: str = ""
    task_id: str = ""
    asset_id: str = ""
    preview_url: str = ""
    versions: list[int] = Field(default_factory=list)


class FinalVerificationReport(BaseModel):
    verdict_truth: VerdictTruth = "none"
    hard_gate_passed: bool = False
    independent_qa_passed: bool = False
    release_ready: bool = False
    build_checks: list[MechanicalCheckItem] = Field(default_factory=list)
    qa_summary: str = ""
    blocking_issues: list[str] = Field(default_factory=list)
    verified_at: str = ""
    # A final report is evidence about one exact immutable artifact version and
    # one exact workspace content hash. Release gate must reject stale reports.
    artifact_version: int = 0
    workspace_fingerprint: str = ""
    evidence_digest: str = ""
    file_count: int = 0
    # BUD-05 / TWK-06 / REV-06 / HUM-06: the final report carries budget facts,
    # requirement coverage and honest verdict truth.
    spec_version: str = ""
    revision_id: str = ""
    actual_minutes: float = 0.0
    authorized_minutes: float | None = None
    budget_unlimited: bool = False
    estimated_total_minutes: float = 0.0
    overrun_minutes: float = 0.0
    unapproved_overrun: bool = False
    requirement_coverage: list[dict[str, str]] = Field(default_factory=list)
    tweak_results: list[dict[str, str]] = Field(default_factory=list)
    micro_tweak_order_ids: list[str] = Field(default_factory=list)
    invalidated_decisions: list[str] = Field(default_factory=list)
    stale_evidence: list[str] = Field(default_factory=list)
    verdict_note: str = ""


class L3Transaction(BaseModel):
    """Durable write-ahead journal record for a workspace-mutating operation.

    The record is persisted in L3 state *before* the live workspace is touched.
    It carries the location of the backup and before-state snapshots so a
    process crash or exception can be rolled back without trusting partial
    files. After a successful SQLite commit it is cleared from the state.
    """

    transaction_id: str
    kind: Literal["merge", "rollback"] = "merge"
    status: Literal["prepared", "committed", "rolled_back", "recovery_required"] = "prepared"
    group_id: str = ""
    task_id: str = ""
    target_version: int = 0
    base_artifact_version: int = 0
    target_artifact_version: int = 0
    base_fingerprint: str = ""
    target_fingerprint: str = ""
    backup_dir: str = ""
    affected_files: list[str] = Field(default_factory=list)
    created_files: list[str] = Field(default_factory=list)
    before_l2_revision: int = 0
    before_l3_revision: int = 0
    receipt_id: str = ""
    error: str = ""
    created_at: str = ""
    updated_at: str = ""


class L3State(BaseModel):
    status: L3Status = "IDLE"
    engine_id: str = ""
    workspace_dir: str = ""
    preview_ready: bool = False
    preview_url: str = ""
    preview_key: str = ""
    tasks: dict[str, TaskExecutionRecord] = Field(default_factory=dict)
    receipts: list[MergeAndVerifyReceipt] = Field(default_factory=list)
    final_report: FinalVerificationReport | None = None
    released_at: str = ""
    release_note: str = ""
    revision: int = 0
    # Monotonic version of committed workspace artifacts. Incremented only by
    # a journaled merge/rollback commit, never by an ad-hoc file write.
    artifact_version: int = 0
    workspace_fingerprint: str = ""
    last_committed_tx_id: str = ""
    active_transaction: L3Transaction | None = None
    # CON-04: interrupted/recovering state is persisted so it survives reloads.
    recovery: RecoveryInfo | None = None
    attempts: list[dict] = Field(default_factory=list)
    spec_version: str = ""
    revision_id: str = ""
    released_artifact_version: int = 0
    released_workspace_fingerprint: str = ""
    released_evidence_digest: str = ""
    stale_reason: str = ""


# --- Request & Response DTOs ---


class L3RunWaveRequest(BaseModel):
    run_until_pause: bool = True
    require_manual_review: bool = False
    actor: str = "人类导演"
    expected_revision: int | None = None
    client_request_id: str = ""


class L3RerunGroupRequest(BaseModel):
    feedback: str = ""
    target_disciplines: list[str] = Field(default_factory=list)
    actor: str = "人类导演"
    expected_revision: int | None = None
    client_request_id: str = ""


class L3ManualReviewRequest(BaseModel):
    approved: bool
    note: str = ""
    candidate_version: int | None = None
    candidate_fingerprint: str = ""
    actor: str = "人类导演"
    expected_revision: int | None = None
    client_request_id: str = ""


class L3RollbackTaskRequest(BaseModel):
    version: int = Field(..., ge=1)
    note: str = ""
    actor: str = "人类导演"
    expected_revision: int | None = None
    client_request_id: str = ""


class L3ArtifactListResponse(BaseModel):
    project_id: str
    items: list[ArtifactEntry]


class L3ArtifactContentResponse(BaseModel):
    project_id: str
    rel_path: str
    kind: str
    content: str


class L3GateReleaseRequest(BaseModel):
    approved: bool
    rework_group_ids: list[str] = Field(default_factory=list)
    note: str = ""
    artifact_version: int = 0
    workspace_fingerprint: str = ""
    evidence_digest: str = ""
    spec_version: str = ""
    actor: str = "人类导演"
    expected_revision: int | None = None
    client_request_id: str = ""


class CandidateCheckResponse(BaseModel):
    """HUM-02 / HUM-08: deterministic verification of a persisted task candidate."""

    project_id: str
    task_id: str
    candidate_id: str = ""
    candidate_version: int = 0
    candidate_fingerprint: str = ""
    passed: bool = False
    issues: list[str] = Field(default_factory=list)
    preview_index_html: str = ""
    mock: bool = False


__all__ = [
    "ArtifactEntry",
    "CandidateCheckRequest",
    "CandidateCheckResponse",
    "FinalVerificationReport",
    "IndependentQAResult",
    "L3ArtifactContentResponse",
    "L3ArtifactListResponse",
    "L3GateReleaseRequest",
    "L3ManualReviewRequest",
    "L3RerunGroupRequest",
    "L3RollbackTaskRequest",
    "L3RunWaveRequest",
    "L3State",
    "L3Transaction",
    "MechanicalCheckItem",
    "MergeAndVerifyReceipt",
    "RecoveryActionRequest",
    "RecoveryInfo",
    "SeamCheckResult",
    "TaskCandidateResponse",
    "TaskExecutionRecord",
    "VerdictTruth",
]
