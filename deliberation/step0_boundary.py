from __future__ import annotations

import re
from typing import List, Literal, Optional, Sequence, Tuple

from .adapters.base import AdapterRegistry
from .live_chat import LiveEmitter, safe_emit
from .plain_language import MICRO_2D_SCOPE_GUARD_RULE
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

MICRO_2D_OPEN_SLOTS: List[str] = ["核心单点交互闭环", "最小界面与即时反馈"]

_MICRO_2D_KEYWORD_RE = re.compile(
    r"(极简|最简|点击变色|单屏|单键|(?<![A-Za-z])MVP(?![A-Za-z])|"
    r"不超过\s*[3三]\s*(?:个|种|步|键|按钮|系统|机制|屏|操作|场景|角色)?|"
    r"不要(?:额外)?扩展|禁止(?:额外)?扩展|不(?:要)?(?:额外)?扩(?:展|写)|最小可玩)",
    re.IGNORECASE,
)
_MICRO_2D_COMPLEX_TERMS = (
    "多关卡",
    "关卡序列",
    "关卡系统",
    "复杂系统",
    "剧情",
    "故事线",
    "多结局",
    "多支线",
    "支线",
    "联机",
    "多人",
    "开放世界",
    "技能树",
    "装备系统",
    "背包系统",
    "养成",
    "章节",
    "boss",
    "角色成长",
    "经济系统",
    "合成系统",
    "爬塔",
)
_MICRO_2D_NEG_MARKERS = (
    "不要",
    "不要有",
    "不许",
    "不能",
    "禁止",
    "无需",
    "没有",
    "不含",
    "别",
    "不",
    "非",
    "拒绝",
    "去掉",
    "去除",
)


def _has_positive_complex_requirement(text: str) -> bool:
    """判断种子是否正面要求多关卡/剧情/复杂系统（否定语境如“不要多关卡/无剧情”不算）。"""
    lower = str(text or "").lower()
    for term in _MICRO_2D_COMPLEX_TERMS:
        needle = term.lower()
        start = 0
        while True:
            idx = lower.find(needle, start)
            if idx < 0:
                break
            prefix = lower[max(0, idx - 8) : idx]
            if not any(neg in prefix for neg in _MICRO_2D_NEG_MARKERS):
                return True
            start = idx + len(needle)
    return False


def detect_micro_2d_scope(text: str, *, requested_scope: str = "indie_stylized_2d") -> bool:
    """自动识别极简原型种子。

    - 显式传入 ``scope_tier="micro_2d"`` 时始终尊重；
    - 显式传入 ``indie_light_25d`` 时保持原档位；
    - 仅在默认 ``indie_stylized_2d`` 下，且种子命中明确极简关键词、且未同时要求多关卡/剧情/复杂系统时，
      自动升级为 ``micro_2d``；普通种子与既有测试夹具仍保持 ``indie_stylized_2d``。
    """
    scope = str(requested_scope or "indie_stylized_2d")
    if scope == "micro_2d":
        return True
    if scope != "indie_stylized_2d":
        return False
    blob = str(text or "")
    if not blob.strip():
        return False
    if not _MICRO_2D_KEYWORD_RE.search(blob):
        return False
    if _has_positive_complex_requirement(blob):
        return False
    return True


def micro_2d_boundary_hint(scope_tier: str) -> str:
    """极简档位的边界防扩写提示；非极简档位返回空串，保持既有边界提示不变。"""
    return MICRO_2D_SCOPE_GUARD_RULE if str(scope_tier or "").strip() == "micro_2d" else ""


_ZERO_TEXT_EXPLICIT_RE = re.compile(
    r"(?:"
    r"玩家可见文字\s*(?:严格)?\s*(?:为\s*[0零]|为零|归零|清零)"
    r"|(?:严格)?\s*零\s*(?:玩家)?\s*(?:可见)?\s*文字"
    r"|(?:全屏|画面|游戏|界面|全场)?\s*(?:严格)?\s*(?:无|没有|不要|禁止|杜绝)\s*(?:任何)?\s*(?:玩家)?\s*可见文字"
    r"|(?:完全|彻底|全程|全屏)?\s*(?:无任何文字|完全无文字|纯无字|零文案)"
    r"|zero[\s_-]*(?:player[\s_-]*)?(?:visible[\s_-]*)?text"
    r"|\bno\s+(?:player[\s_-]+)?(?:visible\s+)?(?:ui\s+)?text\b"
    r")",
    re.IGNORECASE,
)
_ZERO_TEXT_UI_ABSENCE_RE = re.compile(
    r"(?:无|不要|禁止|没有)\s*(?:标题|按钮标签|按钮文字|提示|HUD|弹层|文字标签)",
    re.IGNORECASE,
)
_SANDBOX_NO_WIN_LOSS_RE = re.compile(
    r"(?:无胜负|没有胜负|无输赢|没有输赢|无失败态|无通关条件|纯开关|纯玩具|sandbox_no_win_loss)",
    re.IGNORECASE,
)


def detect_zero_player_text(
    text: str,
    negatives: Sequence[str] = (),
    *,
    explicit: Optional[bool] = None,
) -> bool:
    """精准识别「玩家可见文字严格为零」硬约束，与仅无对白/轻叙事（LORE_LIGHT）严格区分。

    - 显式传入 ``explicit=True/False`` 时以显式值为准；
    - 仅命中明确零可见文字表述，或同时否定至少 2 类界面文字要素（无标题/无按钮标签/无提示/无HUD/无弹层）时返回 True；
    - 仅写“无剧情 / 无对白 / 轻叙事”的常规项目返回 False，绝不误伤真实 UI 文案。
    """
    if explicit is not None:
        return bool(explicit)
    parts = [str(text or "")] + [str(n or "") for n in (negatives or ())]
    blob = "\n".join(p for p in parts if p.strip())
    if not blob.strip():
        return False
    if _ZERO_TEXT_EXPLICIT_RE.search(blob):
        return True
    ui_absence_hits = {m.group(0).lower() for m in _ZERO_TEXT_UI_ABSENCE_RE.finditer(blob)}
    return len(ui_absence_hits) >= 2


def detect_sandbox_no_win_loss(
    text: str,
    *,
    scope_tier: str = "",
    explicit: bool = False,
) -> bool:
    """识别 micro_2d 纯单键无胜负玩具原型，避免强迫编造虚假 fail_exit。"""
    if explicit:
        return True
    if str(scope_tier or "").strip() != "micro_2d":
        return False
    return bool(_SANDBOX_NO_WIN_LOSS_RE.search(str(text or "")))


def sanitize_project_id(raw: str) -> str:
    slug = re.sub(r"[^a-z0-9_-]+", "-", raw.strip().lower()).strip("-_")
    if len(slug) < 2:
        import hashlib

        digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:6]
        slug = f"proj-{digest}"
    return slug[:48]


_REFERENCE_GAME_PATTERNS = (
    re.compile(
        r"(?:类似|仿照|参考|对标|近似|借鉴)\s*《?([\u4e00-\u9fa5A-Za-z0-9·_-]{2,16}?)》?(?=的?(?:增量|小游戏|游戏|玩法|观感|感觉|风格|模式|机制|节奏|爬塔|那样|一样)|[，。、；,.\s]|$)"
    ),
    re.compile(
        r"具有\s*《?([\u4e00-\u9fa5A-Za-z0-9·_-]{2,16}?)》?\s*的?(?:观感|感觉|风格|味道|质感|体验)"
    ),
    re.compile(
        r"(?<![图头录偶画摄雕群形影])像\s*《?([\u4e00-\u9fa5A-Za-z0-9·_-]{2,16}?)》?\s*(?:一样|那样|一般|般的)"
    ),
    re.compile(
        r"《([\u4e00-\u9fa5A-Za-z0-9·_-]{2,20})》\s*(?:风格|观感|玩法|那样|一样|类型)"
    ),
)
_REF_STOPWORDS = frozenset(
    {"游戏", "小游戏", "玩法", "感觉", "风格", "观感", "体验", "模式", "机制", "的感觉", "的风格", "这个", "这种", "那种"}
)


_ART_STYLE_EXACT_RE = re.compile(
    r"(?:"
    r"美式漫画像素风|美漫像素风|复古像素风|手绘像素风|像素风|像素画风|像素风格|像素美术"
    r"|国风水墨|水墨画风|水墨风|水墨美术|国风工笔|工笔画风|工笔风"
    r"|低多边形|low[- ]?poly"
    r"|手绘绘本|绘本画风|绘本风|手绘风|手绘画风"
    r"|暗黑哥特|哥特画风|哥特风"
    r"|扁平矢量|矢量风|扁平风"
    r"|复古街机|街机画风|街机风"
    r"|赛博朋克|cyberpunk|蒸汽朋克|废土风|波普风"
    r"|二次元赛璐璐|赛璐璐|卡通渲染|cel[- ]?shad(?:ed|ing)"
    r"|3D写实|次时代写实"
    r"|美漫风|美漫|美式卡通|日漫风|Q版卡通|Q版"
    r"|水彩风|水彩画风|油画风|油画画风|版画风|木刻版画|浮世绘|皮影风|剪纸风|黏土风|折纸风|剪影风|素描风|黑白线稿|粗描边|厚涂|胶片风|霓虹风|涂鸦风|治愈风|童话风|怪诞风|暗黑风|复古风|极简风|抽象风"
    r"|(?<![A-Za-z0-9])(?:8|16|32)[- ]?bit(?![A-Za-z0-9])"
    r")",
    re.IGNORECASE,
)

_ART_STYLE_SUFFIX_RE = re.compile(
    r"([\u4e00-\u9fa5A-Za-z0-9·-]{2,10})(画风|风格|美术)",
)

_ART_STYLE_LEADING_TRIM_RE = re.compile(
    r"^(?:我想做|想做|做成|做一个|做一款|想要|采用|使用|选用|偏爱|偏向|偏好|喜欢|主打|要求|设定为|定为|改成|换成|保持|锁定|配合|营造|打造|走|用|偏|带|为|是|有|的)+",
)

_ART_STYLE_BAD_CORE = frozenset(
    {
        "游戏",
        "小游戏",
        "整体",
        "这个",
        "这种",
        "那种",
        "哪个",
        "什么",
        "所有",
        "全部",
        "基础",
        "核心",
        "主要",
        "默认",
        "参考",
        "类似",
        "以上",
        "其他",
        "统一",
        "加强",
        "强化",
        "突出",
        "重视",
        "注重",
        "独特",
        "鲜明",
        "角色",
        "场景",
        "界面",
        "我的",
        "你的",
        "他的",
        "玩法",
        "叙事",
        "剧情",
        "音乐",
        "音频",
        "不要",
        "禁止",
        "拒绝",
        "没有",
        "缺乏",
        "配合",
        "营造",
        "打造",
        "负责",
        "擅长",
        "以及",
        "或者",
    }
)

_ART_STYLE_NEG_WORDS = ("不要", "禁止", "禁", "拒绝", "别用", "别做", "非", "避免", "不用", "不含")


def _extract_art_style_anchors(
    seed_idea: str,
    *,
    exclude_ref_games: Optional[Sequence[str]] = None,
) -> List[str]:
    """Extract explicit art-style phrases from seed text without capturing reference games or negations."""
    if not seed_idea:
        return []
    ref_names = {str(x).strip() for x in (exclude_ref_games or []) if str(x).strip()}
    for r_name, _ in _extract_reference_game_hints(seed_idea):
        ref_names.add(r_name)
    book_spans = [(m.start(), m.end()) for m in re.finditer(r"《[^》]+》", seed_idea)]

    candidates: List[Tuple[int, int, str]] = []

    def _is_negated(start: int, text: str = "") -> bool:
        prefix = seed_idea[max(0, start - 5) : start]
        if any(neg in prefix for neg in _ART_STYLE_NEG_WORDS):
            return True
        if text:
            if any(text.startswith(neg) for neg in _ART_STYLE_NEG_WORDS):
                return True
        return False

    def _overlaps_book_title(start: int, end: int) -> bool:
        return any(not (end <= bs or start >= be) for bs, be in book_spans)

    def _is_ref_game(text: str) -> bool:
        core = re.sub(r"(?:画风|风格|美术|的)$", "", text).strip("《》 ")
        if not core:
            return True
        if core in ref_names:
            return True
        return any(rn and (core == rn or core.endswith(rn)) for rn in ref_names)

    for m in _ART_STYLE_EXACT_RE.finditer(seed_idea):
        start, end = m.start(), m.end()
        val = m.group(0).strip("，。、；,.!！?？：:《》「」“”()（） ")
        if not val or _is_negated(start, val) or _overlaps_book_title(start, end) or _is_ref_game(val):
            continue
        candidates.append((start, end, val))

    for m in _ART_STYLE_SUFFIX_RE.finditer(seed_idea):
        raw_start, end = m.start(), m.end()
        raw_val = m.group(0)
        suffix = m.group(2)
        if _overlaps_book_title(raw_start, end):
            continue
        # 修剪前面的动词/介词，同时保留真实原文偏移
        trimmed = _ART_STYLE_LEADING_TRIM_RE.sub("", raw_val).strip("，。、；,.!！?？：:《》「」“”()（） ")
        if not trimmed or not trimmed.endswith(suffix):
            continue
        offset = raw_val.find(trimmed)
        start = raw_start + max(0, offset)
        core = trimmed[: -len(suffix)].strip()
        if not core or len(core) < 1 or core in _ART_STYLE_BAD_CORE:
            continue
        if len(core) == 1 and suffix == "美术":
            continue
        if suffix == "美术" and core in ("做", "搞", "偏", "重", "看", "玩", "写", "画", "靠", "带"):
            continue
        if _is_negated(start, trimmed) or _is_negated(raw_start, raw_val) or _is_ref_game(trimmed):
            continue
        candidates.append((start, start + len(trimmed), trimmed))

    # 优先保留更长的匹配，剔除被更长风格短语覆盖的子串（例如保留“美漫像素风”而丢弃“像素风”）
    candidates.sort(key=lambda item: (-(item[1] - item[0]), item[0]))
    accepted: List[Tuple[int, int, str]] = []
    seen_lower: set[str] = set()
    for start, end, val in candidates:
        if any(not (end <= a_s or start >= a_e) for a_s, a_e, _ in accepted):
            continue
        key = val.lower()
        if key in seen_lower:
            continue
        seen_lower.add(key)
        accepted.append((start, end, val))

    accepted.sort(key=lambda item: item[0])
    return [val for _, _, val in accepted]


_SESSION_DUR_EN_RE = re.compile(
    r"(?<![A-Za-z0-9])(\d+(?:\.\d+)?)\s*(?:minutes?|mins?|min|seconds?|secs?|sec|s)(?![A-Za-z])",
    re.IGNORECASE,
)
_SESSION_DUR_ZH_RE = re.compile(
    r"(?:单局|一局|每局|本局)?\s*(?:\d+(?:\.\d+)?|[一二两三四五六七八九十半]+)\s*(?:分钟|秒钟|秒)(?:一局|短局|快节奏|小游戏|倒计时|限时|以内|左右)?",
)
_SESSION_DUR_HOURS_RE = re.compile(
    r"(?:单局|一局|每局|本局|游玩|通关)\s*(?:\d+(?:\.\d+)?|[一二两三四五六七八九十半]+)\s*(?:小时|钟头)",
)
_SESSION_DUR_DEV_PREFIXES = (
    "开发周期",
    "开发时间",
    "开发工期",
    "制作周期",
    "制作时间",
    "研发周期",
    "总工期",
    "规定工期",
    "规定时间",
    "项目规定时间",
    "工期",
    "周期",
    "限期",
    "交付",
)
_SESSION_DUR_DEV_SUFFIXES = (
    "做完",
    "做好",
    "完成",
    "交付",
    "上线",
    "开发完",
    "赶出",
    "提交",
)


def _extract_session_duration_anchors(seed_idea: str) -> List[str]:
    """Extract explicit per-run session duration phrases, distinct from dev hours."""
    if not seed_idea:
        return []
    raw_hits: List[Tuple[int, int, str]] = []
    for pat in (_SESSION_DUR_ZH_RE, _SESSION_DUR_EN_RE, _SESSION_DUR_HOURS_RE):
        for m in pat.finditer(seed_idea):
            start, end = m.start(), m.end()
            quote = m.group(0).strip("，。、；,.!！?？ ")
            if not quote:
                continue
            prefix = seed_idea[max(0, start - 8) : start]
            suffix = seed_idea[end : min(len(seed_idea), end + 6)]
            if any(bad in prefix for bad in _SESSION_DUR_DEV_PREFIXES):
                continue
            if any(bad in suffix for bad in _SESSION_DUR_DEV_SUFFIXES):
                continue
            # 去掉末尾多余的“小游戏”，保持锚点精炼如“1分钟” / “3分钟一局” / “30秒快节奏”
            if quote.endswith("小游戏"):
                quote = quote[: -len("小游戏")].strip()
                end = start + len(quote)
            if quote:
                raw_hits.append((start, end, quote))

    raw_hits.sort(key=lambda item: (-(item[1] - item[0]), item[0]))
    accepted: List[Tuple[int, int, str]] = []
    seen_lower: set[str] = set()
    for start, end, quote in raw_hits:
        if any(not (end <= a_s or start >= a_e) for a_s, a_e, _ in accepted):
            continue
        k = quote.lower()
        if k in seen_lower:
            continue
        seen_lower.add(k)
        accepted.append((start, end, quote))

    accepted.sort(key=lambda item: item[0])
    return [quote for _, _, quote in accepted]


def recommend_ideation_mode(
    seed_idea: str,
    explicit_anchors: Optional[Sequence[ExplicitAnchor]] = None,
) -> Literal["refine", "diverge"]:
    """
    当种子中已明确给出 >= 2 类硬锁定锚点（美术风格、单局时长、对标参考游戏）时，
    推荐走 `refine`（按原设细化）；否则（仅泛泛题材或单类风格+类型词）推荐 `diverge`（发散头脑风暴）。
    """
    anchors = list(explicit_anchors or [])
    anchor_keys = {a.key for a in anchors if str(a.value).strip()}
    text = (seed_idea or "").strip()

    explicit_score = 0
    if "美术风格" in anchor_keys or "art_style" in anchor_keys or _extract_art_style_anchors(text):
        explicit_score += 1
    if "单局时长" in anchor_keys or "session_duration" in anchor_keys or _extract_session_duration_anchors(text):
        explicit_score += 1
    if "对标参考游戏" in anchor_keys or "reference_game" in anchor_keys or _extract_reference_game_hints(text):
        explicit_score += 1

    return "refine" if explicit_score >= 2 else "diverge"


def _extract_reference_game_hints(raw_text: str) -> List[Tuple[str, str]]:
    """Extract verbatim (name, source_quote) reference-game hints from raw natural language."""
    hits: List[Tuple[str, str]] = []
    seen: set[str] = set()
    for pat in _REFERENCE_GAME_PATTERNS:
        for m in pat.finditer(raw_text or ""):
            name = m.group(1).strip().lstrip("的")
            quote = m.group(0).strip("，。、；,. ")
            if not name or len(name) < 2 or name in seen or quote not in raw_text:
                continue
            if name in _REF_STOPWORDS:
                continue
            seen.add(name)
            hits.append((name, quote))
    return hits


_CN_NUM_MAP = {
    "一": 1.0,
    "二": 2.0,
    "两": 2.0,
    "三": 3.0,
    "四": 4.0,
    "五": 5.0,
    "六": 6.0,
    "七": 7.0,
    "八": 8.0,
    "九": 9.0,
    "十": 10.0,
}
_DEV_HOURS_UNIT_FACTORS = {
    "小时": 1.0,
    "钟头": 1.0,
    "h": 1.0,
    "hr": 1.0,
    "hrs": 1.0,
    "hour": 1.0,
    "hours": 1.0,
    "天": 24.0,
    "日": 24.0,
    "周": 168.0,
    "星期": 168.0,
    "礼拜": 168.0,
}
_DEV_HOURS_BAD_PREFIXES = (
    "单局",
    "一局",
    "每局",
    "本局",
    "游戏内",
    "剧情内",
    "故事里",
    "通关",
    "存活",
    "生存",
    "倒计时",
    "游玩",
    "体验",
    "回合",
    "每回合",
    "冷却",
    "恢复",
)
_DEV_HOURS_NUM = r"(?P<num>\d+(?:\.\d+)?|[一二两三四五六七八九十])"
_DEV_HOURS_UNIT = r"(?P<unit>小时|钟头|hours?|hrs?|h(?![A-Za-z])|天|日|周|星期|礼拜)"
_DEV_HOURS_PATTERNS = (
    re.compile(
        r"(?:项目规定时间|规定工期|规定时间|开发周期|开发时间|开发工期|制作周期|制作时间|研发周期|总工期|工期|周期|限时|限期)"
        r"\s*(?:为|是|在|不超过|不多于|最多|约|大约|控制在|限制在|限|以内)?\s*"
        + _DEV_HOURS_NUM
        + r"\s*"
        + _DEV_HOURS_UNIT
        + r"(?:\s*(?:之?内|以内|里))?",
        re.IGNORECASE,
    ),
    re.compile(
        _DEV_HOURS_NUM
        + r"\s*"
        + _DEV_HOURS_UNIT
        + r"\s*(?:之?内|以内|里)?\s*(?:要|必须|需要|争取|力争|内)?\s*"
        r"(?:做完|做好|做出来|做出|完成|交付|上线|提交|开发完|赶出|收工|搞定|跑通|成型|出原型|出版本|打磨完|制作完成)",
        re.IGNORECASE,
    ),
)


def _extract_target_dev_hours(raw_text: str) -> Optional[Tuple[float, str]]:
    """仅从自然语言中提取显式的开发/交付工期上限，绝不误把单局玩法时长当成开发工期。"""
    if not raw_text:
        return None
    for pat in _DEV_HOURS_PATTERNS:
        for m in pat.finditer(raw_text):
            quote = m.group(0).strip("，。、；,. ")
            if not quote or quote not in raw_text:
                continue
            prefix = raw_text[max(0, m.start() - 8) : m.start()]
            if any(bad in prefix for bad in _DEV_HOURS_BAD_PREFIXES):
                continue
            num_raw = m.group("num")
            if num_raw in _CN_NUM_MAP:
                val = _CN_NUM_MAP[num_raw]
            else:
                try:
                    val = float(num_raw)
                except ValueError:
                    continue
            unit_key = m.group("unit").lower()
            factor = _DEV_HOURS_UNIT_FACTORS.get(unit_key)
            if factor is None:
                continue
            hours = round(val * factor, 2)
            if 1.0 <= hours <= 2000.0:
                return hours, quote
    return None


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


_DEFAULT_LEAD_PILLARS: List[PillarName] = ["gameplay", "narrative"]


def _infer_lead_pillars_from_text(
    text: str,
    *,
    zero_player_text: bool = False,
    scope_tier: str = "indie_stylized_2d",
) -> List[PillarName]:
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
    if zero_player_text:
        eligible: List[PillarName] = ["gameplay", "art", "audio"]
        ranked_non_nar = sorted(eligible, key=lambda p: (-scores[p], eligible.index(p)))
        if scores[ranked_non_nar[0]] == 0:
            return ["gameplay"] if scope_tier == "micro_2d" else ["gameplay", "art"]
        if scores[ranked_non_nar[1]] > 0:
            return [ranked_non_nar[0], ranked_non_nar[1]]
        if scope_tier == "micro_2d":
            return ["gameplay"] if ranked_non_nar[0] == "gameplay" else ["gameplay", ranked_non_nar[0]]
        second_non_nar: PillarName = "gameplay" if ranked_non_nar[0] != "gameplay" else "art"
        return [ranked_non_nar[0], second_non_nar]
    ranked = sorted(ALL_PILLARS, key=lambda p: (-scores[p], ALL_PILLARS.index(p)))
    if scores[ranked[0]] == 0:
        return ["gameplay", "narrative"]
    if scores[ranked[1]] > 0:
        return [ranked[0], ranked[1]]
    second: PillarName = "gameplay" if ranked[0] != "gameplay" else "narrative"
    return [ranked[0], second]


def _sanitize_zero_text_lead_pillars(
    lead_pillars: List[PillarName],
    *,
    user_picked_pillars: Sequence[PillarName],
    zero_player_text: bool,
    scope_tier: str,
    combined_source: str,
) -> List[PillarName]:
    """零可见文字项目若未由调用方显式强求 narrative，自动将 narrative 从主导支柱移除。"""
    if not zero_player_text:
        return list(lead_pillars)
    picked = list(user_picked_pillars)
    explicitly_forced_narrative = (
        bool(picked)
        and "narrative" in picked
        and picked != _DEFAULT_LEAD_PILLARS
    )
    if explicitly_forced_narrative:
        return list(lead_pillars)
    filtered: List[PillarName] = [p for p in lead_pillars if p != "narrative"]
    if filtered:
        return filtered
    return _infer_lead_pillars_from_text(
        combined_source,
        zero_player_text=True,
        scope_tier=scope_tier,
    )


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
    resolved_scope_tier: str = form.scope_tier
    if detect_micro_2d_scope(combined_source, requested_scope=form.scope_tier):
        resolved_scope_tier = "micro_2d"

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
    initial_zero_player_text = detect_zero_player_text(
        combined_source,
        negatives,
        explicit=form.zero_player_text,
    )
    ideation_mode: str = "diverge" if form.ideation_mode == "auto" else form.ideation_mode
    explicit_anchors: List[ExplicitAnchor] = []
    open_slots: List[str] = []
    auto_name_hint = ""
    target_dev_hours: Optional[float] = (
        float(form.target_dev_hours) if form.target_dev_hours is not None else None
    )
    dev_hours_quote = ""

    rec_mode: Optional[str] = None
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
                "若原文提到「类似XX / 像XX / 具有XX观感 / 模仿XX / 对标XX」（即便可能是错别字或简称，如“财富磨坊/财富模仿”），"
                "必须将其识别为【对标参考游戏】填入 reference_games，并在 explicit_anchors 中标记 key=\"对标参考游戏\"；"
                "若原文明确写了画风/美术风格（如“美漫像素风/水墨风/赛博朋克”），必须标记 key=\"美术风格\"；"
                "若原文明确写了单局玩法时长（如“1分钟/60秒/3分钟一局”，区别于开发工期），必须标记 key=\"单局时长\"；"
                "严禁把对标游戏名称当成模糊名词丢进 open_slots_for_step1（open_slots 应只写需要细化的具体游戏机制与体验范围）。"
                "自动从 [narrative, gameplay, art, audio] 中判断最适合本作的 1~2 个主导维度（按优先级排序返回 recommended_lead_pillars），"
                + (
                    "注意：原文声明玩家可见文字严格为零（zero_player_text=true），严禁将 narrative 放入 recommended_lead_pillars，请从 [gameplay, art, audio] 中选择 1~2 个主导维度；"
                    if initial_zero_player_text
                    else ""
                )
                + "并自动判断灵感成熟度推荐 diverge 或 refine。"
                '严格只输出一个合法 JSON 对象：{"seed_idea": str, "suggested_project_name": str, "negatives": [str], '
                '"reference_games": [{"name": str, "source_quote": str}], '
                '"explicit_anchors": [{"key": str, "value": str, "source_quote": str}], '
                '"open_slots_for_step1": [str], "recommended_ideation_mode": "diverge"|"refine", '
                '"recommended_lead_pillars": ["gameplay"|"narrative"|"art"|"audio"]}。'
                "注意：explicit_anchors 与 reference_games 中每条 source_quote 必须是 raw_paragraph 的原封不动逐字子串（若无则传 []）。"
            ),
            {
                "raw_paragraph": raw_para,
                "scope_tier": resolved_scope_tier,
                "zero_player_text": initial_zero_player_text,
                "lead_pillars": user_picked_pillars or None,
            },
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
            lead_pillars = ai_pillars[:2] if ai_pillars else _infer_lead_pillars_from_text(
                combined_source,
                zero_player_text=initial_zero_player_text,
                scope_tier=resolved_scope_tier,
            )
        _quote_punct_trans = str.maketrans({
            "“": '"',
            "”": '"',
            "„": '"',
            "‟": '"',
            "‘": "'",
            "’": "'",
            "‚": "'",
            "‛": "'",
            "，": ",",
            "。": ".",
            "：": ":",
            "；": ";",
            "！": "!",
            "？": "?",
            "（": "(",
            "）": ")",
            "【": "[",
            "】": "]",
            "　": " ",
        })

        def _norm_quote(text: str) -> str:
            return re.sub(r"\s+", " ", str(text or "").translate(_quote_punct_trans)).strip()

        norm_raw_para = _norm_quote(raw_para)
        if not negatives:
            raw_negs = parsed.get("negatives")
            if isinstance(raw_negs, list):
                negatives = [str(x).strip() for x in raw_negs if str(x).strip()]
            elif isinstance(raw_negs, str):
                negatives = [seg.strip() for seg in re.split(r"[、,，;；\n]+", raw_negs) if seg.strip()]
            else:
                negatives = []
        raw_anchors = parsed.get("explicit_anchors")
        if not isinstance(raw_anchors, list):
            raw_anchors = []
        for item in raw_anchors:
            if not isinstance(item, dict):
                continue
            quote = str(item.get("source_quote", "")).strip()
            norm_q = _norm_quote(quote)
            if not norm_q or (quote not in raw_para and norm_q not in norm_raw_para):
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
        existing_ref_names: set[str] = set()
        raw_ref_games = parsed.get("reference_games")
        if not isinstance(raw_ref_games, list):
            raw_ref_games = []
        for item in raw_ref_games:
            if not isinstance(item, dict):
                continue
            r_name = str(item.get("name", "")).strip()
            r_quote = str(item.get("source_quote", "")).strip()
            norm_rq = _norm_quote(r_quote)
            if (
                r_name
                and norm_rq
                and (r_quote in raw_para or norm_rq in norm_raw_para)
                and r_name not in existing_ref_names
            ):
                existing_ref_names.add(r_name)
                explicit_anchors.append(
                    ExplicitAnchor(key="对标参考游戏", value=r_name, source_quote=r_quote)
                )
        for r_name, r_quote in _extract_reference_game_hints(raw_para):
            if r_name not in existing_ref_names:
                existing_ref_names.add(r_name)
                explicit_anchors.append(
                    ExplicitAnchor(key="对标参考游戏", value=r_name, source_quote=r_quote)
                )
        # 过滤掉把参考游戏名称当成“未知概念/含义”的错误 open slot
        open_slots = [
            str(x)
            for x in parsed.get("open_slots_for_step1", [])
            if not (
                any(rn in str(x) for rn in existing_ref_names)
                and any(bad in str(x) for bad in ("具体含义", "是什么", "指的是"))
            )
        ]
        if resolved_scope_tier == "micro_2d":
            open_slots = list(MICRO_2D_OPEN_SLOTS)
        rec_mode = parsed.get("recommended_ideation_mode")
        _check_hard_flaws(seed, negatives, raw_para)
    else:
        if not seed:
            raise DeliberationError("ERR_STEP0_EMPTY_INPUT", "种子设想不能为空。")
        if not lead_pillars:
            lead_pillars = _infer_lead_pillars_from_text(
                combined_source,
                zero_player_text=initial_zero_player_text,
                scope_tier=resolved_scope_tier,
            )
        _check_hard_flaws(seed, negatives, "")
        explicit_anchors.append(ExplicitAnchor(key="seed_idea", value=seed, source_quote=seed))
        for r_name, r_quote in _extract_reference_game_hints(seed):
            explicit_anchors.append(
                ExplicitAnchor(key="对标参考游戏", value=r_name, source_quote=r_quote)
            )
        open_slots = (
            list(MICRO_2D_OPEN_SLOTS)
            if resolved_scope_tier == "micro_2d"
            else ["核心操作动词", "博弈代价曲线", "视觉与叙事抓手"]
        )

    # 无论表单模式还是自然语言模式，确定性锁定显式「美术风格」与「单局时长」锚点
    existing_ref_values = [
        a.value for a in explicit_anchors if a.key in ("对标参考游戏", "reference_game")
    ]
    existing_art_values = {
        a.value.strip().lower() for a in explicit_anchors if a.key in ("美术风格", "art_style")
    }
    for style in _extract_art_style_anchors(combined_source, exclude_ref_games=existing_ref_values):
        if style.lower() not in existing_art_values and style in combined_source:
            existing_art_values.add(style.lower())
            explicit_anchors.append(
                ExplicitAnchor(key="美术风格", value=style, source_quote=style)
            )

    existing_dur_values = {
        a.value.strip().lower() for a in explicit_anchors if a.key in ("单局时长", "session_duration")
    }
    for dur in _extract_session_duration_anchors(combined_source):
        if dur.lower() not in existing_dur_values and dur in combined_source:
            existing_dur_values.add(dur.lower())
            explicit_anchors.append(
                ExplicitAnchor(key="单局时长", value=dur, source_quote=dur)
            )

    if form.ideation_mode in ("", "auto", None):
        det_rec = recommend_ideation_mode(combined_source, explicit_anchors)
        if form.input_mode == "natural_language" and rec_mode == "refine":
            ideation_mode = "refine"
        else:
            ideation_mode = det_rec
    else:
        ideation_mode = form.ideation_mode

    if target_dev_hours is None and form.input_mode == "natural_language":
        extracted_hours = _extract_target_dev_hours(raw_para)
        if extracted_hours is not None:
            target_dev_hours, dev_hours_quote = extracted_hours

    if target_dev_hours is not None:
        hours_label = f"{target_dev_hours:g} 小时"
        anchor_quote = dev_hours_quote or f"表单立项设定：项目规定时间 {hours_label}"
        if not any(a.key == "项目规定时间" for a in explicit_anchors):
            explicit_anchors.append(
                ExplicitAnchor(
                    key="项目规定时间",
                    value=hours_label,
                    source_quote=anchor_quote,
                )
            )

    zero_player_text = detect_zero_player_text(
        combined_source,
        negatives,
        explicit=form.zero_player_text,
    )
    lead_pillars = _sanitize_zero_text_lead_pillars(
        lead_pillars,
        user_picked_pillars=user_picked_pillars,
        zero_player_text=zero_player_text,
        scope_tier=resolved_scope_tier,
        combined_source=combined_source,
    )
    derived_pillars: List[PillarName] = [p for p in ALL_PILLARS if p not in lead_pillars]
    narrative_tier: NarrativeWeightTier = (
        "NARRATIVE_HEAVY" if "narrative" in lead_pillars else "LORE_LIGHT_ATMOSPHERE"
    )
    sandbox_no_win_loss = detect_sandbox_no_win_loss(
        combined_source,
        scope_tier=resolved_scope_tier,
        explicit=form.sandbox_no_win_loss,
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
    hours_note = f"（规定工期：{target_dev_hours:g} 小时）" if target_dev_hours is not None else ""
    micro_note = f"\n{micro_2d_boundary_hint(resolved_scope_tier)}" if resolved_scope_tier == "micro_2d" else ""
    safe_emit(
        emit,
        "lead_designer",
        registry.get("lead_designer"),
        kind="message",
        step="step0",
        text=f"立项明确「{project_name}」：{seed}{hours_note}。我们将按「{' > '.join(pillar_zh_map.get(p, p) for p in lead_pillars)}」逐轮头脑风暴定调。{micro_note}",
        tag="立项定位",
    )

    return Step0Boundary(
        project_id=project_id,
        project_name=project_name,
        input_mode=form.input_mode,
        seed_idea=seed,
        negatives=negatives,
        scope_tier=resolved_scope_tier,  # type: ignore[arg-type]
        lead_pillars=lead_pillars,
        derived_pillars=derived_pillars,
        narrative_weight_tier=narrative_tier,
        ideation_mode=ideation_mode,  # type: ignore[arg-type]
        reference_or_parent_project=form.reference_or_parent_project,
        preferred_engine_plugin=form.preferred_engine_plugin,
        target_dev_hours=target_dev_hours,
        zero_player_text=zero_player_text,
        sandbox_no_win_loss=sandbox_no_win_loss,
        explicit_anchors=explicit_anchors,
        open_slots_for_step1=open_slots,
        hard_flaw_passed=True,
    )
