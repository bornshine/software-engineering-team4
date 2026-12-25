"""F18 真实入口契约（real-entry/v1）定向测试。

覆盖：合规 HTML 通过、缺入口被拒、缺状态节点被拒、状态值不合法被拒、
html_cases 默认值与契约一致（且可被发布合同模型接受）、Godot 缺
se_state/se_drive 被拒、TECH/INTEG 生产者提示词含入口契约、
入口门对契约用例 fail-fast 并指向契约（不启动浏览器/引擎）。
"""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from execution_plane.godot_release_entry import run_godot_entry
from execution_plane.html_release_entry import run_html_entry
from execution_plane.release_contract import BrowserCase
from se_contracts.context import build_output_contract
from se_contracts.entry_contract import (
    ENTRY_CONTRACT_VERSION,
    HTML_START_SELECTOR,
    HTML_STATE_ATTRIBUTE,
    HTML_STATE_SELECTOR,
    check_godot_entry_contract,
    check_html_entry_contract,
    default_html_cases,
    is_legal_entry_state,
)
from se_contracts.schemas import TaskKind, TaskRecord

COMPLIANT_INDEX = (
    "<!doctype html><html><body>"
    '<button data-testid="game-start" type="button">开始</button>'
    '<output data-testid="game-state" data-game-state="playing"></output>'
    '<script type="module" src="./src/main.js"></script>'
    "</body></html>"
)
COMPLIANT_MAIN = (
    "const stateNode = document.querySelector('[data-testid=\"game-state\"]');\n"
    "let progress = 0;\n"
    "document.querySelector('[data-testid=\"game-start\"]')"
    ".addEventListener('click', () => {\n"
    "  progress += 1;\n"
    "  stateNode.dataset.gameState = progress >= 1 ? 'won' : 'playing';\n"
    "});\n"
)
# F18 现场形态：canvas + hud + data-input 按钮，无 testid、无状态字面量。
F18_INDEX = (
    '<div id="stage"><canvas id="game-canvas"></canvas>'
    '<div id="hud"></div><div id="controls">'
    '<button data-input="IN_PRESS">按</button></div></div>'
)
F18_MAIN = "const canvas = document.querySelector('#game-canvas');\n"


def _html_files(index=COMPLIANT_INDEX, main=COMPLIANT_MAIN):
    return {"game/index.html": index, "game/src/main.js": main}


class HtmlEntryContractTests(unittest.TestCase):
    def test_compliant_html_passes(self):
        self.assertEqual(check_html_entry_contract(_html_files()), [])

    def test_compliant_html_passes_from_checkout_dir(self):
        with TemporaryDirectory() as temp:
            game = Path(temp) / "game" / "src"
            game.mkdir(parents=True)
            (Path(temp) / "game" / "index.html").write_text(
                COMPLIANT_INDEX, encoding="utf-8")
            (game / "main.js").write_text(COMPLIANT_MAIN, encoding="utf-8")
            self.assertEqual(check_html_entry_contract(Path(temp)), [])

    def test_f18_artifact_rejected_with_actionable_errors(self):
        errors = check_html_entry_contract(_html_files(F18_INDEX, F18_MAIN))
        joined = "；".join(errors)
        self.assertIn('data-testid="game-start"', joined)
        self.assertIn('data-testid="game-state"', joined)
        self.assertIn("data-game-state", joined)

    def test_missing_start_entry_rejected(self):
        index = COMPLIANT_INDEX.replace(
            '<button data-testid="game-start" type="button">开始</button>', "")
        errors = check_html_entry_contract(_html_files(index))
        self.assertTrue(any("game-start" in e for e in errors), errors)

    def test_missing_state_node_rejected(self):
        index = COMPLIANT_INDEX.replace(
            '<output data-testid="game-state" data-game-state="playing"></output>',
            "")
        errors = check_html_entry_contract(_html_files(index))
        self.assertTrue(any("game-state" in e for e in errors), errors)

    def test_illegal_state_value_rejected(self):
        index = COMPLIANT_INDEX.replace(
            'data-game-state="playing"', 'data-game-state="started"')
        errors = check_html_entry_contract(_html_files(index))
        self.assertTrue(any("started" in e and "不合法" in e for e in errors),
                        errors)

    def test_static_state_never_updated_rejected(self):
        errors = check_html_entry_contract(_html_files(main=(
            "document.querySelector('[data-testid=\"game-start\"]')"
            ".addEventListener('click', () => {});\n")))
        self.assertTrue(any("从不更新" in e for e in errors), errors)

    def test_testid_only_in_tests_does_not_count(self):
        files = _html_files(F18_INDEX, F18_MAIN)
        files["game/tests/entry.test.mjs"] = COMPLIANT_INDEX + COMPLIANT_MAIN
        errors = check_html_entry_contract(files)
        self.assertTrue(any("game-start" in e for e in errors), errors)


class DefaultHtmlCasesTests(unittest.TestCase):
    def test_default_cases_align_with_contract(self):
        cases = default_html_cases()
        self.assertEqual(len(cases), 1)
        step = cases[0]["steps"][-1]
        self.assertEqual(step["click"], HTML_START_SELECTOR)
        self.assertEqual(step["selector"], HTML_STATE_SELECTOR)
        self.assertEqual(step["attribute"], HTML_STATE_ATTRIBUTE)
        self.assertEqual(step["before"], "playing")
        self.assertEqual(step["after"], "won")
        self.assertEqual(step["outcome"], "win")
        self.assertTrue(is_legal_entry_state(step["before"]))
        self.assertTrue(is_legal_entry_state(step["after"]))

    def test_default_cases_accepted_by_release_contract_model(self):
        for case in default_html_cases():
            parsed = BrowserCase.model_validate(case)
            self.assertEqual(parsed.steps[-1].outcome, "win")

    def test_default_cases_are_fresh_copies(self):
        first = default_html_cases()
        first[0]["steps"][0]["click"] = "#mutated"
        self.assertEqual(default_html_cases()[0]["steps"][0]["click"],
                         HTML_START_SELECTOR)


class GodotEntryContractTests(unittest.TestCase):
    def test_compliant_godot_passes(self):
        files = {"game/src/main.gd": (
            "extends Node2D\n"
            'var se_state: String = "playing"\n'
            "func se_drive(action: String) -> void:\n"
            '\tse_state = "won"\n')}
        self.assertEqual(check_godot_entry_contract(files), [])

    def test_missing_se_state_rejected(self):
        files = {"game/src/main.gd": (
            "extends Node2D\n"
            "func se_drive(action: String) -> void:\n\tpass\n")}
        errors = check_godot_entry_contract(files)
        self.assertTrue(any("se_state" in e for e in errors), errors)

    def test_missing_se_drive_rejected(self):
        files = {"game/src/main.gd": (
            "extends Node2D\n"
            'var se_state: String = "playing"\n')}
        errors = check_godot_entry_contract(files)
        self.assertTrue(any("se_drive" in e for e in errors), errors)

    # batch2 形态：se_state 由 ST_GAME_STATE 派生，终局 won 只在系统
    # 声明 JSON 的 set_state 里，脚本无 "won" 字面量——旧检查误判缺终局。
    BATCH2_MAIN = (
        "extends Node2D\n"
        'var se_state: String = "playing"\n'
        "var _shared_state: Dictionary = {}\n"
        "func _sync_state() -> void:\n"
        '\tse_state = str(_shared_state.get("ST_GAME_STATE", "playing"))\n'
        "func se_drive(action: String) -> void:\n"
        "\t_sync_state()\n")
    BATCH2_SYSTEM = (
        '{"transitions": [{"on_input": "IN_FINISH",'
        ' "set_state": {"ST_GAME_STATE": "won"}}]}')

    def test_derived_se_state_with_declared_terminal_passes(self):
        files = {
            "game/src/main.gd": self.BATCH2_MAIN,
            "game/src/systems/sys-001/sys-001_system.json":
                self.BATCH2_SYSTEM,
        }
        self.assertEqual(check_godot_entry_contract(files), [])

    def test_derived_se_state_via_runtime_core_getter_and_local_var_passes(self):
        files = {
            "game/scripts/runtime_core.gd": (
                "extends RefCounted\n"
                "var shared_state: Dictionary = {}\n"
                "func get_se_state() -> String:\n"
                '\treturn str(shared_state.get("ST_GAME_STATE", "playing"))\n'
            ),
            "game/src/main.gd": (
                "extends Node2D\n"
                'var se_state: String = "playing"\n'
                "var _core = null\n"
                "func _sync() -> void:\n"
                "\tvar observed: String = str(_core.get_se_state())\n"
                '\tif observed != "":\n'
                "\t\tse_state = observed\n"
                "func se_drive(action: String) -> void:\n"
                "\t_sync()\n"
            ),
            "game/src/systems/sys-001/sys-001_system.json":
                self.BATCH2_SYSTEM,
        }
        self.assertEqual(check_godot_entry_contract(files), [])

    def test_unused_getter_without_se_state_assignment_still_rejected(self):
        files = {
            "game/scripts/runtime_core.gd": (
                "extends RefCounted\n"
                "var shared_state: Dictionary = {}\n"
                "func get_se_state() -> String:\n"
                '\treturn str(shared_state.get("ST_GAME_STATE", "playing"))\n'
            ),
            "game/src/main.gd": (
                "extends Node2D\n"
                'var se_state: String = "playing"\n'
                "func se_drive(action: String) -> void:\n"
                "\tpass\n"
            ),
            "game/src/systems/sys-001/sys-001_system.json":
                self.BATCH2_SYSTEM,
        }
        errors = check_godot_entry_contract(files)
        self.assertTrue(any("终局" in e for e in errors), errors)

    def test_overwritten_local_var_breaks_derivation_and_is_rejected(self):
        files = {
            "game/src/main.gd": (
                "extends Node2D\n"
                'var se_state: String = "playing"\n'
                "var shared_state: Dictionary = {}\n"
                "func se_drive(action: String) -> void:\n"
                '\tvar observed: String = str(shared_state.get("ST_GAME_STATE", "playing"))\n'
                '\tobserved = "playing"\n'
                "\tse_state = observed\n"
            ),
            "game/src/systems/sys-001/sys-001_system.json":
                self.BATCH2_SYSTEM,
        }
        errors = check_godot_entry_contract(files)
        self.assertTrue(any("终局" in e for e in errors), errors)

    def test_derived_se_state_passes_from_checkout_dir(self):
        # 调用方传 checkout 目录：声明 JSON 须被收集（旧后缀表漏 .json）。
        with TemporaryDirectory() as temp:
            root = Path(temp)
            system = root / "game" / "src" / "systems" / "sys-001"
            system.mkdir(parents=True)
            (root / "game" / "src" / "main.gd").write_text(
                self.BATCH2_MAIN, encoding="utf-8")
            (system / "sys-001_system.json").write_text(
                self.BATCH2_SYSTEM, encoding="utf-8")
            self.assertEqual(check_godot_entry_contract(root), [])

    def test_declared_terminal_without_derivation_rejected(self):
        files = {
            "game/src/main.gd": (
                "extends Node2D\n"
                'var se_state: String = "playing"\n'
                "func se_drive(action: String) -> void:\n\tpass\n"),
            "game/src/systems/sys-001/sys-001_system.json":
                self.BATCH2_SYSTEM,
        }
        errors = check_godot_entry_contract(files)
        self.assertTrue(any("终局" in e for e in errors), errors)

    def test_derived_without_declared_terminal_rejected(self):
        for system in (
                '{"transitions": [{"set_state":'
                ' {"ST_GAME_STATE": "playing"}}]}',
                '{"transitions": [{"set_state": {"ST_OTHER": "won"},'
                ' "when_state": {"ST_GAME_STATE": "won"}}]}'):
            files = {
                "game/src/main.gd": self.BATCH2_MAIN,
                "game/src/systems/sys-001/sys-001_system.json": system,
            }
            errors = check_godot_entry_contract(files)
            self.assertTrue(any("终局" in e for e in errors), errors)

    def test_comment_or_string_mention_of_won_rejected(self):
        files = {"game/src/main.gd": (
            "extends Node2D\n"
            '# 终局时 se_state = "won"\n'
            'var se_state: String = "playing"\n'
            'var hint: String = "won"\n'
            "func se_drive(action: String) -> void:\n"
            '\tprint("won")\n')}
        errors = check_godot_entry_contract(files)
        self.assertTrue(any("终局" in e for e in errors), errors)


class ProducerPromptTests(unittest.TestCase):
    def _task(self, kind, **kwargs):
        return TaskRecord(task_id=kwargs.pop("task_id", "T-1"), kind=kind,
                          title="t", dev_stage="DEV_STAGE_1",
                          role=f"ROLE_{kind.value}", **kwargs)

    def test_tech_html_prompt_carries_entry_contract(self):
        contract = build_output_contract(
            self._task(TaskKind.TECH, task_id="TECH-001"), "html5-web")
        prompt = contract["real_entry_contract"]
        self.assertIn(ENTRY_CONTRACT_VERSION, prompt)
        self.assertIn('data-testid="game-start"', prompt)
        self.assertIn('data-testid="game-state"', prompt)
        self.assertIn("data-game-state", prompt)

    def test_tech_godot_prompt_carries_entry_contract(self):
        contract = build_output_contract(
            self._task(TaskKind.TECH, task_id="TECH-001"), "godot4-2d")
        prompt = contract["real_entry_contract"]
        self.assertIn("se_state", prompt)
        self.assertIn("se_drive", prompt)

    def test_integ_prompt_carries_entry_contract(self):
        contract = build_output_contract(
            self._task(TaskKind.INTEG, task_id="INTEG-M01", gdd_ref="M01"),
            "html5-web")
        self.assertIn('data-testid="game-start"',
                      contract["real_entry_contract"])


class ReleaseGateFailFastTests(unittest.TestCase):
    def test_html_gate_rejects_missing_entry_before_browser(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "game" / "src").mkdir(parents=True)
            (root / "game" / "index.html").write_text(F18_INDEX,
                                                      encoding="utf-8")
            (root / "game" / "src" / "main.js").write_text(F18_MAIN,
                                                           encoding="utf-8")
            cases = [BrowserCase.model_validate(c)
                     for c in default_html_cases()]
            with self.assertRaises(AssertionError) as caught:
                run_html_entry(root, cases,
                               browser_executable="/nonexistent/browser")
            message = str(caught.exception)
            self.assertIn(ENTRY_CONTRACT_VERSION, message)
            self.assertIn("game-start", message)
            self.assertIn("game-state", message)

    def test_godot_gate_rejects_missing_se_state_before_engine(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "game" / "src").mkdir(parents=True)
            (root / "game" / "project.godot").write_text(
                "config_version=5\n", encoding="utf-8")
            (root / "game" / "src" / "main.gd").write_text(
                "extends Node2D\n", encoding="utf-8")
            case = SimpleNamespace(id="finish", steps=[SimpleNamespace(
                id="drive", action="finish", before="playing",
                after="won", outcome="win")])
            with self.assertRaises(AssertionError) as caught:
                run_godot_entry(root, [case],
                                godot_executable="/nonexistent/godot")
            self.assertIn("se_state", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
