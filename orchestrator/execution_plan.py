"""Project the unchanged scheduling DAG onto execution groups and approval gates."""

from __future__ import annotations

from collections import defaultdict

from .dag_builder import validate_dag_acyclic
from .execution_config import DISCIPLINES
from .handoff_loader import stable_json_sha256
from .schemas import OrchestratorError, TaskKind, TaskStatus
from .workers.mock_worker import mock_output_paths
from .workspace_manager import is_path_allowed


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


def _legacy_groups(tasks, bundle):
    """Compatibility projection for existing deployments without an explicit template."""
    modules = defaultdict(list)
    for task in sorted(tasks.values(), key=lambda item: item.task_id):
        if task.kind in (TaskKind.SYS, TaskKind.NAR) and task.gdd_ref:
            modules[task.gdd_ref].append(task)

    groups = {}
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
    return groups


def _configured_groups(tasks, bundle, template):
    groups = {}
    used_modules = set()
    audio_events = {item.req_id: len(item.trigger_event_ids) for item in bundle.audio_requirements.stage_deliverables}
    for group in template.groups:
        entries = {item.task_id: item for item in group.items}
        sources = [tasks.get(tid) for tid in entries]
        if any(task is None or task.kind not in DISCIPLINES for task in sources):
            raise OrchestratorError("ERR_EXEC_CONFIG", f"{group.group_id} 引用了未知或不受支持的生产节点。")
        modules = {task.gdd_ref for task in sources}
        kinds = {task.kind for task in sources}
        if len(modules) != 1 or None in modules or TaskKind.SYS not in kinds:
            raise OrchestratorError("ERR_EXEC_CONFIG", f"{group.group_id} 必须属于同一个 GDD 模块并包含程序任务。")
        module = next(iter(modules))
        if module in used_modules or f"INTEG-{module}" not in tasks:
            raise OrchestratorError("ERR_EXEC_CONFIG", f"{module} 缺少唯一的 INTEG 接收边界。")
        used_modules.add(module)
        disciplines = [name for kind, name in DISCIPLINES.items() if kind in kinds]
        milestones = {getattr(bundle, f"{name}_requirements").milestone_scope for name in disciplines}
        if group.business_milestones is not None and not set(group.business_milestones) <= milestones:
            raise OrchestratorError("ERR_EXEC_CONFIG", f"{group.group_id} 的业务里程碑须来自已接管的编排输入。")
        if set(group.sample_rates) - set(disciplines):
            raise OrchestratorError("ERR_EXEC_CONFIG", f"{group.group_id} 为未声明的工种设置了抽样比例。")
        for source in sources:
            item = entries[source.task_id]
            if (set(item.depends_on) - entries.keys() or
                    source.kind == TaskKind.SYS and item.landing == "required"):
                raise OrchestratorError("ERR_EXEC_CONFIG", f"{item.task_id} 的组内依赖或落地声明无效。")
            if item.rigidity == "SAMPLE" and DISCIPLINES[source.kind] not in group.sample_rates:
                raise OrchestratorError("ERR_EXEC_CONFIG", f"{item.task_id} 缺少工种抽样比例。")
            if item.write_scope is not None and not all(
                path.endswith("/") and "\\" not in path and is_path_allowed(path, source.writable_paths)
                for path in item.write_scope
            ):
                raise OrchestratorError("ERR_EXEC_CONFIG", f"{item.task_id} 的写域超出编排授权。")
            scope = item.write_scope if item.write_scope is not None else source.writable_paths
            required, _ = mock_output_paths(source.kind.value, source.req_id, audio_events=audio_events.get(source.req_id, 0))
            missing = [path for path in required if not is_path_allowed(path, scope)]
            if missing:
                raise OrchestratorError("ERR_EXEC_CONFIG", f"{item.task_id} 的写域缺少 Mock 必需产出路径：" + "、".join(missing),
                                        {"task_id": item.task_id, "missing_paths": missing})
            tasks[source.task_id] = source.model_copy(update={
                "depends_on": sorted(set(source.depends_on) | set(item.depends_on))
            })
        groups[group.group_id] = {
            "group_id": group.group_id, "gdd_ref": module, "checkpoint": group.checkpoint,
            "task_ids": sorted(entries), "depends_on": sorted(group.depends_on), "external_tasks": [],
            "business_milestones": sorted(milestones if group.business_milestones is None else group.business_milestones),
            "disciplines_present": disciplines, "sample_rates": group.sample_rates, "sample_seed": group.sample_seed,
            "item_policies": {tid: item.model_dump(mode="json") for tid, item in entries.items()},
        }
    checkpoints = {group["checkpoint"] for group in groups.values()}
    if (groups.keys() & checkpoints) or (tasks.keys() & (groups.keys() | checkpoints)):
        raise OrchestratorError("ERR_EXEC_CONFIG", "组、任务和审批检查点标识须彼此独立。")
    for gid, group in groups.items():
        if set(group["depends_on"]) - groups.keys():
            raise OrchestratorError("ERR_EXEC_CONFIG", f"{gid} 引用了未知的前置组。")
    return groups


def build_execution_plan(session, bundle, *, template=None, overlays=None):
    overlays = overlays or {"task": [], "group": []}
    tasks = dict(session.tasks)
    groups = _configured_groups(tasks, bundle, template) if template else _legacy_groups(tasks, bundle)
    owner = {tid: gid for gid, group in groups.items() for tid in group["task_ids"]}
    for upstream, follower in overlays["task"]:
        if upstream not in owner or follower not in owner or owner[upstream] != owner[follower]:
            raise OrchestratorError("ERR_EXEC_CONFLICT", "运行期任务依赖须在同一个已授权组内。")
        task = tasks[follower]
        tasks[follower] = task.model_copy(update={"depends_on": sorted(set(task.depends_on) | {upstream})})
    validate_dag_acyclic(list(tasks.values()))

    limit = template.max_items_per_group if template else 60
    for gid, group in groups.items():
        upstream = {dep for tid in group["task_ids"] for dep in tasks[tid].depends_on if owner.get(dep) != gid}
        group["depends_on"] = sorted(set(group["depends_on"]) | {owner[dep] for dep in upstream if dep in owner})
        group["external_tasks"] = sorted(upstream - owner.keys())
        landings = (sum(item["landing"] == "required" for item in group["item_policies"].values()) if template
                    else sum(tasks[tid].kind == TaskKind.NAR for tid in group["task_ids"]))
        if len(group["task_ids"]) + landings > limit:
            raise OrchestratorError("ERR_EXEC_CONFIG", f"{gid} 超过 {limit} 个子项，需先拆组。")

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
    task_edges = {tid: sorted(task.depends_on) for tid, task in tasks.items()}
    demo_enabled = bool(template and template.example)
    config = {"schema_version": template.schema_version, "sha256": template.digest()} if template else None
    digest = {"groups": groups, "task_edges": task_edges, "demo": demo_enabled}
    if config:
        digest["template"] = config
    result = {"revision_seq": 1, "graph_sha256": stable_json_sha256(digest), "groups": groups, "demo": demo_enabled,
              "task_edges": task_edges, "overlays": overlays, "template": config, "max_items": limit}
    if template and limit == 60:
        legacy = _legacy_groups(session.tasks, bundle)
        if _legacy_equivalent(groups, legacy, tasks):
            projected = {gid: {key: group[key] for key in legacy[gid]} for gid, group in groups.items()}
            result["legacy_sha256"] = stable_json_sha256({"groups": projected, "task_edges": task_edges, "demo": demo_enabled})
    return result


def _legacy_equivalent(groups, legacy, tasks):
    if groups.keys() != legacy.keys():
        return False
    for gid, group in groups.items():
        if (any(group[key] != legacy[gid][key] for key in ("task_ids", "checkpoint", "business_milestones"))
                or group["sample_rates"] or group["sample_seed"] != 0):
            return False
        for tid, item in group["item_policies"].items():
            program = tasks[tid].kind == TaskKind.SYS
            if (item["write_scope"] is not None or item["depends_on"]
                    or item["rigidity"] != ("AUTO" if program else "RIGID")
                    or item["landing"] != ("none" if program else "required")):
                return False
    return True


def group_blockers(session, entry, active):
    return [
        *[group for group in entry["depends_on"] if group not in active],
        *[tid for tid in entry["external_tasks"] if session.tasks[tid].state != TaskStatus.SUCCEEDED],
    ]
