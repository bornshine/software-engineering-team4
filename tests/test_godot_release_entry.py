"""Godot real-entry release gate + BUILD.SMOKE game/game regression tests."""

import importlib.util
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from pydantic import ValidationError

from execution_plane.godot_release_entry import _godot_executable, run_godot_entry
from execution_plane.release_contract import GodotCase, ReleaseContract
from execution_plane.release_evidence import (
    expected_entry_steps,
    run_release_entry,
    verify_entry_evidence,
)
from se_contracts.hashing import stable_json_sha256
from se_contracts.integration import IntegrationError

REPO_ROOT = Path(__file__).resolve().parent.parent
GODOT_CASE = {
    "id": "finish",
    "steps": [{"id": "finish-step", "action": "finish",
               "before": "playing", "after": "won", "outcome": "win"}],
}


def _contract(**overrides):
    config = {
        "project_id": "godot-fixture", "spec_version": "v1",
        "approval_id": "fixture-approval", "plan_sha256": "a" * 64,
        "scenario_files": {}, "scenario_sha256": stable_json_sha256({}),
        "required_groups": ["BOOT"], "engine": "godot4-2d",
        "godot_cases": [GODOT_CASE],
    }
    config.update(overrides)
    return ReleaseContract.model_validate(config)


def _load_plugin_module():
    path = REPO_ROOT / "plugins" / "engines" / "godot4-2d" / "plugin.py"
    spec = importlib.util.spec_from_file_location("_test_godot_plugin_entry", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_fixture(root: Path, main_gd: str) -> Path:
    game = root / "game"
    (game / "scenes").mkdir(parents=True)
    (game / "src").mkdir(parents=True)
    (game / "project.godot").write_text(
        'config_version=5\n\n[application]\nconfig/name="fixture"\n'
        'run/main_scene="res://scenes/main.tscn"\n'
        'config/features=PackedStringArray("4.2", "GL Compatibility")\n\n'
        '[rendering]\nrenderer/rendering_method="gl_compatibility"\n',
        encoding="utf-8")
    (game / "scenes" / "main.tscn").write_text(
        '[gd_scene load_steps=2 format=3]\n\n'
        '[ext_resource type="Script" path="res://src/main.gd" id="1_main"]\n\n'
        '[node name="Main" type="Node2D"]\nscript = ExtResource("1_main")\n',
        encoding="utf-8")
    (game / "src" / "main.gd").write_text(main_gd, encoding="utf-8")
    return root


PLAYABLE_GD = '''extends Node2D

var se_state: String = "playing"
var _score: int = 0

func se_drive(action: String) -> void:
\tif action == "collect":
\t\t_score += 1
\t\tse_state = "won" if _score >= 2 else "playing:1"
\telif action == "die":
\t\tse_state = "lost"
'''


def _godot_available():
    try:
        _godot_executable()
        return True
    except RuntimeError:
        return False


class GodotReleaseContractTest(unittest.TestCase):
    def test_godot_contract_requires_terminal_outcome(self):
        contract = _contract()
        self.assertEqual(contract.godot_cases[0].steps[0].outcome, "win")
        with self.assertRaises(ValidationError):
            _contract(godot_cases=[])
        with self.assertRaises(ValidationError):
            _contract(godot_cases=[{"id": "c", "steps": [
                {"id": "s", "action": "finish", "before": "playing",
                 "after": "won"}]}])

    def test_engine_case_mixing_rejected(self):
        html_case = {"id": "h", "steps": [
            {"id": "s", "click": "#go", "selector": "#state",
             "before": "playing", "after": "won", "outcome": "win"}]}
        with self.assertRaises(ValidationError):
            _contract(html_cases=[html_case])
        with self.assertRaises(ValidationError):
            _contract(engine="html5-web", html_cases=[html_case])

    def test_html_contract_identity_unchanged_by_godot_fields(self):
        html_case = {"id": "h", "steps": [
            {"id": "s", "click": "#go", "selector": "#state",
             "before": "playing", "after": "won", "outcome": "win"}]}
        contract = _contract(engine="html5-web", html_cases=[html_case],
                             godot_cases=[])
        dump = contract.model_dump(mode="json")
        self.assertNotIn("godot_cases", dump)
        self.assertNotIn("godot_executable", dump)
        godot_dump = _contract().model_dump(mode="json")
        self.assertIn("godot_cases", godot_dump)


class ReleaseEvidenceDispatchTest(unittest.TestCase):
    def test_expected_steps_and_verify(self):
        contract = _contract()
        steps = expected_entry_steps(contract)
        self.assertEqual(steps, [{"case": "finish", "step": "finish-step",
                                  "outcome": "win"}])
        gate = {"contract_sha256": "x"}
        evidence = {**gate, "head_commit": "c1", "head_tree": "t1",
                    "engine": "godot4-2d", "entry": "game/project.godot",
                    "entry_result": "PASS", "steps": steps}
        self.assertTrue(verify_entry_evidence(contract, evidence, gate, "c1", "t1"))
        for stale in ({**evidence, "steps": []},
                      {**evidence, "head_commit": "c2"},
                      {**evidence, "entry_result": "FAIL"},
                      {**evidence, "entry": "game/index.html"}):
            with self.assertRaises(IntegrationError):
                verify_entry_evidence(contract, stale, gate, "c1", "t1")

    def test_unsupported_engine_denied(self):
        contract = _contract(engine="unity", godot_cases=[])
        with TemporaryDirectory() as temp:
            with self.assertRaises(IntegrationError):
                run_release_entry(Path(temp), contract)


class HarnessCommandTest(unittest.TestCase):
    def test_commands_are_cwd_agnostic(self):
        import os as _os
        module = _load_plugin_module()
        expected_prefix = "(cd game 2>nul || cd .) && " if _os.name == "nt" else "{ cd game 2>/dev/null || cd .; } && "
        for key, cmd in module._harness_commands("godot").items():
            self.assertNotIn("--path game", cmd, key)
            self.assertTrue(cmd.startswith(expected_prefix), (key, cmd))
            self.assertIn("--path .", cmd, key)


@unittest.skipUnless(_godot_available(), "本机未检测到 Godot 4 CLI")
class GodotRealEntryTest(unittest.TestCase):
    def test_win_and_loss_cases_pass(self):
        with TemporaryDirectory() as temp:
            root = _write_fixture(Path(temp), PLAYABLE_GD)
            cases = [
                GodotCase.model_validate({"id": "win-path", "steps": [
                    {"id": "c1", "action": "collect", "before": "playing",
                     "after": "playing:1"},
                    {"id": "c2", "action": "collect", "before": "playing:1",
                     "after": "won", "outcome": "win"}]}),
                GodotCase.model_validate({"id": "lose-path", "steps": [
                    {"id": "die", "action": "die", "before": "playing",
                     "after": "lost", "outcome": "loss"}]}),
            ]
            completed = run_godot_entry(root, cases)
            self.assertEqual([s["outcome"] for s in completed],
                             [None, "win", "loss"])
            # checkout must not be dirtied by import cache / harness
            self.assertFalse((root / "game" / ".godot").exists())
            self.assertFalse((root / "game" / "tools").exists())

    def test_wrong_terminal_state_blocked(self):
        with TemporaryDirectory() as temp:
            root = _write_fixture(Path(temp), PLAYABLE_GD)
            cases = [GodotCase.model_validate({"id": "bad", "steps": [
                {"id": "x", "action": "collect", "before": "playing",
                 "after": "won", "outcome": "win"}]})]
            with self.assertRaises(AssertionError):
                run_godot_entry(root, cases)

    def test_missing_drive_interface_blocked(self):
        with TemporaryDirectory() as temp:
            root = _write_fixture(
                Path(temp),
                'extends Node2D\n\nvar se_state: String = "playing"\n')
            cases = [GodotCase.model_validate(GODOT_CASE)]
            with self.assertRaises((AssertionError, RuntimeError)):
                run_godot_entry(root, cases)

    def test_missing_project_blocked_without_godot(self):
        with TemporaryDirectory() as temp:
            cases = [GodotCase.model_validate(GODOT_CASE)]
            with self.assertRaises(RuntimeError):
                run_godot_entry(Path(temp), cases)

    def test_plugin_skeleton_build_smoke_both_cwds_and_entry(self):
        """BUILD.SMOKE regression: harness must pass from root and from game/."""
        module = _load_plugin_module()
        plugin = module.Godot4Plugin()
        with TemporaryDirectory() as temp:
            ws = Path(temp)
            session = SimpleNamespace(project_id="skeleton", tech_profile=None)
            plugin.inject_harness(session, ws)
            executable, _ = _godot_executable()
            commands = module._harness_commands(module._quote_cmd(executable))
            for cwd in (ws, ws / "game"):  # root = replay cwd, game/ = BUILD.SMOKE cwd
                for key in ("build", "unit_test"):
                    proc = subprocess.run(
                        commands[key], shell=True, cwd=str(cwd),
                        capture_output=True, text=True, encoding="utf-8",
                        errors="replace", timeout=180)
                    self.assertEqual(
                        proc.returncode, 0,
                        f"{key} cwd={cwd}: {proc.stdout}\n{proc.stderr}")
            completed = run_godot_entry(
                ws, [GodotCase.model_validate(GODOT_CASE)])
            self.assertEqual(completed[0]["outcome"], "win")


if __name__ == "__main__":
    unittest.main()
