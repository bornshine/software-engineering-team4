from __future__ import annotations

import asyncio
import contextlib
import concurrent.futures
import fnmatch
import hashlib
import inspect
import json
import logging
import os
import re
import shutil
import struct
import subprocess
import threading
import time
import uuid
import wave
import xml.etree.ElementTree as ET
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from app.config import Settings
from app.db import Database, utc_now_iso
from app.errors import WorkbenchError
from app.events import EventBus
from app.models.engine import BuildVerifyResult, PreviewInfo
from app.models.governance import (
    CandidateCheckRequest,
    HumanDecision,
    RecoveryActionRequest,
    RecoveryInfo,
    TaskCandidateResponse,
)
from app.models.l2 import L2State, TaskGraphNode, WaveTaskPackage
from app.models.l3 import (
    ArtifactEntry,
    CandidateCheckResponse,
    FinalVerificationReport,
    IndependentQAResult,
    L3ArtifactContentResponse,
    L3ArtifactListResponse,
    L3GateReleaseRequest,
    L3ManualReviewRequest,
    L3RerunGroupRequest,
    L3RollbackTaskRequest,
    L3RunWaveRequest,
    L3State,
    L3Transaction,
    MechanicalCheckItem,
    MergeAndVerifyReceipt,
    SeamCheckResult,
    TaskExecutionRecord,
    VerdictTruth,
)
from app.plugins.svg_asset import WavSynthAssetProvider
from app.services.audio_acceptance import frozen_audio_rules, measure_wav, verify_audio_rules
from app.services.audio_contract import (
    effective_audio_contract,
    format_audio_contract_for_prompt,
)
from app.services.governance import project_budget_blocked
from app.services.interaction_copy import (
    COPY_KEY,
    COPY_READ_INSTRUCTIONS,
    find_asset_reads,
    find_copy_reads,
    frozen_replacement_hint,
)
from app.services.locks import LockManager
from app.services.projects import ProjectService, safe_rmtree
from app.services.rework_checkpoint import retain_failed_candidate, restore_failed_candidate
from app.services.runtime_acceptance import (
    RUNTIME_ACCEPTANCE_ENTRY_CHECK,
    frozen_runtime_scenarios,
    plan_wave_replay,
    runtime_assertion_ids,
    runtime_scenario_has_invalid_expectation,
    runtime_scenario_prompt,
)
from app.services.task_context import build_task_minimal_context

logger = logging.getLogger(__name__)

# Ignore transient engine/runtime cache directories on sandbox copy, merge, and artifact listing.
IGNORE_CACHE_DIRS: frozenset[str] = frozenset(
    {".godot", "node_modules", "__pycache__", ".git", ".pytest_cache"}
)

SAME_ERROR_BREAKER_THRESHOLD = 2
MAX_REWORK_ATTEMPTS = 3
MAX_PROGRESS_REWORK_ATTEMPTS = 8
WAV_SAMPLE_RATE = 22050


class _MergeRejected(Exception):
    """Deterministic pre-commit rejection; the live workspace has not changed."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message

# Default platform-managed paths if an engine plugin does not override platform_managed_paths().
DEFAULT_PLATFORM_MANAGED_PATHS: dict[str, list[str]] = {
    "html5_web": [
        "index.html",
        "styles.css",
        "asset_manifest.json",
        "runtime/asset_loader.js",
        "runtime/engine_loop.js",
    ],
    "godot4": [
        "project.godot",
        "asset_manifest.json",
        "scenes/main.tscn",
        "scripts/asset_loader.gd",
        "scripts/font_setup.gd",
    ],
}

SVG_PRIMITIVE_TAGS: frozenset[str] = frozenset(
    {"path", "circle", "ellipse", "rect", "polygon", "polyline", "line", "text"}
)


# ---------------------------------------------------------------------------
# Structured LLM response schemas for real execution mode
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ArtifactUnit:
    """契约驱动的最小交付单元：必须存在且可核对的产物项（资产、条目、导出等）。

    unit_id 是跨工种对账用的逻辑 ID；target_path 是承载它的唯一规范宿主文件。
    模型调用 schema 若一次只能返回一个宿主文件，同一 target_path 的单元共享一次调用。
    """

    unit_id: str
    target_path: str
    label: str = ""


@dataclass(frozen=True)
class ArtifactGroup:
    """同一规范宿主文件上的全部必交单元；一个组对应一次最小生成。"""

    target_path: str
    units: tuple[ArtifactUnit, ...]


def plan_artifact_groups(units: Iterable[ArtifactUnit]) -> list[ArtifactGroup]:
    """把契约要求的交付单元按规范宿主文件分组（保序、去重）。

    通用范式第 1 步：从机器可读契约推导“必须产出什么”，而不是从模型返回
    推导“产出了什么”。缺少规范路径的单元不进入分组，由调用方走既有兜底逻辑。
    """
    order: list[str] = []
    buckets: dict[str, list[ArtifactUnit]] = {}
    for unit in units:
        target = unit.target_path.strip()
        if not target:
            continue
        if target not in buckets:
            buckets[target] = []
            order.append(target)
        buckets[target].append(unit)
    return [ArtifactGroup(target_path=target, units=tuple(buckets[target])) for target in order]


def artifact_group_satisfied(
    group: ArtifactGroup,
    *,
    registered_paths: Mapping[str, str],
    file_exists: Callable[[str], bool],
) -> bool:
    """覆盖对账：组内每个单元都登记在规范路径且宿主文件真实存在才算覆盖。

    不采信模型“我已经完成”的声明，也不以截图/摘要代替实物。
    """
    for unit in group.units:
        if registered_paths.get(unit.unit_id) != unit.target_path:
            return False
        if not file_exists(unit.target_path):
            return False
    return True


async def run_artifact_coverage(
    groups: Sequence[ArtifactGroup],
    *,
    is_satisfied: Callable[[ArtifactGroup], bool],
    generate: Callable[[ArtifactGroup], Awaitable[None]],
    max_rounds: int = 1,
) -> list[ArtifactGroup]:
    """只生成尚未覆盖的规范产物组，并在每轮后重新对账。

    通用范式第 2~4 步：按组扇出 → 落盘后按契约复核 → 下一轮只补仍缺的组。
    返回最终仍未覆盖的组，由调用方的返工/阻断机制显式处理，绝不静默成功。
    该函数不依赖具体项目、工种或文件格式，调用方只需提供分组、覆盖判定与单组生成。
    """
    for _ in range(max(1, max_rounds)):
        pending = [group for group in groups if not is_satisfied(group)]
        if not pending:
            break
        for group in pending:
            await generate(group)
    return [group for group in groups if not is_satisfied(group)]


class GeneratedCodeOutput(BaseModel):
    file_path: str = Field(..., min_length=1)
    code: str = Field(..., min_length=1)
    summary: str = ""
    exports: list[str] = Field(default_factory=list)


class GeneratedSvgOutput(BaseModel):
    asset_id: str = Field(..., min_length=1)
    file_path: str = Field(..., min_length=1)
    svg_markup: str = Field(..., min_length=1)
    label: str = ""


class GeneratedNarrativeContent(BaseModel):
    file_path: str = Field(..., min_length=1)
    title: str = ""
    characters: list[dict[str, Any]] = Field(default_factory=list)
    briefings: list[str] = Field(default_factory=list)
    hud_hints: dict[str, str] = Field(default_factory=dict)
    ending_copy: dict[str, str] = Field(default_factory=dict)


class GeneratedNarrativeOutput(GeneratedNarrativeContent):
    interaction_copy: dict[str, str] = Field(default_factory=dict)


class CodeEdit(BaseModel):
    before: str = Field(min_length=1)
    after: str


class GeneratedCodePatch(BaseModel):
    edits: list[CodeEdit] = Field(min_length=1, max_length=16)

    def apply(self, source: str) -> str:
        result = source
        for index, edit in enumerate(self.edits, 1):
            if not edit.before.strip() or result.count(edit.before) != 1:
                raise ValueError(f"第 {index} 处修改的原文必须在候选中唯一匹配")
            if edit.before.strip() == result.strip() and len(result.splitlines()) > 4:
                raise ValueError("返工需保留未涉及代码，修改范围不得覆盖整份模块")
            result = result.replace(edit.before, edit.after, 1)
        if result == source:
            raise ValueError("补丁没有改变候选代码")
        return result


class QADefectItem(BaseModel):
    file: str = ""
    requirement_id: str = ""
    severity: str = "error"
    evidence: str = ""
    code_excerpt: str = ""
    runtime_check_id: str = ""
    evidence_kind: str = ""


class QAReviewOutput(BaseModel):
    passed: bool
    summary: str
    # Structured defects are preferred; plain strings are still tolerated so
    # legacy prompts/providers keep working.
    defects: list[QADefectItem | str] = Field(default_factory=list)
    spec_defect_suspected: bool = False


def _normalize_qa_defects(
    defects: list[Any] | None,
) -> tuple[list[str], list[dict[str, str]]]:
    """Tolerantly normalize QA defects into (texts, structured_items)."""
    texts: list[str] = []
    items: list[dict[str, str]] = []
    for raw in list(defects or []):
        if isinstance(raw, str):
            text = raw.strip()
            if not text:
                continue
            texts.append(text)
            items.append({
                "file": "",
                "requirement_id": "",
                "severity": "error",
                "evidence": text,
                "text": text,
            })
            continue
        if isinstance(raw, QADefectItem):
            data = raw.model_dump()
        elif isinstance(raw, dict):
            data = raw
        else:
            text = str(raw).strip()
            if text:
                texts.append(text)
                items.append({
                    "file": "",
                    "requirement_id": "",
                    "severity": "error",
                    "evidence": text,
                    "text": text,
                })
            continue
        file_rel = str(data.get("file") or "").strip()
        req_id = str(data.get("requirement_id") or "").strip()
        severity = str(data.get("severity") or "error").strip() or "error"
        evidence = str(
            data.get("evidence") or data.get("text") or data.get("summary") or ""
        ).strip()
        if not evidence and not file_rel:
            continue
        text = evidence or "；".join(part for part in (file_rel, req_id) if part)
        texts.append(text)
        items.append({
            "file": file_rel,
            "requirement_id": req_id,
            "severity": severity,
            "evidence": evidence,
            "text": text,
            "code_excerpt": str(data.get("code_excerpt") or ""),
            "runtime_check_id": str(data.get("runtime_check_id") or "").strip(),
            "evidence_kind": str(data.get("evidence_kind") or "").strip().lower(),
        })
    return texts, items


# ---------------------------------------------------------------------------
# Deterministic utility helpers (0-Token)
# ---------------------------------------------------------------------------


def _normalize_rel_posix(path: str) -> str:
    norm = path.replace("\\", "/").strip()
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.lstrip("/")
    return norm


def _narrative_audio_ids(payload: Any) -> set[str]:
    reference_fields = {"audio_id", "audio_ids", "sound_id", "sound_ids", "sfx_id", "sfx_ids"}
    cue_fields = {"audio", "sounds", "sfx", "bgm", "voice"}

    def visit(value: Any, reference: bool = False, cue: bool = False) -> Iterable[str]:
        if isinstance(value, dict):
            for key, nested in value.items():
                name = key.lower()
                yield from visit(nested, name in reference_fields or cue and name == "asset_id", name in cue_fields)
        elif isinstance(value, list):
            for nested in value:
                yield from visit(nested, reference, cue)
        elif (reference or cue) and isinstance(value, str) and re.fullmatch(r"[\w.-]+", value):
            yield value

    return set(visit(payload))


def _is_safe_rel_path(rel_path: str) -> bool:
    norm = _normalize_rel_posix(rel_path)
    if not norm or norm.startswith("/") or ":" in norm.split("/")[0]:
        return False
    parts = norm.split("/")
    return all(part not in ("", ".", "..") for part in parts)


def _should_ignore_rel(rel_parts: tuple[str, ...]) -> bool:
    return any(part in IGNORE_CACHE_DIRS for part in rel_parts)


def is_path_allowed(rel_path: str, allowed_patterns: list[str]) -> bool:
    norm = _normalize_rel_posix(rel_path)
    if not _is_safe_rel_path(norm):
        return False
    for raw in allowed_patterns:
        pat = _normalize_rel_posix(raw)
        if not pat:
            continue
        if pat.endswith("/**"):
            prefix = pat[:-3].rstrip("/")
            if norm == prefix or norm.startswith(prefix + "/"):
                return True
        elif pat.endswith("/"):
            if norm.startswith(pat):
                return True
        elif fnmatch.fnmatch(norm, pat) or norm == pat:
            return True
    return False


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def snapshot_tree_hashes(root: Path) -> dict[str, str]:
    hashes: dict[str, str] = {}
    if not root.exists():
        return hashes
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        if _should_ignore_rel(rel.parts):
            continue
        hashes[rel.as_posix()] = _sha256_file(path)
    return hashes


def copy_workspace_to_sandbox(src: Path, dst: Path) -> None:
    dst.mkdir(parents=True, exist_ok=True)
    if not src.exists():
        return
    for path in src.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(src)
        if _should_ignore_rel(rel.parts):
            continue
        target = dst / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)


def atomic_write_bytes(dst: Path, content: bytes) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.parent / f".{dst.name}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        tmp.write_bytes(content)
        os.replace(tmp, dst)
    except Exception:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        raise


def atomic_write_text(dst: Path, content: str) -> None:
    atomic_write_bytes(dst, content.encode("utf-8"))


def atomic_copy_file(src: Path, dst: Path) -> None:
    atomic_write_bytes(dst, src.read_bytes())


def compute_workspace_fingerprint(root: Path) -> str:
    """Stable content digest of every tracked regular file in a workspace."""
    digest = hashlib.sha256()
    for rel_path, file_hash in sorted(snapshot_tree_hashes(root).items()):
        digest.update(rel_path.encode("utf-8"))
        digest.update(b"\x00")
        digest.update(file_hash.encode("ascii"))
        digest.update(b"\n")
    return digest.hexdigest()


def merge_asset_manifest_data(
    existing: dict[str, Any] | None,
    incoming: dict[str, Any] | None,
    *,
    reject_conflicts: bool = False,
    shared_svg_assets: dict[str, set[str]] | None = None,
) -> dict[str, Any]:
    """Key-level incremental merge of asset_manifest.json.

    Existing assets are never overwritten silently. When ``reject_conflicts``
    is enabled (used by the L3 commit path), reusing an asset id with different
    content or sharing a path outside a declared SVG composition raises a conflict.
    """
    base: dict[str, Any] = dict(existing) if isinstance(existing, dict) else {"version": "1.0", "assets": {}}
    base_assets = base.get("assets")
    if not isinstance(base_assets, dict):
        base_assets = {}
    else:
        base_assets = dict(base_assets)
    conflicts: list[str] = []
    existing_path_owners: dict[str, set[str]] = {}
    for existing_id, existing_entry in base_assets.items():
        if isinstance(existing_entry, dict) and existing_entry.get("path"):
            path = _normalize_rel_posix(str(existing_entry["path"]))
            existing_path_owners.setdefault(path, set()).add(str(existing_id))

    if isinstance(incoming, dict):
        inc_assets = incoming.get("assets")
        if isinstance(inc_assets, dict):
            for asset_id, entry in inc_assets.items():
                if asset_id and isinstance(entry, dict):
                    key = str(asset_id)
                    normalized_entry = dict(entry)
                    if key in base_assets and isinstance(base_assets[key], dict):
                        if base_assets[key] == normalized_entry:
                            continue
                        conflicts.append(
                            f"资产 {key} 已存在且内容不同，拒绝覆盖（既有 {base_assets[key].get('path', '?')} → 新 {normalized_entry.get('path', '?')}）"
                        )
                        continue
                    elif key in base_assets:
                        conflicts.append(f"资产 {key} 已存在且旧条目格式异常，拒绝覆盖")
                        continue
                    new_path = normalized_entry.get("path")
                    if new_path:
                        norm_path = _normalize_rel_posix(str(new_path))
                        if not _is_safe_rel_path(norm_path):
                            conflicts.append(f"资产 {key} 指向非法路径: {new_path}")
                        owners = existing_path_owners.setdefault(norm_path, set())
                        approved = (shared_svg_assets or {}).get(norm_path, set())
                        share_allowed = normalized_entry.get("kind") == "svg" and (
                            owners | {key}
                        ).issubset(approved) and all(base_assets[owner].get("kind") == "svg" for owner in owners)
                        if owners - {key} and not share_allowed:
                            conflicts.append(
                                f"资产路径冲突: {norm_path} 已归属 {', '.join(sorted(owners))}，禁止再登记给 {key}"
                            )
                        owners.add(key)
                    base_assets[key] = normalized_entry
        for key, value in incoming.items():
            if key == "assets":
                continue
            if key not in base or base[key] in ("", None):
                base[key] = value
    if conflicts and reject_conflicts:
        raise ValueError("；".join(conflicts))
    base["assets"] = base_assets
    base.setdefault("version", "1.0")
    return base


def read_json_safe(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def update_manifest_entry(
    manifest_path: Path,
    asset_id: str,
    rel_path: str,
    kind: str,
    label: str = "",
) -> None:
    existing = read_json_safe(manifest_path)
    merged = merge_asset_manifest_data(
        existing,
        {
            "version": "1.0",
            "assets": {
                asset_id: {
                    "asset_id": asset_id,
                    "path": _normalize_rel_posix(rel_path),
                    "kind": kind,
                    "label": label or asset_id,
                }
            },
        },
    )
    atomic_write_text(manifest_path, json.dumps(merged, ensure_ascii=False, indent=2) + "\n")


def _synthesize_asset_wav(asset_id: str) -> bytes:
    tokens = set(re.findall(r"[a-z0-9]+", asset_id.lower()))
    profiles = (
        ({"ambient", "ambience", "bgm", "wind"}, "ambient", 2.0, 125.0, 0.27),
        ({"win", "victory"}, "victory", 0.55, 430.0, 0.76),
        ({"lose", "defeat", "death"}, "defeat", 0.45, 180.0, 0.72),
        ({"alarm", "warning", "loop", "beam"}, "shield", 0.75, 265.0, 0.55),
        ({"shot", "shoot", "fire", "launch"}, "shoot", 0.14, 750.0, 0.76),
        ({"hit", "hurt", "damage", "impact"}, "hit", 0.21, 240.0, 0.80),
        ({"jump", "climb", "step", "dash"}, "jump", 0.17, 310.0, 0.62),
        ({"collect", "pickup", "coin", "upgrade"}, "coin", 0.28, 530.0, 0.67),
    )
    _, preset, duration, pitch, gain = next(
        (profile for profile in profiles if tokens & profile[0]),
        (set(), "click", 0.12, 590.0, 0.62),
    )
    seed = hashlib.sha256(asset_id.encode("utf-8")).digest()
    return WavSynthAssetProvider.synthesize_wav_bytes(
        preset,
        duration_sec=duration * (0.9 + seed[0] / 1275),
        freq_hz=pitch * (0.82 + seed[1] / 710),
        gain=gain,
    )


def compute_error_fingerprint(
    mechanical_checks: list[MechanicalCheckItem],
    qa_result: IndependentQAResult | None = None,
) -> str:
    """Compute a stable SHA-256 fingerprint for repeated-error circuit breaking."""
    parts: list[str] = []
    for chk in mechanical_checks:
        if not chk.passed:
            if chk.name.startswith("runtime_scenario:"):
                parts.append(f"mech:{chk.name}")
                continue
            norm_detail = re.sub(r"\s+", " ", chk.detail.strip().lower())
            norm_detail = re.sub(r"run_[a-z0-9]+", "<run>", norm_detail)
            norm_detail = re.sub(r"[a-z]:[/\\][^\s\"']+", "<path>", norm_detail)
            parts.append(f"mech:{chk.name}:{norm_detail}")
    if qa_result is not None and not qa_result.passed:
        if qa_result.defects:
            for defect in qa_result.defects:
                norm_d = re.sub(r"\s+", " ", defect.strip().lower())
                parts.append(f"qa:{norm_d}")
        else:
            norm_s = re.sub(r"\s+", " ", qa_result.summary.strip().lower())
            parts.append(f"qa:{norm_s}")
    if not parts:
        return ""
    canonical = "|".join(sorted(parts))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def compute_preview_key(workspace: Path) -> str:
    """Deterministic hash key across workspace files (excluding engine caches)."""
    hashes = snapshot_tree_hashes(workspace)
    payload = "\n".join(f"{k}:{v}" for k, v in sorted(hashes.items()))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def classify_artifact_kind(rel_path: str) -> str:
    lower = rel_path.lower()
    if lower.endswith(".svg"):
        return "svg"
    if lower.endswith(".wav") or lower.endswith(".ogg") or lower.endswith(".mp3"):
        return "wav"
    if lower.endswith(".json"):
        return "json"
    if lower.endswith(".html") or lower.endswith(".htm"):
        return "html"
    if lower.endswith((".js", ".ts", ".gd", ".css", ".py", ".tscn", ".godot")):
        return "code"
    return "other"


def wire_html5_module_scripts(index_path: Path, workspace: Path) -> bool:
    """Idempotently inject <script src='src/modules/*.js'></script> tags in deterministic order."""
    if not index_path.exists():
        return False
    modules_dir = workspace / "src" / "modules"
    if not modules_dir.exists():
        return False
    module_files = sorted(
        p.relative_to(workspace).as_posix()
        for p in modules_dir.rglob("*.js")
        if p.is_file()
    )
    if not module_files:
        return False

    html = index_path.read_text(encoding="utf-8")
    # Remove any prior auto-wired block to keep ordering deterministic and idempotent.
    block_start = "<!-- GAMECRAFT_MODULES_START -->"
    block_end = "<!-- GAMECRAFT_MODULES_END -->"
    # Order core_game.js first so extension modules can safely hook into it.
    ordered = sorted(module_files, key=lambda p: (0 if p.endswith("core_game.js") else 1, p))
    # TWK-05: when every module script is already wired (and any existing auto
    # block only references existing modules), leave index.html byte-identical.
    missing = [
        mod
        for mod in ordered
        if f'src="{mod}"' not in html and f"src='{mod}'" not in html
    ]
    if not missing:
        stale_block = False
        if block_start in html and block_end in html:
            block_body = html.split(block_start, 1)[1].split(block_end, 1)[0]
            referenced = re.findall(r'src=["\']([^"\']+)["\']', block_body)
            stale_block = any(ref not in module_files for ref in referenced)
        if not stale_block:
            return False
    if block_start in html and block_end in html:
        pre, rest = html.split(block_start, 1)
        _, post = rest.split(block_end, 1)
        # Drop exactly the line break that followed the block: the snippet is
        # inserted without a leading newline, so leaving it would grow the file
        # by one blank line on every re-wire (non-idempotent, pollutes diffs).
        if post.startswith("\r\n"):
            post = post[2:]
        elif post.startswith(("\n", "\r")):
            post = post[1:]
        html = pre + post

    tags: list[str] = []
    for mod in ordered:
        if f'src="{mod}"' not in html and f"src='{mod}'" not in html:
            tags.append(f'  <script src="{mod}"></script>')

    if not tags:
        return False

    snippet = f"{block_start}\n" + "\n".join(tags) + f"\n  {block_end}\n"
    if "</body>" in html:
        html = html.replace("</body>", snippet + "</body>", 1)
    else:
        html = html + "\n" + snippet
    if html == index_path.read_text(encoding="utf-8"):
        return False
    atomic_write_text(index_path, html)
    return True


def _xml_local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _check_js_syntax(file_path: Path) -> tuple[bool, str]:
    node = shutil.which("node")
    if node:
        try:
            proc = subprocess.run(
                [node, "--check", str(file_path)],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if proc.returncode == 0:
                return True, f"node --check 通过: {file_path.name}"
            err = [
                line.strip()
                for line in (proc.stderr or proc.stdout or "").splitlines()
                if line.strip()
            ]
            msg = " | ".join(err[:4])[:400] if err else "JS 语法校验失败"
            return False, f"JS 语法错误 ({file_path.name}): {msg}"
        except (OSError, subprocess.SubprocessError):
            pass

    text = file_path.read_text(encoding="utf-8", errors="replace")
    if not text.strip():
        return False, f"JS 文件为空: {file_path.name}"
    if text.count("{") != text.count("}"):
        return False, f"JS 花括号不匹配: {file_path.name}"
    if text.count("(") != text.count(")"):
        return False, f"JS 圆括号不匹配: {file_path.name}"
    return True, f"JS 词法括号校验通过 (未检测到 node): {file_path.name}"


def _check_gd_syntax(file_path: Path) -> tuple[bool, str]:
    text = file_path.read_text(encoding="utf-8", errors="replace")
    if not text.strip():
        return False, f"GDScript 文件为空: {file_path.name}"
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        stripped = raw_line.strip()
        if stripped.startswith("//"):
            return False, f"GDScript 非法 C 风格注释 ({file_path.name}:{lineno})"
    if text.count("(") != text.count(")"):
        return False, f"GDScript 圆括号不匹配: {file_path.name}"
    if text.count("[") != text.count("]"):
        return False, f"GDScript 方括号不匹配: {file_path.name}"
    return True, f"GDScript 基础语法通过: {file_path.name}"


def _check_svg_file(file_path: Path) -> tuple[bool, str]:
    raw = file_path.read_text(encoding="utf-8", errors="replace")
    if not raw.strip():
        return False, f"SVG 文件为空: {file_path.name}"
    if "<script" in raw.lower():
        return False, f"SVG 禁止包含 <script>: {file_path.name}"
    if re.search(r"\bon[a-z]+\s*=", raw, flags=re.IGNORECASE):
        return False, f"SVG 禁止包含内联事件属性: {file_path.name}"
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        return False, f"SVG XML 解析失败 ({file_path.name}): {exc}"
    if _xml_local_name(root.tag) != "svg":
        return False, f"SVG 根节点不是 <svg>: {file_path.name}"
    view_box = root.attrib.get("viewBox") or root.attrib.get("viewbox") or ""
    if not view_box.strip():
        return False, f"SVG 缺少 viewBox 属性: {file_path.name}"
    has_primitive = any(_xml_local_name(el.tag) in SVG_PRIMITIVE_TAGS for el in root.iter())
    if not has_primitive:
        return False, f"SVG 缺少有效矢量图元: {file_path.name}"
    return True, f"SVG 结构校验通过: {file_path.name} (viewBox={view_box.strip()})"


def _check_wav_file(file_path: Path) -> tuple[bool, str]:
    data = file_path.read_bytes()
    if len(data) < 44 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        return False, f"WAV 文件头非法 (需要 RIFF/WAVE): {file_path.name}"
    try:
        with wave.open(BytesIO(data), "rb") as wf:
            rate = wf.getframerate()
            channels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            nframes = wf.getnframes()
            raw_frames = wf.readframes(min(nframes, 4096))
    except wave.Error as exc:
        return False, f"WAV 解析失败 ({file_path.name}): {exc}"
    if rate != WAV_SAMPLE_RATE or nframes <= 0:
        return False, f"WAV 采样率或帧数不合规 ({file_path.name}): {rate}Hz, {nframes} frames"
    if sampwidth == 2 and raw_frames:
        count = len(raw_frames) // 2
        samples = struct.unpack(f"<{count}h", raw_frames[: count * 2])
        peak = max(abs(s) for s in samples) if samples else 0
        if peak < 100:
            return False, f"WAV 音量接近静音 ({file_path.name}, peak={peak})"
    return True, f"WAV 校验通过: {file_path.name} ({rate}Hz/{channels}ch/{nframes} frames)"


# ---------------------------------------------------------------------------
# Built-in SVG, Narrative & Playable HTML5 Canvas 2D Templates (Mock Mode ONLY)
# ---------------------------------------------------------------------------


def _mock_svg_markup(asset_id: str, project_name: str) -> str:
    safe_title = re.sub(r"[<>&\"']", "", f"{project_name} {asset_id}")
    if "hero" in asset_id or "player" in asset_id:
        return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" role="img" aria-label="{safe_title}">
  <defs>
    <radialGradient id="heroGlow" cx="50%" cy="45%" r="50%">
      <stop offset="0%" stop-color="#f6e3ba"/>
      <stop offset="70%" stop-color="#d4af63"/>
      <stop offset="100%" stop-color="#8b6928"/>
    </radialGradient>
  </defs>
  <circle cx="32" cy="32" r="24" fill="url(#heroGlow)" stroke="#fff4d6" stroke-width="2.5"/>
  <polygon points="32,12 46,40 32,34 18,40" fill="#1e222b" stroke="#f7e8c3" stroke-width="2"/>
  <circle cx="32" cy="28" r="5" fill="#7be0c3"/>
  <path d="M22 46 Q32 54 42 46" fill="none" stroke="#fff4d6" stroke-width="2.5" stroke-linecap="round"/>
</svg>
"""
    if "target" in asset_id or "orb" in asset_id or "coin" in asset_id:
        return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" role="img" aria-label="{safe_title}">
  <defs>
    <radialGradient id="orbCore" cx="40%" cy="35%" r="60%">
      <stop offset="0%" stop-color="#eafff8"/>
      <stop offset="55%" stop-color="#5cd6b3"/>
      <stop offset="100%" stop-color="#1b7f6b"/>
    </radialGradient>
  </defs>
  <circle cx="32" cy="32" r="22" fill="url(#orbCore)" opacity="0.95"/>
  <polygon points="32,10 38,26 54,32 38,38 32,54 26,38 10,32 26,26" fill="#fff7d6" opacity="0.9"/>
  <circle cx="32" cy="32" r="8" fill="#ffffff" opacity="0.85"/>
</svg>
"""
    if "hazard" in asset_id or "spike" in asset_id or "enemy" in asset_id:
        return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" role="img" aria-label="{safe_title}">
  <polygon points="32,6 40,22 58,20 44,34 54,52 32,42 10,52 20,34 6,20 24,22" fill="#e05a5a" stroke="#ffd2d2" stroke-width="2"/>
  <circle cx="32" cy="32" r="9" fill="#3a1216" stroke="#ff9a9a" stroke-width="2"/>
  <circle cx="29" cy="30" r="2.2" fill="#ffe1e1"/>
  <circle cx="35" cy="30" r="2.2" fill="#ffe1e1"/>
</svg>
"""
    if "boss" in asset_id or "emblem" in asset_id:
        return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" role="img" aria-label="{safe_title}">
  <polygon points="32,4 54,18 58,42 32,60 6,42 10,18" fill="#7c4dff" stroke="#e4d4ff" stroke-width="2.5"/>
  <polygon points="32,14 46,24 44,40 32,48 20,40 18,24" fill="#231942" stroke="#f3c677" stroke-width="2"/>
  <circle cx="26" cy="30" r="3.5" fill="#ff758f"/>
  <circle cx="38" cy="30" r="3.5" fill="#ff758f"/>
  <path d="M24 40 L32 36 L40 40" fill="none" stroke="#f3c677" stroke-width="2.5" stroke-linecap="round"/>
</svg>
"""
    if "backdrop" in asset_id or "bg" in asset_id:
        return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" role="img" aria-label="{safe_title}">
  <rect x="0" y="0" width="64" height="64" rx="8" fill="#181c24"/>
  <circle cx="32" cy="32" r="26" fill="none" stroke="#d4af63" stroke-width="1" opacity="0.35"/>
  <circle cx="32" cy="32" r="16" fill="none" stroke="#5cd6b3" stroke-width="1" opacity="0.35"/>
  <line x1="0" y1="32" x2="64" y2="32" stroke="#d4af63" stroke-width="0.6" opacity="0.25"/>
  <line x1="32" y1="0" x2="32" y2="64" stroke="#d4af63" stroke-width="0.6" opacity="0.25"/>
</svg>
"""
    return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" role="img" aria-label="{safe_title}">
  <rect x="8" y="8" width="48" height="48" rx="12" fill="#2c3342" stroke="#d4af63" stroke-width="2.5"/>
  <circle cx="32" cy="32" r="14" fill="#5cd6b3" opacity="0.85"/>
  <path d="M24 32 L30 38 L42 25" fill="none" stroke="#11161f" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"/>
</svg>
"""


def _mock_audio_role_ids(audio_ids: list[str] | None) -> dict[str, str]:
    """Pick registered audio ids for the mock core's semantic SFX roles.

    The mock core used to hardcode sfx_* names that do not exist in real L1
    packages (e.g. wav_action_hit / wav_combo_up).  The naming gate then
    correctly rejected the mock output as unregistered audio ids.  Resolve
    every role against the package's registered audio ledger instead.
    """
    ids = list(
        dict.fromkeys(
            str(aid).strip() for aid in (audio_ids or []) if str(aid).strip()
        )
    )
    roles = ("click", "collect", "upgrade", "victory", "hit", "defeat")
    if not ids:
        return {role: "" for role in roles}
    role_tokens = {
        "click": ("click", "tap", "press", "button"),
        "collect": ("collect", "pickup", "pick_up", "coin", "orb"),
        "upgrade": ("upgrade", "combo", "power", "level", "wave"),
        "victory": ("victory", "win", "clear"),
        "hit": ("hit", "hurt", "damage", "impact", "action"),
        "defeat": ("defeat", "fail", "lose", "death", "gameover"),
    }
    chosen: dict[str, str] = {}
    used: set[str] = set()
    for role in roles:
        match = next(
            (
                aid
                for aid in ids
                if aid not in used
                and any(token in aid.lower() for token in role_tokens[role])
            ),
            "",
        )
        if match:
            chosen[role] = match
            used.add(match)
    fallback = ids[0]
    return {role: chosen.get(role) or fallback for role in roles}


def _mock_core_game_js(
    project_name: str,
    idea_text: str,
    image_ids: list[str],
    audio_ids: list[str] | None = None,
) -> str:
    title_js = json.dumps(project_name, ensure_ascii=False)
    idea_short = idea_text.replace("\n", " ").strip()[:60]
    idea_js = json.dumps(idea_short, ensure_ascii=False)
    sfx_roles = _mock_audio_role_ids(audio_ids)
    sfx_click_js = json.dumps(sfx_roles["click"], ensure_ascii=False)
    sfx_collect_js = json.dumps(sfx_roles["collect"], ensure_ascii=False)
    sfx_upgrade_js = json.dumps(sfx_roles["upgrade"], ensure_ascii=False)
    sfx_victory_js = json.dumps(sfx_roles["victory"], ensure_ascii=False)
    sfx_hit_js = json.dumps(sfx_roles["hit"], ensure_ascii=False)
    sfx_defeat_js = json.dumps(sfx_roles["defeat"], ensure_ascii=False)
    return f"""/* 游策工作台 · 可玩 HTML5 Canvas 2D 核心切片 (mock) */
(function () {{
  "use strict";

  const GAME_TITLE = {title_js};
  const GAME_IDEA = {idea_js};
  const IMAGE_IDS = {json.dumps(image_ids, ensure_ascii=False)};

  window.__GAMECRAFT_MODULES__ = window.__GAMECRAFT_MODULES__ || [];
  window.__GAMECRAFT_TEST__ = {{
    ready: false,
    started: false,
    frameCount: 0,
    dtAccum: 0,
    score: 0,
    hp: 3,
    maxHp: 3,
    wave: 1,
    combo: 0,
    playerX: 0,
    playerY: 0,
    state: "playing",
    assetsLoaded: 0,
    totalAssets: 0,
    lastInputAt: 0,
    restartCount: 0,
    errors: [],
  }};

  window.addEventListener("error", function (ev) {{
    if (window.__GAMECRAFT_TEST__) {{
      window.__GAMECRAFT_TEST__.errors.push(String(ev.message || "runtime error"));
    }}
  }});

  function ensureCanvas() {{
    let canvas = document.getElementById("game-canvas") || document.querySelector("canvas");
    if (!canvas) {{
      canvas = document.createElement("canvas");
      canvas.id = "game-canvas";
      canvas.width = 720;
      canvas.height = 460;
      canvas.style.width = "100%";
      canvas.style.maxWidth = "760px";
      canvas.style.height = "auto";
      canvas.style.display = "block";
      canvas.style.margin = "16px auto";
      canvas.style.borderRadius = "14px";
      canvas.style.border = "1px solid rgba(212, 175, 99, 0.45)";
      canvas.style.boxShadow = "0 18px 42px rgba(0, 0, 0, 0.45)";
      document.body.innerHTML = "";
      document.body.style.background = "radial-gradient(circle at 50% 25%, #232a36 0%, #12151c 75%)";
      document.body.style.color = "#f2ece0";
      document.body.style.fontFamily = "'Microsoft YaHei', 'PingFang SC', sans-serif";
      document.body.style.margin = "0";
      document.body.style.padding = "12px";
      document.body.appendChild(canvas);
    }}
    if (!canvas.width) canvas.width = 720;
    if (!canvas.height) canvas.height = 460;
    return canvas;
  }}

  window.__GAMECRAFT_CUSTOM_LOOP__ = true;
  if (window.EngineLoop && typeof window.EngineLoop.stop === "function") {{
    try {{ window.EngineLoop.stop(); }} catch (_) {{}}
  }}

  function ensureHud() {{
    const existingBar = document.getElementById("hud-bar");
    if (existingBar) {{
      const titleEl = existingBar.querySelector(".hud-title");
      if (titleEl) titleEl.textContent = GAME_TITLE;
      let restartBtn = document.getElementById("hud-restart");
      if (!restartBtn) {{
        restartBtn = document.createElement("button");
        restartBtn.id = "hud-restart";
        restartBtn.type = "button";
        restartBtn.textContent = "重新开始";
        restartBtn.style.cssText =
          "cursor:pointer;background:#d4b475;color:#151412;border:none;border-radius:7px;padding:4px 11px;font-weight:600;font-size:12px;margin-left:10px;";
        existingBar.appendChild(restartBtn);
      }}
      let statsSpan = document.getElementById("hud-stats");
      if (!statsSpan) {{
        const statsWrap = existingBar.querySelector(".hud-stats");
        if (statsWrap) {{
          statsSpan = document.createElement("span");
          statsSpan.id = "hud-stats";
          statsSpan.style.color = "#e6c97a";
          statsWrap.prepend(statsSpan);
        }}
      }}
      return existingBar;
    }}
    let hud = document.getElementById("gamecraft-hud");
    if (!hud) {{
      hud = document.createElement("div");
      hud.id = "gamecraft-hud";
      hud.style.width = "min(100%, 960px)";
      hud.style.margin = "0 auto 8px";
      hud.style.display = "flex";
      hud.style.justifyContent = "space-between";
      hud.style.alignItems = "center";
      hud.style.padding = "8px 14px";
      hud.style.borderRadius = "10px";
      hud.style.background = "rgba(25, 30, 40, 0.85)";
      hud.style.border = "1px solid rgba(212, 175, 99, 0.28)";
      hud.style.fontSize = "14px";
      hud.style.color = "#f2ece0";
      hud.innerHTML =
        '<strong id="hud-title" style="color:#e6c97a;"></strong>' +
        '<span id="hud-stats">得分 0 · 生命 3/3 · 波次 1</span>' +
        '<button id="hud-restart" type="button" style="cursor:pointer;background:#c9a252;color:#141820;border:none;border-radius:6px;padding:4px 10px;font-weight:600;">重新开始</button>';
      document.body.insertBefore(hud, document.body.firstChild);
    }}
    const titleEl = document.getElementById("hud-title");
    if (titleEl) titleEl.textContent = GAME_TITLE;
    return hud;
  }}

  function boot() {{
    const canvas = ensureCanvas();
    const ctx = canvas.getContext("2d");
    if (!ctx) return;
    ensureHud();

    const W = canvas.width;
    const H = canvas.height;
    const loader = window.AssetLoader || window.GameAssets || null;
    const imgCache = Object.create(null);
    const svgIds = [];
    const audioIds = [];

    if (loader && typeof loader.loadManifest === "function") {{
      Promise.resolve(loader.loadManifest())
        .then(function (manifest) {{
          const assets = (manifest && manifest.assets) || {{}};
          Object.keys(assets).forEach(function (aid) {{
            const entry = assets[aid] || {{}};
            const kind = String(entry.kind || "").toLowerCase();
            const relPath = String(entry.path || "").toLowerCase();
            if (kind === "svg" || relPath.endsWith(".svg")) {{
              svgIds.push(aid);
              if (typeof loader.getImage === "function") {{
                Promise.resolve(loader.getImage(aid))
                  .then(function (img) {{
                    if (img) imgCache[aid] = img;
                  }})
                  .catch(function () {{}});
              }}
            }} else if (kind === "wav" || kind === "audio" || relPath.endsWith(".wav")) {{
              audioIds.push(aid);
            }}
          }});
        }})
        .catch(function () {{}});
    }}

    function getImg(index) {{
      return imgCache[IMAGE_IDS[index]] || imgCache[svgIds[index % svgIds.length]] || null;
    }}

    function playSfx(id) {{
      try {{
        if (!loader) return;
        const targetId =
          typeof loader.resolvePath === "function" && loader.resolvePath(id)
            ? id
            : (audioIds[0] || "");
        if (!targetId) return;
        if (typeof loader.playSound === "function") {{
          loader.playSound(targetId, 0.5);
          return;
        }}
        if (typeof loader.playAudio === "function") {{
          loader.playAudio(targetId);
        }}
      }} catch (_) {{}}
    }}

    const state = {{
      mode: "playing",
      score: 0,
      targetScore: 10,
      hp: 3,
      maxHp: 3,
      wave: 1,
      combo: 0,
      comboTimer: 0,
      time: 0,
      flash: 0,
      banner: GAME_IDEA || "方向键 / WASD 或点击画布移动，收集星核并避开尖刺！",
      bannerTimer: 4.5,
      player: {{ x: W * 0.5, y: H * 0.55, r: 20, vx: 0, vy: 0, speed: 280, dashCd: 0 }},
      pointerTarget: null,
      keys: {{}},
      orbs: [],
      hazards: [],
      particles: [],
      modulesInitialized: false,
      lastTime: performance.now(),
      restartCount: 0,
    }};

    function spawnOrb() {{
      const margin = 48;
      state.orbs.push({{
        x: margin + Math.random() * (W - margin * 2),
        y: margin + 32 + Math.random() * (H - margin * 2 - 32),
        r: 15,
        phase: Math.random() * Math.PI * 2,
      }});
    }}

    function spawnHazard() {{
      const side = Math.floor(Math.random() * 4);
      let x = 40;
      let y = 70;
      if (side === 0) {{ x = Math.random() * W; y = 40; }}
      else if (side === 1) {{ x = W - 26; y = 60 + Math.random() * (H - 80); }}
      else if (side === 2) {{ x = Math.random() * W; y = H - 26; }}
      else {{ x = 26; y = 60 + Math.random() * (H - 80); }}
      const angle = Math.atan2(state.player.y - y, state.player.x - x) + (Math.random() - 0.5) * 0.55;
      const spd = 88 + state.wave * 24 + Math.random() * 35;
      state.hazards.push({{ x: x, y: y, r: 16, vx: Math.cos(angle) * spd, vy: Math.sin(angle) * spd, rot: 0 }});
    }}

    function burst(x, y, color, count) {{
      for (let i = 0; i < count; i++) {{
        const a = (Math.PI * 2 * i) / count + Math.random() * 0.4;
        const s = 45 + Math.random() * 140;
        state.particles.push({{ x: x, y: y, vx: Math.cos(a) * s, vy: Math.sin(a) * s, life: 0.45 + Math.random() * 0.25, maxLife: 0.7, color: color, r: 2.5 + Math.random() * 3 }});
      }}
    }}

    function resetGame(isUserRestart) {{
      state.mode = "playing";
      state.score = 0;
      state.hp = state.maxHp;
      state.wave = 1;
      state.combo = 0;
      state.comboTimer = 0;
      state.flash = 0;
      state.player.x = W * 0.5;
      state.player.y = H * 0.55;
      state.pointerTarget = null;
      state.orbs = [];
      state.hazards = [];
      state.particles = [];
      for (let i = 0; i < 4; i++) spawnOrb();
      for (let i = 0; i < 2; i++) spawnHazard();
      if (isUserRestart) {{
        state.restartCount += 1;
        playSfx({sfx_click_js});
      }}
      window.__GAMECRAFT_TEST__.restartCount = state.restartCount;
    }}

    function updateHud() {{
      const el = document.getElementById("hud-stats");
      if (el) {{
        el.textContent = "得分 " + state.score + "/" + state.targetScore +
          " · 连击 x" + Math.max(1, state.combo) +
          " · 生命 " + state.hp + "/" + state.maxHp +
          " · 波次 " + state.wave;
      }}
    }}

    function initFeatureModules() {{
      const mods = window.__GAMECRAFT_MODULES__ || [];
      for (let i = 0; i < mods.length; i++) {{
        const mod = mods[i];
        if (mod && typeof mod.init === "function") {{
          try {{ mod.init(state, {{ spawnOrb: spawnOrb, spawnHazard: spawnHazard, burst: burst, playSfx: playSfx, W: W, H: H }}); }}
          catch (_) {{}}
        }}
      }}
      state.modulesInitialized = true;
    }}

    window.addEventListener("keydown", function (e) {{
      state.keys[e.key.toLowerCase()] = true;
      window.__GAMECRAFT_TEST__.lastInputAt = Date.now();
      window.__GAMECRAFT_TEST__.started = true;
      if (e.key === " " && state.mode !== "playing") {{
        resetGame(true);
      }}
      if (["arrowup", "arrowdown", "arrowleft", "arrowright", " "].includes(e.key.toLowerCase())) {{
        e.preventDefault();
      }}
    }});
    window.addEventListener("keyup", function (e) {{
      state.keys[e.key.toLowerCase()] = false;
    }});
    canvas.addEventListener("pointerdown", function (e) {{
      const rect = canvas.getBoundingClientRect();
      const sx = W / (rect.width || W);
      const sy = H / (rect.height || H);
      state.pointerTarget = {{ x: (e.clientX - rect.left) * sx, y: (e.clientY - rect.top) * sy }};
      window.__GAMECRAFT_TEST__.lastInputAt = Date.now();
      window.__GAMECRAFT_TEST__.started = true;
      playSfx({sfx_click_js});
      if (state.mode !== "playing") {{
        resetGame(true);
      }}
    }});

    const restartBtn = document.getElementById("hud-restart");
    if (restartBtn) {{
      restartBtn.addEventListener("click", function () {{
        resetGame(true);
      }});
    }}

    function update(dt) {{
      state.time += dt;
      if (state.flash > 0) state.flash = Math.max(0, state.flash - dt * 2.8);
      if (state.bannerTimer > 0) state.bannerTimer = Math.max(0, state.bannerTimer - dt);
      if (state.comboTimer > 0) {{
        state.comboTimer -= dt;
        if (state.comboTimer <= 0) state.combo = 0;
      }}

      if (state.mode === "playing") {{
        let dx = 0;
        let dy = 0;
        if (state.keys["arrowleft"] || state.keys["a"]) dx -= 1;
        if (state.keys["arrowright"] || state.keys["d"]) dx += 1;
        if (state.keys["arrowup"] || state.keys["w"]) dy -= 1;
        if (state.keys["arrowdown"] || state.keys["s"]) dy += 1;
        if (dx !== 0 || dy !== 0) {{
          const len = Math.hypot(dx, dy);
          state.player.x += (dx / len) * state.player.speed * dt;
          state.player.y += (dy / len) * state.player.speed * dt;
          state.pointerTarget = null;
        }} else if (state.pointerTarget) {{
          const tx = state.pointerTarget.x - state.player.x;
          const ty = state.pointerTarget.y - state.player.y;
          const dist = Math.hypot(tx, ty);
          if (dist > 6) {{
            const step = Math.min(dist, state.player.speed * dt);
            state.player.x += (tx / dist) * step;
            state.player.y += (ty / dist) * step;
          }} else {{
            state.pointerTarget = null;
          }}
        }}
        state.player.x = Math.max(24, Math.min(W - 24, state.player.x));
        state.player.y = Math.max(54, Math.min(H - 24, state.player.y));

        for (let i = state.orbs.length - 1; i >= 0; i--) {{
          const orb = state.orbs[i];
          orb.phase += dt * 4;
          const dist = Math.hypot(orb.x - state.player.x, orb.y - state.player.y);
          if (dist < orb.r + state.player.r) {{
            state.orbs.splice(i, 1);
            state.combo += 1;
            state.comboTimer = 3.2;
            state.score += 1;
            burst(orb.x, orb.y, "#5cd6b3", 12);
            playSfx({sfx_collect_js});
            spawnOrb();
            const nextWave = Math.min(5, 1 + Math.floor(state.score / 3));
            if (nextWave > state.wave) {{
              state.wave = nextWave;
              spawnHazard();
              state.banner = "进入第 " + state.wave + " 波挑战！";
              state.bannerTimer = 2.4;
              playSfx({sfx_upgrade_js});
            }}
            if (state.score >= state.targetScore) {{
              state.mode = "victory";
              state.banner = "恭喜通关！点击画布或空格重新挑战";
              playSfx({sfx_victory_js});
            }}
          }}
        }}

        for (let i = state.hazards.length - 1; i >= 0; i--) {{
          const hz = state.hazards[i];
          hz.x += hz.vx * dt;
          hz.y += hz.vy * dt;
          hz.rot += dt * 2.5;
          if (hz.x < 18 || hz.x > W - 18) hz.vx *= -1;
          if (hz.y < 52 || hz.y > H - 18) hz.vy *= -1;
          const dist = Math.hypot(hz.x - state.player.x, hz.y - state.player.y);
          if (dist < hz.r + state.player.r - 4) {{
            state.hp = Math.max(0, state.hp - 1);
            state.combo = 0;
            state.flash = 1.0;
            burst(state.player.x, state.player.y, "#e05a5a", 16);
            playSfx({sfx_hit_js});
            state.hazards.splice(i, 1);
            spawnHazard();
            if (state.hp <= 0) {{
              state.mode = "gameover";
              state.banner = "能量耗尽！点击画布或空格重开";
              playSfx({sfx_defeat_js});
            }}
          }}
        }}

        const mods = window.__GAMECRAFT_MODULES__ || [];
        for (let i = 0; i < mods.length; i++) {{
          if (mods[i] && typeof mods[i].update === "function") {{
            try {{ mods[i].update(state, dt, {{ spawnOrb: spawnOrb, spawnHazard: spawnHazard, burst: burst, playSfx: playSfx, W: W, H: H }}); }}
            catch (_) {{}}
          }}
        }}
      }}

      for (let i = state.particles.length - 1; i >= 0; i--) {{
        const p = state.particles[i];
        p.x += p.vx * dt;
        p.y += p.vy * dt;
        p.life -= dt;
        if (p.life <= 0) state.particles.splice(i, 1);
      }}

      updateHud();
      const t = window.__GAMECRAFT_TEST__;
      t.ready = true;
      t.frameCount += 1;
      t.dtAccum += dt;
      t.score = Number(state.score);
      t.hp = Number(state.hp);
      t.maxHp = Number(state.maxHp);
      t.wave = Number(state.wave);
      t.combo = Number(state.combo);
      t.playerX = Math.round(state.player.x);
      t.playerY = Math.round(state.player.y);
      t.state = state.mode;
    }}

    function draw() {{
      const bg = ctx.createRadialGradient(W * 0.5, H * 0.35, 30, W * 0.5, H * 0.5, W * 0.72);
      bg.addColorStop(0, "#242c3b");
      bg.addColorStop(0.6, "#171c26");
      bg.addColorStop(1, "#0f1218");
      ctx.fillStyle = bg;
      ctx.fillRect(0, 0, W, H);

      // Subtle card-table grid
      ctx.strokeStyle = "rgba(212, 175, 99, 0.08)";
      ctx.lineWidth = 1;
      for (let x = 48; x < W; x += 48) {{
        ctx.beginPath(); ctx.moveTo(x, 0); ctx.lineTo(x, H); ctx.stroke();
      }}
      for (let y = 48; y < H; y += 48) {{
        ctx.beginPath(); ctx.moveTo(0, y); ctx.lineTo(W, y); ctx.stroke();
      }}

      // Playfield frame
      ctx.strokeStyle = "rgba(212, 175, 99, 0.35)";
      ctx.lineWidth = 2;
      ctx.strokeRect(12, 42, W - 24, H - 54);

      const orbImg = getImg(1);
      for (let i = 0; i < state.orbs.length; i++) {{
        const orb = state.orbs[i];
        const pulse = 1 + Math.sin(orb.phase) * 0.14;
        const size = orb.r * 2.2 * pulse;
        if (orbImg && orbImg.complete && orbImg.naturalWidth > 0) {{
          ctx.drawImage(orbImg, orb.x - size / 2, orb.y - size / 2, size, size);
        }} else {{
          ctx.fillStyle = "#5cd6b3";
          ctx.beginPath(); ctx.arc(orb.x, orb.y, orb.r * pulse, 0, Math.PI * 2); ctx.fill();
          ctx.fillStyle = "#eafff8";
          ctx.beginPath(); ctx.arc(orb.x, orb.y, orb.r * 0.45, 0, Math.PI * 2); ctx.fill();
        }}
      }}

      const hzImg = getImg(2);
      for (let i = 0; i < state.hazards.length; i++) {{
        const hz = state.hazards[i];
        ctx.save();
        ctx.translate(hz.x, hz.y);
        ctx.rotate(hz.rot);
        const size = hz.r * 2.4;
        if (hzImg && hzImg.complete && hzImg.naturalWidth > 0) {{
          ctx.drawImage(hzImg, -size / 2, -size / 2, size, size);
        }} else {{
          ctx.fillStyle = "#e05a5a";
          ctx.beginPath();
          for (let k = 0; k < 6; k++) {{
            const a = (k / 6) * Math.PI * 2;
            const r = k % 2 === 0 ? hz.r : hz.r * 0.55;
            if (k === 0) ctx.moveTo(Math.cos(a) * r, Math.sin(a) * r);
            else ctx.lineTo(Math.cos(a) * r, Math.sin(a) * r);
          }}
          ctx.closePath(); ctx.fill();
        }}
        ctx.restore();
      }}

      // Player sprite
      const heroImg = getImg(0);
      const pSize = state.player.r * 2.6;
      if (heroImg && heroImg.complete && heroImg.naturalWidth > 0) {{
        ctx.drawImage(heroImg, state.player.x - pSize / 2, state.player.y - pSize / 2, pSize, pSize);
      }} else {{
        ctx.fillStyle = "#d4af63";
        ctx.beginPath(); ctx.arc(state.player.x, state.player.y, state.player.r, 0, Math.PI * 2); ctx.fill();
        ctx.strokeStyle = "#fff4d6"; ctx.lineWidth = 2.5; ctx.stroke();
      }}

      // Particles
      for (let i = 0; i < state.particles.length; i++) {{
        const p = state.particles[i];
        ctx.globalAlpha = Math.max(0, p.life / p.maxLife);
        ctx.fillStyle = p.color;
        ctx.beginPath(); ctx.arc(p.x, p.y, p.r, 0, Math.PI * 2); ctx.fill();
      }}
      ctx.globalAlpha = 1;

      const mods = window.__GAMECRAFT_MODULES__ || [];
      for (let i = 0; i < mods.length; i++) {{
        if (mods[i] && typeof mods[i].draw === "function") {{
          try {{ mods[i].draw(state, ctx, W, H); }} catch (_) {{}}
        }}
      }}

      // Top canvas title strip
      ctx.fillStyle = "#e6c97a";
      ctx.font = "bold 16px 'Microsoft YaHei', sans-serif";
      ctx.textAlign = "left";
      ctx.fillText(GAME_TITLE + "  ·  波次 " + state.wave, 20, 27);
      ctx.fillStyle = "#cfd8e6";
      ctx.font = "13px 'Microsoft YaHei', sans-serif";
      ctx.textAlign = "right";
      ctx.fillText("方向键/WASD/点击移动", W - 20, 26);

      if (state.flash > 0) {{
        ctx.fillStyle = "rgba(224, 90, 90, " + (state.flash * 0.28).toFixed(3) + ")";
        ctx.fillRect(0, 0, W, H);
      }}

      if (state.mode !== "playing") {{
        ctx.fillStyle = "rgba(12, 15, 22, 0.72)";
        ctx.fillRect(0, 0, W, H);
        ctx.textAlign = "center";
        ctx.fillStyle = state.mode === "victory" ? "#5cd6b3" : "#ff8585";
        ctx.font = "bold 34px 'Microsoft YaHei', sans-serif";
        ctx.fillText(state.mode === "victory" ? "通关胜利！" : "挑战结束", W / 2, H / 2 - 18);
        ctx.fillStyle = "#f2ece0";
        ctx.font = "17px 'Microsoft YaHei', sans-serif";
        ctx.fillText("最终得分: " + state.score + "  ·  点击画布或按空格重开", W / 2, H / 2 + 24);
      }} else if (state.bannerTimer > 0) {{
        ctx.textAlign = "center";
        ctx.fillStyle = "rgba(20, 25, 34, 0.78)";
        ctx.fillRect(W * 0.14, H - 52, W * 0.72, 32);
        ctx.fillStyle = "#f0dfb0";
        ctx.font = "13px 'Microsoft YaHei', sans-serif";
        ctx.fillText(state.banner, W / 2, H - 31);
      }}
    }}

    function loop(now) {{
      const dt = Math.min(0.05, Math.max(0.001, (now - state.lastTime) / 1000));
      state.lastTime = now;
      if (!state.modulesInitialized) initFeatureModules();
      update(dt);
      draw();
      requestAnimationFrame(loop);
    }}

    resetGame(false);
    if (loader && typeof loader.loadAll === "function") {{
      Promise.resolve(loader.loadAll()).then(function () {{
        if (loader.assets) {{
          window.__GAMECRAFT_TEST__.assetsLoaded = Object.keys(loader.assets).length;
        }}
      }}).catch(function () {{}});
    }}
    requestAnimationFrame(loop);
  }}

  if (document.readyState === "loading") {{
    document.addEventListener("DOMContentLoaded", boot);
  }} else {{
    boot();
  }}
}})();
"""


def _mock_feature_module_js(module_name: str, title: str) -> str:
    label_js = json.dumps(title, ensure_ascii=False)
    mod_js = json.dumps(module_name, ensure_ascii=False)
    return f"""/* 游策工作台 · 扩展切片模块: {module_name} (mock) */
(function () {{
  "use strict";
  window.__GAMECRAFT_MODULES__ = window.__GAMECRAFT_MODULES__ || [];
  window.__GAMECRAFT_MODULES__.push({{
    name: {mod_js},
    init: function (state, helpers) {{
      state.targetScore = Math.max(Number(state.targetScore || 10), 12);
      state.featureBonusTimer = 6.0;
      state.activeFeatures = state.activeFeatures || [];
      if (!state.activeFeatures.includes({label_js})) {{
        state.activeFeatures.push({label_js});
      }}
      if (helpers && typeof helpers.spawnOrb === "function") {{
        helpers.spawnOrb();
      }}
    }},
    update: function (state, dt, helpers) {{
      if (typeof state.featureBonusTimer === "number") {{
        state.featureBonusTimer -= dt;
        if (state.featureBonusTimer <= 0 && state.mode === "playing") {{
          state.featureBonusTimer = 7.5;
          if (state.orbs && state.orbs.length < 5 && helpers && typeof helpers.spawnOrb === "function") {{
            helpers.spawnOrb();
          }}
        }}
      }}
    }},
    draw: function (state, ctx, W, H) {{
      if (!ctx || state.mode !== "playing") return;
      ctx.save();
      ctx.textAlign = "left";
      ctx.fillStyle = "rgba(92, 214, 179, 0.85)";
      ctx.font = "11px 'Microsoft YaHei', sans-serif";
      const badge = (state.activeFeatures || []).join(" · ");
      if (badge) {{
        ctx.fillText("已加载扩展: " + badge, 20, H - 18);
      }}
      ctx.restore();
    }},
  }});
}})();
"""


def _mock_default_html(project_name: str) -> str:
    safe_name = re.sub(r"[<>&]", "", project_name)
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{safe_name}</title>
  <link rel="stylesheet" href="styles.css" />
</head>
<body>
  <div id="app">
    <canvas id="game-canvas" width="720" height="460"></canvas>
  </div>
  <script src="runtime/asset_loader.js"></script>
  <script src="runtime/engine_loop.js"></script>
</body>
</html>
"""


def _mock_default_css() -> str:
    return """* { box-sizing: border-box; }
html, body {
  margin: 0;
  padding: 12px;
  min-height: 100%;
  background: radial-gradient(circle at 50% 25%, #232a36 0%, #12151c 75%);
  color: #f2ece0;
  font-family: "Microsoft YaHei", "PingFang SC", sans-serif;
}
#app {
  max-width: 780px;
  margin: 0 auto;
  text-align: center;
}
#game-canvas {
  width: 100%;
  max-width: 760px;
  height: auto;
  border-radius: 14px;
  border: 1px solid rgba(212, 175, 99, 0.42);
  box-shadow: 0 18px 42px rgba(0, 0, 0, 0.48);
  display: block;
  margin: 0 auto;
}
"""


def _mock_asset_loader_js() -> str:
    return """/* 0-Token AssetLoader runtime */
(function () {
  "use strict";
  const loader = {
    manifest: { assets: {} },
    assets: {},
    images: {},
    audioCache: {},
    loaded: false,
    loadAll: async function () {
      try {
        const res = await fetch("asset_manifest.json", { cache: "no-store" });
        if (!res.ok) return;
        const data = await res.json();
        loader.manifest = data || { assets: {} };
        const entries = (data && data.assets) || {};
        const keys = Object.keys(entries);
        for (let i = 0; i < keys.length; i++) {
          const id = keys[i];
          const item = entries[id];
          if (!item || !item.path) continue;
          loader.assets[id] = item;
          if (item.kind === "svg" || String(item.path).endsWith(".svg")) {
            const img = new Image();
            img.src = item.path;
            loader.images[id] = img;
          } else if (item.kind === "wav" || String(item.path).endsWith(".wav")) {
            const audio = new Audio(item.path);
            audio.preload = "auto";
            loader.audioCache[id] = audio;
          }
        }
        loader.loaded = true;
      } catch (_) {}
    },
    getImage: function (assetId) {
      return loader.images[assetId] || null;
    },
    playAudio: function (assetId) {
      const base = loader.audioCache[assetId];
      if (!base) return;
      try {
        base.currentTime = 0;
        const p = base.play();
        if (p && typeof p.catch === "function") p.catch(function () {});
      } catch (_) {}
    },
  };
  window.AssetLoader = loader;
  window.GameAssets = loader;
})();
"""


def _mock_engine_loop_js() -> str:
    return """/* 0-Token EngineLoop stub */
(function () {
  "use strict";
  window.EngineLoop = {
    version: "1.0",
    tick: function (cb) { return requestAnimationFrame(cb); },
  };
})();
"""


def _mock_gdscript_module(module_name: str, project_name: str) -> str:
    return f"""extends Node2D
class_name {re.sub(r'[^A-Za-z0-9_]', '_', module_name).title().replace('_', '')}

## {project_name} - {module_name} (mock GDScript)

var score: int = 0
var hp: int = 3
var wave: int = 1

func _ready() -> void:
\tset_process(true)

func add_score(delta: int) -> void:
\tscore += delta
\tif score % 3 == 0:
\t\twave += 1

func take_damage(amount: int) -> void:
\thp = max(0, hp - amount)
"""


def _mock_narrative_json(project_name: str, idea_text: str, is_pilot: bool) -> dict[str, Any]:
    if is_pilot:
        return {
            "title": f"{project_name} · 核心切片文案",
            "characters": [
                {"id": "pilot", "name": "领航员·曜", "role": "主角"},
                {"id": "oracle", "name": "策盘手·衡", "role": "向导"},
            ],
            "briefings": [
                f"欢迎进入「{project_name}」！",
                (idea_text.strip()[:80] or "收集星核能量，避开巡游尖刺，稳住连击节奏。"),
            ],
            "hud_hints": {
                "move": "方向键 / WASD / 鼠标点击移动",
                "goal": "收集星核提升分数与波次",
                "restart": "结算后点击画布或按空格重开",
            },
            "ending_copy": {
                "victory": "核心闭环已达成，能量充能完毕！",
                "gameover": "护盾耗尽，调整走位再来一局。",
            },
        }
    return {
        "title": f"{project_name} · 高潮与结局文案",
        "characters": [
            {"id": "boss", "name": "失衡星核", "role": "高潮首领"},
        ],
        "briefings": [
            "扩展阶段已解锁，星核生成频率提升，连击风险与回报同步放大。",
        ],
        "hud_hints": {
            "combo": "连续收集保持连击倍率",
            "danger": "注意高速巡游的红曜尖刺",
        },
        "ending_copy": {
            "victory": "恭喜征服终章！所有星核尽数归位。",
            "gameover": "终章挑战失败，再试一次突破更高波次。",
        },
    }


# ---------------------------------------------------------------------------
# L3Engine
# ---------------------------------------------------------------------------


def _format_audio_contract_prompt_clean(pkg: Any) -> str:
    """Build the audio-contract prompt block from the package's actual contract.

    The shared formatter names ``sfx_fail`` / ``vo_keeper_whisper`` and the
    derived ``sfx_auto_*`` ids unconditionally, even when the project's
    registered contract does not include them.  The model followed that
    instruction literally and then failed the hard audio-contract gate on the
    very ids the prompt told it to use.  Only ids that are really registered
    in the effective contract may ever be named in a prompt here.
    """

    items = effective_audio_contract(pkg)
    if not items:
        return (
            "本切片没有已登记的音频资产；不得引用或自行编造任何 sfx_/bgm_/vo_ 音频ID，"
            "叙事 JSON 中未提供对应登记 ID 的音频字段必须省略。"
        )
    ids = {item.asset_id for item in items}
    lines = [f"- {item.asset_id} [{item.kind}]：{item.label}" for item in items]
    section = (
        "权威音频资产契约（以下ID均会由确定性音频流水线合成并登记到 asset_manifest.json）：\n"
        + "\n".join(lines)
        + "\n引用规则：程序中的音效/BGM/语音键值、叙事JSON中的音频字段只能逐字引用以上清单中的ID；"
        "禁止自行命名、改造、缩写或使用任何清单外的音频别名。"
        "清单未提供的音效（例如失败音、低语）必须省略或复用清单内最接近的已登记音效，不得虚构新ID。"
    )
    derived = [i for i in ("sfx_auto_shot", "sfx_auto_hit", "sfx_auto_slow") if i in ids]
    if derived:
        section += f"辅助光弹相关音效请使用清单中的 {'、'.join(derived)}。"
    return section


class L3Engine:
    """L3 Isolated Execution, Mechanical + Single Cross-Family QA, Atomic Merge & Preview Engine."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        event_bus: EventBus,
        locks: LockManager,
        projects: ProjectService,
        llm_client: Any,
        pool: Any,
        plugins: Any,
        l2_engine: Any,
    ) -> None:
        self.settings = settings
        self.db = db
        self.event_bus = event_bus
        self.locks = locks
        self.projects = projects
        self.llm_client = llm_client
        self.pool = pool
        self.plugins = plugins
        self.l2_engine = l2_engine
        self._sync_merge_locks: dict[str, threading.Lock] = {}
        self._sync_guard = threading.Lock()
        self._auto_resume_tasks: set[asyncio.Task[L3State]] = set()
        self._state_locks: dict[str, asyncio.Lock] = {}

    def schedule_auto_resume(self, project_id: str) -> asyncio.Task[L3State]:
        """Continue runnable L3 waves after a human adjudication releases the gate."""
        task = asyncio.create_task(
            self.run_waves(project_id, L3RunWaveRequest(run_until_pause=True)),
            name=f"l3-auto-resume-{project_id}",
        )
        self._auto_resume_tasks.add(task)

        def _on_done(done: asyncio.Task[L3State]) -> None:
            self._auto_resume_tasks.discard(done)
            if done.cancelled():
                return
            exc = done.exception()
            if exc is not None:
                logger.error("L3 auto-resume failed for %s: %s", project_id, exc, exc_info=exc)

        task.add_done_callback(_on_done)
        return task

    def _get_sync_merge_lock(self, project_id: str) -> threading.RLock:
        with self._sync_guard:
            lock = self._sync_merge_locks.get(project_id)
            if lock is None:
                lock = threading.RLock()
                self._sync_merge_locks[project_id] = lock
            return lock

    def _state_lock(self, project_id: str) -> asyncio.Lock:
        lock = self._state_locks.get(project_id)
        if lock is None:
            lock = asyncio.Lock()
            self._state_locks[project_id] = lock
        return lock

    async def _persist_group_tasks(
        self,
        project_id: str,
        group_id: str,
        local_l3: L3State,
        *,
        status: str | None = None,
    ) -> L3State:
        """Reload-merge-save only this group's task records so concurrently
        executing slices never overwrite each other's receipts/artifacts."""
        async with self._state_lock(project_id):
            _, _, _, fresh = self.projects.load_all(project_id)
            for task_id, rec in list(local_l3.tasks.items()):
                if getattr(rec, "group_id", "") == group_id:
                    fresh.tasks[task_id] = rec
            if status is not None:
                fresh.status = status  # type: ignore[assignment]
            elif local_l3.status in ("RUNNING", "BLOCKED", "AWAITING_MANUAL_REVIEW"):
                fresh.status = local_l3.status
            fresh.preview_ready = local_l3.preview_ready
            fresh.preview_url = local_l3.preview_url
            fresh.preview_key = local_l3.preview_key
            if local_l3.workspace_dir:
                fresh.workspace_dir = local_l3.workspace_dir
            if local_l3.engine_id:
                fresh.engine_id = local_l3.engine_id
            return self.projects.save_l3(project_id, fresh)

    async def _persist_group_receipt(
        self,
        project_id: str,
        group_id: str,
        local_l3: L3State,
        receipt: MergeAndVerifyReceipt,
        *,
        status: str | None = None,
    ) -> L3State:
        async with self._state_lock(project_id):
            _, _, _, fresh = self.projects.load_all(project_id)
            for task_id, rec in list(local_l3.tasks.items()):
                if getattr(rec, "group_id", "") == group_id:
                    fresh.tasks[task_id] = rec
            fresh.receipts.append(receipt)
            if status is not None:
                fresh.status = status  # type: ignore[assignment]
            elif local_l3.status in ("RUNNING", "BLOCKED", "AWAITING_MANUAL_REVIEW"):
                fresh.status = local_l3.status
            return self.projects.save_l3(project_id, fresh)

    # ------------------------------------------------------------------
    # CON-02 jobs / CON-06 idempotency / HUM-04/08 candidates / CON-07 reconciliation
    # ------------------------------------------------------------------

    def _await_sync(self, awaitable: Any) -> Any:
        """Run an awaitable to completion from synchronous (possibly loop-bound) code."""

        async def _collect() -> Any:
            return await awaitable

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(_collect())
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(asyncio.run, _collect()).result()

    def _begin_l3_job(
        self,
        project_id: str,
        *,
        operation: str,
        actor: str,
        target: str = "",
        client_request_id: str = "",
        active_job_id: str = "",
    ) -> str:
        """Record/refresh one durable L3 job row (rule CON-02).

        Reuses the row created by the project lock manager (production) or the
        row previously created for the same client_request_id so an idempotent
        retry takes over the same job instead of creating a second one.
        """
        rows = {str(r.get("job_id", "")): r for r in self.projects.list_jobs(project_id)}
        if active_job_id and active_job_id in rows:
            self.projects.update_job(active_job_id, status="running", current_step=operation)
            return active_job_id
        if client_request_id and client_request_id in rows:
            self.projects.update_job(
                client_request_id, status="running", current_step=operation, result_summary="", error=""
            )
            return client_request_id
        job_id = active_job_id or client_request_id or f"job_{uuid.uuid4().hex[:12]}"
        record = self.projects.start_job(
            project_id,
            layer="l3",
            operation=operation,
            actor=actor or "人类导演",
            target=target,
            job_id=job_id,
            current_step=operation,
            client_request_id=client_request_id,
        )
        return record.job_id

    def _finish_l3_job(self, job_id: str, *, status: str, summary: str = "", error: str = "") -> None:
        if not job_id:
            return
        try:
            self.projects.finish_job(
                job_id,
                status=status,
                result_summary=(summary or "")[:2000],
                error=(error or "")[:2000],
            )
        except Exception:  # pragma: no cover - never mask the operation result
            logger.warning("finish L3 job failed: %s", job_id, exc_info=True)

    def _record_l3_attempt(
        self,
        project_id: str,
        *,
        operation: str,
        client_request_id: str,
        job_id: str,
        status: str,
        summary: str = "",
        target: str = "",
    ) -> None:
        """Append an attempt record so an idempotent retry can be answered (CON-06)."""
        try:
            _, _, _, l3 = self.projects.load_all(project_id)
            l3.attempts.append(
                {
                    "attempt_id": f"att_{uuid.uuid4().hex[:12]}",
                    "operation": operation,
                    "client_request_id": client_request_id,
                    "job_id": job_id,
                    "status": status,
                    "target": target,
                    "summary": (summary or "")[:1000],
                    "finished_at": utc_now_iso(),
                }
            )
            self.projects.save_l3(project_id, l3)
        except Exception:  # pragma: no cover - audit trail must not mask result
            logger.warning("record L3 attempt failed: %s", operation, exc_info=True)

    def _replay_completed_attempt(
        self, l3: L3State, *, operation: str, client_request_id: str
    ) -> bool:
        if not client_request_id:
            return False
        return any(
            str(a.get("client_request_id", "")) == client_request_id
            and str(a.get("operation", "")) == operation
            and str(a.get("status", "")) == "completed"
            for a in l3.attempts
        )

    def _decision_replay(
        self,
        project_id: str,
        l3: L3State,
        *,
        client_request_id: str,
        gate: str,
        action: str,
        target_kind: str,
        target_id: str,
    ) -> L3State | None:
        """Return current state when client_request_id is an identical replay.

        Raises IDEMPOTENCY_CONFLICT when the same request id was already used
        for a different human decision (CON-06 / HUM-03).
        """
        if not client_request_id:
            return None
        existing = self.projects.find_decision_by_request(project_id, client_request_id)
        if existing is None:
            return None
        if (
            existing.gate == gate
            and existing.action == action
            and existing.target_kind == target_kind
            and existing.target_id == target_id
        ):
            return l3
        raise WorkbenchError(
            "IDEMPOTENCY_CONFLICT",
            layer="l3",
            meaning="相同幂等请求编号已用于另一项人工决定，已拒绝混淆两者的结果。",
            details={"client_request_id": client_request_id, "existing_decision_id": existing.decision_id},
        )

    def _is_mock_project(self, row: dict[str, Any]) -> bool:
        return str(row.get("execution_mode", "real") or "real") == "mock"

    def _settle_l3_status(self, project_id: str, l3: L3State) -> L3State:
        """Never leave L3 claiming RUNNING when no executor is active (ST-08)."""
        if l3.active_transaction is not None:
            return l3
        if l3.status not in ("RUNNING", "AWAITING_MANUAL_REVIEW"):
            return l3
        if any(t.status == "running" for t in l3.tasks.values()):
            return l3
        if any(t.status == "awaiting_manual_review" for t in l3.tasks.values()):
            l3.status = "AWAITING_MANUAL_REVIEW"
        elif any(t.status == "blocked" for t in l3.tasks.values()):
            l3.status = "BLOCKED"
        elif l3.final_report is not None and l3.final_report.release_ready:
            l3.status = "AWAITING_RELEASE_GATE"
        else:
            l3.status = "READY"
        return self.projects.save_l3(project_id, l3)

    # ---- candidate persistence (HUM-04 / HUM-08 / ST-04) ----

    def _candidates_root(self, project_id: str) -> Path:
        return (self.settings.data_dir / "l3_candidates" / project_id).resolve()

    def _candidate_digest(self, candidate_dir: Path, files: list[str]) -> str:
        digest = hashlib.sha256()
        normalized: set[str] = set()
        for raw in files:
            rel = _normalize_rel_posix(str(raw))
            if rel and _is_safe_rel_path(rel):
                normalized.add(rel)
        for rel in sorted(normalized):
            path = candidate_dir / rel
            file_hash = _sha256_file(path) if path.is_file() else "MISSING"
            digest.update(f"{rel}:{file_hash}\n".encode("utf-8"))
        return digest.hexdigest()

    def _candidate_integrity_issues(self, task: TaskExecutionRecord) -> tuple[list[str], dict[str, Any]]:
        """Deterministically verify that a persisted candidate snapshot is intact."""
        issues: list[str] = []
        meta: dict[str, Any] = {}
        if not task.candidate_id:
            return ["任务尚未产出候选实物"], meta
        if not task.candidate_dir:
            return ["候选实物目录记录缺失"], meta
        cand_dir = Path(task.candidate_dir)
        if not cand_dir.is_dir():
            issues.append(f"候选实物目录缺失：{task.candidate_id}")
            return issues, meta
        meta_path = cand_dir.parent / "candidate_meta.json"
        stored = read_json_safe(meta_path)
        if not stored:
            issues.append("候选元数据缺失或损坏")
        else:
            meta = stored
            if str(stored.get("candidate_id", "")) != task.candidate_id:
                issues.append("候选标识与任务绑定不一致")
            try:
                disk_version = int(stored.get("candidate_version", 0))
            except (TypeError, ValueError):
                disk_version = 0
            if disk_version != int(task.candidate_version):
                issues.append(
                    f"候选版本不匹配（候选实物 v{disk_version} / 任务待审绑定 v{int(task.candidate_version)}）"
                )
            if str(stored.get("candidate_fingerprint", "")) != task.candidate_fingerprint:
                issues.append("候选指纹与任务待审绑定不一致（DB 与磁盘候选不一致）")
            disk_files = sorted(_normalize_rel_posix(str(f)) for f in (stored.get("candidate_files") or []))
            if disk_files != sorted(_normalize_rel_posix(str(f)) for f in task.candidate_files):
                issues.append("候选文件清单与任务待审绑定不一致")
        if not task.candidate_files:
            issues.append("候选未记录任何产出文件")
        if not (cand_dir / "index.html").is_file():
            issues.append("候选缺少可预览入口 index.html")
        missing = [
            str(f)
            for f in task.candidate_files
            if not _is_safe_rel_path(_normalize_rel_posix(str(f)))
            or not (cand_dir / _normalize_rel_posix(str(f))).is_file()
        ]
        if missing:
            issues.append("候选文件缺失：" + ", ".join(missing[:5]))
        if not missing and task.candidate_files:
            actual = self._candidate_digest(cand_dir, list(task.candidate_files))
            if actual != task.candidate_fingerprint:
                issues.append("候选文件内容指纹与待审绑定不一致（候选已损坏或被改动）")
        return issues, meta

    def _mark_candidate_stale(
        self, project_id: str, l3: L3State, task: TaskExecutionRecord, issues: list[str]
    ) -> L3State:
        task.review_status = "stale"
        task.stale = True
        task.stale_reason = "；".join(issues)[:500]
        if not task.stale_since:
            task.stale_since = utc_now_iso()
        return self.projects.save_l3(project_id, l3)

    def _persist_task_candidate(
        self,
        *,
        project_id: str,
        task: TaskExecutionRecord,
        spec: Any,
        pkg: WaveTaskPackage,
        sandbox_dir: Path,
        changed_files: list[str],
        auto_qa_passed: bool,
        project_execution_mode: str,
        micro_tweak_order_id: str = "",
    ) -> None:
        """Persist the full candidate workspace outside the temp sandbox."""
        task_files = [f for f in changed_files if spec is not None and self._file_belongs_to_task(f, spec)]
        if spec is not None and not task_files and getattr(spec, "discipline", "") == "foundation":
            task_files = list(changed_files)
        if not task_files:
            task_files = list(changed_files)
        task_files = sorted(set(_normalize_rel_posix(str(f)) for f in task_files if _is_safe_rel_path(_normalize_rel_posix(str(f)))))
        previous_version = int(task.candidate_version or 0) if task.candidate_id else 0
        version = previous_version + 1
        candidate_id = f"cand_{uuid.uuid4().hex[:12]}"
        cand_dir = self._candidates_root(project_id) / task.task_id / candidate_id / "workspace"
        copy_workspace_to_sandbox(sandbox_dir, cand_dir)
        fingerprint = self._candidate_digest(cand_dir, task_files)
        meta = {
            "candidate_id": candidate_id,
            "candidate_version": version,
            "candidate_fingerprint": fingerprint,
            "candidate_files": task_files,
            "auto_qa_passed": bool(auto_qa_passed),
            "spec_version": pkg.spec_version or "",
            "revision_id": pkg.source_revision_id or "",
            "project_execution_mode": project_execution_mode,
            "mock": project_execution_mode == "mock",
            "task_id": task.task_id,
            "group_id": task.group_id,
            "micro_tweak_order_id": micro_tweak_order_id,
            "created_at": utc_now_iso(),
        }
        atomic_write_text(
            cand_dir.parent / "candidate_meta.json",
            json.dumps(meta, ensure_ascii=False, indent=2) + "\n",
        )
        task.candidate_id = candidate_id
        task.candidate_version = version
        task.candidate_fingerprint = fingerprint
        task.candidate_files = task_files
        task.candidate_dir = str(cand_dir)
        task.auto_qa_passed = bool(auto_qa_passed)
        task.review_status = "awaiting"
        task.stale = False
        task.stale_reason = ""
        task.stale_since = ""
        task.approved_candidate_version = 0
        task.approved_candidate_fingerprint = ""
        task.source_spec_version = pkg.spec_version or ""
        task.source_revision_id = pkg.source_revision_id or ""
        task.execution_mode = "micro_tweak" if micro_tweak_order_id else "standard"
        task.open_tweak_order_id = micro_tweak_order_id
        # ST-04 / HUM-04: an old approval is valid only for the old candidate
        # snapshot; producing a new candidate invalidates previous decisions.
        self.projects.invalidate_decisions(
            project_id,
            reason=f"任务 {task.task_id} 产出了新候选 v{version}（{candidate_id}），旧候选的人工批准已失效",
            gates=["manual_review"],
            target_kinds=["task"],
            target_ids=[task.task_id],
        )

    def _candidate_preview_html(self, cand_dir: Path) -> tuple[str, list[str]]:
        """Generate a deterministic preview document from the candidate files only."""
        issues: list[str] = []
        index_path = cand_dir / "index.html"
        if not index_path.is_file():
            return "", ["候选缺少可预览入口 index.html"]
        html = index_path.read_text(encoding="utf-8", errors="replace")
        try:
            import tempfile as _tempfile

            with _tempfile.TemporaryDirectory(prefix="l3_cand_preview_") as tmp:
                tmp_ws = Path(tmp) / "workspace"
                copy_workspace_to_sandbox(cand_dir, tmp_ws)
                wire_html5_module_scripts(tmp_ws / "index.html", tmp_ws)
                html = (tmp_ws / "index.html").read_text(encoding="utf-8", errors="replace")
        except Exception as exc:  # pragma: no cover - defensive
            issues.append(f"生成候选预览入口失败：{exc}")
        return html, issues

    # ------------------------------------------------------------------
    # Transaction journal / crash recovery (P0)
    # ------------------------------------------------------------------

    def _transactions_root(self, project_id: str) -> Path:
        return (self.settings.data_dir / "transactions" / project_id).resolve()

    def _restore_transaction_files(self, workspace: Path, tx_dir: Path, tx: L3Transaction) -> None:
        backup_dir = tx_dir / "backup"
        created = set(tx.created_files)
        for rel in tx.affected_files:
            norm = _normalize_rel_posix(rel)
            if not _is_safe_rel_path(norm):
                raise RuntimeError(f"事务日志包含非法路径: {rel}")
            target = workspace / norm
            if norm in created:
                if target.exists() and target.is_file():
                    target.unlink()
                parent = target.parent
                while parent != workspace and parent.is_dir():
                    try:
                        parent.rmdir()
                    except OSError:
                        break
                    parent = parent.parent
            else:
                backup = backup_dir / norm
                if not backup.is_file():
                    raise RuntimeError(f"事务备份缺失: {norm}")
                atomic_copy_file(backup, target)

    def _recover_active_transaction_locked(self, project_id: str) -> bool:
        """Recover one project's unfinished merge/rollback transaction.

        Caller MUST hold the per-project synchronous merge lock. The journal
        is written before any live workspace write; recovery restores the
        backup files and the exact pre-transaction L2/L3 snapshots when the
        database does not contain the corresponding committed transaction id.
        """
        row = self.db.get_project_row(project_id)
        if row is None:
            return False
        l3_raw = json.loads(row["l3_state_json"])
        l3_current = L3State.model_validate(l3_raw)
        l3_current.revision = int(row["l3_revision"])
        tx = l3_current.active_transaction
        if tx is None:
            return False
        tx_dir = self._transactions_root(project_id) / tx.transaction_id
        if tx.status == "committed" and tx.transaction_id == l3_current.last_committed_tx_id:
            l3_current.active_transaction = None
            self.projects.save_l3(project_id, l3_current)
            safe_rmtree(tx_dir)
            return True
        workspace = self._workspace_dir(project_id, l3_current)
        try:
            before_l2_path = tx_dir / "before_l2.json"
            before_l3_path = tx_dir / "before_l3.json"
            if not before_l2_path.is_file() or not before_l3_path.is_file():
                raise RuntimeError("事务前置状态快照缺失")
            self._restore_transaction_files(workspace, tx_dir, tx)
            if tx.base_fingerprint:
                actual_fp = compute_workspace_fingerprint(workspace)
                if actual_fp != tx.base_fingerprint:
                    raise RuntimeError("工作区回滚后指纹与事务前不一致")
            l2_before = L2State.model_validate(json.loads(before_l2_path.read_text(encoding="utf-8")))
            l3_before = L3State.model_validate(json.loads(before_l3_path.read_text(encoding="utf-8")))
            l3_before.active_transaction = None
            if l3_before.status == "RUNNING":
                l3_before.status = "BLOCKED"
                for task in l3_before.tasks.values():
                    if task.status == "running":
                        task.status = "blocked"
            l3_before.recovery = RecoveryInfo(
                status="interrupted",
                reason=(
                    f"上次未完成事务 {tx.transaction_id}（{tx.kind}）异常退出，已回滚到事务前完整版本，"
                    "等待人工选择恢复方式（重新校验 reverify 或重新排队 rerun）。"
                ),
                incomplete_step=f"{tx.kind} 事务 {tx.transaction_id}",
                preserved=[
                    f"最后完整工作区版本 r{int(l3_before.artifact_version)}",
                    f"已提交回执 {len(l3_before.receipts)} 条",
                    f"已保存人工决定 {len(self.projects.list_decisions(project_id))} 条",
                ],
                invalidated=[f"未提交事务 {tx.transaction_id} 的临时候选已作废"],
                kept_artifact_version=int(l3_before.artifact_version),
                kept_workspace_fingerprint=tx.base_fingerprint or "",
                requires_human_choice=True,
                options=["reverify", "rerun"],
                detected_at=utc_now_iso(),
            )
            self.projects.save_l2_l3_transaction(project_id, l2_before, l3_before, current_layer="l3")
            self.event_bus.emit_event(
                project_id=project_id,
                layer="l3",
                kind="l3_transaction_recovered",
                actor="L3 合并事务恢复器",
                title="已回滚未完成事务",
                message=(
                    f"检测到未完成事务 {tx.transaction_id}（{tx.kind}），"
                    f"已恢复 {len(tx.affected_files)} 个工作区文件与事务前状态。"
                ),
                payload={
                    "transaction_id": tx.transaction_id,
                    "kind": tx.kind,
                    "group_id": tx.group_id,
                    "task_id": tx.task_id,
                },
            )
            safe_rmtree(tx_dir)
            return True
        except Exception as exc:
            tx.status = "recovery_required"
            tx.error = str(exc)[:1000]
            tx.updated_at = utc_now_iso()
            l3_current.active_transaction = tx
            self.projects.save_l3(project_id, l3_current)
            raise WorkbenchError(
                "L3_RECOVERY_REQUIRED",
                layer="l3",
                meaning=f"上次未完成的合流事务 {tx.transaction_id} 未能自动回滚：{exc}。已冻结后续写入，请检查事务备份后再继续。",
                details={"transaction_id": tx.transaction_id, "error": str(exc)},
            ) from exc

    def _ensure_recovered(self, project_id: str) -> None:
        """Lazily recover an abandoned journal before any L3 state read/write."""
        if self.locks.get_active_job(project_id) is not None:
            return
        row = self.db.get_project_row(project_id)
        if row is None:
            return
        try:
            raw = json.loads(row["l3_state_json"])
        except Exception:
            return
        if not raw.get("active_transaction"):
            return
        with self._get_sync_merge_lock(project_id):
            self._recover_active_transaction_locked(project_id)

    def recover_incomplete_transactions(self, project_id: str | None = None) -> list[str]:
        """Startup recovery hook. Returns project ids whose journals were handled."""
        rows = [self.db.get_project_row(project_id)] if project_id else self.db.list_projects()
        recovered: list[str] = []
        for row in rows:
            if not row:
                continue
            pid = str(row["project_id"])
            if self.locks.get_active_job(pid) is not None:
                continue
            try:
                raw = json.loads(row["l3_state_json"])
            except Exception:
                continue
            with self._get_sync_merge_lock(pid):
                try:
                    fresh = self.db.get_project_row(pid)
                    fresh_raw = json.loads(fresh["l3_state_json"]) if fresh else {}
                    if fresh_raw.get("active_transaction"):
                        if self._recover_active_transaction_locked(pid):
                            recovered.append(pid)
                    else:
                        # Orphan candidate/backup dirs after a committed tx are disposable.
                        tx_root = self._transactions_root(pid)
                        if tx_root.is_dir():
                            for child in tx_root.iterdir():
                                if child.is_dir():
                                    safe_rmtree(child)
                        if raw.get("active_transaction"):
                            recovered.append(pid)
                except Exception:
                    logger.exception("L3 transaction recovery failed for %s", pid)
        return recovered

    def _workspace_dir(self, project_id: str, l3: L3State | None = None) -> Path:
        if l3 and l3.workspace_dir:
            return Path(l3.workspace_dir)
        return (self.settings.workspaces_dir / project_id).resolve()

    def _preview_url(self, project_id: str, rel_path: str) -> str:
        norm = _normalize_rel_posix(rel_path)
        return f"/api/v1/projects/{project_id}/l3/preview/{norm}"

    def _get_engine_plugin(self, engine_id: str) -> Any:
        target = engine_id or "html5_web"
        try:
            return self.plugins.get_engine(target)
        except Exception as exc:
            raise WorkbenchError(
                "ENGINE_PLUGIN_ERROR",
                layer="l3",
                meaning=f"无法加载引擎插件「{target}」: {exc}",
                details={"engine_id": target},
            ) from exc

    def _platform_managed_paths(self, engine: Any, engine_id: str) -> list[str]:
        fn = getattr(engine, "platform_managed_paths", None)
        if callable(fn):
            try:
                paths = list(fn())
                if paths:
                    return [_normalize_rel_posix(p) for p in paths]
            except Exception:
                pass
        return list(DEFAULT_PLATFORM_MANAGED_PATHS.get(engine_id, DEFAULT_PLATFORM_MANAGED_PATHS["html5_web"]))

    def _prepare_preview(self, engine: Any, workspace: Path, project_id: str) -> PreviewInfo:
        try:
            res = engine.prepare_preview(workspace, project_id)
            if isinstance(res, PreviewInfo):
                return res
        except TypeError:
            try:
                res = engine.prepare_preview(workspace)
                if isinstance(res, PreviewInfo):
                    return res
            except Exception:
                pass
        except Exception:
            pass

        entry = "index.html" if (workspace / "index.html").exists() else ("project.godot" if (workspace / "project.godot").exists() else "")
        if not entry:
            return PreviewInfo(ready=False, entry_rel_path="", preview_url="", preview_key="", note="暂无可预览入口文件")
        pkey = compute_preview_key(workspace)
        return PreviewInfo(
            ready=entry.endswith(".html"),
            entry_rel_path=entry,
            preview_url=self._preview_url(project_id, entry) if entry.endswith(".html") else "",
            preview_key=pkey,
            note="试玩入口已就绪" if entry.endswith(".html") else "Godot 工程已落盘，可在本地打开工程",
        )

    def _scaffold_sandbox(self, engine: Any, sandbox: Path, profile: dict[str, Any], engine_id: str) -> None:
        sandbox.mkdir(parents=True, exist_ok=True)
        try:
            engine.scaffold_project(sandbox, profile)
        except Exception:
            # Ensure minimal baseline files exist even with bare test stubs
            pass
        if engine_id == "godot4":
            if not (sandbox / "project.godot").exists():
                atomic_write_text(
                    sandbox / "project.godot",
                    f'; Engine configuration file.\nconfig_version=5\n\n[application]\nconfig/name="{profile.get("project_name", "Game")}"\nrun/main_scene="res://scenes/main.tscn"\n',
                )
            if not (sandbox / "asset_manifest.json").exists():
                atomic_write_text(sandbox / "asset_manifest.json", json.dumps({"version": "1.0", "assets": {}}, indent=2) + "\n")
        else:
            if not (sandbox / "index.html").exists():
                atomic_write_text(sandbox / "index.html", _mock_default_html(str(profile.get("project_name", "游策作品"))))
            if not (sandbox / "styles.css").exists():
                atomic_write_text(sandbox / "styles.css", _mock_default_css())
            if not (sandbox / "runtime" / "asset_loader.js").exists():
                atomic_write_text(sandbox / "runtime" / "asset_loader.js", _mock_asset_loader_js())
            if not (sandbox / "runtime" / "engine_loop.js").exists():
                atomic_write_text(sandbox / "runtime" / "engine_loop.js", _mock_engine_loop_js())
            if not (sandbox / "asset_manifest.json").exists():
                atomic_write_text(sandbox / "asset_manifest.json", json.dumps({"version": "1.0", "assets": {}}, indent=2) + "\n")

    # ------------------------------------------------------------------
    # Public API methods
    # ------------------------------------------------------------------

    def get_state(self, project_id: str) -> L3State:
        self._ensure_recovered(project_id)
        return self._reconcile_l3_state(project_id)

    # ------------------------------------------------------------------
    # HUM-06 / ST-04 / CON-07: controlled legacy evidence-binding migration
    # ------------------------------------------------------------------

    @staticmethod
    def _evidence_file_sha256(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    @staticmethod
    def _parse_evidence_timestamp(value: str) -> datetime | None:
        text = str(value or "").strip()
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    @staticmethod
    def _normalize_evidence_rel_path(value: str) -> str:
        rel = str(value or "").replace("\\", "/").strip()
        while rel.startswith("./"):
            rel = rel[2:]
        return rel

    def backfill_legacy_evidence_binding(
        self, project_id: str, *, dry_run: bool = False
    ) -> dict[str, Any]:
        """HUM-06 / ST-04 / CON-07: bind legacy merged receipts to the current artifact version.

        The migration only fills the *evidence binding* of old merged receipts
        (``receipt_id`` / ``transaction_id`` / ``artifact_version`` /
        ``task_versions`` plus the audit fields ``evidence_binding`` /
        ``backfilled_at`` / ``backfill_basis``) and the matching
        ``accepted_artifact_version`` on the group's tasks. It never fabricates
        QA conclusions, never rewrites ``merged`` / ``mechanical_checks`` /
        ``independent_qa`` / ``seam_check``, never invents
        ``workspace_fingerprint`` or ``merged_candidate_ids``, never runs final
        verification and never touches ``final_report`` or other groups.

        A group is bound only when:
          * the project has no active merge transaction;
          * ``l3.workspace_fingerprint`` matches the current workspace bytes and
            a native bound merged receipt for the current artifact version
            carries the same fingerprint;
          * the group is a non-cut merged foundation / pilot_slice /
            feature_slice node;
          * every task of the group has an accepted status (merged/passed) and
            an existing non-empty latest history snapshot
            ``v{current_version}``; and
          * every history snapshot file matches the current workspace byte for
            byte, unless a *later* bound merged receipt lists that relative
            path in its ``produced_files`` (proof that a subsequent committed
            merge legitimately superseded it).

        ``dry_run=True`` performs zero database/disk writes and reports what
        would be bound. Re-running is idempotent: already-bound receipts and
        tasks are never modified again.
        """
        slice_kinds = {"foundation", "pilot_slice", "feature_slice"}
        now_iso = utc_now_iso()

        def _run(dry: bool) -> dict[str, Any]:
            _row, _l1, l2, l3 = self.projects.load_all(project_id)
            workspace = self._workspace_dir(project_id, l3)
            workspace_real = workspace.resolve() if workspace.is_dir() else workspace
            actual_fp = compute_workspace_fingerprint(workspace) if workspace.is_dir() else ""
            project_issues: list[str] = []
            if l3.active_transaction is not None:
                project_issues.append(
                    f"存在未完成的合流事务 {l3.active_transaction.transaction_id}（active_transaction 非空），必须先恢复对账后再迁移。"
                )
            if int(l3.artifact_version) <= 0:
                project_issues.append("缺少已提交的作品版本号（artifact_version<=0），无法锚定当前产物版本。")
            if not l3.workspace_fingerprint:
                project_issues.append("缺少最近一次已提交合流的工作区指纹，无法确认当前交付物基线。")
            elif actual_fp != l3.workspace_fingerprint:
                project_issues.append(
                    "当前工作区指纹与最近一次已提交合流不一致，文件可能被绕过系统修改，拒绝迁移任何旧回执。"
                )
            anchors = [
                r
                for r in l3.receipts
                if r.merged
                and bool(r.receipt_id)
                and bool(r.transaction_id)
                and int(r.artifact_version) > 0
                and int(r.artifact_version) == int(l3.artifact_version)
                and bool(r.workspace_fingerprint)
                and r.workspace_fingerprint == l3.workspace_fingerprint
            ]
            if int(l3.artifact_version) > 0 and not anchors:
                project_issues.append(
                    "缺少与当前作品版本及工作区指纹一致的已绑定合并回执，无法建立迁移锚点。"
                )

            group_ids: list[str] = []
            for r in l3.receipts:
                if (
                    r.merged
                    and r.receipt_kind == "merge"
                    and (not r.receipt_id or not r.transaction_id or int(r.artifact_version) <= 0)
                ):
                    if r.group_id not in group_ids:
                        group_ids.append(r.group_id)
            for node in l2.nodes:
                if node.kind not in slice_kinds or node.node_id in group_ids:
                    continue
                if any(
                    r.group_id == node.node_id and r.merged and r.receipt_kind == "merge"
                    for r in l3.receipts
                ):
                    group_ids.append(node.node_id)

            entries: list[dict[str, Any]] = []
            plans: list[
                tuple[dict[str, Any], list[tuple[MergeAndVerifyReceipt, dict[str, Any]]], list[TaskExecutionRecord]]
            ] = []
            for gid in group_ids:
                entry: dict[str, Any] = {
                    "group_id": gid,
                    "status": "skipped",
                    "rejected": False,
                    "reasons": [],
                    "legacy_receipt_indexes": [],
                    "changes": {},
                }
                merged_receipts = [
                    (idx, r)
                    for idx, r in enumerate(l3.receipts)
                    if r.group_id == gid and r.merged and r.receipt_kind == "merge"
                ]
                legacy = [
                    (idx, r)
                    for idx, r in merged_receipts
                    if not r.receipt_id or not r.transaction_id or int(r.artifact_version) <= 0
                ]
                entry["legacy_receipt_indexes"] = [idx for idx, _ in legacy]
                if not legacy:
                    entry["reasons"].append("该组不存在缺绑定的旧合并回执（已绑定，幂等跳过，不重复修改）。")
                    entries.append(entry)
                    continue
                if project_issues:
                    entry["rejected"] = True
                    entry["reasons"].extend(project_issues)
                    entries.append(entry)
                    continue
                node = next((n for n in l2.nodes if n.node_id == gid), None)
                if node is None:
                    entry["rejected"] = True
                    entry["reasons"].append(f"L2 中不存在分组节点 {gid}，无法核对切片状态。")
                    entries.append(entry)
                    continue
                if node.kind not in slice_kinds:
                    entry["reasons"].append(
                        f"分组类型 {node.kind} 不在旧回执迁移范围（仅 foundation/pilot_slice/feature_slice）。"
                    )
                    entries.append(entry)
                    continue
                if node.status != "merged":
                    entry["rejected"] = True
                    entry["reasons"].append(f"切片 {gid} 当前状态为 {node.status}，不是 merged，拒绝迁移。")
                    entries.append(entry)
                    continue
                group_tasks = sorted(
                    (t for t in l3.tasks.values() if t.group_id == gid),
                    key=lambda t: t.task_id,
                )
                if not group_tasks:
                    entry["rejected"] = True
                    entry["reasons"].append(f"切片 {gid} 没有任何任务记录，无法核对已接受产物与历史快照。")
                    entries.append(entry)
                    continue
                task_issues: list[str] = []
                snapshots: list[tuple[str, dict[str, str]]] = []
                for task in group_tasks:
                    if task.status not in ("merged", "passed"):
                        task_issues.append(
                            f"任务 {task.task_id} 状态为 {task.status}，不是已接受状态（merged/passed）。"
                        )
                    version = int(task.current_version)
                    if version <= 0:
                        task_issues.append(
                            f"任务 {task.task_id} 的当前版本号无效（{task.current_version}），没有可核对的历史快照。"
                        )
                        continue
                    snap_dir = self.settings.history_dir / project_id / gid / task.task_id / f"v{version}"
                    if not snap_dir.is_dir():
                        task_issues.append(
                            f"任务 {task.task_id} 缺少最新历史快照目录 v{version}（{snap_dir}）。"
                        )
                        continue
                    snap_files: dict[str, str] = {}
                    for snap_path in sorted(snap_dir.rglob("*")):
                        if snap_path.is_file():
                            rel = snap_path.relative_to(snap_dir).as_posix()
                            snap_files[rel] = self._evidence_file_sha256(snap_path)
                    if not snap_files:
                        task_issues.append(f"任务 {task.task_id} 的最新历史快照目录 v{version} 为空。")
                        continue
                    snapshots.append((task.task_id, snap_files))
                if task_issues:
                    entry["rejected"] = True
                    entry["reasons"].extend(task_issues)
                    entries.append(entry)
                    continue

                verified_paths: set[str] = set()
                superseded: dict[str, dict[str, Any]] = {}
                receipt_problems: list[str] = []
                for idx, legacy_receipt in legacy:
                    old_ts = self._parse_evidence_timestamp(legacy_receipt.completed_at)
                    later_bound: list[MergeAndVerifyReceipt] = []
                    for other in l3.receipts:
                        if other is legacy_receipt:
                            continue
                        if not (
                            other.merged
                            and bool(other.receipt_id)
                            and bool(other.transaction_id)
                            and int(other.artifact_version) > 0
                        ):
                            continue
                        other_ts = self._parse_evidence_timestamp(other.completed_at)
                        if old_ts is None or other_ts is None or other_ts <= old_ts:
                            continue
                        later_bound.append(other)
                    covered: dict[str, list[str]] = {}
                    for other in later_bound:
                        for produced in other.produced_files:
                            rel_produced = self._normalize_evidence_rel_path(produced)
                            if not rel_produced:
                                continue
                            covered.setdefault(rel_produced, [])
                            if other.receipt_id not in covered[rel_produced]:
                                covered[rel_produced].append(other.receipt_id)
                    mismatches: list[str] = []
                    for task_id, snap_files in snapshots:
                        for rel, expected_sha in sorted(snap_files.items()):
                            target = workspace / rel
                            actual_sha = ""
                            inside = False
                            if workspace.is_dir():
                                try:
                                    inside = target.resolve().is_relative_to(workspace_real)
                                except OSError:
                                    inside = False
                            if inside and target.is_file():
                                actual_sha = self._evidence_file_sha256(target)
                            if actual_sha == expected_sha:
                                verified_paths.add(rel)
                                continue
                            covers = covered.get(rel, [])
                            if covers:
                                item = superseded.setdefault(
                                    rel,
                                    {"path": rel, "task_id": task_id, "covered_by": []},
                                )
                                for cid in covers:
                                    if cid not in item["covered_by"]:
                                        item["covered_by"].append(cid)
                            else:
                                mismatches.append(
                                    f"{task_id}:{rel}（快照 sha256={expected_sha[:12]}，当前工作区="
                                    f"{actual_sha[:12] if actual_sha else '缺失/不可读'}，"
                                    "且无更晚的已绑定合并回执覆盖该路径）"
                                )
                    if mismatches:
                        receipt_problems.append(
                            f"旧回执 #{idx}（completed_at={legacy_receipt.completed_at or '（空）'}）"
                            "历史快照与当前工作区校验失败：" + "；".join(mismatches)
                        )
                if receipt_problems:
                    entry["rejected"] = True
                    entry["reasons"].extend(receipt_problems)
                    entries.append(entry)
                    continue

                verified_sorted = sorted(verified_paths)
                superseded_sorted = [
                    {
                        "path": item["path"],
                        "task_id": item["task_id"],
                        "covered_by": sorted(item["covered_by"]),
                    }
                    for _rel, item in sorted(superseded.items())
                ]
                anchor_ids = [r.receipt_id for r in anchors]
                supersede_text = (
                    "被更晚的已绑定合并回执覆盖的路径："
                    + "；".join(
                        f"{item['path']}（由 {', '.join(item['covered_by'])} 覆盖）"
                        for item in superseded_sorted
                    )
                    + "。"
                    if superseded_sorted
                    else "无文件被后续合流覆盖。"
                )
                basis = (
                    "受控迁移（backfill_legacy_evidence_binding）：逐文件 sha256 校验通过的历史快照文件 "
                    f"{len(verified_sorted)} 个：{', '.join(verified_sorted) if verified_sorted else '（无）'}；"
                    f"{supersede_text}"
                    f"锚定已绑定合并回执 {', '.join(anchor_ids)}（作品版本 r{int(l3.artifact_version)}，"
                    f"工作区指纹 {l3.workspace_fingerprint}）；保留原回执 merged/mechanical_checks/"
                    "independent_qa/seam_check 结论，不伪造 workspace_fingerprint 或 merged_candidate_ids。"
                )
                task_versions = {t.task_id: int(t.current_version) for t in group_tasks}
                receipt_changes: list[dict[str, Any]] = []
                receipts_to_bind: list[tuple[MergeAndVerifyReceipt, dict[str, Any]]] = []
                for idx, legacy_receipt in legacy:
                    rid = legacy_receipt.receipt_id or f"rcpt_legacy_{uuid.uuid4().hex[:12]}"
                    tid = legacy_receipt.transaction_id or f"legacy_tx_{uuid.uuid4().hex[:12]}"
                    changes = {
                        "receipt_index": idx,
                        "receipt_id": rid,
                        "transaction_id": tid,
                        "artifact_version": int(l3.artifact_version),
                        "task_versions": dict(task_versions),
                        "evidence_binding": "backfilled",
                        "backfilled_at": now_iso,
                        "backfill_basis": basis,
                    }
                    receipt_changes.append(changes)
                    receipts_to_bind.append((legacy_receipt, changes))
                entry["status"] = "verified"
                entry["changes"] = {
                    "artifact_version": int(l3.artifact_version),
                    "evidence_binding": "backfilled",
                    "backfilled_at": now_iso,
                    "task_versions": dict(task_versions),
                    "tasks_accepted_artifact_version": {
                        t.task_id: int(l3.artifact_version) for t in group_tasks
                    },
                    "verified_snapshot_files": verified_sorted,
                    "superseded_files": superseded_sorted,
                    "anchored_bound_receipts": list(anchor_ids),
                    "backfill_basis": basis,
                    "receipts": receipt_changes,
                }
                plans.append((entry, receipts_to_bind, group_tasks))
                entries.append(entry)

            applied_receipts = 0
            applied_tasks = 0
            if not dry and plans:
                for entry, receipts_to_bind, group_tasks in plans:
                    for receipt, changes in receipts_to_bind:
                        receipt.receipt_id = changes["receipt_id"]
                        receipt.transaction_id = changes["transaction_id"]
                        receipt.artifact_version = int(changes["artifact_version"])
                        receipt.task_versions = dict(changes["task_versions"])
                        receipt.evidence_binding = "backfilled"
                        receipt.backfilled_at = changes["backfilled_at"]
                        receipt.backfill_basis = changes["backfill_basis"]
                        applied_receipts += 1
                    for task in group_tasks:
                        task.accepted_artifact_version = int(l3.artifact_version)
                        applied_tasks += 1
                self.projects.save_l2_l3_transaction(
                    project_id,
                    l2,
                    l3,
                    current_layer="l3",
                    expected_l2_revision=int(l2.revision),
                    expected_l3_revision=int(l3.revision),
                )
                for entry, _receipts_to_bind, _group_tasks in plans:
                    entry["status"] = "applied"
                with contextlib.suppress(Exception):
                    self.event_bus.emit_event(
                        project_id=project_id,
                        layer="l3",
                        kind="l3_legacy_evidence_backfilled",
                        actor="L3 证据迁移器",
                        title="旧合并回执证据绑定已按受控迁移补齐",
                        message=(
                            f"已为 {len(plans)} 个切片、{applied_receipts} 条旧合并回执补齐版本 "
                            f"r{int(l3.artifact_version)} 的证据绑定（任务 {applied_tasks} 个）；"
                            "未改写任何 QA 结论，未伪造工作区指纹。"
                        ),
                        payload={
                            "groups": [
                                {
                                    "group_id": e["group_id"],
                                    "receipt_ids": [
                                        c["receipt_id"] for c in e["changes"].get("receipts", [])
                                    ],
                                }
                                for e, _receipts, _tasks in plans
                            ],
                            "artifact_version": int(l3.artifact_version),
                            "evidence_binding": "backfilled",
                        },
                    )

            verified_count = sum(1 for e in entries if e["status"] == "verified")
            applied_count = sum(1 for e in entries if e["status"] == "applied")
            planned_receipts = sum(
                len(e.get("changes", {}).get("receipts", []))
                for e in entries
                if e["status"] in ("verified", "applied")
            )
            planned_tasks = sum(
                len(e.get("changes", {}).get("tasks_accepted_artifact_version", {}))
                for e in entries
                if e["status"] in ("verified", "applied")
            )
            return {
                "project_id": project_id,
                "dry_run": bool(dry),
                "applied": applied_count > 0,
                "artifact_version": int(l3.artifact_version),
                "workspace_fingerprint": l3.workspace_fingerprint,
                "computed_workspace_fingerprint": actual_fp,
                "project_issues": project_issues,
                "anchor_receipts": [r.receipt_id for r in anchors],
                "groups": entries,
                "summary": {
                    "groups_total": len(entries),
                    "groups_verified": verified_count,
                    "groups_applied": applied_count,
                    "groups_skipped": sum(1 for e in entries if e["status"] == "skipped"),
                    "groups_rejected": sum(1 for e in entries if e.get("rejected")),
                    "receipts_bound_or_planned": planned_receipts,
                    "tasks_bound_or_planned": planned_tasks,
                },
            }

        if dry_run:
            # Read-only: no project job row, no transaction, no state save.
            with self._get_sync_merge_lock(project_id):
                return _run(True)
        with self.locks.exclusive_sync_admin(
            project_id=project_id,
            operation="L3 旧回执证据绑定迁移",
            actor="L3 证据迁移器",
        ), self._get_sync_merge_lock(project_id):
            return _run(False)

    def _ensure_recovery_resolved(self, project_id: str, l3: L3State) -> None:
        """CON-07: never auto-continue a long task while a recovery awaits a human choice."""
        rec = l3.recovery
        if rec is not None and rec.status in ("interrupted", "recovering") and rec.requires_human_choice:
            raise WorkbenchError(
                "L3_RECOVERY_REQUIRED",
                layer="l3",
                meaning=(
                    f"检测到上次执行已中断，待人工选择恢复方式（{rec.reason or rec.incomplete_step or '异常退出'}）。"
                    "请先执行恢复对账（重新校验 reverify 或重新排队 rerun），再继续。"
                ),
                details={
                    "recovery_status": rec.status,
                    "incomplete_step": rec.incomplete_step,
                    "options": list(rec.options),
                },
            )

    def _reconcile_l3_state(self, project_id: str) -> L3State:
        """CON-07 / ST-08 / HUM-08: reconcile DB state, jobs, candidates and temp dirs."""
        row, _, _l2, l3 = self.projects.load_all(project_id)
        active = self.locks.get_active_job(project_id)
        active_job_id = str(getattr(active, "job_id", "") or "") if active is not None else ""
        issues: list[str] = []
        changed = False
        stale_jobs: list[dict[str, Any]] = []
        for job in self.projects.list_jobs(project_id):
            if job.get("status") != "running":
                continue
            if active_job_id and str(job.get("job_id", "")) == active_job_id:
                continue
            stale_jobs.append(job)
        if stale_jobs:
            try:
                self.db.mark_interrupted_jobs(project_id, keep_job_id=active_job_id or None)
            except Exception:
                logger.warning("mark interrupted L3 jobs failed: %s", project_id, exc_info=True)
            for job in stale_jobs:
                issues.append(
                    f"作业「{job.get('operation', '')}」无活跃执行者，已标记中断（未完成步骤：{job.get('current_step', '') or job.get('operation', '')}）"
                )
        if active is None:
            running_tasks = sorted(t.task_id for t in l3.tasks.values() if t.status == "running")
            if l3.status == "RUNNING":
                issues.append("流水线状态标记为运行中但不存在活跃执行任务")
                l3.status = "BLOCKED"
                changed = True
            if running_tasks and l3.active_transaction is None:
                for t in l3.tasks.values():
                    if t.status == "running":
                        t.status = "pending"
                issues.append("存在中断时未完成的任务，已回退为待执行：" + ", ".join(running_tasks[:5]))
                changed = True
        # Candidate physical integrity for tasks that are awaiting review/approved.
        stale_candidates: list[str] = []
        for t in l3.tasks.values():
            if not t.candidate_id:
                continue
            if t.status != "awaiting_manual_review" and not (
                t.review_status in ("awaiting", "approved") and t.status in ("awaiting_manual_review", "passed")
            ):
                continue
            probe_issues, _ = self._candidate_integrity_issues(t)
            if probe_issues:
                if not t.stale or t.review_status != "stale":
                    t.review_status = "stale"
                    t.stale = True
                    t.stale_reason = "；".join(probe_issues)[:500]
                    t.stale_since = t.stale_since or utc_now_iso()
                    changed = True
                label = f"任务 {t.task_id} 的候选 {t.candidate_id} 失效（{'；'.join(probe_issues[:2])}）"
                if label not in issues:
                    issues.append(label)
                stale_candidates.append(t.task_id)
        if l3.active_transaction is not None and active is None:
            issues.append(
                f"合流事务 {l3.active_transaction.transaction_id} 未完成（状态 {l3.active_transaction.status}），需恢复对账"
            )
        tx_root = self._transactions_root(project_id)
        if active is None and tx_root.is_dir():
            leftovers = sorted(p.name for p in tx_root.iterdir() if p.is_dir())
            if leftovers:
                issues.append("发现未清理的合流事务临时目录：" + ", ".join(leftovers[:3]))
                for name in leftovers:
                    try:
                        safe_rmtree(tx_root / name)
                    except Exception:
                        logger.warning("cleanup orphan tx dir failed: %s", name, exc_info=True)
        sandbox_root = self.settings.sandboxes_dir / project_id
        if active is None and sandbox_root.is_dir():
            leftover_sb = sorted(p.name for p in sandbox_root.iterdir() if p.is_dir())
            if leftover_sb:
                issues.append("发现中断遗留的临时沙箱：" + ", ".join(leftover_sb[:3]))
                for name in leftover_sb:
                    try:
                        safe_rmtree(sandbox_root / name)
                    except Exception:
                        logger.warning("cleanup orphan sandbox failed: %s", name, exc_info=True)
        if issues:
            workspace = self._workspace_dir(project_id, l3)
            kept_fp = compute_workspace_fingerprint(workspace) if workspace.is_dir() else ""
            existing = l3.recovery
            if existing is None or existing.status != "interrupted" or not existing.requires_human_choice:
                preserved = [
                    f"最后完整工作区版本 r{int(l3.artifact_version)}",
                    f"已提交回执 {len(l3.receipts)} 条",
                ]
                preserved += [
                    f"待审候选 {t.candidate_id}（{t.task_id}）"
                    for t in l3.tasks.values()
                    if t.candidate_id and t.status == "awaiting_manual_review" and not t.stale
                ]
                invalidated = [
                    f"候选 {t.candidate_id}（{t.task_id}）已失效"
                    for t in l3.tasks.values()
                    if t.candidate_id and (t.stale or t.task_id in stale_candidates)
                ]
                incomplete_step = ""
                if stale_jobs:
                    incomplete_step = str(stale_jobs[-1].get("current_step") or stale_jobs[-1].get("operation") or "")
                if l3.active_transaction is not None:
                    incomplete_step = f"{l3.active_transaction.kind} 事务 {l3.active_transaction.transaction_id}"
                l3.recovery = RecoveryInfo(
                    status="interrupted",
                    reason="；".join(issues)[:1000],
                    incomplete_step=incomplete_step,
                    preserved=preserved,
                    invalidated=invalidated,
                    kept_artifact_version=int(l3.artifact_version),
                    kept_workspace_fingerprint=kept_fp,
                    requires_human_choice=True,
                    options=["reverify", "rerun"],
                    detected_at=utc_now_iso(),
                )
                changed = True
            else:
                merged_reason = "；".join(issues)[:1000]
                if existing.reason != merged_reason:
                    existing.reason = merged_reason
                    changed = True
                if existing.kept_artifact_version != int(l3.artifact_version):
                    existing.kept_artifact_version = int(l3.artifact_version)
                    changed = True
            if l3.status in ("RUNNING", "READY"):
                l3.status = "BLOCKED"
                changed = True
        if changed:
            try:
                l3 = self.projects.save_l3(project_id, l3)
            except Exception:
                logger.warning("L3 state reconciliation save failed: %s", project_id, exc_info=True)
        return l3

    async def run_waves(self, project_id: str, req: L3RunWaveRequest) -> L3State:
        self._ensure_recovered(project_id)
        _, _, _l2_probe, l3_probe = self.projects.load_all(project_id)
        if req.client_request_id and self._replay_completed_attempt(
            l3_probe, operation="run_waves", client_request_id=req.client_request_id
        ):
            return self._reconcile_l3_state(project_id)
        if _l2_probe.status not in ("IDLE", "AWAITING_ENGINE", "PLANNING", "AWAITING_PLAN_APPROVAL"):
            self._ensure_recovery_resolved(project_id, l3_probe)
        async with self.locks.exclusive_job(
            project_id=project_id,
            layer="l3",
            operation="L3 波次隔离执行与原子合流",
            actor="L3 执行流水线",
        ) as active_job:
            row, _, l2, l3 = self.projects.load_all(project_id)
            if l2.status in ("IDLE", "AWAITING_ENGINE", "PLANNING", "AWAITING_PLAN_APPROVAL"):
                raise WorkbenchError(
                    "INVALID_STATE",
                    layer="l3",
                    meaning="请先在 L2 选定引擎并批准排期后，再启动 L3 波次执行。",
                )
            # A direct dispatch may arrive before the next L2 poll. Refresh
            # the authoritative L2 state first: a superseded technical case
            # must not block forever, and a legacy cross-slice duplicate SVG
            # must be reduced to one producer before a package is built.
            refresh = getattr(self.l2_engine, "reconcile_before_dispatch", None)
            if callable(refresh):
                refreshed = refresh(project_id)
                if isinstance(refreshed, L2State):
                    l2 = refreshed
            elif l2.status == "AWAITING_ADJUDICATION":
                reconcile = getattr(
                    self.l2_engine, "reconcile_superseded_technical_adjudications", None
                )
                if callable(reconcile):
                    reconciled = reconcile(project_id)
                    if isinstance(reconciled, L2State):
                        l2 = reconciled
            if l2.status == "AWAITING_ADJUDICATION":
                raise WorkbenchError(
                    "L2_ADJUDICATION_REQUIRED",
                    layer="l2",
                    meaning=(
                        "L2 正在等待紧急裁决，已冻结后续波次派发（L3 当前已阻断）。"
                        "请前往「制作排程 → 紧急裁决」查看当前方案并拍板。"
                    ),
                    details={"status": l2.status, "layer": "l2"},
                )
            if l2.status == "PAUSED":
                return l3
            self._ensure_recovery_resolved(project_id, l3)
            job_id = self._begin_l3_job(
                project_id,
                operation="L3 波次隔离执行与原子合流",
                actor=req.actor or "L3 执行流水线",
                target=req.client_request_id or "l3",
                client_request_id=req.client_request_id,
                active_job_id=str(getattr(active_job, "job_id", "") or ""),
            )
            try:
                result = await self._run_waves_locked(project_id, req)
            except Exception as exc:
                self._finish_l3_job(
                    job_id, status="failed", error=str(getattr(exc, "meaning", "") or exc)
                )
                raise
            result = self._settle_l3_status(project_id, result)
            self._record_l3_attempt(
                project_id,
                operation="run_waves",
                client_request_id=req.client_request_id,
                job_id=job_id,
                status="completed",
                summary=f"L3 波次执行结束，状态 {result.status}，作品版本 r{result.artifact_version}",
                target="l3",
            )
            self._finish_l3_job(
                job_id,
                status="completed",
                summary=f"L3 波次执行结束：{result.status}，作品版本 r{result.artifact_version}",
            )
            _, _, _, fresh = self.projects.load_all(project_id)
            return fresh

    async def _run_waves_locked(self, project_id: str, req: L3RunWaveRequest) -> L3State:
        try:
            row, _, l2, l3 = self.projects.load_all(project_id)

            engine_id = l2.selected_engine or l3.engine_id or "html5_web"
            l3.engine_id = engine_id
            workspace = self._workspace_dir(project_id, l3)
            workspace.mkdir(parents=True, exist_ok=True)
            l3.workspace_dir = str(workspace)
            l3.status = "RUNNING"
            l3 = self.projects.save_l3(project_id, l3, current_layer="l3")

            self.event_bus.emit_event(
                project_id=project_id,
                layer="l3",
                kind="l3_wave_started",
                actor="L3 执行流水线",
                title="启动 L3 波次执行",
                message=f"已准备在 {engine_id} 引擎下按波次隔离执行。",
            )

            max_iterations = 24
            for _ in range(max_iterations):
                row, _, l2, l3 = self.projects.load_all(project_id)
                if l2.status in (
                    "PAUSED",
                    "AWAITING_SLICE_INSPECT",
                    "AWAITING_ADJUDICATION",
                    "AWAITING_RELEASE",
                    "RELEASED",
                ):
                    break
                if l3.status == "BLOCKED":
                    # A previous package in this same run stopped on a fatal
                    # failure (e.g. naming-repair exhaustion); never re-pick
                    # the dirty node and start another expensive production round.
                    break

                ready_packages = self._next_ready_packages(project_id)
                if not ready_packages:
                    # Check if everything is merged and we should run final verify
                    active_nodes = [n for n in l2.nodes if n.status != "cut"]
                    if active_nodes and all(n.status == "merged" for n in active_nodes):
                        if l3.final_report is None:
                            l3 = await self._do_final_verify(project_id)
                    elif l3.status == "RUNNING":
                        l3.status = "READY"
                        l3 = self.projects.save_l3(project_id, l3)
                    break

                regular_pkgs = [
                    pkg
                    for pkg in ready_packages
                    if pkg.kind not in ("final_release", "integration_check")
                ]
                special_pkgs = [
                    pkg
                    for pkg in ready_packages
                    if pkg.kind in ("final_release", "integration_check")
                ]
                if len(regular_pkgs) > 1 and not special_pkgs:
                    # D0 concurrent dispatch: ready independent slices run
                    # concurrently up to the available concurrent slots; their
                    # state writes / merges stay serialized by the state lock.
                    semaphore = asyncio.Semaphore(
                        max(1, min(self.settings.llm_max_concurrency, len(regular_pkgs)))
                    )

                    async def _run_ready_package(
                        pkg: WaveTaskPackage,
                    ) -> tuple[WaveTaskPackage, tuple[L3State, MergeAndVerifyReceipt, bool]]:
                        async with semaphore:
                            result = await self._execute_group_package(
                                project_id=project_id,
                                row=row,
                                pkg=pkg,
                                require_manual_review=req.require_manual_review,
                                feedback_override="",
                                target_disciplines=[],
                                force_rework=False,
                            )
                            return pkg, result

                    gathered = await asyncio.gather(
                        *[_run_ready_package(pkg) for pkg in regular_pkgs],
                        return_exceptions=True,
                    )
                    first_error: BaseException | None = None
                    progressed_parallel = False
                    paused_parallel = False
                    circuit_parallel = False
                    failed_parallel = False
                    for item in gathered:
                        if isinstance(item, BaseException):
                            if first_error is None:
                                first_error = item
                            continue
                        _pkg, (_l3_result, receipt, paused) = item
                        if getattr(receipt, "receipt_kind", "") != "placeholder":
                            await self._ingest_receipt(project_id, receipt)
                            if receipt.merged:
                                progressed_parallel = True
                            else:
                                failed_parallel = True
                        if paused:
                            paused_parallel = True
                        if receipt.circuit_breaker_tripped:
                            circuit_parallel = True
                    if first_error is not None:
                        raise first_error
                    if paused_parallel or circuit_parallel or failed_parallel:
                        _, _, _, l3_now = self.projects.load_all(project_id)
                        return l3_now
                    if req.run_until_pause:
                        _, _, l2_after, l3_after = self.projects.load_all(project_id)
                        if l2_after.status in (
                            "PAUSED",
                            "AWAITING_SLICE_INSPECT",
                            "AWAITING_ADJUDICATION",
                            "AWAITING_RELEASE",
                        ):
                            return l3_after
                    if not progressed_parallel:
                        break
                    continue

                progressed = False
                for pkg in ready_packages:
                    if pkg.kind == "final_release":
                        l3 = await self._do_final_verify(project_id)
                        final_ok = bool(l3.final_report and l3.final_report.release_ready)
                        receipt = MergeAndVerifyReceipt(
                            group_id=pkg.group_id,
                            wave_index=pkg.wave_index,
                            merged=final_ok,
                            actual_minutes=0.2,
                            snapshot_version=1,
                            mechanical_checks=l3.final_report.build_checks if l3.final_report else [],
                            preview_ready=l3.preview_ready,
                            preview_url=l3.preview_url,
                            error_summary="" if final_ok else "; ".join(l3.final_report.blocking_issues if l3.final_report else []),
                            completed_at=utc_now_iso(),
                        )
                        l3.receipts.append(receipt)
                        l3 = self.projects.save_l3(project_id, l3)
                        await self._ingest_receipt(project_id, receipt)
                        progressed = final_ok
                        break

                    if pkg.kind == "integration_check":
                        l3, receipt = await self._run_integration_check_group(project_id, pkg)
                        await self._ingest_receipt(project_id, receipt)
                        progressed = True
                        if req.run_until_pause:
                            _, _, l2_after, _ = self.projects.load_all(project_id)
                            if l2_after.status in ("PAUSED", "AWAITING_SLICE_INSPECT", "AWAITING_ADJUDICATION", "AWAITING_RELEASE"):
                                return l3
                        continue

                    l3, receipt, paused_for_review = await self._execute_group_package(
                        project_id=project_id,
                        row=row,
                        pkg=pkg,
                        require_manual_review=req.require_manual_review,
                        feedback_override="",
                        target_disciplines=[],
                        force_rework=False,
                    )
                    if paused_for_review:
                        return l3

                    await self._ingest_receipt(project_id, receipt)
                    progressed = True

                    if receipt.circuit_breaker_tripped or not receipt.merged:
                        _, _, _, l3_now = self.projects.load_all(project_id)
                        return l3_now

                    if req.run_until_pause:
                        _, _, l2_after, _ = self.projects.load_all(project_id)
                        if l2_after.status in (
                            "PAUSED",
                            "AWAITING_SLICE_INSPECT",
                            "AWAITING_ADJUDICATION",
                            "AWAITING_RELEASE",
                        ):
                            return l3

                if not progressed:
                    break

            _, _, _, l3 = self.projects.load_all(project_id)
            return l3
        except asyncio.CancelledError:
            raise

    async def rerun_group(
        self,
        project_id: str,
        group_id: str,
        req: L3RerunGroupRequest,
    ) -> L3State:
        self._ensure_recovered(project_id)
        _, _, _l2_probe, l3_probe = self.projects.load_all(project_id)
        if req.client_request_id and self._replay_completed_attempt(
            l3_probe,
            operation=f"rerun_group:{group_id}",
            client_request_id=req.client_request_id,
        ):
            return self._reconcile_l3_state(project_id)
        self._ensure_recovery_resolved(project_id, l3_probe)
        async with self.locks.exclusive_job(
            project_id=project_id,
            layer="l3",
            operation=f"L3 定向返工 · {group_id}",
            actor="L3 返工执行器",
        ) as active_job:
            _, _, _, l3 = self.projects.load_all(project_id)
            self._ensure_recovery_resolved(project_id, l3)
            job_id = self._begin_l3_job(
                project_id,
                operation=f"L3 定向返工 · {group_id}",
                actor=req.actor or "L3 返工执行器",
                target=group_id,
                client_request_id=req.client_request_id,
                active_job_id=str(getattr(active_job, "job_id", "") or ""),
            )
            try:
                result = await self._rerun_group_locked(project_id, group_id, req)
            except Exception as exc:
                self._finish_l3_job(
                    job_id, status="failed", error=str(getattr(exc, "meaning", "") or exc)
                )
                raise
            result = self._settle_l3_status(project_id, result)
            self._record_l3_attempt(
                project_id,
                operation=f"rerun_group:{group_id}",
                client_request_id=req.client_request_id,
                job_id=job_id,
                status="completed",
                summary=f"L3 任务组 {group_id} 定向返工结束，状态 {result.status}",
                target=group_id,
            )
            self._finish_l3_job(
                job_id,
                status="completed",
                summary=f"L3 任务组 {group_id} 定向返工结束：{result.status}",
            )
            _, _, _, fresh = self.projects.load_all(project_id)
            return fresh

    async def _rerun_group_locked(
        self, project_id: str, group_id: str, req: L3RerunGroupRequest
    ) -> L3State:
        try:
            # Self-heal legacy planning conflicts before deriving a package.
            # The retry must start from the same globally unique asset
            # ownership that a fresh plan would have produced.
            refresh = getattr(self.l2_engine, "reconcile_before_dispatch", None)
            if callable(refresh):
                refresh(project_id)
            row, _, l2, l3 = self.projects.load_all(project_id)
            pkg = self.l2_engine.build_wave_task_package(project_id, group_id)
            if l2.status == "AWAITING_ADJUDICATION":
                open_cases = [case for case in l2.adjudication_cases if case.status == "open"]
                if (
                    not open_cases
                    or any(case.trigger != "l3_circuit_breaker" or case.target_group_id != group_id
                           for case in open_cases)
                    or project_budget_blocked(l2, float(row["time_budget_minutes"]))
                ):
                    raise WorkbenchError(
                        "L2_ADJUDICATION_REQUIRED", layer="l2",
                        meaning="当前待裁决项需要先处理，无法对这组任务单独发起技术复验。",
                    )
            l3.engine_id = pkg.engine_id or l2.selected_engine or l3.engine_id or "html5_web"
            l3.workspace_dir = str(self._workspace_dir(project_id, l3))
            l3.status = "RUNNING"
            l3 = self.projects.save_l3(project_id, l3, current_layer="l3")

            if pkg.kind == "integration_check":
                l3, receipt = await self._run_integration_check_group(project_id, pkg)
                await self._ingest_receipt(project_id, receipt)
                return l3
            if pkg.kind == "final_release":
                l3 = await self._do_final_verify(project_id)
                final_ok = bool(l3.final_report and l3.final_report.release_ready)
                receipt = MergeAndVerifyReceipt(
                    group_id=pkg.group_id,
                    wave_index=pkg.wave_index,
                    merged=final_ok,
                    actual_minutes=0.2,
                    snapshot_version=1,
                    mechanical_checks=(
                        l3.final_report.build_checks if l3.final_report else []
                    ),
                    preview_ready=l3.preview_ready,
                    preview_url=l3.preview_url,
                    error_summary=(
                        ""
                        if final_ok
                        else "; ".join(
                            l3.final_report.blocking_issues if l3.final_report else []
                        )
                    ),
                    completed_at=utc_now_iso(),
                )
                l3.receipts.append(receipt)
                l3 = self.projects.save_l3(project_id, l3)
                await self._ingest_receipt(project_id, receipt)
                return self.projects.load_all(project_id)[3]

            has_prior_history = any(
                (t.rework_count > 0 or bool(t.last_feedback.strip()) or t.current_version > 0)
                for t in l3.tasks.values()
                if t.group_id == group_id
            )
            should_force_rework = bool(req.feedback.strip()) or has_prior_history

            l3, receipt, _ = await self._execute_group_package(
                project_id=project_id,
                row=row,
                pkg=pkg,
                require_manual_review=False,
                feedback_override=req.feedback.strip(),
                target_disciplines=[d.strip() for d in req.target_disciplines if d.strip()],
                force_rework=should_force_rework,
            )
            await self._ingest_receipt(project_id, receipt)
            return self.projects.load_all(project_id)[3]
        except asyncio.CancelledError:
            raise

    def apply_recovery_action(self, project_id: str, req: RecoveryActionRequest) -> L3State:
        """CON-07/08, HUM-08, ST-08: reconcile an interrupted L3 run after human choice.

        ``reverify`` re-checks the last complete committed version (workspace
        fingerprint, persisted candidates, final report and receipts) without
        destroying it; ``rerun`` re-queues the interrupted step while keeping
        all saved human decisions, drafts, candidates and already ingested
        receipts. Illegal states or object mismatches raise WorkbenchError with
        a clear Chinese message and never leave a fake RUNNING status behind.
        """
        if req.action not in ("reverify", "rerun"):
            raise WorkbenchError(
                "VALIDATION_ERROR",
                layer="l3",
                meaning=f"不支持的恢复动作: {req.action}（仅支持 reverify / rerun）",
                details={"action": req.action},
            )
        self._ensure_recovered(project_id)
        with self.locks.exclusive_sync_admin(
            project_id=project_id,
            operation=f"L3 恢复对账 · {req.action}",
            actor="人类导演",
        ) as active_job, self._get_sync_merge_lock(project_id):
            l3 = self._reconcile_l3_state(project_id)
            rec = l3.recovery
            if rec is None or rec.status not in ("interrupted", "recovering"):
                raise WorkbenchError(
                    "VALIDATION_ERROR",
                    layer="l3",
                    meaning="当前没有待处理的中断恢复项，无需恢复对账。",
                    details={
                        "recovery_status": rec.status if rec is not None else "",
                        "resolved_action": rec.resolved_action if rec is not None else "",
                    },
                )
            if l3.active_transaction is not None:
                recovered_ok = self._recover_active_transaction_locked(project_id)
                if not recovered_ok:
                    rec.attempts.append(
                        {
                            "action": req.action,
                            "at": utc_now_iso(),
                            "ok": False,
                            "detail": "未完成事务仍无法回滚到提交前完整版本",
                        }
                    )
                    rec.reason = (
                        f"恢复对账（{req.action}）失败：未完成的合流事务仍无法回滚，最后完整版本 r{int(l3.artifact_version)} 保持不变。"
                    )
                    self.projects.save_l3(project_id, l3)
                    raise WorkbenchError(
                        "L3_RECOVERY_REQUIRED",
                        layer="l3",
                        meaning="未完成的合流事务仍无法恢复到提交前完整版本，请检查事务备份后再执行恢复；最后完整可用版本未被破坏。",
                        details={
                            "transaction_id": l3.active_transaction.transaction_id,
                            "status": l3.active_transaction.status,
                        },
                    )
                l3 = self._reconcile_l3_state(project_id)
                rec = l3.recovery
                if rec is None or rec.status not in ("interrupted", "recovering"):
                    l3.recovery = RecoveryInfo(
                        status="interrupted",
                        reason="未完成事务已回滚到提交前完整版本，等待恢复对账。",
                        requires_human_choice=True,
                        options=["reverify", "rerun"],
                        detected_at=utc_now_iso(),
                        kept_artifact_version=int(l3.artifact_version),
                    )
                    rec = l3.recovery
            job_id = self._begin_l3_job(
                project_id,
                operation=f"L3 恢复对账 · {req.action}",
                actor="人类导演",
                target=req.action,
                active_job_id=str(getattr(active_job, "job_id", "") or ""),
            )
            try:
                workspace = self._workspace_dir(project_id, l3)
                actual_fp = compute_workspace_fingerprint(workspace) if workspace.is_dir() else ""
                notes: list[str] = []
                ok = True
                if req.action == "reverify":
                    if l3.workspace_fingerprint and actual_fp != l3.workspace_fingerprint:
                        ok = False
                        notes.append(
                            f"工作区指纹 {actual_fp[:12] or '（空）'} 与最后已确认合流指纹 {l3.workspace_fingerprint[:12]} 不一致"
                        )
                    digest = hashlib.sha256()
                    for rel, file_hash in sorted(snapshot_tree_hashes(workspace).items() if workspace.is_dir() else []):
                        digest.update(f"{rel}:{file_hash}\n".encode("utf-8"))
                    actual_digest = digest.hexdigest()
                    report = l3.final_report
                    if report is not None:
                        report_issues: list[str] = []
                        if int(report.artifact_version) != int(l3.artifact_version):
                            report_issues.append("终验报告绑定版本与当前交付版本不一致")
                        if not report.workspace_fingerprint or report.workspace_fingerprint != actual_fp:
                            report_issues.append("终验报告工作区指纹与当前工作区不一致")
                        if not report.evidence_digest or report.evidence_digest != actual_digest:
                            report_issues.append("终验报告证据摘要与当前产物不一致")
                        if report_issues:
                            ok = False
                            report.release_ready = False
                            report.blocking_issues = [
                                *report.blocking_issues,
                                *[f"恢复对账：{item}" for item in report_issues],
                            ]
                            l3.final_report = report
                            notes.append("终验报告已失效：" + "；".join(report_issues))
                    for task in l3.tasks.values():
                        if not task.candidate_id:
                            continue
                        if task.status in ("awaiting_manual_review", "passed") or task.review_status in (
                            "awaiting",
                            "approved",
                        ):
                            probe_issues, _ = self._candidate_integrity_issues(task)
                            if probe_issues:
                                ok = False
                                self._mark_candidate_stale(project_id, l3, task, probe_issues)
                                notes.append(
                                    f"任务 {task.task_id} 候选 {task.candidate_id} 失效：{'；'.join(probe_issues[:2])}"
                                )
                    merged_receipts = [r for r in l3.receipts if r.merged]
                    if merged_receipts:
                        last = merged_receipts[-1]
                        if int(last.artifact_version or 0) > int(l3.artifact_version or 0):
                            ok = False
                            notes.append("回执绑定的作品版本领先于当前已确认版本")
                    if ok:
                        notes.append(
                            f"重新核对通过：工作区指纹与已确认版本 r{int(l3.artifact_version)} 一致，"
                            "候选、回执与终验报告一致"
                        )
                else:
                    notes.append(
                        "已重新排队：中断步骤将在下一次运行时按当前状态安全重试；已保存人工决定、草稿、"
                        "候选与最后完整版本保持不变，已提交回执不会重复生效"
                    )
                if not ok:
                    rec.status = "interrupted"
                    rec.requires_human_choice = True
                    rec.options = ["reverify", "rerun"]
                    rec.reason = "重新校验未通过：" + "；".join(notes)
                    rec.attempts.append(
                        {
                            "action": req.action,
                            "at": utc_now_iso(),
                            "ok": False,
                            "detail": "；".join(notes),
                            "note": req.note.strip(),
                        }
                    )
                    if l3.status != "RELEASED":
                        l3.status = "BLOCKED"
                    self.projects.save_l3(project_id, l3)
                    self._finish_l3_job(job_id, status="failed", error=rec.reason[:300])
                    raise WorkbenchError(
                        "L3_RECOVERY_REQUIRED",
                        layer="l3",
                        meaning=(
                            "恢复对账（reverify）未通过：当前对象与最后确认版本不一致（"
                            + "；".join(notes)
                            + "）。最后完整可用版本保持不变，请按提示重新产出/检验或选择重新排队（rerun）。"
                        ),
                        details={"issues": notes, "kept_artifact_version": int(l3.artifact_version)},
                    )
                rec.status = "recovered"
                rec.resolved_action = req.action
                rec.resolved_at = utc_now_iso()
                rec.requires_human_choice = False
                rec.reason = ("；".join(notes))[:1000]
                rec.attempts.append(
                    {
                        "action": req.action,
                        "at": rec.resolved_at,
                        "ok": True,
                        "detail": "；".join(notes),
                        "note": req.note.strip(),
                    }
                )
                rec.invalidated = []
                l3.recovery = rec
                if l3.status != "RELEASED":
                    if any(t.status == "awaiting_manual_review" for t in l3.tasks.values()):
                        l3.status = "AWAITING_MANUAL_REVIEW"
                    elif l3.final_report is not None and l3.final_report.release_ready:
                        l3.status = "AWAITING_RELEASE_GATE"
                    else:
                        l3.status = "READY"
                row_after = self.db.get_project_row(project_id)
                restore_status = (
                    "active"
                    if row_after is not None and row_after.get("status") == "recovery_required"
                    else None
                )
                self.projects.save_l3(
                    project_id, l3, current_layer="l3", status=restore_status
                )
                self.event_bus.emit_event(
                    project_id=project_id,
                    layer="l3",
                    kind="l3_recovery_resolved",
                    actor="人类导演",
                    title="L3 中断恢复对账完成",
                    message=f"恢复动作 {req.action} 完成：{'；'.join(notes)}",
                    payload={
                        "action": req.action,
                        "resolved_at": rec.resolved_at,
                        "kept_artifact_version": int(l3.artifact_version),
                        "kept_workspace_fingerprint": actual_fp,
                        "status": l3.status,
                    },
                )
            except WorkbenchError:
                raise
            except Exception as exc:
                rec.attempts.append(
                    {
                        "action": req.action,
                        "at": utc_now_iso(),
                        "ok": False,
                        "detail": str(exc),
                    }
                )
                rec.status = "interrupted"
                rec.requires_human_choice = True
                if l3.status != "RELEASED":
                    l3.status = "BLOCKED"
                self.projects.save_l3(project_id, l3)
                self._finish_l3_job(job_id, status="failed", error=str(exc)[:300])
                raise WorkbenchError(
                    "L3_RECOVERY_REQUIRED",
                    layer="l3",
                    meaning=f"恢复对账执行失败（{exc}），已保留最后完整可用版本并标记执行已中断待恢复。",
                    details={"action": req.action},
                ) from exc
            self._finish_l3_job(
                job_id,
                status="completed",
                summary=f"恢复动作 {req.action} 完成，当前状态 {l3.status}，作品版本 r{int(l3.artifact_version)}",
            )
            return l3

    def get_task_candidate(self, project_id: str, task_id: str) -> TaskCandidateResponse:
        """HUM-02/08: return the persisted candidate bound to the task's current snapshot."""
        self._ensure_recovered(project_id)
        l3 = self._reconcile_l3_state(project_id)
        task = l3.tasks.get(task_id)
        if task is None:
            raise WorkbenchError(
                "VALIDATION_ERROR",
                layer="l3",
                meaning=f"未找到任务记录: {task_id}",
                details={"task_id": task_id},
            )
        if not task.candidate_id or not task.candidate_dir:
            raise WorkbenchError(
                "VALIDATION_ERROR",
                layer="l3",
                meaning=f"任务 {task_id} 当前尚未产出可审阅候选，请先执行生产或重新产出候选后再查看。",
                details={"task_id": task_id, "task_status": task.status},
            )
        issues, meta = self._candidate_integrity_issues(task)
        if not issues:
            _html, preview_issues = self._candidate_preview_html(Path(task.candidate_dir))
            issues.extend(preview_issues)
        if issues:
            self._mark_candidate_stale(project_id, l3, task, issues)
            raise WorkbenchError(
                "VALIDATION_ERROR",
                layer="l3",
                meaning=(
                    f"任务 {task_id} 的候选实物不可用（{'；'.join(issues)}），已标记失效；"
                    "不能提示可批准，请重新产出并重新检验。"
                ),
                details={
                    "task_id": task_id,
                    "candidate_id": task.candidate_id,
                    "issues": issues,
                },
            )
        html, preview_issues = self._candidate_preview_html(Path(task.candidate_dir))
        if preview_issues:
            self._mark_candidate_stale(project_id, l3, task, preview_issues)
            raise WorkbenchError(
                "VALIDATION_ERROR",
                layer="l3",
                meaning=(
                    f"任务 {task_id} 的候选预览入口无法生成（{'；'.join(preview_issues)}），"
                    "已标记失效；请重新产出并重新检验。"
                ),
                details={"task_id": task_id, "candidate_id": task.candidate_id, "issues": preview_issues},
            )
        row = self.db.get_project_row(project_id) or {}
        mock = bool(meta.get("mock")) if meta else self._is_mock_project(row)
        review_status = task.review_status or ("stale" if task.stale else "awaiting")
        return TaskCandidateResponse(
            project_id=project_id,
            task_id=task_id,
            group_id=task.group_id,
            candidate_id=task.candidate_id,
            candidate_version=int(task.candidate_version),
            candidate_fingerprint=task.candidate_fingerprint,
            candidate_files=list(task.candidate_files),
            auto_qa_passed=bool(task.auto_qa_passed),
            spec_version=task.source_spec_version or l3.spec_version or "",
            revision_id=task.source_revision_id or l3.revision_id or "",
            review_status=review_status,
            preview_index_html=html,
            mock=mock,
        )

    def check_task_candidate(
        self, project_id: str, task_id: str, req: CandidateCheckRequest
    ) -> CandidateCheckResponse:
        """HUM-02/04/08: deterministic preview/static check of the current candidate snapshot."""
        self._ensure_recovered(project_id)
        l3 = self._reconcile_l3_state(project_id)
        task = l3.tasks.get(task_id)
        if task is None:
            raise WorkbenchError(
                "VALIDATION_ERROR",
                layer="l3",
                meaning=f"未找到任务记录: {task_id}",
                details={"task_id": task_id},
            )
        issues: list[str] = []
        preview_html = ""
        meta: dict[str, Any] = {}
        if not task.candidate_id or not task.candidate_dir:
            issues.append("任务尚未产出候选实物")
        else:
            probe_issues, meta = self._candidate_integrity_issues(task)
            issues.extend(probe_issues)
            if task.stale or task.review_status == "stale":
                issues.append(
                    f"候选已过期/失效：{task.stale_reason or '需要重新产出或重新检验'}"
                )
            if not task.auto_qa_passed:
                issues.append("候选尚未通过自动 QA，不得提示可批准")
            cand_dir = Path(task.candidate_dir)
            if not probe_issues and cand_dir.is_dir():
                html, preview_issues = self._candidate_preview_html(cand_dir)
                preview_html = html
                issues.extend(preview_issues)
                if not (cand_dir / "index.html").is_file():
                    issues.append("候选缺少可预览入口 index.html")
                for rel in list(task.candidate_files):
                    norm = _normalize_rel_posix(str(rel))
                    path = cand_dir / norm
                    if not _is_safe_rel_path(norm) or not path.is_file():
                        issues.append(f"候选文件缺失或路径非法：{rel}")
                        continue
                    if norm.endswith(".js"):
                        ok, detail = _check_js_syntax(path)
                        if not ok:
                            issues.append(f"脚本 {norm} 语法检查未通过：{detail}")
                    elif norm.endswith(".svg"):
                        ok, detail = _check_svg_file(path)
                        if not ok:
                            issues.append(f"SVG {norm} 校验未通过：{detail}")
                    elif norm.endswith(".wav"):
                        ok, detail = _check_wav_file(path)
                        if not ok:
                            issues.append(f"音频 {norm} 校验未通过：{detail}")
                    elif norm.endswith(".json"):
                        try:
                            json.loads(path.read_text(encoding="utf-8", errors="replace"))
                        except Exception as exc:
                            issues.append(f"JSON {norm} 损坏：{exc}")
                    elif norm.endswith((".html", ".htm")):
                        text = path.read_text(encoding="utf-8", errors="replace")
                        low = text.lower()
                        if "<html" not in low and "<!doctype" not in low:
                            issues.append(f"入口 {norm} 不是有效的 HTML 文档")
            if probe_issues:
                self._mark_candidate_stale(project_id, l3, task, probe_issues)
        unique_issues = list(dict.fromkeys(issues))
        row = self.db.get_project_row(project_id) or {}
        mock = bool(meta.get("mock")) if meta else self._is_mock_project(row)
        return CandidateCheckResponse(
            project_id=project_id,
            task_id=task_id,
            candidate_id=task.candidate_id,
            candidate_version=int(task.candidate_version),
            candidate_fingerprint=task.candidate_fingerprint,
            passed=not unique_issues,
            issues=unique_issues,
            preview_index_html=preview_html,
            mock=mock,
        )

    def review_task(
        self,
        project_id: str,
        task_id: str,
        req: L3ManualReviewRequest,
    ) -> L3State:
        """HUM-02/03/04/07/08: decide on one exact awaiting candidate snapshot."""
        self._ensure_recovered(project_id)
        with self.locks.exclusive_sync_admin(
            project_id=project_id, operation="人工实物审阅", actor=req.actor or "人类导演", target=task_id
        ) as active_job, self._get_sync_merge_lock(project_id):
            row_now = self.db.get_project_row(project_id)
            if row_now is None:
                raise WorkbenchError("PROJECT_NOT_FOUND", details={"project_id": project_id})
            if json.loads(row_now["l3_state_json"]).get("active_transaction"):
                raise WorkbenchError(
                    "L3_RECOVERY_REQUIRED",
                    layer="l3",
                    meaning="检测到尚未恢复的 L3 事务，禁止提交人工审阅结论。",
                )
            _, _, _, l3 = self.projects.load_all(project_id)
            desired_action = "approved" if req.approved else "rejected"
            replayed = self._decision_replay(
                project_id,
                l3,
                client_request_id=req.client_request_id,
                gate="manual_review",
                action=desired_action,
                target_kind="task",
                target_id=task_id,
            )
            if replayed is not None:
                return replayed
            job_id = self._begin_l3_job(
                project_id,
                operation="L3 任务人工实物复核",
                actor=req.actor or "人类导演",
                target=task_id,
                client_request_id=req.client_request_id,
                active_job_id=str(getattr(active_job, "job_id", "") or ""),
            )
            try:
                reviewed = self._review_task_locked(project_id, task_id, req)
            except Exception as exc:
                self._finish_l3_job(
                    job_id,
                    status="failed",
                    error=str(getattr(exc, "meaning", "") or exc),
                )
                raise
            self._finish_l3_job(
                job_id,
                status="completed",
                summary=f"人工实物审阅{'通过' if req.approved else '退回'} · {task_id}",
            )
            return reviewed

    def _review_task_locked(
        self,
        project_id: str,
        task_id: str,
        req: L3ManualReviewRequest,
    ) -> L3State:
        _, _, _, l3 = self.projects.load_all(project_id)
        task = l3.tasks.get(task_id)
        if task is None:
            raise WorkbenchError(
                "VALIDATION_ERROR",
                layer="l3",
                meaning=f"未找到任务记录: {task_id}",
                details={"task_id": task_id},
            )
        if task.status != "awaiting_manual_review":
            raise WorkbenchError(
                "VALIDATION_ERROR",
                layer="l3",
                meaning=f"任务 {task_id} 当前状态为 {task.status}，只有 awaiting_manual_review 状态才能提交人工实物审阅。",
                details={"task_id": task_id, "status": task.status},
            )
        if task.stale or task.review_status == "stale":
            raise WorkbenchError(
                "VALIDATION_ERROR",
                layer="l3",
                meaning=f"任务 {task_id} 的候选已失效（{task.stale_reason or '候选已过期'}），请重新产出并重新检验后再审阅。",
                details={"task_id": task_id, "stale_reason": task.stale_reason},
            )
        issues, _ = self._candidate_integrity_issues(task)
        if issues:
            self._mark_candidate_stale(project_id, l3, task, issues)
            raise WorkbenchError(
                "VALIDATION_ERROR",
                layer="l3",
                meaning=f"任务 {task_id} 的候选实物校验失败：{'；'.join(issues)}。已标记为失效，请重新产出或重新检验后再审阅。",
                details={"task_id": task_id, "issues": issues},
            )
        if req.candidate_version is not None and int(req.candidate_version) != int(task.candidate_version):
            raise WorkbenchError(
                "VALIDATION_ERROR",
                layer="l3",
                meaning=(
                    f"人工审阅绑定的候选版本不匹配：提交 v{req.candidate_version}，"
                    f"当前待审候选为 v{task.candidate_version}。请刷新后对当前候选作出决定。"
                ),
                details={"task_id": task_id, "candidate_version": task.candidate_version},
            )
        if req.candidate_fingerprint and req.candidate_fingerprint != task.candidate_fingerprint:
            raise WorkbenchError(
                "VALIDATION_ERROR",
                layer="l3",
                meaning="人工审阅绑定的候选指纹与当前待审候选不一致，请刷新后对当前候选作出决定。",
                details={"task_id": task_id},
            )
        note = req.note.strip()
        if not req.approved and not note:
            raise WorkbenchError(
                "VALIDATION_ERROR",
                layer="l3",
                meaning="退回任务必须填写具体原因；人的原始意见会原样进入返工反馈。",
                details={"task_id": task_id},
            )
        actor = req.actor or "人类导演"
        candidate_version = int(task.candidate_version)
        candidate_fingerprint = task.candidate_fingerprint
        spec_version = task.source_spec_version or l3.spec_version or ""
        if not req.approved:
            task.manual_review_note = note
            task.status = "rework"
            task.rework_count += 1
            task.last_feedback = note
            task.review_status = "rejected"
            task.approved_candidate_version = 0
            task.approved_candidate_fingerprint = ""
            self.projects.invalidate_decisions(
                project_id,
                reason=f"任务 {task_id} 的候选 v{candidate_version} 被人工退回",
                gates=["manual_review"],
                target_kinds=["task"],
                target_ids=[task_id],
            )
            self.projects.record_decision(
                project_id,
                gate="manual_review",
                action="rejected",
                target_kind="task",
                target_id=task_id,
                object_version=str(candidate_version),
                object_fingerprint=candidate_fingerprint,
                spec_version=spec_version,
                note=note,
                actor=actor,
                client_request_id=req.client_request_id,
            )
            self.event_bus.emit_event(
                project_id=project_id,
                layer="l3",
                kind="l3_manual_review_rejected",
                actor=actor,
                title=f"实物审阅退回 · {task.title}",
                message=note,
                payload={
                    "task_id": task_id,
                    "group_id": task.group_id,
                    "candidate_id": task.candidate_id,
                    "candidate_version": candidate_version,
                    "candidate_fingerprint": candidate_fingerprint,
                },
            )
            l3 = self._settle_review_overall_status(project_id, l3)
            return self._settle_l3_status(project_id, l3)

        # Approved: bind the decision to the exact candidate version/fingerprint.
        task.manual_review_note = note
        task.status = "passed"
        task.review_status = "approved"
        task.approved_candidate_version = candidate_version
        task.approved_candidate_fingerprint = candidate_fingerprint
        l3 = self.projects.save_l3(project_id, l3)
        try:
            l3 = self._auto_merge_approved_group(project_id, task.group_id)
        except Exception as exc:
            # HUM-08: never leave "approved but not merged/unlocked" behind.
            _, _, _, l3_rb = self.projects.load_all(project_id)
            t_rb = l3_rb.tasks.get(task_id)
            if t_rb is not None:
                t_rb.status = "awaiting_manual_review"
                t_rb.review_status = "awaiting"
                t_rb.manual_review_note = ""
                t_rb.approved_candidate_version = 0
                t_rb.approved_candidate_fingerprint = ""
                l3_rb.status = "AWAITING_MANUAL_REVIEW"
                self.projects.save_l3(project_id, l3_rb)
            cause = str(getattr(exc, "meaning", "") or exc)
            raise WorkbenchError(
                "VALIDATION_ERROR",
                layer="l3",
                meaning=f"任务 {task_id} 的批准未能完成同组合流：{cause}。本次批准已回滚为待审，既有完整版本未受影响。",
                details={"task_id": task_id, "group_id": task.group_id, "cause": cause},
            ) from exc
        self.projects.invalidate_decisions(
            project_id,
            reason=f"任务 {task_id} 候选 v{candidate_version} 产生了新的且有效的人工批准",
            gates=["manual_review"],
            target_kinds=["task"],
            target_ids=[task_id],
        )
        self.projects.record_decision(
            project_id,
            gate="manual_review",
            action="approved",
            target_kind="task",
            target_id=task_id,
            object_version=str(candidate_version),
            object_fingerprint=candidate_fingerprint,
            spec_version=spec_version,
            note=note,
            actor=actor,
            client_request_id=req.client_request_id,
        )
        self.event_bus.emit_event(
            project_id=project_id,
            layer="l3",
            kind="l3_manual_review_approved",
            actor=actor,
            title=f"实物审阅通过 · {task.title}",
            message=note or "人工确认实物合格，已放行。",
            payload={
                "task_id": task_id,
                "group_id": task.group_id,
                "candidate_id": task.candidate_id,
                "candidate_version": candidate_version,
                "candidate_fingerprint": candidate_fingerprint,
            },
        )
        return self._settle_l3_status(project_id, l3)

    def _settle_review_overall_status(self, project_id: str, l3: L3State) -> L3State:
        if any(t.status == "awaiting_manual_review" for t in l3.tasks.values()):
            l3.status = "AWAITING_MANUAL_REVIEW"
        elif l3.status == "AWAITING_MANUAL_REVIEW":
            l3.status = "READY"
        return self.projects.save_l3(project_id, l3)

    def _auto_merge_approved_group(self, project_id: str, group_id: str) -> L3State:
        """HUM-04: merge a group exactly once after every required candidate is approved."""
        row, _, l2, l3 = self.projects.load_all(project_id)
        group_tasks = sorted(
            [t for t in l3.tasks.values() if t.group_id == group_id], key=lambda t: t.task_id
        )
        if not group_tasks:
            return self._settle_l3_status(project_id, l3)
        node = next((n for n in l2.nodes if n.node_id == group_id), None)
        if node is None:
            raise WorkbenchError(
                "VALIDATION_ERROR",
                layer="l3",
                meaning=f"L2 中未找到任务组 {group_id}，无法自动合流。",
                details={"group_id": group_id},
            )
        if node.status == "merged":
            return self._settle_l3_status(project_id, l3)
        for t in group_tasks:
            if t.status == "merged":
                continue
            if (
                t.status != "passed"
                or t.stale
                or t.review_status != "approved"
                or not t.candidate_id
                or t.approved_candidate_version != t.candidate_version
                or t.approved_candidate_fingerprint != t.candidate_fingerprint
            ):
                # Other required candidates are still awaiting / reworking.
                return self._settle_l3_status(project_id, l3)
            issues, _ = self._candidate_integrity_issues(t)
            if issues:
                self._mark_candidate_stale(project_id, l3, t, issues)
                raise WorkbenchError(
                    "VALIDATION_ERROR",
                    layer="l3",
                    meaning=f"任务 {t.task_id} 的候选实物在合流前校验失败：{'；'.join(issues)}。已标记失效，请重新产出并检验。",
                    details={"task_id": t.task_id, "issues": issues},
                )
        if node.kind not in ("foundation", "pilot_slice", "feature_slice"):
            return self._settle_l3_status(project_id, l3)
        pkg = self.l2_engine.build_wave_task_package(project_id, group_id)
        specs_by_id = {spec.task_id: spec for spec in pkg.tasks}
        for t in group_tasks:
            if t.task_id not in specs_by_id:
                raise WorkbenchError(
                    "VALIDATION_ERROR",
                    layer="l3",
                    meaning=f"任务组 {group_id} 的候选与当前任务包不一致（缺失任务 {t.task_id}），无法自动合流，请重新产出。",
                    details={"group_id": group_id},
                )
        active_tasks: list[tuple[Any, TaskExecutionRecord, bool]] = []
        for spec in pkg.tasks:
            rec = l3.tasks.get(spec.task_id)
            if rec is None:
                raise WorkbenchError(
                    "VALIDATION_ERROR",
                    layer="l3",
                    meaning=f"任务组 {group_id} 缺少任务记录 {spec.task_id}，无法自动合流，请重新产出。",
                    details={"group_id": group_id},
                )
            active_tasks.append((spec, rec, True))
        base_task = next(
            (t for t in group_tasks if t.candidate_id and Path(t.candidate_dir).is_dir()), None
        )
        if base_task is None:
            raise WorkbenchError(
                "VALIDATION_ERROR",
                layer="l3",
                meaning=f"任务组 {group_id} 的候选实物目录缺失，无法自动合流，请重新产出并检验。",
                details={"group_id": group_id},
            )
        live_workspace = self._workspace_dir(project_id, l3)
        engine_id = l3.engine_id or l2.selected_engine or pkg.engine_id
        engine = self._get_engine_plugin(engine_id)
        platform_paths = self._platform_managed_paths(engine, engine_id)
        execution_mode = str(row.get("execution_mode") or "real")
        import tempfile as _tempfile

        base_dir = Path(base_task.candidate_dir)
        with _tempfile.TemporaryDirectory(prefix=f"l3_automerge_{group_id}_") as tmp:
            sandbox = Path(tmp) / "workspace"
            copy_workspace_to_sandbox(base_dir, sandbox)
            live_hashes = snapshot_tree_hashes(live_workspace)
            sandbox_hashes = snapshot_tree_hashes(sandbox)
            changed_files = sorted(
                rel for rel, digest in sandbox_hashes.items() if live_hashes.get(rel) != digest
            )
            mech_checks = self._run_mechanical_checks(
                sandbox_dir=sandbox,
                changed_files=changed_files,
                pkg=pkg,
                platform_paths=platform_paths,
                execution_mode=execution_mode,
            )
            failed = [c for c in mech_checks if not c.passed]
            if failed:
                detail = "；".join(f"{c.name}: {c.detail}" for c in failed)
                for _, rec, _ in active_tasks:
                    if rec.status in ("passed", "awaiting_manual_review"):
                        rec.status = "rework"
                        rec.review_status = "stale"
                        rec.stale = True
                        rec.stale_reason = f"组合自动校验失败：{detail}"[:500]
                l3.status = "BLOCKED"
                self.projects.save_l3(project_id, l3)
                raise WorkbenchError(
                    "VALIDATION_ERROR",
                    layer="l3",
                    meaning=f"同组候选全部获批，但最终组合未通过自动校验：{detail}。未合流，请重新产出并检验。",
                    details={"group_id": group_id, "failed_checks": [c.name for c in failed]},
                )
            l3, receipt, _preview, _seam = self._await_sync(
                self._commit_merge_transaction(
                    project_id=project_id,
                    workspace=live_workspace,
                    sandbox_dir=sandbox,
                    changed_files=changed_files,
                    pkg=pkg,
                    active_tasks=active_tasks,
                    engine=engine,
                    engine_id=engine_id,
                    platform_paths=platform_paths,
                    last_mech_checks=mech_checks,
                    last_qa=None,
                    elapsed_min=0.0,
                    lock_held=True,
                )
            )
            if not receipt.merged:
                raise WorkbenchError(
                    "VALIDATION_ERROR",
                    layer="l3",
                    meaning=f"任务组 {group_id} 自动合流未完成：{receipt.error_summary or '未通过合流校验'}",
                    details={"group_id": group_id},
                )
            self.event_bus.emit_event(
                project_id=project_id,
                layer="l3",
                kind="l3_group_auto_merged_after_review",
                actor="L3 合流执行器",
                title=f"同组候选全部获批，已自动合流 · {pkg.title}",
                message="所有必需候选均已人工批准且组合自动校验通过，已生成回执并解锁下游。",
                payload={
                    "group_id": group_id,
                    "receipt_id": receipt.receipt_id,
                    "snapshot_version": receipt.snapshot_version,
                    "artifact_version": receipt.artifact_version,
                    "workspace_fingerprint": receipt.workspace_fingerprint,
                    "merged_candidate_ids": receipt.merged_candidate_ids,
                },
            )
        return self._settle_l3_status(project_id, l3)

    def rollback_task(
        self,
        project_id: str,
        task_id: str,
        req: L3RollbackTaskRequest,
    ) -> L3State:
        """HUM-03/07, CON-02/06: roll back one task to a historical snapshot with a durable job+decision."""
        self._ensure_recovered(project_id)
        _, _, _l2_probe, l3_probe = self.projects.load_all(project_id)
        replayed = self._decision_replay(
            project_id,
            l3_probe,
            client_request_id=req.client_request_id,
            gate="rollback",
            action="rolled_back",
            target_kind="task",
            target_id=task_id,
        )
        if replayed is not None:
            return replayed
        self._ensure_recovery_resolved(project_id, l3_probe)
        job_id = self._begin_l3_job(
            project_id,
            operation="任务版本回滚",
            actor=req.actor or "版本回滚",
            target=task_id,
            client_request_id=req.client_request_id,
        )
        try:
            result = self._rollback_task_locked(project_id, task_id, req)
        except Exception as exc:
            self._finish_l3_job(job_id, status="failed", error=str(getattr(exc, "meaning", "") or exc))
            raise
        self._finish_l3_job(
            job_id,
            status="completed",
            summary=f"任务 {task_id} 已回滚至 v{req.version}，作品版本 r{result.artifact_version}",
        )
        return result

    def _rollback_task_locked(
        self,
        project_id: str,
        task_id: str,
        req: L3RollbackTaskRequest,
    ) -> L3State:
        self._ensure_recovered(project_id)
        with self.locks.exclusive_sync_admin(
            project_id=project_id, operation="任务版本回滚", actor="版本回滚"
        ), self._get_sync_merge_lock(project_id):
            row_now = self.db.get_project_row(project_id)
            if row_now is None:
                raise WorkbenchError("PROJECT_NOT_FOUND", details={"project_id": project_id})
            if json.loads(row_now["l3_state_json"]).get("active_transaction"):
                raise WorkbenchError(
                    "L3_RECOVERY_REQUIRED",
                    layer="l3",
                    meaning="检测到尚未恢复的 L3 事务，禁止执行回滚。",
                )
            _, _, l2, l3 = self.projects.load_all(project_id)
            task = l3.tasks.get(task_id)
            if task is None:
                raise WorkbenchError(
                    "VALIDATION_ERROR",
                    layer="l3",
                    meaning=f"未找到任务记录: {task_id}",
                    details={"task_id": task_id},
                )
            if l2.status == "RELEASED" or l3.status == "RELEASED":
                raise WorkbenchError(
                    "VALIDATION_ERROR",
                    layer="l3",
                    meaning="项目已正式封版交付，不能直接回滚已交付产物；请先发起新的返工或修订。",
                    details={"project_id": project_id},
                )
            if task.status not in ("merged", "passed"):
                raise WorkbenchError(
                    "VALIDATION_ERROR",
                    layer="l3",
                    meaning=f"任务 {task_id} 当前状态为 {task.status}，仅已合流或已通过的任务允许回滚到历史版本。",
                    details={"task_id": task_id, "status": task.status},
                )
            if req.version == task.current_version:
                raise WorkbenchError(
                    "VALIDATION_ERROR",
                    layer="l3",
                    meaning=f"v{req.version} 已是任务 {task_id} 的当前版本，无需回滚。",
                    details={"task_id": task_id, "version": req.version},
                )
            version_dir = self.settings.history_dir / project_id / task.group_id / task_id / f"v{req.version}"
            if not version_dir.is_dir():
                raise WorkbenchError(
                    "VALIDATION_ERROR",
                    layer="l3",
                    meaning=f"未找到任务 {task_id} 的历史快照版本 v{req.version}。",
                    details={"task_id": task_id, "version": req.version},
                )

            workspace = self._workspace_dir(project_id, l3)
            workspace.mkdir(parents=True, exist_ok=True)
            engine_id = l3.engine_id or l2.selected_engine or "html5_web"
            engine = self._get_engine_plugin(engine_id)

            target_files: list[str] = []
            for src in version_dir.rglob("*"):
                if not src.is_file():
                    continue
                rel = src.relative_to(version_dir)
                if _should_ignore_rel(rel.parts):
                    continue
                rel_posix = rel.as_posix()
                if not _is_safe_rel_path(rel_posix):
                    raise WorkbenchError(
                        "VALIDATION_ERROR",
                        layer="l3",
                        meaning=f"历史快照包含非法路径：{rel_posix}",
                    )
                target_files.append(rel_posix)
            target_files = sorted(set(target_files))

            txid = f"tx_{uuid.uuid4().hex[:12]}"
            tx_dir = self._transactions_root(project_id) / txid
            candidate_dir = tx_dir / "candidate"
            journal_started = False
            invalidated_descendants: list[str] = []
            try:
                tx_dir.mkdir(parents=True, exist_ok=True)
                copy_workspace_to_sandbox(workspace, candidate_dir)

                foreign_paths = {
                    _normalize_rel_posix(str(f))
                    for other in l3.tasks.values()
                    if other.task_id != task_id and other.status == "merged"
                    for f in (other.files_written or [])
                }
                for rel in target_files:
                    if rel == "asset_manifest.json":
                        continue
                    atomic_copy_file(version_dir / rel, candidate_dir / rel)

                if "asset_manifest.json" in target_files:
                    old_manifest = read_json_safe(version_dir / "asset_manifest.json") or {}
                    current_manifest = read_json_safe(candidate_dir / "asset_manifest.json") or {}
                    new_manifest = json.loads(json.dumps(current_manifest))
                    if not isinstance(new_manifest.get("assets"), dict):
                        new_manifest["assets"] = {}
                    old_assets = old_manifest.get("assets") if isinstance(old_manifest.get("assets"), dict) else {}
                    for aid in task.asset_ids:
                        if aid in old_assets:
                            entry = old_assets[aid]
                            if isinstance(entry, dict) and entry.get("path"):
                                old_path = _normalize_rel_posix(str(entry["path"]))
                                if old_path in foreign_paths:
                                    raise WorkbenchError(
                                        "VALIDATION_ERROR",
                                        layer="l3",
                                        meaning=f"回滚资产 {aid} 的旧路径 {old_path} 已被其他已合流任务占用，拒绝覆盖。",
                                        details={"asset_id": aid, "path": old_path},
                                    )
                            new_manifest["assets"][aid] = entry
                        elif aid in new_manifest["assets"]:
                            new_manifest["assets"].pop(aid, None)
                    atomic_write_text(
                        candidate_dir / "asset_manifest.json",
                        json.dumps(new_manifest, ensure_ascii=False, indent=2) + "\n",
                    )

                # Files introduced by later versions of this same task must not linger.
                newer_files: set[str] = set()
                for hv in task.history_versions:
                    if hv <= req.version:
                        continue
                    hd = self.settings.history_dir / project_id / task.group_id / task_id / f"v{hv}"
                    if not hd.is_dir():
                        continue
                    for src in hd.rglob("*"):
                        if not src.is_file():
                            continue
                        rel = src.relative_to(hd).as_posix()
                        if (
                            rel not in target_files
                            and rel not in ("asset_manifest.json", "index.html")
                            and not _should_ignore_rel(Path(rel).parts)
                        ):
                            newer_files.add(rel)
                for rel in sorted(newer_files):
                    if not _is_safe_rel_path(rel) or rel in foreign_paths:
                        continue
                    cf = candidate_dir / rel
                    if cf.is_file():
                        cf.unlink()

                if (candidate_dir / "index.html").exists():
                    wire_html5_module_scripts(candidate_dir / "index.html", candidate_dir)
                preview = self._prepare_preview(engine, candidate_dir, project_id)
                base_fp = compute_workspace_fingerprint(workspace)
                target_fp = compute_workspace_fingerprint(candidate_dir)
                live_hashes = snapshot_tree_hashes(workspace)
                candidate_hashes = snapshot_tree_hashes(candidate_dir)
                diff = sorted(
                    path
                    for path in set(live_hashes) | set(candidate_hashes)
                    if live_hashes.get(path) != candidate_hashes.get(path)
                )
                new_artifact_version = (
                    max(1, int(l3.artifact_version) + 1) if diff else int(l3.artifact_version)
                )

                backup_dir = tx_dir / "backup"
                created_files: list[str] = []
                for rel in diff:
                    live_file = workspace / rel
                    if live_file.is_file():
                        atomic_copy_file(live_file, backup_dir / rel)
                    else:
                        created_files.append(rel)
                atomic_write_text(
                    tx_dir / "before_l2.json",
                    json.dumps(l2.model_dump(mode="json"), ensure_ascii=False),
                )
                atomic_write_text(
                    tx_dir / "before_l3.json",
                    json.dumps(l3.model_dump(mode="json"), ensure_ascii=False),
                )
                now_iso = utc_now_iso()
                tx = L3Transaction(
                    transaction_id=txid,
                    kind="rollback",
                    status="prepared",
                    group_id=task.group_id,
                    task_id=task_id,
                    target_version=req.version,
                    base_artifact_version=int(l3.artifact_version),
                    target_artifact_version=new_artifact_version,
                    base_fingerprint=base_fp,
                    target_fingerprint=target_fp,
                    backup_dir=str(backup_dir),
                    affected_files=diff,
                    created_files=created_files,
                    before_l2_revision=int(l2.revision),
                    before_l3_revision=int(l3.revision),
                    created_at=now_iso,
                    updated_at=now_iso,
                )
                l3.active_transaction = tx
                l3 = self.projects.save_l3(project_id, l3)
                journal_started = True

                for rel in diff:
                    src_file = candidate_dir / rel
                    dst_file = workspace / rel
                    if src_file.is_file():
                        atomic_copy_file(src_file, dst_file)
                    elif dst_file.exists():
                        dst_file.unlink()
                actual_fp = compute_workspace_fingerprint(workspace)
                if actual_fp != target_fp:
                    raise RuntimeError("回滚后工作区指纹与已校验候选不一致")

                task.current_version = req.version
                task.files_written = target_files or task.files_written
                task.accepted_artifact_version = new_artifact_version
                l3.artifact_version = new_artifact_version
                l3.workspace_fingerprint = target_fp
                l3.last_committed_tx_id = txid
                l3.active_transaction = None
                l3.final_report = None
                l3.preview_ready = preview.ready
                l3.preview_url = preview.preview_url or (
                    self._preview_url(project_id, "index.html")
                    if (workspace / "index.html").exists()
                    else ""
                )
                l3.preview_key = preview.preview_key or compute_preview_key(workspace)
                invalidated_descendants = self._invalidate_group_descendants(l2, l3, task.group_id)
                if l2.status == "AWAITING_RELEASE":
                    l2.status = "RUNNING"
                self.projects.save_l2_l3_transaction(project_id, l2, l3, current_layer="l3")
                self.projects.invalidate_decisions(
                    project_id,
                    reason=f"任务 {task_id} 回滚至 v{req.version}，先前对旧候选的人工批准已失效",
                    gates=["manual_review"],
                    target_kinds=["task"],
                    target_ids=[task_id],
                )
                self.projects.invalidate_decisions(
                    project_id,
                    reason=f"任务 {task_id} 回滚至 v{req.version}，当前交付物已变化，旧封版审批失效",
                    gates=["gate_release"],
                )
                self.projects.record_decision(
                    project_id,
                    gate="rollback",
                    action="rolled_back",
                    target_kind="task",
                    target_id=task_id,
                    object_version=f"v{req.version}",
                    object_fingerprint=target_fp,
                    spec_version=l2.spec_version or l3.spec_version,
                    note=req.note.strip() or f"人工将任务 {task_id} 回滚至历史版本 v{req.version}",
                    actor=req.actor or "人类导演",
                    client_request_id=req.client_request_id,
                )
                try:
                    safe_rmtree(tx_dir)
                except Exception:
                    logger.warning("committed L3 rollback cleanup failed: %s", txid, exc_info=True)
                self.event_bus.emit_event(
                    project_id=project_id,
                    layer="l3",
                    kind="l3_task_rolled_back",
                    actor="版本回滚",
                    title=f"已回滚 {task.title} 至 v{req.version}",
                    message=(
                        f"已原子恢复 {len(target_files)} 个快照文件、更新 {len(diff)} 个工作区文件"
                        f"并刷新试玩预览键（作品版本 r{new_artifact_version}）。"
                    ),
                    payload={
                        "task_id": task_id,
                        "group_id": task.group_id,
                        "version": req.version,
                        "restored_files": target_files,
                        "affected_files": diff,
                        "artifact_version": new_artifact_version,
                        "transaction_id": txid,
                        "preview_key": l3.preview_key,
                        "invalidated_descendants": invalidated_descendants,
                    },
                )
                return self._settle_l3_status(project_id, l3)
            except WorkbenchError:
                if journal_started:
                    try:
                        self._recover_active_transaction_locked(project_id)
                    except Exception:
                        logger.exception("rollback after failed L3 rollback failed for %s tx=%s", project_id, txid)
                else:
                    try:
                        safe_rmtree(tx_dir)
                    except Exception:
                        pass
                raise
            except Exception:
                if journal_started:
                    try:
                        self._recover_active_transaction_locked(project_id)
                    except Exception:
                        logger.exception("rollback after failed L3 rollback failed for %s tx=%s", project_id, txid)
                else:
                    try:
                        safe_rmtree(tx_dir)
                    except Exception:
                        pass
                raise

    def list_artifacts(self, project_id: str) -> L3ArtifactListResponse:
        _, _, _, l3 = self.projects.load_all(project_id)
        workspace = self._workspace_dir(project_id, l3)
        if not workspace.exists():
            return L3ArtifactListResponse(project_id=project_id, items=[])

        file_to_task: dict[str, TaskExecutionRecord] = {}
        for task in l3.tasks.values():
            for fp in task.files_written:
                file_to_task[_normalize_rel_posix(fp)] = task

        manifest = read_json_safe(workspace / "asset_manifest.json") or {}
        assets_map = manifest.get("assets") if isinstance(manifest.get("assets"), dict) else {}
        path_to_asset: dict[str, str] = {}
        for asset_id, entry in assets_map.items():
            if isinstance(entry, dict) and entry.get("path"):
                path_to_asset[_normalize_rel_posix(str(entry["path"]))] = str(asset_id)

        items: list[ArtifactEntry] = []
        for path in sorted(workspace.rglob("*"), key=lambda p: p.as_posix()):
            if not path.is_file():
                continue
            rel = path.relative_to(workspace)
            if _should_ignore_rel(rel.parts):
                continue
            rel_posix = rel.as_posix()
            owner = file_to_task.get(rel_posix)
            kind = classify_artifact_kind(rel_posix)
            items.append(
                ArtifactEntry(
                    rel_path=rel_posix,
                    kind=kind,  # type: ignore[arg-type]
                    size_bytes=path.stat().st_size,
                    group_id=owner.group_id if owner else "",
                    task_id=owner.task_id if owner else "",
                    asset_id=path_to_asset.get(rel_posix, ""),
                    preview_url=self._preview_url(project_id, rel_posix),
                    versions=list(owner.history_versions) if owner else [],
                )
            )
        return L3ArtifactListResponse(project_id=project_id, items=items)

    def read_artifact_content(self, project_id: str, rel_path: str) -> L3ArtifactContentResponse:
        _, _, _, l3 = self.projects.load_all(project_id)
        norm = _normalize_rel_posix(rel_path)
        if not _is_safe_rel_path(norm):
            raise WorkbenchError(
                "VALIDATION_ERROR",
                layer="l3",
                meaning="非法的产物相对路径，已拦截路径穿越。",
                details={"rel_path": rel_path},
            )
        workspace = self._workspace_dir(project_id, l3).resolve()
        target = (workspace / norm).resolve()
        try:
            target.relative_to(workspace)
        except ValueError as exc:
            raise WorkbenchError(
                "VALIDATION_ERROR",
                layer="l3",
                meaning="请求文件超出项目工作区范围。",
                details={"rel_path": rel_path},
            ) from exc
        if not target.exists() or not target.is_file():
            raise WorkbenchError(
                "VALIDATION_ERROR",
                layer="l3",
                meaning=f"产物文件不存在: {norm}",
                details={"rel_path": norm},
            )
        kind = classify_artifact_kind(norm)
        if kind == "wav":
            data = target.read_bytes()
            content = f"[WAV binary: {len(data)} bytes]"
        else:
            content = target.read_text(encoding="utf-8", errors="replace")
        return L3ArtifactContentResponse(
            project_id=project_id,
            rel_path=norm,
            kind=kind,
            content=content,
        )

    async def run_final_verify(self, project_id: str) -> L3State:
        self._ensure_recovered(project_id)
        _, _, _l2_probe, l3_probe = self.projects.load_all(project_id)
        if l3_probe.status == "RELEASED":
            return l3_probe
        async with self.locks.exclusive_job(
            project_id=project_id,
            layer="l3",
            operation="L3 总终验与无头真实运行硬门",
            actor="独立终验官",
        ) as active_job:
            _, _, _, l3 = self.projects.load_all(project_id)
            if l3.status == "RELEASED":
                return l3
            self._ensure_recovery_resolved(project_id, l3)
            job_id = self._begin_l3_job(
                project_id,
                operation="L3 总终验与无头真实运行硬门",
                actor="独立终验官",
                target="l3-final",
                active_job_id=str(getattr(active_job, "job_id", "") or ""),
            )
            try:
                result = await self._do_final_verify(project_id)
            except Exception as exc:
                self._finish_l3_job(
                    job_id, status="failed", error=str(getattr(exc, "meaning", "") or exc)
                )
                raise
            verdict = result.final_report.verdict_truth if result.final_report else "none"
            self._finish_l3_job(
                job_id,
                status="completed",
                summary=(
                    f"总终验结束：{result.status}（verdict_truth={verdict}，"
                    f"作品版本 r{result.artifact_version}）"
                ),
            )
            _, _, _, fresh = self.projects.load_all(project_id)
            return fresh

    def gate_release(self, project_id: str, req: L3GateReleaseRequest) -> L3State:
        """HUM-02/03/06/07, ST-04/06, CON-02/05/06/07: gate 4 release decision."""
        self._ensure_recovered(project_id)
        with self.locks.exclusive_sync_admin(
            project_id=project_id, operation="门禁 4 封版决定", actor=req.actor or "人类导演"
        ) as active_job, self._get_sync_merge_lock(project_id):
            row_now = self.db.get_project_row(project_id)
            if row_now is None:
                raise WorkbenchError("PROJECT_NOT_FOUND", details={"project_id": project_id})
            if json.loads(row_now["l3_state_json"]).get("active_transaction"):
                raise WorkbenchError(
                    "L3_RECOVERY_REQUIRED",
                    layer="l3",
                    meaning="检测到尚未恢复的 L3 事务，禁止执行封版或打回。",
                )
            _, _, l2, l3 = self.projects.load_all(project_id)
            desired_action = "released" if req.approved else "rejected"
            replayed = self._decision_replay(
                project_id,
                l3,
                client_request_id=req.client_request_id,
                gate="gate_release",
                action=desired_action,
                target_kind="release",
                target_id=project_id,
            )
            if replayed is not None:
                return replayed
            if l2.status == "RELEASED" or l3.status == "RELEASED":
                raise WorkbenchError(
                    "VALIDATION_ERROR",
                    layer="l3",
                    meaning="项目已正式封版，不能重复审批或打回。",
                    details={"project_id": project_id},
                )
            self._ensure_recovery_resolved(project_id, l3)
            job_id = self._begin_l3_job(
                project_id,
                operation="门禁 4 封版决定",
                actor=req.actor or "人类导演",
                target="门禁 4",
                client_request_id=req.client_request_id,
                active_job_id=str(getattr(active_job, "job_id", "") or ""),
            )
            try:
                result = self._gate_release_locked(project_id, req, l2, l3, row_now)
            except Exception as exc:
                self._finish_l3_job(
                    job_id, status="failed", error=str(getattr(exc, "meaning", "") or exc)
                )
                raise
            self._finish_l3_job(
                job_id,
                status="completed",
                summary=(
                    f"门禁 4 封版决定：{'正式封版' if req.approved else '打回返工'}，状态 {result.status}"
                ),
            )
            return result

    def _gate_release_locked(
        self,
        project_id: str,
        req: L3GateReleaseRequest,
        l2: L2State,
        l3: L3State,
        row_now: dict[str, Any],
    ) -> L3State:
        actor = req.actor or "人类导演"
        workspace = self._workspace_dir(project_id, l3)
        if req.approved:
            report = l3.final_report
            if report is None:
                raise WorkbenchError(
                    "L3_RELEASE_GATE_BLOCKED",
                    layer="l3",
                    meaning="尚未产出最终终验报告，不存在可封版的待审交付物。",
                    details={"blocking_issues": ["尚未执行总终验"]},
                )
            if not report.release_ready or not report.hard_gate_passed or not report.independent_qa_passed:
                issues = list(report.blocking_issues) or ["终验可玩硬门尚未通过"]
                raise WorkbenchError(
                    "L3_RELEASE_GATE_BLOCKED",
                    layer="l3",
                    meaning="终验可玩硬门尚未通过，禁止封版发布。",
                    details={"blocking_issues": issues},
                )
            actual_fp = compute_workspace_fingerprint(workspace) if workspace.is_dir() else ""
            digest = hashlib.sha256()
            for rel, file_hash in sorted(snapshot_tree_hashes(workspace).items()):
                digest.update(f"{rel}:{file_hash}\n".encode("utf-8"))
            actual_digest = digest.hexdigest()
            current_spec = l2.spec_version or l3.spec_version or ""
            current_revision = l2.current_revision_id or l3.revision_id or ""
            # ST-06: only complete, current, release-ready candidates may be released.
            readiness_issues: list[str] = []
            if l2.status != "AWAITING_RELEASE":
                readiness_issues.append(f"L2 当前状态为 {l2.status}，尚未进入待封版状态。")
            for node in l2.nodes:
                if node.status == "cut":
                    continue
                if node.kind in ("foundation", "pilot_slice", "feature_slice"):
                    if node.status != "merged":
                        readiness_issues.append(f"切片 {node.node_id} 尚未合流（{node.status}）。")
                elif node.status in ("running", "dirty", "blocked", "awaiting_inspect"):
                    readiness_issues.append(f"节点 {node.node_id} 尚未完成（{node.status}）。")
            for task in l3.tasks.values():
                if task.status not in ("merged", "passed"):
                    readiness_issues.append(f"任务 {task.task_id} 尚未完成（{task.status}）。")
                if task.stale:
                    readiness_issues.append(f"任务 {task.task_id} 的最新候选已过期，需要重新产出与验收。")
            if readiness_issues:
                raise WorkbenchError(
                    "L3_RELEASE_GATE_BLOCKED",
                    layer="l3",
                    meaning="存在未生产/返工中/待人工检验/被阻断/待裁决/过期节点或任务，禁止终验封版。",
                    details={"blocking_issues": readiness_issues},
                )
            # HUM-02/06: the report must still describe the exact current delivery + spec.
            binding_issues: list[str] = []
            if int(report.artifact_version) != int(l3.artifact_version):
                binding_issues.append(
                    f"终验报告绑定作品版本 r{report.artifact_version}，当前已是 r{l3.artifact_version}。"
                )
            if not report.workspace_fingerprint or report.workspace_fingerprint != actual_fp:
                binding_issues.append("当前工作区指纹与终验报告不一致，终验后文件可能被修改。")
            if l3.workspace_fingerprint != actual_fp:
                binding_issues.append("当前工作区指纹与最近一次已提交合流不一致。")
            if not report.evidence_digest or report.evidence_digest != actual_digest:
                binding_issues.append("当前产物证据摘要与终验报告不一致。")
            if not report.spec_version or report.spec_version != current_spec:
                binding_issues.append(
                    f"终验报告绑定的策划版本 {report.spec_version or '（缺失）'} "
                    f"与当前策划版本 {current_spec or '（缺失）'} 不一致。"
                )
            if current_revision and report.revision_id and report.revision_id != current_revision:
                binding_issues.append(
                    f"终验报告绑定的策划修订 {report.revision_id} 与当前修订 {current_revision} 不一致。"
                )
            if binding_issues:
                report.release_ready = False
                report.blocking_issues = [*report.blocking_issues, *binding_issues]
                l3.final_report = report
                l3.status = "BLOCKED"
                self.projects.save_l3(project_id, l3, current_layer="l3", status="blocked")
                raise WorkbenchError(
                    "L3_RELEASE_GATE_BLOCKED",
                    layer="l3",
                    meaning="终验报告已过期：产物或工作区在终验后发生变化，禁止按旧结论封版，必须重新总终验。",
                    details={"blocking_issues": binding_issues},
                )
            # HUM-02: the human click must carry the exact object being approved.
            request_issues: list[str] = []
            req_version = req.artifact_version
            if req_version is None or int(req_version) != int(l3.artifact_version):
                request_issues.append(
                    f"封版确认绑定的作品版本 {req_version if req_version is not None else '（缺失）'} "
                    f"与当前 r{l3.artifact_version} 不一致。"
                )
            if not req.workspace_fingerprint or req.workspace_fingerprint != actual_fp:
                request_issues.append("封版确认缺少当前工作区指纹或指纹不一致。")
            if not req.evidence_digest or req.evidence_digest != actual_digest:
                request_issues.append("封版确认缺少当前终验证据摘要或摘要不一致。")
            if not req.spec_version or req.spec_version != current_spec:
                request_issues.append(
                    f"封版确认绑定的策划版本 {req.spec_version or '（缺失）'} "
                    f"与当前 {current_spec or '（缺失）'} 不一致。"
                )
            if request_issues:
                raise WorkbenchError(
                    "L3_RELEASE_GATE_BLOCKED",
                    layer="l3",
                    meaning="提交的封版确认与当前交付物或终验报告不一致（版本/指纹/证据摘要/策划版本），已拒绝且未修改状态。",
                    details={"blocking_issues": request_issues},
                )
            # HUM-06: mock verification is rehearsal only and must never pass as real delivery.
            if self._is_mock_project(row_now) or report.verdict_truth == "mock":
                raise WorkbenchError(
                    "L3_RELEASE_GATE_BLOCKED",
                    layer="l3",
                    meaning=(
                        "当前终验基于模拟/离线演示结果（verdict_truth=mock），只用于演练，不得冒充真实交付；"
                        "正式封版必须建立在真实可玩证据与真实引擎实测之上（verdict_truth=real）。"
                    ),
                    details={
                        "verdict_truth": report.verdict_truth,
                        "execution_mode": row_now.get("execution_mode"),
                    },
                )
            if report.verdict_truth != "real":
                raise WorkbenchError(
                    "L3_RELEASE_GATE_BLOCKED",
                    layer="l3",
                    meaning="终验报告的验收真相不是真实引擎实测（verdict_truth 非 real），禁止正式封版。",
                    details={"verdict_truth": report.verdict_truth},
                )
            l3.status = "RELEASED"
            l3.released_at = utc_now_iso()
            l3.release_note = req.note.strip()
            l3.spec_version = current_spec
            l3.revision_id = current_revision
            l3.released_artifact_version = int(l3.artifact_version)
            l3.released_workspace_fingerprint = actual_fp
            l3.released_evidence_digest = actual_digest
            l2.status = "RELEASED"
            self.projects.save_l2_l3_transaction(project_id, l2, l3, current_layer="l3")
            self.projects.record_decision(
                project_id,
                gate="gate_release",
                action="released",
                target_kind="release",
                target_id=project_id,
                object_version=str(int(l3.artifact_version)),
                object_fingerprint=actual_fp,
                spec_version=current_spec,
                report_verified_at=report.verified_at,
                note=req.note.strip() or "人工核验当前交付物与终验报告后正式封版",
                actor=actor,
                client_request_id=req.client_request_id,
            )
            self.event_bus.emit_event(
                project_id=project_id,
                layer="l3",
                kind="l3_released",
                actor=actor,
                title="正式封版交付",
                message=(
                    f"游戏已通过门禁 4 正式封版（验收真相: {report.verdict_truth}，"
                    f"作品版本 r{l3.artifact_version}，指纹 {actual_fp[:12]}）。"
                ),
                payload={
                    "verdict_truth": report.verdict_truth,
                    "note": l3.release_note,
                    "artifact_version": int(l3.artifact_version),
                    "workspace_fingerprint": actual_fp,
                    "evidence_digest": actual_digest,
                    "spec_version": current_spec,
                    "report_verified_at": report.verified_at,
                },
            )
            return l3

        # Rejection -> route specified groups (or all feature/pilot slices) back for targeted rework
        report = l3.final_report
        if report is None:
            raise WorkbenchError(
                "VALIDATION_ERROR",
                layer="l3",
                meaning="尚未产出最终终验报告，不存在可打回的待审对象。",
                details={"project_id": project_id},
            )
        note = req.note.strip()
        if not note:
            raise WorkbenchError(
                "VALIDATION_ERROR",
                layer="l3",
                meaning="打回返工必须填写具体原因，人的原始意见会原样进入返工反馈。",
                details={"project_id": project_id},
            )
        target_ids = set(req.rework_group_ids)
        if not target_ids:
            target_ids = {n.node_id for n in l2.nodes if n.kind in ("pilot_slice", "feature_slice")}
        known_ids = {n.node_id for n in l2.nodes}
        if not target_ids.issubset(known_ids):
            raise WorkbenchError(
                "VALIDATION_ERROR",
                layer="l3",
                meaning=f"返工节点不存在: {sorted(target_ids - known_ids)}",
                details={"unknown_group_ids": sorted(target_ids - known_ids)},
            )

        for node in l2.nodes:
            if node.node_id in target_ids:
                node.status = "ready"
            elif node.kind in ("integration_check", "final_release"):
                node.status = "pending"
            elif node.status == "merged" and node.node_id not in target_ids:
                # Unrelated upstream slices stay merged; only special final nodes reset above.
                pass

        stale_at = utc_now_iso()
        for task in l3.tasks.values():
            if task.group_id in target_ids:
                task.status = "rework"
                task.rework_count += 1
                task.last_feedback = note
                if task.candidate_id:
                    task.review_status = "stale"
                    task.stale = True
                    task.stale_reason = f"门禁 4 打回返工：{note}"[:500]
                    task.stale_since = task.stale_since or stale_at
                task.approved_candidate_version = 0
                task.approved_candidate_fingerprint = ""
                task.open_tweak_order_id = ""
                task.execution_mode = "standard"

        l2.status = "RUNNING"
        l3.status = "READY"
        l3.final_report = None
        self.projects.save_l2_l3_transaction(project_id, l2, l3, current_layer="l3")
        self.projects.invalidate_decisions(
            project_id,
            reason=f"门禁 4 打回返工：{note}"[:500],
            gates=["gate_release"],
        )
        self.projects.invalidate_decisions(
            project_id,
            reason=f"门禁 4 打回返工，相关切片需重新产出与验收：{note}"[:500],
            gates=["manual_review"],
            target_kinds=["task"],
            target_ids=[t.task_id for t in l3.tasks.values() if t.group_id in target_ids],
        )
        self.projects.record_decision(
            project_id,
            gate="gate_release",
            action="rejected",
            target_kind="release",
            target_id=project_id,
            object_version=str(int(report.artifact_version)),
            object_fingerprint=report.workspace_fingerprint,
            spec_version=report.spec_version or l2.spec_version or "",
            report_verified_at=report.verified_at,
            note=note,
            actor=actor,
            client_request_id=req.client_request_id,
        )
        self.event_bus.emit_event(
            project_id=project_id,
            layer="l3",
            kind="l3_release_rejected",
            actor=actor,
            title="门禁 4 打回返工",
            message=f"已将 {sorted(target_ids)} 退回返工：{note}",
            payload={"rework_group_ids": sorted(target_ids), "report_verified_at": report.verified_at},
        )
        return l3

    # ------------------------------------------------------------------
    # Internal group execution, checks, QA, atomic merge, final verify
    # ------------------------------------------------------------------

    def _next_ready_packages(self, project_id: str) -> list[WaveTaskPackage]:
        res = self.l2_engine.next_ready_wave_packages(project_id)
        return list(res) if res else []

    async def _ingest_receipt(self, project_id: str, receipt: MergeAndVerifyReceipt) -> None:
        fn = self.l2_engine.ingest_l3_receipt
        res = fn(project_id, receipt)
        if inspect.isawaitable(res):
            await res

    def _ensure_task_record(self, l3: L3State, task_spec: Any) -> TaskExecutionRecord:
        existing = l3.tasks.get(task_spec.task_id)
        if existing is None:
            existing = TaskExecutionRecord(
                task_id=task_spec.task_id,
                group_id=task_spec.group_id,
                discipline=task_spec.discipline,
                title=task_spec.title,
                asset_ids=list(task_spec.asset_ids),
            )
            l3.tasks[task_spec.task_id] = existing
        return existing

    async def _execute_group_package(
        self,
        *,
        project_id: str,
        row: dict[str, Any],
        pkg: WaveTaskPackage,
        require_manual_review: bool,
        feedback_override: str,
        target_disciplines: list[str],
        force_rework: bool,
    ) -> tuple[L3State, MergeAndVerifyReceipt, bool]:
        started = time.monotonic()
        execution_mode = str(row.get("execution_mode") or "real")
        project_name = str(row.get("project_name") or "游策作品")
        idea_text = str(row.get("idea_text") or "")

        _, _, l2, l3 = self.projects.load_all(project_id)
        engine_id = pkg.engine_id or l2.selected_engine or l3.engine_id or "html5_web"
        engine = self._get_engine_plugin(engine_id)
        platform_paths = self._platform_managed_paths(engine, engine_id)
        workspace = self._workspace_dir(project_id, l3)
        workspace.mkdir(parents=True, exist_ok=True)

        # TWK-04/05/06/07: an open micro-tweak order is bound to ONE slice
        # version and ONE execution. A stale/unmatched order must never leak
        # its old scope onto a newer slice version.
        tweak_order: Any = None
        tweak_scope_ok = False
        node_for_tweak = next((n for n in l2.nodes if n.node_id == pkg.group_id), None)
        if node_for_tweak is not None and node_for_tweak.open_tweak_order_id:
            order = next(
                (o for o in l2.micro_tweak_orders if o.order_id == node_for_tweak.open_tweak_order_id),
                None,
            )
            if (
                order is not None
                and order.status == "issued"
                and not order.stale
                and order.spec_version == (l2.spec_version or order.spec_version)
                and int(order.snapshot_version) == int(l3.artifact_version)
            ):
                tweak_order = order
                tweak_scope_ok = True
                if order.raw_requirement.strip():
                    # TWK-06: the human's original requirement goes verbatim
                    # into the target discipline prompt and acceptance basis.
                    feedback_override = order.raw_requirement.strip()
                if order.target_disciplines:
                    target_disciplines = list(order.target_disciplines)
                if order.target_task_ids:
                    target_disciplines = []
                force_rework = True
            node_for_tweak.execution_mode = "standard"
            node_for_tweak.open_tweak_order_id = ""

        micro_order_id = tweak_order.order_id if (tweak_order is not None and tweak_scope_ok) else ""

        # Ensure task records exist and apply any explicit rerun feedback
        previous_receipt = next((
            receipt for receipt in reversed(l3.receipts)
            if receipt.group_id == pkg.group_id and receipt.receipt_kind != "placeholder"
        ), None)
        changed_contract = previous_receipt is not None and (
            bool(previous_receipt.source_spec_version) and previous_receipt.source_spec_version != pkg.spec_version
            or bool(previous_receipt.source_revision_id) and previous_receipt.source_revision_id != pkg.source_revision_id
        )
        active_tasks = []
        for spec in pkg.tasks:
            rec = self._ensure_task_record(l3, spec)
            is_targeted = (not target_disciplines) or (spec.discipline in target_disciplines)
            if tweak_order is not None and tweak_scope_ok and tweak_order.target_task_ids:
                is_targeted = spec.task_id in tweak_order.target_task_ids
            if is_targeted and changed_contract:
                rec.last_feedback = ""
            effective_spec = spec
            if tweak_order is not None and tweak_scope_ok and is_targeted:
                # TWK-05: only the ordered assets are regenerated; untouched
                # assets in the same file remain byte-identical.
                wanted_assets = {a for a in (tweak_order.target_asset_ids or []) if a}
                if wanted_assets and spec.asset_ids:
                    filtered = [a for a in spec.asset_ids if a in wanted_assets]
                    if filtered:
                        effective_spec = spec.model_copy(update={"asset_ids": filtered})
            if micro_order_id and is_targeted:
                rec.execution_mode = "micro_tweak"
                rec.open_tweak_order_id = micro_order_id
                if feedback_override:
                    rec.last_feedback = feedback_override
            if force_rework and is_targeted:
                rec.rework_count += 1
                if feedback_override:
                    rec.last_feedback = feedback_override
                rec.status = "rework"
            elif is_targeted:
                rec.status = "pending"
            if is_targeted:
                # Same-error circuit breaking is scoped to ONE execution round.
                # Human adjudication/manual rerun starts a fresh round, so stale
                # fingerprints and counters from the resolved round must not
                # trip the breaker on the first failure of the new round.
                rec.consecutive_same_error = 0
                rec.last_error_fingerprint = ""
                # ST-04: re-production invalidates any previous approval/stale mark;
                # a new candidate snapshot will be bound when produced.
                rec.stale = False
                rec.stale_reason = ""
                rec.stale_since = ""
                if rec.review_status == "stale":
                    rec.review_status = "none"
                rec.approved_candidate_version = 0
                rec.approved_candidate_fingerprint = ""
            active_tasks.append((effective_spec, rec, is_targeted))

        l3 = await self._persist_group_tasks(project_id, pkg.group_id, l3)

        self.event_bus.emit_stream_delta(
            project_id,
            layer="l3",
            track=pkg.group_id,
            label=f"正在隔离沙箱执行 · {pkg.title}",
            progress=0.2,
            detail=f"包含 {len(pkg.tasks)} 个子任务",
            active_actor="L3 隔离沙箱",
        )

        # Acquire group lock (never held inside SQLite txn)
        async with self.locks.group_lock(project_id, pkg.group_id):
            run_id = uuid.uuid4().hex[:8]
            sandbox_dir = self.settings.sandboxes_dir / project_id / f"{pkg.group_id}_{run_id}"
            capture_candidate: Callable[..., str] | None = None
            candidate_ready = False
            try:
                copy_workspace_to_sandbox(workspace, sandbox_dir)
                baseline_hashes = snapshot_tree_hashes(sandbox_dir)

                frozen_contract = self._resolve_slice_contract(pkg)
                replay = plan_wave_replay(pkg)
                typed_scenarios = frozen_runtime_scenarios(frozen_contract)
                runtime_scenarios = list(typed_scenarios)
                if replay.required:
                    runtime_scenarios.append(replay.to_scenario())
                use_replay = execution_mode == "real" and engine_id in ("html5_canvas", "html5_web") and bool(runtime_scenarios)
                checkpoint = self.settings.history_dir / project_id / "rework" / (
                    hashlib.sha256(pkg.group_id.encode()).hexdigest() + ".json"
                )
                binding = {
                    "spec_version": pkg.spec_version,
                    "revision_id": pkg.source_revision_id,
                    "contract_digest": str((frozen_contract or {}).get("digest") or ""),
                    "workspace": compute_workspace_fingerprint(workspace),
                }
                allowed_rework_scopes = [
                    *platform_paths, *(scope for spec in pkg.tasks for scope in spec.write_scopes),
                ]

                def allow_rework_path(rel: str) -> bool:
                    return _is_safe_rel_path(rel) and is_path_allowed(rel, allowed_rework_scopes)

                previous = restore_failed_candidate(checkpoint, sandbox_dir, binding, allow_rework_path)
                prior_contents = self._rework_texts(sandbox_dir, previous.get("files") or [])
                if force_rework and not prior_contents:
                    paths = [
                        self._canonical_task_path(spec)
                        for spec, _, is_targeted in active_tasks if is_targeted
                    ]
                    prior_contents = self._rework_texts(
                        sandbox_dir, [rel for rel in paths if rel and allow_rework_path(rel)],
                    )
                attempt_feedback = feedback_override
                last_mech_checks: list[MechanicalCheckItem] = []
                last_qa: IndependentQAResult | None = None
                circuit_tripped = False
                error_summary = ""
                changed_files: list[str] = []
                producer_families: set[str] = set(previous.get("producer_families") or [])
                producer_model_ids: set[str] = {
                    str(mid) for mid in (previous.get("producer_model_ids") or []) if mid
                }
                if not producer_model_ids:
                    # Legacy checkpoints predate model-ID provenance. Recover the
                    # actual IDs recorded on task records; never treat a model
                    # family as a model identity.
                    for _, rec, _ in active_tasks:
                        self._record_producer_model_id(
                            producer_model_ids, str(rec.model_used or "")
                        )
                previous_targets = set(previous.get("repair_task_ids") or [])
                active_target_ids = {rec.task_id for _, rec, targeted in active_tasks if targeted}
                retry_task_ids: set[str] | None = (previous_targets & active_target_ids) or None
                if target_disciplines or feedback_override:
                    retry_task_ids = None
                elif previous.get("review_blocked"):
                    retry_task_ids = set()
                previous_feedback = previous.get("feedback_by_task") or {}
                for _, rec, targeted in active_tasks:
                    if targeted and rec.task_id in previous_feedback:
                        rec.last_feedback = previous_feedback[rec.task_id]
                last_failed_candidate_id = ""
                naming_only = False
                seen_copy_errors: set[tuple[str, str, str]] = set()
                repeated_copy_error = False
                last_naming_repair_list: list[str] = []
                protected_runtime_checks = set(previous.get("passed_runtime_checks") or [])
                stalled_attempts = 0

                def _retain(*, reverify: bool = False, reason: str = "") -> str:
                    return retain_failed_candidate(
                        checkpoint, sandbox_dir, changed_files, {
                            "binding": binding,
                            "attempt": attempt + 1,
                            "reason": reason,
                            "mechanical": [check.model_dump(mode="json") for check in last_mech_checks],
                            "qa": last_qa.model_dump(mode="json") if last_qa else None,
                            "review_blocked": reverify,
                            "producer_families": sorted(producer_families),
                            "producer_model_ids": sorted(producer_model_ids),
                            "passed_runtime_checks": sorted(protected_runtime_checks),
                            "repair_task_ids": sorted(retry_task_ids or ()),
                            "feedback_by_task": {rec.task_id: rec.last_feedback for _, rec, _ in active_tasks},
                        }, allow_rework_path,
                    )

                capture_candidate = _retain
                for attempt in range(MAX_PROGRESS_REWORK_ATTEMPTS):
                    candidate_ready = False
                    last_mech_checks = []
                    last_qa = None
                    # Produce all scheduled tasks in this group concurrently in
                    # isolated per-task staging sandboxes, then merge their
                    # disjoint write scopes back into the group sandbox.
                    run_tasks: list[tuple[Any, TaskExecutionRecord]] = []
                    for spec, rec, is_targeted in active_tasks:
                        if not is_targeted and (force_rework or attempt > 0):
                            continue
                        if retry_task_ids is not None and rec.task_id not in retry_task_ids:
                            continue
                        if rec.task_id in {t.task_id for t, _ in run_tasks}:
                            continue
                        rec._patch_error = ""
                        rec.status = "running"
                        run_tasks.append((spec, rec))
                    production_feedback = feedback_override if attempt == 0 else ""
                    if run_tasks:
                        l3 = await self._persist_group_tasks(project_id, pkg.group_id, l3)
                    if len(run_tasks) == 1:
                        spec, rec = run_tasks[0]
                        used_family = await self._produce_single_task(
                            project_id=project_id,
                            execution_mode=execution_mode,
                            engine=engine,
                            engine_id=engine_id,
                            sandbox_dir=sandbox_dir,
                            pkg=pkg,
                            spec=spec,
                            rec=rec,
                            project_name=project_name,
                            idea_text=idea_text,
                            attempt_feedback=production_feedback or rec.last_feedback,
                            prior_contents=prior_contents,
                            model_ids=producer_model_ids,
                        )
                        if used_family:
                            producer_families.add(used_family)
                    elif len(run_tasks) > 1:
                        used_families = await self._produce_group_tasks_parallel(
                            project_id=project_id,
                            execution_mode=execution_mode,
                            engine=engine,
                            engine_id=engine_id,
                            sandbox_dir=sandbox_dir,
                            pkg=pkg,
                            run_tasks=run_tasks,
                            project_name=project_name,
                            idea_text=idea_text,
                            attempt_feedback=production_feedback,
                            prior_contents=prior_contents,
                            model_ids=producer_model_ids,
                        )
                        producer_families.update(used_families)

                    if use_replay:
                        wire_html5_module_scripts(sandbox_dir / "index.html", sandbox_dir)

                    # Compute files newly created or modified in sandbox
                    after_hashes = snapshot_tree_hashes(sandbox_dir)
                    changed_files = sorted(
                        path for path, h in after_hashes.items() if baseline_hashes.get(path) != h
                    )

                    candidate_ready = True
                    # Stage 1A: 0-Token Mechanical Checks
                    last_mech_checks = self._run_mechanical_checks(
                        sandbox_dir=sandbox_dir,
                        changed_files=changed_files,
                        pkg=pkg,
                        platform_paths=platform_paths,
                        execution_mode=execution_mode,
                    )
                    patch_defects = [
                        self._make_defect(
                            pkg, requirement_id="contract:rework_patch",
                            file=self._canonical_task_path(spec), owner_spec=spec,
                            kind="rework_patch", evidence=rec._patch_error,
                        )
                        for spec, rec, _ in active_tasks if rec._patch_error
                    ]
                    if patch_defects:
                        last_mech_checks.append(MechanicalCheckItem(
                            name="rework_patch", passed=False,
                            detail="；".join(f"{row['file']} · {row['evidence']}" for row in patch_defects),
                        ))
                    mech_ok = all(c.passed for c in last_mech_checks)
                    runtime_results: list[MechanicalCheckItem] = []
                    previous_runtime_passes = protected_runtime_checks.copy()
                    runtime_progress = False
                    if mech_ok and use_replay:
                        result = await asyncio.to_thread(
                            engine.verify_build_and_replay, sandbox_dir, runtime_scenarios
                        )
                        runtime_results = [
                            MechanicalCheckItem(name=c.name, passed=c.passed, detail=c.detail)
                            for c in result.checks if c.name.startswith("runtime_") or not c.passed
                        ]
                        expected_assertions = runtime_assertion_ids(typed_scenarios)
                        expected = expected_assertions | (
                            ({"runtime_gameplay_entry"} if replay.required else set())
                            | ({"runtime_wave_progression"} if replay.check_progression else set())
                            | {f"runtime_upgrade_{effect}" for effect in replay.upgrade_effects}
                        )
                        observed_names = {c.name for c in runtime_results}
                        entry_failed = any(
                            c.name == RUNTIME_ACCEPTANCE_ENTRY_CHECK and not c.passed
                            for c in runtime_results
                        )
                        missing_expected = expected - observed_names
                        # A failed entry preflight already explains every
                        # per-assertion result. Do not turn one missing/broken
                        # facade into N duplicate assertion defects.
                        unexplained_missing = (
                            missing_expected - expected_assertions
                            if entry_failed else missing_expected
                        )
                        if unexplained_missing:
                            runtime_results.append(MechanicalCheckItem(
                                name="runtime_replay_evidence", passed=False,
                                detail="HTML5 运行验收未返回所需实测结果：" + "、".join(sorted(unexplained_missing)),
                            ))
                        observed_passes = {c.name for c in runtime_results if c.passed}
                        regressed = protected_runtime_checks - observed_passes
                        newly_passed = (observed_passes & expected) - protected_runtime_checks
                        runtime_progress = bool(attempt and newly_passed and not regressed)
                        if regressed and not entry_failed:
                            runtime_results.append(MechanicalCheckItem(
                                name="runtime_regression", passed=False,
                                detail="已通过的运行断言本轮发生回归：" + "、".join(sorted(regressed)),
                            ))
                        protected_runtime_checks.update(observed_passes & expected)
                        last_mech_checks.extend(runtime_results)
                        mech_ok = all(c.passed for c in last_mech_checks)
                        self.event_bus.emit_event(
                            project_id=project_id, layer="l3", kind="l3_runtime_acceptance",
                            actor="HTML5 运行验收",
                            title=f"运行验收 · {pkg.title}",
                            message="；".join(check.detail for check in runtime_results),
                            payload={"group_id": pkg.group_id, "attempt": attempt + 1,
                                     "checks": [check.model_dump() for check in runtime_results]},
                        )

                    runtime_failed = bool(runtime_results and any(not c.passed for c in runtime_results))
                    deterministic_defects = (
                        self._collect_deterministic_defects(
                            sandbox_dir=sandbox_dir,
                            changed_files=changed_files,
                            pkg=pkg,
                            execution_mode=execution_mode,
                        )
                        if not mech_ok and not runtime_failed else []
                    )
                    deterministic_defects.extend(patch_defects)

                    # Stage 1B: Single Cross-Family Independent QA (ONLY if mechanical checks pass)
                    if mech_ok:
                        last_qa = await self._run_single_independent_qa(
                            project_id=project_id,
                            execution_mode=execution_mode,
                            sandbox_dir=sandbox_dir,
                            pkg=pkg,
                            changed_files=changed_files,
                            producer_families=sorted(producer_families),
                            producer_model_ids=sorted(producer_model_ids),
                            **({"runtime_results": runtime_results} if use_replay else {}),
                        )
                    else:
                        last_qa = None

                    if mech_ok and (last_qa is None or last_qa.passed):
                        error_summary = ""
                        for _, rec, is_targeted in active_tasks:
                            if is_targeted or not force_rework:
                                rec.consecutive_same_error = 0
                                rec.last_error_fingerprint = ""
                        break

                    # Compute error fingerprint + structured defect attribution.
                    # Deterministic mechanical defects and structured QA defects
                    # share ONE ownership pipeline, in BOTH real and mock modes
                    # (not only replay): each defect line is attributed to the
                    # responsible discipline/task and only those are reworked.
                    fp = compute_error_fingerprint(last_mech_checks, last_qa)
                    failed_check_names = [c.name for c in last_mech_checks if not c.passed]
                    failed_msgs = [c.detail for c in last_mech_checks if not c.passed]
                    if last_qa and not last_qa.passed:
                        failed_msgs.extend(last_qa.defects or [last_qa.review_blocked or last_qa.summary])
                    structured: list[dict[str, Any]] = []
                    if not mech_ok and not runtime_failed:
                        structured.extend(deterministic_defects)
                    if last_qa and not last_qa.passed:
                        for item in last_qa.defect_items or []:
                            row = dict(item)
                            row["kind"] = "qa_structured"
                            row["naming_repairable"] = False
                            row["owner_task_id"] = ""
                            structured.append(row)
                    attributed_rows, addressed = self._attribute_structured_defects(
                        defects=structured,
                        active_tasks=active_tasks,
                        contract=frozen_contract,
                        changed_files=changed_files,
                    )
                    if runtime_failed:
                        # Real runtime failures are integration-level: the system
                        # discipline owns the executable entry/behaviour fix.
                        addressed = {
                            rec.task_id
                            for sp, rec, is_targeted in active_tasks
                            if is_targeted and sp.discipline in ("system", "foundation")
                        }
                        owner = next((sp for sp, rec, _ in active_tasks if rec.task_id in addressed), None)
                        attributed_rows = [
                            {
                                **self._make_defect(
                                    pkg, requirement_id=check.name, evidence=check.detail,
                                    file=self._canonical_task_path(owner) if owner else "",
                                    owner_spec=owner, kind="runtime_assertion",
                                ),
                                "owner_task_ids": sorted(addressed),
                            }
                            for check in sorted(runtime_results, key=lambda item: item.name not in previous_runtime_passes)
                            if not check.passed and check.name != "runtime_regression"
                        ]
                    elif not addressed:
                        # Legacy fallback (plain-text QA defects / non-structured
                        # mechanical failures): attribute by changed-file path
                        # mentioned in the failure text.
                        addressed = {
                            rec.task_id
                            for sp, rec, is_targeted in active_tasks
                            if is_targeted
                            and any(
                                rel in message and self._file_belongs_to_task(rel, sp)
                                for message in failed_msgs
                                for rel in changed_files
                            )
                        }
                    retry_task_ids = set(addressed) or None
                    non_naming_failed = [
                        name for name in failed_check_names
                        if name not in self._NAMING_MECH_CHECK_NAMES
                    ]
                    naming_only = (
                        not runtime_failed
                        and bool(attributed_rows)
                        and all(self._is_naming_defect(row) for row in attributed_rows)
                        and not non_naming_failed
                    )
                    attempt_feedback = "；".join(failed_msgs) or "质检未通过"
                    last_naming_repair_list = self._build_naming_repair_list(attributed_rows)
                    if naming_only and last_naming_repair_list:
                        attempt_feedback = (
                            "【命名修复清单（仅定向修复以下命名类问题，不要改动业务逻辑）】\n"
                            + "\n".join(last_naming_repair_list)
                            + "\n"
                            + attempt_feedback
                        )
                    error_summary = attempt_feedback
                    copy_errors = {
                        (row["file"], row["kind"], str(row.get("asset_id") or ""))
                        for row in attributed_rows if row.get("kind") in {
                            "unresolved_copy_key", "unregistered_copy_key", "invalid_copy_key_name",
                        }
                    }
                    # Compare the actual defect, independently of changing
                    # line numbers or other errors reported in this round.
                    repeated_copy_error = bool(copy_errors & seen_copy_errors)
                    seen_copy_errors.update(copy_errors)

                    # Feedback is scoped by ownership and grounded in the exact
                    # candidate. Runtime assertions are replayed as a full suite.
                    prior_contents = self._rework_texts(
                        sandbox_dir, [rel for rel in changed_files if allow_rework_path(rel)],
                    )
                    scoped_feedback: dict[str, list[str]] = {}
                    for item, detail in zip(attributed_rows, last_naming_repair_list, strict=True):
                        for owner_id in item["owner_task_ids"]:
                            scoped_feedback.setdefault(owner_id, []).append(detail)
                    preserve = (
                        "\n必须复验已通过的运行断言：" + "、".join(sorted(protected_runtime_checks))
                        if protected_runtime_checks else ""
                    )
                    review_only = bool(last_qa and last_qa.review_blocked and not last_qa.defects)
                    naming_repeat_hit = False
                    for _, rec, is_targeted in active_tasks:
                        if is_targeted or not force_rework:
                            # TWK-04: only the disciplines responsible for the failed
                            # files are reworked. Other disciplines keep their produced
                            # content, counters and feedback untouched; they are just
                            # parked back to pending (never blocked/rework) while the
                            # responsible discipline retries.
                            if retry_task_ids is not None and rec.task_id not in retry_task_ids:
                                if rec.status in ("running", "rework"):
                                    rec.status = "pending"
                                continue
                            if not review_only:
                                rec.rework_count += 1
                            owned = scoped_feedback.get(rec.task_id)
                            if owned and frozen_contract is not None and not naming_only:
                                owned = owned[:1]
                            rec.last_feedback = (
                                ("【命名修复清单】\n" if naming_only else "逐项修复以下证据指向的问题：\n") + "\n".join(owned)
                                if owned else attempt_feedback
                            ) + preserve
                            rec.status = "blocked" if review_only else "rework"
                            if fp and fp == rec.last_error_fingerprint:
                                rec.consecutive_same_error += 1
                            else:
                                rec.last_error_fingerprint = fp
                                rec.consecutive_same_error = 1
                            if not review_only and rec.consecutive_same_error >= SAME_ERROR_BREAKER_THRESHOLD:
                                if naming_only or repeated_copy_error:
                                    # Naming-class problems are deterministically
                                    # fixable: switch to directed repair instead of
                                    # escalating to human adjudication.
                                    naming_repeat_hit = True
                                else:
                                    circuit_tripped = True

                    last_failed_candidate_id = _retain(reverify=review_only)
                    if review_only:
                        break

                    if repeated_copy_error:
                        stop_reason = "同一文案读取问题再次出现，自动返工已停止。请按调用链定位键值来源后重试该切片。"
                        error_summary += "\n" + stop_reason
                        for _, rec, _ in active_tasks:
                            if rec.task_id in addressed:
                                rec.last_feedback = (
                                    error_summary + "\n本次手动重试先检查失败调用的键值来源。"
                                    "保留公共封装与原有行为，只改确认证据指向的常量、参数或分支。"
                                )
                        for check in last_mech_checks:
                            if check.name == "slice_contract_copy_keys" and not check.passed:
                                check.detail += "；" + stop_reason
                        break

                    if circuit_tripped:
                        for _, rec, is_targeted in active_tasks:
                            if is_targeted or not force_rework:
                                if retry_task_ids is not None and rec.task_id not in retry_task_ids:
                                    if rec.status in ("running", "rework"):
                                        rec.status = "pending"
                                    continue
                                rec.status = "blocked"
                        self.event_bus.emit_event(
                            project_id=project_id,
                            layer="l3",
                            kind="l3_circuit_breaker",
                            actor="同错熔断守卫",
                            title=f"连续同错熔断 · {pkg.title}",
                            message=f"连续 {SAME_ERROR_BREAKER_THRESHOLD} 次命中相同错误指纹 ({fp})，已拦截合流并上报 L2 紧急裁决室。",
                            payload={"group_id": pkg.group_id, "error_fingerprint": fp, "error_summary": error_summary},
                        )
                        break

                    if naming_only and not circuit_tripped:
                        repair_messages, repaired_rows = self._apply_naming_autorepairs(
                            sandbox_dir=sandbox_dir,
                            pkg=pkg,
                            rows=attributed_rows,
                        )
                        repaired_ids = {id(row) for row in repaired_rows}
                        remaining_rows = [row for row in attributed_rows if id(row) not in repaired_ids]
                        if repair_messages:
                            self.event_bus.emit_event(
                                project_id=project_id,
                                layer="l3",
                                kind="l3_naming_autorepair",
                                actor="命名修复守卫",
                                title=f"自动补齐命名缺口 · {pkg.title}",
                                message="；".join(repair_messages),
                                payload={
                                    "group_id": pkg.group_id,
                                    "attempt": attempt + 1,
                                    "repairs": repair_messages,
                                },
                            )
                        self.event_bus.emit_event(
                            project_id=project_id,
                            layer="l3",
                            kind="l3_naming_repair",
                            actor="命名修复守卫",
                            title=f"命名类问题定向修复 · {pkg.title}",
                            message="；".join(last_naming_repair_list) or error_summary,
                            payload={
                                "group_id": pkg.group_id,
                                "attempt": attempt + 1,
                                "error_fingerprint": fp,
                                "repair_list": last_naming_repair_list,
                                "auto_repaired": repair_messages,
                                "same_error_repeat": naming_repeat_hit,
                            },
                        )
                        if repair_messages and not remaining_rows and not non_naming_failed:
                            # Everything was fixed deterministically: skip model
                            # production and go straight to re-verification.
                            retry_task_ids = set()
                        elif repaired_ids:
                            remaining_owners: set[str] = set()
                            for row in remaining_rows:
                                remaining_owners.update(row.get("owner_task_ids") or [])
                            retry_task_ids = remaining_owners or set()

                    stalled_attempts = 0 if runtime_progress else stalled_attempts + 1
                    if (
                        naming_only and attempt + 1 >= MAX_REWORK_ATTEMPTS + 2
                        or not naming_only and stalled_attempts >= MAX_REWORK_ATTEMPTS
                    ):
                        break

                    # Remove out-of-scope files from this failed attempt before retry so a fixed attempt is not poisoned
                    allowed_retry_paths = list(pkg.write_scopes or [])
                    for sp in pkg.tasks:
                        allowed_retry_paths.extend(sp.write_scopes or [])
                    allowed_retry_paths.extend(platform_paths)
                    for rel in changed_files:
                        if not is_path_allowed(rel, allowed_retry_paths):
                            rogue = sandbox_dir / rel
                            if rogue.exists() and rogue.is_file() and rel not in baseline_hashes:
                                try:
                                    rogue.unlink()
                                except OSError:
                                    pass

                # If failed or circuit breaker tripped -> DO NOT MERGE, report receipt to L2
                if circuit_tripped or not all(c.passed for c in last_mech_checks) or (last_qa and not last_qa.passed):
                    needs_review = bool(last_qa and last_qa.review_blocked and not last_qa.defects)
                    naming_exhausted = (naming_only or repeated_copy_error) and not circuit_tripped
                    retry_exhausted = not circuit_tripped and not naming_exhausted and not needs_review
                    technical_block: Literal["", "naming_repair_exhausted", "retry_exhausted", "acceptance_review_required"] = (
                        "acceptance_review_required" if needs_review
                        else "naming_repair_exhausted" if naming_exhausted
                        else "retry_exhausted" if retry_exhausted else ""
                    )
                    if naming_exhausted:
                        for _, rec, is_targeted in active_tasks:
                            if is_targeted or not force_rework:
                                if rec.status in ("running", "rework", "blocked"):
                                    rec.status = "blocked"
                        self.event_bus.emit_event(
                            project_id=project_id,
                            layer="l3",
                            kind="l3_naming_repair_exhausted",
                            actor="命名修复守卫",
                            title=f"切片技术阻塞 · {pkg.title}",
                            message=(
                                ("同一文案读取问题再次出现，工作台已停止重复发送返工请求。"
                                 if repeated_copy_error else f"本轮命名类问题经 {attempt + 1} 次尝试仍未通过。")
                                + "已保留最后完整版本并停止合流，可在工作台重试该切片。"
                                f"最近命名修复清单：{'；'.join(last_naming_repair_list)[:300]}"
                            ),
                            payload={
                                "group_id": pkg.group_id,
                                "attempts": attempt + 1,
                                "repeated_copy_error": repeated_copy_error,
                                "error_fingerprint": fp,
                                "error_summary": error_summary,
                                "repair_list": last_naming_repair_list,
                            },
                        )
                    elif retry_exhausted:
                        # Budget exhaustion is a technical stop with a
                        # retained candidate, not a repeated-error breaker.
                        for _, rec, is_targeted in active_tasks:
                            if is_targeted or not force_rework:
                                rec.status = "blocked"
                        self.event_bus.emit_event(
                            project_id=project_id,
                            layer="l3",
                            kind="l3_retry_exhausted",
                            actor="返工预算守卫",
                            title=f"返工轮次耗尽 · {pkg.title}",
                            message=(
                                f"本轮已尝试 {attempt + 1} 次，仍有未通过项。"
                                "已保留失败候选，可手动重试该切片。"
                                f"最近错误：{(error_summary or '')[:300]}"
                            ),
                            payload={
                                "group_id": pkg.group_id,
                                "attempts": attempt + 1,
                                "error_summary": error_summary,
                            },
                        )
                    elapsed_min = round(max(0.05, (time.monotonic() - started) / 60.0), 3)
                    receipt = MergeAndVerifyReceipt(
                        group_id=pkg.group_id,
                        wave_index=pkg.wave_index,
                        merged=False,
                        actual_minutes=elapsed_min,
                        snapshot_version=0,
                        mechanical_checks=last_mech_checks,
                        independent_qa=last_qa,
                        produced_files=changed_files,
                        preview_ready=l3.preview_ready,
                        preview_url=l3.preview_url,
                        circuit_breaker_tripped=circuit_tripped,
                        technical_block=technical_block,
                        failed_candidate_id=last_failed_candidate_id,
                        source_spec_version=pkg.spec_version,
                        source_revision_id=pkg.source_revision_id,
                        error_summary=error_summary,
                        completed_at=utc_now_iso(),
                    )
                    if circuit_tripped or technical_block:
                        l3.status = "BLOCKED"
                    l3 = await self._persist_group_receipt(
                        project_id,
                        pkg.group_id,
                        l3,
                        receipt,
                        status="BLOCKED" if (circuit_tripped or technical_block) else None,
                    )
                    return l3, receipt, False

                # Optional human manual review stop before merge
                if require_manual_review:
                    auto_qa_passed = all(c.passed for c in last_mech_checks) and (
                        last_qa is None or last_qa.passed
                    )
                    node_now = next((n for n in l2.nodes if n.node_id == pkg.group_id), None)
                    micro_order_id = ""
                    if (
                        node_now is not None
                        and node_now.execution_mode == "micro_tweak"
                        and node_now.open_tweak_order_id
                    ):
                        micro_order_id = node_now.open_tweak_order_id
                    for spec, rec, is_targeted in active_tasks:
                        if is_targeted or not force_rework:
                            rec.status = "awaiting_manual_review"
                            rec.files_written = [f for f in changed_files if self._file_belongs_to_task(f, spec)] or list(changed_files)
                            self._persist_task_candidate(
                                project_id=project_id,
                                task=rec,
                                spec=spec,
                                pkg=pkg,
                                sandbox_dir=sandbox_dir,
                                changed_files=changed_files,
                                auto_qa_passed=auto_qa_passed,
                                project_execution_mode=execution_mode,
                                micro_tweak_order_id=micro_order_id,
                            )
                    l3.status = "AWAITING_MANUAL_REVIEW"
                    l3 = await self._persist_group_tasks(
                        project_id, pkg.group_id, l3, status="AWAITING_MANUAL_REVIEW"
                    )
                    placeholder = MergeAndVerifyReceipt(
                        receipt_kind="placeholder",
                        group_id=pkg.group_id,
                        wave_index=pkg.wave_index,
                        merged=False,
                        actual_minutes=round(max(0.05, (time.monotonic() - started) / 60.0), 3),
                        snapshot_version=0,
                        mechanical_checks=last_mech_checks,
                        independent_qa=last_qa,
                        produced_files=changed_files,
                        source_spec_version=pkg.spec_version,
                        source_revision_id=pkg.source_revision_id,
                        completed_at=utc_now_iso(),
                    )
                    return l3, placeholder, True

                # Stage 2: verified candidate + durable journal + single-state commit.
                elapsed_min = round(max(0.05, (time.monotonic() - started) / 60.0), 3)
                try:
                    async with self._state_lock(project_id), self.locks.merge_lock(project_id):
                        l3, receipt, _, _ = await self._commit_merge_transaction(
                            project_id=project_id,
                            workspace=workspace,
                            sandbox_dir=sandbox_dir,
                            changed_files=changed_files,
                            pkg=pkg,
                            active_tasks=active_tasks,
                            engine=engine,
                            engine_id=engine_id,
                            platform_paths=platform_paths,
                            last_mech_checks=last_mech_checks,
                            last_qa=last_qa,
                            elapsed_min=elapsed_min,
                        )
                    with contextlib.suppress(OSError):
                        checkpoint.unlink(missing_ok=True)
                    return l3, receipt, False
                except _MergeRejected as exc:
                    # A deterministic pre-commit rejection is a domain failure:
                    # nothing was written live, and it must stop automatic
                    # resubmission just like circuit-breaker / retry exhaustion.
                    for _, rec, is_targeted in active_tasks:
                        if is_targeted or not force_rework:
                            rec.status = "blocked"
                            rec.last_feedback = exc.message
                    l3.status = "BLOCKED"
                    failed_candidate_id = _retain(reverify=True, reason=f"[{exc.code}] {exc.message}")
                    receipt = MergeAndVerifyReceipt(
                        group_id=pkg.group_id,
                        wave_index=pkg.wave_index,
                        merged=False,
                        actual_minutes=elapsed_min,
                        snapshot_version=0,
                        mechanical_checks=last_mech_checks,
                        independent_qa=last_qa,
                        produced_files=changed_files,
                        preview_ready=l3.preview_ready,
                        preview_url=l3.preview_url,
                        technical_block="merge_rejected",
                        failed_candidate_id=failed_candidate_id,
                        source_spec_version=pkg.spec_version,
                        source_revision_id=pkg.source_revision_id,
                        error_summary=f"[{exc.code}] {exc.message}",
                        completed_at=utc_now_iso(),
                    )
                    l3 = await self._persist_group_receipt(
                        project_id, pkg.group_id, l3, receipt, status="BLOCKED"
                    )
                    self.event_bus.emit_event(
                        project_id=project_id,
                        layer="l3",
                        kind="l3_merge_rejected",
                        actor="L3 合并校验器",
                        title=f"合流前校验拒绝 · {pkg.title}",
                        message=f"[{exc.code}] {exc.message}",
                        payload={"group_id": pkg.group_id, "code": exc.code, "detail": exc.message},
                    )
                    async with self._state_lock(project_id):
                        await self._ingest_receipt(project_id, receipt)
                    return l3, receipt, False
            except (Exception, asyncio.CancelledError) as exc:
                retained_id = ""
                if candidate_ready and capture_candidate is not None:
                    try:
                        retained_id = capture_candidate(reverify=True, reason=str(exc))
                    except OSError:
                        logger.warning("Could not retain interrupted candidate for %s", pkg.group_id, exc_info=True)
                # Never overwrite a durable in-flight transaction with the stale
                # pre-commit L3 snapshot captured before _commit_merge_transaction
                # started. Doing so would erase active_transaction and strand
                # half-applied live files with no recovery pointer.
                async with self._state_lock(project_id):
                    _, _, _, l3_latest = self.projects.load_all(project_id)
                    if l3_latest.active_transaction is None:
                        l3_latest.status = "BLOCKED"
                        for _, rec, is_targeted in active_tasks:
                            latest_rec = l3_latest.tasks.get(rec.task_id)
                            if (
                                latest_rec is not None
                                and is_targeted
                                and latest_rec.status in ("running", "rework")
                            ):
                                latest_rec.status = "blocked"
                        self.projects.save_l3(project_id, l3_latest)
                self.event_bus.emit_event(
                    project_id=project_id,
                    layer="l3",
                    kind="l3_group_interrupted",
                    actor="L3 执行流水线",
                    title=f"执行已中断 · {pkg.title}",
                    message=(
                        exc.envelope.meaning
                        if isinstance(exc, WorkbenchError)
                        else "本轮执行已中断，稍后可重新运行就绪波次。"
                    ),
                    payload={"group_id": pkg.group_id, "wave_index": pkg.wave_index, "failed_candidate_id": retained_id},
                )
                raise
            finally:
                # Always clean up temporary sandbox so zero leftover dirs/handles remain
                safe_rmtree(sandbox_dir)

    @staticmethod
    def _rework_texts(sandbox: Path, paths: Iterable[str]) -> dict[str, str]:
        previous: dict[str, str] = {}
        for rel in paths:
            path = sandbox / rel
            if path.suffix.lower() in (".wav", ".png", ".jpg", ".ogg") or not path.is_file():
                continue
            if not path.resolve().is_relative_to(sandbox.resolve()):
                continue
            with path.open(encoding="utf-8", errors="replace") as source:
                previous[rel] = source.read(48_001)
        return previous

    def _file_belongs_to_task(self, rel_path: str, spec: Any) -> bool:
        return is_path_allowed(rel_path, list(spec.write_scopes or []))

    async def _produce_group_tasks_parallel(
        self,
        *,
        project_id: str,
        execution_mode: str,
        engine: Any,
        engine_id: str,
        sandbox_dir: Path,
        pkg: WaveTaskPackage,
        run_tasks: list[tuple[Any, TaskExecutionRecord]],
        project_name: str,
        idea_text: str,
        attempt_feedback: str,
        prior_contents: dict[str, str],
        model_ids: set[str] | None = None,
    ) -> set[str]:
        """Run independent discipline tasks in parallel and merge their writes.

        Each task gets a private copy of the current group sandbox so
        ``asset_manifest.json`` and other shared bookkeeping cannot race.
        Files created or modified by a task (including out-of-scope files, so
        the mechanical write-scope guard still sees them) are merged back into
        the group sandbox afterwards; manifests are merged key-level.
        """
        if not run_tasks:
            return set()
        run_token = uuid.uuid4().hex[:6]
        stage_parent = sandbox_dir.parent
        stages: dict[str, Path] = {}
        task_feedback: dict[str, str] = {}
        try:
            base_hashes = snapshot_tree_hashes(sandbox_dir)
            base_manifest = read_json_safe(sandbox_dir / "asset_manifest.json")
            for idx, (spec, rec) in enumerate(run_tasks, start=1):
                # Keep staging names short so Windows MAX_PATH is not exceeded
                # by deep project asset paths inside the task sandbox.
                stage = stage_parent / f".pt_{run_token}_{idx}"
                if stage.exists():
                    safe_rmtree(stage)
                copy_workspace_to_sandbox(sandbox_dir, stage)
                stages[spec.task_id] = stage
                task_feedback[spec.task_id] = attempt_feedback or rec.last_feedback

            async def _produce_one(spec: Any, rec: TaskExecutionRecord) -> str:
                return await self._produce_single_task(
                    project_id=project_id,
                    execution_mode=execution_mode,
                    engine=engine,
                    engine_id=engine_id,
                    sandbox_dir=stages[spec.task_id],
                    pkg=pkg,
                    spec=spec,
                    rec=rec,
                    project_name=project_name,
                    idea_text=idea_text,
                    attempt_feedback=task_feedback[spec.task_id],
                    prior_contents=prior_contents,
                    model_ids=model_ids,
                )

            results = await asyncio.gather(
                *[_produce_one(spec, rec) for spec, rec in run_tasks],
                return_exceptions=True,
            )
            first_error: BaseException | None = None
            families: set[str] = set()
            for result in results:
                if isinstance(result, BaseException):
                    if first_error is None:
                        first_error = result
                elif result:
                    families.add(result)
            if first_error is not None:
                raise first_error

            shared_art_assets: dict[str, set[str]] = {}
            for task in pkg.tasks:
                if getattr(task, "discipline", "") == "art":
                    for aid, path in self._planned_art_paths(task).items():
                        if path:
                            shared_art_assets.setdefault(path, set()).add(aid)
            merged_manifest = base_manifest
            manifest_touched = False
            for spec, _rec in run_tasks:
                stage = stages[spec.task_id]
                stage_hashes = snapshot_tree_hashes(stage)
                for rel, digest in stage_hashes.items():
                    if base_hashes.get(rel) == digest:
                        continue
                    src = stage / rel
                    if rel == "asset_manifest.json":
                        incoming = read_json_safe(src)
                        if incoming is not None:
                            manifest_touched = True
                            merged_manifest = merge_asset_manifest_data(
                                merged_manifest,
                                incoming,
                                reject_conflicts=False,
                                shared_svg_assets=shared_art_assets,
                            )
                        continue
                    dst = sandbox_dir / rel
                    atomic_copy_file(src, dst)
            if manifest_touched and merged_manifest is not None:
                atomic_write_text(
                    sandbox_dir / "asset_manifest.json",
                    json.dumps(merged_manifest, ensure_ascii=False, indent=2) + "\n",
                )
            return families
        finally:
            for stage in stages.values():
                safe_rmtree(stage)

    def _invalidate_group_descendants(
        self,
        l2: L2State,
        l3: L3State,
        group_id: str,
    ) -> list[str]:
        """After a new artifact version for group_id, dependents must be revalidated."""
        adj: dict[str, list[str]] = {}
        for edge in l2.edges:
            adj.setdefault(edge.source, []).append(edge.target)
        seen: set[str] = set()
        queue = list(adj.get(group_id, []))
        while queue:
            nid = queue.pop()
            if nid in seen or nid == group_id:
                continue
            seen.add(nid)
            queue.extend(adj.get(nid, []))
        invalidated: list[str] = []
        for node in l2.nodes:
            if node.node_id in seen and node.status not in ("pending", "cut"):
                node.status = "pending"
                invalidated.append(f"node:{node.node_id}")
        for task in l3.tasks.values():
            if task.group_id in seen and task.status != "pending":
                task.status = "pending"
                invalidated.append(f"task:{task.task_id}")
        return invalidated

    async def _commit_merge_transaction(
        self,
        *,
        project_id: str,
        workspace: Path,
        sandbox_dir: Path,
        changed_files: list[str],
        pkg: WaveTaskPackage,
        active_tasks: list[tuple[Any, TaskExecutionRecord, bool]],
        engine: Any,
        engine_id: str,
        platform_paths: list[str],
        last_mech_checks: list[MechanicalCheckItem],
        last_qa: IndependentQAResult | None,
        elapsed_min: float,
        lock_held: bool = False,
    ) -> tuple[L3State, MergeAndVerifyReceipt, PreviewInfo, SeamCheckResult]:
        """Validate a candidate workspace and commit it with a durable journal.

        Ordering: validate + build candidate -> journal -> backup -> apply live
        files -> verify fingerprint -> update receipts/artifacts -> ONE SQLite
        transaction for L2+L3 -> remove journal. Any exception after journal
        creation restores both files and pre-transaction states.
        """
        with (contextlib.nullcontext() if lock_held else self._get_sync_merge_lock(project_id)):
            row_now = self.db.get_project_row(project_id)
            if row_now is None:
                raise WorkbenchError("PROJECT_NOT_FOUND", details={"project_id": project_id})
            if json.loads(row_now["l3_state_json"]).get("active_transaction"):
                raise WorkbenchError(
                    "L3_RECOVERY_REQUIRED",
                    layer="l3",
                    meaning="检测到尚未恢复的 L3 事务，禁止开始新的合流写入。",
                )
            _, _, l2_now, l3_now = self.projects.load_all(project_id)
            workspace = self._workspace_dir(project_id, l3_now)
            fresh_tasks: list[tuple[Any, TaskExecutionRecord, bool]] = []
            for spec, rec_in, is_targeted in active_tasks:
                rec_now = l3_now.tasks.get(rec_in.task_id) or rec_in
                l3_now.tasks[rec_in.task_id] = rec_now
                fresh_tasks.append((spec, rec_now, is_targeted))

            txid = f"tx_{uuid.uuid4().hex[:12]}"
            tx_dir = self._transactions_root(project_id) / txid
            candidate_dir = tx_dir / "candidate"
            journal_started = False
            try:
                tx_dir.mkdir(parents=True, exist_ok=True)
                copy_workspace_to_sandbox(workspace, candidate_dir)

                norm_changed: list[str] = []
                for raw_rel in changed_files:
                    norm = _normalize_rel_posix(raw_rel)
                    if not norm or _should_ignore_rel(Path(norm).parts):
                        continue
                    if not _is_safe_rel_path(norm) or norm not in norm_changed:
                        if not _is_safe_rel_path(norm):
                            raise _MergeRejected("ILLEGAL_CANDIDATE_PATH", f"候选文件路径非法：{raw_rel}")
                        norm_changed.append(norm)

                for rel in sorted(norm_changed):
                    src = sandbox_dir / rel
                    if not src.is_file():
                        raise _MergeRejected("MISSING_CANDIDATE_FILE", f"候选文件不存在或不是普通文件：{rel}")
                    dst = candidate_dir / rel
                    if rel == "asset_manifest.json":
                        existing = read_json_safe(workspace / rel)
                        incoming = read_json_safe(src)
                        shared_svg_assets: dict[str, set[str]] = {}
                        for task in pkg.tasks:
                            if task.discipline == "art":
                                for asset_id, path in self._planned_art_paths(task).items():
                                    shared_svg_assets.setdefault(path, set()).add(asset_id)
                        try:
                            merged = merge_asset_manifest_data(
                                existing, incoming, reject_conflicts=True, shared_svg_assets=shared_svg_assets
                            )
                        except ValueError as exc:
                            raise _MergeRejected("ASSET_MANIFEST_CONFLICT", str(exc)) from exc
                        atomic_write_text(dst, json.dumps(merged, ensure_ascii=False, indent=2) + "\n")
                    else:
                        atomic_copy_file(src, dst)

                # Deterministic engine wiring happens in the candidate, never in live.
                if (candidate_dir / "index.html").exists():
                    wire_html5_module_scripts(candidate_dir / "index.html", candidate_dir)

                live_hashes = snapshot_tree_hashes(workspace)
                candidate_hashes = snapshot_tree_hashes(candidate_dir)
                candidate_diff = sorted(
                    path for path, digest in candidate_hashes.items() if live_hashes.get(path) != digest
                )

                metadata_paths = {"asset_manifest.json", "index.html"}
                platform_set = {_normalize_rel_posix(p) for p in platform_paths}
                # Validate ownership for every candidate change actually destined for live.
                for rel in candidate_diff:
                    if rel in metadata_paths:
                        continue
                    if not _is_safe_rel_path(rel):
                        raise _MergeRejected("ILLEGAL_CANDIDATE_PATH", f"候选变更路径非法：{rel}")
                    foreign_owners = sorted(
                        {
                            str(task.group_id)
                            for task in l3_now.tasks.values()
                            if task.status == "merged"
                            and task.group_id != pkg.group_id
                            and rel
                            in {
                                _normalize_rel_posix(str(f))
                                for f in (task.files_written or [])
                            }
                        }
                    )
                    if foreign_owners:
                        raise _MergeRejected(
                            "WRITE_OWNERSHIP_CONFLICT",
                            f"文件 {rel} 已归属已合流组 {foreign_owners}，当前组 {pkg.group_id} 禁止覆盖。",
                        )
                    claimants = [
                        spec.task_id
                        for spec in pkg.tasks
                        if is_path_allowed(rel, list(spec.write_scopes or []))
                    ]
                    if len(claimants) > 1:
                        raise _MergeRejected(
                            "AMBIGUOUS_WRITE_OWNER",
                            f"文件 {rel} 同时落入多个子任务写域 {claimants}，无法确定唯一产物归属。",
                        )
                    if not claimants and rel not in platform_set:
                        raise _MergeRejected(
                            "UNOWNED_WORKSPACE_CHANGE",
                            f"文件 {rel} 不在任何子任务写域内，也不是平台托管路径，禁止进入候选合流。",
                        )

                seam_check = self._run_seam_check(candidate_dir, engine_id)
                preview = self._prepare_preview(engine, candidate_dir, project_id)
                base_fp = compute_workspace_fingerprint(workspace)
                target_fp = compute_workspace_fingerprint(candidate_dir)
                target_version = max(1, int(l3_now.artifact_version) + 1)

                # Durable journal: backups + exact pre-state are on disk before live writes.
                backup_dir = tx_dir / "backup"
                created_files: list[str] = []
                for rel in candidate_diff:
                    live_file = workspace / rel
                    if live_file.is_file():
                        atomic_copy_file(live_file, backup_dir / rel)
                    else:
                        created_files.append(rel)
                atomic_write_text(
                    tx_dir / "before_l2.json",
                    json.dumps(l2_now.model_dump(mode="json"), ensure_ascii=False),
                )
                atomic_write_text(
                    tx_dir / "before_l3.json",
                    json.dumps(l3_now.model_dump(mode="json"), ensure_ascii=False),
                )
                now_iso = utc_now_iso()
                tx = L3Transaction(
                    transaction_id=txid,
                    kind="merge",
                    status="prepared",
                    group_id=pkg.group_id,
                    target_version=target_version,
                    base_artifact_version=int(l3_now.artifact_version),
                    target_artifact_version=target_version,
                    base_fingerprint=base_fp,
                    target_fingerprint=target_fp,
                    backup_dir=str(backup_dir),
                    affected_files=candidate_diff,
                    created_files=created_files,
                    before_l2_revision=int(l2_now.revision),
                    before_l3_revision=int(l3_now.revision),
                    created_at=now_iso,
                    updated_at=now_iso,
                )
                l3_now.active_transaction = tx
                l3_now = self.projects.save_l3(project_id, l3_now)
                journal_started = True

                # Apply candidate files; no live file is written before journal + backup exist.
                for rel in candidate_diff:
                    atomic_copy_file(candidate_dir / rel, workspace / rel)
                actual_fp = compute_workspace_fingerprint(workspace)
                if actual_fp != target_fp:
                    raise RuntimeError("合流后工作区指纹与已校验候选不一致")

                highest_version = 1
                fresh_candidate_ids: list[str] = []
                execution_mode = str(row_now.get("execution_mode") or "real")
                for spec, rec, is_targeted in fresh_tasks:
                    task_files = [f for f in candidate_diff if self._file_belongs_to_task(f, spec)]
                    if not task_files and spec.discipline == "foundation":
                        task_files = list(candidate_diff)
                    if task_files:
                        next_v = (max(rec.history_versions) + 1) if rec.history_versions else 1
                        highest_version = max(highest_version, next_v)
                        snap_dir = (
                            self.settings.history_dir
                            / project_id
                            / pkg.group_id
                            / rec.task_id
                            / f"v{next_v}"
                        )
                        snap_dir.mkdir(parents=True, exist_ok=True)
                        for rel in task_files:
                            src = candidate_dir / rel
                            if src.is_file():
                                atomic_copy_file(src, snap_dir / rel)
                        rec.current_version = next_v
                        rec.history_versions.append(next_v)
                        rec.files_written = sorted(set(task_files))
                        rec.status = "merged"
                        rec.accepted_artifact_version = target_version
                        rec.stale = False
                        rec.stale_reason = ""
                        rec.stale_since = ""
                        if rec.review_status == "stale":
                            rec.review_status = "none"
                        # TWK-05/08: non-manual (mock / normal / micro-tweak) merges also
                        # persist a task-scoped candidate snapshot + version/fingerprint so
                        # downstream evidence (micro-tweak receipt, L2 reconciliation) can
                        # trace which candidate was actually merged. Manual-review candidates
                        # that were already approved are bound as-is and never regenerated.
                        already_approved = (
                            rec.review_status == "approved"
                            and bool(rec.candidate_id)
                            and int(rec.approved_candidate_version or 0) == int(rec.candidate_version or 0)
                            and rec.approved_candidate_fingerprint == rec.candidate_fingerprint
                        )
                        if is_targeted and not already_approved:
                            self._persist_task_candidate(
                                project_id=project_id,
                                task=rec,
                                spec=spec,
                                pkg=pkg,
                                sandbox_dir=candidate_dir,
                                changed_files=task_files,
                                auto_qa_passed=True,
                                project_execution_mode=execution_mode,
                                micro_tweak_order_id=rec.open_tweak_order_id,
                            )
                            rec.review_status = "none"
                            fresh_candidate_ids.append(rec.candidate_id)
                    elif rec.status == "running":
                        rec.status = "merged"
                        if is_targeted:
                            rec.accepted_artifact_version = target_version
                            rec.stale = False
                            rec.stale_reason = ""
                            rec.stale_since = ""
                            if rec.review_status == "stale":
                                rec.review_status = "none"
                    elif (
                        is_targeted
                        and rec.status in ("pending", "running")
                        and (rec.candidate_id or rec.history_versions)
                    ):
                        # Targeted group rework may regenerate only some tasks;
                        # unchanged tasks (e.g. deterministic audio or art that
                        # only touches asset_manifest.json) produce no candidate
                        # diff entry. They still belong to this merged group and
                        # their candidate/files are valid, so accept them
                        # alongside the rest of the group (otherwise final
                        # evidence integrity reports a false pending task).
                        prior_files = list(rec.files_written or [])
                        if not prior_files or all(
                            (candidate_dir / rel).is_file()
                            or (workspace / rel).is_file()
                            for rel in prior_files
                        ):
                            rec.status = "merged"
                            rec.accepted_artifact_version = target_version
                            rec.stale = False
                            rec.stale_reason = ""
                            rec.stale_since = ""
                            if rec.review_status == "stale":
                                rec.review_status = "none"

                l3_now.preview_ready = preview.ready
                l3_now.preview_url = preview.preview_url or (
                    self._preview_url(project_id, "index.html")
                    if (workspace / "index.html").exists()
                    else ""
                )
                l3_now.preview_key = preview.preview_key or compute_preview_key(workspace)
                l3_now.artifact_version = target_version
                l3_now.workspace_fingerprint = target_fp
                l3_now.last_committed_tx_id = txid
                l3_now.active_transaction = None
                merged_candidate_ids = [
                    t.candidate_id
                    for t in l3_now.tasks.values()
                    if t.group_id == pkg.group_id
                    and t.candidate_id
                    and (
                        (
                            t.review_status == "approved"
                            and int(t.approved_candidate_version or 0) == int(t.candidate_version or 0)
                            and t.approved_candidate_fingerprint == t.candidate_fingerprint
                        )
                        or t.candidate_id in fresh_candidate_ids
                    )
                ]
                merged_task_versions = {
                    tid: int(t.current_version)
                    for tid, t in l3_now.tasks.items()
                    if t.group_id == pkg.group_id
                }
                merged_tweak_order_ids = sorted(
                    {
                        t.open_tweak_order_id
                        for t in l3_now.tasks.values()
                        if t.group_id == pkg.group_id and t.open_tweak_order_id
                    }
                )
                receipt = MergeAndVerifyReceipt(
                    receipt_id=f"rcpt_{uuid.uuid4().hex[:12]}",
                    transaction_id=txid,
                    group_id=pkg.group_id,
                    wave_index=pkg.wave_index,
                    merged=True,
                    actual_minutes=elapsed_min,
                    snapshot_version=highest_version,
                    mechanical_checks=last_mech_checks,
                    independent_qa=last_qa,
                    seam_check=seam_check,
                    produced_files=candidate_diff,
                    preview_ready=l3_now.preview_ready,
                    preview_url=l3_now.preview_url,
                    artifact_version=target_version,
                    workspace_fingerprint=target_fp,
                    circuit_breaker_tripped=False,
                    error_summary="" if seam_check.passed else seam_check.detail,
                    source_spec_version=pkg.spec_version,
                    source_revision_id=pkg.source_revision_id,
                    merged_candidate_ids=merged_candidate_ids,
                    task_versions=merged_task_versions,
                    micro_tweak_order_ids=merged_tweak_order_ids,
                    completed_at=utc_now_iso(),
                )
                l3_now.receipts.append(receipt)
                # TWK-07: a micro-tweak order is one-shot; after the rework is
                # merged the scope binding is cleared so it can never stick to
                # a newer slice version.
                for t in l3_now.tasks.values():
                    if t.group_id == pkg.group_id and t.open_tweak_order_id:
                        t.open_tweak_order_id = ""
                        t.execution_mode = "standard"
                # A committed artifact change invalidates prior acceptance of all
                # dependent slices and any final report bound to the old version.
                had_prior_acceptance = any(
                    r.group_id == pkg.group_id and r.merged for r in l3_now.receipts[:-1]
                )
                invalidated_descendants: list[str] = []
                l3_now.final_report = None

                fn = self.l2_engine.ingest_l3_receipt
                try:
                    l2_new = fn(project_id, receipt, persist=False)
                except TypeError:
                    # Legacy test double that has no in-memory mode. Production
                    # L2Engine always accepts persist=False.
                    l2_new = fn(project_id, receipt)
                if inspect.isawaitable(l2_new):
                    l2_new = await l2_new
                if isinstance(l2_new, L2State):
                    l2_now = l2_new
                if merged_tweak_order_ids:
                    # TWK-07: the scoped micro-tweak order has now been fulfilled
                    # once by this merge; clear the L2 slice binding so it never
                    # sticks to a newer slice version.
                    for node in l2_now.nodes:
                        if node.open_tweak_order_id and node.open_tweak_order_id in merged_tweak_order_ids:
                            node.open_tweak_order_id = ""
                            node.execution_mode = "standard"
                    for order in getattr(l2_now, "micro_tweak_orders", []) or []:
                        if order.order_id in merged_tweak_order_ids:
                            order.status = "applied"
                            order.result_summary = (
                                order.result_summary or "微调已合流并生成新快照"
                            )
                # Ingest must run before invalidation: both production L2Engine
                # and test doubles reload L2 from storage, so mutating only the
                # pre-ingest copy would silently lose downstream invalidation
                # (and could unlock stale merged descendants).
                if had_prior_acceptance:
                    invalidated_descendants = self._invalidate_group_descendants(
                        l2_now, l3_now, pkg.group_id
                    )
                    if invalidated_descendants and l2_now.status == "AWAITING_RELEASE":
                        l2_now.status = "RUNNING"
                self.projects.save_l2_l3_transaction(project_id, l2_now, l3_now, current_layer="l3")

                try:
                    safe_rmtree(tx_dir)
                except Exception:
                    logger.warning("committed L3 transaction cleanup failed: %s", txid, exc_info=True)
                self.event_bus.emit_event(
                    project_id=project_id,
                    layer="l3",
                    kind="l3_group_merged",
                    actor="L3 原子合流器",
                    title=f"已合流 · {pkg.title}",
                    message=(
                        f"产出 {len(candidate_diff)} 个文件（快照 v{highest_version}，作品版本 r{target_version}），"
                        f"0-Token 接缝检查{'通过' if seam_check.passed else '存在告警'}。"
                    ),
                    payload={
                        "group_id": pkg.group_id,
                        "files": candidate_diff,
                        "snapshot_version": highest_version,
                        "artifact_version": target_version,
                        "transaction_id": txid,
                        "seam_passed": seam_check.passed,
                        "preview_key": l3_now.preview_key,
                        "invalidated_descendants": invalidated_descendants,
                    },
                )
                return l3_now, receipt, preview, seam_check
            except _MergeRejected:
                if not journal_started:
                    try:
                        safe_rmtree(tx_dir)
                    except Exception:
                        pass
                raise
            except Exception:
                if journal_started:
                    try:
                        self._recover_active_transaction_locked(project_id)
                    except Exception:
                        logger.exception("rollback after failed L3 merge failed for %s tx=%s", project_id, txid)
                else:
                    try:
                        safe_rmtree(tx_dir)
                    except Exception:
                        pass
                raise

    async def _produce_single_task(
        self,
        *,
        project_id: str,
        execution_mode: str,
        engine: Any,
        engine_id: str,
        sandbox_dir: Path,
        pkg: WaveTaskPackage,
        spec: Any,
        rec: TaskExecutionRecord,
        project_name: str,
        idea_text: str,
        attempt_feedback: str,
        prior_contents: dict[str, str],
        model_ids: set[str] | None = None,
    ) -> str:
        discipline = spec.discipline
        is_rework = rec.rework_count > 0 or bool(attempt_feedback.strip())

        # Rule 7.2D #10: 0-Token scaffold ONLY when zero rework/rejection history!
        if discipline == "foundation" and not is_rework:
            profile = {
                "project_id": project_id,
                "project_name": project_name,
                "idea_text": idea_text,
                "engine_id": engine_id,
                "spec_version": pkg.spec_version,
            }
            self._scaffold_sandbox(engine, sandbox_dir, profile, engine_id)
            rec.model_used = "0-token-scaffold"
            return "deterministic"

        # Audio is ALWAYS 0-Token WAV waveform synthesis!
        if discipline == "audio":
            self._produce_audio_assets(sandbox_dir, pkg, spec, rec)
            rec.model_used = "0-token-wav-synth"
            return "deterministic"

        # Real API mode: NEVER silently fall back to mock templates!
        if execution_mode == "real":
            return await self._produce_task_real(
                project_id=project_id,
                engine_id=engine_id,
                sandbox_dir=sandbox_dir,
                pkg=pkg,
                spec=spec,
                rec=rec,
                project_name=project_name,
                idea_text=idea_text,
                attempt_feedback=attempt_feedback,
                prior_contents=prior_contents,
                is_rework=is_rework,
                model_ids=model_ids,
            )

        # Mock mode: produce genuinely playable HTML5 / valid Godot 4 files
        self._produce_task_mock(
            engine_id=engine_id,
            sandbox_dir=sandbox_dir,
            pkg=pkg,
            spec=spec,
            rec=rec,
            project_name=project_name,
            idea_text=idea_text,
            attempt_feedback=attempt_feedback,
            is_rework=is_rework,
        )
        rec.model_used = "mock-studio"
        return "mock"

    def _planned_audio_paths(self, pkg: WaveTaskPackage, spec: Any) -> dict[str, str]:
        """Canonical audio asset_id -> WAV path mapping for one task (shared by
        the deterministic producer and the cross-discipline naming contract)."""
        frozen = self._resolve_slice_contract(pkg)
        if frozen is not None:
            items = [
                item for item in (frozen.get("audio_assets") or [])
                if isinstance(item, dict) and item.get("asset_id") and item.get("path")
            ]
            wanted = list(getattr(spec, "asset_ids", None) or [])
            if wanted:
                picked = [item for item in items if item["asset_id"] in wanted]
                if not picked:
                    # 冻结契约是唯一真相源：任务声明的 asset_ids 若与契约
                    # 无交集（历史包/别名漂移），仍按契约登记集完整产出，
                    # 避免确定性音频流水线漏产导致下游引用未登记 ID。
                    picked = list(items)
            else:
                picked = list(items)
            return {
                str(item["asset_id"]): _normalize_rel_posix(str(item["path"]))
                for item in picked
            }
        target_ids = list(spec.asset_ids or [])
        contract_ids = [item.asset_id for item in effective_audio_contract(pkg)]
        if contract_ids and (
            not target_ids or set(target_ids).issubset(set(contract_ids))
        ):
            # The deterministic producer must synthesize the full registered
            # ledger, not just the ids that the current module happens to name.
            target_ids = contract_ids
        if not target_ids:
            target_ids = ["sfx_collect", "sfx_hit", "sfx_click"] if pkg.is_pilot_slice else ["sfx_victory", "sfx_defeat"]

        # Map audio asset IDs to write paths within spec.write_scopes
        audio_dir = "assets/audio"
        for scope in spec.write_scopes:
            norm = _normalize_rel_posix(scope)
            if norm.startswith("assets/"):
                parts = norm.split("/")
                if len(parts) >= 2:
                    audio_dir = "/".join(parts[:-1])
                    break

        exact_scopes = [
            _normalize_rel_posix(scope) for scope in spec.write_scopes
            if scope.lower().endswith(".wav") and not any(char in scope for char in "*?[")
        ]
        scoped_paths: dict[str, str] = {}
        for index, asset_id in enumerate(target_ids):
            safe_id = re.sub(r"[^a-zA-Z0-9_-]", "_", asset_id)
            scoped_paths[asset_id] = (
                exact_scopes[index] if len(exact_scopes) == len(target_ids)
                else self._pick_scoped_path(spec.write_scopes, f"{audio_dir}/{safe_id}.wav", ".wav")
            )
        if len(set(scoped_paths.values())) != len(scoped_paths):
            raise WorkbenchError(
                "L2_DAG_INVALID", layer="l3", meaning="同组音频资源需要各自独立的 WAV 写域。",
                details={"group_id": pkg.group_id, "task_id": spec.task_id},
            )
        return scoped_paths

    def _planned_art_paths(self, spec: Any) -> dict[str, str]:
        """Canonical SVG asset_id -> path mapping for one art task.

        When a task has one exact SVG write scope and several asset_ids (one SVG
        that groups several visual subjects), every target asset_id shares the
        same canonical file path and is registered to it.
        """
        asset_ids = list(spec.asset_ids or [])
        if not asset_ids:
            return {}
        exact_scopes = [
            _normalize_rel_posix(scope) for scope in (spec.write_scopes or [])
            if scope.lower().endswith(".svg") and not any(char in scope for char in "*?[")
        ]
        if not exact_scopes:
            return {}
        if len(exact_scopes) == len(asset_ids):
            return {aid: exact_scopes[index] for index, aid in enumerate(asset_ids)}
        return {aid: exact_scopes[0] for aid in asset_ids}

    def _canonical_task_path(self, spec: Any) -> str:
        exact_scopes = [
            _normalize_rel_posix(scope) for scope in (spec.write_scopes or [])
            if not any(char in scope for char in "*?[")
        ]
        if len(exact_scopes) == 1:
            return exact_scopes[0]
        return ""

    def _narrative_asset_id(self, spec: Any) -> str:
        ids = list(spec.asset_ids or [])
        if ids:
            return ids[0]
        return "copy_" + re.sub(r"[^a-zA-Z0-9_]", "_", spec.task_id)

    _SLICE_CONTRACT_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")

    def _resolve_slice_contract(self, pkg: WaveTaskPackage) -> dict[str, Any] | None:
        """Resolve and validate the frozen L2 slice contract.

        Returns None for legacy packages without a contract (falling back to the
        derived naming table). A present contract must be well-formed, its
        digest must match its content, and its group/spec/revision binding must
        match the package; otherwise production is stopped loudly (HUM-02 /
        HUM-08).
        """
        raw: Any = getattr(pkg, "slice_contract", None)
        if raw is None:
            extra = getattr(pkg, "model_extra", None)
            if isinstance(extra, dict):
                raw = extra.get("slice_contract")
        if raw is None:
            return None
        if hasattr(raw, "model_dump"):
            raw = raw.model_dump()
        if not isinstance(raw, dict):
            raise WorkbenchError(
                "L3_SLICE_CONTRACT_INVALID",
                layer="l3",
                meaning="切片冻结契约格式非法：slice_contract 必须是对象。",
                details={"group_id": getattr(pkg, "group_id", "")},
            )
        contract: dict[str, Any] = {str(k): v for k, v in raw.items()}
        group_id = str(getattr(pkg, "group_id", "") or "")
        digest = str(contract.get("digest") or "")
        payload = {k: v for k, v in contract.items() if k != "digest"}
        try:
            expected = hashlib.sha256(
                json.dumps(
                    payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                ).encode("utf-8")
            ).hexdigest()
        except (TypeError, ValueError) as exc:
            raise WorkbenchError(
                "L3_SLICE_CONTRACT_INVALID",
                layer="l3",
                meaning=f"切片冻结契约无法规范化计算摘要：{exc}",
                details={"group_id": group_id},
            ) from exc
        if not self._SLICE_CONTRACT_DIGEST_RE.match(digest) or digest != expected:
            raise WorkbenchError(
                "L3_SLICE_CONTRACT_DIGEST_MISMATCH",
                layer="l3",
                meaning=(
                    f"切片冻结契约摘要校验失败（group={group_id}）：契约内容与 digest 不一致，"
                    "已停止生产，请重新冻结该切片的 slice_contract 后再运行。"
                ),
                details={
                    "group_id": group_id,
                    "actual_digest": digest,
                    "expected_digest": expected,
                },
            )
        mismatches: dict[str, dict[str, Any]] = {}
        if str(contract.get("group_id") or "") != group_id:
            mismatches["group_id"] = {
                "contract": contract.get("group_id"),
                "package": group_id,
            }
        spec_version = str(getattr(pkg, "spec_version", "") or "")
        if str(contract.get("spec_version") or "") != spec_version:
            mismatches["spec_version"] = {
                "contract": contract.get("spec_version"),
                "package": spec_version,
            }
        revision_id = str(getattr(pkg, "source_revision_id", "") or "")
        if str(contract.get("revision_id") if contract.get("revision_id") is not None else "") != revision_id:
            mismatches["revision_id"] = {
                "contract": contract.get("revision_id"),
                "package": revision_id,
            }
        contract_version = contract.get("contract_version")
        if (
            not isinstance(contract_version, int)
            or isinstance(contract_version, bool)
            or contract_version < 1
        ):
            mismatches["contract_version"] = {
                "contract": contract_version,
                "expected": ">= 1 的整数",
            }
        for key in (
            "audio_assets",
            "copy_keys",
            "numeric_constants",
            "file_assets",
            "acceptance_clauses",
        ):
            if not isinstance(contract.get(key), list):
                mismatches[key] = {
                    "contract": type(contract.get(key)).__name__,
                    "expected": "list",
                }
        if mismatches:
            fields = ", ".join(sorted(mismatches))
            raise WorkbenchError(
                "L3_SLICE_CONTRACT_MISMATCH",
                layer="l3",
                meaning=(
                    f"切片冻结契约与任务包绑定不一致（{fields}）：契约只对冻结时的切片、"
                    "策划版本与修订生效，已停止生产，请重新冻结该切片契约。"
                ),
                details={"group_id": group_id, "mismatches": mismatches},
            )
        return contract

    def _slice_contract_owner_task(
        self,
        pkg: WaveTaskPackage,
        *,
        asset_id: str = "",
        source: str = "",
        path: str = "",
    ) -> Any:
        tasks = list(getattr(pkg, "tasks", None) or [])
        if asset_id:
            for spec in tasks:
                if asset_id in (getattr(spec, "asset_ids", None) or []):
                    return spec
        if source:
            for spec in tasks:
                req_ids = getattr(spec, "req_ids", None) or []
                if source in req_ids:
                    return spec
        if path:
            for spec in tasks:
                if self._file_belongs_to_task(path, spec):
                    return spec
        for discipline in ("system", "foundation"):
            for spec in tasks:
                if getattr(spec, "discipline", "") == discipline:
                    return spec
        return tasks[0] if tasks else None

    def _frozen_contract_rows(
        self, pkg: WaveTaskPackage, contract: dict[str, Any]
    ) -> list[dict[str, str]]:
        """Convert a frozen contract into the naming-table row shape."""
        rows: list[dict[str, str]] = []

        def _row(
            *,
            asset_id: str,
            kind: str,
            path: str,
            label: str,
            spec: Any,
            referenced_by: str,
        ) -> dict[str, str]:
            rows.append({
                "asset_id": asset_id,
                "kind": kind,
                "path": _normalize_rel_posix(path) if path else "",
                "label": label,
                "discipline": getattr(spec, "discipline", "") if spec is not None else "",
                "task_id": getattr(spec, "task_id", "") if spec is not None else "",
                "pattern": "冻结契约逐字一致",
                "referenced_by": referenced_by,
                "required": "true",
                "location": "frozen_slice_contract",
            })

        for item in contract.get("file_assets") or []:
            if not isinstance(item, dict):
                continue
            asset_id = str(item.get("asset_id") or "").strip()
            path = str(item.get("path") or "").strip()
            if not asset_id and not path:
                continue
            spec = self._slice_contract_owner_task(
                pkg, asset_id=asset_id, path=path
            )
            _row(
                asset_id=asset_id,
                kind=str(item.get("kind") or "asset"),
                path=path,
                label=str(item.get("label") or ""),
                spec=spec,
                referenced_by="冻结契约资产清单",
            )
        for item in contract.get("audio_assets") or []:
            if not isinstance(item, dict):
                continue
            asset_id = str(item.get("asset_id") or "").strip()
            path = str(item.get("path") or "").strip()
            if not asset_id:
                continue
            spec = self._slice_contract_owner_task(pkg, asset_id=asset_id, path=path)
            _row(
                asset_id=asset_id,
                kind=f"audio/{item.get('kind') or 'sfx'}",
                path=path,
                label=str(item.get("label") or ""),
                spec=spec,
                referenced_by="程序/叙事数据按此ID引用",
            )
        narrative_spec = next(
            (s for s in list(pkg.tasks or []) if getattr(s, "discipline", "") == "narrative"),
            None,
        )
        narrative_path = (
            self._canonical_task_path(narrative_spec) if narrative_spec is not None else ""
        )
        for item in contract.get("copy_keys") or []:
            if not isinstance(item, dict):
                continue
            key = str(item.get("key") or "").strip()
            if not key:
                continue
            _row(
                asset_id=f"copy_key:{key}",
                kind="copy_key",
                path=narrative_path,
                label=f"交互文案键 {key}",
                spec=narrative_spec,
                referenced_by=str(item.get("referenced_by") or ""),
            )
        for item in contract.get("numeric_constants") or []:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            source = str(item.get("source") or "").strip()
            spec = self._slice_contract_owner_task(pkg, source=source)
            _row(
                asset_id=f"numeric:{name}",
                kind="numeric",
                path=self._canonical_task_path(spec) if spec is not None else "",
                label=(
                    f"数值常量 {name} = {item.get('value')}"
                    + (f" {item.get('unit')}" if item.get("unit") else "")
                ),
                spec=spec,
                referenced_by=source,
            )
        return rows

    def _format_frozen_slice_contract_prompt(
        self,
        pkg: WaveTaskPackage,
        contract: dict[str, Any],
        *,
        discipline: str,
    ) -> str:
        rows = self._frozen_contract_rows(pkg, contract)
        lines = [
            "【切片冻结契约（唯一真相源 · 全工种与验收唯一口径）】",
            (
                f"contract_version={contract.get('contract_version')} | "
                f"digest={contract.get('digest')} | group_id={contract.get('group_id')} | "
                f"spec_version={contract.get('spec_version')} | "
                f"revision_id={contract.get('revision_id')} | "
                f"frozen_at={contract.get('frozen_at', '')}"
            ),
            "本契约已通过摘要校验并冻结：以下编号验收条款、资产ID、规范路径、文案键与数值常量"
            "在所有工种提示与独立审校中逐字一致，不得改名、换目录、改数值或另起别名。",
            "冻结验收条款（缺陷必须引用条款编号）：",
        ]
        clauses = contract.get("acceptance_clauses") or []
        if clauses:
            for clause in clauses:
                if isinstance(clause, dict):
                    lines.append(
                        f"- [{clause.get('id', '')}] ({clause.get('discipline', '')}) "
                        f"{clause.get('text', '')}"
                    )
                else:
                    lines.append(f"- {clause}")
        else:
            lines.append("-（本切片无编号验收条款）")
        lines.extend([
            "冻结资产与命名契约：",
            "资产ID | 类型 | 规范路径 | 说明 | 责任工种 | 命名规则 | 引用方",
        ])
        if rows:
            for row in rows:
                lines.append(
                    f"{row['asset_id']} | {row['kind']} | {row['path'] or '（未定路径）'} | "
                    f"{row['label']} | {row['discipline']} | {row.get('pattern', '')} | "
                    f"{row.get('referenced_by', '')}"
                )
        else:
            lines.append("（冻结契约未声明资产行）")
        keys = sorted({
            str(item.get("key"))
            for item in contract.get("copy_keys") or []
            if isinstance(item, dict) and item.get("key")
        })
        lines.append(
            "冻结文案键（必须逐字存在于 narrative.interaction_copy，程序只能引用以下键）："
            + (", ".join(keys) if keys else "（无）")
        )
        lines.append(COPY_READ_INSTRUCTIONS)
        if discipline in ("narrative", "independent_qa"):
            lines.append("interaction_copy 由工作台按冻结契约写入，键和值逐字一致。叙事只负责其他字段。")
        lines.append("冻结数值常量契约（跨工种同一约束的数值必须一致，不得自行改写）：")
        constants = contract.get("numeric_constants") or []
        if constants:
            for item in constants:
                if not isinstance(item, dict):
                    continue
                unit = f" {item.get('unit')}" if item.get("unit") else ""
                lines.append(
                    f"- {item.get('name', '')} 比较值 = {item.get('value', '')}{unit} "
                    f"（来源: {item.get('source', '')}）"
                )
        else:
            lines.append("-（无）")
        lines.append(
            "冻结契约之外的命名/数值/文案键/音频ID 均属漂移；纯命名类问题会生成命名修复清单"
            "定向修复，不进入人工裁决。"
        )
        lines.append("所有影响玩法的数值必须与冻结数值常量契约一致；美术卡面、文案提示中的数字也必须逐字引用，不得自行换算或叠加。")
        task_targets: dict[str, list[str]] = {}
        for spec in list(pkg.tasks or []):
            if spec.discipline != discipline:
                continue
            if discipline == "art":
                planned = self._planned_art_paths(spec)
                for aid in list(spec.asset_ids or []):
                    if planned.get(aid):
                        task_targets.setdefault(planned[aid], []).append(aid)
            elif discipline == "audio":
                for aid, path in self._planned_audio_paths(pkg, spec).items():
                    task_targets.setdefault(path, []).append(aid)
            elif discipline == "narrative":
                path = self._canonical_task_path(spec)
                if path:
                    task_targets.setdefault(path, []).append(self._narrative_asset_id(spec))
            elif discipline in ("system", "foundation"):
                path = self._canonical_task_path(spec)
                if path:
                    task_targets.setdefault(path, []).append(f"module:{spec.task_id}")
        if task_targets:
            lines.append("本次工种规范写域：")
            for path, ids in task_targets.items():
                lines.append(f"- {path} <= {ids}")
        return "\n".join(lines)

    def _format_task_minimal_context_prompt(
        self,
        pkg: WaveTaskPackage,
        spec: Any,
        contract: dict[str, Any] | None,
    ) -> str:
        """Render only the tree-scoped branch context allocated to this task.

        The complete frozen slice contract is reserved for deterministic gates
        and whole-slice independent QA. Worker prompts receive their own clauses
        plus the referenced asset/copy-key/constant entries only.
        """
        context = build_task_minimal_context(contract, spec) if contract is not None else {}
        lines = ["【本任务最小上下文（树形裁剪 · 切片契约摘要）】"]
        if context:
            lines.append(
                f"contract_version={context.get('contract_version', '')} | "
                f"digest={context.get('digest', '')} | "
                f"group_id={context.get('group_id', pkg.group_id)} | "
                f"spec_version={context.get('spec_version', pkg.spec_version)} | "
                f"revision_id={context.get('revision_id', pkg.source_revision_id)}"
            )
            lines.append(
                "说明：完整冻结契约仅由后端确定性门与切片独立 QA 使用；"
                "你只负责本任务验收条款与下列被引用契约条目，不得改名、换目录、改数值或另起别名。"
            )
            lines.append("本任务验收条款（缺陷必须引用条款编号）：")
            clauses = context.get("acceptance_clauses") or []
            if clauses:
                for clause in clauses:
                    lines.append(
                        f"- [{clause.get('id', '')}] ({clause.get('discipline', '')}) "
                        f"{clause.get('text', '')}"
                    )
            else:
                lines.append("-（无）")
            lines.append("与本任务相关的资产（资产ID | 类型 | 规范路径 | 说明）：")
            assets = context.get("assets") or []
            if assets:
                for row in assets:
                    lines.append(
                        f"{row.get('asset_id', '')} | {row.get('kind', '')} | "
                        f"{row.get('path') or '（未定路径）'} | {row.get('label', '')}"
                    )
            else:
                lines.append("-（无）")
            copy_entries = [
                item
                for item in context.get("copy_keys") or []
                if isinstance(item, dict) and item.get("key")
            ]
            copy_lines = []
            for item in copy_entries:
                k = str(item.get("key"))
                frozen_text = item.get("text")
                copy_lines.append(f"{k}={frozen_text}" if frozen_text else k)
            lines.append(
                "冻结文案键（key=冻结原文，读取时逐字使用这些键）："
                + (", ".join(copy_lines) if copy_lines else "（无）")
            )
            if spec.discipline in ("system", "foundation"):
                lines.append(COPY_READ_INSTRUCTIONS)
            constants = context.get("numeric_constants") or []
            lines.append("冻结数值常量：")
            if constants:
                for item in constants:
                    unit = f" {item.get('unit')}" if item.get("unit") else ""
                    lines.append(
                        f"- {item.get('name', '')} = {item.get('value', '')}{unit}"
                        f"（来源: {item.get('source', '')}）"
                    )
            else:
                lines.append("-（无）")
            audio_ids = [str(a) for a in context.get("audio_ids") or [] if a]
            if audio_ids:
                lines.append(
                    "权威音频资产契约（仅限以下已登记音频资产ID，逐字引用，禁止自行命名或编造未登记别名）："
                    + ", ".join(audio_ids)
                )
            return "\n".join(lines)
        lines.append("本任务验收条款（缺陷必须引用条款编号）：")
        for text in list(getattr(spec, "acceptance_clauses", []) or []):
            lines.append(f"- {text}")
        lines.append(f"允许写域：{list(getattr(spec, 'write_scopes', []) or [])}")
        lines.append(f"逻辑资产ID：{list(getattr(spec, 'asset_ids', []) or [])}")
        return "\n".join(lines)

    def _artifact_naming_contract(
        self, pkg: WaveTaskPackage, sandbox_dir: Path
    ) -> list[dict[str, str]]:
        """Project-wide naming contract table shared by every discipline.

        One row = one canonical name. Rows cover SVG/WAV/narrative assets,
        module files, interaction copy keys and numeric constants. The table is
        derived deterministically from the frozen task package (write scopes,
        asset_ids, audio contract, system-declared copy keys and constants)
        plus the runtime registry ``asset_manifest.json`` -- never from
        project-, model- or machine-specific hardcoded name lists.
        """
        frozen = self._resolve_slice_contract(pkg)
        if frozen is not None:
            return self._frozen_contract_rows(pkg, frozen)
        manifest = read_json_safe(sandbox_dir / "asset_manifest.json") or {}
        assets = manifest.get("assets") if isinstance(manifest, dict) else {}
        if not isinstance(assets, dict):
            assets = {}
        rows: list[dict[str, str]] = []
        seen_ids: set[str] = set()
        owner_by_asset: dict[str, tuple[str, str, str]] = {}
        for spec in list(pkg.tasks or []):
            ids = list(getattr(spec, "asset_ids", []) or [])
            if spec.discipline == "narrative" and not ids:
                ids = [self._narrative_asset_id(spec)]
            for aid in ids:
                owner_by_asset.setdefault(
                    str(aid),
                    (spec.discipline, str(getattr(spec, "task_id", "") or ""), str(getattr(spec, "title", "") or "")),
                )

        def add(
            asset_id: str,
            kind: str,
            path: str,
            label: str,
            discipline: str,
            task_id: str,
            **extra: object,
        ) -> None:
            norm_path = _normalize_rel_posix(path) if path else ""
            if not asset_id or asset_id in seen_ids:
                return
            seen_ids.add(asset_id)
            row: dict[str, str] = {
                "asset_id": asset_id,
                "kind": kind,
                "path": norm_path,
                "label": label,
                "discipline": discipline,
                "task_id": task_id,
            }
            for key in ("pattern", "referenced_by", "required", "location"):
                value = extra.get(key)
                if value not in (None, "", False, []):
                    row[key] = str(value)
            rows.append(row)

        kind_owner = {"svg": "art", "wav": "audio", "audio": "audio", "narrative": "narrative"}
        for aid, entry in assets.items():
            if isinstance(entry, dict):
                owner = owner_by_asset.get(str(aid))
                kind = str(entry.get("kind") or "asset")
                discipline = owner[0] if owner else kind_owner.get(kind, "registered")
                task_id = owner[1] if owner else ""
                add(str(aid), kind, str(entry.get("path") or ""),
                    str(entry.get("label") or aid), discipline, task_id)

        for spec in list(pkg.tasks or []):
            if spec.discipline == "audio":
                for aid, path in self._planned_audio_paths(pkg, spec).items():
                    entry = assets.get(aid)
                    if isinstance(entry, dict) and entry.get("path"):
                        continue
                    add(aid, "wav", path, f"音效 {aid}", "audio", spec.task_id)
        for item in effective_audio_contract(pkg):
            if item.asset_id in assets:
                continue
            task_id = next((s.task_id for s in (pkg.tasks or []) if s.discipline == "audio"), "")
            add(item.asset_id, item.kind, "", item.label or item.asset_id, "audio", task_id)

        for spec in list(pkg.tasks or []):
            if spec.discipline == "art":
                planned = self._planned_art_paths(spec)
                for aid in list(spec.asset_ids or []):
                    entry = assets.get(aid)
                    if isinstance(entry, dict) and entry.get("path"):
                        continue
                    path = planned.get(aid, "")
                    if not path:
                        continue
                    add(aid, "svg", path, f"矢量资产 {aid}", "art", spec.task_id)
            elif spec.discipline == "narrative":
                path = self._canonical_task_path(spec)
                if not path:
                    continue
                for aid in (list(spec.asset_ids or []) or [self._narrative_asset_id(spec)]):
                    entry = assets.get(aid)
                    if isinstance(entry, dict) and entry.get("path"):
                        continue
                    add(aid, "narrative", path, f"文案 {spec.title}", "narrative", spec.task_id)
            elif spec.discipline in ("system", "foundation"):
                path = self._canonical_task_path(spec)
                if not path:
                    continue
                add(f"module:{spec.task_id}", "module", path, spec.title, spec.discipline, spec.task_id)

        # Interaction copy keys are rows of the same contract table (owner:
        # narrative; consumer: system modules). They are derived from what the
        # produced module declares/references and what narrative provides, so
        # no key name or prefix is hardcoded.
        snake_pattern = r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$"
        system_refs = self._system_copy_key_refs(pkg, sandbox_dir)
        narrative_copy = self._narrative_interaction_copy_keys(pkg, sandbox_dir)
        narrative_tasks: dict[str, Any] = {}
        for spec in list(pkg.tasks or []):
            if spec.discipline != "narrative":
                continue
            rel = self._canonical_task_path(spec)
            if rel:
                narrative_tasks[rel] = spec
        key_owner_path: dict[str, str] = {}
        for rel in narrative_tasks:
            fp = sandbox_dir / rel
            if not fp.is_file():
                continue
            try:
                data = json.loads(fp.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            copy = data.get("interaction_copy") if isinstance(data, dict) else None
            if isinstance(copy, dict):
                for key in copy:
                    key_owner_path.setdefault(str(key), rel)
        fallback_copy_rel = next(iter(narrative_tasks), "")
        referenced_keys = {key for keys in system_refs.values() for key in keys}
        for key in sorted(referenced_keys | set(narrative_copy)):
            rel = key_owner_path.get(key, fallback_copy_rel)
            spec = narrative_tasks.get(rel)
            referrers = sorted(module_rel for module_rel, keys in system_refs.items() if key in keys)
            add(
                key,
                "copy_key",
                rel,
                f"交互文案键 narrative.interaction_copy.{key}",
                "narrative",
                str(getattr(spec, "task_id", "") or "") if spec else "",
                pattern=snake_pattern,
                referenced_by=", ".join(referrers) if referrers else "narrative.interaction_copy",
                required=True,
                location=f"narrative.interaction_copy.{key}",
            )

        # Numeric constants declared at the top of system modules are rows of
        # the same table; art/narrative/QA must quote them instead of copying
        # numbers by hand.
        for item in self._system_numeric_constants(pkg, sandbox_dir):
            add(
                item["name"],
                "constant",
                item["path"],
                f"{item['name']} = {item['value']}",
                item["discipline"],
                item["task_id"],
                pattern="顶层数值常量，跨工种逐字引用",
                referenced_by="art, narrative, independent_qa",
                required=True,
                location=item["name"],
            )
        return rows

    def _format_artifact_naming_contract_prompt(
        self, pkg: WaveTaskPackage, sandbox_dir: Path, *, discipline: str
    ) -> str:
        frozen = self._resolve_slice_contract(pkg)
        if frozen is not None:
            lines = [
                self._format_frozen_slice_contract_prompt(pkg, frozen, discipline=discipline)
            ]
            if discipline in ("art", "narrative", "independent_qa"):
                lines.extend(self._format_art_display_tables_prompt(pkg, sandbox_dir))
            if discipline in ("system", "foundation", "independent_qa"):
                lines.extend(self._format_system_coin_rules_prompt(pkg, sandbox_dir))
            return "\n".join(lines)
        rows = self._artifact_naming_contract(pkg, sandbox_dir)
        lines = [
            "【项目资产命名契约（全工种强对齐 · 唯一真相源 asset_manifest.json）】",
            "资产ID | 类型 | 规范路径 | 说明 | 责任工种 | 命名规则 | 引用方",
        ]
        if rows:
            for row in rows:
                lines.append(
                    f"{row['asset_id']} | {row['kind']} | {row['path'] or '（首次落盘后登记）'} | "
                    f"{row['label']} | {row['discipline']} | {row.get('pattern', '')} | {row.get('referenced_by', '')}"
                )
        else:
            lines.append("（暂无已登记资产，按下述规则首次登记）")
        lines.append(
            "本表由切片任务包与 asset_manifest.json 确定性生成，一行一个规范名字（资产ID/模块/交互文案键/数值常量），"
            "全工种（程序/美术/音频/文案/独立审校）共用同一张表、同一行ID。"
            "资产命名和交互文案读取由机械门校验，"
            "不依赖任何项目、模型或机器特有的硬编码名单。"
        )
        task_targets: dict[str, list[str]] = {}
        for spec in list(pkg.tasks or []):
            if spec.discipline != discipline:
                continue
            if discipline == "art":
                planned = self._planned_art_paths(spec)
                for aid in list(spec.asset_ids or []):
                    if planned.get(aid):
                        task_targets.setdefault(planned[aid], []).append(aid)
            elif discipline == "audio":
                for aid, path in self._planned_audio_paths(pkg, spec).items():
                    task_targets.setdefault(path, []).append(aid)
            elif discipline == "narrative":
                path = self._canonical_task_path(spec)
                if path:
                    task_targets.setdefault(path, []).append(self._narrative_asset_id(spec))
            elif discipline in ("system", "foundation"):
                path = self._canonical_task_path(spec)
                if path:
                    task_targets.setdefault(path, []).append(f"module:{spec.task_id}")
        lines.extend([
            "强制规则（违反即机械/独立审校判缺陷）：",
            "1. 任何工种落盘的 file_path 必须逐字等于上表对应规范路径，不得改名、换目录、加序号或另起别名。",
            "2. 程序、文案、配置中引用的每个资产 ID 必须逐字来自上表；禁止编造或复用未登记的别名。",
            "3. 新资产首次落盘后必须按上表 asset_id 与 path 登记到 asset_manifest.json；已登记路径优先复用，不得在新写域重复生成。",
            "4. 美术一个 SVG 承载多个 asset_ids 时，全部登记为同一规范路径并在同一 SVG 内分组；文案 JSON 必须写入其规范路径并登记。",
            "5. 若模型返回的 file_path 与规范路径不同，系统会按规范路径落盘与登记；不得据此另建别名文件。",
            "6. 交互文案键采用小写 snake_case。" + COPY_READ_INSTRUCTIONS,
            "8. 程序模块必须把所有影响玩法的数值集中声明在文件顶层的命名常量（如 WAVE_ENEMY_TABLE、ELITE_WAVE_INDEX、ELITE_COUNT、CORE_MAX_HP、UPGRADE_DEFS、KILL_COIN_TABLE）；WAVE_ENEMY_TABLE 的第 N 项是第 N 波敌人总数（含精英），ELITE_COUNT 是其中精英数量且不得超过该波总数。美术卡面数字、文案简报/提示中的敌人数与波数、升级价格、核心血量、击杀金币必须逐字引用这些常量，不得自行编造、换算或叠加。",
        ])
        if discipline == "narrative":
            lines.extend(
                [
                    "叙事 JSON 字段结构强约束（违反会被 Schema 校验直接拒绝）：",
                    "- hud_hints、interaction_copy、ending_copy 必须是扁平的 {键: 单行字符串} 对象；每个值只能是字符串，禁止对象、数组或数字。",
                    "- characters 必须是对象数组；briefings 必须是字符串数组。",
                    "- 任务摘要中的界面提示条目仅供文案参考，必须转写为 hud_hints 中的一行字符串值，不得把 location/text/note 对象直接作为值。",
                    "- 兼容旧切片：为实际界面文案读取提供对应的小写 snake_case 键和原文。",
                ]
            )
        if discipline in ("narrative", "independent_qa"):
            system_copy_keys = sorted({key for keys in self._system_copy_key_refs(pkg, sandbox_dir).values() for key in keys})
            if system_copy_keys:
                lines.append(
                    "系统模块实际引用的交互文案键（narrative.interaction_copy 必须逐字提供以下全部键，不得改拼写）："
                )
                lines.append(", ".join(system_copy_keys))
        if discipline in ("system", "foundation"):
            existing_copy = self._narrative_interaction_copy_keys(pkg, sandbox_dir)
            if existing_copy:
                lines.append(
                    "narrative 现有 interaction_copy 键（系统模块引用文案键时必须逐字使用这些键）："
                )
                lines.append(", ".join(sorted(existing_copy)))
        numeric_contract = self._extract_system_numeric_contract(pkg, sandbox_dir)
        if numeric_contract:
            lines.append("【系统模块数值契约（唯一真相源 · 跨工种数值必须逐字一致）】")
            lines.append(
                "以下常量来自本切片已落盘的程序模块。美术卡面数字、文案简报/提示中的敌人数、波数、精英数、"
                "核心血量、升级价格、击杀金币等必须与下表逐字一致，禁止自行编造、换算或叠加"
                "（WAVE_ENEMY_TABLE 的值为第 N 波敌人总数，含精英；ELITE_COUNT 为其中精英数量）。"
            )
            lines.extend(numeric_contract)
        if discipline in ("art", "narrative", "independent_qa"):
            lines.extend(self._format_art_display_tables_prompt(pkg, sandbox_dir))
        if discipline in ("system", "foundation", "independent_qa"):
            lines.extend(self._format_system_coin_rules_prompt(pkg, sandbox_dir))
        if task_targets:
            lines.append("本次工种规范写域：")
            for path, ids in task_targets.items():
                lines.append(f"- {path} <= {ids}")
        return "\n".join(lines)

    def _system_copy_key_refs(self, pkg: WaveTaskPackage, sandbox_dir: Path) -> dict[str, list[str]]:
        refs: dict[str, list[str]] = {}
        for rel, code in self._system_module_sources(pkg, sandbox_dir):
            if Path(rel).suffix.lower() not in (".js", ".mjs", ".cjs", ".ts", ".gd"):
                continue
            reads = find_copy_reads(code, gdscript=rel.lower().endswith(".gd"))
            keys = sorted({read.key for read in reads if read.key is not None})
            if keys:
                refs[rel] = keys
        return refs

    @staticmethod
    def _frozen_copy_texts(contract: dict[str, Any]) -> dict[str, str | None]:
        return {
            row["key"]: row.get("text")
            for row in contract.get("copy_keys") or []
            if isinstance(row, dict) and isinstance(row.get("key"), str)
        }

    def _narrative_copy_projection(
        self, pkg: WaveTaskPackage, spec: Any, contract: dict[str, Any]
    ) -> dict[str, str]:
        # A slice has one runtime table. Additional narrative files can hold
        # their own briefings/hints, but do not define alternative copy keys.
        owner = next((task for task in pkg.tasks if task.discipline == "narrative"), None)
        if owner is None or owner.task_id != spec.task_id:
            return {}
        return {
            key: text for key, text in self._frozen_copy_texts(contract).items()
            if isinstance(text, str) and text.strip()
        }

    _SVG_WAVE_ENEMY_RE = re.compile(
        r"第\s*(\d+)\s*波[^。；;\n<]{0,20}?敌(?:人数?|军)?\s*[:：]?\s*(\d+)"
    )
    _SVG_ENEMY_WAVE_RE = re.compile(
        r"敌(?:人数?|军)?\s*[:：]?\s*(\d+)[^。；;\n<]{0,20}?第\s*(\d+)\s*波"
    )

    def _svg_display_chunks(self, svg_text: str) -> list[str]:
        chunks = re.findall(r"<text\b[^>]*>([\s\S]*?)</text>", svg_text)
        chunks += re.findall(r"<title\b[^>]*>([\s\S]*?)</title>", svg_text)
        chunks += re.findall(r"""(?:aria-label|title)\s*=\s*["']([^"']+)["']""", svg_text)
        cleaned: list[str] = []
        for chunk in chunks:
            text = re.sub(r"<[^>]+>", "", chunk)
            text = re.sub(r"\s+", " ", text).strip()
            if text:
                cleaned.append(text)
        return cleaned

    def _svg_wave_number_errors(
        self, svg_text: str, enemy_table: list[float]
    ) -> list[str]:
        """Conservative mechanical check: only explicit "第N波 + 敌人数M" pairs."""
        errors: list[str] = []
        if not enemy_table:
            return errors
        for chunk in self._svg_display_chunks(svg_text):
            forward_pairs = list(self._SVG_WAVE_ENEMY_RE.finditer(chunk))
            for m in forward_pairs:
                wave = int(m.group(1))
                count = int(m.group(2))
                if 1 <= wave <= len(enemy_table) and count != int(enemy_table[wave - 1]):
                    errors.append(
                        f"文本“{chunk[:70]}”写第 {wave} 波敌人数 {count}，"
                        f"但 WAVE_ENEMY_TABLE[{wave - 1}] = {int(enemy_table[wave - 1])}"
                    )
            for m in self._SVG_ENEMY_WAVE_RE.finditer(chunk):
                if any(m.start() < pair.end() and pair.start() < m.end() for pair in forward_pairs):
                    continue
                count = int(m.group(1))
                wave = int(m.group(2))
                if 1 <= wave <= len(enemy_table) and count != int(enemy_table[wave - 1]):
                    errors.append(
                        f"文本“{chunk[:70]}”写敌人数 {count} / 第 {wave} 波，"
                        f"但 WAVE_ENEMY_TABLE[{wave - 1}] = {int(enemy_table[wave - 1])}"
                    )
        return sorted(set(errors))

    def _narrative_interaction_copy_keys(
        self, pkg: WaveTaskPackage, sandbox_dir: Path
    ) -> dict[str, str]:
        collected: dict[str, str] = {}
        for spec in list(pkg.tasks or []):
            if spec.discipline != "narrative":
                continue
            rel = self._canonical_task_path(spec)
            if not rel:
                continue
            fp = sandbox_dir / rel
            if not fp.is_file():
                continue
            try:
                data = json.loads(fp.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            copy = data.get("interaction_copy") if isinstance(data, dict) else None
            if isinstance(copy, dict):
                for key, value in copy.items():
                    collected[str(key)] = str(value)
        return collected

    _SYSTEM_NUMERIC_DECL_RE = re.compile(
        r"\b(?:var|const|let)\s+([A-Z][A-Z0-9_]{2,})\s*=\s*"
        r"(\[[^\]]{0,400}\]|-?\d+(?:\.\d+)?|\{[\s\S]{0,900}?\})\s*;"
    )

    def _system_numeric_constants(
        self, pkg: WaveTaskPackage, sandbox_dir: Path
    ) -> list[dict[str, str]]:
        """Structured top-level numeric constants declared by system modules.

        Generic extraction: any top-level upper-case ``var/const/let NAME =``
        declaration whose literal carries a number becomes a contract row.
        No constant name is hardcoded, so the same rule works for every
        project, model and engine.
        """
        entries: list[dict[str, str]] = []
        seen: set[str] = set()
        for spec in list(pkg.tasks or []):
            if spec.discipline not in ("system", "foundation"):
                continue
            rel = self._canonical_task_path(spec)
            if not rel:
                continue
            fp = sandbox_dir / rel
            if not fp.is_file():
                continue
            try:
                text = fp.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for name, raw_value in self._SYSTEM_NUMERIC_DECL_RE.findall(text):
                if name in seen:
                    continue
                compact = re.sub(r"\s+", " ", raw_value).strip()
                if not compact or not re.search(r"\d", compact):
                    continue
                if len(compact) > 420:
                    compact = compact[:417] + "..."
                seen.add(name)
                entries.append({
                    "name": name,
                    "value": compact,
                    "path": rel,
                    "task_id": str(getattr(spec, "task_id", "") or ""),
                    "discipline": spec.discipline,
                    "title": str(getattr(spec, "title", "") or ""),
                })
                if len(entries) >= 16:
                    return entries
        return entries

    def _extract_system_numeric_contract(
        self, pkg: WaveTaskPackage, sandbox_dir: Path
    ) -> list[str]:
        """Collect top-level numeric constants from the slice's system module.

        These constants are the single source of truth that art/narrative copy
        must quote verbatim (enemy counts, elite counts, core HP, prices...).
        """
        return [
            f"- {item['name']} = {item['value']}"
            for item in self._system_numeric_constants(pkg, sandbox_dir)
        ]

    # ------------------------------------------------------------------
    # Deterministic display-state injection (wave table / shop table /
    # coin-source rules) shared by art, narrative, system and QA prompts.
    # ------------------------------------------------------------------

    def _system_module_sources(
        self, pkg: WaveTaskPackage, sandbox_dir: Path
    ) -> list[tuple[str, str]]:
        sources: list[tuple[str, str]] = []
        for spec in list(pkg.tasks or []):
            if spec.discipline not in ("system", "foundation"):
                continue
            rel = self._canonical_task_path(spec)
            if not rel:
                continue
            fp = sandbox_dir / rel
            if not fp.is_file():
                continue
            try:
                sources.append((rel, fp.read_text(encoding="utf-8", errors="replace")))
            except OSError:
                continue
        return sources

    @staticmethod
    def _js_balanced_block(text: str, open_index: int) -> str:
        """Return the body between a bracket pair starting at ``open_index``."""
        if open_index < 0 or open_index >= len(text) or text[open_index] not in "{[":
            return ""
        open_ch = text[open_index]
        close_ch = "}" if open_ch == "{" else "]"
        depth = 0
        quote: str | None = None
        escaped = False
        for idx in range(open_index, len(text)):
            ch = text[idx]
            if quote:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == quote:
                    quote = None
                continue
            if ch in "\"'`":
                quote = ch
                continue
            if ch == open_ch:
                depth += 1
            elif ch == close_ch:
                depth -= 1
                if depth == 0:
                    return text[open_index + 1:idx]
        return ""

    def _js_assignment_value_start(self, text: str, name: str) -> int:
        m = re.search(
            rf"(?:\b(?:var|let|const)\s+)?\b{re.escape(name)}\s*=\s*",
            text,
        )
        if not m:
            return -1
        return m.end()

    def _js_assignment_literal(self, text: str, name: str) -> str:
        start = self._js_assignment_value_start(text, name)
        if start < 0:
            return ""
        probe = text[start:start + 80].lstrip()
        if probe.startswith("Object.freeze"):
            brace = text.find("{", start)
            bracket = text.find("[", start)
            idxs = [i for i in (brace, bracket) if i >= 0]
            if not idxs:
                return ""
            start = min(idxs)
            probe = text[start:start + 1]
        elif probe[:1] in "{[":
            start = text.index(probe[0], start)
        else:
            return ""
        body = self._js_balanced_block(text, start)
        if not body and text[start] not in "{}":
            # Empty object/array literal is valid.
            end = text.find("]", start) if text[start] == "[" else text.find("}", start)
            if end < 0:
                return ""
            return text[start:end + 1]
        end = start + len(body) + 2
        return text[start:end]

    def _js_declaration_source(self, text: str, name: str) -> str:
        m = re.search(
            rf"\b(?:var|let|const)\s+{re.escape(name)}\s*=\s*",
            text,
        )
        if not m:
            return ""
        start = m.end()
        probe = text[start:start + 80].lstrip()
        if probe.startswith("Object.freeze"):
            brace = text.find("{", start)
            bracket = text.find("[", start)
            idxs = [i for i in (brace, bracket) if i >= 0]
            if not idxs:
                return ""
            start = min(idxs)
            body = self._js_balanced_block(text, start)
            end = start + len(body) + 2
            return text[m.start():end] + ";"
        if probe[:1] in "{[":
            start = text.index(probe[0], start)
            body = self._js_balanced_block(text, start)
            end = start + len(body) + 2
            return text[m.start():end] + ";"
        semi = text.find(";", start)
        end = semi + 1 if semi != -1 else len(text)
        return text[m.start():end]

    def _js_number_list(self, text: str, name: str) -> list[float]:
        literal = self._js_assignment_literal(text, name)
        if not literal or not literal.startswith("["):
            return []
        return [
            float(v)
            for v in re.findall(r"-?\d+(?:\.\d+)?", literal)
        ]

    def _js_scalar_number(self, text: str, name: str) -> float | None:
        m = re.search(
            rf"\b{re.escape(name)}\s*=\s*(-?\d+(?:\.\d+)?)\s*;",
            text,
        )
        return float(m.group(1)) if m else None

    def _js_string_list(self, text: str, name: str) -> list[str]:
        literal = self._js_assignment_literal(text, name)
        if not literal or not literal.startswith("["):
            return []
        return [
            str(v)
            for v in re.findall(r"""["']([^"']+)["']""", literal)
        ]

    def _parse_upgrade_defs(self, text: str) -> list[dict[str, Any]]:
        literal = self._js_assignment_literal(text, "UPGRADE_DEFS")
        if not literal or not literal.startswith("{"):
            return []
        body = literal[1:-1]
        defs: list[dict[str, Any]] = []
        for m in re.finditer(
            r"([A-Za-z_][A-Za-z0-9_]*)\s*:\s*\{([^{}]*)\}", body
        ):
            uid, inner = m.group(1), m.group(2)
            price_m = re.search(
                r"\b(?:price|basePrice|base_price|cost|baseCost|base_cost|upgradePrice)\s*:\s*(-?\d+(?:\.\d+)?)",
                inner,
            )
            if not price_m:
                continue
            name_m = re.search(r"""\b(?:name|label|title)\s*:\s*["']([^"']+)["']""", inner)
            max_m = re.search(r"\b(?:maxLevel|max_level)\s*:\s*(\d+)", inner)
            defs.append({
                "id": uid,
                "price": float(price_m.group(1)),
                "name": name_m.group(1) if name_m else "",
                "max_level": int(max_m.group(1)) if max_m else None,
            })
        return defs

    def _extract_named_function(self, text: str, name: str) -> tuple[str, list[str]]:
        m = re.search(
            rf"\bfunction\s+{re.escape(name)}\s*\(([^)]*)\)\s*\{{",
            text,
        )
        if m:
            open_idx = text.rfind("{", m.start(), m.end())
            body = self._js_balanced_block(text, open_idx)
            end = open_idx + len(body) + 2
            params = [p.strip().split("=")[0].strip() for p in m.group(1).split(",") if p.strip()]
            return text[m.start():end], params
        m2 = re.search(
            rf"\b(?:var|let|const)\s+{re.escape(name)}\s*=\s*(?:function\s*)?\(([^)]*)\)\s*(?:=>\s*)?\{{",
            text,
        )
        if m2:
            open_idx = text.rfind("{", m2.start(), m2.end())
            body = self._js_balanced_block(text, open_idx)
            end = open_idx + len(body) + 2
            params = [p.strip().split("=")[0].strip() for p in m2.group(1).split(",") if p.strip()]
            return text[m2.start():end] + ";", params
        return "", []

    def _fallback_recommended_key(
        self, coins: float, upgrade_order: list[str], upgrade_defs: list[dict[str, Any]]
    ) -> str | None:
        price_by_id = {str(d["id"]): float(d["price"]) for d in upgrade_defs}
        for uid in list(upgrade_order) or list(price_by_id):
            price = price_by_id.get(uid)
            if price is not None and price <= coins:
                return uid
        return None

    def _evaluate_pick_recommended_key(
        self,
        system_text: str,
        coins: float,
        upgrade_order: list[str],
        upgrade_defs: list[dict[str, Any]],
    ) -> str | None:
        """Deterministically evaluate the system's own pickRecommendedKey.

        Runs the extracted function in a throwaway Node VM (no DOM, timeout)
        so the injected shop state table is computed from the very logic the
        system module ships. Falls back to first-affordable on any failure.
        """
        fn_src, params = self._extract_named_function(system_text, "pickRecommendedKey")
        node = shutil.which("node")
        if not fn_src or not node:
            return self._fallback_recommended_key(coins, upgrade_order, upgrade_defs)
        parts: list[str] = [fn_src]
        seen_funcs: set[str] = {"pickRecommendedKey"}
        queue = list(re.finditer(r"\b([a-zA-Z_$][\w$]*)\s*\(", fn_src))
        builtin = {
            "if", "for", "while", "switch", "function", "return", "Math", "Number",
            "parseInt", "parseFloat", "String", "Array", "Object", "JSON", "Boolean",
            "typeof", "isFinite", "isNaN",
        }
        for token in queue:
            helper_name = token.group(1)
            if helper_name in builtin or helper_name in seen_funcs:
                continue
            seen_funcs.add(helper_name)
            helper_src, _ = self._extract_named_function(system_text, helper_name)
            if helper_src:
                parts.append(helper_src)
        for const_name in (
            "UPGRADE_DEFS", "UPGRADE_ORDER", "WAVE_ENEMY_TABLE", "KILL_COIN_TABLE",
            "ELITE_WAVE_INDEX", "ELITE_COUNT", "CORE_MAX_HP",
        ):
            decl = self._js_declaration_source(system_text, const_name)
            if decl:
                parts.append(decl)
        args: list[str] = []
        for idx, raw_param in enumerate(params):
            param = raw_param.lower()
            if "def" in param:
                args.append("UPGRADE_DEFS")
            elif "order" in param:
                args.append("UPGRADE_ORDER")
            elif "state" in param:
                args.append(
                    "{coins:%s, coin:%s, gold:%s, levels:{}, upgrades:{}, upgradeLevels:{}}"
                    % (coins, coins, coins)
                )
            elif "coin" in param or "gold" in param or "money" in param:
                args.append(str(coins))
            elif "level" in param or "upgrade" in param or "owned" in param:
                args.append("{}")
            else:
                args.append(str(coins) if idx == 0 else "{}")
        if not args:
            args = [str(coins), "{}"]
        js = (
            "\n".join(parts)
            + "\nvar __rec_args = [" + ", ".join(args) + "];\n"
            + "__rec_result = (typeof pickRecommendedKey === 'function') ? pickRecommendedKey.apply(null, __rec_args) : null;\n"
        )
        script = (
            "const vm=require('vm');const sb={console:{log(){},warn(){},error(){}}};"
            "vm.createContext(sb);try{vm.runInContext("
            + json.dumps(js)
            + ", sb, {timeout:1500});const r=sb.__rec_result;"
            "process.stdout.write(JSON.stringify({ok:true,recommended:(r===null||r===undefined)?null:String(r)}));"
            "}catch(e){process.stdout.write(JSON.stringify({ok:false,error:String(e)}));}"
        )
        try:
            proc = subprocess.run(
                [node, "-e", script],
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )
            payload = json.loads((proc.stdout or "").strip().splitlines()[-1])
            if payload.get("ok"):
                rec = payload.get("recommended")
                return str(rec) if rec not in (None, "null", "undefined") else None
        except (OSError, subprocess.SubprocessError, ValueError, IndexError):
            pass
        return self._fallback_recommended_key(coins, upgrade_order, upgrade_defs)

    def _narrative_briefings(self, pkg: WaveTaskPackage, sandbox_dir: Path) -> list[str]:
        best: list[str] = []
        for spec in list(pkg.tasks or []):
            if spec.discipline != "narrative":
                continue
            rel = self._canonical_task_path(spec)
            if not rel:
                continue
            fp = sandbox_dir / rel
            if not fp.is_file():
                continue
            try:
                data = json.loads(fp.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            briefings = data.get("briefings") if isinstance(data, dict) else None
            if isinstance(briefings, list) and len(briefings) > len(best):
                best = [str(item) for item in briefings]
        return best

    def _format_art_display_tables_prompt(
        self, pkg: WaveTaskPackage, sandbox_dir: Path
    ) -> list[str]:
        sources = self._system_module_sources(pkg, sandbox_dir)
        if not sources:
            return []
        system_text = "\n".join(text for _, text in sources)
        enemy_table = self._js_number_list(system_text, "WAVE_ENEMY_TABLE")
        elite_wave = self._js_scalar_number(system_text, "ELITE_WAVE_INDEX")
        elite_count = self._js_scalar_number(system_text, "ELITE_COUNT")
        core_hp = self._js_scalar_number(system_text, "CORE_MAX_HP")
        upgrade_defs = self._parse_upgrade_defs(system_text)
        lines: list[str] = []
        if enemy_table:
            briefings = self._narrative_briefings(pkg, sandbox_dir)
            lines.append("【夜班日志卡显示状态表（用于核对同一波数据）】")
            lines.append("波次 | 敌人数 | 是否精英 | narrative 第N波第一人称短句原文")
            for idx, enemies in enumerate(enemy_table, start=1):
                is_elite = (
                    elite_wave is not None
                    and int(elite_wave) == idx
                    and (elite_count or 0) > 0
                )
                elite_desc = (
                    f"是（精英 {int(elite_count)} 只，已含在敌人数内）" if is_elite else "否"
                )
                brief = (
                    briefings[idx - 1]
                    if idx - 1 < len(briefings)
                    else "（文案尚未落盘，待 narrative 提供原文）"
                )
                lines.append(
                    f"第 {idx} 波 | 敌人数 {int(enemies)} | {elite_desc} | {brief}"
                )
            if core_hp is not None:
                lines.append(
                    f"核心血量上限为 CORE_MAX_HP = {int(core_hp)}，当前血量由运行时传入。"
                )
            lines.append(
                "正式界面使用运行时的同一波数据与逐波文案；波次、敌人数与血量各自渲染，避免在短句内重复。"
                "SVG 提供文字占位和互斥切换的状态图层；动态内容可留空，文案键只作为绑定属性。"
                "静态预览示例可引用表中同一行，禁止跨波混搭；ui_highlight_number 等装饰文本"
                "禁止出现没有波次标签的孤立“敌人数 N”数字。"
            )
        if upgrade_defs:
            order = self._js_string_list(system_text, "UPGRADE_ORDER") or [
                str(d["id"]) for d in upgrade_defs
            ]
            price_by_id = {str(d["id"]): float(d["price"]) for d in upgrade_defs}
            prices = [float(d["price"]) for d in upgrade_defs]
            sample_coins = (
                int((min(prices) + max(prices)) // 2)
                if max(prices) > min(prices)
                else int(max(prices))
            )
            full_coins = int(sum(prices))
            frozen = self._resolve_slice_contract(pkg)
            copy = (
                self._frozen_copy_texts(frozen) if frozen is not None
                else self._narrative_interaction_copy_keys(pkg, sandbox_dir)
            )
            lines.append("【商店面板显示状态表（用于验证样式的示例，正式界面由运行时填充）】")
            for label, coins in (
                (f"金币={sample_coins}（示例：既有可负担又有不可负担项）", sample_coins),
                (f"金币={full_coins}（示例：三项全部可负担）", full_coins),
            ):
                recommended = self._evaluate_pick_recommended_key(
                    system_text, coins, order, upgrade_defs
                )
                if recommended is not None and price_by_id.get(recommended, float("inf")) > coins:
                    recommended = None
                lines.append(f"{label}，pickRecommendedKey 推荐 = {recommended or '无'}：")
                lines.append("升级ID | 名称 | 价格 | 是否可负担 | 是否被 pickRecommendedKey 推荐")
                for uid in order:
                    if uid not in price_by_id:
                        continue
                    entry = next(d for d in upgrade_defs if str(d["id"]) == uid)
                    name = str(entry.get("name") or "")
                    if not name:
                        name = copy.get(f"shop_upgrade_{uid}_title") or copy.get(f"buy_{uid}") or "由运行时文案填充"
                    price = int(price_by_id[uid])
                    affordable = price_by_id[uid] <= coins
                    lines.append(
                        f"{uid} | {name} | {price} | "
                        f"{'可购买' if affordable else '金币不足（不可购买，禁用样式）'} | "
                        f"{'是（推荐）' if recommended == uid else '否'}"
                    )
            fn_src, _ = self._extract_named_function(system_text, "pickRecommendedKey")
            if fn_src:
                lines.append("pickRecommendedKey 源码（推荐标识只能落在其返回值上）：")
                lines.append(fn_src)
            lines.append(
                "SVG 提供可购买、禁用和推荐样式及文字占位。正式界面的金币、价格、可购买性和推荐均由程序根据当前游戏状态渲染。"
                "上表仅供预览核对，禁止把示例金币、可购买性或推荐项写入正式界面，推荐项必须在可负担集合内；"
                "可负担集合为空时展示明确的无推荐状态和金币不足提示，如需指引，可说明尚需多少金币，"
                "但不能把该项标记为推荐或可购买。"
            )
        if enemy_table or upgrade_defs:
            lines.append(
                "美术通用硬规则：SVG 中所有玩法相关数字必须带语义与所属波次/升级项标签；"
                "禁止无标签孤立数字。静态示例注明用途并对齐对应状态；正式界面的动态字段留给程序填充。"
            )
        return lines

    def _format_system_coin_rules_prompt(
        self, pkg: WaveTaskPackage, sandbox_dir: Path
    ) -> list[str]:
        sources = self._system_module_sources(pkg, sandbox_dir)
        if not sources:
            return []
        system_text = "\n".join(text for _, text in sources)
        enemy_table = self._js_number_list(system_text, "WAVE_ENEMY_TABLE")
        kill_table = self._js_number_list(system_text, "KILL_COIN_TABLE")
        upgrade_defs = self._parse_upgrade_defs(system_text)
        lines = ["【系统金币来源与可负担性硬规则（确定性约束）】"]
        if enemy_table and kill_table:
            rows: list[str] = []
            cumulative = 0.0
            for idx in range(1, len(enemy_table) + 1):
                rows.append(f"到第 {idx} 波前累计可得击杀金币 = {int(round(cumulative))}")
                per_kill = kill_table[idx - 1] if idx - 1 < len(kill_table) else kill_table[-1]
                cumulative += enemy_table[idx - 1] * per_kill
            lines.append(
                "按 KILL_COIN_TABLE × WAVE_ENEMY_TABLE 计算的到第 N 波前累计可得击杀金币（含全部击杀）："
            )
            lines.extend(rows)
            target_wave = min(5, len(enemy_table))
            before_five = sum(
                enemy_table[i]
                * (kill_table[i] if i < len(kill_table) else kill_table[-1])
                for i in range(max(0, target_wave - 1))
            )
            core = next((d for d in upgrade_defs if str(d["id"]) == "core_repair"), None)
            if core is not None:
                price = int(float(core["price"]))
                before_int = int(round(before_five))
                ok = price <= before_int
                lines.append(
                    f"core_repair 价格 = {price}；到第 {target_wave} 波前累计可得击杀金币 = {before_int}；"
                    f"要求 core_repair 价格 ≤ 到第 {target_wave} 波前累计可得击杀金币（"
                    f"{'当前满足' if ok else '当前不满足，必须调整价格表/击杀金币表或升级顺序使其满足'}）。"
                )
        lines.extend([
            "金币只能来自击杀奖励（WAVE_ENEMY_TABLE × KILL_COIN_TABLE）；禁止在运行时向 state.coins 补贴/补足差额："
            "禁止 coin_subsidy；禁止在 ensureEliteWaveRepairAffordable 等可负担性检查/修复函数里直接增加或改写 coins 余额；"
            "可负担性只能由当前金币余额与 UPGRADE_DEFS 价格表比较得出。",
        ])
        return lines

    def _produce_audio_assets(
        self,
        sandbox_dir: Path,
        pkg: WaveTaskPackage,
        spec: Any,
        rec: TaskExecutionRecord,
    ) -> None:
        manifest_path = sandbox_dir / "asset_manifest.json"
        scoped_paths = self._planned_audio_paths(pkg, spec)

        existing_assets: dict[str, Any] = {}
        if manifest_path.is_file():
            try:
                existing_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                if isinstance(existing_manifest, dict) and isinstance(
                    existing_manifest.get("assets"), dict
                ):
                    existing_assets = existing_manifest["assets"]
            except (OSError, ValueError):
                existing_assets = {}

        written: list[str] = []
        for asset_id, rel_path in scoped_paths.items():
            existing_entry = existing_assets.get(asset_id)
            registered_at_path = False
            if isinstance(existing_entry, dict):
                existing_rel = _normalize_rel_posix(str(existing_entry.get("path") or ""))
                registered_at_path = existing_rel == rel_path
                # A published registration owns the asset. Reuse its bytes
                # without touching the manifest or the earlier slice's files.
                if _is_safe_rel_path(existing_rel) and (sandbox_dir / existing_rel).is_file():
                    continue
            atomic_write_bytes(sandbox_dir / rel_path, _synthesize_asset_wav(asset_id))
            if not registered_at_path:
                update_manifest_entry(manifest_path, asset_id, rel_path, "wav", f"音效 {asset_id}")
            written.append(rel_path)
        rec.files_written = written

    def _pick_scoped_path(self, write_scopes: list[str], default_path: str, ext: str) -> str:
        norm_default = _normalize_rel_posix(default_path)
        stem = Path(norm_default).stem
        if not write_scopes or is_path_allowed(norm_default, write_scopes):
            return norm_default
        for raw in write_scopes:
            pat = _normalize_rel_posix(raw)
            if "*" not in pat and pat.endswith(ext) and stem in Path(pat).stem:
                return pat
        for raw in write_scopes:
            pat = _normalize_rel_posix(raw)
            if "*" not in pat and pat.endswith(ext):
                return pat
        for raw in write_scopes:
            pat = _normalize_rel_posix(raw)
            if "*" in pat:
                candidate = pat.replace("**", "main").replace("*", stem)
                if not candidate.endswith(ext):
                    base = candidate.rsplit(".", 1)[0]
                    candidate = base + ext
                if is_path_allowed(candidate, write_scopes):
                    return candidate
        return norm_default

    async def _call_llm_structured(
        self,
        *,
        project_id: str,
        slot: str,
        schema: type[BaseModel],
        system_prompt: str,
        user_prompt: str,
        avoid_families: list[str] | None = None,
        avoid_model_ids: list[str] | None = None,
        preferred_model_id: str = "",
    ) -> tuple[Any, str, str]:
        try:
            preferred_entry = None
            if (
                preferred_model_id
                and self.pool is not None
                and hasattr(self.llm_client, "invoke_structured_with_entry")
            ):
                try:
                    cfg = self.pool.get_config()
                    preferred_entry = next(
                        (
                            entry
                            for entry in cfg.entries
                            if entry.model_id == preferred_model_id
                            and entry.enabled
                            and entry.key_present
                        ),
                        None,
                    )
                except Exception:
                    preferred_entry = None
            if preferred_entry is not None and hasattr(
                self.llm_client, "invoke_structured_with_entry"
            ):
                result = await self.llm_client.invoke_structured_with_entry(
                    preferred_entry,
                    slot,
                    schema,
                    system_prompt,
                    user_prompt,
                    project_id=project_id,
                    temperature=0.4,
                    reasoning_effort=None,
                )
            else:
                kwargs: dict[str, Any] = {
                    "system_prompt": system_prompt,
                    "user_prompt": user_prompt,
                    "schema": schema,
                    "project_id": project_id,
                }
                if avoid_model_ids:
                    kwargs["avoid_model_ids"] = avoid_model_ids
                elif avoid_families:
                    # 兼容旧调用方：独立审校的隔离现在按真实模型 ID 执行。
                    kwargs["avoid_families"] = avoid_families
                result = await self.llm_client.invoke_structured(slot, **kwargs)
        except WorkbenchError as exc:
            self.projects.record_model_failure_attention(
                project_id,
                layer="l3",
                slot=slot,
                error=exc,
            )
            self.event_bus.emit_event(
                project_id=project_id,
                layer="l3",
                kind="model_failure",
                actor="模型调度层",
                title=f"L3 模型调用异常 ({slot})",
                message=exc.envelope.meaning,
                payload={"slot": slot, "code": exc.envelope.code},
            )
            raise

        self.projects.clear_model_failure_attention(project_id, slot=slot)
        # Extract payload & provenance cleanly from LLMClient result
        if isinstance(result, tuple) and len(result) >= 2:
            data, meta = result[0], result[1]
            model_id = str(getattr(meta, "model_id", "") or (meta.get("model_id", "") if isinstance(meta, dict) else ""))
            family = str(getattr(meta, "family", "") or (meta.get("family", "") if isinstance(meta, dict) else ""))
            return data, model_id, family
        if hasattr(result, "data") and hasattr(result, "model_id"):
            return result.data, str(getattr(result, "model_id", "")), str(getattr(result, "family", ""))
        return result, str(getattr(result, "model_id", slot)), str(getattr(result, "family", ""))

    @staticmethod
    def _record_producer_model_id(
        model_ids: set[str] | None, model_id: str
    ) -> None:
        """Collect the actual model IDs used to produce the current candidate."""
        mid = str(model_id or "").strip()
        if (
            model_ids is not None
            and mid
            and mid not in {
                "0-token-scaffold", "0-token-wav-synth", "mock-studio", "mock", "deterministic",
            }
        ):
            model_ids.add(mid)

    async def _produce_task_real(
        self,
        *,
        project_id: str,
        engine_id: str,
        sandbox_dir: Path,
        pkg: WaveTaskPackage,
        spec: Any,
        rec: TaskExecutionRecord,
        project_name: str,
        idea_text: str,
        attempt_feedback: str,
        prior_contents: dict[str, str],
        is_rework: bool,
        model_ids: set[str] | None = None,
    ) -> str:
        frozen_task_contract = self._resolve_slice_contract(pkg)
        if frozen_task_contract is not None:
            naming_contract_section = self._format_task_minimal_context_prompt(
                pkg, spec, frozen_task_contract
            )
            audio_contract_section = ""
        else:
            # Legacy packages without a frozen contract fall back to the
            # deterministically derived naming/audio tables for this task.
            naming_contract_section = self._format_artifact_naming_contract_prompt(
                pkg, sandbox_dir, discipline=spec.discipline
            )
            audio_contract_section = _format_audio_contract_prompt_clean(pkg)
        rework_section = ""
        if is_rework:
            previous_files = {}
            remaining = 48_000
            for rel, content in prior_contents.items():
                if not remaining or rel == "asset_manifest.json" or not is_path_allowed(rel, spec.write_scopes):
                    continue
                previous_files[rel] = {"content": content[:remaining], "full": len(content) <= remaining}
                remaining -= min(len(content), remaining)
            rework_section = f"\n\n【必须修复的返工反馈】\n{attempt_feedback}"
            if previous_files:
                excerpt = json.dumps(previous_files, ensure_ascii=False)
                rework_section += f"\n\n【本任务上一版产出】\n{excerpt}"
            rework_section += "\n请修复与本任务有关的问题，保留现有正确行为和接口。"

        if spec.discipline in ("system", "foundation"):
            replay_section = (
                plan_wave_replay(pkg).for_prompt()
                if engine_id in ("html5_canvas", "html5_web") and spec.discipline == "system" else ""
            )
            replay_section += runtime_scenario_prompt(frozen_runtime_scenarios(frozen_task_contract))
            upstream_section = (
                "\n既有已接入模块源码，仅供衔接："
                + json.dumps(self._replay_dependency_sources(pkg, sandbox_dir), ensure_ascii=False)
                if replay_section else ""
            )
            hard_constraints_text = str(getattr(pkg, "hard_constraints_summary", "") or "").strip()
            hard_constraints_section = f"项目硬约束：{hard_constraints_text}\n" if hard_constraints_text else ""
            code_convention_text = str(getattr(pkg, "code_convention", "") or "").strip()
            code_convention_section = (
                f"【引擎插件代码规范（必须严格遵守；违反将触发 0-Token 机械门失败）】\n{code_convention_text}\n\n"
                if code_convention_text
                else ""
            )
            sys_prompt = (
                "你是游策工作台 L3 程序系统工程师。只负责本任务写域与本任务验收条款，"
                "只输出严格符合 schema 的合法可运行代码，遵守独占写域。"
                "必须严格遵守任务上下文中的引擎插件代码规范。"
                "程序引用的所有音频 ID 必须逐字来自本任务最小上下文中登记的音频资产，"
                "不得虚构未登记的 sfx_/bgm_/vo_ 别名。"
                "跨工种联动以相邻导出接口与本任务最小上下文中的资产ID、文案键、数值常量为准；"
                "不要越界实现或修改其他工种负责的文件。"
            )
            user_prompt = (
                f"项目：{project_name}\n想法：{idea_text}\n引擎：{engine_id}\n"
                f"任务：{spec.title}\n需求：{spec.requirement_summary}\n"
                f"允许写域：{spec.write_scopes}\n逻辑资产：{spec.asset_ids}\n"
                f"验收条款：{spec.acceptance_clauses}\n"
                f"模块导出接口表（本切片模块导出 + 相邻节点接口）：{[i.model_dump() for i in pkg.adjacent_interfaces]}\n\n"
                f"{hard_constraints_section}{code_convention_section}{naming_contract_section}\n\n"
                f"{audio_contract_section}{replay_section}{upstream_section}{rework_section}"
            )
            patch_path = self._canonical_task_path(spec)
            if (
                frozen_task_contract is not None and is_rework and patch_path
                and patch_path in prior_contents
                and is_path_allowed(patch_path, list(spec.write_scopes or []))
            ):
                target = sandbox_dir / patch_path
                original = target.read_text(encoding="utf-8")
                data, model_id, family = await self._call_llm_structured(
                    project_id=project_id, slot="system_code", schema=GeneratedCodePatch,
                    system_prompt=sys_prompt + "返工使用 edits，每项提供唯一匹配的 before 原文和 after 替换内容。",
                    user_prompt=user_prompt + "\n只提交对应失败项的局部替换，保持其余代码不变。",
                    preferred_model_id=str(getattr(spec, "routed_model_id", "") or ""),
                )
                try:
                    updated = GeneratedCodePatch.model_validate(data).apply(original)
                except ValueError as exc:
                    rec._patch_error = f"候选上的局部修改无法应用：{exc}"
                    return family
                atomic_write_text(target, updated)
                rec.model_used = model_id
                self._record_producer_model_id(model_ids, model_id)
                rec.files_written = [patch_path]
                return family
            data, model_id, family = await self._call_llm_structured(
                project_id=project_id,
                slot="system_code",
                schema=GeneratedCodeOutput,
                system_prompt=sys_prompt,
                user_prompt=user_prompt,
                preferred_model_id=str(getattr(spec, "routed_model_id", "") or ""),
            )
            payload = GeneratedCodeOutput.model_validate(data)
            payload_rel = _normalize_rel_posix(payload.file_path)
            canonical_path = self._canonical_task_path(spec)
            rel_path = (
                canonical_path
                if canonical_path and is_path_allowed(payload_rel, list(spec.write_scopes or []))
                else payload_rel
            )
            atomic_write_text(sandbox_dir / rel_path, payload.code)
            rec.model_used = model_id
            self._record_producer_model_id(model_ids, model_id)
            rec.files_written = [rel_path]
            return family

        if spec.discipline == "art":
            sys_prompt = "你是游策工作台 L3 SVG 矢量美术师。输出合法 XML SVG（含 viewBox 与有效矢量图元，严禁 <script>）。"
            planned_art = self._planned_art_paths(spec)
            target_art_ids = list(spec.asset_ids or [])
            # 契约驱动扇出：一次结构化调用只能产出一个宿主文件，因此按规范文件分组，
            # 每组一次调用；生成后按 manifest+实物做覆盖对账，未覆盖组交由返工反馈显式处理。
            # 不做这一步时，其余资产的规范文件永远没有生成与登记，命名契约门会重复失败直到熔断。
            units = [
                ArtifactUnit(unit_id=aid, target_path=planned_art.get(aid, ""), label=f"矢量资产 {aid}")
                for aid in target_art_ids
                if planned_art.get(aid, "")
            ]
            groups = plan_artifact_groups(units)
            if groups:
                def _art_registered_paths() -> dict[str, str]:
                    manifest_snapshot = read_json_safe(sandbox_dir / "asset_manifest.json") or {}
                    assets_snapshot = (
                        manifest_snapshot.get("assets") if isinstance(manifest_snapshot, dict) else {}
                    )
                    if not isinstance(assets_snapshot, dict):
                        assets_snapshot = {}
                    return {
                        str(entry_id): _normalize_rel_posix(str(entry.get("path")))
                        for entry_id, entry in assets_snapshot.items()
                        if isinstance(entry, dict) and entry.get("path")
                    }

                def _art_group_covered(group: ArtifactGroup) -> bool:
                    return artifact_group_satisfied(
                        group,
                        registered_paths=_art_registered_paths(),
                        file_exists=lambda rel: (sandbox_dir / rel).is_file(),
                    )

                written_files: list[str] = []
                last_model_id = rec.model_used or ""
                last_family = ""
                multi_group = len(groups) > 1
                manifest_lock = asyncio.Lock()

                async def _generate_art_group(group: ArtifactGroup) -> None:
                    nonlocal last_model_id, last_family
                    group_ids = [unit.unit_id for unit in group.units]
                    if multi_group:
                        user_prompt = (
                            f"项目：{project_name}\n项目构想：{idea_text}\n画风约束：{pkg.hard_constraints_summary}\n"
                            f"任务：{spec.title}\n需求：{spec.requirement_summary}\n"
                            f"目标 asset_ids：{group_ids}\n允许写域：{spec.write_scopes}\n"
                            f"本次规范文件路径：{group.target_path}\n"
                            f"验收条款：{spec.acceptance_clauses}\n"
                            "按验收条款将要求同屏出现的视觉主体组织到同一 SVG 的独立层级中。"
                            "本次只产出一份 SVG，必须写入上述规范文件路径，asset_id 必须是目标 asset_ids 之一。"
                            f"\n\n{naming_contract_section}"
                            f"{rework_section}"
                        )
                    else:
                        user_prompt = (
                            f"项目：{project_name}\n项目构想：{idea_text}\n画风约束：{pkg.hard_constraints_summary}\n"
                            f"任务：{spec.title}\n需求：{spec.requirement_summary}\n"
                            f"目标 asset_ids：{spec.asset_ids}\n允许写域：{spec.write_scopes}\n"
                            f"验收条款：{spec.acceptance_clauses}\n"
                            "按验收条款将要求同屏出现的视觉主体组织到同一 SVG 的独立层级中。"
                            "输出一份限定写域内可直接预览的 SVG，asset_id 从目标列表选取。"
                            f"\n\n{naming_contract_section}"
                            f"{rework_section}"
                        )
                    data, model_id, family = await self._call_llm_structured(
                        project_id=project_id,
                        slot="content_design",
                        schema=GeneratedSvgOutput,
                        system_prompt=sys_prompt,
                        user_prompt=user_prompt,
                        preferred_model_id=str(getattr(spec, "routed_model_id", "") or ""),
                    )
                    payload = GeneratedSvgOutput.model_validate(data)
                    self._record_producer_model_id(model_ids, model_id)
                    payload_rel = _normalize_rel_posix(payload.file_path)
                    if not is_path_allowed(payload_rel, list(spec.write_scopes or [])):
                        # Out-of-scope output is preserved on disk so the mechanical
                        # write_scope_guard rejects it (never silently redirected).
                        rel_path = payload_rel
                    elif multi_group:
                        rel_path = group.target_path
                    else:
                        rel_path = planned_art.get(payload.asset_id, "") or group.target_path
                    atomic_write_text(sandbox_dir / rel_path, payload.svg_markup)
                    async with manifest_lock:
                        for unit in group.units:
                            update_manifest_entry(
                                sandbox_dir / "asset_manifest.json", unit.unit_id, rel_path, "svg",
                                payload.label if unit.unit_id == payload.asset_id else unit.label,
                            )
                        written_files.append(rel_path)
                        last_model_id, last_family = model_id, family

                malformed_paths: set[str] = set()
                if is_rework:
                    for group in groups:
                        path = sandbox_dir / group.target_path
                        if path.is_file() and not _check_svg_file(path)[0]:
                            malformed_paths.add(group.target_path)
                # Structural repair is scoped to the actual XML failures and
                # missing assets. Other art feedback retains its usual scope.
                regenerate_all = bool(is_rework and attempt_feedback.strip() and not malformed_paths)
                pending_groups = [
                    group for group in groups if regenerate_all or group.target_path in malformed_paths
                    or not _art_group_covered(group)
                ]
                if pending_groups:
                    await asyncio.gather(*[_generate_art_group(group) for group in pending_groups])
                remaining = [group for group in groups if not _art_group_covered(group)]
                rec.model_used = last_model_id
                rec.files_written = list(dict.fromkeys(written_files)) + ["asset_manifest.json"]
                if not remaining:
                    return last_family or rec.model_used
                # 缺口未闭合：交给机械命名契约门与返工反馈显式失败，绝不静默成功。
                return last_family
            user_prompt = (
                f"项目：{project_name}\n项目构想：{idea_text}\n画风约束：{pkg.hard_constraints_summary}\n"
                f"任务：{spec.title}\n需求：{spec.requirement_summary}\n"
                f"目标 asset_ids：{spec.asset_ids}\n允许写域：{spec.write_scopes}\n"
                f"验收条款：{spec.acceptance_clauses}\n"
                "按验收条款将要求同屏出现的视觉主体组织到同一 SVG 的独立层级中。"
                "输出一份限定写域内可直接预览的 SVG，asset_id 从目标列表选取。"
                f"\n\n{naming_contract_section}"
                f"{rework_section}"
            )
            data, model_id, family = await self._call_llm_structured(
                project_id=project_id,
                slot="content_design",
                schema=GeneratedSvgOutput,
                system_prompt=sys_prompt,
                user_prompt=user_prompt,
                preferred_model_id=str(getattr(spec, "routed_model_id", "") or ""),
            )
            payload = GeneratedSvgOutput.model_validate(data)
            self._record_producer_model_id(model_ids, model_id)
            payload_rel = _normalize_rel_posix(payload.file_path)
            if not is_path_allowed(payload_rel, list(spec.write_scopes or [])):
                # Out-of-scope output is preserved on disk so the mechanical
                # write_scope_guard rejects it (never silently redirected).
                rel_path = payload_rel
            else:
                rel_path = planned_art.get(payload.asset_id, "") or payload_rel
            atomic_write_text(sandbox_dir / rel_path, payload.svg_markup)
            target_art_ids = target_art_ids or [payload.asset_id]
            manifest_now = read_json_safe(sandbox_dir / "asset_manifest.json") or {}
            assets_now = (
                manifest_now.get("assets") if isinstance(manifest_now, dict) else {}
            )
            if not isinstance(assets_now, dict):
                assets_now = {}
            for aid in target_art_ids:
                aid_planned = planned_art.get(aid, "")
                if aid_planned and aid_planned != rel_path:
                    continue
                existing_entry = assets_now.get(aid)
                if isinstance(existing_entry, dict) and existing_entry.get("path"):
                    # Already registered: the existing canonical path wins.
                    continue
                update_manifest_entry(
                    sandbox_dir / "asset_manifest.json", aid, rel_path, "svg",
                    payload.label if aid == payload.asset_id else f"矢量资产 {aid}",
                )
            rec.model_used = model_id
            rec.files_written = [rel_path, "asset_manifest.json"]
            return family
        # Narrative
        sys_prompt = (
            "你是游策工作台 L3 叙事文案策划。输出结构化中文角色名册、简报与界面提示 JSON。"
            "叙事 JSON 中所有音频字段（如失败音、胜利音、低语）必须逐字使用权威音频资产契约中的已登记 ID，"
            "不得引用或编造契约之外的音频别名。"
        )
        manifest = read_json_safe(sandbox_dir / "asset_manifest.json")
        available_assets = (manifest.get("assets") or {}) if isinstance(manifest, dict) else {}
        copy_contract = self._resolve_slice_contract(pkg)
        copy_instruction = (
            "interaction_copy 由切片冻结契约写入，无需生成该字段。"
            if copy_contract is not None
            else "为本切片实际需要的交互提示提供 interaction_copy。"
        )
        user_prompt = (
            f"项目：{project_name}\n想法：{idea_text}\n任务：{spec.title}\n"
            f"需求：{spec.requirement_summary}\n允许写域：{spec.write_scopes}\n"
            f"本工种验收条款：{spec.acceptance_clauses}\n"
            f"可引用的登记资产 ID：{list(available_assets)}\n"
            f"{audio_contract_section}\n"
            f"{copy_instruction}\n"
            "角色头像等可选资源仅可引用已登记的逻辑资产 ID，缺失时采用纯文本条目。"
            f"\n\n{naming_contract_section}"
            f"{rework_section}"
        )
        data, model_id, family = await self._call_llm_structured(
            project_id=project_id,
            slot="content_design",
            schema=GeneratedNarrativeContent if copy_contract is not None else GeneratedNarrativeOutput,
            system_prompt=sys_prompt,
            user_prompt=user_prompt,
            preferred_model_id=str(getattr(spec, "routed_model_id", "") or ""),
        )
        if copy_contract is None:
            payload = GeneratedNarrativeOutput.model_validate(data)
        else:
            content = GeneratedNarrativeContent.model_validate(data)
            payload = GeneratedNarrativeOutput(
                **content.model_dump(exclude={"interaction_copy"}),
                interaction_copy=self._narrative_copy_projection(pkg, spec, copy_contract),
            )
        payload_rel = _normalize_rel_posix(payload.file_path)
        canonical_path = self._canonical_task_path(spec)
        rel_path = (
            canonical_path
            if canonical_path and is_path_allowed(payload_rel, list(spec.write_scopes or []))
            else payload_rel
        )
        atomic_write_text(
            sandbox_dir / rel_path,
            json.dumps(payload.model_dump(mode="json", exclude={"file_path"}), ensure_ascii=False, indent=2) + "\n",
        )
        update_manifest_entry(
            sandbox_dir / "asset_manifest.json",
            self._narrative_asset_id(spec),
            rel_path,
            "narrative",
            f"文案 {spec.title}",
        )
        rec.model_used = model_id
        self._record_producer_model_id(model_ids, model_id)
        rec.files_written = [rel_path, "asset_manifest.json"]
        return family

    def _produce_task_mock(
        self,
        *,
        engine_id: str,
        sandbox_dir: Path,
        pkg: WaveTaskPackage,
        spec: Any,
        rec: TaskExecutionRecord,
        project_name: str,
        idea_text: str,
        attempt_feedback: str,
        is_rework: bool,
    ) -> None:
        manifest_path = sandbox_dir / "asset_manifest.json"
        if spec.discipline == "foundation":
            # Rework path for foundation NEVER calls static engine.scaffold_project!
            rel_path = self._pick_scoped_path(spec.write_scopes, "styles.css", ".css")
            target = sandbox_dir / rel_path
            existing = target.read_text(encoding="utf-8", errors="replace") if target.exists() else _mock_default_css()
            note = re.sub(r"[*/]", "", (attempt_feedback or "rework")[:80])
            patched = existing.rstrip() + f"\n/* rework-repair v{rec.rework_count}: {note} */\n"
            atomic_write_text(target, patched)
            written = [rel_path]
            # HUM-04: a foundation rework sandbox may be copied from the workspace
            # before the first merge (so index.html/runtime baseline do not exist
            # yet). Restore the deterministic baseline files so the candidate stays
            # truly previewable and never becomes a broken half-rework.
            if engine_id == "godot4":
                if not (sandbox_dir / "project.godot").is_file():
                    atomic_write_text(
                        sandbox_dir / "project.godot",
                        f'; Engine configuration file.\nconfig_version=5\n\n[application]\nconfig/name="{project_name}"\nrun/main_scene="res://scenes/main.tscn"\n',
                    )
                    written.append("project.godot")
            else:
                if not (sandbox_dir / "index.html").is_file():
                    atomic_write_text(sandbox_dir / "index.html", _mock_default_html(project_name))
                    written.append("index.html")
                if not (sandbox_dir / "runtime" / "asset_loader.js").is_file():
                    atomic_write_text(sandbox_dir / "runtime" / "asset_loader.js", _mock_asset_loader_js())
                    written.append("runtime/asset_loader.js")
                if not (sandbox_dir / "runtime" / "engine_loop.js").is_file():
                    atomic_write_text(sandbox_dir / "runtime" / "engine_loop.js", _mock_engine_loop_js())
                    written.append("runtime/engine_loop.js")
            if not (sandbox_dir / "asset_manifest.json").is_file():
                atomic_write_text(
                    sandbox_dir / "asset_manifest.json",
                    json.dumps({"version": "1.0", "assets": {}}, indent=2) + "\n",
                )
                written.append("asset_manifest.json")
            rec.files_written = written
            return

        if spec.discipline == "system":
            if engine_id == "godot4":
                mod_name = re.sub(r"[^a-zA-Z0-9_]", "_", pkg.group_id.lower())
                rel_path = self._pick_scoped_path(spec.write_scopes, f"scripts/{mod_name}.gd", ".gd")
                code = _mock_gdscript_module(mod_name, project_name)
                if is_rework and attempt_feedback:
                    code += f"\n# rework v{rec.rework_count}: {attempt_feedback[:120]}\n"
                atomic_write_text(sandbox_dir / rel_path, code)
                rec.files_written = [rel_path]
                return

            if pkg.is_pilot_slice:
                rel_path = self._pick_scoped_path(spec.write_scopes, "src/modules/core_game.js", ".js")
                image_ids = [asset_id for task in pkg.tasks if task.discipline == "art" for asset_id in task.asset_ids]
                audio_ids: list[str] = []
                frozen_contract = self._resolve_slice_contract(pkg)
                if frozen_contract is not None:
                    # 冻结契约优先：只引用契约登记并已由确定性流水线产出的音频 ID，
                    # 不回落到任务旧 asset_ids 推导出的别名（sfx_* 等）。
                    audio_ids.extend(
                        str(item["asset_id"])
                        for item in (frozen_contract.get("audio_assets") or [])
                        if isinstance(item, dict) and item.get("asset_id")
                    )
                else:
                    for task in pkg.tasks:
                        if task.discipline == "audio":
                            audio_ids.extend(self._planned_audio_paths(pkg, task).keys())
                    audio_ids.extend(
                        item.asset_id for item in effective_audio_contract(pkg)
                    )
                code = _mock_core_game_js(project_name, idea_text, image_ids, audio_ids)
            else:
                mod_name = re.sub(r"[^a-zA-Z0-9_]", "_", pkg.group_id.lower())
                rel_path = self._pick_scoped_path(spec.write_scopes, f"src/modules/{mod_name}.js", ".js")
                code = _mock_feature_module_js(mod_name, pkg.title)
            if is_rework and attempt_feedback:
                note = re.sub(r"[*/]", "", attempt_feedback[:120])
                code = f"/* rework-repair v{rec.rework_count}: {note} */\n" + code
            atomic_write_text(sandbox_dir / rel_path, code)
            rec.files_written = [rel_path]
            return

        if spec.discipline == "art":
            target_ids = list(spec.asset_ids or [])
            if not target_ids:
                target_ids = (
                    ["hero_sprite", "target_orb", "hazard_spike"]
                    if pkg.is_pilot_slice
                    else ["boss_emblem", "stage_backdrop"]
                )
            art_dir = "assets/svg"
            for scope in spec.write_scopes:
                norm = _normalize_rel_posix(scope)
                if norm.startswith("assets/"):
                    parts = norm.split("/")
                    if len(parts) >= 2:
                        art_dir = "/".join(parts[:-1])
                        break
            written: list[str] = []
            planned_art = self._planned_art_paths(spec)
            use_planned = bool(target_ids) and all(planned_art.get(aid) for aid in target_ids)
            if use_planned and len({planned_art[aid] for aid in target_ids}) == 1:
                # Naming contract: one SVG carries all target visual assets of
                # the task; every asset_id is registered to the same path.
                rel_path = planned_art[target_ids[0]]
                markup = _mock_svg_markup(target_ids[0], project_name)
                if is_rework and attempt_feedback:
                    note = re.sub(r"[<>]", "", attempt_feedback[:80])
                    markup = markup.replace("</svg>", f"  <!-- rework v{rec.rework_count}: {note} -->\n</svg>")
                atomic_write_text(sandbox_dir / rel_path, markup)
                for aid in target_ids:
                    update_manifest_entry(manifest_path, aid, rel_path, "svg", f"矢量资产 {aid}")
                written.append(rel_path)
            else:
                for aid in target_ids:
                    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "_", aid)
                    rel_path = planned_art.get(aid) or self._pick_scoped_path(spec.write_scopes, f"{art_dir}/{safe_id}.svg", ".svg")
                    markup = _mock_svg_markup(aid, project_name)
                    if is_rework and attempt_feedback:
                        note = re.sub(r"[<>]", "", attempt_feedback[:80])
                        markup = markup.replace("</svg>", f"  <!-- rework v{rec.rework_count}: {note} -->\n</svg>")
                    atomic_write_text(sandbox_dir / rel_path, markup)
                    update_manifest_entry(manifest_path, aid, rel_path, "svg", f"矢量资产 {aid}")
                    written.append(rel_path)
            rec.files_written = written
            return

        # Narrative
        default_name = "data/narrative/pilot_copy.json" if pkg.is_pilot_slice else f"data/narrative/{re.sub(r'[^a-zA-Z0-9_]', '_', pkg.group_id.lower())}.json"
        rel_path = self._canonical_task_path(spec) or self._pick_scoped_path(spec.write_scopes, default_name, ".json")
        payload = _mock_narrative_json(project_name, idea_text, pkg.is_pilot_slice)
        if (copy_contract := self._resolve_slice_contract(pkg)) is not None:
            payload["interaction_copy"] = self._narrative_copy_projection(pkg, spec, copy_contract)
        if is_rework and attempt_feedback:
            payload["rework_note"] = f"v{rec.rework_count}: {attempt_feedback[:120]}"
        atomic_write_text(sandbox_dir / rel_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        update_manifest_entry(
            manifest_path, self._narrative_asset_id(spec), rel_path, "narrative", f"文案 {spec.title}"
        )
        rec.files_written = [rel_path]

    # ---- Frozen slice contract + structured deterministic defects ---------
    _NAMING_MECH_CHECK_NAMES = frozenset({
        "asset_naming_contract",
        "slice_contract_copy_keys",
        "slice_contract_audio_registry",
        "slice_contract_svg_registry",
        "audio_asset_contract",
    })

    @staticmethod
    def _is_naming_defect(defect: dict[str, Any]) -> bool:
        return bool(defect.get("naming_repairable"))

    @staticmethod
    def _contract_clause_discipline(contract: dict[str, Any] | None, requirement_id: str) -> str:
        """Map a structured requirement_id to the responsible discipline."""
        rid = str(requirement_id or "").strip()
        if not rid:
            return ""
        candidates = [rid]
        stripped = re.sub(r"^(contract|clause|req|defect)[:_]", "", rid, flags=re.IGNORECASE)
        if stripped != rid:
            candidates.append(stripped)
        if isinstance(contract, dict):
            clauses = [c for c in (contract.get("acceptance_clauses") or []) if isinstance(c, dict)]
            for clause in clauses:
                cid = str(clause.get("id") or "").strip()
                if not cid:
                    continue
                if cid in candidates or any(cid == c.split(":", 1)[-1] for c in candidates):
                    discipline = str(clause.get("discipline") or "").strip().lower()
                    if discipline:
                        return discipline
        prefix = rid.split(":", 1)[0].strip().lower()
        if prefix in ("system", "foundation", "art", "audio", "narrative"):
            return prefix
        return ""

    def _attribute_structured_defects(
        self,
        *,
        defects: list[dict[str, Any]],
        active_tasks: list[tuple[Any, TaskExecutionRecord, bool]],
        contract: dict[str, Any] | None,
        changed_files: list[str],
    ) -> tuple[list[dict[str, Any]], set[str]]:
        """Attribute each defect row to the responsible targeted task(s).

        Priority: explicit deterministic owner_task_id -> file/write-scope ->
        requirement_id clause discipline -> changed-file path in evidence.
        Only targeted tasks can be owners (TWK-04): non-targeted disciplines
        are never called or modified by rework retries.
        """
        target_ids = {rec.task_id for _, rec, is_targeted in active_tasks if is_targeted}
        rows: list[dict[str, Any]] = []
        addressed: set[str] = set()
        changed_norm = [_normalize_rel_posix(str(rel)) for rel in changed_files]
        for raw in defects:
            row = dict(raw)
            owner_ids: set[str] = set()
            raw_owner = str(row.get("owner_task_id") or "")
            if raw_owner in target_ids:
                owner_ids.add(raw_owner)
            if row.get("kind") == "svg_structure":
                row["owner_task_ids"] = sorted(owner_ids)
                rows.append(row)
                addressed.update(owner_ids)
                continue
            file_rel = (
                _normalize_rel_posix(str(row.get("file"))) if row.get("file") else ""
            )
            if not owner_ids and file_rel:
                for spec, rec, is_targeted in active_tasks:
                    if rec.task_id in target_ids and self._file_belongs_to_task(file_rel, spec):
                        owner_ids.add(rec.task_id)
            if not owner_ids:
                discipline = self._contract_clause_discipline(
                    contract, str(row.get("requirement_id") or "")
                )
                if discipline:
                    for spec, rec, is_targeted in active_tasks:
                        if rec.task_id not in target_ids:
                            continue
                        if spec.discipline == discipline or (
                            discipline in ("system", "foundation")
                            and spec.discipline in ("system", "foundation")
                        ):
                            owner_ids.add(rec.task_id)
            if not owner_ids:
                haystack = " ".join(
                    str(row.get(key) or "")
                    for key in ("file", "requirement_id", "evidence", "text")
                )
                for spec, rec, is_targeted in active_tasks:
                    if rec.task_id not in target_ids:
                        continue
                    for rel in changed_norm:
                        if rel and rel in haystack and self._file_belongs_to_task(rel, spec):
                            owner_ids.add(rec.task_id)
                            break
            row["owner_task_ids"] = sorted(owner_ids)
            rows.append(row)
            addressed.update(owner_ids)
        return rows, addressed

    def _build_naming_repair_list(self, rows: list[dict[str, Any]]) -> list[str]:
        lines: list[str] = []
        for row in rows:
            kind = str(row.get("kind") or "naming")
            target = str(row.get("file") or "-")
            requirement = str(row.get("requirement_id") or "naming")
            evidence = str(row.get("evidence") or row.get("text") or "")
            hint = ""
            if kind == "missing_copy_key":
                hint = "；由叙事任务补齐旧切片所需的对应文案"
            elif kind == "copy_projection":
                hint = "；文案表由工作台依据冻结契约重新写入"
            elif kind == "unregistered_copy_key":
                hint = "；在调用链所示的值来源修复，公共读取封装继续接收参数"
            elif kind == "unresolved_copy_key":
                hint = "；补齐断点处的键值来源。需要动态条件时，在调用侧用明确的冻结键描述各分支"
            elif kind == "frozen_copy_text_missing":
                hint = "；请通过上游修订补齐原文并重新冻结"
            elif kind == "unregistered_audio_id":
                hint = "；定向修复：把程序中未登记的音频ID替换为冻结契约/清单已登记的ID，不要新增别名"
            elif kind == "unregistered_asset_reference":
                hint = "；沿调用链换成实际用途对应的已登记资产 ID，保留加载封装。"
            elif kind == "unregistered_wav":
                hint = "；定向修复：删除未登记 WAV，或由确定性音频流水线按契约路径生成并登记"
            elif kind == "unregistered_svg":
                hint = "；定向修复：按命名契约规范路径登记/改写 SVG，禁止另起别名"
            elif kind == "invalid_copy_key_name":
                hint = "；定向修复：文案键改为小写 snake_case"
            elif kind in ("audio_registration", "svg_registration", "narrative_registration"):
                hint = "；定向修复：按命名契约规范路径更新 asset_manifest.json 登记与写入路径（只动命名，不改业务内容）"
            owner = ",".join(row.get("owner_task_ids") or []) or str(row.get("owner_task_id") or "-")
            lines.append(
                f"[{kind}] 责任任务={owner} 对象={target} 规则={requirement} 说明={evidence}{hint}"
            )
        return lines

    def _apply_naming_autorepairs(
        self,
        *,
        sandbox_dir: Path,
        pkg: WaveTaskPackage,
        rows: list[dict[str, Any]],
    ) -> tuple[list[str], list[dict[str, Any]]]:
        """Restore frozen copy in the responsible task's narrative JSON."""
        contract = self._resolve_slice_contract(pkg)
        if contract is None:
            return [], []
        messages: list[str] = []
        repaired: list[dict[str, Any]] = []
        for spec in pkg.tasks:
            if spec.discipline != "narrative":
                continue
            rel = self._canonical_task_path(spec)
            matching = [
                row for row in rows
                if row.get("kind") == "copy_projection" and row.get("file") == rel
                and spec.task_id in (row.get("owner_task_ids") or [])
            ]
            if not rel or not matching:
                continue
            path = sandbox_dir / rel
            data = read_json_safe(path)
            if not isinstance(data, dict) or not path.is_file():
                continue
            data["interaction_copy"] = self._narrative_copy_projection(pkg, spec, contract)
            atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
            messages.append(f"已按冻结契约恢复 {rel} 的 interaction_copy")
            repaired.extend(matching)
        return messages, repaired

    def _defect_owner(
        self,
        pkg: WaveTaskPackage,
        *,
        file: str = "",
        discipline: str = "",
        asset_id: str = "",
        source: str = "",
    ) -> Any:
        tasks = list(getattr(pkg, "tasks", None) or [])
        if file:
            for spec in tasks:
                if self._file_belongs_to_task(file, spec):
                    return spec
        if asset_id:
            for spec in tasks:
                if asset_id in (getattr(spec, "asset_ids", None) or []):
                    return spec
        if source:
            for spec in tasks:
                if source in (getattr(spec, "req_ids", None) or []):
                    return spec
        if discipline:
            # "system" covers foundation modules that own game logic.
            for spec in tasks:
                if getattr(spec, "discipline", "") == discipline:
                    return spec
            if discipline in ("system", "foundation"):
                for spec in tasks:
                    if getattr(spec, "discipline", "") in ("system", "foundation"):
                        return spec
        return None

    def _make_defect(
        self,
        pkg: WaveTaskPackage,
        *,
        requirement_id: str,
        evidence: str,
        file: str = "",
        discipline: str = "",
        asset_id: str = "",
        source: str = "",
        kind: str = "",
        naming_repairable: bool = False,
        owner_spec: Any = None,
    ) -> dict[str, Any]:
        owner = owner_spec or self._defect_owner(
            pkg,
            file=file,
            discipline=discipline,
            asset_id=asset_id,
            source=source,
        )
        # Fallback: the first system/foundation task owns general game logic.
        if owner is None:
            for spec in list(getattr(pkg, "tasks", None) or []):
                if getattr(spec, "discipline", "") in ("system", "foundation"):
                    owner = spec
                    break
        owner_id = str(getattr(owner, "task_id", "") or "")
        norm_file = _normalize_rel_posix(file) if file else ""
        if not norm_file and owner is not None and kind in (
            "numeric_constant",
            "copy_key_declaration",
        ):
            norm_file = self._canonical_task_path(owner)
        return {
            "file": norm_file,
            "requirement_id": requirement_id,
            "severity": "error",
            "evidence": evidence,
            "text": evidence,
            "owner_task_id": owner_id,
            "kind": kind,
            "naming_repairable": bool(naming_repairable),
            **({"asset_id": asset_id} if asset_id else {}),
        }

    def _collect_copy_defects(
        self, pkg: WaveTaskPackage, sandbox_dir: Path, frozen: dict[str, Any] | None,
        changed_files: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        defects: list[dict[str, Any]] = []
        narrative_specs = [task for task in pkg.tasks if task.discipline == "narrative"]

        def _report(kind: str, file: str, evidence: str, **kwargs: Any) -> None:
            defects.append(self._make_defect(
                pkg, requirement_id="contract:copy_keys", kind=kind, file=file,
                evidence=evidence, naming_repairable=True, **kwargs,
            ))

        frozen_texts: dict[str, str | None] = {}
        if frozen is None:
            # Older packages without a frozen contract keep their existing authoring flow.
            narrative = self._narrative_interaction_copy_keys(pkg, sandbox_dir)
            allowed = set(narrative)
            owner = next(iter(narrative_specs), None)
            for key in sorted(allowed):
                if not COPY_KEY.fullmatch(key):
                    _report("invalid_copy_key_name", self._canonical_task_path(owner),
                            f"文案键 {key} 必须为小写 snake_case", owner_spec=owner, asset_id=key)
        else:
            frozen_texts = self._frozen_copy_texts(frozen)
            allowed = set(frozen_texts)
            for key, value in frozen_texts.items():
                if not isinstance(value, str) or not value.strip() or not COPY_KEY.fullmatch(key):
                    _report("frozen_copy_text_missing", "",
                            f"冻结文案键 {key} 缺少有效键名或原文，需要修订上游契约后重新冻结", asset_id=key)
            if allowed and not narrative_specs:
                _report("frozen_copy_text_missing", "", "冻结契约包含文案键，但未指定叙事产物")
            for spec in narrative_specs:
                rel = self._canonical_task_path(spec)
                if not rel:
                    continue  # The narrative file registration gate reports the missing path.
                data = read_json_safe(sandbox_dir / rel)
                actual = data.get("interaction_copy") if isinstance(data, dict) else None
                expected = self._narrative_copy_projection(pkg, spec, frozen)
                if actual == expected:
                    continue
                actual_map = actual if isinstance(actual, dict) else {}
                missing = sorted(expected.keys() - actual_map.keys())
                extra = sorted(actual_map.keys() - expected.keys())
                changed = sorted(key for key in expected.keys() & actual_map.keys() if actual_map[key] != expected[key])
                differences = [
                    f"{label} {', '.join(keys)}"
                    for label, keys in (("缺少", missing), ("表外", extra), ("原文不同", changed))
                    if keys
                ]
                _report("copy_projection", rel,
                        f"interaction_copy 与冻结契约不同（{'；'.join(differences) or '缺少文案对象'}）",
                        owner_spec=spec, discipline="narrative")

        module_sources = dict(self._system_module_sources(pkg, sandbox_dir))
        program_specs = [task for task in pkg.tasks if task.discipline in ("system", "foundation")]
        for rel in changed_files or []:
            if rel in module_sources or not _is_safe_rel_path(rel):
                continue
            path = sandbox_dir / rel
            if path.suffix.lower() not in (".js", ".mjs", ".cjs", ".ts", ".gd"):
                continue
            if not any(self._file_belongs_to_task(rel, spec) for spec in program_specs):
                continue
            if path.is_file():
                try:
                    module_sources[rel] = path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
        for rel, code in module_sources.items():
            if Path(rel).suffix.lower() not in (".js", ".mjs", ".cjs", ".ts", ".gd"):
                continue
            for read in find_copy_reads(code, gdscript=rel.lower().endswith(".gd")):
                key = read.key
                path = " → ".join(read.trace)
                trace = f"。追踪路径：{path}" if path else ""
                if key is None:
                    _report("unresolved_copy_key", rel,
                            f"第 {read.line} 行关联的文案键无法静态确定{trace}。断点：{read.reason}")
                elif frozen is not None and key not in allowed:
                    _report("unregistered_copy_key", rel,
                            f"第 {read.line} 行读取的文案键 {key!r} 不在冻结契约中{trace}。"
                            f"{frozen_replacement_hint(key, frozen_texts)}", asset_id=key)
                elif not COPY_KEY.fullmatch(key):
                    _report("invalid_copy_key_name", rel,
                            f"第 {read.line} 行读取的文案键 {key!r} 必须为小写 snake_case", asset_id=key)
                elif frozen is None and key not in allowed:
                    owner = next(iter(narrative_specs), None)
                    _report("missing_copy_key", self._canonical_task_path(owner) if owner else rel,
                            f"{rel} 第 {read.line} 行读取了未定义的文案键 {key!r}", owner_spec=owner, asset_id=key)
        return defects

    def _collect_deterministic_defects(
        self,
        *,
        sandbox_dir: Path,
        changed_files: list[str],
        pkg: WaveTaskPackage,
        execution_mode: str,
    ) -> list[dict[str, Any]]:
        """Deterministic structured defects for ownership attribution.

        These mirror the mechanical gates (contract audio ids / copy keys /
        numeric constraints / file assets / entry loadability / legacy naming)
        as structured rows so the rework loop can attribute each defect to the
        responsible discipline without relying on a model's self-report.
        """
        defects: list[dict[str, Any]] = []
        frozen = self._resolve_slice_contract(pkg)
        tasks = list(getattr(pkg, "tasks", None) or [])
        changed_norm = [_normalize_rel_posix(str(rel)) for rel in changed_files]
        manifest_path = sandbox_dir / "asset_manifest.json"
        manifest = read_json_safe(manifest_path) if manifest_path.exists() else {}
        assets = manifest.get("assets") if isinstance(manifest, dict) else {}
        if not isinstance(assets, dict):
            assets = {}
        defects.extend(self._collect_copy_defects(pkg, sandbox_dir, frozen, changed_norm))

        def _add(**kwargs: Any) -> None:
            defects.append(self._make_defect(pkg, **kwargs))

        art_tasks = [task for task in tasks if task.discipline == "art"]
        svg_owners = {
            path: task for task in art_tasks for path in self._planned_art_paths(task).values()
        }
        for rel in changed_norm:
            if not rel.lower().endswith(".svg") or not (sandbox_dir / rel).is_file():
                continue
            passed, evidence = _check_svg_file(sandbox_dir / rel)
            if passed:
                continue
            owner = svg_owners.get(rel) or next((task for task in art_tasks if self._file_belongs_to_task(rel, task)), None)
            row = self._make_defect(
                pkg, requirement_id="art:svg_structure", evidence=evidence,
                file=rel, kind="svg_structure", owner_spec=owner,
            )
            # An unexpected file can have no owning art scope; do not assign
            # it to an unrelated task based on discipline or name alone.
            row["owner_task_id"] = owner.task_id if owner else ""
            defects.append(row)

        # ---- audio registry: contract items, registered WAVs, referenced ids ----
        enforce_audio = bool(frozen is not None) or (
            execution_mode == "real" and bool(getattr(pkg, "audio_contract", None))
        )
        registered_wav_paths: set[str] = set()
        registered_ids: set[str] = set()
        for aid, entry in assets.items():
            if not isinstance(entry, dict) or not entry.get("path"):
                continue
            registered_ids.add(aid)
            rel_path = _normalize_rel_posix(str(entry["path"]))
            if rel_path.lower().endswith(".wav"):
                registered_wav_paths.add(rel_path)
        audio_task = next((s for s in tasks if getattr(s, "discipline", "") == "audio"), None)
        if frozen is not None:
            for item in frozen.get("audio_assets") or []:
                if not isinstance(item, dict) or not item.get("asset_id"):
                    continue
                aid = str(item["asset_id"])
                rel_path = _normalize_rel_posix(str(item.get("path") or ""))
                entry = assets.get(aid)
                if not isinstance(entry, dict) or not entry.get("path"):
                    _add(
                        requirement_id="contract:audio_assets",
                        evidence=f"音频契约资产未在 asset_manifest.json 登记: {aid}（规范路径 {rel_path}）",
                        file=rel_path,
                        kind="audio_registration",
                        naming_repairable=True,
                        asset_id=aid,
                        owner_spec=audio_task,
                        discipline="audio",
                    )
                    if rel_path and not (sandbox_dir / rel_path).is_file():
                        _add(
                            requirement_id="contract:audio_assets",
                            evidence=f"音频契约资产文件不存在: {aid} -> {rel_path}",
                            file=rel_path,
                            kind="missing_asset_file",
                            asset_id=aid,
                            owner_spec=audio_task,
                            discipline="audio",
                        )
                    continue
                registered_rel = _normalize_rel_posix(str(entry["path"]))
                if registered_rel != rel_path:
                    _add(
                        requirement_id="contract:audio_assets",
                        evidence=f"音频契约资产 {aid} 登记路径 {registered_rel} 与冻结契约路径 {rel_path} 不一致",
                        file=registered_rel,
                        kind="audio_registration",
                        naming_repairable=True,
                        asset_id=aid,
                        owner_spec=audio_task,
                        discipline="audio",
                    )
                if rel_path and not (sandbox_dir / rel_path).is_file():
                    _add(
                        requirement_id="contract:audio_assets",
                        evidence=f"音频契约资产文件不存在: {aid} -> {rel_path}",
                        file=rel_path,
                        kind="missing_asset_file",
                        asset_id=aid,
                        owner_spec=audio_task,
                        discipline="audio",
                    )
        elif enforce_audio:
            for item in effective_audio_contract(pkg):
                entry = assets.get(item.asset_id)
                if not isinstance(entry, dict) or not entry.get("path"):
                    _add(
                        requirement_id="contract:audio_assets",
                        evidence=f"音频契约资产未登记: {item.asset_id}（应由确定性音频流水线生成）",
                        kind="audio_registration",
                        naming_repairable=True,
                        asset_id=item.asset_id,
                        owner_spec=audio_task,
                        discipline="audio",
                    )
                    continue
                registered_rel = _normalize_rel_posix(str(entry["path"]))
                if not (sandbox_dir / registered_rel).is_file():
                    _add(
                        requirement_id="contract:audio_assets",
                        evidence=f"音频契约资产文件不存在: {item.asset_id} -> {registered_rel}",
                        file=registered_rel,
                        kind="missing_asset_file",
                        asset_id=item.asset_id,
                        owner_spec=audio_task,
                        discipline="audio",
                    )
        for rel in changed_norm:
            if rel.lower().endswith(".wav") and rel not in registered_wav_paths:
                _add(
                    requirement_id="contract:audio_assets",
                    evidence=f"{rel} 未在 asset_manifest.json 登记（未登记 WAV，禁止在新写域重复生成）",
                    file=rel,
                    kind="unregistered_wav",
                    naming_repairable=True,
                    discipline="audio",
                )
        if enforce_audio:
            for rel in changed_norm:
                if rel == "asset_manifest.json" or not rel.endswith((".js", ".gd", ".ts", ".json")):
                    continue
                fp = sandbox_dir / rel
                if not fp.is_file():
                    continue
                text = fp.read_text(encoding="utf-8", errors="replace")
                if rel.endswith(".json"):
                    try:
                        missing = _narrative_audio_ids(json.loads(text)) - registered_ids
                    except json.JSONDecodeError:
                        continue
                    for asset_id in sorted(missing):
                        _add(
                            requirement_id="contract:audio_assets",
                            evidence=f"{rel} 的音频字段引用了未登记的音频 ID {asset_id}（已登记: {', '.join(sorted(registered_ids))}）",
                            file=rel, kind="unregistered_audio_id", naming_repairable=True, asset_id=asset_id,
                        )
                    continue
                for read in find_asset_reads(text, gdscript=rel.endswith(".gd")):
                    if read.asset_id in registered_ids or not read.audio and frozen is None:
                        continue
                    reason = " → ".join(read.trace)
                    _add(
                        requirement_id="contract:audio_assets" if read.audio else "contract:file_assets",
                        evidence=f"{rel}:{read.line} 实际调用引用了未登记的资产 ID {read.asset_id}。"
                        f"调用链：{reason}（已登记: {', '.join(sorted(registered_ids))}）",
                        file=rel, kind="unregistered_audio_id" if read.audio else "unregistered_asset_reference",
                        naming_repairable=True, asset_id=read.asset_id,
                    )

        # ---- SVG / narrative / audio naming registration registration ----
        registered_paths = {
            _normalize_rel_posix(str(entry["path"]))
            for entry in assets.values()
            if isinstance(entry, dict) and entry.get("path")
        }
        for rel in changed_norm:
            if rel.endswith(".svg") and rel not in registered_paths:
                _add(
                    requirement_id="contract:file_assets",
                    evidence=f"{rel} 未在 asset_manifest.json 登记（SVG 未登记）",
                    file=rel,
                    kind="unregistered_svg",
                    naming_repairable=True,
                    discipline="art",
                )
        for spec in tasks:
            discipline = getattr(spec, "discipline", "")
            if discipline == "art":
                planned = self._planned_art_paths(spec)
                for aid in list(getattr(spec, "asset_ids", None) or []):
                    planned_path = planned.get(aid)
                    if not planned_path:
                        continue
                    entry = assets.get(aid)
                    if not isinstance(entry, dict) or not entry.get("path"):
                        _add(
                            requirement_id="contract:file_assets",
                            evidence=f"美术资产 {aid} 未在 asset_manifest.json 登记（应按命名契约登记为 {planned_path}）",
                            file=planned_path,
                            kind="svg_registration",
                            naming_repairable=True,
                            asset_id=aid,
                            owner_spec=spec,
                        )
                        continue
                    registered_rel = _normalize_rel_posix(str(entry["path"]))
                    if registered_rel != planned_path:
                        _add(
                            requirement_id="contract:file_assets",
                            evidence=f"美术资产 {aid} 登记路径 {registered_rel} 与规范路径 {planned_path} 不一致（禁止改名或另起别名）",
                            file=registered_rel,
                            kind="svg_registration",
                            naming_repairable=True,
                            asset_id=aid,
                            owner_spec=spec,
                        )
                    if not (sandbox_dir / registered_rel).is_file():
                        _add(
                            requirement_id="contract:file_assets",
                            evidence=f"美术资产 {aid} 的登记文件不存在: {registered_rel}",
                            file=registered_rel,
                            kind="missing_asset_file",
                            asset_id=aid,
                            owner_spec=spec,
                        )
            elif discipline == "narrative":
                canonical = self._canonical_task_path(spec)
                if not canonical:
                    continue
                aid = self._narrative_asset_id(spec)
                entry = assets.get(aid)
                if not isinstance(entry, dict) or not entry.get("path"):
                    _add(
                        requirement_id="contract:file_assets",
                        evidence=f"文案资产 {aid} 未在 asset_manifest.json 登记（文案必须写入规范路径 {canonical} 并登记）",
                        file=canonical,
                        kind="narrative_registration",
                        naming_repairable=True,
                        asset_id=aid,
                        owner_spec=spec,
                    )
                elif _normalize_rel_posix(str(entry["path"])) != canonical:
                    _add(
                        requirement_id="contract:file_assets",
                        evidence=f"文案资产 {aid} 登记路径 {_normalize_rel_posix(str(entry['path']))} 与规范路径 {canonical} 不一致",
                        file=canonical,
                        kind="narrative_registration",
                        naming_repairable=True,
                        asset_id=aid,
                        owner_spec=spec,
                    )
                if not (sandbox_dir / canonical).is_file():
                    _add(
                        requirement_id="contract:file_assets",
                        evidence=f"文案规范路径 {canonical} 未产出（任务 {spec.task_id}）",
                        file=canonical,
                        kind="missing_asset_file",
                        asset_id=aid,
                        owner_spec=spec,
                    )
            elif discipline == "audio":
                for aid, planned_path in self._planned_audio_paths(pkg, spec).items():
                    entry = assets.get(aid)
                    if not isinstance(entry, dict) or not entry.get("path"):
                        _add(
                            requirement_id="contract:audio_assets",
                            evidence=f"音频资产 {aid} 未在 asset_manifest.json 登记（应按命名契约登记为 {planned_path}）",
                            file=planned_path,
                            kind="audio_registration",
                            naming_repairable=True,
                            asset_id=aid,
                            owner_spec=spec,
                        )
                    elif not (sandbox_dir / _normalize_rel_posix(str(entry["path"]))).is_file():
                        _add(
                            requirement_id="contract:audio_assets",
                            evidence=f"音频资产 {aid} 的登记文件不存在: {_normalize_rel_posix(str(entry['path']))}",
                            file=_normalize_rel_posix(str(entry["path"])),
                            kind="missing_asset_file",
                            asset_id=aid,
                            owner_spec=spec,
                        )

        # ---- frozen file_assets existence ----
        if frozen is not None:
            for item in frozen.get("file_assets") or []:
                if not isinstance(item, dict):
                    continue
                aid = str(item.get("asset_id") or "")
                rel_path = _normalize_rel_posix(str(item.get("path") or ""))
                if not rel_path or rel_path.lower().endswith(".wav"):
                    continue
                if not (sandbox_dir / rel_path).is_file():
                    _add(
                        requirement_id="contract:file_assets",
                        evidence=f"冻结契约资产 {aid or rel_path} 的路径不存在: {rel_path}",
                        file=rel_path,
                        kind="missing_asset_file",
                        asset_id=aid,
                        discipline="art" if rel_path.endswith(".svg") else "",
                    )

        # ---- frozen numeric constraints: same constant, same value ----
        if frozen is not None:
            numeric_items = [
                item for item in (frozen.get("numeric_constants") or [])
                if isinstance(item, dict) and str(item.get("name") or "").strip()
            ]
            for item in numeric_items:
                name = str(item["name"]).strip()
                value_raw = str(item.get("value") if item.get("value") is not None else "").strip()
                if not re.fullmatch(r"-?\d+(?:\.\d+)?", value_raw):
                    continue
                expected_value = float(value_raw)
                comparison_re = re.compile(
                    rf"(?<![\w$]){re.escape(name)}\s*(>=|<=|===|==|!=|>|<)\s*(-?\d+(?:\.\d+)?)"
                )
                const_re = re.compile(
                    rf"(?<![\w$]){re.escape(name)}\s*=\s*(-?\d+(?:\.\d+)?)"
                ) if re.fullmatch(r"[A-Z][A-Z0-9_]+", name) else None
                for rel in changed_norm:
                    if rel == "asset_manifest.json" or not rel.endswith(
                        (".js", ".gd", ".ts", ".json", ".svg", ".md", ".txt", ".html")
                    ):
                        continue
                    fp = sandbox_dir / rel
                    if not fp.is_file():
                        continue
                    text = fp.read_text(encoding="utf-8", errors="replace")
                    for match in comparison_re.finditer(text):
                        found = float(match.group(2))
                        if found != expected_value:
                            _add(
                                requirement_id="contract:numeric_constants",
                                evidence=(
                                    f"{rel} 中的约束 “{name} {match.group(1)} {match.group(2)}” 与冻结契约 "
                                    f"{name} = {value_raw} 的数值不一致"
                                ),
                                file=rel,
                                kind="numeric_constant",
                                source=str(item.get("source") or ""),
                            )
                            break
                    else:
                        if const_re is not None:
                            for match in const_re.finditer(text):
                                try:
                                    found = float(match.group(1))
                                except ValueError:
                                    continue
                                if found != expected_value:
                                    _add(
                                        requirement_id="contract:numeric_constants",
                                        evidence=(
                                            f"{rel} 的常量 {name} = {match.group(1)} 与冻结契约 {name} = {value_raw} 不一致"
                                        ),
                                        file=rel,
                                        kind="numeric_constant",
                                        source=str(item.get("source") or ""),
                                    )
                                    break

        # ---- entry index loadability: local refs exist ----
        index_path = sandbox_dir / "index.html"
        engine_id = str(getattr(pkg, "engine_id", "") or "")
        expects_index = (
            index_path.is_file()
            or "index.html" in changed_norm
            or (
                engine_id in ("html5_canvas", "html5_web")
                and any(getattr(s, "discipline", "") == "foundation" for s in tasks)
            )
        )
        if expects_index:
            foundation_spec = next(
                (s for s in tasks if getattr(s, "discipline", "") == "foundation"), None
            )
            if not index_path.is_file():
                _add(
                    requirement_id="contract:entry_loadable",
                    evidence="缺少入口 index.html，浏览器无法加载游戏",
                    file="index.html",
                    kind="entry_loadable",
                    owner_spec=foundation_spec,
                    discipline="foundation",
                )
            else:
                html_text = index_path.read_text(encoding="utf-8", errors="replace")
                for ref in re.findall(r"""(?:src|href)\s*=\s*["']([^"']+)["']""", html_text):
                    if (
                        not ref
                        or ref.startswith(("#", "data:", "http://", "https://", "//", "mailto:", "javascript:"))
                        or "${" in ref
                        or "{{" in ref
                    ):
                        continue
                    clean = ref.split("?", 1)[0].split("#", 1)[0]
                    if not _is_safe_rel_path(clean):
                        continue
                    if not (sandbox_dir / clean).exists():
                        _add(
                            requirement_id="contract:entry_loadable",
                            evidence=f"index.html 引用的本地资源不存在: {clean}",
                            file="index.html",
                            kind="entry_loadable",
                            owner_spec=foundation_spec,
                            discipline="foundation",
                        )

        return defects

    def _run_slice_contract_checks(
        self,
        *,
        sandbox_dir: Path,
        changed_files: list[str],
        pkg: WaveTaskPackage,
        execution_mode: str,
    ) -> list[MechanicalCheckItem]:
        """Mechanical gates derived from the frozen contract + deterministic
        defect categories. Each category reports only its own defects."""
        defects = self._collect_deterministic_defects(
            sandbox_dir=sandbox_dir,
            changed_files=changed_files,
            pkg=pkg,
            execution_mode=execution_mode,
        )
        checks: list[MechanicalCheckItem] = []

        def _by_requirement(name: str, requirement_id: str, ok_detail: str) -> None:
            group = [d for d in defects if d.get("requirement_id") == requirement_id]
            msgs = [f"{d.get('file', '')}: {d.get('evidence', '')}" for d in group]
            checks.append(
                MechanicalCheckItem(
                    name=name,
                    passed=len(group) == 0,
                    detail="；".join(msgs) if msgs else ok_detail,
                )
            )

        _by_requirement(
            "svg_structure_check",
            "art:svg_structure",
            f"已检查 {sum(rel.lower().endswith('.svg') for rel in changed_files)} 个 SVG 文件结构完整。",
        )
        _by_requirement(
            "slice_contract_copy_keys",
            "contract:copy_keys",
            "交互文案校验通过。程序实际读取的键已登记，冻结切片的文案与契约原文一致。",
        )
        _by_requirement(
            "slice_contract_audio_registry",
            "contract:audio_assets",
            "已追踪的加载/播放调用及叙事音频字段使用已登记 ID，所有 WAV 均已登记。",
        )
        svg_group = [
            d for d in defects
            if d.get("kind") in ("svg_registration", "narrative_registration")
        ]
        checks.append(
            MechanicalCheckItem(
                name="slice_contract_svg_registry",
                passed=len(svg_group) == 0,
                detail=(
                    "；".join(f"{d.get('file', '')}: {d.get('evidence', '')}" for d in svg_group)
                    if svg_group
                    else "美术/文案资产登记闭合：SVG 与 narrative JSON 均按规范路径登记。"
                ),
            )
        )
        frozen = self._resolve_slice_contract(pkg)
        file_msgs: list[str] = []
        missing_rows = [
            d for d in defects
            if d.get("kind") in {"missing_asset_file", "unregistered_asset_reference"}
            and d.get("requirement_id") == "contract:file_assets"
        ]
        if frozen is not None:
            for item in frozen.get("file_assets") or []:
                if not isinstance(item, dict):
                    continue
                rel_path = _normalize_rel_posix(str(item.get("path") or ""))
                if rel_path and not rel_path.lower().endswith(".wav") and not (sandbox_dir / rel_path).is_file():
                    file_msgs.append(f"冻结契约资产 {item.get('asset_id') or rel_path} 的路径不存在: {rel_path}")
        for d in missing_rows:
            if d.get("evidence") not in file_msgs:
                file_msgs.append(str(d.get("evidence", "")))
        checks.append(
            MechanicalCheckItem(
                name="slice_contract_file_assets",
                passed=len(file_msgs) == 0,
                detail=(
                    "；".join(file_msgs)
                    if file_msgs
                    else "冻结契约文件资产与产物文件存在性校验通过。"
                ),
            )
        )
        numeric_group = [d for d in defects if d.get("kind") == "numeric_constant"]
        checks.append(
            MechanicalCheckItem(
                name="slice_contract_numeric_consistency",
                passed=len(numeric_group) == 0,
                detail=(
                    "；".join(f"{d.get('file', '')}: {d.get('evidence', '')}" for d in numeric_group)
                    if numeric_group
                    else (
                        "冻结契约数值常量跨工种一致。"
                        if frozen is not None and (frozen.get("numeric_constants") or [])
                        else "无冻结数值常量契约，数值一致性机械门未启用。"
                    )
                ),
            )
        )
        entry_group = [d for d in defects if d.get("kind") == "entry_loadable"]
        index_path = sandbox_dir / "index.html"
        checks.append(
            MechanicalCheckItem(
                name="slice_contract_entry_loadable",
                passed=len(entry_group) == 0,
                detail=(
                    "；".join(f"{d.get('evidence', '')}" for d in entry_group)
                    if entry_group
                    else (
                        "入口 index.html 本地引用均存在，可加载。"
                        if index_path.is_file()
                        else "未发现入口 index.html，入口加载检查不适用。"
                    )
                ),
            )
        )
        return checks

    def _run_mechanical_checks(
        self,
        *,
        sandbox_dir: Path,
        changed_files: list[str],
        pkg: WaveTaskPackage,
        platform_paths: list[str],
        execution_mode: str = "real",
    ) -> list[MechanicalCheckItem]:
        checks: list[MechanicalCheckItem] = []

        # 1. Write-scope guard (task write_scopes + platform managed paths)
        allowed: list[str] = list(pkg.write_scopes or [])
        for spec in pkg.tasks:
            allowed.extend(spec.write_scopes or [])
        allowed.extend(platform_paths)

        violations = [f for f in changed_files if not is_path_allowed(f, allowed)]
        if violations:
            checks.append(
                MechanicalCheckItem(
                    name="write_scope_guard",
                    passed=False,
                    detail=f"越界文件写入被拦截: {', '.join(violations)}",
                )
            )
        else:
            checks.append(
                MechanicalCheckItem(
                    name="write_scope_guard",
                    passed=True,
                    detail=f"全部 {len(changed_files)} 个变更文件均在独占写域或平台托管白名单内。",
                )
            )

        # 2. Script syntax check (.js / .gd)
        script_files = [f for f in changed_files if f.endswith((".js", ".gd"))]
        script_errors: list[str] = []
        for rel in script_files:
            fp = sandbox_dir / rel
            if not fp.exists():
                continue
            ok, detail = _check_js_syntax(fp) if rel.endswith(".js") else _check_gd_syntax(fp)
            if not ok:
                script_errors.append(detail)
        checks.append(
            MechanicalCheckItem(
                name="js_or_script_syntax",
                passed=len(script_errors) == 0,
                detail="；".join(script_errors) if script_errors else f"已检查 {len(script_files)} 个脚本文件语法正常。",
            )
        )

        # 2b. Engine-plugin code convention (thin contract: module format/loading)
        module_format = str(getattr(pkg, "module_format", "") or "").strip()
        if module_format in ("classic_global", "esm"):
            convention_errors: list[str] = []
            if module_format == "classic_global":
                esm_re = re.compile(
                    r"(?m)^[ \t]*(?:"
                    r"export\s+(?:default|async\s+function|function|class|const|let|var)\b"
                    r"|import\s+(?:[^;\n]*\bfrom\s+)?['\"])"
                )
                for rel in changed_files:
                    if not rel.endswith(".js"):
                        continue
                    fp = sandbox_dir / rel
                    if not fp.exists():
                        continue
                    text = fp.read_text(encoding="utf-8", errors="replace")
                    m = esm_re.search(text)
                    if m:
                        line_no = text[: m.start()].count("\n") + 1
                        convention_errors.append(
                            f"{rel}:{line_no} 使用了 ES Module import/export 语法，"
                            "与引擎插件约定 classic_global 冲突（需经典 IIFE + window 全局注册）"
                        )
                    if (
                        rel.startswith("src/modules/")
                        and "GAMECRAFT_REGISTER_MODULE" not in text
                        and "GAMECRAFT_MODULES" not in text
                    ):
                        convention_errors.append(
                            f"{rel} 未按引擎契约调用 window.GAMECRAFT_REGISTER_MODULE "
                            "注册到动态运行时（模块不会进入 update/render 循环）"
                        )
                detail = (
                    "；".join(convention_errors[:6])
                    if convention_errors
                    else f"已按引擎插件 classic_global 规范检查 {len([f for f in changed_files if f.endswith('.js')])} 个脚本。"
                )
            else:
                index_file = sandbox_dir / "index.html"
                if index_file.exists():
                    html_text = index_file.read_text(encoding="utf-8", errors="replace")
                    for tag in re.findall(
                        r"<script\b[^>]*\bsrc=[\"'][^\"']*src/modules/[^\"']*[\"'][^>]*>",
                        html_text,
                        flags=re.IGNORECASE,
                    ):
                        if "type=\"module\"" not in tag and "type='module'" not in tag:
                            convention_errors.append(
                                "index.html 的模块脚本缺少 type=\"module\"，与引擎插件约定 esm 冲突"
                            )
                detail = (
                    "；".join(convention_errors[:6])
                    if convention_errors
                    else "已按引擎插件 esm 规范检查入口模块脚本标签。"
                )
            checks.append(
                MechanicalCheckItem(
                    name="plugin_code_convention",
                    passed=len(convention_errors) == 0,
                    detail=detail,
                )
            )

        # 4. WAV header & audio sanity check
        wav_files = [f for f in changed_files if f.endswith(".wav")]
        wav_errors: list[str] = []
        for rel in wav_files:
            fp = sandbox_dir / rel
            if not fp.exists():
                continue
            ok, detail = _check_wav_file(fp)
            if not ok:
                wav_errors.append(detail)
        checks.append(
            MechanicalCheckItem(
                name="wav_header_check",
                passed=len(wav_errors) == 0,
                detail="；".join(wav_errors) if wav_errors else f"已检查 {len(wav_files)} 个 WAV 文件合法可播。",
            )
        )

        # 5. Asset manifest closure & JSON validity
        closure_errors: list[str] = []
        for rel in changed_files:
            if rel.endswith(".json"):
                fp = sandbox_dir / rel
                if fp.exists():
                    try:
                        json.loads(fp.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError) as exc:
                        closure_errors.append(f"JSON 非法 ({rel}): {exc}")

        manifest_path = sandbox_dir / "asset_manifest.json"
        if manifest_path.exists():
            manifest = read_json_safe(manifest_path)
            if manifest is None:
                closure_errors.append("asset_manifest.json 解析失败")
            else:
                assets = manifest.get("assets")
                if isinstance(assets, dict):
                    for aid, entry in assets.items():
                        if not isinstance(entry, dict) or not entry.get("path"):
                            closure_errors.append(f"资产 {aid} 缺少 path 字段")
                            continue
                        asset_rel = _normalize_rel_posix(str(entry["path"]))
                        if not (sandbox_dir / asset_rel).exists():
                            closure_errors.append(f"资产 {aid} 指向的文件不存在: {asset_rel}")

        checks.append(
            MechanicalCheckItem(
                name="asset_manifest_closure",
                passed=len(closure_errors) == 0,
                detail="；".join(closure_errors) if closure_errors else "asset_manifest 与 JSON 索引闭合通过。",
            )
        )

        # 5.1 Gallery-to-canvas binding. Whenever a project has registered
        # image/SVG artwork, a newly generated/updated program module must
        # actually use the runtime AssetLoader and Canvas drawing API instead
        # of silently redrawing representational art with bare primitives.
        # The headless build gate additionally proves real load+draw calls.
        visual_manifest = read_json_safe(manifest_path) if manifest_path.exists() else {}
        visual_assets = visual_manifest.get("assets") if isinstance(visual_manifest, dict) else {}
        if not isinstance(visual_assets, dict):
            visual_assets = {}
        visual_suffixes = {".svg", ".png", ".jpg", ".jpeg", ".webp", ".gif"}
        registered_visual_ids: list[str] = []
        for aid, entry in visual_assets.items():
            rel_visual = entry if isinstance(entry, str) else (entry or {}).get("path") or (entry or {}).get("file")
            if isinstance(rel_visual, str) and Path(rel_visual).suffix.lower() in visual_suffixes:
                registered_visual_ids.append(str(aid))
        visual_js_files = [
            _normalize_rel_posix(rel)
            for rel in changed_files
            if _normalize_rel_posix(rel).startswith("src/modules/") and rel.endswith(".js")
            and (sandbox_dir / rel).exists()
        ]
        if module_format in ("classic_global", "esm") and registered_visual_ids and visual_js_files:
            visual_binding_errors: list[str] = []
            for rel in visual_js_files:
                text = (sandbox_dir / rel).read_text(encoding="utf-8", errors="replace")
                missing_apis = [api for api in ("getImage", "drawImage") if api not in text]
                if missing_apis:
                    registered_preview = "、".join(sorted(registered_visual_ids)[:8])
                    visual_binding_errors.append(
                        f"{rel} 未使用运行时 {'/'.join(missing_apis)} 接入已登记的画廊图像资产 "
                        f"（项目已登记 {len(registered_visual_ids)} 个图像/SVG 实物：{registered_preview}；"
                        "禁止只用几何图元重画替代）"
                    )
            checks.append(
                MechanicalCheckItem(
                    name="asset_visual_binding",
                    passed=len(visual_binding_errors) == 0,
                    detail=(
                        "；".join(visual_binding_errors[:6])
                        if visual_binding_errors
                        else (
                            f"程序模块已调用 AssetLoader.getImage 与 Canvas drawImage 接入 {len(registered_visual_ids)} 个登记图像/SVG 实物"
                            f"（{'、'.join(sorted(registered_visual_ids)[:8])}）。"
                        )
                    ),
                )
            )

        # 5.5 Cross-discipline asset naming contract: art (SVG), narrative
        # (copy JSON), audio (WAV) and module files all follow the same
        # asset_manifest.json registry. No renaming, no extra aliases.
        naming_errors: list[str] = []
        naming_manifest = read_json_safe(manifest_path) if manifest_path.exists() else {}
        naming_assets = (
            naming_manifest.get("assets") if isinstance(naming_manifest, dict) else {}
        )
        if not isinstance(naming_assets, dict):
            naming_assets = {}
        registered_paths: set[str] = {
            _normalize_rel_posix(str(entry["path"]))
            for entry in naming_assets.values()
            if isinstance(entry, dict) and entry.get("path")
        }
        for rel in changed_files:
            norm_rel = _normalize_rel_posix(rel)
            if norm_rel.endswith(".svg") and norm_rel not in registered_paths:
                naming_errors.append(
                    f"{norm_rel} 未在 asset_manifest.json 登记（SVG 必须按项目资产命名契约以登记路径落盘，"
                    "不得改名、换目录或另起别名）"
                )
        for spec in list(pkg.tasks or []):
            if spec.discipline == "art":
                planned = self._planned_art_paths(spec)
                for aid in list(spec.asset_ids or []):
                    planned_path = planned.get(aid)
                    if not planned_path:
                        continue
                    entry = naming_assets.get(aid)
                    if not isinstance(entry, dict) or not entry.get("path"):
                        naming_errors.append(
                            f"美术资产 {aid} 未在 asset_manifest.json 登记（应按命名契约登记为 {planned_path}）"
                        )
                        continue
                    registered_rel = _normalize_rel_posix(str(entry["path"]))
                    if registered_rel != planned_path:
                        naming_errors.append(
                            f"美术资产 {aid} 登记路径 {registered_rel} 与规范路径 {planned_path} 不一致（禁止改名或另起别名）"
                        )
                    elif not (sandbox_dir / registered_rel).is_file():
                        naming_errors.append(
                            f"美术资产 {aid} 的登记文件不存在: {registered_rel}"
                        )
            elif spec.discipline == "narrative":
                canonical = self._canonical_task_path(spec)
                if not canonical:
                    continue
                aid = self._narrative_asset_id(spec)
                entry = naming_assets.get(aid)
                if not isinstance(entry, dict) or not entry.get("path"):
                    naming_errors.append(
                        f"文案资产 {aid} 未在 asset_manifest.json 登记（文案必须写入规范路径 {canonical} 并登记）"
                    )
                else:
                    registered_rel = _normalize_rel_posix(str(entry["path"]))
                    if registered_rel != canonical:
                        naming_errors.append(
                            f"文案资产 {aid} 登记路径 {registered_rel} 与规范路径 {canonical} 不一致（禁止改名或另起别名）"
                        )
                if not (sandbox_dir / canonical).is_file():
                    naming_errors.append(
                        f"文案规范路径 {canonical} 未产出（任务 {spec.task_id}）"
                    )
        for spec in list(pkg.tasks or []):
            if spec.discipline != "audio":
                continue
            for aid, planned_path in self._planned_audio_paths(pkg, spec).items():
                entry = naming_assets.get(aid)
                if not isinstance(entry, dict) or not entry.get("path"):
                    naming_errors.append(
                        f"行 wav_asset:{aid} 未在 asset_manifest.json 登记（应按命名契约登记为 {planned_path}）"
                    )
                    continue
                registered_rel = _normalize_rel_posix(str(entry["path"]))
                if not (sandbox_dir / registered_rel).is_file():
                    naming_errors.append(
                        f"行 wav_asset:{aid} 的登记文件不存在: {registered_rel}"
                    )
        checks.append(
            MechanicalCheckItem(
                name="asset_naming_contract",
                passed=len(naming_errors) == 0,
                detail=(
                    "；".join(naming_errors)
                    if naming_errors
                    else "全工种资产命名契约对齐：美术 SVG、文案 JSON、音频 WAV 与模块文件均以 asset_manifest.json 登记路径落盘，资产 ID 与规范路径一致。"
                ),
            )
        )

        coin_source_errors: list[str] = []
        for rel, module_text in self._system_module_sources(pkg, sandbox_dir):
            if re.search(r"\bcoin_subsidy\b", module_text):
                coin_source_errors.append(
                    f"{rel} 出现 coin_subsidy：金币只能来自击杀，禁止运行时补贴/补足差额"
                )
            for fn_match in re.finditer(
                r"function\s+([A-Za-z_$][\w$]*)\s*\([^)]*\)\s*\{", module_text
            ):
                fn_name = fn_match.group(1)
                if not re.search(r"(?i)afford|subsid", fn_name):
                    continue
                open_idx = module_text.rfind("{", fn_match.start(), fn_match.end())
                body = self._js_balanced_block(module_text, open_idx)
                if re.search(r"(?:state\s*\.\s*)?coins\s*(?:\+=|=(?!=))", body):
                    coin_source_errors.append(
                        f"{rel} 的 {fn_name} 在可负担性逻辑中直接改写 coins 余额"
                        "（金币只能来自击杀，禁止补贴/补足差额）"
                    )
        checks.append(
            MechanicalCheckItem(
                name="coin_source_integrity",
                passed=len(coin_source_errors) == 0,
                detail=(
                    "；".join(coin_source_errors)
                    if coin_source_errors
                    else "金币来源完整性：未发现运行时金币补贴/补足逻辑。"
                ),
            )
        )

        svg_wave_errors: list[str] = []
        svg_files = [rel for rel in changed_files if rel.lower().endswith(".svg")]
        enemy_table_all: list[float] = []
        system_sources_all = self._system_module_sources(pkg, sandbox_dir)
        if system_sources_all:
            merged_system_text = "\n".join(text for _, text in system_sources_all)
            enemy_table_all = self._js_number_list(merged_system_text, "WAVE_ENEMY_TABLE")
        for rel in svg_files:
            fp = sandbox_dir / rel
            if not fp.exists() or not enemy_table_all:
                continue
            try:
                svg_text = fp.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            svg_wave_errors.extend(
                f"{rel}: {msg}"
                for msg in self._svg_wave_number_errors(svg_text, enemy_table_all)
            )
        checks.append(
            MechanicalCheckItem(
                name="svg_wave_numeric_consistency",
                passed=len(svg_wave_errors) == 0,
                detail=(
                    "；".join(svg_wave_errors)
                    if svg_wave_errors
                    else (
                        "SVG 波次/敌人数文本与 WAVE_ENEMY_TABLE 一致。"
                        if enemy_table_all
                        else "无 WAVE_ENEMY_TABLE 数值契约，SVG 波次机械校验未启用。"
                    )
                ),
            )
        )

        # 5b. Frozen slice contract hard gates + structured defect categories.
        # A contract that fails digest/version binding raises WorkbenchError
        # here and fails the group loudly (never silently falls back).
        self._resolve_slice_contract(pkg)
        slice_checks = self._run_slice_contract_checks(
            sandbox_dir=sandbox_dir,
            changed_files=changed_files,
            pkg=pkg,
            execution_mode=execution_mode,
        )
        checks.extend(slice_checks)

        # 6. Audio id contract closure: every program/narrative audio reference
        # must resolve to a manifest entry, and every registered audio cue must
        # have actually been produced as a playable WAV.  This blocks the
        # "LLM invents sfx_defeat while deterministic producer only emits the
        # contract" failure mode before an independent reviewer burns tokens.
        enforce_audio_contract = execution_mode == "real" and bool(pkg.audio_contract)
        if not enforce_audio_contract:
            checks.append(
                MechanicalCheckItem(
                    name="audio_asset_contract",
                    passed=True,
                    detail="当前为离线演示或未携带权威音频契约的历史任务包，音频ID契约硬门未启用。",
                )
            )
            return checks
        audio_registry = next(check for check in slice_checks if check.name == "slice_contract_audio_registry")
        contract_items = effective_audio_contract(pkg)
        checks.append(
            MechanicalCheckItem(
                name="audio_asset_contract",
                passed=audio_registry.passed,
                detail=(
                    audio_registry.detail
                    if not audio_registry.passed
                    else (
                        f"音频资产契约闭合：{len(contract_items)} 个登记音频均已生成 WAV，"
                        "已追踪的程序调用及叙事音频字段使用已登记 ID。"
                    )
                ),
            )
        )
        return checks

    def _replay_dependency_sources(self, pkg: WaveTaskPackage, sandbox_dir: Path) -> dict[str, str]:
        entry = sandbox_dir / "index.html"
        if not entry.is_file():
            return {}
        html = entry.read_text(encoding="utf-8", errors="replace")
        deps: dict[str, str] = {}
        remaining = 28_000
        for ref in re.findall(r"""\bsrc=["'](src/modules/[^"'?#]+\.js)["']""", html):
            if not remaining or not _is_safe_rel_path(ref) or is_path_allowed(ref, pkg.write_scopes):
                continue
            path = (sandbox_dir / ref).resolve()
            if not path.is_relative_to(sandbox_dir.resolve()) or not path.is_file():
                continue
            limit = min(remaining, 16_000)
            source = path.read_text(encoding="utf-8", errors="replace")
            if len(source) > limit:
                start = limit // 2
                source = source[:start] + "\n/* 中段省略 */\n" + source[-(limit - start):]
            deps[ref] = source
            remaining -= min(len(source), limit)
        return deps

    async def _run_single_independent_qa(
        self,
        *,
        project_id: str,
        execution_mode: str,
        sandbox_dir: Path,
        pkg: WaveTaskPackage,
        changed_files: list[str],
        producer_families: list[str],
        producer_model_ids: list[str] | None = None,
        runtime_results: list[MechanicalCheckItem] | None = None,
    ) -> IndependentQAResult:
        if execution_mode == "real":
            frozen = self._resolve_slice_contract(pkg)
            clauses = [item for item in (frozen or {}).get("acceptance_clauses", []) if isinstance(item, dict)]
            clause_ids = {item.get("id") for item in clauses}
            audio_clause_ids = {item.get("id") for item in clauses if item.get("discipline") == "audio"}
            audio_rules = frozen_audio_rules(clauses)
            excerpts: dict[str, dict[str, Any]] = {}
            audio_facts: dict[str, dict[str, Any]] = {}
            changed_paths = set(changed_files)
            audio_paths: dict[str, list[str]] = {
                rel: [] for rel in changed_paths if rel.lower().endswith(".wav")
            }
            manifest = read_json_safe(sandbox_dir / "asset_manifest.json") or {}
            assets = manifest.get("assets") if isinstance(manifest, dict) else None
            if isinstance(assets, dict):
                contract_ids = {item.asset_id for item in effective_audio_contract(pkg)}
                contract_ids.update(item["asset_id"] for item in (frozen or {}).get("audio_assets", []) if isinstance(item, dict) and item.get("asset_id"))
                contract_ids.update(rule.asset_id for rule in audio_rules)
                contract_ids.update(rule.threshold for rule in audio_rules if isinstance(rule.threshold, str))
                for asset_id, entry in assets.items():
                    if not isinstance(entry, dict):
                        continue
                    rel = _normalize_rel_posix(str(entry.get("path") or ""))
                    if rel.lower().endswith(".wav") and (asset_id in contract_ids or rel in audio_paths):
                        audio_paths.setdefault(rel, []).append(asset_id)
            for rel, asset_ids in sorted(audio_paths.items()):
                fp = (sandbox_dir / rel).resolve()
                facts: dict[str, Any] = {"asset_ids": asset_ids, "reused": rel not in changed_paths}
                if not _is_safe_rel_path(rel) or not fp.is_relative_to(sandbox_dir.resolve()) or not fp.is_file():
                    facts["error"] = "WAV 实物缺失或路径越界"
                else:
                    try:
                        facts.update(measure_wav(fp), sha256=_sha256_file(fp))
                    except (OSError, EOFError, wave.Error, struct.error):
                        facts["error"] = "无法读取 WAV 指标"
                audio_facts[rel] = facts
            audio_failures, verified_audio, audio_warnings = verify_audio_rules(audio_rules, audio_facts)
            if audio_failures:
                return IndependentQAResult(
                    passed=False, reviewer_model_id="wav_measurement", reviewer_family="deterministic",
                    cross_family_verified=False,
                    summary="候选 WAV 的实测值不符合冻结的音频指标。",
                    defects=[item["text"] for item in audio_failures],
                    warnings=audio_warnings, defect_items=audio_failures,
                )
            text_budget = 112_000
            for rel in sorted(changed_files, key=lambda name: not name.endswith((".js", ".gd", ".ts"))):
                fp = sandbox_dir / rel
                if rel in audio_paths or not fp.is_file() or not text_budget:
                    continue
                text = fp.read_text(encoding="utf-8", errors="replace")
                limit = min(text_budget, 72_000)
                excerpts[rel] = {"content": text[:limit], "full": len(text) <= limit}
                text_budget -= min(len(text), limit)
            sys_prompt = (
                "你是独立审校员，只对照实际产出与 L2 验收条款判卷。"
                "每份文本证据标出是否完整。把证据不足和已确认缺陷分别描述，并指出具体文件与条款。"
                "已有运行验收的条款，以同一候选实测结果为依据；只有发现实测未覆盖的具体缺陷才打回。"
                "条款未明确的次数、帧数、容差与试听结论只标 warning，由人工确认；不得自设阈值。"
                "从代码判定 error 时，必须附上完整关键分支的原样代码片段 code_excerpt，包含相关提前返回和条件。"
                "如果结论针对现有运行断言，填写其 runtime_check_id。"
                "使用可观察行为与验收条款匹配，业务状态的内部命名可以不同。不要因实现用词不同额外增加状态或流程。"
                "静态模板中的空占位由正式程序填充；检查实际程序是否提供对应值及样式。"
                "冻结条款明确约定的 WAV 时长、PCM16 峰值或 RMS 由程序按完整文件核对。"
                "使用 WAV 测量值时注明路径和指标；听感、播放后的相对强度或未定义指标的音频条款只标 warning，留待人工试听。"
                "WAV 指标同时提供新产出和复用文件，以 asset_ids 对照引用，并检查指标里的缺失或读取错误。"
                "复用的已登记文件可以只出现在指标和清单中。报告具体缺失、错误引用或可验证的实现缺陷。"
                "所有工种（程序/美术/音频/文案）都必须遵守项目资产命名契约表：落盘路径必须等于规范路径，"
                "资产 ID 登记由机械门沿真实加载或播放调用核对。常量表中未被调用的声明不构成资产引用；请勿重复把登记判断判为缺陷。"
                "只将界面文案读取当作文案键使用。已冻结切片以 copy_keys 为准，内部事件和动作 ID 无需登记。"
                "每个缺陷必须按文件归因到唯一责任工种；程序任务只对其自身写域和本任务验收条款负责，"
                "不要因为程序未实现其他工种内部条款而判其缺陷（跨工种接口缺失请归因到对应文件的责任工种或接缝）。"
                "【结构化缺陷】defects 优先输出对象数组，每个对象字段："
                '{"file":"变更文件相对路径（POSIX）","requirement_id":"冻结验收条款编号","severity":"error|warning","evidence_kind":"code|runtime|audio_measurement|asset_reference","evidence":"可核对的具体证据（文件、行号/符号、期望与实际）"}。'
                "只有无法定位文件时才允许用纯文本字符串。一个缺陷只针对一个文件/一个责任工种；跨工种的缺陷必须拆成多行。"
                "requirement_id 必须来自切片冻结契约的验收条款编号，不要编造契约之外的可机械判定条款。"
                "【机械门边界】音频ID是否登记、文案键是否存在、跨工种数值常量是否一致、文件是否存在、JS/脚本语法是否可解析、"
                "入口索引是否可加载属于确定性机械门，由机械检查直接判定并已提供结果；不要把这些重复当成新的验收条款，"
                "也不要因为实现用词/风格差异新增契约之外的可机械判定要求。你只对照冻结验收条款判断实质行为缺陷。"
            )
            qa_audio_contract = _format_audio_contract_prompt_clean(pkg)
            qa_naming_contract = self._format_artifact_naming_contract_prompt(
                pkg, sandbox_dir, discipline="independent_qa"
            )
            user_prompt = (
                f"切片：{pkg.title} ({pkg.group_id})\n"
                f"验收条款：{pkg.acceptance_clauses}\n"
                f"{qa_naming_contract}\n"
                f"{qa_audio_contract}\n"
                f"变更文件：{changed_files}\n"
                f"实际运行验收：{[c.model_dump() for c in runtime_results or []]}\n"
                f"入口加载的既有模块（只读）：{json.dumps(self._replay_dependency_sources(pkg, sandbox_dir), ensure_ascii=False) if runtime_results else '{}'}\n"
                f"文本证据：{json.dumps(excerpts, ensure_ascii=False)}\n"
                f"WAV 客观指标：{json.dumps(audio_facts, ensure_ascii=False)}"
            )
            producer_ids = {
                str(mid).strip() for mid in (producer_model_ids or []) if str(mid).strip()
            }
            legacy_families = {
                fam for fam in producer_families if fam not in ("deterministic", "mock")
            }
            data, model_id, family = await self._call_llm_structured(
                project_id=project_id,
                slot="independent_qa",
                schema=QAReviewOutput,
                system_prompt=sys_prompt,
                user_prompt=user_prompt,
                avoid_model_ids=sorted(producer_ids) or None,
            )
            payload = QAReviewOutput.model_validate(data)
            if producer_ids:
                # Reviewer independence is judged on actual model IDs. Two
                # distinct models in the same family are independent; the same
                # model ID is not, regardless of labels or slot routing.
                cross_verified = bool(model_id) and model_id not in producer_ids
            else:
                # Compatibility for legacy direct callers/checkpoints that only
                # supplied families. Real L3 orchestration always supplies IDs.
                cross_verified = bool(family) and family not in legacy_families
            _, raw_items = _normalize_qa_defects(
                [item.model_dump() if isinstance(item, QADefectItem) else item for item in payload.defects]
            )
            passed_runtime = {item.name for item in runtime_results or [] if item.passed}
            warnings = audio_warnings
            for clause in clauses:
                if clause.get("discipline") == "audio" and re.search(
                    r"听感|试听|可辨|掩盖|混音|逐级增强|音量|响度|强度", str(clause.get("text") or ""),
                ):
                    warnings.append(f"{clause.get('id', '')} · 播放或听感要求留待人工试听。")
            if frozen is not None and not runtime_results and any(task.discipline == "system" for task in pkg.tasks):
                warnings.append("本切片暂无运行断言结果，独立审校的玩法意见依据静态证据。")
            defect_items: list[dict[str, str]] = []
            for item in raw_items:
                if item["severity"].lower() == "warning":
                    warnings.append(item["text"])
                    continue
                if item.get("runtime_check_id") in passed_runtime:
                    warnings.append(f"运行断言已通过 · {item['text']}")
                    continue
                kind = item.get("evidence_kind", "")
                if (
                    kind == "audio_measurement" or item["file"].lower().endswith(".wav")
                    or item["requirement_id"] in audio_clause_ids and re.search(
                        r"听感|试听|听起来|可辨|掩盖|响度|音量|强度|峰值|\b(?:pcm16|rms|lufs)\b", item["text"], re.I,
                    )
                ):
                    warnings.append(f"音频听感或待复核测量 · {item['text']}")
                    continue
                if kind == "asset_reference" or (
                    re.search(r"未登记|未注册|契约外|表外|虚构", item["text"])
                    and re.search(r"资产\s*ID|音频\s*ID|资源\s*ID|\b(?:asset|sfx|bgm|vo)_[\w-]+", item["text"], re.I)
                ):
                    warnings.append(f"资产引用疑点 · {item['text']}")
                    continue
                if frozen is not None:
                    evidence = excerpts.get(item["file"], {}).get("content", "")
                    quote = item.get("code_excerpt", "").strip()
                    if item["requirement_id"] not in clause_ids or not quote or quote not in evidence:
                        warnings.append(f"待复核证据 · {item['text']}")
                        continue
                defect_items.append(item)
            review_blocked = ""
            if frozen is not None and not cross_verified:
                review_blocked = (
                    "独立审校未取得不同模型 ID 的结论。请为独立审校配置与所有生产模型不同的模型，"
                    "再对同一候选复验。"
                )
                warnings.extend(f"待独立复核 · {item['text']}" for item in defect_items)
                defect_items = []
            passed = not defect_items and not review_blocked and (frozen is not None or bool(raw_items) or payload.passed)
            summary = payload.summary
            if passed and not payload.passed:
                if not raw_items:
                    warnings.append(f"审校未提交可核对的缺陷 · {payload.summary}")
                summary = "当前有审校提示，未发现证据充分的合流阻断项。"
            if verified_audio:
                summary += "\n通过的 WAV 测量\n" + "\n".join(verified_audio)
            return IndependentQAResult(
                passed=passed,
                reviewer_model_id=model_id,
                reviewer_family=family or "unknown",
                cross_family_verified=cross_verified,
                summary=summary,
                defects=[item["text"] for item in defect_items],
                warnings=warnings,
                review_blocked=review_blocked,
                defect_items=defect_items,
                spec_defect_suspected=payload.spec_defect_suspected and bool(defect_items) and not review_blocked,
            )

        # Mock mode deterministic QA check against acceptance clauses
        non_empty = len(changed_files) > 0
        return IndependentQAResult(
            passed=non_empty,
            reviewer_model_id="mock-cross-family-qa",
            reviewer_family="mock_qa_family",
            cross_family_verified=True,
            summary=(
                f"离线演示独立审校通过：核验 {len(changed_files)} 个产出文件与 {len(pkg.acceptance_clauses)} 条验收条款。"
                if non_empty
                else "未检测到任何产出文件。"
            ),
            defects=[] if non_empty else ["切片未产生任何有效文件"],
        )

    def _run_seam_check(self, workspace: Path, engine_id: str) -> SeamCheckResult:
        """0-Token post-merge cross-module seam verification (ZERO duplicate AI review)."""
        missing_assets: list[str] = []
        missing_imports: list[str] = []
        checked_exports = 0

        manifest = read_json_safe(workspace / "asset_manifest.json")
        if manifest and isinstance(manifest.get("assets"), dict):
            for aid, entry in manifest["assets"].items():
                checked_exports += 1
                if isinstance(entry, dict) and entry.get("path"):
                    rel = _normalize_rel_posix(str(entry["path"]))
                    if not (workspace / rel).exists():
                        missing_assets.append(f"{aid} -> {rel}")
                else:
                    missing_assets.append(str(aid))

        if engine_id != "godot4":
            index_path = workspace / "index.html"
            if index_path.exists():
                html = index_path.read_text(encoding="utf-8", errors="replace")
                for ref in re.findall(r"""(?:src|href)=["']([^"'#?]+)["']""", html, flags=re.IGNORECASE):
                    if ref.startswith(("http://", "https://", "data:", "//")):
                        continue
                    checked_exports += 1
                    norm_ref = _normalize_rel_posix(ref)
                    if not (workspace / norm_ref).exists():
                        missing_imports.append(f"index.html -> {norm_ref}")

            modules_dir = workspace / "src" / "modules"
            if modules_dir.exists():
                for js_file in modules_dir.rglob("*.js"):
                    text = js_file.read_text(encoding="utf-8", errors="replace")
                    for imp in re.findall(r"""from\s+["'](\.[^"']+)["']""", text):
                        checked_exports += 1
                        resolved = (js_file.parent / imp).resolve()
                        if not resolved.exists() and not resolved.with_suffix(".js").exists():
                            missing_imports.append(f"{js_file.name} -> {imp}")
        else:
            for gd_file in workspace.rglob("*.gd"):
                text = gd_file.read_text(encoding="utf-8", errors="replace")
                for res_path in re.findall(r"""res://([^"' )]+)""", text):
                    checked_exports += 1
                    if not (workspace / res_path).exists():
                        missing_imports.append(f"{gd_file.name} -> res://{res_path}")

        passed = len(missing_assets) == 0 and len(missing_imports) == 0
        detail = (
            f"0-Token 接缝检查通过（核验 {checked_exports} 项索引/引用）。"
            if passed
            else f"接缝缺失: 资产 {missing_assets}, 引用 {missing_imports}"
        )
        return SeamCheckResult(
            passed=passed,
            checked_exports=checked_exports,
            missing_imports=missing_imports,
            missing_assets=missing_assets,
            detail=detail,
        )

    async def _run_integration_check_group(
        self,
        project_id: str,
        pkg: WaveTaskPackage,
    ) -> tuple[L3State, MergeAndVerifyReceipt]:
        _, _, l2, l3 = self.projects.load_all(project_id)
        engine_id = pkg.engine_id or l2.selected_engine or l3.engine_id or "html5_web"
        workspace = self._workspace_dir(project_id, l3)
        seam = self._run_seam_check(workspace, engine_id)
        mech = [
            MechanicalCheckItem(
                name="integration_seam_check",
                passed=seam.passed,
                detail=seam.detail,
            )
        ]
        receipt = MergeAndVerifyReceipt(
            receipt_id=f"rcpt_int_{uuid.uuid4().hex[:10]}",
            transaction_id=f"integ_{l3.last_committed_tx_id or 'initial'}",
            group_id=pkg.group_id,
            wave_index=pkg.wave_index,
            merged=seam.passed,
            actual_minutes=0.05,
            snapshot_version=1,
            mechanical_checks=mech,
            seam_check=seam,
            preview_ready=l3.preview_ready,
            preview_url=l3.preview_url,
            artifact_version=int(l3.artifact_version),
            workspace_fingerprint=compute_workspace_fingerprint(workspace),
            error_summary="" if seam.passed else seam.detail,
            completed_at=utc_now_iso(),
        )
        l3.receipts.append(receipt)
        l3 = self.projects.save_l3(project_id, l3)
        return l3, receipt

    def _build_requirement_coverage(self, l2: L2State, l3: L3State) -> list[dict[str, str]]:
        """TWK-06 / REV-06: trace every delivery requirement to its current outcome.

        One entry per active node / task requirement summary (unchanged + added
        requirements), plus one entry per human micro-tweak order recording the
        original requirement and whether the targeted candidate fulfilled it.
        """
        coverage: list[dict[str, str]] = []
        tasks_by_id = {t.task_id: t for t in l3.tasks.values()}
        for node in l2.nodes:
            if node.kind in ("integration_check", "final_release") or node.status == "cut":
                continue
            node_tasks = list(getattr(node, "tasks", []) or [])
            summary = "；".join(
                s
                for s in [
                    str(getattr(node, "requirement_summary", "") or "").strip(),
                    *[
                        str(getattr(t, "requirement_summary", "") or "").strip()
                        for t in node_tasks
                    ],
                ]
                if s
            )
            if not summary:
                continue
            coverage.append(
                {
                    "requirement_id": str(node.node_id),
                    "source": "slice",
                    "group_id": str(node.node_id),
                    "title": str(getattr(node, "title", "") or ""),
                    "requirement": summary,
                    "status": str(node.status),
                    "coverage": "covered" if node.status in ("merged", "cut") else str(node.status),
                    "candidate_id": str(getattr(node, "merged_candidate_id", "") or ""),
                    "candidate_fingerprint": str(getattr(node, "merged_candidate_fingerprint", "") or ""),
                    "artifact_version": str(l3.artifact_version),
                    "spec_version": str(getattr(node, "source_spec_version", "") or l3.spec_version or ""),
                }
            )
            for t in node_tasks:
                rec = tasks_by_id.get(str(getattr(t, "task_id", "")))
                coverage.append(
                    {
                        "requirement_id": str(getattr(t, "task_id", "")),
                        "source": f"task:{getattr(t, 'discipline', '')}",
                        "group_id": str(node.node_id),
                        "title": str(getattr(t, "title", "") or ""),
                        "requirement": str(getattr(t, "requirement_summary", "") or ""),
                        "status": str(getattr(rec, "status", "pending")),
                        "coverage": "covered"
                        if rec is not None and rec.status in ("merged", "passed")
                        else "pending",
                        "candidate_id": str(getattr(rec, "candidate_id", "") or ""),
                        "candidate_fingerprint": str(
                            getattr(rec, "candidate_fingerprint", "") or ""
                        ),
                        "artifact_version": str(l3.artifact_version),
                        "spec_version": str(
                            getattr(rec, "source_spec_version", "")
                            or getattr(t, "source_spec_version", "")
                            or l3.spec_version
                            or ""
                        ),
                    }
                )
        for o in l2.micro_tweak_orders or []:
            applied = str(getattr(o, "status", "")) == "applied"
            coverage.append(
                {
                    "requirement_id": str(getattr(o, "requirement_id", "") or o.order_id),
                    "source": "micro_tweak",
                    "group_id": str(getattr(o, "group_id", "") or ""),
                    "order_id": str(getattr(o, "order_id", "") or ""),
                    "title": "人工微调要求",
                    "requirement": str(getattr(o, "raw_requirement", "") or ""),
                    "status": str(getattr(o, "status", "") or ""),
                    "result_classification": str(
                        getattr(o, "result_classification", "") or ""
                    ),
                    "coverage": "covered"
                    if applied
                    and str(getattr(o, "result_classification", "")) == "changed_in_scope"
                    else (
                        str(getattr(o, "result_classification", "")) or str(getattr(o, "status", ""))
                    ),
                    "candidate_id": str(getattr(o, "resulting_candidate_id", "") or ""),
                    "candidate_fingerprint": str(
                        getattr(o, "resulting_candidate_fingerprint", "") or ""
                    ),
                    "artifact_version": str(l3.artifact_version),
                    "spec_version": str(getattr(o, "spec_version", "") or l3.spec_version or ""),
                }
            )
        return coverage

    def _reconcile_merged_group_tasks(self, l3: L3State, workspace: Path) -> None:
        """Promote bookkeeping-pending tasks whose group already merged.

        Targeted rework only produces candidate diffs for regenerated tasks;
        unchanged tasks can be left pending even though their group/candidate
        merged successfully. Repair that state before evidence binding instead
        of misreporting delivery evidence as incomplete.
        """
        merged_groups = {
            r.group_id
            for r in l3.receipts
            if r.merged and r.receipt_id and int(r.artifact_version or 0) > 0
        }
        for task in l3.tasks.values():
            if task.status in ("merged", "passed"):
                continue
            if task.status not in ("pending", "running"):
                continue
            if task.group_id not in merged_groups:
                continue
            if not (task.candidate_id or task.history_versions):
                continue
            files = list(task.files_written or [])
            if files and not all((workspace / rel).is_file() for rel in files):
                continue
            task.status = "merged"
            if int(task.accepted_artifact_version or 0) <= 0:
                task.accepted_artifact_version = int(l3.artifact_version)
            task.stale = False
            task.stale_reason = ""
            task.stale_since = ""
            if task.review_status == "stale":
                task.review_status = "none"

    async def _do_final_verify(self, project_id: str) -> L3State:
        row, _, l2, l3 = self.projects.load_all(project_id)
        execution_mode = str(row.get("execution_mode") or "real")
        engine_id = l2.selected_engine or l3.engine_id or "html5_web"
        engine = self._get_engine_plugin(engine_id)
        workspace = self._workspace_dir(project_id, l3)
        workspace.mkdir(parents=True, exist_ok=True)
        initial_fp = compute_workspace_fingerprint(workspace)

        # 1. Run real engine build & headless replay hard gate off the event loop
        scenarios_payload = [
            dumped
            for s in l2.acceptance_scenarios
            for dumped in [s.model_dump(mode="json") if hasattr(s, "model_dump") else s]
            if not runtime_scenario_has_invalid_expectation(dumped)
        ]
        build_res = await asyncio.to_thread(
            engine.verify_build_and_replay, workspace, scenarios_payload
        )
        if not isinstance(build_res, BuildVerifyResult):
            build_res = BuildVerifyResult(
                plugin_id=engine_id,
                passed=bool(getattr(build_res, "passed", False)),
                mode="static_only",
                checks=[],
                errors=[],
            )
        build_checks = [
            MechanicalCheckItem(name=c.name, passed=c.passed, detail=c.detail)
            for c in build_res.checks
        ]
        hard_gate_passed = bool(build_res.passed)
        blocking_issues = list(build_res.errors)
        for chk in build_checks:
            if not chk.passed and chk.detail not in blocking_issues:
                blocking_issues.append(f"[{chk.name}] {chk.detail}")

        # 1B. Bind final verification to concrete accepted artifacts.
        self._reconcile_merged_group_tasks(l3, workspace)
        evidence_issues: list[str] = []
        if l2.status in (
            "IDLE",
            "AWAITING_ENGINE",
            "PLANNING",
            "AWAITING_PLAN_APPROVAL",
            "PAUSED",
            "AWAITING_SLICE_INSPECT",
            "AWAITING_ADJUDICATION",
        ):
            evidence_issues.append(
                f"L2 当前状态为 {l2.status}，仍存在未生产/返工中/待人工检验/被阻断/待裁决节点，不得终验封版。"
            )
        if int(l3.artifact_version) <= 0:
            evidence_issues.append("缺少已提交的作品版本号，无法证明文件来自已通过 QA 的候选。")
        if not l3.workspace_fingerprint:
            evidence_issues.append("缺少合流后工作区指纹，无法排除终验前被外部改写。")
        elif l3.workspace_fingerprint != initial_fp:
            evidence_issues.append("工作区指纹与最近一次已提交合流不一致，文件可能已被绕过系统修改。")
        for node in l2.nodes:
            if node.status == "cut":
                continue
            if node.kind in ("foundation", "pilot_slice", "feature_slice"):
                if node.status != "merged":
                    evidence_issues.append(f"切片 {node.node_id} 尚未合流（{node.status}）。")
                bound = [
                    r
                    for r in l3.receipts
                    if r.group_id == node.node_id
                    and r.merged
                    and r.receipt_id
                    and r.transaction_id
                    and int(r.artifact_version) > 0
                ]
                if not bound:
                    evidence_issues.append(f"切片 {node.node_id} 缺少与产物版本绑定的已通过回执。")
        for task in l3.tasks.values():
            if task.status not in ("merged", "passed"):
                evidence_issues.append(f"任务 {task.task_id} 未处于已接受状态（{task.status}）。")
            elif int(task.accepted_artifact_version) <= 0:
                evidence_issues.append(f"任务 {task.task_id} 缺少其已接受产物对应的版本号。")
        artifact_entries = self.list_artifacts(project_id).items
        tracked_hashes = snapshot_tree_hashes(workspace)
        evidence_digest = hashlib.sha256()
        for rel, file_hash in sorted(tracked_hashes.items()):
            evidence_digest.update(f"{rel}:{file_hash}\n".encode("utf-8"))
        evidence_ok = not evidence_issues
        evidence_check = MechanicalCheckItem(
            name="evidence_integrity",
            passed=evidence_ok,
            detail=(
                f"已绑定作品版本 r{l3.artifact_version}、{len(tracked_hashes)} 个文件与 {len(artifact_entries)} 条产物记录。"
                if evidence_ok
                else "；".join(evidence_issues)
            ),
        )
        build_checks.append(evidence_check)
        if not evidence_ok:
            for issue in evidence_issues:
                if issue not in blocking_issues:
                    blocking_issues.append(f"[evidence_integrity] {issue}")
            hard_gate_passed = False

        # 2. Run 1x global independent_qa final playability review
        qa_passed = False
        qa_summary = ""
        if execution_mode == "real":
            artifacts = artifact_entries
            summary_list = [
                f"{a.rel_path} ({a.kind}, {a.size_bytes}B, sha256={tracked_hashes.get(a.rel_path, '')[:16]})"
                for a in artifacts[:80]
            ]
            data, _, _ = await self._call_llm_structured(
                project_id=project_id,
                slot="independent_qa",
                schema=QAReviewOutput,
                system_prompt="你是独立总终验官。依据构建硬门与产出清单诚实判定是否具备可交付品质。",
                user_prompt=(
                    f"项目：{row['project_name']}\n引擎：{engine_id}\n"
                    f"作品版本：r{l3.artifact_version}；工作区指纹：{initial_fp}\n"
                    f"产物总数：{len(artifact_entries)}\n"
                    f"硬门结果：{hard_gate_passed}\n硬门检查：{[c.model_dump() for c in build_checks]}\n"
                    f"产物清单：{summary_list}"
                ),
            )
            qa_payload = QAReviewOutput.model_validate(data)
            qa_summary = qa_payload.summary
            _, final_findings = _normalize_qa_defects(
                [item.model_dump() if isinstance(item, QADefectItem) else item for item in qa_payload.defects]
            )
            final_defect_texts = [item["text"] for item in final_findings if item["severity"].lower() != "warning"]
            qa_passed = not final_defect_texts and (bool(final_findings) or qa_payload.passed)
            final_warnings = [item["text"] for item in final_findings if item["severity"].lower() == "warning"]
            if final_warnings:
                qa_summary += "\n审校提示：" + "；".join(final_warnings)
            for defect in final_defect_texts:
                if defect not in blocking_issues:
                    blocking_issues.append(defect)
        else:
            seam = self._run_seam_check(workspace, engine_id)
            qa_passed = seam.passed and hard_gate_passed
            qa_summary = (
                "离线演示模式总终验通过（注：verdict_truth 诚实标记为 mock）。"
                if qa_passed
                else f"离线演示模式总终验未通过：{seam.detail}"
            )
            if not seam.passed:
                blocking_issues.append(seam.detail)

        preview = self._prepare_preview(engine, workspace, project_id)
        final_fp = compute_workspace_fingerprint(workspace)
        if final_fp != initial_fp:
            evidence_check.passed = False
            evidence_check.detail = "终验期间工作区被改写，最终文件指纹与已校验候选不一致。"
            evidence_issues.append(evidence_check.detail)
            blocking_issues.append(f"[evidence_integrity] {evidence_check.detail}")
            evidence_ok = False
            hard_gate_passed = False
            release_ready = False
        else:
            release_ready = hard_gate_passed and qa_passed and evidence_ok

        # 3. Compute honest verdict_truth & release_ready
        if execution_mode == "mock":
            verdict_truth: VerdictTruth = "mock"
        elif release_ready:
            verdict_truth = "real"
        else:
            verdict_truth = "none"

        l3.preview_ready = preview.ready
        l3.preview_url = preview.preview_url or (
            self._preview_url(project_id, "index.html") if (workspace / "index.html").exists() else ""
        )
        l3.preview_key = preview.preview_key or compute_preview_key(workspace)
        l3.workspace_fingerprint = final_fp

        l3.final_report = FinalVerificationReport(
            verdict_truth=verdict_truth,
            hard_gate_passed=hard_gate_passed,
            independent_qa_passed=qa_passed,
            release_ready=release_ready,
            build_checks=build_checks,
            qa_summary=qa_summary,
            blocking_issues=blocking_issues,
            artifact_version=int(l3.artifact_version),
            workspace_fingerprint=final_fp,
            evidence_digest=evidence_digest.hexdigest(),
            file_count=len(tracked_hashes),
            verified_at=utc_now_iso(),
            spec_version=l2.spec_version or l3.spec_version or "",
            revision_id=l2.current_revision_id or l3.revision_id or "",
            actual_minutes=float(getattr(l2, "actual_minutes", 0.0) or 0.0),
            authorized_minutes=getattr(l2, "authorized_minutes", None),
            budget_unlimited=bool(getattr(l2, "time_budget_unlimited", False)),
            estimated_total_minutes=float(getattr(l2, "estimated_total_minutes", 0.0) or 0.0),
            overrun_minutes=float(getattr(l2, "overrun_minutes", 0.0) or 0.0),
            unapproved_overrun=bool(getattr(l2, "unapproved_overrun", False)),
            micro_tweak_order_ids=[
                str(o.order_id)
                for o in (l2.micro_tweak_orders or [])
                if str(getattr(o, "status", "")) == "applied"
            ],
            # TWK-08：终验报告必须能追溯到每一张已履行微调单的人工原始要求、
            # 结果分类与实际落地候选（供封版决定与验收报告展示）。
            tweak_results=[
                {
                    "order_id": str(getattr(o, "order_id", "")),
                    "group_id": str(getattr(o, "group_id", "")),
                    "requirement_id": str(getattr(o, "requirement_id", "")),
                    "raw_requirement": str(getattr(o, "raw_requirement", "")),
                    "status": str(getattr(o, "status", "")),
                    "result_classification": str(getattr(o, "result_classification", "")),
                    "resulting_candidate_id": str(getattr(o, "resulting_candidate_id", "")),
                    "resulting_candidate_fingerprint": str(
                        getattr(o, "resulting_candidate_fingerprint", "")
                    ),
                    "result_summary": str(getattr(o, "result_summary", "")),
                    "completed_at": str(getattr(o, "completed_at", "")),
                }
                for o in (l2.micro_tweak_orders or [])
                if str(getattr(o, "status", "")) == "applied"
                or any(
                    str(getattr(o, "order_id", "")) in (r.micro_tweak_order_ids or [])
                    for r in (l3.receipts or [])
                )
            ],
            requirement_coverage=self._build_requirement_coverage(l2, l3),
        )
        l3.spec_version = l2.spec_version or l3.spec_version or ""
        l3.revision_id = l2.current_revision_id or l3.revision_id or ""
        l3.status = "AWAITING_RELEASE_GATE" if release_ready else "BLOCKED"
        if release_ready and l2.status not in ("RELEASED", "AWAITING_RELEASE"):
            l2.status = "AWAITING_RELEASE"
            self.projects.save_l2(project_id, l2)
        l3 = self.projects.save_l3(project_id, l3)

        self.event_bus.emit_event(
            project_id=project_id,
            layer="l3",
            kind="l3_final_verify_completed",
            actor="独立终验官",
            title="总终验通过 · 等待门禁 4 封版" if release_ready else "总终验未通过 · 已阻断封版",
            message=f"{qa_summary}（verdict_truth={verdict_truth}）",
            payload={
                "verdict_truth": verdict_truth,
                "hard_gate_passed": hard_gate_passed,
                "independent_qa_passed": qa_passed,
                "release_ready": release_ready,
                "artifact_version": int(l3.artifact_version),
                "workspace_fingerprint": final_fp,
                "evidence_digest": evidence_digest.hexdigest(),
                "blocking_issues": blocking_issues,
            },
        )
        return l3
