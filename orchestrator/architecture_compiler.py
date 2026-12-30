"""Compile a validated architecture plan into the orchestrator task graph (v6).

The compiler only *refines* the deterministic baseline DAG:
- production tasks keep their IDs/kinds/gdd_ref/writable_paths/priorities;
  their ``depends_on`` may gain extra hard prerequisites from the plan and their
  ``guidance_notes`` receive substeps / acceptance focus / rationale;
- every ``XINTEG-*`` node becomes an orchestrator-side INTEG task (L2 only, never
  dispatched to the execution layer) that depends on its trigger tasks;
- ``QA-FINAL`` additionally waits for all XINTEG checkpoints.

No execution_plane imports. Pure function over TaskRecord copies.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Sequence, Set

from se_contracts.dag import validate_dag_acyclic
from se_contracts.hashing import stable_json_sha256
from se_contracts.integ_runtime_contract import TASK_ID as RUNTIME_INTEG_TASK_ID
from se_contracts.schemas import HandoffBundle, OrchestratorError, TaskKind, TaskRecord, TaskStatus

from orchestrator.architecture_planner import (
    ARCH_SCHEMA_VERSION,
    PRODUCTION_KINDS,
    XINTEG_PREFIX,
    _allowed_symbols,
    _looks_like_contract_symbol,
    _production_tasks,
    architecture_hash,
)

XINTEG_ESTIMATE_HOURS = 2.0
XINTEG_PRIORITY = "P1"


def xintegr_node_ids(plan: Dict[str, Any]) -> List[str]:
    return [str(x["node_id"]) for x in plan.get("xintegr", []) if x.get("node_id")]


def compile_architecture(
    bundle: HandoffBundle,
    baseline_graph: Dict[str, TaskRecord],
    plan: Dict[str, Any],
    *,
    engine_plugin_id: Optional[str] = None,
) -> Dict[str, TaskRecord]:
    """Return a new task graph (dict) compiled from baseline + architecture plan."""
    graph: Dict[str, TaskRecord] = {tid: t.model_copy(deep=True) for tid, t in baseline_graph.items()}
    prod_ids = {
        t.task_id for t in graph.values()
        if t.kind in PRODUCTION_KINDS and t.task_id != RUNTIME_INTEG_TASK_ID
    }
    plan_tasks = {t["task_id"]: t for t in plan.get("tasks", [])}
    missing_plan = sorted(prod_ids - set(plan_tasks))
    if missing_plan:
        raise OrchestratorError("ERR_ARCH_COMPILE", f"架构计划缺少生产任务: {missing_plan}")
    extra_plan = sorted(set(plan_tasks) - prod_ids)
    if extra_plan:
        raise OrchestratorError("ERR_ARCH_COMPILE", f"架构计划包含非生产任务: {extra_plan}")

    # 0) Pre-publish deterministic contract-symbol guard: reject undeclared / truncated
    # ST_/EVT_/IN_* symbols in cross_links and xintegr before freezing into the task graph.
    allowed_symbols = _allowed_symbols(bundle)
    if allowed_symbols:
        symbol_violations: List[Dict[str, Any]] = []
        for idx, link in enumerate(plan.get("cross_links") or []):
            if not isinstance(link, dict):
                continue
            lid = str(link.get("link_id") or f"cross_links[{idx}]")
            for raw_sym in link.get("symbols") or []:
                sym = str(raw_sym or "").strip()
                if not sym or sym in allowed_symbols:
                    continue
                if _looks_like_contract_symbol(sym):
                    cands = [k for k in sorted(allowed_symbols) if k.startswith(sym) and len(k) > len(sym)]
                    symbol_violations.append({"owner_id": lid, "kind": "cross_link", "symbol": sym, "candidates": cands[:6]})
        for idx, node in enumerate(plan.get("xintegr") or []):
            if not isinstance(node, dict):
                continue
            nid = str(node.get("node_id") or f"xintegr[{idx}]")
            for raw_sym in node.get("symbols") or []:
                sym = str(raw_sym or "").strip()
                if not sym or sym in allowed_symbols:
                    continue
                if _looks_like_contract_symbol(sym):
                    cands = [k for k in sorted(allowed_symbols) if k.startswith(sym) and len(k) > len(sym)]
                    symbol_violations.append({"owner_id": nid, "kind": "xintegr", "symbol": sym, "candidates": cands[:6]})
        if symbol_violations:
            summary = "；".join(
                f"{v['owner_id']}:{v['symbol']}"
                + (f"(疑似截断, 候选={','.join(v['candidates'])})" if v["candidates"] else "(未在交接契约声明)")
                for v in symbol_violations[:6]
            )
            raise OrchestratorError(
                "ERR_ARCH_COMPILE",
                f"架构计划发布前校验失败，包含未声明或疑似截断的契约符号：{summary}",
                {"violations": symbol_violations},
            )

    # 1) production tasks: hard deps + guidance notes
    for tid, entry in plan_tasks.items():
        task = graph[tid]
        deps = [str(d) for d in entry.get("depends_on", []) if str(d) in graph]
        if "TECH-001" in graph and tid != "TECH-001" and "TECH-001" not in deps:
            deps.insert(0, "TECH-001")
        task.depends_on = sorted(set(deps))
        notes: List[str] = [f"模块：{entry.get('module_id', '')}".strip()]
        for idx, step in enumerate(entry.get("substeps", []), start=1):
            notes.append(f"微步骤{idx}：{step}")
        for focus in entry.get("acceptance_focus", []):
            notes.append(f"验收重点：{focus}")
        if entry.get("rationale"):
            notes.append(f"任务意图：{entry['rationale']}")
        # keep any baseline notes first, then architecture guidance
        existing = [n for n in (task.guidance_notes or []) if n not in notes]
        task.guidance_notes = existing + notes

    # 2) XINTEG checkpoints -> L2-only INTEG tasks
    xids: List[str] = []
    for node in plan.get("xintegr", []):
        nid = str(node["node_id"])
        if not nid.startswith(XINTEG_PREFIX):
            raise OrchestratorError("ERR_ARCH_COMPILE", f"非法 XINTEG 节点 ID: {nid}")
        if nid in graph:
            raise OrchestratorError("ERR_ARCH_COMPILE", f"XINTEG 节点 ID 与既有任务冲突: {nid}")
        triggers = [str(t) for t in node.get("trigger_task_ids", [])]
        unknown = [t for t in triggers if t not in graph]
        if unknown:
            raise OrchestratorError("ERR_ARCH_COMPILE", f"XINTEG {nid} 触发任务未知: {unknown}")
        if not triggers:
            raise OrchestratorError("ERR_ARCH_COMPILE", f"XINTEG {nid} 缺少触发任务")
        checks = [str(c) for c in node.get("checks", [])]
        notes = [f"联调目标：{node.get('title', nid)}", f"参与模块：{', '.join(node.get('module_ids', []))}"]
        notes.extend(f"联调检查项{i}：{c}" for i, c in enumerate(checks, start=1))
        if node.get("rationale"):
            notes.append(f"联调理由：{node['rationale']}")
        task = TaskRecord(
            task_id=nid,
            title=str(node.get("title") or f"联调检查点 {nid}")[:120],
            kind=TaskKind.INTEG,
            dev_stage="DEV_STAGE_3",
            role="ROLE_TECH_LEAD",
            req_id=None,
            gdd_ref=None,
            priority=XINTEG_PRIORITY,
            reuse_group=None,
            depends_on=sorted(set(triggers)),
            state=TaskStatus.PENDING,
            estimate_hours=XINTEG_ESTIMATE_HOURS,
            writable_paths=[],
            scenario_paths=[],
            guidance_notes=notes,
        )
        graph[nid] = task
        xids.append(nid)

    # 3) QA-FINAL waits for all INTEG module tasks and all XINTEG checkpoints
    if "QA-FINAL" in graph:
        qa = graph["QA-FINAL"]
        qa.depends_on = sorted(set(qa.depends_on) | set(xids))

    # 4) validate task DAG and module-level hard-dependency DAG
    validate_dag_acyclic(list(graph.values()))
    _assert_group_acyclic(graph, plan)

    return graph


def _assert_group_acyclic(graph: Dict[str, TaskRecord], plan: Dict[str, Any]) -> None:
    modules = plan.get("modules", [])
    mod_ids = [m["module_id"] for m in modules]
    owner: Dict[str, str] = {}
    for m in modules:
        for tid in m.get("task_ids", []):
            owner[tid] = m["module_id"]
    adj: Dict[str, Set[str]] = {m: set() for m in mod_ids}
    for tid, mod in owner.items():
        task = graph.get(tid)
        if task is None:
            continue
        for dep in task.depends_on:
            dep_mod = owner.get(dep)
            if dep_mod and dep_mod != mod:
                adj[dep_mod].add(mod)
    WHITE, GRAY, BLACK = 0, 1, 2
    color = {m: WHITE for m in mod_ids}
    stack: List[str] = []

    def dfs(u: str) -> Optional[List[str]]:
        color[u] = GRAY
        stack.append(u)
        for v in sorted(adj.get(u, ())):
            if color.get(v) == GRAY:
                return stack[stack.index(v):] + [v]
            if color.get(v) == WHITE:
                found = dfs(v)
                if found:
                    return found
        stack.pop()
        color[u] = BLACK
        return None

    for m in sorted(mod_ids):
        if color[m] == WHITE:
            cyc = dfs(m)
            if cyc:
                raise OrchestratorError(
                    "ERR_ARCH_COMPILE",
                    "架构模块级硬依赖成环（任务 depends_on 提升后）: " + " -> ".join(cyc),
                )


def architecture_task_edges(plan: Dict[str, Any], graph: Dict[str, TaskRecord]) -> Dict[str, List[str]]:
    """Task-id -> depends_on for all compiled edges touching the plan's tasks/XINTEG."""
    touched: Set[str] = set()
    for t in plan.get("tasks", []):
        touched.add(t["task_id"])
    touched.update(xintegr_node_ids(plan))
    return {tid: sorted(graph[tid].depends_on) for tid in sorted(touched) if tid in graph}


def architecture_fingerprint(plan: Dict[str, Any]) -> str:
    return architecture_hash(plan)


def describe_execution_contract(plan: Dict[str, Any]) -> Dict[str, Any]:
    """Human/machine readable summary of what the execution layer receives (for reports/tests)."""
    return {
        "schema_version": ARCH_SCHEMA_VERSION,
        "modules": [
            {"module_id": m["module_id"], "title": m["title"], "gdd_ref": m["gdd_ref"], "task_ids": m["task_ids"]}
            for m in plan.get("modules", [])
        ],
        "task_count": len(plan.get("tasks", [])),
        "substep_counts": {t["task_id"]: len(t.get("substeps", [])) for t in plan.get("tasks", [])},
        "cross_link_count": len(plan.get("cross_links", [])),
        "xintegr_nodes": xintegr_node_ids(plan),
        "e1_contract": {
            "unchanged": ["manifest", "attachment", "task_contexts（已含 guidance_notes 微步骤）"],
            "added_top_level": ["architecture_directive", "quality_directives", "capabilities"],
        },
    }
