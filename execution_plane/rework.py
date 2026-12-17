"""Deterministic E9 evidence routing and E10 blocking projections."""

from __future__ import annotations

from collections import defaultdict

CONFIDENCE_THRESHOLD = 0.6
WARNING_LEVELS = {3: 1, 5: 2, 7: 3}

#: Total-merger adjudication scope (bornshinenew scheme §3.3/§6).  The legacy
#: ``orchestrator_merge`` spelling is kept as an input alias so stored events,
#: pending reviews and the current frontend keep working; everything new is
#: recorded as ``total_merge``.
TOTAL_MERGE_SCOPE = "total_merge"
LEGACY_TOTAL_MERGE_SCOPE = "orchestrator_merge"
REWORK_SCOPES = ("item", "merge_itself", TOTAL_MERGE_SCOPE)


def normalize_scope(scope):
    """Map the legacy orchestrator-merge scope onto ``total_merge``."""
    if scope == LEGACY_TOTAL_MERGE_SCOPE:
        return TOTAL_MERGE_SCOPE
    return scope


def evidence_catalog(group):
    candidate = group["candidate"]
    if not candidate:
        return {}
    catalog = {path: ("item", tid) for tid, item in candidate["items"].items() for path in item["files"]}
    # Bindings / generated connector files are produced by the total merger
    # itself (scheme §6): a failure there is a total_merge problem, fixed by
    # bumping merge_revision and re-running the merge, never by bouncing
    # production.  ``merge_itself`` stays reserved for the in-package merge
    # step (ordering/packaging) and is only chosen explicitly.
    catalog["PACKAGE.BINDINGS.v1"] = (TOTAL_MERGE_SCOPE, None)
    catalog["PACKAGE.GENERATED.v1"] = (TOTAL_MERGE_SCOPE, None)
    catalog[".se-total.json"] = (TOTAL_MERGE_SCOPE, None)
    delivery = group["delivery"] or {}
    for path in delivery.get("managed_outputs") or []:
        if isinstance(path, str) and path:
            catalog[path] = (TOTAL_MERGE_SCOPE, None)
    for check in delivery.get("verification", []):
        if not isinstance(check, dict) or check.get("result") == "NOT_RUN":
            continue
        check_id = check.get("check_id")
        if not check_id or check_id in ("PACKAGE.BINDINGS.v1", "PACKAGE.GENERATED.v1"):
            continue
        task_id = check.get("task_id") or check.get("item_id")
        if isinstance(task_id, str) and task_id in candidate["items"]:
            catalog[check_id] = ("item", task_id)
        # Generic check_ids without a task are not evidence of a
        # total-merge connector fault; only bindings/generated/managed
        # paths above map to total_merge.
    return catalog


def downstream(start, children):
    pending = list(children.get(start, ()))
    result = set()
    while pending:
        target = pending.pop()
        if target in result:
            continue
        result.add(target)
        pending.extend(children.get(target, ()))
    return result


def impacted(plan, session, group, item):
    item_children = {tid: entry["downstream_intra"] for tid, entry in group["items"].items()}
    item_ids = downstream(item["task_id"], item_children)
    task_children = defaultdict(list)
    for tid, task in session.tasks.items():
        for parent in plan.get("task_edges", {}).get(tid, task.depends_on):
            task_children[parent].append(tid)
    for gid, entry in plan["groups"].items():
        if gid == group["group_id"]:
            continue
        for parent in [*entry["depends_on"], *entry["external_tasks"]]:
            task_children[parent].append(gid)
        task_children[gid].extend(entry["task_ids"])
    affected = downstream(group["group_id"], task_children) | downstream(item["source_task_id"], task_children)
    group_ids = affected & plan["groups"].keys()
    task_ids = affected & session.tasks.keys()
    return sorted(item_ids), sorted(task_ids), sorted(group_ids)


def release_rework(plan, session, rejected):
    """Find affected execution packages and the source DAG projection they gate."""
    children = defaultdict(list)
    for tid, task in session.tasks.items():
        for parent in plan.get("task_edges", {}).get(tid, task.depends_on):
            children[parent].append(tid)

    def closure(seeds):
        return seeds | set().union(*(downstream(tid, children) for tid in seeds))

    direct = closure(rejected)
    groups = plan["groups"]
    affected = {gid for gid, entry in groups.items() if direct.intersection(entry["task_ids"])}
    rebuild_all = set()
    while True:
        source_ids = {tid for gid in affected for tid in groups[gid]["task_ids"]}
        reset = closure(direct | source_ids)
        consumers = {
            gid
            for gid, entry in groups.items()
            if affected.intersection(entry["depends_on"]) or reset.intersection(entry["external_tasks"])
        }
        if consumers <= rebuild_all:
            return direct, affected, rebuild_all, source_ids, reset
        rebuild_all.update(consumers)
        affected.update(consumers)


def active_freezes(plan):
    for group in plan.get("dispatched", {}).values():
        for item in group["items"].values():
            block = item.get("blocking")
            if block and block.get("frozen_at") and not block.get("resolved_at"):
                yield block
