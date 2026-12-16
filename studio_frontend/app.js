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

  const state = {
    activeLayer: "deliberation",
    layerBeforeModels: "deliberation",
    modelsOpen: false,
    l1: null,
    l2: null,
    l3: null,
    studioStatus: null,
    linksOpen: false,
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

  function switchLayer(layer, { projectId = null, silentHash = false, keepModels = false } = {}) {
    const target = ["orchestrator", "execution"].includes(layer) ? layer : "deliberation";
    if (!keepModels && state.modelsOpen) {
      state.modelsOpen = false;
      postToFrame("frame-deliberation", { type: "studio:close-models" });
    }
    state.activeLayer = target;

    $("btn-layer-delib").classList.toggle("active", target === "deliberation" && !state.modelsOpen);
    $("btn-layer-orch").classList.toggle("active", target === "orchestrator" && !state.modelsOpen);
    $("btn-layer-exec").classList.toggle("active", target === "execution" && !state.modelsOpen);
    $("btn-studio-models").classList.toggle("gold-outline", state.modelsOpen);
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
      const pid = projectId || state.l2?.project_id;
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
    }

    const l1 = state.l1;
    if (l1 && l1.project_id) {
      $("l1-status-badge").textContent = STAGE_SHORT[l1.stage] || "进行中";
    } else if (status?.deliberation?.count > 0) {
      const first = status.deliberation.projects[0];
      $("l1-status-badge").textContent = STAGE_SHORT[first.stage] || "进行中";
    } else {
      $("l1-status-badge").textContent = "新建项目";
    }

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

    const btn = $("btn-bridge-push");
    const txt = $("bridge-arrow-text");
    const candidate = getActivePushCandidate();
    btn.classList.remove("ready", "aligned");

    if (candidate) {
      btn.classList.add("ready");
      txt.textContent = candidate.sync_status === "UPGRADE_AVAILABLE" ? "同步新版 →" : "送入制作 →";
      btn.title = `将「${candidate.project_name || candidate.project_id}」送入制作排程`;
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
        const l1Text = item.l1_stage
          ? `策划：${STAGE_SHORT[item.l1_stage] || "进行中"}`
          : "策划：—";
        const l2Text = item.l2_state
          ? `制作：${PROD_STATE_ZH[item.l2_state] || "进行中"} (${item.l2_progress_cp}%)`
          : "制作：未开始";
        const canPush = item.l1_has_frozen_bundle && item.l1_frozen_dir;
        const pushLabel = item.l2_state
          ? item.l1_version !== item.l2_version
            ? "同步新版 →"
            : "重新同步"
          : "送入制作 →";
        return `
          <div class="link-row">
            <div class="link-row-top">
              <div>
                <span class="link-title">${esc(item.project_name)}</span>
              </div>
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
          </div>
        `;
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
        await pushProjectToOrchestrator(btn.dataset.pushL2, btn.dataset.pushDir);
      };
    });
  }

  function setLinksOpen(open) {
    state.linksOpen = Boolean(open);
    $("links-popover").classList.toggle("hidden", !state.linksOpen);
    $("btn-links-toggle").setAttribute("aria-expanded", String(state.linksOpen));
    if (state.linksOpen) {
      refreshStudioStatus();
    }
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

  async function pushProjectToOrchestrator(projectId, handoffDir) {
    try {
      const res = await apiPost("/api/studio/handoff-to-orchestrator", {
        project_id: projectId,
        handoff_dir: handoffDir || "",
      });
      setLinksOpen(false);
      await refreshStudioStatus();
      switchLayer("orchestrator", { projectId: res.project_id });
      toast(`已送入制作排程（${res.spec_version}）`, "ok");
    } catch (err) {
      toast(err.message, "err");
    }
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
      await pushProjectToOrchestrator(pid, btn.dataset.pushDir || "");
    });

    $("btn-links-toggle").addEventListener("click", (e) => {
      e.stopPropagation();
      setLinksOpen(!state.linksOpen);
    });
    $("btn-links-refresh").addEventListener("click", () => refreshStudioStatus());

    // 统一模型设置：不再区分三层再分配，点击直达极简 5 档模型设置页；再次点击返回原工作页
    $("btn-studio-models").addEventListener("click", () => {
      if (state.modelsOpen) {
        switchLayer(state.layerBeforeModels || "deliberation");
        return;
      }
      state.layerBeforeModels = state.activeLayer;
      state.modelsOpen = true;
      switchLayer("deliberation", { keepModels: true });
      postToFrame("frame-deliberation", { type: "studio:open-models", layer: "library" });
    });

    document.addEventListener("click", (e) => {
      if (!state.linksOpen) return;
      const wrap = document.querySelector(".links-wrap");
      if (wrap && !wrap.contains(e.target)) setLinksOpen(false);
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && state.linksOpen) setLinksOpen(false);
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
      } else if (msg.type === "studio:close-models-done") {
        if (state.modelsOpen) {
          switchLayer(state.layerBeforeModels || "deliberation");
        }
      } else if (msg.type === "studio:pushed-to-orchestrator") {
        await refreshStudioStatus();
        switchLayer("orchestrator", { projectId: msg.project_id });
        toast(`已送入制作排程（${msg.spec_version}）`, "ok");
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
          msg.submitted
            ? `修改需求已同步回策划方案，请确认新版定稿`
            : `修改需求已转入策划构思页`,
          "ok"
        );
      } else if (msg.type === "studio:switch-layer") {
        switchLayer(msg.layer, { projectId: msg.project_id || null });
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
