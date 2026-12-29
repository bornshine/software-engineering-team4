"""Shared L2 <-> L3 protocol v2 constants, external artifact store, and HMAC spool transport."""

from __future__ import annotations

from base64 import b64decode, b64encode
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from typing import Any, Dict, Iterable, Optional

from .hashing import stable_json_sha256
from .schemas import OrchestratorError

PROTOCOL_V1 = "exec-e1-e8-spool/v1"
PROTOCOL_V2 = "exec-protocol/v2"
SUPPORTED_PROTOCOLS = {PROTOCOL_V1, PROTOCOL_V2}

INTERFACE_VERSION_V2 = "exec-v2"
INTERFACE_VERSION_V3 = "exec-v3"

# Message routing table (v2 adds control commands, delta/rework, and E12 status reports)
ROUTES_V2 = {
    "orchestrator": {
        "group_dispatched",
        "task_package_tech_result",
        "project_review_result",
        "execution_control",       # E1_CONTROL: PAUSE / RESUME / CANCEL_INFLIGHT / REVOKE_SPEC / REWORK_TASK
        "ccr_decision",            # Stage B1: L2 -> L3 CCR decision envelope
    },
    "execution": {
        "task_package_delivered",
        "criteria_change_request",
        "execution_integration_receipt",
        "execution_status_report", # E12_STATUS_REPORT: capacity / budget / alerts / freezes
    },
}

CONTROL_ACTIONS = {"PAUSE", "RESUME", "CANCEL_INFLIGHT", "REVOKE_SPEC", "REWORK_TASK", "ADOPT_PLAN_MIGRATION",
                   "REJECT_CRITERIA_CHANGE", "APPROVE_CRITERIA_CHANGE", "ADOPT_CONTRACT_REVISION"}
TECH_RESULTS = {"TECH_ACCEPTED", "TECH_REJECTED", "SUSPENDED_REQ_DEFECT"}

ENVELOPE_KEYS = {
    "event_id",
    "event_type",
    "interface_version",
    "source",
    "project_id",
    "spec_version",
    "emitted_at",
    "emitted_by",
    "payload",
}
FILENAME_RE = re.compile(r"[0-9]{20}-[0-9a-f-]{36}\.json")
MAX_MESSAGE_BYTES = 16 * 1024 * 1024
INLINE_ARTIFACT_THRESHOLD_BYTES = 256 * 1024  # Store larger files as content-addressed blobs


class IntegrationError(Exception):
    """Structured E8 technical reception / merge error shared across L2 and L3 boundaries."""

    def __init__(self, code: str, detail: str, evidence: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(detail)
        self.code = code
        self.evidence = evidence or {}


def payload_bytes(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False).encode("utf-8")


def _unique_map(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return obj


class ArtifactBlobStore:
    """Content-addressed artifact store breaking the 16 MiB inline message limit.

    Each blob is stored at `<root>/blobs/<sha[:2]>/<sha>` with atomic write.
    Messages carry `{path, sha256, size_bytes, storage_ref}` instead of large base64 payloads,
    while remaining 100% backward-compatible with inline `content_b64` entries.
    """

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.blobs_dir = self.root / "blobs"
        self.blobs_dir.mkdir(parents=True, exist_ok=True)

    def put_bytes(self, raw: bytes, expected_sha256: Optional[str] = None) -> Dict[str, Any]:
        digest = hashlib.sha256(raw).hexdigest()
        if expected_sha256 and digest != expected_sha256:
            raise OrchestratorError("ERR_EXEC_CONFLICT", f"制品摘要校验失败: expected={expected_sha256}, actual={digest}")
        rel = f"blobs/{digest[:2]}/{digest}"
        target = self.root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.is_file():
            stream = NamedTemporaryFile(dir=target.parent, prefix=".blob-", delete=False)
            pending = Path(stream.name)
            try:
                with stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(pending, target)
            finally:
                pending.unlink(missing_ok=True)
        return {"storage_ref": rel, "sha256": digest, "size_bytes": len(raw)}

    def get_bytes(self, storage_ref: str, expected_sha256: Optional[str] = None) -> bytes:
        ref = storage_ref.replace("\\", "/")
        if not re.fullmatch(r"blobs/[0-9a-f]{2}/[0-9a-f]{64}", ref):
            raise OrchestratorError("ERR_EXEC_CONFLICT", f"非法的制品引用路径: {storage_ref}")
        target = (self.root / ref).resolve()
        if not target.is_relative_to(self.blobs_dir.resolve()) or target.is_symlink() or not target.is_file():
            raise OrchestratorError("ERR_EXEC_CONFLICT", f"制品存储中缺少引用对象: {storage_ref}")
        raw = target.read_bytes()
        if expected_sha256:
            actual = hashlib.sha256(raw).hexdigest()
            if actual != expected_sha256:
                raise OrchestratorError("ERR_EXEC_CONFLICT", f"制品引用内容被篡改: {storage_ref}")
        return raw


def encode_artifact_entry(
    path: str,
    sha256: str,
    raw: bytes,
    *,
    blob_store: Optional[ArtifactBlobStore] = None,
    force_external: bool = False,
) -> Dict[str, Any]:
    """Encode a deliverable file as either inline base64 or external content-addressed ref."""
    if blob_store is not None and (force_external or len(raw) > INLINE_ARTIFACT_THRESHOLD_BYTES):
        ref = blob_store.put_bytes(raw)
        return {
            "path": path,
            "sha256": sha256,
            "size_bytes": len(raw),
            "storage_ref": ref["storage_ref"],
            "raw_sha256": ref["sha256"],
        }
    return {
        "path": path,
        "sha256": sha256,
        "size_bytes": len(raw),
        "content_b64": b64encode(raw).decode("ascii"),
    }


def decode_artifact_entry(entry: Dict[str, Any], *, blob_store: Optional[ArtifactBlobStore] = None) -> bytes:
    """Decode bytes from inline content_b64/base64/text or an external storage_ref entry."""
    if "content_b64" in entry and entry["content_b64"] is not None:
        return b64decode(entry["content_b64"])
    if "base64" in entry and entry["base64"] is not None:
        return b64decode(entry["base64"])
    if "storage_ref" in entry and entry["storage_ref"]:
        if blob_store is None:
            raise OrchestratorError("ERR_EXEC_CONFLICT", f"缺少制品存储实例，无法读取外部引用: {entry['storage_ref']}")
        return blob_store.get_bytes(entry["storage_ref"], expected_sha256=entry.get("raw_sha256"))
    if "text" in entry and entry["text"] is not None:
        return str(entry["text"]).encode("utf-8")
    raise OrchestratorError("ERR_EXEC_CONFLICT", f"制品条目缺少 content_b64/base64/text/storage_ref: {entry.get('path')}")


def externalize_package_artifacts(
    package: Dict[str, Any],
    blob_store: ArtifactBlobStore,
    *,
    force_external: bool = False,
) -> Dict[str, Any]:
    """Return a copy of a delivery package with files offloaded to ArtifactBlobStore."""
    out = json.loads(json.dumps(package))
    for item in (out.get("items") or {}).values():
        files = item.get("files")
        if isinstance(files, list):
            new_files = []
            for entry in files:
                if isinstance(entry, dict):
                    raw: Optional[bytes] = None
                    if "content_b64" in entry and entry["content_b64"] is not None:
                        raw = b64decode(entry["content_b64"])
                    elif "base64" in entry and entry["base64"] is not None:
                        raw = b64decode(entry["base64"])
                    elif "bytes_b64" in entry and entry["bytes_b64"] is not None:
                        raw = b64decode(entry["bytes_b64"])
                    elif "text" in entry and entry["text"] is not None:
                        raw = str(entry["text"]).encode("utf-8")
                    if raw is not None and (force_external or len(raw) > INLINE_ARTIFACT_THRESHOLD_BYTES):
                        new_files.append(
                            encode_artifact_entry(
                                entry["path"],
                                entry["sha256"],
                                raw,
                                blob_store=blob_store,
                                force_external=True,
                            )
                        )
                        continue
                new_files.append(entry)
            item["files"] = new_files
    return out


def build_control_event_payload(
    *,
    action: str,
    reason: str = "",
    target_spec_version: Optional[str] = None,
    target_group_ids: Optional[Iterable[str]] = None,
    target_task_ids: Optional[Iterable[str]] = None,
    budget_remaining: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    if action not in CONTROL_ACTIONS:
        raise OrchestratorError("ERR_EXEC_CONFLICT", f"不支持的 E1_CONTROL 指令: {action}")
    payload: Dict[str, Any] = {
        "action": action,
        "reason": reason,
    }
    if target_spec_version:
        payload["target_spec_version"] = target_spec_version
    if target_group_ids is not None:
        payload["target_group_ids"] = sorted(set(target_group_ids))
    if target_task_ids is not None:
        payload["target_task_ids"] = sorted(set(target_task_ids))
    if budget_remaining is not None:
        payload["budget_remaining"] = dict(budget_remaining)
    return payload


def sign_envelope(body: Dict[str, Any], key: bytes) -> Dict[str, Any]:
    return {**body, "mac": hmac.digest(key, payload_bytes(body), hashlib.sha256).hex()}


def verify_envelope(obj: Dict[str, Any], key: bytes) -> Dict[str, Any]:
    copy = dict(obj)
    mac = copy.pop("mac", None)
    expected = hmac.digest(key, payload_bytes(copy), hashlib.sha256).hex()
    if not isinstance(mac, str) or not re.fullmatch(r"[0-9a-f]{64}", mac) or not hmac.compare_digest(mac, expected):
        raise OrchestratorError("ERR_EXEC_CONFLICT", "远程消息身份验证失败。")
    return copy


# ---------------------------------------------------------------------------
# HTTP protocol bridge signing helpers (P2-2 / P2-4)
# ---------------------------------------------------------------------------
# Shared-key resolution for the local L2 <-> L3 HTTP bridge.  The names are
# intentionally compatible with the legacy spool pilot keys and with the
# orchestrator API token so a single generated secret can be shared by
# run_all.py, the orchestrator API and the protocol bridge.
ENVELOPE_SIGNATURE_FIELD = "mac"
PROTOCOL_KEY_ENV_CANDIDATES = (
    "SE_ORCHESTRATOR_KEY",
    "ORCHESTRATOR_API_TOKEN",
    "SE_EXECUTION_KEY",
)
PROTOCOL_REQUIRE_SIGNATURE_ENVS = (
    "SE_PROTOCOL_REQUIRE_SIGNATURE",
    "SE_HTTP_BRIDGE_REQUIRE_SIGNATURE",
    "SE_REQUIRE_PROTOCOL_SIGNATURE",
)


def protocol_key_material(value: Any) -> Optional[bytes]:
    """Normalize a configured secret into 32 HMAC key bytes.

    A 64-character hex string is decoded as-is (matching the spool pilot
    convention); any other non-empty secret string is derived with SHA-256 so
    arbitrary API tokens can also be used as shared keys.
    """
    if value is None:
        return None
    if isinstance(value, (bytes, bytearray)):
        return bytes(value) or None
    text = str(value).strip()
    if not text:
        return None
    if re.fullmatch(r"[0-9a-fA-F]{64}", text):
        return bytes.fromhex(text)
    return hashlib.sha256(text.encode("utf-8")).digest()


def protocol_key_from_env(
    env_names: Optional[Iterable[str]] = None,
    environ: Optional[Dict[str, str]] = None,
) -> Optional[bytes]:
    """Resolve the shared HTTP protocol key from the process environment.

    Precedence: explicit ``env_names`` order, otherwise
    ``SE_ORCHESTRATOR_KEY`` -> ``ORCHESTRATOR_API_TOKEN`` -> ``SE_EXECUTION_KEY``.
    Returns ``None`` when no non-empty secret is configured (backward-compatible
    unsigned local mode unless the strict signature switch is enabled).
    """
    env = os.environ if environ is None else environ
    if isinstance(env_names, str):
        names: Iterable[str] = (env_names,)
    elif env_names is not None:
        names = env_names
    else:
        names = PROTOCOL_KEY_ENV_CANDIDATES
    for name in names:
        raw = env.get(name, "")
        key = protocol_key_material(raw)
        if key is not None:
            return key
    return None


def protocol_signature_required(
    *,
    explicit: Optional[bool] = None,
    environ: Optional[Dict[str, str]] = None,
) -> bool:
    """Return whether protocol signatures are mandatory.

    Explicit configuration wins; otherwise truthy values of
    ``SE_PROTOCOL_REQUIRE_SIGNATURE`` / ``SE_HTTP_BRIDGE_REQUIRE_SIGNATURE`` /
    ``SE_REQUIRE_PROTOCOL_SIGNATURE`` enable strict mode.
    """
    if explicit is not None:
        return bool(explicit)
    env = os.environ if environ is None else environ
    for name in PROTOCOL_REQUIRE_SIGNATURE_ENVS:
        raw = str(env.get(name, "")).strip().lower()
        if raw in {"1", "true", "yes", "on"}:
            return True
        if raw in {"0", "false", "no", "off"}:
            return False
    return False


def event_signature_payload(event: Dict[str, Any], attachment: Optional[Dict[str, Any]]) -> bytes:
    """Canonical bytes covered by an event-envelope signature (event + attachment)."""
    stripped = {k: v for k, v in event.items() if k != ENVELOPE_SIGNATURE_FIELD}
    return payload_bytes({"event": stripped, "attachment": attachment if attachment is not None else {}})


def sign_event_envelope(
    event: Dict[str, Any],
    attachment: Optional[Dict[str, Any]],
    key: Optional[bytes],
) -> Dict[str, Any]:
    """Return a copy of ``event`` carrying an HMAC-SHA256 ``mac`` over event+attachment."""
    if not key:
        raise OrchestratorError("ERR_EXEC_CONFLICT", "缺少协议共享密钥，无法签名事件信封。")
    stripped = {k: v for k, v in event.items() if k != ENVELOPE_SIGNATURE_FIELD}
    mac = hmac.digest(key, event_signature_payload(stripped, attachment), hashlib.sha256).hex()
    return {**stripped, ENVELOPE_SIGNATURE_FIELD: mac}


def verify_event_envelope(
    event: Dict[str, Any],
    attachment: Optional[Dict[str, Any]],
    key: Optional[bytes],
    *,
    require_signature: bool = False,
    label: str = "远程事件",
) -> Dict[str, Any]:
    """Verify an event-envelope signature and return the event without ``mac``.

    Behaviour:
    - ``mac`` present: always verified; fails when no shared key is configured.
    - ``mac`` absent: rejected when ``require_signature`` is true, otherwise
      accepted (backward-compatible unsigned local mode).
    """
    if not isinstance(event, dict):
        raise OrchestratorError("ERR_EXEC_CONFLICT", f"{label}信封格式无效。")
    copy = dict(event)
    mac = copy.pop(ENVELOPE_SIGNATURE_FIELD, None)
    if mac is None:
        if require_signature:
            raise OrchestratorError("ERR_EXEC_CONFLICT", f"{label}缺少签名（mac）。")
        return copy
    if not key:
        raise OrchestratorError("ERR_EXEC_CONFLICT", f"{label}带有签名但接收方未配置共享密钥。")
    if not isinstance(mac, str) or not re.fullmatch(r"[0-9a-f]{64}", mac):
        raise OrchestratorError("ERR_EXEC_CONFLICT", f"{label}签名格式非法。")
    expected = hmac.digest(key, event_signature_payload(copy, attachment), hashlib.sha256).hex()
    if not hmac.compare_digest(mac, expected):
        raise OrchestratorError("ERR_EXEC_CONFLICT", f"{label}身份验证失败。")
    return copy
