"""Controlled migration: bind legacy merged receipts to the current artifact version.

Usage (from the repository root, backend venv):

    backend\\.venv\\Scripts\\python.exe backend\\scripts\\backfill_legacy_evidence_binding.py --project proj_xxx
    backend\\.venv\\Scripts\\python.exe backend\\scripts\\backfill_legacy_evidence_binding.py --project proj_xxx --apply

* Default mode is a strict dry-run: the database is opened read-only and no
  project state, workspace file, history snapshot or transaction is touched.
* ``--apply`` performs the controlled binding inside the normal project locks
  and one atomic ``save_l2_l3_transaction``.

Data directory selection follows the backend Settings exactly:
``WORKBENCH_DATA_DIR`` environment variable, defaulting to ``<repo root>/.data``.
It is never hard-coded by this script.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import sqlite3
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

# Make ``app`` importable when invoked as a plain script from any cwd.
_BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from app.config import Settings  # noqa: E402
from app.db import Database  # noqa: E402
from app.events import EventBus  # noqa: E402
from app.services.l3_engine import L3Engine  # noqa: E402
from app.services.locks import LockManager  # noqa: E402
from app.services.projects import ProjectService  # noqa: E402


class _ReadOnlyDB:
    """Minimal read-only database adapter for dry-run (never opens a write connection)."""

    def __init__(self, db_path: Path) -> None:
        self._uri = f"file:{db_path.as_posix()}?mode=ro"

    def get_project_row(self, project_id: str) -> dict[str, Any] | None:
        conn = sqlite3.connect(self._uri, uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT * FROM projects WHERE project_id = ?", (project_id,)
            ).fetchone()
            return dict(row) if row is not None else None
        finally:
            conn.close()


class _NoopEventBus:
    def emit_event(self, *args: Any, **kwargs: Any) -> None:  # pragma: no cover - dry-run only
        return None


def _build_engine(settings: Settings, *, dry_run: bool) -> tuple[L3Engine, Database | None]:
    if dry_run:
        db: Any = _ReadOnlyDB(settings.db_path)
        events: Any = _NoopEventBus()
        locks = LockManager()
    else:
        real_db = Database(settings.db_path, lock_dir=settings.data_dir / "locks")
        db = real_db
        events = EventBus(real_db)
        locks = LockManager(db=real_db, lock_dir=settings.data_dir / "locks")
    projects = ProjectService(settings, db, events, locks)
    engine = L3Engine(settings, db, events, locks, projects, None, None, None, None)
    return engine, (db if not dry_run else None)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Bind legacy merged L3 receipts (missing receipt_id/transaction_id/artifact_version) "
            "to the current committed artifact version with controlled evidence verification."
        )
    )
    parser.add_argument("--project", required=True, help="Target project id, e.g. proj_xxxx.")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Actually persist the binding. Without this flag the command is a read-only dry-run.",
    )
    parser.add_argument(
        "--data-dir",
        default="",
        help="Optional override for the data directory (otherwise WORKBENCH_DATA_DIR / <repo>/.data).",
    )
    args = parser.parse_args(argv)

    settings = Settings.from_env()
    if args.data_dir:
        data_dir = Path(args.data_dir).expanduser().resolve()
        settings = replace(
            settings,
            data_dir=data_dir,
            db_path=data_dir / "app.db",
            specs_dir=data_dir / "specs",
            sandboxes_dir=data_dir / "sandboxes",
            workspaces_dir=data_dir / "workspaces",
            history_dir=data_dir / "history",
        )
    if not settings.db_path.is_file():
        print(
            json.dumps(
                {"ok": False, "error": f"数据库文件不存在：{settings.db_path}"},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 1

    engine, db = _build_engine(settings, dry_run=not args.apply)
    try:
        report = engine.backfill_legacy_evidence_binding(args.project, dry_run=not args.apply)
    except Exception as exc:  # noqa: BLE001 - CLI must report any failure as JSON
        code = getattr(exc, "code", "")
        message = getattr(exc, "message", "") or getattr(exc, "meaning", "") or str(exc)
        print(
            json.dumps(
                {
                    "ok": False,
                    "dry_run": not args.apply,
                    "project_id": args.project,
                    "error": f"[{code}] {message}" if code else message,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 1
    finally:
        if db is not None:
            close = getattr(db, "close", None)
            if callable(close):
                close()

    rejected = int(report.get("summary", {}).get("groups_rejected", 0))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 2 if rejected else 0


if __name__ == "__main__":
    raise SystemExit(main())
