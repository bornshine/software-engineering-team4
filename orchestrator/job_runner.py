"""Independent async job facade for long-running orchestrator actions (step / wave / build_smoke).

Job metadata is stored in memory and mirrored to state_root/orchestration_jobs/
without touching SessionState, execution.sqlite3, or the project Git workspace.
"""

from __future__ import annotations

import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional
from uuid import uuid4

from .schemas import OrchestratorError
from .state_store import atomic_write_text, utc_now_iso

if TYPE_CHECKING:
    from .engine import OrchestratorEngine

logger = logging.getLogger("orchestrator.job_runner")

SUPPORTED_JOB_ACTIONS = {"step", "wave", "build_smoke"}
SCHEDULING_ACTIONS = {"step", "wave"}


class OrchestrationJobRunner:
    """Per-project mutually exclusive async job facade around synchronous engine methods."""

    def __init__(self, engine: "OrchestratorEngine", jobs_root: Path, *, max_workers: int = 4) -> None:
        self._engine = engine
        self._jobs_root = jobs_root.resolve()
        self._jobs_root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._jobs: Dict[str, Dict[str, Any]] = {}
        self._events: Dict[str, threading.Event] = {}
        self._pool = ThreadPoolExecutor(max_workers=max(1, int(max_workers)), thread_name_prefix="orch-job")

    def _job_file(self, project_id: str, job_id: str) -> Path:
        return self._jobs_root / project_id / f"{job_id}.json"

    def _persist_locked(self, job: Dict[str, Any]) -> None:
        try:
            safe = self._engine.guard.redact_obj(job)
            atomic_write_text(
                self._job_file(job["project_id"], job["job_id"]),
                json.dumps(safe, ensure_ascii=False, indent=2) + "\n",
            )
        except Exception as exc:
            logger.warning("Failed to persist orchestration job %s: %s", job.get("job_id"), exc)

    def submit(self, project_id: str, action: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if action not in SUPPORTED_JOB_ACTIONS:
            raise OrchestratorError(
                "ERR_CONTROL_INVALID",
                f"不支持的异步控制动作: {action}（仅支持 {sorted(SUPPORTED_JOB_ACTIONS)}）",
            )

        # 前置同步校验：项目存在、非远端执行角色、同项目调度任务互斥
        session = self._engine.get_session(project_id)
        if self._engine.execution.remote_role(session) == "execution":
            raise OrchestratorError("ERR_EXEC_CONFLICT", "执行端不能触发编排异步控制任务。")

        body = dict(payload or {})
        with self._lock:
            if action in SCHEDULING_ACTIONS:
                rt = self._engine.get_runtime_status(project_id)
                if rt.get("auto_running"):
                    raise OrchestratorError("ERR_JOB_CONFLICT", f"项目 {project_id} 正在自动调度中，无法并发提交 {action} 任务。")
                active = next(
                    (
                        j
                        for j in self._jobs.values()
                        if j["project_id"] == project_id
                        and j["action"] in SCHEDULING_ACTIONS
                        and j["status"] in ("PENDING", "RUNNING")
                    ),
                    None,
                )
                if active is not None:
                    raise OrchestratorError(
                        "ERR_JOB_CONFLICT",
                        f"项目 {project_id} 已有进行中的调度任务 {active['job_id']} ({active['action']})。",
                        {"active_job_id": active["job_id"], "active_action": active["action"]},
                    )

            job_id = str(uuid4())
            now = utc_now_iso()
            job: Dict[str, Any] = {
                "job_id": job_id,
                "project_id": project_id,
                "action": action,
                "status": "PENDING",
                "payload": body,
                "result": None,
                "error": None,
                "created_at": now,
                "started_at": None,
                "finished_at": None,
            }
            done_ev = threading.Event()
            self._jobs[job_id] = job
            self._events[job_id] = done_ev
            self._persist_locked(job)
            snapshot = dict(job)

        self._pool.submit(self._run_job, job_id)
        return snapshot

    def _run_job(self, job_id: str) -> None:
        with self._lock:
            job = self._jobs[job_id]
            job["status"] = "RUNNING"
            job["started_at"] = utc_now_iso()
            self._persist_locked(job)
            project_id = job["project_id"]
            action = job["action"]
            body = dict(job["payload"])

        try:
            if action == "step":
                result = self._engine.control(project_id, "step")
            elif action == "wave":
                max_tasks = body.get("max_tasks")
                dispatched = self._engine.run_wave(
                    project_id,
                    max_tasks=int(max_tasks) if max_tasks is not None else None,
                )
                sess = self._engine.get_session(project_id)
                result = {
                    "dispatched": dispatched,
                    "project_state": sess.project_state.value,
                    "last_event_seq": sess.last_event_seq,
                }
            elif action == "build_smoke":
                result = self._engine.run_project_build_smoke(
                    project_id,
                    target_commit=body.get("target_commit"),
                    stage=str(body.get("stage") or "E8_RECEIPT"),
                    group_id=body.get("group_id"),
                    force_run=bool(body.get("force_run", False)),
                )
            else:
                raise OrchestratorError("ERR_CONTROL_INVALID", f"未知异步任务动作: {action}")
        except OrchestratorError as exc:
            logger.warning("Orchestration job %s (%s/%s) failed: %s", job_id, project_id, action, exc.message)
            with self._lock:
                job = self._jobs[job_id]
                job["status"] = "FAILED"
                job["error"] = {"error_code": exc.code, "message": exc.message, "details": exc.details}
                job["finished_at"] = utc_now_iso()
                self._persist_locked(job)
                self._events[job_id].set()
        except Exception as exc:
            self._engine._record_runtime_error(project_id, f"control_job:{action}", exc)
            with self._lock:
                job = self._jobs[job_id]
                job["status"] = "FAILED"
                job["error"] = {"error_code": "ERR_INTERNAL", "message": str(exc), "details": {}}
                job["finished_at"] = utc_now_iso()
                self._persist_locked(job)
                self._events[job_id].set()
        else:
            with self._lock:
                job = self._jobs[job_id]
                job["status"] = "SUCCEEDED"
                job["result"] = result
                job["finished_at"] = utc_now_iso()
                self._persist_locked(job)
                self._events[job_id].set()

    def get_job(self, project_id: str, job_id: str) -> Dict[str, Any]:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is not None and job["project_id"] == project_id:
                return dict(job)
        disk_path = self._job_file(project_id, job_id)
        if disk_path.is_file():
            return json.loads(disk_path.read_text(encoding="utf-8"))
        raise OrchestratorError("ERR_JOB_NOT_FOUND", f"未找到异步任务 {job_id}。")

    def list_jobs(self, project_id: str) -> List[Dict[str, Any]]:
        with self._lock:
            in_mem = {j["job_id"]: dict(j) for j in self._jobs.values() if j["project_id"] == project_id}
        pdir = self._jobs_root / project_id
        if pdir.is_dir():
            for fp in sorted(pdir.glob("*.json")):
                if fp.stem not in in_mem:
                    try:
                        in_mem[fp.stem] = json.loads(fp.read_text(encoding="utf-8"))
                    except Exception:
                        pass
        return sorted(in_mem.values(), key=lambda x: x.get("created_at", ""), reverse=True)

    def wait_job(self, project_id: str, job_id: str, timeout: float = 30.0) -> Dict[str, Any]:
        with self._lock:
            ev = self._events.get(job_id)
        if ev is not None:
            ev.wait(timeout=timeout)
        return self.get_job(project_id, job_id)

    def shutdown(self) -> None:
        self._pool.shutdown(wait=False)
