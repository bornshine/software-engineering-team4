from __future__ import annotations

import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable, Dict, List, Optional, Tuple

from .adapters.base import AdapterRegistry
from .live_chat import LiveEmitter, safe_emit
from .plain_language import (
    HUMAN_DIRECTIVES_PROMPT_RULE,
    MICRO_2D_COPYWRITING_RULE,
    MICRO_2D_SCOPE_GUARD_RULE,
    UI_SIMPLICITY_HARD_RULE,
    ZERO_PLAYER_TEXT_RULE,
    micro_2d_rule,
    short_text,
)
from .step0_boundary import detect_zero_player_text
from .schemas import (
    CanonFactEntry,
    DeliberationError,
    DeliverableDraft,
    DisciplineName,
    GameTreeSkeleton,
    Step0Boundary,
    Step3State,
    SystemInteractionRuleDraft,
    SystemNodeFill,
    UnderstandingEchoDraft,
    WorldSceneFill,
    WorldSceneLeaf,
)

ALL_DISCIPLINES: List[DisciplineName] = ["system", "narrative", "art", "audio"]

CANONICAL_TREE_PREFIXES: Tuple[str, ...] = (
    "SHARED/CHAR/",
    "SHARED/UI/",
    "SHARED/AUDIO/",
    "WORLD/",
    "SYSTEMS/",
)

CANONICAL_TREE_PATH_RULE = (
    "【统一归档路径规范（tree_path 仅允许以下 5 类前缀）】"
    "SHARED/CHAR/<角色名或编号>：跨场景复用的角色/主角/NPC 视觉与设定母版；"
    "SHARED/UI/<组件名>：全局 HUD、按钮、弹窗、字体/图标等跨场景共享 UI 视觉与文案总则；"
    "SHARED/AUDIO/<音色或母带名>：全局共享音效、母带/闪避、通用 BGM 骨架；"
    "WORLD/<大区编号>/<场景编号>：绑定具体场景的叙事、场景美术、场景音频"
    "（同场景不同工种必须共享同一 WORLD/<大区>/<场景> 前缀，便于下游按树距离同切片打包）；"
    'SYSTEMS/<系统编号>：纯程序系统规则交付（仅限 discipline == "system"）。'
)

_CHAR_HINT_RE = re.compile(
    r"(?:^|[^A-Z0-9])(CHAR|CHARACTER|HERO|PROTAGONIST|NPC|DRAGON|PLAYER|AVATAR|PORTRAIT|SPRITE|BOSS|ENEMY|MONSTER)(?:$|[^A-Z0-9])"
    r"|主角|角色|人物|立绘|恶龙|怪物|小怪",
    re.IGNORECASE,
)
_TRAILING_DISC_TAGS = frozenset({"ART", "AUDIO", "AUD", "NARRATIVE", "NAR", "SYSTEM", "SYS"})


def _clean_tree_segments(raw_path: Optional[str]) -> List[str]:
    if not raw_path:
        return []
    text = str(raw_path).strip().replace("\\", "/").strip("/")
    return [seg.strip() for seg in text.split("/") if seg.strip() and seg.strip() not in (".", "..")]


def _is_char_related(*texts: Optional[str]) -> bool:
    for t in texts:
        if t and _CHAR_HINT_RE.search(str(t)):
            return True
    return False


def is_canonical_tree_path(tree_path: str) -> bool:
    """判定 tree_path 是否严格符合 L1 五类规范前缀且包含非空叶子段。"""
    if not tree_path or not isinstance(tree_path, str):
        return False
    raw = tree_path.strip()
    if not raw or "\\" in raw or raw.startswith("/") or raw.endswith("/") or "//" in raw:
        return False
    segs = [s.strip() for s in raw.split("/")]
    if any(not s or s in (".", "..") for s in segs):
        return False
    for prefix in CANONICAL_TREE_PREFIXES:
        if raw.startswith(prefix):
            prefix_segs = len(prefix.rstrip("/").split("/"))
            return len(segs) > prefix_segs
    return False


def normalize_canonical_tree_path(
    raw_path: str,
    *,
    discipline: str,
    req_id: str = "",
    default_path: str = "",
    reuse_group: Optional[str] = None,
    title: str = "",
) -> str:
    """确定性把 LLM 输出的历史/杂乱 tree_path 归一到五类统一规范前缀。"""
    disc = str(discipline or "").strip().lower()
    raw_segs = _clean_tree_segments(raw_path)
    def_segs = _clean_tree_segments(default_path)
    upper = [s.upper() for s in raw_segs]
    def_upper = [s.upper() for s in def_segs]
    rg_segs = _clean_tree_segments(reuse_group or "")
    rid_clean = str(req_id or "").strip()
    rid_segs = _clean_tree_segments(rid_clean)

    def _fallback_leaf(extra: Optional[str] = None) -> str:
        for cand in (rg_segs, rid_segs, _clean_tree_segments(extra)):
            if cand:
                return "/".join(cand)
        return "CORE"

    # system 工种必须落在 SYSTEMS/<ID>
    if disc == "system":
        if len(raw_segs) >= 2 and upper[0] == "SYSTEMS":
            return "SYSTEMS/" + "/".join(raw_segs[1:])
        if len(def_segs) >= 2 and def_upper[0] == "SYSTEMS":
            return "SYSTEMS/" + "/".join(def_segs[1:])
        return "SYSTEMS/" + (rid_segs[0] if rid_segs else _fallback_leaf("/".join(raw_segs)))

    # 非 system 工种：已规范的 WORLD / SHARED/{CHAR,UI,AUDIO}
    if len(raw_segs) >= 2 and upper[0] == "WORLD":
        w_segs = list(raw_segs[1:])
        if w_segs and w_segs[-1].upper() in _TRAILING_DISC_TAGS:
            if len(raw_segs) >= 4 or (
                len(def_segs) >= 2 and def_upper[0] == "WORLD" and upper[:-1] == def_upper
            ):
                w_segs = w_segs[:-1]
        if w_segs:
            return "WORLD/" + "/".join(w_segs)

    if len(raw_segs) >= 3 and upper[0] == "SHARED" and upper[1] in ("CHAR", "UI", "AUDIO"):
        return f"SHARED/{upper[1]}/" + "/".join(raw_segs[2:])

    # 历史/杂乱共享美术路径
    if len(raw_segs) >= 2 and tuple(upper[:2]) in (
        ("SHARED", "ART"),
        ("ART", "COMMON"),
        ("COMMON", "ART"),
        ("ASSETS", "ART"),
    ):
        leaf = "/".join(raw_segs[2:]) or _fallback_leaf()
        bucket = "SHARED/CHAR" if _is_char_related(leaf, title, rid_clean, reuse_group) else "SHARED/UI"
        return f"{bucket}/{leaf}"

    # 历史/杂乱共享叙事/文案总则路径
    if len(raw_segs) >= 2 and tuple(upper[:2]) == ("COPY", "GUIDE"):
        return "SHARED/UI/COPY-GUIDE"
    if len(raw_segs) >= 2 and tuple(upper[:2]) in (
        ("SHARED", "NARRATIVE"),
        ("NARRATIVE", "COMMON"),
        ("NAR", "COMMON"),
    ):
        leaf = "/".join(raw_segs[2:]) or "COPY-GUIDE"
        bucket = "SHARED/CHAR" if _is_char_related(leaf, title, rid_clean, reuse_group) else "SHARED/UI"
        return f"{bucket}/{leaf}"

    # 历史/杂乱共享音频路径
    if len(raw_segs) >= 2 and tuple(upper[:2]) in (
        ("AUDIO", "COMMON"),
        ("SHARED", "SFX"),
        ("SHARED", "BGM"),
    ):
        leaf = "/".join(raw_segs[2:]) or (upper[1] if upper[1] != "COMMON" else _fallback_leaf())
        return f"SHARED/AUDIO/{leaf}"
    if len(raw_segs) >= 2 and upper[0] in ("SFX", "BGM"):
        return "SHARED/AUDIO/" + "/".join(raw_segs[1:])

    # Step 3A common_deliverables 常把 art/audio/narrative 挂在 SYSTEMS/<SYS-ID>[/<sub...>]
    if len(raw_segs) >= 2 and upper[0] == "SYSTEMS":
        sub_leaf = "/".join(raw_segs[2:])
        leaf = sub_leaf or ("/".join(rg_segs) if rg_segs else raw_segs[1])
        if disc == "audio":
            return f"SHARED/AUDIO/{leaf}"
        if disc == "art":
            bucket = "SHARED/CHAR" if _is_char_related(leaf, title, rid_clean, reuse_group) else "SHARED/UI"
            return f"{bucket}/{leaf}"
        if disc == "narrative":
            if rid_clean.upper().startswith("NAR-COPY-GUIDE"):
                return "SHARED/UI/COPY-GUIDE"
            bucket = "SHARED/CHAR" if _is_char_related(leaf, title, rid_clean, reuse_group) else "SHARED/UI"
            return f"{bucket}/{leaf}"

    # 仅写了 SHARED/CHAR、SHARED/UI、SHARED/AUDIO 缺少叶子
    if len(raw_segs) == 2 and upper[0] == "SHARED" and upper[1] in ("CHAR", "UI", "AUDIO"):
        return f"SHARED/{upper[1]}/{_fallback_leaf()}"

    # 空路径或无前缀路径：优先沿用规范的 WORLD/* default_path，否则按工种推导
    if len(def_segs) >= 2 and def_upper[0] == "WORLD":
        return normalize_canonical_tree_path(
            "/".join(def_segs),
            discipline=disc,
            req_id=rid_clean,
            default_path="",
            reuse_group=reuse_group,
            title=title,
        )

    slug = "/".join(raw_segs) or _fallback_leaf()
    if disc == "audio":
        return f"SHARED/AUDIO/{slug}"
    if disc == "narrative" and rid_clean.upper().startswith("NAR-COPY-GUIDE"):
        return "SHARED/UI/COPY-GUIDE"
    bucket = "SHARED/CHAR" if _is_char_related(slug, title, rid_clean, reuse_group) else "SHARED/UI"
    return f"{bucket}/{slug}"

FROZEN_CANONICAL_RULE = (
    "【冻结骨架唯一事实源】payload.frozen_skeleton 是整部游戏已冻结的设定底稿，payload.seed_idea 是最高边界。"
    "其中已定稿的玩法名词、物件/角色/场景专名、门禁句与评语原句、候选词与按钮短词、数字、胜负条件及对应关系，"
    "各工种必须逐字沿用，不得改写成同义句、换字、另起新句或新增与之矛盾的说法；"
    "你的工种需要写到这些专名、原句或数值时，先从 frozen_skeleton 对应节点的 brief_goal / delta_brief / "
    "shared_kit_summary 等处找出原文照抄；不需要重复时也绝不得写出与它冲突的另一版。"
    "镜头、动效、声音、界面结构可以展开为可验收需求，但玩家可见文字与规则事实以冻结骨架为唯一口径。"
)

DISCIPLINE_ROLE_ZH = {
    "system": "程序系统",
    "narrative": "叙事文案",
    "art": "美术视觉",
    "audio": "音频声景",
}

# 各工种的写作标准：不是只交 JSON 结构，而是要写出玩家可感知、可验收的内容。
STEP3_ROLE_HINTS = {
    "system": (
        "写作要求：每条规则写清「玩家操作 → 触发条件 → 可见反馈 → 代价或失败」，"
        "不写实现技术，不重复全局规则，只写本系统的增量规则，给出玩家看得见的结果。"
    ),
    "narrative": (
        "写作要求：写出具体可用的中文文案（战地简报、旁白、批注、提示或对白），"
        "标明出现位置与字数上限，给出口吻与可直接使用的示范句，不要只写抽象要求。"
    ),
    "art": (
        "写作要求：写清画面主体、构图层次、界面/批注信息层级、同屏文字与动效节奏，"
        "多写「玩家一眼能看到什么」，给出可验收的视觉结果，少堆砌形容词。"
    ),
    "audio": (
        "写作要求：写清具体声音事件、音色材质、节奏层次、触发时刻以及与画面/操作的同步关系，"
        "给出可验收的听感结果。"
    ),
}

COPYWRITING_PROMPT = (
    "你是这部游戏的文案主笔（叙事策划）。现在玩法系统（规则/代码）与美术视觉、音频氛围都已经定稿，"
    "请通读定稿内容，直接写出玩家在游戏里会看到、听到的文案——不是写抽象的叙事需求条款，"
    "而是写出真正可用、能直接放进游戏的中文台词与界面文字。\n"
    "要求：\n"
    "1. 先定全局文案基调与角色名册：为主要角色起具体中文名字，写清身份与说话口吻；全篇人名、称谓、"
    "专有名词保持统一，不要用「主角」「NPC」这类占位称呼。\n"
    "2. 为输入中的每一个场景写出：场景标题（可作章节/关卡标题）、开场简报或旁白（完整短句/短段，"
    "遵守全局叙事约束的字数上限）、2~4 句角色对白（标注说话人，单句不超过 20 个汉字，口语、短促、"
    "有画面感，不把规则说明写成台词）、界面与提示文案（目标提示、教学提示、按钮/标签、失败/结算/重玩提示，"
    "每项标明出现位置，短小直白）。\n"
    "3. 即使全局叙事约束是 LORE_LIGHT、无对白长段，也必须写出极短的对白或旁白与界面文案，"
    "不能因为「轻叙事」就把文案留空；只是不要写长对话树与长过场。\n"
    "4. 严格延续既有世界观、角色关系、场景情绪节拍与定稿的系统/美术/音频设定，不新增系统、"
    "不改变胜负规则；玩家可见文字中绝对不能出现系统代号、事件/状态符号、现代游戏术语或工程黑话。\n"
    "5. scenes 必须覆盖输入里的每一个 scene_id，按原顺序返回，scene_id 原样填写，不得遗漏或编造新场景。\n"
    "6. scenes[*].acceptance_criteria 每项也按 L1 验收意图格式书写：以 [HARD] / [TARGET range=min~max] / "
    "[TARGET range=min~max target<=V]（越小越好） / [TARGET range=min~max target>=V]（越大越好） / "
    "[ADVISORY] 开头，写清玩家可观察的结果，不写测试脚本、场景文件路径或运行命令。\n"
    f"{CANONICAL_TREE_PATH_RULE}\n"
    f"{UI_SIMPLICITY_HARD_RULE}\n"
    "严格只输出一个合法 JSON 对象："
    '{"style_guide": str, "characters": [{"name": str, "role": str, "voice": str}], '
    '"scenes": [{"scene_id": str, "scene_heading": str, "narration": str, '
    '"dialogue": [{"speaker": str, "line": str}], '
    '"ui_copy": [{"where": str, "text": str}], '
    '"acceptance_criteria": [str]}]}。'
)

ACCEPTANCE_INTENT_RULE = (
    "验收标准写法（L1 输出约定）：每条 acceptance_criteria 都是交给第二层翻译成可执行验收契约的「验收意图」，"
    "不是直接执行的测试脚本或检查命令。必须按以下强度标签开头（保留原有 [<REQ_ID>-ACn>] 编号时，标签紧随编号之后）："
    "[HARD] 不可退让的硬底线（底线/边界/失败条件/不可违背的约束）；"
    "[TARGET range=min~max] 可量化、允许在给定范围内调整的目标（如时长、百分比、延迟；"
    "推荐同时显式写出初始目标与比较方向，且 target 必须放在 range 之后："
    "越小越好写 [TARGET range=min~max target<=V]，越大越好写 [TARGET range=min~max target>=V]，"
    "无弹性范围时写 [TARGET]）；"
    "[ADVISORY] 可裁剪的打磨建议。每条写清玩家或系统可观察到的结果与反例，"
    "不写引擎命令、运行命令、场景文件路径或测试脚本实现细节。"
)

_AC_REQ_PREFIX_RE = re.compile(r"^(\[[A-Za-z0-9_.-]+-AC\d+\])\s*")
_AC_STRENGTH_TAG_RE = re.compile(
    r"^\[(?P<kind>HARD|ADVISORY|TARGET)(?:\s+(?P<attrs>[^\]]+))?\]\s*",
    re.IGNORECASE,
)
_AC_RANGE_ATTR_RE = re.compile(r"\brange\s*=\s*(?P<range>[^\s\]]+)", re.IGNORECASE)
_AC_TARGET_ATTR_RE = re.compile(r"\btarget\s*(?P<op><=|>=)\s*(?P<val>[^\s\]]+)", re.IGNORECASE)
_AC_QTY_RE = re.compile(r"^(?P<num>-?\d+(?:\.\d+)?)\s*(?P<unit>[A-Za-z%]+)?$")


def _parse_ac_qty(raw: str) -> Optional[tuple[float, str]]:
    m = _AC_QTY_RE.match(str(raw or "").strip())
    if not m:
        return None
    try:
        return float(m.group("num")), str(m.group("unit") or "").strip().lower()
    except ValueError:
        return None


def _normalize_target_tag(attrs: str) -> str:
    """规范化 TARGET 标签属性，保持 range 在 target 之前（向后兼容旧正则）。"""
    compact = re.sub(r"\s*=\s*", "=", str(attrs or "").strip())
    compact = re.sub(r"\s*(<=|>=)\s*", r"\1", compact)
    if not compact:
        return "[TARGET]"
    rm = _AC_RANGE_ATTR_RE.search(compact)
    tm = _AC_TARGET_ATTR_RE.search(compact)
    if not rm:
        if tm:
            return f"[TARGET target{tm.group('op')}{tm.group('val')}]"
        return "[TARGET]"
    rng = rm.group("range").strip()
    if not tm:
        return f"[TARGET range={rng}]"
    op = tm.group("op")
    val_raw = tm.group("val").strip()
    parts = rng.split("~")
    if len(parts) == 2:
        lo = _parse_ac_qty(parts[0])
        hi = _parse_ac_qty(parts[1])
        tv = _parse_ac_qty(val_raw)
        if lo is not None and hi is not None and tv is not None:
            lo_v, lo_u = lo
            hi_v, hi_u = hi
            tv_v, tv_u = tv
            units = {u for u in (lo_u, hi_u, tv_u) if u}
            if len(units) <= 1 and lo_v <= tv_v <= hi_v:
                return f"[TARGET range={rng} target{op}{val_raw}]"
            # 边界/单位不合法：保留 TARGET range，不静默升为 HARD，也不透传无效 target
            return f"[TARGET range={rng}]"
    return f"[TARGET range={rng} target{op}{val_raw}]"


def normalize_acceptance_criteria(criteria: Any) -> List[str]:
    """把 L1 验收意图规整为「可选 [REQ-ACn] + 强度标签 + 陈述」的兼容文本格式。

    - 保留已有 [HARD] / [TARGET range=min~max] / [TARGET range=min~max target<=V] /
      [TARGET range=min~max target>=V] / [ADVISORY] 标签并统一大小写与属性顺序；
    - 误写成 [TARGET target<=V range=min~max] 时确定性重写为 range 在前；
    - 历史无标签条目按最保守的 [HARD] 兜底（旧交接包/旧数据仍可被下游解析）；
    - 不改字段类型，不破坏 v1.2 `List[str]` 与 L2 现有按文本消费的逻辑。
    """
    if not isinstance(criteria, list):
        criteria = [criteria] if criteria is not None else []
    out: List[str] = []
    for raw in criteria:
        text = str(raw or "").strip()
        if not text:
            out.append(text)
            continue
        prefix = ""
        rest = text
        pm = _AC_REQ_PREFIX_RE.match(rest)
        if pm:
            prefix = pm.group(1)
            rest = rest[pm.end() :].strip()
        tm = _AC_STRENGTH_TAG_RE.match(rest)
        if tm:
            kind = tm.group("kind").upper()
            attrs = (tm.group("attrs") or "").strip()
            if kind == "TARGET":
                tag = _normalize_target_tag(attrs)
            elif not attrs:
                tag = f"[{kind}]"
            else:
                # 未知带属性非 TARGET 标签：按原有严格格式保守兜底 HARD
                tag = "[HARD]"
                joined = f"{prefix}{tag} {rest}".strip()
                out.append(joined)
                continue
            rest = rest[tm.end() :].strip()
        else:
            tag = "[HARD]"
        joined = f"{prefix}{tag} {rest}".strip()
        out.append(joined)
    return out

_DELIVERABLE_KEYS = {
    "req_id",
    "discipline",
    "tree_path",
    "title",
    "linked_gdd_ref",
    "priority",
    "size_hint",
    "inputs",
    "business_rules",
    "edge_cases",
    "exposed_state_ids",
    "emitted_event_ids",
    "linked_state_ids",
    "trigger_event_ids",
    "canon_refs",
    "reuse_group",
    "deliverable_spec",
    "acceptance_criteria",
}


def _sanitize_deliverable_dict(
    raw: Dict[str, Any],
    *,
    default_disc: str,
    default_req_id: str,
    default_tree_path: str,
    default_gdd_ref: str,
    valid_gdd_ids: Optional[set[str]] = None,
    valid_canon_ids: Optional[set[str]] = None,
    state_meta: Optional[Dict[str, Dict[str, str]]] = None,
    event_meta: Optional[Dict[str, Dict[str, str]]] = None,
    force_discipline: Optional[str] = None,
) -> Dict[str, Any]:
    """清理真实 LLM 返回工种需求中的多余字段与类型/引用漂移，确保匹配 DeliverableDraft 与第二层严格契约。"""
    src = raw if isinstance(raw, dict) else {}
    out = {k: v for k, v in src.items() if k in _DELIVERABLE_KEYS}
    out.setdefault("req_id", default_req_id)
    if force_discipline in ("system", "narrative", "art", "audio"):
        out["discipline"] = force_discipline
    elif out.get("discipline") not in ("system", "narrative", "art", "audio"):
        out["discipline"] = default_disc if default_disc in ("system", "narrative", "art", "audio") else "system"
    out.setdefault("tree_path", default_tree_path)
    out.setdefault("title", f"{out['req_id']} 交付需求")
    out["tree_path"] = normalize_canonical_tree_path(
        str(out.get("tree_path") or ""),
        discipline=out["discipline"],
        req_id=str(out.get("req_id") or ""),
        default_path=default_tree_path,
        reuse_group=str(out.get("reuse_group") or "") or None,
        title=str(out.get("title") or ""),
    )

    # 1.4 & 1.6: linked_gdd_ref 归一化（兼容 list / 分号拼接 / 非法占位如 GDD-GLOBAL）
    raw_ref = out.get("linked_gdd_ref")
    if isinstance(raw_ref, list):
        raw_ref = raw_ref[0] if raw_ref else default_gdd_ref
    ref_str = str(raw_ref or default_gdd_ref).strip()
    for sep in (";", "；", ",", "，", " "):
        if sep in ref_str:
            ref_str = ref_str.split(sep)[0].strip()
    if valid_gdd_ids and ref_str not in valid_gdd_ids:
        ref_str = default_gdd_ref
    out["linked_gdd_ref"] = ref_str or default_gdd_ref

    if out.get("priority") not in ("P0", "P1", "P2"):
        out["priority"] = "P0"
    if out.get("size_hint") not in ("S", "M", "L"):
        out["size_hint"] = "M"

    # 1.6: canon_refs 白名单过滤
    if "canon_refs" in out:
        raw_canons = out.get("canon_refs")
        if isinstance(raw_canons, str):
            raw_canons = [raw_canons]
        if isinstance(raw_canons, list):
            cleaned_c = [str(c).strip() for c in raw_canons if str(c).strip()]
            if valid_canon_ids is not None:
                cleaned_c = [c for c in cleaned_c if c in valid_canon_ids]
            out["canon_refs"] = list(dict.fromkeys(cleaned_c))
        else:
            out["canon_refs"] = []

    st_map = state_meta or {}
    ev_map = event_meta or {}

    if out["discipline"] == "system":
        # 2.5: 系统表剥离叙事/美术/音频侧字段
        for foreign_k in ("linked_state_ids", "trigger_event_ids", "deliverable_spec", "reuse_group"):
            out.pop(foreign_k, None)
        # 1.5 & 2.1: exposed_state_ids 归一化为 {id, value_type, meaning}
        norm_states: List[Dict[str, str]] = []
        seen_st: set[str] = set()
        for item in out.get("exposed_state_ids") or []:
            if isinstance(item, str):
                sid = item.strip()
                meta = st_map.get(sid, {})
                entry = {"id": sid, "value_type": meta.get("value_type", "number"), "meaning": meta.get("meaning", sid)}
            elif isinstance(item, dict):
                sid = str(item.get("id") or item.get("state_id") or "").strip()
                meta = st_map.get(sid, {})
                entry = {
                    "id": sid,
                    "value_type": str(item.get("value_type") or meta.get("value_type") or "number"),
                    "meaning": str(item.get("meaning") or meta.get("meaning") or sid),
                }
            else:
                continue
            if entry["id"] and entry["id"] not in seen_st:
                seen_st.add(entry["id"])
                norm_states.append(entry)
        out["exposed_state_ids"] = norm_states

        # 1.5: emitted_event_ids 归一化为 {id, meaning}
        norm_events: List[Dict[str, str]] = []
        seen_ev: set[str] = set()
        for item in out.get("emitted_event_ids") or []:
            if isinstance(item, str):
                eid = item.strip()
                meta = ev_map.get(eid, {})
                entry = {"id": eid, "meaning": meta.get("meaning", eid)}
            elif isinstance(item, dict):
                eid = str(item.get("id") or item.get("event_id") or "").strip()
                meta = ev_map.get(eid, {})
                entry = {"id": eid, "meaning": str(item.get("meaning") or meta.get("meaning") or eid)}
            else:
                continue
            if entry["id"] and entry["id"] not in seen_ev and not entry["id"].startswith("IN_"):
                seen_ev.add(entry["id"])
                norm_events.append(entry)
        out["emitted_event_ids"] = norm_events
    else:
        for sys_k in ("inputs", "business_rules", "edge_cases", "exposed_state_ids", "emitted_event_ids"):
            out.pop(sys_k, None)
        # 2.3: trigger_event_ids 剔除误填的 IN_* 输入与非法未声明事件
        if "trigger_event_ids" in out and isinstance(out["trigger_event_ids"], list):
            evs = [str(x).strip() for x in out["trigger_event_ids"] if str(x).strip() and not str(x).strip().startswith("IN_")]
            if ev_map:
                evs = [x for x in evs if x in ev_map]
            out["trigger_event_ids"] = list(dict.fromkeys(evs))
        if "linked_state_ids" in out and isinstance(out["linked_state_ids"], list):
            sts = [str(x).strip() for x in out["linked_state_ids"] if str(x).strip()]
            if st_map:
                sts = [x for x in sts if x in st_map]
            out["linked_state_ids"] = list(dict.fromkeys(sts))
    return out


def run_step3_tree_fill(
    boundary: Step0Boundary,
    skeleton: GameTreeSkeleton,
    canon_entries: List[CanonFactEntry],
    registry: AdapterRegistry,
    *,
    human_directives: Optional[List[str]] = None,
    emit: Optional[LiveEmitter] = None,
    on_progress: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Step3State:
    """
    Step 3 · 沿同一棵冻结骨架树单遍填充：
    - 3A：先并行填主干① SYSTEMS/*（符号表已冻结可真并行），只出规则与跨场景通用表现 + 交互优先级矩阵；
    - 3B：再并行填主干② WORLD/* 叶子，节点内实行「第1拍 5行情绪节拍 → 第2拍 唤醒工种并行填场景绑定需求」；
    - 3C：$0 Python DFS Tree Reduce 确定性归并草稿包；
    - 3D：四工种各自通读归并后的整张纯需求表，独立生成全局 understanding_echo。
    """
    step3 = Step3State()
    directives = [str(x).strip() for x in (human_directives or []) if str(x).strip()]
    valid_gdd_ids = {s.gdd_id for s in skeleton.systems}
    valid_canon_ids = {c.canon_id for c in canon_entries}
    state_meta = {
        s.id: {"value_type": s.value_type or "number", "meaning": s.meaning, "owner_sys": s.owner_sys}
        for s in skeleton.symbol_registry.states
    }
    micro_step3_rule = micro_2d_rule(boundary.scope_tier, MICRO_2D_SCOPE_GUARD_RULE)
    is_zero_text = _is_zero_player_text(boundary, skeleton)
    event_meta = {
        e.id: {"meaning": e.meaning, "owner_sys": e.owner_sys}
        for e in skeleton.symbol_registry.events
    }

    # ---- 3A：并行填充 SYSTEMS/* ----
    def _fill_one_sys(sys_node: Any) -> SystemNodeFill:
        adp = registry.get("specialist:system")
        common_filter_notes: List[str] = []
        if not getattr(sys_node, "needs_common_sfx", True):
            common_filter_notes.append("本系统 needs_common_sfx=false，严禁在 common_deliverables 中输出任何 audio 需求。")
        if not getattr(sys_node, "needs_common_ui_art", True):
            common_filter_notes.append("本系统 needs_common_ui_art=false，严禁在 common_deliverables 中输出任何 art 需求。")
        if is_zero_text:
            common_filter_notes.append(ZERO_PLAYER_TEXT_RULE)
        resp = adp.invoke(
            "step3_fill_system",
            (
                "你是程序系统纯需求专家。严格遵循“只写 What 不写 How”，严禁出现任何引擎名/脚本后缀/类名。"
                f"{STEP3_ROLE_HINTS['system']}"
                f"{ACCEPTANCE_INTENT_RULE}"
                f"{CANONICAL_TREE_PATH_RULE}"
                f"{UI_SIMPLICITY_HARD_RULE}"
                f"{micro_step3_rule}"
                f"{''.join(common_filter_notes)}"
                f"{HUMAN_DIRECTIVES_PROMPT_RULE}"
                f"{FROZEN_CANONICAL_RULE}"
                "一次性产出本系统的 5 槽位、系统需求卡与跨场景通用表现需求（不得重复拆分具体场景资产）。"
                '严格只输出一个合法 JSON 对象：{"anchor_heading": str, "entry_trigger": str, "core_rules": str, '
                '"win_exit": str, "fail_exit": str, "experience_intent": str, "acceptance_oracle": str, "anchor_polish_note": str, '
                '"system_deliverable": {"req_id": str, "discipline": "system", "tree_path": str, "title": str, '
                '"linked_gdd_ref": str, "priority": "P0"|"P1"|"P2", "size_hint": "S"|"M"|"L", '
                '"inputs": [str], "business_rules": [str], "edge_cases": [str], '
                '"exposed_state_ids": [{"id": str, "value_type": str, "meaning": str}], '
                '"emitted_event_ids": [{"id": str, "meaning": str}], "acceptance_criteria": [str]}, '
                '"common_deliverables": [{"req_id": str, "discipline": "art"|"audio", "tree_path": str, "title": str, '
                '"linked_gdd_ref": str, "priority": "P0"|"P1"|"P2", "size_hint": "S"|"M"|"L", '
                '"linked_state_ids": [str], "trigger_event_ids": [str], "reuse_group": str|null, '
                '"deliverable_spec": str, "acceptance_criteria": [str]}]}。'
            ),
            {
                "project_id": boundary.project_id,
                "seed_idea": boundary.seed_idea,
                "root": skeleton.root.model_dump(mode="json"),
                "symbol_registry": skeleton.symbol_registry.model_dump(mode="json"),
                "system_node": sys_node.model_dump(mode="json"),
                "frozen_skeleton": skeleton.model_dump(mode="json"),
                "human_directives": directives,
            },
            timeout_sec=180,
        )
        if not resp.ok:
            raise DeliberationError("ERR_STEP3_SYS_FILL_FAILED", resp.error_message)
        d = resp.payload
        raw_sys_deliv = d.get("system_deliverable")
        if not isinstance(raw_sys_deliv, dict) or not raw_sys_deliv:
            # 1.3: 响应缺少 system_deliverable 包装时从顶层兜底提取
            raw_sys_deliv = {k: v for k, v in d.items() if k in _DELIVERABLE_KEYS}
        sys_deliv_raw = _sanitize_deliverable_dict(
            raw_sys_deliv,
            default_disc="system",
            default_req_id=sys_node.sys_id,
            default_tree_path=sys_node.tree_path,
            default_gdd_ref=sys_node.gdd_id,
            valid_gdd_ids=valid_gdd_ids,
            valid_canon_ids=valid_canon_ids,
            state_meta=state_meta,
            event_meta=event_meta,
            force_discipline="system",
        )
        # 系统交付物的 req_id 必须与骨架 sys_id 对齐：符号表 owner_sys 与第二层任务 ID 都以它为唯一锚点
        sys_deliv_raw["req_id"] = sys_node.sys_id
        common_raws = []
        for x in d.get("common_deliverables", []):
            if not isinstance(x, dict):
                continue
            sanitized = _sanitize_deliverable_dict(
                x,
                default_disc=str(x.get("discipline", "art")),
                default_req_id=f"ART-{sys_node.sys_id.split('-')[-1]}",
                default_tree_path=sys_node.tree_path,
                default_gdd_ref=sys_node.gdd_id,
                valid_gdd_ids=valid_gdd_ids,
                valid_canon_ids=valid_canon_ids,
                state_meta=state_meta,
                event_meta=event_meta,
            )
            # 举一反三硬过滤：遵循骨架 needs_common_sfx / needs_common_ui_art / zero_player_text，
            # 彻底封死静音/无美术/零文字原型被惯性塞入多余 common_deliverables 引发下游死循环。
            disc_val = str(sanitized.get("discipline") or "").strip().lower()
            if disc_val == "audio" and not getattr(sys_node, "needs_common_sfx", True):
                continue
            if disc_val == "art" and not getattr(sys_node, "needs_common_ui_art", True):
                continue
            if disc_val == "narrative" and is_zero_text:
                continue
            common_raws.append(sanitized)
        return SystemNodeFill(
            sys_id=sys_node.sys_id,
            tree_path=sys_node.tree_path,
            gdd_id=sys_node.gdd_id,
            anchor_heading=str(d.get("anchor_heading", f"## {sys_node.title}")),
            entry_trigger=str(d.get("entry_trigger", "")),
            core_rules=str(d.get("core_rules", "")),
            win_exit=str(d.get("win_exit", "")),
            fail_exit=str(d.get("fail_exit", "")),
            experience_intent=str(d.get("experience_intent", "")),
            acceptance_oracle=str(d.get("acceptance_oracle", "")),
            anchor_polish_note=str(d.get("anchor_polish_note", "")),
            system_deliverable=DeliverableDraft.model_validate(sys_deliv_raw),
            common_deliverables=[DeliverableDraft.model_validate(x) for x in common_raws],
        )

    # ---- 3A + 3B：SYSTEMS/*、跨系统并发矩阵与 WORLD/* 无依赖，合并为单波次全并行执行 ----
    all_leaves: List[Tuple[str, WorldSceneLeaf]] = [
        (reg.shared_kit_summary, leaf) for reg in skeleton.world_regions for leaf in reg.leaves
    ]

    def _fill_interaction_matrix() -> List[SystemInteractionRuleDraft]:
        im_resp = registry.get("specialist:system").invoke(
            "step3_interaction_matrix",
            '汇总全部系统状态与事件，产出 system_interaction_matrix 锁死跨系统同帧并发仲裁规则。'
            f"{HUMAN_DIRECTIVES_PROMPT_RULE}"
            '严格只输出一个合法 JSON 对象：{"rules": [{"pair": ["SYS-001", "SYS-002"], "concurrent_trigger": str, "resolution_rule": str}]}。',
            {
                "system_ids": [s.sys_id for s in skeleton.systems],
                "symbol_registry": skeleton.symbol_registry.model_dump(mode="json"),
                "human_directives": directives,
            },
        )
        if not im_resp.ok:
            return []
        allowed_rule_keys = {"pair", "concurrent_trigger", "resolution_rule"}
        return [
            SystemInteractionRuleDraft.model_validate({k: v for k, v in r.items() if k in allowed_rule_keys})
            for r in im_resp.payload.get("rules", [])
            if isinstance(r, dict)
        ]

    def _fill_one_leaf(parent_summary: str, leaf: WorldSceneLeaf) -> WorldSceneFill:
        # 第 1 拍：内容牵头方先写 5 行场景情绪节拍卡
        lead_adp = registry.get(f"specialist:{leaf.lead_discipline}")
        beats_resp = lead_adp.invoke(
            "step3_scene_beats",
            '你是本场景内容牵头方。在唤醒其他工种前，先写 5 行极简场景情绪节拍卡（起承转合与静默/高潮拐点），供其余工种同步对齐。'
            f"{UI_SIMPLICITY_HARD_RULE}"
            f"{micro_step3_rule}"
            f"{HUMAN_DIRECTIVES_PROMPT_RULE}"
            f"{FROZEN_CANONICAL_RULE}"
            '严格只输出一个合法 JSON 对象：{"emotion_beats": [str, str, str, str, str]}。',
            {
                "leaf": leaf.model_dump(mode="json"),
                "parent_summary": parent_summary,
                "root_promise": skeleton.root.core_experience_promise,
                "frozen_skeleton": skeleton.model_dump(mode="json"),
                "human_directives": directives,
            },
        )
        if not beats_resp.ok:
            raise DeliberationError("ERR_STEP3_BEATS_FAILED", beats_resp.error_message)
        beats = [str(x) for x in beats_resp.payload.get("emotion_beats", [])]

        # 第 2 拍：按 needs 开关唤醒内容工种（叙事/美术/音频）读着 5 行节拍并行填场景绑定需求
        active_discs: List[DisciplineName] = [
            d for d in ("narrative", "art", "audio")
            if leaf.needs.get(d, False) and not (d == "narrative" and is_zero_text)  # type: ignore[arg-type]
        ]
        skipped: Dict[str, str] = {
            d: (
                f"项目声明零玩家可见文字（zero_player_text=true），场景 {leaf.tree_path} 跳过叙事交付。"
                if (d == "narrative" and is_zero_text)
                else f"场景节点 {leaf.tree_path} 的 needs.{d}=false，本场景无需新增 {d} 专属交付。"
            )
            for d in ("narrative", "art", "audio")
            if d not in active_discs
        }

        def _fill_disc(disc: DisciplineName) -> DeliverableDraft:
            sp = registry.get(f"specialist:{disc}")
            d_resp = sp.invoke(
                "step3_fill_world_discipline",
                (
                    f"你是{DISCIPLINE_ROLE_ZH.get(disc, disc)}纯需求专家。{STEP3_ROLE_HINTS.get(disc, '')}"
                    f"{ACCEPTANCE_INTENT_RULE}"
                    f"{CANONICAL_TREE_PATH_RULE}"
                    f"{UI_SIMPLICITY_HARD_RULE}"
                    f"{micro_step3_rule}"
                    f"{HUMAN_DIRECTIVES_PROMPT_RULE}"
                    f"{FROZEN_CANONICAL_RULE}"
                    "严格依据本场景 5 行情绪节拍卡与冻结符号表产出场景绑定需求，绝不越界重写全局系统或已冻结设定。"
                    '严格只输出一个合法 JSON 对象：{"deliverable": {"req_id": str, "discipline": "' + disc + '", '
                    '"tree_path": str, "title": str, "linked_gdd_ref": str, "priority": "P0"|"P1"|"P2", "size_hint": "S"|"M"|"L", '
                    '"linked_state_ids": [str], "trigger_event_ids": [str], "canon_refs": [str], "reuse_group": str|null, '
                    '"deliverable_spec": str, "acceptance_criteria": [str]}}。'
                ),
                {
                    "project_id": boundary.project_id,
                    "seed_idea": boundary.seed_idea,
                    "discipline": disc,
                    "leaf": leaf.model_dump(mode="json"),
                    "emotion_beats": beats,
                    "symbol_registry": skeleton.symbol_registry.model_dump(mode="json"),
                    "canon_entries": [c.model_dump(mode="json") for c in canon_entries],
                    "frozen_skeleton": skeleton.model_dump(mode="json"),
                    "human_directives": directives,
                },
                timeout_sec=180,
            )
            if not d_resp.ok:
                raise DeliberationError("ERR_STEP3_WORLD_FILL_FAILED", d_resp.error_message)
            raw_deliv = _sanitize_deliverable_dict(
                d_resp.payload.get("deliverable") or {},
                default_disc=disc,
                default_req_id=f"{disc[:3].upper()}-{leaf.scene_id}",
                default_tree_path=leaf.tree_path,
                default_gdd_ref=(
                    leaf.linked_gdd_refs[0]
                    if leaf.linked_gdd_refs
                    else (
                        str(skeleton.systems[0].gdd_id).strip()
                        if skeleton.systems and str(skeleton.systems[0].gdd_id or "").strip()
                        else ""
                    )
                ),
                valid_gdd_ids=valid_gdd_ids,
                valid_canon_ids=valid_canon_ids,
                state_meta=state_meta,
                event_meta=event_meta,
                force_discipline=disc,
            )
            return DeliverableDraft.model_validate(raw_deliv)

        deliverables: List[DeliverableDraft] = []
        if active_discs:
            with ThreadPoolExecutor(max_workers=len(active_discs)) as sub_ex:
                deliverables = [f.result() for f in [sub_ex.submit(_fill_disc, d) for d in active_discs]]

        return WorldSceneFill(
            scene_id=leaf.scene_id,
            tree_path=leaf.tree_path,
            linked_gdd_refs=list(leaf.linked_gdd_refs),
            emotion_beats=beats,
            deliverables=deliverables,
            skipped_disciplines=skipped,
        )

    safe_emit(
        emit,
        "specialist:system",
        registry.get("specialist:system"),
        kind="typing",
        step="step3",
        text=f"正在并行展开 {len(skeleton.systems)} 个核心系统与并发交互仲裁规则…",
    )
    for disc in ("narrative", "art", "audio"):
        safe_emit(emit, f"specialist:{disc}", registry.get(f"specialist:{disc}"), kind="typing", step="step3", text="正在同步展开关键场景情绪节拍与工种详设清单…")

    progress_lock = threading.Lock()
    systems_total = len(skeleton.systems)
    systems_done = 0
    scenes_total = len(all_leaves)
    scenes_done = 0
    matrix_done = False
    copywriting_done = False
    echoes_total = len(ALL_DISCIPLINES)
    echoes_done = 0
    total_units = max(1, systems_total + scenes_total + 1 + 1 + echoes_total)
    sys_title_map = {s.sys_id: s.title for s in skeleton.systems}
    scene_title_map = {lf.scene_id: lf.title for _, lf in all_leaves}
    active_workers: List[str] = (
        [f"系统 · {s.title}" for s in skeleton.systems]
        + ["并发仲裁矩阵"]
        + [f"场景 · {lf.title}" for _, lf in all_leaves]
    )

    def _emit_progress(phase: str, phase_label: str, current_label: str = "") -> None:
        if on_progress is None:
            return
        with progress_lock:
            completed_units = (
                systems_done
                + scenes_done
                + (1 if matrix_done else 0)
                + (1 if copywriting_done else 0)
                + echoes_done
            )
            percent = 100 if phase == "done" else min(100, int(round(completed_units * 100 / total_units)))
            payload: Dict[str, Any] = {
                "phase": phase,
                "phase_label": phase_label,
                "systems_done": systems_done,
                "systems_total": systems_total,
                "scenes_done": scenes_done,
                "scenes_total": scenes_total,
                "matrix_done": matrix_done,
                "copywriting_done": copywriting_done,
                "echoes_done": echoes_done,
                "echoes_total": echoes_total,
                "completed_units": completed_units,
                "total_units": total_units,
                "percent": percent,
                "current_label": current_label,
                "active_workers": list(active_workers)[:8],
            }
        try:
            on_progress(payload)
        except Exception:
            pass

    def _remove_worker(label: str) -> None:
        if label in active_workers:
            active_workers.remove(label)

    _emit_progress("filling", "并行展开系统与场景", f"正在启动 {len(active_workers)} 项并行任务")

    sys_map: Dict[str, SystemNodeFill] = {}
    world_map: Dict[str, WorldSceneFill] = {}
    total_tasks = len(skeleton.systems) + len(all_leaves) + 1
    with ThreadPoolExecutor(max_workers=max(1, min(12, total_tasks))) as ex:
        fut_kinds: Dict[Any, str] = {}
        for s in skeleton.systems:
            fut_kinds[ex.submit(_fill_one_sys, s)] = "sys"
        fut_kinds[ex.submit(_fill_interaction_matrix)] = "matrix"
        for ps, lf in all_leaves:
            fut_kinds[ex.submit(_fill_one_leaf, ps, lf)] = "leaf"

        for f in as_completed(fut_kinds):
            kind = fut_kinds[f]
            if kind == "sys":
                sf = f.result()
                sys_map[sf.sys_id] = sf
                with progress_lock:
                    systems_done += 1
                    _remove_worker(f"系统 · {sys_title_map.get(sf.sys_id, sf.system_deliverable.title)}")
                _emit_progress("filling", "并行展开系统与场景", f"已完成系统 · {sf.system_deliverable.title}")
                safe_emit(
                    emit,
                    "specialist:system",
                    registry.get("specialist:system"),
                    kind="message",
                    step="step3",
                    text=f"已完成系统「{sf.system_deliverable.title}」规则与验收拆解。",
                    tag=sf.sys_id,
                )
            elif kind == "matrix":
                step3.system_interaction_matrix = f.result()
                with progress_lock:
                    matrix_done = True
                    _remove_worker("并发仲裁矩阵")
                _emit_progress("filling", "并行展开系统与场景", "已完成并发仲裁矩阵")
            else:
                wf = f.result()
                world_map[wf.scene_id] = wf
                sc_label = scene_title_map.get(wf.scene_id, wf.scene_id)
                with progress_lock:
                    scenes_done += 1
                    _remove_worker(f"场景 · {sc_label}")
                _emit_progress("filling", "并行展开系统与场景", f"已完成场景 · {sc_label}")
                first_beat = wf.emotion_beats[0] if wf.emotion_beats else "已完成场景节奏编排"
                safe_emit(
                    emit,
                    "specialist:narrative",
                    registry.get("specialist:narrative"),
                    kind="message",
                    step="step3",
                    text=f"场景「{wf.scene_id}」节拍定调：{first_beat}（产出 {len(wf.deliverables)} 项跨工种清单）。",
                    tag=wf.scene_id,
                )

    for s in skeleton.systems:
        if s.sys_id in sys_map:
            step3.system_fills[s.sys_id] = sys_map[s.sys_id]
    for _, lf in all_leaves:
        if lf.scene_id in world_map:
            step3.world_fills[lf.scene_id] = world_map[lf.scene_id]

    # ---- 3B+：文案填充（零可见文字或全部场景声明不需要叙事时直接跳过，走 tree_reduce explicit_na_refs） ----
    all_leaves_no_narrative = bool(all_leaves) and all(
        not lf.needs.get("narrative", True) for _, lf in all_leaves
    )
    if is_zero_text or all_leaves_no_narrative:
        with progress_lock:
            copywriting_done = True
            active_workers = []
        skip_reason = (
            "项目声明零玩家可见文字（zero_player_text=true），跳过场景文案与文案总则生成，交由 explicit_na_refs 闭合。"
            if is_zero_text
            else "全部场景节点声明 needs.narrative=false，跳过场景文案与文案总则生成，交由 explicit_na_refs 闭合。"
        )
        _emit_progress("copywriting", "跳过场景文案", skip_reason)
        safe_emit(
            emit,
            "specialist:narrative",
            registry.get("specialist:narrative"),
            kind="message",
            step="step3",
            text=skip_reason,
            tag="零文字豁免",
        )
    else:
        with progress_lock:
            active_workers = ["文案主笔"]
        _emit_progress("copywriting", "撰写场景文案", "正在撰写角色名册与各场景文案")
        generate_copywriting_pack(boundary, skeleton, canon_entries, step3, registry, human_directives=directives, emit=emit)
        with progress_lock:
            copywriting_done = True
            active_workers = []
        _emit_progress("copywriting", "撰写场景文案", "已完成场景文案")

    # ---- 3C：$0 Python DFS Tree Reduce 确定性归并 ----
    with progress_lock:
        active_workers = ["确定性归并器"]
    _emit_progress("reducing", "归并策划案与需求表", "正在归并总策划案与四张纯需求表")
    tree_reduce(boundary, skeleton, step3)

    # ---- 3D：四工种通读各自归并后的整张需求表，生成全局 understanding_echo ----
    with progress_lock:
        active_workers = [f"理解复述 · {DISCIPLINE_ROLE_ZH.get(d, d)}" for d in ALL_DISCIPLINES]
    _emit_progress("echoes", "四部门理解复述", "四部门正在独立通读总表并复述理解")

    def _on_echo_done(disc: str) -> None:
        nonlocal echoes_done
        disc_zh = DISCIPLINE_ROLE_ZH.get(disc, disc)
        with progress_lock:
            echoes_done += 1
            _remove_worker(f"理解复述 · {disc_zh}")
        _emit_progress("echoes", "四部门理解复述", f"已完成复述 · {disc_zh}")

    generate_whole_table_echoes(
        boundary, step3, registry, skeleton=skeleton,
        human_directives=directives, emit=emit, on_echo_done=_on_echo_done,
    )
    # 回填进归并草稿
    for disc in ALL_DISCIPLINES:
        if disc in step3.understanding_echoes and disc in step3.reduced_requirements:
            step3.reduced_requirements[disc]["understanding_echo"] = step3.understanding_echoes[disc].model_dump(
                mode="json"
            )
    with progress_lock:
        active_workers = []
    _emit_progress("done", "全部完成", "策划案与四张纯需求表已生成完毕")
    return step3


def _fallback_scene_copy(leaf: WorldSceneLeaf, wf: WorldSceneFill) -> Dict[str, Any]:
    """模型漏写某个场景文案时的兜底：从已定稿的场景节拍/简报里提取可用的最小文案。"""
    beat = wf.emotion_beats[0] if wf.emotion_beats else ""
    narration = str(leaf.delta_brief or beat or leaf.title).strip()
    return {
        "scene_id": leaf.scene_id,
        "scene_heading": leaf.title,
        "narration": short_text(narration, 90),
        "dialogue": [],
        "ui_copy": [{"where": "场景标题", "text": leaf.title}],
        "acceptance_criteria": ["[HARD] 场景标题与提示文案为直白中文，不出现系统代号或现代术语。"],
    }


def _is_zero_player_text(boundary: Step0Boundary, skeleton: GameTreeSkeleton) -> bool:
    """判断项目是否声明了「玩家可见文字严格为零」硬约束（显式开关优先，辅以全局约束/种子确定性检测）。"""
    if bool(getattr(boundary, "zero_player_text", False)):
        return True
    nar_gc = getattr(getattr(skeleton, "root", None), "narrative_global_constraints", None) or {}
    if isinstance(nar_gc, dict) and nar_gc.get("zero_player_text") is True:
        return True
    if detect_zero_player_text(boundary.seed_idea, boundary.negatives):
        return True
    if isinstance(nar_gc, dict) and nar_gc:
        if detect_zero_player_text(json.dumps(nar_gc, ensure_ascii=False)):
            return True
    return False


def generate_copywriting_pack(
    boundary: Step0Boundary,
    skeleton: GameTreeSkeleton,
    canon_entries: List[CanonFactEntry],
    step3: Step3State,
    registry: AdapterRegistry,
    *,
    human_directives: Optional[List[str]] = None,
    emit: Optional[LiveEmitter] = None,
) -> None:
    """
    Step 3B+ · 文案填充：玩法系统（代码/规则）与美术视觉、音频氛围定稿之后，由叙事文案主笔统一产出
    「名字、对白、旁白/简报、界面与提示文案」，按现有 narrative 需求表格式并入各场景需求，
    不改需求表结构、不改交付格式。零玩家可见文字（zero_player_text=true）项目直接跳过，交由 explicit_na_refs 闭合。
    """
    adp = registry.get("specialist:narrative")
    if _is_zero_player_text(boundary, skeleton):
        safe_emit(
            emit,
            "specialist:narrative",
            adp,
            kind="message",
            step="step3",
            text="项目声明零玩家可见文字（zero_player_text=true），已跳过 NAR-COPY-* 与 NAR-COPY-GUIDE 生成。",
            tag="零文字豁免",
        )
        return
    directives = [str(x).strip() for x in (human_directives or []) if str(x).strip()]
    is_micro = str(getattr(boundary, "scope_tier", "") or "").strip() == "micro_2d"
    micro_copy_rule = micro_2d_rule(
        boundary.scope_tier,
        f"{MICRO_2D_SCOPE_GUARD_RULE}{MICRO_2D_COPYWRITING_RULE}",
    )
    safe_emit(
        emit,
        "specialist:narrative",
        adp,
        kind="typing",
        step="step3",
        text=(
            "玩法、美术与音频已经定稿，正在为极简原型撰写标题/按钮/状态提示 HUD 文案…"
            if is_micro
            else "玩法、美术与音频已经定稿，正在为每个场景撰写角色对白与界面文案…"
        ),
    )
    sys_title_by_gdd = {s.gdd_id: s.title for s in skeleton.systems}
    scenes_payload: List[Dict[str, Any]] = []
    for reg in skeleton.world_regions:
        for leaf in reg.leaves:
            wf = step3.world_fills.get(leaf.scene_id)
            if wf is None:
                continue
            scenes_payload.append(
                {
                    "scene_id": leaf.scene_id,
                    "title": leaf.title,
                    "region_title": reg.title,
                    "tree_path": leaf.tree_path,
                    "linked_gdd_refs": list(leaf.linked_gdd_refs),
                    "linked_system_titles": [sys_title_by_gdd[g] for g in leaf.linked_gdd_refs if g in sys_title_by_gdd],
                    "delta_brief": leaf.delta_brief,
                    "emotion_beats": list(wf.emotion_beats),
                    "existing_deliverables": [
                        {
                            "discipline": d.discipline,
                            "title": d.title,
                            "spec_excerpt": d.deliverable_spec,
                            "deliverable_spec": d.deliverable_spec,
                            "acceptance_criteria": list(d.acceptance_criteria),
                        }
                        for d in wf.deliverables
                    ],
                }
            )
    systems_payload = [
        {
            "sys_id": sf.sys_id,
            "title": sf.system_deliverable.title,
            "entry_trigger": sf.entry_trigger,
            "core_rules": sf.core_rules,
            "win_exit": sf.win_exit,
            "fail_exit": sf.fail_exit,
            "experience_intent": sf.experience_intent,
            "business_rules": list(sf.system_deliverable.business_rules),
        }
        for sf in step3.system_fills.values()
    ]
    resp = adp.invoke(
        "step3_copywriting",
        COPYWRITING_PROMPT
        + "\n"
        + micro_copy_rule
        + HUMAN_DIRECTIVES_PROMPT_RULE
        + "\n"
        + FROZEN_CANONICAL_RULE,
        {
            "project_id": boundary.project_id,
            "project_name": boundary.project_name,
            "seed_idea": boundary.seed_idea,
            "root": {
                "ten_sec_store_pitch": skeleton.root.ten_sec_store_pitch,
                "core_experience_promise": skeleton.root.core_experience_promise,
                "narrative_global_constraints": skeleton.root.narrative_global_constraints,
                "shared_entities": [e.model_dump(mode="json") for e in skeleton.root.shared_entities],
            },
            "canon": [c.model_dump(mode="json") for c in canon_entries],
            "frozen_skeleton": skeleton.model_dump(mode="json"),
            "systems": systems_payload,
            "scenes": scenes_payload,
            "human_directives": directives,
        },
        timeout_sec=180,
        max_attempts=2,
    )
    if not resp.ok:
        raise DeliberationError("ERR_STEP3_COPYWRITING_FAILED", resp.error_message)

    raw = resp.payload if isinstance(resp.payload, dict) else {}
    style_guide = str(raw.get("style_guide", "") or "").strip()
    characters: List[Dict[str, str]] = []
    raw_chars = raw.get("characters", [])
    if isinstance(raw_chars, list):
        for c in raw_chars:
            if not isinstance(c, dict):
                continue
            name = str(c.get("name", "") or "").strip()[:24]
            if not name:
                continue
            characters.append(
                {
                    "name": name,
                    "role": str(c.get("role", "") or "").strip()[:48],
                    "voice": str(c.get("voice", "") or "").strip()[:96],
                }
            )
    names = {c["name"] for c in characters}
    raw_scenes = raw.get("scenes", [])
    scene_map: Dict[str, Dict[str, Any]] = {}
    if isinstance(raw_scenes, list):
        for sc in raw_scenes:
            if isinstance(sc, dict):
                sid = str(sc.get("scene_id", "") or "").strip()
                if sid:
                    scene_map[sid] = sc

    anchor_sys = next((s for s in skeleton.systems if s.pillar_origin == "narrative"), None) or (
        skeleton.systems[0] if skeleton.systems else None
    )
    default_gdd_ref = skeleton.systems[0].gdd_id if skeleton.systems else ""
    used_req_ids = {
        d.req_id for sf in step3.system_fills.values() for d in [sf.system_deliverable, *sf.common_deliverables]
    } | {d.req_id for wf in step3.world_fills.values() for d in wf.deliverables}

    def _add_req_id(base: str) -> str:
        rid = base
        idx = 2
        while rid in used_req_ids:
            rid = f"{base}-{idx}"
            idx += 1
        used_req_ids.add(rid)
        return rid

    scene_count = 0
    for reg in skeleton.world_regions:
        for leaf in reg.leaves:
            wf = step3.world_fills.get(leaf.scene_id)
            if wf is None:
                continue
            sc = scene_map.get(leaf.scene_id)
            if not isinstance(sc, dict):
                sc = _fallback_scene_copy(leaf, wf)
            heading = str(sc.get("scene_heading", "") or leaf.title).strip()[:48] or leaf.title
            narration = str(
                sc.get("narration", "") or leaf.delta_brief or (wf.emotion_beats[0] if wf.emotion_beats else leaf.title)
            ).strip()
            dialogue: List[Dict[str, str]] = []
            raw_dialogue = sc.get("dialogue", [])
            if isinstance(raw_dialogue, list):
                for item in raw_dialogue:
                    if not isinstance(item, dict):
                        continue
                    line = str(item.get("line", "") or "").strip()
                    if not line:
                        continue
                    speaker = str(item.get("speaker", "") or "").strip()[:24]
                    if not speaker:
                        speaker = characters[0]["name"] if characters else "主角"
                    dialogue.append({"speaker": speaker, "line": line})
            ui_copy: List[Dict[str, str]] = []
            raw_ui = sc.get("ui_copy", [])
            if isinstance(raw_ui, list):
                for item in raw_ui:
                    if not isinstance(item, dict):
                        continue
                    text = str(item.get("text", "") or "").strip()
                    if not text:
                        continue
                    where = str(item.get("where", "") or "界面提示").strip()[:32] or "界面提示"
                    ui_copy.append({"where": where, "text": text})
            if not ui_copy:
                ui_copy = [{"where": "场景标题", "text": heading}]
            raw_acc = sc.get("acceptance_criteria", [])
            acc = (
                [str(x).strip() for x in raw_acc if str(x).strip()][:5]
                if isinstance(raw_acc, list)
                else []
            )
            acc = normalize_acceptance_criteria(acc)
            for d in dialogue:
                if d["speaker"] not in names and d["speaker"] != "旁白":
                    names.add(d["speaker"])
                    characters.append({"name": d["speaker"], "role": "场景角色", "voice": "与场景基调一致"})
            if is_micro:
                spec_lines = [
                    f"【场景标题】{heading}",
                    "【极简 HUD 文案】仅保留标题、按钮与状态提示，无角色名册与剧情对白。",
                ]
                if dialogue:
                    spec_lines.append("【可选极短提示/对白】")
                    spec_lines.extend(f"- {d['speaker']}：{d['line']}" for d in dialogue)
                spec_lines.append("【界面与提示文案】")
                spec_lines.extend(f"- {u['where']}：{u['text']}" for u in ui_copy)
                if style_guide:
                    spec_lines.append(f"【口吻提示】{short_text(style_guide, 120)}")
                base_acc = [
                    "[HARD] 本场仅产出极简 HUD 文案（标题、按钮与状态提示），短小直白、可直接用于界面实现。",
                    "[HARD] 玩家可见文案是可直接实现的具体中文，不出现系统代号、事件/状态符号、现代术语或占位词。",
                    "[HARD] 界面与提示文案标明出现位置，可直接用于界面实现与验收。",
                    "[HARD] 本场界面与提示文案只保留玩家当下判断/行动必需的信息，不堆叠无来源、无用途或玩家看不懂的内容。",
                ]
                if dialogue:
                    base_acc.insert(1, "[HARD] 对白（如有）均标注说话人，单句不超过 20 个汉字，角色口吻与全局名册一致。")
            else:
                spec_lines = [
                    f"【场景标题】{heading}",
                    f"【开场简报／旁白】{narration}",
                    "【角色对白】（单句 ≤20 字）",
                ]
                if dialogue:
                    spec_lines.extend(f"- {d['speaker']}：{d['line']}" for d in dialogue)
                else:
                    spec_lines.append("- （本场以旁白与界面文案承担表达，不设角色对白）")
                spec_lines.append("【界面与提示文案】")
                spec_lines.extend(f"- {u['where']}：{u['text']}" for u in ui_copy)
                if style_guide:
                    spec_lines.append(f"【口吻提示】{short_text(style_guide, 120)}")
                base_acc = [
                    "[HARD] 本场对白均标注说话人，单句不超过 20 个汉字，角色口吻与全局名册一致。",
                    "[HARD] 玩家可见文案是可直接实现的具体中文台词与界面文字，不出现系统代号、事件/状态符号、现代术语或占位词。",
                    "[HARD] 界面与提示文案标明出现位置，可直接用于界面实现与验收。",
                    "[HARD] 本场界面与提示文案只保留玩家当下判断/行动必需的信息，不堆叠无来源、无用途或玩家看不懂的内容。",
                ]
            acc_clean = list(dict.fromkeys(acc + base_acc))[:6]
            linked_ref = leaf.linked_gdd_refs[0] if leaf.linked_gdd_refs else default_gdd_ref
            if linked_ref not in sys_title_by_gdd and sys_title_by_gdd:
                linked_ref = default_gdd_ref
            copy_req_id = _add_req_id(f"NAR-COPY-{leaf.scene_id}")
            copy_title = (
                f"「{leaf.title}」极简 HUD 文案"
                if is_micro
                else f"「{leaf.title}」角色对白与界面文案"
            )
            wf.deliverables.append(
                DeliverableDraft(
                    req_id=copy_req_id,
                    discipline="narrative",
                    tree_path=normalize_canonical_tree_path(
                        leaf.tree_path,
                        discipline="narrative",
                        req_id=copy_req_id,
                        default_path=leaf.tree_path,
                        title=copy_title,
                    ),
                    title=copy_title,
                    linked_gdd_ref=linked_ref,
                    priority="P0",
                    size_hint="S",
                    linked_state_ids=[],
                    trigger_event_ids=[],
                    canon_refs=[],
                    deliverable_spec="\n".join(spec_lines),
                    acceptance_criteria=acc_clean,
                )
            )
            scene_count += 1

    if not characters and not is_micro:
        characters = [
            {"name": "主角", "role": "玩家角色", "voice": "克制、短句、行动优先"},
            {"name": "同伴", "role": "同行角色", "voice": "沉稳、口语化"},
        ]
    if anchor_sys is not None and step3.system_fills.get(anchor_sys.sys_id):
        sf_anchor = step3.system_fills[anchor_sys.sys_id]
        if is_micro:
            guide_lines = [
                f"【整体文案基调】{style_guide or '短促、克制、直白的中文 HUD 文案，口吻统一。'}",
                "【极简 HUD 文案约定】仅保留极简标题、按钮与状态提示；不设角色名册、不写剧情对白，"
                "不扩写角色关系、剧情分支、多关卡对白或额外音效说明。",
            ]
            guide_acc = [
                "[HARD] 仅保留极简标题、按钮与状态提示等 HUD 文案，不出现角色名册、剧情对白或额外文案扩写。",
                "[HARD] 玩家可见文案不出现系统代号、事件/状态符号、现代术语或占位词。",
                "[HARD] 界面与提示文案精简可读，只保留玩家当下必需的信息，不堆叠无来源或看不懂的解释。",
            ]
        else:
            guide_lines = [
                f"【整体文案基调】{style_guide or '短促、克制、有画面感的中文，口吻统一。'}",
                "【角色名册】",
            ]
            for c in characters:
                role = c.get("role") or "角色"
                voice = c.get("voice") or "口吻与全局基调一致"
                guide_lines.append(f"- {c['name']}（{role}）：{voice}")
            guide_lines.append("【使用说明】各场景角色对白与界面文案必须沿用本名册中的角色名与口吻；新登场角色需在本总则内登记。")
            guide_acc = [
                "[HARD] 各场景对白与界面文案中的角色名、身份与口吻与本名册一致，不出现未登记的主要角色名。",
                "[HARD] 玩家可见文案不出现系统代号、事件/状态符号、现代术语或占位词。",
                "[ADVISORY] 角色台词短促有画面感，不把规则说明写成台词。",
                "[HARD] 界面与提示文案精简可读，只保留玩家当下必需的信息，不堆叠无来源或看不懂的解释。",
            ]
        guide_req_id = _add_req_id("NAR-COPY-GUIDE")
        guide_title = (
            "极简 HUD 文案总则（标题/按钮/状态提示）"
            if is_micro
            else "全局角色名册与文案风格（文案总则）"
        )
        sf_anchor.common_deliverables.append(
            DeliverableDraft(
                req_id=guide_req_id,
                discipline="narrative",
                tree_path=normalize_canonical_tree_path(
                    anchor_sys.tree_path,
                    discipline="narrative",
                    req_id=guide_req_id,
                    default_path="SHARED/UI/COPY-GUIDE",
                    title=guide_title,
                ),
                title=guide_title,
                linked_gdd_ref=anchor_sys.gdd_id,
                priority="P0",
                size_hint="S",
                linked_state_ids=[],
                trigger_event_ids=[],
                canon_refs=[],
                deliverable_spec="\n".join(guide_lines),
                acceptance_criteria=guide_acc,
            )
        )

    safe_emit(
        emit,
        "specialist:narrative",
        adp,
        kind="message",
        step="step3",
        text=(
            f"已写出 {scene_count} 个场景的极简 HUD 文案（无角色名册/无剧情对白）。"
            if is_micro
            else f"已按定稿的系统与美术写出 {len(characters)} 位角色名册，以及 {scene_count} 个场景的角色对白与界面文案。"
        ),
        tag="文案定稿",
    )


def tree_reduce(boundary: Step0Boundary, skeleton: GameTreeSkeleton, step3: Step3State) -> None:
    """
    Step 3C · $0 确定性 Python DFS Tree Reduce：
    - 将冻结骨架 Root 四锁装配为 4 张表的上栏 global_constraints；
    - 沿 SYSTEMS/* 与 WORLD/* 确定性 DFS 归并所有 stage_deliverables；
    - 自动补齐 explicit_na_refs，保证四表各自与 gdd_index 双向覆盖闭合；
    - 确定性渲染 MASTER_GDD.md 与 gdd_index.yaml。
    """
    sys_items: List[Dict[str, Any]] = []
    nar_items: List[Dict[str, Any]] = []
    art_items: List[Dict[str, Any]] = []
    aud_items: List[Dict[str, Any]] = []

    def _serialize_deliverable(d: DeliverableDraft, *, default_path: str = "") -> Dict[str, Any]:
        canon_path = normalize_canonical_tree_path(
            d.tree_path,
            discipline=d.discipline,
            req_id=d.req_id,
            default_path=default_path,
            reuse_group=d.reuse_group,
            title=d.title,
        )
        if d.discipline == "system":
            return {
                "req_id": d.req_id,
                "tree_path": canon_path,
                "title": d.title,
                "linked_gdd_ref": d.linked_gdd_ref,
                "priority": d.priority,
                "size_hint": d.size_hint,
                "inputs": list(d.inputs),
                "business_rules": list(d.business_rules),
                "edge_cases": list(d.edge_cases),
                "exposed_state_ids": list(d.exposed_state_ids),
                "emitted_event_ids": list(d.emitted_event_ids),
                "acceptance_criteria": normalize_acceptance_criteria(d.acceptance_criteria),
            }
        if d.discipline == "narrative":
            return {
                "req_id": d.req_id,
                "tree_path": canon_path,
                "title": d.title,
                "linked_gdd_ref": d.linked_gdd_ref,
                "priority": d.priority,
                "size_hint": d.size_hint,
                "linked_state_ids": list(d.linked_state_ids),
                "trigger_event_ids": list(d.trigger_event_ids),
                "canon_refs": list(d.canon_refs),
                "deliverable_spec": d.deliverable_spec,
                "acceptance_criteria": normalize_acceptance_criteria(d.acceptance_criteria),
            }
        if d.discipline == "art":
            out: Dict[str, Any] = {
                "req_id": d.req_id,
                "tree_path": canon_path,
                "title": d.title,
                "linked_gdd_ref": d.linked_gdd_ref,
                "priority": d.priority,
                "size_hint": d.size_hint,
                "linked_state_ids": list(d.linked_state_ids),
                "trigger_event_ids": list(d.trigger_event_ids),
                "deliverable_spec": d.deliverable_spec,
                "acceptance_criteria": normalize_acceptance_criteria(d.acceptance_criteria),
            }
            if d.reuse_group:
                out["reuse_group"] = d.reuse_group
            return out
        return {
            "req_id": d.req_id,
            "tree_path": canon_path,
            "title": d.title,
            "linked_gdd_ref": d.linked_gdd_ref,
            "priority": d.priority,
            "size_hint": d.size_hint,
            "linked_state_ids": list(d.linked_state_ids),
            "trigger_event_ids": list(d.trigger_event_ids),
            "deliverable_spec": d.deliverable_spec,
            "acceptance_criteria": normalize_acceptance_criteria(d.acceptance_criteria),
        }

    bucket_map = {
        "system": sys_items,
        "narrative": nar_items,
        "art": art_items,
        "audio": aud_items,
    }

    # DFS 主干①：SYSTEMS/*
    gdd_modules: List[Dict[str, Any]] = []
    display_title = (boundary.project_name or "").strip() or boundary.project_id
    md_sections: List[str] = [
        f"# 《{display_title}》核心总策划案（MASTER_GDD）",
        "",
        f"> **体量档位**：`{boundary.scope_tier}` · **主导支柱**：`{' > '.join(boundary.lead_pillars)}` · **阶段范围**：`{skeleton.milestone_scope}`",
        "",
        "## 1. 核心体验承诺与主循环",
        "",
        f"- **商业定位**：{skeleton.root.commercial_positioning}",
        f"- **10 秒商店卖点**：{skeleton.root.ten_sec_store_pitch}",
        f"- **核心体验承诺**：{skeleton.root.core_experience_promise}",
        f"- **完整一局主循环**：{skeleton.core_loop_overview}",
        "",
        "## 2. 核心系统与博弈规则（主干①）",
        "",
    ]

    for sys_node in skeleton.systems:
        sf = step3.system_fills.get(sys_node.sys_id)
        if sf is None:
            continue
        # 兼容历史填肉数据：LLM 可能把 req_id 写成 REQ-SYS-001 等别名；归并前强制归一为骨架 sys_id，
        # 否则按 owner_sys == req_id 的符号归属判断会把全部 state/event 过滤为空，触发跨表闭合误报。
        sf.system_deliverable.req_id = sys_node.sys_id
        bucket_map["system"].append(_serialize_deliverable(sf.system_deliverable, default_path=sys_node.tree_path))
        copy_guide_lines: List[str] = []
        for cd in sf.common_deliverables:
            bucket_map[cd.discipline].append(_serialize_deliverable(cd))
            if cd.discipline == "narrative" and cd.req_id.startswith("NAR-COPY-GUIDE"):
                copy_guide_lines.extend(f"- {ln.strip()}" for ln in cd.deliverable_spec.splitlines() if ln.strip())

        # 历史骨架若存在多个系统节点共用同一 gdd_id，在 gdd_index 中按 gdd_id 合并为单一模块，
        # 保留全部规则/出口与验收判据，保证 gdd_index.modules[*].gdd_id 严格唯一。
        existing_mod = next((m for m in gdd_modules if m.get("gdd_id") == sys_node.gdd_id), None)
        if existing_mod is not None:
            for field in ("entry_trigger", "core_rules", "win_exit", "fail_exit", "experience_intent", "acceptance_oracle"):
                extra = str(getattr(sf, field, "") or "").strip()
                if extra and extra not in str(existing_mod.get(field) or ""):
                    prev = str(existing_mod.get(field) or "").strip()
                    existing_mod[field] = f"{prev}\n\n[{sys_node.title}] {extra}" if prev else extra
            if sys_node.title and sys_node.title not in str(existing_mod.get("title") or ""):
                existing_mod["title"] = f"{existing_mod['title']} / {sys_node.title}"
        else:
            gdd_modules.append(
                {
                    "gdd_id": sys_node.gdd_id,
                    "title": sys_node.title,
                    "pillar_origin": sys_node.pillar_origin,
                    "priority": sys_node.priority,
                    "focus_tier": sys_node.focus_tier,
                    "anchor_heading": sf.anchor_heading,
                    "entry_trigger": sf.entry_trigger,
                    "core_rules": sf.core_rules,
                    "win_exit": sf.win_exit,
                    "fail_exit": sf.fail_exit,
                    "experience_intent": sf.experience_intent,
                    "acceptance_oracle": sf.acceptance_oracle,
                }
            )
        md_sections.extend(
            [
                sf.anchor_heading,
                f"- **模块编号 / 焦点分级**：`{sys_node.gdd_id}` · `{sys_node.focus_tier}` · 引导时机 `{sys_node.onboarding_phase}`",
                f"- **触发入口**：{sf.entry_trigger}",
                f"- **核心规则**：{sf.core_rules}",
                f"- **胜出条件**：{sf.win_exit}",
                f"- **失败/风险出口**：{sf.fail_exit}",
                f"- **体验意图**：{sf.experience_intent}",
                f"- **客观验收判据**：{sf.acceptance_oracle}",
            ]
        )
        if sf.anchor_polish_note:
            md_sections.append(f"- **高光微打磨**：{sf.anchor_polish_note}")
        if copy_guide_lines:
            md_sections.append("- **全局文案总则**：")
            md_sections.extend(f"  {ln}" for ln in copy_guide_lines)
        md_sections.append("")

    # DFS 主干②：WORLD/*
    md_sections.extend(["## 3. 场景体验与节拍（主干②）", ""])
    for reg in skeleton.world_regions:
        md_sections.append(f"### 区域：{reg.title}（`{reg.tree_path}`）")
        md_sections.append(f"- 区域共享套件：{reg.shared_kit_summary} · 共享 NPC：{', '.join(reg.shared_npc_pool)} · 主声景：{reg.region_bgm_summary}")
        for leaf in reg.leaves:
            wf = step3.world_fills.get(leaf.scene_id)
            if wf is None:
                continue
            md_sections.append(f"#### 场景：{leaf.title}（`{leaf.tree_path}` · 归属 `{', '.join(leaf.linked_gdd_refs)}`）")
            for beat in wf.emotion_beats:
                md_sections.append(f"- {beat}")
            for d in wf.deliverables:
                bucket_map[d.discipline].append(_serialize_deliverable(d, default_path=wf.tree_path))
                if d.discipline == "narrative" and d.req_id.startswith("NAR-COPY-"):
                    md_sections.append(f"- **场景文案（{d.title}）**：")
                    md_sections.extend(f"  - {ln.strip()}" for ln in d.deliverable_spec.splitlines() if ln.strip())
        md_sections.append("")

    # 2.1 / 2.4 / 2.7: 归并阶段按符号表补全 value_type 并按 owner_sys 去重，防第二层报状态/事件重复声明
    state_owner = {s.id: s.owner_sys for s in skeleton.symbol_registry.states}
    state_type = {s.id: (s.value_type or "number") for s in skeleton.symbol_registry.states}
    state_meaning = {s.id: (s.meaning or s.id) for s in skeleton.symbol_registry.states}
    event_owner = {e.id: e.owner_sys for e in skeleton.symbol_registry.events}
    event_meaning = {e.id: (e.meaning or e.id) for e in skeleton.symbol_registry.events}
    seen_declared_states: set[str] = set()
    seen_declared_events: set[str] = set()
    for sys_item in bucket_map["system"]:
        req_id = sys_item.get("req_id", "")
        dedup_st = []
        for s in sys_item.get("exposed_state_ids") or []:
            sid = s.get("id", "") if isinstance(s, dict) else str(s)
            if not sid:
                continue
            owner = state_owner.get(sid)
            if owner and owner != req_id:
                continue
            if sid in seen_declared_states:
                continue
            seen_declared_states.add(sid)
            if isinstance(s, dict):
                s = dict(s)
                s.setdefault("value_type", state_type.get(sid, "number"))
                s.setdefault("meaning", state_meaning.get(sid, sid))
                dedup_st.append(s)
            else:
                dedup_st.append({"id": sid, "value_type": state_type.get(sid, "number"), "meaning": state_meaning.get(sid, sid)})
        # 补齐骨架符号表里明确归属本系统但填肉遗漏的状态声明，保障跨表闭合
        for sym_s in skeleton.symbol_registry.states:
            if sym_s.owner_sys == req_id and sym_s.id not in seen_declared_states:
                seen_declared_states.add(sym_s.id)
                dedup_st.append({"id": sym_s.id, "value_type": sym_s.value_type or "number", "meaning": sym_s.meaning or sym_s.id})
        sys_item["exposed_state_ids"] = dedup_st

        dedup_ev = []
        for e in sys_item.get("emitted_event_ids") or []:
            eid = e.get("id", "") if isinstance(e, dict) else str(e)
            if not eid or eid.startswith("IN_"):
                continue
            owner = event_owner.get(eid)
            if owner and owner != req_id:
                continue
            if eid in seen_declared_events:
                continue
            seen_declared_events.add(eid)
            if isinstance(e, dict):
                dedup_ev.append({"id": eid, "meaning": e.get("meaning") or event_meaning.get(eid, eid)})
            else:
                dedup_ev.append({"id": eid, "meaning": event_meaning.get(eid, eid)})
        for sym_e in skeleton.symbol_registry.events:
            if sym_e.owner_sys == req_id and sym_e.id not in seen_declared_events and not sym_e.id.startswith("IN_"):
                seen_declared_events.add(sym_e.id)
                dedup_ev.append({"id": sym_e.id, "meaning": sym_e.meaning or sym_e.id})
        sys_item["emitted_event_ids"] = dedup_ev

    # 保留符合命名规则的未声明引用，交 Step 4 审计和补声明，避免混合表静默丢失绑定。
    for disc in ("narrative", "art", "audio"):
        for item in bucket_map[disc]:
            if seen_declared_states and "linked_state_ids" in item:
                item["linked_state_ids"] = [x for x in item["linked_state_ids"] if x in seen_declared_states
                                            or re.fullmatch(r"ST_[A-Z0-9][A-Za-z0-9_]*", str(x))]
            if seen_declared_events and "trigger_event_ids" in item:
                item["trigger_event_ids"] = [
                    x for x in item["trigger_event_ids"] if not str(x).startswith("IN_") and (
                        x in seen_declared_events or re.fullmatch(r"EVT_[A-Z0-9][A-Za-z0-9_]*", str(x)))
                ]

    all_gdd_ids = [m["gdd_id"] for m in gdd_modules]
    first_5min_concepts = sum(s.concept_count for s in skeleton.systems if s.onboarding_phase == "first_5min")
    anchor_count = sum(1 for s in skeleton.systems if s.focus_tier == "ANCHOR")

    step3.reduced_master_gdd_md = "\n".join(md_sections).rstrip() + "\n"
    step3.reduced_gdd_index = {
        "schema_version": "gdd_index/v1.2",
        "source_document": "MASTER_GDD.md",
        "rubric_coverage_map": {},
        "pacing_summary": {
            "first_5min_new_concepts": first_5min_concepts,
            "anchor_module_count": anchor_count,
        },
        "modules": gdd_modules,
    }

    gc_map: Dict[DisciplineName, Dict[str, Any]] = {
        "system": skeleton.root.system_global_constraints,
        "narrative": skeleton.root.narrative_global_constraints,
        "art": skeleton.root.art_global_constraints,
        "audio": skeleton.root.audio_global_constraints,
    }

    reduced_reqs: Dict[DisciplineName, Dict[str, Any]] = {}
    for disc in ALL_DISCIPLINES:
        items = bucket_map[disc]
        covered = {it["linked_gdd_ref"] for it in items}
        explicit_na = [
            {"gdd_id": gid, "reason": f"本阶段模块 {gid} 按树节点 needs 开关显式声明无需 {disc} 专属交付。"}
            for gid in all_gdd_ids
            if gid not in covered
        ]
        table: Dict[str, Any] = {
            "schema_version": f"{disc}_requirements/v1.1",
            "discipline": disc,
            "milestone_scope": skeleton.milestone_scope,
            "explicit_na_refs": explicit_na,
            "global_constraints": gc_map[disc],
            "stage_deliverables": items,
        }
        if disc in step3.understanding_echoes:
            table["understanding_echo"] = step3.understanding_echoes[disc].model_dump(mode="json")
        if disc == "system":
            table["system_interaction_matrix"] = [r.model_dump(mode="json") for r in step3.system_interaction_matrix]
        reduced_reqs[disc] = table

    step3.reduced_requirements = reduced_reqs


def generate_whole_table_echoes(
    boundary: Step0Boundary,
    step3: Step3State,
    registry: AdapterRegistry,
    *,
    skeleton: Optional[GameTreeSkeleton] = None,
    human_directives: Optional[List[str]] = None,
    emit: Optional[LiveEmitter] = None,
    on_echo_done: Optional[Callable[[str], None]] = None,
) -> None:
    """Step 3D：四工种各自通读归并后的整张需求表，独立生成 ≤150 字全局 understanding_echo。"""
    for d in ALL_DISCIPLINES:
        safe_emit(emit, f"specialist:{d}", registry.get(f"specialist:{d}"), kind="typing", step="step3", text="正在通读总表并复述理解…")
    directives = [str(x).strip() for x in (human_directives or []) if str(x).strip()]

    def _echo_one(disc: DisciplineName) -> Tuple[DisciplineName, UnderstandingEchoDraft]:
        adp = registry.get(f"specialist:{disc}")
        tbl = step3.reduced_requirements.get(disc, {})
        resp = adp.invoke(
            "step3_understanding_echo",
            f'你是 {disc} 专家。通读已归并的整张 {disc} 纯需求表，用 <=150 字大白话输出反向复述，验证对整部游戏体验理解无跑偏。'
            f"{HUMAN_DIRECTIVES_PROMPT_RULE}"
            "复述只能压缩与转述表内明确写出的事实；不得另造专名、原文台词、数字或与表内/冻结骨架不一致的新说法。"
            '严格只输出一个合法 JSON 对象：{"summary": str, "anti_examples": [str, str]}。',
            {
                "project_id": boundary.project_id,
                "seed_idea": boundary.seed_idea,
                "discipline": disc,
                "global_constraints": tbl.get("global_constraints", {}),
                "frozen_skeleton": skeleton.model_dump(mode="json") if skeleton is not None else None,
                "milestone_scope": tbl.get("milestone_scope", ""),
                "deliverables_summary": [
                    {
                        "req_id": x["req_id"],
                        "title": x["title"],
                        "linked_gdd_ref": x["linked_gdd_ref"],
                        "deliverable_spec": str(x.get("deliverable_spec") or ""),
                        "business_rules": list(x.get("business_rules", [])),
                        "acceptance_criteria": list(x.get("acceptance_criteria", [])),
                    }
                    for x in tbl.get("stage_deliverables", [])
                ],
                "human_directives": directives,
            },
        )
        if not resp.ok:
            raise DeliberationError("ERR_STEP3_ECHO_FAILED", resp.error_message)
        return disc, UnderstandingEchoDraft(
            summary=str(resp.payload.get("summary", "")).strip(),
            anti_examples=[str(x) for x in resp.payload.get("anti_examples", [])[:2]],
        )

    with ThreadPoolExecutor(max_workers=4) as ex:
        futs = [ex.submit(_echo_one, d) for d in ALL_DISCIPLINES]
        for f in as_completed(futs):
            disc, echo = f.result()
            step3.understanding_echoes[disc] = echo
            if on_echo_done is not None:
                try:
                    on_echo_done(disc)
                except Exception:
                    pass
            safe_emit(
                emit,
                f"specialist:{disc}",
                registry.get(f"specialist:{disc}"),
                kind="message",
                step="step3",
                text=f"我理解的这部作品：{echo.summary}",
                tag="理解对齐",
            )
