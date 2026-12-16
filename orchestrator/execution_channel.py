"""Pure L2 <-> L3 protocol transport channel (zero imports from execution_plane).

Supports:
- SpoolExecutionChannel: HMAC-SHA256 shared directory + ArtifactBlobStore (wire-compatible with execution_plane.remote)
- HttpExecutionChannel: HTTP JSON client talking to standalone execution_app.py
- InMemoryExecutionChannel: In-memory protocol channel for fast deterministic unit tests
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import base64
from pathlib import Path
import re
import time
from tempfile import NamedTemporaryFile
from typing import Any, Dict, List, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen
from uuid import uuid4

from se_contracts.hashing import stable_json_sha256
from se_contracts.protocol import (
    ENVELOPE_KEYS,
    FILENAME_RE,
    INTERFACE_VERSION_V3,
    MAX_MESSAGE_BYTES,
    PROTOCOL_V2,
    ROUTES_V2,
    SUPPORTED_PROTOCOLS,
    ArtifactBlobStore,
    payload_bytes,
)
from se_contracts.schemas import OrchestratorError
from se_contracts.state_owner import utc_now_iso


class ExecutionChannel:
    """Abstract L2 -> L3 / L3 -> L2 protocol channel."""

    mode: str = "abstract"
    blob_store: Optional[ArtifactBlobStore] = None

    def send_event(
        self,
        project_id: str,
        spec_version: str,
        event_type: str,
        payload: Dict[str, Any],
        *,
        attachment: Optional[Dict[str, Any]] = None,
        actor: str = "orchestrator",
    ) -> Dict[str, Any]:
        raise NotImplementedError

    def poll_incoming(self, project_id: str, spec_version: str) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """Return (incoming_messages, errors). Each message has {event, attachment, ack_token}."""
        raise NotImplementedError

    def ack_incoming(self, project_id: str, spec_version: str, message: Dict[str, Any]) -> None:
        raise NotImplementedError


class InMemoryExecutionChannel(ExecutionChannel):
    """In-memory protocol channel (used by L2 tests and protocol test-doubles without L3 imports)."""

    mode = "in_memory"

    def __init__(self, blob_root: Optional[Path] = None) -> None:
        self.blob_store = ArtifactBlobStore(blob_root) if blob_root else None
        self.sent_events: List[Dict[str, Any]] = []
        self._inbox: List[Dict[str, Any]] = []
        self.acked_ids: List[str] = []
        self._seq = 0

    def send_event(
        self,
        project_id: str,
        spec_version: str,
        event_type: str,
        payload: Dict[str, Any],
        *,
        attachment: Optional[Dict[str, Any]] = None,
        actor: str = "orchestrator",
    ) -> Dict[str, Any]:
        self._seq += 1
        event = {
            "event_id": str(uuid4()),
            "event_type": event_type,
            "interface_version": INTERFACE_VERSION_V3,
            "source": "orchestrator",
            "project_id": project_id,
            "spec_version": spec_version,
            "emitted_at": utc_now_iso(),
            "emitted_by": actor,
            "payload": payload,
        }
        record = {"sequence": self._seq, "event": event, "attachment": attachment or {}}
        self.sent_events.append(record)
        return record

    def push_from_execution(
        self,
        project_id: str,
        spec_version: str,
        event_type: str,
        payload: Dict[str, Any],
        *,
        attachment: Optional[Dict[str, Any]] = None,
        actor: str = "execution",
    ) -> Dict[str, Any]:
        self._seq += 1
        event = {
            "event_id": str(uuid4()),
            "event_type": event_type,
            "interface_version": INTERFACE_VERSION_V3,
            "source": "execution",
            "project_id": project_id,
            "spec_version": spec_version,
            "emitted_at": utc_now_iso(),
            "emitted_by": actor,
            "payload": payload,
        }
        msg = {"sequence": self._seq, "event": event, "attachment": attachment or {}, "ack_token": event["event_id"]}
        self._inbox.append(msg)
        return msg

    def poll_incoming(self, project_id: str, spec_version: str) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        matched = [
            m
            for m in self._inbox
            if m["event"]["project_id"] == project_id
            and m["event"]["spec_version"] == spec_version
            and m["event"]["event_id"] not in self.acked_ids
        ]
        return matched, []

    def ack_incoming(self, project_id: str, spec_version: str, message: Dict[str, Any]) -> None:
        eid = message["event"]["event_id"]
        if eid not in self.acked_ids:
            self.acked_ids.append(eid)


class SpoolExecutionChannel(ExecutionChannel):
    """Durable HMAC-SHA256 shared-directory spool channel (orchestrator side)."""

    mode = "spool"

    def __init__(self, config: Dict[str, Any], base_dir: Path) -> None:
        self.role = "orchestrator"
        self.peer = "execution"
        self.project_id = str(config["project_id"])
        self.spec_version = str(config["spec_version"])
        self.channel_id = str(config["channel_id"])
        self.protocol = str(config.get("protocol", PROTOCOL_V2))
        self.send_key = bytes.fromhex(os.environ.get(config["send_key_env"], ""))
        self.receive_key = bytes.fromhex(os.environ.get(config["receive_key_env"], ""))
        if len(self.send_key) != 32 or len(self.receive_key) != 32:
            raise ValueError("SpoolExecutionChannel requires 32-byte hex keys in send_key_env/receive_key_env")
        self.root = (base_dir / config["directory"]).resolve()
        self.blob_store = ArtifactBlobStore(self.root / "artifacts")
        for r in ("orchestrator", "execution"):
            for k in ("messages", "acks"):
                (self.root / r / k).mkdir(parents=True, exist_ok=True)
        self._seq_file = self.root / "orchestrator" / ".seq"
        self._seq = int(self._seq_file.read_text(encoding="utf-8").strip()) if self._seq_file.is_file() else 0

    def _sign(self, body: Dict[str, Any]) -> Dict[str, Any]:
        return {**body, "mac": hmac.digest(self.send_key, payload_bytes(body), hashlib.sha256).hex()}

    def _write_atomic(self, target: Path, obj: Dict[str, Any]) -> None:
        raw = payload_bytes(obj)
        if len(raw) > MAX_MESSAGE_BYTES:
            raise OrchestratorError("ERR_EXEC_CONFLICT", "远程消息超过 16 MiB 上限，请启用外部制品引用。")
        stream = NamedTemporaryFile(dir=target.parent, prefix=".pending-", delete=False)
        pending = Path(stream.name)
        try:
            with stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(pending, target)
        finally:
            pending.unlink(missing_ok=True)

    def send_event(
        self,
        project_id: str,
        spec_version: str,
        event_type: str,
        payload: Dict[str, Any],
        *,
        attachment: Optional[Dict[str, Any]] = None,
        actor: str = "orchestrator",
    ) -> Dict[str, Any]:
        self._seq += 1
        self._seq_file.write_text(str(self._seq), encoding="utf-8")
        event = {
            "event_id": str(uuid4()),
            "event_type": event_type,
            "interface_version": INTERFACE_VERSION_V3,
            "source": self.role,
            "project_id": project_id,
            "spec_version": spec_version,
            "emitted_at": utc_now_iso(),
            "emitted_by": actor,
            "payload": payload,
        }
        msg = {
            "protocol": self.protocol,
            "channel_id": self.channel_id,
            "kind": "message",
            "sender": self.role,
            "recipient": self.peer,
            "sequence": self._seq,
            "event": event,
            "attachment": attachment or {},
        }
        name = f"{self._seq:020d}-{event['event_id']}.json"
        self._write_atomic(self.root / self.role / "messages" / name, self._sign(msg))
        return msg

    def poll_incoming(self, project_id: str, spec_version: str) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        inbox = self.root / self.peer / "messages"
        acks_dir = self.root / self.role / "acks"
        out: List[Dict[str, Any]] = []
        errors: List[Dict[str, Any]] = []
        for path in sorted(inbox.glob("*.json")):
            if not FILENAME_RE.fullmatch(path.name) or (acks_dir / path.name).is_file():
                continue
            try:
                raw = json.loads(path.read_bytes())
                mac = raw.pop("mac", None)
                expected = hmac.digest(self.receive_key, payload_bytes(raw), hashlib.sha256).hex()
                if not isinstance(mac, str) or not hmac.compare_digest(mac, expected):
                    raise ValueError("MAC 校验失败")
                ev = raw.get("event") or {}
                if (
                    raw.get("protocol") not in SUPPORTED_PROTOCOLS
                    or raw.get("channel_id") != self.channel_id
                    or raw.get("sender") != self.peer
                    or raw.get("recipient") != self.role
                    or ev.get("event_type") not in ROUTES_V2[self.peer]
                ):
                    raise ValueError("协议、通道或事件类型非法")
                if ev.get("project_id") != project_id or ev.get("spec_version") != spec_version:
                    raise ValueError("项目或规格版本不匹配")
                out.append(
                    {
                        "sequence": raw["sequence"],
                        "event": ev,
                        "attachment": raw.get("attachment") or {},
                        "path": path,
                        "digest": stable_json_sha256(raw),
                    }
                )
            except Exception as exc:
                errors.append({"file": path.name, "reason": str(exc)})
        return out, errors

    def outbox_status(self) -> Tuple[int, int]:
        """Return (confirmed_count, pending_count) for orchestrator messages."""
        msgs = list((self.root / self.role / "messages").glob("*.json"))
        peer_acks = self.root / self.peer / "acks"
        confirmed = sum(1 for m in msgs if FILENAME_RE.fullmatch(m.name) and (peer_acks / m.name).exists())
        total = sum(1 for m in msgs if FILENAME_RE.fullmatch(m.name))
        return confirmed, total - confirmed

    def ack_incoming(self, project_id: str, spec_version: str, message: Dict[str, Any]) -> None:
        path: Path = message["path"]
        body = {
            "protocol": self.protocol,
            "channel_id": self.channel_id,
            "kind": "ack",
            "sender": self.role,
            "recipient": self.peer,
            "project_id": project_id,
            "spec_version": spec_version,
            "event_id": message["event"]["event_id"],
            "message_sha256": message["digest"],
        }
        self._write_atomic(self.root / self.role / "acks" / path.name, self._sign(body))


class HttpExecutionChannel(ExecutionChannel):
    """HTTP bridge client to a standalone execution_app.py instance."""

    mode = "http"

    def __init__(
        self,
        base_url: str,
        *,
        blob_root: Optional[Path] = None,
        shared_blob_mode: bool = False,
        timeout_sec: float = 30.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.blob_store = ArtifactBlobStore(blob_root) if blob_root else None
        self.shared_blob_mode = bool(shared_blob_mode and self.blob_store is not None)
        self.timeout_sec = float(timeout_sec)
        self._api_base = (
            f"{self.base_url}/api"
            if self.base_url.endswith("/execution")
            else f"{self.base_url}/execution/api"
        )

    def _request(self, method: str, path: str, body: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        raw_body = None
        headers = {"Accept": "application/json"}
        if body is not None:
            raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        last_exc: Optional[BaseException] = None
        for attempt in range(3):
            req = Request(f"{self._api_base}{path}", data=raw_body, headers=headers, method=method)
            try:
                with urlopen(req, timeout=self.timeout_sec) as resp:
                    raw = resp.read()
                obj = json.loads(raw.decode("utf-8"))
                if not isinstance(obj, dict):
                    raise OrchestratorError("ERR_EXEC_CONFLICT", "执行层 HTTP 响应不是 JSON 对象。")
                return obj
            except HTTPError as exc:
                try:
                    detail = json.loads(exc.read().decode("utf-8"))
                    message = detail.get("message") if isinstance(detail, dict) else None
                except Exception:
                    message = None
                if exc.code in (429, 500, 502, 503) and attempt < 2:
                    last_exc = exc
                    time.sleep(0.2 * (2 ** attempt))
                    continue
                if isinstance(message, str) and message:
                    raise OrchestratorError("ERR_EXEC_CONFLICT", message) from exc
                raise OrchestratorError("ERR_EXEC_CONFLICT", f"执行层 HTTP 请求失败: {exc.code}") from exc
            except (URLError, TimeoutError, ConnectionError) as exc:
                last_exc = exc
                if attempt < 2:
                    time.sleep(0.2 * (2 ** attempt))
                    continue
                raise OrchestratorError("ERR_EXEC_UNAVAILABLE", f"执行层 HTTP 服务不可达: {exc}") from exc
            except OrchestratorError:
                raise
            except Exception as exc:
                raise OrchestratorError("ERR_EXEC_CONFLICT", f"执行层 HTTP 响应解析失败: {exc}") from exc
        raise OrchestratorError("ERR_EXEC_UNAVAILABLE", f"执行层 HTTP 请求失败: {last_exc}")

    def _quote(self, value: str) -> str:
        return quote(str(value), safe="")

    def _inline_attachment(self, attachment: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        if not isinstance(attachment, dict):
            return {}
        copied = json.loads(json.dumps(attachment, ensure_ascii=False))
        if self.shared_blob_mode:
            return copied

        def walk(value: Any) -> None:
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
                if self.blob_store is None:
                    raise OrchestratorError("ERR_EXEC_CONFLICT", f"缺少本地制品存储，无法发送引用: {ref}")
                raw = self.blob_store.get_bytes(ref, expected_sha256=value.get("raw_sha256"))
                value["content_b64"] = base64.b64encode(raw).decode("ascii")
                value["size_bytes"] = len(raw)

        walk(copied)
        return copied

    def _post(self, path: str, body: Dict[str, Any]) -> Dict[str, Any]:
        req = Request(
            f"{self.base_url}{path}",
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def send_event(
        self,
        project_id: str,
        spec_version: str,
        event_type: str,
        payload: Dict[str, Any],
        *,
        attachment: Optional[Dict[str, Any]] = None,
        actor: str = "orchestrator",
    ) -> Dict[str, Any]:
        event = {
            "event_id": str(uuid4()),
            "event_type": event_type,
            "interface_version": INTERFACE_VERSION_V3,
            "source": "orchestrator",
            "project_id": project_id,
            "spec_version": spec_version,
            "emitted_at": utc_now_iso(),
            "emitted_by": actor,
            "payload": payload,
        }
        wire_attachment = self._inline_attachment(attachment)
        body = {"event": event, "attachment": wire_attachment}
        if len(payload_bytes(body)) > MAX_MESSAGE_BYTES:
            raise OrchestratorError("ERR_EXEC_CONFLICT", "HTTP 协议消息超过 16 MiB 上限。")
        result = self._request(
            "POST", f"/projects/{self._quote(project_id)}/execution/protocol/send", body
        )
        return {"queue_sequence": result.get("sequence"), "event": event, "attachment": wire_attachment}

    def poll_incoming(self, project_id: str, spec_version: str) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        try:
            result = self._request(
                "GET", f"/projects/{self._quote(project_id)}/execution/protocol/poll?after_seq=0&limit=100"
            )
        except OrchestratorError as exc:
            return [], [{"reason": exc.message}]
        messages = result.get("messages") if isinstance(result.get("messages"), list) else []
        matched = [
            m
            for m in messages
            if isinstance(m, dict)
            and isinstance(m.get("event"), dict)
            and m["event"].get("project_id") == project_id
            and m["event"].get("spec_version") == spec_version
        ]
        return matched, []

    def ack_incoming(self, project_id: str, spec_version: str, message: Dict[str, Any]) -> None:
        event = message.get("event") if isinstance(message, dict) else None
        event_id = event.get("event_id") if isinstance(event, dict) else None
        if not isinstance(event_id, str) or not event_id:
            raise OrchestratorError("ERR_EXEC_CONFLICT", "待确认的协议消息缺少 event_id。")
        self._request(
            "POST",
            f"/projects/{self._quote(project_id)}/execution/protocol/ack",
            {"event_id": event_id},
        )
