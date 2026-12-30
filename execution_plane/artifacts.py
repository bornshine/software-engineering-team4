"""Artifact file encoding/decoding supporting both inline base64 and external blob refs."""

from __future__ import annotations

from base64 import b64decode, b64encode
from pathlib import Path
from typing import Any, Dict, Optional

from se_contracts.hashing import TEXT_SUFFIXES as CONTRACT_TEXT_SUFFIXES
from se_contracts.protocol import ArtifactBlobStore, decode_artifact_entry, encode_artifact_entry

#: 可读源码/文本产物后缀。se_contracts.hashing.TEXT_SUFFIXES 只覆盖受管契约文本，
#: 这里额外覆盖前端/引擎源码，使 AI 验收与前端预览都能直接读取正文。
TEXT_SUFFIXES = set(CONTRACT_TEXT_SUFFIXES) | {
    ".html", ".htm", ".css", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx",
    ".svg", ".gd", ".tscn", ".tres", ".godot", ".sh", ".toml", ".ini",
    ".cfg", ".xml", ".csv", ".py", ".jsonc", ".vue", ".svelte",
}
#: 单个文本文件内联 `text` 的最大字符数；超过时截断并保留完整 content_b64。
TEXT_EMBED_MAX_CHARS = 64 * 1024
#: AI.REVIEW.v1 静态审阅默认的单文件文本上限与总文本预算（字符）。
#: 与 L2 QA 共享口径（64000/160000）：正常 25–64KB 主入口脚本可完整可见。
REVIEW_FILE_TEXT_LIMIT = 64000
REVIEW_TOTAL_TEXT_BUDGET = 160000
#: 单组审校高优先级保底的常见入口文件名（通用 2D，无项目特判）。
REVIEW_PRIORITY_BASENAMES = frozenset({
    "main.gd", "main.js", "main.ts", "main.tscn", "index.html", "project.godot",
})
TRUNCATION_MARKER = "\n...[truncated at {limit} chars; total {total} chars]"


def is_text_path(path: str) -> bool:
    return Path(str(path or "")).suffix.lower() in TEXT_SUFFIXES


def _decode_utf8_text(raw: bytes) -> Optional[str]:
    if b"\x00" in raw:
        return None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if any(ord(ch) < 32 and ch not in "\n\r\t" for ch in text):
        return None
    return text


def artifact_file(
    path: str,
    sha256: str,
    raw: bytes,
    *,
    blob_store: Optional[ArtifactBlobStore] = None,
    force_external: bool = False,
) -> Dict[str, Any]:
    if is_text_path(path):
        try:
            decoded = raw.decode("utf-8")
        except UnicodeDecodeError:
            decoded = None
        if decoded is not None:
            truncated = len(decoded) > TEXT_EMBED_MAX_CHARS
            entry: Dict[str, Any] = {
                "path": path,
                "sha256": sha256,
                "text": decoded[:TEXT_EMBED_MAX_CHARS],
                "bytes": len(raw),
            }
            if truncated:
                entry["text_truncated"] = True
                entry["text_chars"] = len(decoded)
                # 保留完整内容以便哈希校验/下载/远端外置不丢失数据。
                entry["content_b64"] = b64encode(raw).decode("ascii")
            if blob_store is not None and force_external:
                ref = blob_store.put_bytes(raw)
                entry["storage_ref"] = ref["storage_ref"]
                entry["raw_sha256"] = ref["sha256"]
            return entry
    if blob_store is not None and (force_external or len(raw) > 256 * 1024):
        encoded = encode_artifact_entry(path, sha256, raw, blob_store=blob_store, force_external=True)
        encoded["bytes"] = len(raw)
        return encoded
    return {"path": path, "sha256": sha256, "content_b64": b64encode(raw).decode("ascii"), "bytes": len(raw)}


def artifact_bytes(entry: Dict[str, Any], *, blob_store: Optional[ArtifactBlobStore] = None) -> bytes:
    if entry.get("content_b64") is not None:
        return b64decode(entry["content_b64"])
    if entry.get("base64") is not None:
        return b64decode(entry["base64"])
    if entry.get("text") is not None and not entry.get("text_truncated"):
        return str(entry["text"]).encode("utf-8")
    if entry.get("storage_ref"):
        return decode_artifact_entry(entry, blob_store=blob_store)
    if entry.get("text") is not None:
        # 截断文本且无完整内容可恢复时的最佳努力（旧数据兼容）。
        return str(entry["text"]).encode("utf-8")
    if "bytes_b64" in entry:
        return b64decode(entry["bytes_b64"])
    raise ValueError(f"Unsupported artifact entry format: {entry.get('path')}")


def artifact_text_excerpt(
    entry: Dict[str, Any],
    *,
    limit: int = REVIEW_FILE_TEXT_LIMIT,
    blob_store: Optional[ArtifactBlobStore] = None,
    truncate_marker: bool = True,
) -> str:
    """Return readable text excerpt for review, falling back to decoding base64 payloads."""
    text = _artifact_full_text(entry, blob_store=blob_store)
    if not text:
        return ""
    limit = max(0, int(limit))
    if len(text) <= limit:
        return text
    excerpt = text[:limit]
    if truncate_marker:
        excerpt += TRUNCATION_MARKER.format(limit=limit, total=len(text))
    return excerpt


def _artifact_full_text(
    entry: Dict[str, Any],
    *,
    blob_store: Optional[ArtifactBlobStore] = None,
) -> str:
    """Best-effort full UTF-8 text for a text artifact entry."""
    text = entry.get("text")
    if isinstance(text, str) and text:
        if not entry.get("text_truncated"):
            return text
        # 内联 text 被 TEXT_EMBED_MAX_CHARS 截断时，优先从完整载荷恢复全文供审阅。
        if entry.get("content_b64") is not None or entry.get("base64") is not None or entry.get("storage_ref"):
            try:
                return artifact_bytes(entry, blob_store=blob_store).decode("utf-8", errors="replace")
            except Exception:
                return text
        return text
    if not (is_text_path(str(entry.get("path") or "")) or "text" in entry):
        return ""
    if entry.get("content_b64") is None and entry.get("base64") is None and not entry.get("storage_ref"):
        return ""
    try:
        raw = artifact_bytes(entry, blob_store=blob_store)
    except Exception:
        return ""
    return raw.decode("utf-8", errors="replace")


def _water_fill_budgets(caps: list[int], indices: list[int], budget: int) -> tuple[dict[int, int], int]:
    """Fairly water-fill ``budget`` across ``indices`` up to each cap; return (alloc, leftover)."""
    alloc = {index: 0 for index in indices}
    remaining = max(0, int(budget))
    active = sorted(index for index in indices if caps[index] > 0)
    while active and remaining > 0:
        share = remaining // len(active)
        if share <= 0:
            for index in active:
                if remaining <= 0:
                    break
                alloc[index] += 1
                remaining -= 1
            break
        progressed = False
        still_active = []
        for index in active:
            if remaining > 0:
                give = min(share, caps[index] - alloc[index])
                if give > 0:
                    alloc[index] += give
                    remaining -= give
                    progressed = True
            if alloc[index] < caps[index]:
                still_active.append(index)
        active = still_active
        if not progressed:
            break
    return alloc, remaining


def _priority_review_indices(
    paths: Optional[list[str]],
    count: int,
    priority_paths: Optional[list[str]],
) -> set[int]:
    """Resolve which entry indices are review-priority (explicit paths or default entry names)."""
    if not paths:
        return set()
    if priority_paths is None:
        tokens = set(REVIEW_PRIORITY_BASENAMES)
    else:
        tokens = {
            str(item or "").replace("\\", "/").lstrip("./").lower()
            for item in priority_paths
            if str(item or "").strip()
        }
        if not tokens:
            return set()
    prioritized: set[int] = set()
    for index in range(min(int(count), len(paths))):
        raw = str(paths[index] or "").replace("\\", "/").lstrip("./")
        if not raw:
            continue
        lowered = raw.lower()
        basename = lowered.rsplit("/", 1)[-1]
        if lowered in tokens or basename in tokens:
            prioritized.add(index)
    return prioritized


def _allocate_review_budgets(
    lengths: list[int],
    *,
    per_file_limit: int,
    total_budget: int,
    paths: Optional[list[str]] = None,
    priority_paths: Optional[list[str]] = None,
) -> list[int]:
    """Allocate per-file excerpt caps within a shared total budget.

    High-priority entry files (explicit ``priority_paths`` or common entry
    basenames such as ``main.gd``/``main.js``/``index.html``/``project.godot``)
    are allocated first up to ``per_file_limit``; the remaining total budget is
    then water-filled fairly across the other auxiliary/test files.
    """
    per_file_limit = max(0, int(per_file_limit))
    total_budget = max(0, int(total_budget))
    caps = [min(max(0, int(length)), per_file_limit) for length in lengths]
    if sum(caps) <= total_budget:
        return caps
    priority = _priority_review_indices(paths, len(caps), priority_paths)
    primary = sorted(index for index in priority if caps[index] > 0)
    secondary = [
        index for index, cap in enumerate(caps)
        if cap > 0 and index not in priority
    ]
    primary_alloc, remaining = _water_fill_budgets(caps, primary, total_budget)
    secondary_alloc, _ = _water_fill_budgets(caps, secondary, remaining)
    return [
        int(primary_alloc.get(index, 0)) + int(secondary_alloc.get(index, 0))
        for index in range(len(caps))
    ]


def review_text_excerpts(
    entries: list[Dict[str, Any]],
    *,
    per_file_limit: int = REVIEW_FILE_TEXT_LIMIT,
    total_budget: int = REVIEW_TOTAL_TEXT_BUDGET,
    priority_paths: Optional[list[str]] = None,
    blob_store: Optional[ArtifactBlobStore] = None,
) -> list[Dict[str, Any]]:
    """Build AI.REVIEW.v1 text excerpts with a per-file cap and shared total budget.

    Returns one dict per entry: ``text_excerpt``, ``text_chars`` (full length),
    ``text_truncated`` (whether the excerpt is shorter than the full text) and
    ``excerpt_limit`` (the cap applied to this file).

    Common entry files (or caller-supplied ``priority_paths``) are prioritized
    so 25–60KB entry scripts stay fully visible; the remaining total budget is
    water-filled fairly across auxiliary/test files.
    """
    decoded = []
    for entry in entries:
        try:
            decoded.append(artifact_text(entry, blob_store=blob_store))
        except (ValueError, OSError):
            decoded.append(_artifact_full_text(entry, blob_store=blob_store))
    texts = [value or "" for value in decoded]
    paths = [str(entry.get("path") or "") for entry in entries]
    caps = _allocate_review_budgets(
        [len(text) for text in texts],
        per_file_limit=per_file_limit,
        total_budget=total_budget,
        paths=paths,
        priority_paths=priority_paths,
    )
    results: list[Dict[str, Any]] = []
    for value, text, cap in zip(decoded, texts, caps):
        total = len(text)
        truncated = total > cap
        excerpt = text[:cap]
        if truncated:
            excerpt += TRUNCATION_MARKER.format(limit=cap, total=total)
        results.append({
            "binary": value is None,
            "text_excerpt": excerpt,
            "text_chars": total,
            "text_truncated": truncated,
            "excerpt_limit": cap,
        })
    return results


def artifact_text(entry: Dict[str, Any], *, blob_store: Optional[ArtifactBlobStore] = None) -> Optional[str]:
    """Decode an artifact entry as UTF-8 text regardless of its storage form; return None for binary."""
    return _decode_utf8_text(artifact_bytes(entry, blob_store=blob_store))


def artifact_preview(
    entry: Dict[str, Any],
    *,
    blob_store: Optional[ArtifactBlobStore] = None,
    limit: int = 4000,
) -> Dict[str, Any]:
    """Build a review-friendly entry with text excerpt for any decodeable UTF-8 artifact."""
    raw = artifact_bytes(entry, blob_store=blob_store)
    text = _decode_utf8_text(raw)
    preview: Dict[str, Any] = {"path": entry["path"], "sha256": entry["sha256"]}
    if text is None:
        preview.update({"binary": True, "text_excerpt": "", "binary_bytes": len(raw)})
        return preview
    preview.update({"binary": False, "text_excerpt": text[:limit]})
    if len(text) > limit:
        preview["truncated"] = True
    return preview
