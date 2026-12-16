"""Tests for the read-only visualization topology + module/group DAG rendering."""

from __future__ import annotations

import hashlib
import json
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
        self.assertEqual(summary["group_count"], 3)
        self.assertEqual(summary["production_group_count"], 2)
        self.assertEqual(summary["bootstrap_group_count"], 1)
        self.assertEqual(summary["module_count"], 2)
        self.assertEqual(summary["integration_count"], 2)
        self.assertEqual(summary["qa_count"], 1)
        self.assertEqual(summary["task_count"], 12)
        self.assertEqual(summary["landing_count"], 2)
        self.assertEqual(summary["checkpoint_count"], 3)
        self.assertEqual(summary["edge_count"], 6)
        self.assertEqual(summary["bootstrap_unlock_count"], 2)
        self.assertEqual(summary["inter_group_dependency_count"], 0)
        self.assertEqual(summary["parallel_module_count"], 2)
        self.assertIn("模块组并行", summary["insight"])
        self.assertIn("并非无序平铺", summary["insight"])

        groups = {g["group_id"]: g for g in topo["groups"]}
        self.assertEqual(list(groups), ["TG-BOOTSTRAP-TECH", "TG-GDD-M01", "TG-GDD-M02"])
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
        self.assertEqual(set(integrations), {"INTEG-GDD-M01", "INTEG-GDD-M02"})
        self.assertEqual(integrations["INTEG-GDD-M01"]["waiting_groups"], ["TG-GDD-M01"])
        self.assertEqual(integrations["INTEG-GDD-M01"]["module_checkpoints"], ["TG-GDD-M01-M1"])
        self.assertEqual(integrations["INTEG-GDD-M01"]["upstream_task_count"], 4)
        qa = topo["qa_nodes"][0]
        self.assertEqual(qa["task_id"], "QA-FINAL")
        self.assertEqual(sorted(qa["waiting_integrations"]), ["INTEG-GDD-M01", "INTEG-GDD-M02"])

        edges = {(e["from"], e["to"], e["kind"]) for e in topo["edges"]}
        self.assertIn(("TG-BOOTSTRAP-TECH", "TG-GDD-M01", "dependency"), edges)
        self.assertIn(("TG-GDD-M01", "INTEG-GDD-M01", "merge"), edges)
        self.assertIn(("INTEG-GDD-M01", "QA-FINAL", "qa"), edges)
        self.assertEqual(topo["critical_path"]["nodes"], [
            "TG-BOOTSTRAP-TECH",
            "TG-GDD-M01",
            "INTEG-GDD-M01",
            "QA-FINAL",
        ])
        self.assertEqual(
            topo["critical_path"]["edges"],
            [
                ["TG-BOOTSTRAP-TECH", "TG-GDD-M01"],
                ["TG-GDD-M01", "INTEG-GDD-M01"],
                ["INTEG-GDD-M01", "QA-FINAL"],
            ],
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
        self.assertEqual(topo["summary"]["inter_group_dependency_count"], 1)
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
        self.assertIn('data-dag-view="topology"', html)
        self.assertIn('data-dag-view="swimlane"', html)
        self.assertIn("模块脉络", html)
        self.assertIn("四阶段泳道", html)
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
        self.assertEqual(summary["group_count"], 9)
        self.assertEqual(summary["production_group_count"], 8)
        self.assertEqual(summary["bootstrap_group_count"], 1)
        self.assertEqual(summary["module_count"], 8)
        self.assertEqual(summary["integration_count"], 8)
        self.assertEqual(summary["qa_count"], 1)
        self.assertEqual(summary["task_count"], 73)
        self.assertEqual(summary["landing_count"], 10)
        self.assertEqual(summary["checkpoint_count"], 9)
        self.assertEqual(summary["edge_count"], 24)
        self.assertEqual(summary["session_edge_count"], 134)
        self.assertEqual(summary["bootstrap_unlock_count"], 8)
        self.assertEqual(summary["inter_group_dependency_count"], 0)
        self.assertEqual(summary["parallel_module_count"], 8)
        self.assertEqual(summary["integration_rule_count"], 28)
        self.assertEqual(summary["cross_module_interaction_count"], 28)

        groups = {g["group_id"]: g for g in topo["groups"]}
        self.assertEqual(len(groups), 9)
        self.assertEqual(sum(g["task_count"] for g in topo["groups"]), 64)
        prod = [g for g in topo["groups"] if g["group_kind"] == "production"]
        self.assertEqual(sum(g["task_count"] for g in prod), 63)
        self.assertEqual(
            [g["checkpoint"] for g in prod],
            [f"TG-GDD-M0{i}-M1" for i in range(1, 9)],
        )
        self.assertTrue(all(g["depends_on"] == ["TG-BOOTSTRAP-TECH"] for g in prod))
        self.assertEqual(sum(g["landing_count"] for g in prod), 10)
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

        self.assertEqual(len(topo["integrations"]), 8)
        self.assertEqual(len(topo["qa_nodes"]), 1)
        self.assertEqual(topo["qa_nodes"][0]["integration_count"], 8)
        self.assertEqual(topo["critical_path"]["main_path"], ["TECH-001", "SYS-003", "INTEG-GDD-M03", "QA-FINAL"])
        self.assertEqual(
            topo["critical_path"]["nodes"],
            ["TG-BOOTSTRAP-TECH", "TG-GDD-M03", "INTEG-GDD-M03", "QA-FINAL"],
        )
        self.assertEqual(len(topo["critical_path"]["edges"]), 3)
        self.assertEqual(sum(1 for e in topo["edges"] if e["kind"] == "dependency"), 8)
        self.assertEqual(sum(1 for e in topo["edges"] if e["kind"] == "merge"), 8)
        self.assertEqual(sum(1 for e in topo["edges"] if e["kind"] == "qa"), 8)
        self.assertEqual(sum(1 for e in topo["edges"] if e["critical"]), 3)

    def test_topology_api_is_read_only_on_released_like_state(self) -> None:
        state_root = self.root / "state"
        first = self._topology()
        before = _state_snapshot(state_root)
        second = self._topology()
        after = _state_snapshot(state_root)
        self.assertEqual(first, second)
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
