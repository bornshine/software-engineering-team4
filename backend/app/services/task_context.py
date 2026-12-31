from __future__ import annotations

from typing import Any


def clause_task_id(clause: dict[str, Any]) -> str:
    """Extract the owning task id from a frozen-contract clause id.

    Clause ids are built as ``ac_<task_id>_<index>`` by L2; legacy clauses
    without an index fall back to discipline-level matching.
    """
    cid = str(clause.get("id") or "").strip()
    if not cid.startswith("ac_"):
        return ""
    head, _, tail = cid[3:].rpartition("_")
    if head and tail.isdigit():
        return head
    return ""


def _task_asset_scope(task: Any) -> set[str]:
    return {str(a).strip() for a in (getattr(task, "asset_ids", None) or []) if str(a).strip()}


def _task_text(task: Any) -> str:
    return " ".join(
        str(part)
        for part in (
            getattr(task, "requirement_summary", ""),
            " ".join(str(c) for c in (getattr(task, "acceptance_clauses", None) or [])),
            getattr(task, "title", ""),
        )
        if part
    )


def build_task_minimal_context(
    contract: dict[str, Any] | None,
    task: Any,
) -> dict[str, Any]:
    """L2 zero-token minimal-context trimmer for one dispatched task.

    Only the branch-local slice contract data that this task actually needs is
    selected: its own numbered acceptance clauses, its own/related assets, the
    copy keys it references or owns, and the numeric constants it must honor.
    The full frozen contract remains authoritative for backend deterministic
    gates and whole-slice QA, but is never poured into every worker prompt.
    """
    if not isinstance(contract, dict):
        return {}
    discipline = str(getattr(task, "discipline", "") or "")
    task_id = str(getattr(task, "task_id", "") or "")
    asset_scope = _task_asset_scope(task)
    task_text = _task_text(task)

    own_clauses: list[dict[str, Any]] = []
    for raw in contract.get("acceptance_clauses") or []:
        if not isinstance(raw, dict):
            continue
        owner = clause_task_id(raw)
        if owner:
            if owner == task_id:
                own_clauses.append(
                    {
                        "id": str(raw.get("id") or ""),
                        "discipline": str(raw.get("discipline") or discipline),
                        "text": str(raw.get("text") or ""),
                    }
                )
        elif str(raw.get("discipline") or "") == discipline:
            own_clauses.append(
                {
                    "id": str(raw.get("id") or ""),
                    "discipline": str(raw.get("discipline") or discipline),
                    "text": str(raw.get("text") or ""),
                }
            )
    if not own_clauses:
        own_clauses = [
            {
                "id": "",
                "discipline": discipline,
                "text": str(text),
            }
            for text in (getattr(task, "acceptance_clauses", None) or [])
            if str(text).strip()
        ]

    def _keep_asset(asset_id: str, kind: str, path: str) -> bool:
        aid = asset_id.strip()
        kind_low = kind.lower()
        path_norm = path.replace("\\", "/")
        if aid and aid in asset_scope:
            return True
        if discipline in ("system", "foundation"):
            # The program must reference registered audio/svg/file assets and
            # wire sibling outputs, but does not need sibling clauses.
            return True
        if discipline == "narrative":
            return kind_low.startswith("audio/") or kind_low in ("wav", "audio", "narrative")
        if discipline == "art":
            if kind_low.startswith("audio/"):
                return False
            if path_norm and any(path_norm == s.replace("\\", "/").lstrip("./") for s in (getattr(task, "write_scopes", None) or [])):
                return True
            return kind_low in ("svg", "narrative", "copy_key", "numeric")
        if discipline == "audio":
            return kind_low.startswith("audio/") or aid in asset_scope
        return aid in asset_scope

    assets: list[dict[str, str]] = []
    seen_assets: set[str] = set()
    for source_key, default_kind in (
        ("audio_assets", "audio/sfx"),
        ("file_assets", "asset"),
    ):
        for item in contract.get(source_key) or []:
            if not isinstance(item, dict):
                continue
            asset_id = str(item.get("asset_id") or "").strip()
            path = str(item.get("path") or "").strip()
            kind = default_kind if source_key == "audio_assets" else str(item.get("kind") or default_kind)
            if not asset_id and not path:
                continue
            if not _keep_asset(asset_id, kind, path) or asset_id in seen_assets:
                continue
            seen_assets.add(asset_id)
            assets.append(
                {
                    "asset_id": asset_id,
                    "kind": kind,
                    "path": path.replace("\\", "/"),
                    "label": str(item.get("label") or ""),
                }
            )

    copy_keys: list[dict[str, str]] = []
    for item in contract.get("copy_keys") or []:
        if not isinstance(item, dict):
            continue
        key = str(item.get("key") or "").strip()
        if not key:
            continue
        referenced_by = str(item.get("referenced_by") or "")
        if discipline in ("system", "foundation", "narrative"):
            keep = True
        else:
            keep = (
                task_id in referenced_by
                or discipline in referenced_by.lower()
                or key in task_text
            )
        if keep:
            entry = {"key": key, "referenced_by": referenced_by}
            frozen_text = item.get("text")
            if isinstance(frozen_text, str) and frozen_text.strip():
                entry["text"] = frozen_text
            copy_keys.append(entry)

    numeric_constants: list[dict[str, str]] = []
    for item in contract.get("numeric_constants") or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        numeric_constants.append(
            {
                "name": name,
                "value": str(item.get("value", "")),
                "unit": str(item.get("unit") or ""),
                "source": str(item.get("source") or ""),
            }
        )

    audio_ids = [
        str(item.get("asset_id") or "")
        for item in contract.get("audio_assets") or []
        if isinstance(item, dict) and item.get("asset_id")
    ] if discipline in ("system", "foundation", "narrative", "audio") else []

    return {
        "contract_version": contract.get("contract_version", 0),
        "digest": str(contract.get("digest") or ""),
        "group_id": str(contract.get("group_id") or ""),
        "spec_version": str(contract.get("spec_version") or ""),
        "revision_id": str(contract.get("revision_id") or ""),
        "frozen_at": str(contract.get("frozen_at") or ""),
        "acceptance_clauses": own_clauses,
        "assets": assets,
        "copy_keys": copy_keys,
        "numeric_constants": numeric_constants,
        "audio_ids": audio_ids,
    }
