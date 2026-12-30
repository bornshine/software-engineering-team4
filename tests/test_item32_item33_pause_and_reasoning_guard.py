"""Item 32 + Item 33 (Track 1 backend) regression tests.

Covers:
- Fast thinking models producing >36,000 chars of reasoning (e.g. 45,000) are no
  longer falsely killed by the legacy 36k char wall, and complex multi-file
  output tasks get a safe provider-aware max_tokens budget.
- Truly exceeding the new effective char limit or hitting reasoning_stall_seconds
  still aborts as reasoning_runaway.
- Retrying after reasoning_runaway / reasoning_only injects a compact-reasoning
  constraint instead of resending an identical request, lowers reasoning_effort
  only for providers that support it, and never adds unknown fields for others.
- Light snapshot, full snapshot and /live-status expose paused / pause_reason /
  paused_by_cancel_inflight consistently.
- _autorun_group_impl early-returns stopped_reason="paused" without advancing.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.request import urlopen
from uuid import uuid4

from se_contracts.budget import BudgetGuard
from se_contracts.schemas import OrchestratorError
from se_llm.http_client import reset_endpoint_param_caps

from execution_plane.ai import (
    Calls,
    DEFAULT_COMPLEX_OUTPUT_MAX_TOKENS,
    DEFAULT_EFFECTIVE_REASONING_GUARD_CHARS,
    DEFAULT_REASONING_GUARD_CHARS,
    Model,
    REASONING_RETRY_HINT_MARKER,
    default_reasoning_guard_chars,
    effective_reasoning_guard_chars,
)
from execution_plane.server import ExecutionHTTPServer, StandaloneExecutionRuntime
from tests.test_execution_ai import (
    FakeClock,
    SseResponse,
    TimedSseResponse,
    content_line,
    reasoning_line,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_V1 = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"
SPEC = "v1.0.0"


class TestItem33ReasoningGuard(unittest.TestCase):
    def setUp(self) -> None:
        reset_endpoint_param_caps()

    def tearDown(self) -> None:
        reset_endpoint_param_caps()

    def test_effective_default_guard_scales_above_legacy_36k_and_env_overrides(self) -> None:
        self.assertEqual(DEFAULT_REASONING_GUARD_CHARS, 36000)
        with patch.dict(os.environ, {"SE_EXEC_AI_REASONING_GUARD_CHARS": ""}):
            self.assertEqual(default_reasoning_guard_chars(), 36000)
            self.assertEqual(
                effective_reasoning_guard_chars(16384),
                DEFAULT_EFFECTIVE_REASONING_GUARD_CHARS,
            )
            self.assertEqual(effective_reasoning_guard_chars(32768), 131072)
            self.assertGreaterEqual(
                effective_reasoning_guard_chars(49152),
                DEFAULT_EFFECTIVE_REASONING_GUARD_CHARS,
            )
        with patch.dict(os.environ, {"SE_EXEC_AI_REASONING_GUARD_CHARS": "20000"}):
            self.assertEqual(effective_reasoning_guard_chars(32768), 20000)
        with patch.dict(os.environ, {"SE_EXEC_AI_REASONING_GUARD_CHARS": "0"}):
            self.assertEqual(effective_reasoning_guard_chars(32768), 0)

    def test_fast_thinking_model_45k_reasoning_then_json_is_not_falsely_aborted(self) -> None:
        sse_lines = [reasoning_line("r" * 5000) for _ in range(9)]  # 45,000 chars of reasoning
        sse_lines += [
            content_line(),
            b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n',
            b"data: [DONE]\n",
        ]
        opener = Mock()
        opener.open.return_value = SseResponse(sse_lines)
        client = Calls(BudgetGuard({}), opener=opener)
        spec = Model(
            provider="deepseek",
            model="deepseek-flash",
            api_base="https://api.deepseek.com/v1",
            api_key="ds-key",
            max_attempts=2,
        )
        context = {
            "task_id": "INTEG-RUNTIME",
            "integ_params": {"engine": "html5-web"},
            "output_contract": {
                "required_files": ["game/src/main.js", "game/index.html"],
                "max_files": 16,
            },
        }
        with patch.dict(os.environ, {"SE_EXEC_AI_REASONING_GUARD_CHARS": ""}):
            result = client.call(spec, "Return JSON.", context)
        self.assertEqual(result, {"ping": "ok"})
        self.assertEqual(client.count, 1)
        payload = json.loads(opener.open.call_args.args[0].data)
        # Complex multi-file output gets a provider-safe raised budget (thinking + JSON share it).
        self.assertEqual(payload["max_tokens"], DEFAULT_COMPLEX_OUTPUT_MAX_TOKENS)
        # DeepSeek provider does not natively accept reasoning_effort here: never inject it.
        self.assertNotIn("reasoning_effort", payload)

    def test_reasoning_exceeding_new_effective_limit_still_aborts(self) -> None:
        big_chunks = [reasoning_line("q" * 5000) for _ in range(27)]  # 135,000 > 120,000
        sse_lines = big_chunks + [b"data: [DONE]\n"]
        opener = Mock()
        opener.open.side_effect = [SseResponse(list(sse_lines)) for _ in range(3)]
        client = Calls(BudgetGuard({}), opener=opener)
        spec = Model(
            provider="deepseek",
            model="deepseek-flash",
            api_base="https://api.deepseek.com/v1",
            api_key="ds-key",
            max_attempts=3,
        )
        with patch.dict(os.environ, {"SE_EXEC_AI_REASONING_GUARD_CHARS": ""}):
            with self.assertRaises(OrchestratorError) as raised:
                client.call(spec, "Return JSON.", {})
        err = raised.exception
        self.assertEqual(err.code, "ERR_EXEC_AI_PROVIDER")
        self.assertEqual(err.details["reason"], "reasoning_runaway")
        self.assertFalse(err.details["reasoning_stalled"])
        self.assertGreaterEqual(err.details["reasoning_chars"], DEFAULT_EFFECTIVE_REASONING_GUARD_CHARS)
        self.assertGreaterEqual(
            err.details["reasoning_guard_chars"], DEFAULT_EFFECTIVE_REASONING_GUARD_CHARS
        )
        # reasoning_runaway still retries at most once, not all 3 attempts.
        self.assertEqual(opener.open.call_count, 2)

    def test_reasoning_stall_window_still_aborts_with_high_char_limit(self) -> None:
        clock = FakeClock()
        steps = [
            (1.0, reasoning_line()),
            (46.0, b"\n"),  # 46s without any parsed chunk -> stall window (45s)
        ]
        opener = Mock()
        opener.open.return_value = TimedSseResponse(steps, clock)
        client = Calls(BudgetGuard({}), opener=opener)
        spec = Model(
            provider="deepseek",
            model="deepseek-flash",
            api_base="https://api.deepseek.com/v1",
            api_key="ds-key",
            timeout_sec=300,
            max_attempts=1,
        )
        with patch.dict(os.environ, {"SE_EXEC_AI_REASONING_GUARD_CHARS": ""}), patch(
            "execution_plane.ai._monotonic", clock
        ):
            with self.assertRaises(OrchestratorError) as raised:
                client.call(spec, "Return JSON.", {})
        details = raised.exception.details
        self.assertEqual(details["reason"], "reasoning_runaway")
        self.assertTrue(details["reasoning_stalled"])
        self.assertEqual(details["reasoning_stall_seconds"], 45.0)
        self.assertEqual(details["content_chars"], 0)

    def test_reasoning_runaway_retry_injects_compact_constraint_and_lowers_effort(self) -> None:
        runaway = [reasoning_line("z" * 5000) for _ in range(5)] + [b"data: [DONE]\n"]
        good = [
            content_line(),
            b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n',
            b"data: [DONE]\n",
        ]
        opener = Mock()
        opener.open.side_effect = [SseResponse(runaway), SseResponse(good)]
        client = Calls(BudgetGuard({}), opener=opener)
        spec = Model(
            provider="magpie",
            model="auto/deepseek-v4.1-flash",
            api_base="http://127.0.0.1:3425/v1",
            reasoning_effort="high",
            max_attempts=2,
        )
        with patch.dict(os.environ, {"SE_EXEC_AI_REASONING_GUARD_CHARS": "20000"}):
            result = client.call(spec, "Return JSON.", {"task_id": "SYS-001"})
        self.assertEqual(result, {"ping": "ok"})
        self.assertEqual(opener.open.call_count, 2)
        payloads = [json.loads(call.args[0].data) for call in opener.open.call_args_list]
        first_text = json.dumps(payloads[0], ensure_ascii=False)
        second_text = json.dumps(payloads[1], ensure_ascii=False)
        self.assertEqual(payloads[0].get("reasoning_effort"), "high")
        self.assertNotIn(REASONING_RETRY_HINT_MARKER, first_text)
        # Native-supporting provider is downgraded, and prompt is no longer identical.
        self.assertEqual(payloads[1].get("reasoning_effort"), "none")
        self.assertIn(REASONING_RETRY_HINT_MARKER, second_text)
        self.assertIn("压缩内部思考", second_text)
        self.assertIn("完整、合法的 JSON 对象", second_text)
        self.assertNotEqual(payloads[0]["messages"], payloads[1]["messages"])

    def test_reasoning_only_retry_injects_hint_and_avoids_unsupported_effort_field(self) -> None:
        only_reasoning = [reasoning_line("thinking"), b"data: [DONE]\n"]
        good = [
            content_line(),
            b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n',
            b"data: [DONE]\n",
        ]
        opener = Mock()
        opener.open.side_effect = [SseResponse(only_reasoning), SseResponse(good)]
        client = Calls(BudgetGuard({}), opener=opener)
        spec = Model(
            provider="deepseek",
            model="deepseek-flash",
            api_base="https://api.deepseek.com/v1",
            api_key="ds-key",
            max_attempts=2,
        )
        with patch.dict(os.environ, {"SE_EXEC_AI_REASONING_GUARD_CHARS": ""}):
            result = client.call(spec, "Return JSON.", {"task_id": "SYS-001"})
        self.assertEqual(result, {"ping": "ok"})
        payloads = [json.loads(call.args[0].data) for call in opener.open.call_args_list]
        self.assertEqual(len(payloads), 2)
        first_text = json.dumps(payloads[0], ensure_ascii=False)
        second_text = json.dumps(payloads[1], ensure_ascii=False)
        self.assertNotIn(REASONING_RETRY_HINT_MARKER, first_text)
        self.assertIn(REASONING_RETRY_HINT_MARKER, second_text)
        # DeepSeek does not support reasoning_effort here: never add unknown fields on retry.
        self.assertNotIn("reasoning_effort", payloads[0])
        self.assertNotIn("reasoning_effort", payloads[1])
        # Reasoning-only retry also lifts max_tokens out of the old shared-budget squeeze.
        self.assertEqual(payloads[0]["max_tokens"], 16384)
        self.assertEqual(payloads[1]["max_tokens"], DEFAULT_COMPLEX_OUTPUT_MAX_TOKENS)


class TestItem32PauseMetaAndAutorunGate(unittest.TestCase):
    def _runtime(self, root: Path):
        rt = StandaloneExecutionRuntime(
            {
                "state_root": str(root / "state"),
                "test_mode": {"all_workers_mock": True},
                "autorun_max_item_retries": 2,
                "execution_reconcile_interval_seconds": 0,
            },
            base_dir=ROOT,
            force_mock=True,
        )
        self.addCleanup(rt.close)
        session = rt.load_handoff(FIXTURE_V1, _persist=False)
        return rt, session.project_id

    @staticmethod
    def _dispatch_first(rt, project_id: str):
        snap = rt.get_snapshot(project_id)
        ready = next(g for g in snap["plan"]["groups"] if g["can_dispatch"])
        gid = ready["group_id"]
        snap = rt.apply_command(
            project_id,
            "dispatch",
            {
                "spec_version": snap["spec_version"],
                "group_id": gid,
                "plan_revision": snap["plan"]["revision_seq"],
                "command_id": str(uuid4()),
            },
            allow_live=False,
        )
        return gid, snap

    @staticmethod
    def _mutate_plan(rt, project_id: str, mutator) -> None:
        session, _ = rt._require_project(project_id)
        key = (session.project_id, session.spec_version)
        with closing(rt.service._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            plan = rt.service._load(db, key)
            mutator(plan)
            rt.service._save(db, key, plan)
        rt.invalidate_snapshot_cache(project_id)

    def test_snapshots_and_live_status_expose_pause_metadata(self) -> None:
        with tempfile.TemporaryDirectory(prefix="se-item32-meta-") as tmp:
            rt, pid = self._runtime(Path(tmp))
            self._dispatch_first(rt, pid)

            light0 = rt.get_live_status_snapshot(pid)
            full0 = rt.get_snapshot(pid)
            for snap in (light0, full0):
                self.assertFalse(snap["paused"])
                self.assertIsNone(snap["pause_reason"])
                self.assertIsInstance(snap["paused_by_cancel_inflight"], bool)
                self.assertFalse(snap["paused_by_cancel_inflight"])

            def _pause(plan):
                plan["paused_by_orchestrator"] = True
                plan["pause_reason"] = "取消在途任务后暂停"
                plan["paused_by_cancel_inflight"] = True

            self._mutate_plan(rt, pid, _pause)

            light = rt.get_live_status_snapshot(pid)
            full = rt.get_snapshot(pid)
            for snap in (light, full):
                self.assertTrue(snap["paused"])
                self.assertEqual(snap["pause_reason"], "取消在途任务后暂停")
                self.assertIsInstance(snap["pause_reason"], str)
                self.assertIsInstance(snap["paused_by_cancel_inflight"], bool)
                self.assertTrue(snap["paused_by_cancel_inflight"])

            server = ExecutionHTTPServer(("127.0.0.1", 0), rt, ROOT / "frontend")
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            with urlopen(
                f"http://127.0.0.1:{port}/api/projects/{pid}/live-status", timeout=20
            ) as resp:
                status_payload = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(status_payload["paused"])
            self.assertEqual(status_payload["pause_reason"], "取消在途任务后暂停")
            self.assertTrue(status_payload["paused_by_cancel_inflight"])

    def test_autorun_group_impl_paused_early_returns_without_advancing(self) -> None:
        with tempfile.TemporaryDirectory(prefix="se-item32-gate-") as tmp:
            rt, pid = self._runtime(Path(tmp))
            gid, _ = self._dispatch_first(rt, pid)

            def _pause(plan):
                plan["paused_by_orchestrator"] = True
                plan["pause_reason"] = "人工暂停"
                plan["paused_by_cancel_inflight"] = False

            self._mutate_plan(rt, pid, _pause)
            before = rt.get_snapshot(pid)
            # Explicit group id path.
            result = rt._autorun_group_impl(
                pid, group_id=gid, approve_pending=True, allow_live=False
            )
            after = rt.get_snapshot(pid)
            self.assertEqual(result["stopped_reason"], "paused")
            self.assertEqual(result["steps"], [])
            self.assertEqual(result["errors"], [])
            self.assertFalse(result["delivered"])
            self.assertEqual(result["stop_category"], "noop")
            self.assertEqual(result["group_id"], gid)
            # No command or state transition was performed.
            self.assertEqual(after["plan"]["revision_seq"], before["plan"]["revision_seq"])
            self.assertEqual(after["last_event_seq"], before["last_event_seq"])
            self.assertEqual(
                after["groups"][gid]["state_revision"],
                before["groups"][gid]["state_revision"],
            )
            self.assertEqual(
                after["groups"][gid]["items"],
                before["groups"][gid]["items"],
            )
            # Auto-select path also short-circuits with paused instead of a misleading noop.
            auto_result = rt._autorun_group_impl(
                pid, group_id=None, approve_pending=True, allow_live=False
            )
            self.assertEqual(auto_result["stopped_reason"], "paused")
            self.assertEqual(auto_result["steps"], [])
            self.assertFalse(auto_result["delivered"])


if __name__ == "__main__":
    unittest.main()
