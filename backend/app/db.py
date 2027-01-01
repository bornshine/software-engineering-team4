from __future__ import annotations

import json
import os
import socket
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from app.errors import WorkbenchError


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class OptimisticLockError(Exception):
    """Raised when a state write is based on a stale revision (CON-02/REV-04)."""

    def __init__(self, layer: str, expected: int, actual: int) -> None:
        super().__init__(f"{layer} revision conflict: expected {expected}, actual {actual}")
        self.layer = layer
        self.expected = expected
        self.actual = actual


class CrossProcessFileLock:
    """OS-level advisory exclusive lock (released automatically on process death).

    Used both for the per-project job slot and for the per-project single-writer
    lease (CON-01/CON-06).  A second Database/LockManager instance — even inside
    the same test process — cannot acquire a lock that is already held.
    """

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._fh: Any = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+b")
        try:
            if os.name == "nt":
                import msvcrt

                if fh.tell() == 0:
                    fh.seek(0, os.SEEK_END)
                    if fh.tell() == 0:
                        fh.write(b"\0")
                        fh.flush()
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False
        self._fh = fh
        return True

    def release(self) -> None:
        fh = self._fh
        self._fh = None
        if fh is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                fh.close()
            except OSError:
                pass


SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;

CREATE TABLE IF NOT EXISTS projects (
    project_id TEXT PRIMARY KEY,
    project_name TEXT NOT NULL,
    idea_text TEXT NOT NULL,
    execution_mode TEXT NOT NULL DEFAULT 'real',
    time_budget_minutes REAL NOT NULL DEFAULT 30.0,
    current_layer TEXT NOT NULL DEFAULT 'l1',
    status TEXT NOT NULL DEFAULT 'active',
    l1_revision INTEGER NOT NULL DEFAULT 1,
    l2_revision INTEGER NOT NULL DEFAULT 0,
    l3_revision INTEGER NOT NULL DEFAULT 0,
    l1_state_json TEXT NOT NULL,
    l2_state_json TEXT NOT NULL,
    l3_state_json TEXT NOT NULL,
    attention_items_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id TEXT NOT NULL,
    layer TEXT NOT NULL,
    kind TEXT NOT NULL,
    actor TEXT NOT NULL,
    title TEXT NOT NULL,
    message TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_events_project_id ON events(project_id, event_id DESC);

CREATE TABLE IF NOT EXISTS model_stats (
    model_id TEXT NOT NULL,
    slot TEXT NOT NULL,
    total_calls INTEGER NOT NULL DEFAULT 0,
    first_pass_successes INTEGER NOT NULL DEFAULT 0,
    total_latency_sec REAL NOT NULL DEFAULT 0.0,
    avg_latency_sec REAL NOT NULL DEFAULT 0.0,
    first_pass_rate REAL NOT NULL DEFAULT 1.0,
    last_error TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (model_id, slot)
);

CREATE TABLE IF NOT EXISTS human_decisions (
    decision_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    gate TEXT NOT NULL,
    action TEXT NOT NULL,
    target_kind TEXT NOT NULL,
    target_id TEXT NOT NULL,
    object_version TEXT NOT NULL DEFAULT '',
    object_fingerprint TEXT NOT NULL DEFAULT '',
    spec_version TEXT NOT NULL DEFAULT '',
    report_verified_at TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    actor TEXT NOT NULL DEFAULT '',
    client_request_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    invalidated INTEGER NOT NULL DEFAULT 0,
    invalidated_reason TEXT NOT NULL DEFAULT '',
    invalidated_at TEXT NOT NULL DEFAULT '',
    FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_human_decisions_project ON human_decisions(project_id, created_at);

CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    layer TEXT NOT NULL,
    operation TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT '',
    target TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'running',
    current_step TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    finished_at TEXT NOT NULL DEFAULT '',
    result_summary TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    owner_pid INTEGER NOT NULL DEFAULT 0,
    owner_host TEXT NOT NULL DEFAULT '',
    client_request_id TEXT NOT NULL DEFAULT '',
    FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_jobs_project ON jobs(project_id, started_at);

-- CON-01/CON-06: single effective writer per project across instances/processes.
CREATE TABLE IF NOT EXISTS project_leases (
    project_id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    owner_pid INTEGER NOT NULL DEFAULT 0,
    owner_host TEXT NOT NULL DEFAULT '',
    acquired_at TEXT NOT NULL,
    heartbeat_at TEXT NOT NULL
);

-- CON-03: idempotent API mutations keyed by (project_id, client_request_id).
CREATE TABLE IF NOT EXISTS idempotent_requests (
    project_id TEXT NOT NULL,
    client_request_id TEXT NOT NULL,
    scope TEXT NOT NULL DEFAULT '',
    request_hash TEXT NOT NULL DEFAULT '',
    response_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, client_request_id)
);
"""


class Database:
    """SQLite WAL single source of truth.

    Lock discipline (Chapter 7.2 B):
    SQLite transactions ONLY execute millisecond-scale structured state reads/writes.
    File merges, disk copies, and network/LLM calls NEVER run inside DB transactions.
    """

    def __init__(self, db_path: Path, lock_dir: Path | None = None, instance_id: str | None = None) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.lock_dir = Path(lock_dir) if lock_dir is not None else (self.db_path.parent / "locks")
        self.instance_id = instance_id or f"db_{os.getpid()}_{uuid.uuid4().hex[:12]}"
        self.owner_pid = os.getpid()
        self.owner_host = socket.gethostname()
        self._write_lock = threading.Lock()
        self._writer_guard = threading.RLock()
        self._writers: dict[str, CrossProcessFileLock] = {}
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        return conn

    def _init_schema(self) -> None:
        with self._write_lock:
            conn = self._connect()
            try:
                conn.executescript(SCHEMA_SQL)
                # Forward migration for databases created before jobs carried a
                # client request id (CON-02/CON-03).
                job_cols = {row[1] for row in conn.execute("PRAGMA table_info(jobs)").fetchall()}
                if "client_request_id" not in job_cols:
                    conn.execute("ALTER TABLE jobs ADD COLUMN client_request_id TEXT NOT NULL DEFAULT ''")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_request ON jobs(project_id, client_request_id)")
                try:
                    conn.execute(
                        "CREATE UNIQUE INDEX IF NOT EXISTS idx_human_decisions_request "
                        "ON human_decisions(project_id, client_request_id) WHERE client_request_id != ''"
                    )
                except sqlite3.IntegrityError:
                    # Legacy data may already contain duplicates; runtime lookup
                    # in ProjectService.record_decision still enforces idempotency.
                    pass
                conn.commit()
            finally:
                conn.close()

    # ------------------------------------------------------------------
    # Single-writer lease per project (CON-01/CON-06)
    # ------------------------------------------------------------------

    def _workspace_locked_error(self, project_id: str) -> WorkbenchError:
        lease: dict[str, Any] = {}
        try:
            with self.read() as conn:
                row = conn.execute(
                    "SELECT * FROM project_leases WHERE project_id = ?",
                    (project_id,),
                ).fetchone()
            if row is not None:
                lease = dict(row)
        except Exception:
            lease = {}
        owner_pid = int(lease.get("owner_pid") or 0)
        owner_host = str(lease.get("owner_host") or "")
        owner_label = f"PID {owner_pid}" if owner_pid else "未知进程"
        if owner_host:
            owner_label = f"{owner_label} @ {owner_host}"
        return WorkbenchError(
            "WORKSPACE_LOCKED",
            meaning=(
                f"项目 {project_id} 正被另一个运行中的工作台实例（{owner_label}）写入或执行任务；"
                "同一项目同一时间只允许一个有效写入者，本次写入已拒绝。"
            ),
            details={
                "project_id": project_id,
                "owner_id": lease.get("owner_id", ""),
                "owner_pid": owner_pid,
                "owner_host": owner_host,
                "heartbeat_at": lease.get("heartbeat_at", ""),
                "possible_other_process": True,
            },
        )

    def ensure_writer(self, project_id: str) -> None:
        """Acquire (or refresh) the exclusive writer lease for a project.

        The lease is backed by an OS-level file lock so it can never be granted
        to two live instances/processes at once, and a crashed owner's lock is
        released by the OS automatically.  Every mutating database method calls
        this first, so a second instance cannot write merely because it holds
        no local lock.
        """
        with self._writer_guard:
            if project_id not in self._writers:
                candidate = CrossProcessFileLock(self.lock_dir / f"{project_id}.writer.lock")
                if not candidate.acquire():
                    raise self._workspace_locked_error(project_id)
                self._writers[project_id] = candidate
        now = utc_now_iso()
        with self.write() as conn:
            conn.execute(
                """
                INSERT INTO project_leases (project_id, owner_id, owner_pid, owner_host, acquired_at, heartbeat_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(project_id) DO UPDATE SET
                    owner_id = excluded.owner_id,
                    owner_pid = excluded.owner_pid,
                    owner_host = excluded.owner_host,
                    heartbeat_at = excluded.heartbeat_at
                """,
                (project_id, self.instance_id, self.owner_pid, self.owner_host, now, now),
            )

    def owns_writer(self, project_id: str) -> bool:
        with self._writer_guard:
            return project_id in self._writers

    def release_writers(self) -> None:
        """Drop every writer lease held by this instance (clean shutdown)."""
        with self._writer_guard:
            items = list(self._writers.items())
            self._writers.clear()
        for project_id, lock in items:
            try:
                with self.write() as conn:
                    conn.execute(
                        "DELETE FROM project_leases WHERE project_id = ? AND owner_id = ?",
                        (project_id, self.instance_id),
                    )
            except Exception:
                pass
            lock.release()

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        with self._write_lock:
            conn = self._connect()
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def list_projects(self) -> list[dict[str, Any]]:
        with self.read() as conn:
            rows = conn.execute(
                "SELECT * FROM projects ORDER BY updated_at DESC"
            ).fetchall()
        return [dict(r) for r in rows]

    def get_project_row(self, project_id: str) -> dict[str, Any] | None:
        with self.read() as conn:
            row = conn.execute(
                "SELECT * FROM projects WHERE project_id = ?",
                (project_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    def create_project_row(
        self,
        *,
        project_id: str,
        project_name: str,
        idea_text: str,
        execution_mode: str,
        time_budget_minutes: float,
        l1_state: dict[str, Any],
        l2_state: dict[str, Any],
        l3_state: dict[str, Any],
    ) -> dict[str, Any]:
        now = utc_now_iso()
        self.ensure_writer(project_id)
        with self.write() as conn:
            conn.execute(
                """
                INSERT INTO projects (
                    project_id, project_name, idea_text, execution_mode,
                    time_budget_minutes, current_layer, status,
                    l1_revision, l2_revision, l3_revision,
                    l1_state_json, l2_state_json, l3_state_json,
                    attention_items_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'l1', 'active', 1, 0, 0, ?, ?, ?, '[]', ?, ?)
                """,
                (
                    project_id,
                    project_name,
                    idea_text,
                    execution_mode,
                    time_budget_minutes,
                    json.dumps(l1_state, ensure_ascii=False),
                    json.dumps(l2_state, ensure_ascii=False),
                    json.dumps(l3_state, ensure_ascii=False),
                    now,
                    now,
                ),
            )
        row = self.get_project_row(project_id)
        assert row is not None
        return row

    def update_layer_state(
        self,
        project_id: str,
        *,
        layer: str,
        state: dict[str, Any],
        current_layer: str | None = None,
        status: str | None = None,
        attention_items: list[dict[str, Any]] | None = None,
        project_name: str | None = None,
        time_budget_minutes: float | None = None,
        expected_revision: int | None = None,
    ) -> int:
        if layer not in ("l1", "l2", "l3"):
            raise ValueError(f"Unsupported layer: {layer}")
        col_json = f"{layer}_state_json"
        col_rev = f"{layer}_revision"
        now = utc_now_iso()
        self.ensure_writer(project_id)
        with self.write() as conn:
            row = conn.execute(
                f"SELECT {col_rev} FROM projects WHERE project_id = ?",
                (project_id,),
            ).fetchone()
            if row is None:
                raise KeyError(project_id)
            current_rev = int(row[0])
            if expected_revision is not None and current_rev != int(expected_revision):
                raise OptimisticLockError(layer, int(expected_revision), current_rev)
            next_rev = current_rev + 1
            sets = [f"{col_json} = ?", f"{col_rev} = ?", "updated_at = ?"]
            params: list[Any] = [json.dumps(state, ensure_ascii=False), next_rev, now]
            if current_layer is not None:
                sets.append("current_layer = ?")
                params.append(current_layer)
            if status is not None:
                sets.append("status = ?")
                params.append(status)
            if attention_items is not None:
                sets.append("attention_items_json = ?")
                params.append(json.dumps(attention_items, ensure_ascii=False))
            if project_name is not None:
                sets.append("project_name = ?")
                params.append(project_name)
            if time_budget_minutes is not None:
                sets.append("time_budget_minutes = ?")
                params.append(time_budget_minutes)
            params.append(project_id)
            conn.execute(
                f"UPDATE projects SET {', '.join(sets)} WHERE project_id = ?",
                params,
            )
            return next_rev

    def update_production_states(
        self,
        project_id: str,
        *,
        l2_state: dict[str, Any],
        l3_state: dict[str, Any],
        current_layer: str = "l2",
        expected_l2_revision: int | None = None,
        expected_l3_revision: int | None = None,
        decision: dict[str, Any] | None = None,
        decision_invalidations: dict[str, str] | None = None,
    ) -> tuple[int, int]:
        self.ensure_writer(project_id)
        with self.write() as conn:
            if expected_l2_revision is not None or expected_l3_revision is not None:
                cur_row = conn.execute(
                    "SELECT l2_revision, l3_revision FROM projects WHERE project_id = ?",
                    (project_id,),
                ).fetchone()
                if cur_row is None:
                    raise KeyError(project_id)
                if expected_l2_revision is not None and int(cur_row["l2_revision"]) != int(expected_l2_revision):
                    raise OptimisticLockError("l2", int(expected_l2_revision), int(cur_row["l2_revision"]))
                if expected_l3_revision is not None and int(cur_row["l3_revision"]) != int(expected_l3_revision):
                    raise OptimisticLockError("l3", int(expected_l3_revision), int(cur_row["l3_revision"]))
            row = conn.execute(
                """
                UPDATE projects
                SET l2_state_json = ?, l2_revision = l2_revision + 1,
                    l3_state_json = ?, l3_revision = l3_revision + 1,
                    current_layer = ?, updated_at = ?
                WHERE project_id = ?
                RETURNING l2_revision, l3_revision
                """,
                (
                    json.dumps(l2_state, ensure_ascii=False),
                    json.dumps(l3_state, ensure_ascii=False),
                    current_layer,
                    utc_now_iso(),
                    project_id,
                ),
            ).fetchone()
            if row is None:
                raise KeyError(project_id)
            if decision_invalidations:
                now = utc_now_iso()
                conn.executemany(
                    "UPDATE human_decisions SET invalidated = 1, invalidated_reason = ?, invalidated_at = ? "
                    "WHERE project_id = ? AND decision_id = ? AND invalidated = 0",
                    [(reason, now, project_id, key) for key, reason in decision_invalidations.items()],
                )
            if decision is not None:
                self._insert_human_decision(conn, decision)
            return int(row["l2_revision"]), int(row["l3_revision"])

    # ------------------------------------------------------------------
    # Human decisions (HUM-01)
    # ------------------------------------------------------------------

    def append_human_decision(self, decision: dict[str, Any]) -> None:
        self.ensure_writer(decision["project_id"])
        with self.write() as conn:
            self._insert_human_decision(conn, decision)

    @staticmethod
    def _insert_human_decision(conn: sqlite3.Connection, decision: dict[str, Any]) -> None:
        conn.execute(
            """
            INSERT INTO human_decisions (
                decision_id, project_id, gate, action, target_kind, target_id,
                object_version, object_fingerprint, spec_version, report_verified_at,
                note, actor, client_request_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                decision["decision_id"],
                decision["project_id"],
                decision["gate"],
                decision["action"],
                decision["target_kind"],
                decision["target_id"],
                decision.get("object_version", ""),
                decision.get("object_fingerprint", ""),
                decision.get("spec_version", ""),
                decision.get("report_verified_at", ""),
                decision.get("note", ""),
                decision.get("actor", ""),
                decision.get("client_request_id", ""),
                decision.get("created_at") or utc_now_iso(),
            ),
        )

    def list_human_decisions(self, project_id: str) -> list[dict[str, Any]]:
        with self.read() as conn:
            rows = conn.execute(
                "SELECT * FROM human_decisions WHERE project_id = ? ORDER BY created_at ASC, rowid ASC",
                (project_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def find_human_decision_by_request(self, project_id: str, client_request_id: str) -> dict[str, Any] | None:
        if not client_request_id:
            return None
        with self.read() as conn:
            row = conn.execute(
                "SELECT * FROM human_decisions WHERE project_id = ? AND client_request_id = ? ORDER BY created_at ASC LIMIT 1",
                (project_id, client_request_id),
            ).fetchone()
        return dict(row) if row is not None else None

    def invalidate_human_decisions(
        self,
        project_id: str,
        *,
        gates: list[str] | None = None,
        target_kinds: list[str] | None = None,
        target_ids: list[str] | None = None,
        reason: str,
    ) -> list[str]:
        """ST-02/HUM-03: mark human decisions as stale after upstream changes.

        Returns the ids of decisions newly invalidated.
        """
        now = utc_now_iso()
        self.ensure_writer(project_id)
        with self.write() as conn:
            rows = conn.execute(
                "SELECT decision_id FROM human_decisions WHERE project_id = ? AND invalidated = 0",
                (project_id,),
            ).fetchall()
            invalidated: list[str] = []
            for r in rows:
                did = r["decision_id"]
                full = conn.execute("SELECT * FROM human_decisions WHERE decision_id = ?", (did,)).fetchone()
                if full is None:
                    continue
                if gates is not None and full["gate"] not in gates:
                    continue
                if target_kinds is not None and full["target_kind"] not in target_kinds:
                    continue
                if target_ids is not None and full["target_id"] not in target_ids:
                    continue
                conn.execute(
                    "UPDATE human_decisions SET invalidated = 1, invalidated_reason = ?, invalidated_at = ? WHERE decision_id = ?",
                    (reason, now, did),
                )
                invalidated.append(did)
        return invalidated

    # ------------------------------------------------------------------
    # Persistent job records (CON-05) — single-writer across processes
    # ------------------------------------------------------------------

    def create_job(self, job: dict[str, Any]) -> None:
        now = utc_now_iso()
        self.ensure_writer(job["project_id"])
        with self.write() as conn:
            conn.execute(
                """
                INSERT INTO jobs (
                    job_id, project_id, layer, operation, actor, target, status,
                    current_step, started_at, updated_at, finished_at, result_summary, error,
                    owner_pid, owner_host, client_request_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job["job_id"],
                    job["project_id"],
                    job["layer"],
                    job["operation"],
                    job.get("actor", ""),
                    job.get("target", ""),
                    job.get("status", "running"),
                    job.get("current_step", ""),
                    job.get("started_at") or now,
                    job.get("updated_at") or now,
                    job.get("finished_at", ""),
                    job.get("result_summary", ""),
                    job.get("error", ""),
                    int(job.get("owner_pid", 0)),
                    job.get("owner_host", ""),
                    job.get("client_request_id", ""),
                ),
            )

    def update_job(
        self,
        job_id: str,
        *,
        project_id: str | None = None,
        status: str | None = None,
        current_step: str | None = None,
        operation: str | None = None,
        actor: str | None = None,
        target: str | None = None,
        client_request_id: str | None = None,
        finished_at: str | None = None,
        result_summary: str | None = None,
        error: str | None = None,
    ) -> None:
        if project_id is None:
            with self.read() as conn:
                row = conn.execute("SELECT project_id FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row is None:
                return
            project_id = row["project_id"]
        self.ensure_writer(project_id)
        sets = ["updated_at = ?"]
        params: list[Any] = [utc_now_iso()]
        for col, val in (
            ("status", status),
            ("current_step", current_step),
            ("operation", operation),
            ("actor", actor),
            ("target", target),
            ("client_request_id", client_request_id),
            ("finished_at", finished_at),
            ("result_summary", result_summary),
            ("error", error),
        ):
            if val is not None:
                sets.append(f"{col} = ?")
                params.append(val)
        params.append(job_id)
        with self.write() as conn:
            conn.execute(f"UPDATE jobs SET {', '.join(sets)} WHERE job_id = ?", params)

    def list_jobs(self, project_id: str) -> list[dict[str, Any]]:
        with self.read() as conn:
            rows = conn.execute(
                "SELECT * FROM jobs WHERE project_id = ? ORDER BY started_at ASC, rowid ASC",
                (project_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self.read() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        return dict(row) if row is not None else None

    def find_job_by_request(self, project_id: str, client_request_id: str) -> dict[str, Any] | None:
        if not client_request_id:
            return None
        with self.read() as conn:
            row = conn.execute(
                "SELECT * FROM jobs WHERE project_id = ? AND client_request_id = ? "
                "ORDER BY started_at ASC, rowid ASC LIMIT 1",
                (project_id, client_request_id),
            ).fetchone()
        return dict(row) if row is not None else None

    def mark_interrupted_jobs(self, project_id: str, keep_job_id: str | None = None) -> list[dict[str, Any]]:
        """CON-04/CON-05: mark orphaned running jobs as interrupted after a crash.

        Called only by the holder of the project's cross-process job lock, so
        any job still marked ``running`` for this project belongs to a dead
        process (or an earlier crashed task in this process).
        """
        now = utc_now_iso()
        self.ensure_writer(project_id)
        with self.write() as conn:
            rows = conn.execute(
                "SELECT * FROM jobs WHERE project_id = ? AND status = 'running'",
                (project_id,),
            ).fetchall()
            stale = [dict(r) for r in rows if not keep_job_id or r["job_id"] != keep_job_id]
            for job in stale:
                conn.execute(
                    "UPDATE jobs SET status = 'interrupted', finished_at = ?, updated_at = ?, "
                    "error = CASE WHEN error = '' THEN '进程中断，任务未完成' ELSE error END WHERE job_id = ?",
                    (now, now, job["job_id"]),
                )
        return stale

    def update_attention_items(self, project_id: str, attention_items: list[dict[str, Any]]) -> None:
        now = utc_now_iso()
        self.ensure_writer(project_id)
        with self.write() as conn:
            conn.execute(
                "UPDATE projects SET attention_items_json = ?, updated_at = ? WHERE project_id = ?",
                (json.dumps(attention_items, ensure_ascii=False), now, project_id),
            )

    def delete_project(self, project_id: str) -> bool:
        self.ensure_writer(project_id)
        with self.write() as conn:
            cur = conn.execute("DELETE FROM projects WHERE project_id = ?", (project_id,))
            deleted = cur.rowcount > 0
            conn.execute("DELETE FROM project_leases WHERE project_id = ?", (project_id,))
            conn.execute("DELETE FROM idempotent_requests WHERE project_id = ?", (project_id,))
        if deleted:
            with self._writer_guard:
                lock = self._writers.pop(project_id, None)
            if lock is not None:
                lock.release()
        return deleted

    def append_event(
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
        now = utc_now_iso()
        self.ensure_writer(project_id)
        payload_data = payload or {}
        with self.write() as conn:
            cur = conn.execute(
                """
                INSERT INTO events (project_id, layer, kind, actor, title, message, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    project_id,
                    layer,
                    kind,
                    actor,
                    title,
                    message,
                    json.dumps(payload_data, ensure_ascii=False),
                    now,
                ),
            )
            event_id = int(cur.lastrowid)
        return {
            "event_id": event_id,
            "project_id": project_id,
            "layer": layer,
            "kind": kind,
            "actor": actor,
            "title": title,
            "message": message,
            "payload": payload_data,
            "created_at": now,
        }

    # ------------------------------------------------------------------
    # Idempotent API request ledger (CON-03)
    # ------------------------------------------------------------------

    def get_idempotent_response(self, project_id: str, client_request_id: str) -> dict[str, Any] | None:
        if not client_request_id:
            return None
        with self.read() as conn:
            row = conn.execute(
                "SELECT * FROM idempotent_requests WHERE project_id = ? AND client_request_id = ?",
                (project_id, client_request_id),
            ).fetchone()
        return dict(row) if row is not None else None

    def save_idempotent_response(
        self,
        project_id: str,
        client_request_id: str,
        *,
        scope: str,
        request_hash: str,
        response: dict[str, Any],
    ) -> None:
        if not client_request_id:
            return
        self.ensure_writer(project_id)
        with self.write() as conn:
            conn.execute(
                """
                INSERT INTO idempotent_requests (
                    project_id, client_request_id, scope, request_hash, response_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(project_id, client_request_id) DO NOTHING
                """,
                (
                    project_id,
                    client_request_id,
                    scope,
                    request_hash,
                    json.dumps(response, ensure_ascii=False),
                    utc_now_iso(),
                ),
            )

    def list_events(self, project_id: str, limit: int = 100) -> list[dict[str, Any]]:
        with self.read() as conn:
            rows = conn.execute(
                "SELECT * FROM events WHERE project_id = ? ORDER BY event_id DESC LIMIT ?",
                (project_id, limit),
            ).fetchall()
        result: list[dict[str, Any]] = []
        for row in reversed(rows):
            result.append(
                {
                    "event_id": int(row["event_id"]),
                    "project_id": row["project_id"],
                    "layer": row["layer"],
                    "kind": row["kind"],
                    "actor": row["actor"],
                    "title": row["title"],
                    "message": row["message"],
                    "payload": json.loads(row["payload_json"]),
                    "created_at": row["created_at"],
                }
            )
        return result

    def record_model_stat(
        self,
        *,
        model_id: str,
        slot: str,
        latency_sec: float,
        first_pass: bool,
        last_error: str = "",
    ) -> dict[str, Any]:
        now = utc_now_iso()
        with self.write() as conn:
            row = conn.execute(
                "SELECT * FROM model_stats WHERE model_id = ? AND slot = ?",
                (model_id, slot),
            ).fetchone()
            if row is None:
                total_calls = 1
                first_pass_successes = 1 if first_pass else 0
                total_latency = max(0.05, latency_sec)
            else:
                total_calls = int(row["total_calls"]) + 1
                first_pass_successes = int(row["first_pass_successes"]) + (1 if first_pass else 0)
                total_latency = float(row["total_latency_sec"]) + max(0.05, latency_sec)
            avg_latency = round(total_latency / total_calls, 3)
            first_pass_rate = round(first_pass_successes / total_calls, 4)
            conn.execute(
                """
                INSERT INTO model_stats (
                    model_id, slot, total_calls, first_pass_successes,
                    total_latency_sec, avg_latency_sec, first_pass_rate,
                    last_error, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(model_id, slot) DO UPDATE SET
                    total_calls = excluded.total_calls,
                    first_pass_successes = excluded.first_pass_successes,
                    total_latency_sec = excluded.total_latency_sec,
                    avg_latency_sec = excluded.avg_latency_sec,
                    first_pass_rate = excluded.first_pass_rate,
                    last_error = excluded.last_error,
                    updated_at = excluded.updated_at
                """,
                (
                    model_id,
                    slot,
                    total_calls,
                    first_pass_successes,
                    total_latency,
                    avg_latency,
                    first_pass_rate,
                    last_error,
                    now,
                ),
            )
        return {
            "model_id": model_id,
            "slot": slot,
            "total_calls": total_calls,
            "first_pass_successes": first_pass_successes,
            "avg_latency_sec": avg_latency,
            "first_pass_rate": first_pass_rate,
            "last_error": last_error,
            "updated_at": now,
        }

    def list_model_stats(self) -> list[dict[str, Any]]:
        with self.read() as conn:
            rows = conn.execute(
                "SELECT * FROM model_stats ORDER BY slot ASC, model_id ASC"
            ).fetchall()
        return [
            {
                "model_id": r["model_id"],
                "slot": r["slot"],
                "total_calls": int(r["total_calls"]),
                "first_pass_successes": int(r["first_pass_successes"]),
                "avg_latency_sec": float(r["avg_latency_sec"]),
                "first_pass_rate": float(r["first_pass_rate"]),
                "last_error": r["last_error"],
                "updated_at": r["updated_at"],
            }
            for r in rows
        ]
