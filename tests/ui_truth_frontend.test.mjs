/**
 * UI Truth 前端断言测试（P1-9）
 *
 * 目标：
 *  1. studio_frontend/app.js 如实展示三层有效模式（live / mock / mixed）、
 *     RELEASED 不再显示为单纯“已完成”，并在验收非真实时给出警示；
 *     QA-FINAL 摘要（verification_mode / build_smoke / L2 reviewer / blocking_reasons）可展示，
 *     接口缺省时优雅降级为“未知”。
 *  2. frontend/execution.js 正确区分 PASS / FAIL / NOT_RUN（旧实现把所有非 PASS 都渲染成“未运行”）。
 *
 * 运行：node tests/ui_truth_frontend.test.mjs
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";
import { fileURLToPath } from "node:url";
import { URLSearchParams as NodeURLSearchParams } from "node:url";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(HERE, "..");

/* ------------------------------------------------------------------ *
 * 极简 DOM 桩：足以让两个前端脚本加载并执行渲染函数（不依赖真实浏览器）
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
    _set: set,
  };
}

function makeElement(tag = "div", registry = null) {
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
  const shell = makeElement("div", registry);
  shell.className = "studio-shell";
  const bar = makeElement("header", registry);
  bar.className = "studio-bar";
  bar.parentNode = shell;
  shell.children.push(bar);
  const left = makeElement("div", registry);
  left.className = "studio-left";
  bar.children.push(left);

  // 按真实 index.html 预置所有静态节点（getElementById 语义与浏览器一致：不存在即 null）
  const indexHtml = fs.readFileSync(path.join(REPO_ROOT, "studio_frontend", "index.html"), "utf8");
  const ids = [...indexHtml.matchAll(/\bid="([^"]+)"/g)].map((m) => m[1]);
  const shellHost = makeElement("div", registry);
  shellHost.className = "studio-stage";
  shell.children.push(shellHost);
  for (const id of ids) {
    if (registry.has(id)) continue;
    const el = makeElement("div", registry);
    el.id = id; // setter 会写入 registry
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
      if (selector === ".links-wrap") return null;
      return null;
    },
    querySelectorAll() {
      return [];
    },
    createElement(tag) {
      return makeElement(tag, registry);
    },
    addEventListener() {},
    removeEventListener() {},
    body: makeElement("body", registry),
  };
  return document;
}

function loadStudioApp() {
  const document = makeDocument();
  const sandbox = {
    document,
    window: {
      location: { hash: "", origin: "http://127.0.0.1:8090", pathname: "/" },
      addEventListener() {},
      parent: null,
    },
    history: { replaceState() {} },
    URLSearchParams: NodeURLSearchParams,
    URL: URL,
    setTimeout: () => 0,
    clearTimeout: () => 0,
    setInterval: () => 0,
    clearInterval: () => 0,
    fetch: () => Promise.reject(new Error("offline in unit test")),
    console,
  };
  sandbox.window.parent = sandbox.window;
  sandbox.globalThis = sandbox;
  const context = vm.createContext(sandbox);
  const code = fs.readFileSync(path.join(REPO_ROOT, "studio_frontend", "app.js"), "utf8");
  vm.runInContext(code, context, { filename: "studio_frontend/app.js" });
  return { ui: sandbox.__studioUiTruth__, document };
}

function loadExecution() {
  const document = makeDocument();
  // execution.js 直接引用编排台 index.html 中的静态节点（execution-board / execution-status）
  const indexHtml = fs.readFileSync(path.join(REPO_ROOT, "frontend", "index.html"), "utf8");
  for (const id of [...indexHtml.matchAll(/\bid="([^"]+)"/g)].map((m) => m[1])) {
    if (!document._registry.has(id)) {
      const el = makeElement("div", document._registry);
      el.id = id;
    }
  }
  const sandbox = {
    document,
    window: { location: { pathname: "/execution/", origin: "http://127.0.0.1:8081" } },
    esc: (val) =>
      String(val ?? "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;"),
    console,
    setTimeout: () => 0,
    clearTimeout: () => 0,
    setInterval: () => 0,
    clearInterval: () => 0,
  };
  sandbox.globalThis = sandbox;
  const context = vm.createContext(sandbox);
  const code = fs.readFileSync(path.join(REPO_ROOT, "frontend", "execution.js"), "utf8");
  vm.runInContext(code, context, { filename: "frontend/execution.js" });
  return { exec: sandbox.__executionUiTruth__ };
}

function loadFrontendAppApi() {
  const sandbox = {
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
  return sandbox.module.exports;
}

function loadL1ModelHelpers() {
  const code = fs.readFileSync(path.join(REPO_ROOT, "deliberation_frontend", "app.js"), "utf8");
  const start = code.indexOf("  const MODEL_PROVIDER_DEFAULT_BASES");
  const end = code.indexOf("  async function renderModelPoolPage", start);
  assert.ok(start > 0 && end > start, "deliberation app.js 应保留模型 provider 默认配置辅助块");
  const snippet =
    code.slice(start, end) +
    "\n;globalThis.__l1ModelHelpers = { defaultModelBase, defaultModelEnv, resolveModelProviderSwitch };";
  const sandbox = { console };
  sandbox.globalThis = sandbox;
  vm.runInNewContext(snippet, vm.createContext(sandbox), { filename: "deliberation_frontend/model-helpers.js" });
  return sandbox.__l1ModelHelpers;
}

/* ------------------------------------------------------------------ *
 * 1. Studio：RELEASED 文案与验收真实性
 * ------------------------------------------------------------------ */
{
  const { ui } = loadStudioApp();
  assert.ok(ui, "studio app should expose __studioUiTruth__ for tests");

  assert.equal(ui.PROD_STATE_ZH.RELEASED, "已发布", "RELEASED 必须显示为“已发布”而不是“已完成”");
  assert.notEqual(ui.PROD_STATE_ZH.RELEASED, "已完成");

  assert.equal(ui.projectStateLabel("RELEASED", "real"), "已发布");
  assert.ok(ui.projectStateLabel("RELEASED", "non_real").includes("未经真实验收"));
  assert.ok(ui.projectStateLabel("RELEASED", "unknown").includes("缺少终检报告"));
  assert.equal(ui.projectStateLabel("RUNNING", "unknown"), "制作中", "非 RELEASED 状态不应被加警示后缀");
}

/* ------------------------------------------------------------------ *
 * 2. Studio：三层有效模式（live / mock / mixed / 未知）
 * ------------------------------------------------------------------ */
{
  const { ui } = loadStudioApp();

  const mixed = ui.resolveEffectiveModes({
    mode: "mixed",
    deliberation_mock: false,
    orchestrator_mock: true,
    execution_mock: true,
  });
  assert.equal(mixed.overall, "mixed");
  assert.equal(mixed.layers.deliberation.mode, "live");
  assert.equal(mixed.layers.orchestrator.mode, "mock");
  assert.equal(mixed.layers.execution.mode, "mock");

  const live = ui.resolveEffectiveModes({ deliberation_mock: false, orchestrator_mock: false, execution_mock: false });
  assert.equal(live.overall, "live");

  const mock = ui.resolveEffectiveModes({ deliberation_mock: true, orchestrator_mock: true, execution_mock: true });
  assert.equal(mock.overall, "mock");

  // 旧服务只给 mode=live 但 L2 mock：overall 必须按层标志纠正为 mixed
  const stale = ui.resolveEffectiveModes({ mode: "live", deliberation_mock: false, orchestrator_mock: true });
  assert.equal(stale.overall, "mixed");
  assert.equal(stale.layers.execution.mode, "unknown", "缺失字段应显示未知而不是伪造 live");

  const unknown = ui.resolveEffectiveModes(null);
  assert.equal(unknown.overall, "unknown");
  assert.equal(unknown.overallLabel, "未知");

  // 兼容嵌套字段与字符串模式
  const nested = ui.resolveEffectiveModes({ layers: { deliberation: { mode: "live" }, orchestrator: { mode: "mock" }, execution: { mock: true } } });
  assert.equal(nested.layers.deliberation.mode, "live");
  assert.equal(nested.layers.orchestrator.mode, "mock");
  assert.equal(nested.layers.execution.mode, "mock");

  const html = ui.renderModeIndicatorHtml({ deliberation_mock: false, orchestrator_mock: true, execution_mock: true });
  assert.ok(html.includes("模式：混合"), `mixed 指示器缺少“混合”：${html}`);
  assert.ok(html.includes("L1 实时"));
  assert.ok(html.includes("L2 仿真"));
  assert.ok(html.includes("L3 仿真"));
  assert.ok(html.includes('data-mode="mixed"'));
  const title = ui.modeIndicatorTitle({ deliberation_mock: false, orchestrator_mock: true, execution_mock: true });
  assert.ok(title.includes("L1 策划 实时") && title.includes("L2 编排 仿真") && title.includes("L3 执行 仿真"));
}

/* ------------------------------------------------------------------ *
 * 3. Studio：QA-FINAL 摘要（mock 报告 -> 非真实验收警示）
 * ------------------------------------------------------------------ */
const MOCK_QA_REPORT = {
  schema_version: "qa_final_report/v2",
  project_id: "proj-cc59fe",
  spec_version: "v1.0.0",
  passed: true,
  release_eligible: false,
  blocking_reasons: ["mock_mode_not_release_eligible", "build_smoke_not_real:NOT_RUN/NONE"],
  verification_mode: "mock",
  build_smoke: {
    check_id: "INTEG.BUILD.SMOKE",
    result: "NOT_RUN",
    run_mode: "NONE",
    evidence: { reason: "mock_mode_skipped_real_build_smoke" },
  },
  l2_report: { decision: "PASS", reviewer_model: "mock-heterogeneous-qa", findings: [] },
  l2_reviewed_files_count: 0,
  verified_at: "2026-12-16T17:37:20Z",
};

{
  const { ui } = loadStudioApp();
  const view = ui.buildProjectTruthView(
    "proj-cc59fe",
    "RELEASED",
    { qa_final_report_ref: "evidence/QA_FINAL_REPORT/qa_final_v1.0.0.json", qa_final_report: MOCK_QA_REPORT },
    { project_state: "RELEASED", project_name: "雾港旧案" },
    { project_id: "proj-cc59fe", project_name: "雾港旧案", l2_state: "RELEASED" }
  );
  assert.equal(view.truth, "non_real");
  assert.equal(view.project_name, "雾港旧案");
  assert.equal(view.verification_mode, "mock");
  assert.equal(view.build_smoke_result, "NOT_RUN");
  assert.equal(view.build_smoke_reason, "mock_mode_skipped_real_build_smoke");
  assert.equal(view.l2_reviewer, "mock-heterogeneous-qa");
  assert.equal(view.l2_reviewed_files, 0);
  assert.deepEqual(view.blocking_reasons, ["mock_mode_not_release_eligible", "build_smoke_not_real:NOT_RUN/NONE"]);
  assert.equal(view.is_released_unverified, true);
  assert.ok(view.stateLabel.includes("未经真实验收"), `RELEASED 文案必须带警示：${view.stateLabel}`);

  const banner = ui.renderProjectTruthBanner(view);
  assert.ok(banner.includes("雾港旧案"), "横幅必须优先显示中文项目名");
  assert.ok(banner.includes("已发布但未经真实验收"), "非真实 RELEASED 必须显式警示");
  assert.ok(banner.includes("仿真模式（Mock）"), banner);
  assert.ok(banner.includes("构建冒烟未运行"), banner);
  assert.ok(banner.includes("仿真审校 0 份文件"), banner);
  assert.ok(banner.includes("仿真模式不可正式发布"), banner);
  assert.ok(banner.includes('data-field="l2_qa"'));
  assert.ok(!banner.includes("verification_mode："), "不得暴露英文内部键 verification_mode");
  assert.ok(!banner.includes("build_smoke："), "不得暴露英文内部键 build_smoke");
  assert.ok(!banner.includes("blocking_reasons："), "不得暴露英文内部键 blocking_reasons");
}

/* ------------------------------------------------------------------ *
 * 4. Studio：真实验收通过时极简绿色摘要，不误报、无“未知”噪音
 * ------------------------------------------------------------------ */
{
  const { ui } = loadStudioApp();
  const realView = ui.buildProjectTruthView(
    "proj-real",
    "RELEASED",
    {
      qa_final_report: {
        project_id: "proj-real",
        passed: true,
        release_eligible: true,
        blocking_reasons: [],
        verification_mode: "real",
        build_smoke: { result: "PASS", run_mode: "REAL", evidence: {} },
        l2_report: { decision: "PASS", reviewer_model: "gpt-5.1", findings: [] },
        l2_reviewed_files_count: 42,
        verified_at: "2026-12-16T17:37:20Z",
      },
    },
    { project_name: "灯塔守夜人" },
    null
  );
  assert.equal(realView.truth, "real");
  assert.equal(realView.is_released_unverified, false);
  assert.equal(realView.stateLabel, "已发布");
  const banner = ui.renderProjectTruthBanner(realView);
  assert.ok(banner.includes("灯塔守夜人"));
  assert.ok(!banner.includes("未经真实验收"), "真实验收通过时不应出现警示");
  assert.ok(banner.includes("真实验收通过"));
  assert.ok(banner.includes("构建冒烟通过"));
  assert.ok(banner.includes("独立审校 42 份文件"));
  assert.ok(!banner.includes("未知"), "真实验收不得出现未知噪音");
  assert.ok(!banner.includes("blocking_reasons"));
}

/* ------------------------------------------------------------------ *
 * 5. Studio：制作中空态彻底隐藏；已发布缺报告时仅给单行精简警示
 * ------------------------------------------------------------------ */
{
  const { ui, document } = loadStudioApp();
  const emptyView = ui.buildProjectTruthView(
    "proj-unknown",
    "RELEASED",
    null,
    { project_state: "RELEASED", project_name: "孤岛星火" },
    { project_id: "proj-unknown", project_name: "孤岛星火", l2_state: "RELEASED" }
  );
  assert.equal(emptyView.truth, "unknown");
  assert.equal(emptyView.has_data, false);
  assert.equal(emptyView.verification_mode, "unknown");
  assert.equal(emptyView.l2_reviewed_files, null);
  assert.ok(emptyView.stateLabel.includes("缺少终检报告"));
  const banner = ui.renderProjectTruthBanner(emptyView);
  assert.ok(banner.includes("孤岛星火"));
  assert.ok(banner.includes("已发布（缺少终检报告）"));
  assert.ok(banner.includes("尚无终检报告"));
  assert.ok(!banner.includes("verification_mode"), "缺报告时不得铺满英文未知胶囊");
  assert.ok(!banner.includes("build_smoke"));

  // 制作中且无 QA-FINAL 报告与阻塞项：横幅彻底隐藏（0px 占用，零未知刷屏）
  const running = ui.buildProjectTruthView("proj-6cd5b6", "RUNNING", null, { project_name: "灯塔守夜人" }, null);
  assert.equal(running.is_released_unverified, false);
  assert.equal(ui.shouldShowVerificationBanner(running), false);
  assert.equal(ui.renderProjectTruthBanner(running), "");
  const hiddenEl = ui.applyVerificationBanner(running);
  assert.equal(hiddenEl.classList.contains("hidden"), true, "制作中空态必须彻底隐藏验收条带");

  // 只有证据索引、没有报告正文：如实简洁提示
  const indexOnly = ui.buildProjectTruthView(
    "proj-cc59fe",
    "RELEASED",
    {
      project_id: "proj-cc59fe",
      qa_final_report_ref: null,
      qa_final_report: null,
      evidence: { QA_FINAL_REPORT: ["evidence/QA_FINAL_REPORT/qa_final_v1.0.0.json"] },
    },
    null,
    { project_id: "proj-cc59fe", l2_state: "RELEASED" }
  );
  assert.equal(indexOnly.truth, "unknown");
  assert.equal(indexOnly.has_data, false);
  assert.equal(indexOnly.qa_report_files.length, 1);
  const indexBanner = ui.renderProjectTruthBanner(indexOnly);
  assert.ok(indexBanner.includes("已归档报告"));
  assert.ok(indexBanner.includes("qa_final_v1.0.0.json"));
  assert.ok(indexBanner.includes("未读取到正文"));
}

/* ------------------------------------------------------------------ *
 * 6. Studio：会话/链接级验收字段也可用于判定（后端尚未加聚合字段时）
 * ------------------------------------------------------------------ */
{
  const { ui } = loadStudioApp();
  const viaSession = ui.buildProjectTruthView(
    "p2",
    "RELEASED",
    null,
    {
      project_state: "RELEASED",
      last_qa_summary: {
        verification_mode: "mock",
        build_smoke_result: "NOT_RUN",
        l2_reviewer: "mock-qa",
        l2_reviewed_files_count: 0,
      },
    },
    null
  );
  assert.equal(viaSession.truth, "non_real");
  assert.equal(viaSession.verification_mode, "mock");

  const viaLink = ui.buildProjectTruthView("p3", "", null, null, {
    project_id: "p3",
    l2_state: "RELEASED",
    verification_summary: { verification_mode: "real", build_smoke_result: "PASS", l2_reviewed_files_count: 9 },
  });
  assert.equal(viaLink.truth, "real");
  assert.equal(viaLink.l2_reviewed_files, 9);

  const merged = ui.collectVerificationExtra({ last_qa_summary: { a: 1 } }, { verification_summary: { b: 2 } });
  // vm 沙箱内创建的对象来自另一 realm，deepEqual 会因原型不同失败，这里按 JSON 语义比较
  assert.equal(JSON.stringify(merged), JSON.stringify({ a: 1, b: 2 }));
}

/* ------------------------------------------------------------------ *
 * 6.5 DOM 级断言：顶栏模式指示器与验收真实性条带真实写入页面节点
 * ------------------------------------------------------------------ */
{
  const { ui, document } = loadStudioApp();

  ui.updateModeIndicator({ deliberation_mock: false, orchestrator_mock: true, execution_mock: true });
  const pill = document.getElementById("studio-mode-pill");
  assert.ok(pill, "顶栏必须挂载模式指示器节点 #studio-mode-pill");
  assert.equal(pill.dataset.mode, "mixed");
  assert.ok(pill.innerHTML.includes("模式：混合"), pill.innerHTML);
  assert.ok(pill.innerHTML.includes("L1 实时"));
  assert.ok(pill.innerHTML.includes("L2 仿真"));
  assert.ok(pill.innerHTML.includes("L3 仿真"));
  assert.ok(pill.title.includes("平台有效模式：混合"));
  // 指示器必须挂在左侧栏（顶栏可见区域），而不是游离节点
  const left = document.querySelector(".studio-left");
  assert.ok(left.children.some((child) => child.id === "studio-mode-pill"), "模式指示器必须在 .studio-left 内");

  const view = ui.buildProjectTruthView(
    "proj-cc59fe",
    "RELEASED",
    { qa_final_report: MOCK_QA_REPORT },
    { project_state: "RELEASED" },
    { project_id: "proj-cc59fe", l2_state: "RELEASED" }
  );
  const banner = ui.applyVerificationBanner(view);
  assert.ok(banner, "验收真实性条带必须挂载到页面");
  assert.equal(banner.classList.contains("hidden"), false, "非真实已发布时必须展示警示条带");
  assert.ok(banner.innerHTML.includes("已发布但未经真实验收"));
  assert.ok(banner.innerHTML.includes('data-truth="non_real"'));
  const shell = document.querySelector(".studio-shell");
  assert.ok(shell.children.some((child) => child.id === "studio-verification-banner"), "条带必须在 .studio-shell 内");
}

/* ------------------------------------------------------------------ *
 * 7. Execution：PASS / FAIL / NOT_RUN 三态区分（回归 P1-9 第 3 点）
 * ------------------------------------------------------------------ */
{
  const { exec } = loadExecution();
  assert.ok(exec, "execution.js should expose __executionUiTruth__ for tests");

  assert.equal(exec.normalizeVerificationResult("PASS"), "PASS");
  assert.equal(exec.normalizeVerificationResult("fail"), "FAIL");
  assert.equal(exec.normalizeVerificationResult("FAILED"), "FAIL");
  assert.equal(exec.normalizeVerificationResult("ERROR"), "FAIL");
  assert.equal(exec.normalizeVerificationResult("NOT_RUN"), "NOT_RUN");
  assert.equal(exec.normalizeVerificationResult(""), "UNKNOWN");

  const passRow = exec.renderVerificationCheckRow({
    check_id: "PACKAGE.DIGEST.v1",
    result: "PASS",
    detail: "核验导入 12 个文件",
  });
  assert.ok(passRow.includes("✓ 通过"), passRow);
  assert.ok(passRow.includes("核验导入 12 个文件"));
  assert.ok(!passRow.includes("未运行"), `PASS 不应显示未运行：${passRow}`);
  assert.ok(passRow.includes('data-result="PASS"'));

  const failRow = exec.renderVerificationCheckRow({
    check_id: "INTEG.BUILD.SMOKE",
    result: "FAIL",
    run_mode: "REAL",
    detail: "npm run build 退出码 1",
    evidence: { failed_checks: ["tsc: error TS2304", "missing game/index.html"] },
  });
  assert.ok(failRow.includes("✕ 未通过"), `FAIL 必须显示未通过：${failRow}`);
  assert.ok(!failRow.includes("未运行"), `FAIL 不得被渲染成“未运行”：${failRow}`);
  assert.ok(failRow.includes("tsc: error TS2304"));
  assert.ok(failRow.includes('data-result="FAIL"'));
  assert.ok(failRow.includes("[REAL]"));

  const notRunRow = exec.renderVerificationCheckRow({
    check_id: "INTEG.BUILD.SMOKE",
    result: "NOT_RUN",
    run_mode: "NONE",
    evidence: { reason: "mock_mode_skipped_real_build_smoke" },
  });
  assert.ok(notRunRow.includes("○ 未运行"), notRunRow);
  assert.ok(notRunRow.includes("Mock 仿真模式跳过真实构建冒烟"), "NOT_RUN 必须展示可读原因");
  assert.ok(notRunRow.includes("mock_mode_skipped_real_build_smoke"));
  assert.ok(notRunRow.includes('data-result="NOT_RUN"'));

  const reasonOnly = exec.renderVerificationCheckRow({ result: "NOT_RUN", reason: "build_command_failed" });
  assert.ok(reasonOnly.includes("构建命令执行失败（build_command_failed）"));

  const unknownRow = exec.renderVerificationCheckRow({ result: "SOMETHING_ELSE", detail: "?" });
  assert.ok(unknownRow.includes("未知状态"), unknownRow);
}

/* ------------------------------------------------------------------ *
 * 8. Execution：verification_mode / mock 提示与整组渲染
 * ------------------------------------------------------------------ */
{
  const { exec } = loadExecution();
  const verification = [
    { check_id: "PACKAGE.DIGEST.v1", result: "PASS", detail: "核验导入 12 个文件" },
    { check_id: "INTEG.BUILD.SMOKE", result: "NOT_RUN", run_mode: "NONE", evidence: { reason: "mock_mode_skipped_real_build_smoke" } },
  ];

  const mockHint = exec.verificationModeHint({ verification_mode: "mock" }, verification);
  assert.equal(mockHint.mode, "mock");
  assert.ok(mockHint.text.includes("Mock 仿真"));

  const mockHtml = exec.renderVerificationChecks(verification, { verification_mode: "mock" });
  assert.ok(mockHtml.includes('data-verification-mode="mock"'));
  assert.ok(mockHtml.includes("验收模式含 Mock 仿真"));
  assert.ok(mockHtml.includes("✓ 通过"));
  assert.ok(mockHtml.includes("○ 未运行"));
  assert.ok(!mockHtml.includes("✕ 未通过"));

  const realHint = exec.verificationModeHint(
    { verification_mode: "real" },
    [{ check_id: "X", result: "PASS", run_mode: "REAL", detail: "ok" }]
  );
  assert.equal(realHint.mode, "real");
  assert.ok(realHint.text.includes("真实验收"));

  const unknownHint = exec.verificationModeHint({}, [{ result: "PASS", detail: "ok" }]);
  assert.equal(unknownHint.mode, "unknown");

  // 失败与未运行同时出现时二者都要如实呈现
  const mixedRows = exec.renderVerificationChecks(
    [
      { check_id: "A", result: "PASS", detail: "ok" },
      { check_id: "B", result: "FAIL", detail: "构建失败" },
      { check_id: "C", result: "NOT_RUN", evidence: { reason: "not_run" } },
    ],
    {}
  );
  assert.ok(mixedRows.includes("✓ 通过"));
  assert.ok(mixedRows.includes("✕ 未通过"));
  assert.ok(mixedRows.includes("○ 未运行"));
  assert.equal((mixedRows.match(/未运行/g) || []).length, 1, "只有 NOT_RUN 行可以出现“未运行”");

  // renderEvidence（artifact.checks）同样复用三态渲染
  const evidenceHtml = exec.renderEvidence({
    checks: [
      { check_id: "FILE.EXISTS", result: "PASS", detail: "存在" },
      { check_id: "FILE.HASH", result: "FAIL", detail: "摘要不符" },
    ],
  });
  assert.ok(evidenceHtml.includes("✓ 通过"));
  assert.ok(evidenceHtml.includes("✕ 未通过"));
}

/* ------------------------------------------------------------------ *
 * 9. Studio：模型中心 provider 切换重置 + live_applied 项目上下文
 * ------------------------------------------------------------------ */
{
  const { ui } = loadStudioApp();
  const studioSrc = fs.readFileSync(path.join(REPO_ROOT, "studio_frontend", "app.js"), "utf8");

  const magpieToOpenai = ui.resolveProviderSwitch({
    prevProvider: "magpie",
    nextProvider: "openai",
    apiBase: "http://127.0.0.1:3425/v1",
    apiKeyEnv: "MAGPIE_API_KEY",
  });
  assert.equal(magpieToOpenai.api_base, "https://api.openai.com/v1");
  assert.equal(magpieToOpenai.api_key_env, "OPENAI_API_KEY");

  const magpieToAnthropic = ui.resolveProviderSwitch({
    prevProvider: "magpie",
    nextProvider: "anthropic",
    apiBase: "http://127.0.0.1:3425/v1",
    apiKeyEnv: "MAGPIE_API_KEY",
  });
  assert.equal(magpieToAnthropic.api_base, "https://api.anthropic.com/v1");
  assert.equal(magpieToAnthropic.api_key_env, "ANTHROPIC_API_KEY");

  const customPreserved = ui.resolveProviderSwitch({
    prevProvider: "openai",
    nextProvider: "deepseek",
    apiBase: "https://proxy.example.com/v1",
    apiKeyEnv: "MY_CUSTOM_KEY",
  });
  assert.equal(customPreserved.api_base, "https://proxy.example.com/v1");
  assert.equal(customPreserved.api_key_env, "MY_CUSTOM_KEY");

  const emptyToGoogle = ui.resolveProviderSwitch({
    prevProvider: "magpie",
    nextProvider: "google",
    apiBase: "",
    apiKeyEnv: "",
  });
  assert.equal(emptyToGoogle.api_base, "https://generativelanguage.googleapis.com/v1beta");
  assert.equal(emptyToGoogle.api_key_env, "GEMINI_API_KEY");

  const toCompatible = ui.resolveProviderSwitch({
    prevProvider: "openai",
    nextProvider: "compatible",
    apiBase: "https://api.openai.com/v1",
    apiKeyEnv: "OPENAI_API_KEY",
  });
  assert.equal(toCompatible.api_base, "");

  const toCli = ui.resolveProviderSwitch({
    prevProvider: "magpie",
    nextProvider: "agy-cli",
    apiBase: "http://127.0.0.1:3425/v1",
    apiKeyEnv: "MAGPIE_API_KEY",
    isCli: true,
  });
  assert.equal(toCli.api_base, "");
  assert.equal(toCli.api_key_env, "GEMINI_API_KEY");

  assert.equal(
    ui.buildModelPoolUrl({ refresh: true, projectId: "proj-a/b c" }),
    "/api/studio/model-pool?refresh=1&project_id=proj-a%2Fb%20c"
  );
  assert.equal(ui.buildModelPoolUrl({ projectId: "proj-1" }), "/api/studio/model-pool?project_id=proj-1");
  assert.ok(studioSrc.includes("project_id=${encodeURIComponent(pid)}"), "模型池 URL 必须对 project_id 做 encodeURIComponent");
  assert.ok(studioSrc.includes('apiGet(buildModelPoolUrl({ refresh: false, projectId: activePid }))'));
  assert.ok(!studioSrc.includes('apiGet(buildModelPoolUrl({ refresh: true, projectId: activePid }))'), "打开模型中心不得自动重扫模型池");
  assert.ok(studioSrc.includes("hydratePoolStateWithLive"));
  assert.ok(studioSrc.includes("project_id: resolveLiveProjectId() || undefined"));
  assert.ok(studioSrc.includes("msg.l3_loaded === false && msg.l3_configured !== false"));
  assert.ok(!studioSrc.includes('apiGet("/api/studio/model-pool?refresh=1")'), "不得再遗漏激活项目 project_id");
}

/* ------------------------------------------------------------------ *
 * 10. L2 编排台：模型配置弹窗 provider 切换重置 + 动态 env/base 提示
 * ------------------------------------------------------------------ */
{
  const l2 = loadFrontendAppApi();
  const l2Src = fs.readFileSync(path.join(REPO_ROOT, "frontend", "app.js"), "utf8");

  assert.equal(l2.defaultBaseForProvider("magpie"), "http://127.0.0.1:3425/v1");
  assert.equal(l2.defaultEnvForProvider("magpie"), "MAGPIE_API_KEY");
  assert.equal(l2.defaultEnvForProvider("claude"), "ANTHROPIC_API_KEY");
  assert.equal(l2.defaultEnvForProvider("gemini"), "GEMINI_API_KEY");
  assert.equal(l2.defaultEnvForProvider("deepseek"), "DEEPSEEK_API_KEY");
  assert.equal(l2.defaultEnvForProvider("ollama"), "OLLAMA_API_KEY");

  const qaSwitch = l2.resolveProviderSwitch({
    prevProvider: "magpie",
    nextProvider: "openai",
    apiBase: "http://127.0.0.1:3425/v1",
    apiKeyEnv: "MAGPIE_API_KEY",
  });
  assert.equal(qaSwitch.api_base, "https://api.openai.com/v1");
  assert.equal(qaSwitch.api_key_env, "OPENAI_API_KEY");

  const arSwitch = l2.resolveProviderSwitch({
    prevProvider: "magpie",
    nextProvider: "anthropic",
    apiBase: "http://127.0.0.1:3425/v1",
    apiKeyEnv: "MAGPIE_API_KEY",
  });
  assert.equal(arSwitch.api_base, "https://api.anthropic.com/v1");
  assert.equal(arSwitch.api_key_env, "ANTHROPIC_API_KEY");

  const preserved = l2.resolveProviderSwitch({
    prevProvider: "magpie",
    nextProvider: "openai",
    apiBase: "https://gateway.example/v1",
    apiKeyEnv: "CUSTOM_KEY",
  });
  assert.equal(preserved.api_base, "https://gateway.example/v1");
  assert.equal(preserved.api_key_env, "CUSTOM_KEY");

  const clearedCompat = l2.resolveProviderSwitch({
    prevProvider: "magpie",
    nextProvider: "compatible",
    apiBase: "http://127.0.0.1:3425/v1",
    apiKeyEnv: "MAGPIE_API_KEY",
  });
  assert.equal(clearedCompat.api_base, "");
  assert.equal(clearedCompat.api_key_env, "OPENAI_API_KEY");

  assert.ok(l2.l2ProviderBasePlaceholder("openai").includes("https://api.openai.com/v1"));
  assert.ok(l2.l2ProviderBasePlaceholder("compatible").includes("自定义"));
  assert.ok(l2Src.includes("bindProviderDraft"));
  assert.ok(l2Src.includes("defaultEnvForProvider(qaProvider)"));
  assert.ok(l2Src.includes("defaultEnvForProvider(arProvider)"));
  assert.ok(!l2Src.includes('qa.api_key_env || "MAGPIE_API_KEY"'), "QA 默认 env 不得写死 MAGPIE_API_KEY");
  assert.ok(!l2Src.includes('ar.api_key_env || "MAGPIE_API_KEY"'), "架构师默认 env 不得写死 MAGPIE_API_KEY");
}

/* ------------------------------------------------------------------ *
 * 11. L1 策划台：provider 切换重置 + 动态默认影响面 + provider 提示
 * ------------------------------------------------------------------ */
{
  const l1 = loadL1ModelHelpers();
  const l1Src = fs.readFileSync(path.join(REPO_ROOT, "deliberation_frontend", "app.js"), "utf8");

  assert.equal(l1.defaultModelBase("magpie"), "http://127.0.0.1:3425/v1");
  assert.equal(l1.defaultModelBase("magpie", "http://127.0.0.1:9999/v1"), "http://127.0.0.1:9999/v1");
  assert.equal(l1.defaultModelBase("google"), "https://generativelanguage.googleapis.com/v1beta");
  assert.equal(l1.defaultModelEnv("ollama"), "OLLAMA_API_KEY");
  assert.equal(l1.defaultModelEnv("gemini-cli"), "GEMINI_API_KEY");

  const switched = l1.resolveModelProviderSwitch({
    prevProvider: "magpie",
    nextProvider: "openai",
    apiBase: "http://127.0.0.1:3425/v1",
    apiKeyEnv: "MAGPIE_API_KEY",
  });
  assert.equal(switched.api_base, "https://api.openai.com/v1");
  assert.equal(switched.api_key_env, "OPENAI_API_KEY");

  const custom = l1.resolveModelProviderSwitch({
    prevProvider: "magpie",
    nextProvider: "openai",
    apiBase: "https://my-gateway.example/v1",
    apiKeyEnv: "MY_KEY",
  });
  assert.equal(custom.api_base, "https://my-gateway.example/v1");
  assert.equal(custom.api_key_env, "MY_KEY");

  const resetFromCustomBase = l1.resolveModelProviderSwitch({
    prevProvider: "magpie",
    nextProvider: "openai",
    apiBase: "http://127.0.0.1:9999/v1",
    apiKeyEnv: "MAGPIE_API_KEY",
    magpieBase: "http://127.0.0.1:9999/v1",
  });
  assert.equal(resetFromCustomBase.api_base, "https://api.openai.com/v1", "旧 Magpie 网关默认地址应切换为新 provider 默认值");

  assert.ok(!l1Src.includes('allReqs.includes("SYS-002")'), "L1 默认影响面不得写死西游旧 ID");
  assert.ok(l1Src.includes("reqsByDiscipline.system") && l1Src.includes("reqsByDiscipline.audio"));
  assert.ok(!l1Src.includes('placeholder="接口地址（默认 http://127.0.0.1:3425/v1）"'), "API Base 占位不得写死 Magpie 默认值");
  assert.ok(l1Src.includes("basePlaceholder") && l1Src.includes("envPlaceholder"));
  assert.ok(l1Src.includes("resolveModelProviderSwitch"));
  assert.ok(l1Src.includes("l3_configured: res.l3_configured"));
  assert.ok(l1Src.includes("res.l3_loaded === false && res.l3_configured !== false"));
  assert.ok(!l1Src.includes("试玩反馈高危警示偏晚"), "L1 RFC 默认文案不得残留西游题材硬编码");
}

/* ------------------------------------------------------------------ *
 * 12. Item 26 回归：接缝全通过 + 未跑终检严禁误报「存在发布阻塞项」；
 *     真实阻塞项展示中文摘要 + 可点击详情弹窗（中文原因/原码/建议/跳转 03）
 * ------------------------------------------------------------------ */
{
  const { ui, document } = loadStudioApp();

  // 12a. 8/8 组全合流、XINTEG-STATIC-01 PASS、qa_final=null、state=RUNNING -> 严禁出现红色「存在发布阻塞项」
  const seamPassOnlyView = ui.buildProjectTruthView(
    "proj-generic-2d",
    "RUNNING",
    { qa_final_report_ref: null, qa_final_report: null, evidence: { QA_FINAL_REPORT: [] } },
    { project_id: "proj-generic-2d", project_name: "通用2D试玩项目", project_state: "RUNNING" },
    { project_id: "proj-generic-2d", project_name: "通用2D试玩项目", l2_state: "RUNNING", l3_state: "QA_FINAL_RUNNING" },
    {
      integration: {
        state: "QA_FINAL_RUNNING",
        expected_total: 8,
        expected_merged: 8,
        counts: { merged: 8, rejected: 1, dirty: 0 },
        qa_final: null,
        completion_blockers: null,
        release_blockers: null,
        seam_receipts: [{ checkpoint_id: "XINTEG-STATIC-01", status: "PASS" }],
      },
    }
  );
  assert.equal(seamPassOnlyView.has_blocker, false, "接缝全 PASS 且无阻塞字段时 has_blocker 必须为 false");
  assert.equal(seamPassOnlyView.has_data, false, "仅有前置接缝 PASS 且无终检报告时 has_data 必须为 false");
  assert.equal(seamPassOnlyView.seam_only_passed, true);
  assert.equal(ui.shouldShowVerificationBanner(seamPassOnlyView), false, "制作中待终检且无真实阻塞时应隐藏验收横幅");
  const seamPassHtml = ui.renderProjectTruthBanner(seamPassOnlyView);
  assert.equal(seamPassHtml, "", "不得渲染任何错误横幅");
  assert.ok(!seamPassHtml.includes("存在发布阻塞项"), "接缝全通过时严禁误报「存在发布阻塞项」");
  const hiddenBanner = ui.applyVerificationBanner(seamPassOnlyView);
  assert.equal(hiddenBanner.classList.contains("hidden"), true);

  // 12b. 真实阻塞项（blocking_reasons + completion_blockers + release_blockers + seam_failed）
  const realBlockerView = ui.buildProjectTruthView(
    "proj-blocked-2d",
    "RUNNING",
    { qa_final_report: null },
    { project_id: "proj-blocked-2d", project_name: "阻断校验项目", project_state: "RUNNING" },
    { project_id: "proj-blocked-2d", project_name: "阻断校验项目", l2_state: "RUNNING", l3_state: "COLLECTING" },
    {
      integration: {
        state: "COLLECTING",
        expected_total: 6,
        expected_merged: 6,
        counts: { merged: 6, dirty: 1 },
        qa_final: {
          passed: false,
          verification_mode: "real",
          release_eligible: false,
          blocking_reasons: ["real_entry_failed"],
          release_blockers: ["RELEASE_CONTRACT_REQUIRED"],
          l2_error: { error_code: "ERR_QA_TIMEOUT", message: "独立 QA 评审超时" },
        },
        completion_blockers: { DIRTY_PACKAGES: ["TG-M03"] },
        seam_receipts: [{ checkpoint_id: "XINTEG-STATIC-01", status: "FAILED" }],
      },
    }
  );
  assert.equal(realBlockerView.has_blocker, true);
  assert.ok(realBlockerView.blocker_details.length >= 4, "应汇总所有真实阻塞项明细");
  const blockerBannerHtml = ui.renderProjectTruthBanner(realBlockerView);
  assert.ok(blockerBannerHtml.includes("查看阻塞详情"), `横幅必须包含可点击详情入口：${blockerBannerHtml}`);
  assert.ok(blockerBannerHtml.includes('data-truth-act="open-blocker-modal"'), blockerBannerHtml);
  assert.ok(blockerBannerHtml.includes("真实入口运行未通过"), blockerBannerHtml);

  // 打开阻塞详情弹窗：核实中文原因、原始码、操作建议与跳转 03 按钮
  const modal = ui.openBlockerDetailsModal(realBlockerView);
  assert.ok(modal && !modal.classList.contains("hidden"), "阻塞详情弹窗打开后应可见");
  assert.ok(modal.innerHTML.includes("真实入口运行未通过"), modal.innerHTML);
  assert.ok(modal.innerHTML.includes("real_entry_failed"), modal.innerHTML);
  assert.ok(modal.innerHTML.includes("RELEASE_CONTRACT_REQUIRED"), modal.innerHTML);
  assert.ok(modal.innerHTML.includes("DIRTY_PACKAGES"), modal.innerHTML);
  assert.ok(modal.innerHTML.includes("跨模块接缝核验失败"), modal.innerHTML);
  assert.ok(modal.innerHTML.includes("独立 QA 评审超时"), modal.innerHTML);
  assert.ok(modal.innerHTML.includes("建议处理："), modal.innerHTML);
  assert.ok(modal.innerHTML.includes('data-blocker-act="goto-exec-total"'), modal.innerHTML);
  assert.ok(modal.innerHTML.includes("前往 03 执行产出处理"), modal.innerHTML);
  ui.closeBlockerDetailsModal();
  assert.equal(modal.classList.contains("hidden"), true, "关闭后应隐藏阻塞详情弹窗");

  // 12c. Item 27 回归：Studio 阻塞弹窗展示 qa_final.l2_findings 审出明细与涉事组 + E8_BUILD_OVERWROTE_CANDIDATE 中文翻译
  assert.equal(ui.formatBlockingReasonZh("E8_BUILD_OVERWROTE_CANDIDATE"), "构建脚本覆写了候选产物文件");
  const findingsView = ui.buildProjectTruthView(
    "proj-qa-findings",
    "RUNNING",
    { qa_final_report: null },
    { project_id: "proj-qa-findings", project_name: "终检明细项目", project_state: "RUNNING" },
    { project_id: "proj-qa-findings", project_name: "终检明细项目", l2_state: "RUNNING", l3_state: "COLLECTING" },
    {
      integration: {
        state: "COLLECTING",
        qa_final: {
          passed: false,
          verification_mode: "real",
          release_eligible: false,
          reviewer_model: "glm-5.4",
          l2_summary: "独立总 QA 发现 2 处核心问题",
          blocking_reasons: ["l2_qa_not_passed", "E8_BUILD_OVERWROTE_CANDIDATE"],
          suggested_reject_groups: ["TG-M01", "TG-INTEG-RUNTIME"],
          l2_findings: [
            {
              ac_id: "SYS-001-AC1",
              category: "gameplay",
              severity: "CRITICAL",
              path: "game/src/main.js",
              detail: "主循环未绑定键盘泄压事件",
              suggested_fix: "在 main.js 绑定 Space 键到 IN_RELEASE",
              group_id: "TG-INTEG-RUNTIME",
            },
          ],
        },
      },
    }
  );
  assert.equal(findingsView.l2_findings.length, 1);
  assert.deepEqual(Array.from(findingsView.suggested_reject_groups), ["TG-M01", "TG-INTEG-RUNTIME"]);
  const findingsModal = ui.openBlockerDetailsModal(findingsView);
  assert.ok(findingsModal.innerHTML.includes("独立总 QA 审出问题明细（1 条）"), findingsModal.innerHTML);
  assert.ok(findingsModal.innerHTML.includes("主循环未绑定键盘泄压事件"), findingsModal.innerHTML);
  assert.ok(findingsModal.innerHTML.includes("在 main.js 绑定 Space 键到 IN_RELEASE"), findingsModal.innerHTML);
  assert.ok(findingsModal.innerHTML.includes("TG-INTEG-RUNTIME"), findingsModal.innerHTML);
  assert.ok(findingsModal.innerHTML.includes("构建脚本覆写了候选产物文件"), findingsModal.innerHTML);
  assert.ok(findingsModal.innerHTML.includes('data-blocker-act="goto-exec-total"'), findingsModal.innerHTML);
  ui.closeBlockerDetailsModal();

  // 12d. Item 29 轨道 F 回归：qa_final.stale === true 且返工推进中（COLLECTING / REWORK）不误报红色「终检未通过」与首屏阻塞；
  //      未过期（stale === false）时仍严格告警
  for (const reworkL3State of ["REWORK", "COLLECTING"]) {
    const staleReworkView = ui.buildProjectTruthView(
      "proj-stale-rework",
      "RUNNING",
      { qa_final_report: null },
      { project_id: "proj-stale-rework", project_name: "返工推进项目", project_state: "RUNNING" },
      {
        project_id: "proj-stale-rework",
        project_name: "返工推进项目",
        l2_state: "RUNNING",
        l3_state: reworkL3State,
        l3_total_groups: 8,
        l3_merged_groups: 7,
      },
      {
        busy: false,
        integration: {
          state: reworkL3State,
          expected_total: 8,
          expected_merged: 7,
          counts: { merged: 7, dirty: 1 },
          qa_final: {
            passed: false,
            stale: true,
            rework_generation: 1,
            current_rework_generation: 2,
            verification_mode: "real",
            release_eligible: false,
            blocking_reasons: ["l2_qa_not_passed"],
          },
        },
      }
    );
    assert.equal(staleReworkView.qa_stale, true);
    assert.equal(staleReworkView.stale_qa_in_rework, true);
    assert.equal(staleReworkView.has_blocker, false, `${reworkL3State} 返工中过期报告不应算活跃阻塞`);
    const staleBanner = ui.renderProjectTruthBanner(staleReworkView);
    assert.ok(staleBanner.includes("返工推进中"), staleBanner);
    assert.ok(staleBanner.includes("旧终检报告已过期"), staleBanner);
    assert.ok(!staleBanner.includes("⚠ 终检未通过"), `返工推进中不得误报红色终检未通过：${staleBanner}`);
    assert.ok(!staleBanner.includes("存在发布阻塞项"), staleBanner);

    // 同步核验 buildAttentionBundle 在返工推进中不会弹出过期终检告警
    ui.setStudioStatusForTest({
      links: [
        {
          project_id: "proj-stale-rework",
          project_name: "返工推进项目",
          l2_state: "RUNNING",
          l3_state: reworkL3State,
        },
      ],
    });
    ui.setActiveProject("proj-stale-rework", { broadcast: false, persist: false });
    ui.setLiveStatusForTest({
      project_id: "proj-stale-rework",
      busy: false,
      total_groups: 8,
      merged_groups: 7,
      executing: [],
      pending_reviews: [],
      waiting_dispositions: [],
      rejected_packages: [],
      ai_errors: [],
      integration: {
        state: reworkL3State,
        qa_final: {
          passed: false,
          stale: true,
          blocking_reasons: ["l2_qa_not_passed"],
        },
      },
    });
    const staleBundle = ui.buildAttentionBundle();
    assert.equal(
      staleBundle.items.some((it) => it.kind === "qa_failed"),
      false,
      `${reworkL3State} 下已过期终检报告不得触发首屏 qa_failed 告警`
    );
  }

  // 未过期（stale === false）的失败终检报告必须仍严格告警
  const freshFailView = ui.buildProjectTruthView(
    "proj-fresh-fail",
    "RUNNING",
    { qa_final_report: null },
    { project_id: "proj-fresh-fail", project_name: "未过期失败项目", project_state: "RUNNING" },
    { project_id: "proj-fresh-fail", project_name: "未过期失败项目", l2_state: "RUNNING", l3_state: "COLLECTING" },
    {
      integration: {
        state: "COLLECTING",
        qa_final: {
          passed: false,
          stale: false,
          verification_mode: "real",
          release_eligible: false,
          blocking_reasons: ["l2_qa_not_passed"],
        },
      },
    }
  );
  assert.equal(freshFailView.stale_qa_in_rework, false);
  assert.equal(freshFailView.has_blocker, true);
  const freshFailBanner = ui.renderProjectTruthBanner(freshFailView);
  assert.ok(freshFailBanner.includes("⚠ 终检未通过"), `未过期失败终检必须严格告警：${freshFailBanner}`);
}

console.log("ui_truth_frontend_ok");
