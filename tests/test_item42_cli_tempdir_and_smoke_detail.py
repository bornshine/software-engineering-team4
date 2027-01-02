"""Item 42: fault-tolerant CLI temp-dir cleanup + wider smoke failure detail.

Covers:
1. ``safe_temp_dir`` / ``execution_plane.ai._safe_temp_dir`` never lets a
   transient Windows cleanup error (WinError 32) destroy a successful CLI result;
   the normal path still removes the directory completely.
2. ``web_canvas_ts_run_tests.mjs`` keeps >1200 chars of failing test output
   (head + tail incl. assertion) instead of truncating at 400 chars.
3. ``_format_smoke_failure_summary`` default/output keeps a >1200-char smoke
   failure assertion instead of cutting the JSON at ~627 chars.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from execution_plane import ai as exec_ai
from se_contracts.integration_workspace import _format_smoke_failure_summary
from se_contracts.state_owner import safe_temp_dir

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node.exe") or shutil.which("node") or ""
WEB_TS_RUNNER = ROOT / "se_contracts" / "templates" / "web_canvas_ts_run_tests.mjs"
HTML5_SMOKE = ROOT / "se_contracts" / "templates" / "run_smoke_tests.mjs"


class SafeTempDirCleanupTest(unittest.TestCase):
    def test_cleanup_winerror32_does_not_raise_or_drop_success_result(self) -> None:
        marker = "CLI_SUCCESS_PAYLOAD_KEEP_ME"
        with patch(
            "se_contracts.state_owner.shutil.rmtree",
            side_effect=PermissionError(13, "WinError 32: file in use"),
        ) as mocked:
            with self.assertLogs("se_contracts.state_owner", level="WARNING") as logs:
                with safe_temp_dir(prefix="se-item42-") as folder:
                    (Path(folder) / "out.txt").write_text(marker, encoding="utf-8")
                    result = {"ok": True, "payload": {"marker": marker}}
            # exiting the with block must be silent even when cleanup keeps failing
            self.assertEqual(result["payload"]["marker"], marker)
            self.assertEqual(mocked.call_count, 3)
            self.assertTrue(any("临时目录清理失败" in line for line in logs.output))

    def test_normal_path_removes_temp_dir(self) -> None:
        with safe_temp_dir(prefix="se-item42-normal-") as folder:
            path = Path(folder)
            self.assertTrue(path.is_dir())
            (path / "nested").mkdir()
            (path / "nested" / "a.txt").write_text("x", encoding="utf-8")
        self.assertFalse(Path(folder).exists())

    def test_execution_ai_uses_shared_fault_tolerant_temp_dir(self) -> None:
        self.assertIs(exec_ai._safe_temp_dir, safe_temp_dir)
        src = (ROOT / "execution_plane" / "ai.py").read_text(encoding="utf-8")
        self.assertIn('with _safe_temp_dir(prefix="se-exec-cli-") as folder:', src)
        self.assertNotIn('with TemporaryDirectory(prefix="se-exec-cli-") as folder:', src)


class SmokeFailureDetailWideningTest(unittest.TestCase):
    def test_templates_keep_long_failure_output_beyond_1200_chars(self) -> None:
        for path in (WEB_TS_RUNNER, HTML5_SMOKE):
            text = path.read_text(encoding="utf-8")
            self.assertIn("function clipTestOutput(text, limit = 2000)", text, path.name)
            self.assertIn("clipTestOutput(", text, path.name)
            self.assertNotIn('.trim().slice(0, 400)', text, path.name)

    def test_web_canvas_runner_emits_long_failing_stderr_tail(self) -> None:
        if not NODE:
            self.skipTest("node executable not available")
        with tempfile.TemporaryDirectory(prefix="se-item42-node-") as tmp:
            root = Path(tmp)
            (root / "tools").mkdir()
            (root / "tests" / "integration").mkdir(parents=True)
            shutil.copyfile(WEB_TS_RUNNER, root / "tools" / "run_tests.mjs")
            marker = "TAIL_ASSERTION_MARKER_ITEM42"
            (root / "tests" / "integration" / "fail.test.mjs").write_text(
                "const head = 'HEAD_' + 'A'.repeat(1800);\n"
                f"process.stderr.write(head + ' ' + '{marker}' + '\\n');\n"
                "process.exit(1);\n",
                encoding="utf-8",
            )
            proc = subprocess.run(
                [NODE, str(root / "tools" / "run_tests.mjs")],
                cwd=str(root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
            )
            self.assertEqual(proc.returncode, 1, proc.stderr)
            payload = json.loads(proc.stdout.strip().splitlines()[-1])
            self.assertFalse(payload["passed"])
            self.assertEqual(payload["tests_failed"], 1)
            detail = payload["errors"][0]
            self.assertGreater(len(detail), 1200, detail)
            self.assertIn(marker, detail)
            self.assertIn("HEAD_", detail)

    def test_smoke_summary_keeps_assertion_beyond_old_627_cut(self) -> None:
        marker = "TAIL_ASSERTION_MARKER_ITEM42"
        long_payload = {
            "passed": False,
            "engine": "web-canvas-ts",
            "tests_found": 3,
            "tests_run": 3,
            "tests_passed": 1,
            "tests_failed": 2,
            "test_results": [
                {"file": "tests/integration/a.test.mjs", "passed": False, "exit_code": 1}
            ],
            "errors": [
                "tests/integration/a.test.mjs: 测试执行失败 (exit=1) "
                + ("X" * 1500)
                + " AssertionError [ERR_ASSERTION]: '' !== 'READY' at a.test.mjs:32:8 "
                + marker
            ],
        }
        stdout = json.dumps(long_payload, ensure_ascii=False)
        summary = _format_smoke_failure_summary("smoke", 1, stdout, "", limit=4000)
        self.assertLessEqual(len(summary), 4000)
        self.assertGreater(len(summary), 1200)
        self.assertIn(marker, summary)
        self.assertIn("AssertionError [ERR_ASSERTION]", summary)
        # explicit small budget is still honored by callers that ask for it
        small = _format_smoke_failure_summary("smoke", 1, stdout, "", limit=900)
        self.assertLessEqual(len(small), 900)

    def test_default_smoke_summary_limit_is_4000(self) -> None:
        import inspect

        sig = inspect.signature(_format_smoke_failure_summary)
        self.assertEqual(sig.parameters["limit"].default, 4000)


if __name__ == "__main__":
    unittest.main()
