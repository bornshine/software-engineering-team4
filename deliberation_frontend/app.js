/* ============================================================================
   第一层讨论层 · 沉静卡牌桌交互前端
   - Step 0：默认只显灵感段落大框，项目名/体量/动态排序支柱折叠可选，不露禁忌，自动判断发散
   - Step 1：完整一段话思维风暴卡牌（无条条框框、不截断、点击详情展开拆解）
   - Step 2~5：全流程统一卡牌隐喻与渐进式披露
   ============================================================================ */

(() => {
  const PILLAR_ZH = { narrative: "叙事", gameplay: "玩法", art: "美术", audio: "音频" };
  const PILLAR_SUIT = { narrative: "✦", gameplay: "◆", art: "◈", audio: "♪" };
  const ALL_PILLARS = ["narrative", "gameplay", "art", "audio"];
  const ROLE_ZH = {
    lead_designer: "主策",
    commercial_player: "商业/玩家",
    narrative: "常驻叙事",
    tech: "程序",
    art: "美术",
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

  const STEPS = [
    { key: "step0", label: "灵感定界" },
    { key: "step1", label: "思维风暴" },
    { key: "step2", label: "圆桌审牌" },
    { key: "step3", label: "展开牌组" },
    { key: "step4", label: "检印审计" },
    { key: "step5", label: "封缄牌盒" },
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

  /* ---------------- 轻量 WebAudio 合成拟音 ---------------- */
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
    // Step 1 主舞台已有支柱标题，顶栏不再重复占宽，保持 1280px 依然舒展留白
    const showMetaSub = hasProjects && state.session && state.viewStep !== "step1" && state.viewStep !== "step0";
    metaSub.classList.toggle("hidden", !showMetaSub);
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
    metaSub.textContent = showMetaSub && s ? s.spec_version : "";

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

    $("btn-sound").textContent = state.soundOn ? "拟音 开" : "拟音 关";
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

  /* ---------------- Step 0 · 极简灵感入口（只显灵感段落，下方可选设定折叠展开） ---------------- */
  function renderStep0(container) {
    let optOpen = false;
    // 空数组代表由系统按灵感自动推断支柱权重；手选后优先级高的自动动态排在最前面
    let pickedPillars = [];

    container.innerHTML = `
      <section class="step0-wrap">
        <div class="cue-block">
          <h2>写下你的游戏灵感</h2>
          <p>直接输入一段想法即可发牌开始思维风暴，系统会自动判断是否发散并推断核心支柱</p>
        </div>

        <div class="game-card gold-card contract-card">
          <div class="card-ribbon">
            <span class="ribbon-tag">✦ 灵感入口</span>
            <button class="quiet-btn" id="s0-fill-demo">填入一段示例</button>
          </div>

          <textarea
            id="s0-nl"
            class="hero-textarea"
            placeholder="想到什么就直接写在这里，例如：想做一个雨夜复古当铺小游戏，客人来典当记忆换线索，但我每收下一段记忆都会忘掉一件自己的往事……"
          ></textarea>

          <div>
            <button type="button" class="opt-toggle" id="s0-opt-toggle">
              <span id="s0-opt-caret">▸</span> 可选设定（项目名称 / 体量 / 抽卡模式 / 主导支柱）
            </button>

            <div id="s0-opt-panel" class="opt-panel hidden">
              <div class="field-grid cols-3">
                <div class="field">
                  <label>项目名称（留空自动提炼）</label>
                  <input id="s0-name" class="input" placeholder="如：雨夜记忆当铺" />
                </div>
                <div class="field">
                  <label>体量档位</label>
                  <select id="s0-scope" class="select-box">
                    <option value="indie_stylized_2d">风格化 2D 独立</option>
                    <option value="micro_2d">极简微体量 2D</option>
                    <option value="indie_light_25d">轻 2.5D 风格化</option>
                  </select>
                </div>
                <div class="field">
                  <label>抽卡模式</label>
                  <select id="s0-ideation" class="select-box">
                    <option value="auto">自动判断（推荐）</option>
                    <option value="diverge">思维风暴发散（5+1 张）</option>
                    <option value="refine">原意精炼对照（3 张）</option>
                  </select>
                </div>
                <div class="field full">
                  <label>主导支柱优先级（高优先级自动排在最左，最多 2 个，留空自动推断）</label>
                  <div class="pillar-picker" id="s0-pillars"></div>
                </div>
              </div>
            </div>
          </div>

          <div class="form-footer">
            <span class="panel-hint" id="s0-hint">未展开可选设定时，将全自动推断名称、支柱与发散模式</span>
            <button id="s0-submit" class="primary-btn">洗牌发牌 →</button>
          </div>
        </div>
      </section>
    `;

    // 动态排序渲染：已选支柱永远按优先级 1 > 2 排在最左侧，未选的排在分隔符后面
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
        btn.title = "点击移除该支柱";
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
        btn.title = "点击设为优先支柱";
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
        ? `当前支柱优先级：${pickedPillars.map((p, i) => `${i + 1}.${PILLAR_ZH[p]}`).join(" > ")}`
        : "留空选项将由系统自动推断";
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
        toast("先写一句话游戏灵感吧", "err");
        $("s0-nl").focus();
        return;
      }
      const btn = $("s0-submit");
      btn.disabled = true;
      btn.textContent = "解析灵感并发牌中…";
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
        const modeLabel = data.session.boundary?.ideation_mode === "refine" ? "原意精炼对照" : "纯角度思维风暴";
        const isAuto = $("s0-ideation").value === "auto";
        toast(isAuto ? `已自动判定为「${modeLabel}」，手牌已发上桌` : `已进入「${modeLabel}」，手牌已发上桌`, "ok");
      } catch (err) {
        toast(err.message, "err");
        btn.disabled = false;
        btn.textContent = "洗牌发牌 →";
      }
    };
  }

  /* ---------------- Step 1 · 思维风暴牌桌（一段话完整可读 + 点击看详情） ---------------- */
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
          ? `<span class="card-role-mark">已选 · 主卡</span>`
          : isSub
            ? `<span class="card-role-mark sub">已选 · 副卡</span>`
            : `<span>${c.feasibility === "GREEN" ? "可行" : "可缩水"}</span>`;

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
              <span class="angle-tag">${suit} ${esc(c.angle_name)}${c.is_wildcard ? " · 突变" : ""}</span>
              <span class="status-dot ${dotCls}" title="${esc(c.feasibility)}"></span>
            </div>
            <div class="card-mid">
              <div class="card-title">${esc(c.title)}</div>
              <div class="card-hairline"></div>
              <p class="card-pitch">${esc(pitchText)}</p>
            </div>
            <div class="card-foot">
              ${footLeft}
              <div class="card-mini-actions">
                <button class="card-chip-btn${isSub ? " active" : ""}" data-act="toggle-sub" data-id="${esc(c.card_id)}">${isSub ? "✓副" : "+副"}</button>
                <button class="card-chip-btn" data-act="inspect-card" data-id="${esc(c.card_id)}">详情</button>
              </div>
            </div>
          </article>
        `;
      })
      .join("");

    let dockExtraCls = "";
    let captionHtml = "点牌面设为主卡，点「+副」叠加最多 2 张副卡检验融合";
    let primaryBtnText = "检验融合";
    let primaryAction = "fuse";

    if (selectionMatchesFusion) {
      if (fusion.overall === "COMPATIBLE") {
        dockExtraCls = " compatible";
        const reason = fusion.pair_results[0]?.reason || "单卡直通，核心循环与代价闭环清晰。";
        captionHtml = `<span class="ok">契合度通过</span> · ${esc(reason)}`;
        primaryBtnText = pillarIdx < pillarCount ? `锁柱 ${pillarIdx} · 发下一柱牌 →` : "锁定融合 · 进入圆桌审牌 →";
        primaryAction = "confirm";
      } else if (fusion.overall === "ADAPTABLE") {
        const cons = fusion.pair_results.map((p) => p.adaptation_constraint).filter(Boolean).join("；");
        captionHtml = `<span class="warn">可调和（ADAPTABLE）</span> · 约束：${esc(cons)}`;
        primaryBtnText = "确认约束并锁定 →";
        primaryAction = "confirm";
      } else {
        dockExtraCls = " rejected";
        const bad = fusion.pair_results.find((p) => p.verdict === "INCOMPATIBLE");
        captionHtml = `<span class="danger">融合拒收（INCOMPATIBLE）</span> · ${esc(bad?.reason || "节奏冲突，请换牌")}`;
        primaryBtnText = "重新检验";
        primaryAction = "fuse";
      }
    }

    const subSlotsHtml = [0, 1]
      .map((idx) => {
        const sc = subCards[idx];
        return sc
          ? `<div class="slot-chip"><span class="tag">副</span><span>${esc(sc.title)}</span><button class="rm" data-rm="${esc(sc.card_id)}">×</button></div>`
          : `<div class="slot-chip empty">+ 可叠副卡</div>`;
      })
      .join('<span class="fusion-op">×</span>');

    container.innerHTML = `
      <div class="cue-block">
        <h2>挑出有灵感的玩法切入</h2>
        <p>${
          upstreamLock
            ? `已锁柱 1：${esc(upstreamLock)} · 现在为柱 ${pillarIdx}（${PILLAR_ZH[ps.pillar]}）抽牌`
            : `支柱 ${pillarIdx}/${pillarCount}（${PILLAR_ZH[ps.pillar]}）· ${s.boundary.ideation_mode === "refine" ? "原意精炼对照" : "纯角度思维风暴"}`
        }</p>
        <div class="cue-tools">
          <button class="quiet-btn" id="btn-reroll">↻ 换一批角度重抽</button>
          ${s.active_pillar_index > 0 ? `<button class="quiet-btn" id="btn-unlock-p1">↶ 解锁柱 1 回溯</button>` : ""}
          ${deadCards.length ? `<button class="quiet-btn" id="btn-view-red">废牌堆 (${deadCards.length})</button>` : ""}
        </div>
      </div>

      <section class="${gridCls}" id="card-table-grid">${cardsHtml}</section>

      <footer class="fusion-footer">
        <div class="fusion-dock${dockExtraCls}" id="fusion-dock">
          ${
            mainCard
              ? `<div class="slot-chip"><span class="tag">主</span><span>${esc(mainCard.title)}</span><button class="rm" data-rm="${esc(mainCard.card_id)}">×</button></div>`
              : `<div class="slot-chip empty">点选 1 张主卡</div>`
          }
          <span class="fusion-op">×</span>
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
                toast("副卡最多叠加 2 张", "err");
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
        toast("已换一批新角度重新发牌", "ok");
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
          toast("已解锁柱 1，可重新挑牌", "ok");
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
            new Promise((r) => setTimeout(r, 400)),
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
        btn.textContent = "锁定并推进中…";
        try {
          const data = await api("POST", `/api/projects/${encodeURIComponent(s.project_id)}/step1/confirm`, {});
          const movedToPillar2 = data.session.stage === "STEP1_CARD_PICK";
          if (movedToPillar2) {
            state.pickMainId = null;
            state.pickSubIds = [];
          }
          applySessionPayload(data, { autoFollowStage: true, triggerDeal: movedToPillar2 });
          toast(movedToPillar2 ? "柱 1 已锁定，已发柱 2 手牌" : "已起草骨架，进入五方圆桌审牌", "ok");
        } catch (err) {
          btn.disabled = false;
          toast(err.message, "err");
        }
      }
    };
  }

  function openCardDetailModal(card) {
    if (!card) return;
    openModal(
      `${card.title}（${card.angle_name}）`,
      `底座：${card.provider_tag} · 1B 灯号：${card.feasibility}`,
      `
        <div class="kv-card" style="border-color:var(--gold-border-soft)"><div class="k" style="color:var(--gold)">完整想法</div><div class="v">${esc(card.pitch || "")}</div></div>
        <div class="kv-card"><div class="k">玩家手头在干嘛（Core Verb）</div><div class="v">${esc(card.core_verb)}</div></div>
        <div class="kv-card"><div class="k">爽点与博弈代价</div><div class="v">${esc(card.tension_tradeoff)}</div></div>
        <div class="kv-card"><div class="k">反差钩子</div><div class="v">${esc(card.angle_hook)}</div></div>
        <div class="kv-card"><div class="k">1B 判官评估</div><div class="v">受众：${esc(card.target_audience || "-")}<br/>评语：${esc(card.screen_note || "-")}</div></div>
        ${
          card.yellow_shrink_plan
            ? `<div class="kv-card" style="border-color:rgba(207,160,88,0.4)"><div class="k" style="color:var(--warn)">YELLOW 缩水可行改法</div><div class="v">${esc(card.yellow_shrink_plan)}</div></div>`
            : ""
        }
      `
    );
  }

  /* ---------------- Step 2 · 五方圆桌审牌桌 ---------------- */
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
                    <span class="sev-pill ${isHard ? "hard" : "soft"}">${isHard ? "硬红线" : "建议牌"}</span>
                  </div>
                  <div class="opinion-body" style="margin-top:10px;">${esc(p.failure_reason)}</div>
                  <div class="opinion-alt">改法：${esc(p.proposed_alternative)}</div>
                </div>
                <div class="opinion-actions">
                  ${
                    dec
                      ? `<span class="sev-pill ok">✓ 已批复 · ${esc(dec.action)}</span>`
                      : `
                        <button class="quiet-btn gold-outline" data-pa="${esc(p.proposal_id)}" data-act="ACCEPT">收牌采纳</button>
                        ${isHard ? "" : `<button class="quiet-btn" data-pa="${esc(p.proposal_id)}" data-act="REJECT_TO_BACKLOG">弃入灵感堆</button>`}
                        <button class="quiet-btn" data-pa="${esc(p.proposal_id)}" data-act="ESCALATE_TO_PILE_B">送对决台</button>
                      `
                  }
                </div>
              </article>
            `;
          })
          .join("")
      : `<div class="panel-hint">堆 A 意见牌已全部清台。</div>`;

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
                      <div class="opinion-head"><span class="opinion-role">${ROLE_SUIT[leftP.reviewer_role] || ""} ${ROLE_ZH[leftP.reviewer_role]}</span><span class="sev-pill hard">${esc(leftP.proposal_id)}</span></div>
                      <div class="opinion-body">${esc(leftP.proposed_alternative)}</div>
                    </div>
                    <div class="duel-vs">VS</div>
                    <div class="duel-side-card">
                      <div class="opinion-head"><span class="opinion-role">${ROLE_SUIT[rightP.reviewer_role] || ""} ${ROLE_ZH[rightP.reviewer_role]}</span><span class="sev-pill hard">${esc(rightP.proposal_id)}</span></div>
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
                          <span class="ribbon-tag">抉择牌 · 方案 ${esc(o.option_id)}</span>
                          <strong>${esc(o.label)}</strong>
                          <p>代价：${esc(o.tradeoff)}</p>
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
                  <span class="opinion-role">⚔ 冲突对决台 · ${esc(c.conflict_id)}</span>
                  <span class="panel-hint">${esc(c.triage_reason)}</span>
                </div>
                ${arenaHtml}
                ${abHtml}
                <div class="duel-exits">
                  ${
                    c.status === "RESOLVED"
                      ? `<span class="sev-pill ok">✓ 已收敛（${esc(c.exit_type)}）</span><span class="panel-hint" style="flex:1;">${esc(c.final_decision)}</span>`
                      : c.status === "OPEN"
                        ? `
                          <span class="panel-hint">三条死出口强制收敛：</span>
                          <div style="display:flex; gap:8px; flex-wrap:wrap;">
                            <button class="quiet-btn gold-outline" data-pb="${esc(c.conflict_id)}" data-exit="COMPROMISE_THIRD_WAY">出口① 折中合牌</button>
                            <button class="quiet-btn" data-pb="${esc(c.conflict_id)}" data-exit="PILLAR_WEIGHT_RULING">出口② 支柱裁决</button>
                            <button class="quiet-btn" data-pb="${esc(c.conflict_id)}" data-exit="HUMAN_AB_CHOICE">出口③ 翻出 A/B 牌由我选</button>
                          </div>
                        `
                        : `<span class="panel-hint" style="color:var(--gold);">点选上方 A 或 B 实体牌落印定调</span>`
                  }
                </div>
              </div>
            `;
          })
          .join("")
      : `<div class="panel-hint" style="text-align:center;">本轮无跨部门冲突对决。</div>`;

    const verdictHtml = latestDiff
      ? `
        <div class="verdict-strip">
          ${Object.entries(latestDiff.reviewer_verdicts)
            .map(([r, v]) => `<div class="seal-mini-card"><span class="status-dot ${v === "OK" ? "ok" : "danger"}"></span><span>${ROLE_SUIT[r] || ""} ${ROLE_ZH[r] || r} · ${esc(v)}</span></div>`)
            .join("")}
        </div>
      `
      : "";

    container.innerHTML = `
      <div class="table-section">
        <div class="cue-block">
          <h2>五方圆桌审牌 · 骨架 ${esc(skel.version)}</h2>
          <p>${isFrozen ? "四方已验 Diff 全绿，唯一双主干骨架牌组已冻结" : "先收完堆 A 意见牌，再解决堆 B 对决台，即可合稿出牌验 Diff"}</p>
          <div class="cue-tools">
            <button class="quiet-btn" id="btn-view-tree">翻看双主干树与符号表</button>
            ${latestDiff ? `<button class="quiet-btn" id="btn-view-diff">查看 Diff 与影响面 (${esc(latestDiff.to_version)})</button>` : ""}
          </div>
        </div>

        <div>
          <div class="section-label-row">
            <h3>堆 A · 单点意见牌（不开会）</h3>
            <span class="panel-hint">${pendingA ? `待处理 ${pendingA} 张 · 硬红线不可弃牌` : "全部已收牌"}</span>
          </div>
          <div class="opinion-spread">${pileACards}</div>
        </div>

        <div>
          <div class="section-label-row">
            <h3>堆 B · 跨部门冲突对决台</h3>
            <span class="panel-hint">${pendingB ? `待裁决 ${pendingB} 局` : "全部已收敛"}</span>
          </div>
          ${pileBDuels}
        </div>

        ${verdictHtml}

        <footer class="fusion-footer">
          ${
            isFrozen
              ? `<button class="primary-btn" id="btn-goto-step3">骨架已冻结 · 进入展开牌组 →</button>`
              : `<button class="primary-btn" id="btn-merge-diff" ${pendingA || pendingB ? "disabled" : ""}>合稿出牌 · 四方验 Diff →</button>`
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
          `骨架 Diff 清单 (${latestDiff.from_version} → ${latestDiff.to_version})`,
          "四方评委仅验此 Diff 与受影响子节点摘要",
          `
            <div class="kv-card"><div class="k">改动条目</div><div class="v">${latestDiff.changes.map((c) => `• ${esc(c.summary)}`).join("<br/>") || "无"}</div></div>
            <div class="kv-card"><div class="k">$0 自动提取受影响子节点（Blast Radius）</div><div class="v">${latestDiff.blast_radius_summary.map((x) => `• ${esc(x)}`).join("<br/>") || "未触及 Root"}</div></div>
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
          toast(`已落印方案 ${btn.dataset.abOpt} 并归档 ADR`, "ok");
        } catch (err) {
          toast(err.message, "err");
        }
      };
    });

    const mergeBtn = $("btn-merge-diff");
    if (mergeBtn) {
      mergeBtn.onclick = async () => {
        mergeBtn.disabled = true;
        mergeBtn.textContent = "合稿验签中…";
        playTone("fuse");
        try {
          const data = await api("POST", `/api/projects/${encodeURIComponent(s.project_id)}/step2/merge`, {});
          applySessionPayload(data, { autoFollowStage: false });
          toast("四方 Diff 全绿，唯一双主干骨架已冻结", "ok");
        } catch (err) {
          mergeBtn.disabled = false;
          mergeBtn.textContent = "合稿出牌 · 四方验 Diff →";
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

  /* ---------------- Step 3 · 展开双主干牌组 ---------------- */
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
          <h2>展开冻结骨架牌组 · 单遍填肉</h2>
          <p>3A 系统牌并行填规则 · 3B 场景牌两拍接力 · 3C $0 归并 · 3D 四工种整表共鸣复述</p>
        </div>
        <div style="display:grid; place-items:center; padding:18px 0;">
          <div class="deck-stack" id="btn-run-step3">
            <div class="deck-emblem">◆</div>
            <strong>展开牌组填肉 →</strong>
            <span>${skel.systems.length} 张系统牌 · ${leafCnt} 张场景牌</span>
          </div>
        </div>
      `;
      $("btn-run-step3").onclick = async () => {
        const el = $("btn-run-step3");
        el.style.pointerEvents = "none";
        el.querySelector("strong").textContent = "并发展开中…";
        playTone("deal");
        try {
          const data = await api("POST", `/api/projects/${encodeURIComponent(s.project_id)}/step3/fill`, {});
          applySessionPayload(data, { autoFollowStage: true });
          toast("双主干牌组填肉与整表共鸣复述完成", "ok");
        } catch (err) {
          el.style.pointerEvents = "";
          el.querySelector("strong").textContent = "展开牌组填肉 →";
          toast(err.message, "err");
        }
      };
      return;
    }

    const sysTierMap = Object.fromEntries(skel.systems.map((x) => [x.sys_id, x.focus_tier]));
    const sysCards = Object.values(s3.system_fills)
      .map((sf) => {
        const tier = sysTierMap[sf.sys_id] || "FLOW";
        return `
          <article class="game-card interactive ${tier === "ANCHOR" ? "gold-card" : ""} tree-play-card" data-inspect-sys="${esc(sf.sys_id)}">
            <div>
              <div class="card-top">
                <span class="angle-tag">⬡ ${esc(sf.gdd_id)} · ${tier === "ANCHOR" ? "★ ANCHOR" : tier}</span>
                <span class="status-dot ok"></span>
              </div>
              <h4>${esc(sf.system_deliverable.title)}</h4>
              <p>${esc(sf.core_rules)}</p>
            </div>
            <div class="card-foot"><span>${esc(sf.sys_id)}</span><span>翻看 5 槽位</span></div>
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
                <span class="angle-tag">✦ 场景牌 · ${wf.deliverables.length} 项交付</span>
                <span class="status-dot ok"></span>
              </div>
              <h4>${esc(wf.scene_id)}</h4>
              <p>${esc(wf.emotion_beats[0] || "已生成 5 行场景情绪节拍")}</p>
            </div>
            <div class="card-foot"><span>${esc(wf.linked_gdd_refs.join(", "))}</span><span>翻看 5 拍节拍</span></div>
          </article>
        `
      )
      .join("");

    const echoCards = ["system", "narrative", "art", "audio"]
      .map((d) => {
        const ec = s3.understanding_echoes[d];
        return ec ? `<article class="game-card echo-play-card"><h4>${DISC_SUIT[d]} ${DISC_ZH[d]} · 整表共鸣</h4><p>${esc(ec.summary)}</p></article>` : "";
      })
      .join("");

    container.innerHTML = `
      <div class="table-section">
        <div class="cue-block">
          <h2>双主干牌组已展开</h2>
          <p>点击任意牌面翻看完整 5 槽位、情绪节拍与需求卡；下方四枚共鸣印牌核对体验对齐</p>
          <div class="cue-tools">
            <button class="quiet-btn" id="btn-preview-gdd">翻看归并后的 MASTER_GDD</button>
          </div>
        </div>
        <div class="deck-spread-row">${sysCards}${worldCards}</div>
        <div>
          <div class="section-label-row">
            <h3>Step 3D · 四工种整表共鸣印牌</h3>
            <span class="panel-hint">确认四张需求表没有各做各的</span>
          </div>
          <div class="echo-card-grid">${echoCards}</div>
        </div>
        <footer class="fusion-footer">
          <button class="primary-btn" id="btn-run-step4">送检印台 · 运行 Step 4 写后审计 →</button>
        </footer>
      </div>
    `;

    attachCardGlint(container);
    container.querySelectorAll("[data-inspect-sys]").forEach((el) => {
      el.onclick = () => {
        playTone("pick");
        const sf = s3.system_fills[el.dataset.inspectSys];
        openModal(
          `${sf.sys_id} · ${sf.system_deliverable.title}`,
          `${sf.tree_path} · 映射 ${sf.gdd_id}`,
          `
            <div class="kv-card"><div class="k">5 槽位规则</div><div class="v">入口：${esc(sf.entry_trigger)}<br/>规则：${esc(sf.core_rules)}<br/>胜出：${esc(sf.win_exit)}<br/>失败：${esc(sf.fail_exit)}<br/>验收：${esc(sf.acceptance_oracle)}</div></div>
            ${sf.anchor_polish_note ? `<div class="kv-card" style="border-color:var(--gold-border-soft)"><div class="k" style="color:var(--gold)">★ ANCHOR 微打磨</div><div class="v">${esc(sf.anchor_polish_note)}</div></div>` : ""}
            <pre class="code-block">${esc(JSON.stringify(sf.system_deliverable, null, 2))}</pre>
          `
        );
      };
    });
    container.querySelectorAll("[data-inspect-world]").forEach((el) => {
      el.onclick = () => {
        playTone("pick");
        const wf = s3.world_fills[el.dataset.inspectWorld];
        openModal(
          `场景牌 · ${wf.scene_id}`,
          `${wf.tree_path} · 归属 ${wf.linked_gdd_refs.join(", ")}`,
          `
            <div class="kv-card"><div class="k">第 1 拍 · 牵头方 5 行情绪节拍</div><div class="v">${wf.emotion_beats.map((b) => esc(b)).join("<br/>")}</div></div>
            <div class="kv-card"><div class="k">第 2 拍 · 唤醒工种场景交付</div><div class="v">${wf.deliverables.map((d) => `• [${esc(d.req_id)} / ${esc(d.size_hint)}] ${esc(d.title)}`).join("<br/>")}</div></div>
          `
        );
      };
    });
    $("btn-preview-gdd").onclick = () =>
      openModal("MASTER_GDD.md（3C 归并草稿）", "纯 What 业务规格，零实现词", `<pre class="code-block">${esc(s3.reduced_master_gdd_md)}</pre>`);
    $("btn-run-step4").onclick = async () => {
      const b = $("btn-run-step4");
      b.disabled = true;
      b.textContent = "检印审计中…";
      playTone("fuse");
      try {
        const data = await api("POST", `/api/projects/${encodeURIComponent(s.project_id)}/step4/audit`, {});
        applySessionPayload(data, { autoFollowStage: false });
        state.viewStep = "step4";
        renderAll();
        toast("写后硬规则与体验体检完成", "ok");
      } catch (err) {
        b.disabled = false;
        b.textContent = "送检印台 · 运行 Step 4 写后审计 →";
        toast(err.message, "err");
      }
    };
  }

  /* ---------------- Step 4 · 硬规则检印符牌台 ---------------- */
  function renderStep4(container) {
    const s = state.session;
    const report = s.step4_reports.length ? s.step4_reports[s.step4_reports.length - 1] : null;
    if (!report) return renderStep3(container);

    const checkLabels = {
      five_slots_complete: "5 槽位完备",
      no_placeholder_words_clean: "零 TBD 占位词",
      linked_gdd_ref_integrity: "需求溯源闭合",
      gdd_bidirectional_na_closed: "双向 N/A 零漏项",
      system_no_how_blacklist_clean: "纯 What 零实现词",
      cross_table_state_event_closed: "ST/EVT/Canon 闭合",
      pacing_and_cognitive_load_audit: "首 5 分钟 ≤3 概念",
      understanding_echo_aligned: "四表共鸣对齐",
      feasibility_cold_reader_audit: "异构体验总评",
    };

    const sealCards = Object.entries(checkLabels)
      .map(([k, label]) => `<div class="game-card audit-seal-card"><span>${label}</span><span class="status-dot ${report.mechanical_checks[k] ? "ok" : "danger"}"></span></div>`)
      .join("");

    container.innerHTML = `
      <div class="table-section" style="max-width:920px;">
        <div class="cue-block">
          <h2>检印台 · ${report.passed ? "九印全绿通过" : "检出待补丁缺口"}</h2>
          <p>首 5 分钟新概念 ${report.first_5min_new_concepts}/3 · ANCHOR 配额 ${report.anchor_module_count}/2 · 补丁熔断 ${s.step4_patch_rounds}/2</p>
        </div>
        <div class="audit-seal-grid">${sealCards}</div>
        <div class="game-card gold-card" style="padding:18px 22px;">
          <div class="opinion-head" style="margin-bottom:8px;">
            <span class="opinion-role">✦ Step 4B · 异构体检判官评语</span>
            <span class="sev-pill ${report.passed ? "ok" : "hard"}">${report.passed ? "PASS" : `${report.issues.length} 项待修`}</span>
          </div>
          <p style="font-size:13px; color:var(--text-sub);">${esc(report.auditor_notes)}</p>
        </div>
        <footer class="fusion-footer" style="flex-direction:row; justify-content:center; gap:14px;">
          <button class="ghost-btn" id="btn-re-audit">重新检印</button>
          <button class="primary-btn" id="btn-goto-step5" ${report.passed || report.fuse_tripped_for_human ? "" : "disabled"}>前往导演封缄牌盒 →</button>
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

  /* ---------------- Step 5 · 导演终审牌 + 封缄印 / 交付牌盒 ---------------- */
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
              <div class="k" style="color:var(--gold);">★ GOLDEN_SPARK · ${esc(sp.scope_cost)}</div>
              <div class="v">${esc(sp.text)}</div>
            </div>
            <button class="quiet-btn${sp.adopted_by_human ? " gold-outline" : ""}" data-spark="${esc(sp.idea_id)}" data-adopted="${sp.adopted_by_human ? "1" : "0"}" ${isFrozen ? "disabled" : ""}>
              ${sp.adopted_by_human ? "✓ 破格纳入" : "留作旁路"}
            </button>
          </div>
        `
      )
      .join("");

    const rightSealOrBox = isFrozen
      ? `
        <div class="deck-stack" id="btn-view-bundle" title="点击翻阅交付牌盒内全部冻结文件">
          <div class="deck-emblem">✓</div>
          <strong>交付牌盒 ${esc(s.spec_version)}</strong>
          <span>点此翻阅冻结文件</span>
        </div>
      `
      : `
        <button class="wax-seal-btn" id="btn-freeze-signoff" title="导演落印并冻结交付包">
          <div class="wax-seal-core">
            <strong>落印</strong>
            <span>冻结交付</span>
          </div>
        </button>
      `;

    container.innerHTML = `
      <div class="table-section">
        <div class="cue-block">
          <h2>${isFrozen ? `已封缄交付牌盒 · ${esc(s.spec_version)}` : `导演终审定稿 · ${esc(s.spec_version)}`}</h2>
          <p>${esc(rev.ten_sec_store_pitch || "")}</p>
        </div>

        <div class="signoff-layout">
          <div class="game-card gold-card signoff-card">
            <div class="card-ribbon" style="margin-bottom:2px;">
              <span class="ribbon-tag">✦ FINAL MASTER CARD · ${esc(s.spec_version)}</span>
              <span class="panel-hint">${(rev.adr_summaries || []).length} 条 ADR（右上角牌盒档案可查）</span>
            </div>
            <p style="font-size:13px; color:var(--text-sub);">${esc(rev.core_experience_promise || "")}</p>
            <div style="display:grid; grid-template-columns:1fr 1fr; gap:10px;">${echoBrief}</div>
            ${sparks}
            ${
              isFrozen
                ? `
                  <div class="sha-box">canonical_sha256: ${esc(s.frozen_canonical_sha256 || "")}</div>
                  <div class="form-footer">
                    <span class="panel-hint">已归档 .deliberation 树源码快照，编排层可直接严格模式接入</span>
                    <button class="quiet-btn gold-outline" id="btn-open-delta">发起 Delta RFC 升版新局</button>
                  </div>
                `
                : `<input id="signoff-note" class="input" value="基调清晰，四工种反向复述一致，准予封缄交付编排层。" />`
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
          toast(`已落印封缄交付牌盒 ${data.session.spec_version}`, "ok");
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

  /* ---------------- 右侧抽屉 & 弹层 ---------------- */
  function openArchiveDrawer(initialTab = "boundary") {
    const s = state.session;
    if (!s) return;
    $("drawer-title").textContent = "牌盒档案与隐藏细节";
    $("drawer-subtitle").textContent = `${s.project_name || s.project_id} · ${s.spec_version}`;

    const tabs = [
      { id: "boundary", label: "边界与废牌" },
      { id: "tree", label: "双主干树" },
      { id: "adr", label: `ADR (${s.adr_entries.length})` },
      { id: "canon", label: `Canon (${s.canon_entries.length})` },
      { id: "events", label: "审计事件" },
      { id: "runtime", label: "底座配置" },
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
        <div class="kv-card"><div class="k">灵感原文</div><div class="v">${esc(b.seed_idea)}</div></div>
        <div class="kv-card"><div class="k">体量 / 支柱优先级 / 发散模式</div><div class="v">${esc(b.scope_tier)} · ${(b.lead_pillars || []).map((x) => PILLAR_ZH[x] || x).join(" > ")} · ${esc(b.ideation_mode)}</div></div>
        ${b.negatives && b.negatives.length ? `<div class="kv-card"><div class="k">自动提取的排雷边界</div><div class="v">${b.negatives.map((n) => `• ${esc(n)}`).join("<br/>")}</div></div>` : ""}
        <div class="kv-card"><div class="k">$0 护栏拦截的 RED 废牌（${dead.length} 张）</div><div class="v">${
          dead.length ? dead.map((c) => `• [${esc(c.title)} / ${esc(c.angle_name)}] ${esc(c.screen_note)}`).join("<br/>") : "当前柱无销毁废牌"
        }</div></div>
      `;
    } else if (tabId === "tree") {
      const skel = s.step2.frozen_skeleton || s.step2.current_skeleton;
      body.innerHTML = skel
        ? `<div class="kv-card"><div class="k">骨架 ${esc(skel.version)}</div><div class="v">状态 ${skel.symbol_registry.states.length} · 事件 ${skel.symbol_registry.events.length} · 输入 ${skel.symbol_registry.inputs.length}</div></div><pre class="code-block">${esc(JSON.stringify(skel, null, 2))}</pre>`
        : `<div class="panel-hint">完成 Step 1 后呈现唯一双主干树。</div>`;
    } else if (tabId === "adr") {
      body.innerHTML = s.adr_entries.length
        ? s.adr_entries.map((a) => `<div class="kv-card"><div class="k">${esc(a.adr_id)} · ${esc(a.trigger)}</div><div class="v"><b>裁决：</b>${esc(a.decision)}<br/><b>依据：</b>${esc(a.rationale)}</div></div>`).join("")
        : `<div class="panel-hint">暂无 ADR 记录。</div>`;
    } else if (tabId === "canon") {
      body.innerHTML = s.canon_entries
        .map((c) => `<div class="kv-card"><div class="k">${esc(c.canon_id)} · ${esc(c.name)}</div><div class="v">${c.immutable_facts.map((f) => `• ${esc(f)}`).join("<br/>")}</div></div>`)
        .join("");
    } else if (tabId === "events") {
      body.innerHTML = `<div class="panel-hint">读取事件流…</div>`;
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
    $("drawer-title").textContent = `交付牌盒 · ${s.spec_version}`;
    $("drawer-subtitle").textContent = s.frozen_handoff_dir || "";
    $("drawer-tabs").innerHTML = "";
    $("drawer-body").innerHTML = `<div class="panel-hint">翻阅中…</div>`;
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
      "发起 Delta RFC 增量升版",
      `基于 ${s.spec_version} 树源码快照局部修订，$0 脚本自动生成 diff_summary.yaml`,
      `
        <div class="field-grid">
          <div class="field"><label>变更单编号</label><input id="rfc-id" class="input" value="CR-${Date.now().toString().slice(-6)}" /></div>
          <div class="field">
            <label>变更级别</label>
            <select id="rfc-tier" class="select-box">
              <option value="TIER_A_LOCAL_TUNING">Tier A · 局部微调（跳过 Step 0~2）</option>
              <option value="TIER_B_CHAPTER_EXTEND">Tier B · 新章节增量扩展</option>
              <option value="TIER_C_CORE_PIVOT">Tier C · 核心支柱重构</option>
            </select>
          </div>
          <div class="field full"><label>受影响需求 ID（可选：${esc(allReqs.join(", "))}）</label><input id="rfc-reqs" class="input" value="${esc(defaultImpact)}" /></div>
          <div class="field full"><label>问题描述</label><input id="rfc-prob" class="input" value="试玩反馈高危警示偏晚，玩家误以为仍处于安全区。" /></div>
          <div class="field full"><label>诉求变更</label><input id="rfc-delta" class="input" value="将高危警示与紧绷音乐轨切入阈值从 60 下调至 50。" /></div>
        </div>
        <div class="form-footer">
          <span class="panel-hint">Tier A 自动修订单节点并直达终审落印新版</span>
          <button class="primary-btn" id="btn-submit-rfc">提交升版新局 →</button>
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
        toast(`已生成升版 ${data.session.spec_version}，请终审落印`, "ok");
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
      toast(`初始化失败：${err.message}`, "err");
    }
  }

  boot();
})();
