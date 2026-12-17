"""Write-scope path containment and scenario directory helpers shared by L2 and L3."""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Iterable


def is_path_allowed(rel_posix: str, allowed_prefixes: Iterable[str]) -> bool:
    """Return True iff rel_posix is a safe relative path inside the write scope.

    Scope entries ending in "/" are directories (prefix containment); entries
    without a trailing slash are exact files (INTEG-RUNTIME precise scope) and
    only allow that file itself, never ``<file>/anything`` beneath it.
    """
    normalized = rel_posix.replace("\\", "/")
    path = PurePosixPath(normalized)
    if not path.parts or path.is_absolute() or ".." in path.parts or ":" in rel_posix:
        return False
    for prefix in allowed_prefixes:
        scope_text = str(prefix).replace("\\", "/")
        scope = PurePosixPath(scope_text)
        if not scope.parts:
            continue
        if scope_text.endswith("/"):
            if path.is_relative_to(scope):
                return True
        elif normalized == scope_text:
            return True
    return False


def get_scenario_dir(req_id: str) -> str:
    import re as _re

    from .schemas import OrchestratorError

    clean = str(req_id or "")
    if not _re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", clean) or ".." in clean:
        raise OrchestratorError("ERR_PATH_TRAVERSAL", f"非法 req_id: {req_id!r}")
    return f"game/tests/scenarios/{clean.lower()}/"
