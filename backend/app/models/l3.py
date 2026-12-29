from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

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
    spec_defect_suspected: bool = False


class SeamCheckResult(BaseModel):
    passed: bool
    checked_exports: int
    missing_imports: list[str] = Field(default_factory=list)
    missing_assets: list[str] = Field(default_factory=list)
    detail: str = ""


class TaskExecutionRecord(BaseModel):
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


class MergeAndVerifyReceipt(BaseModel):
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
    error_summary: str = ""
    completed_at: str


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


# --- Request & Response DTOs ---


class L3RunWaveRequest(BaseModel):
    run_until_pause: bool = True
    require_manual_review: bool = False


class L3RerunGroupRequest(BaseModel):
    feedback: str = ""
    target_disciplines: list[str] = Field(default_factory=list)


class L3ManualReviewRequest(BaseModel):
    approved: bool
    note: str = ""


class L3RollbackTaskRequest(BaseModel):
    version: int = Field(..., ge=1)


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
