from __future__ import annotations

import os
import random
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .adapters.base import AdapterRegistry
from .live_chat import LiveEmitter, safe_emit
from .plain_language import (
    HUMAN_DIRECTIVES_PROMPT_RULE,
    MICRO_2D_IDEATION_EXEMPTION_RULE,
    MICRO_2D_SCOPE_GUARD_RULE,
    micro_2d_rule,
)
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


PILLAR_PROFILES: Dict[PillarName, Dict[str, str]] = {
    "gameplay": {
        "zh_name": "玩法",
        "role_title": "独立游戏核心玩法与机制策划",
        "scope_focus": "只设计「玩法机制、核心交互循环、规则约束与博弈代价」（玩家怎么操作、系统怎么反馈、风险与收益如何权衡）。",
        "forbid_bleed": "严禁写成剧情大纲、人物对白、画风美术描述或音乐风格；严禁只写抽象主题口号而缺少可玩规则。",
        "pitch_spec": "一句 24~38 字精炼有力的核心玩法点子（说清玩家怎么玩与博弈张力）",
        "core_verb_spec": "玩家核心操作动词与交互循环（具体可操作动作）",
        "tension_spec": "核心博弈代价与风险权衡（贪心收益 vs 失控惩罚）",
        "hook_spec": "这个玩法机制最抓人的爽点或反差记忆点",
        "judge_role": "玩法可行性与机制判官",
        "judge_criteria": (
            "审查每张「玩法」卡片：1) 拦下超体量卡（如开放世界/复杂3D联机）和无博弈的“点下一步”伪玩法卡标 RED；"
            "2) 拦下跑偏写成纯剧情大纲或纯画风描述、缺少实际交互机制的越界卡标 RED；"
            "3) 好玩但略超体量的标 YELLOW 并附 1 句缩水改法；其余标 GREEN。"
        ),
        "fusion_criteria": "评估同一批「玩法」卡片的机制组合兼容性：检查核心循环、操作节奏与规则代价叠加后是否自洽、是否过载冲突。",
        "guard_missing_msg": "$0 护栏拦截：玩法卡缺少核心操作循环或博弈代价骨架。",
    },
    "narrative": {
        "zh_name": "叙事",
        "role_title": "独立游戏叙事总监与剧作家",
        "scope_focus": "只设计「叙事结构、叙述视角/不可靠叙述、人物关系、讽刺或情感母题、抉择张力与结局余味」。",
        "forbid_bleed": (
            "严禁编造具体玩法机制（如严禁写成弹反、俄罗斯方块、网格拼装、卡牌构筑、数值走钢丝等系统玩法）！"
            "严禁写美术画风/色板或音频配器！本卡片只谈故事怎么讲、谁来讲、戏剧冲突与讽刺/情感力量在哪里。"
        ),
        "pitch_spec": "一句 24~38 字精炼有力的叙事概念（说清讲述方式、核心冲突与情感/讽刺锋芒）",
        "core_verb_spec": "叙事结构与叙述视角（如倒叙、罗生门、不可靠自述、群像接力等具体讲法）",
        "tension_spec": "核心戏剧冲突与价值两难（人物内心挣扎、立场撕裂或讽刺张力）",
        "hook_spec": "最戳心的叙事钩子、潜台词或反转余味",
        "judge_role": "叙事剧作与体量判官",
        "judge_criteria": (
            "审查每张「叙事」卡片（严禁拿玩法操作标准苛责叙事卡！）："
            "1) 拦下文本分支爆炸超体量（如上百条主线结局）或空洞鸡汤无戏剧冲突的卡标 RED；"
            "2) 拦下严重越界写成纯动作/拼图/弹反等玩法机制而缺乏叙事结构的卡标 RED；"
            "3) 叙事构想出色但篇幅略超体量的标 YELLOW 并附 1 句精简场景/视角数的落地建议；其余标 GREEN。"
        ),
        "fusion_criteria": "评估同一批「叙事」卡片的剧作组合兼容性：检查叙事结构、叙述视角、基调情绪与母题张力叠加后是否统一或互相冲淡。",
        "guard_missing_msg": "$0 护栏拦截：叙事卡缺少叙事结构/视角或核心戏剧张力。",
    },
    "art": {
        "zh_name": "美术",
        "role_title": "独立游戏美术总监与视觉概念设计师",
        "scope_focus": "只设计「2D/轻2.5D 视觉流派、材质与媒介肌理、色彩明暗方案、镜头构图、造型符号语言与动效演出风格」。",
        "forbid_bleed": (
            "严禁编造玩法机制（如操作循环、卡牌/战斗规则）！严禁编造剧情大纲、人物台词或配乐音效！"
            "本卡片只谈玩家第一眼看到什么画风、材质、颜色、构图与视觉情绪反差。"
        ),
        "pitch_spec": "一句 24~38 字精炼有力的视觉定调（说清画风媒介、色板构图与视觉情绪冲击）",
        "core_verb_spec": "核心视觉语言：画风流派、材质肌理、构图镜头与造型特征",
        "tension_spec": "色彩明暗方案与视觉反差张力（如冷灰压抑 vs 刺目警示红、精致表象 vs 涂鸦崩坏）",
        "hook_spec": "一眼就能记住的标志性视觉符号或动效演出记忆点",
        "judge_role": "2D 风格化美术与资产体量判官",
        "judge_criteria": (
            "审查每张「美术」卡片（严禁拿玩法操作标准苛责美术卡！）："
            "1) 拦下违背 2D/轻 2.5D 体量的写实 3D/海量逐帧手绘动画重资产方案标 RED；"
            "2) 拦下严重越界写成玩法规则或剧情大纲、缺乏具体视觉风格与材质描述的卡标 RED；"
            "3) 视觉出彩但资产量略高的标 YELLOW 并附 1 句低资产复用/剪影/抽帧落地建议；其余标 GREEN。"
        ),
        "fusion_criteria": "评估同一批「美术」卡片的视觉组合兼容性：检查媒介肌理、色板明暗、构图镜头与造型语言叠加后是否和谐统一或风格打架。",
        "guard_missing_msg": "$0 护栏拦截：美术卡缺少视觉风格/材质描述或色彩反差定位。",
    },
    "audio": {
        "zh_name": "音频",
        "role_title": "独立游戏音频总监与声音设计师",
        "scope_focus": "只设计「听觉美学风格、配器与音色采样、声场空间感、情绪反差与留白、交互听觉符号与人声质感」。",
        "forbid_bleed": (
            "严禁编造玩法机制与系统规则！严禁编造剧情分支或美术画风！"
            "本卡片只谈耳朵听到什么声音、配器采样、空间混响与听觉情绪反差。"
        ),
        "pitch_spec": "一句 24~38 字精炼有力的听觉定调（说清音色配器、声场氛围与情绪反差）",
        "core_verb_spec": "核心听觉语言：配器音色、日常采样与声场空间质感",
        "tension_spec": "听觉情绪反差、动态分层或静音留白张力",
        "hook_spec": "过耳难忘的标志性听觉符号或声音隐喻",
        "judge_role": "独立游戏音频美学与制作体量判官",
        "judge_criteria": (
            "审查每张「音频」卡片（严禁拿玩法操作标准苛责音频卡！）："
            "1) 拦下需要庞大交响乐团实录或海量全语音配音的超体量方案标 RED；"
            "2) 拦下严重越界写成玩法规则或剧情大纲、缺乏具体声音设计描述的卡标 RED；"
            "3) 声音构想出彩但音轨/采样量略高的标 YELLOW 并附 1 句模块化循环/拟声精简建议；其余标 GREEN。"
        ),
        "fusion_criteria": "评估同一批「音频」卡片的听觉组合兼容性：检查配器音色、声场混响、动态层次与情绪反差叠加后是否浑浊冲突。",
        "guard_missing_msg": "$0 护栏拦截：音频卡缺少配器声场描述或听觉反差设计。",
    },
}


def _format_upstream_prompt_block(upstream_locked_pillars: Sequence[Dict[str, Any]], fallback_summary: str = "") -> str:
    if upstream_locked_pillars:
        lines: List[str] = []
        for idx, up in enumerate(upstream_locked_pillars, 1):
            p_name = str(up.get("pillar", ""))
            p_zh = PILLAR_PROFILES.get(p_name, {}).get("zh_name", p_name)  # type: ignore[arg-type]
            summary = up.get("locked_summary", "")
            cards = up.get("locked_cards", []) or []
            card_desc = "；".join(
                f"「{c.get('title', '')}」({c.get('pitch') or c.get('core_verb', '')})"
                for c in cards
            )
            cons = up.get("constraints", []) or []
            cons_txt = f"；融合约束：{'；'.join(cons)}" if cons else ""
            lines.append(f"已锁定前置维度{idx}【{p_zh}】：{card_desc or summary}{cons_txt}")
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
    emit: Optional[LiveEmitter] = None,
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

    profile = PILLAR_PROFILES.get(pillar, PILLAR_PROFILES["gameplay"])
    p_zh = profile["zh_name"]
    use_inline_screen = (
        any(getattr(a, "mode", "mock") != "mock" for a in pool)
        and os.environ.get("STEP1_STRICT_EXTERNAL_SCREEN", "").strip() != "1"
    )
    upstream_rule = (
        f"前置维度已经定调（见 upstream_locked_pillars），请将其作为整部作品的基调语境与约束背景，"
        f"让你的「{p_zh}」方案与前置定调在气质和主题上自然呼应、服务同一款游戏；"
        f"但必须严守维度边界——绝不复述或改写前置维度的设计，绝不把其他维度的内容杂糅进当前「{p_zh}」卡片。"
        if upstream_block
        else ""
    )

    def _build_idea_card(
        idx: int,
        angle: AngleCard,
        adapter: Any,
        d: Dict[str, Any],
    ) -> IdeaCard:
        card_id = f"CARD-{pillar[:3].upper()}-R{reroll_count}-{idx + 1:02d}"
        role_hint = str(d.get("card_role_hint", "main"))
        if role_hint not in ("main", "rule_mutator", "flavor_plugin"):
            role_hint = "main"
        verb = str(d.get("core_verb", "")).strip()
        cost = str(d.get("tension_tradeoff", "")).strip()
        hook = str(d.get("angle_hook", "")).strip()
        pitch = str(d.get("pitch", "")).strip() or f"{verb}；但{cost}"
        lvl = str(d.get("feasibility", "GREEN")).upper()
        if lvl not in ("GREEN", "YELLOW", "RED"):
            lvl = "GREEN"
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
            feasibility=lvl,  # type: ignore[arg-type]
            target_audience=str(d.get("target_audience", "")).strip(),
            ten_sec_hook=str(d.get("ten_sec_hook", "")).strip() or hook[:48],
            screen_note=str(d.get("screen_note", "")).strip(),
            yellow_shrink_plan=d.get("yellow_shrink_plan") if lvl == "YELLOW" else None,
        )

    ref_games = [
        a.value
        for a in (boundary.explicit_anchors or [])
        if a.key in ("对标参考游戏", "reference_game") and str(a.value).strip()
    ]
    art_styles = [
        str(a.value).strip()
        for a in (boundary.explicit_anchors or [])
        if a.key in ("美术风格", "art_style") and str(a.value).strip()
    ]
    locked_art_style = " / ".join(dict.fromkeys(art_styles))
    session_durations = [
        str(a.value).strip()
        for a in (boundary.explicit_anchors or [])
        if a.key in ("单局时长", "session_duration") and str(a.value).strip()
    ]
    locked_session_duration = " / ".join(dict.fromkeys(session_durations))
    anchors_brief = [
        {"key": a.key, "value": a.value, "source_quote": a.source_quote}
        for a in (boundary.explicit_anchors or [])
    ]
    ref_game_rule = (
        f"注意：用户指定了对标/参考游戏 {ref_games}。"
        "你必须将其识别为【游戏体验与机制对标对象】（即便名称带口语化或错别字，也应理解为同类代表作/参考作），"
        "提取该类游戏的核心循环、节奏与视觉观感来做创新变体，严禁将其拆成字面无关词或忽视对标关系！"
        if ref_games
        else ""
    )
    locked_art_rule = (
        f"硬约束：用户已明确锁定美术风格为「{locked_art_style}」。"
        "所有美术创意卡必须在该画风内部细分色板、轮廓线质感、动态/受击反馈与 UI 层次，"
        "严禁推翻或替换为写实、极简几何、冷峻剖面等冲突画风！"
        "随机视角词仅作构图或细节灵感，不可凌驾于已锁定画风之上。"
        if pillar == "art" and locked_art_style
        else ""
    )
    locked_duration_rule = (
        f"硬约束：用户已明确锁定单局时长为「{locked_session_duration}」。"
        "玩法卡必须围绕该时长设计 3 秒上手→高频正反馈→核心抉择→干脆结算重开的紧凑微循环，"
        "严禁硬塞重度长局系统。"
        if pillar == "gameplay" and locked_session_duration
        else ""
    )
    refine_angle_rule = (
        "模式说明（refine 细化模式）：所选视角卡仅作为「细化切入点建议（非硬性模板）」，"
        "请优先忠于用户原始种子、对标参考游戏与已锁定锚点，绝不可为了迎合随机视角而扭曲核心题材或推翻锁定设定！"
        if boundary.ideation_mode == "refine"
        else ""
    )
    micro_rule = micro_2d_rule(
        boundary.scope_tier,
        f"{MICRO_2D_SCOPE_GUARD_RULE}{MICRO_2D_IDEATION_EXEMPTION_RULE}",
    )

    def _draw_one(idx: int, angle: AngleCard, refine_variant: Optional[str]) -> IdeaCard:
        adapter = pool[idx % len(pool)]
        screen_hint = (
            '同时附带简短自检字段：feasibility("GREEN"|"YELLOW"|"RED"), screen_note(一句话评价), yellow_shrink_plan(仅YELLOW填1句缩水建议，否则null)。'
            if use_inline_screen
            else ""
        )
        sys_prompt = (
            f"你是极具想象力的{profile['role_title']}。当前正在进行【{p_zh} ({pillar})】单一维度的离散发散抽卡。"
            f"职责边界：{profile['scope_focus']}"
            f"严格越界禁令：{profile['forbid_bleed']}"
            f"{upstream_rule}"
            f"{ref_game_rule}"
            f"{locked_art_rule}"
            f"{locked_duration_rule}"
            f"{refine_angle_rule}"
            f"{micro_rule}"
            f"若本维度融合区（tray_cards）里已有挑好的同维候选牌，可与之形成同维度互补，但绝不雷同。"
            "严格返回 JSON：{title, pitch, card_role_hint, core_verb, tension_tradeoff, angle_hook"
            + (", feasibility, screen_note, yellow_shrink_plan" if use_inline_screen else "")
            + "}；"
            f"各字段在本【{p_zh}】维度中的精确含义："
            f"pitch={profile['pitch_spec']}；"
            f"core_verb={profile['core_verb_spec']}；"
            f"tension_tradeoff={profile['tension_spec']}；"
            f"angle_hook={profile['hook_spec']}；"
            f"{screen_hint}"
            "简洁直接输出，单卡总字数<=150字。"
        )
        payload: Dict[str, Any] = {
            "project_id": boundary.project_id,
            "project_name": boundary.project_name,
            "seed_idea": boundary.seed_idea,
            "ideation_mode": boundary.ideation_mode,
            "explicit_anchors": anchors_brief,
            "reference_games": ref_games,
            "locked_art_style": locked_art_style,
            "locked_session_duration": locked_session_duration,
            "negatives": boundary.negatives,
            "pillar": pillar,
            "upstream_pillar_summary": upstream_block or upstream_pillar_summary,
            "upstream_locked_pillars": upstream_list,
            "tray_cards": tray_brief,
            "angle": angle.model_dump(mode="json"),
            "reroll_count": reroll_count,
            "refine_variant": refine_variant,
            **({"scope_tier": boundary.scope_tier} if micro_rule else {}),
        }
        resp = adapter.invoke("step1_draw_card", sys_prompt, payload)
        if not resp.ok:
            # 单个发牌手通道失败（如上游 403/断连）时换池内其他模型补抽，
            # 不让一家通道拖死整轮抽卡；全部失败才报错。
            for alt in pool:
                if alt is adapter:
                    continue
                resp = alt.invoke("step1_draw_card", sys_prompt, payload)
                if resp.ok:
                    return _build_idea_card(idx, angle, alt, resp.payload)
            raise DeliberationError("ERR_STEP1_DRAW_FAILED", resp.error_message)
        return _build_idea_card(idx, angle, adapter, resp.payload)

    def _draw_group(adapter_idx: int, group_items: List[Tuple[int, AngleCard, Optional[str]]]) -> List[Tuple[int, IdeaCard]]:
        adapter = pool[adapter_idx]
        # Mock 或单张任务直接走单卡接口，保证测试与单卡行为 100% 兼容
        if len(group_items) == 1 or getattr(adapter, "mode", "mock") == "mock":
            return [(idx, _draw_one(idx, ang, rv)) for idx, ang, rv in group_items]

        n_cards = len(group_items)
        sys_prompt = (
            f"你是极具想象力的{profile['role_title']}。当前正在进行【{p_zh} ({pillar})】单一维度的离散发散抽卡。"
            f"职责边界：{profile['scope_focus']}"
            f"严格越界禁令：{profile['forbid_bleed']}"
            f"{upstream_rule}"
            f"{ref_game_rule}"
            f"{locked_art_rule}"
            f"{locked_duration_rule}"
            f"{refine_angle_rule}"
            f"{micro_rule}"
            f"请严格按输入 angles 列表的顺序，一次性产出 {n_cards} 张彼此气质迥异、绝不雷同的【{p_zh}】卡片。"
            '严格只输出一个合法 JSON 对象：{"cards": [{"angle_id": str, "title": str, "pitch": str, '
            '"card_role_hint": "main"|"rule_mutator"|"flavor_plugin", "core_verb": str, '
            '"tension_tradeoff": str, "angle_hook": str, "feasibility": "GREEN"|"YELLOW"|"RED", '
            '"screen_note": str, "yellow_shrink_plan": str|null}]}。'
            f"各字段在本【{p_zh}】维度中的精确含义："
            f"pitch={profile['pitch_spec']}；"
            f"core_verb={profile['core_verb_spec']}；"
            f"tension_tradeoff={profile['tension_spec']}；"
            f"angle_hook={profile['hook_spec']}；"
            "每张卡简洁有力，<=140字，不要长篇解释。"
        )
        angles_payload = [
            {
                "angle_id": ang.angle_id,
                "dimension": ang.dimension,
                "name": ang.name,
                "prompt_hint": ang.prompt_hint,
                "is_wildcard": ang.is_wildcard,
                **({"refine_variant": rv} if rv else {}),
            }
            for _, ang, rv in group_items
        ]
        payload: Dict[str, Any] = {
            "project_name": boundary.project_name,
            "seed_idea": boundary.seed_idea,
            "ideation_mode": boundary.ideation_mode,
            "explicit_anchors": anchors_brief,
            "reference_games": ref_games,
            "locked_art_style": locked_art_style,
            "locked_session_duration": locked_session_duration,
            "scope_tier": boundary.scope_tier,
            "negatives": boundary.negatives,
            "pillar": pillar,
            "upstream_summary": upstream_block or upstream_pillar_summary,
            "tray_cards": tray_brief,
            "angles": angles_payload,
            "reroll_count": reroll_count,
        }
        resp = adapter.invoke("step1_draw_cards_batch", sys_prompt, payload)
        raw_cards: List[Dict[str, Any]] = []
        if resp.ok and isinstance(resp.payload, dict):
            cand = resp.payload.get("cards") or resp.payload.get("items") or resp.payload.get("results") or []
            if isinstance(cand, list):
                raw_cards = [x for x in cand if isinstance(x, dict)]

        by_angle_id: Dict[str, Dict[str, Any]] = {}
        for rc in raw_cards:
            aid = str(rc.get("angle_id", "")).strip()
            if aid and aid not in by_angle_id:
                by_angle_id[aid] = rc

        out: List[Tuple[int, IdeaCard]] = []
        used_raw_indices: set[int] = set()
        for pos, (idx, ang, rv) in enumerate(group_items):
            matched = by_angle_id.get(ang.angle_id)
            if matched is None:
                # 若模型未原样回填 angle_id，按顺序匹配未被占用的卡片
                if pos < len(raw_cards) and pos not in used_raw_indices:
                    matched = raw_cards[pos]
                    used_raw_indices.add(pos)
            else:
                for ri, rc in enumerate(raw_cards):
                    if rc is matched:
                        used_raw_indices.add(ri)
                        break
            if matched is not None and (matched.get("title") or matched.get("pitch")):
                out.append((idx, _build_idea_card(idx, ang, adapter, matched)))
            else:
                # 兜底单卡补抽，确保永远不缺卡
                out.append((idx, _draw_one(idx, ang, rv)))
        return out

    # 按异构发牌手分组：3 家模型各自 1 次批量请求并发执行（6 卡仅需 3 次并行请求，单模型并发严格为 1）
    groups: Dict[int, List[Tuple[int, AngleCard, Optional[str]]]] = {}
    for i, (ang, rv) in enumerate(chosen):
        groups.setdefault(i % len(pool), []).append((i, ang, rv))

    safe_emit(
        emit,
        "lead_designer",
        "",
        kind="phase",
        step="step1",
        text=f"开始「{p_zh}」维度头脑风暴，三位成员正从不同视角切入构思…",
        tag=f"{p_zh}抽卡",
    )
    for a_idx, g_items in groups.items():
        adp = pool[a_idx]
        dims_str = "、".join(dict.fromkeys(ang.name for _, ang, _ in g_items))
        safe_emit(
            emit,
            f"card_pool:{a_idx}",
            adp,
            kind="typing",
            step="step1",
            text=f"正在围绕「{dims_str}」构思「{p_zh}」点子…",
        )

    def _run_group_with_idx(a_idx: int, g_items: List[Tuple[int, AngleCard, Optional[str]]]) -> Tuple[int, List[Tuple[int, IdeaCard]]]:
        return a_idx, _draw_group(a_idx, g_items)

    indexed_cards: List[Tuple[int, IdeaCard]] = []
    with ThreadPoolExecutor(max_workers=max(1, min(6, len(groups)))) as ex:
        futs = [ex.submit(_run_group_with_idx, a_idx, g_items) for a_idx, g_items in groups.items()]
        for f in as_completed(futs):
            a_idx, group_out = f.result()
            indexed_cards.extend(group_out)
            adp = pool[a_idx]
            titles = "、".join(f"《{c.title}》" for _, c in group_out)
            sample_pitch = group_out[0][1].pitch if group_out else ""
            safe_emit(
                emit,
                f"card_pool:{a_idx}",
                adp,
                kind="message",
                step="step1",
                text=f"我拟好了 {titles}：{sample_pitch}",
                tag=f"{p_zh}出牌",
            )
    indexed_cards.sort(key=lambda pair: pair[0])
    cards = [c for _, c in indexed_cards]

    destroyed_red_ids: List[str] = []
    if use_inline_screen:
        # 实时 API 模式：已由发牌阶段内联初筛 + $0 确定性护栏，省去额外一轮串行判官等待（跨卡严审留给融合检验与 Step 2 评审）
        overscope_kw = ("开放世界", "3a大作", "大型mmo", "mmorpg", "写实3d", "全语音配音", "交响乐团实录")
        for c in cards:
            if not c.core_verb or not c.tension_tradeoff:
                c.feasibility = "RED"
                c.screen_note = profile["guard_missing_msg"]
                c.destroyed_by_guard = True
                destroyed_red_ids.append(c.card_id)
                continue
            blob = f"{c.title} {c.pitch} {c.core_verb} {c.tension_tradeoff}".lower()
            if boundary.scope_tier != "full_commercial_2d" and any(kw in blob for kw in overscope_kw):
                c.feasibility = "RED"
                c.screen_note = "$0 护栏拦截：方案超出 2D/轻 2.5D 独立体量边界。"
                c.destroyed_by_guard = True
                destroyed_red_ids.append(c.card_id)
                continue
            if c.feasibility == "RED":
                c.destroyed_by_guard = True
                destroyed_red_ids.append(c.card_id)
            elif not c.screen_note:
                c.screen_note = "体量可控，可直接落地。" if c.feasibility == "GREEN" else "创意出彩，建议精简范围后落地。"
    else:
        # Mock / 显式严格二次筛查模式：保留独立判官批量审校
        judge = registry.get("feasibility_and_fusion_judge")
        screen_resp = judge.invoke(
            "step1_screen_cards",
            (
                f"你是{profile['judge_role']}，当前只审核【{p_zh} ({pillar})】维度的卡片。"
                f"{profile['judge_criteria']}"
                f"{micro_rule}"
                '严格只输出一个合法 JSON 对象：{"screen_results": [{"card_id": str, "feasibility": "GREEN"|"YELLOW"|"RED", '
                '"target_audience": str, "ten_sec_hook": str, "screen_note": str, "yellow_shrink_plan": str|null}]}。'
                "card_id 必须原样保留输入卡片的 card_id。"
            ),
            {
                "scope_tier": boundary.scope_tier,
                "negatives": boundary.negatives,
                "pillar": pillar,
                "locked_art_style": locked_art_style,
                "locked_session_duration": locked_session_duration,
                "upstream_locked_pillars": upstream_list,
                "cards": [c.model_dump(mode="json") for c in cards],
            },
        )
        if not screen_resp.ok:
            raise DeliberationError("ERR_STEP1_SCREEN_FAILED", screen_resp.error_message)

        screen_map = {str(r["card_id"]): r for r in screen_resp.payload.get("screen_results", []) if isinstance(r, dict) and r.get("card_id")}

        for c in cards:
            if not c.core_verb or not c.tension_tradeoff:
                c.feasibility = "RED"
                c.screen_note = profile["guard_missing_msg"]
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


PILLAR_FUSION_RULES: Dict[PillarName, Dict[str, Any]] = {
    "gameplay": {
        "mode": "primary_modifier",
        "mode_label": "主次挂载（主玩法 + 副机制插件）",
        "requires_primary": True,
        "primary_role": "核心主玩法",
        "secondary_role": "副机制插件",
        "judge_instruction": (
            "玩法融合采用「1 张核心主玩法 + 0~2 张副机制插件」的主次挂载架构："
            "主玩法定死玩家核心操作循环，副卡必须降格为规则修饰器/代价插件/节奏变体附着在主循环上。"
            "重点审查：副机制叠加后是否导致双核打架、操作过载或喧宾夺主；并合成一句融合后的完整玩法定调。"
        ),
    },
    "narrative": {
        "mode": "facet_weave",
        "mode_label": "切面编织（结构 × 视角 × 母题）",
        "requires_primary": False,
        "primary_role": "叙事切面",
        "secondary_role": "叙事切面",
        "judge_instruction": (
            "叙事融合采用「多切面正交编织」架构（不强制分主副插件）："
            "把选中的不同叙事切面（如叙事结构、叙述视角、关系冲突、讽刺母题、潜台词手法）编织成一个统一的故事骨架。"
            "重点审查：情绪基调是否撕裂、主题焦点是否被稀释、视角与结构能否自洽；并直接编织出一段完整的融合叙事定调。"
        ),
    },
    "art": {
        "mode": "base_expression",
        "mode_label": "基底 + 表现层（画风基底 × 色彩/镜头/演出）",
        "requires_primary": True,
        "primary_role": "画风基底",
        "secondary_role": "表现强化层",
        "judge_instruction": (
            "美术融合采用「1 张唯一画风基底 + 0~2 张表现强化层」的分层架构："
            "基底卡定死核心材质与美术流派，其余卡作为色彩明暗反差、镜头构图或动效演出叠在基底上。"
            "重点审查：是否存在两种互斥画风硬拼成“缝合怪”、以及 2D 资产制作量是否超标；并合成一句统一美术定调。"
        ),
    },
    "audio": {
        "mode": "bed_accent",
        "mode_label": "底色 + 点缀层（声景底色 × 听觉反差/符号）",
        "requires_primary": True,
        "primary_role": "声景底色",
        "secondary_role": "听觉点缀层",
        "judge_instruction": (
            "音频融合采用「1 张唯一声景底色 + 0~2 张听觉反差/交互符号层」的混音分层架构："
            "底色卡定死基础配器与空间氛围，其余卡作为高潮切轨、静音留白或标志性听觉符号叠加上去。"
            "重点审查：听觉层次是否浑浊打架、能否模块化循环低成本落地；并合成一句统一听觉定调。"
        ),
    },
}


def _default_role_breakdown(
    selected_cards: List[IdeaCard],
    pillar_label: PillarName,
    primary_id: Optional[str],
) -> List[Dict[str, str]]:
    rule = PILLAR_FUSION_RULES.get(pillar_label, PILLAR_FUSION_RULES["gameplay"])
    out: List[Dict[str, str]] = []
    for idx, c in enumerate(selected_cards):
        if rule["requires_primary"]:
            is_pri = (c.card_id == primary_id) if primary_id else (idx == 0)
            role = rule["primary_role"] if is_pri else rule["secondary_role"]
        else:
            role = c.dimension or c.angle_name or rule["primary_role"]
        out.append({"card_id": c.card_id, "title": c.title, "role": role})
    return out


def _default_synthesized_pitch(
    selected_cards: List[IdeaCard],
    pillar_label: PillarName,
    primary_id: Optional[str],
) -> Tuple[str, str]:
    if len(selected_cards) == 1:
        c = selected_cards[0]
        return c.title, c.pitch or f"{c.core_verb}；{c.tension_tradeoff}"
    rule = PILLAR_FUSION_RULES.get(pillar_label, PILLAR_FUSION_RULES["gameplay"])
    if rule["requires_primary"]:
        pri = next((c for c in selected_cards if c.card_id == primary_id), selected_cards[0])
        subs = [c for c in selected_cards if c.card_id != pri.card_id]
        sub_names = "、".join(f"「{c.title}」" for c in subs)
        title = f"{pri.title} × {'·'.join(c.title[:6] for c in subs)}"[:28]
        pitch = f"以「{pri.title}」作为{rule['primary_role']}（{pri.pitch or pri.core_verb}），叠加{sub_names}作为{rule['secondary_role']}。"
        return title, pitch
    title = " × ".join(c.title[:8] for c in selected_cards[:3])[:28]
    facets = "；".join(f"以「{c.title}」承接{c.dimension or '切面'}" for c in selected_cards)
    return title, f"将多维叙事切面编织成一体：{facets}。"


def _run_fusion_over_cards(
    selected_cards: List[IdeaCard],
    *,
    pillar_label: PillarName,
    registry: AdapterRegistry,
    max_cards: int = 4,
    upstream_locked_pillars: Optional[Sequence[Dict[str, Any]]] = None,
    primary_card_id: Optional[str] = None,
    human_directives: Optional[Sequence[str]] = None,
    locked_art_style: str = "",
    locked_session_duration: str = "",
    reference_games: Optional[Sequence[str]] = None,
    ideation_mode: str = "",
    scope_tier: str = "",
    emit: Optional[LiveEmitter] = None,
) -> FusionCheckResult:
    """四维度专属融合检验（玩法主次挂载 / 叙事切面编织 / 美术基底+表现 / 音频底色+点缀）并输出融合定调预览。"""
    if not selected_cards:
        raise DeliberationError("ERR_STEP1_EMPTY_SELECTION", "请至少选择 1 张卡片。")
    if len(selected_cards) > max_cards:
        raise DeliberationError("ERR_STEP1_TOO_MANY_CARDS", f"单次融合最多选择 {max_cards} 张卡片。")

    for c in selected_cards:
        if c.destroyed_by_guard or c.feasibility == "RED":
            raise DeliberationError("ERR_STEP1_RED_CARD_FORBIDDEN", f"卡片 {c.card_id} 已被拦截筛除，禁止选用。")

    f_profile = PILLAR_PROFILES.get(pillar_label, PILLAR_PROFILES["gameplay"])
    f_rule = PILLAR_FUSION_RULES.get(pillar_label, PILLAR_FUSION_RULES["gameplay"])
    f_zh = f_profile["zh_name"]
    foreign_cards = [c.card_id for c in selected_cards if c.pillar != pillar_label]
    if foreign_cards:
        raise DeliberationError(
            "ERR_STEP1_CROSS_PILLAR_FUSION_FORBIDDEN",
            f"禁止跨维度融合：当前为「{f_zh}」维度，只允许同维度卡片融合（检测到异维卡: {foreign_cards}）。",
        )

    # 需要主卡/基底的维度（玩法 / 美术 / 音频）：明确把主卡排在首位
    resolved_primary_id: Optional[str] = None
    ordered_cards = list(selected_cards)
    if f_rule["requires_primary"]:
        hit = next((c for c in ordered_cards if c.card_id == primary_card_id), None)
        pri = hit or ordered_cards[0]
        resolved_primary_id = pri.card_id
        ordered_cards = [pri, *[c for c in ordered_cards if c.card_id != pri.card_id]]

    selected_ids = [c.card_id for c in ordered_cards]
    default_roles = _default_role_breakdown(ordered_cards, pillar_label, resolved_primary_id)
    default_title, default_pitch = _default_synthesized_pitch(ordered_cards, pillar_label, resolved_primary_id)
    directives = [str(x).strip() for x in (human_directives or []) if str(x).strip()]

    if len(ordered_cards) == 1 and not directives:
        return FusionCheckResult(
            pillar=pillar_label,
            fusion_mode=f_rule["mode"],
            primary_card_id=resolved_primary_id,
            selected_card_ids=selected_ids,
            overall="COMPATIBLE",
            pair_results=[],
            synthesized_title=default_title,
            synthesized_pitch=default_pitch,
            role_breakdown=default_roles,
        )

    judge = registry.get("feasibility_and_fusion_judge")
    expected_pairs = len(ordered_cards) * (len(ordered_cards) - 1) // 2
    safe_emit(
        emit,
        "feasibility_and_fusion_judge",
        judge,
        kind="typing",
        step="step1",
        text=f"正在按「{f_rule['mode_label']}」检验所选「{f_zh}」卡片兼容性并合成定调…",
    )
    fusion_payload: Dict[str, Any] = {
        "pillar": pillar_label,
        "fusion_mode": f_rule["mode"],
        "primary_card_id": resolved_primary_id,
        "upstream_locked_pillars": list(upstream_locked_pillars or []),
        "selected_cards": [c.model_dump(mode="json") for c in ordered_cards],
        "human_directives": directives,
        "locked_art_style": locked_art_style,
        "locked_session_duration": locked_session_duration,
        "reference_games": list(reference_games or []),
        "ideation_mode": ideation_mode,
        **({"scope_tier": scope_tier} if scope_tier else {}),
    }
    fusion_anchor_rule = ""
    if pillar_label == "art" and locked_art_style:
        fusion_anchor_rule += (
            f"硬约束：用户已锁定美术风格为「{locked_art_style}」，融合定调必须在同一画风内部统合色板、线稿与演出层次，严禁替换或漂移成冲突画风！"
        )
    if pillar_label == "gameplay" and locked_session_duration:
        fusion_anchor_rule += (
            f"硬约束：用户已锁定单局时长为「{locked_session_duration}」，融合定调必须保持紧凑短局微循环，严禁塞入重度长局系统！"
        )
    if f_rule["requires_primary"]:
        fusion_payload["primary_card"] = ordered_cards[0].model_dump(mode="json")
        fusion_payload["secondary_cards"] = [c.model_dump(mode="json") for c in ordered_cards[1:]]
    micro_fusion_rule = micro_2d_rule(
        scope_tier,
        f"{MICRO_2D_SCOPE_GUARD_RULE}{MICRO_2D_IDEATION_EXEMPTION_RULE}",
    )

    resp = judge.invoke(
        "step1_fusion_check",
        (
            f"你是【{f_zh} ({pillar_label})】同维度融合判官与定调合稿专家。{f_rule['judge_instruction']}"
            f"{fusion_anchor_rule}"
            f"{micro_fusion_rule}"
            f"{HUMAN_DIRECTIVES_PROMPT_RULE}"
            f"遍历全部 C(N,2) 组「{f_zh}」卡片组合（严禁混入其他维度视角，仅把前置锁定维度作为气质背景参考），对每一对给出 verdict："
            "COMPATIBLE | ADAPTABLE（附 1 句同维度融合边界约束 adaptation_constraint）| INCOMPATIBLE。"
            "同时必须基于本维度融合结构，直接合成一个可读的「融合后新定调」（synthesized_title <= 18字，synthesized_pitch 35~75字）以及每张卡的 role_breakdown。"
            '严格只输出一个合法 JSON 对象，不要输出 Markdown 或其他文字：'
            '{"pair_results": [{"pair": ["CARD_ID_A", "CARD_ID_B"], "verdict": "COMPATIBLE"|"ADAPTABLE"|"INCOMPATIBLE", '
            '"reason": str, "adaptation_constraint": str|null}], '
            '"synthesized_title": str, "synthesized_pitch": str, '
            '"role_breakdown": [{"card_id": str, "title": str, "role": str}]}。'
            f"要求：pair 必须填输入卡片的精确 card_id，pair_results 数量必须精确为 {expected_pairs} 组。"
            "如果 human_directives 非空，必须把人类导演的补充想法直接体现进 synthesized_title / synthesized_pitch（允许改写定调与命名），"
            "不要原样照抄旧卡标题。"
        ),
        fusion_payload,
    )
    if not resp.ok:
        raise DeliberationError("ERR_STEP1_FUSION_FAILED", resp.error_message)

    title_to_id = {c.title: c.card_id for c in ordered_cards}
    raw_pairs_list = (
        resp.payload.get("pair_results")
        or resp.payload.get("pairs")
        or resp.payload.get("results")
        or []
    )
    pair_results: List[FusionPairResult] = []
    for pr in raw_pairs_list:
        if not isinstance(pr, dict):
            continue
        v = str(pr.get("verdict", "COMPATIBLE")).upper()
        if v not in ("COMPATIBLE", "ADAPTABLE", "INCOMPATIBLE"):
            v = "COMPATIBLE"
        pair_field = pr.get("pair") or pr.get("card_ids") or pr.get("cards") or []
        raw_pair = [title_to_id.get(str(x), str(x)) for x in pair_field]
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
            f"融合检验必须覆盖全部 C({len(ordered_cards)},2)={expected_pairs} 对组合，实际返回 {len(pair_results)} 对。",
        )

    if any(p.verdict == "INCOMPATIBLE" for p in pair_results):
        overall = "INCOMPATIBLE"
    elif any(p.verdict == "ADAPTABLE" for p in pair_results):
        overall = "ADAPTABLE"
    else:
        overall = "COMPATIBLE"

    synth_title = str(resp.payload.get("synthesized_title") or "").strip() or default_title
    synth_pitch = str(resp.payload.get("synthesized_pitch") or "").strip() or default_pitch
    raw_roles = resp.payload.get("role_breakdown")
    role_breakdown: List[Dict[str, str]] = []
    if isinstance(raw_roles, list) and raw_roles:
        for item in raw_roles:
            if not isinstance(item, dict):
                continue
            cid = title_to_id.get(str(item.get("card_id") or item.get("title") or ""), str(item.get("card_id") or ""))
            role_breakdown.append(
                {
                    "card_id": cid,
                    "title": str(item.get("title") or "").strip(),
                    "role": str(item.get("role") or "").strip(),
                }
            )
    if len(role_breakdown) != len(ordered_cards):
        role_breakdown = default_roles

    result_obj = FusionCheckResult(
        pillar=pillar_label,
        fusion_mode=f_rule["mode"],
        primary_card_id=resolved_primary_id,
        selected_card_ids=selected_ids,
        overall=overall,  # type: ignore[arg-type]
        pair_results=pair_results,
        synthesized_title=synth_title[:32],
        synthesized_pitch=synth_pitch,
        role_breakdown=role_breakdown,
    )
    verdict_zh = {"COMPATIBLE": "融合顺畅", "ADAPTABLE": "附条件融合", "INCOMPATIBLE": "存在冲突"}.get(overall, overall)
    safe_emit(
        emit,
        "feasibility_and_fusion_judge",
        judge,
        kind="message",
        step="step1",
        text=f"「{synth_title}」{verdict_zh}：{synth_pitch}",
        tag=f"{f_zh}融合",
    )
    return result_obj


def run_step1_fusion_check(
    pillar_state: PillarIdeationState,
    *,
    main_card_id: str,
    sub_card_ids: List[str],
    registry: AdapterRegistry,
    human_directives: Optional[Sequence[str]] = None,
    locked_art_style: str = "",
    locked_session_duration: str = "",
    reference_games: Optional[Sequence[str]] = None,
    ideation_mode: str = "",
    scope_tier: str = "",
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

    return _run_fusion_over_cards(
        selected_cards,
        pillar_label=pillar_state.pillar,
        registry=registry,
        max_cards=3,
        primary_card_id=main_card_id,
        human_directives=human_directives,
        locked_art_style=locked_art_style,
        locked_session_duration=locked_session_duration,
        reference_games=reference_games,
        ideation_mode=ideation_mode,
        scope_tier=scope_tier,
    )


def run_step1_tray_fusion_check(
    tray_cards: Sequence[IdeaCard],
    *,
    selected_card_ids: List[str],
    registry: AdapterRegistry,
    pillar_label: Optional[PillarName] = None,
    upstream_locked_pillars: Optional[Sequence[Dict[str, Any]]] = None,
    primary_card_id: Optional[str] = None,
    human_directives: Optional[Sequence[str]] = None,
    locked_art_style: str = "",
    locked_session_duration: str = "",
    reference_games: Optional[Sequence[str]] = None,
    ideation_mode: str = "",
    scope_tier: str = "",
    emit: Optional[LiveEmitter] = None,
) -> FusionCheckResult:
    """本维度融合区检验（按玩法/叙事/美术/音频各自融合规则校验并合成定调预览）。"""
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
        primary_card_id=primary_card_id,
        human_directives=human_directives,
        locked_art_style=locked_art_style,
        locked_session_duration=locked_session_duration,
        reference_games=reference_games,
        ideation_mode=ideation_mode,
        scope_tier=scope_tier,
        emit=emit,
    )
