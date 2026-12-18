"""v6.4 第三层模型调用退避：429/5xx 重试、Retry-After 与默认重试预算。"""
from __future__ import annotations

import io
import json
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from execution_plane.ai import (
    Calls,
    Model,
    Producer,
    _parse_retry_after,
    _retry_delay_seconds,
)
from execution_plane.ai import Roster
from se_contracts.budget import BudgetGuard
from se_contracts.schemas import OrchestratorError


def _ok_response() -> io.BytesIO:
    body = {"choices": [{"finish_reason": "stop", "message": {"content": '{"ping":"ok"}'}}]}
    return io.BytesIO(json.dumps(body).encode())


def _http_error(code: int, retry_after: str | None = None) -> HTTPError:
    headers = {"Retry-After": retry_after} if retry_after is not None else {}
    return HTTPError("http://127.0.0.1:3425/v1/chat/completions", code, "gateway error", headers,
                     io.BytesIO(b"gateway error"))


def _spec(**extra) -> Model:
    values = dict(
        adapter="api", provider="compatible", model="test-model",
        api_base="https://gateway.example/v1", api_key="test-key",
        max_attempts=3, retry_backoff_sec=0, retry_max_backoff_sec=0,
        stream=False,
    )
    values.update(extra)
    return Model(**values)


class TestRetryBackoffPolicy(unittest.TestCase):
    def test_producer_defaults_to_three_attempts_and_total_qa_keeps_two(self):
        self.assertEqual(Producer(id="system", discipline="system").max_attempts, 3)
        roster = Roster.defaults()
        self.assertTrue(all(p.max_attempts == 3 for p in roster.producers))
        self.assertEqual(roster.total_qa.max_attempts, 2)
        self.assertEqual(Model().max_attempts, 1)  # generic roles keep explicit budgets

    def test_exponential_backoff_is_capped(self):
        spec = _spec(retry_backoff_sec=2.0, retry_max_backoff_sec=5.0)
        self.assertEqual(_retry_delay_seconds(spec, 1), 2.0)
        self.assertEqual(_retry_delay_seconds(spec, 2), 4.0)
        self.assertEqual(_retry_delay_seconds(spec, 3), 5.0)
        self.assertEqual(_retry_delay_seconds(spec, 1, _http_error(429, "0.25")), 2.0)
        self.assertEqual(_retry_delay_seconds(spec, 1, _http_error(429, "12")), 12.0)
        self.assertEqual(_retry_delay_seconds(spec, 1, _http_error(429, "999")), 120.0)
        self.assertEqual(_retry_delay_seconds(spec, 1, _http_error(429, "soon")), 2.0)
        self.assertIsNone(_parse_retry_after(_http_error(429, "-1")))
        self.assertIsNone(_parse_retry_after(TimeoutError("no headers")))

    def test_429_then_success_retries_without_sleeping_when_backoff_zero(self):
        opener = Mock()
        opener.open.side_effect = [_http_error(429), _ok_response()]
        client = Calls(BudgetGuard({}), opener=opener)
        with patch("execution_plane.ai.time.sleep") as sleep:
            self.assertEqual(client.call(_spec(), "Return JSON.", {}), {"ping": "ok"})
        self.assertEqual(opener.open.call_count, 2)
        sleep.assert_not_called()

    def test_retry_after_header_drives_the_wait(self):
        opener = Mock()
        opener.open.side_effect = [_http_error(429, "0.75"), _ok_response()]
        client = Calls(BudgetGuard({}), opener=opener)
        with patch("execution_plane.ai.time.sleep") as sleep:
            self.assertEqual(
                client.call(_spec(retry_backoff_sec=0.1), "Return JSON.", {}),
                {"ping": "ok"},
            )
        self.assertEqual(opener.open.call_count, 2)
        sleep.assert_called_once_with(0.75)

    def test_exhausted_429_attempts_surface_http_error(self):
        opener = Mock()
        opener.open.side_effect = [_http_error(429), _http_error(503), _http_error(500)]
        client = Calls(BudgetGuard({}), opener=opener)
        with patch("execution_plane.ai.time.sleep"):
            with self.assertRaises(OrchestratorError) as raised:
                client.call(_spec(), "Return JSON.", {})
        self.assertEqual(opener.open.call_count, 3)
        self.assertEqual(raised.exception.code, "ERR_EXEC_AI_PROVIDER")
        self.assertEqual(raised.exception.details["upstream_status"], 500)
        self.assertEqual(raised.exception.details["attempts"], 3)

    def test_transport_retry_uses_backoff_and_recovers(self):
        opener = Mock()
        opener.open.side_effect = [TimeoutError("timed out"), _ok_response()]
        client = Calls(BudgetGuard({}), opener=opener)
        spec = _spec(retry_backoff_sec=0.5, max_attempts=2, timeout_sec=5)
        with patch("execution_plane.ai.time.sleep") as sleep:
            self.assertEqual(client.call(spec, "Return JSON.", {}), {"ping": "ok"})
        self.assertEqual(opener.open.call_count, 2)
        sleep.assert_called_once_with(0.5)


if __name__ == "__main__":
    unittest.main()
