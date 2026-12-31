from __future__ import annotations

from enum import Enum
from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, ConfigDict, Field, field_validator


class DeliberationError(Exception):
    """第一层讨论层统一结构化错误，携带确定性错误码与上下文细节。"""

    def __init__(self, code: str, message: str, details: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}

    def to_dict(self) -> Dict[str, Any]:
        return {"error_code": self.code, "message": self.message, "details": self.details}


# ---------------------------------------------------------------------------
# 通用枚举
# ---------------------------------------------------------------------------

ScopeTier = Literal["micro_2d", "indie_stylized_2d", "indie_light_25d"]
PillarName = Literal["narrative", "gameplay", "art", "audio"]
IdeationMode = Literal["diverge", "refine"]
NarrativeWeightTier = Literal["NARRATIVE_HEAVY", "LORE_LIGHT_ATMOSPHERE"]
FocusTier = Literal["ANCHOR", "FLOW", "UTILITY"]
OnboardingPhase = Literal["first_5min", "early", "mid", "climax"]
SizeHint = Literal["S", "M", "L"]
DisciplineName = Literal["system", "narrative", "art", "audio"]
ReviewerRole = Literal["commercial_player", "narrative", "tech", "art"]


class DeliberationStage(str, Enum):
    """讨论层全流程状态（与 Step 0 ~ Step 5 严格对齐）。"""

    STEP0_BOUNDARY = "STEP0_BOUNDARY"
    STEP1_CARD_PICK = "STEP1_CARD_PICK"
    STEP1_FUSION_CONFIRM = "STEP1_FUSION_CONFIRM"
    STEP2_SKELETON_REVIEW = "STEP2_SKELETON_REVIEW"
    STEP2_HUMAN_CHOICE = "STEP2_HUMAN_CHOICE"
    STEP2_FROZEN = "STEP2_FROZEN"
    STEP3_FILLED = "STEP3_FILLED"
    STEP4_AUDITED = "STEP4_AUDITED"
    STEP5_AWAITING_SIGNOFF = "STEP5_AWAITING_SIGNOFF"
    FROZEN = "FROZEN"


# ---------------------------------------------------------------------------
# Step 0 · 轻量定界入口
# ---------------------------------------------------------------------------


class ExplicitAnchor(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str
    value: str
    source_quote: str


class Step0FormInput(BaseModel):
    """路径 A：极简表单，或路径 B：纯自然语言灵感段落（支持自动推断发散模式与支柱权重）。"""

    model_config = ConfigDict(extra="forbid")

    project_id: str = ""
    project_name: str = ""
    input_mode: Literal["form", "natural_language"] = "natural_language"
    seed_idea: str = ""
    negatives: List[str] = Field(default_factory=list)
    scope_tier: ScopeTier = "indie_stylized_2d"
    lead_pillars: Optional[List[PillarName]] = None
    ideation_mode: Literal["auto", "diverge", "refine"] = "auto"
    reference_or_parent_project: Optional[str] = None
    preferred_engine_plugin: Optional[str] = None
    target_dev_hours: Optional[float] = Field(default=None, ge=1.0, le=2000.0)
    zero_player_text: Optional[bool] = None
    sandbox_no_win_loss: bool = False
    raw_paragraph: str = ""


class Step0Boundary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: str = "step0_boundary/v2.1"
    project_id: str
    project_name: str = ""
    input_mode: Literal["form", "natural_language"] = "form"
    seed_idea: str
    negatives: List[str] = Field(default_factory=list)
    scope_tier: ScopeTier
    lead_pillars: List[PillarName]
    derived_pillars: List[PillarName]
    narrative_weight_tier: NarrativeWeightTier
    ideation_mode: IdeationMode = "diverge"
    reference_or_parent_project: Optional[str] = None
    preferred_engine_plugin: Optional[str] = None
    target_dev_hours: Optional[float] = Field(default=None, ge=1.0, le=2000.0)
    zero_player_text: bool = False
    sandbox_no_win_loss: bool = False
    explicit_anchors: List[ExplicitAnchor] = Field(default_factory=list)
    open_slots_for_step1: List[str] = Field(default_factory=list)
    hard_flaw_passed: bool = True


# ---------------------------------------------------------------------------
# Step 1 · 纯角度自由抽卡、玩法骨架绑定与硬融合
# ---------------------------------------------------------------------------


class AngleCard(BaseModel):
    model_config = ConfigDict(extra="forbid")

    angle_id: str
    dimension: str = ""
    name: str
    prompt_hint: str
    is_wildcard: bool = False


class IdeaCard(BaseModel):
    """1A 产出的极简玩法卡片（≤220字，不限脑洞内容，只卡三句玩法骨架）。"""

    model_config = ConfigDict(extra="forbid")

    card_id: str
    pillar: PillarName
    provider_tag: str
    angle_id: str
    dimension: str = ""
    angle_name: str
    is_wildcard: bool = False
    card_role_hint: Literal["main", "rule_mutator", "flavor_plugin"] = "main"
    title: str
    pitch: str = ""                   # 卡面正面完整一段话想法（不拆条条框框、不截断，一眼读完）
    core_verb: str                    # 详情拆解：玩家手头在干嘛（具体可操作动作）
    tension_tradeoff: str             # 详情拆解：最爽或最纠结的那一下（博弈代价与风险）
    angle_hook: str                   # 详情拆解：换这个角度带来的反差钩子
    # 1B 判官集中算账回填字段
    feasibility: Literal["PENDING", "GREEN", "YELLOW", "RED"] = "PENDING"
    target_audience: str = ""
    ten_sec_hook: str = ""
    screen_note: str = ""
    yellow_shrink_plan: Optional[str] = None
    destroyed_by_guard: bool = False


class FusionPairResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pair: List[str]
    verdict: Literal["COMPATIBLE", "ADAPTABLE", "INCOMPATIBLE"]
    reason: str
    adaptation_constraint: Optional[str] = None


class FusionCheckResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: str = "fusion_check/v2.2"
    pillar: PillarName
    fusion_mode: str = "layered"
    primary_card_id: Optional[str] = None
    selected_card_ids: List[str]
    overall: Literal["COMPATIBLE", "ADAPTABLE", "INCOMPATIBLE"]
    pair_results: List[FusionPairResult] = Field(default_factory=list)
    confirmed_constraints: List[str] = Field(default_factory=list)
    synthesized_title: str = ""
    synthesized_pitch: str = ""
    role_breakdown: List[Dict[str, str]] = Field(default_factory=list)


class PillarIdeationState(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pillar: PillarName
    reroll_count: int = 0
    cards: List[IdeaCard] = Field(default_factory=list)
    destroyed_red_ids: List[str] = Field(default_factory=list)
    # 本维度专属：跨 Roll 挑进融合区的候选牌、最终锁定的牌、本维度已看视角（彼此独立不污染下一维度）
    tray_cards: List[IdeaCard] = Field(default_factory=list)
    locked_cards: List[IdeaCard] = Field(default_factory=list)
    seen_angle_ids: List[str] = Field(default_factory=list)
    selected_main_id: Optional[str] = None
    selected_sub_ids: List[str] = Field(default_factory=list)
    fusion_check: Optional[FusionCheckResult] = None
    locked: bool = False
    locked_summary: str = ""


# ---------------------------------------------------------------------------
# Step 2 · 唯一双主干游戏树骨架 + 五方常驻版本改稿收敛制
# ---------------------------------------------------------------------------


class PillarBrief(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pillar: PillarName
    author_role: str
    statements: List[str] = Field(default_factory=list)


class SharedEntityDef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entity_id: str
    name: str
    role_summary: str = ""


class SymbolStateSkeleton(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    value_type: str
    owner_sys: str
    meaning: str


class SymbolEventSkeleton(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    owner_sys: str
    meaning: str


class SymbolInputSkeleton(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    owner_sys: str
    description: str


class SymbolRegistry(BaseModel):
    """Step 2 冻结的全局符号签名表，确保 Step 3A 多系统真并行零命名漂移。"""

    model_config = ConfigDict(extra="forbid")

    states: List[SymbolStateSkeleton] = Field(default_factory=list)
    events: List[SymbolEventSkeleton] = Field(default_factory=list)
    inputs: List[SymbolInputSkeleton] = Field(default_factory=list)


class RootLocks(BaseModel):
    model_config = ConfigDict(extra="forbid")

    commercial_positioning: str
    ten_sec_store_pitch: str
    core_experience_promise: str
    shared_entities: List[SharedEntityDef] = Field(default_factory=list)
    system_global_constraints: Dict[str, Any] = Field(default_factory=dict)
    narrative_global_constraints: Dict[str, Any] = Field(default_factory=dict)
    art_global_constraints: Dict[str, Any] = Field(default_factory=dict)
    audio_global_constraints: Dict[str, Any] = Field(default_factory=dict)


class SystemSkeletonNode(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sys_id: str                       # e.g. "SYS-001"
    tree_path: str                    # e.g. "SYSTEMS/SYS-001"
    gdd_id: str                       # 1:1 映射，如 "GDD-M01"
    title: str
    pillar_origin: PillarName
    priority: Literal["P0", "P1", "P2"] = "P0"
    focus_tier: FocusTier = "FLOW"
    onboarding_phase: OnboardingPhase = "first_5min"
    concept_count: int = 1
    brief_goal: str = ""
    needs_common_ui_art: bool = True
    needs_common_sfx: bool = True


class WorldSceneLeaf(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scene_id: str
    tree_path: str                    # e.g. "WORLD/A_river_ferry/A1_drink_water"
    title: str
    linked_gdd_refs: List[str] = Field(default_factory=list)
    lead_discipline: Literal["narrative", "art"] = "narrative"
    onboarding_phase: OnboardingPhase = "first_5min"
    needs: Dict[DisciplineName, bool] = Field(
        default_factory=lambda: {"system": True, "narrative": True, "art": True, "audio": True}
    )
    delta_brief: str = ""


class WorldRegionNode(BaseModel):
    model_config = ConfigDict(extra="forbid")

    region_id: str
    tree_path: str                    # e.g. "WORLD/A_river_ferry"
    title: str
    shared_kit_summary: str = ""
    shared_npc_pool: List[str] = Field(default_factory=list)
    region_bgm_summary: str = ""
    leaves: List[WorldSceneLeaf] = Field(default_factory=list)


class GameTreeSkeleton(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: str = "game_tree_skeleton/v2.1"
    version: str = "v0"               # v0 | v1 | v2
    milestone_scope: str = "vertical_slice_act1"
    pillar_brief: Optional[PillarBrief] = None
    root: RootLocks
    core_loop_overview: str = ""
    symbol_registry: SymbolRegistry = Field(default_factory=SymbolRegistry)
    systems: List[SystemSkeletonNode] = Field(default_factory=list)
    world_regions: List[WorldRegionNode] = Field(default_factory=list)


class ChangeProposalItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    proposal_id: str
    reviewer_role: ReviewerRole
    severity: Literal["HARD_CONSTRAINT", "DESIGN_SUGGESTION"]
    target_tree_paths: List[str]
    failure_reason: str
    proposed_alternative: str


class ReviewerSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: str = "change_proposal/v2.1"
    skeleton_version: str
    reviewer_role: ReviewerRole
    verdict: Literal["PASS", "PROPOSE_CHANGES"]
    proposals: List[ChangeProposalItem] = Field(default_factory=list)


class PileADecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    proposal_id: str
    action: Literal["ACCEPT", "REJECT_TO_BACKLOG", "ESCALATE_TO_PILE_B"]
    lead_note: str = ""


class HumanABOption(BaseModel):
    model_config = ConfigDict(extra="forbid")

    option_id: Literal["A", "B"]
    label: str
    tradeoff: str
    resulting_decision: str


class ConflictItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    conflict_id: str
    target_tree_paths: List[str]
    involved_roles: List[str]
    competing_proposals: List[str]
    triage_reason: str = ""
    status: Literal["OPEN", "AWAITING_HUMAN_AB", "RESOLVED"] = "OPEN"
    exit_type: Optional[Literal["COMPROMISE_THIRD_WAY", "PILLAR_WEIGHT_RULING", "HUMAN_AB_CHOICE"]] = None
    rounds_used: int = 0
    final_decision: str = ""
    all_parties_bottom_line_safe: bool = False
    adr_ref: Optional[str] = None
    human_ab_options: List[HumanABOption] = Field(default_factory=list)
    chosen_human_option: Optional[Literal["A", "B"]] = None


class DiffChangeRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_tree_paths: List[str]
    source_ref: str                   # proposal_id or conflict_id
    summary: str


class SkeletonDiffReview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    from_version: str
    to_version: str
    changes: List[DiffChangeRecord] = Field(default_factory=list)
    blast_radius_summary: List[str] = Field(default_factory=list)
    reviewer_verdicts: Dict[str, Literal["OK", "NEW_CONFLICT", "HARD_CONSTRAINT_UNFIXED"]] = Field(
        default_factory=dict
    )
    notes: Dict[str, str] = Field(default_factory=dict)


class AdrEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: str = "adr/v1"
    adr_id: str
    created_at: str
    status: Literal["ACCEPTED", "SUPERSEDED"] = "ACCEPTED"
    trigger: str
    context: str
    decision: str
    rationale: str
    impacted_refs: List[str] = Field(default_factory=list)


class CanonFactEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    canon_id: str
    category: str
    name: str
    immutable_facts: List[str] = Field(default_factory=list)


class BacklogIdea(BaseModel):
    model_config = ConfigDict(extra="forbid")

    idea_id: str
    kind: Literal["GOLDEN_SPARK", "NORMAL"] = "NORMAL"
    source_tag: str
    text: str
    scope_cost: str = ""
    adopted_by_human: bool = False


class Step2State(BaseModel):
    model_config = ConfigDict(extra="forbid")

    current_skeleton: Optional[GameTreeSkeleton] = None
    revision_count: int = 0
    submissions: List[ReviewerSubmission] = Field(default_factory=list)
    pile_a_proposals: List[ChangeProposalItem] = Field(default_factory=list)
    pile_a_decisions: List[PileADecision] = Field(default_factory=list)
    pile_b_conflicts: List[ConflictItem] = Field(default_factory=list)
    diff_reviews: List[SkeletonDiffReview] = Field(default_factory=list)
    frozen_skeleton: Optional[GameTreeSkeleton] = None
    # 圆桌评审容错：记录本轮未能返回的评审员与错误原因（可单独重试），以及最近一次流程错误
    failed_reviewers: List[str] = Field(default_factory=list)
    review_errors: Dict[str, str] = Field(default_factory=dict)
    last_error: str = ""


# ---------------------------------------------------------------------------
# Step 3 · 沿同一棵双主干树单遍填充（源节点数据结构，持久化于 .deliberation/）
# ---------------------------------------------------------------------------


class DeliverableDraft(BaseModel):
    """通用单条工种需求草稿（保留在树源节点中，3C Tree Reduce 确定性装配）。"""

    model_config = ConfigDict(extra="forbid")

    req_id: str
    discipline: DisciplineName
    tree_path: str
    title: str
    linked_gdd_ref: str
    priority: Literal["P0", "P1", "P2"] = "P0"
    size_hint: SizeHint = "M"
    # System-specific
    inputs: List[str] = Field(default_factory=list)
    business_rules: List[str] = Field(default_factory=list)
    edge_cases: List[str] = Field(default_factory=list)
    exposed_state_ids: List[Dict[str, str]] = Field(default_factory=list)
    emitted_event_ids: List[Dict[str, str]] = Field(default_factory=list)
    # Content-specific (NAR / ART / AUD)
    linked_state_ids: List[str] = Field(default_factory=list)
    trigger_event_ids: List[str] = Field(default_factory=list)
    canon_refs: List[str] = Field(default_factory=list)
    reuse_group: Optional[str] = None
    deliverable_spec: str = ""
    acceptance_criteria: List[str] = Field(default_factory=list)

    @field_validator(
        "inputs",
        "business_rules",
        "edge_cases",
        "exposed_state_ids",
        "emitted_event_ids",
        "linked_state_ids",
        "trigger_event_ids",
        "canon_refs",
        "acceptance_criteria",
        mode="before",
    )
    @classmethod
    def _coerce_null_lists(cls, value: Any) -> Any:
        return [] if value is None else value

    @field_validator("acceptance_criteria", mode="before")
    @classmethod
    def _normalize_acceptance_criteria(cls, value: Any) -> Any:
        if value is None:
            return []
        if not isinstance(value, (list, tuple)):
            return value
        normalized: List[str] = []
        for item in value:
            if isinstance(item, str):
                normalized.append(item)
            elif isinstance(item, (list, tuple)):
                parts = [str(p).strip() for p in item if p is not None and str(p).strip()]
                if not parts:
                    continue
                if len(parts) == 1:
                    normalized.append(parts[0])
                else:
                    tag = parts[0]
                    body = " ".join(parts[1:])
                    normalized.append(f"{tag} {body}" if (tag.startswith("[") and tag.endswith("]")) else f"[{tag}] {body}")
            elif isinstance(item, dict):
                tag = str(
                    item.get("strength")
                    or item.get("level")
                    or item.get("tag")
                    or item.get("kind")
                    or ""
                ).strip()
                body = str(
                    item.get("text")
                    or item.get("criterion")
                    or item.get("description")
                    or item.get("desc")
                    or item.get("message")
                    or ""
                ).strip()
                if tag and body:
                    normalized.append(f"{tag} {body}" if (tag.startswith("[") and tag.endswith("]")) else f"[{tag}] {body}")
                elif body:
                    normalized.append(body)
                elif tag:
                    normalized.append(tag)
                else:
                    normalized.append(str(item))
            elif item is not None:
                normalized.append(str(item))
        return normalized


class SystemNodeFill(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sys_id: str
    tree_path: str
    gdd_id: str
    anchor_heading: str
    entry_trigger: str
    core_rules: str
    win_exit: str
    fail_exit: str
    experience_intent: str
    acceptance_oracle: str
    anchor_polish_note: str = ""
    system_deliverable: DeliverableDraft
    common_deliverables: List[DeliverableDraft] = Field(default_factory=list)

    @field_validator("common_deliverables", mode="before")
    @classmethod
    def _coerce_null_lists(cls, value: Any) -> Any:
        return [] if value is None else value


class WorldSceneFill(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scene_id: str
    tree_path: str
    linked_gdd_refs: List[str] = Field(default_factory=list)
    # 第 1 拍：牵头方 5 行情绪节拍卡
    emotion_beats: List[str] = Field(default_factory=list)
    # 第 2 拍：唤醒工种并行产出的场景绑定需求
    deliverables: List[DeliverableDraft] = Field(default_factory=list)
    skipped_disciplines: Dict[str, str] = Field(default_factory=dict)

    @field_validator("linked_gdd_refs", "emotion_beats", "deliverables", mode="before")
    @classmethod
    def _coerce_null_lists(cls, value: Any) -> Any:
        return [] if value is None else value


class SystemInteractionRuleDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pair: List[str]
    concurrent_trigger: str
    resolution_rule: str

    @field_validator("pair", mode="before")
    @classmethod
    def _coerce_null_lists(cls, value: Any) -> Any:
        return [] if value is None else value


class UnderstandingEchoDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    summary: str
    anti_examples: List[str] = Field(default_factory=list)

    @field_validator("anti_examples", mode="before")
    @classmethod
    def _coerce_null_lists(cls, value: Any) -> Any:
        return [] if value is None else value


class Step3State(BaseModel):
    model_config = ConfigDict(extra="forbid")

    system_fills: Dict[str, SystemNodeFill] = Field(default_factory=dict)
    world_fills: Dict[str, WorldSceneFill] = Field(default_factory=dict)
    system_interaction_matrix: List[SystemInteractionRuleDraft] = Field(default_factory=list)
    understanding_echoes: Dict[DisciplineName, UnderstandingEchoDraft] = Field(default_factory=dict)
    # 3C 归并产物草稿（可直接落盘为 Handoff Bundle）
    reduced_master_gdd_md: str = ""
    reduced_gdd_index: Dict[str, Any] = Field(default_factory=dict)
    reduced_requirements: Dict[DisciplineName, Dict[str, Any]] = Field(default_factory=dict)

    @field_validator("system_interaction_matrix", mode="before")
    @classmethod
    def _coerce_null_lists(cls, value: Any) -> Any:
        return [] if value is None else value


# ---------------------------------------------------------------------------
# Step 4 · 写后硬规则审计与体验体检
# ---------------------------------------------------------------------------


class AuditIssue(BaseModel):
    model_config = ConfigDict(extra="forbid")

    issue_id: str
    symbol: str = ""
    layer: Literal["4A_MECHANICAL", "4B_EXPERIENCE"]
    code: str
    severity: Literal["BLOCKING", "WARNING"] = "BLOCKING"
    target_tree_path: str
    message: str
    suggested_fix: str = ""


class Step4AuditReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    round_index: int = 1
    mechanical_checks: Dict[str, bool] = Field(default_factory=dict)
    first_5min_new_concepts: int = 0
    anchor_module_count: int = 0
    issues: List[AuditIssue] = Field(default_factory=list)
    passed: bool = False
    fuse_tripped_for_human: bool = False
    auditor_notes: str = ""


# ---------------------------------------------------------------------------
# Step 5 & Delta RFC · 导演终审、冻结包与项目会话
# ---------------------------------------------------------------------------


class DirectorSignoff(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["PENDING", "APPROVED"] = "PENDING"
    approved_by: str = ""
    approved_at: str = ""
    note: str = ""


class PitchAlignment(BaseModel):
    """人类导演对「游戏速览」短简介的核对状态：先对信息，再继续细审。"""

    model_config = ConfigDict(extra="forbid")

    status: Literal["PENDING", "CONFIRMED", "NEEDS_ADJUSTMENT"] = "PENDING"
    feedback: str = ""
    updated_at: str = ""


class HumanNote(BaseModel):
    """人类随时写下的想法 / 修改意见：带入后续 L1 生成，并在白板设计图上作为批注显示。"""

    model_config = ConfigDict(extra="forbid")

    note_id: str
    text: str
    target: str = "general"  # general | design_board | step1_fusion | step2 | step3 ...
    stage: str = ""
    status: Literal["OPEN", "APPLIED"] = "OPEN"
    created_at: str = ""
    applied_in: str = ""
    applied_at: str = ""


class DeltaRfcInput(BaseModel):
    """兼容 Layer 2 导出的 change_request.yaml（v1 与 v2）。"""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["change_request/v1", "change_request/v2"] = "change_request/v1"
    request_id: str
    project_id: str
    base_spec_version: str
    trigger_source: Literal[
        "playtest_feedback", "visual_first_frame", "scope_cut", "new_chapter",
        "l1_contradiction_ccr", "verification_escalation",
    ]
    impacted_req_ids: List[str] = Field(default_factory=list)
    problem_statement: str
    requested_delta: str
    delta_tier: Literal["TIER_A_LOCAL_TUNING", "TIER_B_CHAPTER_EXTEND", "TIER_C_CORE_PIVOT"] = "TIER_A_LOCAL_TUNING"
    # change_request/v2 optional bidirectional capability baseline fields (v2.4 §7.1)
    escalation_context: Optional[Dict[str, Any]] = None
    proven_capabilities: List[Dict[str, Any]] = Field(default_factory=list)
    unachievable_or_conflicting: List[Dict[str, Any]] = Field(default_factory=list)
    capability_boundary: Optional[Dict[str, Any]] = None
    l2_adjustment_history: List[Dict[str, Any]] = Field(default_factory=list)
    recommended_l1_options: List[Dict[str, Any]] = Field(default_factory=list)


class DeliberationSession(BaseModel):
    """讨论层项目的唯一事实源（原子写入 .deliberation/<project_id>/session.json）。"""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = "deliberation_session/v2.1"
    project_id: str
    project_name: str = ""
    spec_version: str = "v1.0.0"
    parent_version: Optional[str] = None
    active_change_request_id: Optional[str] = None
    active_delta_tier: Optional[Literal["TIER_A_LOCAL_TUNING", "TIER_B_CHAPTER_EXTEND", "TIER_C_CORE_PIVOT"]] = None
    stage: DeliberationStage = DeliberationStage.STEP0_BOUNDARY
    created_at: str = ""
    updated_at: str = ""

    boundary: Optional[Step0Boundary] = None
    active_pillar_index: int = 0
    pillar_states: List[PillarIdeationState] = Field(default_factory=list)
    # 逐轮渐进式挑牌卡槽状态（支持跨轮次、跨维度收入卡槽并自由选择 1~3 张进行融合）
    draft_round: int = 1
    active_draw_pillar: Optional[PillarName] = None
    drafted_cards: List[IdeaCard] = Field(default_factory=list)
    tray_fusion_check: Optional[FusionCheckResult] = None
    draft_constraints: List[str] = Field(default_factory=list)
    seen_angle_ids: List[str] = Field(default_factory=list)
    step2: Step2State = Field(default_factory=Step2State)
    step3: Step3State = Field(default_factory=Step3State)
    step4_reports: List[Step4AuditReport] = Field(default_factory=list)
    step4_patch_rounds: int = 0

    canon_entries: List[CanonFactEntry] = Field(default_factory=list)
    adr_entries: List[AdrEntry] = Field(default_factory=list)
    backlog_ideas: List[BacklogIdea] = Field(default_factory=list)

    signoff: DirectorSignoff = Field(default_factory=DirectorSignoff)
    pitch_alignment: PitchAlignment = Field(default_factory=PitchAlignment)
    human_notes: List[HumanNote] = Field(default_factory=list)
    frozen_handoff_dir: Optional[str] = None
    frozen_canonical_sha256: Optional[str] = None
    last_diff_summary: Optional[Dict[str, Any]] = None
    last_event_seq: int = 0
