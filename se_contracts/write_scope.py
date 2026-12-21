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


def _scope_parts(scope_text: str):
    text = str(scope_text).replace("\\", "/")
    path = PurePosixPath(text)
    if not path.parts or path.is_absolute() or ".." in path.parts or ":" in text:
        return None
    return text, path, text.endswith("/")


def intersect_write_scopes(authorized: Iterable[str], local: Iterable[str]) -> list:
    """Intersection of two write scopes (fix412 item 5).

    Scope entries are directory prefixes (trailing ``/``) or exact files.
    Two entries intersect only when one contains the other; the narrower
    entry wins.  Disjoint entries contribute nothing, so an authorized
    ``game/src/`` against a local ``game/`` yields ``["game/src/"]`` and
    never widens back to the local scope.
    """
    result: list = []
    for auth_raw in authorized or []:
        auth = _scope_parts(auth_raw)
        if auth is None:
            continue
        auth_text, auth_path, auth_dir = auth
        for local_raw in local or []:
            loc = _scope_parts(local_raw)
            if loc is None:
                continue
            loc_text, loc_path, loc_dir = loc
            if auth_text == loc_text:
                narrower = auth_text
            elif auth_dir and loc_path.is_relative_to(auth_path):
                narrower = loc_text
            elif loc_dir and auth_path.is_relative_to(loc_path):
                narrower = auth_text
            else:
                continue
            if narrower not in result:
                result.append(narrower)
    return result


SEAM_SCENARIOS_PREFIX = "game/tests/scenarios/seams/"


def get_scenario_dir(req_id: str) -> str:
    import re as _re

    from .schemas import OrchestratorError

    clean = str(req_id or "")
    if not _re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", clean) or ".." in clean:
        raise OrchestratorError("ERR_PATH_TRAVERSAL", f"非法 req_id: {req_id!r}")
    return f"game/tests/scenarios/{clean.lower()}/"


def get_seam_scenario_dir(checkpoint_id: str) -> str:
    import re as _re

    from .schemas import OrchestratorError

    clean = str(checkpoint_id or "")
    if not _re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", clean) or ".." in clean:
        raise OrchestratorError("ERR_PATH_TRAVERSAL", f"非法 checkpoint_id: {checkpoint_id!r}")
    return f"{SEAM_SCENARIOS_PREFIX}{clean.lower()}/"


def is_seam_scenario_path(rel_posix: str) -> bool:
    normalized = str(rel_posix or "").replace("\\", "/").lstrip("./")
    return normalized.startswith(SEAM_SCENARIOS_PREFIX)
