"""Resilience tests for L2 scenario authoring model calls (bounded timeout/fallback + non-silent errors)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from se_contracts.handoff import load_handoff_bundle
from se_contracts.scenario_runner import _author_scenarios_via_llm, author_scenarios_for_sys
from se_contracts.schemas import (
    EventContractItem,
    InputActionDef,
    OrchestratorError,
    StateContractItem,
    StateEventsContract,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"


class _FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def read(self, size) -> bytes:
        chunk, self._body = self._body[:size], self._body[size:]
        return chunk

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *args) -> bool:
        return False


class TestScenarioAuthorResilience(unittest.TestCase):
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
        self.contract = StateEventsContract(
            source_sha256="test-sha", states=states, events=events, inputs=inputs
        )

    def _qa_config(self, **overrides):
        cfg = {
            "mode": "api",
            "provider": "magpie",
            "api_base": "http://127.0.0.1:3425/v1",
            "api_key": "local-test",
            "model": "primary-model",
            "fallback_model": "fallback-model",
            "timeout_sec": 999,
            "max_attempts": 2,
            "api_backoff": {"base_sec": 0},
        }
        cfg.update(overrides)
        return cfg

    def test_timeout_is_bounded_and_structured_error_reports_attempts(self) -> None:
        timeouts: list[float] = []

        def _timeout(req, *, timeout):
            timeouts.append(timeout)
            raise TimeoutError("simulated hung scenario model")

        with patch("se_contracts.scenario_runner.open_http_request", side_effect=_timeout), patch(
            "se_contracts.scenario_runner.time.sleep"
        ):
            with self.assertRaises(OrchestratorError) as ctx:
                _author_scenarios_via_llm(
                    self.bundle,
                    self.sys_item,
                    self.contract,
                    self._qa_config(),
                )

        exc = ctx.exception
        self.assertEqual(exc.code, "ERR_L2_QA_MODEL_FAILED")
        self.assertEqual(exc.details["models_tried"], ["primary-model", "fallback-model"])
        self.assertEqual(exc.details["attempts"], 4)
        self.assertEqual(exc.details["timeout_sec"], 180.0)
        self.assertEqual(len(timeouts), 4)
        self.assertTrue(all(t == 180.0 for t in timeouts))

    def test_fallback_model_used_after_primary_exhausted(self) -> None:
        models_in_requests: list[str] = []

        def _request(req, *, timeout):
            payload = json.loads(req.data.decode("utf-8"))
            models_in_requests.append(payload["model"])
            if len(models_in_requests) <= 2:
                raise TimeoutError("primary timeout")
            scenario = {
                "schema_version": "scenario/v1",
                "scenario_id": f"{self.sys_item.req_id}-S01",
                "req_id": self.sys_item.req_id,
                "covers": [f"{self.sys_item.req_id}-AC1"],
                "initial_state": {},
                "steps": [],
                "expect": {"final_state": {}, "events_include": [], "events_exclude": []},
            }
            return _FakeResponse(
                {"choices": [{"message": {"content": json.dumps({"scenarios": [scenario]}, ensure_ascii=False)}}]}
            )

        with patch("se_contracts.scenario_runner.open_http_request", side_effect=_request), patch(
            "se_contracts.scenario_runner.time.sleep"
        ):
            scenarios = _author_scenarios_via_llm(
                self.bundle,
                self.sys_item,
                self.contract,
                self._qa_config(),
            )

        self.assertEqual(models_in_requests, ["primary-model", "primary-model", "fallback-model"])
        self.assertGreaterEqual(len(scenarios), 1)

    def test_author_scenarios_failure_is_reported_to_error_out_and_falls_back(self) -> None:
        with tempfile.TemporaryDirectory(prefix="scenario_author_resilience_") as tmp:
            target_root = Path(tmp)
            errors: list[str] = []
            with patch(
                "se_contracts.scenario_runner._author_scenarios_via_llm",
                side_effect=OrchestratorError(
                    "ERR_L2_QA_MODEL_FAILED",
                    "simulated scenario author timeout",
                    {"attempts": 2, "timeout_sec": 180},
                ),
            ):
                scenarios, rels = author_scenarios_for_sys(
                    self.bundle,
                    self.sys_item,
                    self.contract,
                    target_root,
                    is_mock_mode=False,
                    qa_config=self._qa_config(),
                    error_out=errors,
                )
        self.assertEqual(len(errors), 1)
        self.assertIn("ERR_L2_QA_MODEL_FAILED", errors[0])
        self.assertGreaterEqual(len(scenarios), 1)
        self.assertGreaterEqual(len(rels), 1)

    def test_llm_prompt_and_payload_include_all_inputs_coverage_and_anti_tautology_rules(self) -> None:
        captured: list[dict] = []

        def _capture(req, *, timeout):
            payload = json.loads(req.data.decode("utf-8"))
            captured.append(payload)
            scenario = {
                "schema_version": "scenario/v1",
                "scenario_id": f"{self.sys_item.req_id}-S01",
                "req_id": self.sys_item.req_id,
                "covers": [f"{self.sys_item.req_id}-AC1"],
                "initial_state": {},
                "steps": [],
                "expect": {"final_state": {}, "events_include": [], "events_exclude": []},
            }
            return _FakeResponse(
                {"choices": [{"message": {"content": json.dumps({"scenarios": [scenario]}, ensure_ascii=False)}}]}
            )

        with patch("se_contracts.scenario_runner.open_http_request", side_effect=_capture), patch(
            "se_contracts.scenario_runner.time.sleep"
        ):
            _author_scenarios_via_llm(
                self.bundle,
                self.sys_item,
                self.contract,
                self._qa_config(max_attempts=1),
            )

        self.assertEqual(len(captured), 1)
        messages = captured[0]["messages"]
        sys_msg = messages[0]["content"]
        user_obj = json.loads(messages[1]["content"])
        self.assertIn("owned_inputs", user_obj)
        self.assertIn("owned_states", user_obj)
        self.assertIn("owned_events", user_obj)
        self.assertNotIn("all_contract_inputs", user_obj)
        self.assertIn("all_contract_events_for_exclude_or_inject", user_obj)
        self.assertIn("coverage_requirements", user_obj)
        self.assertIn("negative_required", user_obj["coverage_requirements"])
        self.assertIn("严禁恒真与回显", sys_msg)
        self.assertIn("owned_inputs", sys_msg)
        self.assertIn("coverage_requirements.negative_required", sys_msg)

        with tempfile.TemporaryDirectory(prefix="scenario_author_rev_") as tmp:
            with patch(
                "se_contracts.scenario_runner._author_scenarios_via_llm",
                side_effect=[[], []],
            ) as mock_llm, patch(
                "se_contracts.scenario_runner.validate_scenarios",
                side_effect=[
                    OrchestratorError("ERR_SCENARIO_INVALID", "期望事件全部由 inject_event 注入提供"),
                    OrchestratorError("ERR_SCENARIO_INVALID", "期望事件全部由 inject_event 注入提供"),
                    None,
                ],
            ):
                author_scenarios_for_sys(
                    self.bundle,
                    self.sys_item,
                    self.contract,
                    Path(tmp),
                    is_mock_mode=False,
                    qa_config=self._qa_config(fallback_model=""),
                    error_out=[],
                )
        self.assertGreaterEqual(mock_llm.call_count, 2)
        second_rev = mock_llm.call_args_list[1].kwargs.get("force_revision_note", "")
        self.assertIn("inject_event", second_rev)
        self.assertIn("owned_inputs", second_rev)
        self.assertIn("events_exclude", second_rev)
        self.assertIn("steps=[]", second_rev)

    def test_empty_steps_scenario_with_positive_expectation_rejected(self) -> None:
        from se_contracts.scenario_policy import build_coverage
        from se_contracts.scenario_runner import find_tautological_scenarios, validate_scenarios
        from se_contracts.schemas import ScenarioExpect, ScenarioSpec

        state_id = self.sys_item.exposed_state_ids[0].id
        event_id = self.sys_item.emitted_event_ids[0].id
        empty_steps_sc = ScenarioSpec(
            scenario_id="SCN-EMPTY-STEPS-IMPOSSIBLE",
            req_id=self.sys_item.req_id,
            covers=[f"{self.sys_item.req_id}-AC1"],
            initial_state={state_id: 0.99},
            steps=[],
            expect=ScenarioExpect(
                final_state={state_id: 0.0},
                events_include=[event_id],
                events_exclude=[],
            ),
        )
        taut_errors = find_tautological_scenarios([empty_steps_sc])
        self.assertTrue(taut_errors, "空 steps 即使带有正向状态/事件断言也必须被拦截")
        self.assertIn("空步", taut_errors[0])
        with self.assertRaises(OrchestratorError):
            validate_scenarios([empty_steps_sc], self.sys_item, self.contract)
        cov = build_coverage([empty_steps_sc], self.sys_item, self.contract)
        self.assertIn("SCN-EMPTY-STEPS-IMPOSSIBLE", cov["tautology_risks"])


if __name__ == "__main__":
    unittest.main()
