"""v6.4: L2/L3 joint virtual tests for selective rework and E8 review reuse.

Two layers of coverage:

1. ``run_l2_group_reviews`` reuses a previously PASSed sibling only when its
   review key (artifact hashes + L1 evidence + managed extras + QA config/mode)
   is unchanged; a changed artifact forces a fresh review for that task only.
2. A real HTTP joint run (mock models, real L2<->L3 protocol) proves that an
   individual L2 failure re-dispatches only the failed task, keeps approved
   siblings in L3, and the second E8 round only calls L2 QA for the reworked
   task. After G2 spot-check approval the milestone becomes MILESTONE_ACTIVE.
"""

from __future__ import annotations

import copy
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from orchestrator.e8_receiver import run_l2_group_reviews
from orchestrator.engine import OrchestratorEngine
from orchestrator.execution_channel import InMemoryExecutionChannel
from se_contracts.schemas import (
    Level1Report,
    Level2Report,
    VerifyFinding,
)
from se_contracts.state_owner import force_rmtree
from execution_plane.server import ExecutionHTTPServer, StandaloneExecutionRuntime

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"

_SYS = {
    "files": [{"path": "game/src/systems/sys-001/index.json", "sha256": "a" * 64}],
}
_NAR = {
    "files": [{"path": "game/data/narrative/nar-001/index.yaml", "sha256": "b" * 64}],
}

# R-04: live reuse requires an explicit runtime/deployment/effective-model
# binding; the patched QA stub below reports the effective model "fake-qa".
_R04_QA_CONFIG = {
    "model": "qa-primary",
    "qa_runtime_version": "qa-runtime-v64-test",
    "qa_deployment_id": "qa-deployment-v64-test",
    "effective_model": "fake-qa",
}


def _l2_config(root: Path) -> dict:
    return {
        "state_root": str(root / "state"),
        "workspace_root": str(root / "workspace"),
        "policy": {"max_attempts": 3, "human_spot_check": []},
        "budget": {"project_cost_cap": 50.0, "project_call_cap": 2000, "per_attempt_call_cap": 40},
        "test_mode": {"all_workers_mock": True, "allow_mock_verification_for_tests": True},
    }


def _pass_report(task_id: str) -> Level2Report:
    return Level2Report(
        task_id=task_id,
        attempt=1,
        decision="PASS",
        reviewer_model="fake-qa",
        findings=[VerifyFinding(ac_id=f"{task_id}-AC1", result="PASS", evidence="ok")],
        summary="ok",
    )


class TestL2ReviewReuseUnit(unittest.TestCase):
    """Reuse is keyed on exactly what the L2 reviewer saw; any drift reruns QA."""

    def test_unchanged_pass_reused_changed_artifact_reruns(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v64_l2_reuse_") as tmp:
            root = Path(tmp)
            channel = InMemoryExecutionChannel(blob_root=root / "blobs")
            engine = OrchestratorEngine(_l2_config(root), base_dir=ROOT, force_mock=True, channel=channel)
            session, _ = engine.load_project(FIXTURE)
            bundle = engine._get_bundle(session)
            workdir = root / "review"
            workdir.mkdir(parents=True, exist_ok=True)
            group_entry = {"task_ids": ["SYS-001", "NAR-001"]}
            artifacts = {"SYS-001": copy.deepcopy(_SYS), "NAR-001": copy.deepcopy(_NAR)}
            l1_reports = {
                tid: Level1Report(passed=True, failed_checks=[], manual_required=[], details={}).model_dump(mode="json")
                for tid in ("SYS-001", "NAR-001")
            }

            calls: list[str] = []

            def qa(task, ctx, l1, bundle_arg, workdir_arg, **kwargs):
                calls.append(task.task_id)
                return _pass_report(task.task_id)

            with patch("orchestrator.e8_receiver.run_level2_qa", side_effect=qa):
                first = run_l2_group_reviews(
                    session,
                    bundle,
                    group_entry,
                    artifacts,
                    workdir,
                    l1_reports,
                    is_mock_mode=False,
                    qa_config=dict(_R04_QA_CONFIG),
                )
            self.assertEqual(set(calls), {"SYS-001", "NAR-001"})
            self.assertEqual(first["reused_task_ids"], [])
            for tid in ("SYS-001", "NAR-001"):
                self.assertEqual(first["reports"][tid]["decision"], "PASS")
                self.assertIn("review_key", first["reports"][tid])
                self.assertIs(first["reports"][tid]["reused"], False)

            # Round 2: nothing the reviewer saw changed -> zero QA calls.
            calls.clear()

            def fail_if_called(*args, **kwargs):
                raise AssertionError("unchanged PASS siblings must be reused without calling L2 QA")

            with patch("orchestrator.e8_receiver.run_level2_qa", side_effect=fail_if_called):
                second = run_l2_group_reviews(
                    session,
                    bundle,
                    group_entry,
                    artifacts,
                    workdir,
                    l1_reports,
                    is_mock_mode=False,
                    qa_config=dict(_R04_QA_CONFIG),
                    previous_l2_reports=first["reports"],
                )
            self.assertEqual(calls, [])
            self.assertEqual(second["reused_task_ids"], ["NAR-001", "SYS-001"])
            for tid in ("SYS-001", "NAR-001"):
                self.assertIs(second["reports"][tid]["reused"], True)
                self.assertEqual(second["reports"][tid]["decision"], "PASS")

            # Round 3: NAR-001's declared artifact hash changed -> only it is rerun.
            changed = copy.deepcopy(artifacts)
            changed["NAR-001"]["files"][0]["sha256"] = "c" * 64
            calls.clear()

            with patch("orchestrator.e8_receiver.run_level2_qa", side_effect=qa):
                third = run_l2_group_reviews(
                    session,
                    bundle,
                    group_entry,
                    changed,
                    workdir,
                    l1_reports,
                    is_mock_mode=False,
                    qa_config=dict(_R04_QA_CONFIG),
                    previous_l2_reports=first["reports"],
                )
            self.assertEqual(calls, ["NAR-001"])
            self.assertEqual(third["reused_task_ids"], ["SYS-001"])
            self.assertIs(third["reports"]["SYS-001"]["reused"], True)
            self.assertIs(third["reports"]["NAR-001"]["reused"], False)
            self.assertNotEqual(
                third["reports"]["NAR-001"]["review_key"],
                first["reports"]["NAR-001"]["review_key"],
            )


class TestL2L3JointVirtualFlow(unittest.TestCase):
    """Real HTTP L2<->L3 run: partial rework, preserved siblings, reused L2 PASS."""

    def test_partial_failure_redispatch_reuses_approved_siblings(self) -> None:
        base = Path(tempfile.mkdtemp(prefix="v64_joint_"))
        self.addCleanup(force_rmtree, base)
        shared_dir = base / "shared_blobs"
        shared_dir.mkdir(parents=True, exist_ok=True)

        exec_rt = StandaloneExecutionRuntime(
            {
                "state_root": str(base / "exec"),
                "execution_http_bridge": True,
                "shared_blob_dir": str(shared_dir),
                "integration_owner": "orchestrator",
            },
            base_dir=ROOT,
            force_mock=True,
        )
        exec_srv = ExecutionHTTPServer(("127.0.0.1", 0), exec_rt, ROOT / "frontend")
        exec_url = f"http://127.0.0.1:{exec_srv.server_port}"
        exec_th = threading.Thread(target=exec_srv.serve_forever, daemon=True)
        exec_th.start()
        try:
            o_eng = OrchestratorEngine(
                {
                    "state_root": str(base / "orch"),
                    "workspace_root": str(base / "ws"),
                    "execution_url": exec_url,
                    "shared_blob_dir": str(shared_dir),
                    "test_mode": {"all_workers_mock": True, "allow_mock_verification_for_tests": True},
                },
                base_dir=ROOT,
                force_mock=True,
                integration_owner="orchestrator",
            )
            sess, _mode = o_eng.load_project(FIXTURE)
            pid = sess.project_id
            o_eng.apply_gate_decision(
                pid,
                "G1",
                {"action": "confirm", "tech_profile": sess.tech_profile.model_dump(mode="json")},
            )

            # --- bootstrap: dispatch -> L3 autorun -> sync -> E8 -> activate ---
            disp1 = o_eng.dispatch_ready_groups(pid)
            self.assertIn("TG-BOOTSTRAP-TECH", disp1.get("dispatched_groups") or [])
            boot_ar = exec_rt.autorun_group(pid, group_id="TG-BOOTSTRAP-TECH", approve_pending=True)
            self.assertTrue(boot_ar.get("delivered"), boot_ar.get("errors"))
            exec_rt.poll_protocol(pid)
            o_eng.sync_execution(pid)
            boot_rec = o_eng.receive_e8_package(pid, "TG-BOOTSTRAP-TECH")
            self.assertEqual(boot_rec.get("verdict"), "TECH_ACCEPTED", boot_rec)
            boot_act = o_eng.activate_milestone(pid, "TG-BOOTSTRAP-TECH")
            self.assertEqual(boot_act.get("status"), "MILESTONE_ACTIVE")

            # --- first production wave: pick GDD-M01 ---
            disp2 = o_eng.dispatch_ready_groups(pid)
            self.assertIn("TG-GDD-M01", disp2.get("dispatched_groups") or [])
            gid = "TG-GDD-M01"
            overview = o_eng.get_execution_overview(pid)
            task_ids = list((overview["plan"]["groups"].get(gid) or {}).get("task_ids") or [])
            self.assertGreaterEqual(len(task_ids), 2, task_ids)
            failed_tid = task_ids[0]
            siblings = task_ids[1:]

            first_ar = exec_rt.autorun_group(pid, group_id=gid, approve_pending=True)
            self.assertTrue(first_ar.get("delivered"), first_ar.get("errors"))
            first_steps = first_ar.get("steps") or []
            self.assertGreater(len(first_steps), 5)
            exec_rt.poll_protocol(pid)
            o_eng.sync_execution(pid)

            # --- E8 round 1: only ART-001 fails, all siblings PASS ---
            qa_calls: list[str] = []
            qa_state = {"fail": True}

            def fake_qa(task, ctx, l1, bundle_arg, workdir_arg, **kwargs):
                qa_calls.append(task.task_id)
                if task.task_id == failed_tid and qa_state["fail"]:
                    return Level2Report(
                        task_id=task.task_id,
                        attempt=1,
                        decision="FAIL",
                        findings=[
                            VerifyFinding(
                                ac_id=f"{failed_tid}-AC1",
                                result="FAIL",
                                defect_type="IMPLEMENTATION",
                                evidence="缺少核心循环",
                                fix_hint="补齐 update/render 循环",
                            )
                        ],
                        summary="needs rework",
                    )
                return _pass_report(task.task_id)

            with patch("orchestrator.e8_receiver.run_level2_qa", side_effect=fake_qa):
                rejected = o_eng.receive_e8_package(pid, gid)
            self.assertEqual(rejected.get("verdict"), "TECH_REJECTED", rejected)
            evidence = (rejected.get("failure") or {}).get("evidence") or {}
            self.assertEqual(evidence.get("failed_task_ids"), [failed_tid])
            self.assertIn(failed_tid, evidence.get("l2_feedback") or {})
            self.assertEqual(set(qa_calls), set(task_ids))

            # --- selective re-dispatch: only the failed task is reset in L3 ---
            red = o_eng.dispatch_ready_groups(pid)
            self.assertIn(gid, red.get("dispatched_groups") or [])
            grp = (exec_rt.get_snapshot(pid).get("groups") or {}).get(gid) or {}
            items = grp.get("items") or {}
            self.assertEqual((items.get(failed_tid) or {}).get("state"), "QUEUED")
            self.assertTrue((items.get(failed_tid) or {}).get("artifact"))
            for tid in siblings:
                self.assertEqual((items.get(tid) or {}).get("state"), "APPROVED", tid)
                self.assertTrue((items.get(tid) or {}).get("artifact"), tid)

            rework_ar = exec_rt.autorun_group(pid, group_id=gid, approve_pending=True)
            self.assertTrue(rework_ar.get("delivered"), rework_ar.get("errors"))
            rework_steps = rework_ar.get("steps") or []
            task_bound = [
                (s.get("action"), s.get("task_id"))
                for s in rework_steps
                if s.get("task_id")
            ]
            # Only failed_tid is claimed/submitted/approved; approved siblings are untouched.
            self.assertTrue(task_bound, rework_steps)
            self.assertEqual({tid for _action, tid in task_bound}, {failed_tid}, task_bound)
            self.assertEqual(
                {action for action, _tid in task_bound},
                {"claim", "submit", "approve"},
                task_bound,
            )
            exec_rt.poll_protocol(pid)
            o_eng.sync_execution(pid)

            # --- E8 round 2: only failed_tid is re-reviewed; siblings reused ---
            qa_calls.clear()
            qa_state["fail"] = False
            with patch("orchestrator.e8_receiver.run_level2_qa", side_effect=fake_qa):
                accepted = o_eng.receive_e8_package(pid, gid)
            self.assertEqual(accepted.get("verdict"), "TECH_ACCEPTED", accepted)
            self.assertEqual(qa_calls, [failed_tid])
            reports = accepted.get("l2_reports") or {}
            self.assertIs(reports[failed_tid].get("reused"), False)
            for tid in siblings:
                self.assertIs(reports[tid].get("reused"), True, tid)
            self.assertEqual(set(accepted.get("reused_task_ids") or []), set(siblings))

            # --- G2 spot-check approval for AUD tasks, then milestone activation ---
            sess_now = o_eng.get_session(pid)
            approved_spot = []
            for tid, task in sess_now.tasks.items():
                if (
                    task.decision_kind is not None
                    and task.state.value == "WAITING_DECISION"
                    and getattr(task.decision_kind, "value", "") == "SPOT_CHECK"
                ):
                    o_eng.apply_gate_decision(
                        pid,
                        "G2",
                        {"task_id": tid, "action": "approve_spot_check", "actor": "human_director"},
                    )
                    approved_spot.append(tid)
            self.assertIn("AUD-001", approved_spot, approved_spot)
            act = o_eng.activate_milestone(pid, gid)
            self.assertEqual(act.get("status"), "MILESTONE_ACTIVE")
            sess_after = o_eng.get_session(pid)
            for tid in task_ids:
                self.assertEqual(sess_after.tasks[tid].state.value, "SUCCEEDED", tid)
        finally:
            exec_srv.shutdown()
            exec_srv.server_close()
            exec_th.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
