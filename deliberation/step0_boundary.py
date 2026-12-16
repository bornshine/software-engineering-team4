from __future__ import annotations

import re
from typing import List, Optional

from .adapters.base import AdapterRegistry
from .live_chat import LiveEmitter, safe_emit
from .schemas import (
    DeliberationError,
    ExplicitAnchor,
    NarrativeWeightTier,
    PillarName,
    Step0Boundary,
    Step0FormInput,
)

ALL_PILLARS: List[PillarName] = ["narrative", "gameplay", "art", "audio"]
FORBIDDEN_3A_RE = re.compile(r"(3A|写实\s*3D|重\s*3D|次时代写实|UE5\s*开放世界|开放大世界\s*3D)", re.IGNORECASE)
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,48}$")


def sanitize_project_id(raw: str) -> str:
    slug = re.sub(r"[^a-z0-9_-]+", "-", raw.strip().lower()).strip("-_")
    if len(slug) < 2:
        import hashlib

        digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:6]
        slug = f"proj-{digest}"
    return slug[:48]


def _check_hard_flaws(seed: str, negatives: List[str], raw_paragraph: str) -> None:
    """极轻硬伤拦截：仅拦自相矛盾与明显突破中小体量（写实 3A 重 3D）。"""
    combined = f"{seed}\n{raw_paragraph}"
    # 1. 仅拦用户正面要求写实 3A 重 3D（排除出现在排雷禁忌或否定语境中的词）
    for match in FORBIDDEN_3A_RE.finditer(combined):
        prefix = combined[max(0, match.start() - 6) : match.start()]
        if not any(neg in prefix for neg in ("不", "禁", "拒绝", "别", "非")):
            raise DeliberationError(
                "ERR_STEP0_SCOPE_VIOLATION",
                f"检测到超出中小风格化 2D/轻 2.5D 体量的硬伤需求：'{match.group(0)}'。",
                {"matched": match.group(0)},
            )
    # 2. 极轻自相矛盾检查：正面核心词同时出现在 negatives
    neg_clean = [n.strip() for n in negatives if n.strip()]
    for neg in neg_clean:
        core = re.sub(r"^(禁止|不要|别做|拒绝|禁)", "", neg).strip()
        if len(core) >= 3 and core in seed and not any(w in seed[max(0, seed.find(core) - 4) : seed.find(core)] for w in ("不", "禁", "非", "别")):
            raise DeliberationError(
                "ERR_STEP0_SELF_CONTRADICTION",
                f"种子设想与排雷禁忌直接矛盾：同时正向提及并禁止「{core}」。",
                {"conflict_term": core},
            )


def _infer_lead_pillars_from_text(text: str) -> List[PillarName]:
    """当用户未手选主导支柱时，根据灵感语义动态推断前 1~2 个主导支柱及权重顺序。"""
    scores: dict[PillarName, int] = {"narrative": 0, "gameplay": 0, "art": 0, "audio": 0}
    rules: dict[PillarName, tuple[str, ...]] = {
        "narrative": ("剧情", "故事", "叙事", "悬疑", "对话", "结局", "角色", "推理", "记忆", "人物", "权谋", "真相", "怪谈"),
        "gameplay": ("玩法", "机制", "策略", "卡牌", "经营", "战斗", "解谜", "肉鸽", "roguelike", "模拟", "资源", "潜行", "动作", "循环"),
        "art": ("美术", "画风", "水墨", "像素", "视觉", "光影", "手绘", "美学", "色彩", "剪影", "氛围"),
        "audio": ("音乐", "音效", "节奏", "声音", "音游", "声景", "听觉", "旋律"),
    }
    lower = text.lower()
    for p, kws in rules.items():
        scores[p] = sum(1 for kw in kws if kw in lower)
    ranked = sorted(ALL_PILLARS, key=lambda p: (-scores[p], ALL_PILLARS.index(p)))
    if scores[ranked[0]] == 0:
        return ["gameplay", "narrative"]
    if scores[ranked[1]] > 0:
        return [ranked[0], ranked[1]]
    second: PillarName = "gameplay" if ranked[0] != "gameplay" else "narrative"
    return [ranked[0], second]


def run_step0_boundary(
    form: Step0FormInput,
    registry: AdapterRegistry,
    *,
    emit: Optional[LiveEmitter] = None,
) -> Step0Boundary:
    """
    Step 0 · 轻量定界入口：
    - 路径 A（form）：极简表单 $0 确定性直通；
    - 路径 B（natural_language）：只需填灵感段落，自动推断项目名、支柱权重与是否发散（diverge/refine），强制 source_quote 校验。
    """
    raw_para = form.raw_paragraph.strip()
    seed = form.seed_idea.strip()
    combined_source = raw_para or seed

    # 先保留用户是否显式手选了主导维度；未手选时自然语言模式优先由 AI 从灵感中判断最适合的 1~2 个维度
    user_picked_pillars: List[PillarName] = []
    if form.lead_pillars:
        for p in form.lead_pillars:
            if p not in user_picked_pillars:
                user_picked_pillars.append(p)
    if len(user_picked_pillars) > 4:
        raise DeliberationError("ERR_STEP0_INVALID_PILLARS", "优先方向最多选择 4 个（顺序即权重）。")

    lead_pillars: List[PillarName] = list(user_picked_pillars)
    negatives = [n.strip() for n in form.negatives if n.strip()]
    ideation_mode: str = "diverge" if form.ideation_mode == "auto" else form.ideation_mode
    explicit_anchors: List[ExplicitAnchor] = []
    open_slots: List[str] = []
    auto_name_hint = ""

    if form.input_mode == "natural_language":
        raw_para = raw_para or seed
        if not raw_para:
            raise DeliberationError("ERR_STEP0_EMPTY_INPUT", "请先输入你的游戏灵感段落。")
        adapter = registry.get("lead_designer")
        safe_emit(emit, "lead_designer", adapter, kind="typing", step="step0", text="正在阅读你的灵感段落，提炼核心设定与优先方向…")
        resp = adapter.invoke(
            "step0_parse_nl",
            (
                "你是轻量边界提取器。仅提取原文已明确说出口的约束，严禁脑补玩法；"
                "自动从 [narrative, gameplay, art, audio] 中判断最适合本作的 1~2 个主导维度（按优先级排序返回 recommended_lead_pillars），"
                "并自动判断灵感成熟度推荐 diverge 或 refine。"
                '严格只输出一个合法 JSON 对象：{"seed_idea": str, "suggested_project_name": str, "negatives": [str], '
                '"explicit_anchors": [{"key": str, "value": str, "source_quote": str}], '
                '"open_slots_for_step1": [str], "recommended_ideation_mode": "diverge"|"refine", '
                '"recommended_lead_pillars": ["gameplay"|"narrative"|"art"|"audio"]}。'
                "注意：explicit_anchors 中每条 source_quote 必须是 raw_paragraph 的原封不动逐字子串（若无则传 []）。"
            ),
            {"raw_paragraph": raw_para, "scope_tier": form.scope_tier, "lead_pillars": user_picked_pillars or None},
        )
        if not resp.ok:
            raise DeliberationError("ERR_ADAPTER_FAILED", resp.error_message)
        parsed = resp.payload
        seed = str(parsed.get("seed_idea", "")).strip() or raw_para[:40]
        auto_name_hint = str(parsed.get("suggested_project_name", "")).strip()
        if not lead_pillars:
            ai_pillars: List[PillarName] = []
            for p in parsed.get("recommended_lead_pillars", []):
                if p in ALL_PILLARS and p not in ai_pillars:
                    ai_pillars.append(p)  # type: ignore[arg-type]
            lead_pillars = ai_pillars[:2] if ai_pillars else _infer_lead_pillars_from_text(combined_source)
        if not negatives:
            negatives = [str(x).strip() for x in parsed.get("negatives", []) if str(x).strip()]
        for item in parsed.get("explicit_anchors", []):
            quote = str(item.get("source_quote", "")).strip()
            if not quote or quote not in raw_para:
                raise DeliberationError(
                    "ERR_STEP0_UNGROUNDED_QUOTE",
                    f"提取锚点缺少原文逐字 source_quote 校验: '{quote}'。",
                    {"anchor": item},
                )
            explicit_anchors.append(
                ExplicitAnchor(
                    key=str(item.get("key", "anchor")),
                    value=str(item.get("value", quote)),
                    source_quote=quote,
                )
            )
        open_slots = [str(x) for x in parsed.get("open_slots_for_step1", [])]
        rec_mode = parsed.get("recommended_ideation_mode")
        if form.ideation_mode == "auto":
            ideation_mode = rec_mode if rec_mode in ("diverge", "refine") else "diverge"
        _check_hard_flaws(seed, negatives, raw_para)
    else:
        if not seed:
            raise DeliberationError("ERR_STEP0_EMPTY_INPUT", "种子设想不能为空。")
        if not lead_pillars:
            lead_pillars = _infer_lead_pillars_from_text(combined_source)
        _check_hard_flaws(seed, negatives, "")
        explicit_anchors.append(ExplicitAnchor(key="seed_idea", value=seed, source_quote=seed))
        open_slots = ["核心操作动词", "博弈代价曲线", "视觉与叙事抓手"]

    derived_pillars: List[PillarName] = [p for p in ALL_PILLARS if p not in lead_pillars]
    narrative_tier: NarrativeWeightTier = (
        "NARRATIVE_HEAVY" if "narrative" in lead_pillars else "LORE_LIGHT_ATMOSPHERE"
    )

    raw_id = form.project_id.strip()
    raw_name = form.project_name.strip() or auto_name_hint
    if raw_id:
        project_id = raw_id if SLUG_RE.match(raw_id) else sanitize_project_id(raw_id)
    elif raw_name:
        project_id = sanitize_project_id(raw_name)
    else:
        project_id = sanitize_project_id(seed or raw_para or "indie-game")
    project_name = raw_name or (seed[:10] if seed else project_id)
    pillar_zh_map = {"gameplay": "玩法", "narrative": "叙事", "art": "美术", "audio": "音频"}
    safe_emit(
        emit,
        "lead_designer",
        registry.get("lead_designer"),
        kind="message",
        step="step0",
        text=f"立项明确「{project_name}」：{seed}。我们将按「{' > '.join(pillar_zh_map.get(p, p) for p in lead_pillars)}」逐轮头脑风暴定调。",
        tag="立项定位",
    )

    return Step0Boundary(
        project_id=project_id,
        project_name=project_name,
        input_mode=form.input_mode,
        seed_idea=seed,
        negatives=negatives,
        scope_tier=form.scope_tier,
        lead_pillars=lead_pillars,
        derived_pillars=derived_pillars,
        narrative_weight_tier=narrative_tier,
        ideation_mode=ideation_mode,  # type: ignore[arg-type]
        reference_or_parent_project=form.reference_or_parent_project,
        preferred_engine_plugin=form.preferred_engine_plugin,
        explicit_anchors=explicit_anchors,
        open_slots_for_step1=open_slots,
        hard_flaw_passed=True,
    )
