/**
 * Item 38 Batch B 前端回归：03 页总验收打回表单去腰斩（P0-2D）+ 过期草稿自动重置（P1-1E）。
 *
 * 验证：
 *  1. 存在 6 条 l2_findings 时，buildSuggestedRejectReason(qa) 完整保留全部 6 条（不再停在 3 条），
 *     且 8 条/单条 220 字/总长 1950 字上限对齐后端 2000 字符契约；
 *  2. 渲染出的总验收打回表单中打回原因控件为 <textarea ... maxlength="2000" rows="3">，
 *     不再是 maxlength="500" 的单行 <input>，且 data-review-field="total:reject_reason" 与草稿事件绑定保持一致；
 *  3. 当 qa.head_commit / qa.verified_at / qa.rework_generation / qa.verdict 变化进入新一轮 QA-FINAL 时，
 *     旧草稿 total:rejected_group_ids / total:rejected_task_ids / total:reject_reason 自动失效并采用新一轮
 *     suggested_reject_groups 与新打回原因，同轮重渲染则保留用户编辑草稿，切换项目同步重置签名。
 *
 * 运行：node tests/test_item38_batch_b_reject_form_ui.mjs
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

function makeElement(tag = "div", registry = null) {
  const listeners = new Map();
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
    _listeners: listeners,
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
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    removeEventListener(type, fn) {
      const arr = listeners.get(type);
      if (!arr) return;
      const idx = arr.indexOf(fn);
      if (idx >= 0) arr.splice(idx, 1);
    },
    dispatchEvent(type, event) {
      for (const fn of listeners.get(type) || []) fn(event);
    },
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

function loadExecutionHarness() {
  const registry = new Map();
  const indexHtml = fs.readFileSync(path.join(REPO_ROOT, "frontend", "index.html"), "utf8");
  for (const m of indexHtml.matchAll(/\bid="([^"]+)"/g)) {
    const id = m[1];
    if (!registry.has(id)) {
      const el = makeElement("div", registry);
      el.id = id;
    }
  }
  const document = {
    _registry: registry,
    getElementById: (id) => registry.get(id) || null,
    querySelector: () => null,
    querySelectorAll: () => [],
    createElement: (tag) => makeElement(tag, registry),
    addEventListener() {},
    removeEventListener() {},
    hidden: false,
    body: makeElement("body", registry),
  };
  const sandbox = {
    document,
    window: {
      location: { pathname: "/execution/", origin: "http://127.0.0.1:8081", search: "", hash: "" },
      addEventListener() {},
      parent: null,
    },
    URLSearchParams: NodeURLSearchParams,
    URL,
    esc: (val) =>
      String(val ?? "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#39;"),
    apiGet: () => new Promise(() => {}),
    console,
    setTimeout: () => 0,
    clearTimeout: () => {},
    setInterval: () => 0,
    clearInterval: () => {},
  };
  sandbox.window.parent = sandbox.window;
  sandbox.globalThis = sandbox;
  const context = vm.createContext(sandbox);
  const code = fs.readFileSync(path.join(REPO_ROOT, "frontend", "execution.js"), "utf8");
  vm.runInContext(code, context, { filename: "frontend/execution.js" });
  return {
    exec: sandbox.__executionUiTruth__,
    executionBoard: vm.runInContext("executionBoard", context),
    board: registry.get("execution-board"),
  };
}

function makeFindings(count, { detailRepeat = 1, prefix = "问题" } = {}) {
  return Array.from({ length: count }, (_, idx) => {
    const n = idx + 1;
    const base = `${prefix}#${n}核心缺陷说明`;
    return {
      ac_id: `SYS-00${n}-AC1`,
      group_id: `TG-M0${n}`,
      path: `game/src/mod_${n}.js`,
      severity: "CRITICAL",
      detail: detailRepeat > 1 ? `${base}-${"X".repeat(detailRepeat)}` : base,
    };
  });
}

function makeRejectSnap({
  state = "COLLECTING",
  head_commit = "commit-round-1",
  verified_at = "2026-12-30T10:00:00Z",
  rework_generation = 0,
  verdict = "REJECT",
  suggested_reject_groups = ["TG-M01", "TG-M02"],
  l2_findings = makeFindings(6),
} = {}) {
  return {
    remote_role: "execution",
    busy: false,
    active_autoruns: [],
    groups: {
      "TG-M01": { items: {} },
      "TG-M02": { items: {} },
      "TG-M03": { items: {} },
      "TG-M04": { items: {} },
      "TG-M05": { items: {} },
      "TG-M06": { items: {} },
    },
    integration: {
      state,
      expected_total: 6,
      expected_merged: 6,
      counts: { merged: 6 },
      packages: [],
      qa_final: {
        passed: false,
        verdict,
        stale: false,
        head_commit,
        verified_at,
        rework_generation,
        verification_mode: "real",
        release_eligible: false,
        suggested_reject_groups,
        l2_findings,
      },
    },
  };
}

const { exec, executionBoard, board } = loadExecutionHarness();
assert.ok(exec, "__executionUiTruth__ 必须暴露");

// =========================================================================
// 1. P0-2D: buildSuggestedRejectReason 覆盖前 8 条、单条 220 字、总长 <= 1950
// =========================================================================
{
  const sixFindings = makeFindings(6);
  const reason6 = exec.buildSuggestedRejectReason({ l2_findings: sixFindings });
  assert.ok(reason6.includes("共 6 项问题"), `应标明共 6 项问题: ${reason6}`);
  for (let i = 1; i <= 6; i++) {
    assert.ok(reason6.includes(`${i}) [TG-M0${i}/game/src/mod_${i}.js] 问题#${i}核心缺陷说明`), `第 ${i} 条问题不得被腰斩: ${reason6}`);
  }
  assert.ok(reason6.length <= 1950, `6 条问题总长应 <= 1950，实际 ${reason6.length}`);

  // 10 条问题：保留前 8 条，不带第 9/10 条
  const tenFindings = makeFindings(10);
  const reason10 = exec.buildSuggestedRejectReason({ l2_findings: tenFindings });
  assert.ok(reason10.includes("共 10 项问题"), reason10);
  for (let i = 1; i <= 8; i++) {
    assert.ok(reason10.includes(`${i}) [TG-M0${i}/game/src/mod_${i}.js]`), `前 8 条中第 ${i} 条应保留: ${reason10}`);
  }
  assert.ok(!reason10.includes("9) ["), "超出前 8 条的第 9 条不应拼入");
  assert.ok(reason10.length <= 1950, `10 条问题总长应 <= 1950，实际 ${reason10.length}`);

  // 单条 220 字裁剪 & 8 条超长总长 <= 1950
  const longDetail = "A".repeat(215) + "TAIL1" + "OVERFLOW_SHOULD_NOT_APPEAR";
  const singleLongReason = exec.buildSuggestedRejectReason({
    l2_findings: [{ group_id: "TG-M01", path: "game/src/a.js", detail: longDetail }],
  });
  assert.ok(singleLongReason.includes("A".repeat(215) + "TAIL1"), "单条应完整保留前 220 字");
  assert.ok(!singleLongReason.includes("OVERFLOW_SHOULD_NOT_APPEAR"), "单条超过 220 字应被截断");

  const eightMaxFindings = makeFindings(8, { detailRepeat: 260 });
  const reason8Long = exec.buildSuggestedRejectReason({ l2_findings: eightMaxFindings });
  assert.ok(reason8Long.length > 480, `超长 8 条问题不再在 480 字腰斩，实际长度 ${reason8Long.length}`);
  assert.ok(reason8Long.length <= 1950, `总长必须 <= 1950 以对齐后端 2000 字符上限，实际 ${reason8Long.length}`);

  // l2_summary 兜底同样取消 480 字腰斩，上限 1950
  const longSummary = "总检摘要".repeat(300); // 1200 字
  const summaryReason = exec.buildSuggestedRejectReason({ l2_summary: longSummary });
  assert.ok(summaryReason.length > 600 && summaryReason.length <= 1950, `l2_summary 长度应介于 600..1950，实际 ${summaryReason.length}`);
}

// =========================================================================
// 2. P0-2D: 打回原因控件渲染为 <textarea maxlength="2000" rows="3">
// =========================================================================
{
  exec.clearDraftsForTest();
  for (const state of ["COLLECTING", "QA_FINAL_RUNNING", "AWAITING_TOTAL_ACCEPTANCE"]) {
    const html = exec.renderTotalIntegration(makeRejectSnap({ state }));
    const textareaMatch = html.match(/<textarea\b[^>]*data-review-field="total:reject_reason"[^>]*>([\s\S]*?)<\/textarea>/);
    assert.ok(textareaMatch, `${state} 状态下打回原因必须渲染为 <textarea data-review-field="total:reject_reason">`);
    const tagHead = textareaMatch[0].slice(0, textareaMatch[0].indexOf(">") + 1);
    assert.ok(/\bmaxlength="2000"/.test(tagHead), `${state} 下 textarea 必须带 maxlength="2000": ${tagHead}`);
    assert.ok(/\brows="3"/.test(tagHead), `${state} 下 textarea 必须带 rows="3": ${tagHead}`);
    assert.ok(
      !/<input\b[^>]*data-review-field="total:reject_reason"/.test(html),
      `${state} 下不得再出现单行 <input data-review-field="total:reject_reason">`
    );
    const bodyText = textareaMatch[1];
    assert.ok(bodyText.includes("6) [TG-M06/game/src/mod_6.js]"), `${state} 下 textarea 应完整预填全部 6 条终检问题`);
  }

  // 验证 textarea 的 input 事件能正常写入 drafts（>500 字符且含换行）并在同轮重渲染保留
  const snapSame = makeRejectSnap({ head_commit: "commit-textarea-test", verified_at: "2026-12-30T10:10:00Z" });
  exec.renderTotalIntegration(snapSame);
  const customMultiline = `第一行修改意见\n${"细节说明".repeat(200)}`; // > 800 字符
  board.dispatchEvent("input", {
    target: {
      type: "textarea",
      dataset: { reviewField: "total:reject_reason" },
      value: customMultiline,
    },
  });
  const htmlAfterInput = exec.renderTotalIntegration(snapSame);
  assert.ok(htmlAfterInput.includes(customMultiline), "同轮 QA-FINAL 重渲染应保留用户在 textarea 输入的长文本草稿");
}

// =========================================================================
// 3. P1-1E: 新一轮 QA-FINAL 自动清除旧 total:* 草稿，同轮保留，切项目重置
// =========================================================================
{
  exec.clearDraftsForTest();
  const snapRound1 = makeRejectSnap({
    head_commit: "commit-r1",
    verified_at: "2026-12-30T10:00:00Z",
    rework_generation: 0,
    verdict: "REJECT",
    suggested_reject_groups: ["TG-M01"],
    l2_findings: makeFindings(2, { prefix: "一轮缺陷" }),
  });
  const htmlR1Init = exec.renderTotalIntegration(snapRound1);
  assert.ok(htmlR1Init.includes('value="TG-M01"'), "第 1 轮应预填 TG-M01");
  assert.ok(htmlR1Init.includes("一轮缺陷#1"), "第 1 轮应预填一轮缺陷");

  // 模拟用户在第 1 轮手动修改/清空表单草稿（包括把执行组改为旧值或空值，并填写打回人）
  board.dispatchEvent("input", {
    target: { type: "text", dataset: { reviewField: "total:rejected_group_ids" }, value: "TG-STALE-OLD" },
  });
  board.dispatchEvent("input", {
    target: { type: "text", dataset: { reviewField: "total:rejected_task_ids" }, value: "SYS-STALE-OLD" },
  });
  board.dispatchEvent("input", {
    target: { type: "textarea", dataset: { reviewField: "total:reject_reason" }, value: "上一轮取消提交的陈旧原因" },
  });
  board.dispatchEvent("input", {
    target: { type: "text", dataset: { reviewField: "total:rejected_by" }, value: "director_alice" },
  });

  // 同一轮 QA-FINAL（签名未变）重新渲染：草稿必须保留
  const htmlR1Again = exec.renderTotalIntegration(snapRound1);
  assert.ok(htmlR1Again.includes('value="TG-STALE-OLD"'), "同一轮 QA-FINAL 轮询重渲染必须保留用户草稿");
  assert.ok(htmlR1Again.includes("上一轮取消提交的陈旧原因"), "同一轮 QA-FINAL 轮询重渲染必须保留用户打回原因草稿");

  // Case A: head_commit 变化进入第 2 轮 QA-FINAL -> 自动清掉 3 个旧草稿键，预填新一轮
  const snapRound2 = makeRejectSnap({
    head_commit: "commit-r2",
    verified_at: "2026-12-30T10:00:00Z",
    rework_generation: 0,
    verdict: "REJECT",
    suggested_reject_groups: ["TG-M03", "TG-M04"],
    l2_findings: makeFindings(2, { prefix: "二轮缺陷" }),
  });
  const htmlR2 = exec.renderTotalIntegration(snapRound2);
  const stAfterR2 = exec.getTotalDraftStateForTest();
  assert.equal(stAfterR2.rejected_group_ids, undefined, "head_commit 变化后 total:rejected_group_ids 旧草稿应被自动清除");
  assert.equal(stAfterR2.rejected_task_ids, undefined, "head_commit 变化后 total:rejected_task_ids 旧草稿应被自动清除");
  assert.equal(stAfterR2.reject_reason, undefined, "head_commit 变化后 total:reject_reason 旧草稿应被自动清除");
  assert.equal(stAfterR2.rejected_by, "director_alice", "非终检轮次草稿 total:rejected_by 应保持不变");
  assert.ok(htmlR2.includes('value="TG-M03, TG-M04"'), `第 2 轮应自动预填新一轮 suggested_reject_groups: ${htmlR2}`);
  assert.ok(!htmlR2.includes("TG-STALE-OLD"), "第 2 轮绝不得残留第 1 轮旧组草稿");
  assert.ok(htmlR2.includes("二轮缺陷#1"), "第 2 轮应预填新一轮打回原因");
  assert.ok(!htmlR2.includes("上一轮取消提交的陈旧原因"), "第 2 轮绝不得残留第 1 轮旧原因草稿");

  // Case B: 同 head_commit 但 verified_at 变化（重跑终检）-> 同样清除旧草稿
  board.dispatchEvent("input", {
    target: { type: "text", dataset: { reviewField: "total:rejected_group_ids" }, value: "" },
  });
  board.dispatchEvent("input", {
    target: { type: "textarea", dataset: { reviewField: "total:reject_reason" }, value: "二轮旧草稿" },
  });
  const snapRound3 = makeRejectSnap({
    head_commit: "commit-r2",
    verified_at: "2026-12-30T11:30:00Z",
    rework_generation: 0,
    verdict: "REJECT",
    suggested_reject_groups: ["TG-M05"],
    l2_findings: makeFindings(2, { prefix: "三轮缺陷" }),
  });
  const htmlR3 = exec.renderTotalIntegration(snapRound3);
  assert.ok(htmlR3.includes('value="TG-M05"'), "verified_at 变化后即使用户曾清空旧草稿也应自动预填新一轮 TG-M05");
  assert.ok(htmlR3.includes("三轮缺陷#1"), "verified_at 变化后应预填新一轮原因");
  assert.ok(!htmlR3.includes("二轮旧草稿"), "verified_at 变化后旧原因草稿应被清除");

  // Case C: rework_generation / verdict 变化 -> 同样触发重置
  exec.setDraftForTest("total:rejected_group_ids", "TG-OLD-GEN");
  exec.setDraftForTest("total:reject_reason", "旧代次草稿");
  const htmlR4 = exec.renderTotalIntegration(
    makeRejectSnap({
      head_commit: "commit-r2",
      verified_at: "2026-12-30T11:30:00Z",
      rework_generation: 1,
      verdict: "REJECT",
      suggested_reject_groups: ["TG-M06"],
      l2_findings: makeFindings(1, { prefix: "四轮缺陷" }),
    })
  );
  assert.ok(htmlR4.includes('value="TG-M06"'), "rework_generation 变化应清除旧草稿并预填 TG-M06");
  assert.ok(!htmlR4.includes("TG-OLD-GEN"));

  exec.setDraftForTest("total:reject_reason", "NO_VERDICT 旧草稿");
  const changedByVerdict = exec.syncQaFinalDrafts({
    head_commit: "commit-r2",
    verified_at: "2026-12-30T11:30:00Z",
    rework_generation: 1,
    verdict: "NO_VERDICT",
  });
  assert.equal(changedByVerdict, true, "verdict 变化应触发草稿重置");
  assert.equal(exec.getTotalDraftStateForTest().reject_reason, undefined);

  // Case D: 切换项目时同步重置 lastQaFinalSig 与 drafts
  executionBoard.open("proj-alpha", "v1");
  exec.renderTotalIntegration(snapRound1);
  assert.ok(exec.getTotalDraftStateForTest().lastQaFinalSig.includes("commit-r1"));
  exec.setDraftForTest("total:reject_reason", "proj-alpha 草稿");
  executionBoard.sync("proj-beta", "v1");
  const afterSwitch = exec.getTotalDraftStateForTest();
  assert.equal(afterSwitch.lastQaFinalSig, "", "切换项目时必须同步重置 lastQaFinalSig");
  assert.equal(afterSwitch.reject_reason, undefined, "切换项目时必须清空 drafts");
}

// =========================================================================
// 4. 核实 frontend/index.html 缓存版本号已递增至 >= 7.6.21
// =========================================================================
{
  const indexHtml = fs.readFileSync(path.join(REPO_ROOT, "frontend", "index.html"), "utf8");
  const m = indexHtml.match(/execution\.js\?v=(\d+)\.(\d+)\.(\d+)/);
  assert.ok(m, "frontend/index.html 必须包含 execution.js?v=x.y.z");
  const ver = [Number(m[1]), Number(m[2]), Number(m[3])];
  assert.ok(
    ver[0] > 7 || (ver[0] === 7 && (ver[1] > 6 || (ver[1] === 6 && ver[2] >= 21))),
    `execution.js 缓存版本号应 >= 7.6.21，当前为 ${m[0]}`
  );
}

console.log("PASS test_item38_batch_b_reject_form_ui.mjs");
