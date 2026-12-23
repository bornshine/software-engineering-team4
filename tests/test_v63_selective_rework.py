"""v6.3 编排层回归测试：返工范围收敛与逐任务结构化 L2 反馈。

范围声明（与 active goal 对齐）：只验证编排层职责——E8/L2 的失败子集与
fix_hint 反馈、E1 rework_directive、engine 仅对失败子集记 attempts 并重派、
group_is_ready 对已通过兄弟的兼容，以及编排层 HTTP 通道的 429 退避。
不验证也不依赖 execution_plane / se_contracts 的改动。
"""

from __future__ import annotations

import tempfile
import threading
import unittest
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from orchestrator.e1_planner import group_is_ready
from orchestrator.e8_receiver import run_l2_group_reviews
from orchestrator.engine import OrchestratorEngine, _failure_rework_task_ids
from orchestrator.execution_channel import (
    HttpExecutionChannel,
    InMemoryExecutionChannel,
    _http_retry_delay,
)
from se_contracts.schemas import (
    Level1Report,
    Level2Report,
    OrchestratorError,
    TaskStatus,
    VerifyFinding,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"


def _l2_config(root: Path) -> dict:
    return {
        "state_root": str(root / "state"),
        "workspace_root": str(root / "workspace"),
        "policy": {"max_attempts": 3, "human_spot_check": []},
        "budget": {"project_cost_cap": 50.0, "project_call_cap": 2000, "per_attempt_call_cap": 40},
        "test_mode": {"all_workers_mock": True, "allow_mock_verification_for_tests": True},
    }


class TestFailureReworkScope(unittest.TestCase):
    def test_prefers_explicit_failed_subset(self) -> None:
        evidence = {
            "failed_task_ids": ["SYS-001"],
            "l2_feedback": {"SYS-001": ["缺少存档入口"]},
        }
        self.assertEqual(
            _failure_rework_task_ids(evidence, ["SYS-001", "SYS-002", "SYS-003"]),
            ["SYS-001"],
        )

    def test_derives_subset_from_l1_and_prefixed_failures(self) -> None:
        evidence = {
            "l1": {"SYS-002": {"passed": True}, "SYS-003": {"passed": False}},
            "failures": ["[SYS-001] 接口缺失"],
        }
        self.assertEqual(
            _failure_rework_task_ids(evidence, ["SYS-001", "SYS-002", "SYS-003"]),
            ["SYS-001", "SYS-003"],
        )

    def test_group_level_failure_falls_back_to_whole_group(self) -> None:
        self.assertEqual(
            _failure_rework_task_ids({"build_smoke": {"passed": False}}, ["SYS-001", "SYS-002"]),
            ["SYS-001", "SYS-002"],
        )
        self.assertEqual(_failure_rework_task_ids({}, ["SYS-001", "SYS-002"]), ["SYS-001", "SYS-002"])


class TestGroupReadyWithReworkScope(unittest.TestCase):
    def _session(self, states: dict[str, TaskStatus]):
        return SimpleNamespace(
            tasks={tid: SimpleNamespace(state=state) for tid, state in states.items()}
        )

    def test_rework_ids_allow_approved_siblings_in_waiting_verify(self) -> None:
        session = self._session({
            "SYS-001": TaskStatus.FAILED,
            "SYS-002": TaskStatus.WAITING_VERIFY,
        })
        entry = {"task_ids": ["SYS-001", "SYS-002"], "depends_on": []}
        self.assertTrue(group_is_ready(session, entry, set(), rework_ids={"SYS-001"}))
        # Without a rework scope the old all-items-ready rule still applies.
        self.assertFalse(group_is_ready(session, entry, set()))

    def test_rework_task_itself_must_be_retryable(self) -> None:
        session = self._session({
            "SYS-001": TaskStatus.WAITING_VERIFY,
            "SYS-002": TaskStatus.WAITING_VERIFY,
        })
        entry = {"task_ids": ["SYS-001", "SYS-002"], "depends_on": []}
        self.assertFalse(group_is_ready(session, entry, set(), rework_ids={"SYS-001"}))

    def test_waiting_dependencies_still_block(self) -> None:
        session = self._session({"SYS-001": TaskStatus.FAILED})
        entry = {"task_ids": ["SYS-001"], "depends_on": ["G-UP"]}
        self.assertFalse(group_is_ready(session, entry, set(), rework_ids={"SYS-001"}))
        self.assertTrue(group_is_ready(session, entry, {"G-UP"}, rework_ids={"SYS-001"}))


class TestL2GroupFeedback(unittest.TestCase):
    """L2 group review emits per-task feedback and legacy-compatible failures."""

    def test_group_review_exposes_structured_feedback(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v63_l2_fb_") as tmp:
            root = Path(tmp)
            channel = InMemoryExecutionChannel(blob_root=root / "blobs")
            engine = OrchestratorEngine(_l2_config(root), base_dir=ROOT, force_mock=True, channel=channel)
            session, _ = engine.load_project(FIXTURE)
            bundle = engine._get_bundle(session)
            workdir = root / "review"
            workdir.mkdir(parents=True, exist_ok=True)
            group_entry = {"task_ids": ["SYS-001", "NAR-001"]}
            artifacts = {
                "SYS-001": {"files": [{"path": "game/src/systems/sys-001/index.json"}]},
                "NAR-001": {"files": [{"path": "game/data/narrative/nar-001/index.yaml"}]},
            }
            l1_reports = {
                tid: Level1Report(passed=True, failed_checks=[], manual_required=[], details={}).model_dump(mode="json")
                for tid in ("SYS-001", "NAR-001")
            }

            def _fake_qa(task, ctx, l1, bundle_arg, workdir_arg, **kwargs):
                if task.task_id == "SYS-001":
                    return Level2Report(
                        decision="FAIL",
                        reviewer_model="fake-qa",
                        findings=[
                            VerifyFinding(
                                ac_id="SYS-001-AC1",
                                result="FAIL",
                                defect_type="IMPLEMENTATION",
                                evidence="未找到存档写入接口",
                                fix_hint="在 sys-001 暴露 save slot 写入接口",
                            )
                        ],
                        notes="need rework",
                    )
                return Level2Report(
                    decision="PASS",
                    reviewer_model="fake-qa",
                    findings=[VerifyFinding(ac_id="NAR-001-AC1", result="PASS", evidence="ok")],
                )

            with patch("orchestrator.e8_receiver.run_level2_qa", side_effect=_fake_qa):
                review = run_l2_group_reviews(
                    session,
                    bundle,
                    group_entry,
                    artifacts,
                    workdir,
                    l1_reports,
                    is_mock_mode=False,
                    qa_config={"model": "qa-primary"},
                )
            self.assertEqual(review["reports"]["NAR-001"]["decision"], "PASS")
            self.assertEqual(set(review["feedback"]), {"SYS-001"})
            self.assertTrue(any("save slot" in msg for msg in review["feedback"]["SYS-001"]))
            self.assertIn("[SYS-001]", review["failures"][0])
            # Legacy L3 compatibility: the flat "[TID] ..." failure line also
            # carries fix_hint, because base L3 parses evidence["failures"].
            self.assertIn("save slot", review["failures"][0])


class TestSelectiveReworkEndToEnd(unittest.TestCase):
    """Exercise the real L2 planning state machine: reject one task, re-dispatch only it."""

    def test_partial_l2_failure_rework_scope_in_engine(self) -> None:
        try:
            from tests.test_decoupled_architecture import _produce_group_artifacts_with_l3_mock
        except ImportError:  # unittest discover -s tests runs modules without the package prefix
            from test_decoupled_architecture import _produce_group_artifacts_with_l3_mock
        from orchestrator.e8_receiver import run_l2_group_reviews  # noqa: F401  (documents patched seam)

        with tempfile.TemporaryDirectory(prefix="v63_engine_rework_") as tmp:
            root = Path(tmp)
            cfg = _l2_config(root)
            cfg["policy"]["oversized_task_hours"] = 16
            cfg["qa_verifier"] = {"mode": "mock", "vision": True, "timeout_sec": 60}
            cfg["estimation"] = {"mode": "baseline", "rework_ratio": 0.5}
            cfg["execution_templates"] = [str(ROOT / "examples" / "execution" / "xiyou_v2_full.yaml")]
            cfg["test_mode"] = {"all_workers_mock": True, "allow_mock_verification_for_tests": True}
            channel = InMemoryExecutionChannel(blob_root=root / "blobs")
            # owner=execution is the default after base d9a2e35; this E2E exercises the
            # legacy L2 E8 state machine that our selective-rework changes extend.
            engine = OrchestratorEngine(
                cfg, base_dir=ROOT, force_mock=True, channel=channel, integration_owner="orchestrator"
            )
            project = "xiyou-nverguo"
            spec = "v1.0.0"
            engine.load_project(FIXTURE, engine_plugin_id="web-canvas-ts")
            engine.apply_gate_decision(project, "G1", {"note": "approve"})
            first = engine.dispatch_ready_groups(project)
            self.assertEqual(first["dispatched_groups"], ["TG-BOOTSTRAP-TECH"])

            payload, artifacts = _produce_group_artifacts_with_l3_mock(
                engine, project, "TG-BOOTSTRAP-TECH", blob_store=channel.blob_store
            )
            channel.push_from_execution(project, spec, "task_package_delivered", payload, attachment={"artifacts": artifacts})
            engine.sync_execution(project)
            boot = engine.receive_e8_package(project, "TG-BOOTSTRAP-TECH")
            self.assertEqual(boot["verdict"], "TECH_ACCEPTED", boot)
            engine.activate_milestone(project, "TG-BOOTSTRAP-TECH")

            second = engine.dispatch_ready_groups(project)
            gid = "TG-GDD-M01-CORE"
            self.assertIn(gid, second["dispatched_groups"], second)
            entry = engine.get_execution_overview(project)["plan"]["groups"][gid]
            task_ids = list(entry["task_ids"])
            self.assertGreaterEqual(len(task_ids), 2, task_ids)
            failed_tid = task_ids[0]
            siblings = task_ids[1:]

            payload, artifacts = _produce_group_artifacts_with_l3_mock(
                engine, project, gid, blob_store=channel.blob_store
            )
            channel.push_from_execution(project, spec, "task_package_delivered", payload, attachment={"artifacts": artifacts})
            engine.sync_execution(project)

            def _fake_qa(task, ctx, l1, bundle_arg, workdir_arg, **kwargs):
                if task.task_id == failed_tid:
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
                return Level2Report(
                    task_id=task.task_id,
                    attempt=1,
                    decision="PASS",
                    findings=[VerifyFinding(ac_id=f"{task.task_id}-AC1", result="PASS", evidence="ok")],
                    summary="ok",
                )

            with patch("orchestrator.e8_receiver.run_level2_qa", side_effect=_fake_qa):
                rejected = engine.receive_e8_package(project, gid)
            self.assertEqual(rejected["verdict"], "TECH_REJECTED", rejected)
            evidence = rejected["failure"]["evidence"]
            self.assertEqual(evidence["failed_task_ids"], [failed_tid])
            self.assertIn(failed_tid, evidence["l2_feedback"])
            self.assertTrue(any("补齐 update/render 循环" in m for m in evidence["l2_feedback"][failed_tid]))
            self.assertTrue(any(m.startswith(f"[{failed_tid}]") for m in evidence["failures"]))
            self.assertTrue(any("补齐 update/render 循环" in m for m in evidence["failures"]))

            session = engine.get_session(project)
            self.assertEqual(session.tasks[failed_tid].state, TaskStatus.FAILED)
            self.assertEqual(session.tasks[failed_tid].attempts_failed, 1)
            for sid in siblings:
                self.assertEqual(session.tasks[sid].state, TaskStatus.WAITING_VERIFY, sid)
                self.assertEqual(session.tasks[sid].attempts_failed, 0, sid)

            redispatch = engine.dispatch_ready_groups(project)
            self.assertIn(gid, redispatch["dispatched_groups"], redispatch)
            sent = channel.sent_events[-1]["event"]["payload"]
            self.assertEqual(sent["group_id"], gid)
            directive = sent["rework_directive"]
            self.assertEqual(directive["task_ids"], [failed_tid])
            self.assertEqual(directive["failed_task_ids"], [failed_tid])
            self.assertTrue(any("补齐 update/render 循环" in m for m in directive["l2_feedback"][failed_tid]))
            session = engine.get_session(project)
            self.assertEqual(session.tasks[failed_tid].state, TaskStatus.RUNNING)
            for sid in siblings:
                self.assertEqual(session.tasks[sid].state, TaskStatus.WAITING_VERIFY, sid)


class TestOrchestratorHttpRetry(unittest.TestCase):
    """编排层自身出站 HTTP 的 429 退避（不涉及 execution_plane）。"""

    def test_backoff_is_capped_and_honours_retry_after(self) -> None:
        self.assertEqual(_http_retry_delay(0, None, base_sec=1, max_sec=5), 1.0)
        self.assertEqual(_http_retry_delay(1, None, base_sec=1, max_sec=5), 2.0)
        self.assertEqual(_http_retry_delay(2, None, base_sec=1, max_sec=5), 4.0)
        self.assertEqual(_http_retry_delay(3, None, base_sec=1, max_sec=5), 5.0)
        # Server hint wins when longer, but is still capped.
        self.assertEqual(_http_retry_delay(0, "3", base_sec=1, max_sec=5), 3.0)
        self.assertEqual(_http_retry_delay(0, "120", base_sec=1, max_sec=5), 5.0)
        # Invalid or shorter hints do not shorten exponential backoff.
        self.assertEqual(_http_retry_delay(3, "1", base_sec=1, max_sec=5), 5.0)
        self.assertEqual(_http_retry_delay(3, "soon", base_sec=1, max_sec=5), 5.0)
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.assertEqual(
            _http_retry_delay(0, "Thu, 01 Jan 2026 00:00:03 GMT", base_sec=0, max_sec=10, now=now),
            3.0,
        )
        self.assertEqual(_http_retry_delay(0, None, base_sec=0, max_sec=0), 0.0)

    def test_http_429_honours_retry_after_then_succeeds(self) -> None:
        paths: list[str] = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                paths.append(self.path)
                if len(paths) <= 2:
                    payload = b'{"message":"slow down"}'
                    self.send_response(429)
                    self.send_header("Retry-After", "1")
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                payload = b'{"ok":true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):  # silence test server
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            channel = HttpExecutionChannel(
                f"http://127.0.0.1:{server.server_port}",
                blob_root=None,
                timeout_sec=5,
                protocol_key="test-key",
                request_attempts=3,
                retry_base_sec=0,
                retry_max_sec=0.25,
            )
            with patch("orchestrator.execution_channel.time.sleep") as sleep:
                out = channel._request("GET", "/ping")
            self.assertEqual(out, {"ok": True})
            self.assertEqual(len(paths), 3)
            self.assertEqual([c.args[0] for c in sleep.call_args_list], [0.25, 0.25])
            self.assertTrue(all(p.endswith("/execution/api/ping") for p in paths))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_http_429_exhausts_configured_attempts(self) -> None:
        hits = 0

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                nonlocal hits
                hits += 1
                payload = b'{"message":"still limited"}'
                self.send_response(429)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            channel = HttpExecutionChannel(
                f"http://127.0.0.1:{server.server_port}",
                blob_root=None,
                timeout_sec=5,
                protocol_key="test-key",
                request_attempts=2,
                retry_base_sec=0,
                retry_max_sec=0,
            )
            with patch("orchestrator.execution_channel.time.sleep") as sleep:
                with self.assertRaises(OrchestratorError) as ctx:
                    channel._request("GET", "/ping")
            self.assertEqual(hits, 2)
            sleep.assert_not_called()
            self.assertEqual(getattr(ctx.exception, "code", None), "ERR_EXEC_CONFLICT")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
