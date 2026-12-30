"""Pure L2 E1 group planner (zero imports from execution_plane).

Projects the orchestrator DAG onto E1 authorization groups:
- BOOTSTRAP group for TECH-001 (Option 1A)
- Production groups for all SYS / NAR / ART / AUD tasks (supports pure non-SYS groups,
  multi-group per GDD module, and C-1 reuse_group serialization).
"""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional
import yaml

from se_contracts.context import is_non_runtime_nar_style_guide
from se_contracts.dag import validate_dag_acyclic
from se_contracts.hashing import stable_json_sha256
from se_contracts.integ_runtime_contract import (
    CHECKPOINT as RUNTIME_INTEG_CHECKPOINT,
    GROUP_ID as RUNTIME_INTEG_GROUP_ID,
    TASK_ID as RUNTIME_INTEG_TASK_ID,
)
from se_contracts.schemas import HandoffBundle, OrchestratorError, SessionState, TaskKind, TaskStatus
from se_contracts.write_scope import is_path_allowed
from orchestrator.pilot_profile import build_e1_pilot_state

KIND_TO_DISCIPLINE = {
    TaskKind.TECH: "tech",
    TaskKind.SYS: "system",
    TaskKind.NAR: "narrative",
    TaskKind.ART: "art",
    TaskKind.AUD: "audio",
}


def load_e1_templates(paths: List[str], base_dir: Path) -> Dict[tuple[str, str], Dict[str, Any]]:
    """Load optional deployment YAML templates for custom E1 group projections."""
    out: Dict[tuple[str, str], Dict[str, Any]] = {}
    for raw in paths or []:
        path = Path(raw)
        if not path.is_absolute():
            path = (base_dir / path).resolve()
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
        except Exception as exc:
            raise OrchestratorError("ERR_EXEC_CONFIG", f"E1 模板读取失败 ({path.name}): {exc}") from exc
        if not isinstance(data, dict) or data.get("schema_version") not in {"execution-template/v1", "execution-template/v2"}:
            raise OrchestratorError("ERR_EXEC_CONFIG", f"E1 模板 schema_version 无效: {path.name}")
        pid = str(data.get("project_id") or "")
        specs = data.get("spec_versions") or []
        if not pid or not isinstance(specs, list) or not specs:
            raise OrchestratorError("ERR_EXEC_CONFIG", f"E1 模板缺少 project_id 或 spec_versions: {path.name}")
        for spec in specs:
            key = (pid, str(spec))
            if key in out:
                raise OrchestratorError("ERR_EXEC_CONFIG", f"{pid} {spec} 存在多份 E1 模板。")
            out[key] = data
    return out


def build_e1_plan(
    session: SessionState,
    bundle: HandoffBundle,
    *,
    template: Optional[Dict[str, Any]] = None,
    architecture: Optional[Dict[str, Any]] = None,
    pilot_gate: str = "auto",
) -> Dict[str, Any]:
    """Build deterministic E1 group plan covering TECH-001 (BOOTSTRAP) + all production tasks.

    v6: when ``architecture`` (an arch-plan/v1 dict) is supplied and no explicit E1
    template is configured, production groups follow the architecture's finer
    module split (one E1 group per architecture module, multiple groups per GDD).
    """
    tasks = {tid: t.model_copy(deep=True) for tid, t in session.tasks.items()}
    groups: Dict[str, Dict[str, Any]] = {}
    architecture_used = False

    if template is not None:
        is_v2 = template.get("schema_version") == "execution-template/v2"
        seen_template_tids: Dict[str, str] = {}
        for g in template.get("groups", []):
            gid = str(g["group_id"])
            if gid in groups:
                raise OrchestratorError("ERR_EXEC_CONFIG", f"E1 模板存在重复 group_id: {gid}")
            items = list(g.get("items") or [])
            tids = [str(it["task_id"]) for it in items]
            for tid_chk in tids:
                if tid_chk in seen_template_tids:
                    raise OrchestratorError(
                        "ERR_EXEC_CONFIG",
                        f"E1 模板任务 {tid_chk} 同时属于多个组: {seen_template_tids[tid_chk]} 与 {gid}",
                    )
            sources = [tasks.get(tid) for tid in tids]
            is_integration = g.get("group_kind") == "integration"
            if is_integration and any(t is None for t in sources):
                # 正式联调组（TG-INTEG-RUNTIME）由执行层自有派发：编排层
                # 任务图不含 INTEG-RUNTIME 时跳过该组，不阻断 L2 建图；
                # 执行层 plan 仍含该组并走总合流通道。
                continue
            if any(t is None or t.kind not in KIND_TO_DISCIPLINE for t in sources):
                raise OrchestratorError("ERR_EXEC_CONFIG", f"E1 组 {gid} 包含未知或非生产任务。")
            kinds = {t.kind for t in sources}
            is_boot = g.get("group_kind") == "bootstrap" or kinds == {TaskKind.TECH}
            if is_integration:
                if kinds != {TaskKind.SYS}:
                    raise OrchestratorError("ERR_EXEC_CONFIG", f"E1 联调组 {gid} 只能包含 SYS 任务。")
                gdd_ref = None
                disciplines = ["system"]
                milestones = [bundle.system_requirements.milestone_scope]
            elif is_boot:
                gdd_ref = "BOOTSTRAP"
                disciplines = ["tech"]
                milestones = [bundle.system_requirements.milestone_scope]
            else:
                modules = {t.gdd_ref for t in sources}
                if len(modules) != 1 or None in modules:
                    raise OrchestratorError("ERR_EXEC_CONFIG", f"E1 组 {gid} 必须属于同一 GDD 模块。")
                if not is_v2 and TaskKind.SYS not in kinds:
                    raise OrchestratorError("ERR_EXEC_CONFIG", f"v1 模板组 {gid} 必须包含 SYS 任务。")
                gdd_ref = next(iter(modules))
                disciplines = [KIND_TO_DISCIPLINE[k] for k in (TaskKind.SYS, TaskKind.NAR, TaskKind.ART, TaskKind.AUD) if k in kinds]
                milestones = sorted({
                    getattr(bundle, f"{d}_requirements").milestone_scope
                    for d in disciplines
                    if hasattr(bundle, f"{d}_requirements")
                })
            policies: Dict[str, Dict[str, Any]] = {}
            for it, src in zip(items, sources):
                ws = it.get("write_scope")
                if ws is not None and not all(is_path_allowed(p, src.writable_paths) for p in ws):
                    raise OrchestratorError("ERR_EXEC_CONFIG", f"{src.task_id} 模板写域超出编排上限。")
                policies[src.task_id] = {
                    "task_id": src.task_id,
                    "rigidity": it.get("rigidity", "AUTO"),
                    "landing": it.get("landing", "none"),
                    "write_scope": ws or list(src.writable_paths),
                    "depends_on": list(it.get("depends_on") or []),
                }
            groups[gid] = {
                "group_id": gid,
                "group_kind": "integration" if is_integration else "bootstrap" if is_boot else "production",
                "gdd_ref": gdd_ref,
                "checkpoint": str(g.get("checkpoint") or f"{gid}-M1"),
                "task_ids": sorted(tids),
                "depends_on": sorted(set(g.get("depends_on") or [])),
                "disciplines_present": disciplines,
                "business_milestones": list(g.get("business_milestones") or milestones),
                "item_policies": policies,
                "reuse_groups": sorted({t.reuse_group for t in sources if t.reuse_group}),
                "required": True if is_integration else g.get("required", True),
            }
            for tid_chk in tids:
                seen_template_tids[tid_chk] = gid
        # Ensure TECH-001 always has a BOOTSTRAP group when TECH-001 is present and not already assigned
        if "TECH-001" in tasks and not any("TECH-001" in grp["task_ids"] for grp in groups.values()):
            boot_gid = "TG-BOOTSTRAP-TECH"
            groups[boot_gid] = _make_bootstrap_group(tasks["TECH-001"], bundle)
            for gid, grp in groups.items():
                if gid != boot_gid and boot_gid not in grp["depends_on"]:
                    grp["depends_on"] = sorted(set(grp["depends_on"]) | {boot_gid})
        # Also auto-cover any remaining production tasks not explicitly listed in a partial template
        covered = {tid for grp in groups.values() for tid in grp["task_ids"]}
        rem_by_mod: Dict[str, List[Any]] = defaultdict(list)
        for t in sorted(tasks.values(), key=lambda x: x.task_id):
            if t.kind in (TaskKind.SYS, TaskKind.NAR, TaskKind.ART, TaskKind.AUD) and t.task_id not in covered and t.gdd_ref:
                rem_by_mod[t.gdd_ref].append(t)
        boot_deps = [gid for gid, grp in groups.items() if grp["group_kind"] == "bootstrap"]
        for mod, mod_tasks in sorted(rem_by_mod.items()):
            gid = f"TG-{mod}-EXTRA"
            groups[gid] = _make_production_group(gid, mod, mod_tasks, bundle, boot_deps)
    elif isinstance(architecture, dict) and architecture.get("modules"):
        architecture_used = True
        boot_gid = "TG-BOOTSTRAP-TECH"
        boot_deps: List[str] = []
        if "TECH-001" in tasks:
            groups[boot_gid] = _make_bootstrap_group(tasks["TECH-001"], bundle)
            boot_deps = [boot_gid]
        covered: set[str] = set()
        for mod in sorted(architecture.get("modules", []), key=lambda m: str(m.get("module_id"))):
            gdd_ref = str(mod.get("gdd_ref") or "")
            mid = str(mod.get("module_id") or "")
            tids = [str(t) for t in mod.get("task_ids") or []]
            if not mid or not gdd_ref:
                raise OrchestratorError("ERR_EXEC_CONFIG", f"架构模块缺少 module_id/gdd_ref: {mod!r}")
            gdd_modules = getattr(getattr(bundle, "gdd_index", None), "modules", None)
            if gdd_modules is None:
                gdd_modules = getattr(bundle, "gdd_index", None) or []
            if gdd_ref not in {g.gdd_id for g in gdd_modules}:
                raise OrchestratorError("ERR_EXEC_CONFIG", f"架构模块 {mid} 的 gdd_ref 不存在: {gdd_ref}")
            mod_tasks: List[Any] = []
            for tid in sorted(tids):
                task = tasks.get(tid)
                if task is None or task.kind not in KIND_TO_DISCIPLINE:
                    raise OrchestratorError("ERR_EXEC_CONFIG", f"架构模块 {mid} 包含未知或非生产任务: {tid}")
                if task.gdd_ref != gdd_ref:
                    raise OrchestratorError(
                        "ERR_EXEC_CONFIG", f"架构模块 {mid}（{gdd_ref}）不能包含属于 {task.gdd_ref} 的任务 {tid}"
                    )
                mod_tasks.append(task)
                covered.add(tid)
            if not mod_tasks:
                continue
            gid = f"TG-{mid}"
            if gid in groups:
                raise OrchestratorError("ERR_EXEC_CONFIG", f"E1 组 ID 冲突: {gid}")
            groups[gid] = _make_production_group(gid, gdd_ref, mod_tasks, bundle, boot_deps)
            groups[gid]["architecture_module_id"] = mid
            groups[gid]["module_title"] = str(mod.get("title") or mid)
        # Defensive: auto-cover production tasks the architecture did not assign.
        rem_by_mod: Dict[str, List[Any]] = defaultdict(list)
        for t in sorted(tasks.values(), key=lambda x: x.task_id):
            if t.kind in (TaskKind.SYS, TaskKind.NAR, TaskKind.ART, TaskKind.AUD) and t.task_id not in covered and t.gdd_ref:
                rem_by_mod[t.gdd_ref].append(t)
        for mod, mod_tasks in sorted(rem_by_mod.items()):
            gid = f"TG-{mod}-EXTRA"
            groups[gid] = _make_production_group(gid, mod, mod_tasks, bundle, boot_deps)
    else:
        boot_deps = []
        if "TECH-001" in tasks:
            boot_gid = "TG-BOOTSTRAP-TECH"
            groups[boot_gid] = _make_bootstrap_group(tasks["TECH-001"], bundle)
            boot_deps = [boot_gid]
        by_mod: Dict[str, List[Any]] = defaultdict(list)
        for t in sorted(tasks.values(), key=lambda x: x.task_id):
            if t.kind in (TaskKind.SYS, TaskKind.NAR, TaskKind.ART, TaskKind.AUD) and t.gdd_ref:
                by_mod[t.gdd_ref].append(t)
        for mod, mod_tasks in sorted(by_mod.items()):
            gid = f"TG-{mod}"
            groups[gid] = _make_production_group(gid, mod, mod_tasks, bundle, boot_deps)

    # L2-1: the formal runtime-integration group must exist in the L2 E1 plan,
    # not only in the L3 local plan. Without it the plan never dispatches
    # INTEG-RUNTIME and L2/L3 expected-group sets diverge (the L3 total gate
    # waits forever for a group L2 does not know about).
    #
    # It is deliberately *not* part of ``grouping_projection``: that projection
    # carries production module membership and L3's ``_project_production_groups``
    # rejects the reserved INTEG group; L3 derives the identical integration
    # group itself from its local task graph.
    if RUNTIME_INTEG_TASK_ID in tasks and not any(
        RUNTIME_INTEG_TASK_ID in grp.get("task_ids", []) for grp in groups.values()
    ):
        if RUNTIME_INTEG_GROUP_ID in groups:
            raise OrchestratorError(
                "ERR_EXEC_CONFIG", f"E1 组 ID 冲突: {RUNTIME_INTEG_GROUP_ID}"
            )
        groups[RUNTIME_INTEG_GROUP_ID] = _make_runtime_integration_group(
            tasks[RUNTIME_INTEG_TASK_ID], bundle
        )
    # Remote release hard-gate contract: every group carries an explicit
    # boolean ``required``; ``validate_published_plan`` rejects groups without it.
    for group in groups.values():
        group.setdefault("required", True)
    validate_dag_acyclic(list(tasks.values()))
    _propagate_group_dependencies(groups, tasks)
    _validate_group_dag(groups)
    task_edges = {tid: sorted(t.depends_on) for tid, t in sorted(tasks.items())}
    graph_sha = stable_json_sha256({"groups": groups, "task_edges": task_edges})
    plan: Dict[str, Any] = {
        "schema_version": "e1-plan/v2",
        "revision_seq": 1,
        "graph_sha256": graph_sha,
        "groups": groups,
        "task_edges": task_edges,
    }
    if architecture_used:
        plan["schema_version"] = "e1-plan/v3"
        plan["architecture_hash"] = stable_json_sha256(architecture)
    # R-02: derive the vertical-slice boundary from the architecture profile.
    # Old/template plans (no pilot_profile) keep the exact pre-R-02 layout.
    if architecture_used and isinstance(architecture, dict):
        pilot_state = build_e1_pilot_state(
            architecture.get("pilot_profile"), groups, gate_mode=pilot_gate
        )
        if pilot_state is not None:
            plan["pilot"] = pilot_state
    return plan


def _make_bootstrap_group(tech_task, bundle: HandoffBundle) -> Dict[str, Any]:
    return {
        "group_id": "TG-BOOTSTRAP-TECH",
        "group_kind": "bootstrap",
        "gdd_ref": "BOOTSTRAP",
        "checkpoint": "TG-BOOTSTRAP-TECH-M0",
        "task_ids": [tech_task.task_id],
        "depends_on": [],
        "disciplines_present": ["tech"],
        "business_milestones": [bundle.system_requirements.milestone_scope],
        "item_policies": {
            tech_task.task_id: {
                "task_id": tech_task.task_id,
                "rigidity": "AUTO",
                "landing": "none",
                "write_scope": list(tech_task.writable_paths),
                "depends_on": [],
            }
        },
        "reuse_groups": [],
        "required": True,
    }


def _make_production_group(
    gid: str,
    gdd_ref: str,
    mod_tasks: List[Any],
    bundle: HandoffBundle,
    depends_on: List[str],
) -> Dict[str, Any]:
    kinds = {t.kind for t in mod_tasks}
    has_sys = TaskKind.SYS in kinds
    disciplines = [KIND_TO_DISCIPLINE[k] for k in (TaskKind.SYS, TaskKind.NAR, TaskKind.ART, TaskKind.AUD) if k in kinds]
    milestones = sorted({
        getattr(bundle, f"{d}_requirements").milestone_scope
        for d in disciplines
        if hasattr(bundle, f"{d}_requirements")
    })
    nar_reqs = getattr(bundle, "narrative_requirements", None)
    nar_gc = getattr(nar_reqs, "global_constraints", None)
    nar_gc_dict = nar_gc if isinstance(nar_gc, dict) else None
    is_zero_text_nar = bool(nar_gc_dict and nar_gc_dict.get("zero_player_text") is True)
    nar_deliverables_by_req = {
        str(getattr(d, "req_id", "") or ""): d
        for d in (getattr(nar_reqs, "stage_deliverables", None) or [])
        if getattr(d, "req_id", None)
    }
    policies: Dict[str, Dict[str, Any]] = {}
    last_in_reuse: Dict[str, str] = {}
    for t in mod_tasks:
        intra_deps: List[str] = []
        if t.reuse_group:
            if t.reuse_group in last_in_reuse:
                intra_deps.append(last_in_reuse[t.reuse_group])
            last_in_reuse[t.reuse_group] = t.task_id
        nar_req_id = str(t.req_id or t.task_id).strip()
        nar_item = nar_deliverables_by_req.get(nar_req_id) if t.kind == TaskKind.NAR else None
        skip_nar_landing = is_zero_text_nar or (
            t.kind == TaskKind.NAR
            and is_non_runtime_nar_style_guide(
                nar_item if nar_item is not None else ({"req_id": nar_req_id} if nar_req_id else None),
                nar_gc_dict,
            )
        )
        policies[t.task_id] = {
            "task_id": t.task_id,
            "rigidity": "RIGID" if t.kind in (TaskKind.ART, TaskKind.AUD) else "AUTO",
            "landing": "required" if (has_sys and t.kind == TaskKind.NAR and not skip_nar_landing) else "none",
            "write_scope": list(t.writable_paths),
            "depends_on": intra_deps,
        }
    return {
        "group_id": gid,
        "group_kind": "production",
        "gdd_ref": gdd_ref,
        "checkpoint": f"{gid}-M1",
        "task_ids": [t.task_id for t in mod_tasks],
        "depends_on": sorted(set(depends_on)),
        "disciplines_present": disciplines,
        "business_milestones": milestones,
        "item_policies": policies,
        "reuse_groups": sorted(last_in_reuse.keys()),
    }


def _runtime_integ_write_scope(task: Any) -> List[str]:
    scope = list(getattr(task, "writable_paths", None) or [])
    if not scope:
        raise OrchestratorError(
            "ERR_ENGINE_PLUGIN_MISSING",
            f"联调任务 {getattr(task, 'task_id', '?')} 缺少按引擎确定的写域"
            "（writable_paths 为空）；请先确认项目引擎并重建任务图，"
            "不再默认 HTML 写域。")
    return scope


def _make_runtime_integration_group(task: Any, bundle: HandoffBundle) -> Dict[str, Any]:
    """E1 entry for TG-INTEG-RUNTIME (mirrors execution_plane.integ_runtime)."""
    return {
        "group_id": RUNTIME_INTEG_GROUP_ID,
        "group_kind": "integration",
        "gdd_ref": None,
        "checkpoint": RUNTIME_INTEG_CHECKPOINT,
        "task_ids": [task.task_id],
        "depends_on": [],
        "disciplines_present": ["system"],
        "business_milestones": [bundle.system_requirements.milestone_scope],
        "item_policies": {
            task.task_id: {
                "task_id": task.task_id,
                "rigidity": "AUTO",
                "landing": "none",
                # P1-3: 联调写域缺失明确报错，不默认 HTML 写域
                # （main.js/index.html）误杀非 HTML 引擎项目。
                "write_scope": _runtime_integ_write_scope(task),
                "depends_on": [],
            }
        },
        "reuse_groups": [],
    }


def is_task_reused_or_waived(task: Any) -> bool:
    """Whether a task is already satisfied via delta reuse (REUSED+SUCCEEDED) or waiver (SKIPPED+waiver)."""
    if task is None:
        return False
    if task.state == TaskStatus.SUCCEEDED and getattr(task, "delta_tag", None) == "REUSED":
        return True
    skip = getattr(task, "skip", None)
    if task.state == TaskStatus.SKIPPED and bool(getattr(skip, "waiver", False)):
        return True
    return False


def group_is_ready(
    session: SessionState,
    entry: Dict[str, Any],
    active_groups: set[str],
    *,
    rework_ids: Optional[Iterable[str]] = None,
    replaces_inflight: bool = False,
) -> bool:
    """Whether an execution group is ready for (re)dispatch.

    ``rework_ids`` (v6.3) narrows the readiness check after a partial L2
    rejection: only the failed subset must be retryable; the remaining items
    stay ``WAITING_VERIFY`` because L3 preserved their approved artifacts.

    Batch B (#09): tasks already satisfied via cross-version reuse
    (``delta_tag == "REUSED"`` and ``SUCCEEDED``) or explicit waiver
    (``SKIPPED`` with ``skip.waiver is True``) do not block a partially
    reused/waived group, while a group whose tasks are ALL satisfied returns
    ``False`` so it never enters normal LLM production dispatch.
    """
    if any(dep not in active_groups for dep in entry.get("depends_on", [])):
        return False
    rework = {str(tid) for tid in (rework_ids or [])}
    actionable_states = (TaskStatus.PENDING, TaskStatus.READY, TaskStatus.FAILED)
    has_actionable = False
    for tid in entry.get("task_ids", []):
        task = session.tasks.get(tid)
        if task is None:
            return False
        if is_task_reused_or_waived(task) and not (rework and tid in rework):
            continue
        allowed = actionable_states
        if rework and tid not in rework:
            allowed = (*allowed, TaskStatus.WAITING_VERIFY)
            if replaces_inflight:
                # 验收契约升版/撤回后仅重跑受影响任务；同组已验收兄弟
                # （含已生效组投影为 SUCCEEDED 的兄弟）原样保留。
                allowed = (*allowed, TaskStatus.RUNNING, TaskStatus.SUCCEEDED)
        if task.state not in allowed:
            return False
        if task.state in actionable_states or (rework and tid in rework):
            has_actionable = True
    return has_actionable


def _propagate_group_dependencies(groups: Dict[str, Dict[str, Any]], tasks: Dict[str, Any]) -> None:
    """Mirror execution_plane.plan: lift cross-group task edges onto group depends_on.

    Production groups only depended on BOOTSTRAP in the auto projection; if a task
    in one group depends on a task in another group (custom handoff / delta), the
    group-level wait graph must include that upstream group so L2 dispatch does
    not start a follower before its upstream group's milestone is active.
    """
    owner = {tid: gid for gid, grp in groups.items() for tid in grp.get("task_ids", [])}
    for gid, grp in groups.items():
        upstream_groups = {
            owner[dep]
            for tid in grp.get("task_ids", [])
            for dep in (tasks[tid].depends_on if tid in tasks else [])
            if dep in owner and owner[dep] != gid
        }
        if upstream_groups:
            grp["depends_on"] = sorted(set(grp.get("depends_on") or []) | upstream_groups)


def _validate_group_dag(groups: Dict[str, Dict[str, Any]]) -> None:
    """Reject unknown group dependencies and group-level cycles after edge propagation."""
    from collections import deque

    for gid, grp in sorted(groups.items()):
        for dep in grp.get("depends_on") or []:
            if dep not in groups:
                raise OrchestratorError(
                    "ERR_EXEC_CONFIG",
                    f"E1 组 {gid} 引用了不存在或已跳过的依赖组: {dep}",
                )
    in_deg: Dict[str, int] = {gid: 0 for gid in groups}
    succ: Dict[str, List[str]] = {gid: [] for gid in groups}
    for gid, grp in groups.items():
        for dep in grp.get("depends_on") or []:
            in_deg[gid] += 1
            succ[dep].append(gid)
    queue = deque(sorted(gid for gid, deg in in_deg.items() if deg == 0))
    visited = 0
    while queue:
        cur = queue.popleft()
        visited += 1
        for nxt in succ[cur]:
            in_deg[nxt] -= 1
            if in_deg[nxt] == 0:
                queue.append(nxt)
    if visited != len(groups):
        cyc = sorted(gid for gid, deg in in_deg.items() if deg > 0)
        raise OrchestratorError(
            "ERR_EXEC_CONFIG",
            f"E1 组依赖图存在循环依赖: {cyc}",
        )
