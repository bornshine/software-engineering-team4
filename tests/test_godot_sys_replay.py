import importlib
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from se_contracts.context import build_output_contract
from se_contracts.scenario_runner import refresh_authoritative_replay_harness, stage_authoritative_replay_harness
from se_contracts.schemas import TaskKind


class GodotSysReplay(unittest.TestCase):
    def test_plugin_command_stages_once(self):
        plugin = importlib.import_module("plugins.engines.godot4-2d.plugin")
        command = plugin._harness_commands("godot")["scenario_replay"]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            stage = stage_authoritative_replay_harness
            self.assertIsNone(stage(root, command.replace("tools/", "../")))
            rel = stage(root, command)
            self.assertEqual(rel, "game/tools/scenario_replay.gd")
            self.assertEqual((root / rel).read_text(encoding="utf-8"), plugin.REPLAY_TEMPLATE)
            runtime_path = root / "game/tools/rule_runtime.gd"
            self.assertTrue(runtime_path.is_file())
            self.assertEqual(runtime_path.read_text(encoding="utf-8"),
                             plugin.RULE_RUNTIME_TEMPLATE)
            (root / rel).write_text("existing", encoding="utf-8")
            self.assertIsNone(stage(root, command))
            self.assertEqual((root / rel).read_text(encoding="utf-8"), "existing")

            self.assertEqual(refresh_authoritative_replay_harness(root, command), rel)
            self.assertEqual((root / rel).read_text(encoding="utf-8"), plugin.REPLAY_TEMPLATE)
            self.assertEqual(runtime_path.read_text(encoding="utf-8"),
                             plugin.RULE_RUNTIME_TEMPLATE)
            self.assertFalse((root / "game/tools/scenario_replay.mjs").exists())

    def test_sys_contract_matches_replay(self):
        task = SimpleNamespace(kind=TaskKind.SYS, req_id="SYS-007", task_id="SYS-007")
        contract = build_output_contract(task, "godot4-2d")
        self.assertEqual(contract["required_files"], ["game/src/systems/sys-007/sys-007_system.json"])
        self.assertIn("gte", contract["transitions_rule"])
        self.assertIn("gte", build_output_contract(task)["transitions_rule"])
