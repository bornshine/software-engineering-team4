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

  const STEPS = [
    { key: "step0", label: "写灵感" },
    { key: "step1", label: "选点子" },
    { key: "step2", label: "评审方案" },
    { key: "step3", label: "展开设计" },
    { key: "step4", label: "质量体检" },
    { key: "step5", label: "确认定稿" },
  ];

  const state = {
    meta: null,
    projects: [],
    currentProjectId: null,
    session: null,
    directorReview: null,
    viewStep: "step0",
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
    el.textContent = msg;
    $("toast-root").appendChild(el);
    setTimeout(() => el.remove(), 3400);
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

  function emitL1State() {
    const s = state.session;
    notifyStudio("studio:l1-state", {
      project_id: s?.project_id || null,
      project_name: s?.project_name || s?.boundary?.project_name || s?.project_id || null,
      spec_version: s?.spec_version || null,
      stage: s?.stage || null,
      frozen_handoff_dir: s?.frozen_handoff_dir || null,
      frozen_canonical_sha256: s?.frozen_canonical_sha256 || null,
      page_mode: state.pageMode,
      projects_count: state.projects.length,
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
    if (!res.ok) throw new Error(data.message || `请求失败 (${res.status})`);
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

  function applySessionPayload(data, { autoFollowStage = true, triggerDeal = false } = {}) {
    state.session = data.session;
    state.directorReview = data.director_review || null;
    state.currentProjectId = data.session.project_id;
    const hit = state.projects.find((p) => p.project_id === data.session.project_id);
    if (hit) {
      hit.stage = data.session.stage;
      hit.spec_version = data.session.spec_version;
      if (data.session.project_name) hit.project_name = data.session.project_name;
    }
    if (autoFollowStage) state.viewStep = stageToStepKey(data.session.stage);
    if (triggerDeal) {
      state.dealAnimKey += 1;
      playTone("deal");
    }
    syncLocalPicksFromSession();
    connectSSE(state.currentProjectId);
    renderAll();
    emitL1State();
    loadProjectDiscussion(state.currentProjectId);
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
    if (!hasActivity || hideInModels) return;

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

    if (!state.chatOpen) return;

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
      const msgHtml = state.chatMessages
        .map((m) => {
          if (m.kind === "phase") {
            return `<div class="chat-phase"><span>${esc(m.text)}</span></div>`;
          }
          return `
            <div class="chat-bubble-row">
              <div class="chat-bubble-avatar">${esc(m.suit || "✦")}</div>
              <div class="chat-bubble">
                <div class="chat-bubble-meta">
                  <strong>${esc(m.speaker_name || "成员")}</strong>
                  ${m.model ? `<span class="chat-model-chip">${esc(m.model)}</span>` : ""}
                  ${m.tag ? `<span class="chat-tag-chip">${esc(m.tag)}</span>` : ""}
                </div>
                <div class="chat-bubble-text">${esc(m.text)}</div>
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
              <div class="chat-bubble-text">${esc(t.text || "正在思考发言…")}</div>
            </div>
          </div>`
        )
        .join("");

      feedEl.innerHTML = msgHtml + typingHtml || `<div class="panel-hint" style="text-align:center; padding:18px 0;">点击生成或提交，AI 团队就会在这里展开讨论。</div>`;
      feedEl.scrollTop = feedEl.scrollHeight;
    }
  }

  function setChatOpen(open, { manual = false } = {}) {
    state.chatOpen = Boolean(open);
    if (manual && !open) state.chatMinimizedByUser = true;
    if (manual && open) state.chatMinimizedByUser = false;
    renderChatDock();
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

  function connectLiveStream() {
    if (state.liveSse) {
      state.liveSse.close();
      state.liveSse = null;
    }
    if (new URLSearchParams(location.search).get("nosse") === "1") return;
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
    if (state.sse) {
      state.sse.close();
      state.sse = null;
    }
    if (!projectId || new URLSearchParams(location.search).get("nosse") === "1") return;
    try {
      state.sse = new EventSource(withApiBase(`/api/projects/${encodeURIComponent(projectId)}/events/stream`));
    } catch (_) {
      /* 忽略 */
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
          await loadProject(p.project_id);
        };
        menuList.appendChild(item);
      }
    } else {
      setProjectMenuOpen(false);
    }

    const s = state.session;
    metaSub.textContent = showVersion && s ? s.spec_version : "";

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
        renderAll();
      };
      nav.appendChild(btn);
    }

    $("btn-settings").classList.toggle("hidden", IN_STUDIO);
    $("btn-settings").classList.toggle("gold-outline", state.pageMode === "models");
    $("btn-sound").textContent = state.soundOn ? "音效 开" : "音效 关";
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
    if (!state.session || state.viewStep === "step0") renderStep0(stage);
    else if (state.viewStep === "step1") renderStep1(stage);
    else if (state.viewStep === "step2") renderStep2(stage);
    else if (state.viewStep === "step3") renderStep3(stage);
    else if (state.viewStep === "step4") renderStep4(stage);
    else renderStep5(stage);
  }

  /* ---------------- Step 0 · 写灵感（零废话、零重复标题） ---------------- */
  function renderStep0(container) {
    let optOpen = false;
    let pickedPillars = [];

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

      $("s0-opt-summary").textContent = pickedPillars.length
        ? ` · ${pickedPillars.map((p) => PILLAR_ZH[p]).join(" > ")}`
        : "";
    }
    renderPillarChips();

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

    $("s0-opt-toggle").onclick = () => {
      optOpen = !optOpen;
      $("s0-opt-panel").classList.toggle("hidden", !optOpen);
      $("s0-opt-caret").textContent = optOpen ? "▾" : "▸";
    };

    $("s0-fill-demo").onclick = () => {
      playTone("pick");
      $("s0-nl").value =
        "想做一款雨夜复古当铺 2D 独立游戏《雨夜记忆当铺》，顾客拿珍贵回忆来典当换情报，但我每收下一段回忆就必须忘掉一件关于自己的真相。";
      if (optOpen) $("s0-name").value = "雨夜记忆当铺";
    };

    $("s0-submit").onclick = async () => {
      const text = $("s0-nl").value.trim();
      if (!text) {
        toast("先随便写几句游戏想法吧", "err");
        $("s0-nl").focus();
        return;
      }
      const btn = $("s0-submit");
      btn.disabled = true;
      btn.textContent = "AI 团队头脑风暴中…";
      state.chatMessages = [];
      startLiveWait({ speaker_key: "lead_designer", speaker_name: "主策划", suit: "★" }, "正在阅读你的想法并召集发牌小组…", { openDrawer: true });
      try {
        const data = await api("POST", "/api/projects", {
          project_name: $("s0-name").value.trim(),
          input_mode: "natural_language",
          raw_paragraph: text,
          seed_idea: text,
          scope_tier: $("s0-scope").value,
          ideation_mode: $("s0-ideation").value,
          lead_pillars: pickedPillars.length ? pickedPillars : null,
          preferred_engine_plugin: ($("s0-engine-plugin")?.value || "").trim() || null,
        });
        finishLiveWait();
        await refreshProjectsList();
        applySessionPayload(data, { autoFollowStage: true, triggerDeal: true });
        const modeLabel = IDEATION_ZH[data.session.boundary?.ideation_mode] || "多角度发散脑洞";
        const isAuto = $("s0-ideation").value === "auto";
        toast(isAuto ? `已按你的想法自动采用「${modeLabel}」` : `已生成「${modeLabel}」创意牌`, "ok");
      } catch (err) {
        finishLiveWait();
        toast(err.message, "err");
        btn.disabled = false;
        btn.textContent = "生成创意牌 →";
      }
    };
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
    const totalAnglesForPillar = state.meta?.angle_deck?.pillar_counts?.[ps.pillar]?.total || 24;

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
    } else if (checkedIds.length === 1) {
      primaryBtnText = lockBtnLabel;
      primaryAction = "commit";
      canCommit = true;
    } else if (!fusionMatches) {
      primaryBtnText = fusionUI.requiresPrimary
        ? `按主次融合检验 (${checkedIds.length} 张)`
        : `编织叙事定调 (${checkedIds.length} 张)`;
      primaryAction = "fuse";
    } else if (fusion.overall === "COMPATIBLE") {
      dockExtraCls = " compatible";
      const okReason = fusion.pair_results[0]?.reason || "所选卡牌组合契合顺畅";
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
          <div class="fp-head">
            <span class="fp-badge">${suit} 融合定调预览</span>
            <strong class="fp-title">${esc(fusion.synthesized_title || `${curZh}融合方案`)}</strong>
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
          <span class="stage-tag">第 ${ps.reroll_count + 1} 次 Roll · 「${curZh}」专属词库已看 ${seenCount}/${totalAnglesForPillar} 视角</span>
        </div>
        <div class="stage-bar-tools">
          <button class="quiet-btn gold-outline" id="btn-reroll" title="在本维度内随机重抽一批全新视角，融合区已挑卡牌不会丢失">↻ 随机 Roll 一批</button>
          ${deadCards.length ? `<button class="quiet-btn" id="btn-view-red">已筛除 (${deadCards.length})</button>` : ""}
        </div>
      </div>

      ${upstreamBannerHtml}

      <section class="${gridCls}" id="card-table-grid">${cardsHtml}</section>

      <footer class="fusion-footer">${trayHtml}</footer>
    `;

    attachCardGlint(container);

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
    openModal(
      `${card.title}`,
      `${pZh}维度 · 切入角度：${card.angle_name} · ${feasText}`,
      `
        <div class="kv-card" style="border-color:var(--gold-border-soft)"><div class="k" style="color:var(--gold)">${esc(labels.pitch)}</div><div class="v">${esc(card.pitch || "")}</div></div>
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
          <div class="err-banner" style="margin:12px 0; word-break:break-word;">${esc(err)}</div>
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

    const pileACards = s2.pile_a_proposals.length
      ? s2.pile_a_proposals
          .map((p) => {
            const dec = decMap[p.proposal_id];
            const isHard = p.severity === "HARD_CONSTRAINT";
            const rSuit = ROLE_SUIT[p.reviewer_role] || "✦";
            return `
              <article class="game-card interactive opinion-card${dec ? " decided" : ""}">
                <div>
                  <div class="opinion-head">
                    <span class="opinion-role">${rSuit} ${ROLE_ZH[p.reviewer_role] || p.reviewer_role}</span>
                    <span class="sev-pill ${isHard ? "hard" : "soft"}">${isHard ? "必须解决" : "优化建议"}</span>
                  </div>
                  <div class="opinion-body" style="margin-top:10px;">${esc(p.failure_reason)}</div>
                  <div class="opinion-alt">建议改法：${esc(p.proposed_alternative)}</div>
                </div>
                <div class="opinion-actions">
                  ${
                    dec
                      ? `<span class="sev-pill ok">✓ ${esc(PILE_A_DECISION_ZH[dec.action] || dec.action)}</span>`
                      : `
                        <button class="quiet-btn gold-outline" data-pa="${esc(p.proposal_id)}" data-act="ACCEPT">采纳</button>
                        ${isHard ? "" : `<button class="quiet-btn" data-pa="${esc(p.proposal_id)}" data-act="REJECT_TO_BACKLOG">跳过</button>`}
                        <button class="quiet-btn" data-pa="${esc(p.proposal_id)}" data-act="ESCALATE_TO_PILE_B">移入分歧</button>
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
            const arenaHtml =
              leftP && rightP
                ? `
                  <div class="duel-arena">
                    <div class="duel-side-card">
                      <div class="opinion-head"><span class="opinion-role">${ROLE_SUIT[leftP.reviewer_role] || ""} ${ROLE_ZH[leftP.reviewer_role]}</span><span class="sev-pill soft">观点 A</span></div>
                      <div class="opinion-body">${esc(leftP.proposed_alternative)}</div>
                    </div>
                    <div class="duel-vs">VS</div>
                    <div class="duel-side-card">
                      <div class="opinion-head"><span class="opinion-role">${ROLE_SUIT[rightP.reviewer_role] || ""} ${ROLE_ZH[rightP.reviewer_role]}</span><span class="sev-pill soft">观点 B</span></div>
                      <div class="opinion-body">${esc(rightP.proposed_alternative)}</div>
                    </div>
                  </div>
                `
                : `<div class="opinion-body">${esc(c.triage_reason)}</div>`;

            let abHtml = "";
            if (c.status === "AWAITING_HUMAN_AB" && c.human_ab_options.length) {
              abHtml = `
                <div class="ab-card-pair">
                  ${c.human_ab_options
                    .map(
                      (o) => `
                        <button class="game-card interactive gold-card ab-play-card" data-ab-conf="${esc(c.conflict_id)}" data-ab-opt="${esc(o.option_id)}">
                          <span class="ribbon-tag">方案 ${esc(o.option_id)}</span>
                          <strong>${esc(o.label)}</strong>
                          <p>需要付出的代价：${esc(o.tradeoff)}</p>
                        </button>
                      `
                    )
                    .join("")}
                </div>
              `;
            }

            return `
              <div class="game-card ${c.status !== "RESOLVED" ? "gold-card" : ""} duel-table">
                ${arenaHtml}
                ${abHtml}
                <div class="duel-exits">
                  ${
                    c.status === "RESOLVED"
                      ? `<span class="sev-pill ok">✓ ${esc(EXIT_ZH[c.exit_type] || "已解决")}</span><span class="panel-hint" style="flex:1;">${esc(c.final_decision)}</span>`
                      : c.status === "OPEN"
                        ? `
                          <div style="display:flex; gap:8px; flex-wrap:wrap; margin-left:auto;">
                            <button class="quiet-btn gold-outline" data-pb="${esc(c.conflict_id)}" data-exit="COMPROMISE_THIRD_WAY">折中处理</button>
                            <button class="quiet-btn" data-pb="${esc(c.conflict_id)}" data-exit="PILLAR_WEIGHT_RULING">按优先方向</button>
                            <button class="quiet-btn" data-pb="${esc(c.conflict_id)}" data-exit="HUMAN_AB_CHOICE">让我二选一</button>
                          </div>
                        `
                        : `<span class="panel-hint" style="color:var(--gold);">点选上方「方案 A」或「方案 B」</span>`
                  }
                </div>
              </div>
            `;
          })
          .join("")
      : `<div class="panel-hint" style="text-align:center;">本轮没有跨部门观点分歧。</div>`;

    const verdictHtml = latestDiff
      ? `
        <div class="verdict-strip">
          ${Object.entries(latestDiff.reviewer_verdicts)
            .map(([r, v]) => `<div class="seal-mini-card"><span class="status-dot ${v === "OK" ? "ok" : "danger"}"></span><span>${ROLE_SUIT[r] || ""} ${ROLE_ZH[r] || r} · ${v === "OK" ? "确认通过" : "提出异议"}</span></div>`)
            .join("")}
        </div>
      `
      : "";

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
            <button class="quiet-btn" id="btn-view-tree">查看完整大纲</button>
            ${latestDiff ? `<button class="quiet-btn" id="btn-view-diff">修改记录</button>` : ""}
          </div>
        </div>

        <section class="game-card draft-summary-card">
          <div class="ds-head">
            <span class="ds-badge">当前方案草案 · ${esc(skel.version || "v1")}</span>
            <span class="panel-hint">${(skel.systems || []).length} 个核心系统 · ${(skel.world_regions || []).reduce((n, r) => n + (r.leaves?.length || 0), 0)} 个关键场景</span>
          </div>
          ${skel.core_loop_overview ? `<p class="ds-loop">${esc(skel.core_loop_overview)}</p>` : ""}
          <div class="ds-groups">
            ${sysSummaryHtml ? `<div class="ds-row"><span class="ds-label">核心系统</span><div class="ds-chips">${sysSummaryHtml}</div></div>` : ""}
            ${sceneSummaryHtml ? `<div class="ds-row"><span class="ds-label">关键场景</span><div class="ds-chips">${sceneSummaryHtml}</div></div>` : ""}
          </div>
        </section>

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
                            <div class="panel-hint" style="margin-top:4px; word-break:break-word;">${esc(reviewErrors[r] || "模型评审调用失败或超时")}</div>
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
        ${s2.last_error ? `<div class="err-banner" style="margin-top:12px;">最近一次流程错误：${esc(s2.last_error)}</div>` : ""}

        <div>
          <div class="section-label-row">
            <h3>修改建议</h3>
          </div>
          <div class="opinion-spread">${pileACards}</div>
        </div>

        <div>
          <div class="section-label-row">
            <h3>观点分歧</h3>
          </div>
          ${pileBDuels}
        </div>

        ${verdictHtml}

        <footer class="fusion-footer">
          ${
            isFrozen
              ? `<button class="primary-btn" id="btn-goto-step3">展开详细设计 →</button>`
              : `<button class="primary-btn" id="btn-merge-diff" ${pendingA || pendingB || isReviewIncomplete ? "disabled" : ""}>${
                  isReviewIncomplete ? "请先补齐未完成的评审" : "确认以上决定 →"
                }</button>`
          }
        </footer>
      </div>
    `;

    attachCardGlint(container);
    $("btn-step2-replay").onclick = () => replayDiscussion();
    $("btn-view-tree").onclick = () => openArchiveDrawer("tree");

    const diffBtn = $("btn-view-diff");
    if (diffBtn && latestDiff) {
      diffBtn.onclick = () =>
        openModal(
          "本次大纲修改记录",
          `从 ${latestDiff.from_version} 更新至 ${latestDiff.to_version}`,
          `
            <div class="kv-card"><div class="k">修改内容</div><div class="v">${latestDiff.changes.map((c) => `• ${esc(c.summary)}`).join("<br/>") || "无"}</div></div>
            <div class="kv-card"><div class="k">波及的模块范围</div><div class="v">${latestDiff.blast_radius_summary.map((x) => `• ${esc(x)}`).join("<br/>") || "未影响全局设定"}</div></div>
          `
        );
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
        try {
          const data = await api("POST", `/api/projects/${encodeURIComponent(s.project_id)}/step2/pile-a`, {
            proposal_id: btn.dataset.pa,
            action: btn.dataset.act,
          });
          applySessionPayload(data, { autoFollowStage: false });
        } catch (err) {
          toast(err.message, "err");
        }
      };
    });

    container.querySelectorAll("[data-pb]").forEach((btn) => {
      btn.onclick = async () => {
        playTone("fuse");
        try {
          const data = await api("POST", `/api/projects/${encodeURIComponent(s.project_id)}/step2/pile-b`, {
            conflict_id: btn.dataset.pb,
            preferred_exit: btn.dataset.exit,
          });
          applySessionPayload(data, { autoFollowStage: false });
        } catch (err) {
          toast(err.message, "err");
        }
      };
    });

    container.querySelectorAll("[data-ab-conf]").forEach((btn) => {
      btn.onclick = async () => {
        playTone("stamp");
        try {
          const data = await api("POST", `/api/projects/${encodeURIComponent(s.project_id)}/step2/pile-b`, {
            conflict_id: btn.dataset.abConf,
            human_choice: btn.dataset.abOpt,
          });
          applySessionPayload(data, { autoFollowStage: false });
          toast(`已选定方案 ${btn.dataset.abOpt}`, "ok");
        } catch (err) {
          toast(err.message, "err");
        }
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
          toast("各角色均已确认无异议，大纲已锁定", "ok");
        } catch (err) {
          finishLiveWait();
          mergeBtn.disabled = false;
          mergeBtn.textContent = "确认以上决定 →";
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

  /* ---------------- Step 3 · 展开设计 ---------------- */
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
              <span class="stage-tag">${skel.systems.length} 个核心系统 · ${skel.world_regions.reduce((a, r) => a + r.leaves.length, 0)} 个关键场景</span>
            </div>
            <button class="primary-btn" id="btn-run-step3">生成详细设计 →</button>
          </div>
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
      $("btn-run-step3").onclick = async () => {
        const el = $("btn-run-step3");
        el.disabled = true;
        el.textContent = "各专家并行撰写中…";
        playTone("deal");
        startLiveWait({ speaker_key: "specialist:system", speaker_name: "系统专家", suit: "⬡" }, "正在召集各部门同时展开系统规则与场景细节…", { openDrawer: true });
        try {
          const data = await api("POST", `/api/projects/${encodeURIComponent(s.project_id)}/step3/fill`, {});
          finishLiveWait();
          applySessionPayload(data, { autoFollowStage: true });
          toast("详细设计已生成", "ok");
        } catch (err) {
          finishLiveWait();
          el.disabled = false;
          el.textContent = "生成详细设计 →";
          toast(err.message, "err");
        }
      };
      return;
    }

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
              <p>${esc(sf.core_rules)}</p>
            </div>
            <div class="card-foot"><span>${esc(sf.sys_id)}</span><span>查看规则详情</span></div>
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
        return ec ? `<article class="game-card echo-play-card"><h4>${DISC_SUIT[d]} ${DISC_ZH[d]}</h4><p>${esc(ec.summary)}</p></article>` : "";
      })
      .join("");

    container.innerHTML = `
      <div class="table-section">
        <div class="stage-bar">
          <div class="stage-bar-left">
            <h2>详细设计</h2>
            <span class="stage-tag">点击卡片看详情</span>
          </div>
          <div class="stage-bar-tools">
            <button class="quiet-btn" id="btn-preview-gdd">预览策划案</button>
            <button class="primary-btn" id="btn-run-step4">质量体检 →</button>
          </div>
        </div>
        <div class="deck-spread-row">${sysCards}${worldCards}</div>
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
        openModal(
          sf.system_deliverable.title,
          `系统编号 ${sf.sys_id} · 对应章节 ${sf.gdd_id}`,
          `
            <div class="kv-card"><div class="k">玩法规则拆解</div><div class="v">何时触发：${esc(sf.entry_trigger)}<br/>核心规则：${esc(sf.core_rules)}<br/>成功条件：${esc(sf.win_exit)}<br/>失败后果：${esc(sf.fail_exit)}<br/>验收标准：${esc(sf.acceptance_oracle)}</div></div>
            ${sf.anchor_polish_note ? `<div class="kv-card" style="border-color:var(--gold-border-soft)"><div class="k" style="color:var(--gold)">★ 重点体验打磨说明</div><div class="v">${esc(sf.anchor_polish_note)}</div></div>` : ""}
          `
        );
      };
    });
    container.querySelectorAll("[data-inspect-world]").forEach((el) => {
      el.onclick = () => {
        playTone("pick");
        const wf = s3.world_fills[el.dataset.inspectWorld];
        openModal(
          `关键场景 · ${wf.scene_id}`,
          `关联模块：${wf.linked_gdd_refs.join(", ")}`,
          `
            <div class="kv-card"><div class="k">场景情绪节奏</div><div class="v">${wf.emotion_beats.map((b) => esc(b)).join("<br/>")}</div></div>
            <div class="kv-card"><div class="k">涉及的制作清单</div><div class="v">${wf.deliverables.map((d) => `• [${esc(d.req_id)}] ${esc(d.title)}`).join("<br/>")}</div></div>
          `
        );
      };
    });
    $("btn-preview-gdd").onclick = () =>
      openModal("完整策划案预览", "完整的玩法、剧情与视听方案总览", `<pre class="code-block">${esc(s3.reduced_master_gdd_md)}</pre>`);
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

  /* ---------------- Step 4 · 质量体检 ---------------- */
  function renderStep4(container) {
    const s = state.session;
    const report = s.step4_reports.length ? s.step4_reports[s.step4_reports.length - 1] : null;
    if (!report) return renderStep3(container);

    const checkLabels = {
      five_slots_complete: "系统规则完整",
      no_placeholder_words_clean: "无未填占位词",
      linked_gdd_ref_integrity: "需求来源可追溯",
      gdd_bidirectional_na_closed: "各部门清单无遗漏",
      system_no_how_blacklist_clean: "只写玩法不绑代码",
      cross_table_state_event_closed: "状态与设定前后一致",
      pacing_and_cognitive_load_audit: "开局 5 分钟易上手",
      understanding_echo_aligned: "四部门复述齐全",
      feasibility_cold_reader_audit: "玩家盲测体验通过",
    };

    const sealCards = Object.entries(checkLabels)
      .map(([k, label]) => `<div class="game-card audit-seal-card"><span>${label}</span><span class="status-dot ${report.mechanical_checks[k] ? "ok" : "danger"}"></span></div>`)
      .join("");

    const issuesHtml = (report.issues || []).length
      ? `
        <div class="audit-issues-list">
          ${report.issues
            .map(
              (iss) => `
                <article class="game-card audit-issue-card">
                  <div class="opinion-head">
                    <span class="opinion-role">${esc(iss.target_tree_path || "全局检查")}</span>
                    <span class="sev-pill ${iss.severity === "BLOCKING" ? "hard" : "soft"}">${iss.severity === "BLOCKING" ? "需修复" : "建议优化"}</span>
                  </div>
                  <div class="opinion-body" style="margin-top:6px;">${esc(iss.message)}</div>
                  ${iss.suggested_fix ? `<div class="opinion-alt">建议改法：${esc(iss.suggested_fix)}</div>` : ""}
                </article>
              `
            )
            .join("")}
        </div>
      `
      : "";

    const blockers = report.issues.filter(i => i.severity === "BLOCKING").length;
    const canProceedStep5 = Boolean(report.passed || report.fuse_tripped_for_human);

    container.innerHTML = `
      <div class="table-section" style="max-width:880px;">
        <div class="stage-bar">
          <div class="stage-bar-left">
            <h2>质量体检 · 第 ${report.round_index} 轮 · 已修补 ${s.step4_patch_rounds} 轮</h2>
            <span class="stage-tag">${report.passed ? "9/9 项全部通过" : `${blockers} 项阻塞`} · 前5分钟新概念 ${report.first_5min_new_concepts}/3</span>
          </div>
          <div class="stage-bar-tools">
            <button class="ghost-btn" id="btn-re-audit">重检</button>
            ${!canProceedStep5 ? `<button class="primary-btn" id="btn-step4-autofix">✦ 一键自动修复并重检</button>` : ""}
            <button class="${canProceedStep5 ? "primary-btn" : "quiet-btn"}" id="btn-goto-step5" ${canProceedStep5 ? "" : "disabled"}>确认定稿 →</button>
          </div>
        </div>
        ${report.repair_note ? `<p>${esc(report.repair_note)}</p>` : ""}
        ${report.fuse_tripped_for_human ? `<p>已熔断 · ${esc(report.fuse_reason || "请人工裁决")}</p>` : ""}
        <div class="audit-seal-grid">${sealCards}</div>
        <div class="game-card gold-card" style="padding:15px 20px; display:flex; align-items:center; justify-content:space-between; gap:12px;">
          <span style="font-size:13.5px; color:var(--text-sub);">${esc(report.auditor_notes)}</span>
          <span class="sev-pill ${report.passed ? "ok" : "hard"}">${report.passed ? "通过" : `${blockers} 项阻塞`}</span>
        </div>
        ${issuesHtml}
      </div>
    `;

    $("btn-re-audit").onclick = async () => {
      const data = await api("POST", `/api/projects/${encodeURIComponent(s.project_id)}/step4/audit`, {});
      applySessionPayload(data, { autoFollowStage: false });
      state.viewStep = "step4";
      renderAll();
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
          autoFixBtn.textContent = "✦ 一键自动修复并重检";
          toast(err.message, "err");
        }
      };
    }
    $("btn-goto-step5").onclick = () => {
      state.viewStep = "step5";
      renderAll();
    };
  }

  /* ---------------- Step 5 · 确认定稿 ---------------- */
  function renderStep5(container) {
    const s = state.session;
    const rev = state.directorReview || {};
    const isFrozen = s.stage === "FROZEN";

    const audit = s.step4_reports.at(-1);
    const override = audit?.fuse_tripped_for_human && !audit.passed;
    const review = override ? `
      <div class="game-card">
        <p>第 ${audit.round_index} 轮熔断 · ${esc(audit.fuse_reason)}。请逐项签署主观阻塞，机械错误仍会被编排拒收。</p>
        ${audit.issues.filter(i => i.severity === "BLOCKING").map(i => `
          <div><label>${i.layer === "4B_EXPERIENCE" ?
              `<input type="checkbox" name="override" value="${esc(i.issue_id)}"> 签署豁免` : "机械硬错误"}
          ${esc(i.issue_id)} · ${esc(i.target_tree_path)} · ${esc(i.message)}</label></div>`).join("")}
        <input class="input" id="signer" placeholder="签署人姓名或账号（必填）">
      </div>` : "";

    const echoBrief = ["system", "narrative", "art", "audio"]
      .map((d) => {
        const ec = (rev.understanding_echoes || {})[d];
        return ec ? `<div class="kv-card"><div class="k">${DISC_SUIT[d]} ${DISC_ZH[d]}</div><div class="v">${esc(ec.summary)}</div></div>` : "";
      })
      .join("");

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

    const actionBarHtml = isFrozen
      ? `
        <div class="signoff-bar" style="justify-content:space-between; flex-wrap:wrap;">
          <div style="display:flex; gap:10px; flex-wrap:wrap;">
            <button class="quiet-btn" id="btn-view-bundle">查看方案文档</button>
            <button class="quiet-btn gold-outline" id="btn-open-delta">局部修改出新版</button>
          </div>
          <div style="display:flex; gap:10px; flex-wrap:wrap;">
            <button class="quiet-btn" id="btn-push-to-orch-review">送入待确认引擎</button>
            <button class="primary-btn" id="btn-push-to-orch">✦ 送入制作并启动编排 →</button>
          </div>
        </div>
      `
      : `
        <div class="signoff-bar">
          ${review}
          <input id="signoff-note" class="input" placeholder="定稿备注（可选）" />
          <button class="primary-btn" id="btn-freeze-signoff">✦ 确认定稿并导出</button>
        </div>
      `;

    container.innerHTML = `
      <div class="table-section" style="max-width:820px;">
        <div class="stage-bar">
          <div class="stage-bar-left">
            <h2>${isFrozen ? "已定稿导出" : "确认定稿"}</h2>
          </div>
          <div class="stage-bar-tools">
            <button class="quiet-btn" id="btn-open-adr">决策记录 (${(rev.adr_summaries || []).length})</button>
          </div>
        </div>

        <div class="game-card gold-card signoff-card">
          <p class="signoff-pitch">${esc(rev.ten_sec_store_pitch || rev.core_experience_promise || "")}</p>
          <div class="signoff-echo-grid">${echoBrief}</div>
          ${sparks}
          ${actionBarHtml}
        </div>
      </div>
    `;

    $("btn-open-adr").onclick = () => openArchiveDrawer("adr");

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
          const data = await api("POST", `/api/projects/${encodeURIComponent(s.project_id)}/step5/freeze`, {
            approved_by: override ? $("signer").value.trim() : "human_director",
            ...(override ? {
              override_ids: [...container.querySelectorAll('input[name="override"]:checked')].map(el => el.value),
              report_sha256: rev.report_sha256,
            } : {}),
            note: $("signoff-note").value.trim(),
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
        openModal(
          "策划方案已定稿",
          "方案文件已导出，可在统一工作台中继续进入制作排程",
          `<div class="kv-card"><div class="k">导出目录</div><div class="v"><code>${esc(s.frozen_handoff_dir || "")}</code></div></div>`
        );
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
        });
        const dispMsg = (res.dispatched_groups || []).length
          ? `，已派发 ${res.dispatched_groups.join("、")}`
          : "";
        toast(
          res.auto_started
            ? `已启动第二层编排（${res.spec_version}${dispMsg}）`
            : `已送入制作排程（${res.spec_version}），请确认引擎方案`,
          "ok"
        );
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
      { id: "boundary", label: "背景与筛掉方案" },
      { id: "tree", label: "设计大纲" },
      { id: "adr", label: `决策记录 (${s.adr_entries.length})` },
      { id: "canon", label: `核心设定 (${s.canon_entries.length})` },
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
      body.innerHTML = `
        <div class="kv-card"><div class="k">你的原始想法</div><div class="v">${esc(b.seed_idea)}</div></div>
        <div class="kv-card"><div class="k">项目设定</div><div class="v">规模：${esc(SCOPE_ZH[b.scope_tier] || b.scope_tier)}<br/>优先方向：${(b.lead_pillars || []).map((x) => PILLAR_ZH[x] || x).join(" > ")}<br/>创意方式：${esc(IDEATION_ZH[b.ideation_mode] || b.ideation_mode)}</div></div>
        ${b.negatives && b.negatives.length ? `<div class="kv-card"><div class="k">你提到的避坑要求</div><div class="v">${b.negatives.map((n) => `• ${esc(n)}`).join("<br/>")}</div></div>` : ""}
        <div class="kv-card"><div class="k">系统自动筛掉的不合适方案（${dead.length} 个）</div><div class="v">${
          dead.length ? dead.map((c) => `• 「${esc(c.title)}」${esc(c.screen_note)}`).join("<br/>") : "本轮没有被筛掉的方案"
        }</div></div>
      `;
    } else if (tabId === "tree") {
      const skel = s.step2.frozen_skeleton || s.step2.current_skeleton;
      body.innerHTML = skel
        ? `
          <div class="kv-card"><div class="k">大纲版本 ${esc(skel.version)}</div><div class="v">系统模块 ${skel.systems.length} 个 · 场景区域 ${skel.world_regions.length} 个</div></div>
          <div class="kv-card"><div class="k">核心系统</div><div class="v">${skel.systems.map((x) => `• <b>${esc(x.name || x.sys_id)}</b>：${esc(x.summary || x.player_feeling || "")}`).join("<br/>") || "暂无"}</div></div>
          <div class="kv-card"><div class="k">关键场景</div><div class="v">${skel.world_regions.map((w) => `• <b>${esc(w.name || w.region_id)}</b>：${esc(w.atmosphere || w.summary || "")}`).join("<br/>") || "暂无"}</div></div>
        `
        : `<div class="panel-hint">选完创意方向后，这里会展示完整的设计大纲。</div>`;
    } else if (tabId === "adr") {
      body.innerHTML = s.adr_entries.length
        ? s.adr_entries.map((a) => `<div class="kv-card"><div class="k">${esc(a.adr_id)} · ${esc(a.trigger)}</div><div class="v"><b>最终决定：</b>${esc(a.decision)}<br/><b>原因：</b>${esc(a.rationale)}</div></div>`).join("")
        : `<div class="panel-hint">暂无重要决策记录。</div>`;
    } else if (tabId === "canon") {
      body.innerHTML = s.canon_entries
        .map((c) => `<div class="kv-card"><div class="k">${esc(c.name)}</div><div class="v">${c.immutable_facts.map((f) => `• ${esc(f)}`).join("<br/>")}</div></div>`)
        .join("");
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

  function openDeltaRfcModal(prefill = null) {
    const s = state.session;
    const allReqs = [];
    for (const d of ["system", "narrative", "art", "audio"]) {
      for (const item of s.step3.reduced_requirements[d]?.stage_deliverables || []) allReqs.push(item.req_id);
    }
    const defaultImpact = allReqs.includes("SYS-002") ? "SYS-002, AUD-002" : allReqs.slice(0, 2).join(", ");
    const rfcIdVal = prefill?.request_id || `CR-${Date.now().toString().slice(-6)}`;
    const rfcTierVal = prefill?.delta_tier || "TIER_A_LOCAL_TUNING";
    const rfcReqsVal = Array.isArray(prefill?.impacted_req_ids)
      ? prefill.impacted_req_ids.join(", ")
      : prefill?.impacted_req_ids || defaultImpact;
    const rfcProbVal = prefill?.problem_statement || "试玩反馈高危警示偏晚，玩家误以为仍处于安全区。";
    const rfcDeltaVal = prefill?.requested_delta || "将高危警示与紧绷音乐轨切入阈值从 60 下调至 50。";
    const rfcSourceVal = prefill?.trigger_source || "playtest_feedback";

    openModal(
      prefill ? `修改需求 · ${rfcIdVal}` : "基于当前版本做局部修改",
      `在 ${s.spec_version} 基础上定向调整部分内容，自动生成新版并对比改动`,
      `
        <div class="field-grid">
          <div class="field"><label>修改编号</label><input id="rfc-id" class="input" value="${esc(rfcIdVal)}" /></div>
          <div class="field">
            <label>修改范围</label>
            <select id="rfc-tier" class="select-box">
              <option value="TIER_A_LOCAL_TUNING" ${rfcTierVal === "TIER_A_LOCAL_TUNING" ? "selected" : ""}>小幅微调（直接修改对应模块并出新版）</option>
              <option value="TIER_B_CHAPTER_EXTEND" ${rfcTierVal === "TIER_B_CHAPTER_EXTEND" ? "selected" : ""}>新增章节/内容扩展</option>
              <option value="TIER_C_CORE_PIVOT" ${rfcTierVal === "TIER_C_CORE_PIVOT" ? "selected" : ""}>大改核心方向</option>
            </select>
          </div>
          <div class="field full"><label>涉及的任务编号（可选：${esc(allReqs.join(", "))}）</label><input id="rfc-reqs" class="input" value="${esc(rfcReqsVal)}" /></div>
          <div class="field full"><label>发现了什么问题</label><input id="rfc-prob" class="input" value="${esc(rfcProbVal)}" /></div>
          <div class="field full"><label>打算怎么改</label><input id="rfc-delta" class="input" value="${esc(rfcDeltaVal)}" /></div>
        </div>
        <div class="form-footer">
          <span class="panel-hint">小幅微调会自动更新对应文档并生成对比清单</span>
          <button class="primary-btn" id="btn-submit-rfc">生成新版本 →</button>
        </div>
      `
    );
    $("btn-submit-rfc").onclick = async () => {
      const btn = $("btn-submit-rfc");
      btn.disabled = true;
      try {
        const reqs = $("rfc-reqs").value.split(/[，,\s]+/).map((x) => x.trim()).filter(Boolean);
        const data = await api("POST", `/api/projects/${encodeURIComponent(s.project_id)}/delta-rfc`, {
          request_id: $("rfc-id").value.trim(),
          base_spec_version: s.spec_version,
          trigger_source: rfcSourceVal,
          delta_tier: $("rfc-tier").value,
          impacted_req_ids: reqs,
          problem_statement: $("rfc-prob").value.trim(),
          requested_delta: $("rfc-delta").value.trim(),
        });
        closeModal();
        await refreshProjectsList();
        applySessionPayload(data, { autoFollowStage: true });
        toast(`已生成新版本 ${data.session.spec_version}，请确认定稿`, "ok");
      } catch (err) {
        btn.disabled = false;
        toast(err.message, "err");
      }
    };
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

  function defaultModelEnv(provider) {
    if (provider === "magpie") return "MAGPIE_API_KEY";
    if (provider === "google" || provider === "gemini-cli" || provider === "agy-cli") return "GEMINI_API_KEY";
    if (provider === "anthropic" || provider === "claude-cli") return "ANTHROPIC_API_KEY";
    if (provider === "deepseek") return "DEEPSEEK_API_KEY";
    return "OPENAI_API_KEY";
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
    const magpieInfo = localEnv.magpie || { installed: false, running: false, api_base: "http://127.0.0.1:3425/v1", models: [] };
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
      adapter === "cli" ? ["agy-cli", "gemini-cli", "claude-cli", "codex-cli"] : ["magpie", "google", "openai", "anthropic", "deepseek", "custom"];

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
                        <input class="input" data-pool-field="api_base" data-pool-idx="${idx}" value="${esc(m.api_base || "")}" placeholder="接口地址（默认 http://127.0.0.1:3425/v1）" ${m.adapter === "cli" ? "disabled" : ""} />
                        <input class="input" data-pool-field="api_key_env" data-pool-idx="${idx}" value="${esc(m.api_key_env || defaultModelEnv(curProv))}" placeholder="环境变量名（可选）" />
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
          api_base: useMagpie ? magpieInfo.api_base || "http://127.0.0.1:3425/v1" : "",
          api_key_env: useMagpie ? "MAGPIE_API_KEY" : "OPENAI_API_KEY",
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
            models[idx].adapter = el.value;
            const nextP = providersFor(el.value)[0];
            models[idx].provider = nextP;
            if (el.value === "cli") models[idx].runtime = nextP;
            models[idx].api_key_env = defaultModelEnv(nextP);
            paint();
          } else if (field === "provider") {
            models[idx].provider = el.value;
            if (models[idx].adapter === "cli") models[idx].runtime = el.value;
            models[idx].api_key_env = defaultModelEnv(el.value);
            if (el.value === "magpie" && !models[idx].api_base) {
              models[idx].api_base = magpieInfo.api_base || "http://127.0.0.1:3425/v1";
              models[idx].has_api_key = true;
            }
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
    $("modal-title").textContent = title;
    $("modal-subtitle").textContent = subtitle || "";
    $("modal-body").innerHTML = html;
    $("modal-box").classList.toggle("wide", Boolean(wide));
    $("modal-backdrop").classList.remove("hidden");
    $("modal-box").classList.remove("hidden");
  }
  function closeModal() {
    $("modal-backdrop").classList.add("hidden");
    $("modal-box").classList.add("hidden");
    $("modal-box").classList.remove("wide");
  }
  function closeDrawer() {
    $("drawer-backdrop").classList.add("hidden");
    $("side-drawer").classList.add("hidden");
  }

  async function refreshProjectsList() {
    const res = await api("GET", "/api/projects");
    state.projects = res.projects || [];
  }
  async function loadProject(pid) {
    const data = await api("GET", `/api/projects/${encodeURIComponent(pid)}`);
    applySessionPayload(data, { autoFollowStage: true, triggerDeal: true });
  }

  async function boot() {
    if (IN_STUDIO) document.body.classList.add("in-studio");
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
    if ($("chat-pill")) {
      $("chat-pill").onclick = () => setChatOpen(true, { manual: true });
    }
    if ($("btn-chat-min")) {
      $("btn-chat-min").onclick = () => setChatOpen(false, { manual: true });
    }
    if ($("btn-chat-replay")) {
      $("btn-chat-replay").onclick = () => replayDiscussion();
    }
    connectLiveStream();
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
      state.pageMode = "workspace";
      state.viewStep = "step0";
      renderAll();
    };
    document.addEventListener("click", (e) => {
      if (!state.projectMenuOpen) return;
      const switcher = $("project-switcher");
      if (switcher && !switcher.contains(e.target)) setProjectMenuOpen(false);
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && state.projectMenuOpen) setProjectMenuOpen(false);
    });

    try {
      state.meta = await api("GET", "/api/meta");
      await refreshProjectsList();
      if (["#models", "#settings", "#models-library", "#models-orch", "#models-execution"].includes(location.hash)) {
        state.pageMode = "models";
        state.modelsLayer = { "#models-library": "library", "#models-orch": "orchestrator", "#models-execution": "execution" }[location.hash] || "library";
        renderAll();
      } else if (state.projects.length) {
        await loadProject(state.projects[0].project_id);
      } else {
        state.viewStep = "step0";
        renderAll();
      }
      emitL1State();
    } catch (err) {
      toast(`加载失败：${err.message}`, "err");
    }

    if (IN_STUDIO) {
      window.addEventListener("message", async (ev) => {
        if (ev.origin !== window.location.origin) return;
        const msg = ev.data || {};
        if (msg.type === "studio:select-project" && msg.project_id) {
          try {
            state.pageMode = "workspace";
            await refreshProjectsList();
            if (state.projects.some((p) => p.project_id === msg.project_id)) {
              await loadProject(msg.project_id);
            } else {
              renderAll();
              toast(`策划构思中暂无项目 ${msg.project_id}，可在此新建或切换其他项目`, "");
            }
          } catch (err) {
            toast(err.message, "err");
          }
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
        } else if (msg.type === "studio:request-state") {
          emitL1State();
        }
      });
    }
  }

  boot();
})();
