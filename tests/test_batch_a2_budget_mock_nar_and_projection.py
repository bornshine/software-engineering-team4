"""Wave 1 Track 2 (Batch A-4/A-5 P1/P2-A/P2-B) regression tests.

Covers:
- R-05: single ready group cannot swallow 100% of project budget; multi-group
  parallel dispatch shares slices; last unfinished group gets remaining budget.
- R-06: deterministic DISPATCH_PENDING 409/channel-mismatch failure turns into
  DISPATCH_REJECTED and releases reservation; transient 5xx stays retryable;
  dependency-blocked downstream groups report ``stage=readiness`` not ``budget``.
- R-07: L3 rework sync and ``control("cancel_running")`` both release group
  budget reservations (even without RUNNING tasks).
- P1: mock ``_produce_nar`` emits a contract-valid static item for unbound
  NAR-COPY tasks (empty linked_state_ids/trigger_event_ids), respects <=N字 and
  forbidden_examples, and level1.py still rejects empty ``items: []``.
- ``_produce_integ`` infers real gdd_id from gdd_ref/task_id before fallback.
- Offline mock end-to-end flow with unbound NAR-COPY tasks merges all groups
  without parking them in WAITING_DISPOSITION.
"""

from __future__ import annotations

from copy import deepcopy
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import yaml

from execution_plane.mock_producer import MockWorker
from execution_plane.server import StandaloneExecutionRuntime
from orchestrator.engine import OrchestratorEngine
from orchestrator.execution_channel import InMemoryExecutionChannel
from se_contracts.context import pack_task_context
from se_contracts.contracts_builder import build_asset_schemas_contract
from se_contracts.handoff import load_handoff_bundle
from se_contracts.hashing import compute_file_sha256
from se_contracts.level1 import _check_required_index_fields, run_level1_checks
from se_contracts.schemas import (
    ArtifactFile,
    ArtifactManifest,
    OrchestratorError,
    TaskStatus,
)
from tests.test_handoff_integrity import _rehash_manifest

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"
SPEC = "v1.0.0"
BOOT = "TG-BOOTSTRAP-TECH"
M01 = "TG-GDD-M01"
M02 = "TG-GDD-M02"
INTEG = "TG-INTEG-RUNTIME"


class TestBudgetReservationFixes(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="batch-a2-budget-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _new_engine(
        self,
        *,
        cost_cap: float = 50.0,
        call_cap: int = 2000,
        integration_owner: str = "orchestrator",
    ):
        channel = InMemoryExecutionChannel(blob_root=self.root / "blobs")
        cfg = {
            "state_root": str(self.root / "l2_state"),
            "workspace_root": str(self.root / "l2_ws"),
            "ingest": {"auxiliary_files": "compat"},
            "qa_verifier": {"mode": "mock", "vision": True, "timeout_sec": 60},
            "policy": {"max_attempts": 3, "human_spot_check": [], "oversized_task_hours": 16},
            "budget": {
                "project_cost_cap": cost_cap,
                "project_call_cap": call_cap,
                "per_attempt_call_cap": 40,
            },
            "estimation": {"mode": "baseline", "rework_ratio": 0.5},
            "test_mode": {"all_workers_mock": True, "allow_mock_verification_for_tests": True},
        }
        engine = OrchestratorEngine(
            cfg,
            base_dir=ROOT,
            force_mock=True,
            channel=channel,
            integration_owner=integration_owner,
        )
        engine.load_project(FIXTURE, engine_plugin_id="web-canvas-ts")
        engine.apply_gate_decision(PROJECT, "G1", {"option": "confirm"})
        return engine, channel

    @staticmethod
    def _state(engine):
        session = engine._load_session(PROJECT)
        bundle = engine._get_bundle(session)
        state = engine._load_e1_e8_state(session, bundle)
        return session, bundle, state

    def test_r05_single_ready_group_does_not_swallow_full_budget(self):
        engine, _ = self._new_engine(cost_cap=1.0, call_cap=7)
        result = engine.dispatch_ready_groups(PROJECT)
        self.assertEqual(result["dispatched_groups"], [BOOT])
        session = engine.get_session(PROJECT)
        # 4 unfinished plan groups (BOOT + two modules + INTEG-RUNTIME): 1/4 slice.
        self.assertEqual(session.budget.calls_reserved, 1)
        self.assertAlmostEqual(session.budget.cost_reserved, 0.25, places=6)
        self.assertGreater(session.budget.calls_reserved, 0)
        self.assertGreater(session.budget.cost_reserved, 0.0)
        self.assertLess(session.budget.calls_reserved, session.budget.calls_cap)
        self.assertLess(session.budget.cost_reserved, session.budget.cost_cap)
        _, _, state = self._state(engine)
        rec = state["dispatched"][BOOT]
        self.assertEqual(rec["budget_slice"]["calls_cap"], 1)
        self.assertAlmostEqual(rec["budget_slice"]["cost_cap"], 0.25, places=6)
        self.assertEqual(rec["budget_reserved"]["calls"], 1)
        self.assertAlmostEqual(rec["budget_reserved"]["cost"], 0.25, places=6)
        self.assertEqual(result["dispatch_blockers"][M01]["stage"], "readiness")
        self.assertEqual(result["dispatch_blockers"][M01]["missing_active_groups"], [BOOT])
        self.assertEqual(result["dispatch_blockers"][INTEG]["stage"], "readiness")

    def test_r05_last_unfinished_group_gets_full_remaining_budget(self):
        engine, _ = self._new_engine(cost_cap=10.0, call_cap=100)
        session, _, state = self._state(engine)
        state["plan"]["groups"] = {BOOT: state["plan"]["groups"][BOOT]}
        engine._save_e1_e8_state(PROJECT, state)
        result = engine.dispatch_ready_groups(PROJECT)
        self.assertEqual(result["dispatched_groups"], [BOOT])
        session = engine.get_session(PROJECT)
        self.assertEqual(session.budget.calls_reserved, 100)
        self.assertAlmostEqual(session.budget.cost_reserved, 10.0, places=6)

    def test_r05_multi_group_parallel_dispatch_shares_budget(self):
        engine, _ = self._new_engine(cost_cap=9.0, call_cap=900)
        self.assertEqual(engine.dispatch_ready_groups(PROJECT)["dispatched_groups"], [BOOT])
        session, _, state = self._state(engine)
        engine._release_group_budget_reservation(session, state, BOOT)
        state["dispatched"][BOOT]["status"] = "MILESTONE_ACTIVE"
        engine._save_e1_e8_state(PROJECT, state)
        engine.store.save_session(session)
        second = engine.dispatch_ready_groups(PROJECT)
        self.assertEqual(sorted(second["dispatched_groups"]), [M01, M02])
        session = engine.get_session(PROJECT)
        self.assertGreater(session.budget.calls_reserved, 0)
        self.assertGreater(session.budget.cost_reserved, 0.0)
        self.assertLess(session.budget.calls_reserved, 900)
        self.assertLess(session.budget.cost_reserved, 9.0)
        _, _, state = self._state(engine)
        for gid in (M01, M02):
            reserved = state["dispatched"][gid]["budget_reserved"]
            self.assertGreater(reserved["calls"], 0)
            self.assertGreater(reserved["cost"], 0.0)
            self.assertLess(reserved["calls"], 900)
            self.assertLess(reserved["cost"], 9.0)
        self.assertEqual(second["dispatch_blockers"][INTEG]["stage"], "readiness")

    def _prepare_pending_boot(self, engine, *, calls: int = 10, cost: float = 1.0):
        session, _, state = self._state(engine)
        task_ids = list(state["plan"]["groups"][BOOT]["task_ids"])
        engine.guard.reserve_dispatch(session.budget, est_calls=calls, est_cost=cost)
        state["dispatched"][BOOT] = {
            "group_id": BOOT,
            "group_kind": "bootstrap",
            "authorization_id": "auth-1",
            "event_id": "ev-1",
            "status": "DISPATCH_PENDING",
            "task_ids": task_ids,
            "budget_slice": {
                "calls_cap": calls,
                "cost_cap": cost,
                "per_attempt_call_cap": 40,
            },
            "budget_reserved": {"calls": calls, "cost": cost, "settled": False},
            "pending_event": {
                "event_id": "ev-1",
                "emitted_at": "2026-12-29T00:00:00Z",
                "payload": {"group_id": BOOT, "authorization_id": "auth-1"},
                "attachment": {},
            },
        }
        for tid in task_ids:
            session.tasks[tid].state = TaskStatus.RUNNING
        engine._save_e1_e8_state(PROJECT, state)
        engine.store.save_session(session)

    def test_r06_pending_409_terminal_failure_releases_and_reports_readiness(self):
        engine, channel = self._new_engine(cost_cap=1.0, call_cap=10)
        self._prepare_pending_boot(engine, calls=10, cost=1.0)
        failure = OrchestratorError("ERR_EXEC_CONFLICT", "stale binding conflict", {"http_status": 409})
        with patch.object(channel, "send_event", side_effect=failure):
            result = engine.dispatch_ready_groups(PROJECT)
        self.assertEqual(result["dispatched_groups"], [])
        error, = result["dispatch_errors"]
        self.assertEqual(error["code"], "ERR_EXEC_CONFLICT")
        self.assertEqual(error["http_status"], 409)
        self.assertIs(error["retryable"], False)
        # 下游未满足依赖的组必须报 readiness，而不是被在途组预算阻塞误报 budget。
        for gid in (M01, M02, INTEG):
            self.assertEqual(result["dispatch_blockers"][gid]["stage"], "readiness", gid)
        session, _, state = self._state(engine)
        rec = state["dispatched"][BOOT]
        self.assertEqual(rec["status"], "DISPATCH_REJECTED")
        self.assertNotIn("pending_event", rec)
        self.assertTrue(rec["budget_reserved"]["settled"])
        self.assertEqual(rec["last_dispatch_error"]["code"], "ERR_EXEC_CONFLICT")
        self.assertEqual(rec["last_dispatch_error"]["http_status"], 409)
        self.assertEqual(session.budget.calls_reserved, 0)
        self.assertEqual(session.budget.cost_reserved, 0.0)
        self.assertEqual(session.tasks["TECH-001"].state, TaskStatus.READY)

    def test_r06_transient_500_keeps_pending_and_reservation(self):
        engine, channel = self._new_engine(cost_cap=1.0, call_cap=10)
        self._prepare_pending_boot(engine, calls=10, cost=1.0)
        failure = OrchestratorError("ERR_EXEC_CONFLICT", "gateway timeout", {"http_status": 500})
        with patch.object(channel, "send_event", side_effect=failure):
            result = engine.dispatch_ready_groups(PROJECT)
        self.assertEqual(result["dispatched_groups"], [])
        error, = result["dispatch_errors"]
        self.assertIs(error["retryable"], True)
        session, _, state = self._state(engine)
        rec = state["dispatched"][BOOT]
        self.assertEqual(rec["status"], "DISPATCH_PENDING")
        self.assertIn("pending_event", rec)
        self.assertFalse(rec["budget_reserved"]["settled"])
        self.assertEqual(session.budget.calls_reserved, 10)
        self.assertAlmostEqual(session.budget.cost_reserved, 1.0, places=6)

    def test_r06_channel_mismatch_is_terminal_and_releases(self):
        engine, channel = self._new_engine(cost_cap=1.0, call_cap=10)
        self._prepare_pending_boot(engine, calls=10, cost=1.0)
        failure = OrchestratorError("ERR_EXEC_CHANNEL", "执行层通道不匹配: engine mismatch")
        with patch.object(channel, "send_event", side_effect=failure):
            result = engine.dispatch_ready_groups(PROJECT)
        error, = result["dispatch_errors"]
        self.assertIs(error["retryable"], False)
        session, _, state = self._state(engine)
        self.assertEqual(state["dispatched"][BOOT]["status"], "DISPATCH_REJECTED")
        self.assertTrue(state["dispatched"][BOOT]["budget_reserved"]["settled"])
        self.assertEqual(session.budget.calls_reserved, 0)
        self.assertEqual(session.budget.cost_reserved, 0.0)

    def test_r07_rework_sync_releases_group_reservation(self):
        engine, _ = self._new_engine(integration_owner="execution")
        session, _, state = self._state(engine)
        task_ids = list(state["plan"]["groups"][BOOT]["task_ids"])
        engine.guard.reserve_dispatch(session.budget, est_calls=4, est_cost=0.4)
        state["dispatched"][BOOT] = {
            "group_id": BOOT,
            "group_kind": "bootstrap",
            "authorization_id": "auth-1",
            "revision_seq": 2,
            "status": "TECH_ACCEPTED",
            "task_ids": task_ids,
            "budget_reserved": {"calls": 4, "cost": 0.4, "settled": False},
        }
        snap_groups = {
            BOOT: {
                "group_id": BOOT,
                "items": {
                    tid: {"versions": [{"sha256": "a" * 64}]}
                    for tid in task_ids
                },
                "blockers": list(task_ids),
                "rework_scope": {
                    "task_ids": list(task_ids),
                    "rework_generation": 3,
                },
            }
        }
        state["last_l3_integration_receipt"] = {
            "project_id": PROJECT,
            "spec_version": session.spec_version,
            "integration": {
                "owner": "execution",
                "state": "REWORK",
                "rework_generation": 3,
                "head_commit": None,
                "head_tree": None,
                "qa_final": None,
            },
            "plan": {"graph_sha256": "graph"},
            "groups": snap_groups,
        }
        engine._save_e1_e8_state(PROJECT, state)
        engine.store.save_session(session)
        engine._sync_l3_integration_qa_state(PROJECT, session, state)
        rec = state["dispatched"][BOOT]
        self.assertEqual(rec["status"], "REWORK_REQUESTED")
        self.assertEqual(sorted(rec["rework_task_ids"]), sorted(task_ids))
        self.assertTrue(rec["budget_reserved"]["settled"])
        self.assertEqual(session.budget.calls_reserved, 0)
        self.assertEqual(session.budget.cost_reserved, 0.0)
        reloaded = engine.get_session(PROJECT)
        self.assertEqual(reloaded.budget.calls_reserved, 0)
        self.assertEqual(reloaded.budget.cost_reserved, 0.0)

    def test_r07_cancel_running_releases_reservations_without_running_tasks(self):
        engine, _ = self._new_engine()
        session, _, state = self._state(engine)
        targets = []
        for idx, gid in enumerate((M01, M02, INTEG)):
            task_ids = list(state["plan"]["groups"][gid]["task_ids"])
            for tid in task_ids:
                session.tasks[tid].state = TaskStatus.PENDING
            calls, cost = idx + 2, 0.25 * (idx + 1)
            engine.guard.reserve_dispatch(session.budget, est_calls=calls, est_cost=cost)
            state["dispatched"][gid] = {
                "group_id": gid,
                "group_kind": "production",
                "authorization_id": f"auth-{idx}",
                "status": ("DISPATCH_PENDING", "DISPATCHED", "DELIVERED")[idx],
                "task_ids": task_ids,
                "budget_reserved": {"calls": calls, "cost": cost, "settled": False},
            }
            targets.append(gid)
        engine._save_e1_e8_state(PROJECT, state)
        engine.store.save_session(session)
        result = engine.control(PROJECT, "cancel_running")
        self.assertEqual(result["project_state"], "RUNNING")
        reloaded_session, _, reloaded_state = self._state(engine)
        self.assertEqual(reloaded_session.budget.calls_reserved, 0)
        self.assertEqual(reloaded_session.budget.cost_reserved, 0.0)
        for gid in targets:
            rec = reloaded_state["dispatched"][gid]
            self.assertEqual(rec["status"], "REWORK_REQUESTED")
            self.assertTrue(rec["budget_reserved"]["settled"])
            self.assertIn("revoked_at", rec)


class TestMockNarAndIntegFallback(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="batch-a2-mock-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _session_and_bundle(self):
        rt = StandaloneExecutionRuntime(
            {"state_root": str(self.root / "l3_state"), "test_mode": {"all_workers_mock": True}},
            base_dir=ROOT,
            force_mock=True,
        )
        self.addCleanup(rt.close)
        session = rt.load_handoff(
            FIXTURE, engine_plugin_id="web-canvas-ts", selection_source="test", _persist=False
        )
        bundle = load_handoff_bundle(FIXTURE)
        return session, bundle

    def test_p1_produce_nar_empty_links_boundaries_and_nar_l1_pass(self):
        session, bundle = self._session_and_bundle()
        nar_item = next(
            d for d in bundle.narrative_requirements.stage_deliverables if d.req_id == "NAR-001"
        )
        nar_item.linked_state_ids = []
        nar_item.trigger_event_ids = []
        nar_item.deliverable_spec = "所有玩家可见提示单句 ≤6 字，禁用语测试。"
        bundle.narrative_requirements.global_constraints["tone_samples"] = {
            "forbidden_examples": [{"line": "暂无文案", "reason": "测试禁用"}]
        }
        task = session.tasks["NAR-001"]
        ctx = pack_task_context(session, bundle, task)
        self.assertEqual(ctx["state_event_contract"]["states"], [])
        self.assertEqual(ctx["state_event_contract"]["events"], [])
        workdir = self.root / "nar_work"
        workdir.mkdir(parents=True, exist_ok=True)
        result = MockWorker(task.role).run(ctx, workdir, 30)
        self.assertTrue(result.ok and result.manifest is not None, result.error_message)
        rel = "game/data/narrative/nar-001/index.yaml"
        self.assertIn(rel, [f.path for f in result.manifest.files])
        data = yaml.safe_load((workdir / rel).read_text(encoding="utf-8"))
        items = data.get("items")
        self.assertIsInstance(items, list)
        self.assertTrue(items)
        entry = items[0]
        self.assertEqual(entry["line_id"], "NAR-001-L01")
        self.assertEqual(entry["req_id"], "NAR-001")
        self.assertEqual(entry["speaker"], "旁白")
        self.assertTrue(entry["text"])
        self.assertLessEqual(len(entry["text"]), 6)
        self.assertNotIn("暂无文案", entry["text"])
        self.assertEqual(entry["when"], {})
        self.assertEqual(entry["order"], 1)
        required = build_asset_schemas_contract().schemas["narrative_line"]["required"]
        self.assertEqual(_check_required_index_fields(items, required, "NAR"), [])
        report = run_level1_checks(
            session,
            bundle,
            task,
            result.manifest,
            workdir,
            [f.path for f in result.manifest.files],
            is_mock_mode=True,
        )
        self.assertTrue(report.passed, report.failed_checks)
        by_id = {rec.check_id: rec.result for rec in report.check_records}
        for cid in (
            "FILE.SCHEMA",
            "NAR.TEXT.LENGTH",
            "NAR.TEXT.FORBIDDEN",
            "NAR.INDEX.COVERAGE",
        ):
            self.assertEqual(by_id[cid], "PASS", cid)

    def test_p1_level1_still_rejects_empty_items_reverse_lock(self):
        session, bundle = self._session_and_bundle()
        task = session.tasks["NAR-001"]
        workdir = self.root / "empty_items"
        workdir.mkdir(parents=True, exist_ok=True)
        rel = "game/data/narrative/nar-001/index.yaml"
        target = workdir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("items: []\n", encoding="utf-8")
        digest = compute_file_sha256(target)
        manifest = ArtifactManifest(
            task_id="NAR-001",
            attempt=1,
            files=[ArtifactFile(path=rel, sha256=digest)],
        )
        report = run_level1_checks(
            session,
            bundle,
            task,
            manifest,
            workdir,
            [rel],
            is_mock_mode=True,
        )
        self.assertFalse(report.passed)
        self.assertTrue(
            any("缺少非空 items 列表" in msg for msg in report.failed_checks),
            report.failed_checks,
        )
        required = build_asset_schemas_contract().schemas["narrative_line"]["required"]
        errors = _check_required_index_fields([], required, "NAR")
        self.assertTrue(errors)
        self.assertIn("缺少非空 items 列表", errors[0])

    def test_p1_produce_nar_covers_requirement_links_missing_from_payload(self):
        workdir = self.root / "nar_links"
        workdir.mkdir(parents=True, exist_ok=True)
        ctx = {
            "task_id": "NAR-COPY-A1_trigger",
            "kind": "NAR",
            "requirement": {
                "req_id": "NAR-COPY-A1_trigger",
                "linked_state_ids": ["ST_X"],
                "trigger_event_ids": ["EVT_Y"],
                "deliverable_spec": "单句 ≤6 字",
            },
            "state_event_contract": {"states": [], "events": [], "inputs": []},
            "discipline_global_constraints": {},
            "writable_paths": ["game/data/narrative/nar-copy-a1_trigger/"],
        }
        MockWorker("narrative")._produce_nar(workdir, ctx)
        data = yaml.safe_load(
            (workdir / "game/data/narrative/nar-copy-a1_trigger/index.yaml").read_text(encoding="utf-8")
        )
        items = data["items"]
        self.assertGreaterEqual(len(items), 2)
        covered_states = {
            (it.get("when") or {}).get("state_condition", {}).get("state_id") for it in items
        }
        covered_events = {
            (it.get("when") or {}).get("event_trigger", {}).get("event_id") for it in items
        }
        self.assertIn("ST_X", covered_states)
        self.assertIn("EVT_Y", covered_events)
        for it in items:
            self.assertTrue(it["text"])
            self.assertLessEqual(len(it["text"]), 6)

    def test_produce_integ_infers_gdd_id_before_default_fallback(self):
        cases = [
            (
                "gdd_ref",
                {
                    "task_id": "INTEG-X",
                    "gdd_ref": "GDD-M03",
                    "gdd_module": {},
                    "requirement": {},
                    "state_event_contract": {"events": []},
                },
                "game/src/modules/gdd-m03/module_binding.json",
            ),
            (
                "task_id",
                {
                    "task_id": "INTEG-GDD-M04",
                    "gdd_module": {},
                    "requirement": {},
                    "state_event_contract": {"events": []},
                },
                "game/src/modules/gdd-m04/module_binding.json",
            ),
            (
                "req_id",
                {
                    "task_id": "INTEG-X",
                    "gdd_module": {},
                    "requirement": {"req_id": "INTEG-GDD-M05"},
                    "state_event_contract": {"events": []},
                },
                "game/src/modules/gdd-m05/module_binding.json",
            ),
            (
                "fallback",
                {
                    "task_id": "INTEG-RUNTIME",
                    "gdd_module": {},
                    "requirement": {},
                    "state_event_contract": {"events": []},
                },
                "game/src/modules/gdd-m01/module_binding.json",
            ),
        ]
        for label, ctx, expected_rel in cases:
            with self.subTest(case=label):
                workdir = self.root / f"integ_{label}"
                workdir.mkdir(parents=True, exist_ok=True)
                MockWorker("system")._produce_integ(workdir, ctx)
                self.assertTrue((workdir / expected_rel).is_file(), expected_rel)

    def test_offline_mock_full_flow_with_unbound_nar_copy_reaches_total_merge(self):
        handoff_dir = self.root / "handoff"
        shutil.copytree(FIXTURE, handoff_dir)
        nar_path = handoff_dir / "requirements" / "narrative_requirements.yaml"
        nar_doc = yaml.safe_load(nar_path.read_text(encoding="utf-8"))
        for req_id, title, spec in (
            ("NAR-COPY-GUIDE", "全局文案总则", "【整体文案基调】所有玩家可见提示单句 ≤6 字，无禁用样张。"),
            ("NAR-COPY-A1_trigger", "开场触发文案", "【开场简报】单句 ≤6 字，无禁用样张。"),
        ):
            nar_doc["stage_deliverables"].append(
                {
                    "req_id": req_id,
                    "title": title,
                    "linked_gdd_ref": "GDD-M01",
                    "priority": "P0",
                    "linked_state_ids": [],
                    "trigger_event_ids": [],
                    "canon_refs": [],
                    "deliverable_spec": spec,
                    "acceptance_criteria": ["玩家可见提示单句 ≤6 字且无禁用样张。"],
                }
            )
        nar_path.write_text(
            yaml.safe_dump(nar_doc, allow_unicode=True, sort_keys=False), encoding="utf-8"
        )
        _rehash_manifest(handoff_dir)
        rt = StandaloneExecutionRuntime(
            {
                "state_root": str(self.root / "l3_state"),
                "execution_reconcile_interval_seconds": 0,
                "test_mode": {"all_workers_mock": True},
            },
            base_dir=ROOT,
            force_mock=True,
        )
        self.addCleanup(rt.close)
        session = rt.load_handoff(
            handoff_dir, engine_plugin_id="html5-web", selection_source="test", _persist=False
        )
        self.assertIn("NAR-COPY-GUIDE", session.tasks)
        self.assertIn("NAR-COPY-A1_trigger", session.tasks)
        pid = session.project_id
        for _ in range(10):
            res = rt.autorun_wave(
                pid,
                max_parallel_groups=4,
                approve_pending=True,
                allow_live=False,
                max_workers_per_group=2,
            )
            snap = rt.get_snapshot(pid)
            groups = snap.get("groups") or {}
            plan_groups = (snap.get("plan") or {}).get("groups") or []
            if groups and all(
                (g.get("delivery") or {}).get("status") == "MILESTONE_ACTIVE"
                for g in groups.values()
            ) and len(groups) >= len(plan_groups):
                break
            if not res.get("wave_groups") and not res.get("delivered_groups"):
                self.fail(f"mock flow stalled: {res}")
        snap = rt.get_snapshot(pid)
        groups = snap.get("groups") or {}
        self.assertTrue(groups)
        for gid, grp in groups.items():
            self.assertEqual(
                (grp.get("delivery") or {}).get("status"),
                "MILESTONE_ACTIVE",
                gid,
            )
            for tid, item in (grp.get("items") or {}).items():
                self.assertNotEqual(item.get("state"), "WAITING_DISPOSITION", (gid, tid))
        for tid in ("NAR-COPY-GUIDE", "NAR-COPY-A1_trigger"):
            owner = next(
                grp for grp in groups.values()
                if tid in ((grp.get("items") or {}))
            )
            item = owner["items"][tid]
            self.assertEqual(item["state"], "APPROVED")
            checks = (item.get("artifact") or {}).get("checks") or []
            l1 = next((c for c in checks if c.get("check_id") == "NAR.L1.v1"), None)
            self.assertIsNotNone(l1, f"{tid} missing NAR.L1.v1")
            self.assertEqual(l1.get("result"), "PASS", f"{tid}: {l1}")
        integ = snap.get("integration") or {}
        counts = integ.get("counts") or {}
        self.assertGreaterEqual(int(counts.get("merged") or 0), len(groups))


if __name__ == "__main__":
    unittest.main()
