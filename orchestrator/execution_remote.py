"""Local shared-directory transport for the opt-in E1/E8 pilot."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
from pathlib import Path
from tempfile import NamedTemporaryFile

from .handoff_loader import stable_json_sha256
from .schemas import OrchestratorError

PROTOCOL = "exec-e1-e8-spool/v1"
ROUTES = {
    "orchestrator": {"group_dispatched", "task_package_tech_result", "project_review_result"},
    "execution": {"task_package_delivered"},
}
ENVELOPE_KEYS = {"event_id", "event_type", "interface_version", "source", "project_id",
                 "spec_version", "emitted_at", "emitted_by", "payload"}
FILENAME = re.compile(r"[0-9]{20}-[0-9a-f-]{36}\.json")
MAX_BYTES = 16 * 1024 * 1024


def check(condition, message):
    if not condition:
        raise OrchestratorError("ERR_EXEC_CONFLICT", message)


def payload_bytes(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False).encode("utf-8")


def _unique_map(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return obj


def _read(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("Expected a regular spool file")
    with path.open("rb") as stream:
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("Spool file exceeds 16 MiB")
    return json.loads(raw, object_pairs_hook=_unique_map)


def _write(path, obj):
    raw = payload_bytes(obj)
    if len(raw) > MAX_BYTES:
        raise ValueError("Spool file exceeds 16 MiB")
    stream = NamedTemporaryFile(dir=path.parent, prefix=".pending-", delete=False)
    pending = Path(stream.name)
    try:
        with stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(pending, path)
    finally:
        pending.unlink(missing_ok=True)


class ExecutionSpool:
    def __init__(self, config, base_dir):
        fields = {"role", "project_id", "spec_version", "channel_id", "directory", "send_key_env", "receive_key_env"}
        if (not isinstance(config, dict) or config.keys() != fields
                or not all(isinstance(value, str) and value for value in config.values())
                or config["role"] not in ROUTES):
            raise ValueError("execution_remote needs role, project_id, spec_version, channel_id, directory and two key environment names")
        self.role = config["role"]
        self.peer = next(role for role in ROUTES if role != self.role)
        self.project_id = config["project_id"]
        self.spec_version = config["spec_version"]
        self.channel_id = config["channel_id"]
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", self.channel_id):
            raise ValueError("execution_remote.channel_id must be a 1 to 64 character identifier")
        self.send_key = self._key(config["send_key_env"])
        self.receive_key = self._key(config["receive_key_env"])
        if hmac.compare_digest(self.send_key, self.receive_key):
            raise ValueError("execution_remote direction keys must differ")
        self.root = (base_dir / config["directory"]).resolve()
        for role in ROUTES:
            for kind in ("messages", "acks"):
                (self.root / role / kind).mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _key(name):
        raw = os.environ.get(name, "")
        if not re.fullmatch(r"[0-9a-fA-F]{64}", raw):
            raise ValueError(f"execution_remote key environment {name} must hold 32 bytes in hex")
        return bytes.fromhex(raw)

    def match(self, key):
        check(key == (self.project_id, self.spec_version), "远程 E1/E8 试点只接受配置绑定的项目和规格。")

    def binding(self):
        # Register the role and project in SQLite to prevent accidental reuse by
        # the opposite side or by the same-process adapter.
        return [PROTOCOL, self.channel_id, self.role, self.project_id, self.spec_version]

    def _sign(self, body):
        return {**body, "mac": hmac.digest(self.send_key, payload_bytes(body), hashlib.sha256).hex()}

    def _open(self, path, kind):
        obj = _read(path)
        check(isinstance(obj, dict), "远程信封格式无效。")
        mac = obj.pop("mac", None)
        expected = hmac.digest(self.receive_key, payload_bytes(obj), hashlib.sha256).hex()
        check(isinstance(mac, str) and bool(re.fullmatch(r"[0-9a-f]{64}", mac)) and hmac.compare_digest(mac, expected),
              "远程消息身份验证失败。")
        check(obj.get("protocol") == PROTOCOL and obj.get("channel_id") == self.channel_id
              and obj.get("kind") == kind and obj.get("sender") == self.peer
              and obj.get("recipient") == self.role, "远程消息方向或协议无效。")
        return obj

    def _header(self, kind):
        return {"protocol": PROTOCOL, "channel_id": self.channel_id, "kind": kind,
                "sender": self.role, "recipient": self.peer}

    def _message(self, seq, event, attachment):
        return {**self._header("message"), "sequence": seq, "event": event, "attachment": attachment}

    def publish(self, db, key, errors):
        messages = self.root / self.role / "messages"
        acks = self.root / self.peer / "acks"
        pending = db.execute(
            "SELECT seq, event, attachment FROM execution_remote_outbox "
            "WHERE project_id=? AND spec_version=? AND acknowledged=0 ORDER BY seq", key,
        ).fetchall()
        confirmed = 0
        for seq, event, attachment in pending:
            message = self._message(seq, json.loads(event), json.loads(attachment))
            event_id = message["event"]["event_id"]
            name = f"{seq:020d}-{event_id}.json"
            target, ack = messages / name, acks / name
            if ack.exists():
                try:
                    self._verify_ack(ack, message, key)
                except (OSError, ValueError, OrchestratorError) as exc:
                    errors.append({"file": name, "reason": str(exc)})
                else:
                    with db:
                        db.execute("UPDATE execution_remote_outbox SET acknowledged=1 WHERE seq=?", (seq,))
                    confirmed += 1
                    continue
            # Recreate a missing or damaged message from the durable outbox.
            try:
                signed = self._sign(message)
                if not _read_matches(target, signed):
                    _write(target, signed)
            except (OSError, ValueError) as exc:
                errors.append({"file": name, "reason": str(exc)})
        return confirmed

    def _verify_ack(self, path, message, key):
        receipt = self._open(path, "ack")
        check(receipt == {"protocol": PROTOCOL, "channel_id": self.channel_id, "kind": "ack",
                          "sender": self.peer, "recipient": self.role,
                          "project_id": key[0], "spec_version": key[1], "event_id": message["event"]["event_id"],
                          "message_sha256": stable_json_sha256(message)},
              "消费确认未绑定原远程消息。")

    def incoming(self):
        return sorted(path for path in (self.root / self.peer / "messages").glob("*.json")
                      if FILENAME.fullmatch(path.name))

    def decode(self, path, key):
        message = self._open(path, "message")
        event = message.get("event")
        check(set(message) == {"protocol", "channel_id", "kind", "sender", "recipient", "sequence", "event", "attachment"}
              and isinstance(event, dict) and set(event) == ENVELOPE_KEYS
              and isinstance(event["payload"], dict) and isinstance(message["attachment"], dict),
              "远程 exec-v2 信封格式无效。")
        sequence = message["sequence"]
        check(type(sequence) is int and sequence > 0 and int(path.name[:20]) == sequence
              and event["source"] == self.peer and isinstance(event["event_type"], str)
              and event["event_type"] in ROUTES[self.peer]
              and event["interface_version"] == "exec-v2"
              and (event["project_id"], event["spec_version"]) == key
              and path.name[21:-5] == event["event_id"], "远程事件类型、身份、项目或规格不匹配。")
        return sequence, event, message["attachment"], stable_json_sha256(message)

    def ack(self, path, key, event_id, digest):
        target = self.root / self.role / "acks" / path.name
        body = {**self._header("ack"), "project_id": key[0], "spec_version": key[1],
                "event_id": event_id, "message_sha256": digest}
        signed = self._sign(body)
        if not _read_matches(target, signed):
            _write(target, signed)


def _read_matches(path, expected):
    try:
        return _read(path) == expected
    except (OSError, ValueError):
        return False
