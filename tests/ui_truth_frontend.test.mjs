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

console.log("ui_truth_frontend_ok");
