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
import ast
import re

from se_contracts.schemas import HandoffBundle, SessionState, TaskStatus
from orchestrator.pilot_profile import evaluate_pilot_gate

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
        "decision_kind": str(_enum_value(getattr(task, "decision_kind", None)) or "") or None,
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


ARCH_VIEW_SCHEMA = "arch-view/v1"
QUALITY_TIERS = ("Q3", "Q2", "Q1", "Q0")
QUALITY_TIER_ZH = {
    "Q3": "完整交付",
    "Q2": "轻度减重",
    "Q1": "大幅减重",
    "Q0": "延后/裁剪",
}
TASK_STATE_ZH = {
    "PENDING": "未开始",
    "READY": "待执行",
    "RUNNING": "制作中",
    "WAITING_VERIFY": "审核中",
    "WAITING_DECISION": "待你确认",
    "SUCCEEDED": "已完成",
    "FAILED": "需重做",
    "BLOCKED": "受阻",
    "SKIPPED": "已跳过",
    "MISSING": "未生成",
    "CANCELLED": "已取消",
    "PAUSED": "已暂停",
    "DONE": "已完成",
    "ACTIVE": "进行中",
    "PARTIAL": "部分完成",
    "EMPTY": "无任务",
}
MODULE_STATE_ZH = {
    "DONE": "已完成",
    "ACTIVE": "进行中",
    "PARTIAL": "部分完成",
    "PENDING": "未开始",
    "EMPTY": "无任务",
}
LINK_STATUS_ZH = {
    "satisfied": "已满足",
    "pending": "待联调",
    "blocked": "受阻",
    "unknown": "未知",
}
PROPOSAL_STATUS_ZH = {
    "pending": "待审批",
    "approved": "已批准",
    "rejected": "已驳回",
    "superseded": "已失效",
}
IN_FLIGHT_TASK_STATES = {"RUNNING", "WAITING_VERIFY", "WAITING_DECISION"}
ACTIVE_GROUP_STATUSES = {"DISPATCHED", "TECH_ACCEPTED", "MILESTONE_ACTIVE"}
FAILED_TASK_STATES = {"FAILED", "BLOCKED"}


def _as_list(value: Any) -> List[Any]:
    """Tolerate missing / scalar values coming from legacy or partially written plans."""
    if isinstance(value, (list, tuple)):
        return list(value)
    return []


def _as_str_list(value: Any) -> List[str]:
    out: List[str] = []
    for item in _as_list(value):
        text = str(item) if item is not None else ""
        if text:
            out.append(text)
    return out


def _format_risk_item(item: Any) -> str:
    if isinstance(item, str):
        raw = item.strip()
        if not raw:
            return ""
        if raw.startswith("{") and raw.endswith("}"):
            try:
                parsed = ast.literal_eval(raw)
                if isinstance(parsed, dict):
                    item = parsed
                else:
                    return raw
            except (ValueError, SyntaxError):
                return raw
        else:
            return raw
    if isinstance(item, dict):
        summary = str(
            item.get("summary")
            or item.get("risk")
            or item.get("title")
            or item.get("description")
            or item.get("detail")
            or item.get("text")
            or ""
        ).strip()
        mitigation = str(
            item.get("mitigation")
            or item.get("action")
            or item.get("workaround")
            or item.get("resolution")
            or ""
        ).strip()
        if summary and mitigation:
            return f"{summary}（缓解：{mitigation}）"
        if summary:
            return summary
        if mitigation:
            return f"缓解：{mitigation}"
        parts = [f"{k}: {v}" for k, v in item.items() if v is not None and str(v).strip()]
        return " · ".join(parts)
    return str(item).strip() if item is not None else ""


def _format_risks_list(value: Any) -> List[str]:
    out: List[str] = []
    for item in _as_list(value):
        text = _format_risk_item(item)
        if text:
            out.append(text)
    return out


def _normalize_quality_tier(value: Any) -> str:
    tier = str(value or "Q3").strip().upper()
    return tier if tier in QUALITY_TIERS else "Q3"


def _arch_task_is_done(task: Optional[Dict[str, Any]]) -> bool:
    if not task:
        return False
    if str(task.get("state") or "") == "SUCCEEDED":
        return True
    skip = task.get("skip")
    return str(task.get("state") or "") == "SKIPPED" and isinstance(skip, dict) and skip.get("waiver") is True


def _arch_task_is_failed(task: Optional[Dict[str, Any]]) -> bool:
    return bool(task) and str(task.get("state") or "") in FAILED_TASK_STATES


def _build_descoping_projection(
    descoping: Any,
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Dict[str, Any]], Dict[str, Any]]:
    """Project descoping state (tiers + proposals) defensively; never mutates input."""
    desc = descoping if isinstance(descoping, dict) else {}
    tiers_map: Dict[str, Dict[str, Any]] = {}
    raw_tiers = desc.get("tiers")
    if isinstance(raw_tiers, dict):
        for raw_tid, meta in raw_tiers.items():
            tid = str(raw_tid or "")
            if not tid:
                continue
            if isinstance(meta, dict):
                tier = _normalize_quality_tier(meta.get("tier"))
                tiers_map[tid] = {
                    "tier": tier,
                    "from": meta.get("from"),
                    "authorization": meta.get("authorization"),
                    "hours_factor": meta.get("hours_factor"),
                }
            else:
                tiers_map[tid] = {
                    "tier": _normalize_quality_tier(meta),
                    "from": None,
                    "authorization": None,
                    "hours_factor": None,
                }

    proposals_out: List[Dict[str, Any]] = []
    for idx, raw in enumerate(_as_list(desc.get("proposals"))):
        if not isinstance(raw, dict):
            continue
        row = dict(raw)
        status = str(row.get("status") or "pending").strip().lower()
        if status not in PROPOSAL_STATUS_ZH:
            status = "pending"
        changes_out: List[Dict[str, Any]] = []
        for raw_change in _as_list(row.get("changes")):
            if not isinstance(raw_change, dict):
                continue
            change = dict(raw_change)
            change["task_id"] = str(change.get("task_id") or "")
            change["from_tier"] = _normalize_quality_tier(change.get("from_tier"))
            change["to_tier"] = _normalize_quality_tier(change.get("to_tier"))
            changes_out.append(change)
        row["proposal_id"] = str(row.get("proposal_id") or f"PROP-{idx + 1:03d}")
        row["status"] = status
        row["status_zh"] = PROPOSAL_STATUS_ZH[status]
        row["changes"] = changes_out
        row["task_ids"] = sorted({c["task_id"] for c in changes_out if c.get("task_id")})
        row["change_count"] = len(changes_out)
        proposals_out.append(row)

    # Fallback: when the tier table is missing/incomplete, approved proposals still
    # mark their target tasks as descoped so badges never contradict the audit trail.
    for proposal in proposals_out:
        if proposal["status"] != "approved":
            continue
        decision = proposal.get("decision") if isinstance(proposal.get("decision"), dict) else {}
        approved_tids = set(_as_str_list(decision.get("approved_task_ids"))) if decision.get("approved_task_ids") is not None else None
        rejected_tids = set(_as_str_list(decision.get("rejected_task_ids"))) if decision.get("rejected_task_ids") is not None else set()
        for change in proposal["changes"]:
            tid = change["task_id"]
            if not tid or tid in tiers_map or change["to_tier"] == "Q3":
                continue
            if tid in rejected_tids:
                continue
            if approved_tids is not None and tid not in approved_tids:
                continue
            tiers_map[tid] = {
                "tier": change["to_tier"],
                "from": change["from_tier"],
                "authorization": proposal.get("authorization"),
                "hours_factor": change.get("hours_factor"),
            }

    tiers_out: Dict[str, Dict[str, Any]] = {
        tier: {"tier": tier, "label": QUALITY_TIER_ZH[tier], "count": 0, "task_ids": []}
        for tier in QUALITY_TIERS
    }
    for tid in sorted(tiers_map):
        tier = tiers_map[tid]["tier"]
        tiers_out[tier]["count"] += 1
        tiers_out[tier]["task_ids"].append(tid)
    descoped_count = sum(1 for info in tiers_map.values() if info["tier"] != "Q3")
    pending_count = sum(1 for p in proposals_out if p["status"] == "pending")
    raw_summary = desc.get("summary")
    descoping_out = {
        "schema_version": str(desc.get("schema_version") or ""),
        "active": bool(descoped_count or pending_count),
        "descoped_count": descoped_count,
        "pending_count": pending_count,
        "proposals": proposals_out,
        "summary": dict(raw_summary) if isinstance(raw_summary, dict) else {},
        "tiers": {tid: dict(tiers_map[tid]) for tid in sorted(tiers_map)},
    }
    return tiers_map, tiers_out, descoping_out


def _arch_order_waves(
    node_ids: List[str], edges: Iterable[Tuple[str, str]]
) -> Tuple[Dict[str, int], set, List[str]]:
    """Kahn longest-path wave numbers for a module dependency graph.

    Read-only ordering aid: wave 0 means "no hard upstream module". The graph
    ignores soft contract/arbitration links, self loops and unknown nodes. If a
    cycle is present, its members are condensed into one SCC wave and flagged
    as ``cyclic``; downstream modules follow their SCC predecessors so the
    projection never hangs or drops a module.
    """
    preds: Dict[str, set] = {n: set() for n in node_ids}
    succs: Dict[str, set] = {n: set() for n in node_ids}
    for a, b in edges:
        if a == b or a not in preds or b not in preds:
            continue
        if a not in preds[b]:
            preds[b].add(a)
            succs[a].add(b)
    # Tarjan SCC: only genuine cycle members are flagged ``cyclic``; modules
    # merely downstream of a cycle remain ordinary acyclic nodes.
    pos = {n: i for i, n in enumerate(node_ids)}
    index: Dict[str, int] = {}
    low: Dict[str, int] = {}
    stack: List[str] = []
    on_stack: set = set()
    comps: List[List[str]] = []
    counter = [0]

    def _strongconnect(v: str) -> None:
        index[v] = low[v] = counter[0]
        counter[0] += 1
        stack.append(v)
        on_stack.add(v)
        for w in sorted(succs[v], key=lambda x: pos.get(x, 0)):
            if w not in index:
                _strongconnect(w)
                low[v] = min(low[v], low[w])
            elif w in on_stack:
                low[v] = min(low[v], index[w])
        if low[v] == index[v]:
            comp: List[str] = []
            while True:
                w = stack.pop()
                on_stack.discard(w)
                comp.append(w)
                if w == v:
                    break
            comps.append(comp)

    for n in node_ids:
        if n not in index:
            _strongconnect(n)
    comp_of: Dict[str, int] = {}
    for ci, comp in enumerate(comps):
        for n in comp:
            comp_of[n] = ci
    cyclic = {
        n
        for comp in comps
        if len(comp) > 1
        for n in comp
    }
    cpreds: Dict[int, set] = {i: set() for i in range(len(comps))}
    csuccs: Dict[int, set] = {i: set() for i in range(len(comps))}
    for a, b in edges:
        if a == b or a not in comp_of or b not in comp_of:
            continue
        ca, cb = comp_of[a], comp_of[b]
        if ca != cb:
            cpreds[cb].add(ca)
            csuccs[ca].add(cb)
    cindeg = {i: len(cpreds[i]) for i in range(len(comps))}
    cwave = {i: 0 for i in range(len(comps))}
    cready = sorted((i for i in cindeg if cindeg[i] == 0), key=lambda i: min(pos[n] for n in comps[i]))
    processed: List[int] = []
    while cready:
        ci = cready.pop(0)
        processed.append(ci)
        for sj in sorted(csuccs[ci], key=lambda i: min(pos[n] for n in comps[i])):
            cwave[sj] = max(cwave[sj], cwave[ci] + 1)
            cindeg[sj] -= 1
            if cindeg[sj] == 0:
                cready.append(sj)
        cready.sort(key=lambda i: min(pos[n] for n in comps[i]))
    waves: Dict[str, int] = {n: cwave[comp_of[n]] for n in node_ids}
    order = sorted(node_ids, key=lambda n: (waves[n], pos[n]))
    return waves, cyclic, order


def _apply_order_projection(
    modules_out: List[Dict[str, Any]],
    cross_out: List[Dict[str, Any]],
    task_to_module: Dict[str, str],
) -> Dict[str, Any]:
    """Attach read-only, dependency-derived ordering metadata to the arch view.

    Nothing here is persisted or executed:
    - module ``wave``: longest path over cross-module hard edges (task
      ``depends_on`` crossing modules, plus hard ``dependency`` cross links).
      Soft contract/arbitration links never create ordering.
    - task ``seq``: round number from intra-module ``depends_on``; tasks with
      the same ``seq`` may run in parallel. ``order`` is only a stable display
      index ``(seq, plan position)``.
    - ``module_depends_on``: upstream modules. ``cyclic`` marks modules in a
      dependency cycle (kept visible, appended after acyclic waves).
    """
    if not modules_out:
        return {
            "schema_version": "arch-order/v1",
            "method": "dependency_waves",
            "source": "session_task_depends_on",
            "waves": [],
            "wave_count": 0,
            "cyclic_modules": [],
            "soft_links_ignored": 0,
            "note": "没有模块可排序。",
        }
    mids = [m["module_id"] for m in modules_out]
    plan_index = {m["module_id"]: i for i, m in enumerate(modules_out)}
    mod_preds: Dict[str, set] = {mid: set() for mid in mids}
    mod_succs: Dict[str, set] = {mid: set() for mid in mids}
    for m in modules_out:
        mid = m["module_id"]
        for node in m["tasks"]:
            for dep in _as_str_list(node.get("depends_on")):
                other = task_to_module.get(dep)
                if other and other != mid and other in mod_preds:
                    mod_preds[mid].add(other)
                    mod_succs[other].add(mid)
    soft_ignored = 0
    for link in cross_out:
        kind = str(link.get("kind") or "")
        hard = bool(link.get("hard"))
        if kind != "dependency" or not hard:
            soft_ignored += 1
            continue
        a = str(link.get("from_module") or "")
        b = str(link.get("to_module") or "")
        if a in mod_preds and b in mod_preds and a != b:
            mod_preds[b].add(a)
            mod_succs[a].add(b)
    edges = [(a, b) for b, ps in mod_preds.items() for a in ps]
    waves, cyclic, _topo = _arch_order_waves(mids, edges)
    ranked = sorted(mids, key=lambda mid: (waves[mid], plan_index[mid]))
    order_by_mid = {mid: i for i, mid in enumerate(ranked)}
    wave_groups: Dict[int, List[str]] = {}
    for mid in ranked:
        wave_groups.setdefault(waves[mid], []).append(mid)
    # With a cycle, appended members may share/grow wave numbers; normalise
    # display labels to contiguous 1..N wave indices while keeping raw wave.
    normalized: Dict[int, int] = {}
    for w in sorted(wave_groups):
        normalized.setdefault(w, len(normalized))
    for m in modules_out:
        mid = m["module_id"]
        m["plan_index"] = plan_index[mid]
        m["wave"] = waves[mid]
        m["wave_label"] = ""
        m["order"] = order_by_mid[mid] + 1
        m["module_depends_on"] = sorted(mod_preds[mid], key=lambda x: order_by_mid[x])
        m["module_blocks"] = sorted(mod_succs[mid], key=lambda x: order_by_mid[x])
        m["cyclic"] = mid in cyclic
    ordered_waves = []
    for w in sorted(wave_groups):
        ordered_waves.append(
            {
                "wave": normalized[w],
                "label": f"第 {normalized[w] + 1} 波",
                "module_ids": list(wave_groups[w]),
                "count": len(wave_groups[w]),
            }
        )
        for mid in wave_groups[w]:
            for m in modules_out:
                if m["module_id"] == mid:
                    m["wave"] = normalized[w]
                    m["wave_label"] = f"第 {normalized[w] + 1} 波"
    # Intra-module rounds (seq) and display order (order) per module.
    for m in modules_out:
        mid = m["module_id"]
        nodes = m["tasks"]
        local_ids = {n["task_id"] for n in nodes}
        seq: Dict[str, int] = {n["task_id"]: 1 for n in nodes}
        intra: Dict[str, List[str]] = {}
        for n in nodes:
            deps = _as_str_list(n.get("depends_on"))
            n["intra_depends_on"] = [d for d in deps if d in local_ids and d != n["task_id"]]
            n["cross_depends_on"] = [
                {"task_id": d, "module_id": task_to_module[d]}
                for d in deps
                if d in task_to_module and task_to_module[d] != mid
            ]
            intra[n["task_id"]] = list(n["intra_depends_on"])
        # Relaxation bounded by node count; valid DAG converges in <= n rounds.
        for _ in range(len(nodes)):
            changed = False
            for n in nodes:
                tid = n["task_id"]
                for dep in intra[tid]:
                    cand = seq[dep] + 1
                    if cand > seq[tid] and cand <= len(nodes) + 1:
                        seq[tid] = cand
                        changed = True
            if not changed:
                break
        sorted_nodes = sorted(
            nodes, key=lambda n: (seq[n["task_id"]], nodes.index(n))
        )
        for i, n in enumerate(sorted_nodes, 1):
            n["seq"] = seq[n["task_id"]]
            n["order"] = i
        batches: List[Dict[str, Any]] = []
        for s in sorted({seq[n["task_id"]] for n in sorted_nodes}):
            ids = [n["task_id"] for n in sorted_nodes if n["seq"] == s]
            batches.append(
                {
                    "seq": s,
                    "label": f"第 {s} 批",
                    "task_ids": ids,
                    "parallel": len(ids) > 1,
                }
            )
        m["task_batches"] = batches
        m["task_order"] = [n["task_id"] for n in sorted_nodes]
    return {
        "schema_version": "arch-order/v1",
        "method": "dependency_waves",
        "source": "session_task_depends_on",
        "waves": ordered_waves,
        "wave_count": len(ordered_waves),
        "cyclic_modules": sorted(cyclic, key=lambda x: order_by_mid[x]),
        "soft_links_ignored": soft_ignored,
        "note": (
            "波次由跨模块硬依赖的最长路径计算（任务 depends_on 或 hard dependency 边）；"
            "同波模块可并行，contract/arbitration 软关联不决定先后。"
            "任务 seq 为模块内依赖轮次，同 seq 表示可并行；order 仅为稳定展示顺序。"
        ),
    }


def _build_pilot_projection(
    arch: Dict[str, Any],
    pilot: Optional[Dict[str, Any]],
    group_rows: List[Dict[str, Any]],
    tasks: Dict[str, Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """R-02: read-only vertical-slice projection (pilot boundary + live gate state).

    Returns ``None`` for old projects/plans without ``plan["pilot"]`` so the
    architecture view stays exactly as it was before R-02.
    """
    if not isinstance(pilot, dict) or not pilot:
        return None
    profile = arch.get("pilot_profile") if isinstance(arch.get("pilot_profile"), dict) else None
    status_by_group = {str(g.get("group_id") or ""): str(g.get("status") or "PENDING") for g in group_rows}
    kinds_by_group = {str(g.get("group_id") or ""): str(g.get("group_kind") or "production") for g in group_rows}
    pilot_group_ids = [str(g) for g in (pilot.get("pilot_group_ids") or []) if str(g) in status_by_group]
    expansion_group_ids = [str(g) for g in (pilot.get("expansion_group_ids") or []) if str(g) in status_by_group]
    gate = evaluate_pilot_gate(
        profile,
        pilot,
        all_group_ids=list(status_by_group),
        group_kinds=kinds_by_group,
        dispatched={gid: {"status": st} for gid, st in status_by_group.items()},
        task_states={str(tid): str((t or {}).get("state") or "PENDING") for tid, t in tasks.items()},
        task_hours={str(tid): float((t or {}).get("estimate_hours", 0.0) or 0.0) for tid, t in tasks.items()},
        task_attempts={str(tid): int((t or {}).get("attempts_failed", 0) or 0) for tid, t in tasks.items()},
        task_waived={str(tid): bool(((t or {}).get("skip") or {}).get("waiver")) for tid, t in tasks.items()},
        task_decisions={str(tid): (t or {}).get("decision_kind") for tid, t in tasks.items()},
        expansion_group_ids=expansion_group_ids or None,
    )
    pilot_set = set(pilot_group_ids)
    pilot_task_ids = sorted(
        {
            str(t)
            for g in group_rows
            if str(g.get("group_id") or "") in pilot_set
            for t in (g.get("task_ids") or [])
        }
        | {str(t) for t in (pilot.get("pilot_task_ids") or [])}
    )
    expansion_task_ids = sorted(
        {
            str(t)
            for g in group_rows
            if str(g.get("group_id") or "") not in pilot_set and str(g.get("group_kind") or "production") != "bootstrap"
            for t in (g.get("task_ids") or [])
        }
        - set(pilot_task_ids)
    )
    modules = [str(m) for m in (pilot.get("pilot_module_ids") or (profile or {}).get("modules") or [])]
    return {
        "schema_version": "pilot-view/v1",
        "pilot_id": str(pilot.get("pilot_id") or (profile or {}).get("pilot_id") or ""),
        "title": str((profile or {}).get("title") or ""),
        "goal": str((profile or {}).get("goal") or ""),
        "enforcement": str(pilot.get("enforcement") or "gate"),
        "status": gate.get("status"),
        "phase": gate.get("phase"),
        "allowed": bool(gate.get("allowed")),
        "passed": bool(gate.get("passed")),
        "reason": gate.get("reason"),
        "reasons": list(gate.get("reasons") or []),
        "pilot_module_ids": modules,
        "pilot_group_ids": list(gate.get("pilot_groups") or pilot_group_ids),
        "expansion_group_ids": list(gate.get("expansion_groups") or expansion_group_ids),
        "blocked_groups": list(gate.get("blocked_groups") or []),
        "pilot_task_ids": pilot_task_ids,
        "expansion_task_ids": expansion_task_ids,
        "interaction_path": (profile or {}).get("interaction_path"),
        "deliverables": list((profile or {}).get("deliverables") or []),
        "budget": gate.get("budget") or {},
        "exit_criteria": list(gate.get("checks") or []),
        "gate": gate,
    }


def _build_architecture_view(
    architecture: Any,
    descoping: Any,
    *,
    tasks: Dict[str, Dict[str, Any]],
    group_rows: List[Dict[str, Any]],
    integrations: List[Dict[str, Any]],
    project_id: str,
    spec_version: str,
    project_name: str = "",
    pilot: Optional[Dict[str, Any]] = None,
    overview: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Project the normalized arch plan onto live session state for the module-map view.

    Read-only: every field is derived from ``architecture`` (plan), ``descoping`` (state),
    ``tasks``/``group_rows``/``integrations`` (the already-derived topology snapshots).
    Unknown task ids, missing fields and legacy plans degrade into ``missing_task_ids`` /
    ``unassigned`` / ``MISSING`` nodes instead of raising.
    """
    arch = architecture if isinstance(architecture, dict) else {}
    tiers_map, tiers_out, descoping_out = _build_descoping_projection(descoping)

    task_group: Dict[str, str] = {}
    group_status: Dict[str, str] = {}
    group_kinds: Dict[str, str] = {}
    for group in group_rows:
        gid = str(group.get("group_id") or "")
        if not gid:
            continue
        group_status[gid] = str(group.get("status") or "PENDING")
        group_kinds[gid] = str(group.get("group_kind") or "production")
        for tid in _as_str_list(group.get("task_ids")):
            task_group[tid] = gid
    pilot_projection = _build_pilot_projection(arch, pilot, group_rows, tasks)

    plan_tasks: Dict[str, Dict[str, Any]] = {}
    for raw in _as_list(arch.get("tasks")):
        if isinstance(raw, dict) and raw.get("task_id"):
            plan_tasks[str(raw["task_id"])] = raw

    def task_node(
        tid: str,
        *,
        module_id: Optional[str],
        module_micro: Optional[Dict[str, Any]],
        is_xintegr: bool,
    ) -> Dict[str, Any]:
        src = tasks.get(tid) or {}
        plan_task = plan_tasks.get(tid) or {}
        present = tid in tasks
        state = str(src.get("state") or "PENDING") if present else "MISSING"
        tier_info = tiers_map.get(tid) or {
            "tier": "Q3",
            "from": None,
            "authorization": None,
            "hours_factor": None,
        }
        tier = tier_info["tier"]
        micro = _as_str_list((module_micro or {}).get(tid)) if isinstance(module_micro, dict) else []
        substeps = _as_str_list(plan_task.get("substeps"))
        if not substeps:
            substeps = _as_str_list(plan_task.get("micro_steps"))
        if not micro:
            micro = list(substeps)
        if not substeps:
            substeps = list(micro)
        deps = _as_str_list(src.get("depends_on")) or _as_str_list(plan_task.get("depends_on"))
        try:
            estimate = float(src.get("estimate_hours", plan_task.get("estimate_hours", 0.0)) or 0.0)
        except (TypeError, ValueError):
            estimate = 0.0
        raw_skip = src.get("skip") if isinstance(src.get("skip"), dict) else {}
        skip = {"waiver": raw_skip.get("waiver"), "reason": str(raw_skip.get("reason") or "")}
        done = present and (state == "SUCCEEDED" or (state == "SKIPPED" and skip["waiver"] is True))
        descoped = tier != "Q3"
        return {
            "task_id": tid,
            "title": str(src.get("title") or plan_task.get("title") or tid),
            "kind": str(src.get("kind") or plan_task.get("kind") or ""),
            "role": str(src.get("role") or ""),
            "priority": str(src.get("priority") or plan_task.get("priority") or ""),
            "state": state,
            "state_label": TASK_STATE_ZH.get(state, state),
            "done": bool(done),
            "quality_tier": tier,
            "quality_tier_label": QUALITY_TIER_ZH[tier],
            "descoped": bool(descoped),
            "descoping": (
                {
                    "from": tier_info.get("from"),
                    "authorization": tier_info.get("authorization"),
                    "hours_factor": tier_info.get("hours_factor"),
                }
                if descoped
                else None
            ),
            "group_id": task_group.get(tid),
            "module_id": module_id,
            "depends_on": deps,
            "micro_steps": micro,
            "substeps": substeps,
            "acceptance_focus": _as_str_list(plan_task.get("acceptance_focus")),
            "rationale": str(plan_task.get("rationale") or ""),
            "estimate_hours": estimate,
            "gdd_ref": src.get("gdd_ref") or plan_task.get("gdd_ref"),
            "dev_stage": str(src.get("dev_stage") or ""),
            "is_xintegr": bool(is_xintegr),
            "skip": skip,
        }

    # ------------------------------------------------------------------
    # Modules: plan order; task order strictly follows plan.task_ids
    # ------------------------------------------------------------------
    plan_modules = [m for m in _as_list(arch.get("modules")) if isinstance(m, dict)]
    plan_xintegr = [x for x in _as_list(arch.get("xintegr")) if isinstance(x, dict)]
    integrations_by_module: Dict[str, Dict[str, Any]] = {}
    for integ in integrations:
        ikey = str(integ.get("module_id") or "")
        if ikey and ikey not in integrations_by_module:
            integrations_by_module[ikey] = integ

    modules_out: List[Dict[str, Any]] = []
    seen_module_ids: set = set()
    assigned: set = set()
    task_to_module: Dict[str, str] = {}
    for idx, raw_module in enumerate(plan_modules):
        orig_mid = str(raw_module.get("module_id") or "").strip()
        mid = orig_mid or f"M{idx + 1:02d}"
        suffix = 2
        while mid in seen_module_ids:
            mid = f"{orig_mid or f'M{idx + 1:02d}'}-{suffix}"
            suffix += 1
        seen_module_ids.add(mid)
        gdd_ref = str(raw_module.get("gdd_ref") or orig_mid or mid)

        ordered: List[str] = []
        seen_tids: set = set()
        for tid in _as_str_list(raw_module.get("task_ids")):
            if tid not in seen_tids:
                seen_tids.add(tid)
                ordered.append(tid)
        # Plan tasks pointing at this module but omitted from task_ids are appended.
        for tid, plan_task in plan_tasks.items():
            plan_mid = str(plan_task.get("module_id") or "")
            if plan_mid and plan_mid in (orig_mid, mid) and tid not in seen_tids:
                seen_tids.add(tid)
                ordered.append(tid)

        micro_map = raw_module.get("micro_steps") if isinstance(raw_module.get("micro_steps"), dict) else {}
        nodes: List[Dict[str, Any]] = []
        missing_ids: List[str] = []
        for tid in ordered:
            assigned.add(tid)
            task_to_module[tid] = mid
            if tid in tasks:
                nodes.append(task_node(tid, module_id=mid, module_micro=micro_map, is_xintegr=False))
            else:
                missing_ids.append(tid)

        gids = {str(node["group_id"]) for node in nodes if node.get("group_id")}
        for group in group_rows:
            gid = str(group.get("group_id") or "")
            if not gid:
                continue
            arch_mid = str(group.get("architecture_module_id") or "")
            if arch_mid:
                if arch_mid == orig_mid:
                    gids.add(gid)
            elif not gids and str(group.get("module_id") or "") in (orig_mid, gdd_ref):
                gids.add(gid)
        gids_sorted = sorted(gids)

        state_counts: Dict[str, int] = {}
        for node in nodes:
            state_counts[node["state"]] = state_counts.get(node["state"], 0) + 1
        total = len(nodes)
        done = sum(1 for node in nodes if node["done"])
        running = sum(1 for node in nodes if node["state"] in IN_FLIGHT_TASK_STATES)
        failed = sum(1 for node in nodes if node["state"] == "FAILED")
        blocked = sum(1 for node in nodes if node["state"] == "BLOCKED")
        dispatched_active = any(group_status.get(gid) in ACTIVE_GROUP_STATUSES for gid in gids_sorted)
        if total == 0:
            module_state = "EMPTY"
        elif done == total:
            module_state = "DONE"
        elif running > 0 or dispatched_active:
            module_state = "ACTIVE"
        elif done > 0 or failed > 0 or blocked > 0:
            module_state = "PARTIAL"
        else:
            module_state = "PENDING"
        progress_pct = round(done * 100.0 / total, 1) if total else 0.0
        integ = integrations_by_module.get(gdd_ref) or integrations_by_module.get(orig_mid) or {}
        modules_out.append(
            {
                "module_id": mid,
                "title": str(raw_module.get("title") or ""),
                "gdd_ref": gdd_ref,
                "pillar": str(raw_module.get("pillar") or ""),
                "priority": str(raw_module.get("priority") or ""),
                "core": bool(raw_module.get("core", False)),
                "summary": str(raw_module.get("summary") or ""),
                "state": module_state,
                "state_label": MODULE_STATE_ZH[module_state],
                "total": total,
                "done": done,
                "running": running,
                "failed": failed,
                "blocked": blocked,
                "progress_pct": progress_pct,
                "task_ids": [node["task_id"] for node in nodes],
                "tasks": nodes,
                "missing_task_ids": missing_ids,
                "group_ids": gids_sorted,
                "group_status": {gid: group_status.get(gid, "PENDING") for gid in gids_sorted},
                "integration_id": integ.get("task_id"),
                "integration_state": integ.get("state"),
                "xintegr_ids": [],
            }
        )

    if pilot_projection is not None:
        _pilot_gids = set(pilot_projection["pilot_group_ids"])
        for m in modules_out:
            gids = set(_as_str_list(m.get("group_ids")))
            if _as_str_list(m.get("group_ids")) and all(group_kinds.get(g) == "bootstrap" for g in gids):
                role = "bootstrap"
            elif gids & _pilot_gids:
                role = "pilot"
            else:
                role = "expansion"
            m["pilot_role"] = role
            m["pilot"] = role == "pilot"

    # ------------------------------------------------------------------
    # XINTEG joint-integration nodes (plan order, then session-only nodes)
    # ------------------------------------------------------------------
    xintegr_out: List[Dict[str, Any]] = []
    x_seen: set = set()
    session_x_ids = sorted(
        tid
        for tid, task in tasks.items()
        if tid.upper().startswith("XINTEG") or str(task.get("kind") or "").upper() == "XINTEG"
    )

    def x_node(
        node_id: str,
        raw: Dict[str, Any],
        sess: Optional[Dict[str, Any]],
        inferred_module_ids: List[str],
        inferred_triggers: List[str],
    ) -> Dict[str, Any]:
        present = sess is not None
        state = str(sess.get("state") or "PENDING") if present else "MISSING"
        triggers = _as_str_list(raw.get("trigger_task_ids")) or inferred_triggers
        module_ids = _as_str_list(raw.get("module_ids")) or inferred_module_ids
        deps = _as_str_list((sess or {}).get("depends_on")) or triggers
        trigger_rows = []
        for tid in triggers:
            t = tasks.get(tid) or {}
            trigger_rows.append(
                {
                    "task_id": tid,
                    "title": str(t.get("title") or ""),
                    "state": str(t.get("state") or "MISSING"),
                    "done": _arch_task_is_done(t) if t else False,
                }
            )
        _ov = overview if isinstance(overview, dict) else {}
        _ov_integ = _ov.get("integration") if isinstance(_ov.get("integration"), dict) else {}
        _ov_l3_integ = _ov.get("l3_integration") if isinstance(_ov.get("l3_integration"), dict) else {}
        raw_seam_receipts = (
            _ov.get("seam_receipts")
            or _ov_integ.get("seam_receipts")
            or _ov_l3_integ.get("seam_receipts")
            or {}
        )
        seam_rec_map: Dict[str, Dict[str, Any]] = {}
        if isinstance(raw_seam_receipts, dict):
            seam_rec_map = {str(k): v for k, v in raw_seam_receipts.items() if isinstance(v, dict)}
        elif isinstance(raw_seam_receipts, list):
            for rec in raw_seam_receipts:
                if isinstance(rec, dict) and rec.get("checkpoint_id"):
                    seam_rec_map[str(rec["checkpoint_id"])] = rec
        seam_diag_map = _ov.get("seam_diagnoses") if isinstance(_ov.get("seam_diagnoses"), dict) else {}
        seam_rec = seam_rec_map.get(node_id)
        seam_diag = seam_diag_map.get(node_id)
        node_out = {
            "node_id": node_id,
            "task_id": node_id,
            "title": str(raw.get("title") or (sess or {}).get("title") or node_id),
            "module_ids": module_ids,
            "trigger_task_ids": triggers,
            "triggers": trigger_rows,
            "gdd_refs": _as_str_list(raw.get("gdd_refs")),
            "symbols": _as_str_list(raw.get("symbols")),
            "checks": _as_str_list(raw.get("checks")),
            "rationale": str(raw.get("rationale") or ""),
            "state": state,
            "state_label": TASK_STATE_ZH.get(state, state),
            "status_zh": TASK_STATE_ZH.get(state, state),
            "depends_on": deps,
            "group_id": task_group.get(node_id),
            "is_xintegr": True,
        }
        if seam_rec is not None:
            node_out["seam_receipt"] = seam_rec
            node_out["receipt_status"] = seam_rec.get("status")
            node_out["head_tree_sha256"] = seam_rec.get("head_tree_sha256")
            node_out["seam_runner_code_digest"] = seam_rec.get("seam_runner_code_digest")
            node_out["check_records"] = seam_rec.get("check_records") or []
        if seam_diag is not None:
            node_out["diagnosis"] = seam_diag
        return node_out

    for raw in plan_xintegr:
        node_id = str(raw.get("node_id") or raw.get("task_id") or "")
        if not node_id or node_id in x_seen:
            continue
        x_seen.add(node_id)
        xintegr_out.append(x_node(node_id, raw, tasks.get(node_id), [], []))
    for tid in session_x_ids:
        if tid in x_seen:
            continue
        x_seen.add(tid)
        sess = tasks[tid]
        triggers = _as_str_list(sess.get("depends_on"))
        inferred_modules = sorted({task_to_module[d] for d in triggers if d in task_to_module})
        xintegr_out.append(x_node(tid, {}, sess, inferred_modules, triggers))

    for mod in modules_out:
        mid = mod["module_id"]
        mod_tasks = set(mod["task_ids"])
        mod["xintegr_ids"] = [
            x["node_id"]
            for x in xintegr_out
            if mid in x["module_ids"] or mod_tasks.intersection(x["trigger_task_ids"])
        ]

    # ------------------------------------------------------------------
    # Unassigned / compatibility nodes (TECH, INTEG-<gdd>, QA-FINAL, XINTEG, legacy)
    # ------------------------------------------------------------------
    unassigned: List[Dict[str, Any]] = []
    for tid in sorted(tasks):
        if tid in assigned:
            continue
        is_x = tid in x_seen
        unassigned.append(task_node(tid, module_id=None, module_micro=None, is_xintegr=is_x))

    def _unassigned_rank(node: Dict[str, Any]) -> Tuple[int, str]:
        tid = node["task_id"]
        if node["kind"] == "TECH":
            rank = 0
        elif tid.startswith("INTEG-") and not node["is_xintegr"]:
            rank = 1
        elif node["is_xintegr"]:
            rank = 2
        elif node["kind"] == "QA_FINAL" or tid == "QA-FINAL":
            rank = 3
        else:
            rank = 4
        return (rank, tid)

    unassigned.sort(key=_unassigned_rank)

    # ------------------------------------------------------------------
    # Quality-tier distribution across every projected task (module + unassigned)
    # ------------------------------------------------------------------
    # ``descoping["tiers"]`` keeps the raw tier table (tasks carrying an explicit
    # descoping tier record); ``architecture.tiers`` is the legend distribution
    # over all projected tasks, so it always agrees with each task's final
    # ``quality_tier`` and never shows stale zeros when nothing was descoped.
    all_task_nodes = [node for mod in modules_out for node in mod["tasks"]] + list(unassigned)
    tiers_out = {
        tier: {"tier": tier, "label": QUALITY_TIER_ZH[tier], "count": 0, "task_ids": []}
        for tier in QUALITY_TIERS
    }
    for node in all_task_nodes:
        node_tier = node.get("quality_tier")
        tier = node_tier if node_tier in QUALITY_TIERS else "Q3"
        tiers_out[tier]["count"] += 1
        tiers_out[tier]["task_ids"].append(node["task_id"])
    for tier in QUALITY_TIERS:
        tiers_out[tier]["task_ids"].sort()

    # ------------------------------------------------------------------
    # Cross-module links with live status
    # ------------------------------------------------------------------
    cross_out: List[Dict[str, Any]] = []
    for idx, raw in enumerate(_as_list(arch.get("cross_links"))):
        if not isinstance(raw, dict):
            continue
        from_task = str(raw.get("from_task") or "")
        to_task = str(raw.get("to_task") or "")
        from_module = str(raw.get("from_module") or task_to_module.get(from_task) or "")
        to_module = str(raw.get("to_module") or task_to_module.get(to_task) or "")
        kind = str(raw.get("kind") or "dependency")
        from_src = tasks.get(from_task)
        to_src = tasks.get(to_task)
        if from_src is None or to_src is None:
            status = "unknown"
        elif _arch_task_is_failed(from_src) or _arch_task_is_failed(to_src):
            status = "blocked"
        elif _arch_task_is_done(from_src) and _arch_task_is_done(to_src):
            status = "satisfied"
        else:
            status = "pending"
        raw_hard = raw.get("hard")
        hard = bool(raw_hard) if raw_hard is not None else kind == "dependency"
        cross_out.append(
            {
                "link_id": str(raw.get("link_id") or f"XL-{idx + 1:03d}"),
                "from_task": from_task,
                "to_task": to_task,
                "from_module": from_module,
                "to_module": to_module,
                "kind": kind,
                "symbols": _as_str_list(raw.get("symbols")),
                "rationale": str(raw.get("rationale") or ""),
                "hard": hard,
                "status": status,
                "status_zh": LINK_STATUS_ZH[status],
                "from_state": str(from_src.get("state") or "PENDING") if from_src else "MISSING",
                "to_state": str(to_src.get("state") or "PENDING") if to_src else "MISSING",
            }
        )

    arbitration_out: List[Dict[str, Any]] = []
    for raw in _as_list(arch.get("arbitration")):
        if not isinstance(raw, dict):
            continue
        participants = _as_str_list(raw.get("participants"))
        module_ids = _as_str_list(raw.get("module_ids"))
        if not module_ids:
            module_ids = sorted({task_to_module[p] for p in participants if p in task_to_module})
        arbitration_out.append(
            {
                "participants": participants,
                "module_ids": module_ids,
                "constraint": str(raw.get("constraint") or ""),
                "source": str(raw.get("source") or ""),
            }
        )

    # ------------------------------------------------------------------
    # Read-only ordering projection: module waves + intra-module rounds
    # ------------------------------------------------------------------
    ordering = _apply_order_projection(modules_out, cross_out, task_to_module)

    # ------------------------------------------------------------------
    # Stats (module tasks only; unassigned reported separately)
    # ------------------------------------------------------------------
    module_task_nodes = [node for mod in modules_out for node in mod["tasks"]]
    stats = {
        "modules_total": len(modules_out),
        "modules_done": sum(1 for m in modules_out if m["state"] == "DONE"),
        "modules_active": sum(1 for m in modules_out if m["state"] == "ACTIVE"),
        "modules_partial": sum(1 for m in modules_out if m["state"] == "PARTIAL"),
        "modules_pending": sum(1 for m in modules_out if m["state"] == "PENDING"),
        "modules_empty": sum(1 for m in modules_out if m["state"] == "EMPTY"),
        "tasks_total": len(module_task_nodes),
        "tasks_done": sum(1 for node in module_task_nodes if node["done"]),
        "tasks_running": sum(1 for node in module_task_nodes if node["state"] in IN_FLIGHT_TASK_STATES),
        "tasks_failed": sum(1 for node in module_task_nodes if node["state"] == "FAILED"),
        "xintegr_total": len(xintegr_out),
        "xintegr_done": sum(1 for x in xintegr_out if x["state"] == "SUCCEEDED"),
        "descoped_tasks": descoping_out["descoped_count"],
        "unassigned_total": len(unassigned),
        "missing_tasks": sum(len(m["missing_task_ids"]) for m in modules_out),
        "cross_link_count": len(cross_out),
        "arbitration_count": len(arbitration_out),
        "wave_count": len(ordering["waves"]),
        "cyclic_modules": len(ordering["cyclic_modules"]),
    }

    is_backfill = bool(arch.get("backfill")) or str(arch.get("source") or "") == "legacy_backfill"
    view = {
        "schema_version": ARCH_VIEW_SCHEMA,
        "source": str(arch.get("source") or "unknown"),
        "arch_schema_version": str(arch.get("schema_version") or ""),
        # v6.1: legacy display-only backfill must be clearly distinguishable from an
        # executable (LLM / deterministic v6) architecture plan in the UI.
        "backfill": is_backfill,
        "executable": not is_backfill,
        "backfill_mode": "visual_only" if is_backfill else None,
        "strategy_summary": str(arch.get("strategy_summary") or ""),
        "project_id": str(project_id or ""),
        "project_name": str(project_name or project_id or ""),
        "spec_version": str(spec_version or ""),
        "fallback_reason": arch.get("fallback_reason"),
        "risks": _format_risks_list(arch.get("risks")),
        "modules": modules_out,
        "unassigned": unassigned,
        "xintegr": xintegr_out,
        "cross_links": cross_out,
        "arbitration": arbitration_out,
        "tiers": tiers_out,
        "descoping": descoping_out,
        "stats": stats,
        "ordering": ordering,
    }
    # R-02: plans without a pilot profile keep the exact pre-R-02 view shape.
    if pilot_projection is not None:
        view["pilot"] = pilot_projection
    return view


def build_project_topology(
    session: SessionState,
    bundle: Optional[HandoffBundle],
    overview: Dict[str, Any],
    *,
    architecture: Optional[Dict[str, Any]] = None,
    descoping: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Build a read-only group/checkpoint/merge/QA topology for visualization.

    ``architecture`` / ``descoping`` are optional v6 inputs. When ``architecture`` is
    None the returned mapping is byte-for-byte compatible with the pre-v6 contract
    (no ``architecture`` key); when provided a derived ``architecture`` view is
    appended for the module-map frontend without altering any legacy field.
    """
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
                    "priority": "",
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
            if row["state"] == "SUCCEEDED" or (row["state"] == "SKIPPED" and row.get("skip", {}).get("waiver") is True)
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
                "architecture_module_id": str(entry.get("architecture_module_id") or "") or None,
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

    # R-02: vertical-slice boundary markers. Only attached when the E1 plan has a
    # pilot slice; old plans/arch views keep their exact pre-R-02 shape.
    pilot_projection = _build_pilot_projection(
        architecture if isinstance(architecture, dict) else {},
        plan.get("pilot") if isinstance(plan.get("pilot"), dict) else None,
        groups_out,
        tasks,
    )
    if pilot_projection is not None:
        _pilot_gids = set(pilot_projection["pilot_group_ids"])
        for g in groups_out:
            if g["group_kind"] == "bootstrap":
                role = "bootstrap"
            elif g["group_id"] in _pilot_gids:
                role = "pilot"
            else:
                role = "expansion"
            g["pilot_role"] = role
            g["pilot"] = role == "pilot"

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
        # v6.5/L2-1: TG-INTEG-RUNTIME is an integration group (group_kind=
        # "integration"), not a GDD production module. It is projected through
        # ``integrations``/``groups`` and must not be counted as a module.
        if entry.get("group_kind") not in ("production", "bootstrap"):
            continue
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
                "priority": meta_mod.get("priority") or (mod_group_rows[0]["tasks"][0].get("priority", "") if mod_group_rows and mod_group_rows[0]["tasks"] else ""),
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
    if pilot_projection is not None:
        _pilot_gids = set(pilot_projection["pilot_group_ids"])
        for m in modules_out:
            if m["module_id"] == "BOOTSTRAP":
                role = "bootstrap"
            elif any(g in _pilot_gids for g in m["group_ids"]):
                role = "pilot"
            else:
                role = "expansion"
            m["pilot_role"] = role
            m["pilot"] = role == "pilot"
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
        # 联调节点（含 TG-INTEG-RUNTIME 内的 INTEG-RUNTIME）在拓扑图里是独立
        # integration 节点，优先映射到自身 task_id；否则关键路径会被映射回
        # group 节点，而 QA 边由 integration 节点发出，导致路径缺末端 qa 边。
        if tid in integ_map:
            node_for_task[tid] = tid
        elif tid in owner:
            node_for_task[tid] = owner[tid]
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
    # Only real production groups are "module groups"; integration groups
    # (incl. TG-INTEG-RUNTIME) and the bootstrap group are tracked separately.
    prod_groups = [g for g in groups_out if g["group_kind"] == "production"]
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

    topology: Dict[str, Any] = {
        "schema_version": "project-topology/v1",
        "project_id": str(getattr(session, "project_id", "") or ""),
        "project_name": str(getattr(session, "project_name", "") or getattr(session, "project_id", "") or ""),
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
    arch_view: Optional[Dict[str, Any]] = None
    if architecture is not None:
        # v6 modular DAG view, derived read-only from the persisted arch plan + live state.
        arch_view = _build_architecture_view(
            architecture,
            descoping,
            tasks=tasks,
            group_rows=groups_out,
            integrations=integrations_out,
            project_id=topology["project_id"],
            spec_version=topology["spec_version"],
            project_name=topology["project_name"],
            pilot=plan.get("pilot") if isinstance(plan.get("pilot"), dict) else None,
            overview=overview,
        )
        topology["architecture"] = arch_view
    topology["workflow_dag"] = _build_workflow_dag(
        session=session,
        tasks=tasks,
        groups_out=groups_out,
        integrations_out=integrations_out,
        qa_out=qa_out,
        overview=overview,
        arch_view=arch_view,
        project_id=topology["project_id"],
        project_name=topology["project_name"],
        spec_version=topology["spec_version"],
    )
    return topology


_DISCIPLINE_BY_KIND = {
    "TECH": "tech",
    "SYS": "system",
    "NAR": "narrative",
    "ART": "art",
    "AUD": "audio",
    "INTEG": "integration_qa",
    "XINTEG": "integration_qa",
    "QA_FINAL": "integration_qa",
}
_DISCIPLINE_BY_ROLE = {
    "ROLE_TECH_LEAD": "tech",
    "ROLE_SYS_DEV": "system",
    "ROLE_NARRATIVE": "narrative",
    "ROLE_ART_2D": "art",
    "ROLE_AUDIO": "audio",
    "ROLE_QA_INTEG": "integration_qa",
}
_DISCIPLINE_LABEL_ZH = {
    "tech": "基础工程",
    "system": "程序",
    "narrative": "叙事",
    "art": "美术",
    "audio": "音频",
    "integration_qa": "联调终检",
}
_STATION_FALLBACK_DEFS = (
    ("tech", "基础工程", "★", 2),
    ("system", "系统程序", "⬡", 4),
    ("narrative", "剧情叙事", "✦", 3),
    ("art", "2D 美术", "◈", 3),
    ("audio", "音频声景", "♪", 3),
)
_ENGINE_LABEL_ZH = {
    "web-canvas-ts": "HTML5 / Canvas 2D",
    "html5-web": "HTML5 / Canvas 2D",
    "godot4-2d": "Godot 4 (2D)",
    "godot-2d": "Godot 4 (2D)",
}


def _task_discipline(task: Dict[str, Any]) -> str:
    kind = str(task.get("kind") or "").upper()
    if kind in _DISCIPLINE_BY_KIND:
        return _DISCIPLINE_BY_KIND[kind]
    role = str(task.get("role") or "")
    if role in _DISCIPLINE_BY_ROLE:
        return _DISCIPLINE_BY_ROLE[role]
    tid = str(task.get("task_id") or "").upper()
    for prefix, disc in (("TECH", "tech"), ("SYS", "system"), ("NAR", "narrative"), ("ART", "art"), ("AUD", "audio")):
        if tid.startswith(prefix):
            return disc
    return "system"


def _status_bucket(state: Any, *, done: bool = False) -> str:
    st = str(state or "PENDING").upper()
    if done or st in ("SUCCEEDED", "APPROVED", "DONE", "RELEASED", "MILESTONE_ACTIVE", "PASS"):
        return "resolved"
    if st in ("FAILED", "FAIL", "BLOCKED", "WAITING_DECISION", "PENDING_GOD", "SCREEN_REJECTED", "REJECTED_BY_GOD", "TECH_REJECTED", "REWORK_REQUESTED", "QA_FAILED"):
        return "blocked"
    if st in ("RUNNING", "EXECUTING", "SCREENING", "SUBMITTED", "WAITING_VERIFY", "VERIFYING", "ACTIVE", "DISPATCHED", "TECH_ACCEPTED", "QA_FINAL_RUNNING"):
        return "running"
    return "queued"


def _bucket_label_zh(bucket: str) -> str:
    return {
        "resolved": "已解决",
        "running": "正在运行",
        "queued": "正在排队",
        "blocked": "阻塞/异常",
    }.get(bucket, "正在排队")


def _module_bucket(done: int, total: int, running: int, failed: int, blocked: int, dispatched_active: bool = False) -> str:
    if total > 0 and done >= total:
        return "resolved"
    if failed > 0 or blocked > 0:
        return "blocked"
    if running > 0 or dispatched_active:
        return "running"
    return "queued"


def _build_station_fallback(
    tasks: Dict[str, Dict[str, Any]],
    overview: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Build honest L2-side fallback station board when L3 live snapshot is unavailable."""
    ov = overview if isinstance(overview, dict) else {}
    e12 = ov.get("last_e12_report") if isinstance(ov.get("last_e12_report"), dict) else {}
    e12_cap = e12.get("capacity") if isinstance(e12.get("capacity"), dict) else {}
    e12_slots = e12_cap.get("slots") if isinstance(e12_cap.get("slots"), dict) else {}
    has_e12 = bool(e12_slots)

    active_by: Dict[str, List[Dict[str, Any]]] = {d: [] for d, _, _, _ in _STATION_FALLBACK_DEFS}
    queued_by: Dict[str, List[Dict[str, Any]]] = {d: [] for d, _, _, _ in _STATION_FALLBACK_DEFS}
    done_by: Dict[str, int] = {d: 0 for d, _, _, _ in _STATION_FALLBACK_DEFS}
    failed_by: Dict[str, int] = {d: 0 for d, _, _, _ in _STATION_FALLBACK_DEFS}
    review_active: List[Dict[str, Any]] = []
    integ_active: List[Dict[str, Any]] = []
    integ_queued: List[Dict[str, Any]] = []

    for tid, t in sorted(tasks.items()):
        disc = _task_discipline(t)
        st = str(t.get("state") or "PENDING").upper()
        done = _arch_task_is_done(t)
        row = {
            "item_id": tid,
            "task_id": tid,
            "title": str(t.get("title") or tid),
            "group_id": None,
            "state": st,
            "stage_zh": TASK_STATE_ZH.get(st, st),
        }
        if disc == "integration_qa":
            if st in ("RUNNING", "WAITING_VERIFY"):
                integ_active.append(row)
            elif not done and st in ("READY", "PENDING"):
                integ_queued.append({**row, "wait_reason": "等待上游模块完成"})
            continue
        if disc not in active_by:
            continue
        if st == "WAITING_DECISION":
            review_active.append({**row, "discipline": disc, "stage_zh": "待人工确认"})
        elif st in ("RUNNING", "WAITING_VERIFY"):
            active_by[disc].append({**row, "stage_zh": "审核中" if st == "WAITING_VERIFY" else "执行中"})
        elif done:
            done_by[disc] += 1
        elif st in ("FAILED", "BLOCKED"):
            failed_by[disc] += 1
            queued_by[disc].append({**row, "wait_reason": "需重做" if st == "FAILED" else "等待前置"})
        else:
            queued_by[disc].append({**row, "wait_reason": "就绪待派" if st == "READY" else "等待前置"})

    stations: List[Dict[str, Any]] = []
    total_used = 0
    total_limit_raw = (e12_slots.get("total") or {}).get("limit") if isinstance(e12_slots.get("total"), dict) else None
    total_limit = int(total_limit_raw) if isinstance(total_limit_raw, int) else 10
    for disc, label, suit, default_lim in _STATION_FALLBACK_DEFS:
        slot_rec = e12_slots.get(disc) if isinstance(e12_slots.get(disc), dict) else {}
        limit = int(slot_rec["limit"]) if isinstance(slot_rec.get("limit"), int) else default_lim
        used = int(slot_rec["used"]) if isinstance(slot_rec.get("used"), int) else len(active_by[disc])
        total_used += used
        stations.append({
            "station_id": disc,
            "label": label,
            "suit": suit,
            "kind": "producer",
            "used": used,
            "limit": limit,
            "free": max(0, limit - used),
            "is_full": used >= limit,
            "project_used": len(active_by[disc]),
            "other_projects_used": max(0, used - len(active_by[disc])),
            "active_tasks": active_by[disc],
            "queued_tasks": queued_by[disc],
            "pending_review_count": sum(1 for r in review_active if r.get("discipline") == disc),
            "done_count": done_by[disc],
            "failed_count": failed_by[disc],
        })
    stations.append({
        "station_id": "review",
        "label": "审校与把关",
        "suit": "◎",
        "kind": "review",
        "used": len(review_active),
        "limit": None,
        "free": None,
        "is_full": False,
        "project_used": len(review_active),
        "other_projects_used": 0,
        "active_tasks": review_active,
        "queued_tasks": [],
        "pending_review_count": len(review_active),
        "done_count": sum(done_by.values()),
        "failed_count": sum(failed_by.values()),
    })
    l3_integ = ov.get("l3_integration") if isinstance(ov.get("l3_integration"), dict) else {}
    stations.append({
        "station_id": "integration_qa",
        "label": "总合流与终检",
        "suit": "◆",
        "kind": "integration",
        "used": len(integ_active),
        "limit": None,
        "free": None,
        "is_full": False,
        "project_used": len(integ_active),
        "other_projects_used": 0,
        "active_tasks": integ_active,
        "queued_tasks": integ_queued,
        "pending_review_count": 0,
        "done_count": sum(1 for t in tasks.values() if _task_discipline(t) == "integration_qa" and _arch_task_is_done(t)),
        "failed_count": sum(1 for t in tasks.values() if _task_discipline(t) == "integration_qa" and str(t.get("state") or "") in FAILED_TASK_STATES),
        "summary": {
            "state": l3_integ.get("state"),
            "merged": None,
            "expected_merged": None,
            "expected_total": None,
            "qa_passed": (l3_integ.get("qa_final") or {}).get("passed") if isinstance(l3_integ.get("qa_final"), dict) else None,
        },
    })
    return {
        "schema_version": "station-board/v1",
        "source": "orchestrator_e12" if has_e12 else "orchestrator_fallback",
        "total": {
            "used": total_used,
            "limit": total_limit,
            "free": max(0, total_limit - total_used),
            "is_full": total_used >= total_limit,
        },
        "stations": stations,
    }


def _can_reach(adj: Dict[str, List[str]], start: str, target: str) -> bool:
    if start == target:
        return True
    visited = {start}
    stack = [start]
    while stack:
        cur = stack.pop()
        for nxt in adj.get(cur, ()):
            if nxt == target:
                return True
            if nxt not in visited:
                visited.add(nxt)
                stack.append(nxt)
    return False


def _build_workflow_dag(
    *,
    session: SessionState,
    tasks: Dict[str, Dict[str, Any]],
    groups_out: List[Dict[str, Any]],
    integrations_out: List[Dict[str, Any]],
    qa_out: List[Dict[str, Any]],
    overview: Optional[Dict[str, Any]],
    arch_view: Optional[Dict[str, Any]],
    project_id: str,
    project_name: str,
    spec_version: str,
) -> Dict[str, Any]:
    """Read-only, project-agnostic DAG projection (workflow-dag/v2).

    Emits a pure flat graph ``{nodes, edges}`` with ZERO hardcoded stage columns or
    fixed pipeline frames. Every node describes only its own real identity, tasks,
    and constituents; every edge describes a real dependency, producer->consumer
    contract combination, arbitration rule, module join, or deliverable convergence.
    Layout depth is computed purely from the graph's acyclic directed edges by the
    frontend general DAG engine.
    """
    ov = overview if isinstance(overview, dict) else {}
    dispatched_map = ov.get("dispatched") if isinstance(ov.get("dispatched"), dict) else {}
    l3_integ = ov.get("l3_integration") if isinstance(ov.get("l3_integration"), dict) else {}
    l3_comp = ov.get("l3_completion") if isinstance(ov.get("l3_completion"), dict) else {}
    qa_summary = (
        l3_integ.get("qa_final")
        if isinstance(l3_integ.get("qa_final"), dict)
        else (ov.get("qa_final") if isinstance(ov.get("qa_final"), dict) else {})
    )
    tp = getattr(session, "tech_profile", None)
    engine_id = str(getattr(tp, "engine_plugin_id", "") or "web-canvas-ts")
    engine_label = _ENGINE_LABEL_ZH.get(engine_id, engine_id)

    def _enrich_task(t: Dict[str, Any], *, module_id: Optional[str] = None) -> Dict[str, Any]:
        disc = _task_discipline(t)
        st = str(t.get("state") or "PENDING").upper()
        done = bool(t.get("done")) or _arch_task_is_done(t)
        bucket = _status_bucket(st, done=done)
        return {
            "task_id": str(t.get("task_id") or ""),
            "title": str(t.get("title") or t.get("task_id") or ""),
            "kind": str(t.get("kind") or ""),
            "role": str(t.get("role") or ""),
            "discipline": disc,
            "discipline_label": _DISCIPLINE_LABEL_ZH.get(disc, disc),
            "priority": str(t.get("priority") or ""),
            "state": st,
            "state_label": TASK_STATE_ZH.get(st, st),
            "status_bucket": bucket,
            "status_bucket_label": _bucket_label_zh(bucket),
            "done": done,
            "seq": t.get("seq"),
            "quality_tier": str(t.get("quality_tier") or "Q3"),
            "descoped": bool(t.get("descoped")),
            "group_id": t.get("group_id"),
            "module_id": module_id,
            "depends_on": _as_str_list(t.get("depends_on")),
            "estimate_hours": float(t.get("estimate_hours", 0.0) or 0.0),
        }

    nodes_out: List[Dict[str, Any]] = []
    node_by_id: Dict[str, Dict[str, Any]] = {}
    task_owner_node: Dict[str, str] = {}

    def _register_node(node: Dict[str, Any]) -> None:
        nid = str(node["id"])
        if nid in node_by_id:
            return
        nodes_out.append(node)
        node_by_id[nid] = node
        if node.get("task_id"):
            task_owner_node.setdefault(str(node["task_id"]), nid)
        for t in node.get("tasks") or []:
            tid = str(t.get("task_id") or "")
            if tid:
                task_owner_node[tid] = nid

    # 1. Bootstrap node (if TECH tasks exist)
    boot_tasks = [t for tid, t in sorted(tasks.items()) if t.get("kind") == "TECH" or tid.startswith("TECH-")]
    boot_groups = [g for g in groups_out if g.get("group_kind") == "bootstrap"]
    has_bootstrap = bool(boot_tasks)
    if boot_tasks:
        bt_rows = [_enrich_task(t, module_id="BOOTSTRAP") for t in boot_tasks]
        b_done = sum(1 for r in bt_rows if r["done"])
        b_run = sum(1 for r in bt_rows if r["status_bucket"] == "running")
        b_blk = sum(1 for r in bt_rows if r["status_bucket"] == "blocked")
        b_gids = [g["group_id"] for g in boot_groups]
        b_active = any(str((dispatched_map.get(gid) or {}).get("status") or "") in ACTIVE_GROUP_STATUSES for gid in b_gids)
        b_bucket = _module_bucket(b_done, len(bt_rows), b_run, 0, b_blk, b_active)
        _register_node({
            "id": "BOOTSTRAP",
            "kind": "bootstrap",
            "node_type": "bootstrap",
            "task_id": bt_rows[0]["task_id"],
            "title": "基础工程与技术定型",
            "subtitle": "引擎骨架 · 共享契约 · 可运行基线",
            "group_ids": b_gids,
            "status_bucket": b_bucket,
            "status_bucket_label": _bucket_label_zh(b_bucket),
            "state": "DONE" if b_bucket == "resolved" else ("ACTIVE" if b_bucket == "running" else ("BLOCKED" if b_bucket == "blocked" else "PENDING")),
            "done": b_done,
            "total": len(bt_rows),
            "progress_pct": round(b_done * 100.0 / len(bt_rows), 1) if bt_rows else 0.0,
            "tasks": bt_rows,
            "constituents": [],
            "combines_from": [],
        })

    # 2. Module nodes (prefer arch_view.modules; fallback to production groups)
    gdd_integ_map: Dict[str, Dict[str, Any]] = {}
    runtime_integ: Optional[Dict[str, Any]] = None
    for integ in integrations_out:
        tid = str(integ.get("task_id") or "")
        if tid == "INTEG-RUNTIME":
            runtime_integ = integ
        elif tid.startswith("INTEG-"):
            gdd_key = str(integ.get("module_id") or tid[len("INTEG-"):])
            gdd_integ_map[gdd_key] = integ

    module_nodes: List[Dict[str, Any]] = []
    module_by_id: Dict[str, Dict[str, Any]] = {}
    hard_dep_pairs: List[Tuple[str, str, str]] = []
    # Aggregated contract / arbitration links between distinct modules: (src, dst) -> info
    cross_pair_map: Dict[Tuple[str, str], Dict[str, Any]] = {}

    if arch_view and arch_view.get("modules"):
        for mod in arch_view["modules"]:
            mid = str(mod["module_id"])
            gdd_ref = str(mod.get("gdd_ref") or "")
            target_integ = gdd_integ_map.get(gdd_ref) or gdd_integ_map.get(mid)
            merge_target_id = target_integ["task_id"] if target_integ else None
            t_rows = [_enrich_task(t, module_id=mid) for t in _as_list(mod.get("tasks"))]
            done = sum(1 for r in t_rows if r["done"])
            running = sum(1 for r in t_rows if r["status_bucket"] == "running")
            blocked = sum(1 for r in t_rows if r["status_bucket"] == "blocked")
            queued = max(0, len(t_rows) - done - running - blocked)
            gids = _as_str_list(mod.get("group_ids"))
            disp_active = any(str((dispatched_map.get(gid) or {}).get("status") or "") in ACTIVE_GROUP_STATUSES for gid in gids)
            bucket = _module_bucket(done, len(t_rows), running, 0, blocked, disp_active)
            node = {
                "id": mid,
                "kind": "module",
                "module_id": mid,
                "node_type": "module",
                "title": str(mod.get("title") or mid),
                "gdd_ref": gdd_ref,
                "merge_target_id": merge_target_id,
                "core": bool(mod.get("core")),
                "priority": str(mod.get("priority") or ""),
                "pilot_role": mod.get("pilot_role"),
                "order": int(mod.get("order") or 0),
                "module_depends_on": _as_str_list(mod.get("module_depends_on")),
                "module_blocks": _as_str_list(mod.get("module_blocks")),
                "group_ids": gids,
                "group_status": dict(mod.get("group_status") or {}),
                "xintegr_ids": _as_str_list(mod.get("xintegr_ids")),
                "state": str(mod.get("state") or "PENDING"),
                "state_label": str(mod.get("state_label") or ""),
                "status_bucket": bucket,
                "status_bucket_label": _bucket_label_zh(bucket),
                "done": done,
                "total": len(t_rows),
                "running": running,
                "queued": queued,
                "blocked": blocked,
                "progress_pct": round(done * 100.0 / len(t_rows), 1) if t_rows else 0.0,
                "tasks": t_rows,
                "constituents": [],
                "combines_from": [],
            }
            module_nodes.append(node)
            module_by_id[mid] = node
            _register_node(node)
            for dep_mid in node["module_depends_on"]:
                hard_dep_pairs.append((dep_mid, mid, f"前置模块依赖：{dep_mid} → {mid}"))

        for link in _as_list(arch_view.get("cross_links")):
            if not isinstance(link, dict):
                continue
            src = str(link.get("from_module") or "")
            dst = str(link.get("to_module") or "")
            if not src or not dst or src == dst:
                continue
            lkind = str(link.get("kind") or "contract").lower()
            is_hard = bool(link.get("hard")) and lkind == "dependency"
            syms = _as_str_list(link.get("symbols"))
            rat = str(link.get("rationale") or "").strip()
            if is_hard:
                hard_dep_pairs.append((src, dst, rat or f"硬依赖：{src} → {dst}"))
                continue
            pair = (src, dst)
            rec = cross_pair_map.setdefault(
                pair,
                {"from": src, "to": dst, "relation": "combine", "symbols": [], "rationales": [], "has_arbitration": False},
            )
            if lkind == "arbitration":
                rec["has_arbitration"] = True
            for s in syms:
                if s not in rec["symbols"]:
                    rec["symbols"].append(s)
            if rat and rat not in rec["rationales"]:
                rec["rationales"].append(rat)
    else:
        prod_groups = [g for g in groups_out if g.get("group_kind") == "production"]
        boot_ids = {g["group_id"] for g in boot_groups}
        prod_ids = {g["group_id"] for g in prod_groups}
        for idx, g in enumerate(prod_groups):
            gid = g["group_id"]
            gdd_ref = str(g.get("gdd_ref") or g.get("module_id") or gid)
            target_integ = gdd_integ_map.get(gdd_ref)
            t_rows = [_enrich_task({**t, "group_id": gid}, module_id=gid) for t in _as_list(g.get("tasks"))]
            done = sum(1 for r in t_rows if r["done"])
            running = sum(1 for r in t_rows if r["status_bucket"] == "running")
            blocked = sum(1 for r in t_rows if r["status_bucket"] == "blocked")
            queued = max(0, len(t_rows) - done - running - blocked)
            disp_active = str(g.get("status") or "") in ACTIVE_GROUP_STATUSES
            bucket = _module_bucket(done, len(t_rows), running, 0, blocked, disp_active)
            deps = [d for d in _as_str_list(g.get("depends_on")) if d in prod_ids and d not in boot_ids]
            node = {
                "id": gid,
                "kind": "module",
                "module_id": gid,
                "node_type": "module",
                "title": str(g.get("module_title") or gid),
                "gdd_ref": gdd_ref,
                "merge_target_id": target_integ["task_id"] if target_integ else None,
                "core": True,
                "priority": "P0",
                "pilot_role": g.get("pilot_role"),
                "order": idx + 1,
                "module_depends_on": deps,
                "module_blocks": [],
                "group_ids": [gid],
                "group_status": {gid: str(g.get("status") or "PENDING")},
                "xintegr_ids": [],
                "state": "DONE" if bucket == "resolved" else ("ACTIVE" if bucket == "running" else "PENDING"),
                "state_label": _bucket_label_zh(bucket),
                "status_bucket": bucket,
                "status_bucket_label": _bucket_label_zh(bucket),
                "done": done,
                "total": len(t_rows),
                "running": running,
                "queued": queued,
                "blocked": blocked,
                "progress_pct": round(done * 100.0 / len(t_rows), 1) if t_rows else 0.0,
                "tasks": t_rows,
                "constituents": [],
                "combines_from": [],
            }
            module_nodes.append(node)
            module_by_id[gid] = node
            _register_node(node)
            for dep_gid in deps:
                hard_dep_pairs.append((dep_gid, gid, f"前置模块依赖：{dep_gid} → {gid}"))

    # 3. Join / Merge nodes (INTEG-GDD-* + executable XINTEG-*)
    merge_nodes: List[Dict[str, Any]] = []
    fine_xintegr_nodes: List[Dict[str, Any]] = []
    modules_by_integ: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for m in module_nodes:
        if m.get("merge_target_id"):
            modules_by_integ[str(m["merge_target_id"])].append(m)

    for gdd_key in sorted(gdd_integ_map.keys()):
        integ = gdd_integ_map[gdd_key]
        iid = str(integ["task_id"])
        src_mods = modules_by_integ.get(iid) or []
        if not src_mods:
            # Also resolve upstream owners directly from INTEG task's depends_on
            dep_owner_ids = []
            for dep_tid in _as_str_list(integ.get("depends_on")):
                own = task_owner_node.get(dep_tid)
                if own and own in module_by_id and own not in dep_owner_ids:
                    dep_owner_ids.append(own)
            src_mods = [module_by_id[mid] for mid in dep_owner_ids]
        src_ids = [m["id"] for m in src_mods]
        constituents = [{"id": m["id"], "module_id": m["id"], "title": m["title"], "status_bucket": m["status_bucket"]} for m in src_mods]
        done_mods = sum(1 for m in src_mods if m["status_bucket"] == "resolved")
        raw_title = str(integ.get("title") or iid).split("· 模块联调")[0].strip()
        st = str(integ.get("state") or "PENDING").upper()
        bucket = _status_bucket(st)
        mnode = {
            "id": iid,
            "kind": "join",
            "task_id": iid,
            "node_type": "module_merge",
            "gdd_ref": gdd_key,
            "title": f"{raw_title} · 模块合并",
            "source_module_ids": src_ids,
            "source_modules": constituents,
            "constituents": constituents,
            "done_modules": done_mods,
            "total_modules": len(src_mods),
            "state": st,
            "state_label": TASK_STATE_ZH.get(st, st),
            "status_bucket": bucket,
            "status_bucket_label": _bucket_label_zh(bucket),
            "is_executable_seam": True,
            "tasks": [],
            "combines_from": [],
        }
        merge_nodes.append(mnode)
        _register_node(mnode)

    xintegr_src = _as_list((arch_view or {}).get("xintegr"))
    has_module_merges = bool(merge_nodes)
    for x in xintegr_src:
        if not isinstance(x, dict):
            continue
        xid = str(x.get("node_id") or x.get("task_id") or "")
        if not xid:
            continue
        src_ids = [mid for mid in _as_str_list(x.get("module_ids")) if mid in module_by_id]
        st = str(x.get("state") or "PENDING").upper()
        receipt = x.get("seam_receipt") if isinstance(x.get("seam_receipt"), dict) else None
        checks = _as_str_list(x.get("checks"))
        is_exec = bool(
            xid.upper().startswith("XINTEG-STATIC")
            or receipt is not None
            or x.get("group_id")
            or any(c.startswith("SEAM.") for c in checks)
            or not has_module_merges
        )
        effective_st = str((receipt or {}).get("status") or st).upper()
        bucket = _status_bucket(effective_st)
        constituents = [{"id": mid, "module_id": mid, "title": module_by_id[mid]["title"], "status_bucket": module_by_id[mid]["status_bucket"]} for mid in src_ids]
        x_entry = {
            "id": xid,
            "kind": "join",
            "task_id": xid,
            "node_type": "xintegr",
            "title": str(x.get("title") or xid),
            "source_module_ids": src_ids,
            "source_modules": constituents,
            "constituents": constituents,
            "trigger_task_ids": _as_str_list(x.get("trigger_task_ids")),
            "symbols": _as_str_list(x.get("symbols")),
            "checks": checks,
            "state": effective_st,
            "state_label": TASK_STATE_ZH.get(effective_st, effective_st),
            "status_bucket": bucket,
            "status_bucket_label": _bucket_label_zh(bucket),
            "is_executable_seam": is_exec,
            "seam_receipt": receipt,
            "diagnosis": x.get("diagnosis"),
            "tasks": [],
            "combines_from": [],
        }
        if is_exec:
            merge_nodes.append(x_entry)
            _register_node(x_entry)
        else:
            fine_xintegr_nodes.append(x_entry)

    # 4. Global runtime integration node (INTEG-RUNTIME, when present)
    runtime_node_id: Optional[str] = None
    if runtime_integ is not None:
        rt_id = str(runtime_integ["task_id"])
        rt_st = str(runtime_integ.get("state") or "PENDING").upper()
        rt_bucket = _status_bucket(rt_st)
        prod_total = len([g for g in groups_out if g.get("group_kind") in ("production", "bootstrap")])
        prod_merged = sum(1 for g in groups_out if g.get("group_kind") in ("production", "bootstrap") and g.get("status") == "MILESTONE_ACTIVE")
        runtime_node_id = rt_id
        _register_node({
            "id": rt_id,
            "kind": "join",
            "task_id": rt_id,
            "node_type": "runtime_merge",
            "title": "全局运行时总合流",
            "subtitle": f"全模块装配与运行基线 · {engine_label}",
            "state": rt_st,
            "state_label": TASK_STATE_ZH.get(rt_st, rt_st),
            "status_bucket": rt_bucket,
            "status_bucket_label": _bucket_label_zh(rt_bucket),
            "merged_groups": prod_merged,
            "total_groups": prod_total,
            "head_commit_short": l3_integ.get("head_commit_short"),
            "tasks": [],
            "constituents": [],
            "combines_from": [],
        })

    # 5. Final Deliverable / QA-FINAL terminal node
    qa_node = qa_out[0] if qa_out else None
    qa_tid = qa_node["task_id"] if qa_node else "QA-FINAL"
    qa_st = str((qa_node or {}).get("state") or "PENDING").upper()
    proj_st = str(_enum_value(getattr(session, "project_state", "")) or "")
    qa_passed = qa_summary.get("passed") if isinstance(qa_summary.get("passed"), bool) else (qa_st == "SUCCEEDED" or proj_st == "RELEASED")
    release_tag = l3_comp.get("release_tag") or (qa_summary.get("release_tag") if isinstance(qa_summary, dict) else None)
    ver_mode = str((qa_summary or {}).get("verification_mode") or "").lower() or None
    real_entry = (qa_summary or {}).get("real_entry") if isinstance((qa_summary or {}).get("real_entry"), dict) else None
    real_entry_passed = real_entry.get("passed") if isinstance(real_entry, dict) else None
    if proj_st == "RELEASED":
        deliv_bucket = "resolved"
        deliv_label = "已产出最终交付包"
    elif proj_st == "QA_FAILED" or qa_st in FAILED_TASK_STATES:
        deliv_bucket = "blocked"
        deliv_label = "终检未通过"
    elif proj_st == "AWAITING_RELEASE" or qa_st == "SUCCEEDED":
        deliv_bucket = "resolved"
        deliv_label = "终检通过 · 待封版"
    elif qa_st in IN_FLIGHT_TASK_STATES or str(l3_integ.get("state") or "") == "QA_FINAL_RUNNING":
        deliv_bucket = "running"
        deliv_label = "终检验收中"
    else:
        deliv_bucket = "queued"
        deliv_label = "等待上游合流"

    prod_total_all = len([g for g in groups_out if g.get("group_kind") in ("production", "bootstrap", "integration")])
    prod_done_all = sum(1 for g in groups_out if g.get("group_kind") in ("production", "bootstrap", "integration") and g.get("status") == "MILESTONE_ACTIVE")
    final_deliverable = {
        "id": "FINAL-DELIVERABLE",
        "kind": "deliverable",
        "task_id": qa_tid,
        "node_type": "deliverable",
        "title": "最终可玩交付产物",
        "project_id": project_id,
        "project_name": project_name or project_id,
        "spec_version": spec_version,
        "engine_plugin_id": engine_id,
        "engine_label": engine_label,
        "project_state": proj_st,
        "state": qa_st,
        "state_label": deliv_label,
        "status_bucket": deliv_bucket,
        "status_bucket_label": _bucket_label_zh(deliv_bucket),
        "integration_state": l3_integ.get("state"),
        "merged_groups": prod_done_all,
        "total_groups": prod_total_all,
        "head_commit_short": l3_integ.get("head_commit_short") or (str(l3_comp.get("head_commit") or "")[:8] or None),
        "qa_passed": qa_passed if (qa_summary or proj_st in ("RELEASED", "AWAITING_RELEASE", "QA_FAILED")) else None,
        "release_eligible": (qa_summary or {}).get("release_eligible"),
        "verification_mode": ver_mode,
        "real_entry_passed": real_entry_passed,
        "release_tag": release_tag,
        "report_ref": getattr(session, "qa_final_report_ref", None) or l3_comp.get("report_ref"),
        "artifact_summary": (
            f"已封版 {release_tag} · {engine_label}"
            if release_tag
            else (
                f"{engine_label} · 已合流 {prod_done_all}/{prod_total_all} 组"
                if prod_total_all
                else f"{engine_label} · 终验交付包"
            )
        ),
        "tasks": [],
        "constituents": [],
        "combines_from": [],
    }
    _register_node(final_deliverable)

    # 6. Extract additional direct cross-node task dependencies from session.tasks / session.edges
    #    (automatically captures arbitrary topologies like JoinA -> Module4 or Module1 -> Module3
    #     even when architecture_plan didn't explicitly repeat them!)
    for tid, t in sorted(tasks.items()):
        dst_nid = task_owner_node.get(tid)
        if not dst_nid or dst_nid in ("BOOTSTRAP", runtime_node_id, "FINAL-DELIVERABLE"):
            continue
        dst_node = node_by_id.get(dst_nid)
        if not dst_node or dst_node.get("node_type") in ("module_merge", "xintegr"):
            continue
        for dep_tid in _as_str_list(t.get("depends_on")):
            src_nid = task_owner_node.get(dep_tid)
            if not src_nid or src_nid == dst_nid or src_nid == "BOOTSTRAP":
                continue
            hard_dep_pairs.append((src_nid, dst_nid, f"任务前置依赖：{dep_tid} → {tid}"))

    # 7. Assemble unified directed DAG edges with strict acyclic-spine guarantee
    edges_out: List[Dict[str, Any]] = []
    seen_pair_rel: set[Tuple[str, str, str]] = set()
    seen_any_pair: set[Tuple[str, str]] = set()
    spine_adj: Dict[str, List[str]] = defaultdict(list)

    def _add_edge(
        src: str,
        dst: str,
        relation: str,
        label: str,
        *,
        symbols: Optional[List[str]] = None,
        rationale: str = "",
        is_primary: bool = True,
        allow_back_cycle: bool = True,
    ) -> Optional[Dict[str, Any]]:
        if not src or not dst or src == dst:
            return None
        if src not in node_by_id or dst not in node_by_id:
            return None
        key = (src, dst, relation)
        if key in seen_pair_rel:
            return None
        would_cycle = _can_reach(spine_adj, dst, src)
        if would_cycle and not allow_back_cycle:
            return None
        seen_pair_rel.add(key)
        seen_any_pair.add((src, dst))
        directed = not would_cycle
        if directed:
            spine_adj[src].append(dst)
        entry = {
            "id": f"e-{len(edges_out) + 1:03d}",
            "from": src,
            "to": dst,
            "relation": relation,
            "kind": relation,  # compat alias
            "label": label,
            "symbols": list(symbols or []),
            "rationale": rationale,
            "directed": directed,
            "is_primary": bool(is_primary and directed),
            "is_cyclic_back": bool(would_cycle),
        }
        edges_out.append(entry)
        return entry

    # Tier 1: Hard dependencies (module_depends_on + cross-node task depends_on)
    hard_dedup: Dict[Tuple[str, str], str] = {}
    for src, dst, lbl in hard_dep_pairs:
        if src in node_by_id and dst in node_by_id and src != dst:
            hard_dedup.setdefault((src, dst), lbl)
    for (src, dst), lbl in sorted(hard_dedup.items()):
        _add_edge(src, dst, "dependency", lbl, is_primary=True, allow_back_cycle=False)

    # Tier 2: Directed producer -> consumer contract & arbitration links between modules
    # Sort deterministically: arbitration first, then higher symbol count, then lexicographical
    cross_items = sorted(
        cross_pair_map.values(),
        key=lambda r: (0 if r["has_arbitration"] else 1, -len(r["symbols"]), r["from"], r["to"]),
    )
    for rec in cross_items:
        src, dst = rec["from"], rec["to"]
        if (src, dst) in seen_any_pair:
            continue
        rel = "arbitration" if rec["has_arbitration"] else "combine"
        syms = rec["symbols"]
        sym_preview = "、".join(syms[:3]) + (f" 等 {len(syms)} 项" if len(syms) > 3 else "")
        if rel == "arbitration":
            lbl = f"结合与仲裁：{src} → {dst}" + (f"（{sym_preview}）" if sym_preview else "")
        else:
            lbl = f"结合前置模块：{src} → {dst}" + (f"（消费 {sym_preview}）" if sym_preview else "")
        _add_edge(
            src,
            dst,
            rel,
            lbl,
            symbols=syms,
            rationale="；".join(rec["rationales"][:2]),
            is_primary=True,
            allow_back_cycle=True,
        )

    # Tier 3: Module Merge / Join edges (constituents -> merge node)
    module_connected_to_merge: set[str] = set()
    for mn in merge_nodes:
        rel = "merge" if mn["node_type"] == "module_merge" else "seam"
        for src_mid in mn.get("source_module_ids") or []:
            if src_mid in node_by_id:
                _add_edge(
                    src_mid,
                    mn["id"],
                    rel,
                    f"{src_mid} 合并入 {mn['title']}",
                    is_primary=True,
                    allow_back_cycle=False,
                )
                module_connected_to_merge.add(src_mid)

    # Tier 4: Bootstrap dispatch ONLY to true entry roots (nodes with no non-bootstrap upstream in spine)
    if has_bootstrap:
        has_non_boot_in: set[str] = set()
        for src, outs in spine_adj.items():
            if src == "BOOTSTRAP":
                continue
            for dst in outs:
                has_non_boot_in.add(dst)
        root_targets = [m["id"] for m in module_nodes if m["id"] not in has_non_boot_in]
        if not root_targets:
            root_targets = [mn["id"] for mn in merge_nodes if mn["id"] not in has_non_boot_in]
        if not root_targets and runtime_node_id:
            root_targets = [runtime_node_id]
        if not root_targets:
            root_targets = ["FINAL-DELIVERABLE"]
        for dst in root_targets:
            _add_edge(
                "BOOTSTRAP",
                dst,
                "dispatch",
                f"技术定型完成 → 启动 {dst}",
                is_primary=True,
                allow_back_cycle=False,
            )

    # Tier 5: Convergence to runtime_merge / FINAL-DELIVERABLE for any open leaf nodes
    terminal_sink = runtime_node_id or "FINAL-DELIVERABLE"
    # Any merge node that doesn't already feed another module/join connects to terminal_sink
    for mn in merge_nodes:
        mid = mn["id"]
        has_downstream_work = any(
            dst not in (runtime_node_id, "FINAL-DELIVERABLE")
            for dst in spine_adj.get(mid, ())
        )
        if not has_downstream_work:
            _add_edge(
                mid,
                terminal_sink,
                "converge" if runtime_node_id else "deliver",
                f"{mn['title']} → 汇入总合流" if runtime_node_id else f"{mn['title']} → 终验交付",
                is_primary=True,
                allow_back_cycle=False,
            )

    # Any module not connected to a merge node and without downstream module/join feeds terminal_sink
    for m in module_nodes:
        mid = m["id"]
        if mid in module_connected_to_merge:
            continue
        if not spine_adj.get(mid):
            _add_edge(
                mid,
                terminal_sink,
                "converge" if runtime_node_id else "deliver",
                f"{mid} → 汇入总合流" if runtime_node_id else f"{mid} → 终验交付",
                is_primary=True,
                allow_back_cycle=False,
            )

    if runtime_node_id:
        _add_edge(
            runtime_node_id,
            "FINAL-DELIVERABLE",
            "deliver",
            "全局合流通过 → 终验并产出最终文件",
            is_primary=True,
            allow_back_cycle=False,
        )

    # 8. Populate combines_from[] on every module/node from real incoming module edges
    for e in edges_out:
        if e["relation"] not in ("dependency", "combine", "arbitration"):
            continue
        src_node = node_by_id.get(e["from"])
        dst_node = node_by_id.get(e["to"])
        if not src_node or not dst_node:
            continue
        if src_node["id"] == "BOOTSTRAP":
            continue
        dst_node["combines_from"].append({
            "id": src_node["id"],
            "title": src_node.get("title") or src_node["id"],
            "relation": e["relation"],
            "symbols": e.get("symbols") or [],
            "rationale": e.get("rationale") or e.get("label") or "",
        })

    # Summary counts across all real tasks
    bucket_counts = {"resolved": 0, "running": 0, "queued": 0, "blocked": 0}
    for t in tasks.values():
        b = _status_bucket(t.get("state"), done=_arch_task_is_done(t))
        bucket_counts[b] += 1

    return {
        "schema_version": "workflow-dag/v2",
        "project_id": project_id,
        "project_name": project_name or project_id,
        "spec_version": spec_version,
        "nodes": nodes_out,
        "edges": edges_out,
        "fine_xintegr": fine_xintegr_nodes,
        "final_deliverable": final_deliverable,
        "station_fallback": _build_station_fallback(tasks, overview),
        "counts": {
            **bucket_counts,
            "total_tasks": len(tasks),
            "nodes_total": len(nodes_out),
            "edges_total": len(edges_out),
            "modules_total": len(module_nodes),
            "merge_nodes_total": len(merge_nodes),
            "fine_xintegr_total": len(fine_xintegr_nodes),
        },
    }
