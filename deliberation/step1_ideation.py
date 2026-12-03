from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Tuple

from .adapters.base import AdapterRegistry
from .schemas import (
    AngleCard,
    DeliberationError,
    FusionCheckResult,
    FusionPairResult,
    IdeaCard,
    PillarIdeationState,
    PillarName,
    Step0Boundary,
)


def _select_angles(
    regular_angles: List[AngleCard],
    wildcard_angles: List[AngleCard],
    *,
    reroll_count: int,
    ideation_mode: str,
    pillar_offset: int = 0,
) -> List[Tuple[AngleCard, Optional[str]]]:
    """
    确定性轮转抽取纯角度词：
    - diverge：5 个常规切入角度 + 1 个高反差野生角度（共 6 张，1B 可能销毁 1 张 RED，留 5 张精品牌）
    - refine：1 张原意精炼 + 2 张微调切入角度对照卡（共 3 张）
    - 多支柱时通过 pillar_offset 自动错开角度词，避免柱 2 抽到与柱 1 重复的牌面。
    """
    shift = reroll_count + pillar_offset
    if ideation_mode == "refine":
        offset = (shift * 2) % len(regular_angles)
        a1 = regular_angles[offset]
        a2 = regular_angles[(offset + 1) % len(regular_angles)]
        return [
            (AngleCard(angle_id="REF-00", name="原意精炼", prompt_hint="严格保留原始核心设想，凝练为可玩循环。"), "faithful"),
            (a1, "angle_shift_1"),
            (a2, "angle_shift_2"),
        ]

    start = (shift * 5) % len(regular_angles)
    picked_reg = [regular_angles[(start + i) % len(regular_angles)] for i in range(5)]
    picked_wild = wildcard_angles[shift % len(wildcard_angles)]
    return [(a, None) for a in picked_reg] + [(picked_wild, None)]


def draw_and_screen_pillar_cards(
    boundary: Step0Boundary,
    pillar: PillarName,
    *,
    regular_angles: List[AngleCard],
    wildcard_angles: List[AngleCard],
    registry: AdapterRegistry,
    reroll_count: int = 0,
    pillar_offset: int = 0,
    upstream_pillar_summary: str = "",
) -> PillarIdeationState:
    """
    Step 1A + 1B：
    - 1A：跨厂商并行抽卡，只喂单纯切入角度词，彻底松绑发散，仅卡三句玩法骨架；
    - 1B：判官一次打包集中算账（超体量 + 去伪玩法 + YELLOW 缩水改法），$0 脚本物理销毁 RED 卡。
    """
    chosen = _select_angles(
        regular_angles,
        wildcard_angles,
        reroll_count=reroll_count,
        ideation_mode=boundary.ideation_mode,
        pillar_offset=pillar_offset,
    )
    pool = registry.card_pool()

    def _draw_one(idx: int, angle: AngleCard, refine_variant: Optional[str]) -> IdeaCard:
        adapter = pool[idx % len(pool)]
        sys_prompt = (
            "你是独立游戏思维风暴创意策划。只根据给定的单纯切入角度与用户题材自由发散，给出真正有脑洞、互不雷同的游戏点子，绝不写空洞套话。"
            "严格返回 JSON：{title, pitch, card_role_hint, core_verb, tension_tradeoff, angle_hook}；"
            "其中 pitch 是一段 45~70 字自然流畅、完整讲清「玩什么 + 有趣/纠结在哪」的一句话，不要分条；总字数<=220字。"
        )
        payload: Dict[str, Any] = {
            "project_id": boundary.project_id,
            "project_name": boundary.project_name,
            "seed_idea": boundary.seed_idea,
            "negatives": boundary.negatives,
            "pillar": pillar,
            "upstream_pillar_summary": upstream_pillar_summary,
            "angle": angle.model_dump(mode="json"),
            "reroll_count": reroll_count,
            "refine_variant": refine_variant,
        }
        resp = adapter.invoke("step1_draw_card", sys_prompt, payload)
        if not resp.ok:
            raise DeliberationError("ERR_STEP1_DRAW_FAILED", resp.error_message)
        d = resp.payload
        card_id = f"CARD-{pillar[:3].upper()}-R{reroll_count}-{idx + 1:02d}"
        role_hint = str(d.get("card_role_hint", "main"))
        if role_hint not in ("main", "rule_mutator", "flavor_plugin"):
            role_hint = "main"
        verb = str(d.get("core_verb", "")).strip()
        cost = str(d.get("tension_tradeoff", "")).strip()
        hook = str(d.get("angle_hook", "")).strip()
        pitch = str(d.get("pitch", "")).strip() or f"{verb}；但{cost}"
        return IdeaCard(
            card_id=card_id,
            pillar=pillar,
            provider_tag=f"{adapter.provider}/{adapter.model}",
            angle_id=angle.angle_id,
            angle_name=angle.name,
            is_wildcard=angle.is_wildcard,
            card_role_hint=role_hint,  # type: ignore[arg-type]
            title=str(d.get("title", angle.name))[:24],
            pitch=pitch,
            core_verb=verb,
            tension_tradeoff=cost,
            angle_hook=hook,
        )

    with ThreadPoolExecutor(max_workers=min(6, len(chosen))) as ex:
        futs = [ex.submit(_draw_one, i, ang, rv) for i, (ang, rv) in enumerate(chosen)]
        cards = [f.result() for f in futs]

    # Step 1B：判官集中算账
    judge = registry.get("feasibility_and_fusion_judge")
    screen_resp = judge.invoke(
        "step1_screen_cards",
        (
            "你是可行性与玩法判官。一次性打包筛查全部卡片：拦下超体量卡和“点下一步”伪玩法卡标 RED；"
            "好玩但略超体量的标 YELLOW 并附 1 句缩水可行改法；其余标 GREEN。返回 {screen_results: [...]}。"
        ),
        {
            "scope_tier": boundary.scope_tier,
            "negatives": boundary.negatives,
            "pillar": pillar,
            "cards": [c.model_dump(mode="json") for c in cards],
        },
    )
    if not screen_resp.ok:
        raise DeliberationError("ERR_STEP1_SCREEN_FAILED", screen_resp.error_message)

    screen_map = {str(r["card_id"]): r for r in screen_resp.payload.get("screen_results", [])}
    destroyed_red_ids: List[str] = []

    for c in cards:
        # $0 玩法骨架防空硬护栏：如果连具体动作或代价都写不出来，直接物理判 RED
        if not c.core_verb or not c.tension_tradeoff:
            c.feasibility = "RED"
            c.screen_note = "$0 护栏拦截：缺少具体动作或博弈代价骨架。"
            c.destroyed_by_guard = True
            destroyed_red_ids.append(c.card_id)
            continue
        info = screen_map.get(c.card_id, {})
        lvl = str(info.get("feasibility", "GREEN")).upper()
        if lvl not in ("GREEN", "YELLOW", "RED"):
            lvl = "GREEN"
        c.feasibility = lvl  # type: ignore[assignment]
        c.target_audience = str(info.get("target_audience", ""))
        c.ten_sec_hook = str(info.get("ten_sec_hook", ""))
        c.screen_note = str(info.get("screen_note", ""))
        c.yellow_shrink_plan = info.get("yellow_shrink_plan")
        # $0 物理销毁 RED 卡（不进手牌，仅留审计档案供用户按需查看）
        if c.feasibility == "RED":
            c.destroyed_by_guard = True
            destroyed_red_ids.append(c.card_id)

    return PillarIdeationState(
        pillar=pillar,
        reroll_count=reroll_count,
        cards=cards,
        destroyed_red_ids=destroyed_red_ids,
    )


def run_step1_fusion_check(
    pillar_state: PillarIdeationState,
    *,
    main_card_id: str,
    sub_card_ids: List[str],
    registry: AdapterRegistry,
) -> FusionCheckResult:
    """
    Step 1C + 1D：
    - 严禁全自动盲选，必须由人类传入 1 主 + ≤2 副（上限 3 张，严禁选已销毁的 RED 卡）；
    - 单卡直通；≥2 张强制遍历全部 C(N,2) 组合，返回 COMPATIBLE / ADAPTABLE / INCOMPATIBLE 三态。
    """
    clean_subs = [cid for cid in dict.fromkeys(sub_card_ids) if cid != main_card_id]
    if len(clean_subs) > 2:
        raise DeliberationError("ERR_STEP1_TOO_MANY_CARDS", "副卡最多选择 2 张（总计上限 3 张）。")

    card_map = {c.card_id: c for c in pillar_state.cards}
    selected_ids = [main_card_id, *clean_subs]
    selected_cards: List[IdeaCard] = []
    for cid in selected_ids:
        c = card_map.get(cid)
        if c is None:
            raise DeliberationError("ERR_STEP1_CARD_NOT_FOUND", f"未找到卡片 {cid}。")
        if c.destroyed_by_guard or c.feasibility == "RED":
            raise DeliberationError("ERR_STEP1_RED_CARD_FORBIDDEN", f"卡片 {cid} 已被 $0 护栏销毁，禁止选用。")
        selected_cards.append(c)

    if len(selected_cards) == 1:
        return FusionCheckResult(
            pillar=pillar_state.pillar,
            selected_card_ids=selected_ids,
            overall="COMPATIBLE",
            pair_results=[],
        )

    judge = registry.get("feasibility_and_fusion_judge")
    resp = judge.invoke(
        "step1_fusion_check",
        (
            "你是两两融合兼容判官。遍历全部 C(N,2) 卡片组合，对每一对给出 verdict："
            "COMPATIBLE | ADAPTABLE（附 1 句融合边界约束 adaptation_constraint）| INCOMPATIBLE。"
        ),
        {
            "pillar": pillar_state.pillar,
            "selected_cards": [c.model_dump(mode="json") for c in selected_cards],
        },
    )
    if not resp.ok:
        raise DeliberationError("ERR_STEP1_FUSION_FAILED", resp.error_message)

    pair_results: List[FusionPairResult] = []
    for pr in resp.payload.get("pair_results", []):
        v = str(pr.get("verdict", "COMPATIBLE")).upper()
        if v not in ("COMPATIBLE", "ADAPTABLE", "INCOMPATIBLE"):
            v = "COMPATIBLE"
        pair_results.append(
            FusionPairResult(
                pair=[str(x) for x in pr.get("pair", [])],
                verdict=v,  # type: ignore[arg-type]
                reason=str(pr.get("reason", "")),
                adaptation_constraint=pr.get("adaptation_constraint"),
            )
        )

    expected_pairs = len(selected_cards) * (len(selected_cards) - 1) // 2
    if len(pair_results) != expected_pairs:
        raise DeliberationError(
            "ERR_STEP1_INCOMPLETE_PAIRS",
            f"融合检验必须覆盖全部 C({len(selected_cards)},2)={expected_pairs} 对组合，实际返回 {len(pair_results)} 对。",
        )

    if any(p.verdict == "INCOMPATIBLE" for p in pair_results):
        overall = "INCOMPATIBLE"
    elif any(p.verdict == "ADAPTABLE" for p in pair_results):
        overall = "ADAPTABLE"
    else:
        overall = "COMPATIBLE"

    return FusionCheckResult(
        pillar=pillar_state.pillar,
        selected_card_ids=selected_ids,
        overall=overall,  # type: ignore[arg-type]
        pair_results=pair_results,
    )
