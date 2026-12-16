(() => {
  const $ = (id) => document.getElementById(id);

  const STAGE_SHORT = {
    STEP0_BOUNDARY: "写灵感",
    STEP1_CARD_PICK: "选点子",
    STEP1_FUSION_CONFIRM: "选点子",
    STEP2_SKELETON_REVIEW: "评审方案",
    STEP2_HUMAN_CHOICE: "待拍板",
    STEP2_FROZEN: "展开设计",
    STEP3_FILLED: "质量体检",
    STEP4_AUDITED: "待定稿",
    STEP5_AWAITING_SIGNOFF: "待定稿",
    FROZEN: "已定稿",
  };

  const PROD_STATE_ZH = {
    LOADED: "待启动",
    AWAITING_TECH_CONFIRM: "待确认方案",
    RUNNING: "制作中",
    PAUSED: "已暂停",
    AWAITING_RELEASE: "待封版",
    RELEASED: "已完成",
    APPLYING_DELTA: "更新中",
  };

  const SYNC_LABEL = {
    ALIGNED: "制作同步中",
    READY_TO_PUSH: "可送入制作",
    UPGRADE_AVAILABLE: "有新版可同步",
    L1_IN_PROGRESS: "策划中",
    L2_ONLY: "制作中",
  };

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
    meta: "Meta",
    mistral: "Mistral",
    microsoft: "Microsoft",
    xai: "xAI",
    custom: "自定义",
  };

  const state = {
    activeLayer: "deliberation",
    activeOverlay: null, // null | "models" | "plugins"
    l1: null,
    l2: null,
    l3: null,
    studioStatus: null,
    linksOpen: false,
    // 动态模型中心状态
    poolData: null,
    poolModels: [],
    poolStrategy: "free_diverse",
    poolSingleId: "",
    poolOverrides: {},
    poolEndpoints: [],
    poolLayerFilter: "all",
    poolBusy: false,
    // 引擎插件中心状态
    pluginData: null,
    pluginBusy: false,
    scaffoldOpen: false,
  };

  function esc(val) {
    return String(val ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function toast(msg, kind = "ok") {
    const el = document.createElement("div");
    el.className = `studio-toast ${kind}`;
    el.textContent = msg;
    $("studio-toast-root").appendChild(el);
    setTimeout(() => el.remove(), 4200);
  }

  async function apiGet(url) {
    const res = await fetch(url);
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.message || `请求失败 (${res.status})`);
    return data;
  }

  async function apiPost(url, payload = {}) {
    const res = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.message || `请求失败 (${res.status})`);
    return data;
  }

  function postToFrame(frameId, msg) {
    const frame = $(frameId);
    if (!frame || !frame.contentWindow) return;
    try {
      frame.contentWindow.postMessage(msg, window.location.origin);
    } catch (_) {
      /* ignore before frame ready */
    }
  }

  function setOverlay(overlay) {
    state.activeOverlay = overlay;
    $("panel-models").classList.toggle("hidden", overlay !== "models");
    $("panel-plugins").classList.toggle("hidden", overlay !== "plugins");
    $("btn-studio-models").classList.toggle("gold-outline", overlay === "models");
    $("btn-studio-plugins").classList.toggle("gold-outline", overlay === "plugins");
    $("btn-layer-delib").classList.toggle("active", !overlay && state.activeLayer === "deliberation");
    $("btn-layer-orch").classList.toggle("active", !overlay && state.activeLayer === "orchestrator");
    $("btn-layer-exec").classList.toggle("active", !overlay && state.activeLayer === "execution");
  }

  function switchLayer(layer, { projectId = null, silentHash = false } = {}) {
    const target = ["orchestrator", "execution"].includes(layer) ? layer : "deliberation";
    state.activeLayer = target;
    setOverlay(null);

    $("frame-deliberation").classList.toggle("active", target === "deliberation");
    $("frame-orchestrator").classList.toggle("active", target === "orchestrator");
    $("frame-execution").classList.toggle("active", target === "execution");

    if (!silentHash) {
      const nextHash = `#layer=${target}`;
      if (window.location.hash !== nextHash) {
        history.replaceState(null, "", nextHash);
      }
    }

    if (target === "execution") {
      const frame = $("frame-execution");
      const pid = projectId || state.l2?.project_id || state.l1?.project_id;
      if (!frame.hasAttribute("src")) {
        frame.src = `/execution/${pid ? `?project=${encodeURIComponent(pid)}` : ""}`;
      } else {
        if (pid) postToFrame("frame-execution", { type: "studio:select-project", project_id: pid });
        postToFrame("frame-execution", { type: "studio:shown" });
      }
    } else if (target === "orchestrator") {
      if (projectId) {
        postToFrame("frame-orchestrator", { type: "studio:select-project", project_id: projectId });
      }
      setTimeout(() => postToFrame("frame-orchestrator", { type: "studio:shown" }), 40);
    } else if (projectId) {
      postToFrame("frame-deliberation", { type: "studio:select-project", project_id: projectId });
    }
  }

  function getActivePushCandidate() {
    const links = state.studioStatus?.links || [];
    const curL1Pid = state.l1?.project_id;
    const preferred = links.find(
      (x) => x.project_id === curL1Pid && (x.sync_status === "READY_TO_PUSH" || x.sync_status === "UPGRADE_AVAILABLE")
    );
    if (preferred) return preferred;
    return links.find((x) => x.sync_status === "READY_TO_PUSH" || x.sync_status === "UPGRADE_AVAILABLE") || null;
  }

  function renderHeader() {
    const status = state.studioStatus;
    if (status) {
      $("links-count-pill").textContent = String((status.links || []).length);
      $("models-count-pill").textContent = String(status.models_summary?.enabled_count ?? 0);
      $("plugins-count-pill").textContent = String(status.engine_plugins_summary?.enabled_count ?? 1);
    }

    // 统一项目徽章
    const activePid = state.l1?.project_id || state.l2?.project_id || state.l3?.project_id || "";
    const activeLink = (status?.links || []).find((x) => x.project_id === activePid);
    const projPill = $("studio-active-project");
    if (activePid) {
      projPill.textContent = activeLink?.project_name || activePid;
      projPill.classList.remove("hidden");
    } else {
      projPill.classList.add("hidden");
    }

    // L1 徽章
    const l1 = state.l1;
    if (l1 && l1.project_id) {
      $("l1-status-badge").textContent = STAGE_SHORT[l1.stage] || "进行中";
    } else if (status?.deliberation?.count > 0) {
      const first = status.deliberation.projects[0];
      $("l1-status-badge").textContent = STAGE_SHORT[first.stage] || "进行中";
    } else {
      $("l1-status-badge").textContent = "新建项目";
    }

    // L2 徽章
    const l2 = state.l2;
    if (l2 && l2.project_id) {
      const gateStr = l2.pending_gates > 0 ? ` · ${l2.pending_gates} 待确认` : "";
      $("l2-status-badge").textContent = `${l2.progress_cp ?? 0}%${gateStr}`;
    } else if (status?.orchestrator?.count > 0) {
      const first = status.orchestrator.projects[0];
      $("l2-status-badge").textContent = PROD_STATE_ZH[first.project_state] || "待启动";
    } else {
      $("l2-status-badge").textContent = "等待定稿";
    }

    // L3 徽章
    const l3 = state.l3;
    const execInfo = status?.execution;
    if (l3 && typeof l3.total === "number" && l3.total > 0) {
      $("l3-status-badge").textContent = `${l3.approved}/${l3.total} 通过`;
    } else if (execInfo?.connected) {
      $("l3-status-badge").textContent = execInfo.count > 0 ? `${execInfo.count} 项目就绪` : "已连接";
    } else {
      $("l3-status-badge").textContent = "未连接";
    }

    // L1 -> L2 桥接按钮
    const btn = $("btn-bridge-push");
    const txt = $("bridge-arrow-text");
    const candidate = getActivePushCandidate();
    btn.classList.remove("ready", "aligned");

    if (candidate) {
      btn.classList.add("ready");
      txt.textContent = candidate.sync_status === "UPGRADE_AVAILABLE" ? "同步新版 →" : "送入制作 →";
      btn.title = `将「${candidate.project_name || candidate.project_id}」送入制作排程并启动编排`;
      btn.dataset.pushProject = candidate.project_id;
      btn.dataset.pushDir = candidate.l1_frozen_dir || "";
    } else {
      delete btn.dataset.pushProject;
      delete btn.dataset.pushDir;
      const curPid = state.l1?.project_id || state.l2?.project_id;
      const aligned = (status?.links || []).find((x) => x.project_id === curPid && x.sync_status === "ALIGNED");
      if (aligned) {
        btn.classList.add("aligned");
        txt.textContent = "✓";
        btn.title = "策划方案与制作版本已同步";
      } else {
        txt.textContent = "→";
        btn.title = "策划定稿后可在此一键送入制作";
      }
    }
  }

  function renderLinksPopover() {
    const listEl = $("links-list");
    const links = state.studioStatus?.links || [];
    if (!links.length) {
      listEl.innerHTML = `<div style="color:var(--text-muted); padding:14px 0; text-align:center;">还没有项目，在策划构思页写下灵感即可开始。</div>`;
      return;
    }

    listEl.innerHTML = links
      .map((item) => {
        const l1Text = item.l1_stage ? `策划：${STAGE_SHORT[item.l1_stage] || "进行中"}` : "策划：—";
        const l2Text = item.l2_state
          ? `制作：${PROD_STATE_ZH[item.l2_state] || "进行中"} (${item.l2_progress_cp}%)`
          : "制作：未开始";
        const canPush = item.l1_has_frozen_bundle && item.l1_frozen_dir;
        const pushLabel = item.l2_state
          ? item.l1_version !== item.l2_version
            ? "同步新版 →"
            : "重新同步"
          : "送入制作并启动 →";
        return `
          <div class="link-row">
            <div class="link-row-top">
              <div><span class="link-title">${esc(item.project_name)}</span></div>
              <span class="sync-tag ${esc(item.sync_status)}">${esc(SYNC_LABEL[item.sync_status] || "进行中")}</span>
            </div>
            <div class="link-meta">
              <span>${esc(l1Text)}</span>
              <span>${esc(l2Text)}</span>
            </div>
            <div class="link-actions">
              ${item.l1_stage ? `<button class="studio-btn btn-xs" data-open-l1="${esc(item.project_id)}">策划构思</button>` : ""}
              ${canPush ? `<button class="studio-btn btn-xs gold-outline" data-push-l2="${esc(item.project_id)}" data-push-dir="${esc(item.l1_frozen_dir)}">${pushLabel}</button>` : ""}
              ${item.l2_state ? `<button class="studio-btn btn-xs" data-open-l2="${esc(item.project_id)}">制作排程</button>` : ""}
              ${item.l2_state ? `<button class="studio-btn btn-xs" data-open-l3="${esc(item.project_id)}">产出验收</button>` : ""}
            </div>
          </div>`;
      })
      .join("");

    listEl.querySelectorAll("[data-open-l1]").forEach((btn) => {
      btn.onclick = () => {
        setLinksOpen(false);
        switchLayer("deliberation", { projectId: btn.dataset.openL1 });
      };
    });
    listEl.querySelectorAll("[data-open-l2]").forEach((btn) => {
      btn.onclick = () => {
        setLinksOpen(false);
        switchLayer("orchestrator", { projectId: btn.dataset.openL2 });
      };
    });
    listEl.querySelectorAll("[data-open-l3]").forEach((btn) => {
      btn.onclick = () => {
        setLinksOpen(false);
        switchLayer("execution", { projectId: btn.dataset.openL3 });
      };
    });
    listEl.querySelectorAll("[data-push-l2]").forEach((btn) => {
      btn.onclick = async () => {
        await pushProjectToOrchestrator(btn.dataset.pushL2, btn.dataset.pushDir, { autoStart: true });
      };
    });
  }

  function setLinksOpen(open) {
    state.linksOpen = Boolean(open);
    $("links-popover").classList.toggle("hidden", !state.linksOpen);
    $("btn-links-toggle").setAttribute("aria-expanded", String(state.linksOpen));
    if (state.linksOpen) refreshStudioStatus();
  }

  async function refreshStudioStatus() {
    try {
      state.studioStatus = await apiGet("/api/studio/status");
      renderHeader();
      if (state.linksOpen) renderLinksPopover();
    } catch (_) {
      /* ignore transient */
    }
  }

  async function pushProjectToOrchestrator(projectId, handoffDir, { autoStart = true } = {}) {
    try {
      const res = await apiPost("/api/studio/handoff-to-orchestrator", {
        project_id: projectId,
        handoff_dir: handoffDir || "",
        auto_start: Boolean(autoStart),
      });
      setLinksOpen(false);
      await refreshStudioStatus();
      switchLayer("orchestrator", { projectId: res.project_id });
      const disp = (res.dispatched_groups || []).length ? ` · 已派发 ${res.dispatched_groups.join("、")}` : "";
      toast(res.auto_started ? `已启动第二层编排（${res.spec_version}${disp}）` : `已送入制作排程（${res.spec_version}）`, "ok");
    } catch (err) {
      toast(err.message, "err");
    }
  }

  /* ==========================================================================
     统一动态模型中心（实时探测本机网关/CLI + 刷新扫描 + 三层 Agent 智能推荐）
     ========================================================================== */
  function defaultEnvFor(provider) {
    if (provider === "magpie") return "MAGPIE_API_KEY";
    if (provider === "google" || provider === "gemini-cli" || provider === "agy-cli") return "GEMINI_API_KEY";
    if (provider === "anthropic" || provider === "claude-cli") return "ANTHROPIC_API_KEY";
    if (provider === "deepseek") return "DEEPSEEK_API_KEY";
    return "OPENAI_API_KEY";
  }

  function hydratePoolState(data) {
    state.poolData = data;
    state.poolStrategy = data.strategy || "free_diverse";
    state.poolSingleId = data.single_model_id || "";
    state.poolOverrides = { ...(data.overrides || {}) };
    state.poolEndpoints = [...(data.custom_endpoints || [])];
    state.poolModels = (data.models || []).map((m) => ({
      ...m,
      _expanded: false,
      _newKey: "",
      _testing: false,
      _testRes: null,
    }));
  }

  async function openModelsPanel({ refresh = false } = {}) {
    setOverlay("models");
    const root = $("panel-models");
    if (!state.poolData || refresh) {
      root.innerHTML = `<div class="panel-inner"><div class="sp-card"><p class="panel-sub">正在实时扫描本机模型网关（Magpie / Ollama / LM Studio）与本地 CLI…</p></div></div>`;
      try {
        const data = refresh
          ? await apiPost("/api/studio/model-pool/refresh", { custom_endpoints: state.poolEndpoints })
          : await apiGet("/api/studio/model-pool?refresh=1");
        hydratePoolState(data);
        await refreshStudioStatus();
      } catch (err) {
        root.innerHTML = `<div class="panel-inner"><div class="err-banner">扫描失败：${esc(err.message)}</div></div>`;
        return;
      }
    }
    renderModelsPanel();
  }

  function renderModelsPanel() {
    const root = $("panel-models");
    const data = state.poolData || {};
    const discovery = data.discovery || data.local_env || {};
    const sources = discovery.sources || [];
    const tagLabels = data.tag_labels || {};
    const strategies = data.strategies || [];
    const diag = data.diagnostics || {};
    const allRouting = data.all_routing || [];

    const enabledChat = state.poolModels.filter((m) => m.enabled && m.available !== false && (m.modality || "chat") === "chat");
    const cliCount = enabledChat.filter((m) => m.adapter === "cli").length;

    const sourcesHtml = sources
      .map((src) => {
        const online = Boolean(src.running || (src.kind === "cli" && src.installed));
        const countLabel = src.kind === "cli"
          ? (online ? "已安装 · 可直连" : "未安装")
          : (online ? `运行中 · ${src.model_count || 0} 个模型` : "未启动 / 不可达");
        return `
          <div class="source-pill ${online ? "online" : ""}">
            <div class="source-pill-top">
              <span class="source-name"><span class="status-dot ${online ? "ok" : "muted"}"></span>${esc(src.name)}</span>
              <span class="chip ${online ? (src.kind === "cli" ? "cli" : "ok") : ""}">${esc(countLabel)}</span>
            </div>
            <div class="source-meta" title="${esc(src.endpoint || src.path || src.error || "")}">
              ${esc(src.endpoint || src.path || (online ? "就绪" : src.error || "未开启"))}
            </div>
          </div>`;
      })
      .join("");

    const strategyBtns = strategies
      .map(
        (st) =>
          `<button type="button" class="studio-btn ${state.poolStrategy === st.id ? "gold-outline" : ""}" data-mp-strategy="${esc(st.id)}" title="${esc(st.desc)}">${esc(st.name)}</button>`
      )
      .join("");

    const warningsHtml = (diag.warnings || [])
      .map((w) => `<div class="warn-banner">⚠ ${esc(w)}</div>`)
      .join("");

    const modelsHtml = state.poolModels.length
      ? state.poolModels
          .map((m, idx) => {
            const isCli = m.adapter === "cli";
            const pOpts = isCli ? ["agy-cli", "claude-cli", "codex-cli", "gemini-cli"] : ["magpie", "compatible", "openai", "anthropic", "google", "deepseek"];
            const curProv = pOpts.includes(isCli ? m.runtime : m.provider) ? (isCli ? m.runtime : m.provider) : pOpts[0];
            const tr = m._testRes;
            const testHtml = tr
              ? `<div style="font-size:11.5px; color:${tr.ok ? "var(--ok)" : "#f0b3a6"}">${tr.ok ? `✓ 连通正常（${tr.latency_sec ?? 0}s）` : `✕ ${esc(tr.error_message || "连通失败")}`}</div>`
              : "";
            const tagsHtml = (m.tags || [])
              .slice(0, 5)
              .map((t) => `<span class="chip">${esc(tagLabels[t] || t)}</span>`)
              .join("");
            return `
              <div class="model-row ${m.enabled ? "" : "is-disabled"}">
                <div class="model-row-main">
                  <div class="model-row-left">
                    <input type="checkbox" data-mp-toggle="${idx}" ${m.enabled ? "checked" : ""} />
                    <div style="min-width:0;">
                      <div class="model-title-line">
                        <span class="status-dot ${m.enabled ? "ok" : "muted"}"></span>
                        <strong>${esc(m.label || m.model || m.runtime)}</strong>
                        <span class="chip ${isCli ? "cli" : "gold"}">${esc(isCli ? "本地 CLI" : m.source_name || m.provider)}</span>
                        <span class="chip">${esc(VENDOR_ZH[m.vendor] || m.vendor || "自定义")}</span>
                        ${m.origin === "manual" ? `<span class="chip">手动</span>` : ""}
                      </div>
                      <div class="model-sub-line">
                        <code>${esc(isCli ? m.cli_path || m.runtime : m.model)}</code>
                        ${tagsHtml}
                      </div>
                    </div>
                  </div>
                  <div class="panel-actions">
                    <button type="button" class="studio-btn btn-xs" data-mp-test="${idx}" ${m._testing ? "disabled" : ""}>${m._testing ? "测通中…" : "测通"}</button>
                    <button type="button" class="studio-btn btn-xs" data-mp-expand="${idx}">${m._expanded ? "收起 ▴" : "编辑 ▾"}</button>
                  </div>
                </div>
                ${testHtml}
                ${
                  m._expanded
                    ? `<div class="edit-grid">
                        <select class="sp-select" data-mp-field="adapter" data-mp-idx="${idx}">
                          <option value="api" ${m.adapter === "api" ? "selected" : ""}>API / 本地网关</option>
                          <option value="cli" ${m.adapter === "cli" ? "selected" : ""}>本地 CLI</option>
                        </select>
                        <select class="sp-select" data-mp-field="provider" data-mp-idx="${idx}">
                          ${pOpts.map((p) => `<option value="${p}" ${curProv === p ? "selected" : ""}>${p}</option>`).join("")}
                        </select>
                        <input class="sp-input" data-mp-field="model" data-mp-idx="${idx}" value="${esc(m.model || "")}" placeholder="${isCli ? "留空用默认模型" : "模型名，如 qwen2.5:14b"}" />
                        <input class="sp-input" data-mp-field="label" data-mp-idx="${idx}" value="${esc(m.label || "")}" placeholder="显示名称" />
                        <input class="sp-input" data-mp-field="api_base" data-mp-idx="${idx}" value="${esc(m.api_base || "")}" placeholder="API Base URL" ${isCli ? "disabled" : ""} />
                        <input class="sp-input" type="password" data-mp-field="_newKey" data-mp-idx="${idx}" value="${esc(m._newKey || "")}" placeholder="API Key（本地网关可留空）" />
                        <button type="button" class="studio-btn btn-xs danger-outline" data-mp-remove="${idx}">移出模型池</button>
                      </div>`
                    : ""
                }
              </div>`;
          })
          .join("")
      : `<div class="warn-banner">本机当前未扫描到任何运行中的本地模型网关或 CLI。请先启动 Magpie / Ollama / LM Studio 或安装 Claude / Codex / Gemini CLI 后点击右上角「↻ 刷新扫描本地模型」，或点击「+ 手动添加模型」。</div>`;

    // 三层 Agent 推荐列表（按层筛选）
    const filteredRouting = allRouting.filter(
      (r) => state.poolLayerFilter === "all" || r.layer === state.poolLayerFilter
    );
    const grouped = {};
    for (const r of filteredRouting) {
      (grouped[r.group] = grouped[r.group] || []).push(r);
    }
    const recsHtml = Object.entries(grouped)
      .map(
        ([grp, rows]) => `
          <div class="rec-group">
            <div class="rec-group-title">${esc(grp)}</div>
            ${rows
              .map((r) => {
                const ovVal = state.poolOverrides[r.key] || "";
                const candBtns = (r.recommendations || [])
                  .map(
                    (c, ci) => `
                      <button type="button" class="rec-cand-btn ${r.model_id === c.model_id ? "active" : ""}"
                        data-mp-pick-role="${esc(r.key)}" data-mp-pick-model="${esc(c.model_id)}"
                        title="${esc(c.reason)}（匹配分 ${c.score}）">
                        ${ci === 0 ? "★ " : ""}${esc(c.label)}${c.adapter === "cli" ? " [CLI]" : ""}
                      </button>`
                  )
                  .join("");
                return `
                  <div class="rec-row">
                    <div>
                      <div class="rec-role-name">${esc(r.label)}</div>
                      <div class="rec-reason">${esc(r.reason || "")}</div>
                    </div>
                    <div class="rec-candidates">
                      ${candBtns || `<span class="chip">暂无可推荐本地模型</span>`}
                    </div>
                    <select class="sp-select" data-mp-override="${esc(r.key)}">
                      <option value="" ${!ovVal ? "selected" : ""}>自动推荐（${esc(r.model_label)}）</option>
                      ${enabledChat
                        .map(
                          (m) =>
                            `<option value="${esc(m.id)}" ${ovVal === m.id ? "selected" : ""}>指定：${esc(m.label || m.model)}${m.adapter === "cli" ? " [CLI]" : ""}</option>`
                        )
                        .join("")}
                    </select>
                  </div>`;
              })
              .join("")}
          </div>`
      )
      .join("");

    root.innerHTML = `
      <div class="panel-inner">
        <div class="panel-header">
          <div>
            <h2>动态本地模型中心 · 三层 Agent 智能推荐</h2>
            <p class="panel-sub">实时探测本机运行中的网关（Magpie / Ollama / LM Studio）与本地 CLI；未启动的反代服务不会伪造模型。上次扫描：${esc(discovery.scanned_at || "刚刚")}</p>
          </div>
          <div class="panel-actions">
            <button type="button" class="studio-btn" id="mp-refresh" ${state.poolBusy ? "disabled" : ""}>${state.poolBusy ? "扫描中…" : "↻ 刷新扫描本地模型"}</button>
            <button type="button" class="studio-btn" id="mp-add-manual">+ 手动添加模型</button>
            <button type="button" class="studio-btn primary" id="mp-apply-all" ${state.poolBusy ? "disabled" : ""}>✦ 保存并同步应用到三层</button>
            <button type="button" class="studio-btn" id="mp-close">返回工作台</button>
          </div>
        </div>

        <div class="sp-card">
          <div class="sp-card-head">
            <span class="sp-card-title">本机模型来源实时状态（${enabledChat.length} 可用对话模型 · 其中 ${cliCount} 个本地 CLI）</span>
            <div class="sp-inline-form">
              <input id="mp-custom-ep" class="sp-input" placeholder="添加自定义本地反代地址，如 http://127.0.0.1:8045/v1" />
              <button type="button" class="studio-btn btn-xs" id="mp-add-ep">添加并扫描</button>
            </div>
          </div>
          <div class="source-grid">${sourcesHtml}</div>
          ${
            state.poolEndpoints.length
              ? `<div style="display:flex; gap:6px; flex-wrap:wrap; align-items:center;">
                  <span class="panel-sub" style="margin:0;">已登记自定义网关：</span>
                  ${state.poolEndpoints
                    .map(
                      (ep, i) =>
                        `<span class="chip">${esc(ep)} <button type="button" data-mp-del-ep="${i}" style="background:none;border:0;color:var(--text-muted);cursor:pointer;">×</button></span>`
                    )
                    .join("")}
                </div>`
              : ""
          }
        </div>

        <div class="sp-card gold">
          <div class="sp-card-head">
            <span class="sp-card-title">推荐与调度策略</span>
            <div class="panel-actions">${strategyBtns}</div>
          </div>
          ${warningsHtml}
          <div class="model-list">${modelsHtml}</div>
        </div>

        <div class="sp-card">
          <div class="sp-card-head">
            <div>
              <span class="sp-card-title">各工作 Agent 本机模型与 CLI 推荐方案（覆盖 L1 策划 / L2 编排验收 / L3 执行生产）</span>
              <div class="panel-sub">点击任意推荐胶囊可立即锁定该 Agent 的专属模型，保存后同步热生效至全部三层。</div>
            </div>
            <div class="layer-filter-tabs">
              <button type="button" class="studio-btn btn-xs ${state.poolLayerFilter === "all" ? "gold-outline" : ""}" data-mp-lfilter="all">全部三层 (${allRouting.length})</button>
              <button type="button" class="studio-btn btn-xs ${state.poolLayerFilter === "deliberation" ? "gold-outline" : ""}" data-mp-lfilter="deliberation">L1 策划构思</button>
              <button type="button" class="studio-btn btn-xs ${state.poolLayerFilter === "orchestrator" ? "gold-outline" : ""}" data-mp-lfilter="orchestrator">L2 编排验收</button>
              <button type="button" class="studio-btn btn-xs ${state.poolLayerFilter === "execution" ? "gold-outline" : ""}" data-mp-lfilter="execution">L3 产出执行</button>
            </div>
          </div>
          ${recsHtml}
        </div>
      </div>`;

    $("mp-close").onclick = () => setOverlay(null);
    $("mp-refresh").onclick = async () => {
      state.poolBusy = true;
      renderModelsPanel();
      try {
        const res = await apiPost("/api/studio/model-pool/refresh", { custom_endpoints: state.poolEndpoints });
        hydratePoolState(res);
        await refreshStudioStatus();
        const cnt = (res.models || []).filter((m) => m.origin === "discovered").length;
        toast(`扫描完成：发现 ${cnt} 个本机可用模型/CLI`, "ok");
      } catch (err) {
        toast(err.message, "err");
      } finally {
        state.poolBusy = false;
        renderModelsPanel();
      }
    };

    $("mp-add-ep").onclick = async () => {
      const val = ($("mp-custom-ep")?.value || "").trim();
      if (!val) return;
      if (!state.poolEndpoints.includes(val)) state.poolEndpoints.push(val);
      $("mp-refresh").click();
    };

    root.querySelectorAll("[data-mp-del-ep]").forEach((btn) => {
      btn.onclick = () => {
        state.poolEndpoints.splice(Number(btn.dataset.mpDelEp), 1);
        $("mp-refresh").click();
      };
    });

    root.querySelectorAll("[data-mp-strategy]").forEach((btn) => {
      btn.onclick = () => {
        state.poolStrategy = btn.dataset.mpStrategy;
        renderModelsPanel();
      };
    });

    root.querySelectorAll("[data-mp-lfilter]").forEach((btn) => {
      btn.onclick = () => {
        state.poolLayerFilter = btn.dataset.mpLfilter;
        renderModelsPanel();
      };
    });

    $("mp-add-manual").onclick = () => {
      state.poolModels.unshift({
        id: `manual::${Date.now()}`,
        label: "自定义模型",
        adapter: "api",
        provider: "openai",
        runtime: "codex-cli",
        model: "",
        api_base: "",
        api_key_env: "OPENAI_API_KEY",
        vendor: "custom",
        modality: "chat",
        tags: ["fast", "creative"],
        free_priority: false,
        enabled: true,
        origin: "manual",
        source_kind: "manual",
        source_name: "手动添加",
        available: true,
        _expanded: true,
        _newKey: "",
        _testing: false,
        _testRes: null,
      });
      renderModelsPanel();
    };

    root.querySelectorAll("[data-mp-toggle]").forEach((cb) => {
      cb.onchange = () => {
        state.poolModels[Number(cb.dataset.mpToggle)].enabled = cb.checked;
        renderModelsPanel();
      };
    });

    root.querySelectorAll("[data-mp-expand]").forEach((btn) => {
      btn.onclick = () => {
        const i = Number(btn.dataset.mpExpand);
        state.poolModels[i]._expanded = !state.poolModels[i]._expanded;
        renderModelsPanel();
      };
    });

    root.querySelectorAll("[data-mp-remove]").forEach((btn) => {
      btn.onclick = () => {
        state.poolModels.splice(Number(btn.dataset.mpRemove), 1);
        renderModelsPanel();
      };
    });

    root.querySelectorAll("[data-mp-field]").forEach((el) => {
      const i = Number(el.dataset.mpIdx);
      const field = el.dataset.mpField;
      const onChange = () => {
        if (field === "adapter") {
          state.poolModels[i].adapter = el.value;
          const nextP = el.value === "cli" ? "codex-cli" : "compatible";
          state.poolModels[i].provider = nextP;
          state.poolModels[i].runtime = nextP;
          state.poolModels[i].api_key_env = defaultEnvFor(nextP);
          renderModelsPanel();
        } else if (field === "provider") {
          state.poolModels[i].provider = el.value;
          if (state.poolModels[i].adapter === "cli") state.poolModels[i].runtime = el.value;
          state.poolModels[i].api_key_env = defaultEnvFor(el.value);
          renderModelsPanel();
        } else {
          state.poolModels[i][field] = el.value;
        }
      };
      el.addEventListener(el.tagName === "SELECT" ? "change" : "input", onChange);
    });

    root.querySelectorAll("[data-mp-test]").forEach((btn) => {
      btn.onclick = async () => {
        const i = Number(btn.dataset.mpTest);
        const m = state.poolModels[i];
        m._testing = true;
        m._testRes = null;
        renderModelsPanel();
        try {
          m._testRes = await apiPost("/api/studio/model-pool/test", {
            adapter: m.adapter,
            provider: m.provider,
            runtime: m.runtime,
            model: (m.model || "").trim() || "default",
            api_base: m.api_base || "",
            api_key_env: m.api_key_env || defaultEnvFor(m.provider),
            ...(m._newKey ? { api_key: m._newKey } : {}),
          });
        } catch (err) {
          m._testRes = { ok: false, error_message: err.message };
        } finally {
          m._testing = false;
          renderModelsPanel();
        }
      };
    });

    root.querySelectorAll("[data-mp-pick-role]").forEach((btn) => {
      btn.onclick = () => {
        state.poolOverrides[btn.dataset.mpPickRole] = btn.dataset.mpPickModel;
        renderModelsPanel();
      };
    });

    root.querySelectorAll("[data-mp-override]").forEach((sel) => {
      sel.onchange = () => {
        const rk = sel.dataset.mpOverride;
        if (sel.value) state.poolOverrides[rk] = sel.value;
        else delete state.poolOverrides[rk];
      };
    });

    $("mp-apply-all").onclick = async () => {
      state.poolBusy = true;
      renderModelsPanel();
      try {
        const cleanModels = state.poolModels
          .filter((m) => (m.model || "").trim() || m.adapter === "cli")
          .map((m) => ({
            id: m.id.startsWith("manual::") ? `${m.provider}::${(m.model || m.runtime).trim()}` : m.id,
            label: (m.label || "").trim() || (m.model || m.runtime).split("/").pop() || "模型",
            adapter: m.adapter,
            provider: m.provider,
            runtime: m.runtime,
            model: (m.model || "").trim(),
            api_base: m.api_base || "",
            api_key_env: m.api_key_env || defaultEnvFor(m.provider),
            enabled: Boolean(m.enabled),
            origin: m.origin || "manual",
            source_id: m.source_id || m.provider,
            source_kind: m.source_kind || (m.adapter === "cli" ? "cli" : "manual"),
            source_name: m.source_name || "手动添加",
            cli_path: m.cli_path || "",
            ...(m._newKey ? { api_key: m._newKey } : {}),
          }));
        const hasLive = cleanModels.some((m) => m.enabled);
        const res = await apiPost("/api/studio/model-pool/apply", {
          strategy: state.poolStrategy,
          single_model_id: state.poolSingleId,
          overrides: state.poolOverrides,
          custom_endpoints: state.poolEndpoints,
          force_mock: !hasLive,
          models: cleanModels,
        });
        hydratePoolState(res);
        await refreshStudioStatus();
        const ap = res.applied || {};
        toast(
          hasLive
            ? `已同步生效到三层：L1(${ap.deliberation || 0}) · L2 QA(${ap.orchestrator || 0}) · L3(${ap.execution_mode || "api"})`
            : "当前无已启用实机模型，已切换为 Mock 仿真模式",
          "ok"
        );
      } catch (err) {
        toast(err.message, "err");
      } finally {
        state.poolBusy = false;
        renderModelsPanel();
      }
    };
  }

  /* ==========================================================================
     游戏引擎插件管理面板（热扫描、启停、默认引擎切换、一键生成外部插件脚手架）
     ========================================================================== */
  async function openPluginsPanel({ reload = false } = {}) {
    setOverlay("plugins");
    const root = $("panel-plugins");
    if (!state.pluginData || reload) {
      root.innerHTML = `<div class="panel-inner"><div class="sp-card"><p class="panel-sub">正在扫描游戏引擎插件与本机引擎工具链…</p></div></div>`;
      try {
        state.pluginData = reload
          ? await apiPost("/api/studio/engine-plugins/reload", {})
          : await apiGet("/api/studio/engine-plugins?probe=1");
        await refreshStudioStatus();
      } catch (err) {
        root.innerHTML = `<div class="panel-inner"><div class="err-banner">加载引擎插件失败：${esc(err.message)}</div></div>`;
        return;
      }
    }
    renderPluginsPanel();
  }

  function renderPluginsPanel() {
    const root = $("panel-plugins");
    const data = state.pluginData || { plugins: [], load_errors: [], plugin_dirs: [] };
    const plugins = data.plugins || [];
    const loadErrors = data.load_errors || [];

    const cardsHtml = plugins
      .map((p) => {
        const m = p.manifest || {};
        const env = p.environment || {};
        const caps = m.capabilities || {};
        const mcpRequired = m.mcp_required === true || env.mcp_required === true;
        const engineDetected = env.detected === true || Boolean(env.executable_path);
        const mcpConnected = Boolean(env.mcp_installed && env.mcp_server_running && env.mcp_editor_connected);
        const mcpSummary = !env.mcp_installed
          ? "未安装 / 未检测到（无法控制 Godot；本插件不会代替用户安装或配置 MCP）"
          : !env.mcp_server_running
            ? "已安装但 MCP 服务未运行（请在 Godot 编辑器中启用 Godot AI 插件）"
            : !env.mcp_editor_connected
              ? "MCP 服务运行中，但当前未连接 Godot 编辑器（请用已安装并启用 Godot AI 插件的项目打开 Godot）"
              : `已连接 ${Number(env.mcp_sessions || 0)} 个 Godot 编辑器会话，可通过 MCP 控制 Godot`;
        const engineHtml = mcpRequired
          ? `<div class="plugin-env-box">
              <span class="status-dot ${engineDetected ? "ok" : "warn"}"></span>
              <strong>Godot 4 引擎</strong>：${engineDetected ? `已检测到 ${esc(env.version || "")} (<code>${esc(env.executable_path)}</code>)` : "未检测到（请安装 Godot 4 或设置 GODOT_BIN）"}
            </div>
            <div class="plugin-env-box">
              <span class="status-dot ${mcpConnected ? "ok" : "warn"}"></span>
              <strong>Godot AI MCP 插件（必需）</strong>：${esc(mcpSummary)}${env.mcp_endpoint ? ` · <code>${esc(env.mcp_endpoint)}</code>` : ""}
              <div style="margin-top:4px; color:var(--text-sub); font-size:12px; line-height:1.5;">${esc(env.mcp_note || m.mcp_note || "Godot 插件必须经用户自行安装的 Godot AI MCP 插件才能控制 Godot 编辑器。")}</div>
            </div>`
          : `<div class="plugin-env-box">
              <span class="status-dot ${env.detected ? "ok" : "warn"}"></span>
              <strong>${esc(env.tool_name || m.engine_family || "引擎环境")}</strong>：
              ${env.detected ? `已检测到本机工具链 ${esc(env.version || "")} (<code>${esc(env.executable_path)}</code>)` : `未检测到本机 CLI（${esc(env.install_hint || env.notes || "仅使用代码/资产模板生成")}）`}
            </div>`;
        return `
          <article class="plugin-card ${p.is_default ? "is-default" : ""}">
            <div class="sp-card-head">
              <div>
                <div class="sp-card-title">${esc(m.name || p.plugin_id)}</div>
                <div class="panel-sub" style="font-family:var(--font-mono);">${esc(p.plugin_id)} · v${esc(m.version || "0.1.0")} · ${esc(m.author || "community")}</div>
              </div>
              <div style="display:flex; gap:6px; align-items:center;">
                ${p.is_default ? `<span class="chip gold">当前技术栈</span>` : ""}
                <span class="chip ${p.source === "builtin" ? "ok" : "cli"}">${p.source === "builtin" ? "内置参考" : "外部插件"}</span>
              </div>
            </div>
            <p style="font-size:12.5px; color:var(--text-sub); line-height:1.55;">${esc(m.description || "无描述")}</p>
            <div class="plugin-meta-line">
              <span class="chip">平台: ${esc(m.default_platform)}</span>
              <span class="chip">语言: ${esc(m.default_language)}</span>
              <span class="chip">渲染: ${esc(m.default_render)}</span>
              ${(caps.dimensions || []).map((d) => `<span class="chip">${esc(d.toUpperCase())}</span>`).join("")}
              ${caps.headless_replay ? `<span class="chip ok">支持无头回放</span>` : ""}
              ${caps.auto_build ? `<span class="chip ok">支持自动构建</span>` : ""}
              ${mcpRequired ? `<span class="chip ok">经 Godot AI MCP 控制</span><span class="chip">不代装 MCP</span>` : ""}
            </div>
            ${engineHtml}
            <div class="panel-sub" style="margin:2px 0 0;">
              状态：${p.enabled ? (p.is_default ? "已启用 · 当前自动选用的技术栈（新项目未指定引擎时直接使用它开始制作）" : "已启用 · 可在需要时点击「设为当前技术栈」切换") : "未启用 · 启用后系统会自动选用该技术栈"}
            </div>
            <div class="panel-actions" style="justify-content:flex-end;">
              ${
                !p.is_default && p.enabled
                  ? `<button type="button" class="studio-btn btn-xs gold-outline" data-ep-default="${esc(p.plugin_id)}">设为当前技术栈</button>`
                  : ""
              }
              ${
                p.plugin_id !== "web-canvas-ts"
                  ? `<button type="button" class="studio-btn btn-xs" data-ep-toggle="${esc(p.plugin_id)}" data-ep-next="${p.enabled ? "0" : "1"}">${p.enabled ? "停用插件" : "启用并选用"}</button>`
                  : ""
              }
            </div>
          </article>`;
      })
      .join("");

    const errHtml = loadErrors.length
      ? `<div class="err-banner"><strong>检测到 ${loadErrors.length} 个损坏的外部插件（已自动隔离，不影响系统运行）：</strong><br/>${loadErrors
          .map((e) => `• <code>${esc(e.folder || e.location)}</code>：${esc(e.error)}`)
          .join("<br/>")}</div>`
      : "";

    const scaffoldHtml = state.scaffoldOpen
      ? `<div class="sp-card gold">
          <div class="sp-card-head">
            <span class="sp-card-title">生成外部游戏引擎插件脚手架（写入 plugins/engines/&lt;plugin_id&gt;/）</span>
            <button type="button" class="studio-btn btn-xs" id="ep-scaffold-cancel">收起</button>
          </div>
          <div class="scaffold-grid">
            <div class="scaffold-field"><label>插件 ID（小写字母/数字/连字符）</label><input id="sc-id" class="sp-input" placeholder="例如 godot4-2d 或 unity-urp" /></div>
            <div class="scaffold-field"><label>显示名称</label><input id="sc-name" class="sp-input" placeholder="例如 Godot 4 (2D / GDScript)" /></div>
            <div class="scaffold-field"><label>引擎家族</label><input id="sc-family" class="sp-input" placeholder="godot / unity / unreal / cocos" value="godot" /></div>
            <div class="scaffold-field"><label>默认目标平台</label><input id="sc-platform" class="sp-input" value="desktop" /></div>
            <div class="scaffold-field"><label>开发语言</label><input id="sc-lang" class="sp-input" value="gdscript" /></div>
            <div class="scaffold-field"><label>渲染后端</label><input id="sc-render" class="sp-input" value="godot_2d" /></div>
          </div>
          <div class="panel-actions" style="justify-content:flex-end;">
            <button type="button" class="studio-btn primary" id="ep-scaffold-submit" ${state.pluginBusy ? "disabled" : ""}>生成插件目录并立即热加载</button>
          </div>
        </div>`
      : "";

    root.innerHTML = `
      <div class="panel-inner">
        <div class="panel-header">
          <div>
            <h2>游戏引擎插件模块（可扩展热插拔架构）</h2>
            <p class="panel-sub">引擎插件是<strong>执行层的引擎适配器</strong>。其中 Godot 插件用于让本系统控制 Godot 软件，<strong>必须经用户自行安装并启用的 Godot AI MCP 插件（addons/godot_ai）才能操作 Godot 编辑器</strong>：本平台不会代为安装、启用或配置 MCP；未安装或未连接编辑器时面板会如实显示为不可操作。其他开发者只需将具体引擎插件放入 <code>plugins/engines/&lt;plugin-id&gt;/</code>（包含 <code>plugin.yaml</code> 与 <code>plugin.py</code>），点击刷新即可接入。<strong>启用任一引擎插件后，系统会自动把它设为当前技术栈</strong>。开发文档：<code>${esc(data.sdk_doc || "docs/ENGINE_PLUGIN_SDK.md")}</code></p>
          </div>
          <div class="panel-actions">
            <button type="button" class="studio-btn" id="ep-reload" ${state.pluginBusy ? "disabled" : ""}>↻ 刷新扫描插件</button>
            <button type="button" class="studio-btn gold-outline" id="ep-toggle-scaffold">+ 生成插件脚手架</button>
            <button type="button" class="studio-btn" id="ep-close">返回工作台</button>
          </div>
        </div>

        ${errHtml}
        ${scaffoldHtml}

        <div class="sp-card">
          <div class="sp-card-head">
            <span class="sp-card-title">已注册游戏引擎插件（${plugins.length}）</span>
            <span class="panel-sub" style="margin:0;">扫描目录：<code>${esc((data.plugin_dirs || []).join(" ; "))}</code></span>
          </div>
          <div class="plugin-grid">${cardsHtml}</div>
        </div>
      </div>`;

    $("ep-close").onclick = () => setOverlay(null);
    $("ep-toggle-scaffold").onclick = () => {
      state.scaffoldOpen = !state.scaffoldOpen;
      renderPluginsPanel();
    };
    const cancelBtn = $("ep-scaffold-cancel");
    if (cancelBtn) {
      cancelBtn.onclick = () => {
        state.scaffoldOpen = false;
        renderPluginsPanel();
      };
    }

    const notifyFramesPluginsChanged = () => {
      postToFrame("frame-orchestrator", { type: "studio:plugins-updated" });
      postToFrame("frame-deliberation", { type: "studio:plugins-updated" });
    };

    $("ep-reload").onclick = async () => {
      state.pluginBusy = true;
      renderPluginsPanel();
      try {
        state.pluginData = await apiPost("/api/studio/engine-plugins/reload", {});
        await refreshStudioStatus();
        notifyFramesPluginsChanged();
        toast(`插件扫描完成：当前共 ${(state.pluginData.plugins || []).length} 个引擎插件`, "ok");
      } catch (err) {
        toast(err.message, "err");
      } finally {
        state.pluginBusy = false;
        renderPluginsPanel();
      }
    };

    const submitSc = $("ep-scaffold-submit");
    if (submitSc) {
      submitSc.onclick = async () => {
        const pid = ($("sc-id")?.value || "").trim();
        if (!pid) {
          toast("请先填写插件 ID（如 godot4-2d）", "err");
          return;
        }
        state.pluginBusy = true;
        renderPluginsPanel();
        try {
          const res = await apiPost("/api/studio/engine-plugins/scaffold", {
            plugin_id: pid,
            name: ($("sc-name")?.value || "").trim(),
            engine_family: ($("sc-family")?.value || "custom").trim(),
            default_platform: ($("sc-platform")?.value || "desktop").trim(),
            default_language: ($("sc-lang")?.value || "gdscript").trim(),
            default_render: ($("sc-render")?.value || "2d").trim(),
          });
          state.pluginData = res.snapshot;
          state.scaffoldOpen = false;
          await refreshStudioStatus();
          notifyFramesPluginsChanged();
          toast(`已生成并热加载插件 ${res.plugin_id}`, "ok");
        } catch (err) {
          toast(err.message, "err");
        } finally {
          state.pluginBusy = false;
          renderPluginsPanel();
        }
      };
    }

    root.querySelectorAll("[data-ep-default]").forEach((btn) => {
      btn.onclick = async () => {
        try {
          state.pluginData = await apiPost("/api/studio/engine-plugins/configure", {
            action: "set_default",
            plugin_id: btn.dataset.epDefault,
          });
          await refreshStudioStatus();
          notifyFramesPluginsChanged();
          toast(`已将 ${btn.dataset.epDefault} 设为当前游戏技术栈`, "ok");
          renderPluginsPanel();
        } catch (err) {
          toast(err.message, "err");
        }
      };
    });

    root.querySelectorAll("[data-ep-toggle]").forEach((btn) => {
      btn.onclick = async () => {
        try {
          const enabling = btn.dataset.epNext === "1";
          state.pluginData = await apiPost("/api/studio/engine-plugins/configure", {
            action: "set_enabled",
            plugin_id: btn.dataset.epToggle,
            enabled: enabling,
          });
          await refreshStudioStatus();
          notifyFramesPluginsChanged();
          toast(enabling ? `已启用并自动选用 ${btn.dataset.epToggle} 技术栈，新项目将直接用它开始制作` : `已停用 ${btn.dataset.epToggle}`, "ok");
          renderPluginsPanel();
        } catch (err) {
          toast(err.message, "err");
        }
      };
    });
  }

  function bindEvents() {
    $("btn-layer-delib").addEventListener("click", () => switchLayer("deliberation"));
    $("btn-layer-orch").addEventListener("click", () => switchLayer("orchestrator"));
    $("btn-layer-exec").addEventListener("click", () => switchLayer("execution"));

    $("btn-bridge-push").addEventListener("click", async () => {
      const btn = $("btn-bridge-push");
      const pid = btn.dataset.pushProject;
      if (!pid) {
        switchLayer(state.activeLayer === "deliberation" ? "orchestrator" : "deliberation");
        return;
      }
      await pushProjectToOrchestrator(pid, btn.dataset.pushDir || "", { autoStart: true });
    });

    $("btn-links-toggle").addEventListener("click", (e) => {
      e.stopPropagation();
      setLinksOpen(!state.linksOpen);
    });
    $("btn-links-refresh").addEventListener("click", () => refreshStudioStatus());

    $("btn-studio-models").addEventListener("click", () => {
      if (state.activeOverlay === "models") {
        setOverlay(null);
      } else {
        openModelsPanel({ refresh: false });
      }
    });

    $("btn-studio-plugins").addEventListener("click", () => {
      if (state.activeOverlay === "plugins") {
        setOverlay(null);
      } else {
        openPluginsPanel({ reload: false });
      }
    });

    document.addEventListener("click", (e) => {
      if (!state.linksOpen) return;
      const wrap = document.querySelector(".links-wrap");
      if (wrap && !wrap.contains(e.target)) setLinksOpen(false);
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        if (state.linksOpen) setLinksOpen(false);
        else if (state.activeOverlay) setOverlay(null);
      }
    });

    $("frame-deliberation").addEventListener("load", () => {
      postToFrame("frame-deliberation", { type: "studio:request-state" });
    });
    $("frame-orchestrator").addEventListener("load", () => {
      postToFrame("frame-orchestrator", { type: "studio:request-state" });
    });

    window.addEventListener("message", async (ev) => {
      if (ev.origin !== window.location.origin) return;
      const msg = ev.data || {};
      if (msg.type === "studio:l1-state") {
        state.l1 = msg;
        await refreshStudioStatus();
      } else if (msg.type === "studio:l2-state") {
        state.l2 = msg;
        await refreshStudioStatus();
      } else if (msg.type === "studio:l3-state") {
        state.l3 = msg;
        renderHeader();
      } else if (msg.type === "studio:pushed-to-orchestrator") {
        await refreshStudioStatus();
        switchLayer("orchestrator", { projectId: msg.project_id });
        const disp = (msg.dispatched_groups || []).length ? ` · 已派发 ${msg.dispatched_groups.join("、")}` : "";
        toast(
          msg.auto_started
            ? `已送入制作并启动编排（${msg.spec_version}${disp}）`
            : `已送入制作排程（${msg.spec_version}）`,
          "ok"
        );
      } else if (msg.type === "studio:cr-to-deliberation") {
        await refreshStudioStatus();
        switchLayer("deliberation");
        postToFrame("frame-deliberation", {
          type: "studio:open-delta-rfc",
          project_id: msg.project_id,
          submitted: Boolean(msg.submitted),
          prefill: msg.prefill_rfc || null,
        });
        toast(
          msg.submitted ? "修改需求已同步回策划方案，请确认新版定稿" : "修改需求已转入策划构思页",
          "ok"
        );
      } else if (msg.type === "studio:switch-layer") {
        switchLayer(msg.layer, { projectId: msg.project_id || null });
      } else if (msg.type === "studio:open-models") {
        openModelsPanel({ refresh: false });
      } else if (msg.type === "studio:open-plugins") {
        openPluginsPanel({ reload: false });
      }
    });
  }

  function boot() {
    bindEvents();
    const initLayer = new URLSearchParams(window.location.hash.slice(1)).get("layer") || "deliberation";
    switchLayer(initLayer, { silentHash: true });
    refreshStudioStatus();
    setInterval(refreshStudioStatus, 10000);
  }

  boot();
})();
