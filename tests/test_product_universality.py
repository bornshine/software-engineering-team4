"""Comprehensive unit tests for product universality across multi-vendor native HTTP APIs and model pool defaults.

Zero real network calls: all HTTP transports are mocked.
Covers:
1. se_llm.http_client native Google Gemini + Anthropic multi-turn/multimodal request & response normalization.
2. se_contracts.level2_qa native Google Gemini + Anthropic HTTP QA review, vision blocks, retries, truncation, errors.
3. se_contracts.scenario_runner native Google Gemini + Anthropic scenario & seam scenario authoring.
4. execution_plane.ai native Google Gemini + Anthropic + Ollama/LM Studio config validation, key resolution, dispatch, truncation.
5. orchestrator.verifier.qa_client & orchestrator.architect_registry native Google/Anthropic configuration & switching.
6. model_library.ModelPoolStore universal discovery defaults, CLI misclassification fix, BANNED_MODELS enforcement, no dead dev-only models.
"""

from __future__ import annotations

import ast
import base64
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from execution_plane.ai import Calls, Model, Roster, validated_roster
from model_library import (
    GATEWAY_SKIP_PATTERNS,
    MODEL_LIBRARY_PRESETS,
    ModelPoolStore,
    UNAVAILABLE_MAGPIE_MODELS,
    filter_auto_discovered_entries,
    is_cli_pool_entry,
    normalize_slot_spec,
)
from orchestrator.architect_registry import ArchitectModelRegistry
from orchestrator.verifier.qa_client import QaModelRegistry
from se_contracts import level2_qa as qa
from se_contracts.budget import BudgetGuard
from se_contracts.handoff import load_handoff_bundle
from se_contracts.model_pool import BANNED_MODELS, is_banned_model
from se_contracts.scenario_runner import (
    _author_one_seam_scenario_via_llm,
    _author_scenarios_via_llm,
    author_scenarios_for_sys,
)
from se_contracts.schemas import (
    EventContractItem,
    InputActionDef,
    OrchestratorError,
    StateContractItem,
    StateEventsContract,
)
from se_llm.http_client import (
    DEFAULT_ANTHROPIC_API_BASE,
    DEFAULT_GOOGLE_API_BASE,
    HttpLlmClient,
    build_messages_http_request,
    extract_llm_content,
    normalize_llm_response_to_choices,
    reset_endpoint_param_caps,
    resolve_provider_api_key,
)
from tests import test_l2_l3_model_resilience as resilience

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
TINY_PNG_B64 = base64.b64encode(b"\x89PNG\r\n\x1a\nfake-png-bytes").decode("ascii")


class _FakeHttpResponse:
    def __init__(self, payload: dict) -> None:
        self._body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            chunk, self._body = self._body, b""
            return chunk
        chunk, self._body = self._body[:size], self._body[size:]
        return chunk

    def __enter__(self) -> "_FakeHttpResponse":
        return self

    def __exit__(self, *args) -> bool:
        return False


class TestSharedHttpClientMultiVendor(unittest.TestCase):
    def test_google_native_multiturn_and_multimodal_request_and_response(self) -> None:
        messages = [
            {"role": "system", "content": "你是审阅员"},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "请检查截图"},
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{TINY_PNG_B64}"}},
                ],
            },
            {"role": "assistant", "content": '{"partial": true}'},
            {"role": "user", "content": "补全字段"},
        ]
        req, proto = build_messages_http_request(
            provider="gemini",
            model="models/gemini-2.5-pro",
            api_key="goog-test-key",
            messages=messages,
            api_base="",
            temperature=0.1,
            max_tokens=8192,
        )
        self.assertEqual(proto, "google_native")
        self.assertEqual(
            req.full_url,
            f"{DEFAULT_GOOGLE_API_BASE}/models/gemini-2.5-pro:generateContent",
        )
        self.assertEqual(req.get_header("X-goog-api-key"), "goog-test-key")
        body = json.loads(req.data.decode("utf-8"))
        self.assertEqual(body["systemInstruction"]["parts"][0]["text"], "你是审阅员")
        self.assertEqual([c["role"] for c in body["contents"]], ["user", "model", "user"])
        self.assertEqual(body["contents"][0]["parts"][1]["inline_data"]["mime_type"], "image/png")
        self.assertEqual(body["contents"][0]["parts"][1]["inline_data"]["data"], TINY_PNG_B64)
        self.assertEqual(body["generationConfig"]["responseMimeType"], "application/json")
        self.assertEqual(body["generationConfig"]["maxOutputTokens"], 8192)

        # Response extraction skips Gemini thought parts and maps MAX_TOKENS -> length
        raw_resp = {
            "candidates": [
                {
                    "finishReason": "MAX_TOKENS",
                    "content": {
                        "parts": [
                            {"thought": True, "text": "internal chain of thought"},
                            {"text": '{"ok": true}'},
                        ]
                    },
                }
            ],
            "usageMetadata": {"promptTokenCount": 120, "candidatesTokenCount": 40},
        }
        self.assertEqual(extract_llm_content(raw_resp, "google_native"), '{"ok": true}')
        norm = normalize_llm_response_to_choices(raw_resp, "google_native")
        self.assertEqual(norm["choices"][0]["message"]["content"], '{"ok": true}')
        self.assertEqual(norm["choices"][0]["finish_reason"], "length")
        self.assertEqual(norm["choices"][0]["reasoning_len"], len("internal chain of thought"))

    def test_anthropic_native_official_base_and_multimodal_request_and_response(self) -> None:
        messages = [
            {"role": "system", "content": "严格 JSON"},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "审阅画面"},
                    {"type": "image_url", "image_url": {"url": f"data:image/webp;base64,{TINY_PNG_B64}"}},
                ],
            },
        ]
        # Both empty api_base and explicit https://api.anthropic.com/v1 route to /v1/messages
        for raw_base in ("", DEFAULT_ANTHROPIC_API_BASE, "https://api.anthropic.com"):
            with self.subTest(api_base=raw_base):
                req, proto = build_messages_http_request(
                    provider="claude",
                    model="claude-sonnet-4-20250514",
                    api_key="ant-test-key",
                    messages=messages,
                    api_base=raw_base,
                    temperature=0.1,
                    max_tokens=4096,
                )
                self.assertEqual(proto, "anthropic_native")
                self.assertEqual(req.full_url, "https://api.anthropic.com/v1/messages")
                self.assertEqual(req.get_header("X-api-key"), "ant-test-key")
                self.assertEqual(req.get_header("Anthropic-version"), "2023-06-01")
                body = json.loads(req.data.decode("utf-8"))
                self.assertEqual(body["model"], "claude-sonnet-4-20250514")
                self.assertEqual(body["max_tokens"], 4096)
                self.assertEqual(body["messages"][0]["content"][1]["type"], "image")
                self.assertEqual(body["messages"][0]["content"][1]["source"]["media_type"], "image/webp")

        raw_resp = {
            "model": "claude-sonnet-4-20250514",
            "stop_reason": "end_turn",
            "content": [
                {"type": "thinking", "thinking": "deliberate"},
                {"type": "text", "text": '{"decision":"PASS"}'},
            ],
            "usage": {"input_tokens": 50, "output_tokens": 20},
        }
        norm = normalize_llm_response_to_choices(raw_resp, "anthropic_native")
        self.assertEqual(norm["choices"][0]["message"]["content"], '{"decision":"PASS"}')
        self.assertEqual(norm["choices"][0]["finish_reason"], "stop")
        self.assertEqual(norm["choices"][0]["reasoning_len"], len("deliberate"))

    def test_provider_api_key_resolution_supports_aliases(self) -> None:
        with patch.dict(os.environ, {"GOOGLE_API_KEY": "g-alt", "ANTHROPIC_API_KEY": "a-key"}, clear=True):
            self.assertEqual(resolve_provider_api_key("gemini"), "g-alt")
            self.assertEqual(resolve_provider_api_key("google"), "g-alt")
            self.assertEqual(resolve_provider_api_key("claude"), "a-key")
            self.assertEqual(resolve_provider_api_key("anthropic"), "a-key")
            self.assertEqual(resolve_provider_api_key("ollama"), "local")
            self.assertEqual(resolve_provider_api_key("lmstudio"), "local")


class TestLevel2QaNativeProviders(unittest.TestCase):
    def setUp(self) -> None:
        reset_endpoint_param_caps()
        self.addCleanup(reset_endpoint_param_caps)
        self.case = resilience.TestL2QAModelResilience()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.pass_json = json.dumps(
            {
                "decision": "PASS",
                "findings": [{"ac_id": "SYS-001-AC1", "result": "PASS", "evidence": "所有规则已核验"}],
                "notes": "native ok",
            },
            ensure_ascii=False,
        )

    def tearDown(self) -> None:
        reset_endpoint_param_caps()

    def test_resolve_l2_qa_route_native_defaults(self) -> None:
        g_route = qa.resolve_l2_qa_route({"provider": "gemini", "model": "gemini-2.5-pro"}, is_mock_mode=False)
        self.assertEqual(g_route["provider"], "google")
        self.assertEqual(g_route["api_base"], DEFAULT_GOOGLE_API_BASE)

        a_route = qa.resolve_l2_qa_route({"provider": "anthropic", "model": "claude-sonnet-4-20250514"}, is_mock_mode=False)
        self.assertEqual(a_route["provider"], "anthropic")
        self.assertEqual(a_route["api_base"], DEFAULT_ANTHROPIC_API_BASE)

    def test_run_level2_qa_native_google_gemini_stream_fallback_and_vision(self) -> None:
        c = self.case
        img_rel = "game/assets/art/preview.png"
        img_path = c.workdir / img_rel
        img_path.parent.mkdir(parents=True, exist_ok=True)
        img_path.write_bytes(base64.b64decode(TINY_PNG_B64))

        seen_reqs = []

        def fake_open(req, *, timeout):
            seen_reqs.append((req, timeout))
            return _FakeHttpResponse(
                {
                    "candidates": [
                        {
                            "finishReason": "STOP",
                            "content": {"parts": [{"text": self.pass_json}]},
                        }
                    ],
                    "usageMetadata": {"promptTokenCount": 200, "candidatesTokenCount": 50},
                }
            )

        with patch.dict(os.environ, {"GOOGLE_API_KEY": "goog-live-key"}, clear=True), patch(
            "se_contracts.level2_qa.open_http_request", side_effect=fake_open
        ):
            report = qa.run_level2_qa(
                c.task,
                c.ctx,
                c.l1,
                c.bundle,
                c.workdir,
                changed_files=[c.sys_rel, img_rel],
                is_mock_mode=False,
                qa_config={
                    "mode": "api",
                    "provider": "google",
                    "model": "gemini-2.5-pro",
                    "stream": True,  # graceful non-stream fallback on native Gemini
                    "vision": True,
                },
            )

        self.assertEqual(report.decision, "PASS")
        self.assertEqual(report.reviewer_model, "gemini-2.5-pro")
        self.assertEqual(len(seen_reqs), 1)
        req, _timeout = seen_reqs[0]
        self.assertIn("generativelanguage.googleapis.com/v1beta/models/gemini-2.5-pro:generateContent", req.full_url)
        self.assertEqual(req.get_header("X-goog-api-key"), "goog-live-key")
        payload = json.loads(req.data.decode("utf-8"))
        self.assertIn("systemInstruction", payload)
        user_parts = payload["contents"][0]["parts"]
        self.assertTrue(any("inline_data" in p for p in user_parts), "Expected vision image inline_data part")

    def test_run_level2_qa_native_anthropic_and_400_temp_retry(self) -> None:
        c = self.case
        seen_reqs = []

        def fake_open(req, *, timeout):
            seen_reqs.append(req)
            if len(seen_reqs) == 1:
                raise HTTPError(
                    req.full_url,
                    400,
                    "Bad Request",
                    {},
                    io.BytesIO(b'{"error":{"message":"temperature is not supported for this model"}}'),
                )
            return _FakeHttpResponse(
                {
                    "model": "claude-sonnet-4-20250514",
                    "stop_reason": "end_turn",
                    "content": [{"type": "text", "text": self.pass_json}],
                    "usage": {"input_tokens": 180, "output_tokens": 60},
                }
            )

        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "ant-live-key"}, clear=True), patch(
            "se_contracts.level2_qa.open_http_request", side_effect=fake_open
        ):
            report = qa.run_level2_qa(
                c.task,
                c.ctx,
                c.l1,
                c.bundle,
                c.workdir,
                changed_files=[c.sys_rel],
                is_mock_mode=False,
                qa_config={
                    "mode": "api",
                    "provider": "anthropic",
                    "model": "claude-sonnet-4-20250514",
                    "max_attempts": 2,
                    "api_backoff": {"max_retries": 1, "base_sec": 0},
                },
            )

        self.assertEqual(report.decision, "PASS")
        self.assertEqual(len(seen_reqs), 2)
        self.assertEqual(seen_reqs[0].full_url, "https://api.anthropic.com/v1/messages")
        self.assertEqual(seen_reqs[0].get_header("X-api-key"), "ant-live-key")
        self.assertEqual(seen_reqs[0].get_header("Anthropic-version"), "2023-06-01")
        self.assertIn("temperature", json.loads(seen_reqs[0].data.decode("utf-8")))
        self.assertNotIn("temperature", json.loads(seen_reqs[1].data.decode("utf-8")))

    def test_run_level2_qa_native_anthropic_truncation_and_missing_key_errors(self) -> None:
        c = self.case
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(OrchestratorError) as missing_ctx:
                qa.run_level2_qa(
                    c.task,
                    c.ctx,
                    c.l1,
                    c.bundle,
                    c.workdir,
                    changed_files=[c.sys_rel],
                    is_mock_mode=False,
                    qa_config={"mode": "api", "provider": "anthropic", "model": "claude-sonnet-4-20250514"},
                )
            self.assertEqual(missing_ctx.exception.code, "ERR_L2_QA_MODEL_FAILED")
            self.assertEqual(missing_ctx.exception.details["reason"], "missing_api_key")
            self.assertIn("ANTHROPIC_API_KEY", missing_ctx.exception.message)

        truncated_resp = _FakeHttpResponse(
            {
                "model": "claude-sonnet-4-20250514",
                "stop_reason": "max_tokens",
                "content": [{"type": "text", "text": '{"decision":"PASS"'}],
            }
        )
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "ant-live-key"}, clear=True), patch(
            "se_contracts.level2_qa.open_http_request", return_value=truncated_resp
        ):
            with self.assertRaises(OrchestratorError) as trunc_ctx:
                qa.run_level2_qa(
                    c.task,
                    c.ctx,
                    c.l1,
                    c.bundle,
                    c.workdir,
                    changed_files=[c.sys_rel],
                    is_mock_mode=False,
                    qa_config={"mode": "api", "provider": "anthropic", "model": "claude-sonnet-4-20250514"},
                )
            self.assertEqual(trunc_ctx.exception.code, "ERR_L2_QA_MODEL_FAILED")
            self.assertEqual(trunc_ctx.exception.details["reason"], "length")


class TestScenarioRunnerNativeProviders(unittest.TestCase):
    def setUp(self) -> None:
        self.bundle = load_handoff_bundle(FIXTURE)
        deliverables = self.bundle.system_requirements.stage_deliverables
        self.sys_item = deliverables[-1]
        states = [
            StateContractItem(id=st.id, value_type=st.value_type, owner_req=d.req_id, meaning=st.meaning)
            for d in deliverables
            for st in d.exposed_state_ids
        ]
        events = [
            EventContractItem(id=ev.id, owner_req=d.req_id, meaning=ev.meaning)
            for d in deliverables
            for ev in d.emitted_event_ids
        ]
        inputs = [
            InputActionDef(id=inp, req_id=self.sys_item.req_id, source_text=inp)
            for inp in self.sys_item.inputs
        ]
        self.contract = StateEventsContract(source_sha256="test-sha", states=states, events=events, inputs=inputs)

    def _sample_scenario_json(self) -> str:
        st_id = self.sys_item.exposed_state_ids[0].id
        inp_id = self.sys_item.inputs[0]
        ev_id = self.sys_item.emitted_event_ids[0].id if self.sys_item.emitted_event_ids else None
        scenarios = []
        for idx in range(1, len(self.sys_item.acceptance_criteria) + 1):
            scenarios.append(
                {
                    "schema_version": "scenario/v1",
                    "scenario_id": f"{self.sys_item.req_id}-S{idx:02d}",
                    "req_id": self.sys_item.req_id,
                    "covers": [f"{self.sys_item.req_id}-AC{idx}"],
                    "initial_state": {st_id: 0},
                    "steps": [{"frame": 1, "actions": [{"input": inp_id}]}],
                    "expect": {
                        "final_state": {st_id: 1},
                        "events_include": [ev_id] if ev_id else [],
                        "events_exclude": [],
                    },
                }
            )
        return json.dumps({"scenarios": scenarios}, ensure_ascii=False)

    def test_scenario_authoring_native_google_and_anthropic(self) -> None:
        seen_urls: list[str] = []
        scen_json = self._sample_scenario_json()

        def fake_google(req, *, timeout):
            seen_urls.append(req.full_url)
            self.assertEqual(req.get_header("X-goog-api-key"), "gem-key")
            return _FakeHttpResponse(
                {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": scen_json}]}}]}
            )

        with patch.dict(os.environ, {"GEMINI_API_KEY": "gem-key"}, clear=True), patch(
            "se_contracts.scenario_runner.open_http_request", side_effect=fake_google
        ):
            scenarios = _author_scenarios_via_llm(
                self.bundle,
                self.sys_item,
                self.contract,
                {"mode": "api", "provider": "google", "model": "gemini-2.5-flash", "max_attempts": 1},
            )
        self.assertGreaterEqual(len(scenarios), 1)
        self.assertIn("generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent", seen_urls[0])

        # Verify author_scenarios_for_sys detects ANTHROPIC_API_KEY without OPENAI_API_KEY
        anth_urls: list[str] = []

        def fake_anth(req, *, timeout):
            anth_urls.append(req.full_url)
            self.assertEqual(req.get_header("X-api-key"), "anth-key")
            self.assertEqual(req.get_header("Anthropic-version"), "2023-06-01")
            return _FakeHttpResponse(
                {"stop_reason": "end_turn", "content": [{"type": "text", "text": scen_json}]}
            )

        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ, {"ANTHROPIC_API_KEY": "anth-key"}, clear=True
        ), patch("se_contracts.scenario_runner.open_http_request", side_effect=fake_anth):
            author_scenarios_for_sys(
                self.bundle,
                self.sys_item,
                self.contract,
                Path(tmp),
                is_mock_mode=False,
                qa_config={"mode": "api", "provider": "anthropic", "model": "claude-sonnet-4-20250514", "max_attempts": 1},
            )
        self.assertTrue(anth_urls, "author_scenarios_for_sys should invoke native Anthropic without OPENAI_API_KEY")
        self.assertEqual(anth_urls[0], "https://api.anthropic.com/v1/messages")

    def test_seam_scenario_authoring_native_google_and_anthropic(self) -> None:
        inp_id = self.contract.inputs[0].id
        ev_id = self.contract.events[0].id
        seam_json = json.dumps(
            {
                "scenario_id": "SEAM-1-S01",
                "title": "cross seam",
                "initial_state": {},
                "steps": [{"frame": 1, "actions": [{"input": inp_id}]}],
                "expect": {"final_state": {}, "events_include": [ev_id], "events_exclude": []},
            },
            ensure_ascii=False,
        )

        with patch.dict(os.environ, {"GEMINI_API_KEY": "gem-seam"}, clear=True), patch(
            "se_contracts.scenario_runner.open_http_request",
            return_value=_FakeHttpResponse(
                {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": seam_json}]}}]}
            ),
        ) as g_mock:
            spec_g = _author_one_seam_scenario_via_llm(
                seam_id="SEAM-1",
                checkpoint_id="XINTEG-REPLAY-01",
                req_ids=["SYS-001", "SYS-002"],
                rule_text="cross module rule",
                state_events=self.contract,
                threshold_ref=None,
                qa_config={"mode": "api", "provider": "google", "model": "gemini-2.5-pro"},
            )
        self.assertIsNotNone(spec_g)
        self.assertIn("generativelanguage.googleapis.com", g_mock.call_args.args[0].full_url)

        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "ant-seam"}, clear=True), patch(
            "se_contracts.scenario_runner.open_http_request",
            return_value=_FakeHttpResponse(
                {"stop_reason": "end_turn", "content": [{"type": "text", "text": seam_json}]}
            ),
        ) as a_mock:
            spec_a = _author_one_seam_scenario_via_llm(
                seam_id="SEAM-1",
                checkpoint_id="XINTEG-REPLAY-01",
                req_ids=["SYS-001", "SYS-002"],
                rule_text="cross module rule",
                state_events=self.contract,
                threshold_ref=None,
                qa_config={"mode": "api", "provider": "anthropic", "model": "claude-sonnet-4-20250514"},
            )
        self.assertIsNotNone(spec_a)
        self.assertEqual(a_mock.call_args.args[0].full_url, "https://api.anthropic.com/v1/messages")


class TestExecutionPlaneAiNativeProviders(unittest.TestCase):
    def test_model_validation_aliases_and_env_resolution(self) -> None:
        g_model = Model(adapter="api", provider="gemini", model="gemini-2.5-pro")
        self.assertEqual(g_model.provider, "google")
        self.assertEqual(g_model.api_key_env, "GEMINI_API_KEY")

        a_model = Model(adapter="api", provider="claude", model="claude-sonnet-4-20250514")
        self.assertEqual(a_model.provider, "anthropic")
        self.assertEqual(a_model.api_key_env, "ANTHROPIC_API_KEY")

        o_model = Model(adapter="api", provider="ollama", model="qwen2.5-coder:14b")
        self.assertEqual(o_model.provider, "ollama")
        self.assertEqual(o_model.api_key_env, "OLLAMA_API_KEY")
        o_model.check_ready()
        self.assertEqual(o_model.access_key(), "local")

        lm_model = Model(adapter="api", provider="lmstudio", model="local-llama")
        lm_model.check_ready()
        self.assertEqual(lm_model.access_key(), "local")

        with patch.dict(os.environ, {"GOOGLE_API_KEY": "goog-fallback"}, clear=True):
            g_model.check_ready()
            self.assertEqual(g_model.access_key(), "goog-fallback")

        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "ant-key"}, clear=True):
            a_model.check_ready()
            self.assertEqual(a_model.access_key(), "ant-key")

        # Explicit custom api_key_env must never silently fall back to host keys
        custom = Model(
            adapter="api",
            provider="google",
            model="gemini-2.5-pro",
            api_key_env="MY_MISSING_CUSTOM_KEY",
        )
        with patch.dict(os.environ, {"GEMINI_API_KEY": "should-not-use"}, clear=True):
            self.assertEqual(custom.access_key(), "")
            with self.assertRaises(OrchestratorError):
                custom.check_ready()

    def test_calls_dispatch_native_google_anthropic_and_truncation(self) -> None:
        # 1) Native Google Gemini dispatch + usage/cost
        g_opener = Mock()
        g_opener.open.return_value = _FakeHttpResponse(
            {
                "modelVersion": "gemini-2.5-pro-001",
                "candidates": [
                    {
                        "finishReason": "STOP",
                        "content": {"parts": [{"text": '{"files": [], "summary": "ok"}'}]},
                    }
                ],
                "usageMetadata": {"promptTokenCount": 500, "candidatesTokenCount": 100},
            }
        )
        g_calls = Calls(BudgetGuard({}), opener=g_opener)
        with patch.dict(os.environ, {"GEMINI_API_KEY": "gem-exec-key"}, clear=True):
            res_g = g_calls.call(
                Model(adapter="api", provider="google", model="gemini-2.5-pro"),
                "Return JSON",
                {"hello": "world"},
            )
        self.assertEqual(res_g, {"files": [], "summary": "ok"})
        self.assertEqual(g_calls.last_served_model, "gemini-2.5-pro-001")
        g_req = g_opener.open.call_args.args[0]
        self.assertIn("generativelanguage.googleapis.com/v1beta/models/gemini-2.5-pro:generateContent", g_req.full_url)
        self.assertEqual(g_req.get_header("X-goog-api-key"), "gem-exec-key")

        # 2) Native Anthropic dispatch (with explicit official api_base)
        a_opener = Mock()
        a_opener.open.return_value = _FakeHttpResponse(
            {
                "model": "claude-sonnet-4-20250514",
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": '{"passed": true, "reason": "ok"}'}],
                "usage": {"input_tokens": 300, "output_tokens": 50},
            }
        )
        a_calls = Calls(BudgetGuard({}), opener=a_opener)
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "ant-exec-key"}, clear=True):
            res_a = a_calls.call(
                Model(
                    adapter="api",
                    provider="anthropic",
                    model="claude-sonnet-4-20250514",
                    api_base=DEFAULT_ANTHROPIC_API_BASE,
                ),
                "Return JSON",
                {"check": 1},
            )
        self.assertEqual(res_a, {"passed": True, "reason": "ok"})
        a_req = a_opener.open.call_args.args[0]
        self.assertEqual(a_req.full_url, "https://api.anthropic.com/v1/messages")
        self.assertEqual(a_req.get_header("X-api-key"), "ant-exec-key")

        # 3) Native Google MAX_TOKENS truncation detected as output_truncated
        trunc_opener = Mock()
        trunc_opener.open.return_value = _FakeHttpResponse(
            {
                "candidates": [
                    {
                        "finishReason": "MAX_TOKENS",
                        "content": {"parts": [{"text": '{"cut": '}]},
                    }
                ]
            }
        )
        t_calls = Calls(BudgetGuard({}), opener=trunc_opener)
        with patch.dict(os.environ, {"GEMINI_API_KEY": "gem-exec-key"}, clear=True):
            with self.assertRaises(OrchestratorError) as ctx:
                t_calls.call(Model(adapter="api", provider="google", model="gemini-2.5-pro"), "Return JSON", {})
        self.assertEqual(ctx.exception.code, "ERR_EXEC_AI_RESPONSE")
        self.assertEqual(ctx.exception.details["reason"], "output_truncated")

    def test_roster_independence_enforced_across_provider_aliases(self) -> None:
        payload = Roster.defaults().model_dump(mode="json")
        payload["merge"].update(adapter="api", provider="google", model="gemini-2.5-pro", api_base="")
        payload["total_qa"].update(adapter="api", provider="gemini", model="gemini-2.5-pro", api_base="")
        with self.assertRaises(OrchestratorError) as ctx:
            validated_roster(payload)
        self.assertIn("total_qa", str(ctx.exception))


class TestQaAndArchitectRegistriesNativeProviders(unittest.TestCase):
    def test_qa_registry_switches_to_google_and_anthropic_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reg = QaModelRegistry({}, state_root=Path(tmp))
            # Starts as magpie
            self.assertEqual(reg.get_qa_spec()["provider"], "magpie")

            # Switch to google (alias gemini) without manually clearing magpie api_base / api_key_env
            with patch.dict(os.environ, {"GOOGLE_API_KEY": "goog-key"}, clear=True):
                snap_g = reg.apply_settings({"provider": "gemini", "model": "gemini-2.5-pro"})
                qa_g = snap_g["qa_verifier"]
                self.assertEqual(qa_g["provider"], "google")
                self.assertEqual(qa_g["api_base"], DEFAULT_GOOGLE_API_BASE)
                self.assertEqual(qa_g["api_key_env"], "GEMINI_API_KEY")
                self.assertTrue(qa_g["has_api_key"])

            # Switch to anthropic (alias claude)
            with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "ant-key"}, clear=True):
                snap_a = reg.apply_settings({"provider": "claude", "model": "claude-sonnet-4-20250514"})
                qa_a = snap_a["qa_verifier"]
                self.assertEqual(qa_a["provider"], "anthropic")
                self.assertEqual(qa_a["api_base"], DEFAULT_ANTHROPIC_API_BASE)
                self.assertEqual(qa_a["api_key_env"], "ANTHROPIC_API_KEY")
                self.assertTrue(qa_a["has_api_key"])

                with patch.object(HttpLlmClient, "ping", return_value={"ok": True}) as ping_mock:
                    res = reg.test_connection({"provider": "google", "model": "gemini-2.5-flash"})
                self.assertTrue(res["ok"])
                ping_mock.assert_called_once()

    def test_architect_registry_accepts_google_and_anthropic_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = {
                "dag_architect": {
                    "mode": "api",
                    "enabled": True,
                    "provider": "gemini",
                    "model": "gemini-2.5-pro",
                }
            }
            with patch.dict(os.environ, {"GOOGLE_API_KEY": "goog-arch-key"}, clear=True):
                reg = ArchitectModelRegistry(cfg, state_root=Path(tmp))
                spec = reg.get_arch_spec()
                self.assertEqual(spec["provider"], "google")
                self.assertEqual(spec["api_base"], DEFAULT_GOOGLE_API_BASE)
                self.assertEqual(spec["api_key_env"], "GEMINI_API_KEY")
                self.assertTrue(reg.get_settings_snapshot()["architect"]["has_api_key"])
                # get_planner_config seamlessly switches api_key_env to GOOGLE_API_KEY when GEMINI_API_KEY is unset
                planner_cfg = reg.get_planner_config()
                self.assertEqual(planner_cfg["api_key_env"], "GOOGLE_API_KEY")

            with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "ant-arch-key"}, clear=True):
                snap_a = reg.apply_settings({"provider": "anthropic", "model": "claude-sonnet-4-20250514"})
                arch_a = snap_a["architect"]
                self.assertEqual(arch_a["provider"], "anthropic")
                self.assertEqual(arch_a["api_base"], DEFAULT_ANTHROPIC_API_BASE)
                self.assertEqual(arch_a["api_key_env"], "ANTHROPIC_API_KEY")
                self.assertTrue(arch_a["has_api_key"])


class TestModelLibraryUniversalityAndBoundaries(unittest.TestCase):
    def test_universal_discovery_defaults_and_banned_models_still_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pool = ModelPoolStore(Path(tmp) / "_model_pool.json", auto_discover=False)
            self.assertTrue(pool.auto_discover_allow_cli)
            self.assertFalse(pool.auto_discover_exclude_expensive)
            self.assertTrue(pool.auto_discover_allow_non_magpie)

            entries = [
                {"id": "google::gemini-2.5-pro", "adapter": "api", "provider": "google", "model": "gemini-2.5-pro", "api_base": DEFAULT_GOOGLE_API_BASE, "api_key_env": "GEMINI_API_KEY"},
                {"id": "gemini::gemini-2.5-flash", "adapter": "api", "provider": "gemini", "model": "gemini-2.5-flash", "api_base": "", "api_key_env": "GEMINI_API_KEY"},
                {"id": "anthropic::claude-sonnet-4", "adapter": "api", "provider": "anthropic", "model": "claude-sonnet-4-20250514", "api_base": DEFAULT_ANTHROPIC_API_BASE, "api_key_env": "ANTHROPIC_API_KEY"},
                {"id": "openai::gpt-4.1", "adapter": "api", "provider": "openai", "model": "gpt-4.1", "api_base": "https://api.openai.com/v1", "api_key_env": "OPENAI_API_KEY"},
                {"id": "ollama::qwen2.5-coder:14b", "adapter": "api", "provider": "compatible", "model": "qwen2.5-coder:14b", "api_base": "http://127.0.0.1:11434/v1", "api_key_env": "OLLAMA_API_KEY"},
                {"id": "cli::claude-cli", "adapter": "cli", "provider": "claude-cli", "runtime": "claude-cli", "model": "", "api_key_env": "ANTHROPIC_API_KEY", "source_kind": "cli"},
                {"id": "magpie::auto/qwen3.7-plus", "adapter": "api", "provider": "magpie", "model": "auto/qwen3.7-plus", "api_base": "http://127.0.0.1:3425/v1", "api_key_env": "MAGPIE_API_KEY"},
                {"id": "magpie::opencode-go/deepseek-v4-pro", "adapter": "api", "provider": "magpie", "model": "opencode-go/deepseek-v4-pro", "api_base": "http://127.0.0.1:3425/v1", "api_key_env": "MAGPIE_API_KEY"},
            ]
            kept, dropped = filter_auto_discovered_entries(entries)
            kept_ids = {e["id"] for e in kept}
            self.assertEqual(dropped["banned"], 2)
            self.assertEqual(
                kept_ids,
                {
                    "google::gemini-2.5-pro",
                    "gemini::gemini-2.5-flash",
                    "anthropic::claude-sonnet-4",
                    "openai::gpt-4.1",
                    "ollama::qwen2.5-coder:14b",
                    "cli::claude-cli",
                },
            )
            for item in kept:
                self.assertFalse(is_banned_model(item["model"]))

    def test_http_gemini_is_not_misclassified_as_cli_and_no_dead_dev_models(self) -> None:
        self.assertFalse(is_cli_pool_entry({"adapter": "api", "provider": "gemini", "model": "gemini-2.5-pro"}))
        self.assertFalse(is_cli_pool_entry({"adapter": "api", "provider": "google", "model": "gemini-2.5-pro"}))
        self.assertTrue(is_cli_pool_entry({"adapter": "cli", "provider": "gemini-cli", "model": ""}))
        self.assertTrue(is_cli_pool_entry({"adapter": "api", "provider": "agy-cli", "model": "gemini-helium-high"}))

        spec = normalize_slot_spec({"adapter": "api", "provider": "gemini", "model": "gemini-2.5-flash"})
        self.assertEqual(spec["provider"], "google")
        self.assertEqual(spec["api_key_env"], "GEMINI_API_KEY")

        self.assertEqual(UNAVAILABLE_MAGPIE_MODELS, ())
        self.assertEqual(GATEWAY_SKIP_PATTERNS, ())
        self.assertNotIn("subq-savant", json.dumps(MODEL_LIBRARY_PRESETS, ensure_ascii=False))
        for banned in BANNED_MODELS:
            self.assertNotIn(banned, json.dumps(MODEL_LIBRARY_PRESETS, ensure_ascii=False))

    def test_zero_cross_layer_imports_in_shared_packages(self) -> None:
        forbidden_top = {"deliberation", "orchestrator", "execution_plane"}
        for rel in ("se_llm/http_client.py", "se_contracts/level2_qa.py", "se_contracts/scenario_runner.py", "se_contracts/model_pool.py"):
            tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        if rel == "se_contracts/level2_qa.py" and top == "execution_plane":
                            # Legacy guarded lazy import inside evaluate_l2_contract_grounding for INTEG-RUNTIME
                            continue
                        self.assertNotIn(top, forbidden_top, f"{rel} imported {alias.name}")
                elif isinstance(node, ast.ImportFrom) and node.module:
                    top = node.module.split(".")[0]
                    if rel == "se_contracts/level2_qa.py" and top == "execution_plane":
                        continue
                    self.assertNotIn(top, forbidden_top, f"{rel} imported from {node.module}")


if __name__ == "__main__":
    unittest.main()
