"""Pure L2 async job facade for control-plane & verification operations.

Supports: step, dispatch, sync, e8_receive, qa_final, build_smoke.
Zero coupling to execution_plane internals.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import logging
from pathlib import Path
import threading
from typing import TYPE_CHECKING, Any, Dict, List, Optional
from uuid import uuid4

from se_contracts.schemas import OrchestratorError
from se_contracts.state_owner import atomic_write_text, utc_now_iso

if TYPE_CHECKING:
    from .engine import OrchestratorEngine

logger = logging.getLogger("orchestrator.job_runner")

SUPPORTED_JOB_ACTIONS = {"step", "dispatch", "sync", "e8_receive", "qa_final", "build_smoke"}
EXCLUSIVE_ACTIONS = {"step", "dispatch", "sync", "e8_receive", "qa_final"}


class OrchestrationJobRunner:
    """Per-project mutually exclusive async job facade around synchronous L2 control methods."""

    def __init__(self, engine: "OrchestratorEngine", jobs_root: Path, *, max_workers: int = 4) -> None:
        self._engine = engine
        self._jobs_root = jobs_root.resolve()
        self._jobs_root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._jobs: Dict[str, Dict[str, Any]] = {}
        self._events: Dict[str, threading.Event] = {}
        self._pool = ThreadPoolExecutor(max_workers=max(1, int(max_workers)), thread_name_prefix="orch-job")
        self._recover_interrupted_jobs()

    def _recover_interrupted_jobs(self) -> None:
        """On process start, fail jobs that were left PENDING/RUNNING by a crash."""
        if not self._jobs_root.exists():
            return
        with self._lock:
            for fpath in sorted(self._jobs_root.glob("*/*.json")):
                try:
                    job = json.loads(fpath.read_text(encoding="utf-8"))
                except Exception as exc:
                    logger.warning("Ignoring unreadable orchestration job %s: %s", fpath, exc)
                    continue
                if not isinstance(job, dict) or not job.get("job_id") or not job.get("project_id"):
                    continue
                if job.get("status") not in ("PENDING", "RUNNING"):
                    continue
                job["status"] = "FAILED"
                job["error"] = {
                    "error_code": "ERR_JOB_INTERRUPTED",
                    "message": "服务重启，未完成作业已终止，请重新提交。",
                    "details": {},
                }
                job["finished_at"] = utc_now_iso()
                self._jobs[job["job_id"]] = job
                self._persist_locked(job)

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
        # Validate project exists
        self._engine.get_session(project_id)

        body = dict(payload or {})
        with self._lock:
            if action in EXCLUSIVE_ACTIONS:
                active = next(
                    (
                        j
                        for j in self._jobs.values()
                        if j["project_id"] == project_id
                        and j["action"] in EXCLUSIVE_ACTIONS
                        and j["status"] in ("PENDING", "RUNNING")
                    ),
                    None,
                )
                if active is not None:
                    raise OrchestratorError(
                        "ERR_JOB_CONFLICT",
                        f"项目 {project_id} 已有进行中的控制任务 {active['job_id']} ({active['action']})。",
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

        try:
            self._pool.submit(self._run_job, job_id)
        except Exception as exc:
            with self._lock:
                job = self._jobs[job_id]
                job["status"] = "FAILED"
                job["error"] = {"error_code": "ERR_INTERNAL", "message": f"异步任务提交失败: {exc}", "details": {}}
                job["finished_at"] = utc_now_iso()
                self._persist_locked(job)
                self._events[job_id].set()
            raise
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
            elif action == "dispatch":
                result = self._engine.dispatch_ready_groups(project_id, group_id=body.get("group_id"))
            elif action == "sync":
                result = self._engine.sync_execution(project_id)
            elif action == "e8_receive":
                gid = str(body.get("group_id") or "")
                if not gid:
                    raise OrchestratorError("ERR_SCHEMA_INVALID", "e8_receive 缺少 group_id。")
                result = self._engine.receive_e8_package(project_id, gid)
            elif action == "qa_final":
                result = self._engine.run_qa_final(project_id)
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
            try:
                self._engine._record_runtime_error(project_id, f"control_job:{action}", exc)
            except Exception:
                logger.exception("Failed to record runtime error for job %s (%s/%s)", job_id, project_id, action)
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
        finally:
            with self._lock:
                job = self._jobs.get(job_id)
                if job is not None and job.get("status") == "RUNNING":
                    job["status"] = "FAILED"
                    job["error"] = job.get("error") or {
                        "error_code": "ERR_INTERNAL",
                        "message": "异步任务异常中断未写入终态。",
                        "details": {},
                    }
                    job["finished_at"] = job.get("finished_at") or utc_now_iso()
                    try:
                        self._persist_locked(job)
                    except Exception:
                        logger.exception("Failed to persist terminal state for job %s", job_id)
                ev = self._events.get(job_id)
                if ev is not None:
                    ev.set()

    def get_job(self, project_id: str, job_id: str) -> Dict[str, Any]:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is not None and job["project_id"] == project_id:
                return dict(job)
        fpath = self._job_file(project_id, job_id)
        if fpath.is_file():
            return json.loads(fpath.read_text(encoding="utf-8"))
        raise OrchestratorError("ERR_JOB_NOT_FOUND", f"未找到异步控制任务: {job_id}")

    def list_jobs(self, project_id: str, *, limit: int = 30) -> List[Dict[str, Any]]:
        with self._lock:
            mem = {j["job_id"]: dict(j) for j in self._jobs.values() if j["project_id"] == project_id}
        pdir = self._jobs_root / project_id
        if pdir.is_dir():
            for fp in pdir.glob("*.json"):
                if fp.stem not in mem:
                    try:
                        mem[fp.stem] = json.loads(fp.read_text(encoding="utf-8"))
                    except Exception as exc:
                        logger.warning("Skipping corrupt job record %s: %s", fp.name, exc)
        items = sorted(mem.values(), key=lambda x: str(x.get("created_at", "")), reverse=True)
        return items[:limit]

    def wait_job(self, project_id: str, job_id: str, *, timeout: float = 30.0) -> Dict[str, Any]:
        ev = self._events.get(job_id)
        if ev is not None:
            ev.wait(timeout=timeout)
        return self.get_job(project_id, job_id)

    def active_jobs_for(self, project_id: str) -> List[Dict[str, Any]]:
        """进行中（PENDING/RUNNING）的控制作业摘要。"""
        with self._lock:
            return [
                dict(j)
                for j in self._jobs.values()
                if j.get("project_id") == project_id and j.get("status") in ("PENDING", "RUNNING")
            ]

    def purge_project(self, project_id: str) -> int:
        """删除项目的终态作业内存记录（调用方需先确认无进行中作业）。"""
        with self._lock:
            ids = [jid for jid, j in self._jobs.items() if j.get("project_id") == project_id]
            for jid in ids:
                self._jobs.pop(jid, None)
                self._events.pop(jid, None)
            return len(ids)

    def shutdown(self) -> None:
        self._pool.shutdown(wait=False)
