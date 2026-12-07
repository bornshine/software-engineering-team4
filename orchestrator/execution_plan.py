"""Project the unchanged scheduling DAG onto execution groups and approval gates."""

from __future__ import annotations

from collections import defaultdict

from .dag_builder import validate_dag_acyclic
from .handoff_loader import stable_json_sha256
from .schemas import OrchestratorError, TaskKind, TaskStatus


def _validate_wait_graph(waits):
    complete = set()
    stack = []

    def visit(node):
        if node in stack:
            loop = stack[stack.index(node):] + [node]
            raise OrchestratorError("ERR_EXEC_CONFLICT", "执行计划存在等待环：" + " → ".join(loop), {"cycle": loop})
        if node in complete:
            return
        stack.append(node)
        for dep in waits.get(node, []):
            visit(dep)
        stack.pop()
        complete.add(node)

    for node in waits:
        visit(node)


def build_execution_plan(session, bundle, *, demo=False, overlays=None):
    overlays = overlays or {"task": [], "group": []}
    tasks = dict(session.tasks)
    for upstream, follower in overlays["task"]:
        if upstream not in tasks or follower not in tasks:
            raise OrchestratorError("ERR_EXEC_CONFLICT", "运行期任务依赖引用了未知任务。")
        task = tasks[follower]
        tasks[follower] = task.model_copy(update={"depends_on": sorted(set(task.depends_on) | {upstream})})
    validate_dag_acyclic(list(tasks.values()))
    modules = defaultdict(list)
    for task in sorted(tasks.values(), key=lambda item: item.task_id):
        if task.kind in (TaskKind.SYS, TaskKind.NAR) and task.gdd_ref:
            modules[task.gdd_ref].append(task)

    groups = {}
    owner = {}
    for module, children in sorted(modules.items()):
        kinds = {child.kind for child in children}
        if not {TaskKind.SYS, TaskKind.NAR}.issubset(kinds):
            continue
        gid = f"TG-{module}-PILOT"
        groups[gid] = {
            "group_id": gid,
            "gdd_ref": module,
            "task_ids": [task.task_id for task in children],
            "depends_on": [],
            "external_tasks": [],
            "checkpoint": f"{gid}-M1",
            "business_milestones": sorted({
                bundle.system_requirements.milestone_scope, bundle.narrative_requirements.milestone_scope,
            }),
        }
        owner.update({task.task_id: gid for task in children})

    for gid, group in groups.items():
        upstream = {dep for tid in group["task_ids"] for dep in tasks[tid].depends_on if owner.get(dep) != gid}
        group["depends_on"] = sorted({owner[dep] for dep in upstream if dep in owner})
        group["external_tasks"] = sorted(upstream - owner.keys())
        if len(group["task_ids"]) + sum(tasks[tid].kind == TaskKind.NAR for tid in group["task_ids"]) > 60:
            raise OrchestratorError("ERR_EXEC_CONFLICT", f"{gid} 超过 60 个子项，需先拆组。")

    demo_enabled = demo and session.project_id == "xiyou-nverguo"
    if demo_enabled:
        upstream, downstream = "TG-GDD-M01-PILOT", "TG-GDD-M02-PILOT"
        if upstream not in groups or downstream not in groups:
            raise OrchestratorError("ERR_EXEC_CONFLICT", "内置演示需要 GDD-M01 和 GDD-M02 两个执行组。")
        groups[downstream]["depends_on"] = sorted(set(groups[downstream]["depends_on"]) | {upstream})

    for upstream, follower in overlays["group"]:
        if upstream not in groups or follower not in groups:
            raise OrchestratorError("ERR_EXEC_CONFLICT", "运行期组依赖引用了未知组。")
        groups[follower]["depends_on"] = sorted(set(groups[follower]["depends_on"]) | {upstream})

    # A consumer depends on the approval gate, which in turn waits for its packages.
    # Include legacy tasks so a projected cycle that passes through INTEG is found too.
    waits = {}
    for gid, group in groups.items():
        waits.setdefault(group["checkpoint"], []).append(gid)
        waits[gid] = [groups[dep]["checkpoint"] for dep in group["depends_on"]] + group["external_tasks"]
    for tid, task in tasks.items():
        if tid not in owner:
            waits[tid] = [groups[owner[dep]]["checkpoint"] if dep in owner else dep for dep in task.depends_on]
    _validate_wait_graph(waits)
    graph_hash = stable_json_sha256({
        "groups": groups,
        "task_edges": {tid: sorted(task.depends_on) for tid, task in tasks.items()},
        "demo": demo_enabled,
    })
    return {"revision_seq": 1, "graph_sha256": graph_hash, "groups": groups, "demo": demo_enabled,
            "task_edges": {tid: sorted(task.depends_on) for tid, task in tasks.items()}, "overlays": overlays}


def group_blockers(session, entry, active):
    return [
        *[group for group in entry["depends_on"] if group not in active],
        *[tid for tid in entry["external_tasks"] if session.tasks[tid].state != TaskStatus.SUCCEEDED],
    ]
