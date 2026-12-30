from __future__ import annotations

import asyncio
import fnmatch
import hashlib
import inspect
import json
import math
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
from io import BytesIO
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from app.config import Settings
from app.db import Database, utc_now_iso
from app.errors import WorkbenchError
from app.events import EventBus
from app.models.engine import BuildVerifyResult, PreviewInfo
from app.models.l2 import L2State, TaskGraphNode, WaveTaskPackage
from app.models.l3 import (
    ArtifactEntry,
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
    MechanicalCheckItem,
    MergeAndVerifyReceipt,
    SeamCheckResult,
    TaskExecutionRecord,
    VerdictTruth,
)
from app.services.locks import LockManager
from app.services.projects import ProjectService, safe_rmtree

# Ignore transient engine/runtime cache directories on sandbox copy, merge, and artifact listing.
IGNORE_CACHE_DIRS: frozenset[str] = frozenset(
    {".godot", "node_modules", "__pycache__", ".git", ".pytest_cache"}
)

SAME_ERROR_BREAKER_THRESHOLD = 2
MAX_REWORK_ATTEMPTS = 3
WAV_SAMPLE_RATE = 22050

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
    {"path", "circle", "ellipse", "rect", "polygon", "polyline", "line"}
)


# ---------------------------------------------------------------------------
# Structured LLM response schemas for real execution mode
# ---------------------------------------------------------------------------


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


class GeneratedNarrativeOutput(BaseModel):
    file_path: str = Field(..., min_length=1)
    title: str = ""
    characters: list[dict[str, Any]] = Field(default_factory=list)
    briefings: list[str] = Field(default_factory=list)
    hud_hints: dict[str, str] = Field(default_factory=dict)
    ending_copy: dict[str, str] = Field(default_factory=dict)


class QAReviewOutput(BaseModel):
    passed: bool
    summary: str
    defects: list[str] = Field(default_factory=list)
    spec_defect_suspected: bool = False


# ---------------------------------------------------------------------------
# Deterministic utility helpers (0-Token)
# ---------------------------------------------------------------------------


def _normalize_rel_posix(path: str) -> str:
    norm = path.replace("\\", "/").strip()
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.lstrip("/")
    return norm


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


def merge_asset_manifest_data(
    existing: dict[str, Any] | None,
    incoming: dict[str, Any] | None,
) -> dict[str, Any]:
    """Key-level incremental merge of asset_manifest.json so earlier slices are never overwritten."""
    base: dict[str, Any] = dict(existing) if isinstance(existing, dict) else {"version": "1.0", "assets": {}}
    base_assets = base.get("assets")
    if not isinstance(base_assets, dict):
        base_assets = {}
    else:
        base_assets = dict(base_assets)

    if isinstance(incoming, dict):
        inc_assets = incoming.get("assets")
        if isinstance(inc_assets, dict):
            for asset_id, entry in inc_assets.items():
                if asset_id and isinstance(entry, dict):
                    base_assets[str(asset_id)] = dict(entry)
        for key, value in incoming.items():
            if key == "assets":
                continue
            if key not in base or base[key] in ("", None):
                base[key] = value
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


def synthesize_wav_bytes_safe(preset: str = "collect") -> bytes:
    """Use shared app.plugins.svg_asset.synthesize_wav_bytes when available, else pure-Python 22.05kHz PCM."""
    try:
        from app.plugins.svg_asset import synthesize_wav_bytes  # type: ignore[import-not-found]

        data = synthesize_wav_bytes(preset)
        if isinstance(data, (bytes, bytearray)) and len(data) > 44:
            return bytes(data)
    except Exception:
        pass

    profiles: dict[str, tuple[float, float, float, float]] = {
        "collect": (523.25, 1046.5, 0.16, 0.42),
        "hit": (196.0, 72.0, 0.22, 0.55),
        "click": (660.0, 880.0, 0.08, 0.35),
        "victory": (523.25, 1318.5, 0.36, 0.42),
        "defeat": (329.63, 130.81, 0.42, 0.45),
        "upgrade": (440.0, 1174.66, 0.28, 0.40),
        "boss": (146.83, 98.0, 0.38, 0.52),
    }
    f0, f1, dur, amp = profiles.get(preset, profiles["collect"])
    n_samples = max(1, int(WAV_SAMPLE_RATE * dur))
    frames = bytearray()
    phase = 0.0
    for i in range(n_samples):
        t = i / n_samples
        freq = f0 + (f1 - f0) * t
        phase += 2.0 * math.pi * freq / WAV_SAMPLE_RATE
        env = math.sin(math.pi * min(1.0, t)) ** 0.55
        if preset in ("hit", "boss"):
            val = (0.65 * math.sin(phase) + 0.35 * (1.0 if math.sin(phase * 1.7) >= 0 else -1.0)) * env * amp
        elif preset == "victory":
            step = 1.0 if t < 0.33 else (1.25 if t < 0.66 else 1.5)
            val = math.sin(2.0 * math.pi * f0 * step * i / WAV_SAMPLE_RATE) * env * amp
        else:
            val = math.sin(phase) * env * amp
        sample = max(-32767, min(32767, int(val * 32767)))
        frames.extend(struct.pack("<h", sample))

    buf = BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(WAV_SAMPLE_RATE)
        wf.writeframes(bytes(frames))
    return buf.getvalue()


def compute_error_fingerprint(
    mechanical_checks: list[MechanicalCheckItem],
    qa_result: IndependentQAResult | None = None,
) -> str:
    """Compute a stable SHA-256 fingerprint for repeated-error circuit breaking."""
    parts: list[str] = []
    for chk in mechanical_checks:
        if not chk.passed:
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
    if block_start in html and block_end in html:
        pre, rest = html.split(block_start, 1)
        _, post = rest.split(block_end, 1)
        html = pre + post

    # Order core_game.js first so extension modules can safely hook into it.
    ordered = sorted(module_files, key=lambda p: (0 if p.endswith("core_game.js") else 1, p))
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
            err = (proc.stderr or proc.stdout).strip().splitlines()
            msg = err[0][:240] if err else "JS 语法校验失败"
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


def _mock_core_game_js(project_name: str, idea_text: str) -> str:
    title_js = json.dumps(project_name, ensure_ascii=False)
    idea_short = idea_text.replace("\n", " ").strip()[:60]
    idea_js = json.dumps(idea_short, ensure_ascii=False)
    return f"""/* 游策工作台 · 可玩 HTML5 Canvas 2D 核心切片 (mock) */
(function () {{
  "use strict";

  const GAME_TITLE = {title_js};
  const GAME_IDEA = {idea_js};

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

    function resolveImageId(preferredId, fallbackIdx) {{
      if (imgCache[preferredId]) return preferredId;
      if (svgIds.length > 0) return svgIds[fallbackIdx % svgIds.length];
      return preferredId;
    }}

    function getImg(id) {{
      const fallbackIdx = id === "hero_sprite" ? 0 : (id === "target_orb" ? 1 : 2);
      const resolved = resolveImageId(id, fallbackIdx);
      return imgCache[resolved] || null;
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
        playSfx("sfx_click");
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
      playSfx("sfx_click");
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
            playSfx("sfx_collect");
            spawnOrb();
            const nextWave = Math.min(5, 1 + Math.floor(state.score / 3));
            if (nextWave > state.wave) {{
              state.wave = nextWave;
              spawnHazard();
              state.banner = "进入第 " + state.wave + " 波挑战！";
              state.bannerTimer = 2.4;
              playSfx("sfx_upgrade");
            }}
            if (state.score >= state.targetScore) {{
              state.mode = "victory";
              state.banner = "恭喜通关！点击画布或空格重新挑战";
              playSfx("sfx_victory");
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
            playSfx("sfx_hit");
            state.hazards.splice(i, 1);
            spawnHazard();
            if (state.hp <= 0) {{
              state.mode = "gameover";
              state.banner = "能量耗尽！点击画布或空格重开";
              playSfx("sfx_defeat");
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

      const orbImg = getImg("target_orb");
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

      const hzImg = getImg("hazard_spike");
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
      const heroImg = getImg("hero_sprite");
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

    def _get_sync_merge_lock(self, project_id: str) -> threading.Lock:
        with self._sync_guard:
            lock = self._sync_merge_locks.get(project_id)
            if lock is None:
                lock = threading.Lock()
                self._sync_merge_locks[project_id] = lock
            return lock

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
        _, _, _, l3 = self.projects.load_all(project_id)
        return l3

    async def run_waves(self, project_id: str, req: L3RunWaveRequest) -> L3State:
        async with self.locks.exclusive_job(
            project_id=project_id,
            layer="l3",
            operation="L3 波次隔离执行与原子合流",
            actor="L3 执行流水线",
        ):
            row, _, l2, l3 = self.projects.load_all(project_id)
            if l2.status in ("IDLE", "AWAITING_ENGINE", "PLANNING", "AWAITING_PLAN_APPROVAL"):
                raise WorkbenchError(
                    "INVALID_STATE",
                    layer="l3",
                    meaning="请先在 L2 选定引擎并批准排期后，再启动 L3 波次执行。",
                )
            if l2.status == "PAUSED":
                return l3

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

                    if receipt.circuit_breaker_tripped:
                        return l3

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

    async def rerun_group(
        self,
        project_id: str,
        group_id: str,
        req: L3RerunGroupRequest,
    ) -> L3State:
        async with self.locks.exclusive_job(
            project_id=project_id,
            layer="l3",
            operation=f"L3 定向返工 · {group_id}",
            actor="L3 返工执行器",
        ):
            row, _, l2, l3 = self.projects.load_all(project_id)
            pkg = self.l2_engine.build_wave_task_package(project_id, group_id)
            l3.engine_id = pkg.engine_id or l2.selected_engine or l3.engine_id or "html5_web"
            l3.workspace_dir = str(self._workspace_dir(project_id, l3))
            l3.status = "RUNNING"
            l3 = self.projects.save_l3(project_id, l3, current_layer="l3")

            if pkg.kind == "integration_check":
                l3, receipt = await self._run_integration_check_group(project_id, pkg)
                await self._ingest_receipt(project_id, receipt)
                return l3
            if pkg.kind == "final_release":
                return await self._do_final_verify(project_id)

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
            return l3

    def review_task(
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
        task.manual_review_note = req.note.strip()
        if req.approved:
            task.status = "passed"
            self.event_bus.emit_event(
                project_id=project_id,
                layer="l3",
                kind="l3_manual_review_approved",
                actor="人类导演",
                title=f"实物审阅通过 · {task.title}",
                message=req.note.strip() or "人工确认实物合格，已放行。",
                payload={"task_id": task_id, "group_id": task.group_id},
            )
        else:
            task.status = "rework"
            task.rework_count += 1
            task.last_feedback = req.note.strip() or "人工实物审阅退回，请根据反馈修复。"
            self.event_bus.emit_event(
                project_id=project_id,
                layer="l3",
                kind="l3_manual_review_rejected",
                actor="人类导演",
                title=f"实物审阅退回 · {task.title}",
                message=task.last_feedback,
                payload={"task_id": task_id, "group_id": task.group_id},
            )

        still_waiting = any(t.status == "awaiting_manual_review" for t in l3.tasks.values())
        if not still_waiting and l3.status == "AWAITING_MANUAL_REVIEW":
            l3.status = "READY" if req.approved else "RUNNING"
        return self.projects.save_l3(project_id, l3)

    def rollback_task(
        self,
        project_id: str,
        task_id: str,
        req: L3RollbackTaskRequest,
    ) -> L3State:
        _, _, l2, l3 = self.projects.load_all(project_id)
        task = l3.tasks.get(task_id)
        if task is None:
            raise WorkbenchError(
                "VALIDATION_ERROR",
                layer="l3",
                meaning=f"未找到任务记录: {task_id}",
                details={"task_id": task_id},
            )
        version_dir = self.settings.history_dir / project_id / task.group_id / task_id / f"v{req.version}"
        if not version_dir.exists():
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

        restored_files: list[str] = []
        sync_lock = self._get_sync_merge_lock(project_id)
        with sync_lock:
            for src in version_dir.rglob("*"):
                if not src.is_file():
                    continue
                rel = src.relative_to(version_dir)
                if _should_ignore_rel(rel.parts):
                    continue
                rel_posix = rel.as_posix()
                dst = workspace / rel
                if rel_posix == "asset_manifest.json":
                    existing = read_json_safe(dst)
                    incoming = read_json_safe(src)
                    merged = merge_asset_manifest_data(existing, incoming)
                    atomic_write_text(dst, json.dumps(merged, ensure_ascii=False, indent=2) + "\n")
                else:
                    atomic_copy_file(src, dst)
                restored_files.append(rel_posix)

            if (workspace / "index.html").exists():
                wire_html5_module_scripts(workspace / "index.html", workspace)

            preview = self._prepare_preview(engine, workspace, project_id)

        task.current_version = req.version
        task.files_written = sorted(set(restored_files)) or task.files_written
        l3.preview_ready = preview.ready
        l3.preview_url = preview.preview_url or (
            self._preview_url(project_id, "index.html") if (workspace / "index.html").exists() else ""
        )
        l3.preview_key = preview.preview_key or compute_preview_key(workspace)
        l3 = self.projects.save_l3(project_id, l3)

        self.event_bus.emit_event(
            project_id=project_id,
            layer="l3",
            kind="l3_task_rolled_back",
            actor="版本回滚",
            title=f"已回滚 {task.title} 至 v{req.version}",
            message=f"已原子恢复 {len(restored_files)} 个文件并刷新试玩预览键。",
            payload={
                "task_id": task_id,
                "group_id": task.group_id,
                "version": req.version,
                "restored_files": restored_files,
                "preview_key": l3.preview_key,
            },
        )
        return l3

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
        async with self.locks.exclusive_job(
            project_id=project_id,
            layer="l3",
            operation="L3 总终验与无头真实运行硬门",
            actor="独立终验官",
        ):
            return await self._do_final_verify(project_id)

    def gate_release(self, project_id: str, req: L3GateReleaseRequest) -> L3State:
        _, _, l2, l3 = self.projects.load_all(project_id)
        if req.approved:
            report = l3.final_report
            if report is None or not report.release_ready:
                issues = list(report.blocking_issues) if report else ["尚未执行总终验"]
                raise WorkbenchError(
                    "L3_RELEASE_GATE_BLOCKED",
                    layer="l3",
                    meaning="终验可玩硬门尚未通过，禁止封版发布。",
                    details={"blocking_issues": issues},
                )
            l3.status = "RELEASED"
            l3.released_at = utc_now_iso()
            l3.release_note = req.note.strip()
            l2.status = "RELEASED"
            self.projects.save_l2(project_id, l2, status="released")
            l3 = self.projects.save_l3(project_id, l3, current_layer="l3", status="released")
            self.event_bus.emit_event(
                project_id=project_id,
                layer="l3",
                kind="l3_released",
                actor="人类导演",
                title="正式封版交付",
                message=f"游戏已通过门禁 4 正式封版（验收真相: {report.verdict_truth}）。",
                payload={"verdict_truth": report.verdict_truth, "note": l3.release_note},
            )
            return l3

        # Rejection -> route specified groups (or all feature/pilot slices) back for targeted rework
        target_ids = set(req.rework_group_ids)
        if not target_ids:
            target_ids = {n.node_id for n in l2.nodes if n.kind in ("pilot_slice", "feature_slice")}

        for node in l2.nodes:
            if node.node_id in target_ids:
                node.status = "ready"
            elif node.kind in ("integration_check", "final_release"):
                node.status = "pending"

        for task in l3.tasks.values():
            if task.group_id in target_ids:
                task.status = "rework"
                task.rework_count += 1
                task.last_feedback = req.note.strip() or "门禁 4 打回返工，请优化后重新合流。"

        l2.status = "RUNNING"
        l3.status = "READY"
        l3.final_report = None
        self.projects.save_l2(project_id, l2, status="active")
        l3 = self.projects.save_l3(project_id, l3, current_layer="l3", status="active")
        self.event_bus.emit_event(
            project_id=project_id,
            layer="l3",
            kind="l3_release_rejected",
            actor="人类导演",
            title="门禁 4 打回返工",
            message=f"已将 {sorted(target_ids)} 退回返工：{req.note.strip() or '待修复后重新终验'}",
            payload={"rework_group_ids": sorted(target_ids)},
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

        # Ensure task records exist and apply any explicit rerun feedback
        active_tasks = []
        for spec in pkg.tasks:
            rec = self._ensure_task_record(l3, spec)
            is_targeted = (not target_disciplines) or (spec.discipline in target_disciplines)
            if force_rework and is_targeted:
                rec.rework_count += 1
                if feedback_override:
                    rec.last_feedback = feedback_override
                rec.status = "rework"
            elif is_targeted:
                rec.status = "running"
            active_tasks.append((spec, rec, is_targeted))

        l3 = self.projects.save_l3(project_id, l3)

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
            try:
                copy_workspace_to_sandbox(workspace, sandbox_dir)
                baseline_hashes = snapshot_tree_hashes(sandbox_dir)

                prior_contents: dict[str, str] = {}
                attempt_feedback = feedback_override
                last_mech_checks: list[MechanicalCheckItem] = []
                last_qa: IndependentQAResult | None = None
                circuit_tripped = False
                error_summary = ""
                changed_files: list[str] = []
                producer_families: set[str] = set()

                for attempt in range(MAX_REWORK_ATTEMPTS):
                    # Produce all tasks in group
                    for spec, rec, is_targeted in active_tasks:
                        if not is_targeted and attempt == 0 and force_rework:
                            continue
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
                            attempt_feedback=attempt_feedback or rec.last_feedback,
                            prior_contents=prior_contents,
                        )
                        if used_family:
                            producer_families.add(used_family)

                    # Compute files newly created or modified in sandbox
                    after_hashes = snapshot_tree_hashes(sandbox_dir)
                    changed_files = sorted(
                        path for path, h in after_hashes.items() if baseline_hashes.get(path) != h
                    )

                    # Stage 1A: 0-Token Mechanical Checks
                    last_mech_checks = self._run_mechanical_checks(
                        sandbox_dir=sandbox_dir,
                        changed_files=changed_files,
                        pkg=pkg,
                        platform_paths=platform_paths,
                    )
                    mech_ok = all(c.passed for c in last_mech_checks)

                    # Stage 1B: Single Cross-Family Independent QA (ONLY if mechanical checks pass)
                    if mech_ok:
                        last_qa = await self._run_single_independent_qa(
                            project_id=project_id,
                            execution_mode=execution_mode,
                            sandbox_dir=sandbox_dir,
                            pkg=pkg,
                            changed_files=changed_files,
                            producer_families=sorted(producer_families),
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

                    # Compute error fingerprint & apply circuit breaker
                    fp = compute_error_fingerprint(last_mech_checks, last_qa)
                    failed_msgs = [c.detail for c in last_mech_checks if not c.passed]
                    if last_qa and not last_qa.passed:
                        failed_msgs.extend(last_qa.defects or [last_qa.summary])
                    attempt_feedback = "；".join(failed_msgs) or "质检未通过"
                    error_summary = attempt_feedback

                    # Capture rejected file contents for next rework attempt
                    prior_contents = {}
                    for rel in changed_files:
                        p = sandbox_dir / rel
                        if p.exists() and p.is_file() and not rel.endswith(".wav"):
                            prior_contents[rel] = p.read_text(encoding="utf-8", errors="replace")[:12000]

                    for _, rec, is_targeted in active_tasks:
                        if is_targeted or not force_rework:
                            rec.rework_count += 1
                            rec.last_feedback = attempt_feedback
                            rec.status = "rework"
                            if fp and fp == rec.last_error_fingerprint:
                                rec.consecutive_same_error += 1
                            else:
                                rec.last_error_fingerprint = fp
                                rec.consecutive_same_error = 1
                            if rec.consecutive_same_error >= SAME_ERROR_BREAKER_THRESHOLD:
                                circuit_tripped = True

                    if circuit_tripped:
                        for _, rec, is_targeted in active_tasks:
                            if is_targeted or not force_rework:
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
                        error_summary=error_summary,
                        completed_at=utc_now_iso(),
                    )
                    l3.receipts.append(receipt)
                    if circuit_tripped:
                        l3.status = "BLOCKED"
                    l3 = self.projects.save_l3(project_id, l3)
                    return l3, receipt, False

                # Optional human manual review stop before merge
                if require_manual_review:
                    for spec, rec, is_targeted in active_tasks:
                        if is_targeted or not force_rework:
                            rec.status = "awaiting_manual_review"
                            rec.files_written = [f for f in changed_files if self._file_belongs_to_task(f, spec)] or list(changed_files)
                    l3.status = "AWAITING_MANUAL_REVIEW"
                    l3 = self.projects.save_l3(project_id, l3)
                    placeholder = MergeAndVerifyReceipt(
                        group_id=pkg.group_id,
                        wave_index=pkg.wave_index,
                        merged=False,
                        actual_minutes=round(max(0.05, (time.monotonic() - started) / 60.0), 3),
                        snapshot_version=0,
                        mechanical_checks=last_mech_checks,
                        independent_qa=last_qa,
                        produced_files=changed_files,
                        completed_at=utc_now_iso(),
                    )
                    return l3, placeholder, True

                # Stage 2: Serial Atomic Merge + Incremental asset_manifest + History Snapshot + 0-Token Seam Check
                async with self.locks.merge_lock(project_id):
                    snapshot_version = self._atomic_merge_and_snapshot(
                        project_id=project_id,
                        sandbox_dir=sandbox_dir,
                        workspace=workspace,
                        changed_files=changed_files,
                        pkg=pkg,
                        active_tasks=active_tasks,
                    )
                    seam_check = self._run_seam_check(workspace, engine_id)
                    preview = self._prepare_preview(engine, workspace, project_id)

                elapsed_min = round(max(0.05, (time.monotonic() - started) / 60.0), 3)
                l3.preview_ready = preview.ready
                l3.preview_url = preview.preview_url or (
                    self._preview_url(project_id, "index.html") if (workspace / "index.html").exists() else ""
                )
                l3.preview_key = preview.preview_key or compute_preview_key(workspace)

                receipt = MergeAndVerifyReceipt(
                    group_id=pkg.group_id,
                    wave_index=pkg.wave_index,
                    merged=True,
                    actual_minutes=elapsed_min,
                    snapshot_version=snapshot_version,
                    mechanical_checks=last_mech_checks,
                    independent_qa=last_qa,
                    seam_check=seam_check,
                    produced_files=changed_files,
                    preview_ready=l3.preview_ready,
                    preview_url=l3.preview_url,
                    circuit_breaker_tripped=False,
                    error_summary="" if seam_check.passed else seam_check.detail,
                    completed_at=utc_now_iso(),
                )
                l3.receipts.append(receipt)
                l3 = self.projects.save_l3(project_id, l3)

                self.event_bus.emit_event(
                    project_id=project_id,
                    layer="l3",
                    kind="l3_group_merged",
                    actor="L3 原子合流器",
                    title=f"已合流 · {pkg.title}",
                    message=f"产出 {len(changed_files)} 个文件（v{snapshot_version}），0-Token 接缝检查{'通过' if seam_check.passed else '存在告警'}。",
                    payload={
                        "group_id": pkg.group_id,
                        "files": changed_files,
                        "snapshot_version": snapshot_version,
                        "seam_passed": seam_check.passed,
                        "preview_key": l3.preview_key,
                    },
                )
                return l3, receipt, False
            finally:
                # Always clean up temporary sandbox so zero leftover dirs/handles remain
                safe_rmtree(sandbox_dir)

    def _file_belongs_to_task(self, rel_path: str, spec: Any) -> bool:
        return is_path_allowed(rel_path, list(spec.write_scopes or []))

    def _atomic_merge_and_snapshot(
        self,
        *,
        project_id: str,
        sandbox_dir: Path,
        workspace: Path,
        changed_files: list[str],
        pkg: WaveTaskPackage,
        active_tasks: list[tuple[Any, TaskExecutionRecord, bool]],
    ) -> int:
        workspace.mkdir(parents=True, exist_ok=True)
        highest_version = 1

        for rel in changed_files:
            rel_path = Path(rel)
            if _should_ignore_rel(rel_path.parts):
                continue
            src = sandbox_dir / rel_path
            dst = workspace / rel_path
            if not src.exists() or not src.is_file():
                continue
            if rel == "asset_manifest.json":
                existing = read_json_safe(dst)
                incoming = read_json_safe(src)
                merged = merge_asset_manifest_data(existing, incoming)
                atomic_write_text(dst, json.dumps(merged, ensure_ascii=False, indent=2) + "\n")
            else:
                atomic_copy_file(src, dst)

        # Deterministically wire HTML5 module scripts into index.html
        if (workspace / "index.html").exists():
            wire_html5_module_scripts(workspace / "index.html", workspace)

        # Persist per-task backup snapshot for one-click rollback
        for spec, rec, _ in active_tasks:
            task_files = [f for f in changed_files if self._file_belongs_to_task(f, spec)]
            if not task_files and spec.discipline == "foundation":
                task_files = list(changed_files)
            if not task_files:
                continue
            next_v = (max(rec.history_versions) + 1) if rec.history_versions else 1
            highest_version = max(highest_version, next_v)
            snap_dir = self.settings.history_dir / project_id / pkg.group_id / rec.task_id / f"v{next_v}"
            snap_dir.mkdir(parents=True, exist_ok=True)
            for rel in task_files:
                src = sandbox_dir / rel
                if src.exists() and src.is_file():
                    atomic_copy_file(src, snap_dir / rel)
            rec.current_version = next_v
            rec.history_versions.append(next_v)
            rec.files_written = sorted(set(task_files))
            rec.status = "merged"

        return highest_version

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

    def _produce_audio_assets(
        self,
        sandbox_dir: Path,
        pkg: WaveTaskPackage,
        spec: Any,
        rec: TaskExecutionRecord,
    ) -> None:
        manifest_path = sandbox_dir / "asset_manifest.json"
        target_ids = list(spec.asset_ids or [])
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

        preset_map = {
            "sfx_collect": "collect",
            "sfx_hit": "hit",
            "sfx_click": "click",
            "sfx_victory": "victory",
            "sfx_defeat": "defeat",
            "sfx_upgrade": "upgrade",
            "sfx_boss": "boss",
        }
        written: list[str] = []
        for aid in target_ids:
            safe_id = re.sub(r"[^a-zA-Z0-9_-]", "_", aid)
            rel_path = self._pick_scoped_path(spec.write_scopes, f"{audio_dir}/{safe_id}.wav", ".wav")
            preset = preset_map.get(aid, "collect" if "collect" in aid or "pickup" in aid else ("hit" if "hit" in aid else "click"))
            wav_bytes = synthesize_wav_bytes_safe(preset)
            atomic_write_bytes(sandbox_dir / rel_path, wav_bytes)
            update_manifest_entry(manifest_path, aid, rel_path, "wav", f"音效 {aid}")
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
    ) -> tuple[Any, str, str]:
        try:
            kwargs: dict[str, Any] = {
                "system_prompt": system_prompt,
                "user_prompt": user_prompt,
                "schema": schema,
            }
            if avoid_families:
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

        # Extract payload & provenance cleanly from LLMClient result
        if isinstance(result, tuple) and len(result) >= 2:
            data, meta = result[0], result[1]
            model_id = str(getattr(meta, "model_id", "") or (meta.get("model_id", "") if isinstance(meta, dict) else ""))
            family = str(getattr(meta, "family", "") or (meta.get("family", "") if isinstance(meta, dict) else ""))
            return data, model_id, family
        if hasattr(result, "data") and hasattr(result, "model_id"):
            return result.data, str(getattr(result, "model_id", "")), str(getattr(result, "family", ""))
        return result, str(getattr(result, "model_id", slot)), str(getattr(result, "family", ""))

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
    ) -> str:
        rework_section = ""
        if is_rework:
            excerpt = json.dumps(prior_contents, ensure_ascii=False)[:6000]
            rework_section = f"\n\n【必须修复的返工反馈】\n{attempt_feedback}\n\n【上一版被拒文件内容】\n{excerpt}\n请严格修复全部问题并保持原接口契约。"

        if spec.discipline in ("system", "foundation"):
            sys_prompt = "你是游策工作台 L3 程序系统工程师。只输出严格符合 schema 的合法可运行代码，遵守独占写域。"
            user_prompt = (
                f"项目：{project_name}\n想法：{idea_text}\n引擎：{engine_id}\n"
                f"任务：{spec.title}\n需求：{spec.requirement_summary}\n"
                f"允许写域：{spec.write_scopes}\n逻辑资产：{spec.asset_ids}\n"
                f"验收条款：{spec.acceptance_clauses}\n"
                f"相邻导出接口：{[i.model_dump() for i in pkg.adjacent_interfaces]}{rework_section}"
            )
            data, model_id, family = await self._call_llm_structured(
                project_id=project_id,
                slot="system_code",
                schema=GeneratedCodeOutput,
                system_prompt=sys_prompt,
                user_prompt=user_prompt,
            )
            payload = GeneratedCodeOutput.model_validate(data)
            rel_path = _normalize_rel_posix(payload.file_path)
            atomic_write_text(sandbox_dir / rel_path, payload.code)
            rec.model_used = model_id
            rec.files_written = [rel_path]
            return family

        if spec.discipline == "art":
            sys_prompt = "你是游策工作台 L3 SVG 矢量美术师。输出合法 XML SVG（含 viewBox 与有效矢量图元，严禁 <script>）。"
            user_prompt = (
                f"项目：{project_name}\n画风约束：{pkg.hard_constraints_summary}\n"
                f"任务：{spec.title}\n需求：{spec.requirement_summary}\n"
                f"目标 asset_ids：{spec.asset_ids}\n允许写域：{spec.write_scopes}\n"
                f"验收条款：{spec.acceptance_clauses}{rework_section}"
            )
            data, model_id, family = await self._call_llm_structured(
                project_id=project_id,
                slot="content_design",
                schema=GeneratedSvgOutput,
                system_prompt=sys_prompt,
                user_prompt=user_prompt,
            )
            payload = GeneratedSvgOutput.model_validate(data)
            rel_path = _normalize_rel_posix(payload.file_path)
            atomic_write_text(sandbox_dir / rel_path, payload.svg_markup)
            update_manifest_entry(sandbox_dir / "asset_manifest.json", payload.asset_id, rel_path, "svg", payload.label)
            rec.model_used = model_id
            rec.files_written = [rel_path]
            return family

        # Narrative
        sys_prompt = "你是游策工作台 L3 叙事文案策划。输出结构化中文角色名册、简报与界面提示 JSON。"
        user_prompt = (
            f"项目：{project_name}\n想法：{idea_text}\n任务：{spec.title}\n"
            f"需求：{spec.requirement_summary}\n允许写域：{spec.write_scopes}\n"
            f"验收条款：{spec.acceptance_clauses}{rework_section}"
        )
        data, model_id, family = await self._call_llm_structured(
            project_id=project_id,
            slot="content_design",
            schema=GeneratedNarrativeOutput,
            system_prompt=sys_prompt,
            user_prompt=user_prompt,
        )
        payload = GeneratedNarrativeOutput.model_validate(data)
        rel_path = _normalize_rel_posix(payload.file_path)
        atomic_write_text(
            sandbox_dir / rel_path,
            json.dumps(payload.model_dump(mode="json", exclude={"file_path"}), ensure_ascii=False, indent=2) + "\n",
        )
        rec.model_used = model_id
        rec.files_written = [rel_path]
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
            rec.files_written = [rel_path]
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
                code = _mock_core_game_js(project_name, idea_text)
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
            for aid in target_ids:
                safe_id = re.sub(r"[^a-zA-Z0-9_-]", "_", aid)
                rel_path = self._pick_scoped_path(spec.write_scopes, f"{art_dir}/{safe_id}.svg", ".svg")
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
        rel_path = self._pick_scoped_path(spec.write_scopes, default_name, ".json")
        payload = _mock_narrative_json(project_name, idea_text, pkg.is_pilot_slice)
        if is_rework and attempt_feedback:
            payload["rework_note"] = f"v{rec.rework_count}: {attempt_feedback[:120]}"
        atomic_write_text(sandbox_dir / rel_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        rec.files_written = [rel_path]

    def _run_mechanical_checks(
        self,
        *,
        sandbox_dir: Path,
        changed_files: list[str],
        pkg: WaveTaskPackage,
        platform_paths: list[str],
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

        # 3. SVG structure check
        svg_files = [f for f in changed_files if f.endswith(".svg")]
        svg_errors: list[str] = []
        for rel in svg_files:
            fp = sandbox_dir / rel
            if not fp.exists():
                continue
            ok, detail = _check_svg_file(fp)
            if not ok:
                svg_errors.append(detail)
        checks.append(
            MechanicalCheckItem(
                name="svg_structure_check",
                passed=len(svg_errors) == 0,
                detail="；".join(svg_errors) if svg_errors else f"已检查 {len(svg_files)} 个 SVG 文件结构完整。",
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
        return checks

    async def _run_single_independent_qa(
        self,
        *,
        project_id: str,
        execution_mode: str,
        sandbox_dir: Path,
        pkg: WaveTaskPackage,
        changed_files: list[str],
        producer_families: list[str],
    ) -> IndependentQAResult:
        if execution_mode == "real":
            excerpts: dict[str, str] = {}
            for rel in changed_files[:8]:
                fp = sandbox_dir / rel
                if fp.exists() and fp.is_file() and not rel.endswith(".wav"):
                    excerpts[rel] = fp.read_text(encoding="utf-8", errors="replace")[:2500]
            sys_prompt = "你是跨家族独立审校员，只对照实际产出文件与 L2 验收条款独立判卷。"
            user_prompt = (
                f"切片：{pkg.title} ({pkg.group_id})\n"
                f"验收条款：{pkg.acceptance_clauses}\n"
                f"变更文件：{changed_files}\n"
                f"文件内容摘要：{json.dumps(excerpts, ensure_ascii=False)[:9000]}"
            )
            data, model_id, family = await self._call_llm_structured(
                project_id=project_id,
                slot="independent_qa",
                schema=QAReviewOutput,
                system_prompt=sys_prompt,
                user_prompt=user_prompt,
                avoid_families=[f for f in producer_families if f not in ("deterministic", "mock")],
            )
            payload = QAReviewOutput.model_validate(data)
            cross_verified = bool(family) and family not in producer_families
            return IndependentQAResult(
                passed=payload.passed,
                reviewer_model_id=model_id,
                reviewer_family=family or "unknown",
                cross_family_verified=cross_verified,
                summary=payload.summary,
                defects=list(payload.defects),
                spec_defect_suspected=payload.spec_defect_suspected,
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
            group_id=pkg.group_id,
            wave_index=pkg.wave_index,
            merged=seam.passed,
            actual_minutes=0.05,
            snapshot_version=1,
            mechanical_checks=mech,
            seam_check=seam,
            preview_ready=l3.preview_ready,
            preview_url=l3.preview_url,
            error_summary="" if seam.passed else seam.detail,
            completed_at=utc_now_iso(),
        )
        l3.receipts.append(receipt)
        l3 = self.projects.save_l3(project_id, l3)
        return l3, receipt

    async def _do_final_verify(self, project_id: str) -> L3State:
        row, _, l2, l3 = self.projects.load_all(project_id)
        execution_mode = str(row.get("execution_mode") or "real")
        engine_id = l2.selected_engine or l3.engine_id or "html5_web"
        engine = self._get_engine_plugin(engine_id)
        workspace = self._workspace_dir(project_id, l3)
        workspace.mkdir(parents=True, exist_ok=True)

        # 1. Run real engine build & headless replay hard gate off the event loop
        scenarios_payload = [
            s.model_dump(mode="json") if hasattr(s, "model_dump") else s
            for s in l2.acceptance_scenarios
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

        # 2. Run 1x global independent_qa final playability review
        qa_passed = False
        qa_summary = ""
        if execution_mode == "real":
            artifacts = self.list_artifacts(project_id).items
            summary_list = [f"{a.rel_path} ({a.kind}, {a.size_bytes}B)" for a in artifacts[:40]]
            data, _, _ = await self._call_llm_structured(
                project_id=project_id,
                slot="independent_qa",
                schema=QAReviewOutput,
                system_prompt="你是独立总终验官。依据构建硬门与产出清单诚实判定是否具备可交付品质。",
                user_prompt=(
                    f"项目：{row['project_name']}\n引擎：{engine_id}\n"
                    f"硬门结果：{hard_gate_passed}\n硬门检查：{[c.model_dump() for c in build_checks]}\n"
                    f"产物清单：{summary_list}"
                ),
            )
            qa_payload = QAReviewOutput.model_validate(data)
            qa_passed = bool(qa_payload.passed)
            qa_summary = qa_payload.summary
            for defect in qa_payload.defects:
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

        # 3. Compute honest verdict_truth & release_ready
        release_ready = hard_gate_passed and qa_passed
        if execution_mode == "mock":
            verdict_truth: VerdictTruth = "mock"
        elif hard_gate_passed and qa_passed:
            verdict_truth = "real"
        else:
            verdict_truth = "none"

        preview = self._prepare_preview(engine, workspace, project_id)
        l3.preview_ready = preview.ready
        l3.preview_url = preview.preview_url or (
            self._preview_url(project_id, "index.html") if (workspace / "index.html").exists() else ""
        )
        l3.preview_key = preview.preview_key or compute_preview_key(workspace)

        l3.final_report = FinalVerificationReport(
            verdict_truth=verdict_truth,
            hard_gate_passed=hard_gate_passed,
            independent_qa_passed=qa_passed,
            release_ready=release_ready,
            build_checks=build_checks,
            qa_summary=qa_summary,
            blocking_issues=blocking_issues,
            verified_at=utc_now_iso(),
        )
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
                "blocking_issues": blocking_issues,
            },
        )
        return l3
