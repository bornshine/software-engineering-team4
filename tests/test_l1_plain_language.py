from __future__ import annotations

import json
import shutil
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

from deliberation.adapters.base import AdapterResponse
from deliberation.engine import DeliberationEngine
from deliberation.plain_language import (
    PLAIN_WRITING_RULES,
    build_reader_payload,
    humanize_text,
    short_text,
    strip_legacy_merge_note,
)
from deliberation.runtime_config import load_runtime_config
from deliberation.schemas import DeliberationError, DeliberationStage, Step0FormInput
from deliberation.server import DeliberationHTTPServer
from deliberation.step2_skeleton import (
    _coerce_merged_skeleton,
    _review_instruction,
    merge_and_verify_skeleton,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_engine(tmp_dir: Path) -> DeliberationEngine:
    cfg = load_runtime_config(REPO_ROOT / "deliberation_runtime.yaml", REPO_ROOT)
    cfg["state_root"] = str(tmp_dir / ".deliberation")
    cfg["memory_root"] = str(tmp_dir / ".deliberation" / "memory")
    cfg["handoff_root"] = str(tmp_dir / "handoff")
    return DeliberationEngine(cfg, base_dir=REPO_ROOT, force_mock=True)


def _prepare_step2_ready(eng: DeliberationEngine, project_id: str) -> Any:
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


class _RecordingAdapter:
    mode = "mock"

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.role = getattr(inner, "role", "recording")
        self.provider = getattr(inner, "provider", "mock")
        self.model = getattr(inner, "model", "recording")
        self.kinds: List[str] = []
        self.prompts: Dict[str, str] = {}
        self.payloads: Dict[str, Any] = {}

    def invoke(self, task_kind: str, system_prompt: str, user_payload: Dict[str, Any], **kwargs: Any) -> Any:
        self.kinds.append(task_kind)
        self.prompts[task_kind] = system_prompt
        self.payloads[task_kind] = user_payload
        return self.inner.invoke(task_kind, system_prompt, user_payload, **kwargs)


class TestL1PlainLanguage(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="delib_plain_test_"))

    def tearDown(self) -> None:
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_prompts_require_plain_designer_language(self) -> None:
        eng = _make_engine(self._tmp)
        sess = _prepare_step2_ready(eng, "plain-prompt")
        boundary = sess.boundary
        assert boundary is not None
        for role in ("commercial_player", "narrative", "tech", "art"):
            prompt = _review_instruction(role, boundary, "v0")
            self.assertIn("禁止出现内部编号", prompt)
            self.assertIn("failure_reason", prompt)
            self.assertIn("proposed_alternative", prompt)
            self.assertIn(PLAIN_WRITING_RULES, prompt)

        # 堆 B 主持人提示词同样要求 A/B 卡片直白、带实际区别
        lead = _RecordingAdapter(eng.registry._adapters["lead_designer"])
        eng.registry._adapters["lead_designer"] = lead
        conflict = sess.step2.pile_b_conflicts[0]
        eng.step2_resolve_pile_b("plain-prompt", conflict_id=conflict.conflict_id, preferred_exit="COMPROMISE_THIRD_WAY")
        pile_b_prompt = lead.prompts.get("step2_pile_b_resolve", "")
        self.assertIn("tradeoff", pile_b_prompt)
        self.assertIn("不要写内部编号", pile_b_prompt)

    def test_reader_maps_ids_symbols_and_fields_to_plain_names(self) -> None:
        eng = _make_engine(self._tmp)
        sess = _prepare_step2_ready(eng, "plain-reader")
        reader = build_reader_payload(sess)
        skeleton = sess.step2.current_skeleton
        assert skeleton is not None
        sys_node = skeleton.systems[0]
        self.assertEqual(reader["targets"][sys_node.sys_id]["name"], sys_node.title)
        self.assertEqual(reader["targets"][sys_node.tree_path]["kind"], "核心系统")
        self.assertEqual(reader["targets"][sys_node.gdd_id]["name"], sys_node.title)

        raw_parts = [
            f"narrative_global_constraints.failure_voice 与 {sys_node.sys_id} 的 brief_goal 冲突",
            f"symbol_registry.states 中缺少记录，见 {sys_node.tree_path}（TECH-01）",
        ]
        if skeleton.symbol_registry.states:
            st = skeleton.symbol_registry.states[0]
            raw_parts.append(f"{st.id} 需要补上")
        raw = "；".join(raw_parts)
        mapped = humanize_text(raw, reader=reader)
        for noise in ("narrative_global_constraints", "symbol_registry", "brief_goal", "TECH-01"):
            self.assertNotIn(noise, mapped)
        if skeleton.symbol_registry.states:
            self.assertNotIn(skeleton.symbol_registry.states[0].id, mapped)
        self.assertNotIn(sys_node.tree_path, mapped)
        self.assertIn(sys_node.title, mapped)
        self.assertIn("失败复述文案", mapped)

        short = short_text(mapped, 40)
        self.assertLessEqual(len(short), 41)
        self.assertTrue(short.endswith("…"))
        self.assertFalse(short.endswith("。…"))

    def test_merge_truly_rewrites_skeleton_and_does_not_pollute_core_loop(self) -> None:
        eng = _make_engine(self._tmp)
        sess = _prepare_step2_ready(eng, "plain-merge")
        lead = _RecordingAdapter(eng.registry._adapters["lead_designer"])
        eng.registry._adapters["lead_designer"] = lead
        before = sess.step2.current_skeleton
        assert before is not None

        sess = eng.step2_merge_and_verify("plain-merge")
        self.assertEqual(sess.stage, DeliberationStage.STEP2_FROZEN)
        self.assertIn("step2_merge_skeleton", lead.kinds)
        merge_prompt = lead.prompts.get("step2_merge_skeleton", "")
        self.assertIn("不要把决定记录", merge_prompt)
        self.assertIn("已合稿修订", merge_prompt)
        frozen = sess.step2.frozen_skeleton
        assert frozen is not None
        self.assertEqual(frozen.version, "v1")
        self.assertNotIn("已合稿修订", frozen.core_loop_overview)
        # 变更摘要改为直白中文，不再出现 [tech] 这类工程标签
        latest = sess.step2.diff_reviews[-1]
        self.assertTrue(latest.changes)
        for change in latest.changes:
            self.assertNotIn("[tech]", change.summary)
            self.assertNotIn("[art]", change.summary)

    def test_merge_coercion_rejects_node_loss_and_cleans_legacy_note(self) -> None:
        eng = _make_engine(self._tmp)
        sess = _prepare_step2_ready(eng, "plain-coerce")
        old = sess.step2.current_skeleton
        assert old is not None and sess.boundary is not None
        raw = old.model_dump(mode="json")
        raw["core_loop_overview"] = raw["core_loop_overview"] + "（已合稿修订：旧日志）"
        clean = _coerce_merged_skeleton(raw, old, "v9", sess.boundary)
        self.assertEqual(clean.version, "v9")
        self.assertNotIn("已合稿修订", clean.core_loop_overview)

        broken = old.model_dump(mode="json")
        broken["systems"] = broken["systems"][:-1]
        with self.assertRaises(ValueError):
            _coerce_merged_skeleton(broken, old, "v10", sess.boundary)
        self.assertEqual(strip_legacy_merge_note("正文（已合稿修订：无关注释）"), "正文")

    def test_draft_prompt_requires_polished_short_pitch(self) -> None:
        eng = _make_engine(self._tmp)
        pid = "pitch-draft"
        sess = eng.create_project(
            Step0FormInput(
                project_id=pid,
                seed_idea="雨夜旧书店记忆解谜，靠拼接旧票据还原被篡改的往事",
                lead_pillars=["narrative"],
                ideation_mode="diverge",
            )
        )
        ps = sess.pillar_states[0]
        green = next(c for c in ps.cards if c.feasibility == "GREEN" and not c.destroyed_by_guard)
        sess, fusion = eng.step1_check_fusion(pid, main_card_id=green.card_id, sub_card_ids=[])
        self.assertEqual(fusion.overall, "COMPATIBLE")
        lead = _RecordingAdapter(eng.registry._adapters["lead_designer"])
        eng.registry._adapters["lead_designer"] = lead
        sess = eng.step1_confirm_pillar(pid)
        prompt = lead.prompts.get("step2_draft_skeleton", "")
        self.assertIn("游戏速览", prompt)
        self.assertIn("80~140", prompt)
        self.assertIn("ten_sec_store_pitch", prompt)
        assert sess.step2.current_skeleton is not None
        pitch = sess.step2.current_skeleton.root.ten_sec_store_pitch.strip()
        self.assertTrue(pitch)
        self.assertLessEqual(len(pitch), 200)

    def test_alignment_feedback_is_applied_at_merge_and_then_resets(self) -> None:
        eng = _make_engine(self._tmp)
        pid = "pitch-align"
        _prepare_step2_ready(eng, pid)
        note = "我想要的是雨夜旧书店里安静解谜的体验，不是动作战斗。"
        sess = eng.step2_set_pitch_alignment(pid, action="confirm")
        self.assertEqual(sess.pitch_alignment.status, "CONFIRMED")
        ev_types = [ev["event_type"] for ev in eng.store.read_events(pid)]
        self.assertIn("STEP2_PITCH_ALIGNMENT_UPDATED", ev_types)
        sess = eng.step2_set_pitch_alignment(pid, action="feedback", feedback=note)
        self.assertEqual(sess.pitch_alignment.status, "NEEDS_ADJUSTMENT")
        self.assertEqual(sess.pitch_alignment.feedback, note)

        lead = _RecordingAdapter(eng.registry._adapters["lead_designer"])
        eng.registry._adapters["lead_designer"] = lead
        sess = eng.step2_merge_and_verify(pid)
        self.assertIn("step2_merge_skeleton", lead.kinds)
        self.assertEqual(lead.payloads["step2_merge_skeleton"].get("user_alignment_feedback"), note)
        self.assertIn("人类导演核对游戏速览", lead.prompts.get("step2_merge_skeleton", ""))
        latest = sess.step2.diff_reviews[-1]
        self.assertTrue(any(c.source_ref == "USER-ALIGNMENT" for c in latest.changes))
        self.assertEqual(sess.stage, DeliberationStage.STEP2_FROZEN)
        self.assertEqual(sess.pitch_alignment.status, "PENDING")
        self.assertEqual(sess.pitch_alignment.feedback, "")

        # 锁定后不能再补反馈，但可以点确认对齐
        with self.assertRaises(DeliberationError) as ctx:
            eng.step2_set_pitch_alignment(pid, action="feedback", feedback="再改一下")
        self.assertEqual(ctx.exception.code, "ERR_ALIGNMENT_LOCKED")
        sess = eng.step2_set_pitch_alignment(pid, action="confirm")
        self.assertEqual(sess.pitch_alignment.status, "CONFIRMED")
        review = eng.step5_get_review(pid)
        self.assertEqual(review["pitch_alignment"]["status"], "CONFIRMED")

    def test_feedback_alone_triggers_rewrite_without_other_decisions(self) -> None:
        eng = _make_engine(self._tmp)
        sess = _prepare_step2_ready(eng, "pitch-feedback-only")
        snap = sess.step2.model_copy(deep=True)
        snap.pile_a_proposals = []
        snap.pile_a_decisions = []
        snap.pile_b_conflicts = []
        lead = _RecordingAdapter(eng.registry._adapters["lead_designer"])
        eng.registry._adapters["lead_designer"] = lead
        diff, frozen = merge_and_verify_skeleton(
            snap,
            [],
            eng.registry,
            boundary=sess.boundary,
            alignment_feedback="主角应该是一个夜班店员。",
        )
        self.assertTrue(frozen)
        self.assertIn("step2_merge_skeleton", lead.kinds)
        self.assertTrue(any(c.source_ref == "USER-ALIGNMENT" for c in diff.changes))
        self.assertEqual(
            lead.payloads["step2_merge_skeleton"]["user_alignment_feedback"],
            "主角应该是一个夜班店员。",
        )

    def test_pitch_change_after_confirmation_resets_alignment(self) -> None:
        class _PitchChangingLead(_RecordingAdapter):
            def invoke(self, task_kind: str, system_prompt: str, user_payload: Dict[str, Any], **kwargs: Any) -> Any:
                resp = self.inner.invoke(task_kind, system_prompt, user_payload, **kwargs)
                if task_kind == "step2_merge_skeleton" and resp.ok:
                    payload = dict(resp.payload)
                    root = dict(payload.get("root", {}))
                    root["ten_sec_store_pitch"] = "全新简介：雨夜书店里，你靠旧票据拼回被改写的往事。"
                    payload["root"] = root
                    return AdapterResponse(ok=True, payload=payload, provider="mock", model="mock", calls_used=1)
                return resp

        eng = _make_engine(self._tmp)
        pid = "pitch-change-confirm"
        _prepare_step2_ready(eng, pid)
        sess = eng.step2_set_pitch_alignment(pid, action="confirm")
        self.assertEqual(sess.pitch_alignment.status, "CONFIRMED")
        eng.registry._adapters["lead_designer"] = _PitchChangingLead(eng.registry._adapters["lead_designer"])
        sess = eng.step2_merge_and_verify(pid)
        assert sess.step2.frozen_skeleton is not None
        self.assertIn("全新简介", sess.step2.frozen_skeleton.root.ten_sec_store_pitch)
        self.assertEqual(sess.stage, DeliberationStage.STEP2_FROZEN)
        self.assertEqual(sess.pitch_alignment.status, "PENDING")

    def test_http_session_response_exposes_reader_dictionary(self) -> None:
        eng = _make_engine(self._tmp)
        _prepare_step2_ready(eng, "plain-http")
        srv = DeliberationHTTPServer(("127.0.0.1", 0), eng, REPO_ROOT / "deliberation_frontend")
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{srv.server_address[1]}/api/projects/plain-http", timeout=5) as r:
                body = json.loads(r.read().decode("utf-8"))
            self.assertIn("reader", body)
            self.assertIn("tokens", body["reader"])
            self.assertIn("targets", body["reader"])
            skeleton = body["session"]["step2"]["current_skeleton"]
            sys_id = skeleton["systems"][0]["sys_id"]
            self.assertIn(sys_id, body["reader"]["tokens"])
            # 对齐接口：确认懂了这个游戏
            req = urllib.request.Request(
                f"http://127.0.0.1:{srv.server_address[1]}/api/projects/plain-http/alignment",
                data=json.dumps({"action": "confirm"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as r:
                aligned = json.loads(r.read().decode("utf-8"))
            self.assertEqual(aligned["session"]["pitch_alignment"]["status"], "CONFIRMED")
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
