"""Shared governance helpers: budget ledger, plan snapshots and impact previews.

Rule families REV / HUM / TWK / ST / CON / BUD live in
``docs/PRODUCT_PLAN.md``.  Keeping the pure computation here keeps the L2/L3
engines readable and makes the money/time arithmetic unit-testable.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone
from typing import Any

from app.db import utc_now_iso
from app.models.governance import (
    BudgetAuthorization,
    BudgetContext,
    BudgetEvent,
    BudgetLedger,
    ImpactPreview,
)
from app.models.l1 import FrozenPlanBundle
from app.models.l2 import (
    AdjudicationCase,
    AdjudicationOption,
    AdjudicationTrigger,
    L2State,
    TaskGraphNode,
    TimeScheduleSummary,
)
from app.models.l3 import MergeAndVerifyReceipt

# Node statuses that still imply scheduled (not yet paid for) work.
PENDING_WORK_STATUSES = {"pending", "ready", "dirty", "blocked"}
DONE_WORK_STATUSES = {"merged", "awaiting_inspect", "cut"}


def is_technical_adjudication(
    trigger: AdjudicationTrigger,
    target: TaskGraphNode | None,
    receipt: MergeAndVerifyReceipt | None,
) -> bool:
    if receipt is None:
        return trigger == "l3_circuit_breaker"
    budget_with_blocker = (
        trigger == "time_budget_overrun" and target is not None and target.status in ("blocked", "dirty")
        and (receipt.is_technical_block or receipt.circuit_breaker_tripped)
    )
    if trigger != "l3_circuit_breaker" and not budget_with_blocker:
        return False
    return any(not check.passed for check in receipt.mechanical_checks) or not (
        receipt.independent_qa and receipt.independent_qa.spec_defect_suspected
    )


def _timestamp(value: str) -> datetime | None:
    """Parse a stored ISO timestamp without depending on the host timezone."""
    text = (value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def is_authoritative_merged_receipt(
    receipt: MergeAndVerifyReceipt, spec_version: str,
) -> bool:
    """Whether a receipt proves that implementation, not the frozen spec, now passes.

    A failed technical attempt can only be closed by a later merge of the same
    frozen spec that passed every hard check and independent QA.  Estimates,
    placeholders, rollback receipts, failed checks and QA suspicions never
    qualify.
    """
    if receipt.receipt_kind not in ("merge", "reverify"):
        return False
    if not receipt.merged or receipt.circuit_breaker_tripped:
        return False
    if not receipt.source_spec_version or receipt.source_spec_version.strip() != spec_version.strip():
        return False
    if not receipt.mechanical_checks or any(not check.passed for check in receipt.mechanical_checks):
        return False
    if (
        not receipt.independent_qa
        or not receipt.independent_qa.passed
        or receipt.independent_qa.spec_defect_suspected
    ):
        return False
    if receipt.seam_check is not None and not receipt.seam_check.passed:
        return False
    return not (receipt.technical_block or "").strip()


def superseding_merged_receipt(
    case: AdjudicationCase,
    receipts: list[MergeAndVerifyReceipt],
    spec_version: str,
) -> MergeAndVerifyReceipt | None:
    """Find a later authoritative merge that makes a technical case obsolete."""
    if case.status != "open" or case.trigger != "l3_circuit_breaker":
        return None
    case_time = _timestamp(case.created_at)
    if case_time is None:
        return None
    candidates: list[tuple[datetime, MergeAndVerifyReceipt]] = []
    for receipt in receipts:
        if receipt.group_id != case.target_group_id:
            continue
        if not is_authoritative_merged_receipt(receipt, spec_version):
            continue
        receipt_time = _timestamp(receipt.completed_at)
        if receipt_time is None or receipt_time <= case_time:
            continue
        candidates.append((receipt_time, receipt))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def resolve_superseded_technical_adjudications(
    l2: L2State,
    receipts: list[MergeAndVerifyReceipt],
    *,
    now: str | None = None,
) -> list[tuple[AdjudicationCase, MergeAndVerifyReceipt]]:
    """Resolve only implementation-caused circuit breakers superseded by success.

    Human-owned decisions (budget, planning, pause/stop and any case whose
    target/spec did not succeed) are never changed.  The decision is recorded
    as automatic reconciliation, not as a fabricated user option selection.
    """
    resolved_at = now or utc_now_iso()
    resolved: list[tuple[AdjudicationCase, MergeAndVerifyReceipt]] = []
    for case in l2.adjudication_cases:
        receipt = superseding_merged_receipt(case, receipts, l2.spec_version)
        if receipt is None:
            continue
        case.status = "resolved"
        case.resolved_at = resolved_at
        case.last_updated_at = resolved_at
        case.decided_by = "L2 自动核销"
        case.decision_note = (
            f"技术复验成功自动核销：后续回执 {receipt.receipt_id or '(未编号)'} "
            f"已合流并通过全部机械检查与独立 QA（{receipt.group_id} / 规格 "
            f"{receipt.source_spec_version}）；无需重复裁决。"
        )
        resolved.append((case, receipt))
    return resolved


def eligible_adjudication_cut_ids(l2: L2State, target_id: str) -> set[str]:
    # A cut must not strand another active feature or the pilot. The
    # integration/final gates deliberately consume the surviving graph.
    dependents = {
        node.node_id for node in l2.nodes
        if node.status != "cut" and node.kind not in ("integration_check", "final_release")
    }
    required = {edge.source for edge in l2.edges if edge.target in dependents}
    return {
        node.node_id for node in l2.nodes
        if node.kind == "feature_slice" and not node.is_core
        and node.status in ("pending", "ready")
        and node.node_id != target_id and node.node_id not in required
    }


def available_adjudication_options(
    l2: L2State,
    case: AdjudicationCase,
    bundle: FrozenPlanBundle | None,
    receipt: MergeAndVerifyReceipt | None,
) -> list[AdjudicationOption]:
    known_req_ids = {
        req.req_id for reqs in (
            bundle.system_requirements, bundle.scene_requirements,
            bundle.art_requirements, bundle.audio_requirements,
        ) for req in reqs
    } if bundle else set()
    target = next((node for node in l2.nodes if node.node_id == case.target_group_id), None)
    technical = is_technical_adjudication(case.trigger, target, receipt)
    can_revise = bool(target and target.status != "cut" and known_req_ids.intersection(target.req_ids))
    cut_ids = eligible_adjudication_cut_ids(l2, case.target_group_id)
    options = []
    for option in case.options:
        if option.option_id in ("B_revise_spec", "C_scope_tradeoff"):
            if technical or not can_revise:
                continue
            if option.option_id == "C_scope_tradeoff" and (
                not option.cut_node_ids or not set(option.cut_node_ids).issubset(cut_ids)
            ):
                continue
        if option.option_id == "A_workaround":
            if not target or target.status == "cut" or not target.tasks or target.node_id not in option.dirty_node_ids:
                continue
            if technical:
                option = option.model_copy(update={
                    "title": "方案 A · 重试受阻切片",
                    "description": "按现行冻结契约重新排队执行此切片，并重新校验产物。",
                    "tradeoff_note": "本次重试会占用工期，切片通过验收后才能合流。",
                    "keeps": "冻结策划案、资产登记和已合流切片",
                    "loses": "投入本次重试的时间",
                    "workaround_mode": False,
                })
        elif technical and option.option_id == "D_add_budget":
            option = option.model_copy(update={
                "title": "方案 D · 追加预算",
                "description": "补足预算授权后，受阻切片仍需按现行冻结契约重试并通过校验。",
            })
        options.append(option)
    return options


def project_open_adjudication_options(
    l2: L2State, bundle: FrozenPlanBundle | None, receipts: list[MergeAndVerifyReceipt],
) -> None:
    latest = {receipt.group_id: receipt for receipt in receipts if receipt.receipt_kind != "placeholder"}
    for case in l2.adjudication_cases:
        if case.status == "open":
            case.options = available_adjudication_options(l2, case, bundle, latest.get(case.target_group_id))


def now_iso() -> str:
    return utc_now_iso()


def compute_plan_fingerprint(l2: L2State) -> str:
    """Stable fingerprint of the planning result an approval is bound to."""
    payload = {
        "spec_version": l2.spec_version,
        "spec_sha256": l2.spec_sha256,
        "engine": l2.selected_engine,
        "nodes": [
            {
                "node_id": n.node_id,
                "kind": n.kind,
                "title": n.title,
                "wave_index": n.wave_index,
                "est_minutes": n.est_minutes,
                "req_ids": n.req_ids,
                "tasks": [
                    {
                        "task_id": t.task_id,
                        "discipline": t.discipline,
                        "slot": t.slot,
                        "write_scopes": t.write_scopes,
                        "asset_ids": t.asset_ids,
                    }
                    for t in n.tasks
                ],
            }
            for n in l2.nodes
        ],
        "edges": [f"{e.source}->{e.target}" for e in l2.edges],
        "scenarios": [s.scenario_id for s in l2.acceptance_scenarios],
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def ensure_budget_ledger(l2: L2State, time_budget_minutes: float) -> BudgetLedger:
    if l2.budget is None:
        l2.budget = BudgetLedger(
            original_budget_minutes=float(time_budget_minutes),
            actual_minutes=0.0,
            remaining_estimated_minutes=0.0,
            estimated_total_minutes=0.0,
            last_evaluated_at="",
        )
    elif l2.budget.original_budget_minutes <= 0 and time_budget_minutes > 0:
        # BUD-01: a ledger created before the budget was known must still carry
        # the original budget as its immutable baseline.
        l2.budget.original_budget_minutes = float(time_budget_minutes)
    return l2.budget


def init_budget_ledger(l2: L2State, time_budget_minutes: float) -> BudgetLedger:
    """Reset the ledger when a fresh plan is generated (not on adjudication)."""
    l2.budget = BudgetLedger(
        original_budget_minutes=float(time_budget_minutes),
        authorized_minutes=None,
        unlimited_authorized=False,
        actual_minutes=0.0,
        remaining_estimated_minutes=0.0,
        estimated_total_minutes=0.0,
        unapproved_overrun_minutes=0.0,
        overrun_visible=False,
        authorizations=[],
        events=[],
        last_evaluated_at="",
    )
    return l2.budget


def sync_budget_ledger(
    l2: L2State,
    time_budget_minutes: float,
    *,
    event_kind: str = "",
    source: str = "",
    note: str = "",
) -> BudgetLedger:
    """Recompute the unified ledger from the schedule and node actuals.

    ``unapproved_overrun_minutes`` is only non-zero while pending work remains:
    finished work is never discarded to chase the budget (BUD-04), and a final
    overrun is reported as a fact (BUD-07) rather than an action block.
    """
    ledger = ensure_budget_ledger(l2, time_budget_minutes)
    schedule: TimeScheduleSummary | None = l2.schedule
    actual = round(sum(max(0.0, n.actual_minutes) for n in l2.nodes), 2)
    if schedule is not None:
        remaining = round(max(0.0, schedule.estimated_remaining_minutes), 2)
        projected = round(max(schedule.estimated_total_minutes, actual + remaining), 2)
        elapsed = round(schedule.elapsed_minutes, 2)
        if elapsed > actual:
            actual = elapsed
    else:
        remaining = 0.0
        projected = actual
    pending_work = any(n.status in PENDING_WORK_STATUSES for n in l2.nodes)
    limit = ledger.effective_authorized()
    overrun = 0.0 if limit is None else round(max(0.0, projected - limit), 2)
    ledger.actual_minutes = actual
    ledger.remaining_estimated_minutes = remaining
    ledger.estimated_total_minutes = projected
    ledger.overrun_visible = overrun > 0
    ledger.unapproved_overrun_minutes = overrun if (overrun > 0 and pending_work) else 0.0
    ledger.deadline_overdue = False
    ledger.last_evaluated_at = now_iso()
    if event_kind:
        append_budget_event(ledger, event_kind, source=source, note=note)
    return ledger


def append_budget_event(
    ledger: BudgetLedger,
    kind: str,
    *,
    source: str = "",
    note: str = "",
) -> BudgetEvent:
    event = BudgetEvent(
        event_id=f"bud_{uuid.uuid4().hex[:10]}",
        kind=kind,  # type: ignore[arg-type]
        authorized_minutes=ledger.authorized_minutes,
        unlimited=ledger.unlimited_authorized,
        estimated_total_minutes=ledger.estimated_total_minutes,
        actual_minutes=ledger.actual_minutes,
        remaining_estimated_minutes=ledger.remaining_estimated_minutes,
        overrun_minutes=ledger.overrun_visible
        and round(max(0.0, ledger.estimated_total_minutes - (ledger.effective_authorized() or 0.0)), 2)
        or 0.0,
        source=source,
        note=note,
        created_at=now_iso(),
    )
    ledger.events.append(event)
    return event


def authorize_budget(
    l2: L2State,
    time_budget_minutes: float,
    *,
    extra_minutes: float | None = None,
    unlimited: bool = False,
    target_total_minutes: float | None = None,
    note: str = "",
    case_id: str = "",
    option_id: str = "",
    source: str = "",
) -> BudgetAuthorization:
    """Apply an explicit human budget authorization; system never does this."""
    ledger = ensure_budget_ledger(l2, time_budget_minutes)
    base_limit = ledger.effective_authorized()
    if unlimited:
        new_authorized = None
        ledger.unlimited_authorized = True
        ledger.authorized_minutes = None
    else:
        if target_total_minutes is not None:
            new_total = max(0.0, float(target_total_minutes))
        else:
            base_total = float(base_limit) if base_limit is not None else ledger.estimated_total_minutes
            new_total = base_total + max(0.0, float(extra_minutes or 0.0))
        ledger.unlimited_authorized = False
        ledger.authorized_minutes = round(new_total, 2)
        new_authorized = ledger.authorized_minutes
    ledger.unapproved_overrun_minutes = 0.0
    auth = BudgetAuthorization(
        authorization_id=f"auth_{uuid.uuid4().hex[:10]}",
        minutes=extra_minutes,
        unlimited=unlimited,
        scope="project",
        note=note,
        case_id=case_id,
        option_id=option_id,
        projected_total_minutes=ledger.estimated_total_minutes,
        authorized_total_minutes=new_authorized,
        created_at=now_iso(),
    )
    ledger.authorizations.append(auth)
    ledger.last_evaluated_at = now_iso()
    append_budget_event(ledger, "authorization", source=source or f"adjudication:{option_id}", note=note)
    return auth


def budget_context(l2: L2State, time_budget_minutes: float) -> BudgetContext:
    ledger = sync_budget_ledger(l2, time_budget_minutes)
    limit = ledger.effective_authorized()
    overrun = 0.0 if limit is None else round(max(0.0, ledger.estimated_total_minutes - limit), 2)
    return BudgetContext(
        original_budget_minutes=ledger.original_budget_minutes,
        authorized_minutes=ledger.authorized_minutes,
        unlimited=ledger.unlimited_authorized,
        actual_minutes=ledger.actual_minutes,
        remaining_estimated_minutes=ledger.remaining_estimated_minutes,
        projected_total_minutes=ledger.estimated_total_minutes,
        overrun_minutes=overrun,
        unapproved=ledger.unapproved_overrun_minutes > 0,
        note=(
            f"原始预算 {ledger.original_budget_minutes:.1f} 分钟 | "
            f"当前授权 {'不限时' if ledger.unlimited_authorized else f'{(limit or 0.0):.1f} 分钟'} | "
            f"已耗时 {ledger.actual_minutes:.1f} 分钟 | "
            f"剩余预计 {ledger.remaining_estimated_minutes:.1f} 分钟 | "
            f"预计总耗时 {ledger.estimated_total_minutes:.1f} 分钟 | "
            f"预计超支 {overrun:.1f} 分钟"
            + ("（未经人类批准的追加授权）" if ledger.unapproved_overrun_minutes > 0 else "")
        ),
    )


def project_budget_blocked(l2: L2State, time_budget_minutes: float) -> bool:
    """True when pending work would exceed the effective authorized budget."""
    ledger = sync_budget_ledger(l2, time_budget_minutes)
    return ledger.unapproved_overrun_minutes > 0


def compute_impact_preview(
    l2: L2State,
    *,
    project_id: str,
    action: str,
    group_id: str = "",
    task_id: str = "",
    rework_group_ids: list[str] | None = None,
    decisions: list[Any] | None = None,
) -> ImpactPreview:
    """ST-07: compute the real invalidation footprint from persisted state.

    ``decisions`` is the human decision ledger (``projects.list_decisions``).
    When omitted, the preview falls back to the decision ids recorded on the
    L2 state itself (slice inspections and resolved adjudication cases) so the
    result is still derived from real records, never a placeholder.
    """
    from app.services.l2_engine import compute_transitive_dirty_nodes

    node_map = {n.node_id: n for n in l2.nodes}
    seeds: set[str] = set()
    affected_tasks: set[str] = set()
    if group_id and group_id in node_map:
        seeds.add(group_id)
    if task_id:
        for node in l2.nodes:
            if any(t.task_id == task_id for t in node.tasks):
                seeds.add(node.node_id)
                affected_tasks.add(task_id)
    if rework_group_ids:
        seeds.update(g for g in rework_group_ids if g in node_map)
    if not seeds and action in ("rerun_group", "micro_tweak", "gate_reject", "revision"):
        seeds.update(n.node_id for n in l2.nodes if n.kind in ("pilot_slice", "feature_slice"))

    dirty_ids, reused_ids = compute_transitive_dirty_nodes(seeds, l2.nodes, l2.edges)
    dirty_set = set(dirty_ids)
    preserved = [n.node_id for n in l2.nodes if n.status == "merged" and n.node_id not in dirty_set]
    for nid in sorted(dirty_set):
        node = node_map.get(nid)
        if node is not None:
            for t in node.tasks:
                affected_tasks.add(t.task_id)

    project_gates: set[str] = set()
    if seeds and action in ("gate_reject", "rerun_group", "manual_reject", "micro_tweak"):
        project_gates.add("gate_release")
    if seeds and action in ("revision", "rollback"):
        project_gates.update({"gate_release", "plan_approval"})

    invalidated: list[str] = []
    if decisions is not None:
        for d in decisions:
            if isinstance(d, dict):
                did = str(d.get("decision_id", ""))
                gate = str(d.get("gate", ""))
                target_id = str(d.get("target_id", ""))
                already = bool(d.get("invalidated", False))
            else:
                did = str(getattr(d, "decision_id", ""))
                gate = str(getattr(d, "gate", ""))
                target_id = str(getattr(d, "target_id", ""))
                already = bool(getattr(d, "invalidated", False))
            if not did or already:
                continue
            hit = False
            if gate in ("slice_inspect", "manual_review") and target_id in dirty_set:
                hit = True
            elif gate in project_gates:
                hit = True
            elif gate == "adjudication" and target_id in dirty_set:
                hit = True
            if hit and did not in invalidated:
                invalidated.append(did)
    else:
        for record in l2.slice_inspections:
            if record.stale or not record.decision_id:
                continue
            if record.group_id in dirty_set and record.decision_id not in invalidated:
                invalidated.append(record.decision_id)
        for case in l2.adjudication_cases:
            if not case.decision_id or case.status != "resolved":
                continue
            if case.target_group_id in dirty_set and case.decision_id not in invalidated:
                invalidated.append(case.decision_id)
        for record in l2.revisions:
            for did in record.invalidated_decisions:
                if did not in invalidated:
                    invalidated.append(did)
    affected_task_list = sorted(affected_tasks)
    will_invalidate_release = bool(seeds) or bool(invalidated)
    message = (
        f"该操作预计影响 {len(dirty_ids)} 个切片、{len(affected_task_list)} 个任务，"
        f"保留 {len(preserved)} 个已合流切片，"
        f"使 {len(invalidated)} 条人工决定失效。"
    )
    return ImpactPreview(
        project_id=project_id,
        action=action,
        affected_node_ids=sorted(dirty_ids),
        preserved_node_ids=sorted(preserved),
        affected_task_ids=affected_task_list,
        invalidated_decisions=invalidated,
        invalidated_reports=["final_report"] if will_invalidate_release else [],
        release_will_invalidate=will_invalidate_release,
        requires_reconfirm=True,
        message=message,
    )
