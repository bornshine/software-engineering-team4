/* ============================================================================
   游戏策划牌桌 · 极简易读交互前端
   - 面向零基础初次使用者：全部采用直白易懂的自然中文，隐藏底层工程术语
   - 视觉统一：深炭牌桌 + 哑光香槟金 + 高对比清晰排版 + 渐进式展开细节
   ============================================================================ */

(() => {
  const PILLAR_ZH = { narrative: "叙事", gameplay: "玩法", art: "美术", audio: "音频" };
  const PILLAR_SUIT = { narrative: "✦", gameplay: "◆", art: "◈", audio: "♪" };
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
    dealAnimKey: 0,
    soundOn: true,
    sse: null,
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
    const opts = { method, headers: {} };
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
    // 保留仍在当前维度融合区中的勾选状态；若未勾选但融合区有牌，默认勾上前 4 张方便直接融合
    const kept = state.trayCheckedIds.filter((id) => trayIds.has(id));
    if (kept.length > 0) {
      state.trayCheckedIds = kept;
    } else if (fusion?.selected_card_ids?.length) {
      state.trayCheckedIds = fusion.selected_card_ids.filter((id) => trayIds.has(id));
    } else {
      state.trayCheckedIds = tray.slice(0, 4).map((c) => c.card_id);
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

    $("btn-settings").classList.toggle("gold-outline", state.pageMode === "models");
    $("btn-sound").textContent = state.soundOn ? "音效 开" : "音效 关";
  }

  function renderAll() {
    renderTopbar();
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
                  <option value="diverge">头脑风暴（5 方向）</option>
                  <option value="refine">紧扣原设（3 方向）</option>
                </select>
              </div>
              <div class="field full">
                <label>优先方向<span class="field-note">（最多选 2 项，优先级高靠左）</span></label>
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
          if (pickedPillars.length >= 2) pickedPillars = [pickedPillars[0], p];
          else pickedPillars.push(p);
          renderPillarChips();
        };
        box.appendChild(btn);
      });

      $("s0-opt-summary").textContent = pickedPillars.length
        ? ` · ${pickedPillars.map((p) => PILLAR_ZH[p]).join(" > ")}`
        : "";
    }
    renderPillarChips();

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
      btn.textContent = "正在生成创意牌…";
      try {
        const data = await api("POST", "/api/projects", {
          project_name: $("s0-name").value.trim(),
          input_mode: "natural_language",
          raw_paragraph: text,
          seed_idea: text,
          scope_tier: $("s0-scope").value,
          ideation_mode: $("s0-ideation").value,
          lead_pillars: pickedPillars.length ? pickedPillars : null,
        });
        await refreshProjectsList();
        applySessionPayload(data, { autoFollowStage: true, triggerDeal: true });
        const modeLabel = IDEATION_ZH[data.session.boundary?.ideation_mode] || "多角度发散脑洞";
        const isAuto = $("s0-ideation").value === "auto";
        toast(isAuto ? `已按你的想法自动采用「${modeLabel}」` : `已生成「${modeLabel}」创意牌`, "ok");
      } catch (err) {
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

    // 本维度底部融合区（可在本维度内多次随机 Roll 牌，挑牌进融合区融合后锁定，进入下一维度）
    const checkedIds = state.trayCheckedIds.filter((id) => trayIdSet.has(id));
    const fusion = ps.fusion_check || s.tray_fusion_check;
    const fusionMatches =
      fusion &&
      checkedIds.length > 0 &&
      fusion.selected_card_ids.join(",") === checkedIds.join(",");

    const lockBtnLabel = nextLeadPillar
      ? `锁定「${curZh}」→ 进入「${nextZh}」`
      : `锁定「${curZh}」→ 进入评审`;

    let dockExtraCls = "";
    let captionHtml = "";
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
      primaryBtnText = `检查融合 (${checkedIds.length} 张)`;
      primaryAction = "fuse";
    } else if (fusion.overall === "COMPATIBLE") {
      dockExtraCls = " compatible";
      const okReason = fusion.pair_results[0]?.reason || "所选多轮卡牌融合顺畅";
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
      primaryBtnText = "重新检查";
      primaryAction = "fuse";
    }

    const roundLabelOf = (cid) => {
      const m = String(cid).match(/-R(\d+)-/);
      return m ? `R${Number(m[1]) + 1}` : "R1";
    };

    // 最后一维且仍有未选维度时，提供低调的自定义弹出菜单「+ 顺延下一维度」（绝不用原生灰 select）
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
        <div class="tray-dock pillar-${ps.pillar}${dockExtraCls}" id="tray-dock">
          <div class="tray-zone-badge pillar-${ps.pillar}">
            <span>${suit} ${curZh}融合区</span>
            <span class="tz-cnt">${trayCards.length}/6</span>
          </div>
          <div class="tray-cards">
            ${trayCards
              .map((tc) => {
                const isChecked = checkedIds.includes(tc.card_id);
                return `
                  <div class="tray-chip pillar-${tc.pillar}${isChecked ? " checked" : ""}" data-tray-toggle="${esc(tc.card_id)}" title="点击勾选/取消参与融合（双击可查看详情）">
                    <span class="tc-check">${isChecked ? "✓" : ""}</span>
                    <span class="tc-suit">${PILLAR_SUIT[tc.pillar] || "✦"}</span>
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
        ${captionHtml ? `<div class="fusion-caption">${captionHtml}</div>` : ""}
      `
      : `<div class="quiet-guide">${
          nextLeadPillar
            ? `在「${curZh}」维度可多次随机 Roll 牌，挑中心仪卡片进融合区融合 · 锁定后自动承接进入「${nextZh}」`
            : lockedUpstreams.length
              ? `当前「${curZh}」牌面已自动承接前置定调 · 可多次随机 Roll 牌挑进融合区，锁定后进入团队评审`
              : `点击卡片收入「${curZh}」融合区 · 可多次随机 Roll 牌跨轮挑选并融合定调`
        }</div>`;

    container.innerHTML = `
      <div class="stage-bar">
        <div class="stage-bar-left">
          <div class="pillar-stepper">${stepperHtml}</div>
          <span class="stage-tag">第 ${ps.reroll_count + 1} 次 Roll · 本维度已看 ${seenCount}/40 视角</span>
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

    // 融合区勾选参与融合 / 双击看详情 / 移出融合区
    container.querySelectorAll("[data-tray-toggle]").forEach((chip) => {
      const cid = chip.dataset.trayToggle;
      chip.onclick = (e) => {
        if (e.target.closest("[data-tray-rm]")) return;
        playTone("pick");
        if (state.trayCheckedIds.includes(cid)) {
          state.trayCheckedIds = state.trayCheckedIds.filter((x) => x !== cid);
        } else {
          if (state.trayCheckedIds.length >= 4) {
            toast("单次融合最多勾选 4 张卡片", "err");
            return;
          }
          state.trayCheckedIds.push(cid);
        }
        state.dealAnimKey = 0;
        renderStep1(container);
      };
      chip.ondblclick = (e) => {
        if (e.target.closest("[data-tray-rm]")) return;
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
      btn.disabled = true;
      btn.textContent = "正在随机 Roll…";
      try {
        const data = await api("POST", `/api/projects/${encodeURIComponent(s.project_id)}/step1/reroll`, {});
        applySessionPayload(data, { autoFollowStage: false, triggerDeal: true });
      } catch (err) {
        btn.disabled = false;
        btn.textContent = "↻ 随机 Roll 一批";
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
          : "锁定并生成评审中…";
      }
      try {
        const payload = { card_ids: checkedIds };
        if (extraNextPillar) payload.next_pillar = extraNextPillar;
        const data = await api("POST", `/api/projects/${encodeURIComponent(s.project_id)}/step1/tray/commit`, payload);
        state.trayCheckedIds = [];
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
    openModal(
      `${card.title}`,
      `切入角度：${card.angle_name} · ${feasText}`,
      `
        <div class="kv-card" style="border-color:var(--gold-border-soft)"><div class="k" style="color:var(--gold)">整体玩法设想</div><div class="v">${esc(card.pitch || "")}</div></div>
        <div class="kv-card"><div class="k">玩家核心操作</div><div class="v">${esc(card.core_verb)}</div></div>
        <div class="kv-card"><div class="k">好玩点与风险代价</div><div class="v">${esc(card.tension_tradeoff)}</div></div>
        <div class="kv-card"><div class="k">最抓人的记忆点</div><div class="v">${esc(card.angle_hook)}</div></div>
        <div class="kv-card"><div class="k">可行性评估</div><div class="v">适合玩家：${esc(card.target_audience || "-")}<br/>评估说明：${esc(card.screen_note || "-")}</div></div>
        ${
          card.yellow_shrink_plan
            ? `<div class="kv-card" style="border-color:rgba(207,160,88,0.4)"><div class="k" style="color:var(--warn)">轻量化落地建议</div><div class="v">${esc(card.yellow_shrink_plan)}</div></div>`
            : ""
        }
      `
    );
  }

  /* ---------------- Step 2 · 评审方案（清晰直白的建议与分歧拍板） ---------------- */
  function renderStep2(container) {
    const s = state.session;
    const s2 = s.step2;
    const skel = s2.current_skeleton;
    if (!skel) return renderStep1(container);

    const allPropMap = Object.fromEntries(s2.submissions.flatMap((sub) => sub.proposals).map((p) => [p.proposal_id, p]));
    const decMap = Object.fromEntries((s2.pile_a_decisions || []).map((d) => [d.proposal_id, d]));
    const pendingA = s2.pile_a_proposals.filter((p) => !decMap[p.proposal_id]).length;
    const pendingB = s2.pile_b_conflicts.filter((c) => c.status !== "RESOLVED").length;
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

    container.innerHTML = `
      <div class="table-section">
        <div class="stage-bar">
          <div class="stage-bar-left">
            <h2>评审方案</h2>
            <span class="stage-tag">${isFrozen ? "大纲已锁定" : `待处理：${pendingA} 条建议 · ${pendingB} 处分歧`}</span>
          </div>
          <div class="stage-bar-tools">
            <button class="quiet-btn" id="btn-view-tree">设计大纲</button>
            ${latestDiff ? `<button class="quiet-btn" id="btn-view-diff">修改记录</button>` : ""}
          </div>
        </div>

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
              : `<button class="primary-btn" id="btn-merge-diff" ${pendingA || pendingB ? "disabled" : ""}>确认以上决定 →</button>`
          }
        </footer>
      </div>
    `;

    attachCardGlint(container);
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
        mergeBtn.textContent = "正在合并并复核…";
        playTone("fuse");
        try {
          const data = await api("POST", `/api/projects/${encodeURIComponent(s.project_id)}/step2/merge`, {});
          applySessionPayload(data, { autoFollowStage: false });
          toast("各角色均已确认无异议，大纲已锁定", "ok");
        } catch (err) {
          mergeBtn.disabled = false;
          mergeBtn.textContent = "应用以上决定并确认一致 →";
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
        el.textContent = "生成中…";
        playTone("deal");
        try {
          const data = await api("POST", `/api/projects/${encodeURIComponent(s.project_id)}/step3/fill`, {});
          applySessionPayload(data, { autoFollowStage: true });
          toast("详细设计已生成", "ok");
        } catch (err) {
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
            <details class="kv-card"><summary style="cursor:pointer; color:var(--text-muted); font-size:12px;">展开原始任务数据结构</summary><pre class="code-block" style="margin-top:10px;">${esc(JSON.stringify(sf.system_deliverable, null, 2))}</pre></details>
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
      openModal("完整策划案预览 (MASTER_GDD.md)", "聚焦玩法与体验本身，不绑死底层技术代码", `<pre class="code-block">${esc(s3.reduced_master_gdd_md)}</pre>`);
    $("btn-run-step4").onclick = async () => {
      const b = $("btn-run-step4");
      b.disabled = true;
      b.textContent = "正在全面体检…";
      playTone("fuse");
      try {
        const data = await api("POST", `/api/projects/${encodeURIComponent(s.project_id)}/step4/audit`, {});
        applySessionPayload(data, { autoFollowStage: false });
        state.viewStep = "step4";
        renderAll();
        toast("质量体检已完成", "ok");
      } catch (err) {
        b.disabled = false;
        b.textContent = "开始质量体检 →";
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
      understanding_echo_aligned: "四部门理解一致",
      feasibility_cold_reader_audit: "玩家盲测体验通过",
    };

    const sealCards = Object.entries(checkLabels)
      .map(([k, label]) => `<div class="game-card audit-seal-card"><span>${label}</span><span class="status-dot ${report.mechanical_checks[k] ? "ok" : "danger"}"></span></div>`)
      .join("");

    container.innerHTML = `
      <div class="table-section" style="max-width:880px;">
        <div class="stage-bar">
          <div class="stage-bar-left">
            <h2>质量体检</h2>
            <span class="stage-tag">${report.passed ? "9/9 项全部通过" : `${report.issues.length} 项待修`} · 前5分钟新概念 ${report.first_5min_new_concepts}/3</span>
          </div>
          <div class="stage-bar-tools">
            <button class="ghost-btn" id="btn-re-audit">重检</button>
            <button class="primary-btn" id="btn-goto-step5" ${report.passed || report.fuse_tripped_for_human ? "" : "disabled"}>确认定稿 →</button>
          </div>
        </div>
        <div class="audit-seal-grid">${sealCards}</div>
        <div class="game-card gold-card" style="padding:15px 20px; display:flex; align-items:center; justify-content:space-between; gap:12px;">
          <span style="font-size:13.5px; color:var(--text-sub);">${esc(report.auditor_notes)}</span>
          <span class="sev-pill ${report.passed ? "ok" : "hard"}">${report.passed ? "通过" : `${report.issues.length} 待修`}</span>
        </div>
      </div>
    `;

    $("btn-re-audit").onclick = async () => {
      const data = await api("POST", `/api/projects/${encodeURIComponent(s.project_id)}/step4/audit`, {});
      applySessionPayload(data, { autoFollowStage: false });
      state.viewStep = "step4";
      renderAll();
    };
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
        <div class="sha-box">校验指纹：${esc(s.frozen_canonical_sha256 || "")}</div>
        <div class="signoff-bar" style="justify-content:space-between; flex-wrap:wrap;">
          <div style="display:flex; gap:10px; flex-wrap:wrap;">
            <button class="quiet-btn" id="btn-view-bundle">浏览导出文件</button>
            <button class="quiet-btn gold-outline" id="btn-open-delta">局部修改出新版</button>
          </div>
          <button class="primary-btn" id="btn-push-to-orch">✦ 送入第二层编排 →</button>
        </div>
      `
      : `
        <div class="signoff-bar">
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
            approved_by: "human_director",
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
    const pushBtn = $("btn-push-to-orch");
    if (pushBtn) {
      pushBtn.onclick = async () => {
        if (!IN_STUDIO) {
          openModal(
            "交接包已就绪 · 接入第二层编排",
            "当前为第一层独立启动模式，建议使用 studio_app.py 一键联调双层工作台",
            `
              <div class="kv-card"><div class="k">交接包目录</div><div class="v"><code>${esc(s.frozen_handoff_dir || "")}</code></div></div>
              <div class="kv-card"><div class="k">一键双层联合启动命令</div><div class="v"><pre class="code-block">python studio_app.py --mock --port 8080</pre></div></div>
            `
          );
          return;
        }
        pushBtn.disabled = true;
        pushBtn.textContent = "正在送入第二层编排…";
        playTone("fuse");
        try {
          const res = await studioApi("POST", "/api/studio/handoff-to-orchestrator", {
            project_id: s.project_id,
            handoff_dir: s.frozen_handoff_dir || "",
          });
          notifyStudio("studio:pushed-to-orchestrator", {
            project_id: res.project_id,
            spec_version: res.spec_version,
            load_mode: res.load_mode,
          });
          toast(`已送入第二层编排：${res.project_id} ${res.spec_version} (${res.load_mode})`, "ok");
        } catch (err) {
          toast(err.message, "err");
        } finally {
          pushBtn.disabled = false;
          pushBtn.textContent = "✦ 送入第二层编排 →";
        }
      };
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
      { id: "events", label: "操作日志" },
      { id: "runtime", label: "运行环境" },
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
        ? `<div class="kv-card"><div class="k">大纲版本 ${esc(skel.version)}</div><div class="v">系统模块 ${skel.systems.length} 个 · 场景区域 ${skel.world_regions.length} 个 · 共享状态 ${skel.symbol_registry.states.length} 项</div></div><pre class="code-block">${esc(JSON.stringify(skel, null, 2))}</pre>`
        : `<div class="panel-hint">选完创意方向后，这里会展示完整的设计大纲。</div>`;
    } else if (tabId === "adr") {
      body.innerHTML = s.adr_entries.length
        ? s.adr_entries.map((a) => `<div class="kv-card"><div class="k">${esc(a.adr_id)} · ${esc(a.trigger)}</div><div class="v"><b>最终决定：</b>${esc(a.decision)}<br/><b>原因：</b>${esc(a.rationale)}</div></div>`).join("")
        : `<div class="panel-hint">暂无重要决策记录。</div>`;
    } else if (tabId === "canon") {
      body.innerHTML = s.canon_entries
        .map((c) => `<div class="kv-card"><div class="k">${esc(c.name)}</div><div class="v">${c.immutable_facts.map((f) => `• ${esc(f)}`).join("<br/>")}</div></div>`)
        .join("");
    } else if (tabId === "events") {
      body.innerHTML = `<div class="panel-hint">正在加载日志…</div>`;
      const res = await api("GET", `/api/projects/${encodeURIComponent(s.project_id)}/events`);
      body.innerHTML = (res.events || [])
        .slice()
        .reverse()
        .map((ev) => `<div class="kv-card"><div class="k">#${ev.seq} · ${esc(ev.event_type)}</div><div class="v">${esc(JSON.stringify(ev.payload))}</div></div>`)
        .join("");
    } else if (tabId === "runtime") {
      body.innerHTML = `<pre class="code-block">${esc(JSON.stringify(state.meta || {}, null, 2))}</pre>`;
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
      prefill ? `来自第二层的变更回流 · ${rfcIdVal}` : "基于当前版本做局部修改",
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

  const MODEL_LAYERS = {
    deliberation: "讨论层 · 第一层 (15)",
    orchestrator: "编排层 · 第二层 (6)",
    execution: "执行层 · 第三层 (10~16)",
  };

  function modelPageHeader(extra = "") {
    return `<div class="stage-bar">
      <div class="stage-bar-left">
        <button type="button" class="quiet-btn" id="mp-back">← 返回工作台</button>
        <h2>模型配置</h2>
        <div class="layer-tabs" aria-label="模型配置层级">${Object.entries(MODEL_LAYERS).map(([key, label]) =>
          `<button type="button" data-model-layer="${key}" class="${state.modelsLayer === key ? "active" : ""}"
            aria-pressed="${state.modelsLayer === key}">${label}</button>`).join("")}</div>
      </div>
      ${extra}
    </div>`;
  }

  function bindModelPageNavigation(container) {
    const goBack = () => {
      state.pageMode = "workspace";
      if (["#models", "#settings", "#models-orch", "#models-execution"].includes(location.hash)) {
        history.replaceState(null, "", location.pathname + location.search);
      }
      renderAll();
    };
    $("mp-back").onclick = goBack;
    if ($("mp-back-bottom")) $("mp-back-bottom").onclick = goBack;
    container.querySelectorAll("[data-model-layer]").forEach((button) => {
      button.onclick = () => {
        if (state.modelsLayer === button.dataset.modelLayer) return;
        state.modelsLayer = button.dataset.modelLayer;
        void renderModelsPage(container);
      };
    });
  }

  function modelModeSwitch(mock) {
    return `<div class="mode-switch">
      <button type="button" id="set-mode-mock" class="${mock ? "active" : ""}" aria-pressed="${mock}">离线仿真 (Mock)</button>
      <button type="button" id="set-mode-live" class="${!mock ? "active" : ""}" aria-pressed="${!mock}">实时模型 (热插拔)</button>
    </div>`;
  }

  function defaultModelEnv(provider) {
    if (provider === "magpie") return "MAGPIE_API_KEY";
    if (provider === "google" || provider === "gemini-cli") return "GEMINI_API_KEY";
    if (provider === "anthropic" || provider === "claude-cli") return "ANTHROPIC_API_KEY";
    if (provider === "deepseek") return "DEEPSEEK_API_KEY";
    return "OPENAI_API_KEY";
  }

  async function renderModelsPage(container) {
    const renderId = ++state.modelsRenderId;
    const active = () => state.pageMode === "models" && state.modelsRenderId === renderId;
    if (state.modelsLayer === "execution") return renderExecutionModelsPage(container, active);
    container.innerHTML = `<section class="models-page">${modelPageHeader()}<div class="panel-hint" role="status">正在读取模型配置与本机 CLI 环境…</div></section>`;
    bindModelPageNavigation(container);

    const isOrch = state.modelsLayer === "orchestrator";
    const endpointBase = isOrch ? "/api/settings/orchestrator-workers" : "/api/settings/agents";
    let cfg;
    try {
      cfg = await api("GET", endpointBase);
    } catch (err) {
      if (!active()) return;
      container.innerHTML = `<section class="models-page">${modelPageHeader()}<div class="kv-card" role="alert"><div class="k">读取失败</div><div class="v">${esc(err.message)}</div></div></section>`;
      bindModelPageNavigation(container);
      return;
    }
    if (!active()) return;

    let forceMock = Boolean(cfg.force_mock);
    const localEnv = cfg.local_env || { clis: [], env_keys: {}, magpie: null };
    const magpieInfo = localEnv.magpie || { installed: false, running: false, api_base: "http://127.0.0.1:3425/v1", models: [] };
    const installedClis = (localEnv.clis || []).filter((c) => c.installed).map((c) => c.runtime);
    const defaultCli = installedClis[0] || "gemini-cli";

    const quick = {
      adapter: magpieInfo.running ? "api" : installedClis.length ? "cli" : "api",
      provider: magpieInfo.running ? "magpie" : installedClis.length ? defaultCli : "google",
      model: magpieInfo.running ? (magpieInfo.models.find((m) => m === "workbuddy/deepseek-v4.1-flash") || magpieInfo.models.find((m) => m.startsWith("workbuddy/")) || "") : "",
      api_base: magpieInfo.running ? (magpieInfo.api_base || "http://127.0.0.1:3425/v1") : "",
      api_key: "",
      _testing: false,
      _testRes: null,
    };

    const MAGPIE_WORKBUDDY_PRESETS = {
      // 第一层 · 讨论层（分组内全异构、按角色推荐倾向分配，采用 deepseek-v4.1-flash）
      "card_pool:0": "workbuddy/minimax-m4",
      "card_pool:1": "workbuddy/deepseek-v4.1-flash",
      "card_pool:2": "workbuddy/hy4std",
      feasibility_and_fusion_judge: "workbuddy/glm-5.4",
      lead_designer: "workbuddy/glm-5.4",
      "reviewer:commercial_player": "workbuddy/minimax-m4",
      "reviewer:narrative": "workbuddy/kimi-k3.1-pro",
      "reviewer:tech": "workbuddy/deepseek-v4.1-flash",
      "reviewer:art": "workbuddy/hy4std",
      conflict_triage: "workbuddy/hy4flash-free",
      "specialist:system": "workbuddy/deepseek-v4.1-flash",
      "specialist:narrative": "workbuddy/minimax-m4",
      "specialist:art": "workbuddy/hy4std",
      "specialist:audio": "workbuddy/glm-5.3-flash",
      post_write_auditor: "workbuddy/kimi-k3.1-pro",
      // 第二层 · 编排层（6 工种全异构，主程/系统开发/QA 跨三家厂商且支持视觉）
      ROLE_TECH_LEAD: "workbuddy/glm-5.4",
      ROLE_SYS_DEV: "workbuddy/deepseek-v4.1-flash",
      ROLE_NARRATIVE: "workbuddy/kimi-k3.1-pro",
      ROLE_ART_2D: "workbuddy/hy4std",
      ROLE_AUDIO: "workbuddy/hy4flash-free",
      ROLE_QA_INTEG: "workbuddy/minimax-m4",
    };

    const MAGPIE_WORKBUDDY_ROLE_RECS = {
      "card_pool:0": ["workbuddy/minimax-m4", "workbuddy/kimi-k3.1-pro", "workbuddy/glm-5.4"],
      "card_pool:1": ["workbuddy/deepseek-v4.1-flash", "workbuddy/glm-5.4", "workbuddy/hy4flash"],
      "card_pool:2": ["workbuddy/hy4std", "workbuddy/minimax-m4", "workbuddy/glm-5.3-flash"],
      feasibility_and_fusion_judge: ["workbuddy/glm-5.4", "workbuddy/deepseek-v4.1-flash", "workbuddy/hy4std"],
      lead_designer: ["workbuddy/glm-5.4", "workbuddy/kimi-k3.1-pro", "workbuddy/hy4std"],
      "reviewer:commercial_player": ["workbuddy/minimax-m4", "workbuddy/deepseek-v4.1-flash", "workbuddy/hy4flash"],
      "reviewer:narrative": ["workbuddy/kimi-k3.1-pro", "workbuddy/minimax-m4", "workbuddy/hy4std"],
      "reviewer:tech": ["workbuddy/deepseek-v4.1-flash", "workbuddy/glm-5.4", "workbuddy/glm-5.3-flash"],
      "reviewer:art": ["workbuddy/hy4std", "workbuddy/glm-5.3-flash", "workbuddy/minimax-m4"],
      conflict_triage: ["workbuddy/hy4flash-free", "workbuddy/glm-5.3-flash", "workbuddy/deepseek-v4.1-flash"],
      "specialist:system": ["workbuddy/deepseek-v4.1-flash", "workbuddy/glm-5.4", "workbuddy/hy4flash"],
      "specialist:narrative": ["workbuddy/minimax-m4", "workbuddy/kimi-k3.1-pro", "workbuddy/hy4std"],
      "specialist:art": ["workbuddy/hy4std", "workbuddy/glm-5.3-flash", "workbuddy/minimax-m4"],
      "specialist:audio": ["workbuddy/glm-5.3-flash", "workbuddy/hy4flash-free", "workbuddy/hy4flash"],
      post_write_auditor: ["workbuddy/kimi-k3.1-pro", "workbuddy/deepseek-v4.1-flash", "workbuddy/minimax-m4"],
      ROLE_TECH_LEAD: ["workbuddy/glm-5.4", "workbuddy/deepseek-v4.1-flash", "workbuddy/hy4std"],
      ROLE_SYS_DEV: ["workbuddy/deepseek-v4.1-flash", "workbuddy/glm-5.4", "workbuddy/glm-5.3-flash"],
      ROLE_NARRATIVE: ["workbuddy/kimi-k3.1-pro", "workbuddy/minimax-m4", "workbuddy/hy4std"],
      ROLE_ART_2D: ["workbuddy/hy4std", "workbuddy/glm-5.3-flash", "workbuddy/minimax-m4"],
      ROLE_AUDIO: ["workbuddy/hy4flash-free", "workbuddy/glm-5.3-flash", "workbuddy/hy4flash"],
      ROLE_QA_INTEG: ["workbuddy/minimax-m4", "workbuddy/deepseek-v4.1-flash", "workbuddy/hy4std"],
    };

    const agents = (cfg.agents || []).map((a) => ({
      ...a,
      _expanded: false,
      _newKey: "",
      _testing: false,
      _testRes: null,
    }));

    function providersFor(adapter) {
      if (adapter === "cli") return ["gemini-cli", "claude-cli", "codex-cli"];
      if (adapter === "mock") return ["mock"];
      return ["magpie", "google", "openai", "anthropic", "deepseek", "custom"];
    }

    function applyRecommendedPreset(agent, token) {
      if (token.endsWith("-cli")) {
        agent.adapter = "cli";
        agent.runtime = token;
        agent.provider = token;
        agent.model = "";
        agent.api_key_env = defaultModelEnv(token);
      } else if (token.startsWith("workbuddy/") || token.startsWith("auto/") || token.startsWith("doubao-work/")) {
        agent.adapter = "api";
        agent.provider = "magpie";
        agent.model = token;
        agent.api_base = agent.api_base || magpieInfo.api_base || "http://127.0.0.1:3425/v1";
        agent.api_key_env = "MAGPIE_API_KEY";
        agent.has_api_key = true;
      } else {
        agent.adapter = "api";
        if (token.startsWith("gemini")) agent.provider = "google";
        else if (token.startsWith("claude")) agent.provider = "anthropic";
        else if (token.startsWith("deepseek")) agent.provider = "deepseek";
        else agent.provider = "openai";
        agent.model = token;
        agent.api_key_env = defaultModelEnv(agent.provider);
      }
      agent._testRes = null;
    }

    function paint() {
      if (!active()) return;
      const magpiePillHtml = `<span class="env-pill${magpieInfo.running ? " ready" : ""}" title="${esc(
        magpieInfo.running
          ? `Magpie 反代网关在线：${magpieInfo.api_base}（可用模型 ${magpieInfo.models.length} 个）`
          : magpieInfo.installed
            ? `已安装 Magpie (${magpieInfo.path})，但网关未运行`
            : "未检测到本机 Magpie"
      )}"><span class="status-dot ${magpieInfo.running ? "ok" : "warn"}"></span>magpie${magpieInfo.running ? ` (${magpieInfo.models.length})` : ""}</span>`;
      const envPillsHtml =
        magpiePillHtml +
        (localEnv.clis || [])
          .map(
            (c) =>
              `<span class="env-pill${c.installed ? " ready" : ""}" title="${esc(c.path || "未安装")}">
                 <span class="status-dot ${c.installed ? "ok" : "warn"}"></span>${esc(c.runtime)}
               </span>`
          )
          .join("");

      const qProvOpts = providersFor(quick.adapter);
      if (!qProvOpts.includes(quick.provider)) quick.provider = qProvOpts[0];

      const groupNames = Array.from(new Set(agents.map((a) => a.group)));
      const groupsHtml = groupNames
        .map((g) => {
          const cardsHtml = agents
            .map((a, idx) => ({ a, idx }))
            .filter(({ a }) => a.group === g)
            .map(({ a, idx }) => {
              const providerOpts = providersFor(a.adapter);
              const curProv = providerOpts.includes(a.adapter === "cli" ? a.runtime : a.provider)
                ? a.adapter === "cli"
                  ? a.runtime
                  : a.provider
                : providerOpts[0];

              const cliReady = a.adapter === "cli" && installedClis.includes(curProv);
              const dotCls = forceMock || a.adapter === "mock" ? "warn" : a.adapter === "cli" ? (cliReady ? "ok" : "danger") : a.has_api_key || a._newKey ? "ok" : "danger";
              const tr = a._testRes;
              const testMsgHtml = tr
                ? `<div class="agent-test-msg ${tr.ok ? "ok" : "err"}">${
                    tr.ok
                      ? `✓ 连通成功（${esc(tr.provider)} / ${esc(tr.model)} · ${tr.latency_sec}s）`
                      : `✕ ${esc(tr.error_message || "连接失败")}`
                  }</div>`
                : "";

              const recList =
                curProv === "magpie" && MAGPIE_WORKBUDDY_ROLE_RECS[a.key]
                  ? MAGPIE_WORKBUDDY_ROLE_RECS[a.key]
                  : a.recommended_models || [];
              const recPills = recList
                .map(
                  (m) =>
                    `<button type="button" class="rec-pill" data-ag-preset="${idx}" data-preset-val="${esc(m)}" ${forceMock ? "disabled" : ""} title="点击仅为当前角色独立切换该推荐模型">${esc(m)}</button>`
                )
                .join("");

              return `
                <article class="game-card model-role-card" data-ag-idx="${idx}">
                  <div class="model-role-main">
                    <div class="agent-row-name">
                      <span class="status-dot ${dotCls}"></span>
                      <span>${esc(a.label)}</span>
                    </div>
                    <select class="select-box" data-ag-field="adapter" data-ag-idx="${idx}">
                      <option value="cli" ${a.adapter === "cli" ? "selected" : ""}>CLI</option>
                      <option value="api" ${a.adapter === "api" ? "selected" : ""}>API</option>
                      <option value="mock" ${a.adapter === "mock" ? "selected" : ""}>Mock</option>
                    </select>
                    <select class="select-box" data-ag-field="provider" data-ag-idx="${idx}" ${a.adapter === "mock" ? "disabled" : ""}>
                      ${providerOpts.map((p) => `<option value="${p}" ${curProv === p ? "selected" : ""}>${p}</option>`).join("")}
                    </select>
                    <input class="input" list="model-presets" data-ag-field="model" data-ag-idx="${idx}" value="${esc(a.model)}" placeholder="${a.adapter === "cli" ? "模型名（留空用 CLI 默认）" : "指定模型名"}" ${a.adapter === "mock" ? "disabled" : ""} />
                    <button type="button" class="agent-test-btn" data-ag-test="${idx}" ${forceMock || a._testing ? "disabled" : ""}>${a._testing ? "…" : "测通"}</button>
                    <button type="button" class="agent-row-expand" data-ag-expand="${idx}" title="配置接口地址与密钥">${a._expanded ? "▾" : "⋯"}</button>
                  </div>

                  <div class="model-rec-row">
                    <span class="model-rec-trait">倾向建议：${esc(a.recommended_trait || "按需选用合适模型")}</span>
                    <div class="model-rec-pills">${recPills}</div>
                  </div>

                  ${testMsgHtml}
                  ${
                    a._expanded
                      ? `
                        <div class="agent-extra">
                          <input class="input" data-ag-field="api_base" data-ag-idx="${idx}" value="${esc(a.api_base || "")}" placeholder="${a.adapter === "cli" ? "CLI 模式无需接口地址" : curProv === "magpie" ? "默认 http://127.0.0.1:3425/v1（留空即走本机 Magpie）" : "接口地址（google/anthropic 留空走原生）"}" ${a.adapter === "cli" ? "disabled" : ""} />
                          <input class="input" data-ag-field="api_key_env" data-ag-idx="${idx}" value="${esc(a.api_key_env || defaultModelEnv(curProv))}" placeholder="密钥环境变量名" />
                          <input class="input" type="password" data-ag-field="_newKey" data-ag-idx="${idx}" value="${esc(a._newKey || "")}" placeholder="${curProv === "magpie" ? "本机 Magpie 可留空（或填 Gateway Key）" : a.has_api_key ? "已配密钥（留空保持不变）" : "临时填入密钥（可选）"}" />
                        </div>
                      `
                      : ""
                  }
                </article>
              `;
            })
            .join("");
          return `<div class="model-group-block"><div class="agent-group-title">${g}</div>${cardsHtml}</div>`;
        })
        .join("");

      const qRes = quick._testRes;
      const qResHtml = qRes
        ? `<div class="agent-test-msg ${qRes.ok ? "ok" : "err"}">${
            qRes.ok
              ? `✓ 连接测试通过（${esc(qRes.provider)} / ${esc(qRes.model)} · ${qRes.latency_sec}s）`
              : `✕ ${esc(qRes.error_message || "连接失败")}`
          }</div>`
        : "";

      const presetModels = Array.from(
        new Set([
          "workbuddy/glm-5.4",
          "workbuddy/deepseek-v4.1-flash",
          "workbuddy/kimi-k3.1-pro",
          "workbuddy/minimax-m4",
          "workbuddy/hy4std",
          "workbuddy/glm-5.3-flash",
          "workbuddy/hy4flash",
          "workbuddy/hy4flash-free",
          ...(magpieInfo.models || []).filter((m) => m.startsWith("workbuddy/")),
          ...(magpieInfo.models || []).filter((m) => !m.startsWith("workbuddy/")),
          "gemini-2.5-flash",
          "gemini-2.5-pro",
          "gpt-4.1",
          "gpt-4o",
          "gpt-4o-mini",
          "o3-mini",
          "claude-sonnet-4-20250514",
          "deepseek-chat",
          "deepseek-reasoner",
          "qwen-max",
        ])
      );

      container.innerHTML = `
        <datalist id="model-presets">
          ${presetModels.map((m) => `<option value="${esc(m)}"></option>`).join("")}
        </datalist>

        <section class="models-page">
          ${modelPageHeader(`<div class="local-env-strip"><span class="panel-hint">本机 CLI：</span>${envPillsHtml}</div>`)}

          <div class="game-card gold-card models-control-card">
            <div class="models-control-head">
              ${modelModeSwitch(forceMock)}
              <div style="display:flex; align-items:center; gap:12px; flex-wrap:wrap;">
                <span class="panel-hint">${
                  isOrch
                    ? "保存至 .orchestrator/_runtime_settings.json，编排器实时热读"
                    : "保存至 .deliberation/_runtime_settings.json，讨论层零重启生效"
                }</span>
                <button type="button" class="primary-btn" id="set-save-top">保存生效</button>
              </div>
            </div>

            ${
              !forceMock
                ? `
                  <div class="settings-quick">
                    <div class="settings-quick-row">
                      <select id="q-adapter" class="select-box">
                        <option value="cli" ${quick.adapter === "cli" ? "selected" : ""}>CLI</option>
                        <option value="api" ${quick.adapter === "api" ? "selected" : ""}>API</option>
                        <option value="mock" ${quick.adapter === "mock" ? "selected" : ""}>Mock</option>
                      </select>
                      <select id="q-provider" class="select-box" ${quick.adapter === "mock" ? "disabled" : ""}>
                        ${qProvOpts.map((p) => `<option value="${p}" ${quick.provider === p ? "selected" : ""}>${p}</option>`).join("")}
                      </select>
                      <input id="q-model" class="input" list="model-presets" value="${esc(quick.model)}" placeholder="${quick.adapter === "cli" ? "模型名（留空用 CLI 默认）" : "模型名（如 gemini-2.5-flash）"}" ${quick.adapter === "mock" ? "disabled" : ""} />
                      <button type="button" id="q-test" class="quiet-btn" ${quick._testing ? "disabled" : ""}>${quick._testing ? "测试中…" : "测试连接"}</button>
                      <button type="button" id="q-apply" class="quiet-btn gold-outline">套用本层全部</button>
                      <button type="button" id="q-apply-magpie-wb" class="quiet-btn" title="按系统原跨厂商异构与轻重分级标准，一键将本层角色配置为本机 Magpie WorkBuddy 模型">Magpie WorkBuddy 标准</button>
                    </div>
                    ${
                      quick.adapter !== "mock"
                        ? `
                          <div class="settings-quick-sub">
                            <input id="q-base" class="input" value="${esc(quick.api_base)}" placeholder="${quick.adapter === "cli" ? "本机 CLI 走本地登录态（无需接口地址）" : quick.provider === "magpie" ? "默认 http://127.0.0.1:3425/v1（留空即走本机 Magpie）" : "接口地址（google/anthropic 留空走官方原生）"}" ${quick.adapter === "cli" ? "disabled" : ""} />
                            <input id="q-key" type="password" class="input" value="${esc(quick.api_key)}" placeholder="${quick.adapter === "cli" ? "已登录 CLI 可留空；或填 API Key 覆盖" : quick.provider === "magpie" ? "本机 Magpie 可留空（或填 Gateway Key）" : "统一 API Key（可选）"}" />
                          </div>
                        `
                        : ""
                    }
                    ${qResHtml}
                  </div>
                `
                : ""
            }
          </div>

          ${groupsHtml}

          <div class="models-sticky-bar">
            <span class="panel-hint">点各角色下方金色推荐标签可一键填入倾向模型 · 本机独立持久化不进 Git</span>
            <div style="display:flex; gap:10px;">
              <button type="button" class="ghost-btn" id="mp-back-bottom">返回</button>
              <button type="button" class="primary-btn" id="set-save">保存${isOrch ? "编排层" : "讨论层"}配置并生效</button>
            </div>
          </div>
        </section>
      `;

      bindModelPageNavigation(container);

      $("set-mode-mock").onclick = () => {
        forceMock = true;
        paint();
      };
      $("set-mode-live").onclick = () => {
        forceMock = false;
        paint();
      };

      const qAdpEl = $("q-adapter");
      if (qAdpEl) {
        qAdpEl.onchange = () => {
          quick.adapter = qAdpEl.value;
          quick.provider = providersFor(quick.adapter)[0];
          quick._testRes = null;
          paint();
        };
        $("q-provider").onchange = (e) => {
          quick.provider = e.target.value;
          if (quick.provider === "magpie" && !quick.api_base.trim()) {
            quick.api_base = magpieInfo.api_base || "http://127.0.0.1:3425/v1";
          }
          quick._testRes = null;
          paint();
        };
        $("q-model").oninput = (e) => { quick.model = e.target.value; };
        const qBase = $("q-base");
        if (qBase) qBase.oninput = (e) => { quick.api_base = e.target.value; };
        const qKey = $("q-key");
        if (qKey) qKey.oninput = (e) => { quick.api_key = e.target.value; };

        $("q-test").onclick = async () => {
          quick._testing = true;
          quick._testRes = null;
          paint();
          try {
            quick._testRes = await api("POST", `${endpointBase}/test`, {
              adapter: quick.adapter,
              provider: quick.provider,
              runtime: quick.provider,
              model: quick.model.trim() || "default",
              api_base: quick.api_base.trim(),
              api_key_env: defaultModelEnv(quick.provider),
              ...(quick.api_key.trim() ? { api_key: quick.api_key.trim() } : {}),
            });
          } catch (err) {
            quick._testRes = { ok: false, error_message: err.message };
          } finally {
            quick._testing = false;
            paint();
          }
        };

        $("q-apply").onclick = () => {
          agents.forEach((a) => {
            a.adapter = quick.adapter;
            a.provider = quick.provider;
            if (quick.adapter === "cli") a.runtime = quick.provider;
            a.model = quick.model.trim() || (quick.adapter === "cli" ? "" : a.model);
            a.api_key_env = defaultModelEnv(quick.provider);
            if (quick.api_base.trim()) a.api_base = quick.api_base.trim();
            if (quick.api_key.trim()) {
              a._newKey = quick.api_key.trim();
              a.has_api_key = true;
            }
            a._testRes = null;
          });
          toast("已套用到本层全部角色，点右下角保存即生效", "ok");
          paint();
        };

        const qMagpieBtn = $("q-apply-magpie-wb");
        if (qMagpieBtn) {
          qMagpieBtn.onclick = () => {
            const baseUrl = (quick.api_base || "").trim() || magpieInfo.api_base || "http://127.0.0.1:3425/v1";
            agents.forEach((a) => {
              a.adapter = "api";
              a.provider = "magpie";
              a.model = MAGPIE_WORKBUDDY_PRESETS[a.key] || "workbuddy/deepseek-v4.1-flash";
              a.api_base = baseUrl;
              a.api_key_env = "MAGPIE_API_KEY";
              a.has_api_key = true;
              if (quick.api_key.trim()) a._newKey = quick.api_key.trim();
              a._testRes = null;
            });
            toast("已按原系统异构标准套用 Magpie WorkBuddy 方案，点「保存生效」即可热启用", "ok");
            paint();
          };
        }
      }

      container.querySelectorAll("[data-ag-field]").forEach((el) => {
        const idx = Number(el.dataset.agIdx);
        const field = el.dataset.agField;
        const onChange = () => {
          const val = el.value;
          if (field === "adapter") {
            agents[idx].adapter = val;
            const nextProv = providersFor(val)[0];
            agents[idx].provider = nextProv;
            if (val === "cli") agents[idx].runtime = nextProv;
            agents[idx].api_key_env = defaultModelEnv(nextProv);
            agents[idx]._testRes = null;
            paint();
          } else if (field === "provider") {
            if (agents[idx].adapter === "cli") agents[idx].runtime = val;
            agents[idx].provider = val;
            agents[idx].api_key_env = defaultModelEnv(val);
            if (val === "magpie" && !agents[idx].api_base) {
              agents[idx].api_base = magpieInfo.api_base || "http://127.0.0.1:3425/v1";
              agents[idx].has_api_key = true;
            }
            agents[idx]._testRes = null;
            paint();
          } else {
            agents[idx][field] = val;
          }
        };
        el.addEventListener(el.tagName === "SELECT" ? "change" : "input", onChange);
      });

      container.querySelectorAll("[data-ag-preset]").forEach((btn) => {
        btn.onclick = () => {
          playTone("pick");
          const idx = Number(btn.dataset.agPreset);
          applyRecommendedPreset(agents[idx], btn.dataset.presetVal);
          paint();
        };
      });

      container.querySelectorAll("[data-ag-test]").forEach((btn) => {
        btn.onclick = async () => {
          const idx = Number(btn.dataset.agTest);
          const a = agents[idx];
          a._testing = true;
          a._testRes = null;
          paint();
          try {
            a._testRes = await api("POST", `${endpointBase}/test`, {
              key: a.key,
              adapter: a.adapter,
              provider: a.provider,
              runtime: a.runtime,
              model: a.model.trim() || "default",
              api_base: a.api_base || "",
              api_key_env: a.api_key_env || defaultModelEnv(a.adapter === "cli" ? a.runtime : a.provider),
              ...(a._newKey ? { api_key: a._newKey } : {}),
            });
          } catch (err) {
            a._testRes = { ok: false, error_message: err.message };
          } finally {
            a._testing = false;
            paint();
          }
        };
      });

      container.querySelectorAll("[data-ag-expand]").forEach((btn) => {
        btn.onclick = () => {
          const idx = Number(btn.dataset.agExpand);
          agents[idx]._expanded = !agents[idx]._expanded;
          paint();
        };
      });

      const doSave = async () => {
        const btns = [$("set-save"), $("set-save-top")].filter(Boolean);
        btns.forEach((b) => { b.disabled = true; });
        if ($("set-save")) $("set-save").textContent = "正在热更新…";
        if ($("set-save-top")) $("set-save-top").textContent = "保存中…";
        try {
          const payload = {
            force_mock: forceMock,
            agents: agents.map((a) => ({
              key: a.key,
              adapter: a.adapter,
              provider: a.provider,
              runtime: a.runtime,
              model: a.model.trim() || "default",
              api_base: a.api_base,
              api_key_env: a.api_key_env,
              ...(a._newKey ? { api_key: a._newKey } : {}),
            })),
          };
          await api("POST", endpointBase, payload);
          if (!isOrch) state.meta = await api("GET", "/api/meta");
          toast(`${isOrch ? "编排层 Worker" : "讨论层 Agent"} 配置已热更新生效`, "ok");
        } catch (err) {
          toast(err.message, "err");
        } finally {
          btns.forEach((b) => { b.disabled = false; });
          if (active()) {
            $("set-save").textContent = `保存${isOrch ? "编排层" : "讨论层"}配置并生效`;
            $("set-save-top").textContent = "保存生效";
          }
        }
      };
      $("set-save").onclick = doSave;
      $("set-save-top").onclick = doSave;
    }

    paint();
  }

  async function renderExecutionModelsPage(container, active) {
    const disciplines = { system: "程序", narrative: "叙事", art: "美术", audio: "音频" };
    const adapters = { cli: "CLI", api: "API", mock: "Mock" };
    const providers = {
      cli: { "codex-cli": "codex-cli", "claude-cli": "claude-cli", "gemini-cli": "gemini-cli" },
      api: { openai: "OpenAI", deepseek: "DeepSeek", google: "Gemini", anthropic: "Anthropic", compatible: "OpenAI 兼容" },
      mock: { mock: "mock" },
    };
    const options = (choices, current) => Object.entries(choices).map(([value, label]) =>
      `<option value="${esc(value)}" ${value === current ? "selected" : ""}>${esc(label)}</option>`).join("");
    const input = (field, label, value) => `<label>${label}<input class="input" data-exec-field="${field}"
      value="${esc(value)}" spellcheck="false"></label>`;
    const defaultSpec = () => ({ adapter: "api", provider: "openai", model: "", api_base: "", api_key_env: "OPENAI_API_KEY" });
    const rosterModels = (roster) => [...roster.producers, ...Object.values(roster.reviewers), roster.dispatch, roster.merge];
    const modeChange = (value, model) => {
      const provider = Object.keys(providers[value])[0];
      Object.assign(model, { adapter: value, provider, api_base: "", api_key_env: defaultModelEnv(provider) });
      delete model.api_key;
    };
    const expanded = new Set();
    const quick = defaultSpec();
    let testing = false, quickResult = "";
    let projects = [], settings = null, saving = false, message = "正在读取项目…";
    const endpoint = () => `/orchestrator/api/projects/${encodeURIComponent(state.modelsProjectId)}/execution/ai-settings`;

    function card(key, label, model, producer = false) {
      const open = expanded.has(key);
      const savedKey = settings.saved_keys?.includes(producer ? `producer:${model.id}` : key);
      const mock = model.adapter === "mock";
      return `<article class="game-card model-role-card" data-exec-role="${esc(key)}">
        <div class="model-role-main execution-model-row">
          <div class="agent-row-name"><span class="status-dot ${settings.effective_mode === "mock" || mock ? "warn" : "ok"}"></span><span>${esc(label)}</span></div>
          <select class="select-box" data-exec-field="adapter" aria-label="${esc(label)}接入方式">${options(adapters, model.adapter)}</select>
          <select class="select-box" data-exec-field="provider" aria-label="${esc(label)}提供商" ${mock ? "disabled" : ""}>${options(providers[model.adapter], model.provider)}</select>
          <input class="input" data-exec-field="model" value="${esc(model.model)}" placeholder="${model.adapter === "cli" ? "模型名（留空用 CLI 默认）" : "指定模型名"}" aria-label="${esc(label)}模型名" ${mock ? "disabled" : ""}>
          <button type="button" class="agent-row-expand" data-exec-expand aria-expanded="${open}" title="配置接口地址与密钥环境变量">${open ? "▾" : "⋯"}</button>
        </div>
        ${open ? `<div class="agent-extra execution-model-details">
          ${producer ? `${input("id", "实例 ID", model.id)}<label>工种<select class="select-box" data-exec-field="discipline">${options(disciplines, model.discipline)}</select></label>` : ""}
          ${model.adapter === "api" ? input("api_base", "API Base URL", model.api_base) : ""}
          ${!mock ? `${input("api_key_env", "密钥环境变量", model.api_key_env)}
            <label>API Key（可选）<input type="password" class="input" data-exec-field="api_key" autocomplete="new-password"
              placeholder="${model.api_key === "" ? "保存时清除已保存密钥" : savedKey ? "已保存密钥，留空保留" : "可使用环境变量"}"></label>
            ${savedKey && model.api_key !== "" ? '<button type="button" class="quiet-btn" data-exec-clear-key>清除已保存密钥</button>' : ""}` : ""}
          ${producer && settings.roster.producers.length > 4 ? `<button type="button" class="quiet-btn" data-exec-remove>移除执行 AI</button>` : ""}
        </div>` : ""}
      </article>`;
    }

    function quickPanel() {
      if (settings.roster.mode !== "api") return "";
      const mock = quick.adapter === "mock";
      return `<div class="settings-quick">
        <div class="settings-quick-row">
          <select class="select-box" id="mp-exec-quick-adapter" aria-label="统一接入方式">${options(adapters, quick.adapter)}</select>
          <select class="select-box" id="mp-exec-quick-provider" aria-label="统一提供商" ${mock ? "disabled" : ""}>${options(providers[quick.adapter], quick.provider)}</select>
          <input class="input" id="mp-exec-quick-model" value="${esc(quick.model)}" aria-label="统一模型名"
            placeholder="${quick.adapter === "cli" ? "模型名（留空用 CLI 默认）" : "模型名（如 gemini-2.5-flash）"}" ${mock ? "disabled" : ""}>
          <button type="button" class="quiet-btn" id="mp-exec-quick-test" ${testing || (settings.force_mock && !mock) ? "disabled" : ""}>${testing ? "测试中…" : "测试连接"}</button>
          <button type="button" class="quiet-btn gold-outline" id="mp-exec-quick-apply">套用本层全部</button>
        </div>
        ${!mock ? `<div class="settings-quick-sub">
          <input class="input" id="mp-exec-quick-base" value="${esc(quick.api_base)}" aria-label="统一接口地址"
            placeholder="${quick.adapter === "cli" ? "CLI 走本机登录态，无需接口地址" : "接口地址（Google/Anthropic 留空走官方原生）"}" ${quick.adapter === "cli" ? "disabled" : ""}>
          <input class="input" type="password" id="mp-exec-quick-key" aria-label="统一 API Key" placeholder="统一 API Key（可选）" autocomplete="new-password">
        </div>` : ""}
        ${quickResult ? `<div class="agent-test-msg ${quickResult.ok ? "ok" : "err"}" role="status">${esc(quickResult.message)}</div>` : ""}
      </div>`;
    }

    function paint() {
      if (!active()) return;
      const projectPicker = projects.length ? `<label class="local-env-strip"><span class="panel-hint">执行项目</span>
        <select class="select-box" id="mp-exec-project" ${saving ? "disabled" : ""}>${options(
          Object.fromEntries(projects.map(({ project_id }) => [project_id, project_id])), state.modelsProjectId)}</select></label>` : "";
      const roster = settings?.roster;
      container.innerHTML = `<section class="models-page">${modelPageHeader(projectPicker)}
        ${roster ? `<fieldset class="execution-model-editor" ${saving ? "disabled" : ""}>
          <div class="game-card gold-card models-control-card">
            <div class="models-control-head">${modelModeSwitch(roster.mode === "mock")}
              <div class="local-env-strip"><span class="panel-hint">配置 r${settings.revision} · 当前生效 ${settings.effective_mode === "mock" ? "离线仿真" : "实时模型"}</span>
                <button type="button" class="primary-btn" id="set-save-top">保存生效</button></div>
            </div>
            ${settings.force_mock ? '<div class="panel-hint">服务以固定 Mock 模式运行。模型配置可保存，实时调用需以普通模式启动 Studio。</div>' : ""}
            ${message ? `<div class="panel-hint" role="status">${esc(message)}</div>` : ""}
            ${quickPanel()}
          </div>
          <div class="model-group-block">
            <div class="models-control-head"><div class="agent-group-title">执行 AI (${roster.producers.length}/10)</div>
              <button type="button" class="quiet-btn gold-outline" id="mp-exec-add" ${roster.producers.length >= 10 ? "disabled" : ""}>添加执行 AI</button></div>
            ${roster.producers.map((model, index) => card(`producer:${index}`, `${disciplines[model.discipline]}执行 · ${model.id}`, model, true)).join("")}
          </div>
          <div class="model-group-block"><div class="agent-group-title">验收 AI</div>
            ${Object.keys(disciplines).map((kind) => card(`reviewer:${kind}`, `${disciplines[kind]}验收`, roster.reviewers[kind])).join("")}
          </div>
          <div class="model-group-block"><div class="agent-group-title">分派与合流</div>
            ${card("dispatch", "项目分派", roster.dispatch)}${card("merge", "项目合流", roster.merge)}
          </div>
          <div class="models-sticky-bar"><span class="panel-hint">每工种至少 1 个执行 AI，共 4 至 10 个。密钥可在本机保存或通过环境变量提供。</span>
            <div class="local-env-strip"><button type="button" class="ghost-btn" id="mp-exec-reload">重新读取</button>
              <button type="button" class="ghost-btn" id="mp-back-bottom">返回</button>
              <button type="button" class="primary-btn" id="set-save">保存执行层配置并生效</button></div>
          </div>
        </fieldset>` : `<div class="game-card models-control-card"><p class="panel-hint" role="status">${esc(message)}</p>
          ${!API_BASE ? '<a class="quiet-btn" href="http://127.0.0.1:8080/deliberation/#models-execution">打开 Studio 执行层配置</a>' : ""}
          ${projects.length ? '<button type="button" class="quiet-btn" id="mp-exec-reload">重新读取</button>' : ""}
        </div>`}
      </section>`;
      bindModelPageNavigation(container);
      const picker = $("mp-exec-project");
      if (picker) picker.onchange = () => {
        state.modelsProjectId = picker.value;
        expanded.clear();
        quick.api_key = "";
        quickResult = "";
        void loadSettings();
      };
      if ($("mp-exec-reload")) $("mp-exec-reload").onclick = () => void loadSettings();
      if (!roster) return;

      $("set-mode-mock").onclick = () => { roster.mode = "mock"; paint(); };
      $("set-mode-live").onclick = () => { roster.mode = "api"; paint(); };
      bindQuickPanel(roster);
      $("mp-exec-add").onclick = () => {
        let n = 1;
        while (roster.producers.some(({ id }) => id === `worker-${n}`)) n++;
        roster.producers.push({ ...defaultSpec(), id: `worker-${n}`, discipline: "system" });
        expanded.add(`producer:${roster.producers.length - 1}`);
        paint();
      };
      container.querySelectorAll("[data-exec-role]").forEach((row) => {
        const key = row.dataset.execRole;
        const [role, id] = key.split(":");
        const model = role === "producer" ? roster.producers[Number(id)] : role === "reviewer" ? roster.reviewers[id] : roster[role];
        row.querySelectorAll("[data-exec-field]").forEach((field) => {
          if (field.dataset.execField === "api_key") field.value = model.api_key || "";
          field.addEventListener(field.tagName === "SELECT" ? "change" : "input", () => {
            const name = field.dataset.execField;
            if (name === "adapter") {
              modeChange(field.value, model);
              paint();
              return;
            }
            if (name === "api_key") {
              if (field.value.trim()) model.api_key = field.value.trim();
              else delete model.api_key;
              return;
            }
            if (name === "provider" && model.api_key_env === defaultModelEnv(model.provider)) {
              model.api_key_env = defaultModelEnv(field.value);
              const keyInput = row.querySelector('[data-exec-field="api_key_env"]');
              if (keyInput) keyInput.value = model.api_key_env;
            }
            model[name] = field.value;
            if (name === "provider") {
              delete model.api_key;
              model.api_base = "";
            }
            if (name === "discipline" || name === "provider") paint();
          });
        });
        const clear = row.querySelector("[data-exec-clear-key]");
        if (clear) clear.onclick = () => {
          model.api_key = "";
          paint();
        };
        row.querySelector("[data-exec-expand]").onclick = () => {
          if (expanded.has(key)) expanded.delete(key);
          else expanded.add(key);
          paint();
        };
        const remove = row.querySelector("[data-exec-remove]");
        if (remove) remove.onclick = () => {
          roster.producers.splice(Number(id), 1);
          for (const openKey of expanded) if (openKey.startsWith("producer:")) expanded.delete(openKey);
          paint();
        };
      });
      $("set-save").onclick = $("set-save-top").onclick = saveSettings;
    }

    function bindQuickPanel(roster) {
      const adapter = $("mp-exec-quick-adapter");
      if (!adapter) return;
      adapter.onchange = () => { modeChange(adapter.value, quick); quickResult = ""; paint(); };
      $("mp-exec-quick-provider").onchange = (event) => {
        quick.provider = event.target.value;
        quick.api_key_env = defaultModelEnv(quick.provider);
        quick.api_base = "";
        delete quick.api_key;
        quickResult = "";
        paint();
      };
      for (const [id, field] of [["model", "model"], ["base", "api_base"], ["key", "api_key"]]) {
        const element = $(`mp-exec-quick-${id}`);
        if (!element) continue;
        if (id === "key") element.value = quick.api_key || "";
        element.oninput = () => { quick[field] = element.value; };
      }
      $("mp-exec-quick-apply").onclick = () => {
        for (const agent of rosterModels(roster)) {
          if (agent.adapter !== quick.adapter || agent.provider !== quick.provider) {
            Object.assign(agent, defaultSpec(), { adapter: quick.adapter, provider: quick.provider, api_key_env: quick.api_key_env });
            delete agent.api_key;
          }
          if (quick.adapter === "cli" || quick.model.trim()) agent.model = quick.model.trim();
          if (quick.adapter === "api" && quick.api_base.trim() && agent.api_base !== quick.api_base.trim()) {
            agent.api_base = quick.api_base.trim();
            delete agent.api_key;
          }
          if (quick.adapter !== "mock" && quick.api_key?.trim()) agent.api_key = quick.api_key.trim();
        }
        toast("已套用到本层全部角色，保存后生效。", "ok");
        paint();
      };
      $("mp-exec-quick-test").onclick = async () => {
        const url = `${endpoint()}/test`;
        const payload = { ...quick, model: quick.model.trim(), api_base: quick.api_base.trim() };
        testing = true;
        quickResult = "";
        paint();
        try {
          quickResult = await studioApi("POST", url, payload);
        } catch (error) {
          quickResult = { ok: false, message: error.message };
        } finally {
          testing = false;
          if (url !== `${endpoint()}/test`) quickResult = "";
          paint();
        }
      };
    }

    async function loadSettings() {
      const project = state.modelsProjectId;
      settings = null;
      message = "正在读取执行 AI 配置…";
      paint();
      try {
        const result = await studioApi("GET", endpoint());
        if (!active() || project !== state.modelsProjectId) return;
        settings = result;
        message = "";
      } catch (error) {
        if (!active() || project !== state.modelsProjectId) return;
        message = error.message;
      }
      paint();
    }

    async function saveSettings() {
      saving = true;
      message = "正在保存…";
      paint();
      try {
        settings = await studioApi("POST", endpoint(), { revision: settings.revision, roster: settings.roster });
        message = "执行 AI 配置已保存。";
        if (active()) toast(message, "ok");
      } catch (error) {
        message = error.message;
        if (active()) toast(message, "err");
      } finally {
        saving = false;
        paint();
      }
    }

    if (!API_BASE) {
      message = "执行层模型配置由 Studio 管理。";
      paint();
      return;
    }
    paint();
    try {
      const data = await studioApi("GET", "/orchestrator/api/projects");
      if (!active()) return;
      projects = data.projects || [];
      const ids = projects.map(({ project_id }) => project_id);
      state.modelsProjectId = [state.modelsProjectId, state.currentProjectId, ids[0]].find((id) => ids.includes(id));
      if (state.modelsProjectId) {
        await loadSettings();
        return;
      }
      message = "请先在编排层加载项目。";
    } catch (error) {
      message = error.message;
    }
    paint();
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
    $("btn-close-drawer").onclick = closeDrawer;
    $("drawer-backdrop").onclick = closeDrawer;
    $("btn-close-modal").onclick = closeModal;
    $("modal-backdrop").onclick = closeModal;
    $("btn-archive").onclick = () => openArchiveDrawer("boundary");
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
      if (["#models", "#settings", "#models-orch", "#models-execution"].includes(location.hash)) {
        state.pageMode = "models";
        state.modelsLayer = { "#models-orch": "orchestrator", "#models-execution": "execution" }[location.hash] || "deliberation";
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
              toast(`第一层暂无项目 ${msg.project_id}，可在此新建或继续当前项目`, "");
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
                toast(`已接收第二层变更单 ${msg.prefill?.request_id || ""}，新版 ${state.session?.spec_version || ""} 待确认定稿`, "ok");
              } else if (msg.prefill) {
                openDeltaRfcModal(msg.prefill);
              }
            } else {
              renderAll();
              toast(`项目 ${pid || ""} 暂无第一层树快照（可能来自内置夹具），需先在第一层创建并定稿`, "err");
            }
          } catch (err) {
            toast(err.message, "err");
          }
        } else if (msg.type === "studio:open-models") {
          state.pageMode = "models";
          state.modelsLayer = Object.hasOwn(MODEL_LAYERS, msg.layer) ? msg.layer : "deliberation";
          if (msg.project_id) state.modelsProjectId = msg.project_id;
          renderAll();
          emitL1State();
        } else if (msg.type === "studio:request-state") {
          emitL1State();
        }
      });
    }
  }

  boot();
})();
