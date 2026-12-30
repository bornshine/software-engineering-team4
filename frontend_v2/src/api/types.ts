// Strict 1:1 snake_case TypeScript mirror of backend/app/models/*.py & backend/app/errors.py

export type ExecutionMode = "real" | "mock";
export type LayerName = "l1" | "l2" | "l3";
export type SseFrameType = "overview" | "layer_sync" | "event" | "stream_delta";

export type AttentionKind =
  | "gate_engine"
  | "gate_plan"
  | "highlight_slice_inspect"
  | "l2_adjudication"
  | "model_failure"
  | "l3_manual_review"
  | "gate_release";

export interface ErrorEnvelope {
  code: string;
  title: string;
  meaning: string;
  action: string;
  layer: string;
  retryable: boolean;
  details: Record<string, unknown>;
}

export interface HealthResponse {
  status: "ok";
  service: string;
  version: string;
  api_prefix: string;
  db_ready: boolean;
  engine_count: number;
  model_count: number;
}

export interface ErrorCatalogEntry {
  code: string;
  title: string;
  meaning: string;
  action: string;
  layer: string;
  retryable: boolean;
  status_code: number;
}

export interface ErrorCatalogResponse {
  items: ErrorCatalogEntry[];
}

export interface AttentionItem {
  item_id: string;
  kind: AttentionKind;
  layer: string;
  blocking: boolean;
  title: string;
  summary: string;
  payload: Record<string, unknown>;
  created_at: string;
}

export interface ActiveJobInfo {
  job_id: string;
  layer: string;
  operation: string;
  actor: string;
  started_at: string;
}

export interface ProjectSummary {
  project_id: string;
  project_name: string;
  idea_text: string;
  execution_mode: ExecutionMode;
  time_budget_minutes: number;
  current_layer: LayerName;
  status: string;
  progress_percent: number;
  l1_stage: string;
  l2_status: string;
  l3_status: string;
  selected_engine: string;
  pending_attention_count: number;
  created_at: string;
  updated_at: string;
}

export interface ProjectOverview {
  project_id: string;
  project_name: string;
  idea_text: string;
  execution_mode: ExecutionMode;
  time_budget_minutes: number;
  current_layer: LayerName;
  status: string;
  progress_percent: number;
  elapsed_minutes: number;
  estimated_remaining_minutes: number;
  is_running: boolean;
  active_actor: string;
  active_operation: string;
  active_job: ActiveJobInfo | null;
  l1_stage: string;
  l1_revision: number;
  l2_status: string;
  l2_revision: number;
  l3_status: string;
  l3_revision: number;
  selected_engine: string;
  slice_inspect_mode: SliceInspectMode;
  preview_ready: boolean;
  preview_url: string;
  preview_key: string;
  verdict_truth: VerdictTruth;
  attention_items: AttentionItem[];
  created_at: string;
  updated_at: string;
}

export interface ProjectCreateRequest {
  project_name: string;
  idea_text: string;
  execution_mode?: ExecutionMode;
  time_budget_minutes?: number;
  art_style_lock?: string;
  session_duration?: string;
  reference_works?: string[];
  taboos?: string[];
}

export interface ProjectListResponse {
  items: ProjectSummary[];
}

export interface DeleteProjectResponse {
  deleted: boolean;
  project_id: string;
}

export interface EventRecord {
  event_id: number;
  project_id: string;
  layer: string;
  kind: string;
  actor: string;
  title: string;
  message: string;
  payload: Record<string, unknown>;
  created_at: string;
}

export interface EventListResponse {
  project_id: string;
  items: EventRecord[];
}

export interface ScreenSnapshotResponse {
  overview: ProjectOverview;
  l1_stage: string;
  l2_status: string;
  l3_status: string;
  highlight_anchors: HighlightAnchor[];
  dag_nodes: TaskGraphNode[];
  dag_edges: TaskGraphEdge[];
  recent_events: EventRecord[];
  artifact_count: number;
  merged_group_count: number;
  total_group_count: number;
}

export interface RetryModelAttentionRequest {
  slot?: string | null;
}

export interface RetryModelAttentionResponse {
  project_id: string;
  item_id: string;
  switched_slot: string;
  new_model_id: string;
  probe_ok: boolean;
  message: string;
  overview: ProjectOverview;
}

// --- SSE Frame Payloads ---

export interface SseLayerSyncPayload {
  layer: LayerName;
  revision: number;
}

export interface SseStreamDeltaPayload {
  layer: string;
  track: string;
  label: string;
  progress: number;
  detail: string;
  active_actor: string;
  timestamp: string;
}

// --- LLM Model Pool (backend/app/models/llm.py) ---

export type CapabilitySlot =
  | "architect"
  | "creative_review"
  | "system_code"
  | "content_design"
  | "independent_qa"
  | "fast_utility";

export type ReservedSlot = "image_gen";

export type RoutingStrategy =
  | "balanced_cross_family"
  | "quality_first"
  | "fast_budget"
  | "single_model";

export type TransportKind = "http" | "cli";

export type ProviderKind =
  | "openai"
  | "gemini"
  | "anthropic"
  | "deepseek"
  | "ollama"
  | "lmstudio"
  | "custom_openai"
  | "cli";

export interface ModelEntry {
  model_id: string;
  display_name: string;
  provider: ProviderKind;
  family: string;
  transport: TransportKind;
  model_name: string;
  base_url: string;
  api_key_env: string;
  custom_base_url: boolean;
  custom_api_key_env: boolean;
  cli_command: string;
  cli_args: string[];
  enabled: boolean;
  supports_vision: boolean;
  supports_json_mode: boolean;
  max_output_tokens: number;
  timeout_sec: number;
  quality_tier: number;
  speed_tier: number;
  capabilities: CapabilitySlot[];
  key_present: boolean;
  cooldown_until: string;
  last_probe_ok: boolean | null;
  last_probe_latency_ms: number | null;
  last_probe_error: string;
  last_probed_at?: string;
  origin?: "builtin" | "discovered" | "manual";
  source_name?: string;
}

export interface ModelSourceStatus {
  source_id: string;
  name: string;
  kind: "local_http" | "custom_http" | "cli" | "cloud_env";
  online: boolean;
  endpoint: string;
  model_count: number;
  detail: string;
}

export interface SlotBindings {
  architect: string;
  creative_review: string;
  system_code: string;
  content_design: string;
  independent_qa: string;
  fast_utility: string;
  image_gen: string;
}

export interface ModelPoolConfig {
  strategy: RoutingStrategy;
  cross_family_isolated: boolean;
  cross_family_warning: string;
  image_gen_enabled: boolean;
  slots: SlotBindings;
  entries: ModelEntry[];
  custom_endpoints?: string[];
  sources?: ModelSourceStatus[];
  last_scanned_at?: string;
  config_path: string;
}

export interface ModelPoolUpdateRequest {
  strategy?: RoutingStrategy | null;
  slots?: SlotBindings | null;
  entries?: ModelEntry[] | null;
  custom_endpoints?: string[];
}

export interface ModelEntryUpsertRequest {
  entry: ModelEntry;
}

export interface ModelDeleteResponse {
  deleted: boolean;
  model_id: string;
  pool: ModelPoolConfig;
}

export interface RoutingStrategyRequest {
  strategy: RoutingStrategy;
  single_model_id?: string;
}

export interface ModelScanRequest {
  custom_endpoints?: string[];
  allow_cli?: boolean;
  allow_local_gateways?: boolean;
}

export interface ModelScanResponse {
  discovered_count: number;
  discovered_ids: string[];
  sources?: ModelSourceStatus[];
  notes: string[];
  pool: ModelPoolConfig;
}

export interface ModelProbeRequest {
  model_ids?: string[];
  disable_failed?: boolean;
  deep_probe?: boolean;
}

export interface ModelProbeSummary {
  total: number;
  ok: number;
  fail: number;
}

export interface ModelProbeItem {
  model_id: string;
  ok: boolean;
  latency_ms: number;
  message: string;
}

export interface ModelProbeResponse {
  results: ModelProbeItem[];
  summary?: ModelProbeSummary;
  pool: ModelPoolConfig;
}

export interface ModelStatItem {
  model_id: string;
  slot: string;
  total_calls: number;
  first_pass_successes: number;
  avg_latency_sec: number;
  first_pass_rate: number;
  last_error: string;
  updated_at: string;
}

export interface ModelStatsResponse {
  items: ModelStatItem[];
}

// --- Engine Plugins (backend/app/models/engine.py) ---

export interface EngineManifest {
  plugin_id: string;
  display_name: string;
  platform: string;
  language: string;
  renderer: string;
  supported_assets: string[];
  requires_mcp: boolean;
  source: "builtin" | "local_external" | "env_external";
  description: string;
}

export interface EnvDetectionResult {
  plugin_id: string;
  ready: boolean;
  cli_found: boolean;
  cli_path: string;
  cli_version: string;
  headless_browser_found: boolean;
  headless_browser_path: string;
  mcp_required: boolean;
  mcp_connected: boolean;
  mcp_note: string;
  issues: string[];
}

export interface AssetPluginInfo {
  plugin_id: string;
  display_name: string;
  kind: "svg_vector" | "wav_synth" | "image_gen_slot";
  enabled: boolean;
  description: string;
}

export interface EngineCatalogItem {
  manifest: EngineManifest;
  detection: EnvDetectionResult;
}

export interface EngineListResponse {
  engines: EngineCatalogItem[];
  asset_plugins: AssetPluginInfo[];
}

export interface EngineScaffoldRequest {
  plugin_id: string;
  display_name: string;
  language?: string;
  platform?: string;
}

export interface EngineScaffoldResponse {
  plugin_id: string;
  plugin_dir: string;
  files_created: string[];
  engines: EngineCatalogItem[];
}

export interface BuildVerifyCheck {
  name: string;
  passed: boolean;
  detail: string;
}

export interface BuildVerifyResult {
  plugin_id: string;
  passed: boolean;
  mode: "real_headless" | "static_only" | "fail_closed";
  checks: BuildVerifyCheck[];
  errors: string[];
  metadata: Record<string, unknown>;
}

export interface PreviewInfo {
  ready: boolean;
  entry_rel_path: string;
  preview_url: string;
  preview_key: string;
  note: string;
}

// --- L1 Deliberation & Planning (backend/app/models/l1.py) ---

export type L1Stage =
  | "STEP0_BOUNDARY"
  | "STEP1_IDEATION"
  | "STEP2_SKELETON"
  | "STEP3_FILL"
  | "STEP4_AUDIT"
  | "STEP5_REVIEW"
  | "FROZEN";

export type IdeationMode = "refine" | "diverge";
export type PillarName = "gameplay" | "narrative" | "art" | "audio";
export type CardTier = "green" | "yellow" | "red";
export type FusionVerdict =
  | "compatible"
  | "adjustable_with_constraint"
  | "mutually_exclusive";
export type HighlightKind =
  | "core_loop"
  | "visual_tone"
  | "key_climax"
  | "ending_loop";
export type AcceptanceStrength =
  | "hard_constraint"
  | "adjustable_target"
  | "polish_suggestion";
export type NoteScope =
  | "global"
  | "whiteboard"
  | "fusion"
  | "review"
  | "detail";

export interface HardConstraints {
  mode: IdeationMode;
  reference_works: string[];
  session_duration: string;
  art_style_lock: string;
  taboos: string[];
  pillar_order: PillarName[];
  time_budget_minutes: number;
}

export interface WhiteboardSvg {
  board_id: string;
  kind: "concept_board" | "hud_wireframe" | "level_flow";
  title: string;
  svg_markup: string;
  updated_at: string;
}

export interface UserNote {
  note_id: string;
  scope: NoteScope;
  content: string;
  status: "open" | "applied";
  created_at: string;
  applied_at: string;
}

export interface IdeationCard {
  card_id: string;
  pillar: PillarName;
  title: string;
  concrete_action: string;
  tradeoff_cost: string;
  contrast_hook: string;
  tier: CardTier;
  downscale_fix: string;
  source_model: string;
  angle_name?: string;
  is_wildcard?: boolean;
  round_index?: number;
}

export interface FusionPairVerdict {
  card_a_id: string;
  card_b_id: string;
  verdict: FusionVerdict;
  reason: string;
  constraint_tip: string;
}

export interface PillarSelection {
  pillar: PillarName;
  locked: boolean;
  skipped?: boolean;
  dealt_cards: IdeationCard[];
  eliminated_cards: IdeationCard[];
  tray_card_ids: string[];
  primary_card_id?: string;
  fusion_results: FusionPairVerdict[];
  fusion_summary: string;
  locked_card_ids: string[];
  reroll_count?: number;
  seen_angles?: string[];
  prefetch_ready?: boolean;
}

export interface ExperienceBeat {
  beat_index: number;
  stage_label: string;
  player_action: string;
  system_feedback: string;
  emotion_goal: string;
}

export interface SkeletonModule {
  module_id: string;
  name: string;
  summary: string;
  interaction_contract: string;
  depends_on: string[];
}

export interface HighlightAnchor {
  anchor_id: string;
  title: string;
  kind: HighlightKind;
  description: string;
  related_module_ids: string[];
  player_check_hint: string;
}

export interface ReviewTicket {
  ticket_id: string;
  seat:
    | "player_experience"
    | "narrative"
    | "engineering_feasibility"
    | "art_scope";
  seat_label: string;
  severity: "blocker" | "major" | "minor";
  target_module_id: string;
  issue: string;
  suggestion: string;
  pile: "A" | "B";
  status: "open" | "accepted" | "backlogged" | "escalated" | "resolved";
  resolution_note: string;
}

export interface ConflictItem {
  conflict_id: string;
  title: string;
  left_seat: string;
  left_position: string;
  right_seat: string;
  right_position: string;
  ai_compromise: string;
  pillar_rule_proposal: string;
  status: "open" | "resolved";
  chosen_resolution: string;
  resolution_mode: string;
}

export interface SkeletonDraft {
  version: string;
  pitch_10s: string;
  experience_beats: ExperienceBeat[];
  modules: SkeletonModule[];
  highlight_anchors: HighlightAnchor[];
  design_decisions: string[];
  frozen: boolean;
}

export interface RequirementItem {
  req_id: string;
  category: "system" | "scene" | "art" | "audio";
  module_id: string;
  title: string;
  description: string;
  acceptance_strength: AcceptanceStrength;
  acceptance_criteria: string;
  asset_ids: string[];
}

export interface CopywritingPack {
  character_roster: Record<string, string>[];
  scene_dialogues: Record<string, string>[];
  narration_briefing: string;
  ui_hints: Record<string, string>[];
}

export interface DisciplineRestatement {
  discipline: "system" | "art" | "audio" | "narrative";
  label: string;
  understanding: string;
  key_risks: string[];
}

export interface DetailDesignPack {
  master_plan_markdown: string;
  system_requirements: RequirementItem[];
  scene_requirements: RequirementItem[];
  art_requirements: RequirementItem[];
  audio_requirements: RequirementItem[];
  copywriting: CopywritingPack;
  restatements: DisciplineRestatement[];
  golden_sparks: Record<string, string>[];
}

export interface AuditIssue {
  issue_id: string;
  track: "4A_rules" | "4B_experience";
  severity: "blocker" | "warning";
  node_ref: string;
  message: string;
  suggestion: string;
  waived: boolean;
}

export interface AuditReport {
  passed: boolean;
  repair_round: number;
  max_repair_rounds: number;
  circuit_broken: boolean;
  issues: AuditIssue[];
  experience_summary: string;
}

export interface FrozenPlanBundle {
  project_id: string;
  spec_version: string;
  canonical_sha256: string;
  signed_by: string;
  signed_at: string;
  snapshot_dir: string;
  hard_constraints: HardConstraints;
  pitch_10s: string;
  master_plan_markdown: string;
  experience_beats: ExperienceBeat[];
  modules: SkeletonModule[];
  highlight_anchors: HighlightAnchor[];
  system_requirements: RequirementItem[];
  scene_requirements: RequirementItem[];
  art_requirements: RequirementItem[];
  audio_requirements: RequirementItem[];
  copywriting: CopywritingPack;
  restatements: DisciplineRestatement[];
  design_decisions: string[];
  enabled_golden_sparks: string[];
}

export interface L1State {
  stage: L1Stage;
  hard_constraints: HardConstraints;
  whiteboards: WhiteboardSvg[];
  notes: UserNote[];
  current_pillar_index: number;
  pillars: Record<string, PillarSelection>;
  skeleton: SkeletonDraft;
  review_tickets: ReviewTicket[];
  conflicts: ConflictItem[];
  detail_pack: DetailDesignPack;
  audit_report: AuditReport;
  frozen_bundle: FrozenPlanBundle | null;
  revision_history: Record<string, string>[];
  revision: number;
}

export interface L1BoundaryRequest {
  mode: IdeationMode;
  reference_works: string[];
  session_duration: string;
  art_style_lock: string;
  taboos: string[];
  pillar_order: PillarName[];
  time_budget_minutes: number;
}

export interface L1NoteCreateRequest {
  scope: NoteScope;
  content: string;
}

export interface L1DealRequest {
  pillar?: PillarName | null;
  redraw?: boolean;
}

export interface L1TrayUpdateRequest {
  pillar: PillarName;
  card_ids: string[];
}

export interface L1FuseRequest {
  pillar: PillarName;
  primary_card_id?: string;
}

export interface L1LockPillarRequest {
  pillar: PillarName;
  card_ids?: string[];
  primary_card_id?: string;
  next_pillar?: PillarName | null;
  skip?: boolean;
}

export interface L1UnlockPillarRequest {
  pillar: PillarName;
}

export interface L1ResolveReviewRequest {
  ticket_actions?: Record<string, "accepted" | "backlogged" | "escalated">;
  conflict_decisions?: Record<string, Record<string, string>>;
}

export interface L1AuditRepairRequest {
  mode: "auto_repair" | "manual_waive" | "manual_edit";
  waive_issue_ids?: string[];
  manual_edits?: Record<string, string>;
}

export interface L1FreezeRequest {
  director_name: string;
  enabled_golden_sparks?: string[];
}

export interface L1ApplyRevisionRequest {
  adjudication_case_id: string;
  base_spec_version: string;
  revision_summary: string;
  affected_req_ids?: string[];
  director_name?: string;
}

// --- L2 Production Schedule & Adjudication (backend/app/models/l2.py) ---

export type L2Status =
  | "IDLE"
  | "AWAITING_ENGINE"
  | "PLANNING"
  | "AWAITING_PLAN_APPROVAL"
  | "RUNNING"
  | "PAUSED"
  | "AWAITING_SLICE_INSPECT"
  | "AWAITING_ADJUDICATION"
  | "AWAITING_RELEASE"
  | "RELEASED";

export type NodeKind =
  | "foundation"
  | "pilot_slice"
  | "feature_slice"
  | "integration_check"
  | "final_release";

export type NodeStatus =
  | "pending"
  | "ready"
  | "running"
  | "merged"
  | "awaiting_inspect"
  | "dirty"
  | "cut"
  | "blocked";

export type SliceInspectMode = "dock_on_highlight" | "direct_passthrough";

export type AdjudicationTrigger =
  | "player_revision_request"
  | "scope_guard_violation"
  | "time_budget_overrun"
  | "l3_circuit_breaker";

export interface ExportedInterface {
  module_id: string;
  file_path: string;
  exports: string[];
  events: string[];
}

export interface TaskSpec {
  task_id: string;
  group_id: string;
  discipline: "foundation" | "system" | "art" | "audio" | "narrative";
  title: string;
  slot: string;
  req_ids: string[];
  requirement_summary: string;
  write_scopes: string[];
  asset_ids: string[];
  acceptance_clauses: string[];
  base_minutes: number;
  est_minutes: number;
}

export interface TaskGraphNode {
  node_id: string;
  title: string;
  kind: NodeKind;
  wave_index: number;
  module_ids: string[];
  req_ids: string[];
  is_pilot_slice: boolean;
  is_human_inspect_anchor: boolean;
  highlight_anchor_id: string;
  highlight_anchor_title: string;
  player_check_hint: string;
  is_core: boolean;
  status: NodeStatus;
  base_minutes: number;
  est_minutes: number;
  actual_minutes: number;
  earliest_start: number;
  earliest_end: number;
  slack_minutes: number;
  is_critical: boolean;
  priority_rank: number;
  tasks: TaskSpec[];
  exported_interfaces: ExportedInterface[];
  asset_ids: string[];
}

export interface TaskGraphEdge {
  source: string;
  target: string;
  reason: string;
}

export interface WaveTaskPackage {
  project_id: string;
  spec_version: string;
  engine_id: string;
  group_id: string;
  title: string;
  kind: NodeKind;
  wave_index: number;
  is_pilot_slice: boolean;
  is_human_inspect_anchor: boolean;
  highlight_anchor_id: string;
  est_minutes: number;
  hard_constraints_summary: string;
  tasks: TaskSpec[];
  adjacent_interfaces: ExportedInterface[];
  asset_ids: string[];
  write_scopes: string[];
  acceptance_clauses: string[];
}

export interface AcceptanceScenario {
  scenario_id: string;
  title: string;
  target_req_ids: string[];
  steps: string[];
  assertions: string[];
  forbidden_events: string[];
  self_check_passed: boolean;
  self_check_notes: string[];
}

export interface TimeScheduleSummary {
  time_budget_minutes: number;
  elapsed_minutes: number;
  estimated_total_minutes: number;
  estimated_remaining_minutes: number;
  budget_margin_minutes: number;
  over_budget: boolean;
  critical_path_node_ids: string[];
  calibration_notes: string[];
}

export interface ScopeGuardDecision {
  in_scope: boolean;
  stage1_passed: boolean;
  stage2_passed: boolean;
  reason: string;
  target_disciplines: string[];
  est_rework_minutes: number;
}

export interface SliceInspectRecord {
  record_id: string;
  group_id: string;
  anchor_id: string;
  action: "approve" | "skip" | "switch_direct" | "micro_tweak";
  note: string;
  scope_guard: ScopeGuardDecision | null;
  created_at: string;
}

export interface SituationSnapshot {
  completed_slices: number;
  total_slices: number;
  elapsed_minutes: number;
  remaining_critical_minutes: number;
  budget_margin_minutes: number;
  reusable_merged_slices: string[];
  blocked_group_id: string;
  error_summary: string;
}

export interface AdjudicationOption {
  option_id: "A_workaround" | "B_revise_spec" | "C_scope_tradeoff";
  title: string;
  description: string;
  delta_minutes: number;
  dirty_node_ids: string[];
  reusable_node_ids: string[];
  cut_node_ids: string[];
  tradeoff_note: string;
}

export interface ControlledRevisionOrder {
  adjudication_case_id: string;
  base_spec_version: string;
  trigger: AdjudicationTrigger;
  problem_statement: string;
  revision_requirement: string;
  affected_req_ids: string[];
  situation_summary: string;
  issued_at: string;
}

export interface AdjudicationCase {
  case_id: string;
  trigger: AdjudicationTrigger;
  title: string;
  problem_statement: string;
  target_group_id: string;
  status: "open" | "resolved";
  snapshot: SituationSnapshot;
  options: AdjudicationOption[];
  chosen_option_id: string;
  decision_note: string;
  revision_order: ControlledRevisionOrder | null;
  created_at: string;
  resolved_at: string;
}

export interface ReuseLedgerItem {
  spec_version: string;
  adjudication_case_id: string;
  dirty_node_ids: string[];
  reused_node_ids: string[];
  saved_minutes: number;
  created_at: string;
}

export interface L2State {
  status: L2Status;
  spec_version: string;
  spec_sha256: string;
  handshake_passed: boolean;
  handshake_notes: string[];
  selected_engine: string;
  engine_detection_note: string;
  slice_inspect_mode: SliceInspectMode;
  auto_approved_plan: boolean;
  pilot_gate_passed: boolean;
  nodes: TaskGraphNode[];
  edges: TaskGraphEdge[];
  schedule: TimeScheduleSummary | null;
  acceptance_scenarios: AcceptanceScenario[];
  slice_inspections: SliceInspectRecord[];
  adjudication_cases: AdjudicationCase[];
  reuse_ledger: ReuseLedgerItem[];
  revision: number;
}

export interface L2GateEngineRequest {
  engine_id: string;
}

export interface L2GatePlanRequest {
  approved: boolean;
  slice_inspect_mode: SliceInspectMode;
  auto_approve_audit?: boolean;
}

export interface L2ControlRequest {
  action: "pause" | "resume" | "set_inspect_mode";
  slice_inspect_mode?: SliceInspectMode | null;
}

export interface L2SliceInspectRequest {
  action: "approve" | "skip" | "switch_direct" | "micro_tweak";
  tweak_request?: string;
}

export interface L2OpenAdjudicationRequest {
  trigger: AdjudicationTrigger;
  title: string;
  problem_statement: string;
  target_group_id?: string;
}

export interface L2AdjudicationDecideRequest {
  option_id: "A_workaround" | "B_revise_spec" | "C_scope_tradeoff";
  decision_note?: string;
  director_name?: string;
}

// --- L3 Execution, Artifacts & Playable Preview (backend/app/models/l3.py) ---

export type L3Status =
  | "IDLE"
  | "READY"
  | "RUNNING"
  | "AWAITING_MANUAL_REVIEW"
  | "AWAITING_RELEASE_GATE"
  | "RELEASED"
  | "BLOCKED";

export type VerdictTruth = "real" | "mock" | "none";

export interface MechanicalCheckItem {
  name: string;
  passed: boolean;
  detail: string;
}

export interface IndependentQAResult {
  passed: boolean;
  reviewer_model_id: string;
  reviewer_family: string;
  cross_family_verified: boolean;
  summary: string;
  defects: string[];
  spec_defect_suspected: boolean;
}

export interface SeamCheckResult {
  passed: boolean;
  checked_exports: number;
  missing_imports: string[];
  missing_assets: string[];
  detail: string;
}

export interface TaskExecutionRecord {
  task_id: string;
  group_id: string;
  discipline: string;
  title: string;
  status:
    | "pending"
    | "running"
    | "passed"
    | "rework"
    | "awaiting_manual_review"
    | "merged"
    | "blocked";
  current_version: number;
  history_versions: number[];
  files_written: string[];
  asset_ids: string[];
  model_used: string;
  rework_count: number;
  last_error_fingerprint: string;
  consecutive_same_error: number;
  last_feedback: string;
  manual_review_note: string;
}

export interface MergeAndVerifyReceipt {
  group_id: string;
  wave_index: number;
  merged: boolean;
  actual_minutes: number;
  snapshot_version: number;
  mechanical_checks: MechanicalCheckItem[];
  independent_qa: IndependentQAResult | null;
  seam_check: SeamCheckResult | null;
  produced_files: string[];
  preview_ready: boolean;
  preview_url: string;
  circuit_breaker_tripped: boolean;
  error_summary: string;
  completed_at: string;
}

export interface ArtifactEntry {
  rel_path: string;
  kind: "svg" | "wav" | "code" | "json" | "html" | "other";
  size_bytes: number;
  group_id: string;
  task_id: string;
  asset_id: string;
  preview_url: string;
  versions: number[];
}

export interface FinalVerificationReport {
  verdict_truth: VerdictTruth;
  hard_gate_passed: boolean;
  independent_qa_passed: boolean;
  release_ready: boolean;
  build_checks: MechanicalCheckItem[];
  qa_summary: string;
  blocking_issues: string[];
  verified_at: string;
}

export interface L3State {
  status: L3Status;
  engine_id: string;
  workspace_dir: string;
  preview_ready: boolean;
  preview_url: string;
  preview_key: string;
  tasks: Record<string, TaskExecutionRecord>;
  receipts: MergeAndVerifyReceipt[];
  final_report: FinalVerificationReport | null;
  released_at: string;
  release_note: string;
  revision: number;
}

export interface L3RunWaveRequest {
  run_until_pause?: boolean;
  require_manual_review?: boolean;
}

export interface L3RerunGroupRequest {
  feedback?: string;
  target_disciplines?: string[];
}

export interface L3ManualReviewRequest {
  approved: boolean;
  note?: string;
}

export interface L3RollbackTaskRequest {
  version: number;
}

export interface L3ArtifactListResponse {
  project_id: string;
  items: ArtifactEntry[];
}

export interface L3ArtifactContentResponse {
  project_id: string;
  rel_path: string;
  kind: string;
  content: string;
}

export interface L3GateReleaseRequest {
  approved: boolean;
  rework_group_ids?: string[];
  note?: string;
}
