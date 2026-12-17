"""Legacy architecture backfill: derive a display-only modular architecture from an
existing project's task graph and GDD handoff.

Older projects were imported before the v6 "LLM DAG architect" existed: their
``task`` records already carry ``gdd_ref`` / module integration tasks / a system
interaction matrix in the handoff, but there is no ``architecture_plan.json``.
This module builds a read-only ``arch-plan/v1`` record for such projects so the
module map (modules -> small tasks -> cross-module links) can be shown for the
project that is *already running*.

It NEVER changes tasks, E1/E8 plans, dependency edges, sessions or execution state.
Plans produced here are tagged ``backfill=True`` in their meta; the orchestrator
engine ignores them on every execution path (E1 dispatch, XINTEG, descoping, CPM).
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

from orchestrator.architecture_planner import (
    ARCH_SCHEMA_VERSION,
    ArchitecturePlanResult,
    _clean_text,
    _gdd_index,
    _interaction_rules,
    architecture_hash,
)
from se_contracts.schemas import SessionState

BACKFILL_SOURCE = "legacy_backfill"
BACKFILL_META_SCHEMA = "arch-meta/v1"
BOOTSTRAP_MODULE_ID = "BOOTSTRAP"
ACCEPTANCE_MODULE_ID = "ACCEPTANCE"
FALLBACK_CORE_MODULE_ID = "CORE"
FALLBACK_INTEGRATION_MODULE_ID = "INTEGRATION"

MAX_BACKFILL_LINKS = 80
_SYMBOL_RE = re.compile(r"\b(?:ST|EVT|IN|ENT|SYSTEM|SCENE|CUT|TASK)_[A-Z0-9_]+\b")
_KIND_ORDER = {
    "SYS": 0,
    "NAR": 1,
    "ART": 2,
    "AUD": 3,
    "INTEG": 4,
    "TECH": 5,
    "QA_FINAL": 6,
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _enum_value(value: Any) -> str:
    raw = getattr(value, "value", value)
    return str(raw or "")


def _as_str_list(value: Any) -> List[str]:
    out: List[str] = []
    for item in value or []:
        if item is None:
            continue
        text = str(item)
        if text:
            out.append(text)
    return out


def is_backfill_plan(plan: Optional[Dict[str, Any]]) -> bool:
    """True when ``plan`` is a display-only legacy backfill (never executable)."""
    if not isinstance(plan, dict):
        return False
    if plan.get("backfill") is True:
        return True
    if str(plan.get("source") or "") == BACKFILL_SOURCE:
        return True
    return False


def _module_title(gdd: Any, fallback: str) -> str:
    for attr in ("title", "anchor_heading"):
        value = _clean_text(getattr(gdd, attr, ""), 80)
        if value:
            # Strip markdown heading markers if a heading was used as the title.
            value = re.sub(r"^#+\s*", "", value).strip()
            if value:
                return value[:80]
    return fallback


def _module_summary(gdd: Any) -> str:
    for attr in ("summary", "experience_intent", "core_rules", "acceptance_oracle"):
        value = _clean_text(getattr(gdd, attr, ""), 220)
        if value:
            return value
    return ""


def _task_module_id(task: Any, gdd_ids: Sequence[str]) -> str:
    """Assign a task to its module id using only facts already on the task."""
    tid = str(getattr(task, "task_id", "") or "")
    kind = _enum_value(getattr(task, "kind", "")).upper()
    gdd_ref = str(getattr(task, "gdd_ref", "") or "")
    if kind == "TECH" or tid.upper().startswith("TECH-"):
        return BOOTSTRAP_MODULE_ID
    if kind == "QA_FINAL" or tid.upper().startswith("QA-"):
        return ACCEPTANCE_MODULE_ID
    if kind == "INTEG" or tid.upper().startswith("INTEG-"):
        suffix = tid[len("INTEG-"):] if tid.upper().startswith("INTEG-") else ""
        if suffix in gdd_ids:
            return suffix
        if gdd_ref in gdd_ids:
            return gdd_ref
        if suffix:
            return f"GDD-{suffix}" if suffix.upper().startswith("M") else suffix
        return FALLBACK_INTEGRATION_MODULE_ID
    if gdd_ref:
        return gdd_ref
    return FALLBACK_CORE_MODULE_ID


def _task_sort_key(task: Any) -> Tuple[int, str]:
    kind = _enum_value(getattr(task, "kind", "")).upper()
    return (_KIND_ORDER.get(kind, 9), str(getattr(task, "task_id", "") or ""))


def build_backfill_architecture(
    session: SessionState,
    bundle: Any = None,
    *,
    now: Optional[str] = None,
) -> ArchitecturePlanResult:
    """Build a display-only ``arch-plan/v1`` for a legacy session (pure, no writes)."""
    created_at = now or _now_iso()
    gdd_map = _gdd_index(bundle) if bundle is not None else {}
    gdd_ids = list(gdd_map.keys())

    tasks_by_id: Dict[str, Any] = {}
    xintegr_tasks: List[Any] = []
    for tid in sorted(session.tasks):
        task = session.tasks[tid]
        kind = _enum_value(getattr(task, "kind", "")).upper()
        tid_s = str(getattr(task, "task_id", tid) or tid)
        if kind == "XINTEG" or tid_s.upper().startswith("XINTEG-"):
            xintegr_tasks.append(task)
            continue
        tasks_by_id[tid_s] = task
    for tid, task in list(session.tasks.items()):
        # tolerate task ids that differ from their dict key (defensive)
        if tid not in tasks_by_id:
            tasks_by_id[tid] = task

    # ------------------------------------------------------------------
    # modules and task membership
    # ------------------------------------------------------------------
    buckets: Dict[str, List[Any]] = {}
    task_to_module: Dict[str, str] = {}
    for tid, task in tasks_by_id.items():
        mid = _task_module_id(task, gdd_ids)
        task_to_module[tid] = mid
        buckets.setdefault(mid, []).append(task)

    module_order: List[str] = []
    if BOOTSTRAP_MODULE_ID in buckets:
        module_order.append(BOOTSTRAP_MODULE_ID)
    for gid in gdd_ids:  # preserve handoff GDD order
        if gid in buckets and gid not in module_order:
            module_order.append(gid)
    for mid in sorted(buckets):
        if mid not in module_order and mid != ACCEPTANCE_MODULE_ID:
            module_order.append(mid)
    if ACCEPTANCE_MODULE_ID in buckets:
        module_order.append(ACCEPTANCE_MODULE_ID)

    modules: List[Dict[str, Any]] = []
    plan_tasks: List[Dict[str, Any]] = []
    for mid in module_order:
        mod_tasks = sorted(buckets[mid], key=_task_sort_key)
        gdd = gdd_map.get(mid)
        if mid == BOOTSTRAP_MODULE_ID:
            title = "工程基座与共享契约"
            summary = "TECH 任务：搭建工程骨架、公共契约与共享工具链，为全部业务模块提供前置基座。"
            pillar, priority, core = "foundation", "P0", True
            gdd_ref = ""
        elif mid == ACCEPTANCE_MODULE_ID:
            title = "封版验收"
            summary = "全部模块合流后由编排层执行的最终验收门禁（QA-FINAL），依赖各模块联调任务完成。"
            pillar, priority, core = "qa", "P0", True
            gdd_ref = ""
        elif mid == FALLBACK_CORE_MODULE_ID:
            title = "核心业务模块"
            summary = "未标注 gdd_ref 的既有任务，按原任务边界归入核心业务模块。"
            pillar, priority, core = "core", "P1", False
            gdd_ref = ""
        elif mid == FALLBACK_INTEGRATION_MODULE_ID:
            title = "集成联调"
            summary = "未归属具体 GDD 模块的既有集成任务。"
            pillar, priority, core = "integration", "P1", False
            gdd_ref = ""
        elif gdd is not None:
            title = _module_title(gdd, mid)
            summary = _module_summary(gdd) or f"{mid} 对应的既有生产任务与模块联调任务。"
            pillar = _clean_text(getattr(gdd, "pillar_origin", ""), 24) or "product"
            priority = _clean_text(getattr(gdd, "priority", ""), 8) or "P1"
            core = priority == "P0"
            gdd_ref = mid
        else:
            title = mid
            summary = f"{mid} 对应的既有任务（按 gdd_ref 归组）。"
            pillar, priority, core = "product", "P1", False
            gdd_ref = mid
        task_ids = [str(getattr(t, "task_id", "")) for t in mod_tasks]
        modules.append(
            {
                "module_id": mid,
                "title": title,
                "gdd_ref": gdd_ref,
                "pillar": pillar,
                "priority": priority,
                "core": bool(core),
                "summary": summary,
                "task_ids": task_ids,
                "micro_steps": {},
            }
        )
        for task in mod_tasks:
            tid = str(getattr(task, "task_id", ""))
            kind = _enum_value(getattr(task, "kind", ""))
            try:
                estimate = float(getattr(task, "estimate_hours", 0.0) or 0.0)
            except (TypeError, ValueError):
                estimate = 0.0
            deps = [str(d) for d in (getattr(task, "depends_on", None) or []) if d]
            guidance = _as_str_list(getattr(task, "guidance_notes", None))[:6]
            plan_tasks.append(
                {
                    "task_id": tid,
                    "module_id": mid,
                    "title": str(getattr(task, "title", "") or tid),
                    "kind": kind,
                    "priority": _enum_value(getattr(task, "priority", "")) or "P1",
                    "role": _enum_value(getattr(task, "role", "")),
                    "gdd_ref": gdd_ref,
                    "estimate_hours": estimate,
                    "depends_on": deps,
                    "substeps": guidance,
                    "acceptance_focus": [],
                    "rationale": "旧项目回填：沿用既有任务边界、优先级与依赖，不重排执行计划。",
                    "source_req_ids": [x for x in [str(getattr(task, "req_id", "") or "")] if x],
                }
            )

    plan_task_ids = {str(t["task_id"]) for t in plan_tasks}

    # ------------------------------------------------------------------
    # cross-module links: (1) real GDD interaction-matrix rules, (2) explicit
    # cross-module task dependencies (foundation / acceptance aggregated per pair)
    # ------------------------------------------------------------------
    cross_links: List[Dict[str, Any]] = []
    arbitration: List[Dict[str, Any]] = []
    seen_link_sig: set = set()

    def add_link(
        from_task: str,
        to_task: str,
        *,
        kind: str,
        hard: bool,
        symbols: Sequence[str],
        rationale: str,
    ) -> None:
        if len(cross_links) >= MAX_BACKFILL_LINKS:
            return
        from_module = task_to_module.get(from_task, "")
        to_module = task_to_module.get(to_task, "")
        if not from_module or not to_module or from_module == to_module:
            return
        sig = (from_task, to_task, kind)
        if sig in seen_link_sig:
            return
        seen_link_sig.add(sig)
        cross_links.append(
            {
                "link_id": f"XL-{len(cross_links) + 1:03d}",
                "from_task": from_task,
                "to_task": to_task,
                "from_module": from_module,
                "to_module": to_module,
                "kind": kind,
                "hard": bool(hard),
                "symbols": [str(s) for s in symbols if s][:8],
                "rationale": _clean_text(rationale, 320),
            }
        )

    by_req: Dict[str, str] = {}
    for tid, task in tasks_by_id.items():
        req_id = str(getattr(task, "req_id", "") or "")
        if req_id and req_id not in by_req:
            by_req[req_id] = tid
        if tid and tid not in by_req:
            by_req[tid] = tid

    # (1) GDD system interaction matrix -> arbitration links between owning modules.
    if bundle is not None:
        for rule in _interaction_rules(bundle):
            mapped = [by_req.get(ref) for ref in rule.get("pair", [])]
            if any(m is None for m in mapped):
                continue
            a, b = str(mapped[0]), str(mapped[1])
            ma, mb = task_to_module.get(a, ""), task_to_module.get(b, "")
            if not ma or not mb or ma == mb:
                continue
            trigger = str(rule.get("concurrent_trigger") or "")
            resolution = str(rule.get("resolution_rule") or "")
            symbols = sorted(set(_SYMBOL_RE.findall(trigger + " " + resolution)))[:8]
            rationale = f"并发触发：{trigger}" + (f"；裁决：{resolution}" if resolution else "")
            add_link(a, b, kind="arbitration", hard=False, symbols=symbols, rationale=rationale)
            arbitration.append(
                {
                    "participants": [a, b],
                    "module_ids": [ma, mb],
                    "constraint": _clean_text(resolution or trigger, 400),
                    "source": f"GDD 系统交互矩阵 #{int(rule.get('index', 0)) + 1}",
                }
            )

    # (2) explicit cross-module task dependencies (real graph edges only).
    # Aggregate the very common foundation (BOOTSTRAP -> product module) and
    # acceptance (module INTEG -> QA-FINAL) fan-in edges to one link per module pair.
    bootstrap_links: Dict[Tuple[str, str], Dict[str, Any]] = {}
    acceptance_links: Dict[str, Dict[str, Any]] = {}
    direct_links: List[Tuple[str, str, str]] = []
    for tid, task in tasks_by_id.items():
        tmid = task_to_module.get(tid, "")
        for dep in getattr(task, "depends_on", None) or []:
            dep = str(dep)
            if dep not in plan_task_ids or dep not in task_to_module:
                continue
            dmid = task_to_module.get(dep, "")
            if not dmid or not tmid or dmid == tmid:
                continue
            if dmid == BOOTSTRAP_MODULE_ID:
                rec = bootstrap_links.setdefault(
                    (dep, tmid),
                    {
                        "dep": dep,
                        "to_task": tid,
                        "to_key": _task_sort_key(task),
                        "from_module": dmid,
                        "to_module": tmid,
                        "count": 0,
                    },
                )
                # Representative target: the first task of the module in natural
                # (system -> narrative -> art -> audio -> integ) order.
                if _task_sort_key(task) < rec["to_key"]:
                    rec["to_task"] = tid
                    rec["to_key"] = _task_sort_key(task)
                rec["count"] += 1
            elif tmid == ACCEPTANCE_MODULE_ID:
                rec = acceptance_links.setdefault(
                    dep,
                    {
                        "dep": dep,
                        "to_task": tid,
                        "from_module": dmid,
                        "to_module": tmid,
                        "count": 0,
                    },
                )
                rec["count"] += 1
            else:
                direct_links.append((dep, tid, "dependency"))

    for rec in sorted(bootstrap_links.values(), key=lambda r: (r["from_module"], r["to_module"])):
        add_link(
            rec["dep"],
            rec["to_task"],
            kind="dependency",
            hard=True,
            symbols=[],
            rationale=(
                f"基础工程前置：{rec['dep']} 是 {rec['to_module']} 模块内 {rec['count']} 个任务的共同前置依赖"
                "（模块内其余同类依赖来自同一基座任务，聚合展示）。"
            ),
        )
    for rec in sorted(acceptance_links.values(), key=lambda r: (r["from_module"], r["dep"])):
        add_link(
            rec["dep"],
            rec["to_task"],
            kind="dependency",
            hard=True,
            symbols=[],
            rationale=(
                f"封版验收：{rec['to_task']} 依赖 {rec['from_module']} 模块的联调任务 {rec['dep']}，"
                "全部模块合流后才执行终验。"
            ),
        )
    for dep, tid, kind in sorted(direct_links):
        add_link(
            dep,
            tid,
            kind=kind,
            hard=True,
            symbols=[],
            rationale=f"显式依赖：{tid} 的 depends_on 声明了跨模块任务 {dep}。",
        )

    # XINTEG tasks (if any exist on a legacy session): show as session-side checkpoints only.
    xintegr_out: List[Dict[str, Any]] = []
    for task in xintegr_tasks:
        tid = str(getattr(task, "task_id", ""))
        triggers = [str(d) for d in (getattr(task, "depends_on", None) or []) if d]
        mods = sorted({task_to_module[d] for d in triggers if d in task_to_module})
        xintegr_out.append(
            {
                "node_id": tid,
                "task_id": tid,
                "title": str(getattr(task, "title", "") or tid),
                "module_ids": mods,
                "trigger_task_ids": triggers,
                "gdd_refs": [],
                "symbols": [],
                "checks": [],
                "rationale": "沿用既有 XINTEG 节点；回填不新增、不重排联调检查点。",
            }
        )

    plan: Dict[str, Any] = {
        "schema_version": ARCH_SCHEMA_VERSION,
        "source": BACKFILL_SOURCE,
        "backfill": True,
        "fallback_reason": None,
        "lead_pillars": list(getattr(getattr(bundle, "manifest", None), "lead_pillars", []) or []),
        "strategy_summary": (
            "旧项目架构回填（仅展示）：依据既有任务的 gdd_ref 归属、模块联调任务（INTEG）与 "
            "GDD 系统交互矩阵，还原“模块 → 小任务”及模块间交互/依赖关系；沿用既有任务与依赖，"
            "不重排执行计划，不参与 E1 分派、不减重。"
        ),
        "modules": modules,
        "tasks": plan_tasks,
        "cross_links": cross_links,
        "arbitration": arbitration,
        "xintegr": xintegr_out,
        "risks": [
            "旧项目回填仅用于架构可视化与模块联调关系说明；执行仍走既有 E1/E8 计划，任务依赖与状态不受影响。",
        ],
    }

    meta: Dict[str, Any] = {
        "schema_version": BACKFILL_META_SCHEMA,
        "mode": "backfill",
        "source": BACKFILL_SOURCE,
        "model": None,
        "provider": None,
        "backfill": True,
        "spec_version": str(getattr(session, "spec_version", "") or ""),
        "project_id": str(getattr(session, "project_id", "") or ""),
        "created_at": created_at,
        "attempts": 0,
        "repaired": False,
        "fallback_reason": None,
        "errors": [],
        "warnings": [],
        "task_count": len(plan_tasks),
        "module_count": len(modules),
        "cross_link_count": len(cross_links),
        "arbitration_count": len(arbitration),
    }
    meta["plan_hash"] = architecture_hash(plan)
    return ArchitecturePlanResult(plan=plan, meta=meta)
