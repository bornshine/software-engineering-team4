"""R-05 可控 HTTP 故障契约：真实回环 HTTP 端点 + 真实 urllib 调用路径。

本模块不使用 ``unittest.mock`` 替换 opener 或 sleep：它启动真实的
``ThreadingHTTPServer``，通过 :class:`execution_plane.ai.Calls` 的默认 opener
（未注入）向 ``http://127.0.0.1:<port>/v1/chat/completions`` 发真实请求，由端点按
脚本依次返回 429（数字秒 / HTTP-date ``Retry-After``）、5xx、超时、连接断开与
200，并用**服务端实际收到的请求序列**和**客户端墙钟**核对：

* 实际请求次数、顺序与路径（没有替身计数）；
* 数字秒 ``Retry-After`` 驱动真实等待、HTTP-date 换算为剩余等待；
* 非法 / 已过期 ``Retry-After`` 回退到本地指数退避（文档约定降级）；
* 429 / 5xx / 超时 / 断开的恢复与耗尽（不再多发请求、错误码与 attempts 正确）。

运行::

    python -B -m unittest -v tests.test_v65_http_fault_contract

设置环境变量 ``R05_HTTP_EVIDENCE_JSON=<path>`` 时，每个场景的原始观测（端点收到
的请求、状态码、请求间隔、客户端耗时、结果/错误、非敏感配置）会写入该 JSON；
默认不写文件。测试只访问 127.0.0.1 的临时端口，不依赖外网，也不包含真实凭据。
"""
from __future__ import annotations

from datetime import datetime, timezone
from email.utils import formatdate
import io
import json
import math
import os
from pathlib import Path
import threading
import time
import traceback
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError

from execution_plane.ai import (
    MAX_RETRY_AFTER_SECONDS,
    Calls,
    Model,
    ModelCircuitBreaker,
    Producer,
    _parse_retry_after,
    _retry_delay_seconds,
)
from se_contracts.budget import BudgetGuard
from se_contracts.schemas import OrchestratorError

EVIDENCE_ENV = "R05_HTTP_EVIDENCE_JSON"
EVIDENCE: list[dict] = []


def _ok_body(content: str = '{"ping":"ok"}') -> dict:
    """Minimal OpenAI-compatible chat completion body (with usage for cost accounting)."""
    return {
        "id": "chatcmpl-r05-loopback",
        "object": "chat.completion",
        "created": 1766000000,
        "model": "r05-loopback",
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": content},
            }
        ],
        "usage": {"prompt_tokens": 11, "completion_tokens": 4, "total_tokens": 15},
    }


def _http_error(code: int, retry_after: str | None = None) -> HTTPError:
    headers = {"Retry-After": retry_after} if retry_after is not None else {}
    return HTTPError(
        "http://127.0.0.1:1/v1/chat/completions",
        code,
        "scripted gateway error",
        headers,
        io.BytesIO(b""),
    )


def _parse(code: int, retry_after: str | None):
    """Parse a synthetic ``Retry-After`` and close its body (no tempfile warning)."""
    error = _http_error(code, retry_after)
    try:
        return _parse_retry_after(error)
    finally:
        error.close()


def _delay(spec: Model, attempt: int, code: int, retry_after: str | None) -> float:
    error = _http_error(code, retry_after)
    try:
        return _retry_delay_seconds(spec, attempt, error)
    finally:
        error.close()


class _FaultHandler(BaseHTTPRequestHandler):
    """One scripted response per POST; every request is recorded before responding."""

    protocol_version = "HTTP/1.0"
    server_version = "R05FaultEndpoint/1.0"

    def log_message(self, format, *args):  # noqa: A002 - silence default stderr access log
        return

    def do_POST(self):  # noqa: N802 - BaseHTTPRequestHandler API
        server: _FaultServer = self.server  # type: ignore[assignment]
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            body = {}
        with server.lock:
            server._seq += 1
            seq = server._seq
            action = server.actions.pop(0) if server.actions else {"kind": "ok"}
            record = {
                "seq": seq,
                "method": self.command,
                "path": self.path,
                "arrived_monotonic": time.monotonic(),
                "arrived_epoch": time.time(),
                "content_length": length,
                "request_model": body.get("model") if isinstance(body, dict) else None,
                "stream": bool(body.get("stream")) if isinstance(body, dict) else None,
                "has_authorization": bool(self.headers.get("Authorization")),
                "response_status": None,
                "scripted_delay_sec": float(action.get("delay_sec") or 0.0),
                "response_retry_after": None,
                "client_closed_before_response": False,
            }
            server.requests.append(record)

        if action["kind"] == "disconnect":
            # Produce a real transport failure: EOF before any status line.
            record["scripted"] = "disconnect_without_response"
            self.close_connection = True
            try:
                self.connection.shutdown(2)  # socket.SHUT_RDWR
            except OSError:
                pass
            return

        delay = record["scripted_delay_sec"]
        if delay > 0:
            time.sleep(delay)

        if action["kind"] == "status":
            status = int(action["status"])
            headers = dict(action.get("headers") or {})
            body = action.get("body") or {"error": {"message": f"scripted HTTP {status}"}}
        else:
            status = 200
            headers = {}
            body = action.get("body") or _ok_body()

        raw_out = json.dumps(body, ensure_ascii=False).encode("utf-8")
        with server.lock:
            record["response_status"] = status
            record["response_retry_after"] = headers.get("Retry-After")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw_out)))
            for key, value in headers.items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(raw_out)
            self.wfile.flush()
        except OSError:
            # Expected when the client already timed out / disconnected.
            with server.lock:
                record["client_closed_before_response"] = True


class _FaultServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, actions: list[dict]):
        self.actions = [dict(action) for action in actions]
        self.requests: list[dict] = []
        self.handler_errors: list[str] = []
        self.lock = threading.Lock()
        self._seq = 0
        super().__init__(("127.0.0.1", 0), _FaultHandler)
        self._thread = threading.Thread(
            target=self.serve_forever,
            kwargs={"poll_interval": 0.02},
            name="r05-fault-http",
            daemon=True,
        )

    @property
    def base_url(self) -> str:
        host, port = self.server_address[:2]
        return f"http://{host}:{port}/v1"

    def start(self) -> "_FaultServer":
        self._thread.start()
        return self

    def stop(self) -> None:
        self.shutdown()
        self.server_close()
        self._thread.join(timeout=3.0)

    def handle_error(self, request, client_address) -> None:
        # A client that timed out closes the socket; the late write failure is
        # expected and must not spam stderr. Keep a short trace for evidence.
        with self.lock:
            self.handler_errors.append(traceback.format_exc(limit=2))


def _model(**overrides) -> Model:
    values = dict(
        adapter="api",
        provider="compatible",
        model="r05-loopback",
        api_base="http://127.0.0.1:1/v1",
        api_key="r05-fake-local-key",
        max_attempts=2,
        retry_backoff_sec=0.0,
        retry_max_backoff_sec=0.0,
        timeout_sec=5,
        stream=False,
    )
    values.update(overrides)
    return Model(**values)


def _producer(**overrides) -> Producer:
    values = dict(
        id="system",
        discipline="system",
        adapter="api",
        provider="compatible",
        model="r05-loopback",
        api_base="http://127.0.0.1:1/v1",
        api_key="r05-fake-local-key",
        max_attempts=3,
        retry_backoff_sec=0.0,
        retry_max_backoff_sec=0.0,
        timeout_sec=5,
        stream=False,
    )
    values.update(overrides)
    return Producer(**values)


def _flush_evidence() -> None:
    path = os.environ.get(EVIDENCE_ENV)
    if not path:
        return
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "suite": __name__,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "scenarios": EVIDENCE,
    }
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


class TestHttpFaultContract(unittest.TestCase):
    """Fault matrix against a loopback endpoint reached through the production Calls path."""

    # -- evidence plumbing -------------------------------------------------
    def _record(self, scenario, server, *, calls, spec, elapsed, result, error, extra=None):
        requests = list(server.requests)
        first = requests[0]["arrived_monotonic"] if requests else 0.0
        entry = {
            "scenario": scenario,
            "elapsed_seconds": round(elapsed, 4),
            "client": {
                "calls_count": calls.count,
                "cost_usd": calls.cost,
                "last_model_used": calls.last_model_used,
                "last_used_fallback": calls.last_used_fallback,
                "last_error_code": (calls.last_error or {}).get("error_code"),
            },
            "config": {
                "role": "producer" if isinstance(spec, Producer) else "model",
                "provider": spec.provider,
                "adapter": spec.adapter,
                "model": spec.model,
                "max_attempts": spec.max_attempts,
                "retry_backoff_sec": spec.retry_backoff_sec,
                "retry_max_backoff_sec": spec.retry_max_backoff_sec,
                "timeout_sec": spec.timeout_sec,
                "stream": spec.stream,
            },
            "endpoint": {
                "request_count": len(requests),
                "requests": [
                    {
                        "seq": r["seq"],
                        "method": r["method"],
                        "path": r["path"],
                        "arrived_in_seconds": round(r["arrived_monotonic"] - first, 4),
                        "request_model": r["request_model"],
                        "stream": r["stream"],
                        "has_authorization": r["has_authorization"],
                        "scripted": r.get("scripted"),
                        "scripted_delay_sec": r["scripted_delay_sec"],
                        "response_status": r["response_status"],
                        "response_retry_after": r["response_retry_after"],
                        "client_closed_before_response": r["client_closed_before_response"],
                    }
                    for r in requests
                ],
                "inter_request_gaps_seconds": [
                    round(b["arrived_monotonic"] - a["arrived_monotonic"], 4)
                    for a, b in zip(requests, requests[1:])
                ],
                "handler_error_count": len(server.handler_errors),
            },
            "result": result,
            "error": None
            if error is None
            else {
                "type": type(error).__name__,
                "code": getattr(error, "code", None),
                "message": getattr(error, "message", str(error)),
                "details": getattr(error, "details", None),
            },
        }
        if extra:
            entry.update(extra)
        EVIDENCE.append(entry)
        _flush_evidence()

    def _server(self, actions: list[dict]) -> _FaultServer:
        server = _FaultServer(actions).start()
        self.addCleanup(server.stop)
        return server

    def _invoke(self, scenario, server, calls, spec, *, extra=None):
        started = time.monotonic()
        result = error = None
        try:
            result = calls.call(spec, "Return one JSON object.", {"canary": "r05"})
        except Exception as exc:  # noqa: BLE001 - evidence must capture failures
            error = exc
        elapsed = time.monotonic() - started
        self._record(
            scenario,
            server,
            calls=calls,
            spec=spec,
            elapsed=elapsed,
            result=result,
            error=error,
            extra=extra,
        )
        return result, error, elapsed

    @staticmethod
    def _gap(server: _FaultServer, index: int = 0) -> float:
        return server.requests[index + 1]["arrived_monotonic"] - server.requests[index]["arrived_monotonic"]

    # -- Retry-After parsing policy (no network, no sleep) -----------------
    def test_retry_after_parser_supports_numeric_and_http_date(self):
        now = time.time()
        self.assertEqual(_parse(429, "1.5"), 1.5)
        self.assertEqual(_parse(429, "0"), 0.0)
        self.assertIsNone(_parse(429, "-1"))
        self.assertIsNone(_parse(429, "nan"))
        self.assertIsNone(_parse(429, "not-a-date"))
        self.assertIsNone(_parse(429, "Wed, 99 Foo 9999 99:99:99 GMT"))

        future_header = formatdate(now + 5.0, usegmt=True)
        parsed = _parse(429, future_header)
        self.assertIsNotNone(parsed)
        self.assertGreater(parsed, 2.0)
        self.assertLessEqual(parsed, 5.5)

        past_header = formatdate(now - 60.0, usegmt=True)
        self.assertEqual(_parse(429, past_header), 0.0)
        missing = _http_error(429, None)
        try:
            self.assertIsNone(_parse_retry_after(missing))
        finally:
            missing.close()

        spec = _model(retry_backoff_sec=0.1, retry_max_backoff_sec=0.5)
        # HTTP-date in the future is honored (and capped like delta-seconds).
        far_header = formatdate(now + 10_000.0, usegmt=True)
        self.assertEqual(_delay(spec, 1, 429, far_header), MAX_RETRY_AFTER_SECONDS)
        # A past HTTP-date means "retry now": only the local backoff applies.
        self.assertEqual(_delay(spec, 1, 429, past_header), 0.1)
        # Malformed / missing Retry-After falls back to local exponential backoff.
        self.assertEqual(_delay(spec, 1, 429, "not-a-date"), 0.1)
        self.assertEqual(_delay(spec, 2, 429, "not-a-date"), 0.2)
        self.assertEqual(_delay(spec, 1, 429, "0"), 0.1)
        # A small future HTTP-date overrides a shorter local backoff.
        small_header = formatdate(now + 3.0, usegmt=True)
        delay = _delay(spec, 1, 429, small_header)
        self.assertGreaterEqual(delay, 1.0)
        self.assertLessEqual(delay, 3.5)

    # -- recovery ----------------------------------------------------------
    def test_429_numeric_retry_after_recovers_on_real_http(self):
        server = self._server(
            [
                {"kind": "status", "status": 429, "headers": {"Retry-After": "1"}},
                {"kind": "ok"},
            ]
        )
        spec = _producer(
            api_base=server.base_url,
            max_attempts=3,
            retry_backoff_sec=0.0,
            retry_max_backoff_sec=0.0,
            timeout_sec=5,
        )
        calls = Calls(BudgetGuard({}), circuit_breaker=ModelCircuitBreaker())
        result, error, elapsed = self._invoke(
            "429_numeric_retry_after_then_200",
            server,
            calls,
            spec,
            extra={"retry_after_header": "1", "expected_delay_seconds": 1.0},
        )
        self.assertIsNone(error)
        self.assertEqual(result, {"ping": "ok"})
        self.assertEqual(calls.count, 2)
        self.assertEqual(len(server.requests), 2)
        self.assertEqual([r["response_status"] for r in server.requests], [429, 200])
        self.assertTrue(
            all(r["method"] == "POST" and r["path"] == "/v1/chat/completions" for r in server.requests)
        )
        self.assertTrue(all(r["has_authorization"] for r in server.requests))
        self.assertEqual([r["request_model"] for r in server.requests], ["r05-loopback", "r05-loopback"])
        self.assertTrue(all(r["response_retry_after"] in (None, "1") for r in server.requests))
        gap = self._gap(server)
        self.assertGreaterEqual(gap, 0.85, "numeric Retry-After=1 must drive a real ~1s wait")
        self.assertLess(gap, 3.0)
        self.assertGreaterEqual(elapsed, 0.85)
        self.assertGreater(calls.cost, 0.0, "usage from the real 200 body must be accounted")

    def test_5xx_recovers_after_local_exponential_backoff(self):
        server = self._server([{"kind": "status", "status": 503}, {"kind": "ok"}])
        spec = _producer(
            api_base=server.base_url,
            max_attempts=3,
            retry_backoff_sec=0.25,
            retry_max_backoff_sec=1.0,
            timeout_sec=5,
        )
        calls = Calls(BudgetGuard({}), circuit_breaker=ModelCircuitBreaker())
        result, error, elapsed = self._invoke(
            "503_then_200_local_backoff",
            server,
            calls,
            spec,
            extra={"expected_delay_seconds": 0.25},
        )
        self.assertIsNone(error)
        self.assertEqual(result, {"ping": "ok"})
        self.assertEqual(calls.count, 2)
        self.assertEqual(len(server.requests), 2)
        self.assertEqual([r["response_status"] for r in server.requests], [503, 200])
        gap = self._gap(server)
        self.assertGreaterEqual(gap, 0.2, "local retry_backoff_sec=0.25 must be slept")
        self.assertLess(gap, 1.5)
        self.assertGreaterEqual(elapsed, 0.2)

    def test_timeout_recovers_after_real_read_timeout(self):
        server = self._server([{"kind": "ok", "delay_sec": 1.5}, {"kind": "ok"}])
        spec = _model(
            api_base=server.base_url,
            max_attempts=2,
            retry_backoff_sec=0.1,
            retry_max_backoff_sec=0.5,
            timeout_sec=1,
        )
        calls = Calls(BudgetGuard({}), circuit_breaker=ModelCircuitBreaker())
        result, error, elapsed = self._invoke(
            "read_timeout_then_200",
            server,
            calls,
            spec,
            extra={"expected_timeout_seconds": 1.0, "local_backoff_seconds": 0.1},
        )
        self.assertIsNone(error)
        self.assertEqual(result, {"ping": "ok"})
        self.assertEqual(calls.count, 2)
        self.assertEqual(len(server.requests), 2)
        self.assertEqual(server.requests[0]["scripted_delay_sec"], 1.5)
        self.assertEqual(server.requests[1]["response_status"], 200)
        gap = self._gap(server)
        self.assertGreaterEqual(gap, 1.05, "first attempt must hit the real 1s socket timeout")
        self.assertLess(gap, 3.5)
        self.assertGreaterEqual(elapsed, 1.05)

    def test_disconnect_recovers_after_peer_closes_without_response(self):
        server = self._server([{"kind": "disconnect"}, {"kind": "ok"}])
        spec = _model(
            api_base=server.base_url,
            max_attempts=2,
            retry_backoff_sec=0.1,
            retry_max_backoff_sec=0.5,
            timeout_sec=5,
        )
        calls = Calls(BudgetGuard({}), circuit_breaker=ModelCircuitBreaker())
        result, error, elapsed = self._invoke(
            "peer_disconnect_then_200",
            server,
            calls,
            spec,
            extra={"expected_delay_seconds": 0.1},
        )
        self.assertIsNone(error)
        self.assertEqual(result, {"ping": "ok"})
        self.assertEqual(calls.count, 2)
        self.assertEqual(len(server.requests), 2)
        self.assertEqual(server.requests[0]["scripted"], "disconnect_without_response")
        self.assertIsNone(server.requests[0]["response_status"])
        self.assertEqual(server.requests[1]["response_status"], 200)
        gap = self._gap(server)
        self.assertGreaterEqual(gap, 0.07)
        self.assertLess(gap, 1.5)
        self.assertGreaterEqual(elapsed, 0.07)

    def test_http_date_retry_after_waits_remaining_seconds(self):
        target_epoch = float(math.ceil(time.time()) + 1)
        header = formatdate(target_epoch, usegmt=True)
        server = self._server(
            [
                {"kind": "status", "status": 429, "headers": {"Retry-After": header}},
                {"kind": "ok"},
            ]
        )
        spec = _model(
            api_base=server.base_url,
            max_attempts=2,
            retry_backoff_sec=0.05,
            retry_max_backoff_sec=1.0,
            timeout_sec=5,
        )
        calls = Calls(BudgetGuard({}), circuit_breaker=ModelCircuitBreaker())
        result, error, elapsed = self._invoke(
            "429_http_date_then_200",
            server,
            calls,
            spec,
            extra={"retry_after_header": header, "retry_at_epoch": target_epoch},
        )
        self.assertIsNone(error)
        self.assertEqual(result, {"ping": "ok"})
        self.assertEqual(calls.count, 2)
        self.assertEqual(len(server.requests), 2)
        self.assertEqual([r["response_status"] for r in server.requests], [429, 200])
        self.assertEqual(server.requests[0]["response_retry_after"], header)
        expected_wait = target_epoch - server.requests[0]["arrived_epoch"]
        gap = self._gap(server)
        self.assertGreater(expected_wait, 0.7, "test must exercise a meaningful HTTP-date wait")
        self.assertGreaterEqual(
            gap, expected_wait - 0.25, "HTTP-date must be converted to the remaining wait, not ignored"
        )
        self.assertLess(gap, expected_wait + 1.0, "HTTP-date wait must not stack the local backoff on top")
        self.assertGreaterEqual(elapsed, expected_wait - 0.25)
        self.assertLess(elapsed, expected_wait + 1.5)

    def test_invalid_retry_after_falls_back_to_local_backoff(self):
        server = self._server(
            [
                {"kind": "status", "status": 429, "headers": {"Retry-After": "not-a-date"}},
                {"kind": "ok"},
            ]
        )
        spec = _model(
            api_base=server.base_url,
            max_attempts=2,
            retry_backoff_sec=0.2,
            retry_max_backoff_sec=1.0,
            timeout_sec=5,
        )
        calls = Calls(BudgetGuard({}), circuit_breaker=ModelCircuitBreaker())
        result, error, elapsed = self._invoke(
            "429_invalid_retry_after_fallback",
            server,
            calls,
            spec,
            extra={"retry_after_header": "not-a-date", "expected_delay_seconds": 0.2},
        )
        self.assertIsNone(error)
        self.assertEqual(result, {"ping": "ok"})
        self.assertEqual(calls.count, 2)
        self.assertEqual(len(server.requests), 2)
        self.assertEqual(server.requests[0]["response_retry_after"], "not-a-date")
        gap = self._gap(server)
        self.assertGreaterEqual(gap, 0.15)
        self.assertLess(gap, 1.2, "malformed Retry-After must degrade to local backoff, not hang")
        self.assertGreaterEqual(elapsed, 0.15)

    def test_past_http_date_falls_back_to_local_backoff(self):
        header = formatdate(time.time() - 60.0, usegmt=True)
        server = self._server(
            [
                {"kind": "status", "status": 429, "headers": {"Retry-After": header}},
                {"kind": "ok"},
            ]
        )
        spec = _model(
            api_base=server.base_url,
            max_attempts=2,
            retry_backoff_sec=0.2,
            retry_max_backoff_sec=1.0,
            timeout_sec=5,
        )
        calls = Calls(BudgetGuard({}), circuit_breaker=ModelCircuitBreaker())
        result, error, elapsed = self._invoke(
            "429_past_http_date_fallback",
            server,
            calls,
            spec,
            extra={"retry_after_header": header, "expected_delay_seconds": 0.2},
        )
        self.assertIsNone(error)
        self.assertEqual(result, {"ping": "ok"})
        self.assertEqual(calls.count, 2)
        self.assertEqual(len(server.requests), 2)
        self.assertEqual(server.requests[0]["response_retry_after"], header)
        gap = self._gap(server)
        self.assertGreaterEqual(gap, 0.15)
        self.assertLess(gap, 1.2, "a past HTTP-date means retry now, so only local backoff applies")
        self.assertGreaterEqual(elapsed, 0.15)

    # -- exhaustion --------------------------------------------------------
    def test_exhausted_429_5xx_stops_after_three_real_requests(self):
        server = self._server(
            [
                {"kind": "status", "status": 429, "headers": {"Retry-After": "1"}},
                {"kind": "status", "status": 503},
                {"kind": "status", "status": 500},
            ]
        )
        spec = _producer(
            api_base=server.base_url,
            max_attempts=3,
            retry_backoff_sec=0.1,
            retry_max_backoff_sec=1.0,
            timeout_sec=5,
        )
        calls = Calls(BudgetGuard({}), circuit_breaker=ModelCircuitBreaker())
        result, error, elapsed = self._invoke(
            "exhausted_429_503_500",
            server,
            calls,
            spec,
            extra={"expected_delays_seconds": [1.0, 0.2]},
        )
        self.assertIsNone(result)
        self.assertIsInstance(error, OrchestratorError)
        self.assertEqual(error.code, "ERR_EXEC_AI_PROVIDER")
        self.assertEqual(error.details["reason"], "http_error")
        self.assertEqual(error.details["upstream_status"], 500)
        self.assertEqual(error.details["attempts"], 3)
        self.assertEqual(error.details["model"], "r05-loopback")
        self.assertEqual(calls.count, 3)
        self.assertEqual(len(server.requests), 3)
        self.assertEqual([r["response_status"] for r in server.requests], [429, 503, 500])
        self.assertEqual(calls.last_error["error_code"], "ERR_EXEC_AI_PROVIDER")
        self.assertEqual(calls.last_error["attempts"], 3)
        gaps = [
            b["arrived_monotonic"] - a["arrived_monotonic"]
            for a, b in zip(server.requests, server.requests[1:])
        ]
        self.assertGreaterEqual(gaps[0], 0.85, "first gap honors Retry-After: 1")
        self.assertGreaterEqual(gaps[1], 0.18, "second gap honors 0.1*2**1 exponential backoff")
        self.assertGreaterEqual(elapsed, 1.05)
        self.assertLess(elapsed, 5.0)
        # No extra request after exhaustion: wait past the last backoff and re-check.
        time.sleep(0.35)
        self.assertEqual(len(server.requests), 3, "exhausted call must not keep retrying in the background")
        self.assertEqual(calls.count, 3)

    def test_exhausted_timeouts_stop_after_two_real_requests(self):
        server = self._server(
            [{"kind": "ok", "delay_sec": 1.5}, {"kind": "ok", "delay_sec": 1.5}]
        )
        spec = _model(
            api_base=server.base_url,
            max_attempts=2,
            retry_backoff_sec=0.05,
            retry_max_backoff_sec=0.2,
            timeout_sec=1,
        )
        calls = Calls(BudgetGuard({}), circuit_breaker=ModelCircuitBreaker())
        result, error, elapsed = self._invoke(
            "exhausted_two_timeouts",
            server,
            calls,
            spec,
            extra={"expected_timeout_seconds": 1.0, "local_backoff_seconds": 0.05},
        )
        self.assertIsNone(result)
        self.assertIsInstance(error, OrchestratorError)
        self.assertEqual(error.code, "ERR_EXEC_AI_PROVIDER")
        self.assertEqual(error.details["reason"], "timeout")
        self.assertEqual(error.details["attempts"], 2)
        self.assertEqual(error.details["model"], "r05-loopback")
        self.assertEqual(calls.count, 2)
        self.assertEqual(len(server.requests), 2)
        self.assertEqual(
            [r["scripted_delay_sec"] for r in server.requests], [1.5, 1.5]
        )
        gap = self._gap(server)
        self.assertGreaterEqual(gap, 1.0)
        self.assertLess(gap, 3.0)
        self.assertGreaterEqual(elapsed, 2.0, "two 1s read timeouts plus backoff must elapse")
        self.assertLess(elapsed, 6.0)
        time.sleep(0.25)
        self.assertEqual(len(server.requests), 2)
        self.assertEqual(calls.count, 2)


if __name__ == "__main__":
    unittest.main()
