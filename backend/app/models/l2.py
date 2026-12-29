from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

L2Status = Literal[
    "IDLE",
    "AWAITING_ENGINE",
    "PLANNING",
    "AWAITING_PLAN_APPROVAL",
    "RUNNING",
    "PAUSED",
    "AWAITING_SLICE_INSPECT",
    "AWAITING_ADJUDICATION",
    "AWAITING_RELEASE",
    "RELEASED",
]
NodeKind = Literal[
    "foundation",
    "pilot_slice",
    "feature_slice",
    "integration_check",
    "final_release",
]
NodeStatus = Literal[
    "pending",
    "ready",
    "running",
    "merged",
    "awaiting_inspect",
    "dirty",
    "cut",
    "blocked",
]
SliceInspectMode = Literal["dock_on_highlight", "direct_passthrough"]
AdjudicationTrigger = Literal[
    "player_revision_request",
    "scope_guard_violation",
    "time_budget_overrun",
    "l3_circuit_breaker",
]


class ExportedInterface(BaseModel):
    module_id: str
    file_path: str
    exports: list[str] = Field(default_factory=list)
    events: list[str] = Field(default_factory=list)


class TaskSpec(BaseModel):
    task_id: str
    group_id: str
    discipline: Literal["foundation", "system", "art", "audio", "narrative"]
    title: str
    slot: str
    req_ids: list[str] = Field(default_factory=list)
    requirement_summary: str
    write_scopes: list[str] = Field(default_factory=list)
    asset_ids: list[str] = Field(default_factory=list)
    acceptance_clauses: list[str] = Field(default_factory=list)
    base_minutes: float = 1.5
    est_minutes: float = 1.5


class TaskGraphNode(BaseModel):
    node_id: str
    title: str
    kind: NodeKind
    wave_index: int
    module_ids: list[str] = Field(default_factory=list)
    req_ids: list[str] = Field(default_factory=list)
    is_pilot_slice: bool = False
    is_human_inspect_anchor: bool = False
    highlight_anchor_id: str = ""
    highlight_anchor_title: str = ""
    player_check_hint: str = ""
    is_core: bool = True
    status: NodeStatus = "pending"
    base_minutes: float = 2.0
    est_minutes: float = 2.0
    actual_minutes: float = 0.0
    earliest_start: float = 0.0
    earliest_end: float = 0.0
    slack_minutes: float = 0.0
    is_critical: bool = False
    priority_rank: int = 0
    tasks: list[TaskSpec] = Field(default_factory=list)
    exported_interfaces: list[ExportedInterface] = Field(default_factory=list)
    asset_ids: list[str] = Field(default_factory=list)


class TaskGraphEdge(BaseModel):
    source: str
    target: str
    reason: str = "dependency"


class WaveTaskPackage(BaseModel):
    project_id: str
    spec_version: str
    engine_id: str
    group_id: str
    title: str
    kind: NodeKind
    wave_index: int
    is_pilot_slice: bool
    is_human_inspect_anchor: bool
    highlight_anchor_id: str = ""
    est_minutes: float
    hard_constraints_summary: str
    tasks: list[TaskSpec]
    adjacent_interfaces: list[ExportedInterface] = Field(default_factory=list)
    asset_ids: list[str] = Field(default_factory=list)
    write_scopes: list[str] = Field(default_factory=list)
    acceptance_clauses: list[str] = Field(default_factory=list)


class AcceptanceScenario(BaseModel):
    scenario_id: str
    title: str
    target_req_ids: list[str] = Field(default_factory=list)
    steps: list[str] = Field(default_factory=list)
    assertions: list[str] = Field(default_factory=list)
    forbidden_events: list[str] = Field(default_factory=list)
    self_check_passed: bool = True
    self_check_notes: list[str] = Field(default_factory=list)


class TimeScheduleSummary(BaseModel):
    time_budget_minutes: float
    elapsed_minutes: float
    estimated_total_minutes: float
    estimated_remaining_minutes: float
    budget_margin_minutes: float
    over_budget: bool
    critical_path_node_ids: list[str] = Field(default_factory=list)
    calibration_notes: list[str] = Field(default_factory=list)


class ScopeGuardDecision(BaseModel):
    in_scope: bool
    stage1_passed: bool
    stage2_passed: bool
    reason: str
    target_disciplines: list[str] = Field(default_factory=list)
    est_rework_minutes: float = 0.0


class SliceInspectRecord(BaseModel):
    record_id: str
    group_id: str
    anchor_id: str
    action: Literal["approve", "skip", "switch_direct", "micro_tweak"]
    note: str = ""
    scope_guard: ScopeGuardDecision | None = None
    created_at: str


class SituationSnapshot(BaseModel):
    completed_slices: int
    total_slices: int
    elapsed_minutes: float
    remaining_critical_minutes: float
    budget_margin_minutes: float
    reusable_merged_slices: list[str] = Field(default_factory=list)
    blocked_group_id: str = ""
    error_summary: str = ""


class AdjudicationOption(BaseModel):
    option_id: Literal["A_workaround", "B_revise_spec", "C_scope_tradeoff"]
    title: str
    description: str
    delta_minutes: float
    dirty_node_ids: list[str] = Field(default_factory=list)
    reusable_node_ids: list[str] = Field(default_factory=list)
    cut_node_ids: list[str] = Field(default_factory=list)
    tradeoff_note: str


class ControlledRevisionOrder(BaseModel):
    adjudication_case_id: str
    base_spec_version: str
    trigger: AdjudicationTrigger
    problem_statement: str
    revision_requirement: str
    affected_req_ids: list[str] = Field(default_factory=list)
    situation_summary: str
    issued_at: str


class AdjudicationCase(BaseModel):
    case_id: str
    trigger: AdjudicationTrigger
    title: str
    problem_statement: str
    target_group_id: str = ""
    status: Literal["open", "resolved"] = "open"
    snapshot: SituationSnapshot
    options: list[AdjudicationOption] = Field(default_factory=list)
    chosen_option_id: str = ""
    decision_note: str = ""
    revision_order: ControlledRevisionOrder | None = None
    created_at: str
    resolved_at: str = ""


class ReuseLedgerItem(BaseModel):
    spec_version: str
    adjudication_case_id: str
    dirty_node_ids: list[str]
    reused_node_ids: list[str]
    saved_minutes: float
    created_at: str


class L2State(BaseModel):
    status: L2Status = "IDLE"
    spec_version: str = ""
    spec_sha256: str = ""
    handshake_passed: bool = False
    handshake_notes: list[str] = Field(default_factory=list)
    selected_engine: str = ""
    engine_detection_note: str = ""
    slice_inspect_mode: SliceInspectMode = "dock_on_highlight"
    auto_approved_plan: bool = False
    pilot_gate_passed: bool = False
    nodes: list[TaskGraphNode] = Field(default_factory=list)
    edges: list[TaskGraphEdge] = Field(default_factory=list)
    schedule: TimeScheduleSummary | None = None
    acceptance_scenarios: list[AcceptanceScenario] = Field(default_factory=list)
    slice_inspections: list[SliceInspectRecord] = Field(default_factory=list)
    adjudication_cases: list[AdjudicationCase] = Field(default_factory=list)
    reuse_ledger: list[ReuseLedgerItem] = Field(default_factory=list)
    revision: int = 0


# --- Request DTOs ---


class L2GateEngineRequest(BaseModel):
    engine_id: str = Field(..., min_length=1, max_length=60)


class L2GatePlanRequest(BaseModel):
    approved: bool = True
    slice_inspect_mode: SliceInspectMode = "dock_on_highlight"
    auto_approve_audit: bool = False


class L2ControlRequest(BaseModel):
    action: Literal["pause", "resume", "set_inspect_mode"]
    slice_inspect_mode: SliceInspectMode | None = None


class L2SliceInspectRequest(BaseModel):
    action: Literal["approve", "skip", "switch_direct", "micro_tweak"]
    tweak_request: str = ""


class L2OpenAdjudicationRequest(BaseModel):
    trigger: AdjudicationTrigger = "player_revision_request"
    title: str = Field(..., min_length=2, max_length=120)
    problem_statement: str = Field(..., min_length=2, max_length=2000)
    target_group_id: str = ""


class L2AdjudicationDecideRequest(BaseModel):
    option_id: Literal["A_workaround", "B_revise_spec", "C_scope_tradeoff"]
    decision_note: str = ""
    director_name: str = "人类导演"
