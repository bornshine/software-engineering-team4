from __future__ import annotations

"""L1 讨论层的「说人话」工具。

本模块只做两件事：
1. 把骨架里的内部编号（SYS-/GDD-/ST_/EVT_/tree_path/字段名）映射成游戏策划一眼能懂的中文名称；
2. 把面向人类导演的说明文本压成简洁短句（完整内容仍可在详情里展开）。

提示词（生成侧）与前端/复盘（展示侧）共用这里的同一份规则，避免口径漂移。
"""

import re
from functools import lru_cache
from typing import Any, Dict, List, Optional, Tuple

ROLE_ZH: Dict[str, str] = {
    "lead_designer": "主策划",
    "commercial_player": "玩家视角",
    "narrative": "叙事策划",
    "tech": "程序评估",
    "art": "美术评估",
}

REVIEWER_ROLE_ZH: Dict[str, str] = {
    "commercial_player": "玩家视角",
    "narrative": "叙事策划",
    "tech": "程序评估",
    "art": "美术评估",
}

# 旧文本里偶尔夹带的英文单词 / 角色代号（不带方括号时）也直接翻成中文。
BARE_WORD_ZH: Dict[str, str] = {
    "lead_designer": "主策划",
    "commercial_player": "玩家视角",
    "narrative": "叙事",
    "tech": "程序",
    "art": "美术",
    "gameplay": "玩法",
    "audio": "音频",
    "enum": "可选值",
    "bool": "开关值",
}

SYMBOL_WORD_ZH: Dict[str, str] = {
    "PARRY": "弹反",
    "WINDOW": "窗口",
    "OPEN": "开启",
    "CLOSE": "关闭",
    "TELEGRAPH": "前摇",
    "START": "开始",
    "SUCCESS": "成功",
    "FAIL": "失败",
    "FAILURE": "失败",
    "CAUSE": "原因",
    "EXPOSURE": "暴露",
    "ALERT": "警讯",
    "ARROW": "箭雨",
    "MISREAD": "误判",
    "MIRROR": "镜像",
    "BODY": "身体",
    "LOST": "失守",
    "ENCIRCLE": "合围",
    "TIMER": "倒计时",
    "TIMEOUT": "超时",
    "RUN": "本局",
    "SETTLE": "结算",
    "PLAYER": "玩家",
    "ALIVE": "存活",
    "SEIZE": "夺械",
    "COMPLETE": "完成",
    "LIGHT": "光源",
    "DRAG": "拖动",
    "PATH": "路径",
    "SWITCH": "切换",
    "SHADOW": "影",
    "BRIDGE": "桥",
    "COLLAPSE": "坍塌",
    "ESCORT": "押运",
    "ARRIVE": "抵达",
    "REAR": "断后",
    "ENGAGE": "接敌",
    "MERGE": "合流",
    "TIGHTEN": "收紧",
    "SEAL": "朱章",
    "STAMP": "落印",
    "SCENE": "场景",
    "CUT": "切幕",
    "BGM": "音乐",
    "DROP": "顿点",
    "REPLAY": "重玩",
    "MODIFIER": "变数",
    "OWNER": "归属",
    "MODE": "模式",
    "ACTIVE": "生效",
    "PROGRESS": "进度",
    "STAGE": "阶段",
    "PHASE": "阶段",
    "COUNT": "计数",
    "SEAL_COUNT": "朱章数",
}

DISCIPLINE_ZH: Dict[str, str] = {
    "system": "程序系统",
    "narrative": "叙事文案",
    "art": "美术视觉",
    "audio": "音频声景",
}

EXIT_TYPE_ZH: Dict[str, str] = {
    "COMPROMISE_THIRD_WAY": "折中方案",
    "PILLAR_WEIGHT_RULING": "按核心方向拍板",
    "HUMAN_AB_CHOICE": "按你的选择定调",
}

# 给所有 L1 生成环节共用的写作规矩：面向人类策划，不写工程黑话。
PLAIN_WRITING_RULES = (
    "【给人类策划看的直白写法】读者是游戏策划/导演，不是程序员：说明文字必须用简洁直白的中文，"
    "禁止出现内部编号、树路径、字段名与代码符号（例如 SYSTEMS/…、GDD-Mxx、SYS-xxx、RGN-xx、SCN-xx、"
    "ST_*/EVT_*/IN_*、symbol_registry、snake_case 字段名）；需要指代对象时直接写它的中文名称/标题。"
    "每条只讲两件事：现在哪里不对（玩家或策划会看到什么坏结果）、建议怎么改（改完和现在有什么不同）。"
)

PITCH_WRITING_RULES = (
    "【游戏速览写法】root.ten_sec_store_pitch 是给人类导演一眼看懂并核对信息的短简介："
    "用 2~3 句、约 80~140 字、有画面感的中文，讲清这是什么游戏、玩家在做什么、最独特的钩子或张力是什么；"
    "像预告片旁白或商店简介，不写编号、路径、字段名和工程黑话。"
    "root.core_experience_promise 用 1~2 句写清玩家会获得的核心体验与承诺。"
)

UI_SIMPLICITY_HARD_RULE = (
    "【UI 精简硬性规定（适用所有工种、所有系统/场景/文案，必须遵守）】"
    "界面与玩家可见信息必须精简，只保留玩家此刻做判断或行动所必需的最小内容，宁少勿多："
    "同一屏同一时刻只突出一个行动焦点；能用图标、形状、颜色、短词说清的，绝不写长句；"
    "严禁堆砌与当前操作无关的装饰性文字、设定解说、重复提示、内部术语/系统代号、占位词和玩家看不懂、用不上的「莫名其妙信息」；"
    "任何新增的 HUD 元素、弹层、提示或文案都必须能说明「何时出现、玩家看到后要做什么、何时消失」，说明不了就删除；"
    "前摇读条、关键判定、交互热区永远不被浮字、批注、印章、转场或装饰遮挡；"
    "同一时间只教学一个新操作/新概念，首屏/第一幕不一次性抛出多个概念；"
    "每个界面或场景必须给出明确的信息预算（同屏元素数、文字行数或字数上限），并把精简与可读性写成可验收标准；"
    "需求与文案里不得出现没有来源、没有用途、无法对应到实际玩法或场景的信息。"
)

HUMAN_DIRECTIVES_PROMPT_RULE = (
    "【人类导演补充（human_directives）】如果输入里带有 human_directives，那是人类导演亲口写下的想法与修改意见，"
    "优先级高于模型自行发挥：必须逐条理解并落实进你产出的方案/定调/需求/文案中；与旧设定或既有条款冲突时，"
    "以人类最新意见为准并做自洽调整，不得忽略、不得只在口头说明里提一句而正文不改。"
)

# ---------------------------------------------------------------------------
# 极简模式（micro_2d）专属提示词：只在该档位生效，常规项目提示词保持原样。
# ---------------------------------------------------------------------------

MICRO_2D_SCOPE_GUARD_RULE = (
    "【极简模式 micro_2d 边界硬约束】本项目是极简单屏/单键最小可玩原型："
    "严禁擅自扩写节奏窗口、复杂连击系统、多关卡（关卡序列）、多余音效或角色对白；"
    "只保留一条核心单点交互闭环与最小界面、即时反馈。"
)

MICRO_2D_IDEATION_EXEMPTION_RULE = (
    "【极简模式 micro_2d 评审豁免】豁免强制「博弈代价曲线 / 节奏惩罚 / 复杂连击系统」要求："
    "纯直觉的单点交互闭环可直接评为 GREEN 并可落地；"
    "严禁以缺少博弈代价、节奏惩罚或复杂连击为由打回，也严禁倒逼扩写额外系统、关卡、节奏窗口、连击、音效或对白。"
    "tension_tradeoff 只需写最小即时反馈或失败约束，不得留空。"
)

MICRO_2D_SKELETON_RULE = (
    "【极简模式 micro_2d 骨架豁免】允许 needs_common_sfx=false（不强制要求 BGM，region_bgm_summary 可留空或写“无”），"
    "允许 leaves.needs.audio=false、leaves.needs.narrative=false；"
    "只保留最小闭环模块数（建议 1 个核心系统、1 个最小可玩场景，不堆叠多余系统/美术/音频模块）；"
    "严禁扩写节奏窗口、复杂连击系统、多关卡或多余音效/对白。"
)

MICRO_2D_COPYWRITING_RULE = (
    "【极简模式 micro_2d 文案豁免】允许 characters 为空（无角色名册）、允许 dialogue 为空数组 []（无剧情对白），"
    "无需长旁白；常规极简原型只需产出极简标题、按钮文案与状态提示等 HUD 文案（短小直白）。"
    "若需求明确声明零玩家可见文字（zero_player_text=true，即无标题、无按钮标签、无提示、无 HUD、无弹层），"
    "则不得生成任何 ui_copy、场景文案或玩家可见文案任务（严格与仅无对白但有按钮/标题的轻叙事区分）。"
    "严禁擅自扩写角色关系、剧情分支、多关卡对白或额外音效说明。"
)

ZERO_PLAYER_TEXT_RULE = (
    "【零玩家可见文字硬约束（zero_player_text=true）】本项目明确要求玩家可见文字严格为零"
    "（无标题、无按钮标签、无提示、无 HUD、无弹层）："
    "narrative_global_constraints 必须显式设置 zero_player_text=true，各场景 leaves.needs.narrative 必须为 false，"
    "严禁生成任何需要玩家可见中文/界面文字的叙事需求或 HUD 文案条款（走 explicit_na_refs 显式声明无需叙事交付）。"
)


def micro_2d_rule(scope_tier: Any, rule: str) -> str:
    """仅在极简档位返回对应提示词规则，其他档位返回空串以保持原提示词 100% 不变。"""
    return rule if str(scope_tier or "").strip() == "micro_2d" else ""

# 常见骨架字段 / 规则键 → 策划术语。
FIELD_TERMS: Dict[str, str] = {
    # 根节点与全局规则
    "root": "整体设定",
    "milestone_scope": "本轮目标范围",
    "commercial_positioning": "商业定位",
    "ten_sec_store_pitch": "十秒卖点",
    "core_experience_promise": "核心体验承诺",
    "shared_entities": "共享实体",
    "system_global_constraints": "全局玩法规则",
    "narrative_global_constraints": "全局叙事规则",
    "art_global_constraints": "全局美术规则",
    "audio_global_constraints": "全局音频规则",
    "single_judgement_rule": "唯一接敌判断规则",
    "parry_window_priority": "弹反窗口优先规则",
    "drag_light_downgrade": "拖光降级规则",
    "mirror_body_rule": "双体镜像规则",
    "shared_escort_input_layer": "押运共用输入层",
    "run_duration_cap": "单局时长上限",
    "transparency_rule": "信息公开规则",
    "no_hp_rule": "无血条规则",
    "deterministic_readability": "结果可预期",
    "restart_budget": "重开时间预算",
    "weight_tier": "叙事浓度档位",
    "briefing_channel": "简报交代方式",
    "diegetic_naming": "代入式命名",
    "seal_as_narrative": "朱章叙事用法",
    "no_character_arc": "不设角色成长线",
    "failure_voice": "失败复述文案",
    "base_style": "美术基底风格",
    "camera": "镜头视角",
    "palette_tokens": "色板规范",
    "seal_annotation_layer": "朱红批注层",
    "transition_three_forms": "转场三式",
    "readability_first": "可读性优先",
    "cost_budget": "成本预算",
    "music_layering": "音乐分层",
    "seal_stinger": "印章音效锚点",
    "no_voice_over": "不做全程配音",
    "sfx_palette": "音效音色",
    "ducking": "背景乐自动压低",
    "audio_readability": "听觉可读性",
    # 骨架结构与节点字段
    "core_loop_overview": "核心循环总览",
    "symbol_registry": "状态与事件表",
    "symbol_registry.states": "状态表",
    "symbol_registry.events": "事件表",
    "symbol_registry.inputs": "输入表",
    "world_regions": "场景区域",
    "shared_npc_pool": "区域共享角色",
    "shared_kit_summary": "区域共用素材",
    "region_bgm_summary": "区域音乐说明",
    "brief_goal": "系统设计目标",
    "delta_brief": "场景简报",
    "linked_gdd_refs": "关联模块",
    "linked_gdd_ref": "关联模块",
    "lead_discipline": "牵头工种",
    "onboarding_phase": "上手阶段",
    "focus_tier": "重点级别",
    "concept_count": "新概念数量",
    "owner_sys": "归属系统",
    "pillar_origin": "来源方向",
    "needs_common_ui_art": "需要通用界面美术",
    "needs_common_sfx": "需要通用音效",
    "acceptance_oracle": "验收标准",
    "acceptance_criteria": "验收标准",
    "deliverable_spec": "交付说明",
    "business_rules": "规则条目",
    "edge_cases": "边界情况",
    "entry_trigger": "触发条件",
    "core_rules": "核心规则",
    "win_exit": "成功结局",
    "fail_exit": "失败结局",
    "understanding_echoes": "四部门理解复述",
    "understanding_echo": "方案理解复述",
    "reduced_requirements": "纯需求表",
    "reduced_master_gdd_md": "总策划案",
    "reduced_gdd_index": "模块索引",
    "pacing_summary": "节奏总览",
    "explicit_na_refs": "明确不做的说明",
    "stage_deliverables": "分阶段交付清单",
    "exposed_state_ids": "用到的状态",
    "emitted_event_ids": "触发的事件",
    "trigger_event_ids": "触发事件",
    "linked_state_ids": "关联状态",
    "canon_refs": "核心设定引用",
    "source_tag": "来源",
    "golden_sparks": "额外亮眼脑洞",
    "auditor_notes": "体检总评",
    "suggested_fix": "建议改法",
    "target_tree_path": "要改的节点",
    "target_tree_paths": "要改的节点",
    "failure_reason": "问题说明",
    "proposed_alternative": "建议改法",
    "resulting_decision": "选后方案",
    "triage_reason": "争议点",
    "final_decision": "最终决定",
    "human_ab_options": "可选方案",
    "adr_rationale": "决策理由",
}

# 常见枚举/代码取值 → 中文。
ENUM_TERMS: Dict[str, str] = {
    "SCOUT": "局势阅读",
    "SEIZE": "接敌夺械",
    "ESCORT": "光影押运",
    "BREAKOUT": "双体突围",
    "SETTLE": "结算",
    "LIGHT_ROAD": "光路",
    "SHADOW_BRIDGE": "影桥",
    "SYNC": "同层同步",
    "REAR_GUARD": "自动断后",
    "MERGED": "已合流",
    "LOST": "失守",
    "ENEMY": "敌方停放",
    "CAPTURED": "已夺械",
    "DESTROYED": "被毁",
    "TELEGRAPH_MISREAD": "前摇误判",
    "EXPOSURE_ARROW": "暴露过高",
    "MIRROR_LOST": "单体深入",
    "ENCIRCLE_TIMEOUT": "拖时过长",
    "FASTER_ENCIRCLE": "合围更快",
    "NARROW_SHADOW": "影桥更窄",
    "TWIN_TIGHT": "双体联动更紧",
    "HARD_CONSTRAINT": "硬性红线",
    "DESIGN_SUGGESTION": "优化建议",
    "BLOCKING": "必须修复",
    "WARNING": "建议优化",
}

# 需求/分歧/决策编号的通用清理（展示时只保留中文角色与标题）。
_IDS_NOISE_RE = re.compile(
    r"\b(?:CP-V0-\d+|TECH-\d+|ART-\d+|NAR-\d+|COM-\d+|CONF-\d+|ADR-\d+)\b"
)
_PAREN_IDS_RE = re.compile(
    r"[（(]\s*(?:CP-V0-\d+|TECH-\d+|ART-\d+|NAR-\d+|COM-\d+|CONF-\d+|ADR-\d+)\s*[）)]"
)
_DOTTED_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_])[a-z][a-z0-9_]*(?:\.[a-z_][a-z0-9_]*)+(?![A-Za-z0-9_])")
_SNAKE_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_])[a-z][a-z0-9]*(?:_[a-z0-9]+)+(?![A-Za-z0-9_])")
_LEFTOVER_SYMBOL_RE = re.compile(r"(?<![A-Za-z0-9_])(ST|EVT|IN)_[A-Z0-9][A-Za-z0-9_]*(?![A-Za-z0-9_])")
_LEGACY_MERGE_NOTE_RE = re.compile(r"（已合稿修订：[\s\S]*）\s*$")


def role_zh(role: Any) -> str:
    key = str(role or "")
    return ROLE_ZH.get(key) or REVIEWER_ROLE_ZH.get(key) or key or "成员"


def _short_meaning(meaning: str, fallback: str) -> str:
    text = str(meaning or "").strip()
    if not text:
        return fallback
    text = re.split(r"[；;。\n]", text)[0]
    text = text.split("：")[0]
    text = re.split(r"[，,]", text)[0]
    text = text.replace("是否", "")
    text = re.sub(r"\s+", " ", text).strip(" -_·")
    if len(text) > 14:
        text = text[:13] + "…"
    return text or fallback


def _iter_model(obj: Any, attr: str) -> List[Any]:
    value = getattr(obj, attr, None)
    return list(value) if isinstance(value, list) else []


def build_reader_payload(session: Any) -> Dict[str, Any]:
    """从当前会话生成展示层所需的「人话词典」：raw token → 中文名 / 节点名称。"""
    targets: Dict[str, Dict[str, str]] = {}
    tokens: Dict[str, str] = dict(FIELD_TERMS)

    def add_target(token: Any, kind: str, name: str) -> None:
        tok = str(token or "").strip()
        if not tok or tok in targets:
            return
        targets[tok] = {"kind": kind, "name": name}
        tokens[tok] = f"「{name}」"

    step2 = getattr(session, "step2", None)
    skeleton = None
    if step2 is not None:
        skeleton = getattr(step2, "frozen_skeleton", None) or getattr(step2, "current_skeleton", None)
        for sub in _iter_model(step2, "submissions"):
            for prop in _iter_model(sub, "proposals"):
                pid = str(getattr(prop, "proposal_id", "") or "")
                if pid:
                    tokens.setdefault(pid, role_zh(getattr(prop, "reviewer_role", "")))
        for prop in _iter_model(step2, "pile_a_proposals"):
            pid = str(getattr(prop, "proposal_id", "") or "")
            if pid:
                tokens.setdefault(pid, role_zh(getattr(prop, "reviewer_role", "")))

    if skeleton is not None:
        for sys_node in _iter_model(skeleton, "systems"):
            title = str(getattr(sys_node, "title", "") or getattr(sys_node, "sys_id", "") or "未命名系统")
            for tok in (
                getattr(sys_node, "sys_id", ""),
                getattr(sys_node, "tree_path", ""),
                getattr(sys_node, "gdd_id", ""),
            ):
                add_target(tok, "核心系统", title)
        for region in _iter_model(skeleton, "world_regions"):
            r_title = str(getattr(region, "title", "") or getattr(region, "region_id", "") or "未命名区域")
            for tok in (getattr(region, "region_id", ""), getattr(region, "tree_path", "")):
                add_target(tok, "关卡区域", r_title)
            for leaf in _iter_model(region, "leaves"):
                l_title = str(getattr(leaf, "title", "") or getattr(leaf, "scene_id", "") or "未命名场景")
                for tok in (getattr(leaf, "scene_id", ""), getattr(leaf, "tree_path", "")):
                    add_target(tok, "关键场景", l_title)

        symbol_registry = getattr(skeleton, "symbol_registry", None)
        if symbol_registry is not None:
            for st in _iter_model(symbol_registry, "states"):
                sid = str(getattr(st, "id", "") or "")
                if sid:
                    label = _short_meaning(str(getattr(st, "meaning", "") or ""), sid)
                    tokens.setdefault(sid, f"「{label}」")
            for ev in _iter_model(symbol_registry, "events"):
                eid = str(getattr(ev, "id", "") or "")
                if eid:
                    label = _short_meaning(str(getattr(ev, "meaning", "") or ""), eid)
                    tokens.setdefault(eid, f"「{label}」")
            for inp in _iter_model(symbol_registry, "inputs"):
                iid = str(getattr(inp, "id", "") or "")
                if iid:
                    label = _short_meaning(str(getattr(inp, "description", "") or ""), iid)
                    tokens.setdefault(iid, f"「{label}」")

        root = getattr(skeleton, "root", None)
        root_dump: Dict[str, Any] = {}
        if root is not None and hasattr(root, "model_dump"):
            try:
                root_dump = root.model_dump(mode="json")
            except Exception:
                root_dump = {}
        for key in root_dump:
            zh = FIELD_TERMS.get(str(key))
            if zh:
                tokens.setdefault(f"root.{key}", zh)
                targets.setdefault(f"root.{key}", {"kind": "整体设定", "name": zh})
        for group_key in (
            "system_global_constraints",
            "narrative_global_constraints",
            "art_global_constraints",
            "audio_global_constraints",
        ):
            group = root_dump.get(group_key)
            if not isinstance(group, dict):
                continue
            group_zh = FIELD_TERMS.get(group_key, group_key)
            for key in group:
                zh = FIELD_TERMS.get(str(key))
                if zh:
                    tokens.setdefault(f"root.{group_key}.{key}", zh)
                    tokens.setdefault(f"{group_key}.{key}", zh)
                    targets.setdefault(f"root.{group_key}.{key}", {"kind": "整体设定", "name": zh})
                else:
                    tokens.setdefault(f"root.{group_key}.{key}", f"{group_zh}里的设定")
                    tokens.setdefault(f"{group_key}.{key}", f"{group_zh}里的设定")

    # 角色代号在聊天气泡/旧文本里可能出现
    for code, zh in ROLE_ZH.items():
        tokens.setdefault(f"[{code}]", zh)
        tokens.setdefault(code, BARE_WORD_ZH.get(code, zh))
    for word, zh in BARE_WORD_ZH.items():
        tokens.setdefault(word, zh)

    return {
        "schema_version": "reader/v1",
        "tokens": tokens,
        "targets": targets,
        "roles": dict(ROLE_ZH),
    }


@lru_cache(maxsize=64)
def _token_pattern(items: Tuple[Tuple[str, str], ...]) -> Any:
    keys = [k for k, _ in items if k]
    if not keys:
        return None
    body = "|".join(re.escape(k) for k in keys)
    return re.compile(r"(?<![A-Za-z0-9_])(?:" + body + r")(?![A-Za-z0-9_])")


def _compiled_tokens(tokens: Dict[str, str]) -> Any:
    ordered = tuple(sorted(tokens.items(), key=lambda kv: len(kv[0]), reverse=True))
    return _token_pattern(ordered)


def humanize_text(text: Any, tokens: Optional[Dict[str, str]] = None, *, reader: Optional[Dict[str, Any]] = None) -> str:
    """把一段含内部编号/字段名/代码符号的文本，替换成策划能看懂的直白说法。"""
    raw = str(text or "")
    if not raw:
        return ""
    tok_map = tokens if tokens is not None else (reader or {}).get("tokens", {}) or {}
    out = _PAREN_IDS_RE.sub("", raw)
    if tok_map:
        pattern = _compiled_tokens(tok_map)
        if pattern is not None:
            out = pattern.sub(lambda m: tok_map.get(m.group(0), m.group(0)), out)

    # 常见枚举取值
    for code, zh in sorted(ENUM_TERMS.items(), key=lambda kv: len(kv[0]), reverse=True):
        out = re.sub(rf"(?<![A-Za-z0-9_]){re.escape(code)}(?![A-Za-z0-9_])", zh, out)

    # 旧文本里 Python 列表 repr（如 ['程序评估', '美术评估']）→ 中文顿号
    def _clean_list_repr(match: Any) -> str:
        inner = match.group(0)[1:-1]
        parts = [p.strip().strip("'\"") for p in inner.split(",")]
        return "、".join(p for p in parts if p)

    out = re.sub(r"\[[^\]]*['\"][^\]]*\]", _clean_list_repr, out)

    # 清掉残留的工程标识符
    out = _PAREN_IDS_RE.sub("", out)
    out = re.sub(r"(SCN-\d{2}-\d{2})(?:/\d{2})+", r"\1", out)
    out = _DOTTED_TOKEN_RE.sub(lambda m: FIELD_TERMS.get(m.group(0).split(".")[-1], ""), out)
    out = _SNAKE_TOKEN_RE.sub(lambda m: FIELD_TERMS.get(m.group(0), ""), out)

    def _symbol_fallback(match: Any) -> str:
        prefix = match.group(1)
        rest = match.group(0)[len(prefix) + 1 :]
        words = [w for w in rest.split("_") if w]
        if words and all(w in SYMBOL_WORD_ZH for w in words):
            phrase = "".join(SYMBOL_WORD_ZH[w] for w in words)
            suffix = "状态" if prefix == "ST" else ("事件" if prefix == "EVT" else "输入")
            return f"「{phrase}{suffix}」"
        return "某个状态" if prefix == "ST" else ("某个事件" if prefix == "EVT" else "某个输入")

    out = _LEFTOVER_SYMBOL_RE.sub(_symbol_fallback, out)
    out = _IDS_NOISE_RE.sub("", out)

    # 空白与标点收尾
    out = re.sub(r"[ \t]+", " ", out)
    out = re.sub(r" +([，。；：！？、）」』】])", r"\1", out)
    out = re.sub(r"([（「『【]) +", r"\1", out)
    out = re.sub(r"(?<=[\u4e00-\u9fff「」『』（）【】，。；：])\s+(?=[\u4e00-\u9fff「」『』（）【】])", "", out)
    out = re.sub(r"，\s*，+", "，", out)
    out = re.sub(r"。\s*。+", "。", out)
    out = re.sub(r"（\s*）|\(\s*\)", "", out)
    return out.strip()


def short_text(text: Any, limit: int = 90) -> str:
    """在不截断语义的前提下取最精简的一段：优先整句，其次到逗号，最后硬截断。"""
    s = re.sub(r"\s+", " ", str(text or "").strip())
    if len(s) <= limit:
        return s
    best = -1
    for idx, ch in enumerate(s[: limit + 1]):
        if ch in "。！？；!?;":
            if idx + 1 >= min(18, max(8, limit // 3)):
                best = idx + 1
    if best > 0:
        head = s[:best].rstrip("。！？；!?;")
        return head + "…"
    floor = min(limit, len(s))
    for idx in range(floor - 1, 0, -1):
        if s[idx] in "，、：,: ":
            return s[:idx].rstrip("，、：,: ") + "…"
    return s[: max(1, limit - 1)].rstrip() + "…"


def strip_legacy_merge_note(text: Any) -> str:
    """旧版合稿会把采纳日志追加进核心循环总览，展示时剔除这段工程日志。"""
    return _LEGACY_MERGE_NOTE_RE.sub("", str(text or "")).strip()


def plain_excerpt(text: Any, limit: int = 90, *, tokens: Optional[Dict[str, str]] = None, reader: Optional[Dict[str, Any]] = None) -> str:
    return short_text(humanize_text(text, tokens, reader=reader), limit)
