"""Compute execution reservations from durable, unexpired claims."""

from __future__ import annotations

from collections import Counter

DEFAULT_LIMITS = {"total": 10, "discipline": 3, "system": 4}


def capacity_snapshot(plans, session, guard, limits, now):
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
    recorded = [timestamp for timestamp in pending if timestamp is not None]
    budget_ok, budget_reason = guard.can_dispatch(session.budget)
    return {
        "slots": {
            "total": {"used": sum(disciplines.values()), "limit": limits["total"]},
            **{kind: {"used": disciplines[kind], "limit": limits.get(kind, limits["discipline"])}
               for kind in ("system", "narrative")},
        },
        "pending_review": {
            "count": len(pending), "limit": limits.get("pending_review"),
            "oldest_seconds": round(max(0, now - min(recorded)), 1) if recorded else None,
            "unknown_age_count": len(pending) - len(recorded),
        },
        "budget": {
            **session.budget.model_dump(mode="json"),
            "blocked": not budget_ok, "reason": budget_reason,
            "source": "orchestrator_ledger",
            "external_calls_from_execution_mock": 0,
            "external_cost_from_execution_mock": 0,
        },
        "next_expiry_at": min(deadlines, default=None),
    }


def capacity_reasons(status, disciplines):
    reasons = []
    if status["budget"]["blocked"]:
        reasons.append(status["budget"]["reason"])
    review = status["pending_review"]
    if review["limit"] is not None and review["count"] >= review["limit"]:
        reasons.append(f'待批容量已满（{review["count"]}/{review["limit"]}）')
    slots = status["slots"]
    if slots["total"]["used"] >= slots["total"]["limit"]:
        reasons.append("执行层总领取容量已满")
    if all(slots[kind]["used"] >= slots[kind]["limit"] for kind in disciplines):
        reasons.append("所需工种领取容量已满")
    return reasons


def capacity_signature(status):
    return (status["slots"], status["pending_review"]["count"], status["budget"])
