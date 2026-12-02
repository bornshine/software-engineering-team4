from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .schemas import DeliberationError, DeliberationSession
from .state_store import DeliberationStateStore, atomic_write_json, atomic_write_text, atomic_write_yaml, utc_now_iso

TEXT_SUFFIXES = {".md", ".yaml", ".yml", ".json", ".txt"}


def compute_file_sha256(path: Path) -> str:
    """与第二层 handoff_loader.py 100% 一致：文本去 UTF-8 BOM + LF 归一化，二进制按原始字节。"""
    raw = path.read_bytes()
    if path.suffix.lower() in TEXT_SUFFIXES:
        if raw.startswith(b"\xef\xbb\xbf"):
            raw = raw[3:]
        text = raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        raw = text.encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def compute_canonical_sha256(file_entries: List[Dict[str, Any]]) -> str:
    """与第二层完全对齐：按相对路径排序后 '{path}:{sha256}' 换行拼接求 SHA-256。"""
    lines = sorted(f"{str(e['path']).replace(chr(92), '/')}:{e['sha256']}" for e in file_entries)
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


def build_director_review_summary(session: DeliberationSession) -> Dict[str, Any]:
    """Step 5A · 人类导演终审首屏一屏汇总。"""
    skel = session.step2.frozen_skeleton
    latest_audit = session.step4_reports[-1] if session.step4_reports else None
    return {
        "project_id": session.project_id,
        "spec_version": session.spec_version,
        "parent_version": session.parent_version,
        "scope_tier": session.boundary.scope_tier if session.boundary else "",
        "lead_pillars": session.boundary.lead_pillars if session.boundary else [],
        "commercial_positioning": skel.root.commercial_positioning if skel else "",
        "ten_sec_store_pitch": skel.root.ten_sec_store_pitch if skel else "",
        "core_experience_promise": skel.root.core_experience_promise if skel else "",
        "understanding_echoes": {
            k: v.model_dump(mode="json") for k, v in session.step3.understanding_echoes.items()
        },
        "adr_summaries": [a.model_dump(mode="json") for a in session.adr_entries],
        "golden_sparks": [b.model_dump(mode="json") for b in session.backlog_ideas if b.kind == "GOLDEN_SPARK"],
        "normal_backlog": [b.model_dump(mode="json") for b in session.backlog_ideas if b.kind == "NORMAL"],
        "audit_passed": latest_audit.passed if latest_audit else False,
        "audit_fuse_tripped": latest_audit.fuse_tripped_for_human if latest_audit else False,
        "audit_issues": [i.model_dump(mode="json") for i in (latest_audit.issues if latest_audit else [])],
        "deliverable_counts": {
            disc: len(session.step3.reduced_requirements.get(disc, {}).get("stage_deliverables", []))
            for disc in ("system", "narrative", "art", "audio")
        },
    }


def _render_ideas_backlog_md(session: DeliberationSession) -> str:
    sparks = [b for b in session.backlog_ideas if b.kind == "GOLDEN_SPARK"]
    normals = [b for b in session.backlog_ideas if b.kind == "NORMAL"]
    lines = [
        "# 旁路灵感与高光提案（Ideas Backlog & Golden Sparks · 严禁自动排期）",
        "> 普通灵感仅作未来 DLC 备忘；置顶的 [GOLDEN_SPARK] 为填肉/审计中冒出的超体量高光提案，仅在人类导演破格采纳并正式并入总策划案后才生效。",
        "",
        "## [GOLDEN_SPARK] 置顶高光提案（需人类导演显式破格拍板）",
    ]
    if sparks:
        for s in sparks:
            flag = " [已破格采纳]" if s.adopted_by_human else ""
            lines.append(f"- [{s.source_tag}]{flag} {s.text}")
    else:
        lines.append("- （本轮暂无超体量高光提案）")
    lines.extend(["", "## 普通旁路备忘"])
    if normals:
        for n in normals:
            lines.append(f"- [{n.source_tag}] {n.text}")
    else:
        lines.append("- （本轮暂无旁路备忘）")
    lines.append("")
    return "\n".join(lines)


def freeze_handoff_bundle(
    session: DeliberationSession,
    *,
    handoff_root: Path,
    store: DeliberationStateStore,
    approved_by: str = "human_director",
    note: str = "",
    diff_summary: Optional[Dict[str, Any]] = None,
) -> Tuple[Path, str]:
    """
    Step 5B + 5C：
    - 原子写入严格兼容 layer1-handoff/v1.2 的冻结交接包（直接通过第二层 strict 模式校验）；
    - 强制将全部 memory/adr/*.yaml（与已有 references/*）纳入 manifest.files；
    - 持久化 .deliberation/<project_id>/snapshots/<spec_version>/ 树源码快照并回写外部长期记忆。
    """
    if session.boundary is None or session.step2.frozen_skeleton is None:
        raise DeliberationError("ERR_STEP5_NOT_READY", "边界或冻结骨架尚未就绪，无法签发交接包。")
    latest_audit = session.step4_reports[-1] if session.step4_reports else None
    if latest_audit is None:
        raise DeliberationError("ERR_STEP5_NOT_AUDITED", "尚未通过 Step 4 写后硬规则审计。")
    if not latest_audit.passed and not latest_audit.fuse_tripped_for_human:
        raise DeliberationError("ERR_STEP5_AUDIT_BLOCKED", "Step 4 审计存在未修复的阻塞项，禁止冻结。")

    out_dir = (handoff_root / session.project_id / session.spec_version).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    req_dir = out_dir / "requirements"
    mem_dir = out_dir / "memory"
    adr_dir = mem_dir / "adr"
    req_dir.mkdir(parents=True, exist_ok=True)
    adr_dir.mkdir(parents=True, exist_ok=True)

    # 1. 写入核心文档与 4 张纯需求表
    atomic_write_text(out_dir / "MASTER_GDD.md", session.step3.reduced_master_gdd_md)
    atomic_write_yaml(out_dir / "gdd_index.yaml", session.step3.reduced_gdd_index)
    for disc in ("narrative", "art", "audio", "system"):
        tbl = session.step3.reduced_requirements.get(disc)  # type: ignore[arg-type]
        if tbl is None:
            raise DeliberationError("ERR_STEP5_MISSING_TABLE", f"缺少 {disc} 纯需求表。")
        atomic_write_yaml(req_dir / f"{disc}_requirements.yaml", tbl)

    # 2. 写入外部记忆切片：canon_registry.yaml、adr/*.yaml、ideas_backlog.md
    canon_doc = {
        "schema_version": "canon_registry/v1",
        "project_id": session.project_id,
        "entries": [c.model_dump(mode="json") for c in session.canon_entries],
    }
    atomic_write_yaml(mem_dir / "canon_registry.yaml", canon_doc)
    for adr in session.adr_entries:
        atomic_write_yaml(adr_dir / f"{adr.adr_id}.yaml", adr.model_dump(mode="json"))
    atomic_write_text(mem_dir / "ideas_backlog.md", _render_ideas_backlog_md(session))

    # 3. 若为 Delta RFC 升版，写入 diff_summary.yaml
    diff_ref: Optional[str] = None
    if diff_summary is not None:
        diff_ref = "diff_summary.yaml"
        atomic_write_yaml(out_dir / diff_ref, diff_summary)

    # 4. 构造 manifest.files（强制包含全部受管文件 + memory/adr/*.yaml + references/*，不含 ideas_backlog.md）
    gdd_count = len(session.step3.reduced_gdd_index.get("modules", []))
    managed: List[Tuple[str, str, int]] = [
        ("MASTER_GDD.md", "master_gdd", gdd_count),
        ("gdd_index.yaml", "gdd_index", gdd_count),
        ("requirements/narrative_requirements.yaml", "narrative_requirements", len(session.step3.reduced_requirements["narrative"]["stage_deliverables"])),
        ("requirements/art_requirements.yaml", "art_requirements", len(session.step3.reduced_requirements["art"]["stage_deliverables"])),
        ("requirements/audio_requirements.yaml", "audio_requirements", len(session.step3.reduced_requirements["audio"]["stage_deliverables"])),
        ("requirements/system_requirements.yaml", "system_requirements", len(session.step3.reduced_requirements["system"]["stage_deliverables"])),
        ("memory/canon_registry.yaml", "canon_registry", len(session.canon_entries)),
    ]
    if diff_ref:
        managed.append((diff_ref, "diff_summary", 1))
    for adr_file in sorted(adr_dir.glob("*.yaml")):
        rel = adr_file.relative_to(out_dir).as_posix()
        managed.append((rel, "adr", 1))
    ref_dir = out_dir / "references"
    if ref_dir.exists():
        for rf in sorted(ref_dir.iterdir()):
            if rf.is_file():
                managed.append((rf.relative_to(out_dir).as_posix(), "reference_image", 1))

    file_entries: List[Dict[str, Any]] = []
    for rel, role, count in managed:
        file_entries.append(
            {
                "path": rel,
                "role": role,
                "sha256": compute_file_sha256(out_dir / rel),
                "item_count": count,
            }
        )

    canonical_sha = compute_canonical_sha256(file_entries)
    approved_at = utc_now_iso()
    mc = latest_audit.mechanical_checks

    manifest = {
        "contract_version": "layer1-handoff/v1.2",
        "project_id": session.project_id,
        "spec_version": session.spec_version,
        "parent_version": session.parent_version,
        "canonical_sha256": canonical_sha,
        "scope_tier": session.boundary.scope_tier,
        "lead_pillars": list(session.boundary.lead_pillars),
        "derived_pillars": list(session.boundary.derived_pillars),
        "approval_signature": {
            "status": "APPROVED",
            "approved_by": approved_by,
            "approved_at": approved_at,
            "note": note or "人类导演终审通过，四工种反向复述一致，准予交付编排层。",
        },
        "interceptors_passed": {
            "linked_gdd_ref_integrity": bool(mc.get("linked_gdd_ref_integrity", True)),
            "gdd_bidirectional_na_closed": bool(mc.get("gdd_bidirectional_na_closed", True)),
            "system_no_how_blacklist_clean": bool(mc.get("system_no_how_blacklist_clean", True)),
            "cross_table_state_event_closed": bool(mc.get("cross_table_state_event_closed", True)),
            "no_placeholder_words_clean": bool(mc.get("no_placeholder_words_clean", True)),
            "pacing_and_cognitive_load_audit": bool(mc.get("pacing_and_cognitive_load_audit", True)),
            "understanding_echo_aligned": bool(mc.get("understanding_echo_aligned", True)),
            "feasibility_cold_reader_audit": bool(mc.get("feasibility_cold_reader_audit", True)),
        },
        "files": file_entries,
        "diff_summary_ref": diff_ref,
    }
    atomic_write_json(out_dir / "manifest.json", manifest)

    # 5. 更新会话状态并持久化 5C 树源码快照 + 外部长期记忆
    session.signoff.status = "APPROVED"
    session.signoff.approved_by = approved_by
    session.signoff.approved_at = approved_at
    session.signoff.note = manifest["approval_signature"]["note"]
    session.frozen_handoff_dir = out_dir.as_posix()
    session.frozen_canonical_sha256 = canonical_sha
    session.last_diff_summary = diff_summary

    store.save_tree_snapshot(session)
    store.writeback_external_memory(session)
    return out_dir, canonical_sha
