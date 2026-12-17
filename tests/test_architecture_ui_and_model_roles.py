# -*- coding: utf-8 -*-
"""v6.1 UI-truth tests: legacy architecture backfill (visual-only), planning contract,
HTTP topology/architecture routes and DAG-architect model role wiring.

Covers the follow-up bug report: an existing legacy project showed the old
topology only, and the model center had no DAG-architect agent.
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from orchestrator.architect_registry import ARCHITECT_ROLE
from orchestrator.engine import OrchestratorEngine
from orchestrator.execution_channel import InMemoryExecutionChannel
from orchestrator.server import OrchestratorHTTPServer
from se_contracts.model_pool import L2_QA_ROLE
from se_contracts.state_owner import force_rmtree
from model_library import ModelLibraryStore, ModelPoolStore

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_V1 = REPO_ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"


def _config(tmp_dir: Path) -> dict:
    return {
        "state_root": str(tmp_dir / "state"),
        "workspace_root": str(tmp_dir / "workspace"),
        "ingest": {"auxiliary_files": "compat"},
        "qa_model": {"mode": "mock", "vision": True, "timeout_sec": 60},
        "policy": {"max_attempts": 3, "human_spot_check": [], "oversized_task_hours": 16},
        "budget": {"project_cost_cap": 50.0, "project_call_cap": 2000, "per_attempt_call_cap": 40},
        "estimation": {"mode": "baseline", "rework_ratio": 0.5},
        "test_mode": {"all_workers_mock": True},
    }


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="rjgc_ui_arch_"))
        self.eng = OrchestratorEngine(
            _config(self._tmp),
            base_dir=REPO_ROOT,
            force_mock=True,
            channel=InMemoryExecutionChannel(blob_root=self._tmp / "blobs"),
        )
        self.sess, _mode = self.eng.load_project(FIXTURE_V1, auxiliary_mode="compat")
        self.pid = self.sess.project_id

    def tearDown(self) -> None:
        force_rmtree(self._tmp)


class TestLegacyBackfillContract(_Base):
    def test_legacy_project_gets_visual_only_backfill_without_touching_execution(self) -> None:
        baseline = len(self.sess.tasks)
        self.assertIsNone(self.eng._get_architecture(self.pid))

        status = self.eng.get_architecture_status(self.pid)
        self.assertEqual(status["status"], "ready")
        self.assertEqual(status["backfill_mode"], "visual_only")
        self.assertEqual(status["source"], "legacy_backfill")
        self.assertFalse(status["planning"])

        display = self.eng._get_architecture_display(self.pid)
        self.assertTrue(display["backfill"])
        plan = display["plan"]
        self.assertEqual(plan["source"], "legacy_backfill")
        self.assertTrue(plan["backfill"])
        modules = plan["modules"]
        self.assertGreaterEqual(len(modules), 2, "legacy project must be split into multiple modules")
        self.assertEqual(sum(len(m["task_ids"]) for m in modules), baseline)
        self.assertTrue(plan["cross_links"], "backfill must keep module cross links for integration view")
        # display-only: never persisted as executable architecture, session untouched
        self.assertIsNone(self.eng._get_architecture(self.pid))
        self.assertEqual(len(self.eng.get_session(self.pid).tasks), baseline)
        self.assertFalse(any(str(t).startswith("XINTEG-") for t in self.eng.get_session(self.pid).tasks))

        ov = self.eng.get_execution_overview(self.pid)
        arch = ov["architecture"]
        self.assertIsNotNone(arch)
        self.assertTrue(arch["backfill"])
        self.assertFalse(arch["executable"])
        self.assertEqual(arch["backfill_mode"], "visual_only")
        self.assertEqual(arch["module_count"], len(modules))
        self.assertEqual(arch["task_count"], baseline)

    def test_planning_endpoint_is_idempotent_for_legacy_and_never_mutates_tasks(self) -> None:
        before = sorted(self.eng.get_session(self.pid).tasks.keys())
        first = self.eng.start_architecture_planning(self.pid)
        second = self.eng.start_architecture_planning(self.pid, force=True)
        self.assertEqual(first["status"], "ready")
        self.assertEqual(second["status"], "ready")
        self.assertEqual(second["backfill_mode"], "visual_only")
        self.assertEqual(sorted(self.eng.get_session(self.pid).tasks.keys()), before)


class TestArchitectureHTTPRoutes(_Base):
    def setUp(self) -> None:
        super().setUp()
        self.srv = OrchestratorHTTPServer(("127.0.0.1", 0), self.eng, REPO_ROOT / "frontend")
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.srv.server_port}"

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        super().tearDown()

    def _req(self, path: str, body: dict | None = None) -> tuple[int, dict]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(self.base + path, data=data, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:  # type: ignore[name-defined]
            return exc.code, json.loads(exc.read().decode("utf-8") or "{}")

    def test_topology_and_architecture_expose_backfill_and_planning(self) -> None:
        code, topo = self._req(f"/api/projects/{self.pid}/topology")
        self.assertEqual(code, 200)
        self.assertIn("architecture", topo)
        self.assertTrue(topo["architecture"]["backfill"])
        self.assertFalse(topo["architecture"]["executable"])
        self.assertEqual(topo["architecture"]["backfill_mode"], "visual_only")
        self.assertIn("planning", topo)
        self.assertEqual(topo["planning"]["status"], "ready")
        self.assertEqual(topo["planning"]["backfill_mode"], "visual_only")
        self.assertTrue(topo["architecture"]["modules"])

        code, arch = self._req(f"/api/projects/{self.pid}/architecture")
        self.assertEqual(code, 200)
        self.assertTrue(arch["enabled"])
        self.assertFalse(arch["executable"])
        self.assertTrue(arch["backfill"])
        self.assertIsNotNone(arch["plan"])

    def test_post_architecture_plan_returns_ready_status(self) -> None:
        code, res = self._req(f"/api/projects/{self.pid}/architecture/plan", {})
        self.assertEqual(code, 200)
        self.assertEqual(res["status"], "ready")
        self.assertEqual(res["backfill_mode"], "visual_only")
        code, res2 = self._req(f"/api/projects/{self.pid}/architecture/plan", {"force": True})
        self.assertEqual(code, 200)
        self.assertEqual(res2["status"], "ready")

    def test_architect_model_settings_route(self) -> None:
        code, snap = self._req("/api/settings/architect-model")
        self.assertEqual(code, 200)
        role = snap.get("role") or ARCHITECT_ROLE
        self.assertEqual(role, ARCHITECT_ROLE)
        self.assertIn("architect", snap)
        code, _ = self._req("/api/settings/architect-model", {"architect": {"mode": "mock", "model": "mock-arch-route"}})
        self.assertEqual(code, 200)
        code, snap2 = self._req("/api/settings/architect-model")
        self.assertEqual(code, 200)
        self.assertEqual(snap2["architect"]["model"], "mock-arch-route")


class TestModelRoleWiring(_Base):
    def test_composite_registry_exposes_both_orchestrator_roles(self) -> None:
        snap = self.eng.orchestrator_registry.get_settings_snapshot()
        self.assertEqual(snap["layer"], "orchestrator")
        self.assertEqual(sorted(snap["roles"].keys()), [ARCHITECT_ROLE, L2_QA_ROLE])
        self.assertTrue(snap["force_mock"])

    def test_apply_architect_settings_does_not_touch_qa_and_vice_versa(self) -> None:
        qa_before = self.eng.qa_registry.get_qa_spec().get("model")
        self.eng.orchestrator_registry.apply_settings(
            {"agents": [{"key": ARCHITECT_ROLE, "adapter": "mock", "mode": "mock", "model": "mock-arch-1"}]}
        )
        self.assertEqual(self.eng.arch_registry.get_arch_spec()["model"], "mock-arch-1")
        self.assertEqual(self.eng.qa_registry.get_qa_spec().get("model"), qa_before)

        self.eng.orchestrator_registry.apply_settings(
            {"agents": [{"key": L2_QA_ROLE, "adapter": "mock", "mode": "mock", "model": "mock-qa-9"}], "force_mock": True}
        )
        self.assertEqual(self.eng.qa_registry.get_qa_spec()["model"], "mock-qa-9")
        self.assertEqual(self.eng.arch_registry.get_arch_spec()["model"], "mock-arch-1")

    def test_model_registry_options_include_dag_architect_worker(self) -> None:
        lib = ModelLibraryStore(self._tmp / "_model_library.json")
        keys = {str(w.get("key")) for w in lib.expand_orchestrator_workers()}
        self.assertIn(ARCHITECT_ROLE, keys)
        self.assertIn(L2_QA_ROLE, keys)

        pool = ModelPoolStore(self._tmp / "_model_pool.json", auto_discover=False, allow_cli=True, exclude_expensive=False)
        keys2 = {str(w.get("key")) for w in pool.expand_orchestrator_workers()}
        self.assertIn(ARCHITECT_ROLE, keys2)
        self.assertIn(L2_QA_ROLE, keys2)


if __name__ == "__main__":
    unittest.main()
