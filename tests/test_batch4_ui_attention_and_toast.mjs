/**
 * Batch 4 · 轨道 B 前端改造验证：
 *  1. frontend/app.js 与 studio_frontend/app.js Toast 相同错误去重 ×N + 同屏最多 3 条 + 全部关闭；
 *  2. countL3HumanAttention 聚合 WAITING_DISPOSITION / PENDING_GOD / 存量重试耗尽 SCREEN_REJECTED，
 *     并驱动 L2「待你确认」非 0 与 03 定位卡片；
 *  3. frontend/execution.js 顶部置顶处置卡统一渲染 WAITING_DISPOSITION 与存量重试耗尽 SCREEN_REJECTED
 *     （含失败明细、last_ai_error、重置按钮与前往 02 核对场景按钮）；
 *  4. studio_frontend/app.js 202 异步提交后不立即清 optimisticBusy，paused_for_human 不误报红框错误；
 *  5. frontend/app.js 已剔除 [data-dag-view] 死点击监听，仍保留拓扑/架构渲染函数。
 *
 * 运行：node tests/test_batch4_ui_attention_and_toast.mjs
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";
import { fileURLToPath, URLSearchParams as NodeURLSearchParams } from "node:url";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(HERE, "..");

/* ------------------------------------------------------------------ *
 * 通用假 DOM（支持 classList / remove / appendChild / id 注册）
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

function makeSimpleToastDocument() {
  const registry = new Map();
  const container = makeEl("div", registry);
  container.id = "toast-container";
  const document = {
    _registry: registry,
    getElementById(id) {
      return registry.get(id) || null;
    },
    querySelector() {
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
    body: makeEl("body", registry),
  };
  return { document, container };
}

function makeStudioDocument() {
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

  const indexHtml = fs.readFileSync(path.join(REPO_ROOT, "studio_frontend", "index.html"), "utf8");
  const ids = [...indexHtml.matchAll(/\bid="([^"]+)"/g)].map((m) => m[1]);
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
  return { document, registry };
}

function loadFrontendApp() {
  const { document, container } = makeSimpleToastDocument();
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
  return { app: sandbox.module.exports, document, container };
}

function loadExecution() {
  const { document } = makeStudioDocument();
  const indexHtml = fs.readFileSync(path.join(REPO_ROOT, "frontend", "index.html"), "utf8");
  for (const id of [...indexHtml.matchAll(/\bid="([^"]+)"/g)].map((m) => m[1])) {
    if (!document._registry.has(id)) {
      const el = makeEl("div", document._registry);
      el.id = id;
    }
  }
  const sandbox = {
    document,
    window: {
      location: { pathname: "/execution/", origin: "http://127.0.0.1:8081", search: "", hash: "" },
      addEventListener() {},
      parent: null,
    },
    esc: (val) =>
      String(val ?? "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;"),
    console,
    URLSearchParams: NodeURLSearchParams,
    setTimeout: () => 0,
    clearTimeout: () => 0,
    setInterval: () => 0,
    clearInterval: () => 0,
  };
  sandbox.window.parent = sandbox.window;
  sandbox.globalThis = sandbox;
  const context = vm.createContext(sandbox);
  const code = fs.readFileSync(path.join(REPO_ROOT, "frontend", "execution.js"), "utf8");
  vm.runInContext(code, context, { filename: "frontend/execution.js" });
  return { exec: sandbox.__executionUiTruth__, sandbox };
}

function loadStudioApp({ fetchImpl = null } = {}) {
  const { document } = makeStudioDocument();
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

async function flushMicrotasks(rounds = 10) {
  for (let i = 0; i < rounds; i += 1) await Promise.resolve();
  await new Promise((resolve) => setImmediate(resolve));
}

/* ------------------------------------------------------------------ *
 * 1. Toast：相同 (kind,msg) 去重 ×N，同屏最多 3 条，一键全部关闭
 * ------------------------------------------------------------------ */
{
  const { app, container } = loadFrontendApp();
  assert.equal(typeof app.showToast, "function");
  app.showToast("同一错误", "error");
  app.showToast("同一错误", "error");
  app.showToast("同一错误", "error");
  let snap = app.getToastSnapshot();
  assert.equal(snap.length, 1, "相同 (kind,msg) 应合并为一条在屏 toast");
  assert.equal(snap[0].count, 3);
  const toastEl = container.children.find((el) => String(el.className || "").includes("toast-error"));
  assert.ok(toastEl, "DOM 中应存在 error toast");
  assert.ok(
    toastEl.children.some((c) => c.textContent === "×3"),
    `重复计数徽章应显示 ×3，实际：${toastEl.children.map((c) => c.textContent).join("|")}`
  );
  assert.ok(toastEl.children.some((c) => String(c.className || "").includes("toast-close")), "错误 toast 应带关闭按钮");
  let allBtn = container.children.find((el) => String(el.className || "").includes("toast-all-close"));
  assert.ok(allBtn, "存在错误提示时应提供「全部关闭」入口");
  assert.equal(allBtn.textContent, "全部关闭");

  app.showToast("错误二", "error");
  app.showToast("错误三", "error");
  app.showToast("错误四", "error");
  snap = app.getToastSnapshot();
  assert.equal(snap.length, 3, "同屏最多保留 3 条 toast");
  assert.equal(snap.map((x) => x.msg).join("|"), "错误二|错误三|错误四", "超出上限应淘汰最旧项");
  app.dismissAllToasts();
  assert.equal(app.getToastSnapshot().length, 0, "全部关闭后应清空 toast");
}

{
  const { ui, document } = loadStudioApp();
  assert.equal(typeof ui.toast, "function");
  ui.toast("同一错误", "err");
  ui.toast("同一错误", "err");
  ui.toast("同一错误", "err");
  let snap = ui.getToastSnapshot();
  assert.equal(snap.length, 1, "studio 相同 (kind,msg) 应合并");
  assert.equal(snap[0].count, 3);
  const root = document.getElementById("studio-toast-root");
  assert.ok(root, "studio index.html 应保留 #studio-toast-root");
  const toastEl = root.children.find((el) => String(el.className || "").startsWith("studio-toast "));
  assert.ok(toastEl, "studio toast 应追加到 #studio-toast-root");
  assert.ok(
    toastEl.children.some((c) => c.textContent === "×3"),
    `studio 重复计数徽章应显示 ×3，实际：${toastEl.children.map((c) => c.textContent).join("|")}`
  );
  const allBtn = root.children.find((el) => String(el.className || "").includes("studio-toast-all"));
  assert.ok(allBtn, "studio 存在错误提示时应提供「全部关闭」按钮");
  assert.equal(allBtn.textContent, "全部关闭");
  ui.toast("错误二", "err");
  ui.toast("错误三", "err");
  ui.toast("错误四", "err");
  snap = ui.getToastSnapshot();
  assert.equal(snap.length, 3, "studio 同屏最多保留 3 条 toast");
  assert.equal(snap.map((x) => x.msg).join("|"), "错误二|错误三|错误四", "studio 超出上限应淘汰最旧项");
  ui.dismissAllToasts();
  assert.equal(ui.getToastSnapshot().length, 0, "studio 全部关闭后应清空");
}

/* ------------------------------------------------------------------ *
 * 2. countL3HumanAttention 聚合 + L2「待你确认」非 0 + 侧栏 03 定位卡片
 * ------------------------------------------------------------------ */
{
  const { app } = loadFrontendApp();
  assert.equal(typeof app.countL3HumanAttention, "function");

  const snapshot = {
    project_id: "proj-test",
    autorun_max_item_retries: 3,
    groups: {
      "G-WD": {
        group_id: "G-WD",
        mutable: true,
        items: {
          "SYS-001": {
            task_id: "SYS-001",
            title: "待人工裁决任务",
            discipline: "system",
            state: "WAITING_DISPOSITION",
            blocking: { kind: "retry_exhausted", reason: "多次返工耗尽" },
          },
        },
      },
      "G-PG": {
        group_id: "G-PG",
        mutable: true,
        items: {
          "ART-001": {
            task_id: "ART-001",
            title: "主视觉待审",
            discipline: "art",
            state: "PENDING_GOD",
          },
        },
      },
      "G-EX": {
        group_id: "G-EX",
        mutable: true,
        items: {
          "SYS-002": {
            task_id: "SYS-002",
            title: "存量重试耗尽任务",
            discipline: "system",
            state: "SCREEN_REJECTED",
            autorun_retry_count: 4,
            artifact: { checks: [{ check_id: "SYS.L1.v1", result: "FAIL", detail: "场景断言失败" }] },
            last_ai_error: { message: "429 限流" },
          },
          "SYS-003": {
            task_id: "SYS-003",
            title: "SYS 仍可 rebuild_sys 边界项",
            discipline: "system",
            state: "SCREEN_REJECTED",
            autorun_retry_count: 3,
          },
        },
      },
      "G-LND": {
        group_id: "G-LND",
        mutable: true,
        items: {
          "SYS-LND-ART-001": {
            task_id: "SYS-LND-ART-001",
            title: "LND 重试耗尽",
            discipline: "art",
            state: "SCREEN_REJECTED",
            autorun_retry_count: 3,
          },
        },
      },
    },
    pending_group_reviews: [{ group_id: "G-REV", title: "合流待人工裁决", reason: "需要人工确认", stage: "deliver" }],
    rejected_packages: [{ group_id: "G-REJ", title: "总合流退回包", status: "REJECTED", code: "E8_L2_QA_FAILED" }],
  };

  const attn = app.countL3HumanAttention(snapshot);
  assert.equal(attn.waitingDispositions, 3, "应计入 WAITING_DISPOSITION + 存量 SYS-002 + LND 重试耗尽");
  assert.equal(attn.pendingReviews, 1, "应计入 PENDING_GOD");
  assert.equal(attn.pendingGroupReviews, 1);
  assert.equal(attn.rejectedPackages, 1);
  assert.equal(attn.total, 6, "5 项 + 1 组 = 6");
  assert.ok(attn.items.some((x) => x.kind === "retry_exhausted" && x.task_id === "SYS-002"));
  assert.ok(!attn.items.some((x) => x.task_id === "SYS-003"), "SYS 非 LND 阈值应为 maxRetries+1，边界 3 次不算耗尽");
  assert.ok(attn.items.some((x) => x.task_id === "SYS-LND-ART-001"), "LND 阈值应为 maxRetries");

  // 原始 live-status 形态（无 groups）也应能统计
  const rawAttn = app.countL3HumanAttention({
    waiting_dispositions: [
      { group_id: "G1", task_id: "SYS-1", title: "待裁决", kind: "convergence_gate", reason: "收敛硬闸" },
      { group_id: "G1", task_id: "SYS-2", title: "重试耗尽", kind: "retry_exhausted", reason: "耗尽" },
    ],
    pending_reviews: [{ group_id: "G2", task_id: "ART-1", title: "美术待审" }],
    pending_group_reviews: [{ group_id: "G3", title: "组待审" }],
    rejected_packages: [{ group_id: "G4", title: "退回", code: "E8_L2_QA_FAILED" }],
  });
  assert.equal(rawAttn.waitingDispositions, 2);
  assert.equal(rawAttn.pendingReviews, 1);
  assert.equal(rawAttn.total, 5);

  // L2「待你确认」侧栏/行动条/KPI 同源聚合，不再是 0
  const appSrc = fs.readFileSync(path.join(REPO_ROOT, "frontend", "app.js"), "utf8");
  assert.ok(
    (appSrc.match(/countL3HumanAttention\(l3LiveSnapshot\)/g) || []).length >= 3,
    "emitL2State / renderKpis / renderL2ActionBar 均应改调 countL3HumanAttention(l3LiveSnapshot)"
  );
  assert.ok(appSrc.includes("pending_gates: waitingTasks + projGate + l3Attn.total"), "L2 pending_gates 应含 L3 人工关注总数");
  assert.ok(
    appSrc.includes("+ legacyPending") && appSrc.includes("+ l3Attn.total;"),
    "KPI #kpi-gate-count / #side-gate-badge 应含 L3 人工关注总数"
  );
  assert.ok(appSrc.includes("buildL3AttentionCardsHtml(l3LiveSnapshot)"), "renderSideGates 应渲染 L3 待处理卡片");
  const cardsHtml = app.buildL3AttentionCardsHtml(snapshot);
  assert.ok(cardsHtml.includes("第三层执行产出 · 待你处理 (6)"), cardsHtml.slice(0, 200));
  assert.ok(cardsHtml.includes("data-l3-attention-total=\"6\""));
  assert.ok(cardsHtml.includes("前往 03 处理 →"), "侧栏 L3 卡片应附前往 03 按钮");
  assert.ok(cardsHtml.includes("data-goto-l3-group=\"G-EX\""), "按钮应携带 group_id 供 Studio 切层定位");
  assert.ok(cardsHtml.includes("存量重试耗尽任务"), "侧栏卡片应展示存量重试耗尽项");

  // 02 页任务详情融合 l3Item 实时状态 + 常驻前往 03 按钮
  const liveHtml = app.buildL3TaskLiveSummaryHtml(
    {
      task_id: "SYS-002",
      state: "SCREEN_REJECTED",
      autorun_retry_count: 4,
      artifact: {
        checks: [
          { check_id: "SYS.L1.v1", result: "FAIL", detail: "SCN-001 断言失败" },
          { check_id: "OTHER.1", result: "FAIL", detail: "第二条失败" },
          { check_id: "OTHER.2", result: "FAIL", detail: "第三条失败" },
          { check_id: "OTHER.3", result: "FAIL", detail: "第四条不应展示" },
        ],
      },
      last_ai_error: { error_code: "AI_429", message: "触发限流" },
    },
    "G-EX"
  );
  assert.ok(liveHtml.includes("待修正") && liveHtml.includes("SCREEN_REJECTED"), liveHtml);
  assert.ok(liveHtml.includes("自动重试计数：4 次"));
  assert.ok(liveHtml.includes("SYS.L1.v1") && liveHtml.includes("SCN-001 断言失败"));
  assert.ok(liveHtml.includes("最近失败检查（前 3 条）"));
  assert.ok(!liveHtml.includes("第四条不应展示"), "失败检查只展示前 3 条");
  assert.ok(liveHtml.includes("AI_429") && liveHtml.includes("触发限流"));
  assert.ok(liveHtml.includes("前往 03 处理此组 →") && liveHtml.includes("gotoL3Group('G-EX')"));

  // 02 页 DAG 聚合节点摘要（无单任务映射不再滞留旧任务）
  const nodeHtml = app.buildWorkflowNodeSummaryHtml({
    id: "INTEG-GDD-M01",
    node_type: "module_merge",
    title: "核心玩法 · 模块合并",
    state: "BLOCKED",
    state_label: "受阻",
    status_bucket_label: "受阻",
    done_modules: 1,
    total_modules: 2,
    constituents: [
      { id: "M01", title: "核心循环" },
      { id: "M02", title: "叙事场景" },
    ],
  });
  assert.ok(nodeHtml.includes("核心玩法 · 模块合并"));
  assert.ok(nodeHtml.includes("M01 · 核心循环") && nodeHtml.includes("M02 · 叙事场景"));
  assert.ok(nodeHtml.includes("受阻"));
  assert.ok(nodeHtml.includes("前往 03 处理此组 →") && nodeHtml.includes("gotoL3Group('INTEG-GDD-M01')"));
  assert.ok(nodeHtml.includes("全屏画布 ↗") && nodeHtml.includes("architecture.html"), "摘要应提供全屏画布入口");
}

/* ------------------------------------------------------------------ *
 * 3. frontend/execution.js 顶部置顶处置卡统一纳管两类人工处置项
 * ------------------------------------------------------------------ */
{
  const { exec } = loadExecution();
  assert.equal(typeof exec.isRetryExhaustedItem, "function");
  assert.equal(typeof exec.buildInlineDispositionHtml, "function");

  // 阈值规则：非 LND SYS-* 为 maxRetries+1，其余为 maxRetries
  assert.equal(exec.isRetryExhaustedItem({ task_id: "SYS-001", state: "SCREEN_REJECTED", autorun_retry_count: 2 }, 2), false);
  assert.equal(exec.isRetryExhaustedItem({ task_id: "SYS-001", state: "SCREEN_REJECTED", autorun_retry_count: 3 }, 2), true);
  assert.equal(exec.isRetryExhaustedItem({ task_id: "SYS-LND-ART-1", state: "SCREEN_REJECTED", autorun_retry_count: 2 }, 2), true);
  assert.equal(exec.isRetryExhaustedItem({ task_id: "ART-001", state: "QUEUED", autorun_retry_count: 2 }, 2), true);
  assert.equal(exec.isRetryExhaustedItem({ task_id: "ART-001", state: "APPROVED", autorun_retry_count: 9 }, 2), false);

  const snapshot = {
    project_id: "proj-test",
    spec_version: "v1.0.0",
    remote_role: "execution",
    autorun_max_item_retries: 2,
    groups: {
      "G-1": {
        group_id: "G-1",
        mutable: true,
        items: {
          "ART-1": {
            task_id: "ART-1",
            title: "待人工裁决任务",
            discipline: "art",
            state: "WAITING_DISPOSITION",
            blocking: { kind: "convergence_gate", reason: "收敛硬闸触发，需人工裁决" },
            artifact: {
              checks: [
                { check_id: "SYS.L1.v1", result: "FAIL", detail: "第 2 条断言失败" },
                { check_id: "OTHER.1", result: "FAIL", detail: "其它失败" },
                { check_id: "OTHER.2", result: "FAIL", detail: "第三条失败" },
                { check_id: "OTHER.3", result: "FAIL", detail: "第四条不应展示" },
              ],
            },
            last_ai_error: { error_code: "AI_TIMEOUT", message: "模型超时" },
          },
          "SYS-002": {
            task_id: "SYS-002",
            title: "存量重试耗尽任务",
            discipline: "system",
            state: "SCREEN_REJECTED",
            autorun_retry_count: 3,
            artifact: {
              checks: [
                { check_id: "SYS.SCENARIO.REPLAY", result: "FAIL", detail: "SCN-001 断言失败" },
                { check_id: "SOME.CHECK", result: "FAIL", detail: "第二条失败明细" },
              ],
            },
            last_ai_error: { error_code: "AI_429", message: "429 限流" },
          },
        },
      },
    },
  };

  const collected = exec.collectDispositionEntries(snapshot);
  assert.equal(collected.entries.length, 2, "应同时收集 WAITING_DISPOSITION 与存量重试耗尽 SCREEN_REJECTED");
  assert.equal(collected.entries.map((e) => e.kind).sort().join("|"), "retry_exhausted|waiting_disposition");

  const html = exec.buildInlineDispositionHtml(snapshot, { inStudio: true, busy: false });
  assert.ok(html.includes("待人工处置（2 项"), html.slice(0, 200));
  assert.ok(html.includes('data-disposition-kind="waiting_disposition"'));
  assert.ok(html.includes('data-disposition-kind="retry_exhausted"'));
  assert.ok(html.includes("待人工裁决任务") && html.includes("存量重试耗尽任务"));
  // WAITING_DISPOSITION 保留现有裁决操作
  assert.ok(html.includes('data-exec-action="retryround"'));
  assert.ok(html.includes('data-exec-action="abandongroup"'));
  // 存量重试耗尽：失败明细 + last_ai_error + 一键重置 + 展开工作台 + 前往 02 核对场景
  assert.ok(html.includes("SYS.SCENARIO.REPLAY") && html.includes("SCN-001 断言失败"));
  assert.ok(html.includes("SOME.CHECK") && html.includes("第二条失败明细"));
  assert.ok(html.includes("AI_TIMEOUT") && html.includes("模型超时"));
  assert.ok(html.includes("AI_429") && html.includes("429 限流"));
  assert.ok(html.includes('data-exec-action="reset_retries_and_run"'));
  assert.ok(html.includes("重置自动重试并继续运行"));
  assert.ok(html.includes('data-exec-action="open_worktable"') && html.includes("展开工作台详情"));
  assert.ok(html.includes('data-exec-action="goto_l2_scenario"') && html.includes("前往 02 核对场景 →"));
  // 失败检查只展示前 3 条
  assert.ok(!html.includes("第四条不应展示"), "处置卡失败检查仅展示前 3 条");

  // 执行层静态检查：处置卡与 202/l3 聚焦监听接入齐全
  const execSrc = fs.readFileSync(path.join(REPO_ROOT, "frontend", "execution.js"), "utf8");
  assert.ok(execSrc.includes("studio:focus-group"), "execution.js 应监听 studio:focus-group");
  assert.ok(execSrc.includes("_readRequestedGroupIdFromLocation"), "execution.js 应支持 URL/hash group_id");
  assert.ok(execSrc.includes("reset_retries_and_run"), "execution.js 应接入一键重置并继续动作");
}

/* ------------------------------------------------------------------ *
 * 4. Studio：202 异步提交后不立即清 optimisticBusy；paused_for_human 不误报红框错误
 * ------------------------------------------------------------------ */
{
  const jobState = {
    status: "queued",
    job_id: "job123",
    job_kind: "wave",
  };
  const livePayload = {
    project_id: "proj-test",
    busy: false,
    total_groups: 1,
    merged_groups: 0,
    executing: [],
    active_autoruns: [],
    pending_reviews: [],
    waiting_dispositions: [],
    pending_group_reviews: [],
    rejected_packages: [],
    ai_errors: [],
    runnable_groups: [],
  };
  const okJson = (data) => Promise.resolve({ ok: true, status: 200, json: async () => data });
  const fetchImpl = (url, opts) => {
    const u = String(url);
    if (u.includes("/execution/autorun_wave")) {
      return okJson({ status: "queued", job_id: "job123", job_kind: "wave" });
    }
    if (u.includes("/execution/jobs/job123")) {
      return okJson(jobState);
    }
    if (u.includes("/live-status")) {
      return okJson(livePayload);
    }
    if (u.includes("/api/studio/status")) {
      return okJson({
        links: [],
        modes: { deliberation_mock: true, orchestrator_mock: true, execution_mock: true },
        models_summary: { enabled_count: 0, has_live_models: false },
        engine_plugins_summary: { enabled_count: 1 },
      });
    }
    return Promise.resolve({ ok: false, status: 404, json: async () => ({}) });
  };

  const { ui, timers } = loadStudioApp({ fetchImpl });
  await flushMicrotasks(4);
  // 分类器直接验证：paused_for_human / stop_category / 兼容 stopped_reason 中文字样
  assert.equal(
    ui.classifyStudioJobOutcome({ status: "failed", result: { paused_for_human: true, stopped_reason: "等待人工" } }).pausedForHuman,
    true
  );
  assert.equal(
    ui.classifyStudioJobOutcome({ status: "failed", result: { stop_category: "human_review", stopped_reason: "等待美术审批" } }).pausedForHuman,
    true
  );
  assert.equal(
    ui.classifyStudioJobOutcome({ status: "succeeded", result: { stop_category: "retry_exhausted" } }).pausedForHuman,
    true
  );
  assert.equal(
    ui.classifyStudioJobOutcome({ status: "failed", result: { stopped_reason: "待人工审批：美术/音频" } }).pausedForHuman,
    true
  );
  assert.equal(
    ui.classifyStudioJobOutcome({ status: "failed", error_code: "ERR_X", result: { stopped_reason: "boom", errors: [] } }).pausedForHuman,
    false
  );

  ui.setActiveProject("proj-test", { broadcast: false, persist: false });
  await flushMicrotasks(4);
  assert.equal(ui.getStudioState().activeProjectId, "proj-test");

  await ui.handleStudioLiveAction("run-wave", "", "");
  await flushMicrotasks(10);
  const afterSubmit = ui.getStudioState();
  assert.ok(afterSubmit.optimisticBusy, "202 异步提交后 finally 不得立刻清空 optimisticBusy");
  assert.equal(afterSubmit.optimisticBusy.jobId, "job123");
  assert.equal(afterSubmit.optimisticBusy.projectId, "proj-test");
  assert.ok(
    ui.getToastSnapshot().some((t) => t.msg.includes("已提交并行波次")),
    "应保留已提交波次提示"
  );

  // 模拟轮询到该 jobId 终态：paused_for_human 不应弹红框 err，而应温和 warn + 打开人工待处理入口
  jobState.status = "failed";
  jobState.error_code = "ERR_AUTORUN_STOPPED";
  jobState.result = {
    paused_for_human: true,
    stop_category: "human_review",
    stopped_reason: "等待美术/音频人工审批",
    delivered_groups: [],
    pending_review_groups: ["G1"],
    errors: [],
    steps: [],
  };
  livePayload.pending_reviews = [
    {
      group_id: "G1",
      task_id: "ART-001",
      title: "主视觉待审",
      discipline: "art",
      files: [],
      acceptance_criteria: [],
    },
  ];
  const pollTimer = timers.find((t) => t.ms === 2500 && !t.cleared);
  assert.ok(pollTimer, "startStudioJobPoller 应调度 2500ms 轮询定时器");
  await pollTimer.fn();
  await flushMicrotasks(10);
  const afterTerminal = ui.getStudioState();
  assert.equal(afterTerminal.optimisticBusy, null, "jobId 终态后应释放 optimisticBusy");
  const toastSnap = ui.getToastSnapshot();
  const humanToast = toastSnap.find((t) => t.msg.includes("等待美术/音频人工审批"));
  assert.ok(humanToast, `应直接展示具体停止原因：${JSON.stringify(toastSnap)}`);
  assert.equal(humanToast.kind, "warn", "paused_for_human 应使用温和 warn 而非红框 err");
  assert.ok(
    !toastSnap.some((t) => t.kind === "err" && t.msg.includes("等待美术/音频人工审批")),
    "paused_for_human 不得误报红框错误"
  );
  assert.equal(afterTerminal.attentionOpen, true, "paused_for_human 后应打开人工待处理入口");
}

/* ------------------------------------------------------------------ *
 * 5. 废弃死监听剔除 + 保护函数保留
 * ------------------------------------------------------------------ */
{
  const appSrc = fs.readFileSync(path.join(REPO_ROOT, "frontend", "app.js"), "utf8");
  assert.ok(
    !appSrc.includes('btn.getAttribute("data-dag-view")'),
    "frontend/app.js 不得残留 [data-dag-view] 死点击监听"
  );
  assert.ok(
    !/querySelectorAll\("\.dag-view-btn"\)\.forEach\(\(btn\)\s*=>\s*\{[\s\S]{0,180}addEventListener\("click"/.test(appSrc),
    "frontend/app.js 不得残留 .dag-view-btn 点击监听"
  );
  for (const fn of [
    "function renderTopology(",
    "function renderDag(",
    "function renderArchitecture(",
    "function buildTopologyHtml(",
  ]) {
    assert.ok(appSrc.includes(fn), `frontend/app.js 必须保留保护函数 ${fn}`);
  }
  const indexHtml = fs.readFileSync(path.join(REPO_ROOT, "frontend", "index.html"), "utf8");
  assert.ok(indexHtml.includes('id="tab-execution"'), "frontend/index.html 必须保留隐藏 tab-execution 容器");
  assert.ok(!indexHtml.includes('data-dag-view='), "frontend/index.html 不得重新引入 data-dag-view 按钮");
}

console.log("batch4_ui_attention_and_toast_ok");
