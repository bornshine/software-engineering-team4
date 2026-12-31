from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from deliberation.engine import DeliberationEngine
from deliberation.runtime_config import load_runtime_config
from orchestrator.engine import OrchestratorEngine
from studio.server import StudioHTTPServer

REPO_ROOT = Path(__file__).resolve().parent.parent


def _http_json(url: str, *, method: str = "GET", payload: Optional[Dict[str, Any]] = None) -> tuple[int, Dict[str, Any]]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class _FakeInProcessL3Runtime:
    def __init__(
        self,
        snapshots: Dict[str, Dict[str, Any]],
        *,
        autoruns: Optional[Dict[str, List[Dict[str, Any]]]] = None,
        failing: Optional[set[str]] = None,
        mode: str = "mock",
    ) -> None:
        self._snapshots = snapshots
        self._autoruns = autoruns or {}
        self._failing = failing or set()
        self._mode = mode

    def list_projects(self) -> List[str]:
        return list(self._snapshots.keys())

    def effective_mode(self) -> str:
        return self._mode

    def get_live_status_snapshot(self, project_id: str) -> Dict[str, Any]:
        if project_id in self._failing:
            raise RuntimeError(f"boom for {project_id}")
        return self._snapshots[project_id]

    def active_autoruns_for(self, project_id: str) -> List[Dict[str, Any]]:
        return list(self._autoruns.get(project_id) or [])


def _make_mock_l3_http_server(
    projects: List[str],
    live_statuses: Dict[str, Dict[str, Any]],
    *,
    error_pids: Optional[set[str]] = None,
    slow_pids: Optional[set[str]] = None,
) -> ThreadingHTTPServer:
    err_set = error_pids or set()
    slow_set = slow_pids or set()

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send(self, code: int, obj: Dict[str, Any]) -> None:
            raw = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path == "/api/health":
                self._send(200, {"projects": projects, "mode": "live", "force_mock": False})
                return
            if path == "/api/projects":
                self._send(200, {"projects": [{"project_id": p} for p in projects]})
                return
            if path.startswith("/execution/api/projects/") and path.endswith("/live-status"):
                pid = path[len("/execution/api/projects/") : -len("/live-status")]
                if pid in err_set:
                    self._send(404, {"error_code": "ERR_PROJECT_NOT_FOUND", "message": "not found"})
                    return
                if pid in slow_set:
                    # Must exceed Studio's L3 live-status fetch timeout (3.5s
                    # since Item 43) so this fixture still simulates a timeout.
                    time.sleep(5.0)
                    self._send(200, live_statuses.get(pid, {}))
                    return
                if pid in live_statuses:
                    self._send(200, live_statuses[pid])
                    return
                self._send(404, {"error_code": "ERR_PROJECT_NOT_FOUND", "message": "missing"})
                return
            if path.startswith("/api/projects/") and path.endswith("/execution"):
                pid = path[len("/api/projects/") : -len("/execution")]
                self._send(200, {"project_id": pid, "remote": {"mode": "http", "outbox": {}}})
                return
            self._send(404, {"error_code": "ERR_NOT_FOUND", "message": path})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.daemon_threads = True
    return srv


class TestStudioProjectAlignment(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_root = Path(self._tmp.name)

        d_cfg = load_runtime_config(Path("deliberation_runtime.yaml"), REPO_ROOT)
        d_cfg["state_root"] = str(self.tmp_root / ".deliberation")
        d_cfg["memory_root"] = str(self.tmp_root / ".deliberation" / "memory")
        d_cfg["handoff_root"] = str(self.tmp_root / "handoff")
        d_cfg["orchestrator_state_root"] = str(self.tmp_root / ".orchestrator")

        o_cfg: Dict[str, Any] = {
            "handoff_root": str(self.tmp_root / "handoff"),
            "state_root": str(self.tmp_root / ".orchestrator"),
            "workspace_root": str(self.tmp_root / "workspace"),
            "test_mode": {"all_workers_mock": True},
        }

        self.d_engine = DeliberationEngine(d_cfg, base_dir=REPO_ROOT, force_mock=True)
        self.o_engine = OrchestratorEngine(o_cfg, base_dir=REPO_ROOT, force_mock=True)
        self._servers: List[tuple[ThreadingHTTPServer, threading.Thread]] = []

    def tearDown(self) -> None:
        for srv, th in reversed(self._servers):
            srv.shutdown()
            srv.server_close()
            th.join(timeout=5)
        self._tmp.cleanup()

    def _start_studio(
        self,
        *,
        execution_runtime: Any = None,
        execution_url: Optional[str] = None,
    ) -> str:
        srv = StudioHTTPServer(
            ("127.0.0.1", 0),
            self.d_engine,
            self.o_engine,
            studio_frontend_dir=REPO_ROOT / "studio_frontend",
            deliberation_frontend_dir=REPO_ROOT / "deliberation_frontend",
            orchestrator_frontend_dir=REPO_ROOT / "frontend",
            execution_runtime=execution_runtime,
            execution_url=execution_url,
        )
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        self._servers.append((srv, th))
        return f"http://127.0.0.1:{srv.server_address[1]}"

    def _create_l1_project(self, pid: str, name: str, *, freeze: bool) -> None:
        base = self._start_studio() if not self._servers else f"http://127.0.0.1:{self._servers[0][0].server_address[1]}"
        code, res = _http_json(
            f"{base}/deliberation/api/projects",
            method="POST",
            payload={
                "project_id": pid,
                "project_name": name,
                "input_mode": "form",
                "seed_idea": "水墨地城探索，利用灯油亮度换取视野与机关触发权",
                "negatives": ["禁3D写实"],
                "scope_tier": "indie_stylized_2d",
                "lead_pillars": ["narrative", "gameplay"],
                "ideation_mode": "diverge",
            },
        )
        self.assertEqual(code, 200, res)
        if not freeze:
            return
        for _ in range(2):
            sess = res["session"]
            ps = sess["pillar_states"][sess["active_pillar_index"]]
            pick_card = next(c for c in ps["cards"] if not c["destroyed_by_guard"])
            code, res = _http_json(
                f"{base}/deliberation/api/projects/{pid}/step1/tray/add",
                method="POST",
                payload={"card_id": pick_card["card_id"]},
            )
            self.assertEqual(code, 200, res)
            code, res = _http_json(
                f"{base}/deliberation/api/projects/{pid}/step1/tray/commit",
                method="POST",
                payload={"card_ids": [pick_card["card_id"]]},
            )
            self.assertEqual(code, 200, res)
        for item in res["session"]["step2"]["pile_a_proposals"]:
            code, res = _http_json(
                f"{base}/deliberation/api/projects/{pid}/step2/pile-a",
                method="POST",
                payload={"proposal_id": item["proposal_id"], "action": "ACCEPT"},
            )
            self.assertEqual(code, 200, res)
        for conflict in res["session"]["step2"]["pile_b_conflicts"]:
            code, res = _http_json(
                f"{base}/deliberation/api/projects/{pid}/step2/pile-b",
                method="POST",
                payload={"conflict_id": conflict["conflict_id"], "preferred_exit": "COMPROMISE_THIRD_WAY"},
            )
            self.assertEqual(code, 200, res)
        code, res = _http_json(f"{base}/deliberation/api/projects/{pid}/step2/merge", method="POST", payload={})
        self.assertEqual(code, 200, res)
        code, res = _http_json(f"{base}/deliberation/api/projects/{pid}/step3/fill", method="POST", payload={})
        self.assertEqual(code, 200, res)
        code, res = _http_json(f"{base}/deliberation/api/projects/{pid}/step4/audit", method="POST", payload={})
        self.assertEqual(code, 200, res)
        code, res = _http_json(
            f"{base}/deliberation/api/projects/{pid}/step5/freeze",
            method="POST",
            payload={"approved_by": "human_director", "note": "freeze"},
        )
        self.assertEqual(code, 200, res)

    def test_union_l1_l2_l3_in_process_alignment(self) -> None:
        fake_rt = _FakeInProcessL3Runtime(
            snapshots={
                "p-all": {
                    "project_id": "p-all",
                    "project_name": "全链路项目",
                    "spec_version": "v1.0.0",
                    "plan": {"groups": [{"group_id": "G1"}, {"group_id": "G2"}, {"group_id": "G3"}, {"group_id": "G4"}]},
                    "groups": {
                        "G1": {
                            "delivery": {"status": "MILESTONE_ACTIVE"},
                            "items": {
                                "T1": {"state": "APPROVED"},
                                "T2": {"state": "APPROVED"},
                            },
                        },
                        "G2": {
                            "items": {
                                "T3": {"state": "EXECUTING"},
                                "T4": {"state": "PENDING_GOD"},
                            },
                        },
                    },
                    "integration": {"state": "INTEGRATING", "counts": {"merged": 1}},
                },
                "p-l3-only": {
                    "project_id": "p-l3-only",
                    "project_name": "仅执行层项目",
                    "spec_version": "v2.0.0",
                    "plan": {"groups": []},
                    "groups": {
                        "G1": {
                            "items": {
                                "T1": {"state": "APPROVED"},
                                "T2": {"state": "PENDING_GOD"},
                            },
                        },
                    },
                    "integration": {
                        "final_delivery": {"release_tag": "v2.0.0-rc1"},
                    },
                },
            },
            autoruns={"p-all": [{"group_id": "G2", "label": "运行 G2"}]},
            mode="mock",
        )
        base = self._start_studio(execution_runtime=fake_rt)

        self._create_l1_project("p-l1-only", "仅策划项目", freeze=False)
        self._create_l1_project("p-l1-l2", "策划加编排项目", freeze=True)
        self._create_l1_project("p-all", "全链路项目", freeze=True)

        code, pushed1 = _http_json(f"{base}/api/studio/handoff-to-orchestrator", method="POST", payload={"project_id": "p-l1-l2"})
        self.assertEqual(code, 200, pushed1)
        code, pushed2 = _http_json(f"{base}/api/studio/handoff-to-orchestrator", method="POST", payload={"project_id": "p-all"})
        self.assertEqual(code, 200, pushed2)

        code, st = _http_json(f"{base}/api/studio/status")
        self.assertEqual(code, 200, st)
        self.assertEqual(st["execution"]["projects"], ["p-all", "p-l3-only"])
        self.assertIn("project_summaries", st["execution"])
        self.assertEqual(st["unified_project_count"], 4)
        self.assertEqual(len(st["links"]), 4)

        by_id = {row["project_id"]: row for row in st["links"]}

        l1_only = by_id["p-l1-only"]
        self.assertEqual(l1_only["sync_status"], "L1_IN_PROGRESS")
        self.assertEqual((l1_only["in_l1"], l1_only["in_l2"], l1_only["in_l3"], l1_only["l3_present"]), (True, False, False, False))
        self.assertEqual(l1_only["unified_progress_pct"], 0)
        self.assertEqual(l1_only["unified_progress_label"], "策划中")

        l1_l2 = by_id["p-l1-l2"]
        self.assertEqual(l1_l2["sync_status"], "ALIGNED")
        self.assertEqual((l1_l2["in_l1"], l1_l2["in_l2"], l1_l2["in_l3"]), (True, True, False))
        self.assertEqual(l1_l2["unified_progress_label"], f"排程 {l1_l2['unified_progress_pct']}%")

        p_all = by_id["p-all"]
        self.assertEqual(p_all["sync_status"], "ALIGNED")
        self.assertEqual((p_all["in_l1"], p_all["in_l2"], p_all["in_l3"], p_all["l3_present"]), (True, True, True, True))
        self.assertEqual(p_all["l3_state"], "INTEGRATING")
        self.assertEqual(p_all["l3_total_groups"], 4)
        self.assertEqual(p_all["l3_merged_groups"], 1)
        self.assertEqual(p_all["l3_total_tasks"], 4)
        self.assertEqual(p_all["l3_approved_tasks"], 2)
        self.assertEqual(p_all["l3_pending_reviews"], 1)
        self.assertEqual(p_all["l3_executing"], 1)
        self.assertTrue(p_all["l3_busy"])
        self.assertEqual(p_all["unified_progress_pct"], 25)
        self.assertEqual(p_all["unified_progress_label"], "已完成 1/4 组 (25%)")

        l3_only = by_id["p-l3-only"]
        self.assertEqual(l3_only["sync_status"], "L3_ONLY")
        self.assertEqual(l3_only["project_name"], "仅执行层项目")
        self.assertEqual((l3_only["in_l1"], l3_only["in_l2"], l3_only["in_l3"], l3_only["l3_present"]), (False, False, True, True))
        self.assertEqual(l3_only["l3_state"], "RELEASED")
        self.assertEqual(l3_only["l3_release_tag"], "v2.0.0-rc1")
        self.assertEqual(l3_only["l3_total_groups"], 1)
        self.assertEqual(l3_only["l3_merged_groups"], 0)
        self.assertEqual(l3_only["unified_progress_pct"], 0)
        self.assertEqual(l3_only["unified_progress_label"], "已完成 0/1 组 (0%)")

    def test_http_l3_live_status_and_graceful_degradation(self) -> None:
        l3_srv = _make_mock_l3_http_server(
            projects=["p-ok", "p-404", "p-slow"],
            live_statuses={
                "p-ok": {
                    "project_id": "p-ok",
                    "project_name": "HTTP正常项目",
                    "spec_version": "v1.0.0",
                    "total_groups": 0,
                    "merged_groups": 0,
                    "total_tasks": 5,
                    "approved_tasks": 3,
                    "pending_reviews": [{"task_id": "T4"}, {"task_id": "T5"}],
                    "executing": [{"task_id": "T4"}],
                    "busy": True,
                    "integration": {"state": "COLLECTING", "release_tag": None},
                },
                "p-slow": {
                    "project_id": "p-slow",
                    "project_name": "超时项目",
                    "total_groups": 2,
                    "merged_groups": 2,
                },
            },
            error_pids={"p-404"},
            slow_pids={"p-slow"},
        )
        l3_th = threading.Thread(target=l3_srv.serve_forever, daemon=True)
        l3_th.start()
        self._servers.append((l3_srv, l3_th))
        l3_url = f"http://127.0.0.1:{l3_srv.server_address[1]}"

        base = self._start_studio(execution_url=l3_url)
        code, st = _http_json(f"{base}/api/studio/status")
        self.assertEqual(code, 200, st)
        self.assertTrue(st["execution"]["connected"])
        self.assertEqual(st["execution"]["projects"], ["p-ok", "p-404", "p-slow"])
        self.assertEqual(st["unified_project_count"], 3)

        by_id = {row["project_id"]: row for row in st["links"]}
        ok = by_id["p-ok"]
        self.assertEqual(ok["sync_status"], "L3_ONLY")
        self.assertEqual(ok["project_name"], "HTTP正常项目")
        self.assertEqual(ok["l3_state"], "COLLECTING")
        self.assertEqual(ok["l3_total_tasks"], 5)
        self.assertEqual(ok["l3_approved_tasks"], 3)
        self.assertEqual(ok["l3_pending_reviews"], 2)
        self.assertEqual(ok["l3_executing"], 1)
        self.assertTrue(ok["l3_busy"])
        self.assertEqual(ok["unified_progress_pct"], 60)
        self.assertEqual(ok["unified_progress_label"], "已通过 3/5 任务 (60%)")

        missing = by_id["p-404"]
        self.assertEqual(missing["sync_status"], "L3_ONLY")
        self.assertTrue(missing["in_l3"])
        self.assertTrue(missing["l3_present"])
        self.assertIsNone(missing["l3_state"])
        self.assertEqual(missing["l3_total_groups"], 0)

        slow = by_id["p-slow"]
        self.assertEqual(slow["sync_status"], "L3_ONLY")
        self.assertTrue(slow["in_l3"])
        self.assertIsNone(slow["l3_state"])

    def test_unreachable_l3_degrades_gracefully(self) -> None:
        base = self._start_studio(execution_url="http://127.0.0.1:1")
        self._create_l1_project("p-local", "本地项目", freeze=False)
        code, st = _http_json(f"{base}/api/studio/status")
        self.assertEqual(code, 200, st)
        self.assertFalse(st["execution"]["connected"])
        self.assertEqual(st["execution"]["projects"], [])
        self.assertEqual(st["execution"]["project_summaries"], {})
        self.assertEqual(st["unified_project_count"], 1)
        self.assertEqual(st["links"][0]["project_id"], "p-local")
        self.assertFalse(st["links"][0]["in_l3"])


if __name__ == "__main__":
    unittest.main()
