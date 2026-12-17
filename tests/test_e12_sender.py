"""E12 发送端测试：execution_plane.schedule_pressure + service.emit_status_report。

覆盖三层：
1. build_schedule_pressure 口径（估时求和 / item_states 映射 / 非法 available）。
2. emit_status_report 平铺压力字段、旧报告兼容、节流去重（force 可绕过）。
3. 端到端：压力报告经 InMemoryExecutionChannel.push_from_execution 以
   execution_status_report 事件进 engine.sync_execution，真触发 descoping 减重
   （未开工 P2 降档、P0/核心受保护、已开工 EXECUTING 不减），且降档进入
   ds.quality_directives；下一次 dispatch 的 E1 payload 带 quality_directives
   （fixture 下首派为 TG-BOOTSTRAP-TECH、无生产任务，其 tiers 切片为空，
   故降档任务的指令以 ds.quality_directives 输出断言，dispatch 仅断言 schema）。

fixture 构造沿用 tests/test_descoping.py（最小 TaskRecord/SessionState）与
tests/test_engine_descoping_flow.py（engine + xiyou fixture + _mark_module）。
不联网、不调真 API（engine force_mock）。
"""
from __future__ import annotations

import copy
import json
import math
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_V2 = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.1.0"
NOW = "2026-12-17T23:00:00Z"

from execution_plane.schedule_pressure import build_schedule_pressure
from execution_plane.service import ExecutionService
from orchestrator import architecture_planner as ap
from orchestrator import descoping as ds
from orchestrator.engine import OrchestratorEngine
from orchestrator.execution_channel import InMemoryExecutionChannel
from orchestrator.schemas import SessionState, TaskKind, TaskRecord, TaskStatus
from se_contracts.state_owner import force_rmtree


# ---------------------------------------------------------------------------
# 构造辅助
# ---------------------------------------------------------------------------

def T(tid, est, *, delay=0.0, prio="P2", kind="SYS", state="PENDING"):
    return TaskRecord(
        task_id=tid,
        title="T-" + tid,
        kind=TaskKind(kind),
        dev_stage="S",
        role="dev",
        priority=prio,
        estimate_hours=est,
        delay_hours=delay,
        state=TaskStatus(state),
    )


def make_session(tasks, project_id="PRJ-E12", spec_version="v1"):
    return SessionState(
        project_id=project_id,
        spec_version=spec_version,
        canonical_sha256="x",
        scope_tier="A",
        handoff_dir="handoff",
        lead_pillars=["gameplay"],
        tasks={t.task_id: t for t in tasks},
    )


def make_plan(items):
    """items: [(task_id, source_task_id, state)] -> 执行计划 dict（dispatched/items 形态）。"""
    return {
        "dispatched": {
            "TG-1": {
                "group_id": "TG-1",
                "items": {
                    tid: {"task_id": tid, "source_task_id": src, "state": state}
                    for tid, src, state in items
                },
            }
        },
        "paused_by_orchestrator": False,
    }


# ---------------------------------------------------------------------------
# 1. build_schedule_pressure 口径
# ---------------------------------------------------------------------------

class BuildSchedulePressureTests(unittest.TestCase):
    def test_fields_and_estimated_excludes_completed(self):
        sess = make_session([
            T("A", 4.0, delay=1.0),                                  # QUEUED，未完成：5
            T("B", 6.0, delay=0.5, state="RUNNING"),                 # EXECUTING，未完成：6.5
            T("C", 10.0, delay=2.0, state="SUCCEEDED"),              # APPROVED，已完成：排除
            T("D", 3.0, state="SUCCEEDED"),                          # session 已完成：排除
        ])
        plan = make_plan([
            ("A", "A", "QUEUED"),
            ("B", "B", "EXECUTING"),
            ("C", "C", "APPROVED"),
            ("D", "D", "QUEUED"),  # L3 还没更新，但 L2 已 SUCCEEDED，不得计入剩余工时
        ])
        rep = build_schedule_pressure(sess, plan, 8.0, note="时间不够", now=NOW)
        self.assertIsNotNone(rep)
        self.assertEqual(rep["available_hours"], 8.0)
        self.assertAlmostEqual(rep["estimated_remaining_hours"], 11.5, places=6)
        self.assertEqual(rep["item_states"]["A"], "QUEUED")
        self.assertEqual(rep["item_states"]["B"], "EXECUTING")
        self.assertEqual(rep["item_states"]["C"], "APPROVED")
        self.assertEqual(rep["note"], "时间不够")
        self.assertEqual(rep["reported_at"], NOW)
        self.assertIn("velocity", rep)

    def test_item_states_keyed_by_source_task_id(self):
        # 派生落地 item（SYS-LND-NAR-001）的状态应挂到源任务 NAR-001 名下，
        # 且不得以派生 id 冒充任务出现在 item_states 里。
        sess = make_session([T("NAR-001", 2.0, kind="NAR"), T("SYS-001", 5.0)])
        plan = make_plan([
            ("NAR-001", "NAR-001", "APPROVED"),
            ("SYS-LND-NAR-001", "NAR-001", "QUEUED"),
            ("SYS-001", "SYS-001", "QUEUED"),
        ])
        rep = build_schedule_pressure(sess, plan, 10.0, now=NOW)
        self.assertNotIn("SYS-LND-NAR-001", rep["item_states"])
        self.assertIn("NAR-001", rep["item_states"])
        self.assertEqual(rep["item_states"]["SYS-001"], "QUEUED")
        # 源任务已 APPROVED：其估时不计入剩余（派生 item 不重复计估时）
        self.assertAlmostEqual(rep["estimated_remaining_hours"], 5.0, places=6)

    def test_undispatched_task_counts_as_queued_remaining(self):
        # 尚未派发的未完成任务是减重的主要对象：必须计入 estimated 且视为 QUEUED。
        sess = make_session([T("A", 4.0), T("B", 6.0, delay=1.0)])
        plan = make_plan([("A", "A", "EXECUTING")])
        rep = build_schedule_pressure(sess, plan, 5.0, now=NOW)
        self.assertAlmostEqual(rep["estimated_remaining_hours"], 11.0, places=6)
        self.assertEqual(rep["item_states"].get("B", "QUEUED"), "QUEUED")
        self.assertEqual(rep["item_states"]["A"], "EXECUTING")

    def test_no_plan_all_queued(self):
        sess = make_session([T("A", 4.0), T("B", 6.0, state="SUCCEEDED")])
        rep = build_schedule_pressure(sess, None, 5.0, now=NOW)
        self.assertAlmostEqual(rep["estimated_remaining_hours"], 4.0, places=6)
        self.assertEqual(rep["item_states"].get("A", "QUEUED"), "QUEUED")

    def test_all_completed_estimated_zero(self):
        sess = make_session([T("A", 4.0, state="SUCCEEDED"), T("B", 6.0, state="SKIPPED")])
        plan = make_plan([("A", "A", "APPROVED"), ("B", "B", "APPROVED")])
        rep = build_schedule_pressure(sess, plan, 5.0, now=NOW)
        self.assertAlmostEqual(rep["estimated_remaining_hours"], 0.0, places=6)

    def test_invalid_available_rejected(self):
        sess = make_session([T("A", 4.0)])
        plan = make_plan([("A", "A", "QUEUED")])
        # 实现行为（schedule_pressure.validate_available_hours）：非法一律抛 ValueError，
        # 不静默钳制/强转——错误可用工时会驱动错误减重。
        for bad in (None, 0, 0.0, -1.0, "8", True, math.nan, math.inf):
            with self.subTest(available=bad):
                with self.assertRaises(ValueError):
                    build_schedule_pressure(sess, plan, bad, now=NOW)


# ---------------------------------------------------------------------------
# 2. emit_status_report：平铺 / 旧兼容 / 节流去重
# ---------------------------------------------------------------------------

class EmitStatusReportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="rjgc_e12_emit_"))
        self.addCleanup(force_rmtree, self.tmp)
        self.svc = ExecutionService(self.tmp / "exec")
        self.sess = make_session([
            T("A", 4.0, delay=1.0),
            T("B", 6.0, state="RUNNING"),
            T("C", 10.0, state="SUCCEEDED"),
        ])
        plan = make_plan([("A", "A", "QUEUED"), ("B", "B", "EXECUTING"), ("C", "C", "APPROVED")])
        with closing(self.svc._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self.svc._save(db, (self.sess.project_id, self.sess.spec_version), plan)

    def _report_events(self):
        with closing(sqlite3.connect(self.svc.database)) as db:
            rows = db.execute(
                "SELECT event FROM execution_events WHERE project_id=? AND spec_version=? ORDER BY seq",
                (self.sess.project_id, self.sess.spec_version),
            ).fetchall()
        events = [json.loads(r[0]) for r in rows]
        return [e for e in events if e.get("event_type") == "execution_status_report"]

    def test_pressure_fields_flattened_into_report(self):
        rep = self.svc.emit_status_report(self.sess, None, available_hours=8.0, note="赶工")
        # 旧字段保留
        self.assertEqual(rep["project_id"], self.sess.project_id)
        self.assertEqual(rep["spec_version"], self.sess.spec_version)
        self.assertIn("capacity", rep)
        self.assertIn("paused", rep)
        self.assertIn("active_freezes", rep)
        self.assertIn("reported_at", rep)
        # 压力字段平铺在报告顶层（编排层 _maybe_auto_descope_locked 按顶层读）
        self.assertEqual(rep["available_hours"], 8.0)
        self.assertAlmostEqual(rep["estimated_remaining_hours"], 11.0, places=6)
        self.assertEqual(rep["item_states"]["A"], "QUEUED")
        self.assertEqual(rep["item_states"]["B"], "EXECUTING")
        self.assertEqual(rep["item_states"]["C"], "APPROVED")
        self.assertEqual(rep["note"], "赶工")
        self.assertIn("velocity", rep)
        # 事件真落库且 payload 与返回一致
        events = self._report_events()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["payload"]["available_hours"], 8.0)
        self.assertAlmostEqual(events[0]["payload"]["estimated_remaining_hours"], 11.0, places=6)

    def test_no_available_keeps_old_report_shape(self):
        rep = self.svc.emit_status_report(self.sess, None)
        self.assertIn("capacity", rep)
        self.assertNotIn("available_hours", rep)
        self.assertNotIn("estimated_remaining_hours", rep)
        self.assertNotIn("item_states", rep)
        self.assertEqual(len(self._report_events()), 1)

    def test_identical_pressure_throttled_changed_pressure_sent(self):
        # 实现语义：节流只抑制压力字段，旧式报告照常发出；
        # force 绕过 1h 窗口但不绕过 60s 同签名去重。
        first = self.svc.emit_status_report(self.sess, None, available_hours=8.0, note="赶工")
        self.assertTrue(first["pressure_included"])
        self.assertFalse(first["pressure_suppressed"])

        second = self.svc.emit_status_report(self.sess, None, available_hours=8.0, note="赶工")
        self.assertFalse(second["pressure_included"])
        self.assertTrue(second["pressure_suppressed"])
        self.assertNotIn("available_hours", second)

        forced = self.svc.emit_status_report(
            self.sess, None, available_hours=8.0, note="赶工", force=True
        )
        self.assertTrue(forced["pressure_suppressed"], "force 不应绕过 60s 同签名去重")

        changed = self.svc.emit_status_report(self.sess, None, available_hours=6.0, note="赶工")
        self.assertTrue(changed["pressure_included"])
        self.assertEqual(changed["available_hours"], 6.0)

        # 四次调用四条事件；只有首尾两条 payload 带压力字段，
        # 且 pressure_included/suppressed 只是返回值标记、不上 wire。
        events = self._report_events()
        self.assertEqual(len(events), 4)
        with_pressure = [e for e in events if "available_hours" in e["payload"]]
        self.assertEqual([e["payload"]["available_hours"] for e in with_pressure], [8.0, 6.0])
        for e in events:
            self.assertNotIn("pressure_included", e["payload"])
            self.assertNotIn("pressure_suppressed", e["payload"])

    def test_invalid_explicit_available_raises_and_emits_nothing(self):
        with self.assertRaises(ValueError):
            self.svc.emit_status_report(self.sess, None, available_hours=-1.0)
        self.assertEqual(self._report_events(), [])


# ---------------------------------------------------------------------------
# 3. 端到端：E12 报告 -> sync_execution -> descoping 真减重
# ---------------------------------------------------------------------------

def _make_engine(tmp: Path):
    channel = InMemoryExecutionChannel(blob_root=tmp / "blobs")
    cfg = {
        "state_root": str(tmp / "state"),
        "workspace_root": str(tmp / "workspace"),
        "ingest": {"auxiliary_files": "compat"},
        "qa_model": {"mode": "mock", "vision": True, "timeout_sec": 60},
        "policy": {"max_attempts": 3, "human_spot_check": [], "oversized_task_hours": 16},
        "budget": {"project_cost_cap": 50.0, "project_call_cap": 2000, "per_attempt_call_cap": 40},
        "estimation": {"mode": "baseline", "rework_ratio": 0.5},
        "test_mode": {"all_workers_mock": True},
        "dag_architect": {"mode": "api", "enabled": True, "provider": "magpie", "model": "auto/glm-5.4"},
        "descoping": {
            "enabled": True,
            "max_steps_per_task": 3,
            "max_descoped_ratio": 0.5,
            "max_q0_ratio": 0.25,
        },
    }
    eng = OrchestratorEngine(cfg, base_dir=ROOT, force_mock=True, channel=channel)
    session, _mode = eng.load_project(FIXTURE_V2, auxiliary_mode="compat", force_new_project=True)
    return eng, session.project_id


def _mark_module(eng, pid, module_id, priority, *, core=False):
    arch = eng.get_architecture(pid)
    plan = copy.deepcopy(arch["plan"])
    meta = copy.deepcopy(arch["meta"])
    for mod in plan["modules"]:
        if mod["module_id"] == module_id:
            mod["core"] = core
    ids = []
    for task in plan["tasks"]:
        if task["module_id"] == module_id:
            task["priority"] = priority
            ids.append(task["task_id"])
    ap.save_architecture(eng._architecture_path(pid), ap.ArchitecturePlanResult(plan=plan, meta=meta))
    session = eng.get_session(pid)
    for tid in ids:
        session.tasks[tid].priority = priority
    eng.store.save_session(session)
    return sorted(ids)


class E12EndToEndDescopingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="rjgc_e12_e2e_"))
        self.addCleanup(force_rmtree, self.tmp)
        self.eng, self.pid = _make_engine(self.tmp)
        # M01/M03 非核心 P2（SYS-001/SYS-002 在两条并行关键路径上），其余保持 P0/核心。
        ids = _mark_module(self.eng, self.pid, "M01", "P2", core=False) + _mark_module(
            self.eng, self.pid, "M03", "P2", core=False
        )
        self.assertEqual(sorted(ids), ["NAR-001", "NAR-002", "SYS-001", "SYS-002"])

    def _push_and_sync(self, report):
        session = self.eng.get_session(self.pid)
        self.eng.channel.push_from_execution(
            self.pid, session.spec_version, "execution_status_report", report
        )
        return self.eng.sync_execution(self.pid)

    def _pressure_report(self, *, available=19.0, item_overrides=None):
        session = self.eng.get_session(self.pid)
        items = [(tid, tid, "QUEUED") for tid in session.tasks]
        plan = make_plan(items)
        if item_overrides:
            for tid, state in item_overrides.items():
                plan["dispatched"]["TG-1"]["items"][tid]["state"] = state
        # estimated 为全部未完成任务估时和（60h）；descoping 按关键路径口径
        # 封顶有效预计（CP=20h），故 available 须 <20 才形成缺口（此处缺口 1h，
        # 与 test_engine_descoping_flow 的 19/20 同口径）。
        report = build_schedule_pressure(session, plan, available, note="e2e", now=NOW)
        self.assertLess(report["available_hours"], report["estimated_remaining_hours"])
        return report

    def test_pressure_report_descopes_unstarted_p2_protects_p0_core(self):
        report = self._pressure_report()
        self.assertLess(report["available_hours"], report["estimated_remaining_hours"])
        self.assertEqual(report["item_states"]["SYS-001"], "QUEUED")
        self.assertEqual(report["item_states"]["SYS-002"], "QUEUED")

        result = self._push_and_sync(report)
        self.assertEqual(result["received_status_reports"], 1)
        self.assertEqual(result["errors"], [])

        tiers = self.eng.get_descoping(self.pid)["state"]["tiers"]
        # 未开工 P2 真减重（与 test_engine_descoping_flow 同口径：双双 Q3->Q2）
        self.assertEqual(tiers["SYS-001"]["tier"], "Q2")
        self.assertEqual(tiers["SYS-002"]["tier"], "Q2")
        # 保护规则：P0/核心任务一律不减，非关键叶子 NAR 也不减
        session = self.eng.get_session(self.pid)
        for tid, task in session.tasks.items():
            if task.priority == "P0":
                self.assertNotIn(tid, tiers, f"P0 任务 {tid} 被减重")
        self.assertNotIn("NAR-001", tiers)
        self.assertNotIn("NAR-002", tiers)
        self.assertLessEqual(set(tiers), {"SYS-001", "SYS-002"})

        # 降档进入执行面指令
        arch_plan = self.eng.get_architecture(self.pid)["plan"]
        state = ds.load_state(self.eng.store.state_root, self.pid)
        qd = ds.quality_directives(arch_plan, state, task_ids=["SYS-001", "SYS-002"])
        self.assertEqual(qd["schema_version"], "quality-directives/v1")
        self.assertEqual(qd["tiers"]["SYS-001"]["tier"], "Q2")
        self.assertEqual(qd["tiers"]["SYS-002"]["tier"], "Q2")
        self.assertIn("instructions", qd["tiers"]["SYS-001"])

        # 下一次 dispatch 的 E1 payload 带 quality_directives。
        # fixture 首派为 TG-BOOTSTRAP-TECH（无生产任务），其 tiers 切片为空；
        # 含降档任务的组需 bootstrap 交付后才派，故此处只断言 schema 随派单下发。
        self.eng.apply_gate_decision(self.pid, "G1", {"option": "confirm"})
        dispatched = self.eng.dispatch_ready_groups(self.pid)
        self.assertIn("TG-BOOTSTRAP-TECH", dispatched.get("dispatched_groups") or [])
        payload = None
        for rec in getattr(self.eng.channel, "sent_events", []) or []:
            ev = rec.get("event") or {}
            if ev.get("event_type") == "group_dispatched":
                pl = ev.get("payload") or {}
                if pl.get("group_id") == "TG-BOOTSTRAP-TECH":
                    payload = pl
                    break
        self.assertIsNotNone(payload, "bootstrap group_dispatched payload not found")
        self.assertEqual(payload["quality_directives"]["schema_version"], "quality-directives/v1")
        self.assertEqual(payload["quality_directives"]["tiers"], {})

    def test_executing_p2_not_descoped(self):
        report = self._pressure_report(item_overrides={"SYS-001": "EXECUTING"})
        result = self._push_and_sync(report)
        self.assertEqual(result["received_status_reports"], 1)
        tiers = self.eng.get_descoping(self.pid)["state"]["tiers"]
        self.assertNotIn("SYS-001", tiers, "已开工 EXECUTING 任务被减重")

    def test_old_report_without_available_triggers_no_descoping(self):
        old_report = {
            "project_id": self.pid,
            "reported_at": NOW,
            "capacity": {"budget": {"calls_used": 0, "cost_used": 0.0}},
            "paused": False,
            "active_freezes": 0,
        }
        result = self._push_and_sync(old_report)
        self.assertEqual(result["received_status_reports"], 1)
        got = self.eng.get_descoping(self.pid)
        self.assertEqual(got["state"]["tiers"], {})
        self.assertEqual(got["summary"]["descoped_count"], 0)


if __name__ == "__main__":
    unittest.main()
