from __future__ import annotations

import json
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from unittest.mock import patch

from deliberation import engine as engine_mod
from deliberation.engine import DeliberationEngine
from deliberation.runtime_config import load_runtime_config
from deliberation.schemas import DeliberationError, DeliberationStage, Step0FormInput
from orchestrator.verifier.qa_client import QaModelRegistry

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_engine(tmp_dir: Path) -> DeliberationEngine:
    cfg = load_runtime_config(REPO_ROOT / "deliberation_runtime.yaml", REPO_ROOT)
    cfg["state_root"] = str(tmp_dir / ".deliberation")
    cfg["memory_root"] = str(tmp_dir / ".deliberation" / "memory")
    cfg["handoff_root"] = str(tmp_dir / "handoff")
    return DeliberationEngine(cfg, base_dir=REPO_ROOT, force_mock=True)


def _prepare_step2_ready(eng: DeliberationEngine, project_id: str) -> Any:
    """创建单支柱项目并推进到 Step 2 合稿前（骨架已起草、堆 A/B 已收敛）。"""
    sess = eng.create_project(
        Step0FormInput(
            project_id=project_id,
            seed_idea="雨夜旧书店记忆解谜，靠拼接旧票据还原被篡改的往事",
            lead_pillars=["narrative"],
            ideation_mode="diverge",
        )
    )
    ps = sess.pillar_states[0]
    green = next(c for c in ps.cards if c.feasibility == "GREEN" and not c.destroyed_by_guard)
    sess, fusion = eng.step1_check_fusion(project_id, main_card_id=green.card_id, sub_card_ids=[])
    assert fusion.overall == "COMPATIBLE"
    sess = eng.step1_confirm_pillar(project_id)
    for p in list(sess.step2.pile_a_proposals):
        action = "ACCEPT" if p.severity == "HARD_CONSTRAINT" else "REJECT_TO_BACKLOG"
        sess = eng.step2_decide_pile_a(project_id, proposal_id=p.proposal_id, action=action)
    for c in list(sess.step2.pile_b_conflicts):
        sess = eng.step2_resolve_pile_b(
            project_id, conflict_id=c.conflict_id, preferred_exit="COMPROMISE_THIRD_WAY"
        )
    return sess


def _prepare_step2_frozen(eng: DeliberationEngine, project_id: str) -> Any:
    _prepare_step2_ready(eng, project_id)
    sess = eng.step2_merge_and_verify(project_id)
    assert sess.stage == DeliberationStage.STEP2_FROZEN
    return sess


def _prepare_step3_filled(eng: DeliberationEngine, project_id: str) -> Any:
    _prepare_step2_frozen(eng, project_id)
    sess = eng.step3_run_tree_fill(project_id)
    assert sess.stage == DeliberationStage.STEP3_FILLED
    return sess


def _slow_wrapper(started: threading.Event, release: threading.Event, orig: Any) -> Any:
    def _slow(*args: Any, **kwargs: Any) -> Any:
        started.set()
        if not release.wait(10):
            raise AssertionError("test did not release slow task")
        return orig(*args, **kwargs)

    return _slow


class TestL1Robustness(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="l1_robustness_test_"))

    def tearDown(self) -> None:
        shutil.rmtree(self._tmp, ignore_errors=True)

    # ------------------------------------------------------------------
    # SUP-10：patch 未校验即落盘
    # ------------------------------------------------------------------
    def test_sup10_patch_rejects_invalid_values_without_writing(self) -> None:
        eng = _make_engine(self._tmp)
        pid = "sup10-patch"
        sess = _prepare_step3_filled(eng, pid)
        sys_key = next(iter(sess.step3.system_fills))
        sf = sess.step3.system_fills[sys_key]
        tree_path = sf.tree_path
        before_ac = list(sf.system_deliverable.acceptance_criteria)
        before_rounds = sess.step4_patch_rounds
        events_before = len(eng.store.read_events(pid))

        # 1) List[str] 字段被写成字符串：必须结构化报错且不落盘
        with self.assertRaises(DeliberationError) as ctx:
            eng.step4_patch_node(
                pid,
                tree_path=tree_path,
                field_updates={"acceptance_criteria": "oops-not-a-list"},
            )
        self.assertEqual(ctx.exception.code, "ERR_STEP4_INVALID_PATCH")
        self.assertIn("acceptance_criteria", ctx.exception.details.get("field", ""))
        self.assertTrue(ctx.exception.details.get("errors"))

        # 2) 枚举值非法
        with self.assertRaises(DeliberationError) as ctx2:
            eng.step4_patch_node(pid, tree_path=tree_path, field_updates={"priority": "P9"})
        self.assertEqual(ctx2.exception.code, "ERR_STEP4_INVALID_PATCH")

        # 3) 未知字段
        with self.assertRaises(DeliberationError) as ctx3:
            eng.step4_patch_node(pid, tree_path=tree_path, field_updates={"not_a_field": 1})
        self.assertEqual(ctx3.exception.code, "ERR_STEP4_INVALID_PATCH")

        # 4) 嵌套 system_deliverable 非法值（字符串写入列表字段）
        with self.assertRaises(DeliberationError) as ctx4:
            eng.step4_patch_node(
                pid,
                tree_path=tree_path,
                field_updates={"system_deliverable": {**sf.system_deliverable.model_dump(mode="json"), "acceptance_criteria": "bad"}},
            )
        self.assertEqual(ctx4.exception.code, "ERR_STEP4_INVALID_PATCH")

        # 失败补丁没有写入磁盘：重载可正常加载，字段与轮次不变，也没有 PATCH 事件
        reloaded = eng.get_session(pid)
        self.assertIsInstance(reloaded.step3.system_fills[sys_key].system_deliverable.acceptance_criteria, list)
        self.assertEqual(reloaded.step3.system_fills[sys_key].system_deliverable.acceptance_criteria, before_ac)
        self.assertEqual(reloaded.step4_patch_rounds, before_rounds)
        self.assertNotIn(
            "STEP4_NODE_PATCHED",
            [ev["event_type"] for ev in eng.store.read_events(pid)[events_before:]],
        )

        # 5) 合法补丁仍然生效并可重载
        patched, report = eng.step4_patch_node(
            pid,
            tree_path=tree_path,
            field_updates={
                "core_rules": "合法补丁规则：每次决策均产生可观测代价。",
                "acceptance_criteria": ["验收一", "验收二"],
            },
        )
        self.assertIsNotNone(report)
        self.assertEqual(patched.step4_patch_rounds, before_rounds + 1)
        saved = eng.get_session(pid)
        sf2 = saved.step3.system_fills[sys_key]
        self.assertEqual(sf2.core_rules, "合法补丁规则：每次决策均产生可观测代价。")
        self.assertEqual(sf2.system_deliverable.acceptance_criteria, ["验收一", "验收二"])
        self.assertIn("STEP4_NODE_PATCHED", [ev["event_type"] for ev in eng.store.read_events(pid)])

    def test_sup10_save_session_validates_before_disk_write(self) -> None:
        eng = _make_engine(self._tmp)
        pid = "sup10-save-guard"
        _prepare_step3_filled(eng, pid)
        sess = eng.get_session(pid)
        sys_key = next(iter(sess.step3.system_fills))
        # 模拟旧代码 setattr 写坏字段后试图保存
        sess.step3.system_fills[sys_key].system_deliverable.acceptance_criteria = "corrupted-string"  # type: ignore[assignment]
        with self.assertRaises(DeliberationError) as ctx:
            eng._save_session(sess)
        self.assertEqual(ctx.exception.code, "ERR_SESSION_SCHEMA_INVALID")
        # 磁盘仍是旧的有效会话，可正常重载
        reloaded = eng.get_session(pid)
        self.assertIsInstance(reloaded.step3.system_fills[sys_key].system_deliverable.acceptance_criteria, list)

    # ------------------------------------------------------------------
    # SUP-12：长任务持全局锁
    # ------------------------------------------------------------------
    def test_sup12_step3_does_not_block_settings_during_llm(self) -> None:
        eng = _make_engine(self._tmp)
        pid = "sup12-step3"
        _prepare_step2_frozen(eng, pid)
        started = threading.Event()
        release = threading.Event()
        orig = engine_mod.run_step3_tree_fill
        outcome: Dict[str, Any] = {}

        def _worker() -> None:
            try:
                outcome["session"] = eng.step3_run_tree_fill(pid)
            except BaseException as exc:  # noqa: BLE001
                outcome["error"] = exc

        with patch("deliberation.engine.run_step3_tree_fill", new=_slow_wrapper(started, release, orig)):
            th = threading.Thread(target=_worker, daemon=True)
            th.start()
            self.assertTrue(started.wait(5), "step3 LLM 调用未启动")
            t0 = time.monotonic()
            snap = eng.update_agent_settings({"force_mock": True})
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 1.5, f"step3 长任务期间设置接口被阻塞 {elapsed:.2f}s")
            self.assertTrue(snap["force_mock"])
            release.set()
            th.join(10)
            self.assertFalse(th.is_alive())
        self.assertNotIn("error", outcome, f"step3 失败: {outcome.get('error')}")
        self.assertEqual(outcome["session"].stage, DeliberationStage.STEP3_FILLED)
        self.assertEqual(eng.get_session(pid).stage, DeliberationStage.STEP3_FILLED)

    def test_sup12_step3_concurrent_modification_returns_conflict(self) -> None:
        eng = _make_engine(self._tmp)
        pid = "sup12-step3-conflict"
        _prepare_step2_frozen(eng, pid)
        started = threading.Event()
        release = threading.Event()
        orig = engine_mod.run_step3_tree_fill
        outcome: Dict[str, Any] = {}

        def _worker() -> None:
            try:
                outcome["session"] = eng.step3_run_tree_fill(pid)
            except BaseException as exc:  # noqa: BLE001
                outcome["error"] = exc

        with patch("deliberation.engine.run_step3_tree_fill", new=_slow_wrapper(started, release, orig)):
            th = threading.Thread(target=_worker, daemon=True)
            th.start()
            self.assertTrue(started.wait(5), "step3 LLM 调用未启动")
            # 模拟长任务期间另一个写操作已提交
            concurrent = eng.get_session(pid)
            concurrent.project_name = "concurrent-writer"
            eng.store.save_session(concurrent)
            release.set()
            th.join(10)
            self.assertFalse(th.is_alive())
        err = outcome.get("error")
        self.assertIsInstance(err, DeliberationError)
        assert isinstance(err, DeliberationError)
        self.assertEqual(err.code, "ERR_CONCURRENT_MODIFICATION")
        # 冲突时绝不覆盖并发写入
        disk = eng.get_session(pid)
        self.assertEqual(disk.project_name, "concurrent-writer")
        self.assertEqual(disk.stage, DeliberationStage.STEP2_FROZEN)

    def test_sup12_step4_audit_does_not_block_settings(self) -> None:
        eng = _make_engine(self._tmp)
        pid = "sup12-step4"
        _prepare_step3_filled(eng, pid)
        started = threading.Event()
        release = threading.Event()
        orig = engine_mod.run_step4_audit
        outcome: Dict[str, Any] = {}

        def _worker() -> None:
            try:
                outcome["result"] = eng.step4_run_audit(pid)
            except BaseException as exc:  # noqa: BLE001
                outcome["error"] = exc

        with patch("deliberation.engine.run_step4_audit", new=_slow_wrapper(started, release, orig)):
            th = threading.Thread(target=_worker, daemon=True)
            th.start()
            self.assertTrue(started.wait(5), "step4 审计调用未启动")
            t0 = time.monotonic()
            eng.update_agent_settings({"force_mock": True})
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 1.5, f"step4 审计期间设置接口被阻塞 {elapsed:.2f}s")
            release.set()
            th.join(10)
            self.assertFalse(th.is_alive())
        self.assertNotIn("error", outcome, f"step4 失败: {outcome.get('error')}")
        sess, report = outcome["result"]
        self.assertIsNotNone(report)
        self.assertEqual(len(eng.get_session(pid).step4_reports), 1)

    def test_sup12_merge_and_patch_release_lock_during_llm(self) -> None:
        eng = _make_engine(self._tmp)
        pid = "sup12-merge"
        _prepare_step2_ready(eng, pid)
        started = threading.Event()
        release = threading.Event()
        orig = engine_mod.merge_and_verify_skeleton
        outcome: Dict[str, Any] = {}

        def _worker() -> None:
            try:
                outcome["session"] = eng.step2_merge_and_verify(pid)
            except BaseException as exc:  # noqa: BLE001
                outcome["error"] = exc

        with patch("deliberation.engine.merge_and_verify_skeleton", new=_slow_wrapper(started, release, orig)):
            th = threading.Thread(target=_worker, daemon=True)
            th.start()
            self.assertTrue(started.wait(5), "merge LLM 调用未启动")
            t0 = time.monotonic()
            eng.update_agent_settings({"force_mock": True})
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 1.5, f"merge 期间设置接口被阻塞 {elapsed:.2f}s")
            release.set()
            th.join(10)
            self.assertFalse(th.is_alive())
        self.assertNotIn("error", outcome, f"merge 失败: {outcome.get('error')}")
        self.assertEqual(outcome["session"].stage, DeliberationStage.STEP2_FROZEN)

        # patch 节点中的整表复述 LLM 同样不应持锁
        sess = eng.step3_run_tree_fill(pid)
        sys_key = next(iter(sess.step3.system_fills))
        tree_path = sess.step3.system_fills[sys_key].tree_path
        started2 = threading.Event()
        release2 = threading.Event()
        orig_echo = engine_mod.generate_whole_table_echoes
        outcome2: Dict[str, Any] = {}

        def _worker2() -> None:
            try:
                outcome2["result"] = eng.step4_patch_node(
                    pid, tree_path=tree_path, field_updates={"core_rules": "并发期间补丁规则"}
                )
            except BaseException as exc:  # noqa: BLE001
                outcome2["error"] = exc

        with patch("deliberation.engine.generate_whole_table_echoes", new=_slow_wrapper(started2, release2, orig_echo)):
            th2 = threading.Thread(target=_worker2, daemon=True)
            th2.start()
            self.assertTrue(started2.wait(5), "patch 复述调用未启动")
            t0 = time.monotonic()
            eng.update_agent_settings({"force_mock": True})
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 1.5, f"patch 复述期间设置接口被阻塞 {elapsed:.2f}s")
            release2.set()
            th2.join(10)
            self.assertFalse(th2.is_alive())
        self.assertNotIn("error", outcome2, f"patch 失败: {outcome2.get('error')}")
        saved = eng.get_session(pid)
        self.assertEqual(saved.step3.system_fills[sys_key].core_rules, "并发期间补丁规则")


class TestSup13ForceMockPersistence(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="sup13_qa_mock_"))

    def tearDown(self) -> None:
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_sup13_force_mock_persists_across_restart(self) -> None:
        state_root = self._tmp / "qa_state"
        cfg: Dict[str, Any] = {}
        reg = QaModelRegistry(cfg, state_root=state_root)
        self.assertFalse(reg.force_mock)
        self.assertEqual(reg.get_qa_spec()["mode"], "api")

        snap = reg.apply_settings({"force_mock": True})
        self.assertTrue(snap["force_mock"])
        self.assertEqual(snap["qa_verifier"]["mode"], "mock")
        disk = json.loads((state_root / "_qa_settings.json").read_text(encoding="utf-8"))
        self.assertIs(disk["force_mock"], True)

        # 重启恢复 true
        reloaded = QaModelRegistry(cfg, state_root=state_root)
        self.assertTrue(reloaded.force_mock)
        self.assertEqual(reloaded.get_qa_spec()["mode"], "mock")

        # 修改其他 QA 设置时不得丢失 force_mock
        reloaded.apply_settings({"qa_verifier": {"model": "qa-persisted"}})
        reloaded2 = QaModelRegistry(cfg, state_root=state_root)
        self.assertTrue(reloaded2.force_mock)
        self.assertEqual(reloaded2.get_qa_spec()["model"], "qa-persisted")

        # 切回 false 后重启恢复 false
        reloaded2.apply_settings({"force_mock": False})
        reloaded3 = QaModelRegistry(cfg, state_root=state_root)
        self.assertFalse(reloaded3.force_mock)
        self.assertEqual(reloaded3.get_qa_spec()["mode"], "api")

    def test_sup13_cli_mock_and_test_mode_override_persisted_false(self) -> None:
        state_root = self._tmp / "qa_state_cli"
        state_root.mkdir(parents=True, exist_ok=True)
        (state_root / "_qa_settings.json").write_text(
            json.dumps({"model": "disk-model", "force_mock": False}), encoding="utf-8"
        )
        reg = QaModelRegistry({}, state_root=state_root, force_mock=True)
        self.assertTrue(reg.force_mock)
        self.assertEqual(reg.get_qa_spec()["mode"], "mock")
        self.assertEqual(reg.get_qa_spec()["model"], "disk-model")
        # CLI --mock 下 UI/配置接口也不能把 mock 改成 live
        snap = reg.apply_settings({"force_mock": False})
        self.assertTrue(snap["force_mock"])
        self.assertEqual(snap["qa_verifier"]["mode"], "mock")
        reloaded = QaModelRegistry({}, state_root=state_root, force_mock=True)
        self.assertTrue(reloaded.force_mock)

        # test_mode.all_workers_mock 同样为硬约束
        state_root2 = self._tmp / "qa_state_testmode"
        state_root2.mkdir(parents=True, exist_ok=True)
        (state_root2 / "_qa_settings.json").write_text(
            json.dumps({"force_mock": False}), encoding="utf-8"
        )
        reg2 = QaModelRegistry({"test_mode": {"all_workers_mock": True}}, state_root=state_root2)
        self.assertTrue(reg2.force_mock)
        reg2.apply_settings({"force_mock": False})
        self.assertTrue(reg2.force_mock)

    def test_sup13_defaults_unchanged_and_settings_merge(self) -> None:
        state_root = self._tmp / "qa_state_merge"
        state_root.mkdir(parents=True, exist_ok=True)
        cfg = {
            "qa_verifier": {
                "mode": "api",
                "provider": "openai",
                "model": "cfg-model",
                "timeout_sec": 42,
                "max_attempts": 2,
                "vision": True,
            }
        }
        # 无持久化文件：默认值与配置一致
        fresh = QaModelRegistry(cfg, state_root=state_root)
        spec0 = fresh.get_qa_spec()
        self.assertEqual(spec0["model"], "cfg-model")
        self.assertEqual(spec0["timeout_sec"], 42)
        self.assertFalse(fresh.force_mock)

        # 持久化文件只覆盖自身字段，缺失字段仍取配置默认值
        (state_root / "_qa_settings.json").write_text(
            json.dumps({"model": "disk-model", "force_mock": True, "unknown_key": "ignored"}),
            encoding="utf-8",
        )
        reg = QaModelRegistry(cfg, state_root=state_root)
        spec = reg.get_qa_spec()
        self.assertTrue(reg.force_mock)
        self.assertEqual(spec["mode"], "mock")
        self.assertEqual(spec["model"], "disk-model")
        self.assertEqual(spec["timeout_sec"], 42)
        self.assertEqual(spec["max_attempts"], 2)
        self.assertTrue(spec["vision"])
        self.assertNotIn("unknown_key", spec)


if __name__ == "__main__":
    unittest.main()
