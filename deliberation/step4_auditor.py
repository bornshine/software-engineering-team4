from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Set

from .adapters.base import AdapterRegistry
from .live_chat import LiveEmitter, safe_emit
from .plain_language import DISCIPLINE_ZH, PLAIN_WRITING_RULES, UI_SIMPLICITY_HARD_RULE
from .step0_boundary import detect_zero_player_text
from .step3_tree_fill import is_canonical_tree_path, normalize_canonical_tree_path
from .schemas import (
    AuditIssue,
    BacklogIdea,
    CanonFactEntry,
    DeliberationError,
    DisciplineName,
    GameTreeSkeleton,
    Step0Boundary,
    Step3State,
    Step4AuditReport,
)

PLACEHOLDER_RE = re.compile(r"\b(?:TBD|TODO|FIXME)\b|(?:待定|同上|暂略|详见下文)", re.IGNORECASE)
HOW_BLACKLIST_RE = re.compile(
    r"\b(?:Godot|Unity|Unreal|UE5|GDScript|MonoBehaviour|CharacterBody2D|SceneTree|Prefab|ShaderGraph|CanvasLayer|Rigidbody2D|C#|TypeScript|React)\b|\.(?:gd|cs|tscn|prefab|cpp|ts)\b",
    re.IGNORECASE,
)

SLOT_ZH = {
    "entry_trigger": "触发条件",
    "core_rules": "核心规则",
    "win_exit": "成功结局",
    "fail_exit": "失败结局",
    "acceptance_oracle": "验收标准",
}

_VISIBLE_COPY_REQUIREMENT_RE = re.compile(
    r"(?:玩家可见文案|界面与提示文案|极简\s*HUD\s*文案|场景标题|按钮文案|标题、按钮|状态提示|角色对白|中文台词|界面文字|直接用于界面实现)",
    re.IGNORECASE,
)


def _item_requires_visible_player_text(item: Dict[str, Any]) -> bool:
    """判断一条叙事交付项是否要求产出玩家可见文字（与 zero_player_text 硬冲突）。"""
    title = str(item.get("title") or "")
    spec = str(item.get("deliverable_spec") or "")
    acs = "\n".join(str(x) for x in (item.get("acceptance_criteria") or []))
    blob = f"{title}\n{spec}\n{acs}"
    if _VISIBLE_COPY_REQUIREMENT_RE.search(blob):
        return True
    rid = str(item.get("req_id") or "").upper()
    if rid.startswith("NAR-COPY-") and "zero_text" not in blob.lower() and "零文字" not in blob:
        return True
    return False


def run_step4_audit(
    boundary: Step0Boundary,
    skeleton: GameTreeSkeleton,
    step3: Step3State,
    canon_entries: List[CanonFactEntry],
    backlog_ideas: List[BacklogIdea],
    registry: AdapterRegistry,
    *,
    round_index: int = 1,
    max_first_5min_concepts: int = 3,
    max_anchor_systems: int = 2,
    max_patch_rounds: int = 2,
    emit: Optional[LiveEmitter] = None,
) -> Step4AuditReport:
    """
    Step 4 · 写后硬规则审计与体验体检（先自由创作，写后再查）：
    - 4A：$0 确定性机械检查（5 槽位 / 零 TBD / 双向覆盖 / 零 How 黑名单 / 首 5 分钟 <=3 概念 / ID 闭合 / 防重造共享实体）；
    - 4B：异构轻量体检（心流曲线、ANCHOR/FLOW 焦点平衡、纯 What 抽象层、四表 understanding_echo 对齐、Canon 防吃书、GOLDEN_SPARK 旁路）；
    - 超过 max_patch_rounds 时触发熔断 fuse_tripped_for_human=True 交 Step 5A 人类裁决。
    """
    issues: List[AuditIssue] = []
    idx = 0

    seen_refs = set()

    def _add(
        layer: str,
        code: str,
        target: str,
        msg: str,
        *,
        severity: str = "BLOCKING",
        fix: str = "",
        symbol: str = "",
    ) -> None:
        nonlocal idx
        if symbol:
            if (code, symbol) in seen_refs:
                return
            seen_refs.add((code, symbol))
        idx += 1
        issues.append(
            AuditIssue(
                issue_id=f"AUD-R{round_index}-{idx:02d}",
                layer=layer,  # type: ignore[arg-type]
                code=code,
                severity=severity,  # type: ignore[arg-type]
                target_tree_path=target,
                message=msg, symbol=symbol,
                suggested_fix=fix,
            )
        )

    gdd_index = step3.reduced_gdd_index
    modules = gdd_index.get("modules", [])
    gdd_ids: Set[str] = set()
    duplicate_gdd_ids: List[str] = []
    for mod in modules:
        gid = str(mod.get("gdd_id") or "")
        if gid in gdd_ids and gid not in duplicate_gdd_ids:
            duplicate_gdd_ids.append(gid)
        if gid:
            gdd_ids.add(gid)

    # 1. 5 槽位完备性 & 模块编号唯一性
    slots_ok = True
    is_sandbox_no_win_loss = (
        str(getattr(boundary, "scope_tier", "") or "").strip() == "micro_2d"
        and (
            bool(getattr(boundary, "sandbox_no_win_loss", False))
            or bool((getattr(getattr(skeleton, "root", None), "system_global_constraints", None) or {}).get("sandbox_no_win_loss"))
        )
    )
    required_slots = (
        ("entry_trigger", "core_rules", "win_exit", "acceptance_oracle")
        if is_sandbox_no_win_loss
        else ("entry_trigger", "core_rules", "win_exit", "fail_exit", "acceptance_oracle")
    )
    for dup_gid in duplicate_gdd_ids:
        slots_ok = False
        _add(
            "4A_MECHANICAL",
            "DUPLICATE_GDD_ID",
            f"SYSTEMS/{dup_gid}",
            f"模块编号「{dup_gid}」在模块索引中重复出现，会导致编排层无法建图。",
            symbol=dup_gid,
            fix=f"合并重复的「{dup_gid}」模块条目或为不同系统分配唯一编号。",
        )
    for mod in modules:
        mod_title = str(mod.get("title") or mod.get("gdd_id") or "未命名模块")
        for slot in required_slots:
            if not str(mod.get(slot, "")).strip():
                slots_ok = False
                _add(
                    "4A_MECHANICAL",
                    "MISSING_5_SLOT",
                    f"SYSTEMS/{mod['gdd_id']}",
                    f"「{mod_title}」还缺「{SLOT_ZH.get(slot, slot)}」这一项。",
                    fix=f"把「{mod_title}」的{SLOT_ZH.get(slot, slot)}补成具体可验收的说明。",
                )

    # 2. 零占位词扫描
    no_placeholder_ok = True
    corpus_docs = [
        ("MASTER_GDD.md", step3.reduced_master_gdd_md),
        ("gdd_index.yaml", json.dumps(gdd_index, ensure_ascii=False)),
        *(
            (f"{d}_requirements.yaml", json.dumps(step3.reduced_requirements.get(d, {}), ensure_ascii=False))
            for d in ("system", "narrative", "art", "audio")
        ),
    ]
    for fname, text in corpus_docs:
        m = PLACEHOLDER_RE.search(text)
        if m:
            no_placeholder_ok = False
            _add(
                "4A_MECHANICAL",
                "PLACEHOLDER_WORD_DETECTED",
                fname,
                f"策划案里还有没填完的占位词「{m.group(0)}」。",
                fix="把它替换成具体可执行的设计说明。",
            )

    # 3. 零遗漏双向覆盖（linked_gdd_ref 有效性 + covered ∪ explicit_na == ALL_GDD_MODULE_IDS）
    linked_ref_ok = True
    bidirectional_na_ok = True
    seen_req_ids: Set[str] = set()
    for disc in ("system", "narrative", "art", "audio"):
        tbl = step3.reduced_requirements.get(disc, {})  # type: ignore[arg-type]
        covered: Set[str] = set()
        for item in tbl.get("stage_deliverables", []):
            rid = str(item.get("req_id", ""))
            gref = str(item.get("linked_gdd_ref", ""))
            if rid in seen_req_ids:
                linked_ref_ok = False
                _add(
                    "4A_MECHANICAL",
                    "DUPLICATE_REQ_ID",
                    str(item.get("tree_path", rid)),
                    "有一条需求重复登记了，请检查是否重复。",
                )
            seen_req_ids.add(rid)
            if gref not in gdd_ids:
                linked_ref_ok = False
                _add(
                    "4A_MECHANICAL",
                    "DANGLING_GDD_REF",
                    str(item.get("tree_path", rid)),
                    f"「{item.get('title') or '有一条需求'}」关联了不存在的模块，请检查关联模块。",
                )
            else:
                covered.add(gref)
        na_ids: Set[str] = set()
        for na in tbl.get("explicit_na_refs", []):
            if isinstance(na, dict) and na.get("gdd_id"):
                na_ids.add(str(na["gdd_id"]))
            elif isinstance(na, str):
                na_ids.add(na)
        missing = gdd_ids - (covered | na_ids)
        if missing:
            bidirectional_na_ok = False
            _add(
                "4A_MECHANICAL",
                "UNCOVERED_GDD_MODULE",
                f"requirements/{disc}",
                f"{DISCIPLINE_ZH.get(disc, disc)}的纯需求表漏掉了 {len(missing)} 个模块：既没写需求，也没说明不做。",
            )

    # 4. 纯 What 防线（system_requirements.yaml 过实现词黑名单）
    no_how_ok = True
    sys_text = json.dumps(step3.reduced_requirements.get("system", {}), ensure_ascii=False)
    how_match = HOW_BLACKLIST_RE.search(sys_text)
    if how_match:
        no_how_ok = False
        _add(
            "4A_MECHANICAL",
            "HOW_BLACKLIST_HIT",
            "SYSTEMS/*",
            f"系统规则里混进了具体实现或引擎词「{how_match.group(0)}」，策划案应该只写玩法规则。",
            fix="改写成玩家和策划能直接看懂、能从外部观察到的规则与结果。",
        )

    # 5. 跨表 ST_* / EVT_* 与 Canon ID 闭合
    def _extract_symbol_id(entry: Any) -> str:
        if isinstance(entry, dict):
            return str(entry.get("id") or "").strip()
        if isinstance(entry, str):
            return entry.strip()
        return ""

    cross_table_ok = True
    sys_tbl = step3.reduced_requirements.get("system", {})
    if not isinstance(sys_tbl, dict):
        sys_tbl = {}
    declared_states: Set[str] = set()
    declared_events: Set[str] = set()
    for s_item in sys_tbl.get("stage_deliverables", []) or []:
        if not isinstance(s_item, dict):
            continue
        for st in s_item.get("exposed_state_ids", []) or []:
            sid = _extract_symbol_id(st)
            if sid:
                declared_states.add(sid)
        for ev in s_item.get("emitted_event_ids", []) or []:
            eid = _extract_symbol_id(ev)
            if eid:
                declared_events.add(eid)
    canon_ids = {c.canon_id for c in canon_entries}

    for disc in ("narrative", "art", "audio"):
        tbl = step3.reduced_requirements.get(disc, {})  # type: ignore[arg-type]
        if not isinstance(tbl, dict):
            continue
        for item in tbl.get("stage_deliverables", []) or []:
            if not isinstance(item, dict):
                continue
            item_label = str(item.get("title") or item.get("req_id") or disc)
            tpath = str(item.get("tree_path", item.get("req_id", disc)))
            for raw_st in item.get("linked_state_ids", []) or []:
                st_id = _extract_symbol_id(raw_st)
                if not st_id:
                    continue
                if st_id not in declared_states:
                    cross_table_ok = False
                    _add(
                        "4A_MECHANICAL",
                        "UNDECLARED_STATE_REF",
                        tpath,
                        f"「{item_label}」引用了一个还没定义的状态，请先补上定义。", symbol=st_id,
                    )
            for raw_ev in item.get("trigger_event_ids", []) or []:
                ev_id = _extract_symbol_id(raw_ev)
                if not ev_id:
                    continue
                if ev_id not in declared_events:
                    cross_table_ok = False
                    _add(
                        "4A_MECHANICAL",
                        "UNDECLARED_EVENT_REF",
                        tpath,
                        f"「{item_label}」引用了一个还没定义的事件，请先补上定义。", symbol=ev_id,
                    )
            for raw_cid in item.get("canon_refs", []) or []:
                cid = _extract_symbol_id(raw_cid)
                if not cid:
                    continue
                if cid not in canon_ids:
                    cross_table_ok = False
                    _add(
                        "4A_MECHANICAL",
                        "UNDECLARED_CANON_REF",
                        tpath,
                        f"「{item_label}」引用了一条不存在的核心设定，请核对设定名称。",
                    )

    # 6. 首 5 分钟新概念硬统计 <= 3 & ANCHOR <= 2 & 4 表 understanding_echo 非空
    first_5min_concepts = sum(s.concept_count for s in skeleton.systems if s.onboarding_phase == "first_5min")
    anchor_count = sum(1 for s in skeleton.systems if s.focus_tier == "ANCHOR")
    pacing_mech_ok = True
    if first_5min_concepts > max_first_5min_concepts:
        pacing_mech_ok = False
        _add(
            "4A_MECHANICAL",
            "FIRST_5MIN_OVERLOAD",
            "SYSTEMS/*",
            f"开局 5 分钟要教的新概念有 {first_5min_concepts} 个，超过上限 {max_first_5min_concepts} 个。",
            fix="把次要系统的教学往后挪一挪，按阶段逐步解锁，降低开局压力。",
        )
    if anchor_count > max_anchor_systems:
        pacing_mech_ok = False
        _add(
            "4A_MECHANICAL",
            "TOO_MANY_ANCHORS",
            "SYSTEMS/*",
            f"重点打磨的系统有 {anchor_count} 个，超过上限 {max_anchor_systems} 个。",
            fix="把次要系统降为常规模块，集中精力打磨重点系统。",
        )

    echo_present_ok = all(
        d in step3.understanding_echoes and bool(step3.understanding_echoes[d].summary.strip())
        for d in ("system", "narrative", "art", "audio")
    )
    if not echo_present_ok:
        _add(
            "4A_MECHANICAL",
            "MISSING_UNDERSTANDING_ECHO",
            "Step3D",
            "有工种还没写出对完整方案的理解复述。",
            fix="补齐四部门的方案理解复述，确保大家理解一致。",
        )

    # 7. tree_path 五类统一前缀规范巡检（WARNING，不阻断既有历史夹具）
    tree_path_canonical_ok = True
    for disc in ("system", "narrative", "art", "audio"):
        tbl = step3.reduced_requirements.get(disc, {})  # type: ignore[arg-type]
        for item in tbl.get("stage_deliverables", []):
            tpath = str(item.get("tree_path", "") or "").strip()
            path_ok = is_canonical_tree_path(tpath) and (
                disc != "system" or tpath.startswith("SYSTEMS/")
            )
            if not path_ok:
                tree_path_canonical_ok = False
                suggested = normalize_canonical_tree_path(
                    tpath,
                    discipline=disc,
                    req_id=str(item.get("req_id", "") or ""),
                    reuse_group=item.get("reuse_group"),
                    title=str(item.get("title", "") or ""),
                )
                _add(
                    "4A_MECHANICAL",
                    "TREE_PATH_NON_CANONICAL",
                    tpath or str(item.get("req_id", disc)),
                    f"「{item.get('title') or item.get('req_id')}」的归档路径不在统一规范前缀下（建议改为 {suggested}）。",
                    severity="WARNING",
                    fix=f"将路径规范为 {suggested}（统一归入 SHARED/CHAR、SHARED/UI、SHARED/AUDIO、WORLD 或 SYSTEMS 五类前缀）。",
                )

    # 8. 零文字全局约束 vs 叙事可见文案条款自相矛盾检查（BLOCKING，冻结前拦死 #07/#04）
    nar_tbl = step3.reduced_requirements.get("narrative", {})
    nar_gc = (
        (nar_tbl.get("global_constraints") if isinstance(nar_tbl, dict) else None)
        or (getattr(getattr(skeleton, "root", None), "narrative_global_constraints", None) or {})
    )
    zero_text_declared = bool(
        getattr(boundary, "zero_player_text", False)
        or (isinstance(nar_gc, dict) and nar_gc.get("zero_player_text") is True)
        or detect_zero_player_text(boundary.seed_idea, boundary.negatives)
        or (isinstance(nar_gc, dict) and nar_gc and detect_zero_player_text(json.dumps(nar_gc, ensure_ascii=False)))
    )
    zero_text_consistent_ok = True
    if zero_text_declared and isinstance(nar_tbl, dict):
        for item in nar_tbl.get("stage_deliverables", []) or []:
            if not isinstance(item, dict):
                continue
            if _item_requires_visible_player_text(item):
                zero_text_consistent_ok = False
                rid = str(item.get("req_id") or "NAR")
                tpath = str(item.get("tree_path") or rid)
                _add(
                    "4A_MECHANICAL",
                    "ZERO_TEXT_CONTRADICTION",
                    tpath,
                    f"项目声明零玩家可见文字，但叙事条目「{rid}」仍要求产出玩家可见文案/标题/按钮/HUD，存在自相矛盾。",
                    severity="BLOCKING",
                    fix="移除该可见文案条目并在 narrative_requirements.explicit_na_refs 声明无需叙事交付。",
                )

    # 9. 视觉风格契约色板自检（仅在 L1 显式提供 palette_tokens 时强制；
    #    旧夹具缺该字段保持向后兼容，不阻断历史 handoff）。
    art_tbl = step3.reduced_requirements.get("art", {})
    art_gc = (
        art_tbl.get("global_constraints")
        if isinstance(art_tbl, dict) and isinstance(art_tbl.get("global_constraints"), dict)
        else (getattr(getattr(skeleton, "root", None), "art_global_constraints", None) or {})
    )
    art_palette_ok = True
    if isinstance(art_gc, dict) and art_gc.get("palette_tokens"):
        from se_contracts.visual_contract import validate_and_normalize_palette

        palette_result = validate_and_normalize_palette(
            art_gc.get("palette_tokens"),
            art_gc.get("contrast_baseline"),
        )
        for violation in palette_result.get("violations", []) or []:
            code = str(violation.get("code") or "invalid")
            if code == "contrast_below_baseline":
                art_palette_ok = False
                pair = str(violation.get("pair") or "")
                ratio = violation.get("ratio")
                min_ratio = violation.get("min_ratio")
                _add(
                    "4A_MECHANICAL",
                    "ART_PALETTE_CONTRAST_TOO_LOW",
                    "requirements/art",
                    (
                        f"美术色板 {pair} 的对比度仅 {ratio}:1，低于可读性基线 {min_ratio}:1。"
                    ),
                    fix="加深前景文字/强调色或提亮页面/舞台/卡片背景，使正文对比度≥4.5:1、控件强调色≥3.0:1。",
                )
            else:
                art_palette_ok = False
                _add(
                    "4A_MECHANICAL",
                    "ART_PALETTE_INVALID",
                    "requirements/art",
                    str(violation.get("message") or "美术色板 palette_tokens 存在非法 hex 或缺失标准键。"),
                    fix="在 art_global_constraints.palette_tokens 中补齐 11 个标准键并使用 #RRGGBB 十六进制颜色。",
                )

    # ---- 4B：异构单轮轻量体验与保真体检 ----
    def _clip(val: Any, limit: int) -> str:
        text = " ".join(str(val or "").split())
        return text if len(text) <= limit else text[: limit - 1] + "…"

    gdd_modules_digest: List[Dict[str, Any]] = [
        {
            "gdd_id": str(m.get("gdd_id") or ""),
            "title": _clip(m.get("title"), 80),
            "entry_trigger": _clip(m.get("entry_trigger"), 140),
            "core_rules": _clip(m.get("core_rules"), 240),
            "win_exit": _clip(m.get("win_exit"), 140),
            "fail_exit": _clip(m.get("fail_exit"), 140),
            "acceptance_oracle": _clip(m.get("acceptance_oracle"), 140),
        }
        for m in modules[:12]
        if isinstance(m, dict)
    ]
    stage_deliverables_digest: Dict[str, List[Dict[str, Any]]] = {}
    for disc in ("system", "narrative", "art", "audio"):
        tbl = step3.reduced_requirements.get(disc, {})  # type: ignore[arg-type]
        items_out: List[Dict[str, Any]] = []
        for item in (tbl.get("stage_deliverables", []) if isinstance(tbl, dict) else [])[:16]:
            if not isinstance(item, dict):
                continue
            row: Dict[str, Any] = {
                "req_id": str(item.get("req_id") or ""),
                "tree_path": str(item.get("tree_path") or ""),
                "title": _clip(item.get("title"), 80),
                "linked_gdd_ref": str(item.get("linked_gdd_ref") or ""),
            }
            if disc == "system":
                row["business_rules"] = [_clip(r, 160) for r in (item.get("business_rules") or [])[:6]]
                row["edge_cases"] = [_clip(r, 120) for r in (item.get("edge_cases") or [])[:4]]
            else:
                row["deliverable_spec"] = _clip(item.get("deliverable_spec"), 260)
            row["acceptance_criteria"] = [_clip(r, 140) for r in (item.get("acceptance_criteria") or [])[:5]]
            items_out.append(row)
        stage_deliverables_digest[disc] = items_out

    auditor = registry.get("post_write_auditor")
    safe_emit(emit, "post_write_auditor", auditor, kind="typing", step="step4", text="正在以全新玩家视角冷读盲测整份策划案…")
    aud_resp = auditor.invoke(
        "step4_experience_audit",
        (
            "你是异构写后体验与保真审计员（零挑刺下限，没真问题直接放行）。检查：紧松心流曲线、"
            "重点系统防平庸 / 常规系统防炫技、纯玩法抽象层（无代码架构渗透）、四部门理解复述语义对齐与核心设定防吃书、"
            "界面与文案是否精简可读（有没有堆叠玩家看不懂或用不上的莫名其妙信息、无来源文案，关键判定/读条是否会被遮挡）。"
            "【核心防假绿规则】你必须直接核对 payload.gdd_modules 与 payload.stage_deliverables_digest 的实际需求正文"
            "是否与 seed_idea、boundary_negatives 及 canon_entries 冲突，绝不能仅凭 understanding_echoes 听起来顺耳就放行！"
            "只要 gdd_modules 或 stage_deliverables_digest 中仍残留越界设定、禁做项或冲突规则，必须继续判 BLOCKING 并指向对应节点路径。"
            "超体量惊艳好点子严禁回灌正文，放入 golden_sparks。"
            f"{PLAIN_WRITING_RULES}"
            f"{UI_SIMPLICITY_HARD_RULE}"
            "issues 每条 message 用 1~2 句直白中文（≤70 字）说清玩家/策划会遇到什么问题；"
            "suggested_fix 用 1~2 句（≤70 字）说清怎么改、改完和现在有什么不同；"
            "target_tree_path 只填要改的节点定位（如 Root、SYSTEMS/SYS-xxx、WORLD/RGN-xx/SCN-xx-xx），不要写进 message 正文；"
            "auditor_notes 用 1~2 句直白中文总评（≤100 字）。"
            '严格只输出一个合法 JSON 对象：{"issues": [{"code": str, "severity": "BLOCKING"|"WARNING", '
            '"target_tree_path": str, "message": str, "suggested_fix": str}], "auditor_notes": str, '
            '"golden_sparks": [{"source_tag": str, "text": str, "scope_cost": str}]}。无问题时 issues 为 []。'
        ),
        {
            "project_id": boundary.project_id,
            "scope_tier": boundary.scope_tier,
            "seed_idea": boundary.seed_idea,
            "boundary_negatives": list(getattr(boundary, "negatives", None) or []),
            "pacing_summary": gdd_index.get("pacing_summary", {}),
            "gdd_modules": gdd_modules_digest,
            "stage_deliverables_digest": stage_deliverables_digest,
            "understanding_echoes": {
                k: v.model_dump(mode="json") for k, v in step3.understanding_echoes.items()
            },
            "canon_entries": [c.model_dump(mode="json") for c in canon_entries],
        },
    )
    auditor_notes = ""
    if aud_resp.ok:
        auditor_notes = str(aud_resp.payload.get("auditor_notes", ""))
        for raw_iss in aud_resp.payload.get("issues", []):
            _add(
                "4B_EXPERIENCE",
                str(raw_iss.get("code", "EXPERIENCE_ISSUE")),
                str(raw_iss.get("target_tree_path", "Root")),
                str(raw_iss.get("message", "")),
                severity=str(raw_iss.get("severity", "BLOCKING")),
                fix=str(raw_iss.get("suggested_fix", "")),
            )
        # GOLDEN_SPARK 物理旁路写入 backlog（避免重复写入）
        existing_texts = {b.text for b in backlog_ideas}
        for sp in aud_resp.payload.get("golden_sparks", []):
            stxt = str(sp.get("text", "")).strip()
            if stxt and stxt not in existing_texts:
                backlog_ideas.append(
                    BacklogIdea(
                        idea_id=f"GS-{len(backlog_ideas) + 1:03d}",
                        kind="GOLDEN_SPARK",
                        source_tag=str(sp.get("source_tag", "Step 4")),
                        text=stxt,
                        scope_cost=str(sp.get("scope_cost", "")),
                    )
                )
                existing_texts.add(stxt)
    else:
        raise DeliberationError("ERR_STEP4_AUDITOR_FAILED", aud_resp.error_message)

    blocking_issues = [i for i in issues if i.severity == "BLOCKING"]
    passed = len(blocking_issues) == 0
    fuse_tripped = (not passed) and (round_index >= max_patch_rounds)
    safe_emit(
        emit,
        "post_write_auditor",
        auditor,
        kind="message",
        step="step4",
        text=f"{'体检全部通过！' if passed else f'查出 {len(blocking_issues)} 个必须修复的问题。'}{auditor_notes}",
        tag="体检通过" if passed else "待修复",
    )

    other_checks_ok = not any(i for i in blocking_issues if not i.symbol)
    mechanical_checks = {
        "linked_gdd_ref_integrity": linked_ref_ok,
        "gdd_bidirectional_na_closed": bidirectional_na_ok,
        "system_no_how_blacklist_clean": no_how_ok,
        "cross_table_state_event_closed": cross_table_ok,
        "no_placeholder_words_clean": no_placeholder_ok,
        "five_slots_complete": slots_ok,
        "pacing_and_cognitive_load_audit": pacing_mech_ok and other_checks_ok,
        "understanding_echo_aligned": echo_present_ok and other_checks_ok,
        "feasibility_cold_reader_audit": other_checks_ok,
        "tree_path_canonical": tree_path_canonical_ok,
        "zero_text_consistent": zero_text_consistent_ok,
        "art_palette_contrast_ok": art_palette_ok,
    }

    return Step4AuditReport(
        round_index=round_index,
        mechanical_checks=mechanical_checks,
        first_5min_new_concepts=first_5min_concepts,
        anchor_module_count=anchor_count,
        issues=issues,
        passed=passed,
        fuse_tripped_for_human=fuse_tripped,
        auditor_notes=auditor_notes,
    )
