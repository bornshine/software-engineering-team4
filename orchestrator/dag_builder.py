from __future__ import annotations
from se_contracts.release_plan import (
    RUNTIME_TASK_ID as RUNTIME_INTEG_TASK_ID,
    runtime_scope_for,
    runtime_task,
)

from collections import deque
from typing import Any, Dict, List, Optional

from .schemas import HandoffBundle, OrchestratorError, TaskGraph, TaskKind, TaskRecord
from .tech_bootstrap import get_scenario_dir, get_task_writable_paths

TECH_TASK_ID = "TECH-001"
FINAL_TASK_ID = "QA-FINAL"


def resolve_engine_plugin_id(engine_plugin_id: Optional[str] = None) -> Optional[str]:
    """规范化引擎插件 ID；未显式传入返回 None（P1-3）。

    不再回退注册中心默认插件（内置默认 web-canvas-ts）：引擎缺失时静默按
    HTML 写域建图正是 90-104 轮联调误杀的根源。调用方须显式传项目引擎
    （session.tech_profile.engine_plugin_id）；传 None 时写域走引擎无关的
    标准 game/ 目录规范，由上层在正式派发前校验引擎已确认。
    """
    clean = str(engine_plugin_id or "").strip().lower()
    return clean or None


def refresh_task_writable_paths(
    session_or_tasks: Any,
    engine_plugin_id: Optional[str] = None,
) -> List[str]:
    """按引擎插件刷新会话内全部任务的独占写域（供 G1 显式切换引擎后调用）。

    接受 ``SessionState``（含 ``tasks`` 字典）或 ``List[TaskRecord]``。
    返回被刷新任务 ID 列表。
    """
    resolved = resolve_engine_plugin_id(engine_plugin_id)
    tasks_obj = getattr(session_or_tasks, "tasks", session_or_tasks)
    tasks = list(tasks_obj.values()) if isinstance(tasks_obj, dict) else list(tasks_obj)
    refreshed: List[str] = []
    for task in tasks:
        if task.task_id == RUNTIME_INTEG_TASK_ID:
            task.writable_paths = list(runtime_scope_for(resolved))
        else:
            task.writable_paths = get_task_writable_paths(
                task.kind,
                req_id=task.req_id,
                gdd_ref=task.gdd_ref,
                engine_plugin_id=resolved,
            )
        refreshed.append(task.task_id)
    return refreshed


def build_task_graph(
    bundle: HandoffBundle,
    *,
    engine_plugin_id: Optional[str] = None,
    runtime_integration: bool = True,
) -> TaskGraph:
    """
    §6.1~§6.2 确定性建图：
    - 1 个 TECH-001 (DEV_STAGE_1)
    - N 个生产任务，任务 ID 严格沿用 req_id (DEV_STAGE_2)
    - M 个模块联调任务 INTEG-<gdd_id> (DEV_STAGE_3)
    - 1 个运行时联调任务 INTEG-RUNTIME (DEV_STAGE_3)，依赖全部生产任务。
      默认包含该任务：它是正式 P0 联调包，L2 图/E1 计划/L3 总合流必须同形；
      ``integration_owner`` 只决定由谁执行 E8/合并，不决定任务是否存在。
    - 1 个 QA-FINAL (DEV_STAGE_4)

    ``engine_plugin_id`` 透传到 ``get_task_writable_paths``，使引擎插件自定义写域生效；
    未传入时不默认任何引擎（P1-3），写域走引擎无关的标准目录规范。
    """
    resolved_engine = resolve_engine_plugin_id(engine_plugin_id)
    tasks: List[TaskRecord] = []

    tech_task = TaskRecord(
        task_id=TECH_TASK_ID,
        title="技术定型与共享契约骨架",
        kind=TaskKind.TECH,
        dev_stage="DEV_STAGE_1",
        role="ROLE_TECH_LEAD",
        priority="P0",
        depends_on=[],
        writable_paths=get_task_writable_paths(TaskKind.TECH, engine_plugin_id=resolved_engine),
    )
    tasks.append(tech_task)

    module_children: Dict[str, List[str]] = {mod.gdd_id: [] for mod in bundle.gdd_index.modules}

    def _add_prod_task(
        *,
        req_id: str,
        title: str,
        kind: TaskKind,
        role: str,
        gdd_ref: str,
        priority: str,
        reuse_group: str | None = None,
    ) -> None:
        scenario_paths = [f"{get_scenario_dir(req_id)}index.yaml"] if kind == TaskKind.SYS else []
        tasks.append(
            TaskRecord(
                task_id=req_id,
                title=title,
                kind=kind,
                dev_stage="DEV_STAGE_2",
                role=role,
                req_id=req_id,
                gdd_ref=gdd_ref,
                priority=priority,
                reuse_group=reuse_group,
                depends_on=[TECH_TASK_ID],
                writable_paths=get_task_writable_paths(
                    kind,
                    req_id=req_id,
                    engine_plugin_id=resolved_engine,
                ),
                scenario_paths=scenario_paths,
            )
        )
        if gdd_ref in module_children:
            module_children[gdd_ref].append(req_id)

    for s in bundle.system_requirements.stage_deliverables:
        _add_prod_task(
            req_id=s.req_id,
            title=s.title,
            kind=TaskKind.SYS,
            role="ROLE_SYS_DEV",
            gdd_ref=s.linked_gdd_ref,
            priority=s.priority,
        )

    for n in bundle.narrative_requirements.stage_deliverables:
        _add_prod_task(
            req_id=n.req_id,
            title=n.title,
            kind=TaskKind.NAR,
            role="ROLE_NARRATIVE",
            gdd_ref=n.linked_gdd_ref,
            priority=n.priority,
        )

    for a in bundle.art_requirements.stage_deliverables:
        _add_prod_task(
            req_id=a.req_id,
            title=a.title,
            kind=TaskKind.ART,
            role="ROLE_ART_2D",
            gdd_ref=a.linked_gdd_ref,
            priority=a.priority,
            reuse_group=a.reuse_group,
        )

    for au in bundle.audio_requirements.stage_deliverables:
        _add_prod_task(
            req_id=au.req_id,
            title=au.title,
            kind=TaskKind.AUD,
            role="ROLE_AUDIO",
            gdd_ref=au.linked_gdd_ref,
            priority=au.priority,
        )

    integ_ids: List[str] = []
    for mod in bundle.gdd_index.modules:
        integ_id = f"INTEG-{mod.gdd_id}"
        deps = module_children.get(mod.gdd_id, []) or [TECH_TASK_ID]
        tasks.append(
            TaskRecord(
                task_id=integ_id,
                title=f"{mod.title} · 模块联调",
                kind=TaskKind.INTEG,
                dev_stage="DEV_STAGE_3",
                role="ROLE_TECH_LEAD",
                gdd_ref=mod.gdd_id,
                priority=mod.priority,
                depends_on=list(deps),
                writable_paths=get_task_writable_paths(
                    TaskKind.INTEG,
                    gdd_ref=mod.gdd_id,
                    engine_plugin_id=resolved_engine,
                ),
            )
        )
        integ_ids.append(integ_id)

    if runtime_integration:
        # L2-1: when the execution plane owns runtime integration (the default
        # ``integration_owner=execution``), both layers must add the same
        # INTEG-RUNTIME TaskRecord (title/deps/write scope). L3 constructs it
        # with ``se_contracts.release_plan.runtime_task``; L2 uses the very same
        # builder. Legacy ``integration_owner=orchestrator`` keeps the old graph.
        production_ids = [
            task.task_id for task in tasks
            if task.kind in (TaskKind.SYS, TaskKind.NAR, TaskKind.ART, TaskKind.AUD)
            and task.gdd_ref
        ]
        if production_ids:
            # P1-3: 联调写域按项目引擎选（Godot 不再拿 HTML 写域）。
            tasks.append(runtime_task(production_ids, engine=resolved_engine))
            integ_ids.append(tasks[-1].task_id)

    tasks.append(
        TaskRecord(
            task_id=FINAL_TASK_ID,
            title="全链路封版终验",
            kind=TaskKind.QA_FINAL,
            dev_stage="DEV_STAGE_4",
            role="ROLE_QA_INTEG",
            priority="P0",
            depends_on=integ_ids or [TECH_TASK_ID],
            writable_paths=get_task_writable_paths(
                TaskKind.QA_FINAL,
                engine_plugin_id=resolved_engine,
            ),
        )
    )

    # Kahn 环检测与规范化边表
    validate_dag_acyclic(tasks)
    edges: List[List[str]] = []
    for t in tasks:
        for dep in t.depends_on:
            edges.append([dep, t.task_id])

    return TaskGraph(
        project_id=bundle.manifest.project_id,
        spec_version=bundle.manifest.spec_version,
        tasks=tasks,
        edges=edges,
    )


def validate_dag_acyclic(tasks: List[TaskRecord]) -> List[str]:
    """Kahn 算法拓扑排序，同时检出缺边与环路（ERR_DAG_CYCLE）。"""
    ids = {t.task_id for t in tasks}
    in_degree: Dict[str, int] = {t.task_id: 0 for t in tasks}
    successors: Dict[str, List[str]] = {t.task_id: [] for t in tasks}
    for t in tasks:
        for dep in t.depends_on:
            if dep not in ids:
                raise OrchestratorError(
                    "ERR_DAG_CYCLE",
                    f"任务 {t.task_id} 依赖了不存在的前置节点 {dep}。",
                    {"task_id": t.task_id, "missing_dep": dep},
                )
            if dep == t.task_id:
                raise OrchestratorError(
                    "ERR_DAG_CYCLE",
                    f"任务 {t.task_id} 存在自环依赖。",
                    {"task_id": t.task_id},
                )
            successors[dep].append(t.task_id)
            in_degree[t.task_id] += 1

    queue = deque(sorted([tid for tid, deg in in_degree.items() if deg == 0]))
    order: List[str] = []
    while queue:
        curr = queue.popleft()
        order.append(curr)
        for nxt in sorted(successors[curr]):
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                queue.append(nxt)

    if len(order) != len(tasks):
        raise OrchestratorError(
            "ERR_DAG_CYCLE",
            "任务依赖图存在环路，无法完成拓扑排序。",
            {"cycle_nodes": [tid for tid, d in in_degree.items() if d > 0]},
        )
    return order
