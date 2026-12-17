from __future__ import annotations

import json
import logging
import re
from typing import Any, Dict, List, Optional, Set

from se_contracts.audit import fingerprint

from .adapters.base import AdapterRegistry
from .live_chat import LiveEmitter, safe_emit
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


def experience_severity(severity, message, related_notes):
    """Only contradictory, item-local prose can lower structured severity."""
    if severity not in ("BLOCKING", "WARNING"):
        raise DeliberationError("ERR_STEP4_AUDITOR_FAILED", "体检项严重度无效。")
    prose = message + "\n" + related_notes
    warning = re.search(
        r"(?i)\bWARNING\b|非阻塞|不(?:构成|是|应|需)?阻塞|仅(?:为|作|是)?(?:警告|建议|提醒)|无需阻塞|建议降[为至级]+警告",
        prose,
    )
    blocking = re.search(r"(?i)\bBLOCKING\b|必须阻塞|严重阻塞|阻塞级", prose)
    if (severity == "BLOCKING" and warning) or (severity == "WARNING" and blocking):
        logging.getLogger(__name__).warning("Step4 4B severity conflict, using WARNING")
        return "WARNING"
    return severity


def related_prose(issue, issues, notes):
    if len(issues) == 1:
        return notes
    # Codes and paths may repeat. Only a uniquely attributed sentence counts.
    lines = []
    for line in re.split(r"[。；;\n]", notes):
        matched = [i for i in issues if any(
            isinstance(i.get(k), str) and i[k] and re.search(
                r"(?<![\w-])" + re.escape(i[k]) + r"(?![\w-])", line, re.ASCII
            ) for k in ("code", "target_tree_path")
        )] if all(isinstance(i, dict) for i in issues) else []
        if len(matched) == 1 and matched[0] is issue:
            lines.append(line)
    return "\n".join(lines)


def check_progress(before, after):
    if before and after >= before:
        return f"阻塞数未减少（{before} → {after}），交人工裁决"
    return ""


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
    patch_rounds: int = 0,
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

    def _add(
        layer: str,
        code: str,
        target: str,
        msg: str,
        *,
        severity: str = "BLOCKING",
        fix: str = "",
    ) -> None:
        nonlocal idx
        idx += 1
        issues.append(
            AuditIssue(
                issue_id=f"AUD-R{round_index}-{idx:02d}",
                layer=layer,  # type: ignore[arg-type]
                code=code,
                severity=severity,  # type: ignore[arg-type]
                target_tree_path=target,
                message=msg,
                suggested_fix=fix,
            )
        )

    gdd_index = step3.reduced_gdd_index
    modules = gdd_index.get("modules", [])
    gdd_ids: Set[str] = {str(m["gdd_id"]) for m in modules}

    # 1. 5 槽位完备性
    slots_ok = True
    for mod in modules:
        for slot in ("entry_trigger", "core_rules", "win_exit", "fail_exit", "acceptance_oracle"):
            if not str(mod.get(slot, "")).strip():
                slots_ok = False
                _add(
                    "4A_MECHANICAL",
                    "MISSING_5_SLOT",
                    f"SYSTEMS/{mod['gdd_id']}",
                    f"模块 {mod['gdd_id']} 缺失必需槽位 '{slot}'。",
                    fix=f"补全 {mod['gdd_id']} 的 {slot} 客观描述。",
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
                f"文件 {fname} 检出偷懒占位词：'{m.group(0)}'。",
                fix="替换为具体可验收的业务规格。",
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
                _add("4A_MECHANICAL", "DUPLICATE_REQ_ID", str(item.get("tree_path", rid)), f"重复需求编号 {rid}。")
            seen_req_ids.add(rid)
            if gref not in gdd_ids:
                linked_ref_ok = False
                _add(
                    "4A_MECHANICAL",
                    "DANGLING_GDD_REF",
                    str(item.get("tree_path", rid)),
                    f"{rid} 引用了不存在的模块 {gref}。",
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
                f"{disc} 纯需求表存在静默遗漏模块：{sorted(missing)}（未产出需求也未声明 explicit_na_refs）。",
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
            f"system_requirements.yaml 检出禁止的实现词/引擎绑定：'{how_match.group(0)}'。",
            fix="改写为纯外部可观测的业务规则与状态迁移。",
        )

    # 5. 跨表 ST_* / EVT_* 与 Canon ID 闭合
    cross_table_ok = True
    sys_tbl = step3.reduced_requirements.get("system", {})
    declared_states: Set[str] = set()
    declared_events: Set[str] = set()
    for s_item in sys_tbl.get("stage_deliverables", []):
        for st in s_item.get("exposed_state_ids", []):
            declared_states.add(str(st["id"]))
        for ev in s_item.get("emitted_event_ids", []):
            declared_events.add(str(ev["id"]))
    canon_ids = {c.canon_id for c in canon_entries}

    for disc in ("narrative", "art", "audio"):
        tbl = step3.reduced_requirements.get(disc, {})  # type: ignore[arg-type]
        for item in tbl.get("stage_deliverables", []):
            tpath = str(item.get("tree_path", item.get("req_id", disc)))
            for st_id in item.get("linked_state_ids", []):
                if st_id not in declared_states:
                    cross_table_ok = False
                    _add("4A_MECHANICAL", "UNDECLARED_STATE_REF", tpath, f"{item['req_id']} 引用未声明状态 {st_id}。")
            for ev_id in item.get("trigger_event_ids", []):
                if ev_id not in declared_events:
                    cross_table_ok = False
                    _add("4A_MECHANICAL", "UNDECLARED_EVENT_REF", tpath, f"{item['req_id']} 引用未声明事件 {ev_id}。")
            for cid in item.get("canon_refs", []):
                if cid not in canon_ids:
                    cross_table_ok = False
                    _add("4A_MECHANICAL", "UNDECLARED_CANON_REF", tpath, f"{item['req_id']} 引用不存在的 Canon {cid}。")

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
            f"首 5 分钟核心新概念数为 {first_5min_concepts}，超过硬上限 {max_first_5min_concepts}。",
            fix="将次要系统的 onboarding_phase 调整为 early 或 mid 阶梯解锁。",
        )
    if anchor_count > max_anchor_systems:
        pacing_mech_ok = False
        _add(
            "4A_MECHANICAL",
            "TOO_MANY_ANCHORS",
            "SYSTEMS/*",
            f"ANCHOR 高光位数量为 {anchor_count}，超过硬上限 {max_anchor_systems}。",
        )

    echo_present_ok = all(
        d in step3.understanding_echoes and bool(step3.understanding_echoes[d].summary.strip())
        for d in ("system", "narrative", "art", "audio")
    )
    if not echo_present_ok:
        _add("4A_MECHANICAL", "MISSING_UNDERSTANDING_ECHO", "Step3D", "存在工种缺失整表 understanding_echo 反向复述。")

    # ---- 4B：异构单轮轻量体验与保真体检 ----
    auditor = registry.get("post_write_auditor")
    safe_emit(emit, "post_write_auditor", auditor, kind="typing", step="step4", text="正在以全新玩家视角冷读盲测整份策划案…")
    aud_resp = auditor.invoke(
        "step4_experience_audit",
        (
            "你是异构写后体验与保真审计员（零挑刺下限，没真问题直接放行）。检查：紧松心流曲线、"
            "ANCHOR 防平庸 / FLOW 防炫技、纯 What 抽象层（无代码架构渗透）、四表 understanding_echo 语义对齐与 Canon 防吃书。"
            "若复述违背核心规则或种子明确约束，按工种分别报告 BLOCKING，路径用 understanding_echoes/audio 等，其他问题用给出的节点原路径或 req_id。超体量惊艳好点子严禁回灌正文，放入 golden_sparks。"
            '严格只输出一个合法 JSON 对象：{"issues": [{"code": str, "severity": "BLOCKING"|"WARNING", '
            '"target_tree_path": str, "message": str, "suggested_fix": str}], "auditor_notes": str, '
            '"golden_sparks": [{"source_tag": str, "text": str, "scope_cost": str}]}。无问题时 issues 为 []。'
        ),
        {
            "project_id": boundary.project_id,
            "seed_idea": boundary.seed_idea,
            "modules": modules,
            "node_paths": {f.gdd_id: f.tree_path for f in step3.system_fills.values()},
            "deliverables": {
                disc: [{key: item[key] for key in ("req_id", "title", "deliverable_spec", "business_rules")
                        if key in item} for item in table.get("stage_deliverables", [])]
                for disc, table in step3.reduced_requirements.items()
            },
            "scene_beats": {w.tree_path: w.emotion_beats for w in step3.world_fills.values()},
            "pacing_summary": gdd_index.get("pacing_summary", {}),
            "understanding_echoes": {
                k: v.model_dump(mode="json") for k, v in step3.understanding_echoes.items()
            },
            "canon_entries": [c.model_dump(mode="json") for c in canon_entries],
        },
    )
    auditor_notes = ""
    if aud_resp.ok:
        auditor_notes = str(aud_resp.payload.get("auditor_notes", ""))
        raw_issues = aud_resp.payload.get("issues")
        if not isinstance(raw_issues, list):
            raise DeliberationError("ERR_STEP4_AUDITOR_FAILED", "体检结果缺少问题列表。")
        raw_text = aud_resp.raw_text
        prose = auditor_notes
        if "{" in raw_text and "}" in raw_text:
            prose += "\n" + raw_text.split("{", 1)[0] + "\n" + raw_text.rsplit("}", 1)[1]
        for raw_iss in raw_issues:
            if not isinstance(raw_iss, dict) or not all(
                isinstance(raw_iss.get(k), str) and raw_iss[k].strip()
                for k in ("message", "code", "target_tree_path")
            ) or not isinstance(raw_iss.get("suggested_fix", ""), str):
                raise DeliberationError("ERR_STEP4_AUDITOR_FAILED", "体检项结构无效。")
            _add(
                "4B_EXPERIENCE",
                str(raw_iss.get("code", "EXPERIENCE_ISSUE")),
                str(raw_iss.get("target_tree_path", "Root")),
                str(raw_iss.get("message", "")),
                severity=experience_severity(
                    raw_iss.get("severity"), raw_iss["message"], related_prose(raw_iss, raw_issues, prose)
                ),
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
        raise DeliberationError("ERR_STEP4_AUDITOR_FAILED", "体检调用失败，请检查模型连接。")

    blocking_issues = [i for i in issues if i.severity == "BLOCKING"]
    passed = len(blocking_issues) == 0
    fuse_tripped = (not passed) and (patch_rounds >= max_patch_rounds)
    safe_emit(
        emit,
        "post_write_auditor",
        auditor,
        kind="message",
        step="step4",
        text=f"{'体检全部通过！' if passed else f'查出 {len(blocking_issues)} 项阻塞问题待修复。'}{auditor_notes}",
        tag="体检通过" if passed else "待修复",
    )

    mechanical_checks = {
        "linked_gdd_ref_integrity": linked_ref_ok,
        "gdd_bidirectional_na_closed": bidirectional_na_ok,
        "system_no_how_blacklist_clean": no_how_ok,
        "cross_table_state_event_closed": cross_table_ok,
        "no_placeholder_words_clean": no_placeholder_ok,
        "five_slots_complete": slots_ok,
        "pacing_and_cognitive_load_audit": pacing_mech_ok,
        "understanding_echo_aligned": echo_present_ok,
        "feasibility_cold_reader_audit": passed,
    }

    return Step4AuditReport(
        round_index=round_index,
        mechanical_checks=mechanical_checks,
        first_5min_new_concepts=first_5min_concepts,
        anchor_module_count=anchor_count,
        issues=issues,
        passed=passed,
        fuse_tripped_for_human=fuse_tripped,
        fuse_reason="已达到修补轮次上限" if fuse_tripped else "",
        auditor_notes=auditor_notes,
    )


def audit_digest(session):
    data = [session.project_id, session.spec_version, session.boundary.model_dump(mode="json"),
            session.step2.frozen_skeleton.model_dump(mode="json"), session.step3.model_dump(mode="json"),
            [entry.model_dump(mode="json") for entry in session.canon_entries]]
    return fingerprint(data)
