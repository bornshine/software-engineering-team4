/**
 * Item 36 前端回归：Studio 首屏提醒弹窗屏蔽过期终检报告。
 *
 * 验证：
 *  1. qa_final.verdict="REJECT", stale=true 时，无论 integration.state 为
 *     QA_FINAL_RUNNING / COLLECTING / REWORK（甚至 L2=QA_FAILED），均不生成 qa_failed 弹窗；
 *  2. qa_final.verdict="REJECT", stale=false 且 state=COLLECTING 时仍正常生成 qa_failed 弹窗。
 *
 * 运行：node tests/test_item36_stale_qa_modal.mjs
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

function makeDocument() {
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
  const html = fs.readFileSync(path.join(REPO_ROOT, "studio_frontend", "index.html"), "utf8");
  for (const m of html.matchAll(/\bid="([^"]+)"/g)) {
    const id = m[1];
    if (!registry.has(id)) {
      const el = makeEl("div", registry);
      el.id = id;
      el.parentNode = shell;
      shell.children.push(el);
    }
  }
  return {
    _registry: registry,
    getElementById: (id) => registry.get(id) || null,
    querySelector: (sel) => {
      if (sel === ".studio-shell") return shell;
      if (sel === ".studio-bar") return bar;
      if (sel === ".studio-left") return left;
      return null;
    },
    querySelectorAll: () => [],
    createElement: (tag) => makeEl(tag, registry),
    addEventListener() {},
    removeEventListener() {},
    hidden: false,
    activeElement: null,
    body: makeEl("body", registry),
  };
}

function loadStudioUi() {
  const document = makeDocument();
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
      sessionStorage: { getItem: () => "", setItem() {}, removeItem() {} },
    },
    history: { replaceState() {} },
    URLSearchParams: NodeURLSearchParams,
    URL,
    setTimeout: () => 0,
    clearTimeout: () => {},
    setInterval: () => 0,
    clearInterval: () => {},
    fetch: () => Promise.reject(new Error("offline in unit test")),
    console,
  };
  sandbox.window.parent = sandbox.window;
  sandbox.globalThis = sandbox;
  const context = vm.createContext(sandbox);
  const code = fs.readFileSync(path.join(REPO_ROOT, "studio_frontend", "app.js"), "utf8");
  vm.runInContext(code, context, { filename: "studio_frontend/app.js" });
  return sandbox.__studioUiTruth__;
}

function setupCase(ui, { pid, integState, l2State, qaFinal }) {
  ui.setStudioStatusForTest({
    links: [
      {
        project_id: pid,
        project_name: "终检弹窗项目",
        l2_state: l2State,
        l3_state: integState,
      },
    ],
  });
  ui.setActiveProject(pid, { broadcast: false, persist: false });
  ui.setLiveStatusForTest({
    project_id: pid,
    busy: false,
    active_autoruns: [],
    total_groups: 8,
    merged_groups: 8,
    executing: [],
    pending_reviews: [],
    pending_group_reviews: [],
    waiting_dispositions: [],
    rejected_packages: [],
    ai_errors: [],
    integration: {
      state: integState,
      expected_total: 8,
      expected_merged: 8,
      counts: { merged: 8 },
      qa_final: qaFinal,
    },
  });
  return ui.buildAttentionBundle();
}

const ui = loadStudioUi();

const staleReject = {
  passed: false,
  verdict: "REJECT",
  stale: true,
  verification_mode: "real",
  release_eligible: false,
  blocking_reasons: ["l2_qa_not_passed"],
  l2_findings: [
    {
      ac_id: "SYS-001-AC1",
      category: "gameplay",
      severity: "CRITICAL",
      path: "game/src/main.gd",
      detail: "上一返工代次的过期终检问题",
    },
  ],
};

for (const [idx, integState, l2State] of [
  [1, "QA_FINAL_RUNNING", "RUNNING"],
  [2, "COLLECTING", "RUNNING"],
  [3, "REWORK", "RUNNING"],
  [4, "QA_FINAL_RUNNING", "QA_FAILED"],
]) {
  const bundle = setupCase(ui, {
    pid: `proj-item36-stale-${idx}`,
    integState,
    l2State,
    qaFinal: staleReject,
  });
  assert.equal(
    bundle.items.some((it) => it.kind === "qa_failed"),
    false,
    `${integState}/${l2State} 下 qa_final.stale=true 的过期终检报告不得生成 qa_failed 弹窗`
  );
}

const freshRejectBundle = setupCase(ui, {
  pid: "proj-item36-fresh",
  integState: "COLLECTING",
  l2State: "RUNNING",
  qaFinal: { ...staleReject, stale: false },
});
const freshQaItem = freshRejectBundle.items.find((it) => it.kind === "qa_failed");
assert.ok(
  freshQaItem,
  "COLLECTING 下 verdict=REJECT 且 stale=false 的未过期终检必须仍生成 qa_failed 弹窗"
);
assert.equal(freshQaItem.data.l2_findings.length, 1);
assert.equal(freshQaItem.data.l2_findings[0].detail, "上一返工代次的过期终检问题");

console.log("item36_stale_qa_modal_ok");
