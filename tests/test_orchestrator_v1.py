"""Core L2 Orchestrator unit & integration test suite (pure control + verification plane, zero Worker imports)."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict
from unittest.mock import patch
import yaml

from se_contracts.budget import BudgetGuard
from se_contracts.handoff import compute_canonical_sha256, load_handoff_bundle
from se_contracts.hashing import compute_file_sha256, stable_json_sha256
from se_contracts.scenario_runner import run_scenarios_replay_with_evidence
from se_contracts.schemas import (
    BudgetState,
    DecisionKind,
    Level1Report,
    ManifestFileEntry,
    OrchestratorError,
    ProjectState,
    ScenarioSpec,
    TaskKind,
    TaskRecord,
    TaskStatus,
)
from se_contracts.state_owner import force_rmtree
from se_llm.http_client import extract_usage_and_cost

from orchestrator.cpm import compute_cpm
from orchestrator.dag_builder import build_task_graph
from orchestrator.engine import OrchestratorEngine
from orchestrator.execution_channel import InMemoryExecutionChannel
from orchestrator.server import OrchestratorHTTPServer
from orchestrator.verifier.level2_qa import build_l2_review_messages, collect_artifact_excerpts

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_V1 = REPO_ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
FIXTURE_V2 = REPO_ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.1.0"


def _make_config(tmp_dir: Path, *, spot_check: list[str] | None = None, cost_cap: float = 50.0) -> Dict[str, Any]:
    return {
        "state_root": str(tmp_dir / "state"),
        "workspace_root": str(tmp_dir / "workspace"),
        "ingest": {"auxiliary_files": "compat"},
        "qa_model": {"mode": "mock", "vision": True, "timeout_sec": 60},
        "policy": {
            "max_attempts": 3,
            "human_spot_check": [] if spot_check is None else spot_check,
            "oversized_task_hours": 16,
        },
        "budget": {"project_cost_cap": cost_cap, "project_call_cap": 2000, "per_attempt_call_cap": 40},
        "estimation": {"mode": "baseline", "rework_ratio": 0.5},
        "test_mode": {"all_workers_mock": True},
    }


def _rehash_manifest(handoff_dir: Path) -> None:
    mpath = handoff_dir / "manifest.json"
    mdata = json.loads(mpath.read_text(encoding="utf-8"))
    entries = []
    for item in mdata["files"]:
        f = handoff_dir / item["path"]
        item["sha256"] = compute_file_sha256(f)
        entries.append(ManifestFileEntry.model_validate(item))
    mdata["canonical_sha256"] = compute_canonical_sha256(entries)
    mpath.write_text(json.dumps(mdata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


class TestOrchestratorV1(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="rjgc_orch_v2_"))

    def tearDown(self) -> None:
        force_rmtree(self._tmp)

    def _new_engine(self, *, spot_check: list[str] | None = None, cost_cap: float = 50.0) -> tuple[OrchestratorEngine, InMemoryExecutionChannel]:
        ch = InMemoryExecutionChannel(blob_root=self._tmp / "blobs")
        eng = OrchestratorEngine(
            _make_config(self._tmp, spot_check=spot_check, cost_cap=cost_cap),
            base_dir=REPO_ROOT,
            force_mock=True,
            channel=ch,
        )
        return eng, ch

    # O1: 接入校验拒收不产生任何运行态
    def test_o1_ingest_rejects_invalid_handoffs_without_state(self) -> None:
        cases = []
        d1 = self._tmp / "bad_unsign"
        shutil.copytree(FIXTURE_V1, d1)
        m1 = json.loads((d1 / "manifest.json").read_text(encoding="utf-8"))
        m1["approval_signature"]["status"] = "PENDING"
        (d1 / "manifest.json").write_text(json.dumps(m1), encoding="utf-8")
        cases.append((d1, "ERR_HANDOFF_NOT_APPROVED"))

        d2 = self._tmp / "bad_ic"
        shutil.copytree(FIXTURE_V1, d2)
        m2 = json.loads((d2 / "manifest.json").read_text(encoding="utf-8"))
        m2["interceptors_passed"]["cross_table_state_event_closed"] = False
        (d2 / "manifest.json").write_text(json.dumps(m2), encoding="utf-8")
        cases.append((d2, "ERR_UPSTREAM_INTERCEPTOR_FAILED"))

        d3 = self._tmp / "bad_fhash"
        shutil.copytree(FIXTURE_V1, d3)
        (d3 / "MASTER_GDD.md").write_text("# tampered\n", encoding="utf-8")
        cases.append((d3, "ERR_FILE_HASH_MISMATCH"))

        d4 = self._tmp / "bad_chash"
        shutil.copytree(FIXTURE_V1, d4)
        m4 = json.loads((d4 / "manifest.json").read_text(encoding="utf-8"))
        m4["canonical_sha256"] = "0" * 64
        (d4 / "manifest.json").write_text(json.dumps(m4), encoding="utf-8")
        cases.append((d4, "ERR_CANONICAL_HASH_MISMATCH"))

        d5 = self._tmp / "bad_xref"
        shutil.copytree(FIXTURE_V1, d5)
        nar = yaml.safe_load((d5 / "requirements/narrative_requirements.yaml").read_text(encoding="utf-8"))
        nar["stage_deliverables"][0]["linked_state_ids"].append("ST_NON_EXISTENT")
        (d5 / "requirements/narrative_requirements.yaml").write_text(yaml.safe_dump(nar, allow_unicode=True), encoding="utf-8")
        _rehash_manifest(d5)
        cases.append((d5, "ERR_CROSS_REF_BROKEN"))

        eng, _ = self._new_engine()
        for idx, (bad_dir, expected_code) in enumerate(cases):
            with self.assertRaises(OrchestratorError) as ctx:
                eng.load_project(bad_dir)
            self.assertEqual(ctx.exception.code, expected_code, f"Case {idx} mismatch")
            self.assertFalse((self._tmp / "state" / "xiyou-nverguo").exists())

    # O2 & O3: 辅助文件兼容/严格模式 & ideas_backlog.md 物理隔离
    def test_o2_o3_auxiliary_adr_compat_strict_and_backlog_isolation(self) -> None:
        eng, ch = self._new_engine()
        with self.assertRaises(OrchestratorError) as ctx:
            eng.load_project(FIXTURE_V1, auxiliary_mode="strict")
        self.assertEqual(ctx.exception.code, "ERR_UNHASHED_AUXILIARY_FILE")

        sess, mode = eng.load_project(FIXTURE_V1, auxiliary_mode="compat")
        self.assertEqual(mode, "NEW")
        self.assertTrue(any("WARN_UNHASHED_AUXILIARY_FILE" in w for w in sess.warnings))
        eng.apply_gate_decision(sess.project_id, "G1", {"option": "confirm"})
        eng.dispatch_ready_groups(sess.project_id)

        # Verify E1 packed contexts contain zero ideas_backlog.md content
        for ev in ch.sent_events:
            txt = json.dumps(ev, ensure_ascii=False)
            self.assertNotIn("市井说书人旁观视角彩蛋", txt)
            self.assertNotIn("ideas_backlog", txt)

    # O4 & O5: 确定性建图 (13节点27边；L2-1 新增 INTEG-RUNTIME、其 8 条依赖边及 QA-FINAL→INTEG-RUNTIME 边) 与共享契约 state_events.json 一致性
    def test_o4_o5_deterministic_dag_and_shared_contract(self) -> None:
        b = load_handoff_bundle(FIXTURE_V1, auxiliary_mode="compat")
        g1 = build_task_graph(b)
        g2 = build_task_graph(b)
        self.assertEqual(len(g1.tasks), 13)  # + INTEG-RUNTIME（L2-1）
        self.assertEqual(len(g1.edges), 27)
        self.assertIn("INTEG-RUNTIME", {t.task_id for t in g1.tasks})
        self.assertEqual(g1.model_dump(mode="json"), g2.model_dump(mode="json"))

        eng, _ = self._new_engine()
        sess, _ = eng.load_project(FIXTURE_V1)
        eng.apply_gate_decision(sess.project_id, "G1", {"option": "confirm"})
        contract_file = self._tmp / "workspace" / sess.project_id / "contracts" / "state_events.json"
        self.assertTrue(contract_file.exists())
        c_data = json.loads(contract_file.read_text(encoding="utf-8"))
        self.assertEqual({s["id"] for s in c_data["states"]}, {"ST_WATER_CURSE_STAGE", "ST_COURT_SUSPICION"})
        self.assertEqual(
            {e["id"] for e in c_data["events"]},
            {"EVT_DRINK_RIVER_WATER", "EVT_BREAK_CURSE", "EVT_DEBATE_EXPOSED"},
        )
        total_sys_inputs = sum(len(d.inputs) for d in b.system_requirements.stage_deliverables)
        self.assertEqual(len(c_data["inputs"]), total_sys_inputs)
        self.assertTrue(all(i["id"].startswith("IN_") for i in c_data["inputs"]))
        # Option 1A invariant: TECH-001 writable_paths must NOT include contracts/
        self.assertEqual(sess.tasks["TECH-001"].writable_paths, ["game/"])

    # O6: 并列双关键路径 cp_length_hours == max(EF)
    def test_o6_dual_parallel_critical_paths_denominator(self) -> None:
        t0 = TaskRecord(task_id="T0", title="Root", kind=TaskKind.TECH, dev_stage="DEV_STAGE_1", role="ROLE_TECH_LEAD", estimate_hours=2.0)
        ta = TaskRecord(task_id="SYS-A", title="PathA", kind=TaskKind.SYS, dev_stage="DEV_STAGE_2", role="ROLE_SYS_DEV", depends_on=["T0"], estimate_hours=10.0)
        tb = TaskRecord(task_id="NAR-B", title="PathB", kind=TaskKind.NAR, dev_stage="DEV_STAGE_2", role="ROLE_NARRATIVE", depends_on=["T0"], estimate_hours=10.0)
        tc = TaskRecord(task_id="AUD-C", title="Side", kind=TaskKind.AUD, dev_stage="DEV_STAGE_2", role="ROLE_AUDIO", depends_on=["T0"], estimate_hours=3.0)
        tf = TaskRecord(task_id="QA-FINAL", title="End", kind=TaskKind.QA_FINAL, dev_stage="DEV_STAGE_4", role="ROLE_QA_INTEG", depends_on=["SYS-A", "NAR-B", "AUD-C"], estimate_hours=4.0)

        summary = compute_cpm([t0, ta, tb, tc, tf], ["gameplay", "narrative"])
        self.assertEqual(summary.cp_length_hours, 16.0)
        self.assertEqual(summary.total_all_hours, 29.0)
        self.assertTrue(ta.is_critical and tb.is_critical)
        main_sum = sum(t.estimate_hours for t in [t0, ta, tb, tc, tf] if t.on_main_critical_path)
        self.assertEqual(main_sum, 16.0)

    # O7 & O11: G1 阻塞未确认派单、G2 跳过豁免/阻塞、G3 变更请求导出
    def test_o7_o11_gates_g1_g2_skip_and_g3_cr_export(self) -> None:
        eng, ch = self._new_engine()
        sess, _ = eng.load_project(FIXTURE_V1)
        # Before G1 confirmation, dispatch MUST fail
        with self.assertRaises(OrchestratorError):
            eng.dispatch_ready_groups(sess.project_id)

        eng.apply_gate_decision(sess.project_id, "G1", {"option": "confirm"})
        self.assertEqual(eng.get_session(sess.project_id).project_state, ProjectState.RUNNING)

        # G2 skip_waive marks task SKIPPED with waiver=True
        sess = eng.apply_gate_decision(sess.project_id, "G2", {"task_id": "AUD-002", "action": "skip_waive", "note": "暂缓配乐"})
        self.assertEqual(sess.tasks["AUD-002"].state, TaskStatus.SKIPPED)
        self.assertTrue(sess.tasks["AUD-002"].skip.waiver)

        # G3 exports ChangeRequest YAML and blocks impacted task
        sess = eng.apply_gate_decision(
            sess.project_id,
            "G3",
            {"task_id": "SYS-002", "summary": "需要补充分支判定条件", "affected_req_ids": ["SYS-002"]},
        )
        self.assertEqual(len(sess.change_requests), 1)
        self.assertEqual(sess.tasks["SYS-002"].state, TaskStatus.BLOCKED)

    # O13: 崩溃恢复保留 SUCCEEDED 与外部 L3 在途 RUNNING，cancel_running 可显式撤回
    def test_o13_crash_recovery_preserves_succeeded_and_supports_cancel_running(self) -> None:
        eng, _ = self._new_engine()
        sess, _ = eng.load_project(FIXTURE_V1)
        eng.apply_gate_decision(sess.project_id, "G1", {"option": "confirm"})
        s = eng.get_session(sess.project_id)
        s.tasks["TECH-001"].state = TaskStatus.SUCCEEDED
        s.tasks["SYS-001"].state = TaskStatus.RUNNING
        eng.store.save_session(s)

        # Reload with fresh engine (simulates L2 process restart while L3 continues independently)
        eng2, _ = self._new_engine()
        recovered, mode = eng2.load_project(FIXTURE_V1)
        self.assertEqual(mode, "RESUME")
        self.assertEqual(recovered.tasks["TECH-001"].state, TaskStatus.SUCCEEDED)
        self.assertEqual(recovered.tasks["SYS-001"].state, TaskStatus.RUNNING)

        # Explicit cancel_running resets in-flight RUNNING -> READY and sends REVOKE_SPEC
        eng2.control(sess.project_id, "cancel_running")
        self.assertEqual(eng2.get_session(sess.project_id).tasks["SYS-001"].state, TaskStatus.READY)

    # O14 & O15: Delta 升级 (v1.0.0 -> v1.1.0) 增量复用 + 新 ADR 标脏警告
    def test_o14_o15_delta_upgrade_reuse_and_adr_dirtying(self) -> None:
        eng, ch = self._new_engine()
        sess, _ = eng.load_project(FIXTURE_V1)
        eng.apply_gate_decision(sess.project_id, "G1", {"option": "confirm"})
        s = eng.get_session(sess.project_id)
        # Mark all v1.0.0 tasks SUCCEEDED to test clean Delta reuse
        for t in s.tasks.values():
            t.state = TaskStatus.SUCCEEDED
            t.last_commit = "1" * 40
        eng.store.save_session(s)

        upgraded, mode = eng.load_project(FIXTURE_V2)
        self.assertEqual(mode, "UPGRADE")
        self.assertEqual(upgraded.spec_version, "v1.1.0")
        self.assertTrue(upgraded.delta_history)
        self.assertTrue(len(upgraded.delta_history[-1].reused_ids) >= 5)
        self.assertTrue(any(e["event"]["event_type"] == "execution_control" and e["event"]["payload"]["action"] == "REVOKE_SPEC" for e in ch.sent_events))

    # O16: 预算耗尽通过 E12 状态回传自动暂停并下发 PAUSE
    def test_o16_budget_exhausted_via_e12_pauses_project(self) -> None:
        eng, ch = self._new_engine(cost_cap=0.50)
        sess, _ = eng.load_project(FIXTURE_V1)
        eng.apply_gate_decision(sess.project_id, "G1", {"option": "confirm"})
        ch.push_from_execution(
            sess.project_id,
            "v1.0.0",
            "execution_status_report",
            {"capacity": {"budget": {"calls_used": 100, "cost_used": 0.99}}},
        )
        eng.sync_execution(sess.project_id)
        s = eng.get_session(sess.project_id)
        self.assertEqual(s.project_state, ProjectState.PAUSED)
        self.assertTrue(any(e["event"]["event_type"] == "execution_control" and e["event"]["payload"]["action"] == "PAUSE" for e in ch.sent_events))

    # 升级项 1：L2 真实产出正文+视觉图提取 + 多厂商真实 Token 计价 (se_llm) + 并发预算预扣
    def test_upgrade1_l2_artifact_excerpts_and_multivendor_budget_reserve(self) -> None:
        ws = self._tmp / "l2_ws"
        code_file = ws / "game" / "src" / "systems" / "sys-001" / "index.ts"
        code_file.parent.mkdir(parents=True, exist_ok=True)
        code_file.write_text("export const CURSE_LIMIT = 3;\nexport function tick() { return CURSE_LIMIT; }\n", encoding="utf-8")

        img_file = ws / "game" / "assets" / "art" / "hero.png"
        img_file.parent.mkdir(parents=True, exist_ok=True)
        img_file.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")

        excerpts, images = collect_artifact_excerpts(
            ws,
            ["game/src/systems/sys-001/index.ts", "game/assets/art/hero.png"],
            include_images=True,
        )
        self.assertEqual(len(excerpts), 2)
        self.assertEqual(len(images), 1)
        self.assertTrue(images[0]["image_url"]["url"].startswith("data:image/png;base64,"))

        task = TaskRecord(
            task_id="SYS-001",
            title="因果印记状态机",
            kind=TaskKind.SYS,
            dev_stage="DEV_STAGE_2",
            role="ROLE_SYS_DEV",
            depends_on=["TECH-001"],
        )
        l1 = Level1Report(passed=True, failed_checks=[], manual_required=[], details={})
        msgs = build_l2_review_messages(
            task,
            {"acceptance_criteria": [{"ac_id": "SYS-001-AC1", "text": "状态不超过 3"}]},
            l1,
            ws,
            ["game/src/systems/sys-001/index.ts", "game/assets/art/hero.png"],
            vision_enabled=True,
        )
        self.assertIsInstance(msgs[1]["content"], list)
        self.assertIn("CURSE_LIMIT = 3", msgs[1]["content"][0]["text"])
        self.assertEqual(msgs[1]["content"][1]["type"], "image_url")

        p_oai, c_oai, cost_oai = extract_usage_and_cost(
            {"usage": {"prompt_tokens": 2000, "completion_tokens": 500, "prompt_tokens_details": {"cached_tokens": 1000}}},
            "openai_compat",
            "gpt-4o",
        )
        self.assertEqual((p_oai, c_oai), (2000, 500))
        self.assertAlmostEqual(cost_oai, 0.008125, places=6)

        p_ant, c_ant, cost_ant = extract_usage_and_cost(
            {"usage": {"input_tokens": 1000, "output_tokens": 400, "cache_read_input_tokens": 0}},
            "anthropic_native",
            "claude-sonnet-4-20250514",
        )
        self.assertEqual((p_ant, c_ant), (1000, 400))
        self.assertAlmostEqual(cost_ant, 0.009, places=6)

        p_goo, c_goo, cost_goo = extract_usage_and_cost(
            {"usageMetadata": {"promptTokenCount": 1000, "candidatesTokenCount": 200}},
            "google_native",
            "gemini-2.5-flash",
        )
        self.assertEqual((p_goo, c_goo), (1000, 200))
        self.assertAlmostEqual(cost_goo, 0.00027, places=6)

        guard = BudgetGuard()
        budget = BudgetState(cost_cap=0.10, calls_cap=2)
        ok1, _ = guard.reserve_dispatch(budget, est_calls=1, est_cost=0.06)
        self.assertTrue(ok1)
        ok2, _ = guard.reserve_dispatch(budget, est_calls=1, est_cost=0.06)
        self.assertFalse(ok2)
        self.assertTrue(guard.settle_dispatch(budget, reserved_calls=1, reserved_cost=0.06, actual_calls=1, actual_cost=0.03))
        self.assertEqual((budget.cost_reserved, budget.calls_reserved), (0.0, 0))

    # 升级项 2：真实外部回放拒收空/畸形/未绑定证据
    def test_real_replay_rejects_empty_malformed_or_unbound_evidence(self) -> None:
        ws = self._tmp / "replay_output"
        ws.mkdir()
        harness = ws / "harness.py"
        command = f'"{sys.executable}" "{harness}" {{scenario_file}}'
        scenario = ScenarioSpec(scenario_id="SYS-999-S01", req_id="SYS-999", covers=["SYS-999-AC1"])
        valid = {"passed": True, "scenario_id": scenario.scenario_id, "covers": scenario.covers}
        invalid = (
            "",
            "success",
            "{bad json",
            "[]",
            "{}",
            json.dumps({"passed": True}),
            json.dumps({**valid, "passed": "true"}),
            json.dumps({**valid, "scenario_id": "OLD"}),
            json.dumps({**valid, "covers": []}),
            json.dumps({**valid, "covers": ["other"]}),
            json.dumps({**valid, "meta": float("nan")}),
        )
        for output in invalid:
            with self.subTest(output=output):
                harness.write_text(f"print({output!r})\n", encoding="utf-8")
                ok, errors, evidence = run_scenarios_replay_with_evidence(
                    [scenario], ws, scenario.req_id, replay_cmd=command, is_mock_mode=False
                )
                self.assertFalse(ok)
                self.assertTrue(errors)
                self.assertEqual(evidence["run_mode"], "REAL")
                self.assertEqual(evidence["per_scenario_results"][0]["outcome"], "INVALID_RESULT")

        for passed, outcome in ((True, "PASSED"), (False, "ASSERTION_FAILED")):
            value = {**valid, "passed": passed, "errors": [] if passed else ["state mismatch"]}
            harness.write_text(
                f"import sys\nprint('runtime note', file=sys.stderr)\nprint({json.dumps(value)!r})\n",
                encoding="utf-8",
            )
            ok, errors, evidence = run_scenarios_replay_with_evidence(
                [scenario], ws, scenario.req_id, replay_cmd=command, is_mock_mode=False
            )
            self.assertEqual(ok, passed)
            self.assertEqual(evidence["per_scenario_results"][0]["outcome"], outcome)

        ok, _, absent = run_scenarios_replay_with_evidence([scenario], ws, scenario.req_id, is_mock_mode=False)
        self.assertFalse(ok)
        self.assertEqual(absent["run_mode"], "NONE")

        timeout = subprocess.TimeoutExpired(command, 60, output=b"partial replay", stderr=b"runtime diagnostic")
        with patch("se_contracts.scenario_runner.subprocess.run", side_effect=timeout):
            ok, _, evidence = run_scenarios_replay_with_evidence(
                [scenario], ws, scenario.req_id, replay_cmd=command, is_mock_mode=False
            )
        self.assertFalse(ok)
        self.assertEqual(evidence["per_scenario_results"][0]["outcome"], "TIMEOUT")

    # O18: HTTP REST & Control-Plane 路由烟雾测试
    def test_o18_rest_server_smoke(self) -> None:
        eng, _ = self._new_engine()
        with OrchestratorHTTPServer(("127.0.0.1", 0), eng, REPO_ROOT / "frontend") as srv:
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            base = f"http://127.0.0.1:{srv.server_port}"
            try:
                req = urllib.request.Request(
                    f"{base}/api/projects/load",
                    data=json.dumps({"handoff_dir": str(FIXTURE_V1), "engine_plugin_id": "web-canvas-ts"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=15) as r:
                    loaded = json.loads(r.read().decode("utf-8"))
                self.assertEqual(loaded["load_mode"], "NEW")
                self.assertEqual(loaded["session"]["project_id"], "xiyou-nverguo")

                with urllib.request.urlopen(f"{base}/api/projects/xiyou-nverguo/graph", timeout=15) as r:
                    graph = json.loads(r.read().decode("utf-8"))
                # 原有 12 个任务必须完整保留；整体 L2/L3 联修新增必需的运行时联调任务
                # INTEG-RUNTIME，并接入 QA-FINAL 与全部生产任务依赖边。
                legacy_tasks = {
                    "TECH-001", "SYS-001", "SYS-002", "NAR-001", "NAR-002",
                    "ART-001", "ART-002", "AUD-001", "AUD-002",
                    "INTEG-GDD-M01", "INTEG-GDD-M02", "QA-FINAL",
                }
                self.assertEqual(set(graph["tasks"]), legacy_tasks | {"INTEG-RUNTIME"})
                self.assertEqual(len(graph["tasks"]), 13)
                runtime = graph["tasks"]["INTEG-RUNTIME"]
                runtime_deps = [
                    "ART-001", "ART-002", "AUD-001", "AUD-002",
                    "NAR-001", "NAR-002", "SYS-001", "SYS-002",
                ]
                self.assertEqual(runtime["kind"], "SYS")
                self.assertEqual(runtime["depends_on"], runtime_deps)
                self.assertEqual(runtime["writable_paths"], [
                    "game/src/main.js",
                    "game/index.html",
                    "game/src/modules/input_handler.js",
                    "game/src/modules/contract_registry.js",
                    "game/src/modules/game_state.js",
                    "game/src/modules/renderer.js",
                    "game/src/modules/gdd-m01/",
                    "game/tests/integration/",
                ])
                self.assertEqual(
                    graph["tasks"]["QA-FINAL"]["depends_on"],
                    ["INTEG-GDD-M01", "INTEG-GDD-M02", "INTEG-RUNTIME"],
                )
                legacy_edges = {
                    ("TECH-001", tid)
                    for tid in (
                        "SYS-001", "SYS-002", "NAR-001", "NAR-002",
                        "ART-001", "ART-002", "AUD-001", "AUD-002",
                    )
                } | {
                    (src, "INTEG-GDD-M01")
                    for src in ("SYS-001", "NAR-001", "ART-001", "AUD-001")
                } | {
                    (src, "INTEG-GDD-M02")
                    for src in ("SYS-002", "NAR-002", "ART-002", "AUD-002")
                } | {
                    ("INTEG-GDD-M01", "QA-FINAL"),
                    ("INTEG-GDD-M02", "QA-FINAL"),
                }
                expected_edges = legacy_edges | {
                    (dep, "INTEG-RUNTIME") for dep in runtime_deps
                } | {("INTEG-RUNTIME", "QA-FINAL")}
                self.assertEqual({tuple(edge) for edge in graph["edges"]}, expected_edges)
                self.assertEqual(len(graph["edges"]), 27)
            finally:
                srv.shutdown()
                t.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
