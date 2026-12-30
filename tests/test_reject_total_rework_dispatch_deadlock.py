"""Regression tests for Item 28: reject_total rework dispatch deadlock fixes.

Covers:
1. Mixed group (one rejected task + one SUCCEEDED sibling) becomes ready and is
   redispatched after l3_reject_total sync (no readiness blocker).
2. Rejected rework tasks are READY (not FAILED), so pilot gate does not emit
   ``pilot_task_failed``.
3. ``_recover_l3_projection_issues`` handles ``rework_authorization_required``
   as a legal pending state without ``unhandled_projection_issue`` escalation.
4. Idempotent self-heal: an already-synced project stuck with REWORK_REQUESTED
   + FAILED rework tasks + L3 rework_authorization_required is normalized to
   READY and redispatched by a fresh ``sync_execution()`` call.
"""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from orchestrator.engine import OrchestratorEngine
from orchestrator.execution_channel import InMemoryExecutionChannel
from orchestrator.pilot_profile import PILOT_FAILED, evaluate_pilot_gate
from se_contracts.schemas import TaskStatus

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"
SPEC = "v1.0.0"
BOOT = "TG-BOOTSTRAP-TECH"
GID = "TG-GDD-M01"
REWORK_TID = "ART-001"
SIBLING_TID = "SYS-001"


class RejectTotalReworkDispatchDeadlockTest(unittest.TestCase):
    def _new_engine(self):
        tmp = tempfile.TemporaryDirectory(prefix="item28_rework_")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        channel = InMemoryExecutionChannel(blob_root=root / "blobs")
        cfg = {
            "state_root": str(root / "l2_state"),
            "workspace_root": str(root / "l2_ws"),
            "ingest": {"auxiliary_files": "compat"},
            "qa_verifier": {"mode": "mock", "vision": True, "timeout_sec": 60},
            "policy": {"max_attempts": 3, "human_spot_check": [], "oversized_task_hours": 16},
            "budget": {
                "project_cost_cap": 50.0,
                "project_call_cap": 2000,
                "per_attempt_call_cap": 40,
            },
            "estimation": {"mode": "baseline", "rework_ratio": 0.5},
            "test_mode": {
                "all_workers_mock": True,
                "allow_mock_verification_for_tests": True,
            },
        }
        engine = OrchestratorEngine(
            cfg,
            base_dir=ROOT,
            force_mock=True,
            channel=channel,
            integration_owner="execution",
        )
        engine.load_project(FIXTURE, engine_plugin_id="web-canvas-ts")
        engine.apply_gate_decision(PROJECT, "G1", {"option": "confirm"})
        return engine, channel

    @staticmethod
    def _load_state(engine):
        session = engine._load_session(PROJECT)
        bundle = engine._get_bundle(session)
        state = engine._load_e1_e8_state(session, bundle)
        return session, bundle, state

    @staticmethod
    def _activate_bootstrap(session, state):
        boot = state["plan"]["groups"][BOOT]
        state["dispatched"][BOOT] = {
            "group_id": BOOT,
            "group_kind": "bootstrap",
            "authorization_id": "boot-auth",
            "revision_seq": state["plan"].get("revision_seq", 1),
            "status": "MILESTONE_ACTIVE",
            "task_ids": list(boot["task_ids"]),
        }
        for tid in boot["task_ids"]:
            session.tasks[tid].state = TaskStatus.SUCCEEDED

    @staticmethod
    def _mark_mixed_tasks(session, state):
        entry = state["plan"]["groups"][GID]
        state["dispatched"][GID] = {
            "group_id": GID,
            "group_kind": "production",
            "authorization_id": "old-auth",
            "revision_seq": state["plan"].get("revision_seq", 1),
            "status": "MILESTONE_ACTIVE",
            "task_ids": list(entry["task_ids"]),
            "receipt": {"verdict": "TECH_ACCEPTED"},
        }
        session.tasks[REWORK_TID].state = TaskStatus.FAILED
        session.tasks[SIBLING_TID].state = TaskStatus.SUCCEEDED
        for tid in entry["task_ids"]:
            if tid not in (REWORK_TID, SIBLING_TID):
                session.tasks[tid].state = TaskStatus.WAITING_VERIFY
        return entry

    @staticmethod
    def _snapshot(entry, *, auth="old-auth", generation=2, blocker=True):
        group = {
            "group_id": GID,
            "manifest": {"authorization_id": auth, "groups": [{"depends_on": []}]},
            "items": {},
            "blockers": [REWORK_TID],
            "rework_scope": {
                "task_ids": [REWORK_TID],
                "preserved_task_ids": [t for t in entry["task_ids"] if t != REWORK_TID],
                "mode": "selective",
                "rework_generation": generation,
            },
        }
        if blocker:
            group["authorization_blocker"] = "rework_authorization_required"
        return {
            "project_id": PROJECT,
            "spec_version": SPEC,
            "integration": {
                "owner": "execution",
                "state": "REWORK",
                "rework_generation": generation,
                "head_commit": None,
                "head_tree": None,
                "qa_final": None,
            },
            "plan": {"graph_sha256": "graph"},
            "groups": {GID: group},
        }

    def test_01_mixed_group_ready_and_redispatched_after_l3_reject_total_sync(self) -> None:
        engine, channel = self._new_engine()
        session, _bundle, state = self._load_state(engine)
        self._activate_bootstrap(session, state)
        entry = self._mark_mixed_tasks(session, state)
        state["last_l3_integration_receipt"] = self._snapshot(
            entry, auth="old-auth", generation=2, blocker=False)
        engine._save_e1_e8_state(PROJECT, state)
        engine.store.save_session(session)

        engine._sync_l3_integration_qa_state(PROJECT, session, state)
        saved_session = engine.get_session(PROJECT)
        rec = state["dispatched"][GID]
        self.assertEqual(rec["status"], "REWORK_REQUESTED")
        self.assertEqual(rec["rework_task_ids"], [REWORK_TID])
        self.assertEqual(rec["rework"]["source"], "l3_reject_total")
        self.assertEqual(saved_session.tasks[REWORK_TID].state, TaskStatus.READY)
        self.assertEqual(saved_session.tasks[SIBLING_TID].state, TaskStatus.SUCCEEDED)

        result = engine.dispatch_ready_groups(PROJECT, group_id=GID)
        self.assertIn(GID, result.get("dispatched_groups") or [], result)
        blocker = (result.get("dispatch_blockers") or {}).get(GID) or {}
        self.assertNotEqual(blocker.get("stage"), "readiness", result)
        reloaded = engine._load_e1_e8_state(engine.get_session(PROJECT))
        self.assertEqual(reloaded["dispatched"][GID]["status"], "DISPATCHED")
        sent = [
            ev["event"]["payload"] for ev in channel.sent_events
            if ev["event"].get("event_type") == "group_dispatched"
            and ev["event"]["payload"].get("group_id") == GID
        ]
        self.assertTrue(sent, "mixed rework group must be sent to L3")

    def test_02_rework_tasks_are_ready_and_pilot_gate_not_failed(self) -> None:
        engine, _channel = self._new_engine()
        session, _bundle, state = self._load_state(engine)
        entry = self._mark_mixed_tasks(session, state)
        state["last_l3_integration_receipt"] = self._snapshot(
            entry, auth="old-auth", generation=2, blocker=False)
        engine._save_e1_e8_state(PROJECT, state)
        engine.store.save_session(session)

        engine._sync_l3_integration_qa_state(PROJECT, session, state)
        self.assertEqual(
            engine.get_session(PROJECT).tasks[REWORK_TID].state, TaskStatus.READY)

        profile = {
            "pilot_id": "pilot-item28",
            "task_ids": [REWORK_TID],
            "enabled": True,
            "policy": {"enforcement": "gate"},
            "budget": {},
        }
        pilot = {
            "pilot_group_ids": [GID],
            "task_ids": [REWORK_TID],
            "enforcement": "gate",
        }
        common = {
            "all_group_ids": [GID, "TG-GDD-M02"],
            "group_kinds": {GID: "production", "TG-GDD-M02": "production"},
            "dispatched": {GID: {"status": "DISPATCHED"}},
        }
        gate_ready = evaluate_pilot_gate(
            profile, pilot, task_states={REWORK_TID: "READY"}, **common)
        self.assertNotEqual(gate_ready.get("status"), PILOT_FAILED)
        self.assertNotIn(
            "pilot_task_failed",
            [r.get("code") for r in (gate_ready.get("reasons") or [])],
        )
        gate_failed = evaluate_pilot_gate(
            profile, pilot, task_states={REWORK_TID: "FAILED"}, **common)
        self.assertEqual(gate_failed.get("status"), PILOT_FAILED)
        self.assertIn(
            "pilot_task_failed",
            [r.get("code") for r in (gate_failed.get("reasons") or [])],
        )

    def test_03_projection_recovery_handles_rework_authorization_required(self) -> None:
        engine, _channel = self._new_engine()
        session, _bundle, state = self._load_state(engine)
        entry = state["plan"]["groups"][GID]
        grant = {
            "group_id": GID,
            "group_kind": "production",
            "authorization_id": "old-auth",
            "revision_seq": state["plan"].get("revision_seq", 1),
            "status": "REWORK_REQUESTED",
            "task_ids": list(entry["task_ids"]),
            "rework_task_ids": [REWORK_TID],
            "rework": {
                "source": "l3_reject_total",
                "integration_state": "REWORK",
                "rework_generation": 2,
                "task_ids": [REWORK_TID],
            },
            "rework_synced_generation": 2,
        }
        state["dispatched"][GID] = grant
        session.tasks[REWORK_TID].state = TaskStatus.FAILED
        key = f"{GID}:rework_authorization_required"
        state.setdefault("projection_escalations", {})[key] = {
            "group_id": GID,
            "reason": "rework_authorization_required",
            "human_required": True,
            "action": "escalate_human",
            "detail": "unhandled_projection_issue",
        }
        snap_group = self._snapshot(entry, auth="old-auth", generation=2, blocker=True)["groups"][GID]
        result = engine._recover_l3_projection_issues(
            session,
            state,
            {GID: {"reason": "rework_authorization_required"}},
            {GID: snap_group},
            {"plan": {"graph_sha256": "graph"}},
            "2026-12-30T00:00:00Z",
        )
        self.assertIn(GID, result["redispatch_groups"])
        self.assertEqual(session.tasks[REWORK_TID].state, TaskStatus.READY)
        actions = [rec.get("action") for rec in result.get("audit") or []]
        self.assertIn("accept_rework_authorization_pending", actions)
        self.assertNotIn("escalate_human", actions)
        self.assertFalse(
            any(
                rec.get("human_required")
                for rec in (state.get("projection_escalations") or {}).values()
                if isinstance(rec, dict)
            ),
            state.get("projection_escalations"),
        )
        events = [e["event_type"] for e in engine.store.read_events(PROJECT)]
        self.assertNotIn("L3_PROJECTION_ESCALATED", events)
        self.assertIn("L3_PROJECTION_AUTO_RECOVERED", events)

    def test_04_stuck_project_idempotent_self_heal_and_redispatch(self) -> None:
        engine, channel = self._new_engine()
        session, _bundle, state = self._load_state(engine)
        self._activate_bootstrap(session, state)
        entry = state["plan"]["groups"][GID]
        state["dispatched"][GID] = {
            "group_id": GID,
            "group_kind": "production",
            "authorization_id": "old-auth",
            "revision_seq": state["plan"].get("revision_seq", 1),
            "status": "REWORK_REQUESTED",
            "task_ids": list(entry["task_ids"]),
            "rework_task_ids": [REWORK_TID],
            "rework": {
                "source": "l3_reject_total",
                "integration_state": "REWORK",
                "rework_generation": 2,
                "task_ids": [REWORK_TID],
                "previous_status": "MILESTONE_ACTIVE",
            },
            "rework_synced_generation": 2,
        }
        session.tasks[REWORK_TID].state = TaskStatus.FAILED
        session.tasks[SIBLING_TID].state = TaskStatus.SUCCEEDED
        for tid in entry["task_ids"]:
            if tid not in (REWORK_TID, SIBLING_TID):
                session.tasks[tid].state = TaskStatus.WAITING_VERIFY
        state["last_l3_integration_receipt"] = self._snapshot(
            entry, auth="old-auth", generation=2, blocker=True)
        engine._save_e1_e8_state(PROJECT, state)
        engine.store.save_session(session)

        original_dispatch = engine.dispatch_ready_groups
        observed = {}

        def _spy_dispatch(pid, *, group_id=None):
            if group_id == GID:
                observed["state_at_dispatch"] = engine.get_session(pid).tasks[REWORK_TID].state
            return original_dispatch(pid, group_id=group_id)

        with patch.object(engine, "dispatch_ready_groups", side_effect=_spy_dispatch):
            result = engine.sync_execution(PROJECT)

        self.assertEqual(
            observed.get("state_at_dispatch"),
            TaskStatus.READY,
            "stale FAILED rework task must be normalized to READY before redispatch",
        )
        redispatched = (result.get("rework_redispatched") or {}).get(GID) or {}
        self.assertIn(GID, redispatched.get("dispatched_groups") or [], result)
        blocker = (redispatched.get("dispatch_blockers") or {}).get(GID) or {}
        self.assertNotEqual(blocker.get("stage"), "readiness", result)
        self.assertNotEqual(
            engine.get_session(PROJECT).tasks[REWORK_TID].state, TaskStatus.FAILED)
        sent = [
            ev for ev in channel.sent_events
            if ev["event"].get("event_type") == "group_dispatched"
            and ev["event"]["payload"].get("group_id") == GID
        ]
        self.assertTrue(sent, "stuck group must be re-authorized to L3")
        events = [e["event_type"] for e in engine.store.read_events(PROJECT)]
        self.assertNotIn("L3_PROJECTION_ESCALATED", events)
        final_state = engine._load_e1_e8_state(engine.get_session(PROJECT))
        self.assertNotIn(GID, {
            k.split(":", 1)[0] for k in (final_state.get("projection_escalations") or {})
        })


if __name__ == "__main__":
    unittest.main()
