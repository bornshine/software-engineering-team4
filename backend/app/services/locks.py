from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import AsyncIterator

from app.db import utc_now_iso
from app.errors import WorkbenchError


@dataclass
class ActiveJob:
    job_id: str
    project_id: str
    layer: str
    operation: str
    actor: str
    started_at: str


class LockManager:
    """Strict lock hierarchy preventing SQLite <-> Merge AB-BA deadlocks.

    1. Group production lock: per (project_id, group_id)
    2. Project serial merge lock: per project_id (NEVER held inside SQLite txn)
    3. Project exclusive job registry: detects duplicate runs and returns HTTP 409
       carrying the active job_id for transparent frontend takeover.
    """

    def __init__(self) -> None:
        self._group_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._merge_locks: dict[str, asyncio.Lock] = {}
        self._active_jobs: dict[str, ActiveJob] = {}
        self._guard = asyncio.Lock()

    def group_lock(self, project_id: str, group_id: str) -> asyncio.Lock:
        key = (project_id, group_id)
        lock = self._group_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._group_locks[key] = lock
        return lock

    def merge_lock(self, project_id: str) -> asyncio.Lock:
        lock = self._merge_locks.get(project_id)
        if lock is None:
            lock = asyncio.Lock()
            self._merge_locks[project_id] = lock
        return lock

    def get_active_job(self, project_id: str) -> ActiveJob | None:
        return self._active_jobs.get(project_id)

    @asynccontextmanager
    async def exclusive_job(
        self,
        *,
        project_id: str,
        layer: str,
        operation: str,
        actor: str,
    ) -> AsyncIterator[ActiveJob]:
        async with self._guard:
            existing = self._active_jobs.get(project_id)
            if existing is not None:
                raise WorkbenchError(
                    "JOB_CONFLICT",
                    layer=layer,
                    meaning=f"项目正在执行「{existing.operation}」，当前活跃作业为 {existing.job_id}。",
                    details={
                        "active_job_id": existing.job_id,
                        "active_layer": existing.layer,
                        "active_operation": existing.operation,
                        "active_actor": existing.actor,
                        "started_at": existing.started_at,
                    },
                )
            job = ActiveJob(
                job_id=f"job_{uuid.uuid4().hex[:10]}",
                project_id=project_id,
                layer=layer,
                operation=operation,
                actor=actor,
                started_at=utc_now_iso(),
            )
            self._active_jobs[project_id] = job
        try:
            yield job
        finally:
            async with self._guard:
                current = self._active_jobs.get(project_id)
                if current is not None and current.job_id == job.job_id:
                    self._active_jobs.pop(project_id, None)
