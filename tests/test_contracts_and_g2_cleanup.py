from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import yaml

from orchestrator.architect_registry import ArchitectModelRegistry
from se_contracts.contracts_builder import (
    _derive_input_id,
    build_state_events_contract,
    extract_explicit_input_id,
)
from se_contracts.handoff import load_handoff_bundle

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_V2 = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.1.0"
RUNTIME_YAML = ROOT / "orchestrator_runtime.yaml"


class TestInputIdExtractionAndCleanup(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.base_bundle = load_handoff_bundle(FIXTURE_V2)

    def test_extract_explicit_input_id_formats(self) -> None:
        self.assertEqual(extract_explicit_input_id("IN_PAUSE：暂停或继续单局"), "IN_PAUSE")
        self.assertEqual(extract_explicit_input_id("IN_HAMMER (点击/空格)"), "IN_HAMMER")
        self.assertEqual(extract_explicit_input_id("IN_HAMMER（点击或轻触）"), "IN_HAMMER")
        self.assertEqual(extract_explicit_input_id("IN_START: 开局确认"), "IN_START")
        self.assertEqual(extract_explicit_input_id("IN_SKIP—跳过动画"), "IN_SKIP")
        self.assertEqual(extract_explicit_input_id("IN_RESET-重开"), "IN_RESET")
        self.assertEqual(extract_explicit_input_id("IN_RETRY 再次挑战"), "IN_RETRY")
        # Collapses accidental IN_IN_ prefixes
        self.assertEqual(extract_explicit_input_id("IN_IN_PAUSE：暂停或继续单局"), "IN_PAUSE")
        self.assertEqual(extract_explicit_input_id("IN_IN_IN_HAMMER (点击)"), "IN_HAMMER")
        # Rejects non-explicit / bare prefix forms
        self.assertIsNone(extract_explicit_input_id("开局确认：点击开始"))
        self.assertIsNone(extract_explicit_input_id("IN_：无效"))
        self.assertIsNone(extract_explicit_input_id(None))

    def test_derive_input_id_never_produces_in_in_prefix(self) -> None:
        used: set[str] = set()
        derived_ascii = _derive_input_id("SYS-001", "in hammer smash", used, 1)
        self.assertFalse(derived_ascii.startswith("IN_IN_"), derived_ascii)
        self.assertEqual(derived_ascii, "IN_HAMMER_SMASH")

        derived_only_in = _derive_input_id("SYS-001", "IN", used, 2)
        self.assertFalse(derived_only_in.startswith("IN_IN_"), derived_only_in)

        derived_zh_tick = _derive_input_id("SYS-001", "倒计时自然推进", used, 3)
        self.assertEqual(derived_zh_tick, "IN_TICK")

        derived_zh_start = _derive_input_id("SYS-001", "开局确认", used, 4)
        self.assertEqual(derived_zh_start, "IN_START_CONFIRM")

        derived_zh_hammer = _derive_input_id("SYS-001", "落锤击打", used, 5)
        self.assertRegex(derived_zh_hammer, r"^IN_SYS_001_5_[0-9A-F]{6}$")
        self.assertFalse(derived_zh_hammer.startswith("IN_IN_"), derived_zh_hammer)

        derived_zh_upgrade = _derive_input_id("SYS-001", "商店升级", used, 6)
        self.assertEqual(derived_zh_upgrade, "IN_UPGRADE")

    def test_build_state_events_contract_extracts_and_shares_explicit_ids(self) -> None:
        bundle = self.base_bundle.model_copy(deep=True)
        sys_items = bundle.system_requirements.stage_deliverables
        self.assertGreaterEqual(len(sys_items), 2)

        sys_items[0].inputs = [
            "IN_PAUSE：暂停或继续单局",
            "IN_HAMMER：点击、轻触或空格触发落锤",
            "IN_IN_RESTART (容错折叠)",
            "倒计时自然推进",
        ]
        sys_items[1].inputs = [
            "IN_PAUSE：在结算界面或主循环同样响应暂停",
            "door_press",
        ]
        for extra in sys_items[2:]:
            extra.inputs = []

        contract, _ = build_state_events_contract(bundle)
        pairs = [(inp.req_id, inp.id, inp.source_text) for inp in contract.inputs]
        ids = [inp.id for inp in contract.inputs]

        for inp_id in ids:
            self.assertFalse(inp_id.startswith("IN_IN_"), f"发现异常 IN_IN_* 标识: {inp_id}")

        r0, r1 = sys_items[0].req_id, sys_items[1].req_id
        self.assertIn((r0, "IN_PAUSE", "IN_PAUSE：暂停或继续单局"), pairs)
        self.assertIn((r0, "IN_HAMMER", "IN_HAMMER：点击、轻触或空格触发落锤"), pairs)
        self.assertIn((r0, "IN_RESTART", "IN_IN_RESTART (容错折叠)"), pairs)
        self.assertIn((r0, "IN_TICK", "倒计时自然推进"), pairs)
        # Same explicit IN_PAUSE shared cleanly across two systems without _2 suffix
        self.assertIn((r1, "IN_PAUSE", "IN_PAUSE：在结算界面或主循环同样响应暂停"), pairs)
        # Non-IN_ bare identifier preserved verbatim
        self.assertIn((r1, "door_press", "door_press"), pairs)

    def test_explicit_id_reserved_before_derived_ids(self) -> None:
        bundle = self.base_bundle.model_copy(deep=True)
        sys_items = bundle.system_requirements.stage_deliverables
        # First system uses natural language that maps to IN_PAUSE; second declares explicit IN_PAUSE.
        sys_items[0].inputs = ["暂停倒计时"]
        sys_items[1].inputs = ["IN_PAUSE：显式暂停按钮"]
        for extra in sys_items[2:]:
            extra.inputs = []

        contract, _ = build_state_events_contract(bundle)
        by_req = {(inp.req_id, inp.source_text): inp.id for inp in contract.inputs}
        self.assertEqual(by_req[(sys_items[1].req_id, "IN_PAUSE：显式暂停按钮")], "IN_PAUSE")
        self.assertNotEqual(by_req[(sys_items[0].req_id, "暂停倒计时")], "IN_PAUSE")


class TestRuntimeYamlAndArchitectRegistryDefaults(unittest.TestCase):
    def test_runtime_yaml_disables_silent_fallback_and_static_qa_fallback_model(self) -> None:
        data = yaml.safe_load(RUNTIME_YAML.read_text(encoding="utf-8"))
        self.assertEqual(data["dag_architect"]["fallback"], "error")
        self.assertEqual(data["qa_verifier"]["fallback_model"], "")

    def test_architect_registry_defaults_fallback_to_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_root = Path(tmp)
            reg_omitted = ArchitectModelRegistry(
                {"dag_architect": {"enabled": True, "mode": "api", "model": "test-m"}},
                state_root=state_root / "omitted",
            )
            self.assertEqual(reg_omitted.get_arch_spec()["fallback"], "error")
            self.assertEqual(reg_omitted.get_planner_config()["fallback"], "error")

            reg_empty = ArchitectModelRegistry(
                {"dag_architect": {"enabled": True, "mode": "api", "model": "test-m", "fallback": ""}},
                state_root=state_root / "empty",
            )
            self.assertEqual(reg_empty.get_arch_spec()["fallback"], "error")
            self.assertEqual(reg_empty.get_planner_config()["fallback"], "error")

            # Disk file with blank fallback must also resolve to "error"
            disk_dir = state_root / "disk_empty"
            disk_dir.mkdir(parents=True, exist_ok=True)
            (disk_dir / "_architect_settings.json").write_text(
                json.dumps({"adapter": "api", "model": "test-m", "fallback": ""}),
                encoding="utf-8",
            )
            reg_disk = ArchitectModelRegistry(
                {"dag_architect": {"enabled": True, "mode": "api", "model": "test-m"}},
                state_root=disk_dir,
            )
            self.assertEqual(reg_disk.get_arch_spec()["fallback"], "error")
            self.assertEqual(reg_disk.get_planner_config()["fallback"], "error")

            # Explicit deterministic override remains respected
            reg_explicit = ArchitectModelRegistry(
                {"dag_architect": {"enabled": True, "mode": "api", "model": "test-m", "fallback": "deterministic"}},
                state_root=state_root / "explicit",
            )
            self.assertEqual(reg_explicit.get_arch_spec()["fallback"], "deterministic")
            self.assertEqual(reg_explicit.get_planner_config()["fallback"], "deterministic")


if __name__ == "__main__":
    unittest.main()
