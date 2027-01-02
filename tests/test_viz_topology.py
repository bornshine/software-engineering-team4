"""Tests for the read-only visualization topology + module/group DAG rendering."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any, Dict, Tuple
from urllib.request import urlopen

from orchestrator.e1_planner import build_e1_plan
from orchestrator.engine import OrchestratorEngine
from orchestrator.server import OrchestratorHTTPServer
from orchestrator.topology import build_project_topology

REPO_ROOT = Path(__file__).resolve().parent.parent
XIYOU_V1 = REPO_ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJ_HANDOFF = REPO_ROOT / "handoff" / "proj-cc59fe" / "v1.0.0"
FRONTEND_TEST = REPO_ROOT / "tests" / "viz_topology_frontend.test.mjs"


def _config(root: Path) -> Dict[str, Any]:
    return {
        "state_root": str(root / "state"),
        "workspace_root": str(root / "workspace"),
        "handoff_root": str(root / "handoff"),
        "policy": {"max_attempts": 3, "human_spot_check": []},
        "budget": {"project_cost_cap": 50.0, "project_call_cap": 2000, "per_attempt_call_cap": 40},
        "test_mode": {"all_workers_mock": True},
    }


def _state_snapshot(root: Path) -> Dict[str, Tuple[str, int]]:
    out: Dict[str, Tuple[str, int]] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            stat = path.stat()
            out[str(path.relative_to(root))] = (
                hashlib.sha256(path.read_bytes()).hexdigest(),
                stat.st_mtime_ns,
            )
    return out


class _EngineCase(unittest.TestCase):
    project = "xiyou-nverguo"
    handoff = XIYOU_V1

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.engine = OrchestratorEngine(_config(self.root), base_dir=REPO_ROOT, force_mock=True)
        self.engine.load_project(self.handoff.resolve())
        self.srv = OrchestratorHTTPServer(("127.0.0.1", 0), self.engine, REPO_ROOT / "frontend")
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.thread.join(timeout=5)
        self._tmp.cleanup()

    def _get(self, path: str) -> Dict[str, Any]:
        with urlopen(f"{self.base}{path}", timeout=20) as resp:
            self.assertEqual(resp.status, 200)
            return json.loads(resp.read().decode("utf-8"))

    def _topology(self, project_id: str | None = None) -> Dict[str, Any]:
        return self._get(f"/api/projects/{project_id or self.project}/topology")


class TestVizTopologyXiyou(_EngineCase):
    def test_topology_api_groups_checkpoints_merge_qa_and_landing(self) -> None:
        state_root = self.root / "state"
        before = _state_snapshot(state_root)
        topo = self._topology()
        after = _state_snapshot(state_root)
        # Read-only derived view must not rewrite persisted L2 state.
        self.assertEqual(before, after)

        self.assertEqual(topo["schema_version"], "project-topology/v1")
        self.assertEqual(topo["generated_from"], "read_only_derived")
        summary = topo["summary"]
        # v6.5/L2-1: runtime integration group is now part of the E1 plan.
        self.assertEqual(summary["group_count"], 4)
        self.assertEqual(summary["production_group_count"], 2)
        self.assertEqual(summary["bootstrap_group_count"], 1)
        self.assertEqual(summary["module_count"], 2)
        self.assertEqual(summary["integration_count"], 3)
        self.assertEqual(summary["qa_count"], 1)
        self.assertEqual(summary["task_count"], 13)
        self.assertEqual(summary["landing_count"], 2)
        self.assertEqual(summary["checkpoint_count"], 4)
        # INTEG-RUNTIME 依赖 2 个生产组 + QA-FINAL 新增对 INTEG-RUNTIME 的 qa 边；
        # 与 L2-1 的正式运行时联调任务一致（旧拓扑回退路径也同步反映该 P0 任务）。
        self.assertEqual(summary["edge_count"], 11)
        self.assertEqual(summary["bootstrap_unlock_count"], 2)
        self.assertEqual(summary["inter_group_dependency_count"], 2)  # M01/M02 -> TG-INTEG-RUNTIME
        self.assertEqual(summary["parallel_module_count"], 2)
        self.assertIn("模块组并行", summary["insight"])
        self.assertIn("并非无序平铺", summary["insight"])

        groups = {g["group_id"]: g for g in topo["groups"]}
        self.assertEqual(
            list(groups),
            ["TG-BOOTSTRAP-TECH", "TG-INTEG-RUNTIME", "TG-GDD-M01", "TG-GDD-M02"],
        )
        runtime_group = groups["TG-INTEG-RUNTIME"]
        self.assertEqual(runtime_group["group_kind"], "integration")
        self.assertEqual(runtime_group["task_ids"], ["INTEG-RUNTIME"])
        self.assertEqual(runtime_group["depends_on"], ["TG-GDD-M01", "TG-GDD-M02"])
        boot = groups["TG-BOOTSTRAP-TECH"]
        self.assertEqual(boot["group_kind"], "bootstrap")
        self.assertEqual(boot["checkpoint"], "TG-BOOTSTRAP-TECH-M0")
        self.assertEqual(boot["depends_on"], [])
        self.assertEqual(boot["task_ids"], ["TECH-001"])
        m01 = groups["TG-GDD-M01"]
        self.assertEqual(m01["module_title"], "子母河因果印记与体征隐瞒机制")
        self.assertEqual(m01["checkpoint"], "TG-GDD-M01-M1")
        self.assertEqual(m01["depends_on"], ["TG-BOOTSTRAP-TECH"])
        self.assertEqual(sorted(m01["task_ids"]), ["ART-001", "AUD-001", "NAR-001", "SYS-001"])
        self.assertEqual(m01["integration_id"], "INTEG-GDD-M01")
        landing_nar = next(t for t in m01["tasks"] if t["task_id"] == "NAR-001")
        self.assertTrue(landing_nar["landing"])
        self.assertEqual(landing_nar["landing_item_id"], "SYS-LND-NAR-001")
        self.assertEqual(m01["landings"][0]["depends_on"], ["SYS-001", "NAR-001"])
        self.assertEqual(m01["reuse_groups"], ["UI_INK_SEAL_SET"])
        self.assertTrue(m01["lineage"]["requirement_count"] >= 4)

        integrations = {i["task_id"]: i for i in topo["integrations"]}
        self.assertEqual(set(integrations), {"INTEG-GDD-M01", "INTEG-GDD-M02", "INTEG-RUNTIME"})
        self.assertEqual(integrations["INTEG-GDD-M01"]["waiting_groups"], ["TG-GDD-M01"])
        self.assertEqual(integrations["INTEG-GDD-M01"]["module_checkpoints"], ["TG-GDD-M01-M1"])
        self.assertEqual(integrations["INTEG-GDD-M01"]["upstream_task_count"], 4)
        qa = topo["qa_nodes"][0]
        self.assertEqual(qa["task_id"], "QA-FINAL")
        self.assertEqual(
            sorted(qa["waiting_integrations"]),
            ["INTEG-GDD-M01", "INTEG-GDD-M02", "INTEG-RUNTIME"],
        )

        edges = {(e["from"], e["to"], e["kind"]) for e in topo["edges"]}
        self.assertIn(("TG-BOOTSTRAP-TECH", "TG-GDD-M01", "dependency"), edges)
        self.assertIn(("TG-GDD-M01", "INTEG-GDD-M01", "merge"), edges)
        self.assertIn(("INTEG-GDD-M01", "QA-FINAL", "qa"), edges)
        # 正式 P0 INTEG-RUNTIME（6h）把关键路径从 INTEG-GDD-M01 改写为运行时联调组
        self.assertEqual(topo["critical_path"]["nodes"], [
            "TG-BOOTSTRAP-TECH",
            "TG-GDD-M01",
            "INTEG-RUNTIME",
            "QA-FINAL",
        ])
        # critical_path.edges 是集合语义（由邻接表派生），顺序不承载含义
        self.assertEqual(
            {tuple(e) for e in topo["critical_path"]["edges"]},
            {
                ("TG-BOOTSTRAP-TECH", "TG-GDD-M01"),
                ("TG-GDD-M01", "INTEG-RUNTIME"),
                ("INTEG-RUNTIME", "QA-FINAL"),
            },
        )

    def test_e1_planner_lifts_cross_group_task_dependency(self) -> None:
        session = self.engine.get_session(self.project).model_copy(deep=True)
        session.tasks["SYS-002"].depends_on = ["TECH-001", "SYS-001"]
        bundle = self.engine._get_bundle(session)
        plan = build_e1_plan(session, bundle)
        self.assertEqual(plan["groups"]["TG-GDD-M01"]["depends_on"], ["TG-BOOTSTRAP-TECH"])
        self.assertEqual(
            plan["groups"]["TG-GDD-M02"]["depends_on"],
            ["TG-BOOTSTRAP-TECH", "TG-GDD-M01"],
        )
        overview = self.engine.get_execution_overview(self.project)
        topo = build_project_topology(session, bundle, overview)
        groups = {g["group_id"]: g for g in topo["groups"]}
        self.assertIn("TG-GDD-M01", groups["TG-GDD-M02"]["depends_on"])
        self.assertEqual(topo["summary"]["inter_group_dependency_count"], 3)
        self.assertEqual(topo["summary"]["parallel_group_ids"], ["TG-GDD-M01"])
        self.assertTrue(
            any(
                e["from"] == "TG-GDD-M01" and e["to"] == "TG-GDD-M02" and e["kind"] == "dependency"
                for e in topo["edges"]
            )
        )

    def test_frontend_topology_logic_and_html(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node executable not available")
        overview = self.engine.get_execution_overview(self.project)
        session = self.engine.get_session(self.project)
        topo = build_project_topology(session, self.engine._get_bundle(session), overview)
        payload = {
            "xiyou": {
                "session": session.model_dump(mode="json"),
                "overview": overview,
                "topo": topo,
            },
            "proj": None,
        }
        if PROJ_HANDOFF.is_dir():
            proj_root = self.root / "proj"
            proj_engine = OrchestratorEngine(_config(proj_root), base_dir=REPO_ROOT, force_mock=True)
            proj_engine.load_project(PROJ_HANDOFF.resolve())
            proj_session = proj_engine.get_session("proj-cc59fe")
            proj_overview = proj_engine.get_execution_overview("proj-cc59fe")
            proj_topo = build_project_topology(
                proj_session, proj_engine._get_bundle(proj_session), proj_overview
            )
            payload["proj"] = {
                "session": proj_session.model_dump(mode="json"),
                "overview": proj_overview,
                "topo": proj_topo,
            }
        payload_path = self.root / "frontend_payload.json"
        payload_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        result = subprocess.run(
            [node, str(FRONTEND_TEST), str(payload_path)],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, f"node test failed:\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}")
        self.assertIn("viz_topology_frontend_ok", result.stdout)

    def test_static_frontend_assets_include_topology_view(self) -> None:
        with urlopen(f"{self.base}/", timeout=15) as resp:
            html = resp.read().decode("utf-8")
        # v7.1：架构视图与四阶段泳道已合并为单一统一工作流 DAG 视图（workflow_dag.js），
        # 移除双视图切换器与重复画布按钮，仅保留唯一全屏画布入口。
        self.assertIn("workflow_dag.js", html)
        self.assertIn('id="btn-open-arch-standalone"', html)
        self.assertNotIn('id="dag-view-switch"', html)
        self.assertNotIn('data-dag-view="swimlane"', html)
        self.assertNotIn('data-dag-view="topology"', html)
        self.assertNotIn("模块脉络", html)
        self.assertNotIn("四阶段泳道", html)
        with urlopen(f"{self.base}/app.js", timeout=15) as resp:
            js = resp.read().decode("utf-8")
        for needle in (
            "function deriveTopology(",
            "function buildTopologyHtml(",
            "function renderTopology(",
            "function renderDag(",
            "function checkpointChainHtml(",
            "function interGroupChainHtml(",
            "function mergeChainHtml(",
            "function buildModeSummary(",
            "function summarizeQaReport(",
            "function projectStateLabel(",
        ):
            self.assertIn(needle, js)
        with urlopen(f"{self.base}/styles.css", timeout=15) as resp:
            css = resp.read().decode("utf-8")
        self.assertIn(".topo-grid", css)
        self.assertIn(".node-group-badge", css)
        for needle in (".topo-chain", ".topo-chain-chip.is-checkpoint", ".qa-summary-row", ".qa-g4-warning"):
            self.assertIn(needle, css)


@unittest.skipUnless(PROJ_HANDOFF.is_dir(), "proj-cc59fe handoff fixture not present")
class TestVizTopologyRealProject(_EngineCase):
    project = "proj-cc59fe"
    handoff = PROJ_HANDOFF

    def test_real_project_has_structured_fanout_and_convergence(self) -> None:
        topo = self._topology()
        summary = topo["summary"]
        # v6.5/L2-1: runtime integration group is now part of every L2/E1 plan.
        self.assertEqual(summary["group_count"], 10)
        self.assertEqual(summary["production_group_count"], 8)
        self.assertEqual(summary["bootstrap_group_count"], 1)
        self.assertEqual(summary["module_count"], 8)
        self.assertEqual(summary["integration_count"], 9)
        self.assertEqual(summary["qa_count"], 1)
        self.assertEqual(summary["task_count"], 74)
        self.assertEqual(summary["landing_count"], 10)
        self.assertEqual(summary["checkpoint_count"], 10)
        self.assertEqual(summary["edge_count"], 41)
        self.assertEqual(summary["session_edge_count"], 198)
        self.assertEqual(summary["bootstrap_unlock_count"], 8)
        self.assertEqual(summary["inter_group_dependency_count"], 8)
        self.assertEqual(summary["parallel_module_count"], 8)
        self.assertEqual(summary["integration_rule_count"], 28)
        self.assertEqual(summary["cross_module_interaction_count"], 28)

        groups = {g["group_id"]: g for g in topo["groups"]}
        self.assertEqual(len(groups), 10)
        self.assertEqual(sum(g["task_count"] for g in topo["groups"]), 65)
        prod = [g for g in topo["groups"] if g["group_kind"] == "production"]
        self.assertEqual(sum(g["task_count"] for g in prod), 63)
        self.assertEqual(
            [g["checkpoint"] for g in prod],
            [f"TG-GDD-M0{i}-M1" for i in range(1, 9)],
        )
        self.assertTrue(all(g["depends_on"] == ["TG-BOOTSTRAP-TECH"] for g in prod))
        self.assertEqual(sum(g["landing_count"] for g in prod), 10)
        runtime_group = groups["TG-INTEG-RUNTIME"]
        self.assertEqual(runtime_group["group_kind"], "integration")
        self.assertEqual(runtime_group["task_ids"], ["INTEG-RUNTIME"])
        self.assertEqual(runtime_group["checkpoint"], "TG-INTEG-RUNTIME-M1")
        self.assertEqual(
            runtime_group["depends_on"],
            [f"TG-GDD-M0{i}" for i in range(1, 9)],
        )
        self.assertEqual(groups["TG-GDD-M01"]["module_title"], "物证碎片与旁证锚点")
        self.assertEqual(groups["TG-GDD-M01"]["task_count"], 11)
        self.assertEqual(groups["TG-GDD-M03"]["task_count"], 15)
        self.assertEqual(groups["TG-GDD-M02"]["task_count"], 3)
        self.assertEqual(
            groups["TG-GDD-M01"]["lineage"]["scenes"], ["SCN-001", "SCN-002"]
        )
        self.assertEqual(
            groups["TG-GDD-M03"]["lineage"]["scenes"],
            ["SCN-003", "SCN-004", "SCN-005", "SCN-006"],
        )
        # 7 system-interaction rules per module (C(8,2)=28), all cross-module soft rules.
        self.assertTrue(all(len(m["interactions"]) == 7 for m in topo["modules"] if m["module_id"] != "BOOTSTRAP"))

        self.assertEqual(len(topo["integrations"]), 9)
        self.assertEqual(len(topo["qa_nodes"]), 1)
        self.assertEqual(topo["qa_nodes"][0]["integration_count"], 9)
        self.assertIn("INTEG-RUNTIME", topo["qa_nodes"][0]["waiting_integrations"])
        self.assertEqual(topo["critical_path"]["main_path"], ["TECH-001", "SYS-003", "INTEG-GDD-M03", "QA-FINAL"])
        self.assertEqual(
            topo["critical_path"]["nodes"],
            ["TG-BOOTSTRAP-TECH", "TG-GDD-M03", "INTEG-GDD-M03", "QA-FINAL"],
        )
        self.assertEqual(len(topo["critical_path"]["edges"]), 3)
        self.assertEqual(sum(1 for e in topo["edges"] if e["kind"] == "dependency"), 16)
        self.assertEqual(sum(1 for e in topo["edges"] if e["kind"] == "merge"), 16)
        self.assertEqual(sum(1 for e in topo["edges"] if e["kind"] == "qa"), 9)
        self.assertEqual(sum(1 for e in topo["edges"] if e["critical"]), 3)

    def test_topology_api_is_read_only_on_released_like_state(self) -> None:
        state_root = self.root / "state"
        first = self._topology()
        before = _state_snapshot(state_root)
        second = self._topology()
        after = _state_snapshot(state_root)
        self.assertEqual(first, second)
        self.assertEqual(before, after)


# ---------------------------------------------------------------------------
# v6 modular architecture view (``topology.architecture``) + architecture UI
# ---------------------------------------------------------------------------

ARCH_NODE_BIN = Path(
    r"C:\Users\disci\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\node\bin\node.exe"
)
ARCH_FRONTEND_TEST = REPO_ROOT / "tests" / "test_arch_viz_frontend.mjs"
ARCH_LINK_STATUSES = {"satisfied", "pending", "blocked", "unknown"}


def _arch_node() -> str:
    if ARCH_NODE_BIN.exists():
        return str(ARCH_NODE_BIN)
    return shutil.which("node") or "node"


def _arch_plan() -> Dict[str, Any]:
    """Canonical ``architecture_plan.json`` fixture (arch-plan/v1) for xiyou."""
    return {
        "schema_version": "arch-plan/v1",
        "project_id": "xiyou-nverguo",
        "spec_version": "v1.0.0",
        "source": "llm",
        "strategy_summary": "按玩法支柱拆成三个模块：因果印记、朝议质询与扩展占位。",
        "modules": [
            {
                "module_id": "M01",
                "title": "子母河因果印记",
                "gdd_ref": "GDD-M01",
                "pillar": "core",
                "priority": "P0",
                "core": True,
                "summary": "因果印记状态机与场景表现",
                "task_ids": ["SYS-001", "NAR-001", "ART-001", "SYS-404"],
                "micro_steps": {"SYS-001": ["微步骤A", "微步骤B"]},
            },
            {
                "module_id": "M02",
                "title": "七日朝议质询",
                "gdd_ref": "GDD-M02",
                "pillar": "gameplay",
                "priority": "P1",
                "core": False,
                "summary": "朝议质询与疑心值结算",
                "task_ids": ["SYS-002"],
            },
            {
                "module_id": "M03",
                "title": "扩展占位",
                "gdd_ref": "GDD-M03",
                "pillar": "ext",
                "priority": "P2",
                "core": False,
                "summary": "",
                "task_ids": [],
            },
        ],
        "tasks": [],
        "cross_links": [
            {
                "link_id": "XL-001",
                "from_task": "NAR-001",
                "to_task": "SYS-002",
                "from_module": "M01",
                "to_module": "M02",
                "kind": "contract",
                "symbols": ["EVT_X"],
                "rationale": "r1",
                "hard": True,
            },
            {
                "link_id": "XL-002",
                "from_task": "SYS-002",
                "to_task": "SYS-001",
                "from_module": "M02",
                "to_module": "M01",
                "kind": "arbitration",
                "symbols": ["EVT_Y"],
                "rationale": "r2",
                "hard": True,
            },
            {
                "link_id": "XL-003",
                "from_task": "SYS-001",
                "to_task": "AUD-001",
                "from_module": "M01",
                "to_module": "M03",
                "kind": "dependency",
                "symbols": [],
                "rationale": "r3",
                "hard": True,
            },
            {
                "link_id": "XL-004",
                "from_task": "AUD-001",
                "to_task": "SYS-002",
                "from_module": "M03",
                "to_module": "M02",
                "kind": "dependency",
                "symbols": ["EVT_Z"],
                "rationale": "r4",
                "hard": False,
            },
            {
                "link_id": "XL-005",
                "from_task": "SYS-002",
                "to_task": "AUD-002",
                "from_module": "M02",
                "to_module": "M03",
                "kind": "contract",
                "symbols": ["EVT_W"],
                "rationale": "r5",
                "hard": False,
            },
            {
                "link_id": "XL-006",
                "from_task": "GHOST-A",
                "to_task": "SYS-001",
                "from_module": "M99",
                "to_module": "M01",
                "kind": "contract",
                "symbols": ["EVT_G"],
                "rationale": "r6",
                "hard": True,
            },
            {
                "link_id": "XL-007",
                "from_task": "SYS-001",
                "to_task": "NAR-001",
                "from_module": "M01",
                "to_module": "M01",
                "kind": "dependency",
                "symbols": ["EVT_L"],
                "rationale": "r7",
                "hard": False,
            },
        ],
        "xintegr": [
            {
                "node_id": "XINTEG-GDD-M01-01",
                "title": "因果印记 × 朝议质询 联调",
                "module_ids": ["M01", "M02"],
                "trigger_task_ids": ["SYS-001", "SYS-002"],
                "gdd_refs": ["GDD-M01", "GDD-M02"],
                "symbols": ["EVT_X"],
                "checks": ["检查1"],
                "rationale": "rx1",
            },
            {
                "node_id": "XINTEG-GDD-M01-02",
                "title": "因果印记 × 声景氛围 联调",
                "module_ids": ["M01", "M03"],
                "trigger_task_ids": ["AUD-001", "NAR-001"],
                "gdd_refs": ["GDD-M01", "GDD-M03"],
                "symbols": ["EVT_Z"],
                "checks": ["检查2"],
                "rationale": "rx2",
            },
        ],
        "arbitration": [
            {
                "participants": ["SYS-001", "SYS-002"],
                "module_ids": ["M01"],
                "constraint": "疑心值 >= 80 时触发高亮",
                "source": "GDD-M01",
            }
        ],
        "risks": ["风险1", "风险2"],
        "fallback_reason": None,
    }


def _arch_descoping() -> Dict[str, Any]:
    """Canonical ``descoping.json`` fixture (descoping/v1): 4 descoped tasks, 1 pending."""
    return {
        "schema_version": "descoping/v1",
        "tiers": {
            "SYS-002": {"tier": "Q2", "from": "Q3", "authorization": "auto", "hours_factor": 0.8},
            "ART-001": {"tier": "Q1", "from": "Q3", "authorization": "human", "hours_factor": 0.5},
            "AUD-002": {"tier": "Q2", "from": "Q3", "authorization": "auto", "hours_factor": 0.8},
            "NAR-001": {"tier": "Q0", "from": "Q3", "authorization": "human", "hours_factor": 0.0},
        },
        "proposals": [
            {
                "proposal_id": "PROP-000",
                "status": "approved",
                "authorization": "auto",
                "changes": [
                    {"task_id": "SYS-002", "from_tier": "Q3", "to_tier": "Q2", "reason": "轻度"},
                    {"task_id": "AUD-002", "from_tier": "Q3", "to_tier": "Q2", "reason": "轻度"},
                ],
            },
            {
                "proposal_id": "PROP-001",
                "status": "pending",
                "authorization": "human",
                "changes": [
                    {"task_id": "ART-001", "from_tier": "Q3", "to_tier": "Q1", "reason": "大幅"}
                ],
            },
            {
                "proposal_id": "PROP-002",
                "status": "rejected",
                "authorization": "human",
                "changes": [
                    {"task_id": "NAR-001", "from_tier": "Q3", "to_tier": "Q0", "reason": "裁剪"}
                ],
            },
        ],
        "summary": {
            "proposals_total": 3,
            "pending": 1,
            "approved": 1,
            "rejected": 1,
            "descoped_tasks": 4,
        },
    }


class TestArchitectureTopology(_EngineCase):
    """Read-only projection of ``architecture`` (arch-plan/v1 -> arch-view/v1)."""

    def _session(
        self,
        states: Dict[str, str] | None = None,
        xintegr: bool = True,
    ):
        """Deep-copied xiyou session with optional state overrides and XINTEG records."""
        session = self.engine.get_session(self.project).model_copy(deep=True)
        for tid, state in (states or {}).items():
            session.tasks[tid] = session.tasks[tid].model_copy(update={"state": state})
        if xintegr:
            tmpl = session.tasks["TECH-001"]

            def _xi(tid: str, title: str, state: str, depends_on: list) -> Any:
                return tmpl.model_copy(
                    update={
                        "task_id": tid,
                        "title": title,
                        "kind": "INTEG",
                        "dev_stage": "DEV_STAGE_3",
                        "gdd_ref": None,
                        "state": state,
                        "depends_on": list(depends_on),
                        "req_id": tid,
                        "es": 1.0,
                        "ef": 2.0,
                        "ls": 1.0,
                        "lf": 2.0,
                        "is_critical": False,
                        "on_main_critical_path": False,
                    }
                )

            session.tasks["XINTEG-GDD-M01-01"] = _xi(
                "XINTEG-GDD-M01-01",
                "因果印记 × 朝议质询 联调",
                "SUCCEEDED",
                ["SYS-001", "SYS-002"],
            )
            session.tasks["XINTEG-GDD-M01-02"] = _xi(
                "XINTEG-GDD-M01-02",
                "因果印记 × 声景氛围 联调",
                "WAITING_VERIFY",
                ["AUD-001", "NAR-001"],
            )
        return session

    def _projected_session(self):
        """Session with in-flight / done / failed / waiting states and 2 XINTEG records."""
        return self._session(
            states={
                "SYS-001": "SUCCEEDED",
                "NAR-001": "RUNNING",
                "ART-001": "SUCCEEDED",
                "SYS-002": "SUCCEEDED",
                "AUD-001": "FAILED",
                "AUD-002": "WAITING_VERIFY",
            }
        )

    def _build(
        self,
        session: Any,
        *,
        plan: Any = "default",
        descoping: Any = "default",
    ) -> Dict[str, Any]:
        bundle = self.engine._get_bundle(session)
        overview = self.engine.get_execution_overview(self.project)
        kwargs: Dict[str, Any] = {}
        if plan != "default":
            kwargs["architecture"] = plan
        if descoping != "default":
            kwargs["descoping"] = descoping
        return build_project_topology(session, bundle, overview, **kwargs)

    def _arch(
        self,
        session: Any,
        *,
        plan: Any = "default",
        descoping: Any = "default",
    ) -> Dict[str, Any]:
        if plan == "default":
            plan = _arch_plan()
        if descoping == "default":
            descoping = _arch_descoping()
        topo = self._build(session, plan=plan, descoping=descoping)
        self.assertTrue("architecture" in topo, "architecture missing from topology")
        return topo["architecture"]

    # -- legacy compatibility -------------------------------------------------
    def test_legacy_call_is_unchanged_and_architecture_is_optional(self) -> None:
        session = self._projected_session()
        bundle = self.engine._get_bundle(session)
        overview = self.engine.get_execution_overview(self.project)
        state_root = self.root / "state"
        before = _state_snapshot(state_root)

        legacy = build_project_topology(session, bundle, overview)
        explicit_none = build_project_topology(
            session, bundle, overview, architecture=None, descoping=None
        )
        self.assertEqual(before, _state_snapshot(state_root), "legacy build must be read-only")
        self.assertNotIn("architecture", legacy)
        self.assertEqual(legacy, explicit_none)
        self.assertTrue(
            {
                "summary",
                "groups",
                "modules",
                "integrations",
                "qa_nodes",
                "edges",
                "critical_path",
                "lineage",
                "source",
            }
            <= set(legacy)
        )

        plan = _arch_plan()
        descoping = _arch_descoping()
        plan_before = json.loads(json.dumps(plan, ensure_ascii=False))
        desc_before = json.loads(json.dumps(descoping, ensure_ascii=False))
        session_before = session.model_dump(mode="json")
        full = build_project_topology(
            session, bundle, overview, architecture=plan, descoping=descoping
        )
        # Never mutate caller inputs nor the session; never write state.
        self.assertEqual(session.model_dump(mode="json"), session_before)
        self.assertEqual(plan, plan_before)
        self.assertEqual(descoping, desc_before)
        self.assertEqual(before, _state_snapshot(state_root))
        self.assertIn("architecture", full)
        # Every pre-v6 field is byte-for-byte identical to the legacy call.
        self.assertEqual(
            {k: v for k, v in full.items() if k not in ("architecture", "workflow_dag")},
            {k: v for k, v in legacy.items() if k != "workflow_dag"},
        )
        self.assertEqual(full["summary"], legacy["summary"])
        self.assertEqual(full["groups"], legacy["groups"])

    def test_architecture_view_structure_modules_and_tasks(self) -> None:
        a = self._arch(self._projected_session())
        self.assertEqual(
            set(a.keys()),
            {
                "schema_version",
                "source",
                "arch_schema_version",
                "backfill",
                "executable",
                "backfill_mode",
                "strategy_summary",
                "project_id",
                "project_name",
                "spec_version",
                "fallback_reason",
                "risks",
                "modules",
                "unassigned",
                "xintegr",
                "cross_links",
                "arbitration",
                "tiers",
                "descoping",
                "stats",
                "ordering",
            },
        )
        self.assertEqual(a["schema_version"], "arch-view/v1")
        self.assertEqual(a["arch_schema_version"], "arch-plan/v1")
        self.assertEqual(a["source"], "llm")
        self.assertEqual(a["project_id"], "xiyou-nverguo")
        self.assertEqual(a["spec_version"], "v1.0.0")
        self.assertEqual(a["strategy_summary"], _arch_plan()["strategy_summary"])
        self.assertIsNone(a["fallback_reason"])
        self.assertEqual(a["risks"], ["风险1", "风险2"])
        # v6.1 旧项目只读回填标记：正常 LLM 规划为 False/None（前端不显示只读横幅）。
        self.assertIs(a["backfill"], False)
        self.assertIs(a["executable"], True)
        self.assertIsNone(a["backfill_mode"])

        modules = a["modules"]
        self.assertEqual([m["module_id"] for m in modules], ["M01", "M02", "M03"])
        module_keys = {
            "module_id",
            "title",
            "gdd_ref",
            "pillar",
            "priority",
            "core",
            "summary",
            "state",
            "state_label",
            "total",
            "done",
            "running",
            "failed",
            "blocked",
            "progress_pct",
            "task_ids",
            "tasks",
            "missing_task_ids",
            "group_ids",
            "group_status",
            "integration_id",
            "integration_state",
            "xintegr_ids",
        }
        task_keys = {
            "task_id",
            "title",
            "kind",
            "role",
            "priority",
            "state",
            "state_label",
            "done",
            "quality_tier",
            "quality_tier_label",
            "descoped",
            "descoping",
            "group_id",
            "module_id",
            "depends_on",
            "micro_steps",
            "substeps",
            "acceptance_focus",
            "rationale",
            "estimate_hours",
            "gdd_ref",
            "dev_stage",
            "is_xintegr",
            "skip",
        }
        for module in modules:
            self.assertTrue(module_keys <= set(module.keys()))
            for task in module["tasks"]:
                self.assertTrue(task_keys <= set(task.keys()))

        m01, m02, m03 = modules
        self.assertEqual(m01["title"], "子母河因果印记")
        self.assertEqual(m01["gdd_ref"], "GDD-M01")
        self.assertEqual(m01["pillar"], "core")
        self.assertEqual(m01["priority"], "P0")
        self.assertTrue(m01["core"])
        self.assertEqual(m01["summary"], "因果印记状态机与场景表现")
        # Task order follows plan.task_ids; unknown plan ids are reported, never invented.
        self.assertEqual(m01["task_ids"], ["SYS-001", "NAR-001", "ART-001"])
        self.assertEqual([t["task_id"] for t in m01["tasks"]], ["SYS-001", "NAR-001", "ART-001"])
        self.assertEqual(m01["missing_task_ids"], ["SYS-404"])
        self.assertEqual((m01["total"], m01["done"], m01["running"], m01["failed"]), (3, 2, 1, 0))
        self.assertEqual(m01["blocked"], 0)
        self.assertEqual(m01["progress_pct"], 66.7)
        self.assertEqual(m01["state"], "ACTIVE")
        self.assertEqual(m01["state_label"], "进行中")
        self.assertEqual(m01["group_ids"], ["TG-GDD-M01"])
        self.assertEqual(m01["group_status"], {"TG-GDD-M01": "PENDING"})
        self.assertEqual(m01["integration_id"], "INTEG-GDD-M01")
        self.assertEqual(m01["integration_state"], "PENDING")
        self.assertEqual(m01["xintegr_ids"], ["XINTEG-GDD-M01-01", "XINTEG-GDD-M01-02"])

        sys1, nar1, art1 = m01["tasks"]
        self.assertEqual(sys1["title"], "子母河因果印记状态机")
        self.assertEqual(sys1["kind"], "SYS")
        self.assertEqual(sys1["role"], "ROLE_SYS_DEV")
        self.assertEqual(sys1["priority"], "P0")
        self.assertEqual(sys1["state"], "SUCCEEDED")
        self.assertEqual(sys1["state_label"], "已完成")
        self.assertTrue(sys1["done"])
        self.assertEqual(sys1["quality_tier"], "Q3")
        self.assertEqual(sys1["quality_tier_label"], "完整交付")
        self.assertFalse(sys1["descoped"])
        self.assertIsNone(sys1["descoping"])
        self.assertEqual(sys1["group_id"], "TG-GDD-M01")
        self.assertEqual(sys1["module_id"], "M01")
        self.assertEqual(sys1["micro_steps"], ["微步骤A", "微步骤B"])
        self.assertFalse(sys1["is_xintegr"])
        self.assertIn("TECH-001", sys1["depends_on"])
        self.assertEqual(sys1["gdd_ref"], "GDD-M01")

        self.assertEqual(nar1["state"], "RUNNING")
        self.assertFalse(nar1["done"])
        self.assertEqual(nar1["quality_tier"], "Q0")
        self.assertEqual(nar1["quality_tier_label"], "延后/裁剪")
        self.assertTrue(nar1["descoped"])
        self.assertEqual(
            nar1["descoping"], {"from": "Q3", "authorization": "human", "hours_factor": 0.0}
        )
        self.assertEqual(nar1["micro_steps"], [])

        self.assertEqual(art1["state"], "SUCCEEDED")
        self.assertEqual(art1["quality_tier"], "Q1")
        self.assertEqual(art1["quality_tier_label"], "大幅减重")
        self.assertTrue(art1["descoped"])
        self.assertEqual(
            art1["descoping"], {"from": "Q3", "authorization": "human", "hours_factor": 0.5}
        )

        self.assertEqual(m02["state"], "DONE")
        self.assertEqual(m02["state_label"], "已完成")
        self.assertEqual((m02["total"], m02["done"], m02["progress_pct"]), (1, 1, 100.0))
        self.assertEqual(m02["gdd_ref"], "GDD-M02")
        self.assertFalse(m02["core"])
        self.assertEqual(m02["task_ids"], ["SYS-002"])
        self.assertEqual(m02["xintegr_ids"], ["XINTEG-GDD-M01-01"])
        sys2 = m02["tasks"][0]
        self.assertEqual(sys2["quality_tier"], "Q2")
        self.assertEqual(sys2["quality_tier_label"], "轻度减重")
        self.assertTrue(sys2["descoped"])
        self.assertEqual(
            sys2["descoping"], {"from": "Q3", "authorization": "auto", "hours_factor": 0.8}
        )

        self.assertEqual(m03["state"], "EMPTY")
        self.assertEqual(m03["state_label"], "无任务")
        self.assertEqual((m03["total"], m03["done"], m03["running"], m03["failed"]), (0, 0, 0, 0))
        self.assertEqual(m03["progress_pct"], 0.0)
        self.assertEqual(m03["task_ids"], [])
        self.assertEqual(m03["tasks"], [])
        self.assertEqual(m03["group_ids"], [])
        self.assertEqual(m03["group_status"], {})
        self.assertEqual(m03["xintegr_ids"], ["XINTEG-GDD-M01-02"])

        # XINTEG nodes are never mixed into module task lists unless the plan assigns them.
        self.assertTrue(
            all(not t["is_xintegr"] for m in modules for t in m["tasks"])
        )

    def test_module_states_follow_live_task_projection(self) -> None:
        cases = [
            (
                {},
                ("PENDING", 0, 0, 0, 0, 0.0),
                "PENDING",
            ),
            (
                {"SYS-001": "SUCCEEDED"},
                ("PARTIAL", 1, 0, 0, 0, 33.3),
                "PENDING",
            ),
            (
                {"SYS-001": "SUCCEEDED", "NAR-001": "RUNNING"},
                ("ACTIVE", 1, 1, 0, 0, 33.3),
                "PENDING",
            ),
            (
                {"SYS-001": "SUCCEEDED", "NAR-001": "WAITING_VERIFY"},
                ("ACTIVE", 1, 1, 0, 0, 33.3),
                "PENDING",
            ),
            (
                {"SYS-001": "SUCCEEDED", "NAR-001": "WAITING_DECISION"},
                ("ACTIVE", 1, 1, 0, 0, 33.3),
                "PENDING",
            ),
            (
                {"SYS-001": "FAILED", "NAR-001": "PENDING", "ART-001": "PENDING"},
                ("PARTIAL", 0, 0, 1, 0, 0.0),
                "PENDING",
            ),
            (
                {"SYS-001": "BLOCKED", "NAR-001": "PENDING", "ART-001": "PENDING"},
                ("PARTIAL", 0, 0, 0, 1, 0.0),
                "PENDING",
            ),
            (
                {"SYS-001": "SUCCEEDED", "NAR-001": "SUCCEEDED", "ART-001": "SUCCEEDED"},
                ("DONE", 3, 0, 0, 0, 100.0),
                "PENDING",
            ),
            (
                {
                    "SYS-001": "SUCCEEDED",
                    "NAR-001": "SUCCEEDED",
                    "ART-001": "SUCCEEDED",
                    "SYS-002": "SUCCEEDED",
                },
                ("DONE", 3, 0, 0, 0, 100.0),
                "DONE",
            ),
            (
                {
                    "SYS-001": "SUCCEEDED",
                    "NAR-001": "SUCCEEDED",
                    "ART-001": "SUCCEEDED",
                    "SYS-002": "RUNNING",
                },
                ("DONE", 3, 0, 0, 0, 100.0),
                "ACTIVE",
            ),
        ]
        for states, expected_m01, expected_m02 in cases:
            with self.subTest(states=states):
                a = self._arch(self._session(states=states, xintegr=False))
                m01, m02, m03 = a["modules"]
                self.assertEqual(
                    (
                        m01["state"],
                        m01["done"],
                        m01["running"],
                        m01["failed"],
                        m01["blocked"],
                        m01["progress_pct"],
                    ),
                    expected_m01,
                )
                self.assertEqual(m02["state"], expected_m02)
                self.assertEqual(
                    (m03["state"], m03["total"], m03["progress_pct"], m03["task_ids"]),
                    ("EMPTY", 0, 0.0, []),
                )
                stats = a["stats"]
                self.assertEqual(stats["modules_total"], 3)
                self.assertEqual(
                    stats["modules_done"], sum(1 for m in a["modules"] if m["state"] == "DONE")
                )
                self.assertEqual(
                    stats["modules_active"], sum(1 for m in a["modules"] if m["state"] == "ACTIVE")
                )
                self.assertEqual(
                    stats["modules_partial"],
                    sum(1 for m in a["modules"] if m["state"] == "PARTIAL"),
                )
                self.assertEqual(
                    stats["modules_pending"],
                    sum(1 for m in a["modules"] if m["state"] == "PENDING"),
                )
                self.assertEqual(stats["modules_empty"], 1)
                self.assertEqual(stats["tasks_total"], 4)
                self.assertEqual(stats["tasks_done"], m01["done"] + m02["done"])
                self.assertEqual(
                    stats["tasks_running"], m01["running"] + m02["running"]
                )
                self.assertEqual(stats["tasks_failed"], m01["failed"] + m02["failed"])

    def test_xintegr_unassigned_and_cross_links_projection(self) -> None:
        a = self._arch(self._projected_session())

        # -- XINTEG milestone nodes -------------------------------------------
        xs = a["xintegr"]
        self.assertEqual([x["node_id"] for x in xs], ["XINTEG-GDD-M01-01", "XINTEG-GDD-M01-02"])
        x1, x2 = xs
        xint_keys = {
            "node_id",
            "task_id",
            "title",
            "module_ids",
            "trigger_task_ids",
            "triggers",
            "gdd_refs",
            "symbols",
            "checks",
            "rationale",
            "state",
            "state_label",
            "status_zh",
            "depends_on",
            "group_id",
            "is_xintegr",
        }
        for x in xs:
            self.assertTrue(xint_keys <= set(x.keys()))
            self.assertTrue(x["is_xintegr"])
            self.assertIsNone(x["group_id"])
        self.assertEqual(x1["task_id"], "XINTEG-GDD-M01-01")
        self.assertEqual(x1["title"], "因果印记 × 朝议质询 联调")
        self.assertEqual(x1["module_ids"], ["M01", "M02"])
        self.assertEqual(x1["trigger_task_ids"], ["SYS-001", "SYS-002"])
        self.assertEqual([t["task_id"] for t in x1["triggers"]], ["SYS-001", "SYS-002"])
        self.assertEqual([t["state"] for t in x1["triggers"]], ["SUCCEEDED", "SUCCEEDED"])
        self.assertEqual([t["done"] for t in x1["triggers"]], [True, True])
        self.assertEqual(x1["state"], "SUCCEEDED")
        self.assertEqual(x1["state_label"], "已完成")
        self.assertEqual(x1["status_zh"], "已完成")
        self.assertEqual(x1["symbols"], ["EVT_X"])
        self.assertEqual(x1["checks"], ["检查1"])
        self.assertEqual(x1["rationale"], "rx1")
        self.assertEqual(x1["gdd_refs"], ["GDD-M01", "GDD-M02"])
        self.assertEqual(x1["depends_on"], ["SYS-001", "SYS-002"])

        self.assertEqual(x2["module_ids"], ["M01", "M03"])
        self.assertEqual([t["state"] for t in x2["triggers"]], ["FAILED", "RUNNING"])
        self.assertEqual([t["done"] for t in x2["triggers"]], [False, False])
        self.assertEqual(x2["state"], "WAITING_VERIFY")
        self.assertEqual(x2["state_label"], "审核中")
        self.assertEqual(x2["status_zh"], "审核中")
        self.assertEqual(x2["checks"], ["检查2"])
        self.assertEqual(x2["depends_on"], ["AUD-001", "NAR-001"])

        # -- unassigned: TECH / INTEG / QA / tasks outside plan modules / XINTEG
        unassigned = {t["task_id"]: t for t in a["unassigned"]}
        self.assertEqual(len(a["unassigned"]), 11)
        self.assertEqual(
            set(unassigned),
            {
                "TECH-001",
                "INTEG-GDD-M01",
                "INTEG-GDD-M02",
                "INTEG-RUNTIME",
                "QA-FINAL",
                "ART-002",
                "AUD-001",
                "AUD-002",
                "NAR-002",
                "XINTEG-GDD-M01-01",
                "XINTEG-GDD-M01-02",
            },
        )
        self.assertEqual(unassigned["TECH-001"]["state"], "PENDING")
        self.assertFalse(unassigned["TECH-001"]["is_xintegr"])
        self.assertEqual(unassigned["QA-FINAL"]["state"], "PENDING")
        self.assertEqual(unassigned["INTEG-GDD-M01"]["kind"], "INTEG")
        self.assertEqual(unassigned["AUD-001"]["state"], "FAILED")
        self.assertEqual(unassigned["AUD-002"]["state"], "WAITING_VERIFY")
        self.assertEqual(unassigned["AUD-002"]["quality_tier"], "Q2")
        self.assertEqual(unassigned["AUD-002"]["quality_tier_label"], "轻度减重")
        self.assertTrue(unassigned["AUD-002"]["descoped"])
        self.assertEqual(
            unassigned["AUD-002"]["descoping"],
            {"from": "Q3", "authorization": "auto", "hours_factor": 0.8},
        )
        self.assertEqual(unassigned["NAR-002"]["quality_tier"], "Q3")
        self.assertFalse(unassigned["NAR-002"]["descoped"])
        self.assertTrue(unassigned["XINTEG-GDD-M01-01"]["is_xintegr"])
        self.assertTrue(unassigned["XINTEG-GDD-M01-02"]["is_xintegr"])
        self.assertEqual(unassigned["XINTEG-GDD-M01-01"]["state"], "SUCCEEDED")
        # no session task is lost: module tasks + unassigned == all session tasks
        module_task_ids = {t["task_id"] for m in a["modules"] for t in m["tasks"]}
        self.assertEqual(module_task_ids | set(unassigned), set(self._projected_session().tasks))

        # -- cross-module links with live status ------------------------------
        links = a["cross_links"]
        self.assertEqual(
            [l["link_id"] for l in links],
            ["XL-001", "XL-002", "XL-003", "XL-004", "XL-005", "XL-006", "XL-007"],
        )
        link_keys = {
            "link_id",
            "from_task",
            "to_task",
            "from_module",
            "to_module",
            "kind",
            "symbols",
            "rationale",
            "hard",
            "status",
            "status_zh",
            "from_state",
            "to_state",
        }
        expected = {
            # link_id: (from, to, from_mod, to_mod, kind, status, status_zh, from_state, to_state, hard)
            "XL-001": ("NAR-001", "SYS-002", "M01", "M02", "contract", "pending", "待联调", "RUNNING", "SUCCEEDED", True),
            "XL-002": ("SYS-002", "SYS-001", "M02", "M01", "arbitration", "satisfied", "已满足", "SUCCEEDED", "SUCCEEDED", True),
            "XL-003": ("SYS-001", "AUD-001", "M01", "M03", "dependency", "blocked", "受阻", "SUCCEEDED", "FAILED", True),
            "XL-004": ("AUD-001", "SYS-002", "M03", "M02", "dependency", "blocked", "受阻", "FAILED", "SUCCEEDED", False),
            "XL-005": ("SYS-002", "AUD-002", "M02", "M03", "contract", "pending", "待联调", "SUCCEEDED", "WAITING_VERIFY", False),
            "XL-006": ("GHOST-A", "SYS-001", "M99", "M01", "contract", "unknown", "未知", "MISSING", "SUCCEEDED", True),
            "XL-007": ("SYS-001", "NAR-001", "M01", "M01", "dependency", "pending", "待联调", "SUCCEEDED", "RUNNING", False),
        }
        by_id = {l["link_id"]: l for l in links}
        self.assertEqual(set(by_id), set(expected))
        for lid, exp in expected.items():
            with self.subTest(link=lid):
                l = by_id[lid]
                self.assertTrue(link_keys <= set(l.keys()))
                self.assertIn(l["status"], ARCH_LINK_STATUSES)
                got = (
                    l["from_task"],
                    l["to_task"],
                    l["from_module"],
                    l["to_module"],
                    l["kind"],
                    l["status"],
                    l["status_zh"],
                    l["from_state"],
                    l["to_state"],
                    l["hard"],
                )
                self.assertEqual(got, exp)
        self.assertEqual(by_id["XL-001"]["symbols"], ["EVT_X"])
        self.assertEqual(by_id["XL-001"]["rationale"], "r1")
        self.assertEqual(by_id["XL-003"]["symbols"], [])
        # Same-module link is kept in the payload (frontend filters it out of the map).
        self.assertIn("XL-007", by_id)
        # Missing endpoint -> unknown (never crashes, never claims satisfied).
        self.assertEqual(by_id["XL-006"]["status"], "unknown")
        self.assertEqual(by_id["XL-006"]["from_state"], "MISSING")

        # -- arbitration -------------------------------------------------------
        arb = a["arbitration"]
        self.assertEqual(len(arb), 1)
        self.assertEqual(arb[0]["participants"], ["SYS-001", "SYS-002"])
        self.assertEqual(arb[0]["module_ids"], ["M01"])
        self.assertEqual(arb[0]["constraint"], "疑心值 >= 80 时触发高亮")
        self.assertEqual(arb[0]["source"], "GDD-M01")

    def test_stats_tiers_and_descoping_projection(self) -> None:
        a = self._arch(self._projected_session())
        self.assertEqual(
            a["stats"],
            {
                "modules_total": 3,
                "modules_done": 1,
                "modules_active": 1,
                "modules_partial": 0,
                "modules_pending": 0,
                "modules_empty": 1,
                "tasks_total": 4,
                "tasks_done": 3,
                "tasks_running": 1,
                "tasks_failed": 0,
                "xintegr_total": 2,
                "xintegr_done": 1,
                "descoped_tasks": 4,
                "unassigned_total": 11,
                "missing_tasks": 1,
                "cross_link_count": 7,
                "arbitration_count": 1,
                "wave_count": 2,
                "cyclic_modules": 0,
            },
        )
        # tiers: distribution of final quality tiers across every projected task.
        tiers = a["tiers"]
        self.assertEqual(list(tiers.keys()), ["Q3", "Q2", "Q1", "Q0"])
        self.assertEqual(tiers["Q3"]["label"], "完整交付")
        self.assertEqual(tiers["Q2"]["label"], "轻度减重")
        self.assertEqual(tiers["Q1"]["label"], "大幅减重")
        self.assertEqual(tiers["Q0"]["label"], "延后/裁剪")
        for tier in ("Q3", "Q2", "Q1", "Q0"):
            self.assertEqual(tiers[tier]["tier"], tier)
            self.assertEqual(tiers[tier]["count"], len(tiers[tier]["task_ids"]))
        self.assertEqual(tiers["Q2"]["task_ids"], ["AUD-002", "SYS-002"])
        self.assertEqual(tiers["Q1"]["task_ids"], ["ART-001"])
        self.assertEqual(tiers["Q0"]["task_ids"], ["NAR-001"])
        self.assertEqual(
            tiers["Q3"]["task_ids"],
            [
                "ART-002",
                "AUD-001",
                "INTEG-GDD-M01",
                "INTEG-GDD-M02",
                "INTEG-RUNTIME",
                "NAR-002",
                "QA-FINAL",
                "SYS-001",
                "TECH-001",
                "XINTEG-GDD-M01-01",
                "XINTEG-GDD-M01-02",
            ],
        )
        self.assertEqual(sum(t["count"] for t in tiers.values()), 15)
        # tier counts agree with each projected task's quality_tier
        all_nodes = [t for m in a["modules"] for t in m["tasks"]] + list(a["unassigned"])
        for tier in ("Q3", "Q2", "Q1", "Q0"):
            self.assertEqual(
                sorted(t["task_id"] for t in all_nodes if t["quality_tier"] == tier),
                tiers[tier]["task_ids"],
            )

        desc = a["descoping"]
        self.assertEqual(desc["schema_version"], "descoping/v1")
        self.assertTrue(desc["active"])
        self.assertEqual(desc["descoped_count"], 4)
        self.assertEqual(desc["pending_count"], 1)
        self.assertEqual(desc["summary"], _arch_descoping()["summary"])
        self.assertEqual(desc["tiers"], _arch_descoping()["tiers"])
        proposals = desc["proposals"]
        self.assertEqual([p["proposal_id"] for p in proposals], ["PROP-000", "PROP-001", "PROP-002"])
        self.assertEqual([p["status"] for p in proposals], ["approved", "pending", "rejected"])
        self.assertEqual([p["status_zh"] for p in proposals], ["已批准", "待审批", "已驳回"])
        self.assertEqual([p["task_ids"] for p in proposals], [["AUD-002", "SYS-002"], ["ART-001"], ["NAR-001"]])
        self.assertEqual([p["change_count"] for p in proposals], [2, 1, 1])
        self.assertEqual(proposals[0]["authorization"], "auto")
        self.assertEqual(proposals[1]["authorization"], "human")
        self.assertEqual(
            proposals[1]["changes"][0],
            {"task_id": "ART-001", "from_tier": "Q3", "to_tier": "Q1", "reason": "大幅"},
        )
        # Pending human approval: the target task is visibly marked descoped already.
        art1 = next(t for m in a["modules"] for t in m["tasks"] if t["task_id"] == "ART-001")
        self.assertTrue(art1["descoped"])
        self.assertEqual(art1["quality_tier"], "Q1")
        self.assertEqual(art1["state"], "SUCCEEDED")

    def test_missing_descoping_defaults_to_q3_and_inactive(self) -> None:
        a = self._arch(self._session(xintegr=False), descoping=None)
        desc = a["descoping"]
        self.assertFalse(desc["active"])
        self.assertEqual(desc["descoped_count"], 0)
        self.assertEqual(desc["pending_count"], 0)
        self.assertEqual(desc["proposals"], [])
        self.assertEqual(desc["summary"], {})
        self.assertEqual(desc["tiers"], {})
        all_nodes = [t for m in a["modules"] for t in m["tasks"]] + list(a["unassigned"])
        self.assertEqual(len(all_nodes), 13)
        self.assertTrue(all(t["quality_tier"] == "Q3" and t["descoped"] is False for t in all_nodes))
        self.assertTrue(all(t["descoping"] is None for t in all_nodes))
        self.assertEqual(a["tiers"]["Q3"]["count"], 13)
        for tier in ("Q2", "Q1", "Q0"):
            self.assertEqual(a["tiers"][tier]["count"], 0)
            self.assertEqual(a["tiers"][tier]["task_ids"], [])
        self.assertEqual(a["stats"]["descoped_tasks"], 0)
        self.assertEqual(a["stats"]["tasks_total"], 4)
        self.assertEqual(a["stats"]["unassigned_total"], 9)

    def test_tolerates_malformed_plan_descoping_and_missing_tasks(self) -> None:
        # 1) empty architecture plan -> a stable empty view; every task is unassigned.
        session = self._session(xintegr=False)
        a = self._arch(session, plan={}, descoping=None)
        self.assertEqual(a["schema_version"], "arch-view/v1")
        self.assertEqual(a["modules"], [])
        self.assertEqual(a["xintegr"], [])
        self.assertEqual(a["cross_links"], [])
        self.assertEqual(a["arbitration"], [])
        self.assertFalse(a["descoping"]["active"])
        self.assertEqual(len(a["unassigned"]), 13)
        self.assertEqual(a["stats"]["modules_total"], 0)
        self.assertEqual(a["stats"]["tasks_total"], 0)
        self.assertEqual(a["stats"]["unassigned_total"], 13)
        self.assertEqual(a["tiers"]["Q3"]["count"], 13)

        # 2) badly shaped plan / descoping: never raises, shape stays stable.
        plan = {
            "schema_version": "arch-plan/v1",
            "modules": [
                {"module_id": "M01", "title": None, "task_ids": ["SYS-001"]},
                "bad-entry",
                {"title": "no module id"},
                {"module_id": "M02", "task_ids": ["SYS-001", "GHOST-T", None, 3, ""]},
            ],
            "cross_links": [
                None,
                {"link_id": "L1", "from_task": "SYS-001", "to_task": "GHOST-T", "kind": "contract"},
                {"from_task": "NAR-001", "to_task": "SYS-001"},
                {"link_id": "L3", "from_task": "GHOST-T", "to_task": "SYS-001"},
                {"link_id": "L4", "from_task": "NAR-001", "to_task": "SYS-001", "kind": "bogus", "hard": 0},
            ],
            "xintegr": [
                None,
                "bad",
                {"node_id": "XINTEG-MISSING", "title": "缺", "trigger_task_ids": ["SYS-001", "NOPE"]},
                {"title": "无 id"},
            ],
            "arbitration": [None, {"participants": "SYS-001"}, {"participants": ["SYS-001", "SYS-002"], "constraint": "c"}],
            "risks": "notalist",
        }
        bad_descoping = {
            "tiers": "bad",
            "proposals": [
                None,
                {"status": "weird", "changes": "bad"},
                {"proposal_id": "P1", "status": "pending"},
            ],
            "summary": "bad",
        }
        weird = self._arch(session, plan=plan, descoping=bad_descoping)
        self.assertEqual(weird["schema_version"], "arch-view/v1")
        self.assertTrue(weird["modules"])
        for module in weird["modules"]:
            self.assertIsInstance(module["module_id"], str)
            self.assertIn(module["state"], {"DONE", "ACTIVE", "PARTIAL", "PENDING", "EMPTY"})
            for task in module["tasks"]:
                self.assertIn(task["task_id"], session.tasks)
        missing = [tid for m in weird["modules"] for tid in m["missing_task_ids"]]
        self.assertIn("GHOST-T", missing)
        for link in weird["cross_links"]:
            self.assertIn(link["status"], ARCH_LINK_STATUSES)
        ghost_links = [l for l in weird["cross_links"] if "GHOST-T" in (l["from_task"], l["to_task"])]
        self.assertTrue(ghost_links)
        self.assertTrue(all(l["status"] == "unknown" for l in ghost_links))
        self.assertEqual([x["node_id"] for x in weird["xintegr"]], ["XINTEG-MISSING"])
        self.assertEqual(weird["xintegr"][0]["state"], "MISSING")
        self.assertEqual(weird["xintegr"][0]["state_label"], "未生成")
        self.assertEqual(weird["xintegr"][0]["status_zh"], "未生成")
        self.assertEqual(weird["xintegr"][0]["depends_on"], ["SYS-001", "NOPE"])
        # unassigned never drops session tasks that no valid module claimed
        assigned = {t["task_id"] for m in weird["modules"] for t in m["tasks"]}
        unassigned_ids = {t["task_id"] for t in weird["unassigned"]}
        self.assertEqual(assigned | unassigned_ids, set(session.tasks))
        self.assertEqual(assigned & unassigned_ids, set())
        self.assertTrue(set(weird["unassigned"][0].keys()) >= {"task_id", "state", "quality_tier", "descoped", "descoping"})
        bd = weird["descoping"]
        self.assertIsInstance(bd["pending_count"], int)
        self.assertGreaterEqual(bd["pending_count"], 1)
        self.assertTrue(bd["active"])
        self.assertIsInstance(bd["summary"], dict)
        self.assertEqual(len(bd["proposals"]), 2)
        for proposal in bd["proposals"]:
            self.assertIn(proposal["status"], {"pending", "approved", "rejected"})
            self.assertIn("status_zh", proposal)
            self.assertIsInstance(proposal["changes"], list)
        self.assertIn("P1", [p["proposal_id"] for p in bd["proposals"]])

        # 3) partially broken descoping tiers: invalid entries degrade to Q3, valid Q2 applies.
        partial = self._arch(
            session,
            plan={"modules": [{"module_id": "M01", "task_ids": ["SYS-001"]}]},
            descoping={
                "schema_version": "descoping/v1",
                "tiers": {
                    "SYS-001": "notadict",
                    "NAR-001": {"tier": "Q9"},
                    "ART-001": {"tier": "Q2"},
                },
                "proposals": [
                    {
                        "proposal_id": "P1",
                        "status": "pending",
                        "changes": [{"task_id": "SYS-001", "from_tier": "Q3", "to_tier": "Q2"}],
                    }
                ],
            },
        )
        unassigned = {t["task_id"]: t for t in partial["unassigned"]}
        self.assertEqual(unassigned["ART-001"]["quality_tier"], "Q2")
        self.assertTrue(unassigned["ART-001"]["descoped"])
        self.assertFalse(unassigned["ART-001"]["descoping"]["from"])
        self.assertEqual(unassigned["NAR-001"]["quality_tier"], "Q3")
        self.assertFalse(unassigned["NAR-001"]["descoped"])
        # SYS-001 在畸形 plan 里被唯一合法模块 M01 认领，应出现在模块内而不是 unassigned。
        self.assertNotIn("SYS-001", unassigned)
        m01_task = partial["modules"][0]["tasks"][0]
        self.assertEqual(m01_task["task_id"], "SYS-001")
        self.assertEqual(m01_task["quality_tier"], "Q3")
        self.assertFalse(m01_task["descoped"])
        self.assertEqual(partial["descoping"]["descoped_count"], 1)
        self.assertEqual(partial["descoping"]["pending_count"], 1)
        self.assertTrue(partial["descoping"]["active"])
        self.assertEqual(partial["tiers"]["Q2"]["task_ids"], ["ART-001"])
        self.assertEqual(partial["tiers"]["Q3"]["count"], 12)
        self.assertEqual(partial["tiers"]["Q3"]["task_ids"], sorted(k for k in session.tasks if k != "ART-001"))
        self.assertEqual(partial["stats"]["descoped_tasks"], 1)
        # module stays consistent with the task projection (SYS-001: Q3, not descoped)
        m01 = partial["modules"][0]
        self.assertEqual(m01["tasks"][0]["quality_tier"], "Q3")
        self.assertFalse(m01["tasks"][0]["descoped"])

    def test_architecture_frontend_assets_and_node_harness(self) -> None:
        app_js = (REPO_ROOT / "frontend" / "app.js").read_text(encoding="utf-8")
        index_html = (REPO_ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
        styles_css = (REPO_ROOT / "frontend" / "styles.css").read_text(encoding="utf-8")
        # v7.1：单一统一制作工作流 DAG 视图（移除四阶段泳道双视图切换）
        self.assertIn("workflow_dag.js", index_html)
        self.assertIn('id="btn-open-arch-standalone"', index_html)
        self.assertNotIn("模块脉络", index_html)
        self.assertNotIn('data-dag-view="swimlane"', index_html)
        self.assertNotIn("四阶段泳道", index_html)
        # architecture renderer functions and data hooks
        for needle in (
            "function renderArchitecture(",
            "function buildArchitectureHtml(",
            "function normalizeArchitecture(",
            "function buildArchitectureEdgesSvg(",
            "function bindArchitectureEvents(",
            "data.architecture",
            "data-arch-module",
            "data-arch-task",
            "data-arch-xintegr",
            "data-arch-edge",
            "data-arch-proposal",
            "data-arch-pending",
        ):
            self.assertIn(needle, app_js)
        # legacy renderers are kept (fallback + old tests keep working)
        for needle in ("function renderTopology(", "function renderDag(", "function buildTopologyHtml("):
            self.assertIn(needle, app_js)
        # architecture map styling exists and is appended (legacy rules intact)
        for needle in (".arch-mod-card", ".arch-edge", ".arch-detail-head", ".arch-x-card"):
            self.assertIn(needle, styles_css)
        self.assertIn("renderTopology", app_js)
        # architecture view is pure native JS: no external libraries / CDN imports
        for forbidden in ("https://cdn", "http://cdn", "unpkg.com", "cdn.jsdelivr.net", "import React"):
            self.assertNotIn(forbidden, app_js)

        # Node harness covering normalize/render/focus/click/descoping with a fixture.
        self.assertTrue(ARCH_FRONTEND_TEST.exists(), f"missing {ARCH_FRONTEND_TEST}")
        node = _arch_node()
        proc = subprocess.run(
            [node, str(ARCH_FRONTEND_TEST)],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
        )
        detail = f"node={node}\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        self.assertEqual(proc.returncode, 0, detail)
        self.assertIn("arch_viz_frontend_ok", proc.stdout, detail)

    # -- v6.1 legacy backfill markers + planning UI (旧项目按需补齐模块化 DAG) ------
    def test_architecture_backfill_markers_for_legacy_plans(self) -> None:
        session = self._projected_session()
        # 正常 LLM 规划：不是回填视图。
        normal = self._arch(session)
        self.assertIs(normal["backfill"], False)
        self.assertIs(normal["executable"], True)
        self.assertIsNone(normal["backfill_mode"])
        # source=legacy_backfill + backfill=True → 只读诊断视图标记。
        legacy_plan = _arch_plan()
        legacy_plan["source"] = "legacy_backfill"
        legacy_plan["backfill"] = True
        view = self._arch(session, plan=legacy_plan)
        self.assertIs(view["backfill"], True)
        self.assertIs(view["executable"], False)
        self.assertEqual(view["backfill_mode"], "visual_only")
        self.assertEqual(view["source"], "legacy_backfill")
        # 仅 source=legacy_backfill（缺 backfill 字段）也应识别。
        only_source = _arch_plan()
        only_source["source"] = "legacy_backfill"
        view2 = self._arch(session, plan=only_source)
        self.assertIs(view2["backfill"], True)
        self.assertIs(view2["executable"], False)
        self.assertEqual(view2["backfill_mode"], "visual_only")
        # 仅 backfill=True（source=llm）也应识别。
        only_flag = _arch_plan()
        only_flag["backfill"] = True
        view3 = self._arch(session, plan=only_flag)
        self.assertIs(view3["backfill"], True)
        self.assertIs(view3["executable"], False)
        self.assertEqual(view3["backfill_mode"], "visual_only")
        # 回填标记不改变旧拓扑字段与模块/任务投影。
        self.assertEqual([m["module_id"] for m in view["modules"]], ["M01", "M02", "M03"])
        self.assertEqual(view["stats"]["tasks_total"], normal["stats"]["tasks_total"])
        self.assertEqual(view["stats"]["xintegr_total"], normal["stats"]["xintegr_total"])

    def test_architecture_frontend_planning_assets_and_state_machine(self) -> None:
        app_js = (REPO_ROOT / "frontend" / "app.js").read_text(encoding="utf-8")
        styles_css = (REPO_ROOT / "frontend" / "styles.css").read_text(encoding="utf-8")
        index_html = (REPO_ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
        node_test = (REPO_ROOT / "tests" / "test_arch_viz_frontend.mjs").read_text(encoding="utf-8")

        # 旧架构视图（round-1）与旧拓扑渲染仍在。
        for needle in (
            "function renderArchitecture(",
            "function buildArchitectureHtml(",
            "function renderTopology(",
            "function renderDag(",
            "function renderUnifiedWorkflowDag(",
        ):
            self.assertIn(needle, app_js + index_html)

        # 旧项目 planning 占位 / 自动触发 / 轮询 / 只读横幅 / 禁用提示。
        for needle in (
            "function normalizePlanning(",
            "function resolveArchPlanUi(",
            "function buildArchPlanStateHtml(",
            "function buildArchPlanNoticeHtml(",
            "function buildArchReadonlyBannerHtml(",
            "function archPlanActivateProject(",
            "function archPlanAfterRefresh(",
            "function archPlanEnsurePoll(",
            "function archPlanTrigger(",
            "function archPlanRetry(",
            "function bindArchPlanActions(",
            "function archPlanTestSetContext(",
            "archPlanDeps.post",
            "/architecture/plan",
            "ARCH_PLAN_POLL_MS = 2500",
            "ARCH_PLAN_POLL_MAX_TICKS = 240",
            "data-arch-plan-state",
            "data-arch-plan-retry",
            "data-arch-readonly",
            'class="arch-plan-notice"',
            "backfill_mode",
            "arch.executable === false",
            "executable: typeof raw.executable === \"boolean\"",
            "archPlanSyncTopology(topologyMeta)",
            "archPlanAfterRefresh(reqPid)",
        ):
            self.assertIn(needle, app_js, f"frontend/app.js missing {needle!r}")
        self.assertIn("archPlanActivateProject(reqPid)", app_js)
        # Item 43 将切项目防竞态守卫升级为项目 + 会话序号联合早退；
        # 结构/正则校验（不再锁死旧单条件字面子串），零改动前端业务行为。
        self.assertRegex(
            app_js,
            re.compile(
                r"if\s*\(\s*reqPid\s*!==\s*currentProjectId\s*\|\|\s*"
                r"mySessionSeq\s*<\s*sessionAppliedSeq\s*\)\s*return;"
            ),
            "frontend/app.js missing joint project/session-sequence race guard",
        )

        # 占位/横幅/禁用提示样式（追加在旧样式之后，不影响旧规则）。
        for needle in (
            ".arch-plan-wrap",
            ".arch-plan-state",
            ".arch-plan-spinner",
            ".arch-plan-retry",
            ".arch-plan-notice",
            ".arch-plan-notice-badge",
            ".arch-readonly-banner",
            ".arch-plan-wrap .arch-plan-state",
        ):
            self.assertIn(needle, styles_css, f"frontend/styles.css missing {needle!r}")
        # 视图占位只使用原生 JS，无外部依赖。
        for forbidden in ("https://cdn", "http://cdn", "unpkg.com", "cdn.jsdelivr.net", "import React"):
            self.assertNotIn(forbidden, app_js)

        # Node 状态机断言（假 DOM 驱动 renderDagView/renderArchitecture）必须存在。
        for needle in (
            "planning / 旧项目按需补齐模块化 DAG",
            "auto: missing+can_generate issues exactly one POST",
            "auto: ready topology → module-map architecture view rendered automatically",
            "planning: existing planning state shows placeholder (no old topology flash)",
            "failed: error text + 重试规划 button visible",
            "retry: click posts {force:true}",
            "retry: polling stops after failed status",
            "post-error: failed placeholder shows thrown error message",
            "fast-ready: architecture view rendered right after POST returns ready",
            "visual_only: readonly banner present",
            "visual_only: banner shows exact copy",
            "markers: executable=false view renders readonly banner",
            "markers: normal executable architecture has no readonly banner",
            "disabled: legacy topology markup rendered as fallback",
            "legacy: old topology rendered",
            "switch: activating another project clears old poll timer",
            "switch: stale pid auto-trigger/retry rejected (no POST for old project)",
            "switch: previously auto-attempted project is not auto-POSTed again on revisit",
            "timeout: polling bounded by ARCH_PLAN_POLL_MAX_TICKS",
        ):
            self.assertIn(needle, node_test, f"test_arch_viz_frontend.mjs missing {needle!r}")

        # Node harness 全量执行（含 round-1 架构视图 + round-2 planning 状态机）。
        node = _arch_node()
        proc = subprocess.run(
            [node, str(ARCH_FRONTEND_TEST)],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
        )
        detail = f"node={node}\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        self.assertEqual(proc.returncode, 0, detail)
        self.assertIn("arch_viz_frontend_ok", proc.stdout, detail)


if __name__ == "__main__":
    unittest.main()
