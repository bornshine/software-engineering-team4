from __future__ import annotations

import asyncio
import os
import socket
import threading
import uuid
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Iterator

from app.db import CrossProcessFileLock as _CrossProcessFileLock
from app.db import Database, utc_now_iso
from app.errors import WorkbenchError


class _NullLock:
    def release(self) -> None:
        return None


@dataclass
class ActiveJob:
    job_id: str
    project_id: str
    layer: str
    operation: str
    actor: str
    started_at: str
    target: str = ""
    interrupted_jobs: list[dict[str, Any]] = field(default_factory=list)
    owner_host: str = ""


class LockManager:
    """Strict lock hierarchy preventing SQLite <-> Merge AB-BA deadlocks.

    1. Group production lock: per (project_id, group_id)
    2. Project serial merge lock: per project_id (NEVER held inside SQLite txn)
    3. Project exclusive job registry: detects duplicate runs and returns HTTP 409
       carrying the active job_id for transparent frontend takeover.

    CON-04 / CON-05: when a Database and lock directory are configured, every
    job also holds an OS-level file lock for the project (single writer across
    processes, automatically released on process crash) and is persisted in the
    ``jobs`` table so an interrupted task is visible and recoverable after a
    restart instead of being silently lost.
    """

    def __init__(self, db: Database | None = None, lock_dir: Path | None = None) -> None:
        self._group_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._merge_locks: dict[str, asyncio.Lock] = {}
        self._active_jobs: dict[str, ActiveJob] = {}
        self._guard = asyncio.Lock()
        # ``exclusive_job`` runs on the event loop, while some human controls are
        # synchronous FastAPI handlers executed in worker threads.  This tiny
        # cross-thread guard makes the check-and-register step atomic for both.
        self._state_guard = threading.RLock()
        self._db = db
        if lock_dir is None and db is not None:
            lock_dir = getattr(db, "lock_dir", None)
        self._lock_dir = lock_dir

    # ------------------------------------------------------------------
    # Lock primitives
    # ------------------------------------------------------------------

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
        with self._state_guard:
            return self._active_jobs.get(project_id)

    def probe_project_slot(self, project_id: str) -> Any | None:
        """Return a held slot token if no live job owns the project, else None.

        Used by startup reconciliation (CON-07) to distinguish an orphaned
        ``running`` job row from a real job actively executing in another
        instance/process.  The caller must release the returned token.
        """
        with self._state_guard:
            if project_id in self._active_jobs:
                return None
        if self._lock_dir is None:
            return _NullLock()
        file_lock = _CrossProcessFileLock(Path(self._lock_dir) / f"{project_id}.job.lock")
        if not file_lock.acquire():
            return None
        return file_lock

    # ------------------------------------------------------------------
    # Job registry / persistence helpers
    # ------------------------------------------------------------------

    def _conflict(self, project_id: str, layer: str, existing: ActiveJob | None, db_row: dict[str, Any] | None = None) -> WorkbenchError:
        if existing is not None:
            job_id = existing.job_id
            active_layer = existing.layer
            operation = existing.operation
            actor = existing.actor
            started_at = existing.started_at
        elif db_row is not None:
            job_id = db_row.get("job_id", "")
            active_layer = db_row.get("layer", "")
            operation = db_row.get("operation", "")
            actor = db_row.get("actor", "")
            started_at = db_row.get("started_at", "")
        else:
            job_id, active_layer, operation, actor, started_at = "", layer, "未知进程任务", "", ""
        return WorkbenchError(
            "JOB_CONFLICT",
            layer=layer,
            meaning=f"项目正在执行「{operation}」，当前活跃作业为 {job_id}。",
            details={
                "active_job_id": job_id,
                "active_layer": active_layer,
                "active_operation": operation,
                "active_actor": actor,
                "started_at": started_at,
                "possible_other_process": existing is None,
            },
        )

    def _acquire_project_slot(
        self, *, project_id: str, layer: str, operation: str, actor: str, target: str, prefix: str
    ) -> tuple[ActiveJob, _CrossProcessFileLock | None]:
        with self._state_guard:
            existing = self._active_jobs.get(project_id)
            if existing is not None:
                raise self._conflict(project_id, layer, existing)
            file_lock: _CrossProcessFileLock | None = None
            if self._lock_dir is not None:
                file_lock = _CrossProcessFileLock(self._lock_dir / f"{project_id}.job.lock")
                if not file_lock.acquire():
                    # Another process (or another LockManager instance in the
                    # same test process) holds the project slot.
                    db_row = None
                    if self._db is not None:
                        running = [j for j in self._db.list_jobs(project_id) if j.get("status") == "running"]
                        db_row = running[-1] if running else None
                    raise self._conflict(project_id, layer, None, db_row)
            if self._db is not None:
                # CON-01/CON-06: a job slot is also a writer; the single-writer
                # lease rejects a second instance that holds no local lock.
                try:
                    self._db.ensure_writer(project_id)
                except BaseException:
                    if file_lock is not None:
                        file_lock.release()
                    raise
            job = ActiveJob(
                job_id=f"{prefix}_{uuid.uuid4().hex[:10]}",
                project_id=project_id,
                layer=layer,
                operation=operation,
                actor=actor,
                started_at=utc_now_iso(),
                target=target,
                owner_host=socket.gethostname(),
            )
            self._active_jobs[project_id] = job
        try:
            if self._db is not None:
                # CON-04: any job still marked running for this project at the
                # moment we own the project slot belongs to a dead process.
                job.interrupted_jobs = self._db.mark_interrupted_jobs(project_id)
                self._db.create_job(
                    {
                        "job_id": job.job_id,
                        "project_id": project_id,
                        "layer": layer,
                        "operation": operation,
                        "actor": actor,
                        "target": target,
                        "status": "running",
                        "current_step": "starting",
                        "started_at": job.started_at,
                        "owner_pid": os.getpid(),
                        "owner_host": job.owner_host,
                    }
                )
        except Exception:
            self._release_slot(job, file_lock)
            raise
        return job, file_lock

    def _release_slot(self, job: ActiveJob, file_lock: _CrossProcessFileLock | None) -> None:
        with self._state_guard:
            current = self._active_jobs.get(job.project_id)
            if current is not None and current.job_id == job.job_id:
                self._active_jobs.pop(job.project_id, None)
        if file_lock is not None:
            file_lock.release()

    def _finish(self, job: ActiveJob, status: str, error: str = "") -> None:
        if self._db is None:
            return
        try:
            row = self._db.get_job(job.job_id)
            if row is not None and row.get("status") != "running":
                # An engine already finalized this job (e.g. finished with a
                # precise summary); never overwrite its terminal status.
                return
            self._db.update_job(
                job.job_id,
                status=status,
                finished_at=utc_now_iso(),
                error=error,
                result_summary="" if error else None,
            )
        except Exception:
            pass

    def update_job_step(self, job_id: str, step: str) -> None:
        if self._db is None:
            return
        try:
            self._db.update_job(job_id, current_step=step)
        except Exception:
            pass

    def finish_job(self, job_id: str, *, status: str, summary: str = "", error: str = "") -> None:
        if self._db is None:
            return
        try:
            self._db.update_job(
                job_id,
                status=status,
                finished_at=utc_now_iso(),
                result_summary=summary,
                error=error,
            )
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Exclusive job context managers
    # ------------------------------------------------------------------

    @contextmanager
    def exclusive_sync_admin(
        self,
        *,
        project_id: str,
        operation: str,
        actor: str,
        target: str = "",
    ) -> Iterator[ActiveJob]:
        """Register a short synchronous human-control operation as an active job.

        The same registry is used by async production jobs, so an admin mutation
        and a background run cannot both pass their mutual-exclusion checks.
        """
        job, file_lock = self._acquire_project_slot(
            project_id=project_id,
            layer="api",
            operation=operation,
            actor=actor,
            target=target,
            prefix="ctrl",
        )
        try:
            yield job
        except BaseException as exc:
            self._finish(job, "failed", error=str(exc)[:500] or type(exc).__name__)
            self._release_slot(job, file_lock)
            raise
        else:
            self._finish(job, "completed")
            self._release_slot(job, file_lock)

    @asynccontextmanager
    async def exclusive_job(
        self,
        *,
        project_id: str,
        layer: str,
        operation: str,
        actor: str,
        target: str = "",
    ) -> AsyncIterator[ActiveJob]:
        async with self._guard:
            job, file_lock = self._acquire_project_slot(
                project_id=project_id,
                layer=layer,
                operation=operation,
                actor=actor,
                target=target,
                prefix="job",
            )
        try:
            yield job
        except BaseException as exc:
            self._finish(job, "failed", error=str(exc)[:500] or type(exc).__name__)
            self._release_slot(job, file_lock)
            raise
        else:
            self._finish(job, "completed")
            self._release_slot(job, file_lock)
