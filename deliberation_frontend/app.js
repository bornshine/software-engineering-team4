/* ============================================================================
   游戏策划牌桌 · 极简易读交互前端
   - 面向零基础初次使用者：全部采用直白易懂的自然中文，隐藏底层工程术语
   - 视觉统一：深炭牌桌 + 哑光香槟金 + 高对比清晰排版 + 渐进式展开细节
   ============================================================================ */

(() => {
  const PILLAR_ZH = { narrative: "叙事", gameplay: "玩法", art: "美术", audio: "音频" };
  const PILLAR_SUIT = { narrative: "✦", gameplay: "◆", art: "◈", audio: "♪" };
  const PILLAR_CARD_LABELS = {
    gameplay: {
      pitch: "核心玩法设想",
      core_verb: "玩家核心操作与循环",
      tension_tradeoff: "博弈代价与风险权衡",
      angle_hook: "机制记忆点",
    },
    narrative: {
      pitch: "核心叙事定调",
      core_verb: "叙事结构与叙述视角",
      tension_tradeoff: "核心戏剧冲突与讽刺张力",
      angle_hook: "叙事钩子与反转余味",
    },
    art: {
      pitch: "核心视觉方向",
      core_verb: "画风流派、材质肌理与构图",
      tension_tradeoff: "色板情绪与视觉反差",
      angle_hook: "第一眼辨识度符号",
    },
    audio: {
      pitch: "核心听觉方向",
      core_verb: "配器音色与声场空间",
      tension_tradeoff: "听觉反差与留白张力",
      angle_hook: "标志性听觉符号",
    },
  };
  const PILLAR_FUSION_UI = {
    gameplay: {
      title: "玩法融合 · 主次挂载",
      requiresPrimary: true,
      primaryBadge: "★ 主玩法",
      secondaryBadge: "副机制",
      setPrimaryLabel: "设为主玩法",
      maxPick: 3,
      guide: "选 1 张「核心主玩法」+ 0~2 张「副机制插件」挂载融合，严防双核操作过载",
    },
    narrative: {
      title: "叙事融合 · 切面编织",
      requiresPrimary: false,
      primaryBadge: "叙事切面",
      secondaryBadge: "叙事切面",
      setPrimaryLabel: "",
      maxPick: 3,
      guide: "勾选 1~3 张不同叙事切面（结构 / 视角 / 母题），直接编织成统一的故事骨架",
    },
    art: {
      title: "美术融合 · 基底 + 表现层",
      requiresPrimary: true,
      primaryBadge: "★ 画风基底",
      secondaryBadge: "表现层",
      setPrimaryLabel: "设为基底",
      maxPick: 3,
      guide: "定 1 张「唯一画风基底」+ 0~2 张「色彩/镜头/动效表现层」，严防画风缝合怪",
    },
    audio: {
      title: "音频融合 · 底色 + 点缀层",
      requiresPrimary: true,
      primaryBadge: "★ 声景底色",
      secondaryBadge: "听觉点缀",
      setPrimaryLabel: "设为底色",
      maxPick: 3,
      guide: "定 1 张「声景底色」+ 0~2 张「听觉反差/标志音效」，保持听感层次清晰",
    },
  };
  const ALL_PILLARS = ["narrative", "gameplay", "art", "audio"];

  const SCOPE_ZH = {
    indie_stylized_2d: "小型 2D 独立游戏",
    micro_2d: "超轻量 2D 小游戏",
    indie_light_25d: "轻 2.5D 风格化游戏",
  };
  const IDEATION_ZH = {
    diverge: "多角度发散脑洞",
    refine: "紧扣原设微调",
  };
  const ROLE_ZH = {
    lead_designer: "主策划",
    commercial_player: "玩家视角",
    narrative: "叙事策划",
    tech: "程序评估",
    art: "美术评估",
  };
  const ROLE_SUIT = {
    lead_designer: "★",
    commercial_player: "◎",
    narrative: "✦",
    tech: "⬡",
    art: "◈",
  };
  const DISC_ZH = { system: "程序系统", narrative: "叙事文案", art: "美术视觉", audio: "音频声景" };
  const DISC_SUIT = { system: "⬡", narrative: "✦", art: "◈", audio: "♪" };

  const PILE_A_DECISION_ZH = {
    ACCEPT: "已采纳",
    REJECT_TO_BACKLOG: "暂不采用",
    ESCALATE_TO_PILE_B: "已移入分歧讨论",
  };
  const EXIT_ZH = {
    COMPROMISE_THIRD_WAY: "已采用折中方案",
    PILLAR_WEIGHT_RULING: "已按核心方向裁定",
    HUMAN_AB_CHOICE: "已按你的选择定调",
  };
  const ADR_TRIGGER_ZH = {
    step2_tech_hard_constraint: "程序硬性红线",
  };
  const PLAIN_FALLBACK_TERMS = {
    root: "整体设定",
    milestone_scope: "本轮目标范围",
    commercial_positioning: "商业定位",
    ten_sec_store_pitch: "十秒卖点",
    core_experience_promise: "核心体验承诺",
    shared_entities: "共享实体",
    system_global_constraints: "全局玩法规则",
    narrative_global_constraints: "全局叙事规则",
    art_global_constraints: "全局美术规则",
    audio_global_constraints: "全局音频规则",
    single_judgement_rule: "唯一接敌判断规则",
    parry_window_priority: "弹反窗口优先规则",
    drag_light_downgrade: "拖光降级规则",
    mirror_body_rule: "双体镜像规则",
    shared_escort_input_layer: "押运共用输入层",
    run_duration_cap: "单局时长上限",
    transparency_rule: "信息公开规则",
    no_hp_rule: "无血条规则",
    deterministic_readability: "结果可预期",
    restart_budget: "重开时间预算",
    weight_tier: "叙事浓度档位",
    briefing_channel: "简报交代方式",
    diegetic_naming: "代入式命名",
    seal_as_narrative: "朱章叙事用法",
    no_character_arc: "不设角色成长线",
    failure_voice: "失败复述文案",
    base_style: "美术基底风格",
    camera: "镜头视角",
    palette_tokens: "色板规范",
    seal_annotation_layer: "朱红批注层",
    transition_three_forms: "转场三式",
    readability_first: "可读性优先",
    cost_budget: "成本预算",
    music_layering: "音乐分层",
    seal_stinger: "印章音效锚点",
    no_voice_over: "不做全程配音",
    sfx_palette: "音效音色",
    ducking: "背景乐自动压低",
    audio_readability: "听觉可读性",
    core_loop_overview: "核心循环总览",
    symbol_registry: "状态与事件表",
    "symbol_registry.states": "状态表",
    "symbol_registry.events": "事件表",
    "symbol_registry.inputs": "输入表",
    states: "状态表",
    events: "事件表",
    world_regions: "场景区域",
    shared_npc_pool: "区域共享角色",
    shared_kit_summary: "区域共用素材",
    region_bgm_summary: "区域音乐说明",
    brief_goal: "系统设计目标",
    delta_brief: "场景简报",
    linked_gdd_refs: "关联模块",
    linked_gdd_ref: "关联模块",
    lead_discipline: "牵头工种",
    onboarding_phase: "上手阶段",
    focus_tier: "重点级别",
    concept_count: "新概念数量",
    owner_sys: "归属系统",
    pillar_origin: "来源方向",
    narrative: "叙事",
    tech: "程序",
    art: "美术",
    gameplay: "玩法",
    audio: "音频",
    enum: "可选值",
    bool: "开关值",
  };
  const PLAIN_ENUM_TERMS = {
    SCOUT: "局势阅读",
    SEIZE: "接敌夺械",
    ESCORT: "光影押运",
    BREAKOUT: "双体突围",
    SETTLE: "结算",
    LIGHT_ROAD: "光路",
    SHADOW_BRIDGE: "影桥",
    SYNC: "同层同步",
    REAR_GUARD: "自动断后",
    MERGED: "已合流",
    LOST: "失守",
    ENEMY: "敌方停放",
    CAPTURED: "已夺械",
    DESTROYED: "被毁",
    TELEGRAPH_MISREAD: "前摇误判",
    EXPOSURE_ARROW: "暴露过高",
    MIRROR_LOST: "单体深入",
    ENCIRCLE_TIMEOUT: "拖时过长",
    FASTER_ENCIRCLE: "合围更快",
    NARROW_SHADOW: "影桥更窄",
    TWIN_TIGHT: "双体联动更紧",
    HARD_CONSTRAINT: "硬性红线",
    DESIGN_SUGGESTION: "优化建议",
    BLOCKING: "必须修复",
    WARNING: "建议优化",
  };
  const PLAIN_SYMBOL_WORDS = {
    PARRY: "弹反",
    WINDOW: "窗口",
    OPEN: "开启",
    CLOSE: "关闭",
    TELEGRAPH: "前摇",
    START: "开始",
    SUCCESS: "成功",
    FAIL: "失败",
    FAILURE: "失败",
    CAUSE: "原因",
    EXPOSURE: "暴露",
    ALERT: "警讯",
    ARROW: "箭雨",
    MISREAD: "误判",
    MIRROR: "镜像",
    BODY: "身体",
    LOST: "失守",
    ENCIRCLE: "合围",
    TIMER: "倒计时",
    TIMEOUT: "超时",
    RUN: "本局",
    SETTLE: "结算",
    PLAYER: "玩家",
    ALIVE: "存活",
    SEIZE: "夺械",
    COMPLETE: "完成",
    LIGHT: "光源",
    DRAG: "拖动",
    PATH: "路径",
    SWITCH: "切换",
    SHADOW: "影",
    BRIDGE: "桥",
    COLLAPSE: "坍塌",
    ESCORT: "押运",
    ARRIVE: "抵达",
    REAR: "断后",
    ENGAGE: "接敌",
    MERGE: "合流",
    TIGHTEN: "收紧",
    SEAL: "朱章",
    STAMP: "落印",
    SCENE: "场景",
    CUT: "切幕",
    BGM: "音乐",
    DROP: "顿点",
    REPLAY: "重玩",
    MODIFIER: "变数",
    OWNER: "归属",
    MODE: "模式",
    ACTIVE: "生效",
    PROGRESS: "进度",
    STAGE: "阶段",
    PHASE: "阶段",
    COUNT: "计数",
  };

  const STEPS = [
    { key: "step0", label: "写灵感" },
    { key: "step1", label: "选点子" },
    { key: "step2", label: "评审方案" },
    { key: "step3", label: "展开设计" },
    { key: "step4", label: "质量体检" },
    { key: "step5", label: "确认定稿" },
  ];

  const CARD_ROLE_HINT_ZH = {
    main: "核心骨架卡",
    rule_mutator: "规则变体卡",
    flavor_plugin: "风味插件卡",
  };
  const NARRATIVE_WEIGHT_ZH = {
    NARRATIVE_HEAVY: "重叙事驱动",
    LORE_LIGHT_ATMOSPHERE: "轻叙事氛围",
  };
  const DELTA_SOURCE_ZH = {
    playtest_feedback: "试玩反馈",
    visual_first_frame: "首帧视觉评审",
    scope_cut: "体量裁剪",
    new_chapter: "新增章节内容",
    l1_contradiction_ccr: "L2 发现需求矛盾 (CCR)",
    verification_escalation: "L2 验收受阻升级 (能力边界)",
  };
  const CAP_SCOPE_ZH = {
    seam_verified: "跨模块联调已验证",
    solo_and_merged: "单包通过且已合流",
    solo_only: "仅单包自测通过",
  };
  const REVIEWER_ROLES_ORDER = ["commercial_player", "narrative", "tech", "art"];

  const state = {
    meta: null,
    errorCatalog: {},
    errorCatalogLoaded: false,
    projects: [],
    currentProjectId: null,
    missingInL1ProjectId: "",
    session: null,
    directorReview: null,
    reader: null,
    designBoards: [],
    designBoardModalId: null,
    designBoardZoom: 1,
    humanNotesOpen: false,
    humanNoteFilter: "all",
    humanNoteTarget: "auto",
    step4SelectedRoundIdx: null,
    viewStep: "step0",
    lastSyncLabel: "",
    syncState: "idle", // "idle" | "ok" | "offline"
    l1SyncTimer: null,
    l1SyncInFlight: false,
    step3PollTimer: null,
    step3PollProjectId: null,
    step3Progress: null,
    pileBQueue: [],
    pileBRunning: false,
    pileBActiveId: "",
    pageMode: "workspace", // "workspace" | "models"
    modelsLayer: "deliberation",
    modelsProjectId: null,
    modelsRenderId: 0,
    projectMenuOpen: false,
    trayCheckedIds: [],
    trayPrimaryId: null,
    dealAnimKey: 0,
    soundOn: true,
    sse: null,
    liveSse: null,
    liveSseCloseTimer: null,
    studioLayerActive: (() => {
      if (typeof window === "undefined" || window.parent === window) return true;
      try {
        return Boolean(window.frameElement?.classList?.contains("active"));
      } catch (_) {
        return true;
      }
    })(),
    chatOpen: false,
    chatMinimizedByUser: false,
    chatMessages: [],
    chatTyping: {},
    chatReplaying: false,
    chatReplayTimer: null,
  };

  /* ---------------- 轻量 WebAudio 交互音效 ---------------- */
  let audioCtx = null;
  function playTone(kind) {
    if (!state.soundOn) return;
    try {
      const AC = window.AudioContext || window.webkitAudioContext;
      if (!AC) return;
      if (!audioCtx) audioCtx = new AC();
      if (audioCtx.state === "suspended") audioCtx.resume();
      const now = audioCtx.currentTime;
      const osc = audioCtx.createOscillator();
      const gain = audioCtx.createGain();
      osc.connect(gain);
      gain.connect(audioCtx.destination);

      if (kind === "pick") {
        osc.type = "triangle";
        osc.frequency.setValueAtTime(520, now);
        osc.frequency.exponentialRampToValueAtTime(340, now + 0.06);
        gain.gain.setValueAtTime(0.05, now);
        gain.gain.exponentialRampToValueAtTime(0.001, now + 0.065);
        osc.start(now);
        osc.stop(now + 0.07);
      } else if (kind === "deal") {
        osc.type = "sine";
        osc.frequency.setValueAtTime(280, now);
        osc.frequency.exponentialRampToValueAtTime(420, now + 0.08);
        gain.gain.setValueAtTime(0.035, now);
        gain.gain.exponentialRampToValueAtTime(0.001, now + 0.09);
        osc.start(now);
        osc.stop(now + 0.095);
      } else if (kind === "fuse") {
        osc.type = "sine";
        osc.frequency.setValueAtTime(330, now);
        osc.frequency.exponentialRampToValueAtTime(660, now + 0.22);
        gain.gain.setValueAtTime(0.05, now);
        gain.gain.exponentialRampToValueAtTime(0.001, now + 0.26);
        osc.start(now);
        osc.stop(now + 0.28);
      } else if (kind === "reject") {
        osc.type = "sawtooth";
        osc.frequency.setValueAtTime(190, now);
        osc.frequency.exponentialRampToValueAtTime(120, now + 0.14);
        gain.gain.setValueAtTime(0.04, now);
        gain.gain.exponentialRampToValueAtTime(0.001, now + 0.16);
        osc.start(now);
        osc.stop(now + 0.17);
      } else if (kind === "stamp") {
        osc.type = "triangle";
        osc.frequency.setValueAtTime(180, now);
        osc.frequency.exponentialRampToValueAtTime(90, now + 0.18);
        gain.gain.setValueAtTime(0.08, now);
        gain.gain.exponentialRampToValueAtTime(0.001, now + 0.22);
        osc.start(now);
        osc.stop(now + 0.24);
      }
    } catch (_) {
      /* 静默降级 */
    }
  }

  const $ = (id) => document.getElementById(id);
  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function toast(msg, kind = "") {
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    const span = document.createElement("span");
    span.className = "toast-text";
    span.textContent = msg;
    el.appendChild(span);
    const closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.className = "toast-close";
    closeBtn.setAttribute("aria-label", "关闭提示");
    closeBtn.textContent = "×";
    closeBtn.onclick = () => el.remove();
    el.appendChild(closeBtn);
    $("toast-root").appendChild(el);
    if (kind !== "err") {
      setTimeout(() => el.remove(), 3400);
    }
  }

  const API_BASE = window.location.pathname.startsWith("/deliberation") ? "/deliberation" : "";
  const IN_STUDIO = window.parent !== window && window.location.pathname.startsWith("/deliberation");
  const STREAM_ID = `tab-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 7)}`;

  function withApiBase(url) {
    if (API_BASE && url.startsWith("/api/")) return `${API_BASE}${url}`;
    return url;
  }

  function notifyStudio(type, payload = {}) {
    if (!IN_STUDIO) return;
    try {
      window.parent.postMessage({ type, ...payload }, window.location.origin);
    } catch (_) {
      /* ignore */
    }
  }

  const STUDIO_PROJECT_KEY = "rjgc_studio_active_project_v1";
  const L1_VIEW_PREFS_KEY = "rjgc_l1_view_prefs_v1";

  function safeReadStorage(key) {
    try {
      return typeof window !== "undefined" && window.localStorage ? window.localStorage.getItem(key) || "" : "";
    } catch (_) {
      return "";
    }
  }

  function safeWriteStorage(key, val) {
    try {
      if (typeof window !== "undefined" && window.localStorage) {
        if (val) window.localStorage.setItem(key, String(val));
        else window.localStorage.removeItem(key);
      }
    } catch (_) {
      /* ignore storage errors */
    }
  }

  function readL1ViewPrefs() {
    try {
      const raw = safeReadStorage(L1_VIEW_PREFS_KEY);
      const obj = raw ? JSON.parse(raw) : null;
      return obj && typeof obj === "object" ? obj : null;
    } catch (_) {
      return null;
    }
  }

  function saveL1ViewPrefs(extra = {}) {
    const payload = {
      project_id: state.currentProjectId || state.session?.project_id || "",
      view_step: state.viewStep || "step0",
      page_mode: state.pageMode || "workspace",
      creating_new: Boolean(state.viewStep === "step0" && extra.creating_new !== false),
      ...extra,
    };
    safeWriteStorage(L1_VIEW_PREFS_KEY, JSON.stringify(payload));
  }

  function pickMostRecentProject(projects) {
    if (!Array.isArray(projects) || !projects.length) return null;
    const sorted = [...projects].sort((a, b) => {
      const ta = String(a?.updated_at || a?.created_at || "");
      const tb = String(b?.updated_at || b?.created_at || "");
      return tb.localeCompare(ta);
    });
    return sorted[0] || null;
  }

  function emitL1State(opts = {}) {
    const s = state.session;
    const userSelected = Boolean(opts.userSelected);
    const fromStudio = Boolean(opts.fromStudio);
    notifyStudio("studio:l1-state", {
      project_id: s?.project_id || null,
      project_name: s?.project_name || s?.boundary?.project_name || s?.project_id || null,
      spec_version: s?.spec_version || null,
      stage: s?.stage || null,
      view_step: state.viewStep || "step0",
      frozen_handoff_dir: s?.frozen_handoff_dir || null,
      frozen_canonical_sha256: s?.frozen_canonical_sha256 || null,
      page_mode: state.pageMode,
      projects_count: state.projects.length,
      user_selected: userSelected,
      from_studio: fromStudio,
    });
  }

  async function api(method, url, body = null) {
    const opts = { method, headers: { "X-Stream-Id": STREAM_ID } };
    if (body !== null) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    const res = await fetch(withApiBase(url), opts);
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      const code = data.error_code || extractErrorCode(data.message || "");
      const raw = code ? `[${code}] ${data.message || ""}` : data.message || `请求失败 (${res.status})`;
      const err = new Error(data.user_message || formatHumanErrorText(raw));
      err.errorCode = code;
      err.rawMessage = data.message || "";
      err.details = data.details || {};
      throw err;
    }
    return data;
  }

  async function studioApi(method, url, body = null) {
    const opts = { method, headers: {} };
    if (body !== null) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    const res = await fetch(url, opts);
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      const fields = data.details?.fields?.map(({ loc, msg }) => `${loc.join(".")} ${msg}`).join(" · ");
      throw new Error([data.message || `跨层请求失败 (${res.status})`, fields].filter(Boolean).join(" · "));
    }
    return data;
  }

  /* ---------------- 报错说人话（统一错误字典） ---------------- */
  const ERROR_CATALOG_FALLBACK = {
    ERR_STEP2_MERGE_REWRITE_FAILED: {
      title: "系统这边出了点技术问题（方案合稿）",
      meaning: "主策划合稿返回的内容格式或结构没通过检查。系统已经自动重新跑了几次，你的原方案没有被改坏。",
      action: "如果仍看到这条提示，说明自动重跑后还没成功：请再点一次「合稿」重新跑，或把项目编号和报错编号反馈给维护者。",
      layer: "L1",
    },
  };

  function extractErrorCode(text) {
    const m = String(text || "").match(/ERR_[A-Z0-9_]+/);
    return m ? m[0] : "";
  }

  function errorEntry(code) {
    if (!code) return null;
    return state.errorCatalog[code] || ERROR_CATALOG_FALLBACK[code] || null;
  }

  function humanizeErrorPayload(raw) {
    const text = String(raw || "").trim();
    const code = extractErrorCode(text);
    const entry = errorEntry(code);
    if (entry) {
      return {
        code,
        known: true,
        title: entry.title || "",
        meaning: entry.meaning || "",
        action: entry.action || "",
        technical: text,
      };
    }
    const cleaned = text
      .replace(/^\[?ERR_[A-Z0-9_]+\]?\s*:?\s*/i, "")
      .replace(/Traceback[\s\S]*$/i, "")
      .trim();
    return {
      code,
      known: false,
      title: "",
      meaning: cleaned || text || "操作没有完成，请稍后重试。",
      action: "",
      technical: text,
    };
  }

  function formatHumanErrorText(raw) {
    const h = humanizeErrorPayload(raw);
    if (!h.known) return h.meaning || "操作没有完成，请稍后重试。";
    let out = `${h.title}：${h.meaning}`;
    if (h.action) out += ` 你可以：${h.action}`;
    return out;
  }

  function renderHumanErrorBanner(raw, prefix = "") {
    const h = humanizeErrorPayload(raw);
    if (!h.known) {
      return `<div class="err-banner">${prefix ? `<strong>${esc(prefix)}：</strong>` : ""}${esc(h.meaning)}</div>`;
    }
    const tech = h.code && !h.technical.includes(h.code) ? `[${h.code}] ${h.technical}` : h.technical;
    return `<div class="err-banner">
      ${prefix ? `<div style="font-weight:600;margin-bottom:4px;">${esc(prefix)}</div>` : ""}
      <div style="font-weight:700;">${esc(h.title)}</div>
      <div style="margin-top:4px;line-height:1.7;">${esc(h.meaning)}</div>
      ${h.action ? `<div style="margin-top:6px;line-height:1.7;"><strong>你可以：</strong>${esc(h.action)}</div>` : ""}
      <details style="margin-top:8px;">
        <summary style="cursor:pointer;color:var(--text-muted);font-size:12px;">技术详情（反馈问题时附上）</summary>
        <div style="margin-top:6px;font-family:var(--font-mono,monospace);font-size:11.5px;color:var(--text-muted);word-break:break-word;white-space:pre-wrap;">${esc(tech)}</div>
      </details>
    </div>`;
  }

  async function loadErrorCatalog() {
    try {
      const res = await fetch(withApiBase("/api/error-catalog"), { headers: { Accept: "application/json" } });
      if (!res.ok) return;
      const data = await res.json();
      const map = {};
      for (const entry of data.entries || []) {
        if (entry && entry.code) map[entry.code] = entry;
      }
      state.errorCatalog = map;
      state.errorCatalogLoaded = true;
    } catch (_) {
      /* 字典加载失败时继续用本地兜底与后端中文提示 */
    }
  }

  function attachCardGlint(root) {
    root.querySelectorAll(".game-card.interactive").forEach((cardEl) => {
      cardEl.addEventListener("mousemove", (e) => {
        const r = cardEl.getBoundingClientRect();
        cardEl.style.setProperty("--mx", `${(((e.clientX - r.left) / r.width) * 100).toFixed(1)}%`);
        cardEl.style.setProperty("--my", `${(((e.clientY - r.top) / r.height) * 100).toFixed(1)}%`);
      });
    });
  }

  function stageToStepKey(stage) {
    if (!stage || stage === "STEP0_BOUNDARY") return "step0";
    if (stage.startsWith("STEP1")) return "step1";
    if (stage.startsWith("STEP2")) return "step2";
    if (stage.startsWith("STEP3")) return "step3";
    if (stage.startsWith("STEP4")) return "step4";
    return "step5";
  }

  function stepIndex(key) {
    return STEPS.findIndex((s) => s.key === key);
  }

  function activePillarState() {
    const s = state.session;
    if (!s || !s.pillar_states || !s.pillar_states.length) return null;
    return s.pillar_states[s.active_pillar_index] || s.pillar_states[0];
  }

  function activePillarTray(session = state.session) {
    if (!session) return [];
    const ps = session.pillar_states?.[session.active_pillar_index] || session.pillar_states?.[0];
    if (!ps) return [];
    if (Array.isArray(ps.tray_cards) && ps.tray_cards.length > 0) return ps.tray_cards;
    // 兼容旧会话：仅显示属于当前维度的 drafted_cards
    return (session.drafted_cards || []).filter((c) => c.pillar === ps.pillar);
  }

  function syncLocalPicksFromSession() {
    const s = state.session;
    const ps = activePillarState();
    const tray = activePillarTray(s);
    const trayIds = new Set(tray.map((c) => c.card_id));
    const fusion = ps?.fusion_check || s?.tray_fusion_check;
    // 保留仍在当前维度融合区中的勾选状态；若未勾选但融合区有牌，默认勾上前 3 张方便直接融合
    const kept = state.trayCheckedIds.filter((id) => trayIds.has(id));
    if (kept.length > 0) {
      state.trayCheckedIds = kept;
    } else if (fusion?.selected_card_ids?.length) {
      state.trayCheckedIds = fusion.selected_card_ids.filter((id) => trayIds.has(id));
    } else {
      state.trayCheckedIds = tray.slice(0, 3).map((c) => c.card_id);
    }
    if (!state.trayPrimaryId || !state.trayCheckedIds.includes(state.trayPrimaryId)) {
      const fromFusion = fusion?.primary_card_id && state.trayCheckedIds.includes(fusion.primary_card_id) ? fusion.primary_card_id : null;
      const fromMain = ps?.selected_main_id && state.trayCheckedIds.includes(ps.selected_main_id) ? ps.selected_main_id : null;
      state.trayPrimaryId = fromFusion || fromMain || state.trayCheckedIds[0] || null;
    }
  }

  function applySessionPayload(
    data,
    { autoFollowStage = true, triggerDeal = false, userSelected = false, fromStudio = false, preserveViewStep = null } = {}
  ) {
    state.missingInL1ProjectId = "";
    state.session = data.session;
    state.directorReview = data.director_review || null;
    state.reader = data.reader || null;
    state.designBoards = data.design_boards || [];
    if (state.currentProjectId && state.currentProjectId !== data.session.project_id) {
      stopStep3ProgressPoll();
      state.step3Progress = null;
    }
    state.currentProjectId = data.session.project_id;
    const hit = state.projects.find((p) => p.project_id === data.session.project_id);
    if (hit) {
      hit.stage = data.session.stage;
      hit.spec_version = data.session.spec_version;
      if (data.session.project_name) hit.project_name = data.session.project_name;
    }
    if (preserveViewStep && STEPS.some((st) => st.key === preserveViewStep)) {
      state.viewStep = preserveViewStep;
    } else if (autoFollowStage) {
      state.viewStep = stageToStepKey(data.session.stage);
    }
    if (state.currentProjectId) {
      safeWriteStorage(STUDIO_PROJECT_KEY, state.currentProjectId);
    }
    saveL1ViewPrefs({ creating_new: state.viewStep === "step0" });
    if (triggerDeal) {
      state.dealAnimKey += 1;
      playTone("deal");
    }
    syncLocalPicksFromSession();
    state.step4SelectedRoundIdx = null;
    connectSSE(state.currentProjectId);
    renderAll();
    if (state.humanNotesOpen) renderHumanNotePanel();
    syncFloatingPanelsLayout();
    emitL1State({ userSelected, fromStudio });
    loadProjectDiscussion(state.currentProjectId);
  }

  /* ---------------- 说人话：内部编号/字段名 → 策划能懂的名字与短句 ---------------- */
  let plainSessionCache = null;
  let plainReaderCache = null;
  let plainTokenCache = null;
  let plainTargetCache = null;
  let plainRegexCache = null;

  function escapeRegExp(s) {
    return String(s).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  }

  function shortMeaning(meaning, fallback) {
    let text = String(meaning || "").trim();
    if (!text) return fallback;
    text = text.split(/[；;。\n]/)[0].split("：")[0].split(/[，,]/)[0].replace(/是否/g, "");
    text = text.replace(/\s+/g, " ").replace(/^[-_·\s]+|[-_·\s]+$/g, "");
    if (text.length > 14) text = text.slice(0, 13) + "…";
    return text || fallback;
  }

  function buildFallbackReaderFromSession() {
    const tokens = {};
    const targets = {};
    const session = state.session;
    const addTarget = (tok, kind, name) => {
      const t = String(tok || "").trim();
      if (!t || targets[t]) return;
      targets[t] = { kind, name };
      tokens[t] = `「${name}」`;
    };
    const skel = session?.step2?.frozen_skeleton || session?.step2?.current_skeleton;
    if (skel) {
      (skel.systems || []).forEach((x) => {
        const title = x.title || x.sys_id || "未命名系统";
        [x.sys_id, x.tree_path, x.gdd_id].forEach((t) => addTarget(t, "核心系统", title));
      });
      (skel.world_regions || []).forEach((r) => {
        const rTitle = r.title || r.region_id || "未命名区域";
        [r.region_id, r.tree_path].forEach((t) => addTarget(t, "关卡区域", rTitle));
        (r.leaves || []).forEach((l) => {
          const lTitle = l.title || l.scene_id || "未命名场景";
          [l.scene_id, l.tree_path].forEach((t) => addTarget(t, "关键场景", lTitle));
        });
      });
      const sr = skel.symbol_registry || {};
      (sr.states || []).forEach((x) => {
        if (x.id) tokens[x.id] = `「${shortMeaning(x.meaning, x.id)}」`;
      });
      (sr.events || []).forEach((x) => {
        if (x.id) tokens[x.id] = `「${shortMeaning(x.meaning, x.id)}」`;
      });
      (sr.inputs || []).forEach((x) => {
        if (x.id) tokens[x.id] = `「${shortMeaning(x.description, x.id)}」`;
      });
    }
    const s2 = session?.step2 || {};
    (s2.submissions || []).forEach((sub) => {
      (sub.proposals || []).forEach((p) => {
        if (p.proposal_id) tokens[p.proposal_id] = ROLE_ZH[p.reviewer_role] || p.reviewer_role || "";
      });
    });
    (s2.pile_a_proposals || []).forEach((p) => {
      if (p.proposal_id) tokens[p.proposal_id] = ROLE_ZH[p.reviewer_role] || p.reviewer_role || "";
    });
    return { tokens, targets };
  }

  function rebuildPlainCache() {
    if (plainSessionCache === state.session && plainReaderCache === state.reader && plainTokenCache) return;
    plainSessionCache = state.session;
    plainReaderCache = state.reader;
    const fallback = buildFallbackReaderFromSession();
    plainTargetCache = {
      ...fallback.targets,
      ...((state.reader && state.reader.targets) || {}),
    };
    plainTokenCache = {
      ...PLAIN_FALLBACK_TERMS,
      ...fallback.tokens,
      ...((state.reader && state.reader.tokens) || {}),
    };
    const keys = Object.keys(plainTokenCache).filter(Boolean).sort((a, b) => b.length - a.length);
    if (!keys.length) {
      plainRegexCache = null;
      return;
    }
    const pattern = "(?<![A-Za-z0-9_])(?:" + keys.map(escapeRegExp).join("|") + ")(?![A-Za-z0-9_])";
    try {
      plainRegexCache = new RegExp(pattern, "g");
    } catch (_) {
      plainRegexCache = new RegExp("\\b(?:" + keys.map(escapeRegExp).join("|") + ")\\b", "g");
    }
  }

  function getPlainTokens() {
    rebuildPlainCache();
    return plainTokenCache;
  }

  function humanizeText(raw) {
    if (raw === null || raw === undefined) return "";
    let text = String(raw);
    if (!text) return "";
    text = text.replace(/[（(]\s*(?:CP-V0-\d+|TECH-\d+|ART-\d+|NAR-\d+|COM-\d+|CONF-\d+|ADR-\d+)\s*[）)]/g, "");
    text = text.replace(/(SCN-\d{2}-\d{2})(?:\/\d{2})+/g, "$1");
    const tokens = getPlainTokens();
    if (plainRegexCache) {
      plainRegexCache.lastIndex = 0;
      text = text.replace(plainRegexCache, (m) => (Object.prototype.hasOwnProperty.call(tokens, m) ? tokens[m] : m));
    }
    Object.keys(PLAIN_ENUM_TERMS)
      .sort((a, b) => b.length - a.length)
      .forEach((code) => {
        try {
          text = text.replace(
            new RegExp(`(?<![A-Za-z0-9_])${escapeRegExp(code)}(?![A-Za-z0-9_])`, "g"),
            PLAIN_ENUM_TERMS[code]
          );
        } catch (_) {
          /* ignore */
        }
      });
    text = text.replace(
      /(?<![A-Za-z0-9_])[a-z][a-z0-9_]*(?:\.[a-z_][a-z0-9_]*)+(?![A-Za-z0-9_])/g,
      (m) => tokens[m.split(".").pop()] || PLAIN_FALLBACK_TERMS[m.split(".").pop()] || ""
    );
    text = text.replace(
      /(?<![A-Za-z0-9_])[a-z][a-z0-9]*(?:_[a-z0-9]+)+(?![A-Za-z0-9_])/g,
      (m) => tokens[m] || PLAIN_FALLBACK_TERMS[m] || ""
    );
    text = text.replace(
      /(?<![A-Za-z0-9_])(ST|EVT|IN)_[A-Z0-9_]+(?![A-Za-z0-9_])/g,
      (m, p) => {
        const rest = m.slice(p.length + 1);
        const words = rest.split("_").filter(Boolean);
        if (words.length && words.every((w) => Object.prototype.hasOwnProperty.call(PLAIN_SYMBOL_WORDS, w))) {
          const phrase = words.map((w) => PLAIN_SYMBOL_WORDS[w]).join("");
          const suffix = p === "ST" ? "状态" : p === "EVT" ? "事件" : "输入";
          return `「${phrase}${suffix}」`;
        }
        return p === "ST" ? "某个状态" : p === "EVT" ? "某个事件" : "某个输入";
      }
    );
    text = text.replace(/\[[^\]]*['"][^\]]*\]/g, (m) => {
      const inner = m.slice(1, -1);
      return inner
        .split(",")
        .map((part) => part.trim().replace(/^['"]|['"]$/g, ""))
        .filter(Boolean)
        .join("、");
    });
    text = text.replace(/\b(?:CP-V0-\d+|TECH-\d+|ART-\d+|NAR-\d+|COM-\d+|CONF-\d+|ADR-\d+)\b/g, "");
    text = text.replace(/[ \t]+/g, " ");
    text = text.replace(/ +([，。；：！？、）」』】])/g, "$1");
    text = text.replace(/([（「『【]) +/g, "$1");
    text = text.replace(/(?<=[\u4e00-\u9fff「」『』（）【】，。；：])\s+(?=[\u4e00-\u9fff「」『』（）【】])/g, "");
    text = text.replace(/，\s*，+/g, "，").replace(/。\s*。+/g, "。");
    text = text.replace(/（\s*）|\(\s*\)/g, "");
    return text.trim();
  }

  function shortText(text, limit = 90) {
    const s = String(text || "").replace(/\s+/g, " ").trim();
    if (s.length <= limit) return s;
    let best = -1;
    const upto = s.slice(0, limit + 1);
    for (let i = 0; i < upto.length; i++) {
      if ("。！？；!?;".includes(upto[i])) {
        if (i + 1 >= Math.min(18, Math.max(8, Math.floor(limit / 3)))) best = i + 1;
      }
    }
    if (best > 0) return s.slice(0, best).replace(/[。！？；!?;]+$/, "") + "…";
    for (let i = Math.min(limit, s.length) - 1; i > 0; i--) {
      if ("，、：,: ".includes(s[i])) return s.slice(0, i).replace(/[，、：,: ]+$/, "") + "…";
    }
    return s.slice(0, Math.max(1, limit - 1)).trim() + "…";
  }

  function plainShort(raw, limit = 90) {
    return shortText(humanizeText(raw), limit);
  }

  function stripLegacyMergeNote(raw) {
    return String(raw || "").replace(/（已合稿修订：[\s\S]*）\s*$/, "").trim();
  }

  function readerTargets() {
    rebuildPlainCache();
    return plainTargetCache || {};
  }

  function targetLabel(path) {
    const p = String(path || "").trim();
    if (!p) return "整体方案";
    const targets = readerTargets();
    const hit = targets[p] || targets[p.replace(/^\/+/, "")];
    if (hit) return `${hit.kind} · ${hit.name}`;
    if (p === "Root" || p === "root" || p === "整体") return "整体方案";
    if (p.startsWith("requirements/") || p.includes("/*") || p === "Step3D" || p.startsWith("MASTER_GDD")) return "整体方案";
    if (p.startsWith("SYSTEMS/SYS-")) return "某个核心系统";
    if (p.startsWith("WORLD/")) return "某个场景";
    return shortText(humanizeText(p), 18) || "整体方案";
  }

  function targetChips(paths, max = 3) {
    const list = Array.from(new Set((paths || []).filter(Boolean)));
    if (!list.length) return "";
    const labels = Array.from(new Set(list.map(targetLabel)));
    const shown = labels.slice(0, max);
    const more = labels.length - shown.length;
    return (
      shown.map((x) => `<span class="opinion-target-chip">${esc(x)}</span>`).join("") +
      (more > 0 ? `<span class="opinion-target-chip muted">等 ${labels.length} 处</span>` : "")
    );
  }

  function moreDetailsHtml(fullText, shortShown, label = "展开完整说明") {
    const full = String(fullText || "").trim();
    const short = String(shortShown || "").trim();
    if (!full || !short) return "";
    if (full.replace(/\s+/g, "") === short.replace(/…$/, "").replace(/\s+/g, "")) return "";
    return `<details class="opinion-more"><summary>${esc(label)}</summary><div class="opinion-more-body">${esc(full)}</div></details>`;
  }

  function adrTriggerLabel(trigger) {
    const raw = String(trigger || "").trim();
    if (!raw) return "重要决策";
    if (ADR_TRIGGER_ZH[raw]) return ADR_TRIGGER_ZH[raw];
    if (raw.startsWith("step2_pile_b_human_ab")) return "方案分歧 · 按你的选择定调";
    if (raw.startsWith("step2_pile_b_pillar_ruling")) return "方案分歧 · 按核心方向裁定";
    if (raw.startsWith("step2_tech_hard_constraint")) return "程序硬性红线";
    if (raw.startsWith("step2")) return "方案评审决定";
    if (raw.startsWith("step4")) return "质量体检决定";
    return humanizeText(raw) || "重要决策";
  }

  function stripOptionPrefix(label) {
    return String(label || "")
      .replace(/^\s*方案\s*[AB]\s*[·•:：\-—]?\s*/i, "")
      .trim();
  }

  /* ---------------- 验收强度标签解析与渲染（[HARD] / [TARGET] / [ADVISORY]） ---------------- */
  function parseAcceptanceCriterion(raw) {
    let text = String(raw || "").trim();
    let acId = "";
    const idMatch = text.match(/^\[([A-Za-z0-9_.-]+-AC\d+)\]\s*/);
    if (idMatch) {
      acId = idMatch[1];
      text = text.slice(idMatch[0].length).trim();
    }
    let strength = "HARD";
    let range = "";
    let targetOp = "";
    let targetVal = "";
    let explicitTag = false;

    const tagMatch = text.match(/^\[(HARD|ADVISORY|TARGET)(?:\s+([^\]]+))?\]\s*/i);
    if (tagMatch) {
      explicitTag = true;
      const kind = tagMatch[1].toUpperCase();
      const attrs = String(tagMatch[2] || "").trim();
      if (kind === "TARGET") {
        strength = "TARGET";
        const rm = attrs.match(/\brange\s*=\s*([^\s\]]+)/i);
        const tm = attrs.match(/\btarget\s*(<=|>=)\s*([^\s\]]+)/i);
        if (rm) range = rm[1].trim();
        if (tm) {
          targetOp = tm[1];
          targetVal = tm[2].trim();
        }
        text = text.slice(tagMatch[0].length).trim();
      } else if (!attrs) {
        strength = kind;
        text = text.slice(tagMatch[0].length).trim();
      }
    }

    const directionLabel =
      targetOp === "<=" ? "越小越好" : targetOp === ">=" ? "越大越好" : "";
    return {
      raw: String(raw || ""),
      acId,
      strength,
      explicitTag,
      range,
      targetOp,
      targetVal,
      directionLabel,
      bodyRaw: text,
      bodyPlain: humanizeText(text),
    };
  }

  function renderAcceptanceCriterionItem(raw) {
    const p = parseAcceptanceCriterion(raw);
    const badgeCls = p.strength === "TARGET" ? "target" : p.strength === "ADVISORY" ? "advisory" : "hard";
    const badgeText =
      p.strength === "TARGET" ? "可调目标" : p.strength === "ADVISORY" ? "打磨建议" : "硬底线";
    const rangeHtml = p.range
      ? `<span class="ac-range-pill" title="L1 预授权允许调整区间">区间 ${esc(p.range)}</span>`
      : "";
    const targetHtml =
      p.targetOp && p.targetVal
        ? `<span class="ac-range-pill" title="初始目标与优化方向">目标 ${p.targetOp === "<=" ? "≤" : "≥"}${esc(p.targetVal)} · ${esc(p.directionLabel)}</span>`
        : "";
    const idHtml = p.acId ? `<span class="ac-id-code">${esc(p.acId)}</span>` : "";
    return `
      <li class="ac-item">
        <div class="ac-item-head">
          <span class="ac-badge ${badgeCls}">${badgeText}</span>
          ${rangeHtml}
          ${targetHtml}
          ${idHtml}
        </div>
        <div class="ac-body">${esc(p.bodyPlain || p.bodyRaw)}</div>
      </li>`;
  }

  function renderAcceptanceCriteriaList(criteria) {
    const arr = Array.isArray(criteria) ? criteria.filter((x) => String(x || "").trim()) : [];
    if (!arr.length) return "";
    return `<ul class="ac-list">${arr.map(renderAcceptanceCriterionItem).join("")}</ul>`;
  }

  /* ---------------- 文案包（NAR-COPY-GUIDE + NAR-COPY-*）结构化解析 ---------------- */
  function parseCopywritingGuideSpec(spec) {
    const lines = String(spec || "").split(/\r?\n/).map((l) => l.trim()).filter(Boolean);
    let styleGuide = "";
    let usageNote = "";
    const characters = [];
    let inRoster = false;
    for (const line of lines) {
      if (line.startsWith("【整体文案基调】")) {
        styleGuide = line.replace(/^【整体文案基调】/, "").trim();
        inRoster = false;
      } else if (line.startsWith("【角色名册】")) {
        inRoster = true;
      } else if (line.startsWith("【使用说明】")) {
        usageNote = line.replace(/^【使用说明】/, "").trim();
        inRoster = false;
      } else if (inRoster && /^[-•]/.test(line)) {
        const clean = line.replace(/^[-•]\s*/, "").trim();
        const m = clean.match(/^([^（(：:]+?)(?:[（(]([^）)]+)[）)])?\s*[：:]\s*(.*)$/);
        if (m) {
          characters.push({ name: m[1].trim(), role: (m[2] || "角色").trim(), voice: (m[3] || "").trim() });
        } else if (clean) {
          characters.push({ name: clean, role: "角色", voice: "" });
        }
      }
    }
    return { styleGuide, usageNote, characters };
  }

  function parseCopywritingSceneSpec(spec) {
    const lines = String(spec || "").split(/\r?\n/).map((l) => l.trim()).filter(Boolean);
    let heading = "";
    let narration = "";
    let toneHint = "";
    const dialogue = [];
    const uiCopy = [];
    let section = "";
    for (const line of lines) {
      if (line.startsWith("【场景标题】")) {
        heading = line.replace(/^【场景标题】/, "").trim();
        section = "";
      } else if (line.startsWith("【开场简报／旁白】") || line.startsWith("【开场简报/旁白】")) {
        narration = line.replace(/^【开场简报[／/]旁白】/, "").trim();
        section = "";
      } else if (line.startsWith("【角色对白】")) {
        section = "dialogue";
      } else if (line.startsWith("【界面与提示文案】")) {
        section = "ui";
      } else if (line.startsWith("【口吻提示】")) {
        toneHint = line.replace(/^【口吻提示】/, "").trim();
        section = "";
      } else if (/^[-•]/.test(line)) {
        const clean = line.replace(/^[-•]\s*/, "").trim();
        if (section === "dialogue") {
          const m = clean.match(/^([^：:]{1,28})[：:]\s*(.+)$/);
          if (m) dialogue.push({ speaker: m[1].trim(), line: m[2].trim() });
          else if (clean && !clean.startsWith("（本场以旁白")) dialogue.push({ speaker: "台词", line: clean });
        } else if (section === "ui") {
          const m = clean.match(/^([^：:]{1,36})[：:]\s*(.+)$/);
          if (m) uiCopy.push({ where: m[1].trim(), text: m[2].trim() });
          else if (clean) uiCopy.push({ where: "界面提示", text: clean });
        }
      }
    }
    return { heading, narration, toneHint, dialogue, uiCopy };
  }

  function collectCopywritingPack(session) {
    const narItems = session?.step3?.reduced_requirements?.narrative?.stage_deliverables || [];
    const allItems = [...narItems];
    if (!allItems.length && session?.step3) {
      Object.values(session.step3.system_fills || {}).forEach((sf) => {
        (sf.common_deliverables || []).forEach((d) => {
          if (d.discipline === "narrative") allItems.push(d);
        });
      });
      Object.values(session.step3.world_fills || {}).forEach((wf) => {
        (wf.deliverables || []).forEach((d) => {
          if (d.discipline === "narrative") allItems.push(d);
        });
      });
    }
    const guideItem = allItems.find((d) => String(d.req_id || "").startsWith("NAR-COPY-GUIDE")) || null;
    const sceneItems = allItems.filter(
      (d) => String(d.req_id || "").startsWith("NAR-COPY-") && !String(d.req_id || "").startsWith("NAR-COPY-GUIDE")
    );
    const guide = guideItem ? { ...parseCopywritingGuideSpec(guideItem.deliverable_spec), item: guideItem } : null;
    const scenes = sceneItems.map((it) => {
      const sceneIdMatch = String(it.req_id || "").match(/^NAR-COPY-(.+?)(?:-\d+)?$/);
      return {
        req_id: it.req_id,
        scene_id: sceneIdMatch ? sceneIdMatch[1] : "",
        tree_path: it.tree_path || "",
        title: it.title || it.req_id,
        acceptance_criteria: it.acceptance_criteria || [],
        ...parseCopywritingSceneSpec(it.deliverable_spec),
      };
    });
    return { guide, scenes, totalCount: (guide ? 1 : 0) + scenes.length };
  }

  function openHumanNotesOf(session) {
    return (session?.human_notes || []).filter((n) => n.status === "OPEN");
  }

  function openNotesRibbonHtml(session, contextHint) {
    const openNotes = openHumanNotesOf(session);
    if (!openNotes.length) return "";
    const latest = openNotes[openNotes.length - 1];
    return `
      <div class="open-notes-ribbon">
        <div class="open-notes-ribbon-left">
          <span class="open-notes-dot" aria-hidden="true"></span>
          <span>有 <b>${openNotes.length}</b> 条待带入发言：</span>
          <span class="open-notes-preview" title="${esc(latest.text)}">「${esc(shortText(latest.text, 56))}」· ${esc(contextHint)}</span>
        </div>
        <button type="button" class="quiet-btn btn-xs" data-open-human-notes>查看 / 补充</button>
      </div>
    `;
  }

  function formatGlobalConstraintsBlock(label, obj) {
    if (!obj || typeof obj !== "object") return "";
    const entries = Object.entries(obj).filter(([, v]) => v !== null && v !== undefined && String(v).trim() !== "");
    if (!entries.length) return "";
    const rows = entries
      .map(([k, v]) => {
        const keyZh = PLAIN_FALLBACK_TERMS[k] || k;
        const valText = Array.isArray(v)
          ? v.map((x) => (typeof x === "object" ? JSON.stringify(x) : humanizeText(x))).join("、")
          : typeof v === "object"
            ? JSON.stringify(v)
            : humanizeText(v);
        return `• <b>${esc(keyZh)}</b>：${esc(valText)}`;
      })
      .join("<br/>");
    return `<div class="kv-card"><div class="k">${esc(label)}</div><div class="v">${rows}</div></div>`;
  }

  function formatSymbolRegistryHtml(sr) {
    if (!sr) return "";
    const states = sr.states || [];
    const events = sr.events || [];
    const inputs = sr.inputs || [];
    if (!states.length && !events.length && !inputs.length) return "";
    const renderTbl = (title, rows, cols) => {
      if (!rows.length) return "";
      return `
        <div style="margin-top:8px;">
          <div class="opinion-kicker">${esc(title)}（${rows.length}）</div>
          <table class="symbol-table">
            <thead><tr>${cols.map((c) => `<th>${esc(c.label)}</th>`).join("")}</tr></thead>
            <tbody>
              ${rows
                .map(
                  (r) =>
                    `<tr>${cols
                      .map((c) => `<td>${c.code ? `<code>${esc(r[c.key] || "")}</code>` : esc(humanizeText(r[c.key] || ""))}</td>`)
                      .join("")}</tr>`
                )
                .join("")}
            </tbody>
          </table>
        </div>`;
    };
    return `
      <details class="opinion-more">
        <summary>查看冻结符号表（状态 ${states.length} · 事件 ${events.length} · 输入 ${inputs.length}）</summary>
        <div class="opinion-more-body">
          ${renderTbl("状态符号 (ST_*)", states, [
            { key: "id", label: "符号", code: true },
            { key: "value_type", label: "类型" },
            { key: "owner_sys", label: "归属", code: true },
            { key: "meaning", label: "含义" },
          ])}
          ${renderTbl("事件符号 (EVT_*)", events, [
            { key: "id", label: "符号", code: true },
            { key: "owner_sys", label: "归属", code: true },
            { key: "meaning", label: "含义" },
          ])}
          ${renderTbl("输入符号 (IN_*)", inputs, [
            { key: "id", label: "符号", code: true },
            { key: "owner_sys", label: "归属", code: true },
            { key: "description", label: "说明" },
          ])}
        </div>
      </details>
    `;
  }

  function syncFloatingPanelsLayout() {
    const hnPanel = $("human-note-panel");
    const chatShell = $("chat-shell");
    if (!hnPanel) return;
    const chatVisible = Boolean(state.chatOpen && chatShell && !chatShell.classList.contains("hidden"));
    const wideViewport = window.innerWidth >= 960;
    hnPanel.classList.toggle("chat-open-offset", Boolean(state.humanNotesOpen && chatVisible && wideViewport));
  }

  /* ---------------- AI 策划圆桌实时聊天室 & 讨论复现 ---------------- */
  const CHAT_ROSTER = [
    { key: "lead_designer", name: "主策划", suit: "★" },
    { key: "reviewer:commercial_player", name: "玩家", suit: "◎" },
    { key: "reviewer:narrative", name: "叙事", suit: "✦" },
    { key: "reviewer:tech", name: "程序", suit: "⬡" },
    { key: "reviewer:art", name: "美术", suit: "◈" },
    { key: "specialist:audio", name: "音频", suit: "♪" },
    { key: "post_write_auditor", name: "体检", suit: "⚑" },
  ];

  function canonicalRosterKey(rawKey) {
    if (!rawKey) return "lead_designer";
    if (rawKey.startsWith("card_pool:") || rawKey === "feasibility_and_fusion_judge" || rawKey === "conflict_triage") return "lead_designer";
    if (rawKey === "specialist:system") return "reviewer:tech";
    if (rawKey === "specialist:narrative") return "reviewer:narrative";
    if (rawKey === "specialist:art") return "reviewer:art";
    return rawKey;
  }

  function renderChatDock() {
    const shell = $("chat-shell");
    const pill = $("chat-pill");
    const win = $("chat-window");
    const topBtn = $("btn-chat-toggle");
    const topLabel = $("btn-chat-label");
    if (!shell || !pill || !win) return;

    const typingList = Object.values(state.chatTyping);
    const hasActivity = typingList.length > 0 || state.chatMessages.length > 0 || state.chatReplaying;
    const hideInModels = state.pageMode === "models";

    shell.classList.toggle("hidden", !hasActivity || hideInModels);
    if (topBtn) {
      topBtn.classList.toggle("is-live", typingList.length > 0 || state.chatReplaying);
      topBtn.classList.toggle("gold-outline", state.chatOpen && !hideInModels);
      if (topLabel) {
        topLabel.textContent = typingList.length > 0
          ? `讨论中 (${typingList.length})`
          : state.chatMessages.length > 0
            ? `讨论实况 (${state.chatMessages.length})`
            : "讨论实况";
      }
    }
    if (!hasActivity || hideInModels) {
      syncFloatingPanelsLayout();
      return;
    }

    pill.classList.toggle("hidden", state.chatOpen);
    pill.classList.toggle("is-live", typingList.length > 0 || state.chatReplaying);
    win.classList.toggle("hidden", !state.chatOpen);

    const pillText = $("chat-pill-text");
    const pillCount = $("chat-pill-count");
    if (pillText) {
      if (typingList.length > 0) {
        const names = typingList.slice(0, 2).map((t) => t.speaker_name).join("、");
        pillText.textContent = `${names}${typingList.length > 2 ? " 等" : ""}正在发言…`;
      } else {
        pillText.textContent = "💬 AI 讨论实况";
      }
    }
    if (pillCount) pillCount.textContent = String(state.chatMessages.length);

    if (!state.chatOpen) {
      syncFloatingPanelsLayout();
      return;
    }

    const subEl = $("chat-head-sub");
    if (subEl) {
      subEl.textContent = state.chatReplaying
        ? "正在复现圆桌讨论过程…"
        : typingList.length > 0
          ? `${typingList.length} 位成员正在思考并输入…`
          : `共 ${state.chatMessages.length} 条真实协作发言`;
    }

    const replayBtn = $("btn-chat-replay");
    if (replayBtn) {
      replayBtn.disabled = state.chatMessages.length === 0 || typingList.length > 0;
      replayBtn.textContent = state.chatReplaying ? "■ 停止复现" : "▶ 复现讨论";
    }

    const activeRosterKeys = new Set(Object.keys(state.chatTyping).map(canonicalRosterKey));
    const spokenRosterKeys = new Set(state.chatMessages.map((m) => canonicalRosterKey(m.speaker_key)));
    const rosterEl = $("chat-roster");
    if (rosterEl) {
      rosterEl.innerHTML = CHAT_ROSTER.map((r) => {
        const isTyping = activeRosterKeys.has(r.key);
        const hasSpoken = spokenRosterKeys.has(r.key);
        return `<span class="chat-avatar${isTyping ? " typing" : ""}${hasSpoken ? " spoken" : ""}" title="${esc(r.name)}">${r.suit} ${esc(r.name)}</span>`;
      }).join("");
    }

    const feedEl = $("chat-feed");
    if (feedEl) {
      let lastStep = null;
      const msgHtml = state.chatMessages
        .map((m) => {
          let divider = "";
          if (m.step && m.step !== lastStep) {
            const stepInfo = STEPS.find((st) => st.key === m.step);
            divider = `<div class="chat-step-divider"><span>${esc(stepInfo ? stepInfo.label : m.step)}</span></div>`;
            lastStep = m.step;
          }
          const text = humanizeText(m.text);
          if (m.kind === "phase") {
            return `${divider}<div class="chat-phase"><span>${esc(text)}</span></div>`;
          }
          return `${divider}
            <div class="chat-bubble-row">
              <div class="chat-bubble-avatar">${esc(m.suit || "✦")}</div>
              <div class="chat-bubble">
                <div class="chat-bubble-meta">
                  <strong>${esc(m.speaker_name || "成员")}</strong>
                  ${m.model ? `<span class="chat-model-chip">${esc(m.model)}</span>` : ""}
                  ${m.tag ? `<span class="chat-tag-chip">${esc(m.tag)}</span>` : ""}
                </div>
                <div class="chat-bubble-text">${esc(text)}</div>
              </div>
            </div>`;
        })
        .join("");

      const typingHtml = typingList
        .map(
          (t) => `
          <div class="chat-bubble-row is-typing">
            <div class="chat-bubble-avatar typing">${esc(t.suit || "✦")}</div>
            <div class="chat-bubble typing">
              <div class="chat-bubble-meta">
                <strong>${esc(t.speaker_name || "成员")}</strong>
                ${t.model ? `<span class="chat-model-chip">${esc(t.model)}</span>` : ""}
                <span class="chat-typing-dots" aria-label="正在输入"><i></i><i></i><i></i></span>
              </div>
              <div class="chat-bubble-text">${esc(humanizeText(t.text || "正在思考发言…"))}</div>
            </div>
          </div>`
        )
        .join("");

      feedEl.innerHTML = msgHtml + typingHtml || `<div class="panel-hint" style="text-align:center; padding:18px 0;">点击生成或提交，AI 团队就会在这里展开讨论。</div>`;
      feedEl.scrollTop = feedEl.scrollHeight;
    }
    syncFloatingPanelsLayout();
  }

  function setChatOpen(open, { manual = false } = {}) {
    state.chatOpen = Boolean(open);
    if (manual && !open) state.chatMinimizedByUser = true;
    if (manual && open) state.chatMinimizedByUser = false;
    if (state.chatOpen && window.innerWidth < 960 && state.humanNotesOpen) {
      state.humanNotesOpen = false;
      renderTopbar();
      renderHumanNotePanel();
    }
    renderChatDock();
    syncFloatingPanelsLayout();
  }

  function stopDiscussionReplay() {
    if (state.chatReplayTimer) {
      clearTimeout(state.chatReplayTimer);
      state.chatReplayTimer = null;
    }
    state.chatReplaying = false;
    state.chatTyping = {};
  }

  function startLiveWait(initialSpeaker, initialText, { openDrawer = true } = {}) {
    stopDiscussionReplay();
    connectLiveStream();
    state.chatTyping = {
      [initialSpeaker.speaker_key || "lead_designer"]: {
        speaker_key: initialSpeaker.speaker_key || "lead_designer",
        speaker_name: initialSpeaker.speaker_name || "主策划",
        suit: initialSpeaker.suit || "★",
        model: initialSpeaker.model || "",
        text: initialText || "正在召集团队响应…",
      },
    };
    if (openDrawer && !state.chatMinimizedByUser) state.chatOpen = true;
    renderChatDock();
  }

  function finishLiveWait() {
    state.chatTyping = {};
    renderChatDock();
    disconnectLiveStream();
  }

  function handleLiveEvent(msg) {
    if (!msg || !msg.kind) return;
    if (msg.kind === "done") {
      state.chatTyping = {};
      renderChatDock();
      return;
    }
    const skey = msg.speaker_key || "lead_designer";
    if (msg.kind === "typing") {
      state.chatTyping = { ...state.chatTyping, [skey]: msg };
      renderChatDock();
      return;
    }
    if (msg.kind === "message" || msg.kind === "phase") {
      const nextTyping = { ...state.chatTyping };
      delete nextTyping[skey];
      state.chatTyping = nextTyping;
      if (!state.chatMessages.some((x) => x.id === msg.id)) {
        state.chatMessages.push(msg);
        if (state.chatMessages.length > 120) state.chatMessages.shift();
      }
      renderChatDock();
    }
  }

  function disconnectLiveStream({ immediate = false } = {}) {
    if (state.liveSseCloseTimer) {
      clearTimeout(state.liveSseCloseTimer);
      state.liveSseCloseTimer = null;
    }
    if (!state.liveSse) return;
    if (immediate) {
      state.liveSse.close();
      state.liveSse = null;
      return;
    }
    state.liveSseCloseTimer = setTimeout(() => {
      state.liveSseCloseTimer = null;
      if (state.liveSse) {
        state.liveSse.close();
        state.liveSse = null;
      }
    }, 400);
  }

  function connectLiveStream() {
    if (state.liveSseCloseTimer) {
      clearTimeout(state.liveSseCloseTimer);
      state.liveSseCloseTimer = null;
    }
    if (new URLSearchParams(location.search).get("nosse") === "1") return;
    if (typeof document !== "undefined" && document.hidden) return;
    if (state.liveSse && state.liveSse.readyState !== 2) return;
    if (state.liveSse) {
      state.liveSse.close();
      state.liveSse = null;
    }
    try {
      const es = new EventSource(withApiBase(`/api/live/stream?channel=${encodeURIComponent(STREAM_ID)}`));
      ["phase", "typing", "message", "done"].forEach((evName) => {
        es.addEventListener(evName, (ev) => {
          try {
            handleLiveEvent(JSON.parse(ev.data));
          } catch (_) {
            /* ignore */
          }
        });
      });
      state.liveSse = es;
    } catch (_) {
      /* ignore */
    }
  }

  async function loadProjectDiscussion(pid) {
    if (!pid || state.chatReplaying) return;
    try {
      const res = await api("GET", `/api/projects/${encodeURIComponent(pid)}/discussion`);
      if (Array.isArray(res.messages) && res.messages.length && !Object.keys(state.chatTyping).length) {
        state.chatMessages = res.messages;
        renderChatDock();
      }
    } catch (_) {
      /* ignore */
    }
  }

  async function replayDiscussion() {
    if (state.chatReplaying) {
      stopDiscussionReplay();
      if (state.currentProjectId) await loadProjectDiscussion(state.currentProjectId);
      renderChatDock();
      return;
    }
    if (!state.chatMessages.length && state.currentProjectId) {
      await loadProjectDiscussion(state.currentProjectId);
    }
    const script = [...state.chatMessages];
    if (!script.length) {
      toast("当前暂无可复现的讨论记录", "");
      return;
    }
    stopDiscussionReplay();
    state.chatReplaying = true;
    state.chatOpen = true;
    state.chatMessages = [];
    renderChatDock();

    let idx = 0;
    const stepNext = () => {
      if (!state.chatReplaying || idx >= script.length) {
        state.chatReplaying = false;
        state.chatTyping = {};
        renderChatDock();
        return;
      }
      const item = script[idx++];
      if (item.kind === "phase") {
        state.chatMessages.push(item);
        renderChatDock();
        state.chatReplayTimer = setTimeout(stepNext, 260);
        return;
      }
      const skey = item.speaker_key || `replay-${idx}`;
      state.chatTyping = {
        [skey]: { ...item, kind: "typing", text: "正在整理观点发言…" },
      };
      renderChatDock();
      state.chatReplayTimer = setTimeout(() => {
        if (!state.chatReplaying) return;
        state.chatTyping = {};
        state.chatMessages.push(item);
        playTone("pick");
        renderChatDock();
        state.chatReplayTimer = setTimeout(stepNext, 320);
      }, 280);
    };
    stepNext();
  }

  function connectSSE(projectId) {
    // 已停用无监听器的常驻事件流，避免占满 HTTP/1.1 同源 6 连接池；
    // L1 状态同步统一由 startL1SyncPolling() 与 step3/progress 轮询负责。
    if (state.sse) {
      state.sse.close();
      state.sse = null;
    }
  }

  /* ---------------- 项目切换自定义下拉菜单 ---------------- */
  function projectStageLabel(stage) {
    if (stage === "FROZEN") return { text: "已定稿", frozen: true };
    const key = stageToStepKey(stage);
    const hit = STEPS.find((st) => st.key === key);
    return { text: hit ? hit.label : "进行中", frozen: false };
  }

  function setProjectMenuOpen(open) {
    state.projectMenuOpen = Boolean(open);
    const switcher = $("project-switcher");
    const trigger = $("project-trigger");
    const menu = $("project-menu");
    if (!switcher || !trigger || !menu) return;
    switcher.classList.toggle("open", state.projectMenuOpen);
    trigger.setAttribute("aria-expanded", String(state.projectMenuOpen));
    menu.classList.toggle("hidden", !state.projectMenuOpen);
  }

  function formatDevHours(val) {
    const n = Number(val);
    if (!Number.isFinite(n) || n <= 0) return "";
    return Number.isInteger(n) ? String(n) : String(Number(n.toFixed(1)));
  }

  function devHoursBadgeHtml(session, fallbackHours = null) {
    const raw = session?.boundary?.target_dev_hours ?? fallbackHours;
    const label = formatDevHours(raw);
    if (!label) return "";
    return `<span class="dev-hours-badge" title="立项时设定的项目规定开发工期上限">⏱ 规定工期：${esc(label)} 小时</span>`;
  }

  /* ---------------- 顶栏 ---------------- */
  function renderTopbar() {
    const switcher = $("project-switcher");
    const trigger = $("project-trigger");
    const currentNameEl = $("project-current-name");
    const menuHead = $("project-menu-head");
    const menuList = $("project-menu-list");
    const metaSub = $("meta-sub");
    const btnArchive = $("btn-archive");

    const hasProjects = state.projects.length > 0;
    switcher.classList.toggle("hidden", !hasProjects);
    const showVersion = hasProjects && state.session && state.pageMode === "workspace" && state.viewStep !== "step1" && state.viewStep !== "step0";
    metaSub.classList.toggle("hidden", !showVersion);
    btnArchive.classList.toggle("hidden", !state.session);

    const isCreatingNew = state.pageMode === "workspace" && state.viewStep === "step0";
    const activeProj = state.projects.find((p) => p.project_id === state.currentProjectId) || state.projects[0];
    if (hasProjects) {
      const displayName = isCreatingNew
        ? "新建项目"
        : (activeProj?.project_name || activeProj?.project_id || "选择项目");
      currentNameEl.textContent = displayName;
      trigger.title = isCreatingNew ? "点击切换已有项目" : `当前项目：${displayName}（点击切换或新建）`;
      trigger.classList.toggle("is-new", isCreatingNew);
      menuHead.textContent = `已有项目 · ${state.projects.length}`;

      menuList.innerHTML = "";
      for (const p of state.projects) {
        const isActive = !isCreatingNew && p.project_id === state.currentProjectId;
        const stInfo = projectStageLabel(p.stage);
        const item = document.createElement("button");
        item.type = "button";
        item.role = "option";
        item.setAttribute("aria-selected", String(isActive));
        item.className = `project-menu-item${isActive ? " active" : ""}`;
        item.title = p.project_name || p.project_id;
        item.innerHTML = `
          <span class="pm-main">
            <span class="pm-dot" aria-hidden="true"></span>
            <span class="pm-name">${esc(p.project_name || p.project_id)}</span>
          </span>
          <span class="pm-right">
            <span class="pm-stage${stInfo.frozen ? " frozen" : ""}">${esc(stInfo.text)}</span>
            ${isActive ? `<span class="pm-check" aria-hidden="true">✓</span>` : ""}
          </span>
        `;
        item.onclick = async () => {
          setProjectMenuOpen(false);
          playTone("pick");
          state.pageMode = "workspace";
          await loadProject(p.project_id, { userSelected: true });
        };
        menuList.appendChild(item);
      }
    } else {
      setProjectMenuOpen(false);
    }

    const s = state.session;
    if (showVersion && s) {
      const stInfo = projectStageLabel(s.stage);
      const syncSuffix =
        state.syncState === "offline"
          ? " · 后端离线"
          : state.lastSyncLabel
            ? ` · 已同步 ${state.lastSyncLabel}`
            : "";
      const hoursLabel = formatDevHours(s.boundary?.target_dev_hours);
      const hoursSuffix = hoursLabel ? ` · ⏱ 规定工期：${hoursLabel} 小时` : "";
      metaSub.textContent = `${s.spec_version} · ${stInfo.text}${hoursSuffix}${syncSuffix}`;
    } else {
      metaSub.textContent = "";
    }

    const nav = $("step-nav");
    nav.innerHTML = "";
    const curStageIdx = s ? stepIndex(stageToStepKey(s.stage)) : 0;
    for (let i = 0; i < STEPS.length; i++) {
      const st = STEPS[i];
      const btn = document.createElement("button");
      const isDone = s && (i < curStageIdx || s.stage === "FROZEN");
      const isActive = state.pageMode === "workspace" && state.viewStep === st.key;
      btn.className = `step-item${isDone ? " done" : ""}${isActive ? " active" : ""}`;
      btn.disabled = !s && i > 0 ? true : i > curStageIdx;
      btn.innerHTML = `<span class="dot"></span>${st.label}`;
      btn.onclick = () => {
        state.pageMode = "workspace";
        state.viewStep = st.key;
        saveL1ViewPrefs({ creating_new: st.key === "step0" });
        renderAll();
      };
      nav.appendChild(btn);
    }

    $("btn-settings").classList.toggle("hidden", IN_STUDIO);
    $("btn-settings").classList.toggle("gold-outline", state.pageMode === "models");
    $("btn-sound").textContent = state.soundOn ? "音效 开" : "音效 关";
    const btnHuman = $("btn-human-note");
    if (btnHuman) {
      const hasProjSession = Boolean(state.session) && state.pageMode === "workspace";
      btnHuman.classList.toggle("hidden", !hasProjSession);
      const openNoteCount = hasProjSession
        ? (state.session.human_notes || []).filter((n) => n.status === "OPEN").length
        : 0;
      btnHuman.textContent = openNoteCount ? `✎ 我想说 (${openNoteCount})` : "✎ 我想说";
      btnHuman.classList.toggle("gold-outline", Boolean(state.humanNotesOpen && hasProjSession));
    }
    const btnDesignTop = $("btn-design-boards-top");
    if (btnDesignTop) {
      btnDesignTop.classList.toggle("hidden", !(state.session && state.pageMode === "workspace"));
    }
  }

  function renderAll() {
    document.body.classList.toggle("page-models", state.pageMode === "models");
    renderTopbar();
    renderChatDock();
    window.scrollTo({ top: 0, behavior: "instant" });
    const stage = $("stage");
    stage.classList.toggle("stage-top", state.pageMode === "models");
    if (state.pageMode === "models") {
      renderModelsPage(stage);
      return;
    }
    if (state.pageMode !== "workspace" || !state.session || state.viewStep !== "step3" || state.step3PollProjectId !== state.currentProjectId) {
      stopStep3ProgressPoll();
    }
    if (state.missingInL1ProjectId && !state.session) {
      renderMissingInL1Notice(stage, state.missingInL1ProjectId);
      return;
    }
    if (!state.session || state.viewStep === "step0") renderStep0(stage);
    else if (state.viewStep === "step1") renderStep1(stage);
    else if (state.viewStep === "step2") renderStep2(stage);
    else if (state.viewStep === "step3") renderStep3(stage);
    else if (state.viewStep === "step4") renderStep4(stage);
    else renderStep5(stage);
  }

  function renderMissingInL1Notice(container, missingPid) {
    const label = esc(missingPid);
    container.innerHTML = `
      <section class="l1-missing-card" role="status">
        <span class="l1-missing-badge">暂无策划会话</span>
        <h2 class="l1-missing-title">当前选中的项目「${label}」在策划构思中暂无会话记录</h2>
        <p class="l1-missing-desc">（来自外部导入或夹具）你可以切换去「02 制作排程 / 03 执行产出」查看，或直接新建一个游戏策划。</p>
        <div class="l1-missing-actions">
          <button type="button" class="primary-btn" id="btn-l1-missing-new">✦ 新建游戏策划</button>
          ${IN_STUDIO ? `
            <button type="button" class="quiet-btn" id="btn-l1-missing-go-l2">前往 02 制作排程 →</button>
            <button type="button" class="quiet-btn" id="btn-l1-missing-go-l3">前往 03 执行产出 →</button>
          ` : ""}
        </div>
      </section>
    `;
    const newBtn = $("btn-l1-missing-new");
    if (newBtn) {
      newBtn.onclick = () => {
        state.missingInL1ProjectId = "";
        state.currentProjectId = "";
        state.session = null;
        state.pageMode = "workspace";
        state.viewStep = "step0";
        saveL1ViewPrefs({ creating_new: true });
        renderAll();
        emitL1State();
      };
    }
    const goL2 = $("btn-l1-missing-go-l2");
    if (goL2) {
      goL2.onclick = () => notifyStudio("studio:switch-layer", { layer: "orchestrator", project_id: missingPid });
    }
    const goL3 = $("btn-l1-missing-go-l3");
    if (goL3) {
      goL3.onclick = () => notifyStudio("studio:switch-layer", { layer: "execution", project_id: missingPid });
    }
  }

  /* ---------------- Step 0 · 写灵感（零废话、零重复标题） ---------------- */
  function renderStep0(container) {
    let optOpen = false;
    let pickedPillars = [];
    let selectedHoursPreset = "";

    container.innerHTML = `
      <section class="step0-wrap">
        <div class="stage-bar">
          <div class="stage-bar-left">
            <h2>你的游戏想法</h2>
          </div>
          <div class="stage-bar-tools">
            <button class="quiet-btn" id="s0-fill-demo">填入示例</button>
          </div>
        </div>

        <div class="game-card gold-card contract-card">
          <textarea
            id="s0-nl"
            class="hero-textarea"
            placeholder="例如：雨夜复古当铺，客人来典当记忆换情报，我每收下一段回忆都会忘掉一件自己的往事……"
          ></textarea>

          <div class="dev-time-bar" id="s0-dev-time-bar" role="group" aria-label="项目规定时间（开发工期）">
            <span class="dev-time-label">⏱ 项目规定时间</span>
            <div class="dev-time-chips">
              <button type="button" class="dev-time-chip active" data-hours="">不限</button>
              <button type="button" class="dev-time-chip" data-hours="12">12h<span class="dtc-sub">极速原型</span></button>
              <button type="button" class="dev-time-chip" data-hours="24">24h<span class="dtc-sub">1天</span></button>
              <button type="button" class="dev-time-chip" data-hours="48">48h<span class="dtc-sub">2天</span></button>
              <button type="button" class="dev-time-chip" data-hours="72">72h<span class="dtc-sub">3天</span></button>
              <button type="button" class="dev-time-chip" data-hours="custom">自定义</button>
            </div>
            <div class="dev-time-custom hidden" id="s0-dev-time-custom-wrap">
              <input id="s0-dev-hours-custom" class="input dev-time-input" type="number" min="1" max="2000" step="1" placeholder="1~2000" aria-label="自定义开发工期小时数" />
              <span class="dev-time-unit">小时</span>
            </div>
          </div>

          <div id="s0-opt-panel" class="opt-panel hidden">
            <div class="field-grid cols-3">
              <div class="field">
                <label>项目名称</label>
                <input id="s0-name" class="input" placeholder="留空自动起名" />
              </div>
              <div class="field">
                <label>开发规模</label>
                <select id="s0-scope" class="select-box">
                  <option value="indie_stylized_2d">小型 2D 独立游戏</option>
                  <option value="micro_2d">超轻量 2D 小游戏</option>
                  <option value="indie_light_25d">轻 2.5D 风格化</option>
                </select>
              </div>
              <div class="field">
                <label>创意方式</label>
                <select id="s0-ideation" class="select-box">
                  <option value="auto">自动判断</option>
                  <option value="diverge">头脑风暴（每批 6 张）</option>
                  <option value="refine">紧扣原设（每批 3 张）</option>
                </select>
              </div>
              <div class="field">
                <label>目标游戏引擎<span class="field-note">（可留空，制作期再选）</span></label>
                <select id="s0-engine-plugin" class="select-box">
                  <option value="">自动（默认内置引擎）</option>
                </select>
              </div>
              <div class="field">
                <label>输入解析方式</label>
                <select id="s0-input-mode" class="select-box">
                  <option value="natural_language">自然语言灵感段（自动提炼锚点）</option>
                  <option value="form">表单精准约束（严格按表单定界）</option>
                </select>
              </div>
              <div class="field">
                <label>参考或延续项目<span class="field-note">（可选）</span></label>
                <input id="s0-ref-project" class="input" placeholder="参考作品气质或已有项目 ID" />
              </div>
              <div class="field full">
                <label>排雷禁忌 / 避坑要求<span class="field-note">（明确不想做的元素，逗号或换行分隔）</span></label>
                <input id="s0-negatives" class="input" placeholder="例如：不要数值养成、不要长对话树、不要平台跳跃" />
              </div>
              <div class="field full">
                <label>优先方向<span class="field-note">（可选 1~4 项，按先后顺序逐维定调）</span></label>
                <div class="pillar-picker" id="s0-pillars"></div>
              </div>
            </div>
          </div>

          <div class="form-footer">
            <button type="button" class="opt-toggle" id="s0-opt-toggle">
              <span id="s0-opt-caret">▸</span> 更多设置<span id="s0-opt-summary" class="field-note"></span>
            </button>
            <button id="s0-submit" class="primary-btn">生成创意牌 →</button>
          </div>
        </div>
      </section>
    `;

    function renderPillarChips() {
      const box = $("s0-pillars");
      box.innerHTML = "";
      const unselected = ALL_PILLARS.filter((p) => !pickedPillars.includes(p));

      pickedPillars.forEach((p, idx) => {
        if (idx > 0) {
          const arrow = document.createElement("span");
          arrow.className = "pillar-sep";
          arrow.textContent = ">";
          box.appendChild(arrow);
        }
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "pillar-chip picked";
        btn.title = "点击取消";
        btn.textContent = `${idx + 1}. ${PILLAR_SUIT[p]} ${PILLAR_ZH[p]}`;
        btn.onclick = () => {
          playTone("pick");
          pickedPillars = pickedPillars.filter((x) => x !== p);
          renderPillarChips();
        };
        box.appendChild(btn);
      });

      if (pickedPillars.length > 0 && unselected.length > 0) {
        const sep = document.createElement("span");
        sep.className = "pillar-sep";
        sep.textContent = "|";
        box.appendChild(sep);
      }

      unselected.forEach((p) => {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "pillar-chip";
        btn.title = "点击设为优先";
        btn.textContent = `${PILLAR_SUIT[p]} ${PILLAR_ZH[p]}`;
        btn.onclick = () => {
          playTone("pick");
          if (pickedPillars.length < 4) pickedPillars.push(p);
          renderPillarChips();
        };
        box.appendChild(btn);
      });

      const negCount = ($("s0-negatives")?.value || "")
        .split(/[，,\n；;]+/)
        .map((x) => x.trim())
        .filter(Boolean).length;
      const summaryParts = [];
      if (pickedPillars.length) summaryParts.push(pickedPillars.map((p) => PILLAR_ZH[p]).join(" > "));
      if (negCount) summaryParts.push(`${negCount} 条避坑`);
      const optSummaryEl = $("s0-opt-summary");
      if (optSummaryEl) optSummaryEl.textContent = summaryParts.length ? ` · ${summaryParts.join(" · ")}` : "";
    }
    renderPillarChips();
    const negInputEl = $("s0-negatives");
    if (negInputEl) negInputEl.oninput = renderPillarChips;

    if (IN_STUDIO) {
      fetch("/api/studio/engine-plugins?probe=0")
        .then((r) => (r.ok ? r.json() : null))
        .then((data) => {
          const sel = $("s0-engine-plugin");
          if (!sel || !data || !Array.isArray(data.plugins)) return;
          const enabled = data.plugins.filter((p) => p.enabled !== false);
          const active = (data.plugins || []).find((p) => p.plugin_id === data.default_plugin_id);
          const activeLabel = active?.manifest?.name || data.default_plugin_id || "web-canvas-ts";
          sel.innerHTML = `<option value="">自动（当前技术栈：${esc(activeLabel)}）</option>` +
            enabled.map((p) => `<option value="${esc(p.plugin_id)}">${esc(p.manifest?.name || p.plugin_id)}</option>`).join("");
        })
        .catch(() => {});
    }

    const devTimeBar = $("s0-dev-time-bar");
    const devTimeCustomWrap = $("s0-dev-time-custom-wrap");
    const devTimeCustomInput = $("s0-dev-hours-custom");
    if (devTimeBar) {
      devTimeBar.querySelectorAll(".dev-time-chip").forEach((chip) => {
        chip.onclick = () => {
          playTone("pick");
          selectedHoursPreset = chip.dataset.hours ?? "";
          devTimeBar.querySelectorAll(".dev-time-chip").forEach((c) => {
            c.classList.toggle("active", c === chip);
          });
          const isCustom = selectedHoursPreset === "custom";
          if (devTimeCustomWrap) devTimeCustomWrap.classList.toggle("hidden", !isCustom);
          if (isCustom && devTimeCustomInput) devTimeCustomInput.focus();
        };
      });
    }

    const optToggleBtn = $("s0-opt-toggle");
    if (optToggleBtn) {
      optToggleBtn.onclick = () => {
        optOpen = !optOpen;
        $("s0-opt-panel")?.classList.toggle("hidden", !optOpen);
        const caretEl = $("s0-opt-caret");
        if (caretEl) caretEl.textContent = optOpen ? "▾" : "▸";
      };
    }

    const fillDemoBtn = $("s0-fill-demo");
    if (fillDemoBtn) {
      fillDemoBtn.onclick = () => {
        playTone("pick");
        const nlEl = $("s0-nl");
        if (nlEl) {
          nlEl.value =
            "想做一款雨夜复古当铺 2D 独立游戏《雨夜记忆当铺》，顾客拿珍贵回忆来典当换情报，但我每收下一段回忆就必须忘掉一件关于自己的真相。";
        }
        const nameEl = $("s0-name");
        if (optOpen && nameEl) nameEl.value = "雨夜记忆当铺";
      };
    }

    const submitS0Btn = $("s0-submit");
    if (submitS0Btn) {
      submitS0Btn.onclick = async () => {
        // 在任何 await / 重渲染之前一次性快照全部 Step 0 表单值，避免切步销毁 DOM 后读取 null.value
        const nlEl = $("s0-nl");
        const text = (nlEl?.value || "").trim();
        if (!text) {
          toast("先随便写几句游戏想法吧", "err");
          nlEl?.focus();
          return;
        }
        const projectName = ($("s0-name")?.value || "").trim();
        const scopeTier = $("s0-scope")?.value || "standard";
        const ideationMode = $("s0-ideation")?.value || "auto";
        const inputMode = $("s0-input-mode")?.value || "natural_language";
        const negList = ($("s0-negatives")?.value || "")
          .split(/[，,\n；;]+/)
          .map((x) => x.trim())
          .filter(Boolean);
        const refProj = ($("s0-ref-project")?.value || "").trim() || null;
        const preferredEnginePlugin = ($("s0-engine-plugin")?.value || "").trim() || null;
        const selectedPillars = pickedPillars.length ? [...pickedPillars] : null;
        let targetDevHours = null;
        if (selectedHoursPreset === "custom") {
          const rawHours = (devTimeCustomInput?.value || "").trim();
          const parsedHours = Number(rawHours);
          if (!rawHours || !Number.isFinite(parsedHours) || parsedHours < 1 || parsedHours > 2000) {
            toast("请输入 1~2000 之间的规定工期小时数", "err");
            devTimeCustomInput?.focus();
            return;
          }
          targetDevHours = parsedHours;
        } else if (selectedHoursPreset !== "") {
          targetDevHours = Number(selectedHoursPreset);
        }
        // 开工前模型就绪检查（仅 live 模式拦截，mock/离线/接口不可达时静默放行）
        if (state.meta?.mode !== "mock") {
          try {
            const poolData = await api("GET", "/api/settings/model-pool");
            const poolIsMock = Boolean(
              poolData?.force_mock || poolData?.pool_mode === "mock" || poolData?.effective_mode === "mock"
            );
            if (!poolIsMock && poolData && Array.isArray(poolData.models)) {
              const liveEnabled = poolData.models.filter((m) => {
                if (!m || m.enabled === false) return false;
                const adapter = String(m.adapter || "").toLowerCase();
                const modelName = String(m.model || "").trim().toLowerCase();
                return adapter !== "mock" && modelName !== "" && !modelName.startsWith("mock");
              });
              if (liveEnabled.length === 0) {
                toast("请先在顶栏「模型中心」配置并测通可用模型后再开始创作", "err");
                return;
              }
            }
          } catch (_) {
            // 接口不可达或测试桩环境：优雅放行，不阻塞演示或单测
          }
        }
        const btn = $("s0-submit") || submitS0Btn;
        if (btn) {
          btn.disabled = true;
          btn.textContent = "AI 团队头脑风暴中…";
        }
        state.chatMessages = [];
        startLiveWait({ speaker_key: "lead_designer", speaker_name: "主策划", suit: "★" }, "正在阅读你的想法并召集发牌小组…", { openDrawer: true });
        try {
          const data = await api("POST", "/api/projects", {
            project_name: projectName,
            input_mode: inputMode,
            raw_paragraph: text,
            seed_idea: text,
            negatives: negList,
            scope_tier: scopeTier,
            ideation_mode: ideationMode,
            lead_pillars: selectedPillars,
            reference_or_parent_project: refProj,
            preferred_engine_plugin: preferredEnginePlugin,
            target_dev_hours: targetDevHours,
          });
          finishLiveWait();
          await refreshProjectsList();
          applySessionPayload(data, { autoFollowStage: true, triggerDeal: true, userSelected: true });
          const modeLabel = IDEATION_ZH[data.session.boundary?.ideation_mode] || "多角度发散脑洞";
          const isAuto = ideationMode === "auto";
          toast(isAuto ? `已按你的想法自动采用「${modeLabel}」` : `已生成「${modeLabel}」创意牌`, "ok");
        } catch (err) {
          finishLiveWait();
          toast(err.message, "err");
          if (btn && btn.isConnected) {
            btn.disabled = false;
            btn.textContent = "生成创意牌 →";
          }
        }
      };
    }
  }

  /* ---------------- Step 1 · 逐维顺序定调 + 同维度随机 Roll + 跨 Roll 融合区 ---------------- */
  function renderStep1(container) {
    const s = state.session;
    const ps = activePillarState();
    if (!ps) return renderStep0(container);

    const activeIdx = s.active_pillar_index || 0;
    const leadPillars = s.boundary?.lead_pillars?.length ? s.boundary.lead_pillars : [ps.pillar];
    const lockedUpstreams = (s.pillar_states || [])
      .slice(0, activeIdx)
      .map((st, idx) => ({ st, idx }))
      .filter(({ st }) => st && st.locked);

    const nextLeadPillar = activeIdx + 1 < leadPillars.length ? leadPillars[activeIdx + 1] : null;
    const usedPillars = new Set([
      ...lockedUpstreams.map(({ st }) => st.pillar),
      ps.pillar,
      ...leadPillars,
    ]);
    const extraPillars = ALL_PILLARS.filter((p) => !usedPillars.has(p));

    const aliveCards = ps.cards.filter((c) => !c.destroyed_by_guard);
    const deadCards = ps.cards.filter((c) => c.destroyed_by_guard);
    const cardMap = Object.fromEntries(aliveCards.map((c) => [c.card_id, c]));
    const trayCards = activePillarTray(s);
    const trayMap = Object.fromEntries(trayCards.map((c) => [c.card_id, c]));
    const trayIdSet = new Set(trayCards.map((c) => c.card_id));

    const suit = PILLAR_SUIT[ps.pillar] || "✦";
    const curZh = PILLAR_ZH[ps.pillar] || ps.pillar;
    const nextZh = nextLeadPillar ? PILLAR_ZH[nextLeadPillar] || nextLeadPillar : "";
    const gridCls = aliveCards.length <= 3 ? "card-table-grid cols-3" : "card-table-grid";
    const seenCount = (ps.seen_angle_ids?.length || 0) || aliveCards.length;
    const pillarAngleMeta = state.meta?.angle_deck?.pillar_counts?.[ps.pillar] || { regular: 30, wildcard: 18, total: 48 };
    const totalAnglesForPillar = pillarAngleMeta.total || 48;
    const openNotes = openHumanNotesOf(s);
    const hasOpenNotes = openNotes.length > 0;

    // 顺序优先级步骤条（先选完主维度，再自动承接进入下一维度）
    const stepperHtml = leadPillars
      .map((p, idx) => {
        const pState = s.pillar_states?.[idx];
        const isLocked = idx < activeIdx && Boolean(pState?.locked);
        const isActive = idx === activeIdx;
        const isPending = idx > activeIdx;
        const pSuit = PILLAR_SUIT[p] || "✦";
        const pZh = PILLAR_ZH[p] || p;
        const stepNum = idx + 1;
        const arrow = idx > 0 ? `<span class="ps-arrow" aria-hidden="true">→</span>` : "";

        if (isLocked) {
          return `${arrow}
            <button type="button" class="pillar-step pillar-${p} done" data-unlock-idx="${idx}" title="已定调：${esc(pState.locked_summary || pZh)}（点击可回退重选）">
              <span class="ps-badge done">✓</span>
              <span>${pSuit} ${pZh}</span>
              <span class="ps-state">已定调</span>
            </button>`;
        }
        if (isActive) {
          return `${arrow}
            <div class="pillar-step pillar-${p} active" title="当前正在筛选此维度">
              <span class="ps-badge">${stepNum}</span>
              <span>${pSuit} ${pZh}</span>
              ${trayCards.length > 0 ? `<span class="pt-count">${trayCards.length}</span>` : ""}
            </div>`;
        }
        return `${arrow}
          <div class="pillar-step pillar-${p} pending" title="请先锁定「${curZh}」维度，再自动承接进入「${pZh}」">
            <span class="ps-badge">${stepNum}</span>
            <span>${pSuit} ${pZh}</span>
            <span class="ps-state">待解锁</span>
          </div>`;
      })
      .join("");

    // 已锁定前置维度的天然承接条（进入维度 2+ 时自动展示）
    const upstreamBannerHtml = lockedUpstreams.length
      ? `
        <div class="upstream-ribbon">
          <div class="ur-left">
            <span class="ur-label">已承接前置定调</span>
            <div class="ur-chips">
              ${lockedUpstreams
                .map(({ st, idx }) => {
                  const uSuit = PILLAR_SUIT[st.pillar] || "✦";
                  const uZh = PILLAR_ZH[st.pillar] || st.pillar;
                  const summary = st.locked_cards?.length
                    ? st.locked_cards.map((c) => `「${c.title}」`).join(" + ")
                    : st.locked_summary || uZh;
                  return `
                    <button type="button" class="ur-chip pillar-${st.pillar}" data-inspect-upstream="${idx}" title="点击查看已锁定的「${uZh}」卡片详情">
                      <span class="ur-suit">${uSuit} ${uZh}</span>
                      <span class="ur-text">${esc(summary)}</span>
                    </button>
                  `;
                })
                .join("")}
            </div>
          </div>
          <button type="button" class="quiet-btn ur-back" id="btn-unlock-prev" data-unlock-idx="${lockedUpstreams[lockedUpstreams.length - 1].idx}" title="解锁回退重选上一维度">
            ↩ 重选「${PILLAR_ZH[lockedUpstreams[lockedUpstreams.length - 1].st.pillar]}」
          </button>
        </div>
      `
      : "";

    const cardsHtml = aliveCards
      .map((c, i) => {
        const inTray = trayIdSet.has(c.card_id);
        const dotCls = c.feasibility === "GREEN" ? "ok" : "warn";
        const pitchText = c.pitch || `${c.core_verb}；${c.tension_tradeoff}`;
        const dimBadge = c.dimension || c.angle_name;

        const footLeft = inTray
          ? `<span class="card-role-mark" style="color:var(--pc);">✓ 已在融合区</span>`
          : `<span class="card-status ${dotCls}">${c.feasibility === "GREEN" ? "易落地" : "需精简"}</span>`;

        const cls = [
          `game-card interactive play-card pillar-${c.pillar}`,
          state.dealAnimKey > 0 ? "dealing" : "",
          inTray ? "in-tray" : "",
        ]
          .filter(Boolean)
          .join(" ");

        return `
          <article class="${cls}" data-card-id="${esc(c.card_id)}" style="animation-delay:${i * 55}ms;">
            <div class="card-top">
              <span class="angle-tag">${suit} ${esc(dimBadge)}${c.is_wildcard ? " · 脑洞" : ""}</span>
              <span class="status-dot ${dotCls}" title="${c.feasibility === "GREEN" ? "体量合适，可直接落地" : "建议精简范围落地"}"></span>
            </div>
            <div class="card-mid">
              <div class="card-title">${esc(c.title)}</div>
              <div class="card-hairline"></div>
              <p class="card-pitch">${esc(pitchText)}</p>
            </div>
            <div class="card-foot">
              ${footLeft}
              <div class="card-mini-actions">
                <button class="card-chip-btn${inTray ? " active" : ""}" data-act="toggle-tray" data-id="${esc(c.card_id)}">${inTray ? "移出" : "+ 进融合区"}</button>
                <button class="card-chip-btn" data-act="inspect-card" data-id="${esc(c.card_id)}">详情</button>
              </div>
            </div>
          </article>
        `;
      })
      .join("");

    // 本维度底部专属融合区（玩法主次挂载 / 叙事切面编织 / 美术基底+表现 / 音频底色+点缀）
    const fusionUI = PILLAR_FUSION_UI[ps.pillar] || PILLAR_FUSION_UI.gameplay;
    const checkedIds = state.trayCheckedIds.filter((id) => trayIdSet.has(id));
    const resolvedPrimaryId = fusionUI.requiresPrimary
      ? (state.trayPrimaryId && checkedIds.includes(state.trayPrimaryId) ? state.trayPrimaryId : checkedIds[0] || null)
      : null;
    state.trayPrimaryId = resolvedPrimaryId;

    const fusion = ps.fusion_check || s.tray_fusion_check;
    const sameCheckedSet =
      fusion &&
      checkedIds.length > 0 &&
      fusion.selected_card_ids.length === checkedIds.length &&
      checkedIds.every((id) => fusion.selected_card_ids.includes(id));
    const samePrimary = !fusionUI.requiresPrimary || !fusion || fusion.primary_card_id === resolvedPrimaryId;
    const fusionMatches = Boolean(sameCheckedSet && samePrimary);

    const lockBtnLabel = nextLeadPillar
      ? `锁定「${curZh}」→ 进入「${nextZh}」`
      : `锁定「${curZh}」→ 进入评审`;

    let dockExtraCls = "";
    let captionHtml = "";
    let previewCardHtml = "";
    let primaryBtnText = lockBtnLabel;
    let primaryAction = "commit";
    let canCommit = false;

    if (checkedIds.length === 0) {
      primaryBtnText = "勾选融合区卡片";
    } else if (checkedIds.length === 1 && !hasOpenNotes && !fusionMatches) {
      primaryBtnText = lockBtnLabel;
      primaryAction = "commit";
      canCommit = true;
    } else if (!fusionMatches) {
      if (checkedIds.length === 1 && hasOpenNotes) {
        captionHtml = `<span class="warn">✎ 有 ${openNotes.length} 条待带入发言</span> · 先融合预览让系统按你的话改写定调，再锁定进入下一步`;
        primaryBtnText = "按我的发言融合预览 (1 张)";
      } else {
        primaryBtnText = fusionUI.requiresPrimary
          ? `按主次融合检验 (${checkedIds.length} 张)`
          : `编织叙事定调 (${checkedIds.length} 张)`;
      }
      primaryAction = "fuse";
    } else if (fusion.overall === "COMPATIBLE") {
      dockExtraCls = " compatible";
      const okReason = fusion.pair_results[0]?.reason || (hasOpenNotes ? "已结合你的想法完成融合定调" : "所选卡牌组合契合顺畅");
      captionHtml = `<span class="ok">✓ 融合通过</span> · ${esc(okReason)}`;
      primaryBtnText = lockBtnLabel;
      primaryAction = "commit";
      canCommit = true;
    } else if (fusion.overall === "ADAPTABLE") {
      const cons = fusion.pair_results.map((p) => p.adaptation_constraint).filter(Boolean).join("；");
      captionHtml = `<span class="warn">⚠ 可融合，注意：</span>${esc(cons)}`;
      primaryBtnText = nextLeadPillar ? `确认并进入「${nextZh}」→` : "确认并进入评审 →";
      primaryAction = "commit";
      canCommit = true;
    } else {
      dockExtraCls = " rejected";
      const bad = fusion.pair_results.find((p) => p.verdict === "INCOMPATIBLE");
      captionHtml = `<span class="danger">✕ 融合冲突：</span>${esc(bad?.reason || "建议取消其中一张冲突卡")}`;
      primaryBtnText = "重新检验";
      primaryAction = "fuse";
    }

    if (fusionMatches && fusion.overall !== "INCOMPATIBLE" && fusion.synthesized_pitch) {
      const rolesHtml = (fusion.role_breakdown || [])
        .map(
          (rb) =>
            `<span class="fp-role-chip"><b>${esc(rb.role)}</b> · ${esc(rb.title)}</span>`
        )
        .join("");
      previewCardHtml = `
        <div class="game-card gold-card fusion-preview-card">
          <div class="fp-head-row">
            <div class="fp-head">
              <span class="fp-badge">${suit} 融合定调预览</span>
              <strong class="fp-title">${esc(fusion.synthesized_title || `${curZh}融合方案`)}</strong>
            </div>
            <button type="button" class="quiet-btn btn-xs" id="btn-fp-add-note" title="写下补充想法并让系统按你的话改写这条融合定调">✎ 按我的想法改这条定调</button>
          </div>
          <p class="fp-pitch">${esc(fusion.synthesized_pitch)}</p>
          ${rolesHtml ? `<div class="fp-roles">${rolesHtml}</div>` : ""}
        </div>
      `;
    }

    const roundLabelOf = (cid) => {
      const m = String(cid).match(/-R(\d+)-/);
      return m ? `R${Number(m[1]) + 1}` : "R1";
    };

    // 最后一维且仍有未选维度时，提供低调的自定义弹出菜单「+ 顺延下一维度」
    const extraStepHtml =
      !nextLeadPillar && extraPillars.length && canCommit
        ? `
          <div class="extra-pillar-wrap" id="extra-pillar-wrap">
            <button type="button" class="quiet-btn" id="btn-extra-pillar" title="锁定当前维度后，继续承接进入另一个维度选牌">
              + 顺延加选 ▾
            </button>
            <div class="extra-pillar-menu hidden" id="extra-pillar-menu">
              <div class="epm-head">锁定「${curZh}」并继续选下一维度</div>
              ${extraPillars
                .map(
                  (ep) => `
                  <button type="button" class="epm-item pillar-${ep}" data-commit-next="${ep}">
                    <span class="epm-suit">${PILLAR_SUIT[ep]}</span>
                    <span>顺延进入「${PILLAR_ZH[ep]}」</span>
                  </button>
                `
                )
                .join("")}
            </div>
          </div>
        `
        : "";

    const trayHtml = trayCards.length
      ? `
        ${previewCardHtml}
        <div class="tray-dock pillar-${ps.pillar}${dockExtraCls}" id="tray-dock">
          <div class="tray-zone-badge pillar-${ps.pillar}" title="${esc(fusionUI.guide)}">
            <span>${suit} ${esc(fusionUI.title)}</span>
            <span class="tz-cnt">${trayCards.length}/6</span>
          </div>
          <div class="tray-cards">
            ${trayCards
              .map((tc) => {
                const isChecked = checkedIds.includes(tc.card_id);
                const isPrimary = fusionUI.requiresPrimary && isChecked && tc.card_id === resolvedPrimaryId;
                const roleTagHtml = !isChecked
                  ? ""
                  : fusionUI.requiresPrimary
                    ? isPrimary
                      ? `<span class="tc-role primary">${esc(fusionUI.primaryBadge)}</span>`
                      : `<span class="tc-role sub">${esc(fusionUI.secondaryBadge)}</span><button type="button" class="tc-promote" data-set-primary="${esc(tc.card_id)}" title="${esc(fusionUI.setPrimaryLabel)}">设为主</button>`
                    : `<span class="tc-role facet">${esc(tc.dimension || fusionUI.primaryBadge)}</span>`;
                return `
                  <div class="tray-chip pillar-${tc.pillar}${isChecked ? " checked" : ""}${isPrimary ? " is-primary" : ""}" data-tray-toggle="${esc(tc.card_id)}" title="点击勾选/取消参与融合（双击可查看详情）">
                    <span class="tc-check">${isChecked ? "✓" : ""}</span>
                    ${roleTagHtml}
                    <span>${esc(tc.title)}</span>
                    <span class="tc-round">${roundLabelOf(tc.card_id)}</span>
                    <button type="button" class="rm" data-tray-rm="${esc(tc.card_id)}" title="从融合区移出">×</button>
                  </div>
                `;
              })
              .join("")}
          </div>
          <div class="tray-actions">
            ${extraStepHtml}
            <button class="primary-btn" id="btn-tray-main" ${checkedIds.length === 0 ? "disabled" : ""}>${primaryBtnText}</button>
          </div>
        </div>
        ${captionHtml ? `<div class="fusion-caption">${captionHtml}</div>` : `<div class="quiet-guide">${esc(fusionUI.guide)}</div>`}
      `
      : `<div class="quiet-guide">${esc(fusionUI.guide)} · 可多次随机 Roll 跨轮挑牌收入融合区</div>`;

    container.innerHTML = `
      <div class="stage-bar">
        <div class="stage-bar-left">
          <div class="pillar-stepper">${stepperHtml}</div>
          ${devHoursBadgeHtml(s)}
          <span class="stage-tag" title="「${curZh}」视角池：${pillarAngleMeta.regular || 30} 个常规视角 + ${pillarAngleMeta.wildcard || 18} 个脑洞视角">第 ${ps.reroll_count + 1} 次 Roll · 「${curZh}」已看 ${seenCount}/${totalAnglesForPillar} 视角（${pillarAngleMeta.regular || 30} 常规 + ${pillarAngleMeta.wildcard || 18} 脑洞）</span>
        </div>
        <div class="stage-bar-tools">
          <button class="quiet-btn" data-open-design-boards title="看当前方案的白板设计图：概念总览、首屏线框与场景路线">看白板设计图</button>
          <button class="quiet-btn gold-outline" id="btn-reroll" title="在本维度内随机重抽一批全新视角，融合区已挑卡牌不会丢失">↻ 随机 Roll 一批</button>
          ${deadCards.length ? `<button class="quiet-btn" id="btn-view-red">已筛除 (${deadCards.length})</button>` : ""}
        </div>
      </div>

      ${upstreamBannerHtml}
      ${openNotesRibbonHtml(s, "融合预览与锁定时会按你的话改写定调")}

      <section class="${gridCls}" id="card-table-grid">${cardsHtml}</section>

      <footer class="fusion-footer">${trayHtml}</footer>
    `;

    attachCardGlint(container);

    const fpNoteBtn = $("btn-fp-add-note");
    if (fpNoteBtn) {
      fpNoteBtn.onclick = () => {
        playTone("pick");
        openHumanNotePanelWithTarget("step1_fusion");
      };
    }

    // 点击已承接前置维度标签，查看已锁定卡片详情
    container.querySelectorAll("[data-inspect-upstream]").forEach((btn) => {
      btn.onclick = () => {
        const idx = Number(btn.dataset.inspectUpstream);
        const up = s.pillar_states?.[idx];
        if (!up) return;
        const uZh = PILLAR_ZH[up.pillar] || up.pillar;
        const cards = up.locked_cards?.length
          ? up.locked_cards
          : up.cards.filter((c) => c.card_id === up.selected_main_id || (up.selected_sub_ids || []).includes(c.card_id));
        const bodyHtml = cards.length
          ? cards
              .map(
                (c) => `
                <div class="kv-card" style="border-color:var(--gold-border-soft)">
                  <div class="k" style="color:var(--gold)">${PILLAR_SUIT[up.pillar] || "✦"} ${esc(c.title)} · ${esc(c.angle_name)}</div>
                  <div class="v">${esc(c.pitch || c.core_verb)}</div>
                </div>`
              )
              .join("")
          : `<div class="kv-card"><div class="v">${esc(up.locked_summary || "已锁定")}</div></div>`;
        openModal(`已承接 · ${uZh}定调`, "当前维度的抽牌与融合均已自动以此为基础", bodyHtml);
      };
    });

    // 解锁回退重选前置维度
    async function unlockToIndex(targetIdx) {
      if (trayCards.length > 0) {
        const ok = window.confirm("回退重选前置维度将清空当前维度进度并重新承接生成，确定继续吗？");
        if (!ok) return;
      }
      playTone("pick");
      try {
        const data = await api("POST", `/api/projects/${encodeURIComponent(s.project_id)}/step1/unlock-pillar`, {
          target_index: targetIdx,
        });
        state.trayCheckedIds = [];
        applySessionPayload(data, { autoFollowStage: false, triggerDeal: true });
        toast("已解锁回退至上一维度，可调整融合定调", "ok");
      } catch (err) {
        toast(err.message, "err");
      }
    }
    container.querySelectorAll("[data-unlock-idx]").forEach((btn) => {
      btn.onclick = () => unlockToIndex(Number(btn.dataset.unlockIdx));
    });

    async function toggleCardInTray(cid) {
      playTone("pick");
      try {
        if (trayIdSet.has(cid)) {
          const data = await api("POST", `/api/projects/${encodeURIComponent(s.project_id)}/step1/tray/remove`, {
            card_id: cid,
          });
          state.trayCheckedIds = state.trayCheckedIds.filter((x) => x !== cid);
          state.dealAnimKey = 0;
          applySessionPayload(data, { autoFollowStage: false, triggerDeal: false });
        } else {
          const data = await api("POST", `/api/projects/${encodeURIComponent(s.project_id)}/step1/tray/add`, {
            card_id: cid,
            deal_next: false,
          });
          if (state.trayCheckedIds.length < 4 && !state.trayCheckedIds.includes(cid)) {
            state.trayCheckedIds.push(cid);
          }
          state.dealAnimKey = 0;
          applySessionPayload(data, { autoFollowStage: false, triggerDeal: false });
        }
      } catch (err) {
        toast(err.message, "err");
      }
    }

    container.querySelectorAll(".play-card").forEach((cardEl) => {
      const cid = cardEl.dataset.cardId;
      cardEl.addEventListener("click", (e) => {
        const actBtn = e.target.closest("[data-act]");
        if (actBtn) {
          e.stopPropagation();
          if (actBtn.dataset.act === "inspect-card") {
            openCardDetailModal(cardMap[cid]);
            return;
          }
          if (actBtn.dataset.act === "toggle-tray") {
            toggleCardInTray(cid);
            return;
          }
        }
        toggleCardInTray(cid);
      });
    });

    // 融合区勾选参与融合 / 切换主卡 / 双击看详情 / 移出融合区
    container.querySelectorAll("[data-set-primary]").forEach((btn) => {
      btn.onclick = (e) => {
        e.stopPropagation();
        playTone("pick");
        state.trayPrimaryId = btn.dataset.setPrimary;
        state.dealAnimKey = 0;
        renderStep1(container);
      };
    });

    container.querySelectorAll("[data-tray-toggle]").forEach((chip) => {
      const cid = chip.dataset.trayToggle;
      chip.onclick = (e) => {
        if (e.target.closest("[data-tray-rm]") || e.target.closest("[data-set-primary]")) return;
        playTone("pick");
        if (state.trayCheckedIds.includes(cid)) {
          state.trayCheckedIds = state.trayCheckedIds.filter((x) => x !== cid);
          if (state.trayPrimaryId === cid) state.trayPrimaryId = state.trayCheckedIds[0] || null;
        } else {
          const maxPick = fusionUI.maxPick || 3;
          if (state.trayCheckedIds.length >= maxPick) {
            toast(`「${curZh}」单次融合最多勾选 ${maxPick} 张卡片`, "err");
            return;
          }
          state.trayCheckedIds.push(cid);
          if (!state.trayPrimaryId && fusionUI.requiresPrimary) state.trayPrimaryId = cid;
        }
        state.dealAnimKey = 0;
        renderStep1(container);
      };
      chip.ondblclick = (e) => {
        if (e.target.closest("[data-tray-rm]") || e.target.closest("[data-set-primary]")) return;
        if (trayMap[cid]) openCardDetailModal(trayMap[cid]);
      };
    });

    container.querySelectorAll("[data-tray-rm]").forEach((btn) => {
      btn.onclick = async (e) => {
        e.stopPropagation();
        await toggleCardInTray(btn.dataset.trayRm);
      };
    });

    $("btn-reroll").onclick = async () => {
      const btn = $("btn-reroll");
      const grid = $("card-table-grid");
      btn.disabled = true;
      btn.textContent = "正在换一批灵感…";
      if (grid) grid.classList.add("is-rolling");
      startLiveWait({ speaker_key: "card_pool:0", speaker_name: "发牌小组", suit: "✦" }, `正在从不同视角为你重抽「${curZh}」灵感…`, { openDrawer: false });
      try {
        const data = await api("POST", `/api/projects/${encodeURIComponent(s.project_id)}/step1/reroll`, {});
        finishLiveWait();
        applySessionPayload(data, { autoFollowStage: false, triggerDeal: true });
      } catch (err) {
        finishLiveWait();
        btn.disabled = false;
        btn.textContent = "↻ 随机 Roll 一批";
        if (grid) grid.classList.remove("is-rolling");
        toast(err.message, "err");
      }
    };

    const redBtn = $("btn-view-red");
    if (redBtn) redBtn.onclick = () => openArchiveDrawer("boundary");

    async function doCommit(extraNextPillar = null) {
      if (!checkedIds.length) return;
      const dock = $("tray-dock");
      const trayMainBtn = $("btn-tray-main");
      if (trayMainBtn) trayMainBtn.disabled = true;
      playTone("stamp");
      const targetNext = extraNextPillar || nextLeadPillar;
      if (trayMainBtn) {
        trayMainBtn.textContent = targetNext
          ? `正在承接并生成「${PILLAR_ZH[targetNext]}」牌…`
          : "正在召开团队圆桌评审…";
      }
      startLiveWait(
        { speaker_key: "lead_designer", speaker_name: "主策划", suit: "★" },
        targetNext
          ? `已锁定「${curZh}」，正在通知小组承接进入「${PILLAR_ZH[targetNext]}」…`
          : "已锁定全部核心方向，正在召集圆桌评委起草与评审方案…",
        { openDrawer: !targetNext }
      );
      try {
        const payload = { card_ids: checkedIds };
        if (fusionUI.requiresPrimary && resolvedPrimaryId) payload.primary_card_id = resolvedPrimaryId;
        if (extraNextPillar) payload.next_pillar = extraNextPillar;
        const data = await api("POST", `/api/projects/${encodeURIComponent(s.project_id)}/step1/tray/commit`, payload);
        finishLiveWait();
        state.trayCheckedIds = [];
        state.trayPrimaryId = null;
        applySessionPayload(data, {
          autoFollowStage: !targetNext,
          triggerDeal: Boolean(targetNext),
        });
        if (targetNext) {
          toast(`已锁定「${curZh}」，并自动承接进入「${PILLAR_ZH[targetNext]}」维度`, "ok");
        } else {
          toast(`已锁定「${curZh}」，进入团队评审`, "ok");
        }
      } catch (err) {
        finishLiveWait();
        if (trayMainBtn) {
          trayMainBtn.disabled = false;
          trayMainBtn.textContent = primaryBtnText;
        }
        if (dock) dock.classList.add("rejected");
        toast(err.message, "err");
      }
    }

    // 「+ 顺延加选」自定义暗色弹出菜单
    const extraBtn = $("btn-extra-pillar");
    const extraMenu = $("extra-pillar-menu");
    if (extraBtn && extraMenu) {
      extraBtn.onclick = (e) => {
        e.stopPropagation();
        playTone("pick");
        extraMenu.classList.toggle("hidden");
      };
      extraMenu.querySelectorAll("[data-commit-next]").forEach((item) => {
        item.onclick = (e) => {
          e.stopPropagation();
          extraMenu.classList.add("hidden");
          doCommit(item.dataset.commitNext);
        };
      });
      const closeExtra = (e) => {
        const wrap = $("extra-pillar-wrap");
        if (!wrap) {
          document.removeEventListener("click", closeExtra);
          return;
        }
        if (!wrap.contains(e.target)) extraMenu.classList.add("hidden");
      };
      document.addEventListener("click", closeExtra);
    }

    const trayMainBtn = $("btn-tray-main");
    if (trayMainBtn) {
      trayMainBtn.onclick = async () => {
        if (!checkedIds.length) return;
        if (primaryAction === "fuse") {
          trayMainBtn.disabled = true;
          playTone("fuse");
          try {
            const [data] = await Promise.all([
              api("POST", `/api/projects/${encodeURIComponent(s.project_id)}/step1/tray/fuse`, {
                card_ids: checkedIds,
                ...(fusionUI.requiresPrimary && resolvedPrimaryId ? { primary_card_id: resolvedPrimaryId } : {}),
              }),
              new Promise((r) => setTimeout(r, 320)),
            ]);
            if (data.fusion_result?.overall === "INCOMPATIBLE") playTone("reject");
            state.dealAnimKey = 0;
            applySessionPayload(data, { autoFollowStage: false, triggerDeal: false });
          } catch (err) {
            trayMainBtn.disabled = false;
            toast(err.message, "err");
          }
        } else {
          await doCommit(null);
        }
      };
    }
  }

  function openCardDetailModal(card) {
    if (!card) return;
    const feasText = card.feasibility === "GREEN" ? "体量合适，可直接落地" : "创意出彩，建议精简范围落地";
    const labels = PILLAR_CARD_LABELS[card.pillar] || PILLAR_CARD_LABELS.gameplay;
    const pZh = PILLAR_ZH[card.pillar] || card.pillar;
    const roleHintZh = CARD_ROLE_HINT_ZH[card.card_role_hint] || card.card_role_hint || "核心骨架卡";
    openModal(
      `${card.title}`,
      `${pZh}维度 · 切入角度：${card.angle_name} · ${feasText}`,
      `
        <div class="card-meta-pills">
          ${card.dimension ? `<span class="meta-pill">切面 · ${esc(card.dimension)}</span>` : ""}
          <span class="meta-pill${card.is_wildcard ? " gold" : ""}">${card.is_wildcard ? "✦ 脑洞视角" : "常规视角"}</span>
          <span class="meta-pill">${esc(roleHintZh)}</span>
        </div>
        <div class="kv-card" style="border-color:var(--gold-border-soft)"><div class="k" style="color:var(--gold)">${esc(labels.pitch)}</div><div class="v">${esc(card.pitch || "")}</div></div>
        ${card.ten_sec_hook ? `<div class="kv-card"><div class="k">十秒吸睛钩子</div><div class="v">${esc(card.ten_sec_hook)}</div></div>` : ""}
        <div class="kv-card"><div class="k">${esc(labels.core_verb)}</div><div class="v">${esc(card.core_verb)}</div></div>
        <div class="kv-card"><div class="k">${esc(labels.tension_tradeoff)}</div><div class="v">${esc(card.tension_tradeoff)}</div></div>
        <div class="kv-card"><div class="k">${esc(labels.angle_hook)}</div><div class="v">${esc(card.angle_hook)}</div></div>
        <div class="kv-card"><div class="k">可行性评估</div><div class="v">适合受众：${esc(card.target_audience || "-")}<br/>评估说明：${esc(card.screen_note || "-")}</div></div>
        ${
          card.yellow_shrink_plan
            ? `<div class="kv-card" style="border-color:rgba(207,160,88,0.4)"><div class="k" style="color:var(--warn)">轻量化落地建议</div><div class="v">${esc(card.yellow_shrink_plan)}</div></div>`
            : ""
        }
      `
    );
  }

  /* ---------------- Step 2 · 评审方案（清晰直白的建议与分歧拍板） ---------------- */
  function renderStep2DraftRecovery(container) {
    const s = state.session;
    const s2 = s.step2 || {};
    const err = s2.last_error || "主策划起草骨架尚未完成（可能正在起草，或上次调用失败/超时）。";
    container.innerHTML = `
      <div class="table-section" style="max-width:860px;">
        <div class="stage-bar">
          <div class="stage-bar-left">
            <h2>评审方案</h2>
            <span class="stage-tag">大纲起草未完成</span>
          </div>
        </div>
        <div class="game-card gold-card" style="padding:22px 24px;">
          <div class="ds-head"><span class="ds-badge">流程已保留进度</span></div>
          <p class="panel-hint" style="margin-top:10px; line-height:1.7;">各维度方向已锁定并保存，但主策划起草骨架 v0 未成功：</p>
          <div style="margin:12px 0;">${renderHumanErrorBanner(err)}</div>
          <button class="primary-btn" id="btn-retry-draft">重新起草大纲 v0</button>
        </div>
      </div>
    `;
    const btn = $("btn-retry-draft");
    if (btn) {
      btn.onclick = async () => {
        btn.disabled = true;
        btn.textContent = "主策划正在重新起草…";
        playTone("deal");
        startLiveWait({ speaker_key: "lead_designer", speaker_name: "主策划", suit: "★" }, "正在重新起草完整方案大纲 v0…", { openDrawer: true });
        try {
          const data = await api("POST", `/api/projects/${encodeURIComponent(s.project_id)}/step2/retry-draft`, {});
          finishLiveWait();
          applySessionPayload(data, { autoFollowStage: false });
          if (data.session?.step2?.current_skeleton) {
            toast("大纲 v0 已起草完成", "ok");
          } else {
            toast("起草仍未成功，请查看最新错误信息", "err");
          }
        } catch (e) {
          finishLiveWait();
          btn.disabled = false;
          btn.textContent = "重新起草大纲 v0";
          toast(e.message, "err");
        }
      };
    }
  }

  function renderStep2(container) {
    const s = state.session;
    const s2 = s.step2;
    const skel = s2.current_skeleton;
    if (!skel) return renderStep2DraftRecovery(container);

    const allPropMap = Object.fromEntries(s2.submissions.flatMap((sub) => sub.proposals).map((p) => [p.proposal_id, p]));
    const decMap = Object.fromEntries((s2.pile_a_decisions || []).map((d) => [d.proposal_id, d]));
    const pendingA = s2.pile_a_proposals.filter((p) => !decMap[p.proposal_id]).length;
    const pendingB = s2.pile_b_conflicts.filter((c) => c.status !== "RESOLVED").length;
    const failedReviewers = s2.failed_reviewers || [];
    const reviewErrors = s2.review_errors || {};
    const isReviewIncomplete = failedReviewers.length > 0;
    const isFrozen = Boolean(s2.frozen_skeleton);
    const latestDiff = s2.diff_reviews.length ? s2.diff_reviews[s2.diff_reviews.length - 1] : null;
    const align = s.pitch_alignment || {};
    const alignStatus = align.status || "PENDING";
    const skelRoot = skel.root || {};
    const rawPitch = String(skelRoot.ten_sec_store_pitch || "").trim();
    const rawPromise = String(skelRoot.core_experience_promise || "").trim();
    const coreLoopPlain = stripLegacyMergeNote(humanizeText(skel.core_loop_overview || ""));
    const pitchFull = humanizeText(rawPitch || rawPromise || coreLoopPlain);
    const pitchShow = shortText(pitchFull, 240);
    const promiseFull = rawPromise && rawPromise !== rawPitch ? humanizeText(rawPromise) : "";
    const promiseShow = promiseFull ? shortText(promiseFull, 160) : "";
    const alignFeedbackPlain =
      alignStatus === "NEEDS_ADJUSTMENT" && align.feedback ? humanizeText(align.feedback) : "";
    const mergeIdleLabel =
      alignStatus === "NEEDS_ADJUSTMENT" ? "按以上决定与你的补充合稿 →" : "确认以上决定，合稿出新版 →";

    const pileACards = s2.pile_a_proposals.length
      ? s2.pile_a_proposals
          .map((p) => {
            const dec = decMap[p.proposal_id];
            const isHard = p.severity === "HARD_CONSTRAINT";
            const rSuit = ROLE_SUIT[p.reviewer_role] || "✦";
            const problemFull = humanizeText(p.failure_reason);
            const suggestFull = humanizeText(p.proposed_alternative);
            const problemShort = shortText(problemFull, 78);
            const suggestShort = shortText(suggestFull, 92);
            const chips = targetChips(p.target_tree_paths, 3);
            const hasMore = problemFull !== problemShort || suggestFull !== suggestShort;
            const decNote =
              dec && dec.lead_note === "采纳入改稿清单"
                ? "会写进下一版方案"
                : dec && dec.lead_note === "留存灵感池备忘"
                  ? "已放进以后备选"
                  : dec
                    ? humanizeText(dec.lead_note)
                    : "";
            const moreHtml = hasMore
              ? `
                <details class="opinion-more">
                  <summary>展开完整说明</summary>
                  <div class="opinion-more-body">
                    <div class="opinion-kicker">问题</div>
                    <div>${esc(problemFull)}</div>
                    ${suggestFull ? `<div class="opinion-kicker" style="margin-top:8px;">建议怎么改</div><div>${esc(suggestFull)}</div>` : ""}
                  </div>
                </details>
              `
              : "";
            return `
              <article class="game-card interactive opinion-card${dec ? " decided" : ""}">
                <div class="opinion-main">
                  <div class="opinion-head">
                    <span class="opinion-role">${rSuit} ${esc(ROLE_ZH[p.reviewer_role] || p.reviewer_role)}</span>
                    <span class="sev-pill ${isHard ? "hard" : "soft"}">${isHard ? "硬性红线 · 不能跳过" : "优化建议 · 可采纳可跳过"}</span>
                  </div>
                  ${chips ? `<div class="opinion-targets"><span class="opinion-targets-label">影响到</span>${chips}</div>` : ""}
                  <div class="opinion-block">
                    <div class="opinion-kicker">问题出在哪</div>
                    <div class="opinion-lead">${esc(problemShort)}</div>
                  </div>
                  <div class="opinion-block opinion-fix">
                    <div class="opinion-kicker">建议怎么改</div>
                    <div class="opinion-fix-text">${esc(suggestShort)}</div>
                  </div>
                  ${moreHtml}
                </div>
                <div class="opinion-actions">
                  ${
                    dec
                      ? `<span class="sev-pill ok">✓ ${esc(PILE_A_DECISION_ZH[dec.action] || dec.action)}</span>${
                          decNote ? `<span class="panel-hint" style="align-self:center;">${esc(decNote)}</span>` : ""
                        }`
                      : `
                        <input class="input" data-pa-note="${esc(p.proposal_id)}" placeholder="可选：给主策划的补充备注" style="flex:1; min-width:140px; padding:5px 9px; font-size:12px;" />
                        <button class="quiet-btn gold-outline" data-pa="${esc(p.proposal_id)}" data-act="ACCEPT" title="按这条建议修改下一版方案">采纳</button>
                        ${isHard ? "" : `<button class="quiet-btn" data-pa="${esc(p.proposal_id)}" data-act="REJECT_TO_BACKLOG" title="这一版不改，放进以后备选灵感">暂不采用</button>`}
                        <button class="quiet-btn" data-pa="${esc(p.proposal_id)}" data-act="ESCALATE_TO_PILE_B" title="拿不准，交给圆桌讨论或让我二选一">有争议，交大家讨论</button>
                      `
                  }
                </div>
              </article>
            `;
          })
          .join("")
      : `<div class="panel-hint">暂无待处理的单条建议。</div>`;

    const pileBDuels = s2.pile_b_conflicts.length
      ? s2.pile_b_conflicts
          .map((c) => {
            const sideProps = c.competing_proposals.map((id) => allPropMap[id]).filter(Boolean);
            const leftP = sideProps[0];
            const rightP = sideProps[1];
            const reasonFull = humanizeText(c.triage_reason);
            const reasonShort = shortText(reasonFull, 96);
            const reasonHtml = reasonFull
              ? `
                <div class="conflict-reason">
                  <div class="opinion-kicker">争议点</div>
                  <div class="opinion-lead">${esc(reasonShort)}</div>
                  ${moreDetailsHtml(reasonFull, reasonShort, "展开完整争议说明")}
                </div>
              `
              : "";

            const renderSide = (prop, tag, sideKey) => {
              const claimFull = humanizeText(prop.proposed_alternative);
              const claimShort = shortText(claimFull, 64);
              const problemFull = humanizeText(prop.failure_reason);
              const hasMore = problemFull !== claimShort || claimFull !== claimShort;
              const more = hasMore
                ? `
                  <details class="opinion-more">
                    <summary>看完整理由</summary>
                    <div class="opinion-more-body">
                      ${problemFull ? `<div class="opinion-kicker">担心的问题</div><div>${esc(problemFull)}</div>` : ""}
                      <div class="opinion-kicker" style="margin-top:8px;">主张怎么改</div>
                      <div>${esc(claimFull)}</div>
                    </div>
                  </details>
                `
                : "";
              const directBtn = sideKey
                ? `<button class="quiet-btn gold-outline btn-xs" style="margin-top:10px; align-self:flex-start;" data-pb-direct="${esc(c.conflict_id)}" data-pb-side="${sideKey}" title="不等待 AI，直接采用这一方主张作为定案">✓ 直接采用这一方</button>`
                : "";
              return `
                <div class="duel-side-card" style="display:flex; flex-direction:column;">
                  <div class="opinion-head">
                    <span class="opinion-role">${ROLE_SUIT[prop.reviewer_role] || ""} ${esc(ROLE_ZH[prop.reviewer_role] || prop.reviewer_role)}</span>
                    <span class="sev-pill soft">${esc(tag)}</span>
                  </div>
                  <div class="opinion-kicker">主张</div>
                  <div class="opinion-body">${esc(claimShort)}</div>
                  ${more}
                  ${c.status !== "RESOLVED" ? directBtn : ""}
                </div>
              `;
            };

            let arenaHtml = "";
            if (leftP && rightP) {
              arenaHtml = `
                <div class="duel-arena">
                  ${renderSide(leftP, "一方", "left")}
                  <div class="duel-vs">VS</div>
                  ${renderSide(rightP, "另一方", "right")}
                </div>
              `;
            } else if (leftP) {
              arenaHtml = `
                <div class="duel-arena">
                  ${renderSide(leftP, "提出方", "left")}
                  <div class="duel-vs">?</div>
                  <div class="duel-side-card">
                    <div class="opinion-head"><span class="opinion-role">★ 主策划</span><span class="sev-pill soft">拿不准</span></div>
                    <div class="opinion-body">这件事需要大家一起定，或者由你直接拍板。</div>
                  </div>
                </div>
              `;
            }

            let abHtml = "";
            if (c.status === "AWAITING_HUMAN_AB" && c.human_ab_options.length) {
              const optionDetailLines = c.human_ab_options
                .map((o) => {
                  const tradeoffFull = humanizeText(o.tradeoff);
                  const resultFull = humanizeText(o.resulting_decision);
                  return `方案 ${esc(o.option_id)}：${esc(tradeoffFull)}${resultFull ? `<br/>选后方案：${esc(resultFull)}` : ""}`;
                })
                .join("<br/><br/>");
              abHtml = `
                <div class="ab-card-pair">
                  ${c.human_ab_options
                    .map((o) => {
                      const tradeoffFull = humanizeText(o.tradeoff);
                      const tradeoffShort = shortText(tradeoffFull, 74);
                      return `
                        <button class="game-card interactive gold-card ab-play-card" data-ab-conf="${esc(c.conflict_id)}" data-ab-opt="${esc(o.option_id)}">
                          <span class="ribbon-tag">方案 ${esc(o.option_id)}</span>
                          <strong>${esc(stripOptionPrefix(o.label))}</strong>
                          <p><span class="ab-meta-label">选它要接受：</span>${esc(tradeoffShort)}</p>
                          <span class="ab-choice-cta">就选这个 →</span>
                        </button>
                      `;
                    })
                    .join("")}
                </div>
                <details class="opinion-more">
                  <summary>看两个方案选后会变成什么样</summary>
                  <div class="opinion-more-body">${optionDetailLines}</div>
                </details>
              `;
            }

            const decisionFull = humanizeText(c.final_decision);
            const decisionShort = shortText(decisionFull, 130);
            const resolvedMore = c.status === "RESOLVED" ? moreDetailsHtml(decisionFull, decisionShort, "展开完整决定") : "";
            const qPos = state.pileBQueue.findIndex((item) => item.conflict_id === c.conflict_id);
            const isBusy = state.pileBActiveId === c.conflict_id;
            const queueBadge = isBusy
              ? `<span class="sev-pill soft">处理中…</span>`
              : qPos >= 0
                ? `<span class="sev-pill soft">⏳ 排队中 (${qPos + 1})</span>`
                : "";
            return `
              <div class="game-card ${c.status !== "RESOLVED" ? "gold-card" : ""} duel-table">
                ${reasonHtml}
                ${arenaHtml}
                ${abHtml}
                <div class="duel-exits">
                  ${queueBadge}
                  ${
                    c.status === "RESOLVED"
                      ? `<span class="sev-pill ok">✓ ${esc(EXIT_ZH[c.exit_type] || "已解决")}</span><div class="opinion-body" style="flex:1; min-width:220px;">${esc(decisionShort)}</div>`
                      : c.status === "OPEN"
                        ? `
                          <div style="display:flex; gap:8px; flex-wrap:wrap; margin-left:auto; align-items:center;">
                            <button class="quiet-btn gold-outline" data-pb="${esc(c.conflict_id)}" data-exit="COMPROMISE_THIRD_WAY" ${isBusy || qPos >= 0 ? "disabled" : ""} title="让两边各退一步，合成一个新做法">折中处理</button>
                            <button class="quiet-btn" data-pb="${esc(c.conflict_id)}" data-exit="PILLAR_WEIGHT_RULING" ${isBusy || qPos >= 0 ? "disabled" : ""} title="按最优先的方向直接定，并记进决策记录">按核心方向拍板</button>
                            <button class="quiet-btn" data-pb="${esc(c.conflict_id)}" data-exit="HUMAN_AB_CHOICE" ${isBusy || qPos >= 0 ? "disabled" : ""} title="整理成两个带代价对比的选项，让你来选">让我二选一</button>
                          </div>
                        `
                        : `<span class="panel-hint" style="color:var(--gold);">点选上方「方案 A」或「方案 B」</span>`
                  }
                </div>
                <div style="display:flex; gap:8px; margin-top:8px; flex-wrap:wrap;">
                  <input class="input" data-pb-custom-input="${esc(c.conflict_id)}" placeholder="${c.status === "RESOLVED" ? "想改定案？直接写新的决定…" : "或自己直接写定案（免等 AI）…"}" style="flex:1; min-width:220px; padding:6px 10px; font-size:12px;" />
                  <button type="button" class="quiet-btn btn-xs" data-pb-custom-btn="${esc(c.conflict_id)}">${c.status === "RESOLVED" ? "重改定案" : "直接定案"}</button>
                </div>
                ${resolvedMore}
              </div>
            `;
          })
          .join("")
      : `<div class="panel-hint" style="text-align:center;">本轮没有跨部门观点分歧。</div>`;

    const subByRole = Object.fromEntries((s2.submissions || []).map((sub) => [sub.reviewer_role, sub]));
    const roundtableStripHtml = `
      <div class="roundtable-strip" aria-label="四位圆桌评委状态">
        ${REVIEWER_ROLES_ORDER.map((role) => {
          const isFailed = failedReviewers.includes(role);
          const sub = subByRole[role];
          const propCount = sub ? (sub.proposals || []).length : 0;
          const isPassed = Boolean(sub && sub.verdict === "PASS" && propCount === 0);
          const cls = isFailed ? "failed" : isPassed ? "passed" : propCount > 0 ? "has-props" : "";
          const statusText = isFailed
            ? "未完成"
            : isPassed
              ? "✓ 直接通过"
              : propCount > 0
                ? `${propCount} 条意见`
                : "待评审";
          return `
            <div class="rt-seat ${cls}" title="${esc(isFailed ? (reviewErrors[role] || "评审调用失败") : `${ROLE_ZH[role] || role}：${statusText}`)}">
              <span class="rt-seat-name">${ROLE_SUIT[role] || "✦"} ${esc(ROLE_ZH[role] || role)}</span>
              <span class="rt-seat-status">${esc(statusText)}</span>
            </div>
          `;
        }).join("")}
      </div>
    `;

    const pb = skel.pillar_brief;
    const pillarBriefHtml =
      pb && Array.isArray(pb.statements) && pb.statements.length
        ? `
          <details class="pillar-brief-box">
            <summary>
              <span>${PILLAR_SUIT[pb.pillar] || "✦"} 主导方向开局定调备忘 · ${esc(PILLAR_ZH[pb.pillar] || pb.pillar)}（${esc(ROLE_ZH[pb.author_role] || pb.author_role || "主策划")}）</span>
              <span class="panel-hint">${pb.statements.length} 条硬性方向原则 ▾</span>
            </summary>
            <ul class="pillar-brief-list">
              ${pb.statements.map((st) => `<li>${esc(humanizeText(st))}</li>`).join("")}
            </ul>
          </details>
        `
        : "";

    const humanAbRulingNote = latestDiff?.notes?._human_ab_ruling || "";
    const reviewerDiffNotes = latestDiff?.notes
      ? Object.entries(latestDiff.notes).filter(([k, v]) => k !== "_human_ab_ruling" && String(v || "").trim())
      : [];
    const verdictHtml = latestDiff
      ? `
        <div>
          <div class="verdict-strip">
            ${Object.entries(latestDiff.reviewer_verdicts || {})
              .map(([r, v]) => {
                const noteText = latestDiff.notes?.[r] ? humanizeText(latestDiff.notes[r]) : "";
                const vLabel =
                  v === "OK"
                    ? "确认通过"
                    : v === "HARD_CONSTRAINT_UNFIXED"
                      ? "硬性红线未解"
                      : "提出异议";
                return `<div class="seal-mini-card" title="${esc(noteText || vLabel)}"><span class="status-dot ${v === "OK" ? "ok" : "danger"}"></span><span>${ROLE_SUIT[r] || ""} ${ROLE_ZH[r] || r} · ${vLabel}</span></div>`;
              })
              .join("")}
          </div>
          ${humanAbRulingNote ? `<div class="ruling-banner" style="margin-top:10px;">✦ <b>导演拍板终局生效：</b>${esc(humanizeText(humanAbRulingNote))}</div>` : ""}
          ${
            reviewerDiffNotes.length
              ? `<div class="verdict-notes-box">${reviewerDiffNotes
                  .map(
                    ([r, n]) =>
                      `<div class="verdict-note-row"><strong>${ROLE_SUIT[r] || "✦"} ${esc(ROLE_ZH[r] || r)}</strong><span>${esc(shortText(humanizeText(n), 150))}</span></div>`
                  )
                  .join("")}</div>`
              : ""
          }
        </div>
      `
      : "";

    const sharedEntitiesHtml = (skelRoot.shared_entities || []).length
      ? `<div class="summary-sub"><div class="opinion-kicker">共享实体</div><div class="ds-chips">${skelRoot.shared_entities
          .map((e) => `<span class="draft-chip" title="${esc(humanizeText(e.role_summary || ""))}">${esc(e.name || e.entity_id)}</span>`)
          .join("")}</div></div>`
      : "";
    const globalConstraintBlocks = [
      formatGlobalConstraintsBlock("全局玩法规则", skelRoot.system_global_constraints),
      formatGlobalConstraintsBlock("全局叙事规则", skelRoot.narrative_global_constraints),
      formatGlobalConstraintsBlock("全局美术规则", skelRoot.art_global_constraints),
      formatGlobalConstraintsBlock("全局音频规则", skelRoot.audio_global_constraints),
    ]
      .filter(Boolean)
      .join("");
    const symbolRegistryDetailsHtml = formatSymbolRegistryHtml(skel.symbol_registry);

    const sysSummaryHtml = (skel.systems || [])
      .map((x) => `<span class="draft-chip">⬡ ${esc(x.title || x.sys_id)}${x.focus_tier === "ANCHOR" ? " ★" : ""}</span>`)
      .join("");
    const sceneSummaryHtml = (skel.world_regions || [])
      .flatMap((r) => r.leaves || [])
      .map((l) => `<span class="draft-chip">✦ ${esc(l.title || l.scene_id)}</span>`)
      .join("");

    container.innerHTML = `
      <div class="table-section">
        <div class="stage-bar">
          <div class="stage-bar-left">
            <h2>评审方案</h2>
            ${devHoursBadgeHtml(s)}
            <span class="stage-tag">${
              isFrozen
                ? "大纲已锁定"
                : isReviewIncomplete
                  ? `评审待补全：${failedReviewers.map((r) => ROLE_ZH[r] || r).join("、")} 未完成`
                  : `待处理：${pendingA} 条建议 · ${pendingB} 处分歧`
            }</span>
          </div>
          <div class="stage-bar-tools">
            <button class="quiet-btn gold-outline" id="btn-step2-replay">💬 复现圆桌讨论</button>
            <button class="quiet-btn" data-open-design-boards title="看当前方案的白板设计图">看白板设计图</button>
            <button class="quiet-btn" id="btn-view-tree">查看完整大纲</button>
            ${latestDiff ? `<button class="quiet-btn" id="btn-view-diff">修改记录</button>` : ""}
          </div>
        </div>

        <section class="game-card gold-card pitch-card">
          <div class="pitch-head">
            <div class="pitch-head-left">
              <span class="ds-badge">游戏速览 · 先对一下信息</span>
              <span class="panel-hint">方案 ${esc(skel.version || "v1")}</span>
            </div>
            <div class="pitch-head-right">
              <span class="panel-hint">${(skel.systems || []).length} 个核心系统 · ${(skel.world_regions || []).reduce((n, r) => n + (r.leaves?.length || 0), 0)} 个关键场景</span>
              <span class="sev-pill ${alignStatus === "CONFIRMED" ? "ok" : "soft"}">${
                alignStatus === "CONFIRMED" ? "✓ 信息已对齐" : alignStatus === "NEEDS_ADJUSTMENT" ? "已记下你的补充" : "待你核对"
              }</span>
            </div>
          </div>
          <p class="pitch-text">${esc(pitchShow)}</p>
          ${pitchFull !== pitchShow ? `<details class="opinion-more"><summary>展开完整简介</summary><div class="opinion-more-body">${esc(pitchFull)}</div></details>` : ""}
          ${coreLoopPlain ? `<div class="pitch-loop-hero"><div class="opinion-kicker" style="margin-bottom:4px; color:var(--gold-bright);">一局怎么玩 · 玩家流程体验</div><p style="margin:0; line-height:1.6; color:var(--text);">${esc(coreLoopPlain)}</p><div class="flow-strip"><span>① 开局上手</span><span>→</span><span>② 核心操作与即时反馈</span><span>→</span><span>③ 爽点 / 风险抉择</span><span>→</span><span>④ 结算与重开</span></div></div>` : ""}
          ${promiseShow ? `<p class="pitch-promise"><span class="pitch-promise-label">核心体验</span>${esc(promiseShow)}</p>` : ""}
          ${alignFeedbackPlain ? `<div class="pitch-feedback-note"><span class="pitch-feedback-label">你的补充</span>${esc(alignFeedbackPlain)}</div>` : ""}
          <div class="pitch-align-bar">
            <span class="pitch-align-question">${
              alignStatus === "CONFIRMED"
                ? "已确认：我们要做的就是这个游戏。"
                : alignStatus === "NEEDS_ADJUSTMENT"
                  ? "补充已记下，点击下方合稿按钮时会按你的说明调整。"
                  : "先对一下：这和你想做的游戏是一回事吗？"
            }</span>
            <div class="pitch-align-actions">
              ${alignStatus !== "CONFIRMED" ? `<button class="quiet-btn gold-outline" id="btn-align-confirm">✓ 对，就是这个</button>` : ""}
              ${
                !isFrozen
                  ? `<button class="quiet-btn" id="btn-align-feedback">${alignStatus === "NEEDS_ADJUSTMENT" ? "修改补充" : "有出入，我要补充"}</button>`
                  : alignStatus === "CONFIRMED"
                    ? ""
                    : `<span class="panel-hint">方案已锁定；如需大改，可在定稿页使用「局部修改出新版」</span>`
              }
              ${!isFrozen && alignStatus !== "PENDING" ? `<button class="ghost-btn btn-xs" id="btn-align-reset" title="清除核对状态，重新核对游戏速览">重置核对</button>` : ""}
            </div>
          </div>
          <details class="summary-details">
            <summary>展开方案细节（核心循环 · ${(skel.systems || []).length} 个系统 · ${(skel.world_regions || []).reduce((n, r) => n + (r.leaves?.length || 0), 0)} 个场景 · 符号表与全局约束）</summary>
            <div class="summary-details-body">
              ${skelRoot.commercial_positioning ? `<div class="summary-sub"><div class="opinion-kicker">商业定位</div><p class="ds-loop">${esc(humanizeText(skelRoot.commercial_positioning))}</p></div>` : ""}
              ${coreLoopPlain ? `<div class="summary-sub"><div class="opinion-kicker">核心循环</div><p class="ds-loop">${esc(coreLoopPlain)}</p></div>` : ""}
              <div class="summary-sub">
                <div class="opinion-kicker">方案包含</div>
                <div class="ds-groups">
                  ${sysSummaryHtml ? `<div class="ds-row"><span class="ds-label">核心系统</span><div class="ds-chips">${sysSummaryHtml}</div></div>` : ""}
                  ${sceneSummaryHtml ? `<div class="ds-row"><span class="ds-label">关键场景</span><div class="ds-chips">${sceneSummaryHtml}</div></div>` : ""}
                </div>
              </div>
              ${sharedEntitiesHtml}
              ${globalConstraintBlocks ? `<div class="summary-sub">${globalConstraintBlocks}</div>` : ""}
              ${symbolRegistryDetailsHtml ? `<div class="summary-sub">${symbolRegistryDetailsHtml}</div>` : ""}
            </div>
          </details>
        </section>

        ${openNotesRibbonHtml(s, "下一次合稿时会优先落实你的补充想法")}
        ${pillarBriefHtml}
        ${roundtableStripHtml}

        ${
          isReviewIncomplete
            ? `
              <section class="game-card gold-card" style="padding:18px 20px;">
                <div class="ds-head">
                  <span class="ds-badge">评审未完成 · ${failedReviewers.length} 位</span>
                  <span class="panel-hint">骨架 v0 与其余评审意见已保存，可单独重试未完成的评审员</span>
                </div>
                <div style="display:flex; flex-direction:column; gap:12px; margin-top:14px;">
                  ${failedReviewers
                    .map(
                      (r) => `
                        <div style="display:flex; gap:12px; align-items:flex-start; flex-wrap:wrap;">
                          <div style="flex:1; min-width:240px;">
                            <strong>${ROLE_SUIT[r] || "✦"} ${esc(ROLE_ZH[r] || r)}</strong>
                            <div class="panel-hint" style="margin-top:4px; word-break:break-word;">${esc(formatHumanErrorText(reviewErrors[r] || "模型评审调用失败或超时"))}</div>
                          </div>
                          <button class="quiet-btn gold-outline" data-retry-review="${esc(r)}">重试该评审员</button>
                        </div>
                      `
                    )
                    .join("")}
                </div>
              </section>
            `
            : ""
        }
        ${s2.last_error ? `<div style="margin-top:12px;">${renderHumanErrorBanner(s2.last_error, "最近一次流程错误")}</div>` : ""}

        <div>
          <div class="section-label-row">
            <h3>修改建议</h3>
            <span class="panel-hint">采纳＝下一版按这条改 · 暂不采用＝留作以后备选 · 有争议＝交大家讨论</span>
          </div>
          <div class="opinion-spread">${pileACards}</div>
        </div>

        <div>
          <div class="section-label-row">
            <h3>观点分歧</h3>
            <span class="panel-hint">两边意见打架时，由圆桌或你来定一个方向</span>
          </div>
          ${pileBDuels}
        </div>

        ${verdictHtml}

        <footer class="fusion-footer">
          ${
            isFrozen
              ? `<button class="primary-btn" id="btn-goto-step3">展开详细设计 →</button>`
              : `<button class="primary-btn" id="btn-merge-diff" ${pendingA || pendingB || isReviewIncomplete ? "disabled" : ""}>${
                  isReviewIncomplete ? "请先补齐未完成的评审" : mergeIdleLabel
                }</button>`
          }
        </footer>
      </div>
    `;

    attachCardGlint(container);
    $("btn-step2-replay").onclick = () => replayDiscussion();
    $("btn-view-tree").onclick = () => openArchiveDrawer("tree");

    const alignConfirmBtn = $("btn-align-confirm");
    if (alignConfirmBtn) {
      alignConfirmBtn.onclick = async () => {
        alignConfirmBtn.disabled = true;
        playTone("pick");
        try {
          const data = await api("POST", `/api/projects/${encodeURIComponent(s.project_id)}/alignment`, {
            action: "confirm",
          });
          applySessionPayload(data, { autoFollowStage: false });
          toast("已记录：游戏速览与你的想法一致", "ok");
        } catch (err) {
          alignConfirmBtn.disabled = false;
          toast(err.message, "err");
        }
      };
    }
    const alignFeedbackBtn = $("btn-align-feedback");
    if (alignFeedbackBtn) {
      alignFeedbackBtn.onclick = () => {
        const existing = state.session?.pitch_alignment?.feedback || "";
        openModal(
          "哪里和你想的不一样？",
          "写下正确的理解或要改的地方；下一次合稿时主策划会优先按你的说明调整，并更新游戏速览。",
          `
            <div class="kv-card" style="border-color:var(--gold-border-soft)">
              <div class="k">现在的游戏速览</div>
              <div class="v">${esc(pitchShow)}</div>
            </div>
            <textarea id="align-feedback-input" class="input" rows="5" style="width:100%; min-height:120px; resize:vertical;" placeholder="例如：我想要的是偏潜行绕行的体验，而不是正面硬拼；主角其实是一个……">${esc(existing)}</textarea>
            <div class="form-footer">
              <span class="panel-hint">补充会保存在项目里，并随下一次合稿写入方案；合稿后请再核对一次新的游戏速览。</span>
              <button class="primary-btn" id="btn-submit-align-feedback">保存补充 →</button>
            </div>
          `
        );
        const submitBtn = $("btn-submit-align-feedback");
        if (submitBtn) {
          submitBtn.onclick = async () => {
            const input = $("align-feedback-input");
            const feedback = input ? input.value.trim() : "";
            if (!feedback) {
              toast("先写下哪里和你想的不一样吧", "err");
              return;
            }
            submitBtn.disabled = true;
            try {
              const data = await api("POST", `/api/projects/${encodeURIComponent(s.project_id)}/alignment`, {
                action: "feedback",
                feedback,
              });
              closeModal();
              applySessionPayload(data, { autoFollowStage: false });
              toast("已记下你的补充，合稿时会按此调整", "ok");
            } catch (err) {
              submitBtn.disabled = false;
              toast(err.message, "err");
            }
          };
        }
      };
    }

    const alignResetBtn = $("btn-align-reset");
    if (alignResetBtn) {
      alignResetBtn.onclick = async () => {
        alignResetBtn.disabled = true;
        playTone("pick");
        try {
          const data = await api("POST", `/api/projects/${encodeURIComponent(s.project_id)}/alignment`, {
            action: "reset",
          });
          applySessionPayload(data, { autoFollowStage: false });
          toast("已重置游戏速览核对状态", "ok");
        } catch (err) {
          alignResetBtn.disabled = false;
          toast(err.message, "err");
        }
      };
    }

    const diffBtn = $("btn-view-diff");
    if (diffBtn && latestDiff) {
      diffBtn.onclick = () => {
        const diffChanges = latestDiff.changes || [];
        const affectedPaths = Array.from(new Set(diffChanges.flatMap((c) => c.target_tree_paths || [])));
        const changeLines = diffChanges.length
          ? diffChanges.map((c) => `• ${esc(shortText(humanizeText(c.summary), 160))}`).join("<br/>")
          : "这一版没有改动内容";
        const blastList = latestDiff.blast_radius_summary || [];
        const blastHtml = blastList.length
          ? `<div class="kv-card"><div class="k">影响范围核对（Blast Radius）</div><div class="v">${blastList.map((b) => `• ${esc(humanizeText(b))}`).join("<br/>")}</div></div>`
          : "";
        const notesObj = latestDiff.notes || {};
        const abRuling = notesObj._human_ab_ruling || "";
        const roleNotesHtml = Object.entries(notesObj)
          .filter(([k, v]) => k !== "_human_ab_ruling" && String(v || "").trim())
          .map(([r, n]) => `• <b>${esc(ROLE_ZH[r] || r)}</b>：${esc(humanizeText(n))}`)
          .join("<br/>");
        openModal(
          "上次合稿改了什么",
          `从 ${latestDiff.from_version} 更新到 ${latestDiff.to_version} · 共 ${s2.diff_reviews.length} 轮合稿复核`,
          `
            ${abRuling ? `<div class="ruling-banner" style="margin-bottom:10px;">✦ <b>导演拍板终局裁决：</b>${esc(humanizeText(abRuling))}</div>` : ""}
            <div class="kv-card"><div class="k">这次采纳 / 定下了什么</div><div class="v">${changeLines}</div></div>
            ${
              affectedPaths.length
                ? `<div class="kv-card"><div class="k">涉及的设计</div><div class="v"><div class="ds-chips">${targetChips(affectedPaths, 12)}</div></div></div>`
                : ""
            }
            ${blastHtml}
            ${roleNotesHtml ? `<div class="kv-card"><div class="k">各评委复核意见</div><div class="v">${roleNotesHtml}</div></div>` : ""}
            <div class="panel-hint">如果评委复核后还有异议，可以在本页继续调整后再次合稿。</div>
          `
        );
      };
    }

    container.querySelectorAll("[data-retry-review]").forEach((btn) => {
      btn.onclick = async () => {
        const role = btn.dataset.retryReview;
        btn.disabled = true;
        btn.textContent = "正在重试评审…";
        playTone("fuse");
        startLiveWait(
          { speaker_key: `reviewer:${role}`, speaker_name: ROLE_ZH[role] || role, suit: ROLE_SUIT[role] || "✦" },
          "正在重新发起该评审员的独立盲审…",
          { openDrawer: true }
        );
        try {
          const data = await api("POST", `/api/projects/${encodeURIComponent(s.project_id)}/step2/retry-review`, { reviewer_role: role });
          finishLiveWait();
          applySessionPayload(data, { autoFollowStage: false });
          const stillFailed = (data.session?.step2?.failed_reviewers || []).includes(role);
          if (stillFailed) {
            toast(`「${ROLE_ZH[role] || role}」仍未完成，请查看错误信息后再次重试`, "err");
          } else {
            toast(`「${ROLE_ZH[role] || role}」评审已补齐`, "ok");
          }
        } catch (err) {
          finishLiveWait();
          btn.disabled = false;
          btn.textContent = "重试该评审员";
          toast(err.message, "err");
        }
      };
    });

    container.querySelectorAll("[data-pa]").forEach((btn) => {
      btn.onclick = async () => {
        playTone("pick");
        const noteEl = btn.closest(".opinion-actions")?.querySelector("[data-pa-note]");
        const leadNote = noteEl ? noteEl.value.trim() : "";
        try {
          const data = await api("POST", `/api/projects/${encodeURIComponent(s.project_id)}/step2/pile-a`, {
            proposal_id: btn.dataset.pa,
            action: btn.dataset.act,
            ...(leadNote ? { lead_note: leadNote } : {}),
          });
          applySessionPayload(data, { autoFollowStage: false });
        } catch (err) {
          toast(err.message, "err");
        }
      };
    });

    const enqueuePileB = (payload, okMsg = "") => {
      const cid = payload.conflict_id;
      if (state.pileBActiveId === cid || state.pileBQueue.some((x) => x.payload.conflict_id === cid)) {
        toast("这条分歧已在排队处理中，请稍候", "");
        return;
      }
      state.pileBQueue.push({ conflict_id: cid, payload, okMsg, project_id: s.project_id });
      renderAll();
      void drainPileBQueue();
    };

    const drainPileBQueue = async () => {
      if (state.pileBRunning) return;
      state.pileBRunning = true;
      try {
        while (state.pileBQueue.length) {
          const item = state.pileBQueue.shift();
          state.pileBActiveId = item.conflict_id;
          renderAll();
          try {
            const data = await api(
              "POST",
              `/api/projects/${encodeURIComponent(item.project_id)}/step2/pile-b`,
              item.payload
            );
            applySessionPayload(data, { autoFollowStage: false });
            if (item.okMsg) toast(item.okMsg, "ok");
          } catch (err) {
            toast(err.message, "err");
          } finally {
            state.pileBActiveId = "";
          }
        }
      } finally {
        state.pileBRunning = false;
        renderAll();
      }
    };

    container.querySelectorAll("[data-pb]").forEach((btn) => {
      btn.onclick = () => {
        playTone("fuse");
        enqueuePileB({ conflict_id: btn.dataset.pb, preferred_exit: btn.dataset.exit }, "已处理该处分歧");
      };
    });

    container.querySelectorAll("[data-pb-direct]").forEach((btn) => {
      btn.onclick = () => {
        playTone("stamp");
        enqueuePileB(
          { conflict_id: btn.dataset.pbDirect, direct_side: btn.dataset.pbSide },
          "已直接采用该方主张"
        );
      };
    });

    container.querySelectorAll("[data-pb-custom-btn]").forEach((btn) => {
      btn.onclick = () => {
        const cid = btn.dataset.pbCustomBtn;
        const inp = container.querySelector(`[data-pb-custom-input="${cid}"]`);
        const text = (inp?.value || "").trim();
        if (!text) {
          toast("请先输入你的定案内容", "err");
          return;
        }
        playTone("stamp");
        enqueuePileB({ conflict_id: cid, custom_decision: text }, "已保存你的定案");
      };
    });

    container.querySelectorAll("[data-ab-conf]").forEach((btn) => {
      btn.onclick = () => {
        playTone("stamp");
        enqueuePileB(
          { conflict_id: btn.dataset.abConf, human_choice: btn.dataset.abOpt },
          `已选定方案 ${btn.dataset.abOpt}`
        );
      };
    });

    const mergeBtn = $("btn-merge-diff");
    if (mergeBtn) {
      mergeBtn.onclick = async () => {
        mergeBtn.disabled = true;
        mergeBtn.textContent = "正在合稿并由评委复核…";
        playTone("fuse");
        startLiveWait({ speaker_key: "lead_designer", speaker_name: "主策划", suit: "★" }, "正在合并修改决定并提交评委复核…", { openDrawer: true });
        try {
          const data = await api("POST", `/api/projects/${encodeURIComponent(s.project_id)}/step2/merge`, {});
          finishLiveWait();
          applySessionPayload(data, { autoFollowStage: false });
          const frozenNow = Boolean(data.session?.step2?.frozen_skeleton);
          if (frozenNow) {
            toast("各评审已确认无异议，大纲已锁定", "ok");
          } else {
            toast("已产出新版方案，但还有评委提出异议，请先查看下方复核结果", "err");
          }
        } catch (err) {
          finishLiveWait();
          mergeBtn.disabled = false;
          mergeBtn.textContent = mergeIdleLabel;
          toast(err.message, "err");
        }
      };
    }

    const goto3 = $("btn-goto-step3");
    if (goto3) {
      goto3.onclick = () => {
        state.viewStep = "step3";
        renderAll();
      };
    }
  }

  /* ---------------- 具体要求清单（四张纯需求表） ---------------- */
  const REQ_DISCIPLINES = ["system", "narrative", "art", "audio"];
  const REQ_UI_KEYWORDS = ["UI", "界面", "HUD", "覆盖层", "读条", "批注", "版式", "铭牌", "简报", "字幕", "对白", "按钮", "图标", "顶栏", "弹窗", "图文", "战法卷轴"];
  const REQ_PRIORITY_ZH = { P0: "必做", P1: "重要", P2: "可选" };

  function requirementTotalCount(session) {
    const rr = session?.step3?.reduced_requirements || {};
    return REQ_DISCIPLINES.reduce((n, d) => n + (((rr[d] || {}).stage_deliverables || []).length), 0);
  }

  function collectRequirementItems(session) {
    const rr = session?.step3?.reduced_requirements || {};
    const items = [];
    REQ_DISCIPLINES.forEach((disc) => {
      const tbl = rr[disc] || {};
      const discItems = Array.isArray(tbl.stage_deliverables) ? tbl.stage_deliverables : [];
      discItems.forEach((it, idx) => {
        const specFull = humanizeText(it.deliverable_spec || "");
        const inputs = (it.inputs || []).map((x) => humanizeText(x));
        const rules = (it.business_rules || []).map((x) => humanizeText(x));
        const edge = (it.edge_cases || []).map((x) => humanizeText(x));
        const acceptanceRaw = Array.isArray(it.acceptance_criteria) ? it.acceptance_criteria.filter((x) => String(x || "").trim()) : [];
        const acceptanceParsed = acceptanceRaw.map(parseAcceptanceCriterion);
        const acceptance = acceptanceParsed.map((p) => p.bodyPlain || p.bodyRaw);
        const title = humanizeText(it.title || it.req_id || "未命名要求");
        const rId = String(it.req_id || "");
        const treePath = String(it.tree_path || "");
        const gddRef = String(it.linked_gdd_ref || "");
        const searchBlob = [title, rId, DISC_ZH[disc], specFull, ...inputs, ...rules, ...edge, ...acceptance, ...acceptanceRaw]
          .join(" ")
          .toLowerCase();
        const uiRelated = REQ_UI_KEYWORDS.some((k) =>
          k === "UI" || k === "HUD"
            ? new RegExp(`(^|[^a-z])${k.toLowerCase()}([^a-z]|$)`, "i").test(searchBlob)
            : searchBlob.includes(k.toLowerCase())
        );
        const isCopywriting = rId.startsWith("NAR-COPY-");
        const hasTarget = acceptanceParsed.some((p) => p.strength === "TARGET");
        const hasHard = acceptanceParsed.some((p) => p.strength === "HARD");
        const hasAdvisory = acceptanceParsed.some((p) => p.strength === "ADVISORY");
        const leadFull = specFull || rules.join("；") || inputs.join("；") || acceptance[0] || "";
        items.push({
          key: `${disc}:${rId || idx}`,
          disc,
          discLabel: DISC_ZH[disc] || disc,
          discSuit: DISC_SUIT[disc] || "",
          reqId: rId,
          title,
          priority: it.priority || "",
          sizeHint: it.size_hint || "",
          linkedGddRef: gddRef,
          treePath,
          specFull,
          inputs,
          rules,
          edge,
          acceptance,
          acceptanceRaw,
          acceptanceParsed,
          isCopywriting,
          hasTarget,
          hasHard,
          hasAdvisory,
          leadShort: shortText(leadFull, 160),
          searchBlob,
          uiRelated,
        });
      });
    });
    return items;
  }

  function requirementScopeLabels(item) {
    const targets = readerTargets();
    const labels = [];
    const addFromToken = (token) => {
      const p = String(token || "").trim();
      if (!p) return;
      if (p === "Root") {
        labels.push("整体方案");
        return;
      }
      if (targets[p]) {
        labels.push(`${targets[p].kind} · ${targets[p].name}`);
        return;
      }
      const m = p.match(/\b(?:SYS-\d+|GDD-M\d+|SCN-\d{2}-\d{2}|RGN-\d+)\b/);
      if (m && targets[m[0]]) labels.push(`${targets[m[0]].kind} · ${targets[m[0]].name}`);
    };
    addFromToken(item.treePath);
    addFromToken(item.linkedGddRef);
    return Array.from(new Set(labels)).slice(0, 2);
  }

  function requirementDetailHtml(item) {
    const parts = [];
    if (item.specFull) {
      parts.push(`<div class="req-section"><div class="opinion-kicker">要求内容</div><div class="req-longtext">${esc(item.specFull)}</div></div>`);
    }
    if (item.inputs.length) {
      parts.push(`<div class="req-section"><div class="opinion-kicker">玩家输入</div><ul>${item.inputs.map((x) => `<li>${esc(x)}</li>`).join("")}</ul></div>`);
    }
    if (item.rules.length) {
      parts.push(`<div class="req-section"><div class="opinion-kicker">规则条目</div><ul>${item.rules.map((x) => `<li>${esc(x)}</li>`).join("")}</ul></div>`);
    }
    if (item.edge.length) {
      parts.push(`<div class="req-section"><div class="opinion-kicker">边界情况</div><ul>${item.edge.map((x) => `<li>${esc(x)}</li>`).join("")}</ul></div>`);
    }
    if (item.acceptanceRaw && item.acceptanceRaw.length) {
      parts.push(`<div class="req-section"><div class="opinion-kicker">验收标准与强度分级</div>${renderAcceptanceCriteriaList(item.acceptanceRaw)}</div>`);
    }
    return parts.join("");
  }

  function requirementCardHtml(item) {
    const scopeChips = requirementScopeLabels(item)
      .map((x) => `<span class="opinion-target-chip">${esc(x)}</span>`)
      .join("");
    const prioText = REQ_PRIORITY_ZH[item.priority] || item.priority;
    const prio = prioText
      ? `<span class="req-prio" title="优先级 ${esc(item.priority)}">${esc(prioText)}</span>`
      : "";
    const targetCount = (item.acceptanceParsed || []).filter((p) => p.strength === "TARGET").length;
    const lead = item.leadShort || "这条要求没有文字说明，展开后可查看验收标准。";
    const detailBody = requirementDetailHtml(item);
    const hasDetail = Boolean(
      detailBody &&
        (item.specFull !== item.leadShort || item.inputs.length || item.rules.length || item.edge.length || item.acceptanceRaw.length)
    );
    return `
      <article class="game-card req-card">
        <div class="req-card-head">
          <div class="req-badges">
            <span class="req-disc-badge disc-${item.disc}">${item.discSuit} ${esc(item.discLabel)}</span>
            ${item.isCopywriting ? `<span class="ac-badge target">文案定稿</span>` : ""}
            ${targetCount ? `<span class="ac-badge target" title="包含可量化、预授权区间内可调目标">可调目标 ×${targetCount}</span>` : ""}
            ${item.uiRelated ? `<span class="req-ui-tag">UI / 可读性</span>` : ""}
            ${prio}
            ${item.reqId ? `<span class="ac-id-code">${esc(item.reqId)}</span>` : ""}
          </div>
          <h4>${esc(item.title)}</h4>
        </div>
        ${scopeChips ? `<div class="req-scope">${scopeChips}</div>` : ""}
        <p class="req-lead">${esc(lead)}</p>
        ${
          hasDetail
            ? `<details class="opinion-more"><summary>展开完整要求${item.acceptanceRaw.length ? `与 ${item.acceptanceRaw.length} 条验收标准` : ""}</summary><div class="opinion-more-body req-detail-body">${detailBody}</div></details>`
            : ""
        }
      </article>
    `;
  }

  function openRequirementsModal(initialFilter = "all") {
    const items = collectRequirementItems(state.session);
    if (!items.length) {
      toast("详细设计还没生成，暂时没有具体要求可看", "");
      return;
    }
    const counts = {
      all: items.length,
      ui: items.filter((i) => i.uiRelated).length,
      copy: items.filter((i) => i.isCopywriting).length,
      target: items.filter((i) => i.hasTarget).length,
      advisory: items.filter((i) => i.hasAdvisory).length,
    };
    REQ_DISCIPLINES.forEach((d) => {
      counts[d] = items.filter((i) => i.disc === d).length;
    });
    const acTotals = items.reduce(
      (acc, it) => {
        (it.acceptanceParsed || []).forEach((p) => {
          if (p.strength === "TARGET") acc.target += 1;
          else if (p.strength === "ADVISORY") acc.advisory += 1;
          else acc.hard += 1;
        });
        return acc;
      },
      { hard: 0, target: 0, advisory: 0 }
    );
    let activeFilter = initialFilter;
    let query = "";
    const chips = [
      { key: "all", label: `全部 ${counts.all}` },
      ...REQ_DISCIPLINES.map((d) => ({ key: d, label: `${DISC_ZH[d]} ${counts[d]}` })),
      ...(counts.copy ? [{ key: "copy", label: `文案与对白 ${counts.copy}` }] : []),
      { key: "ui", label: `UI / 可读性 ${counts.ui}` },
      ...(counts.target ? [{ key: "target", label: `含可调目标 ${counts.target}` }] : []),
      ...(counts.advisory ? [{ key: "advisory", label: `含打磨建议 ${counts.advisory}` }] : []),
    ];
    const echoFor = (disc) => {
      const tbl = state.session?.step3?.reduced_requirements?.[disc] || {};
      const echo = tbl.understanding_echo || {};
      if (!echo.summary) return "";
      const anti = Array.isArray(echo.anti_examples) ? echo.anti_examples : [];
      return `
        <div class="req-echo-note">
          <div class="opinion-kicker">${esc(DISC_ZH[disc] || disc)}对方案的理解</div>
          <div class="req-echo-text">${esc(humanizeText(echo.summary))}</div>
          ${
            anti.length
              ? `<details class="opinion-more"><summary>不要做成什么样</summary><div class="opinion-more-body">${anti
                  .map((x) => `• ${esc(humanizeText(x))}`)
                  .join("<br/>")}</div></details>`
              : ""
          }
        </div>
      `;
    };
    openModal(
      "具体要求清单",
      `四张纯需求表 · 共 ${items.length} 条；验收意图已按硬底线 / 可调目标 / 打磨建议分层标注。`,
      `
        <div class="ac-summary-strip">
          <span class="ac-badge hard">硬底线 HARD · ${acTotals.hard}</span>
          <span class="ac-badge target">可调目标 TARGET · ${acTotals.target}</span>
          <span class="ac-badge advisory">打磨建议 ADVISORY · ${acTotals.advisory}</span>
        </div>
        <div class="req-toolbar">
          <div class="req-filter-chips" id="req-filter-chips">
            ${chips
              .map(
                (c) =>
                  `<button type="button" class="req-chip${c.key === activeFilter ? " active" : ""}" data-req-filter="${c.key}">${esc(c.label)}</button>`
              )
              .join("")}
          </div>
          <input id="req-search" class="input" placeholder="搜关键词，例如：前摇读条、朱红、对白、结算、TARGET……" autocomplete="off" />
        </div>
        <div id="req-echo-slot"></div>
        <div class="panel-hint" id="req-count"></div>
        <div id="req-list" class="req-list"></div>
      `,
      { wide: true }
    );
    const listEl = $("req-list");
    const countEl = $("req-count");
    const echoSlot = $("req-echo-slot");
    const draw = () => {
      const queries = query
        .trim()
        .toLowerCase()
        .split(/\s+/)
        .filter(Boolean);
      const filtered = items.filter((it) => {
        if (activeFilter === "ui" && !it.uiRelated) return false;
        else if (activeFilter === "copy" && !it.isCopywriting) return false;
        else if (activeFilter === "target" && !it.hasTarget) return false;
        else if (activeFilter === "advisory" && !it.hasAdvisory) return false;
        else if (REQ_DISCIPLINES.includes(activeFilter) && it.disc !== activeFilter) return false;
        if (queries.length && !queries.every((q) => it.searchBlob.includes(q))) return false;
        return true;
      });
      if (echoSlot) {
        echoSlot.innerHTML = REQ_DISCIPLINES.includes(activeFilter) ? echoFor(activeFilter) : "";
      }
      if (countEl) {
        const filterNote =
          activeFilter === "ui"
            ? " · 只保留界面、读条、批注、对白与提示文案相关要求"
            : activeFilter === "copy"
              ? " · 仅显示角色名册、场景旁白、角色对白与界面文案"
              : activeFilter === "target"
                ? " · 仅显示含 L1 预授权可调数值目标（TARGET）的要求"
                : activeFilter === "advisory"
                  ? " · 仅显示含可裁剪打磨建议（ADVISORY）的要求"
                  : "";
        countEl.textContent = `当前显示 ${filtered.length} / ${items.length} 条${filterNote}`;
      }
      if (listEl) {
        listEl.innerHTML = filtered.length
          ? filtered.map(requirementCardHtml).join("")
          : `<div class="panel-hint" style="text-align:center; padding:22px 0;">没有找到符合条件的要求，换个关键词试试。</div>`;
      }
    };
    const chipsEl = $("req-filter-chips");
    if (chipsEl) {
      chipsEl.querySelectorAll("[data-req-filter]").forEach((btn) => {
        btn.onclick = () => {
          activeFilter = btn.dataset.reqFilter;
          chipsEl.querySelectorAll("[data-req-filter]").forEach((x) => x.classList.toggle("active", x === btn));
          draw();
        };
      });
    }
    const searchEl = $("req-search");
    if (searchEl) {
      searchEl.oninput = () => {
        query = searchEl.value || "";
        draw();
      };
    }
    draw();
  }

  /* ---------------- 文案与角色名册专用弹层（NAR-COPY-GUIDE + NAR-COPY-*） ---------------- */
  function openCopywritingModal() {
    const pack = collectCopywritingPack(state.session);
    if (!pack.totalCount) {
      toast("当前方案尚未生成玩家可见文案包（完成详细设计后自动产出）", "");
      return;
    }
    const guideHtml = pack.guide
      ? `
        <div class="copy-guide-card">
          <div class="opinion-kicker">整体文案基调（${esc(pack.guide.item?.req_id || "NAR-COPY-GUIDE")}）</div>
          <div class="copy-guide-text">${esc(pack.guide.styleGuide || "短促、克制、有画面感的中文，口吻统一。")}</div>
          ${pack.guide.usageNote ? `<div class="panel-hint" style="margin-top:6px;">${esc(pack.guide.usageNote)}</div>` : ""}
        </div>
        ${
          pack.guide.characters.length
            ? `
              <div class="opinion-kicker" style="margin-bottom:8px;">全局角色名册（${pack.guide.characters.length} 位）</div>
              <div class="copy-char-grid">
                ${pack.guide.characters
                  .map(
                    (c) => `
                      <div class="copy-char-card">
                        <div class="copy-char-head">
                          <strong>${esc(c.name)}</strong>
                          <span class="copy-char-role">${esc(c.role)}</span>
                        </div>
                        <div class="copy-char-voice">${esc(c.voice || "口吻与全局基调一致")}</div>
                      </div>`
                  )
                  .join("")}
              </div>
            `
            : ""
        }
      `
      : "";

    const scenesHtml = pack.scenes.length
      ? `
        <div class="opinion-kicker" style="margin-bottom:8px;">逐场景玩家可见台词与界面文案（${pack.scenes.length} 个场景）</div>
        <div class="copy-scene-list">
          ${pack.scenes
            .map(
              (sc) => `
                <article class="copy-scene-card">
                  <div class="copy-scene-head">
                    <h4>✦ ${esc(sc.heading || sc.title)}</h4>
                    <span class="ac-id-code">${esc(sc.req_id)}</span>
                  </div>
                  ${sc.narration ? `<div class="copy-narration"><span class="opinion-kicker" style="display:block; margin-bottom:3px;">开场简报 / 旁白</span>${esc(sc.narration)}</div>` : ""}
                  ${
                    sc.dialogue.length
                      ? `
                        <div>
                          <div class="opinion-kicker" style="margin-bottom:5px;">角色对白（${sc.dialogue.length} 句）</div>
                          <div class="copy-dialogue-list">
                            ${sc.dialogue
                              .map(
                                (d) =>
                                  `<div class="copy-dialogue-line"><span class="copy-speaker">${esc(d.speaker)}</span><span>「${esc(d.line)}」</span></div>`
                              )
                              .join("")}
                          </div>
                        </div>
                      `
                      : `<div class="panel-hint">本场以旁白与界面文案承担表达，不设长对白。</div>`
                  }
                  ${
                    sc.uiCopy.length
                      ? `
                        <div>
                          <div class="opinion-kicker" style="margin-bottom:5px;">界面与提示文案（${sc.uiCopy.length} 处）</div>
                          <div class="copy-ui-grid">
                            ${sc.uiCopy
                              .map(
                                (u) =>
                                  `<div class="copy-ui-item"><span class="copy-ui-where">${esc(u.where)}</span><span class="copy-ui-text">${esc(u.text)}</span></div>`
                              )
                              .join("")}
                          </div>
                        </div>
                      `
                      : ""
                  }
                  ${sc.toneHint ? `<div class="panel-hint">口吻提示：${esc(sc.toneHint)}</div>` : ""}
                  ${
                    sc.acceptance_criteria.length
                      ? `<details class="opinion-more"><summary>查看本场文案验收标准（${sc.acceptance_criteria.length} 条）</summary><div class="opinion-more-body">${renderAcceptanceCriteriaList(sc.acceptance_criteria)}</div></details>`
                      : ""
                  }
                </article>`
            )
            .join("")}
        </div>
      `
      : "";

    openModal(
      "文案与角色名册",
      `玩家进入游戏后会直接看到的中文台词、角色名与界面文字（共 ${pack.guide?.characters.length || 0} 位角色 · ${pack.scenes.length} 个场景）`,
      `${guideHtml}${scenesHtml}`,
      { wide: true }
    );
  }

  /* ---------------- Step 3 · 展开设计 ---------------- */
  function stopStep3ProgressPoll() {
    if (state.step3PollTimer) {
      clearTimeout(state.step3PollTimer);
      state.step3PollTimer = null;
    }
    state.step3PollProjectId = null;
  }

  function shortStep3Model(raw) {
    const s = String(raw || "").trim();
    if (!s) return "备用模型";
    return s.includes("/") ? s.split("/").pop() : s;
  }

  function humanizeStep3Error(raw) {
    const text = formatHumanErrorText(raw);
    if (!text || text === "操作没有完成，请稍后重试。") return "生成详细设计时遇到中断，请稍后重试。";
    return text;
  }

  function renderStep3ProgressHtml(prog) {
    if (!prog || prog.status === "idle") return "";
    const status = prog.status || "running";
    const pct = Math.max(0, Math.min(100, Math.round(Number(prog.percent || 0))));
    const elapsed = Math.max(0, Math.round(Number(prog.elapsed_sec || 0)));
    const sysDone = Number(prog.systems_done || 0);
    const sysTot = Number(prog.systems_total || 0);
    const scnDone = Number(prog.scenes_done || 0);
    const scnTot = Number(prog.scenes_total || 0);
    const echoDone = Number(prog.echoes_done || 0);
    const echoTot = Number(prog.echoes_total || 4);
    const copyDone = Boolean(prog.copywriting_done);
    const copyStateText = copyDone
      ? "已完成"
      : prog.phase === "copywriting" || (prog.active_workers || []).some((w) => String(w).includes("文案") || String(w).includes("叙事"))
      ? "进行中"
      : "待开始";
    const phaseLabel =
      status === "error"
        ? "生成已中断"
        : status === "done"
        ? "全部完成"
        : prog.phase_label || "并行撰写中";
    const workers = Array.isArray(prog.active_workers) ? prog.active_workers.filter(Boolean) : [];
    const failovers = Array.isArray(prog.failovers) ? prog.failovers : [];

    const workersHtml = workers.length
      ? `<div class="s3-progress-workers">${workers
          .map(
            (w) =>
              `<span class="s3-worker-chip"><span class="s3-worker-dot" aria-hidden="true"></span>${esc(w)}</span>`
          )
          .join("")}</div>`
      : "";

    const failoversHtml = failovers.length
      ? `<div class="s3-progress-failovers">${failovers
          .slice(-4)
          .map(
            (f) =>
              `<span class="s3-failover-pill">已自动切模：${esc(shortStep3Model(f.from_model))} → ${esc(shortStep3Model(f.to_model))}</span>`
          )
          .join("")}</div>`
      : "";

    const errorHtml =
      status === "error"
        ? `<div class="s3-progress-error"><strong>本次生成未完成：</strong>${esc(humanizeStep3Error(prog.error))}</div>`
        : "";

    const milestoneText =
      status === "error"
        ? "你可以检查模型连接后点击右上角「重试生成详细设计」。"
        : prog.current_label || "正在推进详细设计生成…";

    return `
      <div class="s3-progress-head">
        <div class="s3-progress-title-row">
          <span class="s3-progress-phase ${status === "error" ? "is-err" : status === "done" ? "is-done" : "is-run"}">${esc(phaseLabel)}</span>
          <span class="s3-progress-elapsed">已耗时 ${elapsed}s</span>
        </div>
        <span class="s3-progress-pct">${pct}%</span>
      </div>
      <div class="s3-progress-track" role="progressbar" aria-valuenow="${pct}" aria-valuemin="0" aria-valuemax="100">
        <div class="s3-progress-fill ${status === "running" ? "is-animated" : ""} ${status === "error" ? "is-err" : ""}" style="width:${pct}%"></div>
      </div>
      <div class="s3-progress-metrics">
        <span class="s3-metric-pill ${sysTot > 0 && sysDone >= sysTot ? "is-done" : ""}">系统 ${sysDone}/${sysTot}</span>
        <span class="s3-metric-pill ${scnTot > 0 && scnDone >= scnTot ? "is-done" : ""}">场景 ${scnDone}/${scnTot}</span>
        <span class="s3-metric-pill ${copyDone ? "is-done" : ""}">文案主笔（${copyStateText}）</span>
        <span class="s3-metric-pill ${echoTot > 0 && echoDone >= echoTot ? "is-done" : ""}">理解回读 ${echoDone}/${echoTot}</span>
      </div>
      ${workersHtml}
      <div class="s3-progress-milestone">${esc(milestoneText)}</div>
      ${failoversHtml}
      ${errorHtml}
    `;
  }

  function updateStep3ProgressPanel(prog) {
    const panel = $("step3-progress-panel");
    const btn = $("btn-run-step3");
    if (!panel) return;
    if (!prog || prog.status === "idle") {
      panel.classList.add("hidden");
      panel.innerHTML = "";
      if (btn) {
        btn.disabled = false;
        btn.textContent = "生成详细设计 →";
      }
      return;
    }
    panel.classList.remove("hidden");
    panel.classList.toggle("is-error", prog.status === "error");
    panel.innerHTML = renderStep3ProgressHtml(prog);
    if (btn) {
      if (prog.status === "running") {
        btn.disabled = true;
        btn.textContent = "各专家并行撰写中…";
      } else if (prog.status === "error") {
        btn.disabled = false;
        btn.textContent = "重试生成详细设计 →";
      } else {
        btn.disabled = false;
        btn.textContent = "生成详细设计 →";
      }
    }
  }

  function startStep3ProgressPoll(pid) {
    stopStep3ProgressPoll();
    state.step3PollProjectId = pid;
    connectLiveStream();

    const tick = async () => {
      if (
        state.pageMode !== "workspace" ||
        state.viewStep !== "step3" ||
        state.currentProjectId !== pid ||
        state.step3PollProjectId !== pid
      ) {
        stopStep3ProgressPoll();
        disconnectLiveStream();
        return;
      }
      try {
        const prog = await api("GET", `/api/projects/${encodeURIComponent(pid)}/step3/progress`);
        if (
          state.pageMode !== "workspace" ||
          state.viewStep !== "step3" ||
          state.currentProjectId !== pid ||
          state.step3PollProjectId !== pid
        ) {
          return;
        }
        state.step3Progress = prog;
        if (prog.status === "done") {
          stopStep3ProgressPoll();
          updateStep3ProgressPanel(prog);
          const data = await api("GET", `/api/projects/${encodeURIComponent(pid)}`);
          finishLiveWait();
          applySessionPayload(data, { autoFollowStage: true });
          toast("详细设计已生成", "ok");
          return;
        }
        if (prog.status === "error") {
          stopStep3ProgressPoll();
          finishLiveWait();
          updateStep3ProgressPanel(prog);
          toast(humanizeStep3Error(prog.error), "err");
          return;
        }
        if (prog.status === "idle") {
          stopStep3ProgressPoll();
          disconnectLiveStream();
          updateStep3ProgressPanel(prog);
          return;
        }
        updateStep3ProgressPanel(prog);
        state.step3PollTimer = setTimeout(tick, 1200);
      } catch (_) {
        if (state.step3PollProjectId === pid && state.viewStep === "step3" && state.currentProjectId === pid) {
          state.step3PollTimer = setTimeout(tick, 2000);
        }
      }
    };

    state.step3PollTimer = setTimeout(tick, 1200);
  }

  function renderStep3(container) {
    const s = state.session;
    const skel = s.step2.frozen_skeleton;
    const s3 = s.step3;
    const isFilled = Object.keys(s3.system_fills || {}).length > 0;
    if (!skel) return renderStep2(container);

    if (!isFilled) {
      const sysList = skel.systems
        .map((x) => `<div class="outline-item"><strong>${esc(x.title)}</strong><span>${esc(x.brief_goal)}</span></div>`)
        .join("");
      const sceneList = skel.world_regions
        .flatMap((r) => r.leaves)
        .map((l) => `<div class="outline-item"><strong>${esc(l.title)}</strong><span>${esc(l.delta_brief)}</span></div>`)
        .join("");

      container.innerHTML = `
        <div class="table-section" style="max-width:860px;">
          <div class="stage-bar">
            <div class="stage-bar-left">
              <h2>展开详细设计</h2>
              ${devHoursBadgeHtml(s)}
              <span class="stage-tag">${skel.systems.length} 个核心系统 · ${skel.world_regions.reduce((a, r) => a + r.leaves.length, 0)} 个关键场景</span>
            </div>
            <div class="stage-bar-tools">
              <button class="quiet-btn" data-open-design-boards title="看当前方案的白板设计图">看白板设计图</button>
              <button class="primary-btn" id="btn-run-step3">生成详细设计 →</button>
            </div>
          </div>
          ${openNotesRibbonHtml(s, "生成详细设计与文案包时会优先落实你的发言")}
          <div id="step3-progress-panel" class="s3-progress-panel hidden" aria-live="polite"></div>
          <div class="game-card gold-card outline-preview-card">
            <div class="outline-cols">
              <div class="outline-group">
                <div class="outline-group-title">⬡ 待补全系统</div>
                ${sysList}
              </div>
              <div class="outline-group">
                <div class="outline-group-title">✦ 待补全场景</div>
                ${sceneList}
              </div>
            </div>
          </div>
        </div>
      `;

      const pid = s.project_id;
      if (state.step3Progress && state.step3Progress.project_id === pid && state.step3Progress.status !== "idle") {
        updateStep3ProgressPanel(state.step3Progress);
        if (state.step3Progress.status === "running") {
          startStep3ProgressPoll(pid);
        }
      }

      // 页面刷新或切回 Step 3 时，自动探查后端是否已有运行中的生成任务并接续进度条
      void (async () => {
        try {
          const prog = await api("GET", `/api/projects/${encodeURIComponent(pid)}/step3/progress`);
          if (state.viewStep !== "step3" || state.currentProjectId !== pid || state.pageMode !== "workspace") return;
          if (prog && prog.status === "running") {
            state.step3Progress = prog;
            updateStep3ProgressPanel(prog);
            startStep3ProgressPoll(pid);
          } else if (prog && prog.status === "error") {
            state.step3Progress = prog;
            updateStep3ProgressPanel(prog);
          } else if (prog && prog.status === "done") {
            const data = await api("GET", `/api/projects/${encodeURIComponent(pid)}`);
            if (Object.keys(data?.session?.step3?.system_fills || {}).length > 0) {
              applySessionPayload(data, { autoFollowStage: true });
            }
          }
        } catch (_) {
          /* 忽略探活失败，保留手动按钮 */
        }
      })();

      $("btn-run-step3").onclick = async () => {
        const el = $("btn-run-step3");
        el.disabled = true;
        el.textContent = "各专家并行撰写中…";
        playTone("deal");
        startLiveWait(
          { speaker_key: "specialist:system", speaker_name: "系统专家", suit: "⬡" },
          "正在召集各部门同时展开系统规则与场景细节…",
          { openDrawer: true }
        );
        try {
          const res = await api("POST", `/api/projects/${encodeURIComponent(pid)}/step3/fill`, { async: true });
          if (res && res.accepted && res.progress) {
            state.step3Progress = res.progress;
            updateStep3ProgressPanel(res.progress);
            startStep3ProgressPoll(pid);
            return;
          }
          finishLiveWait();
          applySessionPayload(res, { autoFollowStage: true });
          toast("详细设计已生成", "ok");
        } catch (err) {
          finishLiveWait();
          const errProg = {
            project_id: pid,
            status: "error",
            phase: "error",
            phase_label: "生成已中断",
            percent: 0,
            elapsed_sec: 0,
            systems_done: 0,
            systems_total: skel.systems.length,
            scenes_done: 0,
            scenes_total: skel.world_regions.reduce((a, r) => a + r.leaves.length, 0),
            copywriting_done: false,
            echoes_done: 0,
            echoes_total: 4,
            active_workers: [],
            failovers: [],
            error: err.message,
          };
          state.step3Progress = errProg;
          updateStep3ProgressPanel(errProg);
          toast(humanizeStep3Error(err.message), "err");
        }
      };
      return;
    }

    stopStep3ProgressPoll();

    const sysTierMap = Object.fromEntries(skel.systems.map((x) => [x.sys_id, x.focus_tier]));
    const sysCards = Object.values(s3.system_fills)
      .map((sf) => {
        const tier = sysTierMap[sf.sys_id] || "FLOW";
        const tierLabel = tier === "ANCHOR" ? "★ 重点模块" : "常规模块";
        return `
          <article class="game-card interactive ${tier === "ANCHOR" ? "gold-card" : ""} tree-play-card" data-inspect-sys="${esc(sf.sys_id)}">
            <div>
              <div class="card-top">
                <span class="angle-tag">⬡ 核心系统 · ${tierLabel}</span>
                <span class="status-dot ok"></span>
              </div>
              <h4>${esc(sf.system_deliverable.title)}</h4>
              <p>${esc(shortText(humanizeText(sf.core_rules), 120))}</p>
            </div>
            <div class="card-foot"><span>核心系统</span><span>查看规则详情</span></div>
          </article>
        `;
      })
      .join("");

    const sceneTitleMap = Object.fromEntries(skel.world_regions.flatMap((r) => r.leaves).map((l) => [l.scene_id, l.title]));
    const worldCards = Object.values(s3.world_fills)
      .map(
        (wf) => `
          <article class="game-card interactive tree-play-card" data-inspect-world="${esc(wf.scene_id)}">
            <div>
              <div class="card-top">
                <span class="angle-tag">✦ 关键场景 · ${wf.deliverables.length} 项清单</span>
                <span class="status-dot ok"></span>
              </div>
              <h4>${esc(sceneTitleMap[wf.scene_id] || wf.scene_id)}</h4>
              <p>${esc((wf.emotion_beats[0] || "已规划场景节奏").replace(/^1\.\s*入场定调：\s*/, ""))}</p>
            </div>
            <div class="card-foot"><span>场景节奏</span><span>查看详情</span></div>
          </article>
        `
      )
      .join("");

    const echoCards = ["system", "narrative", "art", "audio"]
      .map((d) => {
        const ec = s3.understanding_echoes[d];
        if (!ec) return "";
        const anti = Array.isArray(ec.anti_examples) ? ec.anti_examples.filter(Boolean) : [];
        return `
          <article class="game-card echo-play-card">
            <h4>${DISC_SUIT[d]} ${DISC_ZH[d]}</h4>
            <p>${esc(humanizeText(ec.summary))}</p>
            ${
              anti.length
                ? `<details class="opinion-more" style="margin-top:8px;"><summary>不要做成什么样（${anti.length}）</summary><div class="opinion-more-body">${anti
                    .map((x) => `• ${esc(humanizeText(x))}`)
                    .join("<br/>")}</div></details>`
                : ""
            }
          </article>`;
      })
      .join("");

    const copyPack = collectCopywritingPack(s);
    const matrixRules = Array.isArray(s3.system_interaction_matrix) ? s3.system_interaction_matrix : [];
    const matrixHtml = matrixRules.length
      ? `
        <div>
          <div class="section-label-row">
            <h3>跨系统并发仲裁矩阵（${matrixRules.length} 条）</h3>
            <span class="panel-hint">多套玩法同帧触发时的先后结算与冲突裁决规则</span>
          </div>
          <div class="matrix-grid">
            ${matrixRules
              .map((m) => {
                const pairLabels = (m.pair || []).map((id) => targetLabel(id));
                return `
                  <article class="matrix-card">
                    <div class="matrix-pair">${pairLabels.map((x) => `<span>${esc(x)}</span>`).join("<span>⇄</span>")}</div>
                    <div class="matrix-detail"><strong>并发时机：</strong>${esc(humanizeText(m.concurrent_trigger))}</div>
                    <div class="matrix-detail"><strong>裁决规则：</strong>${esc(humanizeText(m.resolution_rule))}</div>
                  </article>`;
              })
              .join("")}
          </div>
        </div>
      `
      : "";

    container.innerHTML = `
      <div class="table-section">
        <div class="stage-bar">
          <div class="stage-bar-left">
            <h2>详细设计</h2>
            ${devHoursBadgeHtml(s)}
            <span class="stage-tag">点击卡片看详情</span>
          </div>
          <div class="stage-bar-tools">
            <button class="quiet-btn" data-open-design-boards title="看当前方案的白板设计图">看白板设计图</button>
            ${copyPack.totalCount ? `<button class="quiet-btn gold-outline" id="btn-view-copywriting" title="查看全局角色名册、场景旁白、角色对白与界面文案">文案与角色名册（${copyPack.scenes.length} 场）</button>` : ""}
            <button class="quiet-btn gold-outline" id="btn-view-requirements">具体要求（${requirementTotalCount(s)} 条）</button>
            <button class="quiet-btn" id="btn-preview-gdd">预览策划案</button>
            <button class="primary-btn" id="btn-run-step4">质量体检 →</button>
          </div>
        </div>
        ${openNotesRibbonHtml(s, "可在质量体检或下一版修订中参考你的发言")}
        <div class="deck-spread-row">${sysCards}${worldCards}</div>
        ${matrixHtml}
        <div>
          <div class="section-label-row">
            <h3>四部门对齐摘要</h3>
          </div>
          <div class="echo-card-grid">${echoCards}</div>
        </div>
      </div>
    `;

    attachCardGlint(container);
    container.querySelectorAll("[data-inspect-sys]").forEach((el) => {
      el.onclick = () => {
        playTone("pick");
        const sf = s3.system_fills[el.dataset.inspectSys];
        const sd = sf.system_deliverable || {};
        const acHtml = renderAcceptanceCriteriaList(sd.acceptance_criteria || []);
        const commonHtml = (sf.common_deliverables || []).length
          ? `<div class="kv-card"><div class="k">附带跨部门共用要求（${sf.common_deliverables.length} 项）</div><div class="v">${sf.common_deliverables
              .map((cd) => `• <b>[${esc(DISC_ZH[cd.discipline] || cd.discipline)}]</b> ${esc(humanizeText(cd.title))} <span class="ac-id-code">${esc(cd.req_id)}</span>`)
              .join("<br/>")}</div></div>`
          : "";
        openModal(
          sd.title || sf.sys_id,
          `核心系统 · ${sf.sys_id} (${sf.gdd_id})`,
          `
            <div class="kv-card"><div class="k">玩法规则拆解</div><div class="v"><b>何时触发：</b>${esc(humanizeText(sf.entry_trigger))}<br/><b>核心规则：</b>${esc(humanizeText(sf.core_rules))}<br/><b>成功条件：</b>${esc(humanizeText(sf.win_exit))}<br/><b>失败后果：</b>${esc(humanizeText(sf.fail_exit))}<br/><b>体验意图：</b>${esc(humanizeText(sf.experience_intent || "-"))}<br/><b>验收口径：</b>${esc(humanizeText(sf.acceptance_oracle))}</div></div>
            ${sf.anchor_polish_note ? `<div class="kv-card" style="border-color:var(--gold-border-soft)"><div class="k" style="color:var(--gold)">★ 重点体验打磨说明</div><div class="v">${esc(humanizeText(sf.anchor_polish_note))}</div></div>` : ""}
            ${(sd.business_rules || []).length ? `<div class="kv-card"><div class="k">系统细则（${sd.business_rules.length} 条）</div><div class="v">${sd.business_rules.map((r) => `• ${esc(humanizeText(r))}`).join("<br/>")}</div></div>` : ""}
            ${(sd.edge_cases || []).length ? `<div class="kv-card"><div class="k">边界情况</div><div class="v">${sd.edge_cases.map((r) => `• ${esc(humanizeText(r))}`).join("<br/>")}</div></div>` : ""}
            ${acHtml ? `<div class="kv-card"><div class="k">验收标准与强度分级</div><div class="v">${acHtml}</div></div>` : ""}
            ${commonHtml}
          `,
          { wide: true }
        );
      };
    });
    container.querySelectorAll("[data-inspect-world]").forEach((el) => {
      el.onclick = () => {
        playTone("pick");
        const wf = s3.world_fills[el.dataset.inspectWorld];
        const copyDeliv = (wf.deliverables || []).find((d) => String(d.req_id || "").startsWith("NAR-COPY-"));
        const parsedCopy = copyDeliv ? parseCopywritingSceneSpec(copyDeliv.deliverable_spec) : null;
        const copyPreviewHtml = parsedCopy
          ? `
            <div class="kv-card" style="border-color:var(--gold-border-soft);">
              <div class="k" style="color:var(--gold);">✦ 本场玩家可见文案（${esc(copyDeliv.req_id)}）</div>
              <div class="v">
                ${parsedCopy.narration ? `<div class="copy-narration" style="margin-bottom:8px;">${esc(parsedCopy.narration)}</div>` : ""}
                ${
                  parsedCopy.dialogue.length
                    ? `<div class="copy-dialogue-list" style="margin-bottom:8px;">${parsedCopy.dialogue
                        .map((d) => `<div class="copy-dialogue-line"><span class="copy-speaker">${esc(d.speaker)}</span><span>「${esc(d.line)}」</span></div>`)
                        .join("")}</div>`
                    : ""
                }
                ${
                  parsedCopy.uiCopy.length
                    ? `<div class="copy-ui-grid">${parsedCopy.uiCopy
                        .map((u) => `<div class="copy-ui-item"><span class="copy-ui-where">${esc(u.where)}</span><span class="copy-ui-text">${esc(u.text)}</span></div>`)
                        .join("")}</div>`
                    : ""
                }
              </div>
            </div>
          `
          : "";
        const skippedEntries = Object.entries(wf.skipped_disciplines || {});
        const skippedHtml = skippedEntries.length
          ? `<div class="kv-card"><div class="k">本场按需跳过工种</div><div class="v">${skippedEntries
              .map(([d, reason]) => `• <b>${esc(DISC_ZH[d] || d)}</b>：${esc(humanizeText(reason))}`)
              .join("<br/>")}</div></div>`
          : "";
        const otherDeliverables = (wf.deliverables || []).filter((d) => d !== copyDeliv);
        const delivHtml = otherDeliverables.length
          ? otherDeliverables
              .map((d) => {
                const acHtml = renderAcceptanceCriteriaList(d.acceptance_criteria || []);
                return `
                  <div class="kv-card">
                    <div class="k">${DISC_SUIT[d.discipline] || "✦"} ${esc(DISC_ZH[d.discipline] || d.discipline)} · ${esc(humanizeText(d.title))} <span class="ac-id-code">${esc(d.req_id)}</span></div>
                    <div class="v">${esc(shortText(humanizeText(d.deliverable_spec || ""), 220))}</div>
                    ${acHtml ? `<details class="opinion-more" style="margin-top:6px;"><summary>验收标准（${(d.acceptance_criteria || []).length} 条）</summary><div class="opinion-more-body">${acHtml}</div></details>` : ""}
                  </div>`;
              })
              .join("")
          : "";
        openModal(
          `关键场景 · ${sceneTitleMap[wf.scene_id] || wf.scene_id}`,
          `关联系统：${requirementScopeLabels({ treePath: wf.tree_path, linkedGddRef: (wf.linked_gdd_refs || [])[0] || "" }).join("、") || "按场景需要"}`,
          `
            <div class="kv-card"><div class="k">场景情绪节奏</div><div class="v">${wf.emotion_beats.map((b) => esc(humanizeText(b))).join("<br/>")}</div></div>
            ${copyPreviewHtml}
            ${delivHtml}
            ${skippedHtml}
          `,
          { wide: true }
        );
      };
    });
    const copyBtn = $("btn-view-copywriting");
    if (copyBtn) {
      copyBtn.onclick = () => {
        playTone("pick");
        openCopywritingModal();
      };
    }
    $("btn-preview-gdd").onclick = () =>
      openModal("完整策划案预览", "完整的玩法、剧情与视听方案总览", `<pre class="code-block">${esc(s3.reduced_master_gdd_md)}</pre>`, { wide: true });
    $("btn-view-requirements").onclick = () => {
      playTone("pick");
      openRequirementsModal("all");
    };
    $("btn-run-step4").onclick = async () => {
      const b = $("btn-run-step4");
      b.disabled = true;
      b.textContent = "正在全面体检…";
      playTone("fuse");
      startLiveWait({ speaker_key: "post_write_auditor", speaker_name: "体检员", suit: "⚑" }, "正在通读策划案做玩家视角盲测体检…", { openDrawer: true });
      try {
        const data = await api("POST", `/api/projects/${encodeURIComponent(s.project_id)}/step4/audit`, {});
        finishLiveWait();
        applySessionPayload(data, { autoFollowStage: false });
        state.viewStep = "step4";
        renderAll();
        toast("质量体检已完成", "ok");
      } catch (err) {
        finishLiveWait();
        b.disabled = false;
        b.textContent = "质量体检 →";
        toast(err.message, "err");
      }
    };
  }

  /* ---------------- Step 4 · 质量体检（含轮次历史、熔断续修与单节点定向修补） ---------------- */
  const STEP4_MECHANICAL_CODES = new Set([
    "DUPLICATE_REQ_ID",
    "CANON_RULE_MISMATCH",
    "CANON_CONTRADICTS_SEED",
    "UNDECLARED_STATE_REF",
    "UNDECLARED_EVENT_REF",
    "UNDECLARED_CANON_REF",
    "MISSING_UNDERSTANDING_ECHO",
  ]);
  const STEP4_AUTOFIX_MECH_CODES = new Set([
    "UNDECLARED_STATE_REF",
    "UNDECLARED_EVENT_REF",
    "DUPLICATE_REQ_ID",
    "CANON_RULE_MISMATCH",
    "CANON_CONTRADICTS_SEED",
  ]);

  function findStep4PatchTarget(session, treePath) {
    const p = String(treePath || "").trim();
    if (!p || !session?.step3) return null;
    for (const sf of Object.values(session.step3.system_fills || {})) {
      if (sf.tree_path === p || sf.sys_id === p) return { kind: "system", node: sf, treePath: sf.tree_path };
    }
    for (const wf of Object.values(session.step3.world_fills || {})) {
      if (wf.tree_path === p || wf.scene_id === p) return { kind: "world", node: wf, treePath: wf.tree_path };
    }
    return null;
  }

  function openStep4PatchModal(treePath, issue) {
    const s = state.session;
    const hit = findStep4PatchTarget(s, treePath);
    if (!hit) {
      toast("该问题对应的节点不支持单节点定向补丁，可使用自动修复或在下一版修订。", "");
      return;
    }
    const isSys = hit.kind === "system";
    const node = hit.node;
    const formHtml = isSys
      ? `
        <div class="patch-form-grid">
          <div class="field"><label>何时触发 (entry_trigger)</label><textarea id="patch-entry_trigger" class="input" rows="2">${esc(node.entry_trigger || "")}</textarea></div>
          <div class="field"><label>核心规则 (core_rules)</label><textarea id="patch-core_rules" class="input" rows="3">${esc(node.core_rules || "")}</textarea></div>
          <div class="field"><label>成功条件 (win_exit)</label><textarea id="patch-win_exit" class="input" rows="2">${esc(node.win_exit || "")}</textarea></div>
          <div class="field"><label>失败后果 (fail_exit)</label><textarea id="patch-fail_exit" class="input" rows="2">${esc(node.fail_exit || "")}</textarea></div>
          <div class="field"><label>体验意图 (experience_intent)</label><textarea id="patch-experience_intent" class="input" rows="2">${esc(node.experience_intent || "")}</textarea></div>
          <div class="field"><label>验收口径 (acceptance_oracle)</label><textarea id="patch-acceptance_oracle" class="input" rows="2">${esc(node.acceptance_oracle || "")}</textarea></div>
          <div class="field"><label>重点打磨说明 (anchor_polish_note)</label><textarea id="patch-anchor_polish_note" class="input" rows="2">${esc(node.anchor_polish_note || "")}</textarea></div>
        </div>
      `
      : `
        <div class="patch-form-grid">
          <div class="field">
            <label>场景情绪节拍（每行 1 拍）</label>
            <textarea id="patch-emotion_beats" class="input" rows="6">${esc((node.emotion_beats || []).join("\n"))}</textarea>
          </div>
        </div>
      `;

    openModal(
      `定向修补节点 · ${targetLabel(hit.treePath)}`,
      `修改后将消耗 1 轮定向补丁并自动重新装配与体检（路径：${hit.treePath}）`,
      `
        ${
          issue
            ? `<div class="kv-card" style="border-color:rgba(207,160,88,0.4);"><div class="k" style="color:var(--warn);">对应体检问题</div><div class="v">${esc(humanizeText(issue.message))}${issue.suggested_fix ? `<br/><b>建议：</b>${esc(humanizeText(issue.suggested_fix))}` : ""}</div></div>`
            : ""
        }
        ${formHtml}
        <div class="form-footer">
          <span class="panel-hint">仅提交发生改动的字段；自动重跑 Tree Reduce 与 Step 4 体检。</span>
          <button class="primary-btn" id="btn-submit-step4-patch">应用定向修补并重检 →</button>
        </div>
      `,
      { wide: true }
    );

    const submitBtn = $("btn-submit-step4-patch");
    if (submitBtn) {
      submitBtn.onclick = async () => {
        const updates = {};
        if (isSys) {
          ["entry_trigger", "core_rules", "win_exit", "fail_exit", "experience_intent", "acceptance_oracle", "anchor_polish_note"].forEach((k) => {
            const val = ($("patch-" + k)?.value ?? "").trim();
            if (val !== String(node[k] || "").trim()) updates[k] = val;
          });
        } else {
          const beats = ($("patch-emotion_beats")?.value || "")
            .split(/\r?\n/)
            .map((x) => x.trim())
            .filter(Boolean);
          if (JSON.stringify(beats) !== JSON.stringify(node.emotion_beats || [])) {
            updates.emotion_beats = beats;
          }
        }
        if (!Object.keys(updates).length) {
          toast("还没有修改任何字段内容", "");
          return;
        }
        submitBtn.disabled = true;
        submitBtn.textContent = "正在修补并重检…";
        playTone("fuse");
        try {
          const data = await api("POST", `/api/projects/${encodeURIComponent(s.project_id)}/step4/patch`, {
            tree_path: hit.treePath,
            field_updates: updates,
          });
          closeModal();
          applySessionPayload(data, { autoFollowStage: false });
          state.viewStep = "step4";
          renderAll();
          toast(data.audit_report?.passed ? "定向修补成功，已通过全部体检项" : "定向修补已完成，请查看最新体检结果", "ok");
        } catch (err) {
          submitBtn.disabled = false;
          submitBtn.textContent = "应用定向修补并重检 →";
          toast(err.message, "err");
        }
      };
    }
  }

  function renderStep4(container) {
    const s = state.session;
    const reports = s.step4_reports || [];
    if (!reports.length) return renderStep3(container);
    const latestIdx = reports.length - 1;
    const viewIdx =
      state.step4SelectedRoundIdx !== null && state.step4SelectedRoundIdx >= 0 && state.step4SelectedRoundIdx <= latestIdx
        ? state.step4SelectedRoundIdx
        : latestIdx;
    const report = reports[viewIdx];
    const latestReport = reports[latestIdx];
    const maxRounds = Number(state.meta?.policy?.max_step4_patch_rounds || 2);
    const hardCap = maxRounds + 3;
    const patchRounds = Number(s.step4_patch_rounds || 0);

    const isIssueFixable = (iss) =>
      STEP4_AUTOFIX_MECH_CODES.has(iss.code) ||
      (!STEP4_MECHANICAL_CODES.has(iss.code) && Boolean(String(iss.suggested_fix || "").trim()));
    const hasFixableIssues = (latestReport.issues || []).some(isIssueFixable);
    const canProceedStep5 = Boolean(latestReport.passed || latestReport.fuse_tripped_for_human);
    const canAutoFix =
      !latestReport.passed &&
      (!latestReport.fuse_tripped_for_human || (hasFixableIssues && patchRounds < hardCap));
    const canManualPatch = patchRounds < maxRounds;

    const checkLabels = {
      five_slots_complete: "系统规则完整",
      no_placeholder_words_clean: "无未填占位词",
      linked_gdd_ref_integrity: "需求来源可追溯",
      gdd_bidirectional_na_closed: "各部门清单无遗漏",
      system_no_how_blacklist_clean: "只写玩法不绑代码",
      cross_table_state_event_closed: "状态与设定前后一致",
      pacing_and_cognitive_load_audit: "开局 5 分钟易上手",
      understanding_echo_aligned: "四部门理解一致",
      feasibility_cold_reader_audit: "玩家盲测体验通过",
    };

    const sealCards = Object.entries(checkLabels)
      .map(([k, label]) => `<div class="game-card audit-seal-card"><span>${label}</span><span class="status-dot ${report.mechanical_checks[k] ? "ok" : "danger"}"></span></div>`)
      .join("");

    const roundBarHtml =
      reports.length > 1
        ? `
          <div class="audit-round-bar" aria-label="体检轮次记录">
            <span class="panel-hint">体检记录：</span>
            ${reports
              .map(
                (r, idx) =>
                  `<button type="button" class="audit-round-pill${idx === viewIdx ? " active" : ""}" data-s4-round="${idx}">第 ${r.round_index || idx + 1} 轮${idx === latestIdx ? "（最新）" : ""} · ${r.passed ? "通过" : `${(r.issues || []).length} 待修`}</button>`
              )
              .join("")}
          </div>
        `
        : "";

    const fuseBannerHtml =
      latestReport.fuse_tripped_for_human && !latestReport.passed
        ? `
          <div class="audit-fuse-banner">
            <div>
              <strong>⚠ 已触发自动修补熔断（已修补 ${patchRounds} 轮）</strong>
              <div>${
                canAutoFix
                  ? `检测到仍有可自动修补项（符号补齐/语义改写），可继续使用扩展自动修补（上限 ${hardCap} 轮），或直接进入 Step 5 由你人工裁决与符号豁免签批。`
                  : "已达修补上限，请进入 Step 5 审阅遗留项，由你人工决定定稿或显式签批豁免。"
              }</div>
            </div>
          </div>
        `
        : "";

    const issuesHtml = (report.issues || []).length
      ? `
        <div class="audit-issues-list">
          ${report.issues
            .map((iss, idx) => {
              const msgFull = humanizeText(iss.message);
              const msgShort = shortText(msgFull, 110);
              const fixFull = humanizeText(iss.suggested_fix);
              const fixShort = shortText(fixFull, 110);
              const hasMore = msgFull !== msgShort || fixFull !== fixShort;
              const isMech = iss.layer === "4A_MECHANICAL";
              const patchTarget = viewIdx === latestIdx ? findStep4PatchTarget(s, iss.target_tree_path) : null;
              const more = hasMore
                ? `
                  <details class="opinion-more">
                    <summary>展开完整说明</summary>
                    <div class="opinion-more-body">
                      <div class="opinion-kicker">问题</div>
                      <div>${esc(msgFull)}</div>
                      ${fixFull ? `<div class="opinion-kicker" style="margin-top:8px;">建议怎么改</div><div>${esc(fixFull)}</div>` : ""}
                    </div>
                  </details>
                `
                : "";
              return `
                <article class="game-card audit-issue-card">
                  <div class="opinion-head">
                    <span class="opinion-role">${esc(targetLabel(iss.target_tree_path || "整体方案"))}</span>
                    <span class="sev-pill ${iss.severity === "BLOCKING" ? "hard" : "soft"}">${iss.severity === "BLOCKING" ? "需修复" : "建议优化"}</span>
                  </div>
                  <div class="issue-meta-row">
                    <span class="issue-layer-tag ${isMech ? "mech" : "exp"}">${isMech ? "4A 机械检查" : "4B 体验体检"}</span>
                    ${iss.code ? `<span class="ac-id-code">${esc(iss.code)}</span>` : ""}
                    ${iss.symbol ? `<span class="issue-symbol-code" title="自动修复可补齐声明，或在 Step 5 由导演显式签批豁免">缺失符号：${esc(iss.symbol)}</span>` : ""}
                  </div>
                  <div class="opinion-kicker" style="margin-top:8px;">哪里不对</div>
                  <div class="opinion-body">${esc(msgShort)}</div>
                  ${fixFull ? `<div class="opinion-block opinion-fix" style="margin-top:8px;"><div class="opinion-kicker">建议怎么改</div><div class="opinion-fix-text">${esc(fixShort)}</div></div>` : ""}
                  ${more}
                  ${
                    patchTarget
                      ? `<div class="audit-issue-foot">
                          <button type="button" class="quiet-btn btn-xs" data-patch-idx="${idx}" ${canManualPatch ? "" : `disabled title="已达定向补丁上限（${maxRounds} 轮），请使用扩展自动修复或移步 Step 5 人工裁决"`}>✎ 定向修补该节点</button>
                        </div>`
                      : ""
                  }
                </article>
              `;
            })
            .join("")}
        </div>
      `
      : "";

    const autoFixLabel = latestReport.fuse_tripped_for_human
      ? `✦ 继续扩展自动修复 (${patchRounds}/${hardCap})`
      : "✦ 一键自动修复并重检";

    container.innerHTML = `
      <div class="table-section" style="max-width:920px;">
        <div class="stage-bar">
          <div class="stage-bar-left">
            <h2>质量体检</h2>
            ${devHoursBadgeHtml(s)}
            <span class="stage-tag">${report.passed ? "9/9 项全部通过" : `${report.issues.length} 项待修`} · 前5分钟新概念 ${report.first_5min_new_concepts}/3 · 重点模块 ${report.anchor_module_count ?? 0}/2 · 已修补 ${patchRounds} 轮</span>
          </div>
          <div class="stage-bar-tools">
            <button class="quiet-btn" data-open-design-boards title="看当前方案的白板设计图">看白板设计图</button>
            <button class="quiet-btn" id="btn-step4-requirements">具体要求</button>
            <button class="ghost-btn" id="btn-re-audit">重检</button>
            ${canAutoFix ? `<button class="primary-btn" id="btn-step4-autofix">${autoFixLabel}</button>` : ""}
            <button class="${canProceedStep5 ? "primary-btn" : "quiet-btn"}" id="btn-goto-step5" ${canProceedStep5 ? "" : "disabled"}>确认定稿 →</button>
          </div>
        </div>
        ${roundBarHtml}
        ${fuseBannerHtml}
        <div class="audit-seal-grid">${sealCards}</div>
        <div class="game-card gold-card" style="padding:15px 20px; display:flex; align-items:center; justify-content:space-between; gap:12px;">
          <span style="font-size:13.5px; color:var(--text-sub);">${esc(shortText(humanizeText(report.auditor_notes), 180))}</span>
          <span class="sev-pill ${report.passed ? "ok" : "hard"}">${report.passed ? "通过" : `${report.issues.length} 待修`}</span>
        </div>
        ${issuesHtml}
      </div>
    `;

    container.querySelectorAll("[data-s4-round]").forEach((btn) => {
      btn.onclick = () => {
        state.step4SelectedRoundIdx = Number(btn.dataset.s4Round);
        renderStep4(container);
      };
    });
    container.querySelectorAll("[data-patch-idx]").forEach((btn) => {
      btn.onclick = () => {
        const iss = (report.issues || [])[Number(btn.dataset.patchIdx)];
        if (iss) openStep4PatchModal(iss.target_tree_path, iss);
      };
    });
    const reqBtn = $("btn-step4-requirements");
    if (reqBtn) reqBtn.onclick = () => openRequirementsModal("all");

    $("btn-re-audit").onclick = async () => {
      const btn = $("btn-re-audit");
      btn.disabled = true;
      btn.textContent = "重检中…";
      try {
        const data = await api("POST", `/api/projects/${encodeURIComponent(s.project_id)}/step4/audit`, {});
        applySessionPayload(data, { autoFollowStage: false });
        state.viewStep = "step4";
        renderAll();
      } catch (err) {
        btn.disabled = false;
        btn.textContent = "重检";
        toast(err.message, "err");
      }
    };
    const autoFixBtn = $("btn-step4-autofix");
    if (autoFixBtn) {
      autoFixBtn.onclick = async () => {
        autoFixBtn.disabled = true;
        autoFixBtn.textContent = "正在自动修复并重检…";
        playTone("fuse");
        try {
          const data = await api("POST", `/api/projects/${encodeURIComponent(s.project_id)}/step4/auto-fix`, {});
          applySessionPayload(data, { autoFollowStage: false });
          state.viewStep = "step4";
          renderAll();
          toast(data.audit_report?.passed ? "已自动修复并通过全部体检项" : "已完成本轮修复，请查看最新体检结果", "ok");
        } catch (err) {
          autoFixBtn.disabled = false;
          autoFixBtn.textContent = autoFixLabel;
          toast(err.message, "err");
        }
      };
    }
    $("btn-goto-step5").onclick = () => {
      state.viewStep = "step5";
      renderAll();
    };
  }

  function renderDiffSummaryCard(diff) {
    if (!diff || !diff.changes) return "";
    const ch = diff.changes || {};
    const added = ch.added_ids || [];
    const modified = ch.modified_ids || [];
    const deprecated = ch.deprecated_ids || [];
    const unchanged = ch.unchanged_ids || [];
    return `
      <div class="diff-summary-card">
        <div class="pitch-head">
          <div class="pitch-head-left">
            <span class="ds-badge">版本变更对比 · ${esc(diff.from_version || "")} → ${esc(diff.to_version || "")}</span>
            ${diff.change_request_id ? `<span class="ac-id-code">${esc(diff.change_request_id)}</span>` : ""}
          </div>
          <span class="sev-pill ${diff.global_constraints_changed ? "hard" : "ok"}">${diff.global_constraints_changed ? "全局规则有变动" : "全局规则保持不变"}</span>
        </div>
        <div class="diff-chips-row">
          <span class="diff-chip added">新增 ${added.length}</span>
          <span class="diff-chip modified">修订 ${modified.length}</span>
          <span class="diff-chip deprecated">废弃 ${deprecated.length}</span>
          <span class="diff-chip unchanged">100% 复用 ${unchanged.length}</span>
        </div>
        ${
          modified.length || added.length || deprecated.length
            ? `<details class="opinion-more"><summary>查看受影响条目明细</summary><div class="opinion-more-body">
                ${added.length ? `<div><b>新增：</b>${added.map((x) => `<code>${esc(x)}</code>`).join("、")}</div>` : ""}
                ${modified.length ? `<div style="margin-top:4px;"><b>修订：</b>${modified.map((m) => `<code>${esc(m.req_id || m)}</code>${m.reason ? `（${esc(shortText(humanizeText(m.reason), 80))}）` : ""}`).join("<br/>")}</div>` : ""}
                ${deprecated.length ? `<div style="margin-top:4px;"><b>废弃：</b>${deprecated.map((x) => `<code>${esc(x)}</code>`).join("、")}</div>` : ""}
              </div></details>`
            : ""
        }
      </div>
    `;
  }

  /* ---------------- Step 5 · 确认定稿 ---------------- */
  function renderStep5(container) {
    const s = state.session;
    const rev = state.directorReview || {};
    const isFrozen = s.stage === "FROZEN";
    const align = s.pitch_alignment || rev.pitch_alignment || {};
    const alignStatus = align.status || "PENDING";
    const finalPitchRaw = String(rev.ten_sec_store_pitch || rev.core_experience_promise || "").trim();
    const finalPitchFull = humanizeText(finalPitchRaw);
    const finalPitchShow = shortText(finalPitchFull, 260);
    const promiseRaw = String(rev.core_experience_promise || "").trim();
    const promiseFull = promiseRaw && promiseRaw !== String(rev.ten_sec_store_pitch || "").trim() ? humanizeText(promiseRaw) : "";
    const promiseShow = promiseFull ? shortText(promiseFull, 160) : "";
    const copyPack = collectCopywritingPack(s);

    const echoBrief = ["system", "narrative", "art", "audio"]
      .map((d) => {
        const ec = (rev.understanding_echoes || {})[d];
        if (!ec) return "";
        const anti = Array.isArray(ec.anti_examples) ? ec.anti_examples.filter(Boolean) : [];
        return `
          <div class="kv-card">
            <div class="k">${DISC_SUIT[d]} ${DISC_ZH[d]}</div>
            <div class="v">${esc(humanizeText(ec.summary))}</div>
            ${anti.length ? `<details class="opinion-more" style="margin-top:6px;"><summary>绝不做成（${anti.length}）</summary><div class="opinion-more-body">${anti.map((x) => `• ${esc(humanizeText(x))}`).join("<br/>")}</div></details>` : ""}
          </div>`;
      })
      .join("");

    const delivCounts = rev.deliverable_counts || {};
    const hasDelivCounts = REQ_DISCIPLINES.some((d) => Number(delivCounts[d] || 0) > 0);
    const countsBarHtml = hasDelivCounts
      ? `
        <div class="step5-counts-bar" aria-label="四张纯需求表条目统计">
          ${REQ_DISCIPLINES.map(
            (d) => `<div class="step5-count-cell"><span>${DISC_SUIT[d]} ${DISC_ZH[d]}</span><strong>${Number(delivCounts[d] || 0)}</strong></div>`
          ).join("")}
        </div>
      `
      : "";

    const auditIssues = rev.audit_issues || [];
    const showFuseWaiver = !isFrozen && rev.audit_passed === false && Boolean(rev.audit_fuse_tripped);
    const waivableSymbolIssues = auditIssues.filter(
      (i) => i.layer === "4A_MECHANICAL" && i.symbol && i.severity === "BLOCKING"
    );
    const waivableSymbols = Array.from(new Set(waivableSymbolIssues.map((i) => i.symbol)));
    const fuseWaiverHtml = showFuseWaiver
      ? `
        <div class="step5-waiver-box">
          <div class="step5-waiver-title">⚠ 体检熔断待人工裁决（遗留 ${auditIssues.length} 项）</div>
          <div class="step5-waiver-list">
            ${auditIssues
              .slice(0, 6)
              .map(
                (i) =>
                  `<div>• ${i.symbol ? `<code>${esc(i.symbol)}</code> ` : ""}${esc(shortText(humanizeText(i.message), 110))}</div>`
              )
              .join("")}
            ${auditIssues.length > 6 ? `<div class="panel-hint">…… 另有 ${auditIssues.length - 6} 项，可返回 Step 4 查看完整体检清单</div>` : ""}
          </div>
          ${
            waivableSymbols.length
              ? `
                <label class="waiver-check-row">
                  <input type="checkbox" id="signoff-waive-symbols" />
                  <span>我已审阅上述未声明符号（${waivableSymbols.map((sym) => `<code>${esc(sym)}</code>`).join("、")}），确认显式签批豁免——定稿时将写入 <code>step4_waivers.json</code> 并在备注附 <code>[WAIVE_STEP4_SYMBOLS]</code>。</span>
                </label>
              `
              : `<div class="panel-hint">可返回 Step 4 继续修补，或由你在备注说明后直接人工拍板定稿。</div>`
          }
        </div>
      `
      : "";

    const sparks = (rev.golden_sparks || [])
      .map(
        (sp) => `
          <div class="kv-card" style="display:flex; justify-content:space-between; align-items:center; gap:12px; border-color:var(--gold-border-soft);">
            <div>
              <div class="k" style="color:var(--gold);">★ 额外亮眼脑洞 · ${esc(sp.scope_cost)}</div>
              <div class="v">${esc(sp.text)}</div>
            </div>
            <button class="quiet-btn${sp.adopted_by_human ? " gold-outline" : ""}" data-spark="${esc(sp.idea_id)}" data-adopted="${sp.adopted_by_human ? "1" : "0"}" ${isFrozen ? "disabled" : ""}>
              ${sp.adopted_by_human ? "✓ 已加入本版" : "暂不加入"}
            </button>
          </div>
        `
      )
      .join("");

    const normalBacklog = rev.normal_backlog || [];
    const normalBacklogHtml = normalBacklog.length
      ? `
        <details class="opinion-more">
          <summary>暂不纳入本版的旁路灵感备忘（${normalBacklog.length} 条，仅存档案不进排期）</summary>
          <div class="opinion-more-body">${normalBacklog.map((b) => `• ${esc(humanizeText(b.text))}`).join("<br/>")}</div>
        </details>
      `
      : "";

    const diffSummaryHtml = renderDiffSummaryCard(s.last_diff_summary);

    const actionBarHtml = isFrozen
      ? `
        <div class="signoff-bar" style="justify-content:space-between; flex-wrap:wrap;">
          <div style="display:flex; gap:10px; flex-wrap:wrap;">
            <button class="quiet-btn" id="btn-view-bundle">查看方案文档</button>
            <button class="quiet-btn gold-outline" id="btn-open-delta">局部修改出新版</button>
          </div>
          <div style="display:flex; gap:10px; flex-wrap:wrap; align-items:center;">
            ${
              IN_STUDIO
                ? `<button class="quiet-btn" id="btn-push-to-orch-review">送入待确认引擎</button>
                   <button class="primary-btn" id="btn-push-to-orch">✦ 送入制作并启动编排 →</button>`
                : `<span class="panel-hint" style="font-size:12px;">请通过 Studio 统一工作台访问，即可送入制作排程（L2）</span>
                   <button class="quiet-btn" id="btn-push-to-orch-review" disabled title="需通过 Studio 工作台访问">送入待确认引擎</button>
                   <button class="primary-btn" id="btn-push-to-orch" disabled title="需通过 Studio 工作台访问">✦ 送入制作并启动编排 →</button>`
            }
          </div>
        </div>
      `
      : `
        <div class="signoff-bar" style="flex-wrap:wrap;">
          <input id="signoff-approver" class="input" value="${esc(s.signoff?.approved_by || "human_director")}" placeholder="签批人" style="max-width:150px;" title="签批人署名（写入 manifest.json 与豁免凭证）" />
          <input id="signoff-note" class="input" placeholder="定稿备注（可选）" style="flex:1; min-width:200px;" />
          <button class="primary-btn" id="btn-freeze-signoff">✦ 确认定稿并导出</button>
        </div>
      `;

    const shaShort = s.frozen_canonical_sha256 ? s.frozen_canonical_sha256.slice(0, 12) : "";

    container.innerHTML = `
      <div class="table-section" style="max-width:860px;">
        <div class="stage-bar">
          <div class="stage-bar-left">
            <h2>${isFrozen ? "已定稿导出" : "确认定稿"}</h2>
            ${
              isFrozen && shaShort
                ? `<button type="button" class="sha-pill" id="btn-copy-sha" title="点击复制完整规范化 SHA-256 摘要：${esc(s.frozen_canonical_sha256)}">SHA ${esc(shaShort)}…</button>`
                : ""
            }
          </div>
          <div class="stage-bar-tools">
            <button class="quiet-btn" data-open-design-boards title="看当前方案的白板设计图">看白板设计图</button>
            ${copyPack.totalCount ? `<button class="quiet-btn" id="btn-step5-copywriting">文案与角色名册</button>` : ""}
            <button class="quiet-btn gold-outline" id="btn-step5-requirements">具体要求（${requirementTotalCount(s)} 条）</button>
            <button class="quiet-btn" id="btn-open-adr">决策记录 (${(rev.adr_summaries || []).length})</button>
          </div>
        </div>

        <div class="game-card gold-card signoff-card">
          <div class="pitch-head">
            <div class="pitch-head-left">
              <span class="ds-badge">游戏速览 · ${esc(s.spec_version)}</span>
              ${devHoursBadgeHtml(s, rev.target_dev_hours)}
              ${s.parent_version ? `<span class="panel-hint">继承自 ${esc(s.parent_version)}</span>` : ""}
            </div>
            <div class="pitch-head-right">
              <span class="sev-pill ${alignStatus === "CONFIRMED" ? "ok" : "soft"}">${alignStatus === "CONFIRMED" ? "✓ 信息已对齐" : "待你核对"}</span>
            </div>
          </div>
          <p class="signoff-pitch">${esc(finalPitchShow)}</p>
          ${promiseShow ? `<p class="pitch-promise"><span class="pitch-promise-label">核心体验</span>${esc(promiseShow)}</p>` : ""}
          ${rev.commercial_positioning ? `<p class="pitch-promise"><span class="pitch-promise-label">商业定位</span>${esc(shortText(humanizeText(rev.commercial_positioning), 160))}</p>` : ""}
          <div class="pitch-align-bar">
            <span class="pitch-align-question">${
              alignStatus === "CONFIRMED" ? "已确认：这就是你要做的游戏。" : "最后对一下：这是你想做的游戏吗？"
            }</span>
            <div class="pitch-align-actions">
              ${alignStatus !== "CONFIRMED" ? `<button class="quiet-btn gold-outline" id="btn-step5-align-confirm">✓ 对，就是这个</button>` : ""}
            </div>
          </div>
          ${countsBarHtml}
          ${diffSummaryHtml}
          ${fuseWaiverHtml}
          <div class="signoff-echo-grid">${echoBrief}</div>
          ${sparks}
          ${normalBacklogHtml}
          ${actionBarHtml}
        </div>
      </div>
    `;

    $("btn-open-adr").onclick = () => openArchiveDrawer("adr");
    $("btn-step5-requirements").onclick = () => {
      playTone("pick");
      openRequirementsModal("all");
    };
    const s5CopyBtn = $("btn-step5-copywriting");
    if (s5CopyBtn) {
      s5CopyBtn.onclick = () => {
        playTone("pick");
        openCopywritingModal();
      };
    }
    const copyShaBtn = $("btn-copy-sha");
    if (copyShaBtn && s.frozen_canonical_sha256) {
      copyShaBtn.onclick = async () => {
        try {
          await navigator.clipboard.writeText(s.frozen_canonical_sha256);
          toast("已复制冻结包 SHA-256 摘要", "ok");
        } catch (_) {
          toast(`摘要：${s.frozen_canonical_sha256}`, "");
        }
      };
    }
    const step5AlignBtn = $("btn-step5-align-confirm");
    if (step5AlignBtn) {
      step5AlignBtn.onclick = async () => {
        step5AlignBtn.disabled = true;
        playTone("pick");
        try {
          const data = await api("POST", `/api/projects/${encodeURIComponent(s.project_id)}/alignment`, {
            action: "confirm",
          });
          applySessionPayload(data, { autoFollowStage: false });
          toast("已记录：游戏速览与你的想法一致", "ok");
        } catch (err) {
          step5AlignBtn.disabled = false;
          toast(err.message, "err");
        }
      };
    }

    container.querySelectorAll("[data-spark]").forEach((btn) => {
      btn.onclick = async () => {
        playTone("pick");
        try {
          const data = await api("POST", `/api/projects/${encodeURIComponent(s.project_id)}/step5/adopt-spark`, {
            idea_id: btn.dataset.spark,
            adopted: btn.dataset.adopted !== "1",
          });
          applySessionPayload(data, { autoFollowStage: false });
        } catch (err) {
          toast(err.message, "err");
        }
      };
    });

    const freezeBtn = $("btn-freeze-signoff");
    if (freezeBtn) {
      freezeBtn.onclick = async () => {
        freezeBtn.disabled = true;
        playTone("stamp");
        try {
          const approver = ($("signoff-approver")?.value || "").trim() || "human_director";
          let noteText = ($("signoff-note")?.value || "").trim();
          const waiveChecked = Boolean($("signoff-waive-symbols")?.checked);
          if (waiveChecked && !noteText.includes("[WAIVE_STEP4_SYMBOLS]")) {
            noteText = noteText ? `${noteText} [WAIVE_STEP4_SYMBOLS]` : "[WAIVE_STEP4_SYMBOLS]";
          }
          const data = await api("POST", `/api/projects/${encodeURIComponent(s.project_id)}/step5/freeze`, {
            approved_by: approver,
            note: noteText,
          });
          await refreshProjectsList();
          applySessionPayload(data, { autoFollowStage: true });
          toast(`已定稿并导出设计包 ${data.session.spec_version}`, "ok");
        } catch (err) {
          freezeBtn.disabled = false;
          toast(err.message, "err");
        }
      };
    }

    const bundleBtn = $("btn-view-bundle");
    if (bundleBtn) bundleBtn.onclick = () => openHandoffFilesDrawer();
    const deltaBtn = $("btn-open-delta");
    if (deltaBtn) deltaBtn.onclick = () => openDeltaRfcModal();
    const pushToOrch = async ({ autoStart, triggerBtn, idleLabel }) => {
      if (!IN_STUDIO) {
        toast("请通过 Studio 统一工作台访问以送入制作排程", "err");
        return;
      }
      triggerBtn.disabled = true;
      triggerBtn.textContent = autoStart ? "正在送入并启动编排…" : "正在送入制作…";
      playTone("fuse");
      try {
        const res = await studioApi("POST", "/api/studio/handoff-to-orchestrator", {
          project_id: s.project_id,
          handoff_dir: s.frozen_handoff_dir || "",
          auto_start: Boolean(autoStart),
        });
        notifyStudio("studio:pushed-to-orchestrator", {
          project_id: res.project_id,
          spec_version: res.spec_version,
          load_mode: res.load_mode,
          auto_started: Boolean(res.auto_started),
          dispatched_groups: res.dispatched_groups || [],
          l3_loaded: res.l3_loaded,
          l3_configured: res.l3_configured,
          l3_error: res.l3_error || "",
          scenario_approval_required: Boolean(res.scenario_approval_required),
          dispatch_blockers: res.dispatch_blockers || [],
          dispatch_job_id: res.dispatch_job_id || "",
        });
        const blockers = Array.isArray(res.dispatch_blockers)
          ? res.dispatch_blockers
              .map((b) => (typeof b === "string" ? b : (b?.message || b?.reason || b?.code || JSON.stringify(b))))
              .filter(Boolean)
          : (res.dispatch_blockers && typeof res.dispatch_blockers === "object"
              ? Object.entries(res.dispatch_blockers).map(([k, v]) => `${k}: ${typeof v === "string" ? v : (v?.message || JSON.stringify(v))}`)
              : []);
        const dispGroups = Array.isArray(res.dispatched_groups) ? res.dispatched_groups : [];
        const dispMsg = dispGroups.length ? `，已派发 ${dispGroups.join("、")}` : "";

        if (res.l3_loaded === false && res.l3_configured !== false) {
          toast(`已送入第二层（${res.spec_version || ""}），但执行层尚未加载该项目：${res.l3_error || "执行层尚未加载该项目"}`, "err");
        } else if (res.scenario_approval_required) {
          const blkText = blockers.length ? `（阻塞项：${blockers.slice(0, 2).join("；")}）` : "";
          toast(`已送入第二层（${res.spec_version || ""}），需先在制作排程完成 G2 验收场景审批后才会开始生产${blkText}`, "err");
        } else if (blockers.length > 0) {
          toast(`已送入第二层（${res.spec_version || ""}），但派发受阻：${blockers.slice(0, 3).join("；")}`, "err");
        } else if (res.dispatch_job_id) {
          toast(`已提交编排派发任务（${String(res.dispatch_job_id).slice(0, 8)}），正在后台准备...`, "ok");
        } else if (res.auto_started) {
          toast(`已启动第二层编排（${res.spec_version || ""}${dispMsg}）`, "ok");
        } else {
          toast(`已送入制作排程（${res.spec_version || ""}），请确认引擎方案`, "ok");
        }
      } catch (err) {
        toast(err.message, "err");
      } finally {
        triggerBtn.disabled = false;
        triggerBtn.textContent = idleLabel;
      }
    };
    const pushBtn = $("btn-push-to-orch");
    if (pushBtn) {
      pushBtn.onclick = () => pushToOrch({ autoStart: true, triggerBtn: pushBtn, idleLabel: "✦ 送入制作并启动编排 →" });
    }
    const pushReviewBtn = $("btn-push-to-orch-review");
    if (pushReviewBtn) {
      pushReviewBtn.onclick = () => pushToOrch({ autoStart: false, triggerBtn: pushReviewBtn, idleLabel: "送入待确认引擎" });
    }
  }

  /* ---------------- 右侧项目记录抽屉 & 详情弹层 ---------------- */
  function openArchiveDrawer(initialTab = "boundary") {
    const s = state.session;
    if (!s) return;
    $("drawer-title").textContent = "项目记录";
    $("drawer-subtitle").textContent = `${s.project_name || s.project_id} · ${s.spec_version}`;

    const tabs = [
      { id: "boundary", label: "背景与锚点" },
      { id: "tree", label: "设计大纲" },
      { id: "adr", label: `决策记录 (${(s.adr_entries || []).length})` },
      { id: "canon", label: `核心设定 (${(s.canon_entries || []).length})` },
      { id: "notes", label: `我的发言 (${(s.human_notes || []).length})` },
      { id: "backlog", label: `灵感与版本 (${(s.backlog_ideas || []).length})` },
    ];
    const tabsEl = $("drawer-tabs");
    tabsEl.innerHTML = "";
    tabs.forEach((t) => {
      const b = document.createElement("button");
      b.className = `dtab${t.id === initialTab ? " active" : ""}`;
      b.textContent = t.label;
      b.onclick = () => {
        tabsEl.querySelectorAll(".dtab").forEach((x) => x.classList.remove("active"));
        b.classList.add("active");
        renderDrawerTab(t.id);
      };
      tabsEl.appendChild(b);
    });
    renderDrawerTab(initialTab);
    $("drawer-backdrop").classList.remove("hidden");
    $("side-drawer").classList.remove("hidden");
  }

  async function renderDrawerTab(tabId) {
    const body = $("drawer-body");
    const s = state.session;
    if (tabId === "boundary") {
      const b = s.boundary || {};
      const ps = activePillarState();
      const dead = ps ? ps.cards.filter((c) => c.destroyed_by_guard) : [];
      const anchors = b.explicit_anchors || [];
      const openSlots = b.open_slots_for_step1 || [];
      body.innerHTML = `
        <div class="kv-card"><div class="k">你的原始想法</div><div class="v">${esc(b.seed_idea)}</div></div>
        <div class="kv-card"><div class="k">项目设定</div><div class="v">
          规模：${esc(SCOPE_ZH[b.scope_tier] || b.scope_tier)}<br/>
          ${formatDevHours(b.target_dev_hours) ? `规定工期：${esc(formatDevHours(b.target_dev_hours))} 小时<br/>` : ""}
          优先方向：${(b.lead_pillars || []).map((x) => PILLAR_ZH[x] || x).join(" > ")}<br/>
          叙事浓度：${esc(NARRATIVE_WEIGHT_ZH[b.narrative_weight_tier] || b.narrative_weight_tier || "-")}<br/>
          创意方式：${esc(IDEATION_ZH[b.ideation_mode] || b.ideation_mode)} · ${b.input_mode === "form" ? "表单模式" : "自然语言模式"}
          ${b.preferred_engine_plugin ? `<br/>目标引擎插件：<code>${esc(b.preferred_engine_plugin)}</code>` : ""}
          ${b.reference_or_parent_project ? `<br/>参考/延续项目：${esc(b.reference_or_parent_project)}` : ""}
        </div></div>
        ${b.negatives && b.negatives.length ? `<div class="kv-card"><div class="k">你提到的避坑要求（${b.negatives.length}）</div><div class="v">${b.negatives.map((n) => `• ${esc(n)}`).join("<br/>")}</div></div>` : ""}
        ${
          anchors.length
            ? `<div class="kv-card" style="border-color:var(--gold-border-soft);"><div class="k" style="color:var(--gold);">原文提炼的显式锚点（${anchors.length}）</div><div class="v">${anchors
                .map((a) => `• <b>${esc(humanizeText(a.key))}</b>：${esc(humanizeText(a.value))}${a.source_quote ? `<br/><span style="color:var(--text-muted); font-size:11.5px;">　原文：「${esc(a.source_quote)}」</span>` : ""}`)
                .join("<br/>")}</div></div>`
            : ""
        }
        ${openSlots.length ? `<div class="kv-card"><div class="k">留给 Step 1 自由发挥的开放槽位</div><div class="v">${openSlots.map((sl) => `• ${esc(humanizeText(sl))}`).join("<br/>")}</div></div>` : ""}
        <div class="kv-card"><div class="k">系统自动筛掉的不合适方案（${dead.length} 个）</div><div class="v">${
          dead.length ? dead.map((c) => `• 「${esc(c.title)}」${esc(c.screen_note)}`).join("<br/>") : "本轮没有被筛掉的方案"
        }</div></div>
      `;
    } else if (tabId === "tree") {
      const skel = s.step2.frozen_skeleton || s.step2.current_skeleton;
      const sysRows = skel
        ? skel.systems
            .map(
              (x) =>
                `• <b>${esc(x.title || x.name || "未命名系统")}</b> <span class="ac-id-code">${esc(x.sys_id)}</span>：${esc(
                  stripLegacyMergeNote(humanizeText(x.brief_goal || x.summary || x.player_feeling || ""))
                )}`
            )
            .join("<br/>") || "暂无"
        : "暂无";
      const regionRows = skel
        ? skel.world_regions
            .map((w) => {
              const leaves = (w.leaves || []).map((l) => esc(l.title || l.scene_id)).join("、");
              const desc = humanizeText(w.shared_kit_summary || w.atmosphere || w.summary || "");
              return `• <b>${esc(w.title || w.name || "未命名区域")}</b>${desc ? `：${esc(desc)}` : ""}${
                leaves ? `<br/><span style="color:var(--text-muted);">　场景：${leaves}</span>` : ""
              }`;
            })
            .join("<br/>") || "暂无"
        : "暂无";
      const pb = skel?.pillar_brief;
      const pbCard =
        pb && pb.statements?.length
          ? `<div class="kv-card" style="border-color:var(--gold-border-soft);"><div class="k" style="color:var(--gold);">开局定调备忘 · ${esc(PILLAR_ZH[pb.pillar] || pb.pillar)}</div><div class="v">${pb.statements.map((st) => `• ${esc(humanizeText(st))}`).join("<br/>")}</div></div>`
          : "";
      const root = skel?.root || {};
      const entitiesCard = (root.shared_entities || []).length
        ? `<div class="kv-card"><div class="k">共享实体（${root.shared_entities.length}）</div><div class="v">${root.shared_entities
            .map((e) => `• <b>${esc(e.name || e.entity_id)}</b>${e.role_summary ? `：${esc(humanizeText(e.role_summary))}` : ""}`)
            .join("<br/>")}</div></div>`
        : "";
      const gcCards = [
        formatGlobalConstraintsBlock("全局玩法规则", root.system_global_constraints),
        formatGlobalConstraintsBlock("全局叙事规则", root.narrative_global_constraints),
        formatGlobalConstraintsBlock("全局美术规则", root.art_global_constraints),
        formatGlobalConstraintsBlock("全局音频规则", root.audio_global_constraints),
      ].join("");
      const matrix = s.step3?.system_interaction_matrix || [];
      const matrixCard = matrix.length
        ? `<div class="kv-card"><div class="k">跨系统并发仲裁矩阵（${matrix.length}）</div><div class="v">${matrix
            .map((m) => `• <b>${(m.pair || []).map((x) => esc(targetLabel(x))).join(" ⇄ ")}</b>：${esc(humanizeText(m.concurrent_trigger))} → ${esc(humanizeText(m.resolution_rule))}`)
            .join("<br/>")}</div></div>`
        : "";
      body.innerHTML = skel
        ? `
          <div class="kv-card"><div class="k">大纲版本 ${esc(skel.version)}</div><div class="v">核心系统 ${skel.systems.length} 个 · 场景区域 ${skel.world_regions.length} 个${root.commercial_positioning ? `<br/>商业定位：${esc(humanizeText(root.commercial_positioning))}` : ""}</div></div>
          ${pbCard}
          <div class="kv-card"><div class="k">核心系统</div><div class="v">${sysRows}</div></div>
          <div class="kv-card"><div class="k">场景区域</div><div class="v">${regionRows}</div></div>
          ${entitiesCard}
          ${gcCards}
          ${formatSymbolRegistryHtml(skel.symbol_registry)}
          ${matrixCard}
        `
        : `<div class="panel-hint">选完创意方向后，这里会展示完整的设计大纲。</div>`;
    } else if (tabId === "adr") {
      body.innerHTML = (s.adr_entries || []).length
        ? s.adr_entries
            .map(
              (a, idx) => `
                <div class="kv-card">
                  <div class="k">${esc(adrTriggerLabel(a.trigger))} · 决策 ${idx + 1} ${a.status === "SUPERSEDED" ? "(已替代)" : ""}</div>
                  <div class="v"><b>最终决定：</b>${esc(humanizeText(a.decision))}<br/><b>为什么这样定：</b>${esc(humanizeText(a.rationale))}${
                (a.impacted_refs || []).length
                  ? `<div style="margin-top:6px;" class="ds-chips">${a.impacted_refs.map((r) => `<span class="opinion-target-chip">${esc(targetLabel(r))}</span>`).join("")}</div>`
                  : ""
              }</div>
                </div>
              `
            )
            .join("")
        : `<div class="panel-hint">暂无重要决策记录。</div>`;
    } else if (tabId === "canon") {
      body.innerHTML = (s.canon_entries || []).length
        ? s.canon_entries
            .map(
              (c) =>
                `<div class="kv-card"><div class="k">${esc(c.name)}${c.category ? ` · ${esc(c.category)}` : ""}</div><div class="v">${c.immutable_facts.map((f) => `• ${esc(f)}`).join("<br/>")}</div></div>`
            )
            .join("")
        : `<div class="panel-hint">暂无核心世界观设定。</div>`;
    } else if (tabId === "notes") {
      body.innerHTML = `
        <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:10px;">
          <span class="panel-hint">待带入 ${openHumanNotesOf(s).length} 条 · 共 ${(s.human_notes || []).length} 条发言</span>
          <button type="button" class="quiet-btn btn-xs" id="drawer-add-note">✎ 写一条新发言</button>
        </div>
        ${humanNotesHtml(0, "all")}
      `;
      const addBtn = $("drawer-add-note");
      if (addBtn) {
        addBtn.onclick = () => {
          closeDrawer();
          openHumanNotePanelWithTarget("auto");
        };
      }
      body.querySelectorAll("[data-del-note]").forEach((btn) => {
        btn.onclick = async () => {
          await deleteHumanNote(btn.dataset.delNote);
          renderDrawerTab("notes");
        };
      });
    } else if (tabId === "backlog") {
      const sparks = (s.backlog_ideas || []).filter((b) => b.kind === "GOLDEN_SPARK");
      const normals = (s.backlog_ideas || []).filter((b) => b.kind !== "GOLDEN_SPARK");
      body.innerHTML = `
        ${renderDiffSummaryCard(s.last_diff_summary)}
        <div class="kv-card" style="border-color:var(--gold-border-soft);"><div class="k" style="color:var(--gold);">★ 超体量高光提案（${sparks.length}）</div><div class="v">${
          sparks.length
            ? sparks.map((b) => `• ${b.adopted_by_human ? "<b>[已加入本版]</b> " : ""}${esc(humanizeText(b.text))}${b.scope_cost ? `（${esc(b.scope_cost)}）` : ""}`).join("<br/>")
            : "暂无高光提案"
        }</div></div>
        <div class="kv-card"><div class="k">普通旁路备忘（${normals.length}）</div><div class="v">${
          normals.length ? normals.map((b) => `• ${esc(humanizeText(b.text))}`).join("<br/>") : "暂无旁路备忘"
        }</div></div>
      `;
    }
  }

  async function openHandoffFilesDrawer() {
    const s = state.session;
    $("drawer-title").textContent = `已导出设计包 · ${s.spec_version}`;
    $("drawer-subtitle").textContent = s.frozen_handoff_dir || "";
    $("drawer-tabs").innerHTML = "";
    $("drawer-body").innerHTML = `<div class="panel-hint">正在读取文件…</div>`;
    $("drawer-backdrop").classList.remove("hidden");
    $("side-drawer").classList.remove("hidden");
    const res = await api("GET", `/api/projects/${encodeURIComponent(s.project_id)}/handoff-files`);
    $("drawer-body").innerHTML = (res.files || [])
      .map((f) => `<details class="kv-card"><summary style="cursor:pointer; color:var(--gold); font-size:12.5px;">${esc(f.path)} (${f.size} B)</summary><pre class="code-block" style="margin-top:10px;">${esc(f.content)}</pre></details>`)
      .join("");
  }

  function hasRfcV2Fields(obj) {
    if (!obj || typeof obj !== "object") return false;
    return (
      obj.schema_version === "change_request/v2" ||
      Boolean(obj.escalation_context) ||
      Boolean(obj.capability_boundary) ||
      (Array.isArray(obj.proven_capabilities) && obj.proven_capabilities.length > 0) ||
      (Array.isArray(obj.unachievable_or_conflicting) && obj.unachievable_or_conflicting.length > 0) ||
      (Array.isArray(obj.l2_adjustment_history) && obj.l2_adjustment_history.length > 0) ||
      (Array.isArray(obj.recommended_l1_options) && obj.recommended_l1_options.length > 0)
    );
  }

  function renderRfcV2CapabilityHtml(v2) {
    if (!hasRfcV2Fields(v2)) return "";
    const proven = Array.isArray(v2.proven_capabilities) ? v2.proven_capabilities : [];
    const unachievable = Array.isArray(v2.unachievable_or_conflicting) ? v2.unachievable_or_conflicting : [];
    const boundary = v2.capability_boundary || {};
    const works = Array.isArray(boundary.what_works_reliably) ? boundary.what_works_reliably : [];
    const fails = Array.isArray(boundary.what_fails_reliably) ? boundary.what_fails_reliably : [];
    const adjHist = Array.isArray(v2.l2_adjustment_history) ? v2.l2_adjustment_history : [];
    const options = Array.isArray(v2.recommended_l1_options) ? v2.recommended_l1_options : [];
    const escCtx = v2.escalation_context || null;

    const provenGrouped = { seam_verified: [], solo_and_merged: [], solo_only: [] };
    proven.forEach((p) => {
      const sc = p.verified_scope || "solo_only";
      (provenGrouped[sc] = provenGrouped[sc] || []).push(p);
    });

    const provenLines = Object.entries(provenGrouped)
      .filter(([, arr]) => arr.length)
      .map(
        ([sc, arr]) =>
          `<div><b>${esc(CAP_SCOPE_ZH[sc] || sc)}：</b>${arr
            .map((p) => `<code>${esc(p.req_id || p.task_id || "")}</code>${p.summary ? ` ${esc(shortText(p.summary, 42))}` : ""}`)
            .join("、")}</div>`
      )
      .join("");

    const failLines = unachievable
      .map(
        (u) =>
          `<div>• <code>${esc(u.req_id || u.clause_id || u.scope_id || "冲突项")}</code>：${esc(humanizeText(u.reason || u.summary || u.message || JSON.stringify(u)))}</div>`
      )
      .join("");

    const optionsHtml = options.length
      ? `
        <div>
          <div class="opinion-kicker" style="margin-bottom:5px;">L2 推荐修订方案（点击直接填入「打算怎么改」）</div>
          <div class="rfc-option-list">
            ${options
              .map((rawOpt, idx) => {
                const opt = typeof rawOpt === "string" ? { label: rawOpt, requested_delta: rawOpt } : (rawOpt || {});
                const label = opt.label || opt.title || `方案 ${idx + 1}`;
                const desc = opt.requested_delta || opt.description || opt.summary || label;
                const trade = opt.tradeoff ? ` · 代价：${opt.tradeoff}` : "";
                return `<button type="button" class="rfc-option-btn" data-rfc-opt="${idx}"><strong>${esc(label)}</strong><div>${esc(desc)}${esc(trade)}</div></button>`;
              })
              .join("")}
          </div>
        </div>
      `
      : "";

    return `
      <div class="rfc-v2-panel">
        <div class="pitch-head">
          <span class="ds-badge">执行层能力边界报告 · change_request/v2</span>
          ${escCtx?.failed_scope || escCtx?.scope_id ? `<span class="ac-id-code">受阻域：${esc(escCtx.failed_scope || escCtx.scope_id)}</span>` : ""}
        </div>
        <div class="rfc-cap-cols">
          <div class="rfc-cap-box ok">
            <div class="opinion-kicker" style="color:var(--ok);">✓ 已证实能做到（保留基线）</div>
            ${provenLines || ""}
            ${works.length ? `<div>${works.map((w) => `• ${esc(humanizeText(w))}`).join("<br/>")}</div>` : ""}
            ${!provenLines && !works.length ? `<span class="panel-hint">暂无已证实条目</span>` : ""}
          </div>
          <div class="rfc-cap-box danger">
            <div class="opinion-kicker" style="color:#eb9d8f;">✕ 反复受阻 / 无法兼得</div>
            ${failLines || ""}
            ${fails.length ? `<div>${fails.map((f) => `• ${esc(humanizeText(f))}`).join("<br/>")}</div>` : ""}
            ${!failLines && !fails.length ? `<span class="panel-hint">见下方问题描述</span>` : ""}
          </div>
        </div>
        ${
          adjHist.length
            ? `<details class="opinion-more"><summary>查看 L2 已尝试的调标记录（${adjHist.length} 次）</summary><div class="opinion-more-body">${adjHist
                .map((h) => `• ${esc(h.ccr_id || h.clause_id || "调标")}：${esc(humanizeText(h.summary || h.reason || JSON.stringify(h)))}`)
                .join("<br/>")}</div></details>`
            : ""
        }
        ${optionsHtml}
      </div>
    `;
  }

  function openDeltaRfcModal(prefill = null) {
    const s = state.session;
    const allReqs = [];
    const reqsByDiscipline = {};
    for (const d of ["system", "narrative", "art", "audio"]) {
      for (const item of s.step3?.reduced_requirements?.[d]?.stage_deliverables || []) {
        const rid = String(item?.req_id || "").trim();
        if (!rid) continue;
        allReqs.push(rid);
        if (!reqsByDiscipline[d]) reqsByDiscipline[d] = rid;
      }
    }
    const defaultImpact =
      [reqsByDiscipline.system, reqsByDiscipline.audio].filter(Boolean).join(", ") ||
      allReqs.slice(0, 2).join(", ");
    let v2Payload = prefill && hasRfcV2Fields(prefill) ? { ...prefill } : null;

    const rfcIdVal = prefill?.request_id || `CR-${Date.now().toString().slice(-6)}`;
    const rfcTierVal = prefill?.delta_tier || "TIER_A_LOCAL_TUNING";
    const rfcReqsVal = Array.isArray(prefill?.impacted_req_ids)
      ? prefill.impacted_req_ids.join(", ")
      : prefill?.impacted_req_ids || defaultImpact;
    const rfcProbVal = prefill?.problem_statement || "";
    const rfcDeltaVal = prefill?.requested_delta || "";
    const rfcSourceVal = DELTA_SOURCE_ZH[prefill?.trigger_source] ? prefill.trigger_source : "playtest_feedback";

    const sourceOptionsHtml = Object.entries(DELTA_SOURCE_ZH)
      .map(([k, label]) => `<option value="${k}" ${rfcSourceVal === k ? "selected" : ""}>${esc(label)}</option>`)
      .join("");

    openModal(
      prefill ? `修改需求 · ${rfcIdVal}` : "基于当前版本做局部修改",
      `在 ${s.spec_version} 基础上定向调整部分内容，自动生成新版并对比改动（支持 change_request/v1 与 v2）`,
      `
        <details class="opinion-more" style="margin-bottom:10px;">
          <summary>导入 L2 导出的变更单 JSON（change_request/v2）</summary>
          <div class="opinion-more-body" style="display:flex; flex-direction:column; gap:8px;">
            <textarea id="rfc-import-raw" class="input" rows="4" placeholder='粘贴 L2 导出的 change_request JSON，将自动解析能力边界与推荐修订方案'></textarea>
            <div style="display:flex; justify-content:flex-end;">
              <button type="button" class="quiet-btn gold-outline btn-xs" id="btn-rfc-import-apply">解析并填入表单</button>
            </div>
          </div>
        </details>
        <div id="rfc-v2-slot">${renderRfcV2CapabilityHtml(v2Payload)}</div>
        <div class="field-grid">
          <div class="field"><label>修改编号</label><input id="rfc-id" class="input" value="${esc(rfcIdVal)}" /></div>
          <div class="field">
            <label>触发来源</label>
            <select id="rfc-source" class="select-box">${sourceOptionsHtml}</select>
          </div>
          <div class="field full">
            <label>修改范围</label>
            <select id="rfc-tier" class="select-box">
              <option value="TIER_A_LOCAL_TUNING" ${rfcTierVal === "TIER_A_LOCAL_TUNING" ? "selected" : ""}>小幅微调（直接修改对应模块并出新版）</option>
              <option value="TIER_B_CHAPTER_EXTEND" ${rfcTierVal === "TIER_B_CHAPTER_EXTEND" ? "selected" : ""}>新增章节/内容扩展</option>
              <option value="TIER_C_CORE_PIVOT" ${rfcTierVal === "TIER_C_CORE_PIVOT" ? "selected" : ""}>大改核心方向</option>
            </select>
          </div>
          <div class="field full">
            <label>涉及的任务编号（点击下方标签可快速勾选）</label>
            <input id="rfc-reqs" class="input" value="${esc(rfcReqsVal)}" placeholder="${allReqs.length ? "点击下方标签，或输入受影响的需求编号（逗号分隔）" : "输入受影响的需求编号（逗号分隔）"}" />
            ${
              allReqs.length
                ? `<div class="rfc-req-picker" id="rfc-req-picker">${allReqs
                    .map((rid) => `<button type="button" class="rfc-req-chip" data-rfc-pick="${esc(rid)}">${esc(rid)}</button>`)
                    .join("")}</div>`
                : ""
            }
          </div>
          <div class="field full"><label>发现了什么问题</label><textarea id="rfc-prob" class="input" rows="2" placeholder="描述当前版本暴露的具体问题或试玩反馈">${esc(rfcProbVal)}</textarea></div>
          <div class="field full"><label>打算怎么改</label><textarea id="rfc-delta" class="input" rows="3" placeholder="说明希望如何调整需求或验收标准">${esc(rfcDeltaVal)}</textarea></div>
        </div>
        <div class="form-footer">
          <span class="panel-hint" id="rfc-schema-hint">${v2Payload ? "将携带 change_request/v2 能力边界基线提交" : "小幅微调会自动更新对应文档并生成对比清单"}</span>
          <button class="primary-btn" id="btn-submit-rfc">生成新版本 →</button>
        </div>
      `,
      { wide: true }
    );

    const syncReqChips = () => {
      const picked = new Set(
        ($("rfc-reqs")?.value || "")
          .split(/[，,\s]+/)
          .map((x) => x.trim())
          .filter(Boolean)
      );
      document.querySelectorAll("[data-rfc-pick]").forEach((btn) => {
        btn.classList.toggle("picked", picked.has(btn.dataset.rfcPick));
      });
    };
    const bindV2OptionButtons = () => {
      const opts = Array.isArray(v2Payload?.recommended_l1_options) ? v2Payload.recommended_l1_options : [];
      document.querySelectorAll("[data-rfc-opt]").forEach((btn) => {
        btn.onclick = () => {
          const rawOpt = opts[Number(btn.dataset.rfcOpt)];
          if (!rawOpt) return;
          const opt = typeof rawOpt === "string" ? { label: rawOpt, requested_delta: rawOpt } : rawOpt;
          const deltaText = opt.requested_delta || opt.description || opt.summary || opt.label || "";
          if (deltaText && $("rfc-delta")) $("rfc-delta").value = deltaText;
          if (opt.delta_tier && $("rfc-tier")) $("rfc-tier").value = opt.delta_tier;
          playTone("pick");
          toast("已按推荐方案填入修改内容", "ok");
        };
      });
    };
    syncReqChips();
    bindV2OptionButtons();

    const reqsInput = $("rfc-reqs");
    if (reqsInput) reqsInput.oninput = syncReqChips;
    document.querySelectorAll("[data-rfc-pick]").forEach((btn) => {
      btn.onclick = () => {
        const rid = btn.dataset.rfcPick;
        const cur = ($("rfc-reqs")?.value || "")
          .split(/[，,\s]+/)
          .map((x) => x.trim())
          .filter(Boolean);
        const next = cur.includes(rid) ? cur.filter((x) => x !== rid) : [...cur, rid];
        if ($("rfc-reqs")) $("rfc-reqs").value = next.join(", ");
        syncReqChips();
      };
    });

    const importBtn = $("btn-rfc-import-apply");
    if (importBtn) {
      importBtn.onclick = () => {
        const raw = ($("rfc-import-raw")?.value || "").trim();
        if (!raw) {
          toast("请先粘贴变更单 JSON 内容", "");
          return;
        }
        try {
          const parsed = JSON.parse(raw);
          if (!parsed || typeof parsed !== "object") throw new Error("需要 JSON 对象");
          const rfcIdEl = $("rfc-id");
          if (parsed.request_id && rfcIdEl) rfcIdEl.value = parsed.request_id;
          const rfcSourceEl = $("rfc-source");
          if (parsed.trigger_source && DELTA_SOURCE_ZH[parsed.trigger_source] && rfcSourceEl) {
            rfcSourceEl.value = parsed.trigger_source;
          }
          const rfcTierEl = $("rfc-tier");
          if (parsed.delta_tier && rfcTierEl) rfcTierEl.value = parsed.delta_tier;
          const rfcReqsEl = $("rfc-reqs");
          if (Array.isArray(parsed.impacted_req_ids) && rfcReqsEl) {
            rfcReqsEl.value = parsed.impacted_req_ids.join(", ");
            syncReqChips();
          }
          const rfcProbEl = $("rfc-prob");
          if (parsed.problem_statement && rfcProbEl) rfcProbEl.value = parsed.problem_statement;
          const rfcDeltaEl = $("rfc-delta");
          if (parsed.requested_delta && rfcDeltaEl) rfcDeltaEl.value = parsed.requested_delta;
          v2Payload = hasRfcV2Fields(parsed) ? parsed : null;
          if ($("rfc-v2-slot")) $("rfc-v2-slot").innerHTML = renderRfcV2CapabilityHtml(v2Payload);
          if ($("rfc-schema-hint")) {
            $("rfc-schema-hint").textContent = v2Payload
              ? "已解析 change_request/v2，提交时将保留完整能力边界基线"
              : "已导入变更单字段";
          }
          bindV2OptionButtons();
          toast("变更单已解析并填入表单", "ok");
        } catch (err) {
          toast(`JSON 解析失败：${err.message}`, "err");
        }
      };
    }

    const submitRfcBtn = $("btn-submit-rfc");
    if (submitRfcBtn) {
      submitRfcBtn.onclick = async () => {
        const reqs = ($("rfc-reqs")?.value || "").split(/[，,\s]+/).map((x) => x.trim()).filter(Boolean);
        const body = {
          schema_version: v2Payload ? "change_request/v2" : "change_request/v1",
          request_id: ($("rfc-id")?.value || "").trim(),
          base_spec_version: s.spec_version,
          trigger_source: $("rfc-source")?.value || rfcSourceVal,
          delta_tier: $("rfc-tier")?.value || "TIER_A_LOCAL_TUNING",
          impacted_req_ids: reqs,
          problem_statement: ($("rfc-prob")?.value || "").trim(),
          requested_delta: ($("rfc-delta")?.value || "").trim(),
        };
        if (v2Payload) {
          if (v2Payload.escalation_context) body.escalation_context = v2Payload.escalation_context;
          if (Array.isArray(v2Payload.proven_capabilities)) body.proven_capabilities = v2Payload.proven_capabilities;
          if (Array.isArray(v2Payload.unachievable_or_conflicting)) body.unachievable_or_conflicting = v2Payload.unachievable_or_conflicting;
          if (v2Payload.capability_boundary) body.capability_boundary = v2Payload.capability_boundary;
          if (Array.isArray(v2Payload.l2_adjustment_history)) body.l2_adjustment_history = v2Payload.l2_adjustment_history;
          if (Array.isArray(v2Payload.recommended_l1_options)) body.recommended_l1_options = v2Payload.recommended_l1_options;
        }
        submitRfcBtn.disabled = true;
        try {
          const data = await api("POST", `/api/projects/${encodeURIComponent(s.project_id)}/delta-rfc`, body);
          closeModal();
          await refreshProjectsList();
          applySessionPayload(data, { autoFollowStage: true });
          toast(`已生成新版本 ${data.session.spec_version}，请确认定稿`, "ok");
        } catch (err) {
          if (submitRfcBtn.isConnected) submitRfcBtn.disabled = false;
          toast(err.message, "err");
        }
      };
    }
  }

  const SLOT_PRODUCT_COPY = {
    architect: {
      label: "统筹规划",
      desc: "整体创意构架、方案整合与全局把控",
    },
    engineer: {
      label: "代码与系统",
      desc: "玩法规则、系统逻辑与工程代码实现",
    },
    creative: {
      label: "创意与文案",
      desc: "剧情叙事、台词风格与美术构思",
    },
    vision_qa: {
      label: "视觉与审校",
      desc: "视觉把控、质量审查与体验验收",
    },
    fast_utility: {
      label: "轻量快算",
      desc: "音效配置、快速分类与任务分派",
    },
  };

  const PRESET_PRODUCT_COPY = {
    magpie_free_economy: { name: "默认推荐", desc: "均衡高性价比，适合日常完整流程" },
    magpie_free_plus_haiku: { name: "均衡进阶", desc: "强化复杂代码与质量验收表现" },
    magpie_fast_demo: { name: "极速体验", desc: "追求最快响应速度" },
  };

  function modelPageHeader(extra = "") {
    return `<div class="stage-bar">
      <div class="stage-bar-left">
        <button type="button" class="quiet-btn" id="mp-back">← 返回工作台</button>
        <h2>模型设置</h2>
      </div>
      ${extra}
    </div>`;
  }

  function bindModelPageNavigation(container) {
    const goBack = () => {
      state.pageMode = "workspace";
      if (["#models", "#settings", "#models-library", "#models-orch", "#models-execution"].includes(location.hash)) {
        history.replaceState(null, "", location.pathname + location.search);
      }
      renderAll();
      emitL1State();
      if (IN_STUDIO) notifyStudio("studio:close-models-done", {});
    };
    $("mp-back").onclick = goBack;
    if ($("mp-back-bottom")) $("mp-back-bottom").onclick = goBack;
  }

  // 与 se_llm/http_client.py 的 DEFAULT_*_API_BASE / default_api_*_for_provider 对齐（前端内置同表）。
  const MODEL_PROVIDER_DEFAULT_BASES = {
    magpie: "http://127.0.0.1:3425/v1",
    openai: "https://api.openai.com/v1",
    anthropic: "https://api.anthropic.com/v1",
    google: "https://generativelanguage.googleapis.com/v1beta",
    deepseek: "https://api.deepseek.com/v1",
    ollama: "http://127.0.0.1:11434/v1",
    lmstudio: "http://127.0.0.1:1234/v1",
  };

  function normalizeModelProvider(provider) {
    const p = String(provider || "").trim().toLowerCase();
    if (p === "gemini") return "google";
    if (p === "claude") return "anthropic";
    return p;
  }

  function defaultModelBase(provider, magpieBase = "") {
    const p = normalizeModelProvider(provider);
    if (p === "magpie") {
      const explicit = String(magpieBase || "").trim().replace(/\/+$/, "");
      return explicit || MODEL_PROVIDER_DEFAULT_BASES.magpie;
    }
    return MODEL_PROVIDER_DEFAULT_BASES[p] || "";
  }

  function defaultModelEnv(provider) {
    const p = normalizeModelProvider(provider);
    if (p === "magpie") return "MAGPIE_API_KEY";
    if (p === "google" || p === "gemini-cli" || p === "agy-cli") return "GEMINI_API_KEY";
    if (p === "anthropic" || p === "claude-cli") return "ANTHROPIC_API_KEY";
    if (p === "deepseek") return "DEEPSEEK_API_KEY";
    if (p === "ollama") return "OLLAMA_API_KEY";
    return "OPENAI_API_KEY";
  }

  function normalizeModelBaseForCompare(base) {
    return String(base || "").trim().replace(/\/+$/, "").toLowerCase();
  }

  const KNOWN_MODEL_DEFAULT_BASES = new Set([
    "",
    ...Object.values(MODEL_PROVIDER_DEFAULT_BASES).map(normalizeModelBaseForCompare),
  ]);

  function resolveModelProviderSwitch({
    prevProvider = "",
    nextProvider = "",
    apiBase = "",
    apiKeyEnv = "",
    isCli = null,
    magpieBase = "",
  } = {}) {
    const prev = normalizeModelProvider(prevProvider);
    const next = normalizeModelProvider(nextProvider);
    const nextIsCli = isCli === null ? next.endsWith("-cli") : Boolean(isCli);
    const rawBase = String(apiBase || "").trim();
    const rawEnv = String(apiKeyEnv || "").trim();
    const normalizedBase = normalizeModelBaseForCompare(rawBase);
    const prevDefaultBase = normalizeModelBaseForCompare(defaultModelBase(prev, magpieBase));
    const baseIsDefault =
      !rawBase ||
      KNOWN_MODEL_DEFAULT_BASES.has(normalizedBase) ||
      (Boolean(prevDefaultBase) && normalizedBase === prevDefaultBase);
    const nextBase = nextIsCli
      ? ""
      : baseIsDefault
        ? defaultModelBase(next, magpieBase)
        : rawBase;
    const prevDefaultEnv = defaultModelEnv(prev);
    const nextEnv =
      !rawEnv || rawEnv.toUpperCase() === prevDefaultEnv
        ? defaultModelEnv(next)
        : rawEnv;
    return { api_base: nextBase, api_key_env: nextEnv };
  }

  async function renderModelPoolPage(container, active) {
    container.innerHTML = `<section class="models-page">${modelPageHeader()}<div class="panel-hint" role="status">正在读取模型池配置…</div></section>`;
    bindModelPageNavigation(container);

    let data;
    try {
      data = await api("GET", "/api/settings/model-pool");
    } catch (err) {
      if (!active()) return;
      container.innerHTML = `<section class="models-page">${modelPageHeader()}<div class="kv-card" role="alert"><div class="k">读取失败</div><div class="v">${esc(err.message)}</div></div></section>`;
      bindModelPageNavigation(container);
      return;
    }
    if (!active()) return;

    const localEnv = data.local_env || { clis: [], env_keys: {}, magpie: null };
    const magpieInfo = localEnv.magpie || { installed: false, running: false, api_base: defaultModelBase("magpie"), models: [] };
    const strategies = data.strategies || [];
    const tagLabels = data.tag_labels || {};
    let strategy = data.strategy || "free_diverse";
    let singleModelId = data.single_model_id || "";
    let overrides = { ...(data.overrides || {}) };
    let routing = data.routing || [];
    let diagnostics = data.diagnostics || {};
    let routingExpanded = false;
    let busy = false;

    const hydrateModels = (list) =>
      (list || []).map((m) => ({
        ...m,
        adapter: m.adapter === "mock" ? "api" : m.adapter,
        _expanded: false,
        _newKey: "",
        _testing: false,
        _testRes: null,
      }));
    let models = hydrateModels(data.models);

    const providersFor = (adapter) =>
      adapter === "cli"
        ? ["agy-cli", "gemini-cli", "claude-cli", "codex-cli"]
        : ["magpie", "google", "openai", "anthropic", "deepseek", "ollama", "lmstudio", "compatible", "custom"];

    const VENDOR_ZH = {
      stepfun: "阶跃",
      deepseek: "DeepSeek",
      minimax: "MiniMax",
      zhipu: "智谱",
      qwen: "通义",
      xiaomi: "小米",
      moonshot: "月之暗面",
      tencent: "混元",
      bytedance: "豆包",
      anthropic: "Anthropic",
      openai: "OpenAI",
      google: "Google",
      xai: "xAI",
      custom: "自定义",
    };

    function paint() {
      if (!active()) return;
      const enabledChat = models.filter((m) => m.enabled && (m.modality || "chat") === "chat");
      const enabledVendors = new Set(enabledChat.map((m) => m.vendor || "custom"));
      const presetModels = Array.from(
        new Set([
          ...(magpieInfo.models || []).filter((m) => m.startsWith("auto/")),
          ...(magpieInfo.models || []).filter((m) => !m.startsWith("auto/")),
        ])
      );

      const gatewayPillHtml = `<span class="env-pill${magpieInfo.running ? " ready" : ""}"><span class="status-dot ${magpieInfo.running ? "ok" : "warn"}"></span>${magpieInfo.running ? `本地网关已连接（${(magpieInfo.models || []).length} 可用）` : "未检测到本地网关"}</span>`;

      const strategyBtns = strategies
        .map(
          (st) =>
            `<button type="button" class="quiet-btn ${strategy === st.id ? "gold-outline" : ""}" data-pool-strategy="${esc(st.id)}" title="${esc(st.desc)}">${esc(st.name)}</button>`
        )
        .join("");

      const singlePickerHtml =
        strategy === "single_model"
          ? `<div class="pool-single-row">
              <span class="panel-hint">主力托管模型</span>
              <select class="select-box" id="pool-single-select" style="max-width:360px;">
                ${(enabledChat.length ? enabledChat : models)
                  .map(
                    (m) =>
                      `<option value="${esc(m.id)}" ${singleModelId === m.id ? "selected" : ""}>${esc(m.label || m.model)}（${esc(m.model)}）</option>`
                  )
                  .join("")}
              </select>
            </div>`
          : "";

      const diagWarnings = (diagnostics.warnings || [])
        .map((w) => `<div class="pool-warn-line">⚠ ${esc(w)}</div>`)
        .join("");

      const poolRowsHtml = models
        .map((m, idx) => {
          const pOpts = providersFor(m.adapter);
          const curProv = pOpts.includes(m.adapter === "cli" ? m.runtime : m.provider)
            ? m.adapter === "cli"
              ? m.runtime
              : m.provider
            : pOpts[0];
          const baseDefault = defaultModelBase(curProv, magpieInfo.api_base);
          const basePlaceholder =
            m.adapter === "cli"
              ? "本地 CLI 无需 API Base"
              : curProv === "magpie"
                ? `接口地址（默认 ${baseDefault}）`
                : baseDefault
                  ? `接口地址（默认 ${baseDefault}，留空即用默认）`
                  : "接口地址（自定义兼容接口地址）";
          const envPlaceholder = `环境变量名（默认 ${defaultModelEnv(curProv)}）`;
          const tr = m._testRes;
          const testMsgHtml = tr
            ? `<div class="agent-test-msg ${tr.ok ? "ok" : "err"}">${tr.ok ? `✓ 连接正常（${tr.latency_sec}s）` : `✕ ${esc(tr.error_message || "连接失败")}`}</div>`
            : "";
          const tagsHtml = (m.tags || [])
            .slice(0, 4)
            .map((t) => `<span class="pool-tag${t === "fast" ? " is-fast" : ""}">${esc(tagLabels[t] || t)}</span>`)
            .join("");
          return `
            <article class="game-card model-role-card pool-model-row${m.enabled ? "" : " is-disabled"}" data-pool-idx="${idx}">
              <div class="pool-row-main">
                <label class="pool-toggle" title="${m.enabled ? "已启用" : "已停用"}">
                  <input type="checkbox" data-pool-toggle="${idx}" ${m.enabled ? "checked" : ""} />
                </label>
                <div class="pool-model-info">
                  <div class="pool-model-title">
                    <span class="status-dot ${m.enabled ? (m.has_api_key || m._newKey || m.provider === "magpie" ? "ok" : "warn") : "muted"}"></span>
                    <strong>${esc(m.label || m.model)}</strong>
                    <span class="pool-vendor-chip">${esc(VENDOR_ZH[m.vendor] || m.vendor || "自定义")}</span>
                    ${m.free_priority ? `<span class="pool-tag is-free">免费优先</span>` : ""}
                  </div>
                  <div class="pool-model-sub">
                    <code>${esc(m.model)}</code>
                    <span class="pool-tags-inline">${tagsHtml}</span>
                  </div>
                </div>
                <div class="pool-row-actions">
                  <button type="button" class="agent-test-btn" data-pool-test="${idx}" ${m._testing ? "disabled" : ""}>${m._testing ? "…" : "测通"}</button>
                  <button type="button" class="agent-row-expand" data-pool-expand="${idx}" title="编辑接口与删除">${m._expanded ? "▾" : "⋯"}</button>
                </div>
              </div>
              ${testMsgHtml}
              ${
                m._expanded
                  ? `<div class="pool-row-edit">
                      <div class="pool-edit-grid">
                        <select class="select-box" data-pool-field="adapter" data-pool-idx="${idx}">
                          <option value="api" ${m.adapter === "api" ? "selected" : ""}>API</option>
                          <option value="cli" ${m.adapter === "cli" ? "selected" : ""}>本地 CLI</option>
                        </select>
                        <select class="select-box" data-pool-field="provider" data-pool-idx="${idx}">
                          ${pOpts.map((p) => `<option value="${p}" ${curProv === p ? "selected" : ""}>${p === "magpie" ? "本地网关" : p}</option>`).join("")}
                        </select>
                        <input class="input" list="pool-model-presets" data-pool-field="model" data-pool-idx="${idx}" value="${esc(m.model)}" placeholder="模型标识，如 auto/step-5" />
                        <input class="input" data-pool-field="label" data-pool-idx="${idx}" value="${esc(m.label || "")}" placeholder="显示名称" />
                      </div>
                      <div class="agent-extra">
                        <input class="input" data-pool-field="api_base" data-pool-idx="${idx}" value="${esc(m.api_base || "")}" placeholder="${esc(basePlaceholder)}" ${m.adapter === "cli" ? "disabled" : ""} />
                        <input class="input" data-pool-field="api_key_env" data-pool-idx="${idx}" value="${esc(m.api_key_env || defaultModelEnv(curProv))}" placeholder="${esc(envPlaceholder)}" />
                        <input class="input" type="password" data-pool-field="_newKey" data-pool-idx="${idx}" value="${esc(m._newKey || "")}" placeholder="${curProv === "magpie" ? "本地网关无需填写密钥" : "输入 API Key"}" />
                      </div>
                      <div style="display:flex; justify-content:flex-end; margin-top:8px;">
                        <button type="button" class="quiet-btn" data-pool-remove="${idx}" style="color:var(--danger); border-color:rgba(196,90,69,0.35);">移出模型池</button>
                      </div>
                    </div>`
                  : ""
              }
            </article>`;
        })
        .join("");

      // 按分组展示真实命中的路由表（所见即所得，并支持单项覆盖）
      const routingByGroup = {};
      for (const r of routing) {
        (routingByGroup[r.group] = routingByGroup[r.group] || []).push(r);
      }
      const routingGroupsHtml = Object.entries(routingByGroup)
        .map(
          ([grp, rows]) => `
            <div class="routing-group">
              <div class="agent-group-title">${esc(grp)}</div>
              <div class="routing-rows">
                ${rows
                  .map((r) => {
                    const ovVal = overrides[r.key] || "";
                    return `
                      <div class="routing-row">
                        <span class="routing-role">${esc(r.label)}</span>
                        <span class="routing-hit">
                          <span class="pool-vendor-chip">${esc(VENDOR_ZH[r.vendor] || r.vendor)}</span>
                          <code>${esc(r.model)}</code>
                        </span>
                        <select class="select-box routing-override" data-routing-override="${esc(r.key)}">
                          <option value="" ${!ovVal ? "selected" : ""}>自动分配（${esc(r.model_label)}）</option>
                          ${enabledChat
                            .map(
                              (m) =>
                                `<option value="${esc(m.id)}" ${ovVal === m.id ? "selected" : ""}>指定：${esc(m.label || m.model)}</option>`
                            )
                            .join("")}
                        </select>
                      </div>`;
                  })
                  .join("")}
              </div>
            </div>`
        )
        .join("");

      container.innerHTML = `
        <datalist id="pool-model-presets">
          ${presetModels.map((m) => `<option value="${esc(m)}"></option>`).join("")}
        </datalist>
        <section class="models-page">
          ${modelPageHeader(`<div class="local-env-strip">${gatewayPillHtml}</div>`)}
          <div class="game-card gold-card models-control-card">
            <div class="models-control-head">
              <div>
                <div class="agent-group-title" style="margin:0;">策划工作台 · 模型池与智能调度</div>
                <div class="panel-hint">已启用 <b>${enabledChat.length}</b> 个模型（覆盖 <b>${enabledVendors.size}</b> 家厂商）· 系统按专长与跨厂商异构自动分配至发牌、评审与体检环节。</div>
              </div>
              <button type="button" class="primary-btn" id="pool-apply-all" ${busy ? "disabled" : ""}>${busy ? "保存中…" : "保存并生效"}</button>
            </div>
            <div class="pool-toolbar">
              <div style="display:flex; gap:8px; flex-wrap:wrap;">${strategyBtns}</div>
              <div style="display:flex; gap:8px; flex-wrap:wrap;">
                <button type="button" class="quiet-btn" id="pool-sync-gw" ${busy ? "disabled" : ""}>↻ 从网关发现</button>
                <button type="button" class="quiet-btn" id="pool-add-model">+ 添加模型</button>
                <button type="button" class="ghost-btn" id="pool-reset-default" ${busy ? "disabled" : ""}>恢复默认</button>
              </div>
            </div>
            ${singlePickerHtml}
            ${diagWarnings}
          </div>

          <div class="section-label-row" style="margin-bottom:-6px;">
            <h3>我的模型池（${models.length}）</h3>
            <span class="panel-hint">勾选启用的模型将参与自动调度</span>
          </div>
          <div class="model-group-block">${poolRowsHtml}</div>

          <div class="game-card routing-preview-card">
            <div class="models-control-head">
              <div>
                <div class="agent-group-title" style="margin:0;">当前各环节实际分配（所见即所得）</div>
                <div class="panel-hint">发牌池 ${diagnostics.card_pool_vendors || 1} 厂商并行 · 圆桌评审 ${diagnostics.reviewer_vendors || 1} 厂商异构 · ${diagnostics.auditor_heterogeneous ? "体检员已与主策划异构" : "体检员与主策划同厂商"}</div>
              </div>
              <button type="button" class="quiet-btn" id="pool-toggle-routing">${routingExpanded ? "收起分配明细 ▴" : "展开查看 / 微调 ▾"}</button>
            </div>
            ${routingExpanded ? `<div class="routing-preview-body">${routingGroupsHtml}</div>` : ""}
          </div>

          <div class="models-sticky-bar">
            <span class="panel-hint">模型池配置仅保存在本机，保存后立即热生效到当前策划工作台</span>
            <div style="display:flex; gap:10px;">
              <button type="button" class="ghost-btn" id="mp-back-bottom">返回</button>
              <button type="button" class="primary-btn" id="pool-apply-bottom" ${busy ? "disabled" : ""}>${busy ? "保存中…" : "保存并生效"}</button>
            </div>
          </div>
        </section>`;

      bindModelPageNavigation(container);

      container.querySelectorAll("[data-pool-strategy]").forEach((btn) => {
        btn.onclick = () => {
          strategy = btn.dataset.poolStrategy;
          if (strategy === "single_model" && !singleModelId && enabledChat[0]) {
            singleModelId = enabledChat[0].id;
          }
          paint();
        };
      });

      const singleSel = $("pool-single-select");
      if (singleSel) {
        singleSel.onchange = () => {
          singleModelId = singleSel.value;
        };
      }

      $("pool-toggle-routing").onclick = () => {
        routingExpanded = !routingExpanded;
        paint();
      };

      $("pool-add-model").onclick = () => {
        const useMagpie = Boolean(magpieInfo.running);
        models.unshift({
          id: `custom::${Date.now()}`,
          label: "新建模型",
          adapter: "api",
          provider: useMagpie ? "magpie" : "openai",
          runtime: "codex-cli",
          model: "",
          api_base: useMagpie ? defaultModelBase("magpie", magpieInfo.api_base) : "",
          api_key_env: useMagpie ? defaultModelEnv("magpie") : defaultModelEnv("openai"),
          has_api_key: useMagpie,
          vendor: "custom",
          modality: "chat",
          tags: ["fast", "creative"],
          free_priority: false,
          enabled: true,
          _expanded: true,
          _newKey: "",
          _testing: false,
          _testRes: null,
        });
        paint();
      };

      $("pool-sync-gw").onclick = async () => {
        busy = true;
        paint();
        try {
          const res = await api("POST", "/api/settings/model-pool/refresh", {});
          Object.assign(magpieInfo, (res.local_env && res.local_env.magpie) || {});
          models = hydrateModels(res.models);
          routing = res.routing || routing;
          diagnostics = res.diagnostics || diagnostics;
          toast(`扫描完成：共发现 ${res.discovered_count ?? models.length} 个本机可用模型与 CLI`, "ok");
        } catch (err) {
          toast(err.message, "err");
        } finally {
          busy = false;
          if (active()) paint();
        }
      };

      $("pool-reset-default").onclick = async () => {
        busy = true;
        paint();
        try {
          const res = await api("POST", "/api/settings/model-pool/apply", { reset_default: true, force_mock: false });
          strategy = res.strategy;
          singleModelId = res.single_model_id;
          overrides = { ...(res.overrides || {}) };
          models = hydrateModels(res.models);
          routing = res.routing || [];
          diagnostics = res.diagnostics || {};
          state.meta = await api("GET", "/api/meta");
          toast("已恢复默认多厂商模型池并生效", "ok");
        } catch (err) {
          toast(err.message, "err");
        } finally {
          busy = false;
          if (active()) paint();
        }
      };

      container.querySelectorAll("[data-pool-toggle]").forEach((cb) => {
        cb.onchange = () => {
          const idx = Number(cb.dataset.poolToggle);
          models[idx].enabled = cb.checked;
          paint();
        };
      });

      container.querySelectorAll("[data-pool-expand]").forEach((btn) => {
        btn.onclick = () => {
          const idx = Number(btn.dataset.poolExpand);
          models[idx]._expanded = !models[idx]._expanded;
          paint();
        };
      });

      container.querySelectorAll("[data-pool-remove]").forEach((btn) => {
        btn.onclick = () => {
          const idx = Number(btn.dataset.poolRemove);
          if (models.length <= 1) {
            toast("模型池至少保留 1 个模型", "err");
            return;
          }
          models.splice(idx, 1);
          paint();
        };
      });

      container.querySelectorAll("[data-pool-field]").forEach((el) => {
        const idx = Number(el.dataset.poolIdx);
        const field = el.dataset.poolField;
        const onChange = () => {
          if (field === "adapter") {
            const m = models[idx];
            const prevProvider = m.adapter === "cli" ? m.runtime || m.provider : m.provider;
            const nextP = providersFor(el.value)[0];
            const patch = resolveModelProviderSwitch({
              prevProvider,
              nextProvider: nextP,
              apiBase: m.api_base,
              apiKeyEnv: m.api_key_env,
              isCli: el.value === "cli",
              magpieBase: magpieInfo.api_base,
            });
            m.adapter = el.value;
            m.provider = nextP;
            if (el.value === "cli") m.runtime = nextP;
            m.api_base = patch.api_base;
            m.api_key_env = patch.api_key_env;
            if (el.value === "api" && nextP === "magpie") m.has_api_key = true;
            paint();
          } else if (field === "provider") {
            const m = models[idx];
            const prevProvider = m.adapter === "cli" ? m.runtime || m.provider : m.provider;
            const patch = resolveModelProviderSwitch({
              prevProvider,
              nextProvider: el.value,
              apiBase: m.api_base,
              apiKeyEnv: m.api_key_env,
              isCli: m.adapter === "cli",
              magpieBase: magpieInfo.api_base,
            });
            m.provider = el.value;
            if (m.adapter === "cli") m.runtime = el.value;
            m.api_base = patch.api_base;
            m.api_key_env = patch.api_key_env;
            if (m.adapter !== "cli" && el.value === "magpie") m.has_api_key = true;
            paint();
          } else {
            models[idx][field] = el.value;
            if (field === "model" && (!models[idx].label || models[idx].label === "新建模型")) {
              models[idx].label = el.value.split("/").pop() || el.value;
            }
          }
        };
        el.addEventListener(el.tagName === "SELECT" ? "change" : "input", onChange);
      });

      container.querySelectorAll("[data-pool-test]").forEach((btn) => {
        btn.onclick = async () => {
          const idx = Number(btn.dataset.poolTest);
          const m = models[idx];
          m._testing = true;
          m._testRes = null;
          paint();
          try {
            m._testRes = await api("POST", "/api/settings/agents/test", {
              adapter: m.adapter,
              provider: m.provider,
              runtime: m.runtime,
              model: m.model.trim() || "default",
              api_base: m.api_base || "",
              api_key_env: m.api_key_env || defaultModelEnv(m.provider),
              ...(m._newKey ? { api_key: m._newKey } : {}),
            });
          } catch (err) {
            m._testRes = { ok: false, error_message: err.message };
          } finally {
            m._testing = false;
            paint();
          }
        };
      });

      container.querySelectorAll("[data-routing-override]").forEach((sel) => {
        sel.onchange = () => {
          const rk = sel.dataset.routingOverride;
          if (sel.value) overrides[rk] = sel.value;
          else delete overrides[rk];
        };
      });

      const doApply = async () => {
        const cleanModels = models.filter((m) => (m.model || "").trim() || m.adapter === "cli");
        if (!cleanModels.some((m) => m.enabled)) {
          toast("请至少启用 1 个模型", "err");
          return;
        }
        busy = true;
        paint();
        try {
          const res = await api("POST", "/api/settings/model-pool/apply", {
            strategy,
            single_model_id: singleModelId,
            overrides,
            force_mock: false,
            models: cleanModels.map((m) => ({
              id: m.id.startsWith("custom::") ? `${m.provider}::${m.model.trim()}` : m.id,
              label: (m.label || "").trim() || m.model.trim().split("/").pop() || "模型",
              adapter: m.adapter,
              provider: m.provider,
              runtime: m.runtime,
              model: m.model.trim(),
              api_base: m.api_base || "",
              api_key_env: m.api_key_env || defaultModelEnv(m.provider),
              enabled: Boolean(m.enabled),
              ...(m._newKey ? { api_key: m._newKey } : {}),
            })),
          });
          strategy = res.strategy;
          singleModelId = res.single_model_id;
          overrides = { ...(res.overrides || {}) };
          models = hydrateModels(res.models);
          routing = res.routing || [];
          diagnostics = res.diagnostics || {};
          state.meta = await api("GET", "/api/meta");
          toast("模型池设置已保存并生效", "ok");
        } catch (err) {
          toast(err.message, "err");
        } finally {
          busy = false;
          if (active()) paint();
        }
      };
      $("pool-apply-all").onclick = doApply;
      $("pool-apply-bottom").onclick = doApply;
    }

    paint();
  }

  async function renderModelsPage(container) {
    const renderId = ++state.modelsRenderId;
    const active = () => state.pageMode === "models" && state.modelsRenderId === renderId;
    return renderModelPoolPage(container, active);
  }

  function openModal(title, subtitle, html, { wide = false } = {}) {
    $("modal-box").classList.remove("design-wide");
    $("modal-title").textContent = title;
    $("modal-subtitle").textContent = subtitle || "";
    $("modal-body").innerHTML = html;
    $("modal-box").classList.toggle("wide", Boolean(wide));
    $("modal-backdrop").classList.remove("hidden");
    $("modal-box").classList.remove("hidden");
  }
  function closeModal() {
    state.designBoardModalId = null;
    $("modal-box").classList.remove("design-wide");
    $("modal-backdrop").classList.add("hidden");
    $("modal-box").classList.add("hidden");
    $("modal-box").classList.remove("wide");
  }

  const HUMAN_NOTE_TARGET_ZH = {
    general: "整体想法",
    design_board: "设计图修改",
    step1_fusion: "卡片融合",
    step2: "方案评审",
    step3: "详细设计",
  };

  function humanNoteTargetNow() {
    if (state.viewStep === "step1") return "step1_fusion";
    if (state.viewStep === "step2") return "step2";
    if (state.viewStep === "step3") return "step3";
    return "general";
  }

  function resolvedHumanNoteTarget() {
    if (state.humanNoteTarget && state.humanNoteTarget !== "auto") return state.humanNoteTarget;
    return humanNoteTargetNow();
  }

  function openHumanNotePanelWithTarget(target = "auto") {
    if (!state.session) return;
    state.humanNoteTarget = target || "auto";
    state.humanNotesOpen = true;
    if (window.innerWidth < 960 && state.chatOpen) {
      state.chatOpen = false;
      renderChatDock();
    }
    renderTopbar();
    renderHumanNotePanel();
    syncFloatingPanelsLayout();
    setTimeout(() => {
      const ta = $("human-note-input");
      if (ta) ta.focus();
    }, 0);
  }

  function humanNotesHtml(limit = 0, filter = "all") {
    const all = [...(state.session?.human_notes || [])].reverse();
    const filtered = all.filter((n) => {
      if (filter === "open") return n.status === "OPEN";
      if (filter === "applied") return n.status === "APPLIED";
      return true;
    });
    const shown = limit > 0 ? filtered.slice(0, limit) : filtered;
    if (!shown.length) {
      return `<div class="hn-empty">${
        filter === "open"
          ? "当前没有待带入的发言。"
          : filter === "applied"
            ? "还没有已落实的发言记录。"
            : "还没有写下想法。融合卡后冒出新点子、看着设计图想改哪里，都可以直接说。"
      }</div>`;
    }
    return shown
      .map((n) => {
        const applied = n.status === "APPLIED";
        const target = HUMAN_NOTE_TARGET_ZH[n.target] || n.target || "整体想法";
        const stamp = applied ? `已带入 · ${n.applied_in || "下一步生成"}` : "待带入下一步";
        return `
          <div class="hn-item ${applied ? "applied" : "open"}">
            <div class="hn-item-head">
              <span class="hn-target">${esc(target)}</span>
              <span class="hn-status">${esc(stamp)}</span>
              <button type="button" class="hn-del" data-del-note="${esc(n.note_id)}" title="删掉这条发言">×</button>
            </div>
            <div class="hn-item-text">${esc(n.text)}</div>
          </div>`;
      })
      .join("");
  }

  function renderHumanNotePanel() {
    const panel = $("human-note-panel");
    if (!panel) return;
    const show = Boolean(state.humanNotesOpen && state.session);
    panel.classList.toggle("hidden", !show);
    syncFloatingPanelsLayout();
    if (!show) return;
    const allNotes = state.session?.human_notes || [];
    const openCnt = allNotes.filter((n) => n.status === "OPEN").length;
    const appliedCnt = allNotes.length - openCnt;
    const summaryEl = $("human-note-summary");
    if (summaryEl) summaryEl.textContent = `待带入 ${openCnt} · 已落实 ${appliedCnt}`;
    const filterWrap = $("human-note-filters");
    if (filterWrap) {
      filterWrap.querySelectorAll("[data-hn-filter]").forEach((btn) => {
        btn.classList.toggle("active", btn.dataset.hnFilter === state.humanNoteFilter);
      });
    }
    const sel = $("human-note-target-select");
    if (sel) sel.value = state.humanNoteTarget || "auto";
    const list = $("human-note-list");
    if (list) {
      list.innerHTML = humanNotesHtml(0, state.humanNoteFilter);
      list.querySelectorAll("[data-del-note]").forEach((btn) => {
        btn.onclick = () => deleteHumanNote(btn.dataset.delNote);
      });
    }
    const hint = $("human-note-target-hint");
    if (hint) {
      const target = resolvedHumanNoteTarget();
      const targetZh = HUMAN_NOTE_TARGET_ZH[target] || "整体想法";
      hint.textContent = target === "step1_fusion"
        ? `现在说的会用于：${targetZh}（会按你的话重新融合并刷新设计图）`
        : `现在说的会带入：${targetZh} · 只送少量未落实的发言进下一步生成`;
    }
  }

  async function submitHumanNote(text, target, { reopenBoardId = null } = {}) {
    const clean = String(text || "").trim();
    if (!clean) {
      toast("先写下你的想法或要改的地方再提交", "");
      return false;
    }
    if (!state.currentProjectId) {
      toast("先打开一个项目再写想法", "");
      return false;
    }
    try {
      const data = await api("POST", `/api/projects/${encodeURIComponent(state.currentProjectId)}/human-notes`, {
        text: clean,
        target: target || "general",
      });
      applySessionPayload(data, { autoFollowStage: false, triggerDeal: false });
      if (reopenBoardId) openDesignBoardModal(reopenBoardId);
      else if (state.humanNotesOpen) renderHumanNotePanel();
      toast("记下了：下一步 L1 生成会按你的话改", "ok");
      return true;
    } catch (err) {
      toast(`没记上：${err.message}`, "err");
      return false;
    }
  }

  async function deleteHumanNote(noteId, reopenBoardId = null) {
    if (!state.currentProjectId || !noteId) return;
    try {
      const data = await api("POST", `/api/projects/${encodeURIComponent(state.currentProjectId)}/human-notes/${encodeURIComponent(noteId)}/delete`, {});
      applySessionPayload(data, { autoFollowStage: false, triggerDeal: false });
      if (reopenBoardId) openDesignBoardModal(reopenBoardId);
      else if (state.humanNotesOpen) renderHumanNotePanel();
      toast("已删掉这条发言", "ok");
    } catch (err) {
      toast(`没删掉：${err.message}`, "err");
    }
  }

  function openDesignBoardModal(boardId = null) {
    if (!state.session) {
      toast("先打开一个项目再看设计图", "");
      return;
    }
    const boards = state.designBoards || [];
    if (!boards.length) {
      openModal(
        "白板设计图",
        "当前方案还没有可展示的设计图",
        `<div class="panel-hint">会话里还没有白板设计图数据。刷新页面或重启 L1 服务后再试；设计图由当前方案实时生成，不走生图模型。</div>`,
        { wide: true }
      );
      return;
    }
    const active = boards.find((b) => b.id === boardId) || boards[0];
    state.designBoardModalId = active.id;
    state.designBoardZoom = 1;
    const allNotes = state.session?.human_notes || [];
    const openCnt = allNotes.filter((n) => n.status === "OPEN").length;
    const tabs = boards
      .map((b) => {
        const label = String(b.title || "").replace(/^白板设计图\s*·\s*/, "") || b.id;
        return `<button type="button" class="db-tab${b.id === active.id ? " active" : ""}" data-db-tab="${esc(b.id)}">${esc(label)}</button>`;
      })
      .join("");
    const html = `
      <div class="db-modal">
        <div class="db-main">
          <div class="db-topbar">
            <div class="db-tabs">${tabs}</div>
            <div class="db-tools">
              <button type="button" class="quiet-btn btn-xs" id="btn-db-zoom-out" title="缩小">−</button>
              <span class="db-zoom-val" id="db-zoom-val">100%</span>
              <button type="button" class="quiet-btn btn-xs" id="btn-db-zoom-in" title="放大">+</button>
              <button type="button" class="quiet-btn btn-xs" id="btn-db-zoom-fit" title="恢复适应窗口">适应</button>
              <button type="button" class="quiet-btn btn-xs gold-outline" id="btn-db-download" title="下载当前白板 SVG 文件">下载 SVG</button>
            </div>
          </div>
          <div class="db-canvas" id="db-canvas">${active.svg || ""}</div>
          <div class="db-foot panel-hint">这是按当前方案画的白板设计图（静态 SVG，不走生图模型），会随你的发言、卡片融合与合稿刷新；左侧/右侧批注就是人类发言在成稿上的留痕。</div>
        </div>
        <aside class="db-side">
          <div class="db-side-title">对这张设计图说点什么</div>
          <p class="panel-hint">想改布局、画面焦点、文案、角色气质或界面简繁，直接写在这里；它会进入下一步 L1 生成，并刷新设计图。</p>
          <textarea id="db-note-input" class="input" rows="4" placeholder="例如：首屏别放这么多字；把目标提示改成图标；主角想更沉默一点……"></textarea>
          <button type="button" class="primary-btn" id="btn-db-note-submit">记下，并让 L1 下一步照改 →</button>
          <div class="db-notes-head" style="display:flex; justify-content:space-between; align-items:center;">
            <span>最近的发言（待带入 ${openCnt} / 共 ${allNotes.length}）</span>
            ${allNotes.length ? `<button type="button" class="ghost-btn btn-xs" id="btn-db-all-notes">全部</button>` : ""}
          </div>
          <div class="db-notes-list" id="db-notes-list">${humanNotesHtml(4, "all")}</div>
        </aside>
      </div>`;
    openModal("白板设计图 · 当前方案长什么样", active.subtitle || "静态白板草图，随方案实时刷新", html, { wide: true });
    $("modal-box").classList.add("design-wide");
    const body = $("modal-body");
    body.querySelectorAll("[data-db-tab]").forEach((btn) => {
      btn.onclick = () => openDesignBoardModal(btn.dataset.dbTab);
    });
    const applyZoom = (nextZoom) => {
      state.designBoardZoom = Math.max(0.6, Math.min(2.2, Number(nextZoom.toFixed(2))));
      const svgEl = $("db-canvas")?.querySelector("svg");
      if (svgEl) {
        svgEl.style.width = `${Math.round(state.designBoardZoom * 100)}%`;
        svgEl.style.minWidth = state.designBoardZoom < 1 ? "0px" : "720px";
      }
      if ($("db-zoom-val")) $("db-zoom-val").textContent = `${Math.round(state.designBoardZoom * 100)}%`;
    };
    if ($("btn-db-zoom-out")) $("btn-db-zoom-out").onclick = () => applyZoom(state.designBoardZoom - 0.2);
    if ($("btn-db-zoom-in")) $("btn-db-zoom-in").onclick = () => applyZoom(state.designBoardZoom + 0.2);
    if ($("btn-db-zoom-fit")) $("btn-db-zoom-fit").onclick = () => applyZoom(1);
    if ($("btn-db-download")) {
      $("btn-db-download").onclick = () => {
        try {
          const blob = new Blob([active.svg || ""], { type: "image/svg+xml;charset=utf-8" });
          const url = URL.createObjectURL(blob);
          const a = document.createElement("a");
          a.href = url;
          a.download = `${state.session?.project_id || "game"}-${active.id || "board"}.svg`;
          document.body.appendChild(a);
          a.click();
          a.remove();
          setTimeout(() => URL.revokeObjectURL(url), 1000);
          toast("已开始下载白板 SVG", "ok");
        } catch (err) {
          toast(`导出失败：${err.message}`, "err");
        }
      };
    }
    if ($("btn-db-all-notes")) {
      $("btn-db-all-notes").onclick = () => {
        closeModal();
        openArchiveDrawer("notes");
      };
    }
    const submitBtn = $("btn-db-note-submit");
    if (submitBtn) {
      submitBtn.onclick = async () => {
        const ta = $("db-note-input");
        const ok = await submitHumanNote(ta?.value || "", "design_board", { reopenBoardId: active.id });
        if (ok && ta) ta.value = "";
      };
    }
    body.querySelectorAll("[data-del-note]").forEach((btn) => {
      btn.onclick = () => deleteHumanNote(btn.dataset.delNote, active.id);
    });
  }

  function closeDrawer() {
    $("drawer-backdrop").classList.add("hidden");
    $("side-drawer").classList.add("hidden");
  }

  async function refreshProjectsList() {
    const res = await api("GET", "/api/projects");
    state.projects = res.projects || [];
  }
  function nowHms() {
    const d = new Date();
    return [d.getHours(), d.getMinutes(), d.getSeconds()].map((n) => String(n).padStart(2, "0")).join(":");
  }

  function isUserEditingOrModalOpen() {
    const modalOpen = Boolean($("modal-box") && !$("modal-box").classList.contains("hidden"));
    const drawerOpen = Boolean($("side-drawer") && !$("side-drawer").classList.contains("hidden"));
    const active = document.activeElement;
    const typing = Boolean(active && ["INPUT", "TEXTAREA", "SELECT"].includes(active.tagName));
    return modalOpen || drawerOpen || typing;
  }

  function setL1LoadingBar(active) {
    const el = $("l1-top-loading-bar");
    if (el) el.classList.toggle("active", Boolean(active));
  }

  async function pollL1BackendOnce() {
    if (document.hidden || !state.studioLayerActive || state.l1SyncInFlight) return;
    if (state.pageMode !== "workspace" || !state.currentProjectId || state.viewStep === "step0") return;
    state.l1SyncInFlight = true;
    try {
      const pid = state.currentProjectId;
      const prev = state.session;
      const prevSig = prev
        ? `${prev.stage}|${prev.spec_version}|${prev.updated_at}|${prev.last_event_seq}|${prev.frozen_canonical_sha256 || ""}`
        : "";
      const data = await api("GET", `/api/projects/${encodeURIComponent(pid)}`);
      if (state.currentProjectId !== pid) return;
      const next = data?.session;
      if (!next) return;
      const nextSig = `${next.stage}|${next.spec_version}|${next.updated_at}|${next.last_event_seq}|${next.frozen_canonical_sha256 || ""}`;
      state.syncState = "ok";
      state.lastSyncLabel = nowHms();
      if (nextSig !== prevSig) {
        if (isUserEditingOrModalOpen()) {
          state.session = next;
          state.directorReview = data.director_review || null;
          state.reader = data.reader || null;
          renderTopbar();
          emitL1State();
        } else {
          const prevStage = prev?.stage || "";
          const stageChanged = prevStage !== next.stage;
          applySessionPayload(data, {
            autoFollowStage: stageChanged,
            triggerDeal: false,
            userSelected: false,
            fromStudio: false,
          });
          if (stageChanged) {
            const stInfo = projectStageLabel(next.stage);
            toast(`已同步后端最新状态：${stInfo.text}`, "ok");
          }
        }
      } else {
        renderTopbar();
      }
    } catch (_) {
      state.syncState = "offline";
      renderTopbar();
    } finally {
      state.l1SyncInFlight = false;
      setL1LoadingBar(false);
    }
  }

  function startL1SyncPolling() {
    if (state.l1SyncTimer) clearInterval(state.l1SyncTimer);
    state.l1SyncTimer = setInterval(() => {
      void pollL1BackendOnce();
    }, 5000);
    if (state.l1VisibilityHandler) {
      document.removeEventListener("visibilitychange", state.l1VisibilityHandler);
    }
    state.l1VisibilityHandler = () => {
      if (!document.hidden) void pollL1BackendOnce();
    };
    document.addEventListener("visibilitychange", state.l1VisibilityHandler);
  }

  async function loadProject(pid, opts = {}) {
    state.loadProjectSeq = (state.loadProjectSeq || 0) + 1;
    const reqSeq = state.loadProjectSeq;
    const data = await api("GET", `/api/projects/${encodeURIComponent(pid)}`);
    if (reqSeq !== state.loadProjectSeq) return;
    state.syncState = "ok";
    state.lastSyncLabel = nowHms();
    applySessionPayload(data, {
      autoFollowStage: true,
      triggerDeal: true,
      userSelected: Boolean(opts.userSelected),
      fromStudio: Boolean(opts.fromStudio),
      preserveViewStep: opts.preserveViewStep || null,
    });
  }

  async function boot() {
    if (IN_STUDIO) document.body.classList.add("in-studio");
    await loadErrorCatalog();
    $("btn-close-drawer").onclick = closeDrawer;
    $("drawer-backdrop").onclick = closeDrawer;
    $("btn-close-modal").onclick = closeModal;
    $("modal-backdrop").onclick = closeModal;
    $("btn-archive").onclick = () => openArchiveDrawer("boundary");
    if ($("btn-chat-toggle")) {
      $("btn-chat-toggle").onclick = () => {
        if (!state.chatMessages.length && Object.keys(state.chatTyping).length === 0 && !state.currentProjectId) {
          toast("发起策划构思后，AI 团队讨论实况会显示在这里", "");
          return;
        }
        setChatOpen(!state.chatOpen, { manual: true });
      };
    }
    if ($("btn-human-note")) {
      $("btn-human-note").onclick = () => {
        playTone("pick");
        if (state.humanNotesOpen) {
          state.humanNotesOpen = false;
          renderTopbar();
          renderHumanNotePanel();
        } else {
          openHumanNotePanelWithTarget(state.humanNoteTarget || "auto");
        }
      };
    }
    if ($("btn-human-note-close")) {
      $("btn-human-note-close").onclick = () => {
        state.humanNotesOpen = false;
        renderTopbar();
        renderHumanNotePanel();
      };
    }
    const hnFilters = $("human-note-filters");
    if (hnFilters) {
      hnFilters.querySelectorAll("[data-hn-filter]").forEach((btn) => {
        btn.onclick = () => {
          state.humanNoteFilter = btn.dataset.hnFilter || "all";
          renderHumanNotePanel();
        };
      });
    }
    const hnTargetSel = $("human-note-target-select");
    if (hnTargetSel) {
      hnTargetSel.onchange = () => {
        state.humanNoteTarget = hnTargetSel.value || "auto";
        renderHumanNotePanel();
      };
    }
    const doSubmitHumanNote = async () => {
      const ta = $("human-note-input");
      const target = resolvedHumanNoteTarget();
      const ok = await submitHumanNote(ta?.value || "", target);
      if (ok && ta) ta.value = "";
    };
    if ($("btn-human-note-submit")) {
      $("btn-human-note-submit").onclick = doSubmitHumanNote;
    }
    if ($("human-note-input")) {
      $("human-note-input").addEventListener("keydown", (e) => {
        if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
          e.preventDefault();
          doSubmitHumanNote();
        }
      });
    }
    if ($("btn-design-boards-top")) {
      $("btn-design-boards-top").onclick = () => {
        playTone("pick");
        openDesignBoardModal();
      };
    }
    document.addEventListener("click", (e) => {
      const trigger = e.target && e.target.closest ? e.target.closest("[data-open-design-boards]") : null;
      if (trigger) {
        e.preventDefault();
        playTone("pick");
        openDesignBoardModal();
        return;
      }
      const noteTrigger = e.target && e.target.closest ? e.target.closest("[data-open-human-notes]") : null;
      if (noteTrigger) {
        e.preventDefault();
        playTone("pick");
        openHumanNotePanelWithTarget("auto");
      }
    });
    window.addEventListener("resize", syncFloatingPanelsLayout);
    if ($("chat-pill")) {
      $("chat-pill").onclick = () => setChatOpen(true, { manual: true });
    }
    if ($("btn-chat-min")) {
      $("btn-chat-min").onclick = () => setChatOpen(false, { manual: true });
    }
    if ($("btn-chat-replay")) {
      $("btn-chat-replay").onclick = () => replayDiscussion();
    }
    const closeAllSse = () => {
      disconnectLiveStream({ immediate: true });
      if (state.sse) {
        state.sse.close();
        state.sse = null;
      }
    };
    window.addEventListener("pagehide", closeAllSse);
    window.addEventListener("beforeunload", closeAllSse);
    $("btn-settings").onclick = () => {
      state.pageMode = state.pageMode === "models" ? "workspace" : "models";
      renderAll();
      emitL1State();
    };
    $("btn-sound").onclick = () => {
      state.soundOn = !state.soundOn;
      renderTopbar();
      if (state.soundOn) playTone("pick");
    };
    $("project-trigger").onclick = (e) => {
      e.stopPropagation();
      playTone("pick");
      setProjectMenuOpen(!state.projectMenuOpen);
    };
    $("btn-new-project").onclick = () => {
      setProjectMenuOpen(false);
      playTone("pick");
      state.missingInL1ProjectId = "";
      state.pageMode = "workspace";
      state.viewStep = "step0";
      saveL1ViewPrefs({ creating_new: true });
      renderAll();
    };
    document.addEventListener("click", (e) => {
      if (!state.projectMenuOpen) return;
      const switcher = $("project-switcher");
      if (switcher && !switcher.contains(e.target)) setProjectMenuOpen(false);
    });
    document.addEventListener("keydown", (e) => {
      if (e.key !== "Escape") return;
      if (!$("modal-box").classList.contains("hidden")) {
        closeModal();
      } else if (state.projectMenuOpen) {
        setProjectMenuOpen(false);
      } else if (!$("side-drawer").classList.contains("hidden")) {
        closeDrawer();
      } else if (state.humanNotesOpen) {
        state.humanNotesOpen = false;
        renderTopbar();
        renderHumanNotePanel();
      }
    });

    try {
      state.meta = await api("GET", "/api/meta");
      await refreshProjectsList();
      if (["#models", "#settings", "#models-library", "#models-orch", "#models-execution"].includes(location.hash)) {
        state.pageMode = "models";
        state.modelsLayer = { "#models-library": "library", "#models-orch": "orchestrator", "#models-execution": "execution" }[location.hash] || "library";
        renderAll();
        emitL1State();
      } else {
        const params = new URLSearchParams(location.search);
        const urlPid = params.get("project") || params.get("project_id") || "";
        const storedPid = safeReadStorage(STUDIO_PROJECT_KEY);
        const prefs = readL1ViewPrefs();
        if (!urlPid && prefs?.creating_new && !state.projects.some((p) => p.project_id === storedPid)) {
          state.viewStep = "step0";
          renderAll();
          emitL1State();
        } else {
          const targetPid =
            [urlPid, storedPid, prefs?.project_id].find(
              (id) => id && state.projects.some((p) => p.project_id === id)
            ) || pickMostRecentProject(state.projects)?.project_id;
          if (targetPid) {
            // 始终以后端真实 session.stage 为唯一权威，避免 localStorage 旧步骤遮盖最新进度
            await loadProject(targetPid, {
              userSelected: false,
              fromStudio: Boolean(urlPid),
              preserveViewStep: null,
            });
          } else {
            state.viewStep = "step0";
            renderAll();
            emitL1State();
          }
        }
        startL1SyncPolling();
      }
    } catch (err) {
      toast(`加载失败：${err.message}`, "err");
    }

    if (IN_STUDIO) {
      window.addEventListener("message", async (ev) => {
        if (ev.origin !== window.location.origin) return;
        const msg = ev.data || {};
        if (msg.type === "studio:select-project" && msg.project_id) {
          try {
            if (
              msg.project_id === state.currentProjectId &&
              state.pageMode === "workspace" &&
              state.viewStep !== "step0" &&
              !state.missingInL1ProjectId
            ) {
              return;
            }
            state.pageMode = "workspace";
            await refreshProjectsList();
            if (state.projects.some((p) => p.project_id === msg.project_id)) {
              state.missingInL1ProjectId = "";
              await loadProject(msg.project_id, { userSelected: false, fromStudio: true });
            } else {
              stopStep3ProgressPoll();
              disconnectLiveStream({ immediate: true });
              if (state.sse) {
                state.sse.close();
                state.sse = null;
              }
              state.currentProjectId = "";
              state.session = null;
              state.directorReview = null;
              state.reader = null;
              state.designBoards = [];
              state.missingInL1ProjectId = msg.project_id;
              renderAll();
            }
          } catch (err) {
            toast(err.message, "err");
          }
        } else if (msg.type === "studio:new-project") {
          state.missingInL1ProjectId = "";
          state.currentProjectId = "";
          state.session = null;
          state.directorReview = null;
          state.reader = null;
          state.designBoards = [];
          state.pageMode = "workspace";
          state.viewStep = "step0";
          saveL1ViewPrefs({ creating_new: true });
          renderAll();
          emitL1State();
        } else if (msg.type === "studio:open-delta-rfc") {
          try {
            state.pageMode = "workspace";
            await refreshProjectsList();
            const pid = msg.project_id || msg.prefill?.project_id;
            if (pid && state.projects.some((p) => p.project_id === pid)) {
              await loadProject(pid);
              if (msg.submitted) {
                toast(`已收到修改申请 ${msg.prefill?.request_id || ""}，新版 ${state.session?.spec_version || ""} 待确认定稿`, "ok");
              } else if (msg.prefill) {
                openDeltaRfcModal(msg.prefill);
              }
            } else {
              renderAll();
              toast(`项目 ${pid || ""} 暂无策划方案记录，请先在策划构思中创建并定稿`, "err");
            }
          } catch (err) {
            toast(err.message, "err");
          }
        } else if (msg.type === "studio:open-models") {
          state.pageMode = "models";
          state.modelsLayer = "library";
          if (msg.project_id) state.modelsProjectId = msg.project_id;
          renderAll();
          emitL1State();
        } else if (msg.type === "studio:close-models") {
          if (state.pageMode === "models") {
            state.pageMode = "workspace";
            renderAll();
            emitL1State();
          }
        } else if (msg.type === "studio:plugins-updated") {
          fetch("/api/studio/engine-plugins?probe=0")
            .then((r) => (r.ok ? r.json() : null))
            .then((data) => {
              const sel = $("s0-engine-plugin");
              if (!sel || !data || !Array.isArray(data.plugins)) return;
              const enabled = data.plugins.filter((p) => p.enabled !== false);
              const active = data.plugins.find((p) => p.plugin_id === data.default_plugin_id);
              const activeLabel = active?.manifest?.name || data.default_plugin_id || "web-canvas-ts";
              sel.innerHTML = `<option value="">自动（当前技术栈：${esc(activeLabel)}）</option>` +
                enabled.map((p) => `<option value="${esc(p.plugin_id)}">${esc(p.manifest?.name || p.plugin_id)}</option>`).join("");
            })
            .catch(() => {});
        } else if (msg.type === "studio:layer-active") {
          const nextActive = Boolean(msg.active);
          const becameActive = nextActive && !state.studioLayerActive;
          state.studioLayerActive = nextActive;
          if (!nextActive) {
            if (!state.step3PollProjectId && !Object.keys(state.chatTyping || {}).length) {
              disconnectLiveStream({ immediate: true });
            }
          } else if (becameActive) {
            void pollL1BackendOnce();
            if (state.step3PollProjectId || Object.keys(state.chatTyping || {}).length) {
              connectLiveStream();
            }
          }
        } else if (msg.type === "studio:request-state") {
          emitL1State();
        }
      });
    }
  }

  boot();
})();
