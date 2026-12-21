from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Dict, List, Tuple

from .schemas import DeliberationError, DeliberationSession, DeltaRfcInput


def _stable_hash(obj: Any) -> str:
    payload = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def bump_spec_version(current: str, delta_tier: str) -> str:
    """语义化升版：Tier A -> patch/minor，Tier B -> minor，Tier C -> major。"""
    m = re.match(r"^v?(\d+)\.(\d+)\.(\d+)$", current.strip())
    if not m:
        return f"{current}-next"
    major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if delta_tier == "TIER_C_CORE_PIVOT":
        return f"v{major + 1}.0.0"
    if delta_tier == "TIER_B_CHAPTER_EXTEND":
        return f"v{major}.{minor + 1}.0"
    return f"v{major}.{minor + 1}.0" if patch == 0 else f"v{major}.{minor}.{patch + 1}"


def compute_deterministic_diff_summary(
    old_session: DeliberationSession,
    new_session: DeliberationSession,
    *,
    change_request_id: str,
    delta_tier: str,
    reason_overrides: Dict[str, str] | None = None,
) -> Dict[str, Any]:
    """
    $0 Python 确定性生成 diff_summary.yaml：
    - 精确对比新旧两版四张纯需求表的逐条 req_id 哈希与上栏 global_constraints 哈希；
    - 杜绝 LLM 手写漏标 unchanged_ids 或错标 global_constraints_changed。
    """
    old_reqs = old_session.step3.reduced_requirements
    new_reqs = new_session.step3.reduced_requirements
    reasons = reason_overrides or {}

    gc_changed = False
    old_items: Dict[str, Tuple[str, str]] = {}  # req_id -> (discipline, hash)
    new_items: Dict[str, Tuple[str, str]] = {}

    for disc in ("system", "narrative", "art", "audio"):
        old_tbl = old_reqs.get(disc, {})  # type: ignore[arg-type]
        new_tbl = new_reqs.get(disc, {})  # type: ignore[arg-type]
        if _stable_hash(old_tbl.get("global_constraints", {})) != _stable_hash(new_tbl.get("global_constraints", {})):
            gc_changed = True
        for item in old_tbl.get("stage_deliverables", []):
            old_items[str(item["req_id"])] = (disc, _stable_hash(item))
        for item in new_tbl.get("stage_deliverables", []):
            new_items[str(item["req_id"])] = (disc, _stable_hash(item))

    added_ids = sorted(rid for rid in new_items if rid not in old_items)
    deprecated_ids = sorted(rid for rid in old_items if rid not in new_items)
    modified_ids: List[Dict[str, str]] = []
    unchanged_ids: List[str] = []

    for rid in sorted(set(old_items) & set(new_items)):
        disc, new_h = new_items[rid]
        _, old_h = old_items[rid]
        if old_h != new_h:
            modified_ids.append(
                {
                    "req_id": rid,
                    "discipline": disc,
                    "reason": reasons.get(rid, f"Delta RFC ({change_request_id}) 局部修订"),
                }
            )
        else:
            unchanged_ids.append(rid)

    return {
        "schema_version": "diff_summary/v1",
        "project_id": new_session.project_id,
        "from_version": old_session.spec_version,
        "to_version": new_session.spec_version,
        "change_request_id": change_request_id,
        "delta_tier": delta_tier,
        "global_constraints_changed": gc_changed,
        "changes": {
            "added_ids": added_ids,
            "modified_ids": modified_ids,
            "deprecated_ids": deprecated_ids,
            "unchanged_ids": unchanged_ids,
        },
    }


def summarize_rfc_capability_constraints(rfc: DeltaRfcInput) -> Dict[str, Any]:
    """Summarize ``proven_capabilities`` & ``capability_boundary`` from ``change_request/v2``."""
    grouped: Dict[str, List[str]] = {
        "seam_verified": [],
        "solo_and_merged": [],
        "solo_only": [],
    }
    for entry in getattr(rfc, "proven_capabilities", None) or []:
        if not isinstance(entry, dict):
            continue
        rid = str(entry.get("req_id") or "").strip()
        scope = str(entry.get("verified_scope") or "solo_only").strip()
        if not rid:
            continue
        bucket = grouped.setdefault(scope, [])
        if rid not in bucket:
            bucket.append(rid)
    boundary = getattr(rfc, "capability_boundary", None) or {}
    works = [str(x).strip() for x in (boundary.get("what_works_reliably") or []) if str(x).strip()] if isinstance(boundary, dict) else []
    fails = [str(x).strip() for x in (boundary.get("what_fails_reliably") or []) if str(x).strip()] if isinstance(boundary, dict) else []
    return {
        "schema_version": str(getattr(rfc, "schema_version", "change_request/v1")),
        "proven_by_scope": grouped,
        "proven_req_ids": sorted({rid for items in grouped.values() for rid in items}),
        "what_works_reliably": works,
        "what_fails_reliably": fails,
    }


def apply_tier_a_local_delta(
    session: DeliberationSession,
    rfc: DeltaRfcInput,
) -> Dict[str, str]:
    """
    Tier A · 局部口径 / 验收 / 数值补清：
    基于持久化树源码快照（step3.system_fills / world_fills）精准定位受影响 req_id 做局部修订，
    保留所有未受影响节点 100% 不动。消费 ``change_request/v2`` 时同时携带能力边界保留约束。
    """
    impacted = set(rfc.impacted_req_ids)
    if not impacted:
        raise DeliberationError("ERR_DELTA_EMPTY_IMPACT", "Tier A Delta RFC 至少需指定 1 个受影响 req_id。")

    cap_summary = summarize_rfc_capability_constraints(rfc)
    is_v2 = cap_summary["schema_version"] == "change_request/v2"
    boundary_note = ""
    if is_v2 and (cap_summary["what_works_reliably"] or cap_summary["proven_by_scope"].get("seam_verified")):
        parts: List[str] = []
        if cap_summary["proven_by_scope"].get("seam_verified"):
            parts.append("已过接缝保留=" + ",".join(sorted(cap_summary["proven_by_scope"]["seam_verified"])))
        if cap_summary["what_works_reliably"]:
            parts.append("稳定能力=" + "；".join(cap_summary["what_works_reliably"]))
        boundary_note = f"[CAPABILITY_BOUNDARY {rfc.request_id}] " + " | ".join(parts)

    reasons: Dict[str, str] = {}
    delta_note = f"[RFC {rfc.request_id}] {rfc.requested_delta}"

    # 1. 检查主干①系统节点
    for sf in session.step3.system_fills.values():
        if sf.system_deliverable.req_id in impacted:
            sf.system_deliverable.business_rules.append(delta_note)
            if boundary_note:
                sf.system_deliverable.business_rules.append(boundary_note)
            sf.system_deliverable.acceptance_criteria.append(
                f"[{sf.system_deliverable.req_id}-AC{len(sf.system_deliverable.acceptance_criteria) + 1}][HARD] 已按 {rfc.request_id} 生效：{rfc.requested_delta}"
            )
            reasons[sf.system_deliverable.req_id] = rfc.requested_delta
        for cd in sf.common_deliverables:
            if cd.req_id in impacted:
                cd.deliverable_spec = f"{cd.deliverable_spec} {delta_note}" + (f" {boundary_note}" if boundary_note else "")
                reasons[cd.req_id] = rfc.requested_delta

    # 2. 检查主干②场景节点
    for wf in session.step3.world_fills.values():
        for d in wf.deliverables:
            if d.req_id in impacted:
                d.deliverable_spec = f"{d.deliverable_spec} {delta_note}" + (f" {boundary_note}" if boundary_note else "")
                d.acceptance_criteria.append(
                    f"[{d.req_id}-AC{len(d.acceptance_criteria) + 1}][HARD] 已按 {rfc.request_id} 生效：{rfc.requested_delta}"
                )
                reasons[d.req_id] = rfc.requested_delta

    if not reasons:
        raise DeliberationError(
            "ERR_DELTA_TARGET_NOT_FOUND",
            f"在树快照中未定位到受影响条目：{sorted(impacted)}。",
        )
    return reasons
