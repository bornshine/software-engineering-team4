from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Dict, Tuple
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from deliberation.engine import DeliberationEngine
from deliberation.runtime_config import load_runtime_config
from orchestrator.engine import OrchestratorEngine
from orchestrator.server import discover_fixtures
from studio.server import StudioHTTPServer

REPO_ROOT = Path(__file__).resolve().parent.parent


def _http_req(
    url: str,
    *,
    method: str = "GET",
    payload: Dict[str, Any] | None = None,
) -> Tuple[int, bytes, str]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=15) as resp:
            return resp.status, resp.read(), resp.headers.get("Content-Type", "")
    except HTTPError as exc:
        return exc.code, exc.read(), exc.headers.get("Content-Type", "")


def _http_json(url: str, *, method: str = "GET", payload: Dict[str, Any] | None = None) -> Tuple[int, Dict[str, Any]]:
    status, raw, _ = _http_req(url, method=method, payload=payload)
    return status, json.loads(raw.decode("utf-8"))


def _wait_control_job(base_url: str, project_id: str, job: Dict[str, Any], *, timeout: float = 90.0) -> Dict[str, Any]:
    """Poll an async control job until it leaves PENDING/RUNNING."""
    deadline = time.time() + timeout
    while job.get("status") in ("PENDING", "RUNNING"):
        if time.time() > deadline:
            raise AssertionError(f"control job {job.get('job_id')} did not finish: {job}")
        time.sleep(0.05)
        code, job = _http_json(f"{base_url}/orchestrator/api/projects/{project_id}/control-jobs/{job['job_id']}")
        if code != 200:
            raise AssertionError(f"GET control job failed: {code} {job}")
    return job


class TestUnifiedStudio(unittest.TestCase):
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
        self.srv = StudioHTTPServer(
            ("127.0.0.1", 0),
            self.d_engine,
            self.o_engine,
            studio_frontend_dir=REPO_ROOT / "studio_frontend",
            deliberation_frontend_dir=REPO_ROOT / "deliberation_frontend",
            orchestrator_frontend_dir=REPO_ROOT / "frontend",
        )
        self.port = self.srv.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.thread.join(timeout=5)
        self._tmp.cleanup()

    def test_s1_static_shells_and_mounted_frontends(self) -> None:
        for path, needle in [
            ("/", "全链路工作台"),
            ("/styles.css", ".studio-bar"),
            ("/app.js", "/api/studio/status"),
            ("/deliberation/", "游戏策划牌桌"),
            ("/deliberation/styles.css", "--gold"),
            ("/deliberation/app.js", "btn-push-to-orch"),
            ("/orchestrator/", "第二层编排工程台"),
            ("/orchestrator/styles.css", "--gold"),
            ("/orchestrator/app.js", "cr-push-delib"),
            ("/orchestrator/execution.js", "executionBoard"),
        ]:
            code, raw, _ = _http_req(f"{self.base}{path}")
            self.assertEqual(code, 200, f"GET {path} failed with {code}")
            self.assertIn(needle, raw.decode("utf-8"), f"Missing expected content in {path}")

    def test_s2_full_l1_to_l2_handoff_and_cr_delta_roundtrip(self) -> None:
        pid = "linked-demo"

        # 1. Step 0 创建项目（经 /deliberation/api/... 挂载路径）
        code, res = _http_json(
            f"{self.base}/deliberation/api/projects",
            method="POST",
            payload={
                "project_id": pid,
                "project_name": "双层联调演示",
                "input_mode": "form",
                "seed_idea": "水墨风格地城探索，利用灯油亮度换取视野与机关触发权",
                "negatives": ["禁3D写实"],
                "scope_tier": "indie_stylized_2d",
                "lead_pillars": ["narrative", "gameplay"],
                "ideation_mode": "diverge",
            },
        )
        self.assertEqual(code, 200, res)

        # 2. Step 1 锁定两个主导支柱
        for _ in range(2):
            sess = res["session"]
            ps = sess["pillar_states"][sess["active_pillar_index"]]
            pick_card = next(c for c in ps["cards"] if not c["destroyed_by_guard"])
            code, res = _http_json(
                f"{self.base}/deliberation/api/projects/{pid}/step1/tray/add",
                method="POST",
                payload={"card_id": pick_card["card_id"]},
            )
            self.assertEqual(code, 200, res)
            code, res = _http_json(
                f"{self.base}/deliberation/api/projects/{pid}/step1/tray/commit",
                method="POST",
                payload={"card_ids": [pick_card["card_id"]]},
            )
            self.assertEqual(code, 200, res)

        # 3. Step 2 处理堆 A / 堆 B 并合稿锁定
        step2 = res["session"]["step2"]
        for item in step2["pile_a_proposals"]:
            code, res = _http_json(
                f"{self.base}/deliberation/api/projects/{pid}/step2/pile-a",
                method="POST",
                payload={"proposal_id": item["proposal_id"], "action": "ACCEPT"},
            )
            self.assertEqual(code, 200, res)
        for conflict in res["session"]["step2"]["pile_b_conflicts"]:
            code, res = _http_json(
                f"{self.base}/deliberation/api/projects/{pid}/step2/pile-b",
                method="POST",
                payload={"conflict_id": conflict["conflict_id"], "preferred_exit": "COMPROMISE_THIRD_WAY"},
            )
            self.assertEqual(code, 200, res)
        code, res = _http_json(f"{self.base}/deliberation/api/projects/{pid}/step2/merge", method="POST", payload={})
        self.assertEqual(code, 200, res)

        # 4. Step 3 填肉 + Step 4 审计 + Step 5 定稿冻结
        code, res = _http_json(f"{self.base}/deliberation/api/projects/{pid}/step3/fill", method="POST", payload={})
        self.assertEqual(code, 200, res)
        code, res = _http_json(f"{self.base}/deliberation/api/projects/{pid}/step4/audit", method="POST", payload={})
        self.assertEqual(code, 200, res)
        code, frozen = _http_json(
            f"{self.base}/deliberation/api/projects/{pid}/step5/freeze",
            method="POST",
            payload={"approved_by": "human_director", "note": "v1.0.0 定稿"},
        )
        self.assertEqual(code, 200, frozen)
        self.assertEqual(frozen["session"]["stage"], "FROZEN")
        self.assertEqual(frozen["session"]["spec_version"], "v1.0.0")

        # 校验 Studio 状态应标记为 READY_TO_PUSH，且 Layer 2 fixtures 自动发现该讨论层产出
        code, st = _http_json(f"{self.base}/api/studio/status")
        self.assertEqual(code, 200)
        self.assertEqual(st.get("mode"), "mock", st)
        self.assertTrue(st.get("deliberation_mock"), st)
        self.assertTrue(st.get("orchestrator_mock"), st)
        link = next(x for x in st["links"] if x["project_id"] == pid)
        self.assertEqual(link["sync_status"], "READY_TO_PUSH")
        discovered = discover_fixtures(REPO_ROOT, handoff_root=self.tmp_root / "handoff")
        self.assertTrue(any(d["project_id"] == pid and d["source"] == "deliberation" for d in discovered))

        # 5. 一键送入第二层编排（L1 -> L2）
        code, pushed = _http_json(
            f"{self.base}/api/studio/handoff-to-orchestrator",
            method="POST",
            payload={"project_id": pid},
        )
        self.assertEqual(code, 200, pushed)
        self.assertEqual(pushed["load_mode"], "NEW")
        self.assertEqual(pushed["project_id"], pid)
        self.assertEqual(pushed["spec_version"], "v1.0.0")

        # 校验 Layer 2 API 能查询到该项目，且 Studio 状态转为 ALIGNED
        code, o_sess = _http_json(f"{self.base}/orchestrator/api/projects/{pid}/session")
        self.assertEqual(code, 200, o_sess)
        self.assertEqual(o_sess["session"]["project_state"], "AWAITING_TECH_CONFIRM")
        code, st = _http_json(f"{self.base}/api/studio/status")
        link = next(x for x in st["links"] if x["project_id"] == pid)
        self.assertEqual(link["sync_status"], "ALIGNED")

        # 确认 G1 并派发首组 E1（BOOTSTRAP TECH-001）
        code, _ = _http_json(
            f"{self.base}/orchestrator/api/projects/{pid}/gates/G1/decision",
            method="POST",
            payload={"option": "APPROVE_TECH_PROFILE", "note": "ok"},
        )
        self.assertEqual(code, 200)
        code, disp_job = _http_json(
            f"{self.base}/orchestrator/api/projects/{pid}/execution/dispatch", method="POST", payload={}
        )
        self.assertEqual(code, 202, disp_job)
        self.assertEqual(disp_job.get("status"), "PENDING", disp_job)
        self.assertIn("job_id", disp_job)
        disp_job = _wait_control_job(self.base, pid, disp_job)
        self.assertEqual(disp_job.get("status"), "SUCCEEDED", disp_job)
        disp = disp_job.get("result") or {}
        self.assertIn("TG-BOOTSTRAP-TECH", disp["dispatched_groups"])

        # 6. 反向回流：从第二层发起 CR 并自动触发第一层 Tier A Delta RFC（L2 -> L1）
        req_ids = [tid for tid in o_sess["session"]["tasks"].keys() if tid.startswith("SYS-")]
        self.assertTrue(req_ids)
        target_req = req_ids[0]
        code, cr_res = _http_json(
            f"{self.base}/api/studio/cr-to-deliberation",
            method="POST",
            payload={
                "project_id": pid,
                "trigger_source": "playtest_feedback",
                "impacted_req_ids": [target_req],
                "problem_statement": "测试反馈阈值偏高",
                "requested_delta": "将核心触发阈值下调 15%",
                "delta_tier": "TIER_A_LOCAL_TUNING",
                "auto_submit": True,
            },
        )
        self.assertEqual(code, 200, cr_res)
        self.assertTrue(cr_res["has_deliberation_snapshot"])
        self.assertTrue(cr_res["submitted"])
        self.assertEqual(cr_res["deliberation_session"]["spec_version"], "v1.1.0")

        # 7. 在第一层确认定稿 v1.1.0 -> Studio 变为 UPGRADE_AVAILABLE -> 再次推送至第二层触发 DELTA_UPGRADE
        code, frozen_v2 = _http_json(
            f"{self.base}/deliberation/api/projects/{pid}/step5/freeze",
            method="POST",
            payload={"approved_by": "human_director", "note": "v1.1.0 升版定稿"},
        )
        self.assertEqual(code, 200, frozen_v2)
        self.assertEqual(frozen_v2["session"]["spec_version"], "v1.1.0")

        code, st = _http_json(f"{self.base}/api/studio/status")
        link = next(x for x in st["links"] if x["project_id"] == pid)
        self.assertEqual(link["sync_status"], "UPGRADE_AVAILABLE")

        code, upgraded = _http_json(
            f"{self.base}/api/studio/handoff-to-orchestrator",
            method="POST",
            payload={"project_id": pid},
        )
        self.assertEqual(code, 200, upgraded)
        self.assertEqual(upgraded["load_mode"], "UPGRADE")
        self.assertEqual(upgraded["spec_version"], "v1.1.0")

        code, st = _http_json(f"{self.base}/api/studio/status")
        link = next(x for x in st["links"] if x["project_id"] == pid)
        self.assertEqual(link["sync_status"], "ALIGNED")

    def test_s3_decoupled_qa_registry_only(self) -> None:
        # v6.1: Studio 向 L1 模型配置页注入的是 L2 复合注册表——只包含两个编排侧
        # 角色（独立 QA 验收官 + DAG 架构师），仍不包含任何 L3 生产工种 Worker；
        # QA 仍保留独立的 qa_registry（供 /api/settings/qa-model 使用）。
        self.assertIs(self.d_engine._orch_registry, self.o_engine.orchestrator_registry)
        self.assertIs(self.o_engine.orchestrator_registry.qa_registry, self.o_engine.qa_registry)
        self.assertIs(self.o_engine.orchestrator_registry.arch_registry, self.o_engine.arch_registry)
        code, snap = _http_json(f"{self.base}/deliberation/api/settings/orchestrator-workers")
        self.assertEqual(code, 200, snap)
        self.assertEqual(snap["layer"], "orchestrator")
        self.assertEqual(
            sorted(snap["roles"].keys()), ["ROLE_DAG_ARCHITECT", "ROLE_QA_INTEG"]
        )
        self.assertTrue(snap["force_mock"])


if __name__ == "__main__":
    unittest.main()
