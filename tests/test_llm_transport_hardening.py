"""Regression tests for LLM core transport hardening (P0-1/2/3, P1-4, P2-5/7)."""

from __future__ import annotations

import io
import json
import os
import tempfile
import time
import unittest
from email.message import Message
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError

from deliberation.adapters import api_adapter
from deliberation.adapters.api_adapter import ApiRuntimeAdapter, _parse_sse_chat_completion
from deliberation.adapters.base import AdapterRegistry, _preserve_error_tail
from execution_plane.ai import Calls, Model, _read_stream_response
from model_library import (
    ModelLibraryStore,
    ModelPoolStore,
    _is_small_local_model,
    normalize_pool_entry,
    normalize_slot_spec,
)
from se_contracts.budget import BudgetGuard
from se_contracts.schemas import OrchestratorError
from se_llm.http_client import (
    DEFAULT_ANTHROPIC_API_BASE,
    DEFAULT_DEEPSEEK_API_BASE,
    DEFAULT_GOOGLE_API_BASE,
    DEFAULT_LMSTUDIO_API_BASE,
    DEFAULT_MAGPIE_API_BASE,
    DEFAULT_OLLAMA_API_BASE,
    DEFAULT_OPENAI_API_BASE,
    HttpLlmClient,
    SseStreamError,
    _read_sse_or_json_dict,
    build_messages_http_request,
    extract_usage_and_cost,
    parse_max_tokens_limit_from_error,
    reset_endpoint_param_caps,
    reset_stream_options_caps,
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


class _LineClient:
    def __init__(self, lines: list[bytes]) -> None:
        self._lines = list(lines)

    def readline(self, *args) -> bytes:
        return self._lines.pop(0) if self._lines else b""


def _http_error(url: str, code: int, body: str) -> HTTPError:
    return HTTPError(url, code, "Error", Message(), io.BytesIO(body.encode("utf-8")))


def _ok_json(content: str = '{"ok":true}', *, usage: dict | None = None) -> bytes:
    payload = {
        "choices": [{"finish_reason": "stop", "message": {"content": content}}],
    }
    if usage is not None:
        payload["usage"] = usage
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


class TestProviderSwitchDefaults(unittest.TestCase):
    def test_normalize_slot_spec_resets_foreign_default_base_and_env(self) -> None:
        targets = [
            ("openai", DEFAULT_OPENAI_API_BASE, "OPENAI_API_KEY"),
            ("deepseek", DEFAULT_DEEPSEEK_API_BASE, "DEEPSEEK_API_KEY"),
            ("anthropic", DEFAULT_ANTHROPIC_API_BASE, "ANTHROPIC_API_KEY"),
            ("google", DEFAULT_GOOGLE_API_BASE, "GEMINI_API_KEY"),
            ("ollama", DEFAULT_OLLAMA_API_BASE, "OLLAMA_API_KEY"),
            ("lmstudio", DEFAULT_LMSTUDIO_API_BASE, "OPENAI_API_KEY"),
            ("compatible", "", "OPENAI_API_KEY"),
        ]
        for provider, expected_base, expected_env in targets:
            with self.subTest(provider=provider):
                spec = normalize_slot_spec(
                    {
                        "adapter": "api",
                        "provider": provider,
                        "model": "m",
                        "api_base": DEFAULT_MAGPIE_API_BASE,
                        "api_key_env": "MAGPIE_API_KEY",
                    }
                )
                self.assertEqual(spec["api_base"], expected_base)
                self.assertEqual(spec["api_key_env"], expected_env)

                # Empty submitted fields also fall back to the new provider defaults.
                spec_empty = normalize_slot_spec(
                    {"adapter": "api", "provider": provider, "model": "m", "api_base": "", "api_key_env": ""}
                )
                self.assertEqual(spec_empty["api_base"], expected_base)
                self.assertEqual(spec_empty["api_key_env"], expected_env)

        # Env override for the old provider is also recognized as a foreign default.
        with mock.patch.dict(os.environ, {"MAGPIE_BASE_URL": "http://127.0.0.1:3555/v1"}, clear=False):
            spec = normalize_slot_spec(
                {
                    "adapter": "api",
                    "provider": "openai",
                    "model": "gpt-4.1",
                    "api_base": "http://127.0.0.1:3555/v1",
                    "api_key_env": "MAGPIE_API_KEY",
                }
            )
        self.assertEqual(spec["api_base"], DEFAULT_OPENAI_API_BASE)
        self.assertEqual(spec["api_key_env"], "OPENAI_API_KEY")

    def test_normalize_slot_spec_preserves_custom_base_and_env(self) -> None:
        spec = normalize_slot_spec(
            {
                "adapter": "api",
                "provider": "deepseek",
                "model": "deepseek-chat",
                "api_base": "https://my-gateway.example/v1",
                "api_key_env": "MY_GATEWAY_KEY",
            }
        )
        self.assertEqual(spec["api_base"], "https://my-gateway.example/v1")
        self.assertEqual(spec["api_key_env"], "MY_GATEWAY_KEY")

    def test_model_library_store_update_load_and_expand_reset_stale_magpie(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = Path(tmp) / "_model_library.json"
            store = ModelLibraryStore(settings)
            snap = store.update(
                {
                    "slots": {
                        "engineer": {
                            "adapter": "api",
                            "provider": "openai",
                            "model": "gpt-4.1",
                        }
                    }
                }
            )
            engineer = next(s for s in snap["slots"] if s["slot"] == "engineer")
            self.assertEqual(engineer["api_base"], DEFAULT_OPENAI_API_BASE)
            self.assertEqual(engineer["api_key_env"], "OPENAI_API_KEY")

            l1 = {a["key"]: a for a in store.expand_deliberation_agents()}
            self.assertEqual(l1["specialist:system"]["api_base"], DEFAULT_OPENAI_API_BASE)
            self.assertEqual(l1["specialist:system"]["api_key_env"], "OPENAI_API_KEY")
            l2 = {w["key"]: w for w in store.expand_orchestrator_workers()}
            self.assertEqual(l2["ROLE_TECH_LEAD"]["api_base"], DEFAULT_OPENAI_API_BASE)
            self.assertEqual(l2["ROLE_TECH_LEAD"]["api_key_env"], "OPENAI_API_KEY")
            l3 = store.expand_execution_roster(mode="api")
            system_prod = next(p for p in l3["producers"] if p["discipline"] == "system")
            self.assertEqual(system_prod["api_base"], DEFAULT_OPENAI_API_BASE)
            self.assertEqual(system_prod["api_key_env"], "OPENAI_API_KEY")

            # Stale values persisted on disk are also healed when loading.
            settings.write_text(
                json.dumps(
                    {
                        "active_preset": "custom",
                        "slots": {
                            "architect": {
                                "adapter": "api",
                                "provider": "deepseek",
                                "model": "deepseek-chat",
                                "api_base": DEFAULT_MAGPIE_API_BASE,
                                "api_key_env": "MAGPIE_API_KEY",
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            reloaded = ModelLibraryStore(settings)
            arch = next(s for s in reloaded.get_snapshot()["slots"] if s["slot"] == "architect")
            self.assertEqual(arch["api_base"], DEFAULT_DEEPSEEK_API_BASE)
            self.assertEqual(arch["api_key_env"], "DEEPSEEK_API_KEY")

            # Even a directly mutated in-memory slot is normalized on expand.
            mem = ModelLibraryStore(None)
            mem._slots["architect"] = {
                "adapter": "api",
                "provider": "anthropic",
                "runtime": "api",
                "model": "claude-sonnet-4-20250514",
                "api_base": DEFAULT_MAGPIE_API_BASE,
                "api_key_env": "MAGPIE_API_KEY",
                "api_key": "",
            }
            workers = {w["key"]: w for w in mem.expand_orchestrator_workers()}
            self.assertEqual(workers["ROLE_DAG_ARCHITECT"]["api_base"], DEFAULT_ANTHROPIC_API_BASE)
            self.assertEqual(workers["ROLE_DAG_ARCHITECT"]["api_key_env"], "ANTHROPIC_API_KEY")

    def test_model_pool_entry_update_and_expand_reset_stale_fields(self) -> None:
        entry = normalize_pool_entry(
            {
                "id": "openai::gpt-4.1",
                "adapter": "api",
                "provider": "openai",
                "model": "gpt-4.1",
                "api_base": DEFAULT_MAGPIE_API_BASE,
                "api_key_env": "MAGPIE_API_KEY",
            }
        )
        self.assertEqual(entry["api_base"], DEFAULT_OPENAI_API_BASE)
        self.assertEqual(entry["api_key_env"], "OPENAI_API_KEY")

        with tempfile.TemporaryDirectory() as tmp:
            pool_path = Path(tmp) / "_model_pool.json"
            store = ModelPoolStore(pool_path, auto_discover=False)
            store.update(
                {
                    "models": [
                        {
                            "id": "compatible::custom-model",
                            "adapter": "api",
                            "provider": "compatible",
                            "model": "custom-model",
                            "api_base": DEFAULT_MAGPIE_API_BASE,
                            "api_key_env": "MAGPIE_API_KEY",
                            "enabled": True,
                            "origin": "manual",
                        },
                        {
                            "id": "google::gemini-2.5-pro",
                            "adapter": "api",
                            "provider": "google",
                            "model": "gemini-2.5-pro",
                            "api_base": DEFAULT_MAGPIE_API_BASE,
                            "api_key_env": "MAGPIE_API_KEY",
                            "enabled": True,
                            "origin": "manual",
                        },
                    ]
                }
            )
            snap = store.get_snapshot(refresh=False)
            by_id = {m["id"]: m for m in snap["models"]}
            self.assertEqual(by_id["compatible::custom-model"]["api_base"], "")
            self.assertEqual(by_id["compatible::custom-model"]["api_key_env"], "OPENAI_API_KEY")
            self.assertEqual(by_id["google::gemini-2.5-pro"]["api_base"], DEFAULT_GOOGLE_API_BASE)
            self.assertEqual(by_id["google::gemini-2.5-pro"]["api_key_env"], "GEMINI_API_KEY")

            agents = {a["key"]: a for a in store.expand_deliberation_agents()}
            self.assertTrue(agents)
            roster = store.expand_execution_roster(mode="api")
            producer = roster["producers"][0]
            self.assertNotEqual(producer["api_key_env"], "MAGPIE_API_KEY")

    def test_resolve_provider_api_key_does_not_cross_fallback(self) -> None:
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "sk-openai-only"}, clear=True):
            self.assertEqual(resolve_provider_api_key("magpie"), "magpie")
            self.assertEqual(resolve_provider_api_key("magpie", api_base=DEFAULT_MAGPIE_API_BASE), "magpie")
            self.assertEqual(resolve_provider_api_key("deepseek"), "")
            self.assertEqual(resolve_provider_api_key("google"), "")
            self.assertEqual(resolve_provider_api_key("anthropic"), "")
            self.assertEqual(resolve_provider_api_key("openai"), "sk-openai-only")
            self.assertEqual(resolve_provider_api_key("lmstudio"), "sk-openai-only")
            # Explicit api_key_env pointing to OPENAI_API_KEY remains honoured.
            self.assertEqual(
                resolve_provider_api_key("magpie", api_key_env="OPENAI_API_KEY"),
                "sk-openai-only",
            )

        with mock.patch.dict(
            os.environ,
            {
                "OPENAI_API_KEY": "sk-openai",
                "MAGPIE_API_KEY": "sk-magpie",
                "CUSTOM_GATEWAY_KEY": "sk-custom",
            },
            clear=True,
        ):
            # Stale MAGPIE_API_KEY on an openai provider prefers the current default env.
            self.assertEqual(
                resolve_provider_api_key("openai", api_key_env="MAGPIE_API_KEY"),
                "sk-openai",
            )
            # Custom env names remain fully supported.
            self.assertEqual(
                resolve_provider_api_key("openai", api_key_env="CUSTOM_GATEWAY_KEY"),
                "sk-custom",
            )
            # Explicit OPENAI_API_KEY on magpie still prefers current provider default env.
            self.assertEqual(
                resolve_provider_api_key("magpie", api_key_env="OPENAI_API_KEY"),
                "sk-magpie",
            )

    def test_l1_registry_normalize_resets_stale_magpie_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reg = AdapterRegistry(
                {},
                force_mock=False,
                settings_path=Path(tmp) / "_runtime.json",
            )
            snap = reg.apply_settings(
                {
                    "agents": [
                        {
                            "key": "lead_designer",
                            "adapter": "api",
                            "provider": "openai",
                            "model": "gpt-4.1",
                        }
                    ]
                }
            )
            lead = next(a for a in snap["agents"] if a["key"] == "lead_designer")
            self.assertEqual(lead["api_base"], DEFAULT_OPENAI_API_BASE)
            self.assertEqual(lead["api_key_env"], "OPENAI_API_KEY")
            adp = reg._adapters["lead_designer"]
            self.assertEqual(adp.raw_api_base, DEFAULT_OPENAI_API_BASE)
            self.assertEqual(adp.api_key_env, "OPENAI_API_KEY")

            custom = reg.replace_agent_spec(
                "reviewer:narrative",
                {
                    "adapter": "api",
                    "provider": "deepseek",
                    "model": "deepseek-chat",
                    "api_base": "https://custom.invalid/v1",
                    "api_key_env": "CUSTOM_ENV_NAME",
                },
            )
            self.assertEqual(custom.raw_api_base, "https://custom.invalid/v1")
            self.assertEqual(custom.api_key_env, "CUSTOM_ENV_NAME")


class TestAnthropicNativeEndpointSelection(unittest.TestCase):
    def test_l1_anthropic_official_bases_use_native_messages(self) -> None:
        for base in ("", DEFAULT_ANTHROPIC_API_BASE, "https://api.anthropic.com/v1/", "https://api.anthropic.com"):
            with self.subTest(base=base):
                adapter = ApiRuntimeAdapter(
                    "lead",
                    provider="anthropic",
                    model="claude-sonnet-4-20250514",
                    api_base=base or None,
                    api_key="sk-ant",
                )
                req, protocol = adapter._build_http_request("sk-ant", "step2", "sys", {"x": 1})
                self.assertEqual(protocol, "anthropic_native")
                self.assertEqual(req.full_url, "https://api.anthropic.com/v1/messages")
                self.assertEqual(req.get_header("X-api-key"), "sk-ant")

                http_req, http_proto = build_messages_http_request(
                    provider="anthropic",
                    model="claude-sonnet-4-20250514",
                    api_key="sk-ant",
                    messages=[{"role": "user", "content": "hi"}],
                    api_base=base,
                )
                self.assertEqual(http_proto, "anthropic_native")
                self.assertEqual(http_req.full_url, "https://api.anthropic.com/v1/messages")

    def test_l1_openai_compat_full_endpoint_is_not_double_appended(self) -> None:
        cases = [
            ("openai", "https://api.openai.com/v1/chat/completions", "https://api.openai.com/v1/chat/completions"),
            ("compatible", "https://gw.example/v1/chat/completions/", "https://gw.example/v1/chat/completions"),
            ("compatible", "https://gw.example/v1", "https://gw.example/v1/chat/completions"),
            ("anthropic", "https://proxy.example/v1/chat/completions", "https://proxy.example/v1/chat/completions"),
        ]
        for provider, base, expected in cases:
            with self.subTest(provider=provider, base=base):
                adapter = ApiRuntimeAdapter(
                    "lead",
                    provider=provider,
                    model="m",
                    api_base=base,
                    api_key="k",
                    reasoning_effort="",
                )
                req, protocol = adapter._build_http_request("k", "step2", "sys", {"x": 1})
                self.assertEqual(protocol, "openai_compat")
                self.assertEqual(req.full_url, expected)


class TestStreamingUsageAndCost(unittest.TestCase):
    def setUp(self) -> None:
        reset_stream_options_caps()

    def tearDown(self) -> None:
        reset_stream_options_caps()

    def test_l3_streams_include_usage_and_parses_final_empty_choices_usage_chunk(self) -> None:
        sse_lines = [
            b'data: {"choices":[{"delta":{"content":"{\\"ok\\":true}"},"finish_reason":"stop"}]}\n',
            b'data: {"choices":[],"usage":{"prompt_tokens":1200,"completion_tokens":600}}\n',
            b"data: [DONE]\n",
        ]
        opener = mock.Mock()
        opener.open.return_value = _SseResponse(sse_lines)
        calls = Calls(BudgetGuard({}), opener=opener)
        spec = Model(provider="deepseek", model="deepseek-chat", api_key="k")
        self.assertEqual(calls.call(spec, "Return JSON.", {}), {"ok": True})
        payload = json.loads(opener.open.call_args.args[0].data)
        self.assertTrue(payload["stream"])
        self.assertEqual(payload["stream_options"], {"include_usage": True})
        self.assertAlmostEqual(calls.cost, 0.000984, places=6)
        self.assertNotEqual(calls.cost, 0.01)

        outcome = _read_stream_response(
            _SseResponse(sse_lines),
            deadline=time.monotonic() + 30.0,
            idle_timeout=30.0,
        )
        self.assertEqual(outcome.raw["usage"], {"prompt_tokens": 1200, "completion_tokens": 600})

    def test_l3_stream_options_400_retry_drops_only_stream_options_and_caches(self) -> None:
        endpoint = "https://stream-opt.l3.invalid/v1"
        seen_payloads: list[dict] = []

        def fake_open(req, timeout=None):
            body = json.loads(req.data.decode("utf-8"))
            seen_payloads.append(body)
            if "stream_options" in body:
                raise _http_error(
                    req.full_url,
                    400,
                    json.dumps({"error": {"message": "Unsupported parameter: stream_options / include_usage"}}),
                )
            return _SseResponse(
                [
                    b'data: {"choices":[{"delta":{"content":"{\\"ok\\":true}"},"finish_reason":"stop"}]}\n',
                    b'data: {"choices":[],"usage":{"prompt_tokens":10,"completion_tokens":5}}\n',
                    b"data: [DONE]\n",
                ]
            )

        opener = mock.Mock()
        opener.open.side_effect = fake_open
        calls = Calls(BudgetGuard({}), opener=opener)
        spec = Model(
            provider="compatible",
            model="compat-model",
            api_base=endpoint,
            api_key="k",
            reasoning_effort="low",
        )
        self.assertEqual(calls.call(spec, "Return JSON.", {}), {"ok": True})
        self.assertEqual(len(seen_payloads), 2)
        self.assertEqual(seen_payloads[0]["stream_options"], {"include_usage": True})
        self.assertTrue(seen_payloads[0]["stream"])
        self.assertNotIn("stream_options", seen_payloads[1])
        self.assertTrue(seen_payloads[1]["stream"])
        self.assertEqual(seen_payloads[1]["reasoning_effort"], "low")
        self.assertEqual(seen_payloads[1]["response_format"], {"type": "json_object"})
        self.assertGreater(seen_payloads[1]["max_tokens"], 0)
        self.assertEqual(calls.failed_attempts_by_reason.get("param_rebuild"), 1)

        # Second call hits the cached capacity and never sends stream_options again.
        seen_payloads.clear()
        calls2 = Calls(BudgetGuard({}), opener=opener)
        self.assertEqual(calls2.call(spec, "Return JSON.", {}), {"ok": True})
        self.assertEqual(len(seen_payloads), 1)
        self.assertNotIn("stream_options", seen_payloads[0])
        self.assertTrue(seen_payloads[0]["stream"])

    def test_shared_http_client_stream_options_fallback_and_cache(self) -> None:
        client = HttpLlmClient(
            provider="openai",
            model="o3-mini",
            api_base="https://stream-opt.http.invalid/v1",
            api_key="k",
        )
        seen_payloads: list[dict] = []

        def fake_open(req, *, timeout):
            body = json.loads(req.data.decode("utf-8"))
            seen_payloads.append(body)
            if "stream_options" in body:
                raise _http_error(req.full_url, 400, '{"error":{"message":"Unknown field: stream_options"}}')
            return _SseResponse(
                [
                    b'data: {"choices":[{"delta":{"content":"{\\"ping\\":\\"ok\\"}"},"finish_reason":"stop"}]}\n',
                    b'data: {"choices":[],"usage":{"prompt_tokens":20,"completion_tokens":10}}\n',
                    b"data: [DONE]\n",
                ]
            )

        with mock.patch("se_llm.http_client.open_http_request", side_effect=fake_open):
            parsed, pt, ct, _cost = client.call_json("sys", "user", stream=True)
        self.assertEqual(parsed, {"ping": "ok"})
        self.assertEqual((pt, ct), (20, 10))
        self.assertEqual(seen_payloads[0]["stream_options"], {"include_usage": True})
        self.assertNotIn("stream_options", seen_payloads[1])
        self.assertTrue(seen_payloads[1]["stream"])

        seen_payloads.clear()
        with mock.patch("se_llm.http_client.open_http_request", side_effect=fake_open):
            parsed2, _, _, _ = client.call_json("sys", "user", stream=True)
        self.assertEqual(parsed2, {"ping": "ok"})
        self.assertEqual(len(seen_payloads), 1)
        self.assertNotIn("stream_options", seen_payloads[0])

    def test_extract_usage_and_cost_missing_usage_never_fakes_one_cent(self) -> None:
        raw = {"choices": [{"message": {"content": "hello world"}}]}
        with self.assertLogs("se_llm.http_client", level="WARNING"):
            pt, ct, cost = extract_usage_and_cost(
                raw,
                "openai_compat",
                "gpt-4o",
                provider="openai",
                request_text="prompt text " * 100,
            )
        self.assertGreater(pt, 0)
        self.assertGreater(ct, 0)
        self.assertGreater(cost, 0.0)
        self.assertNotEqual(cost, 0.01)
        self.assertLess(cost, 0.01)

        with self.assertLogs("se_llm.http_client", level="WARNING"):
            self.assertEqual(extract_usage_and_cost({}, "openai_compat", "gpt-4o"), (0, 0, 0.0))

        # Local providers remain zero cost even when usage is missing.
        with self.assertLogs("se_llm.http_client", level="WARNING"):
            _, _, local_cost = extract_usage_and_cost(
                raw, "openai_compat", "qwen2.5:7b", provider="ollama", api_base=DEFAULT_OLLAMA_API_BASE
            )
        self.assertEqual(local_cost, 0.0)

    def test_l1_sse_parser_reads_usage_chunk_with_empty_choices(self) -> None:
        body = (
            b'data: {"model":"m-1","choices":[{"delta":{"content":"{\\"ok\\":1}"},"finish_reason":"stop"}]}\n'
            b'data: {"choices":[],"usage":{"prompt_tokens":30,"completion_tokens":7}}\n'
            b"data: [DONE]\n"
        )
        parsed = _parse_sse_chat_completion(body)
        self.assertEqual(parsed["choices"][0]["delta"]["content"], '{"ok":1}')
        self.assertEqual(parsed["usage"], {"prompt_tokens": 30, "completion_tokens": 7})
        self.assertEqual(parsed["model"], "m-1")


class TestUpstreamErrorDetails(unittest.TestCase):
    def test_l3_http_error_preserves_upstream_message_and_summary(self) -> None:
        body = json.dumps(
            {
                "error": {
                    "message": "backend exploded: invalid gateway state",
                    "token": "sk-supersecretsecretsecret1234",
                }
            }
        )
        opener = mock.Mock()
        opener.open.side_effect = _http_error("https://err.unit.invalid/v1/chat/completions", 500, body)
        calls = Calls(BudgetGuard({}), opener=opener)
        spec = Model(
            provider="compatible",
            model="test-model",
            api_base="https://err.unit.invalid/v1",
            api_key="k",
            stream=False,
            max_attempts=1,
            retry_backoff_sec=0,
        )
        with self.assertRaises(OrchestratorError) as ctx:
            calls.call(spec, "Return JSON.", {})
        err = ctx.exception
        self.assertEqual(err.code, "ERR_EXEC_AI_PROVIDER")
        self.assertEqual(err.details["upstream_status"], 500)
        self.assertIn("backend exploded", err.details["upstream_message"])
        self.assertLessEqual(len(err.details["upstream_message"]), 500)
        self.assertIn("HTTP 500", err.message)
        self.assertIn("backend exploded", err.message)
        self.assertNotIn("sk-supersecretsecretsecret1234", json.dumps(err.to_dict()))

    def test_l3_sse_error_chunk_is_diagnosable(self) -> None:
        opener = mock.Mock()
        opener.open.return_value = _SseResponse(
            [b'data: {"error":{"message":"upstream stream boom"}}\n']
        )
        calls = Calls(BudgetGuard({}), opener=opener)
        spec = Model(provider="deepseek", model="deepseek-chat", api_key="k", stream=True, max_attempts=1)
        with self.assertRaises(OrchestratorError) as ctx:
            calls.call(spec, "Return JSON.", {})
        err = ctx.exception
        self.assertEqual(err.code, "ERR_EXEC_AI_PROVIDER")
        self.assertEqual(err.details["reason"], "upstream_stream_error")
        self.assertIn("upstream stream boom", err.details["upstream_message"])

    def test_l1_api_adapter_preserves_tail_and_structured_detail(self) -> None:
        tail_marker = "TAIL_MARKER_98765"
        body = json.dumps({"error": {"message": "x" * 500 + tail_marker}})
        adapter = ApiRuntimeAdapter(
            "lead",
            provider="openai",
            model="test-model",
            api_base="https://err.unit.invalid/v1",
            api_key="sk-test",
            max_retries=0,
            backoff_base_sec=0.0,
        )
        with mock.patch.object(
            api_adapter,
            "_open_http_request",
            side_effect=_http_error("https://err.unit.invalid/v1/chat/completions", 502, body),
        ):
            resp = adapter.invoke("step2", "sys", {"x": 1}, max_attempts=1)
        self.assertFalse(resp.ok)
        self.assertEqual(resp.upstream_status, 502)
        self.assertIn(tail_marker, resp.error_message)
        self.assertIn(tail_marker, resp.error_detail)
        self.assertGreater(len(resp.error_message), 320)
        self.assertGreater(len(resp.error_detail), 320)

    def test_failover_event_reason_keeps_tail(self) -> None:
        text = "HEAD_PART " + ("x" * 600) + " TAIL_MARKER"
        preserved = _preserve_error_tail(text, 200)
        self.assertIn("TAIL_MARKER", preserved)
        self.assertIn("HEAD_PART", preserved)
        self.assertLessEqual(len(preserved), 200)

    def test_http_client_ping_preserves_long_http_error_tail(self) -> None:
        client = HttpLlmClient(
            provider="compatible",
            model="m",
            api_base="https://ping.unit.invalid/v1",
            api_key="k",
        )
        body = json.dumps({"error": {"message": "x" * 500 + "PING_TAIL_MARKER"}})
        with mock.patch(
            "se_llm.http_client.open_http_request",
            side_effect=_http_error("https://ping.unit.invalid/v1/chat/completions", 401, body),
        ):
            result = client.ping()
        self.assertFalse(result["ok"])
        self.assertEqual(result["upstream_status"], 401)
        self.assertIn("PING_TAIL_MARKER", result["error_message"])
        self.assertIn("PING_TAIL_MARKER", result["error_detail"])
        self.assertGreater(len(result["error_message"]), 240)


class Test400ParameterDowngrades(unittest.TestCase):
    def setUp(self) -> None:
        reset_endpoint_param_caps()

    def tearDown(self) -> None:
        reset_endpoint_param_caps()

    def test_call_json_max_tokens_400_without_numeric_limit_rebuilds(self) -> None:
        client = HttpLlmClient(provider="openai", model="gpt-4o", api_key="k")
        seen: list[dict] = []

        def fake_open(req, *, timeout):
            body = json.loads(req.data.decode("utf-8"))
            seen.append(body)
            if len(seen) == 1:
                raise _http_error(req.full_url, 400, '{"error":{"message":"Unsupported parameter: max_tokens"}}')
            return io.BytesIO(_ok_json(usage={"prompt_tokens": 5, "completion_tokens": 5}))

        with mock.patch("se_llm.http_client.open_http_request", side_effect=fake_open):
            parsed, pt, ct, cost = client.call_json("sys", "user", max_tokens=4096)
        self.assertEqual(parsed, {"ok": True})
        self.assertEqual((pt, ct), (5, 5))
        self.assertGreater(cost, 0.0)
        self.assertEqual(seen[0]["max_tokens"], 4096)
        self.assertNotIn("max_tokens", seen[1])
        self.assertNotIn("max_completion_tokens", seen[1])

    def test_call_json_google_native_400_max_output_tokens(self) -> None:
        self.assertEqual(
            parse_max_tokens_limit_from_error(
                "Invalid value at 'generation_config.maxOutputTokens' (TYPE_INTEGER), must be <= 4096"
            ),
            4096,
        )
        client = HttpLlmClient(provider="google", model="gemini-2.5-pro", api_key="k")
        seen: list[dict] = []

        def fake_open(req, *, timeout):
            body = json.loads(req.data.decode("utf-8"))
            seen.append(body)
            if len(seen) == 1:
                raise _http_error(
                    req.full_url,
                    400,
                    "Invalid value at 'generation_config.maxOutputTokens' (TYPE_INTEGER), must be <= 4096",
                )
            return io.BytesIO(
                json.dumps(
                    {
                        "candidates": [
                            {
                                "finishReason": "STOP",
                                "content": {"parts": [{"text": '{"ok":true}'}]},
                            }
                        ],
                        "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 5},
                    }
                ).encode("utf-8")
            )

        with mock.patch("se_llm.http_client.open_http_request", side_effect=fake_open):
            parsed, _, _, _ = client.call_json("sys", "user", max_tokens=16384)
        self.assertEqual(parsed, {"ok": True})
        self.assertEqual(seen[0]["generationConfig"]["maxOutputTokens"], 16384)
        self.assertEqual(seen[1]["generationConfig"]["maxOutputTokens"], 4096)

        # Unsupported maxOutputTokens without a numeric cap drops the field.
        client2 = HttpLlmClient(provider="google", model="gemini-2.5-pro", api_key="k")
        seen2: list[dict] = []

        def fake_open2(req, *, timeout):
            body = json.loads(req.data.decode("utf-8"))
            seen2.append(body)
            if len(seen2) == 1:
                raise _http_error(req.full_url, 400, '{"error":{"message":"Unknown field: maxOutputTokens"}}')
            return io.BytesIO(
                json.dumps(
                    {
                        "candidates": [
                            {"finishReason": "STOP", "content": {"parts": [{"text": '{"ok":true}'}]}}
                        ]
                    }
                ).encode("utf-8")
            )

        with mock.patch("se_llm.http_client.open_http_request", side_effect=fake_open2):
            parsed2, _, _, _ = client2.call_json("sys", "user", max_tokens=8192)
        self.assertEqual(parsed2, {"ok": True})
        self.assertNotIn("maxOutputTokens", seen2[1].get("generationConfig", {}))

    def test_l3_google_native_400_max_output_tokens_rebuilds(self) -> None:
        seen: list[dict] = []

        def fake_open(req, timeout=None):
            body = json.loads(req.data.decode("utf-8"))
            seen.append(body)
            if len(seen) == 1:
                raise _http_error(req.full_url, 400, '{"error":{"message":"Unknown field: maxOutputTokens"}}')
            return io.BytesIO(
                json.dumps(
                    {
                        "candidates": [
                            {"finishReason": "STOP", "content": {"parts": [{"text": '{"ok":true}'}]}}
                        ]
                    }
                ).encode("utf-8")
            )

        opener = mock.Mock()
        opener.open.side_effect = fake_open
        calls = Calls(BudgetGuard({}), opener=opener)
        spec = Model(
            provider="google",
            model="gemini-2.5-pro",
            api_key="goog-key",
            max_attempts=1,
            stream=False,
        )
        self.assertEqual(calls.call(spec, "Return JSON.", {}), {"ok": True})
        self.assertIn("maxOutputTokens", seen[0]["generationConfig"])
        self.assertNotIn("maxOutputTokens", seen[1].get("generationConfig", {}))

    def test_l1_google_native_400_max_output_tokens_rebuilds(self) -> None:
        seen: list[dict] = []

        def fake_open(req, *, timeout):
            body = json.loads(req.data.decode("utf-8"))
            seen.append(body)
            if len(seen) == 1:
                return io.BytesIO(
                    json.dumps(
                        {
                            "candidates": [
                                {
                                    "finishReason": "MAX_TOKENS",
                                    "content": {"parts": [{"text": '{"a":'}]},
                                }
                            ]
                        }
                    ).encode("utf-8")
                )
            if len(seen) == 2:
                raise _http_error(req.full_url, 400, '{"error":{"message":"Unknown field: maxOutputTokens"}}')
            return io.BytesIO(
                json.dumps(
                    {
                        "candidates": [
                            {"finishReason": "STOP", "content": {"parts": [{"text": '{"ok":true}'}]}}
                        ]
                    }
                ).encode("utf-8")
            )

        adapter = ApiRuntimeAdapter(
            "lead",
            provider="google",
            model="gemini-2.5-pro",
            api_key="goog-key",
            max_retries=0,
            backoff_base_sec=0.0,
        )
        with mock.patch.object(api_adapter, "_open_http_request", side_effect=fake_open):
            out = adapter.invoke("step2", "sys", {"x": 1}, max_attempts=1)
        self.assertTrue(out.ok, out.error_message)
        self.assertNotIn("maxOutputTokens", seen[0].get("generationConfig", {}))
        self.assertEqual(seen[1]["generationConfig"]["maxOutputTokens"], 8192)
        self.assertNotIn("maxOutputTokens", seen[2].get("generationConfig", {}))

    def test_read_sse_or_json_dict_raises_on_error_chunk(self) -> None:
        resp = _LineClient([b'data: {"error":{"message":"quota exceeded"}}\n'])
        with self.assertRaises(SseStreamError) as ctx:
            _read_sse_or_json_dict(resp, 5.0)
        self.assertIn("quota exceeded", str(ctx.exception))
        self.assertIsInstance(ctx.exception, RuntimeError)

        plain = io.BytesIO(b'{"error":{"message":"bad api key"}}')
        with self.assertRaises(SseStreamError) as ctx2:
            _read_sse_or_json_dict(plain, 5.0)
        self.assertIn("bad api key", str(ctx2.exception))

        # Normal final usage chunk with empty choices is parsed and retained.
        ok_resp = _LineClient(
            [
                b'data: {"choices":[{"delta":{"content":"hi"}}]}\n',
                b'data: {"choices":[],"usage":{"prompt_tokens":3,"completion_tokens":2}}\n',
                b"data: [DONE]\n",
            ]
        )
        parsed = _read_sse_or_json_dict(ok_resp, 5.0)
        self.assertEqual(parsed["usage"], {"prompt_tokens": 3, "completion_tokens": 2})
        self.assertEqual(parsed["choices"][0]["message"]["content"], "hi")


class TestSmallModelSizeDetection(unittest.TestCase):
    def test_small_local_size_pattern_covers_14b_32b_72b_etc(self) -> None:
        for model in (
            "qwen2.5-coder:14b",
            "qwen2.5:7b",
            "qwen3-8b",
            "llama-3.1-14b-instruct",
            "qwen2.5:32b",
            "llama3:70b",
            "qwen2.5:72b",
            "qwen2.5-coder:13b",
        ):
            with self.subTest(model=model):
                self.assertTrue(_is_small_local_model({"model": model}))
        for model in ("gpt-4.1", "claude-sonnet-4-20250514", "deepseek-chat", "qwen3-235b-a22b", "model14b"):
            with self.subTest(model=model):
                self.assertFalse(_is_small_local_model({"model": model}))


if __name__ == "__main__":
    unittest.main()
