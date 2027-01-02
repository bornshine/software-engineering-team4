"""Pure L2 <-> L3 protocol transport channel (zero imports from execution_plane).

Supports:
- SpoolExecutionChannel: HMAC-SHA256 shared directory + ArtifactBlobStore (wire-compatible with execution_plane.remote)
- HttpExecutionChannel: HTTP JSON client talking to standalone execution_app.py
- InMemoryExecutionChannel: In-memory protocol channel for fast deterministic unit tests
"""

from __future__ import annotations

from se_llm.http_limits import MAX_BRIDGE_BYTES, read_body
import hashlib
import hmac
import json
import os
import base64
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
import re
import threading
import time
from tempfile import NamedTemporaryFile
from typing import Any, Dict, List, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request
from uuid import uuid4

from se_llm.http_client import open_http_request as _open_http_request

from se_contracts.hashing import stable_json_sha256
from se_contracts.protocol import (
    ENVELOPE_KEYS,
    FILENAME_RE,
    INTERFACE_VERSION_V2,
    INTERFACE_VERSION_V3,
    MAX_MESSAGE_BYTES,
    PROTOCOL_V2,
    ROUTES_V2,
    SUPPORTED_PROTOCOLS,
    ArtifactBlobStore,
    payload_bytes,
    protocol_key_from_env,
    protocol_key_material,
    protocol_signature_required,
    sign_event_envelope,
    verify_event_envelope,
)
from se_contracts.schemas import OrchestratorError
from se_contracts.state_owner import utc_now_iso


def urlopen(req, timeout=30.0):
    """Wrapper delegating to se_llm.open_http_request so loopback bypasses system proxy."""
    return _open_http_request(req, timeout=timeout)


def _parse_retry_after(value: Any, *, now: Optional[datetime] = None) -> Optional[float]:
    """Parse an HTTP ``Retry-After`` value (delta-seconds or HTTP-date)."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        seconds = float(text)
    except ValueError:
        try:
            when = parsedate_to_datetime(text)
            if when is None:
                return None
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            base = now or datetime.now(timezone.utc)
            seconds = (when - base).total_seconds()
        except (TypeError, ValueError, OverflowError):
            return None
    if seconds != seconds or seconds in (float("inf"), float("-inf")):
        return None
    return max(0.0, float(seconds))


def _http_retry_delay(
    attempt: int,
    retry_after: Any = None,
    *,
    base_sec: float = 0.2,
    max_sec: float = 5.0,
    now: Optional[datetime] = None,
) -> float:
    """Bounded exponential backoff for orchestrator->execution HTTP calls.

    v6.3: ``Retry-After`` is honoured when it asks for a longer wait, and both
    the hint and the exponential step are capped by ``max_sec`` so a hostile or
    misconfigured header cannot stall the orchestrator loop indefinitely.
    """
    cap = max(0.0, float(max_sec))
    base = max(0.0, float(base_sec))
    exp = base * (2 ** max(0, int(attempt))) if base > 0 else 0.0
    hinted = _parse_retry_after(retry_after, now=now)
    if hinted is not None:
        exp = max(exp, hinted)
    return min(exp, cap) if cap > 0 else 0.0


def _env_float(name: str, default: float, lo: float, hi: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    if value != value:
        return default
    return max(lo, min(hi, value))


def _resolve_event_identity(
    event_type: str,
    payload: Dict[str, Any],
    actor: str,
) -> Tuple[str, Dict[str, Any]]:
    """Keep the protocol issuer fixed for control events while preserving audit actor.

    L3 requires ``emitted_by == "orchestrator"`` for every ``execution_control``
    event. Any human actor passed by callers is recorded in ``payload.decided_by``
    instead of the envelope issuer.
    """
    if event_type != "execution_control":
        return actor, payload
    decided_by = str(actor or "orchestrator")
    if decided_by != "orchestrator" and isinstance(payload, dict) and "decided_by" not in payload:
        payload = {**payload, "decided_by": decided_by}
    return "orchestrator", payload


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
        event_id: Optional[str] = None,
        emitted_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        raise NotImplementedError

    def poll_incoming(self, project_id: str, spec_version: str) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """Return (incoming_messages, errors). Each message has {event, attachment, ack_token}."""
        raise NotImplementedError

    def ack_incoming(self, project_id: str, spec_version: str, message: Dict[str, Any]) -> None:
        raise NotImplementedError

    def status(self) -> Dict[str, Any]:
        return {"mode": self.mode, "connected": False, "confirmed": 0, "pending": 0}


class InMemoryExecutionChannel(ExecutionChannel):
    """In-memory protocol channel (used by L2 tests and protocol test-doubles without L3 imports)."""

    mode = "in_memory"

    def __init__(self, blob_root: Optional[Path] = None) -> None:
        self.blob_store = ArtifactBlobStore(blob_root) if blob_root else None
        self.sent_events: List[Dict[str, Any]] = []
        self._inbox: List[Dict[str, Any]] = []
        self.acked_ids: List[str] = []
        self._seq = 0

    def status(self) -> Dict[str, Any]:
        return {
            "mode": self.mode,
            "connected": False,
            "reason": "进程内测试通道，未连接独立执行层；请配置 execution_remote 共享目录通道。",
            "confirmed": 0,
            "pending": len(self.sent_events),
        }

    def send_event(
        self,
        project_id: str,
        spec_version: str,
        event_type: str,
        payload: Dict[str, Any],
        *,
        attachment: Optional[Dict[str, Any]] = None,
        actor: str = "orchestrator",
        event_id: Optional[str] = None,
        emitted_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        emitted_by, payload = _resolve_event_identity(event_type, payload, actor)
        if event_id:
            # 重送同一待发事件：复用已发送记录，不重复入队。
            for record in self.sent_events:
                if record["event"]["event_id"] == event_id:
                    return record
        self._seq += 1
        event = {
            "event_id": event_id or str(uuid4()),
            "event_type": event_type,
            "interface_version": INTERFACE_VERSION_V3,
            "source": "orchestrator",
            "project_id": project_id,
            "spec_version": spec_version,
            "emitted_at": emitted_at or utc_now_iso(),
            "emitted_by": emitted_by,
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
        self.allow_spec_upgrade = bool(config.get("allow_spec_upgrade", False))
        self.send_key = bytes.fromhex(os.environ.get(config["send_key_env"], ""))
        self.receive_key = bytes.fromhex(os.environ.get(config["receive_key_env"], ""))
        if len(self.send_key) != 32 or len(self.receive_key) != 32:
            raise ValueError("SpoolExecutionChannel requires 32-byte hex keys in send_key_env/receive_key_env")
        self.root = (base_dir / config["directory"]).resolve()
        self.blob_store = ArtifactBlobStore(self.root / "artifacts")
        for r in ("orchestrator", "execution"):
            for k in ("messages", "acks"):
                (self.root / r / k).mkdir(parents=True, exist_ok=True)
        self._seq_lock = threading.Lock()
        self._seq_file = self.root / "orchestrator" / ".seq"
        seq_from_file = 0
        if self._seq_file.is_file():
            try:
                raw_seq = self._seq_file.read_text(encoding="utf-8").strip()
                if raw_seq:
                    seq_from_file = max(0, int(raw_seq))
            except (OSError, ValueError):
                seq_from_file = 0
        max_disk_seq = 0
        msg_dir = self.root / self.role / "messages"
        if msg_dir.is_dir():
            for p in msg_dir.glob("*.json"):
                prefix = p.name.split("-", 1)[0]
                if len(prefix) == 20 and prefix.isdigit():
                    max_disk_seq = max(max_disk_seq, int(prefix))
        self._seq = max(seq_from_file, max_disk_seq)

    def _write_seq_atomic(self, seq: int) -> None:
        raw = str(int(seq)).encode("utf-8")
        stream = NamedTemporaryFile(dir=self._seq_file.parent, prefix=".seq-tmp-", delete=False)
        tmp = Path(stream.name)
        try:
            with stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, self._seq_file)
        finally:
            tmp.unlink(missing_ok=True)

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

    def status(self) -> Dict[str, Any]:
        confirmed, pending = self.outbox_status()
        return {
            "mode": self.mode,
            "connected": True,
            "role": self.role,
            "project_id": self.project_id,
            "spec_version": self.spec_version,
            "channel_id": self.channel_id,
            "confirmed": confirmed,
            "pending": pending,
        }

    def send_event(
        self,
        project_id: str,
        spec_version: str,
        event_type: str,
        payload: Dict[str, Any],
        *,
        attachment: Optional[Dict[str, Any]] = None,
        actor: str = "orchestrator",
        event_id: Optional[str] = None,
        emitted_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        if self.allow_spec_upgrade:
            if project_id != self.project_id:
                raise OrchestratorError(
                    "ERR_EXEC_CHANNEL",
                    f"执行通道绑定 {self.project_id}@{self.spec_version}，当前项目 {project_id}@{spec_version} 不匹配。",
                )
        elif (project_id, spec_version) != (self.project_id, self.spec_version):
            raise OrchestratorError(
                "ERR_EXEC_CHANNEL",
                f"执行通道绑定 {self.project_id}@{self.spec_version}，当前项目 {project_id}@{spec_version} 不匹配。",
            )
        emitted_by, payload = _resolve_event_identity(event_type, payload, actor)
        with self._seq_lock:
            if event_id:
                if not re.fullmatch(r"[0-9a-f-]{36}", event_id):
                    raise OrchestratorError("ERR_EXEC_CHANNEL", f"event_id 格式非法（须匹配 UUID 规范）: {event_id!r}")
                # 重送同一待发事件：精确匹配 filename 的 event_id 段，避免后缀误撞。
                msg_dir = self.root / self.role / "messages"
                existing = sorted(
                    p for p in msg_dir.glob("*.json")
                    if len(p.name) > 26 and p.name[20] == "-" and p.name[21:-5] == event_id
                )
                if existing:
                    msg = json.loads(existing[0].read_bytes())
                    msg.pop("mac", None)
                    ev = msg.get("event") or {}
                    if (
                        ev.get("event_type") != event_type
                        or ev.get("payload") != payload
                        or (msg.get("attachment") or {}) != (attachment or {})
                    ):
                        raise OrchestratorError(
                            "ERR_EXEC_CONFLICT", "event_id 已绑定其他待发事件内容，拒绝复用。"
                        )
                    return msg
            self._seq += 1
            self._write_seq_atomic(self._seq)
            event = {
                "event_id": event_id or str(uuid4()),
                "event_type": event_type,
                "interface_version": INTERFACE_VERSION_V3,
                "source": self.role,
                "project_id": project_id,
                "spec_version": spec_version,
                "emitted_at": emitted_at or utc_now_iso(),
                "emitted_by": emitted_by,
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
    def status(self) -> Dict[str, Any]:
        return {"mode": self.mode, "connected": True,
                "pending": sum(len(rows) for rows in self._pending_valid.values())}

    DEFAULT_POLL_LIMIT = 100
    DEFAULT_MAX_POLL_PAGES = 1000

    def __init__(
        self,
        base_url: str,
        *,
        blob_root: Optional[Path] = None,
        shared_blob_mode: bool = False,
        timeout_sec: float = 30.0,
        protocol_key: Optional[Any] = None,
        key_envs: Optional[Tuple[str, ...]] = None,
        require_incoming_signature: Optional[bool] = None,
        page_limit: int = DEFAULT_POLL_LIMIT,
        max_pages: int = DEFAULT_MAX_POLL_PAGES,
        request_attempts: int = 3,
        retry_base_sec: Optional[float] = None,
        retry_max_sec: Optional[float] = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.blob_store = ArtifactBlobStore(blob_root) if blob_root else None
        self.shared_blob_mode = bool(shared_blob_mode and self.blob_store is not None)
        self.timeout_sec = float(timeout_sec)
        if protocol_key is None:
            self.protocol_key = protocol_key_from_env(key_envs)
        else:
            self.protocol_key = protocol_key_material(protocol_key)
        self.require_incoming_signature = protocol_signature_required(explicit=require_incoming_signature)
        self.page_limit = max(1, min(int(page_limit), 100))
        self.max_pages = max(1, int(max_pages))
        env_attempts = os.environ.get("SE_ORCH_HTTP_MAX_ATTEMPTS")
        if env_attempts and int(request_attempts) == 3:
            try:
                request_attempts = int(env_attempts)
            except ValueError:
                pass
        self.request_attempts = max(1, min(6, int(request_attempts)))
        self.retry_base_sec = (
            float(retry_base_sec)
            if retry_base_sec is not None
            else _env_float("SE_ORCH_HTTP_RETRY_BASE_SEC", 0.2, 0.0, 60.0)
        )
        self.retry_max_sec = (
            float(retry_max_sec)
            if retry_max_sec is not None
            else _env_float("SE_ORCH_HTTP_RETRY_MAX_SEC", 5.0, 0.0, 300.0)
        )
        self._poll_cursors: Dict[Tuple[str, str], int] = {}
        self._max_seen_seq: Dict[Tuple[str, str], int] = {}
        self._pending_valid: Dict[Tuple[str, str], Dict[int, str]] = {}
        self._rejected_seqs: Dict[Tuple[str, str], set] = {}
        self.rejected_messages: List[Dict[str, Any]] = []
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
        for attempt in range(self.request_attempts):
            req = Request(f"{self._api_base}{path}", data=raw_body, headers=headers, method=method)
            try:
                with urlopen(req, timeout=self.timeout_sec) as resp:
                    raw = read_body(resp, self.timeout_sec, MAX_BRIDGE_BYTES)
                obj = json.loads(raw.decode("utf-8"))
                if not isinstance(obj, dict):
                    raise OrchestratorError("ERR_EXEC_CONFLICT", "执行层 HTTP 响应不是 JSON 对象。")
                return obj
            except HTTPError as exc:
                retry_after = exc.headers.get("Retry-After") if getattr(exc, "headers", None) is not None else None
                upstream_error_code = None
                try:
                    detail = json.loads(read_body(exc, 5, 65536).decode("utf-8"))
                    if isinstance(detail, dict):
                        message = detail.get("message")
                        raw_code = detail.get("error_code")
                        if not raw_code and isinstance(detail.get("error"), dict):
                            raw_code = detail["error"].get("error_code")
                        if isinstance(raw_code, str) and raw_code.strip():
                            upstream_error_code = raw_code.strip()
                    else:
                        message = None
                except Exception:
                    message = None
                finally:
                    try:
                        exc.close()
                    except Exception:
                        pass
                if exc.code in (429, 500, 502, 503) and attempt < self.request_attempts - 1:
                    last_exc = exc
                    delay = _http_retry_delay(
                        attempt,
                        retry_after,
                        base_sec=self.retry_base_sec,
                        max_sec=self.retry_max_sec,
                    )
                    if delay > 0:
                        time.sleep(delay)
                    continue
                details: Dict[str, Any] = {"http_status": exc.code}
                if upstream_error_code:
                    details["upstream_error_code"] = upstream_error_code
                if isinstance(message, str) and message:
                    raise OrchestratorError("ERR_EXEC_CONFLICT", message, details) from exc
                raise OrchestratorError("ERR_EXEC_CONFLICT", f"执行层 HTTP 请求失败: {exc.code}", details) from exc
            except (URLError, TimeoutError, ConnectionError) as exc:
                last_exc = exc
                if attempt < self.request_attempts - 1:
                    delay = _http_retry_delay(
                        attempt,
                        None,
                        base_sec=self.retry_base_sec,
                        max_sec=self.retry_max_sec,
                    )
                    if delay > 0:
                        time.sleep(delay)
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
            return json.loads(read_body(resp, 30, MAX_BRIDGE_BYTES).decode("utf-8"))

    def send_event(
        self,
        project_id: str,
        spec_version: str,
        event_type: str,
        payload: Dict[str, Any],
        *,
        attachment: Optional[Dict[str, Any]] = None,
        actor: str = "orchestrator",
        event_id: Optional[str] = None,
        emitted_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        emitted_by, payload = _resolve_event_identity(event_type, payload, actor)
        # 重送时复用 event_id/emitted_at：整封事件与首次发送逐字一致，
        # 执行层按 event_id+摘要判重并返回 duplicate，而非拒绝新授权。
        event = {
            "event_id": event_id or str(uuid4()),
            "event_type": event_type,
            "interface_version": INTERFACE_VERSION_V3,
            "source": "orchestrator",
            "project_id": project_id,
            "spec_version": spec_version,
            "emitted_at": emitted_at or utc_now_iso(),
            "emitted_by": emitted_by,
            "payload": payload,
        }
        wire_attachment = self._inline_attachment(attachment)
        if self.protocol_key:
            event = sign_event_envelope(event, wire_attachment, self.protocol_key)
        body = {"event": event, "attachment": wire_attachment}
        if len(payload_bytes(body)) > MAX_MESSAGE_BYTES:
            raise OrchestratorError("ERR_EXEC_CONFLICT", "HTTP 协议消息超过 16 MiB 上限。")
        result = self._request(
            "POST", f"/projects/{self._quote(project_id)}/execution/protocol/send", body
        )
        return {"queue_sequence": result.get("sequence"), "event": event, "attachment": wire_attachment}

    @staticmethod
    def _cursor_key(project_id: str, spec_version: str) -> Tuple[str, str]:
        return (project_id, spec_version)

    def poll_cursor(self, project_id: str, spec_version: str) -> int:
        """Return the persisted resolved-prefix cursor for tests/observability."""
        return self._poll_cursors.get(self._cursor_key(project_id, spec_version), 0)

    def reset_cursor(self, project_id: str, spec_version: Optional[str] = None) -> None:
        """Reset HTTP poll cursors & pending state for a project (e.g., force_new_project)."""
        keys = [
            k for k in (
                set(self._poll_cursors)
                | set(self._max_seen_seq)
                | set(self._pending_valid)
                | set(self._rejected_seqs)
            )
            if k[0] == project_id and (spec_version is None or k[1] == spec_version)
        ]
        for k in keys:
            self._poll_cursors.pop(k, None)
            self._max_seen_seq.pop(k, None)
            self._pending_valid.pop(k, None)
            self._rejected_seqs.pop(k, None)

    def _advance_cursor(self, key: Tuple[str, str]) -> None:
        max_seen = self._max_seen_seq.get(key, 0)
        pending = self._pending_valid.get(key) or {}
        if pending:
            # Stop just before the oldest protocol-valid message that has not
            # been acknowledged yet, so ack failures are retried on next poll.
            target = max(0, min(pending) - 1)
        else:
            # Every fetched message is either acknowledged or quarantined
            # (protocol-rejected); skip past all of them.
            target = max_seen
        if target > self._poll_cursors.get(key, 0):
            self._poll_cursors[key] = target

    def _validate_incoming_message(
        self,
        raw: Dict[str, Any],
        project_id: str,
        spec_version: str,
        sequence: int,
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str], Optional[str]]:
        """Return (message, reason, event_id) for one polled L3 protocol message."""
        event_raw = raw.get("event")
        attachment = raw.get("attachment")
        event_id = event_raw.get("event_id") if isinstance(event_raw, dict) else None
        event_id = event_id if isinstance(event_id, str) and event_id else None
        if not isinstance(event_raw, dict):
            return None, "轮询消息缺少 event 对象。", event_id
        if not isinstance(attachment, dict):
            return None, "轮询消息 attachment 不是对象。", event_id
        try:
            event = verify_event_envelope(
                event_raw,
                attachment,
                self.protocol_key,
                require_signature=bool(self.protocol_key) or self.require_incoming_signature,
                label="执行层协议消息",
            )
        except OrchestratorError as exc:
            return None, exc.message, event_id
        if set(event) != ENVELOPE_KEYS:
            return None, "执行层协议消息信封字段非法。", event_id
        if not isinstance(event.get("payload"), dict):
            return None, "执行层协议消息 payload 不是对象。", event_id
        if event.get("source") != "execution":
            return None, "执行层协议消息来源非法。", event_id
        if (
            not isinstance(event.get("event_type"), str)
            or event["event_type"] not in ROUTES_V2["execution"]
        ):
            return None, "执行层协议消息事件类型非法。", event_id
        if event.get("interface_version") not in (INTERFACE_VERSION_V2, INTERFACE_VERSION_V3):
            return None, "执行层协议消息接口版本非法。", event_id
        if event.get("project_id") != project_id or event.get("spec_version") != spec_version:
            return None, "执行层协议消息项目或规格版本不匹配。", event_id
        if not isinstance(event.get("event_id"), str) or not event["event_id"]:
            return None, "执行层协议消息缺少 event_id。", event_id
        if not isinstance(event.get("emitted_by"), str) or not event["emitted_by"]:
            return None, "执行层协议消息缺少 emitted_by。", event_id
        if not isinstance(event.get("emitted_at"), str) or not event["emitted_at"]:
            return None, "执行层协议消息缺少 emitted_at。", event_id
        expected_digest = stable_json_sha256({"event": event_raw, "attachment": attachment})
        raw_digest = raw.get("digest")
        if raw_digest is not None:
            if not isinstance(raw_digest, str) or not hmac.compare_digest(raw_digest, expected_digest):
                return None, "执行层协议消息摘要校验失败。", event_id
        message = {
            "sequence": sequence,
            "event": event,
            "attachment": attachment,
            "digest": expected_digest,
        }
        return message, None, event_id

    def poll_incoming(self, project_id: str, spec_version: str) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        key = self._cursor_key(project_id, spec_version)
        cursor = self._poll_cursors.get(key, 0)
        page_cursor = cursor
        matched: List[Dict[str, Any]] = []
        errors: List[Dict[str, Any]] = []
        seen_in_call: set = set()
        rejected_for_key = self._rejected_seqs.setdefault(key, set())
        pending_for_key = self._pending_valid.setdefault(key, {})
        limit = self.page_limit
        pages = 0
        scan_clean = False

        while True:
            if pages >= self.max_pages:
                errors.append({"reason": f"协议轮询分页超过上限 {self.max_pages}，已中止。", "rejected": False})
                break
            pages += 1
            try:
                result = self._request(
                    "GET",
                    f"/projects/{self._quote(project_id)}/execution/protocol/poll"
                    f"?after_seq={page_cursor}&limit={limit}",
                )
            except OrchestratorError as exc:
                errors.append({"reason": exc.message})
                break
            raw_messages = result.get("messages")
            if not isinstance(raw_messages, list):
                errors.append({"reason": "执行层轮询响应缺少 messages 列表。", "rejected": True})
                break
            if not raw_messages:
                scan_clean = True
                break
            has_more = result.get("has_more") if isinstance(result.get("has_more"), bool) else None
            page_max = page_cursor
            for raw in raw_messages:
                if not isinstance(raw, dict):
                    errors.append({"reason": "轮询消息不是 JSON 对象。", "rejected": True})
                    continue
                sequence = raw.get("sequence")
                if type(sequence) is not int or sequence <= 0:
                    errors.append({"reason": "轮询消息缺少合法 sequence。", "rejected": True})
                    continue
                if sequence > page_max:
                    page_max = sequence
                if sequence <= cursor or sequence in seen_in_call:
                    continue
                seen_in_call.add(sequence)
                if sequence in rejected_for_key:
                    # Already quarantined in an earlier poll; never let it
                    # consume the page window again.
                    continue
                message, reason, event_id = self._validate_incoming_message(
                    raw, project_id, spec_version, sequence
                )
                if message is not None:
                    matched.append(message)
                    pending_for_key[sequence] = message["event"]["event_id"]
                    continue
                rejected = {
                    "sequence": sequence,
                    "reason": reason or "执行层协议消息非法。",
                    "rejected": True,
                    "quarantined": True,
                }
                if event_id:
                    rejected["event_id"] = event_id
                errors.append(rejected)
                rejected_for_key.add(sequence)
                self.rejected_messages.append(
                    {
                        "project_id": project_id,
                        "spec_version": spec_version,
                        **rejected,
                    }
                )
                if len(self.rejected_messages) > 1000:
                    del self.rejected_messages[:500]
            if page_max > self._max_seen_seq.get(key, 0):
                self._max_seen_seq[key] = page_max
            if page_max <= page_cursor:
                errors.append({"reason": "协议轮询游标未推进，已中止分页。", "rejected": False})
                break
            page_cursor = page_max
            if has_more is False:
                scan_clean = True
                break
            if has_more is True:
                continue
            if len(raw_messages) < limit:
                scan_clean = True
                break
            # No explicit has_more: a full page may have more rows.
        if scan_clean and pending_for_key:
            stale_seqs = [seq for seq in list(pending_for_key) if seq > cursor and seq not in seen_in_call]
            for seq in stale_seqs:
                pending_for_key.pop(seq, None)
        self._advance_cursor(key)
        return matched, errors

    def _mark_acked(
        self,
        project_id: str,
        spec_version: str,
        event_id: str,
        sequence: Optional[int] = None,
    ) -> None:
        key = self._cursor_key(project_id, spec_version)
        pending = self._pending_valid.get(key)
        if pending:
            if not isinstance(sequence, int) or sequence not in pending:
                sequence = next((seq for seq, eid in pending.items() if eid == event_id), None)
            if isinstance(sequence, int):
                pending.pop(sequence, None)
        self._advance_cursor(key)

    def ack_incoming(self, project_id: str, spec_version: str, message: Dict[str, Any]) -> None:
        event = message.get("event") if isinstance(message, dict) else None
        event_id = event.get("event_id") if isinstance(event, dict) else None
        if not isinstance(event_id, str) or not event_id:
            raise OrchestratorError("ERR_EXEC_CONFLICT", "待确认的协议消息缺少 event_id。")
        sequence = message.get("sequence") if isinstance(message, dict) else None
        if type(sequence) is not int:
            sequence = None
        self._request(
            "POST",
            f"/projects/{self._quote(project_id)}/execution/protocol/ack",
            {"event_id": event_id},
        )
        self._mark_acked(project_id, spec_version, event_id, sequence)
