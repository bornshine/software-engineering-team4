"""Regression tests for mock/release semantics and L3 effective-mode vocabulary.

Covered:
- Mock QA-FINAL reports are never ``passed=true`` / ``release_eligible=true``.
- G4 release rejects mock verification reports with a dedicated error code.
- L3 ``ai_settings()["effective_mode"]`` is ``live`` without ``--mock`` and
  ``mock`` with ``--mock`` (or roster.mode == "mock").
- Studio status aggregates the real per-layer effective modes.
- html5-web NOT_RUN / skipped probes never report ``passed=true``.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.request import urlopen

from deliberation.engine import DeliberationEngine
from deliberation.runtime_config import load_runtime_config
from execution_plane import StandaloneExecutionRuntime
from orchestrator.engine import OrchestratorEngine
from orchestrator.execution_channel import InMemoryExecutionChannel
from se_contracts.schemas import (
    CheckEvidenceRecord,
    Level1Report,
    Level2Report,
    OrchestratorError,
    ProjectState,
    TaskStatus,
)
from studio.server import StudioHTTPServer

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"
NODE = shutil.which("node.exe") or shutil.which("node") or ""


def _l2_config(root: Path, *, test_mode: dict | None = None) -> dict:
    cfg = {
        "state_root": str(root / "state"),
        "workspace_root": str(root / "workspace"),
        "ingest": {"auxiliary_files": "compat"},
        "policy": {"max_attempts": 3, "human_spot_check": []},
        "budget": {"project_cost_cap": 50.0, "project_call_cap": 2000, "per_attempt_call_cap": 40},
        "estimation": {"mode": "baseline", "rework_ratio": 0.5},
    }
    if test_mode is not None:
        cfg["test_mode"] = dict(test_mode)
    return cfg


def _set_roster_mode(runtime: StandaloneExecutionRuntime, mode: str) -> None:
    cur = runtime.ai_settings(PROJECT)
    roster = dict(cur["roster"])
    roster.pop("pool_mode", None)
    roster.pop("effective_mode", None)
    roster["mode"] = mode
    runtime.ai_settings(PROJECT, {"revision": cur["revision"], "roster": roster})


class TestMockReleaseSemantics(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="mock-semantics-")
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # ------------------------------------------------------------------
    # L2: mock QA-FINAL report / G4 release semantics
    # ------------------------------------------------------------------
    def test_force_mock_does_not_enable_release_verification(self) -> None:
        engine = OrchestratorEngine(
            _l2_config(self.root),
            base_dir=ROOT,
            force_mock=True,
            channel=InMemoryExecutionChannel(blob_root=self.root / "blobs"),
integration_owner="orchestrator")
        # --mock must not silently rewrite config into a "test release allowed" state.
        self.assertFalse(bool((engine.config.get("test_mode") or {}).get("all_workers_mock")))
        self.assertFalse(engine._allow_mock_test_verification())

        only_all_workers = OrchestratorEngine(
            _l2_config(self.root / "only", test_mode={"all_workers_mock": True}),
            base_dir=ROOT,
            force_mock=False,
            channel=InMemoryExecutionChannel(blob_root=self.root / "blobs2"),
integration_owner="orchestrator")
        self.assertFalse(only_all_workers._allow_mock_test_verification())

    def test_mock_qa_final_report_is_never_passed_or_release_eligible(self) -> None:
        channel = InMemoryExecutionChannel(blob_root=self.root / "blobs")
        engine = OrchestratorEngine(
            _l2_config(
                self.root,
                test_mode={
                    "all_workers_mock": True,
                    "allow_mock_verification_for_tests": True,
                },
            ),
            base_dir=ROOT,
            force_mock=True,
            channel=channel,
integration_owner="orchestrator")
        engine.load_project(FIXTURE)
        engine.apply_gate_decision(PROJECT, "G1", {"option": "confirm"})
        l1 = Level1Report(passed=True, failed_checks=[], manual_required=[], details={})
        l2 = Level2Report(decision="PASS", reviewer_model="mock-qa", findings=[], notes="ok")
        with patch.object(engine, "_task_satisfied", return_value=True), patch(
            "orchestrator.engine.run_level1_checks", return_value=l1
        ), patch("orchestrator.engine.run_level2_qa", return_value=l2):
            result = engine.run_qa_final(PROJECT)

        report = result["report"]
        self.assertIs(result["passed"], False, result)
        self.assertIs(result["release_eligible"], False, result)
        self.assertIs(report["passed"], False, report)
        self.assertIs(report["release_eligible"], False, report)
        self.assertEqual(report["verification_mode"], "mock", report)
        # mock 调试允许 passed=true，但 mock_mode_not_release_eligible 必须只进入 release_blockers，
        # 永不阻断调试链路、也永不使报告可发布。
        self.assertIn("mock_mode_not_release_eligible", report.get("release_blockers", []), report)
        self.assertNotIn("mock_mode_not_release_eligible", report.get("blocking_reasons", []), report)
        self.assertNotEqual(engine.get_session(PROJECT).project_state, ProjectState.RELEASED)

    def test_g4_rejects_mock_verification_report(self) -> None:
        engine = OrchestratorEngine(
            _l2_config(self.root),
            base_dir=ROOT,
            force_mock=True,
            channel=InMemoryExecutionChannel(blob_root=self.root / "blobs"),
integration_owner="orchestrator")
        sess, _ = engine.load_project(FIXTURE)
        _, head_commit, head_tree, clean = engine._git_head_and_tree(PROJECT)
        self.assertTrue(clean, "fixture workspace should be clean")
        self.assertTrue(head_commit and head_tree, "fixture workspace should have an initial commit")

        sess.project_state = ProjectState.AWAITING_RELEASE
        qa_task = sess.tasks["QA-FINAL"]
        qa_task.state = TaskStatus.SUCCEEDED
        qa_task.last_commit = head_commit
        # Even a legacy/forged report claiming passed + release_eligible must be rejected by G4.
        report = {
            "schema_version": "qa_final_report/v2",
            "project_id": PROJECT,
            "spec_version": sess.spec_version,
            "head_commit": head_commit,
            "head_tree": head_tree,
            "passed": True,
            "release_eligible": True,
            "verification_mode": "mock",
            "l1_report": {"check_records": []},
            "build_smoke": {"result": "PASS", "run_mode": "REAL"},
        }
        sess.qa_final_report_ref = engine.store.write_evidence_json(
            PROJECT, "QA_FINAL_REPORT", "qa_final_mock_gate.json", report
        )
        engine.store.save_session(sess)

        with self.assertRaises(OrchestratorError) as ctx:
            engine.apply_gate_decision(PROJECT, "G4", {"action": "approve_release"})
        self.assertEqual(ctx.exception.code, "ERR_RELEASE_REQUIRES_REAL_VERIFICATION")
        self.assertNotEqual(engine.get_session(PROJECT).project_state, ProjectState.RELEASED)

    # ------------------------------------------------------------------
    # Upstream mock receipts must poison QA-FINAL / G4 even if L2 QA turns live
    # ------------------------------------------------------------------
    def test_upstream_mock_receipts_make_qa_final_mock_even_in_live_l2(self) -> None:
        engine = OrchestratorEngine(
            _l2_config(self.root),
            base_dir=ROOT,
            force_mock=False,
            channel=InMemoryExecutionChannel(blob_root=self.root / "blobs"),
integration_owner="orchestrator")
        self.assertFalse(engine.is_mock_mode())
        sess, _ = engine.load_project(FIXTURE)
        engine.apply_gate_decision(PROJECT, "G1", {"option": "confirm"})
        state = engine._load_e1_e8_state(engine.get_session(PROJECT))
        group_id = next(iter(state["plan"]["groups"]))
        state["dispatched"][group_id] = {
            "group_id": group_id,
            "status": "MILESTONE_ACTIVE",
            "receipt": {"verification_mode": "mock", "verdict": "TECH_ACCEPTED"},
        }
        engine._save_e1_e8_state(PROJECT, state)

        l1 = Level1Report(passed=True, failed_checks=[], manual_required=[], details={})
        l2 = Level2Report(decision="PASS", reviewer_model="real-qa", findings=[], notes="ok")
        bs_rec = CheckEvidenceRecord(
            check_id="INTEG.BUILD.SMOKE.v1", result="PASS", run_mode="REAL", evidence={}
        )
        with patch.object(engine, "_task_satisfied", return_value=True), patch(
            "orchestrator.engine.run_level1_checks", return_value=l1
        ), patch("orchestrator.engine.run_level2_qa", return_value=l2), patch.object(
            engine.workspace_mgr, "run_build_and_smoke", return_value=(True, bs_rec, None)
        ):
            result = engine.run_qa_final(PROJECT)

        report = result["report"]
        self.assertIs(result["passed"], False, result)
        self.assertIs(report["release_eligible"], False, report)
        self.assertEqual(report["verification_mode"], "mock", report)
        self.assertIn(group_id, report["upstream_mock_groups"], report)
        self.assertTrue(
            any(str(r).startswith("upstream_mock_verification:") for r in report["blocking_reasons"]),
            report["blocking_reasons"],
        )

    def test_g4_rejects_release_when_any_group_has_mock_receipt(self) -> None:
        engine = OrchestratorEngine(
            _l2_config(self.root),
            base_dir=ROOT,
            force_mock=False,
            channel=InMemoryExecutionChannel(blob_root=self.root / "blobs"),
integration_owner="orchestrator")
        sess, _ = engine.load_project(FIXTURE)
        engine.apply_gate_decision(PROJECT, "G1", {"option": "confirm"})
        _, head_commit, head_tree, clean = engine._git_head_and_tree(PROJECT)
        self.assertTrue(clean and head_commit and head_tree)

        state = engine._load_e1_e8_state(engine.get_session(PROJECT))
        group_id = next(iter(state["plan"]["groups"]))
        state["dispatched"][group_id] = {
            "group_id": group_id,
            "status": "MILESTONE_ACTIVE",
            "receipt": {"verification_mode": "mock", "verdict": "TECH_ACCEPTED"},
        }
        engine._save_e1_e8_state(PROJECT, state)

        sess = engine.get_session(PROJECT)
        sess.project_state = ProjectState.AWAITING_RELEASE
        qa_task = sess.tasks["QA-FINAL"]
        qa_task.state = TaskStatus.SUCCEEDED
        qa_task.last_commit = head_commit
        # 一份"看起来完美"的 live 报告：仍必须被上游 mock 回执拦下。
        report = {
            "schema_version": "qa_final_report/v2",
            "project_id": PROJECT,
            "spec_version": sess.spec_version,
            "head_commit": head_commit,
            "head_tree": head_tree,
            "passed": True,
            "release_eligible": True,
            "verification_mode": "real",
            "blocking_reasons": [],
            "l1_report": {"check_records": []},
            "build_smoke": {"result": "PASS", "run_mode": "REAL"},
            "l2_report": {"decision": "PASS", "reviewer_model": "real-qa"},
            "deliverable_audit": {"passed": True, "errors": []},
            "engine_selection": {"valid": True, "engine_plugin_id": "html5-web"},
        }
        sess.qa_final_report_ref = engine.store.write_evidence_json(
            PROJECT, "QA_FINAL_REPORT", "qa_final_forged_live.json", report
        )
        engine.store.save_session(sess)

        with self.assertRaises(OrchestratorError) as ctx:
            engine.apply_gate_decision(PROJECT, "G4", {"action": "approve_release"})
        self.assertEqual(ctx.exception.code, "ERR_RELEASE_REQUIRES_REAL_VERIFICATION")
        self.assertIn(group_id, (ctx.exception.details or {}).get("mock_groups", []))
        self.assertNotEqual(engine.get_session(PROJECT).project_state, ProjectState.RELEASED)

    # ------------------------------------------------------------------
    # L3: effective_mode vocabulary
    # ------------------------------------------------------------------
    def test_l3_effective_mode_live_without_mock_and_mock_with_flag(self) -> None:
        live_rt = StandaloneExecutionRuntime(
            {"state_root": str(self.root / "l3_live")}, base_dir=ROOT, force_mock=False
        )
        live_rt.load_handoff(FIXTURE)
        live_settings = live_rt.ai_settings(PROJECT)
        self.assertFalse(live_settings["force_mock"])
        self.assertEqual(live_settings["effective_mode"], "live", live_settings)
        self.assertEqual(live_rt.effective_mode(), "live")

        mock_rt = StandaloneExecutionRuntime(
            {"state_root": str(self.root / "l3_mock")}, base_dir=ROOT, force_mock=True
        )
        mock_rt.load_handoff(FIXTURE)
        mock_settings = mock_rt.ai_settings(PROJECT)
        self.assertTrue(mock_settings["force_mock"])
        self.assertEqual(mock_settings["effective_mode"], "mock", mock_settings)
        self.assertEqual(mock_rt.effective_mode(), "mock")

        # Persisted roster.mode == "mock" must also surface as effective_mode == "mock".
        _set_roster_mode(live_rt, "mock")
        self.assertEqual(live_rt.ai_settings(PROJECT)["effective_mode"], "mock")
        self.assertEqual(live_rt.effective_mode(), "mock")

    # ------------------------------------------------------------------
    # Startup banners must report each layer's real effective mode
    # ------------------------------------------------------------------
    def test_startup_banners_report_real_effective_modes(self) -> None:
        import execution_app
        import studio_app

        self.assertTrue(execution_app.l3_startup_tag("live").startswith("[LIVE]"))
        self.assertTrue(execution_app.l3_startup_tag("mock").startswith("[MOCK]"))
        self.assertTrue(execution_app.l3_startup_tag("mixed").startswith("[MIXED]"))
        # 状态说 live 但进程被 --mock 锁住时，日志必须降级为 MOCK，不能误导为真实模式。
        self.assertTrue(execution_app.l3_startup_tag("live", force_mock=True).startswith("[MOCK]"))

        all_mock = studio_app._startup_mode_lines("mock", "mock", "mock")
        self.assertEqual(all_mock["overall"], "mock", all_mock)
        self.assertEqual(all_mock["l3_tag"], "[MOCK]", all_mock)

        mixed = studio_app._startup_mode_lines("mock", "mock", "live")
        self.assertEqual(mixed["overall"], "mixed", mixed)
        self.assertEqual(mixed["l3_tag"], "[LIVE]", mixed)

        all_live = studio_app._startup_mode_lines("live", "live", "live")
        self.assertEqual(all_live["overall"], "live", all_live)
        self.assertEqual(all_live["l3_tag"], "[LIVE]", all_live)

        locked = studio_app._startup_mode_lines("mock", "mock", "live", l3_force_mock=True)
        self.assertEqual(locked["overall"], "mock", locked)
        self.assertEqual(locked["l3_tag"], "[MOCK]", locked)

    # ------------------------------------------------------------------
    # Studio: three-layer mode aggregation uses real L3 effective mode
    # ------------------------------------------------------------------
    def test_studio_status_aggregates_l3_roster_mode(self) -> None:
        d_cfg = load_runtime_config(Path("deliberation_runtime.yaml"), ROOT)
        d_cfg["state_root"] = str(self.root / "d_state")
        d_cfg["memory_root"] = str(self.root / "d_state" / "memory")
        d_cfg["handoff_root"] = str(self.root / "handoff")
        d_eng = DeliberationEngine(d_cfg, base_dir=ROOT, force_mock=True)
        o_eng = OrchestratorEngine(
            {
                "state_root": str(self.root / "o_state"),
                "workspace_root": str(self.root / "o_ws"),
                "test_mode": {"all_workers_mock": True},
            },
            base_dir=ROOT,
            force_mock=True,
integration_owner="orchestrator")
        exec_rt = StandaloneExecutionRuntime(
            {"state_root": str(self.root / "l3_state")}, base_dir=ROOT, force_mock=False
        )
        exec_rt.load_handoff(FIXTURE)
        srv = StudioHTTPServer(
            ("127.0.0.1", 0),
            d_eng,
            o_eng,
            studio_frontend_dir=ROOT / "studio_frontend",
            deliberation_frontend_dir=ROOT / "deliberation_frontend",
            orchestrator_frontend_dir=ROOT / "frontend",
            execution_runtime=exec_rt,
        )
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{srv.server_port}"
            with urlopen(f"{base}/api/studio/status", timeout=15) as resp:
                status = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(status["mode"], "mixed", status)
            self.assertIs(status["execution_mock"], False, status)
            self.assertEqual(status["execution_mode"], "live", status)
            self.assertEqual(status["deliberation_mode"], "mock", status)
            self.assertEqual(status["orchestrator_mode"], "mock", status)

            _set_roster_mode(exec_rt, "mock")
            with urlopen(f"{base}/api/studio/status", timeout=15) as resp:
                status_mock = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(status_mock["mode"], "mock", status_mock)
            self.assertIs(status_mock["execution_mock"], True, status_mock)
            self.assertEqual(status_mock["execution_mode"], "mock", status_mock)
        finally:
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=5)

    # ------------------------------------------------------------------
    # html5-web plugin: NOT_RUN / skipped never reports passed=true
    # ------------------------------------------------------------------
    @unittest.skipUnless(NODE, "需要本机 Node.js 才能执行 html5-web 工具脚本")
    def test_html5_not_run_and_skipped_never_report_passed_true(self) -> None:
        plugin_path = ROOT / "plugins" / "engines" / "html5-web" / "plugin.py"
        spec = importlib.util.spec_from_file_location("html5_web_plugin_under_test", plugin_path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        game = self.root / "game"
        (game / "tools").mkdir(parents=True)
        for rel in (
            "game/tools/perf_probe.mjs",
            "game/tools/save_load_check.mjs",
            "game/tools/render_preview.mjs",
        ):
            (self.root / rel).write_text(mod.TOOL_FILES[rel], encoding="utf-8")

        def run(*args: str) -> dict:
            proc = subprocess.run(
                [NODE, *args],
                cwd=str(game),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, (proc.stdout or "") + (proc.stderr or ""))
            return json.loads(proc.stdout.strip().splitlines()[-1])

        perf = run("tools/perf_probe.mjs", "--fps", "60", "--seconds", "1")
        self.assertIs(perf.get("passed"), False, perf)
        self.assertEqual(perf.get("result"), "NOT_RUN", perf)
        self.assertEqual(perf.get("run_mode"), "NONE", perf)
        self.assertIs(perf.get("unsupported"), True, perf)

        save_load = run("tools/save_load_check.mjs")
        self.assertIs(save_load.get("passed"), False, save_load)
        self.assertEqual(save_load.get("result"), "NOT_RUN", save_load)
        self.assertEqual(save_load.get("run_mode"), "NONE", save_load)
        self.assertIs(save_load.get("unsupported"), True, save_load)

        preview = run("tools/render_preview.mjs")
        self.assertIs(preview.get("passed"), False, preview)
        self.assertIs(preview.get("skipped"), True, preview)
        self.assertEqual(preview.get("result"), "NOT_RUN", preview)


if __name__ == "__main__":
    unittest.main()
