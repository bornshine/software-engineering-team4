from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional, Set, Tuple

from .adapters.base import AdapterRegistry, AdapterResponse
from .live_chat import LiveEmitter, safe_emit
from .plain_language import (
    EXIT_TYPE_ZH,
    HUMAN_DIRECTIVES_PROMPT_RULE,
    MICRO_2D_SKELETON_RULE,
    PITCH_WRITING_RULES,
    PLAIN_WRITING_RULES,
    REVIEWER_ROLE_ZH,
    ROLE_ZH,
    UI_SIMPLICITY_HARD_RULE,
    ZERO_PLAYER_TEXT_RULE,
    micro_2d_rule,
    role_zh,
    short_text,
    strip_legacy_merge_note,
)
from .schemas import (
    AdrEntry,
    BacklogIdea,
    ChangeProposalItem,
    ConflictItem,
    DeliberationError,
    DiffChangeRecord,
    GameTreeSkeleton,
    HumanABOption,
    PileADecision,
    PillarBrief,
    PillarIdeationState,
    ReviewerRole,
    ReviewerSubmission,
    SkeletonDiffReview,
    Step0Boundary,
    Step2State,
)
from .state_store import utc_now_iso

REVIEWER_ROLES: List[ReviewerRole] = ["commercial_player", "narrative", "tech", "art"]
# 大载荷评审调用：最长单次 180s，只尝试 1 次（失败即记录并可单独重试，避免 4~5 次重试把整轮圆桌拖成十几分钟无响应）
REVIEWER_TIMEOUT_SEC = 180
REVIEWER_MAX_ATTEMPTS = 1
TRIAGE_TIMEOUT_SEC = 60


def _pick_keys(obj: Dict[str, Any], allowed: Set[str]) -> Dict[str, Any]:
    return {k: v for k, v in obj.items() if k in allowed}


def _unwrap_skeleton_payload(raw: Any) -> Dict[str, Any]:
    """兼容真实 LLM 常见的多层包装（skeleton / game_tree_skeleton / draft / plan / data / result）。"""
    src: Any = raw
    if not isinstance(src, dict):
        return {}
    for _ in range(4):
        if any(k in src for k in ("root", "systems", "world_regions", "trunks")):
            break
        nested = None
        for key in ("skeleton", "game_tree_skeleton", "draft", "plan", "data", "result", "payload", "output"):
            val = src.get(key)
            if isinstance(val, dict) and val:
                nested = val
                break
        if nested is None:
            break
        src = nested
    return dict(src) if isinstance(src, dict) else {}


def _as_list(value: Any) -> List[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        # 某些模型会返回 {"SYS-001": {...}} 形态，按值转回列表
        return [v for v in value.values() if isinstance(v, dict)]
    return []


def _alias_pick(obj: Dict[str, Any], aliases: Tuple[str, ...]) -> Any:
    for key in aliases:
        if key in obj and obj[key] not in (None, ""):
            return obj[key]
    return None


def _summarize_validation_error(exc: Exception) -> str:
    """把 Pydantic / 结构校验异常压成可读短句，供自动修复重试提示与折叠技术详情使用。"""
    try:
        from pydantic import ValidationError

        if isinstance(exc, ValidationError):
            parts: List[str] = []
            for err in exc.errors()[:8]:
                loc = ".".join(str(x) for x in err.get("loc", ()))
                msg = str(err.get("msg", ""))
                parts.append(f"{loc}: {msg}" if loc else msg)
            return "字段校验失败 -> " + "；".join(parts)
    except Exception:
        pass
    text = str(exc).strip()
    return text[:800] if text else exc.__class__.__name__


def _skeleton_content_issues(skeleton: GameTreeSkeleton) -> List[str]:
    """检查骨架是否具备可继续展开的最小内容；空骨架不允许进入评审或冻结。"""
    issues: List[str] = []
    if not skeleton.systems:
        issues.append("systems 为空，至少需要 1 个核心系统")
    elif any(not str(s.title or "").strip() for s in skeleton.systems):
        issues.append("存在没有标题的核心系统")
    if not skeleton.world_regions:
        issues.append("world_regions 为空，至少需要 1 个关键场景区域")
    elif not any(region.leaves for region in skeleton.world_regions):
        issues.append("world_regions 里没有任何场景节点 leaves，至少需要 1 个场景")
    else:
        if any(not str(region.title or "").strip() for region in skeleton.world_regions):
            issues.append("存在没有标题的场景区域")
        if any(not str(leaf.title or "").strip() for region in skeleton.world_regions for leaf in region.leaves):
            issues.append("存在没有标题的场景节点")
    if not str(skeleton.core_loop_overview or "").strip():
        issues.append("core_loop_overview 为空，需要写清一局核心循环")
    sym = skeleton.symbol_registry
    if not sym.states:
        issues.append("symbol_registry.states 为空，至少需要 1 个 ST_* 状态")
    if not sym.events:
        issues.append("symbol_registry.events 为空，至少需要 1 个 EVT_* 事件")
    if not sym.inputs:
        issues.append("symbol_registry.inputs 为空，至少需要 1 个 IN_* 输入")
    return issues


def clamp_pacing_budget(
    skeleton: GameTreeSkeleton,
    *,
    max_first_5min_concepts: int = 3,
    max_anchor_systems: int = 2,
) -> None:
    """§2.2 前置节奏预算裁剪：确保 ANCHOR 系统数 <= max_anchor_systems，首 5 分钟新概念总和 <= max_first_5min_concepts。"""
    anchors_kept = 0
    for s in skeleton.systems:
        if s.focus_tier == "ANCHOR":
            anchors_kept += 1
            if anchors_kept > max_anchor_systems:
                s.focus_tier = "FLOW"

    used_concepts = 0
    for s in skeleton.systems:
        if s.onboarding_phase != "first_5min":
            continue
        c = max(1, int(s.concept_count or 1))
        if used_concepts == 0 and c > max_first_5min_concepts:
            s.concept_count = max_first_5min_concepts
            used_concepts = max_first_5min_concepts
        elif used_concepts + c <= max_first_5min_concepts:
            s.concept_count = c
            used_concepts += c
        else:
            s.onboarding_phase = "early"


def _sanitize_skeleton_dict(raw: Dict[str, Any], boundary: Optional[Step0Boundary] = None) -> Dict[str, Any]:
    """清理真实 LLM 返回骨架中的多余字段与轻微结构差异，保证匹配 GameTreeSkeleton(extra='forbid')。"""
    src = _unwrap_skeleton_payload(raw)
    # 兼容别名：trunks / core_systems / regions / symbol_table
    trunks = src.get("trunks")
    if isinstance(trunks, dict):
        if not src.get("systems") and isinstance(trunks.get("systems"), (list, dict)):
            src["systems"] = trunks["systems"]
        if not src.get("world_regions") and isinstance(trunks.get("world_regions"), (list, dict)):
            src["world_regions"] = trunks["world_regions"]
    if not src.get("systems"):
        for alias in ("core_systems", "modules", "game_systems"):
            if src.get(alias):
                src["systems"] = src[alias]
                break
    if not src.get("world_regions"):
        for alias in ("regions", "world", "scenes"):
            if src.get(alias):
                src["world_regions"] = src[alias]
                break
    if "symbol_registry" not in src:
        for alias in ("symbol_table", "symbols", "symbols_registry"):
            if isinstance(src.get(alias), dict):
                src["symbol_registry"] = src[alias]
                break
    out = _pick_keys(
        src,
        {
            "schema_version",
            "version",
            "milestone_scope",
            "pillar_brief",
            "root",
            "core_loop_overview",
            "symbol_registry",
            "systems",
            "world_regions",
        },
    )
    root_raw = out.get("root") if isinstance(out.get("root"), dict) else {}
    root_alias = {
        "commercial_positioning": ("commercial_positioning", "positioning", "commercial"),
        "ten_sec_store_pitch": ("ten_sec_store_pitch", "pitch", "ten_second_pitch", "store_pitch", "hook"),
        "core_experience_promise": ("core_experience_promise", "core_experience", "experience_promise", "promise"),
        "shared_entities": ("shared_entities", "entities", "shared_entity"),
        "system_global_constraints": ("system_global_constraints", "system_constraints"),
        "narrative_global_constraints": ("narrative_global_constraints", "narrative_constraints"),
        "art_global_constraints": ("art_global_constraints", "art_constraints"),
        "audio_global_constraints": ("audio_global_constraints", "audio_constraints"),
    }
    for target, aliases in root_alias.items():
        if target not in root_raw or root_raw.get(target) in (None, ""):
            val = _alias_pick(root_raw, aliases)
            if val is not None:
                root_raw[target] = val
    root = _pick_keys(
        root_raw,
        {
            "commercial_positioning",
            "ten_sec_store_pitch",
            "core_experience_promise",
            "shared_entities",
            "system_global_constraints",
            "narrative_global_constraints",
            "art_global_constraints",
            "audio_global_constraints",
        },
    )
    is_micro = boundary is not None and str(getattr(boundary, "scope_tier", "") or "").strip() == "micro_2d"
    if boundary is not None:
        root.setdefault(
            "commercial_positioning",
            (
                f"极简 2D 最小可玩原型（{boundary.project_name or boundary.project_id}）"
                if is_micro
                else f"2D 风格化独立切片（{boundary.project_name or boundary.project_id}）"
            ),
        )
        root.setdefault("ten_sec_store_pitch", boundary.seed_idea[:80])
        root.setdefault("core_experience_promise", boundary.seed_idea[:80])
    else:
        root.setdefault("commercial_positioning", "")
        root.setdefault("ten_sec_store_pitch", "")
        root.setdefault("core_experience_promise", "")
    for key in ("commercial_positioning", "ten_sec_store_pitch", "core_experience_promise"):
        if not isinstance(root.get(key), str):
            root[key] = str(root.get(key) or "")
    for key in (
        "system_global_constraints",
        "narrative_global_constraints",
        "art_global_constraints",
        "audio_global_constraints",
    ):
        if not isinstance(root.get(key), dict):
            root[key] = {}
    is_zero_text = bool(
        (boundary is not None and getattr(boundary, "zero_player_text", False))
        or root["narrative_global_constraints"].get("zero_player_text") is True
    )
    if is_zero_text:
        root["narrative_global_constraints"]["zero_player_text"] = True
    if boundary is not None and getattr(boundary, "sandbox_no_win_loss", False):
        root["system_global_constraints"]["sandbox_no_win_loss"] = True
    clean_entities: List[Dict[str, Any]] = []
    for idx, e in enumerate(_as_list(root.get("shared_entities")), start=1):
        if isinstance(e, str):
            e = {"name": e}
        if not isinstance(e, dict):
            continue
        eid = str(_alias_pick(e, ("entity_id", "id", "entityId", "key")) or "").strip()
        name = str(_alias_pick(e, ("name", "title", "label")) or "").strip()
        role = str(_alias_pick(e, ("role_summary", "description", "summary", "role")) or "").strip()
        if not eid and not name:
            continue
        if not eid:
            eid = f"ENT_{idx:02d}"
        if not name:
            name = eid
        clean_entities.append({"entity_id": eid, "name": name, "role_summary": role})
    root["shared_entities"] = clean_entities
    out["root"] = root

    default_pillar = boundary.lead_pillars[0] if boundary is not None and boundary.lead_pillars else "gameplay"
    pb_raw = out.get("pillar_brief")
    if isinstance(pb_raw, dict):
        stmts = pb_raw.get("statements")
        if not isinstance(stmts, list):
            stmts = pb_raw.get("design_pillars")
        has_stmt_list = isinstance(stmts, list)
        pillar_val = pb_raw.get("pillar")
        if pillar_val not in ("narrative", "gameplay", "art", "audio") and has_stmt_list:
            pillar_val = default_pillar
        if pillar_val not in ("narrative", "gameplay", "art", "audio"):
            out["pillar_brief"] = None
        else:
            out["pillar_brief"] = {
                "pillar": pillar_val,
                "author_role": str(
                    _alias_pick(pb_raw, ("author_role", "role", "author")) or f"specialist:{pillar_val}"
                ),
                "statements": [str(x) for x in stmts[:5]] if has_stmt_list else [],
            }
    elif pb_raw is not None:
        out["pillar_brief"] = None

    clean_systems: List[Dict[str, Any]] = []
    seen_sys_ids: set[str] = set()
    seen_gdd_ids: set[str] = set()
    for idx, s in enumerate(_as_list(out.get("systems")), start=1):
        if isinstance(s, str):
            s = {"title": s}
        if not isinstance(s, dict):
            continue
        s = dict(s)
        alias_map = {
            "sys_id": ("sys_id", "id", "system_id", "key"),
            "title": ("title", "name", "label"),
            "brief_goal": ("brief_goal", "goal", "description", "summary", "brief"),
            "pillar_origin": ("pillar_origin", "pillar", "origin"),
            "gdd_id": ("gdd_id", "gdd_ref", "gdd", "module_id"),
            "tree_path": ("tree_path", "path"),
        }
        for target, aliases in alias_map.items():
            if s.get(target) in (None, ""):
                val = _alias_pick(s, aliases)
                if val is not None:
                    s[target] = val
        item = _pick_keys(
            s,
            {
                "sys_id",
                "tree_path",
                "gdd_id",
                "title",
                "pillar_origin",
                "priority",
                "focus_tier",
                "onboarding_phase",
                "concept_count",
                "brief_goal",
                "needs_common_ui_art",
                "needs_common_sfx",
            },
        )
        sid = str(item.get("sys_id") or f"SYS-{idx:03d}").strip()
        if not sid or sid in seen_sys_ids:
            n = idx
            while f"SYS-{n:03d}" in seen_sys_ids:
                n += 1
            sid = f"SYS-{n:03d}"
        seen_sys_ids.add(sid)
        item["sys_id"] = sid
        item["tree_path"] = str(item.get("tree_path") or f"SYSTEMS/{sid}").strip() or f"SYSTEMS/{sid}"
        gid = str(item.get("gdd_id") or f"GDD-M{idx:02d}").strip()
        # 严格保证每个系统节点对应唯一的 GDD-Mxx 模块编号，避免两个系统共占 GDD-M01
        # 导致下游 gdd_index 出现重复模块、L2 建图产生重复 INTEG-GDD-M01 并误报 ERR_DAG_CYCLE。
        if not gid or gid in seen_gdd_ids:
            n = idx
            while f"GDD-M{n:02d}" in seen_gdd_ids:
                n += 1
            gid = f"GDD-M{n:02d}"
        seen_gdd_ids.add(gid)
        item["gdd_id"] = gid
        item["title"] = str(item.get("title") or "").strip()
        if item.get("pillar_origin") not in ("narrative", "gameplay", "art", "audio"):
            item["pillar_origin"] = default_pillar
        if item.get("priority") not in ("P0", "P1", "P2"):
            item["priority"] = "P0"
        if item.get("focus_tier") not in ("ANCHOR", "FLOW", "UTILITY"):
            item["focus_tier"] = "FLOW"
        if item.get("onboarding_phase") not in ("first_5min", "early", "mid", "climax"):
            item["onboarding_phase"] = "first_5min"
        try:
            item["concept_count"] = max(1, int(item.get("concept_count") or 1))
        except (TypeError, ValueError):
            item["concept_count"] = 1
        item["needs_common_ui_art"] = bool(item.get("needs_common_ui_art", not is_micro))
        item["needs_common_sfx"] = bool(item.get("needs_common_sfx", not is_micro))
        item["brief_goal"] = str(item.get("brief_goal") or "").strip()
        clean_systems.append(item)
    out["systems"] = clean_systems
    default_sys_id = str(clean_systems[0]["sys_id"]).strip() if clean_systems else ""

    sym_raw = out.get("symbol_registry") if isinstance(out.get("symbol_registry"), dict) else {}
    clean_states: List[Dict[str, Any]] = []
    for s in _as_list(_alias_pick(sym_raw, ("states", "state_list", "state_registry"))):
        if isinstance(s, str):
            s = {"id": s}
        if not isinstance(s, dict):
            continue
        sid = str(_alias_pick(s, ("id", "state_id", "key", "name")) or "").strip()
        if sid:
            clean_states.append({
                "id": sid,
                "value_type": str(_alias_pick(s, ("value_type", "type")) or "number"),
                "owner_sys": str(_alias_pick(s, ("owner_sys", "owner", "system", "sys_id")) or default_sys_id),
                "meaning": str(_alias_pick(s, ("meaning", "description", "title", "name")) or sid),
            })
    clean_events: List[Dict[str, Any]] = []
    for e in _as_list(_alias_pick(sym_raw, ("events", "event_list", "event_registry"))):
        if isinstance(e, str):
            e = {"id": e}
        if not isinstance(e, dict):
            continue
        eid = str(_alias_pick(e, ("id", "event_id", "key", "name")) or "").strip()
        if eid:
            clean_events.append({
                "id": eid,
                "owner_sys": str(_alias_pick(e, ("owner_sys", "owner", "system", "sys_id")) or default_sys_id),
                "meaning": str(_alias_pick(e, ("meaning", "description", "title", "name")) or eid),
            })
    clean_inputs: List[Dict[str, Any]] = []
    for i in _as_list(_alias_pick(sym_raw, ("inputs", "input_list", "input_registry"))):
        if isinstance(i, str):
            i = {"id": i}
        if not isinstance(i, dict):
            continue
        iid = str(_alias_pick(i, ("id", "input_id", "key", "name")) or "").strip()
        if iid:
            clean_inputs.append({
                "id": iid,
                "owner_sys": str(_alias_pick(i, ("owner_sys", "owner", "system", "sys_id")) or default_sys_id),
                "description": str(_alias_pick(i, ("description", "meaning", "title", "label", "name")) or iid),
            })
    out["symbol_registry"] = {
        "states": clean_states,
        "events": clean_events,
        "inputs": clean_inputs,
    }

    clean_regions: List[Dict[str, Any]] = []
    for r_idx, reg in enumerate(_as_list(out.get("world_regions")), start=1):
        if isinstance(reg, str):
            reg = {"title": reg}
        if not isinstance(reg, dict):
            continue
        reg = dict(reg)
        region_aliases = {
            "region_id": ("region_id", "id", "key"),
            "title": ("title", "name", "label"),
            "shared_kit_summary": ("shared_kit_summary", "description", "summary", "kit_summary"),
            "shared_npc_pool": ("shared_npc_pool", "npc_pool", "npcs"),
            "region_bgm_summary": ("region_bgm_summary", "bgm_summary", "bgm", "music"),
            "leaves": ("leaves", "scenes", "nodes", "scene_list"),
            "tree_path": ("tree_path", "path"),
        }
        for target, aliases in region_aliases.items():
            if reg.get(target) in (None, "", []):
                val = _alias_pick(reg, aliases)
                if val is not None:
                    reg[target] = val
        r_item = _pick_keys(
            reg,
            {"region_id", "tree_path", "title", "shared_kit_summary", "shared_npc_pool", "region_bgm_summary", "leaves"},
        )
        rid = str(r_item.get("region_id") or f"R{r_idx}")
        r_item["region_id"] = rid
        r_item.setdefault("tree_path", f"WORLD/{rid}")
        r_item["title"] = str(r_item.get("title") or "").strip()
        r_item["shared_kit_summary"] = str(r_item.get("shared_kit_summary") or "")
        r_item["shared_npc_pool"] = [str(x) for x in _as_list(r_item.get("shared_npc_pool"))]
        r_item["region_bgm_summary"] = str(r_item.get("region_bgm_summary") or "")
        clean_leaves: List[Dict[str, Any]] = []
        for l_idx, lf in enumerate(_as_list(r_item.get("leaves")), start=1):
            if isinstance(lf, str):
                lf = {"title": lf}
            if not isinstance(lf, dict):
                continue
            lf = dict(lf)
            leaf_aliases = {
                "scene_id": ("scene_id", "id", "key"),
                "title": ("title", "name", "label"),
                "linked_gdd_refs": ("linked_gdd_refs", "gdd_refs", "linked_gdd_ref", "gdd_id"),
                "lead_discipline": ("lead_discipline", "discipline", "lead"),
                "delta_brief": ("delta_brief", "description", "summary", "brief"),
                "tree_path": ("tree_path", "path"),
            }
            for target, aliases in leaf_aliases.items():
                if lf.get(target) in (None, "", []):
                    val = _alias_pick(lf, aliases)
                    if val is not None:
                        lf[target] = val
            l_item = _pick_keys(
                lf,
                {
                    "scene_id",
                    "tree_path",
                    "title",
                    "linked_gdd_refs",
                    "lead_discipline",
                    "onboarding_phase",
                    "needs",
                    "delta_brief",
                },
            )
            scid = str(l_item.get("scene_id") or f"{rid}_{l_idx}")
            l_item["scene_id"] = scid
            l_item.setdefault("tree_path", f"{r_item['tree_path']}/{scid}")
            l_item["title"] = str(l_item.get("title") or "").strip()
            if l_item.get("lead_discipline") not in ("narrative", "art"):
                l_item["lead_discipline"] = "narrative"
            if l_item.get("onboarding_phase") not in ("first_5min", "early", "mid", "climax"):
                l_item["onboarding_phase"] = "first_5min"
            l_item["linked_gdd_refs"] = [str(x) for x in _as_list(l_item.get("linked_gdd_refs"))]
            needs_raw = l_item.get("needs") if isinstance(l_item.get("needs"), dict) else {}
            if is_micro:
                # 极简模式默认关闭叙事/音频场景交付，允许零对白、零音效；显式 true 时仍尊重。
                micro_needs_default = {"system": True, "narrative": False, "art": True, "audio": False}
                l_item["needs"] = {
                    d: bool(needs_raw.get(d, micro_needs_default[d]))
                    for d in ("system", "narrative", "art", "audio")
                }
            else:
                l_item["needs"] = {
                    d: bool(needs_raw.get(d, True))
                    for d in ("system", "narrative", "art", "audio")
                }
            if is_zero_text:
                l_item["needs"]["narrative"] = False
            l_item["delta_brief"] = str(l_item.get("delta_brief") or "")
            clean_leaves.append(l_item)
        r_item["leaves"] = clean_leaves
        clean_regions.append(r_item)
    out["world_regions"] = clean_regions
    return out


def _sanitize_proposal_dict(raw: Dict[str, Any], expected_role: ReviewerRole) -> Dict[str, Any]:
    item = _pick_keys(
        raw,
        {"proposal_id", "reviewer_role", "severity", "target_tree_paths", "failure_reason", "proposed_alternative"},
    )
    item["reviewer_role"] = expected_role
    if item.get("severity") not in ("HARD_CONSTRAINT", "DESIGN_SUGGESTION"):
        item["severity"] = "DESIGN_SUGGESTION"
    item.setdefault("proposal_id", f"CP-{expected_role[:3].upper()}-01")
    item.setdefault("target_tree_paths", ["Root"])
    item.setdefault("failure_reason", "")
    item.setdefault("proposed_alternative", "")
    return item


def _paths_collide(paths_a: List[str], paths_b: List[str]) -> bool:
    """$0 路径与父子血缘碰撞检测（不把 Root 盲目和所有节点硬撞，Root 交由显式同域或语义归类判断）。"""
    for pa in paths_a:
        for pb in paths_b:
            if pa == pb and pa != "Root":
                return True
            if pa != "Root" and pb != "Root":
                if pa.startswith(pb + "/") or pb.startswith(pa + "/"):
                    return True
    return False


def compute_blast_radius(skeleton: GameTreeSkeleton, changed_paths: List[str]) -> List[str]:
    """$0 脚本：若改动触及 Root 或某父节点，自动提取受影响子节点精简摘要供 Diff 验收防连坐漏查。"""
    affected: List[str] = []
    touches_root = any(p == "Root" for p in changed_paths)
    if touches_root:
        for sys_n in skeleton.systems:
            affected.append(f"[Root 连坐核查] {sys_n.tree_path} ({sys_n.gdd_id} · {sys_n.focus_tier}): {sys_n.title}")
        for reg in skeleton.world_regions:
            for leaf in reg.leaves:
                affected.append(f"[Root 连坐核查] {leaf.tree_path}: {leaf.title}")
        return affected

    for cp in changed_paths:
        for reg in skeleton.world_regions:
            if reg.tree_path == cp:
                for leaf in reg.leaves:
                    affected.append(f"[父节点变更影响] {leaf.tree_path}: {leaf.title}")
    return affected


def _review_instruction(role: ReviewerRole, boundary: Step0Boundary, skeleton_version: str = "v0") -> str:
    extra_rule = ""
    if role == "narrative":
        extra_rule = (
            "（当前 narrative_weight_tier=NARRATIVE_HEAVY，深审核心冲突、人物立场与机制隐喻）"
            if boundary.narrative_weight_tier == "NARRATIVE_HEAVY"
            else "（当前 narrative_weight_tier=LORE_LIGHT_ATMOSPHERE，严禁硬塞长过场和复杂对话树！）"
        )
    micro_rule = micro_2d_rule(boundary.scope_tier, MICRO_2D_SKELETON_RULE)
    zero_text_rule = ZERO_PLAYER_TEXT_RULE if getattr(boundary, "zero_player_text", False) else ""
    return (
        f"你是常驻圆桌评委（{role_zh(role)}）{extra_rule}。独立盲审骨架 {skeleton_version}，无真问题直接签 PASS；"
        "有意见必须交带级别和替代方案的结构化修改单。"
        f"{PLAIN_WRITING_RULES}"
        f"{UI_SIMPLICITY_HARD_RULE}"
        f"{micro_rule}"
        f"{zero_text_rule}"
        "failure_reason 用 1~2 句直白中文（建议 25~70 字）讲清问题与坏结果；"
        "proposed_alternative 用 1~2 句直白中文（建议 25~90 字）讲清改成什么、改完和现在有什么区别；"
        "要改哪个节点只填在 target_tree_paths 里，不要把路径或编号写进正文。"
        '严格只输出一个合法 JSON 对象：{"verdict": "PASS"|"PROPOSE_CHANGES", '
        '"proposals": [{"proposal_id": str, "reviewer_role": "' + role + '", '
        '"severity": "HARD_CONSTRAINT"|"DESIGN_SUGGESTION", "target_tree_paths": [str], '
        '"failure_reason": str, "proposed_alternative": str}]}。无问题时 proposals 为 []。'
    )


def _compact_skeleton_payload(skeleton: GameTreeSkeleton) -> Dict[str, Any]:
    """评审用骨架载荷：剔除 null 并交由 HTTP 层紧凑序列化，避免整份骨架大 prompt 无谓膨胀。"""
    return skeleton.model_dump(mode="json", exclude_none=True)


def _parse_review_submission(
    role: ReviewerRole,
    resp: Any,
    skeleton: GameTreeSkeleton,
) -> Tuple[Optional[ReviewerSubmission], str]:
    try:
        raw_props = resp.payload.get("proposals", []) if isinstance(resp.payload, dict) else []
        props = [
            ChangeProposalItem.model_validate(_sanitize_proposal_dict(p, role))
            for p in raw_props
            if isinstance(p, dict)
        ]
        verdict = "PROPOSE_CHANGES" if props else "PASS"
        return (
            ReviewerSubmission(
                skeleton_version=skeleton.version,
                reviewer_role=role,
                verdict=verdict,  # type: ignore[arg-type]
                proposals=props,
            ),
            "",
        )
    except Exception as exc:
        return None, f"评审结果格式无法解析：{exc}"


def _invoke_reviewer(
    adapter: Any,
    role: ReviewerRole,
    boundary: Step0Boundary,
    skeleton: GameTreeSkeleton,
    user_payload: Dict[str, Any],
) -> Any:
    return adapter.invoke(
        "step2_review_v0",
        _review_instruction(role, boundary, skeleton.version),
        user_payload,
        timeout_sec=REVIEWER_TIMEOUT_SEC,
        max_attempts=REVIEWER_MAX_ATTEMPTS,
    )


def review_single_role(
    skeleton: GameTreeSkeleton,
    boundary: Step0Boundary,
    registry: AdapterRegistry,
    role: ReviewerRole,
    *,
    emit: Optional[LiveEmitter] = None,
) -> Tuple[Optional[ReviewerSubmission], str]:
    """
    单个评审员独立盲审（可被初始圆桌与单角色重试复用）：
    - 主模型调用失败时，如配置了同角色备用模型则自动降级重试一次；
    - 仍失败只返回错误，不抛异常，由调用方记录 failed_reviewers 供后续单独重试。
    """
    adp = registry.get(f"reviewer:{role}")
    user_payload = {
        "reviewer_role": role,
        "narrative_weight_tier": boundary.narrative_weight_tier,
        "skeleton": _compact_skeleton_payload(skeleton),
    }
    try:
        resp = _invoke_reviewer(adp, role, boundary, skeleton, user_payload)
    except Exception as exc:
        resp = AdapterResponse(ok=False, error_message=f"评审调用异常：{exc}", provider=adp.provider, model=adp.model)
    if resp.ok:
        sub, parse_err = _parse_review_submission(role, resp, skeleton)
        if sub is not None:
            return sub, ""
        return None, parse_err

    primary_err = str(resp.error_message or "模型调用失败")
    get_fallback = getattr(registry, "get_fallback", None)
    fb_adp = get_fallback(f"reviewer:{role}") if callable(get_fallback) else None
    if fb_adp is None:
        return None, primary_err
    safe_emit(
        emit,
        f"reviewer:{role}",
        adp,
        kind="typing",
        step="step2",
        text="主模型调用失败，正在切换同角色备用模型重试盲审…",
    )
    try:
        fb_resp = _invoke_reviewer(fb_adp, role, boundary, skeleton, user_payload)
    except Exception as exc:
        fb_resp = AdapterResponse(ok=False, error_message=f"备用模型调用异常：{exc}", provider=fb_adp.provider, model=fb_adp.model)
    if fb_resp.ok:
        sub, parse_err = _parse_review_submission(role, fb_resp, skeleton)
        if sub is not None:
            safe_emit(
                emit,
                f"reviewer:{role}",
                fb_adp,
                kind="message",
                step="step2",
                text=f"主模型调用未成功，已自动降级到同角色备用模型 {fb_adp.model} 完成本次盲审。",
                tag="切换备用模型",
            )
            return sub, ""
        return None, f"主模型失败（{primary_err}）；备用模型返回无法解析：{parse_err}"
    fb_err = str(fb_resp.error_message or "调用失败")
    return None, f"{primary_err}；备用模型（{fb_adp.model}）也失败：{fb_err}"


def emit_reviewer_submission(
    emit: Optional[LiveEmitter],
    role: str,
    adapter_or_model: Any,
    sub: ReviewerSubmission,
) -> None:
    if sub.verdict == "PASS" or not sub.proposals:
        safe_emit(
            emit,
            f"reviewer:{role}",
            adapter_or_model,
            kind="message",
            step="step2",
            text="我看过整份草案了，我负责的部分边界清晰、体验成立，同意通过 PASS！",
            tag="PASS",
        )
    else:
        p0 = sub.proposals[0]
        safe_emit(
            emit,
            f"reviewer:{role}",
            adapter_or_model,
            kind="message",
            step="step2",
            text=(
                f"我提 {len(sub.proposals)} 条意见。第一条：{short_text(p0.failure_reason, 60)} "
                f"建议改成：{short_text(p0.proposed_alternative, 80)}"
            ),
            tag="必须解决" if p0.severity == "HARD_CONSTRAINT" else "优化建议",
        )


def emit_reviewer_failure(
    emit: Optional[LiveEmitter],
    role: str,
    adapter_or_model: Any,
    error_message: str,
) -> None:
    brief = (error_message or "模型调用失败").strip()
    if len(brief) > 200:
        brief = brief[:200] + "…"
    safe_emit(
        emit,
        f"reviewer:{role}",
        adapter_or_model,
        kind="message",
        step="step2",
        text=f"我这边本轮评审没有完成：{brief}。骨架草案与其他评审意见已保留，请稍后单独重试我。",
        tag="评审未完成",
    )


def run_roundtable_triage(
    step2: Step2State,
    registry: AdapterRegistry,
    *,
    emit: Optional[LiveEmitter] = None,
) -> None:
    """四方评审全部到齐后，执行 Step 2C 两级冲突分拣并写入堆 A / 堆 B。"""
    all_proposals = [p for sub in step2.submissions for p in sub.proposals]
    if len(all_proposals) > 1:
        safe_emit(
            emit,
            "conflict_triage",
            registry.get("conflict_triage"),
            kind="typing",
            step="step2",
            text="正在梳理大家意见之间有没有相互冲突…",
        )
    pile_a, pile_b = triage_proposals(all_proposals, registry)
    step2.pile_a_proposals = pile_a
    step2.pile_b_conflicts = pile_b
    safe_emit(
        emit,
        "conflict_triage",
        registry.get("conflict_triage"),
        kind="message",
        step="step2",
        text=f"评审意见整理完毕：共 {len(pile_a)} 条单步建议，{len(pile_b)} 处观点分歧，请导演在桌面上拍板。",
        tag="归类完成",
    )


def retry_reviewer_review(
    step2: Step2State,
    boundary: Step0Boundary,
    registry: AdapterRegistry,
    role: ReviewerRole,
    *,
    emit: Optional[LiveEmitter] = None,
) -> Tuple[bool, str]:
    """单独重跑某一位未完成评审员；成功后补齐四方评议并自动执行冲突分拣。"""
    if step2.current_skeleton is None:
        return False, "尚未起草骨架 v0，无法重试评审。"
    adp = registry.get(f"reviewer:{role}")
    safe_emit(
        emit,
        f"reviewer:{role}",
        adp,
        kind="typing",
        step="step2",
        text="正在重新独立盲审当前草案…",
    )
    try:
        sub, err = review_single_role(step2.current_skeleton, boundary, registry, role, emit=emit)
    except Exception as exc:
        sub, err = None, str(exc)
    if sub is None:
        err = err or "模型调用失败"
        if role not in step2.failed_reviewers:
            step2.failed_reviewers.append(role)
        step2.review_errors[role] = err
        step2.last_error = f"评审员 {role_zh(role)} 重试失败：{err}"
        emit_reviewer_failure(emit, role, adp, err)
        return False, err

    step2.submissions = [s for s in step2.submissions if s.reviewer_role != role]
    step2.submissions.append(sub)
    order = {r: idx for idx, r in enumerate(REVIEWER_ROLES)}
    step2.submissions.sort(key=lambda s: order.get(s.reviewer_role, 99))
    if role in step2.failed_reviewers:
        step2.failed_reviewers.remove(role)
    step2.review_errors.pop(role, None)
    step2.last_error = ""
    emit_reviewer_submission(emit, role, adp, sub)
    done_roles = {s.reviewer_role for s in step2.submissions}
    if all(r in done_roles for r in REVIEWER_ROLES):
        if not step2.pile_a_proposals and not step2.pile_b_conflicts and not step2.pile_a_decisions:
            run_roundtable_triage(step2, registry, emit=emit)
    return True, ""


def draft_skeleton_and_run_roundtable(
    boundary: Step0Boundary,
    pillar_states: List[PillarIdeationState],
    registry: AdapterRegistry,
    *,
    human_directives: Optional[List[str]] = None,
    emit: Optional[LiveEmitter] = None,
) -> Step2State:
    """
    Step 2A-0 → 2A → 2B → 2C：
    1. 第一主导支柱先发 3~5 句开局定调备忘（防主策锚定偏差）；
    2. 主策唯一大脑起草唯一双主干树骨架 v0（提前锁 GDD-Mxx 映射、符号签名表与 onboarding_phase）；
    3. 四方常驻圆桌并行盲审 v0 提交结构化修改单；
    4. $0 路径血缘初聚 + 1 次轻量语义冲突归类 → 精确分拣堆 A / 堆 B。
    """
    # 2A-0：主导支柱开局定调
    safe_emit(emit, "lead_designer", "", kind="phase", step="step2", text="各维度方向已锁定，全体召集策划圆桌评审！", tag="进入圆桌")
    lead_pillar = boundary.lead_pillars[0]
    pillar_brief: PillarBrief | None = None
    if lead_pillar != "gameplay":
        brief_adp = registry.get(f"specialist:{lead_pillar}")
        b_key = f"specialist:{lead_pillar}"
        safe_emit(emit, b_key, brief_adp, kind="typing", step="step2", text="正在整理优先维度的核心定调宣言…")
        b_resp = brief_adp.invoke(
            "step2_pillar_brief",
            (
                "你是第一主导支柱负责人。在主策起草骨架前输出 3~5 句不可牺牲的定调备忘，防锚定偏差。"
                '严格只输出一个合法 JSON 对象：{"pillar": str, "author_role": str, "statements": [str, ...]}。'
            ),
            {"project_id": boundary.project_id, "pillar": lead_pillar, "seed_idea": boundary.seed_idea},
            timeout_sec=120,
            max_attempts=2,
        )
        if b_resp.ok:
            try:
                raw_statements = b_resp.payload.get("statements", [])
                if not isinstance(raw_statements, list):
                    raw_statements = []
                pillar_brief = PillarBrief(
                    pillar=lead_pillar,
                    author_role=str(b_resp.payload.get("author_role", f"specialist:{lead_pillar}") or f"specialist:{lead_pillar}"),
                    statements=[str(s) for s in raw_statements[:5]],
                )
            except Exception:
                pillar_brief = None
            if pillar_brief and pillar_brief.statements:
                safe_emit(
                    emit,
                    b_key,
                    brief_adp,
                    kind="message",
                    step="step2",
                    text="先把底线声明放在前面：" + "；".join(pillar_brief.statements[:3]),
                    tag="定调备忘",
                )

    # 2A：主策唯一大脑起草唯一双主干骨架 v0
    lead = registry.get("lead_designer")
    safe_emit(emit, "lead_designer", lead, kind="typing", step="step2", text="收到大家定调，我正在起草完整方案大纲 v0…")
    locked_concepts = [
        {
            "pillar": ps.pillar,
            "summary": ps.locked_summary,
            "selected_main": ps.selected_main_id,
            "selected_subs": ps.selected_sub_ids,
            "locked_cards": [
                {
                    "card_id": c.card_id,
                    "title": c.title,
                    "dimension": c.dimension,
                    "angle_name": c.angle_name,
                    "pitch": c.pitch,
                    "core_verb": c.core_verb,
                    "tension_tradeoff": c.tension_tradeoff,
                }
                for c in ps.locked_cards
            ],
            "constraints": ps.fusion_check.confirmed_constraints if ps.fusion_check else [],
        }
        for ps in pillar_states
    ]
    directives = [str(x).strip() for x in (human_directives or []) if str(x).strip()]
    draft_base_prompt = (
        "你是游戏主策（唯一大脑）。基于 Step 1 锁定概念与第一支柱定调备忘，起草唯一双主干树骨架 v0，"
        "必须包含 Root 四锁、GDD-Mxx 映射、ST_*/EVT_*/IN_* 符号签名表与 onboarding_phase。"
        "systems 至少 1 个、world_regions 至少 1 个且至少包含 1 个 leaves 场景、core_loop_overview 必须非空。"
        f"{PITCH_WRITING_RULES}"
        f"{UI_SIMPLICITY_HARD_RULE}"
        f"{micro_2d_rule(boundary.scope_tier, MICRO_2D_SKELETON_RULE)}"
        f"{ZERO_PLAYER_TEXT_RULE if getattr(boundary, 'zero_player_text', False) else ''}"
        f"{HUMAN_DIRECTIVES_PROMPT_RULE}"
        "art_global_constraints 必须输出机器可读的 render_mode（procedural_vector/raster_sprite/hybrid）"
        "与 11 个标准 hex 键的 palette_tokens（page_bg/stage_bg/surface_card/surface_border/ink_primary/"
        "ink_muted/accent_primary/accent_secondary/accent_highlight/accent_danger/grid_line），"
        "浅底配深墨字、深底配浅字，正文前景与背景对比度至少 4.5:1、强调/危险色至少 3.0:1；"
        "并写清 visual_theme、feedback_language 与 no_obstruction_rule。"
        '严格只输出一个合法 JSON 对象（严禁额外未知字段）：'
        '{"milestone_scope": str, "core_loop_overview": str, '
        '"root": {"commercial_positioning": str, "ten_sec_store_pitch": str, "core_experience_promise": str, '
        '"shared_entities": [{"entity_id": str, "name": str, "role_summary": str}], '
        '"system_global_constraints": dict, "narrative_global_constraints": dict, '
        '"art_global_constraints": {"visual_theme": str, "render_mode": "procedural_vector"|"raster_sprite"|"hybrid", '
        '"palette_tokens": {"page_bg": "#RRGGBB", "stage_bg": "#RRGGBB", "surface_card": "#RRGGBB", '
        '"surface_border": "#RRGGBB", "ink_primary": "#RRGGBB", "ink_muted": "#RRGGBB", '
        '"accent_primary": "#RRGGBB", "accent_secondary": "#RRGGBB", "accent_highlight": "#RRGGBB", '
        '"accent_danger": "#RRGGBB", "grid_line": "#RRGGBB"}, "feedback_language": str, '
        '"no_obstruction_rule": str, ...}, "audio_global_constraints": dict}, '
        '"symbol_registry": {"states": [{"id": str, "value_type": str, "owner_sys": str, "meaning": str}], '
        '"events": [{"id": str, "owner_sys": str, "meaning": str}], '
        '"inputs": [{"id": str, "owner_sys": str, "description": str}]}, '
        '"systems": [{"sys_id": "SYS-001", "tree_path": "SYSTEMS/SYS-001", "gdd_id": "GDD-M01", "title": str, '
        '"pillar_origin": "gameplay"|"narrative"|"art"|"audio", "priority": "P0"|"P1"|"P2", '
        '"focus_tier": "ANCHOR"|"FLOW"|"UTILITY", "onboarding_phase": "first_5min"|"early"|"mid"|"climax", '
        '"concept_count": int, "brief_goal": str, "needs_common_ui_art": bool, "needs_common_sfx": bool}], '
        '"world_regions": [{"region_id": str, "tree_path": str, "title": str, "shared_kit_summary": str, '
        '"shared_npc_pool": [str], "region_bgm_summary": str, '
        '"leaves": [{"scene_id": str, "tree_path": str, "title": str, "linked_gdd_refs": ["GDD-M01"], '
        '"lead_discipline": "narrative"|"art", "onboarding_phase": "first_5min"|"early"|"mid"|"climax", '
        '"needs": {"system": bool, "narrative": bool, "art": bool, "audio": bool}, "delta_brief": str}]}]}。'
    )
    draft_payload_base = {
        "boundary": boundary.model_dump(mode="json"),
        "pillar_brief": pillar_brief.model_dump(mode="json") if pillar_brief else None,
        "locked_concepts": locked_concepts,
        "human_directives": directives,
    }
    max_draft_attempts = 3
    draft_error = ""
    skeleton: Optional[GameTreeSkeleton] = None
    for attempt in range(1, max_draft_attempts + 1):
        attempt_prompt = draft_base_prompt
        attempt_payload = dict(draft_payload_base)
        if attempt > 1:
            attempt_prompt = (
                draft_base_prompt
                + f"\n上一次大纲输出未通过系统检查，原因：{draft_error}。"
                "请严格修复该问题后重新输出完整合法的 JSON 对象（不要只输出片段，也不要解释）。"
            )
            attempt_payload["repair_feedback"] = draft_error
            safe_emit(
                emit,
                "lead_designer",
                lead,
                kind="message",
                step="step2",
                text="系统这边出了点技术问题（大纲格式/内容没通过检查），正在自动重新起草…",
                tag="自动重跑",
            )
        draft_resp = lead.invoke(
            "step2_draft_skeleton",
            attempt_prompt,
            attempt_payload,
            timeout_sec=180,
            max_attempts=2,
        )
        if not draft_resp.ok:
            draft_error = f"模型调用失败：{draft_resp.error_message or '模型未返回有效结果'}"
            continue
        try:
            raw_skel = _sanitize_skeleton_dict(dict(draft_resp.payload), boundary)
            raw_skel["version"] = "v0"
            raw_skel["pillar_brief"] = pillar_brief.model_dump(mode="json") if pillar_brief else None
            candidate = GameTreeSkeleton.model_validate(raw_skel)
            clamp_pacing_budget(candidate)
            issues = _skeleton_content_issues(candidate)
            if issues:
                raise ValueError("；".join(issues))
            skeleton = candidate
            break
        except Exception as exc:
            draft_error = _summarize_validation_error(exc)
            continue
    if skeleton is None:
        raise DeliberationError(
            "ERR_STEP2_DRAFT_FAILED",
            f"主策划起草骨架 v0 失败（已自动修复重试 {max_draft_attempts} 次）：{draft_error or '模型未返回有效结果'}",
        )

    n_scenes = sum(len(r.leaves) for r in skeleton.world_regions)
    safe_emit(
        emit,
        "lead_designer",
        lead,
        kind="message",
        step="step2",
        text=f"大纲 v0 起草好了：共规划 {len(skeleton.systems)} 个核心系统、{n_scenes} 个关键场景。{skeleton.core_loop_overview} 现在请四位评委分别独立盲审挑刺！",
        tag="方案草案 v0",
    )

    # $0 焦点配额硬校验（ANCHOR <= 2）
    anchor_cnt = sum(1 for s in skeleton.systems if s.focus_tier == "ANCHOR")
    if anchor_cnt > 2:
        raise DeliberationError("ERR_STEP2_TOO_MANY_ANCHORS", f"ANCHOR 高光系统不得超过 2 个，当前为 {anchor_cnt} 个。")

    # 2B：四方常驻圆桌并行盲审（互不可见防从众）
    for r in REVIEWER_ROLES:
        safe_emit(emit, f"reviewer:{r}", registry.get(f"reviewer:{r}"), kind="typing", step="step2", text="正在独立盲审草案 v0…")

    def _review_one(role: ReviewerRole) -> Tuple[ReviewerRole, Optional[ReviewerSubmission], str]:
        # 单个评审员失败绝不向外抛异常，避免整条 Step 1/2 事务被回滚
        try:
            sub, err = review_single_role(skeleton, boundary, registry, role, emit=emit)
            return role, sub, err
        except Exception as exc:
            return role, None, str(exc)

    submissions_map: Dict[ReviewerRole, ReviewerSubmission] = {}
    errors_map: Dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=4) as ex:
        futs = {ex.submit(_review_one, r): r for r in REVIEWER_ROLES}
        for f in as_completed(futs):
            role, sub, err = f.result()
            adp = registry.get(f"reviewer:{role}")
            if sub is None:
                errors_map[role] = err or "模型调用失败"
                emit_reviewer_failure(emit, role, adp, errors_map[role])
            else:
                submissions_map[role] = sub
                emit_reviewer_submission(emit, role, adp, sub)
    submissions = [submissions_map[r] for r in REVIEWER_ROLES if r in submissions_map]
    failed_reviewers = [r for r in REVIEWER_ROLES if r not in submissions_map]

    step2 = Step2State(
        current_skeleton=skeleton,
        revision_count=0,
        submissions=submissions,
        pile_a_proposals=[],
        pile_a_decisions=[],
        pile_b_conflicts=[],
        diff_reviews=[],
        failed_reviewers=failed_reviewers,
        review_errors={r: errors_map[r] for r in failed_reviewers},
    )
    if failed_reviewers:
        safe_emit(
            emit,
            "lead_designer",
            lead,
            kind="message",
            step="step2",
            text=(
                f"本轮有 {len(failed_reviewers)} 位评审员未完成（{'、'.join(role_zh(r) for r in failed_reviewers)}）。"
                "骨架 v0 与其余评审意见已保存，稍后可在评审页单独重试对应评审员。"
            ),
            tag="评审待补全",
        )
        return step2

    # 2C：两级冲突分拣（$0 路径血缘初聚 + 1 次轻量语义冲突归类）
    run_roundtable_triage(step2, registry, emit=emit)
    return step2


def triage_proposals(
    proposals: List[ChangeProposalItem],
    registry: AdapterRegistry,
) -> Tuple[List[ChangeProposalItem], List[ConflictItem]]:
    """
    Step 2C 两级冲突分拣：
    1. $0 路径与父子血缘聚合候选碰撞；
    2. 1 次极轻量语义冲突归类（只读修改单摘要）捕获跨节点隐性打架；
    3. 精准分离堆 A（不开会单步批复）与堆 B（涉事 2~3 方迷你专场）。
    """
    if len(proposals) <= 1:
        return list(proposals), []

    prop_map = {p.proposal_id: p for p in proposals}
    conflict_groups: List[Tuple[Set[str], str]] = []

    # 1. 轻量语义归类（能直接识别跨节点互斥）
    triage_adp = registry.get("conflict_triage")
    t_resp = triage_adp.invoke(
        "step2_semantic_triage",
        "你是轻量冲突分拣器。仅阅读各修改单摘要，识别诉求互相矛盾的修改单对（含跨节点语义冲突）。"
        f"{PLAIN_WRITING_RULES}"
        "reason 用 1 句直白中文（≤50 字）说明双方各想要什么、为什么互相打架，不要出现编号与路径。"
        '严格只输出一个合法 JSON 对象：{"semantic_conflicts": [{"proposal_ids": [str], "reason": str}]}。',
        {
            "proposals": [
                {
                    "proposal_id": p.proposal_id,
                    "reviewer_role": p.reviewer_role,
                    "severity": p.severity,
                    "target_tree_paths": p.target_tree_paths,
                    "failure_reason": p.failure_reason,
                    "proposed_alternative": p.proposed_alternative,
                }
                for p in proposals
            ]
        },
        timeout_sec=TRIAGE_TIMEOUT_SEC,
        max_attempts=3,
    )
    if t_resp.ok:
        for cl in t_resp.payload.get("semantic_conflicts", []):
            ids = {str(x) for x in cl.get("proposal_ids", []) if str(x) in prop_map}
            if len(ids) >= 2:
                conflict_groups.append((ids, str(cl.get("reason", "语义互斥冲突"))))

    # 2. $0 路径血缘补充兜底：同一非 Root 路径被多方同时打 HARD_CONSTRAINT 且尚未归入冲突组时自动合并
    already_in_b: Set[str] = {pid for grp, _ in conflict_groups for pid in grp}
    for i in range(len(proposals)):
        for j in range(i + 1, len(proposals)):
            pa, pb = proposals[i], proposals[j]
            if pa.proposal_id in already_in_b and pb.proposal_id in already_in_b:
                continue
            if pa.reviewer_role != pb.reviewer_role and _paths_collide(pa.target_tree_paths, pb.target_tree_paths):
                if pa.severity == "HARD_CONSTRAINT" and pb.severity == "HARD_CONSTRAINT":
                    conflict_groups.append(
                        (
                            {pa.proposal_id, pb.proposal_id},
                            f"{role_zh(pa.reviewer_role)}和{role_zh(pb.reviewer_role)}都盯上了同一处设计，但两边要求改法互相冲突",
                        )
                    )
                    already_in_b.update({pa.proposal_id, pb.proposal_id})

    in_pile_b_ids: Set[str] = {pid for grp, _ in conflict_groups for pid in grp}
    pile_a = [p for p in proposals if p.proposal_id not in in_pile_b_ids]
    pile_b: List[ConflictItem] = []
    for idx, (id_set, reason) in enumerate(conflict_groups, start=1):
        ordered_ids = sorted(id_set)
        involved_paths: List[str] = []
        involved_roles: List[str] = ["lead_designer"]
        for pid in ordered_ids:
            pr = prop_map[pid]
            for tp in pr.target_tree_paths:
                if tp not in involved_paths:
                    involved_paths.append(tp)
            if pr.reviewer_role not in involved_roles:
                involved_roles.append(pr.reviewer_role)
        pile_b.append(
            ConflictItem(
                conflict_id=f"CONF-{idx:02d}",
                target_tree_paths=involved_paths,
                involved_roles=involved_roles,
                competing_proposals=ordered_ids,
                triage_reason=reason,
                status="OPEN",
            )
        )
    return pile_a, pile_b


def decide_pile_a_item(
    step2: Step2State,
    backlog_ideas: List[BacklogIdea],
    *,
    proposal_id: str,
    action: str,
    lead_note: str = "",
) -> PileADecision:
    """
    Step 2D-A：堆 A 单步批复（不开会）：
    - HARD_CONSTRAINT 严禁被 REJECT_TO_BACKLOG 无视（只能 ACCEPT 或 ESCALATE_TO_PILE_B）；
    - DESIGN_SUGGESTION 可 ACCEPT / REJECT_TO_BACKLOG / ESCALATE_TO_PILE_B。
    """
    prop = next((p for p in step2.pile_a_proposals if p.proposal_id == proposal_id), None)
    if prop is None:
        raise DeliberationError("ERR_STEP2_PROPOSAL_NOT_FOUND", f"堆 A 中未找到修改单 {proposal_id}。")
    if action not in ("ACCEPT", "REJECT_TO_BACKLOG", "ESCALATE_TO_PILE_B"):
        raise DeliberationError("ERR_STEP2_INVALID_ACTION", f"非法批复动作: {action}")
    if prop.severity == "HARD_CONSTRAINT" and action == "REJECT_TO_BACKLOG":
        raise DeliberationError(
            "ERR_HARD_CONSTRAINT_CANNOT_REJECT",
            "这条是必须解决的硬性红线，不能直接跳过；请选择采纳，或把它转入分歧讨论。",
        )

    step2.pile_a_decisions = [d for d in step2.pile_a_decisions if d.proposal_id != proposal_id]
    dec = PileADecision(
        proposal_id=proposal_id,
        action=action,  # type: ignore[arg-type]
        lead_note=lead_note or ("采纳并写入下一版方案" if action == "ACCEPT" else "留作以后备选"),
    )
    step2.pile_a_decisions.append(dec)

    if action == "REJECT_TO_BACKLOG":
        backlog_ideas.append(
            BacklogIdea(
                idea_id=f"BL-{len(backlog_ideas) + 1:03d}",
                kind="NORMAL",
                source_tag=f"Step 2 / Pile A ({proposal_id})",
                text=f"[{prop.reviewer_role}] {prop.proposed_alternative}（主策驳回理由：{dec.lead_note}）",
            )
        )
    elif action == "ESCALATE_TO_PILE_B":
        step2.pile_a_proposals = [p for p in step2.pile_a_proposals if p.proposal_id != proposal_id]
        next_idx = len(step2.pile_b_conflicts) + 1
        step2.pile_b_conflicts.append(
            ConflictItem(
                conflict_id=f"CONF-{next_idx:02d}",
                target_tree_paths=list(prop.target_tree_paths),
                involved_roles=["lead_designer", prop.reviewer_role],
                competing_proposals=[prop.proposal_id],
                triage_reason=f"主策主动升级堆 B 协商：{lead_note or prop.failure_reason}",
                status="OPEN",
            )
        )
    return dec


def resolve_pile_b_conflict(
    step2: Step2State,
    adr_entries: List[AdrEntry],
    boundary: Step0Boundary,
    registry: AdapterRegistry,
    *,
    conflict_id: str,
    preferred_exit: str = "COMPROMISE_THIRD_WAY",
    human_choice: str | None = None,
    direct_side: str | None = None,
    custom_decision: str | None = None,
    emit: Optional[LiveEmitter] = None,
) -> ConflictItem:
    """
    Step 2D-B：堆 B 涉事方迷你专场（严格 3 条死出口 + 人类直选/自定义定案 0 LLM 即时生效）：
    - COMPROMISE_THIRD_WAY（≤2 轮折中第三方案）
    - PILLAR_WEIGHT_RULING（按 lead_pillars 权重拍板并写不可变 ADR）
    - HUMAN_AB_CHOICE（打包清晰代价对比 A/B 选择题，由人类导演一键定调并写 ADR）
    """
    conflict = next((c for c in step2.pile_b_conflicts if c.conflict_id == conflict_id), None)
    if conflict is None:
        raise DeliberationError("ERR_STEP2_CONFLICT_NOT_FOUND", f"未找到堆 B 冲突 {conflict_id}。")

    # 人类直接填写定案（0 Token 即时生效）
    if custom_decision is not None and str(custom_decision).strip():
        text = str(custom_decision).strip()
        conflict.exit_type = "HUMAN_AB_CHOICE"
        conflict.final_decision = text
        conflict.all_parties_bottom_line_safe = True
        conflict.status = "RESOLVED"
        adr = _append_adr(
            adr_entries,
            trigger=f"step2_pile_b_custom:{conflict.conflict_id}",
            context=conflict.triage_reason,
            decision=text,
            rationale="人类导演直接填写最终定案。",
            impacted_refs=_infer_impacted_refs(step2.current_skeleton, conflict.target_tree_paths),
        )
        conflict.adr_ref = adr.adr_id
        return conflict

    # 人类直接采用左右任意一方主张（0 Token 即时生效，无需等待 AI 生成 A/B）
    if direct_side in ("left", "right"):
        side_idx = 0 if direct_side == "left" else 1
        prop_id = (
            conflict.competing_proposals[side_idx]
            if side_idx < len(conflict.competing_proposals)
            else ""
        )
        prop = next(
            (p for sub in step2.submissions for p in sub.proposals if p.proposal_id == prop_id),
            None,
        )
        if prop is None:
            raise DeliberationError("ERR_STEP2_CONFLICT_NOT_FOUND", f"未找到冲突 {conflict_id} 对应的主张 {prop_id}。")
        decision_text = str(prop.proposed_alternative or prop.failure_reason or prop_id).strip()
        conflict.chosen_human_option = "A" if direct_side == "left" else "B"  # type: ignore[assignment]
        conflict.exit_type = "HUMAN_AB_CHOICE"
        conflict.final_decision = decision_text
        conflict.all_parties_bottom_line_safe = True
        conflict.status = "RESOLVED"
        adr = _append_adr(
            adr_entries,
            trigger=f"step2_pile_b_direct:{conflict.conflict_id}",
            context=conflict.triage_reason,
            decision=decision_text,
            rationale=f"人类导演直接采用 {prop.reviewer_role} 的主张（{prop_id}）。",
            impacted_refs=_infer_impacted_refs(step2.current_skeleton, conflict.target_tree_paths),
        )
        conflict.adr_ref = adr.adr_id
        return conflict

    # 人类对 A/B 选择题做最终拍板
    if human_choice is not None:
        if human_choice not in ("A", "B"):
            raise DeliberationError("ERR_STEP2_INVALID_CHOICE", "人类 A/B 选择题仅接受 'A' 或 'B'。")
        opt = next((o for o in conflict.human_ab_options if o.option_id == human_choice), None)
        if opt is None:
            raise DeliberationError("ERR_STEP2_NO_AB_OPTIONS", f"冲突 {conflict_id} 尚未生成 A/B 选项。")
        conflict.chosen_human_option = human_choice  # type: ignore[assignment]
        conflict.exit_type = "HUMAN_AB_CHOICE"
        conflict.final_decision = opt.resulting_decision
        conflict.all_parties_bottom_line_safe = True
        conflict.status = "RESOLVED"
        adr = _append_adr(
            adr_entries,
            trigger=f"step2_pile_b_human_ab:{conflict.conflict_id}",
            context=conflict.triage_reason,
            decision=opt.resulting_decision,
            rationale=f"人类导演定调选择方案 {human_choice}（{opt.label}）；代价认知：{opt.tradeoff}",
            impacted_refs=_infer_impacted_refs(step2.current_skeleton, conflict.target_tree_paths),
        )
        conflict.adr_ref = adr.adr_id
        return conflict

    adp = registry.get("lead_designer")
    safe_emit(emit, "lead_designer", adp, kind="typing", step="step2", text="正在召集涉事成员协调该处观点分歧…")
    resp = adp.invoke(
        "step2_pile_b_resolve",
        (
            "你是堆 B 迷你专场主持人。只针对当前 1 个冲突，按指定出口产出收敛方案。"
            f"{PLAIN_WRITING_RULES}"
            "final_decision 用 1~3 句直白中文说清最后怎么定、各方取舍是什么；"
            "adr_rationale 用 1 句直白中文说明为什么这样定；"
            "human_ab_options 是给人类导演直接点选的两张卡片：label 用 12~24 字说清选它意味着什么（不要带『方案 A/B』前缀），"
            "tradeoff 用 1~2 句（≤70 字）说清选它的好处、代价以及和另一个方案的实际区别，"
            "resulting_decision 用 1~2 句直白中文说清选了它方案会怎么改；所有字段都不要写内部编号、路径与代码符号。"
            '严格只输出一个合法 JSON 对象：{"exit_type": "COMPROMISE_THIRD_WAY"|"PILLAR_WEIGHT_RULING"|"HUMAN_AB_CHOICE", '
            '"rounds_used": 1|2, "final_decision": str, "all_parties_bottom_line_safe": bool, "adr_rationale": str, '
            '"human_ab_options": [{"option_id": "A"|"B", "label": str, "tradeoff": str, "resulting_decision": str}]}。'
            "仅当 exit_type 为 HUMAN_AB_CHOICE 时填写 2 个 human_ab_options。"
        ),
        {
            "conflict": conflict.model_dump(mode="json"),
            "lead_pillars": boundary.lead_pillars,
            "preferred_exit": preferred_exit,
        },
    )
    if not resp.ok:
        raise DeliberationError("ERR_STEP2_RESOLVE_FAILED", resp.error_message)
    d = resp.payload
    exit_type = str(d.get("exit_type", preferred_exit))
    conflict.rounds_used = min(2, int(d.get("rounds_used", 1)))

    if exit_type == "HUMAN_AB_CHOICE":
        conflict.exit_type = "HUMAN_AB_CHOICE"
        conflict.human_ab_options = [HumanABOption.model_validate(o) for o in d.get("human_ab_options", [])]
        conflict.status = "AWAITING_HUMAN_AB"
        safe_emit(emit, "lead_designer", adp, kind="message", step="step2", text="双方各执一词且各有道理，已整理成 A/B 两个带代价对比的选项，交给导演拍板！", tag="待二选一")
        return conflict

    conflict.exit_type = exit_type  # type: ignore[assignment]
    conflict.final_decision = str(d.get("final_decision", ""))
    conflict.all_parties_bottom_line_safe = bool(d.get("all_parties_bottom_line_safe", True))
    conflict.status = "RESOLVED"
    safe_emit(emit, "lead_designer", adp, kind="message", step="step2", text=f"分歧已达成一致：{conflict.final_decision}", tag="分歧收敛")

    if exit_type == "PILLAR_WEIGHT_RULING":
        adr = _append_adr(
            adr_entries,
            trigger=f"step2_pile_b_pillar_ruling:{conflict.conflict_id}",
            context=conflict.triage_reason,
            decision=conflict.final_decision,
            rationale=str(d.get("adr_rationale", f"依据 lead_pillars[0]={boundary.lead_pillars[0]} 权重拍板。")),
            impacted_refs=_infer_impacted_refs(step2.current_skeleton, conflict.target_tree_paths),
        )
        conflict.adr_ref = adr.adr_id
    return conflict


def _build_merge_rewrite_prompt(
    to_version: str,
    alignment_feedback: str = "",
    human_directives: Optional[List[str]] = None,
    scope_tier: str = "",
) -> str:
    feedback_rule = ""
    if str(alignment_feedback or "").strip():
        feedback_rule = (
            "6. 人类导演核对游戏速览时写下了补充说明（见 user_alignment_feedback），"
            "必须优先把它落实到对应系统/场景/全局规则里，并同步改写 root.ten_sec_store_pitch 与 core_experience_promise，"
            "让新的游戏速览准确贴合导演的意图。\n"
        )
    directives = [str(x).strip() for x in (human_directives or []) if str(x).strip()]
    directive_rule = ""
    if directives:
        directive_rule = (
            "7. 人类导演写下了新的补充想法 / 修改意见（见 human_directives），必须优先落实到对应系统、场景、"
            "全局规则与游戏速览中，不要只在说明里复述。\n"
        )
    return (
        "你是游戏主策划（唯一大脑），现在负责合稿：把圆桌已经拍板的修改建议和分歧裁决，真正落实到唯一的大纲骨架里，"
        "产出可继续展开的新版本。"
        f"{PLAIN_WRITING_RULES}"
        f"{PITCH_WRITING_RULES}"
        f"{UI_SIMPLICITY_HARD_RULE}"
        f"{micro_2d_rule(scope_tier, MICRO_2D_SKELETON_RULE)}"
        f"{HUMAN_DIRECTIVES_PROMPT_RULE}"
        "硬性要求：\n"
        "1. 只输出一个合法 JSON 对象，顶层与旧骨架保持相同结构与字段名"
        "（schema_version/version/milestone_scope/pillar_brief/root/core_loop_overview/symbol_registry/systems/world_regions），"
        "不要增加未定义字段，不要丢掉既有字段。\n"
        "2. 对每条『已采纳建议』与每条『已确定的分歧裁决』，必须改动对应系统/场景/全局规则/符号表里的实际内容，"
        "让改完的方案真正体现这些决定；未涉及的节点、字段与措辞尽量保持原样。\n"
        "3. 需要新增或调整的状态、事件、输入写进 symbol_registry；改系统或场景时同步相关引用。"
        "除非裁决明确要求，不要删除或新建现有系统与场景节点。\n"
        "如果旧骨架的 systems 或 world_regions 为空，本次合稿必须补齐至少 1 个核心系统、"
        "1 个场景区域和至少 1 个 leaves 场景，否则空骨架无法进入详细设计。\n"
        "4. 绝对不要把决定记录、采纳日志或『已合稿修订』之类的话追加进 core_loop_overview 或其他正文；"
        "core_loop_overview 只保留简洁的核心循环描述。\n"
        f"5. 用户可见的标题与说明保持直白中文；version 固定填 \"{to_version}\"；"
        "除非决策改变了核心玩法，否则保留精炼好读的 root.ten_sec_store_pitch 与 core_experience_promise。\n"
        "8. root.shared_entities 的每一项必须严格使用 {\"entity_id\": str, \"name\": str, \"role_summary\": str}，"
        "缺少 entity_id 的条目必须补齐；pillar_brief 如保留只能使用 {\"pillar\": str, \"author_role\": str, \"statements\": [str]}，"
        "否则直接填 null。\n"
        f"{feedback_rule}"
        f"{directive_rule}"
        "只输出 JSON 对象本身，不要解释。"
    )


def _coerce_merged_skeleton(
    raw: Any,
    old: GameTreeSkeleton,
    to_version: str,
    boundary: Optional[Step0Boundary],
) -> GameTreeSkeleton:
    if not isinstance(raw, dict):
        raise ValueError("返回内容不是 JSON 对象")
    src = _unwrap_skeleton_payload(raw)
    if not isinstance(src, dict) or not isinstance(src.get("root"), dict):
        raise ValueError("返回内容缺少完整的骨架结构")

    data = dict(src)
    old_dump = old.model_dump(mode="json")
    data.setdefault("schema_version", old_dump.get("schema_version", "game_tree_skeleton/v2.1"))
    data.setdefault("milestone_scope", old_dump.get("milestone_scope", "vertical_slice_act1"))
    if data.get("pillar_brief") is None:
        data["pillar_brief"] = old_dump.get("pillar_brief")
    data.setdefault("core_loop_overview", old_dump.get("core_loop_overview", ""))
    old_root = old_dump.get("root", {})
    root_src = data.get("root") if isinstance(data.get("root"), dict) else {}
    for key, value in old_root.items():
        if key not in root_src or root_src.get(key) in (None, ""):
            root_src[key] = value
    data["root"] = root_src
    data["version"] = to_version

    clean = _sanitize_skeleton_dict(data, boundary)
    clean["version"] = to_version
    clean["core_loop_overview"] = strip_legacy_merge_note(clean.get("core_loop_overview", ""))
    if clean.get("pillar_brief") is None and old_dump.get("pillar_brief") is not None:
        clean["pillar_brief"] = old_dump.get("pillar_brief")
    new_skel = GameTreeSkeleton.model_validate(clean)

    content_issues = _skeleton_content_issues(new_skel)
    if content_issues:
        raise ValueError("合稿结果内容不完整：" + "；".join(content_issues))

    old_sys_ids = {s.sys_id for s in old.systems}
    old_scene_ids = {leaf.scene_id for reg in old.world_regions for leaf in reg.leaves}
    new_sys_ids = {s.sys_id for s in new_skel.systems}
    new_scene_ids = {leaf.scene_id for reg in new_skel.world_regions for leaf in reg.leaves}
    # 旧骨架本身为空（历史/异常 v0）时允许本次合稿补齐系统与场景；旧骨架已有节点时严格禁止增删。
    if old_sys_ids and new_sys_ids != old_sys_ids:
        raise ValueError("合稿结果意外增删了核心系统或关键场景节点")
    if old_scene_ids and new_scene_ids != old_scene_ids:
        raise ValueError("合稿结果意外增删了核心系统或关键场景节点")
    return new_skel


def _revise_skeleton_with_lead(
    old_skeleton: GameTreeSkeleton,
    *,
    to_version: str,
    accepted_proposals: List[ChangeProposalItem],
    conflicts: List[ConflictItem],
    registry: AdapterRegistry,
    boundary: Optional[Step0Boundary],
    emit: Optional[LiveEmitter],
    alignment_feedback: str = "",
    human_directives: Optional[List[str]] = None,
) -> GameTreeSkeleton:
    lead = registry.get("lead_designer")
    safe_emit(
        emit,
        "lead_designer",
        lead,
        kind="typing",
        step="step2",
        text="正在把大家拍板的修改真正写进大纲，产出新版方案…",
    )
    payload = {
        "from_version": old_skeleton.version,
        "to_version": to_version,
        "skeleton": old_skeleton.model_dump(mode="json"),
        "user_alignment_feedback": str(alignment_feedback or "").strip(),
        "human_directives": [str(x).strip() for x in (human_directives or []) if str(x).strip()],
        "accepted_proposals": [
            {
                "proposal_id": p.proposal_id,
                "reviewer_name": role_zh(p.reviewer_role),
                "severity": p.severity,
                "target_tree_paths": list(p.target_tree_paths),
                "problem": p.failure_reason,
                "suggestion": p.proposed_alternative,
            }
            for p in accepted_proposals
        ],
        "resolved_conflicts": [
            {
                "conflict_id": c.conflict_id,
                "target_tree_paths": list(c.target_tree_paths),
                "reason": c.triage_reason,
                "exit_type": c.exit_type,
                "decision": c.final_decision,
                "chosen_human_option": c.chosen_human_option,
                "chosen_human_option_label": next(
                    (o.label for o in c.human_ab_options if o.option_id == c.chosen_human_option),
                    "",
                ),
            }
            for c in conflicts
        ],
    }
    base_prompt = _build_merge_rewrite_prompt(
        to_version,
        alignment_feedback,
        human_directives,
        scope_tier=(boundary.scope_tier if boundary is not None else ""),
    )
    max_repair_attempts = 3
    last_error = ""
    for attempt in range(1, max_repair_attempts + 1):
        attempt_prompt = base_prompt
        attempt_payload = dict(payload)
        if attempt > 1:
            attempt_prompt = (
                base_prompt
                + f"\n上一次合稿输出未通过系统检查，原因：{last_error}。"
                "请严格修复该问题后重新输出完整合法的 JSON 对象（不要只输出改动片段，也不要解释）。"
            )
            attempt_payload["repair_feedback"] = last_error
            safe_emit(
                emit,
                "lead_designer",
                lead,
                kind="message",
                step="step2",
                text="系统这边出了点技术问题（合稿结果没通过检查），正在自动重新合稿…",
                tag="自动重跑",
            )
        resp = lead.invoke(
            "step2_merge_skeleton",
            attempt_prompt,
            attempt_payload,
            timeout_sec=180,
            max_attempts=2,
        )
        if not resp.ok:
            last_error = f"模型调用失败：{resp.error_message or '模型未返回有效结果'}"
            continue
        try:
            return _coerce_merged_skeleton(resp.payload, old_skeleton, to_version, boundary)
        except Exception as exc:
            last_error = _summarize_validation_error(exc)
            continue
    raise DeliberationError(
        "ERR_STEP2_MERGE_REWRITE_FAILED",
        f"主策划合稿结果无法使用（已自动修复重试 {max_repair_attempts} 次）：{last_error or '模型未返回有效结果'}",
    )


def merge_and_verify_skeleton(
    step2: Step2State,
    adr_entries: List[AdrEntry],
    registry: AdapterRegistry,
    *,
    max_revisions: int = 2,
    emit: Optional[LiveEmitter] = None,
    boundary: Optional[Step0Boundary] = None,
    alignment_feedback: str = "",
    human_directives: Optional[List[str]] = None,
) -> Tuple[SkeletonDiffReview, bool]:
    """
    Step 2E：主策一次性合稿出 v1（最多 v2）+ $0 自动附带 Root 影响面 → 四方只验 Diff 锁死。
    若 v2 仍存在 HARD_CONSTRAINT_UNFIXED，返回 frozen=False 并要求升级走人类裁决（绝不带伤冻结）。
    """
    if step2.current_skeleton is None:
        raise DeliberationError("ERR_STEP2_NO_SKELETON", "尚未起草骨架 v0。")

    # 评审容错闸门：任一方评审未完成（网络/模型失败）时，必须先单独重试补齐，绝不带缺口合稿
    done_roles = {sub.reviewer_role for sub in step2.submissions}
    missing_roles = [r for r in REVIEWER_ROLES if r not in done_roles]
    if missing_roles:
        raise DeliberationError(
            "ERR_STEP2_REVIEW_PENDING",
            f"圆桌评审尚未完成，缺少：{'、'.join(role_zh(r) for r in missing_roles)}。请先重试对应评审员。",
            {"missing_reviewers": missing_roles},
        )

    # 校验堆 A 全部已批复、堆 B 全部已收敛
    decided_a = {d.proposal_id for d in step2.pile_a_decisions}
    pending_a = [p.proposal_id for p in step2.pile_a_proposals if p.proposal_id not in decided_a]
    if pending_a:
        raise DeliberationError(
            "ERR_STEP2_PILE_A_PENDING",
            f"还有 {len(pending_a)} 条修改建议没做决定，请先逐条选择采纳、暂不采用或交大家讨论。",
            {"pending_proposal_ids": pending_a},
        )
    unresolved_b = [c.conflict_id for c in step2.pile_b_conflicts if c.status != "RESOLVED"]
    if unresolved_b:
        raise DeliberationError(
            "ERR_STEP2_PILE_B_PENDING",
            f"还有 {len(unresolved_b)} 处观点分歧没有定下来，请先处理完再合稿。",
            {"unresolved_conflict_ids": unresolved_b},
        )

    from_ver = step2.current_skeleton.version
    step2.revision_count += 1
    to_ver = f"v{step2.revision_count}"

    changes: List[DiffChangeRecord] = []
    changed_paths: List[str] = []
    feedback_clean = str(alignment_feedback or "").strip()
    directives_clean = [str(x).strip() for x in (human_directives or []) if str(x).strip()]
    if feedback_clean:
        changes.append(
            DiffChangeRecord(
                target_tree_paths=["Root"],
                source_ref="USER-ALIGNMENT",
                summary=f"按你对游戏速览的补充调整：{short_text(feedback_clean, 96)}",
            )
        )
        changed_paths.append("Root")
    if directives_clean:
        changes.append(
            DiffChangeRecord(
                target_tree_paths=["Root"],
                source_ref="HUMAN-NOTES",
                summary=f"按人类导演补充调整：{short_text('；'.join(directives_clean), 96)}",
            )
        )
        changed_paths.append("Root")
    prop_map = {p.proposal_id: p for sub in step2.submissions for p in sub.proposals}
    accepted_props: List[ChangeProposalItem] = []

    for dec in step2.pile_a_decisions:
        if dec.action == "ACCEPT" and dec.proposal_id in prop_map:
            pr = prop_map[dec.proposal_id]
            accepted_props.append(pr)
            changes.append(
                DiffChangeRecord(
                    target_tree_paths=list(pr.target_tree_paths),
                    source_ref=pr.proposal_id,
                    summary=f"采纳{role_zh(pr.reviewer_role)}的建议：{short_text(pr.proposed_alternative, 96)}",
                )
            )
            changed_paths.extend(pr.target_tree_paths)
            # 采纳程序评审的硬约束时用该建议自身的上下文固化 ADR，绝不把
            # 某个示例题材的设定/默认编号塞给其它项目；重复合稿时按提案幂等。
            if pr.reviewer_role == "tech" and pr.severity == "HARD_CONSTRAINT":
                adr_trigger = f"step2_tech_hard_constraint:{pr.proposal_id}"
                constraint_context = (
                    str(pr.failure_reason or "").strip()
                    or "程序评审提出必须提前锁定的实现约束。"
                )
                constraint_decision = (
                    str(pr.proposed_alternative or "").strip()
                    or str(pr.failure_reason or "").strip()
                    or "按程序评审要求锁定该实现约束，并在后续设计中遵守。"
                )
                already_recorded = any(
                    a.trigger == adr_trigger
                    or (
                        a.trigger.startswith("step2_tech_hard_constraint")
                        and a.context == constraint_context
                        and a.decision == constraint_decision
                    )
                    for a in adr_entries
                )
                if not already_recorded:
                    _append_adr(
                        adr_entries,
                        trigger=adr_trigger,
                        context=constraint_context,
                        decision=constraint_decision,
                        rationale="依据程序评审的硬约束提前锁定实现边界，避免后续设计与实现阶段产生歧义或返工。",
                        impacted_refs=_infer_impacted_refs(
                            step2.current_skeleton, list(pr.target_tree_paths)
                        ),
                        skeleton=step2.current_skeleton,
                    )

    for conf in step2.pile_b_conflicts:
        exit_label = EXIT_TYPE_ZH.get(str(conf.exit_type or ""), "已定下方案")
        changes.append(
            DiffChangeRecord(
                target_tree_paths=list(conf.target_tree_paths),
                source_ref=conf.conflict_id,
                summary=f"{exit_label}：{short_text(conf.final_decision, 110)}",
            )
        )
        changed_paths.extend(conf.target_tree_paths)

    # 合稿产出新版本骨架：主策按已拍板的建议与分歧裁决真正重写对应节点，而不是只记日志
    if accepted_props or step2.pile_b_conflicts or feedback_clean or directives_clean:
        new_skel = _revise_skeleton_with_lead(
            step2.current_skeleton,
            to_version=to_ver,
            accepted_proposals=accepted_props,
            conflicts=list(step2.pile_b_conflicts),
            registry=registry,
            boundary=boundary,
            emit=emit,
            alignment_feedback=feedback_clean,
            human_directives=directives_clean,
        )
    else:
        new_skel = step2.current_skeleton.model_copy(deep=True)
        new_skel.version = to_ver
        new_skel.core_loop_overview = strip_legacy_merge_note(new_skel.core_loop_overview)
    step2.last_error = ""

    blast_radius = compute_blast_radius(new_skel, list(dict.fromkeys(changed_paths)))
    safe_emit(
        emit,
        "lead_designer",
        registry.get("lead_designer"),
        kind="message",
        step="step2",
        text=f"已将大家敲定的 {len(changes)} 项修改合入大纲 {to_ver}，请四位评委只复核改动面是否引入新隐患。",
        tag=f"合稿 {to_ver}",
    )

    # 四方并行只验 Diff + 影响面摘要
    for r in REVIEWER_ROLES:
        safe_emit(emit, f"reviewer:{r}", registry.get(f"reviewer:{r}"), kind="typing", step="step2", text=f"正在复核 {to_ver} 改动面…")

    def _verify_one(role: ReviewerRole) -> Tuple[str, str, str]:
        adp = registry.get(f"reviewer:{role}")
        resp = adp.invoke(
            "step2_verify_diff",
            "你只需阅读本轮大纲改动清单与影响面摘要，回答确定性是非题：之前提的硬性问题改好了吗？有没有引发新副作用？"
            f"{PLAIN_WRITING_RULES}"
            "note 用 1 句直白中文（≤40 字）说明结论。"
            '严格只输出一个合法 JSON 对象：{"verdict": "OK"|"NEW_CONFLICT"|"HARD_CONSTRAINT_UNFIXED", "note": str}。',
            {
                "reviewer_role": role,
                "from_version": from_ver,
                "to_version": to_ver,
                "changes": [c.model_dump(mode="json") for c in changes],
                "blast_radius_summary": blast_radius,
            },
            timeout_sec=180,
            max_attempts=3,
        )
        if not resp.ok:
            raise DeliberationError("ERR_STEP2_DIFF_VERIFY_FAILED", resp.error_message)
        v = str(resp.payload.get("verdict", "OK"))
        if v not in ("OK", "NEW_CONFLICT", "HARD_CONSTRAINT_UNFIXED"):
            v = "OK"
        return role, v, str(resp.payload.get("note", ""))

    verdicts: Dict[str, Any] = {}
    notes: Dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=4) as ex:
        futs = [ex.submit(_verify_one, r) for r in REVIEWER_ROLES]
        for f in as_completed(futs):
            role, v, note = f.result()
            verdicts[role] = v
            notes[role] = note
            safe_emit(
                emit,
                f"reviewer:{role}",
                registry.get(f"reviewer:{role}"),
                kind="message",
                step="step2",
                text=(f"改动复核确认没问题，通过。{note}".strip() if v == "OK" else f"复核发现问题：{note or '仍有隐患'}"),
                tag="OK" if v == "OK" else "异议",
            )

    diff_review = SkeletonDiffReview(
        from_version=from_ver,
        to_version=to_ver,
        changes=changes,
        blast_radius_summary=blast_radius,
        reviewer_verdicts=verdicts,
        notes=notes,
    )
    step2.current_skeleton = new_skel
    step2.diff_reviews.append(diff_review)

    all_ok = all(v == "OK" for v in verdicts.values())
    # 人类 A/B 裁决是终局权威：裁决后合稿复核仍有异议时记录异议
    # 并按裁决冻结，不得再生同一冲突无限循环（2026-12-22 新批次实证
    # CONF-06..26 同形态再生）。无人类裁决时行为不变。
    human_ruled = any(
        c.status == "RESOLVED" and c.exit_type == "HUMAN_AB_CHOICE"
        for c in step2.pile_b_conflicts)
    if human_ruled and not all_ok:
        notes = {**notes, "_human_ab_ruling": "人类A/B裁决已定调，复核异议记录在案，按裁决冻结"}
        diff_review.notes = notes
        all_ok = True
    if all_ok:
        clamp_pacing_budget(new_skel)
        step2.current_skeleton = new_skel
        step2.frozen_skeleton = new_skel.model_copy(deep=True)
        return diff_review, True

    # v2 终检仍有未解硬红线：绝不静默放行，强制挂起为人类 A/B 选择题逃生阀
    if step2.revision_count >= max_revisions:
        next_idx = len(step2.pile_b_conflicts) + 1
        bad_roles = [r for r, v in verdicts.items() if v != "OK"]
        bad_names = "、".join(role_zh(r) for r in bad_roles)
        step2.pile_b_conflicts.append(
            ConflictItem(
                conflict_id=f"CONF-{next_idx:02d}",
                target_tree_paths=list(dict.fromkeys(changed_paths)) or ["Root"],
                involved_roles=["lead_designer", *bad_roles],
                competing_proposals=[],
                triage_reason=f"方案已经改了两轮，但{bad_names or '评委'}还觉得有硬性问题没解决，需要你最后拍板。",
                status="AWAITING_HUMAN_AB",
                exit_type="HUMAN_AB_CHOICE",
                human_ab_options=[
                    HumanABOption(
                        option_id="A",
                        label="缩小争议内容的范围，先保证硬性要求全部满足",
                        tradeoff="方案更稳、硬性问题清零，代价是这块内容的体量或表现力会缩水。",
                        resulting_decision="裁剪存在副作用的边缘分支，锁定剩余安全骨架冻结。",
                    ),
                    HumanABOption(
                        option_id="B",
                        label="保住原定体验，把受影响的部分降级为简单实现",
                        tradeoff="核心体验钩子保留，代价是受影响的表现资产统一降为极简版本。",
                        resulting_decision="保留体验主张并将受影响资产统一降级为极简复用差分，写入 ADR 冻结。",
                    ),
                ],
            )
        )
    return diff_review, False


def _append_adr(
    adr_entries: List[AdrEntry],
    *,
    trigger: str,
    context: str,
    decision: str,
    rationale: str,
    impacted_refs: List[str],
    skeleton: GameTreeSkeleton | None = None,
) -> AdrEntry:
    adr_id = f"ADR-{len(adr_entries) + 1:03d}"
    fallback_gdd = (
        str(skeleton.systems[0].gdd_id).strip()
        if (skeleton is not None and skeleton.systems and str(skeleton.systems[0].gdd_id or "").strip())
        else ""
    )
    entry = AdrEntry(
        adr_id=adr_id,
        created_at=utc_now_iso(),
        status="ACCEPTED",
        trigger=trigger,
        context=context,
        decision=decision,
        rationale=rationale,
        impacted_refs=impacted_refs or ([fallback_gdd] if fallback_gdd else []),
    )
    adr_entries.append(entry)
    return entry


def _infer_impacted_refs(skeleton: GameTreeSkeleton | None, paths: List[str]) -> List[str]:
    if skeleton is None:
        return []
    refs: List[str] = []
    for p in paths:
        for s in skeleton.systems:
            if s.tree_path == p:
                for x in (s.gdd_id, s.sys_id):
                    if x not in refs:
                        refs.append(x)
        for reg in skeleton.world_regions:
            for leaf in reg.leaves:
                if leaf.tree_path == p or reg.tree_path == p:
                    for g in leaf.linked_gdd_refs:
                        if g not in refs:
                            refs.append(g)
    first_gdd = (
        str(skeleton.systems[0].gdd_id or "").strip()
        if skeleton.systems
        else ""
    )
    return refs or ([first_gdd] if first_gdd else [])
