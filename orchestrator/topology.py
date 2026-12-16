"""Read-only visualization topology derived from L2 session, E1 plan and handoff lineage.

This module never mutates persisted state.  It projects the existing L2 DAG and
E1 execution-group plan into a single group/checkpoint/merge view:

    BOOTSTRAP group -> production module groups (parallel) -> INTEG-<gdd> -> QA-FINAL

Why a derived view instead of changing the E1 plan?
- L3's execution group plan intentionally covers only stage-2 production groups
  (BOOTSTRAP + TG-GDD-Mxx).  INTEG-<gdd> and QA-FINAL are L2 control-plane nodes:
  INTEG auto-completes when all production groups of its GDD module activate,
  and QA-FINAL runs in L2 after every INTEG succeeds.
- Enriching the persisted E1/E8 sidecar would change ``graph_sha256`` and risk the
  already-released evidence of existing projects.  A read-only projection keeps
  historical state intact while giving visualization the missing group graph.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any, Dict, Iterable, List, Optional, Tuple
import re

from se_contracts.schemas import HandoffBundle, SessionState, TaskStatus

PRODUCTION_KINDS = {"SYS", "NAR", "ART", "AUD"}
SCN_RE = re.compile(r"SCN-?(\d+)", re.IGNORECASE)
REG_RE = re.compile(r"REG-?(\d+)", re.IGNORECASE)

ROLE_ORDER = {
    "ROLE_TECH_LEAD": 0,
    "ROLE_SYS_DEV": 1,
    "ROLE_NARRATIVE": 2,
    "ROLE_ART_2D": 3,
    "ROLE_AUDIO": 4,
    "ROLE_QA_INTEG": 5,
}
KIND_ORDER = {"TECH": 0, "SYS": 1, "NAR": 2, "ART": 3, "AUD": 4, "INTEG": 5, "QA_FINAL": 6}
GROUP_STATUS_ZH = {
    "PENDING": "未派发",
    "DISPATCHED": "执行中",
    "TECH_ACCEPTED": "已验收待合入",
    "MILESTONE_ACTIVE": "里程碑已生效",
    "TECH_REJECTED": "验收退回",
    "REWORK_REQUESTED": "待返工",
}


def _enum_value(value: Any) -> Any:
    return getattr(value, "value", value)


def _task_snapshot(task: Any) -> Dict[str, Any]:
    return {
        "task_id": str(getattr(task, "task_id", "")),
        "title": str(getattr(task, "title", "") or ""),
        "kind": str(_enum_value(getattr(task, "kind", "")) or ""),
        "dev_stage": str(getattr(task, "dev_stage", "") or ""),
        "role": str(getattr(task, "role", "") or ""),
        "req_id": getattr(task, "req_id", None),
        "gdd_ref": getattr(task, "gdd_ref", None),
        "priority": str(getattr(task, "priority", "") or ""),
        "reuse_group": getattr(task, "reuse_group", None),
        "depends_on": list(getattr(task, "depends_on", []) or []),
        "state": str(_enum_value(getattr(task, "state", "PENDING")) or "PENDING"),
        "estimate_hours": float(getattr(task, "estimate_hours", 0.0) or 0.0),
        "on_main_critical_path": bool(getattr(task, "on_main_critical_path", False)),
        "is_critical": bool(getattr(task, "is_critical", False)),
        "delta_tag": getattr(task, "delta_tag", None),
        "attempts_failed": int(getattr(task, "attempts_failed", 0) or 0),
        "skip": {
            "waiver": getattr(getattr(task, "skip", None), "waiver", None),
            "reason": str(getattr(getattr(task, "skip", None), "reason", "") or ""),
        },
    }


def _normalize_scene(raw: str) -> str:
    m = SCN_RE.search(raw or "")
    return f"SCN-{int(m.group(1)):03d}" if m else ""


def _normalize_region(raw: str) -> str:
    m = REG_RE.search(raw or "")
    return f"REG-{int(m.group(1)):02d}" if m else ""


def _build_requirement_meta(bundle: Optional[HandoffBundle]) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Any], List[Dict[str, Any]]]:
    """Collect compact per-requirement lineage metadata and GDD module metadata."""
    req_meta: Dict[str, Dict[str, Any]] = {}
    gdd_meta: Dict[str, Dict[str, Any]] = {}
    interactions: List[Dict[str, Any]] = []
    if bundle is None:
        return req_meta, gdd_meta, interactions

    gdd_index = getattr(bundle, "gdd_index", None)
    for mod in getattr(gdd_index, "modules", []) or []:
        gid = str(getattr(mod, "gdd_id", "") or "")
        if not gid:
            continue
        gdd_meta[gid] = {
            "module_id": gid,
            "title": str(getattr(mod, "title", "") or ""),
            "priority": str(getattr(mod, "priority", "") or ""),
            "focus_tier": getattr(mod, "focus_tier", None),
            "pillar_origin": getattr(mod, "pillar_origin", None),
            "anchor_heading": str(getattr(mod, "anchor_heading", "") or ""),
            "summary": str(getattr(mod, "summary", "") or "")[:240],
        }

    for discipline, attr in (
        ("system", "system_requirements"),
        ("narrative", "narrative_requirements"),
        ("art", "art_requirements"),
        ("audio", "audio_requirements"),
    ):
        requirements = getattr(bundle, attr, None)
        for item in getattr(requirements, "stage_deliverables", []) or []:
            rid = str(getattr(item, "req_id", "") or "")
            if not rid:
                continue
            tree_path = getattr(item, "tree_path", None)
            state_ids = list(getattr(item, "linked_state_ids", []) or [])
            events = list(getattr(item, "trigger_event_ids", []) or [])
            if discipline == "system":
                state_ids = [getattr(s, "id", str(s)) for s in (getattr(item, "exposed_state_ids", []) or [])]
                events = [getattr(e, "id", str(e)) for e in (getattr(item, "emitted_event_ids", []) or [])]
            req_meta[rid] = {
                "req_id": rid,
                "discipline": discipline,
                "title": str(getattr(item, "title", "") or ""),
                "tree_path": tree_path,
                "linked_gdd_ref": getattr(item, "linked_gdd_ref", None),
                "priority": str(getattr(item, "priority", "") or ""),
                "reuse_group": getattr(item, "reuse_group", None) if discipline == "art" else None,
                "size_hint": getattr(item, "size_hint", None),
                "linked_state_ids": state_ids[:24],
                "trigger_event_ids": events[:24],
                "canon_refs": list(getattr(item, "canon_refs", []) or [])[:12],
                "acceptance_criteria_count": len(getattr(item, "acceptance_criteria", []) or []),
            }

    sys_reqs = getattr(getattr(bundle, "system_requirements", None), "stage_deliverables", []) or []
    req_to_gdd = {
        str(getattr(item, "req_id", "") or ""): getattr(item, "linked_gdd_ref", None) for item in sys_reqs
    }
    matrix = getattr(getattr(bundle, "system_requirements", None), "system_interaction_matrix", []) or []
    for rule in matrix:
        pair = list(getattr(rule, "pair", []) or [])
        modules = sorted({str(req_to_gdd.get(tid) or "") for tid in pair if req_to_gdd.get(tid)})
        interactions.append(
            {
                "pair": pair,
                "modules": modules,
                "cross_module": len(modules) > 1,
                "concurrent_trigger": str(getattr(rule, "concurrent_trigger", "") or "")[:240],
                "resolution_rule": str(getattr(rule, "resolution_rule", "") or "")[:240],
            }
        )
    return req_meta, gdd_meta, interactions


def build_project_topology(
    session: SessionState,
    bundle: Optional[HandoffBundle],
    overview: Dict[str, Any],
) -> Dict[str, Any]:
    """Build a read-only group/checkpoint/merge/QA topology for visualization."""
    tasks = {tid: _task_snapshot(t) for tid, t in (getattr(session, "tasks", {}) or {}).items()}
    req_meta, gdd_meta, interactions = _build_requirement_meta(bundle)
    plan = (overview or {}).get("plan") or {}
    plan_groups: Dict[str, Dict[str, Any]] = dict(plan.get("groups") or {})
    dispatched: Dict[str, Dict[str, Any]] = dict((overview or {}).get("dispatched") or {})

    # ------------------------------------------------------------------
    # 1. Group ownership (E1 plan authoritative, session DAG fallback)
    # ------------------------------------------------------------------
    group_entries: Dict[str, Dict[str, Any]] = {}
    for key, raw in plan_groups.items():
        entry = dict(raw or {})
        gid = str(entry.get("group_id") or key)
        entry["group_id"] = gid
        kind = str(entry.get("group_kind") or "")
        if not kind:
            kind = "bootstrap" if entry.get("gdd_ref") == "BOOTSTRAP" else "production"
        entry["group_kind"] = kind
        entry["gdd_ref"] = entry.get("gdd_ref") or ("BOOTSTRAP" if kind == "bootstrap" else "")
        task_ids = [str(t) for t in (entry.get("task_ids") or [])]
        if not task_ids:
            task_ids = sorted((entry.get("item_policies") or {}).keys())
        entry["task_ids"] = task_ids
        group_entries[gid] = entry

    owner: Dict[str, str] = {}
    for gid, entry in group_entries.items():
        for tid in entry["task_ids"]:
            owner[tid] = gid

    # Fallback grouping for tasks missing from the E1 plan (e.g. partial templates
    # or pre-G1 sessions) so visualization still shows hierarchy.
    boot_gid = next((gid for gid, e in group_entries.items() if e.get("group_kind") == "bootstrap"), None)
    for tid, t in sorted(tasks.items()):
        if tid in owner:
            continue
        kind = t["kind"]
        if kind in PRODUCTION_KINDS and t.get("gdd_ref"):
            gid = f"TG-{t['gdd_ref']}"
            if gid not in group_entries:
                group_entries[gid] = {
                    "group_id": gid,
                    "group_kind": "production",
                    "gdd_ref": t["gdd_ref"],
                    "task_ids": [],
                    "depends_on": [],
                    "item_policies": {},
                    "derived_fallback": True,
                }
            group_entries[gid]["task_ids"].append(tid)
            owner[tid] = gid
        elif kind == "TECH":
            gid = boot_gid or "TG-BOOTSTRAP-TECH"
            if gid not in group_entries:
                group_entries[gid] = {
                    "group_id": gid,
                    "group_kind": "bootstrap",
                    "gdd_ref": "BOOTSTRAP",
                    "task_ids": [],
                    "depends_on": [],
                    "item_policies": {},
                    "derived_fallback": True,
                }
                boot_gid = gid
            group_entries[gid]["task_ids"].append(tid)
            owner[tid] = gid

    for entry in group_entries.values():
        entry["task_ids"] = sorted(set(entry["task_ids"]))

    # Integration and QA nodes come from the L2 DAG (not part of L3 group plan).
    integ_tasks = {
        tid: t
        for tid, t in tasks.items()
        if t["kind"] == "INTEG" or tid.startswith("INTEG-")
    }
    qa_tasks = {
        tid: t
        for tid, t in tasks.items()
        if t["kind"] == "QA_FINAL" or tid == "QA-FINAL"
    }

    # Group dependency union: E1 plan depends_on + intra-DAG cross-group edges.
    for gid, entry in group_entries.items():
        deps = {str(d) for d in (entry.get("depends_on") or []) if str(d) in group_entries and str(d) != gid}
        for tid in entry["task_ids"]:
            t = tasks.get(tid)
            if not t:
                continue
            for dep in t["depends_on"]:
                dep_owner = owner.get(dep)
                if dep_owner and dep_owner != gid:
                    deps.add(dep_owner)
        # SessionState.edges is canonical [upstream, downstream]; include in case a
        # task's depends_on was edited but edges were not yet refreshed.
        for edge in getattr(session, "edges", []) or []:
            if len(edge) != 2:
                continue
            up, down = str(edge[0]), str(edge[1])
            if down in entry["task_ids"]:
                dep_owner = owner.get(up)
                if dep_owner and dep_owner != gid:
                    deps.add(dep_owner)
        entry["depends_on"] = sorted(deps)

    # ------------------------------------------------------------------
    # 2. Build group records with tasks, landing, reuse, checkpoints
    # ------------------------------------------------------------------
    groups_out: List[Dict[str, Any]] = []
    module_groups: Dict[str, List[str]] = defaultdict(list)
    for gid, entry in sorted(
        group_entries.items(),
        key=lambda kv: (0 if kv[1].get("group_kind") == "bootstrap" else 1, str(kv[1].get("gdd_ref") or ""), kv[0]),
    ):
        kind = entry.get("group_kind") or "production"
        module_id = str(entry.get("gdd_ref") or ("BOOTSTRAP" if kind == "bootstrap" else gid))
        module_groups[module_id].append(gid)
        policies = entry.get("item_policies") or {}
        task_ids = [tid for tid in entry["task_ids"] if tid in tasks]
        missing_ids = [tid for tid in entry["task_ids"] if tid not in tasks]
        has_sys = any(tasks[tid]["kind"] == "SYS" for tid in task_ids)
        task_rows: List[Dict[str, Any]] = []
        for tid in task_ids:
            t = tasks[tid]
            policy = policies.get(tid) or {}
            landing = policy.get("landing") == "required"
            if "landing" not in policy:
                # Fallback mirrors e1_planner/plan.py rule: narrative in a module
                # with a SYS deliverable requires runtime landing.
                landing = has_sys and t["kind"] == "NAR"
            meta = req_meta.get(t["req_id"] or tid) or {}
            row = {
                **t,
                "landing": bool(landing),
                "landing_item_id": f"SYS-LND-{tid}" if landing else None,
                "intra_depends_on": list(policy.get("depends_on") or []) if policy else [],
                "write_scope": list(policy.get("write_scope") or []),
                "lineage": meta or None,
            }
            task_rows.append(row)
        for tid in missing_ids:
            task_rows.append(
                {
                    "task_id": tid,
                    "title": tid,
                    "kind": "",
                    "role": "",
                    "state": "MISSING",
                    "depends_on": [],
                    "landing": False,
                    "landing_item_id": None,
                    "intra_depends_on": [],
                    "lineage": None,
                }
            )
        task_rows.sort(
            key=lambda r: (
                ROLE_ORDER.get(r.get("role", ""), 9),
                KIND_ORDER.get(r.get("kind", ""), 9),
                r.get("task_id", ""),
            )
        )
        state_counts: Dict[str, int] = defaultdict(int)
        role_counts: Dict[str, int] = defaultdict(int)
        for row in task_rows:
            state_counts[row["state"]] += 1
            if row.get("role"):
                role_counts[row["role"]] += 1
        done = sum(
            1
            for row in task_rows
            if row["state"] == "SUCCEEDED" or row.get("skip", {}).get("waiver") is True
        )
        total = len(task_rows)
        progress_pct = round(done * 100.0 / total, 1) if total else 0.0
        rec = dispatched.get(gid) or {}
        status = str(rec.get("status") or "PENDING")
        checkpoint = str(entry.get("checkpoint") or (f"{gid}-M0" if kind == "bootstrap" else f"{gid}-M1"))
        meta_mod = gdd_meta.get(module_id) or {}
        integ_task = integ_tasks.get(f"INTEG-{module_id}")
        module_title = (
            meta_mod.get("title")
            or (integ_task["title"].split("· 模块联调")[0].strip() if integ_task else "")
            or ("基础工程技术定型" if kind == "bootstrap" else module_id or gid)
        )
        # Aggregate scene/region lineage from task requirement metadata.
        tree_paths = sorted({r["lineage"]["tree_path"] for r in task_rows if r.get("lineage") and r["lineage"].get("tree_path")})
        scenes = sorted({_normalize_scene(p) for p in tree_paths if _normalize_scene(p)})
        regions = sorted({_normalize_region(p) for p in tree_paths if _normalize_region(p)})
        landings = [
            {
                "task_id": r["task_id"],
                "landing_item_id": r["landing_item_id"],
                "title": r["title"],
                "state": r["state"],
                "depends_on": [tid for tid in task_ids if tasks[tid]["kind"] == "SYS"] + [r["task_id"]],
            }
            for r in task_rows
            if r.get("landing")
        ]
        reuse_groups = sorted(
            {str(x) for x in (entry.get("reuse_groups") or []) if x}
            | {r["reuse_group"] for r in task_rows if r.get("reuse_group")}
        )
        groups_out.append(
            {
                "group_id": gid,
                "group_kind": kind,
                "module_id": module_id,
                "module_title": module_title,
                "title": module_title,
                "gdd_ref": module_id,
                "checkpoint": checkpoint,
                "checkpoint_label": "基础工程里程碑" if kind == "bootstrap" else "模块生产检查点",
                "depends_on": entry["depends_on"],
                "status": status,
                "status_label": GROUP_STATUS_ZH.get(status, status),
                "dispatched": {
                    "status": rec.get("status"),
                    "dispatched_at": rec.get("dispatched_at"),
                    "activated_at": rec.get("activated_at"),
                    "approved_by": rec.get("approved_by"),
                    "candidate_commit": rec.get("candidate_commit"),
                    "authorization_id": rec.get("authorization_id"),
                }
                if rec
                else None,
                "task_ids": [r["task_id"] for r in task_rows],
                "task_count": total,
                "done_count": done,
                "progress_pct": progress_pct,
                "state_counts": dict(sorted(state_counts.items())),
                "role_counts": dict(sorted(role_counts.items(), key=lambda kv: ROLE_ORDER.get(kv[0], 9))),
                "disciplines_present": list(entry.get("disciplines_present") or sorted(role_counts.keys())),
                "tasks": task_rows,
                "landings": landings,
                "landing_count": len(landings),
                "reuse_groups": reuse_groups,
                "business_milestones": list(entry.get("business_milestones") or []),
                "integration_id": integ_task["task_id"] if integ_task else None,
                "lineage": {
                    "requirement_count": sum(1 for r in task_rows if r.get("lineage")),
                    "tree_paths": tree_paths,
                    "scenes": scenes,
                    "regions": regions,
                    "scene_count": len(scenes),
                },
                "derived_fallback": bool(entry.get("derived_fallback")),
            }
        )

    # ------------------------------------------------------------------
    # 3. Module metadata, integration nodes, QA nodes
    # ------------------------------------------------------------------
    interactions_by_module: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for rule in interactions:
        if not rule.get("cross_module"):
            continue
        for mod in rule.get("modules", []):
            others = [m for m in rule.get("modules", []) if m != mod]
            interactions_by_module[mod].append(
                {
                    "pair": rule["pair"],
                    "other_modules": others,
                    "summary": rule.get("resolution_rule", ""),
                }
            )

    modules_out: List[Dict[str, Any]] = []
    seen_modules: List[str] = []
    for gid, entry in sorted(
        group_entries.items(),
        key=lambda kv: (0 if kv[1].get("group_kind") == "bootstrap" else 1, str(kv[1].get("gdd_ref") or ""), kv[0]),
    ):
        module_id = str(entry.get("gdd_ref") or ("BOOTSTRAP" if entry.get("group_kind") == "bootstrap" else entry["group_id"]))
        if module_id in seen_modules:
            continue
        seen_modules.append(module_id)
        meta_mod = dict(gdd_meta.get(module_id) or {})
        mod_groups = module_groups.get(module_id, [])
        mod_group_rows = [g for g in groups_out if g["group_id"] in mod_groups]
        integ_task = integ_tasks.get(f"INTEG-{module_id}")
        tree_paths = sorted({p for g in mod_group_rows for p in g["lineage"]["tree_paths"]})
        modules_out.append(
            {
                "module_id": module_id,
                "title": meta_mod.get("title")
                or (mod_group_rows[0]["module_title"] if mod_group_rows else module_id),
                "priority": meta_mod.get("priority") or (mod_group_rows[0]["tasks"][0]["priority"] if mod_group_rows and mod_group_rows[0]["tasks"] else ""),
                "focus_tier": meta_mod.get("focus_tier"),
                "pillar_origin": meta_mod.get("pillar_origin"),
                "summary": meta_mod.get("summary") or "",
                "group_ids": mod_groups,
                "checkpoints": [g["checkpoint"] for g in mod_group_rows],
                "integration_id": integ_task["task_id"] if integ_task else None,
                "requirement_count": sum(g["lineage"]["requirement_count"] for g in mod_group_rows),
                "tree_paths": tree_paths,
                "scenes": sorted({_normalize_scene(p) for p in tree_paths if _normalize_scene(p)}),
                "regions": sorted({_normalize_region(p) for p in tree_paths if _normalize_region(p)}),
                "landing_count": sum(g["landing_count"] for g in mod_group_rows),
                "reuse_groups": sorted({rg for g in mod_group_rows for rg in g["reuse_groups"]}),
                "interactions": interactions_by_module.get(module_id, []),
            }
        )
    module_map = {m["module_id"]: m for m in modules_out}

    integrations_out: List[Dict[str, Any]] = []
    for tid, t in sorted(integ_tasks.items()):
        module_id = str(t.get("gdd_ref") or (tid[len("INTEG-") :] if tid.startswith("INTEG-") else ""))
        waiting_groups = sorted({owner[d] for d in t["depends_on"] if d in owner})
        if not waiting_groups:
            waiting_groups = sorted(module_groups.get(module_id, []))
        mod = module_map.get(module_id) or {}
        deps_in_module = [d for d in t["depends_on"] if d in owner]
        done_up = sum(1 for d in deps_in_module if tasks.get(d, {}).get("state") == "SUCCEEDED")
        integrations_out.append(
            {
                "task_id": tid,
                "title": t["title"],
                "module_id": module_id,
                "module_title": mod.get("title") or module_id,
                **{k: t[k] for k in ("kind", "dev_stage", "role", "state", "priority", "depends_on", "is_critical", "on_main_critical_path")},
                "waiting_groups": waiting_groups,
                "module_checkpoints": [g["checkpoint"] for g in groups_out if g["group_id"] in waiting_groups],
                "checkpoint_chain": [g["checkpoint"] for g in groups_out if g["group_id"] in waiting_groups] + [tid],
                "upstream_task_count": len(deps_in_module),
                "upstream_done_count": done_up,
                "external_depends_on": [d for d in t["depends_on"] if d not in owner],
                "status": t["state"],
            }
        )
    integ_map = {i["task_id"]: i for i in integrations_out}

    qa_out: List[Dict[str, Any]] = []
    for tid, t in sorted(qa_tasks.items()):
        waiting_integ = [d for d in t["depends_on"] if d in integ_map]
        waiting_groups = [d for d in t["depends_on"] if d in owner]
        all_integ = sorted(integ_map.keys())
        done_integ = sum(1 for d in all_integ if tasks.get(d, {}).get("state") == "SUCCEEDED")
        qa_out.append(
            {
                "task_id": tid,
                "title": t["title"],
                **{k: t[k] for k in ("kind", "dev_stage", "role", "state", "priority", "depends_on", "on_main_critical_path")},
                "waiting_integrations": waiting_integ or all_integ,
                "waiting_groups": waiting_groups,
                "integration_count": len(all_integ),
                "integration_done_count": done_integ,
                "checkpoint": tid,
                "checkpoint_label": "终验封版检查点",
            }
        )
    qa_map = {q["task_id"]: q for q in qa_out}

    # ------------------------------------------------------------------
    # 4. Edges + critical path mapping
    # ------------------------------------------------------------------
    edges: List[Dict[str, Any]] = []
    edge_seen: set[Tuple[str, str, str]] = set()

    def add_edge(src: str, dst: str, kind: str, label: str) -> None:
        if not src or not dst or src == dst:
            return
        key = (src, dst, kind)
        if key in edge_seen:
            return
        edge_seen.add(key)
        edges.append({"from": src, "to": dst, "kind": kind, "label": label, "critical": False})

    group_by_id = {g["group_id"]: g for g in groups_out}
    for g in groups_out:
        for dep in g["depends_on"]:
            dep_row = group_by_id.get(dep)
            cp = dep_row["checkpoint"] if dep_row else dep
            add_edge(
                dep,
                g["group_id"],
                "dependency",
                f"组前置：{dep} 检查点 {cp} 生效后解锁 {g['group_id']}",
            )
    for integ in integrations_out:
        for gid in integ["waiting_groups"]:
            g = group_by_id.get(gid)
            label = f"{gid} 任务汇入模块联调节点 {integ['task_id']}"
            if g:
                label += f"（检查点 {g['checkpoint']} → {integ['task_id']}）"
            add_edge(gid, integ["task_id"], "merge", label)
        for ext in integ.get("external_depends_on", []):
            add_edge(ext, integ["task_id"], "merge", f"外部任务 {ext} 汇入 {integ['task_id']}")
    for qa in qa_out:
        for integ in qa["waiting_integrations"]:
            add_edge(integ, qa["task_id"], "qa", f"模块联调 {integ} 通过 → 进入终验 {qa['task_id']}")
        for gid in qa["waiting_groups"]:
            add_edge(gid, qa["task_id"], "qa", f"{gid} → 终验 {qa['task_id']}")

    node_for_task: Dict[str, str] = {}
    for tid in tasks:
        if tid in owner:
            node_for_task[tid] = owner[tid]
        elif tid in integ_map:
            node_for_task[tid] = tid
        elif tid in qa_map:
            node_for_task[tid] = tid

    main_path = list(getattr(getattr(session, "cpm", None), "main_path", []) or [])
    critical_pairs: set[Tuple[str, str]] = set()
    critical_nodes: List[str] = []
    for tid in main_path:
        node = node_for_task.get(tid)
        if node and node not in critical_nodes:
            critical_nodes.append(node)
    for a, b in zip(main_path, main_path[1:]):
        na, nb = node_for_task.get(a), node_for_task.get(b)
        if na and nb and na != nb:
            critical_pairs.add((na, nb))
    for e in edges:
        if (e["from"], e["to"]) in critical_pairs:
            e["critical"] = True
    critical_edges = [e for e in edges if e["critical"]]

    # ------------------------------------------------------------------
    # 5. Summary / insight
    # ------------------------------------------------------------------
    prod_groups = [g for g in groups_out if g["group_kind"] != "bootstrap"]
    boot_groups = [g for g in groups_out if g["group_kind"] == "bootstrap"]
    boot_ids = {g["group_id"] for g in boot_groups}
    prod_ids = {g["group_id"] for g in prod_groups}
    parallel_groups = [g["group_id"] for g in prod_groups if set(g["depends_on"]) <= boot_ids]
    bootstrap_unlock_edges = [
        e for e in edges if e["kind"] == "dependency" and e["from"] in boot_ids and e["to"] in prod_ids
    ]
    inter_group_edges = [
        e for e in edges if e["kind"] == "dependency" and not (e["from"] in boot_ids and e["to"] in prod_ids)
    ]
    landing_count = sum(g["landing_count"] for g in groups_out)
    checkpoint_count = len({g["checkpoint"] for g in groups_out})
    project_state = str(_enum_value(getattr(session, "project_state", "")) or "")
    if prod_groups:
        if len(parallel_groups) == len(prod_groups):
            fanout_text = f"{len(prod_groups)} 个模块组在基础工程完成后并行扇出（模块组之间无串行依赖）"
        else:
            fanout_text = f"{len(prod_groups)} 个模块组中 {len(parallel_groups)} 个在基础工程后并行，其余存在跨组前置依赖"
        insight = (
            f"{fanout_text}；每组任务汇入各自的模块联调节点（INTEG-GDD-*），"
            f"全部联调完成后汇聚到 {', '.join(q['task_id'] for q in qa_out) or 'QA-FINAL'} 终验。"
            f"当前结构是「基础工程 → 模块组并行 → 模块联调 → 全域终验」，并非无序平铺。"
        )
        if inter_group_edges:
            insight += f" 另检测到 {len(inter_group_edges)} 条跨组依赖边。"
    else:
        insight = "当前项目尚未生成生产组，基础工程完成后将按 GDD 模块分组派发。"
    if landing_count:
        insight += f" 其中 {landing_count} 个叙事需求带内容落地项（执行层派生 SYS-LND-*）。"
    if interactions:
        cross_count = sum(1 for x in interactions if x.get("cross_module"))
        insight += f" 需求层另有 {len(interactions)} 条系统并发交互约定（{cross_count} 条跨模块），属于软约定而非硬依赖。"

    summary = {
        "group_count": len(groups_out),
        "production_group_count": len(prod_groups),
        "bootstrap_group_count": len(boot_groups),
        "module_count": len([m for m in modules_out if m["module_id"] != "BOOTSTRAP"]),
        "integration_count": len(integrations_out),
        "qa_count": len(qa_out),
        "task_count": len(tasks),
        "landing_count": landing_count,
        "checkpoint_count": checkpoint_count,
        "reuse_group_count": len({rg for g in groups_out for rg in g["reuse_groups"]}),
        "edge_count": len(edges),
        "session_edge_count": len(getattr(session, "edges", []) or []),
        "bootstrap_unlock_count": len(bootstrap_unlock_edges),
        "inter_group_dependency_count": len(inter_group_edges),
        "parallel_group_ids": parallel_groups,
        "parallel_module_count": len(parallel_groups),
        "integration_rule_count": len(interactions),
        "cross_module_interaction_count": sum(1 for x in interactions if x.get("cross_module")),
        "project_state": project_state,
        "insight": insight,
    }

    return {
        "schema_version": "project-topology/v1",
        "project_id": str(getattr(session, "project_id", "") or ""),
        "spec_version": str(getattr(session, "spec_version", "") or ""),
        "project_state": project_state,
        "generated_from": "read_only_derived",
        "summary": summary,
        "groups": groups_out,
        "modules": modules_out,
        "integrations": integrations_out,
        "qa_nodes": qa_out,
        "edges": edges,
        "critical_path": {
            "main_path": main_path,
            "nodes": critical_nodes,
            "edges": [[e["from"], e["to"]] for e in critical_edges],
        },
        "lineage": {
            "requirement_count": len(req_meta),
            "interactions": interactions,
        },
        "source": {
            "plan_revision_seq": plan.get("revision_seq"),
            "plan_graph_sha256": plan.get("graph_sha256"),
            "dispatched_count": len(dispatched),
        },
    }
