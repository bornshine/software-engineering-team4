"""Godot 全链路 receive 路径回归（fullchain14）。

根因链：总合流拒收 -> 执行层不发 task_package_delivered -> L2
pending_deliveries 为空；运行脚本却只看 autorun delivered 布尔
（拒收也为 True）盲调 receive，且 delegation 未显式关
l2_keeps_e8_gate，报错被误导成「旧路径已禁用」，波次空转后
误闯 declare_complete。本测试锁住脚本侧三道守卫。
"""
from __future__ import annotations

import importlib.util
import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "run_state" / "run_fullchain_godot.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("run_fullchain_godot", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestGodotFullchainReceivePath(unittest.TestCase):
    def setUp(self) -> None:
        if not SCRIPT.is_file():
            self.skipTest(f"local runner script not present: {SCRIPT}")

    def test_l2_config_explicitly_disables_l2_e8_gate(self) -> None:
        mod = _load_script()
        cfg = mod.build_l2_config(
            "https://example.invalid/v1", ROOT / "run_state/real/orch",
            ROOT / "run_state/real/ws", ROOT / "run_state/real/shared",
            ROOT / "run_state/real/exec", 0)
        self.assertEqual(cfg["delegation"]["target_branch"], "new-SE")
        self.assertIs(cfg["delegation"]["l2_keeps_e8_gate"], False)

    def test_wave_loop_guards_receive_on_pending_and_pending_review(self) -> None:
        src = SCRIPT.read_text(encoding="utf-8")
        # receive 前必须确认 L2 pending 有回执，不再只看 delivered 布尔
        self.assertIn("has_pending = gid in", src)
        self.assertIn("if not has_pending:", src)
        # 总合流拒收 + 待上帝裁决时停波次，不空转、不冒充裁决
        self.assertIn("pending_review", src)
        self.assertIn("STOP: 待上帝裁决 pending_review", src)
        # 未全激活不 declare_complete
        self.assertIn("必备组未全激活，不 declare_complete", src)
        # resume 不重跑已激活组
        self.assertIn("resume already activated", src)


if __name__ == "__main__":
    unittest.main()
