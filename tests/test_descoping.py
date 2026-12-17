"""减重（task descoping）模块与 cpm 工时覆盖的单元测试。

纯内存：构造最小 TaskRecord / SessionState（以及一个 SimpleNamespace 兼容性子例）；
只有状态落盘测试使用 tempfile.TemporaryDirectory，不写真实 .orchestrator、不联网。
"""

from __future__ import annotations

import copy
import json
import os
import tempfile
import unittest
from types import SimpleNamespace

from orchestrator import cpm
from orchestrator import descoping as ds
from orchestrator.schemas import SessionState, TaskKind, TaskRecord, TaskStatus

NOW = "2026-12-17T07:00:00Z"
NOW2 = "2026-12-17T08:00:00Z"
PROJECT = "PRJ-TEST"

CFG_OPEN = {"descoping": {"max_descoped_ratio": 1.0}}
CFG3 = {"descoping": {"max_descoped_ratio": 1.0, "max_steps_per_task": 3}}
CFG3_Q0_25 = {"descoping": {"max_descoped_ratio": 1.0, "max_steps_per_task": 3, "max_q0_ratio": 0.25}}
CFG3_Q0_50 = {"descoping": {"max_descoped_ratio": 1.0, "max_steps_per_task": 3, "max_q0_ratio": 0.5}}
CFG3_Q0_10 = {"descoping": {"max_descoped_ratio": 1.0, "max_steps_per_task": 3, "max_q0_ratio": 0.1}}

MOD_GAME = {"module_id": "M-GAME", "core": False, "pillar": "gameplay", "priority": "P1"}
MOD_CORE = {"module_id": "M-CORE", "core": True, "pillar": "gameplay", "priority": "P0"}

SUBSTEPS = ["写实现", "写测试", "补表现"]
ACCEPTANCE = ["验收A", "验收B"]


# ---------------------------------------------------------------------------
# 构造辅助
# ---------------------------------------------------------------------------


def T(tid, est, prio="P2", kind="SYS", state="PENDING", deps=()):
    """最小 TaskRecord（默认 P2 / SYS / PENDING）。"""
    return TaskRecord(
        task_id=tid,
        title="T-" + tid,
        kind=TaskKind(kind),
        dev_stage="S",
        role="dev",
        priority=prio,
        estimate_hours=est,
        state=TaskStatus(state),
        depends_on=list(deps),
    )


def make_world(tasks, core=()):
    """返回 (SessionState, architecture)；core 里的 task 归到 core 模块 M-CORE，其余归 M-GAME。"""
    core_set = set(core)
    sess = SessionState(
        project_id=PROJECT,
        spec_version="v1",
        canonical_sha256="x",
        scope_tier="A",
        handoff_dir="handoff",
        lead_pillars=["gameplay"],
        tasks={t.task_id: t for t in tasks},
    )
    modules = [dict(MOD_GAME), dict(MOD_CORE)]
    arch_tasks = []
    for t in tasks:
        arch_tasks.append(
            {
                "task_id": t.task_id,
                "module_id": "M-CORE" if t.task_id in core_set else "M-GAME",
                "title": "Arch " + t.task_id,
                "priority": t.priority,
                "kind": t.kind.value,
                "estimate_hours": t.estimate_hours,
                "substeps": list(SUBSTEPS),
                "acceptance_focus": list(ACCEPTANCE),
            }
        )
    arch = {"lead_pillars": ["gameplay"], "modules": modules, "tasks": arch_tasks}
    return sess, arch


def report(available, estimated, item_states=None):
    rep = {
        "reported_at": NOW,
        "available_hours": available,
        "estimated_remaining_hours": estimated,
        "note": "unit-test",
    }
    if item_states is not None:
        rep["item_states"] = item_states
    return rep


def plan(sess, arch, rep, *, config=CFG_OPEN, state=None, now=NOW):
    return ds.plan_descoping(sess, arch, rep, config=config, state=state, now=now)


def pairs(changes):
    return [(c["task_id"], c["from_tier"], c["to_tier"]) for c in changes]


def forbidden_map(out):
    return {(f["task_id"], f["to_tier"]): f["reason"] for f in out["forbidden"]}


def snapshot(sess):
    """记录 session 全部任务的排程/状态字段，用于断言"纯函数不修改 session"。"""
    return {
        tid: (
            t.state,
            t.estimate_hours,
            t.delay_hours,
            t.es,
            t.ef,
            t.ls,
            t.lf,
            t.slack,
            t.is_critical,
            t.on_main_critical_path,
            t.resource_wait_hours,
        )
        for tid, t in sess.tasks.items()
    }


# ---------------------------------------------------------------------------
# ① 无缺口 / ② 报告无效
# ---------------------------------------------------------------------------


class WithinBudgetTests(unittest.TestCase):
    def test_within_budget_applies_nothing(self):
        sess, arch = make_world([T("A", 4.0), T("B", 6.0, deps=("A",))])
        before = snapshot(sess)
        st0 = ds.empty_state(PROJECT, "v1")
        st, out = plan(sess, arch, report(12.0, 10.0), state=st0)

        self.assertEqual(out["status"], "within_budget")
        self.assertEqual(out["gap_before_hours"], -2.0)
        self.assertEqual(out["gap_after_hours"], -2.0)
        self.assertEqual(out["residual_gap_hours"], -2.0)
        self.assertEqual(out["cp_before_hours"], 10.0)
        self.assertEqual(out["cp_after_hours"], 10.0)
        self.assertEqual(out["cp_gain_hours"], 0.0)
        self.assertEqual(out["available_hours"], 12.0)
        self.assertEqual(out["estimated_remaining_hours"], 10.0)
        self.assertEqual(out["applied"], [])
        self.assertEqual(out["pending"], [])
        self.assertIsNone(out["proposal"])
        self.assertIsNone(out["proposal_id"])
        self.assertEqual(out["descoped_count"], 0)
        self.assertEqual(out["descoped_ratio"], 0.0)
        self.assertEqual(out["quota_max"], 2)  # floor(1.0 * 2)
        self.assertEqual(out["report_echo"], report(12.0, 10.0))
        self.assertEqual(out["decided_at"], NOW)
        self.assertIn("within_budget", out["message"])

        self.assertEqual(st["tiers"], {})
        self.assertEqual(st["seq"], 0)
        self.assertEqual(st["proposals"], [])
        self.assertEqual(st["history"], [])
        self.assertEqual(st["last_outcome"]["status"], "within_budget")
        self.assertEqual(st["summary"]["descoped_count"], 0)

        # 纯函数：入参 state / session 不被修改
        self.assertEqual(st0, ds.empty_state(PROJECT, "v1"))
        self.assertEqual(snapshot(sess), before)

    def test_within_budget_keeps_existing_tiers(self):
        sess, arch = make_world([T("A", 4.0), T("B", 6.0, deps=("A",))])
        state = ds.empty_state(PROJECT, "v1")
        state["tiers"]["B"] = {
            "tier": "Q2",
            "from": "Q3",
            "steps": 1,
            "authorization": "auto",
            "updated_at": "2026-12-17T06:00:00Z",
        }
        original = copy.deepcopy(state)
        st, out = plan(sess, arch, report(12.0, 10.0), state=state)

        self.assertEqual(out["status"], "within_budget")
        self.assertEqual(out["applied"], [])
        self.assertEqual(out["pending"], [])
        self.assertEqual(out["descoped_count"], 1)
        self.assertEqual(out["descoped_ratio"], 0.5)
        self.assertEqual(st["tiers"]["B"]["tier"], "Q2")
        self.assertEqual(st["tiers"]["B"]["updated_at"], "2026-12-17T06:00:00Z")
        # 不原地改入参 state
        self.assertEqual(state, original)
        self.assertIsNot(st, state)
        self.assertEqual(st["last_outcome"]["status"], "within_budget")
        # 已降档任务的工时覆盖仍可用
        self.assertEqual(ds.duration_overrides(arch, st), {"B": 4.8})


class InvalidReportTests(unittest.TestCase):
    def _state_with_existing_tier(self):
        state = ds.empty_state(PROJECT, "v1")
        state["tiers"]["B"] = {
            "tier": "Q2",
            "from": "Q3",
            "steps": 1,
            "authorization": "auto",
            "updated_at": "2026-12-17T06:00:00Z",
        }
        return state

    def test_old_style_report_is_invalid_and_changes_nothing(self):
        sess, arch = make_world([T("A", 4.0), T("B", 6.0, deps=("A",))])
        state = self._state_with_existing_tier()
        original = copy.deepcopy(state)
        before = snapshot(sess)
        old_report = {"capacity": {"available": 0.5}, "paused": False, "active_freezes": []}

        st, out = plan(sess, arch, old_report, state=state)

        self.assertEqual(out["status"], "invalid_report")
        self.assertFalse(out["report_valid"])
        self.assertTrue(out["errors"])
        joined = " ".join(out["errors"])
        self.assertIn("available_hours", joined)
        self.assertIn("estimated_remaining_hours", joined)
        self.assertEqual(out["applied"], [])
        self.assertEqual(out["pending"], [])
        self.assertIsNone(out["proposal"])
        self.assertEqual(out["report_echo"], old_report)
        # 不因无效报告改档、不建提案、不推进 seq；cp 用现有档位计算且前后一致
        self.assertEqual(st["tiers"], original["tiers"])
        self.assertEqual(st["seq"], 0)
        self.assertEqual(st["proposals"], [])
        self.assertEqual(st["history"], [])
        self.assertEqual(st["last_outcome"]["status"], "invalid_report")
        self.assertEqual(out["cp_before_hours"], 8.8)  # A 4.0 + B 6.0*0.8
        self.assertEqual(out["cp_after_hours"], 8.8)
        self.assertEqual(out["cp_gain_hours"], 0.0)
        self.assertEqual(out["descoped_count"], 1)
        # 入参不被修改
        self.assertEqual(state, original)
        self.assertEqual(snapshot(sess), before)

    def test_various_invalid_reports(self):
        sess, arch = make_world([T("A", 4.0), T("B", 6.0, deps=("A",))])
        state = self._state_with_existing_tier()
        original = copy.deepcopy(state)
        bad_reports = [
            None,
            {},
            {"available_hours": 9},
            {"available_hours": 0, "estimated_remaining_hours": 12},
            {"available_hours": -1, "estimated_remaining_hours": 12},
            {"available_hours": "x", "estimated_remaining_hours": 12},
            {"available_hours": 9, "estimated_remaining_hours": -2},
            {"available_hours": 9, "estimated_remaining_hours": "many"},
            {"available_hours": 9, "estimated_remaining_hours": 12, "item_states": ["A"]},
            {"available_hours": 9, "estimated_remaining_hours": 12, "item_states": "A:QUEUED"},
            {"available_hours": True, "estimated_remaining_hours": 12},
            {"available_hours": 9, "estimated_remaining_hours": float("nan")},
            ["available_hours", 9, 12],
        ]
        for bad in bad_reports:
            with self.subTest(report=repr(bad)):
                st, out = plan(sess, arch, bad, state=state)
                self.assertEqual(out["status"], "invalid_report")
                self.assertTrue(out["errors"])
                self.assertEqual(out["errors"], list(out["errors"]))
                self.assertFalse(out["report_valid"])
                self.assertEqual(out["applied"], [])
                self.assertEqual(out["pending"], [])
                self.assertIsNone(out["proposal"])
                self.assertIsNone(out["proposal_id"])
                self.assertEqual(out["report_echo"], bad)
                self.assertEqual(st["tiers"], original["tiers"])
                self.assertEqual(st["proposals"], original["proposals"])
                self.assertEqual(st["seq"], original["seq"])
                self.assertEqual(st["last_outcome"]["status"], "invalid_report")
                self.assertEqual(state, original)

    def test_report_without_item_states_is_valid(self):
        sess, arch = make_world([T("A", 4.0), T("B", 6.0, deps=("A",))])
        st, out = plan(sess, arch, report(9.0, 10.0))
        self.assertEqual(out["status"], "auto_resolved")
        self.assertNotIn("item_states", out["report_echo"])


# ---------------------------------------------------------------------------
# ③ 自动降档 + 迭代重算 CPM + 质量指令/工时系数
# ---------------------------------------------------------------------------


class AutoDescopingTests(unittest.TestCase):
    def test_single_task_multistep_and_directives(self):
        sess, arch = make_world([T("A", 8.0), T("B", 1.0), T("C", 1.0)])
        before = snapshot(sess)
        st, out = plan(sess, arch, report(6.0, 8.0, {"A": "QUEUED"}))

        self.assertEqual(out["status"], "auto_resolved")
        self.assertEqual(out["cp_before_hours"], 8.0)
        self.assertEqual(out["cp_after_hours"], 4.4)
        self.assertEqual(out["cp_gain_hours"], 3.6)
        self.assertEqual(out["gap_before_hours"], 2.0)
        self.assertEqual(out["gap_after_hours"], -1.6)
        self.assertEqual(out["residual_gap_hours"], -1.6)
        self.assertEqual(out["total_hours_before"], 10.0)
        self.assertEqual(out["total_hours_after"], 6.4)
        self.assertEqual(out["total_saved_hours"], 3.6)
        self.assertEqual(out["descoped_count"], 1)
        self.assertEqual(out["descoped_ratio"], 0.3333)
        self.assertEqual(out["quota_max"], 3)
        self.assertEqual(out["q0_count"], 0)
        self.assertEqual(out["q0_cap"], 1)
        self.assertEqual(out["steps_used"], 2)
        self.assertEqual(out["total_step_cap"], 6)
        self.assertEqual(out["production_count"], 3)
        self.assertEqual(out["pending"], [])
        self.assertIsNone(out["proposal"])

        # 同一任务在一次调用里连续降两档：Q3→Q2→Q1，逐步计工时
        self.assertEqual(pairs(out["applied"]), [("A", "Q3", "Q2"), ("A", "Q2", "Q1")])
        a0, a1 = out["applied"]
        self.assertEqual(a0["authorization"], "auto")
        self.assertEqual(a0["factor"], 0.8)
        self.assertEqual(a0["hours_before"], 8.0)
        self.assertEqual(a0["hours_after"], 6.4)
        self.assertEqual(a0["cp_gain_estimate_hours"], 1.6)
        self.assertTrue(a0["reason"])
        self.assertEqual(a1["authorization"], "auto")
        self.assertEqual(a1["factor"], 0.55)
        self.assertEqual(a1["hours_before"], 6.4)
        self.assertEqual(a1["hours_after"], 4.4)
        self.assertEqual(a1["cp_gain_estimate_hours"], 2.0)

        # 状态：最终 Q1，from 记住最初的 Q3，steps=2，authorization=auto
        rec = st["tiers"]["A"]
        self.assertEqual(rec["tier"], "Q1")
        self.assertEqual(rec["from"], "Q3")
        self.assertEqual(rec["steps"], 2)
        self.assertEqual(rec["authorization"], "auto")
        self.assertEqual(rec["updated_at"], NOW)
        self.assertIsNone(rec["proposal_id"])
        self.assertEqual(set(st["tiers"]), {"A"})
        self.assertEqual(st["seq"], 0)
        self.assertEqual(st["summary"]["descoped_count"], 1)
        self.assertEqual(st["summary"]["descoped_ratio"], 0.3333)
        self.assertEqual(st["summary"]["q0_count"], 0)
        self.assertEqual(st["summary"]["pending_count"], 0)
        self.assertEqual(st["summary"]["tier_counts"], {"Q2": 0, "Q1": 1, "Q0": 0})
        self.assertEqual([h["kind"] for h in st["history"]], ["auto"])
        self.assertEqual(set(st["history"][0]["tasks"]), {"A"})
        self.assertEqual(st["last_outcome"]["status"], "auto_resolved")

        # 达到 max_steps=2：再往 Q0 降被步数上限禁止（不是配额）
        fmap = forbidden_map(out)
        self.assertIn(("A", "Q0"), fmap)
        self.assertIn("max_steps_per_task", fmap[("A", "Q0")])
        self.assertNotIn(("A", "Q2"), fmap)

        # 工时系数：Q1 = 0.55 × 基准 8.0 = 4.4（乘在基准上，不是复合连乘）
        self.assertEqual(ds.duration_overrides(arch, st), {"A": 4.4})

        # 质量指令：只列被降档任务，tier/from/factor/contract/substeps/acceptance_focus
        qd = ds.quality_directives(arch, st)
        self.assertEqual(qd["schema_version"], "quality-directives/v1")
        self.assertEqual(set(qd["tiers"]), {"A"})
        entry = qd["tiers"]["A"]
        self.assertEqual(entry["tier"], "Q1")
        self.assertEqual(entry["from"], "Q3")
        self.assertEqual(entry["factor"], 0.55)
        self.assertEqual(entry["steps"], 2)
        self.assertIn("契约", entry["quality_contract"])
        self.assertIn("Q1", entry["quality_contract"])
        self.assertEqual(len(entry["substeps"]), 3)
        self.assertIn("[Q1 最小可玩·核心必做]", entry["substeps"][0])
        self.assertIn("写实现", entry["substeps"][0])
        self.assertIn("[Q1 最小可玩·核心必做]", entry["substeps"][1])
        self.assertIn("写测试", entry["substeps"][1])
        self.assertIn("[Q1 简化/可裁剪]", entry["substeps"][2])
        self.assertIn("补表现", entry["substeps"][2])
        self.assertEqual(entry["acceptance_focus"], ["[Q1 核心必做] 验收A", "[Q1 次要·可简化] 验收B"])
        self.assertEqual(qd["summary"]["total"], 1)
        self.assertEqual(qd["summary"]["by_tier"], {"Q2": 0, "Q1": 1, "Q0": 0})
        self.assertEqual(qd["summary"]["task_ids"], ["A"])
        self.assertIn("未列出的任务按 Q3", qd["notes"])

        # 重算的 CPM 与外部再次用 cpm + overrides 计算结果一致
        cp_now = cpm.compute_cpm(
            [t.model_copy(deep=True) for t in sess.tasks.values()],
            ["gameplay"],
            duration_overrides=ds.duration_overrides(arch, st),
        )
        self.assertEqual(cp_now.cp_length_hours, 4.4)
        self.assertEqual(cp_now.total_all_hours, 6.4)
        self.assertEqual(cp_now.main_path, ["A"])
        # plan_descoping 是纯函数：调用后 session 任务排程字段未被改动
        self.assertEqual(snapshot(sess), before)

    def test_chain_iterates_on_critical_path(self):
        # 链 T1(4) → T2(6) → T3(2)，缺口 3h：先降关键路径上的 T2 两步（2.7h），再降 T1 一档（0.8h）
        sess, arch = make_world(
            [T("T1", 4.0), T("T2", 6.0, deps=("T1",)), T("T3", 2.0, deps=("T2",))]
        )
        st, out = plan(sess, arch, report(9.0, 12.0))

        self.assertEqual(out["status"], "auto_resolved")
        self.assertEqual(out["cp_before_hours"], 12.0)
        self.assertEqual(out["cp_after_hours"], 8.5)
        self.assertEqual(out["cp_gain_hours"], 3.5)
        self.assertEqual(out["gap_before_hours"], 3.0)
        self.assertEqual(out["gap_after_hours"], -0.5)
        self.assertEqual(out["residual_gap_hours"], -0.5)
        self.assertEqual(out["total_hours_before"], 12.0)
        self.assertEqual(out["total_hours_after"], 8.5)
        self.assertEqual(out["total_saved_hours"], 3.5)
        self.assertEqual(
            pairs(out["applied"]),
            [("T2", "Q3", "Q2"), ("T2", "Q2", "Q1"), ("T1", "Q3", "Q2")],
        )
        self.assertEqual([c["factor"] for c in out["applied"]], [0.8, 0.55, 0.8])
        self.assertEqual([c["hours_before"] for c in out["applied"]], [6.0, 4.8, 4.0])
        self.assertEqual([c["hours_after"] for c in out["applied"]], [4.8, 3.3, 3.2])
        self.assertEqual(
            [c["cp_gain_estimate_hours"] for c in out["applied"]], [1.2, 1.5, 0.8]
        )

        self.assertEqual(st["tiers"]["T2"]["tier"], "Q1")
        self.assertEqual(st["tiers"]["T2"]["from"], "Q3")
        self.assertEqual(st["tiers"]["T2"]["steps"], 2)
        self.assertEqual(st["tiers"]["T2"]["authorization"], "auto")
        self.assertEqual(st["tiers"]["T1"]["tier"], "Q2")
        self.assertEqual(st["tiers"]["T1"]["from"], "Q3")
        self.assertEqual(st["tiers"]["T1"]["steps"], 1)
        self.assertNotIn("T3", st["tiers"])
        self.assertEqual(out["descoped_count"], 2)
        self.assertEqual(out["descoped_ratio"], 0.6667)
        self.assertEqual(out["quota_max"], 3)
        self.assertEqual(out["steps_used"], 3)
        self.assertEqual(out["total_step_cap"], 6)

        self.assertEqual(ds.duration_overrides(arch, st), {"T1": 3.2, "T2": 3.3})

        qd = ds.quality_directives(arch, st)
        self.assertEqual(set(qd["tiers"]), {"T1", "T2"})
        self.assertEqual(qd["summary"]["by_tier"], {"Q2": 1, "Q1": 1, "Q0": 0})
        t1 = qd["tiers"]["T1"]
        self.assertEqual(t1["tier"], "Q2")
        self.assertEqual(t1["from"], "Q3")
        self.assertEqual(t1["factor"], 0.8)
        # Q2=降广度：保留全部必做验收项与原 substeps，只加 tier 提示
        self.assertEqual(
            t1["substeps"],
            ["[Q2 降广度] 写实现", "[Q2 降广度] 写测试", "[Q2 降广度] 补表现"],
        )
        self.assertEqual(
            t1["acceptance_focus"], ["[Q2 必做·保留] 验收A", "[Q2 必做·保留] 验收B"]
        )
        self.assertIn("全部必做验收项", t1["quality_contract"])
        t2 = qd["tiers"]["T2"]
        self.assertEqual(t2["tier"], "Q1")
        self.assertEqual(t2["from"], "Q3")
        self.assertEqual(t2["factor"], 0.55)
        self.assertEqual(
            t2["substeps"],
            [
                "[Q1 最小可玩·核心必做] 写实现",
                "[Q1 最小可玩·核心必做] 写测试",
                "[Q1 简化/可裁剪] 补表现",
            ],
        )
        self.assertEqual(
            t2["acceptance_focus"], ["[Q1 核心必做] 验收A", "[Q1 次要·可简化] 验收B"]
        )
        self.assertIn("仅保留核心验收项", t2["quality_contract"])

        # 用相同 overrides 重算 CPM：关键路径 8.5h、总工时 8.5h，三段都在关键路径上
        copies = [t.model_copy(deep=True) for t in sess.tasks.values()]
        cp_now = cpm.compute_cpm(
            copies, ["gameplay"], duration_overrides=ds.duration_overrides(arch, st)
        )
        self.assertEqual(cp_now.cp_length_hours, 8.5)
        self.assertEqual(cp_now.total_all_hours, 8.5)
        self.assertEqual(cp_now.main_path, ["T1", "T2", "T3"])
        for tid in ("T1", "T2", "T3"):
            self.assertTrue(next(t for t in copies if t.task_id == tid).is_critical, tid)
        # 纯函数：session 任务排程字段未被 plan 修改（仍未排程、非关键）
        self.assertFalse(any(t.is_critical for t in sess.tasks.values()))

    def test_core_floor_is_q2(self):
        # core 的 P2 只能到 Q2；非 core 的 P2 先被降两步，再由 core 的 C 降一步补平
        sess, arch = make_world([T("C", 4.0), T("N", 4.0, deps=("C",))], core=("C",))
        st, out = plan(sess, arch, report(6.0, 8.0))

        self.assertEqual(out["status"], "auto_resolved")
        self.assertEqual(out["cp_before_hours"], 8.0)
        self.assertEqual(out["cp_after_hours"], 5.4)
        self.assertEqual(out["cp_gain_hours"], 2.6)
        self.assertEqual(out["gap_before_hours"], 2.0)
        self.assertEqual(out["gap_after_hours"], -0.6)
        self.assertEqual(
            pairs(out["applied"]),
            [("N", "Q3", "Q2"), ("N", "Q2", "Q1"), ("C", "Q3", "Q2")],
        )
        self.assertEqual([c["factor"] for c in out["applied"]], [0.8, 0.55, 0.8])
        self.assertEqual([c["hours_after"] for c in out["applied"]], [3.2, 2.2, 3.2])
        self.assertEqual([c["cp_gain_estimate_hours"] for c in out["applied"]], [0.8, 1.0, 0.8])

        self.assertEqual(st["tiers"]["N"]["tier"], "Q1")
        self.assertEqual(st["tiers"]["N"]["steps"], 2)
        self.assertEqual(st["tiers"]["C"]["tier"], "Q2")
        self.assertEqual(st["tiers"]["C"]["from"], "Q3")
        self.assertEqual(st["tiers"]["C"]["steps"], 1)
        self.assertEqual(out["descoped_count"], 2)
        self.assertEqual(out["descoped_ratio"], 1.0)
        self.assertEqual(out["quota_max"], 2)
        self.assertEqual(ds.duration_overrides(arch, st), {"C": 3.2, "N": 2.2})

        fmap = forbidden_map(out)
        # core 任务目标档 Q1 被禁止，原因点明 core 与 Q2 下限
        reason_c_q1 = fmap[("C", "Q1")]
        self.assertIn("core", reason_c_q1)
        self.assertIn("Q2", reason_c_q1)
        # 缺口已填平：不再把 C→Q0 列为候选/禁止项（即便评估，也同时命中 core 下限与步数上限）
        self.assertNotIn(("C", "Q0"), fmap)
        self.assertIn(("N", "Q0"), fmap)
        self.assertIn("max_steps_per_task", fmap[("N", "Q0")])

        qd = ds.quality_directives(arch, st)
        self.assertEqual(qd["tiers"]["C"]["tier"], "Q2")
        self.assertTrue(qd["tiers"]["C"]["core"])
        self.assertFalse(qd["tiers"]["N"]["core"])
        self.assertIn("core", qd["tiers"]["C"]["quality_contract"])
        self.assertIn("Q2", qd["tiers"]["C"]["quality_contract"])
        q2_c = qd["tiers"]["C"]["acceptance_focus"]
        self.assertEqual(len(q2_c), 2)
        self.assertTrue(all(a.startswith("[Q2 ") for a in q2_c))

    def test_p0_forbidden(self):
        # Z 是 P0（不可减），W 是 P2 关键路径：只降 W 两步即可填平
        sess, arch = make_world([T("Z", 4.0, prio="P0"), T("W", 6.0, deps=("Z",))])
        st, out = plan(sess, arch, report(8.0, 10.0))

        self.assertEqual(out["status"], "auto_resolved")
        self.assertEqual(out["cp_before_hours"], 10.0)
        self.assertEqual(out["cp_after_hours"], 7.3)
        self.assertEqual(out["cp_gain_hours"], 2.7)
        self.assertEqual(out["gap_before_hours"], 2.0)
        self.assertEqual(out["gap_after_hours"], -0.7)
        self.assertEqual(pairs(out["applied"]), [("W", "Q3", "Q2"), ("W", "Q2", "Q1")])
        self.assertEqual(out["applied"][1]["hours_after"], 3.3)  # 6.0 * 0.55
        self.assertEqual(st["tiers"]["W"]["tier"], "Q1")
        self.assertEqual(st["tiers"]["W"]["steps"], 2)
        self.assertNotIn("Z", st["tiers"])
        self.assertEqual(out["descoped_count"], 1)
        self.assertEqual(out["descoped_ratio"], 0.5)
        self.assertEqual(out["quota_max"], 2)

        fmap = forbidden_map(out)
        self.assertIn(("Z", "Q2"), fmap)
        self.assertIn("P0", fmap[("Z", "Q2")])
        self.assertNotIn(("W", "Q2"), fmap)
        self.assertIn(("W", "Q0"), fmap)
        self.assertIn("max_steps_per_task", fmap[("W", "Q0")])

    def test_protected_kinds_forbidden(self):
        # TECH / INTEG / QA_FINAL / XINTEG-* 永不减重；只有末尾的 SYS 任务 G 可降
        tasks = [
            T("T", 4.0, kind="TECH"),
            T("I", 4.0, kind="INTEG", deps=("T",)),
            T("QF", 4.0, kind="QA_FINAL", deps=("I",)),
            T("XINTEG-1", 4.0, kind="SYS", deps=("QF",)),
            T("G", 4.0, kind="SYS", deps=("XINTEG-1",)),
        ]
        sess, arch = make_world(tasks)
        st, out = plan(sess, arch, report(18.4, 20.0))

        self.assertEqual(out["status"], "auto_resolved")
        self.assertEqual(out["cp_before_hours"], 20.0)
        self.assertEqual(out["cp_after_hours"], 18.2)
        self.assertEqual(out["cp_gain_hours"], 1.8)
        self.assertEqual(out["gap_before_hours"], 1.6)
        self.assertEqual(out["gap_after_hours"], -0.2)
        self.assertEqual(pairs(out["applied"]), [("G", "Q3", "Q2"), ("G", "Q2", "Q1")])
        self.assertEqual(set(st["tiers"]), {"G"})
        self.assertEqual(st["tiers"]["G"]["tier"], "Q1")
        self.assertEqual(st["tiers"]["G"]["steps"], 2)
        self.assertEqual(out["descoped_count"], 1)
        self.assertEqual(out["descoped_ratio"], 1.0)
        self.assertEqual(out["quota_max"], 1)
        self.assertEqual(ds.duration_overrides(arch, st), {"G": 2.2})

        fmap = forbidden_map(out)
        for tid, kind in (("T", "TECH"), ("I", "INTEG"), ("QF", "QA_FINAL")):
            self.assertIn((tid, "Q2"), fmap)
            reason = fmap[(tid, "Q2")]
            self.assertIn("受保护工种", reason)
            self.assertIn(kind, reason)
        self.assertIn(("XINTEG-1", "Q2"), fmap)
        self.assertIn("XINTEG", fmap[("XINTEG-1", "Q2")])
        self.assertIn(("G", "Q0"), fmap)
        for tid in ("T", "I", "QF", "XINTEG-1"):
            self.assertNotIn(tid, st["tiers"])

        qd = ds.quality_directives(arch, st)
        self.assertEqual(set(qd["tiers"]), {"G"})


# ---------------------------------------------------------------------------
# ④ 只减尚未开工的任务
# ---------------------------------------------------------------------------


class OnlyUnstartedTests(unittest.TestCase):
    def test_only_unstarted_tasks_can_be_descoped(self):
        # 9 任务链：只有 G(READY) 与 Q(PENDING) 同时满足 L2 未开工 + L3 QUEUED（或未上报）
        tasks = [
            T("G", 4.0, state="READY"),
            T("Q", 4.0, state="PENDING", deps=("G",)),
            T("R", 4.0, state="RUNNING", deps=("Q",)),
            T("P", 4.0, state="PENDING", deps=("R",)),
            T("S", 4.0, state="SUCCEEDED", deps=("P",)),
            T("W", 4.0, state="WAITING_VERIFY", deps=("S",)),
            T("F", 4.0, state="FAILED", deps=("W",)),
            T("D", 4.0, state="WAITING_DECISION", deps=("F",)),
            T("A", 4.0, state="PENDING", deps=("D",)),
        ]
        sess, arch = make_world(tasks)
        item_states = {
            "G": "QUEUED",  # L2 READY + L3 QUEUED → 可减
            "R": "EXECUTING",  # L2 RUNNING → 不可减
            "P": "SCREENING",  # L2 PENDING 但 L3 已提交/筛选 → 不可减
            "S": "SUBMITTED",  # L2 SUCCEEDED → 不可减
            "A": "APPROVED",  # L2 PENDING 但 L3 已批准 → 不可减
            # Q / W / F / D 未上报 item_states：Q 视为 QUEUED（可减），其余由 L2 状态拦截
        }
        before = snapshot(sess)
        st, out = plan(sess, arch, report(32.4, 36.0, item_states))

        self.assertEqual(out["status"], "auto_resolved")
        self.assertEqual(out["cp_before_hours"], 36.0)
        self.assertEqual(out["cp_after_hours"], 32.4)
        self.assertEqual(out["cp_gain_hours"], 3.6)
        self.assertEqual(out["gap_before_hours"], 3.6)
        self.assertEqual(out["gap_after_hours"], 0.0)
        # 只降 G、Q 两个真正未开工的任务，各两步；R/P/S/W/F/D/A 原档不动
        self.assertEqual(
            pairs(out["applied"]),
            [("G", "Q3", "Q2"), ("G", "Q2", "Q1"), ("Q", "Q3", "Q2"), ("Q", "Q2", "Q1")],
        )
        self.assertEqual([c["factor"] for c in out["applied"]], [0.8, 0.55, 0.8, 0.55])
        self.assertEqual([c["hours_after"] for c in out["applied"]], [3.2, 2.2, 3.2, 2.2])
        self.assertEqual(set(st["tiers"]), {"G", "Q"})
        for tid in ("G", "Q"):
            self.assertEqual(st["tiers"][tid]["tier"], "Q1")
            self.assertEqual(st["tiers"][tid]["from"], "Q3")
            self.assertEqual(st["tiers"][tid]["steps"], 2)
            self.assertEqual(st["tiers"][tid]["authorization"], "auto")
        self.assertEqual(out["descoped_count"], 2)
        self.assertEqual(out["descoped_ratio"], 0.2222)
        self.assertEqual(out["quota_max"], 9)
        self.assertEqual(ds.duration_overrides(arch, st), {"G": 2.2, "Q": 2.2})

        fmap = forbidden_map(out)
        # R 的 L2 状态已是 RUNNING → 由 L2 侧拦截（L2 检查先于 item_states）
        self.assertIn("RUNNING", fmap[("R", "Q2")])
        self.assertIn("L2", fmap[("R", "Q2")])
        # P/A 的 L2 状态为 PENDING，但执行层上报已提交/已批准 → 由 item_states 拦截
        self.assertIn("SCREENING", fmap[("P", "Q2")])
        self.assertIn("APPROVED", fmap[("A", "Q2")])
        # S 的 L2 状态已是 SUCCEEDED → 由 L2 侧拦截（L2 检查先于 item_states=SUBMITTED）
        self.assertIn("SUCCEEDED", fmap[("S", "Q2")])
        self.assertIn("L2", fmap[("S", "Q2")])
        # 未上报 item_states 但 L2 已开工/终结的任务：由 L2 状态拦截
        for tid, state in (
            ("W", "WAITING_VERIFY"),
            ("F", "FAILED"),
            ("D", "WAITING_DECISION"),
        ):
            self.assertIn((tid, "Q2"), fmap, tid)
            self.assertIn(state, fmap[(tid, "Q2")])
            self.assertNotIn(tid, st["tiers"])
        for tid in ("R", "P", "S", "A"):
            self.assertNotIn(tid, st["tiers"])
        # 入参 session 不被修改
        self.assertEqual(snapshot(sess), before)

    def test_l2_state_alone_blocks_started_task(self):
        # 不提供 item_states 时，R2 仍因 L2 状态 RUNNING 被拦截，只降 G2
        sess, arch = make_world([T("G2", 4.0, state="READY"), T("R2", 4.0, state="RUNNING", deps=("G2",))])
        st, out = plan(sess, arch, report(7.0, 8.0))

        self.assertEqual(out["status"], "auto_resolved")
        self.assertEqual(out["cp_before_hours"], 8.0)
        self.assertEqual(out["cp_after_hours"], 6.2)
        self.assertEqual(out["cp_gain_hours"], 1.8)
        self.assertEqual(out["gap_before_hours"], 1.0)
        self.assertEqual(out["gap_after_hours"], -0.8)
        self.assertEqual(pairs(out["applied"]), [("G2", "Q3", "Q2"), ("G2", "Q2", "Q1")])
        self.assertEqual(set(st["tiers"]), {"G2"})
        self.assertEqual(ds.duration_overrides(arch, st), {"G2": 2.2})
        fmap = forbidden_map(out)
        self.assertIn(("R2", "Q2"), fmap)
        self.assertIn("RUNNING", fmap[("R2", "Q2")])


class NamespaceCompatTests(unittest.TestCase):
    def test_simple_namespace_with_string_state_kind(self):
        # lead 的集成测试可能用 SimpleNamespace 构造 session；state / kind 是纯字符串。
        def ns_task(tid, est, deps=(), state="READY"):
            return SimpleNamespace(
                task_id=tid,
                title="ns-" + tid,
                kind="SYS",
                dev_stage="S",
                role="dev",
                priority="P2",
                estimate_hours=est,
                delay_hours=0.0,
                state=state,
                depends_on=list(deps),
                reuse_group=None,
                skip=SimpleNamespace(waiver=False),
                es=0.0,
                ef=0.0,
                ls=0.0,
                lf=0.0,
                slack=0.0,
                is_critical=False,
                on_main_critical_path=False,
                resource_wait_hours=0.0,
            )

        a = ns_task("A", 4.0)
        b = ns_task("B", 4.0, deps=("A",))
        sess = SimpleNamespace(
            project_id="PRJ-NS", spec_version="v1", lead_pillars=["gameplay"], tasks={"A": a, "B": b}
        )
        # arch 不带 lead_pillars 字段：从 session.lead_pillars 取
        arch = {
            "modules": [{"module_id": "M-GAME", "core": False, "pillar": "gameplay", "priority": "P1"}],
            "tasks": [
                {"task_id": "A", "module_id": "M-GAME", "priority": "P2", "kind": "SYS", "estimate_hours": 4.0},
                {"task_id": "B", "module_id": "M-GAME", "priority": "P2", "kind": "SYS", "estimate_hours": 4.0},
            ],
        }
        st, out = plan(sess, arch, report(7.0, 8.0))

        self.assertEqual(out["status"], "auto_resolved")
        self.assertEqual(out["cp_before_hours"], 8.0)
        self.assertEqual(out["cp_after_hours"], 6.2)
        self.assertEqual(out["gap_before_hours"], 1.0)
        self.assertEqual(out["gap_after_hours"], -0.8)
        self.assertEqual(pairs(out["applied"]), [("A", "Q3", "Q2"), ("A", "Q2", "Q1")])
        self.assertEqual(st["tiers"]["A"]["tier"], "Q1")
        self.assertEqual(st["tiers"]["A"]["from"], "Q3")
        self.assertEqual(st["tiers"]["A"]["steps"], 2)
        self.assertEqual(ds.duration_overrides(arch, st), {"A": 2.2})
        # session 对象未被 plan 修改（state / kind 仍是字符串，排程字段保持原值）
        self.assertEqual(a.state, "READY")
        self.assertEqual(a.es, 0.0)
        self.assertEqual(a.ef, 0.0)
        self.assertFalse(a.is_critical)
        self.assertEqual(a.estimate_hours, 4.0)


# ---------------------------------------------------------------------------
# ⑤ 人工 / Q0 / 配额；⑥ awaiting + approve/reject；⑦ cannot_meet
# ---------------------------------------------------------------------------


class HumanApprovalTests(unittest.TestCase):
    def test_p1_core_goes_to_pending(self):
        # C1 是 P1 + core（目标 Q2 允许但必须人工）；N1 是 P2 非 core 自动降两步
        sess, arch = make_world(
            [T("C1", 4.0, prio="P1"), T("N1", 4.0, prio="P2", deps=("C1",))], core=("C1",)
        )
        st, out = plan(sess, arch, report(4.0, 8.0))

        self.assertEqual(out["status"], "cannot_meet")
        self.assertEqual(out["cp_before_hours"], 8.0)
        self.assertEqual(out["cp_after_hours"], 6.2)
        self.assertEqual(out["cp_gain_hours"], 1.8)
        self.assertEqual(out["gap_before_hours"], 4.0)
        self.assertEqual(out["gap_after_hours"], 2.2)
        self.assertEqual(out["residual_gap_hours"], 1.4)
        self.assertEqual(out["projected_cp_after_hours"], 5.4)
        self.assertEqual(out["projected_gap_after_hours"], 1.4)
        self.assertEqual(out["projected_descoped_count"], 2)
        self.assertTrue(all(c["authorization"] == "auto" for c in out["applied"]))
        self.assertEqual(pairs(out["applied"]), [("N1", "Q3", "Q2"), ("N1", "Q2", "Q1")])
        self.assertEqual(pairs(out["pending"]), [("C1", "Q3", "Q2")])
        p = out["pending"][0]
        self.assertEqual(p["authorization"], "human")
        self.assertEqual(p["factor"], 0.8)
        self.assertEqual(p["hours_before"], 4.0)
        self.assertEqual(p["hours_after"], 3.2)
        self.assertEqual(p["cp_gain_estimate_hours"], 0.8)
        self.assertTrue(p["reason"])
        self.assertEqual(p["core"], True)
        self.assertEqual(p["priority"], "P1")
        # pending 不直接应用：C1 不在 tiers 中
        self.assertEqual(set(st["tiers"]), {"N1"})
        self.assertEqual(st["tiers"]["N1"]["tier"], "Q1")
        self.assertEqual(st["tiers"]["N1"]["steps"], 2)
        self.assertEqual(out["descoped_count"], 1)
        self.assertEqual(out["descoped_ratio"], 0.5)
        self.assertEqual(out["quota_max"], 2)

        pid = out["proposal_id"]
        self.assertEqual(pid, "PROP-0001")
        self.assertEqual(out["proposal"]["proposal_id"], pid)
        self.assertEqual(out["proposal"]["status"], "pending")
        self.assertEqual(out["proposal"]["changes"], out["pending"])
        self.assertEqual(st["seq"], 1)
        self.assertEqual([pr["proposal_id"] for pr in st["proposals"]], [pid])
        self.assertEqual([h["kind"] for h in st["history"]], ["auto", "proposal"])
        self.assertEqual(st["history"][1]["proposal_id"], pid)
        self.assertEqual(st["summary"]["pending_count"], 1)
        self.assertEqual(st["summary"]["pending_step_count"], 1)

        fmap = forbidden_map(out)
        self.assertIn(("C1", "Q1"), fmap)
        self.assertIn("core", fmap[("C1", "Q1")])
        self.assertIn("Q2", fmap[("C1", "Q1")])
        self.assertNotIn(("C1", "Q2"), fmap)

        # cannot_meet 状态下提案仍可被人工批准：批准后 C1 到 Q2，缺口填平
        st2, out2 = ds.approve_proposal(st, pid, now=NOW2)
        self.assertEqual(out2["status"], "approved")
        self.assertEqual(pairs(out2["applied"]), [("C1", "Q3", "Q2")])
        self.assertEqual(st2["tiers"]["C1"]["tier"], "Q2")
        self.assertEqual(st2["tiers"]["C1"]["from"], "Q3")
        self.assertEqual(st2["tiers"]["C1"]["steps"], 1)
        self.assertEqual(st2["tiers"]["C1"]["authorization"], "human")
        self.assertEqual(st2["tiers"]["C1"]["proposal_id"], pid)
        self.assertEqual(st2["tiers"]["C1"]["updated_at"], NOW2)
        self.assertEqual(st2["proposals"][0]["status"], "approved")
        self.assertEqual(st2["summary"]["descoped_count"], 2)
        self.assertEqual(st2["summary"]["descoped_ratio"], 1.0)
        self.assertEqual(st2["summary"]["pending_count"], 0)
        self.assertEqual(ds.duration_overrides(arch, st2), {"C1": 3.2, "N1": 2.2})
        cp_now = cpm.compute_cpm(
            [t.model_copy(deep=True) for t in sess.tasks.values()], ["gameplay"], duration_overrides=ds.duration_overrides(arch, st2)
        )
        self.assertEqual(cp_now.cp_length_hours, 5.4)
        # 原 state 未被 approve 修改
        self.assertEqual(set(st["tiers"]), {"N1"})
        self.assertEqual(st["proposals"][0]["status"], "pending")

    def test_p1_multistep_all_human_then_approve(self):
        # 预算 1h / 需求 4h：P1 的 A 需人工三档到底（Q3→Q2→Q1→Q0），全部进 pending，不自动应用
        sess, arch = make_world(
            [T("A", 4.0, prio="P1"), T("F1", 0.2), T("F2", 0.2), T("F3", 0.2)]
        )
        st, out = plan(sess, arch, report(1.0, 4.0), config=CFG3_Q0_50)

        self.assertEqual(out["status"], "awaiting_approval")
        self.assertEqual(out["cp_before_hours"], 4.0)
        self.assertEqual(out["cp_after_hours"], 4.0)
        self.assertEqual(out["cp_gain_hours"], 0.0)
        self.assertEqual(out["gap_before_hours"], 3.0)
        self.assertEqual(out["gap_after_hours"], 3.0)
        self.assertEqual(out["residual_gap_hours"], 0.0)
        self.assertEqual(out["projected_cp_after_hours"], 1.0)
        self.assertEqual(out["projected_gap_after_hours"], 0.0)
        self.assertEqual(out["applied"], [])
        self.assertEqual(
            pairs(out["pending"]), [("A", "Q3", "Q2"), ("A", "Q2", "Q1"), ("A", "Q1", "Q0")]
        )
        self.assertEqual([c["authorization"] for c in out["pending"]], ["human", "human", "human"])
        self.assertEqual([c["factor"] for c in out["pending"]], [0.8, 0.55, 0.25])
        self.assertEqual([c["hours_before"] for c in out["pending"]], [4.0, 3.2, 2.2])
        self.assertEqual([c["hours_after"] for c in out["pending"]], [3.2, 2.2, 1.0])
        self.assertEqual([c["cp_gain_estimate_hours"] for c in out["pending"]], [0.8, 1.0, 1.2])
        # 全部是 pending：tiers 仍为空，Q0 计数为 0（只有批准后才计）
        self.assertEqual(st["tiers"], {})
        self.assertEqual(out["descoped_count"], 0)
        self.assertEqual(out["descoped_ratio"], 0.0)
        self.assertEqual(out["q0_count"], 0)
        self.assertEqual(out["projected_descoped_count"], 1)
        self.assertEqual(out["projected_q0_count"], 1)
        self.assertEqual(out["quota_max"], 4)
        self.assertEqual(out["q0_cap"], 2)  # ceil(0.5 * 4)
        self.assertEqual(st["summary"]["pending_count"], 1)
        self.assertEqual(st["summary"]["pending_step_count"], 3)
        pid = out["proposal_id"]
        self.assertEqual(pid, "PROP-0001")
        self.assertEqual(len(out["proposal"]["changes"]), 3)

        st2, out2 = ds.approve_proposal(st, pid, now=NOW2)
        self.assertEqual(out2["status"], "approved")
        self.assertEqual(
            pairs(out2["applied"]), [("A", "Q3", "Q2"), ("A", "Q2", "Q1"), ("A", "Q1", "Q0")]
        )
        rec = st2["tiers"]["A"]
        self.assertEqual(rec["tier"], "Q0")
        self.assertEqual(rec["from"], "Q3")
        self.assertEqual(rec["steps"], 3)
        self.assertEqual(rec["authorization"], "human")
        self.assertEqual(rec["proposal_id"], pid)
        self.assertEqual(rec["updated_at"], NOW2)
        self.assertEqual(st2["summary"]["descoped_count"], 1)
        self.assertEqual(st2["summary"]["descoped_ratio"], 0.25)
        self.assertEqual(st2["summary"]["q0_count"], 1)
        self.assertEqual(st2["summary"]["pending_count"], 0)
        self.assertEqual(ds.duration_overrides(arch, st2), {"A": 1.0})
        self.assertEqual(st2["proposals"][0]["status"], "approved")
        self.assertEqual(st2["proposals"][0]["decision"]["approved_task_ids"], ["A"])
        self.assertEqual(st2["proposals"][0]["decision"]["rejected_task_ids"], [])
        self.assertEqual(st2["history"][-1]["kind"], "approval")
        self.assertEqual(st2["history"][-1]["tasks"], ["A"])
        # 原 state 未被修改
        self.assertEqual(st["tiers"], {})

        # Q0 质量指令：存根/占位、保接口契约、可运行
        qd = ds.quality_directives(arch, st2, task_ids=["A"])
        q0 = qd["tiers"]["A"]
        self.assertEqual(q0["tier"], "Q0")
        self.assertEqual(q0["from"], "Q3")
        self.assertEqual(q0["factor"], 0.25)
        self.assertIn("CONTRACT_PRESERVED", q0["quality_contract"])
        self.assertIn("存根", q0["quality_contract"])
        self.assertTrue(q0["substeps"])
        self.assertTrue(q0["substeps"][0].startswith("[Q0 存根占位/仅保契约]"))
        self.assertIn("写实现", q0["substeps"][0])
        self.assertIn("CONTRACT_PRESERVED", q0["substeps"][0])
        self.assertTrue(q0["substeps"][1].startswith("[Q0 可省略/仅保接口说明]"))
        self.assertEqual(len(q0["acceptance_focus"]), 2)
        self.assertTrue(all(a.startswith("[Q0 最低校验·契约/可运行]") for a in q0["acceptance_focus"]))
        self.assertTrue(all("CONTRACT_PRESERVED" in a for a in q0["acceptance_focus"]))

    def test_q0_requires_human_and_quota(self):
        # P2 A(4h)：自动两步到 Q1（2.2h），Q0（1.0h）一律人工 → awaiting_approval
        sess, arch = make_world([T("A", 4.0), T("F1", 0.2), T("F2", 0.2), T("F3", 0.2)])
        st, out = plan(sess, arch, report(1.0, 4.0), config=CFG3_Q0_25)

        self.assertEqual(out["status"], "awaiting_approval")
        self.assertEqual(out["cp_before_hours"], 4.0)
        self.assertEqual(out["cp_after_hours"], 2.2)
        self.assertEqual(out["cp_gain_hours"], 1.8)
        self.assertEqual(out["gap_before_hours"], 3.0)
        self.assertEqual(out["gap_after_hours"], 1.2)
        self.assertEqual(out["residual_gap_hours"], 0.0)
        self.assertEqual(out["projected_cp_after_hours"], 1.0)
        self.assertEqual(out["projected_gap_after_hours"], 0.0)
        self.assertEqual(pairs(out["applied"]), [("A", "Q3", "Q2"), ("A", "Q2", "Q1")])
        self.assertEqual(pairs(out["pending"]), [("A", "Q1", "Q0")])
        p = out["pending"][0]
        self.assertEqual(p["authorization"], "human")
        self.assertEqual(p["factor"], 0.25)
        self.assertEqual(p["hours_before"], 2.2)
        self.assertEqual(p["hours_after"], 1.0)
        self.assertEqual(p["cp_gain_estimate_hours"], 1.2)
        self.assertTrue(p["reason"])

        rec = st["tiers"]["A"]
        self.assertEqual(rec["tier"], "Q1")
        self.assertEqual(rec["from"], "Q3")
        self.assertEqual(rec["steps"], 2)
        self.assertEqual(rec["authorization"], "auto")
        self.assertIsNone(rec["proposal_id"])
        self.assertEqual(out["descoped_count"], 1)
        self.assertEqual(out["descoped_ratio"], 0.25)
        self.assertEqual(out["quota_max"], 4)
        self.assertEqual(out["q0_count"], 0)
        self.assertEqual(out["q0_cap"], 1)  # max(1, ceil(0.25*4)=1)
        self.assertEqual(out["projected_q0_count"], 1)
        self.assertEqual(out["projected_descoped_count"], 1)
        pid = out["proposal_id"]
        self.assertEqual(pid, "PROP-0001")
        self.assertEqual([h["kind"] for h in st["history"]], ["auto", "proposal"])
        # 模拟终态 A 已到 Q0：不能再降；不存在把 A 直接再降到更低档的候选
        fmap = forbidden_map(out)
        self.assertIn(("A", "Q0"), fmap)
        self.assertIn("Q0", fmap[("A", "Q0")])

        # 批准 Q0 前：state 里 A 仍是 Q1，q0_count=0
        self.assertEqual(st["tiers"]["A"]["tier"], "Q1")
        st2, out2 = ds.approve_proposal(st, pid, reviewer="director-x", now=NOW2)
        self.assertEqual(out2["status"], "approved")
        self.assertEqual(pairs(out2["applied"]), [("A", "Q1", "Q0")])
        self.assertEqual(out2["applied"][0]["authorization"], "human")
        self.assertEqual(out2["applied"][0]["factor"], 0.25)
        self.assertEqual(out2["applied"][0]["hours_before"], 2.2)
        self.assertEqual(out2["applied"][0]["hours_after"], 1.0)
        rec2 = st2["tiers"]["A"]
        self.assertEqual(rec2["tier"], "Q0")
        self.assertEqual(rec2["from"], "Q3")
        self.assertEqual(rec2["steps"], 3)
        self.assertEqual(rec2["authorization"], "human")
        self.assertEqual(rec2["proposal_id"], pid)
        self.assertEqual(rec2["updated_at"], NOW2)
        self.assertEqual(st2["summary"]["q0_count"], 1)
        self.assertEqual(st2["summary"]["descoped_count"], 1)
        self.assertEqual(st2["summary"]["pending_count"], 0)
        self.assertEqual(ds.duration_overrides(arch, st2), {"A": 1.0})
        decision = st2["proposals"][0]["decision"]
        self.assertEqual(decision["approved_task_ids"], ["A"])
        self.assertEqual(decision["rejected_task_ids"], [])
        self.assertEqual(decision["reviewer"], "director-x")
        self.assertEqual(decision["decided_at"], NOW2)
        self.assertEqual(decision["requested_task_ids"], ["A"])
        self.assertEqual(st2["last_outcome"]["status"], "approved")

    def test_q0_quota_blocks_second_q0(self):
        # 链 A(4)→B(4) 各自动两步到 Q1；预算 2h/需求 8h；q0_cap = max(1, ceil(0.1*4)) = 1
        sess, arch = make_world(
            [T("A", 4.0), T("B", 4.0, deps=("A",)), T("F1", 0.2), T("F2", 0.2)]
        )
        st, out = plan(sess, arch, report(2.0, 8.0), config=CFG3_Q0_10)

        self.assertEqual(out["status"], "cannot_meet")
        self.assertEqual(out["cp_before_hours"], 8.0)
        self.assertEqual(out["cp_after_hours"], 4.4)
        self.assertEqual(out["cp_gain_hours"], 3.6)
        self.assertEqual(out["gap_before_hours"], 6.0)
        self.assertEqual(out["gap_after_hours"], 2.4)
        self.assertEqual(out["residual_gap_hours"], 1.2)
        self.assertEqual(out["projected_cp_after_hours"], 3.2)
        self.assertEqual(out["projected_gap_after_hours"], 1.2)
        self.assertEqual(
            pairs(out["applied"]),
            [("A", "Q3", "Q2"), ("A", "Q2", "Q1"), ("B", "Q3", "Q2"), ("B", "Q2", "Q1")],
        )
        # 只有 A 的 Q1→Q0 进入 pending（q0_cap=1）；B 的 Q0 因配额已满被禁止
        self.assertEqual(pairs(out["pending"]), [("A", "Q1", "Q0")])
        self.assertEqual(out["pending"][0]["authorization"], "human")
        self.assertEqual(out["q0_cap"], 1)
        self.assertEqual(out["projected_q0_count"], 1)
        self.assertEqual(out["descoped_count"], 2)
        self.assertEqual(out["descoped_ratio"], 0.5)
        self.assertEqual(out["quota_max"], 4)
        self.assertEqual(out["q0_count"], 0)
        self.assertEqual(st["tiers"]["A"]["tier"], "Q1")
        self.assertEqual(st["tiers"]["B"]["tier"], "Q1")
        self.assertEqual(ds.duration_overrides(arch, st), {"A": 2.2, "B": 2.2})

        fmap = forbidden_map(out)
        self.assertIn(("B", "Q0"), fmap)
        self.assertIn("Q0", fmap[("B", "Q0")])
        self.assertIn("配额", fmap[("B", "Q0")])
        # A 在模拟终态已到 Q0（pending 走了 3 步）→ 再降 Q0 被"已处于最低档 Q0"禁止
        self.assertIn(("A", "Q0"), fmap)
        self.assertIn("Q0", fmap[("A", "Q0")])

        # 批准这个 cannot_meet 提案：A 到 Q0，q0_count=1，剩余缺口仍在
        st2, out2 = ds.approve_proposal(st, out["proposal_id"], now=NOW2)
        self.assertEqual(out2["status"], "approved")
        self.assertEqual(pairs(out2["applied"]), [("A", "Q1", "Q0")])
        self.assertEqual(st2["tiers"]["A"]["tier"], "Q0")
        self.assertEqual(st2["tiers"]["A"]["from"], "Q3")
        self.assertEqual(st2["tiers"]["A"]["steps"], 3)
        self.assertEqual(st2["tiers"]["B"]["tier"], "Q1")
        self.assertEqual(st2["summary"]["q0_count"], 1)
        self.assertEqual(st2["summary"]["descoped_count"], 2)
        self.assertEqual(ds.duration_overrides(arch, st2), {"A": 1.0, "B": 2.2})

    def test_awaiting_approval_approve_and_reject(self):
        # A(6h, P1) → B(4h, P2)：自动把 B 降两步（3.2→2.2h），仍缺 0.7h；A 到 Q2 需人工
        sess, arch = make_world([T("A", 6.0, prio="P1"), T("B", 4.0, prio="P2", deps=("A",))])
        before = snapshot(sess)
        st, out = plan(sess, arch, report(7.5, 10.0))

        self.assertEqual(out["status"], "awaiting_approval")
        self.assertEqual(out["cp_before_hours"], 10.0)
        self.assertEqual(out["cp_after_hours"], 8.2)
        self.assertEqual(out["cp_gain_hours"], 1.8)
        self.assertEqual(out["gap_before_hours"], 2.5)
        self.assertEqual(out["gap_after_hours"], 0.7)
        self.assertEqual(out["residual_gap_hours"], -0.5)
        self.assertEqual(out["projected_cp_after_hours"], 7.0)
        self.assertEqual(out["projected_gap_after_hours"], -0.5)
        self.assertEqual(out["total_hours_before"], 10.0)
        self.assertEqual(out["total_hours_after"], 8.2)
        self.assertEqual(out["total_saved_hours"], 1.8)
        self.assertEqual(pairs(out["applied"]), [("B", "Q3", "Q2"), ("B", "Q2", "Q1")])
        self.assertEqual([c["factor"] for c in out["applied"]], [0.8, 0.55])
        self.assertEqual([c["hours_before"] for c in out["applied"]], [4.0, 3.2])
        self.assertEqual([c["hours_after"] for c in out["applied"]], [3.2, 2.2])
        self.assertEqual(pairs(out["pending"]), [("A", "Q3", "Q2")])
        p = out["pending"][0]
        self.assertEqual(p["authorization"], "human")
        self.assertEqual(p["factor"], 0.8)
        self.assertEqual(p["hours_before"], 6.0)
        self.assertEqual(p["hours_after"], 4.8)
        self.assertEqual(p["cp_gain_estimate_hours"], 1.2)
        self.assertTrue(p["reason"])

        # 自动部分已应用；人工部分只在 pending / proposal 中
        self.assertEqual(set(st["tiers"]), {"B"})
        self.assertEqual(st["tiers"]["B"]["tier"], "Q1")
        self.assertEqual(st["tiers"]["B"]["from"], "Q3")
        self.assertEqual(st["tiers"]["B"]["steps"], 2)
        self.assertEqual(st["tiers"]["B"]["authorization"], "auto")
        self.assertIsNone(st["tiers"]["B"]["proposal_id"])
        self.assertEqual(st["tiers"]["B"]["updated_at"], NOW)
        self.assertEqual(out["descoped_count"], 1)
        self.assertEqual(out["descoped_ratio"], 0.5)
        self.assertEqual(out["quota_max"], 2)
        self.assertEqual(out["steps_used"], 2)
        self.assertEqual(out["total_step_cap"], 4)
        self.assertEqual(st["summary"]["descoped_count"], 1)
        self.assertEqual(st["summary"]["descoped_ratio"], 0.5)
        self.assertEqual(st["summary"]["pending_count"], 1)
        self.assertEqual(st["summary"]["pending_step_count"], 1)
        self.assertEqual(st["summary"]["q0_count"], 0)

        pid = out["proposal_id"]
        self.assertEqual(pid, "PROP-0001")
        self.assertEqual(st["seq"], 1)
        self.assertEqual(len(st["proposals"]), 1)
        prop = st["proposals"][0]
        self.assertEqual(prop["status"], "pending")
        self.assertEqual(prop["proposal_id"], pid)
        self.assertEqual(prop["created_at"], NOW)
        self.assertEqual(prop["report"], report(7.5, 10.0))
        self.assertEqual(prop["changes"], out["pending"])
        self.assertEqual(prop["outcome"]["status"], "awaiting_approval")
        self.assertEqual(out["proposal"]["proposal_id"], pid)
        self.assertEqual(out["proposal"]["status"], "pending")
        self.assertEqual([h["kind"] for h in st["history"]], ["auto", "proposal"])
        self.assertEqual(st["history"][1]["tasks"], ["A"])
        self.assertEqual(st["history"][1]["proposal_id"], pid)
        self.assertEqual(st["last_outcome"]["status"], "awaiting_approval")
        self.assertIn(pid, out["message"])
        self.assertEqual(snapshot(sess), before)

        # ---------- 批准全部 ----------
        st2, out2 = ds.approve_proposal(st, pid, reviewer="director-x", now=NOW2)
        self.assertEqual(out2["status"], "approved")
        self.assertEqual(pairs(out2["applied"]), [("A", "Q3", "Q2")])
        a = out2["applied"][0]
        self.assertEqual(a["authorization"], "human")
        self.assertEqual(a["factor"], 0.8)
        self.assertEqual(a["hours_before"], 6.0)
        self.assertEqual(a["hours_after"], 4.8)
        self.assertEqual(a["cp_gain_estimate_hours"], 1.2)
        self.assertEqual(out2["rejected"], [])
        self.assertEqual(out2["not_found_task_ids"], [])
        self.assertEqual(out2["proposal_id"], pid)
        self.assertEqual(out2["reviewer"], "director-x")
        self.assertEqual(out2["decided_at"], NOW2)

        rec = st2["tiers"]["A"]
        self.assertEqual(rec["tier"], "Q2")
        self.assertEqual(rec["from"], "Q3")
        self.assertEqual(rec["steps"], 1)
        self.assertEqual(rec["authorization"], "human")
        self.assertEqual(rec["proposal_id"], pid)
        self.assertEqual(rec["updated_at"], NOW2)
        self.assertEqual(st2["tiers"]["B"], st["tiers"]["B"])  # B 的自动降档保持
        self.assertEqual(st2["summary"]["descoped_count"], 2)
        self.assertEqual(st2["summary"]["descoped_ratio"], 1.0)  # 生产任务 A、B 均已离开 Q3
        self.assertEqual(st2["summary"]["pending_count"], 0)
        self.assertEqual(st2["summary"]["pending_step_count"], 0)

        prop2 = st2["proposals"][0]
        self.assertEqual(prop2["status"], "approved")
        decision = prop2["decision"]
        self.assertEqual(decision["approved_task_ids"], ["A"])
        self.assertEqual(decision["rejected_task_ids"], [])
        self.assertEqual(decision["reviewer"], "director-x")
        self.assertEqual(decision["decided_at"], NOW2)
        self.assertEqual(decision["requested_task_ids"], ["A"])
        self.assertEqual(st2["history"][-1]["kind"], "approval")
        self.assertEqual(st2["history"][-1]["tasks"], ["A"])
        self.assertEqual(st2["history"][-1]["proposal_id"], pid)
        self.assertEqual(st2["last_outcome"]["status"], "approved")

        # 批准后 CPM 重算：A(4.8) + B(2.2) = 7.0h，缺口填平
        self.assertEqual(ds.duration_overrides(arch, st2), {"A": 4.8, "B": 2.2})
        cp_now = cpm.compute_cpm(
            [t.model_copy(deep=True) for t in sess.tasks.values()], ["gameplay"], duration_overrides=ds.duration_overrides(arch, st2)
        )
        self.assertEqual(cp_now.cp_length_hours, 7.0)
        self.assertEqual(cp_now.total_all_hours, 7.0)

        # 原 state 不被 approve 修改（纯函数）
        self.assertEqual(st["proposals"][0]["status"], "pending")
        self.assertNotIn("A", st["tiers"])
        self.assertEqual(st["summary"]["pending_count"], 1)

        # 重复批准 → not_pending；未知提案 → not_found
        st2b, out2b = ds.approve_proposal(st2, pid, now="2026-12-17T09:00:00Z")
        self.assertEqual(out2b["status"], "not_pending")
        self.assertEqual(out2b["applied"], [])
        self.assertEqual(st2b["tiers"], st2["tiers"])
        self.assertEqual(st2b["proposals"], st2["proposals"])
        stn, outn = ds.approve_proposal(st2, "PROP-9999")
        self.assertEqual(outn["status"], "not_found")
        self.assertEqual(stn["tiers"], st2["tiers"])
        stn2, outn2 = ds.reject_proposal(st2, "PROP-9999")
        self.assertEqual(outn2["status"], "not_found")

        # ---------- 拒绝（基于尚未批准的 st） ----------
        st3, out3 = ds.reject_proposal(st, pid, reviewer="dr", now=NOW2)
        self.assertEqual(out3["status"], "rejected")
        self.assertEqual(out3["proposal_status"], "rejected")
        self.assertEqual(out3["proposal_id"], pid)
        self.assertEqual(st3["proposals"][0]["status"], "rejected")
        decision3 = st3["proposals"][0]["decision"]
        self.assertEqual(decision3["reviewer"], "dr")
        self.assertEqual(decision3["decided_at"], NOW2)
        self.assertEqual(decision3["rejected_task_ids"], ["A"])
        self.assertEqual(decision3["approved_task_ids"], [])
        # A 未应用：tiers 仍只有 B；pending 清零
        self.assertEqual(set(st3["tiers"]), {"B"})
        self.assertEqual(st3["summary"]["pending_count"], 0)
        self.assertEqual(st3["summary"]["descoped_count"], 1)
        self.assertEqual(st3["summary"]["descoped_ratio"], 0.5)
        self.assertEqual(st3["history"][-1]["kind"], "rejection")
        self.assertEqual(st3["history"][-1]["tasks"], ["A"])
        self.assertEqual(st3["last_outcome"]["status"], "rejected")
        # 拒绝后不能再批准 / 再拒绝
        st3b, out3b = ds.approve_proposal(st3, pid)
        self.assertEqual(out3b["status"], "not_pending")
        self.assertEqual(st3b["tiers"], st3["tiers"])
        st3c, out3c = ds.reject_proposal(st3, pid)
        self.assertEqual(out3c["status"], "not_pending")
        self.assertEqual(st3c["tiers"], st3["tiers"])
        self.assertEqual(st3["proposals"][0]["status"], "rejected")

    def test_partial_approval(self):
        # A(4h,P1) → B(4h,P1)：全 P1 无自动档；缺 2h，全体可选项是 A 两步 + B 一步（共 2.6h）
        sess, arch = make_world([T("A", 4.0, prio="P1"), T("B", 4.0, prio="P1", deps=("A",))])
        st, out = plan(sess, arch, report(6.0, 8.0))

        self.assertEqual(out["status"], "awaiting_approval")
        self.assertEqual(out["applied"], [])
        self.assertEqual(out["cp_before_hours"], 8.0)
        self.assertEqual(out["cp_after_hours"], 8.0)
        self.assertEqual(out["cp_gain_hours"], 0.0)
        self.assertEqual(out["gap_before_hours"], 2.0)
        self.assertEqual(out["gap_after_hours"], 2.0)
        self.assertEqual(out["residual_gap_hours"], -0.6)
        self.assertEqual(out["projected_cp_after_hours"], 5.4)
        self.assertEqual(out["projected_gap_after_hours"], -0.6)
        self.assertEqual(
            pairs(out["pending"]), [("A", "Q3", "Q2"), ("A", "Q2", "Q1"), ("B", "Q3", "Q2")]
        )
        self.assertEqual([c["authorization"] for c in out["pending"]], ["human"] * 3)
        self.assertEqual(st["tiers"], {})
        self.assertEqual(out["descoped_count"], 0)
        pid = out["proposal_id"]
        self.assertEqual(pid, "PROP-0001")
        self.assertEqual(len(out["proposal"]["changes"]), 3)

        # 只批准 B：B 到 Q2；A 的两步都未选中 → 不应用并标记 rejected
        st2, out2 = ds.approve_proposal(st, pid, task_ids=["B"], reviewer="rv", now=NOW2)
        self.assertEqual(out2["status"], "approved")
        self.assertEqual(out2["proposal_id"], pid)
        self.assertEqual(pairs(out2["applied"]), [("B", "Q3", "Q2")])
        self.assertEqual(out2["applied"][0]["authorization"], "human")
        self.assertEqual(out2["applied"][0]["factor"], 0.8)
        self.assertEqual(out2["applied"][0]["hours_before"], 4.0)
        self.assertEqual(out2["applied"][0]["hours_after"], 3.2)
        self.assertEqual(out2["not_found_task_ids"], [])
        # 未选中的任务按任务聚合为 rejected（A 的 2 步合并成 1 条）
        self.assertEqual(len(out2["rejected"]), 1)
        rej = out2["rejected"][0]
        self.assertEqual(rej["task_id"], "A")
        self.assertEqual(rej["from_tier"], "Q3")
        self.assertEqual(rej["to_tier"], "Q1")
        self.assertEqual(rej["steps"], 2)
        self.assertTrue(rej["reason"])

        self.assertEqual(set(st2["tiers"]), {"B"})
        rec = st2["tiers"]["B"]
        self.assertEqual(rec["tier"], "Q2")
        self.assertEqual(rec["from"], "Q3")
        self.assertEqual(rec["steps"], 1)
        self.assertEqual(rec["authorization"], "human")
        self.assertEqual(rec["proposal_id"], pid)
        self.assertEqual(rec["updated_at"], NOW2)
        self.assertNotIn("A", st2["tiers"])
        self.assertEqual(ds.duration_overrides(arch, st2), {"B": 3.2})
        self.assertEqual(st2["summary"]["descoped_count"], 1)
        self.assertEqual(st2["summary"]["descoped_ratio"], 0.5)
        self.assertEqual(st2["summary"]["pending_count"], 0)

        prop2 = st2["proposals"][0]
        self.assertEqual(prop2["status"], "approved")
        decision = prop2["decision"]
        self.assertEqual(decision["approved_task_ids"], ["B"])
        self.assertEqual(decision["rejected_task_ids"], ["A"])
        self.assertEqual(decision["requested_task_ids"], ["B"])
        self.assertEqual(decision["reviewer"], "rv")
        self.assertEqual(decision["decided_at"], NOW2)
        self.assertEqual(
            [h["kind"] for h in st2["history"]], ["proposal", "approval", "rejection"]
        )
        self.assertEqual(st2["history"][1]["tasks"], ["B"])
        self.assertEqual(st2["history"][2]["tasks"], ["A"])

    def test_approve_none_selected_marks_proposal_rejected(self):
        sess, arch = make_world([T("A", 4.0, prio="P1"), T("B", 4.0, prio="P1", deps=("A",))])
        st, out = plan(sess, arch, report(6.0, 8.0))
        pid = out["proposal_id"]

        # 显式 task_ids 全部不存在：不应用任何变更，提案标记 rejected
        st2, out2 = ds.approve_proposal(st, pid, task_ids=["NOPE"], reviewer="rv", now=NOW2)
        self.assertEqual(out2["status"], "approved")
        self.assertEqual(out2["proposal_status"], "rejected")
        self.assertEqual(out2["applied"], [])
        self.assertEqual(out2["not_found_task_ids"], ["NOPE"])
        self.assertEqual({r["task_id"] for r in out2["rejected"]}, {"A", "B"})
        self.assertEqual(st2["tiers"], {})
        self.assertEqual(st2["proposals"][0]["status"], "rejected")
        self.assertEqual(st2["proposals"][0]["decision"]["approved_task_ids"], [])
        self.assertEqual(st2["summary"]["pending_count"], 0)
        self.assertEqual(st2["summary"]["descoped_count"], 0)
        self.assertEqual([h["kind"] for h in st2["history"]], ["proposal", "approval", "rejection"])

        # 混合：一个存在 + 一个不存在 → 存在的应用，提案 approved，not_found 里列出不存在的
        st3, out3 = ds.approve_proposal(st, pid, task_ids=["A", "GHOST"], now=NOW2)
        self.assertEqual(out3["status"], "approved")
        self.assertEqual(pairs(out3["applied"]), [("A", "Q3", "Q2"), ("A", "Q2", "Q1")])
        self.assertEqual(out3["not_found_task_ids"], ["GHOST"])
        self.assertEqual(st3["proposals"][0]["status"], "approved")
        self.assertEqual(st3["proposals"][0]["decision"]["approved_task_ids"], ["A"])
        self.assertEqual(st3["tiers"]["A"]["tier"], "Q1")
        self.assertEqual(st3["tiers"]["A"]["steps"], 2)
        self.assertEqual(st3["tiers"]["A"]["from"], "Q3")
        self.assertEqual(st3["summary"]["descoped_count"], 1)
        self.assertEqual(st3["summary"]["descoped_ratio"], 0.5)


class CannotMeetTests(unittest.TestCase):
    def test_cannot_meet_reports_residual_gap_with_pending(self):
        # Z(2h,P0) → A(6h,P1) → B(4h,P2)：自动只降 B 两步（1.8h）；再人工降 A 两步（2.7h）仍缺 4h
        sess, arch = make_world(
            [
                T("Z", 2.0, prio="P0"),
                T("A", 6.0, prio="P1", deps=("Z",)),
                T("B", 4.0, prio="P2", deps=("A",)),
            ]
        )
        st, out = plan(sess, arch, report(3.5, 12.0))

        self.assertEqual(out["status"], "cannot_meet")
        self.assertEqual(out["cp_before_hours"], 12.0)
        self.assertEqual(out["cp_after_hours"], 10.2)
        self.assertEqual(out["cp_gain_hours"], 1.8)
        self.assertEqual(out["gap_before_hours"], 8.5)
        self.assertEqual(out["gap_after_hours"], 6.7)
        self.assertEqual(out["residual_gap_hours"], 4.0)
        self.assertEqual(out["projected_cp_after_hours"], 7.5)
        self.assertEqual(out["projected_gap_after_hours"], 4.0)
        self.assertEqual(out["projected_cp_gain_hours"], 4.5)
        self.assertEqual(pairs(out["applied"]), [("B", "Q3", "Q2"), ("B", "Q2", "Q1")])
        self.assertEqual(
            pairs(out["pending"]), [("A", "Q3", "Q2"), ("A", "Q2", "Q1")]
        )
        self.assertEqual([c["authorization"] for c in out["pending"]], ["human", "human"])
        self.assertEqual([c["factor"] for c in out["pending"]], [0.8, 0.55])
        self.assertEqual([c["hours_before"] for c in out["pending"]], [6.0, 4.8])
        self.assertEqual([c["hours_after"] for c in out["pending"]], [4.8, 3.3])
        self.assertEqual([c["cp_gain_estimate_hours"] for c in out["pending"]], [1.2, 1.5])

        self.assertEqual(set(st["tiers"]), {"B"})
        self.assertEqual(st["tiers"]["B"]["tier"], "Q1")
        self.assertEqual(st["tiers"]["B"]["from"], "Q3")
        self.assertEqual(st["tiers"]["B"]["steps"], 2)
        self.assertEqual(st["tiers"]["B"]["authorization"], "auto")
        self.assertEqual(out["descoped_count"], 1)
        self.assertEqual(out["descoped_ratio"], 0.3333)
        self.assertEqual(out["quota_max"], 3)
        self.assertEqual(out["q0_count"], 0)
        self.assertEqual(out["q0_cap"], 1)
        self.assertEqual(out["steps_used"], 2)
        self.assertEqual(out["total_step_cap"], 6)
        self.assertEqual(out["total_hours_before"], 12.0)
        self.assertEqual(out["total_hours_after"], 10.2)
        self.assertEqual(out["total_saved_hours"], 1.8)

        # 仍产出待审批提案（人工候选合并进 pending），但状态是 cannot_meet
        pid = out["proposal_id"]
        self.assertEqual(pid, "PROP-0001")
        self.assertEqual(out["proposal"]["status"], "pending")
        self.assertEqual(out["proposal"]["changes"], out["pending"])
        self.assertEqual(len(st["proposals"]), 1)
        self.assertEqual(st["proposals"][0]["changes"], out["pending"])
        self.assertEqual(st["proposals"][0]["status"], "pending")
        self.assertEqual(st["seq"], 1)
        self.assertEqual(st["summary"]["pending_count"], 1)
        self.assertEqual(st["summary"]["pending_step_count"], 2)
        self.assertEqual([h["kind"] for h in st["history"]], ["auto", "proposal"])

        fmap = forbidden_map(out)
        self.assertIn(("Z", "Q2"), fmap)
        self.assertIn("P0", fmap[("Z", "Q2")])
        self.assertIn(("A", "Q0"), fmap)
        self.assertIn("max_steps_per_task", fmap[("A", "Q0")])
        self.assertIn(("B", "Q0"), fmap)
        self.assertIn("max_steps_per_task", fmap[("B", "Q0")])
        self.assertNotIn(("A", "Q2"), fmap)
        self.assertNotIn(("A", "Q1"), fmap)

        self.assertIn("cannot_meet", out["message"])
        self.assertIn("仍缺 4.00h", out["message"])

        # 即使全部批准（A 两步到 Q1），仍缺口 4.0h：CP = 2.0 + 3.3 + 2.2 = 7.5
        st2, out2 = ds.approve_proposal(st, pid, now=NOW2)
        self.assertEqual(out2["status"], "approved")
        self.assertEqual(pairs(out2["applied"]), [("A", "Q3", "Q2"), ("A", "Q2", "Q1")])
        self.assertEqual(st2["tiers"]["A"]["tier"], "Q1")
        self.assertEqual(st2["tiers"]["A"]["from"], "Q3")
        self.assertEqual(st2["tiers"]["A"]["steps"], 2)
        self.assertEqual(st2["tiers"]["A"]["authorization"], "human")
        self.assertEqual(st2["tiers"]["A"]["proposal_id"], pid)
        self.assertEqual(st2["tiers"]["B"]["tier"], "Q1")
        self.assertEqual(st2["summary"]["descoped_count"], 2)
        self.assertEqual(st2["summary"]["descoped_ratio"], 0.6667)
        self.assertEqual(st2["summary"]["pending_count"], 0)
        self.assertEqual(ds.duration_overrides(arch, st2), {"A": 3.3, "B": 2.2})
        cp_now = cpm.compute_cpm(
            [t.model_copy(deep=True) for t in sess.tasks.values()], ["gameplay"], duration_overrides=ds.duration_overrides(arch, st2)
        )
        self.assertEqual(cp_now.cp_length_hours, 7.5)
        self.assertEqual(cp_now.total_all_hours, 7.5)

    def test_cannot_meet_without_any_candidate(self):
        # 链 Z(4h,P0) → T(4h,TECH)：无可减任务，pending 为空、不产提案
        sess, arch = make_world([T("Z", 4.0, prio="P0"), T("T", 4.0, kind="TECH", deps=("Z",))])
        st, out = plan(sess, arch, report(4.0, 8.0))

        self.assertEqual(out["status"], "cannot_meet")
        self.assertEqual(out["gap_before_hours"], 4.0)
        self.assertEqual(out["gap_after_hours"], 4.0)
        self.assertEqual(out["residual_gap_hours"], 4.0)
        self.assertEqual(out["projected_gap_after_hours"], 4.0)
        self.assertEqual(out["cp_before_hours"], 8.0)
        self.assertEqual(out["cp_after_hours"], 8.0)
        self.assertEqual(out["cp_gain_hours"], 0.0)
        self.assertEqual(out["projected_cp_after_hours"], 8.0)
        self.assertEqual(out["applied"], [])
        self.assertEqual(out["pending"], [])
        self.assertIsNone(out["proposal"])
        self.assertIsNone(out["proposal_id"])
        self.assertEqual(st["tiers"], {})
        self.assertEqual(st["seq"], 0)
        self.assertEqual(st["proposals"], [])
        self.assertEqual(st["history"], [])
        self.assertEqual(st["summary"]["pending_count"], 0)
        self.assertEqual(out["descoped_count"], 0)
        self.assertEqual(out["descoped_ratio"], 0.0)
        self.assertEqual(out["quota_max"], 1)

        fmap = forbidden_map(out)
        self.assertIn(("T", "Q2"), fmap)
        self.assertIn("受保护工种", fmap[("T", "Q2")])
        self.assertIn("TECH", fmap[("T", "Q2")])
        self.assertIn(("Z", "Q2"), fmap)
        self.assertIn("P0", fmap[("Z", "Q2")])
        self.assertEqual(len(out["forbidden"]), 2)
        self.assertIn("cannot_meet", out["message"])

    def test_quota_default_limits_descoped_ratio(self):
        # 默认策略 max_descoped_ratio=0.35：5 个生产任务 → quota_max = floor(1.75) = 1
        # T1→T2→T3（各 4h）关键路径 + 独立 F1/F2（各 1h）；缺 3h，T1 降两步仅省 1.8h，配额已满
        tasks = [
            T("T1", 4.0),
            T("T2", 4.0, deps=("T1",)),
            T("T3", 4.0, deps=("T2",)),
            T("F1", 1.0),
            T("F2", 1.0),
        ]
        sess, arch = make_world(tasks)
        st, out = plan(sess, arch, report(9.0, 12.0), config=None)

        self.assertEqual(out["status"], "cannot_meet")
        self.assertEqual(out["cp_before_hours"], 12.0)
        self.assertEqual(out["cp_after_hours"], 10.2)
        self.assertEqual(out["cp_gain_hours"], 1.8)
        self.assertEqual(out["gap_before_hours"], 3.0)
        self.assertEqual(out["gap_after_hours"], 1.2)
        self.assertEqual(out["residual_gap_hours"], 1.2)
        self.assertEqual(out["projected_cp_after_hours"], 10.2)
        self.assertEqual(pairs(out["applied"]), [("T1", "Q3", "Q2"), ("T1", "Q2", "Q1")])
        self.assertEqual([c["factor"] for c in out["applied"]], [0.8, 0.55])
        self.assertEqual(out["applied"][0]["hours_before"], 4.0)
        self.assertEqual(out["applied"][0]["hours_after"], 3.2)
        self.assertEqual(out["applied"][1]["hours_before"], 3.2)
        self.assertEqual(out["applied"][1]["hours_after"], 2.2)
        self.assertEqual(out["pending"], [])
        self.assertIsNone(out["proposal"])
        self.assertEqual(out["descoped_count"], 1)
        self.assertEqual(out["descoped_ratio"], 0.2)
        self.assertEqual(out["quota_max"], 1)
        self.assertEqual(out["q0_cap"], 1)  # max(1, ceil(0.1 * 5))
        self.assertEqual(out["production_count"], 5)
        self.assertEqual(out["steps_used"], 2)
        self.assertEqual(out["total_step_cap"], 10)
        self.assertEqual(out["total_hours_before"], 14.0)
        self.assertEqual(out["total_hours_after"], 12.2)
        self.assertEqual(out["total_saved_hours"], 1.8)

        self.assertEqual(set(st["tiers"]), {"T1"})
        self.assertEqual(st["tiers"]["T1"]["tier"], "Q1")
        self.assertEqual(st["tiers"]["T1"]["from"], "Q3")
        self.assertEqual(st["tiers"]["T1"]["steps"], 2)
        self.assertEqual(st["tiers"]["T1"]["authorization"], "auto")
        self.assertEqual(ds.duration_overrides(arch, st), {"T1": 2.2})
        self.assertEqual(st["summary"]["descoped_count"], 1)
        self.assertEqual(st["summary"]["descoped_ratio"], 0.2)

        # 配额已满：其余生产任务即使可降（P2 非 core）也因配额被禁止
        fmap = forbidden_map(out)
        for tid in ("T2", "T3", "F1", "F2"):
            self.assertIn((tid, "Q2"), fmap, tid)
            reason = fmap[(tid, "Q2")]
            self.assertIn("配额", reason)
            self.assertIn("1/1", reason)
            self.assertNotIn(tid, st["tiers"])
        self.assertIn(("T1", "Q0"), fmap)
        self.assertIn("max_steps_per_task", fmap[("T1", "Q0")])
        self.assertIn("cannot_meet", out["message"])

    def test_quota_zero_blocks_all(self):
        # 2 个生产任务，默认 0.35 → floor(0.7) = 0：配额为 0，任何任务都不可自动减
        sess, arch = make_world([T("A", 4.0), T("B", 4.0, deps=("A",))])
        before = snapshot(sess)
        st, out = plan(sess, arch, report(7.0, 8.0), config=None)

        self.assertEqual(out["status"], "cannot_meet")
        self.assertEqual(out["quota_max"], 0)
        self.assertEqual(out["q0_cap"], 1)
        self.assertEqual(out["production_count"], 2)
        self.assertEqual(out["cp_before_hours"], 8.0)
        self.assertEqual(out["cp_after_hours"], 8.0)
        self.assertEqual(out["cp_gain_hours"], 0.0)
        self.assertEqual(out["gap_before_hours"], 1.0)
        self.assertEqual(out["gap_after_hours"], 1.0)
        self.assertEqual(out["residual_gap_hours"], 1.0)
        self.assertEqual(out["projected_cp_after_hours"], 8.0)
        self.assertEqual(out["projected_gap_after_hours"], 1.0)
        self.assertEqual(out["applied"], [])
        self.assertEqual(out["pending"], [])
        self.assertIsNone(out["proposal"])
        self.assertEqual(st["tiers"], {})
        self.assertEqual(st["seq"], 0)
        self.assertEqual(st["history"], [])
        self.assertEqual(out["descoped_count"], 0)
        self.assertEqual(out["descoped_ratio"], 0.0)

        fmap = forbidden_map(out)
        self.assertIn(("A", "Q2"), fmap)
        self.assertIn(("B", "Q2"), fmap)
        for tid in ("A", "B"):
            reason = fmap[(tid, "Q2")]
            self.assertIn("配额", reason)
            self.assertIn("0/0", reason)
            self.assertNotIn(tid, st["tiers"])
        self.assertEqual(snapshot(sess), before)
        self.assertIn("cannot_meet", out["message"])


# ---------------------------------------------------------------------------
# ⑨ cpm 可选 duration_overrides：生效且旧调用不变
# ---------------------------------------------------------------------------


class CpmOverrideTests(unittest.TestCase):
    def test_effective_duration(self):
        a = T("A", 4.0)
        a.delay_hours = 1.0
        b = T("B", 6.0, deps=("A",))

        # 旧调用（不传 overrides）：estimate + delay
        self.assertEqual(cpm._effective_duration(a), 5.0)
        self.assertEqual(cpm._effective_duration(b), 6.0)
        self.assertEqual(cpm._effective_duration(b, None), 6.0)
        self.assertEqual(cpm._effective_duration(b, {}), 6.0)
        # 命中 override：替换 estimate，仍加 delay
        self.assertEqual(cpm._effective_duration(a, {"A": 2.0}), 3.0)
        self.assertEqual(cpm._effective_duration(b, {"B": 2.0}), 2.0)
        # 未命中（含不相关任务）→ 回退 estimate
        self.assertEqual(cpm._effective_duration(a, {"B": 2.0}), 5.0)
        self.assertEqual(cpm._effective_duration(b, {"Z": 3.0}), 6.0)
        # 非法值 → 回退 estimate（NaN / inf / 非数值 / bool / None）
        for bad in ("bad", None, True, False, float("nan"), float("inf"), float("-inf"), [1.0]):
            with self.subTest(bad=repr(bad)):
                self.assertEqual(cpm._effective_duration(b, {"B": bad}), 6.0)
        # 负值按 0 计（+ delay），不低于 0
        self.assertEqual(cpm._effective_duration(b, {"B": -5.0}), 0.0)
        # 字符串数值可接受
        self.assertEqual(cpm._effective_duration(b, {"B": "2.5"}), 2.5)
        self.assertEqual(cpm._effective_duration(b, {"B": 0}), 0.0)

    def test_compute_cpm_with_overrides(self):
        tasks = [T("A", 4.0), T("B", 6.0, deps=("A",))]
        tasks[0].delay_hours = 1.0

        base = cpm.compute_cpm(tasks, ["gameplay"])
        self.assertEqual(base.cp_length_hours, 11.0)
        self.assertEqual(base.total_all_hours, 11.0)
        self.assertEqual(base.main_path, ["A", "B"])
        self.assertEqual((tasks[0].es, tasks[0].ef), (0.0, 5.0))
        self.assertEqual((tasks[1].es, tasks[1].ef), (5.0, 11.0))
        for t in tasks:
            self.assertTrue(t.is_critical)
            self.assertTrue(t.on_main_critical_path)
            self.assertEqual(t.slack, 0.0)

        # 同时 override 两个任务：A 有效工时 2.0(+delay 1.0)=3.0；B 3.0 → CP=6.0
        ov = cpm.compute_cpm(tasks, ["gameplay"], duration_overrides={"A": 2.0, "B": 3.0})
        self.assertEqual(ov.cp_length_hours, 6.0)
        self.assertEqual(ov.total_all_hours, 6.0)
        self.assertEqual(ov.main_path, ["A", "B"])
        self.assertEqual((tasks[0].es, tasks[0].ef), (0.0, 3.0))
        self.assertEqual((tasks[1].es, tasks[1].ef), (3.0, 6.0))

        # 只 override 非关键/一个任务：A override 2.5 → 2.5+1.0+6.0 = 9.5
        ov2 = cpm.compute_cpm(tasks, ["gameplay"], duration_overrides={"A": 2.5})
        self.assertEqual(ov2.cp_length_hours, 9.5)
        self.assertEqual(ov2.total_all_hours, 9.5)
        self.assertEqual(ov2.main_path, ["A", "B"])

        # 非法 override 回退旧行为：CP 仍为 11.0
        ov_bad = cpm.compute_cpm(tasks, ["gameplay"], duration_overrides={"A": "bad", "B": None})
        self.assertEqual(ov_bad.cp_length_hours, 11.0)
        self.assertEqual(ov_bad.total_all_hours, 11.0)

        # tasks 也接受 dict[str, TaskRecord]（现有行为），overrides 照常生效
        task_dict = {t.task_id: t for t in tasks}
        ov_dict = cpm.compute_cpm(task_dict, ["gameplay"], duration_overrides={"A": 2.0, "B": 3.0})
        self.assertEqual(ov_dict.cp_length_hours, 6.0)
        self.assertEqual(ov_dict.total_all_hours, 6.0)
        self.assertEqual(ov_dict.main_path, ["A", "B"])

    def test_compute_cpm_legacy_calls_unchanged(self):
        tasks = [T("A", 4.0), T("B", 6.0, deps=("A",)), T("C", 2.0, deps=("B",)), T("D", 1.0, deps=("A",))]

        # 旧调用形式：compute_cpm(tasks, lead_pillars)（位置参数）
        legacy = cpm.compute_cpm(tasks, ["gameplay", "narrative"])
        self.assertEqual(legacy.cp_length_hours, 12.0)
        self.assertEqual(legacy.total_all_hours, 13.0)
        self.assertEqual(legacy.main_path, ["A", "B", "C"])
        self.assertEqual(legacy.baseline_cp_length_hours, 12.0)
        # D 在 A 之后并行于 B→C，有 slack
        self.assertEqual((tasks[0].es, tasks[0].ef), (0.0, 4.0))
        self.assertEqual((tasks[1].es, tasks[1].ef), (4.0, 10.0))
        self.assertEqual((tasks[2].es, tasks[2].ef), (10.0, 12.0))
        self.assertEqual((tasks[3].es, tasks[3].ef), (4.0, 5.0))
        self.assertEqual(tasks[3].slack, 7.0)
        self.assertFalse(tasks[3].is_critical)
        self.assertTrue(all(tasks[i].is_critical for i in range(3)))

        # 旧调用：不传 lead_pillars、不传 overrides
        only_tasks = [T("A", 4.0), T("B", 6.0, deps=("A",))]
        s1 = cpm.compute_cpm(only_tasks)
        self.assertEqual(s1.cp_length_hours, 10.0)
        self.assertEqual(s1.main_path, ["A", "B"])

        # 旧调用：位置传 concurrency / baseline_cp_length，不传 overrides
        tasks2 = [T("A", 4.0), T("B", 6.0, deps=("A",))]
        s2 = cpm.compute_cpm(tasks2, ["gameplay"], {"dev": 1}, 10.0)
        self.assertEqual(s2.cp_length_hours, 10.0)
        self.assertEqual(s2.total_all_hours, 10.0)
        self.assertEqual(s2.main_path, ["A", "B"])
        self.assertEqual(s2.baseline_cp_length_hours, 10.0)

        # 显式 duration_overrides=None 与不传等价；= {} 也与不传逐字段一致
        def fields(task_list):
            return [
                (t.es, t.ef, t.ls, t.lf, t.slack, t.is_critical, t.on_main_critical_path, t.resource_wait_hours)
                for t in task_list
            ]

        t_a = [T("A", 4.0), T("B", 6.0, deps=("A",)), T("D", 1.0, deps=("A",))]
        t_b = [T("A", 4.0), T("B", 6.0, deps=("A",)), T("D", 1.0, deps=("A",))]
        t_c = [T("A", 4.0), T("B", 6.0, deps=("A",)), T("D", 1.0, deps=("A",))]
        r_a = cpm.compute_cpm(t_a, ["gameplay"])
        r_b = cpm.compute_cpm(t_b, ["gameplay"], duration_overrides=None)
        r_c = cpm.compute_cpm(t_c, ["gameplay"], duration_overrides={})
        self.assertEqual(fields(t_a), fields(t_b))
        self.assertEqual(fields(t_a), fields(t_c))
        self.assertEqual(r_a.cp_length_hours, r_b.cp_length_hours)
        self.assertEqual(r_b.cp_length_hours, r_c.cp_length_hours)
        self.assertEqual(r_a.main_path, r_c.main_path)
        self.assertEqual(r_a.total_all_hours, r_c.total_all_hours)

        # 旧调用 result 的 progress / waived 字段行为不变（无跟踪计划时 progress 为 0.0 百分比、waived 为空）
        for summary in (r_a, legacy):
            self.assertEqual(summary.progress_all, 0.0)
            self.assertEqual(summary.progress_cp, 0.0)
            self.assertEqual(summary.waived_tasks, [])

    def test_cpm_override_still_handles_criticality_after_change(self):
        # 两条并行路径：A→B（4+6=10）与 C→D（7+6=13，关键）；降低 C、D 后 A→B 成为关键路径
        tasks = [
            T("A", 4.0),
            T("B", 6.0, deps=("A",)),
            T("C", 7.0),
            T("D", 6.0, deps=("C",)),
        ]
        base = cpm.compute_cpm(tasks, ["gameplay"])
        self.assertEqual(base.cp_length_hours, 13.0)
        self.assertEqual(base.main_path, ["C", "D"])

        overrides = {"C": 7.0 * 0.55, "D": 6.0 * 0.55}  # C=3.85, D=3.3 → 路径 7.15 < A→B 10
        ov = cpm.compute_cpm(tasks, ["gameplay"], duration_overrides=overrides)
        self.assertEqual(ov.cp_length_hours, 10.0)
        self.assertEqual(ov.main_path, ["A", "B"])
        self.assertTrue(tasks[0].is_critical and tasks[1].is_critical)
        self.assertFalse(tasks[2].is_critical or tasks[3].is_critical)
        # 总工时 4+6+3.85+3.3 = 17.15
        self.assertAlmostEqual(ov.total_all_hours, 17.15, places=6)


# ---------------------------------------------------------------------------
# 策略 / 状态存取 / 质量指令过滤 / 幂等复用
# ---------------------------------------------------------------------------


class PolicyConfigTests(unittest.TestCase):
    def test_policy_defaults(self):
        p = ds.policy_from_config(None)
        self.assertEqual(p["enabled"], True)
        self.assertEqual(p["factors"], {"Q3": 1.0, "Q2": 0.8, "Q1": 0.55, "Q0": 0.25})
        self.assertEqual(p["max_descoped_ratio"], 0.35)
        self.assertEqual(p["max_q0_ratio"], 0.1)
        self.assertEqual(p["max_steps_per_task"], 2)
        self.assertEqual(p["auto_priorities"], ["P2"])
        self.assertEqual(p["q0_requires_human"], True)
        self.assertEqual(p["protect_core_below"], "Q2")
        self.assertEqual(p["protected_kinds"], ["INTEG", "QA_FINAL", "TECH"])
        self.assertEqual(set(p["tier_notes"]), {"Q3", "Q2", "Q1", "Q0"})
        self.assertEqual(p["tier_notes"]["Q3"], "完整质量")
        # 返回的是副本：修改不影响下一次默认值
        p["factors"]["Q2"] = 0.01
        p["tier_notes"]["Q3"] = "changed"
        p2 = ds.policy_from_config(None)
        self.assertEqual(p2["factors"]["Q2"], 0.8)
        self.assertEqual(p2["tier_notes"]["Q3"], "完整质量")

    def test_policy_from_config_merge_forms(self):
        full = {
            "descoping": {
                "factors": {"Q2": 0.7},
                "max_descoped_ratio": 0.5,
                "max_q0_ratio": 0.2,
                "max_steps_per_task": 3,
                "tier_notes": {"Q2": "自定义 Q2"},
            },
            "orchestrator": {"something_else": True},
        }
        p = ds.policy_from_config(full)
        # 深合并：只覆盖给出的档位，其余保持默认
        self.assertEqual(p["factors"], {"Q3": 1.0, "Q2": 0.7, "Q1": 0.55, "Q0": 0.25})
        self.assertEqual(p["max_descoped_ratio"], 0.5)
        self.assertEqual(p["max_q0_ratio"], 0.2)
        self.assertEqual(p["max_steps_per_task"], 3)
        self.assertEqual(p["tier_notes"]["Q2"], "自定义 Q2")
        self.assertEqual(p["tier_notes"]["Q3"], "完整质量")
        self.assertEqual(p["auto_priorities"], ["P2"])

        # descoping 子块直接传入
        sub = {"factors": {"Q2": 0.7}, "max_descoped_ratio": 0.5, "max_q0_ratio": 0.2, "max_steps_per_task": 3}
        self.assertEqual(ds.policy_from_config(sub)["factors"]["Q2"], 0.7)
        self.assertEqual(ds.policy_from_config(sub)["max_descoped_ratio"], 0.5)
        # 嵌套在 orchestrator / runtime 下
        self.assertEqual(
            ds.policy_from_config({"orchestrator": {"descoping": {"max_descoped_ratio": 0.2}}})[
                "max_descoped_ratio"
            ],
            0.2,
        )
        self.assertEqual(
            ds.policy_from_config({"runtime": {"task_descoping": {"max_steps_per_task": 1}}})[
                "max_steps_per_task"
            ],
            1,
        )
        # 空 config / 无关 config → 默认
        self.assertEqual(ds.policy_from_config({})["max_descoped_ratio"], 0.35)
        self.assertEqual(ds.policy_from_config({"server": {"port": 8000}})["max_steps_per_task"], 2)

    def test_policy_hard_rules_cannot_be_relaxed(self):
        # auto_priorities 只能收紧到 P2 子集：写 P1/P0 不会放宽自动授权
        p = ds.policy_from_config({"descoping": {"auto_priorities": ["P1", "P0", "P2"]}})
        self.assertEqual(p["auto_priorities"], ["P2"])
        self.assertEqual(ds.policy_from_config({"descoping": {"auto_priorities": []}})["auto_priorities"], [])
        # Q0 一律人工
        self.assertTrue(ds.policy_from_config({"descoping": {"q0_requires_human": False}})["q0_requires_human"])
        # 硬保护工种只能追加，不能移除
        p2 = ds.policy_from_config({"descoping": {"protected_kinds": ["SYS"]}})
        self.assertEqual(p2["protected_kinds"], ["INTEG", "QA_FINAL", "SYS", "TECH"])
        # 比例限制在 [0, 1]
        self.assertEqual(ds.policy_from_config({"descoping": {"max_q0_ratio": 5}})["max_q0_ratio"], 1.0)
        self.assertEqual(ds.policy_from_config({"descoping": {"max_descoped_ratio": -1}})["max_descoped_ratio"], 0.0)
        # 非法 max_steps → 默认 2；合法 0 保留
        self.assertEqual(ds.policy_from_config({"descoping": {"max_steps_per_task": "bad"}})["max_steps_per_task"], 2)
        self.assertEqual(ds.policy_from_config({"descoping": {"max_steps_per_task": 0}})["max_steps_per_task"], 0)
        # 非法 factors → 默认值
        self.assertEqual(
            ds.policy_from_config({"descoping": {"factors": {"Q2": -3, "Q1": "x"}}})["factors"],
            {"Q3": 1.0, "Q2": 0.8, "Q1": 0.55, "Q0": 0.25},
        )

    def test_config_factors_drive_duration_overrides(self):
        # config 覆盖系数后，工时与 CPM 都按新系数走：Q2=0.7 → A 4.0*0.7=2.8，B 4.0*0.7=2.8
        sess, arch = make_world([T("A", 4.0), T("B", 4.0, deps=("A",))])
        cfg = {"descoping": {"factors": {"Q2": 0.7}, "max_descoped_ratio": 1.0, "max_steps_per_task": 1}}
        st, out = plan(sess, arch, {"available_hours": 6.0, "estimated_remaining_hours": 8.0}, config=cfg)
        self.assertEqual(out["status"], "auto_resolved")
        # A、B 同在关键路径且收益相同 → 按 task_id 决胜，A 先于 B
        self.assertEqual(pairs(out["applied"]), [("A", "Q3", "Q2"), ("B", "Q3", "Q2")])
        self.assertEqual(out["cp_after_hours"], 5.6)
        self.assertEqual(out["gap_after_hours"], -0.4)
        self.assertEqual(ds.duration_overrides(arch, st, ds.policy_from_config(cfg)), {"A": 2.8, "B": 2.8})
        # 不显式传 policy 时用默认 0.8：A=3.2, B=3.2
        self.assertEqual(ds.duration_overrides(arch, st), {"A": 3.2, "B": 3.2})

    def test_disabled_policy_does_not_descope(self):
        # enabled=False：即使有缺口也不减重（视为信息不足/不启用，不改档、不建提案）
        sess, arch = make_world([T("A", 8.0)])
        before = snapshot(sess)
        st, out = plan(sess, arch, report(6.0, 8.0), config={"descoping": {"enabled": False}})
        self.assertEqual(out["status"], "cannot_meet")
        self.assertEqual(out["gap_before_hours"], 2.0)
        self.assertEqual(out["gap_after_hours"], 2.0)
        self.assertEqual(out["residual_gap_hours"], 2.0)
        self.assertEqual(out["applied"], [])
        self.assertEqual(out["pending"], [])
        self.assertEqual(st["tiers"], {})
        self.assertEqual(st["proposals"], [])
        self.assertEqual(out["cp_before_hours"], 8.0)
        self.assertEqual(out["cp_after_hours"], 8.0)
        self.assertEqual(out["descoped_count"], 0)
        self.assertIn("enabled=false", out["message"])
        self.assertEqual(st["last_outcome"]["status"], "cannot_meet")
        self.assertEqual(snapshot(sess), before)


class QualityDirectivesFilterTests(unittest.TestCase):
    def test_quality_directives_filter_and_defaults(self):
        sess, arch = make_world(
            [T("T1", 4.0), T("T2", 6.0, deps=("T1",)), T("T3", 2.0, deps=("T2",))]
        )
        st, out = plan(sess, arch, report(9.0, 12.0))
        self.assertEqual(out["status"], "auto_resolved")

        # 无 task_ids：全部已降档任务
        qd = ds.quality_directives(arch, st)
        self.assertEqual(set(qd["tiers"]), {"T1", "T2"})
        self.assertEqual(qd["schema_version"], "quality-directives/v1")
        self.assertEqual(qd["summary"]["total"], 2)
        self.assertEqual(qd["summary"]["descoped_tasks"], 2)
        self.assertEqual(qd["summary"]["task_ids"], ["T1", "T2"])
        self.assertFalse(qd["summary"]["filtered_by_task_ids"])
        self.assertEqual(qd["policy"]["factors"], {"Q3": 1.0, "Q2": 0.8, "Q1": 0.55, "Q0": 0.25})

        # task_ids 过滤：只保留其中已降档的
        only_t1 = ds.quality_directives(arch, st, task_ids=["T1"])
        self.assertEqual(set(only_t1["tiers"]), {"T1"})
        self.assertEqual(only_t1["summary"]["task_ids"], ["T1"])
        self.assertTrue(only_t1["summary"]["filtered_by_task_ids"])
        self.assertEqual(only_t1["summary"]["by_tier"], {"Q2": 1, "Q1": 0, "Q0": 0})
        # 过滤到未降档/不存在任务 → 空 tiers
        none = ds.quality_directives(arch, st, task_ids=["T3", "NOPE"])
        self.assertEqual(none["tiers"], {})
        self.assertEqual(none["summary"]["total"], 0)
        self.assertEqual(none["summary"]["task_ids"], [])
        self.assertEqual(none["summary"]["by_tier"], {"Q2": 0, "Q1": 0, "Q0": 0})

        # 未降档任务不出现（空状态 / 无 tiers 的 state）
        for state in (ds.empty_state(PROJECT, "v1"), {}, None):
            qd0 = ds.quality_directives(arch, state)
            self.assertEqual(qd0["tiers"], {})
            self.assertEqual(qd0["summary"]["total"], 0)
            self.assertTrue(qd0["notes"])

        # task_tier：默认 Q3；已降档返回当前档位；兼容裸 tiers / 未知 id
        self.assertEqual(ds.task_tier(st, "T1"), "Q2")
        self.assertEqual(ds.task_tier(st, "T2"), "Q1")
        self.assertEqual(ds.task_tier(st, "T3"), "Q3")
        self.assertEqual(ds.task_tier(st, "NOPE"), "Q3")
        self.assertEqual(ds.task_tier({}, "T1"), "Q3")
        self.assertEqual(ds.task_tier(None, "T1"), "Q3")
        self.assertEqual(ds.task_tier({"tiers": {"X": {"tier": "Q0"}}}, "X"), "Q0")
        self.assertEqual(ds.task_tier({"tiers": {"X": {"tier": "bogus"}}}, "X"), "Q3")

        # policy 参数可覆盖系数
        cfg_policy = ds.policy_from_config({"descoping": {"factors": {"Q1": 0.5}}})
        qd_custom = ds.quality_directives(arch, st, cfg_policy)
        self.assertEqual(qd_custom["tiers"]["T2"]["factor"], 0.5)
        self.assertEqual(qd_custom["policy"]["factors"]["Q1"], 0.5)

    def test_duration_overrides_edge_cases(self):
        arch = {
            "modules": [{"module_id": "M-GAME", "core": False}],
            "tasks": [
                {"task_id": "A", "module_id": "M-GAME", "estimate_hours": 4.0},
                {"task_id": "B", "module_id": "M-GAME", "estimate_hours": 6.0},
                {"task_id": "NOEST", "module_id": "M-GAME"},
                {"task_id": "BADEST", "module_id": "M-GAME", "estimate_hours": "oops"},
            ],
        }
        st = {
            "tiers": {
                "A": {"tier": "Q2", "from": "Q3", "steps": 1},  # 4*0.8=3.2
                "B": {"tier": "Q1", "from": "Q3", "steps": 2},  # 6*0.55=3.3
                "NOEST": {"tier": "Q0", "from": "Q3", "steps": 3},  # 无基准工时 → 不覆盖
                "BADEST": {"tier": "Q1", "from": "Q3", "steps": 2},  # 非法基准 → 不覆盖
                "GHOST": {"tier": "Q0", "from": "Q3", "steps": 3},  # architecture 中无此任务 → 不覆盖
            }
        }
        ov = ds.duration_overrides(arch, st)
        self.assertEqual(ov, {"A": 3.2, "B": 3.3})
        for key, value in ov.items():
            self.assertIsInstance(value, float)
        # 空/裸状态 → 无覆盖
        self.assertEqual(ds.duration_overrides(arch, ds.empty_state(PROJECT, "v1")), {})
        self.assertEqual(ds.duration_overrides(arch, {}), {})
        self.assertEqual(ds.duration_overrides({}, st), {})
        # 自定义系数生效
        pol = ds.policy_from_config({"factors": {"Q2": 0.5, "Q1": 0.25, "Q0": 0.1}})
        self.assertEqual(ds.duration_overrides(arch, st, pol), {"A": 2.0, "B": 1.5})


class StateStorageTests(unittest.TestCase):
    def test_empty_state_shape(self):
        st = ds.empty_state("PRJ-X", "v9")
        self.assertEqual(st["schema_version"], ds.SCHEMA_VERSION)
        self.assertEqual(st["schema_version"], "descoping/v1")
        self.assertEqual(st["project_id"], "PRJ-X")
        self.assertEqual(st["spec_version"], "v9")
        self.assertEqual(st["seq"], 0)
        self.assertEqual(st["tiers"], {})
        self.assertEqual(st["proposals"], [])
        self.assertEqual(st["history"], [])
        self.assertEqual(st["summary"]["descoped_count"], 0)
        self.assertEqual(st["summary"]["pending_count"], 0)
        st2 = ds.empty_state("PRJ-Y")
        self.assertEqual(st2["project_id"], "PRJ-Y")
        self.assertIsNone(st2["spec_version"])

    def test_save_load_roundtrip_and_corruption(self):
        sess, arch = make_world([T("A", 6.0, prio="P1"), T("B", 4.0, prio="P2", deps=("A",))])
        st, out = plan(sess, arch, report(7.5, 10.0))
        self.assertEqual(out["status"], "awaiting_approval")

        with tempfile.TemporaryDirectory() as root:
            ds.save_state(root, PROJECT, st)
            path = os.path.join(root, PROJECT, "descoping_state.json")
            self.assertTrue(os.path.isfile(path))
            # 原子写：不留临时文件
            self.assertEqual(sorted(os.listdir(os.path.join(root, PROJECT))), ["descoping_state.json"])

            loaded = ds.load_state(root, PROJECT)
            self.assertEqual(loaded, st)
            self.assertEqual(loaded["tiers"]["B"]["tier"], "Q1")
            self.assertEqual(loaded["proposals"][0]["proposal_id"], "PROP-0001")
            self.assertEqual(ds.task_tier(loaded, "B"), "Q1")
            self.assertEqual(ds.task_tier(loaded, "A"), "Q3")

            # 缺失项目 → empty_state
            missing = ds.load_state(root, "PRJ-MISSING")
            self.assertEqual(missing["schema_version"], "descoping/v1")
            self.assertEqual(missing["project_id"], "PRJ-MISSING")
            self.assertEqual(missing["tiers"], {})
            self.assertEqual(missing["seq"], 0)

            # 坏 JSON → 容错返回 empty_state（不抛异常）
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("{not valid json")
            corrupt = ds.load_state(root, PROJECT)
            self.assertEqual(corrupt["schema_version"], "descoping/v1")
            self.assertEqual(corrupt["project_id"], PROJECT)
            self.assertEqual(corrupt["tiers"], {})
            self.assertEqual(corrupt["proposals"], [])

            # 非 dict JSON → 容错
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("[1, 2, 3]")
            non_dict = ds.load_state(root, PROJECT)
            self.assertEqual(non_dict["tiers"], {})
            self.assertEqual(non_dict["schema_version"], "descoping/v1")

            # 空文件 → 容错
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("")
            empty_file = ds.load_state(root, PROJECT)
            self.assertEqual(empty_file["tiers"], {})

            # 再次保存（覆盖已有文件）→ 可读回
            ds.save_state(root, PROJECT, st)
            self.assertEqual(ds.load_state(root, PROJECT), st)

    def test_load_state_normalizes_legacy_shapes(self):
        # 老/残缺状态：缺 proposals/history/summary、tiers 记法不完整 → 规范化而不崩
        raw = {
            "schema_version": "descoping/v1",
            "project_id": "PRJ-OLD",
            "seq": 3,
            "tiers": {
                "A": {"tier": "Q2"},  # 缺 from/steps
                "B": {"tier": "Q0", "steps": 3},  # 缺 from
                "C": {"tier": "Q3", "from": "Q3", "steps": 0},  # 未降档记录 → 应被清掉
            },
        }
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "PRJ-OLD"), exist_ok=True)
            with open(os.path.join(root, "PRJ-OLD", "descoping_state.json"), "w", encoding="utf-8") as fh:
                json.dump(raw, fh)
            st = ds.load_state(root, "PRJ-OLD")
        self.assertEqual(st["schema_version"], "descoping/v1")
        self.assertEqual(st["seq"], 3)
        self.assertEqual(st["tiers"]["A"]["from"], "Q3")
        self.assertEqual(st["tiers"]["A"]["steps"], 1)
        self.assertEqual(st["tiers"]["B"]["from"], "Q3")  # 三档回退 Q3
        self.assertEqual(st["tiers"]["B"]["steps"], 3)
        self.assertNotIn("C", st["tiers"])
        self.assertEqual(st["proposals"], [])
        self.assertEqual(st["history"], [])
        self.assertEqual(ds.task_tier(st, "A"), "Q2")
        self.assertEqual(ds.task_tier(st, "B"), "Q0")
        self.assertEqual(ds.task_tier(st, "C"), "Q3")


class IdempotencyAndPurityTests(unittest.TestCase):
    def test_replan_reuses_pending_proposal(self):
        sess, arch = make_world([T("A", 6.0, prio="P1"), T("B", 4.0, prio="P2", deps=("A",))])
        rep = report(7.5, 10.0)
        st1, out1 = plan(sess, arch, rep)
        self.assertEqual(out1["status"], "awaiting_approval")
        self.assertEqual(out1["proposal_id"], "PROP-0001")
        self.assertFalse(out1["reused_proposal"])
        self.assertEqual(st1["seq"], 1)

        # 同一报告/同一状态再规划：不新开提案、不推进 seq、结果与首次一致，并标记 reused_proposal
        st2, out2 = plan(sess, arch, rep, state=st1, now="2026-12-17T07:05:00Z")
        self.assertEqual(out2["status"], "awaiting_approval")
        self.assertEqual(out2["proposal_id"], "PROP-0001")
        self.assertTrue(out2["reused_proposal"])
        self.assertEqual(st2["seq"], 1)
        self.assertEqual(len(st2["proposals"]), 1)
        self.assertEqual(st2["proposals"][0]["proposal_id"], "PROP-0001")
        self.assertEqual(st2["proposals"][0]["status"], "pending")
        self.assertEqual(pairs(out2["pending"]), pairs(out1["pending"]))
        # 重规划不重复应用已生效的自动降档：applied 只记录"本次调用新应用"的步骤
        self.assertEqual(out2["applied"], [])
        self.assertEqual(out2["cp_before_hours"], 8.2)  # B 已处 Q1：6 + 2.2
        self.assertEqual(out2["gap_before_hours"], 0.7)  # target=min(10, 8.2)=8.2；8.2-7.5
        self.assertEqual(out2["gap_after_hours"], 0.7)
        self.assertEqual(out2["residual_gap_hours"], -0.5)  # 8.2-1.2-7.5
        self.assertEqual(st2["tiers"], st1["tiers"])
        self.assertEqual(st2["summary"]["pending_count"], st1["summary"]["pending_count"])
        # 不重复追加 proposal 历史
        self.assertEqual([h["kind"] for h in st2["history"]], ["auto", "proposal"])
        self.assertEqual(st2["proposals"][0]["created_at"], NOW)

        # 经 save/load 后重规划仍复用同一提案
        with tempfile.TemporaryDirectory() as root:
            ds.save_state(root, PROJECT, st2)
            loaded = ds.load_state(root, PROJECT)
        st3, out3 = plan(sess, arch, rep, state=loaded)
        self.assertTrue(out3["reused_proposal"])
        self.assertEqual(out3["proposal_id"], "PROP-0001")
        self.assertEqual(st3["seq"], 1)
        self.assertEqual(len(st3["proposals"]), 1)

        # 报告变化（预算更紧，实际缺口更大）导致候选变化 → 旧 pending 提案 superseded，新提案 PROP-0002
        st4, out4 = plan(sess, arch, report(6.5, 10.0), state=st1)
        self.assertEqual(out4["status"], "awaiting_approval")
        self.assertEqual(out4["proposal_id"], "PROP-0002")
        self.assertFalse(out4["reused_proposal"])
        self.assertEqual(pairs(out4["pending"]), [("A", "Q3", "Q2"), ("A", "Q2", "Q1")])
        self.assertEqual(out4["cp_before_hours"], 8.2)  # B 已在 Q1（6 + 2.2）
        self.assertEqual(out4["gap_before_hours"], 1.7)  # target=min(10, 8.2)=8.2；8.2-6.5
        self.assertEqual(out4["residual_gap_hours"], -1.0)  # 8.2-2.7-6.5
        self.assertEqual(st4["seq"], 2)
        statuses = {p["proposal_id"]: p["status"] for p in st4["proposals"]}
        self.assertEqual(statuses, {"PROP-0001": "superseded", "PROP-0002": "pending"})
        self.assertEqual(st4["summary"]["pending_count"], 1)
        # 旧提案不能再被批准
        st_old, out_old = ds.approve_proposal(st4, "PROP-0001")
        self.assertEqual(out_old["status"], "not_pending")

    def test_rejected_proposal_is_not_reused(self):
        sess, arch = make_world([T("A", 6.0, prio="P1"), T("B", 4.0, prio="P2", deps=("A",))])
        rep = report(7.5, 10.0)
        st, out = plan(sess, arch, rep)
        pid = out["proposal_id"]
        st_rej, _ = ds.reject_proposal(st, pid)
        st2, out2 = plan(sess, arch, rep, state=st_rej)
        self.assertEqual(out2["status"], "awaiting_approval")
        # 被拒绝的旧提案不重用：新开提案，旧提案保持 rejected
        self.assertNotEqual(out2["proposal_id"], pid)
        self.assertFalse(out2["reused_proposal"])
        statuses = {p["proposal_id"]: p["status"] for p in st2["proposals"]}
        self.assertEqual(statuses[pid], "rejected")
        self.assertEqual(statuses[out2["proposal_id"]], "pending")
        self.assertEqual(st2["summary"]["pending_count"], 1)

    def test_plan_does_not_mutate_inputs(self):
        sess, arch = make_world([T("T1", 4.0), T("T2", 6.0, deps=("T1",)), T("T3", 2.0, deps=("T2",))])
        state = ds.empty_state(PROJECT, "v1")
        state["tiers"]["Z"] = {"tier": "Q2", "from": "Q3", "steps": 1, "authorization": "auto", "updated_at": NOW}
        before_sess = snapshot(sess)
        before_state = copy.deepcopy(state)
        before_arch = copy.deepcopy(arch)
        before_rep = report(9.0, 12.0)

        st, out = plan(sess, arch, before_rep, state=state)

        self.assertEqual(out["status"], "auto_resolved")
        self.assertEqual(state, before_state)
        self.assertEqual(snapshot(sess), before_sess)
        self.assertEqual(arch, before_arch)
        self.assertEqual(before_rep, report(9.0, 12.0))
        # 返回的 new_state 是独立对象
        self.assertIsNot(st, state)
        self.assertNotIn("Z", st["tiers"])  # 未在 architecture/session 中出现的旧档位被裁剪
        # 对结果再改也不影响入参
        st["tiers"]["T1"]["tier"] = "Q0"
        self.assertEqual(state, before_state)

    def test_approve_and_reject_do_not_mutate_input_state(self):
        sess, arch = make_world([T("A", 6.0, prio="P1"), T("B", 4.0, prio="P2", deps=("A",))])
        st, out = plan(sess, arch, report(7.5, 10.0))
        pid = out["proposal_id"]
        original = copy.deepcopy(st)

        st_appr, _ = ds.approve_proposal(st, pid, now=NOW2)
        self.assertEqual(st, original)
        self.assertIsNot(st_appr, st)
        st_rej, _ = ds.reject_proposal(st, pid, now=NOW2)
        self.assertEqual(st, original)
        self.assertIsNot(st_rej, st)
        # 重复处理同一份输入仍可按原状态分别走 approve 与 reject（纯函数）
        self.assertEqual(st_appr["proposals"][0]["status"], "approved")
        self.assertEqual(st_rej["proposals"][0]["status"], "rejected")


class ArchWithoutEstimateHoursTests(unittest.TestCase):
    """真实 arch-plan/v1 的 tasks 条目不带 estimate_hours（基准工时在 session.tasks 上）：
    plan 须回退 session.tasks 的 estimate_hours，并把基准快照进 state["baselines"]，
    供 engine._duration_overrides(arch, state) 在 arch 缺工时字段时仍能算出 CPM 覆盖。"""

    def _strip(self, arch):
        for t in arch["tasks"]:
            t.pop("estimate_hours", None)
        return arch

    def test_plan_and_overrides_fall_back_to_session_estimates(self):
        sess, arch = make_world([T("A", 4.0), T("B", 6.0, deps=("A",))])
        self._strip(arch)
        self.assertTrue(all("estimate_hours" not in t for t in arch["tasks"]))

        st, out = plan(sess, arch, report(9.0, 10.0))  # 缺口 1.0；只降关键路径上的 B 一步即填平

        self.assertEqual(out["status"], "auto_resolved")
        self.assertEqual(out["cp_before_hours"], 10.0)
        self.assertEqual(out["cp_after_hours"], 8.8)
        self.assertEqual(out["cp_gain_hours"], 1.2)
        self.assertEqual(out["gap_before_hours"], 1.0)
        self.assertEqual(out["gap_after_hours"], -0.2)
        self.assertEqual(pairs(out["applied"]), [("B", "Q3", "Q2")])
        self.assertEqual(out["applied"][0]["hours_before"], 6.0)
        self.assertEqual(out["applied"][0]["hours_after"], 4.8)
        self.assertEqual(out["applied"][0]["cp_gain_estimate_hours"], 1.2)
        self.assertEqual(st["tiers"]["B"]["tier"], "Q2")
        self.assertEqual(st["tiers"]["B"]["from"], "Q3")
        self.assertEqual(st["baselines"], {"A": 4.0, "B": 6.0})

        # arch 任务缺 estimate_hours，但 duration_overrides 用 state["baselines"] 回退 → 覆盖生效
        self.assertEqual(ds.duration_overrides(arch, st), {"B": 4.8})
        copies = [t.model_copy(deep=True) for t in sess.tasks.values()]
        cp_now = cpm.compute_cpm(copies, ["gameplay"], duration_overrides=ds.duration_overrides(arch, st))
        self.assertEqual(cp_now.cp_length_hours, 8.8)
        self.assertEqual(cp_now.total_all_hours, 8.8)
        self.assertEqual(cp_now.main_path, ["A", "B"])

        # quality_directives 只依赖 arch 的 substeps/验收项，不依赖 estimate_hours
        qd = ds.quality_directives(arch, st)
        self.assertEqual(sorted(qd["tiers"].keys()), ["B"])
        self.assertEqual(qd["tiers"]["B"]["tier"], "Q2")
        self.assertEqual(qd["tiers"]["B"]["from"], "Q3")
        self.assertEqual(qd["tiers"]["B"]["factor"], 0.8)
        self.assertEqual(len(qd["tiers"]["B"]["substeps"]), len(SUBSTEPS))
        self.assertTrue(all(s.startswith("[Q2 降广度]") for s in qd["tiers"]["B"]["substeps"]))

        # 落盘再读回后覆盖仍有效（baselines 随 state 持久化）
        with tempfile.TemporaryDirectory() as td:
            ds.save_state(td, PROJECT, st)
            loaded = ds.load_state(td, PROJECT)
        self.assertEqual(loaded["baselines"], {"A": 4.0, "B": 6.0})
        self.assertEqual(ds.duration_overrides(arch, loaded), {"B": 4.8})

    def test_arch_estimate_hours_still_takes_priority_over_baselines(self):
        arch = {"tasks": [{"task_id": "B", "estimate_hours": 10.0}]}
        st = ds.empty_state("P", "v1")
        st["tiers"] = {"B": {"tier": "Q2", "from": "Q3", "steps": 1}}
        st["baselines"] = {"B": 4.0}
        # arch 自带 estimate_hours 时优先（与契约一致）：10.0 * 0.8 = 8.0，而不是 4.0 * 0.8
        self.assertEqual(ds.duration_overrides(arch, st), {"B": 8.0})
        # arch 缺失 estimate_hours 时回退 state["baselines"]：4.0 * 0.8 = 3.2
        arch_none = {"tasks": [{"task_id": "B"}]}
        self.assertEqual(ds.duration_overrides(arch_none, st), {"B": 3.2})
        # arch 与 baselines 都没有 → 不产生 override（旧行为）
        st_no_base = copy.deepcopy(st)
        st_no_base["baselines"] = {}
        self.assertEqual(ds.duration_overrides(arch_none, st_no_base), {})

    def test_empty_state_has_empty_baselines(self):
        self.assertEqual(ds.empty_state("P", "v1")["baselines"], {})
        loaded = ds._normalize_state(ds.empty_state("P", "v1"), "P")
        self.assertEqual(loaded["baselines"], {})


if __name__ == "__main__":
    unittest.main()
