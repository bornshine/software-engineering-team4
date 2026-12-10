(() => {
  const $ = (id) => document.getElementById(id);

  const STAGE_SHORT = {
    STEP0_BOUNDARY: "Step 0 定界",
    STEP1_CARD_PICK: "Step 1 抽卡",
    STEP2_SKELETON_REVIEW: "Step 2 评审",
    STEP3_FILLED: "Step 3 展开",
    STEP4_AUDITED: "Step 4 体检",
    STEP5_AWAITING_SIGNOFF: "Step 5 待定稿",
    FROZEN: "已定稿",
  };

  const SYNC_LABEL = {
    ALIGNED: "双层已对齐",
    READY_TO_PUSH: "待送入第二层",
    UPGRADE_AVAILABLE: "新版待升版推送",
    L1_IN_PROGRESS: "讨论层进行中",
    L2_ONLY: "仅第二层（夹具）",
  };

  const state = {
    activeLayer: "deliberation",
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

  function switchLayer(layer, { projectId = null, silentHash = false } = {}) {
    const target = ["orchestrator", "execution"].includes(layer) ? layer : "deliberation";
    state.activeLayer = target;

    $("btn-layer-delib").classList.toggle("active", target === "deliberation");
    $("btn-layer-orch").classList.toggle("active", target === "orchestrator");
    $("btn-layer-exec").classList.toggle("active", target === "execution");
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
      $("studio-mode-pill").textContent = status.mode === "mock" ? "MOCK 仿真" : "API+CLI";
      $("links-count-pill").textContent = String((status.links || []).length);
    }

    // Layer 1 badge
    const l1 = state.l1;
    if (l1 && l1.project_id) {
      const stText = STAGE_SHORT[l1.stage] || l1.stage || "";
      $("l1-status-badge").textContent = `${l1.spec_version || ""} · ${stText}`;
    } else if (status?.deliberation?.count > 0) {
      const first = status.deliberation.projects[0];
      $("l1-status-badge").textContent = `${first.spec_version} · ${STAGE_SHORT[first.stage] || first.stage}`;
    } else {
      $("l1-status-badge").textContent = "空桌待开局";
    }

    // Layer 2 badge
    const l2 = state.l2;
    if (l2 && l2.project_id) {
      const gateStr = l2.pending_gates > 0 ? ` · ${l2.pending_gates} 门禁` : "";
      $("l2-status-badge").textContent = `${l2.spec_version || ""} · ${l2.progress_cp ?? 0}%${gateStr}`;
    } else if (status?.orchestrator?.count > 0) {
      const first = status.orchestrator.projects[0];
      $("l2-status-badge").textContent = `${first.spec_version || ""} · ${first.project_state || ""}`;
    } else {
      $("l2-status-badge").textContent = "待载入交接包";
    }

    // Center Bridge Connector
    const btn = $("btn-bridge-push");
    const txt = $("bridge-arrow-text");
    const candidate = getActivePushCandidate();
    btn.classList.remove("ready", "aligned");

    if (candidate) {
      btn.classList.add("ready");
      const actionText = candidate.sync_status === "UPGRADE_AVAILABLE" ? "升版推送 ➔" : "送入编排 ➔";
      txt.textContent = actionText;
      btn.title = `一键将 ${candidate.project_id} (${candidate.l1_version}) 推送至第二层编排器`;
      btn.dataset.pushProject = candidate.project_id;
      btn.dataset.pushDir = candidate.l1_frozen_dir || "";
    } else {
      delete btn.dataset.pushProject;
      delete btn.dataset.pushDir;
      const curPid = state.l1?.project_id || state.l2?.project_id;
      const aligned = (status?.links || []).find((x) => x.project_id === curPid && x.sync_status === "ALIGNED");
      if (aligned) {
        btn.classList.add("aligned");
        txt.textContent = `⇄ ${aligned.l1_version} 已对齐`;
        btn.title = `${aligned.project_id} 第一层与第二层版本一致`;
      } else {
        txt.textContent = "──→";
        btn.title = "第一层完成 Step 5 定稿后，可在此一键送入第二层编排";
      }
    }
  }

  function renderLinksPopover() {
    const listEl = $("links-list");
    const links = state.studioStatus?.links || [];
    if (!links.length) {
      listEl.innerHTML = `<div style="color:var(--text-muted); padding:12px 0; text-align:center;">暂无项目记录，请在第一层开始策划或在第二层加载夹具。</div>`;
      return;
    }

    listEl.innerHTML = links
      .map((item) => {
        const l1Text = item.l1_stage
          ? `L1: ${item.l1_version} (${STAGE_SHORT[item.l1_stage] || item.l1_stage})`
          : "L1: 未创建";
        const l2Text = item.l2_state
          ? `L2: ${item.l2_version} (${item.l2_state} · ${item.l2_progress_cp}%)`
          : "L2: 未载入";
        const canPush = item.l1_has_frozen_bundle && item.l1_frozen_dir;
        const pushLabel = item.l2_state
          ? item.l1_version !== item.l2_version
            ? "升版推送至第二层 →"
            : "重新同步至第二层"
          : "送入第二层编排 →";
        return `
          <div class="link-row">
            <div class="link-row-top">
              <div>
                <span class="link-title">${esc(item.project_name)}</span>
                <span class="link-id">${esc(item.project_id)}</span>
              </div>
              <span class="sync-tag ${esc(item.sync_status)}">${esc(SYNC_LABEL[item.sync_status] || item.sync_status)}</span>
            </div>
            <div class="link-meta">
              <span>${esc(l1Text)}</span>
              <span>${esc(l2Text)}</span>
            </div>
            <div class="link-actions">
              ${item.l1_stage ? `<button class="studio-btn btn-xs" data-open-l1="${esc(item.project_id)}">打开第一层</button>` : ""}
              ${canPush ? `<button class="studio-btn btn-xs gold-outline" data-push-l2="${esc(item.project_id)}" data-push-dir="${esc(item.l1_frozen_dir)}">${pushLabel}</button>` : ""}
              ${item.l2_state ? `<button class="studio-btn btn-xs" data-open-l2="${esc(item.project_id)}">打开第二层</button>` : ""}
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
      toast(`已推送至第二层编排：${res.project_id} ${res.spec_version} (${res.load_mode})`, "ok");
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
        // 没有待推送包时，若在 L1 则切到 L2，反之切到 L1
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

    $("btn-studio-models").addEventListener("click", () => {
      const layer = state.activeLayer;
      switchLayer("deliberation");
      postToFrame("frame-deliberation", { type: "studio:open-models", layer,
        project_id: (layer === "execution" ? state.l3?.project_id : null) || state.l2?.project_id });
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
      } else if (msg.type === "studio:pushed-to-orchestrator") {
        await refreshStudioStatus();
        switchLayer("orchestrator", { projectId: msg.project_id });
        toast(`已送入第二层编排：${msg.project_id} ${msg.spec_version} (${msg.load_mode})`, "ok");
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
            ? `变更单 ${msg.change_request?.request_id || ""} 已回流第一层，请确认新版本定稿`
            : `变更单 ${msg.change_request?.request_id || ""} 已转入第一层讨论台`,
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
