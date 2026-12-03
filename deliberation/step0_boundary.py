from __future__ import annotations

import re
from typing import List

from .adapters.base import AdapterRegistry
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


def run_step0_boundary(form: Step0FormInput, registry: AdapterRegistry) -> Step0Boundary:
    """
    Step 0 · 轻量定界入口：
    - 路径 A（form）：5 行极简表单 $0 确定性直通；
    - 路径 B（natural_language）：仅调 1 次轻量解析，强制 source_quote 原文逐字子串校验。
    """
    raw_id = form.project_id.strip()
    raw_name = form.project_name.strip()
    if raw_id:
        project_id = raw_id if SLUG_RE.match(raw_id) else sanitize_project_id(raw_id)
    elif raw_name:
        project_id = sanitize_project_id(raw_name)
    else:
        project_id = sanitize_project_id(form.seed_idea or form.raw_paragraph or "indie-game")
    project_name = raw_name or project_id
    lead_pillars: List[PillarName] = []
    for p in form.lead_pillars:
        if p not in lead_pillars:
            lead_pillars.append(p)
    if not lead_pillars:
        lead_pillars = ["narrative", "gameplay"]
    if len(lead_pillars) > 2:
        raise DeliberationError("ERR_STEP0_INVALID_PILLARS", "主导支柱最多选择 2 个（顺序即权重）。")

    derived_pillars: List[PillarName] = [p for p in ALL_PILLARS if p not in lead_pillars]
    narrative_tier: NarrativeWeightTier = (
        "NARRATIVE_HEAVY" if "narrative" in lead_pillars else "LORE_LIGHT_ATMOSPHERE"
    )

    seed = form.seed_idea.strip()
    negatives = [n.strip() for n in form.negatives if n.strip()]
    ideation_mode = form.ideation_mode
    explicit_anchors: List[ExplicitAnchor] = []
    open_slots: List[str] = []

    if form.input_mode == "natural_language":
        raw_para = form.raw_paragraph.strip() or seed
        if not raw_para:
            raise DeliberationError("ERR_STEP0_EMPTY_INPUT", "自然语言模式必须提供灵感段落。")
        adapter = registry.get("lead_designer")
        resp = adapter.invoke(
            "step0_parse_nl",
            "你是轻量边界提取器。仅提取原文已明确说出口的约束，严禁脑补玩法；每条 explicit_anchors 必须附原文逐字 source_quote。",
            {"raw_paragraph": raw_para, "scope_tier": form.scope_tier, "lead_pillars": lead_pillars},
        )
        if not resp.ok:
            raise DeliberationError("ERR_ADAPTER_FAILED", resp.error_message)
        parsed = resp.payload
        seed = str(parsed.get("seed_idea", "")).strip() or raw_para[:40]
        if not negatives:
            negatives = [str(x).strip() for x in parsed.get("negatives", []) if str(x).strip()]
        for item in parsed.get("explicit_anchors", []):
            quote = str(item.get("source_quote", "")).strip()
            # $0 原文逐字子串校验，彻底禁止 AI 脑补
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
        if rec_mode in ("diverge", "refine") and form.ideation_mode == "diverge":
            ideation_mode = rec_mode
        _check_hard_flaws(seed, negatives, raw_para)
    else:
        if not seed:
            raise DeliberationError("ERR_STEP0_EMPTY_INPUT", "种子设想不能为空。")
        _check_hard_flaws(seed, negatives, "")
        explicit_anchors.append(ExplicitAnchor(key="seed_idea", value=seed, source_quote=seed))
        open_slots = ["核心操作动词", "博弈代价曲线", "视觉与叙事抓手"]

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
        ideation_mode=ideation_mode,
        reference_or_parent_project=form.reference_or_parent_project,
        explicit_anchors=explicit_anchors,
        open_slots_for_step1=open_slots,
        hard_flaw_passed=True,
    )
