"""Regression tests for Item 27 Track 3:
- QA-FINAL real-time stage progress callbacks (_merger_qa_final.py)
- live-status.busy & active_autoruns & qa_final_stage execution_events visibility (execution_plane/server.py)
- Backward-compatible async {"async": true} HTTP 202 + polling + concurrency dedup
- Studio proxy long-timeout suffixes and HTTP 202 / GET job passthrough (studio/server.py)
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from execution_plane._merger_qa_final import (
    _QA_FINAL_PROGRESS_CB,
    _TotalMergerQaFinalMixin,
    reset_qa_final_progress_callback,
    set_qa_final_progress_callback,
)
from execution_plane.server import ExecutionHTTPServer, StandaloneExecutionRuntime
from se_contracts.integration import (
    ERR_TOTAL_NOT_COMPLETE,
    IntegrationError,
    QaFinalReport,
)
from studio.server import (
    StudioHTTPServer,
    _EXECUTION_LONG_ACTION_SUFFIXES,
    _EXECUTION_LONG_PROXY_TIMEOUT_SEC,
    _resolve_execution_proxy_timeout,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE = REPO_ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"
SPEC = "v1.0.0"


def _http_json(method: str, url: str, body: dict | None = None, timeout: float = 15.0) -> tuple[int, dict]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except Exception:
            payload = {"raw": raw}
        return exc.code, payload


def _make_fake_qa_report(*, passed: bool = True) -> QaFinalReport:
    return QaFinalReport(
        project_id=PROJECT,
        spec_version=SPEC,
        head_commit="a" * 40,
        head_tree="b" * 40,
        passed=passed,
        release_eligible=passed,
        blocking_reasons=[] if passed else ["l2_qa_not_passed"],
        release_blockers=[] if passed else ["l2_qa_not_passed"],
        verification_mode="real",
        verified_at="2026-12-30T12:00:00Z",
    )


class TestQaFinalAsyncAndBusyVisibility(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory(prefix="qa-final-async-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.rt = StandaloneExecutionRuntime(
            {
                "state_root": str(self.root / "exec_state"),
                "integration_owner": "execution",
                "execution_reconcile_interval_seconds": 0,
            },
            base_dir=REPO_ROOT,
            force_mock=True,
        )
        self.addCleanup(self.rt.close)
        self.rt.load_handoff(FIXTURE, engine_plugin_id="html5-web")
        self.srv = ExecutionHTTPServer(("127.0.0.1", 0), self.rt, REPO_ROOT / "frontend")
        self.port = self.srv.server_port
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self._thread.start()
        self.addCleanup(self._stop_server)

    def _stop_server(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self._thread.join(timeout=5)

    def _read_stage_events(self) -> list[dict]:
        db_path = self.root / "exec_state" / "execution.sqlite3"
        conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        try:
            rows = conn.execute(
                "SELECT event FROM execution_events WHERE project_id=? ORDER BY seq ASC",
                (PROJECT,),
            ).fetchall()
        finally:
            conn.close()
        out = []
        for (raw,) in rows:
            ev = json.loads(raw)
            if ev.get("event_type") == "qa_final_stage":
                out.append(ev)
        return out

    def test_01_sync_slow_qa_final_reports_busy_stage_and_events_then_clears(self) -> None:
        entered = threading.Event()
        release = threading.Event()
        merger = self.rt.service._get_total_merger(required=True)

        def slow_run_qa_final(project_id, spec_version, **kwargs):
            cb = kwargs.get("progress_cb") or _QA_FINAL_PROGRESS_CB.get()
            if callable(cb):
                cb({
                    "stage": "backfill",
                    "status": "running",
                    "current": 1,
                    "total": 2,
                    "group_id": "TG-BOOTSTRAP-TECH",
                    "label": "正在复验回填历史合流包 (1/2: TG-BOOTSTRAP-TECH)",
                })
                cb({
                    "stage": "real_entry",
                    "status": "running",
                    "label": "正在运行真实引擎入口试玩验收",
                })
            entered.set()
            release.wait(timeout=5.0)
            if callable(cb):
                cb({
                    "stage": "l2_qa",
                    "status": "running",
                    "label": "正在运行独立总 QA 模型终审（预计 1~3 分钟）",
                })
            time.sleep(0.05)
            return _make_fake_qa_report(passed=True)

        sync_result: dict = {}

        def _invoke_sync() -> None:
            st, body = _http_json(
                "POST",
                f"{self.base_url}/api/projects/{PROJECT}/execution/run_qa_final",
                {"spec_version": SPEC, "command_id": f"sync-{uuid4().hex}"},
            )
            sync_result["status"] = st
            sync_result["body"] = body

        with patch.object(merger, "run_qa_final", side_effect=slow_run_qa_final):
            t = threading.Thread(target=_invoke_sync, daemon=True)
            t.start()
            self.assertTrue(entered.wait(timeout=5.0), "slow_run_qa_final did not start in time")

            st_live, live = _http_json("GET", f"{self.base_url}/api/projects/{PROJECT}/live-status")
            self.assertEqual(st_live, 200)
            self.assertTrue(live["busy"], f"Expected busy=True while QA-FINAL running: {live}")
            ars = live.get("active_autoruns") or []
            self.assertTrue(ars, "Expected non-empty active_autoruns during QA-FINAL")
            self.assertTrue(
                any("正在运行终检" in str(a.get("label") or "") for a in ars),
                f"Expected label containing 正在运行终检: {ars}",
            )
            self.assertTrue(
                any(a.get("stage_label") == "正在运行真实引擎入口试玩验收" for a in ars),
                f"Expected live stage_label in active_autoruns: {ars}",
            )
            # execution_events must already contain qa_final_stage BEFORE run_qa_final completes
            stage_events = self._read_stage_events()
            self.assertGreaterEqual(len(stage_events), 2)
            self.assertEqual(stage_events[0]["payload"]["stage"], "backfill")
            self.assertEqual(stage_events[1]["payload"]["stage"], "real_entry")

            release.set()
            t.join(timeout=10.0)

        self.assertEqual(sync_result.get("status"), 200, sync_result)
        self.assertEqual(
            (sync_result["body"].get("integration_action") or {}).get("status"),
            "PASSED",
        )
        all_stage_events = self._read_stage_events()
        self.assertIn("l2_qa", [e["payload"]["stage"] for e in all_stage_events])

        st_after, live_after = _http_json("GET", f"{self.base_url}/api/projects/{PROJECT}/live-status")
        self.assertEqual(st_after, 200)
        self.assertFalse(live_after["busy"], f"Expected busy=False after completion: {live_after}")
        self.assertEqual(live_after.get("active_autoruns"), [])

    def test_02_exception_during_qa_final_always_releases_busy_flag(self) -> None:
        merger = self.rt.service._get_total_merger(required=True)

        for exc_obj, expected_http in (
            (
                IntegrationError(
                    ERR_TOTAL_NOT_COMPLETE,
                    "QA-FINAL 前置不满足",
                    {"blockers": {"RELEASE_CONTRACT_REQUIRED": []}},
                ),
                409,
            ),
            (RuntimeError("unexpected qa crash"), 500),
        ):
            with self.subTest(exc=type(exc_obj).__name__):
                with patch.object(merger, "run_qa_final", side_effect=exc_obj):
                    st, _ = _http_json(
                        "POST",
                        f"{self.base_url}/api/projects/{PROJECT}/execution/run_qa_final",
                        {"spec_version": SPEC, "command_id": f"err-{uuid4().hex}"},
                    )
                self.assertEqual(st, expected_http)
                st_live, live = _http_json("GET", f"{self.base_url}/api/projects/{PROJECT}/live-status")
                self.assertEqual(st_live, 200)
                self.assertFalse(live["busy"], f"busy leaked True after {type(exc_obj).__name__}: {live}")
                self.assertEqual(live.get("active_autoruns"), [])

    def test_03_async_run_qa_final_returns_202_and_polls_progress_to_result(self) -> None:
        entered = threading.Event()
        release = threading.Event()
        merger = self.rt.service._get_total_merger(required=True)

        def slow_run_qa_final(project_id, spec_version, **kwargs):
            cb = kwargs.get("progress_cb") or _QA_FINAL_PROGRESS_CB.get()
            if callable(cb):
                cb({
                    "stage": "build_smoke",
                    "status": "running",
                    "label": "正在运行总工程构建与冒烟检查",
                })
            entered.set()
            release.wait(timeout=5.0)
            if callable(cb):
                cb({
                    "stage": "finalizing",
                    "status": "running",
                    "label": "正在汇总终检报告与发布门结论",
                })
            return _make_fake_qa_report(passed=True)

        with patch.object(merger, "run_qa_final", side_effect=slow_run_qa_final):
            st, ticket = _http_json(
                "POST",
                f"{self.base_url}/api/projects/{PROJECT}/execution/run_qa_final",
                {"spec_version": SPEC, "async": True, "command_id": f"async-{uuid4().hex}"},
            )
            self.assertEqual(st, 202, ticket)
            self.assertTrue(ticket["ok"])
            self.assertTrue(ticket["accepted"])
            self.assertEqual(ticket["action"], "run_qa_final")
            self.assertEqual(ticket["project_id"], PROJECT)
            self.assertTrue(ticket["job_id"])
            self.assertTrue(ticket["job_url"].endswith(f"/execution/jobs/{ticket['job_id']}"))

            self.assertTrue(entered.wait(timeout=5.0))
            st_job, job_running = _http_json("GET", f"{self.base_url}{ticket['job_url']}")
            self.assertEqual(st_job, 200, job_running)
            self.assertEqual(job_running["status"], "running")
            self.assertEqual(job_running["stage"], "build_smoke")
            self.assertEqual(job_running["stage_label"], "正在运行总工程构建与冒烟检查")
            self.assertNotIn("started_monotonic", job_running)

            release.set()
            deadline = time.time() + 10.0
            final_job = job_running
            while time.time() < deadline and final_job.get("status") in ("queued", "running"):
                time.sleep(0.05)
                _, final_job = _http_json("GET", f"{self.base_url}{ticket['job_url']}")

        self.assertEqual(final_job["status"], "succeeded", final_job)
        self.assertTrue(final_job["qa_passed"])
        self.assertEqual(final_job["http_status"], 200)
        self.assertIsNone(final_job["error"])
        self.assertEqual(
            (final_job["result"].get("integration_action") or {}).get("status"),
            "PASSED",
        )
        _, live_after = _http_json("GET", f"{self.base_url}/api/projects/{PROJECT}/live-status")
        self.assertFalse(live_after["busy"])

    def test_04_async_concurrent_duplicate_click_dedups_and_runs_once(self) -> None:
        entered = threading.Event()
        release = threading.Event()
        call_count = 0
        merger = self.rt.service._get_total_merger(required=True)

        def slow_run_qa_final(project_id, spec_version, **kwargs):
            nonlocal call_count
            call_count += 1
            entered.set()
            release.wait(timeout=5.0)
            return _make_fake_qa_report(passed=False)

        with patch.object(merger, "run_qa_final", side_effect=slow_run_qa_final):
            st1, t1 = _http_json(
                "POST",
                f"{self.base_url}/api/projects/{PROJECT}/execution/run_qa_final",
                {"spec_version": SPEC, "async": True, "command_id": f"dedup1-{uuid4().hex}"},
            )
            self.assertEqual(st1, 202, t1)
            self.assertTrue(entered.wait(timeout=5.0))

            st2, t2 = _http_json(
                "POST",
                f"{self.base_url}/api/projects/{PROJECT}/execution/run_qa_final",
                {"spec_version": SPEC, "async": True, "command_id": f"dedup2-{uuid4().hex}"},
            )
            self.assertEqual(st2, 202, t2)
            self.assertTrue(t2.get("deduped"), t2)
            self.assertEqual(t2["job_id"], t1["job_id"])
            self.assertEqual(t2["job_url"], t1["job_url"])

            release.set()
            deadline = time.time() + 10.0
            final_job = {}
            while time.time() < deadline:
                _, final_job = _http_json("GET", f"{self.base_url}{t1['job_url']}")
                if final_job.get("status") not in ("queued", "running"):
                    break
                time.sleep(0.05)

        self.assertEqual(call_count, 1, "Concurrent async run_qa_final must execute underlying QA only once")
        self.assertEqual(final_job["status"], "succeeded", final_job)
        self.assertFalse(final_job["qa_passed"])
        self.assertEqual(final_job["http_status"], 422)
        self.assertEqual(
            (final_job["result"].get("integration_action") or {}).get("status"),
            "FAILED",
        )

    def test_05_sync_backward_compatibility_200_and_422(self) -> None:
        merger = self.rt.service._get_total_merger(required=True)
        with patch.object(merger, "run_qa_final", return_value=_make_fake_qa_report(passed=True)):
            st_ok, body_ok = _http_json(
                "POST",
                f"{self.base_url}/api/projects/{PROJECT}/execution/run_qa_final",
                {"spec_version": SPEC, "command_id": f"compat-ok-{uuid4().hex}"},
            )
        self.assertEqual(st_ok, 200, body_ok)
        self.assertEqual((body_ok.get("integration_action") or {}).get("status"), "PASSED")
        self.assertNotIn("job_id", body_ok)

        with patch.object(merger, "run_qa_final", return_value=_make_fake_qa_report(passed=False)):
            st_fail, body_fail = _http_json(
                "POST",
                f"{self.base_url}/api/projects/{PROJECT}/execution/run_qa_final",
                {"spec_version": SPEC, "async": False, "command_id": f"compat-fail-{uuid4().hex}"},
            )
        self.assertEqual(st_fail, 422, body_fail)
        self.assertEqual((body_fail.get("integration_action") or {}).get("status"), "FAILED")

    def test_06_studio_proxy_long_timeout_suffixes_and_202_passthrough(self) -> None:
        for suffix in (
            "/execution/accept_total",
            "/execution/reject_total",
            "/execution/run_qa_final",
        ):
            self.assertIn(suffix, _EXECUTION_LONG_ACTION_SUFFIXES)
            self.assertEqual(
                _resolve_execution_proxy_timeout(
                    object(),
                    "POST",
                    f"/execution/api/projects/{PROJECT}{suffix}",
                ),
                _EXECUTION_LONG_PROXY_TIMEOUT_SEC,
            )

        # Real HTTP proxy check via StudioHTTPServer -> ExecutionHTTPServer (202 + GET job_url)
        studio_srv = StudioHTTPServer(
            ("127.0.0.1", 0),
            deliberation_engine=SimpleNamespace(),
            orchestrator_engine=SimpleNamespace(orchestrator_registry=None),
            studio_frontend_dir=REPO_ROOT / "studio_frontend",
            deliberation_frontend_dir=REPO_ROOT / "deliberation_frontend",
            orchestrator_frontend_dir=REPO_ROOT / "frontend",
            execution_url=self.base_url,
        )
        studio_thread = threading.Thread(target=studio_srv.serve_forever, daemon=True)
        studio_thread.start()
        try:
            studio_base = f"http://127.0.0.1:{studio_srv.server_port}"
            merger = self.rt.service._get_total_merger(required=True)
            with patch.object(merger, "run_qa_final", return_value=_make_fake_qa_report(passed=True)):
                st, ticket = _http_json(
                    "POST",
                    f"{studio_base}/execution/api/projects/{PROJECT}/execution/run_qa_final",
                    {"spec_version": SPEC, "async": True, "command_id": f"studio-202-{uuid4().hex}"},
                )
                self.assertEqual(st, 202, ticket)
                self.assertTrue(ticket["accepted"])
                job_url = ticket["job_url"]
                deadline = time.time() + 10.0
                job = {}
                while time.time() < deadline:
                    st_j, job = _http_json("GET", f"{studio_base}/execution{job_url}")
                    self.assertEqual(st_j, 200, job)
                    if job.get("status") not in ("queued", "running"):
                        break
                    time.sleep(0.05)
                self.assertEqual(job.get("status"), "succeeded", job)
                self.assertTrue(job.get("qa_passed"))
        finally:
            studio_srv.shutdown()
            studio_srv.server_close()
            studio_thread.join(timeout=5)

    def test_07_progress_callback_contextvar_and_error_isolation(self) -> None:
        mixin = _TotalMergerQaFinalMixin()
        received: list[dict] = []
        tok = set_qa_final_progress_callback(lambda ev: received.append(ev))
        try:
            mixin._emit_qa_final_progress({"stage": "backfill", "status": "running", "current": 1, "total": 3, "label": "x"})
            self.assertEqual(len(received), 1)
            self.assertEqual(received[0]["stage"], "backfill")
        finally:
            reset_qa_final_progress_callback(tok)
        # Faulty callback must never raise or interrupt QA-FINAL
        def _boom(_ev):
            raise RuntimeError("callback failure should be swallowed")

        mixin._emit_qa_final_progress({"stage": "l2_qa"}, progress_cb=_boom)

    def test_08_reconcile_and_auto_complete_keep_collecting_after_rejected_qa_final(self) -> None:
        merger = self.rt.service._get_total_merger(required=True)
        init_row = merger._ensure_integration(PROJECT, SPEC)
        head1 = str(init_row.get("head_commit") or "")
        tree1 = str(init_row.get("head_tree") or "b" * 40)
        self.assertTrue(head1, "expected initialized baseline head_commit")
        head2 = "2" * 40
        rejected_report = QaFinalReport(
            project_id=PROJECT,
            spec_version=SPEC,
            head_commit=head1,
            head_tree=tree1,
            passed=False,
            release_eligible=False,
            blocking_reasons=["l2_qa_not_passed"],
            release_blockers=["l2_qa_not_passed"],
            verification_mode="real",
            verified_at="2026-12-30T11:52:51Z",
            rework_generation=1,
            verdict="REJECT",
            verdict_reason="qa_final_rejected",
        ).model_dump(mode="json")
        merger.store.update_integration(
            PROJECT,
            SPEC,
            state="COLLECTING",
            completion=None,
            expected_groups=["TG-BOOTSTRAP-TECH"],
            head_commit=head1,
            rework_generation=1,
            qa_final_report=rejected_report,
        )

        with patch.object(merger, "_completion_blockers", return_value=({}, [], 1)), patch.object(
            merger, "run_pending_seams", return_value=[]
        ):
            # 1) Non-stale rejected report on same head & generation: MUST stay COLLECTING
            self.assertFalse(merger._maybe_auto_complete(PROJECT, SPEC))
            row = merger.store.get_integration(PROJECT, SPEC)
            self.assertEqual(row["state"], "COLLECTING")
            self.assertIsNone(row["completion"])

            snap = merger.reconcile(PROJECT, SPEC)
            self.assertEqual(snap.state.value, "COLLECTING")
            row_after_reconcile = merger.store.get_integration(PROJECT, SPEC)
            self.assertEqual(row_after_reconcile["state"], "COLLECTING")
            self.assertIsNone(row_after_reconcile["completion"])

            # 2) Once head_commit changes (new rework merge), auto-complete resumes normally
            merger.store.update_integration(PROJECT, SPEC, head_commit=head2)
            self.assertTrue(merger._maybe_auto_complete(PROJECT, SPEC))
            row_head2 = merger.store.get_integration(PROJECT, SPEC)
            self.assertEqual(row_head2["state"], "QA_FINAL_RUNNING")
            self.assertIsNotNone(row_head2["completion"])

            # 3) Reset to head1 with bumped rework_generation (2 != 1): also resumes auto-complete
            merger.store.update_integration(
                PROJECT,
                SPEC,
                state="COLLECTING",
                completion=None,
                head_commit=head1,
                rework_generation=2,
            )
            self.assertTrue(merger._maybe_auto_complete(PROJECT, SPEC))
            row_gen2 = merger.store.get_integration(PROJECT, SPEC)
            self.assertEqual(row_gen2["state"], "QA_FINAL_RUNNING")
            self.assertIsNotNone(row_gen2["completion"])

    def test_09_live_status_projects_all_six_extended_qa_final_fields(self) -> None:
        merger = self.rt.service._get_total_merger(required=True)
        merger._ensure_integration(PROJECT, SPEC)
        report_payload = QaFinalReport(
            project_id=PROJECT,
            spec_version=SPEC,
            head_commit="c" * 40,
            head_tree="d" * 40,
            passed=False,
            release_eligible=False,
            blocking_reasons=["l2_qa_not_passed"],
            release_blockers=["l2_qa_not_passed"],
            verification_mode="real",
            verified_at="2026-12-30T12:00:00Z",
            verdict="REJECT",
            verdict_reason="qa_final_rejected",
        ).model_dump(mode="json")
        report_payload["l2_report"] = {
            "reviewer_model": "gemini-4-neon-high",
            "decision": "FAIL",
            "summary": "发现 2 项入口与资源缺陷",
            "notes": ["说明 1", "说明 2"],
            "findings": [
                {
                    "ac_id": "QA-FINAL-AC1",
                    "category": "ENTRY_CONTRACT",
                    "severity": "IMPLEMENTATION",
                    "path": "game/src/main.js",
                    "detail": "入口未接入核心规则",
                    "suggested_fix": "接入 rule_runtime",
                    "suspect_upstream_task_id": "INTEG-RUNTIME",
                    "group_id": "TG-INTEG-RUNTIME",
                },
            ],
        }
        report_payload["suggested_reject_groups"] = ["TG-INTEG-RUNTIME"]
        merger.store.update_integration(
            PROJECT,
            SPEC,
            state="COLLECTING",
            expected_groups=["TG-BOOTSTRAP-TECH", "TG-INTEG-RUNTIME"],
            qa_final_report=report_payload,
        )
        self.rt.invalidate_snapshot_cache(PROJECT)

        st, live = _http_json("GET", f"{self.base_url}/api/projects/{PROJECT}/live-status")
        self.assertEqual(st, 200, live)
        qa_live = (live.get("integration") or {}).get("qa_final") or {}
        for key in (
            "reviewer_model",
            "l2_decision",
            "l2_summary",
            "l2_notes",
            "l2_findings",
            "suggested_reject_groups",
        ):
            self.assertIn(key, qa_live, f"/live-status qa_final missing {key}: {qa_live}")
        self.assertEqual(qa_live["reviewer_model"], "gemini-4-neon-high")
        self.assertEqual(qa_live["l2_decision"], "FAIL")
        self.assertEqual(qa_live["l2_summary"], "发现 2 项入口与资源缺陷")
        self.assertEqual(qa_live["l2_notes"], ["说明 1", "说明 2"])
        self.assertEqual(len(qa_live["l2_findings"]), 1)
        self.assertEqual(qa_live["l2_findings"][0]["ac_id"], "QA-FINAL-AC1")
        self.assertEqual(qa_live["suggested_reject_groups"], ["TG-INTEG-RUNTIME"])

    def test_10_async_run_qa_final_initial_202_includes_stage_and_stage_label(self) -> None:
        entered = threading.Event()
        release = threading.Event()
        merger = self.rt.service._get_total_merger(required=True)

        def slow_run_qa_final(project_id, spec_version, **kwargs):
            entered.set()
            release.wait(timeout=5.0)
            return _make_fake_qa_report(passed=True)

        with patch.object(merger, "run_qa_final", side_effect=slow_run_qa_final):
            st, ticket = _http_json(
                "POST",
                f"{self.base_url}/api/projects/{PROJECT}/execution/run_qa_final",
                {"spec_version": SPEC, "async": True, "command_id": f"init202-{uuid4().hex}"},
            )
            self.assertEqual(st, 202, ticket)
            self.assertEqual(ticket.get("status"), "queued")
            self.assertEqual(ticket.get("stage"), "queued")
            self.assertEqual(ticket.get("stage_label"), "终检已入队，正在启动…")
            entered.wait(timeout=5.0)
            release.set()
            deadline = time.time() + 10.0
            while time.time() < deadline:
                _, job = _http_json("GET", f"{self.base_url}{ticket['job_url']}")
                if job.get("status") not in ("queued", "running"):
                    break
                time.sleep(0.05)


if __name__ == "__main__":
    unittest.main()
