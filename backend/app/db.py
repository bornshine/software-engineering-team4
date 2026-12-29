from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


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
"""


class Database:
    """SQLite WAL single source of truth.

    Lock discipline (Chapter 7.2 B):
    SQLite transactions ONLY execute millisecond-scale structured state reads/writes.
    File merges, disk copies, and network/LLM calls NEVER run inside DB transactions.
    """

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._write_lock = threading.Lock()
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
                conn.commit()
            finally:
                conn.close()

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
    ) -> int:
        if layer not in ("l1", "l2", "l3"):
            raise ValueError(f"Unsupported layer: {layer}")
        col_json = f"{layer}_state_json"
        col_rev = f"{layer}_revision"
        now = utc_now_iso()
        with self.write() as conn:
            row = conn.execute(
                f"SELECT {col_rev} FROM projects WHERE project_id = ?",
                (project_id,),
            ).fetchone()
            if row is None:
                raise KeyError(project_id)
            next_rev = int(row[0]) + 1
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

    def update_attention_items(self, project_id: str, attention_items: list[dict[str, Any]]) -> None:
        now = utc_now_iso()
        with self.write() as conn:
            conn.execute(
                "UPDATE projects SET attention_items_json = ?, updated_at = ? WHERE project_id = ?",
                (json.dumps(attention_items, ensure_ascii=False), now, project_id),
            )

    def delete_project(self, project_id: str) -> bool:
        with self.write() as conn:
            cur = conn.execute("DELETE FROM projects WHERE project_id = ?", (project_id,))
            return cur.rowcount > 0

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
