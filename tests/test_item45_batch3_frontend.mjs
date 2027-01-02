/**
 * Item 45 Batch 3 前端回归与契约测试：
 *  1. buildRestoreVersionOptions 优先排序 real+PASS 版本，标注版本号/模式/审校结论/文件数/时间；
 *  2. renderRestoreVersionHtml 在有历史版本时渲染 <select data-restore-version-select="1">，
 *     无历史版本时优雅降级到手动数字输入，且默认折叠渲染可选 file_overrides 面板；
 *  3. buildRestoreVersionPayload 默认选中首条可回退版本，填写 override_path 时透传 file_overrides；
 *  4. F-04 授权过期 / auto_renewal_limit_exceeded 阻塞条渲染一键「同步 L2 重派授权」按钮
 *     并经官方 /orchestrator/api/projects/<pid>/execution/sync 入口刷新状态与弹 Toast。
 *
 * 运行：node tests/test_item45_batch3_frontend.mjs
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
    remove() {},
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

function makeDocFromHtml(relHtmlPaths) {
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
  for (const rel of relHtmlPaths) {
    const html = fs.readFileSync(path.join(REPO_ROOT, rel), "utf8");
    for (const m of html.matchAll(/\bid="([^"]+)"/g)) {
      if (!registry.has(m[1])) {
        const el = makeEl("div", registry);
        el.id = m[1];
        el.parentNode = shell;
        shell.children.push(el);
      }
    }
  }
  return {
    _registry: registry,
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
    hidden: false,
    activeElement: null,
    body: makeEl("body", registry),
  };
}

function loadExecution({ fetchImpl = null, toasts = [] } = {}) {
  const document = makeDocFromHtml(["frontend/index.html"]);
  const sandbox = {
    document,
    IN_STUDIO: true,
    EXECUTION_SUMMARY: null,
    window: {
      location: { pathname: "/execution/", origin: "http://127.0.0.1:8081", search: "", hash: "" },
      addEventListener() {},
      parent: null,
    },
    fetch: fetchImpl || (async () => ({ ok: true, status: 200, json: async () => ({}) })),
    showToast: (msg, level) => toasts.push({ msg, level }),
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
  const ctx = vm.createContext(sandbox);
  const code = fs.readFileSync(path.join(REPO_ROOT, "frontend", "execution.js"), "utf8");
  vm.runInContext(code, ctx, { filename: "frontend/execution.js" });
  return { exec: sandbox.__executionUiTruth__, sandbox };
}

// 1) buildRestoreVersionOptions 排序与摘要格式
{
  const { exec } = loadExecution();
  const item = {
    task_id: "INTEG-RUNTIME",
    version_history: [
      {
        version: 1,
        verification_mode: "real",
        ai_review_result: "PASS",
        file_count: 4,
        file_paths: ["game/src/main.js", "game/index.html"],
        created_at: "2027-01-02T01:00:00Z",
        restorable: true,
      },
      {
        version: 2,
        verification_mode: "mock",
        ai_review_result: "PASS",
        file_count: 4,
        file_paths: ["game/src/main.js"],
        created_at: "2027-01-02T02:00:00Z",
        restorable: false,
      },
      {
        version: 3,
        verification_mode: "real",
        ai_review_result: "PASS",
        file_count: 5,
        file_paths: ["game/src/main.js", "game/tests/integration/runtime_integration.test.mjs"],
        created_at: "2027-01-02T03:00:00Z",
        restorable: true,
      },
    ],
  };
  const opts = exec.buildRestoreVersionOptions(item);
  assert.equal(opts.length, 3);
  assert.equal(opts[0].version, 3, "最新可回退 real+PASS 版本应排第一");
  assert.equal(opts[1].version, 1, "次新可回退 real+PASS 版本应排第二");
  assert.equal(opts[2].version, 2, "不可回退 mock 版本应排末尾");
  assert.match(opts[0].label, /v3/);
  assert.match(opts[0].label, /可回退/);
  assert.match(opts[0].label, /5 文件/);
}

// 2) renderRestoreVersionHtml: 下拉 + 折叠 file_overrides；无历史时优雅降级
{
  const { exec } = loadExecution();
  exec.clearDraftsForTest();
  const group = { group_id: "TG-INTEG-RUNTIME", state_revision: 7 };
  const itemWithHistory = {
    task_id: "INTEG-RUNTIME",
    version_history: [
      {
        version: 2,
        verification_mode: "real",
        ai_review_result: "PASS",
        file_count: 3,
        file_paths: ["game/src/main.js"],
        restorable: true,
      },
    ],
  };
  const html = exec.renderRestoreVersionHtml({}, group, itemWithHistory);
  assert.match(html, /data-restore-version-select="1"/, "有历史版本时应渲染版本下拉");
  assert.match(html, /data-restore-overrides-panel="1"/, "应包含折叠的 file_overrides 面板");
  assert.match(html, /data-review-field="restore:INTEG-RUNTIME:override_path"/);
  assert.match(html, /data-review-field="restore:INTEG-RUNTIME:override_content"/);
  assert.doesNotMatch(html, /<details[^>]*data-restore-overrides-panel="1"[^>]*\bopen\b/, "file_overrides 面板默认必须折叠");

  const htmlFallback = exec.renderRestoreVersionHtml({}, group, { task_id: "TECH-001" });
  assert.match(htmlFallback, /type="number"/, "无历史版本列表时应优雅降级为数字输入");
  assert.doesNotMatch(htmlFallback, /data-restore-version-select="1"/);
}

// 3) buildRestoreVersionPayload: 默认选首条可回退版本 & 透传可选 file_overrides
{
  const { exec } = loadExecution();
  exec.clearDraftsForTest();
  const group = { group_id: "TG-INTEG-RUNTIME", state_revision: 9 };
  const item = {
    task_id: "INTEG-RUNTIME",
    version_history: [
      { version: 1, verification_mode: "real", ai_review_result: "PASS", file_count: 2, restorable: true },
      { version: 2, verification_mode: "real", ai_review_result: "FAIL", file_count: 2, restorable: false },
    ],
  };
  exec.setDraftForTest("restore:INTEG-RUNTIME:reason", "回退到 v1 稳定版");
  const plain = exec.buildRestoreVersionPayload(group, item);
  assert.equal(plain.ok, true);
  assert.equal(plain.payload.source_version, 1);
  assert.equal(plain.payload.expected_revision, 9);
  assert.equal(plain.payload.file_overrides, undefined, "未填 override_path 时不应附带 file_overrides");

  exec.setDraftForTest("restore:INTEG-RUNTIME:override_path", "game/src/main.js");
  exec.setDraftForTest("restore:INTEG-RUNTIME:override_content", "export const patched = true;\n");
  const withOverride = exec.buildRestoreVersionPayload(group, item);
  assert.equal(withOverride.ok, true);
  assert.deepEqual(
    JSON.parse(JSON.stringify(withOverride.payload.file_overrides)),
    { "game/src/main.js": "export const patched = true;\n" }
  );
}

// 4) F-04 授权过期阻塞条一键同步 L2 重派授权按钮与同步调用
{
  const fetchCalls = [];
  const toasts = [];
  const { exec } = loadExecution({
    toasts,
    fetchImpl: async (url, init) => {
      fetchCalls.push({ url: String(url), method: init?.method || "GET" });
      return {
        ok: true,
        status: 200,
        json: async () => ({
          rework_redispatched: { "TG-INTEG-RUNTIME": { dispatched_groups: ["TG-INTEG-RUNTIME"] } },
          errors: [],
        }),
      };
    },
  });

  assert.equal(exec._isSyncableAuthBlocker("auto_renewal_limit_exceeded"), true);
  assert.equal(exec._isSyncableAuthBlocker("upstream_receipt_drift"), true);
  assert.equal(exec._isSyncableAuthBlocker({ reason: "auto_renewal_limit_exceeded", detail: "上游生效回执已改变" }), true);
  assert.equal(exec._isSyncableAuthBlocker("baseline_drift"), false);

  const snap = {
    project_id: "proj-auth-sync",
    spec_version: "v1.0.0",
    remote_role: "execution",
    integration_owner: "execution",
    groups: {
      "TG-INTEG-RUNTIME": {
        group_id: "TG-INTEG-RUNTIME",
        mutable: false,
        state_revision: 3,
        authorization_blocker: {
          reason: "auto_renewal_limit_exceeded",
          message: "上游生效回执已改变，自动续签次数已达上限，请同步 L2 重新派发授权。",
        },
        manifest: { authorization_id: "auth-old", title: "运行时联调" },
        items: {
          "INTEG-RUNTIME": {
            task_id: "INTEG-RUNTIME",
            title: "运行时联调",
            discipline: "system",
            state: "QUEUED",
            rigidity: "FLEXIBLE",
            depends_on: [],
            acceptance_criteria: [],
            can_claim: false,
          },
        },
        progress: [{ discipline: "system", total: 1, approved: 0, executing: 0, pending_god: 0 }],
        blockers: ["INTEG-RUNTIME"],
        timeline: [],
      },
    },
    plan: { groups: [{ group_id: "TG-INTEG-RUNTIME", title: "运行时联调", task_ids: ["INTEG-RUNTIME"] }] },
    integration: { owner: "execution", state: "COLLECTING", counts: { merged: 0, rejected: 0 } },
  };
  const html = exec.renderSnapshotHtmlForTest(snap);
  assert.match(html, /data-auth-blocker-banner="1"/, "应渲染授权阻塞横幅");
  assert.match(html, /data-auth-sync-btn="1"/, "授权过期阻塞条应提供一键同步 L2 重派授权按钮");
  assert.match(html, /data-exec-action="sync_l2_rework"/, "应复用官方 sync_l2_rework 动作");

  const syncRes = await exec.syncOrchestratorExecutionForRework("proj-auth-sync");
  assert.equal(syncRes.ok, true);
  assert.ok(
    fetchCalls.some((c) => c.url === "/orchestrator/api/projects/proj-auth-sync/execution/sync" && c.method === "POST"),
    `应 POST 到官方 L2 sync 路由，实际调用: ${JSON.stringify(fetchCalls)}`
  );
  assert.deepEqual(JSON.parse(JSON.stringify(syncRes.dispatched_groups)), ["TG-INTEG-RUNTIME"]);
}

console.log("test_item45_batch3_frontend.mjs: ALL PASS");
