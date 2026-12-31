from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

ExecutionMode = Literal["real", "mock"]
LayerName = Literal["l1", "l2", "l3"]
AttentionKind = Literal[
    "gate_engine",
    "gate_plan",
    "highlight_slice_inspect",
    "l2_adjudication",
    "model_failure",
    "l3_manual_review",
    "l3_technical_block",
    "gate_release",
]


class HealthResponse(BaseModel):
    status: Literal["ok"] = "ok"
    service: str = "gamecraft-workbench"
    version: str = "1.0.0"
    api_prefix: str = "/api/v1"
    db_ready: bool = True
    engine_count: int = 0
    model_count: int = 0


class ErrorCatalogEntry(BaseModel):
    code: str
    title: str
    meaning: str
    action: str
    layer: str
    retryable: bool
    status_code: int


class ErrorCatalogResponse(BaseModel):
    items: list[ErrorCatalogEntry]


class AttentionItem(BaseModel):
    item_id: str
    kind: AttentionKind
    layer: str
    blocking: bool = True
    title: str
    summary: str
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: str


class ActiveJobInfo(BaseModel):
    job_id: str
    layer: str
    operation: str
    actor: str
    started_at: str


class ProjectSummary(BaseModel):
    project_id: str
    project_name: str
    idea_text: str
    execution_mode: ExecutionMode
    time_budget_minutes: float
    current_layer: LayerName
    status: str
    progress_percent: float
    l1_stage: str
    l2_status: str
    l3_status: str
    selected_engine: str = ""
    pending_attention_count: int = 0
    created_at: str
    updated_at: str


class ProjectOverview(BaseModel):
    project_id: str
    project_name: str
    idea_text: str
    execution_mode: ExecutionMode
    time_budget_minutes: float
    current_layer: LayerName
    status: str
    progress_percent: float
    elapsed_minutes: float
    estimated_remaining_minutes: float
    is_running: bool
    active_actor: str
    active_operation: str
    active_job: ActiveJobInfo | None = None
    l1_stage: str
    l1_revision: int
    l2_status: str
    l2_revision: int
    l3_status: str
    l3_revision: int
    selected_engine: str = ""
    slice_inspect_mode: Literal["dock_on_highlight", "direct_passthrough"] = "dock_on_highlight"
    preview_ready: bool = False
    preview_url: str = ""
    preview_key: str = ""
    verdict_truth: Literal["real", "mock", "none"] = "none"
    attention_items: list[AttentionItem] = Field(default_factory=list)
    created_at: str
    updated_at: str


class ProjectCreateRequest(BaseModel):
    project_name: str = Field(..., min_length=1, max_length=80)
    idea_text: str = Field(..., min_length=2, max_length=4000)
    execution_mode: ExecutionMode = "real"
    time_budget_minutes: float = Field(default=30.0, ge=3.0, le=480.0)
    art_style_lock: str = ""
    session_duration: str = "3-5 分钟"
    reference_works: list[str] = Field(default_factory=list)
    taboos: list[str] = Field(default_factory=list)


class ProjectListResponse(BaseModel):
    items: list[ProjectSummary]


class DeleteProjectResponse(BaseModel):
    deleted: bool
    project_id: str


class EventRecord(BaseModel):
    event_id: int
    project_id: str
    layer: str
    kind: str
    actor: str
    title: str
    message: str
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: str


class EventListResponse(BaseModel):
    project_id: str
    items: list[EventRecord]


class ScreenSnapshotResponse(BaseModel):
    overview: ProjectOverview
    l1_stage: str
    l2_status: str
    l3_status: str
    highlight_anchors: list[dict[str, Any]] = Field(default_factory=list)
    dag_nodes: list[dict[str, Any]] = Field(default_factory=list)
    dag_edges: list[dict[str, Any]] = Field(default_factory=list)
    recent_events: list[EventRecord] = Field(default_factory=list)
    artifact_count: int = 0
    merged_group_count: int = 0
    total_group_count: int = 0


class RetryModelAttentionRequest(BaseModel):
    slot: str | None = None


class RetryModelAttentionResponse(BaseModel):
    project_id: str
    item_id: str
    switched_slot: str
    new_model_id: str
    probe_ok: bool
    message: str
    overview: ProjectOverview
