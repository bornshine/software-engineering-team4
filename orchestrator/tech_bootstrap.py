"""Backward-compatible re-export of contract builders from se_contracts.

Also centralizes the lowercase SYS skeleton/write-domain convention so L2 task
paths always match what bootstrap/TECH-001 and SYS producers are told to emit.
"""

from __future__ import annotations

from typing import List, Optional

from se_contracts.contracts_builder import *  # noqa: F401,F403
from se_contracts.contracts_builder import get_task_writable_paths as _base_get_task_writable_paths
from se_contracts.schemas import TaskKind


def _normalize_systems_path(path: str) -> str:
    """Lowercase the slug segment directly under any ``systems/`` directory."""
    raw = str(path).replace("\\", "/")
    parts = raw.split("/")
    for idx, part in enumerate(parts):
        if part == "systems" and idx + 1 < len(parts):
            parts[idx + 1] = parts[idx + 1].lower()
    return "/".join(parts)


def get_task_writable_paths(
    kind: TaskKind,
    req_id: Optional[str] = None,
    gdd_ref: Optional[str] = None,
    *,
    engine_plugin_id: Optional[str] = None,
) -> List[str]:
    paths = _base_get_task_writable_paths(
        kind,
        req_id=req_id,
        gdd_ref=gdd_ref,
        engine_plugin_id=engine_plugin_id,
    )
    return [_normalize_systems_path(item) for item in paths]
