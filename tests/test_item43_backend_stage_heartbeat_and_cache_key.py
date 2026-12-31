"""Item 43 Track 2 (backend) regression tests.

Covers:
a) ``_snapshot_cache_key`` invalidates immediately on ``autorun_jobs`` and
   ``_active_autorun_rev`` changes (never returns a stale ``busy=False``).
b) ``/live-status`` exposes a monotonic ``state_clock``, ``active_autorun_rev``
   and per-run stage fields (``stage`` / ``stage_label`` / ``current_group_id``
   / ``current_task_id`` / ``current_task_title`` / ``active_group_ids`` /
   ``stage_started_at`` / ``elapsed_sec``); ``autorun_group`` reports
   ``waiting_lock`` before acquiring the group lock and ``autorun_wave``
   publishes ``active_group_ids``.
c) ``submit`` / ``receive`` stage callbacks refresh the active run stage with
   zero LLM calls and without breaking ``run_qa_final`` progress callbacks.
d) ``studio/server.py`` ``_collect_l3_live_summaries`` falls back to the last
   successful summary with ``stale=True`` on a transient timeout (never resets
   busy / merged / executing to zero) and drops entries for deleted projects.
"""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from execution_plane import StandaloneExecutionRuntime
from execution_plane._merger_qa_final import _QA_FINAL_PROGRESS_CB
from execution_plane._service_produce import (
    reset_execution_stage_progress_callback,
    set_execution_stage_progress_callback,
)
from execution_plane.ai import Calls
from execution_plane.server import ExecutionRequestHandler
from se_contracts.integration import QaFinalReport
from se_contracts.schemas import TaskStatus
from studio.server import StudioRequestHandler

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"
SPEC = "v1.0.0"

MULTI_GROUP_TEMPLATE = """schema_version: execution-template/v2
project_id: xiyou-nverguo
spec_versions: [v1.0.0]
groups:
  - group_id: TG-LS-A
    checkpoint: TG-LS-A-M1
    items:
      - {task_id: SYS-001, rigidity: AUTO}
  - group_id: TG-LS-B
    checkpoint: TG-LS-B-M1
    items:
      - {task_id: SYS-002, rigidity: RIGID}
  - group_id: TG-LS-C
    checkpoint: TG-LS-C-M1
    items:
      - {task_id: NAR-002, rigidity: AUTO, landing: none}
"""


def _capture_live_status(rt, project_id: str) -> dict:
    captured: dict = {}

    class _Handler:
        server = type("Srv", (), {"runtime": rt})()

        def _send_json(self, code: int, data: dict) -> None:
            captured["code"] = code
            captured["data"] = data

        def _send_error_json(self, code: int, err_code: str, msg: str, details=None) -> None:
            raise AssertionError(f"unexpected error {code} {err_code}: {msg}")

    ExecutionRequestHandler._live_status(_Handler(), project_id)
    assert captured.get("code") == 200
    return captured["data"]


def _wait_job_terminal(rt, pid: str, job_id: str, timeout: float = 10.0) -> dict:
    deadline = time.time() + timeout
    job = None
    while time.time() < deadline:
        job = rt.autorun_jobs.get(pid, job_id)
        if job and job.get("status") not in ("queued", "running"):
            return job
        time.sleep(0.02)
    return job or {}


class _RuntimeMixin:
    def _new_runtime(self, template_text: str | None = None):
        tmp = tempfile.TemporaryDirectory(prefix="item43-backend-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        cfg = {
            "state_root": str(root / "state"),
            "test_mode": {"all_workers_mock": True},
            "integration_owner": "execution",
            "execution_reconcile_interval_seconds": 0,
            "autorun_max_item_retries": 2,
        }
        if template_text is not None:
            tpl = root / "template.yaml"
            tpl.write_text(template_text, encoding="utf-8")
            cfg["execution_templates"] = [str(tpl)]
        rt = StandaloneExecutionRuntime(cfg, base_dir=ROOT, force_mock=True)
        self.addCleanup(rt.close)
        sess = rt.load_handoff(FIXTURE, _persist=False)
        if template_text is not None and "TECH-001" in sess.tasks:
            # Match the scaffold-based templates used by live-status tests:
            # TECH-001 is already approved so other groups may be dispatched.
            sess.tasks["TECH-001"].state = TaskStatus.SUCCEEDED
            sess.tasks["TECH-001"].last_commit = "a" * 40
        self.pid = sess.project_id
        return rt

    @staticmethod
    def _dispatch_first_group(rt, pid: str) -> str:
        snap = rt.get_snapshot(pid)
        gid = next(g["group_id"] for g in snap["plan"]["groups"] if g["can_dispatch"])
        rt.apply_command(
            pid,
            "dispatch",
            {
                "spec_version": snap["spec_version"],
                "group_id": gid,
                "plan_revision": snap["plan"]["revision_seq"],
                "command_id": f"dispatch-{uuid4().hex}",
            },
            allow_live=False,
        )
        return gid


class TestItem43BackendStageAndCacheKey(unittest.TestCase, _RuntimeMixin):
    def test_a_snapshot_cache_key_tracks_autorun_jobs_and_rev_without_stale_busy(self) -> None:
        rt = self._new_runtime()
        pid = self.pid
        session = rt._sessions[pid]
        key0 = rt._snapshot_cache_key(pid, session)

        # Warm the full_json cache while idle.
        idle = json.loads(rt.get_snapshot_json(pid).decode("utf-8"))
        self.assertFalse(idle["busy"])

        # _active_autorun_rev changes on enter/update/exit and immediately
        # changes the cache key (within the 1.5s TTL).
        token = rt._autorun_enter(pid, group_id="TG-IT43", label="正在执行 TG-IT43")
        key_enter = rt._snapshot_cache_key(pid, session)
        self.assertNotEqual(key0, key_enter)
        busy_snap = json.loads(rt.get_snapshot_json(pid).decode("utf-8"))
        self.assertTrue(busy_snap["busy"], busy_snap)

        rt._autorun_update(
            pid,
            token,
            stage="producing_ai",
            stage_label="正在调用模型生成产物 · test-model",
        )
        key_update = rt._snapshot_cache_key(pid, session)
        self.assertNotEqual(key_enter, key_update)
        staged_snap = json.loads(rt.get_snapshot_json(pid).decode("utf-8"))
        staged_ar = next(a for a in staged_snap["active_autoruns"] if a.get("token") == token)
        self.assertEqual(staged_ar["stage"], "producing_ai")

        rt._autorun_exit(pid, token)
        key_exit = rt._snapshot_cache_key(pid, session)
        self.assertNotEqual(key_update, key_exit)
        idle_after = json.loads(rt.get_snapshot_json(pid).decode("utf-8"))
        self.assertFalse(idle_after["busy"], idle_after)

        # autorun_jobs active lifecycle is part of the cache key: submitting a
        # job must not hit the cached busy=False full_json.
        entered = threading.Event()
        release = threading.Event()

        def _blocking(_project_id: str) -> dict:
            entered.set()
            release.wait(timeout=5.0)
            return {
                "project_id": _project_id,
                "wave_groups": [],
                "delivered_groups": [],
                "pending_review_groups": [],
                "failed_groups": [],
                "steps": [{"action": "stub"}],
                "errors": [],
                "delivered": True,
                "paused_for_human": False,
                "stop_category": "delivered",
                "stopped_reason": None,
            }

        code, ticket = rt.autorun_jobs.submit(_blocking, pid, _job_kind="wave")
        self.assertEqual(code, 202, ticket)
        busy_after_submit = json.loads(rt.get_snapshot_json(pid).decode("utf-8"))
        self.assertTrue(
            busy_after_submit["busy"],
            f"snapshot cache returned stale busy=False after autorun job submit: {busy_after_submit}",
        )
        key_job = rt._snapshot_cache_key(pid, session)
        self.assertNotEqual(key_exit, key_job)

        self.assertTrue(entered.wait(timeout=5.0))
        release.set()
        job = _wait_job_terminal(rt, pid, ticket["job_id"])
        self.assertEqual(job.get("status"), "succeeded", job)
        idle_after_job = json.loads(rt.get_snapshot_json(pid).decode("utf-8"))
        self.assertFalse(idle_after_job["busy"], idle_after_job)
        self.assertEqual(idle_after_job["active_autoruns"], [])

    def test_b_live_status_monotonic_clock_rev_and_stage_fields(self) -> None:
        rt = self._new_runtime()
        pid = self.pid

        live0 = _capture_live_status(rt, pid)
        self.assertIsInstance(live0.get("state_clock"), int)
        self.assertGreater(live0["state_clock"], 0)
        self.assertIsInstance(live0.get("active_autorun_rev"), int)
        clock0 = live0["state_clock"]
        rev0 = live0["active_autorun_rev"]

        # No state change -> state_clock stays non-decreasing (stable), and
        # /live-status + get_snapshot expose the same monotonic fields.
        live1 = _capture_live_status(rt, pid)
        self.assertGreaterEqual(live1["state_clock"], clock0)
        self.assertGreaterEqual(live1["active_autorun_rev"], rev0)
        full0 = rt.get_snapshot(pid)
        self.assertIn("state_clock", full0)
        self.assertIn("active_autorun_rev", full0)
        self.assertGreaterEqual(full0["state_clock"], live1["state_clock"])
        self.assertGreaterEqual(full0["active_autorun_rev"], live1["active_autorun_rev"])

        token = rt._autorun_enter(
            pid,
            group_id="TG-IT43",
            label="正在执行 TG-IT43",
            kind="group",
            stage="waiting_lock",
            stage_label="排队等待组执行锁",
        )
        live_lock = _capture_live_status(rt, pid)
        self.assertGreater(live_lock["state_clock"], clock0)
        self.assertGreater(live_lock["active_autorun_rev"], rev0)
        ar = next(a for a in live_lock["active_autoruns"] if a.get("token") == token)
        for key in (
            "token",
            "kind",
            "group_id",
            "started_at",
            "stage",
            "stage_label",
            "current",
            "total",
            "elapsed_sec",
            "stage_started_at",
        ):
            self.assertIn(key, ar, f"active_autoruns entry missing {key}: {ar}")
        self.assertEqual(ar["kind"], "group")
        self.assertEqual(ar["group_id"], "TG-IT43")
        self.assertEqual(ar["stage"], "waiting_lock")
        self.assertEqual(ar["stage_label"], "排队等待组执行锁")
        self.assertIsInstance(ar["elapsed_sec"], (int, float))
        self.assertGreaterEqual(ar["elapsed_sec"], 0.0)
        self.assertIsInstance(ar["stage_started_at"], str)
        self.assertTrue(ar["stage_started_at"])

        rt._autorun_update(
            pid,
            token,
            stage="producing_ai",
            stage_label="正在调用模型生成产物 · test-model",
            current_group_id="TG-IT43",
            current_task_id="TECH-001",
            current_task_title="技术定型与共享契约骨架",
            active_group_ids=["TG-IT43", "TG-IT44"],
        )
        live_stage = _capture_live_status(rt, pid)
        ar2 = next(a for a in live_stage["active_autoruns"] if a.get("token") == token)
        self.assertEqual(ar2["stage"], "producing_ai")
        self.assertEqual(ar2["stage_label"], "正在调用模型生成产物 · test-model")
        self.assertEqual(ar2["current_group_id"], "TG-IT43")
        self.assertEqual(ar2["current_task_id"], "TECH-001")
        self.assertEqual(ar2["current_task_title"], "技术定型与共享契约骨架")
        self.assertEqual(ar2["active_group_ids"], ["TG-IT43", "TG-IT44"])
        self.assertTrue(ar2["stage_started_at"])
        self.assertGreaterEqual(live_stage["state_clock"], live_lock["state_clock"])
        self.assertGreater(live_stage["active_autorun_rev"], live_lock["active_autorun_rev"])

        rt._autorun_exit(pid, token)
        live_done = _capture_live_status(rt, pid)
        self.assertEqual(live_done["active_autoruns"], [])
        self.assertGreaterEqual(live_done["state_clock"], live_stage["state_clock"])
        self.assertGreater(live_done["active_autorun_rev"], live_stage["active_autorun_rev"])

    def test_b2_autorun_group_marks_waiting_lock_and_wave_publishes_active_group_ids(self) -> None:
        rt = self._new_runtime(MULTI_GROUP_TEMPLATE)
        pid = self.pid
        gid = "TG-LS-A"

        lock = rt._autorun_group_lock(pid, gid)
        lock.acquire()
        entered_impl = threading.Event()
        release_impl = threading.Event()
        observed: dict = {}

        def _fake_group_impl(project_id, *, group_id=None, **kwargs):
            observed["inside"] = next(
                (
                    a
                    for a in rt.active_autoruns_for(project_id)
                    if a.get("group_id") == group_id and a.get("kind") == "group"
                ),
                None,
            )
            entered_impl.set()
            release_impl.wait(timeout=5.0)
            return {
                "project_id": project_id,
                "group_id": group_id,
                "delivered": True,
                "steps": [],
                "errors": [],
                "stopped_reason": None,
            }

        with patch.object(rt, "_autorun_group_impl", side_effect=_fake_group_impl):
            result: dict = {}

            def _run_group() -> None:
                result["res"] = rt.autorun_group(pid, group_id=gid, approve_pending=True, allow_live=False)

            th = threading.Thread(target=_run_group, daemon=True)
            th.start()
            try:
                waiting_ar = None
                deadline = time.time() + 5.0
                while time.time() < deadline:
                    ar = next(
                        (a for a in rt.active_autoruns_for(pid) if a.get("group_id") == gid and a.get("kind") == "group"),
                        None,
                    )
                    if ar and ar.get("stage") == "waiting_lock":
                        waiting_ar = ar
                        break
                    time.sleep(0.01)
                self.assertIsNotNone(waiting_ar, "expected waiting_lock meta while group lock is held")
                self.assertEqual(waiting_ar["stage_label"], "排队等待组执行锁")
                self.assertFalse(entered_impl.is_set())
            finally:
                lock.release()
            self.assertTrue(entered_impl.wait(timeout=5.0))
            self.assertIsNotNone(observed.get("inside"), "active meta must be visible inside _autorun_group_impl")
            self.assertEqual(observed["inside"]["stage"], "running")
            self.assertEqual(observed["inside"]["stage_label"], "正在推进任务组")
            release_impl.set()
            th.join(timeout=5.0)
            self.assertTrue(result.get("res", {}).get("delivered"))
            self.assertFalse(rt.active_autoruns_for(pid))

        # autorun_wave publishes active_group_ids once selected_gids is chosen.
        for wave_gid in ("TG-LS-A", "TG-LS-B"):
            snap = rt.get_snapshot(pid)
            rt.apply_command(
                pid,
                "dispatch",
                {
                    "spec_version": snap["spec_version"],
                    "group_id": wave_gid,
                    "plan_revision": snap["plan"]["revision_seq"],
                    "command_id": f"wave-dispatch-{wave_gid}",
                },
                allow_live=False,
            )
        wave_entered = threading.Event()
        wave_release = threading.Event()

        def _fake_wave_group_impl(project_id, *, group_id=None, **kwargs):
            wave_entered.set()
            wave_release.wait(timeout=5.0)
            return {
                "project_id": project_id,
                "group_id": group_id,
                "delivered": True,
                "steps": [],
                "errors": [],
                "stopped_reason": None,
            }

        with patch.object(rt, "_autorun_group_impl", side_effect=_fake_wave_group_impl):
            wave_result: dict = {}

            def _run_wave() -> None:
                wave_result["res"] = rt.autorun_wave(
                    pid,
                    group_ids=["TG-LS-A", "TG-LS-B"],
                    max_parallel_groups=2,
                    allow_live=False,
                )

            wth = threading.Thread(target=_run_wave, daemon=True)
            wth.start()
            try:
                wave_ar = None
                deadline = time.time() + 5.0
                while time.time() < deadline:
                    wave_ar = next(
                        (
                            a
                            for a in rt.active_autoruns_for(pid)
                            if a.get("kind") == "wave" and a.get("active_group_ids")
                        ),
                        None,
                    )
                    if wave_ar and sorted(wave_ar["active_group_ids"]) == ["TG-LS-A", "TG-LS-B"]:
                        break
                    time.sleep(0.01)
                self.assertIsNotNone(wave_ar, "expected wave active_autoruns to include active_group_ids")
                self.assertEqual(sorted(wave_ar["active_group_ids"]), ["TG-LS-A", "TG-LS-B"])
            finally:
                wave_release.set()
            wth.join(timeout=5.0)
            self.assertTrue(wave_result.get("res", {}).get("delivered"))

    def test_c_submit_and_receive_stage_callbacks_and_qa_final_callback(self) -> None:
        # 1) Service-level: _produce emits claiming/producing_ai/l1_checking/reviewing_ai
        #    with current group/task metadata and zero LLM calls (mock producer/reviewer).
        rt = self._new_runtime()
        pid = self.pid
        gid = self._dispatch_first_group(rt, pid)
        with rt._lock:
            session, bundle = rt._require_project(pid)
        key = (pid, SPEC)
        with closing(rt.service._connect()) as db:
            plan = rt.service._load(db, key)
            budget = rt.service._capacity(db, session, plan)["budget"]
        group = plan["dispatched"][gid]
        item = next(iter(group["items"].values()))
        produced_events: list[dict] = []
        cb_token = set_execution_stage_progress_callback(produced_events.append)
        try:
            artifact = rt.service._produce(
                session,
                bundle,
                group,
                item,
                budget,
                agent=SimpleNamespace(id="mock-agent", adapter="mock", model="mock-model", provider="mock"),
                reviewer=SimpleNamespace(id="rev", adapter="mock", model="mock-reviewer", provider="mock"),
                calls=Calls(rt.service.guard),
            )
        finally:
            reset_execution_stage_progress_callback(cb_token)
        self.assertTrue(artifact.get("checks"))
        stages = [e.get("stage") for e in produced_events]
        for expected_stage in ("claiming", "producing_ai", "l1_checking", "reviewing_ai"):
            self.assertIn(expected_stage, stages, stages)
        self.assertLess(stages.index("claiming"), stages.index("producing_ai"))
        self.assertLess(stages.index("producing_ai"), stages.index("l1_checking"))
        self.assertLess(stages.index("l1_checking"), stages.index("reviewing_ai"))
        by_stage = {e["stage"]: e for e in produced_events}
        for stage_name in ("claiming", "producing_ai", "l1_checking", "reviewing_ai"):
            ev = by_stage[stage_name]
            self.assertEqual(ev.get("current_group_id"), gid)
            self.assertEqual(ev.get("current_task_id"), item["task_id"])
            self.assertTrue(ev.get("current_task_title"))
        self.assertIn("mock-reviewer", by_stage["reviewing_ai"]["stage_label"])

        # 2) End-to-end submit + receive: server maps stage callbacks into the
        #    active run meta (stage / stage_label / current_group_id / task /
        #    stage_started_at), with no extra LLM calls.
        rt2 = self._new_runtime()
        pid2 = self.pid
        gid2 = self._dispatch_first_group(rt2, pid2)
        recorded: list[dict] = []
        orig_update = rt2._autorun_update

        def _recording_update(project_id, token, **fields):
            orig_update(project_id, token, **fields)
            stage_name = str(fields.get("stage") or "")
            if stage_name:
                snapshot = rt2.active_autoruns_for(project_id)
                current = next((a for a in snapshot if a.get("token") == token), None)
                recorded.append({"fields": dict(fields), "ar": dict(current or {})})

        with patch.object(rt2, "_autorun_update", side_effect=_recording_update):
            res = rt2.autorun_group(pid2, group_id=gid2, approve_pending=True, allow_live=False)
        self.assertIn("receive", [s.get("action") for s in res.get("steps") or []], res)
        self.assertFalse(res.get("errors"), res)
        recorded_stages = [entry["fields"].get("stage") for entry in recorded]
        for expected_stage in ("claiming", "producing_ai", "l1_checking", "total_merging"):
            self.assertIn(expected_stage, recorded_stages, recorded_stages)
        for entry in recorded:
            stage_name = entry["fields"].get("stage")
            ar = entry["ar"]
            if stage_name in ("claiming", "producing_ai", "l1_checking"):
                self.assertEqual(ar.get("current_group_id"), gid2, ar)
                self.assertTrue(ar.get("current_task_id"), ar)
                self.assertTrue(ar.get("current_task_title"), ar)
                self.assertTrue(ar.get("stage_label"), ar)
                self.assertTrue(ar.get("stage_started_at"), ar)
        merge_entry = next(e for e in recorded if e["fields"].get("stage") == "total_merging")
        self.assertEqual(merge_entry["ar"].get("current_group_id"), gid2)
        self.assertEqual(
            merge_entry["ar"].get("stage_label"),
            "正在合入总工程并运行构建冒烟/接缝/L2 验收",
        )
        self.assertFalse(rt2.active_autoruns_for(pid2))

        # 3) run_qa_final progress callbacks remain intact (stage/stage_label/
        #    current/total updated from qa_final progress, not clobbered by the
        #    generic stage callback).
        rt3 = self._new_runtime()
        pid3 = self.pid
        merger = rt3.service._get_total_merger(required=True)
        observed_qa: dict = {}

        def _slow_qa_final(project_id, spec_version, **kwargs):
            cb = kwargs.get("progress_cb") or _QA_FINAL_PROGRESS_CB.get()
            self.assertTrue(callable(cb), "qa_final progress callback must still be bound")
            if callable(cb):
                cb(
                    {
                        "stage": "real_entry",
                        "status": "running",
                        "label": "正在运行真实引擎入口试玩验收",
                        "current": 1,
                        "total": 2,
                    }
                )
            observed_qa["ars"] = rt3.active_autoruns_for(project_id)
            return QaFinalReport(
                project_id=pid3,
                spec_version=SPEC,
                head_commit="a" * 40,
                head_tree="b" * 40,
                passed=True,
                release_eligible=True,
                blocking_reasons=[],
                release_blockers=[],
                verification_mode="real",
                verified_at="2026-12-30T12:00:00Z",
            )

        with patch.object(merger, "run_qa_final", side_effect=_slow_qa_final):
            qa_res = rt3.apply_command(
                pid3,
                "run_qa_final",
                {"spec_version": SPEC, "command_id": f"qa-{uuid4().hex}"},
                allow_live=False,
            )
        self.assertEqual((qa_res.get("integration_action") or {}).get("status"), "PASSED")
        qa_ar = next(
            (a for a in observed_qa.get("ars", []) if a.get("action") == "run_qa_final"),
            None,
        )
        self.assertIsNotNone(qa_ar, observed_qa)
        self.assertEqual(qa_ar["stage"], "real_entry")
        self.assertEqual(qa_ar["stage_label"], "正在运行真实引擎入口试玩验收")
        self.assertEqual(qa_ar["current"], 1)
        self.assertEqual(qa_ar["total"], 2)
        self.assertIn("正在运行终检", qa_ar["label"])
        self.assertFalse(rt3.active_autoruns_for(pid3))


class TestItem43StudioL3SummaryCache(unittest.TestCase):
    LIVE_PAYLOAD = {
        "project_id": "p-ok",
        "project_name": "项目OK",
        "spec_version": "v1.0.0",
        "total_groups": 4,
        "merged_groups": 2,
        "total_tasks": 8,
        "approved_tasks": 5,
        "pending_reviews": [{"task_id": "T1"}],
        "executing": [{"task_id": "T2"}],
        "busy": True,
        "integration": {"state": "COLLECTING"},
    }

    def _make_handler(self, execution_url: str = "http://127.0.0.1:9"):
        handler = object.__new__(StudioRequestHandler)
        handler.server = SimpleNamespace(
            execution_runtime=None,
            execution_url=execution_url,
            _l3_live_summary_cache={},
            _l3_live_summary_cache_lock=threading.Lock(),
        )
        return handler

    def test_d_transient_timeout_falls_back_to_last_summary_and_deleted_project_is_pruned(self) -> None:
        handler = self._make_handler()
        srv = handler.server

        with patch("studio.server._fetch_l3_json", return_value=dict(self.LIVE_PAYLOAD)) as fetch:
            fresh = handler._collect_l3_live_summaries(["p-ok"], l3_connected=True)
        self.assertEqual(fetch.call_args.kwargs.get("timeout") or fetch.call_args[1].get("timeout"), 3.5)
        self.assertIn("p-ok", fresh)
        self.assertFalse(fresh["p-ok"]["stale"])
        self.assertTrue(fresh["p-ok"]["busy"])
        self.assertEqual(fresh["p-ok"]["merged_groups"], 2)
        self.assertEqual(fresh["p-ok"]["executing_count"], 1)
        self.assertIn("p-ok", srv._l3_live_summary_cache)

        # Transient timeout: fall back to last successful summary, marked stale,
        # never resetting busy / merged / executing to zero.
        with patch("studio.server._fetch_l3_json", side_effect=TimeoutError("timed out")):
            stale = handler._collect_l3_live_summaries(["p-ok"], l3_connected=True)
        self.assertIn("p-ok", stale)
        row = stale["p-ok"]
        self.assertTrue(row["stale"])
        self.assertTrue(row["busy"])
        self.assertEqual(row["merged_groups"], 2)
        self.assertEqual(row["executing_count"], 1)
        self.assertEqual(row["total_groups"], 4)
        self.assertEqual(row["approved_tasks"], 5)

        # A 404 (project deleted on L3) drops the cached entry instead of
        # leaving a zombie stale summary behind.
        with patch("studio.server._fetch_l3_json", side_effect=RuntimeError("HTTP 404")):
            deleted = handler._collect_l3_live_summaries(["p-ok"], l3_connected=True)
        self.assertNotIn("p-ok", deleted)
        self.assertNotIn("p-ok", srv._l3_live_summary_cache)

        # Project list no longer containing a cached pid also prunes it.
        with patch("studio.server._fetch_l3_json", return_value=dict(self.LIVE_PAYLOAD)):
            handler._collect_l3_live_summaries(["p-ok"], l3_connected=True)
        self.assertIn("p-ok", srv._l3_live_summary_cache)
        with patch(
            "studio.server._fetch_l3_json",
            side_effect=RuntimeError("HTTP 404"),
        ):
            handler._collect_l3_live_summaries(["p-other"], l3_connected=True)
        self.assertNotIn("p-ok", srv._l3_live_summary_cache)

        # Empty project list (all deleted) clears the cache.
        with patch("studio.server._fetch_l3_json", return_value=dict(self.LIVE_PAYLOAD)):
            handler._collect_l3_live_summaries(["p-ok"], l3_connected=True)
        self.assertIn("p-ok", srv._l3_live_summary_cache)
        empty = handler._collect_l3_live_summaries([], l3_connected=True)
        self.assertEqual(empty, {})
        self.assertEqual(srv._l3_live_summary_cache, {})


if __name__ == "__main__":
    unittest.main()
