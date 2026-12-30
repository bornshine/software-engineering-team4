"""Regression tests for Item 31 track 1.

Covers:
1. INTEG-RUNTIME reference overlay budget: named file keeps full context while
   unmentioned large auxiliary files are truncated with an explicit marker and
   total prompt reference chars stay under the budget; acceptance criteria are
   not duplicated between system prompt and user JSON.
2. ``_call_cli`` renews the claim heartbeat during execution, stops it cleanly
   afterwards, and fails fast on a CLI timeout without retrying 3 times.
3. Open circuit with no alternate raises ``circuit_open_no_alternate``
   (retryable=False) before any underlying CLI/HTTP call.
4. ``_service_produce`` parks the item in WAITING_DISPOSITION when it receives
   ``circuit_open_no_alternate``.
"""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from subprocess import TimeoutExpired
from types import SimpleNamespace
from unittest.mock import patch

from execution_plane import ai as exec_ai
from execution_plane.ai import (
    Calls,
    Model,
    ModelCircuitBreaker,
    Producer,
)
from execution_plane.integ_runtime import WRITE_SCOPE
from execution_plane.service import ExecutionService
from execution_plane._service_produce import (
    INTEG_REF_AUX_FILE_CHAR_CAP,
    INTEG_REF_MAIN_ENTRY_BASENAMES,
    INTEG_REF_TOTAL_CHAR_BUDGET,
    _filter_compile_warnings_for_task,
)
from se_contracts.budget import BudgetGuard
from se_contracts.schemas import OrchestratorError
from se_llm.cli_client import CliCallResult, CliLlmClient
from tests.test_integ_runtime import INTEG, PROJECT, _runtime

BUDGET_MARKER = "为控制上下文体积已截断"


class _CaptureCalls:
    last_model_used = "fake-model"
    last_served_model = "fake-model"
    last_used_fallback = False

    def __init__(self):
        self.instructions: list[str] = []
        self.contexts: list[dict] = []

    def call(self, agent, instructions, ctx):
        self.instructions.append(instructions)
        self.contexts.append(dict(ctx))
        return {
            "files": [
                {
                    "path": "game/src/modules/contract_registry.js",
                    "content": "// fixed\nexport function fixed() { return 1; }\n",
                }
            ]
        }

    def note(self, text):
        return str(text or "")


def _sized_file(path: str, size: int = 20000, *, header: str = "") -> dict:
    head = header or f"// test file {path}\n"
    filler = "// filler line for prompt budget test\n"
    text = head + "export const v = 1;\n"
    if len(text) < size:
        text += filler * ((size - len(text)) // len(filler) + 1)
    text = text[:size]
    return {"path": path, "sha256": "a" * 64, "text": text}


class PromptBudgetAndDedupeTest(unittest.TestCase):
    def test_01_integ_reference_budget_prioritizes_named_file_and_caps_total(self) -> None:
        with tempfile.TemporaryDirectory(prefix="item31-budget-") as tmp:
            rt = _runtime(Path(tmp) / "state")
            session = rt._sessions[PROJECT]
            bundle = rt._bundles[PROJECT]
            svc = rt.service
            runtime_test_header = (
                "import fs from 'node:fs';\n"
                "JSON.parse(fs.readFileSync('game/src/systems/sys-001/sys-001_system.json','utf8'));\n"
                "JSON.parse(fs.readFileSync('game/src/systems/sys-002/sys-002_system.json','utf8'));\n"
            )
            previous_files = [
                _sized_file(
                    "game/src/main.js",
                    header="import { createRuntime } from './platform/rule_runtime.mjs';\n",
                ),
                _sized_file(
                    "game/index.html",
                    header='<script type="module" src="./src/main.js"></script>\n',
                ),
                _sized_file("game/src/modules/contract_registry.js"),
                _sized_file("game/src/modules/game_state.js"),
                _sized_file(
                    "game/tests/integration/runtime_integration.test.mjs",
                    header=runtime_test_header,
                ),
                _sized_file(
                    "game/tests/integration/main_dom_smoke.test.mjs",
                    header="// dom smoke\n",
                ),
            ]
            by_path = {entry["path"]: entry["text"] for entry in previous_files}
            checklist_text = (
                "QA-FINAL 终检打回代次：rework_generation=2\n"
                "打回原因：请修复 game/src/modules/contract_registry.js 的联调缺陷\n"
            )
            item = {
                "task_id": "INTEG-RUNTIME",
                "source_task_id": "INTEG-RUNTIME",
                "derived": False,
                "depends_on": [],
                "write_scope": list(WRITE_SCOPE),
                "feedback": [],
                "guidance_notes": [],
                "qa_final_rework_checklist": {
                    "rework_generation": 2,
                    "reason": "请修复 game/src/modules/contract_registry.js 的联调缺陷",
                    "l2_findings": [],
                    "text": checklist_text,
                },
                "versions": [{"version": 1, "files": previous_files, "checks": []}],
            }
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
        captured_ctx = calls.contexts[0]
        ref = captured_ctx.get("integ_reference") or {}
        self.assertTrue(ref.get("previous_version_overlaid"))
        ref_files = ref.get("files") or []
        by_ref = {entry["path"]: entry for entry in ref_files}
        total_chars = sum(len(entry.get("text_excerpt") or "") for entry in ref_files)
        self.assertLessEqual(total_chars, INTEG_REF_TOTAL_CHAR_BUDGET)
        # The file named by previous_feedback (via qa_final_rework_checklist)
        # keeps complete context.
        named = by_ref["game/src/modules/contract_registry.js"]
        self.assertFalse(named.get("truncated"))
        self.assertEqual(
            named["text_excerpt"], by_path["game/src/modules/contract_registry.js"]
        )
        # Unmentioned auxiliary files are safely truncated with an explicit marker.
        seen_aux_marker = False
        seen_truncated_aux = False
        for path, entry in by_ref.items():
            basename = path.rsplit("/", 1)[-1].lower()
            if (
                path == "game/src/modules/contract_registry.js"
                or basename in INTEG_REF_MAIN_ENTRY_BASENAMES
            ):
                continue
            if len(by_path[path]) > INTEG_REF_AUX_FILE_CHAR_CAP:
                seen_truncated_aux = True
                self.assertTrue(entry.get("truncated"), path)
                self.assertLessEqual(
                    len(entry["text_excerpt"]), INTEG_REF_AUX_FILE_CHAR_CAP, path
                )
                self.assertIn(BUDGET_MARKER, entry["text_excerpt"], path)
                seen_aux_marker = True
        self.assertTrue(seen_truncated_aux)
        self.assertTrue(seen_aux_marker)

        # Acceptance criteria stay in the user payload only; system prompt
        # keeps a short reference instead of duplicating the full 6 texts.
        instructions = calls.instructions[0]
        acs = captured_ctx.get("acceptance_criteria") or []
        self.assertEqual(len(acs), 6)
        for ac in acs:
            text = str(ac.get("text") or "")
            if len(text) > 80:
                self.assertNotIn(text, instructions)
        self.assertIn("context.acceptance_criteria", instructions)

    def test_01b_compile_warnings_for_other_tasks_are_filtered(self) -> None:
        ctx = {
            "acceptance_contract_compile_warnings": [
                {"task_id": "OTHER-TASK", "ac_id": "OTHER-AC1", "code": "X", "message": "drop"},
                {"task_id": "INTEG-RUNTIME", "ac_id": "INTEG-AC1", "code": "Y", "message": "keep"},
            ]
        }
        _filter_compile_warnings_for_task(ctx, "INTEG-RUNTIME")
        warnings = ctx["acceptance_contract_compile_warnings"]
        self.assertEqual([w["ac_id"] for w in warnings], ["INTEG-AC1"])


class CliHeartbeatAndTimeoutTest(unittest.TestCase):
    def _calls(self):
        return Calls(
            BudgetGuard({}),
            circuit_breaker=ModelCircuitBreaker(threshold=99, cooldown_sec=60.0),
        )

    def test_02_call_cli_renews_heartbeat_and_cleans_up(self) -> None:
        calls = self._calls()
        heartbeat_hits = [0]

        def _heartbeat():
            heartbeat_hits[0] += 1

        calls.heartbeat = _heartbeat
        handles = []
        real_start = exec_ai._start_nonstream_heartbeat

        def _fake_start(callback, interval: float = 15.0):
            handle = real_start(callback, interval=0.01)
            handles.append(handle)
            return handle

        def fake_invoke(self, task_kind, system_prompt, user_payload, *, timeout_sec=0, cwd=None, **kw):
            deadline = time.time() + 2.0
            while heartbeat_hits[0] == 0 and time.time() < deadline:
                time.sleep(0.01)
            return CliCallResult(
                ok=True,
                payload={"ok": True},
                raw_text='{"ok": true}',
                calls_used=1,
            )

        spec = Model(
            adapter="cli",
            provider="agy-cli",
            model="gemini-helium-high",
            timeout_sec=240,
            max_attempts=1,
        )
        with patch.object(exec_ai, "_start_nonstream_heartbeat", side_effect=_fake_start), patch.object(
            CliLlmClient, "invoke", autospec=True, side_effect=fake_invoke
        ):
            out = calls.call(spec, "Return JSON.", {"task_id": "INTEG-RUNTIME"})
        self.assertEqual(out, {"ok": True})
        self.assertGreaterEqual(heartbeat_hits[0], 1)
        self.assertTrue(handles)
        stop_event, thread = handles[0]
        self.assertTrue(stop_event.is_set())
        self.assertFalse(thread.is_alive())

    def test_02b_cli_timeout_fails_fast_without_three_retries(self) -> None:
        calls = self._calls()
        invoke_calls = []
        timeouts = []

        def fake_timeout(self, task_kind, system_prompt, user_payload, *, timeout_sec=0, cwd=None, **kw):
            invoke_calls.append(1)
            timeouts.append(timeout_sec)
            return CliCallResult(
                ok=False,
                error_message=f"CLI (agy-cli) 调用超时 ({timeout_sec}s)，已清理子进程。",
                calls_used=1,
            )

        spec = Model(
            adapter="cli",
            provider="agy-cli",
            model="gemini-helium-high",
            timeout_sec=240,
            max_attempts=3,
        )
        with patch.object(
            CliLlmClient, "invoke", autospec=True, side_effect=fake_timeout
        ):
            with self.assertRaises(OrchestratorError) as raised:
                calls.call(spec, "Return JSON.", {"task_id": "INTEG-RUNTIME"})
        self.assertEqual(len(invoke_calls), 1)
        # INTEG-RUNTIME large task: 240s is widened to the 300s single-attempt cap.
        self.assertEqual(timeouts[0], 300)
        err = raised.exception
        self.assertEqual(err.code, "ERR_EXEC_AI_PROVIDER")
        self.assertEqual(err.details["reason"], "timeout")
        self.assertEqual(err.details["attempts"], 1)
        self.assertTrue(err.details.get("retry_suppressed"))

        # TimeoutExpired raised directly by an invocation also fails fast and
        # small explicit timeouts are preserved untouched.
        exc_calls = []

        def fake_raise(self, task_kind, system_prompt, user_payload, *, timeout_sec=0, cwd=None, **kw):
            exc_calls.append(timeout_sec)
            raise TimeoutExpired(cmd="agy-cli", timeout=timeout_sec)

        small_spec = Model(
            adapter="cli",
            provider="agy-cli",
            model="gemini-helium-high",
            timeout_sec=5,
            max_attempts=3,
        )
        with patch.object(
            CliLlmClient, "invoke", autospec=True, side_effect=fake_raise
        ):
            with self.assertRaises(OrchestratorError) as raised2:
                calls.call(small_spec, "Return JSON.", {"task_id": "INTEG-RUNTIME"})
        self.assertEqual(len(exc_calls), 1)
        self.assertEqual(exc_calls[0], 5)
        self.assertEqual(raised2.exception.details["reason"], "timeout")
        self.assertEqual(raised2.exception.details["attempts"], 1)


class CircuitOpenNoAlternateTest(unittest.TestCase):
    def test_03_open_circuit_without_alternate_fails_fast_with_zero_calls(self) -> None:
        breaker = ModelCircuitBreaker(threshold=1, cooldown_sec=60.0)
        spec = Model(
            adapter="api",
            provider="compatible",
            model="model-x",
            api_base="http://127.0.0.1:9/v1",
            api_key_env="OPENAI_API_KEY",
        )
        calls = Calls(BudgetGuard({}), circuit_breaker=breaker)
        context = {"task_id": "INTEG-RUNTIME"}
        key = exec_ai._circuit_key_for(spec, context)
        self.assertEqual(breaker.record_failure(key, reason="timeout"), "circuit_opened")

        underlying = []

        def _must_not_call(*args, **kwargs):
            underlying.append(1)
            raise AssertionError("underlying model call must not run when circuit is open")

        with patch.object(
            calls, "_call_with_configured_fallback", side_effect=_must_not_call
        ), patch.object(calls, "_call_primary", side_effect=_must_not_call):
            with self.assertRaises(OrchestratorError) as raised:
                calls.call(spec, "Return JSON.", context)
        self.assertEqual(underlying, [])
        err = raised.exception
        self.assertEqual(err.code, "ERR_EXEC_AI_PROVIDER")
        self.assertEqual(err.details["reason"], "circuit_open_no_alternate")
        self.assertIs(err.details["retryable"], False)
        self.assertIs(err.details["circuit_open"], True)
        self.assertEqual(err.details["model"], "model-x")
        self.assertIn("circuit_open_no_alternate", [
            event["event"] for event in calls.circuit_events
        ])

    def test_04_produce_parks_item_on_circuit_open_no_alternate(self) -> None:
        with tempfile.TemporaryDirectory(prefix="item31-park-") as tmp:
            svc = ExecutionService(Path(tmp))
            auth = "11111111-1111-4111-8111-111111111111"
            item = {
                "task_id": "INTEG-RUNTIME",
                "state": "EXECUTING",
                "state_revision": 1,
                "versions": [],
                "god_reject_count": 0,
                "machine_gap_count": 0,
                "autorun_retry_count": 0,
                "feedback": [],
                "reject_round": 1,
                "round_rejects": 0,
                "claim": {
                    "generation": 1,
                    "token": "tok",
                    "expires_at": 9999999999,
                },
            }
            group = {
                "group_id": "TG-INTEG-RUNTIME",
                "manifest": {"authorization_id": auth, "revision_seq": 0},
                "items": {"INTEG-RUNTIME": item},
                "state_revision": 1,
                "delivery": None,
            }
            plan = {
                "dispatched": {"TG-INTEG-RUNTIME": group},
                "authorization_generation": 0,
                "revision_seq": 0,
                "graph_sha256": "g" * 64,
            }
            key = ("proj", "v1.0.0")
            with closing(svc._connect()) as db, db:
                svc._save(db, key, plan)
            body = {
                "group_id": "TG-INTEG-RUNTIME",
                "authorization_id": auth,
                "task_id": "INTEG-RUNTIME",
                "generation": 1,
                "claim_token": "tok",
            }
            session = SimpleNamespace(project_id="proj", spec_version="v1.0.0")
            exc = OrchestratorError(
                "ERR_EXEC_AI_PROVIDER",
                "模型 model-x 连续失败已触发任务级熔断，且当前无可用异构替代模型，已停止自动重试等待人工处置。",
                {
                    "reason": "circuit_open_no_alternate",
                    "model": "model-x",
                    "retryable": False,
                    "circuit_open": True,
                },
            )
            svc._record_ai_failure(
                session,
                None,
                "submit",
                body,
                SimpleNamespace(last_error=None, count=1, cost=0.0),
                exc,
            )
            with closing(svc._connect()) as db:
                stored = svc._load(db, key)
            parked = stored["dispatched"]["TG-INTEG-RUNTIME"]["items"]["INTEG-RUNTIME"]
        self.assertEqual(parked["state"], "WAITING_DISPOSITION")
        self.assertEqual(parked["blocking"]["kind"], "circuit_open")
        self.assertTrue(parked["blocking"].get("circuit_open"))
        self.assertIn("model-x", parked["blocking"]["reason"])
        self.assertIn("熔断", parked["blocking"]["reason"])
        self.assertIn("模型中心", parked["blocking"]["reason"])
        self.assertFalse(parked["last_ai_error"]["retryable"])
        self.assertEqual(
            parked["last_ai_error"]["details"]["reason"],
            "circuit_open_no_alternate",
        )
        self.assertEqual(parked["feedback"], [])


if __name__ == "__main__":
    unittest.main()
