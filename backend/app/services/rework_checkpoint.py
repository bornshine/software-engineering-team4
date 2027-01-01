"""Durable, workspace-bound snapshots of rejected slice candidates."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import uuid
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any


_CANDIDATE_ID = re.compile(r"failed_[a-f0-9]{16}")


def _file_digest(path: Path) -> str:
    with path.open("rb") as content:
        return hashlib.file_digest(content, "sha256").hexdigest()


def retain_failed_candidate(
    pointer: Path,
    sandbox: Path,
    paths: Iterable[str],
    metadata: dict[str, Any],
    allow_path: Callable[[str], bool],
) -> str:
    """Freeze evidence first, then publish the latest retry pointer."""
    candidate_id = "failed_" + uuid.uuid4().hex[:16]
    directory = pointer.parent / candidate_id
    files = directory / "files"
    files.mkdir(parents=True)
    stored: list[str] = []
    digests: dict[str, str] = {}
    sandbox_root = sandbox.resolve()
    for rel in paths:
        if not allow_path(rel):
            continue
        source = sandbox / rel
        if not source.is_file() or not source.resolve().is_relative_to(sandbox_root):
            continue
        target = files / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        stored.append(rel)
        digests[rel] = _file_digest(target)
    record = {**metadata, "candidate_id": candidate_id, "files": stored, "file_digests": digests}
    encoded = json.dumps(record, ensure_ascii=False, indent=2)
    (directory / "evidence.json").write_text(encoded, encoding="utf-8")
    temporary = pointer.with_name(f".{pointer.stem}-{candidate_id}.tmp")
    temporary.write_text(encoded, encoding="utf-8")
    temporary.replace(pointer)
    return candidate_id


def restore_failed_candidate(
    pointer: Path,
    sandbox: Path,
    binding: dict[str, str],
    allow_path: Callable[[str], bool],
) -> dict[str, Any]:
    if not pointer.is_file():
        return {}
    try:
        record = json.loads(pointer.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(record, dict) or record.get("binding") != binding:
        return {}
    candidate_id = record.get("candidate_id")
    paths = record.get("files")
    digests = record.get("file_digests")
    if (
        not isinstance(candidate_id, str) or not _CANDIDATE_ID.fullmatch(candidate_id)
        or not isinstance(paths, list) or not isinstance(digests, dict)
    ):
        return {}
    files = pointer.parent / candidate_id / "files"
    sandbox_root = sandbox.resolve()
    for rel in paths:
        if not isinstance(rel, str) or not allow_path(rel):
            return {}
        source = files / rel
        target = sandbox / rel
        if (
            not source.is_file()
            or not source.resolve().is_relative_to(files.resolve())
            or not target.resolve().is_relative_to(sandbox_root)
            or digests.get(rel) != _file_digest(source)
        ):
            return {}
    for rel in paths:
        source = files / rel
        target = sandbox / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
    return record
