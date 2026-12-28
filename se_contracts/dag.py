"""Shared Kahn topological validation for DAG tasks."""

from __future__ import annotations

from collections import deque
from typing import Dict, List

from .schemas import OrchestratorError, TaskRecord


def validate_dag_acyclic(tasks: List[TaskRecord]) -> List[str]:
    """Kahn topological sort, detecting duplicate task IDs, missing dependencies and cycles (ERR_DAG_CYCLE)."""
    ids: set[str] = set()
    duplicate_ids: List[str] = []
    for t in tasks:
        if t.task_id in ids and t.task_id not in duplicate_ids:
            duplicate_ids.append(t.task_id)
        ids.add(t.task_id)
    if duplicate_ids:
        raise OrchestratorError(
            "ERR_DAG_CYCLE",
            f"任务依赖图存在重复任务 ID：{', '.join(duplicate_ids)}，无法完成拓扑排序。",
            {"duplicate_task_ids": duplicate_ids},
        )
    in_degree: Dict[str, int] = {t.task_id: 0 for t in tasks}
    successors: Dict[str, List[str]] = {t.task_id: [] for t in tasks}
    for t in tasks:
        for dep in dict.fromkeys(t.depends_on):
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
