from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional, Tuple

from .adapters.base import AdapterRegistry
from .live_chat import LiveEmitter, safe_emit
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
    emit: Optional[LiveEmitter] = None,
) -> Step3State:
    """
    Step 3 · 沿同一棵冻结骨架树单遍填充：
    - 3A：先并行填主干① SYSTEMS/*（符号表已冻结可真并行），只出规则与跨场景通用表现 + 交互优先级矩阵；
    - 3B：再并行填主干② WORLD/* 叶子，节点内实行「第1拍 5行情绪节拍 → 第2拍 唤醒工种并行填场景绑定需求」；
    - 3C：$0 Python DFS Tree Reduce 确定性归并草稿包；
    - 3D：四工种各自通读归并后的整张纯需求表，独立生成全局 understanding_echo。
    """
    step3 = Step3State()
    valid_gdd_ids = {s.gdd_id for s in skeleton.systems}
    valid_canon_ids = {c.canon_id for c in canon_entries}
    state_meta = {
        s.id: {"value_type": s.value_type or "number", "meaning": s.meaning, "owner_sys": s.owner_sys}
        for s in skeleton.symbol_registry.states
    }
    event_meta = {
        e.id: {"meaning": e.meaning, "owner_sys": e.owner_sys}
        for e in skeleton.symbol_registry.events
    }

    # ---- 3A：并行填充 SYSTEMS/* ----
    def _fill_one_sys(sys_node: Any) -> SystemNodeFill:
        adp = registry.get("specialist:system")
        resp = adp.invoke(
            "step3_fill_system",
            (
                "你是程序系统纯需求专家。严格遵循“只写 What 不写 How”，严禁出现任何引擎名/脚本后缀/类名。"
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
        common_raws = [
            _sanitize_deliverable_dict(
                x,
                default_disc=str(x.get("discipline", "art")) if isinstance(x, dict) else "art",
                default_req_id=f"ART-{sys_node.sys_id.split('-')[-1]}",
                default_tree_path=sys_node.tree_path,
                default_gdd_ref=sys_node.gdd_id,
                valid_gdd_ids=valid_gdd_ids,
                valid_canon_ids=valid_canon_ids,
                state_meta=state_meta,
                event_meta=event_meta,
            )
            for x in d.get("common_deliverables", [])
            if isinstance(x, dict)
        ]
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
            '汇总全部系统状态与事件，产出 system_interaction_matrix 锁死跨系统同帧并发仲裁规则。严格只输出一个合法 JSON 对象：{"rules": [{"pair": ["SYS-001", "SYS-002"], "concurrent_trigger": str, "resolution_rule": str}]}。',
            {
                "system_ids": [s.sys_id for s in skeleton.systems],
                "symbol_registry": skeleton.symbol_registry.model_dump(mode="json"),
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
            '你是本场景内容牵头方。在唤醒其他工种前，先写 5 行极简场景情绪节拍卡（起承转合与静默/高潮拐点），供其余工种同步对齐。严格只输出一个合法 JSON 对象：{"emotion_beats": [str, str, str, str, str]}。',
            {
                "leaf": leaf.model_dump(mode="json"),
                "parent_summary": parent_summary,
                "root_promise": skeleton.root.core_experience_promise,
            },
        )
        if not beats_resp.ok:
            raise DeliberationError("ERR_STEP3_BEATS_FAILED", beats_resp.error_message)
        beats = [str(x) for x in beats_resp.payload.get("emotion_beats", [])]

        # 第 2 拍：按 needs 开关唤醒内容工种（叙事/美术/音频）读着 5 行节拍并行填场景绑定需求
        active_discs: List[DisciplineName] = [
            d for d in ("narrative", "art", "audio") if leaf.needs.get(d, False)  # type: ignore[arg-type]
        ]
        skipped: Dict[str, str] = {
            d: f"场景节点 {leaf.tree_path} 的 needs.{d}=false，本场景无需新增 {d} 专属交付。"
            for d in ("narrative", "art", "audio")
            if d not in active_discs
        }

        def _fill_disc(disc: DisciplineName) -> DeliverableDraft:
            sp = registry.get(f"specialist:{disc}")
            d_resp = sp.invoke(
                "step3_fill_world_discipline",
                (
                    f"你是 {disc} 纯需求专家。严格依据本场景 5 行情绪节拍卡与冻结符号表产出场景绑定需求，绝不越界重写全局系统。"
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
                default_gdd_ref=leaf.linked_gdd_refs[0] if leaf.linked_gdd_refs else "GDD-M01",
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
            else:
                wf = f.result()
                world_map[wf.scene_id] = wf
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

    # ---- 3C：$0 Python DFS Tree Reduce 确定性归并 ----
    tree_reduce(boundary, skeleton, step3)

    # ---- 3D：四工种通读各自归并后的整张需求表，生成全局 understanding_echo ----
    generate_whole_table_echoes(boundary, step3, registry, emit=emit)
    # 回填进归并草稿
    for disc in ALL_DISCIPLINES:
        if disc in step3.understanding_echoes and disc in step3.reduced_requirements:
            step3.reduced_requirements[disc]["understanding_echo"] = step3.understanding_echoes[disc].model_dump(
                mode="json"
            )
    return step3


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

    def _serialize_deliverable(d: DeliverableDraft) -> Dict[str, Any]:
        if d.discipline == "system":
            return {
                "req_id": d.req_id,
                "tree_path": d.tree_path,
                "title": d.title,
                "linked_gdd_ref": d.linked_gdd_ref,
                "priority": d.priority,
                "size_hint": d.size_hint,
                "inputs": list(d.inputs),
                "business_rules": list(d.business_rules),
                "edge_cases": list(d.edge_cases),
                "exposed_state_ids": list(d.exposed_state_ids),
                "emitted_event_ids": list(d.emitted_event_ids),
                "acceptance_criteria": list(d.acceptance_criteria),
            }
        if d.discipline == "narrative":
            return {
                "req_id": d.req_id,
                "tree_path": d.tree_path,
                "title": d.title,
                "linked_gdd_ref": d.linked_gdd_ref,
                "priority": d.priority,
                "size_hint": d.size_hint,
                "linked_state_ids": list(d.linked_state_ids),
                "trigger_event_ids": list(d.trigger_event_ids),
                "canon_refs": list(d.canon_refs),
                "deliverable_spec": d.deliverable_spec,
                "acceptance_criteria": list(d.acceptance_criteria),
            }
        if d.discipline == "art":
            out: Dict[str, Any] = {
                "req_id": d.req_id,
                "tree_path": d.tree_path,
                "title": d.title,
                "linked_gdd_ref": d.linked_gdd_ref,
                "priority": d.priority,
                "size_hint": d.size_hint,
                "linked_state_ids": list(d.linked_state_ids),
                "trigger_event_ids": list(d.trigger_event_ids),
                "deliverable_spec": d.deliverable_spec,
                "acceptance_criteria": list(d.acceptance_criteria),
            }
            if d.reuse_group:
                out["reuse_group"] = d.reuse_group
            return out
        return {
            "req_id": d.req_id,
            "tree_path": d.tree_path,
            "title": d.title,
            "linked_gdd_ref": d.linked_gdd_ref,
            "priority": d.priority,
            "size_hint": d.size_hint,
            "linked_state_ids": list(d.linked_state_ids),
            "trigger_event_ids": list(d.trigger_event_ids),
            "deliverable_spec": d.deliverable_spec,
            "acceptance_criteria": list(d.acceptance_criteria),
        }

    bucket_map = {
        "system": sys_items,
        "narrative": nar_items,
        "art": art_items,
        "audio": aud_items,
    }

    # DFS 主干①：SYSTEMS/*
    gdd_modules: List[Dict[str, Any]] = []
    md_sections: List[str] = [
        f"# 《{boundary.project_id}》核心总策划案（MASTER_GDD）",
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
        bucket_map["system"].append(_serialize_deliverable(sf.system_deliverable))
        for cd in sf.common_deliverables:
            bucket_map[cd.discipline].append(_serialize_deliverable(cd))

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
                bucket_map[d.discipline].append(_serialize_deliverable(d))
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

    # 跨表引用收口：非系统表仅保留已闭合声明的状态与事件引用，杜绝残留 IN_* 或幻觉符号
    for disc in ("narrative", "art", "audio"):
        for item in bucket_map[disc]:
            if seen_declared_states and "linked_state_ids" in item:
                item["linked_state_ids"] = [x for x in item["linked_state_ids"] if x in seen_declared_states]
            if seen_declared_events and "trigger_event_ids" in item:
                item["trigger_event_ids"] = [
                    x for x in item["trigger_event_ids"] if not str(x).startswith("IN_") and x in seen_declared_events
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
    emit: Optional[LiveEmitter] = None,
) -> None:
    """Step 3D：四工种各自通读归并后的整张需求表，独立生成 ≤150 字全局 understanding_echo。"""
    for d in ALL_DISCIPLINES:
        safe_emit(emit, f"specialist:{d}", registry.get(f"specialist:{d}"), kind="typing", step="step3", text="正在通读总表并复述理解…")

    def _echo_one(disc: DisciplineName) -> Tuple[DisciplineName, UnderstandingEchoDraft]:
        adp = registry.get(f"specialist:{disc}")
        tbl = step3.reduced_requirements.get(disc, {})
        resp = adp.invoke(
            "step3_understanding_echo",
            f'你是 {disc} 专家。通读已归并的整张 {disc} 纯需求表，用 <=150 字大白话输出反向复述，验证对整部游戏体验理解无跑偏。严格只输出一个合法 JSON 对象：{{"summary": str, "anti_examples": [str, str]}}。',
            {
                "project_id": boundary.project_id,
                "seed_idea": boundary.seed_idea,
                "discipline": disc,
                "global_constraints": tbl.get("global_constraints", {}),
                "deliverables_summary": [
                    {"req_id": x["req_id"], "title": x["title"], "linked_gdd_ref": x["linked_gdd_ref"]}
                    for x in tbl.get("stage_deliverables", [])
                ],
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
            safe_emit(
                emit,
                f"specialist:{disc}",
                registry.get(f"specialist:{disc}"),
                kind="message",
                step="step3",
                text=f"我理解的这部作品：{echo.summary}",
                tag="理解对齐",
            )
