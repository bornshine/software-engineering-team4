/**
 * Item 43 — 全链路状态防抖与阶段可视化前端回归测试：
 *  1. studio_frontend/app.js:
 *     (a) 乱序 pollActiveProjectLive / refreshStudioStatus 旧响应不覆写较新状态；
 *     (b) 10s 定时 refreshStudioStatus 不再顺带重复触发 pollActiveProjectLive；
 *     (c) 持续自动制作波次交接期 optimisticBusy 保持不归零、不闪现「当前空闲」，确认结束/暂停后释放；
 *     (d) 忙转闲短迟滞保护（单次瞬断 busy=false 保持运行态且不归零秒表，连续 2 次确认才切闲；paused=true 立即生效）；
 *     (e) 顶栏工作条优先展示 active_autoruns[0].stage_label / current_task_title / 权威 elapsed_sec。
 *  2. frontend/app.js + frontend/workflow_dag.js:
 *     (a) fetchL3Snap 返回 null 时绝不清空已有同项目 l3LiveSnapshot；单调 state_clock 拦截乱序旧包；
 *     (b) _adaptL3LiveStatus 保留项目级 busy / active_autoruns / state_clock，renderL2ActionBar 识别项目级运行态与阶段文案；
 *     (c) WorkflowDag 将纯 DISPATCHED 归类为待办而非假标 running；active_autoruns.active_group_ids/current_group_id 在任务切换间隙保持节点 running。
 *  3. frontend/execution.js + frontend/screen.js:
 *     (a) 同 last_event_seq 乱序旧 busy=false 响应不倒覆盖已生效的 busy=true；
 *     (b) _renderWorkingBanner 融合后端 stage_label / current_task_title / elapsed_sec，不被本地静态 busyAction 遮蔽；
 *     (c) renderKpiStrip 与 screen.js 在合流验证/后台阶段期间明确展示阶段而非「制作中 0 / 暂无正在制作的任务」。
 *  4. HTML 缓存版本号递增断言。
 *
 * 运行：node tests/test_item43_status_anti_flap_and_stage_ui.mjs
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

function deferred() {
  let resolve, reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

async function flushMicrotasks(rounds = 8) {
  for (let i = 0; i < rounds; i += 1) {
    await Promise.resolve();
  }
}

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
      this.children.push(child);
      child.parentNode = this;
      return child;
    },
    insertBefore(child) {
      this.children.push(child);
      child.parentNode = this;
      return child;
    },
    prepend(child) {
      this.children.unshift(child);
      child.parentNode = this;
    },
    before() {},
    after() {},
    replaceChildren(...items) {
      this.children = items;
      if (this.tagName === "SELECT" && items.length && !this.value) {
        this.value = items[0]?.value || "";
      }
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
    remove() {},
    focus() {},
    click() {},
  };
  Object.defineProperty(el, "id", {
    configurable: true,
    get() {
      return this._id;
    },
    set(v) {
      this._id = String(v);
      if (registry) registry.set(this._id, el);
    },
  });
  return el;
}

function makeDocument(htmlRelPath = null) {
  const registry = new Map();
  const body = makeEl("body", registry);
  const shell = makeEl("div", registry);
  shell.className = "studio-shell";
  const bar = makeEl("header", registry);
  bar.className = "studio-bar";
  const left = makeEl("div", registry);
  left.className = "studio-left";
  if (htmlRelPath) {
    const html = fs.readFileSync(path.join(REPO_ROOT, htmlRelPath), "utf8");
    for (const m of html.matchAll(/\bid="([^"]+)"/g)) {
      if (!registry.has(m[1])) {
        const el = makeEl("div", registry);
        el.id = m[1];
      }
    }
  }
  return {
    _registry: registry,
    hidden: false,
    body,
    documentElement: makeEl("html", registry),
    activeElement: null,
    getElementById(id) {
      return registry.get(id) || null;
    },
    querySelector(sel) {
      if (sel === ".studio-shell") return shell;
      if (sel === ".studio-bar") return bar;
      if (sel === ".studio-left") return left;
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
  };
}

function loadStudioApp({ fetchImpl }) {
  const doc = makeDocument("studio_frontend/index.html");
  const intervals = [];
  const timeouts = [];
  const storage = new Map();
  const sandbox = {
    console,
    Date,
    Math,
    JSON,
    Number,
    String,
    Boolean,
    Array,
    Object,
    Set,
    Map,
    RegExp,
    Promise,
    Error,
    URL,
    URLSearchParams: NodeURLSearchParams,
    document: doc,
    localStorage: {
      getItem: (k) => (storage.has(k) ? storage.get(k) : null),
      setItem: (k, v) => storage.set(k, String(v)),
      removeItem: (k) => storage.delete(k),
    },
    sessionStorage: {
      getItem: () => null,
      setItem: () => {},
      removeItem: () => {},
    },
    fetch: fetchImpl,
    setTimeout(fn, ms) {
      const rec = { id: timeouts.length + 1, fn, ms, cleared: false };
      timeouts.push(rec);
      return rec.id;
    },
    clearTimeout(id) {
      const rec = timeouts.find((t) => t.id === id);
      if (rec) rec.cleared = true;
    },
    setInterval(fn, ms) {
      const rec = { id: intervals.length + 1, fn, ms, cleared: false };
      intervals.push(rec);
      return rec.id;
    },
    clearInterval(id) {
      const rec = intervals.find((t) => t.id === id);
      if (rec) rec.cleared = true;
    },
  };
  sandbox.window = {
    location: { origin: "http://127.0.0.1:8080", hash: "", search: "", href: "http://127.0.0.1:8080/" },
    history: { replaceState() {} },
    addEventListener() {},
    removeEventListener() {},
    postMessage() {},
    localStorage: sandbox.localStorage,
    sessionStorage: sandbox.sessionStorage,
  };
  sandbox.globalThis = sandbox;
  const code = fs.readFileSync(path.join(REPO_ROOT, "studio_frontend", "app.js"), "utf8");
  vm.runInNewContext(code, sandbox, { filename: "studio_frontend/app.js" });
  return { ui: sandbox.__studioUiTruth__, doc, intervals, timeouts };
}

function makeJsonResp(obj, status = 200) {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => obj,
    text: async () => JSON.stringify(obj),
  };
}

// =========================================================================
// 1. studio_frontend/app.js: 乱序轮询、波次交接防闪退、忙转闲迟滞、阶段展示
// =========================================================================
{
  const liveGates = [];
  let liveCallCount = 0;
  let statusCallCount = 0;
  const studioStatusPayload = {
    mode: "live",
    deliberation_mock: false,
    orchestrator_mock: false,
    execution_mock: false,
    execution: { connected: true, projects: ["proj-43"] },
    models_summary: { enabled_count: 2, has_live_models: true },
    links: [
      {
        project_id: "proj-43",
        project_name: "防抖测试项目",
        in_l1: true,
        in_l2: true,
        in_l3: true,
        l3_present: true,
        l2_state: "RUNNING",
        l3_total_groups: 4,
        l3_merged_groups: 1,
      },
    ],
  };

  const fetchImpl = async (url) => {
    const u = String(url);
    if (u.includes("/api/studio/status")) {
      statusCallCount += 1;
      return makeJsonResp(studioStatusPayload);
    }
    if (u.includes("/live-status")) {
      liveCallCount += 1;
      if (liveGates.length > 0) {
        const g = liveGates.shift();
        const data = await g.promise;
        return makeJsonResp(data);
      }
      return makeJsonResp({
        project_id: "proj-43",
        busy: false,
        paused: false,
        total_groups: 4,
        merged_groups: 1,
        executing: [],
        active_autoruns: [],
        pending_reviews: [],
        waiting_dispositions: [],
        pending_group_reviews: [],
        rejected_packages: [],
        ai_errors: [],
        runnable_groups: [{ group_id: "TG-M02", title: "模块2" }],
        state_clock: 1,
        last_event_seq: 1,
      });
    }
    return makeJsonResp({});
  };

  const { ui, doc, intervals } = loadStudioApp({ fetchImpl });
  await flushMicrotasks(6);
  ui.setStudioStatusForTest(studioStatusPayload);
  ui.setActiveProject("proj-43", { broadcast: false, persist: false });
  await flushMicrotasks(6);

  // 1b) 10s 定时 refreshStudioStatus 不再顺带触发 pollActiveProjectLive
  const timer10s = intervals.find((t) => t.ms === 10000 && !t.cleared);
  assert.ok(timer10s, "应注册 10s refreshStudioStatus 定时器");
  const liveBefore10s = liveCallCount;
  await timer10s.fn();
  await flushMicrotasks(6);
  assert.equal(liveCallCount, liveBefore10s, "10s 定时 refreshStudioStatus 不得重复并发触发 pollActiveProjectLive");

  // 1a) 乱序 pollActiveProjectLive：先发慢旧响应(busy=false, state_clock=10)，后发快新响应(busy=true, state_clock=20)
  const slowOld = deferred();
  const fastNew = deferred();
  liveGates.push(slowOld, fastNew);
  const pOld = ui.pollActiveProjectLive();
  const pNew = ui.pollActiveProjectLive();

  fastNew.resolve({
    project_id: "proj-43",
    busy: true,
    paused: false,
    state_clock: 20,
    last_event_seq: 10,
    total_groups: 4,
    merged_groups: 1,
    executing: [],
    active_autoruns: [
      {
        group_id: "TG-M02",
        current_group_id: "TG-M02",
        current_task_id: "SYS-002",
        current_task_title: "物理碰撞引擎",
        stage: "producing_ai",
        stage_label: "正在调用模型生成（glm-5.4）",
        elapsed_sec: 27,
      },
    ],
    pending_reviews: [],
    waiting_dispositions: [],
    pending_group_reviews: [],
    rejected_packages: [],
    ai_errors: [],
    runnable_groups: [],
  });
  await pNew;
  await flushMicrotasks(4);

  assert.equal(ui.getStudioState().liveStatus.busy, true);
  const stripHtmlAfterNew = doc.getElementById("studio-live-strip").innerHTML;
  assert.ok(stripHtmlAfterNew.includes("物理碰撞引擎"), `顶栏应展示 current_task_title：${stripHtmlAfterNew}`);
  assert.ok(stripHtmlAfterNew.includes("正在调用模型生成（glm-5.4）"), `顶栏应展示 stage_label：${stripHtmlAfterNew}`);
  assert.ok(stripHtmlAfterNew.includes("已运行 27s") || stripHtmlAfterNew.includes("已运行 28s"), `顶栏应采用后端权威 elapsed_sec：${stripHtmlAfterNew}`);

  // 现在慢旧响应迟到回来，绝不能覆写较新状态
  slowOld.resolve({
    project_id: "proj-43",
    busy: false,
    paused: false,
    state_clock: 10,
    last_event_seq: 9,
    total_groups: 4,
    merged_groups: 1,
    executing: [],
    active_autoruns: [],
    pending_reviews: [],
    waiting_dispositions: [],
    pending_group_reviews: [],
    rejected_packages: [],
    ai_errors: [],
    runnable_groups: [],
  });
  await pOld;
  await flushMicrotasks(4);
  assert.equal(ui.getStudioState().liveStatus.busy, true, "乱序晚回的旧 busy=false 响应不得覆写新 busy=true 状态");
  assert.equal(ui.getStudioState().liveStatus.state_clock, 20);

  // 1d) 忙转闲迟滞保护：单次瞬时 busy=false（非暂停、无人工项）不立刻闪成「当前空闲」，秒表不归零；第 2 次确认才切闲
  const busySinceBefore = ui.getStudioState().backendBusySince;
  assert.ok(busySinceBefore > 0, "运行态下 backendBusySince 应已锚定");

  const miss1 = deferred();
  liveGates.push(miss1);
  const pMiss1 = ui.pollActiveProjectLive();
  miss1.resolve({
    project_id: "proj-43",
    busy: false,
    paused: false,
    state_clock: 21,
    last_event_seq: 10,
    total_groups: 4,
    merged_groups: 1,
    executing: [],
    active_autoruns: [],
    pending_reviews: [],
    waiting_dispositions: [],
    pending_group_reviews: [],
    rejected_packages: [],
    ai_errors: [],
    runnable_groups: [{ group_id: "TG-M02", title: "模块2" }],
  });
  await pMiss1;
  await flushMicrotasks(4);
  const stripAfterMiss1 = doc.getElementById("studio-live-strip").innerHTML;
  assert.ok(!stripAfterMiss1.includes("当前空闲"), `单次瞬时 busy=false 不得立刻闪回当前空闲：${stripAfterMiss1}`);
  assert.equal(ui.getStudioState().backendBusySince, busySinceBefore, "迟滞窗口内不得将秒表归零");

  const miss2 = deferred();
  liveGates.push(miss2);
  const pMiss2 = ui.pollActiveProjectLive();
  miss2.resolve({
    project_id: "proj-43",
    busy: false,
    paused: false,
    state_clock: 22,
    last_event_seq: 10,
    total_groups: 4,
    merged_groups: 1,
    executing: [],
    active_autoruns: [],
    pending_reviews: [],
    waiting_dispositions: [],
    pending_group_reviews: [],
    rejected_packages: [],
    ai_errors: [],
    runnable_groups: [{ group_id: "TG-M02", title: "模块2" }],
  });
  await pMiss2;
  await flushMicrotasks(4);
  const stripAfterMiss2 = doc.getElementById("studio-live-strip").innerHTML;
  assert.ok(stripAfterMiss2.includes("当前空闲"), `连续 2 次确认 busy=false 后应切回空闲：${stripAfterMiss2}`);

  // paused=true 必须立即生效，不受迟滞影响
  const backBusy = deferred();
  const pauseNow = deferred();
  liveGates.push(backBusy, pauseNow);
  const pBackBusy = ui.pollActiveProjectLive();
  backBusy.resolve({
    project_id: "proj-43",
    busy: true,
    paused: false,
    state_clock: 30,
    last_event_seq: 11,
    total_groups: 4,
    merged_groups: 1,
    executing: [],
    active_autoruns: [{ group_id: "TG-M02", label: "正在执行 TG-M02", elapsed_sec: 5 }],
    pending_reviews: [],
    waiting_dispositions: [],
    pending_group_reviews: [],
    rejected_packages: [],
    ai_errors: [],
  });
  await pBackBusy;
  const pPause = ui.pollActiveProjectLive();
  pauseNow.resolve({
    project_id: "proj-43",
    busy: false,
    paused: true,
    pause_reason: "人工暂停",
    state_clock: 31,
    last_event_seq: 12,
    total_groups: 4,
    merged_groups: 1,
    executing: [],
    active_autoruns: [],
    pending_reviews: [],
    waiting_dispositions: [],
    pending_group_reviews: [],
    rejected_packages: [],
    ai_errors: [],
  });
  await pPause;
  const stripPaused = doc.getElementById("studio-live-strip").innerHTML;
  assert.ok(stripPaused.includes("编排层已暂停"), `paused=true 应立即生效而不受迟滞影响：${stripPaused}`);
  assert.equal(ui.getStudioState().busyHold, null, "paused=true 应立即清理 busyHold");
}

// 1c) 持续自动制作波次交接期 optimisticBusy 零闪退测试
{
  let waveSubmitCount = 0;
  const stepGate = deferred();
  const observedStripHtmls = [];
  const studioStatusPayload = {
    mode: "live",
    deliberation_mock: false,
    orchestrator_mock: false,
    execution_mock: false,
    execution: { connected: true, projects: ["proj-cont"] },
    models_summary: { enabled_count: 2, has_live_models: true },
    links: [
      {
        project_id: "proj-cont",
        project_name: "持续波次测试",
        in_l1: true,
        in_l2: true,
        in_l3: true,
        l3_present: true,
        l2_state: "RUNNING",
        l3_total_groups: 4,
        l3_merged_groups: 1,
      },
    ],
  };

  let currentJobStatus = "running";
  let liveSeq = 1;
  const fetchImpl = async (url) => {
    const u = String(url);
    if (u.includes("/api/studio/status")) {
      return makeJsonResp(studioStatusPayload);
    }
    if (u.includes("/execution/autorun_wave")) {
      waveSubmitCount += 1;
      return makeJsonResp({ job_id: `wave-job-${waveSubmitCount}`, status: "queued" }, 202);
    }
    if (u.includes("/execution/jobs/wave-job-1")) {
      return makeJsonResp({
        job_id: "wave-job-1",
        status: currentJobStatus,
        result: { delivered_groups: ["TG-M01"], steps: [{ action: "deliver" }], errors: [] },
      });
    }
    if (u.includes("/control-jobs/step")) {
      const stepRes = await stepGate.promise;
      return makeJsonResp(stepRes);
    }
    if (u.includes("/live-status")) {
      liveSeq += 1;
      return makeJsonResp({
        project_id: "proj-cont",
        busy: false,
        paused: false,
        state_clock: liveSeq,
        last_event_seq: 5,
        total_groups: 4,
        merged_groups: 2,
        executing: [],
        active_autoruns: [],
        pending_reviews: [],
        waiting_dispositions: [],
        pending_group_reviews: [],
        rejected_packages: [],
        ai_errors: [],
        runnable_groups: [
          { group_id: "TG-M03", title: "模块3" },
          { group_id: "TG-M04", title: "模块4" },
        ],
      });
    }
    return makeJsonResp({});
  };

  const { ui, doc, timeouts } = loadStudioApp({ fetchImpl });
  await flushMicrotasks(6);
  ui.setStudioStatusForTest(studioStatusPayload);
  ui.setActiveProject("proj-cont", { broadcast: false, persist: false });
  await flushMicrotasks(6);

  // 触发第 1 波持续自动制作
  await ui.handleStudioLiveAction("run-wave", "", "");
  await flushMicrotasks(6);
  assert.equal(waveSubmitCount, 1);
  assert.equal(ui.getStudioState().continuousRunPid, "proj-cont");
  assert.ok(ui.getStudioState().optimisticBusy, "第 1 波提交后应保持 optimisticBusy");

  // 模拟第 1 波 succeeded -> 自动进入 syncL2AndUnlockNextWave（此时 L3 busy=false，step 未返回）
  currentJobStatus = "succeeded";
  const poll1 = timeouts.find((t) => t.ms === 2500 && !t.cleared);
  assert.ok(poll1, "应存在 2500ms job poller");
  await poll1.fn();
  await flushMicrotasks(6);

  // 在 step 同步等待期间，optimisticBusy 必须保持交接文案，绝不归零或闪回空闲！
  const duringHandoff = ui.getStudioState();
  assert.ok(duringHandoff.optimisticBusy, "波次 1 完成进入 L2 同步期间不得清空 optimisticBusy");
  assert.ok(
    duringHandoff.optimisticBusy.label.includes("解锁下一波"),
    `交接期应显示解锁下一波文案：${duringHandoff.optimisticBusy.label}`
  );
  observedStripHtmls.push(doc.getElementById("studio-live-strip").innerHTML);
  assert.ok(
    !observedStripHtmls[0].includes("当前空闲"),
    `波次交接期顶栏不得闪现当前空闲：${observedStripHtmls[0]}`
  );

  // 即使交接期间又触发了 pollActiveProjectLive 返回 busy=false，仍保持交接忙碌态
  await ui.pollActiveProjectLive();
  await flushMicrotasks(4);
  const stripMid = doc.getElementById("studio-live-strip").innerHTML;
  assert.ok(!stripMid.includes("当前空闲"), `交接期轮询返回 busy=false 时不得闪退空闲：${stripMid}`);

  // step 同步完成后自动启动第 2 波，全程零闪退
  stepGate.resolve({ status: "SUCCEEDED", result: { dispatched: { dispatched_groups: ["TG-M03", "TG-M04"] }, settled: { errors: [] } } });
  await flushMicrotasks(40);
  assert.equal(waveSubmitCount, 2, "波次 1 同步解锁后应自动衔接第 2 波");
  assert.equal(ui.getStudioState().optimisticBusy?.jobId, "wave-job-2", "第 2 波应无缝接管 optimisticBusy");
}

// =========================================================================
// 2. frontend/app.js + frontend/workflow_dag.js: 保留 L3 快照、项目级 busy 识别、DISPATCHED 防假标
// =========================================================================
{
  const l2Doc = makeDocument("frontend/index.html");
  const l2Module = { exports: {} };
  const l2Sandbox = {
    console,
    Date,
    Math,
    JSON,
    Number,
    String,
    Boolean,
    Array,
    Object,
    Set,
    Map,
    RegExp,
    Promise,
    Error,
    URL,
    URLSearchParams: NodeURLSearchParams,
    document: l2Doc,
    module: l2Module,
    exports: l2Module.exports,
    fetch: async () => makeJsonResp({}),
    EventSource: class FakeEventSource {
      addEventListener() {}
      close() {}
    },
    setTimeout: () => 1,
    clearTimeout: () => {},
    setInterval: () => 1,
    clearInterval: () => {},
    requestAnimationFrame: () => 1,
    WorkflowDag,
  };
  l2Sandbox.window = {
    location: { origin: "http://127.0.0.1:8080", pathname: "/orchestrator/", search: "", hash: "" },
    parent: {},
    frameElement: null,
    addEventListener() {},
    removeEventListener() {},
    postMessage() {},
  };
  l2Sandbox.globalThis = l2Sandbox;
  const l2Code = fs.readFileSync(path.join(REPO_ROOT, "frontend", "app.js"), "utf8");
  vm.runInNewContext(l2Code, l2Sandbox, { filename: "frontend/app.js" });
  const l2App = l2Module.exports;

  // 2a) _applyL3LiveSnapshot 收到 null 不清空同项目有效快照 + state_clock 单调守卫
  l2App.setL2ActionBarTestState({
    projectId: "proj-l2-43",
    session: { project_id: "proj-l2-43", project_state: "RUNNING", tech_profile: { engine_plugin_id: "html5-web" } },
    executionOverview: {
      dispatched: { "TG-M01": { status: "DISPATCHED" }, "TG-M02": { status: "DISPATCHED" } },
      expected_groups: ["TG-M01", "TG-M02"],
    },
    l3Live: null,
  });

  const accepted1 = l2App._applyL3LiveSnapshot(
    {
      project_id: "proj-l2-43",
      busy: true,
      state_clock: 100,
      last_event_seq: 12,
      executing: [{ group_id: "", task_id: "autorun", title: "正在并行推进任务波次" }],
      active_autoruns: [
        {
          group_id: null,
          current_group_id: "TG-M01",
          active_group_ids: ["TG-M01", "TG-M02"],
          current_task_title: "核心循环",
          stage_label: "正在调用模型生成（glm-5.4）",
          elapsed_sec: 19,
        },
      ],
      item_states: { "TG-M01": { "SYS-001": "QUEUED" } },
      integration: { counts: { merged: 0, rejected: 0 } },
    },
    "proj-l2-43"
  );
  assert.equal(accepted1, true);
  assert.equal(l2App.getL2LiveTestState().l3LiveSnapshot.busy, true);
  assert.equal(l2App.getL2LiveTestState().l3LiveSnapshot.state_clock, 100);

  // 拉取失败返回 null -> 绝不清空已有同项目快照！
  const acceptedNull = l2App._applyL3LiveSnapshot(null, "proj-l2-43");
  assert.equal(acceptedNull, false);
  assert.ok(l2App.getL2LiveTestState().l3LiveSnapshot, "fetchL3Snap 返回 null 不得清空已有同项目 l3LiveSnapshot");
  assert.equal(l2App.getL2LiveTestState().l3LiveSnapshot.busy, true);
  assert.equal(l2App.getL2LiveTestState().l3LiveSnapshot._stale, true);

  // 乱序旧 state_clock=80 -> 直接丢弃！
  const acceptedStale = l2App._applyL3LiveSnapshot(
    {
      project_id: "proj-l2-43",
      busy: false,
      state_clock: 80,
      last_event_seq: 11,
      executing: [],
      active_autoruns: [],
      item_states: {},
    },
    "proj-l2-43"
  );
  assert.equal(acceptedStale, false, "旧 state_clock 响应应被丢弃");
  assert.equal(l2App.getL2LiveTestState().l3LiveSnapshot.busy, true);

  // 2b) renderL2ActionBar 识别项目级 busy / active_autoruns（即使组内暂无 EXECUTING 子项）
  l2App.renderL2ActionBar();
  const barHtml = String(l2Doc.getElementById("l2-action-bar").innerHTML || "");
  assert.ok(barHtml.includes("执行中"), `存在项目级 active_autoruns 时 02 行动条徽章应显示执行中：${barHtml}`);
  assert.ok(barHtml.includes("核心循环") && barHtml.includes("正在调用模型生成"), `02 行动条应展示项目级阶段与任务文案：${barHtml}`);
  assert.ok(!barHtml.includes("当前空闲"), `存在项目级 active_autoruns 时 02 行动条不得显示当前空闲：${barHtml}`);

  // 2c) WorkflowDag: 纯 DISPATCHED 不假标 running；active_autoruns 跨间隙保持 running
  const dagTopo = {
    workflow_dag: {
      schema_version: "workflow-dag/v2",
      project_id: "proj-dag-43",
      nodes: [
        {
          id: "M01",
          kind: "module",
          node_type: "module",
          title: "核心玩法",
          group_ids: ["TG-M01"],
          state: "DISPATCHED",
          status_bucket: "running",
          tasks: [
            { task_id: "SYS-001", title: "玩法循环", discipline: "system", state: "DISPATCHED", status_bucket: "running" },
            { task_id: "SYS-002", title: "结算规则", discipline: "system", state: "READY", status_bucket: "queued" },
          ],
        },
        {
          id: "M02",
          kind: "module",
          node_type: "module",
          title: "视听表现",
          group_ids: ["TG-M02"],
          state: "DISPATCHED",
          status_bucket: "running",
          tasks: [
            { task_id: "ART-001", title: "场景绘制", discipline: "art", state: "READY", status_bucket: "queued" },
          ],
        },
      ],
      edges: [],
    },
  };

  // 未拿到 L3 状态时，纯 DISPATCHED 归类为 queued（is-ready-todo），不误染成 running
  const noL3Model = WorkflowDag.buildWorkflowModel(dagTopo, { tasks: {} }, null);
  assert.equal(noL3Model.nodeById.get("M01").status_bucket, "queued", "无 L3 确认时纯 DISPATCHED 应为 queued");
  assert.equal(noL3Model.nodeById.get("M02").status_bucket, "queued", "无 L3 确认时纯 DISPATCHED 模块应为 queued");
  assert.equal(noL3Model.live_counts.running, 0);

  // 任务 1 已 APPROVED、任务 2 仍是 QUEUED（submit -> claim 间隙），但 active_autoruns 携带 active_group_ids=["TG-M01"]
  const gapModel = WorkflowDag.buildWorkflowModel(dagTopo, { tasks: {} }, {
    project_id: "proj-dag-43",
    busy: true,
    executing: [],
    item_states: {
      "TG-M01": { "SYS-001": "APPROVED", "SYS-002": "QUEUED" },
      "TG-M02": { "ART-001": "QUEUED" },
    },
    active_autoruns: [
      {
        group_id: null,
        current_group_id: "TG-M01",
        active_group_ids: ["TG-M01"],
        stage_label: "正在调用模型生成",
      },
    ],
  });
  assert.equal(gapModel.nodeById.get("M01").status_bucket, "running", "active_autoruns 覆盖的 TG-M01 在任务切换间隙应保持 running");
  assert.equal(gapModel.nodeById.get("M02").status_bucket, "queued", "未在运行的 TG-M02 应保持 queued");
}

// =========================================================================
// 3. frontend/execution.js: 同 seq 乱序防倒覆盖、横幅融合后端阶段、KPI 阶段展示
// =========================================================================
{
  const doc = makeDocument("frontend/index.html");
  const apiGetGates = [];
  const apiGetImpl = async (url) => {
    const u = String(url);
    if (u.endsWith("/execution") && apiGetGates.length > 0) {
      const g = apiGetGates.shift();
      return await g.promise;
    }
    return { events: [] };
  };

  const sandbox = {
    console,
    Date,
    Math,
    JSON,
    Number,
    String,
    Boolean,
    Array,
    Object,
    Set,
    Map,
    RegExp,
    Promise,
    Error,
    URLSearchParams: NodeURLSearchParams,
    document: doc,
    IN_STUDIO: true,
    EXECUTION_ENTRY: true,
    EXECUTION_SUMMARY: true,
    withApiBase: (u) => u,
    apiGet: apiGetImpl,
    apiPost: async () => ({}),
    showToast: () => {},
    notifyStudio: () => {},
    esc: (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c])),
    humanizeErrorText: (s) => String(s || ""),
    formatApiError: (e) => String(e?.message || e || ""),
    EventSource: class FakeEventSource {
      addEventListener() {}
      close() {}
    },
    setTimeout: () => 1,
    clearTimeout: () => {},
    setInterval: () => 1,
    clearInterval: () => {},
  };
  sandbox.window = {
    location: { origin: "http://127.0.0.1:8080", search: "", hash: "" },
    parent: null,
    addEventListener() {},
  };
  sandbox.window.parent = sandbox.window;
  sandbox.globalThis = sandbox;

  const execCode = fs.readFileSync(path.join(REPO_ROOT, "frontend", "execution.js"), "utf8");
  vm.runInNewContext(execCode, sandbox, { filename: "frontend/execution.js" });
  const execApi = sandbox.__executionUiTruth__;
  assert.ok(execApi, "execution.js 应暴露 __executionUiTruth__");

  const baseSnap = (overrides = {}) => ({
    project_id: "proj-exec-43",
    project_name: "执行防抖测试",
    spec_version: "v1.0.0",
    last_event_seq: 10,
    mutable: true,
    can_dispatch: true,
    worker_mode: "api",
    paused: false,
    authorization_revoked: false,
    busy: false,
    active_autoruns: [],
    plan: {
      graph_sha256: "abc",
      groups: [
        { group_id: "TG-M01", status: "DISPATCHED", expected_items: 2, task_ids: ["SYS-001", "SYS-002"], depends_on: [] },
      ],
    },
    groups: {
      "TG-M01": {
        group_id: "TG-M01",
        mutable: true,
        state_revision: 1,
        progress: [{ discipline: "system", total: 2, approved: 1, pending: 0, executing: 0, missing: 1 }],
        items: {
          "SYS-001": { task_id: "SYS-001", title: "核心逻辑", discipline: "system", state: "APPROVED", depends_on: [] },
          "SYS-002": { task_id: "SYS-002", title: "物理系统", discipline: "system", state: "QUEUED", depends_on: [] },
        },
      },
    },
    capacity: {
      slots: { total: { used: 0, limit: 10 }, tech: { used: 0, limit: 2 }, system: { used: 0, limit: 4 } },
      pending_review: { count: 0 },
      budget: { blocked: false, cost_used: 0.1, cost_cap: 50, calls_used: 2, calls_cap: 2000 },
    },
    integration: { state: "COLLECTING", counts: { merged: 0, verifying: 0, rejected: 0 } },
    ...overrides,
  });

  // 3a) 同 last_event_seq=10：先发慢响应 busy=false(clock=100)，后发快响应 busy=true(clock=105)
  execApi.prepareRefreshTest("proj-exec-43", baseSnap({ busy: false, state_clock: 99 }));
  const reqSlow = deferred();
  const reqFast = deferred();
  apiGetGates.push(reqSlow, reqFast);

  const r1 = execApi.runRefreshForTest(false);
  const r2 = execApi.runRefreshForTest(false);

  reqFast.resolve(baseSnap({
    busy: true,
    state_clock: 105,
    active_autorun_rev: 2,
    active_autoruns: [
      {
        group_id: "TG-M01",
        current_group_id: "TG-M01",
        current_task_title: "物理系统",
        stage: "producing_ai",
        stage_label: "正在调用模型生成（glm-5.4）",
        elapsed_sec: 33,
      },
    ],
  }));
  await r2;
  await flushMicrotasks(4);
  assert.equal(execApi.getSnapshotForTest().busy, true);

  // 慢请求后到（同 last_event_seq=10，但 reqSeq 更旧且 state_clock 更小）
  reqSlow.resolve(baseSnap({ busy: false, state_clock: 100, active_autorun_rev: 1, active_autoruns: [] }));
  await r1;
  await flushMicrotasks(4);
  assert.equal(execApi.getSnapshotForTest().busy, true, "同 last_event_seq 的旧 busy=false 响应绝不得覆写已生效的 busy=true");

  // 3b) 横幅融合后端阶段：即使存在本地静态 busyAction，也优先展示后端具体任务/阶段/权威耗时
  const bannerHtml = execApi.renderWorkingBannerForTest(
    baseSnap({
      busy: true,
      active_autoruns: [
        {
          group_id: "TG-M01",
          current_group_id: "TG-M01",
          current_task_title: "物理系统",
          stage: "reviewing_ai",
          stage_label: "正在由异构审校模型评审（kimi-k2）",
          elapsed_sec: 48,
        },
      ],
    }),
    { key: "autorun_wave:", action: "autorun_wave", taskId: "", label: "正在并行推进波次…", startedAt: Date.now() - 2000 }
  );
  assert.ok(bannerHtml.includes("物理系统"), `横幅应展示后端 current_task_title：${bannerHtml}`);
  assert.ok(bannerHtml.includes("正在由异构审校模型评审（kimi-k2）"), `横幅应展示后端 stage_label：${bannerHtml}`);
  assert.ok(bannerHtml.includes("已运行 48s"), `横幅应展示后端权威 elapsed_sec：${bannerHtml}`);

  // 3c) 合流验证期间 KPI 显示「合流验证中」而非「制作中 0」
  const verifyingSnap = baseSnap({
    busy: true,
    active_autoruns: [{ group_id: "TG-M01", label: "正在执行总合流验证与合入", stage_label: "合流验证中", elapsed_sec: 12 }],
    integration: { state: "COLLECTING", counts: { merged: 0, verifying: 1, rejected: 0 } },
  });
  const kpiHtml = execApi.renderSnapshotHtmlForTest(verifyingSnap);
  assert.ok(kpiHtml.includes("合流验证中 1"), `合流验证期间 KPI 应展示合流验证中而非制作中 0：${kpiHtml.slice(0, 800)}`);
}

// 3d) frontend/screen.js: 合流验证/后台阶段不显示「暂无正在制作的任务」
{
  const screenDoc = makeDocument("frontend/screen.html");
  const projSel = screenDoc.getElementById("screen-project");
  projSel.tagName = "SELECT";
  const screenSandbox = {
    console,
    Date,
    Math,
    JSON,
    Number,
    String,
    Boolean,
    Array,
    Object,
    Promise,
    Option: function Option(text, value) {
      return { text, value, title: "" };
    },
    URLSearchParams: NodeURLSearchParams,
    document: screenDoc,
    window: { location: { search: "?project=proj-scr" } },
    setInterval: () => 1,
    fetch: async (url) => {
      const u = String(url);
      if (u === "api/projects") {
        return makeJsonResp({ project_items: [{ project_id: "proj-scr", project_name: "大屏阶段测试" }] });
      }
      return makeJsonResp({
        project_id: "proj-scr",
        spec_version: "v1.0.0",
        plan_revision: 1,
        worker_mode: "api",
        last_event_seq: 15,
        busy: true,
        active_autoruns: [
          {
            group_id: "TG-M01",
            current_task_title: "关卡状态机",
            stage_label: "正在调用模型生成",
            elapsed_sec: 65,
          },
        ],
        groups: [
          {
            group_id: "TG-M01",
            status: "DISPATCHED",
            depends_on: [],
            items: [{ task_id: "SYS-001", title: "关卡状态机", discipline: "system", state: "QUEUED", human_review: false }],
          },
        ],
        integration: { state: "COLLECTING", expected_merged: 0, expected_total: 2, counts: { merged: 0, verifying: 0 } },
        events: [],
      });
    },
  };
  const screenCode = fs.readFileSync(path.join(REPO_ROOT, "frontend", "screen.js"), "utf8");
  vm.runInNewContext(screenCode, screenSandbox, { filename: "frontend/screen.js" });
  await flushMicrotasks(25);
  const screenErr = screenDoc.getElementById("screen-status").textContent;
  assert.equal(screenErr, "", `screen.js refresh 不应报错：${screenErr}`);
  const workingHtml = screenDoc.getElementById("working").innerHTML;
  const statsHtml = screenDoc.getElementById("stats").innerHTML;
  assert.ok(!workingHtml.includes("暂无正在制作的任务"), `存在 active_autoruns 时大屏不得显示暂无正在制作的任务：${workingHtml}`);
  assert.ok(workingHtml.includes("关卡状态机") && workingHtml.includes("正在调用模型生成"), `大屏应展示任务与阶段：${workingHtml}`);
  assert.ok(workingHtml.includes("已运行 1m05s"), `大屏应展示权威耗时：${workingHtml}`);
  assert.ok(statsHtml.includes("后台推进中"), `大屏指标卡应展示后台推进中：${statsHtml}`);
}

// =========================================================================
// 4. HTML 缓存版本号递增断言
// =========================================================================
{
  const parseVer = (html, file) => {
    const m = html.match(new RegExp(`${file.replace(".", "\\.")}\\?v=(\\d+)\\.(\\d+)\\.(\\d+)`));
    assert.ok(m, `未找到 ${file}?v=x.y.z`);
    return [Number(m[1]), Number(m[2]), Number(m[3])];
  };
  const verGe = (a, b) =>
    a[0] !== b[0] ? a[0] > b[0] : a[1] !== b[1] ? a[1] > b[1] : a[2] >= b[2];

  const studioHtml = fs.readFileSync(path.join(REPO_ROOT, "studio_frontend", "index.html"), "utf8");
  const frontHtml = fs.readFileSync(path.join(REPO_ROOT, "frontend", "index.html"), "utf8");
  const archHtml = fs.readFileSync(path.join(REPO_ROOT, "frontend", "architecture.html"), "utf8");
  const screenHtml = fs.readFileSync(path.join(REPO_ROOT, "frontend", "screen.html"), "utf8");

  assert.ok(verGe(parseVer(studioHtml, "app.js"), [7, 6, 28]), "studio_frontend/index.html app.js >= 7.6.28");
  assert.ok(verGe(parseVer(frontHtml, "workflow_dag.js"), [7, 6, 2]), "frontend/index.html workflow_dag.js >= 7.6.2");
  assert.ok(verGe(parseVer(frontHtml, "execution.js"), [7, 6, 23]), "frontend/index.html execution.js >= 7.6.23");
  assert.ok(verGe(parseVer(frontHtml, "app.js"), [7, 6, 22]), "frontend/index.html app.js >= 7.6.22");
  assert.ok(verGe(parseVer(archHtml, "workflow_dag.js"), [7, 6, 2]), "frontend/architecture.html workflow_dag.js >= 7.6.2");
  assert.ok(verGe(parseVer(screenHtml, "screen.js"), [7, 6, 2]), "frontend/screen.html screen.js >= 7.6.2");
}

console.log("PASS test_item43_status_anti_flap_and_stage_ui.mjs");
