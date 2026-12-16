"""HMAC-authenticated shared-directory transport supporting protocol v1 and v2 (with ArtifactBlobStore)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

from se_contracts.hashing import stable_json_sha256
from se_contracts.protocol import (
    ENVELOPE_KEYS,
    FILENAME_RE,
    INTERFACE_VERSION_V2,
    INTERFACE_VERSION_V3,
    MAX_MESSAGE_BYTES,
    PROTOCOL_V1,
    PROTOCOL_V2,
    ROUTES_V2,
    SUPPORTED_PROTOCOLS,
    ArtifactBlobStore,
    payload_bytes,
    protocol_key_from_env,
    protocol_key_material,
    protocol_signature_required,
    verify_event_envelope,
)
from se_contracts.schemas import OrchestratorError

PROTOCOL = PROTOCOL_V1
ROUTES = ROUTES_V2
FILENAME = FILENAME_RE
MAX_BYTES = MAX_MESSAGE_BYTES
SUPPORTED_INTERFACES = {INTERFACE_VERSION_V2, INTERFACE_VERSION_V3}


def check(condition, message):
    if not condition:
        raise OrchestratorError("ERR_EXEC_CONFLICT", message)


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


def _read_matches(path, expected):
    try:
        return _read(path) == expected
    except (OSError, ValueError):
        return False


class ExecutionSpool:
    """Durable bidirectional HMAC-SHA256 spool with content-addressed ArtifactBlobStore."""

    http_bridge = False

    def __init__(self, config, base_dir):
        required = {"role", "project_id", "spec_version", "channel_id", "directory", "send_key_env", "receive_key_env"}
        optional = {"protocol", "allow_spec_upgrade"}
        if (
            not isinstance(config, dict)
            or not required <= set(config.keys()) <= (required | optional)
            or not all(isinstance(config[k], str) and config[k] for k in required)
            or config["role"] not in ROUTES
        ):
            raise ValueError(
                "execution_remote needs role, project_id, spec_version, channel_id, directory and two key environment names"
            )
        self.role = config["role"]
        self.peer = next(role for role in ROUTES if role != self.role)
        self.project_id = config["project_id"]
        self.spec_version = config["spec_version"]
        self.channel_id = config["channel_id"]
        self.protocol = config.get("protocol", PROTOCOL_V2)
        self.allow_spec_upgrade = bool(config.get("allow_spec_upgrade", True))
        if self.protocol not in SUPPORTED_PROTOCOLS:
            raise ValueError(f"Unsupported execution_remote protocol: {self.protocol}")
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", self.channel_id):
            raise ValueError("execution_remote.channel_id must be a 1 to 64 character identifier")
        self.send_key = self._key(config["send_key_env"])
        self.receive_key = self._key(config["receive_key_env"])
        if hmac.compare_digest(self.send_key, self.receive_key):
            raise ValueError("execution_remote direction keys must differ")
        self.root = (base_dir / config["directory"]).resolve()
        self.blob_store = ArtifactBlobStore(self.root / "artifacts")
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
        if self.allow_spec_upgrade:
            check(key[0] == self.project_id, "远程 E1/E8 通道只接受配置绑定的项目。")
            return
        check(key == (self.project_id, self.spec_version), "远程 E1/E8 试点只接受配置绑定的项目和规格。")

    def binding(self):
        return [self.protocol, self.channel_id, self.role, self.project_id, self.spec_version]

    def owns_key(self, key):
        """Return whether this channel stores messages for the project/spec key."""
        return key == (self.project_id, self.spec_version)

    def _sign(self, body):
        return {**body, "mac": hmac.digest(self.send_key, payload_bytes(body), hashlib.sha256).hex()}

    def _open(self, path, kind):
        obj = _read(path)
        check(isinstance(obj, dict), "远程信封格式无效。")
        mac = obj.pop("mac", None)
        expected = hmac.digest(self.receive_key, payload_bytes(obj), hashlib.sha256).hex()
        check(
            isinstance(mac, str) and bool(re.fullmatch(r"[0-9a-f]{64}", mac)) and hmac.compare_digest(mac, expected),
            "远程消息身份验证失败。",
        )
        check(
            obj.get("protocol") in SUPPORTED_PROTOCOLS
            and obj.get("channel_id") == self.channel_id
            and obj.get("kind") == kind
            and obj.get("sender") == self.peer
            and obj.get("recipient") == self.role,
            "远程消息方向或协议无效。",
        )
        return obj

    def _header(self, kind):
        return {
            "protocol": self.protocol,
            "channel_id": self.channel_id,
            "kind": kind,
            "sender": self.role,
            "recipient": self.peer,
        }

    def _message(self, seq, event, attachment):
        return {**self._header("message"), "sequence": seq, "event": event, "attachment": attachment}

    def publish(self, db, key, errors):
        messages = self.root / self.role / "messages"
        acks = self.root / self.peer / "acks"
        pending = db.execute(
            "SELECT seq, event, attachment FROM execution_remote_outbox "
            "WHERE project_id=? AND spec_version=? AND acknowledged=0 ORDER BY seq",
            key,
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
            try:
                signed = self._sign(message)
                if not _read_matches(target, signed):
                    _write(target, signed)
            except (OSError, ValueError) as exc:
                errors.append({"file": name, "reason": str(exc)})
        return confirmed

    def _verify_ack(self, path, message, key):
        receipt = self._open(path, "ack")
        check(
            receipt.get("protocol") in SUPPORTED_PROTOCOLS
            and receipt.get("channel_id") == self.channel_id
            and receipt.get("kind") == "ack"
            and receipt.get("sender") == self.peer
            and receipt.get("recipient") == self.role
            and receipt.get("project_id") == key[0]
            and receipt.get("spec_version") == key[1]
            and receipt.get("event_id") == message["event"]["event_id"]
            and receipt.get("message_sha256") == stable_json_sha256(message),
            "消费确认未绑定原远程消息。",
        )

    def incoming(self):
        return sorted(
            path for path in (self.root / self.peer / "messages").glob("*.json") if FILENAME.fullmatch(path.name)
        )

    def decode(self, path, key):
        message = self._open(path, "message")
        event = message.get("event")
        check(
            set(message) == {"protocol", "channel_id", "kind", "sender", "recipient", "sequence", "event", "attachment"}
            and isinstance(event, dict)
            and set(event) == ENVELOPE_KEYS
            and isinstance(event["payload"], dict)
            and isinstance(message["attachment"], dict),
            "远程 exec 信封格式无效。",
        )
        sequence = message["sequence"]
        check(
            type(sequence) is int
            and sequence > 0
            and int(path.name[:20]) == sequence
            and event["source"] == self.peer
            and isinstance(event["event_type"], str)
            and event["event_type"] in ROUTES[self.peer]
            and event["interface_version"] in SUPPORTED_INTERFACES
            and (event["project_id"], event["spec_version"]) == key
            and path.name[21:-5] == event["event_id"],
            "远程事件类型、身份、项目或规格不匹配。",
        )
        return sequence, event, message["attachment"], stable_json_sha256(message)

    def ack(self, path, key, event_id, digest):
        target = self.root / self.role / "acks" / path.name
        body = {
            **self._header("ack"),
            "project_id": key[0],
            "spec_version": key[1],
            "event_id": event_id,
            "message_sha256": digest,
        }
        signed = self._sign(body)
        if not _read_matches(target, signed):
            _write(target, signed)


class HttpProtocolRemote:
    """L3-side HTTP protocol binding used by the standalone execution service.

    The execution role only accepts E1/E8 protocol messages from the local L2 caller.
    It supports multiple project/spec keys in one state root, unlike the fixed
    spool binding, and exposes the same blob_store/inbox/outbox semantics.
    """

    http_bridge = True
    role = "execution"

    def __init__(
        self,
        state_root: Path,
        *,
        blob_root: Path | None = None,
        shared_blob_mode: bool = False,
        protocol_key: bytes | str | None = None,
        key_envs: tuple[str, ...] | None = None,
        require_signature: bool | None = None,
    ):
        self.root = state_root.resolve()
        effective_blob_root = blob_root.resolve() if blob_root is not None else (self.root / "artifact_blobs")
        self.blob_store = ArtifactBlobStore(effective_blob_root)
        self.shared_blob_mode = bool(shared_blob_mode and blob_root is not None)
        if protocol_key is None:
            self.protocol_key = protocol_key_from_env(key_envs)
        else:
            self.protocol_key = protocol_key_material(protocol_key)
        self.require_signature = protocol_signature_required(explicit=require_signature)
        if self.require_signature and not self.protocol_key:
            raise ValueError(
                "HTTP 协议桥已启用强制签名，但未配置共享密钥；请设置 SE_ORCHESTRATOR_KEY / "
                "ORCHESTRATOR_API_TOKEN / SE_EXECUTION_KEY 之一。"
            )

    def binding(self):
        return ["http-bridge/v1", self.role]

    def owns_key(self, key):
        return True

    def match(self, key):
        # The L2 HTTP channel is the only caller; event signatures bind the
        # project/spec version, so no fixed project binding is required here.
        return None

    def meta(self, key):
        return True, True

    def decode_event(self, event, attachment, key):
        """Validate an HTTP-delivered L2 protocol message before ingestion."""
        stripped_event = verify_event_envelope(
            event,
            attachment if isinstance(attachment, dict) else {},
            self.protocol_key,
            require_signature=bool(self.protocol_key) or self.require_signature,
            label="HTTP 协议消息",
        )
        check(
            set(stripped_event) == ENVELOPE_KEYS
            and isinstance(attachment, dict)
            and isinstance(stripped_event.get("payload"), dict)
            and stripped_event.get("source") == "orchestrator"
            and isinstance(stripped_event.get("event_type"), str)
            and stripped_event["event_type"] in ROUTES["orchestrator"]
            and stripped_event.get("interface_version") in SUPPORTED_INTERFACES
            and (stripped_event.get("project_id"), stripped_event.get("spec_version")) == key
            and isinstance(stripped_event.get("event_id"), str)
            and stripped_event["event_id"]
            and isinstance(stripped_event.get("emitted_by"), str)
            and stripped_event["emitted_by"]
            and isinstance(stripped_event.get("emitted_at"), str)
            and stripped_event["emitted_at"],
            "HTTP 协议消息信封、身份、项目或规格不匹配。",
        )
        raw = payload_bytes({"event": stripped_event, "attachment": attachment})
        if len(raw) > MAX_BYTES:
            raise OrchestratorError("ERR_EXEC_CONFLICT", "HTTP 协议消息超过 16 MiB 上限。")
        return stable_json_sha256({"event": stripped_event, "attachment": attachment})

    def inline_attachments(self, attachment):
        """Copy an outgoing attachment and inline storage_ref blobs for HTTP unless shared blob store is active."""
        if not isinstance(attachment, dict):
            return attachment
        copied = json.loads(json.dumps(attachment, ensure_ascii=False))
        if self.shared_blob_mode:
            return copied

        def walk(value):
            if isinstance(value, list):
                for item in value:
                    walk(item)
                return
            if not isinstance(value, dict):
                return
            for item in value.values():
                walk(item)
            ref = value.get("storage_ref")
            if isinstance(ref, str) and ref and "content_b64" not in value and "text" not in value:
                raw = self.blob_store.get_bytes(ref, expected_sha256=value.get("raw_sha256"))
                value["content_b64"] = base64.b64encode(raw).decode("ascii")
                value["size_bytes"] = len(raw)

        walk(copied)
        return copied
