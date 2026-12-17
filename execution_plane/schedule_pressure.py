"""E12 schedule-pressure payload builder (L3 -> L2 ``execution_status_report``).

Pure functions only: no I/O, no mutation of ``session`` / ``plan`` inputs.
The receiving side (``orchestrator.descoping.plan_descoping``, reached via
``engine.sync_execution`` -> ``_maybe_auto_descope_locked``) reads the
pressure fields flattened at the top level of the report payload:

- ``available_hours`` (required, finite number > 0)
- ``estimated_remaining_hours`` (required, finite number >= 0)
- ``item_states`` (optional ``{task_id: state}``; only ``QUEUED`` counts as
  not-started, tasks absent from the mapping are treated as ``QUEUED``)
- ``velocity`` / ``note`` (free-form)

Estimation basis (``estimated_remaining_hours``):

- Primary: sum of ``estimate_hours + delay_hours`` over unfinished session
  tasks.  A task is excluded when it is in a terminal L2 state
  (``SUCCEEDED`` / ``SKIPPED``) or when any dispatched execution item that
  maps back to it (via ``source_task_id``) is already ``APPROVED``.
  Undispatched tasks still count (their work remains); they are simply
  absent from ``item_states``, which the receiver reads as ``QUEUED``.
- Fallback (no session task data at all): unfinished dispatched items
  (not ``APPROVED`` / ``ABANDONED``) x ``FALLBACK_HOURS_PER_ITEM``.
  The basis used is always recorded in ``velocity["basis"]``.

``item_states`` lists dispatched items only, keyed by ``source_task_id``
(falling back to the item's own ``task_id``) so landing items
(``SYS-LND-*``) report against their source task.  When several items map
to the same key their states are merged conservatively: ``QUEUED`` only
survives when every mapped item is ``QUEUED``; otherwise the
"most started" state wins, so a queued landing item can never mask an
already-started (or approved) source item and make it look descopable.
"""

from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime, timezone
from typing import Any, Dict, Mapping, Optional

#: Schema default for ``TaskRecord.estimate_hours`` (se_contracts.schemas);
#: used when a task carries no usable estimate.
DEFAULT_ESTIMATE_HOURS = 4.0
#: Fallback per-item estimate when there is no session task data.
FALLBACK_HOURS_PER_ITEM = 4.0

TERMINAL_TASK_STATES = frozenset({"SUCCEEDED", "SKIPPED"})
REWORK_ITEM_STATES = frozenset({"SCREEN_REJECTED", "REJECTED_BY_GOD", "WAITING_DISPOSITION"})
_DONE_ITEM_STATES = frozenset({"APPROVED", "ABANDONED"})

# Merge rank for item_states collisions on one source task: higher means
# "more started".  QUEUED (not started) is the only state the receiver
# treats as descopable, so it must lose against everything else.
_STATE_RANK = {
    "QUEUED": 0,
    "ABANDONED": 1,
    "APPROVED": 2,
    "SCREEN_REJECTED": 3,
    "REJECTED_BY_GOD": 3,
    "WAITING_DISPOSITION": 3,
    "SUBMITTED": 4,
    "SCREENING": 4,
    "PENDING_GOD": 4,
    "EXECUTING": 5,
}
_UNKNOWN_STATE_RANK = 3


def validate_available_hours(value: Any) -> float:
    """Return ``value`` as a positive finite float, else raise ``ValueError``.

    Booleans, numeric strings, ``None``, NaN/infinity and values <= 0 are
    all rejected: the receiver requires a real JSON number > 0, and a
    silently-coerced availability figure would drive wrong descoping.
    Callers decide how to handle the error (explicit operator input ->
    surface it; stored config -> treat as unconfigured).
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"available_hours 必须是 > 0 的数值，收到 {value!r}")
    hours = float(value)
    if not math.isfinite(hours) or hours <= 0:
        raise ValueError(f"available_hours 必须是 > 0 的有限数值，收到 {value!r}")
    return hours


def _field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _state_text(value: Any) -> str:
    # TaskStatus is a str-Enum; .value is the wire form ("SUCCEEDED"),
    # while str() would give "TaskStatus.SUCCEEDED".
    text = getattr(value, "value", value)
    return str(text) if text is not None else ""


def _hours(value: Any, default: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    hours = float(value)
    if not math.isfinite(hours):
        return default
    return max(hours, 0.0)


def _dispatched_items(plan: Any) -> list:
    items = []
    dispatched = _field(plan, "dispatched") if plan is not None else None
    if isinstance(dispatched, Mapping):
        groups = dispatched.values()
    elif isinstance(dispatched, (list, tuple)):
        groups = dispatched
    else:
        groups = ()
    for group in groups:
        group_items = _field(group, "items")
        if isinstance(group_items, Mapping):
            items.extend(v for v in group_items.values() if isinstance(v, Mapping))
        elif isinstance(group_items, (list, tuple)):
            items.extend(v for v in group_items if isinstance(v, Mapping))
    return items


def _reported_at(now: Any) -> str:
    if now is None:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(now, str):
        return now
    if isinstance(now, datetime):
        return now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(now, (int, float)) and not isinstance(now, bool):
        return datetime.fromtimestamp(float(now), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    raise ValueError(f"now 必须是 None / ISO 字符串 / datetime / epoch 秒，收到 {now!r}")


def build_schedule_pressure(
    session: Any,
    plan: Any,
    available_hours: Any,
    note: Optional[str] = None,
    now: Any = None,
) -> Dict[str, Any]:
    """Build the flattened E12 schedule-pressure fields.

    Raises ``ValueError`` when ``available_hours`` is not a finite
    number > 0 (see :func:`validate_available_hours`); the caller owns
    the fallback (reject the request vs. send a legacy report).
    """
    available = validate_available_hours(available_hours)
    if note is not None and not isinstance(note, str):
        raise ValueError(f"note 必须是字符串或 None，收到 {note!r}")

    items = _dispatched_items(plan)
    item_states: Dict[str, str] = {}
    approved_task_ids = set()
    approved_items = remaining_items = rework_items = 0
    for item in items:
        state = _state_text(item.get("state")) or "QUEUED"
        key = item.get("source_task_id") or item.get("task_id")
        if isinstance(key, str) and key:
            previous = item_states.get(key)
            if previous is None or _STATE_RANK.get(state, _UNKNOWN_STATE_RANK) > _STATE_RANK.get(
                previous, _UNKNOWN_STATE_RANK
            ):
                item_states[key] = state
            if state == "APPROVED":
                approved_task_ids.add(key)
        if state == "APPROVED":
            approved_items += 1
        elif state != "ABANDONED":
            remaining_items += 1
        if state in REWORK_ITEM_STATES:
            rework_items += 1

    tasks = _field(session, "tasks") if session is not None else None
    if isinstance(tasks, Mapping):
        task_rows = list(tasks.items())
    elif isinstance(tasks, (list, tuple)):
        task_rows = [(_field(task, "task_id"), task) for task in tasks]
    else:
        task_rows = []

    if task_rows:
        estimated = 0.0
        for task_id, task in task_rows:
            tid = task_id if isinstance(task_id, str) and task_id else _field(task, "task_id")
            if _state_text(_field(task, "state")) in TERMINAL_TASK_STATES:
                continue
            if isinstance(tid, str) and tid in approved_task_ids:
                continue
            estimated += _hours(_field(task, "estimate_hours"), DEFAULT_ESTIMATE_HOURS)
            estimated += _hours(_field(task, "delay_hours"), 0.0)
        velocity: Dict[str, Any] = {
            "approved_items": approved_items,
            "remaining_items": remaining_items,
            "rework_items": rework_items,
            "basis": "session_estimate_hours",
        }
    else:
        estimated = remaining_items * FALLBACK_HOURS_PER_ITEM
        velocity = {
            "approved_items": approved_items,
            "remaining_items": remaining_items,
            "rework_items": rework_items,
            "basis": "fallback_remaining_items_x_4h",
            "fallback_hours_per_item": FALLBACK_HOURS_PER_ITEM,
        }

    return {
        "available_hours": round(available, 2),
        "estimated_remaining_hours": round(estimated, 2),
        "item_states": item_states,
        "velocity": velocity,
        "note": note,
        "reported_at": _reported_at(now),
    }


def schedule_pressure_signature(pressure: Mapping[str, Any]) -> str:
    """Stable dedup signature over the substantive pressure fields.

    ``reported_at`` and ``note`` are excluded: a re-send that only
    refreshes the timestamp or rewords the note carries no new
    scheduling information and must not defeat throttling.
    """
    material = {
        "available_hours": pressure.get("available_hours"),
        "estimated_remaining_hours": pressure.get("estimated_remaining_hours"),
        "item_states": pressure.get("item_states") or {},
        "velocity": pressure.get("velocity") or {},
    }
    encoded = json.dumps(material, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()
