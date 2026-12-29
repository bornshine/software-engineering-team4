"""Cross-engine scenario replay semantics consistency (Python / HTML mjs / Godot).

Five boundaries pinned by fixtures/replay_semantics/fixtures.json:
mode default, input id normalization, save/load, frame_policy, tautology/empty transitions.

Godot runtime execution is skipped when no Godot CLI is installed on this machine;
the Godot template is still checked statically and the same fixtures are ready to run.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from se_contracts.scenario_runner import run_scenarios_replay_with_evidence
from se_contracts.schemas import ScenarioSpec

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "fixtures" / "replay_semantics" / "fixtures.json"
MJS_TEMPLATE = ROOT / "se_contracts" / "templates" / "scenario_replay.mjs"
BOUNDARIES = {
    "mode_default",
    "input_id_normalization",
    "save_load",
    "frame_policy",
    "tautology_empty_transitions",
    "staged_eval",
    "negative_events_exclude",
}


def _load_cases():
    return json.loads(FIXTURES.read_text(encoding="utf-8"))["cases"]


def _normalize(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, dict):
        return {key: _normalize(value[key]) for key in sorted(value)}
    if isinstance(value, list):
        return [_normalize(item) for item in value]
    return value


def _shape(result):
    return {
        "passed": bool(result["passed"]),
        "final_state": _normalize(result.get("final_state") or {}),
        "emitted_events": sorted(str(ev) for ev in (result.get("emitted_events") or [])),
    }


def _run_python(case):
    with tempfile.TemporaryDirectory(prefix="replay_py_") as tmp:
        workdir = Path(tmp)
        impl_path = workdir / "game" / "src" / "systems" / "sys-001" / "sys-001_system.json"
        impl_path.parent.mkdir(parents=True, exist_ok=True)
        impl_path.write_text(json.dumps(case["impl"], ensure_ascii=False), encoding="utf-8")
        spec = ScenarioSpec.model_validate(case["scenario"])
        _ok, _errors, evidence = run_scenarios_replay_with_evidence(
            [spec], workdir, "SYS-001", replay_cmd=None, is_mock_mode=True)
        per_result = evidence["per_scenario_results"][0]
        return {
            "passed": per_result["passed"],
            "final_state": per_result["final_state"],
            "emitted_events": per_result["emitted_events"],
        }


def _run_mjs(case):
    with tempfile.TemporaryDirectory(prefix="replay_mjs_") as tmp:
        root = Path(tmp)
        impl_path = root / "impl.json"
        scenario_path = root / "scenario.json"
        runner_path = root / "runner.mjs"
        impl_path.write_text(json.dumps(case["impl"], ensure_ascii=False), encoding="utf-8")
        scenario_path.write_text(json.dumps(case["scenario"], ensure_ascii=False), encoding="utf-8")
        template_uri = MJS_TEMPLATE.as_uri()
        runner_path.write_text(
            "import fs from 'node:fs';\n"
            f"const mod = await import({json.dumps(template_uri)});\n"
            "const impl = JSON.parse(fs.readFileSync(process.argv[2], 'utf-8'));\n"
            "const scenario = JSON.parse(fs.readFileSync(process.argv[3], 'utf-8'));\n"
            "const result = mod.evaluateScenario(scenario, impl);\n"
            "process.stdout.write(JSON.stringify(result));\n",
            encoding="utf-8",
        )
        proc = subprocess.run(
            ["node", str(runner_path), str(impl_path), str(scenario_path)],
            capture_output=True, text=True, encoding="utf-8", timeout=30,
        )
        if proc.returncode != 0:
            raise AssertionError(f"mjs runner failed: {proc.stderr or proc.stdout}")
        return json.loads(proc.stdout.strip().splitlines()[-1])


def _find_godot():
    for candidate in (os.environ.get("GODOT_BIN"), "godot", "godot4", "godot.exe", "Godot_v4.7.2-stable_win64_console.exe"):
        if not candidate:
            continue
        found = shutil.which(candidate)
        if found:
            return found
        if Path(candidate).is_file():
            return candidate
    return None


def _load_replay_template():
    import importlib

    module = importlib.import_module("plugins.engines.godot4-2d.plugin")
    return module.REPLAY_TEMPLATE


def _load_rule_runtime_template():
    import importlib

    module = importlib.import_module("plugins.engines.godot4-2d.plugin")
    return module.RULE_RUNTIME_TEMPLATE


def _run_godot_case(case, executable):
    with tempfile.TemporaryDirectory(prefix="replay_godot_") as tmp:
        root = Path(tmp)
        impl_path = root / "src" / "systems" / "sys-001" / "sys-001_system.json"
        impl_path.parent.mkdir(parents=True, exist_ok=True)
        impl_path.write_text(json.dumps(case["impl"], ensure_ascii=False), encoding="utf-8")
        scenario_path = root / "scenario.json"
        scenario_path.write_text(json.dumps(case["scenario"], ensure_ascii=False), encoding="utf-8")
        harness = root / "replay.gd"
        harness.write_text(_load_replay_template(), encoding="utf-8")
        runtime_path = root / "tools" / "rule_runtime.gd"
        runtime_path.parent.mkdir(parents=True, exist_ok=True)
        runtime_path.write_text(_load_rule_runtime_template(), encoding="utf-8")
        env = dict(os.environ)
        env["XDG_DATA_HOME"] = str(root / "xdg-data")
        env["XDG_CONFIG_HOME"] = str(root / "xdg-config")
        proc = subprocess.run(
            [executable, "--headless", "--no-header", "--path", str(root),
             "--script", "res://replay.gd", "--", str(scenario_path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=90, env=env,
        )
        payload = None
        for line in proc.stdout.splitlines():
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                try:
                    payload = json.loads(line)
                except ValueError:
                    continue
        if payload is None:
            raise AssertionError(
                f"Godot replay returned no JSON (exit={proc.returncode}): "
                f"{(proc.stderr or proc.stdout)[-400:]}")
        return payload


class TestReplaySemanticsFixtures(unittest.TestCase):
    def test_fractional_steps_and_strict_types(self):
        case = _load_cases()[0]
        scenario = case["scenario"]
        godot = _find_godot()
        for delta, count, expected, passed in [
            ("+0.1", 3, 0.3, True), ("+0.1", 3, 0.4, False),
            ("+1", 1, True, False), ("+1", 1, "1", False),
        ]:
            case["impl"]["transitions"][0]["set_state"]["value"] = delta
            scenario["steps"] = [{"frame": i + 1, "actions": [{"input": "IN_HIT"}]} for i in range(count)]
            scenario["expect"]["final_state"]["value"] = expected
            with self.subTest(expected=repr(expected)):
                self.assertEqual(_run_python(case)["passed"], passed)
                self.assertEqual(_run_mjs(case)["passed"], passed)
                if godot:
                    self.assertEqual(_run_godot_case(case, godot)["passed"], passed)

    def test_fixture_covers_five_boundaries_with_before_after_contrast(self) -> None:
        cases = _load_cases()
        covered = {case["boundary"] for case in cases}
        self.assertTrue(BOUNDARIES <= covered, covered)
        for boundary in BOUNDARIES:
            contrast = [
                case for case in cases
                if case["boundary"] == boundary
                and case["before_alignment"]["passed"] != case["expected"]["passed"]
            ]
            self.assertTrue(contrast, f"缺少对齐前后对照用例: {boundary}")

    def test_python_and_mjs_engines_match_fixture_expected_and_each_other(self) -> None:
        for case in _load_cases():
            with self.subTest(case=case["id"]):
                expected = _shape(case["expected"])
                py = _shape(_run_python(case))
                mjs = _shape(_run_mjs(case))
                self.assertEqual(py, expected, f"python mismatch {case['id']}")
                self.assertEqual(mjs, expected, f"mjs mismatch {case['id']}")
                self.assertEqual(py, mjs, f"engine divergence {case['id']}")

    def test_godot_template_contains_all_five_boundary_rules(self) -> None:
        template = _load_replay_template()
        runtime = _load_rule_runtime_template()
        self.assertIn("rule_runtime.gd", template)
        combined = template + "\n" + runtime
        for marker in (
            "_scenario_tautology_reason",
            "saved_states",
            "break_priority_event",
            "suppressed_on_break",
            "缺少可执行 transitions",
            "rule_mode",
            "act_mode",
            "_canon_input",
        ):
            self.assertIn(marker, combined)
        # T2：Godot 共享运行时同样支持 eval_mode=staged 两阶段求值。
        for marker in ("eval_mode", "staged", "phase", "post"):
            self.assertIn(marker, combined)

    def test_godot_engine_matches_fixtures_when_cli_available(self) -> None:
        executable = _find_godot()
        if not executable:
            self.skipTest("本机无 Godot CLI：Godot 回放运行一致性跳过（fixture 与测试代码已落地）")
        for case in _load_cases():
            with self.subTest(case=case["id"]):
                expected = _shape(case["expected"])
                godot = _shape(_run_godot_case(case, executable))
                self.assertEqual(godot, expected, f"godot mismatch {case['id']}")

    def test_cross_type_bool_and_number_mismatch_returns_failed(self) -> None:
        case = {
            "impl": {
                "req_id": "SYS-001",
                "inputs": ["IN_X"],
                "states": ["flag"],
                "events": [],
                "initial_state": {"flag": 0},
                "transitions": [
                    {"on_input": "IN_X", "set_state": {"flag": False}}
                ],
            },
            "scenario": {
                "schema_version": "scenario/v1",
                "scenario_id": "SYS-001-BOOL",
                "req_id": "SYS-001",
                "covers": ["SYS-001-AC1"],
                "initial_state": {"flag": False},
                "steps": [{"frame": 1, "actions": [{"input": "IN_X"}]}],
                "expect": {
                    "final_state": {"flag": 0},
                    "events_include": [],
                    "events_exclude": [],
                },
            },
        }
        self.assertFalse(_run_python(case)["passed"])
        self.assertFalse(_run_mjs(case)["passed"])
        godot = _find_godot()
        if godot:
            self.assertFalse(_run_godot_case(case, godot)["passed"])

    def test_blank_input_with_events_exclude_rejected_by_all_engines(self) -> None:
        impl = {
            "req_id": "SYS-001",
            "inputs": ["IN_CLICK"],
            "states": ["ST_PHASE"],
            "events": ["EVT_SCORE"],
            "initial_state": {"ST_PHASE": "locked"},
            "transitions": [
                {
                    "on_input": "IN_CLICK",
                    "when_state": {"ST_PHASE": "playing"},
                    "set_state": {"ST_PHASE": "won"},
                    "emit_events": ["EVT_SCORE"],
                }
            ],
        }
        godot = _find_godot()
        for blank in ("", "   "):
            case = {
                "impl": impl,
                "scenario": {
                    "schema_version": "scenario/v1",
                    "scenario_id": "SYS-001-BLANK",
                    "req_id": "SYS-001",
                    "covers": ["SYS-001-AC1"],
                    "initial_state": {"ST_PHASE": "locked"},
                    "steps": [{"frame": 1, "actions": [{"input": blank}]}],
                    "expect": {
                        "final_state": {"ST_PHASE": "locked"},
                        "events_include": [],
                        "events_exclude": ["EVT_SCORE"],
                    },
                },
            }
            with self.subTest(blank=repr(blank)):
                self.assertFalse(_run_python(case)["passed"])
                self.assertFalse(_run_mjs(case)["passed"])
                if godot:
                    self.assertFalse(_run_godot_case(case, godot)["passed"])

    def test_godot_legacy_expect_states_mismatch_fails_when_cli_available(self) -> None:
        executable = _find_godot()
        if not executable:
            self.skipTest("本机无 Godot CLI：Godot legacy expect.states 失配断言跳过")
        case = {
            "impl": {
                "req_id": "SYS-001",
                "inputs": ["IN_HIT"],
                "states": ["value"],
                "events": [],
                "initial_state": {"value": 0},
                "transitions": [
                    {"on_input": "IN_HIT", "set_state": {"value": 1}}
                ],
            },
            "scenario": {
                "schema_version": "scenario/v1",
                "scenario_id": "SYS-001-LEGACY",
                "req_id": "SYS-001",
                "covers": ["SYS-001-AC1"],
                "initial_state": {"value": 0},
                "steps": [{"frame": 1, "actions": [{"input": "IN_HIT"}]}],
                "expect": {
                    "final_state": {"value": 1},
                    "events_include": [],
                    "events_exclude": [],
                    "states": {"value": 99},
                },
            },
        }
        result = _run_godot_case(case, executable)
        self.assertFalse(result["passed"], result)
        self.assertTrue(result.get("errors"), result)

    def test_three_engines_comparator_and_range_regex_strictly_aligned(self) -> None:
        """Pin literal comparator/range regex parity across Python, HTML5 MJS, and Godot 4."""
        from se_contracts.scenario_runner import _CMP_EXPR_RE, _NUM_LITERAL_RE, _RANGE_EXPR_RE

        mjs_src = MJS_TEMPLATE.read_text(encoding="utf-8")
        gd_src = _load_replay_template()

        py_num = _NUM_LITERAL_RE.pattern
        py_cmp = _CMP_EXPR_RE.pattern
        py_rng = _RANGE_EXPR_RE.pattern

        self.assertIn(f"/{py_num}/", mjs_src)
        self.assertIn(f"/{py_cmp}/", mjs_src)
        self.assertIn(f"/{py_rng}/", mjs_src)

        gd_escape = lambda pat: pat.replace("\\", "\\\\")
        self.assertIn(f'num_re.compile("{gd_escape(py_num)}")', gd_src)
        self.assertIn(f'cmp_re.compile("{gd_escape(py_cmp)}")', gd_src)
        self.assertIn(f'rng_re.compile("{gd_escape(py_rng)}")', gd_src)


if __name__ == "__main__":
    unittest.main()
