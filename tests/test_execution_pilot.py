from __future__ import annotations

import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from orchestrator.engine import OrchestratorEngine
from orchestrator.schemas import OrchestratorError, TaskStatus
from orchestrator.workspace_manager import is_path_allowed

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures/handoff/xiyou-nverguo/v1.0.0"
PROJECT = "xiyou-nverguo"
SPEC = "v1.0.0"
SYS, NAR, LAND = "SYS-001", "NAR-001", "SYS-LND-NAR-001"


class ExecutionPilotTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="se-exec-test-")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.config = {"state_root": str(root / "state"), "workspace_root": str(root / "workspace")}
        self.engine = self.new_engine()
        self.engine.load_project(FIXTURE)

    def new_engine(self):
        return OrchestratorEngine(self.config, base_dir=ROOT, force_mock=True)

    def body(self, **values):
        group = self.group()
        authorization = {"authorization_id": group["manifest"]["authorization_id"]} if group else {}
        return {"command_id": str(uuid4()), "spec_version": SPEC, **authorization, **values}

    def command(self, action, **values):
        return self.engine.apply_execution_command(PROJECT, action, self.body(**values))

    def start(self):
        self.engine.apply_gate_decision(PROJECT, "G1", "confirm")
        self.engine.run_wave(PROJECT)
        return self.command("dispatch")

    def group(self):
        return self.engine.get_execution(PROJECT)["group"]

    def item(self, task_id):
        return self.group()["items"][task_id]

    def claim(self, task_id):
        return self.command("claim", task_id=task_id, expected_revision=self.item(task_id)["state_revision"])

    def submit(self, task_id):
        item = self.item(task_id)
        return self.command("submit", task_id=task_id, expected_revision=item["state_revision"],
                            generation=item["claim"]["generation"], claim_token=item["claim"]["token"])

    def produce(self, task_id):
        self.claim(task_id)
        return self.submit(task_id)

    def decision_values(self, task_id):
        item = self.item(task_id)
        return {"task_id": task_id, "expected_revision": item["state_revision"],
                "artifact_version": item["artifact"]["version"], "sha256": item["artifact"]["sha256"]}

    def group_values(self):
        group = self.group()
        result = {"expected_revision": group["state_revision"]}
        if group["candidate"]:
            result.update(candidate_id=group["candidate"]["candidate_id"],
                          package_sha256=group["candidate"]["package_sha256"])
        return result

    def test_delivery_prerequisites_rework_and_persisted_receipts(self):
        self.assertEqual(self.engine.get_execution(PROJECT)["dispatch_blocker"], "project_gate")
        with self.assertRaises(OrchestratorError):
            self.command("dispatch")
        launched = self.start()["group"]
        self.assertEqual({task["task_id"] for task in launched["manifest"]["tasks"]}, {SYS, NAR, LAND})
        self.assertEqual(sum(row["total"] for row in launched["progress"]), 3)
        self.assertEqual(len(launched["blockers"]), 3)
        with self.assertRaises(OrchestratorError):
            self.claim(LAND)
        self.produce(SYS)
        self.produce(NAR)
        self.assertEqual(self.item(SYS)["state"], "APPROVED")
        self.assertEqual(self.item(NAR)["state"], "PENDING_GOD")
        rejected = self.decision_values(NAR)
        self.command("reject", **rejected, reason="重提当前叙事产物")
        self.produce(NAR)
        with self.assertRaises(OrchestratorError):
            self.command("approve", **{**rejected, "expected_revision": self.item(NAR)["state_revision"]})
        self.command("approve", **self.decision_values(NAR))
        with self.assertRaises(OrchestratorError):
            self.command("candidate", **self.group_values())
        self.produce(LAND)
        self.command("candidate", **self.group_values())
        with self.assertRaises(OrchestratorError):
            self.command("activate", **self.group_values())
        self.command("deliver", **self.group_values())
        with self.assertRaises(OrchestratorError):
            self.command("revoke", **self.decision_values(NAR))
        with self.assertRaises(OrchestratorError):
            self.command("activate", **self.group_values())
        self.command("receive", **self.group_values())
        checks = self.group()["delivery"]["verification"]
        self.assertIn(("PROJECT.BUILD", "NOT_RUN"), [(check["check_id"], check["result"]) for check in checks])
        body = self.body(**self.group_values())
        active = self.engine.apply_execution_command(PROJECT, "activate", body)
        self.assertEqual(active["group"]["delivery"]["status"], "MILESTONE_ACTIVE")
        self.engine = self.new_engine()
        replay = self.engine.apply_execution_command(PROJECT, "activate", body)
        self.assertTrue(replay["replayed"])
        self.assertEqual(active["last_event_seq"], replay["last_event_seq"])
        self.assertEqual(self.group()["delivery"], active["group"]["delivery"])
        self.assertEqual(self.engine.get_session(PROJECT).tasks["QA-FINAL"].state, TaskStatus.PENDING)
        events = self.engine.execution.read_events(self.engine.get_session(PROJECT), 0)
        self.assertEqual(sum(e["event_type"] == "project_review_result" for e in events), 1)
        self.assertEqual([e["seq"] for e in events], sorted({e["seq"] for e in events}))
        progress = [e["payload"]["snapshot_seq"] for e in events if e["event_type"] == "part_completed"]
        self.assertEqual(progress, list(range(1, len(progress) + 1)))

    def test_candidate_revocation_invalidates_landing_and_stale_delivery(self):
        self.start()
        self.produce(SYS)
        self.produce(NAR)
        self.command("approve", **self.decision_values(NAR))
        self.produce(LAND)
        self.command("candidate", **self.group_values())
        old_candidate = self.group_values()
        self.command("revoke", **self.decision_values(NAR))
        self.assertEqual(self.item(LAND)["state"], "QUEUED")
        self.assertIsNone(self.group()["candidate"])
        self.command("approve", **self.decision_values(NAR))
        self.produce(LAND)
        self.command("candidate", **self.group_values())
        with self.assertRaises(OrchestratorError):
            self.command("deliver", **{**old_candidate, "expected_revision": self.group()["state_revision"]})
        self.assertIsNone(self.group()["delivery"])

    def test_expired_generation_recovery_and_concurrent_cas(self):
        self.start()
        self.claim(NAR)
        old = self.item(NAR)["claim"]
        self.engine = self.new_engine()
        with patch("orchestrator.execution.time.time", return_value=old["expires_at"] + 1):
            self.claim(NAR)
            now = self.item(NAR)
            with self.assertRaises(OrchestratorError):
                self.command("submit", task_id=NAR, expected_revision=now["state_revision"],
                             generation=old["generation"], claim_token=old["token"])
            self.submit(NAR)
        values = self.decision_values(NAR)
        with self.assertRaises(OrchestratorError):
            self.command("approve", **{**values, "sha256": "incorrect"})
        engines = [self.engine, self.new_engine()]

        def approve(engine):
            try:
                engine.apply_execution_command(PROJECT, "approve", self.body(**values))
                return "approved"
            except OrchestratorError as exc:
                return exc.code

        with ThreadPoolExecutor(2) as pool:
            self.assertCountEqual(list(pool.map(approve, engines)), ["approved", "ERR_EXEC_CONFLICT"])
        self.assertEqual(self.item(NAR)["state"], "APPROVED")

    def test_write_scope_uses_segments(self):
        self.assertTrue(is_path_allowed("game/art/asset.png", ["game/art"]))
        self.assertFalse(is_path_allowed("game/artifacts/asset.png", ["game/art"]))
        self.assertFalse(is_path_allowed("game/art/../asset.png", ["game/art"]))

    def test_project_reset_cannot_apply_old_group_approval_to_identical_artifact(self):
        self.start()
        self.produce(NAR)
        stale = self.body(**self.decision_values(NAR))
        self.engine.load_project(FIXTURE, force_new_project=True)
        self.start()
        self.produce(NAR)
        self.assertEqual(stale["sha256"], self.item(NAR)["artifact"]["sha256"])
        with self.assertRaisesRegex(OrchestratorError, "执行组授权已变化"):
            self.engine.apply_execution_command(PROJECT, "approve", stale)
        self.assertEqual(self.item(NAR)["state"], "PENDING_GOD")


if __name__ == "__main__":
    unittest.main()
