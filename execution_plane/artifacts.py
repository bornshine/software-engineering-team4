"""Artifact file encoding/decoding supporting both inline base64 and external blob refs."""

from __future__ import annotations

from base64 import b64decode, b64encode
from pathlib import Path
from typing import Any, Dict, Optional

from se_contracts.hashing import TEXT_SUFFIXES
from se_contracts.protocol import ArtifactBlobStore, decode_artifact_entry, encode_artifact_entry


def artifact_file(
    path: str,
    sha256: str,
    raw: bytes,
    *,
    blob_store: Optional[ArtifactBlobStore] = None,
    force_external: bool = False,
) -> Dict[str, Any]:
    if Path(path).suffix.lower() in TEXT_SUFFIXES:
        entry: Dict[str, Any] = {"path": path, "sha256": sha256, "text": raw.decode("utf-8"), "bytes": len(raw)}
        if blob_store is not None and force_external:
            ref = blob_store.put_bytes(raw)
            entry["storage_ref"] = ref["storage_ref"]
            entry["raw_sha256"] = ref["sha256"]
        return entry
    if blob_store is not None and (force_external or len(raw) > 256 * 1024):
        encoded = encode_artifact_entry(path, sha256, raw, blob_store=blob_store, force_external=True)
        encoded["bytes"] = len(raw)
        return encoded
    return {"path": path, "sha256": sha256, "content_b64": b64encode(raw).decode("ascii"), "bytes": len(raw)}


def artifact_bytes(entry: Dict[str, Any], *, blob_store: Optional[ArtifactBlobStore] = None) -> bytes:
    if "text" in entry and entry["text"] is not None:
        return entry["text"].encode("utf-8")
    if "content_b64" in entry or "storage_ref" in entry:
        return decode_artifact_entry(entry, blob_store=blob_store)
    if "bytes_b64" in entry:
        return b64decode(entry["bytes_b64"])
    raise ValueError(f"Unsupported artifact entry format: {entry.get('path')}")
