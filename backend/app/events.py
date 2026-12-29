from __future__ import annotations

import asyncio
import json
from collections import defaultdict
from typing import Any

from app.db import Database, utc_now_iso

VALID_SSE_FRAMES = frozenset({"overview", "layer_sync", "event", "stream_delta"})


class EventBus:
    """Unified EventBus: persists formal events to SQLite and fans out 4 SSE frames.

    Frame types strictly limited to:
    - overview
    - layer_sync
    - event
    - stream_delta
    """

    def __init__(self, db: Database) -> None:
        self._db = db
        self._subscribers: dict[str, set[asyncio.Queue[tuple[str, dict[str, Any]]]]] = defaultdict(set)

    def subscribe(self, project_id: str) -> asyncio.Queue[tuple[str, dict[str, Any]]]:
        queue: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue(maxsize=256)
        self._subscribers[project_id].add(queue)
        return queue

    def unsubscribe(self, project_id: str, queue: asyncio.Queue[tuple[str, dict[str, Any]]]) -> None:
        subs = self._subscribers.get(project_id)
        if subs:
            subs.discard(queue)
            if not subs:
                self._subscribers.pop(project_id, None)

    def subscriber_count(self, project_id: str) -> int:
        return len(self._subscribers.get(project_id, set()))

    def _broadcast(self, project_id: str, frame_type: str, data: dict[str, Any]) -> None:
        if frame_type not in VALID_SSE_FRAMES:
            raise ValueError(f"Unsupported SSE frame type: {frame_type}")
        subs = list(self._subscribers.get(project_id, set()))
        for queue in subs:
            try:
                queue.put_nowait((frame_type, data))
            except asyncio.QueueFull:
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
                try:
                    queue.put_nowait((frame_type, data))
                except asyncio.QueueFull:
                    pass

    def emit_event(
        self,
        *,
        project_id: str,
        layer: str,
        kind: str,
        actor: str,
        title: str,
        message: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        record = self._db.append_event(
            project_id=project_id,
            layer=layer,
            kind=kind,
            actor=actor,
            title=title,
            message=message,
            payload=payload,
        )
        self._broadcast(project_id, "event", record)
        return record

    def emit_layer_sync(self, project_id: str, layer: str, revision: int) -> None:
        self._broadcast(project_id, "layer_sync", {"layer": layer, "revision": revision})

    def emit_overview(self, project_id: str, overview: dict[str, Any]) -> None:
        self._broadcast(project_id, "overview", overview)

    def emit_stream_delta(
        self,
        project_id: str,
        *,
        layer: str,
        track: str,
        label: str,
        progress: float,
        detail: str = "",
        active_actor: str = "",
    ) -> None:
        self._broadcast(
            project_id,
            "stream_delta",
            {
                "layer": layer,
                "track": track,
                "label": label,
                "progress": max(0.0, min(1.0, round(progress, 3))),
                "detail": detail,
                "active_actor": active_actor,
                "timestamp": utc_now_iso(),
            },
        )


def format_sse_frame(event_name: str, payload: dict[str, Any]) -> str:
    data = json.dumps(payload, ensure_ascii=False)
    return f"event: {event_name}\ndata: {data}\n\n"
