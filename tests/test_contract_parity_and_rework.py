"""Contract parity, L3/L2 check alignment, E8 rework feedback, G1 audit, and Studio proxy timeout tests."""

from __future__ import annotations

from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest

from deliberation.engine import DeliberationEngine
from engine_plugins.registry import get_engine_plugin_registry
from execution_plane.service import (
    ExecutionService,
    _inject_e8_failure_feedback,
)
from orchestrator.deliverable_audit import ENGINE_SELECTION_ALLOWED, audit_deliverable
from orchestrator.engine import OrchestratorEngine
from se_contracts.context import build_output_contract
from se_contracts.deliverable_specs import ENGINE_DELIVERABLE_SPECS, validate_tech_substantive_outputs
from se_contracts.hashing import compute_file_sha256
from se_contracts.level1 import run_level1_checks
from se_contracts.schemas import ArtifactFile, ArtifactManifest, TaskKind, TaskRecord
from studio.server import StudioHTTPServer, _resolve_execution_proxy_timeout

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"


class _DummyLiveAgent:
    id = "producer-tech"
    adapter = "api"
    provider = "magpie"
    model = "dummy-live-model"


class _DummyReviewer:
    id = "reviewer-tech"
    adapter = "api"
    provider = "magpie"
    model = "dummy-reviewer-model"


class _FakeCalls:
    def __init__(self, producer_result: dict) -> None:
        self.producer_result = producer_result
        self.last_model_used = "dummy-live-model"
        self.reviewer_called = False

    def call(self, agent, prompt, ctx):
        if agent.id == "reviewer-tech":
            self.reviewer_called = True
            return {"passed": True, "reason": "ok"}
        return self.producer_result


class ContractParityAndReworkTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _new_orchestrator(self, *, force_mock: bool = True) -> OrchestratorEngine:
        eng = OrchestratorEngine(
            {
                "state_root": str(self.root / "st"),
                "workspace_root": str(self.root / "ws"),
            },
            base_dir=ROOT,
            force_mock=force_mock,
        )
        eng.load_project(FIXTURE)
        return eng

    # ------------------------------------------------------------------
    # 1. SSOT: context required_files must cover every validator entry file
    # ------------------------------------------------------------------
    def test_01_ssot_output_contract_covers_all_validator_entry_files(self) -> None:
        tech_task = TaskRecord(
            task_id="TECH-001",
            title="技术定型与共享契约骨架",
            kind=TaskKind.TECH,
            dev_stage="DEV_STAGE_1",
            role="ROLE_TECH_LEAD",
            writable_paths=["game/"],
        )
        for engine_id, spec in ENGINE_DELIVERABLE_SPECS.items():
            contract = build_output_contract(tech_task, engine_id)
            req_files = set(contract["required_files"])
            for entry_path in spec.required_entry_files:
                self.assertIn(
                    entry_path,
                    req_files,
                    f"{engine_id}: validator requires {entry_path}, missing from output_contract.required_files",
                )
            self.assertTrue(contract["notes"], f"{engine_id}: missing contract notes")

        web_contract = build_output_contract(tech_task, "web-canvas-ts")
        self.assertIn("game/index.html", web_contract["required_files"])
        self.assertIn("game/index.html", web_contract["notes"])

    # ------------------------------------------------------------------
    # 2. L3 live-mode _produce must enforce TECH.SUBSTANTIVE.OUTPUTS
    # ------------------------------------------------------------------
    def test_02_l3_live_produce_blocks_missing_index_html_before_review(self) -> None:
        eng = self._new_orchestrator(force_mock=True)
        sess = eng.get_session(PROJECT)
        bundle = eng._get_bundle(sess)

        # Live producer returns valid TS files + package.json, but omits game/index.html
        fake_payload = {
            "files": [
                {
                    "path": "game/package.json",
                    "content": json.dumps(
                        {
                            "name": "test-game",
                            "scripts": {"build": "node -e \"console.log('ok')\"", "test": "node --test"},
                        }
                    ),
                },
                {"path": "game/tsconfig.json", "content": json.dumps({"compilerOptions": {"strict": True}})},
                {"path": "game/src/main.ts", "content": "// real logic\n" + ("export const x = 1;\n" * 40)},
                {"path": "game/tests/replay.test.mjs", "content": "import test from 'node:test'; test('ok', () => {});\n"},
            ]
        }
        calls = _FakeCalls(fake_payload)
        item = {
            "task_id": "TECH-001",
            "source_task_id": "TECH-001",
            "write_scope": ["game/"],
            "depends_on": [],
            "versions": [],
            "feedback": [],
        }
        group = {"items": {"TECH-001": item}}
        budget = {"per_attempt_call_cap": 40}

        svc = ExecutionService(self.root / "exec_svc")
        artifact = svc._produce(
            sess,
            bundle,
            group,
            item,
            budget,
            agent=_DummyLiveAgent(),
            reviewer=_DummyReviewer(),
            calls=calls,
            review_lock=threading.Lock(),
        )
        l1_check = next(c for c in artifact["checks"] if c["check_id"] == "TECH.L1.v1")
        self.assertEqual(l1_check["result"], "FAIL")
        failed_msgs = " ".join(l1_check["evidence"].get("failed_checks") or [])
        self.assertIn("game/index.html", failed_msgs)
        # Must NOT waste a reviewer LLM call when deterministic L1 fails
        self.assertFalse(calls.reviewer_called)

    def test_03_level1_defaults_to_strict_mode(self) -> None:
        eng = self._new_orchestrator(force_mock=True)
        sess = eng.get_session(PROJECT)
        bundle = eng._get_bundle(sess)
        task = sess.tasks["TECH-001"]

        work = self.root / "strict_default_ws"
        (work / "game" / "src").mkdir(parents=True)
        pkg = work / "game" / "package.json"
        pkg.write_text(json.dumps({"scripts": {"build": "echo ok", "test": "echo ok"}}), encoding="utf-8")
        manifest = ArtifactManifest(
            task_id="TECH-001",
            attempt=1,
            files=[ArtifactFile(path="game/package.json", sha256=compute_file_sha256(pkg))],
        )
        # Calling without is_mock_mode must now run strict real checks by default
        rep = run_level1_checks(sess, bundle, task, manifest, work, ["game/package.json"])
        self.assertFalse(rep.passed)
        by_id = {r.check_id: r for r in rep.check_records}
        self.assertIn("TECH.SUBSTANTIVE.OUTPUTS", by_id)
        self.assertEqual(by_id["TECH.SUBSTANTIVE.OUTPUTS"].result, "FAIL")

    # ------------------------------------------------------------------
    # 3. L2 TECH_REJECTED -> E1 re-dispatch -> L3 feedback carryover
    # ------------------------------------------------------------------
    def test_04_e8_tech_rejected_feedback_propagates_and_clears_stale_approved_chatter(self) -> None:
        old_group = {
            "manifest": {"authorization_id": "auth-old"},
            "authorization_epoch": 1,
            "items": {
                "TECH-001": {
                    "task_id": "TECH-001",
                    "source_task_id": "TECH-001",
                    "state": "APPROVED",
                    "feedback": ["stale v6 reviewer chatter that should NOT drown out E8 failure"],
                    "versions": [{"version": 7}],
                }
            },
            "delivery": {
                "status": "TECH_REJECTED",
                "failure": {
                    "code": "E8_L1_FAILED",
                    "detail": "[TECH-001] TECH-001 缺少 web-canvas-ts 实质入口文件: game/index.html",
                    "evidence": {
                        "failures": ["[TECH-001] TECH-001 缺少 web-canvas-ts 实质入口文件: game/index.html"],
                        "l1": {
                            "TECH-001": {
                                "passed": False,
                                "failed_checks": ["TECH-001 缺少 web-canvas-ts 实质入口文件: game/index.html"],
                            }
                        },
                    },
                },
            },
        }
        new_group = {
            "manifest": {"authorization_id": "auth-new"},
            "items": {
                "TECH-001": {
                    "task_id": "TECH-001",
                    "source_task_id": "TECH-001",
                    "state": "QUEUED",
                    "feedback": [],
                    "versions": [],
                }
            },
        }
        # First check direct injection on old_group (as _import_receipt does)
        updated = _inject_e8_failure_feedback(old_group, old_group["delivery"]["failure"])
        self.assertIn("TECH-001", updated)
        self.assertTrue(any("game/index.html" in fb for fb in old_group["items"]["TECH-001"]["feedback"]))
        self.assertFalse(any("stale v6" in fb for fb in old_group["items"]["TECH-001"]["feedback"]))

        # Next check carryover across E1 re-dispatch (even if old_item still had stale chatter)
        old_group["items"]["TECH-001"]["feedback"] = ["stale v6 reviewer chatter"]
        ExecutionService._apply_rework_carryover(new_group, old_group)
        carried = new_group["items"]["TECH-001"]["feedback"]
        self.assertTrue(any("E8_L1_FAILED" in fb and "game/index.html" in fb for fb in carried), carried)
        self.assertFalse(any("stale v6" in fb for fb in carried), carried)
        self.assertEqual(len(new_group["items"]["TECH-001"]["versions"]), 1)

    # ------------------------------------------------------------------
    # 4. G1 explicit confirmation upgrades auto_builtin_fallback -> E8 audit passes
    # ------------------------------------------------------------------
    def test_05_g1_default_confirm_passes_deliverable_audit(self) -> None:
        eng = self._new_orchestrator(force_mock=True)
        sess_before = eng.get_session(PROJECT)
        # Simulate legacy/auto fallback prior to human G1 confirmation
        sess_before.tech_profile.engine_selection_source = "auto_builtin_fallback"
        eng.store.save_session(sess_before)

        # 本用例的原始意图是「web-canvas-ts 交付物可通过审计」，与当前默认插件无关：
        # 默认插件已是 html5-web，故这里显式请求 web-canvas-ts，避免默认值漂移把断言带偏。
        confirmed = eng.apply_gate_decision(
            PROJECT,
            "G1",
            {"option": "confirm", "engine_plugin_id": "web-canvas-ts"},
        )
        self.assertEqual(confirmed.tech_profile.engine_plugin_id, "web-canvas-ts")
        self.assertIn(confirmed.tech_profile.engine_selection_source, ENGINE_SELECTION_ALLOWED)
        self.assertEqual(confirmed.tech_profile.engine_selection_source, "g1_explicit_request")

        # Build a minimal valid web-canvas-ts deliverable and verify audit_deliverable passes
        work = self.root / "g1_audit_ws"
        (work / "game" / "src").mkdir(parents=True)
        (work / "game" / "package.json").write_text(
            json.dumps({"name": "demo", "scripts": {"build": "node -e \"process.exit(0)\"", "test": "node --test"}}),
            encoding="utf-8",
        )
        (work / "game" / "index.html").write_text(
            "<!doctype html><html><body><canvas id='game'></canvas><script type='module' src='./dist/main.js'></script></body></html>",
            encoding="utf-8",
        )
        (work / "game" / "src" / "main.ts").write_text(
            "// game entry\n" + ("export function tick(dt: number) { return dt; }\n" * 20),
            encoding="utf-8",
        )
        audit = audit_deliverable(confirmed, work)
        self.assertTrue(audit["passed"], audit["errors"])

        # 默认插件配置本身不得被本用例改动：不带 engine_plugin_id 的 G1 仍落到注册中心默认插件。
        default_eng = OrchestratorEngine(
            {
                "state_root": str(self.root / "st_default"),
                "workspace_root": str(self.root / "ws_default"),
            },
            base_dir=ROOT,
            force_mock=True,
        )
        default_eng.load_project(FIXTURE)
        default_sess = default_eng.get_session(PROJECT)
        default_sess.tech_profile.engine_selection_source = "auto_builtin_fallback"
        default_eng.store.save_session(default_sess)
        default_confirmed = default_eng.apply_gate_decision(PROJECT, "G1", {"option": "confirm"})
        registry_default = get_engine_plugin_registry().get_snapshot(probe_env=False).get("default_plugin_id")
        self.assertEqual(default_confirmed.tech_profile.engine_plugin_id, registry_default)
        self.assertEqual(default_confirmed.tech_profile.engine_selection_source, "g1_explicit_request")

    # ------------------------------------------------------------------
    # 5. Studio proxy timeout (240s default for autorun; 504 vs 502)
    # ------------------------------------------------------------------
    def test_06_studio_proxy_timeout_policy_and_504_vs_502(self) -> None:
        class _FakeSrv:
            execution_proxy_timeout = None
            execution_long_proxy_timeout = None

        self.assertEqual(
            _resolve_execution_proxy_timeout(_FakeSrv(), "POST", "/execution/api/projects/p1/execution/autorun"),
            240.0,
        )
        self.assertEqual(
            _resolve_execution_proxy_timeout(_FakeSrv(), "GET", "/execution/api/projects/p1/execution"),
            120.0,
        )

        # Start a slow upstream L3 stub to trigger 504 ERR_EXEC_TIMEOUT
        class _SlowHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0") or 0)
                if length:
                    self.rfile.read(length)
                time.sleep(0.8)
                self.send_response(200)
                self.end_headers()

            def log_message(self, format, *args):
                return

        slow_srv = ThreadingHTTPServer(("127.0.0.1", 0), _SlowHandler)
        slow_thread = threading.Thread(target=slow_srv.serve_forever, daemon=True)
        slow_thread.start()

        d_eng = DeliberationEngine({"state_root": str(self.root / "delib")}, base_dir=ROOT, force_mock=True)
        o_eng = self._new_orchestrator(force_mock=True)
        studio_srv = StudioHTTPServer(
            ("127.0.0.1", 0),
            d_eng,
            o_eng,
            studio_frontend_dir=ROOT / "studio_frontend",
            deliberation_frontend_dir=ROOT / "deliberation_frontend",
            orchestrator_frontend_dir=ROOT / "frontend",
            execution_url=f"http://127.0.0.1:{slow_srv.server_port}",
        )
        studio_srv.execution_long_proxy_timeout = 0.25
        studio_thread = threading.Thread(target=studio_srv.serve_forever, daemon=True)
        studio_thread.start()

        try:
            conn = HTTPConnection("127.0.0.1", studio_srv.server_port, timeout=5)
            conn.request(
                "POST",
                f"/execution/api/projects/{PROJECT}/execution/autorun",
                body=b"{}",
                headers={"Content-Type": "application/json"},
            )
            resp = conn.getresponse()
            body = json.loads(resp.read().decode("utf-8"))
            conn.close()
            self.assertEqual(resp.status, 504)
            self.assertEqual(body.get("error_code"), "ERR_EXEC_TIMEOUT")

            # Now point execution_url to an unused closed port -> must return 502 ERR_EXEC_UNAVAILABLE
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                closed_port = probe.getsockname()[1]
            studio_srv.execution_url = f"http://127.0.0.1:{closed_port}"
            conn2 = HTTPConnection("127.0.0.1", studio_srv.server_port, timeout=5)
            conn2.request("GET", f"/execution/api/projects/{PROJECT}/execution")
            resp2 = conn2.getresponse()
            body2 = json.loads(resp2.read().decode("utf-8"))
            conn2.close()
            self.assertEqual(resp2.status, 502)
            self.assertEqual(body2.get("error_code"), "ERR_EXEC_UNAVAILABLE")
        finally:
            studio_srv.shutdown()
            studio_srv.server_close()
            slow_srv.shutdown()
            slow_srv.server_close()


if __name__ == "__main__":
    unittest.main()
