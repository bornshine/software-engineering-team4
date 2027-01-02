"""Item 44 Scheme B follow-up regression tests.

Covers:
- Generic failed-file extraction from build/smoke output (Node stack/JSON,
  pytest, Godot, TS, Windows paths) mapped onto candidate artifact files, with
  fail-safe empty lists for unknown/ambiguous/non-candidate paths.
- Sanitization of platform-internal verify/preflight worktree paths before
  feedback reaches producers.
- INTEG.BUILD.SMOKE preflight check exposes mapped ``files``/``target_files``
  for R-03 local repair; unknown failures stay ``not_localized``.
- Previous rejected candidate rework context: complete failed-file content,
  budgeted full files, diff summary against the previous round/baseline, and
  prompt guidance that distinguishes full files from truncated excerpts.
"""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from execution_plane.ai import Model, Producer
from execution_plane.integ_runtime import WRITE_SCOPE, produce_rules_for
from execution_plane.repair import localize_repair_scope
from execution_plane.service import ExecutionService
from execution_plane.total_merger import TotalMerger
from execution_plane.total_verify import (
    PREFLIGHT_BUILD_SMOKE_CHECK_ID,
    extract_failed_candidate_files,
    match_failed_candidate_path,
    sanitize_internal_build_paths,
)
from execution_plane._service_produce import (
    _build_previous_rejected_candidate_context,
    _sanitize_feedback_for_prompt,
)
from tests.test_integ_runtime import INTEG, PROJECT, _runtime
from tests.test_item34_integ_prompt_and_ref_budget import _params
from tests.test_item44_scheme_b_terminal_timing_and_preflight import (
    _PreflightFixtureMixin,
)

REL_TEST = "game/tests/integration/runtime_integration.test.mjs"
REL_REG = "game/src/modules/contract_registry.js"
REL_CORE = "game/src/modules/runtime_core.js"
REL_MAIN = "game/src/main.js"
REL_INDEX = "game/index.html"


def _manifest_file(path: str, text: str) -> dict:
    return {
        "path": path,
        "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "text": text,
    }


class FailedCandidatePathExtractionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.candidates = [
            REL_TEST,
            REL_REG,
            REL_CORE,
            "game/src/main.js",
            "game/index.html",
            "game/scripts/main.gd",
            "game/src/main.ts",
            "game/tests/test_x.py",
            "game/a/foo.js",
            "game/b/foo.js",
        ]

    def test_node_absolute_stack_and_relative_json_map_to_candidate(self) -> None:
        stack = (
            "AssertionError [ERR_ASSERTION]: Repeated game-start clicks must reach "
            "a declared terminal state within 64 clicks\n"
            "    at file:///C:/Users/x/work/.execution_plane/total_integration/"
            "proj/v1/repo/verify_worktrees/integ-preflight-abc12/candidate/"
            "game/tests/integration/runtime_integration.test.mjs:107:8\n"
            "    at ModuleJob.run (node:internal/modules/esm/module_job:437:25)\n"
            "    at async node:internal/modules/run_main:107:5\n"
        )
        self.assertEqual(extract_failed_candidate_files(stack, self.candidates), [REL_TEST])
        payload = json.dumps({
            "passed": False,
            "test_results": [
                {"file": "tests/replay.test.mjs", "passed": True},
                {
                    "file": "tests/integration/runtime_integration.test.mjs",
                    "passed": False,
                },
            ],
        })
        self.assertEqual(extract_failed_candidate_files(payload, self.candidates), [REL_TEST])

    def test_pytest_godot_ts_windows_and_unique_basename_formats(self) -> None:
        pytest_output = (
            "FAILED tests/test_x.py::test_feature - AssertionError: boom\n"
            '  File "/tmp/work/candidate/game/tests/test_x.py", line 12, in <module>\n'
            "E       assert 1 == 2\n"
        )
        self.assertEqual(
            extract_failed_candidate_files(pytest_output, self.candidates),
            ["game/tests/test_x.py"],
        )
        godot_output = "res://scripts/main.gd:12 - Parse Error: boom"
        self.assertEqual(
            extract_failed_candidate_files(godot_output, self.candidates),
            ["game/scripts/main.gd"],
        )
        ts_output = "src/main.ts(12,3): error TS2322: Type mismatch"
        self.assertEqual(
            extract_failed_candidate_files(ts_output, self.candidates),
            ["game/src/main.ts"],
        )
        win_output = r"at C:\work\candidate\game\src\main.js:10:2"
        self.assertEqual(
            extract_failed_candidate_files(win_output, self.candidates),
            ["game/src/main.js"],
        )
        bare_output = "Assertion at runtime_integration.test.mjs:107:8"
        self.assertEqual(
            extract_failed_candidate_files(bare_output, self.candidates),
            [REL_TEST],
        )

    def test_unknown_ambiguous_non_candidate_and_suffix_paths_fail_safe(self) -> None:
        self.assertEqual(
            extract_failed_candidate_files(
                "FAILED tests/replay.test.mjs\n"
                "at node:internal/modules/run_main:107\n"
                "at game/src/systems/sys-001/sys-001_system.json:1\n",
                ["game/src/main.js", REL_TEST],
            ),
            [],
        )
        # Ambiguous basename must not be guessed.
        self.assertEqual(
            extract_failed_candidate_files("at foo.js:10", self.candidates),
            [],
        )
        self.assertEqual(
            extract_failed_candidate_files("at game/a/foo.js:10", self.candidates),
            ["game/a/foo.js"],
        )
        # .bak/.new suffixes are distinct files and must not map to the base path.
        self.assertEqual(
            extract_failed_candidate_files(
                "at game/src/main.js.bak:1 and game/src/main.js.new:2",
                self.candidates,
            ),
            [],
        )
        self.assertIsNone(match_failed_candidate_path("notes.txt", self.candidates))
        self.assertIsNone(match_failed_candidate_path("", self.candidates))


class SanitizeInternalPathsTests(unittest.TestCase):
    def test_sanitize_internal_build_paths_strips_workdir_and_preflight_roots(self) -> None:
        wd = Path("C:/work/proj/verify_worktrees/integ-preflight-xyz/candidate")
        text = (
            "AssertionError at file:///C:/work/proj/verify_worktrees/"
            f"integ-preflight-xyz/candidate/game/tests/integration/"
            "runtime_integration.test.mjs:107:8"
        )
        out = sanitize_internal_build_paths(text, wd)
        self.assertNotIn("verify_worktrees", out)
        self.assertNotIn("integ-preflight-", out)
        self.assertIn("game/tests/integration/runtime_integration.test.mjs", out)

    def test_feedback_prompt_copy_is_sanitized_without_touching_relative_paths(self) -> None:
        raw = [
            f"INTEG 联调期 build+smoke 预检失败：smoke exit=1 at file:///C:/w/"
            f".execution_plane/total_integration/proj/v1/repo/verify_worktrees/"
            f"integ-preflight-abc/candidate/{REL_TEST}:107:8",
            {
                "source": "INTEG.BUILD.SMOKE.v1",
                "reason": (
                    "failed at /tmp/.execution_plane/total_integration/proj/v1/"
                    f"repo/verify_worktrees/integ-preflight-def/candidate/{REL_REG}:9:1"
                ),
            },
        ]
        cleaned = _sanitize_feedback_for_prompt(raw)
        blob = json.dumps(cleaned, ensure_ascii=False)
        self.assertNotIn("verify_worktrees", blob)
        self.assertNotIn("integ-preflight-", blob)
        self.assertNotIn(".execution_plane", blob)
        self.assertIn(REL_TEST, blob)
        self.assertIn(REL_REG, blob)
        self.assertIsInstance(cleaned[1], dict)
        self.assertEqual(cleaned[1]["source"], "INTEG.BUILD.SMOKE.v1")


class PreviousRejectedCandidateContextTests(unittest.TestCase):
    def _versions(self):
        core = "export function drive() { return 'ok'; }\n" * 3
        test_new = "import assert from 'node:assert/strict';\n" * 10 + "assert.ok(true);\n"
        reg_old = "export const CHANGE_MARKER = 'old';\n" + "// filler\n" * 500
        reg_new = "export const CHANGE_MARKER = 'new';\n" + "// filler\n" * 500
        main_new = "export const main = 1;\n" * 5
        index_new = "<html><body>game</body></html>\n" * 5
        prior = {
            "version": 1,
            "sha256": "prior-sha",
            "generation": 0,
            "files": [
                _manifest_file(REL_CORE, core),
                _manifest_file(REL_TEST, test_new),
                _manifest_file(REL_REG, reg_old),
                _manifest_file(REL_MAIN, main_new),
                _manifest_file(REL_INDEX, index_new),
            ],
        }
        prev = {
            "version": 2,
            "sha256": "prev-sha",
            "generation": 1,
            "files": [
                _manifest_file(REL_CORE, core),
                _manifest_file(REL_TEST, test_new),
                _manifest_file(REL_REG, reg_new),
                _manifest_file(REL_MAIN, main_new),
                _manifest_file(REL_INDEX, index_new),
            ],
        }
        prev["checks"] = [{
            "check_id": PREFLIGHT_BUILD_SMOKE_CHECK_ID,
            "result": "FAIL",
            "detail": (
                "INTEG 联调期 build+smoke 预检失败：AssertionError at file:///C:/w/"
                ".execution_plane/total_integration/proj/v1/repo/verify_worktrees/"
                f"integ-preflight-abc/candidate/{REL_TEST}:107:8"
            ),
            "evidence": {"failed_files": [], "error": "AssertionError"},
        }]
        return prev, prior

    def test_full_context_prioritizes_failed_file_and_includes_full_content_and_diff(self) -> None:
        prev, prior = self._versions()
        all_paths = [f["path"] for f in prev["files"]]
        ctx = _build_previous_rejected_candidate_context(
            prev, prior, [], sorted(all_paths),
            full_budget=120000, diff_budget=12000,
        )
        self.assertIsNotNone(ctx)
        self.assertEqual(ctx["failed_files"], [REL_TEST])
        self.assertEqual(ctx["version"], 2)
        full_by_path = {entry["path"]: entry["text"] for entry in ctx["full_files"]}
        self.assertEqual(set(full_by_path), set(all_paths))
        # Implementation file far larger than the old 3200-char aux truncation is now complete.
        self.assertEqual(full_by_path[REL_REG], prev["files"][2]["text"])
        self.assertGreater(len(full_by_path[REL_REG]), 3200)
        summary = {entry["path"]: entry for entry in ctx["files"]}
        self.assertTrue(summary[REL_TEST]["failed"])
        self.assertEqual(summary[REL_TEST]["included"], "full")
        diff = ctx["diff_summary"]
        self.assertEqual(diff["base"], "previous_version")
        self.assertEqual(diff["previous_version"], 1)
        self.assertEqual(diff["changed_paths"], [REL_REG])
        self.assertIn("CHANGE_MARKER", diff["diff"])
        self.assertIn("'new'", diff["diff"])
        self.assertIn(REL_CORE, diff["unchanged_paths"])
        self.assertFalse(diff["truncated"])
        blob = json.dumps(ctx, ensure_ascii=False)
        self.assertNotIn("verify_worktrees", blob)
        self.assertNotIn("integ-preflight-", blob)

    def test_small_budget_keeps_failed_file_full_and_summarizes_omitted_files(self) -> None:
        prev, prior = self._versions()
        all_paths = [f["path"] for f in prev["files"]]
        ctx = _build_previous_rejected_candidate_context(
            prev, prior, ["check game/src/modules/contract_registry.js"], sorted(all_paths),
            full_budget=100, diff_budget=260,
        )
        self.assertEqual(ctx["failed_files"], [REL_TEST])
        full_by_path = {entry["path"]: entry["text"] for entry in ctx["full_files"]}
        # Failed file stays complete even when it alone exceeds the budget.
        self.assertIn(REL_TEST, full_by_path)
        self.assertEqual(full_by_path[REL_TEST], prev["files"][1]["text"])
        summary = {entry["path"]: entry for entry in ctx["files"]}
        self.assertEqual(summary[REL_TEST]["included"], "full")
        self.assertEqual(summary[REL_REG]["included"], "omitted")
        self.assertTrue(summary[REL_REG]["mentioned"])
        diff = ctx["diff_summary"]
        self.assertEqual(diff["changed_paths"], [REL_REG])
        self.assertLessEqual(len(diff["diff"]), 260)
        self.assertTrue(diff["truncated"])
        self.assertIn("CHANGE_MARKER", diff["diff"])

    def test_first_rework_falls_back_to_total_head_diff(self) -> None:
        with tempfile.TemporaryDirectory(prefix="item44-base-repo-") as tmp:
            repo = Path(tmp)
            (repo / "game" / "src").mkdir(parents=True)
            (repo / "game" / "src" / "main.js").write_text(
                "export const main = 0;\n", encoding="utf-8"
            )
            prev = {
                "version": 1,
                "sha256": "prev-sha",
                "files": [
                    _manifest_file(REL_MAIN, "export const main = 1;\n"),
                    _manifest_file(REL_CORE, "export const core = true;\n"),
                ],
            }
            ctx = _build_previous_rejected_candidate_context(
                prev, None, [], [REL_MAIN, REL_CORE],
                base_repo=repo, base_ref="head123",
            )
        self.assertEqual(ctx["diff_summary"]["base"], "total_head")
        self.assertEqual(ctx["diff_summary"]["base_commit"], "head123")
        self.assertEqual(
            ctx["diff_summary"]["changed_paths"], sorted([REL_CORE, REL_MAIN])
        )
        self.assertIn("export const main = 1;", ctx["diff_summary"]["diff"])
        self.assertEqual(ctx["full_files"][0]["path"], REL_MAIN)


class ReworkPromptContextTests(unittest.TestCase):
    def test_incremental_prompt_points_at_full_previous_candidate_context(self) -> None:
        for engine in ("html5-web", "godot4-2d"):
            rules = produce_rules_for(_params(engine), incremental_rework=True)
            for needle in (
                "返工增量修补模式",
                "previous_rejected_candidate",
                "failed_files",
                "full_files",
                "diff_summary",
                "truncated=true",
                "严禁整包重抄",
                'source="previous_rejected_version"',
                "delete_paths",
                "平台自动原样保留合并",
            ):
                self.assertIn(needle, rules, (engine, needle))
            for forbidden in (
                "整包替换",
                "完整重交全部必备文件",
                "漏交即删除",
                "未提及文件逐字保留重交",
                "逐字保留重交",
            ):
                self.assertNotIn(forbidden, rules, (engine, forbidden))


class IntegProduceReworkContextWiringTests(unittest.TestCase):
    def test_integ_produce_passes_full_previous_candidate_and_sanitized_feedback(self) -> None:
        with tempfile.TemporaryDirectory(prefix="item44-rework-wiring-") as tmp:
            rt = _runtime(Path(tmp) / "state")
            svc = rt.service
            svc.repair_policy = {"enabled": False}
            session = rt._sessions[PROJECT]
            bundle = rt._bundles[PROJECT]

            runtime_test_header = (
                "import fs from 'node:fs';\n"
                "JSON.parse(fs.readFileSync('game/src/systems/sys-001/sys-001_system.json','utf8'));\n"
                "JSON.parse(fs.readFileSync('game/src/systems/sys-002/sys-002_system.json','utf8'));\n"
            )
            core_text = "// core\n" + "export const core = 1;\n" * 220
            reg_old = "// registry old\n" + "export const reg = 0;\n" * 220
            reg_new = "// registry new\n" + "export const reg = 1;\n" * 220
            main_text = "import { createRuntime } from './platform/rule_runtime.mjs';\n" + "// main\n" * 80
            index_text = '<script type="module" src="./src/main.js"></script>\n' + "<div></div>\n" * 40
            test_text = runtime_test_header + "// test\n" * 60
            dom_text = "// dom smoke\n" + "// dom\n" * 40
            prior_files = [
                _manifest_file(REL_CORE, core_text),
                _manifest_file(REL_REG, reg_old),
                _manifest_file(REL_MAIN, main_text),
                _manifest_file(REL_INDEX, index_text),
                _manifest_file(REL_TEST, test_text),
                _manifest_file("game/tests/integration/main_dom_smoke.test.mjs", dom_text),
            ]
            prev_files = [
                _manifest_file(REL_CORE, core_text),
                _manifest_file(REL_REG, reg_new),
                _manifest_file(REL_MAIN, main_text),
                _manifest_file(REL_INDEX, index_text),
                _manifest_file(REL_TEST, test_text),
                _manifest_file("game/tests/integration/main_dom_smoke.test.mjs", dom_text),
            ]
            abs_detail = (
                "INTEG 联调期 build+smoke 预检失败：smoke exit=1: AssertionError "
                "[ERR_ASSERTION]: Repeated game-start clicks must reach a declared "
                "terminal state within 64 clicks\n at file:///C:/Users/x/"
                ".execution_plane/total_integration/proj/v1/repo/verify_worktrees/"
                f"integ-preflight-live/candidate/{REL_TEST}:107:8"
            )
            item = {
                "task_id": "INTEG-RUNTIME",
                "source_task_id": "INTEG-RUNTIME",
                "derived": False,
                "depends_on": [],
                "write_scope": list(WRITE_SCOPE),
                "feedback": ["请修复预检失败"],
                "guidance_notes": [],
                "versions": [
                    {"version": 1, "sha256": "v1", "generation": 0,
                     "files": prior_files, "checks": []},
                    {
                        "version": 2,
                        "sha256": "v2",
                        "generation": 1,
                        "files": prev_files,
                        "checks": [{
                            "check_id": PREFLIGHT_BUILD_SMOKE_CHECK_ID,
                            "result": "FAIL",
                            "detail": abs_detail,
                            "evidence": {"failed_files": [], "error": "AssertionError"},
                        }],
                    },
                ],
            }

            class _CaptureCalls:
                last_model_used = "fake"
                last_served_model = "fake"
                last_used_fallback = False

                def __init__(self):
                    self.instructions = []
                    self.contexts = []

                def call(self, agent, instructions, ctx):
                    self.instructions.append(instructions)
                    self.contexts.append(json.loads(json.dumps(ctx, default=str)))
                    return {"files": [{"path": REL_TEST, "content": test_text}]}

                def note(self, text):
                    return str(text or "")

            calls = _CaptureCalls()
            agent = Producer(
                id="sys-1",
                discipline="system",
                provider="magpie",
                model="auto/deepseek-v4.1-flash",
                adapter="api",
            )
            reviewer = Model(provider="mock", model="mock", adapter="mock")
            svc._produce(
                session,
                bundle,
                {"group_id": INTEG, "items": {}},
                item,
                {"per_attempt_call_cap": 10},
                agent=agent,
                reviewer=reviewer,
                calls=calls,
                review_lock=None,
            )
            self.assertTrue(calls.contexts)
            captured = calls.contexts[0]
            prev_ctx = captured.get("previous_rejected_candidate")
            self.assertIsNotNone(prev_ctx)
            self.assertEqual(prev_ctx["failed_files"], [REL_TEST])
            full_by_path = {e["path"]: e["text"] for e in prev_ctx["full_files"]}
            self.assertEqual(full_by_path[REL_REG], reg_new)
            self.assertEqual(full_by_path[REL_TEST], test_text)
            self.assertEqual(prev_ctx["diff_summary"]["changed_paths"], [REL_REG])
            self.assertIn("registry new", prev_ctx["diff_summary"]["diff"])
            prompt_fb = json.dumps(captured.get("previous_feedback"), ensure_ascii=False)
            self.assertNotIn("verify_worktrees", prompt_fb)
            self.assertNotIn("integ-preflight-", prompt_fb)
            self.assertNotIn(".execution_plane", prompt_fb)
            self.assertIn(REL_TEST, prompt_fb)
            self.assertIn("previous_rejected_candidate", calls.instructions[0])


class PreflightFailureLocalizationTests(_PreflightFixtureMixin, unittest.TestCase):
    def _install_smoke_probe(self, script: str) -> None:
        (self.repo / "tools" / "smoke_probe.py").write_text(script, encoding="utf-8")
        self.git._run_git(["add", "-A"])
        self.git._run_git(["commit", "-m", "update smoke probe"])

    def _node_style_probe(self, stack_rel: str = REL_TEST) -> str:
        return (
            "from pathlib import Path\n"
            "import json, sys\n"
            f"p = Path({stack_rel!r}).resolve()\n"
            "payload = {\n"
            "  'passed': False, 'engine': 'web-canvas-ts',\n"
            "  'tests_found': 3, 'tests_run': 3, 'tests_failed': 1,\n"
            "  'test_results': [\n"
            "    {'file': 'tests/replay.test.mjs', 'passed': True},\n"
            "    {'file': 'tests/integration/runtime_integration.test.mjs', 'passed': False},\n"
            "  ],\n"
            "  'errors': [\n"
            "    'tests/integration/runtime_integration.test.mjs: 测试执行失败 (exit=1) "
            "AssertionError [ERR_ASSERTION]: Repeated game-start clicks must reach a "
            "declared terminal state within 64 clicks at file:///' + p.as_posix() + ':107:8'\n"
            "  ],\n"
            "}\n"
            "print(json.dumps(payload, ensure_ascii=False))\n"
            "sys.exit(4)\n"
        )

    def test_smoke_failure_output_maps_to_candidate_file_and_local_repair_scope(self) -> None:
        self._install_smoke_probe(self._node_style_probe())
        result = self._run_preflight("SMOKE_FAIL")
        self.assertIsNotNone(result)
        check = result["check"]
        self.assertEqual(check["result"], "FAIL")
        self.assertEqual(check["files"], [REL_TEST])
        self.assertEqual(check["target_files"], [REL_TEST])
        evidence = check["evidence"]
        self.assertEqual(evidence["failed_files"], [REL_TEST])
        self.assertEqual(evidence["files"], [REL_TEST])
        self.assertEqual(evidence["target_files"], [REL_TEST])
        detail = check["detail"]
        self.assertNotIn("verify_worktrees", detail)
        self.assertNotIn("integ-preflight-", detail)
        self.assertNotIn(".execution_plane", detail)
        self.assertIn(REL_TEST, detail)

        files = self._artifact("SMOKE_FAIL")["files"]
        localized = localize_repair_scope(files, [check], [])
        self.assertIsNone(localized["stop_reason"])
        self.assertEqual(localized["authorized_files"], [REL_TEST])
        self.assertEqual(localized["failed_checks"][0]["files"], [REL_TEST])
        self.assertNotIn("not_localized", json.dumps(localized, ensure_ascii=False))

    def test_unknown_smoke_failure_keeps_empty_files_and_not_localized(self) -> None:
        script = (
            "import sys\n"
            "print('AssertionError: unknown failure FAILED tests/replay.test.mjs')\n"
            "print('    at node:internal/modules/run_main:107:5')\n"
            "print('    at game/src/systems/sys-001/sys-001_system.json:1:1')\n"
            "sys.exit(4)\n"
        )
        self._install_smoke_probe(script)
        result = self._run_preflight("SMOKE_FAIL")
        check = result["check"]
        self.assertEqual(check["result"], "FAIL")
        self.assertEqual(check["files"], [])
        self.assertEqual(check["target_files"], [])
        self.assertEqual(check["evidence"]["failed_files"], [])
        files = self._artifact("SMOKE_FAIL")["files"]
        localized = localize_repair_scope(files, [check], [])
        self.assertEqual(localized["stop_reason"], "not_localized")
        self.assertEqual(localized["authorized_files"], [])

    def test_service_preflight_wrapper_maps_raw_and_falls_back_to_failure_text(self) -> None:
        merger = TotalMerger(self.state_root)
        service = ExecutionService(self.state_root, total_merger=merger, force_mock=False)
        files = self._artifact("PASS")["files"]
        item = {
            "task_id": "INTEG-RUNTIME",
            "write_scope": self.group_entry["item_policies"]["INTEG-RUNTIME"]["write_scope"],
            "versions": [],
        }
        abs_detail = (
            "INTEG 联调期 build+smoke 预检失败：AssertionError at file:///C:/w/"
            ".execution_plane/total_integration/proj/v1/repo/verify_worktrees/"
            f"integ-preflight-zzz/candidate/{REL_TEST}:107:8"
        )
        raw_check = {
            "check_id": PREFLIGHT_BUILD_SMOKE_CHECK_ID,
            "result": "FAIL",
            "detail": abs_detail,
            "evidence": {"failed_files": [], "error": abs_detail, "files": []},
            "files": [],
            "target_files": [],
        }
        with patch(
            "execution_plane.total_verify.run_integ_preflight_build_smoke",
            return_value={
                "ok": False,
                "check": raw_check,
                "build_smoke": None,
                "log_path": None,
                "base": "base",
            },
        ):
            mapped = service._integ_preflight_build_smoke_check(
                self.session, None, self.group_entry, item, None, 1, files
            )
        self.assertEqual(mapped["result"], "FAIL")
        self.assertEqual(mapped["files"], [REL_TEST])
        self.assertEqual(mapped["target_files"], [REL_TEST])
        self.assertEqual(mapped["evidence"]["files"], [REL_TEST])
        self.assertEqual(mapped["evidence"]["failed_files"], [REL_TEST])
        self.assertEqual(mapped["evidence"]["target_files"], [REL_TEST])

        unknown_detail = "INTEG 联调期 build+smoke 预检失败：AssertionError at tests/unknown.test.mjs:1"
        raw_unknown = {
            "check_id": PREFLIGHT_BUILD_SMOKE_CHECK_ID,
            "result": "FAIL",
            "detail": unknown_detail,
            "evidence": {"error": unknown_detail},
            "files": [],
            "target_files": [],
        }
        with patch(
            "execution_plane.total_verify.run_integ_preflight_build_smoke",
            return_value={
                "ok": False,
                "check": raw_unknown,
                "build_smoke": None,
                "log_path": None,
                "base": "base",
            },
        ):
            unknown = service._integ_preflight_build_smoke_check(
                self.session, None, self.group_entry, item, None, 1, files
            )
        self.assertEqual(unknown["result"], "FAIL")
        self.assertEqual(unknown["files"], [])
        self.assertEqual(unknown["target_files"], [])
        localized = localize_repair_scope(files, [unknown], [])
        self.assertEqual(localized["stop_reason"], "not_localized")


class RepairLocalizationBehaviorTests(unittest.TestCase):
    def _files(self) -> list:
        return [
            {"path": REL_TEST, "sha256": "a" * 64},
            {"path": REL_MAIN, "sha256": "b" * 64},
        ]

    def test_absolute_stack_text_fallback_matches_candidate_slash_path(self) -> None:
        detail = (
            "AssertionError at file:///C:/repo/.execution_plane/total_integration/"
            "proj/v1/repo/verify_worktrees/integ-preflight-abc/candidate/"
            f"{REL_TEST}:107:8; noise game/tests/integration/"
            "runtime_integration.test.mjs.bak and game/styles.css.new"
        )
        checks = [{"check_id": "AI.REVIEW.v1", "result": "FAIL", "detail": detail}]
        out = localize_repair_scope(self._files(), checks, [])
        self.assertIsNone(out["stop_reason"])
        self.assertEqual(out["authorized_files"], [REL_TEST])
        self.assertEqual(out["failed_checks"][0]["files"], [REL_TEST])

    def test_structured_target_files_authorize_only_existing_candidate(self) -> None:
        checks = [{
            "check_id": PREFLIGHT_BUILD_SMOKE_CHECK_ID,
            "result": "FAIL",
            "detail": f"preflight failed at {REL_TEST}:107",
            "files": [REL_TEST],
            "target_files": [REL_TEST],
            "evidence": {"failed_files": [REL_TEST], "target_files": [REL_TEST]},
        }]
        out = localize_repair_scope(self._files(), checks, [])
        self.assertIsNone(out["stop_reason"])
        self.assertEqual(out["authorized_files"], [REL_TEST])

        read_only_check = [{
            "check_id": PREFLIGHT_BUILD_SMOKE_CHECK_ID,
            "result": "FAIL",
            "detail": "preflight failed",
            "target_files": ["game/src/systems/sys-001/sys-001_system.json"],
            "evidence": {"target_files": ["game/src/systems/sys-001/sys-001_system.json"]},
        }]
        ro = localize_repair_scope(self._files(), read_only_check, [])
        self.assertEqual(ro["stop_reason"], "not_localized")
        self.assertEqual(ro["authorized_files"], [])


if __name__ == "__main__":
    unittest.main()
