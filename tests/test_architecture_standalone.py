"""Standalone Architecture Canvas route & frontend logic tests."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import unittest

from orchestrator.server import STATIC_MAP


REPO_ROOT = Path(__file__).resolve().parent.parent


class TestStandaloneArchitectureCanvas(unittest.TestCase):
    def test_static_routes_and_assets_exist(self) -> None:
        for route, fname in (
            ("/architecture", "architecture.html"),
            ("/architecture/", "architecture.html"),
            ("/architecture.html", "architecture.html"),
            ("/architecture.css", "architecture.css"),
            ("/architecture.js", "architecture.js"),
            ("/workflow_dag.js", "workflow_dag.js"),
        ):
            self.assertEqual(STATIC_MAP.get(route), fname)
            self.assertTrue((REPO_ROOT / "frontend" / fname).is_file(), f"missing frontend/{fname}")

        html = (REPO_ROOT / "frontend" / "architecture.html").read_text(encoding="utf-8")
        self.assertIn("architecture.css", html)
        self.assertIn("architecture.js", html)
        self.assertIn("workflow_dag.js", html)
        self.assertIn('id="arch-drawer"', html)

        orch_html = (REPO_ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="btn-open-arch-standalone"', orch_html)
        self.assertIn("architecture.html", orch_html)

    def test_studio_redirect_route_defined(self) -> None:
        src = (REPO_ROOT / "studio" / "server.py").read_text(encoding="utf-8")
        self.assertIn('if path in {"/architecture", "/architecture/"}:', src)
        self.assertIn('"/orchestrator/architecture.html"', src)

    def test_architecture_js_layout_orthogonal_routing_and_chinese_labels(self) -> None:
        script = r"""
const assert = require("node:assert/strict");
const archMod = require("./frontend/architecture.js");

const topo = {
  architecture: {
    project_id: "demo-arch",
    spec_version: "v1.0.0",
    source: "llm",
    strategy_summary: "按核心玩法拆分三模块",
    risks: [{ summary: "节奏偏慢", mitigation: "缩短前奏时长" }],
    modules: [
      {
        module_id: "M01",
        title: "核心循环",
        state: "ACTIVE",
        core: true,
        priority: "P0",
        wave: 0,
        order: 1,
        tasks: [
          { task_id: "SYS-001", title: "主循环状态机", kind: "SYS", state: "SUCCEEDED", done: true },
          { task_id: "NAR-001", title: "开场对话", kind: "NAR", state: "RUNNING" },
        ],
      },
      {
        module_id: "M02",
        title: "探索交互",
        state: "PENDING",
        priority: "P1",
        wave: 0,
        order: 2,
        tasks: [{ task_id: "ART-001", title: "场景原画", kind: "ART", state: "WAITING_DECISION" }],
      },
      {
        module_id: "M03",
        title: "终局结算",
        state: "PENDING",
        priority: "P1",
        wave: 1,
        order: 3,
        module_depends_on: ["M01", "M02"],
        tasks: [{ task_id: "AUD-001", title: "结局配乐", kind: "AUD", state: "BLOCKED" }],
      },
    ],
    cross_links: [
      { link_id: "XL-1", from_module: "M01", to_module: "M03", from_task: "SYS-001", to_task: "AUD-001", kind: "dependency", hard: true, status: "pending", symbols: ["EVT_END"] },
      { link_id: "XL-2", from_module: "M01", to_module: "M02", from_task: "NAR-001", to_task: "ART-001", kind: "contract", hard: false, status: "satisfied", symbols: ["ST_SCENE"] },
    ],
    xintegr: [
      { node_id: "XINTEG-1", title: "首章联调", module_ids: ["M01", "M02"], trigger_task_ids: ["SYS-001"], state: "PENDING", checks: ["检查事件闭环"] },
    ],
  },
};

const arch = archMod.normalizeArchPayload(topo, { tasks: {} });
assert.ok(arch, "arch normalized");
assert.equal(arch.source_zh, "智能架构师规划");
assert.equal(arch.risks[0], "节奏偏慢（缓解：缩短前奏时长）");
assert.equal(arch.modules[0].tasks[0].state_zh, "已完成");
assert.equal(arch.modules[0].tasks[1].state_zh, "制作中");
assert.equal(arch.modules[1].tasks[0].state_zh, "待人工确认");
assert.equal(arch.modules[2].tasks[0].state_zh, "等待前置");
assert.equal(archMod.kindZh("dependency"), "硬依赖");
assert.equal(archMod.kindZh("contract"), "接口契约");
assert.equal(archMod.kindZh("arbitration"), "仲裁约束");
assert.equal(archMod.disciplineZh({ kind: "SYS" }), "程序");

const layout = archMod.computeAutoLayout(arch, { showXintegr: true });
assert.equal(layout.nodeRects.size, 4);
const edges = archMod.routeAllEdges(arch, layout, true);
assert.ok(edges.length >= 4, "cross edges + xintegr edges routed");
for (const e of edges) {
  assert.ok(e.path.startsWith("M "), "valid SVG path");
  assert.ok(!e.path.includes("C "), "uses clean orthogonal L/Q routing instead of raw cubic bezier");
}

// Verify custom dragged position overrides layout and updates connected edges
const origM03 = layout.nodeRects.get("M03");
const draggedLayout = archMod.computeAutoLayout(arch, {
  showXintegr: true,
  customPos: { M03: { x: origM03.x + 260, y: origM03.y + 120 } },
});
const movedM03 = draggedLayout.nodeRects.get("M03");
assert.equal(movedM03.x, origM03.x + 260);
const draggedEdges = archMod.routeAllEdges(arch, draggedLayout, true);
const eBefore = edges.find((e) => e.fromId === "M01" && e.toId === "M03");
const eAfter = draggedEdges.find((e) => e.fromId === "M01" && e.toId === "M03");
assert.notEqual(eBefore.path, eAfter.path, "dragging module dynamically reroutes connected edges");
console.log(JSON.stringify({ ok: true, edges: edges.length }));
"""
        proc = subprocess.run(
            ["node", "-e", script],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"node test failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}")
        payload = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertTrue(payload.get("ok"))


if __name__ == "__main__":
    unittest.main()
