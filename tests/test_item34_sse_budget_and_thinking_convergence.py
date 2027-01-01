"""Item 34 Track A regression tests.

Covers:
- Dual SSE stream budgets: raw wire envelope (32 MB default, env override) is
  decoupled from effective content+reasoning UTF-8 bytes (8 MB default).
  30,000 small SSE events whose raw envelope exceeds 8 MB but whose effective
  payload stays under 1 MB must not be misclassified as ``body_too_large``.
- Effective / wire limit overflows record ``wire_bytes`` / ``effective_bytes``
  / ``events`` / ``finish_reason`` / ``reasoning_loop_detected``.
- Repetitive looping reasoning is aborted early via incremental sliding-window
  detection while diverse 45,000-char reasoning is not falsely killed.
- Effective pure-reasoning time guard is strictly below the total timeout
  (240s -> 144s) when the caller did not override ``reasoning_guard_sec``.
- ``body_too_large`` / ``wire_limit_exceeded`` classify as machine failures
  (NO_VERDICT, not semantic REJECT) and ``calls.last_error["attempts"]``
  records the real attempt count instead of ``spec.max_attempts``.
- First and retry rounds inject verified thinking-disable capability
  (DeepSeek official API ``thinking: {"type": "disabled"}``) when the slot did
  not explicitly configure ``reasoning_effort``; 400 rejection auto-strips the
  field and caches the capability.
"""

from __future__ import annotations

import io
import json
import os
import unittest
from email.message import Message
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from se_contracts.budget import BudgetGuard
from se_contracts.schemas import OrchestratorError
from se_llm.http_client import (
    get_endpoint_param_caps,
    read_openai_stream,
    reset_endpoint_param_caps,
)
from se_llm.http_limits import (
    DEFAULT_STREAM_EFFECTIVE_MAX_BYTES,
    DEFAULT_STREAM_WIRE_MAX_BYTES,
    stream_effective_max_bytes,
    stream_wire_max_bytes,
)

from execution_plane.ai import (
    Calls,
    Model,
    ModelCircuitBreaker,
    REASONING_RETRY_HINT_MARKER,
    _circuit_failure_counts,
    effective_reasoning_guard_chars,
    effective_reasoning_guard_seconds,
)
from execution_plane.rework import (
    VERDICT_NO_VERDICT,
    classify_machine_failure,
)
from tests.test_execution_ai import (
    FakeClock,
    SseResponse,
    TimedSseResponse,
    content_line,
    reasoning_line,
)

CLEAN_ENV = {
    "SE_EXEC_AI_REASONING_GUARD_CHARS": "",
    "SE_EXEC_AI_REASONING_GUARD_SEC": "",
    "SE_LLM_STREAM_WIRE_MAX_BYTES": "",
    "SE_LLM_STREAM_EFFECTIVE_MAX_BYTES": "",
}


def _isolated_calls(opener) -> Calls:
    return Calls(
        BudgetGuard({}),
        opener=opener,
        circuit_breaker=ModelCircuitBreaker(threshold=99, cooldown_sec=600.0, clock=FakeClock()),
    )


class _IterSseResponse:
    """Memory-efficient SSE response backed by an iterator."""

    def __init__(self, lines):
        self._iter = iter(lines)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def readline(self, *args) -> bytes:
        try:
            return next(self._iter)
        except StopIteration:
            return b""


def _many_small_events_lines(count: int = 30000):
    padding = "x" * 180
    template = (
        'data: {"id":"chatcmpl-1","object":"chat.completion.chunk","created":1,'
        '"model":"deepseek-flash-'
        + padding
        + '","choices":[{"index":0,"delta":{"reasoning_content":"r"},"finish_reason":null}]}\n'
    )
    line = template.encode("utf-8")
    for _ in range(max(0, count - 1)):
        yield line
    yield b'data: {"choices":[{"delta":{"content":"{\\"ping\\":\\"ok\\"}"},"finish_reason":"stop"}]}\n'
    yield b"data: [DONE]\n"


def _diverse_chunk(seed: int, size: int = 1000) -> str:
    parts: list[str] = []
    index = seed * 1000
    total = 0
    while total < size:
        sentence = (
            f"推理记录{index}：模块m{index % 97}的状态s{index % 89}在第{index}步"
            f"由{index * 3 % 101}更新为{(index * 3 + 1) % 101}，"
            f"事件e{index % 83}按条件{index % 79}触发，校验项c{index}通过。"
        )
        parts.append(sentence)
        total += len(sentence)
        index += 1
    return "".join(parts)[:size]


def _http_400(url: str, message: str) -> HTTPError:
    payload = json.dumps({"error": {"message": message}}).encode("utf-8")
    return HTTPError(url, 400, "Bad Request", Message(), io.BytesIO(payload))


class StreamDualBudgetTests(unittest.TestCase):
    def setUp(self) -> None:
        reset_endpoint_param_caps()

    def tearDown(self) -> None:
        reset_endpoint_param_caps()

    def test_stream_budget_defaults_and_env_overrides(self) -> None:
        self.assertEqual(DEFAULT_STREAM_WIRE_MAX_BYTES, 32 * 1024 * 1024)
        self.assertEqual(DEFAULT_STREAM_EFFECTIVE_MAX_BYTES, 8 * 1024 * 1024)
        with patch.dict(os.environ, CLEAN_ENV):
            self.assertEqual(stream_wire_max_bytes(), 32 * 1024 * 1024)
            self.assertEqual(stream_effective_max_bytes(), 8 * 1024 * 1024)
        with patch.dict(
            os.environ,
            {
                "SE_LLM_STREAM_WIRE_MAX_BYTES": "4096",
                "SE_LLM_STREAM_EFFECTIVE_MAX_BYTES": "2048",
            },
        ):
            self.assertEqual(stream_wire_max_bytes(), 4096)
            self.assertEqual(stream_effective_max_bytes(), 2048)
        with patch.dict(
            os.environ,
            {
                "SE_LLM_STREAM_WIRE_MAX_BYTES": "not-an-int",
                "SE_LLM_STREAM_EFFECTIVE_MAX_BYTES": "0",
            },
        ):
            self.assertEqual(stream_wire_max_bytes(), DEFAULT_STREAM_WIRE_MAX_BYTES)
            self.assertEqual(stream_effective_max_bytes(), DEFAULT_STREAM_EFFECTIVE_MAX_BYTES)
        # Legacy callers passing only ``max_bytes`` keep the original single-cap behavior.
        legacy = read_openai_stream(
            SseResponse([b"x" * 1024]),
            idle_timeout_sec=5.0,
            max_bytes=128,
        )
        self.assertTrue(legacy.too_large)
        self.assertEqual(legacy.limit_reason, "wire_limit_exceeded")

    def test_30000_small_sse_events_over_8mb_envelope_under_1mb_effective_not_too_large(self) -> None:
        with patch.dict(os.environ, CLEAN_ENV):
            outcome = read_openai_stream(
                _IterSseResponse(_many_small_events_lines(30000)),
                idle_timeout_sec=30.0,
                reasoning_guard_seconds=0.0,
                reasoning_guard_chars=48000,
                reasoning_stall_seconds=0.0,
            )
            self.assertFalse(outcome.too_large, outcome.limit_reason)
            self.assertEqual(outcome.end_reason, "done")
            self.assertEqual(outcome.events, 30000)
            self.assertGreater(outcome.wire_bytes, 8 * 1024 * 1024)
            self.assertGreater(outcome.effective_bytes, 0)
            self.assertLess(outcome.effective_bytes, 1 * 1024 * 1024)

            opener = Mock()
            opener.open.return_value = _IterSseResponse(_many_small_events_lines(30000))
            client = _isolated_calls(opener)
            spec = Model(
                provider="deepseek",
                model="deepseek-flash",
                api_base="https://api.deepseek.com/v1",
                api_key="ds-key",
                timeout_sec=240,
                max_attempts=1,
            )
            result = client.call(spec, "Return JSON.", {"task_id": "SYS-001"})
        self.assertEqual(result, {"ping": "ok"})
        self.assertEqual(client.count, 1)

    def test_effective_body_over_limit_records_trace_fields(self) -> None:
        with patch.dict(os.environ, {**CLEAN_ENV, "SE_LLM_STREAM_EFFECTIVE_MAX_BYTES": "2048"}):
            outcome = read_openai_stream(
                SseResponse([reasoning_line("r" * 3000), b"data: [DONE]\n"]),
                idle_timeout_sec=30.0,
                reasoning_guard_seconds=0.0,
                reasoning_guard_chars=0,
                reasoning_stall_seconds=0.0,
            )
            self.assertTrue(outcome.too_large)
            self.assertEqual(outcome.limit_reason, "effective_body_too_large")
            self.assertEqual(outcome.end_reason, "effective_body_too_large")
            self.assertGreater(outcome.effective_bytes, 2048)
            self.assertGreater(outcome.wire_bytes, 0)
            self.assertEqual(outcome.events, 1)

            opener = Mock()
            opener.open.return_value = SseResponse([reasoning_line("r" * 3000), b"data: [DONE]\n"])
            client = _isolated_calls(opener)
            spec = Model(
                provider="deepseek",
                model="deepseek-flash",
                api_base="https://api.deepseek.com/v1",
                api_key="ds-key",
                timeout_sec=240,
                max_attempts=1,
            )
            with self.assertRaises(OrchestratorError) as raised:
                client.call(spec, "Return JSON.", {})
        err = raised.exception
        self.assertEqual(err.code, "ERR_EXEC_AI_PROVIDER")
        self.assertEqual(err.details["reason"], "body_too_large")
        self.assertEqual(err.details["limit_reason"], "effective_body_too_large")
        self.assertGreater(err.details["wire_bytes"], 0)
        self.assertGreater(err.details["effective_bytes"], 2048)
        self.assertEqual(err.details["events"], 1)
        self.assertIn("finish_reason", err.details)
        self.assertFalse(err.details["reasoning_loop_detected"])
        self.assertEqual(err.details["attempts"], 1)
        self.assertTrue(_circuit_failure_counts(err))
        machine = classify_machine_failure(err.code, err.details, None, err.message)
        self.assertIsNotNone(machine)
        self.assertEqual(machine["verdict"], VERDICT_NO_VERDICT)

    def test_wire_stream_over_32mb_limit_triggers_wire_limit_exceeded(self) -> None:
        oversize = DEFAULT_STREAM_WIRE_MAX_BYTES + 1024
        with patch.dict(os.environ, CLEAN_ENV):
            outcome = read_openai_stream(
                _IterSseResponse(iter([b"x" * oversize])),
                idle_timeout_sec=30.0,
            )
        self.assertTrue(outcome.too_large)
        self.assertEqual(outcome.limit_reason, "wire_limit_exceeded")
        self.assertEqual(outcome.end_reason, "wire_limit_exceeded")
        self.assertEqual(outcome.wire_bytes, oversize)
        self.assertEqual(outcome.effective_bytes, 0)
        self.assertEqual(outcome.events, 0)

        with patch.dict(os.environ, {**CLEAN_ENV, "SE_LLM_STREAM_WIRE_MAX_BYTES": "1024"}):
            opener = Mock()
            opener.open.return_value = SseResponse([b"y" * 2048])
            client = _isolated_calls(opener)
            spec = Model(
                provider="deepseek",
                model="deepseek-flash",
                api_base="https://api.deepseek.com/v1",
                api_key="ds-key",
                timeout_sec=240,
                max_attempts=2,
            )
            with self.assertRaises(OrchestratorError) as raised:
                client.call(spec, "Return JSON.", {})
        err = raised.exception
        self.assertEqual(err.code, "ERR_EXEC_AI_PROVIDER")
        self.assertEqual(err.details["reason"], "wire_limit_exceeded")
        self.assertEqual(err.details["limit_reason"], "wire_limit_exceeded")
        self.assertEqual(err.details["wire_bytes"], 2048)
        self.assertEqual(err.details["effective_bytes"], 0)
        self.assertEqual(err.details["events"], 0)
        self.assertIn("finish_reason", err.details)
        self.assertFalse(err.details["reasoning_loop_detected"])
        self.assertEqual(err.details["attempts"], 1)
        self.assertEqual(opener.open.call_count, 1)

    def test_loop_detected_early_stop_but_diverse_45k_reasoning_not_killed(self) -> None:
        repeated = "需要再次检查系统状态与事件触发条件，确认当前推理没有遗漏任何验收条款。"
        loop_chunk = (repeated * 40)[:1000]
        loop_lines = [reasoning_line(loop_chunk) for _ in range(30)] + [b"data: [DONE]\n"]
        with patch.dict(os.environ, CLEAN_ENV):
            outcome = read_openai_stream(
                SseResponse(list(loop_lines)),
                idle_timeout_sec=30.0,
                reasoning_guard_seconds=240.0,
                reasoning_guard_chars=80000,
                reasoning_stall_seconds=45.0,
            )
            self.assertTrue(outcome.reasoning_runaway)
            self.assertTrue(outcome.reasoning_loop_detected)
            self.assertEqual(outcome.content_chars, 0)
            self.assertGreaterEqual(outcome.reasoning_chars, 20000)
            self.assertLess(outcome.reasoning_chars, 40000)
            self.assertEqual(outcome.end_reason, "reasoning_runaway")

            opener = Mock()
            opener.open.return_value = SseResponse(list(loop_lines))
            client = _isolated_calls(opener)
            spec = Model(
                provider="deepseek",
                model="deepseek-flash",
                api_base="https://api.deepseek.com/v1",
                api_key="ds-key",
                timeout_sec=240,
                max_attempts=1,
            )
            with self.assertRaises(OrchestratorError) as raised:
                client.call(spec, "Return JSON.", {})
        err = raised.exception
        self.assertEqual(err.code, "ERR_EXEC_AI_PROVIDER")
        self.assertEqual(err.details["reason"], "reasoning_runaway")
        self.assertTrue(err.details["reasoning_loop_detected"])
        self.assertGreaterEqual(err.details["reasoning_chars"], 20000)
        self.assertLess(err.details["reasoning_chars"], 40000)
        self.assertIn("wire_bytes", err.details)
        self.assertIn("effective_bytes", err.details)
        self.assertIn("events", err.details)
        self.assertIn("finish_reason", err.details)

        diverse_lines = [reasoning_line(_diverse_chunk(index)) for index in range(45)]
        diverse_lines += [
            content_line(),
            b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n',
            b"data: [DONE]\n",
        ]
        with patch.dict(os.environ, CLEAN_ENV):
            good_outcome = read_openai_stream(
                SseResponse(list(diverse_lines)),
                idle_timeout_sec=30.0,
                reasoning_guard_seconds=240.0,
                reasoning_guard_chars=48000,
                reasoning_stall_seconds=45.0,
            )
            self.assertFalse(good_outcome.reasoning_runaway)
            self.assertFalse(good_outcome.reasoning_loop_detected)
            self.assertEqual(good_outcome.reasoning_chars, 45000)
            self.assertFalse(good_outcome.too_large)

            opener2 = Mock()
            opener2.open.return_value = SseResponse(list(diverse_lines))
            client2 = _isolated_calls(opener2)
            result = client2.call(spec, "Return JSON.", {})
        self.assertEqual(result, {"ping": "ok"})
        self.assertEqual(client2.count, 1)


class GuardSecondsAndClassificationTests(unittest.TestCase):
    def setUp(self) -> None:
        reset_endpoint_param_caps()

    def tearDown(self) -> None:
        reset_endpoint_param_caps()

    def test_effective_guard_seconds_is_strictly_below_total_timeout(self) -> None:
        with patch.dict(os.environ, CLEAN_ENV):
            self.assertEqual(effective_reasoning_guard_seconds(240), 144.0)
            self.assertEqual(effective_reasoning_guard_seconds(300), 180.0)
            self.assertEqual(effective_reasoning_guard_seconds(100), 60.0)
            self.assertEqual(effective_reasoning_guard_seconds(240, 10), 10.0)
            self.assertLess(effective_reasoning_guard_seconds(240), 240)
            self.assertLess(effective_reasoning_guard_seconds(300), 300)
            self.assertEqual(effective_reasoning_guard_chars(16384), 48000)
            self.assertEqual(effective_reasoning_guard_chars(32768), 65536)
            self.assertEqual(effective_reasoning_guard_chars(49152), 80000)

        clock = FakeClock()
        steps = [
            (1.0, reasoning_line("a" * 100)),
            (150.0, reasoning_line("b" * 100)),
        ]
        opener = Mock()
        opener.open.return_value = TimedSseResponse(steps, clock)
        client = _isolated_calls(opener)
        spec = Model(
            provider="deepseek",
            model="deepseek-flash",
            api_base="https://api.deepseek.com/v1",
            api_key="ds-key",
            timeout_sec=240,
            stream_idle_timeout=600,
            max_attempts=1,
        )
        with patch.dict(os.environ, CLEAN_ENV), patch(
            "execution_plane.ai._monotonic", clock
        ):
            with self.assertRaises(OrchestratorError) as raised:
                client.call(spec, "Return JSON.", {})
        details = raised.exception.details
        self.assertEqual(details["reason"], "reasoning_runaway")
        self.assertFalse(details["reasoning_stalled"])
        self.assertEqual(details["reasoning_guard_seconds"], 144.0)
        self.assertEqual(details["timeout_seconds"], 240.0)
        # Triggered at ~150s: strictly before the 240s total timeout.
        self.assertLess(clock.now - 1000.0, 240.0)
        self.assertGreaterEqual(clock.now - 1000.0, 144.0)

    def test_body_too_large_is_machine_failure_and_calls_error_records_real_attempts(self) -> None:
        for code in ("ERR_EXEC_AI_PROVIDER", "ERR_EXEC_AI_RESPONSE"):
            for reason in ("body_too_large", "wire_limit_exceeded", "effective_body_too_large"):
                with self.subTest(code=code, reason=reason):
                    machine = classify_machine_failure(code, {"reason": reason}, None, "超限")
                    self.assertIsNotNone(machine)
                    self.assertEqual(machine["verdict"], VERDICT_NO_VERDICT)
                    self.assertEqual(machine["kind"], "transport")
        self.assertIsNone(
            classify_machine_failure(
                "ERR_EXEC_AI_RESPONSE", {"reason": "invalid_model_json"}, None, "非法 JSON"
            )
        )
        self.assertTrue(
            _circuit_failure_counts(
                OrchestratorError("ERR_EXEC_AI_RESPONSE", "x", {"reason": "body_too_large"})
            )
        )
        self.assertTrue(
            _circuit_failure_counts(
                OrchestratorError("ERR_EXEC_AI_PROVIDER", "x", {"reason": "wire_limit_exceeded"})
            )
        )
        self.assertFalse(
            _circuit_failure_counts(
                OrchestratorError("ERR_EXEC_AI_RESPONSE", "x", {"reason": "invalid_model_json"})
            )
        )

        sse = [
            reasoning_line("thinking..."),
            b'data: {"choices":[{"delta":{},"finish_reason":"length"}]}\n',
            b"data: [DONE]\n",
        ]
        opener = Mock()
        opener.open.return_value = SseResponse(sse)
        client = _isolated_calls(opener)
        spec = Model(
            provider="deepseek",
            model="deepseek-flash",
            api_base="https://api.deepseek.com/v1",
            api_key="ds-key",
            timeout_sec=240,
            max_attempts=3,
        )
        with patch.dict(os.environ, CLEAN_ENV):
            with self.assertRaises(OrchestratorError) as raised:
                client.call(spec, "Return JSON.", {})
        self.assertEqual(raised.exception.details["reason"], "output_truncated")
        self.assertEqual(raised.exception.details["attempts"], 1)
        self.assertEqual(opener.open.call_count, 1)
        self.assertIsNotNone(client.last_error)
        self.assertEqual(client.last_error["attempts"], 1)
        self.assertEqual(client.last_error["error_code"], "ERR_EXEC_AI_RESPONSE")
        self.assertEqual(client.last_error["model"], "deepseek-flash")


class ThinkingRetryCapabilityTests(unittest.TestCase):
    def setUp(self) -> None:
        reset_endpoint_param_caps()

    def tearDown(self) -> None:
        reset_endpoint_param_caps()

    @staticmethod
    def _deepseek_spec(max_attempts: int = 2) -> Model:
        return Model(
            provider="deepseek",
            model="deepseek-flash",
            api_base="https://api.deepseek.com/v1",
            api_key="ds-key",
            timeout_sec=240,
            max_attempts=max_attempts,
        )

    def test_first_and_retry_rounds_inject_verified_thinking_disable(self) -> None:
        first = SseResponse([reasoning_line("thinking..."), b"data: [DONE]\n"])
        second = SseResponse(
            [
                content_line(),
                b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n',
                b"data: [DONE]\n",
            ]
        )
        opener = Mock()
        opener.open.side_effect = [first, second]
        client = _isolated_calls(opener)
        with patch.dict(os.environ, CLEAN_ENV):
            result = client.call(self._deepseek_spec(2), "Return JSON.", {"task_id": "SYS-001"})
        self.assertEqual(result, {"ping": "ok"})
        self.assertEqual(opener.open.call_count, 2)
        payloads = [json.loads(call.args[0].data) for call in opener.open.call_args_list]
        first_text = json.dumps(payloads[0], ensure_ascii=False)
        second_text = json.dumps(payloads[1], ensure_ascii=False)
        # First round already disables thinking for the verified DeepSeek official endpoint
        # (slot reasoning_effort is empty), preventing the reasoning-runaway first call.
        self.assertEqual(payloads[0].get("thinking"), {"type": "disabled"})
        self.assertNotIn("reasoning_effort", payloads[0])
        self.assertNotIn(REASONING_RETRY_HINT_MARKER, first_text)
        # Retry round keeps the verified thinking-disable parameter + adds the compact hint.
        self.assertEqual(payloads[1].get("thinking"), {"type": "disabled"})
        self.assertNotIn("reasoning_effort", payloads[1])
        self.assertIn(REASONING_RETRY_HINT_MARKER, second_text)
        caps = get_endpoint_param_caps("deepseek", "https://api.deepseek.com/v1", "deepseek-flash")
        self.assertTrue(caps.get("thinking_disable_supported"))

    def test_400_on_thinking_param_strips_and_caches_negative_capability(self) -> None:
        url = "https://api.deepseek.com/v1/chat/completions"
        payloads: list[dict] = []
        phase = {"step": 0}
        good = [
            content_line(),
            b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n',
            b"data: [DONE]\n",
        ]
        only_reasoning = [reasoning_line("thinking..."), b"data: [DONE]\n"]

        def fake_open(request, timeout=None):
            body = json.loads(request.data.decode("utf-8"))
            payloads.append(body)
            phase["step"] += 1
            if phase["step"] == 1:
                return SseResponse(list(only_reasoning))
            if "thinking" in body:
                raise _http_400(url, "Unknown parameter: thinking")
            return SseResponse(list(good))

        opener = Mock()
        opener.open.side_effect = fake_open
        client = _isolated_calls(opener)
        with patch.dict(os.environ, CLEAN_ENV):
            result = client.call(self._deepseek_spec(2), "Return JSON.", {})
        self.assertEqual(result, {"ping": "ok"})
        self.assertEqual(len(payloads), 3)
        self.assertEqual(payloads[0].get("thinking"), {"type": "disabled"})
        self.assertEqual(payloads[1].get("thinking"), {"type": "disabled"})
        self.assertIn(REASONING_RETRY_HINT_MARKER, json.dumps(payloads[1], ensure_ascii=False))
        self.assertNotIn("thinking", payloads[2])
        caps = get_endpoint_param_caps("deepseek", "https://api.deepseek.com/v1", "deepseek-flash")
        self.assertTrue(caps.get("no_thinking_param"))
        self.assertTrue(caps.get("no_thinking"))

        # Subsequent call on the same endpoint honors cached negative capability:
        # retry round skips the thinking field entirely.
        payloads.clear()
        phase["step"] = 0
        opener2 = Mock()
        opener2.open.side_effect = fake_open
        client2 = _isolated_calls(opener2)
        with patch.dict(os.environ, CLEAN_ENV):
            result2 = client2.call(self._deepseek_spec(2), "Return JSON.", {})
        self.assertEqual(result2, {"ping": "ok"})
        self.assertEqual(len(payloads), 2)
        # Cached negative capability from the first call suppresses the field on all rounds.
        self.assertNotIn("thinking", payloads[0])
        self.assertNotIn("thinking", payloads[1])
        self.assertIn(REASONING_RETRY_HINT_MARKER, json.dumps(payloads[1], ensure_ascii=False))

    def test_magpie_retry_stays_on_verified_effort_path_without_thinking_field(self) -> None:
        first = SseResponse([reasoning_line("thinking..."), b"data: [DONE]\n"])
        second = SseResponse(
            [
                content_line(),
                b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n',
                b"data: [DONE]\n",
            ]
        )
        opener = Mock()
        opener.open.side_effect = [first, second]
        client = _isolated_calls(opener)
        spec = Model(
            provider="magpie",
            model="auto/deepseek-v4.1-flash",
            api_base="http://127.0.0.1:3425/v1",
            max_attempts=2,
        )
        with patch.dict(os.environ, CLEAN_ENV):
            result = client.call(spec, "Return JSON.", {})
        self.assertEqual(result, {"ping": "ok"})
        payloads = [json.loads(call.args[0].data) for call in opener.open.call_args_list]
        self.assertEqual(payloads[0].get("reasoning_effort"), "none")
        self.assertNotIn("thinking", payloads[0])
        self.assertEqual(payloads[1].get("reasoning_effort"), "none")
        self.assertNotIn("thinking", payloads[1])


if __name__ == "__main__":
    unittest.main()
