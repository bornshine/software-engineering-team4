"""Shared frozen-handoff integrity validation reusable by L2 (orchestrator) and L3 (execution plane).

设计目标（SUP-05）：
- manifest.files 必须覆盖全部契约必需受管文件，且逐文件 sha256 与包级 canonical_sha256 一致；
- 拒绝重复/越界/非法路径的 manifest 条目；
- 拒绝磁盘上未列入 manifest 的可疑文件（仅允许 ideas_backlog.md 与 memory/adr、references 辅助区）；
- 提供 L3 可直接复用的 ``validate_handoff_for_execution``（在加载基础上追加签字/拦截器/档位校验）。

本模块只依赖 se_contracts.hashing / se_contracts.schemas，避免与 orchestrator 层形成循环依赖。
"""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from .hashing import compute_file_sha256
from .schemas import (
    HandoffBundle,
    InterceptorsPassed,
    Manifest,
    ManifestFileEntry,
    OrchestratorError,
)

logger = logging.getLogger(__name__)

ALLOWED_CONTRACT_VERSIONS = {
    "layer1-handoff/v1.0",
    "layer1-handoff/v1.1",
    "layer1-handoff/v1.2",
}
ALLOWED_SCOPE_TIERS = {"micro_2d", "indie_stylized_2d", "indie_light_25d"}

# Step 4B 主观体验体检项：非确定性机械拦截器；仅当人类导演已 APPROVED 签批且
# 全部确定性机械拦截器均为 True 时，允许作为人工 waived 项加载。
SUBJECTIVE_4B_EXPERIENCE_KEYS = frozenset(
    {
        "pacing_and_cognitive_load_audit",
        "understanding_echo_aligned",
        "feasibility_cold_reader_audit",
    }
)

# 契约要求的必需受管文件（相对交接包根目录的 POSIX 路径 -> 期望 role 提示）
REQUIRED_HANDOFF_FILES: Dict[str, str] = {
    "MASTER_GDD.md": "master_gdd",
    "gdd_index.yaml": "gdd_index",
    "requirements/system_requirements.yaml": "system_requirements",
    "requirements/narrative_requirements.yaml": "narrative_requirements",
    "requirements/art_requirements.yaml": "art_requirements",
    "requirements/audio_requirements.yaml": "audio_requirements",
    "memory/canon_registry.yaml": "canon_registry",
}

MANIFEST_FILENAME = "manifest.json"
BACKLOG_REL_PATH = "memory/ideas_backlog.md"


def compute_canonical_sha256(entries: List[ManifestFileEntry]) -> str:
    """按 §4.2 规则对规范化排序的受管文件哈希再次计算包级摘要。"""
    lines = sorted(f"{e.path.replace(chr(92), '/')}:{e.sha256}" for e in entries)
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


def normalize_manifest_path(raw: str) -> str:
    """校验并规范化交接包内相对路径，拒绝穿越/盘符/绝对路径/控制字符。"""
    if not isinstance(raw, str) or not raw:
        raise OrchestratorError(
            "ERR_PATH_TRAVERSAL",
            "交接包内文件路径不能为空。",
            {"path": raw},
        )
    if "\\" in raw or ":" in raw or raw.startswith("/"):
        raise OrchestratorError(
            "ERR_PATH_TRAVERSAL",
            f"交接包内文件路径必须为相对 POSIX 路径（禁止反斜杠/盘符/绝对路径）: {raw}",
            {"path": raw},
        )
    if any(ord(ch) < 32 for ch in raw):
        raise OrchestratorError(
            "ERR_PATH_TRAVERSAL",
            f"交接包内文件路径禁止包含控制字符: {raw!r}",
            {"path": raw},
        )
    parts = raw.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise OrchestratorError(
            "ERR_PATH_TRAVERSAL",
            f"交接包内文件路径包含非法片段（空段/'.'/'..'）: {raw}",
            {"path": raw},
        )
    return raw


def resolve_inside(root: Path, rel: str) -> Path:
    """把相对路径解析到 root 内，resolve() 后仍须位于 root 之下（防 symlink 越界）。"""
    root_resolved = root.resolve()
    normalized = normalize_manifest_path(rel)
    candidate = (root_resolved / normalized).resolve()
    if candidate == root_resolved or not candidate.is_relative_to(root_resolved):
        raise OrchestratorError(
            "ERR_PATH_TRAVERSAL",
            f"路径解析后越出交接包根目录: {rel}",
            {"path": rel, "root": root_resolved.as_posix(), "resolved": candidate.as_posix()},
        )
    return candidate


def _is_allowed_unlisted_auxiliary(rel: str) -> bool:
    if rel == BACKLOG_REL_PATH:
        return True
    if rel.startswith("memory/adr/") and rel.endswith((".yaml", ".yml")):
        return True
    if rel.startswith("references/"):
        return True
    return False


def validate_manifest_integrity(
    root: Path,
    manifest: Manifest,
    *,
    auxiliary_mode: str = "compat",
    warnings: Optional[List[str]] = None,
) -> List[str]:
    """强制校验 manifest.files 覆盖必需文件 + 逐文件哈希 + canonical + 可疑未列文件。

    返回 warnings 列表（未列入 manifest 但属于允许辅助区的文件会记录告警；
    真正可疑的未列文件直接抛 ERR_UNLISTED_HANDOFF_FILE 拒绝）。
    """
    root_resolved = root.resolve()
    if not root_resolved.exists() or not root_resolved.is_dir():
        raise OrchestratorError(
            "ERR_HANDOFF_NOT_FOUND",
            f"交接包目录不存在: {root}",
            {"path": str(root)},
        )
    warn_list: List[str] = warnings if warnings is not None else []

    listed_paths: Set[str] = set()
    normalized_entries: List[tuple[str, ManifestFileEntry]] = []
    for entry in manifest.files:
        rel = normalize_manifest_path(entry.path)
        if rel in listed_paths:
            raise OrchestratorError(
                "ERR_MANIFEST_DUPLICATE_ENTRY",
                f"manifest.files 存在重复条目: {rel}",
                {"path": rel},
            )
        listed_paths.add(rel)
        normalized_entries.append((rel, entry))

    # 1. 必需受管文件必须全部出现在 manifest.files 中
    for rel, role in REQUIRED_HANDOFF_FILES.items():
        if rel not in listed_paths:
            raise OrchestratorError(
                "ERR_REQUIRED_FILE_UNLISTED",
                f"必需受管文件 {rel} ({role}) 未列入 manifest.files，拒绝加载未受完整性保护的必需文件。",
                {"path": rel, "role": role},
            )

    # 2. diff_summary_ref 若声明则必须列入 manifest.files
    if manifest.diff_summary_ref:
        diff_rel = normalize_manifest_path(manifest.diff_summary_ref)
        if diff_rel not in listed_paths:
            raise OrchestratorError(
                "ERR_REQUIRED_FILE_UNLISTED",
                f"manifest 声明了 diff_summary_ref='{diff_rel}'，但该文件未列入 manifest.files。",
                {"path": diff_rel, "role": "diff_summary"},
            )

    # 3. 逐文件存在性与 sha256 校验（含 containment）
    for rel, entry in normalized_entries:
        fpath = resolve_inside(root_resolved, rel)
        if not fpath.exists() or not fpath.is_file():
            raise OrchestratorError(
                "ERR_FILE_HASH_MISMATCH",
                f"受管文件缺失或路径越界: {rel}",
                {"path": rel},
            )
        actual_sha = compute_file_sha256(fpath)
        if actual_sha != entry.sha256:
            raise OrchestratorError(
                "ERR_FILE_HASH_MISMATCH",
                f"受管文件 {rel} 哈希校验不通过。",
                {"path": rel, "expected": entry.sha256, "actual": actual_sha},
            )

    # 4. 包级 canonical_sha256
    actual_canonical = compute_canonical_sha256(manifest.files)
    if actual_canonical != manifest.canonical_sha256:
        raise OrchestratorError(
            "ERR_CANONICAL_HASH_MISMATCH",
            "交接包级 canonical_sha256 校验失败（包内容与清单不一致）。",
            {"expected": manifest.canonical_sha256, "actual": actual_canonical},
        )

    # 5. 扫描磁盘上未列入 manifest 的文件：
    #    - memory/ideas_backlog.md：物理隔离，仅记审计哈希；
    #    - memory/adr/*.yaml 与 references/*：兼容辅助区，记录告警（compat 也不进入业务模型）；
    #    - 其他任何未列文件一律视为可疑注入并拒绝。
    for p in sorted(root_resolved.rglob("*")):
        if not p.is_file():
            continue
        if not p.resolve().is_relative_to(root_resolved):
            raise OrchestratorError(
                "ERR_PATH_TRAVERSAL",
                f"交接包内存在指向根目录之外的符号链接: {p.name}",
                {"path": p.relative_to(root_resolved).as_posix()},
            )
        rel = p.relative_to(root_resolved).as_posix()
        if rel == MANIFEST_FILENAME or rel in listed_paths:
            continue
        if _is_allowed_unlisted_auxiliary(rel):
            if rel != BACKLOG_REL_PATH:
                warn_list.append(
                    f"WARN_UNLISTED_AUXILIARY_DISK_FILE: 辅助文件 {rel} 未列入 manifest.files，"
                    f"已忽略（不进入业务模型），sha256:{compute_file_sha256(p)[:12]}。"
                )
            continue
        raise OrchestratorError(
            "ERR_UNLISTED_HANDOFF_FILE",
            f"交接包存在未列入 manifest.files 的可疑文件: {rel}",
            {"path": rel},
        )

    return warn_list


def verified_symbol_waivers(bundle: HandoffBundle):
    """仅接受被交接摘要覆盖、与当前缺口逐项一致的签批清单。"""
    import json
    import re

    m = bundle.manifest
    sig = m.approval_signature
    if m.interceptors_passed.cross_table_state_event_closed or "[WAIVE_STEP4_SYMBOLS]" not in sig.note:
        return set()
    path = Path(bundle.source_dir) / "step4_waivers.json"
    entry = next((f for f in m.files if f.path == path.name and f.role == "step4_waivers"), None)
    if not entry or not path.is_file() or path.is_symlink() or compute_file_sha256(path) != entry.sha256:
        return set()
    expected = set()
    for kind, prefix, declarations, refs in (
        ("STATE", "ST_", "exposed_state_ids", "linked_state_ids"),
        ("EVENT", "EVT_", "emitted_event_ids", "trigger_event_ids"),
    ):
        known = {v.id for sys in bundle.system_requirements.stage_deliverables
                 for v in getattr(sys, declarations)}
        for table in (bundle.art_requirements, bundle.audio_requirements, bundle.narrative_requirements):
            for item in table.stage_deliverables:
                for symbol in getattr(item, refs, []) or []:
                    if symbol not in known:
                        if not re.fullmatch(prefix + r"[A-Z0-9][A-Za-z0-9_]*", symbol):
                            return set()
                        expected.add(("UNDECLARED_" + kind + "_REF", symbol))
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return set()
    if data == {"approved_by": sig.approved_by, "symbols": [list(x) for x in sorted(expected)]}:
        return expected
    return set()


def evaluate_interceptors_passed(
    ic: InterceptorsPassed, *, waived: bool = False
) -> Tuple[List[str], List[str]]:
    """拆分拦截器结果：返回 (未通过的确定性机械拦截器键, 人类签批豁免的 4B 主观项键)。

    所有键名不在 ``SUBJECTIVE_4B_EXPERIENCE_KEYS`` 内的非 None 拦截器都视为
    确定性机械门禁，必须严格为 True（符号豁免仅作用于
    ``cross_table_state_event_closed``）。4B 主观体验项为 False 时归入
    ``waived_subjective``，由调用方在已确认 APPROVED 签批后放行并记录日志。
    """
    failed_mechanical: List[str] = []
    waived_subjective: List[str] = []
    for key, value in ic.model_dump().items():
        if value is None:
            continue
        if key in SUBJECTIVE_4B_EXPERIENCE_KEYS:
            if value is False:
                waived_subjective.append(key)
            continue
        if key == "cross_table_state_event_closed" and waived and value is False:
            continue
        if value is not True:
            failed_mechanical.append(key)
    return failed_mechanical, waived_subjective


def subjective_4b_waiver_message(keys: List[str], approved_by: str) -> str:
    return (
        "INFO_ITEM40_4B_HUMAN_WAIVER: 人类导演终审签批（approved_by="
        f"{approved_by}）豁免 Step 4B 主观体验体检项: {', '.join(sorted(keys))}；"
        "全部确定性机械拦截器均通过。"
    )


def _check_signature_and_interceptors(manifest: Manifest, *, waived=False) -> List[str]:
    warnings: List[str] = []
    if manifest.contract_version not in ALLOWED_CONTRACT_VERSIONS:
        raise OrchestratorError(
            "ERR_CONTRACT_VERSION_UNSUPPORTED",
            f"不支持的契约版本: {manifest.contract_version}",
            {"contract_version": manifest.contract_version},
        )
    sig = manifest.approval_signature
    if sig.status != "APPROVED" or not sig.approved_by.strip() or not sig.approved_at.strip():
        raise OrchestratorError(
            "ERR_HANDOFF_NOT_APPROVED",
            "交接包未获得人类导演 APPROVED 有效签字。",
            {"approval_signature": sig.model_dump()},
        )
    ic = manifest.interceptors_passed
    failed_mechanical, waived_subjective = evaluate_interceptors_passed(
        ic, waived=bool(waived)
    )
    if failed_mechanical:
        raise OrchestratorError(
            "ERR_UPSTREAM_INTERCEPTOR_FAILED",
            "上游 Stage 3 确定性拦截器或终审未全通过。",
            {
                "interceptors_passed": ic.model_dump(),
                "failed_mechanical_interceptors": failed_mechanical,
            },
        )
    if waived_subjective:
        warnings.append(
            subjective_4b_waiver_message(waived_subjective, sig.approved_by)
        )
    if manifest.scope_tier not in ALLOWED_SCOPE_TIERS:
        raise OrchestratorError(
            "ERR_SCOPE_TIER_FORBIDDEN",
            f"禁止的体量档位 {manifest.scope_tier}，仅允许 {sorted(ALLOWED_SCOPE_TIERS)}。",
            {"scope_tier": manifest.scope_tier},
        )
    return warnings


def validate_handoff_for_execution(
    handoff_dir: Path,
    *,
    auxiliary_mode: str = "compat",
) -> HandoffBundle:
    """L3 独立执行进程可复用的交接包完整性/签字/拦截器统一校验入口。

    用法（L3 ``StandaloneExecutionRuntime.load_handoff``）::

        from se_contracts.contract_validator import validate_handoff_for_execution
        bundle = validate_handoff_for_execution(
            handoff_dir.resolve(),
            auxiliary_mode=str(config.get("ingest", {}).get("auxiliary_files", "compat")),
        )

    - 默认 compat：未列入 manifest 的 ADR/参考文件仅审计告警且不进入业务模型（与现有夹具兼容）；
      传入 ``auxiliary_mode="strict"`` 时未列入 manifest 的辅助文件直接拒绝（ERR_UNHASHED_AUXILIARY_FILE）；
    - 内部仍会强制 manifest 覆盖必需文件 + 逐文件哈希 + canonical + 可疑未列文件检查。
    """
    from .handoff import load_handoff_bundle  # 延迟导入，避免与 handoff.py 循环依赖

    bundle = load_handoff_bundle(handoff_dir, auxiliary_mode=auxiliary_mode)
    manifest = bundle.manifest
    waiver_warnings = _check_signature_and_interceptors(
        manifest, waived=bool(verified_symbol_waivers(bundle))
    )
    validate_manifest_integrity(Path(bundle.source_dir), manifest, auxiliary_mode=auxiliary_mode)
    for msg in waiver_warnings:
        logger.warning(msg)
    if auxiliary_mode == "strict":
        for aux in bundle.auxiliary_files:
            if not aux.listed_in_manifest:
                raise OrchestratorError(
                    "ERR_UNHASHED_AUXILIARY_FILE",
                    f"严格模式下拒绝未列入 manifest.files 的辅助文件: {aux.path}",
                    {"path": aux.path, "kind": aux.kind},
                )
    return bundle
