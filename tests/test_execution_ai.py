from __future__ import annotations

import json
import os
import tempfile
import unittest
from base64 import b64encode
from contextlib import contextmanager, nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from threading import Thread
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from unittest.mock import Mock, patch
from uuid import uuid4

from deliberation.engine import DeliberationEngine
from deliberation.runtime_config import load_runtime_config
from execution_app import ExecutionProxy
from execution_plane import (
    Calls,
    ExecutionHTTPServer,
    MockWorker,
    Model,
    Producer,
    Roster,
    StandaloneExecutionRuntime,
    materialize,
    validated_roster,
)
from orchestrator.engine import OrchestratorEngine
from se_contracts.budget import BudgetGuard
from se_contracts.handoff import load_handoff_bundle
from se_contracts.schemas import OrchestratorError
from se_contracts.state_owner import own_state_root
from studio.server import StudioHTTPServer

ROOT = Path(__file__).resolve().parents[1]
PROJECT = "xiyou-nverguo"
SPEC = "v1.0.0"
FIXTURE = ROOT / "fixtures" / "handoff" / PROJECT / SPEC


@contextmanager
def serve(server):
    with server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


@contextmanager
def model_key():
    name = "SE_EXEC_TEST_API_KEY"
    previous = os.environ.get(name)
    os.environ[name] = "local-test-key"
    try:
        yield
    finally:
        if previous is None:
            del os.environ[name]
        else:
            os.environ[name] = previous


def request(base, path, body=None, *, origin=None):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    if origin:
        headers["Origin"] = origin
    try:
        response = urlopen(Request(base + path, data=data, headers=headers), timeout=20)
    except HTTPError as exc:
        response = exc
    with response:
        content = response.read()
        return response.status, json.loads(content) if response.headers.get_content_type() == "application/json" else content


class ModelEndpoint(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        if self.path != "/v1/chat/completions" or self.headers.get("Authorization") != "Bearer local-test-key":
            self.send_error(401)
            return
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        model = payload["model"]
        context = json.loads(payload["messages"][1]["content"])
        self.server.models.append(model)
        if model == "dispatch":
            group = context["groups"][0]
            workers = {agent["discipline"]: agent["id"] for agent in context["producers"]}
            result = {"group_id": group["group_id"], "reason": "依赖已满足。",
                      "assignments": {task["task_id"]: workers[task["discipline"]] for task in group["tasks"]}}
        elif model == "merge":
            order = []
            items = context["items"]
            while len(order) < len(items):
                order.extend(tid for tid, item in items.items() if tid not in order and set(item["depends_on"]) <= set(order))
            result = {"order": order, "summary": "接入并保留版本索引。"}
        elif model.startswith("review-"):
            result = {"passed": True, "reason": "已核对文件与条款。"}
        elif "source" in context:
            result = {"summary": "运行时按当前来源摘要加载内容。"}
        else:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                manifest = MockWorker("test").run(context, root, 10).manifest
                result = {"files": [{"path": entry.path, "base64": b64encode((root / entry.path).read_bytes()).decode()}
                                    for entry in manifest.files]}
        response = json.dumps({"choices": [{"message": {"content": json.dumps(result)}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(response)))
        self.end_headers()
        self.wfile.write(response)


class SseResponse:
    """最小 SSE/整包响应替身：按行吐出字节，可在中途抛 TimeoutError。"""

    def __init__(self, lines):
        self._lines = list(lines)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def readline(self, *args):
        if not self._lines:
            return b""
        item = self._lines.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


class FakeClock:
    """可手动推进的单调时钟（测试里模拟 150s 长推理，不真的等）。"""

    def __init__(self, start: float = 1000.0):
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


class TimedSseResponse(SseResponse):
    """按 ``(推进秒数, 行)`` 步骤吐字节：先推进假时钟再返回该行。"""

    def __init__(self, steps, clock: FakeClock):
        super().__init__([])
        self._steps = list(steps)
        self._clock = clock

    def readline(self, *args):
        if not self._steps:
            return b""
        advance, item = self._steps.pop(0)
        self._clock.advance(advance)
        if isinstance(item, BaseException):
            raise item
        return item


def reasoning_line(text: str = "x" * 40) -> bytes:
    return b'data: {"choices":[{"delta":{"reasoning_content":"' + text.encode() + b'"}}]}\n'


def content_line(payload: str = '{\\"ping\\":\\"ok\\"}') -> bytes:
    return b'data: {"choices":[{"delta":{"content":"' + payload.encode() + b'"}}]}\n'


class ExecutionAITest(unittest.TestCase):
    def test_aliyun_flash_disables_thinking_only_for_its_gateway(self):
        response = {"choices": [{"finish_reason": "stop", "message": {"content": '{"ping":"ok"}'}}]}
        with model_key():
            for url, expected in [
                ("https://workspace.cn-beijing.maas.aliyuncs.com/compatible-mode/v1", False),
                ("https://gateway.example/v1", None),
            ]:
                with self.subTest(url=url):
                    opener = Mock()
                    opener.open.return_value = BytesIO(json.dumps(response).encode())
                    client = Calls(BudgetGuard({}), opener=opener)
                    spec = Model(provider="compatible", model="qwen3.8-flash", api_base=url,
                                 api_key_env="SE_EXEC_TEST_API_KEY")
                    self.assertEqual(client.call(spec, "Return JSON.", {}), {"ping": "ok"})
                    payload = json.loads(opener.open.call_args.args[0].data)
                    self.assertEqual(payload.get("enable_thinking"), expected)
                    self.assertEqual(payload["response_format"], {"type": "json_object"})
                    self.assertGreater(payload.get("max_tokens", 0), 0)
                    self.assertEqual(client.count, 1)

    def test_live_calls_distinguish_timeout_truncation_and_invalid_json(self):
        cases = [
            (TimeoutError("local-test-key"), "ERR_EXEC_AI_PROVIDER", "timeout"),
            (b"<html>local-test-key</html>", "ERR_EXEC_AI_RESPONSE", "invalid_gateway_json"),
            (b'{"choices":[{"finish_reason":"length","message":{"content":"{"}}]}',
             "ERR_EXEC_AI_RESPONSE", "output_truncated"),
            (b'{"choices":[{"finish_reason":"stop","message":{"content":"{"}}]}',
             "ERR_EXEC_AI_RESPONSE", "invalid_model_json"),
        ]
        with model_key():
            spec = Model(provider="compatible", model="test-model", api_base="https://gateway.example/v1",
                         api_key_env="SE_EXEC_TEST_API_KEY")
            for response, code, reason in cases:
                with self.subTest(reason=reason):
                    opener = Mock()
                    if isinstance(response, Exception):
                        opener.open.side_effect = response
                    else:
                        opener.open.return_value = BytesIO(response)
                    client = Calls(BudgetGuard({}), opener=opener)
                    with self.assertRaises(OrchestratorError) as raised:
                        client.call(spec, "Return JSON.", {})
                    self.assertEqual(raised.exception.code, code)
                    self.assertEqual(raised.exception.details["reason"], reason)
                    self.assertNotIn("local-test-key", json.dumps(raised.exception.to_dict()))
                    self.assertEqual(client.count, 1)

    def test_magpie_defaults_send_reasoning_effort_max_tokens_and_parse_stream(self):
        from execution_plane.ai import DEFAULT_MAGPIE_MAX_TOKENS

        sse = [
            b'data: {"choices":[{"delta":{"reasoning_content":"thinking..."}}]}\n',
            b'data: {"choices":[{"delta":{"content":"{\\"ping\\":"}}]}\n',
            b'data: {"choices":[{"delta":{"content":"\\"ok\\"}"},"finish_reason":"stop"}]}\n',
            b'data: [DONE]\n',
        ]
        opener = Mock()
        opener.open.return_value = SseResponse(sse)
        client = Calls(BudgetGuard({}), opener=opener)
        spec = Model(provider="magpie", model="auto/deepseek-v4.1-flash",
                     api_base="http://127.0.0.1:3425/v1")
        # reasoning_content 只累计、不并入 content；content 正常拼成 JSON。
        self.assertEqual(client.call(spec, "Return JSON.", {}), {"ping": "ok"})
        payload = json.loads(opener.open.call_args.args[0].data)
        self.assertEqual(payload["reasoning_effort"], "none")
        self.assertEqual(payload["max_tokens"], DEFAULT_MAGPIE_MAX_TOKENS)
        self.assertGreaterEqual(DEFAULT_MAGPIE_MAX_TOKENS, 32768)
        self.assertTrue(payload["stream"])
        self.assertEqual(client.count, 1)

    def test_stream_idle_timeout_reports_received_chars(self):
        sse = [
            b'data: {"choices":[{"delta":{"reasoning_content":"abc"}}]}\n',
            TimeoutError("timed out"),
        ]
        opener = Mock()
        opener.open.return_value = SseResponse(sse)
        client = Calls(BudgetGuard({}), opener=opener)
        spec = Model(provider="magpie", model="auto/deepseek-v4.1-flash",
                     api_base="http://127.0.0.1:3425/v1", max_attempts=1)
        with self.assertRaises(OrchestratorError) as raised:
            client.call(spec, "Return JSON.", {})
        details = raised.exception.details
        self.assertEqual(details["reason"], "timeout")
        self.assertEqual(details["reasoning_chars"], 3)
        self.assertEqual(details["content_chars"], 0)
        self.assertEqual(details["received_chars"], 3)

    def test_reasoning_runaway_aborts_early_and_retries_other_attempt(self):
        """只有 reasoning 超过 guard 秒数才中止，并重试下一轮。"""
        clock = FakeClock()
        runaway = [
            (1.0, reasoning_line("x" * 400)),
            (11.0, reasoning_line("y" * 400)),  # reasoning 累计 11s > guard=10s
        ]
        good = [
            (0.1, content_line()),
            (0.1, b"data: [DONE]\n"),
        ]
        opener = Mock()
        opener.open.side_effect = [TimedSseResponse(runaway, clock), TimedSseResponse(good, clock)]
        client = Calls(BudgetGuard({}), opener=opener)
        spec = Model(provider="magpie", model="auto/deepseek-v4.1-flash",
                     api_base="http://127.0.0.1:3425/v1", max_attempts=2,
                     reasoning_guard_sec=10, reasoning_stall_sec=45, stream_idle_timeout=120)
        with patch("execution_plane.ai._monotonic", clock):
            self.assertEqual(client.call(spec, "Return JSON.", {}), {"ping": "ok"})
        self.assertEqual(opener.open.call_count, 2)

    def test_reasoning_runaway_exhausts_attempts_with_reason(self):
        clock = FakeClock()

        def runaway_steps():
            return [
                (1.0, reasoning_line("x" * 400)),
                (11.0, reasoning_line("y" * 400)),  # reasoning 累计 11s > guard=10s
            ]

        opener = Mock()
        opener.open.side_effect = [
            TimedSseResponse(runaway_steps(), clock),
            TimedSseResponse(runaway_steps(), clock),
        ]
        client = Calls(BudgetGuard({}), opener=opener)
        spec = Model(provider="magpie", model="auto/deepseek-v4.1-flash",
                     api_base="http://127.0.0.1:3425/v1", max_attempts=2,
                     reasoning_guard_sec=10, reasoning_stall_sec=45, stream_idle_timeout=120)
        with patch("execution_plane.ai._monotonic", clock):
            with self.assertRaises(OrchestratorError) as raised:
                client.call(spec, "Return JSON.", {})
        details = raised.exception.details
        self.assertEqual(details["reason"], "reasoning_runaway")
        self.assertFalse(details["reasoning_stalled"])
        self.assertEqual(details["content_chars"], 0)
        self.assertGreater(details["reasoning_chars"], 0)
        self.assertEqual(details["attempts"], 2)

    def test_reasoning_only_and_empty_content_are_distinguished(self):
        cases = [
            ({"choices": [{"finish_reason": "stop", "message": {"content": "", "reasoning_content": "lots of thinking"}}]},
             "reasoning_only", 16),
            ({"choices": [{"finish_reason": "stop", "message": {"content": ""}}]}, "empty_content", 0),
        ]
        for response, reason, reasoning_chars in cases:
            with self.subTest(reason=reason):
                opener = Mock()
                opener.open.return_value = BytesIO(json.dumps(response).encode())
                client = Calls(BudgetGuard({}), opener=opener)
                spec = Model(provider="magpie", model="auto/deepseek-v4.1-flash",
                             api_base="http://127.0.0.1:3425/v1")
                with self.assertRaises(OrchestratorError) as raised:
                    client.call(spec, "Return JSON.", {})
                self.assertEqual(raised.exception.code, "ERR_EXEC_AI_RESPONSE")
                self.assertEqual(raised.exception.details["reason"], reason)
                self.assertEqual(raised.exception.details["reasoning_chars"], reasoning_chars)
                self.assertEqual(raised.exception.details["content_chars"], 0)

    def test_reasoning_guard_defaults_are_raised_for_strong_models(self):
        """默认阈值：guard 240s（< timeout 300s）、stall 45s、idle 120s。"""
        from execution_plane.ai import (
            DEFAULT_REASONING_GUARD_SECONDS,
            DEFAULT_REASONING_STALL_SECONDS,
            DEFAULT_STREAM_IDLE_TIMEOUT,
            MAX_CALL_TIMEOUT,
            default_reasoning_guard_seconds,
            default_reasoning_stall_seconds,
            default_stream_idle_timeout,
        )

        # 旧值 90/20/90 会把强模型 90s 内只产 reasoning 的正常长推理误判为失控。
        self.assertEqual(DEFAULT_REASONING_GUARD_SECONDS, 240)
        self.assertEqual(DEFAULT_REASONING_STALL_SECONDS, 45)
        self.assertEqual(DEFAULT_STREAM_IDLE_TIMEOUT, 120)
        # 环境变量置空时回落到新默认值（不被部署遗留值带偏）。
        with patch.dict(
            os.environ,
            {
                "SE_EXEC_AI_REASONING_GUARD_SEC": "",
                "SE_EXEC_AI_REASONING_STALL_SEC": "",
                "SE_EXEC_AI_STREAM_IDLE_TIMEOUT": "",
            },
        ):
            self.assertEqual(default_reasoning_guard_seconds(), 240)
            self.assertEqual(default_reasoning_stall_seconds(), 45)
            self.assertEqual(default_stream_idle_timeout(), 120)
        # guard 不得超过总超时上限，且留出余量给 timeout_sec=300 的强模型档位。
        self.assertLess(DEFAULT_REASONING_GUARD_SECONDS, 300)
        self.assertLessEqual(default_reasoning_guard_seconds(), MAX_CALL_TIMEOUT)
        self.assertLessEqual(default_stream_idle_timeout(), MAX_CALL_TIMEOUT)

    def test_long_growing_reasoning_is_not_aborted(self):
        """reasoning 持续增长 150s 后才产出 content：不得判失控（模拟强模型长推理）。"""
        clock = FakeClock()
        steps = [(10.0, reasoning_line(f"chunk-{index}" * 4)) for index in range(15)]  # 150s
        steps += [
            (1.0, content_line()),
            (0.1, b"data: [DONE]\n"),
        ]
        opener = Mock()
        opener.open.return_value = TimedSseResponse(steps, clock)
        client = Calls(BudgetGuard({}), opener=opener)
        spec = Model(provider="magpie", model="auto/deepseek-v4-pro",
                     api_base="http://127.0.0.1:3425/v1", timeout_sec=300)
        with patch("execution_plane.ai._monotonic", clock):
            self.assertEqual(client.call(spec, "Return JSON.", {}), {"ping": "ok"})
        self.assertEqual(client.count, 1)
        self.assertGreaterEqual(clock.now - 1000.0, 150.0)

    def test_reasoning_stall_after_45s_without_chunk_aborts(self):
        """45s 内没有任何 chunk 才算卡死；只在 reasoning 慢但仍在来时不得中止。"""
        clock = FakeClock()
        steps = [
            (1.0, reasoning_line()),
            (46.0, b"\n"),  # 46s 无有效 chunk → 命中 stall 窗口
        ]
        opener = Mock()
        opener.open.side_effect = [TimedSseResponse(steps, clock), TimedSseResponse([], clock)]
        client = Calls(BudgetGuard({}), opener=opener)
        spec = Model(provider="magpie", model="auto/deepseek-v4-pro",
                     api_base="http://127.0.0.1:3425/v1", timeout_sec=300, max_attempts=1)
        with patch("execution_plane.ai._monotonic", clock):
            with self.assertRaises(OrchestratorError) as raised:
                client.call(spec, "Return JSON.", {})
        details = raised.exception.details
        self.assertEqual(details["reason"], "reasoning_runaway")
        self.assertTrue(details["reasoning_stalled"])
        self.assertEqual(details["reasoning_stall_seconds"], 45.0)
        self.assertEqual(details["content_chars"], 0)

    def test_stream_timeout_after_long_reasoning_gap_reports_stall(self):
        """socket 超时（> stall 窗口）发生在只有 reasoning 时，按停滞而非纯超时归因。"""
        clock = FakeClock()
        steps = [
            (1.0, reasoning_line()),
            (46.0, TimeoutError("read timed out")),
        ]
        opener = Mock()
        opener.open.return_value = TimedSseResponse(steps, clock)
        client = Calls(BudgetGuard({}), opener=opener)
        spec = Model(provider="magpie", model="auto/deepseek-v4-pro",
                     api_base="http://127.0.0.1:3425/v1", timeout_sec=300, max_attempts=1)
        with patch("execution_plane.ai._monotonic", clock):
            with self.assertRaises(OrchestratorError) as raised:
                client.call(spec, "Return JSON.", {})
        details = raised.exception.details
        self.assertEqual(details["reason"], "reasoning_runaway")
        self.assertTrue(details["reasoning_stalled"])
        self.assertEqual(details["content_chars"], 0)

    def test_finish_reason_length_with_empty_content_is_output_truncated(self):
        """finish_reason=length + 空 content → output_truncated（而不是 reasoning_only）。"""
        sse = [
            reasoning_line(),
            b'data: {"choices":[{"delta":{},"finish_reason":"length"}]}\n',
            b"data: [DONE]\n",
        ]
        opener = Mock()
        opener.open.return_value = SseResponse(sse)
        client = Calls(BudgetGuard({}), opener=opener)
        spec = Model(provider="magpie", model="auto/deepseek-v4-pro",
                     api_base="http://127.0.0.1:3425/v1", max_attempts=1)
        with self.assertRaises(OrchestratorError) as raised:
            client.call(spec, "Return JSON.", {})
        details = raised.exception.details
        self.assertEqual(raised.exception.code, "ERR_EXEC_AI_RESPONSE")
        self.assertEqual(details["reason"], "output_truncated")
        self.assertEqual(details["finish_reason"], "length")
        self.assertEqual(details["content_chars"], 0)
        self.assertGreater(details["reasoning_chars"], 0)

    def test_reasoning_only_stream_is_retried_once_then_reported(self):
        """流结束只有 reasoning → reasoning_only，只额外重试一次。"""
        sse = [reasoning_line(), b"data: [DONE]\n"]
        opener = Mock()
        opener.open.side_effect = [SseResponse(list(sse)) for _ in range(3)]
        client = Calls(BudgetGuard({}), opener=opener)
        spec = Model(provider="magpie", model="auto/deepseek-v4-pro",
                     api_base="http://127.0.0.1:3425/v1", max_attempts=3)
        with self.assertRaises(OrchestratorError) as raised:
            client.call(spec, "Return JSON.", {})
        details = raised.exception.details
        self.assertEqual(details["reason"], "reasoning_only")
        self.assertEqual(details["finish_reason"], "stop")
        # 第 1 次失败后只补一次，不会烧满 3 次。
        self.assertEqual(opener.open.call_count, 2)

    def test_invalid_stream_json_after_full_fallback_reports_content_head(self):
        """流式 JSON 非法 → 回退整包；回退仍非法时 details 带 content_head（前 500 字符）。"""
        broken = "not-a-json-object " + "z" * 120
        sse = [
            b'data: {"choices":[{"delta":{"content":"' + broken.encode() + b'"}}]}\n',
            b"data: [DONE]\n",
        ]
        fallback_broken = "still-not-json " + "y" * 900
        fallback_body = {
            "choices": [{"finish_reason": "stop", "message": {"content": fallback_broken}}]
        }
        opener = Mock()
        opener.open.side_effect = [
            SseResponse(sse),
            BytesIO(json.dumps(fallback_body).encode()),
        ]
        client = Calls(BudgetGuard({}), opener=opener)
        spec = Model(provider="magpie", model="auto/deepseek-v4-pro",
                     api_base="http://127.0.0.1:3425/v1", max_attempts=1)
        with self.assertRaises(OrchestratorError) as raised:
            client.call(spec, "Return JSON.", {})
        details = raised.exception.details
        self.assertEqual(details["reason"], "invalid_model_json")
        self.assertEqual(opener.open.call_count, 2)  # 流式 + 整包回退各一次
        self.assertIn("content_head", details)
        self.assertTrue(details["content_head"].startswith("still-not-json"))
        self.assertLessEqual(len(details["content_head"]), 500)

    def test_non_magpie_providers_keep_request_shape_by_default(self):
        response = {"choices": [{"finish_reason": "stop", "message": {"content": '{"ping":"ok"}'}}]}
        with model_key():
            opener = Mock()
            opener.open.return_value = BytesIO(json.dumps(response).encode())
            client = Calls(BudgetGuard({}), opener=opener)
            spec = Model(provider="compatible", model="test-model", api_base="https://gateway.example/v1",
                         api_key_env="SE_EXEC_TEST_API_KEY")
            self.assertEqual(client.call(spec, "Return JSON.", {}), {"ping": "ok"})
            payload = json.loads(opener.open.call_args.args[0].data)
            # Non-reasoning model does not get reasoning_effort, while openai_compat now enables
            # streaming and a safe max_tokens default across all providers (not magpie-only).
            self.assertNotIn("reasoning_effort", payload)
            self.assertEqual(payload.get("max_tokens"), 16384)
            self.assertTrue(payload.get("stream"))
            # Explicit stream=False is still honored.
            opener.open.return_value = BytesIO(json.dumps(response).encode())
            spec_nostream = Model(
                provider="compatible", model="test-model", api_base="https://gateway.example/v1",
                api_key_env="SE_EXEC_TEST_API_KEY", stream=False,
            )
            self.assertEqual(client.call(spec_nostream, "Return JSON.", {}), {"ping": "ok"})
            payload_ns = json.loads(opener.open.call_args.args[0].data)
            self.assertNotIn("stream", payload_ns)

    def test_malformed_narrative_yaml_is_preserved_and_skips_paid_review(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            rt = StandaloneExecutionRuntime({"state_root": str(root / "l3_state")}, base_dir=ROOT, force_mock=False)
            session = rt.load_handoff(FIXTURE)
            bundle = load_handoff_bundle(FIXTURE)
            task = session.tasks["NAR-001"]
            item = {"task_id": task.task_id, "source_task_id": task.task_id, "versions": [],
                    "feedback": "", "write_scope": task.writable_paths, "depends_on": []}
            input_path = "game/data/narrative/nar-001/index.yaml"
            calls = Mock()
            calls.call.return_value = {"files": [{"path": input_path, "content": "items: [\n"}]}
            roster = Roster.defaults()
            producer = next(agent for agent in roster.producers if agent.discipline == "narrative")
            artifact = rt.service._produce(
                session, bundle, {"items": {}}, item, {"per_attempt_call_cap": 2},
                agent=producer, reviewer=roster.reviewers["narrative"], calls=calls,
            )
            self.assertEqual(calls.call.call_count, 1)
            self.assertEqual([file["path"] for file in artifact["files"]], [input_path])
            checks = {check["check_id"]: check for check in artifact["checks"]}
            self.assertNotIn("AI.REVIEW.v1", checks)
            l1 = checks["NAR.L1.v1"]
            self.assertEqual(l1["result"], "FAIL")
            self.assertTrue(any("YAML 语法无效" in note for note in l1["evidence"]["failed_checks"]))

    def test_review_reads_source_text_and_marks_binary(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            rt = StandaloneExecutionRuntime({"state_root": str(root / "l3_state")}, base_dir=ROOT, force_mock=False)
            session = rt.load_handoff(FIXTURE, engine_plugin_id="web-canvas-ts")
            bundle = load_handoff_bundle(FIXTURE)
            task = session.tasks["TECH-001"]
            item = {"task_id": task.task_id, "source_task_id": task.task_id, "versions": [],
                    "feedback": "", "write_scope": task.writable_paths, "depends_on": []}
            contexts = []
            instructions_log = []

            class FakeCalls:
                def call(self, spec, instructions, context):
                    contexts.append(context)
                    instructions_log.append(instructions)
                    if "独立核对" in instructions:
                        return {"passed": True, "reason": "已核对全部产物正文。"}
                    return {"files": [
                        # live 生产者现在按真实口径做 L1（is_mock_mode=False），因此需要
                        # 满足 TECH-001 实质产物要求：非占位 build/test 脚本 + 引擎入口文件。
                        {"path": "game/package.json", "content": json.dumps(
                            {
                                "name": "demo",
                                "version": "1.0.0",
                                "type": "module",
                                "scripts": {"build": "node tools/build_check.mjs",
                                            "test": "node tools/run_smoke_tests.mjs"},
                            },
                            indent=2,
                        ) + "\n"},
                        {"path": "game/index.html",
                         "content": '<!doctype html>\n<html><body><canvas id="stage"></canvas>\n'
                                    '<script type="module" src="./src/main.js"></script></body></html>\n'},
                        {"path": "game/src/main.js",
                         "content": "export function boot() { return 'READY'; }\n"
                                    + ("// filler line for substantive entry size check\n" * 20)},
                        {"path": "game/src/app.ts", "content": "export const answer: number = 42;\n"},
                        {"path": "game/assets/blob.bin", "base64": b64encode(b"\x00\xffbinary").decode("ascii")},
                    ]}

                def note(self, value):
                    return value[:2000]

            producer = Producer(adapter="api", provider="compatible", model="producer-test",
                                api_base="https://gateway.example/v1", api_key_env="SE_EXEC_TEST_API_KEY",
                                id="tech-1", discipline="tech")
            reviewer = Model(adapter="api", provider="compatible", model="review-test",
                             api_base="https://gateway.example/v1", api_key_env="SE_EXEC_TEST_API_KEY")
            artifact = rt.service._produce(
                session, bundle, {"items": {}}, item, {"per_attempt_call_cap": 2},
                agent=producer, reviewer=reviewer, calls=FakeCalls(), review_lock=nullcontext(),
            )
            self.assertEqual(len(contexts), 2)
            # 本用例生产者是 TECH-001：生产提示按骨架口径收窄（老大拍板），
            # 不再下发 SYS 全量业务硬要求；SYS 生产提示全量不变由
            # tests.test_bootstrap_skeleton_review 的 SYS 用例锁死。
            from execution_plane.service import BOOTSTRAP_TECH_PRODUCE_RULES

            tech_instructions = instructions_log[0]
            self.assertTrue(tech_instructions.endswith(BOOTSTRAP_TECH_PRODUCE_RULES))
            # 骨架口径声明：SYS 业务不在 TECH-001 范围、由后续 SYS 任务完成。
            for phrase in (
                "bootstrap/TECH-001 骨架口径",
                "只搭工程骨架，不实现 SYS 业务",
                "不是本任务的实现清单",
                "同帧并发优先级",
                "业务日志",
                "数值结算/钳位",
                "SYS 业务实现明确不在 TECH-001 范围内，由后续 SYS 任务完成",
                "不要为凑 SYS 规则堆代码",
                "也不要在骨架测试里断言 SYS 业务结果",
            ):
                self.assertIn(phrase, tech_instructions)
            # 骨架五项：契约完整一致/入口实质逻辑/构建冒烟可跑/harness 就位/写域格式。
            for phrase in (
                "契约完整一致",
                "exposed_state_ids/emitted_event_ids",
                "契约面声明与占位接线就位",
                "严禁自造 ID",
                "数据格式契约文件（如 YAML schema）必须真实可解析",
                "位于授权写域内",
                "工程入口有实质逻辑",
                "output_contract.required_files 全部交付",
                "非空壳/非占位",
                "构建/冒烟可跑",
                "离线可直接执行成功",
                "不依赖未安装的第三方包",
                "非 echo/占位命令",
                "校验失败以非零退出码结束",
                "回放 harness 就位",
                "scenario/v1",
                "不要求 SYS 场景断言通过",
                "不得伪造回放结果",
                "Date.now",
                "Math.random",
                "保持确定性",
                "禁止 localeCompare",
                "数值型 seq/timestamp",
                "写域/格式合规",
                "files[].path 必须全部是相对 POSIX 路径",
                "仅导入类型用 import type",
                "import 位于文件顶部",
                "禁止出现 placeholder、占位、TODO、未实现",
                "system_deliverables",
            ):
                self.assertIn(phrase, tech_instructions)
            # SYS 业务硬要求不得再下发给 TECH（旧断言逐项转为反向锁死）：
            # 双系统共享状态/宵禁前置/疑心结算/同帧优先实现/终局/存读档往返等。
            for sys_marker in (
                "replay_harness 必须共享并合并两个系统的同一个状态对象",
                "场景断言必须基于该共享状态的真实变化",
                "IN_SPRING_SAMPLE_SAMPLE",
                "必须先校验当前处于宵禁阶段",
                "显式建模宵禁阶段",
                "ST_COURT_SUSPICION 初始值 20",
                "EVT_DRINK_RIVER_WATER",
                "禁止按 actions 出现顺序逐个立即发出不可撤回事件",
                "禁止在 replay_harness 中硬编码改写 ST_WATER_CURSE_STAGE=0",
                "受限 YAML 子集",
                "replay_harness.ts 中禁止出现 .filter(/.map(",
                "同时必须覆盖 SYS-002",
                "第 7 日昼间质询结束",
                "perf.js 使用固定迭代次数与结果摘要",
                "finalBranchReached",
                "最终红线（任一不满足即不合格）",
                "禁止使用模块级可变变量/全局计数器",
                "Math.max(ST_WATER_CURSE_STAGE, 1)",
                "build.js 只做离线静态校验",
                "is_genuine === true",
                "cwd 固定为 game/",
                "禁止修改初始前提",
                "不得永久抑制 court_system",
                "破咒后的后续帧继续提交伪证",
                "curse_system",
                "court_system",
                "hasBreakInFrame",
                "save_schema",
            ):
                self.assertNotIn(sys_marker, tech_instructions)
            reviewed = {entry["path"]: entry for entry in contexts[1]["files"]}
            reviewed_pkg = json.loads(reviewed["game/package.json"]["text_excerpt"])
            self.assertEqual(reviewed_pkg["name"], "demo")
            self.assertEqual(reviewed_pkg["scripts"]["build"], "node tools/build_check.mjs")
            self.assertEqual(reviewed_pkg["scripts"]["test"], "node tools/run_smoke_tests.mjs")
            self.assertEqual(reviewed["game/src/app.ts"]["text_excerpt"], "export const answer: number = 42;\n")
            self.assertFalse(reviewed["game/src/app.ts"]["binary"])
            self.assertTrue(reviewed["game/assets/blob.bin"]["binary"])
            self.assertEqual(reviewed["game/assets/blob.bin"]["text_excerpt"], "")
            self.assertEqual(reviewed["game/assets/blob.bin"]["binary_bytes"], len(b"\x00\xffbinary"))
            stored = {entry["path"]: entry for entry in artifact["files"]}
            self.assertEqual(stored["game/src/app.ts"]["text"], reviewed["game/src/app.ts"]["text_excerpt"])
            self.assertIn("content_b64", stored["game/assets/blob.bin"])
            checks = {check["check_id"]: check for check in artifact["checks"]}
            self.assertEqual(checks["AI.REVIEW.v1"]["result"], "PASS")

    def test_artifact_preview_decodes_text_from_all_storage_forms(self):
        from execution_plane.artifacts import artifact_preview
        from se_contracts.protocol import ArtifactBlobStore

        with tempfile.TemporaryDirectory() as folder:
            store = ArtifactBlobStore(Path(folder))
            raw = "export const x = '中文';\n".encode("utf-8")
            cases = [
                {"path": "a.ts", "sha256": "x", "content_b64": b64encode(raw).decode("ascii"), "bytes": len(raw)},
                {"path": "a.js", "sha256": "x", "bytes_b64": b64encode(b"const y = 1;\n").decode("ascii")},
                {"path": "a.json", "sha256": "x", "text": '{"ok":true}'},
            ]
            ref = store.put_bytes(raw)
            cases.append({"path": "a.mts", "sha256": "x", "storage_ref": ref["storage_ref"], "raw_sha256": ref["sha256"]})
            for entry in cases:
                with self.subTest(path=entry["path"]):
                    preview = artifact_preview(entry, blob_store=store, limit=8)
                    self.assertFalse(preview["binary"])
                    self.assertTrue(preview["text_excerpt"])
                    self.assertTrue(preview.get("truncated"))
            binary = artifact_preview(
                {"path": "a.png", "sha256": "x", "content_b64": b64encode(b"\x89PNG\r\n\x1a\n\x00\x00").decode("ascii")}
            )
            self.assertTrue(binary["binary"])
            self.assertEqual(binary["text_excerpt"], "")
            self.assertEqual(binary["binary_bytes"], len(b"\x89PNG\r\n\x1a\n\x00\x00"))

    def test_roster_limits_and_artifact_write_scope(self):
        roster = Roster.defaults().model_dump()
        roster["producers"].extend({**roster["producers"][0], "id": f"extra-{i}"} for i in range(8))
        self.assertEqual(len(validated_roster(roster).producers), 12)
        roster["producers"].append({**roster["producers"][0], "id": "extra"})
        with self.assertRaises(OrchestratorError):
            validated_roster(roster)
        roster = Roster.defaults().model_dump()
        roster["producers"][3]["discipline"] = "system"
        with self.assertRaises(OrchestratorError):
            validated_roster(roster)
        roster = Roster.defaults().model_dump()
        del roster["reviewers"]["art"]
        with self.assertRaises(OrchestratorError):
            validated_roster(roster)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            context = {"writable_paths": ["game/data/"], "task_id": "SYS-001", "attempt": 1}
            with self.assertRaises(OrchestratorError):
                materialize({"files": [{"path": "game/data/../../outside", "content": "bad"}]}, context, root)
            materialize({"files": [{"path": "game/data/test.bin", "base64": "AP8="}]}, context, root)
            self.assertEqual((root / "game/data/test.bin").read_bytes(), b"\x00\xff")
            with own_state_root(root):
                with self.assertRaises(SystemExit), own_state_root(root.resolve()):
                    self.fail("duplicate writer")

    def test_http_roles_hot_swap_and_read_only_shared_execution(self):
        with tempfile.TemporaryDirectory() as directory, model_key():
            root = Path(directory)
            l3_cfg = {
                "state_root": str(root / "l3_state"),
                "execution_templates": [str(ROOT / "examples" / "execution" / "xiyou.yaml")],
            }
            l3_rt = StandaloneExecutionRuntime(l3_cfg, base_dir=ROOT, force_mock=False)
            l3_sess = l3_rt.load_handoff(FIXTURE)
            # Mark TECH-001 baseline satisfied for the v1 pilot template (SYS/NAR groups)
            l3_sess.tasks["TECH-001"].state = l3_sess.tasks["TECH-001"].state.SUCCEEDED
            l3_sess.tasks["TECH-001"].last_commit = "0123456789abcdef"

            l2_cfg = {"state_root": str(root / "l2_state"), "workspace_root": str(root / "l2_ws")}
            engine = OrchestratorEngine(l2_cfg, base_dir=ROOT, force_mock=True)
            engine.load_project(FIXTURE)

            models = ThreadingHTTPServer(("127.0.0.1", 0), ModelEndpoint)
            models.models = []
            with serve(models) as provider:
                roster = Roster.defaults().model_dump()
                roster["mode"] = "api"
                settings = {"provider": "compatible", "api_base": provider + "/v1", "api_key_env": "SE_EXEC_TEST_API_KEY"}
                for agent in roster["producers"]:
                    agent.update(settings, model=f"producer-{agent['id']}")
                for role, agent in roster["reviewers"].items():
                    agent.update(settings, model=f"review-{role}")
                for role in ("dispatch", "merge"):
                    roster[role].update(settings, model=role)

                l3_srv = ExecutionHTTPServer(("127.0.0.1", 0), l3_rt, ROOT / "frontend")
                deliberation_cfg = load_runtime_config(Path("deliberation_runtime.yaml"), ROOT)
                deliberation_cfg.update(state_root=str(root / "deliberation"), memory_root=str(root / "memory"), handoff_root=str(root / "handoff"))
                with serve(l3_srv) as l3_base:
                    studio = StudioHTTPServer(
                        ("127.0.0.1", 0),
                        DeliberationEngine(deliberation_cfg, base_dir=ROOT, force_mock=True),
                        engine,
                        studio_frontend_dir=ROOT / "studio_frontend",
                        deliberation_frontend_dir=ROOT / "deliberation_frontend",
                        orchestrator_frontend_dir=ROOT / "frontend",
                        execution_url=l3_base,
                    )
                    proxy = ThreadingHTTPServer(("127.0.0.1", 0), ExecutionProxy)
                    proxy.upstream_port = studio.server_port
                    with serve(studio) as base, serve(proxy) as secondary:
                        path = f"/execution/api/projects/{PROJECT}/execution"
                        self.assertEqual(request(base, path + "/ai-settings", {"revision": 0, "roster": roster}, origin="https://elsewhere.example")[0], 403)
                        code, saved = request(secondary, path + "/ai-settings", {"revision": 0, "roster": roster}, origin=secondary)
                        self.assertEqual(code, 200, saved)
                        self.assertNotIn("local-test-key", json.dumps(saved))
                        self.assertEqual(request(base, path + "/ai-settings", {"revision": 0, "roster": roster})[0], 409)
                        self.assertEqual(len(request(base, path + "/checks")[1]["config"]["checks"]), 27)

                        def command(action, body=None, **fields):
                            body = body or {"command_id": uuid4().hex, "spec_version": SPEC, **fields}
                            status, result = request(secondary, path + "/" + action, body)
                            self.assertEqual(status, 200, result)
                            return result["group"]

                        group = command("dispatch")
                        auth = {"authorization_id": group["manifest"]["authorization_id"]}
                        for task in ("SYS-001", "NAR-001", "SYS-LND-NAR-001"):
                            current = group["items"][task]
                            group = command("claim", task_id=task, expected_revision=current["state_revision"], **auth)
                            item = group["items"][task]
                            cmd = {"command_id": uuid4().hex, "spec_version": SPEC, "task_id": task, **auth,
                                   "expected_revision": item["state_revision"], "generation": item["generation"], "claim_token": item["claim"]["token"]}
                            group = command("submit", cmd)
                            count = len(models.models)
                            command("submit", cmd)
                            self.assertEqual(len(models.models), count)
                            item = group["items"][task]
                            self.assertIn("AI.REVIEW.v1", [check["check_id"] for check in item["artifact"]["checks"]])
                            if task == "SYS-001":
                                roster["producers"][0]["model"] = "producer-system-hot"
                                self.assertEqual(request(base, path + "/ai-settings", {"revision": 1, "roster": roster})[0], 200)
                            if item["state"] == "PENDING_GOD":
                                artifact = item["artifact"]
                                group = command("approve", task_id=task, expected_revision=item["state_revision"],
                                                artifact_version=artifact["version"], sha256=artifact["sha256"], **auth)
                        group = command("candidate", expected_revision=group["state_revision"], **auth)
                        self.assertEqual(group["candidate"]["merge_ai"]["model"], "merge")
                        package = {name: group["candidate"][name] for name in ("candidate_id", "package_sha256")}
                        group = command("deliver", expected_revision=group["state_revision"], **package, **auth)
                        self.assertEqual(group["delivery"]["status"], "DELIVERED")
                        self.assertEqual(models.models, ["dispatch", "producer-system", "review-system", "producer-narrative",
                                                         "review-narrative", "producer-system-hot", "review-system", "merge"])
                        self.assertEqual(request(base, path)[1], request(secondary, path)[1])
                        screen = f"/screen/api/projects/{PROJECT}"
                        screen_payload = request(base, screen)[1]
                        self.assertEqual(screen_payload, request(secondary, screen)[1])
                        # /screen 是只读大屏：只暴露展示字段，不得泄露 claim 等可写/敏感字段。
                        def keys(node):
                            if isinstance(node, dict):
                                found = set(node)
                                for value in node.values():
                                    found |= keys(value)
                                return found
                            if isinstance(node, list):
                                found = set()
                                for value in node:
                                    found |= keys(value)
                                return found
                            return set()
                        self.assertNotIn("claim", json.dumps(screen_payload))
                        leaked = keys(screen_payload) & {"claim", "claim_token", "generation", "state_revision",
                                                         "can_claim", "capacity_wait", "versions", "mutable",
                                                         "artifact"}
                        self.assertEqual(leaked, set())
                        screen_items = [item for group in screen_payload["groups"] for item in group["items"]]
                        self.assertTrue(screen_items)
                        for item in screen_items:
                            self.assertEqual(set(item), {"task_id", "title", "discipline", "state",
                                                         "rigidity", "sampled", "human_review"})
                        # 远端大屏升级的展示字段仍然保留。
                        self.assertIn("events", screen_payload)
                        self.assertIn("capacity", screen_payload)
                        self.assertIn("progress", screen_payload["groups"][0])
                        self.assertEqual(request(base, screen, {})[0], 405)
                        self.assertEqual(request(secondary, screen, {})[0], 405)
                        restarted = StandaloneExecutionRuntime(l3_cfg, base_dir=ROOT, force_mock=False)
                        restarted.load_handoff(FIXTURE)
                        self.assertEqual(restarted.ai_settings(PROJECT)["revision"], 2)
