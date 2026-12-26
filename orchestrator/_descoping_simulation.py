"""Internal report validation, CPM simulation planner, and outcome builders for ``orchestrator.descoping``."""

from __future__ import annotations

import copy
import math
import re
from typing import Any, Dict, List, Mapping, Optional, Tuple

from .cpm import compute_cpm  # noqa: F401 - fallback when module used standalone
from ._descoping_state import (
    L3_NOT_STARTED_STATE,
    SCHEMA_VERSION,
    STARTABLE_STATES,
    TIER_INDEX,
    TIERS,
    _RANK_OTHER,
    _arch_index,
    _as_bool,
    _candidate_rank,
    _descoping_mod,
    _enum_str,
    _field,
    _hard_protected,
    _module_id_for,
    _quality_contract,
    _rec_steps,
    _rec_tier,
    _strict_number,
    _to_float,
    _valid_from,
)


def _validate_report(report: Any) -> Tuple[Optional[float], Optional[float], Optional[Dict[str, Any]], List[str]]:
    """校验 E12 调度压力报告。返回 (available, estimated, item_states, errors)。

    旧式报告（只有 capacity / paused / active_freezes，没有 available_hours / estimated_remaining_hours）
    信息不足：errors 非空，由 plan_descoping 返回 status="invalid_report"（不抛异常、不改任何 tiers）。
    """
    errors: List[str] = []
    if not isinstance(report, dict):
        return None, None, None, [f"report 必须是对象/dict（实际 {type(report).__name__}）"]

    has_available = "available_hours" in report and report.get("available_hours") is not None
    has_estimated = "estimated_remaining_hours" in report and report.get("estimated_remaining_hours") is not None
    available: Optional[float] = None
    estimated: Optional[float] = None

    if not has_available:
        errors.append(
            "缺少 available_hours：旧式/信息不足报告（仅 capacity/paused/active_freezes 等）不自动减重，等待 L3 提供更完整的 schedule_pressure_report"
        )
    else:
        available = _strict_number(report.get("available_hours"))
        if available is None:
            errors.append("available_hours 必须是有限数值（number）")
        elif available <= 0:
            errors.append("available_hours 必须 > 0（可用工时为 0 或负数无法据此减重）")
            available = None

    if not has_estimated:
        errors.append("缺少 estimated_remaining_hours：无法判断剩余工作量缺口，不自动减重")
    else:
        estimated = _strict_number(report.get("estimated_remaining_hours"))
        if estimated is None:
            errors.append("estimated_remaining_hours 必须是有限数值（number）")
        elif estimated < 0:
            errors.append("estimated_remaining_hours 必须 >= 0")
            estimated = None

    item_states: Optional[Dict[str, Any]] = None
    raw_items = report.get("item_states")
    if raw_items is not None:
        if isinstance(raw_items, dict):
            item_states = {str(k): v for k, v in raw_items.items()}
        else:
            errors.append("item_states 必须为 {task_id: 状态} 对象（可省略）")

    return available, estimated, item_states, errors


def _norm_item_state(value: Any) -> str:
    text = _enum_str(value).strip().upper()
    return text or L3_NOT_STARTED_STATE


class _Planner:
    """一次 plan_descoping 调用的内部规划器：持有任务元数据、配额、CPM 缓存与授权评估。"""

    def __init__(
        self,
        session_tasks: Dict[str, Any],
        architecture: Any,
        policy: Dict[str, Any],
        lead_pillars: List[str],
        item_states: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.session_tasks = session_tasks
        self.architecture = architecture
        self.policy = policy
        self.lead_pillars = list(lead_pillars or [])
        self.item_states = item_states
        self.meta = self._build_meta()
        self.production_ids = sorted(
            tid for tid, m in self.meta.items() if not _hard_protected(tid, m["kind"], policy)[0]
        )
        self._cache: Dict[Any, Dict[str, Any]] = {}

    # -- 元数据 ---------------------------------------------------------

    def _build_meta(self) -> Dict[str, Dict[str, Any]]:
        modules, arch_tasks, module_of = _arch_index(self.architecture)
        meta: Dict[str, Dict[str, Any]] = {}
        for tid, task in self.session_tasks.items():
            tid_s = str(tid)
            at = arch_tasks.get(tid_s) or {}
            mid = _module_id_for(tid_s, at, module_of)
            if not mid:
                mid = str(_field(task, "module_id") or _field(task, "gdd_ref") or "")
            mod = modules.get(mid) or {}
            kind = _enum_str(_field(at, "kind") or _field(task, "kind")).strip().upper()
            priority = _enum_str(_field(at, "priority") or _field(task, "priority") or "P0").strip().upper() or "P0"
            title = str(_field(at, "title") or _field(task, "title") or tid_s)
            base = _to_float(_field(at, "estimate_hours"))
            if base is None:
                # 真实 arch-plan/v1 的 tasks 不带 estimate_hours（基准工时在 session.tasks 上）→ 回退。
                base = _to_float(_field(task, "estimate_hours"))
            core_raw = mod.get("core") if mod else None
            if core_raw is None and mod:
                core_raw = mod.get("is_core")
            meta[tid_s] = {
                "task_id": tid_s,
                "title": title,
                "kind": kind,
                "priority": priority,
                "module_id": mid,
                "module_known": bool(mod),
                "core": _as_bool(core_raw, False) if mod else False,
                "pillar": str(mod.get("pillar") or _field(at, "pillar") or ""),
                "base_hours": base,
                "l2_state": _enum_str(_field(task, "state")).strip().upper(),
                "arch_task": at,
            }
        return meta

    # -- 配额 / 统计 -----------------------------------------------------

    def quota_info(self) -> Dict[str, Any]:
        pc = len(self.production_ids)
        ratio = float(self.policy["max_descoped_ratio"])
        q0_ratio = float(self.policy["max_q0_ratio"])
        max_steps = int(self.policy["max_steps_per_task"])
        quota_max = int(math.floor(ratio * pc + 1e-9)) if pc > 0 else 0
        quota_max = max(0, min(pc, quota_max))
        q0_cap = max(1, int(math.ceil(q0_ratio * pc - 1e-9))) if pc > 0 else 0
        q0_cap = max(0, min(pc, q0_cap))
        return {
            "production_count": pc,
            "quota_max": quota_max,
            "q0_cap": q0_cap,
            "q0_ratio": q0_ratio,
            "ratio": ratio,
            "max_steps_per_task": max_steps,
            "total_step_cap": pc * max_steps,
        }

    def counts(self, tiers: Mapping[str, Any]) -> Dict[str, int]:
        descoped = 0
        q0 = 0
        steps = 0
        for tid in self.production_ids:
            rec = tiers.get(tid)
            tier = _rec_tier(rec)
            if tier != "Q3":
                descoped += 1
            if tier == "Q0":
                q0 += 1
            steps += _rec_steps(rec, tier)
        return {"descoped": descoped, "q0": q0, "steps_used": steps}

    # -- 工时 / CPM ------------------------------------------------------

    def overrides_for(self, tiers: Mapping[str, Any]) -> Dict[str, float]:
        factors = self.policy["factors"]
        out: Dict[str, float] = {}
        for tid, rec in (tiers or {}).items():
            tier = _rec_tier(rec)
            if tier == "Q3":
                continue
            m = self.meta.get(str(tid))
            if not m or m.get("base_hours") is None:
                continue
            out[str(tid)] = round(max(0.0, float(m["base_hours"]) * float(factors[tier])), 2)
        return out

    def bundle(self, overrides: Mapping[str, float]) -> Dict[str, Any]:
        """对当前 session 任务深拷贝后重算 CPM（带缓存）；返回 cp / total / critical / slack。"""
        key = tuple(sorted((str(k), round(float(v), 4)) for k, v in (overrides or {}).items()))
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        tasks = [copy.deepcopy(t) for t in self.session_tasks.values()]
        if not tasks:
            info: Dict[str, Any] = {"cp": 0.0, "total": 0.0, "critical": set(), "slack": {}, "main_path": []}
        else:
            summary = _descoping_mod().compute_cpm(
                tasks,
                self.lead_pillars,
                duration_overrides={str(k): float(v) for k, v in (overrides or {}).items()},
            )
            info = {
                "cp": round(float(summary.cp_length_hours), 2),
                "total": round(float(summary.total_all_hours), 2),
                "critical": {t.task_id for t in tasks if getattr(t, "is_critical", False)},
                "slack": {t.task_id: round(float(getattr(t, "slack", 0.0) or 0.0), 2) for t in tasks},
                "main_path": list(summary.main_path or []),
            }
        self._cache[key] = info
        return info

    # -- 授权评估 --------------------------------------------------------

    def evaluate(self, tid: str, tiers: Mapping[str, Any], counts: Mapping[str, int]) -> Dict[str, Any]:
        """评估"该任务再降一档"的授权。返回 {kind: eligible|forbidden, to_tier, authorization, reason, rank}。"""
        m = self.meta.get(tid)
        cur_tier = _rec_tier(tiers.get(tid))

        def forbidden(to_tier: Optional[str], reason: str) -> Dict[str, Any]:
            return {"kind": "forbidden", "to_tier": to_tier, "authorization": None, "reason": reason, "rank": _RANK_OTHER}

        if m is None:
            return forbidden(None, "任务不在当前 session.tasks 中")
        if cur_tier == "Q0":
            return forbidden("Q0", "已处于最低档 Q0，无可再降")
        to_tier = TIERS[TIER_INDEX[cur_tier] + 1]

        hard, hreason = _hard_protected(tid, m["kind"], self.policy)
        if hard:
            return forbidden(to_tier, hreason)

        if m["priority"] == "P0":
            return forbidden(to_tier, "P0 任务不可减重（任何降档均禁止）")
        if m["priority"] not in ("P1", "P2"):
            return forbidden(to_tier, f"优先级 {m['priority'] or '未知'} 不在可减重范围（仅 P1/P2）")

        # 只减尚未开工：L2 侧状态必须是 PENDING / READY
        if m["l2_state"] not in STARTABLE_STATES:
            return forbidden(
                to_tier,
                f"L2 状态 {m['l2_state'] or '未知'} 非尚未开工（仅 PENDING/READY 可减重；RUNNING/WAITING_VERIFY/WAITING_DECISION/SUCCEEDED/FAILED 等一律不可减）",
            )
        # 只减尚未开工：L3 item 状态（报告提供 item_states 时）必须是 QUEUED；未列出视为 QUEUED
        if self.item_states is not None:
            l3_state = _norm_item_state(self.item_states.get(tid, L3_NOT_STARTED_STATE))
            if l3_state != L3_NOT_STARTED_STATE:
                return forbidden(
                    to_tier,
                    f"执行层 item 状态为 {l3_state}（非 QUEUED），已开工/已终结任务不可减重",
                )

        base = m.get("base_hours")
        if base is None or float(base) <= 0:
            return forbidden(to_tier, "architecture 缺少有效的 estimate_hours（缺失或 ≤ 0），无法计算减重工时")

        # core 模块任务最多降到 protect_core_below（默认 Q2）
        if m["core"]:
            floor = self.policy["protect_core_below"]
            if TIER_INDEX[to_tier] > TIER_INDEX[floor]:
                return forbidden(
                    to_tier,
                    f"core 模块 {m['module_id'] or '?'} 的任务最多降到 {floor}（protect_core_below），目标 {to_tier} 被禁止",
                )

        qi = self.quota_info()
        max_steps = int(self.policy["max_steps_per_task"])
        used_steps = _rec_steps(tiers.get(tid), cur_tier)
        if used_steps + 1 > max_steps:
            return forbidden(
                to_tier,
                f"已达每任务最大降档步数 max_steps_per_task={max_steps}（已降 {used_steps} 档）",
            )
        if counts["steps_used"] + 1 > qi["total_step_cap"]:
            return forbidden(
                to_tier,
                f"已达总降档步数上限 {qi['total_step_cap']}（生产任务数 {qi['production_count']} × 每任务 {max_steps} 步）",
            )

        # 配额：离开 Q3 的生产任务唯一数 ≤ floor(max_descoped_ratio * 生产任务数)
        if cur_tier == "Q3" and counts["descoped"] + 1 > qi["quota_max"]:
            return forbidden(
                to_tier,
                f"减重配额已满：已离开 Q3 的生产任务 {counts['descoped']}/{qi['quota_max']}（max_descoped_ratio={qi['ratio']} × 生产任务数 {qi['production_count']}，向下取整）",
            )
        # Q0 配额：累计 Q0 数 ≤ max(1, ceil(max_q0_ratio * 生产任务数))
        if to_tier == "Q0" and counts["q0"] + 1 > qi["q0_cap"]:
            return forbidden(
                to_tier,
                f"Q0 累计配额已满：{counts['q0']}/{qi['q0_cap']}（max_q0_ratio={qi['q0_ratio']} × 生产任务数 {qi['production_count']}，向上取整至少 1）",
            )

        # 授权矩阵：Q0 一律 HUMAN；P2 自动；P1 人工
        if to_tier == "Q0" and self.policy.get("q0_requires_human", True):
            auth = "human"
        elif m["priority"] in self.policy["auto_priorities"]:
            auth = "auto"
        else:
            auth = "human"
        return {
            "kind": "eligible",
            "to_tier": to_tier,
            "authorization": auth,
            "reason": "",
            "rank": _candidate_rank(m["priority"], bool(m["core"])),
        }

    def build_change(
        self,
        tid: str,
        cur_tier: str,
        to_tier: str,
        authorization: str,
        cp_gain: float,
        gap_now: float,
        tiers: Mapping[str, Any],
    ) -> Dict[str, Any]:
        m = self.meta[tid]
        base = float(m["base_hours"])
        factors = self.policy["factors"]
        hours_before = round(base * float(factors[cur_tier]), 2)
        hours_after = round(base * float(factors[to_tier]), 2)
        steps_before = _rec_steps(tiers.get(tid), cur_tier)
        reason = _change_reason(
            priority=m["priority"],
            core=bool(m["core"]),
            module_id=m["module_id"],
            cur_tier=cur_tier,
            to_tier=to_tier,
            hours_before=hours_before,
            hours_after=hours_after,
            cp_gain=cp_gain,
            gap_now=gap_now,
            authorization=authorization,
        )
        return {
            "task_id": tid,
            "title": m["title"],
            "module_id": m["module_id"],
            "priority": m["priority"],
            "core": bool(m["core"]),
            "kind": m["kind"],
            "pillar": m["pillar"],
            "from_tier": cur_tier,
            "to_tier": to_tier,
            # 别名：兼容 engine._descoping_event_payload 读取的 from/to/cp_gain_hours 键
            "from": cur_tier,
            "to": to_tier,
            "authorization": authorization,
            "factor": factors[to_tier],
            "factor_from": factors[cur_tier],
            "base_hours": round(base, 2),
            "hours_before": hours_before,
            "hours_after": hours_after,
            "saved_hours": round(hours_before - hours_after, 2),
            "cp_gain_estimate_hours": round(cp_gain, 2),
            "cp_gain_hours": round(cp_gain, 2),
            "steps_before": steps_before,
            "steps_after": steps_before + 1,
            "quality_contract": _quality_contract(
                to_tier, core=bool(m["core"]), note=str(self.policy["tier_notes"].get(to_tier) or "")
            ),
            "reason": reason,
        }


def _change_reason(
    *,
    priority: str,
    core: bool,
    module_id: str,
    cur_tier: str,
    to_tier: str,
    hours_before: float,
    hours_after: float,
    cp_gain: float,
    gap_now: float,
    authorization: str,
) -> str:
    scope = f"core 模块 {module_id or '?'}" if core else f"非 core 模块 {module_id or '?'}"
    head = f"{priority} {scope}任务"
    if authorization == "auto":
        action = f"P2 自动降档 {cur_tier}→{to_tier}"
    elif to_tier == "Q0":
        action = f"Q0 存根/占位一律需人工审批：{cur_tier}→{to_tier}"
    elif core:
        action = f"core 任务受保护（最低 {to_tier if to_tier == 'Q2' else 'Q2'}），{cur_tier}→{to_tier} 需人工审批"
    else:
        action = f"{priority} 任务非自动档，{cur_tier}→{to_tier} 需人工审批"
    if cp_gain > 0:
        gain_txt = f"重算后关键路径缩短 {cp_gain:.2f}h"
    else:
        gain_txt = "当前非关键路径/并行路径未缩短（关键路径 0.00h），继续迭代"
    return (
        f"{head}：{action}；工时 {hours_before:.2f}→{hours_after:.2f}h（省 {hours_before - hours_after:.2f}h），"
        f"{gain_txt}；降档前缺口 {max(0.0, gap_now):.2f}h。"
    )


def _apply_tier(tiers: Dict[str, Any], change: Mapping[str, Any], at: str, proposal_id: Optional[str] = None) -> None:
    """把一条 change 写入（模拟或实际）tiers；保留原始 from，累计 steps。"""
    tid = str(change["task_id"])
    to_tier = str(change["to_tier"])
    prev = tiers.get(tid)
    prev_tier = _rec_tier(prev)
    steps = _rec_steps(prev, prev_tier) + 1
    rec: Dict[str, Any] = copy.deepcopy(prev) if isinstance(prev, dict) else {}
    raw_from = str(rec.get("from") or "").strip().upper()
    if _valid_from(raw_from, to_tier):
        from_tier = raw_from
    else:
        from_tier = str(change.get("from_tier") or "Q3").strip().upper()
        if not _valid_from(from_tier, to_tier):
            from_tier = "Q3"
    rec.update(
        {
            "tier": to_tier,
            "from": from_tier,
            "steps": steps,
            "authorization": str(change.get("authorization") or "human"),
            "updated_at": at,
        }
    )
    if proposal_id is not None:
        rec["proposal_id"] = str(proposal_id)
    else:
        rec.setdefault("proposal_id", None)
    tiers[tid] = rec


def _pick_best(
    planner: _Planner,
    tiers: Mapping[str, Any],
    counts: Mapping[str, int],
    overrides_cur: Mapping[str, float],
    cp_cur: float,
    bundle_cur: Mapping[str, Any],
    authorization: str,
) -> Optional[Dict[str, Any]]:
    """在当前（实际或模拟）状态上评估所有可行动作并选最优。

    选择键：``(tier_class, rank, -marginal, slack, -saved, task_id)``
    - ``tier_class=0``：本步能缩短关键路径（marginal > 0）；同档内严格按候选顺序 rank
      （P2 非 core → P1 非 core → P2 core → P1 core），再按边际收益大者优先；
    - ``tier_class=1``：单步边际为 0 **但任务当前在关键路径上**（多条并行关键路径时，单步只缩短其中
      一条不会立即降低总工期，需要成组降档后才能体现收益；按序继续迭代即可解锁）；
    - ``tier_class=2``：非关键路径且零边际——降它永远不会缩短关键路径，只会消耗配额与质量，不纳入
      自动/人工候选（避免"P2 非关键填充任务"吃掉配额导致关键 P1 候选被配额拦截）。
    """
    factors = planner.policy["factors"]
    best: Optional[Dict[str, Any]] = None
    allowed_auths = ("auto", "human") if authorization == "human" else (authorization,)
    for tid in planner.production_ids:
        ev = planner.evaluate(tid, tiers, counts)
        if ev["kind"] != "eligible" or ev["authorization"] not in allowed_auths:
            continue
        cur_tier = _rec_tier(tiers.get(tid))
        to_tier = ev["to_tier"]
        m = planner.meta[tid]
        base = float(m["base_hours"])
        cand_overrides = dict(overrides_cur)
        cand_overrides[tid] = round(max(0.0, base * float(factors[to_tier])), 2)
        cand_bundle = planner.bundle(cand_overrides)
        marginal = round(max(0.0, cp_cur - cand_bundle["cp"]), 2)
        hours_before = round(base * float(factors[cur_tier]), 2)
        hours_after = round(base * float(factors[to_tier]), 2)
        is_critical = tid in bundle_cur["critical"]
        slack = float(bundle_cur["slack"].get(tid, 0.0) or 0.0)
        if marginal > 0:
            tier_class = 0
        elif is_critical or slack <= 1e-6:
            tier_class = 1
        else:
            continue  # 非关键路径且零边际：不消耗配额/质量
        key = (
            tier_class,
            ev["rank"],
            -marginal,
            round(slack, 2),
            -round(max(0.0, hours_before - hours_after), 2),
            tid,
        )
        if best is None or key < best["key"]:
            best = {
                "key": key,
                "tid": tid,
                "cur_tier": cur_tier,
                "to_tier": to_tier,
                "marginal": marginal,
                "tier_class": tier_class,
                "overrides": cand_overrides,
                "bundle": cand_bundle,
            }
    return best


def _collect_forbidden(planner: _Planner, tiers: Mapping[str, Any], counts: Mapping[str, int]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for tid in sorted(planner.meta):
        ev = planner.evaluate(tid, tiers, counts)
        if ev["kind"] == "forbidden":
            m = planner.meta[tid]
            out.append(
                {
                    "task_id": tid,
                    "title": m["title"],
                    "priority": m["priority"],
                    "core": bool(m["core"]),
                    "kind": m["kind"],
                    "to_tier": ev["to_tier"],
                    "reason": ev["reason"],
                }
            )
    return out


def _supersede_pending(
    work: Dict[str, Any], at: str, *, superseded_by: Optional[str] = None, reason: str = "被新提案取代"
) -> List[str]:
    changed: List[str] = []
    for prop in work.get("proposals") or []:
        if not isinstance(prop, dict):
            continue
        if prop.get("status") != "pending":
            continue
        if superseded_by and prop.get("proposal_id") == superseded_by:
            continue
        prop["status"] = "superseded"
        task_ids = [
            str(c.get("task_id"))
            for c in (prop.get("changes") or [])
            if isinstance(c, dict) and c.get("task_id")
        ]
        prop["decision"] = {
            "decision": "superseded",
            "at": at,
            "decided_at": at,
            "reviewer": "system",
            "approved_task_ids": [],
            "rejected_task_ids": task_ids,
            "reason": reason,
            "superseded_by": superseded_by,
        }
        if prop.get("proposal_id"):
            changed.append(str(prop["proposal_id"]))
    return changed


def _next_seq(work: Dict[str, Any]) -> int:
    max_seen = 0
    for prop in work.get("proposals") or []:
        if not isinstance(prop, dict):
            continue
        match = re.match(r"^PROP-(\d+)$", str(prop.get("proposal_id") or ""))
        if match:
            max_seen = max(max_seen, int(match.group(1)))
    raw_seq = work.get("seq")
    try:
        seq = int(raw_seq or 0)
    except (TypeError, ValueError):
        seq = 0
    return max(seq, max_seen) + 1


def _compact_outcome(outcome: Mapping[str, Any]) -> Dict[str, Any]:
    """写入 history / proposal.outcome 的精简快照（去掉 report_echo / proposal / forbidden 明细）。"""
    keep = (
        "schema_version",
        "status",
        "errors",
        "gap_before_hours",
        "gap_after_hours",
        "residual_gap_hours",
        "projected_gap_after_hours",
        "need_gain_hours",
        "cp_before_hours",
        "cp_after_hours",
        "cp_gain_hours",
        "projected_cp_after_hours",
        "projected_cp_gain_hours",
        "total_hours_before",
        "total_hours_after",
        "total_saved_hours",
        "projected_total_hours_after",
        "projected_total_saved_hours",
        "available_hours",
        "estimated_remaining_hours",
        "applied",
        "pending",
        "proposal_id",
        "descoped_count",
        "descoped_ratio",
        "q0_count",
        "projected_descoped_count",
        "projected_q0_count",
        "quota_max",
        "q0_cap",
        "production_count",
        "max_steps_per_task",
        "total_step_cap",
        "steps_used",
        "message",
        "decided_at",
        "project_id",
    )
    out: Dict[str, Any] = {key: copy.deepcopy(outcome[key]) for key in keep if key in outcome}
    out["forbidden_count"] = len(outcome.get("forbidden") or [])
    return out


def _make_outcome(
    *,
    status: str,
    project_id: str,
    gap_before: float,
    gap_after: float,
    residual_gap: float,
    projected_gap: float,
    cp_before: float,
    cp_after: float,
    projected_cp: float,
    total_before: float,
    total_after: float,
    projected_total: float,
    available: float,
    estimated: float,
    applied: List[Dict[str, Any]],
    pending: List[Dict[str, Any]],
    forbidden: List[Dict[str, Any]],
    proposal: Optional[Dict[str, Any]],
    proposal_id: Optional[str],
    counts: Mapping[str, int],
    projected_counts: Mapping[str, int],
    quota: Mapping[str, Any],
    policy: Mapping[str, Any],
    message: str,
    report: Any,
    at: str,
    effective_estimated: Optional[float] = None,
    errors: Optional[List[str]] = None,
) -> Dict[str, Any]:
    pc = int(quota.get("production_count") or 0)
    descoped = int(counts.get("descoped") or 0)
    return {
        "schema_version": SCHEMA_VERSION,
        "status": status,
        "project_id": project_id,
        "errors": list(errors or []),
        "gap_before_hours": round(float(gap_before), 2),
        "gap_after_hours": round(float(gap_after), 2),
        "residual_gap_hours": round(float(residual_gap), 2),
        "projected_gap_after_hours": round(float(projected_gap), 2),
        "need_gain_hours": round(max(0.0, float(gap_before)), 2),
        "cp_before_hours": round(float(cp_before), 2),
        "cp_after_hours": round(float(cp_after), 2),
        "cp_gain_hours": round(float(cp_before) - float(cp_after), 2),
        "projected_cp_after_hours": round(float(projected_cp), 2),
        "projected_cp_gain_hours": round(float(cp_before) - float(projected_cp), 2),
        "cp_gain_with_pending_hours": round(float(cp_before) - float(projected_cp), 2),
        "total_hours_before": round(float(total_before), 2),
        "total_hours_after": round(float(total_after), 2),
        "total_saved_hours": round(float(total_before) - float(total_after), 2),
        "projected_total_hours_after": round(float(projected_total), 2),
        "projected_total_saved_hours": round(float(total_before) - float(projected_total), 2),
        "available_hours": round(float(available), 2),
        "estimated_remaining_hours": round(float(estimated), 2),
        "estimated_effective_hours": round(
            float(effective_estimated if effective_estimated is not None else estimated), 2
        ),
        "applied": copy.deepcopy(applied),
        "pending": copy.deepcopy(pending),
        "forbidden": copy.deepcopy(forbidden),
        "proposal": copy.deepcopy(proposal) if proposal is not None else None,
        "proposal_id": proposal_id,
        "descoped_count": descoped,
        "descoped_ratio": round(descoped / pc, 4) if pc > 0 else 0.0,
        "q0_count": int(counts.get("q0") or 0),
        "projected_descoped_count": int(projected_counts.get("descoped") or 0),
        "projected_q0_count": int(projected_counts.get("q0") or 0),
        "quota_max": int(quota.get("quota_max") or 0),
        "q0_cap": int(quota.get("q0_cap") or 0),
        "q0_max": int(quota.get("q0_cap") or 0),
        "production_count": pc,
        "max_steps_per_task": int(quota.get("max_steps_per_task") or 0),
        "total_step_cap": int(quota.get("total_step_cap") or 0),
        "steps_used": int(counts.get("steps_used") or 0),
        "policy": copy.deepcopy(dict(policy)),
        "message": message,
        "report_echo": copy.deepcopy(report),
        "report_valid": status != "invalid_report",
        "decided_at": at,
    }


def _append_stale_estimate_note(
    outcome: Dict[str, Any], estimated: float, cp_before: float, available: float
) -> None:
    """estimated 明显高于 L2 关键路径（多为状态已降档后 L3 仍报旧估计）时，在摘要末尾注明缺口口径。"""
    if estimated > cp_before + 0.005:
        gap_report = round(estimated - available, 2)
        gap_eff = round(cp_before - available, 2)
        note = (
            f"（注：L3 报告预计剩余 {estimated:.2f}h 高于当前档位下 L2 关键路径 {cp_before:.2f}h，"
            f"按 L2 关键路径口径计算缺口：有效预计 {cp_before:.2f}h − 可用 {available:.2f}h = {gap_eff:.2f}h；"
            f"报告原值缺口为 {gap_report:.2f}h）"
        )
        outcome["message"] = str(outcome.get("message") or "") + note
