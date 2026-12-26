"""Compute execution reservations from durable, unexpired claims."""

from __future__ import annotations

from collections import Counter

from .config import DISCIPLINES

DEFAULT_LIMITS = {"total": 10, "discipline": 3, "system": 4, "tech": 2}

STATION_DEFS = (
    ("tech", "基础工程", "★"),
    ("system", "系统程序", "⬡"),
    ("narrative", "剧情叙事", "✦"),
    ("art", "2D 美术", "◈"),
    ("audio", "音频声景", "♪"),
)

_ITEM_STAGE_ZH = {
    "EXECUTING": "生产中",
    "SUBMITTED": "已提交待审",
    "SCREENING": "异构审校中",
    "PENDING_GOD": "待人工审批",
    "QUEUED": "排队中",
    "SCREEN_REJECTED": "审校退回待修",
    "REJECTED_BY_GOD": "人工退回待修",
    "BLOCKED": "前置受阻",
    "WAITING_DISPOSITION": "待异常裁决",
    "APPROVED": "已通过",
}


def _usage(plans, now):
    disciplines = Counter()
    deadlines = []
    pending = []
    for plan in plans:
        if not isinstance(plan, dict):
            continue
        for group in (plan.get("dispatched") or {}).values():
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


def _task_title(session, task_id, item=None):
    tasks = getattr(session, "tasks", None) or {}
    t = tasks.get(task_id)
    if t is not None and getattr(t, "title", None):
        return str(t.title)
    if isinstance(item, dict):
        src_id = item.get("source_task_id")
        if src_id and src_id in tasks and getattr(tasks[src_id], "title", None):
            base = str(tasks[src_id].title)
            return f"{base}（落地接入）" if str(task_id).startswith("SYS-LND-") else base
    if str(task_id).startswith("SYS-LND-"):
        return f"叙事落地接入 · {str(task_id)[8:]}"
    return str(task_id)


def _effective_limit(global_limit, project_limit):
    if global_limit is None:
        return project_limit
    if project_limit is None:
        return global_limit
    return min(global_limit, project_limit)


def build_station_board(plans, current, session, limits, now, *, integration=None, template=None):
    """Build real-time per-role worker station occupancy and active/queued tasks.

    Read-only projection derived solely from durable execution plans, active
    unexpired claims, and total-integration state. Never exposes claim tokens.
    """
    global_disciplines, _, global_pending = _usage(plans, now)
    project_disciplines, _, _ = _usage([current] if current else [], now)
    project_limits = template.capacity.model_dump(exclude_none=True) if template else {}
    global_slots = _slots(global_disciplines, limits)
    project_slots = _slots(project_disciplines, project_limits)

    active_by_disc = {d: [] for d, _, _ in STATION_DEFS}
    queued_by_disc = {d: [] for d, _, _ in STATION_DEFS}
    done_by_disc = Counter()
    failed_by_disc = Counter()
    pending_review_by_disc = Counter()
    review_active = []
    seen_task_ids = set()

    dispatched = (current or {}).get("dispatched") or {}
    planned_groups = (current or {}).get("groups") or {}

    for gid, group in dispatched.items():
        if not isinstance(group, dict) or group.get("abandoned"):
            continue
        for item_id, item in (group.get("items") or {}).items():
            if not isinstance(item, dict):
                continue
            disc = str(item.get("discipline") or "system")
            if disc not in active_by_disc:
                disc = "system"
            state = str(item.get("state") or "QUEUED")
            claim = item.get("claim")
            src_tid = str(item.get("source_task_id") or item_id)
            seen_task_ids.add(src_tid)
            title = _task_title(session, item_id, item)
            if state == "EXECUTING" and isinstance(claim, dict) and float(claim.get("expires_at") or 0) > now:
                active_by_disc[disc].append({
                    "item_id": str(item_id),
                    "task_id": src_tid,
                    "title": title,
                    "group_id": str(gid),
                    "state": state,
                    "stage_zh": _ITEM_STAGE_ZH.get(state, "生产中"),
                    "worker_id": str(claim.get("worker_id") or claim.get("actor") or ""),
                    "expires_at": claim.get("expires_at"),
                })
            elif state in ("SCREENING", "SUBMITTED", "PENDING_GOD"):
                pending_review_by_disc[disc] += 1
                review_active.append({
                    "item_id": str(item_id),
                    "task_id": src_tid,
                    "title": title,
                    "group_id": str(gid),
                    "discipline": disc,
                    "state": state,
                    "stage_zh": _ITEM_STAGE_ZH.get(state, state),
                })
            elif state == "APPROVED":
                done_by_disc[disc] += 1
            elif state in ("QUEUED", "SCREEN_REJECTED", "REJECTED_BY_GOD"):
                if state in ("SCREEN_REJECTED", "REJECTED_BY_GOD"):
                    failed_by_disc[disc] += 1
                queued_by_disc[disc].append({
                    "item_id": str(item_id),
                    "task_id": src_tid,
                    "title": title,
                    "group_id": str(gid),
                    "state": state,
                    "wait_reason": "退回待重试" if state != "QUEUED" else "等待认领",
                })
            elif state in ("BLOCKED", "WAITING_DISPOSITION"):
                failed_by_disc[disc] += 1

    # Planned but not yet dispatched groups -> queued tasks waiting for L2 authorization
    tasks_map = getattr(session, "tasks", None) or {}
    for gid, entry in planned_groups.items():
        if gid in dispatched or not isinstance(entry, dict):
            continue
        for tid in entry.get("task_ids") or []:
            tid_s = str(tid)
            if tid_s in seen_task_ids:
                continue
            task_obj = tasks_map.get(tid_s)
            if task_obj is None:
                continue
            disc = DISCIPLINES.get(getattr(task_obj, "kind", None))
            if not disc or disc not in queued_by_disc:
                continue
            seen_task_ids.add(tid_s)
            queued_by_disc[disc].append({
                "item_id": tid_s,
                "task_id": tid_s,
                "title": _task_title(session, tid_s),
                "group_id": str(gid),
                "state": "WAITING",
                "wait_reason": "等待编排派发",
            })

    total_limit = _effective_limit(global_slots["total"]["limit"], project_slots["total"]["limit"])
    total_used = global_slots["total"]["used"]
    total_free = max(0, total_limit - total_used) if total_limit is not None else None
    total_full = bool(total_limit is not None and total_used >= total_limit)

    stations = []
    for disc, label, suit in STATION_DEFS:
        g_slot = global_slots.get(disc) or {"used": 0, "limit": limits.get("discipline")}
        p_slot = project_slots.get(disc) or {"used": 0, "limit": None}
        used = int(g_slot["used"])
        proj_used = int(p_slot["used"])
        eff_limit = _effective_limit(g_slot["limit"], p_slot["limit"])
        free = max(0, eff_limit - used) if eff_limit is not None else None
        is_full = bool(eff_limit is not None and used >= eff_limit)
        # Refine queued wait_reason when station or total capacity is full
        q_list = []
        for q in queued_by_disc[disc]:
            q_copy = dict(q)
            if q_copy["state"] == "QUEUED" and (is_full or total_full):
                q_copy["wait_reason"] = "等待空余工位"
            q_list.append(q_copy)
        stations.append({
            "station_id": disc,
            "label": label,
            "suit": suit,
            "kind": "producer",
            "used": used,
            "limit": eff_limit,
            "free": free,
            "is_full": is_full,
            "project_used": proj_used,
            "other_projects_used": max(0, used - proj_used),
            "active_tasks": active_by_disc[disc],
            "queued_tasks": q_list,
            "pending_review_count": int(pending_review_by_disc[disc]),
            "done_count": int(done_by_disc[disc]),
            "failed_count": int(failed_by_disc[disc]),
        })

    # Observer station 1: Review & Human Gate
    rev_limit = _effective_limit(limits.get("pending_review"), project_limits.get("pending_review"))
    rev_used = max(len(review_active), len(global_pending))
    stations.append({
        "station_id": "review",
        "label": "审校与把关",
        "suit": "◎",
        "kind": "review",
        "used": rev_used,
        "limit": rev_limit,
        "free": max(0, rev_limit - rev_used) if rev_limit is not None else None,
        "is_full": bool(rev_limit is not None and rev_used >= rev_limit),
        "project_used": len(review_active),
        "other_projects_used": max(0, len(global_pending) - sum(1 for x in review_active if x["state"] == "PENDING_GOD")),
        "active_tasks": review_active,
        "queued_tasks": [],
        "pending_review_count": sum(1 for x in review_active if x["state"] == "PENDING_GOD"),
        "done_count": sum(done_by_disc.values()),
        "failed_count": sum(failed_by_disc.values()),
    })

    # Observer station 2: Total Integration & QA-FINAL
    integ = integration if isinstance(integration, dict) else {}
    integ_state = str(integ.get("state") or "")
    counts = integ.get("counts") if isinstance(integ.get("counts"), dict) else {}
    pkgs = integ.get("packages") if isinstance(integ.get("packages"), list) else []
    integ_active = []
    integ_queued = []
    for pkg in pkgs:
        if not isinstance(pkg, dict):
            continue
        pst = str(pkg.get("status") or "").upper()
        gid = str(pkg.get("group_id") or "")
        if pst == "VERIFYING":
            integ_active.append({
                "item_id": gid,
                "task_id": gid,
                "title": f"{gid} 合流验证",
                "group_id": gid,
                "state": "VERIFYING",
                "stage_zh": "总合流验证中",
            })
        elif pst in ("QUEUED", "DIRTY"):
            integ_queued.append({
                "item_id": gid,
                "task_id": gid,
                "title": f"{gid} {'待复验' if pst == 'DIRTY' else '排队合流'}",
                "group_id": gid,
                "state": pst,
                "wait_reason": "待总合流器验证",
            })
    if integ_state == "QA_FINAL_RUNNING":
        integ_active.append({
            "item_id": "QA-FINAL",
            "task_id": "QA-FINAL",
            "title": "全链路封版终检",
            "group_id": "QA-FINAL",
            "state": "RUNNING",
            "stage_zh": "终检运行中",
        })
    qa_final = integ.get("qa_final") if isinstance(integ.get("qa_final"), dict) else None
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
        "pending_review_count": 1 if integ_state == "AWAITING_TOTAL_ACCEPTANCE" else 0,
        "done_count": int(counts.get("merged") or 0),
        "failed_count": int(counts.get("rejected") or 0) + int(counts.get("suspended_req_defect") or 0),
        "summary": {
            "state": integ_state or None,
            "merged": int(counts.get("merged") or 0),
            "expected_merged": integ.get("expected_merged"),
            "expected_total": integ.get("expected_total"),
            "qa_passed": qa_final.get("passed") if qa_final else None,
        },
    })

    return {
        "schema_version": "station-board/v1",
        "source": "execution_live",
        "total": {
            "used": total_used,
            "limit": total_limit,
            "free": total_free,
            "is_full": total_full,
        },
        "stations": stations,
    }
