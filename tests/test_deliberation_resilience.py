from __future__ import annotations

import shutil
import tempfile
import json
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional
from unittest.mock import patch

from deliberation.adapters.base import AdapterRegistry, AdapterResponse
from deliberation.adapters.mock_adapter import MockRuntimeAdapter
from deliberation.engine import DeliberationEngine
from deliberation.runtime_config import load_runtime_config
from deliberation.schemas import DeliberationError, DeliberationStage, Step0FormInput

REPO_ROOT = Path(__file__).resolve().parents[1]


class _FailingReviewerAdapter:
    mode = "mock"

    def __init__(self, role: str, model: str = "failing-model") -> None:
        self.role = role
        self.provider = "failing"
        self.model = model
        self.calls = 0

    def invoke(
        self,
        task_kind: str,
        system_prompt: str,
        user_payload: Dict[str, Any],
        *,
        timeout_sec: int = 120,
        max_attempts: Optional[int] = None,
    ) -> AdapterResponse:
        self.calls += 1
        return AdapterResponse(
            ok=False,
            error_message="API 调用失败：HTTP 499 simulated timeout (2m0s)",
            provider=self.provider,
            model=self.model,
            calls_used=1,
        )


def _make_engine(tmp_dir: Path) -> DeliberationEngine:
    cfg = load_runtime_config(REPO_ROOT / "deliberation_runtime.yaml", REPO_ROOT)
    cfg["state_root"] = str(tmp_dir / ".deliberation")
    cfg["memory_root"] = str(tmp_dir / ".deliberation" / "memory")
    cfg["handoff_root"] = str(tmp_dir / "handoff")
    return DeliberationEngine(cfg, base_dir=REPO_ROOT, force_mock=True)


def _make_single_pillar_project(eng: DeliberationEngine, project_id: str) -> tuple[Any, Any]:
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
    return sess, green


def _unique_event_seqs(events: list[Dict[str, Any]]) -> bool:
    seqs = [int(ev.get("seq", 0)) for ev in events]
    return len(seqs) == len(set(seqs)) and seqs == sorted(seqs)


class TestDeliberationResilience(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="delib_resilience_test_"))

    def tearDown(self) -> None:
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_reviewer_failure_is_isolated_and_retryable(self) -> None:
        eng = _make_engine(self._tmp)
        pid = "resilience-review"
        _make_single_pillar_project(eng, pid)

        good_narrative = eng.registry._adapters["reviewer:narrative"]
        failing = _FailingReviewerAdapter("narrative")
        eng.registry._adapters["reviewer:narrative"] = failing

        # 单个评审员失败：不再把整条 Step1/Step2 事务回滚，已锁维度 + 骨架 v0 + 其余三方评议全部保留
        sess = eng.step1_confirm_pillar(pid)
        self.assertEqual(sess.stage, DeliberationStage.STEP2_SKELETON_REVIEW)
        self.assertIsNotNone(sess.step2.current_skeleton)
        self.assertEqual(sess.step2.failed_reviewers, ["narrative"])
        self.assertEqual(len(sess.step2.submissions), 3)
        self.assertIn("narrative", sess.step2.review_errors)
        self.assertEqual(sess.step2.pile_a_proposals, [])
        self.assertEqual(sess.step2.pile_b_conflicts, [])

        reloaded = eng.get_session(pid)
        self.assertTrue(reloaded.pillar_states[0].locked)
        self.assertEqual(reloaded.stage, DeliberationStage.STEP2_SKELETON_REVIEW)
        self.assertEqual(reloaded.step2.failed_reviewers, ["narrative"])
        self.assertIsNotNone(reloaded.step2.current_skeleton)

        events = eng.store.read_events(pid)
        self.assertTrue(_unique_event_seqs(events))
        ev_types = [ev["event_type"] for ev in events]
        self.assertIn("STEP2_REVIEWER_FAILED", ev_types)
        self.assertIn("STEP2_REVIEW_INCOMPLETE", ev_types)
        chat = eng.get_discussion_history(pid)
        self.assertTrue(any(m.get("tag") == "评审未完成" for m in chat))

        # 评审未补齐前，合稿被明确拦截并记录错误事件（不会无声卡死或带缺口冻结）
        with self.assertRaises(DeliberationError) as ctx:
            eng.step2_merge_and_verify(pid)
        self.assertEqual(ctx.exception.code, "ERR_STEP2_REVIEW_PENDING")
        reloaded = eng.get_session(pid)
        self.assertEqual(reloaded.step2.revision_count, 0)
        self.assertIn("ERR_STEP2_REVIEW_PENDING", reloaded.step2.last_error)
        ev_types = [ev["event_type"] for ev in eng.store.read_events(pid)]
        self.assertIn("STEP2_MERGE_FAILED", ev_types)
        self.assertTrue(_unique_event_seqs(eng.store.read_events(pid)))

        # 重试仍失败：只更新失败记录与事件，不影响已保存的 3 份评议
        sess = eng.step2_retry_reviewer(pid, reviewer_role="narrative")
        self.assertEqual(sess.step2.failed_reviewers, ["narrative"])
        self.assertEqual(len(sess.step2.submissions), 3)
        self.assertTrue(any(ev["event_type"] == "STEP2_REVIEW_RETRY_FAILED" for ev in eng.store.read_events(pid)))

        # 恢复可用模型后单独重跑 narrative：自动补齐 4/4 并执行冲突分拣，随后可正常合稿冻结
        eng.registry._adapters["reviewer:narrative"] = good_narrative
        sess = eng.step2_retry_reviewer(pid, reviewer_role="narrative")
        self.assertEqual(sess.step2.failed_reviewers, [])
        self.assertEqual(len(sess.step2.submissions), 4)
        self.assertTrue(sess.step2.pile_a_proposals or sess.step2.pile_b_conflicts)
        ev_types = [ev["event_type"] for ev in eng.store.read_events(pid)]
        self.assertIn("STEP2_REVIEWER_RETRIED", ev_types)
        self.assertIn("STEP2_TRIAGE_READY", ev_types)
        self.assertTrue(_unique_event_seqs(eng.store.read_events(pid)))

        for p in list(sess.step2.pile_a_proposals):
            action = "ACCEPT" if p.severity == "HARD_CONSTRAINT" else "REJECT_TO_BACKLOG"
            sess = eng.step2_decide_pile_a(pid, proposal_id=p.proposal_id, action=action)
        for c in list(sess.step2.pile_b_conflicts):
            sess = eng.step2_resolve_pile_b(pid, conflict_id=c.conflict_id, preferred_exit="COMPROMISE_THIRD_WAY")
        sess = eng.step2_merge_and_verify(pid)
        self.assertEqual(sess.stage, DeliberationStage.STEP2_FROZEN)
        self.assertIsNotNone(sess.step2.frozen_skeleton)

    def test_reviewer_fallback_model_used_when_primary_fails(self) -> None:
        eng = _make_engine(self._tmp)
        pid = "resilience-fallback"
        _make_single_pillar_project(eng, pid)

        failing = _FailingReviewerAdapter("narrative")
        eng.registry._adapters["reviewer:narrative"] = failing
        fallback = MockRuntimeAdapter(role="reviewer:narrative", model="mock-fallback")
        eng.registry._fallbacks["reviewer:narrative"] = fallback

        sess = eng.step1_confirm_pillar(pid)
        self.assertEqual(sess.step2.failed_reviewers, [])
        self.assertEqual(len(sess.step2.submissions), 4)
        self.assertTrue(any(s.reviewer_role == "narrative" for s in sess.step2.submissions))
        self.assertEqual(failing.calls, 1)
        chat = eng.get_discussion_history(pid)
        self.assertTrue(any("备用模型" in str(m.get("text", "")) for m in chat))

    def test_draft_failure_persists_checkpoint_and_retry_draft_recovers(self) -> None:
        eng = _make_engine(self._tmp)
        pid = "resilience-draft"
        sess, green = _make_single_pillar_project(eng, pid)

        # 走真实 UI 的融合区提交路径
        eng.step1_tray_add(pid, card_id=green.card_id)
        sess, fres = eng.step1_tray_fuse(pid, card_ids=[green.card_id])
        self.assertNotEqual(fres.overall, "INCOMPATIBLE")

        with patch(
            "deliberation.engine.draft_skeleton_and_run_roundtable",
            side_effect=DeliberationError("ERR_STEP2_DRAFT_FAILED", "simulated lead_designer draft timeout"),
        ):
            sess = eng.step1_tray_commit(pid, card_ids=[green.card_id])

        # 起草失败不回滚锁定：维度锁定、阶段、错误信息与事件均已落盘
        self.assertEqual(sess.stage, DeliberationStage.STEP2_SKELETON_REVIEW)
        self.assertIsNone(sess.step2.current_skeleton)
        self.assertIsNotNone(sess.step2.last_error)
        self.assertIn("ERR_STEP2_DRAFT_FAILED", sess.step2.last_error)

        reloaded = eng.get_session(pid)
        self.assertTrue(reloaded.pillar_states[0].locked)
        self.assertEqual(reloaded.stage, DeliberationStage.STEP2_SKELETON_REVIEW)
        self.assertIn("simulated lead_designer draft timeout", reloaded.step2.last_error)

        events = eng.store.read_events(pid)
        self.assertTrue(_unique_event_seqs(events))
        self.assertEqual(reloaded.last_event_seq, max(int(ev["seq"]) for ev in events))
        ev_types = [ev["event_type"] for ev in events]
        self.assertIn("STEP1_TRAY_COMMITTED", ev_types)
        self.assertIn("STEP2_PIPELINE_FAILED", ev_types)
        chat = eng.get_discussion_history(pid)
        self.assertTrue(any(m.get("tag") == "流程中断" for m in chat))

        # 无骨架时单独重试评审员给出明确错误；重新起草成功后自动补齐圆桌
        with self.assertRaises(DeliberationError) as ctx:
            eng.step2_retry_reviewer(pid, reviewer_role="narrative")
        self.assertEqual(ctx.exception.code, "ERR_STEP2_NO_SKELETON")

        sess = eng.step2_retry_draft(pid)
        self.assertEqual(sess.stage, DeliberationStage.STEP2_SKELETON_REVIEW)
        self.assertIsNotNone(sess.step2.current_skeleton)
        self.assertEqual(sess.step2.failed_reviewers, [])
        self.assertEqual(len(sess.step2.submissions), 4)
        self.assertEqual(sess.step2.last_error, "")
        self.assertTrue(sess.step2.pile_a_proposals or sess.step2.pile_b_conflicts)

        with self.assertRaises(DeliberationError) as ctx2:
            eng.step2_retry_draft(pid)
        self.assertEqual(ctx2.exception.code, "ERR_STEP2_ALREADY_DRAFTED")

    def test_api_adapter_max_attempts_bounds_reviewer_timeout(self) -> None:
        from deliberation.adapters.api_adapter import ApiRuntimeAdapter

        adapter = ApiRuntimeAdapter(
            "test-reviewer",
            provider="magpie",
            model="auto/minimax-m4",
            max_retries=3,
            backoff_base_sec=0.0,
        )
        calls: list[int] = []

        def _timeout(req: Any, *, timeout: float) -> Any:
            calls.append(1)
            raise TimeoutError("timed out")

        with patch("deliberation.adapters.api_adapter._open_http_request", side_effect=_timeout):
            resp = adapter.invoke("step2_review_v0", "sys", {"x": 1}, timeout_sec=180, max_attempts=1)
        self.assertFalse(resp.ok)
        self.assertEqual(len(calls), 1)

        calls.clear()
        with patch("deliberation.adapters.api_adapter._open_http_request", side_effect=_timeout):
            resp2 = adapter.invoke("step2_review_v0", "sys", {"x": 1}, timeout_sec=180, max_attempts=2)
        self.assertFalse(resp2.ok)
        self.assertEqual(len(calls), 2)

    def test_registry_persists_and_exposes_same_role_fallback(self) -> None:
        cfg = load_runtime_config(REPO_ROOT / "deliberation_runtime.yaml", REPO_ROOT)
        settings_path = self._tmp / "settings.json"
        reg = AdapterRegistry(cfg, force_mock=False, settings_path=settings_path)
        snap = reg.apply_settings(
            {
                "agents": [
                    {
                        "key": "reviewer:narrative",
                        "adapter": "api",
                        "provider": "magpie",
                        "model": "auto/minimax-m4",
                        "api_base": "http://127.0.0.1:3425/v1",
                        "fallback": {"model": "auto/glm-5.4"},
                    }
                ]
            }
        )
        item = next(a for a in snap["agents"] if a["key"] == "reviewer:narrative")
        self.assertEqual(item["fallback_model"], "auto/glm-5.4")
        fb = reg.get_fallback("reviewer:narrative")
        self.assertIsNotNone(fb)
        assert fb is not None
        self.assertEqual(fb.model, "auto/glm-5.4")
        self.assertEqual(fb.provider, "magpie")
        self.assertEqual(fb.api_base, "http://127.0.0.1:3425/v1")
        self.assertIsNone(reg.get_fallback("reviewer:tech"))

    def test_retry_routes_exposed_over_http(self) -> None:
        from deliberation.server import DeliberationHTTPServer

        eng = _make_engine(self._tmp)
        srv = DeliberationHTTPServer(("127.0.0.1", 0), eng, REPO_ROOT / "deliberation_frontend")
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            pid = "http-resilience"
            _make_single_pillar_project(eng, pid)
            with patch(
                "deliberation.engine.draft_skeleton_and_run_roundtable",
                side_effect=DeliberationError("ERR_STEP2_DRAFT_FAILED", "simulated draft failure"),
            ):
                eng.step1_confirm_pillar(pid)

            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/projects/{pid}/step2/retry-draft",
                data=b"{}",
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as r:
                body = json.loads(r.read().decode("utf-8"))
            self.assertEqual(r.status, 200)
            self.assertIsNotNone(body["session"]["step2"]["current_skeleton"])
            self.assertEqual(body["session"]["step2"]["failed_reviewers"], [])

            req2 = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/projects/{pid}/step2/retry-review",
                data=json.dumps({"reviewer_role": "narrative"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req2, timeout=10)
            self.assertEqual(ctx.exception.code, 400)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_tree_reduce_normalizes_system_req_id_and_closes_symbol_refs(self) -> None:
        from deliberation.step3_tree_fill import tree_reduce

        eng = _make_engine(self._tmp)
        pid = "resilience-step3"
        _make_single_pillar_project(eng, pid)
        sess = eng.step1_confirm_pillar(pid)
        for p in list(sess.step2.pile_a_proposals):
            action = "ACCEPT" if p.severity == "HARD_CONSTRAINT" else "REJECT_TO_BACKLOG"
            sess = eng.step2_decide_pile_a(pid, proposal_id=p.proposal_id, action=action)
        for c in list(sess.step2.pile_b_conflicts):
            sess = eng.step2_resolve_pile_b(pid, conflict_id=c.conflict_id, preferred_exit="COMPROMISE_THIRD_WAY")
        sess = eng.step2_merge_and_verify(pid)
        self.assertEqual(sess.stage, DeliberationStage.STEP2_FROZEN)
        sess = eng.step3_run_tree_fill(pid)

        # 模拟真实 LLM 把系统交付物 req_id 写成别名（旧数据形态）
        for sys_id, sf in sess.step3.system_fills.items():
            sf.system_deliverable.req_id = f"REQ-{sys_id}-ALIAS"
        assert sess.boundary and sess.step2.frozen_skeleton
        tree_reduce(sess.boundary, sess.step2.frozen_skeleton, sess.step3)

        skel = sess.step2.frozen_skeleton
        reduced_sys = sess.step3.reduced_requirements["system"]["stage_deliverables"]
        self.assertEqual([x["req_id"] for x in reduced_sys], [s.sys_id for s in skel.systems])
        reg = skel.symbol_registry
        for item in reduced_sys:
            owner_states = {x.id for x in reg.states if x.owner_sys == item["req_id"]}
            owner_events = {x.id for x in reg.events if x.owner_sys == item["req_id"]}
            self.assertTrue(owner_states <= {x["id"] for x in item["exposed_state_ids"]})
            self.assertTrue(owner_events <= {x["id"] for x in item["emitted_event_ids"]})
        self.assertTrue(
            all(sf.system_deliverable.req_id == sys_id for sys_id, sf in sess.step3.system_fills.items())
        )

    def test_step4_auto_fix_cleans_acceptance_criteria_as_list(self) -> None:
        eng = _make_engine(self._tmp)
        pid = "resilience-autofix"
        _make_single_pillar_project(eng, pid)
        sess = eng.step1_confirm_pillar(pid)
        for p in list(sess.step2.pile_a_proposals):
            action = "ACCEPT" if p.severity == "HARD_CONSTRAINT" else "REJECT_TO_BACKLOG"
            sess = eng.step2_decide_pile_a(pid, proposal_id=p.proposal_id, action=action)
        for c in list(sess.step2.pile_b_conflicts):
            sess = eng.step2_resolve_pile_b(pid, conflict_id=c.conflict_id, preferred_exit="COMPROMISE_THIRD_WAY")
        sess = eng.step2_merge_and_verify(pid)
        self.assertEqual(sess.stage, DeliberationStage.STEP2_FROZEN)
        sess = eng.step3_run_tree_fill(pid)

        wf = next(iter(sess.step3.world_fills.values()))
        wf.deliverables[0].acceptance_criteria = ["使用 Godot 渲染界面", "不得残留 TBD 占位"]
        sf = next(iter(sess.step3.system_fills.values()))
        sf.system_deliverable.acceptance_criteria = ["禁止 TBD 文案"]
        eng.store.save_session(sess)

        sess, _report = eng.step4_auto_fix(pid)
        wf2 = sess.step3.world_fills[wf.scene_id]
        self.assertIsInstance(wf2.deliverables[0].acceptance_criteria, list)
        self.assertEqual(len(wf2.deliverables[0].acceptance_criteria), 2)
        self.assertTrue(
            all("Godot" not in x and "TBD" not in x for x in wf2.deliverables[0].acceptance_criteria)
        )
        sf2 = sess.step3.system_fills[sf.sys_id]
        self.assertIsInstance(sf2.system_deliverable.acceptance_criteria, list)
        self.assertTrue(all("TBD" not in x for x in sf2.system_deliverable.acceptance_criteria))
        # 落盘后可再次通过 schema 校验
        reloaded = eng.get_session(pid)
        self.assertIsInstance(
            reloaded.step3.world_fills[wf.scene_id].deliverables[0].acceptance_criteria, list
        )


if __name__ == "__main__":
    unittest.main()
