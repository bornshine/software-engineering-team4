"""Regression tests for replay rule semantics and L1 FAIL feedback propagation.

Covers the real-e2e SYS-001 failure (evidence 376):
1. Rule ``mode`` only constrains actions that also declare ``mode``.
2. ``when_state`` supports literal equality and operator objects
   ``{eq, ne, lt, lte, gt, gte, in}``; unknown operators do not match and are diagnosed.
3. ``set_state`` supports literals and ``+N``/``-N`` deltas with clamp.
4. The authoritative JS template and the Python interpreter agree on all semantics.
5. L1 FAIL feedback carries concrete ``evidence.failed_checks`` text (not just the
   generic check detail), both for item feedback and ``_produce`` previous_feedback.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from execution_plane import Model, Producer, StandaloneExecutionRuntime
from execution_plane.revision import artifact_input
from execution_plane.service import (
    L1_FAILURE_FEEDBACK_MAX_CHARS,
    _check_failure_reason,
    _feedback_list,
)
from se_contracts.context import build_output_contract
from se_contracts.scenario_runner import run_scenarios_replay_with_evidence
from se_contracts.schemas import Level1Report, ScenarioSpec

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "se_contracts" / "templates" / "scenario_replay.mjs"
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"
NODE = shutil.which("node.exe") or shutil.which("node") or ""
FAILED_CHECK_TEXT = "SYS-001-S01: 期望触发事件 EVT_CASE_OPENED 未触发（实际=[]）"


def _scenario(
    steps,
    *,
    initial_state=None,
    final_state=None,
    events_include=None,
    events_exclude=None,
):
    return {
        "schema_version": "scenario/v1",
        "scenario_id": "SYS-900-S01",
        "req_id": "SYS-900",
        "covers": ["SYS-900-AC1"],
        "initial_state": initial_state or {},
        "steps": [{"frame": idx, "actions": [act]} for idx, act in enumerate(steps, start=1)],
        "expect": {
            "final_state": final_state or {},
            "events_include": events_include or [],
            "events_exclude": events_exclude or [],
        },
    }


def _impl(transitions, *, inputs, states, events):
    return {
        "req_id": "SYS-900",
        "inputs": list(inputs),
        "states": list(states),
        "events": list(events),
        "transitions": transitions,
    }


@unittest.skipUnless(NODE, "需要 Node.js 执行权威场景回放模板")
class TestReplayRuleSemantics(unittest.TestCase):
    def _run_both(self, impl, scenario):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            sys_dir = work / "game" / "src" / "systems" / "sys-900"
            sys_dir.mkdir(parents=True)
            (sys_dir / "sys-900_system.json").write_text(
                json.dumps(impl, ensure_ascii=False), encoding="utf-8"
            )
            scen_file = work / "scenario.json"
            scen_file.write_text(json.dumps(scenario, ensure_ascii=False), encoding="utf-8")
            proc = subprocess.run(
                [NODE, str(TEMPLATE), str(scen_file)],
                cwd=str(work),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            js = json.loads(proc.stdout.strip())
            spec = ScenarioSpec.model_validate(scenario)
            _ok, errors, evidence = run_scenarios_replay_with_evidence(
                [spec], work, "SYS-900", is_mock_mode=True
            )
            self.assertEqual(len(evidence["per_scenario_results"]), 1, errors)
            py = evidence["per_scenario_results"][0]
            return js, py, evidence

    def _assert_agrees(self, js, py):
        self.assertEqual(js["passed"], py["passed"], (js, py))
        self.assertEqual(js["final_state"], py["final_state"], (js, py))
        self.assertEqual(js["emitted_events"], py["emitted_events"], (js, py))

    def test_rule_with_mode_still_matches_action_without_mode(self) -> None:
        impl = _impl(
            [
                {
                    "on_input": "IN_A",
                    "mode": "set",
                    "set_state": {"ST_X": 1},
                    "emit_events": ["EVT_X"],
                }
            ],
            inputs=["IN_A"],
            states=["ST_X"],
            events=["EVT_X"],
        )
        scenario = _scenario(
            [{"input": "IN_A"}],
            initial_state={"ST_X": 0},
            final_state={"ST_X": 1},
            events_include=["EVT_X"],
        )
        js, py, _ = self._run_both(impl, scenario)
        self.assertIs(js["passed"], True, js)
        self.assertIs(py["passed"], True, py)
        self.assertEqual(js["emitted_events"], ["EVT_X"])
        self._assert_agrees(js, py)

    def test_action_mode_mismatch_skips_rule_and_match_triggers(self) -> None:
        impl = _impl(
            [
                {
                    "on_input": "IN_A",
                    "mode": "set",
                    "set_state": {"ST_X": 1},
                    "emit_events": ["EVT_X"],
                },
                {"on_input": "IN_B", "emit_events": ["EVT_Y"]},
            ],
            inputs=["IN_A", "IN_B"],
            states=["ST_X"],
            events=["EVT_X", "EVT_Y"],
        )
        mismatch = _scenario(
            [{"input": "IN_B"}, {"input": "IN_A", "mode": "other"}],
            initial_state={"ST_X": 0},
            final_state={"ST_X": 0},
            events_include=["EVT_Y"],
            events_exclude=["EVT_X"],
        )
        js, py, _ = self._run_both(impl, mismatch)
        self.assertIs(js["passed"], True, js)
        self.assertEqual(js["emitted_events"], ["EVT_Y"])
        self._assert_agrees(js, py)

        matched = _scenario(
            [{"input": "IN_A", "mode": "set"}],
            initial_state={"ST_X": 0},
            final_state={"ST_X": 1},
            events_include=["EVT_X"],
        )
        js, py, _ = self._run_both(impl, matched)
        self.assertIs(js["passed"], True, js)
        self.assertIs(py["passed"], True, py)
        self.assertEqual(js["emitted_events"], ["EVT_X"])
        self._assert_agrees(js, py)

    def test_when_state_lt_object_matches_below_boundary_only(self) -> None:
        impl = _impl(
            [
                {
                    "on_input": "IN_A",
                    "when_state": {"ST_X": {"lt": 5}},
                    "set_state": {"ST_X": "+1"},
                    "emit_events": ["EVT_HIT"],
                },
                {"on_input": "IN_B", "emit_events": ["EVT_ALWAYS"]},
            ],
            inputs=["IN_A", "IN_B"],
            states=["ST_X"],
            events=["EVT_HIT", "EVT_ALWAYS"],
        )
        below = _scenario(
            [{"input": "IN_A"}],
            initial_state={"ST_X": 3},
            final_state={"ST_X": 4},
            events_include=["EVT_HIT"],
        )
        js, py, _ = self._run_both(impl, below)
        self.assertIs(js["passed"], True, js)
        self.assertIs(py["passed"], True, py)
        self.assertEqual(js["emitted_events"], ["EVT_HIT"])
        self._assert_agrees(js, py)

        at_boundary = _scenario(
            [{"input": "IN_B"}, {"input": "IN_A"}],
            initial_state={"ST_X": 5},
            final_state={"ST_X": 5},
            events_include=["EVT_ALWAYS"],
            events_exclude=["EVT_HIT"],
        )
        js, py, _ = self._run_both(impl, at_boundary)
        self.assertIs(js["passed"], True, js)
        self.assertIs(py["passed"], True, py)
        self.assertEqual(js["emitted_events"], ["EVT_ALWAYS"])
        self._assert_agrees(js, py)

    def test_when_state_operators_and_literal_equality(self) -> None:
        impl = _impl(
            [
                {"on_input": "IN_EQ", "when_state": {"ST_X": {"eq": 3}}, "emit_events": ["EVT_EQ"]},
                {"on_input": "IN_NE", "when_state": {"ST_X": {"ne": 3}}, "emit_events": ["EVT_NE"]},
                {"on_input": "IN_IN", "when_state": {"ST_X": {"in": [1, 3, 5]}}, "emit_events": ["EVT_IN"]},
                {"on_input": "IN_GT", "when_state": {"ST_X": {"gt": 3}}, "emit_events": ["EVT_GT"]},
                {"on_input": "IN_GTE", "when_state": {"ST_X": {"gte": 3}}, "emit_events": ["EVT_GTE"]},
                {"on_input": "IN_LTE", "when_state": {"ST_X": {"lte": 3}}, "emit_events": ["EVT_LTE"]},
                {
                    "on_input": "IN_MULTI",
                    "when_state": {"ST_X": {"gte": 2, "lt": 5}},
                    "emit_events": ["EVT_MULTI"],
                },
                {
                    "on_input": "IN_LITERAL",
                    "when_state": {"ST_MODE": "ready"},
                    "set_state": {"ST_X": "+2"},
                    "emit_events": ["EVT_LITERAL"],
                },
                {"on_input": "IN_ALWAYS", "emit_events": ["EVT_ALWAYS"]},
            ],
            inputs=[
                "IN_EQ",
                "IN_NE",
                "IN_IN",
                "IN_GT",
                "IN_GTE",
                "IN_LTE",
                "IN_MULTI",
                "IN_LITERAL",
                "IN_ALWAYS",
            ],
            states=["ST_X", "ST_MODE"],
            events=[
                "EVT_EQ",
                "EVT_NE",
                "EVT_IN",
                "EVT_GT",
                "EVT_GTE",
                "EVT_LTE",
                "EVT_MULTI",
                "EVT_LITERAL",
                "EVT_ALWAYS",
            ],
        )
        at_three = _scenario(
            [
                {"input": "IN_EQ"},
                {"input": "IN_NE"},
                {"input": "IN_IN"},
                {"input": "IN_GT"},
                {"input": "IN_GTE"},
                {"input": "IN_LTE"},
                {"input": "IN_MULTI"},
                {"input": "IN_LITERAL"},
            ],
            initial_state={"ST_X": 3, "ST_MODE": "ready"},
            final_state={"ST_X": 5},
            events_include=[
                "EVT_EQ",
                "EVT_IN",
                "EVT_GTE",
                "EVT_LTE",
                "EVT_MULTI",
                "EVT_LITERAL",
            ],
            events_exclude=["EVT_NE", "EVT_GT"],
        )
        js, py, _ = self._run_both(impl, at_three)
        self.assertIs(js["passed"], True, js)
        self.assertIs(py["passed"], True, py)
        self.assertIn("EVT_LITERAL", js["emitted_events"])
        self._assert_agrees(js, py)

        at_five = _scenario(
            [{"input": "IN_EQ"}, {"input": "IN_NE"}, {"input": "IN_IN"}, {"input": "IN_GT"}, {"input": "IN_MULTI"}],
            initial_state={"ST_X": 5, "ST_MODE": "idle"},
            final_state={"ST_X": 5},
            events_include=["EVT_NE", "EVT_IN", "EVT_GT"],
            events_exclude=["EVT_EQ", "EVT_MULTI"],
        )
        js, py, _ = self._run_both(impl, at_five)
        self.assertIs(js["passed"], True, js)
        self.assertIs(py["passed"], True, py)
        self._assert_agrees(js, py)

        literal_miss = _scenario(
            [{"input": "IN_ALWAYS"}, {"input": "IN_LITERAL"}],
            initial_state={"ST_X": 3, "ST_MODE": "idle"},
            final_state={"ST_X": 3},
            events_include=["EVT_ALWAYS"],
            events_exclude=["EVT_LITERAL"],
        )
        js, py, _ = self._run_both(impl, literal_miss)
        self.assertIs(js["passed"], True, js)
        self.assertIs(py["passed"], True, py)
        self._assert_agrees(js, py)

    def test_set_state_delta_with_clamp_and_literal(self) -> None:
        impl = _impl(
            [
                {
                    "on_input": "IN_UP",
                    "set_state": {"ST_X": "+2"},
                    "clamp": {"ST_X": [0, 5]},
                    "emit_events": ["EVT_UP"],
                },
                {
                    "on_input": "IN_DOWN",
                    "set_state": {"ST_X": "-1"},
                    "clamp": {"ST_X": [0, 5]},
                    "emit_events": ["EVT_DOWN"],
                },
                {
                    "on_input": "IN_RESET",
                    "set_state": {"ST_X": 0, "ST_MODE": "done"},
                    "emit_events": ["EVT_RESET"],
                },
            ],
            inputs=["IN_UP", "IN_DOWN", "IN_RESET"],
            states=["ST_X", "ST_MODE"],
            events=["EVT_UP", "EVT_DOWN", "EVT_RESET"],
        )
        scenario = _scenario(
            [{"input": "IN_UP"}, {"input": "IN_UP"}, {"input": "IN_DOWN"}, {"input": "IN_RESET"}],
            initial_state={"ST_X": 4, "ST_MODE": "running"},
            final_state={"ST_X": 0, "ST_MODE": "done"},
            events_include=["EVT_UP", "EVT_DOWN", "EVT_RESET"],
        )
        js, py, _ = self._run_both(impl, scenario)
        self.assertIs(js["passed"], True, js)
        self.assertIs(py["passed"], True, py)
        self.assertEqual(js["final_state"], {"ST_X": 0, "ST_MODE": "done"})
        self._assert_agrees(js, py)

    def test_unknown_when_state_operator_is_diagnosed_and_not_matched(self) -> None:
        impl = _impl(
            [
                {
                    "on_input": "IN_A",
                    "when_state": {"ST_X": {"between": [1, 5]}},
                    "emit_events": ["EVT_BAD"],
                },
                {"on_input": "IN_B", "emit_events": ["EVT_ALWAYS"]},
            ],
            inputs=["IN_A", "IN_B"],
            states=["ST_X"],
            events=["EVT_BAD", "EVT_ALWAYS"],
        )
        scenario = _scenario(
            [{"input": "IN_B"}, {"input": "IN_A"}],
            initial_state={"ST_X": 3},
            final_state={"ST_X": 3},
            events_include=["EVT_ALWAYS"],
            events_exclude=["EVT_BAD"],
        )
        js, py, evidence = self._run_both(impl, scenario)
        self.assertIs(js["passed"], True, js)
        self.assertIs(py["passed"], True, py)
        self._assert_agrees(js, py)
        diagnostics = js.get("rule_diagnostics") or []
        self.assertTrue(any("between" in msg and "未知操作符" in msg for msg in diagnostics), diagnostics)
        reasons = {entry.get("reason") for entry in evidence.get("impl_diagnostics", [])}
        self.assertIn("unknown_when_state_operator", reasons)


class TestTransitionsContractWording(unittest.TestCase):
    def test_output_contract_documents_mode_when_state_and_set_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rt = StandaloneExecutionRuntime(
                {"state_root": str(Path(tmp) / "l3_state")},
                base_dir=ROOT,
                force_mock=True,
            )
            session = rt.load_handoff(FIXTURE, engine_plugin_id="html5-web", selection_source="test")
        rule = build_output_contract(session.tasks["SYS-001"], "html5-web")["transitions_rule"]
        self.assertIn("mode", rule)
        self.assertIn("action 不带 mode 时规则照常适用", rule)
        self.assertIn("eq,ne,lt,lte,gt,gte,in", rule)
        self.assertIn("'+N'/'-N'", rule)
        # 保留原有字段说明
        self.assertIn("on_input?", rule)
        self.assertIn("when_state?", rule)
        self.assertIn("set_state?", rule)
        self.assertIn("emit_events?", rule)


class TestL1FailureFeedback(unittest.TestCase):
    def test_check_failure_reason_prefers_failed_checks_and_falls_back_to_detail(self) -> None:
        check = {
            "check_id": "SYS.L1.v1",
            "result": "FAIL",
            "detail": "共享编排 L1 确定性检查",
            "evidence": {"failed_checks": [FAILED_CHECK_TEXT, "第二条失败原因"]},
        }
        reason = _check_failure_reason(check)
        self.assertIn("期望触发事件 EVT_CASE_OPENED 未触发", reason)
        self.assertIn("第二条失败原因", reason)

        fallback = {
            "check_id": "SYS.L1.v1",
            "result": "FAIL",
            "detail": "具体检查失败说明",
            "evidence": {"failed_checks": []},
        }
        self.assertEqual(_check_failure_reason(fallback), "具体检查失败说明")

        long_check = {
            "check_id": "SYS.L1.v1",
            "result": "FAIL",
            "detail": "x" * (L1_FAILURE_FEEDBACK_MAX_CHARS + 100),
            "evidence": {"failed_checks": ["y" * (L1_FAILURE_FEEDBACK_MAX_CHARS + 100)]},
        }
        truncated = _check_failure_reason(long_check)
        self.assertEqual(len(truncated), L1_FAILURE_FEEDBACK_MAX_CHARS)
        self.assertTrue(truncated.endswith("…"))

    def _runtime(self, root: Path) -> StandaloneExecutionRuntime:
        return StandaloneExecutionRuntime(
            {"state_root": str(root / "l3_state")}, base_dir=ROOT, force_mock=False
        )

    def _sys_item(self, session) -> dict:
        task = session.tasks["SYS-001"]
        return {
            "task_id": "SYS-001",
            "source_task_id": "SYS-001",
            "req_id": "SYS-001",
            "title": task.title,
            "discipline": "system",
            "rigidity": "AUTO",
            "versions": [],
            "feedback": [],
            "write_scope": list(task.writable_paths),
            "depends_on": [],
            "acceptance_criteria": [{"ac_id": "SYS-001-AC1", "text": "物证档案只读"}],
            "god_reject_count": 0,
            "machine_gap_count": 0,
            "autorun_retry_count": 0,
        }

    def test_item_feedback_on_submit_failure_contains_failed_checks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rt = self._runtime(Path(tmp))
            session = rt.load_handoff(FIXTURE, engine_plugin_id="html5-web", selection_source="test")
            bundle = rt._bundles[PROJECT]
            item = self._sys_item(session)
            item.update(
                state="EXECUTING",
                state_revision=0,
                generation=1,
                claim={"generation": 1, "token": "tok", "expires_at": 9_999_999_999.0},
            )
            group = {
                "group_id": "TG-GDD-M01-PILOT",
                "manifest": {"authorization_id": "auth-1", "revision_seq": 1},
                "items": {"SYS-001": item},
                "delivery": None,
                "pending_review": None,
                "state_revision": 1,
            }
            input_sha = artifact_input(group, item)
            artifact = {
                "artifact_id": "SYS-001",
                "version": 1,
                "sha256": "abc",
                "files": [],
                "bindings": [],
                "checks": [
                    {
                        "check_id": "SYS.L1.v1",
                        "result": "FAIL",
                        "detail": "共享编排 L1 确定性检查",
                        "evidence": {
                            "passed": False,
                            "failed_checks": [FAILED_CHECK_TEXT],
                            "manual_required": [],
                        },
                    }
                ],
                "producer": "api",
                "worker_mode": "api",
                "input_sha256": input_sha,
            }
            body = {
                "task_id": "SYS-001",
                "expected_revision": 0,
                "generation": 1,
                "claim_token": "tok",
            }
            with patch.object(rt.service, "_emit", return_value="evt"):
                rt.service._item_action(
                    None,
                    (session.project_id, session.spec_version),
                    {},
                    group,
                    session,
                    bundle,
                    "submit",
                    body,
                    checked_ai={"input_sha256": input_sha, "artifact": artifact},
                )
            feedback_text = "；".join(_feedback_list(item.get("feedback")))
            self.assertIn("期望触发事件 EVT_CASE_OPENED 未触发", feedback_text)
            self.assertNotEqual(feedback_text, "共享编排 L1 确定性检查")

    def test_produce_previous_feedback_uses_failed_checks(self) -> None:
        class _Calls:
            def __init__(self):
                self.contexts = []
                self.last_model_used = "fake-model"
                self.last_used_fallback = False

            def call(self, spec, instructions, context):
                self.contexts.append(context)
                payload = {
                    "req_id": "SYS-001",
                    "inputs": ["IN_SWITCH_NARRATOR"],
                    "states": ["ST_CASE_OPEN"],
                    "events": ["EVT_CASE_OPENED"],
                    "transitions": [
                        {
                            "on_input": "IN_SWITCH_NARRATOR",
                            "set_state": {"ST_CASE_OPEN": 1},
                            "emit_events": ["EVT_CASE_OPENED"],
                        }
                    ],
                }
                return {
                    "files": [
                        {
                            "path": "game/src/systems/sys-001/sys-001_system.json",
                            "content": json.dumps(payload, ensure_ascii=False),
                        }
                    ]
                }

            def note(self, value):
                return str(value)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rt = self._runtime(root)
            session = rt.load_handoff(FIXTURE, engine_plugin_id="html5-web", selection_source="test")
            bundle = rt._bundles[PROJECT]
            item = self._sys_item(session)
            item["versions"] = [
                {
                    "version": 1,
                    "checks": [
                        {
                            "check_id": "SYS.L1.v1",
                            "result": "FAIL",
                            "detail": "共享编排 L1 确定性检查",
                            "evidence": {
                                "passed": False,
                                "failed_checks": [FAILED_CHECK_TEXT],
                                "manual_required": [],
                            },
                        }
                    ],
                }
            ]
            calls = _Calls()
            agent = Producer(
                id="sys-producer",
                discipline="system",
                adapter="api",
                provider="magpie",
                model="fake-producer",
                api_base="http://127.0.0.1:3425/v1",
            )
            real = Level1Report(passed=True, failed_checks=[], manual_required=[], details={})
            with patch("execution_plane.service.run_level1_checks", return_value=real):
                with patch("execution_plane.service.stage_authoritative_replay_harness", return_value=None):
                    rt.service._produce(
                        session,
                        bundle,
                        {"items": {}},
                        item,
                        {"per_attempt_call_cap": 20},
                        agent=agent,
                        reviewer=None,
                        calls=calls,
                        review_lock=threading.Lock(),
                    )
            self.assertTrue(calls.contexts)
            prev_fb = calls.contexts[0].get("previous_feedback") or []
            joined = json.dumps(prev_fb, ensure_ascii=False)
            self.assertIn("期望触发事件 EVT_CASE_OPENED 未触发", joined)


if __name__ == "__main__":
    unittest.main()
