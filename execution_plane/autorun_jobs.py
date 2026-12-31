"""Bounded, process-local HTTP autorun jobs."""
import threading
import time
from uuid import uuid4

_CLEAN_CHAIN_STOP_REASONS = frozenset({
    "completed",
    "all_done",
    "all_groups_terminal",
    "budget_exhausted",
    "max_groups_exceeded",
    "max_duration_exceeded",
    "awaiting_human_review",
    "awaiting_review",
    "waiting_human_review",
    "waiting_manual_approval",
    "waiting_activation",
    "manual_gate",
    "approval_required",
    "paused_for_review",
    "paused",
    "no_ready_groups",
    "no_runnable_groups",
    "dependency_blocked",
    "authorization_revoked",
})


class AutorunJobs:
    def __init__(self):
        self.lock = threading.Lock()
        self.jobs = {}

    def get(self, project, job_id):
        with self.lock:
            job = self.jobs.get(job_id)
            return job if job and job["project_id"] == project else None

    def active_jobs_for(self, project_id: str) -> list[dict]:
        """Return queued/running autorun job summaries for a project (single source of truth for busy state)."""
        now_mono = time.monotonic()
        out: list[dict] = []
        with self.lock:
            for job in self.jobs.values():
                if job.get("project_id") != project_id:
                    continue
                if job.get("status") not in ("queued", "running"):
                    continue
                started_mono = float(job.get("started_monotonic") or now_mono)
                gid = job.get("group_id")
                kind = str(job.get("job_kind") or "project")
                if kind == "wave":
                    label = "正在并行推进任务波次"
                elif kind == "chain":
                    label = "正在链式自动制作"
                elif gid:
                    label = f"正在执行 {gid}"
                else:
                    label = "正在自动推进任务组"
                status = str(job.get("status") or "")
                row = {
                    "job_id": job.get("job_id"),
                    "token": str(job.get("job_id") or ""),
                    "kind": kind,
                    "group_id": gid,
                    "job_kind": kind,
                    "status": status,
                    "label": label,
                    "started_at": job.get("started_at"),
                    "elapsed_sec": round(max(0.0, now_mono - started_mono), 1),
                    "stage": str(job.get("stage") or ("queued" if status == "queued" else "running")),
                    "stage_label": str(job.get("stage_label") or label),
                    "current": job.get("current"),
                    "total": job.get("total"),
                }
                for extra_key in ("stage_started_at", "meta_exited"):
                    if job.get(extra_key) is not None:
                        row[extra_key] = job.get(extra_key)
                out.append(row)
        return out

    def mark_meta_exited(self, job_id: str) -> None:
        """Mark that the in-memory autorun meta for this job has exited.

        There is a micro-window between the runtime's ``_autorun_exit`` (inside
        the run function's ``finally``) and the worker writing the terminal job
        status. During that window ``active_jobs_for`` still reports
        ``running``; this flag lets ``active_autoruns_for`` skip synthesizing a
        generic placeholder so the job never flashes a vague entry right before
        completion.
        """
        jid = str(job_id or "").strip()
        if not jid:
            return
        with self.lock:
            job = self.jobs.get(jid)
            if job is not None and job.get("status") in ("queued", "running"):
                self.jobs[jid] = dict(job, meta_exited=True)

    def purge_project(self, project_id: str) -> int:
        """清理项目终态任务的内存缓存（调用方需先确认无 queued/running 任务）。"""
        with self.lock:
            ids = [
                jid
                for jid, job in self.jobs.items()
                if job.get("project_id") == project_id and job.get("status") not in ("queued", "running")
            ]
            for jid in ids:
                self.jobs.pop(jid, None)
            return len(ids)

    def submit(self, run, project, **kwargs):
        job_kind = str(kwargs.pop("_job_kind", "project") or "project")
        job_group_id = kwargs.pop("_job_group_id", None)
        inject_job_id = bool(kwargs.pop("_inject_job_id", False))
        if job_group_id is not None:
            job_group_id = str(job_group_id).strip() or None
        job_id = uuid4().hex
        started_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        started_mono = time.monotonic()
        ticket = dict(
            project_id=project,
            job_id=job_id,
            status="queued",
            job_kind=job_kind,
            started_at=started_at,
        )
        if job_group_id:
            ticket["group_id"] = job_group_id
        internal_ticket = dict(ticket, started_monotonic=started_mono)
        with self.lock:
            active = [j for j in self.jobs.values() if j["status"] in ("queued", "running")]
            same_project = [j for j in active if j["project_id"] == project]
            if job_kind == "group" and job_group_id:
                busy = any(
                    j.get("job_kind", "project") != "group"
                    or not j.get("group_id")
                    or j.get("group_id") == job_group_id
                    for j in same_project
                )
            else:
                busy = bool(same_project)
            if busy:
                return 409, {"error_code": "ERR_AUTORUN_BUSY"}
            if len(active) >= 8:
                return 429, {"error_code": "ERR_AUTORUN_CAPACITY"}
            if len(self.jobs) >= 64:
                oldest = next(k for k, j in self.jobs.items() if j["status"] != "running"
                              and j["status"] != "queued")
                del self.jobs[oldest]
            self.jobs[job_id] = internal_ticket

        def update(status, **fields):
            with self.lock:
                self.jobs[job_id] = dict(ticket, status=status, started_monotonic=started_mono, **fields)

        def worker():
            update("running")
            try:
                if inject_job_id:
                    result = run(project, _job_id=job_id, **kwargs)
                else:
                    result = run(project, **kwargs)
                is_dict = isinstance(result, dict)
                errors = result.get("errors") if is_dict else None
                is_wave = is_dict and "wave_groups" in result
                is_chain = job_kind == "chain" or (
                    is_dict and "groups" in result and "stopped_reason" in result
                )
                stopped_reason = str(result.get("stopped_reason") or "").strip() if is_dict else ""
                paused_for_human = bool(is_dict and result.get("paused_for_human"))
                stop_category = str(result.get("stop_category") or "").strip() if is_dict else ""
                if errors:
                    code = errors[0].get("error_code") or "ERR_AUTORUN_FAILED"
                elif paused_for_human:
                    # 统一单组/波次/链式人工暂停终态：停在 PENDING_GOD 或 WAITING_DISPOSITION
                    # 属于正常等待人工介入，一律判 succeeded（不再误报 ERR_AUTORUN_STOPPED）。
                    update(
                        "succeeded",
                        paused_for_human=True,
                        stop_category=stop_category or "human_review",
                        stopped_reason=stopped_reason,
                        result=result,
                    )
                    return
                elif is_wave and (result.get("delivered_groups") or result.get("pending_review_groups")):
                    update(
                        "succeeded",
                        paused_for_human=bool(result.get("pending_review_groups")),
                        stop_category=stop_category or (
                            "human_review" if result.get("pending_review_groups") else "delivered"
                        ),
                        stopped_reason=stopped_reason,
                        result=result,
                    )
                    return
                elif is_chain and (result.get("delivered") or stopped_reason in _CLEAN_CHAIN_STOP_REASONS):
                    update(
                        "succeeded",
                        paused_for_human=paused_for_human,
                        stop_category=stop_category or ("delivered" if result.get("delivered") else "noop"),
                        stopped_reason=stopped_reason,
                        result=result,
                    )
                    return
                elif not (result.get("steps") if is_dict else None):
                    code = "ERR_AUTORUN_NOOP"
                elif not (result.get("delivered") if is_dict else False):
                    code = "ERR_AUTORUN_STOPPED"
                else:
                    update(
                        "succeeded",
                        paused_for_human=False,
                        stop_category=stop_category or "delivered",
                        stopped_reason=stopped_reason,
                        result=result,
                    )
                    return
                update(
                    "failed",
                    error_code=code,
                    paused_for_human=False,
                    stop_category=stop_category or ("noop" if code == "ERR_AUTORUN_NOOP" else "error"),
                    stopped_reason=stopped_reason,
                    result=result,
                )
            except Exception as exc:
                update(
                    "failed",
                    error_code=getattr(exc, "code", None) or "ERR_AUTORUN_INTERNAL",
                    paused_for_human=False,
                    stop_category="error",
                )

        try:
            threading.Thread(target=worker, daemon=True, name="l3-autorun-job").start()
        except RuntimeError:
            with self.lock:
                del self.jobs[job_id]
            raise
        return 202, ticket
