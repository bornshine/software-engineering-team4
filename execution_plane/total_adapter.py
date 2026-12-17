"""Adaptation layer: orchestration-facing execution state -> total merger.

This is the single seam where the (still undecided) orchestration ->
execution handoff shape is translated into the total merger's normalized
inputs (group_entry / artifacts / plan_groups).  The merger core never
sees raw E1 / task-table / handoff structures; when the orchestration
interface changes (e.g. a future new-SE interface), only this module and
its callers in service.py should need to change.
"""

from __future__ import annotations

import copy
from typing import Any, Dict


def build_group_entry(plan: Dict[str, Any] | None, group: Dict[str, Any]) -> Dict[str, Any]:
    """Normalized group descriptor for TotalMerger.submit_package/run_merge."""
    entry = (plan or {}).get("groups", {}).get(group["group_id"], {})
    manifest_group = group["manifest"]["groups"][0]
    return {
        "group_id": group["group_id"],
        "group_kind": entry.get("group_kind") or manifest_group.get("group_kind") or "production",
        "gdd_ref": entry.get("gdd_ref") or manifest_group.get("gdd_ref"),
        "task_ids": list(entry.get("task_ids") or [tid for tid in group["items"]]),
        "item_policies": copy.deepcopy(entry.get("item_policies") or {}),
        "depends_on": list(entry.get("depends_on") or manifest_group.get("depends_on") or []),
        "checkpoint": entry.get("checkpoint") or group.get("checkpoint"),
    }


def build_artifacts(group: Dict[str, Any]) -> Dict[str, Any]:
    """Latest artifact version per task in the group."""
    return {
        tid: copy.deepcopy(item["versions"][-1])
        for tid, item in group["items"].items() if item.get("versions")
    }


def build_plan_groups(plan: Dict[str, Any] | None) -> Dict[str, Any]:
    """Group dependency map for downstream-unlock / dirty propagation."""
    return {
        gid: {"depends_on": list(entry.get("depends_on") or [])}
        for gid, entry in (plan or {}).get("groups", {}).items()
    }
