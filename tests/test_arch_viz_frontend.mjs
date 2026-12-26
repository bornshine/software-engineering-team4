// Architecture view (v6 module-map DAG) frontend tests — pure logic + HTML builders.
// Run: node tests/test_arch_viz_frontend.mjs            (self-contained fixture, no deps)
//      node tests/test_arch_viz_frontend.mjs <payload>  (optional real /topology payload)
import assert from "node:assert/strict";
import fs from "node:fs";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
global.window = { location: { pathname: "/" }, parent: null, addEventListener() {} };
global.window.parent = global.window;
const app = require("../frontend/app.js");

let checks = 0;
const failures = [];
function ok(cond, msg) {
  checks += 1;
  if (!cond) {
    failures.push(msg);
    if (failures.length <= 40) console.error("FAIL:", msg);
  }
}

// ---------------------------------------------------------------------------
// Fixture: backend `architecture` view (arch-view/v1) as produced by
// orchestrator/topology.py::_build_architecture_view, projected over live state.
// ---------------------------------------------------------------------------
function task(id, extra) {
  return {
    task_id: id,
    title: `${id} 标题`,
    kind: "SYS",
    role: "system",
    priority: "P1",
    state: "PENDING",
    state_label: "待执行",
    done: false,
    quality_tier: "Q3",
    quality_tier_label: "完整交付",
    descoped: false,
    descoping: null,
    group_id: null,
    module_id: null,
    depends_on: [],
    micro_steps: [],
    substeps: [],
    acceptance_focus: [],
    rationale: "",
    estimate_hours: 4,
    gdd_ref: null,
    dev_stage: "DEV_STAGE_2",
    is_xintegr: false,
    skip: { waiver: null, reason: "" },
    ...extra,
  };
}

function baseView() {
  return {
    schema_version: "arch-view/v1",
    source: "llm",
    arch_schema_version: "arch-plan/v1",
    strategy_summary: "按玩法支柱拆为三个核心模块，外加一个待补充的扩展占位模块",
    project_id: "proj-demo",
    spec_version: "v1.0.0",
    fallback_reason: null,
    risks: ["AUD-001 待人工确认", "M04 为扩展占位模块，尚无任务拆解"],
    modules: [
      {
        module_id: "M01",
        title: "因果印记",
        gdd_ref: "GDD-M01",
        pillar: "core",
        priority: "P0",
        core: true,
        summary: "子母河因果印记与体征隐瞒机制",
        state: "PARTIAL",
        state_label: "部分完成",
        total: 3,
        done: 1,
        running: 1,
        failed: 0,
        blocked: 0,
        progress_pct: 33.3,
        task_ids: ["SYS-001", "NAR-001", "ART-001"],
        tasks: [
          task("SYS-001", {
            title: "子母河因果印记状态机",
            state: "SUCCEEDED",
            state_label: "已完成",
            done: true,
            module_id: "M01",
            group_id: "TG-GDD-M01",
            priority: "P0",
            micro_steps: ["定义因果印记三阶段枚举与迁移表", "接入回合推进事件并落盘状态"],
            acceptance_focus: ["印记阶段迁移与 GDD 一致", "状态落盘可回收"],
            rationale: "因果印记是全链路的态源",
            estimate_hours: 6,
            gdd_ref: "GDD-M01",
            acceptance_focus_note: "ignored-unknown-field",
          }),
          task("NAR-001", {
            title: "初饮子母河水与三阶段演出",
            state: "RUNNING",
            state_label: "执行中",
            module_id: "M01",
            group_id: "TG-GDD-M01-EXTRA",
            micro_steps: ["编写初饮触发分支"],
            substeps: ["编写初饮触发分支", "接入阶段对白"],
          }),
          task("ART-001", {
            title: "因果印记四档水墨纹样与案台状态反馈套件",
            kind: "ART",
            role: "art",
            state: "WAITING_DECISION",
            state_label: "待确认",
            module_id: "M01",
            group_id: "TG-GDD-M01-EXTRA",
            quality_tier: "Q1",
            quality_tier_label: "大幅减重",
            descoped: true,
            descoping: { from: "Q3", authorization: "auto", hours_factor: 0.5 },
            micro_steps: ["四档纹样绘制", "案台状态反馈"],
          }),
        ],
        missing_task_ids: ["SYS-404"],
        group_ids: ["TG-GDD-M01", "TG-GDD-M01-EXTRA"],
        group_status: { "TG-GDD-M01": "MILESTONE_ACTIVE", "TG-GDD-M01-EXTRA": "PENDING" },
        integration_id: "INTEG-GDD-M01",
        integration_state: "PENDING",
        xintegr_ids: ["XINTEG-GDD-M01-01"],
      },
      {
        module_id: "M02",
        title: "朝议质询",
        gdd_ref: "GDD-M02",
        pillar: "core",
        priority: "P0",
        core: true,
        summary: "朝议质询与疑心满溢",
        state: "DONE",
        state_label: "已完成",
        total: 1,
        done: 1,
        running: 0,
        failed: 0,
        blocked: 0,
        progress_pct: 100,
        task_ids: ["SYS-002"],
        tasks: [
          task("SYS-002", {
            title: "七日朝议质询与疑心满溢判定",
            state: "SUCCEEDED",
            done: true,
            module_id: "M02",
            group_id: "TG-GDD-M02",
            quality_tier: "Q2",
            quality_tier_label: "轻度减重",
            descoped: true,
            descoping: { from: "Q3", authorization: "auto", hours_factor: 0.8 },
            micro_steps: ["实现质询轮次推进", "维护疑心值并触发满溢"],
          }),
        ],
        missing_task_ids: [],
        group_ids: ["TG-GDD-M02"],
        group_status: { "TG-GDD-M02": "RELEASED" },
        integration_id: "INTEG-GDD-M02",
        integration_state: "SUCCEEDED",
        xintegr_ids: [],
      },
      {
        module_id: "M03",
        title: "声景与配乐氛围",
        gdd_ref: "GDD-M03",
        pillar: "audio",
        priority: "P1",
        core: false,
        summary: "声景与配乐氛围",
        state: "ACTIVE",
        state_label: "进行中",
        total: 2,
        done: 0,
        running: 1,
        failed: 1,
        blocked: 0,
        progress_pct: 0,
        task_ids: ["AUD-001", "AUD-002"],
        tasks: [
          task("AUD-001", {
            title: "子母河异变与破咒音效套件",
            kind: "AUD",
            role: "audio",
            state: "FAILED",
            state_label: "失败",
            module_id: "M03",
            group_id: "TG-GDD-M03",
          }),
          task("AUD-002", {
            title: "朝堂疑心氛围配乐层与破咒时点",
            kind: "AUD",
            role: "audio",
            state: "WAITING_VERIFY",
            state_label: "审核中",
            module_id: "M03",
            group_id: "TG-GDD-M03",
            quality_tier: "Q2",
            quality_tier_label: "轻度减重",
            descoped: true,
            descoping: { from: "Q3", authorization: "auto", hours_factor: 0.8 },
          }),
        ],
        missing_task_ids: [],
        group_ids: ["TG-GDD-M03"],
        group_status: { "TG-GDD-M03": "DISPATCHED" },
        integration_id: "INTEG-GDD-M03",
        integration_state: "PENDING",
        xintegr_ids: ["XINTEG-GDD-M01-02"],
      },
      {
        module_id: "M04",
        title: "后续扩展占位",
        gdd_ref: "GDD-M04",
        pillar: "ext",
        priority: "P2",
        core: false,
        summary: "扩展占位模块",
        state: "EMPTY",
        state_label: "无任务",
        total: 0,
        done: 0,
        running: 0,
        failed: 0,
        blocked: 0,
        progress_pct: 0,
        task_ids: [],
        tasks: [],
        missing_task_ids: [],
        group_ids: [],
        group_status: {},
        integration_id: null,
        integration_state: null,
        xintegr_ids: [],
      },
    ],
    xintegr: [
      {
        node_id: "XINTEG-GDD-M01-01",
        task_id: "XINTEG-GDD-M01-01",
        title: "因果印记 × 朝议质询：疑心满溢联调",
        module_ids: ["M01", "M02"],
        trigger_task_ids: ["NAR-001", "SYS-002"],
        triggers: [
          { task_id: "NAR-001", title: "初饮子母河水与三阶段演出", state: "RUNNING", done: false },
          { task_id: "SYS-002", title: "七日朝议质询与疑心满溢判定", state: "SUCCEEDED", done: true },
        ],
        gdd_refs: ["GDD-M01", "GDD-M02"],
        symbols: ["EVT_CAUSAL_MARK", "ST_WATER_CURSE_STAGE"],
        checks: ["NAR-002 触发疑心满溢时 SYS-002 状态机同步进入暴露阶段"],
        rationale: "因果印记驱动朝议质询",
        state: "PENDING",
        state_label: "待执行",
        status_zh: "待执行",
        depends_on: ["NAR-001", "SYS-002"],
        group_id: "TG-XINTEG-1",
        is_xintegr: true,
      },
      {
        node_id: "XINTEG-GDD-M01-02",
        task_id: "XINTEG-GDD-M01-02",
        title: "声景 × 因果印记：异变阶段听觉联调",
        module_ids: ["M01", "M03"],
        trigger_task_ids: ["AUD-001", "NAR-001"],
        triggers: [
          { task_id: "AUD-001", title: "子母河异变与破咒音效套件", state: "FAILED", done: false },
          { task_id: "NAR-001", title: "初饮子母河水与三阶段演出", state: "RUNNING", done: false },
        ],
        gdd_refs: ["GDD-M01", "GDD-M03"],
        symbols: ["EVT_CURSE_BREAK_SFX"],
        checks: ["三阶段异变心理独白与音效套件切换同步", "破咒提示音不遮蔽对白与破咒事件同帧"],
        rationale: "声景氛围模块的异变音效必须跟随因果印记阶段迁移",
        state: "WAITING_VERIFY",
        state_label: "审核中",
        status_zh: "审核中",
        depends_on: ["AUD-001", "NAR-001"],
        group_id: "TG-XINTEG-1",
        is_xintegr: true,
      },
      {
        node_id: "XINTEG-GDD-M01-03",
        task_id: "XINTEG-GDD-M01-03",
        title: "朝议质询 × 因果印记：暴露结算联调",
        module_ids: ["M01"],
        trigger_task_ids: ["NAR-001", "SYS-002"],
        triggers: [
          { task_id: "NAR-001", title: "初饮子母河水与三阶段演出", state: "RUNNING", done: false },
          { task_id: "SYS-002", title: "七日朝议质询与疑心满溢判定", state: "SUCCEEDED", done: true },
        ],
        gdd_refs: ["GDD-M01", "GDD-M02"],
        symbols: ["EVT_SUSPICION_OVERFLOW"],
        checks: ["暴露结算与因果印记阶段一致"],
        rationale: "暴露结算依赖因果印记阶段",
        state: "SUCCEEDED",
        state_label: "已完成",
        status_zh: "已完成",
        depends_on: ["NAR-001", "SYS-002"],
        group_id: "TG-XINTEG-1",
        is_xintegr: true,
      },
    ],
    unassigned: [
      task("TECH-001", {
        title: "技术定型与共享契约骨架",
        kind: "TECH",
        state: "SUCCEEDED",
        done: true,
        group_id: "TG-BOOTSTRAP-TECH",
        priority: "P0",
        gdd_ref: null,
      }),
      task("INTEG-GDD-M01", {
        title: "因果印记模块联调",
        kind: "INTEG",
        state: "PENDING",
        module_id: null,
        depends_on: ["SYS-001", "NAR-001"],
      }),
      task("QA-FINAL", {
        title: "全链路终验",
        kind: "QA_FINAL",
        state: "PENDING",
        module_id: null,
      }),
    ],
    cross_links: [
      {
        link_id: "XL-001",
        from_task: "NAR-001",
        to_task: "SYS-002",
        from_module: "M01",
        to_module: "M02",
        kind: "contract",
        symbols: ["EVT_CAUSAL_MARK"],
        rationale: "因果印记驱动朝议质询",
        hard: true,
        status: "pending",
        status_zh: "待联调",
        from_state: "RUNNING",
        to_state: "SUCCEEDED",
      },
      {
        link_id: "XL-002",
        from_task: "SYS-002",
        to_task: "SYS-001",
        from_module: "M02",
        to_module: "M01",
        kind: "arbitration",
        symbols: ["ST_WATER_CURSE_STAGE"],
        rationale: "朝议质询的暴露结算依赖因果印记阶段",
        hard: true,
        status: "satisfied",
        status_zh: "已满足",
        from_state: "SUCCEEDED",
        to_state: "SUCCEEDED",
      },
      {
        link_id: "XL-003",
        from_task: "SYS-001",
        to_task: "AUD-001",
        from_module: "M01",
        to_module: "M03",
        kind: "dependency",
        symbols: ["EVT_X"],
        rationale: "声景需消费因果印记阶段",
        hard: true,
        status: "blocked",
        status_zh: "受阻",
        from_state: "SUCCEEDED",
        to_state: "FAILED",
      },
      {
        link_id: "XL-004",
        from_task: "SYS-001",
        to_task: "NAR-001",
        from_module: "M01",
        to_module: "M01",
        kind: "dependency",
        symbols: [],
        rationale: "模块内依赖不入跨模块边",
        hard: true,
        status: "pending",
        status_zh: "待联调",
        from_state: "SUCCEEDED",
        to_state: "RUNNING",
      },
      {
        link_id: "XL-005",
        from_task: "NAR-001",
        to_task: "AUD-002",
        from_module: "",
        to_module: "",
        kind: "contract",
        symbols: ["EVT_Y"],
        rationale: "缺 from_module/to_module 时按任务归属模块反推",
        hard: false,
        status: "pending",
        status_zh: "待联调",
        from_state: "RUNNING",
        to_state: "WAITING_VERIFY",
      },
      {
        link_id: "XL-006",
        from_task: "GHOST-1",
        to_task: "SYS-001",
        from_module: "M99",
        to_module: "M01",
        kind: "dependency",
        symbols: ["EVT_GHOST"],
        rationale: "未知模块不画边、不崩",
        hard: true,
        status: "unknown",
        status_zh: "未知",
        from_state: "MISSING",
        to_state: "SUCCEEDED",
      },
    ],
    arbitration: [
      {
        participants: ["SYS-001", "SYS-002"],
        module_ids: ["M01"],
        constraint: "朝议质询的暴露结算依赖因果印记阶段作为输入",
        source: "GDD-M01 §4",
      },
    ],
    tiers: {
      Q3: { tier: "Q3", label: "完整交付", count: 5, task_ids: ["SYS-001", "NAR-001", "AUD-001", "TECH-001", "INTEG-GDD-M01"] },
      Q2: { tier: "Q2", label: "轻度减重", count: 2, task_ids: ["SYS-002", "AUD-002"] },
      Q1: { tier: "Q1", label: "大幅减重", count: 1, task_ids: ["ART-001"] },
      Q0: { tier: "Q0", label: "延后/裁剪", count: 0, task_ids: [] },
    },
    descoping: {
      schema_version: "descoping/v1",
      active: true,
      descoped_count: 3,
      pending_count: 1,
      tier_totals: { Q3: 5, Q2: 2, Q1: 1, Q0: 0 },
      summary: { requested: 4, approved: 1, pending: 1 },
      tiers: {
        "SYS-002": { tier: "Q2", from: "Q3", authorization: "auto", hours_factor: 0.8 },
        "AUD-002": { tier: "Q2", from: "Q3", authorization: "auto", hours_factor: 0.8 },
        "ART-001": { tier: "Q1", from: "Q3", authorization: "auto", hours_factor: 0.5 },
      },
      proposals: [
        {
          proposal_id: "PROP-000",
          status: "approved",
          status_zh: "已批准",
          authorization: "auto",
          rationale: "工时压力，轻度减重",
          task_ids: ["SYS-002", "AUD-002"],
          change_count: 2,
          changes: [
            { task_id: "SYS-002", from_tier: "Q3", to_tier: "Q2", hours_factor: 0.8, reason: "轻度减重" },
            { task_id: "AUD-002", from_tier: "Q3", to_tier: "Q2", hours_factor: 0.8, reason: "轻度减重" },
          ],
        },
        {
          proposal_id: "PROP-001",
          status: "pending",
          status_zh: "待审批",
          authorization: "human",
          rationale: "美术资源不足，建议将四档水墨纹样降为两档",
          task_ids: ["ART-001"],
          change_count: 1,
          changes: [{ task_id: "ART-001", from_tier: "Q3", to_tier: "Q1", hours_factor: 0.5, reason: "四档减为两档" }],
        },
      ],
    },
    stats: {
      modules_total: 4,
      modules_done: 1,
      modules_active: 1,
      modules_partial: 1,
      modules_pending: 0,
      modules_empty: 1,
      tasks_total: 6,
      tasks_done: 2,
      tasks_running: 2,
      tasks_failed: 1,
      xintegr_total: 3,
      xintegr_done: 1,
      descoped_tasks: 3,
      unassigned_total: 3,
      missing_tasks: 0,
      cross_link_count: 6,
      arbitration_count: 1,
    },
  };
}

/** Live session tasks map: one task (EXTRA-LIVE) exists only in the session → must be appended to unassigned. */
function liveSession() {
  return {
    tasks: {
      "EXTRA-LIVE": {
        task_id: "EXTRA-LIVE",
        title: "会话里新增但规划未覆盖的任务",
        kind: "SYS",
        role: "system",
        priority: "P2",
        state: "RUNNING",
        depends_on: ["SYS-001"],
      },
    },
  };
}

function overlaps(a, b) {
  return a.x < b.x + b.w && b.x < a.x + a.w && a.y < b.y + b.h && b.y < a.y + a.h;
}
function assertNoOverlaps(rects, label) {
  for (let i = 0; i < rects.length; i += 1) {
    for (let j = i + 1; j < rects.length; j += 1) {
      ok(!overlaps(rects[i], rects[j]), `${label}: rect #${i} overlaps #${j}: ${JSON.stringify(rects[i])} / ${JSON.stringify(rects[j])}`);
    }
  }
}
function sectionBetween(html, startNeedle, endNeedle) {
  const a = html.indexOf(startNeedle);
  ok(a >= 0, `missing ${startNeedle}`);
  const b = html.indexOf(endNeedle, a + startNeedle.length);
  return html.slice(a, b < 0 ? undefined : b);
}
// Slice one full `<article>` card (classes like is-selected / is-related / is-dimmed / is-collapsed
// live on the <article> open tag, before the data-arch-* attribute).
function cardSlice(html, attrNeedle, nextNeedle) {
  const idx = html.indexOf(attrNeedle);
  ok(idx >= 0, `missing ${attrNeedle}`);
  const start = html.lastIndexOf("<article", idx);
  const next = nextNeedle ? html.indexOf(nextNeedle, idx + attrNeedle.length) : -1;
  const end = next >= 0 ? html.lastIndexOf("<article", next) : html.length;
  return html.slice(start >= 0 ? start : idx, end > idx ? end : undefined);
}

// ===========================================================================
// 1. normalizeArchitecture: plan order, state projection, tiers, descoping, stats
// ===========================================================================
const view = baseView();
const session = liveSession();
const arch = app.normalizeArchitecture({ architecture: view }, session);
ok(arch && typeof arch === "object", "normalizeArchitecture returns an object for architecture view");
ok(arch.schema_version === "arch-view/v1", "schema_version kept");
ok(arch.source === "llm", "source kept");
ok(arch.strategy_summary.includes("玩法支柱"), "strategy_summary kept");
ok(arch.risks.length === 2, "risks kept");
ok(JSON.stringify(arch.modules.map((m) => m.module_id)) === JSON.stringify(["M01", "M02", "M03", "M04"]), "modules keep plan order");
const m01 = arch.modules[0];
ok(m01.state === "PARTIAL", "module state from backend");
ok(m01.total === 3 && m01.done === 1 && m01.running === 2 && m01.failed === 0, "module counts (RUNNING + WAITING_DECISION count as in-flight)");
ok(m01.progress_pct === 33, "module progress rounded");
ok(JSON.stringify(m01.task_ids) === JSON.stringify(["SYS-001", "NAR-001", "ART-001"]), "tasks keep plan.task_ids order");
ok(JSON.stringify(m01.tasks.map((t) => t.task_id)) === JSON.stringify(["SYS-001", "NAR-001", "ART-001"]), "module tasks order");
const sys1 = m01.tasks[0];
ok(sys1.state === "SUCCEEDED" && sys1.done === true, "task SUCCEEDED → done");
ok(sys1.quality_tier === "Q3" && sys1.descoped === false, "Q3 task not descoped");
ok(sys1.micro_steps.length === 2 && sys1.acceptance_focus.length === 2, "micro_steps/acceptance_focus kept");
ok(sys1.group_id === "TG-GDD-M01", "task group_id kept");
ok(m01.tasks[1].in_flight === true && m01.tasks[1].done === false, "RUNNING task in_flight");
const art1 = m01.tasks[2];
ok(art1.quality_tier === "Q1" && art1.descoped === true && art1.quality_tier_label === "大幅减重", "descoped Q1 task");
ok(arch.descoping.tiers["ART-001"] && arch.descoping.tiers["ART-001"].from === "Q3" && arch.descoping.tiers["ART-001"].hours_factor === 0.5, "descoping tier meta kept for task badge/detail");
ok(m01.tasks.some((t) => t.task_id === "SYS-404") === false, "missing task id is not rendered as a module task");

// backend group_ids/group_status → real group chips (not "未入执行组")
ok(JSON.stringify(m01.groups) === JSON.stringify(["TG-GDD-M01", "TG-GDD-M01-EXTRA"]), "module groups from group_ids");
ok(JSON.stringify(m01.live_groups) === JSON.stringify(["TG-GDD-M01"]), "live group derived from object group_status");
ok(arch.modules[1].live_groups.length === 0, "RELEASED group is not live");
ok(arch.modules[2].live_groups.includes("TG-GDD-M03"), "DISPATCHED group is live");
ok(arch.modules[3].groups.length === 0, "EMPTY module has no groups");
ok(m01.xintegr_ids.includes("XINTEG-GDD-M01-01") && m01.xintegr_ids.includes("XINTEG-GDD-M01-02"), "module xintegr ids (plan + inferred by triggers)");
ok(arch.modules[1].xintegr_ids.includes("XINTEG-GDD-M01-01"), "M02 links XINTEG via plan module_ids");
ok(arch.modules[2].xintegr_ids.includes("XINTEG-GDD-M01-03") === false, "XINTEG-03 only lists M01 in plan");

// XINTEGs
ok(arch.xintegr.length === 3, "xintegr count");
const x01 = arch.xintegr[0];
ok(JSON.stringify(x01.canonical_module_ids) === JSON.stringify(["M01", "M02"]), "xintegr canonical module ids");
ok(x01.total === 2 && x01.done === 1 && x01.running === 1, "xintegr trigger stats recomputed");
ok(x01.status_zh === "待执行" && x01.checks.length === 1 && x01.symbols.length === 2, "xintegr checks/symbols/status");
ok(arch.xintegr[2].state === "SUCCEEDED", "xintegr SUCCEEDED state");
ok(JSON.stringify(arch.xintegr[2].canonical_module_ids) === JSON.stringify(["M01", "M02"]), "XINTEG-03 canonical modules = plan M01 + trigger module M02");
ok(JSON.stringify(arch.modules[1].xintegr_ids) === JSON.stringify(["XINTEG-GDD-M01-01", "XINTEG-GDD-M01-03"]), "M02 gets XINTEG-01 and XINTEG-03 via plan modules/triggers");

// unassigned: backend nodes + defensive live task not covered by the view
const un = arch.unassigned.map((t) => t.task_id);
ok(JSON.stringify(un) === JSON.stringify(["TECH-001", "INTEG-GDD-M01", "QA-FINAL", "EXTRA-LIVE"]), "unassigned keeps backend nodes + appends unseen live tasks");
const extraLive = arch.unassigned.find((t) => t.task_id === "EXTRA-LIVE");
ok(extraLive.state === "RUNNING" && extraLive.title.includes("规划未覆盖"), "live-only task is projected from session");
ok(arch.unassigned.find((t) => t.task_id === "TECH-001").done === true, "unassigned done flag");
ok(app.archLegacyNodes(arch).length === 4, "archLegacyNodes keeps all unassigned (no unassigned xintegr in fixture)");

// tiers
ok(arch.tiers.Q3.count === 5 && arch.tiers.Q2.count === 2 && arch.tiers.Q1.count === 1 && arch.tiers.Q0.count === 0, "tiers counts");
ok(arch.tiers.Q1.task_ids.includes("ART-001"), "tiers Q1 task ids");
ok(arch.tiers.Q1.label === "大幅减重", "tier label");

// descoping
ok(arch.descoping.active === true, "descoping active");
ok(arch.descoping.descoped_count === 3 && arch.descoping.pending_count === 1, "descoping counts");
ok(arch.descoping.proposals.length === 2, "proposals kept");
ok(arch.descoping.proposals[1].proposal_id === "PROP-001" && arch.descoping.proposals[1].status === "pending", "pending proposal");
ok(arch.descoping.proposals[1].changes[0].from_tier === "Q3" && arch.descoping.proposals[1].changes[0].to_tier === "Q1", "proposal change tiers");

// stats recomputed from projected state
ok(arch.stats.modules_total === 4 && arch.stats.modules_done === 1, "stats modules");
ok(arch.stats.modules_active === 1 && arch.stats.modules_partial === 1 && arch.stats.modules_empty === 1, "stats module states");
ok(arch.stats.tasks_total === 10, "stats tasks_total = 6 module tasks + 3 unassigned + 1 live-only = 10");
ok(arch.stats.tasks_done === 3, "stats tasks_done (SYS-001, SYS-002, TECH-001)");
ok(arch.stats.tasks_running === 4, "stats tasks_running = in-flight (NAR-001, ART-001 WAITING_DECISION, AUD-002, EXTRA-LIVE)");
ok(arch.stats.tasks_failed === 1, "stats tasks_failed (AUD-001)");
ok(arch.stats.xintegr_total === 3 && arch.stats.xintegr_done === 1, "stats xintegr");
ok(arch.stats.descoped_tasks === 3, "stats descoped_tasks");
ok(arch.stats.cross_link_count === 6 && arch.stats.arbitration_count === 1, "stats links/arbitration");

// input must never be mutated
ok(JSON.stringify(view) === JSON.stringify(baseView()), "normalizeArchitecture does not mutate input view");
ok(JSON.stringify(session) === JSON.stringify(liveSession()), "normalizeArchitecture does not mutate session");

// view wrapper / raw topology compatibility
const wrapped = app.buildArchitectureHtml({ architecture: view }, { session });
ok(wrapped.includes('class="arch-root"') && wrapped.includes("data-arch-module=\"M01\""), "buildArchitectureHtml accepts raw /topology response with .architecture + session");
ok(app.normalizeArchitecture(null, null) === null, "null topology → null");
ok(app.normalizeArchitecture({}, null) === null, "topology without architecture → null (legacy fallback)");
ok(app.normalizeArchitecture({ architecture: {} }, null) === null, "architecture without modules → null");
ok(app.normalizeArchitecture({ architecture: { modules: [] } }, null) === null, "empty modules → null");
ok(app.buildArchitectureHtml(app.normalizeArchitecture({}, session)) === "", "legacy topology → empty arch html (old renderer keeps working)");
ok(app.buildArchitectureHtml({ schema_version: "project-topology/v1", modules: [{ module_id: "OLD" }], summary: {} }) === "", "project-topology/v1 is never rendered as arch view");
ok(app.buildArchitectureHtml(null) === "" && app.buildArchitectureHtml(undefined) === "" && app.buildArchitectureHtml({}) === "", "empty input → empty html");

// ===========================================================================
// 2. Cross-module link aggregation & status
// ===========================================================================
const agg = app.aggregateArchLinks(arch);
ok(agg.length === 3, "3 cross-module pairs (same-module skipped, unknown module skipped)");
const a1 = agg.find((a) => a.from_module === "M01" && a.to_module === "M02");
const a2 = agg.find((a) => a.from_module === "M02" && a.to_module === "M01");
const a3 = agg.find((a) => a.from_module === "M01" && a.to_module === "M03");
ok(a1 && a1.id === "arch-link-1" && a1.kinds.join() === "contract" && a1.status === "pending" && a1.count === 1, "M01→M02 contract pending");
ok(a1.symbols.includes("EVT_CAUSAL_MARK") && a1.hard === true, "agg symbols/hard");
ok(a2 && a2.kinds.join() === "arbitration" && a2.status === "satisfied" && a2.status_zh === "已满足", "M02→M01 arbitration satisfied");
ok(a3 && a3.count === 2 && a3.kinds.includes("dependency") && a3.kinds.includes("contract"), "M01→M03 aggregates dependency + contract (module inferred for XL-005)");
ok(a3.status === "blocked" && a3.status_zh === "受阻", "blocked wins over pending in aggregate status");
ok(JSON.stringify(a3.symbols) === JSON.stringify(["EVT_X", "EVT_Y"]), "agg symbols dedupe in link order");
ok(!agg.some((a) => a.from_module === "M99" || a.to_module === "M99"), "unknown module link dropped");
ok(!agg.some((a) => a.from_module === "M01" && a.to_module === "M01"), "same-module link dropped");

// ===========================================================================
// 3. Layout: dependency layering, no overlaps, bands, collapse
// ===========================================================================
const layers = app.computeArchLayers(arch.modules, agg);
ok(layers.get("M01") === 0 && layers.get("M02") === 0 && layers.get("M04") === 0, "layer 0 modules");
ok(layers.get("M03") === 1, "dependency edge M01→M03 puts M03 on layer 1; contract/arbitration ignored");
const layout = app.computeArchLayout(arch, { aggEdges: agg });
ok(layout.modules.length === 4 && layout.xintegr.length === 3 && layout.unassigned.length === 4, "layout covers modules + xintegr + unassigned");
ok(JSON.stringify(layout.ordering) === JSON.stringify(["M01", "M02", "M04", "M03"]), "layout order = layer then plan index");
ok(layout.cols === 2, "4 modules → 2 columns");
ok(layout.width === 24 * 2 + 2 * 300 + 28, "world width = padX*2 + cols*cardW + (cols-1)*gapX");
ok(layout.modules[0].h === 138 + 3 * 30 && layout.modules[3].h === 138 + 22, "module heights (expanded rows vs empty collapsed)");
const allRects = [...layout.modules, ...layout.xintegr, ...layout.unassigned];
assertNoOverlaps(layout.modules, "modules");
assertNoOverlaps(layout.xintegr, "xintegr");
assertNoOverlaps(layout.unassigned, "unassigned");
assertNoOverlaps(allRects, "all cards");
for (const r of allRects) {
  ok(r.x >= 0 && r.y >= 0 && r.x + r.w <= layout.width + 0.01 && r.y + r.h <= layout.height + 0.01, `rect within world bounds: ${JSON.stringify(r)}`);
}
const bands = layout.bands;
ok(bands.xintegr && bands.unassigned, "xintegr and unassigned bands exist");
ok(layout.modules.every((r) => r.y + r.h < bands.xintegr.cardsY), "xintegr band sits below all module cards");
ok(bands.unassigned.y > bands.xintegr.y, "unassigned band sits below xintegr band");
const collapsedLayout = app.computeArchLayout(arch, { aggEdges: agg, collapsed: { M01: true } });
const m01Collapsed = collapsedLayout.modules.find((r) => r.module_id === "M01");
ok(m01Collapsed.h === 138 + 22, "collapsed module height shrinks to base + collapsedH");
assertNoOverlaps(collapsedLayout.modules, "collapsed modules");
ok(collapsedLayout.height <= layout.height, "collapsing reduces or keeps world height");
// deterministic + safe on cyclic dependency edges
const cyclic = JSON.parse(JSON.stringify(agg));
cyclic.push({ id: "arch-link-cyc", from_module: "M03", to_module: "M01", kinds: ["dependency"], links: [], symbols: [], hard: true, count: 1, label: "dependency", status: "pending", status_zh: "待联调" });
const cl = app.computeArchLayers(arch.modules, cyclic);
ok(cl.get("M01") >= 0 && cl.get("M03") >= 0 && Number.isFinite(cl.get("M01")) && Number.isFinite(cl.get("M03")), "cyclic dependency does not hang / explode");
const emptyLayout = app.computeArchLayout({ modules: [], xintegr: [], unassigned: [] }, {});
ok(emptyLayout.modules.length === 0 && emptyLayout.width >= 0, "empty arch layout is safe");

// ===========================================================================
// 4. SVG edges: cross-module aggregates + module→XINTEG links
// ===========================================================================
const edges = app.buildArchEdges(arch, layout, agg);
ok(edges.length === 3, "3 aggregate edge geometries");
ok(JSON.stringify(edges.map((e) => e.id).sort()) === JSON.stringify(["arch-link-1", "arch-link-2", "arch-link-3"]), "edge ids");
for (const e of edges) {
  ok(typeof e.path === "string" && /^M\s/.test(e.path) && e.path.includes("C"), `edge ${e.id} cubic path: ${e.path}`);
  ok(Number.isFinite(e.mid.x) && Number.isFinite(e.mid.y), `edge ${e.id} midpoint`);
  ok(e.from === e.agg.from_module && e.to === e.agg.to_module, `edge ${e.id} endpoints`);
}
const xEdges = app.buildArchXEdges(arch, layout);
ok(xEdges.length === 6, "x edges: XINTEG-01→M01/M02 (2) + XINTEG-02→M01/M03 (2) + XINTEG-03→M01/M02 (plan M01 + trigger SYS-002 in M02) (2)");
ok(xEdges.some((e) => e.node_id === "XINTEG-GDD-M01-01" && e.module_id === "M01"), "XINTEG-01 linked from M01");
ok(xEdges.some((e) => e.node_id === "XINTEG-GDD-M01-01" && e.module_id === "M02"), "XINTEG-01 linked from M02");
ok(xEdges.some((e) => e.node_id === "XINTEG-GDD-M01-03" && e.module_id === "M01"), "XINTEG-03 linked from M01");
ok(xEdges.some((e) => e.node_id === "XINTEG-GDD-M01-03" && e.module_id === "M02"), "XINTEG-03 linked from M02 via trigger task SYS-002 (no xedge to M03)");
ok(!xEdges.some((e) => e.node_id === "XINTEG-GDD-M01-03" && e.module_id === "M03"), "XINTEG-03 not linked to unrelated M03");

// ===========================================================================
// 5. buildArchitectureHtml: module cards, task rows, badges, stats, XINTEG, unassigned, edge labels
// ===========================================================================
const html = app.buildArchitectureHtml(arch);
ok(typeof html === "string" && html.length > 5000, "architecture html rendered");
for (const needle of [
  'class="arch-root"',
  'id="arch-canvas-scroll"',
  'id="arch-world"',
  'data-arch-source="llm"',
  'data-arch-edge-filter="all"',
  'data-arch-module="M01"',
  'data-module-state="PARTIAL"',
  'data-arch-progress="33"',
  'data-arch-module="M04"',
  'data-module-state="EMPTY"',
  'data-arch-task="SYS-001"',
  'data-arch-task-state="SUCCEEDED"',
  'data-arch-task-state="RUNNING"',
  'data-arch-task-state="FAILED"',
  'data-arch-task-state="WAITING_VERIFY"',
  'data-arch-task="ART-001"',
  'data-arch-tier="Q1"',
  'data-arch-descoped="1"',
  'data-arch-xintegr="XINTEG-GDD-M01-01 XINTEG-GDD-M01-02 XINTEG-GDD-M01-03"',
  'data-arch-xinteg-card="XINTEG-GDD-M01-01"',
  'data-arch-xinteg-card="XINTEG-GDD-M01-02"',
  'data-arch-xinteg-card="XINTEG-GDD-M01-03"',
  'data-arch-x-state="WAITING_VERIFY"',
  'data-arch-unassigned="TECH-001"',
  'data-arch-unassigned="INTEG-GDD-M01"',
  'data-arch-unassigned="QA-FINAL"',
  'data-arch-unassigned="EXTRA-LIVE"',
  'data-arch-edge="arch-link-1"',
  'data-arch-edge="arch-link-2"',
  'data-arch-edge="arch-link-3"',
  'data-arch-xedge-from="M01"',
  'data-arch-xedge-to="XINTEG-GDD-M01-01"',
  'data-arch-kind="contract"',
  'data-arch-kind="arbitration"',
  'data-arch-kind="dependency/contract"',
  'data-arch-detail="overview"',
  'data-arch-zoom="in"',
  'data-arch-zoom="out"',
  'data-arch-zoom="reset"',
  'data-arch-edge-kind="all"',
  'data-arch-edge-kind="contract"',
  'data-arch-edge-kind="arbitration"',
  'data-arch-edge-kind="dependency"',
]) {
  ok(html.includes(needle), `arch HTML missing ${needle}`);
}
for (const label of ["架构概览", "规划风险", "操作说明", "联调节点", "兼容节点", "执行组", "未入执行组", "Q1·减", "Q2·减", "联调", "待审批提案 1", "已减重", "已完成模块", "规划来源"]) {
  ok(html.includes(label), `arch HTML missing label ${label}`);
}
// stats selectors carry projected numbers
ok(/data-arch-stat="modules">1\/4</.test(html), "stat modules 1/4");
ok(/data-arch-stat="tasks">3\/10</.test(html), "stat tasks 3/10");
ok(/data-arch-stat="xintegr">1\/3</.test(html), "stat xintegr 1/3");
ok(/data-arch-stat="descoped">3</.test(html), "stat descoped 3");
ok(/data-arch-pending="1"/.test(html), "pending proposal chip");
// module card footer: backend group_ids + object group_status must render live group, not "未入执行组"
const m01Card = cardSlice(html, 'data-arch-module="M01"', 'data-arch-module="M02"');
ok(m01Card.includes("组 TG-GDD-M01 · 执行中"), "M01 card shows live execution group");
ok(m01Card.includes("title=\"执行组 TG-GDD-M01-EXTRA\""), "M01 card shows second group (full id in title)");
ok(!m01Card.includes("未入执行组"), "M01 card must not claim 未入执行组");
ok(m01Card.includes("联调 3"), "M01 card shows linked XINTEG count (3)");
const m02Card = cardSlice(html, 'data-arch-module="M02"', 'data-arch-module="M03"');
ok(m02Card.includes("组 TG-GDD-M02") && !m02Card.includes("执行中"), "non-live RELEASED group is shown without 执行中");
const m04Card = cardSlice(html, 'data-arch-module="M04"', 'class="arch-x-card');
ok(m04Card.includes("未入执行组") && m04Card.includes("尚未拆解任务"), "empty module without groups shows 未入执行组 and empty hint");
// edge labels / symbols visible in SVG
for (const label of ["contract", "arbitration", "dependency", "EVT_CAUSAL_MARK", "ST_WATER_CURSE_STAGE", "EVT_X", "EVT_Y"]) {
  ok(html.includes(label), `edge label/symbol ${label} visible`);
}
ok(html.includes("EVT_GHOST") === false, "unknown-module link symbol not drawn");
ok(html.includes("EVT_SUSPICION_OVERFLOW"), "XINTEG symbols visible in HTML (card / edge)");

// edge kind filter: dependency only keeps arch-link-3 (M01→M03); contract keeps 3; arbitration keeps 2
const depHtml = app.buildArchitectureHtml(arch, { edgeKind: "dependency" });
ok(depHtml.includes('data-arch-edge-filter="dependency"') && depHtml.includes('data-arch-edge="arch-link-3"') && !depHtml.includes('data-arch-edge="arch-link-1"'), "dependency filter");
const arbHtml = app.buildArchitectureHtml(arch, { edgeKind: "arbitration" });
ok(arbHtml.includes('data-arch-edge="arch-link-2"') && !arbHtml.includes('data-arch-edge="arch-link-1"'), "arbitration filter");
const contractHtml = app.buildArchitectureHtml(arch, { edgeKind: "contract" });
ok(contractHtml.includes('data-arch-edge="arch-link-1"') && contractHtml.includes('data-arch-edge="arch-link-3"'), "contract filter keeps aggregates containing contract links");
ok(app.buildArchitectureHtml(arch, { edgeKind: "bogus" }).includes('data-arch-edge-filter="all"'), "unknown edge filter falls back to all");

// collapsed module: task rows hidden, collapse button toggles label
const colHtml = app.buildArchitectureHtml(arch, { collapsed: { M01: true } });
const m01Col = cardSlice(colHtml, 'data-arch-module="M01"', 'data-arch-module="M02"');
ok(m01Col.includes("is-collapsed") && m01Col.includes("任务已收起") && !m01Col.includes('data-arch-task="SYS-001"'), "collapsed M01 hides its task rows");
ok(m01Col.includes('aria-label="展开模块 M01 的任务"'), "collapsed module toggle label");

// zoom is clamped and reflected in the static markup
const zoomHtml = app.buildArchitectureHtml(arch, { zoom: 9 });
ok(zoomHtml.includes('id="arch-zoom-label"') && zoomHtml.includes("160%"), "zoom clamped to max 160%");
ok(zoomHtml.includes("transform:scale(1.6)"), "zoom applied to world transform");
const zoomLow = app.buildArchitectureHtml(arch, { zoom: 0.01 });
ok(zoomLow.includes("50%"), "zoom clamped to min 50%");

// ===========================================================================
// 6. Detail panel: overview / module / task / xinteg / link, proposals, checks
// ===========================================================================
const overview = app.buildArchDetailHtml(arch, { focus: null });
ok(overview.includes('data-arch-detail="overview"') && overview.includes("点击模块卡片") && overview.includes("规划风险") && overview.includes("AUD-001 待人工确认"), "overview detail");
ok(overview.includes("按玩法支柱拆为三个核心模块"), "overview shows strategy summary");
const unknownFocus = app.buildArchDetailHtml(arch, { focus: { type: "task", id: "NOPE-404" } });
ok(unknownFocus.includes('data-arch-detail="overview"'), "unknown focus falls back to overview");

const modDetail = app.buildArchDetailHtml(arch, { focus: { type: "module", id: "M01" } });
ok(modDetail.includes('data-arch-detail="module"') && modDetail.includes('data-arch-detail-id="M01"'), "module detail attrs");
for (const needle of ["因果印记", "子母河因果印记与体征隐瞒机制", "模块任务", "SYS-001", "NAR-001", "ART-001", "XINTEG-GDD-M01-01", "因果印记 × 朝议质询：疑心满溢联调", "NAR-002 触发疑心满溢时 SYS-002 状态机同步进入暴露阶段", "跨模块关联", "XL-001", "XL-003", "EVT_CAUSAL_MARK", "EVT_X", "减重提案", "PROP-001", "四档减为两档", "已减重", "执行组 TG-GDD-M01 · 执行中", "SYS-404", "任务记录缺失"]) {
  ok(modDetail.includes(needle), `module detail missing ${needle}`);
}
const modHtmlFocused = app.buildArchitectureHtml(arch, { focus: { type: "module", id: "M01" } });
ok(modHtmlFocused.includes('data-arch-focus="module:M01"'), "focused module html data-arch-focus");
ok(modHtmlFocused.includes("is-selected"), "focused module card gets is-selected");
const m03InM01Focus = cardSlice(modHtmlFocused, 'data-arch-module="M03"', 'data-arch-module="M04"');
ok(m03InM01Focus.includes("is-related"), "M03 related to focused M01 via dependency edge");
const m02InM01Focus = cardSlice(modHtmlFocused, 'data-arch-module="M02"', 'data-arch-module="M03"');
ok(m02InM01Focus.includes("is-related"), "M02 related to focused M01 via contract edge");
const m04InM01Focus = cardSlice(modHtmlFocused, 'data-arch-module="M04"', 'class="arch-x-card');
ok(m04InM01Focus.includes("is-dimmed"), "unrelated M04 is dimmed when focusing M01");

const taskDetail = app.buildArchDetailHtml(arch, { focus: { type: "task", id: "SYS-001" } });
ok(taskDetail.includes('data-arch-detail="task"') && taskDetail.includes('data-arch-detail-id="SYS-001"'), "task detail attrs");
for (const needle of ["子母河因果印记状态机", "执行微步骤", "定义因果印记三阶段枚举与迁移表", "接入回合推进事件并落盘状态", "验收关注点", "印记阶段迁移与 GDD 一致", "状态落盘可回收", "关联边", "XL-002", "XL-003", "XL-004", "因果印记是全链路的态源", "Q3", "完整交付"]) {
  ok(taskDetail.includes(needle), `task detail SYS-001 missing ${needle}`);
}
ok(!taskDetail.includes("XL-001") && !taskDetail.includes("XL-005"), "task detail SYS-001 only lists links incident to SYS-001 (XL-002/003/004/006)");
// NAR-001 has differing micro_steps vs substeps → both sections rendered
const narDetail = app.buildArchDetailHtml(arch, { focus: { type: "task", id: "NAR-001" } });
ok(narDetail.includes("执行微步骤") && narDetail.includes("规划子步骤") && narDetail.includes("接入阶段对白"), "NAR-001 shows both micro_steps and substeps");
// descoped task ART-001: Q1 badge, descoping provenance, pending proposal
const artDetail = app.buildArchDetailHtml(arch, { focus: { type: "task", id: "ART-001" } });
for (const needle of ["ART-001", "Q1", "大幅减重", "减重提案", "PROP-001", "待审批", "四档减为两档", "WAITING_DECISION", "四档纹样绘制"]) {
  ok(artDetail.includes(needle), `task detail ART-001 missing ${needle}`);
}
// xinteg detail
const xDetail = app.buildArchDetailHtml(arch, { focus: { type: "xinteg", id: "XINTEG-GDD-M01-02" } });
ok(xDetail.includes('data-arch-detail="xinteg"') && xDetail.includes('data-arch-detail-id="XINTEG-GDD-M01-02"'), "xinteg detail attrs");
for (const needle of ["声景 × 因果印记：异变阶段听觉联调", "触发任务", "AUD-001", "NAR-001", "联调检查项", "三阶段异变心理独白与音效套件切换同步", "EVT_CURSE_BREAK_SFX", "触发任务相关边", "XL-003", "XL-005", "审核中"]) {
  ok(xDetail.includes(needle), `xinteg detail missing ${needle}`);
}
// link detail by aggregate id and by raw link id
for (const fid of ["arch-link-3", "XL-005"]) {
  const linkDetail = app.buildArchDetailHtml(arch, { focus: { type: "link", id: fid } });
  ok(linkDetail.includes('data-arch-detail="link"'), `link detail (${fid}) attrs`);
  for (const needle of ["跨模块关联", "M01", "M03", "dependency", "contract", "受阻", "XL-003", "XL-005", "EVT_X", "EVT_Y", "声景需消费因果印记阶段", "缺 from_module/to_module 时按任务归属模块反推"]) {
    ok(linkDetail.includes(needle), `link detail (${fid}) missing ${needle}`);
  }
}
const linkHtmlFocused = app.buildArchitectureHtml(arch, { focus: { type: "link", id: "arch-link-3" } });
ok(linkHtmlFocused.includes('data-arch-focus="link:arch-link-3"') && linkHtmlFocused.includes('data-arch-detail-id="arch-link-3"'), "focused link html");
const link1Detail = app.buildArchDetailHtml(arch, { focus: { type: "link", id: "arch-link-1" } });
ok(link1Detail.includes("contract") && link1Detail.includes("待联调") && link1Detail.includes("hard 硬约束") && link1Detail.includes("EVT_CAUSAL_MARK"), "link arch-link-1 detail");
// arbitration constraint surfaces in module detail
ok(modDetail.includes("朝议质询的暴露结算依赖因果印记阶段作为输入") && modDetail.includes("GDD-M01 §4"), "module detail shows arbitration constraint");
// task focus highlights trigger xintegr + related edges
const focusTaskHtml = app.buildArchitectureHtml(arch, { focus: { type: "task", id: "NAR-001" } });
ok(focusTaskHtml.includes('data-arch-focus="task:NAR-001"'), "task focus attr");
ok(focusTaskHtml.includes("is-selected") && focusTaskHtml.includes("is-related"), "task focus selects row and highlights related modules");
const xCardFocused = cardSlice(focusTaskHtml, 'data-arch-xinteg-card="XINTEG-GDD-M01-01"', 'data-arch-xinteg-card="XINTEG-GDD-M01-02"');
ok(xCardFocused.includes("is-selected"), "XINTEG card whose trigger includes the focused task NAR-001 is highlighted (is-selected)");
const focusAudHtml = app.buildArchitectureHtml(arch, { focus: { type: "task", id: "AUD-001" } });
const x02Card = cardSlice(focusAudHtml, 'data-arch-xinteg-card="XINTEG-GDD-M01-02"', 'data-arch-xinteg-card="XINTEG-GDD-M01-03"');
ok(x02Card.includes("is-selected"), "XINTEG-02 selected when its trigger AUD-001 is focused");
const x01Card = cardSlice(focusAudHtml, 'data-arch-xinteg-card="XINTEG-GDD-M01-01"', 'data-arch-xinteg-card="XINTEG-GDD-M01-02"');
ok(!x01Card.includes("is-selected") && x01Card.includes("is-related"), "XINTEG-01 related but not selected when AUD-001 focused");
// xinteg focus marks trigger task rows
const focusXHtml = app.buildArchitectureHtml(arch, { focus: { type: "xinteg", id: "XINTEG-GDD-M01-01" } });
ok(focusXHtml.includes('data-arch-focus="xinteg:XINTEG-GDD-M01-01"'), "xinteg focus attr");
const m01InXFocus = cardSlice(focusXHtml, 'data-arch-module="M01"', 'data-arch-module="M02"');
ok(m01InXFocus.includes("is-selected"), "M01 card selected when its XINTEG focused");
// focusModules set
const fm = app.archFocusModules(arch, agg, xEdges, { type: "module", id: "M01" });
ok(fm instanceof Set && fm.has("M01") && fm.has("M02") && fm.has("M03") && !fm.has("M04"), "archFocusModules(M01) = M01 + neighbours M02/M03");

// ===========================================================================
// 7. Robustness & escaping
// ===========================================================================
const weird = {
  architecture: {
    modules: [
      { module_id: "M01", title: "<img src=x onerror=alert(1)>", state: "BOGUS", task_ids: ["A-1", "MISSING-1"], tasks: [{ task_id: "A-1", title: "<script>alert(2)</script>", state: "RUNNING" }], group_ids: ["G<1>"], group_status: { "G<1>": "DISPATCHED" } },
      { title: "无 id 模块", task_ids: ["B-1"], tasks: [{ task_id: "B-1", title: "B task", state: "PENDING" }] },
      null,
      "garbage",
    ],
    xintegr: [{ node_id: "XINTEG-1", title: "<b>x</b>", module_ids: ["M01", "NO-SUCH"], trigger_task_ids: ["A-1"], checks: ["<i>check</i>"], symbols: ["SYM<1>"], state: "WAITING_VERIFY" }, null, "x"],
    unassigned: [{ task_id: "U-1", title: "<u>u</u>", state: "FAILED" }, null],
    cross_links: [
      { link_id: "L1", from_task: "A-1", to_task: "B-1", kind: "<b>weird</b>", symbols: ["SYM<2>"], status: "nonsense", hard: undefined },
      null,
      { from_task: "A-1", to_task: "NOPE" },
    ],
    tiers: { Q1: { task_ids: ["A-1"], count: 1 } },
    descoping: { proposals: [{ proposal_id: "P1", status: "weird", changes: [{ task_id: "A-1", from_tier: "Q3", to_tier: "Q2", reason: "<em>reason</em>" }] }, null], summary: "oops" },
  },
};
let weirdArch = null;
let weirdHtml = "";
try {
  weirdArch = app.normalizeArchitecture(weird, { tasks: {} });
  weirdHtml = app.buildArchitectureHtml(weirdArch);
} catch (err) {
  assert.fail(`garbage architecture threw: ${err && err.stack ? err.stack : err}`);
}
ok(weirdArch && weirdArch.modules.length === 2, "garbage modules filtered; missing module_id gets fallback id");
ok(weirdArch.modules[0].tasks.length === 2, "missing task_id in module.task_ids becomes MISSING placeholder");
ok(weirdArch.modules[0].tasks[1].state === "MISSING" && weirdArch.modules[0].tasks[1].quality_tier === "Q3", "MISSING placeholder normalized");
ok(weirdArch.modules[0].state === "ACTIVE", "invalid module state falls back to derived state (running task → ACTIVE)");
ok(weirdArch.modules[0].live_groups.includes("G<1>"), "group_ids still work on malformed module");
ok(weirdArch.xintegr.length === 1 && weirdArch.xintegr[0].canonical_module_ids.length === 1, "xintegr keeps resolvable module only");
ok(weirdArch.cross_links.length === 2, "cross links keep both entries with from/to task");
ok(weirdArch.cross_links[0].kind === "<b>weird</b>", "unknown link kind kept as data (maps to 'other' style in UI)");
ok(weirdArch.cross_links[0].status === "unknown", "invalid link status → unknown");
ok(weirdArch.cross_links[0].hard === false, "unknown kind with hard undefined → soft (hard defaults to true only for dependency kind)");
ok(weirdArch.cross_links[1].hard === true, "missing kind defaults to dependency → hard");
ok(weirdArch.cross_links[1].kind === "dependency", "missing kind defaults to dependency");
ok(weirdArch.descoping.proposals[0].status === "pending", "invalid proposal status → pending");
ok(weirdArch.descoping.proposals[0].changes[0].to_tier === "Q2", "proposal change tier normalized");
ok(weirdHtml.includes('class="arch-root"'), "garbage arch still renders a root");
for (const raw of ["<img src=x onerror=alert(1)>", "<script>alert(2)</script>", "<b>x</b>", "<i>check</i>", "<u>u</u>", "SYM<1>", "<em>reason</em>", "<b>weird</b>"]) {
  ok(!weirdHtml.includes(raw), `raw unescaped text leaked into HTML: ${raw}`);
}
ok(weirdHtml.includes("&lt;img src=x onerror=alert(1)&gt;"), "module title escaped");
ok(weirdHtml.includes("&lt;script&gt;alert(2)&lt;/script&gt;"), "task title escaped");
const weirdXDetail = app.buildArchDetailHtml(weirdArch, { focus: { type: "xinteg", id: "XINTEG-1" } });
ok(weirdXDetail.includes("&lt;i&gt;check&lt;/i&gt;") && !weirdXDetail.includes("<i>check</i>"), "xintegr checks escaped in detail");
const weirdLinkDetail = app.buildArchDetailHtml(weirdArch, { focus: { type: "link", id: "L1" } });
ok(weirdLinkDetail.includes('data-arch-detail="link"'), "weird link L1 resolves to its aggregate detail (M01→M02)");
ok(weirdLinkDetail.includes("&lt;b&gt;weird&lt;/b&gt;") && !weirdLinkDetail.includes("<b>weird</b>"), "unknown kind escaped in link detail");
const weirdModDetailEsc = app.buildArchDetailHtml(weirdArch, { focus: { type: "module", id: "M01" } });
ok(weirdModDetailEsc.includes("&lt;em&gt;reason&lt;/em&gt;") && !weirdModDetailEsc.includes("<em>reason</em>"), "proposal change reason escaped in module detail");
const weirdModDetail = app.buildArchDetailHtml(weirdArch, { focus: { type: "module", id: weirdArch.modules[1].module_id } });
ok(weirdModDetail.includes("无 id 模块"), "module without module_id gets fallback id and renders detail");

// totally absent / wrong-typed fields
for (const bogus of [null, undefined, 0, "str", [], { architecture: null }, { architecture: [] }, { architecture: "nope" }, { architecture: { modules: "nope" } }]) {
  ok(app.normalizeArchitecture(bogus, null) === null, `normalizeArchitecture(${JSON.stringify(bogus)}) → null`);
}
const minimal = app.normalizeArchitecture({ architecture: { modules: [{ module_id: "M01", title: "只有标题" }] } }, null);
ok(minimal && minimal.modules.length === 1 && minimal.modules[0].state === "PENDING" && minimal.modules[0].tasks.length === 0, "minimal architecture (no tasks/state/xintegr) normalized (derived state PENDING)");
ok(minimal.descoping.active === false && minimal.stats.descoped_tasks === 0, "minimal architecture descoping inactive");
const minimalHtml = app.buildArchitectureHtml(minimal);
ok(minimalHtml.includes('data-arch-module="M01"') && minimalHtml.includes("未入执行组") && minimalHtml.includes("尚未拆解任务"), "minimal architecture renders");
const minimalDetail = app.buildArchDetailHtml(minimal, { focus: { type: "module", id: "M01" } });
ok(minimalDetail.includes("该模块尚未拆解任务") && minimalDetail.includes("只有标题") && minimalDetail.includes("未入执行组"), "minimal module detail safe");
// no descoping block at all
const noDesc = baseView();
delete noDesc.descoping;
delete noDesc.tiers;
delete noDesc.arbitration;
delete noDesc.risks;
const nd = app.normalizeArchitecture({ architecture: noDesc }, null);
ok(nd && nd.descoping.active === true && nd.descoping.proposals.length === 0 && nd.descoping.descoped_count === 3 && nd.descoping.pending_count === 0, "missing descoping block → proposals empty, active/counts derived from task tiers (3 descoped)");
ok(nd.tiers.Q3.task_ids.length > 0 && nd.tiers.Q1.task_ids.includes("ART-001"), "missing tiers rebuilt from task quality_tier");
ok(app.buildArchitectureHtml(nd).includes("data-arch-module=\"M01\""), "architecture without descoping block renders");
ok(nd.tiers.Q3.count === 6 && nd.tiers.Q2.count === 2 && nd.tiers.Q1.count === 1 && nd.tiers.Q0.count === 0, "missing tiers counts rebuilt from all tasks (6 Q3 + 2 Q2 + 1 Q1)");

// skip-waiver projection: a skipped task counts as done / not running
const skipView = baseView();
skipView.modules[0].tasks[1].skip = { waiver: true, reason: "人工豁免" };
const skipArch = app.normalizeArchitecture({ architecture: skipView }, null);
const skipped = skipArch.modules[0].tasks[1];
ok(skipped.done === true && skipped.skip_waiver === true, "skip waiver marks task done");
ok(skipArch.stats.tasks_done === 4, "stats tasks_done counts waived task");

// legacy deriveTopology / buildTopologyHtml keep working with the new field present in payload
const legacySession = { tasks: {}, groups: {}, ...JSON.parse(JSON.stringify(session)) };
const legacyTopo = app.deriveTopology(legacySession, {}, null);
ok(legacyTopo && Array.isArray(legacyTopo.groups), "deriveTopology unaffected");
ok(app.buildArchitectureHtml(legacyTopo) === "", "derived legacy topology is not treated as arch view");
ok(app.buildTopologyHtml(legacyTopo, {}).includes("暂无"), "legacy topology HTML still renders empty state");

// ===========================================================================
// 8. Optional: real payload produced by backend (test_viz_topology.py passes it)
// ===========================================================================
const payloadArg = process.argv[2];
if (payloadArg && fs.existsSync(payloadArg)) {
  const payload = JSON.parse(fs.readFileSync(payloadArg, "utf8"));
  for (const key of Object.keys(payload || {})) {
    const entry = payload[key];
    if (!entry || !entry.topo || !entry.topo.architecture) continue;
    const realArch = app.normalizeArchitecture(entry.topo, entry.session);
    ok(realArch && realArch.modules.length > 0, `real payload ${key}: normalized`);
    const realHtml = app.buildArchitectureHtml(realArch);
    ok(realHtml.includes('class="arch-root"'), `real payload ${key}: arch html`);
    ok(realHtml.includes('data-arch-module="' + realArch.modules[0].module_id + '"'), `real payload ${key}: first module card`);
    const layoutReal = app.computeArchLayout(realArch, {});
    assertNoOverlaps([...layoutReal.modules, ...layoutReal.xintegr, ...layoutReal.unassigned], `real payload ${key}`);
    for (const mod of realArch.modules) {
      for (const t of mod.tasks) ok(t.task_id && typeof t.state === "string", `real payload ${key}: task ${t.task_id}`);
    }
    ok(realArch.stats.tasks_total >= realArch.modules.reduce((n, m) => n + m.total, 0), `real payload ${key}: stats`);
  }
}

// ===========================================================================
// 9. planning / 旧项目按需补齐模块化 DAG：状态解析、占位 UI、自动触发与轮询状态机
//    GET /topology 兄弟键 planning（不在 architecture 内）：
//      {status, planning, architecture_enabled, can_generate, error, backfill_mode,
//       source, fallback_reason, model, provider, mode, started_at, finished_at}
//    触发：POST /api/projects/{pid}/architecture/plan  body {} 或 {force:true}
// ===========================================================================
function planningObj(extra) {
  return {
    status: "missing",
    planning: false,
    architecture_enabled: true,
    can_generate: true,
    error: null,
    backfill_mode: null,
    source: null,
    fallback_reason: null,
    model: null,
    provider: null,
    mode: null,
    started_at: null,
    finished_at: null,
    ...(extra || {}),
  };
}
const planView = baseView();
const planSession = JSON.parse(JSON.stringify(session));
// v6.1 后端标记：legacy 回填视图 executable=false/backfill=true/backfill_mode=visual_only；真实规划 executable=true。
const exeReadonlyView = { ...planView, backfill: true, executable: false, backfill_mode: "visual_only" };
const exeNormalView = { ...planView, backfill: false, executable: true, backfill_mode: null };
const exeReadonlyArch = app.normalizeArchitecture(readyTopo({ backfill_mode: "visual_only" }, exeReadonlyView), planSession);
ok(exeReadonlyArch.executable === false && exeReadonlyArch.backfill === true && exeReadonlyArch.backfill_mode === "visual_only", "markers: executable=false/backfill carried for legacy backfill view");
ok(app.archIsVisualOnly({ executable: false }, null) === true, "markers: executable=false alone marks read-only diagnostics view");
ok(app.archIsVisualOnly({ executable: true }, planningObj({ status: "ready", backfill_mode: null })) === false, "markers: executable=true normal plan is not read-only");
const exeReadonlyHtml = app.buildArchitectureHtml(exeReadonlyArch, {});
ok(exeReadonlyHtml.includes("arch-readonly-banner") && exeReadonlyHtml.includes('data-arch-readonly="visual_only"'), "markers: executable=false view renders readonly banner");
const exeNormalArch = app.normalizeArchitecture(readyTopo({ backfill_mode: "full" }, exeNormalView), planSession);
ok(exeNormalArch.executable === true && exeNormalArch.backfill !== true && exeNormalArch.backfill_mode === "full", "markers: executable=true view normalizes as normal architecture");
ok(app.resolveArchPlanUi(exeNormalArch, app.normalizePlanning({ status: "ready", planning: false, backfill_mode: "full" }), {}).readonly === false, "markers: executable=true architecture resolves non-readonly");
ok(!app.buildArchitectureHtml(exeNormalArch, { readonly: false }).includes("arch-readonly-banner"), "markers: normal executable architecture has no readonly banner");
const READONLY_TEXT =
  "旧项目在途：模块化 DAG 为只读诊断视图；模块/任务进度取自真实状态，联调检查点尚未接入执行链";
function readyTopo(extraPlanning, viewOverride) {
  return {
    project_id: "proj-demo",
    architecture: viewOverride || planView,
    planning: planningObj({
      status: "ready",
      planning: false,
      can_generate: false,
      architecture_enabled: true,
      backfill_mode: "full",
      source: "llm",
      model: "deepseek-chat",
      provider: "deepseek",
      mode: "on",
      ...(extraPlanning || {}),
    }),
  };
}

// ---- 9.1 normalizePlanning：容错（缺字段 / 未知状态 / 非布尔值） ----
ok(app.normalizePlanning(null) === null, "planning: null → null");
ok(app.normalizePlanning(undefined) === null && app.normalizePlanning("ready") === null && app.normalizePlanning([]) === null, "planning: non-object → null");
const plMissing = app.normalizePlanning({ status: "missing", planning: false, can_generate: true, architecture_enabled: true });
ok(plMissing.status === "missing" && plMissing.planning === false && plMissing.can_generate === true && plMissing.architecture_enabled === true, "planning: missing parsed");
ok(plMissing.error === null && plMissing.backfill_mode === null && plMissing.model === null && plMissing.started_at === null, "planning: absent optional fields → null");
const plPlanning = app.normalizePlanning({
  status: "planning",
  planning: true,
  can_generate: true,
  architecture_enabled: true,
  model: "deepseek-chat",
  provider: "deepseek",
  mode: "on",
  started_at: "2026-12-17T17:00:00",
});
ok(plPlanning.planning === true && plPlanning.status === "planning" && plPlanning.model === "deepseek-chat" && plPlanning.provider === "deepseek" && plPlanning.started_at === "2026-12-17T17:00:00", "planning: planning state with model/provider/started_at");
const plFailed = app.normalizePlanning({ status: "failed", planning: false, can_generate: true, error: "LLM 超时" });
ok(plFailed.status === "failed" && plFailed.planning === false && plFailed.error === "LLM 超时", "planning: failed carries error");
const plReady = app.normalizePlanning({ status: "ready", planning: false, can_generate: false, backfill_mode: "visual_only", source: "llm", model: "m" });
ok(plReady.status === "ready" && plReady.backfill_mode === "visual_only" && plReady.can_generate === false, "planning: ready + backfill_mode=visual_only kept");
const plWeird = app.normalizePlanning({ status: "weird", planning: "yes", can_generate: 1, error: 500, backfill_mode: "nope" });
ok(plWeird.status === "missing" && plWeird.planning === false && plWeird.can_generate === false && plWeird.error === "500" && plWeird.backfill_mode === null, "planning: unknown status→missing; truthy strings/numbers not coerced to booleans");
const plEmpty = app.normalizePlanning({});
ok(plEmpty.status === "missing" && plEmpty.can_generate === false && plEmpty.architecture_enabled === true && plEmpty.planning === false, "planning: {} → missing, cannot generate (never auto-POST on malformed payload)");
ok(app.normalizePlanning({ status: "ready", planning: true }).planning === true, "planning: explicit planning:true honored even if status=ready");

// ---- 9.2 normalizeArchitecture 携带 backfill_mode ----
const planArchReady = app.normalizeArchitecture(readyTopo(), planSession);
ok(planArchReady && planArchReady.backfill_mode === "full", "normalizeArchitecture: backfill_mode=full carried");
ok(app.normalizeArchitecture(readyTopo({ backfill_mode: "visual_only" }), planSession).backfill_mode === "visual_only", "normalizeArchitecture: backfill_mode=visual_only carried");
ok(app.normalizeArchitecture(readyTopo({ backfill_mode: null }), planSession).backfill_mode === "", "normalizeArchitecture: missing backfill_mode → empty string");
ok(app.normalizeArchitecture({ planning: planningObj() }, planSession) === null, "normalizeArchitecture: payload without architecture → null (planning handled separately)");

// ---- 9.3 resolveArchPlanUi：状态 → 视图种类 ----
const plReadyFull = app.normalizePlanning({ status: "ready", planning: false, backfill_mode: "full" });
const uiReady = app.resolveArchPlanUi(planArchReady, plReadyFull, {});
ok(uiReady.kind === "architecture" && uiReady.readonly === false, "ui: architecture + backfill_mode=full → architecture (not readonly)");
const uiReadonly = app.resolveArchPlanUi(app.normalizeArchitecture(readyTopo({ backfill_mode: "visual_only" }), planSession), plReady, {});
ok(uiReadonly.kind === "architecture" && uiReadonly.readonly === true, "ui: architecture + backfill_mode=visual_only → architecture readonly");
const uiLegacy = app.resolveArchPlanUi(null, null, {});
ok(uiLegacy.kind === "legacy", "ui: no architecture + no planning → legacy silent fallback");
const uiAuto = app.resolveArchPlanUi(null, plMissing, {});
ok(uiAuto.kind === "auto" && uiAuto.autoAttempted === false && uiAuto.title === "正在为旧项目生成模块化 DAG…", "ui: missing+can_generate → auto");
const uiAutoAgain = app.resolveArchPlanUi(null, plMissing, { autoAttempted: true });
ok(uiAutoAgain.kind === "auto" && uiAutoAgain.autoAttempted === true && uiAutoAgain.title !== uiAuto.title, "ui: auto already attempted → retrigger wording");
const uiTriggering = app.resolveArchPlanUi(null, plMissing, { inflight: true });
ok(uiTriggering.kind === "triggering" && /正在为旧项目生成模块化 DAG/.test(uiTriggering.title), "ui: POST in flight → triggering");
const uiRetriggering = app.resolveArchPlanUi(null, plFailed, { inflight: true });
ok(uiRetriggering.kind === "triggering" && /正在重新规划模块化 DAG/.test(uiRetriggering.title), "ui: retry POST in flight → retriggering wording");
const uiPlanning = app.resolveArchPlanUi(null, plPlanning, {});
ok(uiPlanning.kind === "planning" && uiPlanning.title === "LLM 架构师正在分析策划案并绘制模块化 DAG…", "ui: planning:true → planning placeholder");
const uiFailed = app.resolveArchPlanUi(null, plFailed, {});
ok(uiFailed.kind === "failed" && uiFailed.error === "LLM 超时" && uiFailed.canRetry === true, "ui: backend failed → failed with error + canRetry");
const uiFailedNoReason = app.resolveArchPlanUi(null, planningObj({ status: "failed", error: "" }), {});
ok(uiFailedNoReason.kind === "failed" && uiFailedNoReason.error === "架构规划失败（未返回具体原因）", "ui: failed without error → fallback reason");
const uiPostError = app.resolveArchPlanUi(null, plPlanning, { error: "Failed to fetch" });
ok(uiPostError.kind === "failed" && uiPostError.error === "Failed to fetch", "ui: frontend POST error takes precedence → failed with message");
const uiLoading = app.resolveArchPlanUi(null, plReady, {});
ok(uiLoading.kind === "loading" && uiLoading.title === "架构规划已完成，正在加载模块化 DAG…", "ui: ready without architecture yet → loading (keep polling)");
const uiDisabled = app.resolveArchPlanUi(null, planningObj({ status: "missing", can_generate: false, architecture_enabled: false, mode: "off" }), {});
ok(uiDisabled.kind === "disabled" && uiDisabled.title === "模块化架构规划未启用（dag_architect.mode=off）", "ui: missing + !can_generate → disabled (old topology + notice)");
const uiEnabledFalse = app.resolveArchPlanUi(null, planningObj({ status: "missing", can_generate: false, architecture_enabled: false }), {});
ok(uiEnabledFalse.kind === "disabled", "ui: missing without can_generate never auto-triggers even if architecture_enabled=false");

// ---- 9.4 占位 / 提示 / 横幅 HTML ----
const hAuto = app.buildArchPlanStateHtml(uiAuto);
ok(hAuto.includes('data-arch-plan-state="auto"') && hAuto.includes("正在为旧项目生成模块化 DAG…"), "html: auto placeholder has state attr + copy");
ok(hAuto.includes("arch-plan-state") && !hAuto.includes("data-arch-plan-retry"), "html: first auto placeholder has no retry button");
ok(hAuto.includes("2.5") || hAuto.includes("每 3 秒") || /每 \d+(\.\d+)? 秒/.test(hAuto), "html: auto placeholder explains polling cadence");
const hAutoAgain = app.buildArchPlanStateHtml(uiAutoAgain);
ok(hAutoAgain.includes('data-arch-plan-retry="auto"') && hAutoAgain.includes("重新触发规划"), "html: already-attempted auto state offers 重新触发规划 button (force:false)");
const hTriggering = app.buildArchPlanStateHtml(uiTriggering);
ok(hTriggering.includes('data-arch-plan-state="triggering"') && hTriggering.includes("arch-plan-spinner"), "html: triggering placeholder has spinner + state attr");
const hPlanning = app.buildArchPlanStateHtml(uiPlanning);
ok(hPlanning.includes('data-arch-plan-state="planning"') && hPlanning.includes("LLM 架构师正在分析策划案并绘制模块化 DAG…"), "html: planning placeholder has copy");
ok(hPlanning.includes("模型 <b>deepseek-chat</b>") && hPlanning.includes("提供方 <b>deepseek</b>") && hPlanning.includes("2026-12-17T17:00:00"), "html: planning placeholder shows model/provider/started_at meta");
ok(!hPlanning.includes("data-arch-plan-retry"), "html: planning placeholder has no retry button (avoid duplicate POST while planning)");
const hFailed = app.buildArchPlanStateHtml(uiFailed);
ok(hFailed.includes('data-arch-plan-state="failed"') && hFailed.includes("重试规划") && hFailed.includes('data-arch-plan-retry="force"'), "html: failed placeholder has error + 重试规划 button (force:true)");
ok(hFailed.includes("LLM 超时") && hFailed.includes("arch-plan-error"), "html: failed placeholder shows planning.error");
ok(!hFailed.includes("arch-plan-spinner"), "html: failed placeholder is not busy");
const hFailedNoReason = app.buildArchPlanStateHtml(uiFailedNoReason);
ok(hFailedNoReason.includes("架构规划失败（未返回具体原因）"), "html: failed without error shows fallback text");
const hLoading = app.buildArchPlanStateHtml(uiLoading);
ok(hLoading.includes('data-arch-plan-state="loading"') && hLoading.includes("架构规划已完成，正在加载模块化 DAG…"), "html: loading placeholder");
const hDisabled = app.buildArchPlanNoticeHtml(uiDisabled);
ok(hDisabled.includes('data-arch-plan-state="disabled"') && hDisabled.includes("模块化架构规划未启用（dag_architect.mode=off）"), "html: disabled notice carries required copy");
ok(hDisabled.includes("arch-plan-notice") && hDisabled.includes("mode=off"), "html: disabled notice includes mode hint");
const hReadonlyBanner = app.buildArchReadonlyBannerHtml();
ok(hReadonlyBanner.includes('data-arch-readonly="visual_only"') && hReadonlyBanner.includes("arch-readonly-banner") && hReadonlyBanner.includes(READONLY_TEXT), "html: readonly banner has required copy + data attr");
const hArchReadonly = app.buildArchitectureHtml(app.normalizeArchitecture(readyTopo({ backfill_mode: "visual_only" }), planSession), {});
ok(hArchReadonly.includes('class="arch-root"') && hArchReadonly.includes('class="arch-readonly-banner"') && hArchReadonly.includes('data-arch-readonly="visual_only"'), "html: visual_only architecture includes readonly banner inside arch root");
ok(hArchReadonly.includes(READONLY_TEXT) && hArchReadonly.includes("arch-stats"), "html: banner has exact required copy and stats remain below it");
ok(hArchReadonly.indexOf("arch-readonly-banner") < hArchReadonly.indexOf("arch-stats"), "html: readonly banner is placed above the stats bar");
const hArchFull = app.buildArchitectureHtml(planArchReady, {});
ok(!hArchFull.includes("arch-readonly-banner") && !hArchFull.includes("data-arch-readonly"), "html: backfill_mode=full architecture has no readonly banner");
ok(app.buildArchitectureHtml(planArchReady, { readonly: true }).includes("arch-readonly-banner"), "html: opts.readonly=true also shows banner");
ok(app.buildArchitectureHtml(planArchReady, { backfillMode: "visual_only" }).includes("arch-readonly-banner"), "html: opts.backfillMode=visual_only also shows banner");
const evilErr = '<img src=x onerror="alert(1)"> & <script>';
const hEvil = app.buildArchPlanStateHtml(app.resolveArchPlanUi(null, planningObj({ status: "failed", error: evilErr }), {}));
ok(!hEvil.includes("<img") && !hEvil.includes("<script>") && hEvil.includes("&lt;img") && hEvil.includes("&lt;script&gt;"), "html: planning.error / model fields escaped (XSS-safe)");
const hEvilMeta = app.buildArchPlanStateHtml(app.resolveArchPlanUi(null, app.normalizePlanning({ status: "planning", planning: true, model: '"><img src=x>', started_at: "<b>x</b>" }), {}));
ok(!hEvilMeta.includes("<img") && !hEvilMeta.includes("<b>x</b>") && hEvilMeta.includes("&lt;img"), "html: planning meta fields escaped (XSS-safe)");

// ===========================================================================
// 10. 浏览器侧 DOM 状态机：假 DOM + 可注入依赖（node 下驱动真实 renderDagView/renderArchitecture）
// ===========================================================================
function makeFakeWrap() {
  const wrap = {
    innerHTML: "",
    classes: new Set(),
    buttons: [],
    classList: {
      add: (c) => wrap.classes.add(c),
      remove: (c) => wrap.classes.delete(c),
      contains: (c) => wrap.classes.has(c),
      has: (c) => wrap.classes.has(c),
      toggle: (c, force) => {
        if (force === undefined) {
          if (wrap.classes.has(c)) wrap.classes.delete(c);
          else wrap.classes.add(c);
        } else if (force) wrap.classes.add(c);
        else wrap.classes.delete(c);
      },
    },
    querySelector: () => null,
    querySelectorAll(sel) {
      if (sel === "[data-arch-plan-retry]") {
        const btns = [];
        const re = /data-arch-plan-retry="(force|auto)"/g;
        let m;
        while ((m = re.exec(wrap.innerHTML))) {
          const mode = m[1];
          const btn = {
            __archPlanBound: false,
            handlers: [],
            getAttribute: (name) => (name === "data-arch-plan-retry" ? mode : null),
            addEventListener: (ev, fn) => {
              if (ev === "click") btn.handlers.push(fn);
            },
            click: () => btn.handlers.forEach((fn) => fn()),
          };
          btns.push(btn);
        }
        wrap.buttons = btns;
        return btns;
      }
      return [];
    },
    addEventListener() {},
    getBoundingClientRect: () => ({ left: 0, top: 0, right: 0, bottom: 0, width: 0, height: 0 }),
    scrollLeft: 0,
    scrollTop: 0,
    scrollWidth: 0,
    clientWidth: 0,
  };
  return wrap;
}
const fakeWrap = makeFakeWrap();
global.document = {
  getElementById: (id) => (id === "dag-canvas-wrap" ? fakeWrap : null),
  querySelectorAll: () => [],
  querySelector: () => null,
  addEventListener() {},
  removeEventListener() {},
  body: { appendChild() {}, addEventListener() {} },
};
global.requestAnimationFrame = () => 0;

const planCtl = {
  timers: new Map(),
  nextTimer: 1,
  posts: [],
  refreshes: 0,
  nextPost: null,
  nextRefresh: null,
  reset() {
    this.timers.clear();
    this.nextTimer = 1;
    this.posts = [];
    this.refreshes = 0;
    this.nextPost = null;
    this.nextRefresh = null;
  },
};
app.archPlanDeps.post = async (url, body) => {
  planCtl.posts.push({ url, body });
  if (typeof planCtl.nextPost === "function") return planCtl.nextPost(url, body);
  return { status: "planning", planning: true, can_generate: true, architecture_enabled: true, model: "deepseek-chat", started_at: "2026-12-17T17:00:00" };
};
app.archPlanDeps.refresh = async () => {
  planCtl.refreshes += 1;
  if (typeof planCtl.nextRefresh === "function") await planCtl.nextRefresh();
};
app.archPlanDeps.setTimer = (fn, ms) => {
  const id = planCtl.nextTimer++;
  planCtl.timers.set(id, { fn, ms });
  return id;
};
app.archPlanDeps.clearTimer = (id) => {
  planCtl.timers.delete(id);
};
const planFlush = async (n = 8) => {
  for (let i = 0; i < n; i++) await new Promise((r) => setImmediate(r));
};
async function runNextPlanTimer() {
  const ids = [...planCtl.timers.keys()].sort((a, b) => a - b);
  if (!ids.length) return false;
  const t = planCtl.timers.get(ids[0]);
  planCtl.timers.delete(ids[0]);
  await t.fn();
  await planFlush();
  return true;
}
function resetPlanDom(patch) {
  fakeWrap.innerHTML = "";
  fakeWrap.classes.clear();
  fakeWrap.buttons = [];
  app.archPlanTestSetContext({
    resetTimers: true,
    projectId: "p-old",
    pid: "p-old",
    topologyMeta: null,
    sessionData: planSession,
    dagViewMode: "architecture",
    planning: null,
    error: null,
    autoAttempted: [],
    inflight: [],
  });
  if (patch) app.archPlanTestSetContext(patch);
}
const CURRENT_ARCH_TAB = 'data-arch-module="M01"';

// ---- 10.1 missing + can_generate：自动 POST 一次（并发去重）→ triggering 占位 → planning 占位 → 轮询就绪 → 架构视图 ----
planCtl.reset();
resetPlanDom({
  topologyMeta: { planning: planningObj({ status: "missing", can_generate: true, architecture_enabled: true }) },
  planning: { status: "missing", can_generate: true, architecture_enabled: true },
});
let resolveAutoPost = null;
planCtl.nextPost = () =>
  new Promise((res) => {
    resolveAutoPost = res;
  });
app.archPlanAfterRefresh("p-old");
app.archPlanAfterRefresh("p-old"); // 模拟并发 refreshSession/事件再次触发
await planFlush();
ok(planCtl.posts.length === 1, "auto: missing+can_generate issues exactly one POST even if refresh fires repeatedly");
ok(planCtl.posts[0].url === "/api/projects/p-old/architecture/plan", "auto: POST url = /api/projects/{pid}/architecture/plan");
ok(planCtl.posts[0].body && planCtl.posts[0].body.force === false, "auto: POST body {force:false}");
ok(fakeWrap.innerHTML.includes('data-arch-plan-state="triggering"') && fakeWrap.innerHTML.includes("正在为旧项目生成模块化 DAG…"), "auto: triggering placeholder rendered while POST is in flight (not old topology)");
ok(!fakeWrap.innerHTML.includes("class=\"arch-root\"") && !fakeWrap.innerHTML.includes("topo-"), "auto: triggering placeholder replaces old topology/arch markup");
ok(fakeWrap.buttons.length === 0 || !fakeWrap.innerHTML.includes("data-arch-plan-retry"), "auto: no retry button while auto POST in flight");
ok(fakeWrap.classes.has("arch-plan-wrap"), "auto: wrap has arch-plan-wrap class for placeholder");
resolveAutoPost({ status: "planning", planning: true, can_generate: true, architecture_enabled: true, model: "deepseek-chat", started_at: "2026-12-17T17:00:00" });
await planFlush(12);
ok(fakeWrap.innerHTML.includes('data-arch-plan-state="planning"') && fakeWrap.innerHTML.includes("LLM 架构师正在分析策划案并绘制模块化 DAG…"), "auto: after POST returns planning:true → planning placeholder");
ok(fakeWrap.innerHTML.includes("deepseek-chat") && fakeWrap.innerHTML.includes("2026-12-17T17:00:00"), "auto: planning placeholder shows model / started_at from POST response");
ok(planCtl.timers.size === 1, "auto: exactly one poll timer scheduled after POST returns planning:true");
ok([...planCtl.timers.values()][0].ms === app.ARCH_PLAN_POLL_MS && app.ARCH_PLAN_POLL_MS === 2500, "auto: poll interval is 2500ms");
// 重复 refresh 不应再次 POST，也不应叠加定时器
app.archPlanAfterRefresh("p-old");
app.archPlanAfterRefresh("p-old");
await planFlush();
ok(planCtl.posts.length === 1, "auto: repeated refreshSession while planning does not POST again");
ok(planCtl.timers.size === 1, "auto: repeated refreshSession does not stack poll timers");
// 切到其他视图后规划完成：不强行改视图，回到架构视图时显示模块化 DAG（状态仍同步）
app.archPlanTestSetContext({ dagViewMode: "topology" });
ok(planCtl.timers.size === 1, "auto: poll continues even if user is viewing legacy topology tab");
app.archPlanTestSetContext({ dagViewMode: "architecture" });
// 一次轮询：refresh 后仍 planning → 继续轮询
planCtl.nextRefresh = async () => {
  app.archPlanTestSetContext({ planning: { status: "planning", planning: true, can_generate: true, architecture_enabled: true } });
};
ok(await runNextPlanTimer(), "auto: poll tick ran");
ok(planCtl.refreshes === 1, "auto: poll tick called refreshSession once");
ok(planCtl.timers.size === 1 && fakeWrap.innerHTML.includes('data-arch-plan-state="planning"'), "auto: still planning → placeholder kept + next poll scheduled");
// 下一次轮询：refresh 返回 ready + architecture → 自动渲染模块化 DAG，停止轮询
planCtl.nextRefresh = async () => {
  const topo = readyTopo({ backfill_mode: "full" });
  app.archPlanTestSetContext({ topologyMeta: topo });
  app.archPlanTestSetContext({ planning: topo.planning });
};
ok(await runNextPlanTimer(), "auto: second poll tick ran");
ok(planCtl.refreshes === 2, "auto: poll refresh count = 2");
ok(fakeWrap.innerHTML.includes('class="arch-root"') && fakeWrap.innerHTML.includes(CURRENT_ARCH_TAB), "auto: ready topology → module-map architecture view rendered automatically");
ok(!fakeWrap.innerHTML.includes("data-arch-plan-state") && !fakeWrap.classList.has("arch-plan-wrap"), "auto: placeholder removed once architecture view is rendered");
ok(fakeWrap.classList.has("arch-wrap"), "auto: arch-wrap class applied");
ok(planCtl.timers.size === 0, "auto: poll stops once architecture is rendered");
app.archPlanAfterRefresh("p-old"); // 真实 refreshSession 尾部也会调用
await planFlush();
ok(planCtl.timers.size === 0 && planCtl.posts.length === 1, "auto: after ready no further timer / POST");
ok(fakeWrap.innerHTML.includes('class="arch-root"') && fakeWrap.innerHTML.includes(CURRENT_ARCH_TAB), "auto: architecture view remains rendered after refresh tail");
ok(!fakeWrap.innerHTML.includes("arch-readonly-banner"), "auto: backfill_mode=full → no readonly banner");

// ---- 10.2 planning:true（进入页面时后台已在规划）→ 占位 + 轮询；无需 POST ----
planCtl.reset();
resetPlanDom({
  topologyMeta: { planning: planningObj({ status: "planning", planning: true, can_generate: true, architecture_enabled: true, model: "deepseek-reasoner", started_at: "2026-12-17T17:05:00" }) },
  planning: { status: "planning", planning: true, can_generate: true, architecture_enabled: true, model: "deepseek-reasoner", started_at: "2026-12-17T17:05:00" },
});
app.renderDagView();
ok(fakeWrap.innerHTML.includes('data-arch-plan-state="planning"') && fakeWrap.innerHTML.includes("deepseek-reasoner"), "planning: existing planning state shows placeholder (no old topology flash)");
app.archPlanAfterRefresh("p-old");
await planFlush();
ok(planCtl.posts.length === 0, "planning: no POST when backend already planning");
ok(planCtl.timers.size === 1, "planning: poll timer scheduled");
app.archPlanAfterRefresh("p-old");
await planFlush();
ok(planCtl.timers.size === 1, "planning: repeated refresh does not stack timers");

// ---- 10.3 failed：错误 + 重试按钮 → 点击 POST {force:true} → planning 占位 → 轮询；轮询得到 failed 时再次显示错误并停止 ----
planCtl.reset();
resetPlanDom({
  topologyMeta: { planning: planningObj({ status: "failed", can_generate: true, architecture_enabled: true, error: "LLM 超时 (timeout 60s)" }) },
  planning: { status: "failed", can_generate: true, architecture_enabled: true, error: "LLM 超时 (timeout 60s)" },
});
app.renderDagView();
ok(fakeWrap.innerHTML.includes('data-arch-plan-state="failed"'), "failed: placeholder kind=failed");
ok(fakeWrap.innerHTML.includes("LLM 超时 (timeout 60s)") && fakeWrap.innerHTML.includes("重试规划"), "failed: error text + 重试规划 button visible");
ok(fakeWrap.buttons.length === 1 && fakeWrap.buttons[0].getAttribute("data-arch-plan-retry") === "force", "failed: retry button bound with data-arch-plan-retry=force");
ok(planCtl.timers.size === 0 && planCtl.posts.length === 0, "failed: no polling / no POST before user retries");
planCtl.nextPost = async () => ({ status: "planning", planning: true, can_generate: true, architecture_enabled: true, model: "deepseek-chat", started_at: "2026-12-17T17:10:00" });
fakeWrap.buttons[0].click();
await planFlush(12);
ok(planCtl.posts.length === 1 && planCtl.posts[0].url === "/api/projects/p-old/architecture/plan", "retry: click → POST /architecture/plan");
ok(planCtl.posts[0].body && planCtl.posts[0].body.force === true, "retry: click posts {force:true}");
ok(fakeWrap.innerHTML.includes('data-arch-plan-state="planning"') && fakeWrap.innerHTML.includes("LLM 架构师正在分析策划案并绘制模块化 DAG…"), "retry: planning placeholder shown after retry accepted");
ok(fakeWrap.innerHTML.includes("deepseek-chat") && fakeWrap.innerHTML.includes("2026-12-17T17:10:00"), "retry: planning meta reflects retry response");
ok(planCtl.timers.size === 1, "retry: polling resumes after retry accepted");
// 轮询遇到 failed：显示错误并停止轮询（不自动再次 POST）
planCtl.nextRefresh = async () => {
  const topo = { planning: planningObj({ status: "failed", can_generate: true, architecture_enabled: true, error: "LLM 返回非法 JSON" }) };
  app.archPlanTestSetContext({ topologyMeta: topo });
  app.archPlanTestSetContext({ planning: topo.planning });
};
ok(await runNextPlanTimer(), "retry: poll tick ran and hit failed");
ok(fakeWrap.innerHTML.includes('data-arch-plan-state="failed"') && fakeWrap.innerHTML.includes("LLM 返回非法 JSON"), "retry: failed poll result renders error placeholder");
ok(fakeWrap.innerHTML.includes('data-arch-plan-retry="force"'), "retry: retry button available again after failed");
ok(planCtl.timers.size === 0, "retry: polling stops after failed status");
ok(planCtl.posts.length === 1, "retry: failed poll does not auto-POST again");
await planFlush();
ok(planCtl.posts.length === 1, "retry: no auto-POST after failed");

// ---- 10.4 POST 网络错误：显示错误 + 可重试；旧项目不会卡在 loading ----
planCtl.reset();
resetPlanDom({
  topologyMeta: { planning: planningObj({ status: "missing", can_generate: true, architecture_enabled: true }) },
  planning: { status: "missing", can_generate: true, architecture_enabled: true },
});
planCtl.nextPost = async () => {
  throw new Error("Failed to fetch /architecture/plan");
};
app.archPlanAfterRefresh("p-old");
await planFlush(12);
ok(planCtl.posts.length === 1, "post-error: auto POST attempted once");
ok(fakeWrap.innerHTML.includes('data-arch-plan-state="failed"') && fakeWrap.innerHTML.includes("Failed to fetch /architecture/plan"), "post-error: failed placeholder shows thrown error message");
ok(fakeWrap.innerHTML.includes('data-arch-plan-retry="force"'), "post-error: retry button available");
ok(planCtl.timers.size === 0, "post-error: no polling left behind");
// 用户点重试（这次成功）
planCtl.nextPost = async () => ({ status: "planning", planning: true, can_generate: true, architecture_enabled: true });
fakeWrap.buttons[0].click();
await planFlush(12);
ok(planCtl.posts.length === 2 && planCtl.posts[1].body.force === true, "post-error: retry click posts {force:true}");
ok(fakeWrap.innerHTML.includes('data-arch-plan-state="planning"') && planCtl.timers.size === 1, "post-error: retry recovers into planning placeholder + polling");

// ---- 10.5 POST 立即返回 ready：不轮询空等，立刻 refresh 取 architecture 并渲染 ----
planCtl.reset();
resetPlanDom({
  topologyMeta: { planning: planningObj({ status: "missing", can_generate: true, architecture_enabled: true }) },
  planning: { status: "missing", can_generate: true, architecture_enabled: true },
});
const readyNowTopo = readyTopo({ backfill_mode: "full" });
planCtl.nextPost = async () => ({
  status: "ready",
  planning: false,
  can_generate: false,
  architecture_enabled: true,
  backfill_mode: "full",
  source: "llm",
  model: "deepseek-chat",
  provider: "deepseek",
  mode: "on",
  started_at: "2026-12-17T17:12:00",
  finished_at: "2026-12-17T17:12:03",
});
planCtl.nextRefresh = async () => {
  app.archPlanTestSetContext({ topologyMeta: readyNowTopo });
  app.archPlanTestSetContext({ planning: readyNowTopo.planning });
};
app.archPlanAfterRefresh("p-old");
await planFlush(16);
ok(planCtl.posts.length === 1 && planCtl.refreshes === 1, "fast-ready: POST then immediate refresh (no empty poll wait)");
ok(fakeWrap.innerHTML.includes('class="arch-root"') && fakeWrap.innerHTML.includes(CURRENT_ARCH_TAB), "fast-ready: architecture view rendered right after POST returns ready");
ok(planCtl.timers.size === 0, "fast-ready: no leftover poll timer");

// ---- 10.6 ready + backfill_mode=visual_only：不自动 POST；架构视图顶部只读横幅；无占位 ----
planCtl.reset();
resetPlanDom();
const visualTopo = readyTopo({ backfill_mode: "visual_only", source: "llm", model: "deepseek-chat" });
app.archPlanTestSetContext({ topologyMeta: visualTopo });
app.archPlanTestSetContext({ planning: visualTopo.planning });
app.archPlanAfterRefresh("p-old");
await planFlush();
app.renderDagView();
ok(planCtl.posts.length === 0 && planCtl.timers.size === 0, "visual_only: no POST / no polling");
ok(fakeWrap.innerHTML.includes('class="arch-root"') && fakeWrap.innerHTML.includes(CURRENT_ARCH_TAB), "visual_only: architecture DAG rendered");
ok(fakeWrap.innerHTML.includes('class="arch-readonly-banner"') && fakeWrap.innerHTML.includes('data-arch-readonly="visual_only"'), "visual_only: readonly banner present");
ok(fakeWrap.innerHTML.includes(READONLY_TEXT), "visual_only: banner shows exact copy");
ok(!fakeWrap.innerHTML.includes('data-arch-plan-state="') && fakeWrap.classList.has("arch-wrap") && !fakeWrap.classList.has("arch-plan-wrap"), "visual_only: no planning placeholder; arch-wrap applied");
ok(fakeWrap.innerHTML.includes("arch-stats") && fakeWrap.innerHTML.includes(CURRENT_ARCH_TAB), "visual_only: stats + module cards still rendered beneath banner");

// ---- 10.7 missing + can_generate=false：回退旧拓扑 + 提示条，不 POST ----
planCtl.reset();
resetPlanDom();
const offTopo = { project_id: "p-old", planning: planningObj({ status: "missing", can_generate: false, architecture_enabled: false, mode: "off" }) };
app.archPlanTestSetContext({ topologyMeta: offTopo });
app.archPlanTestSetContext({ planning: offTopo.planning });
app.archPlanAfterRefresh("p-old");
await planFlush();
app.renderDagView();
ok(planCtl.posts.length === 0 && planCtl.timers.size === 0, "disabled: no POST / no polling");
ok(fakeWrap.innerHTML.includes('class="arch-plan-notice"') && fakeWrap.innerHTML.includes('data-arch-plan-state="disabled"'), "disabled: notice shown");
ok(fakeWrap.innerHTML.includes("模块化架构规划未启用（dag_architect.mode=off）"), "disabled: notice has required copy");
ok(fakeWrap.innerHTML.includes("topo-"), "disabled: legacy topology markup rendered as fallback");
ok(fakeWrap.innerHTML.indexOf("arch-plan-notice") < fakeWrap.innerHTML.indexOf("topo-"), "disabled: notice placed before legacy topology");
ok(!fakeWrap.innerHTML.includes('class="arch-root"'), "disabled: no architecture root");
ok(!fakeWrap.classList.has("arch-plan-wrap"), "disabled: notice path does not use placeholder wrap class");

// ---- 10.8 旧后端（/topology 无 planning 键）：保持旧行为，静默回退旧拓扑 ----
planCtl.reset();
resetPlanDom();
app.archPlanTestSetContext({ topologyMeta: null, planning: null });
app.archPlanAfterRefresh("p-old");
await planFlush();
app.renderDagView();
ok(planCtl.posts.length === 0 && planCtl.timers.size === 0, "legacy: no POST / no polling without planning");
ok(fakeWrap.innerHTML.includes("topo-"), "legacy: old topology rendered");
ok(!fakeWrap.innerHTML.includes("arch-plan-notice") && !fakeWrap.innerHTML.includes('data-arch-plan-state="') && !fakeWrap.innerHTML.includes('class="arch-root"'), "legacy: no placeholder / notice (silent fallback preserved)");
ok(!fakeWrap.classList.has("arch-plan-wrap") && !fakeWrap.classList.has("arch-wrap"), "legacy: no arch classes on wrap");

// ---- 10.9 切项目隔离：旧项目的轮询被清理，旧 pid 的 auto POST/重试被拒绝 ----
planCtl.reset();
resetPlanDom({
  topologyMeta: { planning: planningObj({ status: "planning", planning: true, can_generate: true, architecture_enabled: true }) },
  planning: { status: "planning", planning: true, can_generate: true, architecture_enabled: true },
});
app.archPlanAfterRefresh("p-old");
await planFlush();
ok(planCtl.timers.size === 1, "switch: p-old polling scheduled");
app.archPlanActivateProject("p-new");
ok(planCtl.timers.size === 0, "switch: activating another project clears old poll timer");
app.archPlanTestSetContext({ projectId: "p-new", pid: "p-new" });
app.archPlanAfterRefresh("p-old");
const staleRetry = app.archPlanRetry("p-old", true);
await planFlush();
ok(staleRetry === null && planCtl.posts.length === 0, "switch: stale pid auto-trigger/retry rejected (no POST for old project)");
ok(planCtl.timers.size === 0, "switch: stale pid does not schedule timers");
// 新项目独立自动触发
app.archPlanTestSetContext({
  topologyMeta: { planning: planningObj({ status: "missing", can_generate: true, architecture_enabled: true }) },
  planning: { status: "missing", can_generate: true, architecture_enabled: true },
  autoAttempted: [],
  inflight: [],
});
app.archPlanAfterRefresh("p-new");
await planFlush(12);
ok(planCtl.posts.length === 1 && planCtl.posts[0].url === "/api/projects/p-new/architecture/plan", "switch: new project triggers its own POST");
ok(planCtl.timers.size === 1, "switch: new project polling scheduled independently");
// 新项目回到旧项目：旧项目的 autoAttempted 仍保留 → 不再自动 POST（除非用户点重新触发）
planCtl.reset();
resetPlanDom();
app.archPlanTestSetContext({ topologyMeta: null, planning: null });
app.archPlanTestSetContext({ projectId: "p-old2", pid: "p-old2", autoAttempted: ["p-old2"], inflight: [] });
app.archPlanTestSetContext({
  topologyMeta: { planning: planningObj({ status: "missing", can_generate: true, architecture_enabled: true }) },
  planning: { status: "missing", can_generate: true, architecture_enabled: true },
});
app.archPlanAfterRefresh("p-old2");
await planFlush(12);
app.renderDagView(); // 真实浏览器里 refreshSession 末尾的 renderAll() 会做同样的渲染
ok(planCtl.posts.length === 0, "switch: previously auto-attempted project is not auto-POSTed again on revisit");
ok(fakeWrap.innerHTML.includes('data-arch-plan-retry="auto"') && fakeWrap.innerHTML.includes("重新触发规划"), "switch: revisit shows 重新触发规划 button for manual retrigger");
ok(planCtl.timers.size === 1, "switch: revisit with prior auto attempt falls back to polling (no duplicate POST)");
fakeWrap.buttons[0].click();
await planFlush(12);
ok(planCtl.posts.length === 1 && planCtl.posts[0].body.force === false, "switch: manual 重新触发规划 posts {force:false}");

// ---- 10.10 轮询安全上限：持续 planning 不会无限轮询（超时 → 失败占位 + 重试按钮） ----
planCtl.reset();
resetPlanDom({
  topologyMeta: { planning: planningObj({ status: "planning", planning: true, can_generate: true, architecture_enabled: true }) },
  planning: { status: "planning", planning: true, can_generate: true, architecture_enabled: true },
});
app.archPlanAfterRefresh("p-old");
await planFlush();
let guard = 0;
while (planCtl.timers.size && guard < 300) {
  await runNextPlanTimer();
  guard += 1;
}
ok(guard >= 2 && guard <= 260, "timeout: polling bounded by ARCH_PLAN_POLL_MAX_TICKS");
ok(planCtl.timers.size === 0, "timeout: poll timer cleared at safety limit");
ok(fakeWrap.innerHTML.includes('data-arch-plan-state="failed"') && fakeWrap.innerHTML.includes("架构规划等待超时，请点击重试"), "timeout: failed placeholder explains timeout");
ok(fakeWrap.innerHTML.includes('data-arch-plan-retry="force"'), "timeout: retry button available after timeout");
ok(guard === app.ARCH_PLAN_POLL_MAX_TICKS + 1 && planCtl.refreshes === guard - 1 && app.ARCH_PLAN_POLL_MAX_TICKS === 240, "timeout: one refresh per effective poll tick; final guard tick trips the safety limit before refreshing");

// ===========================================================================
// 11. v6.2 四阶段泳道（模块 × 四阶段）与架构视图顺序投影
// ===========================================================================
ok(app.phaseStageOf({ kind: "TECH" }) === "DEV_STAGE_1", "phaseStageOf: TECH → 工程搭建");
ok(app.phaseStageOf({ kind: "SYS" }) === "DEV_STAGE_2", "phaseStageOf: SYS → 并行制作");
ok(app.phaseStageOf({ kind: "INTEG" }) === "DEV_STAGE_3", "phaseStageOf: INTEG → 模块整合");
ok(app.phaseStageOf({ kind: "QA_FINAL" }) === "DEV_STAGE_4", "phaseStageOf: QA_FINAL → 终验发布");
ok(app.phaseStageOf({ kind: "XINTEG", task_id: "XINTEG-1" }) === "DEV_STAGE_3", "phaseStageOf: XINTEG → 模块整合");
ok(app.phaseStageOf({ kind: "SYS", dev_stage: "DEV_STAGE_1" }) === "DEV_STAGE_1", "phaseStageOf: explicit dev_stage wins");

const phaseHtml = app.buildPhaseSwimlaneHtml(arch, {});
ok(typeof phaseHtml === "string" && phaseHtml.includes('data-phase-root="1"'), "phase: renders phase root");
const phaseLaneCount = (phaseHtml.match(/data-phase-lane="/g) || []).length;
ok(phaseLaneCount === arch.modules.length, `phase: one lane per module (${phaseLaneCount})`);
const phaseTaskIds = [...phaseHtml.matchAll(/data-phase-task="([^"]+)"/g)].map((m) => m[1]);
const phaseExpectedIds = arch.modules.flatMap((m) => m.tasks.map((t) => t.task_id)).sort();
ok(JSON.stringify([...phaseTaskIds].sort()) === JSON.stringify(phaseExpectedIds), "phase: every module task appears exactly once in lanes");
ok(phaseTaskIds.length === new Set(phaseTaskIds).size, "phase: no duplicated task card");
ok(!phaseHtml.includes("负责模块") && !phaseHtml.includes("role-col"), "phase: no old 6-role column layout");
const stageHeadOrder = ["DEV_STAGE_1", "DEV_STAGE_2", "DEV_STAGE_3", "DEV_STAGE_4"].map((s) => phaseHtml.indexOf(`data-phase-stage-head="${s}"`));
ok(stageHeadOrder.every((n, i) => n > 0 && (i === 0 || n > stageHeadOrder[i - 1])), "phase: four stage headers in order");
for (const m of arch.modules) {
  for (const t of m.tasks) {
    const st = app.phaseStageOf(t);
    const needle = `data-phase-task="${t.task_id}" data-phase-task-state="${t.state}" data-phase-task-stage="${st}"`;
    ok(phaseHtml.includes(needle), `phase: ${t.task_id} placed in its dev stage (${st})`);
  }
}
ok(phaseHtml.includes("data-phase-task-stage=\"DEV_STAGE_2\""), "phase: fixture tasks rendered in their DEV_STAGE_2 column");
const spreadArch = JSON.parse(JSON.stringify(arch));
const spreadTasks = spreadArch.modules[0].tasks;
spreadTasks[0].dev_stage = "DEV_STAGE_1";
spreadTasks[1].dev_stage = "DEV_STAGE_3";
spreadTasks[2].dev_stage = "DEV_STAGE_4";
const spreadHtml = app.buildPhaseSwimlaneHtml(spreadArch, {});
ok(["DEV_STAGE_1", "DEV_STAGE_2", "DEV_STAGE_3", "DEV_STAGE_4"].every((st) => spreadHtml.includes(`data-phase-task-stage="${st}"`)), "phase: tasks can occupy all four stage columns");
ok(phaseHtml.includes("phase-matrix-table") && phaseHtml.includes("模块关联矩阵"), "phase: module relation matrix present");
const phasePairs = app.phaseLinkIndex(arch);
const matrixButtons = (phaseHtml.match(/data-phase-matrix-from="/g) || []).length;
ok(matrixButtons === phasePairs.size, `phase: matrix shows every linked module pair (${matrixButtons}/${phasePairs.size})`);
ok(/data-phase-matrix-from="M01" data-phase-matrix-to="M02"[^>]*>.*?C1/.test(phaseHtml), "phase: matrix M01→M02 shows contract C1");
ok(/data-phase-matrix-from="M02" data-phase-matrix-to="M01"[^>]*>.*?A1/.test(phaseHtml), "phase: matrix M02→M01 shows arbitration A1");
ok(/data-phase-matrix-from="M01" data-phase-matrix-to="M03"[^>]*>.*?D1/.test(phaseHtml), "phase: matrix M01→M03 shows hard dependency D1");
ok(/data-phase-matrix-from="M01" data-phase-matrix-to="M03"[^>]*>.*?C1/.test(phaseHtml), "phase: matrix M01→M03 also shows contract C1 (multi-kind pair)");
const depFiltered = app.buildPhaseSwimlaneHtml(arch, { edgeKind: "dependency" });
ok(!depFiltered.includes('data-phase-matrix-from="M01" data-phase-matrix-to="M02"'), "phase: dependency filter hides contract-only pair");
ok(depFiltered.includes('data-phase-matrix-from="M01" data-phase-matrix-to="M03"'), "phase: dependency filter keeps hard dependency pair");
ok(phaseHtml.includes("phase-rel-chip") && phaseHtml.includes("phase-rel-label") && phaseHtml.includes("前置"), "phase: lane header shows predecessor/downstream relations");
ok(phaseHtml.includes("phase-lane-x") && phaseHtml.includes("XINTEG-GDD-M01-01"), "phase: lane header shows related integration checkpoints");
ok(phaseHtml.includes("phase-side-band") && phaseHtml.includes("data-phase-xinteg="), "phase: integration checkpoint band present");
ok(phaseHtml.includes("data-phase-unassigned=") && phaseHtml.includes("基础工程 / 终验 / 兼容任务"), "phase: legacy unassigned tasks shown in side band");
const someSeqTask = arch.modules.flatMap((m) => m.tasks).find((t) => Number.isFinite(t.seq) && t.seq > 0);
ok(Boolean(someSeqTask) && phaseHtml.includes(`>#${someSeqTask.seq}<`), "phase: task cards show module-local order batch #seq");
ok(phaseHtml.includes("arch-order-chip") && /W\d+/.test(phaseHtml), "phase: lane header shows wave/order chip");
ok(phaseHtml.includes("前置") && phaseHtml.includes("下游") && phaseHtml.includes("关联 "), "phase: lane header has explicit predecessor/downstream/link-count labels");
const m03Start = phaseHtml.indexOf('data-phase-lane="M03"');
const m03Lane = phaseHtml.slice(m03Start, m03Start + 9000);
ok(m03Lane.includes('data-phase-module="M01"') && m03Lane.includes("前置"), "phase: M03 lane lists M01 as predecessor");

const phaseModuleFocus = app.buildPhaseSwimlaneHtml(arch, { focus: { type: "module", id: "M01" } });
ok(/class="phase-lane is-selected" data-phase-lane="M01"/.test(phaseModuleFocus), "phase: module focus highlights lane");
ok(phaseModuleFocus.includes("phase-detail-slot") && phaseModuleFocus.includes('data-arch-detail="module"') && phaseModuleFocus.includes("执行顺序与模块关联"), "phase: module focus renders detail panel");
const focusTask = arch.modules[0].tasks[0];
const phaseTaskFocus = app.buildPhaseSwimlaneHtml(arch, { focus: { type: "task", id: focusTask.task_id } });
ok(new RegExp(`class="phase-task [^"]*is-selected[^"]*" data-phase-task="${focusTask.task_id}"`).test(phaseTaskFocus), "phase: task focus highlights task card");
const focusX = arch.xintegr[0];
const phaseXFocus = app.buildPhaseSwimlaneHtml(arch, { focus: { type: "xinteg", id: focusX.node_id } });
ok(new RegExp(`class="phase-x-card [^"]*is-selected[^"]*" data-phase-xinteg="${focusX.node_id}"`).test(phaseXFocus), "phase: integration focus highlights checkpoint card");
ok(phaseXFocus.includes("phase-x-title") && phaseXFocus.includes("触发任务"), "phase: integration card/detail shows triggers");

const phaseReadonly = app.buildPhaseSwimlaneHtml({ ...arch, backfill: true, executable: false, backfill_mode: "visual_only" }, {});
ok(phaseReadonly.includes("arch-readonly-banner") && phaseReadonly.includes("只读诊断视图"), "phase: readonly backfill topology shows read-only banner");
ok(!phaseHtml.includes("arch-readonly-banner"), "phase: live (non-backfill) topology has no read-only banner");
ok(app.buildPhaseSwimlaneHtml({}, {}) === "" && app.buildPhaseSwimlaneHtml(null) === "" && app.buildPhaseSwimlaneHtml({ schema_version: "project-topology/v1", modules: [] }) === "", "phase: empty/legacy input returns empty string");

const indexHtmlText = fs.readFileSync(new URL("../frontend/index.html", import.meta.url), "utf8");
ok(indexHtmlText.includes("workflow_dag.js") && indexHtmlText.includes('id="btn-open-arch-standalone"'), "index: unified workflow_dag + single full-screen canvas button present");
ok(!indexHtmlText.includes('data-dag-view="topology"') && !indexHtmlText.includes("模块脉络"), "index: old 模块脉络 button removed");
ok(!indexHtmlText.includes('data-dag-view="swimlane"') && !indexHtmlText.includes("四阶段泳道"), "index: four-stage swimlane removed in favor of unified workflow view");
const cssText = fs.readFileSync(new URL("../frontend/styles.css", import.meta.url), "utf8");
ok(cssText.includes(".phase-lane-grid") && cssText.includes(".phase-board-scroll") && cssText.includes(".phase-matrix-table"), "css: phase swimlane/matrix styles present");
ok(cssText.includes("body.in-studio .phase-main") && cssText.includes("grid-template-columns: 184px repeat(4, minmax(150px, 1fr))") && cssText.includes(".phase-main { align-items: flex-start; flex-direction: column; }"), "css: studio stacking + 4-stage grid");

if (process.env.ARCH_DEBUG) {
  const txt = (h) => String(h).replace(/<[^>]+>/g, " ").replace(/\s+/g, " ").trim();
  const dbg = {
    stats: arch.stats,
    xintegr: arch.xintegr.map((x) => [x.node_id, x.canonical_module_ids, x.total, x.done, x.running]),
    moduleXi: arch.modules.map((m) => [m.module_id, m.xintegr_ids, m.groups, m.live_groups]),
    xEdges: xEdges.map((e) => [e.node_id, e.module_id]),
    xAttr: (html.match(/data-arch-xintegr="[^"]*"/g) || []).slice(0, 4),
    kinds: (html.match(/data-arch-kind="[^"]*"/g) || []).slice(0, 6),
    m02: txt(m02Card),
    m01col: m01Col.slice(0, 900),
    modDetail: txt(modDetail),
    m03Focus: m03InM01Focus.slice(0, 260),
    m04Focus: m04InM01Focus.slice(0, 260),
    sys1Detail: txt(taskDetail),
    artDetail: txt(artDetail),
    xFocusCard: xCardFocused.slice(0, 400),
    weirdArch: { modules: weirdArch.modules.map((m) => [m.module_id, m.state, m.tasks.map((t) => [t.task_id, t.state])]), links: weirdArch.cross_links.map((l) => [l.link_id, l.kind, l.status, l.hard]), proposals: weirdArch.descoping.proposals.map((p) => [p.proposal_id, p.status]) },
    weirdXDetail: txt(weirdXDetail),
    weirdLinkDetail: txt(weirdLinkDetail),
    minimal: { mod: minimal.modules.map((m) => [m.module_id, m.state, m.tasks.length]), desc: minimal.descoping, stats: minimal.stats },
    minimalDetail: txt(minimalDetail),
    nd: { active: nd.descoping.active, count: nd.descoping.descoped_count, pending: nd.descoping.pending_count, proposals: nd.descoping.proposals.length, q: Object.keys(nd.tiers).map((k) => [k, nd.tiers[k].count, nd.tiers[k].task_ids.length]) },
  };
  console.error(JSON.stringify(dbg, null, 1));
}
if (failures.length) {
  console.error(`arch_viz_frontend_FAILED (${failures.length} failed / ${checks} checks)`);
  process.exitCode = 1;
} else {
  console.log(`arch_viz_frontend_ok (${checks} checks)`);
}
