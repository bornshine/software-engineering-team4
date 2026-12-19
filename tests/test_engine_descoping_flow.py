"""Engine-level descoping flow tests for the v6 modular orchestrator.

These tests cover the wiring that ``tests/test_descoping.py`` cannot see:
the engine's persisted descoping state (``<state_root>/<project_id>/descoping_state.json``),
CPM refresh after automatic downgrades, and the human approval / rejection path.

Fixture tasks are all P0, so each test first marks one production module as non-core
and its tasks as P2 (auto eligible) or P1 (human approval required) in both the
architecture plan and the session tasks.
"""
from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_V2 = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.1.0"

from orchestrator import architecture_planner as ap
from orchestrator.engine import OrchestratorEngine
from orchestrator.execution_channel import InMemoryExecutionChannel
from se_contracts.state_owner import force_rmtree


def _make_engine(tmp: Path) -> tuple[OrchestratorEngine, str]:
    channel = InMemoryExecutionChannel(blob_root=tmp / "blobs")
    cfg = {
        "state_root": str(tmp / "state"),
        "workspace_root": str(tmp / "workspace"),
        "ingest": {"auxiliary_files": "compat"},
        "qa_model": {"mode": "mock", "vision": True, "timeout_sec": 60},
        "policy": {"max_attempts": 3, "human_spot_check": [], "oversized_task_hours": 16},
        "budget": {"project_cost_cap": 50.0, "project_call_cap": 2000, "per_attempt_call_cap": 40},
        "estimation": {"mode": "baseline", "rework_ratio": 0.5},
        "test_mode": {"all_workers_mock": True},
        "dag_architect": {"mode": "api", "enabled": True, "provider": "magpie", "model": "auto/glm-5.4"},
        "descoping": {
            "enabled": True,
            "max_steps_per_task": 3,
            "max_descoped_ratio": 0.5,
            "max_q0_ratio": 0.25,
        },
    }
    eng = OrchestratorEngine(cfg, base_dir=ROOT, force_mock=True, channel=channel)
    session, _mode = eng.load_project(FIXTURE_V2, auxiliary_mode="compat", force_new_project=True)
    return eng, session.project_id


def _mark_module(eng: OrchestratorEngine, pid: str, module_id: str, priority: str, *, core: bool = False) -> list[str]:
    """Persist a non-core module with non-P0 tasks in architecture and session."""
    arch = eng.get_architecture(pid)
    plan = copy.deepcopy(arch["plan"])
    meta = copy.deepcopy(arch["meta"])
    for mod in plan["modules"]:
        if mod["module_id"] == module_id:
            mod["core"] = core
    ids: list[str] = []
    for task in plan["tasks"]:
        if task["module_id"] == module_id:
            task["priority"] = priority
            ids.append(task["task_id"])
    ap.save_architecture(eng._architecture_path(pid), ap.ArchitecturePlanResult(plan=plan, meta=meta))
    session = eng.get_session(pid)
    for tid in ids:
        session.tasks[tid].priority = priority
    eng.store.save_session(session)
    return sorted(ids)


class EngineDescopingAutoResolvedTests(unittest.TestCase):
    """P2 non-core tasks on the main critical path are downgraded automatically until the gap closes."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="rjgc_descope_auto_"))
        self.addCleanup(force_rmtree, self.tmp)
        self.eng, self.pid = _make_engine(self.tmp)

    def test_auto_downgrade_refreshes_cpm_and_clears_gap(self):
        # M01 and M03 hold the two parallel critical branches SYS-001 / SYS-002.
        ids = _mark_module(self.eng, self.pid, "M01", "P2", core=False) + _mark_module(
            self.eng, self.pid, "M03", "P2", core=False
        )
        self.assertEqual(sorted(ids), ["NAR-001", "NAR-002", "SYS-001", "SYS-002"])
        before = self.eng.get_session(self.pid).cpm
        # L2-1 正式 P0 运行时联调任务把关键路径延长到 22.0h
        # （TECH-001 6h → SYS-001 6h → INTEG-RUNTIME 6h → QA-FINAL 4h）。
        self.assertAlmostEqual(before.cp_length_hours, 22.0, places=2)

        result = self.eng.request_descoping(
            self.pid,
            {"available_hours": 21.0, "estimated_remaining_hours": 22.0, "item_states": {}},
        )
        outcome = result["outcome"]
        self.assertEqual(outcome["status"], "auto_resolved")
        self.assertGreaterEqual(len(outcome["applied"]), 1)
        self.assertEqual(outcome["pending"], [])
        # First break the parallel critical tie (SYS-001 Q3->Q2: CP unchanged), then shorten the
        # remaining critical task (SYS-002 Q3->Q2: CP 22.0h -> 21.0h, gain 1.0h == gap).
        applied = [(c["task_id"], c["to_tier"]) for c in outcome["applied"]]
        self.assertEqual(applied, [("SYS-001", "Q2"), ("SYS-002", "Q2")])
        self.assertAlmostEqual(outcome["cp_after_hours"], 21.0, places=2)
        self.assertLessEqual(outcome["residual_gap_hours"], 0.0)
        self.assertEqual(result["tiers"]["SYS-001"]["tier"], "Q2")
        self.assertEqual(result["tiers"]["SYS-002"]["tier"], "Q2")
        self.assertEqual(result["tiers"]["SYS-002"]["steps"], 1)
        # Non-critical leaves (NAR-001 / NAR-002) are never downgraded: they would not shorten CP.
        self.assertNotIn("NAR-001", result["tiers"])
        self.assertNotIn("NAR-002", result["tiers"])

        # State is persisted once (not nested under project_id twice) and survives a reload.
        state_path = self.tmp / "state" / self.pid / "descoping_state.json"
        self.assertTrue(state_path.is_file(), state_path)
        stored = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(stored["tiers"]["SYS-002"]["tier"], "Q2")
        self.assertFalse((self.tmp / "state" / self.pid / self.pid).exists())

        # CPM is recomputed with the effective (descoped) durations and persisted with the session.
        session = self.eng.get_session(self.pid)
        self.assertAlmostEqual(session.cpm.cp_length_hours, 21.0, places=2)
        self.assertIn("TECH-001", session.cpm.main_path)
        # L2-1 adds the P0 INTEG-RUNTIME task (estimate 4h, rework ratio 0.5 => 6h
        # in the budgeted total); everything else is unchanged from the 57.6h baseline.
        self.assertAlmostEqual(session.cpm.total_all_hours, 63.6, places=2)
        # The original estimate is preserved on the task; effective duration lives in quality tiers.
        self.assertAlmostEqual(session.tasks["SYS-001"].estimate_hours, 6.0, places=2)

        got = self.eng.get_descoping(self.pid)
        self.assertEqual(got["summary"]["pending_count"], 0)
        self.assertEqual(got["summary"]["descoped_count"], 2)
        self.assertEqual(got["state"]["last_outcome"]["status"], "auto_resolved")
        overview = self.eng.get_execution_overview(self.pid)
        self.assertEqual(overview["descoping"]["summary"]["descoped_count"], 2)

    def test_downgraded_tier_reaches_execution_contract(self):
        _mark_module(self.eng, self.pid, "M01", "P2", core=False)
        _mark_module(self.eng, self.pid, "M03", "P2", core=False)
        self.eng.request_descoping(
            self.pid,
            {"available_hours": 19.0, "estimated_remaining_hours": 20.0, "item_states": {}},
        )
        # The quality tier is materialised into the execution-facing directive for the module's tasks.
        from orchestrator import descoping as ds

        arch_plan = self.eng.get_architecture(self.pid)["plan"]
        state = ds.load_state(self.eng.store.state_root, self.pid)
        qd = ds.quality_directives(arch_plan, state, task_ids=["SYS-002", "NAR-002", "SYS-001"])
        self.assertEqual(qd["schema_version"], "quality-directives/v1")
        self.assertEqual(qd["tiers"]["SYS-002"]["tier"], "Q2")
        self.assertEqual(qd["tiers"]["SYS-001"]["tier"], "Q2")
        self.assertIn("instructions", qd["tiers"]["SYS-002"])
        self.assertIn("quality_contract", qd["tiers"]["SYS-002"])
        self.assertIn("substeps", qd["tiers"]["SYS-002"])
        self.assertNotIn("NAR-002", qd["tiers"])
        # The E1 bootstrap payload (task_ids=[]) still advertises the directive schema.
        self.eng.apply_gate_decision(self.pid, "G1", {"option": "confirm"})
        result = self.eng.dispatch_ready_groups(self.pid)
        self.assertIn("TG-BOOTSTRAP-TECH", result.get("dispatched_groups") or [])
        payload = None
        for rec in getattr(self.eng.channel, "sent_events", []) or []:
            ev = rec.get("event") or {}
            if ev.get("event_type") == "group_dispatched":
                pl = ev.get("payload") or {}
                if pl.get("group_id") == "TG-BOOTSTRAP-TECH":
                    payload = pl
                    break
        self.assertIsNotNone(payload, "bootstrap group_dispatched payload not found")
        boot_qd = payload["quality_directives"]
        self.assertEqual(boot_qd["schema_version"], "quality-directives/v1")
        # Bootstrap carries no production task, so its slice has no tier entries.
        self.assertEqual(boot_qd["tiers"], {})


class EngineDescopingApprovalTests(unittest.TestCase):
    """P1 non-core tasks cannot be auto-downgraded: a pending proposal is stored and later applied."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="rjgc_descope_approve_"))
        self.addCleanup(force_rmtree, self.tmp)
        self.eng, self.pid = _make_engine(self.tmp)

    def test_pending_proposal_then_approve(self):
        ids = _mark_module(self.eng, self.pid, "M01", "P1", core=False) + _mark_module(
            self.eng, self.pid, "M03", "P1", core=False
        )
        self.assertEqual(sorted(ids), ["NAR-001", "NAR-002", "SYS-001", "SYS-002"])
        result = self.eng.request_descoping(
            self.pid,
            {"available_hours": 19.0, "estimated_remaining_hours": 20.0, "item_states": {}},
        )
        outcome = result["outcome"]
        self.assertEqual(outcome["status"], "awaiting_approval")
        self.assertEqual(outcome["applied"], [])
        self.assertEqual(len(result["pending_proposals"]), 1)
        proposal = result["pending_proposals"][0]
        self.assertEqual(proposal["status"], "pending")
        self.assertEqual([(c["task_id"], c["from_tier"], c["to_tier"]) for c in proposal["changes"]],
                         [("SYS-001", "Q3", "Q2"), ("SYS-002", "Q3", "Q2")])
        # Not yet applied: tiers empty and CPM unchanged.
        self.assertEqual(result["tiers"], {})
        self.assertAlmostEqual(self.eng.get_session(self.pid).cpm.cp_length_hours, 22.0, places=2)
        # pending_count counts distinct tasks with pending changes (2 tasks, 2 steps).
        self.assertEqual(self.eng.get_descoping(self.pid)["summary"]["pending_count"], 2)
        self.assertEqual(self.eng.get_descoping(self.pid)["summary"]["pending_step_count"], 2)

        decided = self.eng.decide_descoping(self.pid, proposal["proposal_id"], approve=True)
        out2 = decided["outcome"]
        self.assertEqual(out2["status"], "approved")
        self.assertEqual(decided["tiers"]["SYS-001"]["tier"], "Q2")
        self.assertEqual(decided["tiers"]["SYS-002"]["tier"], "Q2")
        self.assertEqual(decided["tiers"]["SYS-001"]["authorization"], "human")
        self.assertEqual(decided["pending_proposals"], [])
        self.assertAlmostEqual(self.eng.get_session(self.pid).cpm.cp_length_hours, 21.0, places=2)
        got = self.eng.get_descoping(self.pid)
        self.assertEqual(got["summary"]["pending_count"], 0)
        self.assertEqual(got["state"]["tiers"]["SYS-001"]["tier"], "Q2")
        self.assertEqual(got["state"]["proposals"][0]["status"], "approved")

    def test_pending_proposal_then_reject(self):
        _mark_module(self.eng, self.pid, "M01", "P1", core=False)
        _mark_module(self.eng, self.pid, "M03", "P1", core=False)
        result = self.eng.request_descoping(
            self.pid,
            {"available_hours": 19.0, "estimated_remaining_hours": 20.0, "item_states": {}},
        )
        proposal = result["pending_proposals"][0]
        decided = self.eng.decide_descoping(self.pid, proposal["proposal_id"], approve=False)
        self.assertEqual(decided["outcome"]["status"], "rejected")
        self.assertEqual(decided["tiers"], {})
        self.assertEqual(decided["pending_proposals"], [])
        self.assertAlmostEqual(self.eng.get_session(self.pid).cpm.cp_length_hours, 22.0, places=2)
        got = self.eng.get_descoping(self.pid)
        self.assertEqual(got["state"]["proposals"][0]["status"], "rejected")
        self.assertEqual(got["summary"]["pending_count"], 0)


if __name__ == "__main__":
    unittest.main()
