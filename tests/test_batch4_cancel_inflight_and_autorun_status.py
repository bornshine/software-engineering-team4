"""Batch 4 Track A regression tests:
- 4.1 cancel_running emits CANCEL_INFLIGHT (not REVOKE_SPEC), drains in-flight claims,
      sets recoverable paused_by_orchestrator=True without revoked=True, and seamlessly
      recovers on same-version re-dispatch; Delta upgrade still emits REVOKE_SPEC and
      permanently locks old spec.
- 4.2 Single source of truth for busy/active_autoruns via AutorunJobs + StandaloneExecutionRuntime
      and /live-status, plus unified human-pause terminal semantics (paused_for_human=True,
      stop_category, status='succeeded' instead of false ERR_AUTORUN_STOPPED).
"""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from urllib.request import urlopen
from uuid import uuid4

from execution_plane.autorun_jobs import AutorunJobs
from execution_plane.server import ExecutionHTTPServer, StandaloneExecutionRuntime
from orchestrator.engine import OrchestratorEngine
from orchestrator.execution_channel import InMemoryExecutionChannel
from se_contracts.hashing import stable_json_sha256
from se_contracts.schemas import OrchestratorError, TaskStatus

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_V1 = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
FIXTURE_V2 = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.1.0"
PROJECT = "xiyou-nverguo"
SPEC = "v1.0.0"
BOOT = "TG-BOOTSTRAP-TECH"


def _wait_job(jobs: AutorunJobs, project_id: str, job_id: str, timeout: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = jobs.get(project_id, job_id)
        if job and job.get("status") not in ("queued", "running"):
            return job
        time.sleep(0.01)
    raise AssertionError(f"job {job_id} did not finish within {timeout}s")


class TestBatch4CancelInflightAndDeltaRevoke(unittest.TestCase):
    def _new_l2_engine(self, tmp: Path):
        channel = InMemoryExecutionChannel(blob_root=tmp / "blobs")
        cfg = {
            "state_root": str(tmp / "l2_state"),
            "workspace_root": str(tmp / "l2_ws"),
            "test_mode": {"all_workers_mock": True},
        }
        engine = OrchestratorEngine(cfg, base_dir=ROOT, force_mock=True, channel=channel)
        return engine, channel

    def _new_l3_remote_runtime(self, tmp: Path):
        rt = StandaloneExecutionRuntime(
            {
                "state_root": str(tmp / "l3_state"),
                "execution_http_bridge": True,
                "execution_reconcile_interval_seconds": 0,
            },
            base_dir=ROOT,
            force_mock=True,
        )
        self.addCleanup(rt.close)
        session = rt.load_handoff(
            FIXTURE_V1, engine_plugin_id="html5-web", selection_source="test", _persist=False
        )
        bundle = rt._bundles[PROJECT]
        key = (PROJECT, SPEC)
        with closing(rt.service._connect()) as db, db:
            draft = rt.service._draft(session, bundle)
            plan = {**draft, "dispatched": {}}
            rt.service._save(db, key, plan)
        return rt, session, bundle, key, plan["revision_seq"]

    @staticmethod
    def _send_remote(rt, key, session, bundle, seq: int, event_type: str, payload: dict, attachment=None):
        attachment = attachment or {}
        event = {
            "event_id": str(uuid4()),
            "event_type": event_type,
            "interface_version": "exec-v2",
            "source": "orchestrator",
            "project_id": key[0],
            "spec_version": key[1],
            "emitted_at": "2026-12-29T00:00:00Z",
            "emitted_by": "orchestrator",
            "payload": payload,
        }
        digest = stable_json_sha256({"seq": seq, "event": event, "attachment": attachment})
        with closing(rt.service._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                rt.service._receive_remote(db, key, session, bundle, seq, event, attachment, digest)
                db.commit()
            except Exception:
                db.rollback()
                raise
        rt.service._flush_total_rework_invalidations()
        rt.invalidate_snapshot_cache(key[0])

    @staticmethod
    def _boot_attachment() -> dict:
        return {
            "handoff_dir": str(FIXTURE_V1),
            "engine_plugin_id": "html5-web",
            "engine_selection_source": "test",
            "baseline": "test-baseline",
            "head_commit": "0" * 40,
            "tech_commit": None,
            "external_tasks": {},
            "write_scopes": {"TECH-001": ["game/"]},
            "task_contexts": {"TECH-001": {"task_id": "TECH-001"}},
        }

    def test_cancel_running_sends_cancel_inflight_and_recovers_on_same_spec_redispatch(self) -> None:
        with tempfile.TemporaryDirectory(prefix="se-batch4-cancel-") as tmp_s:
            tmp = Path(tmp_s)
            # 1) L2 side: cancel_running emits CANCEL_INFLIGHT, NEVER REVOKE_SPEC.
            engine, channel = self._new_l2_engine(tmp)
            sess, _ = engine.load_project(FIXTURE_V1)
            engine.apply_gate_decision(sess.project_id, "G1", {"option": "confirm"})
            s = engine.get_session(sess.project_id)
            s.tasks["TECH-001"].state = TaskStatus.RUNNING
            engine.store.save_session(s)

            engine.control(sess.project_id, "cancel_running")
            ctrl_actions = [
                rec["event"]["payload"]["action"]
                for rec in channel.sent_events
                if rec["event"]["event_type"] == "execution_control"
            ]
            self.assertIn("CANCEL_INFLIGHT", ctrl_actions)
            self.assertNotIn("REVOKE_SPEC", ctrl_actions)
            self.assertEqual(engine.get_session(sess.project_id).tasks["TECH-001"].state, TaskStatus.READY)

            # 2) L3 side: CANCEL_INFLIGHT drains EXECUTING claim, bumps generation, sets paused=True,
            #    keeps authorization_revoked=False, and allows seamless same-version re-dispatch!
            rt, l3_sess, l3_bundle, key, rev_seq = self._new_l3_remote_runtime(tmp)
            auth1 = str(uuid4())
            self._send_remote(
                rt, key, l3_sess, l3_bundle, 1, "group_dispatched",
                {"group_id": BOOT, "group_kind": "bootstrap", "authorization_id": auth1, "revision_seq": rev_seq},
                self._boot_attachment(),
            )
            item1 = rt.get_snapshot(PROJECT)["groups"][BOOT]["items"]["TECH-001"]
            rt.apply_command(PROJECT, "claim", {
                "command_id": str(uuid4()),
                "spec_version": SPEC,
                "group_id": BOOT,
                "authorization_id": auth1,
                "task_id": "TECH-001",
                "expected_revision": item1["state_revision"],
            })
            claimed = rt.get_snapshot(PROJECT)["groups"][BOOT]["items"]["TECH-001"]
            self.assertEqual(claimed["state"], "EXECUTING")
            old_claim = dict(claimed["claim"])

            self._send_remote(
                rt, key, l3_sess, l3_bundle, 2, "execution_control",
                {"action": "CANCEL_INFLIGHT", "reason": "取消所有在途执行任务"},
            )
            snap_after_cancel = rt.get_snapshot(PROJECT)
            self.assertTrue(snap_after_cancel["paused"])
            self.assertFalse(snap_after_cancel["authorization_revoked"])
            drained = snap_after_cancel["groups"][BOOT]["items"]["TECH-001"]
            self.assertEqual(drained["state"], "QUEUED")
            self.assertIsNone(drained["claim"])
            self.assertFalse(drained["can_claim"])

            # Stale claim from before CANCEL_INFLIGHT cannot submit.
            with self.assertRaises(OrchestratorError):
                rt.apply_command(PROJECT, "submit", {
                    "command_id": str(uuid4()),
                    "spec_version": SPEC,
                    "group_id": BOOT,
                    "authorization_id": auth1,
                    "task_id": "TECH-001",
                    "expected_revision": drained["state_revision"],
                    "generation": old_claim["generation"],
                    "claim_token": old_claim["token"],
                })

            # Fresh same-version group_dispatched auto-clears paused_by_cancel_inflight and succeeds!
            auth2 = str(uuid4())
            self._send_remote(
                rt, key, l3_sess, l3_bundle, 3, "group_dispatched",
                {"group_id": BOOT, "group_kind": "bootstrap", "authorization_id": auth2, "revision_seq": rev_seq},
                self._boot_attachment(),
            )
            snap_recovered = rt.get_snapshot(PROJECT)
            self.assertFalse(snap_recovered["paused"])
            self.assertFalse(snap_recovered["authorization_revoked"])
            item2 = snap_recovered["groups"][BOOT]["items"]["TECH-001"]
            self.assertTrue(item2["can_claim"])
            rt.apply_command(PROJECT, "claim", {
                "command_id": str(uuid4()),
                "spec_version": SPEC,
                "group_id": BOOT,
                "authorization_id": auth2,
                "task_id": "TECH-001",
                "expected_revision": item2["state_revision"],
            })
            self.assertEqual(
                rt.get_snapshot(PROJECT)["groups"][BOOT]["items"]["TECH-001"]["state"],
                "EXECUTING",
            )

    def test_delta_upgrade_still_emits_revoke_spec_and_permanently_locks_old_spec(self) -> None:
        with tempfile.TemporaryDirectory(prefix="se-batch4-delta-") as tmp_s:
            tmp = Path(tmp_s)
            engine, channel = self._new_l2_engine(tmp)
            sess, _ = engine.load_project(FIXTURE_V1)
            engine.apply_gate_decision(sess.project_id, "G1", {"option": "confirm"})
            s = engine.get_session(sess.project_id)
            for t in s.tasks.values():
                t.state = TaskStatus.SUCCEEDED
                t.last_commit = "1" * 40
            engine.store.save_session(s)

            upgraded, mode = engine.load_project(FIXTURE_V2)
            self.assertEqual(mode, "UPGRADE")
            self.assertEqual(upgraded.spec_version, "v1.1.0")
            ctrl_actions = [
                rec["event"]["payload"]["action"]
                for rec in channel.sent_events
                if rec["event"]["event_type"] == "execution_control"
            ]
            self.assertIn("REVOKE_SPEC", ctrl_actions)

            # On L3, REVOKE_SPEC permanently sets authorization_revoked=True and refuses re-dispatch.
            rt, l3_sess, l3_bundle, key, rev_seq = self._new_l3_remote_runtime(tmp)
            self._send_remote(
                rt, key, l3_sess, l3_bundle, 1, "group_dispatched",
                {"group_id": BOOT, "group_kind": "bootstrap", "authorization_id": str(uuid4()), "revision_seq": rev_seq},
                self._boot_attachment(),
            )
            self._send_remote(
                rt, key, l3_sess, l3_bundle, 2, "execution_control",
                {"action": "REVOKE_SPEC", "reason": "Delta 升版"},
            )
            snap = rt.get_snapshot(PROJECT)
            self.assertTrue(snap["authorization_revoked"])
            with self.assertRaises(OrchestratorError) as raised:
                self._send_remote(
                    rt, key, l3_sess, l3_bundle, 3, "group_dispatched",
                    {"group_id": BOOT, "group_kind": "bootstrap", "authorization_id": str(uuid4()), "revision_seq": rev_seq},
                    self._boot_attachment(),
                )
            self.assertIn("撤销", str(raised.exception))


class TestBatch4BusyStateAndHumanPauseSemantics(unittest.TestCase):
    def _build_runtime(self, root: Path, max_retries: int = 2):
        rt = StandaloneExecutionRuntime(
            {
                "state_root": str(root / "state"),
                "test_mode": {"all_workers_mock": True},
                "autorun_max_item_retries": max_retries,
                "execution_reconcile_interval_seconds": 0,
            },
            base_dir=ROOT,
            force_mock=True,
        )
        self.addCleanup(rt.close)
        sess = rt.load_handoff(FIXTURE_V1, _persist=False)
        return rt, sess.project_id

    def test_queued_and_running_autorun_jobs_report_busy_true_in_runtime_and_live_status(self) -> None:
        with tempfile.TemporaryDirectory(prefix="se-batch4-busy-") as tmp_s:
            rt, pid = self._build_runtime(Path(tmp_s))
            server = ExecutionHTTPServer(("127.0.0.1", 0), rt, ROOT / "frontend")
            port = server.server_address[1]
            t_srv = threading.Thread(target=server.serve_forever, daemon=True)
            t_srv.start()
            self.addCleanup(server.shutdown)
            self.addCleanup(server.server_close)

            # Server and runtime share the exact same AutorunJobs instance.
            self.assertIs(server.autorun_jobs, rt.autorun_jobs)

            entered = threading.Event()
            release = threading.Event()

            def _blocking_wave(_project_id: str) -> dict:
                entered.set()
                release.wait(timeout=5.0)
                return {
                    "project_id": _project_id,
                    "wave_groups": [BOOT],
                    "delivered_groups": [BOOT],
                    "pending_review_groups": [],
                    "failed_groups": [],
                    "steps": [{"action": "deliver", "group_id": BOOT}],
                    "errors": [],
                    "delivered": True,
                    "paused_for_human": False,
                    "stop_category": "delivered",
                    "stopped_reason": None,
                }

            code, ticket = server.autorun_jobs.submit(_blocking_wave, pid, _job_kind="wave")
            self.assertEqual(code, 202)
            self.assertTrue(entered.wait(timeout=3.0))

            # Single source of truth: active_jobs_for, active_autoruns_for, get_snapshot, and /live-status all agree busy=True.
            active_jobs = rt.autorun_jobs.active_jobs_for(pid)
            self.assertEqual(len(active_jobs), 1)
            self.assertEqual(active_jobs[0]["job_id"], ticket["job_id"])
            self.assertTrue(rt.active_autoruns_for(pid))
            self.assertTrue(rt.get_snapshot(pid)["busy"])

            with urlopen(f"http://127.0.0.1:{port}/api/projects/{pid}/live-status") as resp:
                live = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(live["busy"])
            self.assertTrue(live["active_autoruns"])
            self.assertEqual(live["autorun_max_item_retries"], 2)
            for required_key in (
                "waiting_dispositions",
                "pending_reviews",
                "pending_group_reviews",
                "rejected_packages",
            ):
                self.assertIn(required_key, live)

            release.set()
            done = _wait_job(server.autorun_jobs, pid, ticket["job_id"])
            self.assertEqual(done["status"], "succeeded")
            self.assertEqual(rt.autorun_jobs.active_jobs_for(pid), [])

    def test_single_group_human_pause_pending_god_and_retry_exhausted_succeed_without_err_autorun_stopped(self) -> None:
        with tempfile.TemporaryDirectory(prefix="se-batch4-human-pause-") as tmp_s:
            rt, pid = self._build_runtime(Path(tmp_s), max_retries=2)
            snap = rt.get_snapshot(pid)
            ready = next(g for g in snap["plan"]["groups"] if g["can_dispatch"])
            gid = ready["group_id"]
            snap = rt.apply_command(
                pid,
                "dispatch",
                {
                    "spec_version": snap["spec_version"],
                    "group_id": gid,
                    "plan_revision": snap["plan"]["revision_seq"],
                    "command_id": str(uuid4()),
                },
                allow_live=False,
            )
            tids = list(snap["groups"][gid]["items"].keys())
            first_tid = tids[0]

            # Case 1: Put item in PENDING_GOD (simulating art/audio waiting human review).
            with rt._lock:
                session, _ = rt._require_project(pid)
                key = (session.project_id, session.spec_version)
                with closing(rt.service._connect()) as db, db:
                    db.execute("BEGIN IMMEDIATE")
                    plan = rt.service._load(db, key)
                    grp = plan["dispatched"][gid]
                    it = grp["items"][first_tid]
                    it["state"] = "PENDING_GOD"
                    it["claim"] = None
                    it["state_revision"] = int(it.get("state_revision") or 0) + 1
                    grp["state_revision"] = int(grp.get("state_revision") or 0) + 1
                    rt.service._save(db, key, plan)
            rt.invalidate_snapshot_cache(pid)

            jobs = AutorunJobs()
            code, ticket = jobs.submit(
                rt.autorun_group,
                pid,
                group_id=gid,
                approve_pending=False,
                allow_live=False,
                max_workers=1,
                _job_kind="group",
                _job_group_id=gid,
            )
            self.assertEqual(code, 202)
            done = _wait_job(jobs, pid, ticket["job_id"])
            self.assertEqual(done["status"], "succeeded", done)
            self.assertTrue(done["paused_for_human"])
            self.assertEqual(done["stop_category"], "human_review")
            self.assertNotIn("error_code", done)
            self.assertEqual(done["result"]["pending_review_tasks"], [first_tid])

            # Case 2: Force item into retry-exhausted SCREEN_REJECTED -> parks to WAITING_DISPOSITION(retry_exhausted)
            # and completes with status='succeeded', paused_for_human=True, stop_category='retry_exhausted'.
            with rt._lock:
                session, _ = rt._require_project(pid)
                key = (session.project_id, session.spec_version)
                with closing(rt.service._connect()) as db, db:
                    db.execute("BEGIN IMMEDIATE")
                    plan = rt.service._load(db, key)
                    grp = plan["dispatched"][gid]
                    it = grp["items"][first_tid]
                    it["state"] = "SCREEN_REJECTED"
                    it["claim"] = None
                    it["autorun_retry_count"] = 5
                    it["state_revision"] = int(it.get("state_revision") or 0) + 1
                    grp["state_revision"] = int(grp.get("state_revision") or 0) + 1
                    rt.service._save(db, key, plan)
            rt.invalidate_snapshot_cache(pid)

            code2, ticket2 = jobs.submit(
                rt.autorun_group,
                pid,
                group_id=gid,
                approve_pending=True,
                allow_live=False,
                max_workers=1,
                _job_kind="group",
                _job_group_id=gid,
            )
            self.assertEqual(code2, 202)
            done2 = _wait_job(jobs, pid, ticket2["job_id"])
            self.assertEqual(done2["status"], "succeeded", done2)
            self.assertTrue(done2["paused_for_human"])
            self.assertEqual(done2["stop_category"], "retry_exhausted")
            self.assertNotIn("error_code", done2)
            self.assertEqual(done2["result"]["waiting_disposition_tasks"], [first_tid])

            # Case 3: True error and true noop still fail with exact error codes.
            _, t_err = jobs.submit(
                lambda _p: {
                    "steps": [{"action": "claim"}],
                    "errors": [{"error_code": "ERR_EXEC_AI_PROVIDER", "message": "boom"}],
                    "delivered": False,
                    "paused_for_human": False,
                    "stop_category": "error",
                },
                pid,
                _job_kind="group",
                _job_group_id=gid,
            )
            done_err = _wait_job(jobs, pid, t_err["job_id"])
            self.assertEqual(done_err["status"], "failed")
            self.assertEqual(done_err["error_code"], "ERR_EXEC_AI_PROVIDER")

            _, t_noop = jobs.submit(
                lambda _p: {
                    "steps": [],
                    "errors": [],
                    "delivered": False,
                    "paused_for_human": False,
                    "stop_category": "noop",
                },
                pid,
                _job_kind="project",
            )
            done_noop = _wait_job(jobs, pid, t_noop["job_id"])
            self.assertEqual(done_noop["status"], "failed")
            self.assertEqual(done_noop["error_code"], "ERR_AUTORUN_NOOP")


if __name__ == "__main__":
    unittest.main()
