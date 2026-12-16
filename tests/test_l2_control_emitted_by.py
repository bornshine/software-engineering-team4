"""L2 control-event issuer tests: emitted_by must stay "orchestrator".

L3 enforces ``emitted_by == "orchestrator"`` for every ``execution_control``
event. Human decision makers must remain auditable in ``payload.decided_by``
rather than being placed in the protocol envelope issuer.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List

from se_contracts.schemas import ProjectState, TaskStatus
from se_contracts.state_owner import force_rmtree

from orchestrator.engine import OrchestratorEngine
from orchestrator.execution_channel import InMemoryExecutionChannel

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_V1 = REPO_ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
FIXTURE_V2 = REPO_ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.1.0"


def _make_config(root: Path) -> Dict[str, Any]:
    return {
        "state_root": str(root / "state"),
        "workspace_root": str(root / "workspace"),
        "ingest": {"auxiliary_files": "compat"},
        "qa_model": {"mode": "mock", "vision": True, "timeout_sec": 60},
        "policy": {"max_attempts": 3, "human_spot_check": []},
        "budget": {"project_cost_cap": 50.0, "project_call_cap": 2000, "per_attempt_call_cap": 40},
        "estimation": {"mode": "baseline", "rework_ratio": 0.5},
        "test_mode": {"all_workers_mock": True},
    }


class _FakeL3ControlReceiver:
    """Mirror of the L3 protocol gate in execution_plane.service._receive_remote."""

    def __init__(self) -> None:
        self.accepted: List[Dict[str, Any]] = []

    def receive(self, record: Dict[str, Any]) -> int:
        event = record["event"]
        if event["event_type"] == "execution_control":
            if event.get("emitted_by") != "orchestrator":
                return 409
            payload = event.get("payload") or {}
            if payload.get("action") not in {"PAUSE", "RESUME", "REVOKE_SPEC", "REWORK_TASK"}:
                return 409
            self.accepted.append(event)
            return 200
        return 200


class TestL2ControlEmittedBy(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="l2_ctrl_emitted_by_"))

    def tearDown(self) -> None:
        force_rmtree(self._tmp)

    def _new_engine(self) -> tuple[OrchestratorEngine, InMemoryExecutionChannel]:
        channel = InMemoryExecutionChannel(blob_root=self._tmp / "blobs")
        engine = OrchestratorEngine(
            _make_config(self._tmp),
            base_dir=REPO_ROOT,
            force_mock=True,
            channel=channel,
        )
        return engine, channel

    @staticmethod
    def _control_events(channel: InMemoryExecutionChannel) -> List[Dict[str, Any]]:
        return [
            record["event"]
            for record in channel.sent_events
            if record["event"]["event_type"] == "execution_control"
        ]

    def test_g2_rework_with_human_actor_keeps_orchestrator_issuer(self) -> None:
        engine, channel = self._new_engine()
        session, _ = engine.load_project(FIXTURE_V1)
        engine.apply_gate_decision(session.project_id, "G1", {"option": "confirm"})

        stored = engine.get_session(session.project_id)
        stored.tasks["TECH-001"].state = TaskStatus.FAILED
        engine.store.save_session(stored)

        engine.apply_gate_decision(
            session.project_id,
            "G2",
            {
                "task_id": "TECH-001",
                "action": "rework",
                "guidance": "返工修复真实缺陷",
                "actor": "human_director",
                "note": "real e2e retry after L2 QA rejection",
            },
        )

        controls = self._control_events(channel)
        self.assertTrue(controls, "G2 rework must emit an execution_control event")
        rework = controls[-1]
        self.assertEqual(rework["payload"]["action"], "REWORK_TASK")
        self.assertEqual(rework["payload"]["target_task_ids"], ["TECH-001"])
        self.assertEqual(rework["emitted_by"], "orchestrator")
        self.assertEqual(rework["payload"]["decided_by"], "human_director")

        receiver = _FakeL3ControlReceiver()
        self.assertEqual(receiver.receive(channel.sent_events[-1]), 200)
        self.assertEqual(len(receiver.accepted), 1)

    def test_g4_reject_tasks_with_human_actor_keeps_orchestrator_issuer(self) -> None:
        engine, channel = self._new_engine()
        session, _ = engine.load_project(FIXTURE_V1)
        engine.apply_gate_decision(session.project_id, "G1", {"option": "confirm"})

        stored = engine.get_session(session.project_id)
        stored.project_state = ProjectState.AWAITING_RELEASE
        engine.store.save_session(stored)

        engine.apply_gate_decision(
            session.project_id,
            "G4",
            {"action": "reject_tasks", "task_ids": ["TECH-001"], "actor": "human_director"},
        )

        controls = self._control_events(channel)
        self.assertTrue(controls, "G4 reject_tasks must emit an execution_control event")
        reject = controls[-1]
        self.assertEqual(reject["payload"]["action"], "REWORK_TASK")
        self.assertEqual(reject["emitted_by"], "orchestrator")
        self.assertEqual(reject["payload"]["decided_by"], "human_director")

    def test_pause_resume_revoke_and_budget_pause_keep_orchestrator_issuer(self) -> None:
        engine, channel = self._new_engine()
        session, _ = engine.load_project(FIXTURE_V1)
        engine.apply_gate_decision(session.project_id, "G1", {"option": "confirm"})
        engine.dispatch_ready_groups(session.project_id)

        engine.control(session.project_id, "pause")
        engine.control(session.project_id, "resume")
        engine.control(session.project_id, "cancel_running")

        # Budget exhaustion PAUSE through E12 status report.
        channel.push_from_execution(
            session.project_id,
            "v1.0.0",
            "execution_status_report",
            {"capacity": {"budget": {"calls_used": 1, "cost_used": 99.0}}},
        )
        engine.sync_execution(session.project_id)

        # Delta upgrade REVOKE_SPEC.
        engine.load_project(FIXTURE_V2)

        controls = self._control_events(channel)
        actions = [e["payload"]["action"] for e in controls]
        for expected in ("PAUSE", "RESUME", "REVOKE_SPEC"):
            self.assertIn(expected, actions)
        self.assertTrue(all(e["emitted_by"] == "orchestrator" for e in controls))
        self.assertTrue(all(isinstance(e["payload"].get("decided_by"), str) and e["payload"]["decided_by"] for e in controls))

    def test_channel_defense_in_depth_for_execution_control(self) -> None:
        channel = InMemoryExecutionChannel()
        payload = {"action": "REWORK_TASK", "reason": "test", "target_task_ids": ["TECH-001"]}
        record = channel.send_event(
            "proj",
            "v1.0.0",
            "execution_control",
            payload,
            actor="human_director",
        )
        event = record["event"]
        self.assertEqual(event["emitted_by"], "orchestrator")
        self.assertEqual(event["payload"]["decided_by"], "human_director")
        # Caller payload is not mutated.
        self.assertNotIn("decided_by", payload)

        # Non-control events keep their explicit actor.
        other = channel.send_event(
            "proj",
            "v1.0.0",
            "project_review_result",
            {"status": "MILESTONE_ACTIVE"},
            actor="human_director",
        )
        self.assertEqual(other["event"]["emitted_by"], "human_director")


if __name__ == "__main__":
    unittest.main()
