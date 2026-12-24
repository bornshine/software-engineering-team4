"""Tests confirming the legacy xiyou SYS rebuttal subsystem is cleanly isolated."""

from __future__ import annotations

import ast
import re
import subprocess
import sys
import unittest
from pathlib import Path

from se_contracts import _legacy_sys_rebuttal, level2_qa

REPO_ROOT = Path(__file__).resolve().parent.parent
LEGACY_MODULE_PATH = REPO_ROOT / "se_contracts" / "_legacy_sys_rebuttal.py"

REEXPORTED_SYMBOLS = (
    "SYS_REBUTTAL_TRANSITIONAL",
    "get_sys_rebuttal_metrics",
    "_SYS_REBUTTAL_METRIC",
    "_SYS_AGREED_INCREMENTS",
    "_SYS_AGREED_NUMBERS",
    "_SYS_CONCRETE_DEFECT_RE",
    "_SYS_DURATION_CLAIM_RE",
    "_SYS_NUMERIC_PROVENANCE_RE",
    "_SYS_COVERAGE_CLAIM_RE",
    "_SYS_DEPENDENT_CONCLUSION_RE",
    "_is_legacy_xiyou_sys_context",
    "_sys_artifact_facts",
    "_refute_sys_contract_claim",
)


class LegacySysRebuttalIsolationTest(unittest.TestCase):
    def test_standalone_import_does_not_import_level2_qa(self) -> None:
        source = LEGACY_MODULE_PATH.read_text(encoding="utf-8")
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotIn("level2_qa", alias.name)
            elif isinstance(node, ast.ImportFrom):
                self.assertNotIn("level2_qa", node.module or "")

        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import sys; "
                    "import se_contracts._legacy_sys_rebuttal as m; "
                    "assert 'se_contracts.level2_qa' not in sys.modules; "
                    "assert callable(m._refute_sys_contract_claim)"
                ),
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)

    def test_reexports_preserve_object_identity(self) -> None:
        for name in REEXPORTED_SYMBOLS:
            with self.subTest(symbol=name):
                self.assertIs(
                    getattr(level2_qa, name),
                    getattr(_legacy_sys_rebuttal, name),
                )

    def test_rule_implementation_digest_is_stable_sha256(self) -> None:
        digest1 = level2_qa.get_l2_rule_implementation_digest()
        digest2 = level2_qa.get_l2_rule_implementation_digest()
        self.assertRegex(digest1, re.compile(r"^[0-9a-f]{64}$"))
        self.assertEqual(digest1, digest2)

    def test_is_legacy_xiyou_sys_context_whitelist(self) -> None:
        generic_ctx = {
            "state_event_contract": {
                "states": [{"id": "score"}, {"id": "player_hp"}],
                "inputs": [{"id": "jump"}, {"id": "fire"}],
            },
            "requirement": {
                "exposed_state_ids": [{"id": "level_phase"}],
            },
        }
        self.assertFalse(_legacy_sys_rebuttal._is_legacy_xiyou_sys_context(generic_ctx))
        self.assertFalse(level2_qa._is_legacy_xiyou_sys_context(generic_ctx))

        door_ctx = {
            "state_event_contract": {
                "states": [{"id": "door_progress"}],
                "inputs": [{"id": "tap"}],
            }
        }
        self.assertTrue(_legacy_sys_rebuttal._is_legacy_xiyou_sys_context(door_ctx))

        se_drive_ctx = {
            "state_event_contract": {
                "states": [{"id": "phase"}],
                "inputs": [{"id": "se_drive"}],
            }
        }
        self.assertTrue(_legacy_sys_rebuttal._is_legacy_xiyou_sys_context(se_drive_ctx))

        exposed_ctx = {
            "requirement": {
                "exposed_state_ids": [{"id": "door_resistance"}],
            }
        }
        self.assertTrue(_legacy_sys_rebuttal._is_legacy_xiyou_sys_context(exposed_ctx))


if __name__ == "__main__":
    unittest.main()
