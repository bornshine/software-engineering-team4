import { Fragment, useEffect, useMemo, useRef, useState } from "react";
import { apiClient } from "../api/client";
import type {
  IdeationCard,
  IdeationMode,
  L1Stage,
  NoteScope,
  PillarName,
  RequirementItem,
} from "../api/types";
import { useWorkspace } from "../state/WorkspaceContext";
import {
  ACCEPTANCE_STRENGTH_LABELS,
  CARD_TIER_LABELS,
  FUSION_VERDICT_LABELS,
  HIGHLIGHT_KIND_LABELS,
  PILLAR_LABELS,
  formatTimeShort,
} from "../utils/labels";

type ReqTab = "system" | "scene" | "art" | "audio" | "copy" | "restate";
type DrawerTab = "boundary" | "outline" | "notes" | "frozen";
type AuditTrackFilter = "all" | "4A_rules" | "4B_experience";

const STAGE_ORDER: L1Stage[] = [
  "STEP0_BOUNDARY",
  "STEP1_IDEATION",
  "STEP2_SKELETON",
  "STEP3_FILL",
  "STEP4_AUDIT",
  "STEP5_REVIEW",
  "FROZEN",
];

const ALL_PILLARS: PillarName[] = ["gameplay", "narrative", "art", "audio"];
const DEFAULT_PILLARS: PillarName[] = ["gameplay", "narrative"];

const PILLAR_CARD_LABELS: Record<
  PillarName,
  { action: string; cost: string; hook: string }
> = {
  gameplay: {
    action: "核心操作与循环",
    cost: "博弈代价与权衡",
    hook: "机制记忆点",
  },
  narrative: {
    action: "叙事结构与视角",
    cost: "戏剧冲突与张力",
    hook: "叙事钩子与余味",
  },
  art: {
    action: "画风材质与构图",
    cost: "色板情绪与反差",
    hook: "第一眼辨识符号",
  },
  audio: {
    action: "配器音色与声场",
    cost: "听觉反差与留白",
    hook: "标志性听觉符号",
  },
};

const PILLAR_FUSION_UI: Record<
  PillarName,
  {
    title: string;
    requiresPrimary: boolean;
    primaryBadge: string;
    secondaryBadge: string;
    setPrimaryLabel: string;
    guide: string;
  }
> = {
  gameplay: {
    title: "玩法融合 · 主次挂载",
    requiresPrimary: true,
    primaryBadge: "★ 主玩法",
    secondaryBadge: "副机制",
    setPrimaryLabel: "设为主玩法",
    guide: "选 1 张「核心主玩法」+ 0~2 张「副机制插件」挂载融合，严防双核操作过载",
  },
  narrative: {
    title: "叙事融合 · 切面编织",
    requiresPrimary: false,
    primaryBadge: "叙事切面",
    secondaryBadge: "叙事切面",
    setPrimaryLabel: "",
    guide: "勾选 1~3 张不同叙事切面（结构 / 视角 / 母题），直接编织成统一的故事骨架",
  },
  art: {
    title: "美术融合 · 基底 + 表现层",
    requiresPrimary: true,
    primaryBadge: "★ 画风基底",
    secondaryBadge: "表现层",
    setPrimaryLabel: "设为基底",
    guide: "定 1 张「唯一画风基底」+ 0~2 张「色彩/镜头/动效表现层」，严防画风缝合怪",
  },
  audio: {
    title: "音频融合 · 底色 + 点缀层",
    requiresPrimary: true,
    primaryBadge: "★ 声景底色",
    secondaryBadge: "听觉点缀",
    setPrimaryLabel: "设为底色",
    guide: "定 1 张「声景底色」+ 0~2 张「听觉反差/标志音效」，保持听感层次清晰",
  },
};

const LEGACY_STEPS: { label: string; stage: L1Stage }[] = [
  { label: "写灵感", stage: "STEP0_BOUNDARY" },
  { label: "选点子", stage: "STEP1_IDEATION" },
  { label: "评审方案", stage: "STEP2_SKELETON" },
  { label: "展开设计", stage: "STEP3_FILL" },
  { label: "质量体检", stage: "STEP4_AUDIT" },
  { label: "确认定稿", stage: "STEP5_REVIEW" },
];

const PILLAR_SUIT: Record<PillarName, string> = {
  gameplay: "◆",
  narrative: "✦",
  art: "◈",
  audio: "♪",
};

const DISC_SUIT: Record<string, string> = {
  system: "⬡",
  narrative: "✦",
  art: "◈",
  audio: "♪",
  scene: "✦",
};

const DISC_ZH: Record<string, string> = {
  system: "程序系统",
  narrative: "叙事文案",
  art: "美术视觉",
  audio: "音频声景",
  scene: "场景",
};

const SEATS: {
  key: "player_experience" | "narrative" | "engineering_feasibility" | "art_scope";
  label: string;
  suit: string;
}[] = [
  { key: "player_experience", label: "玩家体验席", suit: "◎" },
  { key: "narrative", label: "叙事体验席", suit: "✦" },
  { key: "engineering_feasibility", label: "程序可行性席", suit: "⬡" },
  { key: "art_scope", label: "美术控量席", suit: "◈" },
];

const NOTE_SCOPE_LABELS: Record<NoteScope, string> = {
  global: "整体想法",
  whiteboard: "设计图修改",
  fusion: "卡片融合",
  review: "方案评审",
  detail: "详细设计",
};

const NOTE_TARGET_OPTIONS: { value: NoteScope; label: string }[] = [
  { value: "global", label: "整体想法" },
  { value: "whiteboard", label: "设计图修改" },
  { value: "fusion", label: "卡片融合" },
  { value: "review", label: "方案评审" },
  { value: "detail", label: "详细设计" },
];

const CONFLICT_MODE_LABELS: Record<string, string> = {
  left: "采用左方主张",
  right: "采用右方主张",
  ai_compromise: "采纳 AI 折中",
  pillar_rule: "按核心方向裁定",
  custom: "导演自写定案",
};

const TICKET_STATUS_LABELS: Record<string, string> = {
  open: "待批复",
  accepted: "已采纳 · 会写进下一版方案",
  backlogged: "暂不采用 · 已放进以后备选",
  escalated: "已移入分歧讨论",
  resolved: "已解决",
};

const WHITEBOARD_KIND_LABELS: Record<string, string> = {
  concept_board: "概念结构板",
  hud_wireframe: "HUD 线框图",
  level_flow: "关卡动线图",
};

const DURATION_PRESETS: { value: string; sub: string }[] = [
  { value: "1-2 分钟", sub: "极速一局" },
  { value: "3-5 分钟", sub: "标准短局" },
  { value: "5-10 分钟", sub: "完整单局" },
  { value: "10-20 分钟", sub: "深度体验" },
];

function normalizePillars(input: PillarName[]): PillarName[] {
  const out: PillarName[] = [];
  for (const p of input) {
    if (ALL_PILLARS.includes(p) && !out.includes(p)) out.push(p);
  }
  return out.length > 0 ? out : [...DEFAULT_PILLARS];
}

function parseList(value: string): string[] {
  return value
    .split(/[,，、\n；;]+/)
    .map((s) => s.trim())
    .filter(Boolean);
}

function pickRec(rec: Record<string, string>, keys: string[], fallback = ""): string {
  for (const key of keys) {
    const v = rec[key];
    if (typeof v === "string" && v.trim()) return v;
  }
  return fallback;
}

function recordFallback(rec: Record<string, string>): string {
  return Object.entries(rec)
    .map(([k, v]) => `${k}：${v}`)
    .join(" · ");
}

function formatDateTime(iso: string): string {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString("zh-CN", { hour12: false });
}

function stageShortLabel(stage: string): string {
  switch (stage) {
    case "STEP0_BOUNDARY":
      return "灵感定界";
    case "STEP1_IDEATION":
      return "创意发牌";
    case "STEP2_SKELETON":
      return "骨架圆桌";
    case "STEP3_FILL":
      return "并行详设";
    case "STEP4_AUDIT":
      return "双轨体检";
    case "STEP5_REVIEW":
      return "导演终审";
    case "FROZEN":
      return "已冻结";
    default:
      return stage;
  }
}

function autoScopeForStage(stage: L1Stage): NoteScope {
  switch (stage) {
    case "STEP0_BOUNDARY":
      return "whiteboard";
    case "STEP1_IDEATION":
      return "fusion";
    case "STEP2_SKELETON":
      return "review";
    case "STEP3_FILL":
      return "detail";
    case "STEP4_AUDIT":
    case "STEP5_REVIEW":
    case "FROZEN":
      return "global";
  }
}

export function L1View() {
  const {
    selectedProjectId,
    overview,
    l1State,
    setL1State,
    streamDeltas,
    runAction,
    refreshOverview,
    refreshL2,
    setActiveLayer,
    pushToast,
    isBusy,
    projects,
    selectProject,
    setCreateProjectOpen,
    setModelCenterOpen,
  } = useWorkspace();

  const [viewStage, setViewStage] = useState<L1Stage | null>(null);
  const [projectMenuOpen, setProjectMenuOpen] = useState(false);
  const [soundOn, setSoundOn] = useState(true);

  // Step 0 boundary drafts
  const [modeDraft, setModeDraft] = useState<IdeationMode | null>(null);
  const [durationDraft, setDurationDraft] = useState<string | null>(null);
  const [artDraft, setArtDraft] = useState<string | null>(null);
  const [refsDraft, setRefsDraft] = useState<string | null>(null);
  const [taboosDraft, setTaboosDraft] = useState<string | null>(null);
  const [budgetDraft, setBudgetDraft] = useState<number | null>(null);
  const [pillarOrderDraft, setPillarOrderDraft] = useState<PillarName[] | null>(null);

  // Step 1
  const [selectedPillar, setSelectedPillar] = useState<PillarName | null>(null);
  const [showEliminated, setShowEliminated] = useState(false);
  const [cardModal, setCardModal] = useState<IdeationCard | null>(null);
  const [upstreamInspect, setUpstreamInspect] = useState<PillarName | null>(null);
  const [trayPrimaryByPillar, setTrayPrimaryByPillar] = useState<
    Partial<Record<PillarName, string>>
  >({});
  const [fusedSigByPillar, setFusedSigByPillar] = useState<
    Partial<Record<PillarName, string>>
  >({});
  const [extraMenuOpen, setExtraMenuOpen] = useState(false);

  // Step 2
  const [conflictNotes, setConflictNotes] = useState<Record<string, string>>({});
  const [pitchAlignedVersion, setPitchAlignedVersion] = useState<string | null>(null);

  // Step 3
  const [reqTab, setReqTab] = useState<ReqTab>("system");
  const [reqStrengthFilter, setReqStrengthFilter] = useState<string>("all");
  const [reqSearch, setReqSearch] = useState("");
  const [planModalOpen, setPlanModalOpen] = useState(false);

  // Step 4
  const [auditTrackFilter, setAuditTrackFilter] = useState<AuditTrackFilter>("all");
  const [manualEditKey, setManualEditKey] = useState("");
  const [manualEditValue, setManualEditValue] = useState("");

  // Step 5 / FROZEN
  const [directorName, setDirectorName] = useState("主创导演");
  const [selectedSparks, setSelectedSparks] = useState<string[]>([]);
  const [waiverAck, setWaiverAck] = useState(false);
  const [revisionCaseId, setRevisionCaseId] = useState("");
  const [revisionBaseVersion, setRevisionBaseVersion] = useState("");
  const [revisionSummary, setRevisionSummary] = useState("");
  const [revisionAffectedIds, setRevisionAffectedIds] = useState("");
  const [revisionDirectorName, setRevisionDirectorName] = useState("");

  // Floating panels & modals
  const [notePanelOpen, setNotePanelOpen] = useState(false);
  const [noteFilter, setNoteFilter] = useState<"all" | "open" | "applied">("all");
  const [noteTarget, setNoteTarget] = useState<NoteScope | "auto">("auto");
  const [noteContent, setNoteContent] = useState("");
  const [boardNoteContent, setBoardNoteContent] = useState("");
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [drawerTab, setDrawerTab] = useState<DrawerTab>("boundary");
  const [designModalOpen, setDesignModalOpen] = useState(false);
  const [designBoardId, setDesignBoardId] = useState<string | null>(null);
  const [designZoom, setDesignZoom] = useState(1);

  const audioCtxRef = useRef<AudioContext | null>(null);
  const designCanvasRef = useRef<HTMLDivElement | null>(null);

  const l1Deltas = useMemo(
    () => Object.values(streamDeltas).filter((d) => d.layer === "l1"),
    [streamDeltas]
  );

  // Reset view-local drafts when switching projects
  useEffect(() => {
    setViewStage(null);
    setProjectMenuOpen(false);
    setModeDraft(null);
    setDurationDraft(null);
    setArtDraft(null);
    setRefsDraft(null);
    setTaboosDraft(null);
    setBudgetDraft(null);
    setPillarOrderDraft(null);
    setSelectedPillar(null);
    setShowEliminated(false);
    setCardModal(null);
    setUpstreamInspect(null);
    setTrayPrimaryByPillar({});
    setFusedSigByPillar({});
    setExtraMenuOpen(false);
    setConflictNotes({});
    setPitchAlignedVersion(null);
    setReqTab("system");
    setReqStrengthFilter("all");
    setReqSearch("");
    setPlanModalOpen(false);
    setAuditTrackFilter("all");
    setManualEditKey("");
    setManualEditValue("");
    setDirectorName("主创导演");
    setSelectedSparks([]);
    setWaiverAck(false);
    setRevisionCaseId("");
    setRevisionBaseVersion("");
    setRevisionSummary("");
    setRevisionAffectedIds("");
    setRevisionDirectorName("");
    setNotePanelOpen(false);
    setNoteFilter("all");
    setNoteTarget("auto");
    setNoteContent("");
    setBoardNoteContent("");
    setDrawerOpen(false);
    setDrawerTab("boundary");
    setDesignModalOpen(false);
    setDesignBoardId(null);
    setDesignZoom(1);
  }, [selectedProjectId]);

  // Apply legacy zoom semantics directly to the rendered SVG
  useEffect(() => {
    if (!designModalOpen) return;
    const svg = designCanvasRef.current?.querySelector("svg");
    if (!svg) return;
    svg.style.width = `${Math.round(designZoom * 100)}%`;
    svg.style.minWidth = designZoom < 1 ? "0px" : "720px";
  }, [designModalOpen, designBoardId, designZoom, l1State]);

  if (!l1State) {
    return (
      <div id="app" className="app-shell">
        <header className="topbar">
          <div className="top-left" />
          <nav className="step-nav" aria-label="设计步骤">
            {LEGACY_STEPS.map((step) => (
              <button key={step.stage} type="button" className="step-item" disabled>
                <span className="dot" />
                {step.label}
              </button>
            ))}
          </nav>
          <div className="top-right" />
        </header>
        <main id="stage" className="stage">
          <section className="l1-missing-card" role="status">
            <span className="l1-missing-badge">正在连接 · L1 策划桌</span>
            <h2 className="l1-missing-title">正在读取 L1 策划桌状态…</h2>
            <p className="l1-missing-desc">
              若刚创建项目，请稍候片刻；单后端 /api/v1 与实时同步正在握手中。
            </p>
          </section>
        </main>
      </div>
    );
  }

  const hc = l1State.hard_constraints;
  const pillarOrder = normalizePillars(
    hc.pillar_order.length > 0 ? hc.pillar_order : DEFAULT_PILLARS
  );
  const stageIdx = STAGE_ORDER.indexOf(l1State.stage);
  const stepStageIdx = l1State.stage === "FROZEN" ? 5 : Math.min(stageIdx, 5);
  const activeStage: L1Stage = viewStage ?? l1State.stage;
  const activeStepIdx =
    activeStage === "FROZEN"
      ? 5
      : LEGACY_STEPS.findIndex((step) => step.stage === activeStage);
  const isL1Frozen = l1State.stage === "FROZEN" || Boolean(l1State.frozen_bundle);
  const specVersion = l1State.frozen_bundle?.spec_version || l1State.skeleton.version || "v0";
  const showMeta =
    activeStage !== "STEP0_BOUNDARY" && activeStage !== "STEP1_IDEATION";
  const metaText = `${specVersion} · ${stageShortLabel(l1State.stage)} · ⏱ 预算 ${hc.time_budget_minutes} 分钟`;

  const serverIdx = Math.max(
    0,
    Math.min(l1State.current_pillar_index, pillarOrder.length - 1)
  );
  const currentPillarName: PillarName = selectedPillar ?? pillarOrder[serverIdx];
  const currentPillar = l1State.pillars[currentPillarName];

  const openNotes = l1State.notes.filter((note) => note.status === "open");
  const openNotesCount = openNotes.length;
  const appliedNotesCount = l1State.notes.length - openNotesCount;
  const reversedNotes = [...l1State.notes].reverse();
  const visibleNotes = reversedNotes.filter((note) =>
    noteFilter === "open"
      ? note.status === "open"
      : noteFilter === "applied"
        ? note.status === "applied"
        : true
  );
  const resolvedNoteScope: NoteScope =
    noteTarget === "auto" ? autoScopeForStage(activeStage) : noteTarget;
  const noteTargetHint =
    resolvedNoteScope === "fusion"
      ? `现在说的会带入：${NOTE_SCOPE_LABELS[resolvedNoteScope]}（融合与锁定时会按你的话改写定调）`
      : `现在说的会带入：${NOTE_SCOPE_LABELS[resolvedNoteScope]} · 只送少量未落实的发言进下一步生成`;

  const dp = l1State.detail_pack;
  const skel = l1State.skeleton;
  const bundle = l1State.frozen_bundle;
  const audit = l1State.audit_report;

  const soundTone = (kind: "pick" | "deal" | "fuse" | "reject" | "stamp") => {
    if (!soundOn) return;
    try {
      const Ctor =
        window.AudioContext ??
        (window as unknown as { webkitAudioContext?: typeof AudioContext })
          .webkitAudioContext;
      if (!Ctor) return;
      if (!audioCtxRef.current) audioCtxRef.current = new Ctor();
      const ctx = audioCtxRef.current;
      if (ctx.state === "suspended") void ctx.resume();
      const now = ctx.currentTime;
      const freq =
        kind === "pick"
          ? 720
          : kind === "deal"
            ? 520
            : kind === "fuse"
              ? 440
              : kind === "reject"
                ? 170
                : 260;
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = kind === "stamp" ? "triangle" : "sine";
      osc.frequency.setValueAtTime(freq, now);
      if (kind === "fuse") osc.frequency.exponentialRampToValueAtTime(880, now + 0.12);
      gain.gain.setValueAtTime(0.045, now);
      gain.gain.exponentialRampToValueAtTime(0.0001, now + 0.16);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(now);
      osc.stop(now + 0.17);
    } catch {
      // 轻交互音效失败不影响主流程
    }
  };

  /* ---------------- panels & modal helpers ---------------- */

  const openNotePanel = (target: NoteScope | "auto" = "auto") => {
    soundTone("pick");
    setNoteTarget(target);
    setNotePanelOpen(true);
  };

  const openDesignModal = (boardId?: string) => {
    soundTone("pick");
    setCardModal(null);
    setUpstreamInspect(null);
    setPlanModalOpen(false);
    const boards = l1State.whiteboards;
    const found = boardId ? boards.find((b) => b.board_id === boardId) : undefined;
    setDesignBoardId(found?.board_id ?? boards[0]?.board_id ?? null);
    setDesignZoom(1);
    setDesignModalOpen(true);
  };

  const openCardDetail = (card: IdeationCard) => {
    soundTone("pick");
    setDesignModalOpen(false);
    setUpstreamInspect(null);
    setPlanModalOpen(false);
    setCardModal(card);
  };

  const openUpstreamModal = (pillar: PillarName) => {
    soundTone("pick");
    setDesignModalOpen(false);
    setCardModal(null);
    setPlanModalOpen(false);
    setUpstreamInspect(pillar);
  };

  const openPlanModal = () => {
    soundTone("pick");
    setDesignModalOpen(false);
    setCardModal(null);
    setUpstreamInspect(null);
    setPlanModalOpen(true);
  };

  const closeModal = () => {
    setDesignModalOpen(false);
    setCardModal(null);
    setUpstreamInspect(null);
    setPlanModalOpen(false);
  };

  const copySha = async (sha: string) => {
    if (!sha) return;
    try {
      await navigator.clipboard.writeText(sha);
      pushToast("已复制冻结包 SHA-256 摘要", "ok");
    } catch {
      pushToast(`摘要：${sha}`, "info");
    }
  };

  /* ---------------- sync actions ---------------- */

  const submitNote = async (text: string, scope: NoteScope): Promise<boolean> => {
    const clean = text.trim();
    if (!clean) {
      pushToast("先写下你的想法或要改的地方再提交", "warn");
      return false;
    }
    const next = await runAction(
      () => apiClient.createL1Note(selectedProjectId, { scope, content: clean }),
      "提交想法注记失败"
    );
    if (!next) return false;
    setL1State(next);
    soundTone("pick");
    pushToast("记下了：下一步 L1 生成会按你的话改", "ok");
    return true;
  };

  const handleAddNote = async () => {
    const ok = await submitNote(noteContent, resolvedNoteScope);
    if (ok) setNoteContent("");
  };

  const handleBoardNoteSubmit = async () => {
    const ok = await submitNote(boardNoteContent, "whiteboard");
    if (ok) setBoardNoteContent("");
  };

  const handleBoundarySubmit = async () => {
    if (isL1Frozen) {
      pushToast("策划案已冻结，无法重新修改 Step 0 定界", "warn");
      return;
    }
    const rawBudget = budgetDraft ?? hc.time_budget_minutes;
    if (!Number.isFinite(rawBudget) || rawBudget < 3 || rawBudget > 480) {
      pushToast("总时间预算需在 3~480 分钟之间", "err");
      return;
    }
    const next = await runAction(
      () =>
        apiClient.submitL1Boundary(selectedProjectId, {
          mode: modeDraft ?? hc.mode,
          reference_works: parseList(
            refsDraft ?? hc.reference_works.join(", ")
          ),
          session_duration:
            (durationDraft ?? hc.session_duration).trim() || hc.session_duration,
          art_style_lock: (artDraft ?? hc.art_style_lock).trim(),
          taboos: parseList(taboosDraft ?? hc.taboos.join(", ")),
          pillar_order: normalizePillars(pillarOrderDraft ?? hc.pillar_order),
          time_budget_minutes: rawBudget,
        }),
      "保存定界硬条件失败"
    );
    if (next) {
      setL1State(next);
      setPillarOrderDraft(null);
      const firstPillar = normalizePillars(next.hard_constraints.pillar_order)[0];
      setSelectedPillar(firstPillar);
      soundTone("stamp");
      // 1:1 对齐老版体验：锁定边界后立刻发首柱创意牌并直接进入 Step 1 选牌牌桌，不在 Step 0 展示白板图/HUD 线框图
      const dealt = await runAction(
        () => apiClient.dealL1Cards(selectedProjectId, { pillar: firstPillar }),
        "首柱发牌失败"
      );
      if (dealt) {
        setL1State(dealt);
        setViewStage("STEP1_IDEATION");
        await refreshOverview(selectedProjectId);
        soundTone("deal");
        pushToast(`已锁定边界并为「${PILLAR_LABELS[firstPillar]}」发出第一批创意牌`, "ok");
      } else {
        setViewStage("STEP1_IDEATION");
        await refreshOverview(selectedProjectId);
      }
    }
  };

  const handleEnterStep1 = async () => {
    const firstPillar = pillarOrder[0];
    const next = await runAction(
      () => apiClient.dealL1Cards(selectedProjectId, { pillar: firstPillar }),
      "首次发牌失败"
    );
    if (next) {
      setL1State(next);
      setViewStage("STEP1_IDEATION");
      setSelectedPillar(firstPillar);
      await refreshOverview(selectedProjectId);
      soundTone("deal");
      pushToast(`已为「${PILLAR_LABELS[firstPillar]}」发出第一批创意牌`, "ok");
    }
  };

  const handleDeal = async (redraw: boolean) => {
    if (currentPillar?.locked) return;
    const pillar = currentPillarName;
    const next = await runAction(
      () => apiClient.dealL1Cards(selectedProjectId, { pillar, redraw }),
      redraw ? "本柱重抽失败" : "发牌失败"
    );
    if (next) {
      setL1State(next);
      setViewStage("STEP1_IDEATION");
      setSelectedPillar(pillar);
      soundTone("deal");
      pushToast(
        redraw
          ? `已为「${PILLAR_LABELS[pillar]}」重抽一批全新视角`
          : `已为「${PILLAR_LABELS[pillar]}」发牌`,
        "ok"
      );
    }
  };

  const handleToggleTray = async (cardId: string) => {
    if (!currentPillar || currentPillar.locked) {
      pushToast("本柱已锁定，请先「解锁回溯」再调整选牌托盘", "warn");
      return;
    }
    const exists = currentPillar.tray_card_ids.includes(cardId);
    const nextIds = exists
      ? currentPillar.tray_card_ids.filter((id) => id !== cardId)
      : [...currentPillar.tray_card_ids, cardId];
    const next = await runAction(
      () =>
        apiClient.updateL1Tray(selectedProjectId, {
          pillar: currentPillarName,
          card_ids: nextIds,
        }),
      "更新选牌托盘失败"
    );
    if (next) {
      setL1State(next);
      soundTone("pick");
    }
  };

  const handleFuseTray = async (overridePrimaryId?: string) => {
    if (!currentPillar) return;
    const openFusionNotes = openNotes.filter((n) => n.scope === "fusion").length;
    if (
      currentPillar.tray_card_ids.length < 2 &&
      !(currentPillar.tray_card_ids.length === 1 && openFusionNotes > 0)
    ) {
      pushToast("至少选择 2 张卡片（或写下融合发言）再做融合检验", "warn");
      return;
    }
    const fUi = PILLAR_FUSION_UI[currentPillarName];
    const resolvedPrimary = fUi.requiresPrimary
      ? overridePrimaryId ||
        trayPrimaryByPillar[currentPillarName] ||
        currentPillar.primary_card_id ||
        currentPillar.tray_card_ids[0] ||
        ""
      : "";
    const next = await runAction(
      () =>
        apiClient.fuseL1Tray(selectedProjectId, {
          pillar: currentPillarName,
          primary_card_id: resolvedPrimary || undefined,
        }),
      "两两融合检验失败"
    );
    if (next) {
      setL1State(next);
      const sig = `${[...currentPillar.tray_card_ids].sort().join(",")}|${resolvedPrimary}`;
      setFusedSigByPillar((prev) => ({ ...prev, [currentPillarName]: sig }));
      const hasReject = (next.pillars[currentPillarName]?.fusion_results ?? []).some(
        (r) => r.verdict === "mutually_exclusive"
      );
      soundTone(hasReject ? "reject" : "fuse");
      pushToast(
        next.pillars[currentPillarName]?.fusion_summary || "融合检验已完成",
        hasReject ? "warn" : "ok"
      );
    }
  };

  const handleLockPillar = async (opts?: {
    nextPillar?: PillarName;
    skip?: boolean;
  }) => {
    if (!currentPillar) return;
    if (currentPillar.locked) return;
    const isSkip = Boolean(opts?.skip);
    if (!isSkip && currentPillar.tray_card_ids.length === 0) {
      pushToast("请先把中意卡片放入融合区，再锁定本维", "warn");
      return;
    }
    const pillar = currentPillarName;
    const fUi = PILLAR_FUSION_UI[pillar];
    const resolvedPrimary = fUi.requiresPrimary
      ? trayPrimaryByPillar[pillar] ||
        currentPillar.primary_card_id ||
        currentPillar.tray_card_ids[0] ||
        ""
      : "";
    setExtraMenuOpen(false);
    const next = await runAction(
      () =>
        apiClient.lockL1Pillar(
          selectedProjectId,
          isSkip
            ? { pillar, skip: true }
            : {
                pillar,
                card_ids: currentPillar.tray_card_ids,
                primary_card_id: resolvedPrimary || undefined,
                next_pillar: opts?.nextPillar ?? undefined,
              }
        ),
      isSkip ? "跳过本维度失败" : "锁定维度失败"
    );
    if (next) {
      setL1State(next);
      await refreshOverview(selectedProjectId);
      setSelectedPillar(null);
      setShowEliminated(false);
      soundTone("stamp");
      if (next.stage === "STEP2_SKELETON") {
        setViewStage("STEP2_SKELETON");
        const unselectedLabels = ALL_PILLARS.filter(
          (p) =>
            !next.hard_constraints.pillar_order.includes(p) ||
            next.pillars[p]?.skipped
        ).map((p) => PILLAR_LABELS[p]);
        const autoNote = unselectedLabels.length
          ? `（${unselectedLabels.join("、")}将由主策划承接核心方向自动直出）`
          : "";
        pushToast(
          `重点维度已全部定调${autoNote}，正在起草骨架 v0 并召集四方圆桌盲评…`,
          "ok"
        );
        const drafted = await runAction(
          () => apiClient.draftL1Skeleton(selectedProjectId),
          "起草唯一骨架失败"
        );
        if (drafted) {
          setL1State(drafted);
          await refreshOverview(selectedProjectId);
          const reviewed = await runAction(
            () => apiClient.reviewL1Skeleton(selectedProjectId),
            "四方圆桌盲评失败"
          );
          if (reviewed) {
            setL1State(reviewed);
            await refreshOverview(selectedProjectId);
            soundTone("fuse");
            const openCnt = reviewed.conflicts.filter((c) => c.status === "open").length;
            pushToast(
              `骨架 v0 与四方盲评已就绪：建议 ${reviewed.review_tickets.length} 条 · 分歧 ${openCnt} 项`,
              "ok"
            );
          }
        }
      } else {
        setViewStage("STEP1_IDEATION");
        const nextOrder = normalizePillars(next.hard_constraints.pillar_order);
        const nextPillar =
          opts?.nextPillar ??
          nextOrder[Math.min(next.current_pillar_index, nextOrder.length - 1)];
        const existingCards = nextPillar
          ? next.pillars[nextPillar]?.dealt_cards ?? []
          : [];
        if (nextPillar) setSelectedPillar(nextPillar);
        if (nextPillar && existingCards.length === 0) {
          const dealtNext = await runAction(
            () => apiClient.dealL1Cards(selectedProjectId, { pillar: nextPillar }),
            `为「${PILLAR_LABELS[nextPillar]}」发牌失败`
          );
          if (dealtNext) {
            setL1State(dealtNext);
            setSelectedPillar(nextPillar);
            soundTone("deal");
          }
        }
        pushToast(
          nextPillar
            ? `已${isSkip ? "跳过" : "锁定"}「${PILLAR_LABELS[pillar]}」，已承接前置定调为「${PILLAR_LABELS[nextPillar]}」发牌`
            : `已${isSkip ? "跳过" : "锁定"}「${PILLAR_LABELS[pillar]}」`,
          "ok"
        );
      }
    }
  };

  const handleAcceptAllPileA = async () => {
    const openTickets = l1State.review_tickets.filter(
      (t) => t.pile === "A" && t.status === "open"
    );
    if (openTickets.length === 0) return;
    const actions: Record<string, "accepted"> = {};
    for (const t of openTickets) actions[t.ticket_id] = "accepted";
    const next = await runAction(
      () =>
        apiClient.resolveL1Skeleton(selectedProjectId, {
          ticket_actions: actions,
        }),
      "批量采纳修改建议失败"
    );
    if (next) {
      setL1State(next);
      soundTone("stamp");
      pushToast(`已一次性采纳全部 ${openTickets.length} 条修改建议`, "ok");
    }
  };

  const handleUnlockPillar = async (pillar: PillarName) => {
    const next = await runAction(
      () => apiClient.unlockL1Pillar(selectedProjectId, { pillar }),
      "解锁回溯失败"
    );
    if (next) {
      setL1State(next);
      await refreshOverview(selectedProjectId);
      setViewStage("STEP1_IDEATION");
      setSelectedPillar(null);
      setShowEliminated(false);
      soundTone("pick");
      pushToast(`已解锁「${PILLAR_LABELS[pillar]}」及后续支柱，可重新选牌`, "ok");
    }
  };

  const requestUnlockPillar = (pillar: PillarName) => {
    if (
      !window.confirm(
        `解锁「${PILLAR_LABELS[pillar]}」及后续支柱以重新选牌，确定继续吗？`
      )
    ) {
      return;
    }
    void handleUnlockPillar(pillar);
  };

  const handleDraftSkeleton = async () => {
    const next = await runAction(
      () => apiClient.draftL1Skeleton(selectedProjectId),
      "起草唯一骨架失败"
    );
    if (next) {
      setL1State(next);
      setViewStage("STEP2_SKELETON");
      await refreshOverview(selectedProjectId);
      soundTone("deal");
      pushToast("唯一骨架 v0 已起草完成", "ok");
    }
  };

  const handleReviewSkeleton = async () => {
    const next = await runAction(
      () => apiClient.reviewL1Skeleton(selectedProjectId),
      "发起四方圆桌盲评失败"
    );
    if (next) {
      setL1State(next);
      setViewStage("STEP2_SKELETON");
      const openConflicts = next.conflicts.filter((c) => c.status === "open").length;
      soundTone("fuse");
      pushToast(
        `圆桌盲评完成：堆 A ${next.review_tickets.length} 条 · 硬冲突 ${openConflicts} 项`,
        "ok"
      );
    }
  };

  const handleResolveTicket = async (
    ticketId: string,
    action: "accepted" | "backlogged" | "escalated"
  ) => {
    const next = await runAction(
      () =>
        apiClient.resolveL1Skeleton(selectedProjectId, {
          ticket_actions: { [ticketId]: action },
        }),
      "批复修改单失败"
    );
    if (next) {
      setL1State(next);
      soundTone("pick");
    }
  };

  const handleResolveConflict = async (
    conflictId: string,
    decision: Record<string, string>
  ) => {
    const next = await runAction(
      () =>
        apiClient.resolveL1Skeleton(selectedProjectId, {
          conflict_decisions: { [conflictId]: decision },
        }),
      "裁决冲突失败"
    );
    if (next) {
      setL1State(next);
      soundTone("pick");
      pushToast("已记录冲突裁决", "ok");
    }
  };

  const handleMergeSkeleton = async () => {
    const next = await runAction(
      () => apiClient.mergeL1Skeleton(selectedProjectId),
      "合稿冻结骨架失败"
    );
    if (next) {
      setL1State(next);
      setViewStage("STEP3_FILL");
      await refreshOverview(selectedProjectId);
      soundTone("stamp");
      pushToast("已合稿冻结骨架 v1，正在并行展开详细设计…", "ok");
      const filled = await runAction(
        () => apiClient.fillL1Detail(selectedProjectId),
        "并行展开详设失败"
      );
      if (filled) {
        setL1State(filled);
        setViewStage("STEP3_FILL");
        await refreshOverview(selectedProjectId);
        soundTone("fuse");
        setReqTab("system");
        pushToast("详细设计已生成，可查看四张需求表、文案与理解复述", "ok");
      }
    }
  };

  const handleFillDetail = async () => {
    const next = await runAction(
      () => apiClient.fillL1Detail(selectedProjectId),
      "并行展开详设失败"
    );
    if (next) {
      setL1State(next);
      setViewStage("STEP3_FILL");
      await refreshOverview(selectedProjectId);
      soundTone("fuse");
      setReqTab("system");
      pushToast("详细设计已生成，可查看四张需求表、文案与理解复述", "ok");
    }
  };

  const handleRunAudit = async () => {
    const next = await runAction(
      () => apiClient.runL1Audit(selectedProjectId),
      "运行双轨体检失败"
    );
    if (next) {
      setL1State(next);
      setViewStage("STEP4_AUDIT");
      await refreshOverview(selectedProjectId);
      const blockers = next.audit_report.issues.filter(
        (i) => i.severity === "blocker" && !i.waived
      ).length;
      soundTone("fuse");
      pushToast(
        next.audit_report.passed
          ? "双轨体检通过，可确认定稿进入 Step 5 终审"
          : `体检发现 ${blockers} 项阻断问题，可自动修补、人工修订或豁免`,
        next.audit_report.passed ? "ok" : "warn"
      );
    }
  };

  const handleAutoRepair = async () => {
    const next = await runAction(
      () =>
        apiClient.repairL1Audit(selectedProjectId, { mode: "auto_repair" }),
      "定向自动修补失败"
    );
    if (next) {
      setL1State(next);
      setViewStage("STEP4_AUDIT");
      await refreshOverview(selectedProjectId);
      soundTone("fuse");
      pushToast(
        next.audit_report.passed
          ? "已自动修复并通过全部体检项"
          : `已完成第 ${next.audit_report.repair_round} 轮修复，请查看最新体检结果`,
        next.audit_report.passed ? "ok" : "warn"
      );
    }
  };

  const handleWaiveIssue = async (issueId: string) => {
    const next = await runAction(
      () =>
        apiClient.repairL1Audit(selectedProjectId, {
          mode: "manual_waive",
          waive_issue_ids: [issueId],
        }),
      "豁免问题失败"
    );
    if (next) {
      setL1State(next);
      setViewStage("STEP4_AUDIT");
      await refreshOverview(selectedProjectId);
      soundTone("pick");
      pushToast(
        next.audit_report.passed
          ? "已记录人工豁免，双轨体检通过"
          : "已记录人工豁免，仍有其他阻断项待处理",
        "ok"
      );
    }
  };

  const handleFixIssue = async (issueId: string) => {
    const next = await runAction(
      () =>
        apiClient.repairL1Audit(selectedProjectId, {
          mode: "fix_issue",
          issue_ids: [issueId],
        }),
      "一键修复失败"
    );
    if (next) {
      setL1State(next);
      setViewStage("STEP4_AUDIT");
      await refreshOverview(selectedProjectId);
      soundTone("fuse");
      const remainingBlockers = next.audit_report.issues.filter(
        (i) => i.severity === "blocker" && !i.waived
      ).length;
      pushToast(
        next.audit_report.passed
          ? "已按体检建议完成一键修复，双轨体检通过"
          : `已按体检建议完成修复，仍有 ${remainingBlockers} 项阻断待处理`,
        next.audit_report.passed ? "ok" : "warn"
      );
    }
  };

  const handleManualEdit = async () => {
    const key = manualEditKey.trim();
    const value = manualEditValue.trim();
    if (!key || !value) {
      pushToast("请填写字段 Key 与修订后的值", "warn");
      return;
    }
    const next = await runAction(
      () =>
        apiClient.repairL1Audit(selectedProjectId, {
          mode: "manual_edit",
          manual_edits: { [key]: value },
        }),
      "人工定向修订失败"
    );
    if (next) {
      setL1State(next);
      setViewStage("STEP4_AUDIT");
      await refreshOverview(selectedProjectId);
      setManualEditValue("");
      soundTone("stamp");
      pushToast(
        next.audit_report.passed
          ? "人工定向修订已生效并通过体检"
          : "人工定向修订已生效，仍有待修项",
        next.audit_report.passed ? "ok" : "warn"
      );
    }
  };

  const handleFreeze = async () => {
    const name = directorName.trim() || "主创导演";
    const next = await runAction(
      () =>
        apiClient.freezeL1Plan(selectedProjectId, {
          director_name: name,
          enabled_golden_sparks: selectedSparks,
        }),
      "冻结签发失败"
    );
    if (next) {
      setL1State(next);
      setViewStage("STEP5_REVIEW");
      await refreshOverview(selectedProjectId);
      soundTone("stamp");
      pushToast(
        `已定稿并冻结策划包 ${next.frozen_bundle?.spec_version ?? ""}`,
        "ok"
      );
    }
  };

  const handleGoToL2 = async () => {
    const l2 = await runAction(
      () => apiClient.handshakeL2(selectedProjectId),
      "送入 L2 交接安检失败"
    );
    if (!l2) return;
    await Promise.all([
      refreshL2(selectedProjectId),
      refreshOverview(selectedProjectId),
    ]);
    soundTone("fuse");
    pushToast("已送入 L2 制作排程", "ok");
    setActiveLayer("l2");
  };

  const handleApplyRevision = async () => {
    if (!bundle) return;
    const caseId = revisionCaseId.trim();
    const summary = revisionSummary.trim();
    if (!caseId) {
      pushToast("请填写裁决案件编号 adjudication_case_id", "warn");
      return;
    }
    if (!summary) {
      pushToast("请填写改案摘要 revision_summary", "warn");
      return;
    }
    const baseVersion = revisionBaseVersion.trim() || bundle.spec_version;
    const next = await runAction(
      () =>
        apiClient.applyL1Revision(selectedProjectId, {
          adjudication_case_id: caseId,
          base_spec_version: baseVersion,
          revision_summary: summary,
          affected_req_ids: parseList(revisionAffectedIds),
          director_name:
            revisionDirectorName.trim() ||
            bundle.signed_by ||
            directorName.trim() ||
            "主创导演",
        }),
      "应用受控改案失败"
    );
    if (next) {
      setL1State(next);
      setViewStage("STEP5_REVIEW");
      await refreshOverview(selectedProjectId);
      setRevisionCaseId("");
      setRevisionBaseVersion("");
      setRevisionSummary("");
      setRevisionAffectedIds("");
      setRevisionDirectorName("");
      soundTone("stamp");
      pushToast(
        `已应用受控改案，冻结策划包升版 v${next.frozen_bundle?.spec_version ?? ""}`,
        "ok"
      );
    }
  };

  const downloadActiveSvg = () => {
    const active = l1State.whiteboards.find((b) => b.board_id === designBoardId) ?? l1State.whiteboards[0];
    if (!active) return;
    try {
      const blob = new Blob([active.svg_markup], {
        type: "image/svg+xml;charset=utf-8",
      });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `${selectedProjectId || "game"}-${active.board_id}.svg`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
      pushToast("已开始下载白板 SVG", "ok");
    } catch (err) {
      pushToast(
        `导出失败：${err instanceof Error ? err.message : String(err)}`,
        "err"
      );
    }
  };

  /* ---------------- derived view data ---------------- */

  const step0Order = pillarOrderDraft ?? pillarOrder;
  const step0Unselected = ALL_PILLARS.filter((p) => !step0Order.includes(p));
  const step0Budget = budgetDraft ?? hc.time_budget_minutes;
  const step0Duration = durationDraft ?? hc.session_duration;
  const firstPillar = pillarOrder[0];
  const firstPillarSel = l1State.pillars[firstPillar];
  const canEnterStep1 =
    l1State.whiteboards.length > 0 &&
    !isL1Frozen &&
    (l1State.stage === "STEP0_BOUNDARY" ||
      (l1State.stage === "STEP1_IDEATION" &&
        Boolean(firstPillarSel) &&
        firstPillarSel.dealt_cards.length === 0 &&
        !firstPillarSel.locked));

  const dealtCards = currentPillar?.dealt_cards ?? [];
  const eliminatedCards = currentPillar?.eliminated_cards ?? [];
  const trayIds = currentPillar?.tray_card_ids ?? [];
  const trayCards = trayIds
    .map((id) => dealtCards.find((card) => card.card_id === id))
    .filter((card): card is IdeationCard => Boolean(card));
  const fusionResults = currentPillar?.fusion_results ?? [];
  const fusionUI = PILLAR_FUSION_UI[currentPillarName];
  const resolvedPrimaryId = fusionUI.requiresPrimary
    ? (trayPrimaryByPillar[currentPillarName] &&
        trayIds.includes(trayPrimaryByPillar[currentPillarName] as string)
        ? (trayPrimaryByPillar[currentPillarName] as string)
        : currentPillar?.primary_card_id &&
            trayIds.includes(currentPillar.primary_card_id)
          ? currentPillar.primary_card_id
          : trayIds[0] ?? "")
    : "";
  const openFusionNotesCount = openNotes.filter((n) => n.scope === "fusion").length;
  const currentTraySig = `${[...trayIds].sort().join(",")}|${resolvedPrimaryId}`;
  const expectedPairs = (trayIds.length * (trayIds.length - 1)) / 2;
  const serverFusionMatches =
    Boolean(currentPillar?.fusion_summary) &&
    (trayIds.length === 1 ||
      (fusionResults.length === expectedPairs &&
        fusionResults.every(
          (r) => trayIds.includes(r.card_a_id) && trayIds.includes(r.card_b_id)
        ))) &&
    (!fusionUI.requiresPrimary ||
      !currentPillar?.primary_card_id ||
      currentPillar.primary_card_id === resolvedPrimaryId);
  const fusionMatches =
    trayIds.length > 0 &&
    (fusedSigByPillar[currentPillarName] === currentTraySig ||
      serverFusionMatches);
  const isFusionRejected =
    fusionMatches &&
    fusionResults.some((r) => r.verdict === "mutually_exclusive");
  const needsFusionBeforeLock =
    trayCards.length > 0 &&
    !fusionMatches &&
    (trayCards.length >= 2 || openFusionNotesCount > 0);
  const canCommitNow =
    trayCards.length > 0 &&
    !currentPillar?.locked &&
    !needsFusionBeforeLock &&
    !isFusionRejected;

  const trayDockCls = !fusionMatches
    ? ""
    : isFusionRejected
      ? " rejected"
      : fusionResults.every((r) => r.verdict === "compatible")
        ? " compatible"
        : "";
  const nextUnlockedAfterLock = pillarOrder.find(
    (p) => p !== currentPillarName && !l1State.pillars[p]?.locked
  );
  const extraPillars = ALL_PILLARS.filter((p) => !pillarOrder.includes(p));
  const lockLabel = nextUnlockedAfterLock
    ? `锁定「${PILLAR_LABELS[currentPillarName]}」→ 进入「${PILLAR_LABELS[nextUnlockedAfterLock]}」`
    : `锁定「${PILLAR_LABELS[currentPillarName]}」→ 进入评审`;
  const primaryTrayBtnLabel =
    trayCards.length === 0
      ? "点击上方卡牌收入融合区"
      : needsFusionBeforeLock
        ? trayCards.length === 1 && openFusionNotesCount > 0
          ? "按我的发言融合预览 (1 张)"
          : fusionUI.requiresPrimary
            ? `按主次融合检验 (${trayCards.length} 张)`
            : `编织叙事定调 (${trayCards.length} 张)`
        : isFusionRejected
          ? "重新检验"
          : lockLabel;
  const trayGuide = fusionUI.guide;
  const rollRound = (currentPillar?.reroll_count ?? 0) + 1;
  const seenAnglesCount =
    (currentPillar?.seen_angles?.length ?? 0) || dealtCards.length;
  const prefetchReady = Boolean(currentPillar?.prefetch_ready);
  const lockedPillars = pillarOrder.filter(
    (p) =>
      l1State.pillars[p]?.locked &&
      !l1State.pillars[p]?.skipped &&
      p !== currentPillarName
  );
  const lastLockedOther =
    lockedPillars.length > 0 ? lockedPillars[lockedPillars.length - 1] : null;
  const openNotesRibbon = (hint: string) => {
    if (openNotes.length === 0) return null;
    const latest = openNotes[openNotes.length - 1];
    return (
      <div className="open-notes-ribbon">
        <div className="open-notes-ribbon-left">
          <span className="open-notes-dot" aria-hidden="true" />
          <span>✎ 有 {openNotes.length} 条待带入发言：</span>
          <span className="open-notes-preview">{latest?.content ?? ""}</span>
        </div>
        <span className="panel-hint">{hint}</span>
        <button
          type="button"
          className="quiet-btn btn-xs gold-outline"
          onClick={() => openNotePanel("auto")}
        >
          打开「我想说」
        </button>
      </div>
    );
  };

  // Step 2 derived
  const hasSkeleton =
    skel.modules.length > 0 ||
    skel.experience_beats.length > 0 ||
    skel.highlight_anchors.length > 0;
  const pileA = l1State.review_tickets.filter((t) => t.pile === "A");
  const pileB = l1State.conflicts;
  const openConflicts = pileB.filter((c) => c.status === "open");
  const pendingACount = pileA.filter((t) => t.status === "open").length;
  const seatState = (seatKey: string, seatLabel: string) => {
    if (skel.frozen) return { cls: "passed", text: "✓ 已合稿" };
    const tickets = l1State.review_tickets.filter((t) => t.seat === seatKey);
    const involvedConflicts = l1State.conflicts.filter(
      (c) => c.left_seat === seatLabel || c.right_seat === seatLabel
    );
    if (tickets.length === 0 && involvedConflicts.length === 0) {
      return { cls: "", text: hasSkeleton ? "待评审" : "待起草" };
    }
    const openCount =
      tickets.filter((t) => t.status === "open").length +
      involvedConflicts.filter((c) => c.status === "open").length;
    if (openCount === 0) return { cls: "passed", text: "✓ 已确认" };
    return {
      cls: "has-props",
      text: `${tickets.length + involvedConflicts.length} 条意见`,
    };
  };

  // Step 3 derived
  const allReqs: RequirementItem[] = [
    ...dp.system_requirements,
    ...dp.scene_requirements,
    ...dp.art_requirements,
    ...dp.audio_requirements,
  ];
  const totalReqsCount = allReqs.length;
  const copy = dp.copywriting;
  const copyCount =
    copy.character_roster.length +
    copy.scene_dialogues.length +
    copy.ui_hints.length;
  const detailFilled =
    totalReqsCount > 0 ||
    dp.restatements.length > 0 ||
    Boolean(dp.master_plan_markdown.trim()) ||
    copyCount > 0;
  const acTotals = {
    hard: allReqs.filter((r) => r.acceptance_strength === "hard_constraint").length,
    target: allReqs.filter((r) => r.acceptance_strength === "adjustable_target").length,
    advisory: allReqs.filter((r) => r.acceptance_strength === "polish_suggestion").length,
  };
  const reqTabs: { key: ReqTab; label: string; count: number }[] = [
    { key: "system", label: DISC_ZH.system, count: dp.system_requirements.length },
    { key: "scene", label: DISC_ZH.scene, count: dp.scene_requirements.length },
    { key: "art", label: DISC_ZH.art, count: dp.art_requirements.length },
    { key: "audio", label: DISC_ZH.audio, count: dp.audio_requirements.length },
    { key: "copy", label: "文案与角色名册", count: copyCount },
    { key: "restate", label: "理解复述", count: dp.restatements.length },
  ];
  const isReqCategoryTab =
    reqTab === "system" || reqTab === "scene" || reqTab === "art" || reqTab === "audio";
  const activeReqList: RequirementItem[] =
    reqTab === "system"
      ? dp.system_requirements
      : reqTab === "scene"
        ? dp.scene_requirements
        : reqTab === "art"
          ? dp.art_requirements
          : reqTab === "audio"
            ? dp.audio_requirements
            : [];
  const searchTokens = reqSearch.trim().toLowerCase().split(/\s+/).filter(Boolean);
  const filteredActiveReqs = activeReqList.filter((r) => {
    if (reqStrengthFilter !== "all" && r.acceptance_strength !== reqStrengthFilter) {
      return false;
    }
    if (searchTokens.length === 0) return true;
    const blob =
      `${r.req_id} ${r.title} ${r.description} ${r.acceptance_criteria} ${r.module_id}`.toLowerCase();
    return searchTokens.every((q) => blob.includes(q));
  });
  const step3TrackDefs: { track: string; label: string }[] = [
    { track: "systems", label: "系统规则详设" },
    { track: "scenes", label: "场景与美术音频" },
    { track: "copywriting", label: "文案与角色名册" },
    { track: "restatements", label: "四工种理解复述" },
  ];
  const step3Tracks = step3TrackDefs.map((def) => {
    const delta = l1Deltas.find((d) => d.track === def.track);
    const progress = delta
      ? Math.round(Math.max(0, Math.min(1, delta.progress)) * 100)
      : detailFilled
        ? 100
        : 0;
    return {
      track: def.track,
      label: delta?.label || def.label,
      progress,
      detail: delta?.detail || "",
    };
  });
  const step3Pct = Math.round(
    step3Tracks.reduce((sum, t) => sum + t.progress, 0) / step3Tracks.length
  );
  const step3Running = l1Deltas.some((d) => d.progress > 0 && d.progress < 1);
  const step3AllDone = step3Tracks.every((t) => t.progress >= 100);
  const step3Phase = step3Running
    ? "并行撰写中"
    : step3AllDone
      ? "全部完成"
      : "待开始";
  const step3Workers = Array.from(
    new Set(
      l1Deltas
        .filter((d) => d.progress > 0 && d.progress < 1 && d.active_actor)
        .map((d) => d.active_actor)
    )
  );
  const step3LatestDetail =
    [...l1Deltas]
      .sort((a, b) => Date.parse(b.timestamp) - Date.parse(a.timestamp))[0]?.detail ||
    "";
  const charCards = copy.character_roster.map((rec, idx) => {
    const fallback = recordFallback(rec);
    return {
      name: pickRec(rec, ["name", "character", "char_name"], `角色 ${idx + 1}`),
      role: pickRec(rec, ["role", "identity", "title"], ""),
      voice: pickRec(rec, ["voice", "tone", "personality", "style"], fallback || "口吻与全局基调一致"),
    };
  });
  const sceneGroups = (() => {
    const map = new Map<string, { scene: string; lines: { speaker: string; line: string }[] }>();
    for (const rec of copy.scene_dialogues) {
      const scene = pickRec(rec, ["scene", "scene_title", "chapter"], "场景对白");
      const speaker = pickRec(rec, ["speaker", "character", "name"], "旁白");
      const line = pickRec(
        rec,
        ["line", "text", "dialogue", "content"],
        recordFallback(rec) || "（空台词）"
      );
      const group = map.get(scene) ?? { scene, lines: [] };
      group.lines.push({ speaker, line });
      map.set(scene, group);
    }
    return Array.from(map.values());
  })();
  const uiHints = copy.ui_hints.map((h, idx) => ({
    where: pickRec(h, ["key", "where", "location", "scene", "ui"], `界面提示 ${idx + 1}`),
    text: pickRec(h, ["text", "content", "copy", "hint"], recordFallback(h) || "（空）"),
  }));

  // Step 4 derived
  const unwaivedBlockers = audit.issues.filter(
    (i) => i.severity === "blocker" && !i.waived
  );
  const count4A = audit.issues.filter((i) => i.track === "4A_rules").length;
  const count4B = audit.issues.filter((i) => i.track === "4B_experience").length;
  const filteredIssues = audit.issues.filter((i) =>
    auditTrackFilter === "all" ? true : i.track === auditTrackFilter
  );
  const auditHasRun =
    audit.issues.length > 0 ||
    Boolean(audit.experience_summary) ||
    audit.repair_round > 0 ||
    audit.passed;
  const autoRepairAtLimit =
    audit.repair_round >= audit.max_repair_rounds || audit.circuit_broken;
  const canAutoRepair =
    auditHasRun && !audit.passed && !autoRepairAtLimit && !isL1Frozen;
  const canProceedStep5 =
    audit.passed || audit.circuit_broken || (auditHasRun && autoRepairAtLimit);
  const sealChecks = [
    { label: "需求表齐备", ok: totalReqsCount > 0 },
    { label: "无未豁免阻断项", ok: unwaivedBlockers.length === 0 },
    { label: "四工种理解复述齐备", ok: dp.restatements.length >= 4 },
    {
      label: "亮点锚点 2-4 处",
      ok: skel.highlight_anchors.length >= 2 && skel.highlight_anchors.length <= 4,
    },
    {
      label: "4A 硬规则清扫",
      ok: !audit.issues.some((i) => i.track === "4A_rules" && !i.waived),
    },
    { label: "双轨体检通过", ok: audit.passed },
  ];
  const manualKeySuggestions: string[] = [
    "pitch_10s",
    "master_plan_markdown",
    ...allReqs.flatMap((r) => [
      `req:${r.req_id}.description`,
      `req:${r.req_id}.title`,
      `req:${r.req_id}.acceptance_criteria`,
    ]),
    ...skel.modules.flatMap((m) => [
      `module:${m.module_id}.summary`,
      `module:${m.module_id}.name`,
      `module:${m.module_id}.interaction_contract`,
    ]),
    ...skel.highlight_anchors.flatMap((a) => [
      `anchor:${a.anchor_id}.player_check_hint`,
      `anchor:${a.anchor_id}.title`,
      `anchor:${a.anchor_id}.description`,
    ]),
  ];

  // Step 5 derived
  const finalSystemReqs = bundle ? bundle.system_requirements : dp.system_requirements;
  const finalSceneReqs = bundle ? bundle.scene_requirements : dp.scene_requirements;
  const finalArtReqs = bundle ? bundle.art_requirements : dp.art_requirements;
  const finalAudioReqs = bundle ? bundle.audio_requirements : dp.audio_requirements;
  const finalPitch = bundle ? bundle.pitch_10s : skel.pitch_10s;
  const finalAnchors = bundle ? bundle.highlight_anchors : skel.highlight_anchors;
  const finalRestatements = bundle ? bundle.restatements : dp.restatements;
  const canFreeze = l1State.stage === "STEP5_REVIEW" && audit.passed && !bundle;
  const waiverIssues = audit.issues.slice(0, 6);
  const hasUnresolvedBlockers = unwaivedBlockers.length > 0;

  // Drawer
  const drawerTabs: { id: DrawerTab; label: string }[] = [
    { id: "boundary", label: "背景与锚点" },
    { id: "outline", label: "设计大纲" },
    { id: "notes", label: `我的发言 (${l1State.notes.length})` },
    { id: "frozen", label: "冻结与版本" },
  ];
  const drawerSubtitle = `${overview?.project_name || l1State.revision_history[0]?.project_id || selectedProjectId || "项目"} · ${specVersion}`;

  // Modal derived
  const modalKind: "design" | "card" | "upstream" | "plan" | null =
    designModalOpen
      ? "design"
      : cardModal
        ? "card"
        : upstreamInspect
          ? "upstream"
          : planModalOpen
            ? "plan"
            : null;
  const activeBoard =
    l1State.whiteboards.find((b) => b.board_id === designBoardId) ??
    l1State.whiteboards[0];
  const modalTitle =
    modalKind === "design"
      ? "白板设计图 · 当前方案长什么样"
      : modalKind === "card"
        ? cardModal?.title ?? "卡片详情"
        : modalKind === "upstream" && upstreamInspect
          ? `已承接 · ${PILLAR_LABELS[upstreamInspect]}定调`
          : modalKind === "plan"
            ? "完整策划案预览"
            : "方案详情";
  const modalSubtitle =
    modalKind === "design"
      ? activeBoard?.title || "静态白板草图，随方案实时刷新"
      : modalKind === "card" && cardModal
        ? `${PILLAR_LABELS[cardModal.pillar]} · ${cardModal.angle_name ? `切入视角：${cardModal.angle_name} · ` : ""}${CARD_TIER_LABELS[cardModal.tier]}`
        : modalKind === "upstream"
          ? "当前维度的抽牌与融合均已自动承接此定调"
          : modalKind === "plan"
            ? "完整的玩法、剧情与视听方案总览"
            : "";

  return (
    <div id="app" className="app-shell">
      <header className="topbar">
        <div className="top-left">
          <div
            id="project-switcher"
            className={`project-switcher${projectMenuOpen ? " open" : ""}`}
          >
            <button
              id="project-trigger"
              type="button"
              className="project-trigger"
              aria-haspopup="listbox"
              aria-expanded={projectMenuOpen}
              title="切换或新建项目"
              onClick={() => setProjectMenuOpen((v) => !v)}
            >
              <span className="brand-suit" aria-hidden="true">
                ✦
              </span>
              <span id="project-current-name" className="project-current-name">
                {overview?.project_name || selectedProjectId}
              </span>
              <span className="project-caret" aria-hidden="true">
                ▾
              </span>
            </button>
            <div
              id="project-menu"
              className={`project-menu${projectMenuOpen ? "" : " hidden"}`}
              role="listbox"
              aria-label="切换或新建项目"
            >
              <div id="project-menu-head" className="project-menu-head">
                已有项目 · {projects.length}
              </div>
              <div id="project-menu-list" className="project-menu-list">
                {projects.map((p) => {
                  const active = p.project_id === selectedProjectId;
                  return (
                    <button
                      key={p.project_id}
                      type="button"
                      role="option"
                      aria-selected={active}
                      className={`project-menu-item${active ? " active" : ""}`}
                      title={p.project_name || p.project_id}
                      onClick={() => {
                        setProjectMenuOpen(false);
                        selectProject(p.project_id);
                      }}
                    >
                      <span className="pm-main">
                        <span className="pm-dot" aria-hidden="true" />
                        <span className="pm-name">
                          {p.project_name || p.project_id}
                        </span>
                      </span>
                      <span className="pm-right">
                        <span
                          className={`pm-stage${p.l1_stage === "FROZEN" ? " frozen" : ""}`}
                        >
                          {stageShortLabel(p.l1_stage)}
                        </span>
                        {active && (
                          <span className="pm-check" aria-hidden="true">
                            ✓
                          </span>
                        )}
                      </span>
                    </button>
                  );
                })}
              </div>
              <div className="project-menu-divider" />
              <button
                type="button"
                className="project-menu-new"
                onClick={() => {
                  setProjectMenuOpen(false);
                  setCreateProjectOpen(true);
                }}
              >
                <span className="pm-plus" aria-hidden="true">
                  +
                </span>
                <span>新建项目</span>
              </button>
            </div>
          </div>
          <span id="meta-sub" className={`meta-sub${showMeta ? "" : " hidden"}`}>
            {metaText}
          </span>
        </div>

        <nav className="step-nav" id="step-nav" aria-label="设计步骤">
          {LEGACY_STEPS.map((step, idx) => {
            const isDone = idx < stepStageIdx || l1State.stage === "FROZEN";
            const isActive = idx === activeStepIdx;
            return (
              <button
                key={step.stage}
                type="button"
                className={`step-item${isDone ? " done" : ""}${isActive ? " active" : ""}`}
                disabled={idx > stepStageIdx}
                onClick={() => {
                  soundTone("pick");
                  setViewStage(step.stage);
                }}
              >
                <span className="dot" />
                {step.label}
              </button>
            );
          })}
        </nav>

        <div className="top-right">
          {stageIdx >= 2 && l1State.whiteboards.length > 0 && (
            <button
              id="btn-design-boards-top"
              type="button"
              className="quiet-btn"
              title="查看白板设计图：当前方案的概念总览、首屏线框与场景路线"
              onClick={() => openDesignModal()}
            >
              设计图
            </button>
          )}
          <button
            id="btn-human-note"
            type="button"
            className={`quiet-btn${notePanelOpen ? " gold-outline" : ""}`}
            title="随时写下你的想法或修改意见，L1 下一步会照你的话改"
            onClick={() => {
              soundTone("pick");
              setNotePanelOpen((v) => !v);
            }}
          >
            {openNotesCount ? `✎ 我想说 (${openNotesCount})` : "✎ 我想说"}
          </button>
          <button
            id="btn-chat-toggle"
            type="button"
            className="quiet-btn chat-top-btn"
            title="查看 AI 策划团队实时讨论与记录"
            onClick={() => {
              document.getElementById("chat-pill")?.click();
            }}
          >
            <span className="chat-top-dot" aria-hidden="true" />
            <span id="btn-chat-label">讨论实况</span>
          </button>
          <button
            id="btn-settings"
            type="button"
            className="quiet-btn"
            title="配置 AI 模型"
            onClick={() => setModelCenterOpen(true)}
          >
            模型设置
          </button>
          <button
            id="btn-sound"
            type="button"
            className="quiet-btn"
            title="切换轻交互音效"
            onClick={() => {
              setSoundOn((v) => !v);
            }}
          >
            {soundOn ? "音效 开" : "音效 关"}
          </button>
          <button
            id="btn-archive"
            type="button"
            className="quiet-btn"
            onClick={() => setDrawerOpen(true)}
          >
            项目记录
          </button>
        </div>
      </header>

      <main id="stage" className="stage">
        {/* ================= STEP 0 · 灵感定界 ================= */}
        {activeStage === "STEP0_BOUNDARY" && (
          <>
            <section className="step0-wrap">
              <div className="stage-bar">
                <div className="stage-bar-left">
                  <h2>你的游戏想法</h2>
                  <span className="stage-tag">Step 0 · 灵感定界与硬条件锁</span>
                  <span className="dev-hours-badge">
                    ⏱ 预算 {step0Budget} 分钟
                  </span>
                </div>
              </div>

              <form
                className="game-card gold-card contract-card"
                onSubmit={(e) => {
                  e.preventDefault();
                  void handleBoundarySubmit();
                }}
              >
                <div className="card-ribbon">
                  <span className="ribbon-tag">STEP 00 · 灵感定界</span>
                  <span className="panel-hint">L1 只定 What，不教 How</span>
                </div>

                <textarea
                  className="hero-textarea"
                  readOnly
                  value={overview?.idea_text ?? ""}
                  placeholder="（项目灵感文本为空）"
                  aria-label="项目原始灵感（只读）"
                />

                <div
                  className="dev-time-bar"
                  role="group"
                  aria-label="单局时长快捷选择"
                >
                  <span className="dev-time-label">⏱ 单局时长</span>
                  <div className="dev-time-chips">
                    {DURATION_PRESETS.map((preset) => (
                      <button
                        key={preset.value}
                        type="button"
                        className={`dev-time-chip${step0Duration === preset.value ? " active" : ""}`}
                        disabled={isL1Frozen || isBusy}
                        onClick={() => {
                          soundTone("pick");
                          setDurationDraft(preset.value);
                        }}
                      >
                        {preset.value}
                        <span className="dtc-sub">{preset.sub}</span>
                      </button>
                    ))}
                  </div>
                </div>

                <div className="field-grid cols-3">
                  <div className="field">
                    <label htmlFor="s0-mode">构思模式</label>
                    <select
                      id="s0-mode"
                      className="select-box"
                      value={modeDraft ?? hc.mode}
                      disabled={isL1Frozen || isBusy}
                      onChange={(e) =>
                        setModeDraft(e.target.value as IdeationMode)
                      }
                    >
                      <option value="diverge">头脑风暴（每批 6 张 · 多 Flash 并发 + 预加载）</option>
                      <option value="refine">紧扣原设（每批 3 张 · 按原设细化）</option>
                    </select>
                  </div>
                  <div className="field">
                    <label htmlFor="s0-duration">单局时长</label>
                    <input
                      id="s0-duration"
                      className="input"
                      value={step0Duration}
                      disabled={isL1Frozen || isBusy}
                      placeholder="例如：3-5 分钟"
                      onChange={(e) => setDurationDraft(e.target.value)}
                    />
                  </div>
                  <div className="field">
                    <label htmlFor="s0-budget">
                      总时间预算（分钟）
                      <span className="field-note">3~480</span>
                    </label>
                    <input
                      id="s0-budget"
                      className="input"
                      type="number"
                      min={3}
                      max={480}
                      step={1}
                      value={step0Budget}
                      disabled={isL1Frozen || isBusy}
                      onChange={(e) => setBudgetDraft(Number(e.target.value))}
                    />
                  </div>
                  <div className="field">
                    <label htmlFor="s0-art">画风锁</label>
                    <input
                      id="s0-art"
                      className="input"
                      value={artDraft ?? hc.art_style_lock}
                      disabled={isL1Frozen || isBusy}
                      placeholder="例如：手绘墨水 / 复古纸雕 / 沉静暖金 2D"
                      onChange={(e) => setArtDraft(e.target.value)}
                    />
                  </div>
                  <div className="field">
                    <label htmlFor="s0-refs">
                      参考作品
                      <span className="field-note">（逗号分隔）</span>
                    </label>
                    <input
                      id="s0-refs"
                      className="input"
                      value={refsDraft ?? hc.reference_works.join(", ")}
                      disabled={isL1Frozen || isBusy}
                      placeholder="例如：雨夜当铺、纸牌叙事"
                      onChange={(e) => setRefsDraft(e.target.value)}
                    />
                  </div>
                  <div className="field">
                    <label htmlFor="s0-taboos">
                      禁忌事项
                      <span className="field-note">（逗号或换行分隔）</span>
                    </label>
                    <input
                      id="s0-taboos"
                      className="input"
                      value={taboosDraft ?? hc.taboos.join(", ")}
                      disabled={isL1Frozen || isBusy}
                      placeholder="例如：不要数值养成、不要长对话树"
                      onChange={(e) => setTaboosDraft(e.target.value)}
                    />
                  </div>
                  <div className="field full">
                    <label>
                      重点选牌方向
                      <span className="field-note">
                        （默认选 1~2 个重点逐维定调，其余维度自动承接直出，也可在牌桌「+ 顺延加选」）
                      </span>
                    </label>
                    <div className="pillar-picker">
                      {step0Order.map((p, idx) => (
                        <Fragment key={`picked-${p}`}>
                          {idx > 0 && (
                            <span className="pillar-sep" aria-hidden="true">
                              &gt;
                            </span>
                          )}
                          <button
                            type="button"
                            className="pillar-chip picked"
                            title="点击取消"
                            disabled={
                              isL1Frozen || isBusy || step0Order.length <= 1
                            }
                            onClick={() => {
                              soundTone("pick");
                              setPillarOrderDraft(
                                step0Order.filter((x) => x !== p)
                              );
                            }}
                          >
                            {idx + 1}. {PILLAR_SUIT[p]} {PILLAR_LABELS[p]}
                          </button>
                        </Fragment>
                      ))}
                      {step0Unselected.length > 0 && (
                        <span className="pillar-sep" aria-hidden="true">
                          |
                        </span>
                      )}
                      {step0Unselected.map((p) => (
                        <button
                          key={`unpicked-${p}`}
                          type="button"
                          className="pillar-chip"
                          title="点击设为优先 / 顺延"
                          disabled={isL1Frozen || isBusy}
                          onClick={() => {
                            soundTone("pick");
                            setPillarOrderDraft([...step0Order, p]);
                          }}
                        >
                          {PILLAR_SUIT[p]} {PILLAR_LABELS[p]}
                        </button>
                      ))}
                    </div>
                  </div>
                </div>

                <div className="form-footer">
                  <span className="panel-hint">
                    {isL1Frozen
                      ? "策划案已冻结；如需变更请使用 Step 5 受控升版（v1.x）。"
                      : "确认边界后将直接进入 Step 1 创意发牌牌桌；概念板与 HUD 线框图会在 Step 2 骨架成型后按需查看。"}
                  </span>
                  <div className="stage-bar-tools">
                    {canEnterStep1 && (
                      <button
                        type="button"
                        className="primary-btn"
                        disabled={isBusy}
                        onClick={() => void handleEnterStep1()}
                      >
                        进入 Step 1 创意发牌 →
                      </button>
                    )}
                    <button
                      type="submit"
                      className={canEnterStep1 ? "quiet-btn" : "primary-btn"}
                      disabled={isL1Frozen || isBusy}
                    >
                      {isL1Frozen
                        ? "已冻结"
                        : l1State.stage === "STEP0_BOUNDARY"
                          ? "生成创意牌 →"
                          : "保存边界并重新发牌 →"}
                    </button>
                  </div>
                </div>
              </form>
            </section>
          </>
        )}

        {/* ================= STEP 1 · 创意发牌 ================= */}
        {activeStage === "STEP1_IDEATION" && (
          <div className="table-section">
            <div className="stage-bar">
              <div className="stage-bar-left">
                <div className="pillar-stepper">
                  {pillarOrder.map((p, idx) => {
                    const sel = l1State.pillars[p];
                    const isLocked = Boolean(sel?.locked);
                    const isCurrent = p === currentPillarName;
                    const pSuit = PILLAR_SUIT[p];
                    const arrow =
                      idx > 0 ? (
                        <span className="ps-arrow" aria-hidden="true">
                          →
                        </span>
                      ) : null;
                    if (isLocked) {
                      const isSkipped = Boolean(sel?.skipped);
                      const lockedTitles = (sel?.locked_card_ids ?? [])
                        .map(
                          (id) =>
                            sel?.dealt_cards.find((c) => c.card_id === id)?.title
                        )
                        .filter((t): t is string => Boolean(t));
                      return (
                        <Fragment key={p}>
                          {arrow}
                          <button
                            type="button"
                            className={`pillar-step pillar-${p} done${isCurrent ? " active" : ""}`}
                            title={
                              isSkipped
                                ? `已跳过「${PILLAR_LABELS[p]}」（将由主策划承接自动直出；点击可回溯重选）`
                                : `已定调：${lockedTitles.length ? lockedTitles.join(" + ") : PILLAR_LABELS[p]}（点击查看或解锁回溯）`
                            }
                            onClick={() => {
                              soundTone("pick");
                              setSelectedPillar(p);
                            }}
                          >
                            <span className="ps-badge done">
                              {isSkipped ? "↷" : "✓"}
                            </span>
                            <span>
                              {pSuit} {PILLAR_LABELS[p]}
                            </span>
                            <span className="ps-state">
                              {isSkipped ? "已跳过" : "已定调"}
                            </span>
                          </button>
                        </Fragment>
                      );
                    }
                    if (isCurrent) {
                      return (
                        <Fragment key={p}>
                          {arrow}
                          <div
                            className={`pillar-step pillar-${p} active`}
                            title="当前正在筛选此维度"
                          >
                            <span className="ps-badge">{idx + 1}</span>
                            <span>
                              {pSuit} {PILLAR_LABELS[p]}
                            </span>
                            {trayCards.length > 0 && (
                              <span className="pt-count">{trayCards.length}</span>
                            )}
                          </div>
                        </Fragment>
                      );
                    }
                    return (
                      <Fragment key={p}>
                        {arrow}
                        <div
                          className={`pillar-step pillar-${p} pending`}
                          title="请先锁定当前维度后自动承接进入下一维度"
                        >
                          <span className="ps-badge">{idx + 1}</span>
                          <span>
                            {pSuit} {PILLAR_LABELS[p]}
                          </span>
                          <span className="ps-state">待解锁</span>
                        </div>
                      </Fragment>
                    );
                  })}
                </div>
                <span className="dev-hours-badge">⏱ 预算 {hc.time_budget_minutes} 分钟</span>
                <span
                  className="stage-tag"
                  title={`「${PILLAR_LABELS[currentPillarName]}」视角池：30 个常规视角 + 18 个脑洞视角`}
                >
                  第 {rollRound} 次 Roll · 「{PILLAR_LABELS[currentPillarName]}」已看 {seenAnglesCount}/48 视角（30 常规 + 18 脑洞）
                </span>
              </div>
              <div className="stage-bar-tools">
                {stageIdx >= 2 && l1State.whiteboards.length > 0 && (
                  <button
                    type="button"
                    className="quiet-btn"
                    onClick={() => openDesignModal()}
                  >
                    看白板设计图
                  </button>
                )}
                {!currentPillar?.locked &&
                  lockedPillars.length > 0 &&
                  !isL1Frozen && (
                    <button
                      type="button"
                      className="quiet-btn"
                      disabled={isBusy}
                      title={`跳过「${PILLAR_LABELS[currentPillarName]}」选牌，由主策划承接已锁定方向自动直出`}
                      onClick={() => void handleLockPillar({ skip: true })}
                    >
                      跳过此维 →
                    </button>
                  )}
                {currentPillar?.locked ? (
                  <button
                    type="button"
                    className="quiet-btn"
                    disabled={isBusy}
                    onClick={() => requestUnlockPillar(currentPillarName)}
                  >
                    ↩ 解锁回溯
                  </button>
                ) : dealtCards.length === 0 ? (
                  <button
                    type="button"
                    className="primary-btn"
                    disabled={isBusy || isL1Frozen}
                    onClick={() => void handleDeal(false)}
                  >
                    开始发牌 →
                  </button>
                ) : (
                  <button
                    type="button"
                    className="quiet-btn gold-outline"
                    disabled={isBusy || isL1Frozen}
                    title={
                      prefetchReady
                        ? "下一批全新视角已由 Flash 小模型在后台预加载完毕，点击秒换！融合区已挑卡牌不会丢失"
                        : "在本维度内随机重抽一批全新视角，融合区已挑卡牌不会丢失"
                    }
                    onClick={() => void handleDeal(true)}
                  >
                    {prefetchReady
                      ? "⚡ ↻ 随机 Roll 一批（已预加载）"
                      : "↻ 随机 Roll 一批"}
                  </button>
                )}
                {eliminatedCards.length > 0 && (
                  <button
                    type="button"
                    className="quiet-btn"
                    onClick={() => {
                      soundTone("pick");
                      setShowEliminated((v) => !v);
                    }}
                  >
                    {showEliminated ? "收起" : "已筛除"} ({eliminatedCards.length})
                  </button>
                )}
              </div>
            </div>

            {lockedPillars.length > 0 && (
              <div className="upstream-ribbon">
                <div className="ur-left">
                  <span className="ur-label">已承接前置定调</span>
                  <div className="ur-chips">
                    {lockedPillars.map((p) => {
                      const sel = l1State.pillars[p];
                      const summary = (sel?.locked_card_ids ?? [])
                        .map(
                          (id) =>
                            sel?.dealt_cards.find((c) => c.card_id === id)?.title
                        )
                        .filter((t): t is string => Boolean(t))
                        .map((t) => `「${t}」`)
                        .join(" + ");
                      return (
                        <button
                          key={p}
                          type="button"
                          className={`ur-chip pillar-${p}`}
                          title={`点击查看已锁定的「${PILLAR_LABELS[p]}」定调详情（当前抽牌已承接此方向）`}
                          onClick={() => openUpstreamModal(p)}
                        >
                          <span className="ur-suit">
                            {PILLAR_SUIT[p]} {PILLAR_LABELS[p]}
                          </span>
                          <span className="ur-text">{summary || "已定调"}</span>
                        </button>
                      );
                    })}
                  </div>
                </div>
                {lastLockedOther && (
                  <button
                    type="button"
                    className="quiet-btn ur-back"
                    title="解锁回退重选上一维度"
                    onClick={() => requestUnlockPillar(lastLockedOther)}
                  >
                    ↩ 重选「{PILLAR_LABELS[lastLockedOther]}」
                  </button>
                )}
              </div>
            )}

            {openNotesRibbon("融合预览与锁定时会按你的话改写定调")}

            {currentPillar?.locked && (
              <div className="ruling-banner">
                ✦ 本柱已锁定定调：{PILLAR_LABELS[currentPillarName]}
                。如需调整，请点击「↩ 解锁回溯」后重新选牌。
              </div>
            )}

            {dealtCards.length > 0 && (
              <section
                className={
                  dealtCards.length <= 3
                    ? "card-table-grid cols-3"
                    : "card-table-grid"
                }
              >
                {dealtCards.map((card, idx) => {
                  const inTray = trayIds.includes(card.card_id);
                  const dotCls = card.tier === "green" ? "ok" : "warn";
                  const compactPitch = card.contrast_hook
                    ? `${card.concrete_action} ${card.contrast_hook}`
                    : card.concrete_action;
                  return (
                    <article
                      key={card.card_id}
                      className={`game-card interactive play-card pillar-${card.pillar}${inTray ? " in-tray" : ""}`}
                      style={{ animationDelay: `${idx * 55}ms` }}
                      onClick={() => {
                        if (currentPillar?.locked) {
                          openCardDetail(card);
                        } else {
                          void handleToggleTray(card.card_id);
                        }
                      }}
                    >
                      <div className="card-top">
                        <span className="angle-tag">
                          {PILLAR_SUIT[card.pillar]}{" "}
                          {card.angle_name || PILLAR_LABELS[card.pillar]}
                          {card.is_wildcard ? " · 脑洞" : ""}
                        </span>
                        <span
                          className={`status-dot ${dotCls}`}
                          title={
                            card.tier === "green"
                              ? "体量合适，可直接落地"
                              : "创意出彩，建议精简范围落地"
                          }
                        />
                      </div>
                      <div className="card-mid">
                        <div className="card-title">{card.title}</div>
                        <div className="card-hairline" />
                        <p className="card-pitch">{compactPitch}</p>
                      </div>
                      <div className="card-foot">
                        {inTray ? (
                          <span className="card-role-mark">✓ 已在融合区</span>
                        ) : (
                          <span
                            className={`card-status ${dotCls}`}
                            title={
                              card.source_model
                                ? `由 ${card.source_model} 生成 · ${CARD_TIER_LABELS[card.tier]}`
                                : CARD_TIER_LABELS[card.tier]
                            }
                          >
                            {card.tier === "green" ? "易落地" : "需精简"}
                            {card.source_model ? ` · ${card.source_model}` : ""}
                          </span>
                        )}
                        <div className="card-mini-actions">
                          <button
                            type="button"
                            className={`card-chip-btn${inTray ? " active" : ""}`}
                            disabled={Boolean(currentPillar?.locked) || isBusy}
                            onClick={(e) => {
                              e.stopPropagation();
                              void handleToggleTray(card.card_id);
                            }}
                          >
                            {inTray ? "移出" : "+ 进融合区"}
                          </button>
                          <button
                            type="button"
                            className="card-chip-btn"
                            onClick={(e) => {
                              e.stopPropagation();
                              openCardDetail(card);
                            }}
                          >
                            详情
                          </button>
                        </div>
                      </div>
                    </article>
                  );
                })}
              </section>
            )}

            {dealtCards.length === 0 && (
              <div className="quiet-guide">
                「{PILLAR_LABELS[currentPillarName]}」尚未发牌，点击右上角「开始发牌 →」抽取第一批创意牌
              </div>
            )}

            {showEliminated && eliminatedCards.length > 0 && (
              <div>
                <div className="section-label-row">
                  <h3>已筛除红卡（{eliminatedCards.length} 张）</h3>
                  <span className="panel-hint">0-Token 初筛：可行性过低，不进入选牌托盘</span>
                </div>
                <section className="card-table-grid cols-3">
                  {eliminatedCards.map((card) => (
                    <article
                      key={card.card_id}
                      className={`game-card play-card pillar-${card.pillar}`}
                    >
                      <div className="card-top">
                        <span className="angle-tag">
                          {PILLAR_SUIT[card.pillar]} 已筛除红卡
                        </span>
                        <span className="status-dot danger" />
                      </div>
                      <div className="card-mid">
                        <div className="card-title">{card.title}</div>
                        <div className="card-hairline" />
                        <p className="card-pitch">{card.concrete_action}</p>
                      </div>
                      <div className="card-foot">
                        <span className="card-status warn">红卡 · 已筛除</span>
                      </div>
                    </article>
                  ))}
                </section>
              </div>
            )}

            <footer className="fusion-footer">
              {trayCards.length > 0 ? (
                <>
                  {currentPillar?.fusion_summary && (
                    <div className="game-card gold-card fusion-preview-card">
                      <div className="fp-head-row">
                        <div className="fp-head">
                          <span className="fp-badge">
                            {PILLAR_SUIT[currentPillarName]} 融合定调预览
                          </span>
                          <strong className="fp-title">
                            「{PILLAR_LABELS[currentPillarName]}」选牌托盘
                          </strong>
                        </div>
                        <button
                          type="button"
                          className="quiet-btn btn-xs"
                          title="写下补充想法，融合与锁定时会按你的话改写定调"
                          onClick={() => openNotePanel("fusion")}
                        >
                          ✎ 按我的想法改这条定调
                        </button>
                      </div>
                      <p className="fp-pitch">{currentPillar.fusion_summary}</p>
                      {fusionResults.length > 0 && (
                        <details className="opinion-more">
                          <summary>
                            查看 {fusionResults.length} 组两两融合检验明细
                          </summary>
                          <div className="opinion-more-body">
                            {fusionResults.map((fr, idx) => (
                              <div
                                key={idx}
                                className="verdict-note-row"
                                style={{ marginTop: idx > 0 ? 6 : 0 }}
                              >
                                <strong>
                                  {idx + 1}.{" "}
                                  {FUSION_VERDICT_LABELS[fr.verdict]}
                                </strong>
                                <span>
                                  {fr.reason}
                                  {fr.constraint_tip
                                    ? ` 约束建议：${fr.constraint_tip}`
                                    : ""}
                                </span>
                              </div>
                            ))}
                          </div>
                        </details>
                      )}
                    </div>
                  )}

                  <div
                    className={`tray-dock pillar-${currentPillarName}${trayDockCls}`}
                    id="tray-dock"
                  >
                    <div
                      className={`tray-zone-badge pillar-${currentPillarName}`}
                      title={trayGuide}
                    >
                      <span>
                        {PILLAR_SUIT[currentPillarName]} {fusionUI.title}
                      </span>
                      <span className="tz-cnt">{trayCards.length}/6</span>
                    </div>
                    <div className="tray-cards">
                      {trayCards.map((tc) => {
                        const isPrimary =
                          fusionUI.requiresPrimary &&
                          tc.card_id === resolvedPrimaryId;
                        return (
                          <div
                            key={tc.card_id}
                            className={`tray-chip pillar-${tc.pillar} checked${isPrimary ? " is-primary" : ""}`}
                            title="点击查看卡片详情"
                            onClick={() => openCardDetail(tc)}
                          >
                            <span className="tc-check">✓</span>
                            {fusionUI.requiresPrimary ? (
                              isPrimary ? (
                                <span className="tc-role primary">
                                  {fusionUI.primaryBadge}
                                </span>
                              ) : (
                                <>
                                  <span className="tc-role sub">
                                    {fusionUI.secondaryBadge}
                                  </span>
                                  {!currentPillar?.locked && (
                                    <button
                                      type="button"
                                      className="tc-promote"
                                      title={fusionUI.setPrimaryLabel}
                                      onClick={(e) => {
                                        e.stopPropagation();
                                        soundTone("pick");
                                        setTrayPrimaryByPillar((prev) => ({
                                          ...prev,
                                          [currentPillarName]: tc.card_id,
                                        }));
                                      }}
                                    >
                                      设为主
                                    </button>
                                  )}
                                </>
                              )
                            ) : (
                              <span className="tc-role facet">
                                {tc.angle_name || fusionUI.primaryBadge}
                              </span>
                            )}
                            <span>{tc.title}</span>
                            <span className="tc-round">
                              R{tc.round_index || 1}
                            </span>
                            <button
                              type="button"
                              className="rm"
                              title="从融合区移出"
                              disabled={Boolean(currentPillar?.locked) || isBusy}
                              onClick={(e) => {
                                e.stopPropagation();
                                void handleToggleTray(tc.card_id);
                              }}
                            >
                              ×
                            </button>
                          </div>
                        );
                      })}
                    </div>
                    <div className="tray-actions">
                      {!nextUnlockedAfterLock &&
                        extraPillars.length > 0 &&
                        canCommitNow && (
                          <div
                            className="extra-pillar-wrap"
                            id="extra-pillar-wrap"
                          >
                            <button
                              type="button"
                              className="quiet-btn"
                              id="btn-extra-pillar"
                              disabled={isBusy}
                              title="锁定当前维度后，继续承接进入另一个未选维度选牌"
                              onClick={() => {
                                soundTone("pick");
                                setExtraMenuOpen((v) => !v);
                              }}
                            >
                              + 顺延加选 ▾
                            </button>
                            <div
                              className={`extra-pillar-menu${extraMenuOpen ? "" : " hidden"}`}
                              id="extra-pillar-menu"
                            >
                              <div className="epm-head">
                                锁定「{PILLAR_LABELS[currentPillarName]}」并继续选下一维度
                              </div>
                              {extraPillars.map((ep) => (
                                <button
                                  key={ep}
                                  type="button"
                                  className={`epm-item pillar-${ep}`}
                                  onClick={() =>
                                    void handleLockPillar({ nextPillar: ep })
                                  }
                                >
                                  <span className="epm-suit">
                                    {PILLAR_SUIT[ep]}
                                  </span>
                                  <span>顺延进入「{PILLAR_LABELS[ep]}」</span>
                                </button>
                              ))}
                            </div>
                          </div>
                        )}
                      {fusionMatches &&
                        trayCards.length >= 2 &&
                        !currentPillar?.locked && (
                          <button
                            type="button"
                            className="quiet-btn"
                            disabled={isBusy}
                            title="重新按当前主次关系检验融合"
                            onClick={() => void handleFuseTray()}
                          >
                            重新检验
                          </button>
                        )}
                      {currentPillar?.locked ? (
                        <button
                          type="button"
                          className="quiet-btn"
                          disabled={isBusy}
                          onClick={() => requestUnlockPillar(currentPillarName)}
                        >
                          ↩ 解锁回溯
                        </button>
                      ) : (
                        <button
                          type="button"
                          className="primary-btn"
                          id="btn-tray-main"
                          disabled={trayCards.length === 0 || isBusy}
                          onClick={() => {
                            if (needsFusionBeforeLock || isFusionRejected) {
                              void handleFuseTray();
                            } else {
                              void handleLockPillar();
                            }
                          }}
                        >
                          {primaryTrayBtnLabel}
                        </button>
                      )}
                    </div>
                  </div>
                  {currentPillar?.fusion_summary ? (
                    <div className="fusion-caption">
                      {currentPillar.fusion_summary}
                    </div>
                  ) : (
                    <div className="quiet-guide">{trayGuide}</div>
                  )}
                </>
              ) : (
                <div className="quiet-guide">
                  {dealtCards.length === 0
                    ? "点击右上角「开始发牌 →」为当前支柱抽取第一批创意思路牌"
                    : trayGuide}
                </div>
              )}
            </footer>
          </div>
        )}

        {/* ================= STEP 2 · 骨架圆桌 ================= */}
        {activeStage === "STEP2_SKELETON" && (
          <div className="table-section">
            <div className="stage-bar">
              <div className="stage-bar-left">
                <h2>评审方案</h2>
                <span className="dev-hours-badge">⏱ 预算 {hc.time_budget_minutes} 分钟</span>
                <span className="stage-tag">
                  {skel.frozen
                    ? "大纲已锁定"
                    : !hasSkeleton
                      ? "等待主策划起草骨架 v0"
                      : `待处理：${pendingACount} 条建议 · ${openConflicts.length} 处分歧`}
                </span>
              </div>
              <div className="stage-bar-tools">
                {stageIdx >= 2 && l1State.whiteboards.length > 0 && (
                  <button
                    type="button"
                    className="quiet-btn"
                    onClick={() => openDesignModal()}
                  >
                    看白板设计图
                  </button>
                )}
                <button
                  type="button"
                  className="quiet-btn"
                  onClick={() => {
                    setDrawerTab("outline");
                    setDrawerOpen(true);
                  }}
                >
                  查看完整大纲
                </button>
                <button
                  type="button"
                  className="quiet-btn gold-outline"
                  disabled={isBusy || isL1Frozen}
                  onClick={() => void handleDraftSkeleton()}
                >
                  {hasSkeleton ? "重新起草骨架" : "起草骨架 v0"}
                </button>
                <button
                  type="button"
                  className="quiet-btn gold-outline"
                  disabled={isBusy || isL1Frozen || !hasSkeleton}
                  title={!hasSkeleton ? "请先起草骨架 v0" : "四位圆桌评委独立盲评骨架"}
                  onClick={() => void handleReviewSkeleton()}
                >
                  四方圆桌盲评
                </button>
              </div>
            </div>

            {openNotesRibbon("下一次合稿时会优先落实你的补充想法")}

            <section className="game-card gold-card pitch-card">
              <div className="pitch-head">
                <div className="pitch-head-left">
                  <span className="ds-badge">游戏速览 · 先对一下信息</span>
                  <span className="panel-hint">方案 {skel.version || "v0"}</span>
                </div>
                <div className="pitch-head-right">
                  <span className="panel-hint">
                    {skel.modules.length} 个核心模块 · {skel.highlight_anchors.length} 处亮点锚点
                  </span>
                  <span
                    className={`sev-pill ${skel.frozen ? "ok" : "soft"}`}
                  >
                    {skel.frozen
                      ? "✓ 大纲已锁定"
                      : hasSkeleton
                        ? "待你核对"
                        : "尚未起草"}
                  </span>
                </div>
              </div>
              <p className="pitch-text">
                {skel.pitch_10s || "主策划尚未起草骨架 v0，请点击上方「起草骨架 v0」。"}
              </p>
              {hasSkeleton && (
                <div className="pitch-align-bar">
                  <span className="pitch-align-question">
                    {pitchAlignedVersion === (skel.version || "v0")
                      ? "✓ 已确认：我们要做的就是这个游戏。"
                      : "先对一下：这和你想做的游戏是一回事吗？"}
                  </span>
                  <div className="pitch-align-actions">
                    {pitchAlignedVersion !== (skel.version || "v0") && (
                      <button
                        type="button"
                        className="quiet-btn gold-outline"
                        onClick={() => {
                          soundTone("pick");
                          setPitchAlignedVersion(skel.version || "v0");
                          pushToast("已记录：游戏速览与你的想法一致", "ok");
                        }}
                      >
                        ✓ 对，就是这个
                      </button>
                    )}
                    {!skel.frozen && (
                      <button
                        type="button"
                        className="quiet-btn"
                        onClick={() => openNotePanel("review")}
                      >
                        有出入，我要补充
                      </button>
                    )}
                  </div>
                </div>
              )}
            </section>

            {skel.experience_beats.length > 0 && (
              <div>
                <div className="section-label-row">
                  <h3>4 拍横向体验流</h3>
                  <span className="panel-hint">开局上手 → 核心操作 → 爽点抉择 → 结算重开</span>
                </div>
                <div className="echo-card-grid">
                  {skel.experience_beats.map((beat) => (
                    <article
                      key={beat.beat_index}
                      className="game-card echo-play-card"
                    >
                      <h4>
                        第 {beat.beat_index} 拍 · {beat.stage_label}
                      </h4>
                      <p>
                        <strong>玩家操作：</strong>
                        {beat.player_action}
                      </p>
                      <p>
                        <strong>系统反馈：</strong>
                        {beat.system_feedback}
                      </p>
                      <p>
                        <strong>情绪目标：</strong>
                        {beat.emotion_goal}
                      </p>
                    </article>
                  ))}
                </div>
              </div>
            )}

            {(skel.modules.length > 0 || skel.design_decisions.length > 0) && (
              <section className="game-card draft-summary-card">
                <div className="ds-head">
                  <span className="ds-badge">
                    方案骨架 · {skel.version || "v0"}
                  </span>
                  <span className="panel-hint">
                    {skel.modules.length} 个核心模块 · {skel.design_decisions.length} 条关键设计决策
                  </span>
                </div>
                <div className="outline-cols">
                  <div className="outline-group">
                    <div className="outline-group-title">⬡ 核心模块</div>
                    {skel.modules.map((m) => (
                      <div key={m.module_id} className="outline-item">
                        <strong>{m.name}</strong>
                        <span>{m.summary}</span>
                        {m.depends_on.length > 0 && (
                          <span>依赖模块：{m.depends_on.join("、")}</span>
                        )}
                        {m.interaction_contract && (
                          <span>交互契约：{m.interaction_contract}</span>
                        )}
                      </div>
                    ))}
                  </div>
                  <div className="outline-group">
                    <div className="outline-group-title">✦ 关键设计决策</div>
                    {skel.design_decisions.length === 0 ? (
                      <div className="panel-hint">暂无设计决策记录。</div>
                    ) : (
                      skel.design_decisions.map((decision, idx) => (
                        <div key={idx} className="outline-item">
                          <strong>决策 {idx + 1}</strong>
                          <span>{decision}</span>
                        </div>
                      ))
                    )}
                  </div>
                </div>
              </section>
            )}

            {skel.highlight_anchors.length > 0 && (
              <div>
                <div className="section-label-row">
                  <h3>
                    核心亮点检验锚点（{skel.highlight_anchors.length} 处 · 直连 L2 大粒度切片检验）
                  </h3>
                </div>
                <div className="matrix-grid">
                  {skel.highlight_anchors.map((anchor) => (
                    <article key={anchor.anchor_id} className="matrix-card">
                      <div className="matrix-pair">
                        <span>★ {anchor.title}</span>
                        <span>·</span>
                        <span>{HIGHLIGHT_KIND_LABELS[anchor.kind]}</span>
                      </div>
                      <div className="matrix-detail">{anchor.description}</div>
                      <div className="matrix-detail">
                        <strong>玩家检验要点：</strong>
                        {anchor.player_check_hint}
                      </div>
                      {anchor.related_module_ids.length > 0 && (
                        <div className="matrix-detail">
                          <strong>关联模块：</strong>
                          {anchor.related_module_ids.join("、")}
                        </div>
                      )}
                    </article>
                  ))}
                </div>
              </div>
            )}

            <div className="roundtable-strip" aria-label="四位圆桌评委状态">
              {SEATS.map((seat) => {
                const st = seatState(seat.key, seat.label);
                return (
                  <div
                    key={seat.key}
                    className={`rt-seat ${st.cls}`}
                    title={`${seat.label}：${st.text}`}
                  >
                    <span className="rt-seat-name">
                      {seat.suit} {seat.label}
                    </span>
                    <span className="rt-seat-status">{st.text}</span>
                  </div>
                );
              })}
            </div>

            <div>
              <div className="section-label-row">
                <h3>修改建议</h3>
                <div className="stage-bar-tools">
                  <span className="panel-hint">
                    采纳＝下一版按这条改 · 暂不采用＝留作以后备选 · 有争议＝交大家讨论
                  </span>
                  {pendingACount > 1 && !skel.frozen && !isL1Frozen && (
                    <button
                      type="button"
                      className="quiet-btn btn-xs gold-outline"
                      disabled={isBusy}
                      onClick={() => void handleAcceptAllPileA()}
                    >
                      ✓ 全部采纳 ({pendingACount})
                    </button>
                  )}
                </div>
              </div>
              <div className="opinion-spread">
                {pileA.length === 0 ? (
                  <div className="panel-hint">
                    暂无待处理的单条建议。
                  </div>
                ) : (
                  pileA.map((t) => {
                    const rSuit =
                      SEATS.find((s) => s.key === t.seat)?.suit || "✦";
                    const isHard =
                      t.severity === "blocker" || t.severity === "major";
                    return (
                      <article
                        key={t.ticket_id}
                        className={`game-card interactive opinion-card${t.status !== "open" ? " decided" : ""}`}
                      >
                        <div className="opinion-main">
                          <div className="opinion-head">
                            <span className="opinion-role">
                              {rSuit} {t.seat_label}
                            </span>
                            <span
                              className={`sev-pill ${isHard ? "hard" : "soft"}`}
                            >
                              {t.severity === "blocker"
                                ? "硬性红线 · 不能跳过"
                                : t.severity === "major"
                                  ? "重要建议"
                                  : "优化建议 · 可采纳可跳过"}
                            </span>
                          </div>
                          {t.target_module_id && (
                            <div className="opinion-targets">
                              <span className="opinion-targets-label">
                                影响到
                              </span>
                              <span className="opinion-target-chip">
                                {t.target_module_id}
                              </span>
                            </div>
                          )}
                          <div className="opinion-block">
                            <div className="opinion-kicker">问题出在哪</div>
                            <div className="opinion-lead">{t.issue}</div>
                          </div>
                          {t.suggestion && (
                            <div className="opinion-block opinion-fix">
                              <div className="opinion-kicker">建议怎么改</div>
                              <div className="opinion-fix-text">
                                {t.suggestion}
                              </div>
                            </div>
                          )}
                        </div>
                        <div className="opinion-actions">
                          {t.status !== "open" && (
                            <span className="sev-pill ok">
                              ✓ {TICKET_STATUS_LABELS[t.status] || t.status}
                            </span>
                          )}
                          {(
                            [
                              ["accepted", "采纳"],
                              ["backlogged", "暂不采用"],
                              ["escalated", "有争议，交大家讨论"],
                            ] as const
                          ).map(([act, label]) => (
                            <button
                              key={act}
                              type="button"
                              className={`quiet-btn${t.status === act ? " gold-outline" : ""}`}
                              disabled={isBusy || isL1Frozen}
                              onClick={() =>
                                void handleResolveTicket(t.ticket_id, act)
                              }
                            >
                              {label}
                            </button>
                          ))}
                        </div>
                      </article>
                    );
                  })
                )}
              </div>
            </div>

            <div>
              <div className="section-label-row">
                <h3>观点分歧</h3>
                <span className="panel-hint">
                  两边意见打架时，由圆桌或你来定一个方向
                </span>
              </div>
              {pileB.length === 0 ? (
                <div className="panel-hint">本轮没有跨部门观点分歧。</div>
              ) : (
                pileB.map((c) => {
                  const resolved = c.status === "resolved";
                  const note = conflictNotes[c.conflict_id] ?? "";
                  return (
                    <div
                      key={c.conflict_id}
                      className={`game-card duel-table${resolved ? "" : " gold-card"}`}
                      style={{ marginBottom: 14 }}
                    >
                      <div className="conflict-reason">
                        <div className="opinion-kicker">争议点</div>
                        <div className="opinion-lead">{c.title}</div>
                        {c.pillar_rule_proposal && (
                          <div className="opinion-alt">
                            核心方向裁定原则：{c.pillar_rule_proposal}
                          </div>
                        )}
                      </div>
                      <div className="duel-arena">
                        <div className="duel-side-card" style={{ display: "flex", flexDirection: "column" }}>
                          <div className="opinion-head">
                            <span className="opinion-role">
                              {SEATS.find((s) => s.label === c.left_seat)?.suit || "✦"}{" "}
                              {c.left_seat}
                            </span>
                            <span className="sev-pill soft">一方</span>
                          </div>
                          <div className="opinion-kicker">主张</div>
                          <div className="opinion-body">{c.left_position}</div>
                          {!resolved && (
                            <button
                              type="button"
                              className="quiet-btn gold-outline btn-xs"
                              style={{ marginTop: 10, alignSelf: "flex-start" }}
                              disabled={isBusy || isL1Frozen}
                              onClick={() =>
                                void handleResolveConflict(c.conflict_id, {
                                  mode: "left",
                                  resolution: c.left_position,
                                })
                              }
                            >
                              ✓ 直接采用这一方
                            </button>
                          )}
                        </div>
                        <div className="duel-vs">VS</div>
                        <div className="duel-side-card" style={{ display: "flex", flexDirection: "column" }}>
                          <div className="opinion-head">
                            <span className="opinion-role">
                              {SEATS.find((s) => s.label === c.right_seat)?.suit || "◈"}{" "}
                              {c.right_seat}
                            </span>
                            <span className="sev-pill soft">另一方</span>
                          </div>
                          <div className="opinion-kicker">主张</div>
                          <div className="opinion-body">{c.right_position}</div>
                          {!resolved && (
                            <button
                              type="button"
                              className="quiet-btn gold-outline btn-xs"
                              style={{ marginTop: 10, alignSelf: "flex-start" }}
                              disabled={isBusy || isL1Frozen}
                              onClick={() =>
                                void handleResolveConflict(c.conflict_id, {
                                  mode: "right",
                                  resolution: c.right_position,
                                })
                              }
                            >
                              ✓ 直接采用这一方
                            </button>
                          )}
                        </div>
                      </div>
                      <div className="duel-exits">
                        {resolved ? (
                          <>
                            <span className="sev-pill ok">
                              ✓ 已拍板 ·{" "}
                              {CONFLICT_MODE_LABELS[c.resolution_mode] ||
                                c.resolution_mode ||
                                "已解决"}
                            </span>
                            <div
                              className="opinion-body"
                              style={{ flex: 1, minWidth: 220 }}
                            >
                              {c.chosen_resolution || "—"}
                            </div>
                          </>
                        ) : (
                          <>
                            <span className="sev-pill soft">待拍板</span>
                            <div className="stage-bar-tools">
                              <button
                                type="button"
                                className={`quiet-btn${c.resolution_mode === "left" ? " gold-outline" : ""}`}
                                disabled={isBusy || isL1Frozen}
                                onClick={() =>
                                  void handleResolveConflict(c.conflict_id, {
                                    mode: "left",
                                    resolution: c.left_position,
                                  })
                                }
                              >
                                选左方
                              </button>
                              <button
                                type="button"
                                className={`quiet-btn${c.resolution_mode === "right" ? " gold-outline" : ""}`}
                                disabled={isBusy || isL1Frozen}
                                onClick={() =>
                                  void handleResolveConflict(c.conflict_id, {
                                    mode: "right",
                                    resolution: c.right_position,
                                  })
                                }
                              >
                                选右方
                              </button>
                              <button
                                type="button"
                                className={`quiet-btn${c.resolution_mode === "ai_compromise" ? " gold-outline" : ""}`}
                                disabled={isBusy || isL1Frozen}
                                onClick={() =>
                                  void handleResolveConflict(c.conflict_id, {
                                    mode: "ai_compromise",
                                    resolution: c.ai_compromise,
                                  })
                                }
                              >
                                采纳 AI 折中
                              </button>
                              <button
                                type="button"
                                className={`quiet-btn${c.resolution_mode === "pillar_rule" ? " gold-outline" : ""}`}
                                disabled={isBusy || isL1Frozen}
                                title="按核心方向裁定原则拍板"
                                onClick={() =>
                                  void handleResolveConflict(c.conflict_id, {
                                    mode: "pillar_rule",
                                    resolution: c.pillar_rule_proposal,
                                  })
                                }
                              >
                                按核心方向拍板
                              </button>
                            </div>
                          </>
                        )}
                      </div>
                      <div className="opinion-alt">
                        AI 折中参考：{c.ai_compromise}
                      </div>
                      <div className="stage-bar-tools">
                        <input
                          className="input"
                          style={{ flex: 1, minWidth: 220 }}
                          value={note}
                          disabled={isBusy || isL1Frozen}
                          placeholder={
                            resolved
                              ? "想改定案？直接写新的决定…"
                              : "或自己直接写定案（免等 AI）…"
                          }
                          onChange={(e) =>
                            setConflictNotes((prev) => ({
                              ...prev,
                              [c.conflict_id]: e.target.value,
                            }))
                          }
                        />
                        <button
                          type="button"
                          className="quiet-btn btn-xs"
                          disabled={
                            !note.trim() || isBusy || isL1Frozen
                          }
                          onClick={() => {
                            const text = note.trim();
                            if (!text) return;
                            void handleResolveConflict(c.conflict_id, {
                              mode: "custom",
                              resolution: text,
                              custom_text: text,
                            });
                          }}
                        >
                          {resolved ? "重改定案" : "直接定案"}
                        </button>
                      </div>
                    </div>
                  );
                })
              )}
            </div>

            <footer className="fusion-footer">
              {skel.frozen ? (
                <button
                  type="button"
                  className="primary-btn"
                  onClick={() => {
                    soundTone("pick");
                    setViewStage("STEP3_FILL");
                  }}
                >
                  展开详细设计 →
                </button>
              ) : (
                <>
                  <button
                    type="button"
                    className="primary-btn"
                    disabled={
                      isBusy || isL1Frozen || !hasSkeleton || openConflicts.length > 0
                    }
                    title={
                      openConflicts.length > 0
                        ? `尚有 ${openConflicts.length} 项堆 B 硬冲突未裁决`
                        : !hasSkeleton
                          ? "请先起草骨架 v0"
                          : ""
                    }
                    onClick={() => void handleMergeSkeleton()}
                  >
                    确认以上决定，合稿出新版 →
                  </button>
                  {openConflicts.length > 0 && (
                    <div className="panel-hint">
                      尚有 {openConflicts.length} 项跨部门硬冲突待拍板；处理完成后即可合稿。
                    </div>
                  )}
                </>
              )}
            </footer>
          </div>
        )}

        {/* ================= STEP 3 · 并行详设 ================= */}
        {activeStage === "STEP3_FILL" && (
          <div className="table-section">
            <div className="stage-bar">
              <div className="stage-bar-left">
                <h2>{detailFilled ? "详细设计" : "展开详细设计"}</h2>
                <span className="dev-hours-badge">⏱ 预算 {hc.time_budget_minutes} 分钟</span>
                <span className="stage-tag">
                  {skel.modules.length} 个核心模块 · {skel.highlight_anchors.length} 处亮点锚点 · 已生成 {totalReqsCount} 条具体需求
                </span>
              </div>
              <div className="stage-bar-tools">
                {stageIdx >= 2 && l1State.whiteboards.length > 0 && (
                  <button
                    type="button"
                    className="quiet-btn"
                    onClick={() => openDesignModal()}
                  >
                    看白板设计图
                  </button>
                )}
                {detailFilled && (
                  <button
                    type="button"
                    className="quiet-btn"
                    onClick={openPlanModal}
                  >
                    预览策划案
                  </button>
                )}
                <button
                  type="button"
                  className={detailFilled ? "quiet-btn" : "primary-btn"}
                  disabled={isBusy || isL1Frozen}
                  title={isL1Frozen ? "策划案已冻结，无法重新展开详设" : "并行展开四类详设、文案与理解复述"}
                  onClick={() => void handleFillDetail()}
                >
                  {detailFilled ? "重新生成详细设计" : "生成详细设计 →"}
                </button>
                {detailFilled && (
                  <button
                    type="button"
                    className="primary-btn"
                    disabled={isBusy}
                    onClick={() => {
                      if (auditHasRun || isL1Frozen) {
                        soundTone("pick");
                        setViewStage("STEP4_AUDIT");
                      } else {
                        void handleRunAudit();
                      }
                    }}
                  >
                    质量体检 →
                  </button>
                )}
              </div>
            </div>

            {openNotesRibbon("生成详细设计与文案包时会优先落实你的发言")}

            <div
              id="step3-progress-panel"
              className="s3-progress-panel"
              aria-live="polite"
            >
              <div className="s3-progress-head">
                <div className="s3-progress-title-row">
                  <span
                    className={`s3-progress-phase ${step3AllDone ? "is-done" : step3Running ? "is-run" : ""}`}
                  >
                    {step3Phase}
                  </span>
                  <span className="s3-progress-elapsed">
                    四轨并行 · 实时 stream_delta 进度
                  </span>
                </div>
                <span className="s3-progress-pct">{step3Pct}%</span>
              </div>
              <div
                className="s3-progress-track"
                role="progressbar"
                aria-valuenow={step3Pct}
                aria-valuemin={0}
                aria-valuemax={100}
              >
                <div
                  className={`s3-progress-fill${step3Running ? " is-animated" : ""}`}
                  style={{ width: `${step3Pct}%` }}
                />
              </div>
              <div className="s3-progress-metrics">
                {step3Tracks.map((t) => (
                  <span
                    key={t.track}
                    className={`s3-metric-pill${t.progress >= 100 ? " is-done" : ""}`}
                    title={t.detail}
                  >
                    {t.label} {t.progress}%
                  </span>
                ))}
              </div>
              {step3Workers.length > 0 && (
                <div className="s3-progress-workers">
                  {step3Workers.map((w) => (
                    <span key={w} className="s3-worker-chip">
                      <span className="s3-worker-dot" aria-hidden="true" />
                      {w}
                    </span>
                  ))}
                </div>
              )}
              <div className="s3-progress-milestone">
                {step3Running && step3LatestDetail
                  ? step3LatestDetail
                  : detailFilled
                    ? "详细设计已生成，可切换下方分类查看具体要求、文案名册与四工种理解复述。"
                    : "点击右上角「生成详细设计 →」，系统将并行展开系统、场景、文案与理解复述四轨。"}
              </div>
            </div>

            {!detailFilled ? (
              <div className="game-card gold-card outline-preview-card">
                <div className="outline-cols">
                  <div className="outline-group">
                    <div className="outline-group-title">⬡ 待补全系统（骨架模块）</div>
                    {skel.modules.length === 0 ? (
                      <div className="panel-hint">尚未冻结骨架模块，请先完成 Step 2 合稿。</div>
                    ) : (
                      skel.modules.map((m) => (
                        <div key={m.module_id} className="outline-item">
                          <strong>{m.name}</strong>
                          <span>{m.summary}</span>
                        </div>
                      ))
                    )}
                  </div>
                  <div className="outline-group">
                    <div className="outline-group-title">✦ 待补全亮点与体验拍点</div>
                    {skel.highlight_anchors.map((a) => (
                      <div key={a.anchor_id} className="outline-item">
                        <strong>★ {a.title}</strong>
                        <span>{a.player_check_hint}</span>
                      </div>
                    ))}
                    {skel.experience_beats.map((b) => (
                      <div key={b.beat_index} className="outline-item">
                        <strong>
                          第 {b.beat_index} 拍 · {b.stage_label}
                        </strong>
                        <span>{b.emotion_goal}</span>
                      </div>
                    ))}
                  </div>
                </div>
              </div>
            ) : (
              <>
                <div className="ac-summary-strip">
                  <span className="ac-badge hard">
                    硬底线 HARD · {acTotals.hard}
                  </span>
                  <span className="ac-badge target">
                    可调目标 TARGET · {acTotals.target}
                  </span>
                  <span className="ac-badge advisory">
                    打磨建议 ADVISORY · {acTotals.advisory}
                  </span>
                </div>

                <div className="req-toolbar">
                  <div className="req-filter-chips">
                    {reqTabs.map((tab) => (
                      <button
                        key={tab.key}
                        type="button"
                        className={`req-chip${reqTab === tab.key ? " active" : ""}`}
                        onClick={() => setReqTab(tab.key)}
                      >
                        {tab.label} {tab.count}
                      </button>
                    ))}
                  </div>
                  {isReqCategoryTab && (
                    <div className="req-filter-chips">
                      <span className="panel-hint">验收强度</span>
                      {(
                        [
                          ["all", "全部"],
                          ["hard_constraint", ACCEPTANCE_STRENGTH_LABELS.hard_constraint],
                          ["adjustable_target", ACCEPTANCE_STRENGTH_LABELS.adjustable_target],
                          ["polish_suggestion", ACCEPTANCE_STRENGTH_LABELS.polish_suggestion],
                        ] as const
                      ).map(([key, label]) => (
                        <button
                          key={key}
                          type="button"
                          className={`req-chip${reqStrengthFilter === key ? " active" : ""}`}
                          onClick={() => setReqStrengthFilter(key)}
                        >
                          {label}
                        </button>
                      ))}
                      <input
                        className="input"
                        style={{ maxWidth: 320 }}
                        value={reqSearch}
                        placeholder="搜关键词，例如：前摇读条、配色、对白、结算……"
                        onChange={(e) => setReqSearch(e.target.value)}
                      />
                    </div>
                  )}
                  <div className="panel-hint">
                    {isReqCategoryTab
                      ? `当前显示 ${filteredActiveReqs.length} / ${activeReqList.length} 条`
                      : reqTab === "copy"
                        ? "玩家进入游戏后会直接看到的中文台词、角色名与界面文字"
                        : "四工种对冻结方案的独立理解复述与风险提示"}
                  </div>
                </div>

                {isReqCategoryTab && (
                  <div id="req-list" className="req-list">
                    {filteredActiveReqs.length === 0 ? (
                      <div className="panel-hint">
                        没有找到符合条件的要求，换个筛选或关键词试试。
                      </div>
                    ) : (
                      filteredActiveReqs.map((r) => (
                        <article key={r.req_id} className="game-card req-card">
                          <div className="req-card-head">
                            <div className="req-badges">
                              <span
                                className={`req-disc-badge disc-${r.category}`}
                              >
                                {DISC_SUIT[r.category] || "✦"}{" "}
                                {DISC_ZH[r.category] || r.category}
                              </span>
                              <span
                                className={`ac-badge ${
                                  r.acceptance_strength === "hard_constraint"
                                    ? "hard"
                                    : r.acceptance_strength === "adjustable_target"
                                      ? "target"
                                      : "advisory"
                                }`}
                              >
                                {ACCEPTANCE_STRENGTH_LABELS[r.acceptance_strength]}
                              </span>
                              <span className="ac-id-code">{r.req_id}</span>
                              {r.module_id && (
                                <span className="opinion-target-chip">
                                  {r.module_id}
                                </span>
                              )}
                            </div>
                            <h4>{r.title}</h4>
                          </div>
                          <p className="req-lead">{r.description}</p>
                          <div className="req-detail-body">
                            <div className="req-section">
                              <div className="opinion-kicker">验收标准</div>
                              <div className="req-longtext">
                                {r.acceptance_criteria}
                              </div>
                            </div>
                            {r.asset_ids.length > 0 && (
                              <div className="req-section">
                                <div className="opinion-kicker">关联资产</div>
                                <div className="ds-chips">
                                  {r.asset_ids.map((asset) => (
                                    <span key={asset} className="draft-chip">
                                      {asset}
                                    </span>
                                  ))}
                                </div>
                              </div>
                            )}
                          </div>
                        </article>
                      ))
                    )}
                  </div>
                )}

                {reqTab === "copy" && (
                  <div>
                    <div className="copy-guide-card">
                      <div className="opinion-kicker">
                        整体文案基调（NAR-COPY-GUIDE）
                      </div>
                      <div className="copy-guide-text">
                        {copy.narration_briefing ||
                          "尚未生成旁白简报；可重新生成详细设计。"}
                      </div>
                    </div>
                    <div className="section-label-row">
                      <h3>全局角色名册（{charCards.length} 位）</h3>
                    </div>
                    {charCards.length === 0 ? (
                      <div className="panel-hint">暂无角色名册。</div>
                    ) : (
                      <div className="copy-char-grid">
                        {charCards.map((c, idx) => (
                          <div key={idx} className="copy-char-card">
                            <div className="copy-char-head">
                              <strong>{c.name}</strong>
                              <span className="copy-char-role">{c.role}</span>
                            </div>
                            <div className="copy-char-voice">{c.voice}</div>
                          </div>
                        ))}
                      </div>
                    )}
                    <div className="section-label-row">
                      <h3>逐场景玩家可见台词（{sceneGroups.length} 个场景）</h3>
                    </div>
                    {sceneGroups.length === 0 ? (
                      <div className="panel-hint">暂无场景对白。</div>
                    ) : (
                      <div className="copy-scene-list">
                        {sceneGroups.map((sc) => (
                          <article key={sc.scene} className="copy-scene-card">
                            <div className="copy-scene-head">
                              <h4>✦ {sc.scene}</h4>
                            </div>
                            <div className="copy-narration">
                              <span
                                className="opinion-kicker"
                                style={{ display: "block", marginBottom: 3 }}
                              >
                                开场简报 / 旁白
                              </span>
                              {copy.narration_briefing || "（无旁白简报）"}
                            </div>
                            <div>
                              <div
                                className="opinion-kicker"
                                style={{ marginBottom: 5 }}
                              >
                                角色对白（{sc.lines.length} 句）
                              </div>
                              <div className="copy-dialogue-list">
                                {sc.lines.map((ln, idx) => (
                                  <div key={idx} className="copy-dialogue-line">
                                    <span className="copy-speaker">
                                      {ln.speaker}
                                    </span>
                                    <span>「{ln.line}」</span>
                                  </div>
                                ))}
                              </div>
                            </div>
                          </article>
                        ))}
                      </div>
                    )}
                    <div className="section-label-row">
                      <h3>界面与提示文案（{uiHints.length} 处）</h3>
                    </div>
                    {uiHints.length === 0 ? (
                      <div className="panel-hint">暂无界面提示文案。</div>
                    ) : (
                      <div className="copy-ui-grid">
                        {uiHints.map((u, idx) => (
                          <div key={idx} className="copy-ui-item">
                            <span className="copy-ui-where">{u.where}</span>
                            <span className="copy-ui-text">{u.text}</span>
                          </div>
                        ))}
                      </div>
                    )}
                  </div>
                )}

                {reqTab === "restate" && (
                  <div className="echo-card-grid">
                    {dp.restatements.length === 0 ? (
                      <div className="panel-hint">暂无理解复述。</div>
                    ) : (
                      dp.restatements.map((rs) => (
                        <article
                          key={rs.discipline}
                          className="game-card echo-play-card"
                        >
                          <h4>
                            {DISC_SUIT[rs.discipline] || "✦"}{" "}
                            {rs.label || DISC_ZH[rs.discipline] || rs.discipline}
                          </h4>
                          <p>{rs.understanding}</p>
                          {rs.key_risks.length > 0 && (
                            <details className="opinion-more">
                              <summary>
                                关注风险（{rs.key_risks.length}）
                              </summary>
                              <div className="opinion-more-body">
                                {rs.key_risks.map((risk, idx) => (
                                  <div key={idx}>• {risk}</div>
                                ))}
                              </div>
                            </details>
                          )}
                        </article>
                      ))
                    )}
                  </div>
                )}

                <details className="summary-details">
                  <summary>
                    查看冻结骨架大纲（{skel.modules.length} 个模块 ·{" "}
                    {skel.highlight_anchors.length} 处亮点锚点）
                  </summary>
                  <div className="summary-details-body">
                    <div className="outline-cols">
                      <div className="outline-group">
                        <div className="outline-group-title">⬡ 骨架模块</div>
                        {skel.modules.map((m) => (
                          <div key={m.module_id} className="outline-item">
                            <strong>{m.name}</strong>
                            <span>{m.summary}</span>
                          </div>
                        ))}
                      </div>
                      <div className="outline-group">
                        <div className="outline-group-title">★ 亮点锚点</div>
                        {skel.highlight_anchors.map((a) => (
                          <div key={a.anchor_id} className="outline-item">
                            <strong>{a.title}</strong>
                            <span>{a.player_check_hint}</span>
                          </div>
                        ))}
                      </div>
                    </div>
                  </div>
                </details>
              </>
            )}
          </div>
        )}

        {/* ================= STEP 4 · 双轨体检 ================= */}
        {activeStage === "STEP4_AUDIT" && (
          <div className="table-section">
            <div className="stage-bar">
              <div className="stage-bar-left">
                <h2>质量体检</h2>
                <span className="dev-hours-badge">⏱ 预算 {hc.time_budget_minutes} 分钟</span>
                <span className="stage-tag">
                  {audit.passed
                    ? "全部通过"
                    : auditHasRun
                      ? `${unwaivedBlockers.length} 项阻断待修`
                      : "尚未运行双轨体检"}{" "}
                  · 已修补 {audit.repair_round}/{audit.max_repair_rounds} 轮
                  {audit.circuit_broken ? " · 已触发熔断" : ""}
                </span>
              </div>
              <div className="stage-bar-tools">
                {stageIdx >= 2 && l1State.whiteboards.length > 0 && (
                  <button
                    type="button"
                    className="quiet-btn"
                    onClick={() => openDesignModal()}
                  >
                    看白板设计图
                  </button>
                )}
                <button
                  type="button"
                  className="quiet-btn"
                  disabled={isBusy || isL1Frozen}
                  onClick={() => void handleRunAudit()}
                >
                  {auditHasRun ? "重检" : "运行双轨体检"}
                </button>
                <button
                  type="button"
                  className="quiet-btn gold-outline"
                  disabled={isBusy || isL1Frozen || !canAutoRepair}
                  title={
                    !auditHasRun
                      ? "请先运行双轨体检"
                      : audit.passed
                        ? "体检已通过"
                        : autoRepairAtLimit
                          ? "已达自动修补上限，请改用人工定向修订或人工豁免"
                          : "自动清洗骨架与需求表并重检"
                  }
                  onClick={() => void handleAutoRepair()}
                >
                  {autoRepairAtLimit
                    ? "已达自动修补上限"
                    : audit.repair_round > 0
                      ? `✦ 继续扩展自动修复 (${audit.repair_round}/${audit.max_repair_rounds})`
                      : "✦ 一键自动修复并重检"}
                </button>
                <button
                  type="button"
                  className={canProceedStep5 ? "primary-btn" : "quiet-btn"}
                  disabled={!canProceedStep5}
                  title={
                    canProceedStep5
                      ? "前往 Step 5 导演终审"
                      : "体检通过或达到修补上限后可进入 Step 5"
                  }
                  onClick={() => {
                    soundTone("pick");
                    setViewStage("STEP5_REVIEW");
                  }}
                >
                  确认定稿 →
                </button>
              </div>
            </div>

            <div className="audit-round-bar" aria-label="体检问题筛选与修补轮次">
              <span className="panel-hint">筛选：</span>
              {(
                [
                  ["all", `全部 ${audit.issues.length}`],
                  ["4A_rules", `4A 机械检查 ${count4A}`],
                  ["4B_experience", `4B 体验体检 ${count4B}`],
                ] as const
              ).map(([key, label]) => (
                <button
                  key={key}
                  type="button"
                  className={`audit-round-pill${auditTrackFilter === key ? " active" : ""}`}
                  onClick={() => setAuditTrackFilter(key)}
                >
                  {label}
                </button>
              ))}
              <span className="panel-hint">
                自动修补 {audit.repair_round}/{audit.max_repair_rounds} 轮
                {audit.circuit_broken ? " · 已触发熔断" : ""}
              </span>
            </div>

            {(audit.circuit_broken ||
              (auditHasRun && !audit.passed && autoRepairAtLimit)) && (
              <div className="audit-fuse-banner">
                <div>
                  <strong>
                    ⚠ 已触发自动修补熔断（已修补 {audit.repair_round} 轮）
                  </strong>
                  <div>
                    已达修补上限，请使用下方「人工定向修订」修改字段，或在问题卡片上显式豁免，也可进入 Step 5 由导演人工裁决签批。
                  </div>
                </div>
              </div>
            )}

            <div className="audit-seal-grid">
              {sealChecks.map((check) => (
                <div
                  key={check.label}
                  className="game-card audit-seal-card"
                >
                  <span>{check.label}</span>
                  <span
                    className={`status-dot ${check.ok ? "ok" : "danger"}`}
                    title={check.ok ? "通过" : "待处理"}
                  />
                </div>
              ))}
            </div>

            {audit.experience_summary && (
              <div
                className="game-card gold-card audit-issue-card"
                style={{
                  flexDirection: "row",
                  alignItems: "center",
                  justifyContent: "space-between",
                  gap: 12,
                }}
              >
                <span className="opinion-body">
                  {audit.experience_summary}
                </span>
                <span
                  className={`sev-pill ${audit.passed ? "ok" : "hard"}`}
                >
                  {audit.passed
                    ? "通过"
                    : `${unwaivedBlockers.length} 项待修`}
                </span>
              </div>
            )}

            <div className="audit-issues-list">
              {!auditHasRun ? (
                <div className="hn-empty">
                  尚未运行双轨体检。点击右上角「运行双轨体检」开始 4A 硬规则 + 4B 体验体检。
                </div>
              ) : filteredIssues.length === 0 ? (
                <div className="hn-empty">
                  当前筛选下没有体检问题。
                </div>
              ) : (
                filteredIssues.map((issue) => {
                  const isMech = issue.track === "4A_rules";
                  return (
                    <article
                      key={issue.issue_id}
                      className="game-card audit-issue-card"
                    >
                      <div className="opinion-head">
                        <span className="opinion-role">
                          {issue.node_ref || "整体方案"}
                        </span>
                        <span
                          className={`sev-pill ${issue.severity === "blocker" ? "hard" : "soft"}`}
                        >
                          {issue.severity === "blocker" ? "需修复" : "建议优化"}
                        </span>
                      </div>
                      <div className="issue-meta-row">
                        <span
                          className={`issue-layer-tag ${isMech ? "mech" : "exp"}`}
                        >
                          {isMech ? "4A 机械检查" : "4B 体验体检"}
                        </span>
                        <span className="ac-id-code">{issue.issue_id}</span>
                        {issue.waived && (
                          <span className="sev-pill ok">✓ 已豁免</span>
                        )}
                      </div>
                      <div
                        className="opinion-kicker"
                        style={{ marginTop: 8 }}
                      >
                        哪里不对
                      </div>
                      <div className="opinion-body">{issue.message}</div>
                      {issue.suggestion && (
                        <div
                          className="opinion-block opinion-fix"
                          style={{ marginTop: 8 }}
                        >
                          <div className="opinion-kicker">建议怎么改</div>
                          <div className="opinion-fix-text">
                            {issue.suggestion}
                          </div>
                        </div>
                      )}
                      <div className="audit-issue-foot">
                        {issue.waived ? (
                          <span className="panel-hint">
                            已记录人工豁免，冻结时将随体检记录归档
                          </span>
                        ) : (
                          <>
                            <button
                              type="button"
                              className="quiet-btn gold-outline btn-xs"
                              disabled={isBusy || isL1Frozen}
                              title="按体检建议自动修订骨架、文案与需求并重新体检"
                              onClick={() => void handleFixIssue(issue.issue_id)}
                            >
                              ✦ 一键修复
                            </button>
                            <button
                              type="button"
                              className="quiet-btn btn-xs"
                              disabled={isBusy || isL1Frozen}
                              title="显式豁免该问题；全部阻断项处理完后体检自动通过"
                              onClick={() => void handleWaiveIssue(issue.issue_id)}
                            >
                              显式豁免
                            </button>
                          </>
                        )}
                      </div>
                    </article>
                  );
                })
              )}
            </div>

            <section className="game-card audit-issue-card">
              <div className="opinion-head">
                <span className="opinion-role">✎ 人工定向修订</span>
                <span className="sev-pill soft">manual_edit</span>
              </div>
              <p className="panel-hint" style={{ lineHeight: 1.6 }}>
                直接修订骨架或需求字段并立即重检：支持 pitch_10s、master_plan_markdown、req:&lt;req_id&gt;.description、module:&lt;module_id&gt;.summary、anchor:&lt;anchor_id&gt;.player_check_hint 等字段 Key（可从输入框下拉选择或直接输入）。
              </p>
              <div className="patch-form-grid">
                <div className="field">
                  <label htmlFor="manual-edit-key">
                    字段 Key
                    <span className="field-note">（选择或输入）</span>
                  </label>
                  <input
                    id="manual-edit-key"
                    className="input"
                    list="manual-edit-key-list"
                    value={manualEditKey}
                    disabled={isBusy || isL1Frozen}
                    placeholder="例如：pitch_10s 或 req:SYS-001.description"
                    onChange={(e) => setManualEditKey(e.target.value)}
                  />
                  <datalist id="manual-edit-key-list">
                    {manualKeySuggestions.map((key) => (
                      <option key={key} value={key} />
                    ))}
                  </datalist>
                </div>
                <div className="field">
                  <label htmlFor="manual-edit-value">修订后的值</label>
                  <textarea
                    id="manual-edit-value"
                    className="textarea"
                    rows={4}
                    value={manualEditValue}
                    disabled={isBusy || isL1Frozen}
                    placeholder="填写新的字段内容……"
                    onChange={(e) => setManualEditValue(e.target.value)}
                  />
                </div>
                <div className="form-footer">
                  <span className="panel-hint">
                    提交将调用 repairL1Audit（manual_edit），系统会立即重跑 4A + 4B 双轨体检。
                  </span>
                  <button
                    type="button"
                    className="primary-btn"
                    disabled={
                      isBusy ||
                      isL1Frozen ||
                      !manualEditKey.trim() ||
                      !manualEditValue.trim()
                    }
                    onClick={() => void handleManualEdit()}
                  >
                    应用人工修订并重检
                  </button>
                </div>
              </div>
            </section>
          </div>
        )}

        {/* ================= STEP 5 / FROZEN · 导演终审 ================= */}
        {(activeStage === "STEP5_REVIEW" || activeStage === "FROZEN") && (
          <>
            <div className="table-section" style={{ maxWidth: 860 }}>
              <div className="stage-bar">
                <div className="stage-bar-left">
                  <h2>{bundle ? "已定稿导出" : "确认定稿"}</h2>
                  {bundle && (
                    <button
                      type="button"
                      className="sha-pill"
                      title={`点击复制完整规范化 SHA-256 摘要：${bundle.canonical_sha256}`}
                      onClick={() => void copySha(bundle.canonical_sha256)}
                    >
                      SHA {bundle.canonical_sha256.slice(0, 12)}…
                    </button>
                  )}
                </div>
                <div className="stage-bar-tools">
                  <button
                    type="button"
                    className="quiet-btn"
                    onClick={() => openDesignModal()}
                  >
                    看白板设计图
                  </button>
                  <button
                    type="button"
                    className="quiet-btn gold-outline"
                    onClick={() => {
                      setReqTab("system");
                      setViewStage("STEP3_FILL");
                    }}
                  >
                    具体要求（{totalReqsCount} 条）
                  </button>
                </div>
              </div>

              <div className="game-card gold-card signoff-card">
                <div className="pitch-head">
                  <div className="pitch-head-left">
                    <span className="ds-badge">
                      游戏速览 · {bundle ? `v${bundle.spec_version}` : `方案 ${skel.version || "v1"}`}
                    </span>
                    <span className="dev-hours-badge">
                      ⏱ 预算 {hc.time_budget_minutes} 分钟
                    </span>
                  </div>
                  <div className="pitch-head-right">
                    <span
                      className={`sev-pill ${bundle ? "ok" : audit.passed ? "ok" : "hard"}`}
                    >
                      {bundle
                        ? "✓ 已冻结"
                        : audit.passed
                          ? "✓ 体检已通过"
                          : `${unwaivedBlockers.length} 项阻断待处理`}
                    </span>
                  </div>
                </div>

                <p className="signoff-pitch">
                  {finalPitch || "尚未起草 10 秒卖点。"}
                </p>

                <div
                  className="step5-counts-bar step5-counts"
                  aria-label="四张纯需求表条目统计"
                >
                  <div className="step5-count-cell">
                    <span>⬡ 程序系统</span>
                    <strong>{finalSystemReqs.length}</strong>
                  </div>
                  <div className="step5-count-cell">
                    <span>✦ 场景</span>
                    <strong>{finalSceneReqs.length}</strong>
                  </div>
                  <div className="step5-count-cell">
                    <span>◈ 美术视觉</span>
                    <strong>{finalArtReqs.length}</strong>
                  </div>
                  <div className="step5-count-cell">
                    <span>♪ 音频声景</span>
                    <strong>{finalAudioReqs.length}</strong>
                  </div>
                </div>

                {finalAnchors.length > 0 && (
                  <div>
                    <div className="section-label-row">
                      <h3>核心亮点检验锚点（{finalAnchors.length} 处）</h3>
                      <span className="panel-hint">
                        直连 L2 大粒度切片检验
                      </span>
                    </div>
                    <div className="matrix-grid">
                      {finalAnchors.map((anchor) => (
                        <article key={anchor.anchor_id} className="matrix-card">
                          <div className="matrix-pair">
                            <span>★ {anchor.title}</span>
                            <span>·</span>
                            <span>{HIGHLIGHT_KIND_LABELS[anchor.kind]}</span>
                          </div>
                          <div className="matrix-detail">{anchor.description}</div>
                          <div className="matrix-detail">
                            <strong>玩家检验要点：</strong>
                            {anchor.player_check_hint}
                          </div>
                        </article>
                      ))}
                    </div>
                  </div>
                )}

                {finalRestatements.length > 0 && (
                  <div className="signoff-echo-grid">
                    {finalRestatements.map((rs) => (
                      <div key={rs.discipline} className="kv-card">
                        <div className="k">
                          {DISC_SUIT[rs.discipline] || "✦"}{" "}
                          {rs.label || DISC_ZH[rs.discipline] || rs.discipline}
                        </div>
                        <div className="v">{rs.understanding}</div>
                        {rs.key_risks.length > 0 && (
                          <details className="opinion-more">
                            <summary>
                              绝不做成 / 关注风险（{rs.key_risks.length}）
                            </summary>
                            <div className="opinion-more-body">
                              {rs.key_risks.map((risk, idx) => (
                                <div key={idx}>• {risk}</div>
                              ))}
                            </div>
                          </details>
                        )}
                      </div>
                    ))}
                  </div>
                )}

                <div className="step5-waiver-box">
                  <div className="step5-waiver-title">
                    {hasUnresolvedBlockers
                      ? `⚠ 体检熔断待人工裁决（遗留 ${unwaivedBlockers.length} 项阻断）`
                      : audit.passed
                        ? `人工签批确认 · 体检已通过${audit.issues.length > 0 ? `（提示/豁免记录 ${audit.issues.length} 项）` : "，无遗留阻断项"}`
                        : "人工签批确认 · 等待双轨体检通过"}
                  </div>
                  <div className="step5-waiver-list">
                    {waiverIssues.length === 0 ? (
                      <div>
                        •{" "}
                        {auditHasRun
                          ? "本次体检未发现需修复或豁免的问题，可直接在下方签字冻结策划包。"
                          : "尚未运行双轨体检，请先返回 Step 4 运行体检后再定稿。"}
                      </div>
                    ) : (
                      waiverIssues.map((issue) => (
                        <div key={issue.issue_id}>
                          • {issue.waived ? "【已豁免】" : issue.severity === "blocker" ? "【阻断】" : "【提示】"}{" "}
                          {issue.message}
                        </div>
                      ))
                    )}
                    {audit.issues.length > 6 && (
                      <div className="panel-hint">
                        …… 另有 {audit.issues.length - 6} 项，可返回 Step 4 查看完整体检清单
                      </div>
                    )}
                  </div>
                  {hasUnresolvedBlockers && (
                    <label className="waiver-check-row">
                      <input
                        type="checkbox"
                        checked={waiverAck}
                        onChange={(e) => setWaiverAck(e.target.checked)}
                      />
                      <span>
                        我已审阅上述遗留问题，确认由导演人工裁决并继续定稿流程。
                      </span>
                    </label>
                  )}
                  {!audit.passed && (
                    <button
                      type="button"
                      className="quiet-btn btn-xs"
                      onClick={() => setViewStage("STEP4_AUDIT")}
                    >
                      ← 返回 Step 4 处理
                    </button>
                  )}
                </div>

                {dp.golden_sparks.length > 0 && (
                  <div className="outline-group">
                    <div className="outline-group-title">
                      ★ 额外亮眼脑洞 · 选择是否纳入本版冻结快照
                    </div>
                    {dp.golden_sparks.map((spark, idx) => {
                      const id = pickRec(
                        spark,
                        ["spark_id", "id", "title"],
                        `spark-${idx}`
                      );
                      const title = pickRec(
                        spark,
                        ["title", "name", "text"],
                        id
                      );
                      const desc = pickRec(
                        spark,
                        ["description", "desc", "summary", "scope_cost"],
                        ""
                      );
                      const active = bundle
                        ? bundle.enabled_golden_sparks.includes(id)
                        : selectedSparks.includes(id);
                      return (
                        <div
                          key={`${id}-${idx}`}
                          className="kv-card"
                          style={{
                            display: "flex",
                            justifyContent: "space-between",
                            alignItems: "center",
                            gap: 12,
                            borderColor: "var(--gold-border-soft)",
                          }}
                        >
                          <div>
                            <div
                              className="k"
                              style={{ color: "var(--gold)" }}
                            >
                              ★ 额外亮眼脑洞 · {id}
                            </div>
                            <div className="v">
                              <strong>{title}</strong>
                              {desc ? `：${desc}` : ""}
                            </div>
                          </div>
                          <button
                            type="button"
                            className={`quiet-btn${active ? " gold-outline" : ""}`}
                            disabled={Boolean(bundle) || isBusy}
                            onClick={() => {
                              soundTone("pick");
                              setSelectedSparks((prev) =>
                                prev.includes(id)
                                  ? prev.filter((x) => x !== id)
                                  : [...prev, id]
                              );
                            }}
                          >
                            {active ? "✓ 已加入本版" : "暂不加入"}
                          </button>
                        </div>
                      );
                    })}
                  </div>
                )}

                {bundle ? (
                  <>
                    <div
                      className="kv-card"
                      style={{ borderColor: "var(--gold-border-soft)" }}
                    >
                      <div
                        className="k"
                        style={{ color: "var(--gold)" }}
                      >
                        ✦ 已定稿冻结 · 由 {bundle.signed_by || "导演"} 签字
                      </div>
                      <div className="v">
                        版本 <strong>v{bundle.spec_version}</strong> · 冻结时间{" "}
                        {formatDateTime(bundle.signed_at)}
                        {bundle.enabled_golden_sparks.length > 0
                          ? ` · 已启用额外脑洞：${bundle.enabled_golden_sparks.join("、")}`
                          : " · 未启用额外脑洞"}
                      </div>
                      <div className="sha-box" style={{ marginTop: 8 }}>
                        {bundle.canonical_sha256}
                      </div>
                    </div>
                    <div className="signoff-bar">
                      <span className="panel-hint">
                        冻结快照目录：{bundle.snapshot_dir || "—"}
                      </span>
                      <div className="stage-bar-tools">
                        <button
                          type="button"
                          className="quiet-btn"
                          onClick={() => void copySha(bundle.canonical_sha256)}
                        >
                          复制完整 SHA-256
                        </button>
                        <button
                          type="button"
                          className="primary-btn"
                          disabled={isBusy}
                          onClick={() => void handleGoToL2()}
                        >
                          送入 L2 制作排程 →
                        </button>
                      </div>
                    </div>
                  </>
                ) : (
                  <div className="signoff-bar">
                    <input
                      id="signoff-approver"
                      className="input"
                      value={directorName}
                      maxLength={60}
                      disabled={isBusy}
                      placeholder="签批人（导演姓名）"
                      title="签批人署名（写入冻结快照 manifest.json）"
                      onChange={(e) => setDirectorName(e.target.value)}
                    />
                    <span className="panel-hint">
                      {canFreeze
                        ? "体检已通过；确认后将生成不可变快照与 SHA-256 摘要，并移交 L2 制作排程。"
                        : l1State.stage !== "STEP5_REVIEW"
                          ? "尚未进入 Step 5 导演终审（请先在 Step 4 通过体检或完成人工裁决）。"
                          : "双轨体检尚未通过，请先在 Step 4 修复或豁免阻断项。"}
                    </span>
                    <button
                      type="button"
                      className="primary-btn"
                      disabled={isBusy || !canFreeze}
                      onClick={() => void handleFreeze()}
                    >
                      ✦ 确认定稿并冻结
                    </button>
                  </div>
                )}
              </div>
            </div>

            {bundle && (
              <div className="table-section" style={{ maxWidth: 860 }}>
                <section className="game-card gold-card signoff-card">
                  <div className="pitch-head">
                    <div className="pitch-head-left">
                      <span className="ds-badge">
                        受控升版（v1.x）· 按 L2 裁决改案单升版冻结策划包
                      </span>
                      <span className="panel-hint">
                        当前版本 v{bundle.spec_version}
                      </span>
                    </div>
                  </div>
                  <div className="patch-form-grid">
                    <div className="field-grid">
                      <div className="field">
                        <label htmlFor="rev-case-id">
                          裁决案件编号
                          <span className="field-note">（adjudication_case_id）</span>
                        </label>
                        <input
                          id="rev-case-id"
                          className="input"
                          value={revisionCaseId}
                          disabled={isBusy}
                          placeholder="例如：adj_case_001"
                          onChange={(e) => setRevisionCaseId(e.target.value)}
                        />
                      </div>
                      <div className="field">
                        <label htmlFor="rev-base-version">
                          基础版本
                          <span className="field-note">
                            （base_spec_version，默认当前冻结版本）
                          </span>
                        </label>
                        <input
                          id="rev-base-version"
                          className="input"
                          value={revisionBaseVersion || bundle.spec_version}
                          disabled={isBusy}
                          onChange={(e) =>
                            setRevisionBaseVersion(e.target.value)
                          }
                        />
                      </div>
                      <div className="field full">
                        <label htmlFor="rev-summary">
                          改案摘要
                          <span className="field-note">（revision_summary）</span>
                        </label>
                        <textarea
                          id="rev-summary"
                          className="textarea"
                          rows={3}
                          value={revisionSummary}
                          disabled={isBusy}
                          placeholder="说明本次受控改案要调整哪些需求与体验目标……"
                          onChange={(e) => setRevisionSummary(e.target.value)}
                        />
                      </div>
                      <div className="field">
                        <label htmlFor="rev-affected">
                          受影响需求编号
                          <span className="field-note">
                            （affected_req_ids，逗号分隔如 SYS-001, ART-002）
                          </span>
                        </label>
                        <input
                          id="rev-affected"
                          className="input"
                          value={revisionAffectedIds}
                          disabled={isBusy}
                          placeholder="SYS-001, SCN-002"
                          onChange={(e) =>
                            setRevisionAffectedIds(e.target.value)
                          }
                        />
                      </div>
                      <div className="field">
                        <label htmlFor="rev-director">
                          签字导演
                          <span className="field-note">（director_name）</span>
                        </label>
                        <input
                          id="rev-director"
                          className="input"
                          value={revisionDirectorName}
                          disabled={isBusy}
                          placeholder={bundle.signed_by || "主创导演"}
                          onChange={(e) =>
                            setRevisionDirectorName(e.target.value)
                          }
                        />
                      </div>
                    </div>
                    <div className="form-footer">
                      <span className="panel-hint">
                        升版后会生成新的不可变快照、刷新 SHA-256 并追加版本历史；不修改已冻结的旧版快照。
                      </span>
                      <button
                        type="button"
                        className="primary-btn"
                        disabled={
                          isBusy ||
                          !revisionCaseId.trim() ||
                          !revisionSummary.trim()
                        }
                        onClick={() => void handleApplyRevision()}
                      >
                        应用受控改案 · 生成 v1.x 快照 →
                      </button>
                    </div>
                  </div>
                  <div className="outline-group">
                    <div className="outline-group-title">
                      版本历史（{l1State.revision_history.length}）
                    </div>
                    {l1State.revision_history.length === 0 ? (
                      <div className="panel-hint">暂无版本历史记录。</div>
                    ) : (
                      [...l1State.revision_history]
                        .reverse()
                        .map((rev, idx) => (
                          <div
                            key={`${rev.spec_version || "rev"}-${idx}`}
                            className="outline-item"
                          >
                            <strong>
                              v{rev.spec_version || "?"}
                              {rev.base_spec_version
                                ? ` ← v${rev.base_spec_version}`
                                : ""}{" "}
                              · {rev.signed_by || "导演"}
                            </strong>
                            <span>{rev.summary || "—"}</span>
                            <span className="ac-id-code">
                              SHA{" "}
                              {rev.canonical_sha256
                                ? `${rev.canonical_sha256.slice(0, 16)}…`
                                : "—"}
                              {rev.signed_at
                                ? ` · ${formatDateTime(rev.signed_at)}`
                                : ""}
                            </span>
                          </div>
                        ))
                    )}
                  </div>
                </section>
              </div>
            )}
          </>
        )}
      </main>

      {/* ================= 「我想说」悬浮注记面板 ================= */}
      <section
        id="human-note-panel"
        className={`human-note-panel${notePanelOpen ? "" : " hidden"}`}
        aria-label="我的想法与修改"
      >
        <header className="hn-head">
          <div>
            <strong>我想说</strong>
            <span className="hn-sub">
              你的想法会进入下一步生成，也可以用来改白板设计图
            </span>
          </div>
          <button
            id="btn-human-note-close"
            type="button"
            className="icon-close"
            aria-label="收起"
            onClick={() => setNotePanelOpen(false)}
          >
            ×
          </button>
        </header>
        <p className="hn-hint">
          融合卡之后有新点子、看着设计图想改哪里，都可以直接写在这里。只把还没落实的少量发言带入下一次生成，不堆上下文。
        </p>
        <div className="hn-controls">
          <div
            id="human-note-filters"
            className="hn-filter-group"
            role="tablist"
            aria-label="发言状态筛选"
          >
            <button
              type="button"
              className={`hn-filter-btn${noteFilter === "all" ? " active" : ""}`}
              onClick={() => setNoteFilter("all")}
            >
              全部
            </button>
            <button
              type="button"
              className={`hn-filter-btn${noteFilter === "open" ? " active" : ""}`}
              onClick={() => setNoteFilter("open")}
            >
              待带入
            </button>
            <button
              type="button"
              className={`hn-filter-btn${noteFilter === "applied" ? " active" : ""}`}
              onClick={() => setNoteFilter("applied")}
            >
              已落实
            </button>
          </div>
          <span id="human-note-summary" className="hn-summary">
            待带入 {openNotesCount} · 已落实 {appliedNotesCount}
          </span>
        </div>
        <div id="human-note-list" className="hn-list">
          {visibleNotes.length === 0 ? (
            <div className="hn-empty">
              {noteFilter === "open"
                ? "当前没有待带入的发言。"
                : noteFilter === "applied"
                  ? "还没有已落实的发言记录。"
                  : "还没写下想法。融合卡后冒出金点子、看着设计图想改哪里，都可以直接说。"}
            </div>
          ) : (
            visibleNotes.map((n) => {
              const applied = n.status === "applied";
              return (
                <div
                  key={n.note_id}
                  className={`hn-item ${applied ? "applied" : "open"}`}
                >
                  <div className="hn-item-head">
                    <span className="hn-target">
                      {NOTE_SCOPE_LABELS[n.scope] || n.scope}
                    </span>
                    <span className="hn-status">
                      {applied
                        ? `已落实 · ${n.applied_at ? formatTimeShort(n.applied_at) : "下一步生成"}`
                        : "待带入下一步"}
                    </span>
                  </div>
                  <div className="hn-item-text">{n.content}</div>
                </div>
              );
            })
          )}
        </div>
        <div className="hn-target-row">
          <label
            htmlFor="human-note-target-select"
            className="hn-target-label"
          >
            作用范围
          </label>
          <select
            id="human-note-target-select"
            className="select-box hn-target-select"
            value={noteTarget}
            onChange={(e) =>
              setNoteTarget(e.target.value as NoteScope | "auto")
            }
          >
            <option value="auto">自动按当前步骤</option>
            {NOTE_TARGET_OPTIONS.map((opt) => (
              <option key={opt.value} value={opt.value}>
                {opt.label}
              </option>
            ))}
          </select>
        </div>
        <textarea
          id="human-note-input"
          className="input hn-textarea"
          rows={4}
          value={noteContent}
          placeholder="例如：这两张卡合起来，我想改成……；首屏不要放这么多字；主角其实是个……（Ctrl+Enter 快速记下）"
          onChange={(e) => setNoteContent(e.target.value)}
          onKeyDown={(e) => {
            if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
              e.preventDefault();
              void handleAddNote();
            }
          }}
        />
        <div className="hn-actions">
          <span id="human-note-target-hint" className="panel-hint">
            {noteTargetHint}
          </span>
          <button
            id="btn-human-note-submit"
            type="button"
            className="primary-btn"
            disabled={isBusy || !noteContent.trim()}
            onClick={() => void handleAddNote()}
          >
            记下，带入下一步 →
          </button>
        </div>
      </section>

      {/* ================= 右侧项目记录抽屉 ================= */}
      <div
        id="drawer-backdrop"
        className={`backdrop${drawerOpen ? "" : " hidden"}`}
        onClick={() => setDrawerOpen(false)}
      />
      <aside
        id="side-drawer"
        className={`drawer${drawerOpen ? "" : " hidden"}`}
        aria-hidden={!drawerOpen}
      >
        <div className="drawer-head">
          <div>
            <h3 id="drawer-title">项目记录</h3>
            <p id="drawer-subtitle" className="drawer-sub">
              {drawerSubtitle}
            </p>
          </div>
          <button
            id="btn-close-drawer"
            type="button"
            className="icon-close"
            aria-label="关闭"
            onClick={() => setDrawerOpen(false)}
          >
            ×
          </button>
        </div>
        <div id="drawer-tabs" className="drawer-tabs">
          {drawerTabs.map((tab) => (
            <button
              key={tab.id}
              type="button"
              className={`dtab${drawerTab === tab.id ? " active" : ""}`}
              onClick={() => setDrawerTab(tab.id)}
            >
              {tab.label}
            </button>
          ))}
        </div>
        <div id="drawer-body" className="drawer-body">
          {drawerTab === "boundary" && (
            <>
              <div className="kv-card">
                <div className="k">项目信息</div>
                <div className="v">
                  项目名称：{overview?.project_name || "—"}
                  <br />
                  项目编号：{selectedProjectId || "—"}
                  <br />
                  当前阶段：{stageShortLabel(l1State.stage)}
                  {overview ? ` · 进度 ${overview.progress_percent}%` : ""}
                  <br />
                  运行模式：
                  {overview?.execution_mode === "real"
                    ? "真实 API 模式"
                    : "离线演示模拟"}
                  {bundle ? ` · 冻结版本 v${bundle.spec_version}` : ""}
                </div>
              </div>
              <div className="kv-card">
                <div className="k">你的原始想法</div>
                <div className="v">{overview?.idea_text || "—"}</div>
              </div>
              <div className="kv-card">
                <div className="k">Step 0 硬条件边界</div>
                <div className="v">
                  构思模式：
                  {hc.mode === "refine" ? "按原设细化" : "多角度发散"}
                  <br />
                  单局时长：{hc.session_duration || "—"}
                  <br />
                  画风锁：{hc.art_style_lock || "—"}
                  <br />
                  参考作品：
                  {hc.reference_works.length ? hc.reference_works.join("、") : "—"}
                  <br />
                  禁忌事项：{hc.taboos.length ? hc.taboos.join("、") : "—"}
                  <br />
                  支柱顺序：
                  {pillarOrder
                    .map((p) => `${PILLAR_SUIT[p]} ${PILLAR_LABELS[p]}`)
                    .join(" > ")}
                  <br />
                  总时间预算：{hc.time_budget_minutes} 分钟
                </div>
              </div>
              <div className="kv-card">
                <div className="k">
                  白板设计图（{l1State.whiteboards.length} 张）
                </div>
                <div className="v">
                  {l1State.whiteboards.length === 0
                    ? "尚未生成白板设计图（提交 Step 0 后生成 3 张 SVG）。"
                    : l1State.whiteboards
                        .map(
                          (wb) =>
                            `${wb.title}（${WHITEBOARD_KIND_LABELS[wb.kind] || wb.kind}）`
                        )
                        .join("；")}
                </div>
                {l1State.whiteboards.length > 0 && (
                  <button
                    type="button"
                    className="quiet-btn btn-xs gold-outline"
                    style={{ marginTop: 8 }}
                    onClick={() => {
                      setDrawerOpen(false);
                      openDesignModal();
                    }}
                  >
                    查看白板设计图
                  </button>
                )}
              </div>
              <div className="kv-card">
                <div className="k">待带入发言</div>
                <div className="v">
                  待带入 {openNotesCount} 条 · 已落实 {appliedNotesCount} 条
                </div>
              </div>
            </>
          )}

          {drawerTab === "outline" && (
            <>
              <div className="kv-card">
                <div className="k">
                  方案骨架 · {skel.version || "v0"}
                  {skel.frozen ? "（已冻结）" : "（草稿）"}
                </div>
                <div className="v">
                  {skel.pitch_10s || "尚未起草 10 秒卖点。"}
                </div>
              </div>
              <div className="kv-card">
                <div className="k">4 拍横向体验流（{skel.experience_beats.length}）</div>
                <div className="v">
                  {skel.experience_beats.length === 0
                    ? "—"
                    : skel.experience_beats.map((b) => (
                        <div key={b.beat_index} style={{ marginBottom: 6 }}>
                          <strong>
                            第 {b.beat_index} 拍 · {b.stage_label}
                          </strong>
                          <br />
                          操作：{b.player_action}
                          <br />
                          反馈：{b.system_feedback}
                          <br />
                          情绪目标：{b.emotion_goal}
                        </div>
                      ))}
                </div>
              </div>
              <div className="kv-card">
                <div className="k">核心模块（{skel.modules.length}）</div>
                <div className="v">
                  {skel.modules.length === 0
                    ? "—"
                    : skel.modules.map((m) => (
                        <div key={m.module_id} style={{ marginBottom: 6 }}>
                          <strong>{m.name}</strong>{" "}
                          <span className="ac-id-code">{m.module_id}</span>
                          <br />
                          {m.summary}
                          <br />
                          交互契约：{m.interaction_contract}
                        </div>
                      ))}
                </div>
              </div>
              <div className="kv-card">
                <div className="k">
                  核心亮点锚点（{skel.highlight_anchors.length}）
                </div>
                <div className="v">
                  {skel.highlight_anchors.length === 0
                    ? "—"
                    : skel.highlight_anchors.map((a) => (
                        <div key={a.anchor_id} style={{ marginBottom: 6 }}>
                          <strong>
                            ★ {a.title} · {HIGHLIGHT_KIND_LABELS[a.kind]}
                          </strong>
                          <br />
                          {a.description}
                          <br />
                          玩家检验要点：{a.player_check_hint}
                        </div>
                      ))}
                </div>
              </div>
              <div className="kv-card">
                <div className="k">
                  关键设计决策（{skel.design_decisions.length}）
                </div>
                <div className="v">
                  {skel.design_decisions.length === 0
                    ? "—"
                    : skel.design_decisions.map((d, idx) => (
                        <div key={idx}>• {d}</div>
                      ))}
                </div>
              </div>
            </>
          )}

          {drawerTab === "notes" && (
            <div className="hn-list">
              {reversedNotes.length === 0 ? (
                <div className="hn-empty">还没有发言记录。</div>
              ) : (
                reversedNotes.map((n) => {
                  const applied = n.status === "applied";
                  return (
                    <div
                      key={n.note_id}
                      className={`hn-item ${applied ? "applied" : "open"}`}
                    >
                      <div className="hn-item-head">
                        <span className="hn-target">
                          {NOTE_SCOPE_LABELS[n.scope] || n.scope}
                        </span>
                        <span className="hn-status">
                          {applied
                            ? `已落实 · ${n.applied_at ? formatTimeShort(n.applied_at) : "下一步生成"}`
                            : "待带入下一步"}
                        </span>
                      </div>
                      <div className="hn-item-text">{n.content}</div>
                    </div>
                  );
                })
              )}
            </div>
          )}

          {drawerTab === "frozen" && (
            <>
              {bundle ? (
                <>
                  <div className="kv-card">
                    <div className="k">冻结签发信息</div>
                    <div className="v">
                      版本：v{bundle.spec_version}
                      <br />
                      签字导演：{bundle.signed_by || "—"}
                      <br />
                      冻结时间：{formatDateTime(bundle.signed_at)}
                      <br />
                      已启用额外脑洞：
                      {bundle.enabled_golden_sparks.length
                        ? bundle.enabled_golden_sparks.join("、")
                        : "无"}
                      <br />
                      快照目录：{bundle.snapshot_dir || "—"}
                    </div>
                  </div>
                  <div className="kv-card">
                    <div className="k">规范化 SHA-256</div>
                    <div className="sha-box">{bundle.canonical_sha256}</div>
                    <button
                      type="button"
                      className="quiet-btn btn-xs gold-outline"
                      style={{ marginTop: 8 }}
                      onClick={() => void copySha(bundle.canonical_sha256)}
                    >
                      复制完整 SHA-256
                    </button>
                  </div>
                </>
              ) : (
                <div className="kv-card">
                  <div className="k">冻结状态</div>
                  <div className="v">
                    尚未冻结签发。在 Step 5 通过体检后由导演签字冻结，将生成不可变快照与 SHA-256 摘要。
                  </div>
                </div>
              )}
              <div className="kv-card">
                <div className="k">
                  版本历史（{l1State.revision_history.length}）
                </div>
                <div className="v">
                  {l1State.revision_history.length === 0 ? (
                    "暂无版本历史记录。"
                  ) : (
                    [...l1State.revision_history]
                      .reverse()
                      .map((rev, idx) => (
                        <div key={`${rev.spec_version || "rev"}-${idx}`} style={{ marginBottom: 6 }}>
                          <strong>
                            v{rev.spec_version || "?"}
                            {rev.base_spec_version
                              ? ` ← v${rev.base_spec_version}`
                              : ""}{" "}
                            · {rev.signed_by || "导演"}
                          </strong>
                          <br />
                          {rev.summary || "—"}
                          <br />
                          <span className="ac-id-code">
                            SHA{" "}
                            {rev.canonical_sha256
                              ? `${rev.canonical_sha256.slice(0, 16)}…`
                              : "—"}
                            {rev.signed_at
                              ? ` · ${formatDateTime(rev.signed_at)}`
                              : ""}
                          </span>
                        </div>
                      ))
                  )}
                </div>
              </div>
            </>
          )}
        </div>
      </aside>

      {/* ================= 居中弹层（白板设计图 / 卡片详情 / 策划案预览） ================= */}
      <div
        id="modal-backdrop"
        className={`backdrop${modalKind ? "" : " hidden"}`}
        onClick={closeModal}
      />
      <div
        id="modal-box"
        className={`modal${modalKind ? "" : " hidden"}${modalKind === "design" ? " design-wide" : modalKind ? " wide" : ""}`}
        role="dialog"
        aria-modal="true"
        aria-hidden={!modalKind}
      >
        <div className="modal-head">
          <div>
            <h3 id="modal-title">{modalTitle}</h3>
            <p id="modal-subtitle" className="drawer-sub">
              {modalSubtitle}
            </p>
          </div>
          <button
            id="btn-close-modal"
            type="button"
            className="icon-close"
            aria-label="关闭"
            onClick={closeModal}
          >
            ×
          </button>
        </div>
        <div id="modal-body" className="modal-body">
          {modalKind === "design" && (
            <>
              {!activeBoard ? (
                <div className="panel-hint">
                  当前方案还没有可展示的设计图。提交 Step 0 灵感定界后，系统会自动生成 3 张 SVG 白板设计图（概念结构板、HUD 线框图、关卡动线图）。
                </div>
              ) : (
                <div className="db-modal">
                  <div className="db-main">
                    <div className="db-topbar">
                      <div className="db-tabs">
                        {l1State.whiteboards.map((b) => {
                          const label =
                            String(b.title || "").replace(/^白板设计图\s*·\s*/, "") ||
                            b.board_id;
                          return (
                            <button
                              key={b.board_id}
                              type="button"
                              className={`db-tab${b.board_id === activeBoard.board_id ? " active" : ""}`}
                              onClick={() => {
                                soundTone("pick");
                                setDesignBoardId(b.board_id);
                                setDesignZoom(1);
                              }}
                            >
                              {label}
                            </button>
                          );
                        })}
                      </div>
                      <div className="db-tools">
                        <button
                          type="button"
                          className="quiet-btn btn-xs"
                          title="缩小"
                          onClick={() =>
                            setDesignZoom((z) =>
                              Math.max(0.6, Number((z - 0.2).toFixed(2)))
                            )
                          }
                        >
                          −
                        </button>
                        <span className="db-zoom-val">
                          {Math.round(designZoom * 100)}%
                        </span>
                        <button
                          type="button"
                          className="quiet-btn btn-xs"
                          title="放大"
                          onClick={() =>
                            setDesignZoom((z) =>
                              Math.min(2.2, Number((z + 0.2).toFixed(2)))
                            )
                          }
                        >
                          +
                        </button>
                        <button
                          type="button"
                          className="quiet-btn btn-xs"
                          title="恢复适应窗口"
                          onClick={() => setDesignZoom(1)}
                        >
                          适应
                        </button>
                        <button
                          type="button"
                          className="quiet-btn btn-xs gold-outline"
                          title="下载当前白板 SVG 文件"
                          onClick={downloadActiveSvg}
                        >
                          下载 SVG
                        </button>
                      </div>
                    </div>
                    <div
                      className="db-canvas"
                      id="db-canvas"
                      ref={designCanvasRef}
                      dangerouslySetInnerHTML={{
                        __html: activeBoard.svg_markup,
                      }}
                    />
                    <div className="db-foot panel-hint">
                      这是按当前方案画的白板设计图（静态 SVG，不走生图模型），会随你的发言、卡片融合与合稿刷新；右侧批注就是人类发言在成稿上的留痕。
                    </div>
                  </div>
                  <aside className="db-side">
                    <div className="db-side-title">对这张设计图说点什么</div>
                    <p className="panel-hint">
                      想改布局、画面焦点、文案、角色气质或界面简繁，直接写在这里；它会进入下一步 L1 生成，并刷新设计图。
                    </p>
                    <textarea
                      id="db-note-input"
                      className="input"
                      rows={4}
                      value={boardNoteContent}
                      placeholder="例如：首屏别放这么多字；把目标提示改成图标；主角想更沉默一点……"
                      onChange={(e) => setBoardNoteContent(e.target.value)}
                    />
                    <button
                      type="button"
                      className="primary-btn"
                      disabled={isBusy || !boardNoteContent.trim()}
                      onClick={() => void handleBoardNoteSubmit()}
                    >
                      记下，并让 L1 下一步照改 →
                    </button>
                    <div
                      className="db-notes-head"
                      style={{
                        display: "flex",
                        justifyContent: "space-between",
                        alignItems: "center",
                      }}
                    >
                      <span>
                        最近的发言（待带入 {openNotesCount} / 共{" "}
                        {l1State.notes.length}）
                      </span>
                      {l1State.notes.length > 0 && (
                        <button
                          type="button"
                          className="ghost-btn btn-xs"
                          onClick={() => {
                            closeModal();
                            setDrawerTab("notes");
                            setDrawerOpen(true);
                          }}
                        >
                          全部
                        </button>
                      )}
                    </div>
                    <div className="db-notes-list">
                      {l1State.notes.length === 0 ? (
                        <div className="hn-empty">
                          还没写下想法。看着设计图想改哪里，直接写在这里。
                        </div>
                      ) : (
                        reversedNotes.slice(0, 4).map((n) => {
                          const applied = n.status === "applied";
                          return (
                            <div
                              key={n.note_id}
                              className={`hn-item ${applied ? "applied" : "open"}`}
                            >
                              <div className="hn-item-head">
                                <span className="hn-target">
                                  {NOTE_SCOPE_LABELS[n.scope] || n.scope}
                                </span>
                                <span className="hn-status">
                                  {applied ? "已落实" : "待带入下一步"}
                                </span>
                              </div>
                              <div className="hn-item-text">{n.content}</div>
                            </div>
                          );
                        })
                      )}
                    </div>
                  </aside>
                </div>
              )}
            </>
          )}

          {modalKind === "upstream" && upstreamInspect && (() => {
            const up = l1State.pillars[upstreamInspect];
            const upCards = (up?.locked_card_ids ?? [])
              .map((id) => up?.dealt_cards.find((c) => c.card_id === id))
              .filter((c): c is IdeationCard => Boolean(c));
            const labels = PILLAR_CARD_LABELS[upstreamInspect];
            return (
              <>
                {up?.fusion_summary && (
                  <div
                    className="kv-card"
                    style={{ borderColor: "var(--gold-border-soft)" }}
                  >
                    <div className="k" style={{ color: "var(--gold)" }}>
                      {PILLAR_SUIT[upstreamInspect]} 融合定调摘要
                    </div>
                    <div className="v">{up.fusion_summary}</div>
                  </div>
                )}
                {upCards.length > 0 ? (
                  upCards.map((c) => {
                    const isMain = c.card_id === (up?.primary_card_id || upCards[0].card_id);
                    return (
                      <div
                        key={c.card_id}
                        className="kv-card"
                        style={{ borderColor: isMain ? "var(--gold-border-soft)" : undefined }}
                      >
                        <div className="k" style={{ color: isMain ? "var(--gold)" : undefined }}>
                          {PILLAR_SUIT[upstreamInspect]}{" "}
                          {isMain && PILLAR_FUSION_UI[upstreamInspect].requiresPrimary
                            ? `${PILLAR_FUSION_UI[upstreamInspect].primaryBadge} · `
                            : ""}
                          {c.title}
                          {c.angle_name ? ` · ${c.angle_name}` : ""}
                        </div>
                        <div className="v">
                          <strong>{labels.action}：</strong>
                          {c.concrete_action}
                          <br />
                          <strong>{labels.cost}：</strong>
                          {c.tradeoff_cost}
                          <br />
                          <strong>{labels.hook}：</strong>
                          {c.contrast_hook}
                        </div>
                      </div>
                    );
                  })
                ) : (
                  <div className="kv-card">
                    <div className="v">已锁定定调</div>
                  </div>
                )}
              </>
            );
          })()}

          {modalKind === "card" && cardModal && (() => {
            const cLabels =
              PILLAR_CARD_LABELS[cardModal.pillar] ?? PILLAR_CARD_LABELS.gameplay;
            return (
              <>
                <div className="card-meta-pills">
                  <span className="meta-pill">
                    {PILLAR_SUIT[cardModal.pillar]} {PILLAR_LABELS[cardModal.pillar]}
                  </span>
                  {cardModal.angle_name && (
                    <span className={`meta-pill${cardModal.is_wildcard ? " gold" : ""}`}>
                      {cardModal.is_wildcard ? "✦ 脑洞 · " : "视角 · "}
                      {cardModal.angle_name}
                    </span>
                  )}
                  <span
                    className={`meta-pill${cardModal.tier === "green" ? " gold" : ""}`}
                  >
                    {cardModal.tier === "green" ? "易落地" : "需精简"}
                  </span>
                  {cardModal.source_model && (
                    <span className="meta-pill">
                      发牌模型 · {cardModal.source_model}
                    </span>
                  )}
                  <span className="meta-pill">第 {cardModal.round_index || 1} 轮 Roll</span>
                </div>
                <div
                  className="kv-card"
                  style={{ borderColor: "var(--gold-border-soft)" }}
                >
                  <div className="k" style={{ color: "var(--gold)" }}>
                    {cLabels.action}
                  </div>
                  <div className="v">{cardModal.concrete_action || "—"}</div>
                </div>
                <div className="kv-card">
                  <div className="k">{cLabels.cost}</div>
                  <div className="v">{cardModal.tradeoff_cost || "—"}</div>
                </div>
                <div className="kv-card">
                  <div className="k">{cLabels.hook}</div>
                  <div className="v">{cardModal.contrast_hook || "—"}</div>
                </div>
                {cardModal.tier === "yellow" && cardModal.downscale_fix && (
                  <div
                    className="kv-card"
                    style={{ borderColor: "rgba(207,160,88,0.4)" }}
                  >
                    <div className="k" style={{ color: "var(--warn)" }}>
                      轻量化落地建议
                    </div>
                    <div className="v">{cardModal.downscale_fix}</div>
                  </div>
                )}
                <div className="panel-hint">
                  卡片编号：{cardModal.card_id}
                </div>
              </>
            );
          })()}

          {modalKind === "plan" && (
            <pre className="code-block">
              {dp.master_plan_markdown || "尚未生成总策划案。"}
            </pre>
          )}
        </div>
      </div>
    </div>
  );
}
