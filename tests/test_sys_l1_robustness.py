"""SYS-001 submit 在 L3 内部 L1 检查阶段抛 ``unhashable type: 'dict'`` 的回归测试。

对应 real-e2e 证据 346：
1. 强模型把 ``sys_*_system.json`` 的 ``inputs`` 写成对象数组时，mock 解释分支不得抛
   ``TypeError``：能取到 ID 就取，取不到就记 diagnostics；
2. 真实链路（live producer）调 ``run_level1_checks`` 必须显式传 ``is_mock_mode=False``，
   Mock 生产者仍走 mock 分支；
3. L1 检查器自身抛确定性异常时，包装成带 ``details.reason=l1_check_internal_error`` 的
   ``OrchestratorError`` 并允许重试；
4. SYS output_contract 明确要求 inputs/states/events 为契约原始 ID 的字符串数组；
5. 真实通道在工作区缺少权威回放器时会补齐模板（否则 SYS 真实回放永远「找不到脚本」）。
"""

from __future__ import annotations

import json
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from execution_plane import MockWorker, Model, Producer, StandaloneExecutionRuntime
from execution_plane.service import run_level1_checks_guarded
from se_contracts.context import (
    build_output_contract,
    contract_id_whitelist,
    find_contract_identifiers,
    pack_task_context,
)
from se_contracts.scenario_runner import (
    run_scenarios_replay_with_evidence,
)
from se_contracts.schemas import (
    Level1Report,
    OrchestratorError,
    ScenarioExpect,
    ScenarioSpec,
    ScenarioStep,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"
NODE = shutil.which("node.exe") or shutil.which("node") or ""


def _runtime(root: Path) -> StandaloneExecutionRuntime:
    return StandaloneExecutionRuntime(
        {"state_root": str(root / "l3_state")}, base_dir=ROOT, force_mock=False
    )


def _sys_item(session) -> dict:
    task = session.tasks["SYS-001"]
    return {
        "task_id": "SYS-001",
        "source_task_id": "SYS-001",
        "req_id": "SYS-001",
        "title": task.title,
        "discipline": "system",
        "rigidity": "AUTO",
        "versions": [],
        "feedback": "",
        "write_scope": list(task.writable_paths),
        "depends_on": [],
        "acceptance_criteria": [{"ac_id": "SYS-001-AC1", "text": "物证档案只读"}],
        "god_reject_count": 0,
        "machine_gap_count": 0,
        "autorun_retry_count": 0,
    }


def _make_producer() -> Producer:
    return Producer(
        id="sys-producer",
        discipline="system",
        adapter="api",
        provider="magpie",
        model="fake-producer",
        api_base="http://127.0.0.1:3425/v1",
    )


def _make_reviewer() -> Model:
    return Model(
        adapter="api",
        provider="magpie",
        model="fake-reviewer",
        api_base="http://127.0.0.1:3425/v1",
    )


class _SysCalls:
    """Canned producer that writes an object-array ``inputs`` (the strong-model shape)."""

    def __init__(self, inputs):
        self.inputs = inputs
        self.last_model_used = "fake-model"
        self.last_used_fallback = False

    def call(self, spec, instructions, context):
        if "独立核对" in instructions:
            return {"passed": True, "reason": "已核对系统实现。"}
        payload = {
            "req_id": "SYS-001",
            "title": "物证碎片与旁证锚点",
            "states": [{"id": "ST_CASE_OPEN"}],
            "events": [{"id": "EVT_CASE_OPENED"}],
            "inputs": self.inputs,
            "transitions": [],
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


def _scenario(req_id: str = "SYS-900") -> ScenarioSpec:
    return ScenarioSpec(
        scenario_id=f"{req_id}-S01",
        req_id=req_id,
        covers=[f"{req_id}-AC1"],
        initial_state={"ST_X": 0},
        steps=[ScenarioStep(frame=1, actions=[{"input": "IN_A"}])],
        expect=ScenarioExpect(final_state={"ST_X": 1}, events_include=["EVT_X"]),
    )


def _write_system(work: Path, impl: dict, *, under_game: bool = True) -> Path:
    base = work / "game" if under_game else work
    sys_dir = base / "src" / "systems" / "sys-900"
    sys_dir.mkdir(parents=True, exist_ok=True)
    path = sys_dir / "sys-900_system.json"
    path.write_text(json.dumps(impl, ensure_ascii=False), encoding="utf-8")
    return path


class TestReplayEvidence(unittest.TestCase):
    def test_independent_replays_have_identical_command_logs(self):
        from se_contracts.scenario_runner import _run_via_external_harness

        scenario = _scenario()
        output = json.dumps(dict(passed=True, scenario_id=scenario.scenario_id, covers=scenario.covers))
        with tempfile.TemporaryDirectory() as tmp, patch("se_contracts.scenario_runner.subprocess.run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = output
            run.return_value.stderr = ""
            results = [_run_via_external_harness([scenario], Path(tmp), "replay {scenario_file}")
                       for _ in range(2)]
        self.assertTrue(results[0][0])
        self.assertNotEqual(run.call_args_list[0], run.call_args_list[1])
        self.assertEqual(results[0], results[1])
        self.assertIn("scenario-0.json", results[0][-1])


class TestObjectArrayInputsTolerance(unittest.TestCase):
    """缺陷 3/4：inputs 为对象数组时不得抛 TypeError。"""

    def test_object_array_inputs_extracts_ids_without_typeerror(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            _write_system(
                work,
                {
                    "req_id": "SYS-900",
                    "inputs": [{"id": "IN_A"}, {"name": "IN_B"}, {"weird": 1}, 42, ["x"]],
                    "states": [{"id": "ST_X"}],
                    "events": [{"id": "EVT_X"}],
                    "transitions": [
                        {"on_input": "IN_A", "set_state": {"ST_X": 1}, "emit_events": [{"id": "EVT_X"}]}
                    ],
                },
            )
            ok, errors, evidence = run_scenarios_replay_with_evidence(
                [_scenario()], work, "SYS-900", is_mock_mode=True
            )
            self.assertIs(ok, True, errors)
            self.assertEqual(evidence.get("run_mode"), "MOCK")
            self.assertEqual(evidence.get("declared_inputs"), ["IN_A", "IN_B"])
            self.assertEqual(evidence.get("declared_events"), ["EVT_X"])
            diagnostics = evidence.get("impl_diagnostics") or []
            reasons = {entry.get("reason") for entry in diagnostics}
            self.assertIn("contract_id_object_without_id", reasons)
            self.assertIn("contract_id_unsupported_type", reasons)

    def test_unresolvable_inputs_are_ignored_and_diagnosed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            _write_system(
                work,
                {
                    "req_id": "SYS-900",
                    "inputs": [{"value": "IN_A"}],
                    "transitions": [
                        {"on_input": "IN_A", "set_state": {"ST_X": 1}, "emit_events": ["EVT_X"]}
                    ],
                },
            )
            # 声明为空 → 输入未声明检查不再触发，但仍必须完成回放而不是抛异常。
            ok, errors, evidence = run_scenarios_replay_with_evidence(
                [_scenario()], work, "SYS-900", is_mock_mode=True
            )
            self.assertEqual(evidence.get("declared_inputs"), [])
            self.assertEqual(evidence.get("run_mode"), "MOCK")
            self.assertTrue(any(d.get("field") == "inputs" for d in evidence["impl_diagnostics"]))
            # 无法识别的元素被忽略（不抛异常）；未声明任何 inputs 时沿用既有「不拦截输入」口径，
            # 断言仍按 transitions 真实计算，因此这里必须是确定性的通过而非崩溃。
            self.assertIs(ok, True, errors)
            self.assertEqual(errors, [])

    def test_malformed_transitions_do_not_crash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            _write_system(
                work,
                {
                    "req_id": "SYS-900",
                    "inputs": ["IN_A"],
                    "transitions": [
                        "not-a-rule",
                        {"on_input": "IN_A", "when_state": "bad", "set_state": {"ST_X": "+x"}},
                    ],
                },
            )
            ok, errors, evidence = run_scenarios_replay_with_evidence(
                [_scenario()], work, "SYS-900", is_mock_mode=True
            )
            self.assertEqual(evidence.get("run_mode"), "MOCK")
            self.assertIs(ok, False)
            self.assertTrue(errors)

    def test_invalid_json_system_file_is_reported_not_raised(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            path = _write_system(work, {})
            path.write_text("{not json", encoding="utf-8")
            ok, errors, evidence = run_scenarios_replay_with_evidence(
                [_scenario()], work, "SYS-900", is_mock_mode=True
            )
            self.assertIs(ok, False)
            self.assertTrue(any("不是合法 JSON" in err for err in errors), errors)
            self.assertEqual(evidence.get("run_mode"), "MOCK")


class TestRealModeHarnessSelection(unittest.TestCase):
    """缺陷 1/2：live 生产者必须按真实口径做 L1，mock 生产者仍走 mock 分支。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sys_l1_mode_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.rt = _runtime(self.root)
        self.session = self.rt.load_handoff(FIXTURE, engine_plugin_id="html5-web", selection_source="test")
        self.bundle = self.rt._bundles[PROJECT]

    def _produce(self, *, agent=None, reviewer=None, calls=None, inputs=None):
        captured = {}
        real = Level1Report(passed=True, failed_checks=[], manual_required=[], details={})

        def _fake_l1(*args, **kwargs):
            captured["args"] = args
            captured["kwargs"] = kwargs
            return real

        with patch("execution_plane.service.run_level1_checks", side_effect=_fake_l1):
            artifact = self.rt.service._produce(
                self.session,
                self.bundle,
                {"items": {}},
                _sys_item(self.session),
                {"per_attempt_call_cap": 20},
                agent=agent,
                reviewer=reviewer,
                calls=calls,
                review_lock=threading.Lock(),
            )
        return artifact, captured

    def test_live_producer_passes_real_mode_flag(self) -> None:
        calls = _SysCalls([{"id": "IN_SWITCH_NARRATOR"}])
        artifact, captured = self._produce(
            agent=_make_producer(), reviewer=_make_reviewer(), calls=calls
        )
        self.assertIs(captured["kwargs"].get("is_mock_mode"), False)
        self.assertEqual(artifact.get("verification_mode"), "real")
        checks = {check["check_id"]: check for check in artifact["checks"]}
        self.assertEqual(checks["SYS.L1.v1"]["result"], "PASS")

    def test_mock_producer_still_uses_mock_branch(self) -> None:
        artifact, captured = self._produce()
        self.assertIs(captured["kwargs"].get("is_mock_mode"), True)
        self.assertEqual(artifact.get("verification_mode"), "mock")

    def test_live_sys_production_stages_replay_harness_in_sandbox(self) -> None:
        """SYS 写域不含 game/tools/：live 生产必须先补齐权威回放器，否则真实回放必然失败。"""
        staged: list[str] = []

        def _fake_stage(workdir, replay_cmd):
            staged.append(str(replay_cmd))
            return "game/tools/scenario_replay.mjs"

        with patch(
            "execution_plane.service.stage_authoritative_replay_harness", side_effect=_fake_stage
        ):
            self._produce(
                agent=_make_producer(),
                reviewer=_make_reviewer(),
                calls=_SysCalls([{"id": "IN_SWITCH_NARRATOR"}]),
            )
        self.assertEqual(len(staged), 1)
        self.assertIn("scenario_replay", staged[0])

    def test_mock_sys_production_does_not_stage_harness(self) -> None:
        with patch("execution_plane.service.stage_authoritative_replay_harness") as stage:
            self._produce()
        stage.assert_not_called()

    def test_l1_internal_error_is_wrapped_as_retryable_orchestrator_error(self) -> None:
        with self.assertRaises(OrchestratorError) as raised:
            run_level1_checks_guarded(
                self.session,
                self.bundle,
                self.session.tasks["SYS-001"],
                None,
                self.root,
                [],
                is_mock_mode=False,
            )
        err = raised.exception
        self.assertEqual(err.code, "ERR_EXEC_L1_INTERNAL")
        self.assertEqual(err.details.get("reason"), "l1_check_internal_error")
        self.assertIs(err.details.get("retryable"), True)
        self.assertEqual(err.details.get("task_id"), "SYS-001")

    def test_l1_typeerror_from_checker_is_wrapped(self) -> None:
        def _boom(*args, **kwargs):
            raise TypeError("unhashable type: 'dict'")

        with patch("execution_plane.service.run_level1_checks", side_effect=_boom):
            with self.assertRaises(OrchestratorError) as raised:
                run_level1_checks_guarded(
                    self.session,
                    self.bundle,
                    self.session.tasks["SYS-001"],
                    None,
                    self.root,
                    [],
                    is_mock_mode=False,
                )
        err = raised.exception
        self.assertEqual(err.code, "ERR_EXEC_L1_INTERNAL")
        self.assertEqual(err.details.get("reason"), "l1_check_internal_error")
        self.assertEqual(err.details.get("error_type"), "TypeError")
        self.assertIn("unhashable", err.details.get("error_message", ""))
        self.assertIn("TypeError", err.message)

    def test_orchestrator_error_from_checker_is_not_double_wrapped(self) -> None:
        def _boom(*args, **kwargs):
            raise OrchestratorError("ERR_SCENARIO_INVALID", "场景非法", {"reason": "scenario"})

        with patch("execution_plane.service.run_level1_checks", side_effect=_boom):
            with self.assertRaises(OrchestratorError) as raised:
                run_level1_checks_guarded(
                    self.session,
                    self.bundle,
                    self.session.tasks["SYS-001"],
                    None,
                    self.root,
                    [],
                    is_mock_mode=True,
                )
        self.assertEqual(raised.exception.code, "ERR_SCENARIO_INVALID")


class TestSysOutputContract(unittest.TestCase):
    """缺陷 5：SYS 输出契约必须声明字符串数组要求。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sys_contract_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.rt = _runtime(self.root)
        self.session = self.rt.load_handoff(FIXTURE, engine_plugin_id="html5-web", selection_source="test")
        self.bundle = self.rt._bundles[PROJECT]

    def test_sys_output_contract_requires_string_id_arrays(self) -> None:
        task = self.session.tasks["SYS-001"]
        whitelist = contract_id_whitelist(self.session.state_events)
        contract = build_output_contract(task, "html5-web", allowed_contract_ids=whitelist)
        rule = contract.get("contract_id_array_rule") or ""
        self.assertIn("字符串数组", rule)
        self.assertIn(whitelist["inputs"][0], rule)
        self.assertNotIn("IN_SWITCH_NARRATOR", rule)
        found = set(find_contract_identifiers(rule))
        self.assertTrue(found)
        self.assertLessEqual(found, {x for ids in whitelist.values() for x in ids})
        self.assertIn("严禁写成对象数组", rule)
        # 契约仍然保留既有字段，避免破坏下游消费方
        self.assertIn("transitions_rule", contract)
        self.assertIn("scenario_vocabulary", contract)
        self.assertIn("symbol_rule", contract)

    def test_packed_context_carries_the_rule_to_the_producer(self) -> None:
        task = self.session.tasks["SYS-001"]
        ctx = pack_task_context(self.session, self.bundle, task)
        rule = (ctx.get("output_contract") or {}).get("contract_id_array_rule") or ""
        self.assertIn("字符串数组", rule)
        allowed = (ctx.get("output_contract") or {}).get("allowed_contract_ids") or {}
        self.assertTrue(allowed.get("inputs"))
        self.assertIn(allowed["inputs"][0], rule)
        self.assertNotIn("IN_SWITCH_NARRATOR", rule)

    def test_non_sys_contracts_are_unaffected(self) -> None:
        tech = build_output_contract(self.session.tasks["TECH-001"], "html5-web")
        self.assertNotIn("contract_id_array_rule", tech)


class TestRealModeHarnessStaging(unittest.TestCase):
    """真实通道：工作区缺权威回放器时补齐模板，避免永远「找不到脚本」。"""

    @unittest.skipUnless(NODE, "需要 Node.js 执行权威场景回放模板")
    def test_missing_harness_is_staged_and_replay_runs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            (work / "game").mkdir()
            (work / "game" / "package.json").write_text(
                json.dumps({"name": "demo", "type": "module"}), encoding="utf-8"
            )
            _write_system(
                work,
                {
                    "req_id": "SYS-900",
                    "inputs": ["IN_A"],
                    "states": ["ST_X"],
                    "events": ["EVT_X"],
                    "transitions": [
                        {"on_input": "IN_A", "set_state": {"ST_X": 1}, "emit_events": ["EVT_X"]}
                    ],
                },
            )
            ok, errors, evidence = run_scenarios_replay_with_evidence(
                [_scenario()],
                work,
                "SYS-900",
                replay_cmd="node tools/scenario_replay.mjs {scenario_file}",
                is_mock_mode=False,
                stage_harness=True,
            )
            self.assertEqual(evidence.get("run_mode"), "REAL", evidence)
            self.assertEqual(evidence.get("staged_harness"), "game/tools/scenario_replay.mjs")
            self.assertTrue((work / "game" / "tools" / "scenario_replay.mjs").is_file())
            self.assertIs(ok, True, errors)

    @unittest.skipUnless(NODE, "需要 Node.js 执行权威场景回放模板")
    def test_existing_project_harness_is_not_overwritten(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            (work / "game").mkdir()
            (work / "game" / "package.json").write_text(
                json.dumps({"name": "demo", "type": "module"}), encoding="utf-8"
            )
            tools = work / "game" / "tools"
            tools.mkdir(parents=True)
            (tools / "scenario_replay.mjs").write_text("// PROJECT OWN HARNESS\n", encoding="utf-8")
            _write_system(work, {"req_id": "SYS-900", "inputs": ["IN_A"]})
            ok, errors, evidence = run_scenarios_replay_with_evidence(
                [_scenario()],
                work,
                "SYS-900",
                replay_cmd="node tools/scenario_replay.mjs {scenario_file}",
                is_mock_mode=False,
                stage_harness=True,
            )
            self.assertNotIn("staged_harness", evidence)
            self.assertEqual(
                (tools / "scenario_replay.mjs").read_text(encoding="utf-8"),
                "// PROJECT OWN HARNESS\n",
            )
            self.assertIs(ok, False, errors)

    def test_default_call_never_writes_into_the_workdir(self) -> None:
        """E8/L2 的候选树只读：默认不补齐，也不产生任何新文件。"""
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            (work / "game").mkdir()
            (work / "game" / "package.json").write_text(
                json.dumps({"name": "demo", "type": "module"}), encoding="utf-8"
            )
            _write_system(
                work,
                {
                    "req_id": "SYS-900",
                    "inputs": ["IN_A"],
                    "transitions": [
                        {"on_input": "IN_A", "set_state": {"ST_X": 1}, "emit_events": ["EVT_X"]}
                    ],
                },
            )
            before = sorted(p.relative_to(work).as_posix() for p in work.rglob("*") if p.is_file())
            ok, errors, evidence = run_scenarios_replay_with_evidence(
                [_scenario()],
                work,
                "SYS-900",
                replay_cmd="node tools/scenario_replay.mjs {scenario_file}",
                is_mock_mode=False,
            )
            after = sorted(p.relative_to(work).as_posix() for p in work.rglob("*") if p.is_file())
            self.assertEqual(before, after)
            self.assertNotIn("staged_harness", evidence)
            self.assertIs(ok, False, errors)


class TestMockWorkerSysStillPassesMockReplay(unittest.TestCase):
    """Mock 生产者产出的 sys_*_system.json 仍能在 mock 通道通过（无回归）。"""

    def test_mock_worker_sys_json_passes_mock_replay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rt = _runtime(root)
            session = rt.load_handoff(FIXTURE, engine_plugin_id="html5-web", selection_source="test")
            bundle = rt._bundles[PROJECT]
            task = session.tasks["SYS-001"]
            ctx = pack_task_context(session, bundle, task)
            ctx["attempt"] = 1
            ctx["injected_faults"] = []
            workdir = root / "sys-mock"
            result = MockWorker(task.role).run(ctx, workdir, 30)
            self.assertTrue(result.ok and result.manifest is not None, result.error_message)
            impl = json.loads(
                (workdir / "game/src/systems/sys-001/sys-001_system.json").read_text(encoding="utf-8")
            )
            self.assertTrue(all(isinstance(item, str) for item in impl["inputs"]))
            self.assertTrue(all(isinstance(item, str) for item in impl["states"]))
            self.assertTrue(all(isinstance(item, str) for item in impl["events"]))


class TestSysInputIdsNaturalLanguageFallback(unittest.TestCase):
    """Phase 2B B2：requirement.inputs 含自然语言时回退读取 state_event_contract.inputs。"""

    def test_natural_language_inputs_fallback_to_contract_and_prompt(self) -> None:
        from execution_plane.service import _sys_input_ids, _sys_input_prompt

        ctx_nl = {
            "requirement": {
                "inputs": [
                    "IN_PRESS_BUTTON",
                    "IN_CONFIRM_RESTART",
                    "对外验收开门调用 se_drive(action)，action=finish 时等价于按下按钮",
                ]
            },
            "state_event_contract": {
                "inputs": [
                    {"id": "IN_PRESS_BUTTON", "req_id": "SYS-001"},
                    {"id": "IN_CONFIRM_RESTART", "req_id": "SYS-001"},
                    {"id": "IN_SE_DRIVE_ACTION", "req_id": "SYS-001"},
                    {"id": "IN_PRESS_BUTTON", "req_id": "SYS-001"},
                ]
            },
        }
        self.assertEqual(
            _sys_input_ids(ctx_nl),
            ["IN_PRESS_BUTTON", "IN_CONFIRM_RESTART", "IN_SE_DRIVE_ACTION"],
        )
        prompt = _sys_input_prompt(ctx_nl)
        self.assertIn("IN_SE_DRIVE_ACTION", prompt)
        self.assertIn("IN_PRESS_BUTTON", prompt)

        # 兼容纯字符串条目
        ctx_str_fallback = {
            "requirement": {"inputs": ["自然语言动作"]},
            "state_event_contract": {"inputs": ["IN_ACTION_A", "IN_ACTION_B", "IN_ACTION_A"]},
        }
        self.assertEqual(_sys_input_ids(ctx_str_fallback), ["IN_ACTION_A", "IN_ACTION_B"])

        # 两处均无合法 ID 时返回 None
        self.assertIsNone(
            _sys_input_ids({"requirement": {"inputs": ["自然语言动作"]}, "state_event_contract": {"inputs": []}})
        )


if __name__ == "__main__":
    unittest.main()
