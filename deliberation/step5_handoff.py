from __future__ import annotations

import hashlib
import json
import re
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from uuid import uuid4

from se_contracts.audit import record_approval
from se_contracts.schemas import Manifest
from .step4_auditor import audit_digest
from .schemas import DeliberationError, DeliberationSession
from .state_store import DeliberationStateStore, atomic_write_json, atomic_write_text, atomic_write_yaml, utc_now_iso

TEXT_SUFFIXES = {".md", ".yaml", ".yml", ".json", ".txt"}
SAFE_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def _require_identifier(value: str, field: str) -> str:
    if not isinstance(value, str) or not SAFE_IDENTIFIER_RE.fullmatch(value) or ".." in value:
        raise DeliberationError(
            "ERR_STEP5_INVALID_PATH",
            f"{field} 非法或包含路径穿越字符: {value!r}",
            {"field": field, "value": value},
        )
    return value


def _contained_child(root: Path, *parts: str, field: str) -> Path:
    """拼接路径并做 resolve() containment 检查，结果必须严格位于 root 之下。"""
    root_resolved = root.resolve()
    target = root_resolved.joinpath(*parts).resolve()
    if target == root_resolved or not target.is_relative_to(root_resolved):
        raise DeliberationError(
            "ERR_STEP5_INVALID_PATH",
            f"{field} 解析后越出允许根目录: {target}",
            {"field": field, "root": root_resolved.as_posix(), "target": target.as_posix()},
        )
    return target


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
        "report_sha256": latest_audit.digest() if latest_audit else "",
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
    override_ids: Optional[List[str]] = None,
    report_sha256: str = "",
    note: str = "",
    diff_summary: Optional[Dict[str, Any]] = None,
    force: bool = False,
) -> Tuple[Path, str]:
    """
    Step 5B + 5C：
    - 通过临时 staging 目录写入后原子发布严格兼容 layer1-handoff/v1.2 的冻结交接包；
    - 同版本已冻结时默认拒绝重签（ERR_HANDOFF_VERSION_FROZEN），避免静默覆盖 approved_by/sha；
      仅显式 force=True 时允许重签，且旧包移动到 <spec_version>.superseded-* 保留并在签字备注写明；
    - manifest 仅纳入本次 session.adr_entries 写出的 ADR，不扫描/吸收目录内陈旧 ADR 或未知参考文件；
    - 持久化 .deliberation/<project_id>/snapshots/<spec_version>/ 树源码快照并回写外部长期记忆。
    """
    if session.boundary is None or session.step2.frozen_skeleton is None:
        raise DeliberationError("ERR_STEP5_NOT_READY", "边界或冻结骨架尚未就绪，无法签发交接包。")
    latest_audit = session.step4_reports[-1] if session.step4_reports else None
    if latest_audit is None:
        raise DeliberationError("ERR_STEP5_NOT_AUDITED", "尚未通过 Step 4 写后硬规则审计。")
    if not latest_audit.passed and not latest_audit.fuse_tripped_for_human:
        raise DeliberationError("ERR_STEP5_AUDIT_BLOCKED", "Step 4 审计存在未修复的阻塞项，禁止冻结。")

    project_id = _require_identifier(session.project_id, "project_id")
    spec_version = _require_identifier(session.spec_version, "spec_version")
    if latest_audit.content_sha256 and latest_audit.content_sha256 != audit_digest(session):
        raise DeliberationError("ERR_STEP5_STALE_AUDIT", "内容已变动，请重新体检。")
    override = not latest_audit.passed
    ids = [i.issue_id for i in latest_audit.issues
           if i.layer == "4B_EXPERIENCE" and i.severity == "BLOCKING"]
    if not isinstance(approved_by, str) or not approved_by.strip():
        raise DeliberationError("ERR_STEP5_INVALID_SIGNER", "请输入签署人姓名或账号。")
    approved_by = approved_by.strip()
    if override:
        if (approved_by == "human_director" or not latest_audit.content_sha256
                or report_sha256 != latest_audit.digest() or override_ids != ids):
            raise DeliberationError("ERR_STEP5_INVALID_OVERRIDE", "请核对最新报告，实名逐项签署主观阻塞项。")
    elif override_ids or report_sha256:
        raise DeliberationError("ERR_STEP5_INVALID_OVERRIDE", "当前体检无需豁免。")

    handoff_root_resolved = handoff_root.resolve()
    out_dir = _contained_child(handoff_root_resolved, project_id, spec_version, field="handoff_out_dir")

    if out_dir.exists():
        if not force:
            raise DeliberationError(
                "ERR_HANDOFF_VERSION_FROZEN",
                f"交接包版本 {project_id}/{spec_version} 已冻结，禁止重复签发覆盖（请显式升版；"
                "如确需重签须 force=True 并保留旧包）。",
                {
                    "handoff_dir": out_dir.as_posix(),
                    "project_id": project_id,
                    "spec_version": spec_version,
                },
            )
        if not out_dir.is_dir():
            raise DeliberationError(
                "ERR_STEP5_INVALID_PATH",
                f"冻结目标路径已存在且不是目录: {out_dir.as_posix()}",
                {"handoff_dir": out_dir.as_posix()},
            )

    # 提前校验本版本 ADR 标识符与唯一性，避免写入阶段半成品
    adr_rel_paths: List[str] = []
    seen_adr_ids: set[str] = set()
    for adr in session.adr_entries:
        adr_id = _require_identifier(adr.adr_id, "adr_id")
        if adr_id in seen_adr_ids:
            raise DeliberationError(
                "ERR_STEP5_DUPLICATE_ADR",
                f"本版本存在重复 ADR 标识符: {adr_id}",
                {"adr_id": adr_id},
            )
        seen_adr_ids.add(adr_id)
        adr_rel_paths.append(f"memory/adr/{adr_id}.yaml")

    # 在目标同级的临时 staging 目录写入，完成后原子重命名发布，避免残留/陈旧文件被吸收
    staging = _contained_child(
        out_dir.parent,
        f".staging-{spec_version}-{uuid4().hex[:8]}",
        field="handoff_staging",
    )
    staging.mkdir(parents=True, exist_ok=False)
    req_dir = staging / "requirements"
    mem_dir = staging / "memory"
    adr_dir = mem_dir / "adr"
    req_dir.mkdir(parents=True, exist_ok=True)
    adr_dir.mkdir(parents=True, exist_ok=True)

    backup: Optional[Path] = None
    published = False
    try:
        # 1. 写入核心文档与 4 张纯需求表
        atomic_write_text(staging / "MASTER_GDD.md", session.step3.reduced_master_gdd_md)
        atomic_write_yaml(staging / "gdd_index.yaml", session.step3.reduced_gdd_index)
        for disc in ("narrative", "art", "audio", "system"):
            tbl = session.step3.reduced_requirements.get(disc)  # type: ignore[arg-type]
            if tbl is None:
                raise DeliberationError("ERR_STEP5_MISSING_TABLE", f"缺少 {disc} 纯需求表。")
            atomic_write_yaml(req_dir / f"{disc}_requirements.yaml", tbl)

        # 2. 写入外部记忆切片：canon_registry.yaml、本版本 adr/*.yaml、ideas_backlog.md
        canon_doc = {
            "schema_version": "canon_registry/v1",
            "project_id": session.project_id,
            "entries": [c.model_dump(mode="json") for c in session.canon_entries],
        }
        atomic_write_yaml(mem_dir / "canon_registry.yaml", canon_doc)
        for adr, rel in zip(session.adr_entries, adr_rel_paths):
            atomic_write_yaml(staging / rel, adr.model_dump(mode="json"))
        atomic_write_text(mem_dir / "ideas_backlog.md", _render_ideas_backlog_md(session))

        # 3. 若为 Delta RFC 升版，写入 diff_summary.yaml
        diff_ref: Optional[str] = None
        if diff_summary is not None:
            diff_ref = "diff_summary.yaml"
            atomic_write_yaml(staging / diff_ref, diff_summary)

        # 4. 构造 manifest.files：仅包含本次写出的受管文件 + 本版本 session.adr_entries；
        #    绝不 glob 扫描目录吸收陈旧 ADR / 未知参考文件（staging 为全新目录）。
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
        for rel in adr_rel_paths:
            managed.append((rel, "adr", 1))

        file_entries: List[Dict[str, Any]] = []
        for rel, role, count in managed:
            file_entries.append(
                {
                    "path": rel,
                    "role": role,
                    "sha256": compute_file_sha256(staging / rel),
                    "item_count": count,
                }
            )

        canonical_sha = compute_canonical_sha256(file_entries)
        approved_at = utc_now_iso()
        mc = latest_audit.mechanical_checks
        approval_note = note or ("人工裁决，仅签署所列主观项。机械阻塞仍有效。" if override else "人类导演终审通过，四工种反向复述一致，准予交付编排层。")
        if force and out_dir.exists():
            backup = _contained_child(
                out_dir.parent,
                f"{spec_version}.superseded-{utc_now_iso().replace(':', '').replace('-', '')}-{uuid4().hex[:6]}",
                field="handoff_backup",
            )
            approval_note = (
                f"{approval_note} [FORCE 重签：旧冻结包已保留至 {backup.as_posix()}]"
            ).strip()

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
                "note": approval_note,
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
        if override:
            manifest["human_audit_override"] = {
                "approved_by": approved_by, "approved_at": approved_at, "issue_ids": ids,
                "report_sha256": report_sha256, "report": latest_audit.model_dump(mode="json"),
                "canonical_sha256": canonical_sha,
            }
            record_approval(Manifest.model_validate(manifest))
        atomic_write_json(staging / "manifest.json", manifest)

        # 原子发布：force 重签时先把旧包整体移走保留，再发布新目录
        if backup is not None:
            out_dir.rename(backup)
        staging.rename(out_dir)
        published = True
    except Exception:
        if not published and staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        if backup is not None and backup.exists() and not out_dir.exists():
            try:
                backup.rename(out_dir)
            except OSError:
                pass
        raise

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
