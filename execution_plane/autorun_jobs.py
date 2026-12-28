"""Bounded, process-local HTTP autorun jobs."""
import threading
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

    def submit(self, run, project, **kwargs):
        job_kind = str(kwargs.pop("_job_kind", "project") or "project")
        job_group_id = kwargs.pop("_job_group_id", None)
        if job_group_id is not None:
            job_group_id = str(job_group_id).strip() or None
        job_id = uuid4().hex
        ticket = dict(project_id=project, job_id=job_id, status="queued", job_kind=job_kind)
        if job_group_id:
            ticket["group_id"] = job_group_id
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
            self.jobs[job_id] = ticket

        def update(status, **fields):
            with self.lock:
                self.jobs[job_id] = dict(ticket, status=status, **fields)

        def worker():
            update("running")
            try:
                result = run(project, **kwargs)
                errors = result.get("errors")
                is_wave = isinstance(result, dict) and "wave_groups" in result
                is_chain = job_kind == "chain" or (
                    isinstance(result, dict) and "groups" in result and "stopped_reason" in result
                )
                stopped_reason = str(result.get("stopped_reason") or "").strip() if isinstance(result, dict) else ""
                if errors:
                    code = errors[0].get("error_code") or "ERR_AUTORUN_FAILED"
                elif is_wave and (result.get("delivered_groups") or result.get("pending_review_groups")):
                    update("succeeded", result=result)
                    return
                elif is_chain and (result.get("delivered") or stopped_reason in _CLEAN_CHAIN_STOP_REASONS):
                    update("succeeded", result=result)
                    return
                elif not result.get("steps"):
                    code = "ERR_AUTORUN_NOOP"
                elif not result.get("delivered"):
                    code = "ERR_AUTORUN_STOPPED"
                else:
                    update("succeeded", result=result)
                    return
                update("failed", error_code=code, result=result)
            except Exception as exc:
                update("failed", error_code=getattr(exc, "code", None) or "ERR_AUTORUN_INTERNAL")

        try:
            threading.Thread(target=worker, daemon=True, name="l3-autorun-job").start()
        except RuntimeError:
            with self.lock:
                del self.jobs[job_id]
            raise
        return 202, ticket
