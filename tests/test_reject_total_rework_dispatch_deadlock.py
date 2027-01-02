"""Regression tests for Item 28/29: reject_total rework dispatch deadlock fixes.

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
5. Item 29: L3 integration.state == COLLECTING with a DISPATCHED group whose
   old authorization_id is still locked by release_rework_receipt releases the
   unsettled reservation, re-opens the group and issues a brand new auth_id.
6. Item 29 cascade: a downstream REWORK_REQUESTED group legally waits while its
   upstream rework group is not yet MILESTONE_ACTIVE, then is auto re-authorized
   on the next sync after the upstream group becomes active.
"""

from __future__ import annotations

from copy import deepcopy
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
    def _snapshot(
        entry,
        *,
        auth="old-auth",
        generation=2,
        blocker=True,
        integration_state="REWORK",
        receipt=None,
        task_ids=None,
        delivery=None,
        extra_groups=None,
    ):
        gid = str(entry.get("group_id") or GID)
        group_tids = list(entry.get("task_ids") or [REWORK_TID])
        rework_ids = list(task_ids or [REWORK_TID])
        group = {
            "group_id": gid,
            "manifest": {"authorization_id": auth, "groups": [{"depends_on": []}]},
            "items": {},
            "blockers": list(rework_ids),
            "rework_scope": {
                "task_ids": rework_ids,
                "preserved_task_ids": [t for t in group_tids if t not in rework_ids],
                "mode": "selective",
                "rework_generation": generation,
            },
        }
        if receipt is not None:
            group["release_rework_receipt"] = receipt
        if delivery is not None:
            group["delivery"] = delivery
        if blocker:
            group["authorization_blocker"] = "rework_authorization_required"
        groups = {gid: group}
        if extra_groups:
            groups.update(extra_groups)
        return {
            "project_id": PROJECT,
            "spec_version": SPEC,
            "integration": {
                "owner": "execution",
                "state": integration_state,
                "rework_generation": generation,
                "head_commit": None,
                "head_tree": None,
                "qa_final": None,
            },
            "plan": {"graph_sha256": "graph"},
            "groups": groups,
        }

    @staticmethod
    def _merged_group(entry, auth):
        return {
            "group_id": entry["group_id"],
            "manifest": {"authorization_id": auth, "groups": [{"depends_on": []}]},
            "delivery": {"status": "MILESTONE_ACTIVE", "package_sha256": "pkg-merged"},
            "items": {},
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

    def test_05_collecting_state_dispatched_group_with_old_auth_is_reauthorized(self) -> None:
        engine, channel = self._new_engine()
        session, _bundle, state = self._load_state(engine)
        self._activate_bootstrap(session, state)
        entry = state["plan"]["groups"][GID]
        m02_entry = state["plan"]["groups"]["TG-GDD-M02"]
        # Group A (TG-GDD-M02) already merged, so L3 integration.state moved on
        # to COLLECTING (not REWORK); group B is still DISPATCHED with old auth
        # and an unsettled reservation locked by L3's release_rework_receipt.
        state["dispatched"]["TG-GDD-M02"] = {
            "group_id": "TG-GDD-M02",
            "group_kind": "production",
            "authorization_id": "auth-m02",
            "revision_seq": state["plan"].get("revision_seq", 1),
            "status": "MILESTONE_ACTIVE",
            "task_ids": list(m02_entry["task_ids"]),
            "budget_reserved": {"calls": 0, "cost": 0.0, "settled": True},
        }
        for tid in m02_entry["task_ids"]:
            session.tasks[tid].state = TaskStatus.SUCCEEDED
        state["dispatched"][GID] = {
            "group_id": GID,
            "group_kind": "production",
            "authorization_id": "old-auth",
            "revision_seq": state["plan"].get("revision_seq", 1),
            "status": "DISPATCHED",
            "task_ids": list(entry["task_ids"]),
            "budget_reserved": {"calls": 12, "cost": 0.24, "settled": False},
        }
        session.budget.calls_reserved += 12
        session.budget.cost_reserved = round(session.budget.cost_reserved + 0.24, 6)
        session.tasks[REWORK_TID].state = TaskStatus.FAILED
        session.tasks[SIBLING_TID].state = TaskStatus.SUCCEEDED
        for tid in entry["task_ids"]:
            if tid not in (REWORK_TID, SIBLING_TID):
                session.tasks[tid].state = TaskStatus.WAITING_VERIFY
        receipt = {
            "rework_id": "rw-item29-3",
            "rework_generation": 3,
            "authorization_id": "old-auth",
            "task_ids": [REWORK_TID],
            "revoked_package_sha256": "pkg-old",
            "mode": "selective",
            "preserved_task_ids": [t for t in entry["task_ids"] if t != REWORK_TID],
        }
        state["last_l3_integration_receipt"] = self._snapshot(
            entry,
            auth="old-auth",
            generation=3,
            blocker=True,
            integration_state="COLLECTING",
            receipt=receipt,
            extra_groups={"TG-GDD-M02": self._merged_group(m02_entry, "auth-m02")},
        )
        key = f"{GID}:rework_authorization_required"
        state.setdefault("projection_escalations", {})[key] = {
            "group_id": GID,
            "reason": "rework_authorization_required",
            "human_required": True,
            "action": "escalate_human",
            "detail": "unhandled_projection_issue",
        }
        engine._save_e1_e8_state(PROJECT, state)
        engine.store.save_session(session)

        released = []
        original_release = engine._release_group_budget_reservation

        def _spy_release(sess, st, gid):
            released.append(gid)
            return original_release(sess, st, gid)

        with patch.object(
            engine, "_release_group_budget_reservation", side_effect=_spy_release
        ):
            result = engine.sync_execution(PROJECT)

        redispatched = (result.get("rework_redispatched") or {}).get(GID) or {}
        self.assertEqual(redispatched.get("dispatched_groups"), [GID], result)
        self.assertIn(GID, released, "unsettled old reservation must be released")
        reloaded_session = engine.get_session(PROJECT)
        reloaded_state = engine._load_e1_e8_state(reloaded_session)
        new_rec = reloaded_state["dispatched"][GID]
        self.assertEqual(new_rec["status"], "DISPATCHED")
        new_auth = str(new_rec["authorization_id"])
        self.assertTrue(new_auth)
        self.assertNotEqual(new_auth, "old-auth")
        # No double reservation: only the fresh dispatch slice stays reserved.
        self.assertEqual(
            reloaded_session.budget.calls_reserved,
            int(new_rec["budget_reserved"]["calls"]),
        )
        self.assertEqual(
            round(reloaded_session.budget.cost_reserved, 6),
            round(float(new_rec["budget_reserved"]["cost"]), 6),
        )
        sent = [
            ev["event"]["payload"] for ev in channel.sent_events
            if ev["event"].get("event_type") == "group_dispatched"
            and ev["event"]["payload"].get("group_id") == GID
        ]
        self.assertEqual(len(sent), 1, sent)
        self.assertEqual(sent[0]["authorization_id"], new_auth)
        directive = sent[0].get("rework_directive") or {}
        self.assertEqual(directive.get("release_rework_id"), "rw-item29-3")
        self.assertEqual(directive.get("previous_authorization_id"), "old-auth")
        self.assertEqual(directive.get("rework_generation"), 3)
        self.assertEqual(directive.get("failed_task_ids"), [REWORK_TID])
        events = [e["event_type"] for e in engine.store.read_events(PROJECT)]
        self.assertNotIn("L3_PROJECTION_ESCALATED", events)
        for esc in (reloaded_state.get("projection_escalations") or {}).values():
            if isinstance(esc, dict):
                self.assertFalse(esc.get("human_required"), esc)
        self.assertEqual(
            (result.get("l3_projection_issues") or {}).get(GID, {}).get("reason"),
            "rework_authorization_required",
        )

    def test_06_collecting_cascade_dependency_waits_then_redispatches(self) -> None:
        engine, channel = self._new_engine()
        session, _bundle, state = self._load_state(engine)
        self._activate_bootstrap(session, state)
        m01_entry = state["plan"]["groups"][GID]
        m02_entry = state["plan"]["groups"]["TG-GDD-M02"]
        integ_entry = state["plan"]["groups"]["TG-INTEG-RUNTIME"]
        integ_tids = list(integ_entry["task_ids"])
        state["dispatched"]["TG-GDD-M02"] = {
            "group_id": "TG-GDD-M02",
            "group_kind": "production",
            "authorization_id": "auth-m02",
            "revision_seq": state["plan"].get("revision_seq", 1),
            "status": "MILESTONE_ACTIVE",
            "task_ids": list(m02_entry["task_ids"]),
            "budget_reserved": {"calls": 0, "cost": 0.0, "settled": True},
        }
        for tid in m02_entry["task_ids"]:
            session.tasks[tid].state = TaskStatus.SUCCEEDED
        state["dispatched"][GID] = {
            "group_id": GID,
            "group_kind": "production",
            "authorization_id": "old-auth",
            "revision_seq": state["plan"].get("revision_seq", 1),
            "status": "DISPATCHED",
            "task_ids": list(m01_entry["task_ids"]),
            "budget_reserved": {"calls": 12, "cost": 0.24, "settled": False},
        }
        state["dispatched"]["TG-INTEG-RUNTIME"] = {
            "group_id": "TG-INTEG-RUNTIME",
            "group_kind": "integration",
            "authorization_id": "old-integ-auth",
            "revision_seq": state["plan"].get("revision_seq", 1),
            "status": "REWORK_REQUESTED",
            "task_ids": list(integ_tids),
            "rework_task_ids": list(integ_tids),
            "rework": {
                "source": "l3_reject_total",
                "integration_state": "REWORK",
                "rework_generation": 3,
                "task_ids": list(integ_tids),
                "release_rework_id": "rw-int-3",
                "previous_status": "MILESTONE_ACTIVE",
            },
            "rework_synced_generation": 3,
            "budget_reserved": {"calls": 5, "cost": 0.10, "settled": False},
        }
        session.budget.calls_reserved += 17
        session.budget.cost_reserved = round(session.budget.cost_reserved + 0.34, 6)
        session.tasks[REWORK_TID].state = TaskStatus.FAILED
        session.tasks[SIBLING_TID].state = TaskStatus.SUCCEEDED
        for tid in m01_entry["task_ids"]:
            if tid not in (REWORK_TID, SIBLING_TID):
                session.tasks[tid].state = TaskStatus.WAITING_VERIFY
        session.tasks["INTEG-RUNTIME"].state = TaskStatus.FAILED
        m01_receipt = {
            "rework_id": "rw-item29-3",
            "rework_generation": 3,
            "authorization_id": "old-auth",
            "task_ids": [REWORK_TID],
            "revoked_package_sha256": "pkg-old",
        }
        integ_receipt = {
            "rework_id": "rw-int-3",
            "rework_generation": 3,
            "authorization_id": "old-integ-auth",
            "task_ids": list(integ_tids),
            "revoked_package_sha256": "pkg-integ-old",
        }
        snap = self._snapshot(
            m01_entry,
            auth="old-auth",
            generation=3,
            blocker=True,
            integration_state="COLLECTING",
            receipt=m01_receipt,
            extra_groups={
                "TG-GDD-M02": self._merged_group(m02_entry, "auth-m02"),
                "TG-INTEG-RUNTIME": {
                    "group_id": "TG-INTEG-RUNTIME",
                    "manifest": {
                        "authorization_id": "old-integ-auth",
                        "groups": [{"depends_on": [GID, "TG-GDD-M02"]}],
                    },
                    "items": {},
                    "blockers": list(integ_tids),
                    "authorization_blocker": "rework_authorization_required",
                    "release_rework_receipt": integ_receipt,
                    "rework_scope": {
                        "task_ids": list(integ_tids),
                        "mode": "selective",
                        "rework_generation": 3,
                    },
                },
            },
        )
        state["last_l3_integration_receipt"] = snap
        engine._save_e1_e8_state(PROJECT, state)
        engine.store.save_session(session)

        first = engine.sync_execution(PROJECT)
        first_rw = first.get("rework_redispatched") or {}
        self.assertIn(GID, (first_rw.get(GID) or {}).get("dispatched_groups") or [], first)
        integ_first = first_rw.get("TG-INTEG-RUNTIME") or {}
        self.assertEqual(integ_first.get("dispatched_groups") or [], [], first)
        integ_blocker = (
            (integ_first.get("dispatch_blockers") or {}).get("TG-INTEG-RUNTIME") or {}
        )
        self.assertEqual(integ_blocker.get("stage"), "readiness", first)
        self.assertIn(GID, integ_blocker.get("missing_active_groups") or [], integ_blocker)
        events_after_first = [e["event_type"] for e in engine.store.read_events(PROJECT)]
        self.assertNotIn("L3_PROJECTION_ESCALATED", events_after_first)
        first_state = engine._load_e1_e8_state(engine.get_session(PROJECT))
        first_integ = first_state["dispatched"]["TG-INTEG-RUNTIME"]
        self.assertEqual(first_integ["status"], "REWORK_REQUESTED")
        self.assertEqual(first_integ["authorization_id"], "old-integ-auth")
        self.assertTrue((first_integ.get("budget_reserved") or {}).get("settled"))

        # Group B completes; the next sync must re-authorize downstream group C.
        reloaded_session = engine.get_session(PROJECT)
        reloaded_state = engine._load_e1_e8_state(reloaded_session)
        m01_rec = reloaded_state["dispatched"][GID]
        m01_rec["status"] = "MILESTONE_ACTIVE"
        m01_rec["receipt"] = {"verdict": "TECH_ACCEPTED"}
        m01_auth = str(m01_rec["authorization_id"])
        for tid in m01_entry["task_ids"]:
            reloaded_session.tasks[tid].state = TaskStatus.SUCCEEDED
        snap2 = deepcopy(snap)
        snap2["groups"][GID] = self._merged_group(m01_entry, m01_auth)
        reloaded_state["last_l3_integration_receipt"] = snap2
        engine._save_e1_e8_state(PROJECT, reloaded_state)
        engine.store.save_session(reloaded_session)

        second = engine.sync_execution(PROJECT)
        integ_second = (
            (second.get("rework_redispatched") or {}).get("TG-INTEG-RUNTIME") or {}
        )
        self.assertIn(
            "TG-INTEG-RUNTIME",
            integ_second.get("dispatched_groups") or [],
            second,
        )
        final_state = engine._load_e1_e8_state(engine.get_session(PROJECT))
        integ_rec = final_state["dispatched"]["TG-INTEG-RUNTIME"]
        self.assertEqual(integ_rec["status"], "DISPATCHED")
        new_auth = str(integ_rec["authorization_id"])
        self.assertTrue(new_auth)
        self.assertNotEqual(new_auth, "old-integ-auth")
        sent = [
            ev["event"]["payload"] for ev in channel.sent_events
            if ev["event"].get("event_type") == "group_dispatched"
            and ev["event"]["payload"].get("group_id") == "TG-INTEG-RUNTIME"
        ]
        self.assertEqual(len(sent), 1, sent)
        self.assertEqual(sent[0]["authorization_id"], new_auth)
        directive = sent[0].get("rework_directive") or {}
        self.assertEqual(directive.get("release_rework_id"), "rw-int-3")
        self.assertEqual(directive.get("previous_authorization_id"), "old-integ-auth")
        self.assertEqual(directive.get("rework_generation"), 3)
        self.assertEqual(directive.get("failed_task_ids"), list(integ_tids))
        events_after_second = [e["event_type"] for e in engine.store.read_events(PROJECT)]
        self.assertNotIn("L3_PROJECTION_ESCALATED", events_after_second)
        for esc in (final_state.get("projection_escalations") or {}).values():
            if isinstance(esc, dict):
                self.assertFalse(esc.get("human_required"), esc)

    def test_07_l3_redispatchable_and_receive_accepts_release_rework_receipt_without_revoked_deliveries(
        self,
    ) -> None:
        from contextlib import closing
        import threading
        import uuid

        from execution_plane.server import ExecutionHTTPServer, StandaloneExecutionRuntime
        from execution_plane.service import ExecutionService
        from orchestrator.execution_channel import HttpExecutionChannel
        from se_contracts.schemas import OrchestratorError

        # 1) Direct _redispatchable_group guard check: QUEUED + no delivery + no revoked_deliveries
        base_group = {
            "group_id": "TG-M03",
            "delivery": None,
            "candidate": None,
            "revoked_deliveries": [],
            "cancelled_inflight": [],
            "items": {
                "ART-SCN001-001": {"state": "QUEUED"},
                "ART-UI-001": {"state": "QUEUED"},
            },
        }
        self.assertFalse(ExecutionService._redispatchable_group(base_group))
        with_receipt = {
            **base_group,
            "release_rework_receipt": {
                "rework_id": "rw-gen3",
                "rework_generation": 3,
                "authorization_id": "auth-old",
                "task_ids": ["ART-SCN001-001", "ART-UI-001"],
                "revoked_package_sha256": None,
            },
        }
        self.assertTrue(ExecutionService._redispatchable_group(with_receipt))

        # 2) Real L2 -> L3 HTTP bridge E1 receive check with release_rework_receipt
        tmp = tempfile.TemporaryDirectory(prefix="item29_l3_recv_")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        shared_blobs = root / "shared_blobs"
        rt = StandaloneExecutionRuntime(
            {
                "state_root": str(root / "l3_state"),
                "integration_owner": "execution",
                "execution_http_bridge": True,
                "shared_blob_dir": str(shared_blobs),
                "execution_reconcile_interval_seconds": 0,
            },
            base_dir=ROOT,
            force_mock=True,
        )
        self.addCleanup(rt.close)
        rt.load_handoff(FIXTURE, engine_plugin_id="web-canvas-ts")
        srv = ExecutionHTTPServer(("127.0.0.1", 0), rt, ROOT / "frontend")
        srv_thread = threading.Thread(target=srv.serve_forever, daemon=True)
        srv_thread.start()
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close(), srv_thread.join(timeout=5)))

        channel = HttpExecutionChannel(
            f"http://127.0.0.1:{srv.server_port}",
            blob_root=shared_blobs,
            request_attempts=1,
        )
        engine = OrchestratorEngine(
            {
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
            },
            base_dir=ROOT,
            force_mock=True,
            channel=channel,
            integration_owner="execution",
        )
        engine.load_project(FIXTURE, engine_plugin_id="web-canvas-ts")
        engine.apply_gate_decision(PROJECT, "G1", {"option": "confirm"})

        # Capture the exact first E1 event+attachment pushed for TG-BOOTSTRAP-TECH
        first_captured: dict = {}
        orig_recv = rt.service.receive_protocol_event

        def _spy_recv(sess, bund, ev, att):
            if not first_captured and (ev.get("payload") or {}).get("group_id") == BOOT:
                first_captured["event"] = deepcopy(ev)
                first_captured["attachment"] = deepcopy(att)
            return orig_recv(sess, bund, ev, att)

        with patch.object(rt.service, "receive_protocol_event", side_effect=_spy_recv):
            disp = engine.dispatch_ready_groups(PROJECT, group_id=BOOT)
        self.assertEqual(disp.get("dispatched_groups"), [BOOT], disp)
        self.assertTrue(first_captured, "expected initial E1 event for bootstrap group")

        old_auth = first_captured["event"]["payload"]["authorization_id"]
        l3_sess, l3_bund = rt._require_project(PROJECT)
        key = (PROJECT, SPEC)

        def _make_replacement_event(*, directive: dict | None = None) -> tuple[dict, dict]:
            ev = deepcopy(first_captured["event"])
            att = deepcopy(first_captured["attachment"])
            ev.pop("mac", None)
            ev["event_id"] = str(uuid.uuid4())
            ev["payload"]["authorization_id"] = str(uuid.uuid4())
            if directive is None:
                ev["payload"].pop("rework_directive", None)
            else:
                ev["payload"]["rework_directive"] = dict(directive)
            if getattr(rt.service.remote, "protocol_key", None):
                from se_contracts.protocol_auth import sign_event_envelope
                ev = sign_event_envelope(ev, att, rt.service.remote.protocol_key)
            return ev, att

        # Negative guard A: plain QUEUED dispatched group WITHOUT release_rework_receipt
        # must still reject replacement authorization with ERR_EXEC_CONFLICT (409).
        ev_no_receipt, att_no_receipt = _make_replacement_event()
        with self.assertRaises(OrchestratorError) as cm_no_rcpt:
            rt.service.receive_protocol_event(l3_sess, l3_bund, ev_no_receipt, att_no_receipt)
        self.assertEqual(cm_no_rcpt.exception.code, "ERR_EXEC_CONFLICT")
        self.assertIn("已有授权或规格升级", cm_no_rcpt.exception.message)

        # Put release_rework_receipt on the group with delivery=None, revoked_deliveries=[],
        # cancelled_inflight=[], revoked_package_sha256=None, items all QUEUED.
        with closing(rt.service._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            plan = rt.service._load(db, key)
            grp = plan["dispatched"][BOOT]
            grp["delivery"] = None
            grp["revoked_deliveries"] = []
            grp["cancelled_inflight"] = []
            grp["release_rework_receipt"] = {
                "rework_id": "rw-l3-gen3",
                "rework_generation": 3,
                "authorization_id": old_auth,
                "task_ids": ["TECH-001"],
                "revoked_package_sha256": None,
            }
            rt.service._save(db, key, plan)
        rt.invalidate_snapshot_cache(PROJECT)
        snap_locked = rt.get_snapshot(PROJECT)
        self.assertFalse(snap_locked["groups"][BOOT]["mutable"])
        self.assertEqual(
            snap_locked["groups"][BOOT]["authorization_blocker"],
            "rework_authorization_required",
        )

        # Negative guard B: mismatched release_rework_id must STILL be rejected!
        ev_bad_dir, att_bad_dir = _make_replacement_event(
            directive={
                "task_ids": ["TECH-001"],
                "failed_task_ids": ["TECH-001"],
                "release_rework_id": "rw-wrong-id",
                "previous_authorization_id": old_auth,
                "rework_generation": 3,
            }
        )
        with self.assertRaises(OrchestratorError) as cm_bad_dir:
            rt.service.receive_protocol_event(l3_sess, l3_bund, ev_bad_dir, att_bad_dir)
        self.assertEqual(cm_bad_dir.exception.code, "ERR_EXEC_CONFLICT")
        self.assertIn("撤回回执不符", cm_bad_dir.exception.message)

        # Positive path: matching release_rework_receipt replaces old authorization cleanly
        # and restores mutable=True with authorization_blocker cleared.
        ev_ok, att_ok = _make_replacement_event(
            directive={
                "task_ids": ["TECH-001"],
                "failed_task_ids": ["TECH-001"],
                "release_rework_id": "rw-l3-gen3",
                "previous_authorization_id": old_auth,
                "rework_generation": 3,
            }
        )
        res = rt.service.receive_protocol_event(l3_sess, l3_bund, ev_ok, att_ok)
        self.assertTrue(res["received"], res)
        rt.invalidate_snapshot_cache(PROJECT)
        snap_unlocked = rt.get_snapshot(PROJECT)
        g_after = snap_unlocked["groups"][BOOT]
        self.assertEqual(g_after["manifest"]["authorization_id"], ev_ok["payload"]["authorization_id"])
        self.assertNotEqual(g_after["manifest"]["authorization_id"], old_auth)
        self.assertTrue(g_after["mutable"], g_after)
        self.assertIsNone(g_after["authorization_blocker"])
        self.assertFalse(g_after.get("release_rework_receipt"))


if __name__ == "__main__":
    unittest.main()
