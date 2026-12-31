from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

L1Stage = Literal[
    "STEP0_BOUNDARY",
    "STEP1_IDEATION",
    "STEP2_SKELETON",
    "STEP3_FILL",
    "STEP4_AUDIT",
    "STEP5_REVIEW",
    "FROZEN",
]
IdeationMode = Literal["refine", "diverge"]
PillarName = Literal["gameplay", "narrative", "art", "audio"]
CardTier = Literal["green", "yellow", "red"]
FusionVerdict = Literal["compatible", "adjustable_with_constraint", "mutually_exclusive"]
HighlightKind = Literal["core_loop", "visual_tone", "key_climax", "ending_loop"]
AcceptanceStrength = Literal["hard_constraint", "adjustable_target", "polish_suggestion"]
NoteScope = Literal["global", "whiteboard", "fusion", "review", "detail"]


class HardConstraints(BaseModel):
    mode: IdeationMode = "diverge"
    reference_works: list[str] = Field(default_factory=list)
    session_duration: str = "3-5 分钟"
    art_style_lock: str = ""
    taboos: list[str] = Field(default_factory=list)
    pillar_order: list[PillarName] = Field(
        default_factory=lambda: ["gameplay", "narrative", "art", "audio"]
    )
    time_budget_minutes: float = 30.0


class WhiteboardSvg(BaseModel):
    board_id: str
    kind: Literal["concept_board", "hud_wireframe", "level_flow"]
    title: str
    svg_markup: str
    updated_at: str


class UserNote(BaseModel):
    note_id: str
    scope: NoteScope
    content: str
    status: Literal["open", "applied"] = "open"
    created_at: str
    applied_at: str = ""


class IdeationCard(BaseModel):
    card_id: str
    pillar: PillarName
    title: str
    concrete_action: str
    tradeoff_cost: str
    contrast_hook: str
    tier: CardTier
    downscale_fix: str = ""
    source_model: str = ""
    angle_name: str = ""
    is_wildcard: bool = False
    round_index: int = 1


class FusionPairVerdict(BaseModel):
    card_a_id: str
    card_b_id: str
    verdict: FusionVerdict
    reason: str
    constraint_tip: str = ""


class PillarSelection(BaseModel):
    pillar: PillarName
    locked: bool = False
    skipped: bool = False
    dealt_cards: list[IdeationCard] = Field(default_factory=list)
    eliminated_cards: list[IdeationCard] = Field(default_factory=list)
    tray_card_ids: list[str] = Field(default_factory=list)
    primary_card_id: str = ""
    fusion_results: list[FusionPairVerdict] = Field(default_factory=list)
    fusion_summary: str = ""
    locked_card_ids: list[str] = Field(default_factory=list)
    reroll_count: int = 0
    seen_angles: list[str] = Field(default_factory=list)
    prefetch_ready: bool = False


class ExperienceBeat(BaseModel):
    beat_index: int
    stage_label: str
    player_action: str
    system_feedback: str
    emotion_goal: str


class SkeletonModule(BaseModel):
    module_id: str
    name: str
    summary: str
    interaction_contract: str
    depends_on: list[str] = Field(default_factory=list)


class HighlightAnchor(BaseModel):
    anchor_id: str
    title: str
    kind: HighlightKind
    description: str
    related_module_ids: list[str] = Field(default_factory=list)
    player_check_hint: str


class ReviewTicket(BaseModel):
    ticket_id: str
    seat: Literal["player_experience", "narrative", "engineering_feasibility", "art_scope"]
    seat_label: str
    severity: Literal["blocker", "major", "minor"]
    target_module_id: str = ""
    issue: str
    suggestion: str
    pile: Literal["A", "B"] = "A"
    status: Literal["open", "accepted", "backlogged", "escalated", "resolved"] = "open"
    resolution_note: str = ""


class ConflictItem(BaseModel):
    conflict_id: str
    title: str
    left_seat: str
    left_position: str
    right_seat: str
    right_position: str
    ai_compromise: str
    pillar_rule_proposal: str
    status: Literal["open", "resolved"] = "open"
    chosen_resolution: str = ""
    resolution_mode: str = ""


class SkeletonDraft(BaseModel):
    version: str = "v0"
    pitch_10s: str = ""
    experience_beats: list[ExperienceBeat] = Field(default_factory=list)
    modules: list[SkeletonModule] = Field(default_factory=list)
    highlight_anchors: list[HighlightAnchor] = Field(default_factory=list)
    design_decisions: list[str] = Field(default_factory=list)
    frozen: bool = False


class RequirementItem(BaseModel):
    req_id: str
    category: Literal["system", "scene", "art", "audio"]
    module_id: str
    title: str
    description: str
    acceptance_strength: AcceptanceStrength = "hard_constraint"
    acceptance_criteria: str
    asset_ids: list[str] = Field(default_factory=list)


class CopywritingPack(BaseModel):
    character_roster: list[dict[str, str]] = Field(default_factory=list)
    scene_dialogues: list[dict[str, str]] = Field(default_factory=list)
    narration_briefing: str = ""
    ui_hints: list[dict[str, str]] = Field(default_factory=list)
    interaction_copy: list[dict[str, Any]] = Field(default_factory=list)


class DisciplineRestatement(BaseModel):
    discipline: Literal["system", "art", "audio", "narrative"]
    label: str
    understanding: str
    key_risks: list[str] = Field(default_factory=list)


class DetailDesignPack(BaseModel):
    master_plan_markdown: str = ""
    system_requirements: list[RequirementItem] = Field(default_factory=list)
    scene_requirements: list[RequirementItem] = Field(default_factory=list)
    art_requirements: list[RequirementItem] = Field(default_factory=list)
    audio_requirements: list[RequirementItem] = Field(default_factory=list)
    copywriting: CopywritingPack = Field(default_factory=CopywritingPack)
    numeric_constants: list[dict[str, Any]] = Field(default_factory=list)
    restatements: list[DisciplineRestatement] = Field(default_factory=list)
    golden_sparks: list[dict[str, str]] = Field(default_factory=list)


class AuditIssue(BaseModel):
    issue_id: str
    track: Literal["4A_rules", "4B_experience"]
    severity: Literal["blocker", "warning"]
    node_ref: str
    message: str
    suggestion: str
    waived: bool = False


class AuditReport(BaseModel):
    passed: bool = False
    repair_round: int = 0
    max_repair_rounds: int = 2
    circuit_broken: bool = False
    issues: list[AuditIssue] = Field(default_factory=list)
    experience_summary: str = ""


class ControlledRevisionRecord(BaseModel):
    """Traceable record of one human-authorized controlled revision (REV-01/02/03).

    ``raw_requirement`` keeps the human's original decision text verbatim: it
    must never be replaced, shortened or weakened by a model summary.  The
    alias fields (``revision_requirement`` / ``revision_summary`` / ``summary``)
    mirror the raw text for callers that adopted the L2 order naming.
    """

    revision_id: str = ""
    adjudication_case_id: str = ""
    base_spec_version: str = ""
    spec_version: str = ""
    raw_requirement: str = ""
    revision_requirement: str = ""
    revision_summary: str = ""
    summary: str = ""
    affected_req_ids: list[str] = Field(default_factory=list)
    changed_req_ids: list[str] = Field(default_factory=list)
    changed_fields: list[str] = Field(default_factory=list)
    changes: list[dict[str, str]] = Field(default_factory=list)
    model_note: str = ""
    authorized_by: str = ""
    applied_at: str = ""


class FrozenPlanBundle(BaseModel):
    project_id: str
    spec_version: str
    canonical_sha256: str
    signed_by: str
    signed_at: str
    snapshot_dir: str
    hard_constraints: HardConstraints
    pitch_10s: str
    master_plan_markdown: str
    experience_beats: list[ExperienceBeat]
    modules: list[SkeletonModule]
    highlight_anchors: list[HighlightAnchor]
    system_requirements: list[RequirementItem]
    scene_requirements: list[RequirementItem]
    art_requirements: list[RequirementItem]
    audio_requirements: list[RequirementItem]
    copywriting: CopywritingPack
    numeric_constants: list[dict[str, Any]] = Field(default_factory=list)
    restatements: list[DisciplineRestatement]
    design_decisions: list[str]
    enabled_golden_sparks: list[str] = Field(default_factory=list)
    revision_record: ControlledRevisionRecord | None = None
    revision_history: list[dict[str, str]] = Field(default_factory=list)


class L1State(BaseModel):
    stage: L1Stage = "STEP0_BOUNDARY"
    hard_constraints: HardConstraints = Field(default_factory=HardConstraints)
    whiteboards: list[WhiteboardSvg] = Field(default_factory=list)
    notes: list[UserNote] = Field(default_factory=list)
    current_pillar_index: int = 0
    pillars: dict[str, PillarSelection] = Field(default_factory=dict)
    skeleton: SkeletonDraft = Field(default_factory=SkeletonDraft)
    review_tickets: list[ReviewTicket] = Field(default_factory=list)
    conflicts: list[ConflictItem] = Field(default_factory=list)
    detail_pack: DetailDesignPack = Field(default_factory=DetailDesignPack)
    audit_report: AuditReport = Field(default_factory=AuditReport)
    frozen_bundle: FrozenPlanBundle | None = None
    revision_history: list[dict[str, str]] = Field(default_factory=list)
    revisions: list[ControlledRevisionRecord] = Field(default_factory=list)
    revision: int = 1


# --- Request & Response DTOs ---


class L1BoundaryRequest(BaseModel):
    mode: IdeationMode = "diverge"
    reference_works: list[str] = Field(default_factory=list)
    session_duration: str = "3-5 分钟"
    art_style_lock: str = ""
    taboos: list[str] = Field(default_factory=list)
    pillar_order: list[PillarName] = Field(
        default_factory=lambda: ["gameplay", "narrative", "art", "audio"]
    )
    time_budget_minutes: float = Field(default=30.0, ge=3.0, le=480.0)


class L1NoteCreateRequest(BaseModel):
    scope: NoteScope = "global"
    content: str = Field(..., min_length=1, max_length=1000)


class L1DealRequest(BaseModel):
    pillar: PillarName | None = None
    redraw: bool = False


class L1TrayUpdateRequest(BaseModel):
    pillar: PillarName
    card_ids: list[str]


class L1FuseRequest(BaseModel):
    pillar: PillarName
    primary_card_id: str = ""


class L1LockPillarRequest(BaseModel):
    pillar: PillarName
    card_ids: list[str] = Field(default_factory=list)
    primary_card_id: str = ""
    next_pillar: PillarName | None = None
    skip: bool = False


class L1UnlockPillarRequest(BaseModel):
    pillar: PillarName


class L1ResolveReviewRequest(BaseModel):
    ticket_actions: dict[str, Literal["accepted", "backlogged", "escalated"]] = Field(
        default_factory=dict
    )
    conflict_decisions: dict[str, dict[str, str]] = Field(default_factory=dict)


class L1AuditRepairRequest(BaseModel):
    mode: Literal["auto_repair", "manual_waive", "manual_edit", "fix_issue"] = "auto_repair"
    waive_issue_ids: list[str] = Field(default_factory=list)
    issue_ids: list[str] = Field(default_factory=list)
    manual_edits: dict[str, str] = Field(default_factory=dict)


class L1FreezeRequest(BaseModel):
    director_name: str = Field(default="人类导演", min_length=1, max_length=60)
    enabled_golden_sparks: list[str] = Field(default_factory=list)


class L1ApplyRevisionRequest(BaseModel):
    adjudication_case_id: str
    base_spec_version: str
    # Legacy alias for the human requirement; may be omitted when
    # ``raw_requirement`` / ``revision_requirement`` is supplied directly.
    revision_summary: str = ""
    affected_req_ids: list[str] = Field(default_factory=list)
    director_name: str = "人类导演"
    # REV-01: raw human requirement as ruled in adjudication.  When supplied it
    # is authoritative and ``revision_summary`` is only a legacy alias.
    raw_requirement: str = ""
    revision_requirement: str = ""
