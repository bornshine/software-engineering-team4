"""F19 / P0-4 / P0-5: QA-FINAL 三态 verdict 与 TECH early cutoff。

- 前置失败（release_gate_error）=> NO_VERDICT，不记 l2_qa_not_passed，
  报告/事件含 release_gate_error 明细；
- QA 传输失败（断连/超时/429/5xx）=> NO_VERDICT，可续复验，不打回生产者；
- reject_total 后 qa_final_report 快照保留（审计可查，标 stale）；
- TECH 改版接口面未变 => 下游不标脏（early cutoff 最小版）。
"""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from execution_plane.total_merger import (
    early_cutoff_decision,
    is_qa_transport_error,
    qa_final_verdict,
)
from se_contracts.schemas import OrchestratorError
from tests.test_total_merger import (
    BOOT,
    M01_CORE,
    PROJECT,
    SPEC,
    DirectMergerFixture,
    _as_dict,
    _get,
    _rewrite_file,
    _status,
)


class TestTransportClassification(unittest.TestCase):
    def test_transport_signals(self):
        cases = [
            {"error_code": "ERR_L2_QA_MODEL_FAILED", "message": "x",
             "details": {"reason": "timeout"}},
            {"error_code": "ERR_L2_QA_MODEL_FAILED", "message": "x",
             "details": {"reason": "connection_error"}},
            {"error_code": "ERR_L2_QA_MODEL_FAILED", "message": "HTTP 429",
             "details": {"reason": "http_error", "upstream_status": 429}},
            {"error_code": "ERR_L2_QA_MODEL_FAILED", "message": "HTTP 503",
             "details": {"reason": "http_error", "upstream_status": 503}},
            {"error_code": "X", "message": "connection reset by peer",
             "details": {}},
            # Item44 TrackC: 格式纠正耗尽/JSON 无效属于机器类格式失败，走 NO_VERDICT 重试
            {"error_code": "ERR_L2_QA_MODEL_FAILED", "message": "bad json",
             "details": {"reason": "invalid_model_json"}},
            {"error_code": "ERR_L2_QA_MODEL_FAILED", "message": "invalid findings",
             "details": {"reason": "invalid_findings"}},
            TimeoutError("timed out"),
        ]
        for case in cases:
            self.assertTrue(is_qa_transport_error(case), case)

    def test_non_transport_signals(self):
        cases = [
            {"error_code": "ERR_L2_QA_MODEL_FAILED", "message": "HTTP 400",
             "details": {"reason": "http_error", "upstream_status": 400}},
            {"error_code": "ERR_L2_QA_MODEL_FAILED", "message": "HTTP 401",
             "details": {"reason": "http_error", "upstream_status": 401}},
            None,
        ]
        for case in cases:
            self.assertFalse(is_qa_transport_error(case), case)


class TestVerdictThreeState(unittest.TestCase):
    def test_pass_reject_no_verdict(self):
        self.assertEqual(
            qa_final_verdict(passed=True, blocking_reasons=[])["verdict"],
            "PASS")
        self.assertEqual(
            qa_final_verdict(
                passed=False, blocking_reasons=["l2_qa_not_passed"])["verdict"],
            "REJECT")
        gate = {"reason": "real_entry_failed", "detail": "entry boom"}
        info = qa_final_verdict(
            passed=False,
            blocking_reasons=["real_entry_failed", "qa_final_no_verdict"],
            release_gate_error=gate)
        self.assertEqual(info["verdict"], "NO_VERDICT")
        self.assertTrue(info["retryable"])
        self.assertFalse(info["l2_qa_executed"])

    def test_transport_plus_other_blockers_still_no_verdict(self):
        # QA 未产生判定 => NO_VERDICT；其它 blocker 留在报告里供续复验重判，
        # 不把传输失败记成终检失败打回生产者。
        info = qa_final_verdict(
            passed=False,
            blocking_reasons=["l1_checks_failed", "l2_qa_transport_failed",
                              "qa_final_no_verdict"],
            l2_error={"error_code": "ERR_L2_QA_MODEL_FAILED",
                      "message": "timeout", "details": {"reason": "timeout"}})
        self.assertEqual(info["verdict"], "NO_VERDICT")
        self.assertTrue(info["retryable"])
        self.assertFalse(info["l2_qa_executed"])


class TestEarlyCutoffDecision(unittest.TestCase):
    @staticmethod
    def _payload(main_text, replay_sha="a" * 64):
        return {"artifacts": {"TECH-001": {"files": [
            {"path": "game/src/main.ts", "sha256": "b" * 64,
             "text": main_text},
            {"path": "game/tools/scenario_replay.mjs",
             "sha256": replay_sha, "text": "ST_FOO EVT_BAR"},
        ]}}}

    def test_interface_unchanged_cutoff(self):
        decision = early_cutoff_decision(
            self._payload("entry v1 ST_FOO"), self._payload("entry v2 ST_FOO"))
        self.assertTrue(decision["cutoff"], decision)
        self.assertEqual(decision["reason"], "interface_surface_unchanged")

    def test_interface_changed_no_cutoff(self):
        decision = early_cutoff_decision(
            self._payload("entry ST_FOO"),
            self._payload("entry ST_FOO ST_NEW"))
        self.assertFalse(decision["cutoff"], decision)
        self.assertIn("ST_NEW", decision["changed_symbols"])

    def test_unknown_surface_no_cutoff(self):
        blob_only = {"artifacts": {"TECH-001": {"files": [
            {"path": "game/src/main.ts", "sha256": "b" * 64}]}}}
        decision = early_cutoff_decision(blob_only, self._payload("x"))
        self.assertFalse(decision["cutoff"], decision)
        self.assertEqual(decision["reason"], "interface_surface_unknown")


class TestQaFinalNoVerdictIntegration(DirectMergerFixture):
    def _merge_two_and_declare(self):
        self.driver.merger.release_plan_provider = (
            lambda pid, spec: {"groups": {BOOT: {}, M01_CORE: {}}})
        self.assert_merged(self.driver.merge(self.factory.build(BOOT)), BOOT)
        self.assert_merged(
            self.driver.merge(self.factory.build(M01_CORE)), M01_CORE)
        self.driver.merger.declare_complete(
            PROJECT, SPEC, declared_by="human_director")

    def test_transport_failure_no_verdict_then_resume_passes(self):
        self._merge_two_and_declare()
        merger = self.driver.merger
        transport = OrchestratorError(
            "ERR_L2_QA_MODEL_FAILED",
            "L2 QA 模型调用失败（connection_error）",
            {"reason": "connection_error", "upstream_status": 503})
        with patch("execution_plane.total_merger.run_level2_qa",
                   side_effect=transport):
            report = merger.run_qa_final(
                PROJECT, SPEC, triggered_by="human_director")
        data = _as_dict(report)
        self.assertFalse(data["passed"])
        self.assertEqual(data["verdict"], "NO_VERDICT", data)
        self.assertTrue(data["retryable"])
        self.assertFalse(data["l2_qa_executed"])
        self.assertNotIn("l2_qa_not_passed", data["blocking_reasons"])
        self.assertIn("l2_qa_transport_failed", data["blocking_reasons"])
        self.assertEqual(data["l2_report"]["decision"], "SKIPPED")
        # completion 保留：不打回生产者，可直接续复验
        snap = self.driver.snapshot()
        self.assertIsNotNone(snap.get("completion"), snap)
        self.assertEqual((snap.get("qa_final") or {}).get("verdict"),
                         "NO_VERDICT")
        events = merger.recent_events(PROJECT, SPEC, limit=20)
        completed = [e for e in events
                     if "qa_final_completed" in str(e.get("event_type", ""))]
        self.assertTrue(completed, events)
        payload = completed[-1].get("payload") or {}
        self.assertEqual(payload.get("verdict"), "NO_VERDICT", payload)
        # 续复验：传输恢复后同一 completion 直接重跑并通过
        report2 = merger.run_qa_final(PROJECT, SPEC,
                                      triggered_by="human_director")
        data2 = _as_dict(report2)
        self.assertTrue(data2["passed"], data2)
        self.assertEqual(data2["verdict"], "PASS")

    def test_prerequisite_failure_no_verdict_and_gate_detail(self):
        self._merge_two_and_declare()
        merger = self.driver.merger
        # 真实 QA 配置但无发布合同/冻结场景 => release_gate_error 前置失败
        merger.qa_config = {"adapter": "openai-compat",
                            "provider": "real-provider",
                            "model": "real-qa-model"}
        bs_rec = SimpleNamespace(
            result="PASS", run_mode="REAL", evidence={},
            model_dump=lambda mode="json": {
                "result": "PASS", "run_mode": "REAL", "evidence": {}})
        with patch.object(merger._manager, "run_build_and_smoke",
                          return_value=(True, bs_rec, None)), \
                patch("execution_plane.total_merger.run_level2_qa") as qa:
            report = merger.run_qa_final(
                PROJECT, SPEC, triggered_by="human_director")
        qa.assert_not_called()  # 前置失败时 L2 QA 未执行
        data = _as_dict(report)
        self.assertFalse(data["passed"])
        self.assertEqual(data["verdict"], "NO_VERDICT", data)
        self.assertFalse(data["l2_qa_executed"])
        self.assertNotIn("l2_qa_not_passed", data["blocking_reasons"])
        self.assertTrue(data.get("release_gate_error"), data)
        self.assertEqual(data["l2_report"]["decision"], "SKIPPED")
        snap = self.driver.snapshot()
        qa_final = snap.get("qa_final") or {}
        self.assertEqual(qa_final.get("verdict"), "NO_VERDICT", qa_final)
        self.assertTrue(qa_final.get("release_gate_error"), qa_final)
        events = merger.recent_events(PROJECT, SPEC, limit=20)
        completed = [e for e in events
                     if "qa_final_completed" in str(e.get("event_type", ""))]
        payload = completed[-1].get("payload") or {}
        self.assertTrue(payload.get("release_gate_error"), payload)
        self.assertEqual(payload.get("verdict"), "NO_VERDICT")

    def test_reject_total_retains_qa_final_snapshot(self):
        self._merge_two_and_declare()
        merger = self.driver.merger
        report = merger.run_qa_final(PROJECT, SPEC,
                                     triggered_by="human_director")
        self.assertTrue(_get(report, "passed"))
        merger.reject_total(PROJECT, SPEC, rejected_by="human_director",
                            reason="audit snapshot check",
                            audit_id="audit-snapshot")
        row = merger.store.get_integration(PROJECT, SPEC) or {}
        self.assertIsInstance(row.get("qa_final_report"), dict,
                              "reject_total 不得清空 qa_final_report 快照")
        self.assertEqual(row["qa_final_report"].get("verdict"), "PASS")
        snap = self.driver.snapshot()
        qa_final = snap.get("qa_final") or {}
        self.assertTrue(qa_final.get("stale"), qa_final)
        self.assertEqual(snap.get("state"), "REWORK")
        events = merger.recent_events(PROJECT, SPEC, limit=20)
        rejected = [e for e in events
                    if "total_rejected" in str(e.get("event_type", ""))]
        self.assertTrue(rejected, events)
        payload = rejected[-1].get("payload") or {}
        self.assertTrue(payload.get("qa_final_report_retained"), payload)
        self.assertTrue(payload.get("qa_final_report_sha256"), payload)


class TestTechEarlyCutoffIntegration(DirectMergerFixture):
    def test_tech_revision_interface_unchanged_downstream_not_dirtied(self):
        self.assert_merged(self.driver.merge(self.factory.build(BOOT)), BOOT)
        self.assert_merged(
            self.driver.merge(self.factory.build(M01_CORE)), M01_CORE)

        def revise(artifacts):
            entry = next(f for f in artifacts["TECH-001"]["files"]
                         if f["path"].endswith(("src/main.ts", "src/main.js")))
            _rewrite_file(artifacts["TECH-001"], entry["path"],
                          (entry.get("text") or "") + "\n// revision note\n")

        revised = self.factory.build(BOOT, mutate=revise, version=2)
        receipt = self.driver.merge(revised)
        self.assertEqual(_status(receipt), "MERGED", _as_dict(receipt))
        counts = self.driver.counts()
        self.assertEqual(counts.get("dirty", 0), 0,
                         f"接口面未变下游不应标脏: {counts}")
        self.assertEqual(
            self.driver.merger.package_status(PROJECT, SPEC, M01_CORE),
            "MERGED")


if __name__ == "__main__":
    unittest.main()
