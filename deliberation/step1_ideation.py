from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Sequence, Tuple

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


def _stratified_pick(
    pool: Sequence[AngleCard],
    count: int,
    *,
    seen_ids: set[str],
    shift: int,
    avoid_dimensions: set[str] | None = None,
) -> List[AngleCard]:
    """
    跨维度分层不重复抽样：
    - 优先从未见过（not in seen_ids）的视角中按「不同维度轮转」抽取，保证每一手牌横跨多个完全不同的游戏设计维度；
    - 只有当未见视角耗尽时才按顺序回绕复用。
    """
    if not pool or count <= 0:
        return []
    avoid = avoid_dimensions or set()

    def _pick_from(candidates: List[AngleCard], needed: int, already_dims: set[str]) -> List[AngleCard]:
        by_dim: "OrderedDict[str, List[AngleCard]]" = OrderedDict()
        for a in candidates:
            dim = a.dimension or "通用"
            by_dim.setdefault(dim, []).append(a)
        dims = list(by_dim.keys())
        if not dims:
            return []
        # 优先把不在 already_dims 的维度排在前面，并按 shift 旋转起始维度
        rot = shift % len(dims)
        dims = dims[rot:] + dims[:rot]
        dims.sort(key=lambda d: 1 if d in already_dims else 0)

        chosen: List[AngleCard] = []
        used_ids: set[str] = set()
        # 第一轮：每个维度最多取 1 张，最大化跨维度发散
        for d in dims:
            if len(chosen) >= needed:
                break
            bucket = by_dim[d]
            idx = shift % len(bucket)
            cand = bucket[idx]
            if cand.angle_id not in used_ids:
                chosen.append(cand)
                used_ids.add(cand.angle_id)
                already_dims.add(d)
        # 第二轮兜底：若维度数少于 needed，再从剩余候选补齐
        if len(chosen) < needed:
            for a in candidates:
                if len(chosen) >= needed:
                    break
                if a.angle_id not in used_ids:
                    chosen.append(a)
                    used_ids.add(a.angle_id)
        return chosen

    unseen = [a for a in pool if a.angle_id not in seen_ids]
    dims_used = set(avoid)
    picked = _pick_from(unseen, count, dims_used)
    if len(picked) < count:
        picked_ids = {a.angle_id for a in picked}
        fallback = [a for a in pool if a.angle_id not in picked_ids]
        picked.extend(_pick_from(fallback, count - len(picked), dims_used))
    return picked[:count]


def _select_angles(
    regular_angles: List[AngleCard],
    wildcard_angles: List[AngleCard],
    *,
    reroll_count: int,
    ideation_mode: str,
    pillar_offset: int = 0,
    seen_angle_ids: Optional[Sequence[str]] = None,
) -> List[Tuple[AngleCard, Optional[str]]]:
    """
    跨维度分层去重抽卡：
    - diverge：从 5 个不同维度抽取 5 张常规角度 + 从第 6 个不同维度抽取 1 张高反差野生角度（共 6 张，1B 可能销毁 1 张 RED，留 5 张精品牌）
    - refine：1 张忠于原设 + 2 张不同维度的换角度对照卡（共 3 张）
    """
    seen = set(seen_angle_ids or [])
    shift = reroll_count + pillar_offset * 3 + (len(seen) // 5)

    if ideation_mode == "refine":
        picked_two = _stratified_pick(regular_angles, 2, seen_ids=seen, shift=shift)
        return [
            (
                AngleCard(
                    angle_id="REF-00",
                    dimension="原设凝练",
                    name="忠于原设",
                    prompt_hint="严格保留原始核心设想，凝练为可玩循环。",
                ),
                "faithful",
            ),
            (picked_two[0], "angle_shift_1"),
            (picked_two[1], "angle_shift_2"),
        ]

    picked_reg = _stratified_pick(regular_angles, 5, seen_ids=seen, shift=shift)
    reg_dims = {a.dimension for a in picked_reg if a.dimension}
    picked_wild = _stratified_pick(
        wildcard_angles,
        1,
        seen_ids=seen,
        shift=shift + 1,
        avoid_dimensions=reg_dims,
    )
    return [(a, None) for a in picked_reg] + [(w, None) for w in picked_wild]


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
    seen_angle_ids: Optional[Sequence[str]] = None,
    tray_cards: Optional[Sequence[IdeaCard]] = None,
) -> PillarIdeationState:
    """
    Step 1A + 1B：
    - 1A：跨厂商并行抽卡，按 8 大维度分层去重，给出真正不同品类/视角的游戏脑洞；
    - 1B：判官一次打包集中算账（超体量 + 去伪玩法 + YELLOW 缩水改法），$0 脚本物理销毁 RED 卡。
    """
    chosen = _select_angles(
        regular_angles,
        wildcard_angles,
        reroll_count=reroll_count,
        ideation_mode=boundary.ideation_mode,
        pillar_offset=pillar_offset,
        seen_angle_ids=seen_angle_ids,
    )
    pool = registry.card_pool()
    tray_brief = [
        {"title": c.title, "pillar": c.pillar, "dimension": c.dimension, "angle_name": c.angle_name, "pitch": c.pitch}
        for c in (tray_cards or [])
    ]

    def _draw_one(idx: int, angle: AngleCard, refine_variant: Optional[str]) -> IdeaCard:
        adapter = pool[idx % len(pool)]
        sys_prompt = (
            "你是极具想象力的独立游戏创意策划。根据给定的「维度 + 切入角度」与用户题材自由发散，给出真正令人眼前一亮、绝不雷同的游戏玩法点子。"
            "若用户卡槽里已有选定牌，可自然呼应或与之形成有趣碰撞，但绝不重复既有机制。"
            "严格返回 JSON：{title, pitch, card_role_hint, core_verb, tension_tradeoff, angle_hook}；"
            "其中 pitch 必须是一句 24~38 字精炼有力的核心点子（说清怎么玩和纠结点，零废话）；总字数<=180字。"
        )
        payload: Dict[str, Any] = {
            "project_id": boundary.project_id,
            "project_name": boundary.project_name,
            "seed_idea": boundary.seed_idea,
            "negatives": boundary.negatives,
            "pillar": pillar,
            "upstream_pillar_summary": upstream_pillar_summary,
            "tray_cards": tray_brief,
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
            dimension=angle.dimension,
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
        if c.feasibility == "RED":
            c.destroyed_by_guard = True
            destroyed_red_ids.append(c.card_id)

    return PillarIdeationState(
        pillar=pillar,
        reroll_count=reroll_count,
        cards=cards,
        destroyed_red_ids=destroyed_red_ids,
    )


def _run_fusion_over_cards(
    selected_cards: List[IdeaCard],
    *,
    pillar_label: PillarName,
    registry: AdapterRegistry,
    max_cards: int = 4,
) -> FusionCheckResult:
    """通用的 1~max_cards 张卡片两两融合检验（既支持单柱融合，也支持跨轮次/跨维度卡槽融合）。"""
    if not selected_cards:
        raise DeliberationError("ERR_STEP1_EMPTY_SELECTION", "请至少选择 1 张卡片。")
    if len(selected_cards) > max_cards:
        raise DeliberationError("ERR_STEP1_TOO_MANY_CARDS", f"单次融合最多选择 {max_cards} 张卡片。")

    for c in selected_cards:
        if c.destroyed_by_guard or c.feasibility == "RED":
            raise DeliberationError("ERR_STEP1_RED_CARD_FORBIDDEN", f"卡片 {c.card_id} 已被拦截筛除，禁止选用。")

    selected_ids = [c.card_id for c in selected_cards]
    if len(selected_cards) == 1:
        return FusionCheckResult(
            pillar=pillar_label,
            selected_card_ids=selected_ids,
            overall="COMPATIBLE",
            pair_results=[],
        )

    judge = registry.get("feasibility_and_fusion_judge")
    resp = judge.invoke(
        "step1_fusion_check",
        (
            "你是两两融合兼容判官。遍历全部 C(N,2) 卡片组合（可跨轮次、跨维度），对每一对给出 verdict："
            "COMPATIBLE | ADAPTABLE（附 1 句融合边界约束 adaptation_constraint）| INCOMPATIBLE。"
        ),
        {
            "pillar": pillar_label,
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
        pillar=pillar_label,
        selected_card_ids=selected_ids,
        overall=overall,  # type: ignore[arg-type]
        pair_results=pair_results,
    )


def run_step1_fusion_check(
    pillar_state: PillarIdeationState,
    *,
    main_card_id: str,
    sub_card_ids: List[str],
    registry: AdapterRegistry,
) -> FusionCheckResult:
    """兼容单柱主+副融合接口。"""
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
        selected_cards.append(c)

    return _run_fusion_over_cards(selected_cards, pillar_label=pillar_state.pillar, registry=registry, max_cards=3)


def run_step1_tray_fusion_check(
    tray_cards: Sequence[IdeaCard],
    *,
    selected_card_ids: List[str],
    registry: AdapterRegistry,
) -> FusionCheckResult:
    """跨轮次、跨维度卡槽融合检验（从卡槽中任意挑 1~4 张卡片组合检验）。"""
    clean_ids = list(dict.fromkeys(selected_card_ids))
    card_map = {c.card_id: c for c in tray_cards}
    selected_cards: List[IdeaCard] = []
    for cid in clean_ids:
        c = card_map.get(cid)
        if c is None:
            raise DeliberationError("ERR_STEP1_CARD_NOT_FOUND", f"卡槽中未找到卡片 {cid}。")
        selected_cards.append(c)

    lead_pillar: PillarName = selected_cards[0].pillar if selected_cards else "gameplay"
    return _run_fusion_over_cards(selected_cards, pillar_label=lead_pillar, registry=registry, max_cards=4)
