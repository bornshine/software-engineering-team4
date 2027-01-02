from __future__ import annotations

import json
import os
import shutil
import sqlite3
import stat
import tempfile
import threading
import time
import unittest
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from deliberation.engine import DeliberationEngine
from deliberation.runtime_config import load_runtime_config
from deliberation.schemas import Step0FormInput
from deliberation.server import DeliberationHTTPServer
from execution_plane.ai import Roster
from execution_plane.server import ExecutionHTTPServer, StandaloneExecutionRuntime
from orchestrator.engine import OrchestratorEngine, OrchestratorError
from orchestrator.server import OrchestratorHTTPServer
from studio.server import StudioHTTPServer

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURE_V1 = REPO_ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
BUSY_MESSAGE = "该项目当前有任务正在运行，请先停止或暂停后再删除。"


def _http_json(
    url: str,
    *,
    method: str = "GET",
    payload: Optional[Dict[str, Any]] = None,
    headers: Optional[Dict[str, str]] = None,
) -> Tuple[int, Dict[str, Any]]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req_headers = {"Content-Type": "application/json"} if data is not None else {}
    if headers:
        req_headers.update(headers)
    req = Request(url, data=data, headers=req_headers, method=method)
    try:
        with urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw.strip() else {}
    except HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            exc.close()
        except Exception:
            pass
        try:
            return exc.code, json.loads(raw)
        except Exception:
            return exc.code, {"raw": raw}


def _raw_http_json(
    host: str,
    port: int,
    method: str,
    path: str,
    *,
    payload: Optional[Dict[str, Any]] = None,
    headers: Optional[Dict[str, str]] = None,
) -> Tuple[int, Dict[str, Any]]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else b""
    merged_headers = dict(headers or {})
    if payload is not None:
        merged_headers.setdefault("Content-Type", "application/json")
    if body:
        merged_headers["Content-Length"] = str(len(body))
    conn = HTTPConnection(host, port, timeout=30)
    try:
        conn.request(method, path, body=body or None, headers=merged_headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        try:
            return resp.status, json.loads(raw) if raw.strip() else {}
        except Exception:
            return resp.status, {"raw": raw}
    finally:
        conn.close()


def _wait_server(srv: Any) -> int:
    deadline = time.time() + 5
    while time.time() < deadline:
        try:
            host, port = srv.server_address[0], srv.server_address[1]
            conn = HTTPConnection(host, port, timeout=1)
            conn.request("GET", "/api/health")
            conn.getresponse().read()
            conn.close()
            return int(port)
        except Exception:
            time.sleep(0.05)
    return int(srv.server_address[1])


class TestItem41DeleteProjectBackend(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="item41-delete-")
        self.tmp = Path(self._tmp.name)
        self._env_patch = patch.dict(
            os.environ,
            {"SE_MODEL_POOL_PATH": str(self.tmp / "model_pool.json")},
            clear=False,
        )
        self._env_patch.start()
        self._servers: List[Tuple[Any, threading.Thread]] = []
        self._runtimes: List[StandaloneExecutionRuntime] = []

    def tearDown(self) -> None:
        for srv, th in reversed(self._servers):
            try:
                srv.shutdown()
            except Exception:
                pass
            try:
                srv.server_close()
            except Exception:
                pass
            th.join(timeout=5)
        for rt in self._runtimes:
            try:
                rt.close()
            except Exception:
                pass
        self._env_patch.stop()
        self._tmp.cleanup()

    # ------------------------------------------------------------------
    # shared builders (all temp-isolated)
    # ------------------------------------------------------------------
    def _make_l1(self) -> DeliberationEngine:
        d_cfg = load_runtime_config(Path("deliberation_runtime.yaml"), REPO_ROOT)
        d_cfg["state_root"] = str(self.tmp / ".deliberation")
        d_cfg["memory_root"] = str(self.tmp / ".deliberation" / "memory")
        d_cfg["handoff_root"] = str(self.tmp / "handoff")
        return DeliberationEngine(d_cfg, base_dir=REPO_ROOT, force_mock=True)

    def _make_l2(self) -> OrchestratorEngine:
        cfg: Dict[str, Any] = {
            "handoff_root": str(self.tmp / "handoff"),
            "state_root": str(self.tmp / ".orchestrator"),
            "workspace_root": str(self.tmp / "workspace"),
            "test_mode": {"all_workers_mock": True},
        }
        return OrchestratorEngine(cfg, base_dir=REPO_ROOT, force_mock=True)

    def _make_l3(self) -> StandaloneExecutionRuntime:
        rt = StandaloneExecutionRuntime(
            {"state_root": str(self.tmp / ".execution_plane")},
            base_dir=REPO_ROOT,
            force_mock=True,
        )
        self._runtimes.append(rt)
        return rt

    def _start_server(self, srv: Any) -> int:
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        self._servers.append((srv, th))
        return _wait_server(srv)

    def _create_l1_project(self, engine: DeliberationEngine, pid: str) -> None:
        form = Step0FormInput(
            project_id=pid,
            project_name=f"项目-{pid}",
            input_mode="form",
            seed_idea="水墨地城探索，利用灯油亮度换取视野与机关触发权",
            negatives=["禁3D写实"],
            scope_tier="indie_stylized_2d",
            lead_pillars=["narrative", "gameplay"],
            ideation_mode="diverge",
        )
        engine.create_project(form)

    def _copy_fixture_handoff(self, pid: str = "xiyou-nverguo") -> Path:
        target = self.tmp / "handoff" / pid / "v1.0.0"
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(FIXTURE_V1, target)
        return target

    def _setup_full_chain(self) -> Tuple[DeliberationEngine, OrchestratorEngine, StandaloneExecutionRuntime, Path, str]:
        pid = "xiyou-nverguo"
        d_eng = self._make_l1()
        self._create_l1_project(d_eng, pid)
        handoff_dir = self._copy_fixture_handoff(pid)
        o_eng = self._make_l2()
        o_eng.load_project(handoff_dir, engine_plugin_id="web-canvas-ts")
        rt = self._make_l3()
        rt.load_handoff(handoff_dir, engine_plugin_id="web-canvas-ts")
        return d_eng, o_eng, rt, handoff_dir, pid

    def _seed_project_state(
        self,
        d_eng: DeliberationEngine,
        o_eng: OrchestratorEngine,
        rt: StandaloneExecutionRuntime,
        handoff_dir: Path,
        pid: str,
    ) -> None:
        spec = "v1.0.0"
        now = "2026-01-01T00:00:00Z"
        db_path = Path(rt.service.database)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        roster_json = Roster.defaults().model_dump_json()
        with closing(sqlite3.connect(str(db_path), timeout=30)) as db:
            with db:
                self._seed_rows(db, pid, spec, now, roster_json)
        # disk dirs across L1/L2/L3/handoff, including a Windows read-only .git object.
        self._seed_disk_and_caches(d_eng, o_eng, rt, handoff_dir, pid)

    def _seed_rows(
        self,
        db: sqlite3.Connection,
        pid: str,
        spec: str,
        now: str,
        roster_json: str,
    ) -> None:
        if True:
            db.execute(
                "INSERT OR REPLACE INTO execution_groups(project_id, spec_version, state) VALUES (?,?,?)",
                (pid, spec, "RUNNING"),
            )
            db.execute(
                "INSERT OR REPLACE INTO execution_plans(project_id, spec_version, state) VALUES (?,?,?)",
                (pid, spec, json.dumps({"dispatched": {}}, ensure_ascii=False)),
            )
            db.execute(
                "INSERT INTO execution_events(project_id, spec_version, event) VALUES (?,?,?)",
                (pid, spec, "{}"),
            )
            db.execute(
                "INSERT OR REPLACE INTO execution_commands"
                "(project_id, spec_version, command_id, fingerprint, status) VALUES (?,?,?,?,?)",
                (pid, spec, "cmd-item41", "fp-item41", "completed"),
            )
            db.execute(
                "INSERT OR REPLACE INTO execution_usage"
                "(project_id, spec_version, authorization_id, calls_used, cost_used) VALUES (?,?,?,?,?)",
                (pid, spec, "", 3, 0.5),
            )
            db.execute(
                "INSERT OR REPLACE INTO execution_ai_settings(project_id, revision, roster) VALUES (?,?,?)",
                (pid, 1, roster_json),
            )
            db.execute(
                "INSERT OR REPLACE INTO execution_ai_audit"
                "(project_id, revision, changed_at, roster, change_meta) VALUES (?,?,?,?,?)",
                (pid, 1, now, roster_json, "{}"),
            )
            db.execute(
                "INSERT OR REPLACE INTO total_integration"
                "(project_id, spec_version, state, repo_path, state_revision, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (pid, spec, "COLLECTING", str(self.tmp / ".execution_plane" / "total_integration" / pid / spec / "repo"), 0, now, now),
            )
            db.execute(
                "INSERT OR REPLACE INTO total_packages"
                "(project_id, spec_version, group_id, package_sha256, status, attempt, submitted_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (pid, spec, "TG-TEST", "sha-item41", "MERGED", 0, now, now),
            )
            db.execute(
                "INSERT INTO total_events(project_id, spec_version, event_type, source, payload, created_at) "
                "VALUES (?,?,?,?,?,?)",
                (pid, spec, "item41_test", "execution", "{}", now),
            )
            db.execute(
                "INSERT OR REPLACE INTO total_seam_receipts"
                "(project_id, spec_version, checkpoint_id, head_tree_sha256, acceptance_basis_sha256, "
                " runner_env_digest, receipt_id, status) VALUES (?,?,?,?,?,?,?,?)",
                (pid, spec, "XINTEG-STATIC-01", "tree-1", "basis-1", "env-1", "rcpt-1", "PASS"),
            )
            # Sentinel project rows must survive precise WHERE project_id = ? deletes.
            db.execute(
                "INSERT OR REPLACE INTO execution_plans(project_id, spec_version, state) VALUES (?,?,?)",
                ("keep-proj", spec, json.dumps({"dispatched": {}}, ensure_ascii=False)),
            )
            db.execute(
                "INSERT OR REPLACE INTO total_packages"
                "(project_id, spec_version, group_id, package_sha256, status, attempt, submitted_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                ("keep-proj", spec, "TG-KEEP", "sha-keep", "MERGED", 0, now, now),
            )
            db.execute(
                "INSERT INTO total_events(project_id, spec_version, event_type, source, payload, created_at) "
                "VALUES (?,?,?,?,?,?)",
                ("keep-proj", spec, "keep", "execution", "{}", now),
            )

    def _seed_disk_and_caches(
        self,
        d_eng: DeliberationEngine,
        o_eng: OrchestratorEngine,
        rt: StandaloneExecutionRuntime,
        handoff_dir: Path,
        pid: str,
    ) -> None:
        spec = "v1.0.0"
        l3_project_dir = self.tmp / ".execution_plane" / pid / "evidence"
        l3_project_dir.mkdir(parents=True, exist_ok=True)
        (l3_project_dir / "run.log").write_text("l3 evidence\n", encoding="utf-8")
        repo_dir = self.tmp / ".execution_plane" / "total_integration" / pid / spec / "repo"
        git_obj = repo_dir / ".git" / "objects" / "readonly-obj"
        git_obj.parent.mkdir(parents=True, exist_ok=True)
        git_obj.write_text("readonly\n", encoding="utf-8")
        try:
            os.chmod(git_obj, stat.S_IREAD)
        except OSError:
            pass
        (repo_dir / "game").mkdir(parents=True, exist_ok=True)
        (repo_dir / "game" / "main.gd").write_text("extends Node\n", encoding="utf-8")
        ws_dir = self.tmp / "workspace" / pid / "game"
        ws_dir.mkdir(parents=True, exist_ok=True)
        (ws_dir / "main.gd").write_text("extends Node\n", encoding="utf-8")
        (o_eng.store.project_dir(pid) / "evidence").mkdir(parents=True, exist_ok=True)
        (o_eng.store.project_dir(pid) / "evidence" / "extra.log").write_text("l2\n", encoding="utf-8")
        (handoff_dir / "item41_marker.txt").write_text("handoff\n", encoding="utf-8")
        self.assertTrue((self.tmp / ".deliberation" / pid / "session.json").is_file())
        # populate in-memory caches
        o_eng._runtime_status[pid] = {"last_error": None, "error_count": 0, "recent_errors": []}
        o_eng._target_dev_hours[pid] = 10.0
        try:
            rt.get_live_status_snapshot(pid)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # tests
    # ------------------------------------------------------------------
    def test_01_invalid_project_id_rejected_without_touching_files(self) -> None:
        d_eng = self._make_l1()
        o_eng = self._make_l2()
        studio = StudioHTTPServer(
            ("127.0.0.1", 0),
            d_eng,
            o_eng,
            studio_frontend_dir=REPO_ROOT / "studio_frontend",
            deliberation_frontend_dir=REPO_ROOT / "deliberation_frontend",
            orchestrator_frontend_dir=REPO_ROOT / "frontend",
        )
        port = self._start_server(studio)

        sentinels = [
            self.tmp / ".deliberation" / "sentinel-proj" / "keep.txt",
            self.tmp / ".orchestrator" / "sentinel-proj" / "keep.txt",
            self.tmp / "handoff" / "sentinel-proj" / "v1.0.0" / "keep.txt",
        ]
        for path in sentinels:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("keep", encoding="utf-8")

        invalid_ids = ["../etc", "a/b", "bad id", "a\\b", "..", ".hidden", "/abs"]
        for raw_pid in invalid_ids:
            encoded = raw_pid.replace(" ", "%20").replace("\\", "%5C")
            code, body = _raw_http_json("127.0.0.1", port, "DELETE", f"/api/studio/projects/{encoded}")
            self.assertEqual(code, 400, (raw_pid, body))
            self.assertEqual(body.get("error_code"), "ERR_SCHEMA_INVALID", (raw_pid, body))

        code, body = _raw_http_json(
            "127.0.0.1",
            port,
            "POST",
            "/api/studio/projects/a%2Fb/delete",
            payload={},
        )
        self.assertEqual(code, 400, body)
        self.assertEqual(body.get("error_code"), "ERR_SCHEMA_INVALID", body)

        for path in sentinels:
            self.assertTrue(path.is_file(), f"非法删除请求误删文件: {path}")
        self.assertEqual(d_eng.list_projects(), [])
        self.assertEqual(o_eng.list_projects(), [])

    def test_02_delete_l1_only_with_handoff_and_post_fallback(self) -> None:
        d_eng = self._make_l1()
        o_eng = self._make_l2()
        studio = StudioHTTPServer(
            ("127.0.0.1", 0),
            d_eng,
            o_eng,
            studio_frontend_dir=REPO_ROOT / "studio_frontend",
            deliberation_frontend_dir=REPO_ROOT / "deliberation_frontend",
            orchestrator_frontend_dir=REPO_ROOT / "frontend",
        )
        port = self._start_server(studio)
        base = f"http://127.0.0.1:{port}"

        pid = "proj-l1-only"
        self._create_l1_project(d_eng, pid)
        handoff_dir = self.tmp / "handoff" / pid / "v1.0.0"
        handoff_dir.mkdir(parents=True, exist_ok=True)
        (handoff_dir / "manifest.json").write_text("{}", encoding="utf-8")
        code, body = _http_json(f"{base}/api/studio/status")
        self.assertEqual(code, 200, body)
        self.assertIn(pid, [row["project_id"] for row in body["links"]])

        code, res = _http_json(f"{base}/api/studio/projects/{pid}", method="DELETE")
        self.assertEqual(code, 200, res)
        self.assertTrue(res["ok"])
        self.assertEqual(res["project_id"], pid)
        self.assertEqual(
            res["deleted"],
            {"deliberation": True, "orchestrator": False, "execution": False, "handoff": True},
        )
        self.assertIsInstance(res["warnings"], list)
        self.assertFalse((self.tmp / ".deliberation" / pid).exists())
        self.assertFalse((self.tmp / "handoff" / pid).exists())
        self.assertNotIn(pid, [p["project_id"] for p in d_eng.list_projects()])

        code, status = _http_json(f"{base}/api/studio/status")
        self.assertEqual(code, 200, status)
        self.assertNotIn(pid, [row["project_id"] for row in status["links"]])

        pid2 = "proj-post-delete"
        self._create_l1_project(d_eng, pid2)
        (self.tmp / "handoff" / pid2 / "v1.0.0").mkdir(parents=True, exist_ok=True)
        (self.tmp / "handoff" / pid2 / "v1.0.0" / "manifest.json").write_text("{}", encoding="utf-8")
        code, res2 = _http_json(
            f"{base}/api/studio/projects/{pid2}/delete",
            method="POST",
            payload={},
        )
        self.assertEqual(code, 200, res2)
        self.assertEqual(
            res2["deleted"],
            {"deliberation": True, "orchestrator": False, "execution": False, "handoff": True},
        )
        self.assertFalse((self.tmp / ".deliberation" / pid2).exists())
        self.assertFalse((self.tmp / "handoff" / pid2).exists())

        code, missing = _http_json(f"{base}/api/studio/projects/proj-never-existed", method="DELETE")
        self.assertEqual(code, 404, missing)
        self.assertEqual(missing.get("error_code"), "ERR_PROJECT_NOT_FOUND", missing)

    def test_03_delete_full_chain_cleans_memory_sqlite_and_dirs(self) -> None:
        d_eng, o_eng, rt, handoff_dir, pid = self._setup_full_chain()
        self._seed_project_state(d_eng, o_eng, rt, handoff_dir, pid)
        studio = StudioHTTPServer(
            ("127.0.0.1", 0),
            d_eng,
            o_eng,
            studio_frontend_dir=REPO_ROOT / "studio_frontend",
            deliberation_frontend_dir=REPO_ROOT / "deliberation_frontend",
            orchestrator_frontend_dir=REPO_ROOT / "frontend",
            execution_runtime=rt,
        )
        port = self._start_server(studio)
        base = f"http://127.0.0.1:{port}"
        code, before = _http_json(f"{base}/api/studio/status")
        self.assertEqual(code, 200, before)
        self.assertIn(pid, [row["project_id"] for row in before["links"]])

        code, res = _http_json(f"{base}/api/studio/projects/{pid}", method="DELETE")
        self.assertEqual(code, 200, res)
        self.assertTrue(res["ok"])
        self.assertEqual(
            res["deleted"],
            {"deliberation": True, "orchestrator": True, "execution": True, "handoff": True},
        )
        self.assertIsInstance(res["warnings"], list)

        # L1/L2/L3 memory + disk + SQLite all cleaned
        self.assertNotIn(pid, [p["project_id"] for p in d_eng.list_projects()])
        self.assertNotIn(pid, [p["project_id"] for p in o_eng.list_projects()])
        self.assertNotIn(pid, rt.list_projects())
        self.assertNotIn(pid, rt._sessions)
        self.assertNotIn(pid, rt._bundles)
        self.assertFalse(any(k[0] == pid for k in rt._snapshot_cache))
        self.assertFalse(any(str(k).startswith(f"{pid}@") for k in o_eng._bundles))
        self.assertNotIn(pid, o_eng._runtime_status)
        self.assertNotIn(pid, o_eng._target_dev_hours)
        self.assertFalse((self.tmp / ".deliberation" / pid).exists())
        self.assertFalse((self.tmp / ".orchestrator" / pid).exists())
        self.assertFalse((self.tmp / "workspace" / pid).exists())
        self.assertFalse((self.tmp / ".execution_plane" / pid).exists())
        self.assertFalse((self.tmp / ".execution_plane" / "total_integration" / pid).exists())
        self.assertFalse((self.tmp / "handoff" / pid).exists())

        db_path = Path(rt.service.database)
        self.assertTrue(db_path.is_file())
        with closing(sqlite3.connect(str(db_path), timeout=30)) as db:
            tables = [
                row[0]
                for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            ]
            project_tables = []
            for table in tables:
                cols = [row[1] for row in db.execute(f'PRAGMA table_info("{table}")').fetchall()]
                if "project_id" not in cols:
                    continue
                project_tables.append(table)
                left = db.execute(f'SELECT COUNT(*) FROM "{table}" WHERE project_id=?', (pid,)).fetchone()[0]
                self.assertEqual(left, 0, f"表 {table} 仍有项目 {pid} 残留行")
            self.assertTrue(project_tables)
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM execution_plans WHERE project_id='keep-proj'").fetchone()[0],
                1,
            )
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM total_packages WHERE project_id='keep-proj'").fetchone()[0],
                1,
            )
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM total_events WHERE project_id='keep-proj'").fetchone()[0],
                1,
            )

        code, status = _http_json(f"{base}/api/studio/status")
        self.assertEqual(code, 200, status)
        self.assertNotIn(pid, [row["project_id"] for row in status["links"]])

        code, again = _http_json(f"{base}/api/studio/projects/{pid}", method="DELETE")
        self.assertEqual(code, 404, again)
        self.assertEqual(again.get("error_code"), "ERR_PROJECT_NOT_FOUND", again)

    def test_04_busy_project_returns_409_and_preserves_all_layers(self) -> None:
        d_eng, o_eng, rt, handoff_dir, pid = self._setup_full_chain()
        self._seed_project_state(d_eng, o_eng, rt, handoff_dir, pid)
        studio = StudioHTTPServer(
            ("127.0.0.1", 0),
            d_eng,
            o_eng,
            studio_frontend_dir=REPO_ROOT / "studio_frontend",
            deliberation_frontend_dir=REPO_ROOT / "deliberation_frontend",
            orchestrator_frontend_dir=REPO_ROOT / "frontend",
            execution_runtime=rt,
        )
        port = self._start_server(studio)
        base = f"http://127.0.0.1:{port}"
        db_path = Path(rt.service.database)

        def _assert_all_intact() -> None:
            self.assertTrue((self.tmp / ".deliberation" / pid / "session.json").is_file())
            self.assertTrue((self.tmp / ".orchestrator" / pid / "session_state.json").is_file())
            self.assertTrue((self.tmp / "workspace" / pid / "game" / "main.gd").is_file())
            self.assertTrue((self.tmp / "handoff" / pid / "v1.0.0").is_dir())
            self.assertTrue((self.tmp / ".execution_plane" / pid).is_dir())
            self.assertTrue((self.tmp / ".execution_plane" / "total_integration" / pid).is_dir())
            self.assertIn(pid, rt._sessions)
            self.assertTrue(any(str(k).startswith(f"{pid}@") for k in o_eng._bundles))
            with closing(sqlite3.connect(str(db_path), timeout=30)) as db:
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM execution_plans WHERE project_id=?", (pid,)).fetchone()[0],
                    1,
                )
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM total_packages WHERE project_id=?", (pid,)).fetchone()[0],
                    1,
                )

        # 1) in-flight EXECUTING plan item
        with closing(sqlite3.connect(str(db_path), timeout=30)) as db:
            with db:
                db.execute(
                    "UPDATE execution_plans SET state=? WHERE project_id=?",
                    (
                        json.dumps(
                            {
                                "dispatched": {
                                    "TG-BOOTSTRAP-TECH": {
                                        "items": {"TECH-001": {"state": "EXECUTING"}}
                                    }
                                }
                            },
                            ensure_ascii=False,
                        ),
                        pid,
                    ),
                )
        code, body = _http_json(f"{base}/api/studio/projects/{pid}", method="DELETE")
        self.assertEqual(code, 409, body)
        self.assertEqual(body.get("error_code"), "ERR_EXEC_CONFLICT", body)
        self.assertEqual(body.get("message"), BUSY_MESSAGE, body)
        _assert_all_intact()

        # 2) active_autoruns
        with closing(sqlite3.connect(str(db_path), timeout=30)) as db:
            with db:
                db.execute(
                    "UPDATE execution_plans SET state=? WHERE project_id=?",
                    (json.dumps({"dispatched": {}}, ensure_ascii=False), pid),
                )
        token = rt._autorun_enter(pid, group_id="TG-BOOTSTRAP-TECH", label="正在执行")
        try:
            code, body = _http_json(f"{base}/api/studio/projects/{pid}", method="DELETE")
            self.assertEqual(code, 409, body)
            self.assertEqual(body.get("error_code"), "ERR_EXEC_CONFLICT", body)
            self.assertEqual(body.get("message"), BUSY_MESSAGE, body)
            _assert_all_intact()
        finally:
            rt._autorun_exit(pid, token)

        # 3) running L2 control job preflight must abort before touching L3/L1
        job_id = "item41-running-job"
        o_eng.job_runner._jobs[job_id] = {
            "job_id": job_id,
            "project_id": pid,
            "action": "dispatch",
            "status": "RUNNING",
            "payload": {},
            "result": None,
            "error": None,
            "created_at": "2026-01-01T00:00:00Z",
            "started_at": "2026-01-01T00:00:00Z",
            "finished_at": None,
        }
        try:
            code, body = _http_json(
                f"{base}/api/studio/projects/{pid}/delete",
                method="POST",
                payload={},
            )
            self.assertEqual(code, 409, body)
            self.assertEqual(body.get("error_code"), "ERR_EXEC_CONFLICT", body)
            self.assertEqual(body.get("message"), BUSY_MESSAGE, body)
            _assert_all_intact()
        finally:
            o_eng.job_runner._jobs.pop(job_id, None)

        # once idle, deletion succeeds cleanly
        code, res = _http_json(f"{base}/api/studio/projects/{pid}", method="DELETE")
        self.assertEqual(code, 200, res)
        self.assertEqual(
            res["deleted"],
            {"deliberation": True, "orchestrator": True, "execution": True, "handoff": True},
        )

    def test_05_direct_layer_endpoints_and_studio_http_bridge(self) -> None:
        d_eng, o_eng, rt, handoff_dir, pid = self._setup_full_chain()
        self._seed_project_state(d_eng, o_eng, rt, handoff_dir, pid)

        l1_srv = DeliberationHTTPServer(("127.0.0.1", 0), d_eng, REPO_ROOT / "deliberation_frontend")
        l2_srv = OrchestratorHTTPServer(("127.0.0.1", 0), o_eng, REPO_ROOT / "frontend")
        l3_srv = ExecutionHTTPServer(("127.0.0.1", 0), rt, REPO_ROOT / "frontend")
        l1_port = self._start_server(l1_srv)
        l2_port = self._start_server(l2_srv)
        l3_port = self._start_server(l3_srv)

        # layer endpoints: invalid project_id -> 400 ERR_SCHEMA_INVALID; absent -> 200 deleted:false
        for port in (l1_port, l2_port, l3_port):
            code, body = _raw_http_json("127.0.0.1", port, "DELETE", "/api/projects/..%2Fetc")
            self.assertEqual(code, 400, (port, body))
            self.assertEqual(body.get("error_code"), "ERR_SCHEMA_INVALID", (port, body))
            code, body = _raw_http_json("127.0.0.1", port, "DELETE", "/api/projects/proj-absent")
            self.assertEqual(code, 200, (port, body))
            self.assertFalse(body.get("deleted"), (port, body))
            self.assertEqual(body.get("warnings"), [], (port, body))

        studio = StudioHTTPServer(
            ("127.0.0.1", 0),
            d_eng,
            o_eng,
            studio_frontend_dir=REPO_ROOT / "studio_frontend",
            deliberation_frontend_dir=REPO_ROOT / "deliberation_frontend",
            orchestrator_frontend_dir=REPO_ROOT / "frontend",
            execution_url=f"http://127.0.0.1:{l3_port}",
        )
        studio_port = self._start_server(studio)
        base = f"http://127.0.0.1:{studio_port}"

        # remote L3 busy -> 409 propagated without touching L1/L2
        token = rt._autorun_enter(pid, group_id="TG-BOOTSTRAP-TECH", label="正在执行")
        try:
            code, body = _http_json(f"{base}/api/studio/projects/{pid}", method="DELETE")
            self.assertEqual(code, 409, body)
            self.assertEqual(body.get("error_code"), "ERR_EXEC_CONFLICT", body)
            self.assertEqual(body.get("message"), BUSY_MESSAGE, body)
            self.assertTrue((self.tmp / ".deliberation" / pid / "session.json").is_file())
            self.assertTrue((self.tmp / ".orchestrator" / pid / "session_state.json").is_file())
            self.assertTrue((self.tmp / "handoff" / pid / "v1.0.0").is_dir())
        finally:
            rt._autorun_exit(pid, token)

        code, res = _http_json(f"{base}/api/studio/projects/{pid}", method="DELETE")
        self.assertEqual(code, 200, res)
        self.assertEqual(
            res["deleted"],
            {"deliberation": True, "orchestrator": True, "execution": True, "handoff": True},
        )
        self.assertNotIn(pid, rt.list_projects())
        self.assertFalse((self.tmp / ".execution_plane" / pid).exists())
        self.assertFalse((self.tmp / ".execution_plane" / "total_integration" / pid).exists())
        self.assertFalse((self.tmp / "handoff" / pid).exists())
        code, again = _http_json(f"{base}/api/studio/projects/{pid}", method="DELETE")
        self.assertEqual(code, 404, again)
        self.assertEqual(again.get("error_code"), "ERR_PROJECT_NOT_FOUND", again)


if __name__ == "__main__":
    unittest.main()
