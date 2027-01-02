"""ApiRuntimeAdapter openai_compat 流式（SSE）支持的单测。

覆盖：
1. SSE 逐块拼接 delta.content + finish_reason 捕获；
2. 服务端忽略 stream 直接返回普通 JSON 的兼容路径；
3. 服务端 400 报 stream 不支持时的降级重试（去掉 stream 重建请求）。
"""
from __future__ import annotations

import io
import json
import unittest
import urllib.error
from email.message import Message
from unittest import mock

from deliberation.adapters import api_adapter
from deliberation.adapters.api_adapter import ApiRuntimeAdapter
from se_llm.http_client import reset_endpoint_param_caps


def _make_adapter() -> ApiRuntimeAdapter:
    return ApiRuntimeAdapter(
        "tester",
        provider="openai",
        model="qwen-plus",
        api_base="https://dashscope.aliyuncs.com/compatible-mode/v1",
        api_key="sk-test",
        backoff_base_sec=0.0,
    )


class _FakeResp:
    """模拟 urllib 响应对象：支持 with 协议、read() 和 headers。"""

    def __init__(self, body: bytes, content_type: str = "application/json"):
        self._body = body
        msg = Message()
        msg["Content-Type"] = content_type
        self.headers = msg

    def read(self, size) -> bytes:
        chunk, self._body = self._body[:size], self._body[size:]
        return chunk

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _sse_chunk(content: str = "", finish_reason=None) -> str:
    choice = {"index": 0, "delta": {}, "finish_reason": finish_reason}
    if content:
        choice["delta"]["content"] = content
    return f"data: {json.dumps({'choices': [choice]}, ensure_ascii=False)}\n\n"


class TestStreamSupport(unittest.TestCase):
    def setUp(self) -> None:
        reset_endpoint_param_caps()

    def tearDown(self) -> None:
        reset_endpoint_param_caps()

    def test_request_body_includes_stream_by_default(self):
        adapter = _make_adapter()
        req, protocol = adapter._build_http_request("sk-test", "step2", "sys", {"a": 1})
        self.assertEqual(protocol, "openai_compat")
        payload = json.loads(req.data.decode("utf-8"))
        self.assertIs(payload.get("stream"), True)

    def test_sse_content_stitching(self):
        adapter = _make_adapter()
        sse_body = (
            _sse_chunk('{"result": ')
            + _sse_chunk('"你好')
            + _sse_chunk('世界"}', finish_reason="stop")
            + "data: [DONE]\n\n"
        ).encode("utf-8")
        resp = _FakeResp(sse_body, "text/event-stream")
        with mock.patch.object(api_adapter, "_open_http_request", return_value=resp):
            out = adapter.invoke("step2", "sys", {"a": 1})
        self.assertTrue(out.ok, out.error_message)
        self.assertEqual(out.raw_text, '{"result": "你好世界"}')
        self.assertEqual(out.payload.get("result"), "你好世界")

    def test_sse_finish_reason_length_triggers_max_tokens_retry(self):
        adapter = _make_adapter()
        sse_len = (
            _sse_chunk('{"result": "截断')
            + _sse_chunk("", finish_reason="length")
            + "data: [DONE]\n\n"
        ).encode("utf-8")
        sse_ok = (
            _sse_chunk('{"result": "完整"}', finish_reason="stop")
            + "data: [DONE]\n\n"
        ).encode("utf-8")
        responses = iter([
            _FakeResp(sse_len, "text/event-stream"),
            _FakeResp(sse_ok, "text/event-stream"),
        ])
        with mock.patch.object(api_adapter, "_open_http_request", side_effect=lambda req, *, timeout: next(responses)):
            out = adapter.invoke("step2", "sys", {"a": 1})
        self.assertTrue(out.ok, out.error_message)
        self.assertEqual(out.payload.get("result"), "完整")
        self.assertEqual(out.calls_used, 2)

    def test_empty_200_content_is_retried_as_transport_failure(self):
        """网关 200 但正文为空（如 reasoning-only）不得当 JSON 格式错直接失败。"""
        adapter = _make_adapter()
        empty = (
            _sse_chunk("", finish_reason="stop") + "data: [DONE]\n\n"
        ).encode("utf-8")
        ok = (
            _sse_chunk('{"result": "重试成功"}', finish_reason="stop")
            + "data: [DONE]\n\n"
        ).encode("utf-8")
        responses = iter([
            _FakeResp(empty, "text/event-stream"),
            _FakeResp(ok, "text/event-stream"),
        ])
        with mock.patch.object(api_adapter, "_open_http_request", side_effect=lambda req, *, timeout: next(responses)):
            out = adapter.invoke("step2", "sys", {"a": 1}, max_attempts=2)
        self.assertTrue(out.ok, out.error_message)
        self.assertEqual(out.payload.get("result"), "重试成功")
        self.assertEqual(out.calls_used, 2)

    def test_plain_json_fallback_when_server_ignores_stream(self):
        """服务端忽略 stream 参数、返回普通 JSON（Content-Type 非 SSE）时按原路径解析。"""
        adapter = _make_adapter()
        body = json.dumps(
            {"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": '{"ok": 1}'}}]},
            ensure_ascii=False,
        ).encode("utf-8")
        resp = _FakeResp(body, "application/json")
        with mock.patch.object(api_adapter, "_open_http_request", return_value=resp):
            out = adapter.invoke("step2", "sys", {"a": 1})
        self.assertTrue(out.ok, out.error_message)
        self.assertEqual(out.payload.get("ok"), 1)

    def test_sse_parsed_even_if_content_type_mislabeled_but_body_is_sse(self):
        """Content-Type 未标 SSE 但首字节不是 '{'（实为 SSE 流）时仍按 SSE 解析。"""
        adapter = _make_adapter()
        sse_body = (_sse_chunk('{"x": 2}', finish_reason="stop") + "data: [DONE]\n\n").encode("utf-8")
        resp = _FakeResp(sse_body, "application/octet-stream")
        with mock.patch.object(api_adapter, "_open_http_request", return_value=resp):
            out = adapter.invoke("step2", "sys", {"a": 1})
        self.assertTrue(out.ok, out.error_message)
        self.assertEqual(out.payload.get("x"), 2)

    def test_400_stream_unsupported_degrades_to_non_stream(self):
        """400 且 detail 提到 stream/unsupported 时去掉 stream 重建请求重试。"""
        adapter = _make_adapter()
        err_detail = b'{"error": {"message": "stream is unsupported by this endpoint"}}'
        http_err = urllib.error.HTTPError(
            "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
            400,
            "Bad Request",
            Message(),
            io.BytesIO(err_detail),
        )
        ok_body = json.dumps(
            {"choices": [{"finish_reason": "stop", "message": {"content": '{"degraded": true}'}}]}
        ).encode("utf-8")
        seen_payloads = []

        def fake_open(req, *, timeout):
            seen_payloads.append(json.loads(req.data.decode("utf-8")))
            if len(seen_payloads) == 1:
                raise http_err
            return _FakeResp(ok_body, "application/json")

        with mock.patch.object(api_adapter, "_open_http_request", side_effect=fake_open):
            out = adapter.invoke("step2", "sys", {"a": 1})
        self.assertTrue(out.ok, out.error_message)
        self.assertEqual(out.calls_used, 2)
        self.assertIs(seen_payloads[0].get("stream"), True)
        self.assertNotIn("stream", seen_payloads[1])
        self.assertEqual(out.payload.get("degraded"), True)

    def test_google_and_anthropic_native_unaffected(self):
        adapter = ApiRuntimeAdapter("t", provider="google", model="gemini-2.0-flash", api_key="k")
        req, protocol = adapter._build_http_request("k", "step2", "sys", {"a": 1})
        self.assertEqual(protocol, "google_native")
        self.assertNotIn(b"stream", req.data)

        adapter2 = ApiRuntimeAdapter("t", provider="anthropic", model="claude-sonnet", api_key="k")
        req2, protocol2 = adapter2._build_http_request("k", "step2", "sys", {"a": 1})
        self.assertEqual(protocol2, "anthropic_native")
        self.assertNotIn(b"stream", req2.data)

    def test_local_gateway_sends_reasoning_effort_none_and_strips_on_400(self):
        adapter = ApiRuntimeAdapter(
            "specialist:narrative",
            provider="compatible",
            model="opencode-go/qwen3.8-max",
            api_base="http://127.0.0.1:3425/v1",
            api_key="magpie",
            backoff_base_sec=0.0,
        )
        err_detail = b'{"error": {"message": "unsupported parameter: reasoning_effort"}}'
        http_err = urllib.error.HTTPError(
            "http://127.0.0.1:3425/v1/chat/completions",
            400,
            "Bad Request",
            Message(),
            io.BytesIO(err_detail),
        )
        ok_body = json.dumps(
            {"choices": [{"finish_reason": "stop", "message": {"content": '{"ok": true}'}}]}
        ).encode("utf-8")
        seen_payloads = []

        def fake_open(req, *, timeout):
            seen_payloads.append(json.loads(req.data.decode("utf-8")))
            if len(seen_payloads) == 1:
                raise http_err
            return _FakeResp(ok_body, "application/json")

        with mock.patch.object(api_adapter, "_open_http_request", side_effect=fake_open):
            out = adapter.invoke("step3_fill", "sys", {"a": 1})
        self.assertTrue(out.ok, out.error_message)
        self.assertEqual(seen_payloads[0].get("reasoning_effort"), "none")
        self.assertNotIn("reasoning_effort", seen_payloads[1])

    def test_total_attempts_capped_at_three(self):
        adapter = _make_adapter()
        with mock.patch.object(api_adapter, "_open_http_request", side_effect=TimeoutError("timed out")):
            out = adapter.invoke("step3_fill", "sys", {"a": 1})
        self.assertFalse(out.ok)
        self.assertEqual(out.calls_used, 3)


if __name__ == "__main__":
    unittest.main()
