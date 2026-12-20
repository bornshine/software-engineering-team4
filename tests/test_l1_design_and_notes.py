from __future__ import annotations

import shutil
import json
import tempfile
import threading
import unittest
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List

from deliberation.design_boards import build_design_boards
from deliberation.engine import DeliberationEngine
from deliberation.plain_language import HUMAN_DIRECTIVES_PROMPT_RULE
from deliberation.runtime_config import load_pillar_angle_decks, load_runtime_config
from deliberation.schemas import DeliberationStage, Step0FormInput
from deliberation.server import DeliberationHTTPServer

REPO_ROOT = Path(__file__).resolve().parents[1]


class _RecordingAdapter:
    mode = "mock"

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.role = getattr(inner, "role", "recording")
        self.provider = getattr(inner, "provider", "mock")
        self.model = getattr(inner, "model", "recording")
        self.calls: List[Dict[str, Any]] = []

    def invoke(self, task_kind: str, system_prompt: str, user_payload: Dict[str, Any], **kwargs: Any) -> Any:
        self.calls.append({"kind": task_kind, "prompt": system_prompt, "payload": user_payload})
        return self.inner.invoke(task_kind, system_prompt, user_payload, **kwargs)


def _make_engine(tmp_dir: Path) -> DeliberationEngine:
    cfg = load_runtime_config(REPO_ROOT / "deliberation_runtime.yaml", REPO_ROOT)
    cfg["state_root"] = str(tmp_dir / ".deliberation")
    cfg["memory_root"] = str(tmp_dir / ".deliberation" / "memory")
    cfg["handoff_root"] = str(tmp_dir / "handoff")
    return DeliberationEngine(cfg, base_dir=REPO_ROOT, force_mock=True)


class TestL1DesignBoardsAndHumanNotes(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="delib_board_notes_"))

    def tearDown(self) -> None:
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_design_boards_are_valid_svg_and_show_human_notes(self) -> None:
        eng = _make_engine(self._tmp)
        sess = eng.create_project(
            Step0FormInput(
                project_id="board-only",
                seed_idea="雨夜旧书店记忆解谜，靠拼接旧票据还原被篡改的往事",
                lead_pillars=["narrative"],
                ideation_mode="diverge",
            )
        )
        boards = build_design_boards(sess)
        self.assertEqual([b["id"] for b in boards], ["concept", "screen", "flow"])
        for b in boards:
            self.assertIn("白板设计图", b["title"])
            self.assertGreater(len(b["svg"]), 1500)
            root = ET.fromstring(b["svg"])
            self.assertTrue(root.tag.endswith("svg"))
            self.assertIn("一句话说清" if b["id"] == "concept" else "白板", b["svg"])
        # 人类写下带特殊字符的发言后：设计图即时带上批注且 XML 依然合法（已转义）
        note_text = "把主角改成沉默的铁匠 <测试> & 开场只用手势交代目标"
        sess = eng.add_human_note("board-only", text=note_text, target="design_board")
        self.assertEqual(len(sess.human_notes), 1)
        self.assertEqual(sess.human_notes[0].status, "OPEN")
        boards = build_design_boards(sess)
        for b in boards:
            ET.fromstring(b["svg"])
        self.assertIn("沉默的铁匠", boards[0]["svg"])
        self.assertIn("沉默的铁匠", boards[1]["svg"])
        self.assertNotIn("<测试>", boards[0]["svg"])
        self.assertIn("&lt;", boards[0]["svg"])
        self.assertIn("&amp;", boards[0]["svg"])
        # 删除发言后图上也同步消失
        sess = eng.delete_human_note("board-only", sess.human_notes[0].note_id)
        self.assertEqual(sess.human_notes, [])
        self.assertNotIn("沉默的铁匠", build_design_boards(sess)[0]["svg"])
        with self.assertRaises(Exception):
            eng.delete_human_note("board-only", "NOTE-404")

    def test_angle_decks_have_more_discrete_views(self) -> None:
        decks = load_pillar_angle_decks(REPO_ROOT / "data" / "angle_cards.yaml")
        self.assertEqual(set(decks), {"gameplay", "narrative", "art", "audio"})
        for pillar, (reg, wild) in decks.items():
            self.assertEqual(len(reg), 30)
            self.assertEqual(len(wild), 18)
            dims = {a.dimension for a in [*reg, *wild] if a.dimension}
            self.assertGreaterEqual(len(dims), 10, f"{pillar} 维度不够离散：{sorted(dims)}")

    def test_http_session_exposes_design_boards_and_human_note_routes(self) -> None:
        eng = _make_engine(self._tmp)
        sess = eng.create_project(
            Step0FormInput(project_id="http-board", seed_idea="雨夜旧书店记忆解谜，靠拼接旧票据还原往事", ideation_mode="diverge")
        )
        pid = sess.project_id
        srv = DeliberationHTTPServer(("127.0.0.1", 0), eng, REPO_ROOT / "deliberation_frontend")
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            base = f"http://127.0.0.1:{port}"
            with urllib.request.urlopen(f"{base}/api/projects/{pid}", timeout=5) as r:
                body = json.loads(r.read().decode("utf-8"))
            self.assertEqual([b["id"] for b in body["design_boards"]], ["concept", "screen", "flow"])
            for b in body["design_boards"]:
                ET.fromstring(b["svg"])

            req = urllib.request.Request(
                f"{base}/api/projects/{pid}/human-notes",
                data=json.dumps({"text": "把主角改成沉默的铁匠", "target": "design_board"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as r:
                posted = json.loads(r.read().decode("utf-8"))
            self.assertEqual(len(posted["session"]["human_notes"]), 1)
            self.assertEqual(posted["session"]["human_notes"][0]["status"], "OPEN")
            self.assertIn("沉默的铁匠", posted["design_boards"][0]["svg"])

            note_id = posted["session"]["human_notes"][0]["note_id"]
            req = urllib.request.Request(
                f"{base}/api/projects/{pid}/human-notes/{note_id}/delete",
                data=b"{}",
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as r:
                deleted = json.loads(r.read().decode("utf-8"))
            self.assertEqual(deleted["session"]["human_notes"], [])
            with urllib.request.urlopen(f"{base}/", timeout=5) as r:
                html = r.read().decode("utf-8")
            self.assertIn("我想说", html)
            self.assertIn("btn-human-note", html)
            self.assertIn("human-note-panel", html)
            self.assertIn("btn-design-boards-top", html)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_human_notes_flow_through_fusion_merge_and_step3(self) -> None:
        eng = _make_engine(self._tmp)
        pid = "notes-flow"
        sess = eng.create_project(
            Step0FormInput(
                project_id=pid,
                seed_idea="雨夜旧书店记忆解谜，靠拼接旧票据还原被篡改的往事",
                lead_pillars=["gameplay"],
                ideation_mode="diverge",
            )
        )
        ps = sess.pillar_states[0]
        green = next(c for c in ps.cards if c.feasibility == "GREEN" and not c.destroyed_by_guard)

        # Step 1: 融合已通过后人类有了新想法 → 旧融合预览作废，需要按新发言重新融合
        sess, first_res = eng.step1_check_fusion(pid, main_card_id=green.card_id, sub_card_ids=[])
        self.assertEqual(sess.stage, DeliberationStage.STEP1_FUSION_CONFIRM)
        note1_text = "把主角改成沉默的铁匠，开场只用手势交代目标"
        sess = eng.add_human_note(pid, text=note1_text, target="step1_fusion")
        cur = sess.pillar_states[sess.active_pillar_index]
        self.assertEqual(sess.stage, DeliberationStage.STEP1_CARD_PICK)
        self.assertIsNone(cur.fusion_check)
        self.assertIsNone(sess.tray_fusion_check)
        judge = _RecordingAdapter(eng.registry._adapters["feasibility_and_fusion_judge"])
        eng.registry._adapters["feasibility_and_fusion_judge"] = judge
        sess, res2 = eng.step1_check_fusion(pid, main_card_id=green.card_id, sub_card_ids=[])
        fusion_call = next(c for c in judge.calls if c["kind"] == "step1_fusion_check")
        self.assertIn("human_directives", fusion_call["prompt"])
        self.assertIn("人类导演亲口写下", fusion_call["prompt"])
        self.assertTrue(any(note1_text in x for x in fusion_call["payload"]["human_directives"]))
        self.assertIn("已按人类补充调整", res2.synthesized_pitch)
        self.assertIn("沉默的铁匠", res2.synthesized_pitch)
        self.assertEqual(sess.human_notes[0].status, "APPLIED")
        self.assertEqual(sess.human_notes[0].applied_in, "卡片融合定调")

        # Step 2: 新的发言带入骨架起草，并在起草后标记已带入
        note2_text = "玩法要突出潜行，不要正面硬拼"
        sess = eng.add_human_note(pid, text=note2_text, target="step2")
        lead = _RecordingAdapter(eng.registry._adapters["lead_designer"])
        eng.registry._adapters["lead_designer"] = lead
        sess = eng.step1_confirm_pillar(pid)
        self.assertEqual(sess.stage, DeliberationStage.STEP2_SKELETON_REVIEW)
        draft_call = next(c for c in lead.calls if c["kind"] == "step2_draft_skeleton")
        self.assertIn("human_directives", draft_call["prompt"])
        self.assertTrue(any(note2_text in x for x in draft_call["payload"]["human_directives"]))
        note2 = next(n for n in sess.human_notes if n.text == note2_text)
        self.assertEqual(note2.status, "APPLIED")
        self.assertEqual(note2.applied_in, "评审方案起草")

        # 评审处理完 + 人类再补充想法 → 合稿提示词接收 new note，且冻结前写进方案
        for p in list(sess.step2.pile_a_proposals):
            action = "ACCEPT" if p.severity == "HARD_CONSTRAINT" else "REJECT_TO_BACKLOG"
            sess = eng.step2_decide_pile_a(pid, proposal_id=p.proposal_id, action=action)
        for c in list(sess.step2.pile_b_conflicts):
            sess = eng.step2_resolve_pile_b(pid, conflict_id=c.conflict_id, preferred_exit="COMPROMISE_THIRD_WAY")
        note3_text = "合稿时把主角命名为阿岚，旧书店叫拾光斋"
        sess = eng.add_human_note(pid, text=note3_text, target="step2")
        sess = eng.step2_merge_and_verify(pid)
        self.assertEqual(sess.stage, DeliberationStage.STEP2_FROZEN)
        merge_call = next(c for c in lead.calls if c["kind"] == "step2_merge_skeleton")
        self.assertIn("human_directives", merge_call["prompt"])
        self.assertTrue(any(note3_text in x for x in merge_call["payload"]["human_directives"]))
        note3 = next(n for n in sess.human_notes if n.text == note3_text)
        self.assertEqual(note3.status, "APPLIED")
        self.assertEqual(note3.applied_in, "方案合稿")

        # Step 3: 冻结方案后人类又补充文案想法 → Step 3 各工种/文案提示词接收并落实
        note4_text = "文案里主角叫阿岚，开场只用手势和一句短台词交代目标"
        sess = eng.add_human_note(pid, text=note4_text, target="step3")
        narr = _RecordingAdapter(eng.registry._adapters["specialist:narrative"])
        eng.registry._adapters["specialist:narrative"] = narr
        sess = eng.step3_run_tree_fill(pid)
        self.assertEqual(sess.stage, DeliberationStage.STEP3_FILLED)
        copy_call = next(c for c in narr.calls if c["kind"] == "step3_copywriting")
        self.assertIn("human_directives", copy_call["prompt"])
        self.assertTrue(any(note4_text in x for x in copy_call["payload"]["human_directives"]))
        note4 = next(n for n in sess.human_notes if n.text == note4_text)
        self.assertEqual(note4.status, "APPLIED")
        self.assertEqual(note4.applied_in, "展开详细设计")

        # 白板设计图在 Step 3 依然合法，并带上已生成的场景/台词信息
        boards = build_design_boards(sess)
        for b in boards:
            ET.fromstring(b["svg"])
        self.assertIn(sess.human_notes[-1].text[:12], boards[1]["svg"])
        self.assertIn("人类导演亲口写下", HUMAN_DIRECTIVES_PROMPT_RULE)


if __name__ == "__main__":
    unittest.main()
