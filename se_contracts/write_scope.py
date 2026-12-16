"""Write-scope path containment and scenario directory helpers shared by L2 and L3."""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Iterable


def is_path_allowed(rel_posix: str, allowed_prefixes: Iterable[str]) -> bool:
    """Return True iff rel_posix is a safe relative path inside at least one allowed prefix."""
    path = PurePosixPath(rel_posix.replace("\\", "/"))
    if not path.parts or path.is_absolute() or ".." in path.parts or ":" in rel_posix:
        return False
    scopes = (PurePosixPath(prefix.replace("\\", "/")) for prefix in allowed_prefixes)
    return any(scope.parts and path.is_relative_to(scope) for scope in scopes)


def get_scenario_dir(req_id: str) -> str:
    return f"game/tests/scenarios/{req_id.lower()}/"
