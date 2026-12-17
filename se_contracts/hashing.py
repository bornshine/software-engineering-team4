"""Canonical hashing and deterministic digest helpers shared by L2 and L3."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

TEXT_SUFFIXES = {".md", ".yaml", ".yml", ".json", ".txt"}


def canonical_content_bytes(path: Path, raw: bytes) -> bytes:
    """Normalize managed text files to UTF-8 without BOM and LF line endings."""
    if path.suffix.lower() in TEXT_SUFFIXES:
        if raw.startswith(b"\xef\xbb\xbf"):
            raw = raw[3:]
        text = raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        raw = text.encode("utf-8")
    return raw


def canonical_file_bytes(path: Path) -> bytes:
    """Read a file and normalize managed text files to UTF-8/LF."""
    return canonical_content_bytes(path, path.read_bytes())


def compute_file_sha256(path: Path) -> str:
    return hashlib.sha256(canonical_file_bytes(path)).hexdigest()


def stable_json_sha256(obj: Any) -> str:
    """Deterministic canonical SHA-256 of any JSON-serializable object."""
    payload = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


DELIVERY_INDEX_FIELDS = ("items", "bindings", "baseline", "manifest_sha256")


def delivery_index_sha256(index: dict[str, Any]) -> str:
    fields = {key: index[key] for key in DELIVERY_INDEX_FIELDS}
    if "package_revision" in index:
        fields["package_revision"] = index["package_revision"]
    return stable_json_sha256(fields)


def delivery_index_matches(delivery: dict[str, Any], index: dict[str, Any] | None = None) -> bool:
    """Validate a candidate digest independently of the merger's receipt revision."""
    index = delivery if index is None else index
    expected = delivery.get("package_sha256")
    if delivery.get("package_revision") != index.get("package_revision"):
        return False
    if expected == delivery_index_sha256(index):
        return True
    if "package_revision" in index:
        return False
    # Old repackages hashed the producer revision as merge_revision.
    revision = delivery.get("package_index_merge_revision", delivery.get("merge_revision"))
    fields = {key: index[key] for key in DELIVERY_INDEX_FIELDS}
    return type(revision) is int and expected == stable_json_sha256({**fields, "merge_revision": revision})
