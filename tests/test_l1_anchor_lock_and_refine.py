from __future__ import annotations

import unittest
from typing import Any, Dict, List

from deliberation.adapters.base import AdapterRegistry, AdapterResponse
from deliberation.adapters.mock_adapter import MockRuntimeAdapter
from deliberation.schemas import AngleCard, ExplicitAnchor, Step0FormInput
from deliberation.step0_boundary import (
    _extract_art_style_anchors,
    _extract_session_duration_anchors,
    recommend_ideation_mode,
    run_step0_boundary,
)
from deliberation.step1_ideation import (
    draw_and_screen_pillar_cards,
    run_step1_fusion_check,
)


class _RecordingAdapter:
    def __init__(self, inner: MockRuntimeAdapter, *, mode: str = "mock") -> None:
        self.inner = inner
        self.mode = mode
        self.role = inner.role
        self.provider = inner.provider
        self.model = inner.model
        self.calls: List[Dict[str, Any]] = []

    def invoke(self, task_kind: str, system_prompt: str, user_payload: Dict[str, Any], **kwargs: Any) -> AdapterResponse:
        self.calls.append({"kind": task_kind, "prompt": system_prompt, "payload": user_payload})
        if task_kind == "step1_draw_cards_batch":
            angles = user_payload.get("angles") or []
            cards = []
            for a in angles:
                cards.append(
                    {
                        "angle_id": a["angle_id"],
                        "title": f"测试卡-{a['name']}",
                        "pitch": "在锁定画风与时长下做紧凑爽感体验。",
                        "card_role_hint": "main",
                        "core_verb": "点击积攒并升级循环",
                        "tension_tradeoff": "贪心连击 vs 及时结算",
                        "angle_hook": "3 秒上手高频正反馈",
                        "feasibility": "GREEN",
                        "screen_note": "体量可控",
                        "yellow_shrink_plan": None,
                    }
                )
            return AdapterResponse(ok=True, payload={"cards": cards}, provider=self.provider, model=self.model)
        return self.inner.invoke(task_kind, system_prompt, user_payload, **kwargs)


def _make_recording_registry(*, mode: str = "mock") -> tuple[AdapterRegistry, List[_RecordingAdapter]]:
    reg = AdapterRegistry({}, force_mock=True)
    rec_lead = _RecordingAdapter(MockRuntimeAdapter("lead_designer"), mode="mock")
    rec_judge = _RecordingAdapter(MockRuntimeAdapter("feasibility_and_fusion_judge"), mode="mock")
    rec_pool = [_RecordingAdapter(MockRuntimeAdapter(f"card_pool:{i}", provider="mock", model=f"m{i}"), mode=mode) for i in range(3)]
    reg._adapters["lead_designer"] = rec_lead  # type: ignore[assignment]
    reg._adapters["feasibility_and_fusion_judge"] = rec_judge  # type: ignore[assignment]
    reg._card_pool = rec_pool  # type: ignore[assignment]
    return reg, [rec_lead, rec_judge, *rec_pool]


def _make_angles() -> tuple[List[AngleCard], List[AngleCard]]:
    regular = [
        AngleCard(angle_id=f"ANG-{i:02d}", dimension=f"维度{i}", name=f"视角{i}", prompt_hint=f"提示{i}")
        for i in range(1, 7)
    ]
    wild = [
        AngleCard(angle_id="WLD-01", dimension="野生维度", name="鱼眼俯视", prompt_hint="反常规视角", is_wildcard=True)
    ]
    return regular, wild


class TestL1AnchorLockAndRefine(unittest.TestCase):
    def test_step0_extracts_all_three_anchors_and_recommends_refine(self) -> None:
        seed = "1分钟增量小游戏，类似财富磨坊，穷光蛋恶龙，美漫像素风"
        reg, _ = _make_recording_registry()
        boundary = run_step0_boundary(
            Step0FormInput(input_mode="natural_language", raw_paragraph=seed),
            reg,
        )

        by_key: Dict[str, List[ExplicitAnchor]] = {}
        for a in boundary.explicit_anchors:
            by_key.setdefault(a.key, []).append(a)
            self.assertIn(a.source_quote, seed)

        self.assertIn("对标参考游戏", by_key)
        self.assertTrue(any("财富磨坊" in a.value for a in by_key["对标参考游戏"]))
        self.assertIn("美术风格", by_key)
        self.assertTrue(any("美漫像素风" in a.value for a in by_key["美术风格"]))
        self.assertIn("单局时长", by_key)
        self.assertTrue(any("1分钟" in a.value for a in by_key["单局时长"]))

        self.assertEqual(recommend_ideation_mode(seed, boundary.explicit_anchors), "refine")
        self.assertEqual(boundary.ideation_mode, "refine")

    def test_step0_sparse_seed_recommends_diverge(self) -> None:
        seed = "做一个好玩的游戏"
        reg, _ = _make_recording_registry()
        boundary = run_step0_boundary(
            Step0FormInput(input_mode="natural_language", raw_paragraph=seed),
            reg,
        )
        self.assertEqual(recommend_ideation_mode(seed, boundary.explicit_anchors), "diverge")
        self.assertEqual(boundary.ideation_mode, "diverge")

        # Single style mention + genre still stays diverge (doesn't break exploratory ideation)
        d8_seed = "想做一款水墨光影 2D 策略解谜游戏《墨影折城》，靠玩法机制与水墨美术营造独特体验。"
        self.assertEqual(recommend_ideation_mode(d8_seed), "diverge")

    def test_step0_respects_explicit_diverge_while_still_locking_anchors(self) -> None:
        seed = "1分钟增量小游戏，类似财富磨坊，穷光蛋恶龙，美漫像素风"
        reg, _ = _make_recording_registry()
        boundary = run_step0_boundary(
            Step0FormInput(input_mode="form", seed_idea=seed, ideation_mode="diverge"),
            reg,
        )
        self.assertEqual(boundary.ideation_mode, "diverge")
        keys = {a.key for a in boundary.explicit_anchors}
        self.assertIn("对标参考游戏", keys)
        self.assertIn("美术风格", keys)
        self.assertIn("单局时长", keys)

    def test_anchor_extractors_avoid_ref_games_negations_and_dev_hours(self) -> None:
        styles = _extract_art_style_anchors("《财富磨坊》风格，美漫像素风，不要写实3D，禁低幼画风")
        self.assertEqual(styles, ["美漫像素风"])

        durs = _extract_session_duration_anchors("开发周期2小时，48小时内做完，单局3分钟一局，60秒快节奏，1 min")
        self.assertTrue(any("3分钟" in d for d in durs), durs)
        self.assertTrue(any("60秒" in d for d in durs), durs)
        self.assertTrue(any("1 min" in d for d in durs), durs)
        self.assertFalse(any("小时" in d for d in durs), durs)

    def test_step1_prompts_lock_art_style_duration_and_refine_mode(self) -> None:
        seed = "1分钟增量小游戏，类似财富磨坊，穷光蛋恶龙，美漫像素风"
        regular, wild = _make_angles()

        for mode in ("mock", "api"):
            reg, adapters = _make_recording_registry(mode=mode)
            judge = adapters[1]
            pool = adapters[2:]
            boundary = run_step0_boundary(
                Step0FormInput(input_mode="natural_language", raw_paragraph=seed),
                reg,
            )
            self.assertEqual(boundary.ideation_mode, "refine")

            # Art pillar: must carry anti-override art style constraint & refine hint
            art_state = draw_and_screen_pillar_cards(
                boundary,
                "art",
                regular_angles=regular,
                wildcard_angles=wild,
                registry=reg,
            )
            self.assertEqual(len(art_state.cards), 3)
            art_calls = [c for adp in pool for c in adp.calls if c["payload"].get("pillar") == "art"]
            self.assertTrue(art_calls)
            for call in art_calls:
                self.assertIn("美漫像素风", call["prompt"])
                self.assertIn("严禁推翻或替换", call["prompt"])
                self.assertIn("细化切入点建议（非硬性模板）", call["prompt"])
                self.assertEqual(call["payload"]["locked_art_style"], "美漫像素风")
                self.assertEqual(call["payload"]["locked_session_duration"], "1分钟")
                self.assertEqual(call["payload"]["ideation_mode"], "refine")

            # Gameplay pillar: must carry tight-loop duration constraint & refine hint
            gp_state = draw_and_screen_pillar_cards(
                boundary,
                "gameplay",
                regular_angles=regular,
                wildcard_angles=wild,
                registry=reg,
            )
            self.assertEqual(len(gp_state.cards), 3)
            gp_calls = [c for adp in pool for c in adp.calls if c["payload"].get("pillar") == "gameplay"]
            self.assertTrue(gp_calls)
            for call in gp_calls:
                self.assertIn("1分钟", call["prompt"])
                self.assertIn("3 秒上手", call["prompt"])
                self.assertIn("严禁硬塞重度长局系统", call["prompt"])
                self.assertIn("细化切入点建议（非硬性模板）", call["prompt"])
                self.assertEqual(call["payload"]["locked_art_style"], "美漫像素风")
                self.assertEqual(call["payload"]["locked_session_duration"], "1分钟")

            # Fusion check forwards locked anchors into payload & prompt
            greens = [c for c in art_state.cards if c.feasibility == "GREEN" and not c.destroyed_by_guard]
            self.assertGreaterEqual(len(greens), 2)
            run_step1_fusion_check(
                art_state,
                main_card_id=greens[0].card_id,
                sub_card_ids=[greens[1].card_id],
                registry=reg,
                locked_art_style="美漫像素风",
                locked_session_duration="1分钟",
                reference_games=["财富磨坊"],
                ideation_mode="refine",
            )
            fuse_call = next(c for c in judge.calls if c["kind"] == "step1_fusion_check")
            self.assertEqual(fuse_call["payload"]["locked_art_style"], "美漫像素风")
            self.assertEqual(fuse_call["payload"]["locked_session_duration"], "1分钟")
            self.assertIn("美漫像素风", fuse_call["prompt"])


if __name__ == "__main__":
    unittest.main()
