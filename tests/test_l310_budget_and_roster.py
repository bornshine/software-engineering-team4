"""L3-10 regression tests: 429/timeout fair budget accounting, served model tracking,
materialize diagnostics, and in-flight roster change guard."""
from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from execution_plane.ai import Calls, Model, Roster, materialize
from execution_plane.service import ExecutionService
from se_contracts.budget import BudgetGuard
from se_contracts.handoff import load_handoff_bundle
from se_contracts.schemas import OrchestratorError, SessionState

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"


def _http_error(code: int, body: bytes = b"rate limited") -> HTTPError:
    return HTTPError(
        "https://gateway.example/v1/chat/completions",
        code,
        "error",
        {},
        io.BytesIO(body),
    )


def _ok_json_response(payload: dict, *, model: str = "qwen3.8-max-2026-09") -> io.BytesIO:
    body = {
        "model": model,
        "choices": [
            {
                "finish_reason": "stop",
                "message": {"content": json.dumps(payload, ensure_ascii=False)},
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 20},
    }
    return io.BytesIO(json.dumps(body, ensure_ascii=False).encode("utf-8"))


def _ok_sse_response(payload: dict, *, model: str = "deepseek-v4.1-served") -> io.BytesIO:
    chunk1 = {
        "model": model,
        "choices": [{"delta": {"content": json.dumps(payload, ensure_ascii=False)}, "finish_reason": None}],
    }
    chunk2 = {
        "model": model,
        "choices": [{"delta": {}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 12, "completion_tokens": 18},
    }
    raw = f"data: {json.dumps(chunk1)}\n\ndata: {json.dumps(chunk2)}\n\ndata: [DONE]\n\n"
    return io.BytesIO(raw.encode("utf-8"))


def _spec(**extra) -> Model:
    values = dict(
        adapter="api",
        provider="compatible",
        model="auto/qwen3.8-max",
        api_base="https://gateway.example/v1",
        api_key="test-key",
        max_attempts=3,
        retry_backoff_sec=0,
        retry_max_backoff_sec=0,
        stream=False,
    )
    values.update(extra)
    return Model(**values)


class TestL310BudgetFairnessAndServedModel(unittest.TestCase):
    def test_429_retry_does_not_charge_billable_calls(self) -> None:
        opener = Mock()
        opener.open.side_effect = [_http_error(429), _http_error(429), _ok_json_response({"ok": True})]
        calls = Calls(BudgetGuard({}), opener=opener)
        with patch("execution_plane.ai.time.sleep"):
            result = calls.call(_spec(), "Return JSON.", {})
        self.assertEqual(result, {"ok": True})
        self.assertEqual(calls.count, 3)
        self.assertEqual(calls.non_billable_count, 2)
        self.assertEqual(calls.billable_calls, 1)
        self.assertEqual(calls.failed_attempts_by_reason, {"http_429": 2})
        self.assertEqual(calls.last_requested_model, "auto/qwen3.8-max")
        self.assertEqual(calls.last_served_model, "qwen3.8-max-2026-09")
        self.assertEqual(calls.last_upstream_status, 200)

    def test_exhausted_429_charges_zero_billable_calls_and_reports_breakdown(self) -> None:
        opener = Mock()
        opener.open.side_effect = [_http_error(429), _http_error(429), _http_error(429)]
        calls = Calls(BudgetGuard({}), opener=opener)
        with patch("execution_plane.ai.time.sleep"):
            with self.assertRaises(OrchestratorError) as ctx:
                calls.call(_spec(), "Return JSON.", {})
        self.assertEqual(ctx.exception.code, "ERR_EXEC_AI_PROVIDER")
        self.assertEqual(calls.count, 3)
        self.assertEqual(calls.non_billable_count, 3)
        self.assertEqual(calls.billable_calls, 0)
        self.assertEqual(ctx.exception.details["billable_calls"], 0)
        self.assertEqual(ctx.exception.details["non_billable_calls"], 3)
        self.assertEqual(ctx.exception.details["failed_attempts_by_reason"], {"http_429": 3})

    def test_timeout_and_connection_error_are_non_billable(self) -> None:
        opener = Mock()
        opener.open.side_effect = [
            URLError(TimeoutError("read timed out")),
            URLError("connection refused"),
            _ok_sse_response({"ping": "pong"}),
        ]
        calls = Calls(BudgetGuard({}), opener=opener)
        with patch("execution_plane.ai.time.sleep"):
            res = calls.call(_spec(stream=True), "Return JSON.", {})
        self.assertEqual(res, {"ping": "pong"})
        self.assertEqual(calls.count, 3)
        self.assertEqual(calls.billable_calls, 1)
        self.assertEqual(calls.non_billable_count, 2)
        self.assertEqual(calls.failed_attempts_by_reason, {"timeout": 1, "connection_error": 1})
        self.assertEqual(calls.last_served_model, "deepseek-v4.1-served")

    def test_materialize_invalid_files_includes_rich_diagnostics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ctx = {"writable_paths": ["game/"]}
            cases = [
                ({"note": "oops"}, "missing_files_field", None),
                ({"files": "not-a-list"}, "files_not_list", None),
                ({"files": []}, "empty_files_list", 0),
                ({"files": [{"path": f"game/f{i}.txt", "content": "x"} for i in range(101)]}, "too_many_files", 101),
            ]
            for payload, expected_reason, expected_count in cases:
                with self.subTest(reason=expected_reason):
                    with self.assertRaises(OrchestratorError) as exc_ctx:
                        materialize(payload, ctx, root)
                    err = exc_ctx.exception
                    self.assertEqual(err.code, "ERR_EXEC_AI_RESPONSE")
                    self.assertEqual(err.details["reason"], expected_reason)
                    self.assertEqual(err.details["files_count"], expected_count)
                    self.assertIn("result_keys", err.details)
                    self.assertIn("raw_preview", err.details)


class TestL310RosterLockAndUsageLedger(unittest.TestCase):
    def _dummy_session(self) -> SessionState:
        return SessionState(
            project_id="proj-l310",
            spec_version="v1.0.0",
            handoff_dir=str(FIXTURE),
            handoff_sha256="a" * 64,
            canonical_sha256="b" * 64,
            scope_tier="M",
        )

    def test_record_usage_persists_non_billable_without_burning_calls_used(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc = ExecutionService(Path(tmp))
            session = self._dummy_session()
            svc.record_usage(
                session,
                calls=0,
                cost=0.0,
                authorization_id="auth-1",
                non_billable_calls=3,
                failure_counts={"http_429": 2, "timeout": 1},
            )
            self.assertEqual(session.budget.calls_used, 0)
            with closing(sqlite3.connect(svc.database)) as db:
                row = db.execute(
                    "SELECT calls_used, non_billable_calls, failure_counts FROM execution_usage "
                    "WHERE project_id=? AND spec_version=? AND authorization_id=?",
                    (session.project_id, session.spec_version, "auth-1"),
                ).fetchone()
            self.assertEqual(row[0], 0)
            self.assertEqual(row[1], 3)
            self.assertEqual(json.loads(row[2]), {"http_429": 2, "timeout": 1})

    def test_ai_settings_locked_while_task_executing_unless_forced_with_reason(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc = ExecutionService(Path(tmp))
            session = self._dummy_session()
            initial = svc.ai_settings(session)
            self.assertFalse(initial["roster_locked"])
            rev = initial["revision"]

            # Idle update succeeds normally without force
            roster_payload = Roster.defaults().model_dump()
            updated = svc.ai_settings(session, {"revision": rev, "roster": roster_payload})
            rev = updated["revision"]
            self.assertEqual(rev, 1)

            # Seed an active EXECUTING item in execution_plans
            active_plan = {
                "dispatched": {
                    "TG-GDD-M01": {
                        "items": {
                            "SYS-001": {"state": "EXECUTING", "claim": {"expires_at": 9999999999.0}}
                        }
                    }
                }
            }
            with closing(sqlite3.connect(svc.database)) as db, db:
                db.execute(
                    "INSERT INTO execution_plans(project_id, spec_version, state) VALUES (?,?,?)",
                    (session.project_id, session.spec_version, json.dumps(active_plan)),
                )

            status = svc.ai_settings(session)
            self.assertTrue(status["roster_locked"])
            self.assertEqual(len(status["active_tasks"]), 1)

            # Silent mid-flight change must be blocked
            with self.assertRaises(OrchestratorError) as blocked:
                svc.ai_settings(session, {"revision": rev, "roster": roster_payload})
            self.assertEqual(blocked.exception.code, "ERR_EXEC_CONFLICT")
            self.assertEqual(blocked.exception.details["reason"], "roster_locked_inflight")

            # force=True without reason must also be blocked
            with self.assertRaises(OrchestratorError) as missing_reason:
                svc.ai_settings(session, {"revision": rev, "roster": roster_payload, "force": True})
            self.assertEqual(missing_reason.exception.details["reason"], "roster_force_reason_required")

            # force=True with explicit reason succeeds and records audit metadata
            forced = svc.ai_settings(
                session,
                {
                    "revision": rev,
                    "roster": roster_payload,
                    "force": True,
                    "reason": "upstream 429 outage failover",
                    "actor": "ops_lead",
                },
            )
            self.assertEqual(forced["revision"], rev + 1)
            with closing(sqlite3.connect(svc.database)) as db:
                meta_row = db.execute(
                    "SELECT change_meta FROM execution_ai_audit WHERE project_id=? AND revision=?",
                    (session.project_id, forced["revision"]),
                ).fetchone()
            meta = json.loads(meta_row[0])
            self.assertTrue(meta["forced_during_inflight"])
            self.assertEqual(meta["reason"], "upstream 429 outage failover")
            self.assertEqual(meta["actor"], "ops_lead")


if __name__ == "__main__":
    unittest.main()
