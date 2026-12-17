"""真实模式契约测试：默认（无 --mock）必须 live，显式 --mock 必须 mock 且不可发布。

通过真实构造 L1/L2/L3 引擎、Studio 状态接口与 mock QA-FINAL 流程读取实际返回值，
不对核心逻辑做 monkeypatch。
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.request import urlopen

from deliberation.engine import DeliberationEngine
from deliberation.runtime_config import load_runtime_config
from execution_plane.server import StandaloneExecutionRuntime
from orchestrator.engine import OrchestratorEngine
from se_contracts.schemas import ProjectState, TaskKind, TaskStatus
from se_contracts.scenario_runner import author_scenarios_for_sys
from se_contracts.handoff import load_handoff_bundle
from studio.server import StudioHTTPServer

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"


def _make_deliberation_engine(tmp: Path, *, force_mock: bool) -> DeliberationEngine:
    cfg = load_runtime_config(ROOT / "deliberation_runtime.yaml", ROOT)
    tag = "mock" if force_mock else "live"
    cfg.update(
        state_root=str(tmp / f"delib_{tag}"),
        memory_root=str(tmp / f"delib_{tag}" / "memory"),
        handoff_root=str(tmp / f"handoff_{tag}"),
        orchestrator_state_root=str(tmp / f"orch_{tag}"),
    )
    return DeliberationEngine(cfg, base_dir=ROOT, force_mock=force_mock)


def _make_orchestrator_engine(tmp: Path, *, force_mock: bool) -> OrchestratorEngine:
    tag = "mock" if force_mock else "live"
    cfg = {
        "state_root": str(tmp / f"orch_{tag}"),
        "workspace_root": str(tmp / f"ws_{tag}"),
        "qa_verifier": {"mode": "api", "vision": True, "timeout_sec": 60},
        "policy": {"max_attempts": 3, "human_spot_check": [], "oversized_task_hours": 16},
        "budget": {"project_cost_cap": 50.0, "project_call_cap": 2000, "per_attempt_call_cap": 40},
        "test_mode": {"all_workers_mock": False},
    }
    return OrchestratorEngine(cfg, base_dir=ROOT, force_mock=force_mock, integration_owner="orchestrator")


def _make_execution_runtime(tmp: Path, *, force_mock: bool) -> StandaloneExecutionRuntime:
    tag = "mock" if force_mock else "live"
    return StandaloneExecutionRuntime(
        {"state_root": str(tmp / f"l3_{tag}")},
        base_dir=ROOT,
        force_mock=force_mock,
    )


def _studio_status(tmp: Path, *, d_mock: bool, o_mock: bool, l3_mock: bool) -> dict:
    d_eng = _make_deliberation_engine(tmp, force_mock=d_mock)
    o_eng = _make_orchestrator_engine(tmp, force_mock=o_mock)
    rt = _make_execution_runtime(tmp, force_mock=l3_mock)
    srv = StudioHTTPServer(
        ("127.0.0.1", 0),
        d_eng,
        o_eng,
        studio_frontend_dir=ROOT / "studio_frontend",
        deliberation_frontend_dir=ROOT / "deliberation_frontend",
        orchestrator_frontend_dir=ROOT / "frontend",
        execution_runtime=rt,
    )
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        with urlopen(f"http://127.0.0.1:{srv.server_port}/api/studio/status", timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)


def _make_mock_qa_engine(tmp: Path) -> tuple[OrchestratorEngine, str]:
    cfg = {
        "state_root": str(tmp / "qa_state"),
        "workspace_root": str(tmp / "qa_ws"),
        "qa_verifier": {"mode": "api", "vision": True, "timeout_sec": 60},
        "policy": {"max_attempts": 3, "human_spot_check": [], "oversized_task_hours": 16},
        "budget": {"project_cost_cap": 50.0, "project_call_cap": 2000, "per_attempt_call_cap": 40},
    }
    engine = OrchestratorEngine(cfg, base_dir=ROOT, force_mock=True, integration_owner="orchestrator")
    sess, _mode = engine.load_project(FIXTURE)
    pid = sess.project_id
    engine.apply_gate_decision(pid, "G1", {"option": "confirm"})
    sess = engine.get_session(pid)
    bundle = engine._get_bundle(sess)
    ws = engine.workspace_mgr.main_workspace(pid)
    game = ws / "game"
    (game / "src").mkdir(parents=True, exist_ok=True)
    for task in sess.tasks.values():
        if task.kind != TaskKind.SYS or not task.req_id:
            continue
        sys_item = next(d for d in bundle.system_requirements.stage_deliverables if d.req_id == task.req_id)
        _specs, sc_rels = author_scenarios_for_sys(
            bundle,
            sys_item,
            sess.state_events,
            ws,
            is_mock_mode=True,
            qa_config=engine.qa_registry.get_qa_spec(),
        )
        task.scenario_paths = sc_rels
        sys_dir = game / "src" / "systems" / task.req_id.lower()
        sys_dir.mkdir(parents=True, exist_ok=True)
        (sys_dir / f"{task.req_id.lower()}_system.json").write_text(
            json.dumps(
                {
                    "req_id": task.req_id,
                    "inputs": [],
                    "states": [s.id for s in sess.state_events.states],
                    "events": [e.id for e in sess.state_events.events],
                }
            ),
            encoding="utf-8",
        )
    (game / "index.html").write_text(
        "<!doctype html><html><body><script type='module' src='./src/main.js'></script></body></html>\n",
        encoding="utf-8",
    )
    (game / "src" / "main.js").write_text(
        "// real entry for real-mode contract test\n" + ("export const tick = () => 1;\n" * 40),
        encoding="utf-8",
    )
    (game / "package.json").write_text(
        json.dumps(
            {
                "name": pid,
                "type": "module",
                "scripts": {
                    "build": "node -e \"console.log('ok')\"",
                    "test": "node -e \"console.log('ok')\"",
                },
            }
        ),
        encoding="utf-8",
    )
    git = engine.workspace_mgr.git_for(pid)
    ok_add, err_add = git._run_git(["add", "-A"])
    assert ok_add, err_add
    ok_commit, err_commit = git._run_git(["commit", "-m", "real mode contract fixture"])
    assert ok_commit, err_commit
    for tid, task in sess.tasks.items():
        if tid != "QA-FINAL":
            task.state = TaskStatus.SUCCEEDED
    sess.project_state = ProjectState.RUNNING
    engine.store.save_session(sess)
    return engine, pid


class TestRealModeContract(unittest.TestCase):
    def test_layer_default_is_live_and_explicit_mock_is_mock(self) -> None:
        with tempfile.TemporaryDirectory(prefix="real_mode_contract_") as tmp:
            root = Path(tmp)

            # L1：默认无 --mock -> live；显式 --mock -> mock。
            d_live = _make_deliberation_engine(root, force_mock=False)
            self.assertFalse(d_live.is_mock_mode())
            self.assertEqual(d_live.get_meta()["mode"], "live")
            self.assertEqual(d_live.get_agent_settings()["mode"], "live")
            d_mock = _make_deliberation_engine(root, force_mock=True)
            self.assertTrue(d_mock.is_mock_mode())
            self.assertEqual(d_mock.get_meta()["mode"], "mock")
            self.assertEqual(d_mock.get_agent_settings()["mode"], "mock")

            # L2：默认 QA 为 api -> live；显式 --mock -> mock。
            o_live = _make_orchestrator_engine(root, force_mock=False)
            self.assertFalse(o_live.is_mock_mode())
            self.assertEqual(o_live.qa_registry.get_qa_spec()["mode"], "api")
            o_mock = _make_orchestrator_engine(root, force_mock=True)
            self.assertTrue(o_mock.is_mock_mode())
            self.assertEqual(o_mock.qa_registry.get_qa_spec()["mode"], "mock")

            # L3：默认 force_mock=False，显式 --mock -> force_mock=True 且 effective_mode=mock。
            rt_live = _make_execution_runtime(root, force_mock=False)
            self.assertFalse(rt_live.service.force_mock)
            rt_live.load_handoff(FIXTURE)
            ai_live = rt_live.ai_settings("xiyou-nverguo")
            self.assertIs(ai_live["force_mock"], False, ai_live)
            self.assertEqual(
                ai_live.get("effective_mode"),
                "live",
                f"无 --mock 时 L3 effective_mode 必须为 live（当前: {ai_live}）",
            )

            rt_mock = _make_execution_runtime(root, force_mock=True)
            self.assertTrue(rt_mock.service.force_mock)
            rt_mock.load_handoff(FIXTURE)
            ai_mock = rt_mock.ai_settings("xiyou-nverguo")
            self.assertIs(ai_mock["force_mock"], True, ai_mock)
            self.assertEqual(ai_mock.get("effective_mode"), "mock", ai_mock)

    def test_studio_status_reports_live_mock_and_mixed_explicitly(self) -> None:
        with tempfile.TemporaryDirectory(prefix="real_mode_status_") as tmp:
            root = Path(tmp)
            st_live = _studio_status(root / "live", d_mock=False, o_mock=False, l3_mock=False)
            self.assertEqual(st_live.get("mode"), "live", st_live)
            self.assertIs(st_live.get("deliberation_mock"), False, st_live)
            self.assertIs(st_live.get("orchestrator_mock"), False, st_live)
            self.assertIs(st_live.get("execution_mock"), False, st_live)

            st_mock = _studio_status(root / "mock", d_mock=True, o_mock=True, l3_mock=True)
            self.assertEqual(st_mock.get("mode"), "mock", st_mock)
            self.assertIs(st_mock.get("deliberation_mock"), True, st_mock)
            self.assertIs(st_mock.get("orchestrator_mock"), True, st_mock)
            self.assertIs(st_mock.get("execution_mock"), True, st_mock)

            st_mixed = _studio_status(root / "mixed", d_mock=True, o_mock=False, l3_mock=False)
            self.assertEqual(st_mixed.get("mode"), "mixed", st_mixed)
            self.assertIs(st_mixed.get("deliberation_mock"), True, st_mixed)
            self.assertIs(st_mixed.get("orchestrator_mock"), False, st_mixed)
            self.assertIs(st_mixed.get("execution_mock"), False, st_mixed)

    def test_mock_mode_qa_report_is_not_release_eligible(self) -> None:
        with tempfile.TemporaryDirectory(prefix="real_mode_qafinal_") as tmp:
            engine, pid = _make_mock_qa_engine(Path(tmp))
            self.assertTrue(engine.is_mock_mode())
            res = engine.run_qa_final(pid)
            report = res["report"]
            self.assertEqual(report.get("verification_mode"), "mock", report)
            self.assertIs(res.get("passed"), False, res)
            self.assertIs(report.get("passed"), False, report)
            self.assertIs(report.get("release_eligible"), False, report)
            self.assertTrue(report.get("blocking_reasons"), report)
            with self.assertRaises(Exception):
                engine.apply_gate_decision(pid, "G4", {"action": "approve_release"})
            self.assertNotEqual(engine.get_session(pid).project_state, ProjectState.RELEASED)


if __name__ == "__main__":
    unittest.main()
