"""Regression tests for INTEG-RUNTIME contract guidance, incremental rework patching,
reasoning-char runaway guard, fast-fail truncation retries, and synthetic-task log hygiene.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from se_contracts.budget import BudgetGuard
from se_contracts.schemas import OrchestratorError

from execution_plane.ai import (
    Calls,
    DEFAULT_REASONING_GUARD_CHARS,
    Model,
    Producer,
    default_reasoning_guard_chars,
)
from execution_plane.integ_runtime import (
    PRODUCE_RULES,
    collect_reference,
    produce_rules_for,
)
from tests.test_execution_ai import SseResponse, reasoning_line


class TestIntegContractGuidanceAndReference(unittest.TestCase):
    def test_produce_rules_specify_exact_rule_runtime_api_contract(self) -> None:
        html_rules = produce_rules_for({
            "engine": "html5-web",
            "engine_family": "html",
            "engine_plugin_id": "html5-web",
            "system_req_ids": ["SYS-001"],
            "event_ids": ["EVT_ROUND_START"],
            "write_scope": ["game/src/main.js", "game/src/modules/"],
            "required_files": [
                "game/src/main.js",
                "game/index.html",
                "game/tests/integration/runtime_integration.test.mjs",
                "game/tests/integration/main_dom_smoke.test.mjs",
            ],
        })
        for rules in (PRODUCE_RULES, html_rules):
            self.assertIn("canonInput(str)", rules)
            self.assertIn("[object Object]", rules)
            self.assertIn("emitted", rules)
            self.assertIn("rt.tick(state, dtMs)", rules)
            self.assertIn("stepFrame", rules)

    def test_collect_reference_includes_readonly_rule_runtime(self) -> None:
        with tempfile.TemporaryDirectory(prefix="se-ref-rr-") as tmp:
            repo = Path(tmp)
            (repo / "game/src/platform").mkdir(parents=True)
            (repo / "game/src/platform/rule_runtime.mjs").write_text(
                "export function canonInput(v) { return String(v); }\n"
                "export function createRuntime(spec) { return {}; }\n",
                encoding="utf-8",
            )
            (repo / "game/src/main.js").write_text("console.log('hi');\n", encoding="utf-8")
            ref = collect_reference(repo, "abc123", engine="html5-web")
            by_path = {f["path"]: f for f in ref["files"]}
            self.assertIn("game/src/platform/rule_runtime.mjs", by_path)
            self.assertNotIn("write_domain", by_path["game/src/platform/rule_runtime.mjs"])
            self.assertIn("canonInput", by_path["game/src/platform/rule_runtime.mjs"]["text_excerpt"])

    def test_collect_reference_includes_readonly_godot_rule_runtime(self) -> None:
        with tempfile.TemporaryDirectory(prefix="se-ref-gd-") as tmp:
            repo = Path(tmp)
            (repo / "game/tools").mkdir(parents=True)
            (repo / "game/tools/rule_runtime.gd").write_text(
                "func create_runtime(spec):\n\treturn null\n",
                encoding="utf-8",
            )
            (repo / "game/src").mkdir(parents=True)
            (repo / "game/src/main.gd").write_text("extends Node\n", encoding="utf-8")
            ref = collect_reference(repo, "abc123", engine="godot4-2d")
            by_path = {f["path"]: f for f in ref["files"]}
            self.assertIn("game/tools/rule_runtime.gd", by_path)
            self.assertNotIn("write_domain", by_path["game/tools/rule_runtime.gd"])


class TestReasoningCharGuardAndFastFail(unittest.TestCase):
    def test_default_reasoning_guard_chars_and_zero_disable(self) -> None:
        self.assertEqual(DEFAULT_REASONING_GUARD_CHARS, 36000)
        with patch.dict(os.environ, {"SE_EXEC_AI_REASONING_GUARD_CHARS": ""}):
            self.assertEqual(default_reasoning_guard_chars(), 36000)
        with patch.dict(os.environ, {"SE_EXEC_AI_REASONING_GUARD_CHARS": "0"}):
            self.assertEqual(default_reasoning_guard_chars(), 0)
        with patch.dict(os.environ, {"SE_EXEC_AI_REASONING_GUARD_CHARS": "12000"}):
            self.assertEqual(default_reasoning_guard_chars(), 12000)

    def test_reasoning_chars_guard_aborts_runaway_and_caps_retry_to_once(self) -> None:
        # Even with max_attempts=3, runaway reasoning hitting char guard retries at most once
        # (2 calls total, not 3), allowing fast auto-failover to another model.
        big_chunk = reasoning_line("r" * 4000)
        sse_lines = [big_chunk for _ in range(12)] + [b"data: [DONE]\n"]
        opener = Mock()
        opener.open.side_effect = [SseResponse(list(sse_lines)) for _ in range(3)]
        client = Calls(BudgetGuard({}), opener=opener)
        spec = Model(
            provider="magpie",
            model="auto/kimi-k3",
            api_base="http://127.0.0.1:3425/v1",
            max_attempts=3,
        )
        with patch.dict(os.environ, {"SE_EXEC_AI_REASONING_GUARD_CHARS": "20000"}):
            with self.assertRaises(OrchestratorError) as raised:
                client.call(spec, "Return JSON.", {})
        self.assertEqual(raised.exception.code, "ERR_EXEC_AI_PROVIDER")
        self.assertEqual(raised.exception.details["reason"], "reasoning_runaway")
        self.assertGreaterEqual(raised.exception.details["reasoning_chars"], 20000)
        self.assertEqual(opener.open.call_count, 2)

    def test_stream_finish_length_with_empty_content_fails_fast_without_3x_retry(self) -> None:
        sse_lines = [
            reasoning_line("thinking..."),
            b'data: {"choices":[{"delta":{},"finish_reason":"length"}]}\n',
            b"data: [DONE]\n",
        ]
        opener = Mock()
        opener.open.side_effect = [SseResponse(list(sse_lines)) for _ in range(3)]
        client = Calls(BudgetGuard({}), opener=opener)
        spec = Model(
            provider="magpie",
            model="auto/deepseek-v4.1-flash",
            api_base="http://127.0.0.1:3425/v1",
            max_attempts=3,
        )
        with self.assertRaises(OrchestratorError) as raised:
            client.call(spec, "Return JSON.", {})
        self.assertEqual(raised.exception.code, "ERR_EXEC_AI_RESPONSE")
        self.assertEqual(raised.exception.details["reason"], "output_truncated")
        # Must fail immediately on attempt 1 (matching non-stream output_truncated path)
        self.assertEqual(opener.open.call_count, 1)


class TestIntegIncrementalReworkCarryForward(unittest.TestCase):
    def test_integ_rework_overlays_previous_version_and_carries_unchanged_files(self) -> None:
        from tests.test_integ_runtime import INTEG, PROJECT, _runtime

        with tempfile.TemporaryDirectory(prefix="se-integ-inc-") as tmp:
            rt = _runtime(Path(tmp) / "state")
            session = rt._sessions[PROJECT]
            bundle = rt._bundles[PROJECT]
            # Dispatch INTEG-RUNTIME item using real service helper
            svc = rt.service
            group = {
                "group_id": INTEG,
                "items": {},
            }
            prev_files = [
                {
                    "path": "game/src/main.js",
                    "sha256": "a" * 64,
                    "text": "export const MAIN = 'v1';\n",
                },
                {
                    "path": "game/index.html",
                    "sha256": "b" * 64,
                    "text": '<script type="module" src="./src/main.js"></script>\n',
                },
                {
                    "path": "game/src/modules/contract_registry.js",
                    "sha256": "c" * 64,
                    "text": "export function bug() { return 'broken'; }\n",
                },
                {
                    "path": "game/tests/integration/runtime_integration.test.mjs",
                    "sha256": "d" * 64,
                    "text": (
                        "import fs from 'node:fs';\n"
                        "JSON.parse(fs.readFileSync('game/src/systems/sys-001/sys-001_system.json','utf8'));\n"
                        "JSON.parse(fs.readFileSync('game/src/systems/sys-002/sys-002_system.json','utf8'));\n"
                    ),
                },
                {
                    "path": "game/tests/integration/main_dom_smoke.test.mjs",
                    "sha256": "e" * 64,
                    "text": "console.log('smoke ok');\n",
                },
            ]
            item = {
                "task_id": "INTEG-RUNTIME",
                "source_task_id": "INTEG-RUNTIME",
                "derived": False,
                "depends_on": [],
                "write_scope": [
                    "game/src/main.js",
                    "game/index.html",
                    "game/src/modules/input_handler.js",
                    "game/src/modules/contract_registry.js",
                    "game/src/modules/game_state.js",
                    "game/src/modules/renderer.js",
                    "game/src/modules/",
                    "game/tests/integration/",
                ],
                "feedback": ["[INTEG-RUNTIME] contract_registry.js has bug()"],
                "guidance_notes": [],
                "versions": [
                    {
                        "version": 1,
                        "files": prev_files,
                        "checks": [{"check_id": "E8_L2_QA_FAILED", "result": "FAIL", "detail": "fix bug"}],
                    }
                ],
            }
            captured_ctx = {}
            captured_prompt = []

            class _FakeCalls:
                last_model_used = "fake-live-model"
                last_served_model = "fake-live-model"
                last_used_fallback = False

                def call(self, agent, instructions, ctx):
                    captured_prompt.append(instructions)
                    captured_ctx.update(ctx)
                    # Return ONLY the 1 patched file (instead of all 5 files!)
                    return {
                        "files": [
                            {
                                "path": "game/src/modules/contract_registry.js",
                                "content": (
                                    "import { createRuntime } from '../platform/rule_runtime.mjs';\n"
                                    "export function fixed() { return createRuntime({}); }\n"
                                ),
                            }
                        ]
                    }

                def note(self, text):
                    return str(text or "")

            agent = Producer(
                id="sys-1",
                discipline="system",
                provider="magpie",
                model="auto/deepseek-v4.1-flash",
                adapter="api",
            )
            reviewer = Model(provider="mock", model="mock", adapter="mock")
            budget = {"per_attempt_call_cap": 10}
            with self.assertNoLogs("se_contracts.context", level="WARNING"):
                artifact = svc._produce(
                    session,
                    bundle,
                    group,
                    item,
                    budget,
                    agent=agent,
                    reviewer=reviewer,
                    calls=_FakeCalls(),
                    review_lock=None,
                )
            # 1) Previous rejected version was overlaid into integ_reference
            ref = captured_ctx.get("integ_reference") or {}
            self.assertTrue(ref.get("previous_version_overlaid"))
            ref_by_path = {f["path"]: f for f in ref.get("files") or []}
            self.assertEqual(
                ref_by_path["game/src/modules/contract_registry.js"].get("source"),
                "previous_rejected_version",
            )
            self.assertIn("broken", ref_by_path["game/src/modules/contract_registry.js"]["text_excerpt"])
            # 2) Rework prompt enabled incremental patch mode
            self.assertIn("返工增量修补模式", captured_prompt[0])
            # 3) Output artifact merged the 1 modified file + 4 carried-forward files
            out_by_path = {f["path"]: f for f in artifact["files"]}
            self.assertEqual(
                set(out_by_path.keys()),
                {
                    "game/src/main.js",
                    "game/index.html",
                    "game/src/modules/contract_registry.js",
                    "game/tests/integration/runtime_integration.test.mjs",
                    "game/tests/integration/main_dom_smoke.test.mjs",
                },
            )
            self.assertIn("fixed()", out_by_path["game/src/modules/contract_registry.js"]["text"])
            self.assertIn("MAIN = 'v1'", out_by_path["game/src/main.js"]["text"])


if __name__ == "__main__":
    unittest.main()
