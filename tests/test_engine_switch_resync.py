"""Regression tests for Backlog 4.6: L2 pre-merge L3 reload-binding reconciliation."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List

from orchestrator.engine import OrchestratorEngine
from orchestrator.execution_channel import HttpExecutionChannel
from se_contracts.schemas import OrchestratorError
from se_contracts.state_owner import force_rmtree

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_V1 = REPO_ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"


def _make_config(root: Path) -> Dict[str, Any]:
    return {
        "state_root": str(root / "state"),
        "workspace_root": str(root / "workspace"),
        "policy": {"max_attempts": 3, "human_spot_check": []},
        "budget": {"project_cost_cap": 50.0, "project_call_cap": 2000, "per_attempt_call_cap": 40},
        "test_mode": {"all_workers_mock": True},
    }


class _FakeL3Server:
    """Minimal HTTP server simulating L3 protocol/send and reload-binding endpoints."""

    def __init__(self, *, reload_status: int = 200, fail_first_send_409: bool = True) -> None:
        self.reload_status = reload_status
        self.fail_first_send_409 = fail_first_send_409
        self.reload_calls: List[Dict[str, Any]] = []
        self.send_calls: List[Dict[str, Any]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _read_json(self) -> Dict[str, Any]:
                length = int(self.headers.get("Content-Length") or 0)
                if length <= 0:
                    return {}
                return json.loads(self.rfile.read(length).decode("utf-8"))

            def _write_json(self, code: int, obj: Dict[str, Any]) -> None:
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self) -> None:  # noqa: N802
                body = self._read_json()
                if self.path.endswith("/reload-binding"):
                    outer.reload_calls.append({"path": self.path, "body": body})
                    if outer.reload_status == 200:
                        self._write_json(200, {"ok": True, "reloaded": True})
                    else:
                        self._write_json(
                            outer.reload_status,
                            {"code": "ERR_EXEC_CONFLICT", "message": "already merged"},
                        )
                    return
                if self.path.endswith("/execution/protocol/send"):
                    outer.send_calls.append({"path": self.path, "body": body})
                    if outer.fail_first_send_409 and len(outer.send_calls) == 1:
                        self._write_json(
                            409,
                            {"code": "ERR_EXEC_CONFLICT", "message": "stale engine/plan binding"},
                        )
                        return
                    self._write_json(200, {"ok": True, "sequence": len(outer.send_calls)})
                    return
                self._write_json(404, {"message": f"unexpected path: {self.path}"})

            def do_GET(self) -> None:  # noqa: N802
                self._write_json(200, {"messages": [], "has_more": False})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}"
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(timeout=3.0)


class TestEngineSwitchResync(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="orch_resync_"))
        self._server: _FakeL3Server | None = None

    def tearDown(self) -> None:
        if self._server is not None:
            self._server.close()
        force_rmtree(self._tmp)

    def _new_engine(self, server: _FakeL3Server) -> OrchestratorEngine:
        channel = HttpExecutionChannel(server.base_url, request_attempts=1)
        eng = OrchestratorEngine(
            _make_config(self._tmp),
            base_dir=REPO_ROOT,
            force_mock=True,
            channel=channel,
            integration_owner="orchestrator",
        )
        eng.load_project(FIXTURE_V1, engine_plugin_id="web-canvas-ts")
        eng.apply_gate_decision(PROJECT, "G1", {"option": "confirm"})
        return eng

    def test_pre_merge_409_triggers_reload_binding_and_retries_e1(self) -> None:
        self._server = _FakeL3Server(reload_status=200, fail_first_send_409=True)
        self._server.start()
        eng = self._new_engine(self._server)

        result = eng.dispatch_ready_groups(PROJECT)

        self.assertEqual(len(result["dispatched_groups"]), 1, result)
        self.assertFalse(result.get("dispatch_errors"), result)
        self.assertEqual(len(self._server.reload_calls), 1)
        self.assertEqual(len(self._server.send_calls), 2)

        reload_call = self._server.reload_calls[0]
        self.assertEqual(
            reload_call["path"],
            f"/execution/api/projects/{PROJECT}/reload-binding",
        )
        self.assertEqual(reload_call["body"]["engine_plugin_id"], "web-canvas-ts")
        self.assertTrue(reload_call["body"]["handoff_dir"])
        self.assertIn("plan_sha256", reload_call["body"])

        # Same event_id is reused on retry for idempotency
        first_ev = self._server.send_calls[0]["body"]["event"]["event_id"]
        second_ev = self._server.send_calls[1]["body"]["event"]["event_id"]
        self.assertEqual(first_ev, second_ev)

        events = eng.store.read_events(PROJECT)
        self.assertTrue(
            any(ev.get("event_type") == "L3_BINDING_AUTO_RECONCILED" for ev in events),
            [ev.get("event_type") for ev in events],
        )
        session = eng._load_session(PROJECT)
        bundle = eng._get_bundle(session)
        state = eng._load_e1_e8_state(session, bundle)
        gid = result["dispatched_groups"][0]
        self.assertTrue(state["dispatched"][gid].get("binding_reconciled_at"))

    def test_reload_binding_409_does_not_loop_and_surfaces_conflict(self) -> None:
        self._server = _FakeL3Server(reload_status=409, fail_first_send_409=True)
        self._server.start()
        eng = self._new_engine(self._server)

        result = eng.dispatch_ready_groups(PROJECT)

        self.assertEqual(result["dispatched_groups"], [])
        self.assertEqual(len(result.get("dispatch_errors") or []), 1)
        err = result["dispatch_errors"][0]
        self.assertEqual(err["code"], "ERR_EXEC_CONFLICT")
        self.assertEqual(err["http_status"], 409)
        # Exactly one reload attempt and one send attempt (no infinite retry loop)
        self.assertEqual(len(self._server.reload_calls), 1)
        self.assertEqual(len(self._server.send_calls), 1)

        events = eng.store.read_events(PROJECT)
        self.assertFalse(any(ev.get("event_type") == "L3_BINDING_AUTO_RECONCILED" for ev in events))
        self.assertTrue(any(ev.get("event_type") == "E1_GROUP_DISPATCH_FAILED" for ev in events))

    def test_already_merged_group_skips_reload_binding(self) -> None:
        self._server = _FakeL3Server(reload_status=200, fail_first_send_409=True)
        self._server.start()
        eng = self._new_engine(self._server)

        session = eng._load_session(PROJECT)
        bundle = eng._get_bundle(session)
        state = eng._load_e1_e8_state(session, bundle)
        state["dispatched"]["TG-PRIOR-MERGED"] = {"group_id": "TG-PRIOR-MERGED", "status": "MILESTONE_ACTIVE"}
        eng._save_e1_e8_state(PROJECT, state)

        # Direct call to helper must refuse when any group is already merged.
        reloaded, resp = eng._try_reload_l3_binding(PROJECT, session, state, {"attachment": {}})
        self.assertFalse(reloaded)
        self.assertIsNone(resp)
        self.assertEqual(len(self._server.reload_calls), 0)

        # Non-409 conflict must not trigger reload-binding either.
        class _BadChannel:
            mode = "http"
            base_url = self._server.base_url

            def send_event(self, *args: Any, **kwargs: Any) -> None:
                raise OrchestratorError("ERR_EXEC_CONFLICT", "bad request", {"http_status": 400})

        eng.channel = _BadChannel()  # type: ignore[assignment]
        result = eng.dispatch_ready_groups(PROJECT)
        self.assertEqual(result["dispatched_groups"], [])
        self.assertEqual(len(self._server.reload_calls), 0)


if __name__ == "__main__":
    unittest.main()
