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
    pickMainId: null,
    pickSubIds: [],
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

  async function api(method, url, body = null) {
    const opts = { method, headers: {} };
    if (body !== null) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    const res = await fetch(url, opts);
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.message || `请求失败 (${res.status})`);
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

  function syncLocalPicksFromSession() {
    const ps = activePillarState();
    if (!ps) {
      state.pickMainId = null;
      state.pickSubIds = [];
      return;
    }
    const aliveIds = new Set(ps.cards.filter((c) => !c.destroyed_by_guard).map((c) => c.card_id));
    if (ps.selected_main_id && aliveIds.has(ps.selected_main_id)) {
      state.pickMainId = ps.selected_main_id;
      state.pickSubIds = (ps.selected_sub_ids || []).filter((id) => aliveIds.has(id));
    } else if (!state.pickMainId || !aliveIds.has(state.pickMainId)) {
      state.pickMainId = null;
      state.pickSubIds = [];
    }
  }

  function applySessionPayload(data, { autoFollowStage = true, triggerDeal = false } = {}) {
    state.session = data.session;
    state.directorReview = data.director_review || null;
    state.currentProjectId = data.session.project_id;
    if (autoFollowStage) state.viewStep = stageToStepKey(data.session.stage);
    if (triggerDeal) {
      state.dealAnimKey += 1;
      playTone("deal");
    }
    syncLocalPicksFromSession();
    connectSSE(state.currentProjectId);
    renderAll();
  }

  function connectSSE(projectId) {
    if (state.sse) {
      state.sse.close();
      state.sse = null;
    }
    if (!projectId || new URLSearchParams(location.search).get("nosse") === "1") return;
    try {
      state.sse = new EventSource(`/api/projects/${encodeURIComponent(projectId)}/events/stream`);
    } catch (_) {
      /* 忽略 */
    }
  }

  /* ---------------- 顶栏 ---------------- */
  function renderTopbar() {
    const switcher = $("project-switcher");
    const sel = $("project-select");
    const metaSub = $("meta-sub");
    const btnNew = $("btn-new-project");
    const btnArchive = $("btn-archive");

    const hasProjects = state.projects.length > 0;
    switcher.classList.toggle("hidden", !hasProjects);
    const showVersion = hasProjects && state.session && state.viewStep !== "step1" && state.viewStep !== "step0";
    metaSub.classList.toggle("hidden", !showVersion);
    btnNew.classList.toggle("hidden", !hasProjects);
    btnArchive.classList.toggle("hidden", !state.session);

    sel.innerHTML = "";
    if (hasProjects) {
      for (const p of state.projects) {
        const opt = document.createElement("option");
        opt.value = p.project_id;
        opt.textContent = p.project_name || p.project_id;
        if (p.project_id === state.currentProjectId) opt.selected = true;
        sel.appendChild(opt);
      }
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
      const isActive = state.viewStep === st.key;
      btn.className = `step-item${isDone ? " done" : ""}${isActive ? " active" : ""}`;
      btn.disabled = !s && i > 0 ? true : i > curStageIdx;
      btn.innerHTML = `<span class="dot"></span>${st.label}`;
      btn.onclick = () => {
        state.viewStep = st.key;
        renderAll();
      };
      nav.appendChild(btn);
    }

    $("btn-sound").textContent = state.soundOn ? "音效 开" : "音效 关";
  }

  function renderAll() {
    renderTopbar();
    window.scrollTo({ top: 0, behavior: "instant" });
    const stage = $("stage");
    if (!state.session || state.viewStep === "step0") renderStep0(stage);
    else if (state.viewStep === "step1") renderStep1(stage);
    else if (state.viewStep === "step2") renderStep2(stage);
    else if (state.viewStep === "step3") renderStep3(stage);
    else if (state.viewStep === "step4") renderStep4(stage);
    else renderStep5(stage);
  }

  /* ---------------- Step 0 · 写灵感（极简入口，零专业术语） ---------------- */
  function renderStep0(container) {
    let optOpen = false;
    let pickedPillars = [];

    container.innerHTML = `
      <section class="step0-wrap">
        <div class="cue-block">
          <h2>写下你的游戏想法</h2>
          <p>不需要写得很完整，先写几句核心脑洞，系统会自动帮你发散出几个玩法方向</p>
        </div>

        <div class="game-card gold-card contract-card">
          <div class="card-ribbon">
            <span class="ribbon-tag">✦ 你的游戏想法</span>
            <button class="quiet-btn" id="s0-fill-demo">试试示例想法</button>
          </div>

          <textarea
            id="s0-nl"
            class="hero-textarea"
            placeholder="想到什么就直接写在这里，比如：想做一个雨夜复古当铺小游戏，客人来典当记忆换线索，但我每收下一段记忆都会忘掉一件关于自己的往事……"
          ></textarea>

          <div>
            <button type="button" class="opt-toggle" id="s0-opt-toggle">
              <span id="s0-opt-caret">▸</span> 更多设置（项目名称、开发规模、创意方式、侧重方向，均可不填）
            </button>

            <div id="s0-opt-panel" class="opt-panel hidden">
              <div class="field-grid cols-3">
                <div class="field">
                  <label>项目名称</label>
                  <input id="s0-name" class="input" placeholder="留空则自动起名" />
                </div>
                <div class="field">
                  <label>开发规模</label>
                  <select id="s0-scope" class="select-box">
                    <option value="indie_stylized_2d">小型 2D 独立游戏（推荐）</option>
                    <option value="micro_2d">超轻量 2D 小游戏</option>
                    <option value="indie_light_25d">轻 2.5D 风格化游戏</option>
                  </select>
                </div>
                <div class="field">
                  <label>创意方式</label>
                  <select id="s0-ideation" class="select-box">
                    <option value="auto">自动决定（推荐）</option>
                    <option value="diverge">头脑风暴（给 5 个不同方向）</option>
                    <option value="refine">紧扣原设（保留原意 + 2 个微调）</option>
                  </select>
                </div>
                <div class="field full">
                  <label>最看重哪些方向<span class="field-note">（最多选 2 项，优先级高的自动排在最左；不选则自动判断）</span></label>
                  <div class="pillar-picker" id="s0-pillars"></div>
                </div>
              </div>
            </div>
          </div>

          <div class="form-footer">
            <span class="panel-hint" id="s0-hint">其余选项留空时，系统会根据你的想法自动安排</span>
            <button id="s0-submit" class="primary-btn">生成创意牌 →</button>
          </div>
        </div>
      </section>
    `;

    // 动态排序：已选方向永远按优先级 1 > 2 排在最左侧，未选的排在分隔符后面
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
        btn.title = "点击取消选择";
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
        btn.title = "点击设为优先方向";
        btn.textContent = `${PILLAR_SUIT[p]} ${PILLAR_ZH[p]}`;
        btn.onclick = () => {
          playTone("pick");
          if (pickedPillars.length >= 2) {
            pickedPillars = [pickedPillars[0], p];
          } else {
            pickedPillars.push(p);
          }
          renderPillarChips();
        };
        box.appendChild(btn);
      });

      $("s0-hint").textContent = pickedPillars.length
        ? `当前优先方向：${pickedPillars.map((p, i) => `${i + 1}.${PILLAR_ZH[p]}`).join(" > ")}`
        : "其余选项留空时，系统会根据你的想法自动安排";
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

  /* ---------------- Step 1 · 选点子（一段完整脑洞 + 直白交互引导） ---------------- */
  function renderStep1(container) {
    const s = state.session;
    const ps = activePillarState();
    if (!ps) return renderStep0(container);

    const aliveCards = ps.cards.filter((c) => !c.destroyed_by_guard);
    const deadCards = ps.cards.filter((c) => c.destroyed_by_guard);
    const cardMap = Object.fromEntries(aliveCards.map((c) => [c.card_id, c]));
    const mainCard = state.pickMainId ? cardMap[state.pickMainId] : null;
    const subCards = state.pickSubIds.map((id) => cardMap[id]).filter(Boolean);

    const fusion = ps.fusion_check;
    const selectionMatchesFusion =
      fusion &&
      mainCard &&
      fusion.selected_card_ids.join(",") === [mainCard.card_id, ...subCards.map((c) => c.card_id)].join(",");

    const pillarCount = s.boundary.lead_pillars.length;
    const pillarIdx = s.active_pillar_index + 1;
    const upstreamLock = s.active_pillar_index > 0 ? s.pillar_states[0].locked_summary : "";
    const suit = PILLAR_SUIT[ps.pillar] || "✦";
    const gridCls = aliveCards.length <= 3 ? "card-table-grid cols-3" : "card-table-grid";

    const cardsHtml = aliveCards
      .map((c, i) => {
        const isMain = c.card_id === state.pickMainId;
        const isSub = state.pickSubIds.includes(c.card_id);
        const dotCls = c.feasibility === "GREEN" ? "ok" : "warn";
        const pitchText = c.pitch || `${c.core_verb}；${c.tension_tradeoff}`;

        const footLeft = isMain
          ? `<span class="card-role-mark">★ 主方向</span>`
          : isSub
            ? `<span class="card-role-mark sub">＋ 补充点子</span>`
            : `<span class="card-status ${dotCls}">${c.feasibility === "GREEN" ? "易落地" : "需精简"}</span>`;

        const cls = [
          "game-card interactive play-card",
          state.dealAnimKey > 0 ? "dealing" : "",
          isMain ? "is-main" : isSub ? "is-sub" : state.pickMainId ? "dimmed" : "",
        ]
          .filter(Boolean)
          .join(" ");

        return `
          <article class="${cls}" data-card-id="${esc(c.card_id)}" style="animation-delay:${i * 55}ms;">
            <div class="card-top">
              <span class="angle-tag">${suit} ${esc(c.angle_name)}${c.is_wildcard ? " · 脑洞" : ""}</span>
              <span class="status-dot ${dotCls}" title="${c.feasibility === "GREEN" ? "体量合适，可直接落地" : "创意很棒，建议精简范围后落地"}"></span>
            </div>
            <div class="card-mid">
              <div class="card-title">${esc(c.title)}</div>
              <div class="card-hairline"></div>
              <p class="card-pitch">${esc(pitchText)}</p>
            </div>
            <div class="card-foot">
              ${footLeft}
              <div class="card-mini-actions">
                <button class="card-chip-btn${isSub ? " active" : ""}" data-act="toggle-sub" data-id="${esc(c.card_id)}">${isSub ? "✓ 已补充" : "+ 补充"}</button>
                <button class="card-chip-btn" data-act="inspect-card" data-id="${esc(c.card_id)}">详情</button>
              </div>
            </div>
          </article>
        `;
      })
      .join("");

    let dockExtraCls = "";
    let captionHtml = "点击任意卡片选为「主方向」，也可以点「+ 补充」额外叠加 1~2 个点子";
    let primaryBtnText = "请先选一张卡片";
    let primaryAction = "single_confirm";

    if (mainCard) {
      if (subCards.length === 0) {
        captionHtml = "只选 1 个主方向可直接进入下一步，也可以继续点「+ 补充」组合更多想法";
        primaryBtnText = pillarIdx < pillarCount ? "选定此方向，进入下一轮 →" : "选定此方向，开始评审 →";
        primaryAction = "single_confirm";
      } else if (!selectionMatchesFusion) {
        captionHtml = "已叠加补充点子，先点右侧按钮检查这几个想法之间会不会互相打架";
        primaryBtnText = "检查能否搭配";
        primaryAction = "fuse";
      } else if (fusion.overall === "COMPATIBLE") {
        dockExtraCls = " compatible";
        const reason = fusion.pair_results[0]?.reason || "这几个点子互相配合得很顺，没有玩法冲突。";
        captionHtml = `<span class="ok">✓ 可以很好搭配</span> · ${esc(reason)}`;
        primaryBtnText = pillarIdx < pillarCount ? "确认组合，进入下一轮 →" : "确认组合，开始评审 →";
        primaryAction = "confirm";
      } else if (fusion.overall === "ADAPTABLE") {
        const cons = fusion.pair_results.map((p) => p.adaptation_constraint).filter(Boolean).join("；");
        captionHtml = `<span class="warn">⚠ 可以搭配，但需注意：</span>${esc(cons)}`;
        primaryBtnText = "了解并继续 →";
        primaryAction = "confirm";
      } else {
        dockExtraCls = " rejected";
        const bad = fusion.pair_results.find((p) => p.verdict === "INCOMPATIBLE");
        captionHtml = `<span class="danger">✕ 这几张思路冲突</span> · ${esc(bad?.reason || "节奏或定位互相冲突，建议换一张补充卡")}`;
        primaryBtnText = "重新检查";
        primaryAction = "fuse";
      }
    }

    const subSlotsHtml = [0, 1]
      .map((idx) => {
        const sc = subCards[idx];
        return sc
          ? `<div class="slot-chip"><span class="tag">补充</span><span>${esc(sc.title)}</span><button class="rm" data-rm="${esc(sc.card_id)}" title="移除">×</button></div>`
          : `<div class="slot-chip empty">+ 可选补充</div>`;
      })
      .join('<span class="fusion-op">＋</span>');

    const subtitleText = upstreamLock
      ? `第 ${pillarIdx}/${pillarCount} 轮 · 侧重「${PILLAR_ZH[ps.pillar]}」方向 · 已选定：${upstreamLock}`
      : `第 ${pillarIdx}/${pillarCount} 轮 · 侧重「${PILLAR_ZH[ps.pillar]}」方向 · ${IDEATION_ZH[s.boundary.ideation_mode] || "多角度发散脑洞"}`;

    container.innerHTML = `
      <div class="cue-block">
        <h2>挑一个你最喜欢的游戏方向</h2>
        <p>${esc(subtitleText)}</p>
        <div class="cue-tools">
          <button class="quiet-btn" id="btn-reroll">↻ 换一批新点子</button>
          ${s.active_pillar_index > 0 ? `<button class="quiet-btn" id="btn-unlock-p1">↶ 返回重选第 1 轮</button>` : ""}
          ${deadCards.length ? `<button class="quiet-btn" id="btn-view-red">被筛掉的方案 (${deadCards.length})</button>` : ""}
        </div>
      </div>

      <section class="${gridCls}" id="card-table-grid">${cardsHtml}</section>

      <footer class="fusion-footer">
        <div class="fusion-dock${dockExtraCls}" id="fusion-dock">
          ${
            mainCard
              ? `<div class="slot-chip"><span class="tag">主方向</span><span>${esc(mainCard.title)}</span><button class="rm" data-rm="${esc(mainCard.card_id)}" title="取消选择">×</button></div>`
              : `<div class="slot-chip empty">点击上方卡片选 1 个主方向</div>`
          }
          <span class="fusion-op">＋</span>
          ${subSlotsHtml}
          <button class="primary-btn" id="btn-fusion-main" ${!mainCard ? "disabled" : ""}>${primaryBtnText}</button>
        </div>
        <div class="fusion-caption">${captionHtml}</div>
      </footer>
    `;

    attachCardGlint(container);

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
          if (actBtn.dataset.act === "toggle-sub") {
            playTone("pick");
            if (state.pickMainId === cid) state.pickMainId = null;
            if (state.pickSubIds.includes(cid)) state.pickSubIds = state.pickSubIds.filter((x) => x !== cid);
            else {
              if (state.pickSubIds.length >= 2) {
                toast("最多叠加 2 个补充点子", "err");
                return;
              }
              state.pickSubIds.push(cid);
            }
            state.dealAnimKey = 0;
            renderStep1(container);
            return;
          }
        }
        playTone("pick");
        state.pickSubIds = state.pickSubIds.filter((x) => x !== cid);
        state.pickMainId = state.pickMainId === cid ? null : cid;
        state.dealAnimKey = 0;
        renderStep1(container);
      });
    });

    container.querySelectorAll("[data-rm]").forEach((btn) => {
      btn.onclick = () => {
        playTone("pick");
        const id = btn.dataset.rm;
        if (state.pickMainId === id) state.pickMainId = null;
        state.pickSubIds = state.pickSubIds.filter((x) => x !== id);
        state.dealAnimKey = 0;
        renderStep1(container);
      };
    });

    $("btn-reroll").onclick = async () => {
      try {
        const data = await api("POST", `/api/projects/${encodeURIComponent(s.project_id)}/step1/reroll`, {});
        state.pickMainId = null;
        state.pickSubIds = [];
        applySessionPayload(data, { autoFollowStage: true, triggerDeal: true });
        toast("已换一批新的创意点子", "ok");
      } catch (err) {
        toast(err.message, "err");
      }
    };

    const unlockBtn = $("btn-unlock-p1");
    if (unlockBtn) {
      unlockBtn.onclick = async () => {
        try {
          const data = await api("POST", `/api/projects/${encodeURIComponent(s.project_id)}/step1/unlock-pillar1`, {});
          applySessionPayload(data, { autoFollowStage: true, triggerDeal: true });
          toast("已回到第 1 轮，可以重新选择", "ok");
        } catch (err) {
          toast(err.message, "err");
        }
      };
    }

    const redBtn = $("btn-view-red");
    if (redBtn) redBtn.onclick = () => openArchiveDrawer("boundary");

    $("btn-fusion-main").onclick = async () => {
      if (!mainCard) return;
      const dock = $("fusion-dock");
      const btn = $("btn-fusion-main");
      btn.disabled = true;

      if (primaryAction === "fuse") {
        dock.classList.add("fusing");
        playTone("fuse");
        try {
          const [data] = await Promise.all([
            api("POST", `/api/projects/${encodeURIComponent(s.project_id)}/step1/fuse`, {
              main_card_id: mainCard.card_id,
              sub_card_ids: state.pickSubIds,
            }),
            new Promise((r) => setTimeout(r, 380)),
          ]);
          if (data.fusion_result?.overall === "INCOMPATIBLE") playTone("reject");
          state.dealAnimKey = 0;
          applySessionPayload(data, { autoFollowStage: false, triggerDeal: false });
        } catch (err) {
          dock.classList.remove("fusing");
          btn.disabled = false;
          toast(err.message, "err");
        }
      } else {
        playTone("stamp");
        btn.textContent = "正在进入下一步…";
        try {
          // 单卡直通：自动先完成检查再锁定，避免用户无意义点两次
          if (primaryAction === "single_confirm") {
            await api("POST", `/api/projects/${encodeURIComponent(s.project_id)}/step1/fuse`, {
              main_card_id: mainCard.card_id,
              sub_card_ids: [],
            });
          }
          const data = await api("POST", `/api/projects/${encodeURIComponent(s.project_id)}/step1/confirm`, {});
          const movedToNextRound = data.session.stage === "STEP1_CARD_PICK";
          if (movedToNextRound) {
            state.pickMainId = null;
            state.pickSubIds = [];
          }
          applySessionPayload(data, { autoFollowStage: true, triggerDeal: movedToNextRound });
          toast(movedToNextRound ? "第 1 轮已定，已生成第 2 轮创意牌" : "方向已定，已生成方案评审意见", "ok");
        } catch (err) {
          btn.disabled = false;
          toast(err.message, "err");
        }
      }
    };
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
                        <button class="quiet-btn gold-outline" data-pa="${esc(p.proposal_id)}" data-act="ACCEPT">采纳建议</button>
                        ${isHard ? "" : `<button class="quiet-btn" data-pa="${esc(p.proposal_id)}" data-act="REJECT_TO_BACKLOG">暂不采用</button>`}
                        <button class="quiet-btn" data-pa="${esc(p.proposal_id)}" data-act="ESCALATE_TO_PILE_B">加入分歧讨论</button>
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
                <div class="opinion-head">
                  <span class="opinion-role">⚔ 观点分歧</span>
                  <span class="panel-hint">${esc(c.triage_reason)}</span>
                </div>
                ${arenaHtml}
                ${abHtml}
                <div class="duel-exits">
                  ${
                    c.status === "RESOLVED"
                      ? `<span class="sev-pill ok">✓ ${esc(EXIT_ZH[c.exit_type] || "已解决")}</span><span class="panel-hint" style="flex:1;">${esc(c.final_decision)}</span>`
                      : c.status === "OPEN"
                        ? `
                          <span class="panel-hint">选择你希望的解决方式：</span>
                          <div style="display:flex; gap:8px; flex-wrap:wrap;">
                            <button class="quiet-btn gold-outline" data-pb="${esc(c.conflict_id)}" data-exit="COMPROMISE_THIRD_WAY">取折中方案</button>
                            <button class="quiet-btn" data-pb="${esc(c.conflict_id)}" data-exit="PILLAR_WEIGHT_RULING">按优先方向裁定</button>
                            <button class="quiet-btn" data-pb="${esc(c.conflict_id)}" data-exit="HUMAN_AB_CHOICE">给我两个选项自己选</button>
                          </div>
                        `
                        : `<span class="panel-hint" style="color:var(--gold);">点击上方「方案 A」或「方案 B」即可敲定</span>`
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
        <div class="cue-block">
          <h2>团队方案评审</h2>
          <p>${isFrozen ? "所有建议与分歧已达成一致，设计大纲已锁定，可以开始展开细节" : "策划、程序、美术等角色已审阅你的想法，请逐条处理修改建议并拍板解决分歧"}</p>
          <div class="cue-tools">
            <button class="quiet-btn" id="btn-view-tree">查看设计大纲</button>
            ${latestDiff ? `<button class="quiet-btn" id="btn-view-diff">查看本次修改记录</button>` : ""}
          </div>
        </div>

        <div>
          <div class="section-label-row">
            <h3>修改建议（逐条决定）</h3>
            <span class="panel-hint">${pendingA ? `还有 ${pendingA} 条待决定 · 标注「必须解决」的技术底线不可跳过` : "已全部处理完成"}</span>
          </div>
          <div class="opinion-spread">${pileACards}</div>
        </div>

        <div>
          <div class="section-label-row">
            <h3>观点分歧（需要拍板）</h3>
            <span class="panel-hint">${pendingB ? `还有 ${pendingB} 处分歧待拍板` : "已全部达成一致"}</span>
          </div>
          ${pileBDuels}
        </div>

        ${verdictHtml}

        <footer class="fusion-footer">
          ${
            isFrozen
              ? `<button class="primary-btn" id="btn-goto-step3">评审通过，去展开详细设计 →</button>`
              : `<button class="primary-btn" id="btn-merge-diff" ${pendingA || pendingB ? "disabled" : ""}>应用以上决定并确认一致 →</button>`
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
      const leafCnt = skel.world_regions.reduce((acc, r) => acc + r.leaves.length, 0);
      container.innerHTML = `
        <div class="cue-block">
          <h2>生成详细游戏设计</h2>
          <p>根据刚才确定的方向，自动补全各个核心系统规则、关键场景节奏以及四个部门的工作清单</p>
        </div>
        <div style="display:grid; place-items:center; padding:18px 0;">
          <div class="deck-stack" id="btn-run-step3">
            <div class="deck-emblem">◆</div>
            <strong>开始生成详细设计 →</strong>
            <span>${skel.systems.length} 个核心系统 · ${leafCnt} 个关键场景</span>
          </div>
        </div>
      `;
      $("btn-run-step3").onclick = async () => {
        const el = $("btn-run-step3");
        el.style.pointerEvents = "none";
        el.querySelector("strong").textContent = "正在展开设计…";
        playTone("deal");
        try {
          const data = await api("POST", `/api/projects/${encodeURIComponent(s.project_id)}/step3/fill`, {});
          applySessionPayload(data, { autoFollowStage: true });
          toast("详细设计与各部门工作清单已生成", "ok");
        } catch (err) {
          el.style.pointerEvents = "";
          el.querySelector("strong").textContent = "开始生成详细设计 →";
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

    const worldCards = Object.values(s3.world_fills)
      .map(
        (wf) => `
          <article class="game-card interactive tree-play-card" data-inspect-world="${esc(wf.scene_id)}">
            <div>
              <div class="card-top">
                <span class="angle-tag">✦ 关键场景 · ${wf.deliverables.length} 项清单</span>
                <span class="status-dot ok"></span>
              </div>
              <h4>${esc(wf.scene_id)}</h4>
              <p>${esc(wf.emotion_beats[0] || "已规划场景节奏与表现要点")}</p>
            </div>
            <div class="card-foot"><span>关联 ${esc(wf.linked_gdd_refs.join(", "))}</span><span>查看场景详情</span></div>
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
        <div class="cue-block">
          <h2>详细设计已生成</h2>
          <p>点击任意卡片查看具体规则与场景节奏；下方可快速核对四个部门对这款游戏的理解是否一致</p>
          <div class="cue-tools">
            <button class="quiet-btn" id="btn-preview-gdd">预览完整策划案</button>
          </div>
        </div>
        <div class="deck-spread-row">${sysCards}${worldCards}</div>
        <div>
          <div class="section-label-row">
            <h3>各部门理解核对</h3>
            <span class="panel-hint">确认程序、叙事、美术、音频做的是同一款游戏</span>
          </div>
          <div class="echo-card-grid">${echoCards}</div>
        </div>
        <footer class="fusion-footer">
          <button class="primary-btn" id="btn-run-step4">开始质量体检 →</button>
        </footer>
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
      <div class="table-section" style="max-width:920px;">
        <div class="cue-block">
          <h2>设计质量体检 · ${report.passed ? "9 项全部通过" : "发现待修改问题"}</h2>
          <p>开局前 5 分钟新概念数：${report.first_5min_new_concepts}/3 · 重点打磨模块：${report.anchor_module_count}/2</p>
        </div>
        <div class="audit-seal-grid">${sealCards}</div>
        <div class="game-card gold-card" style="padding:18px 22px;">
          <div class="opinion-head" style="margin-bottom:8px;">
            <span class="opinion-role">✦ 综合体验评估</span>
            <span class="sev-pill ${report.passed ? "ok" : "hard"}">${report.passed ? "全部通过" : `${report.issues.length} 项待修`}</span>
          </div>
          <p style="font-size:13.5px; color:var(--text-sub);">${esc(report.auditor_notes)}</p>
        </div>
        <footer class="fusion-footer" style="flex-direction:row; justify-content:center; gap:14px;">
          <button class="ghost-btn" id="btn-re-audit">重新检查</button>
          <button class="primary-btn" id="btn-goto-step5" ${report.passed || report.fuse_tripped_for_human ? "" : "disabled"}>进入最终确认 →</button>
        </footer>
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

    const rightSealOrBox = isFrozen
      ? `
        <div class="deck-stack" id="btn-view-bundle" title="点击浏览已导出的全部设计文档">
          <div class="deck-emblem">✓</div>
          <strong>设计包 ${esc(s.spec_version)}</strong>
          <span>点此浏览全部导出文件</span>
        </div>
      `
      : `
        <button class="wax-seal-btn" id="btn-freeze-signoff" title="确认定稿并导出设计文档包">
          <div class="wax-seal-core">
            <strong>确认定稿</strong>
            <span>锁定并导出</span>
          </div>
        </button>
      `;

    container.innerHTML = `
      <div class="table-section">
        <div class="cue-block">
          <h2>${isFrozen ? `方案已定稿导出 · ${esc(s.spec_version)}` : `最终确认并导出 · ${esc(s.spec_version)}`}</h2>
          <p>${esc(rev.ten_sec_store_pitch || "")}</p>
        </div>

        <div class="signoff-layout">
          <div class="game-card gold-card signoff-card">
            <div class="card-ribbon" style="margin-bottom:2px;">
              <span class="ribbon-tag">✦ 项目总览 · ${esc(s.spec_version)}</span>
              <span class="panel-hint">${(rev.adr_summaries || []).length} 条重要决策（右上角「项目记录」可查）</span>
            </div>
            <p style="font-size:13.5px; color:var(--text-sub);">${esc(rev.core_experience_promise || "")}</p>
            <div style="display:grid; grid-template-columns:1fr 1fr; gap:10px;">${echoBrief}</div>
            ${sparks}
            ${
              isFrozen
                ? `
                  <div class="sha-box">文件校验指纹：${esc(s.frozen_canonical_sha256 || "")}</div>
                  <div class="form-footer">
                    <span class="panel-hint">策划案与分部门清单已打包就绪，可直接交由开发流程使用</span>
                    <button class="quiet-btn gold-outline" id="btn-open-delta">基于当前版本做局部修改</button>
                  </div>
                `
                : `<input id="signoff-note" class="input" value="整体方向清晰，各部门理解一致，确认定稿导出。" />`
            }
          </div>
          ${rightSealOrBox}
        </div>
      </div>
    `;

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

  function openDeltaRfcModal() {
    const s = state.session;
    const allReqs = [];
    for (const d of ["system", "narrative", "art", "audio"]) {
      for (const item of s.step3.reduced_requirements[d]?.stage_deliverables || []) allReqs.push(item.req_id);
    }
    const defaultImpact = allReqs.includes("SYS-002") ? "SYS-002, AUD-002" : allReqs.slice(0, 2).join(", ");
    openModal(
      "基于当前版本做局部修改",
      `在 ${s.spec_version} 基础上定向调整部分内容，自动生成新版并对比改动`,
      `
        <div class="field-grid">
          <div class="field"><label>修改编号</label><input id="rfc-id" class="input" value="CR-${Date.now().toString().slice(-6)}" /></div>
          <div class="field">
            <label>修改范围</label>
            <select id="rfc-tier" class="select-box">
              <option value="TIER_A_LOCAL_TUNING">小幅微调（直接修改对应模块并出新版）</option>
              <option value="TIER_B_CHAPTER_EXTEND">新增章节/内容扩展</option>
              <option value="TIER_C_CORE_PIVOT">大改核心方向</option>
            </select>
          </div>
          <div class="field full"><label>涉及的任务编号（可选：${esc(allReqs.join(", "))}）</label><input id="rfc-reqs" class="input" value="${esc(defaultImpact)}" /></div>
          <div class="field full"><label>发现了什么问题</label><input id="rfc-prob" class="input" value="试玩反馈高危警示偏晚，玩家误以为仍处于安全区。" /></div>
          <div class="field full"><label>打算怎么改</label><input id="rfc-delta" class="input" value="将高危警示与紧绷音乐轨切入阈值从 60 下调至 50。" /></div>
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
          trigger_source: "playtest_feedback",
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

  function openModal(title, subtitle, html) {
    $("modal-title").textContent = title;
    $("modal-subtitle").textContent = subtitle || "";
    $("modal-body").innerHTML = html;
    $("modal-backdrop").classList.remove("hidden");
    $("modal-box").classList.remove("hidden");
  }
  function closeModal() {
    $("modal-backdrop").classList.add("hidden");
    $("modal-box").classList.add("hidden");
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
    $("btn-sound").onclick = () => {
      state.soundOn = !state.soundOn;
      renderTopbar();
      if (state.soundOn) playTone("pick");
    };
    $("btn-new-project").onclick = () => {
      state.viewStep = "step0";
      renderAll();
    };
    $("project-select").onchange = async (e) => {
      if (e.target.value) await loadProject(e.target.value);
    };

    try {
      state.meta = await api("GET", "/api/meta");
      await refreshProjectsList();
      if (state.projects.length) await loadProject(state.projects[0].project_id);
      else {
        state.viewStep = "step0";
        renderAll();
      }
    } catch (err) {
      toast(`加载失败：${err.message}`, "err");
    }
  }

  boot();
})();
