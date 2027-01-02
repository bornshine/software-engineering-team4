"""Regression tests for the 2026-12-28 L3/Studio hardening audit fixes.

Covers:
1. P1-5 Studio handoff -> orchestrator async dispatch default (live vs mock, explicit override).
2. P1-6 Studio L3 SSE proxy propagates EOF/close_connection (direct proxy + in-process mount),
   while ordinary JSON proxying keeps Content-Length + keep-alive.
3. P1-7 deterministic Web TECH-001 scaffold is first-pass zero-token only; rework with
   previous_feedback/prior versions routes to the feedback-aware LLM producer instead of
   re-emitting byte-identical scaffold output.
4. P2-1 AutorunJobs treats clean chain stop reasons (dependency_blocked etc.) as succeeded
   while real failures stay failed.
"""

from __future__ import annotations

import base64
import json
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import urlsplit

from execution_plane import Model, Producer, StandaloneExecutionRuntime
from execution_plane.autorun_jobs import AutorunJobs
from execution_plane.server import ExecutionRequestHandler
from orchestrator.engine import OrchestratorEngine
from studio.server import (
    StudioHTTPServer,
    StudioRequestHandler,
    _orchestrator_dispatch_prefers_async,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"


@contextmanager
def _env(overrides: dict[str, str | None]):
    import os

    saved = {k: os.environ.get(k) for k in overrides}
    try:
        for k, v in overrides.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


# ---------------------------------------------------------------------------
# P1-5: Studio handoff -> orchestrator async dispatch default
# ---------------------------------------------------------------------------
class StudioHandoffDispatchDefaultTest(unittest.TestCase):
    def _make_handler(self, *, o_eng: SimpleNamespace):
        d_sess = SimpleNamespace(
            frozen_handoff_dir=str(FIXTURE),
            boundary=SimpleNamespace(preferred_engine_plugin="html5-web"),
        )
        d_eng = SimpleNamespace(
            get_session=lambda _pid: d_sess,
            store=SimpleNamespace(load_session=lambda _pid: d_sess),
            model_pool=SimpleNamespace(has_enabled_live_models=lambda: False),
            is_mock_mode=lambda: True,
        )
        handler = object.__new__(StudioRequestHandler)
        handler.server = SimpleNamespace(
            execution_runtime=SimpleNamespace(load_handoff=lambda *a, **k: None),
            execution_url=None,
            orchestrator_engine=o_eng,
            deliberation_engine=d_eng,
        )
        return handler

    @staticmethod
    def _sync_dispatch_result():
        return {
            "dispatched_groups": ["TG-1"],
            "scenario_approval_required": False,
            "manifest_sha256": "a" * 64,
            "dispatch_blockers": [],
            "scenario_authoring_errors": [],
        }

    def _make_o_eng(self, *, mock: bool, with_force_mock_attr: bool = False, job_id: str = "job-1"):
        o_sess = SimpleNamespace(
            project_id=PROJECT,
            spec_version="v1.0.0",
            project_state=SimpleNamespace(value="RUNNING"),
            tech_profile=SimpleNamespace(
                engine_plugin_id="html5-web",
                engine_selection_source="studio",
                engine_selection_reason="test",
            ),
            model_dump=lambda mode="json": {"project_id": PROJECT, "project_state": "RUNNING"},
        )
        job_runner = MagicMock()
        job_runner.submit.return_value = {"job_id": job_id, "status": "PENDING"}
        attrs = dict(
            base_dir=ROOT,
            config={},
            job_runner=job_runner,
            load_project=lambda *a, **kw: (o_sess, "NEW"),
            get_session=lambda _pid: o_sess,
            dispatch_ready_groups=MagicMock(return_value=self._sync_dispatch_result()),
            is_mock_mode=lambda: mock,
        )
        if with_force_mock_attr:
            attrs["force_mock"] = mock
        o_eng = SimpleNamespace(**attrs)
        return o_eng, job_runner

    def test_live_mode_defaults_to_async_dispatch_without_force_mock_attribute(self) -> None:
        o_eng, job_runner = self._make_o_eng(mock=False)
        self.assertFalse(hasattr(o_eng, "force_mock"))
        handler = self._make_handler(o_eng=o_eng)

        res = handler._handle_handoff_to_orchestrator({
            "project_id": PROJECT,
            "auto_start": True,
        })

        job_runner.submit.assert_called_once_with(PROJECT, "dispatch", {})
        o_eng.dispatch_ready_groups.assert_not_called()
        self.assertTrue(res["auto_started"])
        self.assertEqual(res["dispatch_job_id"], "job-1")
        self.assertEqual(res["dispatch_status"], "PENDING")

    def test_mock_mode_without_explicit_override_stays_sync(self) -> None:
        o_eng, job_runner = self._make_o_eng(mock=True)
        handler = self._make_handler(o_eng=o_eng)

        res = handler._handle_handoff_to_orchestrator({
            "project_id": PROJECT,
            "auto_start": True,
        })

        o_eng.dispatch_ready_groups.assert_called_once_with(PROJECT)
        job_runner.submit.assert_not_called()
        self.assertIsNone(res["dispatch_job_id"])
        self.assertEqual(res["dispatched_groups"], ["TG-1"])
        self.assertTrue(res["auto_started"])

    def test_explicit_async_flag_overrides_mode_both_ways(self) -> None:
        # Explicit True in mock mode still submits an async control job.
        o_mock, job_runner_mock = self._make_o_eng(mock=True, job_id="job-mock-async")
        res_mock_async = self._make_handler(o_eng=o_mock)._handle_handoff_to_orchestrator({
            "project_id": PROJECT,
            "auto_start": True,
            "async_dispatch": True,
        })
        job_runner_mock.submit.assert_called_once_with(PROJECT, "dispatch", {})
        o_mock.dispatch_ready_groups.assert_not_called()
        self.assertEqual(res_mock_async["dispatch_job_id"], "job-mock-async")

        # Explicit False in live mode keeps synchronous dispatch.
        o_live, job_runner_live = self._make_o_eng(mock=False, job_id="job-live-async")
        res_live_sync = self._make_handler(o_eng=o_live)._handle_handoff_to_orchestrator({
            "project_id": PROJECT,
            "auto_start": True,
            "async_dispatch": False,
        })
        o_live.dispatch_ready_groups.assert_called_once_with(PROJECT)
        job_runner_live.submit.assert_not_called()
        self.assertIsNone(res_live_sync["dispatch_job_id"])
        self.assertEqual(res_live_sync["dispatched_groups"], ["TG-1"])
        self.assertTrue(res_live_sync["auto_started"])

    def test_real_orchestrator_engine_mode_resolution_drives_default(self) -> None:
        with tempfile.TemporaryDirectory(prefix="studio-dispatch-mode-") as tmp:
            root = Path(tmp)
            live = OrchestratorEngine(
                {
                    "state_root": str(root / "live-state"),
                    "workspace_root": str(root / "live-ws"),
                    "qa_verifier": {"mode": "api"},
                },
                base_dir=ROOT,
                force_mock=False,
            )
            mock = OrchestratorEngine(
                {
                    "state_root": str(root / "mock-state"),
                    "workspace_root": str(root / "mock-ws"),
                },
                base_dir=ROOT,
                force_mock=True,
            )
            try:
                # This is the exact condition that broke the old getattr(...) fallback.
                self.assertFalse(hasattr(live, "force_mock"))
                self.assertFalse(live.is_mock_mode())
                self.assertTrue(_orchestrator_dispatch_prefers_async(live))

                self.assertFalse(hasattr(mock, "force_mock"))
                self.assertTrue(mock.is_mock_mode())
                self.assertFalse(_orchestrator_dispatch_prefers_async(mock))
            finally:
                live.job_runner.shutdown()
                mock.job_runner.shutdown()

    def test_helper_falls_back_to_qa_registry_and_legacy_force_mock(self) -> None:
        self.assertTrue(_orchestrator_dispatch_prefers_async(
            SimpleNamespace(qa_registry=SimpleNamespace(force_mock=False))
        ))
        self.assertFalse(_orchestrator_dispatch_prefers_async(
            SimpleNamespace(qa_registry=SimpleNamespace(force_mock=True))
        ))
        self.assertTrue(_orchestrator_dispatch_prefers_async(SimpleNamespace(force_mock=False)))
        self.assertFalse(_orchestrator_dispatch_prefers_async(SimpleNamespace()))


# ---------------------------------------------------------------------------
# P1-6: Studio L3 SSE proxy EOF / close_connection propagation
# ---------------------------------------------------------------------------
class _SseUpstreamHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):  # noqa: A002
        return

    def do_GET(self):
        path = urlsplit(self.path).path
        if path.endswith("/events/stream"):
            self.close_connection = True
            body_chunks = [
                b"id: 1\nevent: execution\ndata: {\"seq\": 1}\n\n",
                b": keepalive\n\n",
            ]
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            for chunk in body_chunks:
                self.wfile.write(chunk)
                self.wfile.flush()
            return
        if path.endswith("/json"):
            body = b'{"ok": true}\n'
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()


class _FakeMountedExecutionHandler(ExecutionRequestHandler):
    """Mimics the mounted L3 handler SSE/JSON framing without real L3 state."""

    def do_GET(self):
        path = urlsplit(self.path).path
        if path.endswith("/events/stream"):
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(b"data: mounted\n\n")
            self.wfile.flush()
            return
        if path.endswith("/json"):
            body = b'{"mounted": true}\n'
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()


class StudioSseProxyTest(unittest.TestCase):
    def _new_studio_server(self, *, execution_url=None, execution_runtime=None):
        d_eng = SimpleNamespace()
        o_eng = SimpleNamespace(orchestrator_registry=object())
        srv = StudioHTTPServer(
            ("127.0.0.1", 0),
            d_eng,
            o_eng,
            studio_frontend_dir=ROOT / "studio_frontend",
            deliberation_frontend_dir=ROOT / "deliberation_frontend",
            orchestrator_frontend_dir=ROOT / "frontend",
            execution_url=execution_url,
            execution_runtime=execution_runtime,
        )
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        return srv, thread

    def test_direct_proxy_json_keeps_keepalive_and_sse_closes_for_reconnect(self) -> None:
        upstream = ThreadingHTTPServer(("127.0.0.1", 0), _SseUpstreamHandler)
        upstream.daemon_threads = True
        up_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        up_thread.start()
        studio, studio_thread = self._new_studio_server(
            execution_url=f"http://127.0.0.1:{upstream.server_address[1]}"
        )
        try:
            conn = HTTPConnection("127.0.0.1", studio.server_address[1], timeout=4)
            try:
                for _ in range(2):
                    conn.request("GET", "/execution/api/projects/p/execution/json")
                    r = conn.getresponse()
                    raw = r.read()
                    self.assertEqual(r.status, 200)
                    self.assertEqual(json.loads(raw), {"ok": True})
                    self.assertEqual(r.getheader("Content-Length"), str(len(raw)))
                    self.assertFalse(r.will_close, "ordinary JSON proxy must keep keep-alive")

                conn.request("GET", "/execution/api/projects/p/execution/events/stream")
                resp = conn.getresponse()
                self.assertEqual(resp.status, 200)
                self.assertTrue(resp.getheader("Content-Type", "").startswith("text/event-stream"))
                self.assertEqual((resp.getheader("Connection") or "").lower(), "close")
                t0 = time.monotonic()
                body = resp.read()
                elapsed = time.monotonic() - t0
                self.assertLess(elapsed, 2.5, "SSE proxy response must reach EOF promptly, not hang keep-alive")
                self.assertIn(b"event: execution", body)
                self.assertIn(b"keepalive", body)
                self.assertTrue(resp.will_close)
            finally:
                conn.close()
        finally:
            studio.shutdown()
            studio.server_close()
            studio_thread.join(timeout=5)
            upstream.shutdown()
            upstream.server_close()
            up_thread.join(timeout=5)

    def test_mounted_proxy_json_keeps_keepalive_and_sse_closes_for_reconnect(self) -> None:
        studio, studio_thread = self._new_studio_server(execution_runtime=SimpleNamespace())
        try:
            with patch("studio.server.ExecutionRequestHandler", _FakeMountedExecutionHandler):
                conn = HTTPConnection("127.0.0.1", studio.server_address[1], timeout=4)
                try:
                    for _ in range(2):
                        conn.request("GET", "/execution/api/projects/p/execution/json")
                        r = conn.getresponse()
                        raw = r.read()
                        self.assertEqual(r.status, 200)
                        self.assertEqual(json.loads(raw), {"mounted": True})
                        self.assertEqual(r.getheader("Content-Length"), str(len(raw)))
                        self.assertFalse(r.will_close, "ordinary mounted JSON proxy must keep keep-alive")

                    conn.request("GET", "/execution/api/projects/p/execution/events/stream")
                    resp = conn.getresponse()
                    self.assertEqual(resp.status, 200)
                    self.assertTrue(resp.getheader("Content-Type", "").startswith("text/event-stream"))
                    self.assertEqual((resp.getheader("Connection") or "").lower(), "close")
                    t0 = time.monotonic()
                    body = resp.read()
                    elapsed = time.monotonic() - t0
                    self.assertLess(
                        elapsed, 2.5,
                        "mounted SSE proxy must propagate close_connection so the client sees EOF",
                    )
                    self.assertIn(b"data: mounted", body)
                    self.assertTrue(resp.will_close)
                finally:
                    conn.close()
        finally:
            studio.shutdown()
            studio.server_close()
            studio_thread.join(timeout=5)


# ---------------------------------------------------------------------------
# P1-7: Deterministic TECH scaffold is first-pass only; rework uses feedback-aware LLM
# ---------------------------------------------------------------------------
def _tech_item(session) -> dict:
    return {
        "task_id": "TECH-001",
        "source_task_id": "TECH-001",
        "req_id": None,
        "title": session.tasks["TECH-001"].title,
        "discipline": "tech",
        "rigidity": "AUTO",
        "versions": [],
        "feedback": [],
        "write_scope": ["game/"],
        "depends_on": [],
        "acceptance_criteria": [{"ac_id": "TECH-001-AC1", "text": "交付可运行工程骨架"}],
        "god_reject_count": 0,
        "machine_gap_count": 0,
        "autorun_retry_count": 0,
    }


class _ForbidCalls:
    def call(self, spec, instructions, ctx):  # pragma: no cover - failure path
        raise AssertionError(f"unexpected LLM call in deterministic first pass: {spec}")


class _SpyCalls:
    def __init__(self, producer_result_factory, *, reviewer_model: str = "llm-rev"):
        self.producer_result_factory = producer_result_factory
        self.reviewer_model = reviewer_model
        self.calls: list[dict] = []
        self.last_model_used = "spy-producer"
        self.last_served_model = "spy-producer"
        self.last_used_fallback = False

    def call(self, spec, instructions, ctx):
        self.calls.append({"model": spec.model, "instructions": instructions, "ctx": ctx})
        self.last_model_used = spec.model
        self.last_served_model = spec.model
        if spec.model == self.reviewer_model:
            return {"passed": True, "reason": "ok"}
        return self.producer_result_factory(instructions, ctx)

    @staticmethod
    def note(text):
        return str(text)


class DeterministicTechReworkTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="det-tech-rework-")
        self.addCleanup(self._tmp.cleanup)
        self.rt = StandaloneExecutionRuntime(
            {
                "state_root": str(Path(self._tmp.name) / "state"),
                "execution_reconcile_interval_seconds": 0,
            },
            base_dir=ROOT,
            force_mock=False,
        )
        self.addCleanup(self.rt.close)
        self.session = self.rt.load_handoff(
            FIXTURE, engine_plugin_id="html5-web", selection_source="test"
        )
        self.bundle = self.rt._bundles[self.session.project_id]
        self.agent = Producer(
            id="tech-producer", discipline="tech", adapter="api", provider="magpie",
            model="llm-tech", api_base="http://127.0.0.1:3425/v1",
        )
        self.reviewer = Model(
            adapter="api", provider="magpie", model="llm-rev",
            api_base="http://127.0.0.1:3425/v1",
        )
        self.budget = {"per_attempt_call_cap": 20}

    def _produce(self, item, calls):
        return self.rt.service._produce(
            self.session,
            self.bundle,
            {"items": {}},
            item,
            self.budget,
            agent=self.agent,
            reviewer=self.reviewer,
            calls=calls,
            review_lock=threading.Lock(),
        )

    @staticmethod
    def _files_from_artifact(artifact: dict, *, suffix: str = "") -> list[dict]:
        out = []
        for entry in artifact["files"]:
            if isinstance(entry.get("text"), str):
                content = entry["text"]
            else:
                content = base64.b64decode(entry.get("content_b64") or b"").decode("utf-8")
            if suffix and entry["path"] == "game/src/main.js":
                content += suffix
            out.append({"path": entry["path"], "content": content})
        return out

    def test_first_pass_with_initial_guidance_stays_zero_token_deterministic(self) -> None:
        item = _tech_item(self.session)
        # Dispatch initialises both guidance_notes and feedback from the same guidance list.
        item["guidance_notes"] = ["保持骨架精炼，只交付契约对齐的工程骨架"]
        item["feedback"] = list(item["guidance_notes"])
        with _env({"SE_EXEC_LEAN_VERIFY": "1", "SE_TECH_FORCE_LLM": None}):
            artifact = self._produce(item, _ForbidCalls())
        self.assertEqual(artifact["worker_model"], "deterministic-web-scaffold")
        checks = {c["check_id"]: c for c in artifact["checks"]}
        self.assertEqual(checks["AI.REVIEW.v1"]["evidence"].get("run_mode"), "LEAN_DETERMINISTIC_SCAFFOLD")
        self.assertEqual(checks["TECH.L1.v1"]["result"], "PASS", checks["TECH.L1.v1"])

    def test_rework_with_prior_version_and_feedback_routes_to_llm_and_changes_sha(self) -> None:
        base_item = _tech_item(self.session)
        with _env({"SE_EXEC_LEAN_VERIFY": "1", "SE_TECH_FORCE_LLM": None}):
            first = self._produce(base_item, _ForbidCalls())
        self.assertEqual(first["worker_model"], "deterministic-web-scaffold")
        self.assertEqual(first["version"], 1)

        feedback = "L2 QA 打回：确定性骨架未响应输入事件 ST_INPUT，请补充可触发的输入处理与主循环推进。"
        rework_item = _tech_item(self.session)
        rework_item["versions"] = [first]
        rework_item["feedback"] = [feedback]
        rework_item["guidance_notes"] = []

        spy = _SpyCalls(
            lambda _instructions, _ctx: {
                "files": self._files_from_artifact(
                    first,
                    suffix="\n// rework: addressed previous_feedback input handling\n",
                )
            }
        )
        with _env({"SE_EXEC_LEAN_VERIFY": "1", "SE_TECH_FORCE_LLM": None}):
            second = self._produce(rework_item, spy)

        producer_calls = [c for c in spy.calls if c["model"] == "llm-tech"]
        self.assertEqual(len(producer_calls), 1, spy.calls)
        ctx = producer_calls[0]["ctx"]
        self.assertEqual(ctx.get("attempt"), 2)
        self.assertIn(feedback, json.dumps(ctx.get("previous_feedback"), ensure_ascii=False))
        self.assertIn("previous_feedback", producer_calls[0]["instructions"])

        self.assertEqual(second["version"], 2)
        self.assertNotEqual(second["sha256"], first["sha256"], "rework must not re-emit identical scaffold bytes")
        self.assertEqual(second["worker_model"], "llm-tech")
        checks = {c["check_id"]: c for c in second["checks"]}
        self.assertNotEqual(
            checks["AI.REVIEW.v1"]["evidence"].get("run_mode"),
            "LEAN_DETERMINISTIC_SCAFFOLD",
            "rework must run the real AI review path, not the deterministic scaffold shortcut",
        )
        main_js = next(f for f in second["files"] if f["path"] == "game/src/main.js")
        self.assertIn("addressed previous_feedback", main_js.get("text", ""))

    def test_feedback_without_prior_version_also_routes_to_llm(self) -> None:
        base_item = _tech_item(self.session)
        with _env({"SE_EXEC_LEAN_VERIFY": "1", "SE_TECH_FORCE_LLM": None}):
            first = self._produce(base_item, _ForbidCalls())

        rework_item = _tech_item(self.session)
        rework_item["feedback"] = ["QA 打回：入口骨架缺少主循环推进；请按反馈修复。"]
        spy = _SpyCalls(
            lambda _instructions, _ctx: {
                "files": self._files_from_artifact(first, suffix="\n// feedback-only rework\n")
            }
        )
        with _env({"SE_EXEC_LEAN_VERIFY": "1", "SE_TECH_FORCE_LLM": None}):
            second = self._produce(rework_item, spy)

        self.assertTrue(any(c["model"] == "llm-tech" for c in spy.calls), spy.calls)
        self.assertNotEqual(second["sha256"], first["sha256"])
        self.assertNotEqual(second["worker_model"], "deterministic-web-scaffold")

    def test_rejection_counters_also_disable_deterministic_scaffold(self) -> None:
        item = _tech_item(self.session)
        item["machine_gap_count"] = 1
        spy = _SpyCalls(lambda _instructions, _ctx: {"files": [{"path": "game/index.html", "content": "<!doctype html>"}]})
        with _env({"SE_EXEC_LEAN_VERIFY": "1", "SE_TECH_FORCE_LLM": None}):
            # The stub payload is intentionally incomplete; reaching LLM + L1 failure
            # (instead of the deterministic shortcut) proves rework bypass works.
            artifact = self._produce(item, spy)
        self.assertTrue(any(c["model"] == "llm-tech" for c in spy.calls), spy.calls)
        self.assertNotEqual(artifact["worker_model"], "deterministic-web-scaffold")
        checks = {c["check_id"]: c for c in artifact["checks"]}
        self.assertEqual(checks["TECH.L1.v1"]["result"], "FAIL")


# ---------------------------------------------------------------------------
# P2-1: AutorunJobs clean chain stop reasons
# ---------------------------------------------------------------------------
def _wait_job(jobs: AutorunJobs, project_id: str, job_id: str, timeout: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = jobs.get(project_id, job_id)
        if job and job["status"] not in ("queued", "running"):
            return job
        time.sleep(0.01)
    raise AssertionError(f"job {job_id} did not finish in time")


class AutorunJobsCleanStopTest(unittest.TestCase):
    @staticmethod
    def _chain_result(reason: str, *, errors=None, delivered: bool = False) -> dict:
        return {
            "project_id": "proj",
            "status": reason,
            "completed": reason == "completed",
            "stopped_reason": reason,
            "groups": [],
            "steps": [{"action": "claim"}],
            "errors": list(errors or []),
            "delivered": delivered,
        }

    def test_dependency_blocked_and_other_normal_stops_are_succeeded(self) -> None:
        for reason in (
            "dependency_blocked",
            "authorization_revoked",
            "no_runnable_groups",
            "all_groups_terminal",
            "waiting_human_review",
            "paused",
            "budget_exhausted",
            "max_groups_exceeded",
        ):
            for job_kind in ("chain", "project"):
                with self.subTest(reason=reason, job_kind=job_kind):
                    jobs = AutorunJobs()
                    code, ticket = jobs.submit(
                        lambda _p, r=reason: self._chain_result(r),
                        "proj",
                        _job_kind=job_kind,
                    )
                    self.assertEqual(code, 202)
                    done = _wait_job(jobs, "proj", ticket["job_id"])
                    self.assertEqual(done["status"], "succeeded", done)
                    self.assertEqual(done["result"]["stopped_reason"], reason)

    def test_real_chain_failures_stay_failed(self) -> None:
        # Failure error entries win even if stopped_reason looks clean.
        jobs = AutorunJobs()
        _, t_err = jobs.submit(
            lambda _p: self._chain_result(
                "dependency_blocked",
                errors=[{"error_code": "ERR_DISPATCH_FAILED", "message": "boom"}],
            ),
            "proj",
            _job_kind="chain",
        )
        j_err = _wait_job(jobs, "proj", t_err["job_id"])
        self.assertEqual(j_err["status"], "failed")
        self.assertEqual(j_err["error_code"], "ERR_DISPATCH_FAILED")

        for reason in ("error", "tech_rejected", "unsupported_owner", "terminal_status_not_allowed"):
            with self.subTest(reason=reason):
                _, t = jobs.submit(
                    lambda _p, r=reason: self._chain_result(r),
                    "proj",
                    _job_kind="chain",
                )
                done = _wait_job(jobs, "proj", t["job_id"])
                self.assertEqual(done["status"], "failed", done)
                self.assertEqual(done["error_code"], "ERR_AUTORUN_STOPPED")


if __name__ == "__main__":
    unittest.main()
