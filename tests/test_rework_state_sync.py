"""P1-2/P1-3/P1-4/P2-7 回归：返工状态同步、引擎缺省、场景迁移判据、api_key_env。

跨层契约（P1-2）：L3 reject_total 快照（组 delivery 撤销 + blockers +
rework_scope）→ L2 dispatched 同步为 REWORK_REQUESTED（一等状态，含
rework 记录）→ sync_execution 自动重派 → 再交付回 MILESTONE_ACTIVE →
下一代次打回可再次同步；全程不误伤已合流/在途/未打回组，重复 sync 幂等。
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from orchestrator.dag_builder import resolve_engine_plugin_id
from orchestrator.e1_planner import _runtime_integ_write_scope
from orchestrator.engine import (
    OrchestratorEngine,
    apply_l3_rework_sync,
    frozen_scenario_invalid,
)
from orchestrator.verifier.qa_client import QaModelRegistry
from se_contracts.schemas import OrchestratorError


def _snap_group(*, delivery=None, blockers=(), scope_ids=None):
    grp = {"delivery": delivery, "blockers": list(blockers)}
    if scope_ids is not None:
        grp["rework_scope"] = {
            "task_ids": list(scope_ids),
            "preserved_task_ids": [],
            "mode": "selective",
        }
    return grp


class TestReworkStateSync(unittest.TestCase):
    def _dispatched(self):
        return {
            "TG-M01": {"status": "MILESTONE_ACTIVE", "authorization_id": "a1"},
            "TG-M02": {"status": "MILESTONE_ACTIVE", "authorization_id": "a2"},
            "TG-M03": {"status": "DISPATCHED", "authorization_id": "a3"},
        }

    def test_reject_total_syncs_only_bounced_group(self):
        dispatched = self._dispatched()
        snap = {
            # 被打回：delivery 撤销、子项 missing、带返工范围
            "TG-M01": _snap_group(blockers=["SYS-001"], scope_ids=["SYS-001"]),
            # 已合流组：delivery 在场，不得误伤（146 轮教训）
            "TG-M02": _snap_group(
                delivery={"status": "MILESTONE_ACTIVE"},
                blockers=["SYS-002"], scope_ids=["SYS-002"]),
            # 在途组：无 rework_scope，不得误伤
            "TG-M03": _snap_group(blockers=["SYS-003"]),
        }
        transitions = apply_l3_rework_sync(
            dispatched, snap, integration_state="REWORK",
            rework_generation=2, synced_at="2026-12-21T00:00:00Z")
        self.assertEqual([t["group_id"] for t in transitions], ["TG-M01"])
        rec = dispatched["TG-M01"]
        self.assertEqual(rec["status"], "REWORK_REQUESTED")
        self.assertEqual(rec["rework_task_ids"], ["SYS-001"])
        self.assertEqual(rec["rework"]["source"], "l3_reject_total")
        self.assertEqual(rec["rework"]["previous_status"], "MILESTONE_ACTIVE")
        self.assertEqual(rec["rework_synced_generation"], 2)
        self.assertEqual(dispatched["TG-M02"]["status"], "MILESTONE_ACTIVE")
        self.assertEqual(dispatched["TG-M03"]["status"], "DISPATCHED")

    def test_sync_idempotent_and_generation_guard(self):
        dispatched = self._dispatched()
        snap = {"TG-M01": _snap_group(blockers=["SYS-001"], scope_ids=["SYS-001"])}
        first = apply_l3_rework_sync(
            dispatched, snap, integration_state="REWORK", rework_generation=2)
        self.assertEqual(len(first), 1)
        # 重复 sync 同一代次：已是 REWORK_REQUESTED，不再迁移
        second = apply_l3_rework_sync(
            dispatched, snap, integration_state="REWORK", rework_generation=2)
        self.assertEqual(second, [])
        # 再交付回 MILESTONE_ACTIVE 后，旧代次快照不得再次打回
        dispatched["TG-M01"]["status"] = "MILESTONE_ACTIVE"
        stale = apply_l3_rework_sync(
            dispatched, snap, integration_state="REWORK", rework_generation=2)
        self.assertEqual(stale, [])
        # 新一代次打回可再次同步（打回→重派→再交付→再打回闭环）
        fresh = apply_l3_rework_sync(
            dispatched, snap, integration_state="REWORK", rework_generation=3)
        self.assertEqual([t["group_id"] for t in fresh], ["TG-M01"])

    def test_collecting_remaining_group_and_fresh_redispatch_untouched(self):
        dispatched = self._dispatched()
        # 一组改版先合入后 integration 回 COLLECTING，其余打回组仍须同步；
        # 刚重派的组（DISPATCHED + rework_scope）不得被打回形成循环。
        dispatched["TG-M03"]["status"] = "DISPATCHED"
        snap = {
            "TG-M01": _snap_group(blockers=["SYS-001"], scope_ids=["SYS-001"]),
            "TG-M03": _snap_group(blockers=["SYS-003"], scope_ids=["SYS-003"]),
        }
        transitions = apply_l3_rework_sync(
            dispatched, snap, integration_state="COLLECTING", rework_generation=2)
        self.assertEqual([t["group_id"] for t in transitions], ["TG-M01"])
        self.assertEqual(dispatched["TG-M03"]["status"], "DISPATCHED")

    def test_inconsistent_snapshot_and_terminal_states_noop(self):
        dispatched = self._dispatched()
        # scope 与 blockers 交集为空：快照不一致，不动
        snap = {"TG-M01": _snap_group(blockers=["SYS-009"], scope_ids=["SYS-001"])}
        self.assertEqual(apply_l3_rework_sync(
            dispatched, snap, integration_state="REWORK", rework_generation=2), [])
        # 非返工 integration 状态不动
        snap = {"TG-M01": _snap_group(blockers=["SYS-001"], scope_ids=["SYS-001"])}
        for state in ("RELEASED", "AWAITING_TOTAL_ACCEPTANCE", "QA_FINAL_RUNNING"):
            self.assertEqual(apply_l3_rework_sync(
                dispatched, snap, integration_state=state, rework_generation=2), [])
        self.assertEqual(dispatched["TG-M01"]["status"], "MILESTONE_ACTIVE")

    def test_sync_execution_auto_redispatched_bounced_groups(self):
        engine = object.__new__(OrchestratorEngine)
        engine._sync_execution_locked = lambda pid: {  # type: ignore[method-assign]
            "received": 0, "rework_groups": ["TG-M01"]}
        calls = []

        def fake_dispatch(pid, *, group_id=None):
            calls.append((pid, group_id))
            return {"dispatched_groups": [group_id], "dispatch_blockers": {}}

        engine.dispatch_ready_groups = fake_dispatch  # type: ignore[method-assign]
        result = OrchestratorEngine.sync_execution(engine, "proj")
        self.assertEqual(calls, [("proj", "TG-M01")])
        self.assertEqual(
            result["rework_redispatched"]["TG-M01"]["dispatched_groups"], ["TG-M01"])

    def test_sync_execution_redispatch_failure_recorded_not_raised(self):
        engine = object.__new__(OrchestratorEngine)
        engine._sync_execution_locked = lambda pid: {  # type: ignore[method-assign]
            "received": 0, "rework_groups": ["TG-M01"]}

        def failing_dispatch(pid, *, group_id=None):
            raise OrchestratorError("ERR_PROJECT_NOT_RUNNING", "项目未运行")

        engine.dispatch_ready_groups = failing_dispatch  # type: ignore[method-assign]
        result = OrchestratorEngine.sync_execution(engine, "proj")
        self.assertEqual(
            result["rework_redispatched"]["TG-M01"]["error"],
            "ERR_PROJECT_NOT_RUNNING")


class TestFrozenScenarioMigrationCriteria(unittest.TestCase):
    """P1-4: 通用结构判据，游戏专属规则只经项目配置注入。"""

    KW = dict(contract_inputs={"IN_PRESS"}, contract_events={"EVT_X"},
              contract_states={"ST_Y"})

    def _sc(self, actions, expect):
        return [{"steps": [{"actions": actions}], "expect": expect}]

    def test_valid_scenario_not_invalid(self):
        sc = self._sc([{"input": "IN_PRESS"}],
                      {"events_include": ["EVT_X"], "final_state": {"ST_Y": 1}})
        self.assertFalse(frozen_scenario_invalid(sc, **self.KW))

    def test_contract_external_references_invalid(self):
        for sc in (
            self._sc([{"input": "IN_GHOST"}], {}),
            self._sc([{"inject_event": "EVT_GHOST"}], {}),
            self._sc([{"input": "IN_PRESS"}], {"events_include": ["EVT_GHOST"]}),
            self._sc([{"input": "IN_PRESS"}], {"final_state": {"ST_GHOST": 1}}),
        ):
            self.assertTrue(frozen_scenario_invalid(sc, **self.KW), sc)

    def test_expected_event_without_driving_action_invalid(self):
        sc = self._sc([], {"events_include": ["EVT_X"]})
        self.assertTrue(frozen_scenario_invalid(sc, **self.KW))

    def test_event_mode_rule_only_via_project_config(self):
        sc = self._sc([{"input": "IN_PRESS"}], {"events_include": ["EVT_X"]})
        # 默认无游戏专属规则：不判无效
        self.assertFalse(frozen_scenario_invalid(sc, **self.KW))
        # 项目配置声明该事件须由特定 mode 触发后才判无效
        self.assertTrue(frozen_scenario_invalid(
            sc, event_mode_requirements={"EVT_X": ["required-mode"]}, **self.KW))
        sc_ok = self._sc([{"input": "IN_PRESS", "mode": "required-mode"}],
                         {"events_include": ["EVT_X"]})
        self.assertFalse(frozen_scenario_invalid(
            sc_ok, event_mode_requirements={"EVT_X": ["required-mode"]}, **self.KW))


class TestEngineMissingNoHtmlDefault(unittest.TestCase):
    """P1-3: 引擎缺失不默认 HTML。"""

    def test_resolve_engine_plugin_id_no_registry_fallback(self):
        self.assertIsNone(resolve_engine_plugin_id(None))
        self.assertIsNone(resolve_engine_plugin_id(""))
        self.assertEqual(resolve_engine_plugin_id(" Godot4-2D "), "godot4-2d")

    def test_runtime_integ_write_scope_missing_raises(self):
        task = SimpleNamespace(task_id="INTEG-RUNTIME", writable_paths=[])
        with self.assertRaises(OrchestratorError) as ctx:
            _runtime_integ_write_scope(task)
        self.assertEqual(ctx.exception.code, "ERR_ENGINE_PLUGIN_MISSING")
        task.writable_paths = ["game/scripts/"]
        self.assertEqual(_runtime_integ_write_scope(task), ["game/scripts/"])


class TestApiKeyEnvOnly(unittest.TestCase):
    """P2-7: 配置文件明文 api_key 不读取，密钥只经环境变量。"""

    def test_qa_config_plaintext_key_ignored_env_recognised(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = {"qa_verifier": {
                "mode": "api", "provider": "magpie", "model": "m",
                "api_key_env": "SE_ORCHESTRATOR_API_KEY",
                "api_key": "plaintext-must-be-ignored",
            }}
            with patch.dict(os.environ, {"SE_ORCHESTRATOR_API_KEY": "env-value"}):
                registry = QaModelRegistry(config, state_root=Path(tmp))
                spec = registry.get_qa_spec()
                self.assertEqual(spec["api_key"], "")
                snapshot = registry.get_settings_snapshot()
                self.assertTrue(snapshot["qa_verifier"]["has_api_key"])
                self.assertNotIn("api_key", snapshot["qa_verifier"])


if __name__ == "__main__":
    unittest.main()
