"""Human governance, budget ledger, job and recovery models (rule families REV/HUM/TWK/CON/BUD).

These models are additive to the original L2/L3 models: every new field has a
backward compatible default so older persisted ``state_json`` payloads still
deserialize and older frontend payloads keep working.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

GateKind = Literal[
    "plan_approval",
    "slice_inspect",
    "manual_review",
    "rollback",
    "gate_release",
    "rework",
    "revision",
    "adjudication",
    "recovery",
    "budget_authorization",
    "control",
]

HumanDecisionValue = Literal[
    "approved",
    "rejected",
    "skipped",
    "direct",
    "micro_tweak",
    "rework",
    "rollback",
    "revision",
    "released",
    "authorized",
    "paused",
    "resumed",
    "recovered",
]


class HumanDecision(BaseModel):
    """One persisted, attributable human decision record."""

    decision_id: str
    project_id: str
    gate: GateKind
    action: str
    target_kind: Literal["project", "task", "slice", "release"]
    target_id: str
    object_version: str = ""
    object_fingerprint: str = ""
    spec_version: str = ""
    report_verified_at: str = ""
    note: str = ""
    actor: str = "人类导演"
    client_request_id: str = ""
    created_at: str = ""
    invalidated: bool = False
    invalidated_reason: str = ""
    invalidated_at: str = ""


class JobRecord(BaseModel):
    job_id: str
    project_id: str
    layer: Literal["l1", "l2", "l3", "api"]
    operation: str
    actor: str = "人类导演"
    target: str = ""
    status: Literal["running", "completed", "failed", "interrupted", "recovering"] = "running"
    current_step: str = ""
    started_at: str = ""
    updated_at: str = ""
    finished_at: str = ""
    result_summary: str = ""
    error: str = ""


class RecoveryInfo(BaseModel):
    status: Literal["interrupted", "recovering", "recovered"] = "interrupted"
    reason: str = ""
    incomplete_step: str = ""
    preserved: list[str] = Field(default_factory=list)
    invalidated: list[str] = Field(default_factory=list)
    kept_artifact_version: int = 0
    kept_workspace_fingerprint: str = ""
    requires_human_choice: bool = True
    options: list[str] = Field(default_factory=lambda: ["reverify", "rerun"])
    detected_at: str = ""
    resolved_action: str = ""
    resolved_at: str = ""
    attempts: list[dict[str, Any]] = Field(default_factory=list)


class BudgetAuthorization(BaseModel):
    authorization_id: str
    minutes: float | None = None
    unlimited: bool = False
    scope: str = "project"
    scope_group_ids: list[str] = Field(default_factory=list)
    note: str = ""
    case_id: str = ""
    option_id: str = ""
    projected_total_minutes: float = 0.0
    authorized_total_minutes: float | None = None
    created_at: str = ""


class BudgetEvent(BaseModel):
    event_id: str
    kind: Literal[
        "initial",
        "checkpoint",
        "overrun",
        "authorization",
        "revision",
        "rollback",
        "final_verify",
    ]
    authorized_minutes: float | None = None
    unlimited: bool = False
    estimated_total_minutes: float = 0.0
    actual_minutes: float = 0.0
    remaining_estimated_minutes: float = 0.0
    overrun_minutes: float = 0.0
    source: str = ""
    note: str = ""
    created_at: str = ""


class BudgetLedger(BaseModel):
    """Unified resource ledger: original budget, human-authorized total and actual spend.

    ``authorized_minutes`` is the effective human-approved total for the whole
    project.  ``None`` means "no authorization beyond the original budget" (the
    effective limit then equals ``original_budget_minutes``) unless
    ``unlimited_authorized`` is true.  Values are never silently changed by the
    system on budget overrun; only an explicit human authorization (or a
    controlled revision recalculating the original budget) changes them.
    """

    original_budget_minutes: float = 0.0
    authorized_minutes: float | None = None
    unlimited_authorized: bool = False
    actual_minutes: float = 0.0
    remaining_estimated_minutes: float = 0.0
    estimated_total_minutes: float = 0.0
    unapproved_overrun_minutes: float = 0.0
    overrun_visible: bool = False
    deadline_at: str = ""
    deadline_overdue: bool = False
    authorizations: list[BudgetAuthorization] = Field(default_factory=list)
    events: list[BudgetEvent] = Field(default_factory=list)
    last_evaluated_at: str = ""

    def effective_authorized(self) -> float | None:
        """Return the effective numeric limit; ``None`` means unlimited."""
        if self.unlimited_authorized:
            return None
        if self.authorized_minutes is not None:
            return float(self.authorized_minutes)
        return float(self.original_budget_minutes)

    def is_unlimited(self) -> bool:
        return self.unlimited_authorized or self.effective_authorized() is None


class BudgetContext(BaseModel):
    """Budget facts shown next to an adjudication case."""

    original_budget_minutes: float = 0.0
    authorized_minutes: float | None = None
    unlimited: bool = False
    actual_minutes: float = 0.0
    remaining_estimated_minutes: float = 0.0
    projected_total_minutes: float = 0.0
    overrun_minutes: float = 0.0
    unapproved: bool = False
    note: str = ""


class ImpactPreview(BaseModel):
    project_id: str
    action: str
    affected_node_ids: list[str] = Field(default_factory=list)
    preserved_node_ids: list[str] = Field(default_factory=list)
    affected_task_ids: list[str] = Field(default_factory=list)
    invalidated_decisions: list[str] = Field(default_factory=list)
    invalidated_reports: list[str] = Field(default_factory=list)
    release_will_invalidate: bool = False
    requires_reconfirm: bool = True
    message: str = ""


class ImpactPreviewRequest(BaseModel):
    action: Literal[
        "rerun_group",
        "rollback_task",
        "manual_reject",
        "gate_reject",
        "micro_tweak",
        "revision",
    ]
    group_id: str = ""
    task_id: str = ""
    rework_group_ids: list[str] = Field(default_factory=list)


class RecoveryActionRequest(BaseModel):
    action: Literal["reverify", "rerun"]
    note: str = ""


class HumanDecisionListResponse(BaseModel):
    project_id: str
    items: list[HumanDecision] = Field(default_factory=list)


class JobListResponse(BaseModel):
    project_id: str
    items: list[JobRecord] = Field(default_factory=list)


class TaskCandidateResponse(BaseModel):
    project_id: str
    task_id: str
    group_id: str
    candidate_id: str = ""
    candidate_version: int = 1
    candidate_fingerprint: str = ""
    candidate_files: list[str] = Field(default_factory=list)
    auto_qa_passed: bool | None = None
    spec_version: str = ""
    revision_id: str = ""
    review_status: str = ""
    preview_index_html: str = ""
    mock: bool = False


class CandidateCheckRequest(BaseModel):
    """Deterministic preview render check for a candidate snapshot."""

    viewport_width: int = 960
    viewport_height: int = 540
