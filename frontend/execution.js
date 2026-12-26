const executionBoard = (() => {
  const board = document.getElementById("execution-board");
  const status = document.getElementById("execution-status");
  const labels = {
    QUEUED: "待开始", EXECUTING: "制作中", SUBMITTED: "已提交", SCREENING: "审核中",
    SCREEN_REJECTED: "待修正", PENDING_GOD: "待你审核", APPROVED: "已通过", REJECTED_BY_GOD: "已退回",
    BLOCKED: "等待前置", FROZEN: "已暂停", WAITING_DISPOSITION: "待处理", ABANDONED: "已放弃",
    READY: "可开始", DISPATCHED: "执行中", OWNERSHIP_BLOCKED: "已由排程接管", WAITING_AUTHORIZATION: "等待编排授权",
    DELIVERED: "已提交总合流器", TECH_ACCEPTED: "总合流验证通过", TECH_REJECTED: "总合流退回", MILESTONE_ACTIVE: "已合入总工程",
    tech: "基础工程", system: "程序系统", narrative: "剧情叙事", art: "2D 美术", audio: "音频声景",
  };
  const DISC_SUIT = { tech: "★", system: "⬡", narrative: "✦", art: "◈", audio: "♪" };
  const actionLabels = {
    dispatch: "开始本组制作", autorunreview: "▸ 运行生产（画面/音频停在人工检验）", autorun: "✦ 自动通过并提交总合流器",
    autorun_chain: "⛓ 链式自动推进（跨组）", claim: "认领制作", submit: "生成并提交", approve: "✓ 批准通过", reject: "✕ 退回修改",
    revoke: "撤销批准", candidate: "打包待交付", deliver: "提交总合流器",
    receive: "提交总合流器", activate: "确认合入总工程",
    declare_complete: "宣布全部交完", run_qa_final: "运行终检",
    accept_total: "总验收通过", reject_total: "总验收打回",
    set_expected_groups: "保存总任务清单",
    rejectpackage: "退回任务包", rejectmilestone: "退回重验", resolve: "确认处理",
    retryround: "开启新一轮", abandongroup: "放弃本组",
    rebind_baseline: "确认重绑基线", reset_autorun_retries: "重置自动重试计数",
    restore_version: "回退历史版本", criteria_change_request: "提交验收标准变更 (CCR)",
    dead_letters: "检查死信箱", replay_dead_letter: "重放死信",
    replan: "保存依赖调整", sync: "同步通道",
  };
  /* 总合流器（snapshot.integration，契约 se_contracts/integration.py） */
  const TOTAL_STATE_LABELS = {
    COLLECTING: "收集小任务包", QA_FINAL_RUNNING: "终检中",
    AWAITING_TOTAL_ACCEPTANCE: "待总验收", RELEASED: "已发布", REWORK: "返工中",
  };
  const TOTAL_PACKAGE_LABELS = {
    QUEUED: "排队", VERIFYING: "合流验证中", MERGED: "已合入", REJECTED: "已退回",
    SUSPENDED_REQ_DEFECT: "需求缺陷挂起", SUPERSEDED: "已被改版替代", DIRTY: "待复验",
  };
  const TOTAL_COUNT_KEYS = [
    ["queued", "QUEUED"], ["verifying", "VERIFYING"], ["merged", "MERGED"],
    ["rejected", "REJECTED"], ["suspended_req_defect", "SUSPENDED_REQ_DEFECT"],
    ["superseded", "SUPERSEDED"], ["dirty", "DIRTY"],
  ];
  /* 总工程级 command：不带 group/revision，body 只带冻结字段（+spec_version/command_id 通道字段） */
  const TOTAL_ACTIONS = ["declare_complete", "run_qa_final", "accept_total", "reject_total", "set_expected_groups"];
  let visible = false;
  let selection;
  let snapshot;
  let aiRoster = null;
  let aiSettingsMeta = null;
  let deadLettersList = null;
  let recentEvents = [];
  let stream;
  let selectedGroupId;
  let live = false;
  let busy = false;
  let notice = "";
  let error = "";
  let lastCommand;
  let leaseTimer;
  let capacityTimer;
  const drafts = new Map();
  let discipline = "";
  let query = "";
  let pendingOnly = false;
  let producedOnly = false;
  let autorunMaxWorkers = 2;
  let autorunResetRetries = false;
  let chainMaxGroups = 4;
  let chainMaxDurationSec = 1800;
  let chainApprovePending = false;

  const selected = (project, version) => project
    ? { project, version: version || null, url: `/api/projects/${encodeURIComponent(project)}/execution` }
    : null;

  const activeGroup = () => snapshot?.groups[selectedGroupId];

  function artifactFileUrl(groupId, taskId, relPath, version) {
    if (!selection) return "";
    const qs = new URLSearchParams({
      group_id: groupId,
      task_id: taskId,
      path: relPath,
    });
    if (version != null) qs.set("version", String(version));
    return `${withApiBase(selection.url)}/artifact-file?${qs.toString()}`;
  }

  function formatBytes(n) {
    const num = Number(n || 0);
    if (num < 1024) return `${num} B`;
    if (num < 1024 * 1024) return `${(num / 1024).toFixed(1)} KB`;
    return `${(num / (1024 * 1024)).toFixed(2)} MB`;
  }

  function classifyFile(file) {
    if (file.kind) return file.kind;
    const low = String(file.path || "").toLowerCase();
    if (/\.(svg|png|jpg|jpeg|webp|gif)$/.test(low)) return "image";
    if (/\.(wav|mp3|ogg|flac|m4a)$/.test(low)) return "audio";
    if (/\.(html|htm)$/.test(low)) return "html";
    if (/\.(ts|tsx|js|jsx|py|cs|cpp|gd|css|json|yaml|yml)$/.test(low)) return "code";
    return "text";
  }

  function close() {
    visible = false;
    stream?.close();
    stream = null;
    clearTimeout(leaseTimer);
    clearInterval(capacityTimer);
    capacityTimer = null;
  }

  function open(project, version) {
    visible = true;
    if (!capacityTimer) capacityTimer = setInterval(() => void refresh(), 5000);
    sync(project, version);
  }

  function sync(project, version) {
    if (!visible) return;
    const next = selected(project, version);
    if (next && selection?.project === project && (!version || selection.version === version)) {
      if (!stream) connect();
      void refresh();
      return;
    }
    stream?.close();
    stream = null;
    selection = next;
    snapshot = null;
    aiRoster = null;
    aiSettingsMeta = null;
    deadLettersList = null;
    recentEvents = [];
    selectedGroupId = null;
    live = busy = false;
    error = notice = "";
    lastCommand = null;
    drafts.clear();
    discipline = query = "";
    pendingOnly = false;
    producedOnly = false;
    render();
    if (selection) void refresh(true);
  }

  function connect() {
    if (!snapshot || stream || !selection) return;
    const current = selection;
    const connection = new EventSource(`${withApiBase(current.url)}/events/stream?since_seq=${snapshot.last_event_seq}`);
    stream = connection;
    connection.onopen = () => {
      if (stream !== connection) return;
      live = true;
      status.textContent = notice || "";
    };
    connection.onerror = () => {
      if (stream !== connection) return;
      live = false;
      void refresh();
    };
    connection.addEventListener("execution", (event) => {
      if (selection === current && Number(event.lastEventId) > (snapshot?.last_event_seq ?? 0)) void refresh(true);
    });
  }

  async function refreshAux(current) {
    try {
      const [aiData, evData] = await Promise.all([
        apiGet(`${current.url}/ai-settings`).catch(() => null),
        apiGet(`${current.url}/events?since_seq=0`).catch(() => null),
      ]);
      if (current !== selection) return;
      if (aiData?.roster) {
        aiRoster = aiData.roster;
        aiSettingsMeta = aiData;
      }
      if (Array.isArray(evData?.events)) recentEvents = evData.events.slice(-24).reverse();
    } catch {
      /* ignore aux errors */
    }
  }

  async function refresh(force = false) {
    const current = selection;
    if (!current) return;
    try {
      const data = await apiGet(current.url);
      if (current !== selection || !visible || (current.version && data.spec_version !== current.version)) return;
      if (!current.version && data.spec_version) current.version = data.spec_version;
      if (snapshot && data.last_event_seq < snapshot.last_event_seq) return;
      const clearedTransientError = Boolean(
        error && /ERR_EXEC_UNAVAILABLE|ERR_EXEC_TIMEOUT|Failed to fetch|NetworkError|不可达|响应超时/.test(error)
      );
      if (clearedTransientError) error = "";
      const changed = force || clearedTransientError || !snapshot || data.last_event_seq > snapshot.last_event_seq
          || data.mutable !== snapshot.mutable || data.can_dispatch !== snapshot.can_dispatch
          || data.dispatch_blocker !== snapshot.dispatch_blocker
          || data.worker_mode !== snapshot.worker_mode
          || Boolean(data.paused) !== Boolean(snapshot.paused)
          || Boolean(data.authorization_revoked) !== Boolean(snapshot.authorization_revoked)
          || JSON.stringify(data.remote || null) !== JSON.stringify(snapshot.remote || null)
          || data.plan.graph_sha256 !== snapshot.plan.graph_sha256
          || data.plan.error !== snapshot.plan.error
          || JSON.stringify(data.capacity.slots) !== JSON.stringify(snapshot.capacity.slots)
          || data.capacity.pending_review.count !== snapshot.capacity.pending_review.count
          || JSON.stringify(data.capacity.budget) !== JSON.stringify(snapshot.capacity.budget)
          || JSON.stringify(data.plan.groups) !== JSON.stringify(snapshot.plan.groups)
          || JSON.stringify(data.integration || null) !== JSON.stringify(snapshot.integration || null);
      if (changed) {
        snapshot = data;
        await refreshAux(current);
        render();
        emitL3Summary();
      }
      connect();
    } catch (err) {
      if (current !== selection) return;
      error = err.message;
      render();
    }
  }

  function emitL3Summary() {
    if (!snapshot || typeof notifyStudio !== "function") return;
    let total = 0;
    let approved = 0;
    let pending = 0;
    for (const entry of snapshot.plan.groups || []) {
      total += entry.expected_items || 0;
      const g = snapshot.groups?.[entry.group_id];
      for (const row of g?.progress || []) {
        approved += row.approved || 0;
        pending += row.pending || 0;
      }
    }
    notifyStudio("studio:l3-state", {
      project_id: selection?.project || null,
      project_name: snapshot.project_name || selection?.project || null,
      spec_version: snapshot.spec_version,
      worker_mode: snapshot.worker_mode,
      approved,
      total,
      pending,
      groups_count: Object.keys(snapshot.groups || {}).length,
    });
    const verEl = document.getElementById("hdr-spec-version");
    if (verEl && snapshot.spec_version && typeof EXECUTION_ENTRY !== "undefined" && EXECUTION_ENTRY) {
      verEl.textContent = snapshot.spec_version;
    }
  }

  function isGroupDirty(groupId) {
    const pkgs = snapshot?.integration?.packages;
    if (Array.isArray(pkgs) && pkgs.length) {
      return pkgs.some((p) => p && p.group_id === groupId && p.status === "DIRTY");
    }
    const g = snapshot?.groups?.[groupId];
    return Boolean(Number(snapshot?.integration?.counts?.dirty || 0) > 0 && g?.delivery?.status === "MILESTONE_ACTIVE");
  }

  const ALWAYS_ALLOWED_ACTIONS = new Set([
    "dispatch", "sync", "autorun", "autorunreview", "autorun_chain",
    "dead_letters", "replay_dead_letter", "rebind_baseline",
    ...TOTAL_ACTIONS,
  ]);

  const btn = (action, task = "", muted = false, forceEnable = false) => {
    const grp = activeGroup();
    const allowDirtyReceive = action === "receive" && (forceEnable || (grp && isGroupDirty(grp.group_id)));
    const allowActivatePending = action === "activate" && grp?.delivery?.status === "TECH_ACCEPTED";
    const disabled = busy || (!forceEnable && !ALWAYS_ALLOWED_ACTIONS.has(action) && !allowDirtyReceive && !allowActivatePending && !grp?.mutable);
    return `<button type="button" class="${muted ? "quiet-btn btn-xs" : "primary-btn btn-xs"}" data-exec-action="${action}" data-task="${esc(task)}"
       ${disabled ? "disabled" : ""}>${actionLabels[action] || action}</button>`;
  };

  function computeTotals() {
    const totals = { total: 0, approved: 0, missing: 0, pending: 0, executing: 0, authorized: 0, active: 0 };
    for (const entry of snapshot.plan.groups || []) {
      const group = snapshot.groups?.[entry.group_id];
      totals.total += entry.expected_items || 0;
      if (group) totals.authorized++;
      if (entry.status === "MILESTONE_ACTIVE") totals.active++;
      if (!group) totals.missing += entry.expected_items || 0;
      for (const row of group?.progress || []) {
        totals.approved += row.approved || 0;
        totals.missing += row.missing || 0;
        totals.pending += row.pending || 0;
        totals.executing += row.executing || 0;
      }
    }
    totals.pct = totals.total ? Math.round((totals.approved / totals.total) * 100) : 0;
    return totals;
  }

  /* 1. 顶部 4 格可视化 KPI（与第二层制作排程 1:1 对齐） */
  function renderKpiStrip(totals) {
    const cap = snapshot.capacity || {};
    const slots = cap.slots || {};
    const totalSlot = slots.total || { used: 0, limit: 10 };
    const slotPct = totalSlot.limit ? Math.round((totalSlot.used / totalSlot.limit) * 100) : 0;
    const budget = cap.budget || { cost_used: 0, cost_cap: 50, calls_used: 0, calls_cap: 2000 };
    const costPct = budget.cost_cap ? Math.min(100, Math.round((budget.cost_used / budget.cost_cap) * 100)) : 0;
    const hasRunnable = Object.values(snapshot.groups || {}).some((g) => g.mutable && !g.delivery);
    const waitingAuth = (snapshot.plan.groups || []).every((e) => !snapshot.groups?.[e.group_id]);

    return `
      <section class="exec-kpi-strip" aria-label="执行层实时指标">
        <div class="kpi-card game-card gold-card">
          <div class="kpi-head">
            <span>执行产出进度</span>
            <strong class="num">${totals.pct}%</strong>
          </div>
          <div class="track"><div class="fill fill-gold" style="width:${totals.pct}%"></div></div>
          <div class="kpi-sub num">已通过 ${totals.approved} / ${totals.total} 项 · 制作中 ${totals.executing} · 待审核 ${totals.pending}</div>
        </div>

        <div class="kpi-card game-card">
          <div class="kpi-head">
            <span>并发工位负载</span>
            <strong class="num">${totalSlot.used} / ${totalSlot.limit}</strong>
          </div>
          <div class="track"><div class="fill fill-steel" style="width:${slotPct}%"></div></div>
          <div class="kpi-sub num">技术 ${slots.tech?.used ?? 0}/${slots.tech?.limit ?? 2} · 程序 ${slots.system?.used ?? 0}/${slots.system?.limit ?? 4} · 叙事 ${slots.narrative?.used ?? 0}/${slots.narrative?.limit ?? 3} · 美术 ${slots.art?.used ?? 0}/${slots.art?.limit ?? 3} · 音频 ${slots.audio?.used ?? 0}/${slots.audio?.limit ?? 2}</div>
        </div>

        <div class="kpi-card game-card">
          <div class="kpi-head">
            <span>执行预算与调用</span>
            <strong class="num">$${Number(budget.cost_used || 0).toFixed(2)}</strong>
          </div>
          <div class="track"><div class="fill fill-ok" style="width:${costPct}%"></div></div>
          <div class="kpi-sub num">已调用 ${budget.calls_used || 0} / ${budget.calls_cap || 2000} 次 · 上限 $${Number(budget.cost_cap || 50).toFixed(0)}</div>
        </div>

        <div class="kpi-card game-card">
          <div class="kpi-head">
            <span>执行控制台 · ${snapshot.worker_mode === "api" ? "实机 AI" : snapshot.worker_mode === "cli" ? "本地 CLI" : "Mock 仿真"}</span>
            <strong class="num">${totals.authorized} / ${(snapshot.plan.groups || []).length} 组</strong>
          </div>
          <div class="kpi-gate-actions">
            ${hasRunnable ? `${btn("autorunreview", "")}${btn("autorun", "", true)}${btn("autorun_chain", "", true)}` : ""}
            ${waitingAuth ? `<button type="button" class="primary-btn btn-xs" data-exec-action="g1">← 去第二层确认并派单</button>` : ""}
            ${snapshot.remote_role === "execution" ? btn("sync", "", true) : ""}
            ${EXECUTION_ENTRY && !IN_STUDIO ? `<button type="button" class="quiet-btn btn-xs" data-exec-action="loadhandoff">+ 加载交接包</button>` : ""}
            <button type="button" class="quiet-btn btn-xs" data-exec-action="refresh">↻ 刷新</button>
            <a class="quiet-btn btn-xs" href="/screen/" target="_blank" rel="noopener">进度大屏 ↗</a>
          </div>
        </div>
      </section>
      ${snapshot.paused ? `<div class="exec-banner-warn" role="status">⏸ 编排层已暂停当前项目执行（paused=true），恢复前新任务生产与交付受限。</div>` : ""}
      ${snapshot.authorization_revoked ? `<div class="exec-banner-alert" role="alert">⛔ 编排层已撤回执行授权（authorization_revoked=true），请前往第二层确认状态后再重新派发。</div>` : ""}
      ${Array.isArray(cap.freeze_reasons) && cap.freeze_reasons.length ? `<div class="exec-banner-warn">冻结原因：${esc(cap.freeze_reasons.join("；"))}</div>` : ""}
      ${Array.isArray(cap.capacity_wait) && cap.capacity_wait.length ? `<div class="exec-banner-warn">容量背压等待：${esc(cap.capacity_wait.join("；"))}</div>` : ""}
      ${budget.blocked ? `<div class="exec-error" role="alert">${esc(budget.reason)}</div>` : ""}
      ${hasRunnable ? `<details class="exec-sub-panel" data-details="autorun-opts" style="margin-bottom:12px;">
        <summary>自动推进参数与 R-01 跨组链式推进配置（并发 ${autorunMaxWorkers} · ${autorunResetRetries ? "重置重试" : "保留重试计数"}）</summary>
        <div class="exec-inline-ctrl">
          <label>并发工位 max_workers <input type="number" min="1" max="8" value="${autorunMaxWorkers}" data-exec-opt="max_workers" style="width:64px" /></label>
          <label><input type="checkbox" data-exec-opt="reset_retries" ${autorunResetRetries ? "checked" : ""} /> 启动前重置重试计数（reset_retries）</label>
          <span style="opacity:0.4">|</span>
          <label>链式最大组数 <input type="number" min="1" max="20" value="${chainMaxGroups}" data-exec-opt="chain_max_groups" style="width:64px" /></label>
          <label>链式时长上限(秒) <input type="number" min="60" max="14400" step="60" value="${chainMaxDurationSec}" data-exec-opt="chain_max_duration" style="width:86px" /></label>
          <label><input type="checkbox" data-exec-opt="chain_approve_pending" ${chainApprovePending ? "checked" : ""} /> 链式自动批准待审项</label>
          ${btn("autorun_chain", "", false)}
        </div>
      </details>` : ""}`;
  }

  /* 2. 执行层拓扑管线可视化（即使未派单也完整呈现所有执行组、依赖流向与任务节点） */
  function renderPipelineGraph() {
    const groups = snapshot.plan.groups || [];
    if (!groups.length) {
      return `<section class="game-card exec-section"><p class="exec-note">当前项目暂无执行计划分组，请先在第二层确认技术方案并派单。</p></section>`;
    }

    // 按拓扑层级分列（第 0 列无前置依赖，后续列按最大前置层级 + 1）
    const levelMap = new Map();
    const byId = new Map(groups.map((g) => [g.group_id, g]));
    const getLevel = (gid, seen = new Set()) => {
      if (levelMap.has(gid)) return levelMap.get(gid);
      if (seen.has(gid)) return 0;
      seen.add(gid);
      const entry = byId.get(gid);
      const deps = (entry?.depends_on || []).filter((d) => byId.has(d));
      const lv = deps.length ? 1 + Math.max(...deps.map((d) => getLevel(d, seen))) : 0;
      levelMap.set(gid, lv);
      return lv;
    };
    groups.forEach((g) => getLevel(g.group_id));
    const maxLv = Math.max(0, ...levelMap.values());
    const cols = Array.from({ length: maxLv + 1 }, () => []);
    groups.forEach((g) => cols[levelMap.get(g.group_id) || 0].push(g));

    const stageNames = ["阶段 1 · 基础工程搭建", "阶段 2 · 分模块并行生产", "阶段 3 · 下游整合交付", "阶段 4 · 运行时联调与终检"];

    const colsHtml = cols
      .map(
        (colEntries, idx) => `
          <div class="exec-pipe-col">
            <div class="exec-pipe-col-head">
              <span>${esc(stageNames[idx] || `阶段 ${idx + 1}`)}</span>
              <span class="exec-pipe-count">${colEntries.length} 组</span>
            </div>
            <div class="exec-pipe-nodes">
              ${colEntries
                .map((entry) => {
                  const liveGroup = snapshot.groups?.[entry.group_id];
                  const isSelected = entry.group_id === selectedGroupId;
                  const approved = (liveGroup?.progress || []).reduce((s, r) => s + r.approved, 0);
                  const total = entry.expected_items || entry.task_ids.length || 1;
                  const pct = Math.round((approved / total) * 100);
                  const canAuto = Boolean(liveGroup && liveGroup.mutable && !liveGroup.delivery);
                  return `
                    <article class="exec-pipe-node ${isSelected ? "is-selected" : ""}" data-group-id="${esc(entry.group_id)}" data-group-state="${esc(entry.status)}">
                      <div class="exec-between">
                        <strong class="exec-id">${esc(entry.group_id)}</strong>
                        <span class="exec-state-pill st-${esc(entry.status)}">${esc(labels[entry.status] || entry.status)}</span>
                      </div>
                      <div class="exec-pipe-meta">
                        <span>里程碑 <code>${esc(entry.checkpoint || "—")}</code></span>
                        <span class="num">${approved} / ${total} 通过</span>
                      </div>
                      <div class="track" style="margin:6px 0;"><div class="fill fill-gold" style="width:${pct}%"></div></div>
                      <div class="exec-task-chips">
                        ${(entry.task_ids || []).map((tid) => `<span class="exec-task-chip">${esc(tid)}</span>`).join("")}
                      </div>
                      ${entry.depends_on?.length ? `<div class="exec-pipe-dep">前置：${esc(entry.depends_on.join("、"))}</div>` : ""}
                      <div class="exec-actions">
                        ${canAuto ? `${btn("autorunreview", entry.group_id)}${btn("autorun", entry.group_id, true)}` : ""}
                        ${entry.can_dispatch ? btn("dispatch", entry.group_id) : ""}
                        ${liveGroup ? `<button class="quiet-btn btn-xs" type="button" data-exec-action="select" data-task="${esc(entry.group_id)}">${isSelected ? "当前选中" : "查看与检验"}</button>` : `<button class="quiet-btn btn-xs" type="button" data-exec-action="g1">等待第二层派发 →</button>`}
                      </div>
                    </article>`;
                })
                .join("")}
            </div>
          </div>`
      )
      .join(`<div class="exec-pipe-arrow" aria-hidden="true">→</div>`);

    return `
      <section class="game-card exec-section" aria-label="执行层任务组流向图">
        <div class="exec-section-head">
          <div>
            <h2>执行层产线拓扑 · E1 授权与总合流流向</h2>
            <p class="exec-note">展示从第二层编排授权（E1）到第三层各执行组生产、审校、打包提交总合流器增量合入总工程的完整流水线。</p>
          </div>
          <span class="exec-badge-mono">协议 ${esc(snapshot.interface_version || "exec-v2")} · 事件 #${snapshot.last_event_seq || 0}</span>
        </div>
        ${snapshot.plan.error ? `<p class="exec-error" role="alert">${esc(snapshot.plan.error)}</p>` : ""}
        <div class="exec-pipe-board">${colsHtml}</div>
      </section>`;
  }

  /* 3. 四工种 AI 执行军团与槽位可视化看板 */
  function renderAiRosterPanel() {
    if (!aiRoster) return "";
    const prodByDisc = {};
    for (const p of aiRoster.producers || []) {
      (prodByDisc[p.discipline] = prodByDisc[p.discipline] || []).push(p);
    }
    const slots = snapshot.capacity?.slots || {};
    const discCards = ["system", "narrative", "art", "audio"]
      .map((disc) => {
        const prods = prodByDisc[disc] || [];
        const rev = (aiRoster.reviewers || {})[disc] || {};
        const sl = slots[disc] || { used: 0, limit: 3 };
        const prodText = prods
          .map((p) => `${p.provider === "mock" ? "Mock" : `${p.provider}${p.model ? ` · ${p.model}` : ""}`}`)
          .join(" / ");
        const revText = rev.provider === "mock" ? "Mock" : `${rev.provider || "—"}${rev.model ? ` · ${rev.model}` : ""}`;
        return `
          <article class="exec-roster-card">
            <div class="exec-between">
              <strong>${DISC_SUIT[disc] || "✦"} ${labels[disc]}</strong>
              <span class="exec-badge-mono">工位 ${sl.used}/${sl.limit}</span>
            </div>
            <div class="exec-roster-line"><span class="exec-roster-k">执行</span><code>${esc(prodText || "未配置")}</code></div>
            <div class="exec-roster-line"><span class="exec-roster-k">审校</span><code>${esc(revText)}</code></div>
          </article>`;
      })
      .join("");

    const disp = aiRoster.dispatch || {};
    const mrg = aiRoster.merge || {};
    const tqa = aiRoster.total_qa || {};
    const locked = Boolean(aiSettingsMeta?.roster_locked);
    return `
      <section class="game-card exec-section" aria-label="执行层 AI 阵容">
        <div class="exec-section-head">
          <div>
            <h2>执行层 AI 生产与异构审校阵容${locked ? " · 🔒 运行锁定中" : ""}</h2>
            <p class="exec-note">调度：<code>${esc(disp.provider || "mock")}${disp.model ? ` · ${esc(disp.model)}` : ""}</code> · 合流：<code>${esc(mrg.provider || "mock")}${mrg.model ? ` · ${esc(mrg.model)}` : ""}</code> · 总合流QA：<code>${esc(tqa.provider || "mock")}${tqa.model ? ` · ${esc(tqa.model)}` : ""}</code>${tqa.fallback_model ? `（降级 <code>${esc(tqa.fallback_model)}</code>）` : ""}</p>
          </div>
          <div class="exec-actions" style="margin:0;">
            <button type="button" class="quiet-btn btn-xs" data-exec-action="editl3roster">本层 11 角色配置</button>
            ${IN_STUDIO ? `<button type="button" class="quiet-btn btn-xs" data-exec-action="openmodels">Studio 模型中心 →</button>` : ""}
          </div>
        </div>
        <div class="exec-roster-grid">${discCards}</div>
      </section>`;
  }

  /* 4. 实时执行事件流可视化 */
  function renderLiveEventsCard() {
    const eventNames = {
      group_dispatched: "收到编排授权 · 开启分组",
      candidate_ready: "已生成待交付候选包",
      item_authorized: "子项开始制作",
      candidate_invalidated: "旧交付包已作废",
      task_package_delivered: "已提交交付包",
      task_package_tech_result: "技术验收结果",
      project_review_result: "合入生效结果",
      total_package_submitted: "已提交总合流器",
      total_merge_verified: "总合流验证通过",
      total_merge_rejected: "总合流退回",
      total_package_merged: "已合入总工程",
      total_package_superseded: "改版替代",
      total_completion_declared: "已宣布全部交完",
      qa_final_completed: "终检完成",
      total_accepted: "总验收通过",
      total_rejected: "总验收打回",
      seam_verify_passed: "接缝核验通过",
      seam_verify_failed: "接缝核验失败",
      seam_rework_limit_reached: "接缝返工达上限",
      autorun_retries_reset: "已重置自动重试计数",
      baseline_rebound: "已重绑技术基线",
      criteria_change_request: "已提交验收标准变更 (CCR)",
      version_restored: "已回退历史版本",
      authorization_auto_renewed: "上游授权自动续签",
      authorization_renewal_escalated: "上游授权续签升级人工",
      release_delivery_revoked: "已退回修改",
      artifact_state_changed: "产出状态更新",
      orchestrator_notice: "编排同步通知",
    };
    const rows = recentEvents.slice(0, 10);
    return `
      <section class="game-card exec-section" aria-label="实时执行事件流">
        <div class="exec-section-head">
          <h2>执行层实时动态（最近 ${rows.length} 条）</h2>
          <span class="exec-badge-mono">${live ? "● SSE 实时在线" : "○ 轮询同步中"}</span>
        </div>
        ${
          rows.length
            ? `<ol class="exec-event-list">${rows
                .map(
                  (ev) => `
                    <li>
                      <span class="exec-badge-mono">#${ev.seq}</span>
                      <span>${esc(
                        ev.event_type === "artifact_state_changed"
                          ? `${ev.payload?.task_id || ""} → ${labels[ev.payload?.to_state] || ev.payload?.to_state || ""}`
                          : eventNames[ev.event_type] || ev.event_type
                      )}</span>
                      <time>${esc(ev.emitted_at ? new Date(ev.emitted_at).toLocaleTimeString() : "")}</time>
                    </li>`
                )
                .join("")}</ol>`
            : `<p class="exec-note">尚无执行事件。在「制作排程」确认 G1 技术方案并点击「开始制作」后，首批任务将实时流转至此。</p>`
        }
      </section>`;
  }

  function render() {
    clearTimeout(leaseTimer);
    status.textContent = busy ? "正在执行操作…" : notice || "";
    const openDetails = new Set([...board.querySelectorAll("details[open]")].map((d) => d.dataset.details));
    const errorBox = error
      ? `<div class="exec-error" role="alert">${esc(error)} <button type="button" class="quiet-btn btn-xs" data-exec-action="refresh">重试</button></div>`
      : "";
    if (!snapshot) {
      board.innerHTML = errorBox || `<div class="exec-empty">${selection ? "正在加载执行层实时状态…" : "请选择项目。"}</div>`;
      return;
    }
    if (!activeGroup()) selectedGroupId = Object.keys(snapshot.groups || {})[0] || null;
    const group = activeGroup();
    const totals = computeTotals();

    if (EXECUTION_SUMMARY) {
      board.innerHTML = `${errorBox}${renderKpiStrip(totals)}${renderPipelineGraph()}`;
      return;
    }

    const spoolDeadLettersHtml = snapshot.remote_role === "execution" && snapshot.remote?.mode !== "http"
      ? `<details class="exec-sub-panel" data-details="dead-letters" style="margin-bottom:12px;">
          <summary>协议通道死信箱管理（Spool 模式${Array.isArray(deadLettersList) ? ` · ${deadLettersList.length} 条` : ""}）</summary>
          <div class="exec-inline-ctrl">
            ${btn("dead_letters", "", true)}
          </div>
          ${Array.isArray(deadLettersList)
            ? (deadLettersList.length
              ? `<ul class="exec-evidence">${deadLettersList.map((dl) => `<li><code>${esc(dl.file)}</code> · ${esc(dl.reason || "")}（尝试 ${dl.attempts || 0} 次） <button type="button" class="quiet-btn btn-xs" data-exec-action="replay_dead_letter" data-task="${esc(dl.file)}">重放此消息</button></li>`).join("")}</ul>`
              : `<p class="exec-note">死信箱为空。</p>`)
            : `<p class="exec-note">点击「检查死信箱」查询当前卡滞的协议文件。</p>`}
        </details>`
      : "";

    const topVisuals = `
      ${snapshot.remote_role ? `<p class="exec-note">E1/E8 ${snapshot.remote?.mode === "http" ? "HTTP 桥" : "共享目录通道"} · ${snapshot.remote_role === "execution" ? "执行端" : "编排端"}${
        snapshot.remote ? ` · <span title="项目标识：${esc(snapshot.remote.project_id)}">${esc(snapshot.project_name || snapshot.remote.project_id)}</span>@${esc(snapshot.remote.spec_version)} · ${esc(snapshot.remote.channel_id)} · 已确认 ${snapshot.remote.outbox?.confirmed ?? 0} · 待确认 ${snapshot.remote.outbox?.pending ?? 0}` : ""
      }${snapshot.remote?.last_sync?.errors?.length ? ` · 最近错误：${esc(snapshot.remote.last_sync.errors.map((e) => e.reason || e.file || JSON.stringify(e)).join(" · "))}` : ""}</p>` : ""}
    ` + renderKpiStrip(totals) + renderPipelineGraph() + renderTotalIntegration() + renderAiRosterPanel() + spoolDeadLettersHtml;

    if (!group) {
      board.innerHTML = `${errorBox}${topVisuals}${renderLiveEventsCard()}`;
      for (const detail of board.querySelectorAll("details")) detail.open = openDetails.has(detail.dataset.details);
      return;
    }

    const allItems = Object.values(group.items);
    const pendingCount = allItems.filter((it) => it.state === "PENDING_GOD").length;
    const producedCount = allItems.filter((it) => Boolean(it.artifact)).length;
    const approvedCount = allItems.filter((it) => it.state === "APPROVED").length;

    const matches = (item) =>
      (!discipline || item.discipline === discipline)
      && (!pendingOnly || item.state === "PENDING_GOD")
      && (!producedOnly || Boolean(item.artifact))
      && (!query || `${item.task_id} ${item.title} ${item.req_id}`.toLowerCase().includes(query.toLowerCase()));
    const items = allItems.filter(matches);
    const deadlines = Object.values(snapshot.groups)
      .flatMap((record) => Object.values(record.items))
      .flatMap((item) => [
        item.claim ? item.claim.expires_at * 1000 : 0,
        item.blocking && !item.blocking.resolved_at && !item.blocking.frozen_at ? item.blocking.freeze_due_at * 1000 : 0,
      ])
      .filter((deadline) => deadline > Date.now());
    if (deadlines.length) {
      leaseTimer = setTimeout(
        () => void refresh(true),
        Math.min(2147483647, Math.max(0, Math.min(...deadlines) - Date.now() + 250))
      );
    }

    const groupBanners = [];
    if (group.authorization_blocker) {
      groupBanners.push(`<div class="exec-banner-alert">授权阻断：${esc(typeof group.authorization_blocker === "string" ? group.authorization_blocker : (group.authorization_blocker.reason || JSON.stringify(group.authorization_blocker)))}</div>`);
    }
    if (group.rework_stop) {
      groupBanners.push(`<div class="exec-banner-alert">返工已停机：${esc(typeof group.rework_stop === "string" ? group.rework_stop : (group.rework_stop.reason || JSON.stringify(group.rework_stop)))}（等待编排层重新授权派发）</div>`);
    }
    if (group.last_total_rejection) {
      const rej = group.last_total_rejection;
      groupBanners.push(`<div class="exec-banner-warn">最近总验收打回：${esc(rej.reason || JSON.stringify(rej))}${rej.rejected_by ? `（${esc(rej.rejected_by)}）` : ""}</div>`);
    }
    const baselineMismatch = Boolean(
      group.baseline_mismatch
      || (group.baseline && snapshot.baseline && JSON.stringify(group.baseline) !== JSON.stringify(snapshot.baseline))
      || (typeof group.authorization_blocker === "string" && group.authorization_blocker.includes("基线"))
    );
    if (baselineMismatch && !group.delivery && !group.pending_review) {
      groupBanners.push(`<div class="exec-banner-warn">
        <strong>技术契约或基线已变化，需运营确认后重绑基线</strong>
        <div class="exec-inline-ctrl">
          <input type="text" data-review-field="rebind:${esc(group.group_id)}:reason" value="${esc(drafts.get(`rebind:${group.group_id}:reason`) || "")}" placeholder="重绑原因（必填）" style="min-width:220px" />
          ${btn("rebind_baseline", group.group_id, false, true)}
        </div>
      </div>`);
    }

    board.innerHTML = `${errorBox}${topVisuals}
      <section class="game-card exec-section" aria-label="人工检验与产出工作台">
        <div class="exec-section-head">
          <div>
            <h2>人工检验与产出工作台 · ${esc(group.group_id)}（${esc(snapshot.spec_version)}）</h2>
            <p class="exec-note">${group.mutable ? "点击「运行生产（停在人工检验）」让 AI 跑出代码/图片/音频并停在待审核状态，逐项查看实物效果后再点「批准通过」或「退回修改」。" : (group.abandoned ? "本组已放弃。" : "本组已交付，下方可继续查看全部历史产出与检验记录。")}</p>
          </div>
          <div class="exec-actions" style="margin:0;">
            ${group.mutable && !group.delivery ? `${btn("autorunreview", group.group_id)}${btn("autorun", group.group_id, true)}` : ""}
          </div>
        </div>
        ${groupBanners.join("")}

        <div class="exec-inspect-bar">
          <div class="exec-inspect-stats">
            <span class="exec-inspect-chip ${pendingCount ? "is-alert" : ""}">待你检验 <strong>${pendingCount}</strong></span>
            <span class="exec-inspect-chip">已产出可预览 <strong>${producedCount}</strong> / ${allItems.length}</span>
            <span class="exec-inspect-chip is-ok">已批准通过 <strong>${approvedCount}</strong></span>
          </div>
          <div class="exec-inspect-filters">
            <button type="button" class="quiet-btn btn-xs ${!pendingOnly && !producedOnly ? "is-active-filter" : ""}" data-exec-action="filtermode" data-task="all">全部 (${allItems.length})</button>
            <button type="button" class="quiet-btn btn-xs ${pendingOnly ? "is-active-filter" : ""}" data-exec-action="filtermode" data-task="pending">◈ 仅看待你检验 (${pendingCount})</button>
            <button type="button" class="quiet-btn btn-xs ${producedOnly ? "is-active-filter" : ""}" data-exec-action="filtermode" data-task="produced">✦ 已有产出 (${producedCount})</button>
          </div>
        </div>

        <div class="exec-disciplines">${group.progress.map(renderProgress).join("")}</div>
        <form class="exec-tools" data-exec-filter style="margin-top:12px;">
          <label>分工 <select name="discipline"><option value="">全部</option>${[...new Set(snapshot.plan.groups.flatMap((entry) => entry.disciplines_present || []))]
            .map((id) => `<option value="${esc(id)}" ${id === discipline ? "selected" : ""}>${labels[id] || id}</option>`).join("")}</select></label>
          <label>搜索 <input name="query" value="${esc(query)}" placeholder="任务编号或名称"></label>
          <label><input name="pending" type="checkbox" ${pendingOnly ? "checked" : ""}> 仅看待检验</label>
          <button class="quiet-btn btn-xs" type="submit">筛选</button>
        </form>
        <div class="exec-layout">
          <section aria-labelledby="execution-items-title">
            <h2 id="execution-items-title">产出实物预览与人工检验</h2>
            ${items.map(renderItem).join("") || '<p class="exec-note">当前筛选条件下没有任务项。</p>'}
          </section>
          <section aria-labelledby="execution-delivery-title">
            <h2 id="execution-delivery-title">总合流器 · 增量合入总工程</h2>
            ${renderDelivery(group)}
          </section>
        </div>
      </section>
      ${renderLiveEventsCard()}`;

    for (const detail of board.querySelectorAll("details")) {
      detail.open = detail.dataset.details === "resolve" || openDetails.has(detail.dataset.details);
    }
  }

  function renderProgress(row) {
    const pct = row.total ? Math.min(100, Math.round((row.approved / row.total) * 100)) : 0;
    return `<article class="exec-discipline">
      <div class="exec-between"><strong>${DISC_SUIT[row.discipline] || "✦"} ${labels[row.discipline] || row.discipline}</strong><span class="num">${row.approved} / ${row.total} 已通过</span></div>
      <div class="track" style="margin:8px 0;"><div class="fill ${pct === 100 ? "fill-ok" : "fill-gold"}" style="width:${pct}%"></div></div>
      <p class="num">待审核 ${row.pending} · 制作中 ${row.executing} · 待产出 ${row.missing}</p>
      </article>`;
  }

  function renderItem(item) {
    const tid = item.task_id;
    const artifact = item.artifact;
    const group = activeGroup();
    const enabled = group.mutable && !group.delivery && !group.pending_review && snapshot.remote_role !== "orchestrator";
    const block = item.blocking && !item.blocking.resolved_at ? item.blocking : null;
    let actions = "";
    if (enabled && item.can_claim) {
      actions = btn("claim", tid);
    } else if (enabled && item.state === "EXECUTING" && item.claim?.expires_at * 1000 > Date.now()) {
      actions = btn("submit", tid);
    } else if (enabled && item.state === "PENDING_GOD") {
      actions = `<label class="exec-feedback">审核意见（退回修改时必填）
        <textarea data-feedback="${esc(tid)}" maxlength="2000" rows="2">${esc(drafts.get(tid) || "")}</textarea></label>
        ${btn("approve", tid)}${btn("reject", tid, true)}`;
    } else if (enabled && item.state === "APPROVED" && (item.rigidity === "RIGID" || item.sampled)) {
      actions = btn("revoke", tid, true);
    }
    const waiting = item.depends_on.filter((dep) => group.items[dep]?.state !== "APPROVED");
    const isPendingHuman = item.state === "PENDING_GOD";
    const retryCnt = Number(item.autorun_retry_count || 0);
    const machineStreak = Number(item.machine_failure_streak || 0);
    const noVerdictParked = Boolean(item.state === "WAITING_DISPOSITION" && block?.kind === "no_verdict");
    const canResetRetries = Boolean(
      enabled && !item.claim
      && (["QUEUED", "SCREEN_REJECTED", "REJECTED_BY_GOD"].includes(item.state) || noVerdictParked)
      && (retryCnt > 0 || machineStreak > 0 || noVerdictParked)
    );
    const canRestoreVersion = Boolean(
      enabled && !group.candidate && !item.claim
      && (item.state === "QUEUED" || item.state === "REJECTED_BY_GOD")
      && (Number(artifact?.version || 0) > 1 || (Array.isArray(item.versions) && item.versions.length > 0))
    );
    const failedChecks = (artifact?.checks || []).filter((c) => c.result === "FAIL");
    const canSubmitCcr = Boolean(
      snapshot.remote_role === "execution" && enabled && artifact && failedChecks.length > 0 && !item.derived
    );
    const modelEsc = artifact?.model_escalation || item.model_escalation || null;
    const repairInfo = artifact?.repair || null;
    const lastAiErr = item.last_ai_error || null;
    const freezeText = block?.freeze_due_at ? ` · 冻结截止 ${new Date(block.freeze_due_at * 1000).toLocaleString()}` : "";
    return `<article class="exec-item ${isPendingHuman ? "is-pending-human" : ""}" data-state="${item.state}">
      <div class="exec-between">
        <div><p class="exec-id">${DISC_SUIT[item.discipline] || "✦"} ${labels[item.discipline] || item.discipline} · ${esc(tid)}</p><h3>${esc(item.title)}</h3></div>
        <span class="exec-state-pill st-${esc(item.state)}">${labels[item.state] || item.state}</span>
      </div>
      <div class="exec-meta">
        <span>${artifact ? `第 ${artifact.version} 版 · ${(artifact.files || []).length} 个文件` : "尚未生成"}</span>
        <span>${item.rigidity === "RIGID" ? "主观人工检验（画面/音频）" : "自动校验通过"}</span>
        ${retryCnt > 0 ? `<span style="color:var(--warn)">自动重试 ${retryCnt} 次</span>` : ""}
        ${machineStreak > 0 ? `<span style="color:var(--warn)">连续机器异常 ${machineStreak} 次</span>` : ""}
        ${modelEsc ? `<span style="color:var(--gold-bright)">模型升级：${esc(typeof modelEsc === "string" ? modelEsc : (modelEsc.to_model || modelEsc.model || JSON.stringify(modelEsc)))}</span>` : ""}
        ${waiting.length ? `<span>等待前置：${esc(waiting.join("、"))}</span>` : ""}
      </div>
      ${artifact ? renderRunTrace(artifact) : ""}
      ${repairInfo ? `<div class="exec-note">自动修复轮次：${esc(repairInfo.repair_round ?? 0)}${repairInfo.escalated ? " · <strong>已升级</strong>" : ""}${repairInfo.stop_reason ? ` · 停止原因：${esc(repairInfo.stop_reason)}` : ""}</div>` : ""}
      ${lastAiErr ? `<div class="exec-banner-warn" style="margin:6px 0;">最近 AI 调用异常：<code>${esc(lastAiErr.error_code || lastAiErr.code || "AI_ERROR")}</code> ${esc(lastAiErr.message || lastAiErr.detail || JSON.stringify(lastAiErr))}</div>` : ""}
      ${artifact ? renderVisualPreview(group.group_id, tid, artifact) : ""}
      ${item.feedback ? `<p class="exec-note">修改意见：${esc(Array.isArray(item.feedback) ? item.feedback.join("；") : item.feedback)}</p>` : ""}
      ${block ? `<div class="exec-block">
        <p><strong>${block.kind === "no_verdict" ? "未裁定挂起（NO_VERDICT）" : "多次返工待处理"}</strong>${block.kind ? ` · <code>${esc(block.kind)}</code>` : ""}${freezeText}</p>
        ${block.reason ? `<p class="exec-note">${esc(block.reason)}</p>` : ""}
        ${group.mutable ? `<label class="exec-feedback">处理说明<textarea data-review-field="disposition:${esc(tid)}" rows="2" maxlength="2000">${esc(drafts.get(`disposition:${tid}`) || "")}</textarea></label>
          <div class="exec-actions">${btn("retryround", tid)}${btn("abandongroup", tid, true)}${canResetRetries ? btn("reset_autorun_retries", tid, true) : ""}</div>` : ""}
      </div>` : ""}
      ${canResetRetries && !block ? `<div class="exec-inline-ctrl">
        <input type="text" data-review-field="resetretry:${esc(tid)}" value="${esc(drafts.get(`resetretry:${tid}`) || "")}" placeholder="重置自动重试计数原因" />
        ${btn("reset_autorun_retries", tid, true)}
      </div>` : ""}
      ${canRestoreVersion ? `<details class="exec-sub-panel" data-details="restore:${esc(tid)}">
        <summary>回退历史版本（restore_version）</summary>
        <div class="exec-inline-ctrl">
          <input type="number" min="1" data-review-field="restore:${esc(tid)}:ver" value="${esc(drafts.get(`restore:${tid}:ver`) || "1")}" placeholder="源版本号" style="width:88px" />
          <input type="text" data-review-field="restore:${esc(tid)}:actor" value="${esc(drafts.get(`restore:${tid}:actor`) || "human_director")}" placeholder="操作人 actor" style="width:120px" />
          <input type="text" data-review-field="restore:${esc(tid)}:reason" value="${esc(drafts.get(`restore:${tid}:reason`) || "")}" placeholder="回退原因（必填）" />
          ${btn("restore_version", tid, true)}
        </div>
      </details>` : ""}
      ${canSubmitCcr ? `<details class="exec-sub-panel" data-details="ccr:${esc(tid)}">
        <summary>提交验收标准变更请求（CCR · ${failedChecks.length} 项失败检查）</summary>
        <div class="exec-inline-ctrl">
          <select data-review-field="ccr:${esc(tid)}:type">
            <option value="THRESHOLD_TUNING">THRESHOLD_TUNING（包络内阈值微调）</option>
            <option value="SCENARIO_CLARIFY">SCENARIO_CLARIFY（场景口径澄清）</option>
            <option value="L1_CHANGE">L1_CHANGE（超包络/需升级 L1）</option>
          </select>
          <input type="text" data-review-field="ccr:${esc(tid)}:clause" value="${esc(drafts.get(`ccr:${tid}:clause`) || `${tid}-AC1`)}" placeholder="clause_id / ac_id" style="width:130px" />
          <input type="text" data-review-field="ccr:${esc(tid)}:reason" value="${esc(drafts.get(`ccr:${tid}:reason`) || "")}" placeholder="申请原因与实测说明（必填）" />
          ${btn("criteria_change_request", tid, true)}
        </div>
      </details>` : ""}
      <details data-details="${esc(tid)}"><summary>查看验收标准与自动体检明细（${(item.acceptance_criteria || []).length} 条要求${artifact ? ` · ${(artifact.checks || []).length} 项体检` : ""}）</summary>
        <ul class="exec-evidence">${item.acceptance_criteria.map((ac) =>
          `<li>${esc(ac.text)}</li>`).join("")}</ul>
        ${artifact ? renderEvidence(artifact) : ""}
      </details>
      ${actions ? `<div class="exec-actions ${isPendingHuman ? "exec-human-verdict" : ""}">${actions}</div>` : ""}
    </article>`;
  }

  function renderRunTrace(artifact) {
    const checks = artifact.checks || [];
    const passed = checks.filter((c) => c.result === "PASS").length;
    const allOk = checks.length > 0 && passed === checks.length;
    const provider = artifact.worker_provider || (artifact.worker_mode === "mock" ? "mock" : "");
    const model = artifact.served_model || artifact.worker_model || artifact.producer || "未记录";
    const reqModel = artifact.requested_model && artifact.served_model && artifact.requested_model !== artifact.served_model
      ? ` (请求 ${artifact.requested_model})`
      : "";
    const runnerLabel = provider && provider !== "mock" ? `${provider} · ${model}${reqModel}` : `${model}`;
    const timeStr = artifact.created_at ? new Date(artifact.created_at).toLocaleTimeString() : "";
    return `
      <div class="exec-run-trace">
        <span class="exec-trace-pill">✦ 执行者：<code>${esc(runnerLabel)}</code></span>
        <span class="exec-trace-pill ${allOk ? "is-ok" : "is-warn"}">${allOk ? "✓" : "!"} 自动体检 ${passed}/${checks.length} 通过</span>
        ${timeStr ? `<span class="exec-trace-time">产出时间 ${esc(timeStr)}</span>` : ""}
      </div>
      ${artifact.summary ? `<p class="exec-trace-summary">${esc(artifact.summary)}</p>` : ""}`;
  }

  function renderVisualPreview(groupId, taskId, artifact) {
    const files = artifact.files || [];
    if (!files.length) return "";
    const cards = files
      .map((file) => {
        const kind = classifyFile(file);
        const url = artifactFileUrl(groupId, taskId, file.path, artifact.version);
        const shortName = file.path.split("/").pop() || file.path;
        const sizeLabel = formatBytes(file.bytes);
        const inspectBtn = `<button type="button" class="quiet-btn btn-xs" data-exec-action="preview" data-group="${esc(groupId)}" data-task="${esc(taskId)}" data-path="${esc(file.path)}" data-kind="${esc(kind)}" data-version="${esc(artifact.version)}">放大细看</button>`;

        if (kind === "image") {
          return `
            <div class="exec-preview-card kind-image">
              <div class="exec-preview-stage is-checker">
                <img src="${esc(url)}" alt="${esc(shortName)}" loading="lazy" />
              </div>
              <div class="exec-preview-foot">
                <div class="exec-preview-name" title="${esc(file.path)}">◈ ${esc(shortName)} <small>${esc(sizeLabel)}</small></div>
                ${inspectBtn}
              </div>
            </div>`;
        }
        if (kind === "audio") {
          return `
            <div class="exec-preview-card kind-audio">
              <div class="exec-preview-audio-box">
                <div class="exec-preview-name" title="${esc(file.path)}">♪ ${esc(shortName)} <small>${esc(sizeLabel)}</small></div>
                <audio controls preload="metadata" src="${esc(url)}"></audio>
              </div>
              <div class="exec-preview-foot">
                <a class="quiet-btn btn-xs" href="${esc(url)}" target="_blank" rel="noopener">新窗口打开 ↗</a>
              </div>
            </div>`;
        }
        if (kind === "html") {
          return `
            <div class="exec-preview-card kind-html">
              <div class="exec-preview-code-box">
                <div class="exec-preview-name" title="${esc(file.path)}">◇ ${esc(shortName)} <small>${esc(sizeLabel)}</small></div>
                <p class="exec-note" style="margin:4px 0 0;">可交互网页 / 画面原型，支持直接沙箱试看。</p>
              </div>
              <div class="exec-preview-foot">
                <button type="button" class="primary-btn btn-xs" data-exec-action="preview" data-group="${esc(groupId)}" data-task="${esc(taskId)}" data-path="${esc(file.path)}" data-kind="html" data-version="${esc(artifact.version)}">▸ 沙箱预览画面</button>
              </div>
            </div>`;
        }
        const snippet = String(file.preview || "").split(/\r?\n/).slice(0, 7).join("\n");
        return `
          <div class="exec-preview-card kind-code">
            <div class="exec-preview-name" title="${esc(file.path)}">⬡ ${esc(shortName)} <small>${esc(sizeLabel)}</small></div>
            <pre class="exec-preview-snippet">${esc(snippet || "（空文件）")}</pre>
            <div class="exec-preview-foot">
              ${inspectBtn}
              <a class="quiet-btn btn-xs" href="${esc(url)}" target="_blank" rel="noopener">原文件 ↗</a>
            </div>
          </div>`;
      })
      .join("");
    return `<div class="exec-preview-grid">${cards}</div>`;
  }

  if (status && globalThis.location?.pathname.startsWith("/execution/")) {
    const play = document.createElement("button");
    play.className = "quiet-btn";
    play.textContent = "试玩窗";
    status.before(play);
    play.onclick = async () => {
      const backdrop = document.getElementById("modal-backdrop");
      const body = document.getElementById("modal-body");
      const title = document.getElementById("modal-title");
      title.textContent = "试玩窗";
      const panel = document.createElement("div");
      panel.textContent = "正在查找游戏包…";
      body.replaceChildren(panel);
      backdrop.classList.remove("hidden");
      const card = body.closest(".modal-card");
      const previous = card.style.width;
      card.style.width = "min(110vh, 94vw)";
      const observer = new MutationObserver(() => {
        if (!backdrop.classList.contains("hidden") && panel.isConnected) return;
        observer.disconnect();
        panel.remove();
        card.style.width = previous;
      });
      observer.observe(backdrop, { attributes: true, attributeFilter: ["class"] });
      observer.observe(body, { childList: true });
      try {
        // API_BASE is "/execution" on the execution entry both direct and
        // behind the Studio proxy; IN_STUDIO is false for a top-level
        // proxied page, which made the fetch 404 there.
        const prefix = API_BASE;
        const response = await fetch(prefix + "/api/playwindow/packages");
        if (!response.ok) throw new Error("HTTP " + response.status);
        const { packages } = await response.json();
        if (!panel.isConnected) return;
        if (!packages.length) {
          panel.textContent = "暂无可试玩的 HTML 或 Godot Web 整包。";
          return;
        }
        panel.innerHTML = '<select aria-label="游戏版本" style="max-width:100%"></select><div class="exec-modal-iframe-wrap"></div>';
        const select = panel.querySelector("select");
        for (const p of packages) select.add(new Option(p.title + " · " + p.version_label, p.id));
        select.onchange = () => {
          const p = packages[select.selectedIndex];
          title.textContent = "试玩窗 · " + p.title;
          const frame = document.createElement("iframe");
          frame.title = p.title + " · " + p.version_label;
          // Godot uses same-origin workers and IndexedDB, and the Studio
          // proxy drops CORS headers opaque-origin module imports need.
          // Only install trusted local packages.
          frame.sandbox = "allow-scripts allow-same-origin";
          frame.allow = "fullscreen; gamepad";
          frame.src = prefix + p.entry_url;
          panel.lastElementChild.replaceChildren(frame);
        };
        select.onchange();
      } catch (error) {
        panel.textContent = "加载试玩包失败：" + error.message;
      }
    };
  }

  async function openPreviewModal(groupId, taskId, relPath, kind, version) {
    const backdrop = document.getElementById("modal-backdrop");
    const titleEl = document.getElementById("modal-title");
    const bodyEl = document.getElementById("modal-body");
    if (!backdrop || !titleEl || !bodyEl) return;
    const url = artifactFileUrl(groupId, taskId, relPath, version);
    titleEl.textContent = `产出预览 · ${taskId} · ${relPath}`;
    backdrop.classList.remove("hidden");

    if (kind === "image") {
      bodyEl.innerHTML = `
        <div class="exec-modal-stage is-checker">
          <img src="${esc(url)}" alt="${esc(relPath)}" />
        </div>
        <div class="btn-row" style="margin-top:12px;">
          <a class="quiet-btn btn-xs" href="${esc(url)}" target="_blank" rel="noopener">新窗口打开原图 ↗</a>
        </div>`;
      return;
    }
    if (kind === "html") {
      bodyEl.innerHTML = `
        <div class="exec-modal-iframe-wrap">
          <iframe sandbox="allow-scripts" src="${esc(url)}" title="${esc(relPath)}"></iframe>
        </div>
        <div class="btn-row" style="margin-top:12px;">
          <a class="quiet-btn btn-xs" href="${esc(url)}" target="_blank" rel="noopener">新窗口打开 ↗</a>
        </div>`;
      return;
    }
    bodyEl.innerHTML = `<p class="exec-note">正在读取完整文件内容…</p>`;
    try {
      const resp = await fetch(url);
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const text = await resp.text();
      bodyEl.innerHTML = `
        <pre class="exec-modal-code">${esc(text)}</pre>
        <div class="btn-row" style="margin-top:12px;">
          <a class="quiet-btn btn-xs" href="${esc(url)}" target="_blank" rel="noopener">新窗口打开原文件 ↗</a>
        </div>`;
    } catch (err) {
      bodyEl.innerHTML = `<p class="exec-error">加载文件内容失败：${esc(err.message)}</p>`;
    }
  }

  function normalizeVerificationResult(result) {
    const raw = String(result ?? "").trim().toUpperCase();
    if (raw === "PASS" || raw === "PASSED" || raw === "OK") return "PASS";
    if (raw === "FAIL" || raw === "FAILED" || raw === "ERROR") return "FAIL";
    if (raw === "NOT_RUN" || raw === "UNRUN" || raw === "SKIPPED" || raw === "NONE") return "NOT_RUN";
    return raw || "UNKNOWN";
  }

  function verificationCheckReason(check) {
    if (!check || typeof check !== "object") return "";
    const ev = check.evidence && typeof check.evidence === "object" ? check.evidence : {};
    const raw = check.reason ?? check.reason_code ?? check.message ?? ev.reason ?? ev.reason_code;
    return typeof raw === "string" ? raw.trim() : raw ? String(raw).trim() : "";
  }

  function verificationCheckDetail(check) {
    if (!check || typeof check !== "object") return "";
    const ev = check.evidence && typeof check.evidence === "object" ? check.evidence : {};
    const raw = check.detail ?? check.summary ?? ev.note ?? "";
    return typeof raw === "string" ? raw.trim() : raw ? String(raw).trim() : "";
  }

  const VERIFICATION_REASON_ZH = {
    mock_mode_skipped_real_build_smoke: "Mock 仿真模式跳过真实构建冒烟",
    build_command_failed: "构建命令执行失败",
    smoke_command_failed: "冒烟测试命令失败",
    not_run: "未执行",
  };

  function verificationReasonLabel(reason) {
    const key = String(reason || "").trim();
    if (!key) return "";
    const mapped = VERIFICATION_REASON_ZH[key] || VERIFICATION_REASON_ZH[key.toLowerCase()];
    return mapped ? `${mapped}（${key}）` : key;
  }

  function renderVerificationCheckRow(check) {
    const row = check && typeof check === "object" ? check : { detail: String(check ?? "") };
    const result = normalizeVerificationResult(row.result ?? row.status);
    const detailText = verificationCheckDetail(row);
    const reasonRaw = verificationCheckReason(row);
    const reasonText = verificationReasonLabel(reasonRaw);
    const detailShown = detailText && detailText.toUpperCase() !== result ? detailText : "";
    const reasonShown = reasonText && reasonText !== detailShown ? `原因：${reasonText}` : "";
    const body = [detailShown, reasonShown].filter(Boolean).join(" · ");
    const checkId = row.check_id || row.checkId || "";
    const runMode = String(row.run_mode || row.runMode || "").toUpperCase();
    const meta = [];
    if (checkId) meta.push(`<code>${esc(checkId)}</code>`);
    if (runMode) meta.push(`<span class="exec-verify-run" style="font-size:11px; opacity:0.8;">[${esc(runMode)}]</span>`);
    let label;
    let cls = "";
    let style = "";
    if (result === "PASS") {
      label = "✓ 通过";
    } else if (result === "FAIL") {
      label = "✕ 未通过";
      cls = "exec-fail";
      style = "color:#f0b3a6;";
    } else if (result === "NOT_RUN") {
      label = "○ 未运行";
      cls = "exec-unrun";
    } else {
      label = `? 未知状态（${esc(result)}）`;
      cls = "exec-unrun";
    }
    const failedChecks = Array.isArray(row.evidence?.failed_checks)
      ? row.evidence.failed_checks.map((failure) => `<div>${esc(failure)}</div>`).join("")
      : "";
    const detailHtml = body
      ? esc(body)
      : result === "NOT_RUN"
        ? "未运行（未提供原因）"
        : "—";
    return `<li class="${cls}" data-result="${esc(result)}"${style ? ` style="${style}"` : ""}>${label}${
      meta.length ? ` ${meta.join(" ")}` : ""
    } · ${detailHtml}${failedChecks}</li>`;
  }

  function verificationModeHint(delivery, verification) {
    const declared = String(delivery?.verification_mode || delivery?.verificationMode || "").toLowerCase();
    const rows = Array.isArray(verification) ? verification : [];
    const runModes = rows.map((c) => String(c?.run_mode || c?.runMode || "").toUpperCase());
    const hasMock =
      declared === "mock" ||
      runModes.includes("MOCK") ||
      rows.some((c) => /mock_mode_skipped|mock/i.test(verificationCheckReason(c)));
    const hasReal = declared === "real" || runModes.includes("REAL");
    if (hasMock) {
      return { mode: "mock", text: "⚠ 验收模式含 Mock 仿真（非全量真实验收）" };
    }
    if (declared === "real" || hasReal) {
      return { mode: "real", text: "验收模式：真实验收" };
    }
    return { mode: "unknown", text: "验收模式：未知" };
  }

  function renderVerificationChecks(verification, delivery) {
    if (!Array.isArray(verification) || !verification.length) return "";
    const hint = verificationModeHint(delivery, verification);
    const hintColor = hint.mode === "mock" ? "#f0b3a6" : hint.mode === "real" ? "var(--ok,#6fbf95)" : "var(--text-muted)";
    return `<ul class="exec-evidence exec-verification-checks">
      <li class="exec-verification-mode" data-verification-mode="${esc(hint.mode)}" style="list-style:none; margin-left:-18px; font-weight:600; color:${hintColor};">${esc(hint.text)}</li>
      ${verification.map(renderVerificationCheckRow).join("")}
    </ul>`;
  }

  function renderEvidence(artifact) {
    const checks = artifact && Array.isArray(artifact.checks) ? artifact.checks : [];
    return `<ul class="exec-evidence">${checks.map(renderVerificationCheckRow).join("")}</ul>`;
  }

  /* 总工程进度区：读 snapshot.integration（IntegrationSnapshot 投影），
     操作走同一 command 通道，body 字段按冻结表（见 apply 的 TOTAL_ACTIONS 分支）。 */
  function renderTotalIntegration(overrideSnapshot = null) {
    const snap = overrideSnapshot && typeof overrideSnapshot === "object" ? overrideSnapshot : snapshot;
    const integ = snap?.integration;
    if (!integ) {
      return `<section class="game-card exec-section" aria-label="总工程进度">
        <div class="exec-section-head"><h2>总工程进度</h2></div>
        <p class="exec-note">总合流器状态尚未接入（执行层未提供 snapshot.integration 投影）。</p>
      </section>`;
    }
    const counts = integ.counts || {};
    const merged = Number(counts.merged || 0);
    const expectedTotal = Number(integ.expected_total || 0);
    const expectedMerged = Number(integ.expected_merged || 0);
    const inFlight = TOTAL_COUNT_KEYS.reduce(
      (sum, [key]) => sum + (key === "superseded" ? 0 : Number(counts[key] || 0)), 0);
    const pct = expectedTotal
      ? Math.min(100, Math.round((expectedMerged / expectedTotal) * 100))
      : inFlight ? Math.round((merged / inFlight) * 100) : 0;
    const stateLabel = TOTAL_STATE_LABELS[integ.state] || integ.state || "—";
    const chips = TOTAL_COUNT_KEYS
      .map(([key, status]) => `<span class="exec-inspect-chip ${key === "merged" ? "is-ok" : ["rejected", "suspended_req_defect", "dirty"].includes(key) && counts[key] ? "is-alert" : ""}">${TOTAL_PACKAGE_LABELS[status]} <strong>${Number(counts[key] || 0)}</strong></span>`)
      .join("");
    const completion = integ.completion
      ? `<div class="exec-total-summary-item">完成信号：${integ.completion.mode === "declared" ? "已宣布全部交完" : "总任务清单已齐"} · ${esc(integ.completion.by || "")} · ${esc(integ.completion.at || "")}</div>`
      : "";
    const qa = integ.qa_final;
    const qaVerdict = qa?.verdict || (qa?.passed ? "PASS" : "REJECT");
    const qaModeLabel = !qa
      ? ""
      : qa.verification_mode === "real"
        ? (qa.release_eligible ? "真实证据 · 可发布" : "真实证据 · 不可发布")
        : qa.verification_mode === "mock"
          ? "Mock 证据（不可发布）"
          : "模式未知（不可发布）";
    const qaVerdictLabel = qaVerdict === "NO_VERDICT"
      ? `⚠ 未裁定 (NO_VERDICT${qa.retryable ? " · 可重试" : ""})`
      : qa?.passed ? "✓ 通过" : "✕ 未通过";
    const realEntry = qa?.real_entry && typeof qa.real_entry === "object" ? qa.real_entry : null;
    const realEntryText = realEntry
      ? `<br>真实入口验收（real-entry）：${realEntry.passed ? "✓ 通过" : "✕ 未通过"}${realEntry.engine ? ` · ${esc(realEntry.engine)}` : ""}${realEntry.reason || realEntry.summary ? ` · ${esc(realEntry.reason || realEntry.summary)}` : ""}`
      : "";
    const qaHtml = qa
      ? `<div class="exec-total-summary-item ${qa.passed && !qa.stale ? "is-ok" : "is-fail"}">
          终检（QA-FINAL）：${esc(qaVerdictLabel)} · ${esc(qaModeLabel)}${qa.head_commit_short ? ` · 绑定总工程 <code>${esc(qa.head_commit_short)}</code>` : ""}
          ${qa.stale ? `<br><strong>⚠ 终检报告已过期（stale）</strong>：报告返工代次 #${esc(qa.rework_generation ?? 0)} ≠ 当前 #${esc(qa.current_rework_generation ?? integ.rework_generation ?? 0)}` : ""}
          ${qa.verdict_reason ? `<br>判定说明：${esc(qa.verdict_reason)}` : ""}
          ${qa.release_gate_error ? `<br>发布前置阻断：<code>${esc(qa.release_gate_error.error_code || qa.release_gate_error.reason || qa.release_gate_error.code || "")}</code> ${esc(qa.release_gate_error.message || "")}` : ""}
          ${Array.isArray(qa.upstream_mock_groups) && qa.upstream_mock_groups.length ? `<br>含上游 Mock 组：<code>${esc(qa.upstream_mock_groups.join("、"))}</code>` : ""}
          ${qa.blocking_reasons?.length ? `<br>阻断原因：${esc(qa.blocking_reasons.join("、"))}` : ""}
          ${qa.release_blockers?.length ? `<br>发布阻断：${esc(qa.release_blockers.join("、"))}` : ""}
          ${realEntryText}
        </div>`
      : "";
    const fin = integ.final_delivery;
    const finHtml = fin
      ? `<div class="exec-total-summary-item is-ok">最终交付：总工程 <code>${esc(fin.head_commit_short || (fin.head_commit || "").slice(0, 12) || "—")}</code> · 已合流包回执 ${(fin.package_receipts || []).length} 份${fin.release_tag ? ` · 发布标记 <code>${esc(fin.release_tag)}</code>` : ""}${fin.tree_archive_ref ? ` · 树归档 <code>${esc(String(fin.tree_archive_ref).slice(0, 24))}</code>` : ""}</div>`
      : "";
    const compBlockers = Array.isArray(integ.completion_blockers)
      ? integ.completion_blockers.map((b) => [String(b), []])
      : integ.completion_blockers && typeof integ.completion_blockers === "object"
        ? Object.entries(integ.completion_blockers)
        : [];
    const missingExp = Array.isArray(integ.missing_expected_groups) ? integ.missing_expected_groups : [];
    const blockersHtml = (compBlockers.length || missingExp.length)
      ? `<div class="exec-total-summary-item is-fail">
          <strong>完成/终检前置阻断：</strong>
          ${compBlockers.map(([k, arr]) => `<code>${esc(k)}</code>${Array.isArray(arr) && arr.length ? `(${esc(arr.join("、"))})` : ""}`).join(" · ")}
          ${missingExp.length ? `${compBlockers.length ? " · " : ""}未合流必需组：<code>${esc(missingExp.join("、"))}</code>` : ""}
        </div>`
      : "";
    const seamReceipts = Array.isArray(integ.seam_receipts) ? integ.seam_receipts : [];
    const seamHtml = seamReceipts.length
      ? `<div class="exec-sub-panel">
          <div style="font-size:12px;font-weight:600;color:var(--text-sub);">接缝验证回执（${seamReceipts.length} 项）</div>
          <div class="exec-seam-grid">${seamReceipts.map((sr) => {
            const st = String(sr.status || sr.verdict || "PENDING").toUpperCase();
            const isPass = st === "PASS" || st === "PASSED";
            const isFail = st === "FAIL" || st === "FAILED";
            const recs = Array.isArray(sr.check_records) ? sr.check_records : [];
            return `<div class="exec-seam-card ${isPass ? "is-pass" : isFail ? "is-fail" : ""}">
              <div class="exec-between"><strong><code>${esc(sr.checkpoint_id || "")}</code></strong><span>${esc(st)}</span></div>
              ${sr.head_tree_sha256 ? `<div class="exec-note" style="margin:2px 0;">tree <code>${esc(String(sr.head_tree_sha256).slice(0, 12))}</code></div>` : ""}
              ${recs.length ? `<ul class="exec-evidence" style="margin:4px 0 0;">${recs.map((r) => {
                const pending = Array.isArray(r.evidence?.pending) && r.evidence.pending.length ? `（待合流符号 ${r.evidence.pending.length}）` : "";
                return `<li><code>${esc(r.check_id || "")}</code> · ${esc(r.result || "")}${pending}${r.detail ? ` · ${esc(r.detail)}` : ""}</li>`;
              }).join("")}</ul>` : ""}
            </div>`;
          }).join("")}</div>
        </div>`
      : "";
    const pkgRows = Array.isArray(integ.packages) ? integ.packages : [];
    const pkgTableHtml = pkgRows.length
      ? `<details class="exec-sub-panel" data-details="total-pkgs" ${pkgRows.some((p) => p.status === "DIRTY" || p.status === "REJECTED") ? "open" : ""}>
          <summary>总合流各组包状态（${pkgRows.length} 组${pkgRows.some((p) => p.status === "DIRTY") ? " · 含 DIRTY 待复验" : ""}）</summary>
          <table class="exec-pkg-table"><thead><tr><th>执行组</th><th>状态</th><th>修订</th><th>操作</th></tr></thead><tbody>
            ${pkgRows.map((p) => `<tr>
              <td><code>${esc(p.group_id)}</code></td>
              <td>${esc(TOTAL_PACKAGE_LABELS[p.status] || p.status)}${p.promotion_pending ? "（待批快进）" : ""}</td>
              <td>r${esc(p.merge_revision ?? 0)}</td>
              <td>${p.status === "DIRTY" && snap.remote_role !== "orchestrator"
                ? `<button type="button" class="primary-btn btn-xs" data-exec-action="dirty_reverify" data-task="${esc(p.group_id)}">复验清脏</button>`
                : `<button type="button" class="quiet-btn btn-xs" data-exec-action="select" data-task="${esc(p.group_id)}">查看</button>`}</td>
            </tr>`).join("")}
          </tbody></table>
        </details>`
      : "";
    const summariesHtml = (completion || qaHtml || finHtml || blockersHtml || seamHtml || pkgTableHtml)
      ? `<div class="exec-total-summary-list">${completion}${qaHtml}${finHtml}${blockersHtml}</div>${seamHtml}${pkgTableHtml}`
      : "";
    const field = (name) => `total:${name}`;
    const input = (name, label, placeholder) =>
      `<label class="exec-feedback">${label}<input type="text" data-review-field="${field(name)}" value="${esc(drafts.get(field(name)) || "")}" placeholder="${esc(placeholder)}" maxlength="500"></label>`;
    const dispatchedGroupIds = Object.keys(snap.groups || {});
    const dispatchedTaskIds = Object.values(snap.groups || {}).flatMap((g) => Object.keys(g.items || {}));
    const rejectScope = drafts.get(field("reject_scope")) || "group";
    let ops = "";
    if (snap.remote_role === "orchestrator") {
      ops = `<p class="exec-note">总合流操作在执行层本地进行，编排端只读。</p>`;
    } else if (integ.state === "COLLECTING" || integ.state === "REWORK") {
      ops = `<div class="exec-total-ops">
        <div class="exec-total-form-row">
          ${input("declared_by", "宣布人", "human_director")}
          <div class="exec-total-btns">${btn("declare_complete")}${btn("run_qa_final", "", true)}</div>
        </div>
        <div class="exec-total-form-row">
          ${input("expected_groups", "总任务清单（组 ID，空格/逗号分隔）", (integ.expected_groups || []).join(" "))}
          <div class="exec-total-btns">${btn("set_expected_groups", "", true)}</div>
        </div>
      </div>`;
    } else if (integ.state === "QA_FINAL_RUNNING") {
      ops = `<div class="exec-total-ops"><p class="exec-note">终检运行中，完成后进入总验收。</p><div class="exec-actions">${btn("run_qa_final", "", true)}</div></div>`;
    } else if (integ.state === "AWAITING_TOTAL_ACCEPTANCE") {
      // Mock 证据不可发布：只有真 API QA-FINAL（real + release_eligible + non-stale）
      // 才给总验收通过入口；real 但不可发布或 mock 时清晰区分提示。
      const releasable = Boolean(qa && qa.passed && !qa.stale && qa.verification_mode === "real" && qa.release_eligible);
      const nonReleaseMsg = qa?.verification_mode === "real"
        ? `当前终检虽为真实模式但不可发布${qa.stale ? "（报告已过期）" : ""}${qa.release_blockers?.length ? `（阻断：${qa.release_blockers.join("、")}）` : ""}，请修复阻断项后重跑终检。`
        : "当前终检为 Mock 证据或模式未知（不可发布）：请配置真实 total_qa 并以真 API 重跑终检（QA-FINAL），真实证据通过后才能总验收发布。";
      ops = `<div class="exec-total-ops">` + (releasable ? `<div class="exec-total-form-row">
          ${input("approved_by", "总验收批准人", "human_director")}
          ${input("accept_audit_id", "审计编号（可空，自动生成）", "")}
          <div class="exec-total-btns">${btn("accept_total")}</div>
        </div>` : `<div class="exec-total-summary-item is-fail">${esc(nonReleaseMsg)}<div class="exec-actions">${btn("run_qa_final", "", true)}</div></div>`) + `
        <div class="exec-total-form-row">
          ${input("rejected_by", "打回人", "human_director")}
          <label class="exec-feedback">打回范围（v3 必选其一）
            <select data-review-field="${field("reject_scope")}">
              <option value="group" ${rejectScope === "group" ? "selected" : ""}>按执行组打回（rejected_group_ids）</option>
              <option value="task" ${rejectScope === "task" ? "selected" : ""}>按任务打回（rejected_task_ids）</option>
            </select>
          </label>
          ${rejectScope === "task"
            ? input("rejected_task_ids", "打回任务 ID（逗号/空格分隔）", dispatchedTaskIds.slice(0, 4).join(", "))
            : input("rejected_group_ids", "打回执行组 ID（逗号/空格分隔）", dispatchedGroupIds.slice(0, 3).join(", "))}
          ${input("reject_reason", "打回原因（必填）", "")}
          ${input("reject_evidence", "判责证据引用（可选）", "如接缝回执或检查 ID")}
          ${input("reject_audit_id", "审计编号（可空，自动生成）", "")}
          <div class="exec-total-btns">${btn("reject_total", "", true)}</div>
        </div>
      </div>`;
    } else if (integ.state === "RELEASED") {
      ops = `<div class="exec-total-ops"><div class="exec-total-summary-item is-ok">总验收已通过，完整游戏已发布。</div></div>`;
    }
    return `<section class="game-card exec-section" aria-label="总工程进度">
      <div class="exec-section-head">
        <div>
          <h2>总工程进度 · ${esc(stateLabel)}</h2>
          <p class="exec-note">小任务包经总合流器增量合入总工程${integ.head_commit_short ? ` · 当前总工程 <code>${esc(integ.head_commit_short)}</code>` : ""}${expectedTotal ? ` · 清单进度 ${expectedMerged} / ${expectedTotal} 组已合流` : ` · 已合流 ${merged} 包`}</p>
        </div>
        <span class="exec-badge-mono">${esc(integ.check_version || "total-merger/v1")}</span>
      </div>
      <div class="track"><div class="fill fill-ok" style="width:${pct}%"></div></div>
      <div class="exec-inspect-stats" style="margin-top:10px;">${chips}</div>
      ${summariesHtml}${ops}
    </section>`;
  }

  function renderDelivery(group) {
    const { candidate, delivery } = group;
    const stages = ["DELIVERED", "TECH_ACCEPTED", "MILESTONE_ACTIVE"];
    const rejected = delivery?.status === "TECH_REJECTED";
    const position = rejected ? 0 : stages.indexOf(delivery?.status);
    let action;
    if (group.abandoned) {
      action = `<p class="exec-note">已放弃说明：${esc(group.abandoned.reason)}</p>`;
    } else if (group.pending_review) {
      action = renderReview(group, "resolve");
    } else if (!candidate) {
      action = snapshot.remote_role === "orchestrator" ? '<p class="exec-note">等待当前分组打包并提交总合流器。</p>'
        : group.blockers.length
        ? `<p class="exec-note">等待完成前置项：${esc(group.blockers.join("、"))}</p>`
        : btn("candidate");
    } else if (!delivery) {
      /* 提交总合流器：deliver 后自动连跑 receive（总合流验证+合入） */
      action = btn("deliver") + renderReview(group, "rejectpackage");
    } else if (position === 0) {
      /* 已提交总合流器但尚未合入（含机器类失败重试）：本地总合流按钮，不再跳第二层 */
      action = btn("receive");
    } else if (position === 1) {
      /* 总合流验证通过：仅人工批准扣留（promotion_pending）时出现 activate（含显式批准人与审计编号）；
         非 promotion_pending 才允许 legacy rejectmilestone（匹配 service.py:6346）。 */
      const actActorField = `${group.group_id}:activate:approved_by`;
      const actAuditField = `${group.group_id}:activate:audit_id`;
      action = delivery.promotion_pending
        ? `<div class="exec-sub-panel" style="width:100%">
            <p class="exec-note" style="margin:0 0 6px;">总合流验证通过，等待人工批准快进合入总工程（promotion_pending）。</p>
            <div class="exec-inline-ctrl">
              <input type="text" data-review-field="${esc(actActorField)}" value="${esc(drafts.get(actActorField) || "human_director")}" placeholder="批准人 actor" />
              <input type="text" data-review-field="${esc(actAuditField)}" value="${esc(drafts.get(actAuditField) || "")}" placeholder="审计编号（可空自动生成）" />
              ${btn("activate", "", false, true)}
            </div>
          </div>`
        : `<p class="exec-note">总合流验证通过，正在合入总工程…</p>` + renderReview(group, "rejectmilestone");
    } else {
      const dirty = isGroupDirty(group.group_id);
      action = dirty
        ? `<div class="exec-banner-warn" style="width:100%;margin:0;">
            <strong>下游包已标脏（DIRTY）</strong>：上游改版已合入总工程，请重新运行总合流复验以清脏。
            <div class="exec-actions">${btn("receive", "", false, true)}</div>
          </div>`
        : `<p class="exec-note">已合入总工程${delivery.milestone_id ? ` · ${esc(delivery.milestone_id)}` : ""}</p>`;
    }
    return `<article class="exec-package">
      <ol class="exec-stages">${stages.map((stage, i) =>
        `<li class="${i <= position ? "done" : ""}"><span>${labels[stage]}</span><small>${i <= position ? "完成" : "待完成"}</small></li>`).join("")}</ol>
      ${candidate ? `<div class="exec-candidate">
        <strong>待提交总合流器的产出包</strong>
        <ul class="exec-evidence">${Object.entries(candidate.items).map(([key, value]) =>
          `<li><code>${esc(key)}</code> <span>第 ${value.artifact_version} 版 · ${Object.keys(value.files).length} 个文件</span></li>`).join("")}</ul>
        ${candidate.merge_ai?.summary ? `<p class="exec-note">整合摘要：${esc(candidate.merge_ai.summary)}</p>` : ""}
      </div>` : ""}
      ${rejected ? `<p class="exec-error" role="alert"><strong>总合流退回</strong><br>${esc(delivery.failure?.detail || "总合流验证未通过，详见下方检查明细。")}</p>` : ""}
      ${delivery?.verification ? renderVerificationChecks(delivery.verification, delivery) : ""}
      <div class="exec-actions">${action}</div>
    </article>`;
  }

  function renderReview(group, action) {
    if (snapshot.remote_role === "orchestrator") return "";
    const field = (name) => `${group.group_id}:${action}:${name}`;
    const option = (name, value, label) => `<option value="${esc(value)}" ${drafts.get(field(name)) === value ? "selected" : ""}>${esc(label)}</option>`;
    const pending = group.pending_review;
    const baselineNeedsConfirm = action === "resolve" && Boolean(
      group.baseline_mismatch || (group.baseline && snapshot.baseline && JSON.stringify(group.baseline) !== JSON.stringify(snapshot.baseline))
    );
    return `<details class="exec-review" data-details="${action}">
      <summary>${pending ? "等待人工确认（裁决打回）" : actionLabels[action]}</summary>
      ${pending ? `<p class="exec-note">${esc(pending.reason)}</p>` : ""}
      <label>涉及范围<select name="target" data-review-field="${esc(field("target"))}">
        ${option("target", "", "待定位")}
        ${Object.keys(group.candidate?.items || {}).map((id) => option("target", `item:${id}`, id)).join("")}
        ${option("target", "merge_itself", "包内整合")}
        ${option("target", "total_merge", "跨组集成（total_merge）")}
      </select></label>
      <label>参考记录<select name="evidence" data-review-field="${esc(field("evidence"))}">
        ${option("evidence", "", "无")}
        ${Object.keys(group.evidence_catalog || {}).map((ref) => option("evidence", ref, ref)).join("")}
      </select></label>
      <label class="exec-feedback">修改说明（必填）<textarea name="reason" data-review-field="${esc(field("reason"))}" rows="2" maxlength="2000">${esc(drafts.get(field("reason")) || "")}</textarea></label>
      ${baselineNeedsConfirm ? `<label class="gov-check-row"><input type="checkbox" data-review-field="${esc(field("confirm_rebind"))}" ${drafts.get(field("confirm_rebind")) === "1" ? "checked" : ""} /> 同步确认重绑最新技术基线（confirm_rebind）</label>` : ""}
      ${btn(action, "", true, action === "resolve")}
    </details>`;
  }

  async function apply(action, taskId, chained = false) {
    if ((busy && !chained) || !selection || !snapshot) return;
    const current = selection;
    const isProjectOnly = ["dispatch", "replan", "sync", "dead_letters", "replay_dead_letter", ...TOTAL_ACTIONS].includes(action);
    const group = isProjectOnly ? null : activeGroup();
    const body = { spec_version: snapshot.spec_version };
    if (action === "replay_dead_letter") {
      body.file = taskId;
    }
    if (TOTAL_ACTIONS.includes(action)) {
      const draft = (name) => (drafts.get(`total:${name}`) || "").trim();
      const auditId = (name, prefix) => draft(name) || `${prefix}-${new Date().toISOString()}`;
      if (action === "declare_complete") {
        body.declared_by = draft("declared_by") || "human_director";
      } else if (action === "accept_total") {
        body.approved_by = draft("approved_by") || "human_director";
        body.audit_id = auditId("accept_audit_id", "total-accept");
      } else if (action === "reject_total") {
        body.rejected_by = draft("rejected_by") || "human_director";
        body.reason = draft("reject_reason");
        body.audit_id = auditId("reject_audit_id", "total-reject");
        const scopeMode = draft("reject_scope") || "group";
        if (scopeMode === "task") {
          const tids = draft("rejected_task_ids").split(/[\s,，、]+/).filter(Boolean);
          if (!tids.length) {
            error = "请填写要打回返工的任务编号（rejected_task_ids），或切换为按执行组打回。";
            render();
            board.querySelector('[data-review-field="total:rejected_task_ids"]')?.focus();
            return;
          }
          body.rejected_task_ids = tids;
        } else {
          const gids = draft("rejected_group_ids").split(/[\s,，、]+/).filter(Boolean);
          if (!gids.length) {
            error = "请填写要打回返工的执行组 ID（rejected_group_ids），或切换为按任务打回。";
            render();
            board.querySelector('[data-review-field="total:rejected_group_ids"]')?.focus();
            return;
          }
          body.rejected_group_ids = gids;
        }
        const evRef = draft("reject_evidence");
        if (evRef) body.evidence = evRef;
        if (!body.reason) {
          error = "请填写总验收打回原因。";
          render();
          board.querySelector('[data-review-field="total:reject_reason"]')?.focus();
          return;
        }
        if (!window.confirm("确认总验收打回？将进入判责返工，改版包需重新总合流。")) return;
      } else if (action === "set_expected_groups") {
        body.expected_groups = draft("expected_groups").split(/[\s,，、]+/).filter(Boolean);
      }
    }
    if (action === "dispatch") Object.assign(body, { ...(taskId ? { group_id: taskId } : {}), plan_revision: snapshot.plan.revision_seq });
    if (group) Object.assign(body, { group_id: group.group_id, authorization_id: group.manifest.authorization_id });
    const item = group?.items[taskId];
    if (action === "rebind_baseline" && group) {
      const reason = (drafts.get(`rebind:${group.group_id}:reason`) || "").trim();
      if (!reason) {
        error = "请填写重绑基线原因。";
        render();
        return;
      }
      Object.assign(body, {
        expected_revision: group.state_revision,
        confirm_rebind: true,
        old_baseline: group.baseline,
        new_baseline: snapshot.baseline,
        reason,
      });
    } else if (item && action === "reset_autorun_retries") {
      const reason = (drafts.get(`resetretry:${taskId}`) || drafts.get(`disposition:${taskId}`) || "人工确认模型恢复并重置自动重试计数").trim();
      Object.assign(body, {
        task_id: taskId,
        expected_revision: group.state_revision,
        reason,
      });
    } else if (item && action === "restore_version") {
      const ver = Number(drafts.get(`restore:${taskId}:ver`) || 0);
      const actor = (drafts.get(`restore:${taskId}:actor`) || "human_director").trim() || "human_director";
      const reason = (drafts.get(`restore:${taskId}:reason`) || "").trim();
      if (!Number.isInteger(ver) || ver < 1 || !reason) {
        error = "回退版本请填写有效源版本号（>=1）与回退原因。";
        render();
        return;
      }
      Object.assign(body, {
        task_id: taskId,
        expected_revision: group.state_revision,
        source_version: ver,
        actor,
        audit_id: `restore-${taskId}-v${ver}-${Date.now()}`,
        reason,
      });
    } else if (item && action === "criteria_change_request") {
      const changeType = drafts.get(`ccr:${taskId}:type`) || "THRESHOLD_TUNING";
      const clauseId = (drafts.get(`ccr:${taskId}:clause`) || `${taskId}-AC1`).trim();
      const reason = (drafts.get(`ccr:${taskId}:reason`) || "").trim();
      if (!reason) {
        error = "请填写验收标准变更原因。";
        render();
        return;
      }
      const art = item.artifact || {};
      const firstFile = (art.files || [])[0] || {};
      const failedIds = (art.checks || []).filter((c) => c.result === "FAIL").map((c) => c.check_id).filter(Boolean);
      const evidence = failedIds.map((cid) => ({ check_id: cid, path: firstFile.path || "", sha256: firstFile.sha256 || "" }));
      Object.assign(body, {
        expected_revision: group.state_revision,
        request: {
          request_id: `L3CCR-${taskId}-${Date.now()}`,
          task_id: taskId,
          attempt: Number(art.version || 1),
          attempt_count: Number(art.version || 1),
          change_type: changeType,
          clause_id: clauseId,
          reason,
          evidence,
        },
      });
    } else if (item && ["retryround", "abandongroup"].includes(action)) {
      Object.assign(body, {
        task_id: taskId,
        expected_revision: group.state_revision,
        block_id: item.blocking.block_id,
        reason: drafts.get(`disposition:${taskId}`) || "",
      });
      if (!body.reason.trim()) {
        error = "请填写处置说明。";
        render();
        return;
      }
      if (action === "abandongroup" && !window.confirm(`确认放弃 ${group.group_id}？必需下游将继续阻塞。`)) return;
    } else if (item) {
      Object.assign(body, { task_id: taskId, expected_revision: item.state_revision });
      if (action === "submit") Object.assign(body, { generation: item.claim.generation, claim_token: item.claim.token });
      if (["approve", "reject", "revoke"].includes(action)) {
        Object.assign(body, {
          artifact_version: item.artifact.version,
          sha256: item.artifact.sha256,
          reason: drafts.get(taskId) || "",
        });
      }
      if (action === "reject" && !body.reason.trim()) {
        error = "请先填写修改意见。";
        render();
        board.querySelector("[data-feedback]")?.focus();
        return;
      }
    } else if (group) {
      body.expected_revision = group.state_revision;
      if (group.candidate) Object.assign(body, {
        candidate_id: group.candidate.candidate_id,
        package_sha256: group.candidate.package_sha256,
      });
      if (action === "activate" || action === "rejectmilestone") {
        Object.assign(body, {
          integration_commit: group.delivery.candidate_commit,
          integration_base: group.delivery.integration_base,
        });
      }
      if (action === "activate") {
        const approver = (drafts.get(`${group.group_id}:activate:approved_by`) || "human_director").trim() || "human_director";
        const auditId = (drafts.get(`${group.group_id}:activate:audit_id`) || "").trim()
          || `activate-${group.group_id}-${new Date().toISOString().replace(/[:.]/g, "-")}`;
        Object.assign(body, { approved_by: approver, actor: approver, audit_id: auditId });
      }
      if (["resolve", "rejectpackage", "rejectmilestone"].includes(action)) {
        const rf = (name) => (drafts.get(`${group.group_id}:${action}:${name}`) || "").trim();
        const target = rf("target");
        const evRef = rf("evidence");
        const reason = rf("reason");
        if (!reason) {
          error = "请先填写打回或裁决修改说明。";
          render();
          return;
        }
        if (target.startsWith("item:")) {
          body.scope = "item";
          body.target_task_id = target.slice(5);
        } else if (target) {
          body.scope = target;
        }
        if (evRef) body.evidence = evRef;
        body.reason = reason;
        if (action === "resolve") {
          if (!body.scope) {
            error = "人工裁决（resolve）必须明确选择涉及范围。";
            render();
            return;
          }
          body.review_id = group.pending_review?.review_id;
          if (drafts.get(`${group.group_id}:resolve:confirm_rebind`) === "1") {
            body.confirm_rebind = true;
            body.old_baseline = group.baseline;
            body.new_baseline = snapshot.baseline;
          }
        }
      }
    }
    const fingerprint = JSON.stringify([action, body]);
    if (lastCommand?.fingerprint !== fingerprint) {
      lastCommand = {
        fingerprint,
        id: globalThis.crypto?.randomUUID?.() || `${Date.now()}-${Math.random().toString(36).slice(2)}`,
      };
    }
    body.command_id = lastCommand.id;
    busy = true;
    error = "";
    render();
    try {
      const data = await apiPost(`${current.url}/${action}`, body);
      if (current !== selection) return;
      if (action === "dead_letters" && Array.isArray(data.dead_letters)) {
        deadLettersList = data.dead_letters;
        notice = `死信箱检查完成：共 ${deadLettersList.length} 条记录`;
      } else if (action === "replay_dead_letter") {
        notice = `死信重放完成：收到 ${data.received || 0} 条，错误 ${(data.errors || []).length} 条`;
        await refresh(true);
      } else {
        if (data.last_event_seq >= snapshot.last_event_seq) snapshot = data;
        if (action === "dispatch" && snapshot.groups[taskId]) selectedGroupId = taskId;
        drafts.delete(taskId);
        drafts.delete(`disposition:${taskId}`);
        notice = data.replayed ? "操作已记录" : `${actionLabels[action] || action} · 已保存`;
      }
      await refreshAux(current);
      emitL3Summary();
      connect();
      if (action === "deliver" && !data.replayed) {
        notice = "已提交总合流器，正在运行总合流验证…";
        render();
        await apply("receive", taskId, true);
      }
    } catch (err) {
      if (current !== selection) return;
      if (err && err.status === 422 && err.data && typeof err.data === "object") {
        // run_qa_final / degraded 返回 422 且携带完整快照与失败明细
        const d = err.data;
        if (typeof d.last_event_seq === "number" && d.last_event_seq >= (snapshot?.last_event_seq || 0)) {
          snapshot = d;
        }
        const qaAct = d.integration_action || {};
        const qaRep = qaAct.qa_final || d.integration?.qa_final || {};
        const reasons = Array.isArray(qaRep.blocking_reasons) && qaRep.blocking_reasons.length
          ? qaRep.blocking_reasons.join("、")
          : (qaAct.message || d.message || err.message);
        error = `${actionLabels[action] || action}未通过（HTTP 422）：${reasons}`;
        await refreshAux(current);
        emitL3Summary();
      } else {
        error = err.message;
        await refresh(true);
      }
    } finally {
      if (current === selection) {
        busy = false;
        render();
      }
    }
  }

  function openL3RosterModal() {
    const backdrop = document.getElementById("modal-backdrop");
    const titleEl = document.getElementById("modal-title");
    const bodyEl = document.getElementById("modal-body");
    if (!backdrop || !titleEl || !bodyEl || !selection || !aiRoster) return;
    const locked = Boolean(aiSettingsMeta?.roster_locked);
    titleEl.textContent = `第三层 AI 阵容详细配置 · ${selection.project}${locked ? "（运行锁定中）" : ""}`;
    const roleSpecs = [
      ...(aiRoster.producers || []).map((p, idx) => ({ path: `producer:${idx}`, label: `生产 · ${labels[p.discipline] || p.discipline} (${p.id})`, spec: p })),
      ...["system", "narrative", "art", "audio"].map((d) => ({ path: `reviewer:${d}`, label: `审校 · ${labels[d] || d}`, spec: (aiRoster.reviewers || {})[d] || {} })),
      { path: "dispatch", label: "任务派发调度 (dispatch)", spec: aiRoster.dispatch || {} },
      { path: "merge", label: "产物合流整合 (merge)", spec: aiRoster.merge || {} },
      { path: "total_qa", label: "总合流独立 QA (total_qa · 须与生产/合流异构)", spec: aiRoster.total_qa || {} },
    ];
    bodyEl.innerHTML = `
      ${locked ? `<div class="exec-banner-warn">当前有运行中的执行任务，Roster 锁定（roster_locked=true），请等待任务结束后再保存修改。</div>` : ""}
      <div class="form-row">
        <label>执行池模式（mode）</label>
        <select id="l3r-mode" ${locked ? "disabled" : ""}>
          <option value="live" ${aiRoster.pool_mode === "live" || aiRoster.mode === "api" ? "selected" : ""}>live（实机 API / CLI）</option>
          <option value="mock" ${aiRoster.mode === "mock" ? "selected" : ""}>mock（仿真调试）</option>
        </select>
      </div>
      <div style="display:flex;flex-direction:column;gap:8px;max-height:52vh;overflow:auto;padding-right:4px;">
        ${roleSpecs.map(({ path, label, spec }) => `
          <div class="gov-item" data-l3r-row="${esc(path)}">
            <div class="gov-subtitle">${esc(label)}</div>
            <div class="gov-inline-form">
              <select data-l3r-f="adapter" ${locked ? "disabled" : ""} style="min-width:90px">
                <option value="api" ${spec.adapter === "api" ? "selected" : ""}>api</option>
                <option value="cli" ${spec.adapter === "cli" ? "selected" : ""}>cli</option>
                <option value="mock" ${spec.adapter === "mock" ? "selected" : ""}>mock</option>
              </select>
              <input data-l3r-f="provider" value="${esc(spec.provider || "")}" placeholder="provider" ${locked ? "disabled" : ""} style="min-width:95px" />
              <input data-l3r-f="model" value="${esc(spec.model || "")}" placeholder="model" ${locked ? "disabled" : ""} />
              <input data-l3r-f="api_base" value="${esc(spec.api_base || "")}" placeholder="api_base" ${locked ? "disabled" : ""} />
              <input data-l3r-f="api_key_env" value="${esc(spec.api_key_env || "")}" placeholder="api_key_env" ${locked ? "disabled" : ""} style="min-width:110px" />
              ${path === "total_qa" ? `<input data-l3r-f="fallback_model" value="${esc(spec.fallback_model || "")}" placeholder="fallback_model" ${locked ? "disabled" : ""} />` : ""}
              <button type="button" class="quiet-btn btn-xs" data-l3r-test="${esc(path)}">测通</button>
            </div>
          </div>`).join("")}
      </div>
      <div id="l3r-msg" class="gov-note" style="margin-top:8px;"></div>
      <div class="btn-row" style="margin-top:10px;">
        <button type="button" class="primary-btn" id="l3r-save" ${locked ? "disabled" : ""}>保存执行层 AI 阵容</button>
      </div>`;
    backdrop.classList.remove("hidden");

    const buildRosterFromForm = () => {
      const next = JSON.parse(JSON.stringify(aiRoster));
      const modeVal = document.getElementById("l3r-mode").value;
      next.mode = modeVal === "mock" ? "mock" : "live";
      delete next.pool_mode;
      delete next.effective_mode;
      bodyEl.querySelectorAll("[data-l3r-row]").forEach((row) => {
        const p = row.getAttribute("data-l3r-row");
        const patch = {};
        row.querySelectorAll("[data-l3r-f]").forEach((inp) => {
          patch[inp.getAttribute("data-l3r-f")] = inp.value.trim();
        });
        if (p.startsWith("producer:")) {
          const idx = Number(p.split(":")[1]);
          if (next.producers && next.producers[idx]) Object.assign(next.producers[idx], patch);
        } else if (p.startsWith("reviewer:")) {
          const disc = p.split(":")[1];
          if (next.reviewers && next.reviewers[disc]) Object.assign(next.reviewers[disc], patch);
        } else {
          next[p] = { ...(next[p] || {}), ...patch };
        }
      });
      return next;
    };

    bodyEl.querySelectorAll("[data-l3r-test]").forEach((testBtn) => {
      testBtn.addEventListener("click", async () => {
        const msgEl = document.getElementById("l3r-msg");
        const row = testBtn.closest("[data-l3r-row]");
        const rolePath = testBtn.getAttribute("data-l3r-test");
        const spec = {};
        row.querySelectorAll("[data-l3r-f]").forEach((inp) => { spec[inp.getAttribute("data-l3r-f")] = inp.value.trim(); });
        testBtn.disabled = true;
        try {
          const res = await apiPost(`${selection.url}/ai-settings/test`, { role: rolePath, model_spec: spec, ...spec });
          msgEl.textContent = res.ok ? `✓ ${rolePath} 连通正常` : `✕ ${rolePath} 连通失败：${res.error || res.message || JSON.stringify(res)}`;
        } catch (err) {
          msgEl.textContent = `✕ 测试失败：${err.message}`;
        } finally {
          testBtn.disabled = false;
        }
      });
    });

    document.getElementById("l3r-save").onclick = async () => {
      const msgEl = document.getElementById("l3r-msg");
      try {
        const updatedRoster = buildRosterFromForm();
        const res = await apiPost(`${selection.url}/ai-settings`, {
          revision: aiSettingsMeta?.revision ?? 0,
          roster: updatedRoster,
        });
        if (res?.roster) { aiRoster = res.roster; aiSettingsMeta = res; }
        backdrop.classList.add("hidden");
        notice = "已保存执行层 11 角色 AI 阵容";
        render();
      } catch (err) {
        msgEl.textContent = `保存失败：${err.message}`;
      }
    };
  }

  function openLoadHandoffModal() {
    const backdrop = document.getElementById("modal-backdrop");
    const titleEl = document.getElementById("modal-title");
    const bodyEl = document.getElementById("modal-body");
    if (!backdrop || !titleEl || !bodyEl) return;
    titleEl.textContent = "独立执行层 · 加载交接包";
    bodyEl.innerHTML = `
      <div class="form-row"><label>交接包目录（handoff_dir，相对项目根或绝对路径）</label><input id="l3-load-dir" placeholder="如 handoff/my-game/v1.0.0 或 fixtures/handoff/xiyou-nverguo/v1.0.0" /></div>
      <div class="form-row"><label>引擎插件 ID（可选）</label><input id="l3-load-engine" placeholder="如 web-canvas-ts / godot-4-2d" /></div>
      <div id="l3-load-msg" class="gov-note"></div>
      <div class="btn-row"><button type="button" class="primary-btn" id="l3-load-submit">加载项目</button></div>`;
    backdrop.classList.remove("hidden");
    document.getElementById("l3-load-submit").onclick = async () => {
      const hdir = document.getElementById("l3-load-dir").value.trim();
      const eng = document.getElementById("l3-load-engine").value.trim();
      const msgEl = document.getElementById("l3-load-msg");
      if (!hdir) { msgEl.textContent = "请输入 handoff_dir。"; return; }
      try {
        const res = await apiPost("/api/projects/load", { handoff_dir: hdir, ...(eng ? { engine_plugin_id: eng } : {}) });
        backdrop.classList.add("hidden");
        if (typeof refreshProjectsList === "function") await refreshProjectsList();
        if (res?.project_id) {
          open(res.project_id, res.spec_version || null);
        }
      } catch (err) {
        msgEl.textContent = `加载失败：${err.message}`;
      }
    };
  }

  function saveDraft(event) {
    const t = event.target;
    if (t.dataset.feedback) drafts.set(t.dataset.feedback, t.value);
    if (t.dataset.reviewField) {
      if (t.type === "checkbox") {
        drafts.set(t.dataset.reviewField, t.checked ? "1" : "0");
      } else {
        drafts.set(t.dataset.reviewField, t.value);
      }
      if (t.dataset.reviewField === "total:reject_scope") render();
    }
    if (t.dataset.execOpt) {
      const k = t.dataset.execOpt;
      if (k === "max_workers") autorunMaxWorkers = Math.max(1, Math.min(8, Number(t.value) || 2));
      else if (k === "reset_retries") autorunResetRetries = Boolean(t.checked);
      else if (k === "chain_max_groups") chainMaxGroups = Math.max(1, Math.min(20, Number(t.value) || 4));
      else if (k === "chain_max_duration") chainMaxDurationSec = Math.max(60, Number(t.value) || 1800);
      else if (k === "chain_approve_pending") chainApprovePending = Boolean(t.checked);
    }
  }
  board.addEventListener("input", saveDraft);
  board.addEventListener("change", saveDraft);
  board.addEventListener("submit", (event) => {
    if (!event.target.matches("[data-exec-filter]")) return;
    event.preventDefault();
    const fields = new FormData(event.target);
    discipline = fields.get("discipline");
    query = fields.get("query").trim();
    pendingOnly = fields.has("pending");
    render();
  });
  board.addEventListener("click", (event) => {
    const button = event.target.closest("[data-exec-action]");
    if (!button) return;
    const action = button.dataset.execAction;
    if (action === "openexecution") {
      notifyStudio("studio:switch-layer", { layer: "execution", project_id: selection.project });
    } else if (action === "openmodels") {
      notifyStudio("studio:open-models", {});
    } else if (action === "editl3roster") {
      openL3RosterModal();
    } else if (action === "loadhandoff") {
      openLoadHandoffModal();
    } else if (action === "dirty_reverify") {
      selectedGroupId = button.dataset.task;
      void apply("receive", button.dataset.task);
    } else if (action === "g1") {
      if (EXECUTION_ENTRY && IN_STUDIO) {
        notifyStudio("studio:switch-layer", { layer: "orchestrator", project_id: selection.project });
      } else {
        document.querySelector('[data-tab="dag"]')?.click();
        document.querySelector('[data-side="gates"]')?.click();
      }
    } else if (action === "refresh") {
      error = "";
      void refresh(true);
    } else if (action === "preview") {
      void openPreviewModal(
        button.dataset.group,
        button.dataset.task,
        button.dataset.path,
        button.dataset.kind,
        button.dataset.version
      );
    } else if (action === "filtermode") {
      const mode = button.dataset.task;
      pendingOnly = mode === "pending";
      producedOnly = mode === "produced";
      render();
    } else if (action === "autorun" || action === "autorunreview" || action === "autorun_chain") {
      if (busy || !selection) return;
      const currentSel = selection;
      const isChain = action === "autorun_chain";
      const approvePending = isChain ? chainApprovePending : action === "autorun";
      busy = true;
      error = "";
      notice = isChain
        ? `正在执行 R-01 跨组链式自动推进（上限 ${chainMaxGroups} 组 / ${chainMaxDurationSec}s）…`
        : approvePending
        ? "正在自动执行当前产出组（通过全部校验并提交总合流器）…"
        : "正在驱动 AI 执行产出（工程/代码自动校验通过，画面与音频停在主观人工检验）…";
      render();
      const pollAutorunJob = async (ticket) => {
        if (!ticket || !ticket.job_id || (ticket.status !== "queued" && ticket.status !== "running")) {
          return ticket;
        }
        const jobId = ticket.job_id;
        notice = isChain
          ? `已提交 R-01 链式自动推进任务（${jobId.slice(0, 8)}），正在后台跨组执行…`
          : approvePending
          ? `已提交自动执行任务（${jobId.slice(0, 8)}），正在后台推进生产与校验…`
          : `已提交执行产出任务（${jobId.slice(0, 8)}），正在后台运行中…`;
        render();
        const startedAt = Date.now();
        while (Date.now() - startedAt < 25 * 60 * 1000) {
          await new Promise((resolve) => setTimeout(resolve, 1200));
          if (selection !== currentSel) throw new Error("项目已切换，停止等待旧执行任务。");
          const job = await apiGet(`${currentSel.url}/jobs/${encodeURIComponent(jobId)}`);
          if (job.status === "queued" || job.status === "running") {
            const elapsedSec = Math.max(1, Math.round((Date.now() - startedAt) / 1000));
            notice = `后台执行任务运行中（${jobId.slice(0, 8)} · ${elapsedSec}s）…`;
            void refresh();
            render();
            continue;
          }
          if (job.result && typeof job.result === "object") {
            if (job.status === "failed" && job.error_code && !job.result.stopped_reason && !(job.result.errors || []).length) {
              return { ...job.result, stopped_reason: job.error_code };
            }
            return job.result;
          }
          if (job.status === "failed") {
            throw new Error(`后台执行失败（${job.error_code || "ERR_AUTORUN_FAILED"}）`);
          }
          return job;
        }
        throw new Error("等待后台执行任务超时，请刷新页面查看最新进度。");
      };
      const reqUrl = isChain ? `${currentSel.url}/autorun_chain` : `${currentSel.url}/autorun`;
      const reqBody = isChain
        ? {
            max_groups: chainMaxGroups,
            max_duration_sec: chainMaxDurationSec,
            approve_pending: approvePending,
            max_workers: autorunMaxWorkers,
            command_id: globalThis.crypto?.randomUUID?.() || `chain-${Date.now()}`,
          }
        : {
            group_id: button.dataset.task || selectedGroupId || undefined,
            approve_pending: approvePending,
            max_workers: autorunMaxWorkers,
            reset_retries: autorunResetRetries,
          };
      void apiPost(reqUrl, reqBody)
        .then(pollAutorunJob)
        .then(async (res) => {
          if (res.snapshot) snapshot = res.snapshot;
          else await refresh(true);
          if (res.group_id && snapshot?.groups?.[res.group_id]) selectedGroupId = res.group_id;
          await refreshAux(currentSel);
          const errs = Array.isArray(res.errors) ? res.errors : [];
          const errSummary = errs
            .map((e) => `${e.task_id ? `[${e.task_id}] ` : ""}${e.action || ""}: ${e.message || e.error_code || "失败"}`)
            .join("；");
          const stopMsg = res.stopped_reason || "";
          const stepCount = (res.steps || []).length;

          if (isChain) {
            const doneG = Array.isArray(res.groups_completed) ? res.groups_completed : [];
            notice = `R-01 链式推进结束：完成 ${doneG.length} 组${doneG.length ? `（${doneG.join("、")}）` : ""}${stopMsg ? ` · 停止原因：${stopMsg}` : ""}`;
            if (errSummary) error = errSummary;
          } else if (res.delivered) {
            error = "";
            notice = `已完成 ${res.group_id} 自动产出并提交总合流器！正在同步至第二层…`;
            try {
              const syncResp = await fetch(`/orchestrator/api/projects/${encodeURIComponent(selection.project)}/execution/sync`, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: "{}",
              });
              if (syncResp.ok) {
                notice = `已完成 ${res.group_id} 自动产出、提交总合流器并已同步至第二层编排器！`;
              } else {
                notice = `已完成 ${res.group_id} 自动产出并提交总合流器，但通知第二层同步返回 HTTP ${syncResp.status}，请到第二层手动点击同步。`;
              }
            } catch (_) {
              notice = `已完成 ${res.group_id} 自动产出并提交总合流器，请前往第二层点击同步！`;
            }
          } else if (stopMsg || errSummary) {
            notice = stepCount ? `已推进 ${stepCount} 步后中断，请查看下方具体原因。` : "";
            error = [stopMsg, errSummary].filter(Boolean).join(" | ");
          } else if (!approvePending) {
            const curGrp = snapshot?.groups?.[res.group_id || selectedGroupId];
            const pendingList = Object.values(curGrp?.items || {}).filter((it) => it.state === "PENDING_GOD");
            if (pendingList.length) {
              notice = `已完成生产（共 ${stepCount} 步），当前有 ${pendingList.length} 项主观产出（美术/音频）停在「待你检验」，请在下方看图听音后批准或退回。`;
            } else if (stepCount === 0) {
              error = `本组当前无可推进步骤（可能存在未通过初审的子项，请展开下方子项查看详细体检/审校意见）。`;
              notice = "";
            } else {
              notice = `已完成本组生产与自动校验（共 ${stepCount} 步），无需人工审批项，可点击右侧「打包待交付 / 提交总合流器」或「⚡ 自动通过并提交总合流器」。`;
            }
          } else if (stepCount === 0) {
            error = `未能自动推进（共 0 步），请查看下方任务项的初审驳回原因或前置依赖。`;
            notice = "";
          } else {
            notice = `已推进 ${stepCount} 步执行操作`;
          }
          emitL3Summary();
        })
        .catch((err) => {
          notice = "";
          error = err.message;
        })
        .finally(() => {
          busy = false;
          render();
        });
    } else if (action === "select") {
      selectedGroupId = button.dataset.task;
      render();
    } else {
      void apply(action, button.dataset.task);
    }
  });
  if (typeof globalThis !== "undefined") {
    globalThis.__executionUiTruth__ = {
      normalizeVerificationResult,
      renderVerificationCheckRow,
      renderVerificationChecks,
      verificationModeHint,
      renderEvidence,
      renderTotalIntegration,
      TOTAL_STATE_LABELS,
      TOTAL_PACKAGE_LABELS,
    };
  }
  return { open, close, sync, refresh: () => refresh(true) };
})();
