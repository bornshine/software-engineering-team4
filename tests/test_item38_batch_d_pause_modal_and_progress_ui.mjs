/**
 * Item 38 批次 D — 前端轨道回归测试（P0-5A 前端 + P0-5B + P1-4C + P1-5C）：
 *  1. Studio 暂停态弹窗守卫与防死循环：
 *     - ls.paused=true 且存在 rejected_packages / ai_errors / pending_reviews 时：
 *       (a) pollActiveProjectLive 禁止轮询自动把弹窗重复弹起糊脸（多次轮询仍保持关闭）；
 *       (b) 主动打开弹窗后，标题明确区分「当前项目处于暂停态（需先恢复执行）」，
 *           顶部渲染醒目暂停提示条与一键 `▶ 恢复执行`（data-attn-act="resume-execution"）；
 *       (c) 弹窗内触发 autorun 的按钮（rework-group / failover-model）均处于 disabled 状态，
 *           并附清晰提示「请先点击上方「▶ 恢复执行」再继续」；
 *       (d) 即使编程式调用 handleStudioLiveAction("rework-group" / "failover-model") 也被暂停守卫拦截；
 *       (e) 触发 resume-execution 调用 POST /control/resume 后刷新 live-status 并重渲染弹窗解禁按钮。
 *  2. Studio startStudioJobPoller 暂停终态识别：
 *     - 遇到 job.result.stopped_reason="paused"（含 succeeded / failed）及 HTTP 409 ERR_EXEC_PAUSED 时，
 *       优先使用 stop_detail 弹出 warn toast、清空 continuousRunPid 停止自动续跑，不误报 err 也不强弹弹窗。
 *  3. Studio 顶栏 renderStudioLiveStrip 终检进度优先展示：
 *     - 同时存在 executing:[{task_id:"run_qa_final"}] 与 active_autoruns qaRun（含 stage_label 与 current/total）时，
 *       优先走 qaRun 专属终检进度分支展示阶段与 (current/total)，不被通用 execList.length > 0 截胡覆盖。
 *  4. 03 页 frontend/execution.js reset_retries_and_run 暂停态守卫：
 *     - snap.paused=true 时，retry_exhausted 卡片不渲染 reset_retries_and_run，
 *       改为安全按钮 reset_autorun_retries（「仅重置自动重试计数」）+ renderPausedActionHint()；
 *     - 点击分发器在 snapshot.paused=true 时拒绝执行 reset_retries_and_run、不发请求并给出中文提示。
 *
 * 运行：node tests/test_item38_batch_d_pause_modal_and_progress_ui.mjs
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";
import { fileURLToPath, URLSearchParams as NodeURLSearchParams } from "node:url";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(HERE, "..");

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

  if (htmlIdsFile) {
    const html = fs.readFileSync(path.join(REPO_ROOT, htmlIdsFile), "utf8");
    for (const m of html.matchAll(/\bid="([^"]+)"/g)) {
      const id = m[1];
      if (registry.has(id)) continue;
      const el = makeEl("div", registry);
      el.id = id;
      el.parentNode = shell;
      shell.children.push(el);
    }
  }
  return {
    _registry: registry,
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
}

function okJson(data) {
  return Promise.resolve({ ok: true, status: 200, json: async () => data });
}

async function flushMicrotasks(rounds = 10) {
  for (let i = 0; i < rounds; i += 1) await Promise.resolve();
  await new Promise((resolve) => setImmediate(resolve));
}

function loadStudioApp({ fetchImpl = null } = {}) {
  const document = makeDocument("studio_frontend/index.html");
  const timers = [];
  const intervals = [];
  let nextTimerId = 1;
  const localStorageMap = new Map();
  const sessionStorageMap = new Map();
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
        getItem: (k) => (sessionStorageMap.has(k) ? sessionStorageMap.get(k) : ""),
        setItem: (k, v) => sessionStorageMap.set(k, String(v)),
        removeItem: (k) => sessionStorageMap.delete(k),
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

function loadExecutionApp({ fetchImpl = null, toasts = [] } = {}) {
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
    showToast: (msg, kind = "info") => {
      toasts.push({ msg: String(msg || ""), kind });
    },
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
  return { exec: sandbox.__executionUiTruth__, sandbox, document, toasts };
}

/* ================================================================== *
 * 1. [P0-5A 前端 + P1-5C] 暂停态弹窗守卫 + 防 3 秒无限重弹死循环
 * ================================================================== */
{
  let serverPaused = true;
  const fetchCalls = [];
  const makeLivePayload = () => ({
    project_id: "proj-pause-loop",
    paused: serverPaused,
    paused_by_cancel_inflight: serverPaused,
    pause_reason: serverPaused ? "已取消所有在途执行任务" : null,
    busy: false,
    total_groups: 3,
    merged_groups: 1,
    total_tasks: 6,
    approved_tasks: 2,
    executing: [],
    active_autoruns: [],
    runnable_groups: [],
    next_runnable: null,
    pending_reviews: [
      {
        group_id: "G-ART",
        task_id: "ART-001",
        title: "主角立绘",
        discipline: "art",
        files: [],
        acceptance_criteria: [],
      },
    ],
    ai_errors: [
      {
        group_id: "G-AI",
        task_id: "SYS-002",
        title: "核心逻辑",
        discipline: "system",
        model: "demo-model",
        message: "429 限流",
      },
    ],
    rejected_packages: [
      {
        group_id: "G-SYS",
        title: "核心战斗包",
        status: "REJECTED",
        code: "E8_L2_QA_FAILED",
        finding_count: 2,
      },
    ],
    pending_group_reviews: [
      {
        group_id: "G-REV",
        title: "待复核组",
        stage: "deliver",
        reason: "校验未通过",
      },
    ],
    integration: { state: "COLLECTING" },
  });

  const fetchImpl = (url, opts = {}) => {
    const u = String(url);
    fetchCalls.push({ url: u, method: opts.method || "GET" });
    if (u.includes("/live-status")) return okJson(makeLivePayload());
    if (u.includes("/control/resume")) {
      serverPaused = false;
      return okJson({ ok: true });
    }
    if (u.includes("/api/studio/status")) {
      return okJson({
        links: [{ project_id: "proj-pause-loop", in_l2: true, l2_state: "RUNNING", l3_state: "EXECUTING" }],
        modes: { deliberation_mock: true, orchestrator_mock: true, execution_mock: true },
        models_summary: { enabled_count: 1, has_live_models: true },
        engine_plugins_summary: { enabled_count: 1 },
      });
    }
    return okJson({});
  };

  const { ui, document } = loadStudioApp({ fetchImpl });
  await flushMicrotasks(6);
  ui.setStudioStatusForTest({
    links: [{ project_id: "proj-pause-loop", in_l2: true, l2_state: "RUNNING", l3_state: "EXECUTING" }],
  });
  ui.setActiveProject("proj-pause-loop", { broadcast: false, persist: false });
  await flushMicrotasks(4);

  // 1a) ls.paused=true 且存在 rejected_packages：轮询 3 次均禁止自动弹出糊脸！
  for (let i = 0; i < 3; i += 1) {
    await ui.pollActiveProjectLive();
    await flushMicrotasks(4);
    assert.equal(
      ui.getStudioState().attentionOpen,
      false,
      `第 ${i + 1} 次轮询：paused=true 时严禁自动弹起提醒弹窗`
    );
  }
  const stripHtml = String(document.getElementById("studio-live-strip").innerHTML || "");
  assert.ok(stripHtml.includes("⚡ 立即处理"), "顶部状态条仍需保留主动打开弹窗入口");
  assert.ok(stripHtml.includes("▶ 恢复执行"), "顶部状态条仍需保留一键恢复执行入口");

  // 1b) 用户主动点击「⚡ 立即处理」打开弹窗：展示暂停标题、顶部暂停条 + ▶ 恢复执行、并禁用 autorun 按钮
  await ui.handleStudioLiveAction("open-modal", "", "");
  await flushMicrotasks(4);
  assert.equal(ui.getStudioState().attentionOpen, true);
  const modal = document.getElementById("studio-attention-modal");
  assert.equal(modal.classList.contains("hidden"), false, "主动点击后弹窗应显示");
  const pausedModalHtml = String(modal.innerHTML || "");
  assert.ok(
    pausedModalHtml.includes("当前项目处于暂停态（需先恢复执行）"),
    `暂停态弹窗标题应明确区分暂停态：${pausedModalHtml.slice(0, 400)}`
  );
  assert.ok(
    pausedModalHtml.includes("等待人工审核"),
    "同时存在 pending_reviews 时应明确区分暂停态与等待人工审核"
  );
  assert.ok(
    pausedModalHtml.includes('data-attn-pause-banner="1"'),
    "暂停态弹窗顶部应渲染醒目暂停提示条"
  );
  assert.ok(
    pausedModalHtml.includes('data-attn-act="resume-execution"') && pausedModalHtml.includes("▶ 恢复执行"),
    "暂停态弹窗顶部应内嵌一键 ▶ 恢复执行按钮"
  );

  // 检查 rework-group 与 failover-model 按钮处于 disabled 状态并附清晰提示
  const failoverBtnMatch = pausedModalHtml.match(/<button[^>]*data-attn-act="failover-model"[^>]*>/);
  assert.ok(failoverBtnMatch, "弹窗应包含 failover-model 按钮");
  assert.ok(/\bdisabled\b/.test(failoverBtnMatch[0]), `paused=true 时 failover-model 必须 disabled：${failoverBtnMatch[0]}`);

  const reworkBtnMatches = [...pausedModalHtml.matchAll(/<button[^>]*data-attn-act="rework-group"[^>]*>/g)];
  assert.equal(reworkBtnMatches.length, 2, "rejected_pkg 与 group_review 均应有 rework-group 按钮");
  for (const m of reworkBtnMatches) {
    assert.ok(/\bdisabled\b/.test(m[0]), `paused=true 时 rework-group 必须 disabled：${m[0]}`);
  }
  assert.ok(
    pausedModalHtml.includes("请先点击上方「▶ 恢复执行」再继续"),
    "paused=true 时 autorun 按钮旁必须给出先恢复执行的清晰提示"
  );

  // 1c) 编程式直接调用 rework-group / failover-model 同样被暂停守卫拒绝，不得打到后端 autorun/failover 接口
  const callsBeforeGuard = fetchCalls.length;
  await ui.handleStudioLiveAction("rework-group", "G-SYS", "");
  await ui.handleStudioLiveAction("failover-model", "G-AI", "SYS-002", { model: "demo-model" });
  await flushMicrotasks(4);
  assert.equal(fetchCalls.length, callsBeforeGuard, "paused=true 时 rework-group/failover-model 不得发后端请求");
  assert.ok(
    ui.getToastSnapshot().some((t) => t.kind === "warn" && t.msg.includes("恢复执行")),
    "paused=true 拦截应给出 warn 提示"
  );

  // 1d) 在弹窗内触发 resume-execution：调用 /control/resume -> 刷新 live-status -> 弹窗暂停条消失且按钮解禁
  await ui.handleStudioLiveAction("resume-execution", "", "");
  await flushMicrotasks(8);
  assert.ok(
    fetchCalls.some((c) => c.url === "/orchestrator/api/projects/proj-pause-loop/control/resume" && c.method === "POST"),
    "resume-execution 应调用编排器 POST /control/resume"
  );
  const resumedModalHtml = String(modal.innerHTML || "");
  assert.ok(!resumedModalHtml.includes('data-attn-pause-banner="1"'), "恢复执行后弹窗顶部暂停提示条应消失");
  const resumedReworkBtns = [...resumedModalHtml.matchAll(/<button[^>]*data-attn-act="rework-group"[^>]*>/g)];
  assert.equal(resumedReworkBtns.length, 2);
  for (const m of resumedReworkBtns) {
    assert.ok(!/\bdisabled\b/.test(m[0]), `恢复执行后 rework-group 应解禁：${m[0]}`);
  }

  // 1e) 非暂停态下关闭弹窗并清空 dismissed，pollActiveProjectLive 仍可正常自动弹出
  ui.dismissAttentionModal();
  assert.equal(ui.getStudioState().attentionOpen, false);
  // 变更一项内容让 key 变化，验证非暂停态自动弹起未被误伤
  ui.setLiveStatusForTest({
    ...makeLivePayload(),
    paused: false,
    rejected_packages: [{ group_id: "G-NEW", title: "新退回包", status: "REJECTED", code: "E8_L2_QA_FAILED" }],
  });
  const fetchNonPaused = (url) => {
    const u = String(url);
    if (u.includes("/live-status")) {
      return okJson({
        ...makeLivePayload(),
        paused: false,
        rejected_packages: [{ group_id: "G-NEW", title: "新退回包", status: "REJECTED", code: "E8_L2_QA_FAILED" }],
      });
    }
    return okJson({});
  };
  const studio2 = loadStudioApp({ fetchImpl: fetchNonPaused });
  await flushMicrotasks(4);
  studio2.ui.setStudioStatusForTest({
    links: [{ project_id: "proj-pause-loop", in_l2: true, l2_state: "RUNNING", l3_state: "EXECUTING" }],
  });
  studio2.ui.setActiveProject("proj-pause-loop", { broadcast: false, persist: false });
  await studio2.ui.pollActiveProjectLive();
  await flushMicrotasks(4);
  assert.equal(studio2.ui.getStudioState().attentionOpen, true, "非暂停态下有新待处理项时轮询仍应正常弹起");
}

/* ================================================================== *
 * 2. [P0-5A 前端] startStudioJobPoller 识别 stopped_reason="paused" 与 409 ERR_EXEC_PAUSED
 * ================================================================== */
{
  const stepCalls = [];
  let jobRespMode = "succeeded_paused";
  const fetchImpl = (url) => {
    const u = String(url);
    if (u.includes("/control-jobs/step") || u.includes("/execution/autorun_wave")) {
      stepCalls.push(u);
      return okJson({ status: "SUCCEEDED", result: {} });
    }
    if (u.includes("/execution/jobs/job-paused-1")) {
      if (jobRespMode === "succeeded_paused") {
        return okJson({
          status: "succeeded",
          job_id: "job-paused-1",
          result: {
            stopped_reason: "paused",
            stop_detail: "执行层已暂停（人工暂停），本波次已安全停止",
            steps: [],
            errors: [],
          },
        });
      }
      if (jobRespMode === "failed_paused") {
        return okJson({
          status: "failed",
          job_id: "job-paused-1",
          error_code: "ERR_EXEC_PAUSED",
          result: {
            stopped_reason: "paused",
            stop_detail: "后端检测到项目已暂停，已终止自动续跑",
            steps: [],
            errors: [],
          },
        });
      }
      if (jobRespMode === "http_409_paused") {
        return Promise.resolve({
          ok: false,
          status: 409,
          json: async () => ({
            error_code: "ERR_EXEC_PAUSED",
            message: "HTTP 409：执行层处于暂停态，拒绝继续推进",
          }),
        });
      }
    }
    if (u.includes("/live-status")) {
      return okJson({
        project_id: "proj-poller",
        paused: true,
        busy: false,
        total_groups: 2,
        merged_groups: 1,
        executing: [],
        active_autoruns: [],
        runnable_groups: [{ group_id: "G2", title: "第二组" }],
        rejected_packages: [{ group_id: "G1", title: "退回包", status: "REJECTED", code: "E8_L2_QA_FAILED" }],
      });
    }
    return okJson({});
  };

  const { ui, timers } = loadStudioApp({ fetchImpl });
  await flushMicrotasks(4);
  ui.setStudioStatusForTest({
    links: [{ project_id: "proj-poller", in_l2: true, l2_state: "RUNNING", l3_state: "EXECUTING" }],
  });
  ui.setActiveProject("proj-poller", { broadcast: false, persist: false });
  assert.equal(typeof ui.startStudioJobPoller, "function");

  // 2a) status=succeeded + result.stopped_reason="paused"
  ui.setOptimisticBusy("proj-poller", "正在推进…", { jobId: "job-paused-1" });
  ui.startStudioJobPoller("proj-poller", "job-paused-1", "并行波次推进");
  let pollTimer = timers.findLast((t) => t.ms === 2500 && !t.cleared);
  assert.ok(pollTimer, "应注册 2500ms 轮询定时器");
  await pollTimer.fn();
  await flushMicrotasks(8);
  assert.equal(ui.getStudioState().optimisticBusy, null, "paused 终态应释放 optimisticBusy");
  assert.equal(ui.getStudioState().continuousRunPid, "", "paused 终态必须停止自动续跑");
  assert.equal(stepCalls.length, 0, "paused 终态不得继续触发 L2 step / 下一波续跑");
  assert.equal(ui.getStudioState().attentionOpen, false, "paused 终态不得自动弹出糊脸弹窗");
  let toastSnap = ui.getToastSnapshot();
  assert.ok(
    toastSnap.some((t) => t.kind === "warn" && t.msg.includes("执行层已暂停（人工暂停），本波次已安全停止")),
    `应优先用 stop_detail 弹 warn toast，实际：${JSON.stringify(toastSnap)}`
  );
  assert.ok(!toastSnap.some((t) => t.kind === "err"), "paused 终态不得误报 err toast");

  // 2b) status=failed + result.stopped_reason="paused"
  ui.dismissAllToasts();
  jobRespMode = "failed_paused";
  ui.startStudioJobPoller("proj-poller", "job-paused-1", "并行波次推进");
  pollTimer = timers.findLast((t) => t.ms === 2500 && !t.cleared);
  await pollTimer.fn();
  await flushMicrotasks(8);
  toastSnap = ui.getToastSnapshot();
  assert.ok(
    toastSnap.some((t) => t.kind === "warn" && t.msg.includes("后端检测到项目已暂停，已终止自动续跑")),
    `failed+paused 也应弹 warn toast，实际：${JSON.stringify(toastSnap)}`
  );
  assert.ok(!toastSnap.some((t) => t.kind === "err"), "failed+paused 不得误报红框 err");

  // 2c) HTTP 409 ERR_EXEC_PAUSED
  ui.dismissAllToasts();
  jobRespMode = "http_409_paused";
  ui.startStudioJobPoller("proj-poller", "job-paused-1", "并行波次推进");
  pollTimer = timers.findLast((t) => t.ms === 2500 && !t.cleared);
  await pollTimer.fn();
  await flushMicrotasks(8);
  toastSnap = ui.getToastSnapshot();
  assert.ok(
    toastSnap.some((t) => t.kind === "warn" && t.msg.includes("HTTP 409：执行层处于暂停态")),
    `409 ERR_EXEC_PAUSED 应弹 warn toast，实际：${JSON.stringify(toastSnap)}`
  );
  assert.equal(stepCalls.length, 0, "409 paused 后不得继续续跑");
}

/* ================================================================== *
 * 3. [P1-4C] Studio 顶栏优先展示 QA-FINAL 专属 stage_label 与 (current/total)
 * ================================================================== */
{
  const { ui, document } = loadStudioApp();
  await flushMicrotasks(4);
  ui.setStudioStatusForTest({
    links: [{ project_id: "proj-qa", in_l2: true, l2_state: "RUNNING", l3_state: "QA_FINAL_RUNNING" }],
  });
  ui.setActiveProject("proj-qa", { broadcast: false, persist: false });

  // 同时存在 executing:[{task_id:"run_qa_final"}] 与 active_autoruns qaRun
  ui.setLiveStatusForTest({
    project_id: "proj-qa",
    paused: false,
    busy: true,
    total_groups: 4,
    merged_groups: 4,
    total_tasks: 8,
    approved_tasks: 8,
    executing: [
      {
        group_id: "__total__",
        task_id: "run_qa_final",
        title: "终检（QA-FINAL）",
        discipline: "system",
      },
    ],
    active_autoruns: [
      {
        action: "run_qa_final",
        group_id: "__total__",
        label: "正在运行终检（QA-FINAL）",
        stage_label: "无头真实可玩硬门验收",
        current: 3,
        total: 5,
      },
    ],
    integration: { state: "QA_FINAL_RUNNING" },
  });
  ui.renderStudioLiveStrip();
  const stripHtml = String(document.getElementById("studio-live-strip").innerHTML || "");
  assert.ok(stripHtml.includes("正在运行终检（QA-FINAL）"), `应展示终检主文案：${stripHtml}`);
  assert.ok(stripHtml.includes("无头真实可玩硬门验收"), `应展示 qaRun.stage_label：${stripHtml}`);
  assert.ok(stripHtml.includes("(3/5)"), `应展示 (current/total) 进度计数：${stripHtml}`);
  assert.ok(!stripHtml.includes("AI 正在做："), `不得被通用 execList 分支截胡成「AI 正在做：…」：${stripHtml}`);

  // 回归校验：普通非 QA-FINAL 任务仍走 execList 分支
  ui.setLiveStatusForTest({
    project_id: "proj-qa",
    paused: false,
    busy: true,
    total_groups: 4,
    merged_groups: 2,
    executing: [
      {
        group_id: "G-SYS",
        task_id: "SYS-001",
        title: "战斗状态机",
        discipline: "system",
      },
    ],
    active_autoruns: [{ group_id: "G-SYS", action: "autorun" }],
    integration: { state: "COLLECTING" },
  });
  ui.renderStudioLiveStrip();
  const normalStripHtml = String(document.getElementById("studio-live-strip").innerHTML || "");
  assert.ok(normalStripHtml.includes("AI 正在做：战斗状态机"), `常规任务应继续走 execList 分支：${normalStripHtml}`);
}

/* ================================================================== *
 * 4. [P0-5B] 03 页 frontend/execution.js reset_retries_and_run 暂停态守卫
 * ================================================================== */
{
  const fetchCalls = [];
  const toasts = [];
  const fetchImpl = (url, opts = {}) => {
    fetchCalls.push({ url: String(url), method: opts.method || "GET" });
    return okJson({});
  };
  const { exec } = loadExecutionApp({ fetchImpl, toasts });

  const baseSnap = {
    project_id: "proj-exec-pause",
    spec_version: "v1.0.0",
    remote_role: "execution",
    autorun_max_item_retries: 2,
    paused: true,
    pause_reason: "已取消所有在途执行任务",
    plan: { groups: [{ group_id: "G-1", title: "核心组", task_ids: ["SYS-002"], expected_items: 1 }] },
    integration: { state: "COLLECTING", packages: [] },
    groups: {
      "G-1": {
        group_id: "G-1",
        mutable: true,
        progress: [],
        events: [],
        blockers: [],
        manifest: { authorization_id: "auth-1", title: "核心组", tasks: [] },
        items: {
          "SYS-002": {
            task_id: "SYS-002",
            title: "存量重试耗尽任务",
            discipline: "system",
            state: "SCREEN_REJECTED",
            autorun_retry_count: 3,
            depends_on: [],
            history: [],
            acceptance_criteria: [],
            write_scope: [],
            versions: [],
            artifact: {
              files: [],
              checks: [{ check_id: "SYS.L1.v1", result: "FAIL", detail: "SCN-001 断言失败" }],
            },
          },
        },
      },
    },
  };

  // 4a) paused=true 时不渲染 reset_retries_and_run，改为 reset_autorun_retries + 暂停提示
  const pausedHtml = exec.buildInlineDispositionHtml(baseSnap, { inStudio: true, busy: false });
  assert.ok(
    !pausedHtml.includes('data-exec-action="reset_retries_and_run"'),
    `paused=true 时严禁渲染 reset_retries_and_run：${pausedHtml}`
  );
  assert.ok(
    !pausedHtml.includes("重置自动重试并继续运行"),
    "paused=true 时不得出现「重置自动重试并继续运行」按钮文案"
  );
  assert.ok(
    pausedHtml.includes('data-exec-action="reset_autorun_retries"'),
    "paused=true 时应渲染安全的 reset_autorun_retries 按钮"
  );
  assert.ok(
    pausedHtml.includes("仅重置自动重试计数"),
    "paused=true 时安全按钮文案应明确为「仅重置自动重试计数」"
  );
  assert.ok(
    pausedHtml.includes('data-paused-hint="1"') && pausedHtml.includes("▶ 恢复执行"),
    "paused=true 时应附 renderPausedActionHint() 提示先恢复执行"
  );

  // 4b) paused=false 时恢复渲染 reset_retries_and_run
  const runningHtml = exec.buildInlineDispositionHtml({ ...baseSnap, paused: false }, { inStudio: true, busy: false });
  assert.ok(
    runningHtml.includes('data-exec-action="reset_retries_and_run"') && runningHtml.includes("重置自动重试并继续运行"),
    "paused=false 时应保持原「重置自动重试并继续运行」按钮"
  );

  // 4c) 点击分发器防呆检查：paused=true 时直接拒绝 reset_retries_and_run，不发请求并给中文提示
  assert.equal(typeof exec.triggerBoardActionForTest, "function");
  const dispatchRes = exec.triggerBoardActionForTest(baseSnap, "reset_retries_and_run", "SYS-002", "G-1");
  await flushMicrotasks(4);
  assert.equal(fetchCalls.length, 0, "paused=true 时点击分发器必须拦截 reset_retries_and_run，不得发后端请求");
  assert.ok(
    dispatchRes.notice.includes("暂停") && dispatchRes.notice.includes("恢复执行"),
    `应返回清晰中文暂停提示，实际：${JSON.stringify(dispatchRes)}`
  );
  assert.ok(
    toasts.some((t) => t.kind === "warn" && t.msg.includes("恢复执行")),
    `应同时触发 warn toast，实际：${JSON.stringify(toasts)}`
  );
}

/* ================================================================== *
 * 5. 缓存版本号递增校验
 * ================================================================== */
{
  const semverGte = (ver, min) => {
    const a = ver.map(Number);
    const b = min.map(Number);
    for (let i = 0; i < 3; i += 1) {
      if (a[i] !== b[i]) return a[i] > b[i];
    }
    return true;
  };
  const studioHtml = fs.readFileSync(path.join(REPO_ROOT, "studio_frontend", "index.html"), "utf8");
  const execIndexHtml = fs.readFileSync(path.join(REPO_ROOT, "frontend", "index.html"), "utf8");
  const appVer = studioHtml.match(/app\.js\?v=(\d+)\.(\d+)\.(\d+)/);
  assert.ok(appVer, "studio_frontend/index.html 必须包含 app.js?v=x.y.z");
  assert.ok(
    semverGte(appVer.slice(1, 4), [7, 6, 26]),
    `studio_frontend/index.html app.js 缓存版本号应 >= 7.6.26，实际：${appVer[0]}`
  );
  const execVer = execIndexHtml.match(/execution\.js\?v=(\d+)\.(\d+)\.(\d+)/);
  assert.ok(execVer, "frontend/index.html 必须包含 execution.js?v=x.y.z");
  assert.ok(
    semverGte(execVer.slice(1, 4), [7, 6, 22]),
    `frontend/index.html execution.js 缓存版本号应 >= 7.6.22，实际：${execVer[0]}`
  );
}

console.log("PASS test_item38_batch_d_pause_modal_and_progress_ui.mjs");
