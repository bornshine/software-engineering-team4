"""Internal planning loop and human proposal adjudication for ``orchestrator.descoping``."""

from __future__ import annotations

import copy
from typing import Any, Dict, List, Mapping, Optional, Tuple

from ._descoping_simulation import (
    _Planner,
    _append_stale_estimate_note,
    _apply_tier,
    _collect_forbidden,
    _compact_outcome,
    _make_outcome,
    _next_seq,
    _pick_best,
    _supersede_pending,
    _validate_report,
)
from ._descoping_state import (
    SCHEMA_VERSION,
    _arch_tasks,
    _empty_summary,
    _field,
    _lead_pillars,
    _normalize_state,
    _now,
    _rec_tier,
    _refresh_summary,
    _restore_task_schedule,
    _session_tasks,
    _snapshot_task_schedule,
    empty_state,
    policy_from_config,
)


def plan_descoping(
    session: Any,
    architecture: Any,
    report: Any,
    *,
    config: Optional[Mapping[str, Any]] = None,
    state: Optional[Dict[str, Any]] = None,
    now: Optional[str] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """根据调度压力报告规划减重，返回 (new_state, outcome)。纯函数：不改 session、不写盘。

    见模块 docstring。状态流转：
    - invalid_report：旧式/非法报告 → 不做任何减重（tiers/proposals 原样，仅记录 last_outcome）。
    - within_budget：有效缺口 ≤ 0 → 不改档位；旧 pending 提案标记 superseded。
    - auto_resolved：AUTO 步骤（P2 Q3→Q2、Q2→Q1）迭代填平缺口 → 应用并记录 applied。
    - awaiting_approval：AUTO 后仍不足，但合并 HUMAN 候选为 pending 提案后预计可填平。
    - cannot_meet：AUTO + 全部 HUMAN 候选（pending 提案）仍填不平 → 需扩容/延期/缩范围/人工决策。
    - 策略 enabled=false 且有缺口 → cannot_meet（不降档、不建提案）。

    缺口口径：`target = min(estimated_remaining_hours, cp_before)`（L3 报告与 L2 关键路径通常一致；
    若状态中已有降档而 L3 仍报旧值 → estimated > cp_before，以 L2 已降档后的关键路径为准，避免同一份陈旧报告
    反复加码降档；若 estimated < cp_before 则尊重 L3 的乐观估计）。有效缺口 gap = target - available；
    每步 auto/human 后用新 duration 重算 CPM，按 `gap_now = gap - (cp_before - cp_cur)` 继续迭代
    （只降非关键路径任务不会缩短关键路径 → 继续找能缩短关键路径的候选，直到填平或无候选）。

    `session` / `architecture` / `report` / `state` 都不会被修改（compute_cpm 写回调度字段的部分会在返回前恢复）。
    """
    sched_snap = _snapshot_task_schedule(_session_tasks(session))
    try:
        return _plan_descoping_impl(
            session,
            architecture,
            report,
            config=config,
            state=state,
            now=now,
        )
    finally:
        _restore_task_schedule(sched_snap)


def _plan_descoping_impl(
    session: Any,
    architecture: Any,
    report: Any,
    *,
    config: Optional[Mapping[str, Any]] = None,
    state: Optional[Dict[str, Any]] = None,
    now: Optional[str] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """plan_descoping 的实现体（由 plan_descoping 负责快照/恢复 session 任务调度字段）。"""
    at = _now(now)
    policy = policy_from_config(config)
    session_tasks = _session_tasks(session)
    project_id = str(_field(session, "project_id") or (state or {}).get("project_id") or "") if isinstance(state, dict) else str(_field(session, "project_id") or "")
    spec_version = _field(session, "spec_version")
    spec_text = str(spec_version) if spec_version is not None else None

    raw_state = state if isinstance(state, dict) else None
    work = _normalize_state(copy.deepcopy(raw_state), project_id) if raw_state is not None else empty_state(project_id, spec_text)
    if project_id:
        work["project_id"] = project_id
    if spec_text and not work.get("spec_version"):
        work["spec_version"] = spec_text

    available_v, estimated_v, item_states, errors = _validate_report(report)
    planner = _Planner(session_tasks, architecture, policy, _lead_pillars(session, architecture), item_states=item_states)
    # 基准工时快照（供 arch 缺 estimate_hours 时 duration_overrides 回退；纯函数：只写入返回的 work）。
    baselines: Dict[str, float] = {}
    for _tid, _meta in planner.meta.items():
        if _meta.get("base_hours") is not None:
            baselines[_tid] = round(float(_meta["base_hours"]), 2)
    if baselines:
        work["baselines"] = baselines
    qi = planner.quota_info()
    tiers = work["tiers"]
    base_bundle = planner.bundle(planner.overrides_for(tiers))
    cp_before = float(base_bundle["cp"])
    total_before = float(base_bundle["total"])
    counts_before = planner.counts(tiers)

    # ---- 1) 报告非法/信息不足：不抛异常、不改任何 tiers/proposals ----
    if errors:
        avail_num = float(available_v) if available_v is not None else 0.0
        est_num = float(estimated_v) if estimated_v is not None else 0.0
        gap_num = round(est_num - avail_num, 2) if (available_v is not None and estimated_v is not None) else 0.0
        message = (
            "减重未执行（invalid_report）："
            + "；".join(errors)
            + "。未修改任何任务档位或提案；继续按原计划执行，等待 L3 提供含 available_hours / estimated_remaining_hours 的完整 schedule_pressure_report。"
        )
        outcome = _make_outcome(
            status="invalid_report",
            project_id=project_id,
            gap_before=gap_num,
            gap_after=gap_num,
            residual_gap=gap_num,
            projected_gap=gap_num,
            cp_before=cp_before,
            cp_after=cp_before,
            projected_cp=cp_before,
            total_before=total_before,
            total_after=total_before,
            projected_total=total_before,
            available=avail_num,
            estimated=est_num,
            applied=[],
            pending=[],
            forbidden=[],
            proposal=None,
            proposal_id=None,
            counts=counts_before,
            projected_counts=counts_before,
            quota=qi,
            policy=policy,
            message=message,
            report=report,
            at=at,
            errors=errors,
        )
        work["last_outcome"] = copy.deepcopy(outcome)
        return work, outcome

    available = float(available_v)  # type: ignore[arg-type]
    estimated = float(estimated_v)  # type: ignore[arg-type]
    work["production_task_ids"] = list(planner.production_ids)
    work["production_count"] = len(planner.production_ids)
    work["quota_max"] = qi["quota_max"]
    work["q0_cap"] = qi["q0_cap"]

    # 清理历史残留 tiers（任务已不在本会话/架构中，例如重建 session 或换了项目）
    arch_ids = set(_arch_tasks(architecture))
    for _tid in [t for t in list(tiers.keys()) if t not in session_tasks and t not in arch_ids]:
        tiers.pop(_tid, None)

    # 缺口口径：见 plan_descoping docstring（estimated > cp_before 视为陈旧/非工期估计，以 L2 关键路径为准）
    target_estimated = min(estimated, cp_before)
    gap_before = round(target_estimated - available, 2)
    need_target = gap_before

    # ---- 2) 时间充足：不改档位 ----
    if gap_before <= 0:
        superseded = _supersede_pending(work, at, reason="最新报告显示时间已充足（within_budget），待审批提案自动失效")
        counts = planner.counts(tiers)
        message = (
            f"时间充足（within_budget）：预计剩余 {estimated:.2f}h ≤ 可用 {available:.2f}h（缺口 {gap_before:.2f}h），无需减重；"
            f"当前已减重生产任务 {counts['descoped']}/{qi['quota_max']}（已处降档 {counts['descoped']} 个）。"
        )
        if superseded:
            message += f" 旧待审批提案 {', '.join(superseded)} 已自动失效（superseded）。"
        outcome = _make_outcome(
            status="within_budget",
            project_id=project_id,
            gap_before=gap_before,
            gap_after=gap_before,
            residual_gap=gap_before,
            projected_gap=gap_before,
            cp_before=cp_before,
            cp_after=cp_before,
            projected_cp=cp_before,
            total_before=total_before,
            total_after=total_before,
            projected_total=total_before,
            available=available,
            estimated=estimated,
            effective_estimated=target_estimated,
            applied=[],
            pending=[],
            forbidden=[],
            proposal=None,
            proposal_id=None,
            counts=counts,
            projected_counts=counts,
            quota=qi,
            policy=policy,
            message=message,
            report=report,
            at=at,
            errors=[],
        )
        _append_stale_estimate_note(outcome, estimated, cp_before, available)
        _refresh_summary(work, at)
        work["last_outcome"] = copy.deepcopy(outcome)
        return work, outcome

    # ---- 2b) 策略关闭（enabled=false）：不自动减重、不建提案；有缺口时按 cannot_meet 上报 ----
    if not bool(policy.get("enabled", True)):
        superseded = _supersede_pending(work, at, reason="减重策略未启用（enabled=false），待审批提案自动失效")
        counts = planner.counts(tiers)
        message = (
            f"减重策略未启用（enabled=false，cannot_meet）：未做任何降档；当前缺口 {gap_before:.2f}h"
            f"（预计剩余 {estimated:.2f}h，可用 {available:.2f}h）。已离开 Q3 生产任务 {counts['descoped']}/{qi['quota_max']}；"
            f"如需减重请在 descoping 配置中启用 enabled，或扩容/延期/缩小范围。"
        )
        if superseded:
            message += f" 旧待审批提案 {', '.join(superseded)} 已自动失效（superseded）。"
        outcome = _make_outcome(
            status="cannot_meet",
            project_id=project_id,
            gap_before=gap_before,
            gap_after=gap_before,
            residual_gap=gap_before,
            projected_gap=gap_before,
            cp_before=cp_before,
            cp_after=cp_before,
            projected_cp=cp_before,
            total_before=total_before,
            total_after=total_before,
            projected_total=total_before,
            available=available,
            estimated=estimated,
            effective_estimated=target_estimated,
            applied=[],
            pending=[],
            forbidden=[],
            proposal=None,
            proposal_id=None,
            counts=counts,
            projected_counts=counts,
            quota=qi,
            policy=policy,
            message=message,
            report=report,
            at=at,
            errors=[],
        )
        _append_stale_estimate_note(outcome, estimated, cp_before, available)
        _refresh_summary(work, at)
        work["last_outcome"] = copy.deepcopy(outcome)
        return work, outcome

    # ---- 3) AUTO 阶段：迭代应用自动步骤，每步重算 CPM ----
    overrides_cur = planner.overrides_for(tiers)
    bundle_cur = planner.bundle(overrides_cur)
    cp_cur = float(bundle_cur["cp"])
    total_cur = float(bundle_cur["total"])
    counts = planner.counts(tiers)
    applied: List[Dict[str, Any]] = []
    applied_tids: List[str] = []
    max_iters = int(qi["total_step_cap"])
    iterations = 0
    best_auto_snap = (
        copy.deepcopy(tiers),
        list(applied),
        list(applied_tids),
        dict(overrides_cur),
        bundle_cur,
        cp_cur,
        total_cur,
        dict(counts),
    )
    while iterations < max_iters:
        gap_now = round(need_target - (cp_before - cp_cur), 2)
        if gap_now <= 0:
            break
        best = _pick_best(planner, tiers, counts, overrides_cur, cp_cur, bundle_cur, "auto")
        if best is None:
            break
        change = planner.build_change(
            best["tid"], best["cur_tier"], best["to_tier"], "auto", best["marginal"], gap_now, tiers
        )
        _apply_tier(tiers, change, at)
        applied.append(change)
        applied_tids.append(best["tid"])
        overrides_cur = best["overrides"]
        bundle_cur = best["bundle"]
        cp_cur = float(bundle_cur["cp"])
        total_cur = float(bundle_cur["total"])
        counts = planner.counts(tiers)
        if cp_cur < best_auto_snap[5] - 1e-6:
            best_auto_snap = (
                copy.deepcopy(tiers),
                list(applied),
                list(applied_tids),
                dict(overrides_cur),
                bundle_cur,
                cp_cur,
                total_cur,
                dict(counts),
            )
        iterations += 1
    # Roll back trailing zero-CP-gain tier_class=1 steps that never unlocked a CP drop.
    if len(applied) > len(best_auto_snap[1]):
        tiers, applied, applied_tids, overrides_cur, bundle_cur, cp_cur, total_cur, counts = best_auto_snap
        work["tiers"] = tiers

    cp_gain_auto = round(cp_before - cp_cur, 2)
    gap_after_auto = round(need_target - cp_gain_auto, 2)
    total_saved_auto = round(total_before - total_cur, 2)

    # ---- 4) HUMAN 阶段：在模拟状态上按候选顺序合并 pending（不应用到真实 tiers） ----
    pending_changes: List[Dict[str, Any]] = []
    sim_tiers: Dict[str, Any] = copy.deepcopy(tiers)
    sim_counts = planner.counts(sim_tiers)
    cp_sim = cp_cur
    total_sim = total_cur
    bundle_sim = bundle_cur
    overrides_sim = dict(overrides_cur)
    if gap_after_auto > 0:
        best_sim_snap = (
            copy.deepcopy(sim_tiers),
            list(pending_changes),
            dict(overrides_sim),
            bundle_sim,
            cp_sim,
            total_sim,
            dict(sim_counts),
        )
        sim_iters = 0
        while sim_iters < max_iters:
            gap_now = round(need_target - (cp_before - cp_sim), 2)
            if gap_now <= 0:
                break
            best = _pick_best(planner, sim_tiers, sim_counts, overrides_sim, cp_sim, bundle_sim, "human")
            if best is None:
                break
            change = planner.build_change(
                best["tid"], best["cur_tier"], best["to_tier"], "human", best["marginal"], gap_now, sim_tiers
            )
            _apply_tier(sim_tiers, change, at)
            pending_changes.append(change)
            overrides_sim = best["overrides"]
            bundle_sim = best["bundle"]
            cp_sim = float(bundle_sim["cp"])
            total_sim = float(bundle_sim["total"])
            sim_counts = planner.counts(sim_tiers)
            if cp_sim < best_sim_snap[4] - 1e-6:
                best_sim_snap = (
                    copy.deepcopy(sim_tiers),
                    list(pending_changes),
                    dict(overrides_sim),
                    bundle_sim,
                    cp_sim,
                    total_sim,
                    dict(sim_counts),
                )
            sim_iters += 1
        if len(pending_changes) > len(best_sim_snap[1]):
            sim_tiers, pending_changes, overrides_sim, bundle_sim, cp_sim, total_sim, sim_counts = best_sim_snap

    projected_cp = cp_sim
    projected_total = total_sim
    residual_gap = round(need_target - (cp_before - projected_cp), 2)
    projected_gain = round(cp_before - projected_cp, 2)

    # ---- 5) 状态机 ----
    existing_pending = [
        p for p in work["proposals"] if isinstance(p, dict) and p.get("status") == "pending"
    ]
    pending_sig = [(c["task_id"], c["from_tier"], c["to_tier"]) for c in pending_changes]
    reused: Optional[Dict[str, Any]] = None
    if pending_sig and len(existing_pending) == 1:
        ep = existing_pending[0]
        old_sig = [
            (str(c.get("task_id")), c.get("from_tier"), c.get("to_tier"))
            for c in (ep.get("changes") or [])
            if isinstance(c, dict)
        ]
        if old_sig == pending_sig and ep.get("status") == "pending":
            reused = ep

    if gap_after_auto <= 0:
        status = "auto_resolved"
    elif not pending_changes:
        status = "cannot_meet"
    elif residual_gap <= 0:
        status = "awaiting_approval"
    else:
        status = "cannot_meet"

    # 末尾评估 forbidden：实际状态（auto_resolved / 无 pending）或模拟终态（有 pending）
    if pending_changes:
        forbidden = _collect_forbidden(planner, sim_tiers, sim_counts)
    else:
        forbidden = _collect_forbidden(planner, tiers, counts)

    # 构造中文摘要
    applied_task_count = len(set(applied_tids))
    pending_task_count = len({c["task_id"] for c in pending_changes})
    reused_pid = str(reused.get("proposal_id") or "") if reused is not None else ""
    if status == "auto_resolved":
        message = (
            f"自动减重完成（auto_resolved）：自动应用 {len(applied)} 步（{applied_task_count} 个 P2 任务），"
            f"关键路径 {cp_before:.2f}h→{cp_cur:.2f}h（缩短 {cp_gain_auto:.2f}h），总工时 {total_before:.2f}h→{total_cur:.2f}h（省 {total_saved_auto:.2f}h）；"
            f"缺口 {gap_before:.2f}h→{gap_after_auto:.2f}h，已填平。已离开 Q3 生产任务 {counts['descoped']}/{qi['quota_max']}。"
        )
    elif status == "awaiting_approval":
        message = (
            f"自动减重后仍缺 {gap_after_auto:.2f}h（awaiting_approval）：已自动应用 {len(applied)} 步（{applied_task_count} 个 P2 任务），"
            f"关键路径 {cp_before:.2f}h→{cp_cur:.2f}h；另有 {len(pending_changes)} 步人工候选（{pending_task_count} 个任务，见提案 {reused_pid or 'PROP-待定'}）待审批，"
            f"全部批准后关键路径 {cp_before:.2f}h→{projected_cp:.2f}h（缩短 {projected_gain:.2f}h），缺口 {gap_before:.2f}h→{residual_gap:.2f}h，可填平；P1/core 降档与 Q0 均须人工批准。"
        )
    elif pending_changes:
        message = (
            f"无法仅靠减重填平（cannot_meet）：自动应用 {len(applied)} 步后缺口 {gap_after_auto:.2f}h；"
            f"即使批准全部 {len(pending_changes)} 步人工候选（{pending_task_count} 个任务），关键路径 {cp_before:.2f}h→{projected_cp:.2f}h，仍缺 {residual_gap:.2f}h（需缩短 {gap_before:.2f}h）。"
            f"已离开 Q3 生产任务 {counts['descoped']}/{qi['quota_max']}，Q0 {counts['q0']}/{qi['q0_cap']}；需扩容、延期、缩小范围或人工决策。"
        )
    else:
        message = (
            f"无法填平（cannot_meet）：自动应用 {len(applied)} 步后关键路径 {cp_before:.2f}h→{cp_cur:.2f}h（缩短 {cp_gain_auto:.2f}h），"
            f"缺口 {gap_before:.2f}h→{gap_after_auto:.2f}h；没有可用的人工候选（{len(forbidden)} 项被禁止/配额拦截）。已离开 Q3 生产任务 {counts['descoped']}/{qi['quota_max']}；需扩容、延期、缩小范围或人工决策。"
        )

    # 先构造（尚无 proposal 的）outcome，再落提案/历史，保证 proposal.outcome 为精简快照
    outcome = _make_outcome(
        status=status,
        project_id=project_id,
        gap_before=gap_before,
        gap_after=gap_after_auto,
        residual_gap=residual_gap,
        projected_gap=residual_gap,
        cp_before=cp_before,
        cp_after=cp_cur,
        projected_cp=projected_cp,
        total_before=total_before,
        total_after=total_cur,
        projected_total=projected_total,
        available=available,
        estimated=estimated,
        effective_estimated=target_estimated,
        applied=applied,
        pending=pending_changes,
        forbidden=forbidden,
        proposal=None,
        proposal_id=None,
        counts=counts,
        projected_counts=sim_counts,
        quota=qi,
        policy=policy,
        message=message,
        report=report,
        at=at,
        errors=[],
    )

    new_proposal_created = False
    proposal_obj: Optional[Dict[str, Any]] = None
    if pending_changes:
        if reused is not None:
            proposal_obj = copy.deepcopy(reused)
            pid = str(proposal_obj.get("proposal_id") or "")
        else:
            pid = f"PROP-{_next_seq(work):04d}"
            work["seq"] = max(int(work.get("seq") or 0), int(pid.split("-")[1]))
            # 旧 pending 提案作废
            _supersede_pending(work, at, superseded_by=pid, reason="被新提案取代（同一次规划产生了新的候选集合）")
            outcome["proposal_id"] = pid
            compact = _compact_outcome(outcome)
            proposal_obj = {
                "proposal_id": pid,
                "status": "pending",
                "created_at": at,
                "project_id": project_id,
                "report": copy.deepcopy(report),
                "changes": copy.deepcopy(pending_changes),
                "outcome": compact,
                "decision": None,
                "gap_before_hours": gap_before,
                "gap_after_auto_hours": gap_after_auto,
                "projected_gap_after_hours": residual_gap,
                "cp_before_hours": cp_before,
                "cp_after_auto_hours": cp_cur,
                "projected_cp_after_hours": projected_cp,
                "pending_cp_gain_hours": projected_gain,
                "quota_max": qi["quota_max"],
                "q0_cap": qi["q0_cap"],
                "production_count": qi["production_count"],
            }
            work["proposals"].append(proposal_obj)
            new_proposal_created = True
        outcome["proposal_id"] = pid
        outcome["proposal"] = copy.deepcopy(proposal_obj)
        outcome["reused_proposal"] = reused is not None
        # 修正摘要里的提案号（pending 阶段的占位文本只出现在 awaiting_approval 分支）
        if "PROP-待定" in outcome["message"]:
            outcome["message"] = outcome["message"].replace("PROP-待定", pid)
    elif status == "auto_resolved":
        _supersede_pending(work, at, reason="自动减重已填平缺口（auto_resolved），旧待审批提案不再需要")
    elif status == "cannot_meet":
        _supersede_pending(work, at, reason="最新计划没有待审批候选（cannot_meet），旧待审批提案失效")

    compact_final = _compact_outcome(outcome)
    if applied_tids:
        work["history"].append(
            {"at": at, "kind": "auto", "tasks": list(applied_tids), "outcome": copy.deepcopy(compact_final)}
        )
    if new_proposal_created and proposal_obj is not None:
        work["history"].append(
            {
                "at": at,
                "kind": "proposal",
                "tasks": list(dict.fromkeys(c["task_id"] for c in pending_changes)),
                "proposal_id": proposal_obj.get("proposal_id"),
                "outcome": copy.deepcopy(compact_final),
            }
        )

    _append_stale_estimate_note(outcome, estimated, cp_before, available)
    _refresh_summary(work, at)
    work["last_outcome"] = copy.deepcopy(outcome)
    return work, outcome


# ---------------------------------------------------------------------------
# 对外：人工审批
# ---------------------------------------------------------------------------


def _find_proposal(work: Mapping[str, Any], proposal_id: Any) -> Optional[Dict[str, Any]]:
    pid = str(proposal_id or "")
    for prop in work.get("proposals") or []:
        if isinstance(prop, dict) and str(prop.get("proposal_id") or "") == pid:
            return prop
    return None


def _not_found_outcome(work: Mapping[str, Any], proposal_id: Any, at: str, action: str) -> Dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "status": "not_found",
        "action": action,
        "proposal_id": str(proposal_id or ""),
        "proposal_status": None,
        "applied": [],
        "rejected": [],
        "approved_task_ids": [],
        "rejected_task_ids": [],
        "not_found_task_ids": [],
        "reviewer": None,
        "decided_at": at,
        "message": f"未找到提案 {proposal_id}（{action} 未执行）。",
        "errors": [f"proposal_not_found: {proposal_id}"],
        "summary": copy.deepcopy(work.get("summary") or _empty_summary()),
    }


def _not_pending_outcome(work: Mapping[str, Any], prop: Mapping[str, Any], at: str, action: str) -> Dict[str, Any]:
    pid = str(prop.get("proposal_id") or "")
    status = str(prop.get("status") or "")
    return {
        "schema_version": SCHEMA_VERSION,
        "status": "not_pending",
        "action": action,
        "proposal_id": pid,
        "proposal_status": status,
        "applied": [],
        "rejected": [],
        "approved_task_ids": [],
        "rejected_task_ids": [],
        "not_found_task_ids": [],
        "reviewer": None,
        "decided_at": at,
        "message": f"提案 {pid} 当前状态为 {status}，不是 pending，不能重复 {action}；未做任何变更。",
        "errors": [f"proposal_not_pending: {pid} status={status}"],
        "summary": copy.deepcopy(work.get("summary") or _empty_summary()),
    }


def approve_proposal(
    state: Dict[str, Any],
    proposal_id: str,
    *,
    task_ids: Optional[List[str]] = None,
    reviewer: str = "human_director",
    now: Optional[str] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """人工批准提案：只应用被选中的 task（默认全部）；返回 (new_state, outcome)，不写盘。

    - 未找到 → status="not_found"；提案非 pending → status="not_pending"；两者均不改 state。
    - 选中且可应用 → 更新 tiers（tier/from/steps/authorization="human"/proposal_id/updated_at），
      提案 status="approved"（全部应用）或 "approved"（部分应用；未选中项记录 rejected_task_ids）。
    - task_ids 为空或全部无效/过期 → 不应用任何变更，提案标记 rejected，outcome status 仍为 "approved"（applied=[]）。
    - 提案中 from_tier 与当前 tier 不一致的变更视为过期（stale），跳过并记入 rejected。
    """
    at = _now(now)
    raw = state if isinstance(state, dict) else {}
    project_id = str(raw.get("project_id") or "")
    work = _normalize_state(copy.deepcopy(raw), project_id)
    prop = _find_proposal(work, proposal_id)
    if prop is None:
        return work, _not_found_outcome(work, proposal_id, at, "approve")
    pid = str(prop.get("proposal_id") or proposal_id)
    if prop.get("status") != "pending":
        return work, _not_pending_outcome(work, prop, at, "approve")

    changes = [c for c in (prop.get("changes") or []) if isinstance(c, dict) and c.get("task_id")]
    changes_by_tid: Dict[str, List[Dict[str, Any]]] = {}
    ordered_tids: List[str] = []
    for change in changes:
        tid = str(change["task_id"])
        if tid not in changes_by_tid:
            changes_by_tid[tid] = []
            ordered_tids.append(tid)
        changes_by_tid[tid].append(change)

    not_found_ids: List[str] = []
    if task_ids is None:
        requested = list(ordered_tids)
    else:
        requested = []
        seen: set[str] = set()
        for raw_tid in task_ids:
            tid = str(raw_tid)
            if tid in seen:
                continue
            seen.add(tid)
            if tid in changes_by_tid:
                requested.append(tid)
            else:
                not_found_ids.append(tid)
    selected = set(requested)
    unselected = [tid for tid in ordered_tids if tid not in selected]

    tiers = work["tiers"]
    applied_entries: List[Dict[str, Any]] = []
    rejected_entries: List[Dict[str, Any]] = []
    stale_entries: List[Dict[str, Any]] = []
    applied_tids: List[str] = []
    rejected_tids: List[str] = []
    for tid in ordered_tids:
        task_changes = changes_by_tid[tid]
        if tid not in selected:
            rejected_entries.append(
                {
                    "task_id": tid,
                    "from_tier": task_changes[0].get("from_tier"),
                    "to_tier": task_changes[-1].get("to_tier"),
                    "steps": len(task_changes),
                    "reason": "未被审批选中（task_ids 未包含），保持原档",
                }
            )
            rejected_tids.append(tid)
            continue
        # 同一任务在提案里可能连续降多档（如 P1: Q3→Q2→Q1，或 P2 到 Q0 的 Q1→Q0）：
        # 必须按提案顺序把该任务的全部 change 依次应用到 tiers 上（每步校验 from_tier 与当前档一致）。
        applied_here = 0
        for change in task_changes:
            current_tier = _rec_tier(tiers.get(tid))
            expected_from = str(change.get("from_tier") or "")
            if expected_from != current_tier:
                stale_entries.append(
                    {
                        "task_id": tid,
                        "from_tier": expected_from,
                        "to_tier": change.get("to_tier"),
                        "expected_from_tier": expected_from,
                        "current_tier": current_tier,
                        "reason": "提案已过期：当前档位与 change.from_tier 不一致，跳过",
                    }
                )
                continue
            _apply_tier(tiers, change, at, proposal_id=pid)
            entry = copy.deepcopy(change)
            entry["authorization"] = "human"
            entry["applied_at"] = at
            entry["proposal_id"] = pid
            applied_entries.append(entry)
            applied_here += 1
        if applied_here:
            applied_tids.append(tid)
        if applied_here < len(task_changes):
            rejected_entries.append(
                {
                    "task_id": tid,
                    "from_tier": task_changes[0].get("from_tier"),
                    "to_tier": task_changes[-1].get("to_tier"),
                    "steps": len(task_changes) - applied_here,
                    "reason": "提案部分过期：当前档位与 change.from_tier 不一致，未应用的步骤已跳过",
                }
            )
            if applied_here == 0:
                rejected_tids.append(tid)
    rejected_ids = rejected_tids
    decision = {
        "decision": "approved" if applied_entries else "rejected",
        "at": at,
        "decided_at": at,
        "reviewer": str(reviewer or "human_director"),
        "requested_task_ids": requested,
        "approved_task_ids": applied_tids,
        "rejected_task_ids": rejected_ids,
        "not_found_task_ids": not_found_ids,
        "rejected": copy.deepcopy(rejected_entries),
        "stale": copy.deepcopy(stale_entries),
        "note": "部分批准：仅应用 approved_task_ids；未选中项保持原档并标记为 rejected。" if (applied_entries and rejected_ids) else "",
    }
    prop["status"] = "approved" if applied_entries else "rejected"
    prop["decision"] = decision
    prop["decided_at"] = at
    prop["reviewer"] = decision["reviewer"]

    if applied_entries:
        message = (
            f"提案 {pid} 已批准（reviewer={decision['reviewer']}）：应用 {len(applied_entries)} 步 / {len(applied_tids)} 个任务"
            f"（{', '.join(applied_tids)}）"
        )
        if rejected_ids:
            message += f"；未应用 {len(rejected_ids)} 项（{', '.join(rejected_ids)}）"
        message += "。"
    else:
        message = f"提案 {pid} 未应用任何变更（未选中有效任务或均已过期），提案标记为 rejected。"

    outcome: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "status": "approved",
        "action": "approve",
        "proposal_id": pid,
        "proposal_status": prop["status"],
        "proposal": copy.deepcopy(prop),
        "applied": applied_entries,
        "rejected": rejected_entries,
        "stale": stale_entries,
        "approved_task_ids": applied_tids,
        "rejected_task_ids": rejected_ids,
        "not_found_task_ids": not_found_ids,
        "reviewer": decision["reviewer"],
        "decided_at": at,
        "message": message,
        "errors": [],
    }

    compact = {
        "schema_version": SCHEMA_VERSION,
        "status": "approved",
        "proposal_id": pid,
        "proposal_status": prop["status"],
        "applied": copy.deepcopy(applied_entries),
        "rejected": copy.deepcopy(rejected_entries),
        "approved_task_ids": applied_tids,
        "rejected_task_ids": rejected_ids,
        "reviewer": decision["reviewer"],
        "decided_at": at,
        "message": message,
    }
    work["history"].append(
        {
            "at": at,
            "kind": "approval",
            "proposal_id": pid,
            "tasks": list(applied_tids),
            "outcome": copy.deepcopy(compact),
        }
    )
    if rejected_ids:
        work["history"].append(
            {
                "at": at,
                "kind": "rejection",
                "proposal_id": pid,
                "tasks": list(rejected_ids),
                "outcome": {
                    "status": "rejected",
                    "proposal_id": pid,
                    "rejected_task_ids": list(rejected_ids),
                    "reason": "未被审批选中或提案已过期",
                    "decided_at": at,
                },
            }
        )
    _refresh_summary(work, at)
    outcome["summary"] = copy.deepcopy(work["summary"])
    work["last_outcome"] = copy.deepcopy(outcome)
    return work, outcome


def reject_proposal(
    state: Dict[str, Any],
    proposal_id: str,
    *,
    reviewer: str = "human_director",
    now: Optional[str] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """人工拒绝提案：不应用任何变更，提案 status="rejected"；返回 (new_state, outcome)，不写盘。"""
    at = _now(now)
    raw = state if isinstance(state, dict) else {}
    project_id = str(raw.get("project_id") or "")
    work = _normalize_state(copy.deepcopy(raw), project_id)
    prop = _find_proposal(work, proposal_id)
    if prop is None:
        return work, _not_found_outcome(work, proposal_id, at, "reject")
    pid = str(prop.get("proposal_id") or proposal_id)
    if prop.get("status") != "pending":
        return work, _not_pending_outcome(work, prop, at, "reject")

    changes = [c for c in (prop.get("changes") or []) if isinstance(c, dict) and c.get("task_id")]
    task_ids = list(dict.fromkeys(str(c["task_id"]) for c in changes))
    decision = {
        "decision": "rejected",
        "at": at,
        "decided_at": at,
        "reviewer": str(reviewer or "human_director"),
        "requested_task_ids": task_ids,
        "approved_task_ids": [],
        "rejected_task_ids": task_ids,
        "not_found_task_ids": [],
        "note": "人工拒绝：所有候选保持原档，不降档。",
    }
    prop["status"] = "rejected"
    prop["decision"] = decision
    prop["decided_at"] = at
    prop["reviewer"] = decision["reviewer"]

    message = (
        f"提案 {pid} 已拒绝（reviewer={decision['reviewer']}）：{len(task_ids)} 个候选任务均不降档，保持原档；"
        f"剩余时间缺口需另行处理（扩容/延期/缩小范围/重新规划）。"
    )
    outcome: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "status": "rejected",
        "action": "reject",
        "proposal_id": pid,
        "proposal_status": "rejected",
        "proposal": copy.deepcopy(prop),
        "applied": [],
        "rejected": [{"task_id": tid, "reason": "人工拒绝提案"} for tid in task_ids],
        "approved_task_ids": [],
        "rejected_task_ids": task_ids,
        "not_found_task_ids": [],
        "reviewer": decision["reviewer"],
        "decided_at": at,
        "message": message,
        "errors": [],
    }
    compact = {
        "schema_version": SCHEMA_VERSION,
        "status": "rejected",
        "proposal_id": pid,
        "proposal_status": "rejected",
        "approved_task_ids": [],
        "rejected_task_ids": task_ids,
        "reviewer": decision["reviewer"],
        "decided_at": at,
        "message": message,
    }
    work["history"].append(
        {
            "at": at,
            "kind": "rejection",
            "proposal_id": str(prop.get("proposal_id") or ""),
            "tasks": list(task_ids),
            "outcome": copy.deepcopy(compact),
        }
    )
    _refresh_summary(work, at)
    outcome["summary"] = copy.deepcopy(work["summary"])
    work["last_outcome"] = copy.deepcopy(outcome)
    return work, outcome
