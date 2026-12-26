"""Tests for Requirement 3: Left-to-Right workflow_dag projection + L3 real-time station_board + Node frontend tests."""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest
from types import SimpleNamespace

from execution_plane.capacity import DEFAULT_LIMITS, build_station_board
from orchestrator.engine import OrchestratorEngine
from orchestrator.topology import build_project_topology
from se_contracts.schemas import TaskKind


REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURE_V1 = REPO_ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
NODE_WF_TEST = REPO_ROOT / "tests" / "test_workflow_dag_frontend.mjs"


class TestStationBoardBackend(unittest.TestCase):
    def test_build_station_board_reports_free_full_active_queued_and_cross_project(self) -> None:
        now = time.time()
        session = SimpleNamespace(
            project_id="proj-a",
            spec_version="v1.0.0",
            tasks={
                "SYS-001": SimpleNamespace(title="核心控油规则", kind=TaskKind.SYS),
                "SYS-002": SimpleNamespace(title="沙漏计时器", kind=TaskKind.SYS),
                "SYS-003": SimpleNamespace(title="终局结算", kind=TaskKind.SYS),
                "ART-001": SimpleNamespace(title="暴雨灯塔主场景", kind=TaskKind.ART),
                "AUD-001": SimpleNamespace(title="海雾汽笛音效", kind=TaskKind.AUD),
            },
        )
        current_plan = {
            "groups": {
                "TG-M01": {"task_ids": ["SYS-001", "SYS-002", "SYS-003", "ART-001"]},
                "TG-M02": {"task_ids": ["AUD-001"]},
            },
            "dispatched": {
                "TG-M01": {
                    "items": {
                        "SYS-001": {
                            "discipline": "system",
                            "state": "EXECUTING",
                            "source_task_id": "SYS-001",
                            "claim": {"worker_id": "ai-sys-1", "claim_token": "SECRET_TOKEN", "expires_at": now + 300},
                        },
                        "SYS-002": {
                            "discipline": "system",
                            "state": "EXECUTING",
                            "source_task_id": "SYS-002",
                            "claim": {"worker_id": "ai-sys-2", "expires_at": now + 300},
                        },
                        "SYS-003": {
                            "discipline": "system",
                            "state": "QUEUED",
                            "source_task_id": "SYS-003",
                        },
                        "ART-001": {
                            "discipline": "art",
                            "state": "PENDING_GOD",
                            "source_task_id": "ART-001",
                        },
                    }
                }
            },
        }
        other_plan = {
            "dispatched": {
                "TG-OTHER": {
                    "items": {
                        "SYS-900": {
                            "discipline": "system",
                            "state": "EXECUTING",
                            "claim": {"worker_id": "other-1", "expires_at": now + 300},
                        },
                        "SYS-901": {
                            "discipline": "system",
                            "state": "EXECUTING",
                            "claim": {"worker_id": "other-2", "expires_at": now + 300},
                        },
                    }
                }
            }
        }
        board = build_station_board(
            [current_plan, other_plan],
            current_plan,
            session,
            DEFAULT_LIMITS,
            now,
            integration={"state": "COLLECTING", "counts": {"merged": 1, "verifying": 0}, "expected_merged": 1, "expected_total": 3},
        )
        self.assertEqual(board["schema_version"], "station-board/v1")
        self.assertEqual(board["source"], "execution_live")
        self.assertEqual(board["total"]["used"], 4)
        self.assertEqual(board["total"]["limit"], 10)
        self.assertEqual(board["total"]["free"], 6)
        self.assertFalse(board["total"]["is_full"])

        by_id = {s["station_id"]: s for s in board["stations"]}
        sys_st = by_id["system"]
        self.assertEqual(sys_st["used"], 4)
        self.assertEqual(sys_st["limit"], 4)
        self.assertEqual(sys_st["free"], 0)
        self.assertTrue(sys_st["is_full"])
        self.assertEqual(sys_st["project_used"], 2)
        self.assertEqual(sys_st["other_projects_used"], 2)
        self.assertEqual(len(sys_st["active_tasks"]), 2)
        self.assertNotIn("claim_token", str(sys_st["active_tasks"]))
        self.assertEqual(sys_st["queued_tasks"][0]["task_id"], "SYS-003")
        self.assertEqual(sys_st["queued_tasks"][0]["wait_reason"], "等待空余工位")

        aud_st = by_id["audio"]
        self.assertEqual(aud_st["used"], 0)
        self.assertEqual(aud_st["free"], 3)
        self.assertFalse(aud_st["is_full"])
        self.assertEqual(aud_st["queued_tasks"][0]["task_id"], "AUD-001")
        self.assertEqual(aud_st["queued_tasks"][0]["wait_reason"], "等待编排派发")

        rev_st = by_id["review"]
        self.assertEqual(len(rev_st["active_tasks"]), 1)
        self.assertEqual(rev_st["active_tasks"][0]["task_id"], "ART-001")


class TestWorkflowDagProjection(unittest.TestCase):
    def test_workflow_dag_v2_flat_graph_without_hardcoded_columns(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            hdir = root / "handoff" / "xiyou-nverguo" / "v1.0.0"
            shutil.copytree(FIXTURE_V1, hdir)
            cfg = {
                "state_root": str(root / ".orchestrator"),
                "workspace_root": str(root / "workspace"),
                "handoff_root": str(root / "handoff"),
                "qa_verifier": {"mode": "mock"},
                "dag_architect": {"mode": "deterministic", "enabled": True},
                "test_mode": {"all_workers_mock": True},
            }
            eng = OrchestratorEngine(cfg, base_dir=root, force_mock=True)
            sess, _ = eng.load_project(hdir)
            ov = eng.get_execution_overview(sess.project_id)
            arch_plan = (eng._get_architecture_display(sess.project_id, sess.spec_version) or {}).get("plan")
            topo = build_project_topology(sess, eng._get_bundle(sess), ov, architecture=arch_plan)

            wf = topo["workflow_dag"]
            self.assertEqual(wf["schema_version"], "workflow-dag/v2")
            self.assertNotIn("columns", wf, "workflow-dag/v2 must NOT hardcode fixed stage columns")
            self.assertIsInstance(wf["nodes"], list)
            self.assertIsInstance(wf["edges"], list)

            all_node_ids = {n["id"] for n in wf["nodes"]}
            self.assertIn("BOOTSTRAP", all_node_ids)
            self.assertIn("FINAL-DELIVERABLE", all_node_ids)
            for edge in wf["edges"]:
                self.assertIn(edge["from"], all_node_ids, edge)
                self.assertIn(edge["to"], all_node_ids, edge)

            # Directed layout edges must form a strict DAG (zero cycles via Kahn check)
            directed_edges = [e for e in wf["edges"] if e.get("directed") and not e.get("is_cyclic_back")]
            indeg = {nid: 0 for nid in all_node_ids}
            adj = {nid: [] for nid in all_node_ids}
            for e in directed_edges:
                adj[e["from"]].append(e["to"])
                indeg[e["to"]] += 1
            q = [nid for nid, d in indeg.items() if d == 0]
            visited = 0
            while q:
                u = q.pop(0)
                visited += 1
                for v in adj[u]:
                    indeg[v] -= 1
                    if indeg[v] == 0:
                        q.append(v)
            self.assertEqual(visited, len(all_node_ids), "directed layout spine must be strictly acyclic")

            # Final deliverable must have incoming edges
            incoming_deliv = [e for e in wf["edges"] if e["to"] == "FINAL-DELIVERABLE"]
            self.assertTrue(incoming_deliv, "Final deliverable sink must have incoming edges")

            # Station fallback must contain 5 producer + 2 observer stations
            fb = wf["station_fallback"]
            self.assertEqual(fb["source"], "orchestrator_fallback")
            self.assertEqual(len(fb["stations"]), 7)

    def test_workflow_dag_v2_extracts_module_combine_and_post_merge_dependencies(self) -> None:
        """Arbitrary topology: M01 -> M03 (combine), M01+M02 -> INTEG-GDD-A -> M04 -> FINAL."""
        sess = SimpleNamespace(
            project_id="proj-arbitrary",
            project_name="自由拓扑测试项目",
            spec_version="v1.0.0",
            project_state="RUNNING",
            edges=[],
            tasks={
                "TECH-001": SimpleNamespace(task_id="TECH-001", title="底座", kind="TECH", priority="P0", state="SUCCEEDED", depends_on=[]),
                "SYS-001": SimpleNamespace(task_id="SYS-001", title="核心系统", kind="SYS", gdd_ref="GDD-A", priority="P0", state="SUCCEEDED", depends_on=["TECH-001"]),
                "ART-001": SimpleNamespace(task_id="ART-001", title="美术资源", kind="ART", gdd_ref="GDD-A", priority="P0", state="RUNNING", depends_on=["TECH-001"]),
                "SYS-003": SimpleNamespace(task_id="SYS-003", title="衍生玩法", kind="SYS", gdd_ref="GDD-B", priority="P1", state="PENDING", depends_on=["SYS-001"]),
                "INTEG-GDD-A": SimpleNamespace(task_id="INTEG-GDD-A", title="核心合体 · 模块联调", kind="INTEG", gdd_ref="GDD-A", priority="P0", state="PENDING", depends_on=["SYS-001", "ART-001"]),
                "SYS-004": SimpleNamespace(task_id="SYS-004", title="合体后扩展", kind="SYS", gdd_ref="GDD-C", priority="P1", state="PENDING", depends_on=["INTEG-GDD-A"]),
                "QA-FINAL": SimpleNamespace(task_id="QA-FINAL", title="终验", kind="QA_FINAL", priority="P0", state="PENDING", depends_on=["SYS-003", "SYS-004"]),
            },
        )
        arch = {
            "source": "llm",
            "modules": [
                {"module_id": "M01", "title": "核心系统", "gdd_ref": "GDD-A", "core": True},
                {"module_id": "M02", "title": "美术表现", "gdd_ref": "GDD-A", "core": True},
                {"module_id": "M03", "title": "结合M01的衍生模块", "gdd_ref": "GDD-B", "core": False},
                {"module_id": "M04", "title": "合体后再派生模块", "gdd_ref": "GDD-C", "core": False},
            ],
            "tasks": [
                {"task_id": "SYS-001", "module_id": "M01"},
                {"task_id": "ART-001", "module_id": "M02"},
                {"task_id": "SYS-003", "module_id": "M03"},
                {"task_id": "SYS-004", "module_id": "M04"},
            ],
            "cross_links": [
                {"link_id": "L-1", "from_module": "M01", "to_module": "M02", "from_task": "SYS-001", "to_task": "ART-001", "kind": "contract", "hard": False, "symbols": ["ST_PHASE"]},
            ],
            "xintegr": [],
        }
        topo = build_project_topology(sess, None, {}, architecture=arch)
        wf = topo["workflow_dag"]
        self.assertEqual(wf["schema_version"], "workflow-dag/v2")
        edges = wf["edges"]
        pairs = {(e["from"], e["to"]): e["relation"] for e in edges}
        # M01 -> M03 hard dependency from SYS-003.depends_on=["SYS-001"]
        self.assertIn(("M01", "M03"), pairs)
        # M01 -> M02 contract combine edge
        self.assertEqual(pairs.get(("M01", "M02")), "combine")
        # INTEG-GDD-A -> M04 post-merge derivation edge
        self.assertIn(("INTEG-GDD-A", "M04"), pairs)
        # combines_from populated on M02 and M03
        node_map = {n["id"]: n for n in wf["nodes"]}
        self.assertTrue(any(c["id"] == "M01" for c in node_map["M02"]["combines_from"]))
        self.assertTrue(any(c["id"] == "M01" for c in node_map["M03"]["combines_from"]))

    def test_workflow_dag_v2_minimal_3_node_project(self) -> None:
        """Minimal 3-node project: TECH-001 -> M01 -> QA-FINAL (no INTEG/XINTEG)."""
        sess = SimpleNamespace(
            project_id="proj-mini",
            project_name="极简三节点项目",
            spec_version="v1.0.0",
            project_state="RUNNING",
            edges=[],
            tasks={
                "TECH-001": SimpleNamespace(task_id="TECH-001", title="底座", kind="TECH", priority="P0", state="SUCCEEDED", depends_on=[]),
                "SYS-001": SimpleNamespace(task_id="SYS-001", title="主循环", kind="SYS", gdd_ref="GDD-1", priority="P0", state="RUNNING", depends_on=["TECH-001"]),
                "QA-FINAL": SimpleNamespace(task_id="QA-FINAL", title="终验", kind="QA_FINAL", priority="P0", state="PENDING", depends_on=["SYS-001"]),
            },
        )
        topo = build_project_topology(sess, None, {}, architecture=None)
        wf = topo["workflow_dag"]
        self.assertEqual(len(wf["nodes"]), 3)
        pairs = {(e["from"], e["to"]) for e in wf["edges"]}
        self.assertIn(("BOOTSTRAP", "TG-GDD-1"), pairs)
        self.assertIn(("TG-GDD-1", "FINAL-DELIVERABLE"), pairs)

    def test_node_workflow_dag_frontend_geometry_zero_overlap_and_stations(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node executable not available")
        proc = subprocess.run(
            [node, str(NODE_WF_TEST)],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        self.assertIn("workflow_dag_frontend_ok", proc.stdout)


if __name__ == "__main__":
    unittest.main()
