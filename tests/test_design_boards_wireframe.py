from __future__ import annotations

import re
import shutil
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace

from deliberation.design_boards import build_design_boards
from deliberation.engine import DeliberationEngine
from deliberation.runtime_config import load_runtime_config
from deliberation.schemas import (
    DeliverableDraft,
    GameTreeSkeleton,
    RootLocks,
    Step0FormInput,
    SymbolEventSkeleton,
    SymbolRegistry,
    SymbolStateSkeleton,
    SystemNodeFill,
    SystemSkeletonNode,
    WorldRegionNode,
    WorldSceneFill,
    WorldSceneLeaf,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
_RAW_ID_RE = re.compile(r"\b(?:ST|EVT|IN)_[A-Z0-9_]+\b|\b(?:GDD|SYS|RGN|SCN)-[A-Za-z0-9_-]+\b")


def _make_engine(tmp_dir: Path) -> DeliberationEngine:
    cfg = load_runtime_config(REPO_ROOT / "deliberation_runtime.yaml", REPO_ROOT)
    cfg["state_root"] = str(tmp_dir / ".deliberation")
    cfg["memory_root"] = str(tmp_dir / ".deliberation" / "memory")
    cfg["handoff_root"] = str(tmp_dir / "handoff")
    return DeliberationEngine(cfg, base_dir=REPO_ROOT, force_mock=True)


def _sample_skeleton() -> GameTreeSkeleton:
    return GameTreeSkeleton(
        version="v1",
        milestone_scope="vertical_slice_act1",
        core_loop_overview="观察 ST_ALERT 前摇 → 按下 IN_PARRY 弹反 → 触发 EVT_SEAL_STAMP 落印 → 结算并重开",
        root=RootLocks(
            commercial_positioning="快节奏水墨押运解谜",
            ten_sec_store_pitch="在雨夜旧渡口护送灯船，靠看准前摇弹反破局，一局三分钟见胜负。",
            core_experience_promise="每一次落印都清晰可预期，赢在判断、输也明白错在哪一步。",
        ),
        symbol_registry=SymbolRegistry(
            states=[
                SymbolStateSkeleton(id="ST_PLAYER_HP", value_type="int", owner_sys="SYS-001", meaning="生命值；归零失败"),
                SymbolStateSkeleton(id="ST_SEAL_COUNT", value_type="int", owner_sys="SYS-001", meaning="朱章数；集满三枚过关"),
                SymbolStateSkeleton(id="ST_RUN_TIMER", value_type="float", owner_sys="SYS-002", meaning="倒计时；超时合围"),
                SymbolStateSkeleton(id="ST_ALERT_LEVEL", value_type="int", owner_sys="SYS-002", meaning="警讯值；过高招来箭雨"),
            ],
            events=[
                SymbolEventSkeleton(id="EVT_SEAL_STAMP", owner_sys="SYS-001", meaning="落印完成"),
            ],
            inputs=[],
        ),
        systems=[
            SystemSkeletonNode(
                sys_id="SYS-001",
                tree_path="SYSTEMS/SYS-001",
                gdd_id="GDD-M01",
                title="前摇弹反",
                pillar_origin="gameplay",
                priority="P0",
                focus_tier="ANCHOR",
                onboarding_phase="first_5min",
            ),
            SystemSkeletonNode(
                sys_id="SYS-002",
                tree_path="SYSTEMS/SYS-002",
                gdd_id="GDD-M02",
                title="光影押运",
                pillar_origin="gameplay",
                priority="P1",
                focus_tier="FLOW",
                onboarding_phase="early",
            ),
            SystemSkeletonNode(
                sys_id="SYS-003",
                tree_path="SYSTEMS/SYS-003",
                gdd_id="GDD-M03",
                title="败局复盘",
                pillar_origin="narrative",
                priority="P2",
                focus_tier="UTILITY",
                onboarding_phase="mid",
            ),
        ],
        world_regions=[
            WorldRegionNode(
                region_id="RGN-01",
                tree_path="WORLD/RGN-01",
                title="雨夜渡口",
                region_bgm_summary="低音古琴与细雨白噪",
                leaves=[
                    WorldSceneLeaf(
                        scene_id="SCN-01-01",
                        tree_path="WORLD/RGN-01/SCN-01-01",
                        title="栈桥登船",
                        needs={"system": True, "narrative": True, "art": True, "audio": True},
                        delta_brief="首次演示前摇与落印",
                    ),
                    WorldSceneLeaf(
                        scene_id="SCN-01-02",
                        tree_path="WORLD/RGN-01/SCN-01-02",
                        title="孤灯回廊",
                        needs={"system": True, "narrative": False, "art": True, "audio": True},
                        delta_brief="双灯切换测试",
                    ),
                ],
            ),
            WorldRegionNode(
                region_id="RGN-02",
                tree_path="WORLD/RGN-02",
                title="暗河闸门",
                shared_kit_summary="石桥拱门与水面倒影组件",
                leaves=[
                    WorldSceneLeaf(
                        scene_id="SCN-02-01",
                        tree_path="WORLD/RGN-02/SCN-02-01",
                        title="闸口对决",
                        needs={"system": True, "narrative": True, "art": True, "audio": False},
                        delta_brief="三连前摇压轴考题",
                    ),
                ],
            ),
        ],
    )


def _strip_svg_visible_text(svg: str) -> str:
    root = ET.fromstring(svg)
    return " ".join(t.strip() for t in root.itertext() if t and t.strip())


class TestDesignBoardsWireframe(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="delib_wireframe_"))

    def tearDown(self) -> None:
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _assert_contracts(self, boards) -> None:
        self.assertEqual([b["id"] for b in boards], ["concept", "screen", "flow"])
        for b in boards:
            self.assertEqual(set(b.keys()), {"id", "title", "subtitle", "width", "height", "svg"})
            self.assertIn("白板设计图", b["title"])
            self.assertGreater(len(b["svg"]), 1500)
            root = ET.fromstring(b["svg"])
            self.assertTrue(root.tag.endswith("svg"))
        self.assertIn("一句话说清", boards[0]["svg"])
        self.assertIn("白板", boards[1]["svg"])
        self.assertIn("白板", boards[2]["svg"])

    def test_step1_fallback_flowchart_and_target_hours_badge(self) -> None:
        eng = _make_engine(self._tmp)
        sess = eng.create_project(
            Step0FormInput(
                project_id="wf-step1",
                seed_idea="雨夜旧书店记忆解谜，靠拼接旧票据还原往事",
                lead_pillars=["narrative"],
                ideation_mode="diverge",
                target_dev_hours=16.0,
            )
        )
        boards = build_design_boards(sess)
        self._assert_contracts(boards)

        concept, screen, flow = boards[0]["svg"], boards[1]["svg"], boards[2]["svg"]
        self.assertIn("规定工期 · 16 小时", concept)
        self.assertIn("白板上的硬规矩", concept)
        self.assertIn("marker-end=", concept)
        self.assertIn("<path", concept)

        # 16:9 bezel & leader-line callouts in screen board
        self.assertIn("16:9", screen)
        self.assertIn("顶栏状态 HUD", screen)
        self.assertIn("核心判定与安全区", screen)
        self.assertIn("底部主操作区", screen)
        self.assertIn("短句对白与目标提示", screen)
        self.assertIn("关键判定 / 时机条", screen)
        self.assertIn("marker-end=", screen)

        # Step 1 convergence flowchart in flow board
        self.assertIn("融合定调枢纽", flow)
        self.assertIn("Step 2 · 骨架评审", flow)
        self.assertIn("再来一局", flow)
        self.assertIn("<path", flow)

    def test_step2_skeleton_wireframe_hides_raw_tokens(self) -> None:
        skel = _sample_skeleton()
        sess = SimpleNamespace(
            stage="STEP2_FROZEN",
            boundary=SimpleNamespace(
                seed_idea="雨夜渡口护送灯船",
                scope_tier="indie_stylized_2d",
                target_dev_hours=24.5,
            ),
            pillar_states=[],
            step2=SimpleNamespace(frozen_skeleton=skel, current_skeleton=skel),
            step3=None,
            human_notes=[],
        )
        boards = build_design_boards(sess)
        self._assert_contracts(boards)

        concept, screen, flow = boards[0]["svg"], boards[1]["svg"], boards[2]["svg"]
        self.assertIn("规定工期 · 24.5 小时", concept)
        self.assertIn("模块重心分层", concept)
        self.assertIn("★重点 1", concept)
        self.assertIn("首 5 分钟", concept)

        # Screen board pulls humanized HUD metrics without raw ST_*/EVT_* codes
        self.assertIn("生命值", screen)
        self.assertIn("朱章数", screen)
        self.assertIn("倒计时", screen)
        self.assertIn("警讯值", screen)

        # Flow board renders swimlanes, curved transition paths, and exit nodes
        self.assertIn("区域 1 · 雨夜渡口", flow)
        self.assertIn("区域 2 · 暗河闸门", flow)
        self.assertIn("栈桥登船", flow)
        self.assertIn("闸口对决", flow)
        self.assertIn("通关 / 胜出出口", flow)
        self.assertIn("失败 / 复盘重来", flow)
        self.assertIn("再来一局", flow)

        for b in boards:
            visible = _strip_svg_visible_text(b["svg"])
            self.assertIsNone(_RAW_ID_RE.search(visible), f"Board {b['id']} leaked raw token in: {visible}")

    def test_step3_copy_beats_and_win_fail_exits_plus_adversarial_escaping(self) -> None:
        skel = _sample_skeleton()
        skel.systems[0].title = "前摇弹反 <A&B> \"测试\""
        skel.world_regions[0].title = "雨夜渡口 & <雾港>"
        copy_draft = DeliverableDraft(
            req_id="NAR-COPY-01",
            discipline="narrative",
            tree_path="WORLD/RGN-01/SCN-01-01",
            title="首屏文案",
            linked_gdd_ref="GDD-M01",
            deliverable_spec=(
                "【场景标题】栈桥 <雨夜> & 孤灯\n"
                "【角色对白】\n"
                "- 船夫：“别慌，看准红光再落印 & 别回头！”\n"
                "【界面与提示文案】\n"
                "- 目标：点亮三盏渡口灯 <快>\n"
            ),
        )
        sf = SystemNodeFill(
            sys_id="SYS-001",
            tree_path="SYSTEMS/SYS-001",
            gdd_id="GDD-M01",
            anchor_heading="弹反",
            entry_trigger="敌方亮前摇",
            core_rules="看准窗口按键",
            win_exit="三枚朱章落齐，渡口天亮 <胜> & 解锁新航线",
            fail_exit="生命值归零，明示误判时机 <败> & 支持重开",
            experience_intent="紧张清爽",
            acceptance_oracle="可判定",
            system_deliverable=DeliverableDraft(
                req_id="SYS-001-D",
                discipline="system",
                tree_path="SYSTEMS/SYS-001",
                title="核心弹反规则",
                linked_gdd_ref="GDD-M01",
            ),
        )
        wf = WorldSceneFill(
            scene_id="SCN-01-01",
            tree_path="WORLD/RGN-01/SCN-01-01",
            emotion_beats=["雨势渐紧，灯影晃动 <压迫> & 心跳加快"],
            deliverables=[copy_draft],
        )
        note_text = "把主角改成\"沉默铁匠\" <注意> & 开场留白"
        sess = SimpleNamespace(
            stage="STEP3_FILLED",
            boundary=SimpleNamespace(
                seed_idea="雨夜渡口护送灯船",
                scope_tier="micro_2d",
                target_dev_hours=12,
            ),
            pillar_states=[],
            step2=SimpleNamespace(frozen_skeleton=skel, current_skeleton=skel),
            step3=SimpleNamespace(
                reduced_requirements={"narrative": {"stage_deliverables": [copy_draft.model_dump()]}},
                world_fills={"SCN-01-01": wf},
                system_fills={"SYS-001": sf},
            ),
            human_notes=[
                SimpleNamespace(note_id="NOTE-1", text=note_text, status="OPEN", applied_in=""),
            ],
        )
        boards = build_design_boards(sess)
        self._assert_contracts(boards)

        # Every board contains the escaped sticky note text
        for b in boards:
            svg = b["svg"]
            self.assertIn("沉默铁匠", svg)
            self.assertIn("&lt;注意&gt;", svg)
            self.assertIn("&amp;", svg)
            self.assertNotIn("<注意>", svg)

        # Step 3 copywriting and exits are rendered cleanly
        self.assertIn("别慌", boards[1]["svg"])
        self.assertIn("点亮三盏渡口灯", boards[1]["svg"])
        self.assertIn("三枚朱章落齐", boards[2]["svg"])
        self.assertIn("生命值归零", boards[2]["svg"])
        self.assertIn("雨势渐紧", boards[2]["svg"])

        # Removing note removes it from all 3 boards
        sess.human_notes = []
        boards_after = build_design_boards(sess)
        self._assert_contracts(boards_after)
        for b in boards_after:
            self.assertNotIn("沉默铁匠", b["svg"])


if __name__ == "__main__":
    unittest.main()
