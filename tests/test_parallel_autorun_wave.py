"""Tests for true multi-group parallel execution in L3 (autorun_wave + per-group locks)."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from execution_plane import StandaloneExecutionRuntime
from execution_plane.autorun_jobs import AutorunJobs
from execution_plane.server import (
    ExecutionHTTPServer,
    _infer_group_discipline,
    _select_discipline_diverse_groups,
)
from se_contracts.schemas import OrchestratorError, TaskStatus

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"

# 两个完全独立的全 AUTO 组（无依赖、无 RIGID）。
TWO_AUTO_GROUPS = """schema_version: execution-template/v2
project_id: xiyou-nverguo
spec_versions: [v1.0.0]
groups:
  - group_id: TG-PAR-A
    checkpoint: TG-PAR-A-M1
    items:
      - {task_id: SYS-001, rigidity: AUTO}
  - group_id: TG-PAR-B
    checkpoint: TG-PAR-B-M1
    items:
      - {task_id: SYS-002, rigidity: AUTO}
"""

# 混合波次：A 为纯 AUTO（自动交付），B 含 RIGID+landing=required（停在 PENDING_GOD）。
MIXED_RIGID_AUTO_GROUPS = """schema_version: execution-template/v2
project_id: xiyou-nverguo
spec_versions: [v1.0.0]
groups:
  - group_id: TG-MIX-AUTO
    checkpoint: TG-MIX-AUTO-M1
    items:
      - {task_id: SYS-001, rigidity: AUTO}
  - group_id: TG-MIX-RIGID
    checkpoint: TG-MIX-RIGID-M1
    items:
      - {task_id: SYS-002, rigidity: AUTO}
      - {task_id: NAR-002, rigidity: RIGID, landing: required}
"""


class ParallelAutorunWaveTest(unittest.TestCase):
    def _new_runtime(self, template_text: str, config: dict | None = None):
        tmp = tempfile.TemporaryDirectory(prefix="l3-wave-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        tpl = root / "template.yaml"
        tpl.write_text(template_text, encoding="utf-8")
        opts = {
            "state_root": str(root / "state"),
            "execution_templates": [str(tpl)],
            "integration_owner": "execution",
        }
        opts.update(config or {})
        rt = StandaloneExecutionRuntime(opts, base_dir=ROOT, force_mock=True)
        self.addCleanup(rt.close)
        rt.load_handoff(FIXTURE, engine_plugin_id="html5-web")
        sess = rt._sessions[PROJECT]
        sess.tasks["TECH-001"].state = TaskStatus.SUCCEEDED
        sess.tasks["TECH-001"].last_commit = "a" * 40
        return rt

    def test_wave_executes_independent_groups_concurrently(self):
        rt = self._new_runtime(TWO_AUTO_GROUPS)
        barrier = threading.Barrier(2, timeout=5.0)
        entered = []
        entered_lock = threading.Lock()
        orig_impl = rt._autorun_group_impl

        def barrier_impl(project_id, *, group_id=None, **kwargs):
            with entered_lock:
                entered.append(group_id)
            # Only both groups running simultaneously can pass this barrier.
            barrier.wait()
            return orig_impl(project_id, group_id=group_id, **kwargs)

        rt._autorun_group_impl = barrier_impl
        res = rt.autorun_wave(PROJECT, max_parallel_groups=2, approve_pending=False, allow_live=True)

        self.assertEqual(set(entered), {"TG-PAR-A", "TG-PAR-B"})
        self.assertEqual(set(res["wave_groups"]), {"TG-PAR-A", "TG-PAR-B"})
        self.assertEqual(set(res["delivered_groups"]), {"TG-PAR-A", "TG-PAR-B"})
        self.assertEqual(res["pending_review_groups"], [])
        self.assertEqual(res["failed_groups"], [])
        self.assertEqual(res["errors"], [])
        self.assertTrue(res["delivered"])
        self.assertFalse(res["paused_for_human"])

    def test_explicit_group_autorun_locks_allow_parallel_distinct_groups(self):
        rt = self._new_runtime(TWO_AUTO_GROUPS)
        barrier = threading.Barrier(2, timeout=5.0)

        def stub_impl(project_id, *, group_id=None, **kwargs):
            barrier.wait()
            return {
                "group_id": group_id,
                "delivered": True,
                "steps": [{"action": "stub", "group_id": group_id}],
                "errors": [],
                "stopped_reason": None,
                "snapshot": rt.get_snapshot(project_id),
            }

        rt._autorun_group_impl = stub_impl
        out = {}

        def run(gid):
            out[gid] = rt.autorun_group(PROJECT, group_id=gid, allow_live=True)

        t1 = threading.Thread(target=run, args=("TG-PAR-A",))
        t2 = threading.Thread(target=run, args=("TG-PAR-B",))
        t1.start()
        t2.start()
        t1.join(timeout=6.0)
        t2.join(timeout=6.0)
        self.assertFalse(t1.is_alive())
        self.assertFalse(t2.is_alive())
        self.assertTrue(out["TG-PAR-A"]["delivered"])
        self.assertTrue(out["TG-PAR-B"]["delivered"])

    def test_total_merge_lock_serializes_receive_and_retries_base_changed(self):
        rt = self._new_runtime(TWO_AUTO_GROUPS)
        # First dispatch and run both groups through deliver? Simpler: drive both to DELIVERED
        # via mocked receive calls so we deterministically measure concurrency inside `receive`.
        state_lock = threading.Lock()
        active_receive = 0
        peak_receive = 0
        receive_attempts: dict[str, int] = {}
        orig_apply = rt.apply_command

        def instrumented_apply(project_id, action, body, **kwargs):
            nonlocal active_receive, peak_receive
            if action == "receive":
                gid = body["group_id"]
                with state_lock:
                    active_receive += 1
                    peak_receive = max(peak_receive, active_receive)
                    attempt = receive_attempts.get(gid, 0) + 1
                    receive_attempts[gid] = attempt
                try:
                    time.sleep(0.08)
                    if gid == "TG-PAR-B" and attempt == 1:
                        raise OrchestratorError("ERR_BASE_CHANGED", "simulated HEAD movement")
                    return orig_apply(project_id, action, body, **kwargs)
                finally:
                    with state_lock:
                        active_receive -= 1
            return orig_apply(project_id, action, body, **kwargs)

        rt.apply_command = instrumented_apply
        res = rt.autorun_wave(PROJECT, max_parallel_groups=2, approve_pending=False, allow_live=True)

        self.assertEqual(peak_receive, 1, "receive must be strictly serialized per project")
        self.assertGreaterEqual(receive_attempts.get("TG-PAR-B", 0), 2, "ERR_BASE_CHANGED should trigger retry")
        self.assertEqual(set(res["delivered_groups"]), {"TG-PAR-A", "TG-PAR-B"})
        self.assertEqual(res["failed_groups"], [])
        self.assertEqual(res["errors"], [])

    def test_mixed_rigid_and_auto_wave_does_not_block_auto(self):
        rt = self._new_runtime(MIXED_RIGID_AUTO_GROUPS)
        res = rt.autorun_wave(PROJECT, max_parallel_groups=2, approve_pending=False, allow_live=True)

        self.assertEqual(set(res["wave_groups"]), {"TG-MIX-AUTO", "TG-MIX-RIGID"})
        self.assertEqual(res["delivered_groups"], ["TG-MIX-AUTO"])
        self.assertEqual(res["pending_review_groups"], ["TG-MIX-RIGID"])
        self.assertEqual(res["failed_groups"], [])
        self.assertEqual(res["errors"], [])
        self.assertTrue(res["delivered"])
        self.assertTrue(res["paused_for_human"])

        snap = res["snapshot"]
        self.assertEqual(snap["groups"]["TG-MIX-AUTO"]["delivery"]["status"], "MILESTONE_ACTIVE")
        self.assertIsNone(snap["groups"]["TG-MIX-RIGID"].get("delivery"))
        self.assertEqual(snap["groups"]["TG-MIX-RIGID"]["items"]["NAR-002"]["state"], "PENDING_GOD")

    def test_discipline_diverse_selection_uses_items_then_fallback(self):
        # Simulate live snap where plan entry has empty disciplines list.
        disc = _infer_group_discipline(
            {"items": {"ART-01": {"discipline": "art"}, "SYS-LND-ART-01": {"discipline": "system"}}},
            {"disciplines": [], "task_ids": ["ART-01"]},
        )
        self.assertEqual(disc, "art")

        cands = [
            {"group_id": "G-SYS-1", "discipline": "system"},
            {"group_id": "G-SYS-2", "discipline": "system"},
            {"group_id": "G-NAR-1", "discipline": "narrative"},
            {"group_id": "G-ART-1", "discipline": "art"},
            {"group_id": "G-AUD-1", "discipline": "audio"},
        ]
        chosen = _select_discipline_diverse_groups(cands, 4)
        self.assertEqual(
            [c["group_id"] for c in chosen],
            ["G-SYS-1", "G-NAR-1", "G-ART-1", "G-AUD-1"],
        )

    def test_autorun_jobs_parallel_distinct_groups_and_conflicts(self):
        jobs = AutorunJobs()
        gate = threading.Event()
        started = threading.Barrier(2, timeout=5.0)

        def hold_run(project_id, group_id=None):
            started.wait()
            gate.wait(timeout=5.0)
            return {"group_id": group_id, "delivered": True, "steps": [{"action": "ok"}], "errors": []}

        # Two distinct group jobs on same project can run concurrently.
        s1, t1 = jobs.submit(hold_run, "p1", group_id="G1", _job_kind="group", _job_group_id="G1")
        s2, t2 = jobs.submit(hold_run, "p1", group_id="G2", _job_kind="group", _job_group_id="G2")
        self.assertEqual((s1, s2), (202, 202))

        # Duplicate same group returns 409.
        s_dup, r_dup = jobs.submit(hold_run, "p1", group_id="G1", _job_kind="group", _job_group_id="G1")
        self.assertEqual(s_dup, 409)
        self.assertEqual(r_dup["error_code"], "ERR_AUTORUN_BUSY")

        # Project-exclusive wave/chain returns 409 while group jobs are active.
        s_wave, r_wave = jobs.submit(hold_run, "p1", _job_kind="wave")
        self.assertEqual(s_wave, 409)
        self.assertEqual(r_wave["error_code"], "ERR_AUTORUN_BUSY")

        s_chain, r_chain = jobs.submit(hold_run, "p1", _job_kind="chain")
        self.assertEqual(s_chain, 409)
        self.assertEqual(r_chain["error_code"], "ERR_AUTORUN_BUSY")

        gate.set()
        for _ in range(100):
            j1 = jobs.get("p1", t1["job_id"])
            j2 = jobs.get("p1", t2["job_id"])
            if j1["status"] == "succeeded" and j2["status"] == "succeeded":
                break
            time.sleep(0.02)
        self.assertEqual(jobs.get("p1", t1["job_id"])["status"], "succeeded")
        self.assertEqual(jobs.get("p1", t2["job_id"])["status"], "succeeded")

        # Wave job with only pending_review_groups and no errors still counts as succeeded.
        s_pw, t_pw = jobs.submit(
            lambda _p: {
                "wave_groups": ["G-RIGID"],
                "delivered_groups": [],
                "pending_review_groups": ["G-RIGID"],
                "failed_groups": [],
                "steps": [{"action": "claim"}],
                "errors": [],
                "delivered": False,
                "paused_for_human": True,
            },
            "p1",
            _job_kind="wave",
        )
        self.assertEqual(s_pw, 202)
        for _ in range(100):
            jpw = jobs.get("p1", t_pw["job_id"])
            if jpw["status"] not in ("queued", "running"):
                break
            time.sleep(0.02)
        self.assertEqual(jobs.get("p1", t_pw["job_id"])["status"], "succeeded")

    def test_http_autorun_wave_and_live_status_runnable_groups(self):
        rt = self._new_runtime(MIXED_RIGID_AUTO_GROUPS)
        srv = ExecutionHTTPServer(("127.0.0.1", 0), rt, ROOT / "frontend")
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        port = srv.server_address[1]
        base = f"http://127.0.0.1:{port}"

        # Before wave, /live-status exposes both runnable groups.
        with urlopen(f"{base}/api/projects/{PROJECT}/live-status", timeout=30) as resp:
            ls = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(resp.status, 200)
        self.assertEqual(
            {g["group_id"] for g in ls.get("runnable_groups", [])},
            {"TG-MIX-AUTO", "TG-MIX-RIGID"},
        )

        # POST /autorun_wave returns 202 and completes with mixed outcomes.
        req = Request(
            f"{base}/api/projects/{PROJECT}/execution/autorun_wave",
            data=json.dumps({"max_parallel_groups": 4, "approve_pending": False}).encode("utf-8"),
            headers={"Content-Type": "application/json", "Origin": base},
            method="POST",
        )
        with urlopen(req, timeout=30) as resp:
            self.assertEqual(resp.status, 202)
            ticket = json.loads(resp.read().decode("utf-8"))

        # Check conflict while wave is running (best effort) isn't flaky; just poll to completion.
        job_url = f"{base}/api/projects/{PROJECT}/execution/jobs/{ticket['job_id']}"
        job = None
        for _ in range(600):
            with urlopen(job_url, timeout=30) as jresp:
                job = json.loads(jresp.read().decode("utf-8"))
            if job.get("status") not in ("queued", "running"):
                break
            time.sleep(0.05)
        self.assertIsNotNone(job)
        self.assertEqual(job["status"], "succeeded", job)
        res = job["result"]
        self.assertEqual(res["delivered_groups"], ["TG-MIX-AUTO"])
        self.assertEqual(res["pending_review_groups"], ["TG-MIX-RIGID"])
        self.assertEqual(res["failed_groups"], [])
        self.assertEqual(res["errors"], [])

        # Also verify malformed HTTP 409 check on a held AutorunJobs directly via server.autorun_jobs.
        gate = threading.Event()
        srv.autorun_jobs.submit(
            lambda _p: (gate.wait(timeout=3.0), {"wave_groups": ["X"], "delivered_groups": ["X"], "steps": [1], "errors": []})[1],
            PROJECT,
            _job_kind="wave",
        )
        try:
            req_busy = Request(
                f"{base}/api/projects/{PROJECT}/execution/autorun_wave",
                data=json.dumps({"max_parallel_groups": 2}).encode("utf-8"),
                headers={"Content-Type": "application/json", "Origin": base},
                method="POST",
            )
            with self.assertRaises(HTTPError) as ctx:
                urlopen(req_busy, timeout=10)
            self.assertEqual(ctx.exception.code, 409)
        finally:
            gate.set()


if __name__ == "__main__":
    unittest.main()
