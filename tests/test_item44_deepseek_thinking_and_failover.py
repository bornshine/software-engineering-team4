"""Item 44 blocker fixes: DeepSeek official first-call thinking disable and
role/model-accurate auto failover/event recording.

Covers:
- DeepSeek official endpoint (api.deepseek.com) first request disables thinking
  by default (``thinking: {"type": "disabled"}``) while explicit slot
  ``reasoning_effort`` (e.g. ``none``/``high``) is honored instead.
- Unverified providers/hosts never receive the unknown ``thinking`` field.
- The reasoning guard stays intact: a long reasoning-only stream still aborts
  with ``reasoning_runaway`` (and retries at most once per config budget).
- Producer ``max_attempts`` is respected for retryable provider failures and
  ``attempts`` reflects the real count.
- Stream-JSON fallback (non-stream ``_api_once``) keeps thinking disabled.
- ``Calls`` annotates the failing role (producer/reviewer/dispatch), actual
  model, provider and requested model on exception details + last_error;
  ``_record_ai_failure`` surfaces them in ``ai_call_failed``/``last_ai_error``.
- ``auto_model_failover`` refuses to rotate the producer slot when the failing
  call was a reviewer (or its model/provider does not match the current
  producer slot), while legitimate producer failures still switch and record
  accurate slot/role/from/to metadata.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from contextlib import closing
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from execution_plane.ai import (
    Calls,
    Model,
    ModelCircuitBreaker,
    Producer,
    REASONING_RETRY_HINT_MARKER,
    Roster,
)
from execution_plane.server import StandaloneExecutionRuntime
from execution_plane.service import ExecutionService
from se_contracts.budget import BudgetGuard
from se_contracts.schemas import OrchestratorError
from se_llm.http_client import get_endpoint_param_caps, reset_endpoint_param_caps
from tests.test_execution_ai import (
    FakeClock,
    SseResponse,
    content_line,
    reasoning_line,
)
from tests.test_item31_failover_and_cli_compact import (
    BOOT,
    FIXTURE,
    ROOT,
    V2_TPL,
    _live_roster,
    _pool_entry,
    _write_pool,
)

CLEAN_ENV = {
    "SE_EXEC_AI_REASONING_GUARD_CHARS": "",
    "SE_EXEC_AI_REASONING_GUARD_SEC": "",
    "SE_EXEC_AI_REASONING_STALL_SEC": "",
    "SE_LLM_STREAM_WIRE_MAX_BYTES": "",
    "SE_LLM_STREAM_EFFECTIVE_MAX_BYTES": "",
}


def _isolated_calls(opener) -> Calls:
    return Calls(
        BudgetGuard({}),
        opener=opener,
        circuit_breaker=ModelCircuitBreaker(
            threshold=99, cooldown_sec=600.0, clock=FakeClock()
        ),
    )


def _good_sse() -> SseResponse:
    return SseResponse(
        [
            content_line(),
            b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n',
            b"data: [DONE]\n",
        ]
    )


def _deepseek_spec(*, max_attempts: int = 3, reasoning_effort: str = "") -> Producer:
    return Producer(
        id="system",
        discipline="system",
        adapter="api",
        provider="deepseek",
        model="deepseek-flash",
        api_base="https://api.deepseek.com/v1",
        api_key="ds-key",
        timeout_sec=240,
        max_attempts=max_attempts,
        retry_backoff_sec=0.0,
        retry_max_backoff_sec=0.0,
        reasoning_effort=reasoning_effort,
    )


class DeepSeekFirstCallThinkingDisableTests(unittest.TestCase):
    def setUp(self) -> None:
        reset_endpoint_param_caps()

    def tearDown(self) -> None:
        reset_endpoint_param_caps()

    def test_deepseek_official_default_first_call_disables_thinking(self) -> None:
        opener = Mock()
        opener.open.return_value = _good_sse()
        client = _isolated_calls(opener)
        with patch.dict(os.environ, CLEAN_ENV):
            result = client.call(_deepseek_spec(), "Return JSON.", {"task_id": "SYS-001"})
        self.assertEqual(result, {"ping": "ok"})
        self.assertEqual(opener.open.call_count, 1)
        self.assertEqual(client.count, 1)
        self.assertIsNone(client.last_error)
        payload = json.loads(opener.open.call_args.args[0].data)
        self.assertEqual(payload.get("thinking"), {"type": "disabled"})
        self.assertNotIn("reasoning_effort", payload)
        caps = get_endpoint_param_caps("deepseek", "https://api.deepseek.com/v1", "deepseek-flash")
        self.assertTrue(caps.get("thinking_disable_supported"))

    def test_explicit_slot_reasoning_effort_is_honored_on_first_call(self) -> None:
        for effort in ("none", "high"):
            with self.subTest(effort=effort):
                reset_endpoint_param_caps()
                opener = Mock()
                opener.open.return_value = _good_sse()
                client = _isolated_calls(opener)
                with patch.dict(os.environ, CLEAN_ENV):
                    result = client.call(
                        _deepseek_spec(reasoning_effort=effort),
                        "Return JSON.",
                        {"task_id": "SYS-001"},
                    )
                self.assertEqual(result, {"ping": "ok"})
                payload = json.loads(opener.open.call_args.args[0].data)
                self.assertEqual(payload.get("reasoning_effort"), effort)
                self.assertNotIn("thinking", payload)

    def test_unverified_endpoint_never_receives_thinking_field(self) -> None:
        opener = Mock()
        opener.open.return_value = _good_sse()
        client = _isolated_calls(opener)
        spec = Model(
            provider="compatible",
            model="deepseek-flash",
            api_base="https://gateway.example/v1",
            api_key="test-key",
            timeout_sec=240,
            max_attempts=1,
        )
        with patch.dict(os.environ, CLEAN_ENV):
            result = client.call(spec, "Return JSON.", {"task_id": "SYS-001"})
        self.assertEqual(result, {"ping": "ok"})
        payload = json.loads(opener.open.call_args.args[0].data)
        self.assertNotIn("thinking", payload)
        self.assertNotIn("reasoning_effort", payload)

    def test_reasoning_only_stream_still_guarded_and_attempts_reflect_config(self) -> None:
        runaway = [reasoning_line("z" * 5000) for _ in range(5)] + [b"data: [DONE]\n"]
        for max_attempts, expected_attempts in ((1, 1), (2, 2), (3, 2)):
            with self.subTest(max_attempts=max_attempts):
                reset_endpoint_param_caps()
                opener = Mock()
                opener.open.side_effect = [SseResponse(list(runaway)) for _ in range(3)]
                client = _isolated_calls(opener)
                with patch.dict(os.environ, {**CLEAN_ENV, "SE_EXEC_AI_REASONING_GUARD_CHARS": "20000"}):
                    with self.assertRaises(OrchestratorError) as raised:
                        client.call(
                            _deepseek_spec(max_attempts=max_attempts),
                            "Return JSON.",
                            {"task_id": "SYS-001"},
                        )
                details = raised.exception.details
                self.assertEqual(raised.exception.code, "ERR_EXEC_AI_PROVIDER")
                self.assertEqual(details["reason"], "reasoning_runaway")
                self.assertEqual(details["content_chars"], 0)
                self.assertGreaterEqual(details["reasoning_chars"], 20000)
                self.assertEqual(details["reasoning_guard_chars"], 20000)
                self.assertTrue(details["thinking_disable_applied"])
                self.assertEqual(details["attempts"], expected_attempts)
                self.assertEqual(opener.open.call_count, expected_attempts)
                for call in opener.open.call_args_list:
                    payload = json.loads(call.args[0].data)
                    self.assertEqual(payload.get("thinking"), {"type": "disabled"})
                self.assertEqual(client.last_error["attempts"], expected_attempts)
                self.assertEqual(client.last_error["model"], "deepseek-flash")

    def test_producer_max_attempts_is_respected_for_retryable_failures(self) -> None:
        opener = Mock()
        opener.open.side_effect = [
            TimeoutError("timed out"),
            TimeoutError("timed out"),
            _good_sse(),
        ]
        client = _isolated_calls(opener)
        with patch.dict(os.environ, CLEAN_ENV):
            result = client.call(_deepseek_spec(max_attempts=3), "Return JSON.", {})
        self.assertEqual(result, {"ping": "ok"})
        self.assertEqual(opener.open.call_count, 3)
        self.assertEqual(client.count, 3)
        self.assertEqual(client.non_billable_count, 2)
        for call in opener.open.call_args_list:
            payload = json.loads(call.args[0].data)
            self.assertEqual(payload.get("thinking"), {"type": "disabled"})

    def test_stream_json_fallback_preserves_thinking_disable(self) -> None:
        payloads: list[dict] = []
        fallback_body = {
            "model": "deepseek-flash",
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {"content": '{"ping":"ok"}'},
                }
            ],
        }

        def fake_open(request, timeout=None):
            body = json.loads(request.data.decode("utf-8"))
            payloads.append(body)
            if len(payloads) == 1:
                return SseResponse(
                    [
                        b'data: {"choices":[{"delta":{"content":"not-json"}}]}\n',
                        b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n',
                        b"data: [DONE]\n",
                    ]
                )
            return BytesIO(json.dumps(fallback_body).encode("utf-8"))

        opener = Mock()
        opener.open.side_effect = fake_open
        client = _isolated_calls(opener)
        with patch.dict(os.environ, CLEAN_ENV):
            result = client.call(_deepseek_spec(max_attempts=1), "Return JSON.", {})
        self.assertEqual(result, {"ping": "ok"})
        self.assertEqual(len(payloads), 2)
        self.assertEqual(payloads[0].get("thinking"), {"type": "disabled"})
        self.assertEqual(payloads[1].get("thinking"), {"type": "disabled"})
        self.assertEqual(client.count, 2)

    def test_calls_failure_annotates_role_actual_model_and_provider(self) -> None:
        only_reasoning = SseResponse(
            [reasoning_line("thinking..."), b"data: [DONE]\n"]
        )
        opener = Mock()
        opener.open.return_value = only_reasoning
        client = _isolated_calls(opener)
        with patch.dict(os.environ, CLEAN_ENV):
            with self.assertRaises(OrchestratorError) as raised:
                client.call(
                    _deepseek_spec(max_attempts=1),
                    "Return JSON.",
                    {},
                    call_role="reviewer",
                    discipline="system",
                )
        details = raised.exception.details
        self.assertEqual(details["call_role"], "reviewer")
        self.assertEqual(details["discipline"], "system")
        self.assertEqual(details["model"], "deepseek-flash")
        self.assertEqual(details["requested_model"], "deepseek-flash")
        self.assertEqual(details["provider"], "deepseek")
        self.assertTrue(details["thinking_disable_applied"])
        self.assertEqual(client.last_error["call_role"], "reviewer")
        self.assertEqual(client.last_error["model"], "deepseek-flash")
        self.assertEqual(client.last_error["requested_model"], "deepseek-flash")
        self.assertEqual(client.last_error["provider"], "deepseek")
        self.assertEqual(
            client.last_error["details"]["call_role"], "reviewer"
        )

    def test_configured_fallback_failure_reports_served_fallback_model(self) -> None:
        opener = Mock()
        opener.open.side_effect = [
            SseResponse([reasoning_line("primary thinking"), b"data: [DONE]\n"]),
            SseResponse([reasoning_line("fallback thinking"), b"data: [DONE]\n"]),
        ]
        client = _isolated_calls(opener)
        spec = _deepseek_spec(max_attempts=1).model_copy(
            update={"fallback_model": "deepseek-v4"}
        )
        with patch.dict(os.environ, CLEAN_ENV):
            with self.assertRaises(OrchestratorError) as raised:
                client.call(spec, "Return JSON.", {}, call_role="producer", discipline="system")
        details = raised.exception.details
        self.assertEqual(details["model"], "deepseek-v4")
        self.assertEqual(details["fallback_model"], "deepseek-v4")
        self.assertEqual(details["call_role"], "producer")
        self.assertEqual(details["requested_model"], "deepseek-flash")
        self.assertEqual(client.last_error["model"], "deepseek-v4")
        self.assertEqual(client.last_error["requested_model"], "deepseek-flash")
        self.assertTrue(details["thinking_disable_applied"])
        self.assertEqual(client.last_error["details"]["thinking_disable_applied"], True)

    def test_roster_schema_accepts_reasoning_effort_none_and_rejects_disabled(self) -> None:
        valid = Model(
            provider="deepseek",
            model="deepseek-flash",
            api_base="https://api.deepseek.com/v1",
            api_key_env="DEEPSEEK_API_KEY",
            reasoning_effort="none",
            max_attempts=2,
        )
        self.assertEqual(valid.reasoning_effort, "none")
        self.assertEqual(valid.max_attempts, 2)
        with self.assertRaises(Exception):
            Model(
                provider="deepseek",
                model="deepseek-flash",
                api_base="https://api.deepseek.com/v1",
                api_key_env="DEEPSEEK_API_KEY",
                reasoning_effort="disabled",
            )
        roster = Roster.model_validate(_live_roster(
            system_producer={
                "adapter": "api",
                "provider": "deepseek",
                "model": "deepseek-flash",
                "api_base": "https://api.deepseek.com/v1",
                "api_key_env": "DEEPSEEK_API_KEY",
                "reasoning_effort": "none",
                "max_attempts": 3,
            },
            system_reviewer_model="auto/glm-5.4",
        ))
        system_reviewer = roster.reviewers["system"].model_copy(
            update={"reasoning_effort": "none", "max_attempts": 2}
        )
        self.assertEqual(system_reviewer.reasoning_effort, "none")
        self.assertEqual(system_reviewer.max_attempts, 2)


def _seed_service(root: Path) -> ExecutionService:
    svc = ExecutionService(root)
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
        "claim": {"generation": 1, "token": "tok", "expires_at": 9999999999},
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
    with closing(svc._connect()) as db, db:
        svc._save(db, ("proj", "v1"), plan)
    return svc


class AiFailureEventModelAccuracyTests(unittest.TestCase):
    def test_ai_call_failed_records_actual_failing_model_and_role(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc = _seed_service(Path(tmp))
            details = {
                "reason": "reasoning_runaway",
                "attempts": 1,
                "model": "deepseek-flash",
                "requested_model": "deepseek-flash",
                "provider": "deepseek",
                "call_role": "reviewer",
                "discipline": "system",
            }
            exc = OrchestratorError(
                "ERR_EXEC_AI_PROVIDER",
                "模型 deepseek-flash 只输出推理、未在 77.333 秒内产出内容。",
                details,
            )
            calls = SimpleNamespace(
                last_error={
                    "error_code": "ERR_EXEC_AI_PROVIDER",
                    "message": exc.message,
                    "details": dict(details),
                    "model": "deepseek-flash",
                    "requested_model": "deepseek-flash",
                    "provider": "deepseek",
                    "call_role": "reviewer",
                    "attempts": 1,
                },
                last_requested_model="deepseek-flash",
                last_model_used="deepseek-flash",
                count=2,
                cost=0.1,
            )
            session = SimpleNamespace(project_id="proj", spec_version="v1")
            body = {
                "group_id": "TG-INTEG-RUNTIME",
                "authorization_id": "11111111-1111-4111-8111-111111111111",
                "task_id": "INTEG-RUNTIME",
                "generation": 1,
                "claim_token": "tok",
            }
            svc._record_ai_failure(session, None, "submit", body, calls, exc)
            with closing(svc._connect()) as db:
                plan = svc._load(db, ("proj", "v1"))
                rows = db.execute(
                    "SELECT event FROM execution_events WHERE project_id=? AND spec_version=?",
                    ("proj", "v1"),
                ).fetchall()
            item = plan["dispatched"]["TG-INTEG-RUNTIME"]["items"]["INTEG-RUNTIME"]
            err = item["last_ai_error"]
            self.assertEqual(err["model"], "deepseek-flash")
            self.assertEqual(err["requested_model"], "deepseek-flash")
            self.assertEqual(err["provider"], "deepseek")
            self.assertEqual(err["call_role"], "reviewer")
            self.assertEqual(err["discipline"], "system")
            self.assertEqual(err["details"]["call_role"], "reviewer")
            self.assertEqual(err["calls_error"]["call_role"], "reviewer")
            self.assertEqual(err["calls_error"]["model"], "deepseek-flash")
            events = [json.loads(row[0]) for row in rows]
            failed = next(ev for ev in events if ev.get("event_type") == "ai_call_failed")
            payload = failed["payload"]
            self.assertEqual(payload["model"], "deepseek-flash")
            self.assertEqual(payload["requested_model"], "deepseek-flash")
            self.assertEqual(payload["provider"], "deepseek")
            self.assertEqual(payload["call_role"], "reviewer")
            self.assertEqual(payload["details"]["call_role"], "reviewer")
            self.assertEqual(payload["calls_error"]["call_role"], "reviewer")
            self.assertEqual(payload["calls_error"]["attempts"], 1)


class AutoFailoverRoleAndModelGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="se-item44-fo-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self._lean_env = patch.dict(os.environ, {"SE_EXEC_LEAN_VERIFY": "1"})
        self._lean_env.start()
        self.addCleanup(self._lean_env.stop)

    def _new_runtime(self):
        cfg = {
            "state_root": str(self.tmp / f"state_{uuid4().hex[:6]}"),
            "execution_templates": [str(V2_TPL)],
            "integration_owner": "execution",
            "execution_reconcile_interval_seconds": 0,
        }
        rt = StandaloneExecutionRuntime(cfg, base_dir=ROOT, force_mock=False)
        self.addCleanup(rt.close)
        session = rt.load_handoff(FIXTURE, engine_plugin_id="html5-web", _persist=False)
        return rt, session.project_id

    @staticmethod
    def _deepseek_roster(*, system_producer: dict | None = None, system_reviewer: dict | None = None) -> dict:
        producer = {
            "adapter": "api",
            "provider": "deepseek",
            "model": "deepseek-flash",
            "api_base": "https://api.deepseek.com/v1",
            "api_key_env": "DEEPSEEK_API_KEY",
            "timeout_sec": 240,
            "max_attempts": 3,
            "reasoning_effort": "",
        }
        if system_producer:
            producer.update(system_producer)
        reviewer = {
            "adapter": "api",
            "provider": "deepseek",
            "model": "deepseek-flash",
            "api_base": "https://api.deepseek.com/v1",
            "api_key_env": "DEEPSEEK_API_KEY",
            "timeout_sec": 240,
            "max_attempts": 1,
            "reasoning_effort": "",
        }
        if system_reviewer:
            reviewer.update(system_reviewer)
        return _live_roster(
            system_producer=producer,
            system_reviewer_model="auto/glm-5.4",
            total_qa_model="auto/deepseek-v4.1-flash",
        ) | {
            "reviewers": {
                "system": reviewer,
                "narrative": {
                    "adapter": "api",
                    "provider": "deepseek",
                    "model": "deepseek-flash",
                    "api_base": "https://api.deepseek.com/v1",
                    "api_key_env": "DEEPSEEK_API_KEY",
                    "timeout_sec": 240,
                    "max_attempts": 1,
                    "reasoning_effort": "",
                },
                "art": {
                    "adapter": "api",
                    "provider": "deepseek",
                    "model": "deepseek-flash",
                    "api_base": "https://api.deepseek.com/v1",
                    "api_key_env": "DEEPSEEK_API_KEY",
                    "timeout_sec": 240,
                    "max_attempts": 1,
                    "reasoning_effort": "",
                },
                "audio": {
                    "adapter": "api",
                    "provider": "deepseek",
                    "model": "deepseek-flash",
                    "api_base": "https://api.deepseek.com/v1",
                    "api_key_env": "DEEPSEEK_API_KEY",
                    "timeout_sec": 240,
                    "max_attempts": 1,
                    "reasoning_effort": "",
                },
            }
        }

    def _pool(self, name: str) -> Path:
        return _write_pool(
            self.tmp / name,
            [
                _pool_entry(
                    "magpie::auto/glm-5.4",
                    "auto/glm-5.4",
                    provider="magpie",
                    adapter="api",
                    tags=["code", "fast"],
                ),
                _pool_entry(
                    "magpie::auto/kimi-k3",
                    "auto/kimi-k3",
                    provider="magpie",
                    adapter="api",
                    tags=["code"],
                ),
            ],
        )

    def test_reviewer_failure_never_rotates_producer_slot(self) -> None:
        rt, project_id = self._new_runtime()
        cur = rt.ai_settings(project_id)
        saved = rt.ai_settings(
            project_id,
            {
                "revision": cur["revision"],
                "roster": self._deepseek_roster(),
                "actor": "test",
                "reason": "seed_reviewer_incident",
            },
        )
        rev_before = saved["revision"]
        exc = OrchestratorError(
            "ERR_EXEC_AI_PROVIDER",
            "模型 deepseek-flash 只输出推理、未在 77.333 秒内产出内容。",
            {
                "reason": "reasoning_runaway",
                "attempts": 1,
                "model": "deepseek-flash",
                "requested_model": "deepseek-flash",
                "provider": "deepseek",
                "call_role": "reviewer",
                "discipline": "system",
            },
        )
        steps: list[dict] = []
        with patch.dict(os.environ, {"SE_MODEL_POOL_PATH": str(self._pool("pool_reviewer.json"))}):
            switched = rt._try_pool_model_failover(
                project_id,
                exc,
                task_id="INTEG-RUNTIME",
                discipline="system",
                allow_live=True,
                group_id="TG-INTEG-RUNTIME",
                steps=steps,
            )
        self.assertFalse(switched)
        self.assertEqual(steps, [])
        after = rt.ai_settings(project_id)
        self.assertEqual(after["revision"], rev_before)
        sys_prod = next(p for p in after["roster"]["producers"] if p["discipline"] == "system")
        self.assertEqual(sys_prod["provider"], "deepseek")
        self.assertEqual(sys_prod["model"], "deepseek-flash")
        sys_rev = after["roster"]["reviewers"]["system"]
        self.assertEqual(sys_rev["model"], "deepseek-flash")

    def test_mismatched_failed_model_never_rotates_producer_slot(self) -> None:
        rt, project_id = self._new_runtime()
        cur = rt.ai_settings(project_id)
        saved = rt.ai_settings(
            project_id,
            {
                "revision": cur["revision"],
                "roster": self._deepseek_roster(
                    system_producer={
                        "adapter": "cli",
                        "provider": "agy-cli",
                        "model": "gemini-4-neon-high",
                        "api_base": "",
                        "api_key_env": "GEMINI_API_KEY",
                    }
                ),
                "actor": "test",
                "reason": "seed_already_switched_producer",
            },
        )
        rev_before = saved["revision"]
        exc = OrchestratorError(
            "ERR_EXEC_AI_PROVIDER",
            "模型 deepseek-flash 只输出推理、未在 77.333 秒内产出内容。",
            {
                "reason": "reasoning_runaway",
                "attempts": 1,
                "model": "deepseek-flash",
                "provider": "deepseek",
            },
        )
        steps: list[dict] = []
        with patch.dict(os.environ, {"SE_MODEL_POOL_PATH": str(self._pool("pool_mismatch.json"))}):
            switched = rt._try_pool_model_failover(
                project_id,
                exc,
                task_id="INTEG-RUNTIME",
                discipline="system",
                allow_live=True,
                group_id="TG-INTEG-RUNTIME",
                steps=steps,
            )
        self.assertFalse(switched)
        self.assertEqual(steps, [])
        self.assertEqual(rt.ai_settings(project_id)["revision"], rev_before)

    def test_producer_role_failure_still_switches_and_records_slot_role(self) -> None:
        rt, project_id = self._new_runtime()
        cur = rt.ai_settings(project_id)
        saved = rt.ai_settings(
            project_id,
            {
                "revision": cur["revision"],
                "roster": self._deepseek_roster(),
                "actor": "test",
                "reason": "seed_producer_failure",
            },
        )
        rev_before = saved["revision"]
        exc = OrchestratorError(
            "ERR_EXEC_AI_PROVIDER",
            "模型 deepseek-flash 只输出推理、未在 77.333 秒内产出内容。",
            {
                "reason": "reasoning_runaway",
                "attempts": 1,
                "model": "deepseek-flash",
                "requested_model": "deepseek-flash",
                "provider": "deepseek",
                "call_role": "producer",
                "discipline": "system",
            },
        )
        steps: list[dict] = []
        with patch.dict(os.environ, {"SE_MODEL_POOL_PATH": str(self._pool("pool_producer.json"))}):
            switched = rt._try_pool_model_failover(
                project_id,
                exc,
                task_id="INTEG-RUNTIME",
                discipline="system",
                allow_live=True,
                group_id="TG-INTEG-RUNTIME",
                steps=steps,
            )
        self.assertTrue(switched)
        self.assertEqual(len(steps), 1)
        step = steps[0]
        self.assertEqual(step["action"], "auto_model_failover")
        self.assertEqual(step["slot"], "producer:system")
        self.assertEqual(step["call_role"], "producer")
        self.assertEqual(step["from_provider"], "deepseek")
        self.assertEqual(step["from_model"], "deepseek-flash")
        self.assertEqual(step["to_model"], "auto/kimi-k3")
        after = rt.ai_settings(project_id)
        self.assertEqual(after["revision"], rev_before + 1)
        sys_prod = next(p for p in after["roster"]["producers"] if p["discipline"] == "system")
        self.assertEqual(sys_prod["provider"], "magpie")
        self.assertEqual(sys_prod["model"], "auto/kimi-k3")
        # Reviewer stays untouched (independent review slot is not silently rewritten).
        self.assertEqual(after["roster"]["reviewers"]["system"]["model"], "deepseek-flash")


if __name__ == "__main__":
    unittest.main()
