"""Batch 5 · L1 极简模式（micro_2d）真正激活与防需求膨胀回归测试。

覆盖：
1. Step 0 自动识别极简种子 / 显式 micro_2d，且不再硬塞「博弈代价曲线」open slot；
2. 普通游戏种子与既有默认档位 100% 保持 indie_stylized_2d（零回归）；
3. micro_2d 下 Step 1 / Step 2 / Step 3 生成提示词与骨架/文案校验包含极简豁免；
4. 全仓 deliberation/ 零跨层导入。
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path
from typing import Any, Dict, List

from deliberation.adapters.base import AdapterRegistry, AdapterResponse
from deliberation.adapters.mock_adapter import MockRuntimeAdapter
from deliberation.plain_language import (
    MICRO_2D_COPYWRITING_RULE,
    MICRO_2D_IDEATION_EXEMPTION_RULE,
    MICRO_2D_SCOPE_GUARD_RULE,
    MICRO_2D_SKELETON_RULE,
)
from deliberation.schemas import (
    AngleCard,
    DeliverableDraft,
    GameTreeSkeleton,
    RootLocks,
    Step0Boundary,
    Step0FormInput,
    Step3State,
    SymbolEventSkeleton,
    SymbolInputSkeleton,
    SymbolRegistry,
    SymbolStateSkeleton,
    SystemNodeFill,
    SystemSkeletonNode,
    WorldRegionNode,
    WorldSceneFill,
    WorldSceneLeaf,
)
from deliberation.step0_boundary import (
    MICRO_2D_OPEN_SLOTS,
    detect_micro_2d_scope,
    micro_2d_boundary_hint,
    run_step0_boundary,
)
from deliberation.step1_ideation import draw_and_screen_pillar_cards
from deliberation.step2_skeleton import (
    _build_merge_rewrite_prompt,
    _review_instruction,
    _sanitize_skeleton_dict,
    draft_skeleton_and_run_roundtable,
)
from deliberation.step3_tree_fill import generate_copywriting_pack

REPO_ROOT = Path(__file__).resolve().parents[1]


class _RecordingAdapter:
    """记录调用 prompt/payload 的薄包装。"""

    def __init__(self, inner: Any, *, mode: str = "mock") -> None:
        self.inner = inner
        self.mode = mode
        self.role = getattr(inner, "role", "recording")
        self.provider = getattr(inner, "provider", "mock")
        self.model = getattr(inner, "model", "recording")
        self.calls: List[Dict[str, Any]] = []

    def invoke(
        self,
        task_kind: str,
        system_prompt: str,
        user_payload: Dict[str, Any],
        **kwargs: Any,
    ) -> AdapterResponse:
        self.calls.append({"kind": task_kind, "prompt": system_prompt, "payload": user_payload})
        return self.inner.invoke(task_kind, system_prompt, user_payload, **kwargs)


class _StubCopyAdapter:
    """Step 3 文案桩：可返回空角色名册、空对白，仅极简 HUD 文案。"""

    mode = "mock"
    role = "specialist:narrative"
    provider = "stub"
    model = "stub-narrative"

    def __init__(self, payload: Dict[str, Any]) -> None:
        self.payload = payload
        self.calls: List[Dict[str, Any]] = []

    def invoke(
        self,
        task_kind: str,
        system_prompt: str,
        user_payload: Dict[str, Any],
        **kwargs: Any,
    ) -> AdapterResponse:
        self.calls.append({"kind": task_kind, "prompt": system_prompt, "payload": user_payload})
        return AdapterResponse(ok=True, payload=self.payload, provider=self.provider, model=self.model)


def _make_recording_registry(*, mode: str = "mock") -> tuple[AdapterRegistry, List[_RecordingAdapter]]:
    reg = AdapterRegistry({}, force_mock=True)
    rec_lead = _RecordingAdapter(MockRuntimeAdapter("lead_designer"), mode="mock")
    rec_judge = _RecordingAdapter(MockRuntimeAdapter("feasibility_and_fusion_judge"), mode="mock")
    rec_pool = [
        _RecordingAdapter(MockRuntimeAdapter(f"card_pool:{i}", provider="mock", model=f"m{i}"), mode=mode)
        for i in range(3)
    ]
    reg._adapters["lead_designer"] = rec_lead  # type: ignore[assignment]
    reg._adapters["feasibility_and_fusion_judge"] = rec_judge  # type: ignore[assignment]
    reg._card_pool = rec_pool  # type: ignore[assignment]
    return reg, [rec_lead, rec_judge, *rec_pool]


def _make_angles() -> tuple[List[AngleCard], List[AngleCard]]:
    regular = [
        AngleCard(angle_id=f"ANG-{i:02d}", dimension=f"维度{i}", name=f"视角{i}", prompt_hint=f"提示{i}")
        for i in range(1, 7)
    ]
    wild = [AngleCard(angle_id="WLD-01", dimension="野生维度", name="反常规", prompt_hint="反常规", is_wildcard=True)]
    return regular, wild


def _make_boundary(scope_tier: str, seed: str = "点击变色极简小游戏，不要额外扩展") -> Step0Boundary:
    return Step0Boundary(
        project_id="micro-proj" if scope_tier == "micro_2d" else "normal-proj",
        input_mode="form",
        seed_idea=seed,
        scope_tier=scope_tier,  # type: ignore[arg-type]
        lead_pillars=["gameplay"],
        derived_pillars=["narrative", "art", "audio"],
        narrative_weight_tier="LORE_LIGHT_ATMOSPHERE",
        ideation_mode="diverge",
    )


def _make_minimal_skeleton() -> GameTreeSkeleton:
    return GameTreeSkeleton(
        root=RootLocks(
            commercial_positioning="极简 2D 最小可玩原型（点击变色）",
            ten_sec_store_pitch="点击方块切换颜色，即时看到反馈。",
            core_experience_promise="单点点击、颜色变化与简短状态提示。",
        ),
        core_loop_overview="点击方块切换颜色并刷新状态提示，达成目标即通关。",
        symbol_registry=SymbolRegistry(
            states=[SymbolStateSkeleton(id="ST_COLOR", value_type="string", owner_sys="SYS-001", meaning="当前颜色")],
            events=[SymbolEventSkeleton(id="EVT_CHANGE", owner_sys="SYS-001", meaning="颜色变化")],
            inputs=[SymbolInputSkeleton(id="IN_CLICK", owner_sys="SYS-001", description="点击")],
        ),
        systems=[
            SystemSkeletonNode(
                sys_id="SYS-001",
                tree_path="SYSTEMS/SYS-001",
                gdd_id="GDD-M01",
                title="点击变色",
                pillar_origin="gameplay",
                needs_common_ui_art=False,
                needs_common_sfx=False,
            )
        ],
        world_regions=[
            WorldRegionNode(
                region_id="R1",
                tree_path="WORLD/R1",
                title="主屏",
                leaves=[
                    WorldSceneLeaf(
                        scene_id="S01",
                        tree_path="WORLD/R1/S01",
                        title="点击变色",
                        linked_gdd_refs=["GDD-M01"],
                        needs={"system": True, "narrative": False, "art": True, "audio": False},
                    )
                ],
            )
        ],
    )


def _make_step3_for_copy() -> Step3State:
    sys_fill = SystemNodeFill(
        sys_id="SYS-001",
        tree_path="SYSTEMS/SYS-001",
        gdd_id="GDD-M01",
        anchor_heading="## 点击变色",
        entry_trigger="点击方块",
        core_rules="每次点击切换颜色并更新状态提示。",
        win_exit="达到目标颜色序列。",
        fail_exit="无失败态。",
        experience_intent="单点点击即时反馈。",
        acceptance_oracle="点击后颜色与提示文字立即变化。",
        system_deliverable=DeliverableDraft(
            req_id="SYS-001",
            discipline="system",
            tree_path="SYSTEMS/SYS-001",
            title="点击变色",
            linked_gdd_ref="GDD-M01",
            deliverable_spec="点击方块切换颜色并更新状态提示。",
            acceptance_criteria=["[HARD] 每次点击颜色与提示同步变化。"],
        ),
        common_deliverables=[],
    )
    world_fill = WorldSceneFill(
        scene_id="S01",
        tree_path="WORLD/R1/S01",
        linked_gdd_refs=["GDD-M01"],
        emotion_beats=["起", "承", "转", "合", "收"],
        deliverables=[],
    )
    return Step3State(system_fills={"SYS-001": sys_fill}, world_fills={"S01": world_fill})


class TestMicro2DScope(unittest.TestCase):
    # 1. Step 0 自动识别极简种子 + 显式 micro_2d
    def test_step0_auto_detects_micro_seed_and_explicit_scope(self) -> None:
        reg, _ = _make_recording_registry()
        for scope_in in ("indie_stylized_2d", "micro_2d"):
            boundary = run_step0_boundary(
                Step0FormInput(
                    project_id="micro-click",
                    input_mode="form",
                    seed_idea="点击变色极简小游戏，不要额外扩展",
                    scope_tier=scope_in,  # type: ignore[arg-type]
                ),
                reg,
            )
            self.assertEqual(boundary.scope_tier, "micro_2d")
            self.assertEqual(boundary.open_slots_for_step1, MICRO_2D_OPEN_SLOTS)
            self.assertNotIn("博弈代价曲线", boundary.open_slots_for_step1)
            hint = micro_2d_boundary_hint(boundary.scope_tier)
            self.assertIn("节奏窗口", hint)
            self.assertIn("复杂连击系统", hint)
            self.assertIn("多关卡", hint)
            self.assertIn("音效", hint)
            self.assertIn("对白", hint)

        # 自然语言入口同样自动识别并覆盖 open slots
        nl_boundary = run_step0_boundary(
            Step0FormInput(input_mode="natural_language", raw_paragraph="点击变色极简小游戏。不要额外扩展"),
            reg,
        )
        self.assertEqual(nl_boundary.scope_tier, "micro_2d")
        self.assertEqual(nl_boundary.open_slots_for_step1, MICRO_2D_OPEN_SLOTS)
        self.assertNotIn("博弈代价曲线", nl_boundary.open_slots_for_step1)

        # 显式 micro_2d 搭配普通种子也必须严格尊重
        explicit_boundary = run_step0_boundary(
            Step0FormInput(project_id="explicit-micro", input_mode="form", seed_idea="做一个方块消除游戏", scope_tier="micro_2d"),
            reg,
        )
        self.assertEqual(explicit_boundary.scope_tier, "micro_2d")
        self.assertEqual(explicit_boundary.open_slots_for_step1, MICRO_2D_OPEN_SLOTS)

    # 2. 普通种子/既有夹具默认保持 indie_stylized_2d，不误伤
    def test_normal_seeds_keep_indie_stylized_2d(self) -> None:
        reg, _ = _make_recording_registry()
        for seed in (
            "雨夜旧书店记忆解谜，靠拼接旧票据还原被篡改的往事",
            "1分钟增量小游戏，类似财富磨坊，穷光蛋恶龙，美漫像素风",
            "西游记·女儿国：误饮子母河水的七日朝堂问心局，在冷静国主与保守太师间借礼法破局",
        ):
            boundary = run_step0_boundary(
                Step0FormInput(project_id="normal", input_mode="form", seed_idea=seed),
                reg,
            )
            self.assertEqual(boundary.scope_tier, "indie_stylized_2d", seed)
            self.assertIn("博弈代价曲线", boundary.open_slots_for_step1)
            self.assertEqual(micro_2d_boundary_hint(boundary.scope_tier), "")

        # 命中极简词但同时正面要求剧情/多关卡，不自动降级为 micro_2d
        self.assertFalse(detect_micro_2d_scope("做一个极简游戏，但要有完整剧情和多关卡"))
        self.assertTrue(detect_micro_2d_scope("点击变色极简小游戏，不要多关卡，不要剧情，不要额外扩展"))
        # 其他显式 ScopeTier 保持原样
        self.assertFalse(detect_micro_2d_scope("极简点击变色小游戏", requested_scope="indie_light_25d"))
        boundary_25d = run_step0_boundary(
            Step0FormInput(project_id="light25d", input_mode="form", seed_idea="极简点击变色小游戏", scope_tier="indie_light_25d"),
            reg,
        )
        self.assertEqual(boundary_25d.scope_tier, "indie_light_25d")

    # 3a. Step 1：micro_2d 豁免强制博弈代价/节奏惩罚/复杂连击
    def test_micro_2d_step1_prompts_exempt_tension_cost(self) -> None:
        regular, wild = _make_angles()
        reg, adapters = _make_recording_registry(mode="mock")
        micro_boundary = run_step0_boundary(
            Step0FormInput(project_id="micro-step1", input_mode="form", seed_idea="点击变色极简小游戏，不要额外扩展"),
            reg,
        )
        state = draw_and_screen_pillar_cards(
            micro_boundary,
            "gameplay",
            regular_angles=regular,
            wildcard_angles=wild,
            registry=reg,
        )
        self.assertTrue(state.cards)
        judge = adapters[1]
        pool = adapters[2:]
        draw_calls = [c for adp in pool for c in adp.calls if c["kind"] == "step1_draw_card"]
        self.assertTrue(draw_calls)
        for call in draw_calls:
            self.assertIn(MICRO_2D_SCOPE_GUARD_RULE, call["prompt"])
            self.assertIn(MICRO_2D_IDEATION_EXEMPTION_RULE, call["prompt"])
            self.assertIn("豁免强制", call["prompt"])
            self.assertIn("博弈代价", call["prompt"])
            self.assertIn("纯直觉的单点交互闭环可直接评为 GREEN", call["prompt"])
        screen_calls = [c for c in judge.calls if c["kind"] == "step1_screen_cards"]
        self.assertTrue(screen_calls)
        self.assertIn(MICRO_2D_IDEATION_EXEMPTION_RULE, screen_calls[0]["prompt"])
        self.assertIn("节奏惩罚", screen_calls[0]["prompt"])
        self.assertIn("复杂连击", screen_calls[0]["prompt"])
        self.assertEqual(screen_calls[0]["payload"]["scope_tier"], "micro_2d")

        # 非极简项目 Step 1 提示词保持原样，不含极简豁免
        reg_n, adapters_n = _make_recording_registry(mode="mock")
        normal_boundary = run_step0_boundary(
            Step0FormInput(project_id="normal-step1", input_mode="form", seed_idea="雨夜旧书店记忆解谜，靠拼接旧票据还原往事"),
            reg_n,
        )
        draw_and_screen_pillar_cards(
            normal_boundary,
            "gameplay",
            regular_angles=regular,
            wildcard_angles=wild,
            registry=reg_n,
        )
        normal_pool_calls = [c for adp in adapters_n[2:] for c in adp.calls if c["kind"] == "step1_draw_card"]
        normal_screen_calls = [c for c in adapters_n[1].calls if c["kind"] == "step1_screen_cards"]
        self.assertTrue(normal_pool_calls and normal_screen_calls)
        for call in normal_pool_calls + normal_screen_calls:
            self.assertNotIn("micro_2d 评审豁免", call["prompt"])
        self.assertEqual(normal_boundary.scope_tier, "indie_stylized_2d")

    # 3b. Step 2：允许 needs_common_sfx=False / 无 BGM / 最小模块
    def test_micro_2d_step2_prompt_and_skeleton_defaults(self) -> None:
        micro_boundary = _make_boundary("micro_2d")
        normal_boundary = _make_boundary("indie_stylized_2d", seed="雨夜旧书店记忆解谜")

        raw_min = {
            "systems": [{"title": "点击变色"}],
            "world_regions": [{"title": "主屏", "leaves": [{"title": "单屏"}]}],
            "symbol_registry": {
                "states": [{"id": "ST_A", "meaning": "a"}],
                "events": [{"id": "EVT_A", "meaning": "a"}],
                "inputs": [{"id": "IN_A", "meaning": "a"}],
            },
        }
        cleaned_micro = _sanitize_skeleton_dict(dict(raw_min), micro_boundary)
        self.assertFalse(cleaned_micro["systems"][0]["needs_common_sfx"])
        self.assertFalse(cleaned_micro["systems"][0]["needs_common_ui_art"])
        self.assertFalse(cleaned_micro["world_regions"][0]["leaves"][0]["needs"]["audio"])
        self.assertFalse(cleaned_micro["world_regions"][0]["leaves"][0]["needs"]["narrative"])
        self.assertEqual(cleaned_micro["world_regions"][0]["region_bgm_summary"], "")
        self.assertIn("极简 2D 最小可玩原型", cleaned_micro["root"]["commercial_positioning"])

        cleaned_normal = _sanitize_skeleton_dict(dict(raw_min), normal_boundary)
        self.assertTrue(cleaned_normal["systems"][0]["needs_common_sfx"])
        self.assertTrue(cleaned_normal["systems"][0]["needs_common_ui_art"])
        self.assertTrue(cleaned_normal["world_regions"][0]["leaves"][0]["needs"]["audio"])
        self.assertTrue(cleaned_normal["world_regions"][0]["leaves"][0]["needs"]["narrative"])
        self.assertIn("2D 风格化独立切片", cleaned_normal["root"]["commercial_positioning"])

        # Step 2 主策起草提示词与圆桌评审提示词均带极简豁免
        reg = AdapterRegistry({}, force_mock=True)
        rec_lead = _RecordingAdapter(MockRuntimeAdapter("lead_designer"))
        rec_reviewer = _RecordingAdapter(MockRuntimeAdapter("reviewer:commercial_player"))
        reg._adapters["lead_designer"] = rec_lead  # type: ignore[assignment]
        reg._adapters["reviewer:commercial_player"] = rec_reviewer  # type: ignore[assignment]
        step2 = draft_skeleton_and_run_roundtable(micro_boundary, [], reg)
        self.assertIsNotNone(step2.current_skeleton)
        draft_calls = [c for c in rec_lead.calls if c["kind"] == "step2_draft_skeleton"]
        self.assertTrue(draft_calls)
        draft_prompt = draft_calls[0]["prompt"]
        self.assertIn(MICRO_2D_SKELETON_RULE, draft_prompt)
        self.assertIn("needs_common_sfx=false", draft_prompt)
        self.assertIn("BGM", draft_prompt)
        self.assertIn("不堆叠多余系统/美术/音频模块", draft_prompt)
        review_calls = [c for c in rec_reviewer.calls if c["kind"] == "step2_review_v0"]
        self.assertTrue(review_calls)
        self.assertIn(MICRO_2D_SKELETON_RULE, review_calls[0]["prompt"])

        self.assertIn(MICRO_2D_SKELETON_RULE, _review_instruction("narrative", micro_boundary))
        self.assertNotIn(MICRO_2D_SKELETON_RULE, _review_instruction("narrative", normal_boundary))
        self.assertIn(MICRO_2D_SKELETON_RULE, _build_merge_rewrite_prompt("v1", scope_tier="micro_2d"))
        self.assertNotIn(MICRO_2D_SKELETON_RULE, _build_merge_rewrite_prompt("v1"))

    # 3c. Step 3：允许无角色名册、无角色对白，仅产出极简 HUD 文案
    def test_micro_2d_step3_copywriting_allows_no_characters_or_dialogue(self) -> None:
        micro_boundary = _make_boundary("micro_2d")
        skeleton = _make_minimal_skeleton()
        step3 = _make_step3_for_copy()
        copy_payload = {
            "style_guide": "短促直白，只写界面提示。",
            "characters": [],
            "scenes": [
                {
                    "scene_id": "S01",
                    "scene_heading": "点击变色",
                    "narration": "",
                    "dialogue": [],
                    "ui_copy": [
                        {"where": "主按钮", "text": "点击变色"},
                        {"where": "状态栏", "text": "已变色 1 次"},
                    ],
                    "acceptance_criteria": ["[HARD] 点击后颜色与状态提示即时更新。"],
                }
            ],
        }
        stub = _StubCopyAdapter(copy_payload)
        reg = AdapterRegistry({}, force_mock=True)
        reg._adapters["specialist:narrative"] = stub  # type: ignore[assignment]
        generate_copywriting_pack(micro_boundary, skeleton, [], step3, reg)

        copy_calls = [c for c in stub.calls if c["kind"] == "step3_copywriting"]
        self.assertTrue(copy_calls)
        prompt = copy_calls[0]["prompt"]
        self.assertIn("文案主笔", prompt)
        self.assertIn(MICRO_2D_SCOPE_GUARD_RULE, prompt)
        self.assertIn(MICRO_2D_COPYWRITING_RULE, prompt)
        self.assertIn("无角色名册", prompt)
        self.assertIn("无剧情对白", prompt)
        self.assertIn("HUD", prompt)

        wf = step3.world_fills["S01"]
        copy_deliv = next(d for d in wf.deliverables if d.req_id.startswith("NAR-COPY-"))
        self.assertIn("极简 HUD 文案", copy_deliv.title)
        self.assertIn("【极简 HUD 文案】", copy_deliv.deliverable_spec)
        self.assertIn("无角色名册与剧情对白", copy_deliv.deliverable_spec)
        self.assertIn("主按钮：点击变色", copy_deliv.deliverable_spec)
        self.assertNotIn("【角色对白】", copy_deliv.deliverable_spec)
        self.assertNotIn("主角", copy_deliv.deliverable_spec)
        self.assertTrue(any("极简 HUD 文案" in ac for ac in copy_deliv.acceptance_criteria))

        guide = next(
            d for d in step3.system_fills["SYS-001"].common_deliverables if d.req_id.startswith("NAR-COPY-GUIDE")
        )
        self.assertIn("极简 HUD 文案总则", guide.title)
        self.assertIn("不设角色名册", guide.deliverable_spec)
        self.assertNotIn("【角色名册】", guide.deliverable_spec)
        self.assertTrue(any("不出现角色名册、剧情对白" in ac for ac in guide.acceptance_criteria))

        # 非极简项目文案生成保持原样：仍需角色名册与对白，缺省名册兜底不丢失
        normal_boundary = _make_boundary("indie_stylized_2d", seed="雨夜旧书店记忆解谜")
        skeleton_n = _make_minimal_skeleton()
        step3_n = _make_step3_for_copy()
        stub_n = _StubCopyAdapter(copy_payload)
        reg_n = AdapterRegistry({}, force_mock=True)
        reg_n._adapters["specialist:narrative"] = stub_n  # type: ignore[assignment]
        generate_copywriting_pack(normal_boundary, skeleton_n, [], step3_n, reg_n)
        normal_prompt = next(c for c in stub_n.calls if c["kind"] == "step3_copywriting")["prompt"]
        self.assertNotIn("micro_2d 文案豁免", normal_prompt)
        self.assertIn("角色名册", normal_prompt)
        normal_guide = next(
            d
            for d in step3_n.system_fills["SYS-001"].common_deliverables
            if d.req_id.startswith("NAR-COPY-GUIDE")
        )
        self.assertIn("角色名册", normal_guide.title)
        self.assertIn("【角色名册】", normal_guide.deliverable_spec)
        normal_scene = next(
            d for d in step3_n.world_fills["S01"].deliverables if d.req_id.startswith("NAR-COPY-")
        )
        self.assertIn("【角色对白】", normal_scene.deliverable_spec)

    # 4. 全仓零跨层导入：deliberation/ 不得 import 编排/执行/Studio/插件层
    def test_no_cross_layer_imports_in_deliberation(self) -> None:
        forbidden = re.compile(
            r"^\s*(?:from|import)\s+(?:orchestrator|execution_plane|studio|studio_app|plugins|execution_app|orchestrator_app)\b",
            re.M,
        )
        delib_files = [fp for fp in (REPO_ROOT / "deliberation").rglob("*.py") if "__pycache__" not in fp.parts]
        self.assertTrue(delib_files)
        for fp in delib_files:
            text = fp.read_text(encoding="utf-8")
            self.assertIsNone(forbidden.search(text), f"Forbidden cross-layer import in {fp}")
            self.assertNotIn("from ..orchestrator", text, f"Forbidden relative cross-layer import in {fp}")
            self.assertNotIn("from ..execution_plane", text, f"Forbidden relative cross-layer import in {fp}")


if __name__ == "__main__":
    unittest.main()
