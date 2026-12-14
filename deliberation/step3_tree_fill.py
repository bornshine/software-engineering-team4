from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Tuple

from .adapters.base import AdapterRegistry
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
) -> Dict[str, Any]:
    """清理真实 LLM 返回工种需求中的多余字段，确保匹配 DeliverableDraft(extra='forbid')。"""
    src = raw if isinstance(raw, dict) else {}
    out = {k: v for k, v in src.items() if k in _DELIVERABLE_KEYS}
    out.setdefault("req_id", default_req_id)
    if out.get("discipline") not in ("system", "narrative", "art", "audio"):
        out["discipline"] = default_disc if default_disc in ("system", "narrative", "art", "audio") else "system"
    out.setdefault("tree_path", default_tree_path)
    out.setdefault("title", f"{out['req_id']} 交付需求")
    out.setdefault("linked_gdd_ref", default_gdd_ref)
    if out.get("priority") not in ("P0", "P1", "P2"):
        out["priority"] = "P0"
    if out.get("size_hint") not in ("S", "M", "L"):
        out["size_hint"] = "M"
    return out


def run_step3_tree_fill(
    boundary: Step0Boundary,
    skeleton: GameTreeSkeleton,
    canon_entries: List[CanonFactEntry],
    registry: AdapterRegistry,
) -> Step3State:
    """
    Step 3 · 沿同一棵冻结骨架树单遍填充：
    - 3A：先并行填主干① SYSTEMS/*（符号表已冻结可真并行），只出规则与跨场景通用表现 + 交互优先级矩阵；
    - 3B：再并行填主干② WORLD/* 叶子，节点内实行「第1拍 5行情绪节拍 → 第2拍 唤醒工种并行填场景绑定需求」；
    - 3C：$0 Python DFS Tree Reduce 确定性归并草稿包；
    - 3D：四工种各自通读归并后的整张纯需求表，独立生成全局 understanding_echo。
    """
    step3 = Step3State()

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
        sys_deliv_raw = _sanitize_deliverable_dict(
            d.get("system_deliverable") or {},
            default_disc="system",
            default_req_id=sys_node.sys_id,
            default_tree_path=sys_node.tree_path,
            default_gdd_ref=sys_node.gdd_id,
        )
        common_raws = [
            _sanitize_deliverable_dict(
                x,
                default_disc=str(x.get("discipline", "art")) if isinstance(x, dict) else "art",
                default_req_id=f"ART-{sys_node.sys_id.split('-')[-1]}",
                default_tree_path=sys_node.tree_path,
                default_gdd_ref=sys_node.gdd_id,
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

    with ThreadPoolExecutor(max_workers=max(1, len(skeleton.systems))) as ex:
        sys_fills = [f.result() for f in [ex.submit(_fill_one_sys, s) for s in skeleton.systems]]
    for sf in sys_fills:
        step3.system_fills[sf.sys_id] = sf

    # 3A 收口：跨系统并发交互优先级矩阵
    im_resp = registry.get("specialist:system").invoke(
        "step3_interaction_matrix",
        '汇总全部系统状态与事件，产出 system_interaction_matrix 锁死跨系统同帧并发仲裁规则。严格只输出一个合法 JSON 对象：{"rules": [{"pair": ["SYS-001", "SYS-002"], "concurrent_trigger": str, "resolution_rule": str}]}。',
        {
            "system_ids": [s.sys_id for s in skeleton.systems],
            "symbol_registry": skeleton.symbol_registry.model_dump(mode="json"),
        },
    )
    if im_resp.ok:
        allowed_rule_keys = {"pair", "concurrent_trigger", "resolution_rule"}
        step3.system_interaction_matrix = [
            SystemInteractionRuleDraft.model_validate({k: v for k, v in r.items() if k in allowed_rule_keys})
            for r in im_resp.payload.get("rules", [])
            if isinstance(r, dict)
        ]

    # ---- 3B：主干② WORLD/* 叶子并行，节点内实行「两拍接力（不开会）」 ----
    all_leaves: List[Tuple[str, WorldSceneLeaf]] = [
        (reg.shared_kit_summary, leaf) for reg in skeleton.world_regions for leaf in reg.leaves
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

    with ThreadPoolExecutor(max_workers=max(1, len(all_leaves))) as ex:
        world_fills = [f.result() for f in [ex.submit(_fill_one_leaf, ps, lf) for ps, lf in all_leaves]]
    for wf in world_fills:
        step3.world_fills[wf.scene_id] = wf

    # ---- 3C：$0 Python DFS Tree Reduce 确定性归并 ----
    tree_reduce(boundary, skeleton, step3)

    # ---- 3D：四工种通读各自归并后的整张需求表，生成全局 understanding_echo ----
    generate_whole_table_echoes(boundary, step3, registry)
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
) -> None:
    """Step 3D：四工种各自通读归并后的整张需求表，独立生成 ≤150 字全局 understanding_echo。"""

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
        for disc, echo in [f.result() for f in [ex.submit(_echo_one, d) for d in ALL_DISCIPLINES]]:
            step3.understanding_echoes[disc] = echo
