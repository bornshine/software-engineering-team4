from __future__ import annotations

import json
import os
from pathlib import Path
import re
from typing import Any, Dict, List, Optional
import yaml
from pydantic import ValidationError

from .contract_validator import (
    compute_canonical_sha256,
    normalize_manifest_path,
    resolve_inside,
    validate_handoff_for_execution,
    validate_manifest_integrity,
)
from .hashing import (
    TEXT_SUFFIXES,
    canonical_content_bytes,
    canonical_file_bytes,
    compute_file_sha256,
    stable_json_sha256,
)
from .schemas import (
    AdrRecord,
    ArtRequirements,
    AudioRequirements,
    AuxiliaryFileRecord,
    CanonRegistry,
    DiffSummary,
    GddIndex,
    HandoffBundle,
    Manifest,
    ManifestFileEntry,
    NarrativeRequirements,
    OrchestratorError,
    SAFE_IDENTIFIER_RE,
    SystemRequirements,
)

_MASTER_GDD_TITLE_RE = re.compile(r"^\s*#\s*《([^》\r\n]+)》")


def _read_deliberation_project_name(delib_root: Path, project_id: str) -> str:
    """Read-only JSON metadata lookup for legacy handoffs missing manifest.project_name.

    Zero imports from deliberation/: reads only <delib_root>/<project_id>/session.json.
    """
    if not SAFE_IDENTIFIER_RE.fullmatch(project_id):
        return ""
    try:
        root_resolved = delib_root.resolve()
        sess_path = (root_resolved / project_id / "session.json").resolve()
        if not sess_path.is_relative_to(root_resolved) or not sess_path.is_file():
            return ""
        raw = json.loads(sess_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return ""
        name = str(raw.get("project_name") or "").strip()
        if not name and isinstance(raw.get("boundary"), dict):
            name = str(raw["boundary"].get("project_name") or "").strip()
        return name if name and name != project_id else ""
    except Exception:
        return ""


def _extract_gdd_heading_name(markdown_text: Optional[str], project_id: str) -> str:
    if not markdown_text:
        return ""
    first_line = str(markdown_text).splitlines()[0] if str(markdown_text).splitlines() else ""
    match = _MASTER_GDD_TITLE_RE.match(first_line)
    if not match:
        return ""
    cand = match.group(1).strip()
    return cand if cand and cand != project_id else ""


def resolve_project_display_name(
    project_id: str,
    *,
    manifest: Any = None,
    handoff_dir: Optional[Path] = None,
    master_gdd_markdown: Optional[str] = None,
    base_dir: Optional[Path] = None,
) -> str:
    """Resolve human-readable display name for L2/L3 while preserving English project_id slug.

    Resolution order:
    1. manifest.project_name (or manifest.json on disk in handoff_dir)
    2. Read-only lookup of .deliberation/<project_id>/session.json (legacy projects)
    3. MASTER_GDD.md '# 《...》' heading (if different from project_id)
    4. Fallback to project_id
    """
    pid = str(project_id or "").strip()
    if not pid:
        return ""

    # 1. Explicit manifest.project_name
    if manifest is not None:
        m_name = str(
            manifest.get("project_name", "")
            if isinstance(manifest, dict)
            else getattr(manifest, "project_name", "") or ""
        ).strip()
        if m_name and m_name != pid:
            return m_name

    resolved_hdir: Optional[Path] = None
    if handoff_dir is not None:
        try:
            resolved_hdir = Path(handoff_dir).resolve()
            mpath = resolved_hdir / "manifest.json"
            if manifest is None and mpath.is_file():
                mraw = json.loads(mpath.read_text(encoding="utf-8"))
                if isinstance(mraw, dict):
                    m_name = str(mraw.get("project_name") or "").strip()
                    if m_name and m_name != pid:
                        return m_name
        except Exception:
            resolved_hdir = None

    # 2. Legacy project fallback: read-only .deliberation/<pid>/session.json
    delib_roots: List[Path] = []
    seen_roots: set[str] = set()

    def _add_delib_root(p: Path) -> None:
        try:
            rp = p.resolve()
        except Exception:
            return
        key = rp.as_posix().lower()
        if key not in seen_roots:
            seen_roots.add(key)
            delib_roots.append(rp)

    for env_key in ("SE_DELIBERATION_STATE_ROOT", "DELIBERATION_STATE_ROOT"):
        env_val = str(os.environ.get(env_key) or "").strip()
        if env_val:
            _add_delib_root(Path(env_val))
    if base_dir is not None:
        _add_delib_root(Path(base_dir) / ".deliberation")
    if resolved_hdir is not None:
        cur = resolved_hdir
        for _ in range(4):
            _add_delib_root(cur / ".deliberation")
            if cur.parent == cur:
                break
            cur = cur.parent
    _add_delib_root(Path.cwd() / ".deliberation")

    for droot in delib_roots:
        found = _read_deliberation_project_name(droot, pid)
        if found:
            return found

    # 3. MASTER_GDD.md heading
    gdd_text = master_gdd_markdown
    if gdd_text is None and resolved_hdir is not None:
        try:
            gdd_path = resolved_hdir / "MASTER_GDD.md"
            if gdd_path.is_file():
                with gdd_path.open("r", encoding="utf-8") as fh:
                    gdd_text = fh.readline()
        except Exception:
            gdd_text = None
    gdd_name = _extract_gdd_heading_name(gdd_text, pid)
    if gdd_name:
        return gdd_name

    # 4. Fallback
    return pid


def _load_yaml_file(path: Path) -> Any:
    try:
        text = path.read_text(encoding="utf-8")
        return yaml.safe_load(text)
    except Exception as exc:
        raise OrchestratorError(
            "ERR_SCHEMA_INVALID",
            f"YAML 解析失败: {path.as_posix()} ({exc})",
            {"path": path.as_posix()},
        ) from exc


def _load_json_file(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise OrchestratorError(
            "ERR_SCHEMA_INVALID",
            f"JSON 解析失败: {path.as_posix()} ({exc})",
            {"path": path.as_posix()},
        ) from exc


def _parse_model(model_cls: Any, data: Any, rel_path: str) -> Any:
    try:
        return model_cls.model_validate(data)
    except ValidationError as exc:
        raise OrchestratorError(
            "ERR_SCHEMA_INVALID",
            f"文件 {rel_path} 未通过 Schema 校验: {exc.errors()[0]['msg']}",
            {"path": rel_path, "errors": exc.errors()},
        ) from exc


def load_handoff_bundle(handoff_dir: Path, auxiliary_mode: str = "compat") -> HandoffBundle:
    """读取并解析第一层冻结交接包，物理隔离 ideas_backlog.md。"""
    root = handoff_dir.resolve()
    if not root.exists() or not root.is_dir():
        raise OrchestratorError(
            "ERR_HANDOFF_NOT_FOUND",
            f"交接包目录不存在: {handoff_dir}",
            {"path": str(handoff_dir)},
        )

    manifest_path = root / "manifest.json"
    if not manifest_path.exists():
        raise OrchestratorError(
            "ERR_SCHEMA_INVALID",
            "缺少交接包总入口 manifest.json",
            {"path": manifest_path.as_posix()},
        )
    manifest_resolved = manifest_path.resolve()
    if not manifest_resolved.is_relative_to(root):
        raise OrchestratorError(
            "ERR_PATH_TRAVERSAL",
            "manifest.json 解析后越出交接包根目录。",
            {"path": manifest_path.as_posix(), "resolved": manifest_resolved.as_posix()},
        )
    manifest = _parse_model(Manifest, _load_json_file(manifest_resolved), "manifest.json")

    # 强制完整性校验：manifest.files 必须覆盖全部必需受管文件、哈希/canonical 一致，
    # 且磁盘上不存在未列入清单的可疑文件（SUP-05；L2/L3 共用同一加载器）。
    validate_manifest_integrity(root, manifest, auxiliary_mode=auxiliary_mode)

    listed_paths = {normalize_manifest_path(entry.path) for entry in manifest.files}
    req_paths = {
        "master_gdd": "MASTER_GDD.md",
        "gdd_index": "gdd_index.yaml",
        "system": "requirements/system_requirements.yaml",
        "narrative": "requirements/narrative_requirements.yaml",
        "art": "requirements/art_requirements.yaml",
        "audio": "requirements/audio_requirements.yaml",
        "canon": "memory/canon_registry.yaml",
    }
    for rel in req_paths.values():
        if rel not in listed_paths or not resolve_inside(root, rel).exists():
            raise OrchestratorError(
                "ERR_REQUIRED_FILE_UNLISTED",
                f"交接包缺少必需文件或未列入 manifest.files: {rel}",
                {"path": rel, "role": next((r for r, p in req_paths.items() if p == rel), "required")},
            )

    master_gdd_md = resolve_inside(root, req_paths["master_gdd"]).read_text(encoding="utf-8")
    gdd_index = _parse_model(GddIndex, _load_yaml_file(resolve_inside(root, req_paths["gdd_index"])), req_paths["gdd_index"])
    sys_req = _parse_model(SystemRequirements, _load_yaml_file(resolve_inside(root, req_paths["system"])), req_paths["system"])
    nar_req = _parse_model(NarrativeRequirements, _load_yaml_file(resolve_inside(root, req_paths["narrative"])), req_paths["narrative"])
    art_req = _parse_model(ArtRequirements, _load_yaml_file(resolve_inside(root, req_paths["art"])), req_paths["art"])
    aud_req = _parse_model(AudioRequirements, _load_yaml_file(resolve_inside(root, req_paths["audio"])), req_paths["audio"])
    canon = _parse_model(CanonRegistry, _load_yaml_file(resolve_inside(root, req_paths["canon"])), req_paths["canon"])

    diff_summary: Optional[DiffSummary] = None
    if manifest.diff_summary_ref:
        diff_rel = normalize_manifest_path(manifest.diff_summary_ref)
        diff_file = resolve_inside(root, diff_rel)
        if not diff_file.exists():
            raise OrchestratorError(
                "ERR_SCHEMA_INVALID",
                f"manifest 声明了 diff_summary_ref='{diff_rel}'，但文件不存在。",
                {"path": diff_rel},
            )
        diff_summary = _parse_model(DiffSummary, _load_yaml_file(diff_file), diff_rel)

    # 扫描辅助文件：ADR 与参考图（兼容 A-10）
    # 安全约束：未列入 manifest.files 的 ADR/参考图仅记录审计信息并告警，
    # 绝不加载进入业务模型（adr_records / reference_images / raw_searchable_texts）。
    auxiliary_records: List[AuxiliaryFileRecord] = []
    adr_records: List[AdrRecord] = []
    listed_adr_texts: List[str] = []
    adr_dir = root / "memory" / "adr"
    if adr_dir.exists():
        for adr_file in sorted(adr_dir.glob("*.yaml")):
            rel = adr_file.relative_to(root).as_posix()
            in_manifest = rel in listed_paths
            file_hash = compute_file_sha256(adr_file)
            auxiliary_records.append(
                AuxiliaryFileRecord(path=rel, sha256=file_hash, listed_in_manifest=in_manifest, kind="adr")
            )
            if in_manifest:
                adr_records.append(_parse_model(AdrRecord, _load_yaml_file(adr_file), rel))
                listed_adr_texts.append(adr_file.read_text(encoding="utf-8").replace("\r\n", "\n"))

    reference_images: List[str] = []
    ref_dir = root / "references"
    if ref_dir.exists():
        for ref_file in sorted(ref_dir.iterdir()):
            if ref_file.is_file():
                rel = ref_file.relative_to(root).as_posix()
                in_manifest = rel in listed_paths
                file_hash = compute_file_sha256(ref_file)
                auxiliary_records.append(
                    AuxiliaryFileRecord(path=rel, sha256=file_hash, listed_in_manifest=in_manifest, kind="reference")
                )
                if in_manifest:
                    reference_images.append(rel)

    # 物理隔离 memory/ideas_backlog.md：只记审计哈希，不读取正文进入业务模型
    backlog_file = root / "memory" / "ideas_backlog.md"
    backlog_sha: Optional[str] = compute_file_sha256(backlog_file) if backlog_file.exists() else None

    gc_hashes = {
        "system": stable_json_sha256(sys_req.global_constraints),
        "narrative": stable_json_sha256(nar_req.global_constraints),
        "art": stable_json_sha256(art_req.global_constraints),
        "audio": stable_json_sha256(aud_req.global_constraints),
    }

    # 用于 L2 REQUIREMENT_DEFECT 逐字引用校验的原文字料池（仅来自正规需求/GDD/Canon/ADR，不含 backlog）
    searchable: List[str] = [master_gdd_md]
    for fpath in [
        req_paths["gdd_index"],
        req_paths["system"],
        req_paths["narrative"],
        req_paths["art"],
        req_paths["audio"],
        req_paths["canon"],
    ]:
        searchable.append((root / fpath).read_text(encoding="utf-8").replace("\r\n", "\n"))
    searchable.extend(listed_adr_texts)

    return HandoffBundle(
        source_dir=root.as_posix(),
        manifest=manifest,
        master_gdd_markdown=master_gdd_md,
        gdd_index=gdd_index,
        system_requirements=sys_req,
        narrative_requirements=nar_req,
        art_requirements=art_req,
        audio_requirements=aud_req,
        canon_registry=canon,
        adr_records=adr_records,
        reference_images=reference_images,
        diff_summary=diff_summary,
        auxiliary_files=auxiliary_records,
        backlog_audit_sha256=backlog_sha,
        global_constraints_hashes=gc_hashes,
        raw_searchable_texts=searchable,
    )
