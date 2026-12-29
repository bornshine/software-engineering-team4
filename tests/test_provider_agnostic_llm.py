"""Tests for provider-agnostic LLM transport, discovery, escalation, and execution AI."""

from __future__ import annotations

import io
import json
import os
import threading
import time
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from execution_plane.ai import (
    CIRCUIT_PEER_MODELS,
    DEFAULT_MAGPIE_MAX_TOKENS,
    Calls,
    Model,
    ModelCircuitBreaker,
    Producer,
    Roster,
    _read_stream_response,
)
from execution_plane.escalation import is_api_model_compatible, resolve_escalation
from se_contracts.budget import BudgetGuard
from se_contracts.schemas import OrchestratorError
from se_llm.discovery import probe_lmstudio, probe_ollama
from se_llm.http_client import (
    HttpLlmClient,
    build_messages_http_request,
    extract_usage_and_cost,
    get_local_gateway_semaphore,
    parse_max_tokens_limit_from_error,
    reset_endpoint_param_caps,
    resolve_provider_api_key,
)


class _SseResponse:
    def __init__(self, lines: list[bytes]) -> None:
        self._lines = list(lines)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def readline(self, *args) -> bytes:
        return self._lines.pop(0) if self._lines else b""


def _http_400(url: str, body: str) -> HTTPError:
    return HTTPError(url, 400, "Bad Request", {}, io.BytesIO(body.encode("utf-8")))


class TestApiEscalationProviderGuard(unittest.TestCase):
    def _reworked_item(self, task_id: str = "SYS-001") -> dict:
        return {
            "task_id": task_id,
            "discipline": "system",
            "machine_gap_count": 2,
            "god_reject_count": 0,
            "versions": [{"version": 1}, {"version": 2}],
        }

    def test_single_vendor_and_local_providers_reject_qwen4_max(self) -> None:
        reviewer = Model(adapter="api", provider="magpie", model="glm-5.4", api_base="http://127.0.0.1:3425/v1")
        cases = [
            ("deepseek", "deepseek-chat", "https://api.deepseek.com/v1"),
            ("ollama", "qwen2.5-coder:14b", "http://127.0.0.1:11434/v1"),
            ("lmstudio", "qwen2.5-coder-14b", "http://127.0.0.1:1234/v1"),
            ("openai", "gpt-4o-mini", "https://api.openai.com/v1"),
            ("anthropic", "claude-sonnet-4-20250514", "https://api.anthropic.com/v1"),
            ("google", "gemini-2.5-flash", "https://generativelanguage.googleapis.com/v1beta"),
            ("compatible", "deepseek-chat", "https://custom.vendor.example/v1"),
        ]
        for prov, model, base in cases:
            with self.subTest(provider=prov, model=model):
                prod = Producer(
                    id="system",
                    discipline="system",
                    adapter="api",
                    provider=prov,
                    model=model,
                    api_base=base,
                )
                effective, event = resolve_escalation(
                    prod, reviewer, discipline="system", item=self._reworked_item()
                )
                self.assertIs(effective, prod)
                self.assertEqual(effective.model, model)
                self.assertIsNotNone(event)
                self.assertFalse(event["escalated"])
                self.assertEqual(event["reason"], "api_provider_incompatible")

    def test_aggregators_allow_cross_family_escalation(self) -> None:
        reviewer = Model(adapter="api", provider="magpie", model="glm-5.4", api_base="http://127.0.0.1:3425/v1")
        for prov, base in [
            ("magpie", "http://127.0.0.1:3425/v1"),
            ("compatible", "https://openrouter.ai/api/v1"),
            ("compatible", "https://proxy.example/one-api/v1"),
            ("compatible", "https://proxy.example/new-api/v1"),
            ("compatible", "https://proxy.example/litellm/v1"),
            ("compatible", "http://localhost:3425/v1"),
        ]:
            with self.subTest(provider=prov, api_base=base):
                self.assertTrue(is_api_model_compatible(prov, base, "qwen4-max", current_model="deepseek-chat"))
                prod = Producer(
                    id="system",
                    discipline="system",
                    adapter="api",
                    provider=prov,
                    model="deepseek-chat",
                    api_base=base,
                )
                effective, event = resolve_escalation(
                    prod, reviewer, discipline="system", item=self._reworked_item()
                )
                self.assertEqual(effective.model, "qwen4-max")
                self.assertTrue(event["escalated"])
                self.assertEqual(event["reason"], "rework_threshold_reached")

    def test_is_api_model_compatible_direct_checks(self) -> None:
        self.assertTrue(is_api_model_compatible("deepseek", "", "deepseek-reasoner"))
        self.assertFalse(is_api_model_compatible("deepseek", "", "qwen4-max"))
        self.assertTrue(is_api_model_compatible("openai", "", "o3-mini"))
        self.assertTrue(is_api_model_compatible("openai", "", "gpt-4.1"))
        self.assertFalse(is_api_model_compatible("openai", "", "demo1-model"))
        self.assertTrue(is_api_model_compatible("anthropic", "", "claude-opus-4"))
        self.assertFalse(is_api_model_compatible("anthropic", "", "qwen4-max"))
        self.assertTrue(is_api_model_compatible("google", "", "gemini-2.5-pro"))
        self.assertFalse(is_api_model_compatible("google", "", "qwen4-max"))
        self.assertFalse(is_api_model_compatible("ollama", "http://127.0.0.1:11434/v1", "qwen4-max"))
        self.assertFalse(is_api_model_compatible("compatible", "https://api.deepseek.com/v1", "qwen4-max"))


class TestCircuitBreakerNonMagpieGuard(unittest.TestCase):
    def test_circuit_peer_models_restricted_to_magpie(self) -> None:
        self.assertIn("qwen3.8-max", CIRCUIT_PEER_MODELS)
        calls = Calls(BudgetGuard({}), circuit_breaker=ModelCircuitBreaker(threshold=2, cooldown_sec=60.0))

        for prov, model, base in [
            ("deepseek", "qwen3.8-max", "https://api.deepseek.com/v1"),
            ("compatible", "qwen3.8-max", "https://custom.example/v1"),
            ("openai", "glm-5.4", "https://api.openai.com/v1"),
            ("ollama", "qwen3.8-max", "http://127.0.0.1:11434/v1"),
        ]:
            with self.subTest(provider=prov, model=model):
                spec = Model(provider=prov, model=model, api_base=base, api_key="k")
                self.assertIsNone(calls._circuit_alternate(spec))

        magpie_spec = Model(provider="magpie", model="auto/qwen3.8-max", api_base="http://127.0.0.1:3425/v1")
        alt = calls._circuit_alternate(magpie_spec)
        self.assertIsNotNone(alt)
        self.assertEqual(alt.model, "auto/qwen4-max")


class TestExecutionAiProviderAgnostic(unittest.TestCase):
    def setUp(self) -> None:
        reset_endpoint_param_caps()

    def tearDown(self) -> None:
        reset_endpoint_param_caps()

    def test_deepseek_and_compatible_defaults_stream_reasoning_and_max_tokens(self) -> None:
        ok_sse = [
            b'data: {"choices":[{"delta":{"reasoning":"thinking step"}}]}\n',
            b'data: {"choices":[{"delta":{"content":"{\\"ok\\":true}"},"finish_reason":"stop"}]}\n',
            b"data: [DONE]\n",
        ]
        # DeepSeek v4 -> stream=True, max_tokens=16384; no magpie-only reasoning default
        opener = Mock()
        opener.open.return_value = _SseResponse(ok_sse)
        calls = Calls(BudgetGuard({}), opener=opener)
        ds_v4 = Model(provider="deepseek", model="deepseek-v4.1-flash", api_key="ds-key")
        self.assertEqual(calls.call(ds_v4, "Return JSON.", {}), {"ok": True})
        payload = json.loads(opener.open.call_args.args[0].data)
        self.assertTrue(payload["stream"])
        self.assertNotIn("reasoning_effort", payload)
        self.assertEqual(payload["max_tokens"], 16384)

        # DeepSeek chat -> stream=True, max_tokens=8192
        opener2 = Mock()
        opener2.open.return_value = _SseResponse(ok_sse)
        calls2 = Calls(BudgetGuard({}), opener=opener2)
        ds_chat = Model(provider="deepseek", model="deepseek-chat", api_key="ds-key")
        self.assertEqual(calls2.call(ds_chat, "Return JSON.", {}), {"ok": True})
        payload2 = json.loads(opener2.open.call_args.args[0].data)
        self.assertTrue(payload2["stream"])
        self.assertEqual(payload2["max_tokens"], 8192)
        self.assertNotIn("reasoning_effort", payload2)

        # Compatible GLM -> stream=True, max_tokens=16384; magpie private default not leaked
        opener3 = Mock()
        opener3.open.return_value = _SseResponse(ok_sse)
        calls3 = Calls(BudgetGuard({}), opener=opener3)
        glm = Model(
            provider="compatible",
            model="glm-5.4",
            api_base="https://gateway.example/v1",
            api_key="k",
        )
        self.assertEqual(calls3.call(glm, "Return JSON.", {}), {"ok": True})
        payload3 = json.loads(opener3.open.call_args.args[0].data)
        self.assertTrue(payload3["stream"])
        self.assertNotIn("reasoning_effort", payload3)
        self.assertEqual(payload3["max_tokens"], 16384)

        # Magpie stays at DEFAULT_MAGPIE_MAX_TOKENS
        opener4 = Mock()
        opener4.open.return_value = _SseResponse(ok_sse)
        calls4 = Calls(BudgetGuard({}), opener=opener4)
        mp = Model(provider="magpie", model="auto/deepseek-v4.1-flash", api_base="http://127.0.0.1:3425/v1")
        self.assertEqual(calls4.call(mp, "Return JSON.", {}), {"ok": True})
        payload4 = json.loads(opener4.open.call_args.args[0].data)
        self.assertEqual(payload4["max_tokens"], DEFAULT_MAGPIE_MAX_TOKENS)

    def test_param_rebuild_max_completion_tokens_and_clamping_without_collateral_strip(self) -> None:
        seen_payloads: list[dict] = []

        def fake_open(req, timeout=None):
            body = json.loads(req.data.decode("utf-8"))
            seen_payloads.append(body)
            if len(seen_payloads) == 1:
                raise _http_400(
                    req.full_url,
                    "Unsupported parameter: 'max_tokens' is not supported. Use 'max_completion_tokens' instead.",
                )
            if len(seen_payloads) == 2:
                raise _http_400(
                    req.full_url,
                    "Invalid max_completion_tokens value, valid range is [1, 8192].",
                )
            return io.BytesIO(
                json.dumps(
                    {
                        "choices": [{"finish_reason": "stop", "message": {"content": '{"ok":true}'}}],
                        "usage": {"prompt_tokens": 5, "completion_tokens": 5},
                    }
                ).encode("utf-8")
            )

        opener = Mock()
        opener.open.side_effect = fake_open
        calls = Calls(BudgetGuard({}), opener=opener)
        spec = Model(
            provider="openai",
            model="o3-mini",
            api_base="https://api.openai.com/v1",
            api_key="oa-key",
            reasoning_effort="low",
            max_tokens=16384,
            stream=True,
            max_attempts=1,
        )
        res = calls.call(spec, "Return JSON.", {})
        self.assertEqual(res, {"ok": True})
        self.assertEqual(len(seen_payloads), 3)
        # Step 1 -> Step 2: renamed max_tokens to max_completion_tokens without stripping effort/stream
        self.assertIn("max_tokens", seen_payloads[0])
        self.assertNotIn("max_tokens", seen_payloads[1])
        self.assertEqual(seen_payloads[1]["max_completion_tokens"], 16384)
        self.assertEqual(seen_payloads[1]["reasoning_effort"], "low")
        self.assertTrue(seen_payloads[1]["stream"])
        # Step 2 -> Step 3: clamped max_completion_tokens to 8192 without stripping effort/stream
        self.assertEqual(seen_payloads[2]["max_completion_tokens"], 8192)
        self.assertEqual(seen_payloads[2]["reasoning_effort"], "low")
        self.assertTrue(seen_payloads[2]["stream"])
        self.assertEqual(calls.failed_attempts_by_reason.get("param_rebuild"), 2)

    def test_param_rebuild_strips_enable_thinking(self) -> None:
        seen_payloads: list[dict] = []

        def fake_open(req, timeout=None):
            body = json.loads(req.data.decode("utf-8"))
            seen_payloads.append(body)
            if len(seen_payloads) == 1:
                raise _http_400(req.full_url, "Unknown parameter: enable_thinking")
            return io.BytesIO(
                json.dumps(
                    {"choices": [{"finish_reason": "stop", "message": {"content": '{"ok":true}'}}]}
                ).encode("utf-8")
            )

        opener = Mock()
        opener.open.side_effect = fake_open
        calls = Calls(BudgetGuard({}), opener=opener)
        spec = Model(
            provider="compatible",
            model="qwen3.8-flash",
            api_base="https://workspace.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
            api_key="ali-key",
            stream=False,
        )
        self.assertEqual(calls.call(spec, "Return JSON.", {}), {"ok": True})
        self.assertFalse(seen_payloads[0]["enable_thinking"])
        self.assertNotIn("enable_thinking", seen_payloads[1])
        self.assertEqual(seen_payloads[1]["max_tokens"], 16384)

    def test_stream_reader_tracks_delta_reasoning_field(self) -> None:
        sse = _SseResponse(
            [
                b'data: {"choices":[{"delta":{"reasoning":"step one"}}]}\n',
                b'data: {"choices":[{"delta":{"reasoning":" step two"}}]}\n',
                b'data: {"choices":[{"delta":{"content":"{\\"ok\\":1}"},"finish_reason":"stop"}]}\n',
                b"data: [DONE]\n",
            ]
        )
        beats: list[int] = []
        outcome = _read_stream_response(
            sse,
            deadline=time.monotonic() + 30.0,
            idle_timeout=30.0,
            reasoning_guard_seconds=60.0,
            reasoning_stall_seconds=30.0,
            on_heartbeat=lambda: beats.append(1),
        )
        self.assertEqual(outcome.reasoning_chars, len("step one step two"))
        self.assertEqual(outcome.content_chars, len('{"ok":1}'))
        self.assertTrue(beats)

    def test_total_qa_config_no_longer_forces_24576_on_non_magpie(self) -> None:
        roster = Roster.defaults()
        self.assertEqual(roster.total_qa_config()["max_tokens"], 0)
        payload = roster.model_dump(mode="json")
        payload["total_qa"].update(
            adapter="api", provider="magpie", model="glm-5.4", api_base="http://127.0.0.1:3425/v1"
        )
        mp_roster = Roster.model_validate(payload)
        self.assertEqual(mp_roster.total_qa_config()["max_tokens"], 24576)

    def test_model_access_key_local_non_magpie(self) -> None:
        local_compat = Model(provider="compatible", model="m", api_base="http://127.0.0.1:8000/v1")
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(local_compat.access_key(), "local")
            mp = Model(provider="magpie", model="m", api_base="http://127.0.0.1:3425/v1")
            self.assertEqual(mp.access_key(), "magpie")


class TestSharedHttpClientAndDiscovery(unittest.TestCase):
    def setUp(self) -> None:
        reset_endpoint_param_caps()

    def tearDown(self) -> None:
        reset_endpoint_param_caps()

    def test_anthropic_default_max_tokens_is_16384(self) -> None:
        req, proto = build_messages_http_request(
            provider="anthropic",
            model="claude-sonnet-4-20250514",
            api_key="ant-key",
            messages=[{"role": "user", "content": "hi"}],
        )
        self.assertEqual(proto, "anthropic_native")
        self.assertEqual(json.loads(req.data.decode("utf-8"))["max_tokens"], 16384)

    def test_ollama_and_lmstudio_zero_cost(self) -> None:
        raw = {"usage": {"prompt_tokens": 10000, "completion_tokens": 5000}}
        _, _, cost_ollama = extract_usage_and_cost(
            raw, "openai_compat", "qwen2.5-coder:14b", provider="ollama", api_base="http://127.0.0.1:11434/v1"
        )
        _, _, cost_lms = extract_usage_and_cost(
            raw, "openai_compat", "llama3", provider="lmstudio", api_base="http://127.0.0.1:1234/v1"
        )
        _, _, cost_port = extract_usage_and_cost(
            raw, "openai_compat", "qwen2.5-coder:14b", provider="compatible", api_base="http://127.0.0.1:11434/v1"
        )
        self.assertEqual(cost_ollama, 0.0)
        self.assertEqual(cost_lms, 0.0)
        self.assertEqual(cost_port, 0.0)

        # Paid provider still estimates non-zero cost
        _, _, cost_openai = extract_usage_and_cost(
            raw, "openai_compat", "gpt-4.1", provider="openai", api_base="https://api.openai.com/v1"
        )
        self.assertGreater(cost_openai, 0.0)

    def test_local_gateway_semaphore_isolated_by_port(self) -> None:
        with patch.dict(os.environ, {"SE_LOCAL_GATEWAY_MAX_CONCURRENCY": "2"}, clear=False):
            sem_a = get_local_gateway_semaphore("http://127.0.0.1:3425/v1/chat/completions")
            sem_b = get_local_gateway_semaphore("http://127.0.0.1:11434/v1/chat/completions")
            sem_a2 = get_local_gateway_semaphore("http://127.0.0.1:3425/v1/models")
            self.assertIs(sem_a, sem_a2)
            self.assertIsNot(sem_a, sem_b)
            # Exhaust port 3425 semaphore; port 11434 remains acquirable
            self.assertTrue(sem_a.acquire(blocking=False))
            self.assertTrue(sem_a.acquire(blocking=False))
            self.assertFalse(sem_a.acquire(blocking=False))
            self.assertTrue(sem_b.acquire(blocking=False))
            sem_a.release()
            sem_a.release()
            sem_b.release()

    def test_resolve_provider_api_key_local_vs_magpie(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(resolve_provider_api_key("magpie", api_base="http://127.0.0.1:3425/v1"), "magpie")
            self.assertEqual(resolve_provider_api_key("compatible", api_base="http://127.0.0.1:8000/v1"), "local")
            self.assertEqual(resolve_provider_api_key("ollama", api_base="http://127.0.0.1:11434/v1"), "local")
            self.assertEqual(resolve_provider_api_key("lmstudio", api_base="http://127.0.0.1:1234/v1"), "local")

    def test_parse_max_tokens_limit_from_error(self) -> None:
        self.assertEqual(parse_max_tokens_limit_from_error("valid range of max_tokens is [1, 8192]"), 8192)
        self.assertEqual(parse_max_tokens_limit_from_error("max_tokens must be at most 4096"), 4096)
        self.assertEqual(parse_max_tokens_limit_from_error("maximum allowed value is 16384"), 16384)
        self.assertIsNone(parse_max_tokens_limit_from_error("invalid temperature"))

    def test_http_client_call_json_max_completion_tokens_and_stream_and_error_detail(self) -> None:
        client = HttpLlmClient(provider="openai", model="o3-mini", api_key="oa-key")
        seen_bodies: list[dict] = []

        def fake_open(req, *, timeout):
            body = json.loads(req.data.decode("utf-8"))
            seen_bodies.append(body)
            if len(seen_bodies) == 1:
                pad = "x" * 300
                raise _http_400(req.full_url, f"{pad} unsupported max_tokens, use max_completion_tokens")
            if len(seen_bodies) == 2:
                raise _http_400(req.full_url, "max_completion_tokens valid range is [1, 4096]")
            return _SseResponse(
                [
                    b'data: {"choices":[{"delta":{"content":"{\\"ping\\":\\"ok\\"}"},"finish_reason":"stop"}]}\n',
                    b"data: [DONE]\n",
                ]
            )

        with patch("se_llm.http_client.open_http_request", side_effect=fake_open):
            parsed, _, _, _ = client.call_json("sys", "user", max_tokens=16384, stream=True)
        self.assertEqual(parsed, {"ping": "ok"})
        self.assertEqual(seen_bodies[0]["max_tokens"], 16384)
        self.assertEqual(seen_bodies[1]["max_completion_tokens"], 16384)
        self.assertEqual(seen_bodies[1]["response_format"], {"type": "json_object"})
        self.assertEqual(seen_bodies[2]["max_completion_tokens"], 4096)
        self.assertTrue(seen_bodies[2]["stream"])

    def test_discovery_reports_native_ollama_and_lmstudio_providers(self) -> None:
        with patch("se_llm.discovery._http_get_json", return_value=(False, None, "offline")):
            self.assertEqual(probe_ollama()["provider"], "ollama")
            self.assertEqual(probe_lmstudio()["provider"], "lmstudio")


if __name__ == "__main__":
    unittest.main()
