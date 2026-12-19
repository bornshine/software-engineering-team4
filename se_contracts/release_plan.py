"""L2's versioned plan shared at the E1/E8 boundary."""
from copy import copy, deepcopy

from .hashing import stable_json_sha256
from .schemas import OrchestratorError, TaskKind, TaskRecord

RUNTIME_TASK_ID = "INTEG-RUNTIME"
RUNTIME_GROUP_ID = "TG-INTEG-RUNTIME"
RUNTIME_SCOPE = (
    "game/src/main.js", "game/index.html", "game/src/modules/input_handler.js",
    "game/src/modules/contract_registry.js", "game/src/modules/game_state.js",
    "game/src/modules/renderer.js", "game/src/modules/gdd-m01/", "game/tests/integration/",
)


def runtime_task(production_ids):
    return TaskRecord(task_id=RUNTIME_TASK_ID, title="运行时联调：接入真实入口",
                      kind=TaskKind.SYS, dev_stage="DEV_STAGE_3", role="ROLE_TECH_LEAD",
                      priority="P0", depends_on=sorted(set(production_ids)),
                      writable_paths=list(RUNTIME_SCOPE))


def publish_plan(session, plan):
    content = {
        "schema_version": "release-plan/v1",
        "project_id": session.project_id, "spec_version": session.spec_version,
        "plan_version": plan["revision_seq"], "groups": deepcopy(plan["groups"]),
        "task_edges": deepcopy(plan["task_edges"]),
        "acceptance": {"engine": session.tech_profile.engine_plugin_id,
                       "handoff_sha256": session.canonical_sha256,
                       "scenarios": "approved-by-plan"},
    }
    return {**content, "plan_sha256": stable_json_sha256(content)}


def adopt_published_plan_graph(session, plan, *, validate=True):
    """Mirror L2's authoritative task graph into the L3 session.

    L2 compiles architecture-only checkpoints such as ``XINTEG-*`` and
    module-level hard dependencies into its plan.  They are not dispatch
    groups, but the plan graph is still the authority for ordering.  A
    freshly built L3 session only knows the handoff-derived production
    graph, so before validating a published plan we mirror the L2-only
    INTEG checkpoints and the authoritative edges into the session.

    Unknown non-XINTEG tasks are never invented: they are left for
    ``validate_published_plan`` to reject.  Validation runs against a
    copy first, so a rejected plan cannot mutate the live session.
    """
    if not isinstance(plan, dict) or not isinstance(plan.get("task_edges"), dict):
        return plan
    edges = plan["task_edges"]
    candidate = deepcopy(session.tasks)
    for tid, deps in edges.items():
        if not isinstance(deps, list) or not all(isinstance(dep, str) for dep in deps):
            continue
        if tid in candidate:
            continue
        if not str(tid).startswith("XINTEG-"):
            continue
        candidate[tid] = TaskRecord(
            task_id=tid,
            title=f"跨模块联调检查点 {tid}"[:120],
            kind=TaskKind.INTEG,
            dev_stage="DEV_STAGE_3",
            role="ROLE_TECH_LEAD",
            priority="P1",
            depends_on=sorted(set(deps)),
            estimate_hours=2.0,
            writable_paths=[],
            scenario_paths=[],
            guidance_notes=["L2 侧跨模块联调检查点（仅用于计划图校验，不向 L3 派发）。"],
        )
    for tid, task in candidate.items():
        deps = edges.get(tid)
        if isinstance(deps, list) and all(isinstance(dep, str) for dep in deps):
            task.depends_on = sorted(set(deps))
    view = copy(session)
    view.tasks = candidate
    if validate:
        validate_published_plan(view, plan)
    session.tasks.clear()
    session.tasks.update(candidate)
    return plan


def validate_published_plan(session, plan):
    if not isinstance(plan, dict):
        raise OrchestratorError("ERR_EXEC_CONFLICT", "缺少 L2 发布计划。")
    groups, edges = plan.get("groups"), plan.get("task_edges")
    local_edges = {tid: sorted(task.depends_on) for tid, task in session.tasks.items()}
    contents = {name: value for name, value in plan.items() if name != "plan_sha256"}
    if (plan.get("schema_version") != "release-plan/v1"
            or plan.get("plan_sha256") != stable_json_sha256(contents)
            or (plan.get("project_id"), plan.get("spec_version")) != (session.project_id, session.spec_version)
            or type(plan.get("plan_version")) is not int or plan["plan_version"] < 1
            or not isinstance(groups, dict) or edges != local_edges
            or plan.get("acceptance") != {"engine": session.tech_profile.engine_plugin_id,
                                          "handoff_sha256": session.canonical_sha256,
                                          "scenarios": "approved-by-plan"}):
        raise OrchestratorError("ERR_EXEC_CONFLICT", "L2 发布计划的版本、摘要、任务图或验收绑定不符。")
    owners = {}
    for gid, group in groups.items():
        if (not isinstance(group, dict) or group.get("group_id") != gid
                or type(group.get("required")) is not bool or not group.get("task_ids")
                or not isinstance(group.get("depends_on"), list)):
            raise OrchestratorError("ERR_EXEC_CONFLICT", "L2 发布计划组契约无效。")
        for tid in group["task_ids"]:
            if tid not in local_edges or tid in owners:
                raise OrchestratorError("ERR_EXEC_CONFLICT", "L2 发布计划任务重复或不存在。")
            owners[tid] = gid
    expected = {tid for tid, task in session.tasks.items()
                if task.kind in (TaskKind.TECH, TaskKind.SYS, TaskKind.NAR, TaskKind.ART, TaskKind.AUD)}
    integ = groups.get(RUNTIME_GROUP_ID) or {}
    if set(owners) != expected or (RUNTIME_TASK_ID in expected and
            (integ.get("task_ids") != [RUNTIME_TASK_ID] or integ.get("required") is not True)):
        raise OrchestratorError("ERR_EXEC_CONFLICT", "L2 发布计划缺少生产或必需运行时联调任务。")
    for gid, group in groups.items():
        mandatory = {owners[dep] for tid in group["task_ids"] for dep in local_edges[tid]
                     if dep in owners and owners[dep] != gid}
        if not mandatory <= set(group["depends_on"]) <= set(groups) - {gid}:
            raise OrchestratorError("ERR_EXEC_CONFLICT", "L2 发布计划跨组依赖不完整或无效。")
    return plan
