from __future__ import annotations

import random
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
    avoid_dimensions: set[str] | None = None,
    rng: Optional[random.Random] = None,
) -> List[AngleCard]:
    """
    同维度内随机分层不重复抽样：
    - 每次 Roll 都对「未见视角」的维度顺序与桶内候选做真随机洗牌，保证不同维度分布均匀且充满惊喜；
    - 同一维度内绝不重复已 Roll 过的视角，仅当本维度全部未见视角耗尽时才自动开启新一轮随机洗牌。
    """
    if not pool or count <= 0:
        return []
    avoid = avoid_dimensions or set()
    gen = rng if rng is not None else random.Random()

    def _pick_from(candidates: List[AngleCard], needed: int, already_dims: set[str]) -> List[AngleCard]:
        by_dim: "OrderedDict[str, List[AngleCard]]" = OrderedDict()
        for a in candidates:
            dim = a.dimension or "通用"
            by_dim.setdefault(dim, []).append(a)
        dims = list(by_dim.keys())
        if not dims:
            return []
        # 先把不在 already_dims 的维度和已在 already_dims 的维度分开各自随机打乱，优先抽新维度
        fresh_dims = [d for d in dims if d not in already_dims]
        used_dims = [d for d in dims if d in already_dims]
        gen.shuffle(fresh_dims)
        gen.shuffle(used_dims)
        ordered_dims = fresh_dims + used_dims

        chosen: List[AngleCard] = []
        used_ids: set[str] = set()
        # 第一轮：每个维度随机取 1 张，最大化跨视角发散
        for d in ordered_dims:
            if len(chosen) >= needed:
                break
            bucket = list(by_dim[d])
            gen.shuffle(bucket)
            for cand in bucket:
                if cand.angle_id not in used_ids:
                    chosen.append(cand)
                    used_ids.add(cand.angle_id)
                    already_dims.add(d)
                    break
        # 第二轮兜底：若维度数少于 needed，从剩余未选候选中随机补齐
        if len(chosen) < needed:
            rest = [a for a in candidates if a.angle_id not in used_ids]
            gen.shuffle(rest)
            for a in rest:
                if len(chosen) >= needed:
                    break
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
    avoid_angle_ids: Optional[Sequence[str]] = None,
    rng: Optional[random.Random] = None,
) -> Tuple[List[Tuple[AngleCard, Optional[str]]], bool]:
    """
    同维度内随机分层去重抽卡：
    - diverge：随机从 5 个不同视角大类抽 5 张常规角度 + 从第 6 个不同大类抽 1 张高反差野生角度（共 6 张）；
    - refine：1 张忠于原设 + 2 张随机不同大类的换角度对照卡（共 3 张）；
    - avoid_angle_ids 用于跨维度切换首轮软避让上一维度刚看过的视角（不计入本维度已看计数）；
    - 返回 (chosen, wrapped)，当本维度未见池已耗尽发生回绕时 wrapped=True，便于重置本维度已看计数。
    """
    seen = set(seen_angle_ids or [])
    avoid = set(avoid_angle_ids or [])
    gen = rng if rng is not None else random.Random()

    if ideation_mode == "refine":
        unseen_reg = [a for a in regular_angles if a.angle_id not in seen]
        wrapped = len(unseen_reg) < 2
        effective_seen = set() if wrapped else set(seen)
        if len([a for a in regular_angles if a.angle_id not in (effective_seen | avoid)]) >= 2:
            effective_seen = effective_seen | avoid
        picked_two = _stratified_pick(regular_angles, 2, seen_ids=effective_seen, rng=gen)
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
        ], wrapped

    unseen_reg = [a for a in regular_angles if a.angle_id not in seen]
    unseen_wild = [a for a in wildcard_angles if a.angle_id not in seen]
    wrapped = len(unseen_reg) < 5 or len(unseen_wild) < 1
    effective_seen = set() if wrapped else set(seen)
    reg_avoid_ok = len([a for a in regular_angles if a.angle_id not in (effective_seen | avoid)]) >= 5
    wild_avoid_ok = len([a for a in wildcard_angles if a.angle_id not in (effective_seen | avoid)]) >= 1

    picked_reg = _stratified_pick(
        regular_angles,
        5,
        seen_ids=(effective_seen | avoid) if reg_avoid_ok else effective_seen,
        rng=gen,
    )
    reg_dims = {a.dimension for a in picked_reg if a.dimension}
    picked_wild = _stratified_pick(
        wildcard_angles,
        1,
        seen_ids=(effective_seen | avoid) if wild_avoid_ok else effective_seen,
        avoid_dimensions=reg_dims,
        rng=gen,
    )
    return [(a, None) for a in picked_reg] + [(w, None) for w in picked_wild], wrapped


def _format_upstream_prompt_block(upstream_locked_pillars: Sequence[Dict[str, Any]], fallback_summary: str = "") -> str:
    if upstream_locked_pillars:
        lines: List[str] = []
        for idx, up in enumerate(upstream_locked_pillars, 1):
            p_name = up.get("pillar", "")
            summary = up.get("locked_summary", "")
            cards = up.get("locked_cards", []) or []
            card_desc = "；".join(
                f"「{c.get('title', '')}」({c.get('pitch') or c.get('core_verb', '')})"
                for c in cards
            )
            cons = up.get("constraints", []) or []
            cons_txt = f"；融合约束：{'；'.join(cons)}" if cons else ""
            lines.append(f"前置主维度{idx}({p_name})已锁定：{card_desc or summary}{cons_txt}")
        return "\n".join(lines)
    return fallback_summary.strip()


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
    upstream_locked_pillars: Optional[Sequence[Dict[str, Any]]] = None,
    seen_angle_ids: Optional[Sequence[str]] = None,
    avoid_angle_ids: Optional[Sequence[str]] = None,
    tray_cards: Optional[Sequence[IdeaCard]] = None,
    rng: Optional[random.Random] = None,
) -> PillarIdeationState:
    """
    Step 1A + 1B：
    - 1A：跨厂商并行抽卡，在本维度内随机分层去重 Roll 牌；若存在前置已锁定维度，则天然录入并承接前置选项；
    - 1B：判官一次打包集中算账（超体量 + 去伪玩法 + YELLOW 缩水改法），$0 脚本物理销毁 RED 卡。
    """
    chosen, wrapped = _select_angles(
        regular_angles,
        wildcard_angles,
        reroll_count=reroll_count,
        ideation_mode=boundary.ideation_mode,
        pillar_offset=pillar_offset,
        seen_angle_ids=seen_angle_ids,
        avoid_angle_ids=avoid_angle_ids,
        rng=rng,
    )
    pool = registry.card_pool()
    upstream_list = list(upstream_locked_pillars or [])
    upstream_block = _format_upstream_prompt_block(upstream_list, upstream_pillar_summary)
    tray_list = [c.model_copy(deep=True) for c in (tray_cards or [])]
    tray_brief = [
        {"title": c.title, "pillar": c.pillar, "dimension": c.dimension, "angle_name": c.angle_name, "pitch": c.pitch}
        for c in tray_list
    ]

    def _draw_one(idx: int, angle: AngleCard, refine_variant: Optional[str]) -> IdeaCard:
        adapter = pool[idx % len(pool)]
        upstream_rule = (
            "前置主维度已经定调（见 upstream_locked_pillars），你必须天然承接并呼应这些已锁定的前置选择，"
            "在其基础上展开当前维度（pillar）的新设计，绝不与前置定调冲突，也不要把当前维度写成前置维度的重复复述。"
            if upstream_block
            else ""
        )
        sys_prompt = (
            "你是极具想象力的独立游戏创意策划。根据给定的「维度 + 切入角度」与用户题材自由发散，给出真正令人眼前一亮、绝不雷同的游戏创意点子。"
            f"{upstream_rule}"
            "若本维度融合区（tray_cards）里已有挑好的候选牌，可自然与之互补碰撞，但绝不重复既有机制。"
            "严格返回 JSON：{title, pitch, card_role_hint, core_verb, tension_tradeoff, angle_hook}；"
            "其中 pitch 必须是一句 24~38 字精炼有力的核心点子（说清体验钩子与张力，零废话）；总字数<=180字。"
        )
        payload: Dict[str, Any] = {
            "project_id": boundary.project_id,
            "project_name": boundary.project_name,
            "seed_idea": boundary.seed_idea,
            "negatives": boundary.negatives,
            "pillar": pillar,
            "upstream_pillar_summary": upstream_block or upstream_pillar_summary,
            "upstream_locked_pillars": upstream_list,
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
            "好玩但略超体量的标 YELLOW 并附 1 句缩水可行改法；其余标 GREEN。"
            '严格只输出一个合法 JSON 对象：{"screen_results": [{"card_id": str, "feasibility": "GREEN"|"YELLOW"|"RED", '
            '"target_audience": str, "ten_sec_hook": str, "screen_note": str, "yellow_shrink_plan": str|null}]}。'
            "card_id 必须原样保留输入卡片的 card_id。"
        ),
        {
            "scope_tier": boundary.scope_tier,
            "negatives": boundary.negatives,
            "pillar": pillar,
            "upstream_locked_pillars": upstream_list,
            "cards": [c.model_dump(mode="json") for c in cards],
        },
    )
    if not screen_resp.ok:
        raise DeliberationError("ERR_STEP1_SCREEN_FAILED", screen_resp.error_message)

    screen_map = {str(r["card_id"]): r for r in screen_resp.payload.get("screen_results", []) if isinstance(r, dict) and r.get("card_id")}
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

    # 更新本维度已看视角列表（若发生满池回绕，则从本批重新计起）
    next_seen: List[str] = [] if wrapped else list(seen_angle_ids or [])
    seen_set = set(next_seen)
    for c in cards:
        if c.angle_id != "REF-00" and c.angle_id not in seen_set:
            next_seen.append(c.angle_id)
            seen_set.add(c.angle_id)

    return PillarIdeationState(
        pillar=pillar,
        reroll_count=reroll_count,
        cards=cards,
        destroyed_red_ids=destroyed_red_ids,
        tray_cards=tray_list,
        seen_angle_ids=next_seen,
    )


def _run_fusion_over_cards(
    selected_cards: List[IdeaCard],
    *,
    pillar_label: PillarName,
    registry: AdapterRegistry,
    max_cards: int = 4,
    upstream_locked_pillars: Optional[Sequence[Dict[str, Any]]] = None,
) -> FusionCheckResult:
    """通用的 1~max_cards 张卡片两两融合检验（支持同维度跨 Roll 融合，并校验与前置锁定维度的承接一致性）。"""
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
    expected_pairs = len(selected_cards) * (len(selected_cards) - 1) // 2
    resp = judge.invoke(
        "step1_fusion_check",
        (
            "你是两两融合兼容判官。遍历全部 C(N,2) 卡片组合（可跨同维度多次 Roll 挑出的牌），"
            "并结合已锁定的前置维度（若有），对每一对给出 verdict："
            "COMPATIBLE | ADAPTABLE（附 1 句融合边界约束 adaptation_constraint）| INCOMPATIBLE。"
            '严格只输出一个合法 JSON 对象，不要输出 Markdown 或其他文字：'
            '{"pair_results": [{"pair": ["CARD_ID_A", "CARD_ID_B"], "verdict": "COMPATIBLE"|"ADAPTABLE"|"INCOMPATIBLE", '
            '"reason": str, "adaptation_constraint": str|null}]}。'
            f"要求：pair 必须填输入卡片的精确 card_id，pair_results 数量必须精确为 {expected_pairs} 组。"
        ),
        {
            "pillar": pillar_label,
            "upstream_locked_pillars": list(upstream_locked_pillars or []),
            "selected_cards": [c.model_dump(mode="json") for c in selected_cards],
        },
    )
    if not resp.ok:
        raise DeliberationError("ERR_STEP1_FUSION_FAILED", resp.error_message)

    title_to_id = {c.title: c.card_id for c in selected_cards}
    pair_results: List[FusionPairResult] = []
    for pr in resp.payload.get("pair_results", []):
        if not isinstance(pr, dict):
            continue
        v = str(pr.get("verdict", "COMPATIBLE")).upper()
        if v not in ("COMPATIBLE", "ADAPTABLE", "INCOMPATIBLE"):
            v = "COMPATIBLE"
        raw_pair = [title_to_id.get(str(x), str(x)) for x in pr.get("pair", [])]
        ac = pr.get("adaptation_constraint")
        pair_results.append(
            FusionPairResult(
                pair=raw_pair,
                verdict=v,  # type: ignore[arg-type]
                reason=str(pr.get("reason", "")),
                adaptation_constraint=str(ac) if ac is not None else None,
            )
        )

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
    pillar_label: Optional[PillarName] = None,
    upstream_locked_pillars: Optional[Sequence[Dict[str, Any]]] = None,
) -> FusionCheckResult:
    """本维度融合区两两检验（从当前维度多次 Roll 挑入融合区的卡片中选 1~4 张组合检验，并校验上游维度承接）。"""
    clean_ids = list(dict.fromkeys(selected_card_ids))
    card_map = {c.card_id: c for c in tray_cards}
    selected_cards: List[IdeaCard] = []
    for cid in clean_ids:
        c = card_map.get(cid)
        if c is None:
            raise DeliberationError("ERR_STEP1_CARD_NOT_FOUND", f"融合区中未找到卡片 {cid}。")
        selected_cards.append(c)

    resolved_pillar: PillarName = pillar_label or (selected_cards[0].pillar if selected_cards else "gameplay")
    return _run_fusion_over_cards(
        selected_cards,
        pillar_label=resolved_pillar,
        registry=registry,
        max_cards=4,
        upstream_locked_pillars=upstream_locked_pillars,
    )
