"""Regression tests for fixer2 systemic anti-fake-green repairs."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from deliberation.adapters.base import AdapterRegistry
from deliberation.schemas import DeliberationSession
from deliberation.state_store import DeliberationStateStore
from engine_plugins.registry import get_engine_plugin_registry
from execution_plane import Calls, Model
from orchestrator.engine import OrchestratorEngine
from orchestrator.execution_channel import InMemoryExecutionChannel
from orchestrator.verifier.level2_qa import run_level2_qa, should_require_spot_check
from se_contracts.budget import BudgetGuard
from se_contracts.handoff import load_handoff_bundle
from se_contracts.level1 import run_level1_checks
from se_contracts.scenario_runner import find_tautological_scenarios, validate_scenarios
from se_contracts.schemas import (
    HandoffBundle,
    Level1Report,
    OrchestratorError,
    ScenarioExpect,
    ScenarioSpec,
    ScenarioStep,
    TaskKind,
    TaskRecord,
    TaskStatus,
    DecisionKind,
    ArtifactManifest,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"


class TestFixerCoreFixes(unittest.TestCase):
    def test_cli_mock_overrides_persisted_live_settings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = Path(tmp) / "_runtime_settings.json"
            settings.write_text(json.dumps({"force_mock": False, "agents": {}}), encoding="utf-8")
            reg = AdapterRegistry({}, force_mock=True, settings_path=settings)
            self.assertTrue(reg.force_mock)
            # 未显式 --mock 时仍尊重持久化设置
            reg2 = AdapterRegistry({}, force_mock=False, settings_path=settings)
            self.assertFalse(reg2.force_mock)

    def test_l1_append_event_persists_seq_atomically(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = DeliberationStateStore(Path(tmp) / "state", Path(tmp) / "mem")
            session = DeliberationSession(project_id="p1")
            ev1 = store.append_event(session, "E1")
            self.assertEqual(ev1["seq"], 1)
            # 模拟崩溃/旧 session 未落盘：重新加载必须拿到 seq=1，再追加应为 2 而非重复 1
            reloaded = store.load_session("p1")
            self.assertIsNotNone(reloaded)
            self.assertEqual(reloaded.last_event_seq, 1)
            ev2 = store.append_event(reloaded, "E2")
            self.assertEqual(ev2["seq"], 2)
            # 即使内存 last_event_seq 回退，也从事件日志最大 seq 推导
            stale = DeliberationSession(project_id="p1", last_event_seq=0)
            ev3 = store.append_event(stale, "E3")
            self.assertEqual(ev3["seq"], 3)

    def test_l2_emit_seq_unique_after_reload_and_stale_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ch = InMemoryExecutionChannel(blob_root=Path(tmp) / "blobs")
            cfg = {
                "state_root": str(Path(tmp) / "state"),
                "workspace_root": str(Path(tmp) / "ws"),
                "policy": {"max_attempts": 3, "human_spot_check": []},
                "test_mode": {"all_workers_mock": True, "allow_mock_verification_for_tests": True},
            }
            engine = OrchestratorEngine(cfg, base_dir=ROOT, force_mock=True, channel=ch, integration_owner="orchestrator")
            engine.load_project(FIXTURE)
            session = engine.get_session(PROJECT)
            base_seq = int(session.last_event_seq)
            engine._emit(session, "TEST_ONE")
            self.assertEqual(session.last_event_seq, base_seq + 1)
            reloaded = engine.store.load_session(PROJECT)
            self.assertEqual(reloaded.last_event_seq, base_seq + 1)
            engine._emit(reloaded, "TEST_TWO")
            self.assertEqual(reloaded.last_event_seq, base_seq + 2)
            stale = engine.store.load_session(PROJECT)
            stale.last_event_seq = 0
            ev = engine.store.append_event(stale, "TEST_THREE")
            self.assertEqual(ev["seq"], base_seq + 3)
            seqs = [e["seq"] for e in engine.store.read_events(PROJECT)]
            self.assertEqual(len(seqs), len(set(seqs)))
            self.assertEqual(seqs[-3:], [base_seq + 1, base_seq + 2, base_seq + 3])

    def test_should_require_spot_check_reads_qa_verifier(self) -> None:
        self.assertTrue(should_require_spot_check(TaskKind.AUD, {"policy": {"human_spot_check": ["AUD"]}}))
        # qa_verifier.vision=false -> ART 自动抽检
        self.assertTrue(
            should_require_spot_check(
                TaskKind.ART, {"qa_verifier": {"vision": False}, "policy": {"human_spot_check": ["AUD"]}}
            )
        )
        # 正确读取 qa_verifier.vision=true -> ART 不额外抽检
        self.assertFalse(
            should_require_spot_check(
                TaskKind.ART, {"qa_verifier": {"vision": True}, "policy": {"human_spot_check": ["AUD"]}}
            )
        )

    def test_activate_milestone_blocks_pending_spot_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ch = InMemoryExecutionChannel(blob_root=Path(tmp) / "blobs")
            cfg = {
                "state_root": str(Path(tmp) / "state"),
                "workspace_root": str(Path(tmp) / "ws"),
                "policy": {"max_attempts": 3, "human_spot_check": ["AUD"]},
                "test_mode": {"all_workers_mock": True, "allow_mock_verification_for_tests": True},
            }
            engine = OrchestratorEngine(cfg, base_dir=ROOT, force_mock=True, channel=ch, integration_owner="orchestrator")
            engine.load_project(FIXTURE)
            engine.apply_gate_decision(PROJECT, "G1", {})
            session = engine.get_session(PROJECT)
            bundle = engine._get_bundle(session)
            state = engine._load_e1_e8_state(session, bundle)
            # 找一个含 AUD 任务的执行组，并伪造 TECH_ACCEPTED + SPOT_CHECK 挂起状态
            target_gid = None
            for gid, grp in state["plan"]["groups"].items():
                if any(session.tasks[t].kind == TaskKind.AUD for t in grp["task_ids"] if t in session.tasks):
                    target_gid = gid
                    break
            self.assertIsNotNone(target_gid)
            grp = state["plan"]["groups"][target_gid]
            aud_tid = next(t for t in grp["task_ids"] if session.tasks[t].kind == TaskKind.AUD)
            state["dispatched"][target_gid] = {
                "group_id": target_gid,
                "status": "TECH_ACCEPTED",
                "receipt": {"verification_mode": "real", "candidate_commit": "x", "integration_base": "y"},
                "task_ids": grp["task_ids"],
            }
            session.tasks[aud_tid].state = TaskStatus.WAITING_DECISION
            session.tasks[aud_tid].decision_kind = DecisionKind.SPOT_CHECK
            engine.store.save_session(session)
            engine._save_e1_e8_state(PROJECT, state)
            with self.assertRaises(OrchestratorError) as ctx:
                engine.activate_milestone(PROJECT, target_gid)
            self.assertEqual(ctx.exception.code, "ERR_GATE_NOT_READY")
            self.assertIn("抽检", ctx.exception.message)

    def test_l2_qa_api_rejects_empty_findings_or_missing_decision(self) -> None:
        class _Resp:
            def __init__(self, content: str):
                self._body = json.dumps({"choices": [{"message": {"content": content}}]}).encode()

            def read(self, size):
                chunk, self._body = self._body[:size], self._body[size:]
                return chunk

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rel = "game/src/systems/sys-001/sys-001_system.json"
            fpath = root / rel
            fpath.parent.mkdir(parents=True, exist_ok=True)
            fpath.write_text('{"req_id":"SYS-001","transitions":[]}', encoding="utf-8")
            task = TaskRecord(
                task_id="SYS-001",
                title="t",
                kind=TaskKind.SYS,
                dev_stage="DEV_STAGE_2",
                role="ROLE_SYS_DEV",
                req_id="SYS-001",
                writable_paths=["game/src/systems/sys-001/"],
            )
            ctx = {"acceptance_criteria": [{"ac_id": "SYS-001-AC1", "text": "x"}], "attempt": 1}
            cfg = {
                "provider": "openai",
                "api_base": "https://qa.example/v1",
                "model": "qa-m",
                "api_key": "sk-test",
                "vision": False,
                "timeout_sec": 5,
                "max_attempts": 1,
                "api_backoff": {"max_retries": 0, "base_sec": 0},
            }
            for content in (
                json.dumps({"findings": []}),
                json.dumps({"decision": "PASS", "findings": []}),
                json.dumps({"decision": "PASS", "findings": [{"ac_id": "WRONG-AC", "result": "PASS"}]}),
            ):
                with patch("orchestrator.verifier.level2_qa.open_http_request", side_effect=lambda *a, **k: _Resp(content)) as req_mock:
                    with self.assertRaises(OrchestratorError) as exc_ctx:
                        run_level2_qa(
                            task,
                            ctx,
                            Level1Report(passed=True, failed_checks=[], manual_required=[], details={}),
                            load_handoff_bundle(FIXTURE),
                            root,
                            changed_files=[rel],
                            is_mock_mode=False,
                            qa_config=cfg,
                        )
                self.assertEqual(exc_ctx.exception.code, "ERR_L2_QA_MODEL_FAILED", content)
                self.assertEqual(exc_ctx.exception.details.get("error_type"), "qa_transport_error", content)
                self.assertEqual(req_mock.call_count, 3, content)

    def test_tautological_scenario_rejected_and_missing_transitions_replay_fails(self) -> None:
        bundle = load_handoff_bundle(FIXTURE)
        sys_item = bundle.system_requirements.stage_deliverables[0]
        contract, _ = __import__("se_contracts.contracts_builder", fromlist=["build_state_events_contract"]).build_state_events_contract(bundle)
        empty = ScenarioSpec(
            scenario_id=f"{sys_item.req_id}-S01",
            req_id=sys_item.req_id,
            covers=[f"{sys_item.req_id}-AC1"],
            initial_state={s.id: 0 for s in sys_item.exposed_state_ids},
            steps=[ScenarioStep(frame=1, actions=[])],
            expect=ScenarioExpect(final_state={s.id: 0 for s in sys_item.exposed_state_ids}, events_include=[]),
        )
        self.assertTrue(find_tautological_scenarios([empty]))
        with self.assertRaises(OrchestratorError):
            validate_scenarios([empty], sys_item, contract)

        # 真实回放器：系统实现缺少 transitions 时，有正向断言的场景必须失败而不是空跑通过。
        import subprocess

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sys_dir = root / "src" / "systems" / "sys-001"
            sys_dir.mkdir(parents=True)
            (sys_dir / "sys-001_system.json").write_text(
                json.dumps({"req_id": "SYS-001", "inputs": [], "transitions": []}), encoding="utf-8"
            )
            scen = root / "scenario.json"
            scen.write_text(
                json.dumps(
                    {
                        "schema_version": "scenario/v1",
                        "scenario_id": "SYS-001-S01",
                        "req_id": "SYS-001",
                        "covers": ["SYS-001-AC1"],
                        "initial_state": {"ST_WATER_CURSE_STAGE": 0},
                        "steps": [{"frame": 1, "actions": [{"inject_event": "EVT_DRINK_RIVER_WATER"}]}],
                        "expect": {"final_state": {"ST_WATER_CURSE_STAGE": 1}, "events_include": ["EVT_DRINK_RIVER_WATER"]},
                    }
                ),
                encoding="utf-8",
            )
            proc = subprocess.run(
                ["node", str(ROOT / "se_contracts" / "templates" / "scenario_replay.mjs"), str(scen)],
                cwd=str(root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = json.loads(proc.stdout.strip())
            self.assertFalse(out["passed"])
            self.assertTrue(any("transitions" in e for e in out["errors"]))

    def test_plugin_prompt_addon_uses_tech_profile_excerpt(self) -> None:
        profile = get_engine_plugin_registry(ROOT).resolve("html5-web").build_tech_profile(load_handoff_bundle(FIXTURE))
        captured = {}

        def fake_api(spec, instructions, context, *, attempts):
            captured["instructions"] = instructions
            return {}

        calls = Calls(BudgetGuard())
        spec = Model(adapter="api", provider="magpie", model="auto/deepseek-v4.1-flash")
        with patch.object(calls, "_call_api", side_effect=fake_api):
            calls.call(spec, "base instructions", {"kind": "SYS", "tech_profile_excerpt": profile.model_dump(mode="json")})
        self.assertIn("HTML5 Web 引擎规范", captured["instructions"])

    def test_deliverable_audit_blocks_mock_shell(self) -> None:
        from orchestrator.deliverable_audit import audit_deliverable

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game = root / "game"
            (game / "src").mkdir(parents=True)
            (game / "package.json").write_text(
                json.dumps({"scripts": {"build": "echo build-ok", "test": "echo test-ok"}}), encoding="utf-8"
            )
            (game / "src" / "main.ts").write_text("export const ENGINE_READY = true;\n", encoding="utf-8")
            engine = OrchestratorEngine(
                {"state_root": str(root / "st"), "workspace_root": str(root / "ws")},
                base_dir=ROOT,
                force_mock=True,
integration_owner="orchestrator")
            engine.load_project(FIXTURE)
            sess = engine.get_session(PROJECT)
            audit = audit_deliverable(sess, root)
            self.assertFalse(audit["passed"])
            self.assertTrue(any("占位空壳" in e or "占位" in e for e in audit["errors"]))

    def test_level1_tech_real_mode_rejects_placeholder_scripts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            engine = OrchestratorEngine(
                {"state_root": str(root / "st"), "workspace_root": str(root / "ws")},
                base_dir=ROOT,
                force_mock=True,
integration_owner="orchestrator")
            engine.load_project(FIXTURE)
            sess = engine.get_session(PROJECT)
            bundle = engine._get_bundle(sess)
            task = sess.tasks["TECH-001"]
            work = root / "ws"
            (work / "game" / "src").mkdir(parents=True)
            (work / "game" / "package.json").write_text(
                json.dumps({"scripts": {"build": "echo build-ok", "test": "echo test-ok"}}), encoding="utf-8"
            )
            (work / "game" / "src" / "main.js").write_text("// " + "x" * 700, encoding="utf-8")
            (work / "game" / "index.html").write_text("<html><script src='./src/main.js'></script></html>", encoding="utf-8")
            manifest = ArtifactManifest(
                task_id="TECH-001",
                attempt=1,
                files=[],
            )
            rep = run_level1_checks(
                sess, bundle, task, manifest, work, ["game/package.json"], is_mock_mode=False
            )
            self.assertFalse(rep.passed)
            self.assertTrue(any("占位" in msg for msg in rep.failed_checks))
            by_id = {r.check_id: r for r in rep.check_records}
            self.assertEqual(by_id["TECH.SUBSTANTIVE.OUTPUTS"].result, "FAIL")


if __name__ == "__main__":
    unittest.main()
