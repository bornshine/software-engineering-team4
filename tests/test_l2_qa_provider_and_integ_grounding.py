"""Regression tests for L2 QA provider switching, stream/error handling, INTEG grounding and seam author diagnostics."""

from __future__ import annotations

import ast
import io
import json
import os
import tempfile
import unittest
import urllib.error
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from orchestrator.architect_registry import ArchitectModelRegistry
from orchestrator.architecture_planner import (
    _build_client as build_arch_client,
    normalize_arch_config,
    plan_architecture,
)
from orchestrator.dag_builder import build_task_graph
from orchestrator.e8_receiver import run_l2_group_reviews
from orchestrator.verifier.qa_client import QaModelRegistry
from se_contracts import integ_runtime_contract as integ_contract
from se_contracts import level2_qa as qa
from se_contracts.contracts_builder import build_state_events_contract
from se_contracts.context import pack_task_context
from se_contracts.handoff import load_handoff_bundle
from se_contracts.model_pool import ERR_SLOT_INVALID, PoolModeError
from se_contracts.scenario_runner import (
    _author_one_seam_scenario_via_llm,
    _author_scenarios_via_llm,
)
from se_contracts.schemas import (
    EventContractItem,
    InputActionDef,
    Level1Report,
    Level2Report,
    OrchestratorError,
    SessionState,
    StateContractItem,
    StateEventsContract,
    TaskKind,
    TaskRecord,
    TechProfile,
)
from se_llm.http_client import default_api_base_for_provider

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"


class _FakeResp:
    def __init__(self, payload: dict | bytes, content_type: str = "application/json") -> None:
        if isinstance(payload, bytes):
            self._body = payload
        else:
            self._body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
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


def _http_error(url: str, code: int, message: str) -> urllib.error.HTTPError:
    payload = json.dumps({"error": {"message": message}}).encode("utf-8")
    return urllib.error.HTTPError(url, code, "Error", Message(), io.BytesIO(payload))


def _qa_fixture_objects() -> tuple[StateEventsContract, object, object]:
    bundle = load_handoff_bundle(FIXTURE)
    deliverables = bundle.system_requirements.stage_deliverables
    sys_item = deliverables[-1]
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
        InputActionDef(id=inp, req_id=d.req_id, source_text=inp)
        for d in deliverables
        for inp in d.inputs
    ]
    contract = StateEventsContract(source_sha256="test-sha", states=states, events=events, inputs=inputs)
    return contract, sys_item, bundle


class _CapsCleanup(unittest.TestCase):
    def setUp(self) -> None:
        qa._ENDPOINT_PARAM_CAPS.clear()

    def tearDown(self) -> None:
        qa._ENDPOINT_PARAM_CAPS.clear()


class TestQaProviderSwitchDefaults(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="l2_provider_switch_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_qa_apply_settings_resets_stale_defaults_on_provider_switch(self) -> None:
        reg = QaModelRegistry({}, state_root=self.root / "qa")
        snap = reg.apply_settings(
            {
                "provider": "openai",
                "model": "gpt-4.1",
                "api_base": "http://127.0.0.1:3425/v1",
                "api_key_env": "MAGPIE_API_KEY",
            }
        )
        qa_spec = snap["qa_verifier"]
        self.assertEqual(qa_spec["provider"], "openai")
        self.assertEqual(qa_spec["api_base"], default_api_base_for_provider("openai"))
        self.assertEqual(qa_spec["api_key_env"], "OPENAI_API_KEY")
        self.assertEqual(qa_spec["model"], "gpt-4.1")

    def test_qa_apply_settings_preserves_custom_base_and_env(self) -> None:
        reg = QaModelRegistry({}, state_root=self.root / "qa_custom")
        reg.apply_settings({"provider": "openai", "model": "gpt-4.1"})
        snap = reg.apply_settings(
            {
                "provider": "deepseek",
                "model": "deepseek-chat",
                "api_base": "https://custom-proxy.example/v1",
                "api_key_env": "MY_CUSTOM_KEY",
            }
        )
        qa_spec = snap["qa_verifier"]
        self.assertEqual(qa_spec["api_base"], "https://custom-proxy.example/v1")
        self.assertEqual(qa_spec["api_key_env"], "MY_CUSTOM_KEY")

    def test_magpie_base_url_env_counts_as_old_default(self) -> None:
        with mock.patch.dict(os.environ, {"MAGPIE_BASE_URL": "http://127.0.0.1:3999/v1"}, clear=False):
            reg = QaModelRegistry({}, state_root=self.root / "qa_env")
            self.assertEqual(reg.get_qa_spec()["api_base"], "http://127.0.0.1:3999/v1")
            snap = reg.apply_settings(
                {
                    "provider": "openai",
                    "model": "gpt-4.1",
                    "api_base": "http://127.0.0.1:3999/v1",
                    "api_key_env": "MAGPIE_API_KEY",
                }
            )
        self.assertEqual(snap["qa_verifier"]["api_base"], default_api_base_for_provider("openai"))
        self.assertEqual(snap["qa_verifier"]["api_key_env"], "OPENAI_API_KEY")

    def test_qa_provider_switch_without_model_rejected_not_reusing_magpie_default(self) -> None:
        reg = QaModelRegistry({}, state_root=self.root / "qa_model")
        with self.assertRaises(PoolModeError) as raised:
            reg.apply_settings({"provider": "openai"})
        self.assertEqual(raised.exception.code, ERR_SLOT_INVALID)
        self.assertIn("model", raised.exception.message)

    def test_qa_test_connection_resets_stale_endpoint_and_rejects_old_model(self) -> None:
        reg = QaModelRegistry({}, state_root=self.root / "qa_conn")
        with mock.patch("orchestrator.verifier.qa_client.HttpLlmClient") as mock_cls:
            mock_cls.return_value.ping.return_value = {"ok": True}
            res = reg.test_connection(
                {
                    "provider": "openai",
                    "model": "gpt-4.1",
                    "api_base": "http://127.0.0.1:3425/v1",
                    "api_key_env": "MAGPIE_API_KEY",
                }
            )
        self.assertTrue(res["ok"])
        kwargs = mock_cls.call_args.kwargs
        self.assertEqual(kwargs["provider"], "openai")
        self.assertEqual(kwargs["api_base"], default_api_base_for_provider("openai"))
        self.assertEqual(kwargs["api_key_env"], "OPENAI_API_KEY")
        self.assertEqual(kwargs["model"], "gpt-4.1")

        with mock.patch("orchestrator.verifier.qa_client.HttpLlmClient") as mock_cls2:
            res_bad = reg.test_connection({"provider": "openai", "model": "auto/qwen4-max"})
        self.assertFalse(res_bad["ok"])
        self.assertIn("model", res_bad["error_message"])
        mock_cls2.assert_not_called()

    def test_architect_apply_preserves_fields_and_resets_provider_defaults(self) -> None:
        cfg = {
            "dag_architect": {
                "enabled": True,
                "mode": "api",
                "provider": "magpie",
                "model": "auto/glm-5.4",
                "timeout_sec": 77,
                "max_tokens": 1234,
                "temperature": 0.4,
                "reasoning_effort": "minimal",
                "fallback_model": "fb-model",
            }
        }
        reg = ArchitectModelRegistry(cfg, state_root=self.root / "arch")
        snap = reg.apply_settings(
            {
                "architect": {
                    "model": "gpt-4.1",
                    "provider": "openai",
                    "api_base": "http://127.0.0.1:3425/v1",
                    "api_key_env": "MAGPIE_API_KEY",
                    "fallback_model": "fb2",
                }
            }
        )
        arch = snap["architect"]
        self.assertEqual(arch["provider"], "openai")
        self.assertEqual(arch["api_base"], default_api_base_for_provider("openai"))
        self.assertEqual(arch["api_key_env"], "OPENAI_API_KEY")
        self.assertEqual(arch["fallback_model"], "fb2")
        self.assertEqual(arch["timeout_sec"], 77)
        self.assertEqual(arch["max_tokens"], 1234)
        self.assertEqual(arch["temperature"], 0.4)
        self.assertEqual(arch["reasoning_effort"], "minimal")

    def test_architect_switch_without_model_rejected(self) -> None:
        reg = ArchitectModelRegistry(
            {"dag_architect": {"enabled": True, "mode": "api", "provider": "magpie", "model": "auto/glm-5.4"}},
            state_root=self.root / "arch_no_model",
        )
        with self.assertRaises(PoolModeError) as raised:
            reg.apply_settings({"architect": {"provider": "openai"}})
        self.assertEqual(raised.exception.code, ERR_SLOT_INVALID)
        self.assertIn("model", raised.exception.message)

    def test_architect_test_connection_resets_stale_endpoint(self) -> None:
        reg = ArchitectModelRegistry(
            {"dag_architect": {"enabled": True, "mode": "api", "provider": "magpie", "model": "auto/glm-5.4"}},
            state_root=self.root / "arch_conn",
        )
        with mock.patch("orchestrator.architect_registry.HttpLlmClient") as mock_cls:
            mock_cls.return_value.ping.return_value = {"ok": True}
            res = reg.test_connection(
                {
                    "architect": {
                        "provider": "openai",
                        "model": "gpt-4.1",
                        "api_base": "http://127.0.0.1:3425/v1",
                        "api_key_env": "MAGPIE_API_KEY",
                    }
                }
            )
        self.assertTrue(res["ok"])
        kwargs = mock_cls.call_args.kwargs
        self.assertEqual(kwargs["provider"], "openai")
        self.assertEqual(kwargs["api_base"], default_api_base_for_provider("openai"))
        self.assertEqual(kwargs["api_key_env"], "OPENAI_API_KEY")


class TestQaStreamingAndErrors(_CapsCleanup):
    def test_400_stream_degrades_and_caches_capability(self) -> None:
        url = "https://stream-cap.unit-test.invalid/v1/chat/completions"
        payloads: list[dict] = []

        def fake_open(req, *, timeout):
            payload = json.loads(req.data.decode("utf-8"))
            payloads.append(payload)
            if len(payloads) == 1:
                raise _http_error(url, 400, "stream is not supported for this endpoint")
            return _FakeResp({"choices": [{"finish_reason": "stop", "message": {"content": "ok"}}]})

        with mock.patch("se_contracts.level2_qa.open_http_request", side_effect=fake_open):
            raw, count = qa._call_l2_qa_model(
                "stream-model",
                api_base="https://stream-cap.unit-test.invalid/v1",
                api_key="sk-test",
                messages=[{"role": "user", "content": "hi"}],
                timeout_sec=10,
                attempts=1,
                base_sec=0,
                stream=True,
                provider="openai",
            )
        self.assertEqual(count, 2)
        self.assertEqual(raw["choices"][0]["message"]["content"], "ok")
        self.assertIs(payloads[0].get("stream"), True)
        self.assertNotIn("stream", payloads[1])

        payloads.clear()

        def fake_open_ok(req, *, timeout):
            payloads.append(json.loads(req.data.decode("utf-8")))
            return _FakeResp({"choices": [{"finish_reason": "stop", "message": {"content": "ok2"}}]})

        with mock.patch("se_contracts.level2_qa.open_http_request", side_effect=fake_open_ok):
            _raw2, count2 = qa._call_l2_qa_model(
                "stream-model",
                api_base="https://stream-cap.unit-test.invalid/v1",
                api_key="sk-test",
                messages=[{"role": "user", "content": "hi"}],
                timeout_sec=10,
                attempts=1,
                base_sec=0,
                stream=True,
                provider="openai",
            )
        self.assertEqual(count2, 1)
        self.assertNotIn("stream", payloads[0])

    def test_400_stream_options_degrades_without_disabling_stream(self) -> None:
        url = "https://stream-options.unit-test.invalid/v1/chat/completions"
        payloads: list[dict] = []

        def fake_open(req, *, timeout):
            payload = json.loads(req.data.decode("utf-8"))
            payloads.append(payload)
            if "stream_options" in payload:
                raise _http_error(url, 400, "unsupported parameter: stream_options / include_usage")
            return _FakeResp(
                {"choices": [{"finish_reason": "stop", "message": {"content": "ok"}}]}
            )

        with mock.patch("se_contracts.level2_qa.open_http_request", side_effect=fake_open):
            raw, count = qa._call_l2_qa_model(
                "stream-options-model",
                api_base="https://stream-options.unit-test.invalid/v1",
                api_key="sk-test",
                messages=[{"role": "user", "content": "hi"}],
                timeout_sec=10,
                attempts=1,
                base_sec=0,
                stream=True,
                provider="openai",
            )
        self.assertEqual(count, 2)
        self.assertEqual(raw["choices"][0]["message"]["content"], "ok")
        self.assertIs(payloads[0].get("stream"), True)
        self.assertIn("stream_options", payloads[0])
        self.assertIs(payloads[1].get("stream"), True)
        self.assertNotIn("stream_options", payloads[1])

    def test_sse_error_chunk_retries_and_preserves_upstream_message(self) -> None:
        sse_error = b'data: {"error":{"message":"upstream overloaded: tail-xyz-42"}}\n\n'
        good = _FakeResp({"choices": [{"finish_reason": "stop", "message": {"content": "ok"}}]})
        with mock.patch("se_contracts.level2_qa.open_http_request", side_effect=[_FakeResp(sse_error), good]):
            raw, count = qa._call_l2_qa_model(
                "sse-model",
                api_base="https://sse-error.unit-test.invalid/v1",
                api_key="sk-test",
                messages=[{"role": "user", "content": "hi"}],
                timeout_sec=10,
                attempts=2,
                base_sec=0,
                stream=True,
                provider="openai",
            )
        self.assertEqual(count, 2)
        self.assertEqual(raw["choices"][0]["message"]["content"], "ok")

        with mock.patch(
            "se_contracts.level2_qa.open_http_request",
            side_effect=[_FakeResp(sse_error)],
        ):
            with self.assertRaises(OrchestratorError) as raised:
                qa._call_l2_qa_model(
                    "sse-model",
                    api_base="https://sse-error-2.unit-test.invalid/v1",
                    api_key="sk-test",
                    messages=[{"role": "user", "content": "hi"}],
                    timeout_sec=10,
                    attempts=1,
                    base_sec=0,
                    stream=True,
                    provider="openai",
                )
        exc = raised.exception
        self.assertEqual(exc.code, "ERR_L2_QA_MODEL_FAILED")
        self.assertEqual(exc.details["reason"], "transport_error")
        self.assertIn("tail-xyz-42", exc.details["upstream_message"])
        self.assertIn("tail-xyz-42", exc.message)
        self.assertNotIn("内容为空", exc.message)

    def test_http_200_json_error_retries_and_preserves_message(self) -> None:
        error_resp = _FakeResp({"error": {"message": "rate limit exceeded: final-tail-987"}})
        with mock.patch("se_contracts.level2_qa.open_http_request", side_effect=[error_resp]):
            with self.assertRaises(OrchestratorError) as raised:
                qa._call_l2_qa_model(
                    "json-error-model",
                    api_base="https://json-error.unit-test.invalid/v1",
                    api_key="sk-test",
                    messages=[{"role": "user", "content": "hi"}],
                    timeout_sec=10,
                    attempts=1,
                    base_sec=0,
                    stream=False,
                    provider="openai",
                )
        exc = raised.exception
        self.assertEqual(exc.details["reason"], "transport_error")
        self.assertIn("final-tail-987", exc.details["upstream_message"])
        self.assertIn("final-tail-987", exc.message)
        self.assertNotIn("内容为空", exc.message)

        good = _FakeResp({"choices": [{"finish_reason": "stop", "message": {"content": "ok"}}]})
        with mock.patch(
            "se_contracts.level2_qa.open_http_request",
            side_effect=[_FakeResp({"error": {"message": "temporary upstream failure"}}), good],
        ):
            raw, count = qa._call_l2_qa_model(
                "json-error-model",
                api_base="https://json-error-retry.unit-test.invalid/v1",
                api_key="sk-test",
                messages=[{"role": "user", "content": "hi"}],
                timeout_sec=10,
                attempts=2,
                base_sec=0,
                stream=False,
                provider="openai",
            )
        self.assertEqual(count, 2)
        self.assertEqual(raw["choices"][0]["message"]["content"], "ok")

    def test_read_l2_qa_response_sse_error_carries_message(self) -> None:
        with self.assertRaises(Exception) as raised:
            qa._read_l2_qa_response(
                io.BytesIO(b'data: {"error":{"message":"token expired tail-abc"}}\n'),
                stream=True,
            )
        self.assertIn("token expired tail-abc", str(raised.exception))

    def test_400_tail_error_detail_is_detected_and_kept(self) -> None:
        url = "https://tail-detail.unit-test.invalid/v1/chat/completions"
        payloads: list[dict] = []
        long_prefix = "x" * 4000
        message = long_prefix + " temperature is unsupported"

        def fake_open(req, *, timeout):
            payload = json.loads(req.data.decode("utf-8"))
            payloads.append(payload)
            if len(payloads) == 1:
                raise _http_error(url, 400, message)
            return _FakeResp({"choices": [{"finish_reason": "stop", "message": {"content": "ok"}}]})

        with mock.patch("se_contracts.level2_qa.open_http_request", side_effect=fake_open):
            raw, count = qa._call_l2_qa_model(
                "tail-model",
                api_base="https://tail-detail.unit-test.invalid/v1",
                api_key="sk-test",
                messages=[{"role": "user", "content": "hi"}],
                timeout_sec=10,
                attempts=1,
                base_sec=0,
                stream=False,
                provider="openai",
            )
        self.assertEqual(count, 2)
        self.assertEqual(raw["choices"][0]["message"]["content"], "ok")
        self.assertNotIn("temperature", payloads[1])

        with mock.patch(
            "se_contracts.level2_qa.open_http_request",
            side_effect=[_http_error(url, 400, long_prefix + " KEY_REAL_ERROR_AT_TAIL")],
        ):
            with self.assertRaises(OrchestratorError) as raised:
                qa._call_l2_qa_model(
                    "tail-model-2",
                    api_base="https://tail-detail-2.unit-test.invalid/v1",
                    api_key="sk-test",
                    messages=[{"role": "user", "content": "hi"}],
                    timeout_sec=10,
                    attempts=1,
                    base_sec=0,
                    stream=False,
                    provider="openai",
                )
        self.assertIn("KEY_REAL_ERROR_AT_TAIL", raised.exception.details["upstream_message"])
        self.assertIn("KEY_REAL_ERROR_AT_TAIL", raised.exception.details["upstream_detail"])


class TestModelDefaultsAndConfigErrors(_CapsCleanup):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="l2_empty_model_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.bundle = load_handoff_bundle(FIXTURE)
        self.contract, self.sys_item, _ = _qa_fixture_objects()

    def _task(self) -> TaskRecord:
        return TaskRecord(
            task_id="SYS-001",
            title="系统需求",
            kind=TaskKind.SYS,
            dev_stage="DEV_STAGE_2",
            role="ROLE_SYS_DEV",
            req_id="SYS-001",
            priority="P0",
            depends_on=[],
            writable_paths=["game/src/systems/sys-001/"],
        )

    def test_route_magpie_keeps_default_and_non_magpie_empty(self) -> None:
        self.assertEqual(qa.resolve_l2_qa_route({"provider": "magpie"})["model"], "auto/qwen4-max")
        self.assertEqual(qa.resolve_l2_qa_route({"provider": "openai", "model": ""})["model"], "")

    def test_run_level2_qa_missing_model_raises_config_error_before_http(self) -> None:
        ctx = {"acceptance_criteria": [{"ac_id": "SYS-001-AC1", "text": "满足"}], "attempt": 1}
        l1 = Level1Report(passed=True, failed_checks=[], manual_required=[], details={})
        cfg = {
            "mode": "api",
            "provider": "openai",
            "model": "",
            "api_base": "https://qa.example/v1",
            "api_key": "sk-test",
            "max_attempts": 1,
            "api_backoff": {"max_retries": 0, "base_sec": 0},
        }
        with mock.patch("se_contracts.level2_qa.open_http_request") as open_mock:
            with self.assertRaises(OrchestratorError) as raised:
                qa.run_level2_qa(
                    self._task(),
                    ctx,
                    l1,
                    self.bundle,
                    self.root / "empty",
                    changed_files=[],
                    is_mock_mode=False,
                    qa_config=cfg,
                )
        self.assertEqual(raised.exception.code, "ERR_CONFIG_INVALID")
        self.assertIn("model", raised.exception.message)
        open_mock.assert_not_called()

    def test_scenario_author_missing_non_magpie_model_raises_before_http(self) -> None:
        cfg = {"mode": "api", "provider": "openai", "model": "", "api_key": "sk-test"}
        with mock.patch("se_contracts.scenario_runner.open_http_request") as open_mock:
            with self.assertRaises(OrchestratorError) as raised:
                _author_scenarios_via_llm(self.bundle, self.sys_item, self.contract, cfg)
        self.assertEqual(raised.exception.code, "ERR_CONFIG_INVALID")
        self.assertIn("gpt-4o-mini", raised.exception.message)
        open_mock.assert_not_called()

        with mock.patch("se_contracts.scenario_runner.open_http_request") as open_mock2:
            with self.assertRaises(OrchestratorError) as raised2:
                _author_one_seam_scenario_via_llm(
                    seam_id="SEAM-1",
                    checkpoint_id="XINTEG-REPLAY-01",
                    req_ids=["SYS-001", "SYS-002"],
                    rule_text="cross rule",
                    state_events=self.contract,
                    threshold_ref=None,
                    qa_config=cfg,
                )
        self.assertEqual(raised2.exception.code, "ERR_CONFIG_INVALID")
        open_mock2.assert_not_called()

    def test_architect_missing_non_magpie_model_errors_and_magpie_default_kept(self) -> None:
        cfg = normalize_arch_config(
            {"dag_architect": {"enabled": True, "mode": "api", "provider": "openai"}}
        )
        self.assertEqual(cfg["model"], "")
        self.assertEqual(cfg["api_base"], default_api_base_for_provider("openai"))
        self.assertEqual(cfg["api_key_env"], "OPENAI_API_KEY")
        with self.assertRaises(OrchestratorError) as raised:
            build_arch_client(
                {"provider": "openai", "model": "", "api_base": "https://api.openai.com/v1"}
            )
        self.assertEqual(raised.exception.code, "ERR_CONFIG_INVALID")

        magpie_cfg = normalize_arch_config(
            {"dag_architect": {"enabled": True, "mode": "api", "provider": "magpie"}}
        )
        self.assertEqual(magpie_cfg["model"], "auto/glm-5.4")
        self.assertEqual(magpie_cfg["api_base"], default_api_base_for_provider("magpie"))

        baseline = {t.task_id: t for t in build_task_graph(self.bundle).tasks}
        with self.assertRaises(OrchestratorError) as plan_raised:
            plan_architecture(
                self.bundle,
                baseline,
                config={"dag_architect": {"enabled": True, "mode": "api", "provider": "openai"}},
            )
        self.assertEqual(plan_raised.exception.code, "ERR_CONFIG_INVALID")

    def test_registry_validate_pool_rejects_non_magpie_empty_model(self) -> None:
        reg = QaModelRegistry(
            {"qa_verifier": {"mode": "api", "provider": "openai", "model": ""}},
            state_root=self.root / "qa_validate",
        )
        with self.assertRaises(PoolModeError) as raised:
            reg.validate_pool()
        self.assertEqual(raised.exception.code, ERR_SLOT_INVALID)
        with self.assertRaises(PoolModeError):
            ArchitectModelRegistry(
                {"dag_architect": {"enabled": True, "mode": "api", "provider": "openai", "model": ""}},
                state_root=self.root / "arch_validate",
            ).apply_settings({"architect": {"timeout_sec": 60}})


class TestIntegContextGrounding(_CapsCleanup):
    MAIN_JS = (
        "import { createRuntime as sharedCreateRuntime } from './platform/rule_runtime.mjs';\n"
        "export { sharedCreateRuntime };\n"
        "export function createRuntime({ systems, state }) {\n"
        "  let seq = 0;\n"
        "  function processInput(input) {\n"
        "    seq += 1;\n"
        "    return systems.reduce((acc, sys) => sys.apply(acc, { input, seq }), state);\n"
        "  }\n"
        "  return { state, processInput };\n"
        "}\n"
        "export function startGame() {\n"
        "  const btn = typeof document !== 'undefined' && document.querySelector"
        " ? document.querySelector('[data-testid=\"game-start\"]') : null;\n"
        "  const stateEl = typeof document !== 'undefined' && document.querySelector"
        " ? document.querySelector('[data-testid=\"game-state\"]') : null;\n"
        "  let progress = 0;\n"
        "  if (btn && stateEl) {\n"
        "    btn.addEventListener('click', () => {\n"
        "      progress += 1;\n"
        "      stateEl.dataset.gameState = progress >= 1 ? 'won' : 'playing';\n"
        "    });\n"
        "  }\n"
        "  return { ready: true };\n"
        "}\n"
    )
    INDEX_HTML = (
        "<!doctype html><html><body><div id=\"app\"></div>"
        "<button data-testid=\"game-start\" type=\"button\">开始</button>"
        "<output data-testid=\"game-state\" data-game-state=\"playing\"></output>"
        "<script type=\"module\" src=\"./src/main.js\"></script></body></html>\n"
    )
    RUNTIME_TEST = (
        "import assert from 'node:assert/strict';\n"
        "import { readFileSync } from 'node:fs';\n"
        "const sys001 = JSON.parse(readFileSync(new URL('../../src/systems/sys-001/sys-001_system.json', import.meta.url), 'utf8'));\n"
        "const sys002 = JSON.parse(readFileSync(new URL('../../src/systems/sys-002/sys-002_system.json', import.meta.url), 'utf8'));\n"
        "assert.ok(Array.isArray(sys001.transitions));\n"
        "assert.ok(sys002.transitions.length > 0);\n"
    )
    DOM_SMOKE = (
        "import assert from 'node:assert/strict';\n"
        "export const smokeReady = true;\n"
        "assert.equal(smokeReady, true);\n"
    )

    def setUp(self) -> None:
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory(prefix="l2_integ_grounding_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.workdir = self.root / "workdir"
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.bundle = load_handoff_bundle(FIXTURE)
        self.contract, _warns = build_state_events_contract(self.bundle, None)
        self.task = integ_contract.build_runtime_integration_task(
            ["SYS-001", "SYS-002"], engine="web-canvas-ts"
        )
        self.session = SessionState(
            project_id="integ-grounding",
            project_name="integ-grounding",
            spec_version="v1.0.0",
            canonical_sha256="a" * 64,
            scope_tier="medium",
            handoff_dir=str(FIXTURE),
            tech_profile=TechProfile(engine_plugin_id="web-canvas-ts"),
            state_events=self.contract,
            tasks={self.task.task_id: self.task},
        )
        self.l1 = Level1Report(passed=True, failed_checks=[], manual_required=[], details={})

    def _package(self) -> dict[str, str]:
        return {
            "game/src/main.js": self.MAIN_JS,
            "game/index.html": self.INDEX_HTML,
            "game/tests/integration/runtime_integration.test.mjs": self.RUNTIME_TEST,
            "game/tests/integration/main_dom_smoke.test.mjs": self.DOM_SMOKE,
        }

    def _write_package(self, package: dict[str, str]) -> list[str]:
        files = []
        for rel, text in package.items():
            target = self.workdir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
            files.append(rel)
        return files

    def _write_declarations(self) -> None:
        for req_id in ("SYS-001", "SYS-002"):
            rel = f"game/src/systems/{req_id.lower()}/{req_id.lower()}_system.json"
            target = self.workdir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(
                json.dumps({"req_id": req_id, "transitions": [{"on_input": "IN_X", "set_state": {"ST_X": 1}}]}),
                encoding="utf-8",
            )

    def _enriched_ctx(self) -> dict:
        ctx = pack_task_context(self.session, self.bundle, self.task)
        integ_contract.enrich_context(ctx, self.session, self.bundle)
        return ctx

    def _qa_pass(self, ac_ids: list[str]) -> dict:
        return {
            "decision": "PASS",
            "findings": [
                {
                    "ac_id": ac_id,
                    "result": "PASS",
                    "defect_type": None,
                    "evidence": "证据充分。",
                    "requirement_quote": None,
                    "fix_hint": None,
                    "suspect_upstream_task_id": None,
                }
                for ac_id in ac_ids
            ],
            "contract_checks": {
                "requirement_landed": True,
                "runtime_entry_wired": True,
                "declared_tests_present": True,
                "key_code_visible": True,
                "evidence": "全部可见。",
            },
            "notes": "ok",
        }

    def test_shared_integ_helpers_match_execution_plane(self) -> None:
        from execution_plane import integ_runtime as l3

        for engine in ("web-canvas-ts", "godot4-2d"):
            session = SessionState(
                project_id="parity",
                project_name="parity",
                spec_version="v1.0.0",
                canonical_sha256="b" * 64,
                scope_tier="medium",
                handoff_dir=str(FIXTURE),
                tech_profile=TechProfile(engine_plugin_id=engine),
                state_events=self.contract,
                tasks={},
            )
            p_l2 = integ_contract.integ_params(session, self.bundle)
            p_l3 = l3.integ_params(session, self.bundle)
            self.assertEqual(p_l2, p_l3)
            self.assertEqual(
                integ_contract.acceptance_criteria_for(p_l2),
                l3.acceptance_criteria_for(p_l3),
            )
            c_l2 = integ_contract.enrich_context(
                {"output_contract": {"max_files": 4}, "guidance_notes": []}, session, self.bundle
            )
            c_l3 = l3.enrich_context(
                {"output_contract": {"max_files": 4}, "guidance_notes": []}, session, self.bundle
            )
            self.assertEqual(c_l2, c_l3)
        self.assertEqual(
            integ_contract.declaration_paths_for(["SYS-002", "SYS-001"]),
            [
                "game/src/systems/sys-002/sys-002_system.json",
                "game/src/systems/sys-001/sys-001_system.json",
            ],
        )

    def test_e8_receiver_enriches_integ_context_with_real_system_req_ids(self) -> None:
        files = self._write_package(self._package())
        self._write_declarations()
        captured: dict = {}

        def fake_qa(task, ctx, l1, bundle, workdir, **kwargs):
            captured["ctx"] = ctx
            return Level2Report(
                decision="PASS",
                reviewer_model="fake-qa",
                findings=[{"ac_id": f"{task.task_id}-AC1", "result": "PASS", "evidence": "ok"}],
            )

        artifacts = {
            "INTEG-RUNTIME": {
                "files": [{"path": rel, "sha256": "0" * 64} for rel in files]
            }
        }
        l1_reports = {
            "INTEG-RUNTIME": Level1Report(
                passed=True, failed_checks=[], manual_required=[], details={}
            ).model_dump(mode="json")
        }
        qa_cfg = {
            "mode": "api",
            "provider": "openai",
            "api_base": "https://qa.example/v1",
            "model": "qa-primary",
            "api_key": "sk-test",
            "timeout_sec": 25,
            "max_attempts": 1,
            "api_backoff": {"max_retries": 0, "base_sec": 0},
        }
        with mock.patch("orchestrator.e8_receiver.run_level2_qa", side_effect=fake_qa):
            result = run_l2_group_reviews(
                self.session,
                self.bundle,
                {"group_id": "TG-INTEG-RUNTIME", "task_ids": ["INTEG-RUNTIME"]},
                artifacts,
                self.workdir,
                l1_reports,
                is_mock_mode=False,
                qa_config=qa_cfg,
            )
        ctx = captured["ctx"]
        self.assertIn("game/src/main.js", ctx["integ_params"]["required_files"])
        self.assertEqual(ctx["integ_params"]["system_req_ids"], ["SYS-001", "SYS-002"])
        self.assertEqual(ctx["requirement"]["system_req_ids"], ["SYS-001", "SYS-002"])
        self.assertEqual(
            [ac["ac_id"] for ac in ctx["acceptance_criteria"]],
            [f"INTEG-RUNTIME-AC{i}" for i in range(1, 7)],
        )
        self.assertEqual(result["reports"]["INTEG-RUNTIME"]["decision"], "PASS")

    def test_e8_receiver_has_no_execution_plane_import(self) -> None:
        tree = ast.parse((ROOT / "orchestrator" / "e8_receiver.py").read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertFalse(alias.name.startswith("execution_plane"), alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module:
                self.assertFalse(node.module.startswith("execution_plane"), node.module)

    def test_integ_package_missing_rule_runtime_assembly_rejected(self) -> None:
        package = self._package()
        package["game/src/main.js"] = "\n".join(
            line for line in self.MAIN_JS.splitlines()
            if "rule_runtime" not in line and not line.startswith("export { sharedCreateRuntime }")
        ) + "\n"
        files = self._write_package(package)
        self._write_declarations()
        ctx = self._enriched_ctx()
        gate = qa.evaluate_l2_contract_grounding(
            self.task, ctx, self.workdir, files, bundle=self.bundle
        )
        joined = "\n".join(gate["violations"])
        self.assertIn("rule_runtime", joined)
        ac_ids = [ac["ac_id"] for ac in ctx["acceptance_criteria"]]
        with mock.patch(
            "se_contracts.level2_qa.open_http_request",
            return_value=_FakeResp({"choices": [{"message": {"content": json.dumps(self._qa_pass(ac_ids))}}]}),
        ):
            rep = qa.run_level2_qa(
                self.task,
                ctx,
                self.l1,
                self.bundle,
                self.workdir,
                changed_files=files,
                is_mock_mode=False,
                qa_config={
                    "mode": "api",
                    "provider": "openai",
                    "model": "qa-primary",
                    "api_base": "https://qa.example/v1",
                    "api_key": "sk-test",
                    "timeout_sec": 25,
                    "max_attempts": 1,
                    "api_backoff": {"max_retries": 0, "base_sec": 0},
                },
            )
        self.assertEqual(rep.decision, "FAIL", rep.model_dump())

    def test_integ_package_not_loading_real_declaration_rejected(self) -> None:
        package = self._package()
        package["game/tests/integration/runtime_integration.test.mjs"] = (
            "import assert from 'node:assert/strict';\n"
            "import { readFileSync } from 'node:fs';\n"
            "const sys001 = JSON.parse(readFileSync(new URL('../../src/systems/sys-001/sys-001_system.json', import.meta.url), 'utf8'));\n"
            "assert.ok(sys001.transitions.length === 0);\n"
        )
        files = self._write_package(package)
        self._write_declarations()
        ctx = self._enriched_ctx()
        gate = qa.evaluate_l2_contract_grounding(
            self.task, ctx, self.workdir, files, bundle=self.bundle
        )
        joined = "\n".join(gate["violations"])
        self.assertIn("未加载真实系统声明", joined)
        self.assertIn("sys-002_system.json", joined)

    def test_gate_gets_real_bundle_or_explicit_system_req_ids_without_enriched_ctx(self) -> None:
        package = self._package()
        package["game/src/main.js"] = "\n".join(
            line for line in self.MAIN_JS.splitlines()
            if "rule_runtime" not in line and not line.startswith("export { sharedCreateRuntime }")
        ) + "\n"
        files = self._write_package(package)
        self._write_declarations()
        plain_ctx = pack_task_context(self.session, self.bundle, self.task)
        gate_bundle = qa.evaluate_l2_contract_grounding(
            self.task, plain_ctx, self.workdir, files, bundle=self.bundle
        )
        self.assertIn("rule_runtime", "\n".join(gate_bundle["violations"]))
        gate_ids = qa.evaluate_l2_contract_grounding(
            self.task,
            plain_ctx,
            self.workdir,
            files,
            system_req_ids=["SYS-001", "SYS-002"],
        )
        self.assertIn("rule_runtime", "\n".join(gate_ids["violations"]))

    def test_good_integ_package_passes_grounding_and_l2_qa(self) -> None:
        files = self._write_package(self._package())
        self._write_declarations()
        ctx = self._enriched_ctx()
        gate = qa.evaluate_l2_contract_grounding(
            self.task, ctx, self.workdir, files, bundle=self.bundle
        )
        self.assertEqual(gate["violations"], [], gate)
        ac_ids = [ac["ac_id"] for ac in ctx["acceptance_criteria"]]
        with mock.patch(
            "se_contracts.level2_qa.open_http_request",
            return_value=_FakeResp({"choices": [{"message": {"content": json.dumps(self._qa_pass(ac_ids))}}]}),
        ):
            rep = qa.run_level2_qa(
                self.task,
                ctx,
                self.l1,
                self.bundle,
                self.workdir,
                changed_files=files,
                is_mock_mode=False,
                qa_config={
                    "mode": "api",
                    "provider": "openai",
                    "model": "qa-primary",
                    "api_base": "https://qa.example/v1",
                    "api_key": "sk-test",
                    "timeout_sec": 25,
                    "max_attempts": 1,
                    "api_backoff": {"max_retries": 0, "base_sec": 0},
                },
            )
        self.assertEqual(rep.decision, "PASS", rep.model_dump())


class TestSeamScenarioAuthorDiagnostics(_CapsCleanup):
    def setUp(self) -> None:
        contract, _sys_item, _bundle = _qa_fixture_objects()
        self.contract = contract
        self.seam = {
            "seam_id": "SEAM-1",
            "checkpoint_id": "XINTEG-REPLAY-01",
            "req_ids": ["SYS-001", "SYS-002"],
            "rule_text": "cross rule",
            "threshold_ref": None,
        }
        self.valid_seam = {
            "schema_version": "seam_scenario/v1",
            "scenario_id": "SEAM-1-S01",
            "checkpoint_id": "XINTEG-REPLAY-01",
            "req_ids": ["SYS-001", "SYS-002"],
            "covers": ["SEAM-1"],
            "initial_state": {},
            "steps": [{"frame": 1, "actions": [{"input": "IN_ACT"}]}],
            "expect": {"final_state": {}, "events_include": ["EVT_DONE"], "events_exclude": []},
        }

    def test_400_max_tokens_reaches_floor_then_removes_and_caches(self) -> None:
        url = "https://seam-max-tokens.unit-test.invalid/v1/chat/completions"
        payloads: list[dict] = []

        def fake_open(req, *, timeout):
            payload = json.loads(req.data.decode("utf-8"))
            payloads.append(payload)
            if "max_tokens" in payload or "max_completion_tokens" in payload:
                raise _http_error(url, 400, "unsupported parameter: max_tokens")
            return _FakeResp(
                {
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {"content": json.dumps(self.valid_seam)},
                        }
                    ]
                }
            )

        cfg = {
            "mode": "api",
            "provider": "openai",
            "api_base": "https://seam-max-tokens.unit-test.invalid/v1",
            "api_key": "sk-test",
            "model": "seam-model",
        }
        with mock.patch("se_contracts.scenario_runner.open_http_request", side_effect=fake_open):
            spec = _author_one_seam_scenario_via_llm(
                seam_id="SEAM-1",
                checkpoint_id="XINTEG-REPLAY-01",
                req_ids=["SYS-001", "SYS-002"],
                rule_text="cross rule",
                state_events=self.contract,
                threshold_ref=None,
                qa_config=cfg,
            )
        self.assertIsNotNone(spec)
        self.assertEqual(
            [p.get("max_tokens") for p in payloads],
            [8192, 4096, 2048, 1024, None],
        )
        self.assertNotIn("max_tokens", payloads[-1])
        self.assertNotIn("max_completion_tokens", payloads[-1])

        payloads.clear()

        def fake_open_cached(req, *, timeout):
            payloads.append(json.loads(req.data.decode("utf-8")))
            return _FakeResp(
                {
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {"content": json.dumps(self.valid_seam)},
                        }
                    ]
                }
            )

        with mock.patch("se_contracts.scenario_runner.open_http_request", side_effect=fake_open_cached):
            spec2 = _author_one_seam_scenario_via_llm(
                seam_id="SEAM-1",
                checkpoint_id="XINTEG-REPLAY-01",
                req_ids=["SYS-001", "SYS-002"],
                rule_text="cross rule",
                state_events=self.contract,
                threshold_ref=None,
                qa_config=cfg,
            )
        self.assertIsNotNone(spec2)
        self.assertEqual(len(payloads), 1)
        self.assertNotIn("max_tokens", payloads[0])

    def test_401_and_404_keep_real_reason_and_structured_diagnostics(self) -> None:
        url = "https://seam-auth.unit-test.invalid/v1/chat/completions"
        long_prefix = "noise " * 1500
        body_message = long_prefix + " INVALID_API_KEY_TAIL_xyz"
        cfg = {
            "mode": "api",
            "provider": "openai",
            "api_base": "https://seam-auth.unit-test.invalid/v1",
            "api_key": "sk-test",
            "model": "seam-model",
        }
        diagnostics: dict = {}
        with mock.patch(
            "se_contracts.scenario_runner.open_http_request",
            side_effect=_http_error(url, 401, body_message),
        ), self.assertLogs("se_contracts.scenario_runner", level="WARNING") as logs:
            spec = _author_one_seam_scenario_via_llm(
                seam_id="SEAM-1",
                checkpoint_id="XINTEG-REPLAY-01",
                req_ids=["SYS-001", "SYS-002"],
                rule_text="cross rule",
                state_events=self.contract,
                threshold_ref=None,
                qa_config=cfg,
                diagnostics=diagnostics,
            )
        self.assertIsNone(spec)
        info = diagnostics["errors"][0]
        self.assertEqual(info["category"], "auth_error")
        self.assertEqual(info["http_status"], 401)
        self.assertIn("INVALID_API_KEY_TAIL_xyz", info["message"])
        self.assertTrue(any("401" in line and "INVALID_API_KEY_TAIL_xyz" in line for line in logs.output))

        diag404: dict = {}
        with mock.patch(
            "se_contracts.scenario_runner.open_http_request",
            side_effect=_http_error(url, 404, "model not found: seam-model"),
        ):
            spec404 = _author_one_seam_scenario_via_llm(
                seam_id="SEAM-1",
                checkpoint_id="XINTEG-REPLAY-01",
                req_ids=["SYS-001", "SYS-002"],
                rule_text="cross rule",
                state_events=self.contract,
                threshold_ref=None,
                qa_config=cfg,
                diagnostics=diag404,
            )
        self.assertIsNone(spec404)
        self.assertEqual(diag404["errors"][0]["category"], "model_not_found")
        self.assertIn("model not found", diag404["errors"][0]["message"])


if __name__ == "__main__":
    unittest.main()
