from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, computed_field

from app.models.governance import BudgetContext, BudgetLedger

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
    # ST-02 / TWK-02 / TWK-03: every task is bound to the spec version and
    # controlled revision it was planned from; stale tasks are never reused.
    source_spec_version: str = ""
    source_revision_id: str = ""
    requirement_source: str = ""
    execution_mode: Literal["standard", "micro_tweak"] = "standard"
    # Minimal task-scoped context trimmed by L2's 0-token trimmer. The full
    # frozen slice contract stays authoritative for deterministic gates and
    # whole-slice QA but is never injected wholesale into worker prompts.
    minimal_context: dict[str, Any] = Field(default_factory=dict)
    # Critical-path routing tier (critical -> highest first-pass model;
    # normal -> lowest-latency model). Empty routed_model_id means slot default.
    routing_tier: Literal["critical", "normal"] = "normal"
    routed_model_id: str = ""


class AudioAssetContractItem(BaseModel):
    """Deterministic, registered audio asset that generators may reference by id.

    The contract is derived from the frozen L1 plan.  Keeping it as a first-class
    part of the task package prevents program/narrative generators from inventing
    audio ids that the deterministic WAV producer never created.
    """

    asset_id: str
    kind: Literal["sfx", "bgm", "voice"] = "sfx"
    label: str = ""
    source_req_ids: list[str] = Field(default_factory=list)
    derived: bool = False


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
    # L2-finalized, frozen slice UI interaction-copy table (key/text/context).
    ui_interaction_copy: list[dict[str, Any]] = Field(default_factory=list)
    # ST-02..ST-04 / TWK-02 / TWK-03
    source_spec_version: str = ""
    source_revision_id: str = ""
    requirement_summary: str = ""
    merged_candidate_id: str = ""
    merged_candidate_version: int = 0
    merged_candidate_fingerprint: str = ""
    merged_artifact_version: int = 0
    human_outcome: Literal["none", "approved", "skipped", "direct", "rejected", "workaround"] = "none"
    human_decision_at: str = ""
    human_decision_actor: str = ""
    stale: bool = False
    stale_reason: str = ""
    stale_since: str = ""
    last_review_feedback: str = ""
    # HUM-07: per-task execution mode (full pipeline vs micro-tweak local rework)
    execution_mode: Literal["standard", "micro_tweak"] = "standard"
    open_tweak_order_id: str = ""
    # Frozen slice contract (contract_version/digest/frozen_at/...). Persisted
    # at plan freeze, micro-tweak and controlled revision so L3 can consume
    # one deterministic source of truth across prompts and QA.
    slice_contract: dict[str, Any] | None = None


class TaskGraphEdge(BaseModel):
    source: str
    target: str
    reason: str = "dependency"


class WaveTaskPackage(BaseModel):
    project_id: str
    spec_version: str
    # REV-05: the package is bound to the controlled revision it was planned from.
    source_revision_id: str = ""
    engine_id: str
    # Thin engine code-convention contract copied from the engine plugin
    # manifest for deterministic checks and compact program-task prompting.
    module_format: str = ""
    code_convention: str = ""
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
    audio_contract: list[AudioAssetContractItem] = Field(default_factory=list)
    # Authoritative frozen contract for backend deterministic gates and
    # whole-slice QA. Worker prompts only receive each task's trimmed
    # ``TaskSpec.minimal_context`` subset, never this full object.
    slice_contract: dict[str, Any] | None = None


class RuntimeTick(BaseModel):
    op: Literal["tick"]
    seconds: float = Field(gt=0, le=60)


class RuntimeAction(BaseModel):
    op: Literal["act"]
    action: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    payload: dict[str, str | int | float | bool | None] = Field(default_factory=dict, max_length=12)


class RuntimeAssertion(BaseModel):
    op: Literal["assert"]
    requirement_id: str = Field(min_length=1)
    criterion: str = Field(min_length=1, max_length=1200)
    path: str = Field(pattern=r"^[a-zA-Z][a-zA-Z0-9_]*(\.[a-zA-Z][a-zA-Z0-9_]*){0,5}$")
    comparison: Literal["eq", "ne", "gt", "gte", "lt", "lte"]
    expected: str | int | float | bool | None


class AcceptanceScenario(BaseModel):
    scenario_id: str
    title: str
    target_req_ids: list[str] = Field(default_factory=list)
    steps: list[str] = Field(default_factory=list)
    assertions: list[str] = Field(default_factory=list)
    forbidden_events: list[str] = Field(default_factory=list)
    runtime_steps: list[RuntimeTick | RuntimeAction | RuntimeAssertion] = Field(default_factory=list, max_length=40)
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

    @computed_field
    @property
    def allowed(self) -> bool:
        """Alias exposed to the UI/API (TWK-01: Scope Guard verdict)."""
        return self.in_scope


class SliceInspectRecord(BaseModel):
    record_id: str
    group_id: str
    anchor_id: str
    action: Literal["approve", "skip", "switch_direct", "micro_tweak", "reject"]
    note: str = ""
    scope_guard: ScopeGuardDecision | None = None
    created_at: str
    action_id: str = ""
    actor: str = ""
    snapshot_version: int = 0
    snapshot_fingerprint: str = ""
    snapshot_candidate_id: str = ""
    decision_id: str = ""
    stale: bool = False
    invalidated_reason: str = ""
    hint_presented: bool = False
    hint_text: str = ""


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
    option_id: Literal[
        "A_workaround",
        "B_revise_spec",
        "C_scope_tradeoff",
        "D_add_budget",
        "E_pause_or_stop",
    ]
    title: str
    description: str
    delta_minutes: float
    dirty_node_ids: list[str] = Field(default_factory=list)
    reusable_node_ids: list[str] = Field(default_factory=list)
    cut_node_ids: list[str] = Field(default_factory=list)
    tradeoff_note: str
    # REV-03 / BUD-03: each option states what it keeps, what it loses, its
    # acceptance requirements and the projected total cost.
    keeps: str = ""
    loses: str = ""
    requires_reacceptance: bool = False
    projected_total_minutes: float = 0.0
    new_authorized_minutes: float | None = None
    new_unlimited: bool = False
    workaround_mode: bool = False


class ControlledRevisionOrder(BaseModel):
    adjudication_case_id: str
    base_spec_version: str
    trigger: AdjudicationTrigger
    problem_statement: str
    revision_requirement: str
    affected_req_ids: list[str] = Field(default_factory=list)
    situation_summary: str
    issued_at: str
    revision_id: str = ""
    previous_spec_version: str = ""
    base_spec_sha256: str = ""
    actor: str = ""
    status: Literal["issued", "applied"] = "issued"
    applied_at: str = ""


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
    # BUD-02/03/04: explicit budget facts, never silently rewritten.
    budget: BudgetContext = Field(default_factory=BudgetContext)
    budget_scope: Literal["project", "group"] = "project"
    merged_node_ids: list[str] = Field(default_factory=list)
    authorized_at_open_minutes: float | None = None
    projected_total_at_open_minutes: float = 0.0
    # BUD-05/06: why the human is being asked again, what changed vs the last
    # approval, and any budget facts merged in while the case was already open.
    budget_inquiry_reason: str = ""
    previous_authorization_minutes: float | None = None
    new_gap_minutes: float = 0.0
    budget_updates: list[str] = Field(default_factory=list)
    parent_case_id: str = ""
    snapshot_artifact_version: int = 0
    last_updated_at: str = ""
    decision_id: str = ""
    decided_by: str = ""


class ReuseLedgerItem(BaseModel):
    spec_version: str
    adjudication_case_id: str
    dirty_node_ids: list[str]
    reused_node_ids: list[str]
    saved_minutes: float
    created_at: str


class MicroTweakOrder(BaseModel):
    """TWK-02/TWK-04: an explicit, scoped micro-tweak order bound to a snapshot."""

    order_id: str
    project_id: str
    group_id: str
    requirement_id: str
    raw_requirement: str
    spec_version: str
    revision_id: str = ""
    snapshot_version: int = 0
    snapshot_fingerprint: str = ""
    snapshot_candidate_id: str = ""
    target_disciplines: list[str] = Field(default_factory=list)
    target_task_ids: list[str] = Field(default_factory=list)
    target_asset_ids: list[str] = Field(default_factory=list)
    target_files: list[str] = Field(default_factory=list)
    write_scopes: list[str] = Field(default_factory=list)
    reason: str = ""
    actor: str = "人类导演"
    status: Literal["issued", "applied", "failed"] = "issued"
    result_classification: Literal["", "changed_in_scope", "no_change_needed", "failed"] = ""
    result_summary: str = ""
    resulting_candidate_id: str = ""
    resulting_candidate_version: int = 0
    resulting_candidate_fingerprint: str = ""
    created_at: str = ""
    completed_at: str = ""
    decision_id: str = ""
    stale: bool = False
    stale_reason: str = ""


class RevisionRecord(BaseModel):
    """REV-02/REV-05: immutable record of one controlled revision application."""

    revision_id: str
    project_id: str
    previous_spec_version: str
    new_spec_version: str
    previous_spec_sha256: str = ""
    new_spec_sha256: str = ""
    reason: str
    diff_summary: list[str] = Field(default_factory=list)
    affected_req_ids: list[str] = Field(default_factory=list)
    affected_node_ids: list[str] = Field(default_factory=list)
    affected_task_ids: list[str] = Field(default_factory=list)
    affected_asset_ids: list[str] = Field(default_factory=list)
    preserved_deliverables: list[str] = Field(default_factory=list)
    invalidated_decisions: list[str] = Field(default_factory=list)
    invalidated_scope: list[str] = Field(default_factory=list)
    reestimated_total_minutes: float = 0.0
    elapsed_minutes_before: float = 0.0
    case_id: str = ""
    actor: str = ""
    status: Literal["applied", "partial", "rejected"] = "applied"
    error: str = ""
    applied_at: str = ""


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
    applied_receipt_ids: list[str] = Field(default_factory=list)
    revision: int = 0
    # --- additive governance state ---
    budget: BudgetLedger = Field(default_factory=BudgetLedger)
    micro_tweak_orders: list[MicroTweakOrder] = Field(default_factory=list)
    applied_micro_tweak_order_ids: list[str] = Field(default_factory=list)
    revisions: list[RevisionRecord] = Field(default_factory=list)
    current_revision_id: str = ""
    execution_strategy: Literal["standard", "economy"] = "standard"
    pause_requested: bool = False
    plan_approved_at: str = ""
    plan_approved_by: str = ""
    plan_approval_spec_version: str = ""
    definition_of_done: list[str] = Field(default_factory=list)
    scope_summary: list[str] = Field(default_factory=list)
    open_question_summaries: list[str] = Field(default_factory=list)


# --- Request DTOs ---


class L2GateEngineRequest(BaseModel):
    engine_id: str = Field(..., min_length=1, max_length=60)


class L2GatePlanRequest(BaseModel):
    approved: bool = True
    slice_inspect_mode: SliceInspectMode = "dock_on_highlight"
    auto_approve_audit: bool = False
    note: str = ""
    actor: str = "人类导演"
    expected_revision: int | None = None
    client_request_id: str = ""


class L2ControlRequest(BaseModel):
    action: Literal["pause", "resume", "set_inspect_mode"]
    slice_inspect_mode: SliceInspectMode | None = None
    note: str = ""
    actor: str = "人类导演"
    expected_revision: int | None = None
    client_request_id: str = ""


class L2SliceInspectRequest(BaseModel):
    action: Literal["approve", "skip", "switch_direct", "micro_tweak", "reject"]
    tweak_request: str = ""
    note: str = ""
    target_disciplines: list[str] = Field(default_factory=list)
    target_asset_ids: list[str] = Field(default_factory=list)
    target_files: list[str] = Field(default_factory=list)
    snapshot_version: int = 0
    snapshot_fingerprint: str = ""
    actor: str = "人类导演"
    expected_revision: int | None = None
    client_request_id: str = ""
    hint_presented: bool = False


class L2OpenAdjudicationRequest(BaseModel):
    trigger: AdjudicationTrigger = "player_revision_request"
    title: str = Field(..., min_length=2, max_length=120)
    problem_statement: str = Field(..., min_length=2, max_length=2000)
    target_group_id: str = ""
    expected_revision: int | None = None
    client_request_id: str = ""


class L2AdjudicationDecideRequest(BaseModel):
    option_id: Literal[
        "A_workaround",
        "B_revise_spec",
        "C_scope_tradeoff",
        "D_add_budget",
        "E_pause_or_stop",
    ]
    decision_note: str = ""
    director_name: str = "人类导演"
    authorized_extra_minutes: float | None = None
    unlimited: bool = False
    expected_revision: int | None = None
    client_request_id: str = ""
