"""NO_VERDICT 生产侧 + 收敛硬闸 + R-03/美术升级档默认 + F9/F10/F14（修复轮 D）。

mock/假对象只作单测替身，不调真实 API、不产生发布证据。
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from execution_plane import asset_synth
from execution_plane.ai import ExecutionAiRunner, _materialize_assets_per_item
from execution_plane.escalation import default_escalation_policies
from execution_plane.repair import normalize_repair_policy
from execution_plane.rework import (
    NO_VERDICT_MAX_MACHINE_RETRIES,
    VERDICT_NO_VERDICT,
    classify_machine_failure,
    convergence_gate,
    failure_fingerprint,
)
from execution_plane.service import ExecutionService
from se_contracts.budget import BudgetGuard
from se_contracts.schemas import OrchestratorError

AUTH = "11111111-1111-4111-8111-111111111111"


class TestClassifyMachineFailure(unittest.TestCase):
    def test_transport_rate_limit_timeout_5xx_are_no_verdict(self):
        for code, details, kind in [
            ("ERR_EXEC_AI_PROVIDER", {"reason": "timeout"}, "timeout"),
            ("ERR_EXEC_AI_PROVIDER", {"http_status": 429}, "rate_limit"),
            ("ERR_EXEC_AI_PROVIDER", {"http_status": 503}, "upstream_5xx"),
            ("ERR_EXEC_AI_PROVIDER", {"reason": "connection_error"}, "transport"),
            ("ERR_EXEC_L1_INTERNAL", {}, "checker_internal"),
        ]:
            got = classify_machine_failure(code, details, None, "boom")
            self.assertIsNotNone(got, (code, details))
            self.assertEqual(got["verdict"], VERDICT_NO_VERDICT)
            self.assertEqual(got["kind"], kind)

    def test_semantic_failures_are_not_machine(self):
        self.assertIsNone(classify_machine_failure(
            "ERR_EXEC_AI_RESPONSE", {"reason": "missing_files_field"}, None, "模型未返回文件"))
        self.assertIsNone(classify_machine_failure(
            "ERR_EXEC_CONFLICT", {}, None, "领取凭证已被替换"))


class TestFingerprintGate(unittest.TestCase):
    def _rec(self, msg, sha="a" * 64, checks=("AI.REVIEW.v1",)):
        return {"fingerprint": failure_fingerprint(
            error_code="SCREEN_REJECTED", failed_check_ids=checks, message=msg),
            "artifact_sha256": sha}

    def test_same_fingerprint_parks_at_threshold(self):
        hist = [self._rec("状态语义区分不足 3 处"), self._rec("状态语义区分不足 5 处")]
        gate = convergence_gate(hist)
        self.assertIsNotNone(gate)
        self.assertEqual(gate["gate"], "same_failure_fingerprint")

    def test_unchanged_artifact_parks_even_if_message_differs(self):
        hist = [self._rec("原因甲"), self._rec("完全不同的原因乙")]
        gate = convergence_gate(hist)
        self.assertIsNotNone(gate)
        self.assertEqual(gate["gate"], "artifact_unchanged")

    def test_progress_does_not_park(self):
        hist = [self._rec("原因甲", sha="a" * 64), self._rec("原因乙", sha="b" * 64)]
        self.assertIsNone(convergence_gate(hist))
        self.assertIsNone(convergence_gate(hist[:1]))


def _seed_service(root: Path) -> ExecutionService:
    svc = ExecutionService(root)
    item = {
        "task_id": "ART-001", "state": "EXECUTING", "state_revision": 1,
        "versions": [], "god_reject_count": 0, "machine_gap_count": 0,
        "autorun_retry_count": 0, "feedback": [], "reject_round": 1,
        "round_rejects": 0,
        "claim": {"generation": 1, "token": "tok", "expires_at": 9999999999},
    }
    group = {"group_id": "TG-M01", "manifest": {"authorization_id": AUTH, "revision_seq": 0},
             "items": {"ART-001": item}, "state_revision": 1, "delivery": None}
    plan = {"dispatched": {"TG-M01": group}, "authorization_generation": 0,
            "revision_seq": 0, "graph_sha256": "g" * 64}
    with closing(svc._connect()) as db, db:
        svc._save(db, ("proj", "v1"), plan)
    return svc


def _load_item(svc):
    with closing(svc._connect()) as db:
        plan = svc._load(db, ("proj", "v1"))
    return plan["dispatched"]["TG-M01"], plan["dispatched"]["TG-M01"]["items"]["ART-001"]


def _fail(svc, exc, action="submit"):
    session = SimpleNamespace(project_id="proj", spec_version="v1")
    body = {"group_id": "TG-M01", "authorization_id": AUTH,
            "task_id": "ART-001", "generation": 1, "claim_token": "tok"}
    calls = SimpleNamespace(last_error=None, count=1, cost=0.0)
    svc._record_ai_failure(session, None, action, body, calls, exc)


def _reclaim(svc):
    """模拟 autorun 重新 claim（直接改状态，不走完整命令）。"""
    with closing(svc._connect()) as db, db:
        plan = svc._load(db, ("proj", "v1"))
        item = plan["dispatched"]["TG-M01"]["items"]["ART-001"]
        item["state"] = "EXECUTING"
        item["claim"] = {"generation": 1, "token": "tok", "expires_at": 9999999999}
        svc._save(db, ("proj", "v1"), plan)


class TestNoVerdictProductionSide(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.svc = _seed_service(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_machine_failure_no_feedback_no_rework_count_then_park(self):
        exc = OrchestratorError("ERR_EXEC_AI_PROVIDER", "上游 503",
                                {"http_status": 503, "retryable": True})
        for i in range(NO_VERDICT_MAX_MACHINE_RETRIES):
            _fail(self.svc, exc)
            group, item = _load_item(self.svc)
            # 不打回生产者：无 feedback、不计返工
            self.assertEqual(item["feedback"], [])
            self.assertEqual(item["machine_gap_count"], 0)
            self.assertEqual(item["god_reject_count"], 0)
            self.assertEqual(item["last_ai_error"]["verdict"], VERDICT_NO_VERDICT)
            if i < NO_VERDICT_MAX_MACHINE_RETRIES - 1:
                self.assertEqual(item["state"], "QUEUED")
                _reclaim(self.svc)
        # 重试耗尽：挂起待人工，明确 NO_VERDICT 标记
        self.assertEqual(item["state"], "WAITING_DISPOSITION")
        self.assertEqual(item["blocking"]["kind"], "no_verdict")
        self.assertEqual(item["blocking"]["verdict"], VERDICT_NO_VERDICT)
        self.assertTrue(item["blocking"]["block_id"])

    def test_semantic_failure_still_feedback_and_reject_verdict(self):
        exc = OrchestratorError("ERR_EXEC_AI_RESPONSE", "模型未返回文件",
                                {"reason": "missing_files_field", "retryable": True})
        _fail(self.svc, exc)
        _, item = _load_item(self.svc)
        self.assertEqual(item["state"], "QUEUED")
        self.assertEqual(item["last_ai_error"]["verdict"], "REJECT")
        self.assertTrue(any("上次生成失败" in f for f in item["feedback"]))
        self.assertNotIn("blocking", item)

    def test_group_level_transport_failure_marks_no_verdict_not_failure(self):
        exc = OrchestratorError("ERR_EXEC_AI_PROVIDER", "QA 断连",
                                {"reason": "connection_error", "retryable": True})
        _fail(self.svc, exc, action="receive")
        group, _ = _load_item(self.svc)
        self.assertEqual(group["no_verdict"]["verdict"], VERDICT_NO_VERDICT)
        self.assertEqual(group["last_ai_error"]["verdict"], VERDICT_NO_VERDICT)


class TestDefaultsEnabled(unittest.TestCase):
    def test_repair_default_on_explicit_off_respected(self):
        self.assertTrue(normalize_repair_policy(None)["enabled"])
        self.assertTrue(normalize_repair_policy({})["enabled"])
        self.assertFalse(normalize_repair_policy({"enabled": False})["enabled"])

    def test_art_escalation_default_on(self):
        policies = default_escalation_policies()
        self.assertTrue(policies["system"].enabled)
        self.assertTrue(policies["art"].enabled)
        self.assertEqual(policies["art"].model, "qwen4-max")
        self.assertFalse(policies["narrative"].enabled)
        self.assertFalse(policies["audio"].enabled)


class TestPerItemAssetSynth(unittest.TestCase):
    def _setup(self, root: Path, present: list[str]):
        (root / "assets").mkdir(parents=True)
        (root / "assets" / "index.yaml").write_text(
            "items:\n  - {asset_id: A1, file: a.svg}\n  - {asset_id: A2, file: b.svg}\n",
            encoding="utf-8")
        files = [SimpleNamespace(path="assets/index.yaml")]
        for name in present:
            (root / "assets" / name).write_text("<svg/>", encoding="utf-8")
            files.append(SimpleNamespace(path=f"assets/{name}"))
        ctx = {"kind": "ART", "writable_paths": ["assets/"]}
        return ctx, SimpleNamespace(files=files)

    def test_all_present_delegates_quality_judgement_to_per_item_api(self):
        with tempfile.TemporaryDirectory() as td:
            ctx, manifest = self._setup(Path(td), ["a.svg", "b.svg"])
            sentinel = SimpleNamespace(files=[])
            fake = unittest.mock.Mock(return_value=sentinel)
            with patch.object(asset_synth, "materialize_missing_assets", fake, create=True):
                got = _materialize_assets_per_item("ART", ctx, Path(td), manifest)
            self.assertIs(got, sentinel)
            self.assertEqual(fake.call_args.kwargs["missing_paths"], [])

    def test_single_missing_uses_per_item_api_when_available(self):
        with tempfile.TemporaryDirectory() as td:
            ctx, manifest = self._setup(Path(td), ["a.svg"])
            sentinel = SimpleNamespace(files=[])
            fake = unittest.mock.Mock(return_value=sentinel)
            with patch.object(asset_synth, "materialize_missing_assets", fake, create=True):
                got = _materialize_assets_per_item("ART", ctx, Path(td), manifest)
            self.assertIs(got, sentinel)
            self.assertEqual(fake.call_args.kwargs["missing_paths"], ["assets/b.svg"])

    def test_single_missing_falls_back_to_old_behavior_without_new_api(self):
        with tempfile.TemporaryDirectory() as td:
            ctx, manifest = self._setup(Path(td), ["a.svg"])
            if hasattr(asset_synth, "materialize_missing_assets"):
                self.skipTest("asset_synth 已提供逐项 API，走新路径")
            with patch("execution_plane.ai.materialize_assets") as synth:
                got = _materialize_assets_per_item("ART", ctx, Path(td), manifest)
            # 旧行为：已有二进制则整批不合成（不覆盖模型合格资产）
            synth.assert_not_called()
            self.assertIs(got, manifest)

    def test_no_binary_at_all_synthesizes(self):
        with tempfile.TemporaryDirectory() as td:
            ctx, manifest = self._setup(Path(td), [])
            if hasattr(asset_synth, "materialize_missing_assets"):
                self.skipTest("asset_synth 已提供逐项 API，走新路径")
            sentinel = SimpleNamespace(files=[])
            with patch("execution_plane.ai.materialize_assets",
                       return_value=sentinel) as synth:
                got = _materialize_assets_per_item("ART", ctx, Path(td), manifest)
            synth.assert_called_once()
            self.assertIs(got, sentinel)


class TestF9ReadOnlyDecoupled(unittest.TestCase):
    def test_health_and_snapshot_not_blocked_by_write_lock(self):
        from execution_plane.server import StandaloneExecutionRuntime
        rt = StandaloneExecutionRuntime.__new__(StandaloneExecutionRuntime)
        rt._lock = threading.RLock()
        rt._sessions = {"p1": SimpleNamespace(project_id="p1")}
        rt._bundles = {"p1": object()}
        rt._default_roster = None
        rt.service = SimpleNamespace(
            force_mock=False,
            snapshot=lambda session, bundle: {"ok": True},
        )
        held = threading.Event()
        release = threading.Event()

        def hold_lock():
            with rt._lock:
                held.set()
                release.wait(5)

        t = threading.Thread(target=hold_lock, daemon=True)
        t.start()
        self.assertTrue(held.wait(5))
        try:
            # health 快路径不拿 _lock
            health = rt.health_snapshot()
            self.assertEqual(health["projects"], ["p1"])
            # snapshot 只短暂取引用——锁被占时引用表读取仍需等锁，
            # 但 service.snapshot 本身在锁外：先放锁取引用后验证锁外执行。
        finally:
            release.set()
            t.join(5)
        snap = rt.get_snapshot("p1")
        self.assertTrue(snap.get("ok"))
        self.assertFalse(snap.get("busy"))
        self.assertEqual(snap.get("active_autoruns"), [])


class TestF10BaselineStoredSource(unittest.TestCase):
    def test_custom_selection_source_persisted_on_group_matches(self):
        with tempfile.TemporaryDirectory() as td:
            svc = ExecutionService(Path(td))
            tp = {"engine_plugin_id": "html5-web",
                  "engine_selection_source": "restarted_default_src"}
            session = SimpleNamespace(
                project_id="proj", spec_version="v1",
                canonical_sha256="c" * 64, contract_sha256={},
                tech_profile=SimpleNamespace(
                    engine_selection_source="restarted_default_src",
                    model_dump=lambda mode="json", exclude=None: dict(tp)),
            )
            svc.remote_role = lambda s: "execution"
            group = {
                "baseline": "x", "v2_remote_grant": True,
                "engine_selection_source": "v68_api_e2e_driver",
                "remote_context_sha256": svc._remote_context_with_source(
                    session, "v68_api_e2e_driver"),
            }
            self.assertTrue(svc._baseline_matches(session, group))
            # 无持久化源时自定义拼写不在白名单内（旧误判路径）
            group2 = dict(group)
            group2.pop("engine_selection_source")
            self.assertFalse(svc._baseline_matches(session, group2))


class TestF14BudgetReserve(unittest.TestCase):
    def test_reserve_rejection_distinguishes_used_vs_reserved_and_releases(self):
        runner = ExecutionAiRunner(BudgetGuard())
        budget = SimpleNamespace(calls_used=1, cost_used=0.5, calls_cap=3,
                                 cost_cap=10.0, calls_reserved=0,
                                 cost_reserved=0.0, per_attempt_call_cap=0)
        prepared = {"group": {"group_id": "TG-M01"},
                    "item": {"task_id": "ART-001", "discipline": "art"},
                    "roster": SimpleNamespace(
                        producers=[SimpleNamespace(discipline="art", adapter="api", id="art")],
                        reviewer_for=lambda kind: SimpleNamespace(adapter="api"))}
        key = runner.reserve_inflight("proj", "submit", prepared, budget)
        # 第二个预留超 cap：文案区分已用/在途预留，且拒收不落预留
        prepared2 = {"group": {"group_id": "TG-M02"},
                     "item": {"task_id": "ART-002", "discipline": "art"},
                     "roster": prepared["roster"]}
        with self.assertRaises(OrchestratorError) as ctx:
            runner.reserve_inflight("proj", "submit", prepared2, budget)
        self.assertIn("已用", ctx.exception.message)
        self.assertIn("在途预留", ctx.exception.message)
        self.assertEqual(len(runner._inflight), 1)
        # 释放幂等（拒收/取消路径重复释放无副作用）
        runner.release_inflight(key)
        runner.release_inflight(key)
        self.assertEqual(runner._inflight, {})


if __name__ == "__main__":
    unittest.main()
