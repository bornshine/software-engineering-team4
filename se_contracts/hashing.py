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
