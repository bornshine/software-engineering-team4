"""Protocol / auth security regression tests (P2-1, P2-2, P2-4 protocol parts).

Covers:
- HMAC event-envelope signing / verification and shared-key env resolution.
- HttpProtocolRemote.decode_event rejects forged / tampered / unsigned events.
- HttpExecutionChannel signs outgoing events when a shared key is configured.
- HttpExecutionChannel.poll_incoming paginates past >100 unacknowledged rows,
  preserves cursors and quarantines protocol-invalid poison messages.
- run_all.prepare_runtime_env keeps ORCHESTRATOR_API_TOKEN / SE_ORCHESTRATOR_KEY
  consistent for child processes.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

from execution_plane.remote import HttpProtocolRemote
from orchestrator.execution_channel import HttpExecutionChannel
from se_contracts.hashing import stable_json_sha256
from se_contracts.protocol import (
    ENVELOPE_KEYS,
    INTERFACE_VERSION_V3,
    ROUTES_V2,
    OrchestratorError,
    protocol_key_from_env,
    protocol_key_material,
    protocol_signature_required,
    sign_event_envelope,
    verify_event_envelope,
)
import run_all

PROJECT = "xiyou-nverguo"
SPEC = "v1.0.0"
KEY = bytes.fromhex("ab" * 32)


def _make_event(
    event_type: str = "task_package_delivered",
    *,
    source: str = "execution",
    project_id: str = PROJECT,
    spec_version: str = SPEC,
    payload: Dict[str, Any] | None = None,
    event_id: str | None = None,
) -> Dict[str, Any]:
    return {
        "event_id": event_id or str(uuid4()),
        "event_type": event_type,
        "interface_version": INTERFACE_VERSION_V3,
        "source": source,
        "project_id": project_id,
        "spec_version": spec_version,
        "emitted_at": "2026-12-17T00:00:00Z",
        "emitted_by": "execution",
        "payload": payload if payload is not None else {"group_id": "G-1"},
    }


def _raw_message(seq: int, event: Dict[str, Any], attachment: Dict[str, Any] | None = None) -> Dict[str, Any]:
    att = attachment if attachment is not None else {}
    return {
        "sequence": seq,
        "event": event,
        "attachment": att,
        "digest": stable_json_sha256({"event": event, "attachment": att}),
    }


class _FakeL3State:
    def __init__(self) -> None:
        self.messages: List[Dict[str, Any]] = []
        self.acked: set[str] = set()
        self.poll_requests: List[Dict[str, int]] = []
        self.sent_bodies: List[Dict[str, Any]] = []
        self.include_has_more = False


def _make_fake_l3_server(state: _FakeL3State):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send_json(self, code: int, obj: Dict[str, Any]) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_body(self) -> Dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path.endswith("/execution/protocol/poll"):
                qs = parse_qs(parsed.query)
                after_seq = int((qs.get("after_seq") or ["0"])[0])
                limit = int((qs.get("limit") or ["100"])[0])
                state.poll_requests.append({"after_seq": after_seq, "limit": limit})
                remaining = sorted(
                    (
                        m
                        for m in state.messages
                        if isinstance(m.get("sequence"), int)
                        and m["sequence"] > after_seq
                        and m["event"]["event_id"] not in state.acked
                    ),
                    key=lambda m: m["sequence"],
                )
                page = remaining[:limit]
                body: Dict[str, Any] = {"messages": page}
                if state.include_has_more:
                    body["has_more"] = len(remaining) > len(page)
                self._send_json(200, body)
                return
            self._send_json(404, {"message": "not found"})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            body = self._read_body()
            if parsed.path.endswith("/execution/protocol/send"):
                state.sent_bodies.append(body)
                self._send_json(200, {"sequence": len(state.sent_bodies)})
                return
            if parsed.path.endswith("/execution/protocol/ack"):
                eid = str(body.get("event_id") or "")
                state.acked.add(eid)
                self._send_json(200, {"acknowledged": True})
                return
            self._send_json(404, {"message": "not found"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


class ProtocolSignatureTest(unittest.TestCase):
    def test_sign_verify_roundtrip_and_tamper_detection(self) -> None:
        event = _make_event()
        attachment = {"artifacts": {"TECH-001": {"files": []}}}
        signed = sign_event_envelope(event, attachment, KEY)
        self.assertIn("mac", signed)
        self.assertEqual(set(signed), ENVELOPE_KEYS | {"mac"})
        verified = verify_event_envelope(signed, attachment, KEY, require_signature=True)
        self.assertEqual(verified, event)
        self.assertNotIn("mac", verified)

        # Tampering event payload or attachment must fail verification.
        tampered_event = json.loads(json.dumps(signed))
        tampered_event["payload"]["group_id"] = "G-EVIL"
        with self.assertRaises(OrchestratorError):
            verify_event_envelope(tampered_event, attachment, KEY, require_signature=True)
        with self.assertRaises(OrchestratorError):
            verify_event_envelope(signed, {"artifacts": {}}, KEY, require_signature=True)
        # Wrong key / malformed mac / missing mac under strict mode.
        with self.assertRaises(OrchestratorError):
            verify_event_envelope(signed, attachment, bytes.fromhex("cd" * 32), require_signature=True)
        bad_mac = dict(signed, mac="not-hex")
        with self.assertRaises(OrchestratorError):
            verify_event_envelope(bad_mac, attachment, KEY, require_signature=True)
        with self.assertRaises(OrchestratorError):
            verify_event_envelope(event, attachment, KEY, require_signature=True)
        # Non-strict local mode still allows unsigned events when no mac present.
        self.assertEqual(verify_event_envelope(event, attachment, None), event)
        # A signed event cannot be verified without a key.
        with self.assertRaises(OrchestratorError):
            verify_event_envelope(signed, attachment, None)

    def test_env_key_resolution_and_strict_switch(self) -> None:
        hex_key = "11" * 32
        env = {"SE_EXECUTION_KEY": hex_key}
        self.assertEqual(protocol_key_from_env(environ=env), bytes.fromhex(hex_key))
        env = {"ORCHESTRATOR_API_TOKEN": "plain-token"}
        self.assertEqual(
            protocol_key_from_env(environ=env),
            protocol_key_material("plain-token"),
        )
        # Precedence: SE_ORCHESTRATOR_KEY > ORCHESTRATOR_API_TOKEN > SE_EXECUTION_KEY.
        env = {
            "SE_ORCHESTRATOR_KEY": "orch-key",
            "ORCHESTRATOR_API_TOKEN": "token",
            "SE_EXECUTION_KEY": "exec-key",
        }
        self.assertEqual(protocol_key_from_env(environ=env), protocol_key_material("orch-key"))
        self.assertEqual(protocol_key_from_env(("SE_EXECUTION_KEY",), env), protocol_key_material("exec-key"))
        self.assertIsNone(protocol_key_from_env(environ={}))
        self.assertFalse(protocol_signature_required(environ={}))
        self.assertTrue(protocol_signature_required(environ={"SE_PROTOCOL_REQUIRE_SIGNATURE": "1"}))
        self.assertTrue(protocol_signature_required(environ={"SE_HTTP_BRIDGE_REQUIRE_SIGNATURE": "true"}))
        self.assertFalse(protocol_signature_required(environ={"SE_PROTOCOL_REQUIRE_SIGNATURE": "0"}))
        self.assertTrue(protocol_signature_required(explicit=True, environ={}))


class HttpProtocolRemoteAuthTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="se-proto-sec-")
        self.addCleanup(self.tmp.cleanup)
        self.state_root = Path(self.tmp.name) / "l3_state"

    def test_decode_event_accepts_valid_signature_and_rejects_forgery(self) -> None:
        remote = HttpProtocolRemote(self.state_root, protocol_key=KEY)
        event = _make_event(event_type="group_dispatched", source="orchestrator", payload={"group_id": "TG-1"})
        attachment = {"handoff_dir": "fixtures/handoff/xiyou-nverguo/v1.0.0"}
        signed = sign_event_envelope(event, attachment, KEY)
        digest = remote.decode_event(signed, attachment, (PROJECT, SPEC))
        self.assertEqual(digest, stable_json_sha256({"event": event, "attachment": attachment}))

        # Tampered event / attachment / forged mac / wrong source.
        tampered = json.loads(json.dumps(signed))
        tampered["payload"]["group_id"] = "TG-EVIL"
        with self.assertRaises(OrchestratorError):
            remote.decode_event(tampered, attachment, (PROJECT, SPEC))
        with self.assertRaises(OrchestratorError):
            remote.decode_event(signed, {"handoff_dir": "elsewhere"}, (PROJECT, SPEC))
        forged = sign_event_envelope(event, attachment, bytes.fromhex("22" * 32))
        with self.assertRaises(OrchestratorError):
            remote.decode_event(forged, attachment, (PROJECT, SPEC))
        wrong_source = _make_event(event_type="group_dispatched", source="execution", payload={"group_id": "TG-1"})
        with self.assertRaises(OrchestratorError):
            remote.decode_event(sign_event_envelope(wrong_source, attachment, KEY), attachment, (PROJECT, SPEC))
        wrong_project = _make_event(
            event_type="group_dispatched", source="orchestrator", project_id="other", payload={"group_id": "TG-1"}
        )
        with self.assertRaises(OrchestratorError):
            remote.decode_event(sign_event_envelope(wrong_project, attachment, KEY), attachment, (PROJECT, SPEC))
        # When a key is configured, unsigned events are rejected.
        with self.assertRaises(OrchestratorError):
            remote.decode_event(event, attachment, (PROJECT, SPEC))

    def test_decode_event_without_key_backward_compatible_and_strict_mode(self) -> None:
        remote = HttpProtocolRemote(self.state_root, protocol_key="")
        event = _make_event(event_type="group_dispatched", source="orchestrator", payload={"group_id": "TG-1"})
        attachment: Dict[str, Any] = {}
        digest = remote.decode_event(event, attachment, (PROJECT, SPEC))
        self.assertEqual(digest, stable_json_sha256({"event": event, "attachment": attachment}))
        signed = sign_event_envelope(event, attachment, KEY)
        with self.assertRaises(OrchestratorError):
            remote.decode_event(signed, attachment, (PROJECT, SPEC))

        with patch.dict(os.environ, {"SE_PROTOCOL_REQUIRE_SIGNATURE": "1"}):
            with self.assertRaises(ValueError):
                HttpProtocolRemote(self.state_root, protocol_key="", key_envs=())
        with patch.dict(
            os.environ,
            {"SE_PROTOCOL_REQUIRE_SIGNATURE": "1", "SE_ORCHESTRATOR_KEY": KEY.hex()},
        ):
            strict_remote = HttpProtocolRemote(self.state_root, key_envs=("SE_ORCHESTRATOR_KEY",))
            self.assertTrue(strict_remote.require_signature)
            with self.assertRaises(OrchestratorError):
                strict_remote.decode_event(event, attachment, (PROJECT, SPEC))
            self.assertEqual(
                strict_remote.decode_event(sign_event_envelope(event, attachment, KEY), attachment, (PROJECT, SPEC)),
                stable_json_sha256({"event": event, "attachment": attachment}),
            )


class HttpExecutionChannelProtocolTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="se-http-chan-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = _FakeL3State()
        self.server, self.thread = _make_fake_l3_server(self.state)
        self.addCleanup(self._stop_server)
        self.base_url = f"http://127.0.0.1:{self.server.server_port}"

    def _stop_server(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def test_send_event_signs_envelope_when_key_configured(self) -> None:
        channel = HttpExecutionChannel(
            self.base_url,
            blob_root=self.root / "blobs",
            protocol_key=KEY,
        )
        payload = {"group_id": "TG-1"}
        attachment = {"handoff_dir": "fixtures/handoff/xiyou-nverguo/v1.0.0"}
        channel.send_event(PROJECT, SPEC, "group_dispatched", payload, attachment=attachment)
        self.assertEqual(len(self.state.sent_bodies), 1)
        body = self.state.sent_bodies[0]
        self.assertIn("mac", body["event"])
        verified = verify_event_envelope(body["event"], body["attachment"], KEY, require_signature=True)
        self.assertEqual(verified["payload"], payload)
        self.assertEqual(verified["source"], "orchestrator")
        # L3-side decoder accepts the exact wire message produced by L2.
        remote = HttpProtocolRemote(self.root / "l3", protocol_key=KEY)
        self.assertTrue(remote.decode_event(body["event"], body["attachment"], (PROJECT, SPEC)))
        # Tampering the attachment invalidates the signature.
        with self.assertRaises(OrchestratorError):
            verify_event_envelope(body["event"], {"handoff_dir": "tampered"}, KEY, require_signature=True)

        unsigned = HttpExecutionChannel(self.base_url, blob_root=self.root / "blobs2", protocol_key="")
        unsigned.send_event(PROJECT, SPEC, "group_dispatched", payload)
        self.assertNotIn("mac", self.state.sent_bodies[1]["event"])

    def test_poll_paginates_over_100_messages_and_preserves_cursor(self) -> None:
        self.state.messages = [
            _raw_message(seq, _make_event(event_id=f"e-{seq}", payload={"group_id": f"G-{seq}"}))
            for seq in range(1, 151)
        ]
        channel = HttpExecutionChannel(
            self.base_url,
            blob_root=self.root / "blobs",
            protocol_key="",
        )
        messages, errors = channel.poll_incoming(PROJECT, SPEC)
        self.assertEqual(errors, [])
        self.assertEqual(len(messages), 150)
        self.assertEqual([m["sequence"] for m in messages], list(range(1, 151)))
        self.assertEqual(
            [r["after_seq"] for r in self.state.poll_requests],
            [0, 100],
        )
        for msg in messages:
            channel.ack_incoming(PROJECT, SPEC, msg)
        self.assertEqual(len(self.state.acked), 150)
        self.assertEqual(channel.poll_cursor(PROJECT, SPEC), 150)
        self.assertEqual(self.state.poll_requests[-1]["limit"], 100)

        # Next poll resumes from the persisted cursor, not 0.
        more, errors2 = channel.poll_incoming(PROJECT, SPEC)
        self.assertEqual((more, errors2), ([], []))
        self.assertEqual(self.state.poll_requests[-1]["after_seq"], 150)

    def test_poll_honors_has_more_false_even_with_full_page(self) -> None:
        self.state.messages = [
            _raw_message(seq, _make_event(event_id=f"hm-{seq}"))
            for seq in range(1, 101)
        ]
        self.state.include_has_more = True
        channel = HttpExecutionChannel(self.base_url, blob_root=self.root / "blobs", protocol_key="")
        messages, errors = channel.poll_incoming(PROJECT, SPEC)
        self.assertEqual(errors, [])
        self.assertEqual(len(messages), 100)
        self.assertEqual(len(self.state.poll_requests), 1)
        self.assertEqual(self.state.poll_requests[0]["after_seq"], 0)

    def test_poll_quarantines_poison_message_and_keeps_later_messages_visible(self) -> None:
        poison = _raw_message(1, _make_event(event_id="poison", source="orchestrator"))
        good = [
            _raw_message(seq, _make_event(event_id=f"ok-{seq}", payload={"group_id": f"G-{seq}"}))
            for seq in range(2, 102)
        ]
        self.state.messages = [poison, *good]
        channel = HttpExecutionChannel(self.base_url, blob_root=self.root / "blobs", protocol_key="")
        messages, errors = channel.poll_incoming(PROJECT, SPEC)
        self.assertEqual(len(messages), 100)
        self.assertEqual([m["sequence"] for m in messages], list(range(2, 102)))
        self.assertEqual(len(errors), 1)
        self.assertTrue(errors[0]["rejected"])
        self.assertTrue(errors[0]["quarantined"])
        self.assertEqual(errors[0]["sequence"], 1)
        self.assertEqual(len(channel.rejected_messages), 1)
        self.assertEqual([r["after_seq"] for r in self.state.poll_requests], [0, 100])

        for msg in messages:
            channel.ack_incoming(PROJECT, SPEC, msg)
        self.assertEqual(channel.poll_cursor(PROJECT, SPEC), 101)
        # Poison row remains unacked on L3, but the cursor skips it and no
        # longer consumes the poll window or repeats the error.
        self.assertNotIn("poison", self.state.acked)
        more, errors2 = channel.poll_incoming(PROJECT, SPEC)
        self.assertEqual((more, errors2), ([], []))
        self.assertEqual(self.state.poll_requests[-1]["after_seq"], 101)

    def test_poll_rejects_forged_signature_and_respects_strict_incoming_mode(self) -> None:
        event = _make_event(event_id="signed-1")
        attachment = {"artifacts": {}}
        signed = sign_event_envelope(event, attachment, KEY)
        self.state.messages = [_raw_message(1, signed, attachment)]
        channel = HttpExecutionChannel(
            self.base_url,
            blob_root=self.root / "blobs",
            protocol_key=KEY,
        )
        messages, errors = channel.poll_incoming(PROJECT, SPEC)
        self.assertEqual(errors, [])
        self.assertEqual(len(messages), 1)
        self.assertNotIn("mac", messages[0]["event"])
        channel.ack_incoming(PROJECT, SPEC, messages[0])

        forged_event = dict(event, event_id="forged-1")
        forged = sign_event_envelope(forged_event, attachment, bytes.fromhex("ef" * 32))
        self.state.messages.append(_raw_message(2, forged, attachment))
        messages2, errors2 = channel.poll_incoming(PROJECT, SPEC)
        self.assertEqual(messages2, [])
        self.assertEqual(len(errors2), 1)
        self.assertTrue(errors2[0]["rejected"])
        self.assertEqual(errors2[0]["sequence"], 2)

        # Strict incoming mode rejects unsigned L3 responses.
        unsigned = _raw_message(3, _make_event(event_id="unsigned-1"), {})
        self.state.messages.append(unsigned)
        strict = HttpExecutionChannel(
            self.base_url,
            blob_root=self.root / "blobs-strict",
            protocol_key=KEY,
            require_incoming_signature=True,
        )
        # Strict channel starts at cursor 0; seq1/2 are already quarantined? No,
        # seq1 is acked and seq2 forged is still unacked. It must reject both
        # seq2 (bad mac) and seq3 (unsigned), never accepting unsigned data.
        messages3, errors3 = strict.poll_incoming(PROJECT, SPEC)
        self.assertEqual(messages3, [])
        self.assertTrue(any(e.get("sequence") == 3 and e.get("rejected") for e in errors3))
        self.assertTrue(all(e.get("rejected") for e in errors3 if "sequence" in e))

    def test_poll_cursor_waits_for_ack_before_advancing_past_valid_message(self) -> None:
        self.state.messages = [
            _raw_message(seq, _make_event(event_id=f"wait-{seq}"))
            for seq in range(1, 4)
        ]
        channel = HttpExecutionChannel(self.base_url, blob_root=self.root / "blobs", protocol_key="")
        messages, errors = channel.poll_incoming(PROJECT, SPEC)
        self.assertEqual((len(messages), errors), (3, []))
        # No acks yet: cursor must not skip unacknowledged valid messages.
        self.assertEqual(channel.poll_cursor(PROJECT, SPEC), 0)
        channel.ack_incoming(PROJECT, SPEC, messages[0])
        self.assertEqual(channel.poll_cursor(PROJECT, SPEC), 1)
        channel.ack_incoming(PROJECT, SPEC, messages[1])
        channel.ack_incoming(PROJECT, SPEC, messages[2])
        self.assertEqual(channel.poll_cursor(PROJECT, SPEC), 3)


class RunAllEnvConsistencyTest(unittest.TestCase):
    def test_prepare_runtime_env_unifies_token_and_orchestrator_key(self) -> None:
        shared_dir = Path("/tmp/shared") if os.name != "nt" else Path("C:/tmp/shared")
        env = run_all.prepare_runtime_env({}, shared_dir)
        self.assertEqual(env["ORCHESTRATOR_API_TOKEN"], env["SE_ORCHESTRATOR_KEY"])
        self.assertRegex(env["SE_ORCHESTRATOR_KEY"], r"^[0-9a-f]{64}$")
        self.assertRegex(env["SE_EXECUTION_KEY"], r"^[0-9a-f]{64}$")
        self.assertEqual(env["SE_SHARED_BLOB_DIR"], str(shared_dir))
        self.assertEqual(
            protocol_key_from_env(environ=env),
            protocol_key_material(env["ORCHESTRATOR_API_TOKEN"]),
        )

    def test_prepare_runtime_env_preserves_existing_values(self) -> None:
        shared_dir = Path("C:/tmp/shared") if os.name == "nt" else Path("/tmp/shared")
        base = {
            "ORCHESTRATOR_API_TOKEN": "tok-123",
            "SE_EXECUTION_KEY": "22" * 32,
        }
        original = dict(base)
        env = run_all.prepare_runtime_env(base, shared_dir)
        self.assertEqual(env["ORCHESTRATOR_API_TOKEN"], "tok-123")
        self.assertEqual(env["SE_ORCHESTRATOR_KEY"], "tok-123")
        self.assertEqual(env["SE_EXECUTION_KEY"], "22" * 32)
        self.assertEqual(base, original)  # caller env is not mutated

        env2 = run_all.prepare_runtime_env({"SE_ORCHESTRATOR_KEY": "legacy-key"}, shared_dir)
        self.assertEqual(env2["ORCHESTRATOR_API_TOKEN"], "legacy-key")
        self.assertEqual(env2["SE_ORCHESTRATOR_KEY"], "legacy-key")

        env3 = run_all.prepare_runtime_env({"SE_EXECUTION_KEY": "exec-only-key"}, shared_dir)
        self.assertEqual(env3["ORCHESTRATOR_API_TOKEN"], "exec-only-key")
        self.assertEqual(env3["SE_ORCHESTRATOR_KEY"], "exec-only-key")
        self.assertEqual(env3["SE_EXECUTION_KEY"], "exec-only-key")

        env4 = run_all.prepare_runtime_env(
            {"ORCHESTRATOR_API_TOKEN": "new-token", "SE_ORCHESTRATOR_KEY": "old-key"},
            shared_dir,
        )
        self.assertEqual(env4["ORCHESTRATOR_API_TOKEN"], "new-token")
        self.assertEqual(env4["SE_ORCHESTRATOR_KEY"], "new-token")


if __name__ == "__main__":
    unittest.main()
