from __future__ import annotations

import json
import shutil
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from typing import Any, Dict

from deliberation.engine import DeliberationEngine
from deliberation.runtime_config import load_runtime_config
from deliberation.schemas import (
    DeliberationError,
    DeliberationStage,
    DeltaRfcInput,
    Step0FormInput,
)
from deliberation.server import DeliberationHTTPServer
from orchestrator.contract_validator import validate_handoff_bundle
from orchestrator.handoff_loader import load_handoff_bundle

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_engine(tmp_dir: Path) -> DeliberationEngine:
    cfg = load_runtime_config(REPO_ROOT / "deliberation_runtime.yaml", REPO_ROOT)
    cfg["state_root"] = str(tmp_dir / ".deliberation")
    cfg["memory_root"] = str(tmp_dir / ".deliberation" / "memory")
    cfg["handoff_root"] = str(tmp_dir / "handoff")
    return DeliberationEngine(cfg, base_dir=REPO_ROOT, force_mock=True)


def _run_to_frozen_v1(eng: DeliberationEngine, project_id: str = "xiyou-nverguo") -> tuple[Path, str]:
    sess = eng.create_project(
        Step0FormInput(
            project_id=project_id,
            input_mode="form",
            seed_idea="西游记·女儿国：误饮子母河水的七日朝堂问心局，在冷静国主与保守太师间借礼法破局",
            negatives=["禁写实3D重资产", "禁低俗猎奇笑料"],
            scope_tier="indie_stylized_2d",
            lead_pillars=["narrative", "gameplay"],
            ideation_mode="diverge",
        )
    )
    # 逐柱选主卡 + 1 副卡并通过融合锁定
    for _ in range(2):
        ps = sess.pillar_states[sess.active_pillar_index]
        greens = [c for c in ps.cards if c.feasibility == "GREEN" and not c.destroyed_by_guard]
        sess, res = eng.step1_check_fusion(
            project_id,
            main_card_id=greens[0].card_id,
            sub_card_ids=[greens[1].card_id],
        )
        assert res.overall == "COMPATIBLE"
        sess = eng.step1_confirm_pillar(project_id)

    assert sess.stage == DeliberationStage.STEP2_SKELETON_REVIEW
    # 堆 A 全部采纳，堆 B 走出口①折中
    for p in list(sess.step2.pile_a_proposals):
        sess = eng.step2_decide_pile_a(project_id, proposal_id=p.proposal_id, action="ACCEPT")
    for c in list(sess.step2.pile_b_conflicts):
        sess = eng.step2_resolve_pile_b(project_id, conflict_id=c.conflict_id, preferred_exit="COMPROMISE_THIRD_WAY")
    sess = eng.step2_merge_and_verify(project_id)
    assert sess.stage == DeliberationStage.STEP2_FROZEN

    # Step 3 单遍填肉 + Step 4 写后审计 + Step 5 落印冻结
    sess = eng.step3_run_tree_fill(project_id)
    sess, report = eng.step4_run_audit(project_id)
    assert report.passed
    sess, out_dir, sha = eng.step5_freeze_handoff(project_id, approved_by="human_director", note="测试签字冻结")
    assert sess.stage == DeliberationStage.FROZEN
    return out_dir, sha


class TestDeliberationV2(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="delib_v2_test_"))

    def tearDown(self) -> None:
        shutil.rmtree(self._tmp, ignore_errors=True)

    # D1: Step 0 边界校验（表单直通 / 自然语言原文校验 / 3A与矛盾硬伤拦截）
    def test_d1_step0_boundary_guards(self) -> None:
        eng = _make_engine(self._tmp)
        # 1. 拦写实 3A 重 3D
        with self.assertRaises(DeliberationError) as ctx:
            eng.create_project(
                Step0FormInput(
                    project_id="bad-3a",
                    seed_idea="做一个次时代写实 3D 开放大世界动作游戏",
                )
            )
        self.assertEqual(ctx.exception.code, "ERR_STEP0_SCOPE_VIOLATION")

        # 2. 拦自相矛盾
        with self.assertRaises(DeliberationError) as ctx2:
            eng.create_project(
                Step0FormInput(
                    project_id="bad-contra",
                    seed_idea="一个纯恋爱养成后宫喜剧游戏",
                    negatives=["禁止恋爱养成后宫"],
                )
            )
        self.assertEqual(ctx2.exception.code, "ERR_STEP0_SELF_CONTRADICTION")

        # 3. 路径 B 自然语言提取强制 source_quote 原文子串，且支持纯中文项目名自动推算 ID
        sess = eng.create_project(
            Step0FormInput(
                project_name="雨夜复古当铺",
                input_mode="natural_language",
                seed_idea="",
                raw_paragraph="雨夜复古当铺，玩家典当记忆换线索。不要写实3D。每典当一次都会失去关键人名。",
                lead_pillars=["narrative"],
            )
        )
        assert sess.boundary is not None
        self.assertEqual(sess.project_name, "雨夜复古当铺")
        self.assertTrue(sess.project_id.startswith("proj-"))
        self.assertEqual(eng.list_projects()[0]["project_name"], "雨夜复古当铺")
        self.assertTrue(len(sess.boundary.explicit_anchors) >= 1)
        for a in sess.boundary.explicit_anchors:
            self.assertIn(a.source_quote, "雨夜复古当铺，玩家典当记忆换线索。不要写实3D。每典当一次都会失去关键人名。")

        # 4. 纯自然语言零选项提交：自动提炼《书名》、动态推断主导支柱、短灵感自动判定 diverge，详尽灵感自动判定 refine
        sess_short = eng.create_project(
            Step0FormInput(
                raw_paragraph="想做一款《雨夜记忆当铺》，顾客典当剧情回忆换情报，靠推理和卡牌机制破案。",
            )
        )
        assert sess_short.boundary is not None
        self.assertEqual(sess_short.project_name, "雨夜记忆当铺")
        self.assertEqual(sess_short.boundary.ideation_mode, "diverge")
        self.assertEqual(len(sess_short.boundary.lead_pillars), 2)
        self.assertIn("narrative", sess_short.boundary.lead_pillars)
        self.assertIn("gameplay", sess_short.boundary.lead_pillars)

        sess_detailed = eng.create_project(
            Step0FormInput(
                raw_paragraph=(
                    "想做《雾港信号台》2D 像素解谜经营游戏。"
                    "玩家每夜在灯塔调频拦截船只加密电报并决定放行或拦截。"
                    "每拦截一次走私船会赚取修缮资金，但也会推高海盗报复警戒线。"
                    "整体限定七夜风暴周期，目标是凑齐燃料逃离孤岛并揭开灯塔旧案真相。"
                ),
            )
        )
        assert sess_detailed.boundary is not None
        self.assertEqual(sess_detailed.project_name, "雾港信号台")
        self.assertEqual(sess_detailed.boundary.ideation_mode, "refine")
        self.assertEqual(len(sess_detailed.pillar_states[0].cards), 3)

    # D2: Step 1 纯角度抽卡（diverge/refine）、$0 销毁 RED、三态融合与解锁柱1回溯
    def test_d2_step1_ideation_fusion_and_unlock(self) -> None:
        eng = _make_engine(self._tmp)
        # refine 快通道仅抽 3 张
        sess_ref = eng.create_project(
            Step0FormInput(
                project_id="refine-proj",
                seed_idea="像素雨夜侦探事务所，靠监听雨声节奏抓谎言",
                ideation_mode="refine",
                lead_pillars=["gameplay"],
            )
        )
        self.assertEqual(len(sess_ref.pillar_states[0].cards), 3)

        # diverge 抽 6 张，其中 1 张 RED 被 $0 物理销毁且禁止选用
        sess = eng.create_project(
            Step0FormInput(
                project_id="diverge-proj",
                seed_idea="西游女儿国朝堂问心局",
                ideation_mode="diverge",
                lead_pillars=["narrative", "gameplay"],
            )
        )
        ps = sess.pillar_states[0]
        self.assertEqual(len(ps.cards), 6)
        self.assertEqual(len(ps.destroyed_red_ids), 1)
        with self.assertRaises(DeliberationError) as err:
            eng.step1_check_fusion("diverge-proj", main_card_id=ps.destroyed_red_ids[0], sub_card_ids=[])
        self.assertEqual(err.exception.code, "ERR_STEP1_RED_CARD_FORBIDDEN")

        # GREEN + YELLOW -> ADAPTABLE（带 1 句融合约束）
        green = next(c for c in ps.cards if c.feasibility == "GREEN")
        yellow = next(c for c in ps.cards if c.feasibility == "YELLOW")
        sess, f_res = eng.step1_check_fusion("diverge-proj", main_card_id=green.card_id, sub_card_ids=[yellow.card_id])
        self.assertEqual(f_res.overall, "ADAPTABLE")
        self.assertTrue(any(p.adaptation_constraint for p in f_res.pair_results))

        # 锁定柱 1 进入柱 2，验证柱 2 角度不重复且所有自定义题材牌面均为独立完整一段话 pitch，然后测试解锁柱 1 回溯
        p1_angles = {c.angle_id for c in ps.cards}
        sess = eng.step1_confirm_pillar("diverge-proj")
        self.assertEqual(sess.active_pillar_index, 1)
        p2_angles = {c.angle_id for c in sess.pillar_states[1].cards}
        self.assertEqual(p1_angles & p2_angles, set())

        sess_custom = eng.create_project(
            Step0FormInput(
                project_id="pawn-shop",
                raw_paragraph="雨夜复古当铺，顾客典当记忆换线索。",
                ideation_mode="diverge",
                lead_pillars=["narrative", "gameplay"],
            )
        )
        p1_cards = [c for c in sess_custom.pillar_states[0].cards if not c.destroyed_by_guard]
        self.assertEqual(len(p1_cards), 5)
        self.assertEqual(len({c.pitch for c in p1_cards}), 5)
        self.assertEqual(len({c.title for c in p1_cards}), 5)
        for c in p1_cards:
            self.assertGreaterEqual(len(c.pitch), 20)
            self.assertLessEqual(len(c.pitch), 48)

        sess = eng.step1_unlock_pillar1("diverge-proj")
        self.assertEqual(sess.active_pillar_index, 0)
        self.assertFalse(sess.pillar_states[0].locked)

    # D3: Step 2 硬红线禁止驳回、堆 A 主动升级堆 B、人类 A/B 选择题定调与 Blast Radius
    def test_d3_step2_roundtable_hard_constraint_and_human_ab(self) -> None:
        eng = _make_engine(self._tmp)
        sess = eng.create_project(
            Step0FormInput(
                project_id="s2-test",
                seed_idea="西游女儿国七日朝议问心局",
                lead_pillars=["narrative"],
            )
        )
        ps = sess.pillar_states[0]
        green = next(c for c in ps.cards if c.feasibility == "GREEN")
        eng.step1_check_fusion("s2-test", main_card_id=green.card_id, sub_card_ids=[])
        sess = eng.step1_confirm_pillar("s2-test")

        # 2A-0 定调备忘已生成，且语义分拣将商业 vs 叙事归入堆 B
        assert sess.step2.current_skeleton is not None
        self.assertIsNotNone(sess.step2.current_skeleton.pillar_brief)
        self.assertGreaterEqual(len(sess.step2.pile_b_conflicts), 1)

        # 堆 A 中程序的 HARD_CONSTRAINT 严禁驳回
        hard_prop = next(p for p in sess.step2.pile_a_proposals if p.severity == "HARD_CONSTRAINT")
        with self.assertRaises(DeliberationError) as ctx:
            eng.step2_decide_pile_a("s2-test", proposal_id=hard_prop.proposal_id, action="REJECT_TO_BACKLOG")
        self.assertEqual(ctx.exception.code, "ERR_HARD_CONSTRAINT_CANNOT_REJECT")

        # 采纳堆 A 硬红线，驳回体验建议进灵感池
        for p in list(sess.step2.pile_a_proposals):
            act = "ACCEPT" if p.severity == "HARD_CONSTRAINT" else "REJECT_TO_BACKLOG"
            sess = eng.step2_decide_pile_a("s2-test", proposal_id=p.proposal_id, action=act)
        self.assertTrue(any(b.kind == "NORMAL" for b in sess.backlog_ideas))

        # 堆 B 走出口③人类 A/B 选择题
        conf = sess.step2.pile_b_conflicts[0]
        sess = eng.step2_resolve_pile_b("s2-test", conflict_id=conf.conflict_id, preferred_exit="HUMAN_AB_CHOICE")
        self.assertEqual(sess.stage, DeliberationStage.STEP2_HUMAN_CHOICE)
        sess = eng.step2_resolve_pile_b("s2-test", conflict_id=conf.conflict_id, human_choice="A")
        self.assertEqual(sess.step2.pile_b_conflicts[0].status, "RESOLVED")
        self.assertIsNotNone(sess.step2.pile_b_conflicts[0].adr_ref)

        # 2E 合稿验证 Diff 并附 Root Blast Radius
        sess = eng.step2_merge_and_verify("s2-test")
        self.assertEqual(sess.stage, DeliberationStage.STEP2_FROZEN)
        self.assertTrue(len(sess.step2.diff_reviews[-1].blast_radius_summary) > 0)

    # D4: Step 4 机械拦截（How 黑名单 + TBD）与单节点定向补丁修复闭环
    def test_d4_step4_mechanical_guard_and_single_node_patch(self) -> None:
        eng = _make_engine(self._tmp)
        _run_to_frozen_v1(eng, "patch-test")
        sess = eng.get_session("patch-test")
        # 人为向 SYS-001 注入禁止实现词 "Godot" 与占位词 "TBD"，触发 4A 拦截
        sess.step3.system_fills["SYS-001"].core_rules = "使用 Godot SceneTree 实现 TBD"
        sess.step3.system_fills["SYS-001"].system_deliverable.business_rules.append("使用 Godot CharacterBody2D 驱动")
        from deliberation.step3_tree_fill import tree_reduce

        assert sess.boundary and sess.step2.frozen_skeleton
        tree_reduce(sess.boundary, sess.step2.frozen_skeleton, sess.step3)
        eng.store.save_session(sess)

        sess, bad_report = eng.step4_run_audit("patch-test")
        self.assertFalse(bad_report.passed)
        codes = {i.code for i in bad_report.issues}
        self.assertIn("HOW_BLACKLIST_HIT", codes)
        self.assertIn("PLACEHOLDER_WORD_DETECTED", codes)

        # 单节点定向补丁修好，不推倒整篇
        clean_rules = [r for r in sess.step3.system_fills["SYS-001"].system_deliverable.business_rules if "Godot" not in r]
        sess, fixed_report = eng.step4_patch_node(
            "patch-test",
            tree_path="SYSTEMS/SYS-001",
            field_updates={
                "core_rules": "3阶段离散因果印记；每次隐瞒升1档，宵禁验真落胎泉清零锁定",
                "business_rules": clean_rules,
            },
        )
        self.assertTrue(fixed_report.passed)
        self.assertEqual(sess.step4_patch_rounds, 1)

    # D5 & D6: 跨层真实联调 —— 冻结包直接过第二层严格校验器（零告警！）+ Delta RFC v1.0.0 -> v1.1.0 确定性算 Diff
    def test_d5_d6_handoff_strict_layer2_validation_and_delta_rfc(self) -> None:
        eng = _make_engine(self._tmp)
        v1_dir, v1_sha = _run_to_frozen_v1(eng, "xiyou-nverguo")

        # 1. 直接用第二层现网加载器与严格校验门验 v1.0.0 交接包（auxiliary_mode="strict"）
        bundle_v1 = load_handoff_bundle(v1_dir, auxiliary_mode="strict")
        val_v1 = validate_handoff_bundle(bundle_v1, auxiliary_mode="strict")
        self.assertTrue(val_v1.passed)
        self.assertEqual(val_v1.warnings, [])
        self.assertEqual(bundle_v1.manifest.canonical_sha256, v1_sha)

        # 2. 发起 Tier A Delta RFC 局部修改 SYS-002 与 AUD-002 → 签发 v1.1.0
        sess_v2 = eng.submit_delta_rfc(
            DeltaRfcInput(
                request_id="CR-20261203-01",
                project_id="xiyou-nverguo",
                base_spec_version="v1.0.0",
                trigger_source="playtest_feedback",
                delta_tier="TIER_A_LOCAL_TUNING",
                impacted_req_ids=["SYS-002", "AUD-002"],
                problem_statement="试玩显示朝堂疑心值达到 60 时压迫感提示偏晚。",
                requested_delta="将高疑心警示与紧绷音乐轨切入阈值从 60 下调至 50。",
            )
        )
        self.assertEqual(sess_v2.spec_version, "v1.1.0")
        self.assertEqual(sess_v2.stage, DeliberationStage.STEP5_AWAITING_SIGNOFF)

        sess_v2, v2_dir, _ = eng.step5_freeze_handoff("xiyou-nverguo", note="v1.1.0 阈值微调签发")
        self.assertIsNotNone(sess_v2.last_diff_summary)
        diff = sess_v2.last_diff_summary or {}
        self.assertFalse(diff["global_constraints_changed"])
        mod_ids = sorted(m["req_id"] for m in diff["changes"]["modified_ids"])
        self.assertEqual(mod_ids, ["AUD-002", "SYS-002"])
        self.assertIn("SYS-001", diff["changes"]["unchanged_ids"])

        # 3. 用第二层严格校验门直接验证 v1.1.0 升版包
        bundle_v2 = load_handoff_bundle(v2_dir, auxiliary_mode="strict")
        val_v2 = validate_handoff_bundle(bundle_v2, auxiliary_mode="strict", force_new_project=True)
        self.assertTrue(val_v2.passed)
        self.assertEqual(val_v2.warnings, [])
        self.assertIsNotNone(bundle_v2.diff_summary)

    # D7: HTTP 服务与静态页面端到端冒烟
    def test_d7_http_server_smoke(self) -> None:
        eng = _make_engine(self._tmp)
        srv = DeliberationHTTPServer(("127.0.0.1", 0), eng, REPO_ROOT / "deliberation_frontend")
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as r:
                html = r.read().decode("utf-8")
                self.assertEqual(r.status, 200)
                self.assertIn("游戏策划牌桌", html)
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/meta", timeout=5) as r:
                meta = json.loads(r.read().decode("utf-8"))
                self.assertEqual(meta["mode"], "mock")
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/projects",
                data=json.dumps({"project_id": "http-demo", "seed_idea": "雨夜旧书店记忆解谜"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as r:
                body = json.loads(r.read().decode("utf-8"))
                self.assertEqual(body["session"]["project_id"], "http-demo")
                self.assertEqual(body["session"]["stage"], "STEP1_CARD_PICK")
        finally:
            srv.shutdown()
            srv.server_close()

    # D8: 40 视角 8 维度分层去重抽卡 + 双维度多轮筛选跨轮次卡槽融合 + Agent 热插拔配置持久化
    def test_d8_multi_round_sieve_tray_fusion_and_agent_hotplug(self) -> None:
        eng = _make_engine(self._tmp)
        self.assertEqual(len(eng.pillar_angle_decks), 4)
        self.assertEqual(len(eng.regular_angles), 120)
        self.assertEqual(len(eng.wildcard_angles), 72)

        # 1. 创建自然语言项目（含美术+玩法词，自动识别双维度）
        sess = eng.create_project(
            Step0FormInput(
                raw_paragraph="想做一款水墨光影 2D 策略解谜游戏《墨影折城》，靠玩法机制与水墨美术营造独特体验。",
            )
        )
        pid = sess.project_id
        assert sess.boundary is not None
        self.assertEqual(len(sess.boundary.lead_pillars), 2)
        p1, p2 = sess.boundary.lead_pillars[0], sess.boundary.lead_pillars[1]

        # 验证第 1 批 6 张牌横跨至少 5 个不同游戏设计维度
        r1_cards = sess.pillar_states[0].cards
        r1_dims = {c.dimension for c in r1_cards if c.dimension}
        self.assertGreaterEqual(len(r1_dims), 5)
        r1_angles = {c.angle_id for c in r1_cards}

        # 2. 顺序护栏：未完成维度 1 定调前，禁止跳到维度 2
        with self.assertRaises(DeliberationError) as ctx_order:
            eng.step1_switch_pillar(pid, pillar=p2)
        self.assertEqual(ctx_order.exception.code, "ERR_STEP1_PILLAR_LOCKED_ORDER")

        # 3. 在维度 1 内随机多轮 Roll：R1 收入 1 张 GREEN 卡进融合区 -> 随机 Roll 第 2 批（零重复视角！）-> R2 再收 1 张 GREEN 卡进融合区
        r1_green = next(c for c in r1_cards if c.feasibility == "GREEN" and not c.destroyed_by_guard)
        sess = eng.step1_tray_add(pid, card_id=r1_green.card_id, deal_next=False)
        sess = eng.step1_reroll(pid)
        r2_cards = sess.pillar_states[0].cards
        r2_angles = {c.angle_id for c in r2_cards}
        self.assertEqual(r1_angles & r2_angles, set())
        r2_green = next(c for c in r2_cards if c.feasibility == "GREEN" and not c.destroyed_by_guard)
        sess = eng.step1_tray_add(pid, card_id=r2_green.card_id, deal_next=False)
        self.assertEqual(len(sess.pillar_states[0].tray_cards), 2)

        # 4. 在维度 1 融合区对跨 Roll 的 2 张卡做融合检验，锁定维度 1 → 自动推进到维度 2 且天然承接维度 1 选项！
        p1_combo = [r1_green.card_id, r2_green.card_id]
        sess, fuse1 = eng.step1_tray_fuse(pid, card_ids=p1_combo)
        self.assertEqual(fuse1.overall, "COMPATIBLE")
        self.assertEqual(len(fuse1.pair_results), 1)

        sess = eng.step1_tray_commit(pid, card_ids=p1_combo)
        self.assertEqual(sess.stage, DeliberationStage.STEP1_CARD_PICK)
        self.assertEqual(sess.active_pillar_index, 1)
        self.assertTrue(sess.pillar_states[0].locked)
        self.assertEqual(len(sess.pillar_states[0].locked_cards), 2)
        self.assertEqual(sess.pillar_states[1].pillar, p2)
        self.assertEqual(len(sess.pillar_states[1].tray_cards), 0)
        # 维度 2 新抽的卡已天然承接维度 1 的已锁定卡片，且已看视角独立从本维首轮计起
        p2_cards = sess.pillar_states[1].cards
        self.assertEqual(len(sess.pillar_states[1].seen_angle_ids), len(p2_cards))
        self.assertTrue(any(r1_green.title in c.pitch for c in p2_cards))

        # 5. 验证维度 2 可以解锁回退维度 1 再重新锁定进入维度 2
        sess = eng.step1_unlock_pillar(pid, target_index=0)
        self.assertEqual(sess.active_pillar_index, 0)
        self.assertFalse(sess.pillar_states[0].locked)
        self.assertEqual(len(sess.pillar_states[0].tray_cards), 2)
        sess = eng.step1_tray_commit(pid, card_ids=p1_combo)
        self.assertEqual(sess.active_pillar_index, 1)

        # 6. 在维度 2 内跨 Roll 挑 2 张卡进入融合区融合并锁定 → 自动进入 Step 2 方案评审
        p2_r1_green = next(c for c in sess.pillar_states[1].cards if c.feasibility == "GREEN" and not c.destroyed_by_guard)
        sess = eng.step1_tray_add(pid, card_id=p2_r1_green.card_id, deal_next=True)
        p2_r2_green = next(c for c in sess.pillar_states[1].cards if c.feasibility == "GREEN" and not c.destroyed_by_guard)
        sess = eng.step1_tray_add(pid, card_id=p2_r2_green.card_id, deal_next=False)
        p2_combo = [p2_r1_green.card_id, p2_r2_green.card_id]
        sess, fuse2 = eng.step1_tray_fuse(pid, card_ids=p2_combo)
        self.assertEqual(fuse2.overall, "COMPATIBLE")
        sess = eng.step1_tray_commit(pid, card_ids=p2_combo)
        self.assertEqual(sess.stage, DeliberationStage.STEP2_SKELETON_REVIEW)
        self.assertEqual(len(sess.pillar_states), 2)
        self.assertTrue(all(ps.locked for ps in sess.pillar_states))

        # 5. 测试 Agent 热插拔配置接口（零重启即时切换模型、密钥脱敏、本地持久化）
        snap0 = eng.get_agent_settings()
        self.assertTrue(snap0["force_mock"])
        self.assertGreaterEqual(len(snap0["agents"]), 15)
        self.assertEqual(snap0["mode"], "mock")

        # 本引擎以 force_mock=True 构造（等价 CLI --mock 硬约束）：请求切 live 必须被拒绝，
        # 但不得抛异常——保持 mock、返回快照并显式回传冲突提示，且不污染磁盘偏好。
        snap1 = eng.update_agent_settings(
            {
                "force_mock": False,
                "agents": [
                    {
                        "key": "lead_designer",
                        "adapter": "api",
                        "provider": "anthropic",
                        "model": "claude-sonnet-4-20250514",
                        "api_base": "https://api.example.test/v1",
                        "api_key": "sk-secret-test-key",
                    },
                    {
                        "key": "card_pool:0",
                        "adapter": "api",
                        "provider": "openai",
                        "model": "gpt-4.1",
                    },
                ],
            }
        )
        # 硬约束下模式不得被翻成 live；冲突必须显式可见，而不是静默成功。
        self.assertTrue(snap1["force_mock"])
        self.assertEqual(snap1["mode"], "mock")
        notice = snap1.get("mode_notice") or snap1.get("mode_error") or {}
        self.assertEqual(notice.get("error_code"), "ERR_MODEL_POOL_MODE_CONFLICT")
        self.assertEqual(notice["details"]["requested"], "live")
        self.assertEqual(notice["details"]["applied"], "mock")
        # 磁盘偏好不被 --mock 进程顺手污染成 mock（保持原 live 偏好）。
        persisted = json.loads((self._tmp / ".deliberation" / "_runtime_settings.json").read_text(encoding="utf-8"))
        self.assertFalse(persisted["force_mock"])
        self.assertEqual(persisted["pool_mode"], "live")
        # 单个 Agent 的底座/模型热插拔仍然生效，只是运行模式保持 mock。
        lead_item = next(a for a in snap1["agents"] if a["key"] == "lead_designer")
        self.assertEqual(lead_item["model"], "claude-sonnet-4-20250514")
        self.assertEqual(lead_item["adapter"], "api")
        self.assertTrue(lead_item["has_api_key"])
        self.assertNotIn("api_key", lead_item)
        self.assertEqual(lead_item["effective_mode"], "mock")
        self.assertEqual(eng.registry.get("lead_designer").model, "claude-sonnet-4-20250514")
        self.assertEqual(eng.registry.card_pool()[0].model, "gpt-4.1")
        self.assertEqual(eng.registry.get("lead_designer").mode, "mock")

        # 切回 Mock 并确认持久化文件落盘成功
        snap2 = eng.update_agent_settings({"force_mock": True})
        self.assertTrue(snap2["force_mock"])
        self.assertIsNone(snap2.get("mode_notice"))
        self.assertTrue((self._tmp / ".deliberation" / "_runtime_settings.json").exists())
        persisted2 = json.loads((self._tmp / ".deliberation" / "_runtime_settings.json").read_text(encoding="utf-8"))
        self.assertTrue(persisted2["force_mock"])
        self.assertEqual(persisted2["pool_mode"], "mock")
        self.assertIn("local_env", snap2)
        self.assertIn("clis", snap2["local_env"])

        # 6. 验证 CLI 命令构建、JSON 健壮提取、Gemini 原生协议构建与连接测试接口
        from deliberation.adapters.api_adapter import ApiRuntimeAdapter
        from deliberation.adapters.cli_adapter import CliRuntimeAdapter, extract_json_object

        g_cmd = CliRuntimeAdapter("test", runtime="gemini-cli", model="gemini-2.5-flash")._build_command("gemini.cmd")
        self.assertEqual(g_cmd, ["gemini.cmd", "-m", "gemini-2.5-flash", "-p", "", "-o", "text"])
        c_cmd = CliRuntimeAdapter("test", runtime="claude-cli", model="claude-sonnet-4-20250514")._build_command("claude.cmd")
        self.assertEqual(c_cmd, ["claude.cmd", "-p", "--output-format", "text", "--no-session-persistence", "--model", "claude-sonnet-4-20250514"])
        x_cmd = CliRuntimeAdapter("test", runtime="codex-cli", model="o3-mini")._build_command("codex.exe", codex_out_file=Path("out.txt"))
        self.assertEqual(x_cmd, ["codex.exe", "exec", "--ephemeral", "-s", "read-only", "-o", "out.txt", "-m", "o3-mini", "-"])

        self.assertEqual(extract_json_object('notice line\n```json\n{"ping":"ok"}\n```'), {"ping": "ok"})
        self.assertEqual(extract_json_object('prefix {"a": 1, "b": {"c": 2}} suffix'), {"a": 1, "b": {"c": 2}})

        g_req, g_proto = ApiRuntimeAdapter("t", provider="google", model="gemini-2.5-flash", api_key="k")._build_http_request("k", "ping", "sys", {"x": 1})
        self.assertEqual(g_proto, "google_native")
        self.assertIn("generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent", g_req.full_url)

        a_req, a_proto = ApiRuntimeAdapter("t", provider="anthropic", model="claude-sonnet-4-20250514", api_key="k")._build_http_request("k", "ping", "sys", {"x": 1})
        self.assertEqual(a_proto, "anthropic_native")
        self.assertIn("api.anthropic.com/v1/messages", a_req.full_url)

        m_adp = ApiRuntimeAdapter("t", provider="magpie", model="workbuddy/deepseek-v4.1-flash")
        self.assertTrue(m_adp.has_api_key())
        self.assertEqual(m_adp._resolve_api_key(), "magpie")
        m_req, m_proto = m_adp._build_http_request("magpie", "ping", "sys", {"x": 1})
        self.assertEqual(m_proto, "openai_compat")
        self.assertEqual(m_req.full_url, "http://127.0.0.1:3425/v1/chat/completions")

        from se_llm.http_client import HttpLlmClient, extract_usage_and_cost

        mw = HttpLlmClient(provider="magpie", model="workbuddy/hy4flash-free")
        self.assertEqual(mw.resolve_api_key(), "magpie")
        mw_req, mw_proto = mw.build_request("magpie", "sys", "usr")
        self.assertEqual(mw_proto, "openai_compat")
        self.assertEqual(mw_req.full_url, "http://127.0.0.1:3425/v1/chat/completions")
        _, _, free_cost = extract_usage_and_cost({"usage": {"prompt_tokens": 1000, "completion_tokens": 500}}, "openai_compat", "workbuddy/hy4flash-free")
        self.assertEqual(free_cost, 0.0)

        mock_ping = eng.test_agent_connection({"adapter": "mock", "model": "mock-v2.1"})
        self.assertTrue(mock_ping["ok"])
        no_key_ping = eng.test_agent_connection({"adapter": "api", "provider": "google", "model": "gemini-2.5-flash", "api_key_env": "NON_EXISTENT_TEST_KEY_999"})
        self.assertFalse(no_key_ping["ok"])
        self.assertIn("未配置 API 密钥", no_key_ping["error_message"])

        # 7. 验证第一层推荐倾向字段，并确认 L1 与 L2 已完全解耦（不默认导入编排器生产 WorkerRegistry）
        for item in snap2["agents"]:
            self.assertTrue(item["recommended_trait"])
            self.assertGreaterEqual(len(item["recommended_models"]), 2)
        self.assertIsNone(eng._orch_registry)

    # D9: 显式 --mock 硬约束在 HTTP 面上的表现（200 + 保持 mock + 显式冲突提示）
    def test_d9_explicit_mock_is_hard_constraint_over_http(self) -> None:
        eng = _make_engine(self._tmp)  # force_mock=True 等价 CLI --mock
        srv = DeliberationHTTPServer(("127.0.0.1", 0), eng, REPO_ROOT / "deliberation_frontend")
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/settings/agents",
                data=json.dumps(
                    {
                        "force_mock": False,
                        "pool_mode": "live",
                        "agents": [{"key": "lead_designer", "adapter": "api", "provider": "openai", "model": "gpt-4.1"}],
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            # 硬约束下切 live 不是错误请求：必须返回 200 而不是 4xx/5xx。
            with urllib.request.urlopen(req, timeout=5) as r:
                self.assertEqual(r.status, 200)
                body = json.loads(r.read().decode("utf-8"))
            self.assertTrue(body["force_mock"], body)
            self.assertEqual(body["mode"], "mock", body)
            self.assertEqual(body["effective_mode"], "mock", body)
            notice = body.get("mode_notice") or body.get("mode_error") or {}
            self.assertEqual(notice.get("error_code"), "ERR_MODEL_POOL_MODE_CONFLICT", body)
            # 引擎实际运行态同样是 mock，而不是只改快照文案。
            self.assertTrue(eng.is_mock_mode())
            self.assertEqual(eng.registry.get("lead_designer").mode, "mock")
            self.assertEqual(eng.registry.get("lead_designer").model, "gpt-4.1")
        finally:
            srv.shutdown()
            srv.server_close()

    # D10: 非 --mock 进程（force_mock=False 构造）仍可正常切换模式并落盘
    def test_d10_non_locked_engine_can_switch_mode(self) -> None:
        cfg = load_runtime_config(REPO_ROOT / "deliberation_runtime.yaml", REPO_ROOT)
        cfg["state_root"] = str(self._tmp / ".deliberation_live")
        cfg["memory_root"] = str(self._tmp / ".deliberation_live" / "memory")
        cfg["handoff_root"] = str(self._tmp / "handoff_live")
        eng = DeliberationEngine(cfg, base_dir=REPO_ROOT, force_mock=False)
        self.assertFalse(eng.is_mock_mode())
        self.assertEqual(eng.get_agent_settings()["mode"], "live")

        snap = eng.update_agent_settings({"force_mock": True})
        self.assertTrue(snap["force_mock"])
        self.assertEqual(snap["mode"], "mock")
        self.assertIsNone(snap.get("mode_notice"))
        self.assertTrue(eng.is_mock_mode())

        back = eng.update_agent_settings({"force_mock": False})
        self.assertFalse(back["force_mock"])
        self.assertEqual(back["mode"], "live")
        self.assertEqual(back["effective_mode"], "live")
        self.assertFalse(eng.is_mock_mode())


if __name__ == "__main__":
    unittest.main()
