/**
 * Frontend unit tests for the general data-driven Left-to-Right DAG engine (workflow-dag/v2)
 * + real-time role station board.
 * Verifies 4 completely distinct arbitrary topologies (zero fixed-column framework!):
 *   (a) Chain + cross-layer combine + post-merge derivation
 *   (b) Deep 7-layer arbitrary DAG (proves no 5-column ceiling)
 *   (c) Minimal 3-node project (no INTEG/XINTEG)
 *   (d) Multi-module cross-link DAG with live L3 station board overlay & click-delegation guard
 * Run: node tests/test_workflow_dag_frontend.mjs
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";

const require = createRequire(import.meta.url);
const __dirname = path.dirname(fileURLToPath(import.meta.url));

const WorkflowDag = require("../frontend/workflow_dag.js");
const REPO_ROOT = path.resolve(__dirname, "..");

function assertZeroCardOverlaps(layout, label) {
  const allRects = [...layout.nodeRects.values()];
  for (let i = 0; i < allRects.length; i++) {
    for (let j = i + 1; j < allRects.length; j++) {
      const a = allRects[i];
      const b = allRects[j];
      const overlaps = !(a.x + a.w <= b.x || b.x + b.w <= a.x || a.y + a.h <= b.y || b.y + b.h <= a.y);
      assert.equal(overlaps, false, `[${label}] cards ${a.id} and ${b.id} must NEVER overlap`);
    }
  }
}

// =========================================================================
// Topology (a): Chain + cross-layer combine + post-merge derivation
//   BOOT -> M1, M2; M1 -> M3 (combine); M1+M2 -> JOIN_A -> M4 -> FINAL; M3 -> FINAL
// =========================================================================
{
  const topoA = {
    workflow_dag: {
      schema_version: "workflow-dag/v2",
      project_id: "proj-chain-merge",
      project_name: "跨层结合与合体再派生项目",
      spec_version: "v1.0.0",
      nodes: [
        { id: "BOOTSTRAP", kind: "bootstrap", node_type: "bootstrap", title: "基础骨架", status_bucket: "resolved", tasks: [{ task_id: "TECH-001", title: "底座", state: "SUCCEEDED", done: true }] },
        { id: "M1", kind: "module", node_type: "module", title: "核心战斗", status_bucket: "resolved", tasks: [{ task_id: "SYS-1", title: "战斗循环", state: "SUCCEEDED", done: true }] },
        { id: "M2", kind: "module", node_type: "module", title: "地图探索", status_bucket: "running", tasks: [{ task_id: "SYS-2", title: "地图生成", state: "RUNNING" }] },
        { id: "M3", kind: "module", node_type: "module", title: "装备词条（结合M1）", status_bucket: "queued", combines_from: [{ id: "M1", title: "核心战斗", relation: "combine" }], tasks: [{ task_id: "SYS-3", title: "词条系统", state: "PENDING" }] },
        { id: "JOIN_A", kind: "join", node_type: "module_merge", title: "战斗×地图融合体", status_bucket: "queued", constituents: [{ id: "M1", title: "核心战斗" }, { id: "M2", title: "地图探索" }], source_module_ids: ["M1", "M2"] },
        { id: "M4", kind: "module", node_type: "module", title: "Boss 遭遇战（合体后再派生）", status_bucket: "queued", combines_from: [{ id: "JOIN_A", title: "战斗×地图融合体", relation: "dependency" }], tasks: [{ task_id: "SYS-4", title: "Boss AI", state: "PENDING" }] },
        { id: "FINAL-DELIVERABLE", kind: "deliverable", node_type: "deliverable", title: "最终交付", project_name: "跨层结合与合体再派生项目", engine_label: "Godot 4 (2D)", status_bucket: "queued" },
      ],
      edges: [
        { id: "e1", from: "BOOTSTRAP", to: "M1", relation: "dispatch", directed: true },
        { id: "e2", from: "BOOTSTRAP", to: "M2", relation: "dispatch", directed: true },
        { id: "e3", from: "M1", to: "M3", relation: "combine", label: "M3 结合 M1 战斗接口", directed: true },
        { id: "e4", from: "M1", to: "JOIN_A", relation: "merge", directed: true },
        { id: "e5", from: "M2", to: "JOIN_A", relation: "merge", directed: true },
        { id: "e6", from: "JOIN_A", to: "M4", relation: "dependency", label: "合体后派生 M4", directed: true },
        { id: "e7", from: "M3", to: "FINAL-DELIVERABLE", relation: "deliver", directed: true },
        { id: "e8", from: "M4", to: "FINAL-DELIVERABLE", relation: "deliver", directed: true },
      ],
    },
  };
  const mA = WorkflowDag.buildWorkflowModel(topoA, { tasks: {} }, null);
  const layA = WorkflowDag.computeGeneralDagLayout(mA, {});
  assertZeroCardOverlaps(layA, "topoA");
  const rBoot = layA.nodeRects.get("BOOTSTRAP");
  const rM1 = layA.nodeRects.get("M1");
  const rM2 = layA.nodeRects.get("M2");
  const rM3 = layA.nodeRects.get("M3");
  const rJoin = layA.nodeRects.get("JOIN_A");
  const rM4 = layA.nodeRects.get("M4");
  const rFin = layA.nodeRects.get("FINAL-DELIVERABLE");
  assert.ok(rM1.x > rBoot.x, "M1 must be right of BOOTSTRAP");
  assert.ok(rM3.x > rM1.x, "M3 combining M1 must be strictly right of M1");
  assert.ok(rJoin.x > Math.max(rM1.x, rM2.x), "JOIN_A must be strictly right of M1 & M2");
  assert.ok(rM4.x > rJoin.x, "post-merge derived M4 must be strictly right of JOIN_A");
  assert.ok(rFin.x > Math.max(rM3.x, rM4.x), "FINAL must be strictly rightmost");
  const edgesA = WorkflowDag.routeWorkflowEdges(mA, layA, {});
  assert.equal(edgesA.length, 8);
  for (const e of edgesA) {
    assert.ok(e.path.startsWith("M "), `valid path ${e.from}->${e.to}`);
  }
}

// =========================================================================
// Topology (b): Deep 7-layer arbitrary DAG (proves ZERO 5-column ceiling!)
// =========================================================================
{
  const deepNodes = Array.from({ length: 7 }, (_, i) => ({
    id: `L${i}`,
    kind: i === 6 ? "deliverable" : "module",
    node_type: i === 6 ? "deliverable" : "module",
    title: `第 ${i + 1} 层节点`,
    status_bucket: i < 2 ? "resolved" : (i === 2 ? "running" : "queued"),
    tasks: i === 6 ? [] : [{ task_id: `T-${i}`, title: `任务 ${i}`, state: i < 2 ? "SUCCEEDED" : "PENDING", done: i < 2 }],
  }));
  const deepEdges = Array.from({ length: 6 }, (_, i) => ({
    id: `de-${i}`,
    from: `L${i}`,
    to: `L${i + 1}`,
    relation: i === 5 ? "deliver" : "dependency",
    directed: true,
  }));
  // Add a 4-rank skip combine edge L1 -> L5 to verify multi-rank skip routing
  deepEdges.push({ id: "de-skip", from: "L1", to: "L5", relation: "combine", directed: true });

  const mB = WorkflowDag.buildWorkflowModel({ workflow_dag: { schema_version: "workflow-dag/v2", nodes: deepNodes, edges: deepEdges } }, {}, null);
  const layB = WorkflowDag.computeGeneralDagLayout(mB, {});
  assertZeroCardOverlaps(layB, "deep7");
  assert.equal(layB.maxRank + 1, 7, "must dynamically create all 7 layers without any 5-column limit");
  for (let i = 0; i < 6; i++) {
    assert.ok(layB.nodeRects.get(`L${i + 1}`).x > layB.nodeRects.get(`L${i}`).x, `L${i + 1} right of L${i}`);
  }
  const edgesB = WorkflowDag.routeWorkflowEdges(mB, layB, {});
  const skipEdge = edgesB.find((e) => e.id === "de-skip");
  assert.ok(skipEdge && skipEdge.isSkip && skipEdge.path.startsWith("M "), "skip edge routed cleanly");
}

// =========================================================================
// Topology (c): Minimal 3-node project (no INTEG-GDD / no XINTEG / no RUNTIME)
// =========================================================================
{
  const mC = WorkflowDag.buildWorkflowModel({
    workflow_dag: {
      schema_version: "workflow-dag/v2",
      project_id: "mini",
      project_name: "极简小游戏",
      nodes: [
        { id: "BOOTSTRAP", kind: "bootstrap", node_type: "bootstrap", title: "基础骨架", status_bucket: "resolved", tasks: [{ task_id: "TECH-1", title: "骨架", state: "SUCCEEDED", done: true }] },
        { id: "M01", kind: "module", node_type: "module", title: "单一核心玩法", status_bucket: "running", tasks: [{ task_id: "SYS-1", title: "玩法", state: "RUNNING" }] },
        { id: "FINAL-DELIVERABLE", kind: "deliverable", node_type: "deliverable", title: "最终产物", project_name: "极简小游戏", engine_label: "HTML5", status_bucket: "queued" },
      ],
      edges: [
        { id: "me1", from: "BOOTSTRAP", to: "M01", relation: "dispatch", directed: true },
        { id: "me2", from: "M01", to: "FINAL-DELIVERABLE", relation: "deliver", directed: true },
      ],
    },
  }, {}, null);
  const layC = WorkflowDag.computeGeneralDagLayout(mC, {});
  assertZeroCardOverlaps(layC, "mini3");
  assert.equal(layC.maxRank + 1, 3, "minimal project uses exactly 3 ranks");
  const htmlC = WorkflowDag.renderWorkflowDagHtml(mC, {});
  assert.ok(!htmlC.includes("wf-col-head"), "must NOT render hardcoded fixed column headers");
  assert.ok(!htmlC.includes("wf-col-lane"), "must NOT render hardcoded fixed column lanes");
}

// =========================================================================
// Topology (d): Rich multi-module cross-link DAG + L3 station board overlay
// =========================================================================
const SAMPLE_TOPOLOGY = {
  workflow_dag: {
    schema_version: "workflow-dag/v2",
    project_id: "proj-6cd5b6",
    project_name: "灯塔守夜人",
    spec_version: "v1.0.0",
    nodes: [
      {
        id: "BOOTSTRAP", kind: "bootstrap", node_type: "bootstrap", task_id: "TECH-001",
        title: "基础工程与技术定型", status_bucket: "resolved", status_bucket_label: "已解决",
        tasks: [{ task_id: "TECH-001", title: "技术定型与共享契约骨架", discipline: "tech", discipline_label: "基础工程", state: "SUCCEEDED", done: true }],
      },
      {
        id: "M01", kind: "module", node_type: "module", title: "系统机制｜五夜三键控油核心", core: true, pilot_role: "pilot",
        tasks: [
          { task_id: "SYS-001", title: "五夜三键控油与护船结算", discipline: "system", discipline_label: "程序", state: "RUNNING" },
          { task_id: "SYS-002", title: "九十秒沙漏死线", discipline: "system", discipline_label: "程序", state: "READY" },
        ],
      },
      {
        id: "M02", kind: "module", node_type: "module", title: "叙事与场景逻辑",
        combines_from: [{ id: "M01", title: "系统机制", relation: "combine", symbols: ["ST_OIL"] }],
        tasks: [{ task_id: "NAR-001", title: "孤岛灯塔场景叙事", discipline: "narrative", discipline_label: "叙事", state: "PENDING" }],
      },
      {
        id: "M03", kind: "module", node_type: "module", title: "美术表现（结合M01+M02）",
        combines_from: [
          { id: "M01", title: "系统机制", relation: "combine", symbols: ["ST_OIL"] },
          { id: "M02", title: "叙事与场景逻辑", relation: "combine", symbols: ["EVT_NIGHT"] },
        ],
        tasks: [{ task_id: "ART-001", title: "暴雨灯塔单屏主景", discipline: "art", discipline_label: "美术", state: "FAILED" }],
      },
      {
        id: "INTEG-GDD-M01", kind: "join", node_type: "module_merge", task_id: "INTEG-GDD-M01",
        title: "五夜三键控油与护船结算核心 · 模块合并",
        source_module_ids: ["M01", "M02", "M03"],
        constituents: [{ id: "M01", title: "系统机制" }, { id: "M02", title: "叙事逻辑" }, { id: "M03", title: "美术表现" }],
        status_bucket: "queued",
      },
      {
        id: "INTEG-RUNTIME", kind: "join", node_type: "runtime_merge", task_id: "INTEG-RUNTIME",
        title: "全局运行时总合流", merged_groups: 1, total_groups: 4, status_bucket: "queued",
      },
      {
        id: "FINAL-DELIVERABLE", kind: "deliverable", node_type: "deliverable", task_id: "QA-FINAL",
        title: "最终可玩交付产物", project_name: "灯塔守夜人", spec_version: "v1.0.0",
        engine_label: "Godot 4 (2D)", state_label: "等待上游合流", status_bucket: "queued",
        artifact_summary: "Godot 4 (2D) · 已合流 1/4 组",
      },
    ],
    edges: [
      { id: "e1", from: "BOOTSTRAP", to: "M01", relation: "dispatch", directed: true },
      { id: "e2", from: "M01", to: "M02", relation: "combine", label: "M02 结合 M01（ST_OIL）", symbols: ["ST_OIL"], directed: true },
      { id: "e3", from: "M01", to: "M03", relation: "combine", label: "M03 结合 M01（ST_OIL）", symbols: ["ST_OIL"], directed: true },
      { id: "e4", from: "M02", to: "M03", relation: "combine", label: "M03 结合 M02（EVT_NIGHT）", symbols: ["EVT_NIGHT"], directed: true },
      { id: "e5", from: "M01", to: "INTEG-GDD-M01", relation: "merge", directed: true },
      { id: "e6", from: "M02", to: "INTEG-GDD-M01", relation: "merge", directed: true },
      { id: "e7", from: "M03", to: "INTEG-GDD-M01", relation: "merge", directed: true },
      { id: "e8", from: "INTEG-GDD-M01", to: "INTEG-RUNTIME", relation: "converge", directed: true },
      { id: "e9", from: "INTEG-RUNTIME", to: "FINAL-DELIVERABLE", relation: "deliver", directed: true },
    ],
  },
};

const SAMPLE_L3_SNAPSHOT = {
  project_id: "proj-6cd5b6",
  project_name: "灯塔守夜人",
  groups: {
    "TG-M01": {
      group_id: "TG-M01",
      items: {
        "SYS-001": { source_task_id: "SYS-001", state: "EXECUTING", discipline: "system" },
        "SYS-002": { source_task_id: "SYS-002", state: "QUEUED", discipline: "system" },
      },
    },
  },
  station_board: {
    schema_version: "station-board/v1",
    source: "execution_live",
    total: { used: 4, limit: 10, free: 6, is_full: false },
    stations: [
      {
        station_id: "tech", label: "基础工程", suit: "★", kind: "producer",
        used: 0, limit: 2, free: 2, is_full: false, project_used: 0, other_projects_used: 0,
        active_tasks: [], queued_tasks: [], done_count: 1, failed_count: 0,
      },
      {
        station_id: "system", label: "系统程序", suit: "⬡", kind: "producer",
        used: 4, limit: 4, free: 0, is_full: true, project_used: 1, other_projects_used: 3,
        active_tasks: [{ item_id: "SYS-001", task_id: "SYS-001", title: "五夜三键控油与护船结算", stage_zh: "生产中" }],
        queued_tasks: [{ item_id: "SYS-002", task_id: "SYS-002", title: "九十秒沙漏死线", wait_reason: "等待空余工位" }],
        done_count: 0, failed_count: 0,
      },
      {
        station_id: "narrative", label: "剧情叙事", suit: "✦", kind: "producer",
        used: 0, limit: 3, free: 3, is_full: false, project_used: 0, other_projects_used: 0,
        active_tasks: [], queued_tasks: [], done_count: 0, failed_count: 0,
      },
      {
        station_id: "art", label: "2D 美术", suit: "◈", kind: "producer",
        used: 0, limit: 3, free: 3, is_full: false, project_used: 0, other_projects_used: 0,
        active_tasks: [], queued_tasks: [], done_count: 0, failed_count: 1,
      },
      {
        station_id: "audio", label: "音频声景", suit: "♪", kind: "producer",
        used: 0, limit: 3, free: 3, is_full: false, project_used: 0, other_projects_used: 0,
        active_tasks: [], queued_tasks: [], done_count: 0, failed_count: 0,
      },
    ],
  },
  integration: { state: "COLLECTING", expected_merged: 2, expected_total: 4, head_commit_short: "a1b2c3d4" },
};

const model = WorkflowDag.buildWorkflowModel(SAMPLE_TOPOLOGY, { tasks: {} }, SAMPLE_L3_SNAPSHOT);
assert.ok(model, "model built");
assert.equal(model.station_board.source, "execution_live");
assert.equal(model.nodeById.get("M01").tasks[0].state_label, "生产中");
assert.equal(model.nodeById.get("INTEG-RUNTIME").merged_groups, 2);
assert.equal(model.nodeById.get("FINAL-DELIVERABLE").merged_groups, 2);

const layout = WorkflowDag.computeGeneralDagLayout(model, {});
assertZeroCardOverlaps(layout, "sampleRich");
// M01 -> M02 -> M03 -> INTEG-GDD-M01 -> INTEG-RUNTIME -> FINAL-DELIVERABLE = 7 dynamic ranks!
assert.equal(layout.maxRank + 1, 7, "dynamic topological ranks unfold M01->M02->M03 into 7 layers");
assert.ok(layout.nodeRects.get("M02").x > layout.nodeRects.get("M01").x);
assert.ok(layout.nodeRects.get("M03").x > layout.nodeRects.get("M02").x);

const edges = WorkflowDag.routeWorkflowEdges(model, layout, {});
assert.equal(edges.length, 9);
for (const e of edges) {
  assert.ok(e.path.startsWith("M "), `valid path for ${e.from}->${e.to}`);
}

const lineage = WorkflowDag.computeLineage(model, { type: "node", id: "M03" }, edges);
assert.ok(lineage.upstream.has("M01") && lineage.upstream.has("M02") && lineage.upstream.has("BOOTSTRAP"));
assert.ok(lineage.downstream.has("INTEG-GDD-M01") && lineage.downstream.has("FINAL-DELIVERABLE"));

const html = WorkflowDag.renderWorkflowDagHtml(model, { focus: { type: "node", id: "M03" } });
assert.ok(html.includes("岗位工作位实时监控"));
assert.ok(html.includes("已满 4/4"));
assert.ok(html.includes("空余 2/2"));
assert.ok(html.includes('data-wf-jump-task="SYS-001"'));
assert.ok(html.includes('data-wf-jump-node="M01"'), "module card must render clickable ← M01 combine chip");
assert.ok(html.includes("当前链路："), "focused node must show upstream/downstream combine banner");
assert.ok(!html.includes("wf-col-head") && !html.includes("wf-col-lane"), "no hardcoded fixed column boxes");
assert.ok(html.includes('data-wf-root="1" data-wf-active-filter='), ".wf-root must not hijack data-wf-filter clicks");
assert.ok(!/<div class="wf-root"[^>]*data-wf-filter=/.test(html));

// Verify index.html keeps single unified view
const indexHtml = fs.readFileSync(path.join(REPO_ROOT, "frontend", "index.html"), "utf8");
assert.ok(!indexHtml.includes("四阶段泳道"));
assert.ok(!indexHtml.includes('id="dag-view-switch"'));
assert.equal((indexHtml.match(/architecture\.html/g) || []).length, 1);

console.log("workflow_dag_frontend_ok");
