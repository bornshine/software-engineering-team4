"""Project the scheduling DAG onto execution groups (BOOTSTRAP TECH + all 4 disciplines + multi-group)."""

from __future__ import annotations

from collections import defaultdict

from se_contracts.context import is_non_runtime_nar_style_guide
from se_contracts.dag import validate_dag_acyclic
from se_contracts.hashing import stable_json_sha256
from se_contracts.schemas import SAFE_IDENTIFIER_RE, OrchestratorError, TaskKind, TaskStatus
from se_contracts.write_scope import is_path_allowed

from .config import DISCIPLINES
from .integ_runtime import GROUP_ID as INTEG_GROUP_ID
from .integ_runtime import TASK_ID as INTEG_TASK_ID
from .integ_runtime import group_entry as _integ_group_entry
from .mock_producer import mock_output_paths


def _validate_wait_graph(waits):
    complete = set()
    stack = []

    def visit(node):
        if node in stack:
            loop = stack[stack.index(node) :] + [node]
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


def _is_non_runtime_nar_style_guide(task, bundle) -> bool:
    """Delegate to se_contracts.context.is_non_runtime_nar_style_guide (single source of truth)."""
    nar = getattr(bundle, "narrative_requirements", None)
    nar_gc = getattr(nar, "global_constraints", None)
    deliverables = getattr(nar, "stage_deliverables", None) or []
    req_id = str(getattr(task, "req_id", None) or getattr(task, "task_id", None) or "").strip()
    deliverable = next(
        (d for d in deliverables if str(getattr(d, "req_id", "") or "").strip() == req_id),
        None,
    )
    return is_non_runtime_nar_style_guide(
        deliverable if deliverable is not None else ({"req_id": req_id} if req_id else None),
        nar_gc if isinstance(nar_gc, dict) else None,
    )


def _auto_full_groups(tasks, bundle, projection=None):
    """Default pure-decoupled projection: BOOTSTRAP (TECH-001) + all 4 disciplines grouped by module."""
    groups = {}
    bootstrap_gid = None
    tech = tasks.get("TECH-001")
    if tech is not None:
        bootstrap_gid = "TG-BOOTSTRAP-TECH"
        groups[bootstrap_gid] = {
            "group_id": bootstrap_gid,
            "group_kind": "bootstrap",
            "gdd_ref": "BOOTSTRAP",
            "task_ids": ["TECH-001"],
            "depends_on": [],
            "external_tasks": [],
            "checkpoint": f"{bootstrap_gid}-M0",
            "business_milestones": [bundle.system_requirements.milestone_scope],
            "disciplines_present": ["tech"],
            "sample_rates": {},
            "sample_seed": 0,
            "item_policies": {
                "TECH-001": {
                    "task_id": "TECH-001",
                    "rigidity": "AUTO",
                    "landing": "none",
                    "write_scope": None,
                    "depends_on": [],
                }
            },
        }

    modules = defaultdict(list)
    for task in sorted(tasks.values(), key=lambda item: item.task_id):
        if task.kind in (TaskKind.SYS, TaskKind.NAR, TaskKind.ART, TaskKind.AUD) and task.gdd_ref:
            modules[task.gdd_ref].append(task)

    production = {f"TG-{module}": (module, children) for module, children in modules.items()}
    if projection is not None:
        production = _project_production_groups(tasks, modules, projection)
    for gid, (module, children) in sorted(production.items()):
        kinds = {child.kind for child in children}
        disciplines = [name for kind, name in DISCIPLINES.items() if kind in kinds]
        milestones = set()
        for name in disciplines:
            req_tbl = getattr(bundle, f"{name}_requirements", None)
            if req_tbl is not None:
                milestones.add(req_tbl.milestone_scope)
        has_sys = TaskKind.SYS in kinds
        nar_gc = getattr(getattr(bundle, "narrative_requirements", None), "global_constraints", None) or {}
        is_zero_text_nar = isinstance(nar_gc, dict) and nar_gc.get("zero_player_text") is True
        policies = {}
        # Enforce C-1 reuse_group serialization via intra-group depends_on
        last_in_reuse: dict[str, str] = {}
        for child in children:
            deps = []
            if child.reuse_group:
                if child.reuse_group in last_in_reuse:
                    deps.append(last_in_reuse[child.reuse_group])
                last_in_reuse[child.reuse_group] = child.task_id
            skip_nar_landing = is_zero_text_nar or _is_non_runtime_nar_style_guide(child, bundle)
            policies[child.task_id] = {
                "task_id": child.task_id,
                "rigidity": "RIGID" if child.kind in (TaskKind.ART, TaskKind.AUD) else "AUTO",
                "landing": "required" if (has_sys and child.kind == TaskKind.NAR and not skip_nar_landing) else "none",
                "write_scope": None,
                "depends_on": deps,
            }
            if deps:
                tasks[child.task_id] = child.model_copy(
                    update={"depends_on": sorted(set(child.depends_on) | set(deps))}
                )
        groups[gid] = {
            "group_id": gid,
            "group_kind": "production",
            "gdd_ref": module,
            "task_ids": [t.task_id for t in children],
            "depends_on": [bootstrap_gid] if bootstrap_gid else [],
            "external_tasks": [],
            "checkpoint": f"{gid}-M1",
            "business_milestones": sorted(milestones),
            "disciplines_present": disciplines,
            "sample_rates": {},
            "sample_seed": 0,
            "item_policies": policies,
        }

    # 正式联调组：全部生产组之后接入运行时（depends_on 由 build_execution_plan
    # 按 INTEG-RUNTIME 的任务依赖推导到各生产组）。
    if INTEG_TASK_ID in tasks and modules:
        groups[INTEG_GROUP_ID] = _integ_group_entry(
            business_milestones=[bundle.system_requirements.milestone_scope]
        )
    return groups


def _project_production_groups(tasks, modules, projection):
    """Validate L2's module membership against the local handoff tasks."""
    if not isinstance(projection, dict) or not isinstance(projection.get("groups"), dict):
        raise OrchestratorError("ERR_EXEC_CONFIG", "E1 模块分组格式无效。")
    remaining = {task.task_id: task for children in modules.values() for task in children}
    edges = projection.get("task_edges")
    if not isinstance(edges, dict) or edges.keys() != remaining.keys():
        raise OrchestratorError("ERR_EXEC_CONFIG", "E1 模块任务依赖集合不符。")
    groups = {}
    for gid, entry in projection["groups"].items():
        if (not isinstance(gid, str) or not gid.startswith("TG-")
                or not SAFE_IDENTIFIER_RE.fullmatch(gid) or ".." in gid
                or gid in {"TG-BOOTSTRAP-TECH", INTEG_GROUP_ID}
                or not isinstance(entry, dict) or not isinstance(entry.get("task_ids"), list)
                or not entry["task_ids"]):
            raise OrchestratorError("ERR_EXEC_CONFIG", f"E1 模块分组无效: {gid}")
        module = entry.get("gdd_ref")
        children = []
        for tid in entry["task_ids"]:
            task = remaining.pop(tid, None) if isinstance(tid, str) else None
            if task is None or task.gdd_ref != module:
                raise OrchestratorError("ERR_EXEC_CONFIG", f"E1 模块分组包含重复或不匹配的任务: {tid}")
            deps = edges[tid]
            if not isinstance(deps, list) or any(not isinstance(dep, str) or dep not in tasks for dep in deps):
                raise OrchestratorError("ERR_EXEC_CONFIG", f"E1 模块任务依赖无效: {tid}")
            tasks[tid] = task.model_copy(update={"depends_on": sorted(set(deps))})
            children.append(tasks[tid])
        groups[gid] = (module, sorted(children, key=lambda task: task.task_id))
    if remaining:
        raise OrchestratorError("ERR_EXEC_CONFIG", "E1 模块分组未覆盖全部生产任务。")
    return groups


def _configured_groups(tasks, bundle, template):
    groups = {}
    audio_events = {item.req_id: len(item.trigger_event_ids) for item in bundle.audio_requirements.stage_deliverables}
    is_v2 = template.schema_version == "execution-template/v2"
    used_modules = set()
    for group in template.groups:
        entries = {item.task_id: item for item in group.items}
        sources = [tasks.get(tid) for tid in entries]
        if any(task is None or task.kind not in DISCIPLINES for task in sources):
            raise OrchestratorError("ERR_EXEC_CONFIG", f"{group.group_id} 引用了未知或不受支持的生产节点。")

        kinds = {task.kind for task in sources}
        is_bootstrap = group.group_kind == "bootstrap" or kinds == {TaskKind.TECH}
        is_integration = group.group_kind == "integration"
        if is_integration:
            # 正式联调组：system 工种、跨模块、无 GDD 归属；不要求 INTEG-<module>
            # 接收边界（控制面节点保持原样），组依赖由任务依赖推导。
            if kinds != {TaskKind.SYS}:
                raise OrchestratorError("ERR_EXEC_CONFIG", f"{group.group_id} 联调组只能包含 SYS（system 工种）任务。")
            module = None
            disciplines = ["system"]
            milestones = {bundle.system_requirements.milestone_scope}
        elif is_bootstrap:
            if kinds != {TaskKind.TECH}:
                raise OrchestratorError("ERR_EXEC_CONFIG", f"{group.group_id} 初始化组只能包含 TECH 任务。")
            module = "BOOTSTRAP"
            disciplines = ["tech"]
            milestones = {bundle.system_requirements.milestone_scope}
        else:
            if TaskKind.TECH in kinds:
                raise OrchestratorError("ERR_EXEC_CONFIG", f"{group.group_id} 生产组不能混入 TECH 初始化任务。")
            modules = {task.gdd_ref for task in sources}
            if len(modules) != 1 or None in modules:
                raise OrchestratorError("ERR_EXEC_CONFIG", f"{group.group_id} 必须属于同一个 GDD 模块。")
            # v1 requires SYS + 1-to-1 module mapping; v2 lifts both limits (supports pure ART/AUD and multi-group per module)
            if not is_v2 and TaskKind.SYS not in kinds:
                raise OrchestratorError("ERR_EXEC_CONFIG", f"{group.group_id} 必须属于同一个 GDD 模块并包含程序任务。")
            module = next(iter(modules))
            if (not is_v2 and module in used_modules) or f"INTEG-{module}" not in tasks:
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
            if (
                set(item.depends_on) - entries.keys()
                or (source.kind in (TaskKind.SYS, TaskKind.TECH) and item.landing == "required")
                or (item.landing == "required" and TaskKind.SYS not in kinds)
            ):
                raise OrchestratorError("ERR_EXEC_CONFIG", f"{item.task_id} 的组内依赖或落地声明无效。")
            if item.rigidity == "SAMPLE" and DISCIPLINES[source.kind] not in group.sample_rates:
                raise OrchestratorError("ERR_EXEC_CONFIG", f"{item.task_id} 缺少工种抽样比例。")
            if item.write_scope is not None and not all(
                # 目录项（/ 结尾）与精确到文件的文件项都允许；文件项只授权该
                # 文件本身（须与写域文件项全等，或位于写域目录项之下），
                # 防止 game/src/main.js/evil 借文件名前缀绕过。
                "\\" not in path and ".." not in path.split("/")
                and any(path == scope or (scope.endswith("/") and is_path_allowed(path, [scope]))
                        for scope in source.writable_paths)
                for path in item.write_scope
            ):
                raise OrchestratorError("ERR_EXEC_CONFIG", f"{item.task_id} 的写域超出编排授权。")
            scope = item.write_scope if item.write_scope is not None else source.writable_paths
            required, _ = mock_output_paths(
                source.kind.value,
                source.req_id or source.task_id,
                audio_events=audio_events.get(source.req_id, 0),
            )
            missing = [path for path in required if not is_path_allowed(path, scope)]
            if missing:
                raise OrchestratorError(
                    "ERR_EXEC_CONFIG",
                    f"{item.task_id} 的写域缺少 Mock 必需产出路径：" + "、".join(missing),
                    {"task_id": item.task_id, "missing_paths": missing},
                )
            tasks[source.task_id] = source.model_copy(
                update={"depends_on": sorted(set(source.depends_on) | set(item.depends_on))}
            )
        groups[group.group_id] = {
            "group_id": group.group_id,
            "group_kind": "integration" if is_integration else "bootstrap" if is_bootstrap else "production",
            "gdd_ref": module,
            "checkpoint": group.checkpoint,
            "task_ids": sorted(entries),
            "depends_on": sorted(group.depends_on),
            "external_tasks": [],
            "business_milestones": sorted(milestones if group.business_milestones is None else group.business_milestones),
            "disciplines_present": disciplines,
            "sample_rates": group.sample_rates,
            "sample_seed": group.sample_seed,
            "item_policies": {tid: item.model_dump(mode="json") for tid, item in entries.items()},
        }
    checkpoints = {group["checkpoint"] for group in groups.values()}
    if (groups.keys() & checkpoints) or (tasks.keys() & (groups.keys() | checkpoints)):
        raise OrchestratorError("ERR_EXEC_CONFIG", "组、任务和审批检查点标识须彼此独立。")
    for gid, group in groups.items():
        if set(group["depends_on"]) - groups.keys():
            raise OrchestratorError("ERR_EXEC_CONFIG", f"{gid} 引用了未知的前置组。")
    return groups


def build_execution_plan(session, bundle, *, template=None, overlays=None, require_template=False,
                         grouping_projection=None):
    overlays = overlays or {"task": [], "group": []}
    tasks = dict(session.tasks)
    if template is not None:
        groups = _configured_groups(tasks, bundle, template)
    elif require_template:
        raise OrchestratorError("ERR_EXEC_CONFIG", f"{session.project_id} {session.spec_version} 缺少匹配的执行模板。")
    else:
        groups = _auto_full_groups(tasks, bundle, grouping_projection)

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
        landings = sum(item["landing"] == "required" for item in group["item_policies"].values())
        if len(group["task_ids"]) + landings > limit:
            raise OrchestratorError("ERR_EXEC_CONFIG", f"{gid} 超过 {limit} 个子项，需先拆组。")

    for upstream, follower in overlays["group"]:
        if upstream not in groups or follower not in groups:
            raise OrchestratorError("ERR_EXEC_CONFLICT", "运行期组依赖引用了未知组。")
        groups[follower]["depends_on"] = sorted(set(groups[follower]["depends_on"]) | {upstream})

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
    legacy_sha256 = None
    if not template:
        legacy_groups = {
            gid: {
                **grp,
                "item_policies": {
                    tid: {**pol, "rigidity": "AUTO"}
                    for tid, pol in (grp.get("item_policies") or {}).items()
                },
            }
            for gid, grp in groups.items()
        }
        legacy_sha256 = stable_json_sha256({"groups": legacy_groups, "task_edges": task_edges, "demo": demo_enabled})
    return {
        "revision_seq": 1,
        "graph_sha256": stable_json_sha256(digest),
        **({"legacy_sha256": legacy_sha256} if legacy_sha256 else {}),
        "groups": groups,
        "demo": demo_enabled,
        "task_edges": task_edges,
        "overlays": overlays,
        "template": config,
        "max_items": limit,
        **({"grouping_projection": grouping_projection} if grouping_projection is not None else {}),
    }


def group_blockers(session, entry, active):
    return [
        *[group for group in entry["depends_on"] if group not in active],
        *[tid for tid in entry["external_tasks"] if session.tasks[tid].state != TaskStatus.SUCCEEDED],
    ]
