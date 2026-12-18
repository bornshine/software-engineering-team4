"""Write-scope hard guard: production artifacts are validated before landing.

Regression for SYS-001 live production, where the model wrote outside its
authorized scope (e.g. ``game/package.json`` and other whole-project files).
The batch must be rejected whole, before any file touches disk, with every
out-of-scope path named in the (retryable) error so it flows into the item
feedback / next attempt's ``previous_feedback`` instead of being silently
dropped or landing in the sandbox.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from execution_plane import materialize
from se_contracts.schemas import OrchestratorError

SCOPE = ["game/src/systems/sys-001/", "game/contracts/sys-001/"]


class WriteScopeGuardTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.context = {
            "writable_paths": list(SCOPE),
            "task_id": "SYS-001",
            "attempt": 2,
            "kind": "SYS",
        }

    def tearDown(self):
        self._tmp.cleanup()

    def landed_files(self) -> list[str]:
        return sorted(
            path.relative_to(self.root).as_posix()
            for path in self.root.rglob("*")
            if path.is_file()
        )

    def test_out_of_scope_batch_rejected_whole_nothing_lands(self):
        # In-scope files come first: previously they landed in the sandbox
        # before the out-of-scope entry was reached and rejected.
        files = [
            {"path": "game/src/systems/sys-001/curse_system.ts", "content": "export {};\n"},
            {"path": "game/package.json", "content": "{}\n"},
            {"path": "game/contracts/sys-001/save_schema.yaml", "content": "a: 1\n"},
            {"path": "contracts/root_schema.yaml", "content": "a: 1\n"},
            {"path": "game/src/replay_harness.ts", "content": "export {};\n"},
        ]
        with self.assertRaises(OrchestratorError) as raised:
            materialize({"files": files}, self.context, self.root)
        error = raised.exception
        self.assertEqual(error.code, "ERR_EXEC_AI_RESPONSE")
        self.assertEqual(error.details["reason"], "path_out_of_scope")
        self.assertTrue(error.details["write_scope_guard"])
        self.assertTrue(error.details["rejected_batch"])
        self.assertEqual(error.details["files_written"], 0)
        self.assertTrue(error.details["retryable"])
        # Every out-of-scope path is listed, in reported order -- not just
        # the first one the old interleaved check happened to hit.
        self.assertEqual(
            error.details["out_of_scope_paths"],
            ["game/package.json", "contracts/root_schema.yaml", "game/src/replay_harness.ts"],
        )
        for path in error.details["out_of_scope_paths"]:
            self.assertIn(path, error.message)
        for scope in SCOPE:
            self.assertIn(scope, error.message)
        # Whole batch rejected: not even the leading in-scope files landed,
        # and the out-of-scope files were not silently dropped to continue.
        self.assertEqual(self.landed_files(), [])

    def test_out_of_scope_first_entry_also_lands_nothing(self):
        files = [
            {"path": "game/package.json", "content": "{}\n"},
            {"path": "game/src/systems/sys-001/curse_system.ts", "content": "export {};\n"},
        ]
        with self.assertRaises(OrchestratorError):
            materialize({"files": files}, self.context, self.root)
        self.assertEqual(self.landed_files(), [])

    def test_scope_prefix_lookalike_is_out_of_scope(self):
        files = [
            {"path": "game/src/systems/sys-001-evil/pwn.ts", "content": "export {};\n"},
            {"path": "game/src/systems/sys-001/ok.ts", "content": "export {};\n"},
        ]
        with self.assertRaises(OrchestratorError) as raised:
            materialize({"files": files}, self.context, self.root)
        self.assertEqual(
            raised.exception.details["out_of_scope_paths"],
            ["game/src/systems/sys-001-evil/pwn.ts"],
        )
        self.assertEqual(self.landed_files(), [])

    def test_invalid_duplicate_and_out_of_scope_reported_in_one_batch(self):
        files = [
            {"path": "game/src/systems/sys-001/ok.ts", "content": "export {};\n"},
            {"path": "game/src/systems/sys-001/OK.ts", "content": "export {};\n"},
            {"path": "game/src/systems/sys-001/../../outside.ts", "content": "export {};\n"},
            {"path": "/abs/path.ts", "content": "export {};\n"},
            {"path": "game/package.json", "content": "{}\n"},
        ]
        with self.assertRaises(OrchestratorError) as raised:
            materialize({"files": files}, self.context, self.root)
        error = raised.exception
        self.assertEqual(error.details["reason"], "path_out_of_scope")
        self.assertEqual(error.details["out_of_scope_paths"], ["game/package.json"])
        reasons = {v["path"]: v["reason"] for v in error.details["violations"]}
        self.assertEqual(reasons["game/src/systems/sys-001/OK.ts"], "duplicate_path")
        self.assertIn(
            reasons["game/src/systems/sys-001/../../outside.ts"],
            {"invalid_path", "invalid_path_component"},
        )
        self.assertEqual(reasons["/abs/path.ts"], "invalid_path")
        self.assertEqual(self.landed_files(), [])

    def test_missing_or_empty_write_scope_fails_closed(self):
        for context in (
            {"task_id": "SYS-001", "attempt": 1},
            {"task_id": "SYS-001", "attempt": 1, "writable_paths": []},
        ):
            with self.subTest(context=context):
                with self.assertRaises(OrchestratorError) as raised:
                    materialize(
                        {"files": [{"path": "game/src/a.ts", "content": "export {};\n"}]},
                        context,
                        self.root,
                    )
                self.assertEqual(
                    raised.exception.details["out_of_scope_paths"], ["game/src/a.ts"]
                )
                self.assertEqual(self.landed_files(), [])

    def test_all_in_scope_batch_still_materializes(self):
        files = [
            {"path": "game/src/systems/sys-001/curse_system.ts", "content": "export {};\n"},
            {"path": "game/contracts/sys-001/save_schema.yaml", "content": "a: 1\n"},
        ]
        manifest = materialize({"files": files}, self.context, self.root)
        self.assertEqual([entry.path for entry in manifest.files], [f["path"] for f in files])
        self.assertEqual(
            self.landed_files(),
            ["game/contracts/sys-001/save_schema.yaml", "game/src/systems/sys-001/curse_system.ts"],
        )

    def test_rejection_reason_survives_feedback_truncation(self):
        # service._record_ai_failure turns a retryable ERR_EXEC_AI_RESPONSE
        # into item feedback as f"上次生成失败（{code}）：{message[:600]}",
        # replayed as previous_feedback on the next attempt.  A realistic
        # SYS-001 whole-project overreach must keep every offending path
        # inside that 600-char window so the model can fix them all at once.
        out_of_scope = [
            "game/package.json",
            "game/src/types.ts",
            "game/src/replay_harness.ts",
            "game/scripts/build.js",
            "game/scripts/test.js",
            "game/scripts/replay.js",
            "contracts/save_schema.yaml",
            "README.md",
        ]
        files = [{"path": "game/src/systems/sys-001/curse_system.ts", "content": "export {};\n"}]
        files += [{"path": path, "content": "x\n"} for path in out_of_scope]
        with self.assertRaises(OrchestratorError) as raised:
            materialize({"files": files}, self.context, self.root)
        error = raised.exception
        feedback_note = f"上次生成失败（{error.code}）：{error.message[:600]}"
        for path in out_of_scope:
            self.assertIn(path, feedback_note)
        self.assertIn(SCOPE[0], feedback_note)


if __name__ == "__main__":
    unittest.main()
