/**
 * Item44 TrackC frontend regression:
 * 1. 03 page WAITING_DISPOSITION card shows group.last_total_rejection summary,
 *    build/smoke failure output and read-only evidence log links; opens
 *    restore_version and total-merge CCR entry; accepts build_overwrite diag.
 * 2. Studio rejected_pkg modal adds optional guidance input and sends it with
 *    the rework action; includes goto-03 log/model entry.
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
  const listeners = {};
  const el = {
    tagName: String(tag).toUpperCase(),
    style: {},
    dataset: {},
    classList: makeClassList(),
    children: [],
    _listeners: listeners,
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
    addEventListener(type, fn) {
      if (!listeners[type]) listeners[type] = [];
      listeners[type].push(fn);
    },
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

function loadExecution() {
  const document = makeDocFromHtml(["frontend/index.html"]);
  const sandbox = {
    document,
    window: {
      location: { pathname: "/execution/", origin: "http://127.0.0.1:8081", search: "", hash: "" },
      addEventListener() {},
      parent: null,
    },
    API_BASE: "/execution",
    withApiBase: (url) => (String(url).startsWith("/api/") ? `/execution${url}` : url),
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
  return { exec: sandbox.__executionUiTruth__ };
}

function loadStudio() {
  const document = makeDocFromHtml(["studio_frontend/index.html"]);
  const fetchCalls = [];
  const timers = [];
  const fakeFetch = async (url, init = {}) => {
    let parsedBody = null;
    if (init && init.body) {
      try {
        parsedBody = JSON.parse(init.body);
      } catch (_) {
        parsedBody = null;
      }
    }
    fetchCalls.push({ url: String(url), method: init?.method || "GET", body: parsedBody });
    if (String(url).includes("/execution/autorun")) {
      return { ok: true, status: 202, json: async () => ({ status: "queued", job_id: "job-44c" }) };
    }
    return { ok: true, status: 200, json: async () => ({ projects: [] }) };
  };
  const sandbox = {
    document,
    window: {
      location: { hash: "", search: "", origin: "http://127.0.0.1:8090", pathname: "/" },
      addEventListener() {},
      parent: null,
      localStorage: { getItem: () => "", setItem() {}, removeItem() {} },
      sessionStorage: { getItem: () => "", setItem() {}, removeItem() {} },
    },
    history: { replaceState() {} },
    URLSearchParams: NodeURLSearchParams,
    URL,
    setTimeout: (fn, ms) => {
      timers.push({ fn, ms });
      return timers.length;
    },
    clearTimeout: () => {},
    setInterval: () => 0,
    clearInterval: () => {},
    fetch: fakeFetch,
    console,
  };
  sandbox.window.parent = sandbox.window;
  sandbox.globalThis = sandbox;
  const ctx = vm.createContext(sandbox);
  const code = fs.readFileSync(path.join(REPO_ROOT, "studio_frontend", "app.js"), "utf8");
  vm.runInContext(code, ctx, { filename: "studio_frontend/app.js" });
  return { ui: sandbox.__studioUiTruth__, document, fetchCalls, timers };
}

/* ------------------------------------------------------------------ *
 * 1. execution.js helpers + 03 disposition card
 * ------------------------------------------------------------------ */
{
  const { exec } = loadExecution();
  const logPath = "evidence/logs/total_merge_TG-X_attempt2_20260101T000000Z_abcd1234_build_smoke.log";
  const url = exec.evidenceLogUrl("proj-x", logPath);
  assert.ok(url.includes("/api/projects/proj-x/evidence-logs/"), url);
  assert.ok(url.includes("total_merge_TG-X_attempt2_20260101T000000Z_abcd1234_build_smoke.log"), url);
  assert.ok(url.includes("raw=1"), url);
  assert.equal(exec._evidenceLogFilename(logPath), "total_merge_TG-X_attempt2_20260101T000000Z_abcd1234_build_smoke.log");

  const rejection = {
    status: "REJECTED",
    failure: {
      code: "E8_BUILD_OVERWROTE_CANDIDATE",
      detail: "tools/build.mjs 覆写了候选提交文件；tests/replay.test.mjs entryState 期望 playing 实际 ready",
      evidence: {
        overwritten_files: [{
          path: "game/src/main.js", expected_sha256: "a".repeat(16), actual_sha256: "b".repeat(16),
        }],
        build_smoke: {
          evidence: {
            error: "SMOKE FAILED: tests/replay.test.mjs entryState expected playing got ready (full assertion tail)",
            build_and_smoke_log_path: logPath,
          },
        },
      },
    },
  };
  const logPaths = exec._collectRejectionLogPaths(rejection);
  assert.equal(logPaths.length, 1);
  assert.equal(logPaths[0], logPath);
  const rejHtml = exec.renderLastTotalRejectionHtml(rejection, { projectId: "proj-x" });
  assert.ok(rejHtml.includes("构建脚本覆写了候选产物文件"), rejHtml);
  assert.ok(rejHtml.includes("SMOKE FAILED: tests/replay.test.mjs"), rejHtml);
  assert.ok(rejHtml.includes('data-evidence-log-link="1"'), rejHtml);
  assert.ok(rejHtml.includes(logPath.split("/").pop()), rejHtml);
  assert.ok(rejHtml.includes("raw=1"), rejHtml);

  const snapshot = {
    project_id: "proj-x",
    spec_version: "v1.0.0",
    remote_role: "execution",
    autorun_max_item_retries: 2,
    groups: {
      "TG-X": {
        group_id: "TG-X",
        state_revision: 4,
        mutable: true,
        candidate: null,
        delivery: null,
        last_total_rejection: rejection,
        items: {
          "INTEG-RUNTIME": {
            task_id: "INTEG-RUNTIME",
            req_id: "INTEG-RUNTIME",
            title: "运行时联调",
            discipline: "system",
            state: "WAITING_DISPOSITION",
            blocking: {
              block_id: "blk-44c", kind: "convergence_gate",
              reason: "same_failure_fingerprint repeated 3 times",
            },
            artifact: {
              version: 2,
              checks: [{ check_id: "AI.REVIEW.v1", result: "PASS", detail: "ok" }],
              files: [{ path: "game/src/main.js", sha256: "c".repeat(64), text: "x" }],
            },
            acceptance_criteria: [{ ac_id: "INTEG-RUNTIME-AC1", text: "联调可玩" }],
            diagnostic_summary: {
              category: "build_overwrite",
              headline_zh: "构建脚本覆写了候选产物文件",
              failed_highlights: ["game/src/main.js 被覆写"],
              recommended_action: "修复构建脚本后重做",
            },
          },
        },
      },
    },
  };
  const html = exec.buildInlineDispositionHtml(snapshot, {
    inStudio: false,
    busy: false,
    skipModelFetch: true,
    drafts: new Map(),
  });
  assert.ok(html.includes("待人工处置（1 项"), html);
  assert.ok(html.includes('data-fault-category="build_overwrite"'), html);
  assert.ok(html.includes("构建脚本覆写了候选产物文件"), html);
  assert.ok(html.includes("tests/replay.test.mjs entryState 期望 playing 实际 ready"), html);
  assert.ok(html.includes("SMOKE FAILED: tests/replay.test.mjs"), html);
  assert.ok(html.includes('data-evidence-log-link="1"'), html);
  assert.ok(html.includes("查看完整日志："), html);
  assert.ok(html.includes("raw=1"), html);
  assert.ok(html.includes('data-exec-action="restore_version"'), "WAITING_DISPOSITION 应开放回退历史版本入口");
  assert.ok(html.includes("回退历史版本（restore_version）"), html);
  assert.ok(html.includes('data-exec-action="criteria_change_request"'), "WAITING_DISPOSITION 应开放总合流 CCR 入口");
  assert.ok(html.includes("提交验收标准变更请求（CCR"), html);

  // B 轨新增诊断类别 build_smoke：前端必须识别为后端类别并提供兜底 headline 文案。
  const buildSmokeSnap = {
    project_id: "proj-x",
    spec_version: "v1.0.0",
    remote_role: "execution",
    autorun_max_item_retries: 2,
    groups: {
      "TG-B": {
        group_id: "TG-B",
        state_revision: 1,
        mutable: true,
        candidate: null,
        delivery: null,
        items: {
          "INTEG-RUNTIME": {
            task_id: "INTEG-RUNTIME",
            req_id: "INTEG-RUNTIME",
            title: "运行时联调",
            discipline: "system",
            state: "WAITING_DISPOSITION",
            blocking: { block_id: "blk-44b", kind: "retry_exhausted", reason: "build smoke failed" },
            artifact: {
              version: 1,
              checks: [{
                check_id: "INTEG.BUILD.SMOKE",
                result: "FAIL",
                detail: "smoke exit=1: tests/replay.test.mjs failed",
              }],
            },
            diagnostic_summary: {
              category: "build_smoke",
              failed_highlights: ["smoke exit=1: tests/replay.test.mjs failed"],
            },
          },
        },
      },
    },
  };
  const buildSmokeHtml = exec.buildInlineDispositionHtml(buildSmokeSnap, {
    inStudio: false,
    busy: false,
    skipModelFetch: true,
    drafts: new Map(),
  });
  assert.ok(buildSmokeHtml.includes('data-fault-category="build_smoke"'), "必须识别后端 build_smoke 诊断类别");
  assert.ok(buildSmokeHtml.includes("构建或冒烟测试未通过"), buildSmokeHtml);
}

/* ------------------------------------------------------------------ *
 * 2. Studio rejected_pkg modal: guidance input + payload guidance
 * ------------------------------------------------------------------ */
{
  const { ui, document, fetchCalls } = loadStudio();
  ui.setActiveProject("proj-x", { broadcast: false, persist: false });
  ui.setLiveStatusForTest({
    project_id: "proj-x",
    busy: false,
    waiting_dispositions: [],
    pending_reviews: [],
    pending_group_reviews: [],
    rejected_packages: [{
      group_id: "TG-X",
      title: "运行时联调",
      status: "REJECTED",
      code: "E8_BUILD_SMOKE_FAILED",
      raw_detail: "tests/replay.test.mjs failed",
      finding_count: 1,
      requirement_defects: [],
      cross_scope_upstream_findings: [],
    }],
    ai_errors: [],
    executing: [],
  });
  await ui.handleStudioLiveAction("open-modal", "", "");
  const modal = document.getElementById("studio-attention-modal");
  assert.ok(modal.innerHTML.includes('data-attn-pkg-guidance="1"'), "rejected_pkg 弹窗必须提供补充指导输入");
  assert.ok(modal.innerHTML.includes("补充指导（选填"), modal.innerHTML);
  assert.ok(modal.innerHTML.includes('data-attn-act="rework-group"'), modal.innerHTML);
  assert.ok(modal.innerHTML.includes('data-attn-act="goto-exec"'), "rejected_pkg 弹窗应提供前往 03 查看日志/换模入口");

  // Simulate typing into the guidance input (listener wired by bindAttentionEvents).
  const inputHandlers = modal._listeners.input || [];
  assert.ok(inputHandlers.length > 0, "attention modal input listener must be bound");
  const fakeEvent = {
    target: {
      closest: (sel) => (sel === "[data-attn-fb]"
        ? { dataset: { attnFb: "pkg:TG-X" }, value: "重点修 replay 测试并更新入口导出" }
        : null),
    },
  };
  for (const fn of inputHandlers) fn(fakeEvent);

  await ui.handleStudioLiveAction("rework-group", "TG-X", "");
  const reworkCall = fetchCalls.find(
    (c) => c.method === "POST" && c.url.includes("/execution/autorun")
  );
  assert.ok(reworkCall, `expected autorun POST call, got ${JSON.stringify(fetchCalls)}`);
  assert.equal(reworkCall.body.group_id, "TG-X");
  assert.equal(reworkCall.body.force_rework_pending, true);
  assert.equal(reworkCall.body.guidance, "重点修 replay 测试并更新入口导出");
}

/* ------------------------------------------------------------------ *
 * 3. Static/version assertions
 * ------------------------------------------------------------------ */
{
  const execSrc = fs.readFileSync(path.join(REPO_ROOT, "frontend", "execution.js"), "utf8");
  assert.ok(execSrc.includes('"build_overwrite"'), "BACKEND_DIAG_CATEGORIES 必须包含 build_overwrite");
  assert.ok(execSrc.includes('"build_smoke"'), "BACKEND_DIAG_CATEGORIES 必须包含 build_smoke");
  assert.ok(execSrc.includes("renderRestoreVersionHtml") && execSrc.includes("renderCcrEntryHtml"));
  const studioSrc = fs.readFileSync(path.join(REPO_ROOT, "studio_frontend", "app.js"), "utf8");
  assert.ok(studioSrc.includes("data-attn-pkg-guidance"));
  assert.ok(studioSrc.includes("guidance: reworkGuidance"));
  const parseVer = (html, file) => {
    const m = html.match(new RegExp(`${file.replace(".", "\\.")}\\?v=(\\d+)\\.(\\d+)\\.(\\d+)`));
    return m ? [Number(m[1]), Number(m[2]), Number(m[3])] : null;
  };
  const ge = (a, b) => Boolean(a && (a[0] !== b[0] ? a[0] > b[0] : a[1] !== b[1] ? a[1] > b[1] : a[2] >= b[2]));
  const l3Html = fs.readFileSync(path.join(REPO_ROOT, "frontend", "index.html"), "utf8");
  assert.ok(ge(parseVer(l3Html, "execution.js"), [7, 6, 24]), "execution.js version should bump");
  assert.ok(ge(parseVer(l3Html, "app.js"), [7, 6, 23]), "frontend app.js version should bump");
  const studioHtml = fs.readFileSync(path.join(REPO_ROOT, "studio_frontend", "index.html"), "utf8");
  assert.ok(ge(parseVer(studioHtml, "app.js"), [7, 6, 29]), "studio app.js version should bump");
}

console.log("test_item44_trackC_cards_and_studio_guidance_ok");
