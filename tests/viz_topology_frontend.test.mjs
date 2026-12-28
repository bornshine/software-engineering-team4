import assert from "node:assert/strict";
import fs from "node:fs";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
global.window = { location: { pathname: "/" }, parent: null, addEventListener() {} };
global.window.parent = global.window;
const app = require("../frontend/app.js");

const payloadPath = process.argv[2];
const payload = payloadPath ? JSON.parse(fs.readFileSync(payloadPath, "utf8")) : null;
if (!payload) {
  console.warn(
    "[viz_topology_frontend] 未提供载荷文件路径，仅执行载荷无关断言；完整拓扑断言由 tests/test_viz_topology.py 生成载荷后运行。"
  );
}

if (payload) {
// ---- xiyou-nverguo: fallback derivation (old server without /topology) ----
const x = app.deriveTopology(payload.xiyou.session, payload.xiyou.overview, null);
assert.equal(x.summary.group_count, 4);
assert.equal(x.summary.production_group_count, 2);
assert.equal(x.summary.integration_count, 3);
assert.equal(x.summary.qa_count, 1);
assert.equal(x.summary.task_count, 13);
assert.equal(x.summary.landing_count, 2);
assert.equal(x.summary.edge_count, 11);
assert.equal(x.groups[0].group_id, "TG-BOOTSTRAP-TECH");
assert.deepEqual(x.groupMap["TG-GDD-M01"].depends_on, ["TG-BOOTSTRAP-TECH"]);
assert.deepEqual(x.groupMap["TG-GDD-M02"].depends_on, ["TG-BOOTSTRAP-TECH"]);
const nar1 = x.groupMap["TG-GDD-M01"].tasks.find((t) => t.task_id === "NAR-001");
assert.equal(nar1.landing, true);
assert.equal(nar1.landing_item_id, "SYS-LND-NAR-001");
assert.ok(x.edges.some((e) => e.from === "TG-GDD-M01" && e.to === "INTEG-GDD-M01" && e.kind === "merge"));
assert.ok(x.edges.some((e) => e.from === "INTEG-GDD-M01" && e.to === "QA-FINAL" && e.kind === "qa"));
assert.deepEqual(x.criticalPath.nodes, [
  "TG-BOOTSTRAP-TECH",
  "TG-GDD-M01",
  "INTEG-RUNTIME",
  "QA-FINAL",
]);
const xHtml = app.buildTopologyHtml(x, { selectedTaskId: "TECH-001", selectedGroupId: null, edgeMode: "all" });
for (const needle of [
  "TG-GDD-M01",
  "TG-GDD-M02",
  "INTEG-GDD-M01",
  "INTEG-GDD-M02",
  "QA-FINAL",
  "SYS-LND-NAR-001",
  "模块组并行生产",
  "模块联调合流",
  "基础工程",
  "检查点链",
  "组间依赖",
  "合流与终验",
]) {
  assert.ok(xHtml.includes(needle), `xiyou topology HTML missing ${needle}`);
}
assert.ok(xHtml.includes('data-topo-chain="checkpoint"'));
assert.ok(xHtml.includes('data-topo-chain="intergroup"'));
assert.ok(xHtml.includes('data-topo-chain="merge"'));
assert.ok(xHtml.includes("TG-GDD-M01-M1"));
assert.ok(xHtml.includes("TG-GDD-M02-M1"));
assert.ok(xHtml.includes("TG-BOOTSTRAP-TECH-M0"));

// ---- synthetic cross-module task dependency lifted to group-level edge ----
const s2 = JSON.parse(JSON.stringify(payload.xiyou.session));
s2.tasks["SYS-002"].depends_on = ["TECH-001", "SYS-001"];
const x2 = app.deriveTopology(s2, payload.xiyou.overview, null);
assert.ok(x2.groupMap["TG-GDD-M02"].depends_on.includes("TG-GDD-M01"));
assert.ok(x2.edges.some((e) => e.from === "TG-GDD-M01" && e.to === "TG-GDD-M02" && e.kind === "dependency"));
assert.equal(x2.summary.inter_group_dependency_count, 3);
assert.ok(!x2.summary.parallel_group_ids.includes("TG-GDD-M02"));
const x2Html = app.buildTopologyHtml(x2, { selectedTaskId: null, selectedGroupId: null, edgeMode: "all" });
assert.ok(x2Html.includes("模块组间前置依赖"));

// ---- empty / missing data ----
const empty = app.deriveTopology(null, null, null);
assert.equal(empty.groups.length, 0);
assert.ok(app.buildTopologyHtml(empty, {}).includes("暂无"));

// ---- proj-cc59fe: full data with backend /topology enrichment ----
if (payload.proj) {
  const m = app.deriveTopology(payload.proj.session, payload.proj.overview, payload.proj.topo);
  assert.equal(m.summary.group_count, 10);
  assert.equal(m.summary.production_group_count, 8);
  assert.equal(m.summary.module_count, 8);
  assert.equal(m.summary.integration_count, 9);
  assert.equal(m.summary.qa_count, 1);
  assert.equal(m.summary.task_count, 74);
  assert.equal(m.summary.landing_count, 10);
  assert.equal(m.summary.checkpoint_count, 10);
  assert.equal(m.summary.edge_count, 41);
  assert.equal(m.summary.inter_group_dependency_count, 8);
  assert.equal(m.summary.parallel_module_count, 8);
  assert.equal(m.summary.integration_rule_count, 28);
  assert.equal(m.summary.cross_module_interaction_count, 28);
  assert.equal(m.groupMap["TG-INTEG-RUNTIME"].group_kind, "integration");
  assert.deepEqual(m.groupMap["TG-INTEG-RUNTIME"].depends_on, [
    "TG-GDD-M01",
    "TG-GDD-M02",
    "TG-GDD-M03",
    "TG-GDD-M04",
    "TG-GDD-M05",
    "TG-GDD-M06",
    "TG-GDD-M07",
    "TG-GDD-M08",
  ]);
  assert.equal(m.groupMap["TG-GDD-M01"].module_title, "物证碎片与旁证锚点");
  assert.equal(m.groupMap["TG-GDD-M01"].checkpoint, "TG-GDD-M01-M1");
  assert.equal(m.groupMap["TG-GDD-M01"].tasks.length, 11);
  assert.equal(m.groupMap["TG-GDD-M01"].landing_count, 2);
  assert.ok(m.groupMap["TG-GDD-M01"].lineage.scenes.includes("SCN-001"));
  assert.ok(m.groupMap["TG-GDD-M01"].lineage.requirement_count === 11);
  assert.deepEqual(m.criticalPath.nodes, [
    "TG-BOOTSTRAP-TECH",
    "TG-GDD-M03",
    "INTEG-GDD-M03",
    "QA-FINAL",
  ]);
  assert.ok(m.edges.find((e) => e.from === "TG-GDD-M03" && e.to === "INTEG-GDD-M03").critical);
  assert.ok(!m.edges.find((e) => e.from === "TG-BOOTSTRAP-TECH" && e.to === "TG-GDD-M01").critical);
  const html = app.buildTopologyHtml(m, {
    selectedTaskId: "SYS-003",
    selectedGroupId: "TG-GDD-M03",
    edgeMode: "critical",
  });
  for (const needle of [
    "TG-BOOTSTRAP-TECH",
    "TG-GDD-M01",
    "TG-GDD-M08",
    "INTEG-GDD-M01",
    "INTEG-GDD-M08",
    "QA-FINAL",
    "SYS-LND-REQ-NAR-SCN001-001",
    "跨模块系统交互约定",
    "SCN-001",
    "is-selected",
    "is-critical",
    "SYS-LND",
    "检查点链",
    "组间依赖",
    "合流与终验",
    "基础工程检查点生效后一次性解锁",
  ]) {
    assert.ok(html.includes(needle), `proj topology HTML missing ${needle}`);
  }
  // 8 个模块组检查点 + 8 条合流行 + QA 行都在脉络条里可见。
  for (let i = 1; i <= 8; i += 1) {
    assert.ok(html.includes(`TG-GDD-M0${i}-M1`), `missing checkpoint TG-GDD-M0${i}-M1`);
    assert.ok(html.includes(`data-merge-row="INTEG-GDD-M0${i}"`), `missing merge row INTEG-GDD-M0${i}`);
  }
  assert.ok(html.includes('data-merge-row="QA-FINAL"'));
  assert.equal((html.match(/class="topo-lineage"/g) || []).length, 8);
  // bootstrap 1 + production groups 8 + integrations 9 (INTEG-GDD-M01..08 + INTEG-RUNTIME) + QA 1
  assert.equal((html.match(/data-topo-node=/g) || []).length, 1 + 8 + 9 + 1);
  // resolve focus: selectedGroupId wins over selectedTaskId
  assert.equal(app.resolveTopologyFocusNode(m, "SYS-003", "TG-GDD-M05"), "TG-GDD-M05");
  assert.equal(app.resolveTopologyFocusNode(m, "INTEG-GDD-M01", null), "INTEG-GDD-M01");
  assert.equal(app.resolveTopologyFocusNode(m, "QA-FINAL", null), "QA-FINAL");
  assert.equal(app.resolveTopologyFocusNode(m, "SYS-001", null), "TG-GDD-M01");
}
}

// ---- shared four-stage / role definitions preserved for swimlane view ----
assert.equal(app.STAGES.length, 4);
assert.equal(app.ROLES.length, 6);
assert.deepEqual(
  app.STAGES.map((s) => s.id),
  ["DEV_STAGE_1", "DEV_STAGE_2", "DEV_STAGE_3", "DEV_STAGE_4"]
);

// ---- supervisor P1-9: 三层模式标识 + QA-FINAL 验收摘要 + RELEASED 语义 ----
assert.equal(typeof app.buildModeSummary, "function");
assert.equal(typeof app.summarizeQaReport, "function");
assert.equal(typeof app.projectStateLabel, "function");

const mixedMode = app.buildModeSummary({
  mode: "mixed",
  deliberation_mock: false,
  orchestrator_mock: true,
  execution_mock: false,
});
assert.equal(mixedMode.overall, "mixed");
const mixedLabel = app.modeSummaryLabel(mixedMode);
assert.ok(mixedLabel.includes("L1 实时"), mixedLabel);
assert.ok(mixedLabel.includes("L2 仿真"), mixedLabel);
assert.ok(mixedLabel.includes("L3 实时"), mixedLabel);
// 未知层不得伪装成「实时」
const unknownMode = app.buildModeSummary({ orchestrator_mock: null });
assert.ok(app.modeSummaryLabel(unknownMode).includes("L2 未知"));
assert.ok(app.modeSummaryTip(unknownMode).includes("L3 执行产出：未知"));

// 旧版报告缺 verification_mode / build_smoke 时不崩溃，并降级为不可发布
const legacy = app.summarizeQaReport({ qa_final_report: { passed: true } });
assert.ok(legacy);
assert.equal(legacy.verificationMode, "unknown");
assert.equal(legacy.isReal, false);
assert.ok(legacy.blockingReasons.some((x) => x.startsWith("verification_mode=")));
assert.ok(legacy.degradeNote.includes("verification_mode"));
assert.equal(app.summarizeQaReport(null), null);
assert.equal(app.summarizeQaReport({}), null);

// 真实报告：字段齐全 -> 真实可发布
const realReport = {
  qa_final_report: {
    schema_version: "qa_final_report/v2",
    project_id: "p",
    spec_version: "v1.0.0",
    passed: true,
    verification_mode: "real",
    release_eligible: true,
    blocking_reasons: [],
    build_smoke: { result: "PASS", evidence: {} },
    l2_report: { decision: "PASS", reviewer_model: "gpt-x", reviewed_files: ["a", "b"], changed_files: ["a"] },
    build_smoke_log_path: "evidence/logs/build.log",
    verified_at: "2026-01-01T00:00:00Z",
    head_commit: "abcdef0123456789",
  },
};
const realSummary = app.summarizeQaReport(realReport);
assert.equal(realSummary.isReal, true);
assert.equal(realSummary.reviewedFiles, 2);
assert.equal(realSummary.changedFiles, 1);
assert.equal(realSummary.blockingReasons.length, 0);
const realHtml = app.qaSummaryHtml(realSummary);
assert.ok(realHtml.includes("真实验收"));
assert.ok(realHtml.includes("无阻塞项"));
assert.ok(realHtml.includes("abcdef012345"));
assert.ok(!realHtml.includes("非真实验收"));

// 仿真报告：摘要必须显式警示 + 列出阻塞原因
const mockSummary = app.summarizeQaReport({
  qa_final_report: {
    passed: true,
    verification_mode: "mock",
    build_smoke: { result: "NOT_RUN", evidence: { reason: "mock_mode_skipped_real_build_smoke" } },
    l2_report: { decision: "PASS", reviewer_model: "mock-heterogeneous-qa", reviewed_files: [] },
  },
});
assert.equal(mockSummary.isReal, false);
assert.ok(mockSummary.blockingReasons.some((x) => x.includes("verification_mode=mock")));
assert.ok(mockSummary.blockingReasons.some((x) => x.includes("build_smoke=NOT_RUN")));
const mockHtml = app.qaSummaryHtml(mockSummary);
assert.ok(mockHtml.includes("非真实验收"));
assert.ok(mockHtml.includes("mock-heterogeneous-qa"));
assert.ok(mockHtml.includes('data-qa-verification="mock"'));

// RELEASED 状态文案区分真实发布 / 未经验收的完成
assert.equal(app.projectStateLabel("RELEASED", realSummary), "已发布");
assert.equal(app.projectStateLabel("RELEASED", mockSummary), "已完成（未经真实验收）");
assert.equal(app.projectStateLabel("RELEASED", null), "已完成（验收记录缺失）");
assert.equal(app.projectStateLabel("RUNNING", mockSummary), "制作中");

console.log(payload ? "viz_topology_frontend_ok" : "viz_topology_frontend_ok (payload-independent checks only)");
