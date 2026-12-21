"""Persistence for the execution-plane total merger (scheme §4.1, implementer B).

Owns three tables inside the shared ``execution.sqlite3`` (same database file as
``execution_plane/service.py``, disjoint tables):

- ``total_integration`` -- one row per (project_id, spec_version): lifecycle
  state, total-project repo path / head, expected-groups manifest, completion
  record, QA-FINAL report, final delivery, ``state_revision`` CAS counter.
- ``total_packages`` -- one row per submitted package, primary key is the
  idempotency key ``(project_id, spec_version, group_id, package_sha256)``.
  Beyond the scheme §4.1 columns it carries a ``payload`` TEXT column holding
  the full submitted package payload (group_entry / artifacts / plan_groups /
  session / bundle JSON) so a restart can re-run a merge from the key alone,
  plus ``promotion_pending`` for the human-approval hold (§8).
- ``total_events`` -- append-only total-merger event log (source="execution"),
  queryable via ``recent_events``; the optional event_sink callback in
  total_merger mirrors the same events to the service layer.

All JSON columns are parsed on read and serialised on write; callers only ever
see plain dicts. Writes are serialised with a re-entrant lock and each call
uses its own short-lived connection (WAL + busy timeout) so the store is safe
to share across threads and with the service's own connections to the file.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from se_contracts.seam_governance import (
    SeamReceiptStatus,
    make_seam_receipt_id,
    validate_seam_receipt_transition,
)
from se_contracts.integration import ERR_TOTAL_STATE_CONFLICT, IntegrationError

__all__ = ["TotalStore", "utc_now_iso"]


def utc_now_iso() -> str:
    """UTC ISO-8601 timestamp with seconds precision (``...Z`` suffix)."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


_INTEGRATION_JSON_COLUMNS = ("expected_groups", "completion", "qa_final_report", "final_delivery")
_PACKAGE_JSON_COLUMNS = ("receipt", "failure", "payload")
_SEAM_JSON_COLUMNS = ("group_revisions", "scenario_digests", "check_records", "receipt")

_INTEGRATION_COLUMNS = (
    "project_id", "spec_version", "state", "repo_path", "head_commit", "head_tree",
    "expected_groups", "completion", "qa_final_report", "final_delivery",
    "rework_generation", "state_revision", "created_at", "updated_at",
)
_PACKAGE_COLUMNS = (
    "project_id", "spec_version", "group_id", "package_sha256", "candidate_id",
    "merge_revision", "status", "integration_base", "candidate_commit", "candidate_tree",
    "receipt", "failure", "payload", "promotion_pending", "attempt",
    "submitted_at", "updated_at",
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS total_integration (
    project_id TEXT NOT NULL,
    spec_version TEXT NOT NULL,
    state TEXT NOT NULL,
    repo_path TEXT NOT NULL,
    head_commit TEXT,
    head_tree TEXT,
    expected_groups TEXT,
    completion TEXT,
    qa_final_report TEXT,
    final_delivery TEXT,
    rework_generation INTEGER NOT NULL DEFAULT 0,
    state_revision INTEGER NOT NULL DEFAULT 0,
    created_at TEXT,
    updated_at TEXT,
    PRIMARY KEY (project_id, spec_version)
);
CREATE TABLE IF NOT EXISTS total_packages (
    project_id TEXT NOT NULL,
    spec_version TEXT NOT NULL,
    group_id TEXT NOT NULL,
    package_sha256 TEXT NOT NULL,
    candidate_id TEXT,
    merge_revision INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    integration_base TEXT,
    candidate_commit TEXT,
    candidate_tree TEXT,
    receipt TEXT,
    failure TEXT,
    payload TEXT,
    promotion_pending INTEGER NOT NULL DEFAULT 0,
    attempt INTEGER NOT NULL DEFAULT 0,
    submitted_at TEXT,
    updated_at TEXT,
    PRIMARY KEY (project_id, spec_version, group_id, package_sha256)
);
CREATE TABLE IF NOT EXISTS total_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id TEXT NOT NULL,
    spec_version TEXT NOT NULL,
    event_type TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'execution',
    payload TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS total_seam_receipts (
    project_id TEXT NOT NULL,
    spec_version TEXT NOT NULL,
    checkpoint_id TEXT NOT NULL,
    head_tree_sha256 TEXT NOT NULL,
    acceptance_basis_sha256 TEXT NOT NULL,
    runner_env_digest TEXT NOT NULL,
    receipt_id TEXT NOT NULL,
    head_commit TEXT,
    seam_runner_code_digest TEXT,
    group_revisions TEXT,
    scenario_digests TEXT,
    status TEXT NOT NULL,
    verdict TEXT,
    attempt INTEGER NOT NULL DEFAULT 1,
    rework_attempt INTEGER NOT NULL DEFAULT 0,
    check_records TEXT,
    receipt TEXT,
    evidence_archive_path TEXT,
    verified_at TEXT,
    created_at TEXT,
    updated_at TEXT,
    PRIMARY KEY (project_id, spec_version, checkpoint_id, head_tree_sha256, acceptance_basis_sha256, runner_env_digest)
);
CREATE INDEX IF NOT EXISTS idx_total_packages_group
    ON total_packages (project_id, spec_version, group_id);
CREATE INDEX IF NOT EXISTS idx_total_events_project
    ON total_events (project_id, spec_version, id);
CREATE INDEX IF NOT EXISTS idx_total_seam_receipts_head
    ON total_seam_receipts (project_id, spec_version, head_tree_sha256, checkpoint_id);
"""

# Columns added after the scheme §4.1 DDL; applied to pre-existing tables too.
_MIGRATIONS = {
    "total_integration": {
        "final_delivery": "TEXT",
        "rework_generation": "INTEGER NOT NULL DEFAULT 0",
        "created_at": "TEXT",
        "updated_at": "TEXT",
    },
    "total_packages": {
        "payload": "TEXT",
        "promotion_pending": "INTEGER NOT NULL DEFAULT 0",
    },
}


def _encode(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _decode(value: Any) -> Any:
    if value is None or not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except (ValueError, TypeError):
        return value


class TotalStore:
    """SQLite-backed store for total-merger state (see module docstring)."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        with self._lock, closing(self._connect()) as conn, conn:
            conn.executescript(_SCHEMA)
            for table, columns in _MIGRATIONS.items():
                existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
                for name, decl in columns.items():
                    if name not in existing:
                        conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
            conn.commit()

    # -- connection plumbing -------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    @staticmethod
    def _row_dict(row: Optional[sqlite3.Row], json_columns: Sequence[str]) -> Optional[Dict[str, Any]]:
        if row is None:
            return None
        data = dict(row)
        for column in json_columns:
            if column in data:
                data[column] = _decode(data[column])
        if "promotion_pending" in data:
            data["promotion_pending"] = bool(data["promotion_pending"])
        return data

    # -- total_integration ---------------------------------------------------

    def get_integration(self, project_id: str, spec_version: str) -> Optional[Dict[str, Any]]:
        with self._lock, closing(self._connect()) as conn, conn:
            row = conn.execute(
                "SELECT * FROM total_integration WHERE project_id=? AND spec_version=?",
                (project_id, spec_version),
            ).fetchone()
        return self._row_dict(row, _INTEGRATION_JSON_COLUMNS)

    def ensure_integration(
        self, project_id: str, spec_version: str, repo_path: str, *, state: str = "COLLECTING"
    ) -> Dict[str, Any]:
        """Insert the integration row if absent; return the current row either way."""
        now = utc_now_iso()
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT OR IGNORE INTO total_integration"
                " (project_id, spec_version, state, repo_path, state_revision, created_at, updated_at)"
                " VALUES (?,?,?,?,0,?,?)",
                (project_id, spec_version, state, repo_path, now, now),
            )
            conn.commit()
        row = self.get_integration(project_id, spec_version)
        assert row is not None  # just inserted
        return row

    def update_integration(
        self,
        project_id: str,
        spec_version: str,
        *,
        expected_revision: Optional[int] = None,
        **fields: Any,
    ) -> Dict[str, Any]:
        """Update whitelisted columns with a state_revision CAS bump.

        When ``expected_revision`` is given the update only lands if the stored
        revision still matches; a mismatch raises ``TOTAL_STATE_CONFLICT``
        (another writer moved first -- scheme §8). Returns the fresh row.
        """
        unknown = set(fields) - set(_INTEGRATION_COLUMNS)
        if unknown:
            raise ValueError(f"total_integration unknown columns: {sorted(unknown)}")
        fields.pop("project_id", None)
        fields.pop("spec_version", None)
        fields.pop("state_revision", None)
        assignments = []
        params: List[Any] = []
        for name, value in fields.items():
            assignments.append(f"{name}=?")
            params.append(_encode(value) if name in _INTEGRATION_JSON_COLUMNS else value)
        assignments.append("state_revision=state_revision+1")
        assignments.append("updated_at=?")
        params.append(utc_now_iso())
        sql = (
            f"UPDATE total_integration SET {', '.join(assignments)}"
            " WHERE project_id=? AND spec_version=?"
        )
        params.extend([project_id, spec_version])
        if expected_revision is not None:
            sql += " AND state_revision=?"
            params.append(int(expected_revision))
        with self._lock, closing(self._connect()) as conn, conn:
            cursor = conn.execute(sql, params)
            conn.commit()
            changed = cursor.rowcount
        if changed == 0:
            current = self.get_integration(project_id, spec_version)
            raise IntegrationError(
                ERR_TOTAL_STATE_CONFLICT,
                "总合流状态已被并发修改或记录不存在，请刷新后重试。",
                {
                    "project_id": project_id,
                    "spec_version": spec_version,
                    "expected_revision": expected_revision,
                    "actual_revision": (current or {}).get("state_revision"),
                },
            )
        row = self.get_integration(project_id, spec_version)
        assert row is not None
        return row

    # -- total_packages --------------------------------------------------------

    def get_package(
        self, project_id: str, spec_version: str, group_id: str, package_sha256: str
    ) -> Optional[Dict[str, Any]]:
        with self._lock, closing(self._connect()) as conn, conn:
            row = conn.execute(
                "SELECT * FROM total_packages"
                " WHERE project_id=? AND spec_version=? AND group_id=? AND package_sha256=?",
                (project_id, spec_version, group_id, package_sha256),
            ).fetchone()
        return self._row_dict(row, _PACKAGE_JSON_COLUMNS)

    def list_packages(self, project_id: str, spec_version: str) -> List[Dict[str, Any]]:
        with self._lock, closing(self._connect()) as conn, conn:
            rows = conn.execute(
                "SELECT * FROM total_packages WHERE project_id=? AND spec_version=?"
                " ORDER BY submitted_at, rowid",
                (project_id, spec_version),
            ).fetchall()
        return [self._row_dict(row, _PACKAGE_JSON_COLUMNS) for row in rows]  # type: ignore[misc]

    def find_package(
        self,
        project_id: str,
        spec_version: str,
        group_id: str,
        *,
        statuses: Optional[Sequence[str]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Latest package row for a group, optionally restricted to statuses."""
        sql = (
            "SELECT * FROM total_packages"
            " WHERE project_id=? AND spec_version=? AND group_id=?"
        )
        params: List[Any] = [project_id, spec_version, group_id]
        if statuses:
            sql += f" AND status IN ({','.join('?' for _ in statuses)})"
            params.extend(statuses)
        sql += " ORDER BY submitted_at DESC, rowid DESC LIMIT 1"
        with self._lock, closing(self._connect()) as conn, conn:
            row = conn.execute(sql, params).fetchone()
        return self._row_dict(row, _PACKAGE_JSON_COLUMNS)

    def insert_package(self, record: Dict[str, Any]) -> Tuple[Dict[str, Any], bool]:
        """Idempotent insert on the package key; returns (row, created)."""
        now = utc_now_iso()
        values: Dict[str, Any] = {
            "candidate_id": None,
            "merge_revision": 0,
            "status": "QUEUED",
            "integration_base": None,
            "candidate_commit": None,
            "candidate_tree": None,
            "receipt": None,
            "failure": None,
            "payload": None,
            "promotion_pending": 0,
            "attempt": 0,
            "submitted_at": now,
            "updated_at": now,
        }
        for name in _PACKAGE_COLUMNS:
            if name in record and record[name] is not None:
                values[name] = record[name]
        for name in ("project_id", "spec_version", "group_id", "package_sha256"):
            values[name] = record[name]
        if isinstance(values.get("promotion_pending"), bool):
            values["promotion_pending"] = int(values["promotion_pending"])
        columns = list(_PACKAGE_COLUMNS)
        placeholders = ",".join("?" for _ in columns)
        params = [
            _encode(values[name]) if name in _PACKAGE_JSON_COLUMNS else values.get(name)
            for name in columns
        ]
        with self._lock, closing(self._connect()) as conn, conn:
            cursor = conn.execute(
                f"INSERT OR IGNORE INTO total_packages ({','.join(columns)}) VALUES ({placeholders})",
                params,
            )
            conn.commit()
            created = cursor.rowcount > 0
        row = self.get_package(
            record["project_id"], record["spec_version"],
            record["group_id"], record["package_sha256"],
        )
        assert row is not None
        return row, created

    def update_package(
        self,
        project_id: str,
        spec_version: str,
        group_id: str,
        package_sha256: str,
        **fields: Any,
    ) -> Dict[str, Any]:
        unknown = set(fields) - set(_PACKAGE_COLUMNS)
        if unknown:
            raise ValueError(f"total_packages unknown columns: {sorted(unknown)}")
        for key in ("project_id", "spec_version", "group_id", "package_sha256"):
            fields.pop(key, None)
        if isinstance(fields.get("promotion_pending"), bool):
            fields["promotion_pending"] = int(fields["promotion_pending"])
        assignments = []
        params: List[Any] = []
        for name, value in fields.items():
            assignments.append(f"{name}=?")
            params.append(_encode(value) if name in _PACKAGE_JSON_COLUMNS else value)
        assignments.append("updated_at=?")
        params.append(utc_now_iso())
        params.extend([project_id, spec_version, group_id, package_sha256])
        with self._lock, closing(self._connect()) as conn, conn:
            cursor = conn.execute(
                f"UPDATE total_packages SET {', '.join(assignments)}"
                " WHERE project_id=? AND spec_version=? AND group_id=? AND package_sha256=?",
                params,
            )
            conn.commit()
            changed = cursor.rowcount
        if changed == 0:
            raise IntegrationError(
                ERR_TOTAL_STATE_CONFLICT,
                f"总合流包记录不存在：{group_id}/{str(package_sha256)[:12]}",
                {"group_id": group_id, "package_sha256": package_sha256},
            )
        row = self.get_package(project_id, spec_version, group_id, package_sha256)
        assert row is not None
        return row

    # -- total_events ----------------------------------------------------------

    def add_event(
        self,
        project_id: str,
        spec_version: str,
        event_type: str,
        payload: Optional[Dict[str, Any]] = None,
        *,
        source: str = "execution",
    ) -> Dict[str, Any]:
        now = utc_now_iso()
        with self._lock, closing(self._connect()) as conn, conn:
            cursor = conn.execute(
                "INSERT INTO total_events (project_id, spec_version, event_type, source, payload, created_at)"
                " VALUES (?,?,?,?,?,?)",
                (project_id, spec_version, event_type, source, _encode(payload or {}), now),
            )
            conn.commit()
            event_id = cursor.lastrowid
        return {
            "id": event_id,
            "project_id": project_id,
            "spec_version": spec_version,
            "event_type": event_type,
            "source": source,
            "payload": payload or {},
            "created_at": now,
        }

    def list_events(
        self, project_id: str, spec_version: str, *, limit: int | None = 20,
        event_type: str | None = None,
    ) -> List[Dict[str, Any]]:
        """Most recent events first."""
        query = "SELECT * FROM total_events WHERE project_id=? AND spec_version=?"
        args: list[Any] = [project_id, spec_version]
        if event_type is not None:
            query += " AND event_type=?"
            args.append(event_type)
        query += " ORDER BY id DESC"
        if limit is not None:
            query += " LIMIT ?"
            args.append(max(1, int(limit)))
        with self._lock, closing(self._connect()) as conn, conn:
            rows = conn.execute(query, args).fetchall()
        events = []
        for row in rows:
            data = dict(row)
            data["payload"] = _decode(data.get("payload")) or {}
            events.append(data)
        return events

    # -- total_seam_receipts (independent ledger, v2.4 §4.1.3 & §4.4) --------

    def commit_package_merge_and_seams(
        self,
        project_id: str,
        spec_version: str,
        group_id: str,
        package_sha256: str,
        *,
        receipt: Dict[str, Any],
        new_head_commit: Optional[str],
        new_head_tree: Optional[str],
        acceptance_basis_sha256: Optional[str] = None,
        runner_env_digest: Optional[str] = None,
        ready_checkpoints: Sequence[Dict[str, Any]] = (),
        group_revisions: Optional[Dict[str, int]] = None,
    ) -> Dict[str, Any]:
        """Phase 3 single SQLite transaction after Git fast-forward (v2.4 R5-2).

        Atomically:
        1. Marks ``total_packages`` row ``MERGED`` with ``promotion_pending = 0``.
        2. Updates ``total_integration.head_commit / head_tree`` and bumps ``state_revision``.
        3. Marks ALL ``total_seam_receipts`` rows with ``head_tree_sha256 != new_head_tree``
           and status in ``(PENDING, PASS, FAILED)`` as ``SUPERSEDED``.
        4. Inserts ``PENDING`` rows (``INSERT OR IGNORE``) for every ready checkpoint on
           ``(new_head_tree, acceptance_basis_sha256, runner_env_digest)``.
        """
        now = utc_now_iso()
        superseded_count = 0
        pending_created: List[str] = []
        with self._lock, closing(self._connect()) as conn, conn:
            cursor = conn.execute(
                "UPDATE total_packages SET status=?, promotion_pending=0, receipt=?, failure=NULL, updated_at=?"
                " WHERE project_id=? AND spec_version=? AND group_id=? AND package_sha256=?",
                ("MERGED", _encode(receipt), now, project_id, spec_version, group_id, package_sha256),
            )
            if cursor.rowcount == 0:
                raise IntegrationError(
                    ERR_TOTAL_STATE_CONFLICT,
                    f"总合流包记录不存在：{group_id}/{str(package_sha256)[:12]}",
                    {"group_id": group_id, "package_sha256": package_sha256},
                )
            if new_head_commit or new_head_tree:
                conn.execute(
                    "UPDATE total_integration SET head_commit=?, head_tree=?,"
                    " state_revision=state_revision+1, updated_at=?"
                    " WHERE project_id=? AND spec_version=?",
                    (new_head_commit, new_head_tree, now, project_id, spec_version),
                )
            if new_head_tree:
                sup_cur = conn.execute(
                    "UPDATE total_seam_receipts SET status=?, updated_at=?"
                    " WHERE project_id=? AND spec_version=?"
                    " AND head_tree_sha256 != ?"
                    " AND status IN ('PENDING', 'PASS', 'FAILED')",
                    (SeamReceiptStatus.SUPERSEDED.value, now, project_id, spec_version, new_head_tree),
                )
                superseded_count = int(sup_cur.rowcount or 0)
            if new_head_tree and acceptance_basis_sha256 and runner_env_digest and ready_checkpoints:
                for cp in ready_checkpoints:
                    cp_id = str(cp.get("checkpoint_id") or "")
                    if not cp_id:
                        continue
                    rec_id = make_seam_receipt_id(
                        project_id, spec_version, cp_id, new_head_tree,
                        acceptance_basis_sha256, runner_env_digest,
                    )
                    rework_cnt = int(
                        conn.execute(
                            "SELECT COUNT(DISTINCT head_tree_sha256) FROM total_seam_receipts"
                            " WHERE project_id=? AND spec_version=? AND checkpoint_id=?"
                            " AND acceptance_basis_sha256=? AND verdict='FAIL'"
                            " AND head_tree_sha256 != ?",
                            (project_id, spec_version, cp_id, acceptance_basis_sha256, new_head_tree),
                        ).fetchone()[0]
                        or 0
                    )
                    ins_cur = conn.execute(
                        "INSERT OR IGNORE INTO total_seam_receipts ("
                        "project_id, spec_version, checkpoint_id, head_tree_sha256,"
                        " acceptance_basis_sha256, runner_env_digest, receipt_id,"
                        " head_commit, group_revisions, status, verdict,"
                        " attempt, rework_attempt, check_records, created_at, updated_at"
                        ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            project_id, spec_version, cp_id, new_head_tree,
                            acceptance_basis_sha256, runner_env_digest, rec_id,
                            new_head_commit, _encode(group_revisions or {}),
                            SeamReceiptStatus.PENDING.value, "PENDING",
                            1, rework_cnt, _encode([]), now, now,
                        ),
                    )
                    if ins_cur.rowcount > 0:
                        pending_created.append(cp_id)
            conn.commit()
        pkg_row = self.get_package(project_id, spec_version, group_id, package_sha256)
        assert pkg_row is not None
        return {
            "package": pkg_row,
            "superseded_seam_receipts": superseded_count,
            "pending_checkpoints": pending_created,
        }

    def get_seam_receipt(
        self,
        project_id: str,
        spec_version: str,
        checkpoint_id: str,
        head_tree_sha256: str,
        acceptance_basis_sha256: str,
        runner_env_digest: str,
    ) -> Optional[Dict[str, Any]]:
        with self._lock, closing(self._connect()) as conn, conn:
            row = conn.execute(
                "SELECT * FROM total_seam_receipts"
                " WHERE project_id=? AND spec_version=? AND checkpoint_id=?"
                " AND head_tree_sha256=? AND acceptance_basis_sha256=?"
                " AND runner_env_digest=?",
                (
                    project_id, spec_version, checkpoint_id,
                    head_tree_sha256, acceptance_basis_sha256, runner_env_digest,
                ),
            ).fetchone()
        return self._row_dict(row, _SEAM_JSON_COLUMNS)

    def list_seam_receipts(
        self,
        project_id: str,
        spec_version: str,
        *,
        head_tree_sha256: Optional[str] = None,
        runner_env_digest: Optional[str] = None,
        acceptance_basis_sha256: Optional[str] = None,
        checkpoint_id: Optional[str] = None,
        statuses: Optional[Sequence[str]] = None,
    ) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM total_seam_receipts WHERE project_id=? AND spec_version=?"
        params: List[Any] = [project_id, spec_version]
        if head_tree_sha256 is not None:
            sql += " AND head_tree_sha256=?"
            params.append(head_tree_sha256)
        if runner_env_digest is not None:
            sql += " AND runner_env_digest=?"
            params.append(runner_env_digest)
        if acceptance_basis_sha256 is not None:
            sql += " AND acceptance_basis_sha256=?"
            params.append(acceptance_basis_sha256)
        if checkpoint_id is not None:
            sql += " AND checkpoint_id=?"
            params.append(checkpoint_id)
        if statuses:
            sql += f" AND status IN ({','.join('?' for _ in statuses)})"
            params.extend(statuses)
        sql += " ORDER BY created_at, checkpoint_id"
        with self._lock, closing(self._connect()) as conn, conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_dict(r, _SEAM_JSON_COLUMNS) for r in rows]  # type: ignore[misc]

    def supersede_old_head_seam_receipts(
        self, project_id: str, spec_version: str, current_head_tree_sha256: str
    ) -> int:
        now = utc_now_iso()
        with self._lock, closing(self._connect()) as conn, conn:
            cur = conn.execute(
                "UPDATE total_seam_receipts SET status=?, updated_at=?"
                " WHERE project_id=? AND spec_version=? AND head_tree_sha256 != ?"
                " AND status IN ('PENDING', 'PASS', 'FAILED')",
                (
                    SeamReceiptStatus.SUPERSEDED.value,
                    now,
                    project_id,
                    spec_version,
                    current_head_tree_sha256,
                ),
            )
            conn.commit()
            return int(cur.rowcount or 0)

    def seam_rework_attempts(
        self,
        project_id: str,
        spec_version: str,
        checkpoint_id: str,
        acceptance_basis_sha256: str,
        *,
        exclude_head_tree_sha256: Optional[str] = None,
    ) -> int:
        sql = (
            "SELECT COUNT(DISTINCT head_tree_sha256) FROM total_seam_receipts"
            " WHERE project_id=? AND spec_version=? AND checkpoint_id=?"
            " AND acceptance_basis_sha256=? AND verdict='FAIL'"
        )
        params: List[Any] = [project_id, spec_version, checkpoint_id, acceptance_basis_sha256]
        if exclude_head_tree_sha256:
            sql += " AND head_tree_sha256 != ?"
            params.append(exclude_head_tree_sha256)
        with self._lock, closing(self._connect()) as conn, conn:
            row = conn.execute(sql, params).fetchone()
        return int((row[0] if row else 0) or 0)

    def ensure_seam_receipt_pending(
        self,
        project_id: str,
        spec_version: str,
        checkpoint_id: str,
        head_tree_sha256: str,
        acceptance_basis_sha256: str,
        runner_env_digest: str,
        *,
        head_commit: Optional[str] = None,
        group_revisions: Optional[Dict[str, int]] = None,
        retry_failed: bool = False,
    ) -> Tuple[Dict[str, Any], bool]:
        """Idempotently create a ``PENDING`` row, or transition ``FAILED -> PENDING`` on retry."""
        existing = self.get_seam_receipt(
            project_id, spec_version, checkpoint_id,
            head_tree_sha256, acceptance_basis_sha256, runner_env_digest,
        )
        if existing is not None:
            if retry_failed and existing["status"] == SeamReceiptStatus.FAILED.value:
                validate_seam_receipt_transition(existing["status"], SeamReceiptStatus.PENDING)
                now = utc_now_iso()
                with self._lock, closing(self._connect()) as conn, conn:
                    conn.execute(
                        "UPDATE total_seam_receipts SET status=?, verdict='PENDING',"
                        " attempt=attempt+1, updated_at=?"
                        " WHERE project_id=? AND spec_version=? AND checkpoint_id=?"
                        " AND head_tree_sha256=? AND acceptance_basis_sha256=?"
                        " AND runner_env_digest=?",
                        (
                            SeamReceiptStatus.PENDING.value, now,
                            project_id, spec_version, checkpoint_id,
                            head_tree_sha256, acceptance_basis_sha256, runner_env_digest,
                        ),
                    )
                    conn.commit()
                updated = self.get_seam_receipt(
                    project_id, spec_version, checkpoint_id,
                    head_tree_sha256, acceptance_basis_sha256, runner_env_digest,
                )
                assert updated is not None
                return updated, True
            return existing, False

        now = utc_now_iso()
        rec_id = make_seam_receipt_id(
            project_id, spec_version, checkpoint_id, head_tree_sha256,
            acceptance_basis_sha256, runner_env_digest,
        )
        rework_cnt = self.seam_rework_attempts(
            project_id, spec_version, checkpoint_id, acceptance_basis_sha256,
            exclude_head_tree_sha256=head_tree_sha256,
        )
        with self._lock, closing(self._connect()) as conn, conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO total_seam_receipts ("
                "project_id, spec_version, checkpoint_id, head_tree_sha256,"
                " acceptance_basis_sha256, runner_env_digest, receipt_id,"
                " head_commit, group_revisions, status, verdict,"
                " attempt, rework_attempt, check_records, created_at, updated_at"
                ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    project_id, spec_version, checkpoint_id, head_tree_sha256,
                    acceptance_basis_sha256, runner_env_digest, rec_id,
                    head_commit, _encode(group_revisions or {}),
                    SeamReceiptStatus.PENDING.value, "PENDING",
                    1, rework_cnt, _encode([]), now, now,
                ),
            )
            conn.commit()
            created = cur.rowcount > 0
        row = self.get_seam_receipt(
            project_id, spec_version, checkpoint_id,
            head_tree_sha256, acceptance_basis_sha256, runner_env_digest,
        )
        assert row is not None
        return row, created

    def record_seam_receipt_result(
        self,
        project_id: str,
        spec_version: str,
        checkpoint_id: str,
        head_tree_sha256: str,
        acceptance_basis_sha256: str,
        runner_env_digest: str,
        *,
        status: SeamReceiptStatus | str,
        verdict: str,
        seam_runner_code_digest: str,
        check_records: List[Dict[str, Any]],
        receipt: Dict[str, Any],
        evidence_archive_path: Optional[str] = None,
        verified_at: Optional[str] = None,
        group_revisions: Optional[Dict[str, int]] = None,
        scenario_digests: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """Persist ``PASS`` or ``FAILED`` result, enforcing the frozen state machine."""
        existing = self.get_seam_receipt(
            project_id, spec_version, checkpoint_id,
            head_tree_sha256, acceptance_basis_sha256, runner_env_digest,
        )
        if existing is None:
            raise IntegrationError(
                ERR_TOTAL_STATE_CONFLICT,
                f"接缝回执记录不存在：{checkpoint_id}",
                {"checkpoint_id": checkpoint_id, "head_tree_sha256": head_tree_sha256},
            )
        target_status = validate_seam_receipt_transition(existing["status"], status)
        now = utc_now_iso()
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                "UPDATE total_seam_receipts SET status=?, verdict=?,"
                " seam_runner_code_digest=?, check_records=?, receipt=?,"
                " evidence_archive_path=?, verified_at=?, group_revisions=?,"
                " scenario_digests=?, updated_at=?"
                " WHERE project_id=? AND spec_version=? AND checkpoint_id=?"
                " AND head_tree_sha256=? AND acceptance_basis_sha256=?"
                " AND runner_env_digest=?",
                (
                    target_status.value,
                    verdict,
                    seam_runner_code_digest,
                    _encode(check_records),
                    _encode(receipt),
                    evidence_archive_path,
                    verified_at or now,
                    _encode(group_revisions if group_revisions is not None else (existing.get("group_revisions") or {})),
                    _encode(scenario_digests if scenario_digests is not None else (existing.get("scenario_digests") or {})),
                    now,
                    project_id, spec_version, checkpoint_id,
                    head_tree_sha256, acceptance_basis_sha256, runner_env_digest,
                ),
            )
            conn.commit()
        updated = self.get_seam_receipt(
            project_id, spec_version, checkpoint_id,
            head_tree_sha256, acceptance_basis_sha256, runner_env_digest,
        )
        assert updated is not None
        return updated
