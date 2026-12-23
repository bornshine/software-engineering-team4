"""R-02 垂直切片（pilot profile）的推导、规范化校验与扩面闸门评估。

本模块是**纯函数层**：不访问数据库、不派发任务、不读配置。它被四处复用：

1. ``architecture_planner.deterministic_plan``：为确定性基线生成默认切片 profile
   （跨模块 XINTEG 交互路径 → 依赖闭包 → 切片模块/任务 → 交付清单/预算/退出标准）；
2. ``architecture_planner.validate_and_normalize``：对 LLM 声明的 ``pilot_profile``
   做结构、闭包、引用与预算完整性校验；缺省时按 XINTEG 路径自动推导；
3. ``e1_planner.build_e1_plan``：把 profile 投影为 E1 计划里的 ``plan["pilot"]``
   （切片组 / 扩面组 / 切片任务集合，供 engine 与 topology 使用）；
4. ``engine.dispatch_ready_groups``：派发前评估闸门（``evaluate_pilot_gate``），
   切片未通过时阻断全部扩面组的正常派发授权，并返回明确的停因/状态。

设计约束（与既有契约兼容）：

* 只在架构计划顶层新增 ``pilot_profile``，在 E1 计划顶层新增 ``pilot``；
  **不修改** E1 group entry 字段（legacy manifest 哈希只允许既有的
  ``architecture_module_id`` / ``xintegr_targets`` 两个 v3 键）；
* 存量项目/旧计划没有 ``pilot_profile`` 时，``plan["pilot"]`` 不生成，
  engine 侧闸门返回 ``None`` → 派发行为与旧版完全一致（opt-in 语义）；
* 闸门默认开启（``dag_architect.pilot_gate="auto"``）；仅允许通过配置
  ``dag_architect.pilot_gate="off"``（旧配置别名 ``architecture.pilot_gate`` 同样接受）
  显式关闭，LLM/计划本身不能把闸门声明为 off
  （``policy.enforcement`` 必须为 ``"gate"``）。
"""
from __future__ import annotations

import math
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

PILOT_SCHEMA_VERSION = "pilot-profile/v1"
PILOT_GATE_SCHEMA_VERSION = "pilot-gate/v1"
PILOT_PLAN_SCHEMA_VERSION = "pilot/v1"

# 扩面闸门状态（deterministic，供 API / 测试断言）
PILOT_PASSED = "pilot_passed"
PILOT_GATE_DISABLED = "pilot_gate_disabled"
PILOT_WAITING = "waiting_pilot"
PILOT_PENDING_APPROVAL = "pilot_pending_approval"
PILOT_FAILED = "pilot_failed"
PILOT_BUDGET_EXCEEDED = "pilot_budget_exceeded"
PILOT_EXIT_UNMET = "pilot_exit_criteria_unmet"
PILOT_GATE_INVALID = "pilot_gate_invalid"
PILOT_PASS_STATUSES = (PILOT_PASSED, PILOT_GATE_DISABLED)

CHECK_KINDS = (
    "groups_active",
    "tasks_succeeded",
    "xintegr_succeeded",
    "deliverables_complete",
)

DEFAULT_POLICY: Dict[str, Any] = {
    "enforcement": "gate",
    "release": "after_pilot_passed",
    "blocked_status": PILOT_WAITING,
    "description": (
        "切片验收通过前，扩面组不获得派发授权；切片失败、预算超限、待人工审批或"
        "退出标准未满足时均阻断扩面，待切片通过后按依赖释放。"
    ),
}

FAILED_DECISIONS = ("RETRY_EXHAUSTED",)
PENDING_DECISIONS = ("REQUIREMENT_DEFECT", "SPOT_CHECK")


# ---------------------------------------------------------------------------
# 基础读取工具
# ---------------------------------------------------------------------------
def _modules(plan: Mapping[str, Any]) -> List[Dict[str, Any]]:
    return [m for m in (plan.get("modules") or []) if isinstance(m, dict) and m.get("module_id")]


def _module_ids(plan: Mapping[str, Any]) -> List[str]:
    return [str(m["module_id"]) for m in _modules(plan)]


def _module_titles(plan: Mapping[str, Any]) -> Dict[str, str]:
    return {str(m["module_id"]): _clean(str(m.get("title") or m["module_id"]), 60) for m in _modules(plan)}


def _tasks(plan: Mapping[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {str(t["task_id"]): t for t in (plan.get("tasks") or []) if isinstance(t, dict) and t.get("task_id")}


def _task_module(tasks: Mapping[str, Mapping[str, Any]]) -> Dict[str, str]:
    return {str(tid): str(t.get("module_id") or "") for tid, t in tasks.items()}


def _module_tasks(plan: Mapping[str, Any]) -> Dict[str, List[str]]:
    ordered: Dict[str, List[str]] = {mid: [] for mid in _module_ids(plan)}
    for tid, t in _tasks(plan).items():
        mid = str(t.get("module_id") or "")
        if mid in ordered:
            ordered[mid].append(tid)
    for mid in ordered:
        ordered[mid].sort()
    return ordered


def _xintegr_map(plan: Mapping[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {
        str(n["node_id"]): n
        for n in (plan.get("xintegr") or [])
        if isinstance(n, dict) and n.get("node_id")
    }


def _clean(value: Any, limit: int = 120) -> str:
    text = " ".join(str(value or "").split())
    return text[:limit]


def _unique(items: Iterable[Any]) -> List[Any]:
    out: List[Any] = []
    for item in items:
        if item not in out:
            out.append(item)
    return out


def _task_deps(task: Mapping[str, Any], baseline_graph: Optional[Mapping[str, Any]], tid: str) -> List[str]:
    """任务依赖 = 计划声明的 depends_on ∪ 基线 TaskRecord.depends_on（编译后者才完整）。"""
    raw = [str(d) for d in (task.get("depends_on") or []) if str(d)]
    base = None
    if isinstance(baseline_graph, Mapping):
        base = baseline_graph.get(tid)
    if base is not None:
        bd = getattr(base, "depends_on", None)
        if bd is None and isinstance(base, Mapping):
            bd = base.get("depends_on")
        raw.extend(str(d) for d in (bd or []) if str(d))
    return [d for d in _unique(raw) if d != tid]


def _dep_map(plan: Mapping[str, Any], baseline_graph: Optional[Mapping[str, Any]]) -> Dict[str, List[str]]:
    tasks = _tasks(plan)
    return {tid: _task_deps(t, baseline_graph, tid) for tid, t in tasks.items()}


def _closure(seed: Iterable[str], deps: Mapping[str, Sequence[str]], known: Iterable[str]) -> Tuple[List[str], List[str]]:
    """返回 (在 known 内的依赖闭包, 闭包之外的外部前置)。"""
    known_set = set(str(k) for k in known)
    result: List[str] = []
    external: List[str] = []
    stack = [str(s) for s in seed]
    seen: set = set()
    while stack:
        tid = stack.pop()
        if tid in seen:
            continue
        seen.add(tid)
        if tid in known_set:
            result.append(tid)
        elif tid not in external:
            external.append(tid)
        for dep in deps.get(tid, ()):  # 外部前置不再向下展开（基线里可能还有更早依赖，但不在架构计划内）
            if dep not in seen:
                stack.append(str(dep))
    return sorted(result), sorted(external)


def _closure_modules(
    seed_modules: Iterable[str],
    deps: Mapping[str, Sequence[str]],
    task_module: Mapping[str, str],
    mod_tasks: Mapping[str, Sequence[str]],
    known: Iterable[str],
    mod_order: Sequence[str],
) -> Tuple[List[str], List[str], List[str]]:
    """把种子模块扩成"任务依赖闭合"的模块集合（模块内全部任务 + 其依赖所在模块）。"""
    order = list(mod_order)
    mods = [m for m in order if m in set(seed_modules)]
    known_set = set(str(k) for k in known)
    while True:
        all_tasks = [t for m in mods for t in mod_tasks.get(m, ())]
        closure, external = _closure(all_tasks, deps, known_set)
        extra = [
            m
            for m in order
            if m not in mods and any(task_module.get(t) == m for t in closure)
        ]
        if not extra:
            return mods, closure, external
        mods = [m for m in order if m in set(mods) | set(extra)]


def _task_hours(tid: str, tasks: Mapping[str, Mapping[str, Any]], baseline_graph: Optional[Mapping[str, Any]]) -> float:
    base = baseline_graph.get(tid) if isinstance(baseline_graph, Mapping) else None
    value: Any = None
    if base is not None:
        value = getattr(base, "estimate_hours", None)
        if value is None and isinstance(base, Mapping):
            value = base.get("estimate_hours")
    if value is None:
        value = (tasks.get(tid) or {}).get("estimate_hours")
    try:
        hours = float(value or 0.0)
    except (TypeError, ValueError):
        hours = 0.0
    return hours if math.isfinite(hours) and hours > 0 else 0.0


def _default_max_hours(hours: float, task_count: int) -> float:
    """默认预算：切片任务预估工时合计的 125%（向上取整到 0.01h）；无估时按 8h/任务。"""
    if hours > 0:
        return math.ceil(hours * 1.25 * 100.0) / 100.0
    return round(max(8.0, 8.0 * max(task_count, 1)), 2)


def _auto_deliverable(
    mid: str,
    task_ids: Sequence[str],
    titles: Mapping[str, str],
    xintegr_ids: Sequence[str],
    xintegr: Mapping[str, Mapping[str, Any]],
) -> Dict[str, Any]:
    xids = [
        xid
        for xid in xintegr_ids
        if xid in xintegr and mid in [str(m) for m in (xintegr[xid].get("module_ids") or [])]
    ]
    acceptance = [f"{mid} 的任务 {', '.join(task_ids)} 全部验收通过（SUCCEEDED，或带豁免的 SKIPPED）"]
    if xids:
        acceptance.append(f"跨模块联调检查点 {', '.join(xids)} 通过（XINTEG SUCCEEDED）")
    return {
        "id": f"D-{mid}",
        "title": f"{titles.get(mid, mid)}｜切片交付",
        "module_id": mid,
        "task_ids": list(task_ids),
        "xintegr_ids": xids,
        "acceptance": acceptance,
    }


def _build_steps(
    path_task_ids: Sequence[str],
    task_ids: Sequence[str],
    path_modules: Sequence[str],
    tasks: Mapping[str, Mapping[str, Any]],
    task_module: Mapping[str, str],
) -> List[Dict[str, Any]]:
    steps: List[Dict[str, Any]] = []
    mod_pos = {m: i for i, m in enumerate(path_modules)}
    for tid in path_task_ids:
        mid = task_module.get(tid, "")
        pos = mod_pos.get(mid, 0)
        if len(path_modules) <= 1:
            role = "path"
        elif pos == 0:
            role = "upstream"
        elif pos == len(path_modules) - 1:
            role = "downstream"
        else:
            role = "participant"
        steps.append(
            {
                "step": len(steps) + 1,
                "phase": "interaction",
                "module_id": mid,
                "task_id": tid,
                "title": _clean((tasks.get(tid) or {}).get("title") or tid, 60),
                "role": role,
            }
        )
    remaining = [t for t in task_ids if t not in set(path_task_ids)]
    remaining.sort(
        key=lambda t: (
            path_modules.index(task_module.get(t, "")) if task_module.get(t, "") in path_modules else len(path_modules),
            t,
        )
    )
    for tid in remaining:
        mid = task_module.get(tid, "")
        steps.append(
            {
                "step": len(steps) + 1,
                "phase": "prerequisite",
                "module_id": mid,
                "task_id": tid,
                "title": _clean((tasks.get(tid) or {}).get("title") or tid, 60),
                "role": "prerequisite",
            }
        )
    return steps


# ---------------------------------------------------------------------------
# 确定性默认切片：从跨模块 XINTEG 交互路径推出最小依赖闭包
# ---------------------------------------------------------------------------
def build_default_pilot_profile(
    plan: Mapping[str, Any],
    baseline_graph: Optional[Mapping[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """为确定性基线（或 LLM 未声明 profile 时）生成最小可玩切片。

    选取策略（确定性、可复现）：

    1. 在所有 XINTEG 联调检查点中，优先选择"依赖闭包涉及模块数最少、任务数最少"的
       跨模块节点（平手取 plan 中靠前者）作为交互路径；
    2. 切片模块 = 路径涉及模块及其**完整任务的依赖闭包**；切片任务 = 这些模块的
       全部任务（依赖闭包由 ``_closure_modules`` 保证闭合，外部前置单列）；
    3. 若计划没有任何跨模块 XINTEG，则退回单模块兜底：取首个有任务的模块及其闭包；
    4. 交付清单按模块生成，预算 = 切片任务数 / 模块数 / 125% 预估工时 / 1 次失败重试，
       退出标准 = 切片组全部激活 + 切片任务全部通过 + 路径 XINTEG 通过 + 交付清单完成。

    计划没有可用模块时返回 ``None``（由调用方视为"无切片"）。
    """
    mod_order = _module_ids(plan)
    titles = _module_titles(plan)
    tasks = _tasks(plan)
    task_module = _task_module(tasks)
    mod_tasks = _module_tasks(plan)
    xintegr = _xintegr_map(plan)
    deps = _dep_map(plan, baseline_graph)
    known = set(tasks)
    if not mod_order or not tasks:
        return None

    chosen: Optional[Dict[str, Any]] = None
    candidates: List[Tuple[int, int, int, Dict[str, Any], List[str], List[str], List[str]]] = []
    for idx, (nid, node) in enumerate(xintegr.items()):
        triggers = [str(t) for t in (node.get("trigger_task_ids") or []) if str(t) in tasks]
        if not triggers:
            continue
        node_mods = [str(m) for m in (node.get("module_ids") or []) if str(m) in mod_tasks]
        trigger_mods = [m for m in mod_order if m in set(node_mods) | {task_module.get(t, "") for t in triggers}]
        if len(trigger_mods) < 2:
            continue
        slice_mods, closure, external = _closure_modules(
            trigger_mods, deps, task_module, mod_tasks, known, mod_order
        )
        if len(slice_mods) < 2:
            continue
        path_mods = [m for m in node_mods if m in slice_mods]
        for m in trigger_mods:
            if m not in path_mods:
                path_mods.append(m)
        if not path_mods:
            path_mods = list(slice_mods)
        candidates.append((len(slice_mods), len(closure), idx, node, path_mods, slice_mods, triggers))
    if candidates:
        candidates.sort(key=lambda c: (c[0], c[1], c[2]))
        size, _, _, node, path_mods, slice_mods, triggers = candidates[0]
        chosen = {
            "strategy": "xintegr_path_closure",
            "xintegr": str(node["node_id"]),
            "path_modules": path_mods,
            "slice_modules": slice_mods,
            "path_seed_tasks": triggers,
        }

    if chosen is None:
        # 单模块兜底：首个有任务的模块及其任务依赖闭包。
        pool = [m for m in mod_order if mod_tasks.get(m)]
        if not pool:
            return None
        mid = pool[0]
        slice_mods, closure, external = _closure_modules([mid], deps, task_module, mod_tasks, known, mod_order)
        chosen = {
            "strategy": "dependency_closure_fallback",
            "xintegr": None,
            "path_modules": [m for m in [mid] if m in slice_mods] or list(slice_mods),
            "slice_modules": slice_mods,
            "path_seed_tasks": list(mod_tasks[mid]),
        }

    slice_modules: List[str] = list(chosen["slice_modules"])
    path_modules: List[str] = [m for m in chosen["path_modules"] if m in slice_modules]
    pilot_tasks: List[str] = [t for m in slice_modules for t in mod_tasks.get(m, [])]
    closure_all, external = _closure(pilot_tasks, deps, known)
    # 防御：切片模块集合必须对完整任务的闭包稳定（_closure_modules 已保证；这里再兜底一次）
    extra = [m for m in mod_order if m not in slice_modules and any(task_module.get(t) == m for t in closure_all)]
    if extra:
        slice_modules = [m for m in mod_order if m in set(slice_modules) | set(extra)]
        pilot_tasks = [t for m in slice_modules for t in mod_tasks.get(m, [])]
        closure_all, external = _closure(pilot_tasks, deps, known)

    xintegr_id: Optional[str] = chosen.get("xintegr")
    pilot_xintegr_ids: List[str] = [xintegr_id] if xintegr_id and xintegr_id in xintegr else []
    seed = [t for t in chosen["path_seed_tasks"] if t in closure_all]
    trigger_set = set(seed)
    if xintegr_id and xintegr_id in xintegr:
        path_task_ids = [t for t in path_modules for t in mod_tasks.get(t, []) if t in trigger_set]
        for t in seed:
            if t not in path_task_ids:
                path_task_ids.append(t)
    else:
        path_task_ids = list(seed)

    deliverables = [
        _auto_deliverable(mid, mod_tasks.get(mid, []), titles, pilot_xintegr_ids, xintegr)
        for mid in slice_modules
        if mod_tasks.get(mid)
    ]
    base_hours = sum(_task_hours(t, tasks, baseline_graph) for t in pilot_tasks)
    budget = {
        "max_tasks": len(pilot_tasks),
        "max_groups": len(slice_modules),
        "max_hours": _default_max_hours(base_hours, len(pilot_tasks)),
        "max_failed_attempts": 1,
    }
    checks: List[Dict[str, Any]] = []
    if external:
        checks.append(
            {
                "id": "EC-SLICE-PREREQ",
                "kind": "tasks_succeeded",
                "targets": list(external),
                "description": "切片依赖的外部前置任务已完成（不在切片范围内，但阻断切片验收放行）",
            }
        )
    exit_criteria = {
        "require_groups_active": True,
        "require_tasks_succeeded": True,
        "require_xintegr_succeeded": bool(pilot_xintegr_ids),
        "require_deliverables_complete": True,
        "checks": checks,
    }
    path_titles = " → ".join(titles.get(m, m) for m in path_modules)
    expansion_titles = [titles.get(m, m) for m in mod_order if m not in slice_modules]
    if pilot_xintegr_ids:
        path_desc = (
            f"跨模块联调路径：{path_titles}（XINTEG {', '.join(pilot_xintegr_ids)}）；"
            f"切片先完成其依赖闭包（{len(pilot_tasks)} 个任务 / {len(slice_modules)} 个模块），"
            "验收通过后再扩面。"
        )
    else:
        path_desc = (
            f"单模块兜底切片：{path_titles}（计划无跨模块 XINTEG）；"
            f"先完成其依赖闭包（{len(pilot_tasks)} 个任务 / {len(slice_modules)} 个模块），验收通过后再扩面。"
        )
    interaction_path = {
        "path_id": f"PATH-{'-'.join(path_modules)}",
        "xintegr_ids": list(pilot_xintegr_ids),
        "modules": list(path_modules),
        "task_ids": list(path_task_ids),
        "steps": _build_steps(path_task_ids, pilot_tasks, path_modules, tasks, task_module),
        "description": path_desc,
    }
    goal_tail = f"其余 {len(expansion_titles)} 个模块（{'、'.join(expansion_titles)}）" if expansion_titles else "后续增量"
    return {
        "schema_version": PILOT_SCHEMA_VERSION,
        "enabled": True,
        "pilot_id": f"PILOT-{'-'.join(slice_modules)}",
        "title": _clean(f"最小可玩切片：{' × '.join(titles.get(m, m) for m in path_modules)}", 120),
        "goal": (
            f"先打通 {path_titles} 的跨模块交互路径并完成切片交付验收，"
            f"通过后再按依赖扩面到{goal_tail}。"
        ),
        "modules": list(slice_modules),
        "task_ids": list(pilot_tasks),
        "external_task_ids": list(external),
        "interaction_path": interaction_path,
        "deliverables": deliverables,
        "budget": budget,
        "exit_criteria": exit_criteria,
        "policy": dict(DEFAULT_POLICY),
        "derived_from": {
            "strategy": chosen["strategy"],
            "xintegr": xintegr_id,
            "module_count": len(slice_modules),
            "task_count": len(pilot_tasks),
        },
    }


# ---------------------------------------------------------------------------
# LLM 声明 profile 的校验与规范化
# ---------------------------------------------------------------------------
def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _str_list(value: Any) -> Optional[List[str]]:
    if not isinstance(value, list) or not value:
        return None
    out: List[str] = []
    for item in value:
        if not isinstance(item, (str, int)) or isinstance(item, bool):
            return None
        text = str(item).strip()
        if not text:
            return None
        if text not in out:
            out.append(text)
    return out


def validate_pilot_profile(
    raw: Any,
    plan: Mapping[str, Any],
    baseline_graph: Optional[Mapping[str, Any]] = None,
) -> Tuple[Optional[Dict[str, Any]], List[str], List[str]]:
    """校验 LLM 声明的 ``pilot_profile``，返回 ``(normalized_or_None, errors, warnings)``。

    语义：
    * ``raw is None`` → 自动推导默认切片（warning ``W_PILOT_PROFILE_DERIVED``），不算错误；
    * 结构/引用/闭包/预算/退出标准任一违反 → errors，调用方按既有 E- 错误策略修复或回退基线；
    * 退出标准不可弱化：``require_groups_active`` / ``require_tasks_succeeded`` /
      ``require_deliverables_complete``（以及存在 XINTEG 时的 ``require_xintegr_succeeded``）
      必须为 true；闸门 ``enforcement`` 必须为 ``"gate"``、``release`` 必须为
      ``"after_pilot_passed"``，LLM 不能自行关闭闸门。
    """
    errors: List[str] = []
    warnings: List[str] = []
    fallback = build_default_pilot_profile(plan, baseline_graph)
    if raw is None:
        if fallback is None:
            errors.append("E_PILOT_EMPTY: 架构计划没有可用模块/任务，无法生成切片 profile")
            return None, errors, warnings
        warnings.append(
            "W_PILOT_PROFILE_DERIVED: LLM 未声明 pilot_profile，已按 XINTEG 交互路径自动推导确定性最小切片"
        )
        return fallback, errors, warnings
    if not isinstance(raw, dict):
        errors.append("E_PILOT_TYPE: pilot_profile 必须是对象")
        return None, errors, warnings
    if fallback is None:
        errors.append("E_PILOT_EMPTY: 架构计划没有可用模块/任务，无法校验切片 profile")
        return None, errors, warnings

    if raw.get("schema_version") not in (None, PILOT_SCHEMA_VERSION):
        errors.append(f"E_PILOT_SCHEMA: pilot_profile.schema_version 必须为 {PILOT_SCHEMA_VERSION}")
    if raw.get("enabled") is False:
        errors.append(
            "E_PILOT_DISABLED: pilot_profile.enabled 不允许为 false（关闭扩面闸门只能由配置 dag_architect.pilot_gate=off 控制）"
        )

    mod_order = _module_ids(plan)
    titles = _module_titles(plan)
    tasks = _tasks(plan)
    task_module = _task_module(tasks)
    mod_tasks = _module_tasks(plan)
    xintegr = _xintegr_map(plan)
    deps = _dep_map(plan, baseline_graph)
    known = set(tasks)
    task_order = {tid: i for i, tid in enumerate(tasks)}

    # ---- 1. 切片模块 ----
    raw_mods = raw.get("modules", raw.get("pilot_modules"))
    modules: List[str] = []
    if raw_mods is None:
        modules = list(fallback["modules"])
        warnings.append("W_PILOT_MODULES_DERIVED: LLM 未声明 pilot_profile.modules，已沿用默认切片模块")
    elif not isinstance(raw_mods, list) or not raw_mods:
        errors.append("E_PILOT_MODULES: pilot_profile.modules 必须是非空模块 ID 数组")
    else:
        for item in raw_mods:
            if not isinstance(item, (str, int)) or isinstance(item, bool):
                errors.append(f"E_PILOT_MODULES: pilot_profile.modules 含非法元素 {item!r}")
                continue
            mid = str(item).strip()
            if mid not in mod_tasks:
                errors.append(f"E_PILOT_MODULE_UNKNOWN: pilot_profile.modules 含未知模块 {mid!r}")
            elif mid in modules:
                warnings.append(f"W_PILOT_MODULE_DUP: pilot_profile.modules 重复模块 {mid} 已去重")
            else:
                modules.append(mid)
        modules = [m for m in mod_order if m in set(modules)]
    if not modules:
        if not errors:
            errors.append("E_PILOT_MODULES: pilot_profile.modules 为空")
        return None, errors, warnings

    # ---- 2. 切片任务（必须是切片模块全部任务的依赖闭包） ----
    raw_tasks = raw.get("task_ids", raw.get("pilot_task_ids"))
    task_ids: List[str] = []
    if raw_tasks is None:
        orig_mods = list(modules)
        closed_mods, _closure_set, _ext_set = _closure_modules(
            modules, deps, task_module, mod_tasks, known, mod_order
        )
        extra_mods = [m for m in closed_mods if m not in orig_mods]
        if extra_mods:
            modules = list(closed_mods)
            warnings.append(f"W_PILOT_MODULES_AUGMENTED: 补全依赖闭包追加切片模块 {extra_mods}")
        task_ids = [t for t in tasks if t in _closure_set]
        warnings.append("W_PILOT_TASKS_DERIVED: LLM 未声明 pilot_profile.task_ids，已按切片模块依赖闭包推导")
    else:
        parsed = _str_list(raw_tasks)
        if parsed is None:
            errors.append("E_PILOT_TASKS: pilot_profile.task_ids 必须是非空任务 ID 数组")
        else:
            for tid in parsed:
                if tid not in tasks:
                    errors.append(f"E_PILOT_TASK_UNKNOWN: pilot_profile.task_ids 含未知任务 {tid!r}")
                elif task_module.get(tid, "") not in modules:
                    errors.append(
                        f"E_PILOT_TASK_SCOPE: pilot_profile.task_ids 含切片模块之外的任务 {tid}（属模块 {task_module.get(tid)!r}）"
                    )
                else:
                    task_ids.append(tid)
            task_ids = [t for t in tasks if t in set(task_ids)]

    if not task_ids:
        if not errors:
            errors.append("E_PILOT_TASKS: 切片任务集合为空")
        return None, errors, warnings

    task_set = set(task_ids)
    closure, external = _closure(task_ids, deps, known)
    missing_closure = [t for t in tasks if t in set(closure) - task_set]
    if missing_closure:
        errors.append(
            f"E_PILOT_CLOSURE: pilot_profile.task_ids 不是依赖闭包，缺少前置任务 {missing_closure}"
        )
    uncovered_mods = sorted(
        {
            task_module.get(t, "")
            for t in closure
            if task_module.get(t, "") and task_module.get(t, "") not in modules
        }
    )
    if uncovered_mods:
        errors.append(
            f"E_PILOT_MODULE_COVERAGE: 切片任务依赖闭包涉及模块 {uncovered_mods}，但 pilot_profile.modules 未包含"
        )
    module_task_all = [t for m in modules for t in mod_tasks.get(m, [])]
    missing_module_tasks = [t for t in module_task_all if t not in task_set]
    if missing_module_tasks:
        errors.append(
            f"E_PILOT_TASK_COVERAGE: pilot_profile.task_ids 未覆盖切片模块的全部任务 {missing_module_tasks}"
        )

    # ---- 3. 交互路径 ----
    raw_ip = raw.get("interaction_path")
    if raw_ip is None:
        raw_ip = {}
        warnings.append("W_PILOT_INTERACTION_PATH_DERIVED: LLM 未声明 interaction_path，已按 XINTEG 触发任务推导")
    elif not isinstance(raw_ip, dict):
        errors.append("E_PILOT_INTERACTION_PATH: pilot_profile.interaction_path 必须是对象")
        raw_ip = {}
    raw_x = raw_ip.get("xintegr_ids", raw.get("xintegr_ids"))
    xintegr_ids: List[str] = []
    if raw_x is None:
        cands: List[str] = []
        for nid, node in xintegr.items():
            nmods = [str(m) for m in (node.get("module_ids") or [])]
            trig = [str(t) for t in (node.get("trigger_task_ids") or [])]
            if (
                nmods
                and set(nmods) <= set(modules)
                and trig
                and set(trig) <= set(closure)
            ):
                cands.append(nid)
        xintegr_ids = cands[:1]
        if xintegr_ids:
            warnings.append(f"W_PILOT_XINTEG_DERIVED: 已按切片范围推导交互路径 XINTEG {xintegr_ids}")
    elif not isinstance(raw_x, list):
        errors.append("E_PILOT_XINTEG: interaction_path.xintegr_ids 必须是数组")
    else:
        for item in raw_x:
            if not isinstance(item, (str, int)) or isinstance(item, bool):
                errors.append(f"E_PILOT_XINTEG: interaction_path.xintegr_ids 含非法元素 {item!r}")
                continue
            xid = str(item).strip()
            if xid not in xintegr:
                errors.append(f"E_PILOT_XINTEG_UNKNOWN: interaction_path.xintegr_ids 含未知检查点 {xid!r}")
                continue
            node = xintegr[xid]
            nmods = [str(m) for m in (node.get("module_ids") or [])]
            bad_mods = [m for m in nmods if m not in modules]
            if bad_mods:
                errors.append(
                    f"E_PILOT_XINTEG_SCOPE: 交互路径 XINTEG {xid} 涉及非切片模块 {bad_mods}，请把对应模块/任务纳入切片或更换路径"
                )
                continue
            trig = [str(t) for t in (node.get("trigger_task_ids") or [])]
            missing_trig = [t for t in trig if t not in closure]
            if missing_trig:
                errors.append(
                    f"E_PILOT_XINTEG_TRIGGER: 交互路径 XINTEG {xid} 的触发任务 {missing_trig} 不在切片闭包 task_ids 中"
                )
                continue
            if xid not in xintegr_ids:
                xintegr_ids.append(xid)

    raw_path_mods = raw_ip.get("modules")
    raw_path_tasks = raw_ip.get("task_ids")
    path_modules: List[str] = []
    path_mods_explicit = raw_path_mods is not None
    if raw_path_mods is not None:
        parsed_mods = _str_list(raw_path_mods)
        if parsed_mods is None:
            errors.append("E_PILOT_PATH_MODULES: interaction_path.modules 必须是非空模块 ID 数组")
            parsed_mods = []
        for mid in parsed_mods:
            if mid not in modules:
                errors.append(
                    f"E_PILOT_PATH_MODULE: interaction_path.modules 含非切片模块 {mid!r}（须包含在 pilot_profile.modules 中）"
                )
            elif mid not in path_modules:
                path_modules.append(mid)
        path_modules = [m for m in modules if m in set(path_modules)]
    else:
        for xid in xintegr_ids:
            for m in [str(x) for x in (xintegr[xid].get("module_ids") or [])]:
                if m in modules and m not in path_modules:
                    path_modules.append(m)
        if not path_modules:
            base = [m for m in (fallback.get("modules") or []) if m in modules]
            path_modules = base or modules[:1]
        warnings.append("W_PILOT_PATH_MODULES_DERIVED: LLM 未声明 interaction_path.modules，已推导")
    if not path_modules:
        if not errors:
            errors.append("E_PILOT_PATH_MODULES: interaction_path.modules 为空")
        return None, errors, warnings
    # 路径必须覆盖路径 XINTEG 的全部模块
    for xid in xintegr_ids:
        for m in [str(x) for x in (xintegr[xid].get("module_ids") or [])]:
            if m in modules and m not in path_modules:
                errors.append(
                    f"E_PILOT_PATH_XINTEG: interaction_path.modules 未覆盖 XINTEG {xid} 的模块 {m}"
                )

    trigger_tasks: List[str] = []
    for xid in xintegr_ids:
        for t in xintegr[xid].get("trigger_task_ids") or []:
            ts = str(t)
            if ts in closure and ts not in trigger_tasks:
                trigger_tasks.append(ts)

    path_task_ids: List[str] = []
    if raw_path_tasks is not None:
        parsed_tasks = _str_list(raw_path_tasks)
        if parsed_tasks is None:
            errors.append("E_PILOT_PATH_TASKS: interaction_path.task_ids 必须是非空任务 ID 数组")
        else:
            for ts in parsed_tasks:
                if ts not in closure:
                    errors.append(
                        f"E_PILOT_PATH_TASK: interaction_path.task_ids 含切片闭包之外的任务 {ts!r}"
                    )
                elif task_module.get(ts, "") not in path_modules:
                    errors.append(
                        f"E_PILOT_PATH_TASK_MODULE: 路径任务 {ts} 不属于交互路径模块 {path_modules}"
                    )
                elif ts not in path_task_ids:
                    path_task_ids.append(ts)
            missing_path_trig = [t for t in trigger_tasks if t not in path_task_ids]
            if missing_path_trig:
                errors.append(
                    f"E_PILOT_PATH_TRIGGER: interaction_path.task_ids 未包含 XINTEG 触发任务 {missing_path_trig}"
                )
    else:
        derived = [t for t in trigger_tasks if task_module.get(t) in path_modules]
        if not derived:
            derived = [t for t in task_ids if task_module.get(t) in path_modules]
        path_task_ids = derived
        warnings.append("W_PILOT_PATH_TASKS_DERIVED: LLM 未声明 interaction_path.task_ids，已按路径模块/触发任务推导")
    if not path_task_ids:
        if not errors:
            errors.append("E_PILOT_PATH_TASKS: 交互路径任务集合为空")
        return None, errors, warnings

    raw_steps = raw_ip.get("steps")
    steps: List[Dict[str, Any]] = []
    if raw_steps is None:
        steps = _build_steps(path_task_ids, task_ids, path_modules, tasks, task_module)
        warnings.append("W_PILOT_PATH_STEPS_DERIVED: LLM 未声明 interaction_path.steps，已按任务/模块推导")
    elif not isinstance(raw_steps, list) or not raw_steps:
        errors.append("E_PILOT_PATH_STEPS: interaction_path.steps 必须是非空数组")
    else:
        for i, step in enumerate(raw_steps):
            if not isinstance(step, dict):
                errors.append(f"E_PILOT_PATH_STEPS: interaction_path.steps[{i}] 必须是对象")
                continue
            ts = str(step.get("task_id") or "").strip()
            if ts not in closure:
                errors.append(
                    f"E_PILOT_PATH_STEPS: interaction_path.steps[{i}].task_id {ts!r} 不在切片闭包 task_ids 中"
                )
                continue
            mid = task_module.get(ts, "")
            phase = str(step.get("phase") or ("interaction" if ts in set(path_task_ids) else "prerequisite"))
            role = str(step.get("role") or ("prerequisite" if phase == "prerequisite" else "path"))
            steps.append(
                {
                    "step": len(steps) + 1,
                    "phase": phase,
                    "module_id": mid,
                    "task_id": ts,
                    "title": _clean(step.get("title") or (tasks.get(ts) or {}).get("title") or ts, 60),
                    "role": role,
                }
            )

    interaction_path = {
        "path_id": _clean(raw_ip.get("path_id") or f"PATH-{'-'.join(path_modules)}", 80),
        "xintegr_ids": list(xintegr_ids),
        "modules": list(path_modules),
        "task_ids": list(path_task_ids),
        "steps": steps,
        "description": _clean(
            raw_ip.get("description")
            or f"交互路径：{' → '.join(titles.get(m, m) for m in path_modules)}；"
            f"XINTEG {', '.join(xintegr_ids) or '（无，单模块兜底）'}；"
            f"先完成切片闭包 {len(task_ids)} 个任务，通过后再扩面。",
            240,
        ),
    }

    # ---- 4. 交付清单 ----
    deliverables: List[Dict[str, Any]] = []
    raw_deliv = raw.get("deliverables")
    if raw_deliv is None:
        deliverables = [
            _auto_deliverable(mid, mod_tasks.get(mid, []), titles, xintegr_ids, xintegr)
            for mid in modules
            if mod_tasks.get(mid)
        ]
        warnings.append("W_PILOT_DELIVERABLES_DERIVED: LLM 未声明 deliverables，已按切片模块自动生成交付清单")
    elif not isinstance(raw_deliv, list) or not raw_deliv:
        errors.append("E_PILOT_DELIVERABLES: pilot_profile.deliverables 必须是非空数组")
    else:
        seen_ids: set = set()
        for i, item in enumerate(raw_deliv):
            if not isinstance(item, dict):
                errors.append(f"E_PILOT_DELIVERABLES: deliverables[{i}] 必须是对象")
                continue
            mid = str(item.get("module_id") or "").strip()
            if not mid:
                owners = {task_module.get(t) for t in (_str_list(item.get("task_ids")) or [])}
                if len(owners) != 1 or not owners.issubset(modules):
                    warnings.append(f"W_PILOT_DELIVERABLES_DERIVED: deliverables[{i}] 无法定位模块，按切片补齐")
                    continue
                mid = owners.pop()
            if mid not in modules:
                errors.append(
                    f"E_PILOT_DELIVERABLE_MODULE: deliverables[{i}].module_id {mid!r} 不是切片模块 {modules} 之一"
                    '，示例 {"module_id":"M01","task_ids":["SYS-001"]}'
                )
                continue
            did = item.get("id")
            if did is None:
                did = f"D-{mid}"
                if did in seen_ids:
                    did = f"D-{mid}-{i + 1}"
            did = str(did).strip()
            if not did:
                errors.append(f"E_PILOT_DELIVERABLE_ID: deliverables[{i}].id 不能为空")
                continue
            if did in seen_ids:
                errors.append(f"E_PILOT_DELIVERABLE_DUP: deliverables 含重复交付项 ID {did!r}")
                continue
            seen_ids.add(did)
            tids = item.get("task_ids")
            if tids is None:
                tids = list(mod_tasks.get(mid, []))
            parsed_tids = _str_list(tids)
            if parsed_tids is None:
                errors.append(f"E_PILOT_DELIVERABLE_TASKS: 交付项 {did} 的 task_ids 必须是非空数组")
                continue
            ok = True
            norm_tids: List[str] = []
            for ts in parsed_tids:
                if ts not in tasks:
                    errors.append(f"E_PILOT_DELIVERABLE_TASK_UNKNOWN: 交付项 {did} 引用未知任务 {ts!r}")
                    ok = False
                elif task_module.get(ts) != mid:
                    errors.append(
                        f"E_PILOT_DELIVERABLE_TASK: 交付项 {did} 的任务 {ts} 不属于模块 {mid}（属 {task_module.get(ts)!r}）"
                    )
                    ok = False
                else:
                    norm_tids.append(ts)
            if not ok:
                continue
            raw_dx = item.get("xintegr_ids")
            dx: List[str] = []
            if raw_dx is not None:
                parsed_dx = (
                    []
                    if (isinstance(raw_dx, list) and not raw_dx)
                    else (_str_list(raw_dx) if isinstance(raw_dx, list) else None)
                )
                if parsed_dx is None:
                    errors.append(f"E_PILOT_DELIVERABLE_XINTEG: 交付项 {did} 的 xintegr_ids 必须是数组")
                    parsed_dx = []
                for xid in parsed_dx:
                    if xid not in xintegr:
                        errors.append(f"E_PILOT_DELIVERABLE_XINTEG_UNKNOWN: 交付项 {did} 引用未知 XINTEG {xid!r}")
                    elif not set(str(m) for m in (xintegr[xid].get("module_ids") or [])) <= set(modules):
                        errors.append(
                            f"E_PILOT_DELIVERABLE_XINTEG_SCOPE: 交付项 {did} 的 XINTEG {xid} 涉及非切片模块"
                        )
                    elif not set(str(t) for t in (xintegr[xid].get("trigger_task_ids") or [])) <= set(closure):
                        errors.append(
                            f"E_PILOT_DELIVERABLE_XINTEG_TRIGGER: 交付项 {did} 的 XINTEG {xid} 触发任务不在切片闭包内"
                        )
                    elif xid not in dx:
                        dx.append(xid)
            else:
                dx = [
                    xid
                    for xid in xintegr_ids
                    if xid in xintegr and mid in [str(m) for m in (xintegr[xid].get("module_ids") or [])]
                ]
            acceptance_raw = item.get("acceptance")
            acceptance: List[str] = []
            if isinstance(acceptance_raw, list):
                acceptance = [_clean(a, 200) for a in acceptance_raw if str(a).strip()]
            elif acceptance_raw is not None:
                errors.append(f"E_PILOT_DELIVERABLE_ACCEPTANCE: 交付项 {did} 的 acceptance 必须是字符串数组")
            if not acceptance:
                acceptance = _auto_deliverable(mid, norm_tids, titles, xintegr_ids, xintegr)["acceptance"]
            deliverables.append(
                {
                    "id": did,
                    "title": _clean(item.get("title") or f"{titles.get(mid, mid)}｜切片交付", 100),
                    "module_id": mid,
                    "task_ids": norm_tids,
                    "xintegr_ids": dx,
                    "acceptance": acceptance,
                }
            )
        if not deliverables and not errors:
            deliverables = [
                _auto_deliverable(mid, mod_tasks[mid], titles, xintegr_ids, xintegr)
                for mid in modules if mod_tasks.get(mid)
            ]
        deliverables.sort(key=lambda d: modules.index(d["module_id"]))
    # 交付清单必须覆盖切片模块的全部任务；缺项自动归入对应模块交付项（warning），不静默遗漏
    if deliverables:
        covered = {t for d in deliverables for t in d["task_ids"]}
        missing_cov = [t for t in module_task_all if t not in covered]
        if missing_cov:
            for mid in modules:
                miss = [t for t in mod_tasks.get(mid, []) if t in set(missing_cov)]
                if not miss:
                    continue
                target = next((d for d in deliverables if d["module_id"] == mid), None)
                if target is not None:
                    target["task_ids"] = [t for t in mod_tasks.get(mid, []) if t in set(target["task_ids"]) | set(miss)]
                else:
                    deliverables.append(
                        _auto_deliverable(mid, mod_tasks.get(mid, []), titles, xintegr_ids, xintegr)
                    )
            deliverables.sort(key=lambda d: modules.index(d["module_id"]))
            warnings.append(
                f"W_PILOT_DELIVERABLES_AUGMENTED: 交付清单未覆盖切片任务 {sorted(missing_cov)}，已归入对应模块交付项"
            )
    deliverable_ids = [d["id"] for d in deliverables]
    if not deliverables and not errors:
        errors.append("E_PILOT_DELIVERABLES: 切片交付清单为空")

    # ---- 5. 预算 ----
    base_hours = round(sum(_task_hours(t, tasks, baseline_graph) for t in task_ids), 2)
    default_budget = {
        "max_tasks": len(task_ids),
        "max_groups": len(modules),
        "max_hours": _default_max_hours(base_hours, len(task_ids)),
        "max_failed_attempts": 1,
    }
    raw_b = raw.get("budget")
    budget: Dict[str, Any] = dict(default_budget)
    if raw_b is None:
        warnings.append("W_PILOT_BUDGET_DERIVED: LLM 未声明 budget，已使用默认预算（任务数/模块数/125% 预估工时/1 次失败重试）")
    elif not isinstance(raw_b, dict):
        errors.append("E_PILOT_BUDGET: pilot_profile.budget 必须是对象")
    else:
        for key in ("max_tasks", "max_groups", "max_hours", "max_failed_attempts"):
            if key not in raw_b:
                warnings.append(f"W_PILOT_BUDGET_FIELD: budget.{key} 缺失，使用默认值 {default_budget[key]}")
            else:
                budget[key] = raw_b[key]
        mt = budget.get("max_tasks")
        if not isinstance(mt, int) or isinstance(mt, bool) or mt < 1:
            errors.append("E_PILOT_BUDGET_TASKS: budget.max_tasks 必须是正整数")
        elif mt < len(task_ids):
            errors.append(
                f"E_PILOT_BUDGET_TASKS: budget.max_tasks={mt} 小于切片任务数 {len(task_ids)}（切片任务 {task_ids}）"
            )
        mg = budget.get("max_groups")
        if not isinstance(mg, int) or isinstance(mg, bool) or mg < 1:
            errors.append("E_PILOT_BUDGET_GROUPS: budget.max_groups 必须是正整数")
        elif mg < len(modules):
            errors.append(
                f"E_PILOT_BUDGET_GROUPS: budget.max_groups={mg} 小于切片模块数 {len(modules)}（切片模块 {modules}）"
            )
        mh = budget.get("max_hours")
        if not _is_number(mh) or float(mh) <= 0:
            errors.append("E_PILOT_BUDGET_HOURS: budget.max_hours 必须是正数")
        elif float(mh) + 1e-9 < base_hours:
            errors.append(
                f"E_PILOT_BUDGET_HOURS: budget.max_hours={mh} 低于切片任务预估工时合计 {base_hours}h"
            )
        else:
            budget["max_hours"] = float(mh)
        mf = budget.get("max_failed_attempts")
        if not isinstance(mf, int) or isinstance(mf, bool) or mf < 0:
            errors.append("E_PILOT_BUDGET_FAILED_ATTEMPTS: budget.max_failed_attempts 必须是非负整数")

    # ---- 6. 退出标准 ----
    raw_ec = raw.get("exit_criteria")
    if raw_ec is None:
        ec: Dict[str, Any] = {
            "require_groups_active": True,
            "require_tasks_succeeded": True,
            "require_xintegr_succeeded": bool(xintegr_ids),
            "require_deliverables_complete": True,
            "checks": [],
        }
        if external:
            ec["checks"].append(
                {
                    "id": "EC-SLICE-PREREQ",
                    "kind": "tasks_succeeded",
                    "targets": list(external),
                    "description": "切片依赖的外部前置任务已完成（不在切片范围内，但阻断切片验收放行）",
                }
            )
        warnings.append("W_PILOT_EXIT_CRITERIA_DERIVED: LLM 未声明 exit_criteria，已使用默认退出标准")
    elif not isinstance(raw_ec, dict):
        errors.append("E_PILOT_EXIT_CRITERIA: pilot_profile.exit_criteria 必须是对象")
        ec = {
            "require_groups_active": True,
            "require_tasks_succeeded": True,
            "require_xintegr_succeeded": bool(xintegr_ids),
            "require_deliverables_complete": True,
            "checks": [],
        }
    else:
        ec = {}
        for flag in (
            "require_groups_active",
            "require_tasks_succeeded",
            "require_xintegr_succeeded",
            "require_deliverables_complete",
        ):
            value = raw_ec.get(flag, True)
            if not isinstance(value, bool):
                errors.append(f"E_PILOT_EXIT_CRITERIA: exit_criteria.{flag} 必须是布尔值")
                value = True
            ec[flag] = value
        mandatory_flags = [
            "require_groups_active",
            "require_tasks_succeeded",
            "require_deliverables_complete",
        ]
        if xintegr_ids:
            mandatory_flags.append("require_xintegr_succeeded")
        for flag in mandatory_flags:
            if ec.get(flag) is not True:
                errors.append(
                    f"E_PILOT_EXIT_CRITERIA_WEAK: exit_criteria.{flag} 必须为 true（切片退出标准不可弱化/跳过）"
                )
        raw_checks = raw_ec.get("checks", [])
        if raw_checks is None:
            raw_checks = []
        if not isinstance(raw_checks, list):
            errors.append("E_PILOT_EXIT_CRITERIA: exit_criteria.checks 必须是数组")
            raw_checks = []
        checks: List[Dict[str, Any]] = []
        seen_check_ids: set = set()
        allowed_task_targets = set(task_ids) | set(closure) | set(external)
        for i, item in enumerate(raw_checks):
            if not isinstance(item, dict):
                errors.append(f"E_PILOT_EXIT_CRITERIA: exit_criteria.checks[{i}] 必须是对象")
                continue
            kind = str(item.get("kind") or "")
            if kind not in CHECK_KINDS:
                errors.append(
                    f"E_PILOT_EXIT_CRITERIA_KIND: exit_criteria.checks[{i}].kind {kind!r} 非法（允许 {list(CHECK_KINDS)}）"
                )
                continue
            cid = str(item.get("id") or f"EC-{i + 1}").strip()
            if not cid:
                errors.append(f"E_PILOT_EXIT_CRITERIA_ID: exit_criteria.checks[{i}].id 不能为空")
                continue
            if cid in seen_check_ids:
                errors.append(f"E_PILOT_EXIT_CRITERIA_DUP: exit_criteria.checks 含重复检查项 ID {cid!r}")
                continue
            seen_check_ids.add(cid)
            raw_targets = item.get("targets")
            targets: List[str] = []
            if raw_targets is not None:
                parsed_t = _str_list(raw_targets) if isinstance(raw_targets, list) else None
                if isinstance(raw_targets, list) and not raw_targets:
                    parsed_t = []
                if parsed_t is None:
                    errors.append(f"E_PILOT_EXIT_CRITERIA_TARGETS: 检查项 {cid} 的 targets 必须是字符串数组")
                    parsed_t = []
                targets = parsed_t
            ok = True
            if kind == "groups_active":
                # 切片组由 E1 计划决定；targets 只允许引用切片模块（评估时始终校验全部切片组）
                bad = [t for t in targets if t not in modules]
                if bad:
                    errors.append(
                        f"E_PILOT_EXIT_CRITERIA_SCOPE: 检查项 {cid}（groups_active）引用了非切片模块 {bad}"
                    )
                    ok = False
                targets = []
            elif kind == "tasks_succeeded":
                if not targets:
                    errors.append(f"E_PILOT_EXIT_CRITERIA_TARGETS: 检查项 {cid}（tasks_succeeded）缺少 targets")
                    ok = False
                for t in targets:
                    if t not in tasks and t not in set(external):
                        errors.append(
                            f"E_PILOT_EXIT_CRITERIA_UNKNOWN: 检查项 {cid} 引用未知任务 {t!r}"
                        )
                        ok = False
                    elif t in tasks and t not in allowed_task_targets:
                        errors.append(
                            f"E_PILOT_EXIT_CRITERIA_SCOPE: 检查项 {cid} 引用了切片之外的任务 {t}"
                        )
                        ok = False
            elif kind == "xintegr_succeeded":
                if not targets:
                    errors.append(f"E_PILOT_EXIT_CRITERIA_TARGETS: 检查项 {cid}（xintegr_succeeded）缺少 targets")
                    ok = False
                for xid in targets:
                    if xid not in xintegr:
                        errors.append(
                            f"E_PILOT_EXIT_CRITERIA_UNKNOWN: 检查项 {cid} 引用未知 XINTEG {xid!r}"
                        )
                        ok = False
                        continue
                    node = xintegr[xid]
                    if not set(str(m) for m in (node.get("module_ids") or [])) <= set(modules):
                        errors.append(
                            f"E_PILOT_EXIT_CRITERIA_SCOPE: 检查项 {cid} 的 XINTEG {xid} 涉及非切片模块"
                        )
                        ok = False
                    elif not set(str(t) for t in (node.get("trigger_task_ids") or [])) <= set(closure):
                        errors.append(
                            f"E_PILOT_EXIT_CRITERIA_SCOPE: 检查项 {cid} 的 XINTEG {xid} 触发任务不在切片闭包内"
                        )
                        ok = False
            elif kind == "deliverables_complete":
                if not targets:
                    errors.append(
                        f"E_PILOT_EXIT_CRITERIA_TARGETS: 检查项 {cid}（deliverables_complete）缺少 targets"
                    )
                    ok = False
                for did in targets:
                    if did not in deliverable_ids:
                        errors.append(
                            f"E_PILOT_EXIT_CRITERIA_UNKNOWN: 检查项 {cid} 引用未知交付项 {did!r}"
                        )
                        ok = False
            if not ok:
                continue
            checks.append(
                {
                    "id": cid,
                    "kind": kind,
                    "targets": targets,
                    "description": _clean(item.get("description") or f"退出检查 {cid}（{kind}）", 200),
                }
            )
        ec["checks"] = checks

    # ---- 7. 策略 / 身份字段 ----
    raw_pol = raw.get("policy")
    policy = dict(DEFAULT_POLICY)
    if raw_pol is not None:
        if not isinstance(raw_pol, dict):
            errors.append("E_PILOT_POLICY: pilot_profile.policy 必须是对象")
        else:
            if "enforcement" in raw_pol and raw_pol["enforcement"] != "gate":
                errors.append(
                    "E_PILOT_POLICY: policy.enforcement 必须为 'gate'（关闭扩面闸门只能由配置 dag_architect.pilot_gate=off 控制）"
                )
            if "release" in raw_pol and raw_pol["release"] != "after_pilot_passed":
                errors.append("E_PILOT_POLICY: policy.release 必须为 'after_pilot_passed'")
            if isinstance(raw_pol.get("blocked_status"), str) and raw_pol["blocked_status"].strip():
                policy["blocked_status"] = raw_pol["blocked_status"].strip()
            if isinstance(raw_pol.get("description"), str) and raw_pol["description"].strip():
                policy["description"] = _clean(raw_pol["description"], 240)

    pilot_id = raw.get("pilot_id")
    if not isinstance(pilot_id, str) or not pilot_id.strip():
        pilot_id = f"PILOT-{'-'.join(modules)}"
    pilot_id = _clean(pilot_id, 64)
    title = raw.get("title")
    if not isinstance(title, str) or not title.strip():
        title = f"最小可玩切片：{' × '.join(titles.get(m, m) for m in path_modules)}"
    goal = raw.get("goal")
    if not isinstance(goal, str) or not goal.strip():
        goal = (
            f"先打通 {' → '.join(titles.get(m, m) for m in path_modules)} 的交互路径并完成切片交付验收，"
            "通过后再按依赖扩面。"
        )
    expansion_titles = [titles.get(m, m) for m in mod_order if m not in modules]
    if expansion_titles and str(expansion_titles[-1]) not in goal:
        goal = goal.rstrip("。") + f"（通过后扩面至：{'、'.join(expansion_titles)}）。"

    if errors:
        return None, errors, warnings
    return (
        {
            "schema_version": PILOT_SCHEMA_VERSION,
            "enabled": True,
            "pilot_id": pilot_id,
            "title": _clean(title, 120),
            "goal": _clean(goal, 240),
            "modules": list(modules),
            "task_ids": list(task_ids),
            "external_task_ids": list(external),
            "interaction_path": interaction_path,
            "deliverables": deliverables,
            "budget": {
                "max_tasks": int(budget["max_tasks"]),
                "max_groups": int(budget["max_groups"]),
                "max_hours": float(budget["max_hours"]),
                "max_failed_attempts": int(budget["max_failed_attempts"]),
            },
            "exit_criteria": {
                "require_groups_active": bool(ec.get("require_groups_active", True)),
                "require_tasks_succeeded": bool(ec.get("require_tasks_succeeded", True)),
                "require_xintegr_succeeded": bool(ec.get("require_xintegr_succeeded", bool(xintegr_ids))),
                "require_deliverables_complete": bool(ec.get("require_deliverables_complete", True)),
                "checks": list(ec.get("checks") or []),
            },
            "policy": policy,
            "derived_from": {
                "strategy": "llm_declared",
                "xintegr": xintegr_ids[0] if xintegr_ids else None,
                "module_count": len(modules),
                "task_count": len(task_ids),
            },
        },
        errors,
        warnings,
    )


# ---------------------------------------------------------------------------
# 扩面闸门评估（engine.dispatch_ready_groups 调用）
# ---------------------------------------------------------------------------
def _profile_xintegr_ids(profile: Mapping[str, Any]) -> List[str]:
    ids: List[str] = []
    ip = profile.get("interaction_path") if isinstance(profile.get("interaction_path"), Mapping) else {}
    for xid in ip.get("xintegr_ids") or []:
        if str(xid) not in ids:
            ids.append(str(xid))
    for d in profile.get("deliverables") or []:
        if isinstance(d, Mapping):
            for xid in d.get("xintegr_ids") or []:
                if str(xid) not in ids:
                    ids.append(str(xid))
    return ids


def _task_check_targets(profile: Mapping[str, Any], pilot: Mapping[str, Any]) -> List[str]:
    targets: List[str] = []
    for key in ("task_ids", "pilot_task_ids"):
        for t in pilot.get(key) or []:
            if str(t) not in targets:
                targets.append(str(t))
    if not targets:
        for t in profile.get("task_ids") or []:
            if str(t) not in targets:
                targets.append(str(t))
    return targets


def build_e1_pilot_state(
    profile: Optional[Mapping[str, Any]],
    groups: Mapping[str, Mapping[str, Any]],
    *,
    gate_mode: str = "auto",
) -> Optional[Dict[str, Any]]:
    """Project the architecture ``pilot_profile`` onto E1 groups (pure function).

    Returns ``None`` when *profile* is absent/empty or no production group maps to
    the slice: old/template plans then keep their exact E1 layout (no ``plan["pilot"]``)
    and the dispatch gate stays disabled.

    The returned dict only references group/task ids; **group entries are never
    mutated** so the execution-layer manifest hash contract stays byte-identical.
    ``gate_mode="off"`` is the operator kill-switch: the slice is still recorded for
    observability but ``enforcement="off"`` lets the gate evaluate to disabled.
    """
    if not isinstance(profile, Mapping) or not profile:
        return None
    if not isinstance(groups, Mapping):
        return None
    enabled = str(gate_mode or "auto").strip().lower() not in ("off", "false", "0", "disabled", "none")
    module_ids = [str(m) for m in profile.get("modules") or []]
    pilot_tasks = [str(t) for t in profile.get("task_ids") or []]
    task_set = set(pilot_tasks)
    pilot_group_ids: List[str] = []
    expansion_group_ids: List[str] = []
    for gid, entry in sorted(groups.items()):
        if not isinstance(entry, Mapping):
            continue
        gs = str(entry.get("group_id") or gid)
        kind = str(entry.get("group_kind") or "production")
        if kind == "bootstrap":
            continue
        mod = str(entry.get("architecture_module_id") or "")
        group_tasks = {str(t) for t in entry.get("task_ids") or []}
        is_pilot = bool(mod and mod in module_ids) or bool(group_tasks & task_set)
        if is_pilot:
            pilot_group_ids.append(gs)
        else:
            expansion_group_ids.append(gs)
    if not pilot_group_ids:
        return None
    # Defensive: a pilot task that lives in no pilot group would make the budget /
    # exit checks see a perpetually unmet task. Restrict to tasks actually covered by
    # the chosen groups, and keep the profile's external prerequisites separate.
    covered = {str(t) for gid, entry in groups.items() if str(entry.get("group_id") or gid) in pilot_group_ids for t in entry.get("task_ids") or []}
    bounded_tasks = [t for t in pilot_tasks if t in covered]
    return {
        "schema_version": PILOT_PLAN_SCHEMA_VERSION,
        "pilot_id": str(profile.get("pilot_id") or ""),
        "enforcement": "gate" if enabled else "off",
        "pilot_module_ids": module_ids,
        "pilot_group_ids": pilot_group_ids,
        "expansion_group_ids": expansion_group_ids,
        "pilot_task_ids": bounded_tasks,
        "external_task_ids": [str(t) for t in profile.get("external_task_ids") or []],
        "xintegr_ids": _profile_xintegr_ids(profile),
        "deliverable_ids": [str(d.get("id")) for d in profile.get("deliverables") or [] if isinstance(d, Mapping) and d.get("id")],
        "policy": {
            "release": "after_pilot_passed",
            "on_failure": "block_expansion",
            "blocked_status": PILOT_WAITING,
        },
    }


def evaluate_pilot_gate(
    profile: Optional[Mapping[str, Any]],
    pilot: Optional[Mapping[str, Any]],
    *,
    all_group_ids: Sequence[str],
    group_kinds: Optional[Mapping[str, str]] = None,
    dispatched: Optional[Mapping[str, Mapping[str, Any]]] = None,
    task_states: Optional[Mapping[str, str]] = None,
    task_decisions: Optional[Mapping[str, Optional[str]]] = None,
    task_hours: Optional[Mapping[str, float]] = None,
    task_attempts: Optional[Mapping[str, int]] = None,
    task_waived: Optional[Mapping[str, bool]] = None,
    expansion_group_ids: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """评估垂直切片扩面闸门，返回可序列化的 gate 快照。

    * ``allowed=True`` ⇔ ``status in (pilot_passed, pilot_gate_disabled)``；
    * 其余状态一律 ``allowed=False``，且 ``blocked_groups`` = 全部扩面组；
    * 状态判定顺序（先命中先返回）：预算超限 → 切片失败 → 待人工审批 →
      切片组未激活（waiting_pilot）→ 退出标准未满足 → 通过；
    * ``pilot is None / 空`` 或 ``profile is None`` → ``pilot_gate_disabled``（旧计划行为不变）；
    * ``group_kinds`` 中标记为 ``bootstrap`` 的组永远不被视为扩面组，也不受闸门限制。
    """
    all_ids = [str(g) for g in all_group_ids]
    all_set = set(all_ids)
    profile = profile if isinstance(profile, Mapping) else None
    pilot = pilot if isinstance(pilot, Mapping) else {}
    dispatched = dispatched or {}
    task_states = task_states or {}
    task_decisions = task_decisions or {}
    task_hours = task_hours or {}
    task_attempts = task_attempts or {}
    task_waived = task_waived or {}
    kind_map = dict(group_kinds or {})

    pilot_group_ids: List[str] = []
    for g in pilot.get("pilot_group_ids") or []:
        gs = str(g)
        if gs in all_set and gs not in pilot_group_ids:
            pilot_group_ids.append(gs)

    if expansion_group_ids is not None:
        expansion: List[str] = []
        for g in expansion_group_ids:
            gs = str(g)
            if gs in all_set and gs not in pilot_group_ids and gs not in expansion:
                expansion.append(gs)
    else:
        expansion = [
            g
            for g in all_ids
            if g not in set(pilot_group_ids) and kind_map.get(g, "production") != "bootstrap"
        ]

    pilot_id = str(pilot.get("pilot_id") or (profile or {}).get("pilot_id") or "")
    states = {str(k): str(v or "PENDING").upper() for k, v in task_states.items()}
    decisions = {str(k): (str(v).upper() if v is not None else None) for k, v in task_decisions.items()}
    waived = {str(k): bool(v) for k, v in task_waived.items()}
    group_status = {
        g: str((dispatched.get(g) or {}).get("status") or "PENDING") for g in pilot_group_ids
    }
    pilot_task_ids = _task_check_targets(profile or {}, pilot)

    def _task_ok(tid: str) -> bool:
        st = states.get(tid, "PENDING")
        return st == "SUCCEEDED" or (st == "SKIPPED" and waived.get(tid, False))

    def _base(status: str, allowed: bool, reasons: List[Dict[str, Any]]) -> Dict[str, Any]:
        return {
            "schema_version": PILOT_GATE_SCHEMA_VERSION,
            "pilot_id": pilot_id,
            "status": status,
            "phase": status,
            "allowed": allowed,
            "passed": status == PILOT_PASSED,
            "blocked": not allowed,
            "pilot_groups": list(pilot_group_ids),
            "expansion_groups": list(expansion),
            "blocked_groups": [] if allowed else list(expansion),
            "group_statuses": dict(group_status),
            "reasons": reasons,
            "reason": "; ".join(str(r.get("message") or "") for r in reasons),
            "budget": budget_report,
            "checks": check_results,
            "policy": dict((profile or {}).get("policy") or {}) if isinstance((profile or {}).get("policy"), Mapping) else {},
        }

    # ---- 闸门关闭/缺失：与旧版行为一致 ----
    if profile is None or not pilot_group_ids:
        budget_report = {}
        check_results = []
        reason = (
            "E1 计划未声明切片组（旧计划/模板），扩面闸门不生效，按旧行为放行"
            if pilot_group_ids == []
            else "未配置切片 profile，按旧行为放行"
        )
        return _base(PILOT_GATE_DISABLED, True, [{"code": "pilot_gate_disabled", "message": reason}])
    if profile.get("enabled") is False:
        budget_report = {}
        check_results = []
        return _base(
            PILOT_GATE_DISABLED,
            True,
            [{"code": "pilot_gate_disabled", "message": "pilot_profile.enabled=false，扩面闸门关闭（仅允许配置 dag_architect.pilot_gate=off）"}],
        )
    policy = profile.get("policy") if isinstance(profile.get("policy"), Mapping) else {}
    if policy.get("enforcement") not in (None, "gate"):
        budget_report = {}
        check_results = []
        return _base(
            PILOT_GATE_DISABLED,
            True,
            [{"code": "pilot_gate_disabled", "message": "pilot_profile.policy.enforcement 非 gate，扩面闸门关闭"}],
        )
    if str(pilot.get("enforcement") or "gate").lower() != "gate":
        budget_report = {}
        check_results = []
        return _base(
            PILOT_GATE_DISABLED,
            True,
            [{"code": "pilot_gate_disabled", "message": "E1 计划标记切片闸门关闭（配置 dag_architect.pilot_gate=off），按旧行为放行"}],
        )

    # ---- 预算 ----
    budget_cfg = profile.get("budget") if isinstance(profile.get("budget"), Mapping) else {}
    used_tasks = len(pilot_task_ids)
    used_groups = len(pilot_group_ids)
    used_hours = 0.0
    failed_attempts = 0
    for tid in pilot_task_ids:
        try:
            h = float(task_hours.get(tid, 0.0) or 0.0)
        except (TypeError, ValueError):
            h = 0.0
        try:
            a = int(task_attempts.get(tid, 0) or 0)
        except (TypeError, ValueError):
            a = 0
        a = max(a, 0)
        used_hours += h * (1 + a)
        failed_attempts += a
    used_hours = round(used_hours, 4)
    budget_report = {
        "max_tasks": budget_cfg.get("max_tasks"),
        "used_tasks": used_tasks,
        "max_groups": budget_cfg.get("max_groups"),
        "used_groups": used_groups,
        "max_hours": budget_cfg.get("max_hours"),
        "used_hours": used_hours,
        "max_failed_attempts": budget_cfg.get("max_failed_attempts"),
        "failed_attempts": failed_attempts,
    }
    budget_violations: List[Dict[str, Any]] = []
    mt = budget_cfg.get("max_tasks")
    if mt is not None and used_tasks > int(mt):
        budget_violations.append(
            {
                "code": "budget.max_tasks",
                "message": f"切片预算超限：切片任务数 {used_tasks} 超过 max_tasks={mt}",
            }
        )
    mg = budget_cfg.get("max_groups")
    if mg is not None and used_groups > int(mg):
        budget_violations.append(
            {
                "code": "budget.max_groups",
                "message": f"切片预算超限：切片组数 {used_groups} 超过 max_groups={mg}",
            }
        )
    mh = budget_cfg.get("max_hours")
    if mh is not None and used_hours > float(mh) + 1e-9:
        budget_violations.append(
            {
                "code": "budget.max_hours",
                "message": f"切片预算超限：累计工时 {used_hours}h（含失败重试）超过 max_hours={mh}h",
            }
        )
    mf = budget_cfg.get("max_failed_attempts")
    if mf is not None and failed_attempts > int(mf):
        budget_violations.append(
            {
                "code": "budget.max_failed_attempts",
                "message": f"切片预算超限：失败重试 {failed_attempts} 次超过 max_failed_attempts={mf}",
            }
        )

    # ---- 退出标准检查 ----
    deliverables: List[Mapping[str, Any]] = [
        d for d in (profile.get("deliverables") or []) if isinstance(d, Mapping) and d.get("id")
    ]
    deliverable_by_id = {str(d["id"]): d for d in deliverables}
    check_results: List[Dict[str, Any]] = []

    def _eval_check(check: Mapping[str, Any]) -> Dict[str, Any]:
        kind = str(check.get("kind") or "")
        cid = str(check.get("id") or "")
        targets = [str(t) for t in (check.get("targets") or [])]
        missing: List[str] = []
        if kind == "groups_active":
            missing = [g for g in pilot_group_ids if group_status.get(g) != "MILESTONE_ACTIVE"]
        elif kind in ("tasks_succeeded", "xintegr_succeeded"):
            missing = [t for t in targets if not _task_ok(t)]
        elif kind == "deliverables_complete":
            for did in targets:
                d = deliverable_by_id.get(did)
                if d is None:
                    missing.append(did)
                    continue
                for t in d.get("task_ids") or []:
                    ts = str(t)
                    if not _task_ok(ts) and ts not in missing:
                        missing.append(ts)
                for xid in d.get("xintegr_ids") or []:
                    xs = str(xid)
                    if not _task_ok(xs) and xs not in missing:
                        missing.append(xs)
        return {
            "id": cid,
            "kind": kind,
            "targets": targets,
            "status": "passed" if not missing else "unmet",
            "missing": missing,
            "description": str(check.get("description") or ""),
        }

    ec = profile.get("exit_criteria") if isinstance(profile.get("exit_criteria"), Mapping) else {}
    if ec.get("require_groups_active", True):
        check_results.append(
            _eval_check(
                {
                    "id": "EC-GROUPS-ACTIVE",
                    "kind": "groups_active",
                    "targets": [],
                    "description": "切片组全部激活（MILESTONE_ACTIVE）",
                }
            )
        )
    if ec.get("require_tasks_succeeded", True):
        check_results.append(
            _eval_check(
                {
                    "id": "EC-PILOT-TASKS",
                    "kind": "tasks_succeeded",
                    "targets": pilot_task_ids,
                    "description": "切片范围内全部任务验收通过（SUCCEEDED，或带豁免的 SKIPPED）",
                }
            )
        )
    if ec.get("require_xintegr_succeeded", True):
        xids = _profile_xintegr_ids(profile)
        if xids:
            check_results.append(
                _eval_check(
                    {
                        "id": "EC-PILOT-XINTEG",
                        "kind": "xintegr_succeeded",
                        "targets": xids,
                        "description": "切片交互路径的跨模块联调检查点通过（XINTEG SUCCEEDED）",
                    }
                )
            )
    if ec.get("require_deliverables_complete", True):
        dids = [str(d["id"]) for d in deliverables]
        if dids:
            check_results.append(
                _eval_check(
                    {
                        "id": "EC-PILOT-DELIVERABLES",
                        "kind": "deliverables_complete",
                        "targets": dids,
                        "description": "切片交付清单逐项完成",
                    }
                )
            )
    for item in ec.get("checks") or []:
        if isinstance(item, Mapping):
            check_results.append(_eval_check(item))

    # ---- 状态判定 ----
    reasons: List[Dict[str, Any]] = []
    if budget_violations:
        status = PILOT_BUDGET_EXCEEDED
        reasons = [{"code": "pilot_budget_exceeded", "message": v["message"], "budget": v["code"]} for v in budget_violations]
    else:
        failure_reasons: List[Dict[str, Any]] = []
        for g in pilot_group_ids:
            gs = group_status.get(g, "PENDING")
            if gs == "TECH_REJECTED":
                failure_reasons.append(
                    {
                        "code": "pilot_group_failed",
                        "group_id": g,
                        "message": f"切片组 {g} 技术验收被拒（TECH_REJECTED）；扩面保持锁定，直到重试/返工并验收通过",
                    }
                )
        for t in pilot_task_ids:
            st = states.get(t, "PENDING")
            if st == "FAILED":
                failure_reasons.append(
                    {"code": "pilot_task_failed", "task_id": t, "message": f"切片任务 {t} 失败（FAILED）"}
                )
            elif st == "WAITING_DECISION" and decisions.get(t) in FAILED_DECISIONS:
                failure_reasons.append(
                    {
                        "code": "pilot_task_retry_exhausted",
                        "task_id": t,
                        "message": f"切片任务 {t} 重试耗尽（{decisions.get(t)}），等待人工裁决；扩面保持锁定",
                    }
                )
        if failure_reasons:
            status = PILOT_FAILED
            reasons = failure_reasons
        else:
            pending_reasons: List[Dict[str, Any]] = []
            for g in pilot_group_ids:
                gs = group_status.get(g, "PENDING")
                if gs == "TECH_ACCEPTED":
                    pending_reasons.append(
                        {
                            "code": "pilot_pending_approval",
                            "group_id": g,
                            "message": f"切片组 {g} 已通过技术验收，等待人工审批激活里程碑（TECH_ACCEPTED）",
                        }
                    )
                elif gs == "SUSPENDED_REQ_DEFECT":
                    pending_reasons.append(
                        {
                            "code": "pilot_pending_approval",
                            "group_id": g,
                            "message": f"切片组 {g} 因需求缺陷挂起（SUSPENDED_REQ_DEFECT），等待人工裁决",
                        }
                    )
            for t in pilot_task_ids:
                st = states.get(t, "PENDING")
                if st == "WAITING_DECISION" and decisions.get(t) not in FAILED_DECISIONS:
                    pending_reasons.append(
                        {
                            "code": "pilot_pending_approval",
                            "task_id": t,
                            "message": f"切片任务 {t} 等待人工裁决（{decisions.get(t) or 'WAITING_DECISION'}）",
                        }
                    )
            if pending_reasons:
                status = PILOT_PENDING_APPROVAL
                reasons = pending_reasons
            else:
                unmet = [c for c in check_results if c["status"] != "passed"]
                group_unmet = [c for c in unmet if c["kind"] == "groups_active"]
                other_unmet = [c for c in unmet if c["kind"] != "groups_active"]
                if group_unmet:
                    status = PILOT_WAITING
                    for g in group_unmet[0]["missing"]:
                        reasons.append(
                            {
                                "code": "pilot_waiting",
                                "group_id": g,
                                "message": f"切片组 {g} 尚未激活（当前 {group_status.get(g, 'PENDING')}），扩面组等待切片闭环",
                            }
                        )
                    if not reasons:
                        reasons.append({"code": "pilot_waiting", "message": "切片尚未完成，扩面组等待"})
                elif other_unmet:
                    status = PILOT_EXIT_UNMET
                    for c in other_unmet:
                        reasons.append(
                            {
                                "code": "pilot_exit_criteria_unmet",
                                "check_id": c["id"],
                                "kind": c["kind"],
                                "missing": c["missing"],
                                "message": (
                                    f"退出标准 {c['id']}（{c['kind']}）未满足，缺少: "
                                    f"{', '.join(c['missing']) or '（无）'}"
                                ),
                            }
                        )
                else:
                    status = PILOT_PASSED
                    reasons = [{"code": "pilot_passed", "message": "切片验收通过，扩面组按依赖释放"}]

    allowed = status in PILOT_PASS_STATUSES
    result = _base(status, allowed, reasons)
    # 被阻断时给出明确的扩面列表与停因（engine 直接写入 dispatch 结果）
    if not allowed:
        result["blocked_groups"] = list(expansion)
    return result


__all__ = [
    "CHECK_KINDS",
    "DEFAULT_POLICY",
    "PILOT_BUDGET_EXCEEDED",
    "PILOT_EXIT_UNMET",
    "PILOT_FAILED",
    "PILOT_GATE_DISABLED",
    "PILOT_GATE_INVALID",
    "PILOT_GATE_SCHEMA_VERSION",
    "PILOT_PASSED",
    "PILOT_PASS_STATUSES",
    "PILOT_PENDING_APPROVAL",
    "PILOT_PLAN_SCHEMA_VERSION",
    "PILOT_SCHEMA_VERSION",
    "PILOT_WAITING",
    "build_default_pilot_profile",
    "build_e1_pilot_state",
    "evaluate_pilot_gate",
    "validate_pilot_profile",
]
