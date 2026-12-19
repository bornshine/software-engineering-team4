"""Bounded, process-local HTTP autorun jobs."""
import threading
from uuid import uuid4


class AutorunJobs:
    def __init__(self):
        self.lock = threading.Lock()
        self.jobs = {}

    def get(self, project, job_id):
        with self.lock:
            job = self.jobs.get(job_id)
            return job if job and job["project_id"] == project else None

    def submit(self, run, project, **kwargs):
        job_id = uuid4().hex
        ticket = dict(project_id=project, job_id=job_id, status="queued")
        with self.lock:
            active = [j for j in self.jobs.values() if j["status"] in ("queued", "running")]
            if any(j["project_id"] == project for j in active):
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
                if errors:
                    code = errors[0].get("error_code") or "ERR_AUTORUN_FAILED"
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
