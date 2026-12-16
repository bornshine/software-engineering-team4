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
const ROLE_ORDER = {
  ROLE_TECH_LEAD: 0,
  ROLE_SYS_DEV: 1,
  ROLE_NARRATIVE: 2,
  ROLE_ART_2D: 3,
  ROLE_AUDIO: 4,
  ROLE_QA_INTEG: 5,
};
const ROLE_SUIT_MAP = Object.fromEntries(ROLES.map((r) => [r.id, r.suit || "◆"]));
const GROUP_STATUS_ZH = {
  PENDING: "未派发",
  DISPATCHED: "执行中",
  TECH_ACCEPTED: "已验收待合入",
  MILESTONE_ACTIVE: "里程碑已生效",
  TECH_REJECTED: "验收退回",
  REWORK_REQUESTED: "待返工",
};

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
let qaEvidence = null;
let layerMode = null;
let evidenceProjectId = null;
let evidenceStateKey = null;
let currentProjectId = null;
let sessionData = null;
let concurrencyMap = {};
let isMockMode = true;
let selectedTaskId = null;
let selectedTaskDetail = null;
let edgeMode = "all"; // all | focus | critical
let dagViewMode = "topology"; // topology | swimlane
let selectedGroupId = null;
let topologyMeta = null;
let topologyModel = null;
let topologyEndpointSupported = true;
let loadedTopologyProjectId = null;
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
  if (topologyEndpointSupported) {
    try {
      topologyMeta = await apiGet(`/api/projects/${encodeURIComponent(currentProjectId)}/topology`);
    } catch (err) {
      topologyMeta = null;
      if (String((err && err.message) || "").includes("ERR_NOT_FOUND")) {
        topologyEndpointSupported = false;
      }
    }
  } else {
    topologyMeta = null;
  }
  if (loadedTopologyProjectId !== currentProjectId) {
    loadedTopologyProjectId = currentProjectId;
    selectedGroupId = null;
  }
  await refreshModeAndEvidence();
  topologyModel = deriveTopology(sessionData, executionOverview, topologyMeta);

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

async function refreshModeAndEvidence() {
  // 三层有效模式：优先读 Studio 汇总（同时含 L1/L2/L3 mock 标记），
  // 单层直连时退化为本层 QA 配置；绝不只凭 L2 mock 标记就显示「实时」。
  let mode = null;
  // API_BASE === "/orchestrator" 表示本页挂在 Studio 单端口下（iframe 或直接访问 /orchestrator/），
  // 此时可读到跨三层汇总的 /api/studio/status；独立部署的编排器则只能退化到本层配置。
  if (IN_STUDIO || API_BASE === "/orchestrator") {
    try {
      const studio = await fetch("/api/studio/status").then((r) => (r.ok ? r.json() : null));
      if (studio) {
        mode = buildModeSummary({ ...studio, source: "studio_status" });
      }
    } catch {
      mode = null;
    }
  }
  if (!mode) {
    let qaMock = null;
    try {
      const settings = await apiGet("/api/settings/qa-model");
      qaMock = Boolean(settings && settings.force_mock);
    } catch {
      qaMock = null;
    }
    mode = buildModeSummary({
      orchestrator_mock: qaMock == null ? isMockMode : qaMock,
      execution_mock: null,
      source: "orchestrator_local",
    });
  }
  // 证据报告体积可达数百 KB：仅在项目切换或状态/事件推进时重取，避免 SSE 触发的高频刷新。
  const stateKey = [
    currentProjectId,
    sessionData && sessionData.project_state,
    sessionData && sessionData.qa_final_report_ref,
    sessionData && sessionData.last_event_seq,
  ].join("|");
  if (evidenceProjectId !== currentProjectId || evidenceStateKey !== stateKey) {
    try {
      qaEvidence = await apiGet(`/api/projects/${encodeURIComponent(currentProjectId)}/evidence`);
    } catch {
      qaEvidence = null;
    }
    evidenceProjectId = currentProjectId;
    evidenceStateKey = stateKey;
  }
  const qaSummary = resolveQaSummary(qaEvidence);
  if (qaSummary) mode.qaVerification = qaSummary.verificationMode;
  layerMode = mode;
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
  renderDagView();
  renderGantt();
  renderDeltaView();
  renderInternalsView();
  renderSideGates();
  renderTaskDetail();
  emitL2State();
}

function renderHeader() {
  const s = sessionData;
  const qaSummary = resolveQaSummary(qaEvidence);
  const mode = layerMode || buildModeSummary({ orchestrator_mock: isMockMode, source: "fallback" });
  const modePill = document.getElementById("mode-pill");
  modePill.textContent = modeSummaryLabel(mode);
  modePill.title = modeSummaryTip(mode);
  modePill.setAttribute("data-mode-overall", mode.overall || "unknown");
  modePill.classList.toggle("pill-warn", mode.overall !== "live");
  modePill.classList.toggle("pill-ok", mode.overall === "live");
  modePill.classList.remove("hidden");
  document.getElementById("hdr-project-id").textContent = s.project_id;
  document.getElementById("hdr-spec-version").textContent = s.spec_version;
  document.getElementById("hdr-parent-version").textContent = s.parent_version || "首版";
  document.getElementById("hdr-scope-tier").textContent = s.scope_tier;
  document.getElementById("hdr-lead-pillars").textContent = (s.lead_pillars || []).join(" · ");
  const statePill = document.getElementById("hdr-project-state");
  statePill.textContent = projectStateLabel(s.project_state, qaSummary);
  statePill.title =
    s.project_state === "RELEASED"
      ? qaSummary && qaSummary.isReal
        ? "已通过真实 QA-FINAL 验收并封版发布"
        : "项目已标记完成，但最近一次 QA-FINAL 不是真实验收（mock / build_smoke 未真实通过 / 存在阻塞项），不能等同于真实发布"
      : "";
  statePill.classList.toggle("pill-warn", s.project_state === "RELEASED" && !(qaSummary && qaSummary.isReal));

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

/* ---------------- 模块组 / 检查点 / 合流拓扑（只读派生） ---------------- */

function safeArr(v) {
  return Array.isArray(v) ? v : [];
}

function roleLabel(role) {
  return ROLE_LABEL_ZH[role] || role || "";
}

function roleSuit(role) {
  return ROLE_SUIT_MAP[role] || "◆";
}

function groupStatusLabel(status) {
  return GROUP_STATUS_ZH[status] || status || "未派发";
}

function normalizeScenePath(raw) {
  const m = String(raw || "").match(/SCN-?(\d+)/i);
  return m ? `SCN-${String(Number(m[1])).padStart(3, "0")}` : "";
}

/* ---------------- 三层有效模式 + QA-FINAL 验收摘要（supervisor P1-9） ---------------- */

function modeFlagText(flag) {
  if (flag === true) return "仿真";
  if (flag === false) return "实时";
  return "未知";
}

function buildModeSummary(raw) {
  const src = raw && typeof raw === "object" ? raw : {};
  const mode = {
    deliberation: typeof src.deliberation_mock === "boolean" ? src.deliberation_mock : null,
    orchestrator: typeof src.orchestrator_mock === "boolean" ? src.orchestrator_mock : null,
    execution: typeof src.execution_mock === "boolean" ? src.execution_mock : null,
    overall: typeof src.mode === "string" ? src.mode : null,
    executionConnected:
      src.execution && typeof src.execution.connected === "boolean" ? src.execution.connected : null,
    qaVerification: typeof src.qaVerification === "string" ? src.qaVerification : null,
    source: typeof src.source === "string" ? src.source : "",
  };
  const known = [mode.deliberation, mode.orchestrator, mode.execution].filter((x) => typeof x === "boolean");
  // 以逐层标记为准重算整体模式：任一层仿真即「混合」，任一层未知就不宣称「真实」。
  // （不直接信任上游 mode 字段，避免旧版 Studio 把 L2 仿真报成 live。）
  if (known.length) {
    if (known.every(Boolean)) mode.overall = "mock";
    else if (known.some(Boolean)) mode.overall = "mixed";
    else if (known.length < 3) mode.overall = "mixed";
    else mode.overall = "live";
  } else if (!mode.overall) {
    mode.overall = "unknown";
  }
  return mode;
}

function modeSummaryLabel(mode) {
  const m = mode && typeof mode === "object" ? mode : {};
  const parts = [];
  if (typeof m.deliberation === "boolean") parts.push(`L1 ${modeFlagText(m.deliberation)}`);
  parts.push(`L2 ${modeFlagText(typeof m.orchestrator === "boolean" ? m.orchestrator : null)}`);
  parts.push(`L3 ${modeFlagText(typeof m.execution === "boolean" ? m.execution : null)}`);
  return parts.join(" · ");
}

function modeSummaryTip(mode) {
  const m = mode && typeof mode === "object" ? mode : {};
  const overallText =
    m.overall === "mock" ? "全仿真" : m.overall === "mixed" ? "混合（部分层仿真）" : m.overall === "live" ? "真实" : "未知";
  const lines = [
    `L1 策划构思：${modeFlagText(m.deliberation)}`,
    `L2 制作排程 / 独立验收：${modeFlagText(typeof m.orchestrator === "boolean" ? m.orchestrator : null)}`,
    `L3 执行产出：${modeFlagText(typeof m.execution === "boolean" ? m.execution : null)}${
      m.executionConnected === false ? "（未连接）" : ""
    }`,
    `整体有效模式：${overallText}`,
  ];
  if (m.qaVerification) {
    lines.push(
      `最近 QA-FINAL 验收：${m.qaVerification === "real" ? "真实" : m.qaVerification === "mock" ? "仿真" : "未知/缺失"}`
    );
  }
  lines.push("模式取自各层运行配置，不再只按 L2 QA mock 标记显示「实时」。");
  return lines.join("\n");
}

function firstNumber(...values) {
  for (const value of values) {
    const n = Number(value);
    if (Number.isFinite(n)) return n;
  }
  return null;
}

function countOf(list) {
  return Array.isArray(list) ? list.length : null;
}

function summarizeQaReport(evidence) {
  const rep = evidence && typeof evidence === "object" ? evidence.qa_final_report : null;
  if (!rep || typeof rep !== "object") return null;
  const l2 = rep.l2_report && typeof rep.l2_report === "object" ? rep.l2_report : {};
  const bs = rep.build_smoke && typeof rep.build_smoke === "object" ? rep.build_smoke : {};
  const reviewedFiles = firstNumber(
    rep.l2_reviewed_files_count,
    l2.reviewed_files_count,
    countOf(l2.reviewed_files),
    countOf(rep.reviewed_files)
  );
  const changedFiles = firstNumber(
    rep.l2_changed_files_count,
    l2.changed_files_count,
    countOf(l2.changed_files),
    countOf(rep.changed_files)
  );
  const declaredBlocking = Array.isArray(rep.blocking_reasons)
    ? rep.blocking_reasons
    : Array.isArray(l2.blocking_reasons)
    ? l2.blocking_reasons
    : [];
  const modeRaw = String(rep.verification_mode || l2.verification_mode || "").toLowerCase();
  const verificationMode = modeRaw || "unknown";
  const buildSmokeResult = bs.result ? String(bs.result) : "UNKNOWN";
  const buildSmokeReason = bs.evidence && bs.evidence.reason ? String(bs.evidence.reason) : "";
  const releaseEligible = typeof rep.release_eligible === "boolean" ? rep.release_eligible : null;
  const blockingReasons = declaredBlocking.map((x) => String(x));
  if (!blockingReasons.length) {
    if (verificationMode !== "real") {
      blockingReasons.push(`verification_mode=${verificationMode === "unknown" ? "缺失" : verificationMode}`);
    }
    if (buildSmokeResult !== "PASS") {
      blockingReasons.push(`build_smoke=${buildSmokeResult}${buildSmokeReason ? `（${buildSmokeReason}）` : ""}`);
    }
    if (releaseEligible === false) blockingReasons.push("release_eligible=false");
    if (reviewedFiles === 0) blockingReasons.push("l2_qa_reviewed_zero_files");
  }
  const isReal =
    verificationMode === "real" && buildSmokeResult === "PASS" && releaseEligible !== false && blockingReasons.length === 0;
  return {
    hasReport: true,
    schemaVersion: rep.schema_version || "",
    projectId: rep.project_id || "",
    specVersion: rep.spec_version || "",
    passed: rep.passed === true,
    verificationMode,
    isReal,
    buildSmokeResult,
    buildSmokeReason,
    buildSmokeLogPath: rep.build_smoke_log_path || null,
    l2Decision: l2.decision || "",
    l2Reviewer: l2.reviewer_model || "",
    reviewedFiles,
    changedFiles,
    blockingReasons,
    releaseEligible,
    verifiedAt: rep.verified_at || "",
    headCommit: rep.head_commit || "",
    degradeNote:
      verificationMode === "unknown"
        ? "验收报告缺少 verification_mode 字段（旧版报告），按「未经真实验收」处理。"
        : "",
  };
}

function missingQaSummary(evidence) {
  // 证据接口可读、但会话未绑定 qa_final_report_ref（报告被作废或尚未生成）时，
  // 不能静默不显示：用户会把「没有摘要」误读成「验收通过」。
  if (!evidence || typeof evidence !== "object") return null;
  const files = (evidence.evidence && evidence.evidence.QA_FINAL_REPORT) || [];
  const ref = evidence.qa_final_report_ref || (Array.isArray(files) && files.length ? files[files.length - 1] : null);
  return {
    hasReport: false,
    schemaVersion: "",
    projectId: evidence.project_id || "",
    specVersion: evidence.spec_version || "",
    passed: false,
    verificationMode: "missing",
    isReal: false,
    buildSmokeResult: "UNKNOWN",
    buildSmokeReason: "",
    buildSmokeLogPath: null,
    l2Decision: "",
    l2Reviewer: "",
    reviewedFiles: null,
    changedFiles: null,
    blockingReasons: ["qa_final_report_missing：当前会话未绑定 QA-FINAL 验收报告"],
    releaseEligible: null,
    verifiedAt: "",
    headCommit: "",
    reportRef: ref || null,
    degradeNote: ref
      ? `磁盘上存在验收报告文件 ${ref}，但当前会话未将其绑定为有效验收依据，按「未经真实验收」处理。`
      : "未找到任何 QA-FINAL 验收报告，按「未经真实验收」处理。",
  };
}

function resolveQaSummary(evidence) {
  return summarizeQaReport(evidence) || missingQaSummary(evidence);
}

function projectStateLabel(state, qaSummary) {
  if (state === "RELEASED") {
    if (qaSummary && qaSummary.isReal) return "已发布";
    if (qaSummary) return "已完成（未经真实验收）";
    return "已完成（验收记录缺失）";
  }
  return PROJECT_STATE_ZH[state] || state || "";
}

function qaSummaryHtml(summary) {
  if (!summary) return "";
  const modeText =
    summary.verificationMode === "real"
      ? "真实验收"
      : summary.verificationMode === "mock"
      ? "仿真验收（mock）"
      : summary.verificationMode === "missing"
      ? "未知（报告缺失/未绑定）"
      : "未知/缺失";
  const reviewedText = summary.reviewedFiles == null ? "—" : String(summary.reviewedFiles);
  const changedText = summary.changedFiles == null ? "—" : String(summary.changedFiles);
  const blockingHtml = summary.blockingReasons.length
    ? `<ul class="qa-blocking">${summary.blockingReasons
        .slice(0, 8)
        .map((x) => `<li>${esc(x)}</li>`)
        .join("")}</ul>`
    : `<div class="qa-ok">无阻塞项</div>`;
  return `<div class="gate-card qa-summary" data-qa-verification="${esc(summary.verificationMode)}">
    <h4>最近 QA-FINAL 验收摘要 ${summary.isReal ? "" : "· ⚠ 非真实验收"}</h4>
    <div class="qa-summary-row"><span>验收模式</span><strong class="${summary.isReal ? "qa-real" : "qa-warn"}">${esc(
      modeText
    )}</strong></div>
    <div class="qa-summary-row"><span>build_smoke</span><strong class="${
      summary.buildSmokeResult === "PASS" ? "qa-real" : "qa-warn"
    }">${esc(summary.buildSmokeResult)}${summary.buildSmokeReason ? ` · ${esc(summary.buildSmokeReason)}` : ""}</strong></div>
    <div class="qa-summary-row"><span>L2 QA</span><strong>${esc(summary.l2Reviewer || "—")} / ${esc(
      summary.l2Decision || "—"
    )} · 核查 ${esc(reviewedText)} 个文件（变更 ${esc(changedText)}）</strong></div>
    <div class="qa-summary-row"><span>验收结论</span><strong>${summary.passed ? "通过" : "未通过"}${
      summary.releaseEligible === false ? " · 不可发布" : ""
    }${summary.verifiedAt ? ` · ${esc(summary.verifiedAt)}` : ""}</strong></div>
    ${
      summary.headCommit
        ? `<div class="qa-summary-row"><span>绑定提交</span><code>${esc(String(summary.headCommit).slice(0, 12))}</code></div>`
        : ""
    }
    <div class="qa-summary-block"><span>阻塞原因（blocking_reasons）</span>${blockingHtml}</div>
    ${summary.degradeNote ? `<div class="qa-degrade">${esc(summary.degradeNote)}</div>` : ""}
  </div>`;
}


function deriveTopology(session, overview, serverTopology) {
  const tasksRaw = (session && session.tasks) || {};
  const tasks = {};
  Object.keys(tasksRaw).forEach((tid) => {
    const t = tasksRaw[tid] || {};
    tasks[tid] = {
      task_id: t.task_id || tid,
      title: t.title || tid,
      kind: t.kind || "",
      dev_stage: t.dev_stage || "",
      role: t.role || "",
      req_id: t.req_id || null,
      gdd_ref: t.gdd_ref || null,
      priority: t.priority || "",
      reuse_group: t.reuse_group || null,
      depends_on: safeArr(t.depends_on),
      state: t.state || "PENDING",
      estimate_hours: Number(t.estimate_hours || 0),
      on_main_critical_path: Boolean(t.on_main_critical_path),
      is_critical: Boolean(t.is_critical),
      delta_tag: t.delta_tag || null,
    };
  });
  const edgesRaw = safeArr(session && session.edges).filter((e) => Array.isArray(e) && e.length === 2);
  const mainPath = safeArr(session && session.cpm && session.cpm.main_path);
  const planGroupsRaw = (overview && overview.plan && overview.plan.groups) || {};
  const dispatched = (overview && overview.dispatched) || {};
  const serverTopo = serverTopology && typeof serverTopology === "object" ? serverTopology : {};
  const serverGroups = {};
  safeArr(serverTopo.groups).forEach((g) => {
    if (g && g.group_id) serverGroups[g.group_id] = g;
  });
  const serverModules = {};
  safeArr(serverTopo.modules).forEach((m) => {
    if (m && m.module_id) serverModules[m.module_id] = m;
  });
  const serverTasks = {};
  safeArr(serverTopo.groups).forEach((g) => {
    safeArr(g.tasks).forEach((t) => {
      if (t && t.task_id) serverTasks[t.task_id] = t;
    });
  });

  // 1. Group entries: E1 plan authoritative; fall back to deriving from the L2 DAG
  //    when the endpoint/plan is unavailable (keeps old servers working).
  const groupEntries = {};
  Object.keys(planGroupsRaw).forEach((key) => {
    const raw = planGroupsRaw[key] || {};
    const gid = raw.group_id || key;
    const kind = raw.group_kind || (raw.gdd_ref === "BOOTSTRAP" ? "bootstrap" : "production");
    let tids = safeArr(raw.task_ids).map(String);
    if (!tids.length) tids = Object.keys(raw.item_policies || {});
    groupEntries[gid] = {
      group_id: gid,
      group_kind: kind,
      gdd_ref: raw.gdd_ref || (kind === "bootstrap" ? "BOOTSTRAP" : ""),
      task_ids: tids,
      depends_on: safeArr(raw.depends_on).map(String),
      checkpoint: raw.checkpoint || "",
      business_milestones: safeArr(raw.business_milestones),
      item_policies: raw.item_policies || {},
      reuse_groups: safeArr(raw.reuse_groups),
      derived_fallback: false,
    };
  });
  const owner = {};
  Object.keys(groupEntries).forEach((gid) => {
    groupEntries[gid].task_ids.forEach((tid) => {
      owner[tid] = gid;
    });
  });
  let bootGid = Object.keys(groupEntries).find((gid) => groupEntries[gid].group_kind === "bootstrap") || null;
  Object.keys(tasks)
    .sort()
    .forEach((tid) => {
      if (owner[tid]) return;
      const t = tasks[tid];
      if (["SYS", "NAR", "ART", "AUD"].includes(t.kind) && t.gdd_ref) {
        const gid = `TG-${t.gdd_ref}`;
        if (!groupEntries[gid]) {
          groupEntries[gid] = {
            group_id: gid,
            group_kind: "production",
            gdd_ref: t.gdd_ref,
            task_ids: [],
            depends_on: [],
            checkpoint: `${gid}-M1`,
            business_milestones: [],
            item_policies: {},
            reuse_groups: [],
            derived_fallback: true,
          };
        }
        groupEntries[gid].task_ids.push(tid);
        owner[tid] = gid;
      } else if (t.kind === "TECH") {
        const gid = bootGid || "TG-BOOTSTRAP-TECH";
        if (!groupEntries[gid]) {
          groupEntries[gid] = {
            group_id: gid,
            group_kind: "bootstrap",
            gdd_ref: "BOOTSTRAP",
            task_ids: [],
            depends_on: [],
            checkpoint: `${gid}-M0`,
            business_milestones: [],
            item_policies: {},
            reuse_groups: [],
            derived_fallback: true,
          };
          bootGid = gid;
        }
        groupEntries[gid].task_ids.push(tid);
        owner[tid] = gid;
      }
    });
  Object.keys(groupEntries).forEach((gid) => {
    groupEntries[gid].task_ids = [...new Set(groupEntries[gid].task_ids)];
  });

  const integTasks = {};
  const qaTasks = {};
  Object.keys(tasks).forEach((tid) => {
    const t = tasks[tid];
    if (t.kind === "INTEG" || tid.startsWith("INTEG-")) integTasks[tid] = t;
    if (t.kind === "QA_FINAL" || tid === "QA-FINAL") qaTasks[tid] = t;
  });

  // 2. Group dependencies = E1 plan depends_on ∪ cross-group edges from the L2 DAG.
  Object.keys(groupEntries).forEach((gid) => {
    const entry = groupEntries[gid];
    const deps = new Set();
    entry.depends_on.forEach((d) => {
      if (groupEntries[d] && d !== gid) deps.add(d);
    });
    entry.task_ids.forEach((tid) => {
      const t = tasks[tid];
      if (!t) return;
      t.depends_on.forEach((dep) => {
        const o = owner[dep];
        if (o && o !== gid) deps.add(o);
      });
    });
    edgesRaw.forEach(([up, down]) => {
      if (!entry.task_ids.includes(down)) return;
      const o = owner[up];
      if (o && o !== gid) deps.add(o);
    });
    entry.depends_on = [...deps].sort();
  });

  // 3. Group records with grouped tasks, landing/reuse/checkpoint/lineage.
  const groups = Object.keys(groupEntries)
    .sort((a, b) => {
      const ea = groupEntries[a];
      const eb = groupEntries[b];
      const ka = ea.group_kind === "bootstrap" ? 0 : 1;
      const kb = eb.group_kind === "bootstrap" ? 0 : 1;
      return ka - kb || String(ea.gdd_ref || "").localeCompare(String(eb.gdd_ref || "")) || a.localeCompare(b);
    })
    .map((gid) => {
      const entry = groupEntries[gid];
      const kind = entry.group_kind;
      const moduleId = entry.gdd_ref || (kind === "bootstrap" ? "BOOTSTRAP" : gid);
      const sg = serverGroups[gid] || {};
      const modMeta = serverModules[moduleId] || {};
      const policies = entry.item_policies || {};
      const taskIds = entry.task_ids.filter((tid) => tasks[tid]);
      const missing = entry.task_ids.filter((tid) => !tasks[tid]);
      const hasSys = taskIds.some((tid) => tasks[tid].kind === "SYS");
      const integTask =
        integTasks[`INTEG-${moduleId}`] || Object.values(integTasks).find((x) => x.gdd_ref === moduleId) || null;
      const taskRows = taskIds.map((tid) => {
        const t = tasks[tid];
        const policy = policies[tid] || {};
        const st = serverTasks[tid] || {};
        let landing = typeof st.landing === "boolean" ? st.landing : policy.landing === "required";
        if (typeof st.landing !== "boolean" && policy.landing == null) landing = hasSys && t.kind === "NAR";
        return {
          ...t,
          landing: Boolean(landing),
          landing_item_id: landing ? st.landing_item_id || `SYS-LND-${tid}` : null,
          intra_depends_on: safeArr(st.intra_depends_on).length
            ? safeArr(st.intra_depends_on)
            : safeArr(policy.depends_on),
          lineage: st.lineage || null,
        };
      });
      missing.forEach((tid) => {
        taskRows.push({
          task_id: tid,
          title: tid,
          kind: "",
          role: "",
          state: "MISSING",
          depends_on: [],
          landing: false,
          landing_item_id: null,
          intra_depends_on: [],
          lineage: null,
        });
      });
      taskRows.sort(
        (a, b) =>
          (ROLE_ORDER[a.role] ?? 9) - (ROLE_ORDER[b.role] ?? 9) || String(a.task_id).localeCompare(String(b.task_id))
      );
      const done = taskRows.filter((t) => t.state === "SUCCEEDED").length;
      const total = taskRows.length;
      const roleCounts = {};
      const roleGroups = {};
      taskRows.forEach((t) => {
        if (!t.role) return;
        roleCounts[t.role] = (roleCounts[t.role] || 0) + 1;
        (roleGroups[t.role] = roleGroups[t.role] || []).push(t);
      });
      const rec = dispatched[gid] || null;
      const status = (rec && rec.status) || sg.status || "PENDING";
      let title = sg.module_title || sg.title || modMeta.title || "";
      if (!title && integTask) title = String(integTask.title || "").replace(/\s*·\s*模块联调\s*$/, "").trim();
      if (!title) title = kind === "bootstrap" ? "基础工程技术定型" : moduleId || gid;
      const checkpoint = entry.checkpoint || sg.checkpoint || (kind === "bootstrap" ? `${gid}-M0` : `${gid}-M1`);
      let treePaths = safeArr(sg.lineage && sg.lineage.tree_paths).slice();
      if (!treePaths.length) {
        taskRows.forEach((t) => {
          if (t.lineage && t.lineage.tree_path) treePaths.push(t.lineage.tree_path);
        });
      }
      treePaths = [...new Set(treePaths)].sort();
      const scenes = [...new Set(treePaths.map(normalizeScenePath).filter(Boolean))].sort();
      const landings = taskRows
        .filter((t) => t.landing)
        .map((t) => ({
          task_id: t.task_id,
          landing_item_id: t.landing_item_id,
          title: t.title,
          state: t.state,
          depends_on: [...taskIds.filter((id) => tasks[id] && tasks[id].kind === "SYS"), t.task_id],
        }));
      const reuseGroups = [
        ...new Set([
          ...safeArr(entry.reuse_groups),
          ...taskRows.map((t) => t.reuse_group).filter(Boolean),
          ...safeArr(sg.reuse_groups),
        ]),
      ].sort();
      const businessMilestones = (safeArr(sg.business_milestones).length
        ? safeArr(sg.business_milestones)
        : entry.business_milestones
      ).filter(Boolean);
      return {
        group_id: gid,
        group_kind: kind,
        module_id: moduleId,
        module_title: title,
        title,
        gdd_ref: moduleId,
        priority: modMeta.priority || sg.priority || (taskRows[0] && taskRows[0].priority) || "P0",
        focus_tier: modMeta.focus_tier || sg.focus_tier || null,
        pillar_origin: modMeta.pillar_origin || sg.pillar_origin || null,
        summary: modMeta.summary || sg.summary || "",
        checkpoint,
        checkpoint_label: sg.checkpoint_label || (kind === "bootstrap" ? "基础工程里程碑" : "模块生产检查点"),
        depends_on: entry.depends_on,
        status,
        status_label: GROUP_STATUS_ZH[status] || sg.status_label || status,
        dispatched: rec,
        task_ids: taskRows.map((t) => t.task_id),
        tasks: taskRows,
        role_counts: roleCounts,
        role_groups: roleGroups,
        task_count: total,
        done_count: done,
        progress_pct: total ? Math.round((done / total) * 1000) / 10 : 0,
        landings,
        landing_count: landings.length,
        reuse_groups: reuseGroups,
        business_milestones: businessMilestones,
        integration_id: integTask ? integTask.task_id : sg.integration_id || null,
        lineage: {
          requirement_count:
            (sg.lineage && sg.lineage.requirement_count) || taskRows.filter((t) => t.lineage || t.req_id).length,
          tree_paths: treePaths,
          scenes,
          regions: safeArr(sg.lineage && sg.lineage.regions),
          interactions: safeArr(modMeta.interactions),
        },
        module_meta: modMeta,
      };
    });
  const groupMap = Object.fromEntries(groups.map((g) => [g.group_id, g]));
  const taskRowsMap = {};
  groups.forEach((g) => g.tasks.forEach((t) => (taskRowsMap[t.task_id] = t)));
  const moduleGroups = {};
  groups.forEach((g) => {
    (moduleGroups[g.module_id] = moduleGroups[g.module_id] || []).push(g.group_id);
  });

  // 4. Module integration (INTEG-GDD-*) nodes from the L2 DAG.
  const serverIntegrations = safeArr(serverTopo.integrations);
  const integrations = Object.keys(integTasks)
    .sort()
    .map((tid) => {
      const t = integTasks[tid];
      const moduleId = t.gdd_ref || (tid.startsWith("INTEG-") ? tid.slice("INTEG-".length) : "");
      const waitingFromDeps = [...new Set(t.depends_on.map((d) => owner[d]).filter(Boolean))];
      const waitingGroups = waitingFromDeps.length ? waitingFromDeps : moduleGroups[moduleId] || [];
      const modRow = groups.find((g) => g.module_id === moduleId);
      const srv = serverIntegrations.find((i) => i.task_id === tid) || {};
      const depsInModule = t.depends_on.filter((d) => owner[d]);
      return {
        task_id: tid,
        title: t.title || tid,
        module_id: moduleId,
        module_title: (modRow && modRow.module_title) || srv.module_title || moduleId,
        state: t.state || "PENDING",
        priority: t.priority || "",
        depends_on: t.depends_on,
        waiting_groups: waitingGroups,
        module_checkpoints: waitingGroups.map((gid) => groupMap[gid] && groupMap[gid].checkpoint).filter(Boolean),
        upstream_task_count: depsInModule.length,
        upstream_done_count: depsInModule.filter((d) => tasks[d] && tasks[d].state === "SUCCEEDED").length,
        external_depends_on: t.depends_on.filter((d) => !owner[d]),
      };
    });
  const integMap = Object.fromEntries(integrations.map((i) => [i.task_id, i]));

  // 5. QA-FINAL convergence node(s).
  const qaNodes = Object.keys(qaTasks)
    .sort()
    .map((tid) => {
      const t = qaTasks[tid];
      const waitingIntegrations = t.depends_on.filter((d) => integMap[d]);
      const allInteg = Object.keys(integMap).sort();
      return {
        task_id: tid,
        title: t.title || tid,
        state: t.state || "PENDING",
        depends_on: t.depends_on,
        waiting_integrations: waitingIntegrations.length ? waitingIntegrations : allInteg,
        waiting_groups: t.depends_on.filter((d) => owner[d]),
        integration_count: allInteg.length,
        integration_done_count: allInteg.filter((d) => integTasks[d] && integTasks[d].state === "SUCCEEDED").length,
        checkpoint: tid,
        checkpoint_label: "终验封版检查点",
      };
    });
  const qaMap = Object.fromEntries(qaNodes.map((q) => [q.task_id, q]));

  // 6. Group-level edges: bootstrap unlock + cross-group deps + merge + QA.
  const edges = [];
  const edgeSeen = new Set();
  const addEdge = (from, to, kind, label) => {
    if (!from || !to || from === to) return;
    const key = `${from}->${to}:${kind}`;
    if (edgeSeen.has(key)) return;
    edgeSeen.add(key);
    edges.push({ id: `topo-edge-${edges.length + 1}`, from, to, kind, label, critical: false });
  };
  groups.forEach((g) => {
    g.depends_on.forEach((dep) => {
      const up = groupMap[dep];
      addEdge(
        dep,
        g.group_id,
        "dependency",
        `组前置：${dep} 检查点 ${up ? up.checkpoint : dep} 生效后解锁 ${g.group_id}`
      );
    });
  });
  integrations.forEach((it) => {
    it.waiting_groups.forEach((gid) => {
      const up = groupMap[gid];
      addEdge(
        gid,
        it.task_id,
        "merge",
        `${gid} 任务汇入模块联调节点 ${it.task_id}${up ? `（检查点 ${up.checkpoint} → ${it.task_id}）` : ""}`
      );
    });
    it.external_depends_on.forEach((ext) => {
      addEdge(ext, it.task_id, "merge", `外部任务 ${ext} 汇入 ${it.task_id}`);
    });
  });
  qaNodes.forEach((qa) => {
    qa.waiting_integrations.forEach((iid) => {
      addEdge(iid, qa.task_id, "qa", `模块联调 ${iid} 通过 → 进入终验 ${qa.task_id}`);
    });
    qa.waiting_groups.forEach((gid) => {
      addEdge(gid, qa.task_id, "qa", `${gid} → 终验 ${qa.task_id}`);
    });
  });

  // 7. Critical path highlight (CPM main_path mapped onto group/integ/QA nodes).
  const nodeForTask = {};
  Object.keys(tasks).forEach((tid) => {
    if (owner[tid]) nodeForTask[tid] = owner[tid];
    else if (integMap[tid]) nodeForTask[tid] = tid;
    else if (qaMap[tid]) nodeForTask[tid] = tid;
  });
  const criticalNodes = [];
  mainPath.forEach((tid) => {
    const n = nodeForTask[tid];
    if (n && !criticalNodes.includes(n)) criticalNodes.push(n);
  });
  const criticalPairs = new Set();
  for (let i = 0; i < mainPath.length - 1; i++) {
    const a = nodeForTask[mainPath[i]];
    const b = nodeForTask[mainPath[i + 1]];
    if (a && b && a !== b) criticalPairs.add(`${a}->${b}`);
  }
  edges.forEach((e) => {
    e.critical = criticalPairs.has(`${e.from}->${e.to}`);
  });

  // 8. Summary / insight.
  const prodGroups = groups.filter((g) => g.group_kind !== "bootstrap");
  const bootIds = groups.filter((g) => g.group_kind === "bootstrap").map((g) => g.group_id);
  const prodIds = prodGroups.map((g) => g.group_id);
  const parallelGroupIds = prodGroups
    .filter((g) => g.depends_on.every((d) => bootIds.includes(d)))
    .map((g) => g.group_id);
  const bootstrapUnlockCount = edges.filter(
    (e) => e.kind === "dependency" && bootIds.includes(e.from) && prodIds.includes(e.to)
  ).length;
  const interGroupDeps = edges.filter(
    (e) => e.kind === "dependency" && !(bootIds.includes(e.from) && prodIds.includes(e.to))
  );
  const landingCount = groups.reduce((s, g) => s + g.landing_count, 0);
  const checkpointCount = new Set(groups.map((g) => g.checkpoint)).size;
  const interactionRuleCount = Number((serverTopo.summary && serverTopo.summary.integration_rule_count) || 0);
  const crossInteractionCount = Number((serverTopo.summary && serverTopo.summary.cross_module_interaction_count) || 0);
  let insight;
  if (prodGroups.length) {
    const fanoutText =
      parallelGroupIds.length === prodGroups.length
        ? `${prodGroups.length} 个模块组在基础工程完成后并行扇出（模块组之间无串行依赖）`
        : `${prodGroups.length} 个模块组中 ${parallelGroupIds.length} 个在基础工程后并行，其余存在跨组前置依赖`;
    insight = `${fanoutText}；每组任务汇入各自的模块联调节点（INTEG-GDD-*），全部联调完成后汇聚到 ${
      qaNodes.map((q) => q.task_id).join("、") || "QA-FINAL"
    } 终验。当前结构是「基础工程 → 模块组并行 → 模块联调 → 全域终验」，并非无序平铺。`;
    if (interGroupDeps.length) insight += ` 另检测到 ${interGroupDeps.length} 条模块组间前置依赖。`;
  } else {
    insight = "当前项目尚未生成生产组，基础工程完成后将按 GDD 模块分组派发。";
  }
  if (landingCount) insight += ` 其中 ${landingCount} 个叙事需求带内容落地项（执行层派生 SYS-LND-*）。`;
  if (crossInteractionCount) {
    insight += ` 需求层另有 ${interactionRuleCount} 条系统并发交互约定（${crossInteractionCount} 条跨模块），属于软约定而非硬依赖。`;
  }
  const summary = {
    task_count: Object.keys(tasks).length,
    edge_count: edges.length,
    session_edge_count: edgesRaw.length,
    group_count: groups.length,
    production_group_count: prodGroups.length,
    bootstrap_group_count: bootIds.length,
    module_count: new Set(prodGroups.map((g) => g.module_id)).size,
    integration_count: integrations.length,
    qa_count: qaNodes.length,
    landing_count: landingCount,
    checkpoint_count: checkpointCount,
    reuse_group_count: new Set(groups.flatMap((g) => g.reuse_groups)).size,
    bootstrap_unlock_count: bootstrapUnlockCount,
    inter_group_dependency_count: interGroupDeps.length,
    parallel_group_ids: parallelGroupIds,
    parallel_module_count: parallelGroupIds.length,
    integration_rule_count: interactionRuleCount,
    cross_module_interaction_count: crossInteractionCount,
    insight,
  };

  // 9. Module metadata rollup.
  const moduleMap = {};
  groups.forEach((g) => {
    if (g.group_kind === "bootstrap") return;
    if (!moduleMap[g.module_id]) {
      moduleMap[g.module_id] = {
        module_id: g.module_id,
        title: g.module_title,
        priority: g.priority,
        focus_tier: g.focus_tier,
        group_ids: [],
        integration_id: g.integration_id,
        scenes: [],
        tree_paths: [],
        interactions: [],
        landing_count: 0,
        requirement_count: 0,
        reuse_groups: [],
      };
    }
    const m = moduleMap[g.module_id];
    m.group_ids.push(g.group_id);
    m.scenes = [...new Set([...m.scenes, ...g.lineage.scenes])].sort();
    m.tree_paths = [...new Set([...m.tree_paths, ...g.lineage.tree_paths])].sort();
    m.interactions = g.lineage.interactions.length ? g.lineage.interactions : m.interactions;
    m.landing_count += g.landing_count;
    m.requirement_count += g.lineage.requirement_count;
    m.reuse_groups = [...new Set([...m.reuse_groups, ...g.reuse_groups])].sort();
  });

  return {
    project_id: (session && session.project_id) || "",
    spec_version: (session && session.spec_version) || "",
    project_state: (session && session.project_state) || "",
    groups,
    groupMap,
    modules: Object.values(moduleMap),
    integrations,
    integMap,
    qaNodes,
    qaMap,
    edges,
    owner,
    taskOwner: owner,
    taskById: tasks,
    taskRows: taskRowsMap,
    nodeForTask,
    criticalNodes,
    criticalPath: {
      main_path: mainPath,
      nodes: criticalNodes,
      edges: edges.filter((e) => e.critical).map((e) => [e.from, e.to]),
    },
    summary,
    hasServerLineage: Boolean(serverTopo && serverTopo.schema_version),
  };
}

function resolveTopologyFocusNode(model, selectedTaskId, selectedGroupId) {
  if (!model) return null;
  if (selectedGroupId && model.groupMap[selectedGroupId]) return selectedGroupId;
  if (selectedTaskId) {
    if (model.taskOwner[selectedTaskId]) return model.taskOwner[selectedTaskId];
    if (model.integMap[selectedTaskId]) return selectedTaskId;
    if (model.qaMap[selectedTaskId]) return selectedTaskId;
  }
  return null;
}

function taskModuleBadge(t) {
  if (t.gdd_ref) return String(t.gdd_ref).replace(/^GDD-M/i, "M");
  if (t.kind === "TECH") return "基础";
  if (t.kind === "INTEG") return "联调";
  if (t.kind === "QA_FINAL") return "终验";
  return "";
}

function taskChipHtml(t, opts, model) {
  const selected = t.task_id === opts.selectedTaskId;
  const nodeId = model.taskOwner[t.task_id] || t.task_id;
  const critical = model.criticalNodes.includes(nodeId);
  const cls = [
    "topo-task-chip",
    `state-${t.state}`,
    selected ? "selected" : "",
    critical ? "critical" : "",
    t.landing ? "has-landing" : "",
  ]
    .filter(Boolean)
    .join(" ");
  const tip = [
    `${t.task_id} · ${t.title}`,
    `状态：${taskStateLabel(t.state)}`,
    `工种：${roleLabel(t.role)}`,
    `上游依赖：${(t.depends_on || []).join("、") || "无"}`,
    t.req_id ? `需求：${t.req_id}` : "",
    t.landing ? `落地项：${t.landing_item_id}` : "",
    t.reuse_group ? `复用组：${t.reuse_group}` : "",
    t.intra_depends_on && t.intra_depends_on.length ? `组内前置：${t.intra_depends_on.join("、")}` : "",
  ]
    .filter(Boolean)
    .join("\n");
  return `<button type="button" class="${cls}" data-task-id="${esc(t.task_id)}" title="${esc(tip)}">
    <i class="dot st-${esc(t.state)}"></i>
    <code class="topo-task-id">${esc(t.task_id)}</code>
    <span class="topo-task-name">${esc(t.title)}</span>
    ${t.landing ? `<span class="topo-mini-tag is-landing" title="叙事内容落地项 ${esc(t.landing_item_id)}">落地↳</span>` : ""}
    ${t.reuse_group ? `<span class="topo-mini-tag is-reuse" title="复用组 ${esc(t.reuse_group)}">复用</span>` : ""}
  </button>`;
}

function groupCardHtml(g, model, opts, placementStyle = "") {
  const isBootstrap = g.group_kind === "bootstrap";
  const selected = opts.selectedGroupId === g.group_id;
  const critical = model.criticalNodes.includes(g.group_id);
  const cls = [
    "topo-node",
    "topo-group",
    isBootstrap ? "topo-bootstrap" : "topo-module",
    selected ? "is-selected" : "",
    critical ? "is-critical" : "",
    g.status === "MILESTONE_ACTIVE" ? "is-active" : "",
  ]
    .filter(Boolean)
    .join(" ");
  const rolesHtml = Object.keys(g.role_groups)
    .map((role) => {
      const roleTasks = g.role_groups[role];
      return `<div class="topo-role-block">
        <div class="topo-role-head">
          <span class="topo-role-suit">${esc(roleSuit(role))}</span>
          <span>${esc(roleLabel(role))}</span>
          <span class="topo-role-count">${roleTasks.length}</span>
        </div>
        <div class="topo-task-list">${roleTasks.map((t) => taskChipHtml(t, opts, model)).join("")}</div>
      </div>`;
    })
    .join("");
  const depChips = g.depends_on.length
    ? g.depends_on
        .map(
          (d) =>
            `<span class="topo-link-chip" title="等待 ${esc(d)} 的检查点/里程碑生效">前置 → ${esc(d)}</span>`
        )
        .join("")
    : `<span class="topo-link-chip is-muted">无前置组（起点）</span>`;
  let mergeChip = "";
  if (isBootstrap) {
    if (model.summary.production_group_count) {
      mergeChip = `<span class="topo-link-chip is-merge" title="检查点生效后解锁全部生产组">解锁 → ${model.summary.production_group_count} 个模块组</span>`;
    }
  } else if (g.integration_id) {
    mergeChip = `<span class="topo-link-chip is-merge" title="本组全部任务完成后汇入模块联调节点">合流 → ${esc(g.integration_id)}</span>`;
  }
  const landingChip = g.landing_count
    ? `<span class="topo-link-chip is-landing" title="这些叙事需求需要执行层派生 SYS-LND-* 落地项">落地项 ×${g.landing_count}</span>`
    : "";
  const reuseChip = g.reuse_groups.length
    ? `<span class="topo-link-chip is-reuse" title="复用组：${esc(g.reuse_groups.join("、"))}">复用组 ×${g.reuse_groups.length}</span>`
    : "";
  const lineage = g.lineage || {};
  const taskLineageHtml = g.tasks
    .filter((t) => t.lineage)
    .map(
      (t) => `<div class="topo-lineage-row">
        <code>${esc(t.task_id)}</code>
        ${t.lineage.tree_path ? `<span class="topo-tree-path">${esc(t.lineage.tree_path)}</span>` : ""}
        ${t.landing ? `<span class="topo-mini-tag is-landing">落地 ${esc(t.landing_item_id)}</span>` : ""}
        ${t.reuse_group ? `<span class="topo-mini-tag is-reuse">复用组 ${esc(t.reuse_group)}</span>` : ""}
        ${
          (t.lineage.trigger_event_ids || []).length
            ? `<span class="topo-lineage-sub">事件 ${esc((t.lineage.trigger_event_ids || []).slice(0, 4).join("、"))}${
                (t.lineage.trigger_event_ids || []).length > 4 ? "…" : ""
              }</span>`
            : ""
        }
      </div>`
    )
    .join("");
  const fallbackReqRows = g.tasks
    .filter((t) => !t.lineage && t.req_id)
    .map(
      (t) => `<div class="topo-lineage-row">
        <code>${esc(t.task_id)}</code>
        <span class="topo-tree-path">需求 ${esc(t.req_id)}</span>
        ${t.landing ? `<span class="topo-mini-tag is-landing">落地 ${esc(t.landing_item_id)}</span>` : ""}
        ${t.reuse_group ? `<span class="topo-mini-tag is-reuse">复用组 ${esc(t.reuse_group)}</span>` : ""}
      </div>`
    )
    .join("");
  const lineageListHtml = taskLineageHtml || fallbackReqRows;
  const interactions = safeArr(lineage.interactions);
  const interactionsHtml = interactions.length
    ? `<div class="topo-lineage-sub">跨模块系统交互约定（并发软约定，非硬依赖）：${interactions
        .slice(0, 3)
        .map((x) => `<span title="${esc(x.summary || "")}">${esc((x.pair || []).join(" ↔ "))}</span>`)
        .join("、")}${interactions.length > 3 ? ` 等 ${interactions.length} 条` : ""}</div>`
    : "";
  const milestone = g.business_milestones.length
    ? `<div class="topo-milestone" title="${esc(g.business_milestones.join("\n"))}">🎯 业务里程碑：${esc(
        g.business_milestones[0]
      )}</div>`
    : "";
  const hasLineage =
    lineage.requirement_count || (lineage.tree_paths && lineage.tree_paths.length) || lineageListHtml || interactionsHtml;
  const lineageHtml = hasLineage
    ? `<details class="topo-lineage">
        <summary>需求 / 场景血缘：${lineage.requirement_count || 0} 项需求${
          lineage.scenes && lineage.scenes.length ? ` · ${lineage.scenes.length} 个场景（${esc(lineage.scenes.join("、"))}）` : ""
        }</summary>
        ${
          lineage.tree_paths && lineage.tree_paths.length
            ? `<div class="topo-tree-paths">${lineage.tree_paths.map((p) => `<span>${esc(p)}</span>`).join("")}</div>`
            : ""
        }
        ${lineageListHtml ? `<div class="topo-lineage-list">${lineageListHtml}</div>` : ""}
        ${interactionsHtml}
      </details>`
    : "";
  return `<article class="${cls}" data-topo-node="${esc(g.group_id)}" data-group-id="${esc(g.group_id)}" data-module-id="${esc(
    g.module_id
  )}" tabindex="0" title="点击选中该组并高亮组间关系"${placementStyle ? ` style="${esc(placementStyle)}"` : ""}>
    <header class="topo-node-head">
      <div class="topo-node-heading">
        <div class="topo-tags">
          <span class="topo-gdd-pill">${isBootstrap ? "基础工程" : esc(g.module_id)}</span>
          ${g.focus_tier ? `<span class="topo-tier-pill">${esc(g.focus_tier)}</span>` : ""}
          <span class="topo-priority-pill">${esc(g.priority || "P0")}</span>
        </div>
        <strong class="topo-title">${esc(g.module_title)}</strong>
        <span class="topo-group-id">${esc(g.group_id)}</span>
      </div>
      <span class="node-pill st-${esc(g.status)}" title="${esc(g.status_label)}">${esc(groupStatusLabel(g.status))}</span>
    </header>
    <div class="topo-checkpoint" title="检查点/里程碑：${esc(g.checkpoint)}">◆ ${esc(g.checkpoint_label)} <code>${esc(
      g.checkpoint
    )}</code></div>
    <div class="topo-meta-row">
      <span class="num">任务 ${g.done_count}/${g.task_count} 完成</span>
      <span class="num">${g.progress_pct}%</span>
      ${
        g.dispatched && g.dispatched.activated_at
          ? `<span title="激活时间 ${esc(g.dispatched.activated_at)}">生效 ${esc(String(g.dispatched.activated_at).slice(0, 10))}</span>`
          : ""
      }
    </div>
    <div class="track topo-track"><div class="fill fill-gold" style="width:${Math.max(
      0,
      Math.min(100, g.progress_pct)
    )}%"></div></div>
    <div class="topo-roles">${rolesHtml || `<div class="empty-tip">暂无任务</div>`}</div>
    <div class="topo-links">${depChips}${mergeChip}${landingChip}${reuseChip}</div>
    ${milestone}
    ${lineageHtml}
  </article>`;
}

function integCardHtml(it, model, opts, placementStyle = "") {
  const selected = opts.selectedTaskId === it.task_id;
  const critical = model.criticalNodes.includes(it.task_id);
  const cls = [
    "topo-node",
    "topo-integ",
    selected ? "is-selected" : "",
    critical ? "is-critical" : "",
    it.state === "SUCCEEDED" ? "is-active" : "",
  ]
    .filter(Boolean)
    .join(" ");
  const upstream = it.upstream_task_count
    ? `上游任务 ${it.upstream_done_count}/${it.upstream_task_count} 完成`
    : "上游任务就绪";
  return `<article class="${cls}" data-topo-node="${esc(it.task_id)}" data-task-id="${esc(
    it.task_id
  )}" data-integ-id="${esc(it.task_id)}" data-module-id="${esc(it.module_id)}" tabindex="0" title="点击查看 ${esc(
    it.task_id
  )} 任务详情"${placementStyle ? ` style="${esc(placementStyle)}"` : ""}>
    <div class="topo-integ-head">
      <span class="topo-merge-mark" aria-hidden="true">⇥</span>
      <div class="topo-integ-heading">
        <strong class="topo-integ-id">${esc(it.task_id)}</strong>
        <div class="topo-integ-module">${esc(it.module_title)}</div>
      </div>
      <span class="node-pill st-${esc(it.state)}">${esc(taskStateLabel(it.state))}</span>
    </div>
    <div class="topo-integ-title">${esc(it.title)}</div>
    <div class="topo-meta-row"><span>合流组：${it.waiting_groups.map(esc).join(" + ") || "—"}</span></div>
    <div class="topo-meta-row"><span class="num">${upstream}</span></div>
    <div class="topo-checkpoint topo-checkpoint-compact">检查点链 <code>${esc(
      it.module_checkpoints[0] || "—"
    )}</code> → <code>${esc(it.task_id)}</code></div>
  </article>`;
}

function qaCardHtml(qa, model, opts) {
  const selected = opts.selectedTaskId === qa.task_id;
  const critical = model.criticalNodes.includes(qa.task_id);
  const cls = [
    "topo-node",
    "topo-qa",
    selected ? "is-selected" : "",
    critical ? "is-critical" : "",
    qa.state === "SUCCEEDED" ? "is-active" : "",
  ]
    .filter(Boolean)
    .join(" ");
  const ready = qa.integration_count > 0 && qa.integration_done_count === qa.integration_count;
  return `<article class="${cls}" data-topo-node="${esc(qa.task_id)}" data-task-id="${esc(
    qa.task_id
  )}" data-qa-id="${esc(qa.task_id)}" tabindex="0" title="点击查看 ${esc(qa.task_id)} 任务详情">
    <div class="topo-qa-head">
      <span class="topo-qa-suit" aria-hidden="true">◎</span>
      <strong class="topo-qa-id">${esc(qa.task_id)}</strong>
      <span class="node-pill st-${esc(qa.state)}">${esc(taskStateLabel(qa.state))}</span>
    </div>
    <div class="topo-title">${esc(qa.title)}</div>
    <div class="topo-checkpoint">◆ ${esc(qa.checkpoint_label)} <code>${esc(qa.checkpoint)}</code></div>
    <div class="topo-meta-row"><span>汇入：${qa.integration_count} 个模块联调节点</span></div>
    <div class="topo-meta-row"><span class="num">联调完成 ${qa.integration_done_count}/${qa.integration_count}</span></div>
    <div class="topo-qa-note">${ready ? "全部模块联调已完成，进入全链路封版终验" : "等待全部模块联调节点通过后进入终验"}</div>
  </article>`;
}

function checkpointChainHtml(model) {
  const bootGroups = model.groups.filter((g) => g.group_kind === "bootstrap");
  const prodGroups = model.groups.filter((g) => g.group_kind !== "bootstrap");
  const chip = (label, extraClass, title) =>
    `<span class="topo-chain-chip ${extraClass}" title="${esc(title || "")}">${esc(label)}</span>`;
  const arrow = `<span class="topo-chain-arrow" aria-hidden="true">→</span>`;
  const bootChips = bootGroups
    .map((g) => chip(g.checkpoint, "is-checkpoint", `基础工程检查点 ${g.checkpoint}（组 ${g.group_id}）`))
    .join(arrow);
  const prodChips = prodGroups
    .map((g) =>
      chip(
        g.checkpoint,
        g.status === "MILESTONE_ACTIVE" ? "is-checkpoint is-done" : "is-checkpoint",
        `模块检查组 ${g.checkpoint}（组 ${g.group_id} · ${g.done_count}/${g.task_count} 完成）`
      )
    )
    .join("");
  const integChips = model.integrations
    .map((it) => chip(it.task_id, it.state === "SUCCEEDED" ? "is-merge is-done" : "is-merge", `模块联调合流 ${it.task_id}`))
    .join("");
  const qaChips = model.qaNodes
    .map((qa) => chip(qa.checkpoint, qa.state === "SUCCEEDED" ? "is-qa is-done" : "is-qa", `全域终验 ${qa.task_id}`))
    .join("");
  if (!bootGroups.length && !prodGroups.length && !model.integrations.length && !model.qaNodes.length) return "";
  return `<div class="topo-chain" data-topo-chain="checkpoint">
    <div class="topo-chain-head"><strong>检查点链</strong><small>基础工程里程碑 → 各模块检查组 → 模块联调 → 全域终验</small></div>
    <div class="topo-chain-flow">
      ${bootChips || chip("无基础工程检查点", "is-muted")}
      ${bootChips && prodGroups.length ? arrow : ""}
      <span class="topo-chain-group">${prodChips || chip("暂无模块检查组", "is-muted")}</span>
      ${(prodGroups.length || model.integrations.length) && integChips ? arrow : ""}
      <span class="topo-chain-group">${integChips}</span>
      ${(integChips || prodGroups.length) && qaChips ? arrow : ""}
      ${qaChips}
    </div>
  </div>`;
}

function interGroupChainHtml(model) {
  const groupIds = new Set(model.groups.map((g) => g.group_id));
  const depEdges = model.edges.filter((e) => e.kind === "dependency" && groupIds.has(e.from) && groupIds.has(e.to));
  const bootIds = new Set(model.groups.filter((g) => g.group_kind === "bootstrap").map((g) => g.group_id));
  const bootUnlock = depEdges.filter((e) => bootIds.has(e.from));
  const cross = depEdges.filter((e) => !bootIds.has(e.from));
  const chip = (label, cls, title) =>
    `<span class="topo-chain-chip ${cls}" title="${esc(title || "")}">${esc(label)}</span>`;
  const bootText = bootUnlock.length
    ? `<span class="topo-chain-note">基础工程检查点生效后一次性解锁 <strong>${new Set(bootUnlock.map((e) => e.to)).size}</strong> 个模块组（并行扇出）</span>`
    : `<span class="topo-chain-note is-muted">未检测到基础工程解锁边</span>`;
  const crossHtml = cross.length
    ? `<div class="topo-chain-edges">${cross
        .map((e) => `${chip(e.from, "is-group")}<span class="topo-chain-arrow">→</span>${chip(e.to, "is-group")}`)
        .join("")}</div>`
    : `<span class="topo-chain-note">无跨组串行依赖：各模块组彼此独立，只受基础工程检查点约束</span>`;
  return `<div class="topo-chain" data-topo-chain="intergroup">
    <div class="topo-chain-head"><strong>组间依赖</strong><small>${depEdges.length} 条组级依赖边（${bootUnlock.length} 条解锁边 / ${cross.length} 条跨组边）</small></div>
    <div class="topo-chain-flow">${bootText}</div>
    ${crossHtml}
  </div>`;
}

function mergeChainHtml(model) {
  if (!model.integrations.length && !model.qaNodes.length) return "";
  const rows = model.integrations.map((it) => {
    const groups = it.waiting_groups.length
      ? it.waiting_groups
          .map((gid) => {
            const g = model.groupMap[gid];
            return `<span class="topo-chain-chip is-group" title="组内任务全部完成后汇入">${esc(gid)}${
              g ? ` · ${g.done_count}/${g.task_count}` : ""
            }</span>`;
          })
          .join("")
      : `<span class="topo-chain-chip is-muted">无上游组</span>`;
    return `<div class="topo-merge-row" data-merge-row="${esc(it.task_id)}">
      <span class="topo-merge-groups">${groups}</span>
      <span class="topo-chain-arrow" aria-hidden="true">⇥</span>
      <span class="topo-chain-chip is-merge">${esc(it.task_id)}</span>
      <span class="topo-merge-meta">上游 ${it.upstream_done_count}/${it.upstream_task_count} · 检查点 ${
      it.module_checkpoints.length ? esc(it.module_checkpoints.join("、")) : "—"
    }</span>
    </div>`;
  });
  const qaRows = model.qaNodes.map((qa) => {
    const from = (qa.waiting_integrations || []).length
      ? qa.waiting_integrations.map((iid) => `<span class="topo-chain-chip is-merge">${esc(iid)}</span>`).join("")
      : `<span class="topo-chain-chip is-muted">无联调节点</span>`;
    return `<div class="topo-merge-row" data-merge-row="${esc(qa.task_id)}">
      <span class="topo-merge-groups">${from}</span>
      <span class="topo-chain-arrow" aria-hidden="true">⇥</span>
      <span class="topo-chain-chip is-qa">${esc(qa.task_id)}</span>
      <span class="topo-merge-meta">联调完成 ${qa.integration_done_count}/${qa.integration_count} · 检查点 ${esc(
      qa.checkpoint
    )}</span>
    </div>`;
  });
  return `<div class="topo-chain" data-topo-chain="merge">
    <div class="topo-chain-head"><strong>合流与终验</strong><small>模块组任务汇入各自 INTEG 联调节点，再汇聚到 QA-FINAL 终验</small></div>
    <div class="topo-merge-list">${rows.join("")}${qaRows.join("")}</div>
  </div>`;
}

function buildTopologyHtml(model, opts) {
  if (!model || !model.groups.length) {
    return `<div class="topo-empty"><div class="empty-tip">暂无任务与分组数据。</div></div>`;
  }
  const summary = model.summary;
  const bootGroups = model.groups.filter((g) => g.group_kind === "bootstrap");
  const prodGroups = model.groups.filter((g) => g.group_kind !== "bootstrap");
  const statChips = [
    `<span class="topo-stat"><strong>${summary.module_count}</strong> 个 GDD 模块</span>`,
    `<span class="topo-stat"><strong>${summary.production_group_count}</strong> 个生产组</span>`,
    `<span class="topo-stat"><strong>${summary.checkpoint_count}</strong> 个检查组/检查点</span>`,
    `<span class="topo-stat"><strong>${summary.landing_count}</strong> 个落地项</span>`,
    `<span class="topo-stat"><strong>${summary.integration_count}</strong> 个合流联调节点</span>`,
    `<span class="topo-stat"><strong>${summary.qa_count}</strong> 个终验节点</span>`,
    summary.cross_module_interaction_count
      ? `<span class="topo-stat"><strong>${summary.integration_rule_count}</strong> 条软交互约定（${summary.cross_module_interaction_count} 跨模块）</span>`
      : "",
  ].join("");
  const legend = `<div class="topo-legend">
    <span><i class="topo-lg topo-lg-group"></i>模块组/工作包</span>
    <span><i class="topo-lg topo-lg-checkpoint"></i>检查点/里程碑</span>
    <span><i class="topo-lg topo-lg-landing"></i>内容落地项（SYS-LND-*）</span>
    <span><i class="topo-lg topo-lg-merge"></i>模块合流（任务 → INTEG）</span>
    <span><i class="topo-lg topo-lg-qa"></i>全域终验（QA-FINAL）</span>
    <span><i class="topo-lg topo-lg-critical"></i>核心主线</span>
    <span class="topo-legend-tip">点击组/任务可高亮并追踪依赖；连线模式：全部 / 当前相关 / 核心主线</span>
  </div>`;
  const rowCount = Math.max(1, prodGroups.length);
  const bootHtml = bootGroups.map((g) => groupCardHtml(g, model, opts)).join("");
  const groupRowsHtml = prodGroups
    .map((g, idx) => groupCardHtml(g, model, opts, `grid-column: 2; grid-row: ${idx + 2}; align-self: start;`))
    .join("");
  const moduleFirstRow = {};
  const moduleRowSpan = {};
  prodGroups.forEach((g, idx) => {
    if (moduleFirstRow[g.module_id] == null) moduleFirstRow[g.module_id] = idx + 2;
    moduleRowSpan[g.module_id] = (moduleRowSpan[g.module_id] || 0) + 1;
  });
  const integHtml = model.integrations
    .map((it) => {
      const row = moduleFirstRow[it.module_id] || 2;
      const span = moduleRowSpan[it.module_id] || 1;
      return integCardHtml(
        it,
        model,
        opts,
        `grid-column: 3; grid-row: ${row} / span ${span}; align-self: start;`
      );
    })
    .join("");
  const qaHtml = model.qaNodes.map((qa) => qaCardHtml(qa, model, opts)).join("");
  const headSmall =
    summary.production_group_count && summary.parallel_module_count === summary.production_group_count
      ? `${summary.production_group_count} 个模块组 · 并行扇出`
      : `${summary.production_group_count} 个模块组`;
  return `<div class="topo-wrap" id="topo-wrap">
    <div class="topo-summary">
      <div class="topo-summary-head">
        <div>
          <strong>编排结构脉络</strong>
          <span class="topo-summary-sub">基础工程 → 模块组并行生产 → 模块联调合流 → 全域终验</span>
        </div>
        <div class="topo-stats">${statChips}</div>
      </div>
      <p class="topo-insight">${esc(summary.insight)}</p>
      ${legend}
      ${checkpointChainHtml(model)}
      ${interGroupChainHtml(model)}
      ${mergeChainHtml(model)}
    </div>
    <div class="topo-board" id="topo-board">
      <svg class="topo-svg" id="topo-svg" aria-hidden="true"></svg>
      <div class="topo-grid">
        <div class="topo-stage-hdr"><span>① 基础工程</span><small>技术定型 · 里程碑 M0</small></div>
        <div class="topo-stage-hdr"><span>② 模块组并行生产</span><small>${esc(headSmall)}</small></div>
        <div class="topo-stage-hdr"><span>③ 模块联调合流</span><small>${summary.integration_count} 个 INTEG 节点</small></div>
        <div class="topo-stage-hdr"><span>④ 终验发布</span><small>QA-FINAL · 全域封版</small></div>
        <div class="topo-col topo-col-start" style="grid-column: 1; grid-row: 2 / span ${rowCount};">
          ${bootHtml || `<div class="topo-empty-col">暂无基础工程组</div>`}
          <div class="topo-col-note">完成后按检查点解锁 ${summary.production_group_count} 个模块组</div>
        </div>
        ${
          groupRowsHtml ||
          `<div class="topo-empty-col" style="grid-column: 2; grid-row: 2;">暂无生产组（确认技术方案并派发后生成）</div>`
        }
        ${
          integHtml ||
          `<div class="topo-empty-col" style="grid-column: 3; grid-row: 2;">暂无模块联调节点</div>`
        }
        <div class="topo-col topo-col-qa" style="grid-column: 4; grid-row: 2 / span ${rowCount};">
          ${qaHtml || `<div class="topo-empty-col">暂无终验节点</div>`}
        </div>
      </div>
    </div>
  </div>`;
}

function applyTopologyFocusClasses(model, focusNode, edgeMode) {
  const board = document.getElementById("topo-board");
  if (!board) return;
  board.querySelectorAll(".topo-node").forEach((el) => {
    const nid = el.getAttribute("data-topo-node");
    el.classList.toggle("is-focus", Boolean(focusNode && nid === focusNode));
    const related =
      !focusNode ||
      nid === focusNode ||
      model.edges.some((e) => (e.from === focusNode && e.to === nid) || (e.to === focusNode && e.from === nid));
    el.classList.toggle("is-dimmed", edgeMode === "focus" && Boolean(focusNode) && !related);
  });
  board.querySelectorAll(".topo-edge-group").forEach((el) => {
    const from = el.getAttribute("data-from");
    const to = el.getAttribute("data-to");
    const related = !focusNode || from === focusNode || to === focusNode;
    const isCritical = el.classList.contains("is-critical");
    el.classList.toggle("is-focus-edge", Boolean(focusNode) && related);
    el.classList.toggle(
      "is-dimmed",
      (edgeMode === "focus" && Boolean(focusNode) && !related) || (edgeMode === "critical" && !isCritical)
    );
  });
}

function drawTopologyEdges(model, opts) {
  const board = document.getElementById("topo-board");
  const svg = document.getElementById("topo-svg");
  if (!board || !svg || !model) return;
  const bRect = board.getBoundingClientRect();
  const width = Math.max(board.scrollWidth, Math.ceil(bRect.width));
  const height = Math.max(board.scrollHeight, Math.ceil(bRect.height));
  svg.setAttribute("width", String(width));
  svg.setAttribute("height", String(height));
  svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
  const coords = {};
  board.querySelectorAll("[data-topo-node]").forEach((el) => {
    const r = el.getBoundingClientRect();
    coords[el.getAttribute("data-topo-node")] = {
      left: r.left - bRect.left,
      right: r.right - bRect.left,
      top: r.top - bRect.top,
      bottom: r.bottom - bRect.top,
      width: r.width,
      height: r.height,
    };
  });
  const edgeModeValue = (opts && opts.edgeMode) || "all";
  const focusNode = resolveTopologyFocusNode(model, opts && opts.selectedTaskId, opts && opts.selectedGroupId);
  const drawable = model.edges.filter((e) => coords[e.from] && coords[e.to]);
  const outCount = {};
  const inCount = {};
  const outIdx = {};
  const inIdx = {};
  drawable.forEach((e) => {
    outCount[e.from] = (outCount[e.from] || 0) + 1;
    inCount[e.to] = (inCount[e.to] || 0) + 1;
  });
  let html = `<defs>
    <marker id="topo-arrow" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M 0 1 L 9 5 L 0 9 z" fill="rgba(234,231,223,0.42)"></path></marker>
    <marker id="topo-arrow-critical" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M 0 1 L 9 5 L 0 9 z" fill="#d4b475"></path></marker>
  </defs>`;
  drawable.forEach((e) => {
    const s = coords[e.from];
    const t = coords[e.to];
    const oi = outIdx[e.from] || 0;
    outIdx[e.from] = oi + 1;
    const ii = inIdx[e.to] || 0;
    inIdx[e.to] = ii + 1;
    const syBase = s.top + ((oi + 1) / (outCount[e.from] + 1)) * s.height;
    const tyBase = t.top + ((ii + 1) / (inCount[e.to] + 1)) * t.height;
    let d;
    if (t.left >= s.right - 4) {
      const sx = s.right;
      const tx = t.left;
      const dx = Math.max(36, (tx - sx) * 0.48);
      d = `M ${sx.toFixed(1)} ${syBase.toFixed(1)} C ${(sx + dx).toFixed(1)} ${syBase.toFixed(1)}, ${(
        tx - dx
      ).toFixed(1)} ${tyBase.toFixed(1)}, ${tx.toFixed(1)} ${tyBase.toFixed(1)}`;
    } else if (t.right <= s.left + 4) {
      const sx = s.left;
      const tx = t.right;
      const dx = Math.max(36, (sx - tx) * 0.48);
      d = `M ${sx.toFixed(1)} ${syBase.toFixed(1)} C ${(sx - dx).toFixed(1)} ${syBase.toFixed(1)}, ${(
        tx + dx
      ).toFixed(1)} ${tyBase.toFixed(1)}, ${tx.toFixed(1)} ${tyBase.toFixed(1)}`;
    } else {
      // Same-column dependency: loop around the left side to keep direction visible.
      const sx = s.left;
      const tx = t.left;
      const loop = 42 + (oi % 4) * 10;
      d = `M ${sx.toFixed(1)} ${syBase.toFixed(1)} C ${(sx - loop).toFixed(1)} ${syBase.toFixed(1)}, ${(
        tx - loop
      ).toFixed(1)} ${tyBase.toFixed(1)}, ${tx.toFixed(1)} ${tyBase.toFixed(1)}`;
    }
    const cls = ["topo-edge-group", `edge-${e.kind}`, e.critical ? "is-critical" : ""]
      .filter(Boolean)
      .join(" ");
    const marker = e.critical ? "url(#topo-arrow-critical)" : "url(#topo-arrow)";
    html += `<g class="${cls}" data-from="${esc(e.from)}" data-to="${esc(e.to)}" data-edge-kind="${esc(
      e.kind
    )}"><title>${esc(e.label)}</title><path class="topo-edge-hit" d="${d}"></path><path class="topo-edge-line ${
      e.critical ? "is-critical" : ""
    }" d="${d}" marker-end="${marker}"></path></g>`;
  });
  svg.innerHTML = html;
  applyTopologyFocusClasses(model, focusNode, edgeModeValue);
}

function hoverTopologyNode(nodeId) {
  const board = document.getElementById("topo-board");
  if (!board) return;
  board.classList.toggle("has-hover", Boolean(nodeId));
  const relatedNodes = new Set();
  board.querySelectorAll(".topo-edge-group").forEach((el) => {
    const from = el.getAttribute("data-from");
    const to = el.getAttribute("data-to");
    const hit = Boolean(nodeId) && (from === nodeId || to === nodeId);
    el.classList.toggle("is-hover", hit);
    if (hit) {
      relatedNodes.add(from);
      relatedNodes.add(to);
    }
  });
  board.querySelectorAll(".topo-node").forEach((el) => {
    const nid = el.getAttribute("data-topo-node");
    el.classList.toggle("is-hover", Boolean(nodeId) && nid === nodeId);
    el.classList.toggle("is-hover-related", Boolean(nodeId) && nid !== nodeId && relatedNodes.has(nid));
  });
}

function renderTopology() {
  const wrap = document.getElementById("dag-canvas-wrap");
  if (!wrap) return;
  const model = deriveTopology(sessionData, executionOverview, topologyMeta);
  topologyModel = model;
  wrap.innerHTML = buildTopologyHtml(model, {
    selectedTaskId,
    selectedGroupId,
    edgeMode,
  });
  wrap.querySelectorAll(".topo-lineage").forEach((el) => {
    el.addEventListener("click", (ev) => ev.stopPropagation());
    el.addEventListener("keydown", (ev) => ev.stopPropagation());
  });
  wrap.querySelectorAll(".topo-task-chip").forEach((el) => {
    el.addEventListener("click", (ev) => {
      ev.stopPropagation();
      selectTask(el.getAttribute("data-task-id"));
    });
  });
  wrap.querySelectorAll(".topo-integ, .topo-qa").forEach((el) => {
    const tid = el.getAttribute("data-task-id");
    const nid = el.getAttribute("data-topo-node");
    el.addEventListener("click", () => selectTask(tid));
    el.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" || ev.key === " ") {
        ev.preventDefault();
        selectTask(tid);
      }
    });
    el.addEventListener("mouseenter", () => hoverTopologyNode(nid));
    el.addEventListener("mouseleave", () => hoverTopologyNode(null));
  });
  wrap.querySelectorAll(".topo-group").forEach((el) => {
    const gid = el.getAttribute("data-group-id");
    el.addEventListener("click", () => {
      selectedGroupId = selectedGroupId === gid ? null : gid;
      renderTopology();
    });
    el.addEventListener("keydown", (ev) => {
      if (ev.target !== el) return;
      if (ev.key === "Enter" || ev.key === " ") {
        ev.preventDefault();
        selectedGroupId = selectedGroupId === gid ? null : gid;
        renderTopology();
      }
    });
    el.addEventListener("mouseenter", () => hoverTopologyNode(gid));
    el.addEventListener("mouseleave", () => hoverTopologyNode(null));
  });
  requestAnimationFrame(() => drawTopologyEdges(model, { edgeMode, selectedTaskId, selectedGroupId }));
}

function renderDagView() {
  if (!sessionData) return;
  if (dagViewMode === "swimlane") {
    renderDag();
    return;
  }
  renderTopology();
}

function redrawActiveDagEdges() {
  if (!sessionData) return;
  if (dagViewMode === "topology") {
    if (topologyModel) {
      drawTopologyEdges(topologyModel, { edgeMode, selectedTaskId, selectedGroupId });
    }
    return;
  }
  const mainSet = new Set((sessionData.cpm && sessionData.cpm.main_path) || []);
  drawDagEdges(sessionData.edges || [], mainSet);
}

function renderDag() {
  const wrap = document.getElementById("dag-canvas-wrap");
  const tasks = Object.values(sessionData.tasks || {});
  const edges = sessionData.edges || [];
  const mainSet = new Set((sessionData.cpm && sessionData.cpm.main_path) || []);
  const model = topologyModel || deriveTopology(sessionData, executionOverview, topologyMeta);
  topologyModel = model;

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
        .sort((a, b) => {
          const ga = a.gdd_ref || (a.kind === "TECH" ? "BOOTSTRAP" : "ZZ");
          const gb = b.gdd_ref || (b.kind === "TECH" ? "BOOTSTRAP" : "ZZ");
          return ga.localeCompare(gb) || a.task_id.localeCompare(b.task_id);
        });
      html += `<div class="lane-cell">`;
      for (const t of cellTasks) {
        const isSel = t.task_id === selectedTaskId;
        const isCp = mainSet.has(t.task_id);
        const cls = ["task-node", isSel ? "selected" : "", isCp ? "critical" : ""].join(" ");
        const badge = taskModuleBadge(t);
        const ownerGid = model.taskOwner[t.task_id] || null;
        const ownerGroup = ownerGid ? model.groupMap[ownerGid] : null;
        const badgeTip = ownerGroup
          ? `所属模块：${ownerGroup.module_id} ${ownerGroup.module_title}\n执行组：${ownerGroup.group_id}\n检查点：${ownerGroup.checkpoint}`
          : t.gdd_ref
          ? `所属模块：${t.gdd_ref}`
          : "未归入模块组";
        const deltaHtml = t.delta_tag ? `<span class="tag-delta tag-${esc(t.delta_tag)}">${esc(DELTA_TAG_ZH[t.delta_tag] || t.delta_tag)}</span>` : "";
        const skipHtml = t.state === "SKIPPED" ? `<span>${t.skip?.waiver ? "已跳过" : "已阻断"}</span>` : "";
        html += `
          <div class="${cls}" data-task-id="${esc(t.task_id)}" data-module="${esc(ownerGroup ? ownerGroup.module_id : t.gdd_ref || "")}">
            <div class="node-top">
              <span class="node-id-wrap">
                ${badge ? `<span class="node-group-badge" title="${esc(badgeTip)}">${esc(badge)}</span>` : ""}
                <span class="node-id">${esc(t.task_id)}</span>
              </span>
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
  const qaSummary = resolveQaSummary(qaEvidence);
  let qaSummaryRendered = false;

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
    const nonRealWarning = qaSummary
      ? qaSummary.isReal
        ? ""
        : `<div class="qa-g4-warning" data-non-real="1">⚠ 最近 QA-FINAL 不是真实验收（模式：${esc(
            qaSummary.verificationMode === "real" ? "real" : qaSummary.verificationMode === "mock" ? "mock" : "缺失"
          )}，build_smoke：${esc(qaSummary.buildSmokeResult)}${
            qaSummary.blockingReasons.length ? `，阻塞项 ${qaSummary.blockingReasons.length} 条` : ""
          }）。此时封版只代表「流程走完」，不代表真实产出已验证，请谨慎确认。</div>`
      : `<div class="qa-g4-warning" data-non-real="1">⚠ 未找到 QA-FINAL 验收报告，无法确认真实验收状态，请先运行验收再封版。</div>`;
    html += qaSummaryHtml(qaSummary);
    qaSummaryRendered = true;
    html += `
      <div class="gate-card">
        <h4>最终发布确认</h4>
        ${nonRealWarning}
        <div>人工核查项：${manuals.length ? manuals.map(esc).join("；") : "无"}</div>
        <div>已跳过任务：${waived.length ? waived.map(esc).join("、") : "无"}</div>
        <div>待关注提示：${warns.length} 条</div>
        <div class="form-row"><label>如需退回修改，填写任务编号（逗号分隔）</label><input id="g4-reject-ids" placeholder="如 SYS-002" /></div>
        <div class="btn-row">
          <button class="primary-btn" onclick="submitG4('sign_release')">确认发布封版</button>
          <button class="btn btn-warn" onclick="submitG4('reject_tasks')">退回指定任务</button>
        </div>
      </div>`;
  } else if (sessionData.project_state === "RELEASED") {
    html += qaSummaryHtml(qaSummary);
    qaSummaryRendered = true;
    html += `<div class="gate-card">
      <h4>${esc(projectStateLabel("RELEASED", qaSummary))}</h4>
      <div class="qa-summary-row"><span>发布语义</span><strong class="${qaSummary && qaSummary.isReal ? "qa-real" : "qa-warn"}">${
        qaSummary && qaSummary.isReal
          ? "已通过真实 QA-FINAL 验收，可视为真实发布"
          : "流程已完成，但验收非真实/记录缺失，请按「未经验收的完成」理解"
      }</strong></div>
    </div>`;
  }

  // 非封版阶段（制作中 / 待确认方案 / 已暂停等）也要能看到最近一次 QA-FINAL 验收摘要：
  // 它是判断「已完成是否等于真实发布」的唯一依据，不能只藏在 G4 面板里。
  if (qaSummary && !qaSummaryRendered) {
    html += `<div class="qa-history-note">当前项目尚未进入 G4 封版阶段，以下为最近一次 QA-FINAL 验收摘要（历史记录）。</div>`;
    html += qaSummaryHtml(qaSummary);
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
    box.innerHTML = `<div style="color:var(--text-muted)">点击左侧任意任务卡片或模块组内任务，查看任务详情、所属组与依赖关系。</div>`;
    return;
  }
  const t = sessionData.tasks[selectedTaskId];
  const det = selectedTaskDetail || {};
  const tr = det.trace || {};
  const model = topologyModel || deriveTopology(sessionData, executionOverview, topologyMeta);
  const ownerGid = model.taskOwner[selectedTaskId] || null;
  const ownerGroup = ownerGid ? model.groupMap[ownerGid] : null;
  const row = model.taskRows[selectedTaskId] || null;
  const integNode = model.integMap[selectedTaskId] || null;
  const qaNode = model.qaMap[selectedTaskId] || null;
  const lineage = row && row.lineage ? row.lineage : null;
  const upstream = (t.depends_on || []).length
    ? t.depends_on
    : (sessionData.edges || []).filter(([u, v]) => v === selectedTaskId).map(([u]) => u);
  const downstream = (sessionData.edges || []).filter(([u, v]) => u === selectedTaskId).map(([, v]) => v);
  const depLink = (id) => `<button type="button" class="dep-link" data-task-id="${esc(id)}" title="点击查看 ${esc(id)}">${esc(id)}</button>`;
  const moduleTitle = ownerGroup
    ? ownerGroup.module_title
    : integNode
    ? integNode.module_title
    : t.gdd_ref
    ? `模块 ${t.gdd_ref}`
    : "";
  const moduleId = ownerGroup ? ownerGroup.module_id : integNode ? integNode.module_id : t.gdd_ref || "";
  let contextHtml = "";
  if (ownerGroup) {
    contextHtml = `
      <div>所属模块：<strong>${esc(moduleTitle)}</strong> <code>${esc(moduleId)}</code></div>
      <div>执行组：<code>${esc(ownerGroup.group_id)}</code> · 组状态：${esc(groupStatusLabel(ownerGroup.status))}</div>
      <div>检查组/检查点：<code>${esc(ownerGroup.checkpoint)}</code>${ownerGroup.integration_id ? ` · 合流节点 <code>${esc(ownerGroup.integration_id)}</code>` : ""}</div>
      <div>组内进度：${ownerGroup.done_count}/${ownerGroup.task_count} 任务完成（${ownerGroup.progress_pct}%）</div>`;
  } else if (integNode) {
    contextHtml = `
      <div>所属模块：<strong>${esc(moduleTitle)}</strong> <code>${esc(moduleId)}</code></div>
      <div>节点类型：模块联调合流检查点 <code>${esc(integNode.task_id)}</code></div>
      <div>汇入组：${integNode.waiting_groups.map((g) => `<code>${esc(g)}</code>`).join(" + ") || "—"}${integNode.module_checkpoints.length ? `（上游检查点 <code>${esc(integNode.module_checkpoints.join("、"))}</code> → <code>${esc(integNode.task_id)}</code>）` : ""}</div>
      <div>上游任务：${integNode.upstream_done_count}/${integNode.upstream_task_count} 完成</div>`;
  } else if (qaNode) {
    contextHtml = `
      <div>节点类型：全域终验封版节点 <code>${esc(qaNode.task_id)}</code></div>
      <div>汇入：${qaNode.integration_count} 个模块联调节点（${qaNode.integration_done_count}/${qaNode.integration_count} 完成）</div>
      <div>等待联调节点：${qaNode.waiting_integrations.map((id) => `<code>${esc(id)}</code>`).join("、") || "—"}</div>`;
  } else {
    contextHtml = `<div>所属模块：${esc(moduleTitle || "未归入模块组")}${moduleId ? ` <code>${esc(moduleId)}</code>` : ""}</div>`;
  }
  const lineageHtml = lineage
    ? `<div class="detail-section">
        <h4>需求 / 场景血缘</h4>
        ${lineage.tree_path ? `<div>策划树路径：<code>${esc(lineage.tree_path)}</code></div>` : ""}
        ${(lineage.linked_state_ids || []).length ? `<div>关联状态：<code>${esc(lineage.linked_state_ids.slice(0, 8).join("、"))}</code>${lineage.linked_state_ids.length > 8 ? " …" : ""}</div>` : ""}
        ${(lineage.trigger_event_ids || []).length ? `<div>触发事件：<code>${esc(lineage.trigger_event_ids.slice(0, 8).join("、"))}</code>${lineage.trigger_event_ids.length > 8 ? " …" : ""}</div>` : ""}
        ${(lineage.canon_refs || []).length ? `<div>Canon：<code>${esc(lineage.canon_refs.join("、"))}</code></div>` : ""}
        ${lineage.reuse_group ? `<div>复用组：<code>${esc(lineage.reuse_group)}</code></div>` : ""}
      </div>`
    : "";

  let html = `
    <div class="detail-section">
      <h4>${esc(t.task_id)} · ${esc(t.title)}</h4>
      <div>当前状态：<span class="state-pill st-${esc(t.state)}">${esc(taskStateLabel(t.state))}</span>${t.decision_kind ? `（${esc(DECISION_KIND_ZH[t.decision_kind] || t.decision_kind)}）` : ""}</div>
      <div style="margin-top:4px;color:var(--text-muted)">负责分工：${esc(ROLE_LABEL_ZH[t.role] || t.role)} · ${esc(STAGE_LABEL_ZH[t.dev_stage] || t.dev_stage)}</div>
      <div style="margin-top:4px;color:var(--text-muted)">计划排期：第 ${t.es}–${t.ef}h（预计 ${t.estimate_hours}h${t.delay_hours > 0 ? `，延期 ${t.delay_hours}h` : ""}）</div>
      ${t.attempts_failed > 0 ? `<div style="margin-top:4px;color:var(--warn)">已重试 ${t.attempts_failed} 次</div>` : ""}
    </div>

    <div class="detail-section">
      <h4>所属模块与执行组</h4>
      ${contextHtml}
      <div>对应需求：<code>${esc((row && row.req_id) || tr.req_id || t.req_id || "—")}</code></div>
      <div>产出版本：${esc(tr.produced_in_version || t.produced_in_version || sessionData.spec_version || "—")}</div>
    </div>

    <div class="detail-section">
      <h4>依赖与脉络</h4>
      <div>上游依赖：${upstream.length ? upstream.map(depLink).join(" ") : `<span style="color:var(--text-muted)">无（起点）</span>`}</div>
      <div style="margin-top:4px">下游任务：${downstream.length ? downstream.map(depLink).join(" ") : `<span style="color:var(--text-muted)">无（终端）</span>`}</div>
      ${row && row.intra_depends_on && row.intra_depends_on.length ? `<div style="margin-top:4px">组内前置：${row.intra_depends_on.map(depLink).join(" ")}</div>` : ""}
      ${row && row.landing ? `<div style="margin-top:4px">内容落地项：<code>${esc(row.landing_item_id)}</code>（执行层派生，汇总系统与叙事内容）</div>` : ""}
      ${row && row.reuse_group ? `<div style="margin-top:4px">复用组：<code>${esc(row.reuse_group)}</code></div>` : ""}
    </div>

    ${lineageHtml}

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
  box.querySelectorAll(".dep-link").forEach((el) => {
    const tid = el.getAttribute("data-task-id");
    el.addEventListener("click", () => selectTask(tid));
  });
}

async function selectTask(taskId) {
  selectedTaskId = taskId;
  loadedTopologyProjectId = currentProjectId;
  const model = topologyModel || deriveTopology(sessionData, executionOverview, topologyMeta);
  selectedGroupId = model.taskOwner[taskId] || null;
  renderDagView();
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
      if (target === "dag") renderDagView();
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
      renderDagView();
    });
  });

  document.querySelectorAll(".dag-view-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      dagViewMode = btn.getAttribute("data-dag-view") === "swimlane" ? "swimlane" : "topology";
      document.querySelectorAll(".dag-view-btn").forEach((b) => b.classList.toggle("active", b === btn));
      renderDagView();
    });
  });

  document.getElementById("btn-warnings").addEventListener("click", () => {
    document.getElementById("warnings-drawer").classList.toggle("hidden");
  });

  document.getElementById("project-select").addEventListener("change", async (e) => {
    currentProjectId = e.target.value;
    selectedGroupId = null;
    topologyMeta = null;
    topologyModel = null;
    loadedTopologyProjectId = null;
    evidenceProjectId = null;
    evidenceStateKey = null;
    qaEvidence = null;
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
      requestAnimationFrame(() => redrawActiveDagEdges());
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
            selectedGroupId = null;
            topologyMeta = null;
            topologyModel = null;
            loadedTopologyProjectId = null;
            evidenceProjectId = null;
            evidenceStateKey = null;
            qaEvidence = null;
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
            requestAnimationFrame(() => redrawActiveDagEdges());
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

if (typeof module !== "undefined" && module.exports) {
  module.exports = {
    deriveTopology,
    buildTopologyHtml,
    resolveTopologyFocusNode,
    taskModuleBadge,
    buildModeSummary,
    modeSummaryLabel,
    modeSummaryTip,
    summarizeQaReport,
    resolveQaSummary,
    qaSummaryHtml,
    projectStateLabel,
    STAGES,
    ROLES,
    ROLE_ORDER,
  };
} else if (typeof document !== "undefined") {
  bootstrap();
}
