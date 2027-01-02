"""Regression tests for run_all runtime-root handoff propagation and mock safety switch.

覆盖：
1. ``run_all --runtime-root`` 生成的临时 ``l3_cfg`` 显式包含 ``handoff_root``；
2. 仅 ``--mock`` 时写入 ``allow_mock_verification_for_tests``，非 mock 强制剥离；
3. ``StandaloneExecutionRuntime.resolve_allowed_handoff_dir`` 放行配置白名单内路径，
   严格拒绝越界目录并抛出 ``ERR_PATH_NOT_ALLOWED``。
"""

from __future__ import annotations

import tempfile
import unittest
from uuid import uuid4
import shutil
from pathlib import Path
from unittest.mock import patch

import yaml

import run_all
from execution_plane.server import StandaloneExecutionRuntime
from se_contracts.schemas import OrchestratorError

REPO_ROOT = Path(__file__).resolve().parents[1]


class _FakeProcess:
    def __init__(self, cmd, **kwargs):
        self.cmd = cmd
        self.kwargs = kwargs
        self.returncode = 0

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode

    def terminate(self):
        self.returncode = 0

    def kill(self):
        self.returncode = 0


class RunAllRuntimeRootTest(unittest.TestCase):
    def setUp(self) -> None:
        # 使用默认权限创建临时目录（部分 Windows 沙箱下 mode=0o700 的目录会拒绝子项写入）
        self.tmp = Path(tempfile.gettempdir()) / f"run-all-runtime-root-{uuid4().hex[:10]}"
        self.tmp.mkdir(parents=True, exist_ok=False)
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _run_main(self, argv: list[str]) -> dict[str, dict]:
        captured_yaml: dict[str, str] = {}
        original_write_text = Path.write_text

        def _capture_write(path_self, data, *args, **kwargs):
            if path_self.name.endswith(".generated.yaml"):
                captured_yaml[path_self.name] = data
            return original_write_text(path_self, data, *args, **kwargs)

        cfg_dir = self.tmp / f"cfg-{uuid4().hex[:8]}"
        cfg_dir.mkdir()
        procs: list[_FakeProcess] = []

        def _fake_popen(cmd, **kwargs):
            proc = _FakeProcess(cmd, **kwargs)
            procs.append(proc)
            return proc

        with patch.object(run_all.sys, "argv", ["run_all.py", *argv]), \
                patch.object(run_all.subprocess, "Popen", side_effect=_fake_popen), \
                patch.object(run_all.time, "sleep", lambda *_a, **_k: None), \
                patch.object(run_all.tempfile, "mkdtemp", return_value=str(cfg_dir)), \
                patch.object(Path, "write_text", _capture_write):
            run_all.main()
        self.assertEqual(len(procs), 2)
        return {name: yaml.safe_load(text) for name, text in captured_yaml.items()}

    def test_main_runtime_root_generates_l3_cfg_with_handoff_root(self) -> None:
        runtime_root = (self.tmp / "runtime_root").resolve()
        configs = self._run_main(
            ["--runtime-root", str(runtime_root), "--mock", "--transport", "http"]
        )
        l2_cfg = configs["orchestrator_runtime.generated.yaml"]
        l3_cfg = configs["execution_plane.generated.yaml"]
        expected_handoff = str(runtime_root / "handoff")
        self.assertEqual(l3_cfg.get("handoff_root"), expected_handoff)
        self.assertEqual(l2_cfg.get("handoff_root"), expected_handoff)
        self.assertEqual(l3_cfg.get("state_root"), str(runtime_root / "execution" / "state"))

    def test_main_mock_switch_only_enabled_with_mock_flag(self) -> None:
        mock_runtime = (self.tmp / "mock_runtime").resolve()
        mock_configs = self._run_main(
            ["--runtime-root", str(mock_runtime), "--mock", "--transport", "http"]
        )
        mock_l2 = mock_configs["orchestrator_runtime.generated.yaml"]
        self.assertIs(mock_l2["test_mode"]["allow_mock_verification_for_tests"], True)

        live_runtime = (self.tmp / "live_runtime").resolve()
        live_configs = self._run_main(
            ["--runtime-root", str(live_runtime), "--transport", "http"]
        )
        live_l2 = live_configs["orchestrator_runtime.generated.yaml"]
        self.assertNotIn(
            "allow_mock_verification_for_tests",
            live_l2.get("test_mode") or {},
        )

    def test_build_runtime_configs_strips_stale_test_switch_in_live_mode(self) -> None:
        fake_base = self.tmp / "fake_base"
        fake_base.mkdir()
        (fake_base / "orchestrator_runtime.yaml").write_text(
            yaml.safe_dump(
                {
                    "handoff_root": "handoff/",
                    "test_mode": {
                        "all_workers_mock": False,
                        "allow_mock_verification_for_tests": True,
                    },
                },
                allow_unicode=True,
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        live_l2, _ = run_all.build_runtime_configs(
            fake_base,
            mock=False,
            l2_state=None,
            l2_workspace=None,
            l3_state=None,
            handoff_root=None,
            template_cfg={},
        )
        self.assertNotIn("allow_mock_verification_for_tests", live_l2.get("test_mode") or {})
        self.assertIs(live_l2["test_mode"].get("all_workers_mock"), False)

        mock_l2, _ = run_all.build_runtime_configs(
            fake_base,
            mock=True,
            l2_state=None,
            l2_workspace=None,
            l3_state=None,
            handoff_root=None,
            template_cfg={},
        )
        self.assertIs(mock_l2["test_mode"].get("allow_mock_verification_for_tests"), True)

    def test_resolve_allowed_handoff_dir_allows_configured_root_and_rejects_escape(self) -> None:
        base_dir = self.tmp / "base"
        base_dir.mkdir()
        allowed_root = self.tmp / "runtime_handoff"
        nested = allowed_root / "proj" / "v1.0.0"
        nested.mkdir(parents=True)
        extra_root = self.tmp / "extra_handoff"
        extra_nested = extra_root / "other"
        extra_nested.mkdir(parents=True)
        outside = self.tmp / "outside" / "secret"
        outside.mkdir(parents=True)

        rt = StandaloneExecutionRuntime(
            {
                "state_root": str(self.tmp / "exec_state"),
                "handoff_root": str(allowed_root),
                "server": {"allowed_handoff_roots": [str(extra_root)]},
            },
            base_dir=base_dir,
            force_mock=True,
        )
        self.addCleanup(rt.close)

        self.assertEqual(rt.resolve_allowed_handoff_dir(str(nested)), nested.resolve())
        self.assertEqual(rt.resolve_allowed_handoff_dir(str(extra_nested)), extra_nested.resolve())
        # 默认白名单内的 base_dir/handoff 相对路径同样放行
        default_handoff = base_dir / "handoff" / "demo"
        default_handoff.mkdir(parents=True)
        self.assertEqual(
            rt.resolve_allowed_handoff_dir("handoff/demo"),
            default_handoff.resolve(),
        )

        with self.assertRaises(OrchestratorError) as ctx:
            rt.resolve_allowed_handoff_dir(str(outside))
        self.assertEqual(ctx.exception.code, "ERR_PATH_NOT_ALLOWED")

        with self.assertRaises(OrchestratorError) as ctx_custom:
            rt.resolve_allowed_handoff_dir(
                str(outside),
                error_message="handoff_dir 超出允许的根目录范围。",
            )
        self.assertEqual(ctx_custom.exception.code, "ERR_PATH_NOT_ALLOWED")
        self.assertIn("超出允许", ctx_custom.exception.message)


if __name__ == "__main__":
    unittest.main()
