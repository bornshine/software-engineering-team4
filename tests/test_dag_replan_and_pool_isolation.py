"""Tests for contract-safe DAG replanning (force=True) and model-pool isolation."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orchestrator import architecture_planner as ap
from orchestrator.dag_builder import build_task_graph
from orchestrator.engine import OrchestratorEngine
from orchestrator.execution_channel import InMemoryExecutionChannel
from se_contracts.handoff import load_handoff_bundle
from se_contracts.hashing import stable_json_sha256
from se_contracts.model_pool import MODEL_POOL_PATH_ENV, find_model_pool_path
from se_contracts.release_plan import FROZEN_BASIS_SCHEMA_VERSION, acceptance_basis_sha256
from se_contracts.scenario_runner import get_scenario_dir
from se_contracts.state_owner import force_rmtree
from tools import test_gate

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_V2 = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.1.0"


class _FakeArchitectClient:
    def __init__(self, payload=None, exc: Exception | None = None) -> None:
        self.payload = payload
        self.exc = exc
        self.calls: list[tuple[str, str, dict]] = []

    def call_json(self, sys_prompt: str, user_prompt: str, **kwargs):
        self.calls.append((sys_prompt, user_prompt, dict(kwargs)))
        if self.exc is not None:
            raise self.exc
        return copy.deepcopy(self.payload), 100, 200, 0.001


def _engine_cfg(tmp: Path) -> dict:
    return {
        "state_root": str(tmp / "state"),
        "workspace_root": str(tmp / "workspace"),
        "ingest": {"auxiliary_files": "compat"},
        "qa_model": {"mode": "api", "vision": False, "timeout_sec": 30},
        "qa_verifier": {"mode": "api", "provider": "fake", "model": "fake-qa", "vision": False, "timeout_sec": 30},
        "policy": {"max_attempts": 3, "human_spot_check": [], "oversized_task_hours": 16},
        "budget": {"project_cost_cap": 50.0, "project_call_cap": 2000, "per_attempt_call_cap": 40},
        "estimation": {"mode": "baseline", "rework_ratio": 0.5},
        "test_mode": {"all_workers_mock": False},
        "dag_architect": {
            "mode": "api",
            "enabled": True,
            "provider": "fake",
            "model": "fake-arch-v2",
            "api_key_env": "FAKE_ARCH_TEST_KEY",
            "max_repair_rounds": 0,
            "max_attempts": 1,
            "timeout_sec": 5,
            "fallback": "deterministic",
        },
        "descoping": {"enabled": True, "max_steps_per_task": 3},
    }


def _valid_llm_plan(bundle) -> dict:
    baseline = {t.task_id: t for t in build_task_graph(bundle).tasks}
    plan = ap.deterministic_plan(bundle, baseline)
    plan["source"] = "llm"
    plan["strategy_summary"] = "健康模型重新生成的模块化架构方案。"
    return plan


class TestDagReplan(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="se_replan_test_"))
        self.bundle = load_handoff_bundle(FIXTURE_V2)
        self.ch = InMemoryExecutionChannel(blob_root=self.tmp / "blobs")
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "FAKE_ARCH_TEST_KEY": "sk-unit-test",
                MODEL_POOL_PATH_ENV: str(self.tmp / "isolated_pool.json"),
            },
            clear=False,
        )
        (self.tmp / "isolated_pool.json").write_text('{"models": []}\n', encoding="utf-8")
        self.env_patch.start()

        self.eng = OrchestratorEngine(
            _engine_cfg(self.tmp),
            base_dir=ROOT,
            force_mock=False,
            channel=self.ch,
        )
        # Initial load falls back deterministically when the architect client fails.
        failing_client = _FakeArchitectClient(exc=RuntimeError("initial gateway down"))
        with mock.patch("orchestrator.engine.build_architect_client", return_value=failing_client):
            self.session, _mode = self.eng.load_project(
                FIXTURE_V2, auxiliary_mode="compat", force_new_project=True
            )
        self.pid = self.session.project_id

    def tearDown(self) -> None:
        self.env_patch.stop()
        force_rmtree(self.tmp)

    def test_force_true_replaces_fallback_plan_and_force_false_stays_idempotent(self) -> None:
        init_status = self.eng.get_architecture_status(self.pid)
        self.assertEqual(init_status["status"], "ready")
        self.assertEqual(init_status["source"], "deterministic_fallback")
        self.assertTrue(init_status["can_replan"])

        # force=False must stay idempotent and never invoke the architect client.
        never_called = _FakeArchitectClient(payload=_valid_llm_plan(self.bundle))
        with mock.patch("orchestrator.engine.build_architect_client", return_value=never_called):
            idem = self.eng.start_architecture_planning(self.pid, force=False)
        self.assertEqual(idem["source"], "deterministic_fallback")
        self.assertEqual(len(never_called.calls), 0)

        # force=True invokes the healthy client and replaces architecture_plan.json + session.
        new_plan = _valid_llm_plan(self.bundle)
        healthy_client = _FakeArchitectClient(payload=new_plan)
        with mock.patch("orchestrator.engine.build_architect_client", return_value=healthy_client):
            status = self.eng.start_architecture_planning(self.pid, force=True)

        self.assertEqual(len(healthy_client.calls), 1)
        self.assertEqual(status["status"], "ready")
        self.assertTrue(status["replanned"])
        self.assertFalse(status["replan_blocked"])
        self.assertTrue(status["can_replan"])
        self.assertEqual(status["source"], "llm")
        self.assertIsNone(status["fallback_reason"])

        arch_path = self.eng._architecture_path(self.pid)
        saved = json.loads(arch_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["plan"]["source"], "llm")
        self.assertEqual(saved["plan"]["strategy_summary"], "健康模型重新生成的模块化架构方案。")
        self.assertEqual(saved["meta"]["source"], "llm")

        e1_state = json.loads(self.eng._e1_e8_state_path(self.pid).read_text(encoding="utf-8"))
        self.assertEqual(e1_state["architecture_hash"], saved["meta"]["plan_hash"])

        events = self.eng.store.read_events(self.pid)
        arch_events = [e for e in events if e.get("event_type") == "ARCHITECTURE_PLANNED"]
        self.assertGreaterEqual(len(arch_events), 2)
        self.assertTrue((arch_events[-1].get("payload") or {}).get("replanned"))

        # Subsequent force=False remains idempotent after replanning.
        again_never = _FakeArchitectClient(payload=_valid_llm_plan(self.bundle))
        with mock.patch("orchestrator.engine.build_architect_client", return_value=again_never):
            after = self.eng.start_architecture_planning(self.pid, force=False)
        self.assertEqual(after["source"], "llm")
        self.assertEqual(len(again_never.calls), 0)

    def test_force_true_blocked_after_e1_dispatch(self) -> None:
        e1_path = self.eng._e1_e8_state_path(self.pid)
        e1_data = json.loads(e1_path.read_text(encoding="utf-8"))
        e1_data["dispatched"] = {
            "TG-BOOTSTRAP-TECH": {
                "group_id": "TG-BOOTSTRAP-TECH",
                "status": "DISPATCHED",
                "task_ids": ["TECH-001"],
            }
        }
        e1_path.write_text(json.dumps(e1_data, ensure_ascii=False, indent=2), encoding="utf-8")

        before_tasks = sorted(self.eng.get_session(self.pid).tasks.keys())
        status_before = self.eng.get_architecture_status(self.pid)
        self.assertFalse(status_before["can_replan"])

        fake_client = _FakeArchitectClient(payload=_valid_llm_plan(self.bundle))
        with mock.patch("orchestrator.engine.build_architect_client", return_value=fake_client):
            res = self.eng.start_architecture_planning(self.pid, force=True)

        self.assertEqual(len(fake_client.calls), 0)
        self.assertTrue(res["replan_blocked"])
        self.assertFalse(res["can_replan"])
        self.assertTrue(res["replan_blocked_reason"])
        self.assertEqual(sorted(self.eng.get_session(self.pid).tasks.keys()), before_tasks)

    def test_force_true_blocked_after_g2_scenario_approval(self) -> None:
        e1_path = self.eng._e1_e8_state_path(self.pid)
        e1_data = json.loads(e1_path.read_text(encoding="utf-8"))
        plan = e1_data.setdefault("plan", {})
        pub = plan.setdefault("published_plan", {})
        acc = pub.setdefault("acceptance", {})
        basis = acc.setdefault("acceptance_basis", {})
        plan_version = int(pub.get("plan_version") or 1)
        sample_yaml = "schema_version: scenario/v1\nscenarios: []\n"
        sample_sha = hashlib.sha256(sample_yaml.encode("utf-8")).hexdigest()
        expected_files = {
            f"{get_scenario_dir(entry['req_id'])}index.yaml": {
                "content": sample_yaml,
                "sha256": sample_sha,
            }
            for entry in (basis.get("task_acceptance") or {}).get("tasks", [])
            if entry.get("kind") == "SYS" and entry.get("req_id")
        }
        basis["schema_version"] = FROZEN_BASIS_SCHEMA_VERSION
        basis["scenario_approval"] = {
            "version": plan_version,
            "approved_by": "human_director",
            "approved_at": "2026-12-28T00:00:00Z",
            "manifest_sha256": stable_json_sha256(expected_files),
            "files": expected_files,
        }
        acc["scenarios"] = "frozen"
        acc["acceptance_basis_sha256"] = acceptance_basis_sha256(basis)
        pub["plan_version"] = plan_version
        pub["plan_sha256"] = stable_json_sha256({k: v for k, v in pub.items() if k != "plan_sha256"})
        e1_path.write_text(json.dumps(e1_data, ensure_ascii=False, indent=2), encoding="utf-8")

        before_tasks = sorted(self.eng.get_session(self.pid).tasks.keys())
        self.assertFalse(self.eng.get_architecture_status(self.pid)["can_replan"])

        fake_client = _FakeArchitectClient(payload=_valid_llm_plan(self.bundle))
        with mock.patch("orchestrator.engine.build_architect_client", return_value=fake_client):
            res = self.eng.start_architecture_planning(self.pid, force=True)

        self.assertEqual(len(fake_client.calls), 0)
        self.assertTrue(res["replan_blocked"])
        self.assertFalse(res["can_replan"])
        self.assertTrue(res["replan_blocked_reason"])
        self.assertEqual(sorted(self.eng.get_session(self.pid).tasks.keys()), before_tasks)

    def test_force_true_reports_failure_without_clobbering_existing_plan(self) -> None:
        arch_path = self.eng._architecture_path(self.pid)
        before_raw = arch_path.read_text(encoding="utf-8")

        with mock.patch(
            "orchestrator.engine.plan_architecture",
            side_effect=RuntimeError("boom architect crash"),
        ):
            res = self.eng.start_architecture_planning(self.pid, force=True)

        self.assertEqual(res["status"], "failed")
        self.assertFalse(res["replanned"])
        self.assertFalse(res["replan_blocked"])
        self.assertIn("boom architect crash", res["replan_error"])
        self.assertEqual(arch_path.read_text(encoding="utf-8"), before_raw)


class TestGateModelPoolIsolation(unittest.TestCase):
    def test_build_module_env_isolates_pool_path_and_prevents_fallback(self) -> None:
        with tempfile.TemporaryDirectory(prefix="se_gate_iso_") as tmp:
            tmp_dir = Path(tmp) / "sub_pool"
            tmp_dir.mkdir()
            real_pool = Path(tmp) / "real_user_model_pool.json"
            real_pool.write_text('{"models": [{"id": "real::model"}]}\n', encoding="utf-8")

            env = test_gate._build_module_env(tmp_dir, base_env={MODEL_POOL_PATH_ENV: str(real_pool)})
            isolated = Path(env[MODEL_POOL_PATH_ENV])
            self.assertNotEqual(isolated.resolve(), real_pool.resolve())
            self.assertTrue(isolated.is_file())
            self.assertEqual(json.loads(isolated.read_text(encoding="utf-8")), {"models": []})

            # Verify find_model_pool_path stops at the isolated empty file (never falls back).
            with mock.patch.dict(os.environ, {MODEL_POOL_PATH_ENV: str(isolated)}, clear=False):
                self.assertEqual(find_model_pool_path(ROOT), isolated)

    def test_build_module_env_respects_keep_real_pool_opt_out(self) -> None:
        with tempfile.TemporaryDirectory(prefix="se_gate_keep_") as tmp:
            tmp_dir = Path(tmp) / "sub_pool"
            tmp_dir.mkdir()
            real_pool = str(Path(tmp) / "real.json")
            env = test_gate._build_module_env(
                tmp_dir,
                base_env={
                    MODEL_POOL_PATH_ENV: real_pool,
                    "SE_TEST_KEEP_REAL_POOL": "1",
                },
            )
            self.assertEqual(env[MODEL_POOL_PATH_ENV], real_pool)
            self.assertFalse((tmp_dir / "model_pool.json").exists())


class TestAutoSettleDelegatedDeliveries(unittest.TestCase):
    def test_control_step_calls_receive_e8_package_and_activates_delegated_delivery(self) -> None:
        with tempfile.TemporaryDirectory(prefix="se_auto_settle_") as tmp:
            tmp_path = Path(tmp)
            cfg = {
                "state_root": str(tmp_path / "state"),
                "workspace_root": str(tmp_path / "ws"),
                "test_mode": {"all_workers_mock": True},
                "dag_architect": {"enabled": False, "mode": "off"},
                "execution_integration": {
                    "integration_owner": "execution",
                    "delegation": {"mode": "delegated"},
                },
            }
            eng = OrchestratorEngine(config=cfg, base_dir=ROOT)
            sess, _ = eng.load_project(FIXTURE_V2, force_new_project=True, engine_plugin_id="html5-web")
            pid = sess.project_id
            gid = "TG-BOOTSTRAP-TECH"
            bund = eng._get_bundle(sess)
            st = eng._load_e1_e8_state(sess, bund)
            st["dispatched"][gid] = {"status": "DELIVERED", "group_id": gid}
            st["pending_deliveries"][gid] = {
                "delivery_payload": {"group_id": gid, "merge_audit_receipt": {"schema_version": "merge-audit-receipt/v1"}},
                "artifacts": {},
            }
            eng._save_e1_e8_state(pid, st)

            with (
                mock.patch.object(eng, "sync_execution", return_value={"received": 0}) as m_sync,
                mock.patch.object(eng, "receive_e8_package", return_value={"verdict": "TECH_ACCEPTED"}) as m_recv,
                mock.patch.object(eng, "activate_milestone", return_value={"status": "MILESTONE_ACTIVE"}) as m_act,
                mock.patch.object(eng, "dispatch_ready_groups", return_value={"dispatched_groups": ["TG-GDD-M01"]}) as m_disp,
            ):
                res = eng.control(pid, "step")

            self.assertEqual(res["settled"]["errors"], [])
            self.assertEqual(res["settled"]["received_groups"], [gid])
            self.assertEqual(res["settled"]["activated_groups"], [gid])
            m_recv.assert_called_once_with(pid, gid)
            m_act.assert_called_once_with(pid, gid, actor="human_director")
            self.assertEqual(m_sync.call_count, 2)
            m_disp.assert_called_once_with(pid)


if __name__ == "__main__":
    unittest.main()
