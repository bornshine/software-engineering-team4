import type {
  AdjudicationTrigger,
  CapabilitySlot,
  CardTier,
  FusionVerdict,
  HighlightKind,
  L1Stage,
  L2Status,
  L3Status,
  NodeKind,
  NodeStatus,
  PillarName,
  RoutingStrategy,
  TaskExecutionRecord,
  VerdictTruth,
} from "../api/types";

export const PILLAR_LABELS: Record<PillarName, string> = {
  gameplay: "玩法机制",
  narrative: "叙事世界观",
  art: "视觉美术",
  audio: "音频氛围",
};

export const PILLAR_COLORS: Record<PillarName, string> = {
  gameplay: "#c9a96e",
  narrative: "#6ea89b",
  art: "#c97b6e",
  audio: "#8c82b8",
};

export const L1_STAGE_LABELS: Record<L1Stage, string> = {
  STEP0_BOUNDARY: "Step 0 · 灵感定界",
  STEP1_IDEATION: "Step 1 · 创意发牌",
  STEP2_SKELETON: "Step 2 · 骨架与圆桌",
  STEP3_FILL: "Step 3 · 并行详设",
  STEP4_AUDIT: "Step 4 · 双轨体检",
  STEP5_REVIEW: "Step 5 · 导演终审",
  FROZEN: "已冻结签发",
};

export const L2_STATUS_LABELS: Record<L2Status, string> = {
  IDLE: "待接收冻结策划包",
  AWAITING_ENGINE: "待选定引擎载体（门禁 1）",
  PLANNING: "正在拆解排期",
  AWAITING_PLAN_APPROVAL: "待批排期与验收考卷（门禁 2）",
  RUNNING: "波次调度已放行",
  PAUSED: "已暂停",
  AWAITING_SLICE_INSPECT: "亮点切片待检验",
  AWAITING_ADJUDICATION: "紧急裁决室待拍板",
  AWAITING_RELEASE: "待试玩封版（门禁 4）",
  RELEASED: "已正式封版交付",
};

export const L3_STATUS_LABELS: Record<L3Status, string> = {
  IDLE: "待接收波次任务",
  READY: "已就绪待执行",
  RUNNING: "执行生产中",
  AWAITING_MANUAL_REVIEW: "待人工实物审阅",
  AWAITING_RELEASE_GATE: "待试玩封版（门禁 4）",
  RELEASED: "已封版发布",
  BLOCKED: "阻断待处理",
};

export const TASK_STATUS_LABELS: Record<TaskExecutionRecord["status"], string> = {
  pending: "待开始",
  running: "制作中",
  passed: "已通过",
  rework: "返工中",
  awaiting_manual_review: "待人工审阅",
  merged: "已合入",
  blocked: "阻断",
};

export const NODE_KIND_LABELS: Record<NodeKind, string> = {
  foundation: "技术底座",
  pilot_slice: "最小可玩切片",
  feature_slice: "扩展功能切片",
  integration_check: "联调核验",
  final_release: "总终验",
};

export const NODE_STATUS_LABELS: Record<NodeStatus, string> = {
  pending: "待前置",
  ready: "可派发",
  running: "生产中",
  merged: "已合流",
  awaiting_inspect: "待检验",
  dirty: "标脏待重做",
  cut: "已裁减",
  blocked: "阻断",
};

export const SLOT_LABELS: Record<CapabilitySlot | "image_gen", string> = {
  architect: "主策与架构统筹",
  creative_review: "创意发牌与圆桌评审",
  system_code: "程序系统生产",
  content_design: "内容与 SVG 美术生产",
  independent_qa: "独立审校与终验",
  fast_utility: "轻量工具助手",
  image_gen: "生图扩展（预留）",
};

export const STRATEGY_LABELS: Record<RoutingStrategy, string> = {
  balanced_cross_family: "均衡跨家族（推荐）",
  quality_first: "质量优先",
  fast_budget: "极速省时",
  single_model: "单模型接管",
};

export const CARD_TIER_LABELS: Record<CardTier, string> = {
  green: "绿卡 · 稳妥",
  yellow: "黄卡 · 需缩水",
  red: "红卡 · 已筛除",
};

export const FUSION_VERDICT_LABELS: Record<FusionVerdict, string> = {
  compatible: "兼容",
  adjustable_with_constraint: "附约束可调",
  mutually_exclusive: "互斥",
};

export const HIGHLIGHT_KIND_LABELS: Record<HighlightKind, string> = {
  core_loop: "核心玩法闭环",
  visual_tone: "视觉风格定调",
  key_climax: "关键爽点",
  ending_loop: "结算与结局",
};

export const ADJUDICATION_TRIGGER_LABELS: Record<AdjudicationTrigger, string> = {
  player_revision_request: "玩家提出改案",
  scope_guard_violation: "切片微调越界",
  time_budget_overrun: "超出时间预算",
  l3_circuit_breaker: "L3 连续同错熔断",
};

export const VERDICT_TRUTH_LABELS: Record<VerdictTruth, string> = {
  real: "真实引擎实测",
  mock: "离线演示模拟",
  none: "尚未验证",
};

export const DISCIPLINE_LABELS: Record<string, string> = {
  foundation: "底座",
  system: "程序系统",
  art: "SVG 美术",
  audio: "WAV 音频",
  narrative: "叙事文案",
  scene: "场景",
};

export const ACCEPTANCE_STRENGTH_LABELS: Record<string, string> = {
  hard_constraint: "硬约束",
  adjustable_target: "可调目标",
  polish_suggestion: "打磨建议",
};

export function formatMinutes(val: number | undefined | null): string {
  if (val === undefined || val === null || Number.isNaN(val)) return "0.0 分钟";
  return `${val.toFixed(1)} 分钟`;
}

export function formatTimeShort(iso: string | undefined): string {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso.slice(11, 19);
  return d.toLocaleTimeString("zh-CN", { hour12: false });
}
