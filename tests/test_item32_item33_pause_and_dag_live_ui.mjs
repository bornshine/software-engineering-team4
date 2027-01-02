/**
 * Item 32 + Item 33 前端回归（轨道 2）：
 *  Item 32:
 *   1. studio_frontend/app.js: ls.paused=true 时渲染暂停胶囊（禁止显示「当前空闲」），
 *      区分 paused_by_cancel_inflight / 普通编排暂停，并始终渲染「▶ 恢复执行」按钮；
 *      handleStudioLiveAction("resume-execution") 调用 POST /control/resume 并反馈。
 *   2. frontend/execution.js: 合并后的暂停横幅区分文案、内嵌「▶ 恢复执行」按钮，
 *      暂停态隐藏/禁用 autorun / autorunreview 等推进按钮并提示先恢复执行。
 *   3. frontend/app.js: L2=RUNNING 且 L3=paused 时动作条渲染「▶ 恢复制作」而非「⏸ 暂停制作」。
 *  Item 33:
 *   4. frontend/workflow_dag.js: L2 的 INTEG-RUNTIME 为 READY 但 L3 live-status.executing
 *      含 INTEG-RUNTIME / TG-INTEG-RUNTIME 时，总合流 · RUNTIME 节点实时显示「正在制作」，
 *      顶部「正在制作」计数准确为 1，且状态过滤可筛选该节点；回到 QUEUED 恢复「待办」。
 *   5. 02 页在 Studio 壳内可通过 Studio postMessage 通知实时刷新 DAG 状态与计数。
 *
 * 运行：node tests/test_item32_item33_pause_and_dag_live_ui.mjs
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";
import { createRequire } from "node:module";
import { fileURLToPath, URLSearchParams as NodeURLSearchParams } from "node:url";

const require = createRequire(import.meta.url);
const HERE = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(HERE, "..");
const WorkflowDag = require("../frontend/workflow_dag.js");

/* ------------------------------------------------------------------ *
 * 通用假 DOM（与既有前端测试同构）
 * ------------------------------------------------------------------ */
function makeClassList() {
  const set = new Set();
  return {
    add: (...names) => names.forEach((n) => set.add(n)),
    remove: (...names) => names.forEach((n) => set.delete(n)),
    toggle: (name, force) => {
      const on = force === undefined ? !set.has(name) : Boolean(force);
      if (on) set.add(name);
      else set.delete(name);
      return on;
    },
    contains: (name) => set.has(name),
  };
}

function makeEl(tag = "div", registry = null) {
  const el = {
    tagName: String(tag).toUpperCase(),
    style: {},
    dataset: {},
    classList: makeClassList(),
    children: [],
    textContent: "",
    innerHTML: "",
    title: "",
    value: "",
    checked: false,
    src: "",
    parentNode: null,
    _id: "",
    appendChild(child) {
      if (child.parentNode && Array.isArray(child.parentNode.children)) {
        const idx = child.parentNode.children.indexOf(child);
        if (idx >= 0) child.parentNode.children.splice(idx, 1);
      }
      this.children.push(child);
      child.parentNode = this;
      return child;
    },
    insertBefore(child) {
      this.children.push(child);
      child.parentNode = this;
      return child;
    },
    setAttribute(name, value) {
      this[name] = value;
    },
    getAttribute() {
      return null;
    },
    hasAttribute() {
      return false;
    },
    removeAttribute() {},
    addEventListener() {},
    removeEventListener() {},
    querySelector() {
      return null;
    },
    querySelectorAll() {
      return [];
    },
    remove() {
      const parent = this.parentNode;
      if (parent && Array.isArray(parent.children)) {
        const idx = parent.children.indexOf(this);
        if (idx >= 0) parent.children.splice(idx, 1);
      }
      this.parentNode = null;
    },
    focus() {},
    click() {},
    onclick: null,
  };
  Object.defineProperty(el, "id", {
    configurable: true,
    get() {
      return this._id;
    },
    set(value) {
      this._id = String(value);
      if (registry) registry.set(this._id, el);
    },
  });
  return el;
}

function makeDocument(htmlIdsFile = null) {
  const registry = new Map();
  const shell = makeEl("div", registry);
  shell.className = "studio-shell";
  const bar = makeEl("header", registry);
  bar.className = "studio-bar";
  bar.parentNode = shell;
  shell.children.push(bar);
  const left = makeEl("div", registry);
  left.className = "studio-left";
  left.parentNode = bar;
  bar.children.push(left);

  let ids = [];
  if (htmlIdsFile) {
    const html = fs.readFileSync(path.join(REPO_ROOT, htmlIdsFile), "utf8");
    ids = [...html.matchAll(/\bid="([^"]+)"/g)].map((m) => m[1]);
  }
  for (const id of ids) {
    if (registry.has(id)) continue;
    const el = makeEl("div", registry);
    el.id = id;
    el.parentNode = shell;
    shell.children.push(el);
  }
  const document = {
    _registry: registry,
    _shell: shell,
    _bar: bar,
    getElementById(id) {
      return registry.get(id) || null;
    },
    querySelector(selector) {
      if (selector === ".studio-shell") return shell;
      if (selector === ".studio-bar") return bar;
      if (selector === ".studio-left") return left;
      return null;
    },
    querySelectorAll() {
      return [];
    },
    createElement(tag) {
      return makeEl(tag, registry);
    },
    addEventListener() {},
    removeEventListener() {},
    hidden: false,
    activeElement: null,
    body: makeEl("body", registry),
  };
  return document;
}

function okJson(data) {
  return Promise.resolve({ ok: true, status: 200, json: async () => data });
}

async function flushMicrotasks(rounds = 10) {
  for (let i = 0; i < rounds; i += 1) await Promise.resolve();
  await new Promise((resolve) => setImmediate(resolve));
}

/* ------------------------------------------------------------------ *
 * 加载器
 * ------------------------------------------------------------------ */
function loadStudioApp({ fetchImpl = null } = {}) {
  const document = makeDocument("studio_frontend/index.html");
  const timers = [];
  const intervals = [];
  let nextTimerId = 1;
  const localStorageMap = new Map();
  const sandbox = {
    document,
    window: {
      location: { hash: "", search: "", origin: "http://127.0.0.1:8090", pathname: "/" },
      addEventListener() {},
      parent: null,
      localStorage: {
        getItem: (k) => (localStorageMap.has(k) ? localStorageMap.get(k) : ""),
        setItem: (k, v) => localStorageMap.set(k, String(v)),
        removeItem: (k) => localStorageMap.delete(k),
      },
      sessionStorage: {
        getItem: () => "",
        setItem() {},
        removeItem() {},
      },
    },
    history: { replaceState() {} },
    URLSearchParams: NodeURLSearchParams,
    URL,
    setTimeout: (fn, ms) => {
      const id = nextTimerId++;
      timers.push({ id, fn, ms: Number(ms || 0), cleared: false });
      return id;
    },
    clearTimeout: (id) => {
      const t = timers.find((x) => x.id === id);
      if (t) t.cleared = true;
    },
    setInterval: (fn, ms) => {
      const id = nextTimerId++;
      intervals.push({ id, fn, ms, cleared: false });
      return id;
    },
    clearInterval: (id) => {
      const t = intervals.find((x) => x.id === id);
      if (t) t.cleared = true;
    },
    fetch: fetchImpl || (() => Promise.reject(new Error("offline in unit test"))),
    console,
  };
  sandbox.window.parent = sandbox.window;
  sandbox.globalThis = sandbox;
  const context = vm.createContext(sandbox);
  const code = fs.readFileSync(path.join(REPO_ROOT, "studio_frontend", "app.js"), "utf8");
  vm.runInContext(code, context, { filename: "studio_frontend/app.js" });
  return { ui: sandbox.__studioUiTruth__, document, timers, sandbox };
}

function loadExecutionApp({ fetchImpl = null } = {}) {
  const document = makeDocument("frontend/index.html");
  const sandbox = {
    document,
    window: {
      location: { pathname: "/execution/", origin: "http://127.0.0.1:8081", port: "8081", search: "", hash: "" },
      addEventListener() {},
      parent: null,
      fetch: fetchImpl || (() => Promise.reject(new Error("offline in unit test"))),
    },
    IN_STUDIO: true,
    EXECUTION_ENTRY: true,
    EXECUTION_SUMMARY: false,
    API_BASE: "/execution",
    withApiBase: (u) => (String(u || "").startsWith("http") ? u : `/execution${u || ""}`),
    esc: (val) =>
      String(val ?? "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;"),
    console,
    URLSearchParams: NodeURLSearchParams,
    URL,
    setTimeout: () => 0,
    clearTimeout: () => 0,
    setInterval: () => 0,
    clearInterval: () => 0,
  };
  sandbox.window.parent = sandbox.window;
  sandbox.globalThis = sandbox;
  sandbox.fetch = fetchImpl || (() => Promise.reject(new Error("offline in unit test")));
  const context = vm.createContext(sandbox);
  const code = fs.readFileSync(path.join(REPO_ROOT, "frontend", "execution.js"), "utf8");
  vm.runInContext(code, context, { filename: "frontend/execution.js" });
  return { exec: sandbox.__executionUiTruth__, sandbox, document };
}

function loadFrontendL2App() {
  const document = makeDocument();
  for (const id of ["l2-action-bar", "toast-container", "modal-backdrop", "modal-body", "modal-title"]) {
    const el = makeEl("div", document._registry);
    el.id = id;
  }
  const sandbox = {
    document,
    window: {
      location: { pathname: "/orchestrator/", origin: "http://127.0.0.1:8090", search: "", hash: "" },
      addEventListener() {},
      parent: null,
      localStorage: { getItem: () => "", setItem() {}, removeItem() {} },
    },
    module: { exports: {} },
    exports: {},
    console,
    URLSearchParams: NodeURLSearchParams,
    URL,
    setTimeout: () => 0,
    clearTimeout: () => 0,
    setInterval: () => 0,
    clearInterval: () => 0,
    fetch: () => Promise.reject(new Error("offline in unit test")),
  };
  sandbox.window.parent = sandbox.window;
  sandbox.exports = sandbox.module.exports;
  sandbox.globalThis = sandbox;
  const context = vm.createContext(sandbox);
  const code = fs.readFileSync(path.join(REPO_ROOT, "frontend", "app.js"), "utf8");
  vm.runInContext(code, context, { filename: "frontend/app.js" });
  return { app: sandbox.module.exports, document };
}

/* ================================================================== *
 * 1. Studio：暂停状态胶囊 + 始终可用的 ▶ 恢复执行 + /control/resume
 * ================================================================== */
{
  let resumeShouldFail = false;
  const calls = [];
  const updatedLive = {
    project_id: "proj-pause",
    paused: false,
    paused_by_cancel_inflight: false,
    pause_reason: null,
    busy: false,
    total_groups: 2,
    merged_groups: 1,
    total_tasks: 3,
    approved_tasks: 1,
    executing: [],
    active_autoruns: [],
    runnable_groups: [],
    next_runnable: null,
    integration: { state: "COLLECTING" },
  };
  const fetchImpl = (url, opts = {}) => {
    const u = String(url);
    calls.push({
      url: u,
      method: opts.method || "GET",
      headers: opts.headers || {},
      body: opts.body,
    });
    if (u.includes("/control/resume")) {
      if (resumeShouldFail) {
        return Promise.resolve({ ok: false, status: 500, json: async () => ({ message: "编排器不可用" }) });
      }
      return okJson({ ok: true });
    }
    if (u.includes("/live-status")) return okJson(updatedLive);
    if (u.includes("/api/studio/status")) {
      return okJson({
        links: [{ project_id: "proj-pause", in_l2: true, l2_state: "RUNNING", l3_state: "EXECUTING" }],
        modes: { deliberation_mock: true, orchestrator_mock: true, execution_mock: true },
        models_summary: { enabled_count: 0, has_live_models: false },
        engine_plugins_summary: { enabled_count: 1 },
      });
    }
    return okJson({});
  };
  const { ui, document } = loadStudioApp({ fetchImpl });
  await flushMicrotasks(6);
  ui.setActiveProject("proj-pause", { broadcast: false, persist: false });
  ui.setStudioStatusForTest({
    links: [{ project_id: "proj-pause", in_l2: true, l2_state: "RUNNING", l3_state: "EXECUTING" }],
  });

  // 1a) paused_by_cancel_inflight=true：不得显示「当前空闲」，应显示在途任务已停止
  ui.setLiveStatusForTest({
    project_id: "proj-pause",
    paused: true,
    paused_by_cancel_inflight: true,
    pause_reason: "已取消所有在途执行任务",
    busy: false,
    total_groups: 2,
    merged_groups: 1,
    total_tasks: 3,
    approved_tasks: 1,
    executing: [],
    active_autoruns: [],
    runnable_groups: [],
    next_runnable: null,
    integration: { state: "COLLECTING" },
  });
  ui.renderStudioLiveStrip();
  const strip = document.getElementById("studio-live-strip");
  let html = String(strip.innerHTML || "");
  assert.ok(html.includes("已停止在途任务 · 执行已暂停"), `应显示在途任务停止暂停胶囊：${html}`);
  assert.ok(!html.includes("当前空闲"), "暂停时不得显示「当前空闲（无正在执行的任务）」");
  assert.ok(html.includes('data-live-action="resume-execution"'), "暂停时必须渲染恢复执行按钮");
  assert.ok(html.includes('data-studio-live-act="resume-execution"'), "恢复按钮应接入 Studio 动作委托");
  assert.ok(html.includes("▶ 恢复执行"), "恢复按钮文案应清晰");
  assert.ok(!html.includes("⏸ 暂停制作"), "已暂停时不得再显示暂停按钮");
  assert.ok(!html.includes("待同步解锁下一波"), "已暂停时不得落入待解锁下一波提示");

  // 1b) 普通编排层暂停：显示「编排层已暂停」并附 pause_reason
  ui.setLiveStatusForTest({
    project_id: "proj-pause",
    paused: true,
    paused_by_cancel_inflight: false,
    pause_reason: "人工暂停检查",
    busy: false,
    total_groups: 2,
    merged_groups: 0,
    total_tasks: 3,
    approved_tasks: 0,
    executing: [],
    active_autoruns: [],
    runnable_groups: [],
    next_runnable: null,
    integration: { state: "COLLECTING" },
  });
  ui.renderStudioLiveStrip();
  html = String(strip.innerHTML || "");
  assert.ok(html.includes("编排层已暂停"), `应显示编排层暂停胶囊：${html}`);
  assert.ok(html.includes("人工暂停检查"), "有 pause_reason 时应附简短原因提示");
  assert.ok(!html.includes("当前空闲"), "普通暂停同样不得显示当前空闲");
  assert.ok(html.includes("▶ 恢复执行"), "普通暂停同样必须渲染恢复执行按钮");

  // 1c) resume-execution 正确调用 /control/resume，成功后刷新并 toast
  assert.equal(typeof ui.handleStudioLiveAction, "function");
  await ui.handleStudioLiveAction("resume-execution", "", "");
  await flushMicrotasks(8);
  const resumeCall = calls.find((c) => c.url === "/orchestrator/api/projects/proj-pause/control/resume");
  assert.ok(resumeCall, `应调用编排器恢复接口，实际调用：${calls.map((c) => c.url).join(" | ")}`);
  assert.equal(resumeCall.method, "POST");
  assert.equal(String(resumeCall.headers["Content-Type"] || resumeCall.headers["content-type"] || ""), "application/json");
  assert.equal(String(resumeCall.body || ""), "{}");
  const successToast = ui.getToastSnapshot().find((t) => t.msg.includes("已恢复执行"));
  assert.ok(successToast, "恢复成功后应给出清晰 toast 反馈");
  assert.equal(successToast.kind, "ok");

  // 1d) 失败时明确报错误，绝不静默吞错
  resumeShouldFail = true;
  ui.setLiveStatusForTest({
    project_id: "proj-pause",
    paused: true,
    paused_by_cancel_inflight: true,
    pause_reason: "已取消所有在途执行任务",
    busy: false,
    total_groups: 2,
    merged_groups: 1,
    total_tasks: 3,
    approved_tasks: 1,
    executing: [],
    active_autoruns: [],
    runnable_groups: [],
    next_runnable: null,
    integration: { state: "COLLECTING" },
  });
  await ui.handleStudioLiveAction("resume-execution", "", "");
  await flushMicrotasks(6);
  const errToast = ui.getToastSnapshot().find((t) => t.kind === "err" && t.msg.includes("恢复执行失败"));
  assert.ok(errToast, `恢复失败应弹出明确错误 toast，实际：${JSON.stringify(ui.getToastSnapshot())}`);

  // 1e) Studio live-status 变化签名：驱动 02 DAG 刷新通知
  assert.equal(typeof ui.liveStatusDagSignature, "function");
  const sigA = ui.liveStatusDagSignature({ executing: [{ group_id: "TG-INTEG-RUNTIME", task_id: "INTEG-RUNTIME" }] });
  const sigB = ui.liveStatusDagSignature({ executing: [] });
  assert.notEqual(sigA, sigB, "L3 正在执行项变化时 live-status 签名必须变化以触发 DAG 刷新");
  const studioSrc = fs.readFileSync(path.join(REPO_ROOT, "studio_frontend", "app.js"), "utf8");
  assert.ok(studioSrc.includes("studio:live-status-changed"), "Studio 应通过 postMessage 通知 02 页 live-status 变化");
}

/* ================================================================== *
 * 2. execution.js：合并后的暂停横幅 + 恢复入口 + 暂停态隐藏 autorun
 * ================================================================== */
{
  const fetchCalls = [];
  const fetchMock = (url, opts = {}) => {
    fetchCalls.push({ url: String(url), method: opts.method || "GET", headers: opts.headers || {}, body: opts.body });
    return Promise.resolve({ ok: true, status: 200, json: async () => ({ ok: true }) });
  };
  const { exec } = loadExecutionApp({ fetchImpl: fetchMock });
  assert.equal(typeof exec.renderExecutionPauseBanner, "function");
  assert.equal(typeof exec.resolveExecutionPauseState, "function");

  // 2a) 文案区分：取消在途任务暂停 vs 编排层暂停（含 pause_reason）
  const cancelHtml = exec.renderExecutionPauseBanner({ paused: true, paused_by_cancel_inflight: true });
  assert.ok(
    cancelHtml.includes("已手动停止当前在途任务，执行层已暂停；恢复后可继续任务生产与交付。"),
    `取消在途任务暂停文案不符：${cancelHtml}`
  );
  assert.ok(cancelHtml.includes('data-exec-action="resume_execution"'), "暂停横幅应内嵌恢复执行按钮");
  assert.ok(cancelHtml.includes("▶ 恢复执行"), "暂停横幅按钮文案应为 ▶ 恢复执行");

  const orchHtml = exec.renderExecutionPauseBanner({ paused: true, pause_reason: "人工维护窗口", paused_by_cancel_inflight: false });
  assert.ok(orchHtml.includes("编排层已暂停当前项目执行，恢复前新任务生产与交付受限。"), `编排层暂停文案不符：${orchHtml}`);
  assert.ok(orchHtml.includes("人工维护窗口"), "编排层暂停应附上 pause_reason");
  assert.ok(orchHtml.includes('data-exec-action="resume_execution"'));
  assert.equal(exec.renderExecutionPauseBanner({ paused: false }), "", "未暂停不得渲染暂停横幅");

  // 2b) 暂停态渲染：隐藏/禁用 autorun* 按钮并提示先恢复执行
  const baseSnapshot = {
    project_id: "proj-exec",
    project_name: "执行层测试项目",
    spec_version: "v1.0.0",
    interface_version: "exec-v2",
    last_event_seq: 7,
    remote_role: "execution",
    authorization_revoked: false,
    busy: false,
    active_autoruns: [],
    worker_mode: "mock",
    autorun_max_item_retries: 3,
    plan: {
      error: null,
      revision_seq: 1,
      groups: [
        {
          group_id: "TG-1",
          expected_items: 1,
          checkpoint: "TG-1-M1",
          task_ids: ["SYS-1"],
          disciplines_present: ["system"],
          depends_on: [],
          can_dispatch: false,
          status: "DISPATCHED",
          title: "测试组 1",
        },
      ],
    },
    groups: {
      "TG-1": {
        group_id: "TG-1",
        mutable: true,
        blockers: [],
        state_revision: 1,
        delivery: null,
        pending_review: null,
        manifest: { authorization_id: "auth-1" },
        baseline: {},
        items: {
          "SYS-1": {
            task_id: "SYS-1",
            title: "核心玩法逻辑",
            discipline: "system",
            state: "QUEUED",
            rigidity: "FLEX",
            can_claim: true,
            depends_on: [],
            artifact: null,
            blocking: null,
            last_ai_error: null,
            acceptance_criteria: [],
          },
        },
        progress: [{ discipline: "system", approved: 0, pending: 0, executing: 0, missing: 1 }],
      },
    },
    integration: {
      state: "COLLECTING",
      counts: { queued: 0, verifying: 0, merged: 0, rejected: 0, suspended_req_defect: 0, superseded: 0, dirty: 0 },
      packages: [],
      expected_groups: ["TG-1"],
    },
    capacity: {
      slots: {
        total: { used: 0, limit: 10 },
        tech: { used: 0, limit: 2 },
        system: { used: 0, limit: 4 },
        narrative: { used: 0, limit: 3 },
        art: { used: 0, limit: 3 },
        audio: { used: 0, limit: 2 },
      },
      budget: { blocked: false, reason: "", cost_used: 0, cost_cap: 50, calls_used: 0, calls_cap: 2000 },
    },
  };
  const pausedSnap = { ...baseSnapshot, paused: true, paused_by_cancel_inflight: true, pause_reason: "已取消所有在途执行任务" };
  const pausedHtml = exec.renderSnapshotHtmlForTest(pausedSnap);
  assert.ok(pausedHtml.includes('data-exec-paused-banner="1"'), "主界面应显示合并后的暂停横幅");
  assert.ok(pausedHtml.includes("已手动停止当前在途任务，执行层已暂停；恢复后可继续任务生产与交付。"));
  assert.ok(pausedHtml.includes('data-exec-action="resume_execution"'), "主界面暂停横幅应提供恢复执行按钮");
  assert.ok(pausedHtml.includes('data-paused-hint="1"'), "暂停态应提示先恢复执行");
  assert.ok(!pausedHtml.includes('data-exec-action="autorun"'), "暂停态不得暴露 autorun 按钮");
  assert.ok(!pausedHtml.includes('data-exec-action="autorunreview"'), "暂停态不得暴露 autorunreview 按钮");
  assert.ok(!pausedHtml.includes('data-exec-action="autorun_chain"'), "暂停态不得暴露 autorun_chain 按钮");
  assert.ok(!pausedHtml.includes('data-exec-action="autorun_wave"'), "暂停态不得暴露 autorun_wave 按钮");

  const activeSnap = { ...baseSnapshot, paused: false, paused_by_cancel_inflight: false, pause_reason: null };
  const activeHtml = exec.renderSnapshotHtmlForTest(activeSnap);
  assert.ok(
    activeHtml.includes('data-exec-action="autorunreview"') || activeHtml.includes('data-exec-action="autorun"'),
    "未暂停时仍应正常提供 autorun/autorunreview 入口"
  );
  assert.ok(!activeHtml.includes('data-exec-action="resume_execution"'), "未暂停时不应显示恢复执行横幅");

  // 2c) 恢复接口调用：同源 /orchestrator 代理，POST + JSON {}
  const res = await exec.resumeExecutionFromOrchestrator("proj-exec", { fetchImpl: fetchMock });
  assert.equal(res.ok, true);
  const call = fetchCalls.find((c) => c.url === "/orchestrator/api/projects/proj-exec/control/resume");
  assert.ok(call, "执行页应调用 /orchestrator/api/projects/{pid}/control/resume");
  assert.equal(call.method, "POST");
  assert.equal(String(call.headers["Content-Type"] || call.headers["content-type"] || ""), "application/json");
  assert.equal(String(call.body || ""), "{}");

  // 2d) 独立 :8081 无 Studio 代理：404 / 不可达时给出清晰中文提示
  const res404 = await exec.resumeExecutionFromOrchestrator("proj-exec", {
    fetchImpl: () => Promise.resolve({ ok: false, status: 404, json: async () => ({}) }),
  });
  assert.equal(res404.ok, false);
  assert.ok(res404.error.includes("独立执行层模式") && res404.error.includes("Studio"), `404 提示应清晰：${res404.error}`);
  const resNet = await exec.resumeExecutionFromOrchestrator("proj-exec", {
    fetchImpl: () => Promise.reject(new Error("Failed to fetch")),
  });
  assert.equal(resNet.ok, false);
  assert.ok(resNet.error.includes("恢复执行失败") && resNet.error.includes("独立执行层模式"), `不可达提示应清晰：${resNet.error}`);

  // 2e) 源码：两处重复横幅已合并为单一 helper
  const execSrc = fs.readFileSync(path.join(REPO_ROOT, "frontend", "execution.js"), "utf8");
  assert.ok((execSrc.match(/renderExecutionPauseBanner\(snapshot\)/g) || []).length >= 2, "两处渲染入口应复用同一暂停横幅 helper");
  assert.ok(!execSrc.includes('snapshot.paused ? `<div class="exec-banner-warn" role="status">⏸ 编排层已暂停'), "不得残留重复暂停横幅代码");
  assert.ok(execSrc.includes('action === "resume_execution"'), "点击分发器应处理 resume_execution");
}

/* ================================================================== *
 * 3. 02 app.js：L2=RUNNING 且 L3=paused 时渲染「▶ 恢复制作」
 * ================================================================== */
{
  const { app, document } = loadFrontendL2App();
  const bar = document.getElementById("l2-action-bar");
  const baseSession = {
    project_id: "proj-l2",
    project_state: "RUNNING",
    spec_version: "v1.0.0",
    tech_profile: { engine_plugin_id: "html5-web" },
    task_groups: [],
  };
  app.setL2ActionBarTestState({
    session: baseSession,
    runtimeStatus: { paused_by_control: false },
    l3Live: { project_id: "proj-l2", paused: true, pause_reason: "编排层已暂停", groups: {}, integration: { state: "COLLECTING", counts: {} } },
  });
  app.renderL2ActionBar();
  let html = String(bar.innerHTML || "");
  assert.ok(html.includes("▶ 恢复制作"), `L2 RUNNING + L3 paused 应直接渲染恢复制作：${html}`);
  assert.ok(html.includes("resumeL2FromBar()"), "恢复按钮应调用 resumeL2FromBar");
  assert.ok(!html.includes("⏸ 暂停制作"), "L3 已暂停时不得再渲染「⏸ 暂停制作」两步绕行按钮");

  // runtime-status.paused_by_control=true 同样触发恢复制作
  app.setL2ActionBarTestState({
    session: baseSession,
    runtimeStatus: { paused_by_control: true },
    l3Live: { project_id: "proj-l2", paused: false, groups: {} },
  });
  app.renderL2ActionBar();
  html = String(bar.innerHTML || "");
  assert.ok(html.includes("▶ 恢复制作"), "runtimeStatus.paused_by_control 为真时应渲染恢复制作");
  assert.ok(!html.includes("⏸ 暂停制作"));

  // 未暂停且存在已派发/活跃任务处理分支：不应误渲染恢复制作
  app.setL2ActionBarTestState({
    session: baseSession,
    runtimeStatus: { paused_by_control: false },
    l3Live: { project_id: "proj-l2", paused: false, groups: {} },
  });
  app.renderL2ActionBar();
  html = String(bar.innerHTML || "");
  assert.ok(!html.includes("▶ 恢复制作"), "未暂停时不应显示恢复制作");

  // 源码：按钮「开始制作」的恢复分支同样扩展为检查 runtimeStatus.paused_by_control / l3LiveSnapshot.paused
  const appSrc = fs.readFileSync(path.join(REPO_ROOT, "frontend", "app.js"), "utf8");
  const resumeFnIdx = appSrc.indexOf("const l2PausedByControl = Boolean(");
  assert.ok(resumeFnIdx > 0, "btn-auto-run 分支应构造统一暂停判据 l2PausedByControl");
  const resumeSnippet = appSrc.slice(resumeFnIdx, resumeFnIdx + 420);
  assert.ok(resumeSnippet.includes("runtimeStatusData?.paused_by_control"), "顶部恢复分支应覆盖 runtimeStatus.paused_by_control");
  assert.ok(resumeSnippet.includes("l3LiveSnapshot?.paused"), "顶部恢复分支应覆盖 L3 paused");
  assert.ok(resumeSnippet.includes("/control/resume"), "统一暂停判据成立时应调用 /control/resume");
}

/* ================================================================== *
 * 4. Item 33：02 DAG 总合流 · RUNTIME 节点与顶部计数实时同步 L3 执行态
 * ================================================================== */
const DAG_TOPOLOGY = {
  workflow_dag: {
    schema_version: "workflow-dag/v2",
    project_id: "proj-dag",
    project_name: "DAG实时态测试",
    spec_version: "v1.0.0",
    nodes: [
      {
        id: "BOOTSTRAP",
        kind: "bootstrap",
        node_type: "bootstrap",
        task_id: "TECH-001",
        title: "基础工程与技术定型",
        state: "SUCCEEDED",
        status_bucket: "resolved",
        tasks: [
          { task_id: "TECH-001", title: "技术定型与共享契约骨架", discipline: "tech", state: "SUCCEEDED", done: true },
        ],
      },
      {
        id: "M01",
        kind: "module",
        node_type: "module",
        module_id: "M01",
        title: "核心玩法模块",
        group_ids: ["TG-M01"],
        state: "SUCCEEDED",
        status_bucket: "resolved",
        tasks: [
          { task_id: "SYS-001", title: "核心玩法逻辑", discipline: "system", state: "SUCCEEDED", done: true },
          { task_id: "SYS-002", title: "关卡状态机", discipline: "system", state: "SUCCEEDED", done: true },
        ],
      },
      {
        id: "INTEG-GDD-M01",
        kind: "join",
        node_type: "module_merge",
        task_id: "INTEG-GDD-M01",
        title: "核心玩法模块 · 模块合并",
        state: "SUCCEEDED",
        status_bucket: "resolved",
        tasks: [],
      },
      {
        id: "INTEG-RUNTIME",
        kind: "join",
        node_type: "runtime_merge",
        task_id: "INTEG-RUNTIME",
        title: "全局运行时总合流",
        subtitle: "全模块装配与运行基线 · HTML5",
        state: "READY",
        status_bucket: "queued",
        merged_groups: 2,
        total_groups: 3,
        tasks: [],
      },
      {
        id: "FINAL-DELIVERABLE",
        kind: "deliverable",
        node_type: "deliverable",
        task_id: "QA-FINAL",
        title: "最终可玩交付产物",
        project_name: "DAG实时态测试",
        spec_version: "v1.0.0",
        engine_label: "HTML5",
        state: "PENDING",
        status_bucket: "queued",
        tasks: [],
      },
    ],
    edges: [
      { id: "e1", from: "BOOTSTRAP", to: "M01", relation: "dispatch", directed: true },
      { id: "e2", from: "M01", to: "INTEG-GDD-M01", relation: "merge", directed: true },
      { id: "e3", from: "INTEG-GDD-M01", to: "INTEG-RUNTIME", relation: "converge", directed: true },
      { id: "e4", from: "INTEG-RUNTIME", to: "FINAL-DELIVERABLE", relation: "deliver", directed: true },
    ],
  },
};

function dagNodeArticle(html, nodeId) {
  const re = new RegExp(`<article class="[^"]*" data-wf-node="${nodeId}"[\\s\\S]*?</article>`);
  const m = html.match(re);
  assert.ok(m, `未找到节点 ${nodeId} 卡片`);
  return m[0];
}

{
  // 4a) 原始 live-status.executing 含 INTEG-RUNTIME（同时带 TG-INTEG-RUNTIME 组）
  const rawLive = {
    project_id: "proj-dag",
    executing: [
      { group_id: "TG-INTEG-RUNTIME", task_id: "INTEG-RUNTIME", title: "运行时联调：接入真实入口" },
    ],
    item_states: {
      "TG-M01": { "SYS-001": "APPROVED", "SYS-002": "APPROVED" },
      "TG-INTEG-RUNTIME": { "INTEG-RUNTIME": "EXECUTING" },
    },
    pending_reviews: [],
    waiting_dispositions: [],
    pending_group_reviews: [],
    ai_errors: [],
    integration: { state: "COLLECTING", expected_merged: 2, expected_total: 3, counts: { merged: 2, verifying: 0 } },
  };
  const model = WorkflowDag.buildWorkflowModel(DAG_TOPOLOGY, { tasks: {} }, rawLive);
  const rtNode = model.nodeById.get("INTEG-RUNTIME");
  assert.equal(rtNode.status_bucket, "running", "L3 正在执行 INTEG-RUNTIME 时总合流节点应为 running");
  assert.equal(rtNode.status_bucket_label, "正在制作", "总合流节点徽标应为「正在制作」");
  assert.equal(model.live_counts.running, 1, "顶部计数「正在制作」应准确为 1");
  assert.equal(model.live_counts.blocked, 0);
  assert.equal(model.live_counts.total_tasks, 6, "全部计数 = 模块内任务(3) + 无任务汇聚/交付节点(3)");
  assert.equal(model.nodeById.get("INTEG-GDD-M01").status_bucket, "resolved");
  assert.equal(model.nodeById.get("FINAL-DELIVERABLE").status_bucket, "queued");

  const html = WorkflowDag.renderWorkflowDagHtml(model, {});
  assert.ok(html.includes("全部 6"), `顶部筛选条应显示全部 6：${html.slice(0, 400)}`);
  assert.ok(html.includes("正在制作 1"), "顶部筛选条应显示正在制作 1");
  assert.ok(html.includes("已完成 4"), "顶部筛选条应显示已完成 4");
  const rtCard = dagNodeArticle(html, "INTEG-RUNTIME");
  assert.ok(rtCard.includes("总合流 · RUNTIME"), "应渲染总合流 · RUNTIME 节点");
  assert.ok(rtCard.includes("bk-running"), "总合流节点应带运行态高亮样式");
  assert.ok(rtCard.includes("正在制作"), "总合流节点徽标应实时显示正在制作");
  assert.ok(rtCard.includes("data-wf-node=\"INTEG-RUNTIME\""));

  // 状态过滤「正在制作」应能保留总合流节点并弱化其他节点
  const filtered = WorkflowDag.renderWorkflowDagHtml(model, { statusFilter: "running" });
  const rtFilteredCard = dagNodeArticle(filtered, "INTEG-RUNTIME");
  const otherFilteredCard = dagNodeArticle(filtered, "BOOTSTRAP");
  assert.ok(!rtFilteredCard.includes("is-dimmed"), "状态筛选正在制作时总合流节点不得被弱化");
  assert.ok(otherFilteredCard.includes("is-dimmed"), "状态筛选正在制作时已完成节点应被弱化");

  // 4b) executing 仅给 group_id（TG-INTEG-RUNTIME）也必须匹配到总合流节点
  const groupOnlyModel = WorkflowDag.buildWorkflowModel(DAG_TOPOLOGY, { tasks: {} }, {
    project_id: "proj-dag",
    executing: [{ group_id: "TG-INTEG-RUNTIME", task_id: "autorun", title: "自动推进 TG-INTEG-RUNTIME" }],
    pending_reviews: [],
    waiting_dispositions: [],
    pending_group_reviews: [],
    ai_errors: [],
  });
  assert.equal(groupOnlyModel.nodeById.get("INTEG-RUNTIME").status_bucket, "running", "仅 group_id=TG-INTEG-RUNTIME 也应驱动总合流节点");
  assert.equal(groupOnlyModel.live_counts.running, 1, "仅 group_id=TG-INTEG-RUNTIME 时正在制作计数应为 1");

  // 4c) 适配后的 groups[gid].items 形式同样生效
  const adaptedModel = WorkflowDag.buildWorkflowModel(DAG_TOPOLOGY, { tasks: {} }, {
    project_id: "proj-dag",
    groups: {
      "TG-INTEG-RUNTIME": {
        group_id: "TG-INTEG-RUNTIME",
        items: { "INTEG-RUNTIME": { task_id: "INTEG-RUNTIME", title: "运行时联调", state: "EXECUTING" } },
      },
    },
  });
  assert.equal(adaptedModel.nodeById.get("INTEG-RUNTIME").status_bucket, "running");
  assert.equal(adaptedModel.live_counts.running, 1);

  // 4d) 空闲回到 QUEUED：总合流节点恢复「待办」，计数不再显示正在制作
  const idleLive = {
    project_id: "proj-dag",
    executing: [],
    item_states: {
      "TG-M01": { "SYS-001": "APPROVED", "SYS-002": "APPROVED" },
      "TG-INTEG-RUNTIME": { "INTEG-RUNTIME": "QUEUED" },
    },
    pending_reviews: [],
    waiting_dispositions: [],
    pending_group_reviews: [],
    ai_errors: [],
    integration: { state: "COLLECTING", expected_merged: 2, expected_total: 3, counts: { merged: 2, verifying: 0 } },
  };
  const idleModel = WorkflowDag.buildWorkflowModel(DAG_TOPOLOGY, { tasks: {} }, idleLive);
  const idleRt = idleModel.nodeById.get("INTEG-RUNTIME");
  assert.equal(idleRt.status_bucket, "queued", "L3 回到 QUEUED 时总合流节点恢复 queued");
  assert.equal(idleRt.status_bucket_label, "待办", "空闲回到 QUEUED 后节点徽标恢复「待办」");
  assert.equal(idleModel.live_counts.running, 0, "空闲后正在制作计数应为 0");
  assert.equal(idleModel.live_counts.queued, 2, "空闲后 queued = 总合流待办 + 终验未开始");
  assert.equal(idleModel.live_counts.queued_ready, 1, "总合流节点应计入待办而非未开始");
  assert.equal(idleModel.live_counts.total_tasks, 6);
  const idleHtml = WorkflowDag.renderWorkflowDagHtml(idleModel, {});
  const idleRtCard = dagNodeArticle(idleHtml, "INTEG-RUNTIME");
  assert.ok(idleRtCard.includes("bk-queued") && idleRtCard.includes("待办"), "空闲后节点卡片应显示待办");
  assert.ok(idleHtml.includes("正在制作 0"), "空闲后顶部正在制作计数应为 0");
  assert.ok(idleHtml.includes("待办 1 · 未开始 1"), "顶部待办计数应包含总合流节点");

  // 4e) 待审/待裁决/AI 异常实时叠加为异常/待审
  const blockedLive = {
    project_id: "proj-dag",
    executing: [],
    waiting_dispositions: [
      { group_id: "TG-INTEG-RUNTIME", task_id: "INTEG-RUNTIME", title: "运行时联调", kind: "retry_exhausted", reason: "重试耗尽" },
    ],
    pending_reviews: [],
    pending_group_reviews: [],
    ai_errors: [],
  };
  const blockedModel = WorkflowDag.buildWorkflowModel(DAG_TOPOLOGY, { tasks: {} }, blockedLive);
  assert.equal(blockedModel.nodeById.get("INTEG-RUNTIME").status_bucket, "blocked", "待裁决应叠加为异常/待审");
  assert.equal(blockedModel.live_counts.blocked, 1, "异常/待审计数应为 1");
  const blockedHtml = WorkflowDag.renderWorkflowDagHtml(blockedModel, { statusFilter: "blocked" });
  assert.ok(!dagNodeArticle(blockedHtml, "INTEG-RUNTIME").includes("is-dimmed"), "异常/待审筛选应可筛出总合流节点");

  const pendingGroupModel = WorkflowDag.buildWorkflowModel(DAG_TOPOLOGY, { tasks: {} }, {
    project_id: "proj-dag",
    executing: [],
    pending_group_reviews: [{ group_id: "TG-INTEG-RUNTIME", title: "运行时联调", reason: "需要人工确认" }],
    pending_reviews: [],
    waiting_dispositions: [],
    ai_errors: [],
  });
  assert.equal(pendingGroupModel.nodeById.get("INTEG-RUNTIME").status_bucket, "blocked", "pending_group_reviews 应叠加为异常/待审");
  assert.equal(pendingGroupModel.live_counts.blocked, 1);

  const aiErrModel = WorkflowDag.buildWorkflowModel(DAG_TOPOLOGY, { tasks: {} }, {
    project_id: "proj-dag",
    executing: [],
    pending_reviews: [],
    waiting_dispositions: [],
    pending_group_reviews: [],
    ai_errors: [{ group_id: "TG-INTEG-RUNTIME", task_id: "INTEG-RUNTIME", title: "运行时联调", message: "429 限流" }],
  });
  assert.equal(aiErrModel.nodeById.get("INTEG-RUNTIME").status_bucket, "blocked", "ai_errors 应叠加为异常/待审");
  assert.equal(aiErrModel.live_counts.blocked, 1);

  // 4f) 02 页实时刷新：Studio postMessage 通知处理 & _adaptL3LiveStatus 能产出 EXECUTING item
  const l2Src = fs.readFileSync(path.join(REPO_ROOT, "frontend", "app.js"), "utf8");
  assert.ok(l2Src.includes('msg.type === "studio:live-status-changed"'), "02 页应监听 Studio live-status 变化通知");
  assert.ok(l2Src.includes("l3LiveSnapshot = _adaptL3LiveStatus(msg.live_status)"), "收到通知应更新 l3LiveSnapshot");
  const { app: l2App } = loadFrontendL2App();
  const adapted = l2App._adaptL3LiveStatus({
    project_id: "proj-dag",
    executing: [{ group_id: "TG-INTEG-RUNTIME", task_id: "INTEG-RUNTIME", title: "运行时联调", discipline: "system" }],
    item_states: {},
  });
  assert.equal(adapted.groups["TG-INTEG-RUNTIME"].items["INTEG-RUNTIME"].state, "EXECUTING", "适配后的 live-status 应含 EXECUTING item");
  const adaptedLiveModel = WorkflowDag.buildWorkflowModel(DAG_TOPOLOGY, { tasks: {} }, adapted);
  assert.equal(adaptedLiveModel.nodeById.get("INTEG-RUNTIME").status_bucket, "running", "适配后的 live-status 应驱动总合流节点实时正在制作");
  assert.equal(adaptedLiveModel.live_counts.running, 1);
}

console.log("item32_item33_pause_and_dag_live_ui_ok");
