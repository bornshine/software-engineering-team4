const STAGES = [
  { id: "DEV_STAGE_1", title: "阶段 1 · 工程搭建", sub: "基础架构" },
  { id: "DEV_STAGE_2", title: "阶段 2 · 并行制作", sub: "分项生产" },
  { id: "DEV_STAGE_3", title: "阶段 3 · 模块整合", sub: "联合测试" },
  { id: "DEV_STAGE_4", title: "阶段 4 · 终验发布", sub: "验收封版" },
];

const ROLES = [
  { id: "ROLE_TECH_LEAD", label: "技术架构", sub: "工程与整合", suit: "★" },
  { id: "ROLE_SYS_DEV", label: "系统程序", sub: "玩法逻辑", suit: "⬡" },
  { id: "ROLE_NARRATIVE", label: "剧情叙事", sub: "文案与对白", suit: "✦" },
  { id: "ROLE_ART_2D", label: "2D 美术", sub: "视觉与素材", suit: "◈" },
  { id: "ROLE_AUDIO", label: "音频音效", sub: "音乐与音效", suit: "♪" },
  { id: "ROLE_QA_INTEG", label: "质量验收", sub: "测试与把关", suit: "◎" },
];

const PROJECT_STATE_ZH = {
  LOADED: "待启动",
  AWAITING_TECH_CONFIRM: "待确认方案",
  RUNNING: "制作中",
  PAUSED: "已暂停",
  AWAITING_RELEASE: "待发布封版",
  RELEASED: "已完成",
  APPLYING_DELTA: "更新版本中",
};

const TASK_STATE_ZH = {
  PENDING: "排队中",
  READY: "就绪",
  RUNNING: "制作中",
  VERIFYING: "验收中",
  SUCCEEDED: "已完成",
  FAILED: "失败",
  WAITING_DECISION: "待确认",
  SKIPPED: "已跳过",
  BLOCKED: "受阻",
  CANCELLED: "已取消",
};

const DECISION_KIND_ZH = {
  REQUIREMENT_DEFECT: "需求偏差",
  SPOT_CHECK: "人工抽检",
  SCENARIO_DISPUTE: "验收标准存在分歧",
  RETRY_EXHAUSTED: "多次尝试未通过",
  WRITE_VIOLATION: "文件修改超出范围",
  UPSTREAM_SUSPECT: "疑似上游模块问题",
};

const DELTA_TAG_ZH = {
  REUSED: "已复用",
  DIRTY: "需更新",
  ADDED: "新增",
  DEPRECATED: "已移除",
};

const ROLE_LABEL_ZH = Object.fromEntries(ROLES.map((r) => [r.id, r.label]));
const STAGE_LABEL_ZH = Object.fromEntries(STAGES.map((s) => [s.id, s.title]));

function taskStateLabel(state) {
  return TASK_STATE_ZH[state] || state;
}

const PROJECT_STATES = [
  "LOADED",
  "AWAITING_TECH_CONFIRM",
  "RUNNING",
  "PAUSED",
  "AWAITING_RELEASE",
  "RELEASED",
  "APPLYING_DELTA",
];

let projectsMeta = [];
let fixturesMeta = [];
let enginePluginsMeta = [];
let executionOverview = null;
let currentProjectId = null;
let sessionData = null;
let concurrencyMap = {};
let isMockMode = true;
let selectedTaskId = null;
let selectedTaskDetail = null;
let edgeMode = "all"; // all | focus | critical
let eventSource = null;
let sseEvents = [];

function esc(val) {
  return String(val ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function showToast(msg, kind = "ok") {
  const box = document.getElementById("toast-container");
  const el = document.createElement("div");
  el.className = `toast toast-${kind}`;
  el.textContent = msg;
  box.appendChild(el);
  setTimeout(() => el.remove(), 4500);
}

const EXECUTION_ENTRY = window.location.pathname.startsWith("/execution/");
const API_BASE = EXECUTION_ENTRY ? "/execution" : window.location.pathname.startsWith("/orchestrator/") ? "/orchestrator" : "";
const IN_STUDIO = window.parent !== window && Boolean(API_BASE);
const EXECUTION_SUMMARY = IN_STUDIO && !EXECUTION_ENTRY;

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

function emitL2State() {
  if (!IN_STUDIO) return;
  if (EXECUTION_ENTRY) {
    notifyStudio("studio:l3-state", { project_id: sessionData?.project_id || currentProjectId });
    return;
  }
  const s = sessionData;
  const tasks = Object.values(s?.tasks || {});
  const waitingTasks = tasks.filter((t) => t.state === "WAITING_DECISION").length;
  const projGate = s && (s.project_state === "AWAITING_TECH_CONFIRM" || s.project_state === "AWAITING_RELEASE") ? 1 : 0;
  notifyStudio("studio:l2-state", {
    project_id: s?.project_id || currentProjectId || null,
    spec_version: s?.spec_version || null,
    project_state: s?.project_state || null,
    progress_cp: s?.cpm?.progress_cp ?? 0,
    pending_gates: waitingTasks + projGate,
    change_requests_count: (s?.change_requests || []).length,
    projects_count: projectsMeta.length,
  });
}

async function apiGet(url) {
  const resp = await fetch(withApiBase(url));
  const data = await resp.json();
  if (!resp.ok) {
    const fields = data.details?.fields?.map(({ loc, msg }) => `${loc.join(".")} ${msg}`).join(" · ");
    throw new Error(`[${data.error_code || resp.status}] ${data.message || "请求失败"}${fields ? ` ${fields}` : ""}`);
  }
  return data;
}

async function apiPost(url, payload = {}) {
  const resp = await fetch(withApiBase(url), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  const data = await resp.json();
  if (!resp.ok) {
    const fields = data.details?.fields?.map(({ loc, msg }) => `${loc.join(".")} ${msg}`).join(" · ");
    throw new Error(`[${data.error_code || resp.status}] ${data.message || "请求失败"}${fields ? ` ${fields}` : ""}`);
  }
  return data;
}

async function studioPost(url, payload = {}) {
  const resp = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  const data = await resp.json();
  if (!resp.ok) {
    throw new Error(`[${data.error_code || resp.status}] ${data.message || "操作请求失败"}`);
  }
  return data;
}

async function loadEnginePlugins() {
  try {
    const res = await fetch(IN_STUDIO ? "/api/studio/engine-plugins?probe=0" : withApiBase("/api/engine-plugins"));
    if (!res.ok) return;
    const data = await res.json();
    enginePluginsMeta = (data.plugins || []).filter((p) => p.enabled !== false);
  } catch {
    enginePluginsMeta = [];
  }
}

async function bootstrap() {
  if (IN_STUDIO) document.body.classList.add("in-studio");
  bindStaticEvents();
  await Promise.all([refreshProjectsList(), loadEnginePlugins()]);
  if (EXECUTION_ENTRY) {
    document.body.classList.add("execution-only");
    document.title = "产出验收 · 游策工作台";
    const bt = document.querySelector(".brand-title");
    if (bt) bt.textContent = "产出验收";
    const target = new URLSearchParams(window.location.search).get("project");
    if (target && projectsMeta.some(({ project_id }) => project_id === target)) {
      currentProjectId = target;
      document.getElementById("project-select").value = target;
    } else if (projectsMeta.length > 0 && !currentProjectId) {
      currentProjectId = projectsMeta[0].project_id;
    }
    const execToolsEl = document.getElementById("execution-tools");
    if (execToolsEl) execToolsEl.hidden = true;
    document.querySelector('[data-tab="execution"]')?.click();
    if (currentProjectId) {
      executionBoard.open(currentProjectId, null);
      executionChecks.sync(currentProjectId);
    }
    emitL2State();
    return;
  }
  const execToolsEl = document.getElementById("execution-tools");
  if (execToolsEl) execToolsEl.hidden = true;
  if (projectsMeta.length > 0 && !currentProjectId) {
    currentProjectId = projectsMeta[0].project_id;
  }
  if (currentProjectId) {
    await refreshSession();
    connectSSE(currentProjectId);
  }
}

async function refreshProjectsList() {
  const res = await apiGet("/api/projects");
  projectsMeta = res.projects || [];
  fixturesMeta = res.fixtures || [];
  concurrencyMap = res.concurrency || {};
  isMockMode = Boolean(res.mock_mode);

  const pSel = document.getElementById("project-select");
  pSel.innerHTML = projectsMeta
    .map((p) => `<option value="${esc(p.project_id)}">${esc(p.project_id)}</option>`)
    .join("");
  if (currentProjectId) pSel.value = currentProjectId;

  const fSel = document.getElementById("fixture-select");
  fSel.innerHTML = fixturesMeta
    .map((f) => `<option value="${esc(f.path)}">${esc(f.label)}</option>`)
    .join("");
  if (fixturesMeta.length > 1) {
    fSel.value = fixturesMeta[fixturesMeta.length - 1].path;
  }
}

async function refreshSession() {
  if (!currentProjectId) return;
  if (EXECUTION_ENTRY) {
    executionBoard.open(currentProjectId, null);
    executionChecks.sync(currentProjectId);
    emitL2State();
    return;
  }
  const res = await apiGet(`/api/projects/${encodeURIComponent(currentProjectId)}/session`);
  sessionData = res.session;
  concurrencyMap = res.concurrency || concurrencyMap;
  isMockMode = Boolean(res.mock_mode);
  sseEvents = res.events_tail || [];
  try {
    executionOverview = await apiGet(`/api/projects/${encodeURIComponent(currentProjectId)}/execution`);
  } catch {
    executionOverview = null;
  }

  const taskIds = Object.keys(sessionData.tasks || {});
  if (!selectedTaskId || !sessionData.tasks[selectedTaskId]) {
    const waiting = taskIds.find((tid) => sessionData.tasks[tid].state === "WAITING_DECISION");
    selectedTaskId = waiting || taskIds[0] || null;
  }
  if (selectedTaskId) {
    try {
      selectedTaskDetail = await apiGet(
        `/api/projects/${encodeURIComponent(currentProjectId)}/tasks/${encodeURIComponent(selectedTaskId)}`
      );
    } catch {
      selectedTaskDetail = null;
    }
  }
  renderAll();
  executionBoard.sync(currentProjectId, sessionData.spec_version);
  executionChecks.sync(currentProjectId);
}

function connectSSE(projectId) {
  if (EXECUTION_ENTRY) return;
  if (eventSource) {
    eventSource.close();
    eventSource = null;
  }
  const lastSeq = sseEvents.length ? sseEvents[sseEvents.length - 1].seq : 0;
  eventSource = new EventSource(
    withApiBase(`/api/projects/${encodeURIComponent(projectId)}/events/stream?since_seq=${lastSeq}`)
  );
  const onAnyEvent = (ev) => {
    try {
      const obj = JSON.parse(ev.data);
      sseEvents.push(obj);
      if (sseEvents.length > 80) sseEvents.shift();
      refreshSession();
    } catch {
      /* ignore keepalive */
    }
  };
  [
    "PROJECT_LOADED",
    "SESSION_RECOVERED",
    "DELTA_UPGRADE_APPLIED",
    "GATE_G1_CONFIRMED",
    "GATE_G2_DECIDED",
    "GATE_G3_CR_EXPORTED",
    "GATE_G4_RELEASED",
    "GATE_G4_REJECTED",
    "SCENARIO_AUTHORED",
    "E1_GROUP_DISPATCHED",
    "E8_DELIVERY_RECEIVED",
    "E8_PACKAGE_ACCEPTED",
    "E8_PACKAGE_REJECTED",
    "E8_MILESTONE_ACTIVE",
    "QA_FINAL_COMPLETED",
    "PROJECT_STATE_CHANGED",
    "RUNNING_TASKS_CANCELLED",
    "BUDGET_EXHAUSTED",
    "ORCHESTRATOR_ERROR",
  ].forEach((name) => eventSource.addEventListener(name, onAnyEvent));
}

function renderAll() {
  if (!sessionData) return;
  renderHeader();
  renderKpis();
  renderDag();
  renderGantt();
  renderDeltaView();
  renderInternalsView();
  renderSideGates();
  renderTaskDetail();
  emitL2State();
}

function renderHeader() {
  const s = sessionData;
  document.getElementById("mode-pill").textContent = isMockMode ? "仿真" : "实时";
  document.getElementById("hdr-project-id").textContent = s.project_id;
  document.getElementById("hdr-spec-version").textContent = s.spec_version;
  document.getElementById("hdr-parent-version").textContent = s.parent_version || "首版";
  document.getElementById("hdr-scope-tier").textContent = s.scope_tier;
  document.getElementById("hdr-lead-pillars").textContent = (s.lead_pillars || []).join(" · ");
  document.getElementById("hdr-project-state").textContent = PROJECT_STATE_ZH[s.project_state] || s.project_state;

  const wBtn = document.getElementById("btn-warnings");
  const warns = s.warnings || [];
  if (warns.length > 0) {
    wBtn.classList.remove("hidden");
    document.getElementById("hdr-warnings-count").textContent = String(warns.length);
  } else {
    wBtn.classList.add("hidden");
  }
  document.getElementById("warnings-drawer").innerHTML = warns.map((w) => `<div>• ${esc(w)}</div>`).join("");
}

function renderKpis() {
  const cpm = sessionData.cpm || {};
  const b = sessionData.budget || {};
  const tasks = Object.values(sessionData.tasks || {});
  const waitingTasks = tasks.filter((t) => t.state === "WAITING_DECISION");
  const pendingProjectGates =
    sessionData.project_state === "AWAITING_TECH_CONFIRM" || sessionData.project_state === "AWAITING_RELEASE" ? 1 : 0;
  const totalGates = waitingTasks.length + pendingProjectGates;

  document.getElementById("kpi-cp-pct").textContent = `${cpm.progress_cp ?? 0}%`;
  document.getElementById("kpi-cp-bar").style.width = `${Math.min(100, cpm.progress_cp ?? 0)}%`;
  document.getElementById("kpi-cp-detail").textContent = `预计耗时：${cpm.cp_length_hours ?? 0}h`;

  document.getElementById("kpi-all-pct").textContent = `${cpm.progress_all ?? 0}%`;
  document.getElementById("kpi-all-bar").style.width = `${Math.min(100, cpm.progress_all ?? 0)}%`;
  const doneCount = tasks.filter((t) => t.state === "SUCCEEDED").length;
  document.getElementById("kpi-all-detail").textContent = `已完成 ${doneCount} / ${tasks.length} 项任务`;

  const costPct = b.cost_cap > 0 ? Math.min(100, (b.cost_used / b.cost_cap) * 100) : 0;
  document.getElementById("kpi-budget-cost").textContent = `$${Number(b.cost_used || 0).toFixed(2)}`;
  document.getElementById("kpi-budget-bar").style.width = `${costPct}%`;
  document.getElementById("kpi-budget-calls").textContent = `已调用 ${b.calls_used || 0} 次`;

  document.getElementById("kpi-gate-count").textContent = `${totalGates} 项`;
  document.querySelector(".kpi-gates")?.classList.toggle("gold-card", totalGates > 0);
  document.getElementById("side-gate-badge").textContent = String(totalGates);
  document.getElementById("btn-quick-g1").classList.toggle("hidden", sessionData.project_state !== "AWAITING_TECH_CONFIRM");
  document.getElementById("btn-quick-g4").classList.toggle("hidden", sessionData.project_state !== "AWAITING_RELEASE");
}

function renderDag() {
  const wrap = document.getElementById("dag-canvas-wrap");
  const tasks = Object.values(sessionData.tasks || {});
  const edges = sessionData.edges || [];
  const mainSet = new Set((sessionData.cpm && sessionData.cpm.main_path) || []);

  let html = `<div class="dag-board" id="dag-board"><svg class="dag-svg" id="dag-svg"></svg><div class="dag-grid">`;
  html += `<div class="stage-hdr">负责模块<small>分工方向</small></div>`;
  for (const st of STAGES) {
    html += `<div class="stage-hdr">${esc(st.title)}<small>${esc(st.sub)}</small></div>`;
  }

  for (const role of ROLES) {
    html += `<div class="lane-hdr"><div class="lane-title-row"><span class="lane-suit" aria-hidden="true">${esc(role.suit || "◆")}</span><span>${esc(role.label)}</span></div><small>${esc(role.sub)}</small></div>`;
    for (const st of STAGES) {
      const cellTasks = tasks
        .filter((t) => t.role === role.id && t.dev_stage === st.id)
        .sort((a, b) => a.task_id.localeCompare(b.task_id));
      html += `<div class="lane-cell">`;
      for (const t of cellTasks) {
        const isSel = t.task_id === selectedTaskId;
        const isCp = mainSet.has(t.task_id);
        const cls = ["task-node", isSel ? "selected" : "", isCp ? "critical" : ""].join(" ");
        const deltaHtml = t.delta_tag ? `<span class="tag-delta tag-${esc(t.delta_tag)}">${esc(DELTA_TAG_ZH[t.delta_tag] || t.delta_tag)}</span>` : "";
        const skipHtml = t.state === "SKIPPED" ? `<span>${t.skip?.waiver ? "已跳过" : "已阻断"}</span>` : "";
        html += `
          <div class="${cls}" data-task-id="${esc(t.task_id)}">
            <div class="node-top">
              <span class="node-id">${esc(t.task_id)}</span>
              <span class="node-pill st-${esc(t.state)}">${esc(taskStateLabel(t.state))}</span>
            </div>
            <div class="node-title" title="${esc(t.title)}">${esc(t.title)}</div>
            <div class="node-foot">
              <span>${esc(t.priority)} · 约 ${t.estimate_hours}${t.delay_hours > 0 ? `+${t.delay_hours}` : ""}h</span>
              ${deltaHtml}${skipHtml}
            </div>
          </div>`;
      }
      html += `</div>`;
    }
  }
  html += `</div></div>`;
  wrap.innerHTML = html;

  wrap.querySelectorAll(".task-node").forEach((el) => {
    el.addEventListener("click", () => selectTask(el.getAttribute("data-task-id")));
    el.addEventListener("pointermove", (ev) => {
      const rect = el.getBoundingClientRect();
      const x = ((ev.clientX - rect.left) / Math.max(1, rect.width)) * 100;
      const y = ((ev.clientY - rect.top) / Math.max(1, rect.height)) * 100;
      el.style.setProperty("--mx", `${x.toFixed(1)}%`);
      el.style.setProperty("--my", `${y.toFixed(1)}%`);
    });
  });

  requestAnimationFrame(() => drawDagEdges(edges, mainSet));
}

function drawDagEdges(edges, mainSet) {
  const board = document.getElementById("dag-board");
  const svg = document.getElementById("dag-svg");
  if (!board || !svg) return;

  const bRect = board.getBoundingClientRect();
  svg.setAttribute("width", String(board.scrollWidth));
  svg.setAttribute("height", String(board.scrollHeight));

  const nodeCoords = {};
  board.querySelectorAll(".task-node").forEach((el) => {
    const r = el.getBoundingClientRect();
    nodeCoords[el.getAttribute("data-task-id")] = {
      left: r.left - bRect.left,
      right: r.right - bRect.left,
      top: r.top - bRect.top,
      height: r.height,
    };
  });

  const filtered = edges.filter(([u, v]) => {
    if (edgeMode === "focus" && selectedTaskId) return u === selectedTaskId || v === selectedTaskId;
    if (edgeMode === "critical") return mainSet.has(u) && mainSet.has(v);
    return true;
  });

  const outCount = {};
  const outIdx = {};
  const inCount = {};
  const inIdx = {};
  for (const [u, v] of filtered) {
    outCount[u] = (outCount[u] || 0) + 1;
    inCount[v] = (inCount[v] || 0) + 1;
  }

  let pathsHtml = "";
  filtered.forEach(([u, v], idx) => {
    const a = nodeCoords[u];
    const b = nodeCoords[v];
    if (!a || !b) return;

    const oi = outIdx[u] || 0;
    outIdx[u] = oi + 1;
    const ii = inIdx[v] || 0;
    inIdx[v] = ii + 1;

    const sy = a.top + ((oi + 1) / (outCount[u] + 1)) * a.height;
    const ty = b.top + ((ii + 1) / (inCount[v] + 1)) * b.height;
    const sx = a.right;
    const tx = b.left;
    const laneOffset = ((idx % 5) - 2) * 8;
    const midX = sx + Math.max(20, (tx - sx) * 0.5) + laneOffset;
    const d = `M ${sx} ${sy} L ${midX} ${sy} L ${midX} ${ty} L ${tx} ${ty}`;
    const isCp = mainSet.has(u) && mainSet.has(v);

    pathsHtml += `
      <g class="dag-edge-group">
        <title>${esc(u)} → ${esc(v)}</title>
        <path class="dag-edge-hit" d="${d}"></path>
        <path class="dag-edge-line ${isCp ? "is-critical" : ""}" d="${d}"></path>
      </g>`;
  });
  svg.innerHTML = pathsHtml;
}

function renderGantt() {
  const box = document.getElementById("gantt-container");
  const tasks = Object.values(sessionData.tasks || {}).sort((a, b) => a.es - b.es || a.task_id.localeCompare(b.task_id));
  const maxSpan = Math.max(1, sessionData.cpm?.cp_length_hours || 1, ...tasks.map((t) => t.ef + t.slack + t.resource_wait_hours));

  let html = "";
  for (const t of tasks) {
    const leftPct = (t.es / maxSpan) * 100;
    const basePct = (t.estimate_hours / maxSpan) * 100;
    const delayPct = (t.delay_hours / maxSpan) * 100;
    const slackLeftPct = (t.ef / maxSpan) * 100;
    const slackPct = (t.slack / maxSpan) * 100;
    const waitLeftPct = Math.max(0, leftPct - (t.resource_wait_hours / maxSpan) * 100);
    const waitPct = (t.resource_wait_hours / maxSpan) * 100;
    const barCls = t.on_main_critical_path ? "gantt-bar-cp" : "gantt-bar-base";

    html += `
      <div class="gantt-row" data-task-id="${esc(t.task_id)}">
        <div class="gantt-id-cell"><strong>${esc(t.task_id)}</strong><span class="state-pill st-${esc(t.state)}">${esc(taskStateLabel(t.state))}</span></div>
        <div class="gantt-track">
          ${t.resource_wait_hours > 0 ? `<div class="gantt-wait" style="left:${waitLeftPct}%;width:${waitPct}%" title="排队等待 ${t.resource_wait_hours}h"></div>` : ""}
          <div class="gantt-bar ${barCls}" style="left:${leftPct}%;width:${basePct}%"></div>
          ${t.delay_hours > 0 ? `<div class="gantt-bar gantt-bar-delay" style="left:${leftPct + basePct}%;width:${delayPct}%"></div>` : ""}
          ${t.slack > 0 ? `<div class="gantt-slack" style="left:${slackLeftPct}%;width:${slackPct}%"></div>` : ""}
        </div>
        <div class="gantt-meta">第 ${t.es}–${t.ef}h${t.slack > 0 ? ` · 缓冲 ${t.slack}h` : ""}${t.resource_wait_hours > 0 ? ` · 等待 ${t.resource_wait_hours}h` : ""}</div>
      </div>`;
  }
  box.innerHTML = html || `<div class="empty-tip">暂无任务数据。</div>`;
  box.querySelectorAll(".gantt-row").forEach((el) => {
    el.addEventListener("click", () => selectTask(el.getAttribute("data-task-id")));
  });
}

function renderDeltaView() {
  const box = document.getElementById("delta-container");
  const hist = sessionData.delta_history || [];
  const crs = sessionData.change_requests || [];
  const tombs = sessionData.tombstones || [];

  let html = `<div class="card-grid">`;
  if (hist.length > 0) {
    const latest = hist[hist.length - 1];
    html += `
      <div class="info-card">
        <h4>最近版本更新：${esc(latest.from_version)} → ${esc(latest.to_version)}</h4>
        <div>直接复用：<strong>${latest.reused_ids.length}</strong> 项任务</div>
        <div>需要重做：<strong>${latest.dirty_ids.length}</strong> 项任务</div>
        <div>新增：<strong>${latest.added_ids.length}</strong> | 移除：<strong>${latest.deprecated_ids.length}</strong></div>
        <div class="saved-hours">节省预计工时：<strong class="num">${latest.saved_estimate_hours} h</strong></div>
      </div>`;
  } else {
    html += `
      <div class="info-card">
        <h4>当前为首个版本</h4>
        <div style="color:var(--text-muted)">如需对局部玩法、文案或美术进行调整，可点击顶部「提出修改」发起定向改动，系统会自动复用未受影响的任务。</div>
      </div>`;
  }
  html += `
    <div class="info-card">
      <h4>修改申请 (${crs.length})</h4>
      ${crs.map((c) => `<div>• <code>${esc(c.request_id)}</code> → ${esc(c.impacted_req_ids.join("、"))}</div>`).join("") || `<div style="color:var(--text-muted)">暂无修改记录</div>`}
    </div>
    <div class="info-card">
      <h4>已移除内容 (${tombs.length})</h4>
      ${tombs.map((tb) => `<div>• <code>${esc(tb.req_id)}</code>（于 ${esc(tb.deprecated_in)} 移除）</div>`).join("") || `<div style="color:var(--text-muted)">暂无移除内容</div>`}
    </div>
  </div>`;

  const tasks = Object.values(sessionData.tasks || {});
  html += `<table class="data-table"><thead><tr><th>任务</th><th>状态</th><th>变更标记</th><th>所属版本</th></tr></thead><tbody>`;
  for (const t of tasks) {
    html += `<tr><td><strong>${esc(t.task_id)}</strong> ${esc(t.title)}</td><td>${esc(taskStateLabel(t.state))}</td><td>${esc(DELTA_TAG_ZH[t.delta_tag] || t.delta_tag || "—")}</td><td>${esc(t.produced_in_version || "—")}</td></tr>`;
  }
  html += `</tbody></table>`;
  box.innerHTML = html;
}

function renderInternalsView() {
  const box = document.getElementById("internals-container");
  const tasks = Object.values(sessionData.tasks || {});
  const runningByRole = {};
  for (const t of tasks) {
    if (t.state === "RUNNING") runningByRole[t.role] = (runningByRole[t.role] || 0) + 1;
  }

  let html = `<div class="info-card" style="margin-bottom:10px">
    <h4>项目级状态机 (§3.2)</h4>
    <div class="fsm-strip">`;
  for (const st of PROJECT_STATES) {
    html += `<div class="fsm-node ${sessionData.project_state === st ? "active" : ""}">${esc(st)}</div>`;
  }
  html += `</div></div>`;

  html += `<div class="card-grid">`;
  html += `<div class="info-card"><h4>工种并发槽占用</h4>`;
  for (const r of ROLES) {
    const cap = concurrencyMap[r.id] || 1;
    const used = runningByRole[r.id] || 0;
    html += `<div class="slot-row"><span>${esc(r.suit || "◆")} ${esc(r.label)}</span><strong>${used} / ${cap}</strong></div>`;
  }
  html += `</div>`;

  const commits = [...(sessionData.git_commits || [])].reverse().slice(0, 12);
  html += `<div class="info-card"><h4>沙箱 Git 审计提交 (${sessionData.git_sync_pending ? "待同步" : "已同步"})</h4>`;
  html += commits.map((c) => `<div style="margin:3px 0"><code>${esc(c.commit_hash)}</code> ${esc(c.message)}</div>`).join("") || "暂无提交";
  html += `</div></div>`;

  const recentEvents = [...sseEvents].reverse().slice(0, 25);
  html += `<div class="info-card"><h4>实时 SSE 审计事件流 (最新 ${recentEvents.length} 条)</h4>
    <table class="data-table"><thead><tr><th>Seq</th><th>事件类型</th><th>任务</th><th>时间</th></tr></thead><tbody>`;
  for (const ev of recentEvents) {
    html += `<tr><td>#${ev.seq}</td><td><code>${esc(ev.event_type)}</code></td><td>${esc(ev.task_id || "-")}</td><td>${esc(ev.occurred_at)}</td></tr>`;
  }
  html += `</tbody></table></div>`;
  box.innerHTML = html;
}

function renderSideGates() {
  const box = document.getElementById("gates-todo-box");
  let html = "";

  if (sessionData.project_state === "AWAITING_TECH_CONFIRM") {
    const tp = sessionData.tech_profile || {};
    const curPlugin = tp.engine_plugin_id || "web-canvas-ts";
    const pluginOpts = (enginePluginsMeta.length
      ? enginePluginsMeta
      : [{ plugin_id: "web-canvas-ts", manifest: { name: "Web HTML5 / TypeScript (默认内置)", default_platform: "web", default_language: "typescript", default_render: "canvas2d" } }]
    )
      .map(
        (p) =>
          `<option value="${esc(p.plugin_id)}" ${p.plugin_id === curPlugin ? "selected" : ""}>${esc(p.manifest?.name || p.plugin_id)}</option>`
      )
      .join("");
    html += `
      <div class="gate-card">
        <h4>G1 · 游戏引擎与技术方案确认</h4>
        <div class="form-row">
          <label>游戏引擎插件</label>
          <select id="g1-engine-plugin" onchange="onG1PluginChange(this.value)">${pluginOpts}</select>
        </div>
        <div class="form-row"><label>目标平台 / 语言 / 渲染方式</label>
          <input id="g1-platform" value="${esc(tp.platform || "web")}" />
          <input id="g1-lang" value="${esc(tp.language || "typescript")}" />
          <input id="g1-render" value="${esc(tp.render || "canvas2d")}" />
        </div>
        <div class="btn-row">
          <button class="primary-btn" onclick="submitG1()">✦ 确认方案并启动编排</button>
        </div>
      </div>`;
  }

  // 待接收 / 待激活的第三层 E8 交付包
  const dispatchedMap = executionOverview?.dispatched || {};
  const pendingDeliveries = executionOverview?.pending_deliveries || [];
  for (const gid of pendingDeliveries) {
    html += `
      <div class="gate-card">
        <h4>E8 交付待独立验收 · ${esc(gid)}</h4>
        <div style="color:var(--text-sub)">第三层已完成该组产物打包交付，点击下方运行 L1 + 场景回放 + L2 独立 QA 验收。</div>
        <div class="btn-row">
          <button class="primary-btn btn-xs" onclick="receiveE8Group('${esc(gid)}')">运行独立验收</button>
        </div>
      </div>`;
  }
  for (const [gid, rec] of Object.entries(dispatchedMap)) {
    if (rec.status === "TECH_ACCEPTED") {
      html += `
        <div class="gate-card">
          <h4>里程碑待批准合入主分支 · ${esc(gid)}</h4>
          <div style="color:var(--ok)">独立验收已通过，批准后将激活该里程碑并解锁下游制作组。</div>
          <div class="btn-row">
            <button class="primary-btn btn-xs" onclick="activateMilestoneGroup('${esc(gid)}')">批准合入并解锁下游</button>
          </div>
        </div>`;
    }
  }

  if (sessionData.project_state === "AWAITING_RELEASE") {
    const manuals = sessionData.manual_required_items || [];
    const waived = sessionData.cpm?.waived_tasks || [];
    const warns = sessionData.warnings || [];
    html += `
      <div class="gate-card">
        <h4>最终发布确认</h4>
        <div>人工核查项：${manuals.length ? manuals.map(esc).join("；") : "无"}</div>
        <div>已跳过任务：${waived.length ? waived.map(esc).join("、") : "无"}</div>
        <div>待关注提示：${warns.length} 条</div>
        <div class="form-row"><label>如需退回修改，填写任务编号（逗号分隔）</label><input id="g4-reject-ids" placeholder="如 SYS-002" /></div>
        <div class="btn-row">
          <button class="primary-btn" onclick="submitG4('sign_release')">确认发布封版</button>
          <button class="btn btn-warn" onclick="submitG4('reject_tasks')">退回指定任务</button>
        </div>
      </div>`;
  }

  const waiting = Object.values(sessionData.tasks || {}).filter((t) => t.state === "WAITING_DECISION");
  for (const t of waiting) {
    const suspects = Array.isArray(t.suspect_upstream_ids) ? t.suspect_upstream_ids : [];
    const canBounceUpstream =
      t.kind === "INTEG" || t.kind === "QA_FINAL" || suspects.length > 0;
    const defaultUpstreams = suspects.length
      ? suspects
      : (t.depends_on || []).filter((d) => d.startsWith("SYS-") || d.startsWith("TECH-"));

    html += `<div class="gate-card">
      <h4>${t.decision_kind === "REQUIREMENT_DEFECT" ? "需求调整确认" : "任务异常处理"} · ${esc(t.task_id)}</h4>
      <div>触发原因：<strong>${esc(DECISION_KIND_ZH[t.decision_kind] || t.decision_kind || "需要确认")}</strong></div>
      ${suspects.length ? `<div style="margin-top:4px;color:var(--warn)">疑似受上游影响：<code>${esc(suspects.join("、"))}</code></div>` : ""}
      <div class="form-row"><label>处理说明或修改建议</label><input id="gate-note-${esc(t.task_id)}" placeholder="填写补充说明或指导意见" /></div>`;

    if (canBounceUpstream && t.decision_kind !== "REQUIREMENT_DEFECT") {
      html += `<div class="form-row"><label>需返工的上游任务（逗号分隔）</label><input id="gate-upstream-${esc(t.task_id)}" value="${esc(defaultUpstreams.join(", "))}" placeholder="如 SYS-001" /></div>`;
    }

    html += `<div class="btn-row">`;

    if (t.decision_kind === "REQUIREMENT_DEFECT") {
      html += `
        <button class="btn btn-purple btn-sm" onclick="submitG3('${esc(t.task_id)}','submit_cr')">发起需求修改</button>
        <button class="btn btn-secondary btn-sm" onclick="submitG3('${esc(t.task_id)}','reject_defect')">维持原需求重做</button>`;
    } else if (t.decision_kind === "SPOT_CHECK") {
      html += `
        <button class="btn btn-emerald btn-sm" onclick="submitG2('${esc(t.task_id)}','approve')">确认通过</button>
        <button class="btn btn-danger btn-sm" onclick="submitG2('${esc(t.task_id)}','reject')">退回重做</button>`;
    } else if (t.decision_kind === "SCENARIO_DISPUTE") {
      html += `
        <button class="btn btn-primary btn-sm" onclick="submitG2('${esc(t.task_id)}','rewrite_scenario')">调整验收标准</button>
        <button class="btn btn-warn btn-sm" onclick="submitG2('${esc(t.task_id)}','reject_dispute')">按原标准重做</button>`;
    } else {
      html += `
        <button class="btn btn-primary btn-sm" onclick="submitG2('${esc(t.task_id)}','retry_with_guidance')">补充意见并重做</button>
        <button class="btn btn-warn btn-sm" onclick="submitG2('${esc(t.task_id)}','skip_with_waiver')">跳过并继续</button>
        <button class="btn btn-danger btn-sm" onclick="submitG2('${esc(t.task_id)}','skip_and_block')">跳过并暂停后续</button>`;
    }

    if (canBounceUpstream && t.decision_kind !== "REQUIREMENT_DEFECT") {
      html += `<button class="btn btn-warn btn-sm" onclick="submitG2Upstream('${esc(t.task_id)}')">退回上游重做</button>`;
    }
    html += `</div></div>`;
  }

  const skipped = Object.values(sessionData.tasks || {}).filter((t) => t.state === "SKIPPED");
  for (const t of skipped) {
    html += `<div class="gate-card">
      <h4>已跳过 · ${esc(t.task_id)}（${t.skip?.waiver ? "继续推进" : "暂停后续"}）</h4>
      <button class="btn btn-secondary btn-sm" onclick="submitG2('${esc(t.task_id)}','undo_skip')">恢复任务</button>
    </div>`;
  }

  if (!html) {
    html = `<div style="color:var(--text-muted)">当前没有需要你确认的事项。</div>`;
  }
  box.innerHTML = html;
}

function renderTaskDetail() {
  const box = document.getElementById("task-detail-box");
  if (!selectedTaskId || !sessionData.tasks[selectedTaskId]) {
    box.innerHTML = `<div style="color:var(--text-muted)">点击左侧任意任务卡片，查看任务详情与产出。</div>`;
    return;
  }
  const t = sessionData.tasks[selectedTaskId];
  const det = selectedTaskDetail || {};
  const tr = det.trace || {};

  let html = `
    <div class="detail-section">
      <h4>${esc(t.task_id)} · ${esc(t.title)}</h4>
      <div>当前状态：<span class="state-pill st-${esc(t.state)}">${esc(taskStateLabel(t.state))}</span>${t.decision_kind ? `（${esc(DECISION_KIND_ZH[t.decision_kind] || t.decision_kind)}）` : ""}</div>
      <div style="margin-top:4px;color:var(--text-muted)">负责分工：${esc(ROLE_LABEL_ZH[t.role] || t.role)} · ${esc(STAGE_LABEL_ZH[t.dev_stage] || t.dev_stage)}</div>
      <div style="margin-top:4px;color:var(--text-muted)">计划排期：第 ${t.es}–${t.ef}h（预计 ${t.estimate_hours}h${t.delay_hours > 0 ? `，延期 ${t.delay_hours}h` : ""}）</div>
      ${t.attempts_failed > 0 ? `<div style="margin-top:4px;color:var(--warn)">已重试 ${t.attempts_failed} 次</div>` : ""}
    </div>

    <div class="detail-section">
      <h4>关联策划内容</h4>
      <div>对应需求：<code>${esc(tr.req_id || "—")}</code></div>
      <div>所属模块：${esc(tr.gdd_module?.title || tr.gdd_module?.gdd_id || "—")}</div>
      <div>产出版本：${esc(tr.produced_in_version || sessionData.spec_version || "—")}</div>
    </div>

    <div class="detail-section">
      <h4>产出文件 (${(t.artifacts || []).length})</h4>
      ${(t.artifacts || []).map((a) => `<div>• <code>${esc(a.path)}</code></div>`).join("") || `<div style="color:var(--text-muted)">暂未生成产出文件</div>`}
      ${
        IN_STUDIO
          ? `<div style="margin-top:8px;">
               <button type="button" class="quiet-btn btn-xs" onclick="notifyStudio('studio:switch-layer', { layer: 'execution', project_id: currentProjectId })">🔍 前往执行层预览产出与人工检验 →</button>
             </div>`
          : ""
      }
    </div>`;

  if (det.latest_report) {
    html += `<div class="detail-section"><h4>最新验收说明</h4><pre class="code-box">${esc(det.latest_report)}</pre></div>`;
  }

  box.innerHTML = html;
}

async function selectTask(taskId) {
  selectedTaskId = taskId;
  renderDag();
  if (currentProjectId && taskId) {
    try {
      selectedTaskDetail = await apiGet(
        `/api/projects/${encodeURIComponent(currentProjectId)}/tasks/${encodeURIComponent(taskId)}`
      );
    } catch {
      selectedTaskDetail = null;
    }
    renderTaskDetail();
  }
}

window.onG1PluginChange = (pluginId) => {
  const hit = enginePluginsMeta.find((p) => p.plugin_id === pluginId);
  if (!hit || !hit.manifest) return;
  const plat = document.getElementById("g1-platform");
  const lang = document.getElementById("g1-lang");
  const rend = document.getElementById("g1-render");
  if (plat && hit.manifest.default_platform) plat.value = hit.manifest.default_platform;
  if (lang && hit.manifest.default_language) lang.value = hit.manifest.default_language;
  if (rend && hit.manifest.default_render) rend.value = hit.manifest.default_render;
};

window.submitG1 = async () => {
  try {
    const enginePluginId = document.getElementById("g1-engine-plugin")?.value || sessionData.tech_profile?.engine_plugin_id || "web-canvas-ts";
    const techProfile = {
      ...sessionData.tech_profile,
      engine_plugin_id: enginePluginId,
      platform: document.getElementById("g1-platform")?.value || "web",
      language: document.getElementById("g1-lang")?.value || "typescript",
      render: document.getElementById("g1-render")?.value || "canvas2d",
    };
    await apiPost(`/api/projects/${encodeURIComponent(currentProjectId)}/gates/G1/decision`, {
      option: "APPROVE_TECH_PROFILE",
      engine_plugin_id: enginePluginId,
      tech_profile: techProfile,
      auto_dispatch: true,
    });
    showToast("技术方案已确认，已自动启动首批编排派发！");
    await refreshSession();
  } catch (err) {
    showToast(err.message, "error");
  }
};

window.receiveE8Group = async (groupId) => {
  try {
    const res = await apiPost(`/api/projects/${encodeURIComponent(currentProjectId)}/execution/receive`, { group_id: groupId });
    showToast(res.verdict === "TECH_ACCEPTED" ? `${groupId} 独立验收通过，请批准合入主分支` : `${groupId} 验收未通过，已退回执行层`, res.verdict === "TECH_ACCEPTED" ? "ok" : "error");
    await refreshSession();
  } catch (err) {
    showToast(err.message, "error");
  }
};

window.activateMilestoneGroup = async (groupId) => {
  try {
    await apiPost(`/api/projects/${encodeURIComponent(currentProjectId)}/execution/activate`, { group_id: groupId });
    const disp = await apiPost(`/api/projects/${encodeURIComponent(currentProjectId)}/execution/dispatch`, {}).catch(() => ({ dispatched_groups: [] }));
    const nextG = disp.dispatched_groups || [];
    showToast(nextG.length ? `${groupId} 已合入，自动派发下一批：${nextG.join("、")}` : `${groupId} 已合入主分支`);
    await refreshSession();
  } catch (err) {
    showToast(err.message, "error");
  }
};

window.submitG2 = async (taskId, option) => {
  try {
    const note = document.getElementById(`gate-note-${taskId}`)?.value || "";
    const actionMap = {
      retry_with_guidance: "rework",
      reject: "rework",
      reject_dispute: "rework",
      undo_skip: "rework",
      approve: "approve_spot_check",
      skip_with_waiver: "skip_waive",
      skip_and_block: "skip_block",
    };
    await apiPost(`/api/projects/${encodeURIComponent(currentProjectId)}/gates/G2/decision`, {
      task_id: taskId,
      action: actionMap[option] || option,
      guidance: note,
      note,
    });
    showToast(`已提交 ${taskId} 的处理决定`);
    await refreshSession();
  } catch (err) {
    showToast(err.message, "error");
  }
};

window.submitG2Upstream = async (taskId) => {
  try {
    const note = document.getElementById(`gate-note-${taskId}`)?.value || "";
    const raw = document.getElementById(`gate-upstream-${taskId}`)?.value || "";
    const upstream_task_ids = raw
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean);
    if (!upstream_task_ids.length) {
      showToast("请先填写至少一个上游任务编号（如 SYS-001）", "error");
      return;
    }
    for (const upId of upstream_task_ids) {
      await apiPost(`/api/projects/${encodeURIComponent(currentProjectId)}/gates/G2/decision`, {
        task_id: upId,
        action: "rework",
        guidance: note || `由下游 ${taskId} 退回返工`,
        note,
      });
    }
    showToast(`已退回上游任务（${upstream_task_ids.join("、")}）重新制作`);
    await refreshSession();
  } catch (err) {
    showToast(err.message, "error");
  }
};

window.submitG3 = async (taskId, option) => {
  try {
    const note = document.getElementById(`gate-note-${taskId}`)?.value || "";
    await apiPost(`/api/projects/${encodeURIComponent(currentProjectId)}/gates/G3/decision`, {
      task_id: taskId,
      option,
      trigger_source: "playtest_feedback",
      summary: note || "验收发现需求问题",
      requested_delta: note || "请调整需求描述",
      note,
    });
    showToast("已提交需求调整处理");
    await refreshSession();
  } catch (err) {
    showToast(err.message, "error");
  }
};

window.submitG4 = async (option) => {
  try {
    const raw = document.getElementById("g4-reject-ids")?.value || "";
    const ids = raw.split(",").map((s) => s.trim()).filter(Boolean);
    const action = option === "sign_release" ? "approve_release" : option;
    await apiPost(`/api/projects/${encodeURIComponent(currentProjectId)}/gates/G4/decision`, {
      action,
      task_ids: action === "reject_tasks" ? ids : [],
    });
    showToast(action === "approve_release" ? "版本已确认发布封版！" : "已退回指定任务重新制作");
    await refreshSession();
  } catch (err) {
    showToast(err.message, "error");
  }
};

window.injectFault = async (taskId, faults) => {
  try {
    await apiPost(`/api/projects/${encodeURIComponent(currentProjectId)}/demo/inject`, {
      task_id: taskId,
      faults,
    });
    showToast(faults.length ? `已为 ${taskId} 注入故障: ${faults.join(",")}` : `已清除 ${taskId} 故障注入`);
    await refreshSession();
  } catch (err) {
    showToast(err.message, "error");
  }
};

function bindStaticEvents() {
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const target = btn.getAttribute("data-tab");
      document.querySelectorAll(".tab-btn").forEach((b) => b.classList.toggle("active", b === btn));
      document.querySelectorAll(".tab-content").forEach((c) => c.classList.toggle("active", c.id === `tab-${target}`));
      if (target === "dag") renderDag();
      const executionOpen = target === "execution";
      document.querySelector(".main-layout").classList.toggle("execution-open", executionOpen);
      if (executionOpen) {
        executionBoard.open(currentProjectId, sessionData?.spec_version);
      } else {
        executionBoard.close();
      }
    });
  });

  document.querySelectorAll(".side-tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const target = btn.getAttribute("data-side");
      document.querySelectorAll(".side-tab-btn").forEach((b) => b.classList.toggle("active", b === btn));
      document.querySelectorAll(".side-content").forEach((c) => c.classList.toggle("active", c.id === `side-${target}`));
    });
  });

  document.querySelectorAll(".edge-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      edgeMode = btn.getAttribute("data-edge-mode");
      document.querySelectorAll(".edge-btn").forEach((b) => b.classList.toggle("active", b === btn));
      renderDag();
    });
  });

  document.getElementById("btn-warnings").addEventListener("click", () => {
    document.getElementById("warnings-drawer").classList.toggle("hidden");
  });

  document.getElementById("project-select").addEventListener("change", async (e) => {
    currentProjectId = e.target.value;
    await refreshSession();
    connectSSE(currentProjectId);
  });

  document.getElementById("btn-load-fixture").addEventListener("click", async () => {
    try {
      const handoffDir = document.getElementById("fixture-select").value;
      const res = await apiPost("/api/projects/load", { handoff_dir: handoffDir });
      currentProjectId = res.session.project_id;
      showToast(`加载成功 (${res.load_mode})：${res.session.spec_version}`);
      await refreshProjectsList();
      await refreshSession();
      connectSSE(currentProjectId);
    } catch (err) {
      showToast(err.message, "error");
    }
  });

  document.getElementById("btn-reset-v1").addEventListener("click", async () => {
    try {
      const v1 =
        fixturesMeta.find((f) => f.project_id === currentProjectId && f.spec_version === "v1.0.0") ||
        fixturesMeta.find((f) => f.source === "fixture" && f.spec_version === "v1.0.0") ||
        fixturesMeta.find((f) => f.spec_version === "v1.0.0") ||
        fixturesMeta[0];
      const res = await apiPost("/api/projects/load", { handoff_dir: v1.path, force_new_project: true });
      currentProjectId = res.session.project_id;
      showToast("已全新初始化 v1.0.0");
      await refreshProjectsList();
      await refreshSession();
      connectSSE(currentProjectId);
    } catch (err) {
      showToast(err.message, "error");
    }
  });

  document.getElementById("btn-auto-run").addEventListener("click", async () => {
    try {
      if (!currentProjectId) return;
      if (sessionData?.project_state === "AWAITING_TECH_CONFIRM") {
        document.querySelector('[data-side="gates"]')?.click();
        showToast("请先在右侧确认游戏引擎与技术方案（G1），确认后即自动派发制作任务");
        return;
      }
      if (sessionData?.project_state === "PAUSED") {
        await apiPost(`/api/projects/${encodeURIComponent(currentProjectId)}/control/resume`, {});
      }
      const res = await apiPost(`/api/projects/${encodeURIComponent(currentProjectId)}/control/step`, {});
      const groups = (res.dispatched && res.dispatched.dispatched_groups) || [];
      const recv = (res.synced && res.synced.received_deliveries) || [];
      if (groups.length) {
        showToast(`已派发制作组至产出验收层：${groups.join("、")}`);
      } else if (recv.length) {
        showToast(`已接收第三层交付包：${recv.join("、")}，请在右侧运行独立验收`);
        document.querySelector('[data-side="gates"]')?.click();
      } else {
        showToast("已同步编排与执行状态");
      }
      await refreshSession();
    } catch (err) {
      showToast(err.message, "error");
    }
  });

  document.getElementById("btn-run-wave").addEventListener("click", async () => {
    try {
      const res = await apiPost(`/api/projects/${encodeURIComponent(currentProjectId)}/execution/dispatch`, {});
      const groups = res.dispatched_groups || [];
      showToast(groups.length ? `已启动制作分组：${groups.join("、")}` : "当前没有可启动的制作分组");
      await refreshSession();
    } catch (err) {
      showToast(err.message, "error");
    }
  });

  const CONTROL_ACTION_ZH = {
    pause: "已暂停制作",
    cancel_running: "已停止当前任务",
    step: "已执行单步推进",
  };
  ["pause", "cancel_running", "step"].forEach((act) => {
    const btnId = act === "pause" ? "btn-pause" : act === "cancel_running" ? "btn-cancel-running" : "btn-step";
    document.getElementById(btnId).addEventListener("click", async () => {
      try {
        await apiPost(`/api/projects/${encodeURIComponent(currentProjectId)}/control/${act}`);
        showToast(CONTROL_ACTION_ZH[act] || "操作已执行");
        await refreshSession();
      } catch (err) {
        showToast(err.message, "error");
      }
    });
  });

  document.getElementById("btn-quick-g1").addEventListener("click", () => {
    document.querySelector('[data-side="gates"]').click();
  });
  document.getElementById("btn-quick-g4").addEventListener("click", () => {
    document.querySelector('[data-side="gates"]').click();
  });

  document.getElementById("modal-close").addEventListener("click", () => {
    document.getElementById("modal-backdrop").classList.add("hidden");
  });
  document.getElementById("modal-backdrop").addEventListener("click", (ev) => {
    if (ev.target === ev.currentTarget) {
      ev.currentTarget.classList.add("hidden");
    }
  });
  window.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape") {
      document.getElementById("modal-backdrop").classList.add("hidden");
    }
  });
  window.addEventListener("resize", () => {
    if (sessionData && document.getElementById("tab-dag")?.classList.contains("active")) {
      const mainSet = new Set((sessionData.cpm && sessionData.cpm.main_path) || []);
      requestAnimationFrame(() => drawDagEdges(sessionData.edges || [], mainSet));
    }
  });

  const backDelibBtn = document.getElementById("btn-back-deliberation");
  if (backDelibBtn) {
    backDelibBtn.addEventListener("click", () => {
      notifyStudio("studio:switch-layer", { layer: "deliberation", project_id: currentProjectId });
    });
  }

  document.getElementById("btn-open-cr-modal").addEventListener("click", () => {
    const body = document.getElementById("modal-body");
    document.getElementById("modal-title").textContent = "提出修改需求";
    const taskIds = Object.keys(sessionData?.tasks || {}).filter((tid) => /^(SYS|NAR|ART|AUD)-/.test(tid));
    const defaultReqs = taskIds.includes("SYS-002") ? "SYS-002, AUD-002, NAR-002" : taskIds.slice(0, 2).join(", ");
    body.innerHTML = `
      <div class="form-row"><label>反馈来源</label>
        <select id="cr-source">
          <option value="playtest_feedback">试玩体验反馈</option>
          <option value="visual_first_frame">画面视觉调整</option>
          <option value="scope_cut">精简内容范围</option>
          <option value="new_chapter">新增内容扩展</option>
        </select>
      </div>
      ${
        IN_STUDIO
          ? `<div class="form-row"><label>修改范围</label>
              <select id="cr-tier">
                <option value="TIER_A_LOCAL_TUNING">局部微调（自动修改并出新版）</option>
                <option value="TIER_B_CHAPTER_EXTEND">新增章节/内容扩展</option>
                <option value="TIER_C_CORE_PIVOT">大改核心方向</option>
              </select>
            </div>`
          : ""
      }
      <div class="form-row"><label>涉及的任务编号（逗号分隔）</label><input id="cr-reqs" value="${esc(defaultReqs)}" /></div>
      <div class="form-row"><label>发现了什么问题</label><textarea id="cr-prob" rows="2">试玩显示高危警示偏晚，玩家误以为仍处于安全区。</textarea></div>
      <div class="form-row"><label>希望如何修改</label><textarea id="cr-delta" rows="2">将警示与紧绷音轨阈值从 60 下调至 50。</textarea></div>
      <div class="btn-row">
        <button id="cr-submit" class="${IN_STUDIO ? "quiet-btn" : "primary-btn"}">保存修改记录</button>
        ${IN_STUDIO ? `<button id="cr-push-delib" class="primary-btn">✦ 提交修改并回策划定稿 →</button>` : ""}
      </div>`;
    document.getElementById("modal-backdrop").classList.remove("hidden");
    document.getElementById("cr-submit").addEventListener("click", async () => {
      try {
        const reqs = document.getElementById("cr-reqs").value.split(/[，,\s]+/).map((s) => s.trim()).filter(Boolean);
        const res = await apiPost(`/api/projects/${encodeURIComponent(currentProjectId)}/change-requests`, {
          trigger_source: document.getElementById("cr-source").value,
          impacted_req_ids: reqs,
          problem_statement: document.getElementById("cr-prob").value,
          requested_delta: document.getElementById("cr-delta").value,
        });
        document.getElementById("modal-backdrop").classList.add("hidden");
        showToast(`已保存修改记录：${res.change_request.request_id}`);
        await refreshSession();
      } catch (err) {
        showToast(err.message, "error");
      }
    });
    const pushDelibBtn = document.getElementById("cr-push-delib");
    if (pushDelibBtn) {
      pushDelibBtn.addEventListener("click", async () => {
        pushDelibBtn.disabled = true;
        pushDelibBtn.textContent = "正在提交至策划构思…";
        try {
          const reqs = document.getElementById("cr-reqs").value.split(/[，,\s]+/).map((s) => s.trim()).filter(Boolean);
          const tier = document.getElementById("cr-tier")?.value || "TIER_A_LOCAL_TUNING";
          const res = await studioPost("/api/studio/cr-to-deliberation", {
            project_id: currentProjectId,
            trigger_source: document.getElementById("cr-source").value,
            impacted_req_ids: reqs,
            problem_statement: document.getElementById("cr-prob").value,
            requested_delta: document.getElementById("cr-delta").value,
            delta_tier: tier,
            auto_submit: tier === "TIER_A_LOCAL_TUNING",
          });
          document.getElementById("modal-backdrop").classList.add("hidden");
          await refreshSession();
          notifyStudio("studio:cr-to-deliberation", {
            project_id: currentProjectId,
            change_request: res.change_request,
            submitted: res.submitted,
            has_deliberation_snapshot: res.has_deliberation_snapshot,
            prefill_rfc: res.prefill_rfc,
          });
          showToast(
            res.submitted
              ? "已提交修改并生成新版本，即将前往策划构思确认"
              : `已创建修改申请 ${res.change_request.request_id}，即将前往策划构思`
          );
        } catch (err) {
          pushDelibBtn.disabled = false;
          pushDelibBtn.textContent = "✦ 提交修改并回策划定稿 →";
          showToast(err.message, "error");
        }
      });
    }
  });

  if (IN_STUDIO) {
    window.addEventListener("message", async (ev) => {
      if (ev.origin !== window.location.origin) return;
      const msg = ev.data || {};
      if (msg.type === "studio:select-project") {
        try {
          await refreshProjectsList();
          if (msg.project_id && projectsMeta.some((p) => p.project_id === msg.project_id)) {
            currentProjectId = msg.project_id;
            const pSel = document.getElementById("project-select");
            if (pSel) pSel.value = currentProjectId;
          }
          if (currentProjectId) {
            await refreshSession();
            connectSSE(currentProjectId);
          }
        } catch (err) {
          showToast(err.message, "error");
        }
      } else if (msg.type === "studio:shown") {
        await Promise.all([refreshProjectsList().catch(() => {}), loadEnginePlugins().catch(() => {})]);
        if (EXECUTION_ENTRY) {
          if (currentProjectId) executionBoard.open(currentProjectId, null);
        } else {
          if (currentProjectId) await refreshSession().catch(() => {});
          if (sessionData && document.getElementById("tab-dag")?.classList.contains("active")) {
            const mainSet = new Set((sessionData.cpm && sessionData.cpm.main_path) || []);
            requestAnimationFrame(() => drawDagEdges(sessionData.edges || [], mainSet));
          }
        }
        emitL2State();
      } else if (msg.type === "studio:plugins-updated") {
        await loadEnginePlugins().catch(() => {});
        if (!EXECUTION_ENTRY && sessionData) renderSideGates();
      } else if (msg.type === "studio:request-state") {
        emitL2State();
      }
    });
  }
}

bootstrap();
