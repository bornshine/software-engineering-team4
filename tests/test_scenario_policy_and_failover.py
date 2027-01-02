"""Tests for Track 2 scenario policy, combined repair feedback, JSON truncation repair,
isolated ModelPoolStore failover, and SE_SCENARIO_LEAN_MODE."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from model_library import ModelPoolStore
from se_contracts.contracts_builder import build_state_events_contract
from se_contracts.handoff import load_handoff_bundle
from se_contracts.scenario_policy import (
    _tautology_risk,
    build_coverage,
    derive_coverage_requirements,
)
from se_contracts.scenario_runner import (
    _author_scenarios_via_llm,
    _try_pool_failover_qa_config,
    author_scenarios_for_sys,
    find_tautological_scenarios,
    validate_scenarios,
)
from se_contracts.schemas import (
    EventContractItem,
    EventDef,
    InputActionDef,
    OrchestratorError,
    ScenarioExpect,
    ScenarioSpec,
    ScenarioStep,
    StateContractItem,
    StateDef,
    StateEventsContract,
    SystemDeliverable,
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


def _build_bounded_sys() -> tuple[SystemDeliverable, StateEventsContract]:
    sys_item = SystemDeliverable(
        req_id="SYS-005",
        title="HUD 指示槽与升级抑制",
        linked_gdd_ref="GDD-01",
        priority="P0",
        business_rules=[
            "锁定或金币不足时输入 IN_UPGRADE 不得触发 EVT_UPGRADE_BUY，状态保持不变。",
            "支持存档与读档，七日终局结算。",
        ],
        acceptance_criteria=[
            "[SYS-005-AC1][HARD] 正常升级使 ST_HUD_SIGNAGE_SLOTS 增长至 4 并触发 EVT_UPGRADE_BUY。",
            "[SYS-005-AC2][HARD] 锁定时点击 IN_UPGRADE 禁止触发 EVT_UPGRADE_BUY。",
        ],
        exposed_state_ids=[
            StateDef(id="ST_HUD_SIGNAGE_SLOTS", value_type="int(0..4)", meaning="槽位数量 0..4"),
        ],
        emitted_event_ids=[
            EventDef(id="EVT_UPGRADE_BUY", meaning="升级购买成功"),
            EventDef(id="EVT_DAY_SETTLED", meaning="七日结算"),
        ],
        inputs=["IN_UPGRADE", "IN_ADVANCE_PHASE"],
    )
    contract = StateEventsContract(
        source_sha256="test-sha",
        states=[
            StateContractItem(
                id="ST_HUD_SIGNAGE_SLOTS",
                value_type="int(0..4)",
                owner_req="SYS-005",
                meaning="槽位数量 0..4",
            )
        ],
        events=[
            EventContractItem(id="EVT_UPGRADE_BUY", owner_req="SYS-005", meaning="升级购买成功"),
            EventContractItem(id="EVT_DAY_SETTLED", owner_req="SYS-005", meaning="七日结算"),
        ],
        inputs=[
            InputActionDef(id="IN_UPGRADE", req_id="SYS-005", source_text="IN_UPGRADE"),
            InputActionDef(id="IN_ADVANCE_PHASE", req_id="SYS-005", source_text="IN_ADVANCE_PHASE 阶段切换"),
        ],
    )
    return sys_item, contract


class TestNegativeInhibitVsTautology(unittest.TestCase):
    def setUp(self) -> None:
        self.sys_item, self.contract = _build_bounded_sys()

    def test_input_driven_negative_inhibit_is_valid(self) -> None:
        neg = ScenarioSpec(
            scenario_id="SYS-005-NEG",
            req_id="SYS-005",
            covers=["SYS-005-AC2"],
            initial_state={"ST_HUD_SIGNAGE_SLOTS": 1},
            steps=[ScenarioStep(frame=1, actions=[{"input": "IN_UPGRADE", "mode": "locked"}])],
            expect=ScenarioExpect(
                final_state={"ST_HUD_SIGNAGE_SLOTS": 1},
                events_include=[],
                events_exclude=["EVT_UPGRADE_BUY"],
            ),
        )
        pos = ScenarioSpec(
            scenario_id="SYS-005-POS",
            req_id="SYS-005",
            covers=["SYS-005-AC1"],
            initial_state={"ST_HUD_SIGNAGE_SLOTS": 0},
            steps=[ScenarioStep(frame=1, actions=[{"input": "IN_UPGRADE"}])],
            expect=ScenarioExpect(
                final_state={"ST_HUD_SIGNAGE_SLOTS": 4},
                events_include=["EVT_UPGRADE_BUY"],
            ),
        )
        self.assertFalse(_tautology_risk(neg))
        self.assertEqual([], find_tautological_scenarios([neg]))
        validate_scenarios([pos, neg], self.sys_item, self.contract)
        cov = build_coverage([pos, neg], self.sys_item, self.contract)
        self.assertEqual([], cov["tautology_risks"])
        self.assertTrue(cov["covered"]["negative"])

    def test_true_tautologies_still_rejected(self) -> None:
        zero_actions = ScenarioSpec(
            scenario_id="T-ZERO",
            req_id="SYS-005",
            covers=["SYS-005-AC1"],
            initial_state={"ST_HUD_SIGNAGE_SLOTS": 0},
            steps=[],
            expect=ScenarioExpect(events_exclude=["EVT_UPGRADE_BUY"]),
        )
        inject_echo = ScenarioSpec(
            scenario_id="T-ECHO",
            req_id="SYS-005",
            covers=["SYS-005-AC1"],
            initial_state={"ST_HUD_SIGNAGE_SLOTS": 0},
            steps=[ScenarioStep(frame=1, actions=[{"input": "IN_UPGRADE"}, {"inject_event": "EVT_UPGRADE_BUY"}])],
            expect=ScenarioExpect(events_include=["EVT_UPGRADE_BUY"], events_exclude=["EVT_DAY_SETTLED"]),
        )
        empty_expect = ScenarioSpec(
            scenario_id="T-EMPTY",
            req_id="SYS-005",
            covers=["SYS-005-AC1"],
            initial_state={"ST_HUD_SIGNAGE_SLOTS": 1},
            steps=[ScenarioStep(frame=1, actions=[{"input": "IN_UPGRADE"}])],
            expect=ScenarioExpect(final_state={"ST_HUD_SIGNAGE_SLOTS": 1}, events_include=[], events_exclude=[]),
        )
        bare_exclude_no_input = ScenarioSpec(
            scenario_id="T-BARE-EXC",
            req_id="SYS-005",
            covers=["SYS-005-AC2"],
            initial_state={"ST_HUD_SIGNAGE_SLOTS": 1},
            steps=[ScenarioStep(frame=1, actions=[{"inject_event": "EVT_DAY_SETTLED"}])],
            expect=ScenarioExpect(final_state={"ST_HUD_SIGNAGE_SLOTS": 1}, events_include=[], events_exclude=["EVT_UPGRADE_BUY"]),
        )
        for bad in (zero_actions, inject_echo, empty_expect, bare_exclude_no_input):
            with self.subTest(scenario=bad.scenario_id):
                self.assertTrue(_tautology_risk(bad))
                self.assertTrue(find_tautological_scenarios([bad]))


class TestCombinedFeedbackAndRepairLoop(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bundle = load_handoff_bundle(FIXTURE)
        cls.sys_item, cls.contract = _build_bounded_sys()

    def _valid_full_set(self) -> list[ScenarioSpec]:
        return [
            ScenarioSpec(
                scenario_id="SYS-005-LOW",
                req_id="SYS-005",
                covers=["SYS-005-AC1"],
                initial_state={"ST_HUD_SIGNAGE_SLOTS": 1},
                steps=[ScenarioStep(frame=1, actions=[{"input": "IN_UPGRADE", "mode": "clear"}])],
                expect=ScenarioExpect(final_state={"ST_HUD_SIGNAGE_SLOTS": 0}, events_exclude=["EVT_UPGRADE_BUY"]),
            ),
            ScenarioSpec(
                scenario_id="SYS-005-HIGH",
                req_id="SYS-005",
                covers=["SYS-005-AC1", "SYS-005-AC2"],
                initial_state={"ST_HUD_SIGNAGE_SLOTS": 0},
                steps=[
                    ScenarioStep(frame=1, actions=[{"op": "save", "slot": "s1"}]),
                    ScenarioStep(frame=2, actions=[{"input": "IN_UPGRADE"}]),
                    ScenarioStep(frame=3, actions=[{"op": "load", "slot": "s1"}]),
                    ScenarioStep(frame=4, actions=[{"input": "IN_ADVANCE_PHASE"}]),
                ],
                expect=ScenarioExpect(
                    final_state={"ST_HUD_SIGNAGE_SLOTS": 4},
                    events_include=["EVT_UPGRADE_BUY"],
                ),
            ),
        ]

    def test_invalid_does_not_short_circuit_coverage_feedback_and_3_attempts(self) -> None:
        taut_1 = ScenarioSpec(
            scenario_id="TAUT-1",
            req_id="SYS-005",
            covers=["SYS-005-AC1"],
            initial_state={"ST_HUD_SIGNAGE_SLOTS": 2},
            steps=[],
            expect=ScenarioExpect(final_state={"ST_HUD_SIGNAGE_SLOTS": 2}),
        )
        taut_2 = ScenarioSpec(
            scenario_id="TAUT-2",
            req_id="SYS-005",
            covers=["SYS-005-AC2"],
            initial_state={"ST_HUD_SIGNAGE_SLOTS": 2},
            steps=[ScenarioStep(frame=1, actions=[{"input": "IN_UPGRADE"}])],
            expect=ScenarioExpect(final_state={"ST_HUD_SIGNAGE_SLOTS": 2}),
        )
        mid_partial = ScenarioSpec(
            scenario_id="MID-POS",
            req_id="SYS-005",
            covers=["SYS-005-AC1", "SYS-005-AC2"],
            initial_state={"ST_HUD_SIGNAGE_SLOTS": 1},
            steps=[ScenarioStep(frame=1, actions=[{"input": "IN_UPGRADE"}])],
            expect=ScenarioExpect(
                final_state={"ST_HUD_SIGNAGE_SLOTS": 2},
                events_include=["EVT_UPGRADE_BUY"],
                events_exclude=["EVT_DAY_SETTLED"],
            ),
        )
        full = self._valid_full_set()
        with tempfile.TemporaryDirectory() as td:
            errors: list[str] = []
            with patch(
                "se_contracts.scenario_runner._author_scenarios_via_llm",
                side_effect=[[taut_1, taut_2], [mid_partial], full],
            ) as mock_llm:
                specs, _ = author_scenarios_for_sys(
                    self.bundle,
                    self.sys_item,
                    self.contract,
                    Path(td),
                    is_mock_mode=False,
                    qa_config={"api_key": "fake", "allow_pool_failover": False},
                    force_revision_note="init-note",
                    error_out=errors,
                )
        self.assertEqual([], errors)
        self.assertEqual(3, mock_llm.call_count)
        rev1 = mock_llm.call_args_list[1].kwargs["force_revision_note"]
        self.assertIn("TAUT-1", rev1)
        self.assertIn("TAUT-2", rev1)
        self.assertIn("ST_HUD_SIGNAGE_SLOTS", rev1)
        self.assertIn("下界 0", rev1)
        self.assertIn("上界 4", rev1)
        rev2 = mock_llm.call_args_list[2].kwargs["force_revision_note"]
        self.assertIn("下界 0", rev2)
        self.assertIn("上界 4", rev2)
        self.assertEqual({s.scenario_id for s in full}, {s.scenario_id for s in specs})

    def test_auto_prune_tautology_accepts_clean_subset_immediately(self) -> None:
        full = self._valid_full_set()
        extra_taut = ScenarioSpec(
            scenario_id="TAUT-DROP",
            req_id="SYS-005",
            covers=["SYS-005-AC1"],
            initial_state={"ST_HUD_SIGNAGE_SLOTS": 1},
            steps=[],
            expect=ScenarioExpect(final_state={"ST_HUD_SIGNAGE_SLOTS": 1}),
        )
        with tempfile.TemporaryDirectory() as td:
            errors: list[str] = []
            with patch(
                "se_contracts.scenario_runner._author_scenarios_via_llm",
                return_value=[*full, extra_taut],
            ) as mock_llm:
                specs, _ = author_scenarios_for_sys(
                    self.bundle,
                    self.sys_item,
                    self.contract,
                    Path(td),
                    is_mock_mode=False,
                    qa_config={"api_key": "fake", "allow_pool_failover": False},
                    error_out=errors,
                )
        self.assertEqual([], errors)
        self.assertEqual(1, mock_llm.call_count)
        self.assertNotIn("TAUT-DROP", {s.scenario_id for s in specs})


class TestJsonTruncationRepairPrompt(unittest.TestCase):
    def setUp(self) -> None:
        self.bundle = load_handoff_bundle(FIXTURE)
        self.sys_item, self.contract = _build_bounded_sys()

    def test_truncated_length_triggers_compact_repair_prompt_and_recovers(self) -> None:
        captured_user_prompts: list[str] = []
        good_scenario = {
            "schema_version": "scenario/v1",
            "scenario_id": "SYS-005-S01",
            "req_id": "SYS-005",
            "covers": ["SYS-005-AC1", "SYS-005-AC2"],
            "initial_state": {"ST_HUD_SIGNAGE_SLOTS": 0},
            "steps": [{"frame": 1, "actions": [{"input": "IN_UPGRADE"}]}],
            "expect": {"final_state": {"ST_HUD_SIGNAGE_SLOTS": 4}, "events_include": ["EVT_UPGRADE_BUY"], "events_exclude": []},
        }

        def _fake_open(req, *, timeout):
            payload = json.loads(req.data.decode("utf-8"))
            captured_user_prompts.append(payload["messages"][1]["content"])
            if len(captured_user_prompts) == 1:
                return _FakeResponse({
                    "choices": [{
                        "finish_reason": "length",
                        "message": {"content": '{"scenarios": [{"scenario_id": "SYS-005-S01", "steps": ['},
                    }]
                })
            return _FakeResponse({
                "choices": [{
                    "finish_reason": "stop",
                    "message": {"content": json.dumps({"scenarios": [good_scenario]}, ensure_ascii=False)},
                }]
            })

        qa_cfg = {
            "mode": "api",
            "provider": "openai",
            "api_base": "https://example.invalid/v1",
            "api_key": "test-key",
            "model": "test-model",
            "max_attempts": 2,
            "api_backoff": {"base_sec": 0},
            "allow_pool_failover": False,
        }
        with patch("se_contracts.scenario_runner.open_http_request", side_effect=_fake_open), patch(
            "se_contracts.scenario_runner.time.sleep"
        ):
            specs = _author_scenarios_via_llm(self.bundle, self.sys_item, self.contract, qa_cfg)

        self.assertEqual(2, len(captured_user_prompts))
        self.assertIn("因过长被截断", captured_user_prompts[1])
        self.assertIn("4~6 个紧凑场景", captured_user_prompts[1])
        self.assertEqual(1, len(specs))

    def test_syntax_error_diagnostic_includes_finish_reason_len_and_decode_detail(self) -> None:
        def _bad_json(req, *, timeout):
            return _FakeResponse({
                "choices": [{
                    "finish_reason": "stop",
                    "message": {"content": '{"scenarios": [invalid_token]}'},
                }]
            })

        qa_cfg = {
            "mode": "api",
            "provider": "openai",
            "api_base": "https://example.invalid/v1",
            "api_key": "test-key",
            "model": "test-model",
            "max_attempts": 1,
            "api_backoff": {"base_sec": 0},
            "allow_pool_failover": False,
        }
        with patch("se_contracts.scenario_runner.open_http_request", side_effect=_bad_json):
            with self.assertRaises(OrchestratorError) as ctx:
                _author_scenarios_via_llm(self.bundle, self.sys_item, self.contract, qa_cfg)
        last_err = ctx.exception.details["last_error"]
        self.assertIn("finish_reason=stop", last_err)
        self.assertIn("len=", last_err)
        self.assertIn("JSONDecodeError", last_err)


class TestModelPoolFailover(unittest.TestCase):
    def _create_isolated_pool(self, td: str) -> Path:
        pool_path = Path(td) / "_model_pool.json"
        store = ModelPoolStore(pool_path, auto_discover=False)
        store.models = [
            {
                "id": "codex-cli::codex-default",
                "provider": "codex-cli",
                "adapter": "cli",
                "runtime": "codex-cli",
                "model": "codex-default",
                "api_base": "",
                "api_key_env": "OPENAI_API_KEY",
                "probe_status": "ok",
            },
            {
                "id": "openai::healthy-backup",
                "provider": "openai",
                "adapter": "api",
                "model": "healthy-backup",
                "api_base": "https://example.invalid/v1",
                "api_key_env": "OPENAI_API_KEY",
                "api_key": "backup-key",
                "probe_status": "unknown",
            },
        ]
        store.strategy = "single"
        store.single_model_id = "codex-cli::codex-default"
        store._save()
        return pool_path

    def test_pool_failover_rotates_cli_to_verified_api_model(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pool_path = self._create_isolated_pool(td)
            probed: list[str] = []

            def _stub_probe(entry):
                probed.append(entry["model"])
                return {"id": entry["id"], "ok": True, "latency_sec": 0.1, "error_message": ""}

            cfg = {
                "mode": "cli",
                "provider": "codex-cli",
                "runtime": "codex-cli",
                "model": "codex-default",
                "model_pool_path": str(pool_path),
            }
            new_cfg = _try_pool_failover_qa_config(
                cfg,
                "codex-default",
                "FileNotFoundError: codex not found",
                {"codex-default"},
                probe_fn=_stub_probe,
            )
            self.assertIsNotNone(new_cfg)
            assert new_cfg is not None
            self.assertEqual("healthy-backup", new_cfg["model"])
            self.assertEqual("api", new_cfg["mode"])
            self.assertEqual("openai", new_cfg["provider"])
            self.assertNotIn("runtime", new_cfg)
            self.assertEqual(["healthy-backup"], probed)

    def test_pool_failover_disabled_by_env_or_synthetic_host(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pool_path = self._create_isolated_pool(td)
            cfg = {
                "mode": "api",
                "provider": "openai",
                "api_base": "https://example.invalid/v1",
                "model": "codex-default",
                "model_pool_path": str(pool_path),
            }
            with patch.dict(os.environ, {"SE_DISABLE_QA_POOL_FAILOVER": "1"}):
                self.assertIsNone(_try_pool_failover_qa_config(cfg, "codex-default", "err", set()))


class TestLeanScenarioMode(unittest.TestCase):
    def setUp(self) -> None:
        self.sys_item, self.contract = _build_bounded_sys()

    def test_lean_mode_relaxes_verbose_boundaries_while_strict_keeps_them(self) -> None:
        minimal = [
            ScenarioSpec(
                scenario_id="SYS-005-MIN-POS",
                req_id="SYS-005",
                covers=["SYS-005-AC1"],
                initial_state={"ST_HUD_SIGNAGE_SLOTS": 1},
                steps=[ScenarioStep(frame=1, actions=[{"input": "IN_UPGRADE"}])],
                expect=ScenarioExpect(final_state={"ST_HUD_SIGNAGE_SLOTS": 2}, events_include=["EVT_UPGRADE_BUY"]),
            ),
            ScenarioSpec(
                scenario_id="SYS-005-MIN-NEG",
                req_id="SYS-005",
                covers=["SYS-005-AC2"],
                initial_state={"ST_HUD_SIGNAGE_SLOTS": 1},
                steps=[ScenarioStep(frame=1, actions=[{"input": "IN_UPGRADE", "mode": "locked"}])],
                expect=ScenarioExpect(final_state={"ST_HUD_SIGNAGE_SLOTS": 1}, events_exclude=["EVT_UPGRADE_BUY"]),
            ),
        ]
        with patch.dict(os.environ, {"SE_SCENARIO_LEAN_MODE": ""}, clear=False):
            strict_reqs = derive_coverage_requirements(self.sys_item, self.contract)
            self.assertFalse(strict_reqs["lean_mode"])
            self.assertTrue(strict_reqs["boundary_required"])
            strict_cov = build_coverage(minimal, self.sys_item, self.contract)
            self.assertEqual("gaps", strict_cov["status"])
            strict_cats = {g["category"] for g in strict_cov["gaps"] if g.get("applicable", True)}
            self.assertIn("boundary_low", strict_cats)
            self.assertIn("boundary_high", strict_cats)
            self.assertIn("phase_day", strict_cats)
            self.assertIn("save_load", strict_cats)

        with patch.dict(os.environ, {"SE_SCENARIO_LEAN_MODE": "1"}, clear=False):
            lean_reqs = derive_coverage_requirements(self.sys_item, self.contract)
            self.assertTrue(lean_reqs["lean_mode"])
            self.assertFalse(lean_reqs["boundary_required"])
            self.assertTrue(lean_reqs["negative_required"])
            lean_cov = build_coverage(minimal, self.sys_item, self.contract)
            self.assertEqual("complete", lean_cov["status"], lean_cov)
            blocking = [g for g in lean_cov["gaps"] if g.get("applicable", True)]
            self.assertEqual([], blocking)
            # Dropping negative scenario still blocks in lean mode!
            lean_no_neg = build_coverage([minimal[0]], self.sys_item, self.contract)
            self.assertEqual("gaps", lean_no_neg["status"])
            lean_no_neg_cats = {g["category"] for g in lean_no_neg["gaps"] if g.get("applicable", True)}
            self.assertIn("ac_coverage", lean_no_neg_cats)
            self.assertIn("negative", lean_no_neg_cats)


if __name__ == "__main__":
    unittest.main()
