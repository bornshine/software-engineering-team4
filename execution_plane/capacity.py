"""Compute execution reservations from durable, unexpired claims."""

from __future__ import annotations

from collections import Counter

from .config import DISCIPLINES

DEFAULT_LIMITS = {"total": 10, "discipline": 3, "system": 4, "tech": 2}


def _usage(plans, now):
    disciplines = Counter()
    deadlines = []
    pending = []
    for plan in plans:
        for group in plan["dispatched"].values():
            if group.get("abandoned"):
                continue
            for item in group["items"].values():
                claim = item.get("claim")
                if item["state"] == "EXECUTING" and claim and claim["expires_at"] > now:
                    disciplines[item["discipline"]] += 1
                    deadlines.append(claim["expires_at"])
                if item["state"] == "PENDING_GOD":
                    pending.append(item.get("pending_since"))
    return disciplines, deadlines, pending


def _slots(disciplines, limits):
    slots = {"total": {"used": sum(disciplines.values()), "limit": limits.get("total")}}
    for kind in DISCIPLINES.values():
        slots[kind] = {"used": disciplines[kind], "limit": limits.get(kind, limits.get("discipline"))}
    return slots


def capacity_snapshot(plans, session, guard, limits, now, *, current=None, template=None):
    disciplines, deadlines, pending = _usage(plans, now)
    recorded = [timestamp for timestamp in pending if timestamp is not None]
    budget = session.budget
    project_limits = template.capacity.model_dump(exclude_none=True) if template else {}
    project_disciplines, _, project_pending = _usage([current] if current else [], now)
    if template:
        budget = budget.model_copy(
            update={
                key: min(value, getattr(budget, key)) if getattr(budget, key) > 0 else value
                for key, value in template.budget.model_dump(exclude_none=True).items()
            }
        )
    budget_ok, budget_reason = guard.can_dispatch(budget)
    return {
        "slots": _slots(disciplines, limits),
        "project_slots": {
            kind: slot
            for kind, slot in _slots(project_disciplines, project_limits).items()
            if slot["limit"] is not None
        },
        "project_pending_review": {"count": len(project_pending), "limit": project_limits.get("pending_review")},
        "pending_review": {
            "count": len(pending),
            "limit": limits.get("pending_review"),
            "oldest_seconds": round(max(0, now - min(recorded)), 1) if recorded else None,
            "unknown_age_count": len(pending) - len(recorded),
        },
        "budget": {
            **budget.model_dump(mode="json"),
            "blocked": not budget_ok,
            "reason": budget_reason,
            "source": "orchestrator_ledger",
            "external_calls_from_execution_mock": 0,
            "external_cost_from_execution_mock": 0,
        },
        "next_expiry_at": min(deadlines, default=None),
    }


def _at_limit(slot):
    return slot["limit"] is not None and slot["used"] >= slot["limit"]


def capacity_reasons(status, disciplines):
    reasons = []
    if status["budget"]["blocked"]:
        reasons.append(status["budget"]["reason"])
    review = status["pending_review"]
    if review["limit"] is not None and review["count"] >= review["limit"]:
        reasons.append(f'待批容量已满（{review["count"]}/{review["limit"]}）')
    local_review = status["project_pending_review"]
    if local_review["limit"] is not None and local_review["count"] >= local_review["limit"]:
        reasons.append(f'项目待批容量已满（{local_review["count"]}/{local_review["limit"]}）')
    slots = status["slots"]
    if _at_limit(slots["total"]):
        reasons.append("执行层总领取容量已满")
    project = status["project_slots"]
    if "total" in project and _at_limit(project["total"]):
        reasons.append("项目领取容量已满")
    if all(_at_limit(slots[kind]) or (kind in project and _at_limit(project[kind])) for kind in disciplines):
        reasons.append("所需工种领取容量已满")
    return reasons


def capacity_signature(status):
    return (
        status["slots"],
        status["pending_review"]["count"],
        status["project_slots"],
        status["project_pending_review"],
        status["budget"],
    )
