"""Tests for L1/L2/ModelPool cross-provider compatibility and smoke error summaries."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
import urllib.error
from email.message import Message
from pathlib import Path
from unittest import mock

from deliberation.adapters import api_adapter
from deliberation.adapters.api_adapter import ApiRuntimeAdapter, _parse_sse_chat_completion
from deliberation.adapters.base import AdapterRegistry
from model_library import (
    ModelLibraryStore,
    ModelPoolStore,
    infer_model_metadata,
    probe_pool_model,
    resolve_all_layer_routing,
)
from orchestrator.architect_registry import ArchitectModelRegistry
from orchestrator.architecture_planner import _build_client, normalize_arch_config, plan_architecture
from orchestrator.dag_builder import build_task_graph
from orchestrator.verifier.qa_client import QaModelRegistry
from se_contracts.handoff import load_handoff_bundle
from se_contracts.integration_workspace import _format_smoke_failure_summary
from se_contracts.level2_qa import _ENDPOINT_PARAM_CAPS, _call_l2_qa_model
from se_llm.http_client import reset_endpoint_param_caps
from se_contracts.scenario_runner import _author_one_seam_scenario_via_llm
from se_contracts.schemas import (
    EventContractItem,
    InputActionDef,
    StateContractItem,
    StateEventsContract,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"


class _FakeResp:
    def __init__(self, body: bytes, content_type: str = "application/json") -> None:
        self._body = body
        msg = Message()
        msg["Content-Type"] = content_type
        self.headers = msg

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            chunk, self._body = self._body, b""
            return chunk
        chunk, self._body = self._body[:size], self._body[size:]
        return chunk

    def __enter__(self) -> "_FakeResp":
        return self

    def __exit__(self, *exc) -> bool:
        return False


def _http_400(url: str, message: str) -> urllib.error.HTTPError:
    payload = json.dumps({"error": {"message": message}}).encode("utf-8")
    return urllib.error.HTTPError(url, 400, "Bad Request", Message(), io.BytesIO(payload))


class TestSmokeFailureSummary(unittest.TestCase):
    def test_strips_node_warnings_and_keeps_assertion_error_line(self) -> None:
        stderr = (
            "npm notice New major version of npm available\n"
            "(node:12345) ExperimentalWarning: VM Modules is an experimental feature\n"
            "(Use `node --trace-warnings ...` to show where the warning was created)\n"
            "(node:12345) [DEP0040] DeprecationWarning: punycode deprecated\n"
            "tests/replay.test.mjs:120: undefined !== 'scenario_result/v1'\n"
            "AssertionError [ERR_ASSERTION]: Expected values to be strictly equal\n"
            "    at TestContext.<anonymous> (file:///game/tests/replay.test.mjs:120:12)\n"
        )
        stdout = (
            "✔ boot test (12ms)\n"
            "✖ replay contract test (42ms)\n"
            "ℹ failing tests: 1\n"
        )
        summary = _format_smoke_failure_summary("smoke", 1, stdout, stderr, limit=900)
        self.assertLessEqual(len(summary), 900)
        self.assertNotIn("ExperimentalWarning", summary)
        self.assertNotIn("trace-warnings", summary)
        self.assertNotIn("npm notice", summary)
        self.assertIn("tests/replay.test.mjs:120: undefined !== 'scenario_result/v1'", summary)
        self.assertIn("AssertionError", summary)


class TestLevel2QaProviderResilience(unittest.TestCase):
    def tearDown(self) -> None:
        _ENDPOINT_PARAM_CAPS.clear()

    def test_attempts_one_still_rebuilds_on_400_reasoning_effort_and_caches_cap(self) -> None:
        seen_payloads: list[dict] = []
        url = "https://compat.unit-test.invalid/v1/chat/completions"

        def fake_open(req, *, timeout):
            payload = json.loads(req.data.decode("utf-8"))
            seen_payloads.append(payload)
            if len(seen_payloads) == 1:
                raise _http_400(url, "Unknown parameter: reasoning_effort is unsupported")
            ok = {"choices": [{"finish_reason": "stop", "message": {"content": '{"decision":"PASS"}'}}]}
            return _FakeResp(json.dumps(ok).encode("utf-8"))

        with mock.patch("se_contracts.level2_qa.open_http_request", side_effect=fake_open):
            raw, count = _call_l2_qa_model(
                "custom-reasoning-model",
                api_base="https://compat.unit-test.invalid/v1",
                api_key="sk-test",
                messages=[{"role": "user", "content": "hi"}],
                timeout_sec=30,
                attempts=1,
                base_sec=0,
                stream=False,
                provider="openai",
            )
        self.assertEqual(count, 2)
        self.assertEqual(raw["choices"][0]["message"]["content"], '{"decision":"PASS"}')
        self.assertEqual(seen_payloads[0].get("reasoning_effort"), "none")
        # Unsupported reasoning_effort must NOT disable response_format via broad "unsupported" match
        self.assertNotIn("reasoning_effort", seen_payloads[1])
        self.assertEqual(seen_payloads[1].get("response_format"), {"type": "json_object"})

        # Second call hits capability cache and skips reasoning_effort immediately (1 request, 200 OK)
        seen_payloads.clear()
        def fake_open_ok(req, *, timeout):
            seen_payloads.append(json.loads(req.data.decode("utf-8")))
            ok = {"choices": [{"finish_reason": "stop", "message": {"content": '{"decision":"PASS"}'}}]}
            return _FakeResp(json.dumps(ok).encode("utf-8"))

        with mock.patch("se_contracts.level2_qa.open_http_request", side_effect=fake_open_ok):
            _raw2, count2 = _call_l2_qa_model(
                "custom-reasoning-model",
                api_base="https://compat.unit-test.invalid/v1",
                api_key="sk-test",
                messages=[{"role": "user", "content": "hi"}],
                timeout_sec=30,
                attempts=1,
                base_sec=0,
                stream=False,
                provider="openai",
            )
        self.assertEqual(count2, 1)
        self.assertNotIn("reasoning_effort", seen_payloads[0])

    def test_prefixed_glm_sends_low_reasoning_effort(self) -> None:
        seen_payloads: list[dict] = []

        def fake_open(req, *, timeout):
            seen_payloads.append(json.loads(req.data.decode("utf-8")))
            ok = {"choices": [{"finish_reason": "stop", "message": {"content": '{"decision":"PASS"}'}}]}
            return _FakeResp(json.dumps(ok).encode("utf-8"))

        with mock.patch("se_contracts.level2_qa.open_http_request", side_effect=fake_open):
            _call_l2_qa_model(
                "auto/glm-5.4",
                api_base="https://glm.unit-test.invalid/v1",
                api_key="sk-test",
                messages=[{"role": "user", "content": "hi"}],
                timeout_sec=30,
                attempts=1,
                base_sec=0,
                provider="compatible",
            )
        self.assertEqual(seen_payloads[0].get("reasoning_effort"), "low")

    def test_max_completion_tokens_conversion_and_cache(self) -> None:
        seen_payloads: list[dict] = []
        url = "https://openai-o3.unit-test.invalid/v1/chat/completions"

        def fake_open(req, *, timeout):
            payload = json.loads(req.data.decode("utf-8"))
            seen_payloads.append(payload)
            if "max_tokens" in payload:
                raise _http_400(url, "Unsupported parameter: 'max_tokens'. Use 'max_completion_tokens' instead.")
            ok = {"choices": [{"finish_reason": "stop", "message": {"content": '{"decision":"PASS"}'}}]}
            return _FakeResp(json.dumps(ok).encode("utf-8"))

        with mock.patch("se_contracts.level2_qa.open_http_request", side_effect=fake_open):
            _raw, count = _call_l2_qa_model(
                "o3-mini",
                api_base="https://openai-o3.unit-test.invalid/v1",
                api_key="sk-test",
                messages=[{"role": "user", "content": "hi"}],
                timeout_sec=30,
                attempts=1,
                base_sec=0,
                max_tokens=4096,
                provider="openai",
            )
        self.assertEqual(count, 2)
        self.assertIn("max_tokens", seen_payloads[0])
        self.assertNotIn("max_tokens", seen_payloads[1])
        self.assertEqual(seen_payloads[1].get("max_completion_tokens"), 4096)


class TestArchitectAndQaClientCompatibility(unittest.TestCase):
    def test_architect_allows_loopback_compatible_without_api_key(self) -> None:
        bundle = load_handoff_bundle(FIXTURE)
        baseline = {t.task_id: t for t in build_task_graph(bundle).tasks}
        cfg = {
            "dag_architect": {
                "enabled": True,
                "mode": "api",
                "provider": "compatible",
                "api_base": "http://127.0.0.1:11434/v1",
                "api_key_env": "OLLAMA_NONEXISTENT_TEST_KEY",
                "model": "qwen2.5:14b",
                "fallback": "error",
            }
        }
        fake_client = mock.Mock()
        fake_client.call_json.side_effect = RuntimeError("reached_client_call")
        with tempfile.TemporaryDirectory(prefix="se_test_arch_pool_") as tmp:
            isolated_pool = Path(tmp) / "model_pool.json"
            isolated_pool.write_text('{"models": []}\n', encoding="utf-8")
            with mock.patch.dict(
                os.environ,
                {"SE_MODEL_POOL_PATH": str(isolated_pool)},
                clear=False,
            ):
                os.environ.pop("OLLAMA_NONEXISTENT_TEST_KEY", None)
                with mock.patch("orchestrator.architecture_planner._build_client", return_value=fake_client):
                    with self.assertRaises(Exception) as ctx:
                        plan_architecture(bundle, baseline, config=cfg)
        self.assertNotIn("缺少 API Key", str(ctx.exception))
        self.assertIn("reached_client_call", str(ctx.exception))

    def test_architect_prefixed_glm_uses_low_reasoning_effort(self) -> None:
        client = _build_client(
            normalize_arch_config(
                {"dag_architect": {"enabled": True, "mode": "api", "model": "auto/glm-5.4"}}
            )
        )
        self.assertEqual(client.reasoning_effort, "low")

        with tempfile.TemporaryDirectory() as tmp:
            reg = ArchitectModelRegistry(
                {"dag_architect": {"enabled": True, "mode": "api", "provider": "compatible", "model": "zhipu/glm-5.4"}},
                state_root=Path(tmp),
                force_mock=False,
            )
            with mock.patch("orchestrator.architect_registry.HttpLlmClient") as mock_cls:
                mock_cls.return_value.ping.return_value = {"ok": True}
                reg.test_connection()
                self.assertEqual(mock_cls.call_args.kwargs["reasoning_effort"], "low")

    def test_qa_client_refuses_qwen4_max_fallback_for_non_magpie(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reg = QaModelRegistry(
                {"qa_verifier": {"mode": "api", "provider": "openai", "model": ""}},
                state_root=Path(tmp),
                force_mock=False,
            )
            self.assertTrue(reg.get_qa_spec()["stream"])
            res = reg.test_connection({"provider": "openai", "model": ""})
            self.assertFalse(res["ok"])
            self.assertIn("auto/qwen4-max", res["error_message"])


class TestModelLibraryCompatibility(unittest.TestCase):
    def test_expand_execution_roster_disables_escalation_for_non_magpie(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pool_path = Path(tmp) / "_model_pool.json"
            models = [
                {
                    "id": "openai::gpt-4.1",
                    "label": "gpt-4.1",
                    "adapter": "api",
                    "provider": "openai",
                    "runtime": "api",
                    "model": "gpt-4.1",
                    "api_base": "https://api.openai.com/v1",
                    "api_key_env": "OPENAI_API_KEY",
                    "enabled": True,
                    "origin": "manual",
                }
            ]
            pool_path.write_text(json.dumps({"models": models}), encoding="utf-8")
            store = ModelPoolStore(settings_path=pool_path, auto_discover=False)
            roster = store.expand_execution_roster(mode="api")
            self.assertIn("escalation", roster)
            for disc in ("system", "narrative", "art", "audio"):
                self.assertIs(roster["escalation"][disc]["enabled"], False)
                self.assertEqual(roster["escalation"][disc]["model"], "")

            lib_path = Path(tmp) / "_model_library.json"
            lib = ModelLibraryStore(settings_path=lib_path)
            lib.update({"slots": {"engineer": {"adapter": "api", "provider": "openai", "model": "gpt-4.1"}}})
            lib_roster = lib.expand_execution_roster(mode="api")
            self.assertIn("escalation", lib_roster)
            for disc in ("system", "narrative", "art", "audio"):
                self.assertIs(lib_roster["escalation"][disc]["enabled"], False)

    def test_probe_pool_model_retries_max_completion_tokens_and_local_timeout(self) -> None:
        seen_payloads: list[dict] = []
        url = "https://api.openai.com/v1/chat/completions"

        def fake_open(req, *, timeout):
            payload = json.loads(req.data.decode("utf-8"))
            seen_payloads.append(payload)
            if "max_tokens" in payload:
                raise _http_400(url, "Use 'max_completion_tokens' instead of 'max_tokens'.")
            ok = {"choices": [{"finish_reason": "stop", "message": {"content": "OK"}}]}
            return _FakeResp(json.dumps(ok).encode("utf-8"))

        entry = {
            "id": "openai::o3-mini",
            "adapter": "api",
            "provider": "openai",
            "model": "o3-mini",
            "api_base": "https://api.openai.com/v1",
            "api_key": "sk-test",
        }
        with mock.patch("model_library.open_http_request", side_effect=fake_open):
            res = probe_pool_model(entry)
        self.assertTrue(res["ok"], res)
        self.assertIn("max_tokens", seen_payloads[0])
        self.assertEqual(seen_payloads[1].get("max_completion_tokens"), 16)

        seen_timeouts: list[float] = []

        def fake_local(req, *, timeout):
            seen_timeouts.append(timeout)
            ok = {"choices": [{"finish_reason": "stop", "message": {"content": "OK"}}]}
            return _FakeResp(json.dumps(ok).encode("utf-8"))

        ollama_entry = {
            "id": "ollama::qwen2.5:7b",
            "adapter": "api",
            "provider": "ollama",
            "model": "qwen2.5:7b",
            "api_base": "http://127.0.0.1:11434/v1",
        }
        with mock.patch("model_library.open_http_request", side_effect=fake_local):
            res_local = probe_pool_model(ollama_entry)
        self.assertTrue(res_local["ok"])
        self.assertEqual(seen_timeouts, [45])

    def test_free_priority_excludes_remote_compatible_and_deprioritizes_small_local_models(self) -> None:
        remote_paid = infer_model_metadata(
            "gpt-4.1", provider="compatible", api_base="https://paid-relay.example/v1"
        )
        local_ollama = infer_model_metadata(
            "qwen2.5:7b", provider="ollama", api_base="http://127.0.0.1:11434/v1"
        )
        self.assertFalse(remote_paid["free_priority"])
        self.assertTrue(local_ollama["free_priority"])

        pool = [
            {
                "id": "ollama::qwen2.5:7b",
                "label": "qwen2.5:7b",
                "adapter": "api",
                "provider": "ollama",
                "runtime": "api",
                "model": "qwen2.5:7b",
                "api_base": "http://127.0.0.1:11434/v1",
                "api_key_env": "OLLAMA_API_KEY",
                "vendor": "qwen",
                "modality": "chat",
                "tags": ["fast", "code", "review", "vision"],
                "free_priority": True,
                "enabled": True,
                "available": True,
                "probe_status": "ok",
            },
            {
                "id": "openai::gpt-4.1",
                "label": "gpt-4.1",
                "adapter": "api",
                "provider": "openai",
                "runtime": "api",
                "model": "gpt-4.1",
                "api_base": "https://api.openai.com/v1",
                "api_key_env": "OPENAI_API_KEY",
                "vendor": "openai",
                "modality": "chat",
                "tags": ["architect", "code", "review", "vision"],
                "free_priority": False,
                "enabled": True,
                "available": True,
                "probe_status": "ok",
            },
        ]
        rows, _ = resolve_all_layer_routing(pool, strategy="free_diverse")
        by_key = {r["key"]: r["model_id"] for r in rows}
        self.assertEqual(by_key["exec::total_qa"], "openai::gpt-4.1")
        self.assertEqual(by_key["orch::ROLE_QA_INTEG"], "openai::gpt-4.1")
        self.assertEqual(by_key["orch::ROLE_DAG_ARCHITECT"], "openai::gpt-4.1")


class TestApiAdapterResilience(unittest.TestCase):
    def setUp(self) -> None:
        reset_endpoint_param_caps()

    def tearDown(self) -> None:
        reset_endpoint_param_caps()

    def test_400_unsupported_unrelated_does_not_disable_stream_or_consume_attempts(self) -> None:
        adapter = ApiRuntimeAdapter(
            "lead_designer",
            provider="openai",
            model="deepseek-flash",
            api_base="https://api.example.invalid/v1",
            api_key="sk-test",
            backoff_base_sec=0.0,
        )
        seen_payloads: list[dict] = []
        url = "https://api.example.invalid/v1/chat/completions"

        def fake_open(req, *, timeout):
            payload = json.loads(req.data.decode("utf-8"))
            seen_payloads.append(payload)
            if len(seen_payloads) == 1:
                raise _http_400(url, "reasoning_effort is unsupported for this model")
            ok = {"choices": [{"finish_reason": "stop", "message": {"content": '{"ok": true}'}}]}
            return _FakeResp(json.dumps(ok).encode("utf-8"))

        with mock.patch.object(api_adapter, "_open_http_request", side_effect=fake_open):
            out = adapter.invoke("step2", "sys", {"a": 1}, max_attempts=1)
        self.assertTrue(out.ok, out.error_message)
        self.assertEqual(seen_payloads[0].get("reasoning_effort"), "none")
        self.assertNotIn("reasoning_effort", seen_payloads[1])
        self.assertIs(seen_payloads[1].get("stream"), True)
        self.assertEqual(seen_payloads[1].get("response_format"), {"type": "json_object"})

    def test_stepped_length_expansion_and_anthropic_default_8192_and_ollama_base(self) -> None:
        adapter = ApiRuntimeAdapter(
            "specialist:system",
            provider="openai",
            model="deepseek-chat",
            api_base="https://api.deepseek.com/v1",
            api_key="sk-test",
            backoff_base_sec=0.0,
        )
        seen_max_tokens: list = []

        def fake_open(req, *, timeout):
            payload = json.loads(req.data.decode("utf-8"))
            seen_max_tokens.append(payload.get("max_tokens"))
            if len(seen_max_tokens) == 1:
                return _FakeResp(json.dumps({"choices": [{"finish_reason": "length", "message": {"content": '{"a":'}}]}).encode("utf-8"))
            if len(seen_max_tokens) == 2:
                return _FakeResp(json.dumps({"choices": [{"finish_reason": "length", "message": {"content": '{"a":1'}}]}).encode("utf-8"))
            return _FakeResp(json.dumps({"choices": [{"finish_reason": "stop", "message": {"content": '{"a":1}'}}]}).encode("utf-8"))

        with mock.patch.object(api_adapter, "_open_http_request", side_effect=fake_open):
            out = adapter.invoke("step3", "sys", {"k": "v"})
        self.assertTrue(out.ok, out.error_message)
        self.assertEqual(seen_max_tokens, [None, 8192, 16384])

        anth = ApiRuntimeAdapter("lead", provider="anthropic", model="claude-sonnet-4", api_key="sk-ant")
        req, proto = anth._build_http_request("sk-ant", "step2", "sys", {"x": 1})
        self.assertEqual(proto, "anthropic_native")
        self.assertEqual(json.loads(req.data.decode("utf-8"))["max_tokens"], 8192)

        ollama = ApiRuntimeAdapter("lead", provider="ollama", model="qwen2.5:7b")
        self.assertEqual(ollama.api_base, "http://127.0.0.1:11434/v1")
        self.assertTrue(ollama.has_api_key())

    def test_sse_parses_reasoning_and_raises_on_error_event(self) -> None:
        sse_ok = (
            b'data: {"choices":[{"delta":{"reasoning":"thinking..."}}]}\n'
            b'data: {"choices":[{"delta":{"content":"{\\"ok\\":1}"},"finish_reason":"stop"}]}\n'
            b"data: [DONE]\n"
        )
        parsed = _parse_sse_chat_completion(sse_ok)
        self.assertEqual(parsed["choices"][0]["reasoning_len"], len("thinking..."))
        self.assertEqual(parsed["choices"][0]["delta"]["content"], '{"ok":1}')

        sse_err = b'data: {"error":{"message":"upstream overloaded"}}\n'
        with self.assertRaises(RuntimeError):
            _parse_sse_chat_completion(sse_err)

    def test_l1_registry_default_env_and_snapshot_for_ollama_and_google(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reg = AdapterRegistry({}, force_mock=False, settings_path=Path(tmp) / "_runtime.json")
            self.assertEqual(reg._default_env_for("ollama"), "OLLAMA_API_KEY")
            self.assertEqual(reg._default_env_for("lmstudio"), "OPENAI_API_KEY")
            self.assertEqual(reg._default_env_for("gemini"), "GEMINI_API_KEY")
            reg.replace_agent_spec("lead_designer", {"adapter": "api", "provider": "ollama", "model": "qwen2.5:7b"})
            snap = reg.get_settings_snapshot()
            lead = next(item for item in snap["agents"] if item["key"] == "lead_designer")
            self.assertTrue(lead["has_api_key"])


class TestScenarioAuthorSeamAndProfileFixes(unittest.TestCase):
    def test_seam_scenario_author_rebuilds_on_400_and_uses_8192(self) -> None:
        seen_payloads: list[dict] = []
        url = "https://seam.unit-test.invalid/v1/chat/completions"
        valid_seam = {
            "schema_version": "seam_scenario/v1",
            "scenario_id": "SEAM-1-S01",
            "checkpoint_id": "XINTEG-REPLAY-01",
            "req_ids": ["SYS-001", "SYS-002"],
            "covers": ["SEAM-1"],
            "initial_state": {},
            "steps": [{"frame": 1, "actions": [{"input": "IN_ACT"}]}],
            "expect": {"final_state": {}, "events_include": ["EVT_DONE"], "events_exclude": []},
        }

        def fake_open(req, *, timeout):
            payload = json.loads(req.data.decode("utf-8"))
            seen_payloads.append(payload)
            if len(seen_payloads) == 1:
                raise _http_400(url, "reasoning_effort unsupported")
            return _FakeResp(
                json.dumps(
                    {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(valid_seam)}}]}
                ).encode("utf-8")
            )

        se = StateEventsContract(
            source_sha256="sha",
            states=[StateContractItem(id="ST_A", value_type="int", owner_req="SYS-001", meaning="a")],
            events=[EventContractItem(id="EVT_DONE", owner_req="SYS-002", meaning="done")],
            inputs=[InputActionDef(id="IN_ACT", req_id="SYS-001", source_text="IN_ACT")],
        )
        with mock.patch("se_contracts.scenario_runner.open_http_request", side_effect=fake_open):
            spec = _author_one_seam_scenario_via_llm(
                seam_id="SEAM-1",
                checkpoint_id="XINTEG-REPLAY-01",
                req_ids=["SYS-001", "SYS-002"],
                rule_text="cross rule",
                state_events=se,
                threshold_ref=None,
                qa_config={
                    "provider": "openai",
                    "api_base": "https://seam.unit-test.invalid/v1",
                    "api_key": "sk-test",
                    "model": "auto/glm-5.4",
                },
            )
        self.assertIsNotNone(spec)
        self.assertEqual(seen_payloads[0].get("reasoning_effort"), "low")
        self.assertEqual(seen_payloads[0].get("max_tokens"), 8192)
        self.assertNotIn("reasoning_effort", seen_payloads[1])

    def test_legacy_scenario_profile_removed_and_generic_contract_has_no_project_templates(self) -> None:
        from se_contracts import scenario_runner

        self.assertFalse(hasattr(scenario_runner, "LEGACY_XIYOU_SCENARIO_PROFILE"))
        self.assertFalse(hasattr(scenario_runner, "_scenario_profile"))
        self.assertFalse(hasattr(scenario_runner, "_door_progress_cases"))
        self.assertFalse(hasattr(scenario_runner, "_rhythm_penalty_cases"))
        self.assertFalse(hasattr(scenario_runner, "_apply_builtin_demo_rules"))
        bundle = load_handoff_bundle(FIXTURE)
        sys_item = bundle.system_requirements.stage_deliverables[0].model_copy(
            update={
                "req_id": "SYS-GENERIC",
                "exposed_state_ids": [
                    StateContractItem(id="se_state", value_type="enum", owner_req="SYS-GENERIC", meaning="phase")
                ],
            }
        )
        contract = StateEventsContract(
            source_sha256="sha",
            states=list(sys_item.exposed_state_ids),
            events=[],
            inputs=[InputActionDef(id="IN_SE_DRIVE", req_id="SYS-GENERIC", source_text="se_drive")],
        )
        scenarios = scenario_runner._deterministic_scenarios_for_sys(sys_item, contract)
        self.assertEqual(scenarios, [])


if __name__ == "__main__":
    unittest.main()
