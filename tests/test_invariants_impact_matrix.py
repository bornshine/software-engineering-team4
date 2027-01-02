"""Item44/45 Wave 0：影响面矩阵检查脚本与 test_gate 软告警接入回归。"""

from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path

from tools import check_impact_matrix, test_gate

ROOT = Path(__file__).resolve().parents[1]


class ImpactMatrixTests(unittest.TestCase):
    def test_execution_plane_requires_tests_or_exemption(self) -> None:
        findings = check_impact_matrix.evaluate_impact(
            ["execution_plane/_service_review.py"], message=""
        )
        self.assertTrue(
            any(f.rule == "execution_plane_requires_tests_or_exemption" for f in findings),
            findings,
        )
        with_tests = check_impact_matrix.evaluate_impact(
            ["execution_plane/_service_review.py", "tests/test_some_change.py"], message=""
        )
        self.assertEqual(with_tests, [])
        exempt = check_impact_matrix.evaluate_impact(
            ["execution_plane/_service_review.py"], message="fix: refactor\nIMPACT_EXEMPT: pure rename"
        )
        self.assertEqual(exempt, [])

    def test_sensitive_files_require_engine_or_parity_tests(self) -> None:
        cases = [
            (
                "se_contracts/level2_qa.py",
                "tests/test_qa_grounding.py",
            ),
            (
                "se_contracts/templates/run_smoke_tests.mjs",
                "tests/test_engine_plugins_godot_html.py",
            ),
            (
                "plugins/engines/html5-web/plugin.py",
                "tests/test_engine_plugins_godot_html.py",
            ),
            (
                "engine_plugins/builtin/web_canvas_ts/plugin.py",
                "tests/test_invariants_registry_and_lint.py",
            ),
        ]
        for changed, test_path in cases:
            missing = check_impact_matrix.evaluate_impact([changed], message="")
            self.assertTrue(
                any(
                    f.rule == "sensitive_file_requires_engine_or_parity_tests"
                    and f.path == changed
                    for f in missing
                ),
                f"{changed} 未命中测试时应告警: {missing}",
            )
            hit = check_impact_matrix.evaluate_impact([changed, test_path], message="")
            self.assertFalse(
                any(
                    f.rule == "sensitive_file_requires_engine_or_parity_tests"
                    and f.path == changed
                    for f in hit
                ),
                f"{changed} + {test_path} 应命中清单: {hit}",
            )

    def test_cli_default_warn_only_and_strict_fails(self) -> None:
        script = ROOT / "tools" / "check_impact_matrix.py"
        soft = subprocess.run(
            [
                sys.executable,
                str(script),
                "--changed-files",
                "execution_plane/_service_review.py",
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        self.assertEqual(soft.returncode, 0, soft.stdout + soft.stderr)
        self.assertIn("WARN", soft.stdout + soft.stderr)
        strict = subprocess.run(
            [
                sys.executable,
                str(script),
                "--changed-files",
                "execution_plane/_service_review.py",
                "--strict",
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        self.assertEqual(strict.returncode, 1, strict.stdout + strict.stderr)
        ok = subprocess.run(
            [
                sys.executable,
                str(script),
                "--changed-files",
                "execution_plane/_service_review.py,tests/test_x.py",
                "--strict",
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)

    def test_test_gate_soft_check_is_wired_and_bounded(self) -> None:
        self.assertTrue(callable(getattr(test_gate, "run_impact_matrix_soft_check", None)))
        lines = test_gate.run_impact_matrix_soft_check(quiet=True, timeout=4.0)
        self.assertIsInstance(lines, list)
        self.assertLessEqual(len(lines), 200)


if __name__ == "__main__":
    unittest.main()
