/**
 * 客户级故障处置前端改造回归与契约测试：
 *  1. extractCheckFailureDetails 正确解析 SYS.L1.v1 的 per_scenario_results
 *     （6 条中 3 条未通过：SC1/SC4/SC6 + 首条错误原因）并过滤空话「共享编排 L1 确定性检查」；
 *  2. buildInlineDispositionHtml 展示白话主结论 + 折叠 <details>查看技术详情</details>，
 *     且 100% 守住 !html.includes("第四条不应展示") 与全部既有 data-exec-action 契约；
 *  3. buildDispositionActionBody：留空指导点「开启新一轮」自动补标准审计 reason（guidance=""）不拦截，
 *     填写指导/选择换模时透传 guidance 与 override_model（含 reset_autorun_retries）；
 *  4. model-options 仅在 available && options.length > 0 时渲染换模下拉，无候选时诚实隐藏；
 *  5. goto_l2_scenario 携带 data-task / data-req；renderVerificationCheckRow 复用场景摘要且守住三态契约；
 *     Studio renderAttentionModal 优先展示白话 diagnostic_summary 并携带 data-group / data-task。
 *
 * 运行：node tests/test_customer_disposition_frontend.mjs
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

function loadExecution() {
  const document = makeDocFromHtml(["frontend/index.html"]);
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
  const ctx = vm.createContext(sandbox);
  const code = fs.readFileSync(path.join(REPO_ROOT, "frontend", "execution.js"), "utf8");
  vm.runInContext(code, ctx, { filename: "frontend/execution.js" });
  return { exec: sandbox.__executionUiTruth__ };
}

function loadStudio() {
  const document = makeDocFromHtml(["studio_frontend/index.html"]);
  const postedToFrames = [];
  const windowListeners = new Map();
  const sessionStorageMap = new Map();
  for (const fid of ["frame-deliberation", "frame-orchestrator", "frame-execution"]) {
    const f = document.getElementById(fid);
    if (f) {
      f.contentWindow = {
        postMessage(msg, origin) {
          postedToFrames.push({ frameId: fid, msg, origin });
        },
      };
    }
  }
  const timers = [];
  const sandbox = {
    document,
    window: {
      location: { hash: "", search: "", origin: "http://127.0.0.1:8090", pathname: "/" },
      addEventListener(type, fn) {
        if (!windowListeners.has(type)) windowListeners.set(type, []);
        windowListeners.get(type).push(fn);
      },
      parent: null,
      localStorage: { getItem: () => "", setItem() {}, removeItem() {} },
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
      timers.push({ fn, ms });
      return timers.length;
    },
    clearTimeout: () => {},
    setInterval: () => 0,
    clearInterval: () => {},
    fetch: () => Promise.reject(new Error("offline")),
    console,
  };
  sandbox.window.parent = sandbox.window;
  sandbox.globalThis = sandbox;
  const ctx = vm.createContext(sandbox);
  const code = fs.readFileSync(path.join(REPO_ROOT, "studio_frontend", "app.js"), "utf8");
  vm.runInContext(code, ctx, { filename: "studio_frontend/app.js" });
  const dispatchWindowMessage = async (data) => {
    for (const fn of windowListeners.get("message") || []) {
      await fn({ origin: "http://127.0.0.1:8090", data });
    }
  };
  return { ui: sandbox.__studioUiTruth__, document, postedToFrames, timers, dispatchWindowMessage, sessionStorageMap };
}

/* ------------------------------------------------------------------ *
 * 1. extractCheckFailureDetails：6 条场景中 3 条未通过 + 过滤静态空话
 * ------------------------------------------------------------------ */
{
  const { exec } = loadExecution();
  assert.equal(typeof exec.extractCheckFailureDetails, "function");

  const sysL1Check = {
    check_id: "SYS.L1.v1",
    result: "FAIL",
    detail: "共享编排 L1 确定性检查",
    evidence: {
      failed_checks: [
        "SYS-003-SC1: 状态 ST_PHASE 期望 won 实际 playing",
        "SYS-003-SC4: 未发射事件 EVT_WIN",
        "SYS-003-SC6: 边界扣血未钳制到 0",
      ],
      details: {
        sys_replay: {
          run_mode: "REAL",
          per_scenario_results: [
            { scenario_id: "SYS-003-SC1", passed: false, outcome: "ASSERTION_FAILED", errors: ["SYS-003-SC1: 状态 ST_PHASE 期望 won 实际 playing"] },
            { scenario_id: "SYS-003-SC2", passed: true, outcome: "PASSED", errors: [] },
            { scenario_id: "SYS-003-SC3", passed: true, outcome: "PASSED", errors: [] },
            { scenario_id: "SYS-003-SC4", passed: false, outcome: "ASSERTION_FAILED", errors: ["SYS-003-SC4: 未发射事件 EVT_WIN"] },
            { scenario_id: "SYS-003-SC5", passed: true, outcome: "PASSED", errors: [] },
            { scenario_id: "SYS-003-SC6", passed: false, outcome: "ASSERTION_FAILED", errors: ["SYS-003-SC6: 边界扣血未钳制到 0"] },
          ],
          run_log: "=== SYS-003-SC1 (FAIL) ===\nexpected ST_PHASE=won got playing",
        },
      },
    },
  };

  const parsed = exec.extractCheckFailureDetails(sysL1Check);
  assert.equal(parsed.checkId, "SYS.L1.v1");
  assert.equal(parsed.isGenericDetail, true, "应识别静态空话 共享编排 L1 确定性检查");
  assert.equal(parsed.scenarioStats.total, 6);
  assert.equal(parsed.scenarioStats.failed, 3);
  assert.deepEqual(Array.from(parsed.scenarioStats.failedIds), ["SYS-003-SC1", "SYS-003-SC4", "SYS-003-SC6"]);
  assert.equal(parsed.scenarioSummaryZh, "6 条验收场景中 3 条未通过：SYS-003-SC1、SYS-003-SC4、SYS-003-SC6");
  assert.equal(parsed.headline, parsed.scenarioSummaryZh);
  assert.ok(!parsed.headline.includes("共享编排 L1 确定性检查"), "主摘要不得被静态空话占位");
  assert.equal(parsed.scenarioStats.failedScenarios[0].reason, "状态 ST_PHASE 期望 won 实际 playing", "应去掉重复场景 ID 前缀");
  assert.ok(parsed.runLog.includes("expected ST_PHASE=won"));

  // renderVerificationCheckRow 复用场景摘要且保持三态契约
  const rowHtml = exec.renderVerificationCheckRow(sysL1Check);
  assert.ok(rowHtml.includes("✕ 未通过"));
  assert.ok(rowHtml.includes("6 条验收场景中 3 条未通过"));
  assert.ok(rowHtml.includes("SYS-003-SC1"));
  assert.ok(!rowHtml.includes("未运行"), "FAIL 行不得包含未运行字样");
}

/* ------------------------------------------------------------------ *
 * 2. buildInlineDispositionHtml：白话主结论 + 折叠技术详情 + 前 3 条红线 + 模型切换条件隐藏 + goto_l2_scenario 参数
 * ------------------------------------------------------------------ */
{
  const { exec } = loadExecution();

  const snapshot = {
    project_id: "proj-cust",
    spec_version: "v1.0.0",
    remote_role: "execution",
    autorun_max_item_retries: 2,
    groups: {
      "TG-GDD-M01": {
        group_id: "TG-GDD-M01",
        state_revision: 9,
        mutable: true,
        items: {
          "SYS-003": {
            task_id: "SYS-003",
            req_id: "SYS-003",
            title: "核心胜负结算",
            discipline: "system",
            state: "WAITING_DISPOSITION",
            blocking: {
              block_id: "BLK-003",
              kind: "convergence_gate",
              reason: "same_failure_fingerprint: repeated 3 times on SYS.L1.v1",
            },
            artifact: {
              checks: [
                {
                  check_id: "SYS.L1.v1",
                  result: "FAIL",
                  detail: "共享编排 L1 确定性检查",
                  evidence: {
                    details: {
                      sys_replay: {
                        per_scenario_results: [
                          { scenario_id: "SC1", passed: false, errors: ["SC1: 未转入 won"] },
                          { scenario_id: "SC2", passed: true, errors: [] },
                          { scenario_id: "SC3", passed: true, errors: [] },
                          { scenario_id: "SC4", passed: false, errors: ["SC4: 缺少 EVT_WIN"] },
                          { scenario_id: "SC5", passed: true, errors: [] },
                          { scenario_id: "SC6", passed: false, errors: ["SC6: 分数越界"] },
                        ],
                        run_log: "RAW_RUN_LOG_LINE_4000",
                      },
                    },
                  },
                },
                { check_id: "CHK-2", result: "FAIL", detail: "第二条失败明细" },
                { check_id: "CHK-3", result: "FAIL", detail: "第三条失败明细" },
                { check_id: "CHK-4", result: "FAIL", detail: "第四条不应展示" },
              ],
            },
            last_ai_error: { error_code: "AI_429", message: "请求过于频繁" },
          },
        },
      },
    },
  };

  // 2a. 有合格模型候选时渲染换模下拉
  const htmlWithModel = exec.buildInlineDispositionHtml(snapshot, {
    inStudio: true,
    busy: false,
    skipModelFetch: true,
    modelOptionsByTask: {
      "SYS-003": {
        ok: true,
        available: true,
        current_model: "auto/glm-5.4",
        options: [
          { model_id: "magpie::auto/kimi-k3", provider: "magpie", label: "Kimi K3", is_recommended: true },
          { model_id: "magpie::auto/deepseek-v4.1", provider: "magpie", label: "DeepSeek V4.1", is_recommended: false },
        ],
      },
    },
  });

  assert.ok(htmlWithModel.includes("待人工处置（1 项"), "保留待人工处置标题前缀");
  assert.ok(htmlWithModel.includes('data-disposition-kind="waiting_disposition"'));
  assert.ok(htmlWithModel.includes("6 条验收场景中 3 条未通过：SC1、SC4、SC6"), "主卡应直出场景失败汇总");
  assert.ok(htmlWithModel.includes("未转入 won") && htmlWithModel.includes("缺少 EVT_WIN"));
  assert.ok(htmlWithModel.includes("<details") && htmlWithModel.includes("查看技术详情"), "应提供折叠技术详情");
  assert.ok(htmlWithModel.includes("RAW_RUN_LOG_LINE_4000"), "技术详情应保留 run_log");
  assert.ok(!htmlWithModel.includes("第四条不应展示"), "严守前 3 条红线，包括技术详情内亦绝不泄漏第 4 条");
  assert.ok(htmlWithModel.includes("给 AI 的修改指导（选填）"), "输入框应改为选填修改指导");
  assert.ok(htmlWithModel.includes('data-exec-action="fill_guidance"'), "应提供快捷填充芯片");
  assert.ok(htmlWithModel.includes('data-override-model="SYS-003"') && htmlWithModel.includes("Kimi K3"), "有可用候选时应渲染换模下拉");
  assert.ok(htmlWithModel.includes('data-exec-action="copy_diagnostic"') && htmlWithModel.includes('data-exec-action="export_diagnostic"'));
  assert.ok(
    htmlWithModel.includes('data-exec-action="goto_l2_scenario"') &&
      htmlWithModel.includes('data-task="SYS-003"') &&
      htmlWithModel.includes('data-req="SYS-003"'),
    "前往 02 核对场景按钮必须携带 data-task 与 data-req"
  );

  // 2b. 无合格候选时诚实隐藏换模下拉；即使独立页（inStudio: false）也展示「前往 02 核对场景 →」与「前往 02 制作排程核对场景」提示
  const htmlNoModel = exec.buildInlineDispositionHtml(snapshot, {
    inStudio: false,
    busy: false,
    skipModelFetch: true,
    modelOptionsByTask: {
      "SYS-003": { ok: true, available: false, reason: "no_alternative_model", options: [] },
    },
  });
  assert.ok(!htmlNoModel.includes("data-override-model="), "无合格备选模型时必须诚实隐藏换模下拉");
  assert.ok(htmlNoModel.includes("前往 02 制作排程核对场景"), "保留提示中的 前往 02 制作排程核对场景 文案");
  assert.ok(htmlNoModel.includes('data-exec-action="goto_l2_scenario"'), "独立 03 页也应渲染 前往 02 核对场景 按钮");
  // P1 #2: convergence_gate 型 WAITING_DISPOSITION 不得渲染 reset_autorun_retries（后端明确拒绝并返 409）
  assert.ok(
    !htmlWithModel.includes('data-exec-action="reset_autorun_retries"'),
    "convergence_gate 型 WAITING_DISPOSITION 不得渲染 reset_autorun_retries 按钮"
  );

  // 2c. P1 #2 正向校验：no_verdict 与 retry_exhausted 型 WAITING_DISPOSITION 正常渲染 reset_autorun_retries；
  //     同时验证后端 5 类 diagnostic_summary（contract_or_scope / repair_exhausted）与 next_round_model_override 回显徽标
  const snapMultiKind = {
    project_id: "proj-cust",
    spec_version: "v1.0.0",
    remote_role: "execution",
    autorun_max_item_retries: 2,
    groups: {
      "TG-M02": {
        group_id: "TG-M02",
        state_revision: 5,
        mutable: true,
        items: {
          "SYS-NV": {
            task_id: "SYS-NV",
            title: "模型超时挂起任务",
            discipline: "system",
            state: "WAITING_DISPOSITION",
            autorun_retry_count: 2,
            blocking: { block_id: "BLK-NV", kind: "no_verdict", reason: "连续未裁定" },
            diagnostic_summary: {
              category: "contract_or_scope",
              headline_zh: "产物触发写域或契约校验拦截",
              failed_highlights: ["禁止修改 game/tools/"],
              recommended_action: "请在授权写域内修正后重做",
            },
            next_round_model_override: { model_id: "magpie::auto/kimi-k3", label: "Kimi K3" },
          },
          "SYS-RE": {
            task_id: "SYS-RE",
            title: "重试耗尽挂起任务",
            discipline: "system",
            state: "WAITING_DISPOSITION",
            autorun_retry_count: 3,
            blocking: { block_id: "BLK-RE", kind: "retry_exhausted", reason: "自动重试耗尽" },
            diagnostic_summary: {
              category: "repair_exhausted",
              headline_zh: "受限自动修复达到轮次上限",
              failed_highlights: ["repair_limit_reached"],
              recommended_action: "请补充指导并开启新一轮重做",
            },
            next_round_model_override: "magpie::auto/deepseek-v4.1",
          },
        },
      },
    },
  };
  const htmlMultiKind = exec.buildInlineDispositionHtml(snapMultiKind, {
    inStudio: false,
    busy: false,
    skipModelFetch: true,
  });
  assert.ok(htmlMultiKind.includes('data-exec-action="reset_autorun_retries"'), "no_verdict / retry_exhausted 型 WAITING_DISPOSITION 应渲染 reset_autorun_retries");
  assert.ok(htmlMultiKind.includes('data-fault-category="contract_or_scope"'), "应优先消费后端 diagnostic_summary.category=contract_or_scope");
  assert.ok(htmlMultiKind.includes('data-fault-category="repair_exhausted"'), "应优先消费后端 diagnostic_summary.category=repair_exhausted");
  assert.ok(htmlMultiKind.includes("严格限制在授权写域内修改文件"), "contract_or_scope 应匹配对应快捷指导芯片");
  assert.ok(htmlMultiKind.includes("放弃局部微调"), "repair_exhausted 应匹配对应快捷指导芯片");
  assert.ok(htmlMultiKind.includes("下轮换模：Kimi K3"), "对象型 next_round_model_override 应渲染 label 回显徽标");
  assert.ok(htmlMultiKind.includes("下轮换模：magpie::auto/deepseek-v4.1"), "字符串型 next_round_model_override 应渲染 model_id 回显徽标");
}

/* ------------------------------------------------------------------ *
 * 3. buildDispositionActionBody：留空自动补标准审计 reason；填写透传 guidance + override_model
 * ------------------------------------------------------------------ */
{
  const { exec } = loadExecution();
  assert.equal(typeof exec.buildDispositionActionBody, "function");

  const item = { task_id: "SYS-003", blocking: { block_id: "BLK-003" } };
  const group = { group_id: "TG-GDD-M01", state_revision: 12 };

  // 留空直接重做
  const emptyRetry = exec.buildDispositionActionBody("retryround", "SYS-003", item, group, {
    drafts: new Map(),
    overrideModels: new Map(),
  });
  assert.equal(emptyRetry.reason, "用户确认发起新一轮重做");
  assert.equal(emptyRetry.guidance, "");
  assert.equal(emptyRetry.item_id, "SYS-003");
  assert.equal(emptyRetry.task_id, "SYS-003");
  assert.equal(emptyRetry.block_id, "BLK-003");
  assert.equal(emptyRetry.override_model, undefined);

  // 填写指导 + 选择备选模型
  const guidedRetry = exec.buildDispositionActionBody("retryround", "SYS-003", item, group, {
    drafts: new Map([["disposition:SYS-003", "  优先修复 SC1 的 won 状态迁移  "]]),
    overrideModels: new Map([["SYS-003", "magpie::auto/kimi-k3"]]),
  });
  assert.equal(guidedRetry.reason, "用户补充指导并开启新一轮重做");
  assert.equal(guidedRetry.guidance, "优先修复 SC1 的 won 状态迁移");
  assert.equal(guidedRetry.override_model, "magpie::auto/kimi-k3");

  // reset_autorun_retries 也透传可选 guidance 与 override_model
  const guidedReset = exec.buildDispositionActionBody("reset_autorun_retries", "SYS-003", item, group, {
    drafts: new Map([["disposition:SYS-003", "简化输出避免截断"]]),
    overrideModels: new Map([["SYS-003", "magpie::auto/deepseek-v4.1"]]),
  });
  assert.equal(guidedReset.guidance, "简化输出避免截断");
  assert.equal(guidedReset.override_model, "magpie::auto/deepseek-v4.1");
  assert.ok(guidedReset.reason.length > 0);
}

/* ------------------------------------------------------------------ *
 * 4. Studio renderAttentionModal + goto-exec/goto-l2/switch-layer 防回弹 + switchLayer 透传 task_id/req_id
 * ------------------------------------------------------------------ */
{
  const { ui, document, postedToFrames, timers, dispatchWindowMessage, sessionStorageMap } = loadStudio();
  ui.setActiveProject("proj-cust", { broadcast: false, persist: false });
  ui.setLiveStatusForTest({
    project_id: "proj-cust",
    waiting_dispositions: [
      {
        group_id: "TG-GDD-M01",
        task_id: "SYS-003",
        title: "核心胜负结算",
        discipline: "system",
        kind: "convergence_gate",
        disposition_kind: "waiting_disposition",
        reason: "same_failure_fingerprint: raw backend text",
        diagnostic_summary: {
          category: "scenario_replay",
          headline_zh: "6 条验收场景中 3 条未通过：SC1、SC4、SC6",
          failed_highlights: ["SC1：未转入 won", "SC4：缺少 EVT_WIN"],
          recommended_action: "check_scenarios",
        },
      },
    ],
    pending_reviews: [],
    pending_group_reviews: [],
    rejected_packages: [],
    ai_errors: [],
    executing: [],
  });

  await ui.handleStudioLiveAction("open-modal", "", "");
  const modal = document.getElementById("studio-attention-modal");
  assert.ok(modal.innerHTML.includes("6 条验收场景中 3 条未通过：SC1、SC4、SC6"), "Studio 弹窗应优先展示白话 diagnostic_summary.headline_zh");
  assert.ok(modal.innerHTML.includes("重复失败已暂停"), "disposition_kind=waiting_disposition + kind=convergence_gate 应渲染中文状态徽章而非裸英文");
  assert.ok(modal.innerHTML.includes("SC1：未转入 won") && modal.innerHTML.includes("SC4：缺少 EVT_WIN"));
  assert.ok(
    modal.innerHTML.includes('data-attn-act="goto-exec"') &&
      modal.innerHTML.includes('data-group="TG-GDD-M01"') &&
      modal.innerHTML.includes('data-task="SYS-003"'),
    "Studio 弹窗跳转按钮必须携带 data-group 与 data-task"
  );

  // 4a. goto-exec 关闭弹窗同时必须记录 dismissedKey，防止 3.5s 轮询回弹
  const expectedKey = ui.buildAttentionBundle().key;
  assert.ok(expectedKey.length > 0);
  await ui.handleStudioLiveAction("goto-exec", "TG-GDD-M01", "SYS-003");
  assert.equal(ui.getStudioState().attentionOpen, false);
  assert.equal(ui.readDismissedAttnKey(), expectedKey, "goto-exec 必须写入 dismissed key 防轮询回弹");

  // 4b. goto-l2 同样写入 dismissedKey
  sessionStorageMap.clear();
  await ui.handleStudioLiveAction("open-modal", "", "");
  assert.equal(ui.getStudioState().attentionOpen, true);
  await ui.handleStudioLiveAction("goto-l2", "", "");
  assert.equal(ui.getStudioState().attentionOpen, false);
  assert.equal(ui.readDismissedAttnKey(), expectedKey, "goto-l2 必须写入 dismissed key 防轮询回弹");

  // 4c. 收到 studio:switch-layer 切往 orchestrator 时同样写入 dismissedKey 并关闭弹窗
  sessionStorageMap.clear();
  await ui.handleStudioLiveAction("open-modal", "", "");
  assert.equal(ui.getStudioState().attentionOpen, true);
  await dispatchWindowMessage({
    type: "studio:switch-layer",
    layer: "orchestrator",
    project_id: "proj-cust",
    group_id: "TG-GDD-M01",
    task_id: "SYS-003",
    req_id: "SYS-003",
  });
  assert.equal(ui.getStudioState().attentionOpen, false);
  assert.equal(ui.readDismissedAttnKey(), expectedKey, "studio:switch-layer 切往 orchestrator 必须写入 dismissed key 防轮询回弹");

  for (const t of timers) {
    if (t.ms === 40) t.fn();
  }
  const focusMsg = postedToFrames.find(
    (p) => p.frameId === "frame-orchestrator" && p.msg && p.msg.type === "studio:focus-task"
  );
  assert.ok(focusMsg, "切到 02 制作排程时应向 frame-orchestrator 派发 studio:focus-task");
  assert.equal(focusMsg.msg.task_id, "SYS-003");
  assert.equal(focusMsg.msg.req_id, "SYS-003");
  assert.equal(focusMsg.msg.group_id, "TG-GDD-M01");
}

/* ------------------------------------------------------------------ *
 * 5. 静态防回归 + L2 buildL3TaskLiveSummaryHtml 过滤静态空话
 * ------------------------------------------------------------------ */
{
  const execSrc = fs.readFileSync(path.join(REPO_ROOT, "frontend", "execution.js"), "utf8");
  assert.ok(execSrc.includes("repairInfo.rounds") && execSrc.includes("repairInfo.escalation"), "repairInfo 应优先读取后端真实字段 rounds/outcome/escalation/stop_reason");
  assert.ok(execSrc.includes("前往 02 制作排程核对场景"), "execution.js 必须保留 前往 02 制作排程核对场景 文案");
  const parseAssetVer = (html, file) => {
    const m = html.match(new RegExp(`${file.replace(".", "\\.")}\\?v=(\\d+)\\.(\\d+)\\.(\\d+)`));
    return m ? [Number(m[1]), Number(m[2]), Number(m[3])] : null;
  };
  const verGe = (a, b) => Boolean(a && (a[0] !== b[0] ? a[0] > b[0] : a[1] !== b[1] ? a[1] > b[1] : a[2] >= b[2]));
  const l2Html = fs.readFileSync(path.join(REPO_ROOT, "frontend", "index.html"), "utf8");
  assert.ok(verGe(parseAssetVer(l2Html, "execution.js"), [7, 6, 13]), "frontend/index.html 应递增 execution.js 版本号 (>= 7.6.13)");
  assert.ok(verGe(parseAssetVer(l2Html, "app.js"), [7, 6, 19]), "frontend/index.html 应递增 app.js 版本号 (>= 7.6.19)");
  const studioHtml = fs.readFileSync(path.join(REPO_ROOT, "studio_frontend", "index.html"), "utf8");
  assert.ok(verGe(parseAssetVer(studioHtml, "app.js"), [7, 6, 19]), "studio_frontend/index.html 应递增 app.js 版本号 (>= 7.6.19)");

  // P1 #3 静态+逻辑校验：frontend/app.js bootstrap() 解析 URL query task_id / req_id / group_id 并触发 focusTaskAndScenarioFromL3
  const appJsSrc = fs.readFileSync(path.join(REPO_ROOT, "frontend", "app.js"), "utf8");
  const bootStart = appJsSrc.indexOf("async function bootstrap()");
  const bootEnd = appJsSrc.indexOf("function setL2LoadingBar(", bootStart);
  assert.ok(bootStart > 0 && bootEnd > bootStart);
  const bootBlock = appJsSrc.slice(bootStart, bootEnd);
  assert.ok(bootBlock.includes('qParams.get("task_id")'), "bootstrap 必须解析 URL 中的 task_id");
  assert.ok(bootBlock.includes('qParams.get("req_id")'), "bootstrap 必须解析 URL 中的 req_id");
  assert.ok(bootBlock.includes('qParams.get("group_id")'), "bootstrap 必须解析 URL 中的 group_id");
  assert.ok(bootBlock.includes("focusTaskAndScenarioFromL3("), "bootstrap 收到 URL 聚焦参数时必须调用 focusTaskAndScenarioFromL3");

  // 验证 frontend/app.js 的 buildL3TaskLiveSummaryHtml 提取真实失败场景而非「共享编排 L1 确定性检查」
  const appSandbox = {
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
    fetch: () => Promise.reject(new Error("offline")),
  };
  appSandbox.window.parent = appSandbox.window;
  appSandbox.exports = appSandbox.module.exports;
  appSandbox.globalThis = appSandbox;
  vm.runInContext(
    fs.readFileSync(path.join(REPO_ROOT, "frontend", "app.js"), "utf8"),
    vm.createContext(appSandbox),
    { filename: "frontend/app.js" }
  );
  const liveHtml = appSandbox.module.exports.buildL3TaskLiveSummaryHtml(
    {
      task_id: "SYS-003",
      state: "WAITING_DISPOSITION",
      artifact: {
        checks: [
          {
            check_id: "SYS.L1.v1",
            result: "FAIL",
            detail: "共享编排 L1 确定性检查",
            evidence: {
              details: {
                sys_replay: {
                  per_scenario_results: [
                    { scenario_id: "SYS-003-SC1", passed: false, errors: ["SYS-003-SC1: 场景未断言任何状态变化"] },
                    { scenario_id: "SYS-003-SC2", passed: true, errors: [] },
                  ],
                },
              },
            },
          },
        ],
      },
    },
    "TG-M06"
  );
  assert.ok(liveHtml.includes("2 条验收场景中 1 条未通过：SYS-003-SC1"), liveHtml);
  assert.ok(!liveHtml.includes("共享编排 L1 确定性检查"), "L2 详情面板不应再展示静态空话");
}

/* ------------------------------------------------------------------ *
 * 6. Wave 4 W4-4 回归：qa.l2_error、autorun_wave waiting_disposition、failover accepted:false、L1-only 防 404 盲轮询
 * ------------------------------------------------------------------ */
{
  const { exec } = loadExecution();

  // 6a. execution.js 渲染 qa.l2_error（对象形态 + 字符串形态）
  const htmlDictErr = exec.renderTotalIntegration({
    remote_role: "execution",
    groups: {},
    integration: {
      state: "COLLECTING",
      qa_final: {
        passed: false,
        verdict: "NO_VERDICT",
        verification_mode: "real",
        l2_error: { error_code: "ERR_QA_TIMEOUT", message: "独立 QA 模型响应超时" },
      },
    },
  });
  assert.ok(htmlDictErr.includes("QA 评审报错："), "dict 形态 qa.l2_error 必须渲染 QA 评审报错");
  assert.ok(htmlDictErr.includes("独立 QA 模型响应超时"), htmlDictErr);

  const htmlStrErr = exec.renderTotalIntegration({
    remote_role: "execution",
    groups: {},
    integration: {
      state: "COLLECTING",
      qa_final: {
        passed: false,
        verdict: "REJECT",
        verification_mode: "real",
        l2_error: "QA 模型网关连接中断",
      },
    },
  });
  assert.ok(htmlStrErr.includes("QA 评审报错：") && htmlStrErr.includes("QA 模型网关连接中断"), "string 形态 qa.l2_error 必须渲染 QA 评审报错");

  // 6b. execution.js summarizeAutorunWaveResult：含 waiting_disposition_groups（中文提示 + focusDisposition）vs 不含（保留既有 no_runnable_groups）
  const waveWithWd = exec.summarizeAutorunWaveResult({
    delivered_groups: [],
    pending_review_groups: [],
    failed_groups: [],
    steps: [],
    stopped_reason: "no_runnable_groups",
    waiting_disposition_groups: ["TG-M01", "TG-M02"],
    waiting_disposition_items: [
      { group_id: "TG-M01", task_id: "SYS-001" },
      { group_id: "TG-M02", task_id: "NAR-001" },
    ],
  });
  assert.equal(waveWithWd.focusDisposition, true);
  assert.equal(waveWithWd.error, "", "含 waiting_disposition_groups 时不应直接抛出英文 no_runnable_groups 错误");
  assert.ok(waveWithWd.notice.includes("有 2 组") && waveWithWd.notice.includes("等待人工裁决"), waveWithWd.notice);
  assert.ok(!waveWithWd.notice.includes("no_runnable_groups"));

  const wavePureEmpty = exec.summarizeAutorunWaveResult({
    delivered_groups: [],
    pending_review_groups: [],
    failed_groups: [],
    steps: [],
    stopped_reason: "no_runnable_groups",
    waiting_disposition_groups: [],
    waiting_disposition_items: [],
  });
  assert.equal(wavePureEmpty.focusDisposition, false);
  assert.equal(wavePureEmpty.error, "no_runnable_groups", "不含 waiting_disposition 时保持既有 no_runnable_groups 行为");

  // 6c. Studio classifyStudioJobOutcome：waiting_disposition_groups 非空时即使 noop + no_runnable_groups 也判 pausedForHuman 并给中文文案
  const { ui } = loadStudio();
  const wdOutcome = ui.classifyStudioJobOutcome(
    {
      status: "succeeded",
      result: {
        stop_category: "noop",
        stopped_reason: "no_runnable_groups",
        paused_for_human: false,
        waiting_disposition_groups: ["TG-M03"],
        waiting_disposition_items: [{ group_id: "TG-M03", task_id: "SYS-003" }],
      },
    },
    "并行波次推进"
  );
  assert.equal(wdOutcome.pausedForHuman, true);
  assert.ok(wdOutcome.message.includes("有 1 组（TG-M03）共 1 项任务等待人工裁决"), wdOutcome.message);
  assert.ok(!wdOutcome.message.includes("no_runnable_groups"));

  const pureNoopOutcome = ui.classifyStudioJobOutcome(
    {
      status: "succeeded",
      result: {
        stop_category: "noop",
        stopped_reason: "no_runnable_groups",
        paused_for_human: false,
        waiting_disposition_groups: [],
        waiting_disposition_items: [],
      },
    },
    "并行波次推进"
  );
  assert.equal(pureNoopOutcome.pausedForHuman, false, "无待裁决项的纯 noop 不得误判 pausedForHuman");

  // 6d. Studio L1-only 项目防盲轮询 L2/L3 + failover accepted:false 走 warn 而非 ok
  const fetchedUrls = [];
  const customStudioDoc = makeDocFromHtml(["studio_frontend/index.html"]);
  let failoverMockResp = {
    ok: true,
    failover: { switched: true, failed_model: "m-old", new_model: "m-new" },
    autorun: { accepted: false, status: "rejected", error: "已有任务正在运行 (HTTP 409)" },
  };
  const customSandbox = {
    document: customStudioDoc,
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
    setTimeout: () => 0,
    clearTimeout: () => {},
    setInterval: () => 0,
    clearInterval: () => {},
    fetch: (url) => {
      const u = String(url);
      fetchedUrls.push(u);
      if (u.includes("/api/studio/model-pool/failover")) {
        return Promise.resolve({ ok: true, status: 200, json: async () => failoverMockResp });
      }
      if (u.includes("/api/studio/status")) {
        return Promise.resolve({
          ok: true,
          status: 200,
          json: async () => ({
            links: [
              {
                project_id: "proj-l1-only",
                in_l1: true,
                in_l2: false,
                in_l3: false,
                l3_present: false,
                l1_stage: "STEP1_CARD_PICK",
                l2_state: null,
                l3_state: null,
              },
            ],
            modes: { deliberation_mock: true, orchestrator_mock: true, execution_mock: true },
          }),
        });
      }
      return Promise.resolve({ ok: true, status: 200, json: async () => ({}) });
    },
    console,
  };
  customSandbox.window.parent = customSandbox.window;
  customSandbox.globalThis = customSandbox;
  vm.runInContext(
    fs.readFileSync(path.join(REPO_ROOT, "studio_frontend", "app.js"), "utf8"),
    vm.createContext(customSandbox),
    { filename: "studio_frontend/app.js" }
  );
  const customUi = customSandbox.__studioUiTruth__;
  await Promise.resolve();
  await Promise.resolve();

  // L1-only 项目应跳过 L2 与 L3 轮询
  customUi.setStudioStatusForTest({
    links: [
      {
        project_id: "proj-l1-only",
        in_l1: true,
        in_l2: false,
        in_l3: false,
        l3_present: false,
        l1_stage: "STEP1_CARD_PICK",
        l2_state: null,
        l3_state: null,
      },
    ],
  });
  fetchedUrls.length = 0;
  assert.equal(customUi.shouldPollL2ForProject("proj-l1-only"), false);
  assert.equal(customUi.shouldPollL3ForProject("proj-l1-only"), false);
  customUi.setActiveProject("proj-l1-only", { broadcast: false, persist: false });
  await customUi.fetchProjectEvidence("proj-l1-only", { force: true });
  await customUi.pollActiveProjectLive();
  const blindCalls = fetchedUrls.filter(
    (u) => u.includes("/orchestrator/api/projects/proj-l1-only") || u.includes("/execution/api/projects/proj-l1-only")
  );
  assert.deepEqual(blindCalls, [], `L1-only 项目不得盲打 L2/L3 接口，实际请求: ${JSON.stringify(blindCalls)}`);

  // 交接至 L2/L3 后立即恢复轮询
  customUi.setStudioStatusForTest({
    links: [
      {
        project_id: "proj-l1-only",
        in_l1: true,
        in_l2: true,
        in_l3: true,
        l3_present: true,
        l1_stage: "FROZEN",
        l2_state: "RUNNING",
        l3_state: "COLLECTING",
      },
    ],
  });
  assert.equal(customUi.shouldPollL2ForProject("proj-l1-only"), true);
  assert.equal(customUi.shouldPollL3ForProject("proj-l1-only"), true);

  // failover 切模成功但 autorun.accepted === false -> 必须走 warn 而非 ok
  customUi.dismissAllToasts();
  await customUi.handleStudioLiveAction("failover-model", "TG-M01", "SYS-001", { model: "m-old", disc: "system", err: "429" });
  const foToasts = customUi.getToastSnapshot();
  assert.ok(
    foToasts.some((t) => t.kind === "warn" && t.msg.includes("m-new") && t.msg.includes("未受理") && t.msg.includes("HTTP 409")),
    `failover autorun.accepted=false 必须弹 warn 提示原因：${JSON.stringify(foToasts)}`
  );
  assert.ok(
    !foToasts.some((t) => t.kind === "ok" && t.msg.includes("m-new")),
    `failover autorun.accepted=false 不得弹绿 ok Toast：${JSON.stringify(foToasts)}`
  );

  // 6e. Polish-B 回归：frontend/app.js refreshModeAndEvidence 在空 currentProjectId 时跳过 /evidence，彻底杜绝 /projects//evidence 404
  const l2Fetched = [];
  const l2Sandbox = {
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
    fetch: (url) => {
      const u = String(url);
      l2Fetched.push(u);
      return Promise.resolve({
        ok: true,
        status: 200,
        json: async () => ({ modes: { deliberation_mock: true, orchestrator_mock: true, execution_mock: true }, links: [] }),
      });
    },
  };
  l2Sandbox.window.parent = l2Sandbox.window;
  l2Sandbox.exports = l2Sandbox.module.exports;
  l2Sandbox.globalThis = l2Sandbox;
  vm.runInContext(
    fs.readFileSync(path.join(REPO_ROOT, "frontend", "app.js"), "utf8"),
    vm.createContext(l2Sandbox),
    { filename: "frontend/app.js" }
  );
  l2Fetched.length = 0;
  await l2Sandbox.module.exports.refreshModeAndEvidence();
  const emptyEvidenceCalls = l2Fetched.filter((u) => u.includes("/evidence"));
  assert.deepEqual(
    emptyEvidenceCalls,
    [],
    `空 currentProjectId 时 refreshModeAndEvidence 不得发起 /evidence 请求，实际请求: ${JSON.stringify(emptyEvidenceCalls)}`
  );

  // 6f. 轨道 2 回归：ERR_EXEC_CONFLICT 透出真实阻断原因，绝不被笼统“L2 与 L3 状态不一致”覆盖
  const l2Api = l2Sandbox.module.exports;
  const formattedConflict = l2Api.formatApiError(
    {
      error_code: "ERR_EXEC_CONFLICT",
      message: "run_qa_final 前置不满足：缺少终检发布合同",
      user_message: "执行层状态冲突：L2 与 L3 的项目、计划摘要或消息状态不一致，当前操作被拒绝。",
      details: {
        integration_code: "ERR_TOTAL_NOT_COMPLETE",
        blockers: { RELEASE_CONTRACT_REQUIRED: ["v1.0.0"] },
      },
    },
    409
  );
  assert.ok(formattedConflict.includes("缺少终检发布合同"), `应透出 RELEASE_CONTRACT_REQUIRED 中文阻断：${formattedConflict}`);
  assert.ok(formattedConflict.includes("RELEASE_CONTRACT_REQUIRED"), formattedConflict);
  assert.ok(!formattedConflict.includes("L2 与 L3 的项目、计划摘要或消息状态不一致"), `不得被笼统状态冲突覆盖：${formattedConflict}`);

  const humanizedSpecific = l2Api.humanizeErrorText("[ERR_EXEC_CONFLICT] declare_complete 前置不满足：SEAM_RECEIPTS_MISSING_OR_FAILED");
  assert.ok(humanizedSpecific.includes("跨模块接缝验证未通过"), humanizedSpecific);
  assert.ok(!humanizedSpecific.includes("L2 与 L3 的项目、计划摘要或消息状态不一致"), humanizedSpecific);

  const humanizedGeneric = l2Api.humanizeErrorText("[ERR_EXEC_CONFLICT] 请求失败");
  assert.ok(humanizedGeneric.includes("执行层状态冲突"), `无具体原因时仍应回退通用兜底：${humanizedGeneric}`);

  // 6f-2. V2 收口：真实无 ERR_ 前缀 wire 值（含不带 blockers 场景）与带 ERR_ 前缀均命中专属中文标题
  for (const [wireCode, expectedZh] of [
    ["TOTAL_NOT_COMPLETE", "总工程尚未满足完成/终检条件"],
    ["TOTAL_STATE_CONFLICT", "总工程前置条件未满足"],
    ["TOTAL_MOCK_NOT_RELEASABLE", "Mock 证据不可直接发布"],
    ["ERR_SEAM_RECEIPTS_MISSING_OR_FAILED", "跨模块接缝验证未通过"],
    ["ERR_TOTAL_NOT_COMPLETE", "总工程尚未满足完成/终检条件"],
  ]) {
    const resNoBlockers = l2Api.formatApiError(
      {
        error_code: "ERR_EXEC_CONFLICT",
        message: "请求失败",
        user_message: "执行层状态冲突：L2 与 L3 的项目、计划摘要或消息状态不一致，当前操作被拒绝。",
        details: { integration_code: wireCode },
      },
      409
    );
    assert.ok(resNoBlockers.includes(expectedZh), `[${wireCode}] 应命中中文专属标题 ${expectedZh}，实际：${resNoBlockers}`);
    assert.ok(
      !resNoBlockers.includes("L2 与 L3 的项目、计划摘要或消息状态不一致"),
      `[${wireCode}] 不得回落笼统状态冲突文案：${resNoBlockers}`
    );
  }

  // 6g. 总工程面板 completion_blockers 白话翻译 + 已全合流时不误导“未合流必需组”
  const htmlBlockersMerged = exec.renderTotalIntegration({
    remote_role: "execution",
    groups: {},
    integration: {
      state: "COLLECTING",
      expected_total: 8,
      expected_merged: 8,
      counts: { merged: 8 },
      packages: [{ group_id: "TG-M01", status: "MERGED" }],
      completion_blockers: { RELEASE_CONTRACT_REQUIRED: [], SCENARIO_APPROVAL_REQUIRED: ["SCN-01"] },
      missing_expected_groups: ["TG-M01"],
    },
  });
  assert.ok(htmlBlockersMerged.includes("缺少终检发布合同（需确认发布契约与批准场景）"), htmlBlockersMerged);
  assert.ok(htmlBlockersMerged.includes("尚有验收场景未获 G2 审批"), htmlBlockersMerged);
  assert.ok(!htmlBlockersMerged.includes("未合流必需组"), "已全合流（merged>=expected_total）时绝不可误导展示 未合流必需组");

  const htmlBlockersEmptyMissing = exec.renderTotalIntegration({
    remote_role: "execution",
    groups: {},
    integration: {
      state: "COLLECTING",
      expected_total: 8,
      expected_merged: 6,
      counts: { merged: 6 },
      packages: [],
      completion_blockers: { SEAM_RECEIPTS_MISSING_OR_FAILED: ["XINTEG-STATIC-01"] },
      missing_expected_groups: [],
    },
  });
  assert.ok(htmlBlockersEmptyMissing.includes("跨模块接缝验证未通过"), htmlBlockersEmptyMissing);
  assert.ok(!htmlBlockersEmptyMissing.includes("未合流必需组"), "missing_expected_groups 为空时不得展示 未合流必需组");

  // 6h. Item 26 回归：QA_FINAL_RUNNING 下区分「待运行终检」vs「终检中」，且 Studio 顶部条展示等待运行终检与高亮 CTA
  const { ui: studioUi, document: studioDoc } = loadStudio();
  studioUi.setStudioStatusForTest({
    links: [
      {
        project_id: "proj-qa-ready",
        project_name: "终检就绪项目",
        l2_state: "RUNNING",
        l3_state: "QA_FINAL_RUNNING",
        l3_total_groups: 8,
        l3_merged_groups: 8,
      },
    ],
  });
  studioUi.setActiveProject("proj-qa-ready", { broadcast: false, persist: false });
  studioUi.setLiveStatusForTest({
    project_id: "proj-qa-ready",
    busy: false,
    active_autoruns: [],
    total_groups: 8,
    merged_groups: 8,
    total_tasks: 14,
    approved_tasks: 14,
    executing: [],
    pending_reviews: [],
    waiting_dispositions: [],
    rejected_packages: [],
    ai_errors: [],
    runnable_groups: [],
    next_runnable: null,
    integration: { state: "QA_FINAL_RUNNING", qa_final: null },
  });
  studioUi.renderStudioLiveStrip();
  const stripEl = studioDoc.getElementById("studio-live-strip");
  assert.ok(stripEl, "应存在 #studio-live-strip");
  assert.ok(stripEl.innerHTML.includes("等待运行终检（QA-FINAL）"), `全组合流待终检时应显示等待运行终检：${stripEl.innerHTML}`);
  assert.ok(stripEl.innerHTML.includes('data-studio-live-act="goto-exec-total"'), stripEl.innerHTML);
  assert.ok(stripEl.innerHTML.includes("前往 03 运行终检"), stripEl.innerHTML);
  assert.ok(!stripEl.innerHTML.includes("当前空闲"), `待运行终检时不得误导显示 当前空闲：${stripEl.innerHTML}`);

  // 当 busy=true（终检真正运行中）时，Studio 顶部条显示忙碌态，不误报待运行终检或空闲
  studioUi.setLiveStatusForTest({
    project_id: "proj-qa-ready",
    busy: true,
    active_autoruns: ["qa_final"],
    total_groups: 8,
    merged_groups: 8,
    total_tasks: 14,
    approved_tasks: 14,
    executing: [],
    pending_reviews: [],
    waiting_dispositions: [],
    rejected_packages: [],
    ai_errors: [],
    runnable_groups: [],
    next_runnable: null,
    integration: { state: "QA_FINAL_RUNNING", qa_final: null },
  });
  studioUi.renderStudioLiveStrip();
  assert.ok(stripEl.innerHTML.includes("AI 正在后台执行"), stripEl.innerHTML);
  assert.ok(!stripEl.innerHTML.includes("当前空闲"), stripEl.innerHTML);

  // 03 总工程卡片：QA_FINAL_RUNNING + qa_final=null + busy=false -> 「待运行终检」+ 主样式 run_qa_final 按钮
  const htmlQaIdle = exec.renderTotalIntegration({
    remote_role: "execution",
    busy: false,
    active_autoruns: [],
    groups: {},
    integration: {
      state: "QA_FINAL_RUNNING",
      expected_total: 8,
      expected_merged: 8,
      counts: { merged: 8 },
      packages: [],
      qa_final: null,
    },
  });
  assert.ok(htmlQaIdle.includes("总工程进度 · 待运行终检"), `空闲待终检应显示 待运行终检：${htmlQaIdle}`);
  assert.ok(htmlQaIdle.includes("终检尚未启动"), htmlQaIdle);
  assert.ok(
    htmlQaIdle.includes('class="primary-btn btn-xs" data-exec-action="run_qa_final"'),
    `待运行终检时 run_qa_final 应升级为高亮主按钮：${htmlQaIdle}`
  );
  assert.equal(exec.TOTAL_STATE_LABELS.QA_FINAL_RUNNING, "终检中", "对外导出的 TOTAL_STATE_LABELS 保持兼容不变");

  // 03 总工程卡片：busy=true（终检真正运行中）-> 切回「终检中」+ 终检正在运行中
  const htmlQaRunning = exec.renderTotalIntegration({
    remote_role: "execution",
    busy: true,
    active_autoruns: ["qa_final"],
    groups: {},
    integration: {
      state: "QA_FINAL_RUNNING",
      expected_total: 8,
      expected_merged: 8,
      counts: { merged: 8 },
      packages: [],
      qa_final: null,
    },
  });
  assert.ok(htmlQaRunning.includes("总工程进度 · 终检中"), `运行中应显示 终检中：${htmlQaRunning}`);
  assert.ok(htmlQaRunning.includes("终检正在运行中"), htmlQaRunning);
  assert.ok(
    htmlQaRunning.includes('class="quiet-btn btn-xs" data-exec-action="run_qa_final"'),
    `运行中 run_qa_final 应保持次要样式：${htmlQaRunning}`
  );

  // 6i. Item 27 回归：QA-FINAL 审出 l2_findings 明细 + COLLECTING 态开放 reject_total 预填返工 + E8_BUILD_OVERWROTE_CANDIDATE + 异步 202 阶段进度联动
  const qaFailedWithFindings = {
    passed: false,
    verdict: "REJECT",
    verification_mode: "real",
    release_eligible: false,
    reviewer_model: "glm-5.4",
    l2_decision: "FAIL",
    l2_summary: "主界面入口与联调逻辑存在 2 项阻断缺陷",
    l2_notes: ["真实入口点击未推进至 won"],
    blocking_reasons: ["l2_qa_not_passed"],
    suggested_reject_groups: ["TG-M01", "TG-INTEG-RUNTIME"],
    l2_findings: [
      {
        ac_id: "SYS-001-AC1",
        category: "gameplay",
        severity: "CRITICAL",
        path: "game/src/main.js",
        detail: "点击主按钮未推进核心压力阀状态机",
        evidence: "handleStart 未调用 runtime.step",
        suggested_fix: "在按钮点击回调中调用 runtime.step('IN_PRESS') 并同步 DOM",
        suspect_upstream_task_id: "INTEG-RUNTIME",
        group_id: "TG-INTEG-RUNTIME",
      },
      {
        ac_id: "ART-001-AC2",
        category: "visual",
        severity: "MAJOR",
        path: "game/assets/valve.svg",
        detail: "表盘指针偏移未居中",
        suggested_fix: "修正 SVG transform-origin 至中心点",
        suspect_upstream_task_id: "ART-001",
        group_id: "TG-M01",
      },
    ],
  };
  const htmlCollectingQaFail = exec.renderTotalIntegration({
    remote_role: "execution",
    busy: false,
    active_autoruns: [],
    groups: { "TG-M01": { items: {} }, "TG-INTEG-RUNTIME": { items: {} } },
    integration: {
      state: "COLLECTING",
      expected_total: 8,
      expected_merged: 8,
      counts: { merged: 8 },
      packages: [],
      qa_final: qaFailedWithFindings,
    },
  });
  assert.ok(htmlCollectingQaFail.includes("独立总 QA 审出问题明细（2 条）"), htmlCollectingQaFail);
  assert.ok(htmlCollectingQaFail.includes("glm-5.4"), htmlCollectingQaFail);
  assert.ok(htmlCollectingQaFail.includes("主界面入口与联调逻辑存在 2 项阻断缺陷"), htmlCollectingQaFail);
  assert.ok(htmlCollectingQaFail.includes("点击主按钮未推进核心压力阀状态机"), htmlCollectingQaFail);
  assert.ok(htmlCollectingQaFail.includes("game/src/main.js"), htmlCollectingQaFail);
  assert.ok(htmlCollectingQaFail.includes("修复建议："), htmlCollectingQaFail);
  assert.ok(htmlCollectingQaFail.includes('data-total-reject-panel="1"'), "COLLECTING + qa_final.passed=false 必须展示 reject_total 打回面板");
  assert.ok(htmlCollectingQaFail.includes('data-exec-action="reject_total"'), htmlCollectingQaFail);
  assert.ok(htmlCollectingQaFail.includes('value="TG-M01, TG-INTEG-RUNTIME"'), "应自动预填 suggested_reject_groups");
  assert.ok(htmlCollectingQaFail.includes("终检未通过（共 2 项问题）"), "应自动预填中文打回理由摘要");

  // E8_BUILD_OVERWROTE_CANDIDATE 中文标题 + last_total_rejection 结构化高亮
  const formattedOverwriteErr = l2Api.formatApiError(
    {
      error_code: "ERR_EXEC_CONFLICT",
      message: "请求失败",
      details: { integration_code: "E8_BUILD_OVERWROTE_CANDIDATE" },
    },
    409
  );
  assert.ok(formattedOverwriteErr.includes("构建脚本覆写了候选产物文件"), formattedOverwriteErr);
  assert.ok(!formattedOverwriteErr.includes("L2 与 L3 的项目、计划摘要或消息状态不一致"), formattedOverwriteErr);

  const rejHtml = exec.renderLastTotalRejectionHtml({
    failure: {
      code: "E8_BUILD_OVERWROTE_CANDIDATE",
      detail: "tools/build.mjs 覆写了候选提交文件",
      evidence: {
        overwritten_files: [
          { path: "game/src/main.js", expected_sha256: "aaaaaaaa11111111", actual_sha256: "bbbbbbbb22222222" },
        ],
        build_smoke: { evidence: { error: "build.mjs overwrote src/main.js from stale src/main.ts" } },
      },
    },
  });
  assert.ok(rejHtml.includes("构建脚本覆写了候选产物文件"), rejHtml);
  assert.ok(rejHtml.includes("被构建脚本覆写的文件（1 个）"), rejHtml);
  assert.ok(rejHtml.includes("game/src/main.js"), rejHtml);
  assert.ok(rejHtml.includes("aaaaaaaa"), rejHtml);
  assert.ok(rejHtml.includes("build.mjs overwrote src/main.js"), rejHtml);

  // 异步 202 run_qa_final 阶段进度：03 卡片 + _detectBackendWork + Studio 顶部实时条联动
  assert.equal(
    exec.normalizeQaFinalJobUrl("/execution/api/projects/p1/execution/jobs/j1", "/api/projects/p1/execution", "j1"),
    "/api/projects/p1/execution/jobs/j1"
  );
  assert.equal(
    exec.normalizeQaFinalJobUrl("/api/projects/p1/execution/jobs/j2", "/api/projects/p1/execution", "j2"),
    "/api/projects/p1/execution/jobs/j2"
  );

  const qaStageRun = {
    action: "run_qa_final",
    group_id: "__total__",
    label: "正在运行终检（QA-FINAL）",
    stage: "backfill",
    stage_label: "正在复验回填历史合流包 (3/8: TG-M04)",
    current: 3,
    total: 8,
  };
  const backendWorkQa = exec.detectBackendWorkForSnapshot({
    busy: true,
    groups: {},
    active_autoruns: [qaStageRun],
  });
  assert.equal(backendWorkQa.active, true);
  assert.ok(backendWorkQa.label.includes("正在运行终检"), backendWorkQa.label);
  assert.ok(backendWorkQa.detail.includes("正在复验回填历史合流包 (3/8: TG-M04)"), backendWorkQa.detail);

  const htmlQaStageCard = exec.renderTotalIntegration({
    remote_role: "execution",
    busy: true,
    active_autoruns: [qaStageRun],
    groups: {},
    integration: {
      state: "QA_FINAL_RUNNING",
      expected_total: 8,
      expected_merged: 8,
      counts: { merged: 8 },
      packages: [],
      qa_final: null,
    },
  });
  assert.ok(htmlQaStageCard.includes("总工程进度 · 终检中"), htmlQaStageCard);
  assert.ok(htmlQaStageCard.includes("正在复验回填历史合流包 (3/8: TG-M04)"), htmlQaStageCard);
  assert.ok(!htmlQaStageCard.includes("待运行终检"), htmlQaStageCard);

  studioUi.setLiveStatusForTest({
    project_id: "proj-qa-ready",
    busy: true,
    active_autoruns: [qaStageRun],
    total_groups: 8,
    merged_groups: 8,
    total_tasks: 14,
    approved_tasks: 14,
    executing: [],
    pending_reviews: [],
    waiting_dispositions: [],
    rejected_packages: [],
    ai_errors: [],
    runnable_groups: [],
    next_runnable: null,
    integration: { state: "QA_FINAL_RUNNING", qa_final: null },
  });
  studioUi.renderStudioLiveStrip();
  assert.ok(stripEl.innerHTML.includes("正在运行终检（QA-FINAL）"), stripEl.innerHTML);
  assert.ok(stripEl.innerHTML.includes("正在复验回填历史合流包 (3/8: TG-M04)"), stripEl.innerHTML);
  assert.ok(!stripEl.innerHTML.includes("__total__"), "不得暴露内部哨兵 __total__");
  assert.ok(!stripEl.innerHTML.includes("当前空闲"), stripEl.innerHTML);

  // 6j. Item 27 F2 回归：BUG-2 异步 run_qa_final 对象型 error 不拼 [object Object] 且不被历史 blocking_reasons 覆盖
  const asyncObjErrOutcome = exec.resolveAsyncQaFinalOutcome(
    {
      status: "failed",
      error: {
        error_code: "ERR_EXEC_CONFLICT",
        message: "未完成全部必需组",
        details: { code: "TOTAL_NOT_COMPLETE" },
      },
      result: null,
    },
    {
      integration: {
        qa_final: {
          passed: false,
          blocking_reasons: ["old_stale_blocker_should_not_override"],
        },
      },
    }
  );
  assert.equal(asyncObjErrOutcome.ok, false);
  assert.ok(!asyncObjErrOutcome.error.includes("[object Object]"), `绝不可拼出 [object Object]：${asyncObjErrOutcome.error}`);
  assert.ok(asyncObjErrOutcome.error.includes("未完成全部必需组"), `必须保留真实失败原因：${asyncObjErrOutcome.error}`);
  assert.ok(
    !asyncObjErrOutcome.error.includes("old_stale_blocker_should_not_override"),
    `异步 job failed 时不得被快照历史 blocking_reasons 覆盖：${asyncObjErrOutcome.error}`
  );

  // 6k. Item 27 F2 回归：BUG-1 前端纵深防御（QA_FINAL_RUNNING + busy=false + 未过期失败 qa -> 展示打回返工面板而不误报运行中）
  const htmlQaRunningFailedDefense = exec.renderTotalIntegration({
    remote_role: "execution",
    busy: false,
    active_autoruns: [],
    groups: { "TG-M01": { items: {} }, "TG-INTEG-RUNTIME": { items: {} } },
    integration: {
      state: "QA_FINAL_RUNNING",
      expected_total: 8,
      expected_merged: 8,
      counts: { merged: 8 },
      packages: [],
      qa_final: { ...qaFailedWithFindings, stale: false },
    },
  });
  assert.ok(htmlQaRunningFailedDefense.includes("总工程进度 · 终检未通过（待打回返工）"), htmlQaRunningFailedDefense);
  assert.ok(!htmlQaRunningFailedDefense.includes("终检正在运行中"), "未运行且存在未过期失败终检时绝不可误报 终检正在运行中");
  assert.ok(htmlQaRunningFailedDefense.includes('data-total-reject-panel="1"'), "必须展示 reject_total 打回返工面板");
  assert.ok(htmlQaRunningFailedDefense.includes('value="TG-M01, TG-INTEG-RUNTIME"'), "应预填涉事执行组");

  // 6l. Item 27 F2 回归：Studio attention-modal 首屏弹窗在 QA_FAILED 时同步展示 l2_findings 摘要与涉事组
  studioUi.setStudioStatusForTest({
    links: [
      {
        project_id: "proj-qa-attn",
        project_name: "首屏弹窗终检项目",
        l2_state: "QA_FAILED",
        l3_state: "COLLECTING",
      },
    ],
  });
  studioUi.setActiveProject("proj-qa-attn", { broadcast: false, persist: false });
  studioUi.setLiveStatusForTest({
    project_id: "proj-qa-attn",
    busy: false,
    active_autoruns: [],
    total_groups: 8,
    merged_groups: 8,
    executing: [],
    pending_reviews: [],
    waiting_dispositions: [],
    rejected_packages: [],
    ai_errors: [],
    integration: {
      state: "COLLECTING",
      qa_final: qaFailedWithFindings,
    },
  });
  const attnBundle = studioUi.buildAttentionBundle();
  const qaAttnItem = attnBundle.items.find((it) => it.kind === "qa_failed");
  assert.ok(qaAttnItem, "QA_FAILED 应产出 qa_failed 待处理项");
  assert.equal(qaAttnItem.data.l2_findings.length, 2);
  assert.deepEqual(Array.from(qaAttnItem.data.suggested_reject_groups), ["TG-M01", "TG-INTEG-RUNTIME"]);
  await studioUi.handleStudioLiveAction("open-modal", "", "");
  const attnModalEl = studioDoc.getElementById("studio-attention-modal");
  assert.ok(attnModalEl && !attnModalEl.classList.contains("hidden"), "首屏 attention-modal 应打开");
  assert.ok(attnModalEl.innerHTML.includes("独立总 QA 审出问题（共 2 条）"), attnModalEl.innerHTML);
  assert.ok(attnModalEl.innerHTML.includes("点击主按钮未推进核心压力阀状态机"), attnModalEl.innerHTML);
  assert.ok(attnModalEl.innerHTML.includes("TG-M01") && attnModalEl.innerHTML.includes("TG-INTEG-RUNTIME"), attnModalEl.innerHTML);
  assert.ok(attnModalEl.innerHTML.includes('data-attn-act="goto-exec-total"'), attnModalEl.innerHTML);

  // 6m. Item 28 轨道 F 回归：REWORK + rework_authorization_required / mutable=false 展示一键同步按钮 + reject_total 自动联动 + 版本号 >= 7.6.17
  const reworkBlockedSnap = {
    remote_role: "execution",
    busy: false,
    groups: {
      "TG-M01": {
        group_id: "TG-M01",
        mutable: false,
        authorization_blocker: "rework_authorization_required",
        items: { "SYS-001": { task_id: "SYS-001", state: "QUEUED" } },
      },
      "TG-INTEG-RUNTIME": {
        group_id: "TG-INTEG-RUNTIME",
        mutable: false,
        items: { "INTEG-RUNTIME": { task_id: "INTEG-RUNTIME", state: "QUEUED" } },
      },
    },
    integration: {
      state: "REWORK",
      expected_total: 8,
      expected_merged: 6,
      counts: { merged: 6 },
      packages: [],
    },
  };
  const reworkAuthState = exec.collectReworkAuthBlockedGroups(reworkBlockedSnap);
  assert.equal(reworkAuthState.needsSync, true);
  assert.deepEqual(Array.from(reworkAuthState.blockedGroupIds), ["TG-M01", "TG-INTEG-RUNTIME"]);
  const htmlReworkSync = exec.renderTotalIntegration(reworkBlockedSnap);
  assert.ok(htmlReworkSync.includes('data-rework-auth-sync="1"'), htmlReworkSync);
  assert.ok(htmlReworkSync.includes('data-total-action="sync_l2_rework"'), htmlReworkSync);
  assert.ok(htmlReworkSync.includes("同步编排层并重派返工授权"), htmlReworkSync);
  assert.ok(htmlReworkSync.includes("TG-M01") && htmlReworkSync.includes("TG-INTEG-RUNTIME"), htmlReworkSync);

  // 代理模式下 syncOrchestratorExecutionForRework 自动 POST /orchestrator/api/projects/<pid>/execution/sync
  const syncCalls = [];
  const syncOkRes = await exec.syncOrchestratorExecutionForRework("proj-rework-demo", {
    inStudio: true,
    fetchImpl: async (url, init) => {
      syncCalls.push({ url, method: init?.method });
      return {
        ok: true,
        status: 200,
        json: async () => ({ dispatched_groups: ["TG-M01", "TG-INTEG-RUNTIME"], errors: [] }),
      };
    },
  });
  assert.equal(syncOkRes.ok, true);
  assert.deepEqual(Array.from(syncOkRes.dispatched_groups), ["TG-M01", "TG-INTEG-RUNTIME"]);
  assert.equal(syncCalls.length, 1);
  assert.equal(syncCalls[0].url, "/orchestrator/api/projects/proj-rework-demo/execution/sync");
  assert.equal(syncCalls[0].method, "POST");

  // 独立无代理模式安全降级不抛异常、不发网络请求
  let standaloneCalled = false;
  const syncSkipRes = await exec.syncOrchestratorExecutionForRework("proj-rework-demo", {
    inStudio: false,
    fetchImpl: async () => {
      standaloneCalled = true;
      throw new Error("should not call fetch in standalone mode");
    },
  });
  assert.equal(syncSkipRes.ok, false);
  assert.equal(syncSkipRes.skipped, true);
  assert.equal(standaloneCalled, false);

  // 核实 frontend/index.html execution.js?v= >= 7.6.19
  const execIndexHtml = fs.readFileSync(path.join(REPO_ROOT, "frontend", "index.html"), "utf8");
  const execVerMatch = execIndexHtml.match(/execution\.js\?v=(\d+)\.(\d+)\.(\d+)/);
  assert.ok(execVerMatch, "frontend/index.html must load versioned execution.js");
  const execVer = [Number(execVerMatch[1]), Number(execVerMatch[2]), Number(execVerMatch[3])];
  assert.ok(
    execVer[0] > 7 || (execVer[0] === 7 && (execVer[1] > 6 || (execVer[1] === 6 && execVer[2] >= 19))),
    `execution.js cache version must be >= 7.6.19, got ${execVer.join(".")}`
  );

  // 6o. Item 30 轨道 F 回归：异步 run_qa_final 从运行中进入终态（succeeded + qa_final.passed=false + 4 条 findings）后，
  //     残留「终检运行中 (445s) · 正在汇总终检报告与发布门结论」必须彻底清除，同时正常展示报错、4 条明细与预填 reject_total 面板
  const runningQaSnap = {
    remote_role: "execution",
    busy: true,
    active_autoruns: [
      {
        action: "run_qa_final",
        group_id: "__total__",
        label: "正在运行终检（QA-FINAL）",
        stage: "finalize",
        stage_label: "正在汇总终检报告与发布门结论",
      },
    ],
    groups: { "TG-M01": { items: {} }, "TG-M03": { items: {} }, "TG-INTEG-RUNTIME": { items: {} } },
    integration: {
      state: "QA_FINAL_RUNNING",
      expected_total: 8,
      expected_merged: 8,
      counts: { merged: 8 },
      packages: [],
      qa_final: null,
    },
  };
  const runningStatusText = exec.resolveExecutionStatusText({
    isBusy: true,
    activeBusyAction: { action: "run_qa_final", label: "正在运行终检（QA-FINAL）：正在汇总终检报告与发布门结论" },
    noticeText: "终检运行中（445s） · 正在汇总终检报告与发布门结论",
    snap: runningQaSnap,
    localQaFinalInFlight: true,
  });
  assert.ok(runningStatusText.includes("正在汇总终检报告与发布门结论"), runningStatusText);
  const runningCardHtml = exec.renderTotalIntegration(runningQaSnap);
  assert.ok(runningCardHtml.includes("终检正在运行中：正在汇总终检报告与发布门结论"), runningCardHtml);

  const fourFindings = [
    { ac_id: "SYS-001-AC1", category: "gameplay", severity: "CRITICAL", path: "game/src/main.js", detail: "问题 1：泄压按钮无响应", suggested_fix: "绑定点击事件", group_id: "TG-INTEG-RUNTIME" },
    { ac_id: "SYS-002-AC1", category: "gameplay", severity: "MAJOR", path: "game/src/systems/valve.js", detail: "问题 2：爆表阈值未触发失败", suggested_fix: "补齐 lost 转移", group_id: "TG-M01" },
    { ac_id: "ART-001-AC2", category: "visual", severity: "MAJOR", path: "game/assets/gauge.svg", detail: "问题 3：表盘刻度缺失", suggested_fix: "补全刻度路径", group_id: "TG-M03" },
    { ac_id: "AUD-001-AC1", category: "audio", severity: "MINOR", path: "game/assets/alarm.wav", detail: "问题 4：警报音效静音", suggested_fix: "接入音频播放", group_id: "TG-M03" },
  ];
  const terminalFailedSnap = {
    remote_role: "execution",
    busy: false,
    active_autoruns: [],
    last_event_seq: 99,
    groups: { "TG-M01": { items: {} }, "TG-M03": { items: {} }, "TG-INTEG-RUNTIME": { items: {} } },
    integration: {
      state: "COLLECTING",
      expected_total: 8,
      expected_merged: 8,
      counts: { merged: 8 },
      packages: [],
      qa_final: {
        passed: false,
        stale: false,
        verdict: "REJECT",
        verification_mode: "real",
        release_eligible: false,
        reviewer_model: "glm-5.4",
        l2_decision: "FAIL",
        blocking_reasons: ["l2_qa_not_passed"],
        suggested_reject_groups: ["TG-M01", "TG-M03", "TG-INTEG-RUNTIME"],
        l2_findings: fourFindings,
      },
    },
  };
  const terminalOutcome = exec.resolveAsyncQaFinalOutcome(
    {
      status: "succeeded",
      result: {
        ...terminalFailedSnap,
        integration_action: { status: "FAILED", qa_final: terminalFailedSnap.integration.qa_final },
      },
    },
    terminalFailedSnap
  );
  assert.equal(terminalOutcome.ok, false);
  assert.ok(terminalOutcome.error.includes("运行终检未通过（审出 4 条问题）：l2_qa_not_passed"), terminalOutcome.error);
  assert.equal(terminalOutcome.notice, "");

  // 纵深兜底：即使旧 notice 残留「终检运行中（445s） · 正在汇总终检报告与发布门结论」，终态下状态栏也必须彻底清空
  assert.equal(exec.isQaFinalActivelyRunning(terminalFailedSnap, false), false);
  const terminalStatusText = exec.resolveExecutionStatusText({
    isBusy: false,
    activeBusyAction: null,
    noticeText: "终检运行中（445s） · 正在汇总终检报告与发布门结论",
    snap: terminalFailedSnap,
    localQaFinalInFlight: false,
  });
  assert.equal(terminalStatusText, "", `终态下绝不可残留终检运行中灰字，实际：${terminalStatusText}`);
  assert.ok(!terminalStatusText.includes("终检运行中"), terminalStatusText);

  const terminalCardHtml = exec.renderTotalIntegration(terminalFailedSnap);
  assert.ok(!terminalCardHtml.includes("终检运行中"), terminalCardHtml);
  assert.ok(!terminalCardHtml.includes("终检正在运行中"), terminalCardHtml);
  assert.ok(terminalCardHtml.includes("独立总 QA 审出问题明细（4 条）"), terminalCardHtml);
  assert.ok(terminalCardHtml.includes("问题 1：泄压按钮无响应") && terminalCardHtml.includes("问题 4：警报音效静音"), terminalCardHtml);
  assert.ok(terminalCardHtml.includes('data-total-reject-panel="1"'), terminalCardHtml);
  assert.ok(terminalCardHtml.includes('value="TG-M01, TG-M03, TG-INTEG-RUNTIME"'), terminalCardHtml);

  // 6n. Item 29 轨道 F 回归：syncOrchestratorExecutionForRework 严禁把未派发的 rework_groups 当假成功；
  //     真实派发 + 上游等待混合场景只报真正派发组并附等待原因；COLLECTING + stale 终检报告不渲染 reject_total 表单
  const syncBlockedRes = await exec.syncOrchestratorExecutionForRework("proj-rework-blocked", {
    inStudio: true,
    fetchImpl: async () => ({
      ok: true,
      status: 200,
      json: async () => ({
        rework_groups: ["TG-INTEG-RUNTIME"],
        rework_redispatched: {
          "TG-INTEG-RUNTIME": {
            dispatched_groups: [],
            dispatch_blockers: {
              "TG-INTEG-RUNTIME": {
                stage: "readiness",
                reason: "dependencies_not_active",
                missing_active_groups: ["TG-M03"],
              },
            },
            dispatch_errors: [],
          },
        },
        errors: [],
      }),
    }),
  });
  assert.equal(syncBlockedRes.ok, true);
  assert.deepEqual(Array.from(syncBlockedRes.dispatched_groups), [], "未实际派发的 rework_groups 绝不可计入 dispatched_groups");
  assert.equal(syncBlockedRes.blocked_entries.length, 1);
  assert.equal(syncBlockedRes.feedback_level, "warn", "全部阻断等待时必须为 warn 提示");
  assert.ok(
    !syncBlockedRes.feedback_text.includes("现在可直接开始制作"),
    `阻断等待时严禁报假喜报：${syncBlockedRes.feedback_text}`
  );
  assert.ok(
    syncBlockedRes.feedback_text.includes("TG-INTEG-RUNTIME") && syncBlockedRes.feedback_text.includes("TG-M03"),
    `应清晰告知等待上游组完成：${syncBlockedRes.feedback_text}`
  );

  const syncPartialRes = await exec.syncOrchestratorExecutionForRework("proj-rework-partial", {
    inStudio: true,
    fetchImpl: async () => ({
      ok: true,
      status: 200,
      json: async () => ({
        rework_groups: ["TG-M03", "TG-INTEG-RUNTIME"],
        rework_redispatched: {
          "TG-M03": {
            dispatched_groups: ["TG-M03"],
            dispatch_blockers: {},
            dispatch_errors: [],
          },
          "TG-INTEG-RUNTIME": {
            dispatched_groups: [],
            dispatch_blockers: {
              "TG-INTEG-RUNTIME": {
                stage: "readiness",
                reason: "dependencies_not_active",
                missing_active_groups: ["TG-M03"],
              },
            },
            dispatch_errors: [],
          },
        },
        errors: [],
      }),
    }),
  });
  assert.deepEqual(Array.from(syncPartialRes.dispatched_groups), ["TG-M03"], "只应报告真正派发的 TG-M03");
  assert.equal(syncPartialRes.feedback_level, "ok");
  assert.ok(syncPartialRes.feedback_text.includes("成功重派授权（TG-M03）"), syncPartialRes.feedback_text);
  assert.ok(syncPartialRes.feedback_text.includes("TG-INTEG-RUNTIME 将在当前上游组合流后自动解锁"), syncPartialRes.feedback_text);

  // COLLECTING + qa.passed === false + qa.stale === true -> 不渲染过期报告的 reject_total 表单
  const htmlCollectingStaleQa = exec.renderTotalIntegration({
    remote_role: "execution",
    busy: false,
    active_autoruns: [],
    groups: { "TG-M01": { items: {} }, "TG-INTEG-RUNTIME": { items: {} } },
    integration: {
      state: "COLLECTING",
      rework_generation: 2,
      expected_total: 8,
      expected_merged: 7,
      counts: { merged: 7, dirty: 1 },
      packages: [],
      qa_final: { ...qaFailedWithFindings, stale: true, rework_generation: 1, current_rework_generation: 2 },
    },
  });
  assert.ok(
    !htmlCollectingStaleQa.includes('data-total-reject-panel="1"'),
    `COLLECTING 下已过期（stale=true）的终检报告绝不可再次渲染 reject_total 表单：${htmlCollectingStaleQa}`
  );
  assert.ok(
    !htmlCollectingStaleQa.includes('data-exec-action="reject_total"'),
    "过期报告不得诱导二次点击 reject_total"
  );
  assert.ok(
    htmlCollectingStaleQa.includes("上一返工代次的过期终检记录") && htmlCollectingStaleQa.includes('data-qa-stale-rework-note="1"'),
    htmlCollectingStaleQa
  );
}

console.log("customer_disposition_frontend_ok");
