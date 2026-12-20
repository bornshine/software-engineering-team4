"""Deterministic ART (SVG) and AUD (16-bit PCM WAV) synthesizer for L3 execution.

Solves the structural gap where text LLMs cannot reliably emit binary WAV PCM or exact-palette/size SVG bytes:
- The LLM produces the declarative `index.yaml` intent (items, bindings, size_px, duration_sec).
- This module normalizes deterministic LLM mistakes (bare filenames, missing duration/size,
  missing trigger_event_ids bindings, missing reuse_group base_frame_id) and synthesizes
  valid, L1-compliant SVG and 16-bit mono PCM WAV files (peak <= 0.42 full scale, exact duration).
"""

from __future__ import annotations

import hashlib
import io
import math
import re
import struct
import wave
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import yaml

from se_contracts.check_registry import evaluate_art_state_pairs, parse_svg_structure
from se_contracts.hashing import compute_file_sha256
from se_contracts.schemas import ArtifactFile, ArtifactManifest, OrchestratorError
from se_contracts.write_scope import is_path_allowed

SIZE_RE = re.compile(r"(\d+)\s*[xX×]\s*(\d+)")
DEFAULT_PALETTE = ["#2B1B3D", "#E8C547", "#D94E4E", "#F4EFE6", "#5E8C61"]


# --- 结构化 state 枚举（P0-1 M05 量化门） -----------------------------------
# index.yaml 的 state 字段是状态语义的单一事实源：合成器按 state 枚举生成
# 可辨差异（独有元素/构图/色板映射，确定性），不再只靠 intent 关键词猜分支。
# 未知 state 不报错：按 state 名哈希生成确定性变体构图，保证不同 state 可辨。

ART_STATES = (
    "idle", "on", "off", "warn", "rewind", "burst", "locked", "unlocked",
    "open", "closed", "success", "fail", "empty", "half", "full",
    "charging", "hover", "pressed", "disabled", "damaged", "background", "beam",
)

_STATE_SYNONYMS = (
    ("disabled", ("disabled", "disable", "greyed", "grayed", "禁用")),
    ("damaged", ("damaged", "broken", "cracked", "destroyed", "破损", "损坏")),
    ("unlocked", ("unlocked", "unlock", "已解锁")),
    ("locked", ("locked", "lock", "锁定")),
    ("rewind", ("rewind", "cooldown", "pilot", "回档", "冷却")),
    ("warn", ("warn", "alert", "danger", "warning", "警告", "警报")),
    ("burst", ("burst", "dispel", "impact", "flash", "resolve", "shock", "pulse", "hit", "驱散", "命中", "爆裂")),
    ("success", ("success", "clear", "won", "complete", "成功", "胜利")),
    ("fail", ("fail", "error", "lost", "defeat", "失败")),
    ("charging", ("charging", "charge", "充能", "蓄力")),
    ("empty", ("empty", "depleted", "空")),
    ("full", ("full", "满")),
    ("half", ("half", "partial", "半")),
    ("hover", ("hover", "highlight", "悬停", "高亮")),
    ("pressed", ("pressed", "press", "down", "按下")),
    ("open", ("opened", "open", "开启", "打开")),
    ("closed", ("closed", "close", "shut", "关闭")),
    ("off", ("_off", "off_", "off", "inactive", "extinguish", "ember", "outline", "dark", "熄", "暗")),
    ("on", ("_on", "on_", "active", "enabled", "lit", "亮", "开启状态")),
    ("background", ("background", "backdrop", "scene_bg", "sky", "背景")),
    ("beam", ("beam", "cone", "volume", "flare", "ray", "light", "光束")),
    ("idle", ("idle", "default", "normal", "待机", "默认")),
)


def normalize_art_state(raw: Any) -> Optional[str]:
    """把 index 的 state 字段规范化为枚举值；未知 state 返回其 slug（变体构图）。"""
    if raw is None:
        return None
    text = str(raw).strip().lower().replace("-", "_").replace(" ", "_")
    if not text:
        return None
    if text in ART_STATES:
        return text
    for canonical, keys in _STATE_SYNONYMS:
        if any(k in text for k in keys):
            return canonical
    slug = re.sub(r"[^a-z0-9_]+", "_", text).strip("_")
    return slug or None


def infer_art_state(item: Dict[str, Any]) -> Optional[str]:
    """state 单一事实源：优先显式 state/state_id 字段，其次 asset_id/intent 推断。"""
    for key in ("state", "state_id", "variant", "linked_state_id"):
        state = normalize_art_state(item.get(key))
        if state:
            return state
    meta = f"{item.get('asset_id') or ''} {item.get('name') or ''} {item.get('intent') or ''}".lower()
    for canonical, keys in _STATE_SYNONYMS:
        if canonical == "idle":
            continue
        if any(k in meta for k in keys):
            return canonical
    return None


def _state_palette(colors: List[str], state: str) -> Tuple[str, str, str, str]:
    """色板映射：按 state 在枚举中的位置确定性轮换主/辅/高光色角色。"""
    bg = colors[0]
    rest = colors[1:] or colors
    if state in ART_STATES:
        idx = ART_STATES.index(state)
    else:
        idx = int(hashlib.sha256(state.encode("utf-8")).hexdigest()[:4], 16)
    primary = rest[idx % len(rest)]
    accent = rest[(idx + 1) % len(rest)]
    highlight = rest[(idx + 2) % len(rest)]
    return bg, primary, accent, highlight


def _state_svg_lines(state: str, w: int, h: int, colors: List[str],
                     px: int, py: int) -> List[str]:
    """按 state 生成独有元素/构图；on/off/rewind/burst/beam/background 沿用既有几何。"""
    bg, primary, accent, highlight = _state_palette(colors, state)
    cx, cy = w // 2, h // 2
    r = max(6, min(w, h) // 4)
    body = (
        f'  <rect x="{max(2, w // 8)}" y="{max(2, h // 8)}" width="{max(4, w * 3 // 4)}" '
        f'height="{max(4, h * 3 // 4)}" rx="{max(2, min(w, h) // 16)}" '
        f'fill="{primary}" fill-opacity="0.72" stroke="{accent}" stroke-width="2" />'
    )
    if state == "background":
        horizon = int(h * 0.62)
        return [
            f'  <rect x="0" y="0" width="{w}" height="{h}" fill="{bg}" />',
            f'  <rect x="0" y="{horizon}" width="{w}" height="{max(1, h - horizon)}" fill="{primary}" opacity="0.28" />',
            f'  <circle cx="{int(w * 0.78)}" cy="{int(h * 0.24)}" r="{max(6, min(w, h) // 10)}" fill="{highlight}" opacity="0.85" />',
        ]
    if state in ("on", "beam"):
        lines = [
            f'  <polygon points="{px},{max(0, py - max(4, h // 32))} {w},{max(4, int(h * 0.06))} '
            f'{w},{min(h - 4, int(h * 0.94))} {px},{min(h, py + max(4, h // 32))}" fill="{primary}" opacity="0.22" />',
            f'  <polygon points="{px},{max(0, py - max(2, h // 96))} {w},{int(h * 0.42)} '
            f'{w},{int(h * 0.58)} {px},{min(h, py + max(2, h // 96))}" fill="{highlight}" opacity="0.78" />',
            f'  <circle cx="{px}" cy="{py}" r="{max(4, min(w, h) // 24)}" fill="{highlight}" opacity="0.90" />',
        ]
        if state == "on":
            # on 的独有元素：自光源发出的放射线（beam 只有光锥体积）
            ray = max(10, min(w, h) // 3)
            for k in range(6):
                ang = math.radians(-75 + k * 30)
                lines.append(
                    f'  <line x1="{px}" y1="{py}" x2="{int(px + ray * math.cos(ang))}" '
                    f'y2="{int(py + ray * math.sin(ang))}" stroke="{highlight}" stroke-width="2" />'
                )
        return lines
    if state == "off":
        return [
            f'  <polygon points="{px},{max(2, py - max(4, h // 24))} {int(w * 0.85)},{max(4, int(h * 0.18))} '
            f'{int(w * 0.85)},{min(h - 4, int(h * 0.82))} {px},{min(h - 2, py + max(4, h // 24))}" '
            f'fill="none" stroke="{accent}" stroke-width="2" stroke-dasharray="14 10" opacity="0.65" />',
            f'  <circle cx="{px}" cy="{py}" r="{max(4, min(w, h) // 32)}" fill="none" stroke="{accent}" stroke-width="2" stroke-dasharray="5 4" />',
        ]
    if state == "rewind":
        r_out = max(10, min(w, h) // 3)
        r_in = max(5, r_out // 2)
        return [
            f'  <circle cx="{px}" cy="{py}" r="{r_out}" fill="none" stroke="{accent}" stroke-width="3" stroke-dasharray="10 6" opacity="0.85" />',
            f'  <circle cx="{px}" cy="{py}" r="{r_in}" fill="{primary}" fill-opacity="0.35" stroke="{primary}" stroke-width="2" />',
            f'  <line x1="{max(0, px - r_out)}" y1="{py}" x2="{min(w, px + r_out)}" y2="{py}" stroke="{accent}" stroke-width="2" />',
            f'  <line x1="{px}" y1="{max(0, py - r_out)}" x2="{px}" y2="{min(h, py + r_out)}" stroke="{accent}" stroke-width="2" />',
            f'  <circle cx="{px}" cy="{py}" r="{max(3, r_in // 3)}" fill="{accent}" />',
        ]
    if state == "burst":
        r_ring = max(12, int(min(w, h) * 0.36))
        r_mid = max(8, int(min(w, h) * 0.22))
        lines = [
            f'  <circle cx="{cx}" cy="{cy}" r="{r_ring}" fill="none" stroke="{primary}" stroke-width="4" stroke-dasharray="16 8" opacity="0.72" />',
            f'  <circle cx="{cx}" cy="{cy}" r="{r_mid}" fill="{accent}" fill-opacity="0.32" stroke="{accent}" stroke-width="2" />',
            f'  <circle cx="{cx}" cy="{cy}" r="{max(4, r_mid // 3)}" fill="{highlight}" opacity="0.95" />',
        ]
        for k in range(8):
            ang = math.radians(k * 45)
            lines.append(
                f'  <line x1="{int(cx + r_mid * math.cos(ang))}" y1="{int(cy + r_mid * math.sin(ang))}" '
                f'x2="{int(cx + r_ring * 1.25 * math.cos(ang))}" y2="{int(cy + r_ring * 1.25 * math.sin(ang))}" '
                f'stroke="{highlight}" stroke-width="3" />'
            )
        return lines
    if state == "warn":
        return [
            f'  <polygon points="{cx},{max(4, h // 10)} {min(w - 4, int(w * 0.9))},{int(h * 0.88)} '
            f'{max(4, int(w * 0.1))},{int(h * 0.88)}" fill="{primary}" fill-opacity="0.85" stroke="{accent}" stroke-width="3" />',
            f'  <rect x="{cx - max(2, w // 40)}" y="{int(h * 0.38)}" width="{max(4, w // 20)}" height="{int(h * 0.3)}" fill="{bg}" />',
            f'  <circle cx="{cx}" cy="{int(h * 0.78)}" r="{max(3, min(w, h) // 24)}" fill="{bg}" />',
        ]
    if state in ("locked", "unlocked"):
        shackle = (
            f'  <path d="M {cx - r} {int(h * 0.42)} L {cx - r} {int(h * 0.3)} '
            f'A {r} {r} 0 0 1 {cx + r} {int(h * 0.3)} L {cx + r} {int(h * 0.42)}" '
            f'fill="none" stroke="{accent}" stroke-width="4" />'
            if state == "locked" else
            f'  <polyline points="{cx - r},{int(h * 0.42)} {cx - r},{int(h * 0.24)} '
            f'{cx + int(r * 0.4)},{int(h * 0.14)} {cx + r},{int(h * 0.3)}" '
            f'fill="none" stroke="{accent}" stroke-width="4" />'
        )
        lines = [
            shackle,
            f'  <rect x="{cx - int(r * 1.3)}" y="{int(h * 0.42)}" width="{int(r * 2.6)}" height="{int(h * 0.44)}" '
            f'rx="{max(2, r // 4)}" fill="{primary}" stroke="{accent}" stroke-width="2" />',
            f'  <circle cx="{cx}" cy="{int(h * 0.6)}" r="{max(3, r // 3)}" fill="{bg}" />',
            f'  <rect x="{cx - max(2, r // 8)}" y="{int(h * 0.6)}" width="{max(4, r // 4)}" height="{int(h * 0.14)}" fill="{bg}" />',
        ]
        if state == "unlocked":
            lines.append(
                f'  <line x1="{cx + r}" y1="{int(h * 0.3)}" x2="{min(w - 4, cx + int(r * 1.8))}" '
                f'y2="{int(h * 0.16)}" stroke="{highlight}" stroke-width="3" stroke-dasharray="6 4" />'
            )
        return lines
    if state in ("open", "closed"):
        frame = (
            f'  <rect x="{int(w * 0.28)}" y="{int(h * 0.08)}" width="{int(w * 0.44)}" height="{int(h * 0.84)}" '
            f'fill="none" stroke="{accent}" stroke-width="3" />'
        )
        if state == "open":
            return [
                frame,
                f'  <polygon points="{int(w * 0.28)},{int(h * 0.08)} {int(w * 0.08)},{int(h * 0.2)} '
                f'{int(w * 0.08)},{int(h * 0.92)} {int(w * 0.28)},{int(h * 0.92)}" fill="{primary}" fill-opacity="0.8" />',
                f'  <circle cx="{int(w * 0.14)}" cy="{cy}" r="{max(3, min(w, h) // 28)}" fill="{highlight}" />',
                f'  <rect x="{int(w * 0.36)}" y="{int(h * 0.16)}" width="{int(w * 0.28)}" height="{int(h * 0.68)}" fill="{highlight}" opacity="0.35" />',
            ]
        return [
            frame,
            f'  <rect x="{int(w * 0.32)}" y="{int(h * 0.12)}" width="{int(w * 0.36)}" height="{int(h * 0.76)}" fill="{primary}" />',
            f'  <line x1="{cx}" y1="{int(h * 0.12)}" x2="{cx}" y2="{int(h * 0.88)}" stroke="{accent}" stroke-width="2" />',
            f'  <circle cx="{int(w * 0.62)}" cy="{cy}" r="{max(3, min(w, h) // 28)}" fill="{highlight}" />',
        ]
    if state == "success":
        return [
            f'  <circle cx="{cx}" cy="{cy}" r="{r}" fill="none" stroke="{primary}" stroke-width="4" />',
            f'  <polyline points="{cx - int(r * 0.55)},{cy} {cx - int(r * 0.15)},{cy + int(r * 0.45)} '
            f'{cx + int(r * 0.6)},{cy - int(r * 0.5)}" fill="none" stroke="{highlight}" stroke-width="5" />',
        ]
    if state == "fail":
        return [
            f'  <circle cx="{cx}" cy="{cy}" r="{r}" fill="none" stroke="{accent}" stroke-width="3" stroke-dasharray="8 6" />',
            f'  <line x1="{cx - int(r * 0.55)}" y1="{cy - int(r * 0.55)}" x2="{cx + int(r * 0.55)}" y2="{cy + int(r * 0.55)}" stroke="{accent}" stroke-width="5" />',
            f'  <line x1="{cx + int(r * 0.55)}" y1="{cy - int(r * 0.55)}" x2="{cx - int(r * 0.55)}" y2="{cy + int(r * 0.55)}" stroke="{accent}" stroke-width="5" />',
        ]
    if state in ("empty", "half", "full", "charging"):
        level = {"empty": 0.1, "half": 0.5, "full": 0.9, "charging": 0.5}[state]
        inner_h = int(h * 0.72 * level)
        lines = [
            f'  <rect x="{int(w * 0.3)}" y="{int(h * 0.14)}" width="{int(w * 0.4)}" height="{int(h * 0.72)}" '
            f'fill="none" stroke="{accent}" stroke-width="3" />',
            f'  <rect x="{int(w * 0.33)}" y="{int(h * 0.86) - inner_h}" width="{int(w * 0.34)}" '
            f'height="{max(2, inner_h)}" fill="{primary}" opacity="0.85" />',
        ]
        if state == "full":
            lines.append(
                f'  <polyline points="{int(w * 0.33)},{int(h * 0.22)} {int(w * 0.45)},{int(h * 0.17)} '
                f'{int(w * 0.56)},{int(h * 0.22)} {int(w * 0.67)},{int(h * 0.17)}" fill="none" stroke="{highlight}" stroke-width="3" />'
            )
        if state == "charging":
            lines.append(
                f'  <polygon points="{cx + int(r * 0.25)},{int(h * 0.2)} {cx - int(r * 0.35)},{int(h * 0.52)} '
                f'{cx},{int(h * 0.52)} {cx - int(r * 0.25)},{int(h * 0.8)} {cx + int(r * 0.4)},{int(h * 0.44)} '
                f'{cx + int(r * 0.05)},{int(h * 0.44)}" fill="{highlight}" />'
            )
        return lines
    if state == "hover":
        return [
            f'  <ellipse cx="{cx}" cy="{int(h * 0.88)}" rx="{int(w * 0.32)}" ry="{max(3, h // 24)}" fill="{accent}" opacity="0.35" />',
            f'  <rect x="{max(2, w // 8)}" y="{max(2, h // 16)}" width="{max(4, w * 3 // 4)}" height="{int(h * 0.62)}" '
            f'rx="{max(2, min(w, h) // 16)}" fill="{primary}" fill-opacity="0.85" stroke="{highlight}" stroke-width="3" />',
            f'  <circle cx="{cx}" cy="{int(h * 0.37)}" r="{max(3, min(w, h) // 8)}" fill="{highlight}" />',
        ]
    if state == "pressed":
        return [
            body,
            f'  <rect x="{int(w * 0.24)}" y="{int(h * 0.24)}" width="{int(w * 0.52)}" height="{int(h * 0.52)}" '
            f'fill="{accent}" fill-opacity="0.55" stroke="{bg}" stroke-width="2" />',
            f'  <circle cx="{cx}" cy="{cy}" r="{max(3, min(w, h) // 10)}" fill="{bg}" />',
        ]
    if state == "disabled":
        return [
            body,
            f'  <line x1="{int(w * 0.14)}" y1="{int(h * 0.86)}" x2="{int(w * 0.86)}" y2="{int(h * 0.14)}" stroke="{accent}" stroke-width="5" />',
            f'  <circle cx="{cx}" cy="{cy}" r="{max(3, min(w, h) // 9)}" fill="none" stroke="{bg}" stroke-width="3" />',
        ]
    if state == "damaged":
        return [
            body,
            f'  <polyline points="{int(w * 0.3)},{int(h * 0.12)} {int(w * 0.46)},{int(h * 0.36)} '
            f'{int(w * 0.38)},{int(h * 0.52)} {int(w * 0.58)},{int(h * 0.74)} {int(w * 0.5)},{int(h * 0.88)}" '
            f'fill="none" stroke="{bg}" stroke-width="3" />',
            f'  <polygon points="{int(w * 0.86)},{int(h * 0.12)} {int(w * 0.86)},{int(h * 0.4)} {int(w * 0.62)},{int(h * 0.12)}" fill="{bg}" />',
        ]
    if state == "idle":
        return [body, f'  <circle cx="{cx}" cy="{cy}" r="{max(3, min(w, h) // 7)}" fill="{accent}" />']
    # 未知 state：哈希确定性变体（多边形边数/辐条数/底点数/转角均由 state 名决定）
    seed = int(hashlib.sha256(state.encode("utf-8")).hexdigest()[:8], 16)
    sides = 3 + seed % 5
    spokes = 3 + (seed >> 3) % 6
    dots = 1 + (seed >> 6) % 4
    rot = (seed % 72) * 5
    pts = " ".join(
        f"{int(cx + r * math.cos(math.radians(rot + k * 360 / sides)))},"
        f"{int(cy + r * math.sin(math.radians(rot + k * 360 / sides)))}"
        for k in range(sides)
    )
    lines = [f'  <polygon points="{pts}" fill="{primary}" fill-opacity="0.8" stroke="{accent}" stroke-width="2" />']
    for k in range(spokes):
        ang = math.radians(rot + k * 360 / spokes)
        lines.append(
            f'  <line x1="{cx}" y1="{cy}" x2="{int(cx + r * 1.45 * math.cos(ang))}" '
            f'y2="{int(cy + r * 1.45 * math.sin(ang))}" stroke="{highlight}" stroke-width="2" />'
        )
    for k in range(dots):
        lines.append(
            f'  <circle cx="{int(w * (0.2 + 0.6 * (k + 1) / (dots + 1)))}" cy="{int(h * 0.92)}" '
            f'r="{max(2, min(w, h) // 40)}" fill="{accent}" />'
        )
    return lines



def synthesize_wav_bytes(
    *,
    duration_sec: float = 1.2,
    freq_hz: float = 440.0,
    freq_end_hz: float | None = None,
    drift_period_sec: float | None = None,
    sample_rate: int = 16000,
    peak_ratio: float = 0.42,
) -> bytes:
    """Generate a valid, non-clipping 16-bit mono PCM WAV matching exact duration_sec."""
    dur = max(0.1, min(30.0, float(duration_sec)))
    amp = int(32767 * max(0.05, min(0.85, peak_ratio)))
    n_frames = max(1, int(round(dur * sample_rate)))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        fade = max(1, min(n_frames // 10, int(0.02 * sample_rate)))
        frames = bytearray()
        phase = 0.0
        for i in range(n_frames):
            env = 1.0
            if i < fade:
                env = i / fade
            elif i > n_frames - fade:
                env = max(0.0, (n_frames - i) / fade)
            if freq_end_hz and drift_period_sec:
                phase_t = i / sample_rate
                inst = (freq_hz + freq_end_hz) / 2 + (freq_end_hz - freq_hz) / 2 * math.sin(2.0 * math.pi * phase_t / drift_period_sec - math.pi / 2)
                # integrate instantaneous frequency numerically via cumulative phase
                phase += 2.0 * math.pi * inst / sample_rate
                sample = int(amp * env * math.sin(phase))
            else:
                sample = int(amp * env * math.sin(2.0 * math.pi * freq_hz * i / sample_rate))
            sample = max(-32766, min(32766, sample))
            frames.extend(struct.pack("<h", sample))
        wf.writeframes(bytes(frames))
    return buf.getvalue()


def _parse_pivot_px(raw: Any, width: int, height: int) -> Optional[Tuple[int, int]]:
    if isinstance(raw, (list, tuple)) and len(raw) == 2:
        try:
            px = max(0, min(width, int(round(float(raw[0])))))
            py = max(0, min(height, int(round(float(raw[1])))))
            return px, py
        except (TypeError, ValueError):
            pass
    return None


def synthesize_svg_bytes(
    *,
    asset_id: str,
    width: int,
    height: int,
    palette: List[str],
    label: str = "",
    kind: str = "sprite",
    intent: str = "",
    pivot_px: Optional[Tuple[int, int]] = None,
    state: Optional[str] = None,
) -> bytes:
    """Generate a deterministic, palette-locked, transparent-by-default SVG with distinct state geometry.

    state 为结构化枚举（见 ART_STATES / normalize_art_state）：给出时按 state
    生成独有元素/构图/色板映射；缺省时沿用 asset_id/intent 关键词旧分支。
    """
    w = max(8, int(width))
    h = max(8, int(height))
    colors = [c.upper() for c in palette if re.fullmatch(r"#[0-9A-Fa-f]{6}", str(c).strip())] or list(DEFAULT_PALETTE)
    seed = int(hashlib.sha256(asset_id.encode("utf-8")).hexdigest()[:8], 16)
    bg = colors[0]
    primary = colors[min(1, len(colors) - 1)]
    accent = colors[min(2, len(colors) - 1)] if len(colors) > 2 else primary
    highlight = colors[seed % len(colors)]

    low_meta = f"{asset_id} {kind} {intent}".lower()
    is_bg = any(k in low_meta for k in ("background", "backdrop", "scene_bg", "sky"))
    is_off = any(k in low_meta for k in ("_off", "off_", "broken", "outline", "ember", "inactive", "extinguish", "熄灯", "暗"))
    is_rewind = any(k in low_meta for k in ("rewind", "pilot", "lock", "warn", "alert", "cooldown", "回档", "锁定"))
    is_burst = any(k in low_meta for k in ("dispel", "hit", "burst", "impact", "flash", "resolve", "shock", "pulse", "驱散", "命中", "爆裂"))
    is_beam = any(k in low_meta for k in ("beam", "cone", "light", "volume", "flare", "ray"))

    px = pivot_px[0] if pivot_px else max(8, int(w * 0.08))
    py = pivot_px[1] if pivot_px else (h // 2)
    px = max(0, min(w, px))
    py = max(0, min(h, py))
    safe_label = re.sub(r"[<>&\"']", "", (label or asset_id))[:32]
    lines = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 {w} {h}">',
        f"  <title>{safe_label}</title>",
    ]
    canonical_state = normalize_art_state(state)
    if canonical_state:
        lines.extend(_state_svg_lines(canonical_state, w, h, colors, px, py))
        lines.append("</svg>\n")
        return "\n".join(lines).encode("utf-8")
    # intent 结构分支（2026-12-21 M05 实证）：无 state 的不同资产（门框/门板/符文）
    # 此前全落 else 通用 rect+circle 模板，index intent 声明的中空/凹槽/符文结构
    # 几何上不存在，被 L2 QA 正确打回。按 intent 关键词生成可辨结构几何；
    # 顺序符文>门框>门板（门框 intent 常提及门板滑动空间、符文 intent 常提及门板）。
    cx, cy = w // 2, h // 2
    if any(k in low_meta for k in ("符文", "rune", "glyph", "铭文")):
        r = max(8, min(w, h) // 3)
        lines.append(f'  <polygon points="{cx},{cy - r} {cx + r},{cy} {cx},{cy + r} {cx - r},{cy}" fill="none" stroke="{accent}" stroke-width="3" />')
        lines.append(f'  <circle cx="{cx}" cy="{cy}" r="{max(4, r // 2)}" fill="{primary}" fill-opacity="0.45" stroke="{primary}" stroke-width="2" />')
        lines.append(f'  <line x1="{cx}" y1="{cy - r}" x2="{cx}" y2="{cy + r}" stroke="{highlight}" stroke-width="2" />')
        lines.append(f'  <line x1="{cx - r}" y1="{cy}" x2="{cx + r}" y2="{cy}" stroke="{highlight}" stroke-width="2" />')
        lines.append(f'  <circle cx="{cx}" cy="{cy}" r="{max(3, r // 5)}" fill="{accent}" />')
        lines.append("</svg>\n")
        return "\n".join(lines).encode("utf-8")
    if any(k in low_meta for k in ("门框", "frame", "门洞", "滑槽")):
        # 中空门框：外框粗描边 + 内洞透明（fill none）+ 两侧滑槽线，预留门板空间
        inset = max(6, min(w, h) // 10)
        lines.append(f'  <rect x="{inset // 2}" y="{inset // 2}" width="{w - inset}" height="{h - inset}" rx="{max(2, min(w, h) // 24)}" fill="none" stroke="{primary}" stroke-width="{max(4, min(w, h) // 16)}" />')
        lines.append(f'  <rect x="{inset * 2}" y="{inset * 2}" width="{max(4, w - inset * 4)}" height="{max(4, h - inset * 3)}" fill="none" stroke="{accent}" stroke-width="2" stroke-dasharray="8 5" />')
        for sx in (inset, w - inset):
            lines.append(f'  <line x1="{sx}" y1="{inset * 2}" x2="{sx}" y2="{h - inset}" stroke="{highlight}" stroke-width="3" />')
        lines.append(f'  <rect x="{inset // 2}" y="{h - inset}" width="{w - inset}" height="{max(3, inset // 2)}" fill="{accent}" />')
        lines.append("</svg>\n")
        return "\n".join(lines).encode("utf-8")
    if any(k in low_meta for k in ("门板", "panel", "凹槽", "groove", "石门", "door")):
        # 门板：实心板体 + 横向凹槽（多条横线）+ 把手圆，区别于门框中空
        inset = max(4, min(w, h) // 14)
        lines.append(f'  <rect x="{inset}" y="{inset}" width="{w - inset * 2}" height="{h - inset * 2}" rx="{max(2, min(w, h) // 20)}" fill="{primary}" fill-opacity="0.85" stroke="{accent}" stroke-width="3" />')
        grooves = 4
        for i in range(grooves):
            gy = int(h * (0.22 + 0.56 * i / max(1, grooves - 1)))
            lines.append(f'  <line x1="{inset * 2}" y1="{gy}" x2="{w - inset * 2}" y2="{gy}" stroke="{bg}" stroke-width="{max(2, min(w, h) // 40)}" />')
            lines.append(f'  <line x1="{inset * 2}" y1="{gy + max(2, min(w, h) // 40)}" x2="{w - inset * 2}" y2="{gy + max(2, min(w, h) // 40)}" stroke="{highlight}" stroke-width="1" opacity="0.7" />')
        lines.append(f'  <circle cx="{int(w * 0.78)}" cy="{cy}" r="{max(4, min(w, h) // 18)}" fill="none" stroke="{accent}" stroke-width="3" />')
        lines.append("</svg>\n")
        return "\n".join(lines).encode("utf-8")
    if is_bg:
        lines.append(f'  <rect x="0" y="0" width="{w}" height="{h}" fill="{bg}" />')
        horizon = int(h * 0.62)
        lines.append(f'  <rect x="0" y="{horizon}" width="{w}" height="{max(1, h - horizon)}" fill="{primary}" opacity="0.28" />')
    elif is_off:
        lines.append(
            f'  <polygon points="{px},{max(2, py - max(4, h // 24))} {int(w * 0.85)},{max(4, int(h * 0.18))} '
            f'{int(w * 0.85)},{min(h - 4, int(h * 0.82))} {px},{min(h - 2, py + max(4, h // 24))}" '
            f'fill="none" stroke="{accent}" stroke-width="2" stroke-dasharray="14 10" opacity="0.65" />'
        )
        lines.append(f'  <circle cx="{px}" cy="{py}" r="{max(4, min(w, h) // 32)}" fill="none" stroke="{accent}" stroke-width="2" stroke-dasharray="5 4" />')
    elif is_rewind:
        r_out = max(10, min(w, h) // 3)
        r_in = max(5, r_out // 2)
        lines.append(f'  <circle cx="{px}" cy="{py}" r="{r_out}" fill="none" stroke="{accent}" stroke-width="3" stroke-dasharray="10 6" opacity="0.85" />')
        lines.append(f'  <circle cx="{px}" cy="{py}" r="{r_in}" fill="{primary}" fill-opacity="0.35" stroke="{primary}" stroke-width="2" />')
        lines.append(f'  <line x1="{max(0, px - r_out)}" y1="{py}" x2="{min(w, px + r_out)}" y2="{py}" stroke="{accent}" stroke-width="2" />')
        lines.append(f'  <line x1="{px}" y1="{max(0, py - r_out)}" x2="{px}" y2="{min(h, py + r_out)}" stroke="{accent}" stroke-width="2" />')
        lines.append(f'  <circle cx="{px}" cy="{py}" r="{max(3, r_in // 3)}" fill="{accent}" />')
    elif is_burst:
        cx, cy = w // 2, h // 2
        r_ring = max(12, int(min(w, h) * 0.36))
        r_mid = max(8, int(min(w, h) * 0.22))
        lines.append(f'  <circle cx="{cx}" cy="{cy}" r="{r_ring}" fill="none" stroke="{primary}" stroke-width="4" stroke-dasharray="16 8" opacity="0.72" />')
        lines.append(f'  <circle cx="{cx}" cy="{cy}" r="{r_mid}" fill="{accent}" fill-opacity="0.32" stroke="{accent}" stroke-width="2" />')
        lines.append(f'  <circle cx="{cx}" cy="{cy}" r="{max(4, r_mid // 3)}" fill="{highlight}" opacity="0.95" />')
    elif is_beam:
        lines.append(
            f'  <polygon points="{px},{max(0, py - max(4, h // 32))} {w},{max(4, int(h * 0.06))} '
            f'{w},{min(h - 4, int(h * 0.94))} {px},{min(h, py + max(4, h // 32))}" '
            f'fill="{primary}" opacity="0.22" />'
        )
        lines.append(
            f'  <polygon points="{px},{max(0, py - max(2, h // 96))} {w},{int(h * 0.42)} '
            f'{w},{int(h * 0.58)} {px},{min(h, py + max(2, h // 96))}" '
            f'fill="{highlight}" opacity="0.78" />'
        )
        lines.append(f'  <circle cx="{px}" cy="{py}" r="{max(4, min(w, h) // 24)}" fill="{highlight}" opacity="0.90" />')
    else:
        lines.append(
            f'  <rect x="{max(2, w // 12)}" y="{max(2, h // 12)}" width="{max(4, w - w // 6)}" '
            f'height="{max(4, h - h // 6)}" rx="{max(2, min(w, h) // 16)}" fill="{primary}" fill-opacity="0.72" stroke="{accent}" stroke-width="2" />'
        )
        lines.append(f'  <circle cx="{px}" cy="{py}" r="{max(3, min(w, h) // 6)}" fill="{accent}" />')
    lines.append("</svg>\n")
    return "\n".join(lines).encode("utf-8")


def _parse_size_px(raw: Any, fallback: Tuple[int, int] = (128, 128)) -> Tuple[int, int]:
    if isinstance(raw, (list, tuple)) and len(raw) == 2:
        try:
            return max(8, int(raw[0])), max(8, int(raw[1]))
        except (TypeError, ValueError):
            pass
    if isinstance(raw, str):
        m = SIZE_RE.search(raw)
        if m:
            return max(8, int(m.group(1))), max(8, int(m.group(2)))
    return fallback


def _normalize_rel_path(raw_file: str, base_scope: str, default_name: str) -> str:
    prefix = base_scope.replace("\\", "/").rstrip("/") + "/"
    cleaned = str(raw_file or "").replace("\\", "/").strip().lstrip("./")
    if not cleaned:
        return f"{prefix}{default_name}"
    if "/" not in cleaned:
        return f"{prefix}{cleaned}"
    if cleaned.startswith(prefix):
        return cleaned
    return f"{prefix}{Path(cleaned).name}"



# --- 逐项合成 API（P0-1：单项缺失/不合格只合成该项） -----------------------
# 旧口径在 ai.py 侧是「manifest 有任意 .svg/.png/.wav 就全组绕开合成」，
# 模型手写一件 SVG 即可让其余缺失/同构件全部漏检。逐项口径：每项先验
# 模型已产文件（存在/可解析/尺寸/色板，ART 还要过同组 state 结构差异门），
# 合格保留、不合格只合成该项；materialize_assets 可无条件调用。

_ART_KEEP_SUFFIXES = {".svg", ".png", ".jpg", ".jpeg", ".webp"}
_SVG_DIM_RE = re.compile(r'\b(?:width|height)\s*=\s*"([0-9]+(?:\.[0-9]+)?)(?:px)?"')
_HEX_RE = re.compile(r"#[0-9A-Fa-f]{6}\b")


def _detect_svg_dims(svg_text: str) -> Optional[Tuple[int, int]]:
    w = re.search(r'\bwidth\s*=\s*"([0-9]+(?:\.[0-9]+)?)(?:px)?"', svg_text)
    h = re.search(r'\bheight\s*=\s*"([0-9]+(?:\.[0-9]+)?)(?:px)?"', svg_text)
    if w and h:
        return int(round(float(w.group(1)))), int(round(float(h.group(1))))
    vb = re.search(r'\bviewBox\s*=\s*"\s*[-0-9.]+\s+[-0-9.]+\s+([0-9.]+)\s+([0-9.]+)\s*"', svg_text)
    if vb:
        return int(round(float(vb.group(1)))), int(round(float(vb.group(2))))
    return None


def svg_item_qualifies(path: Path, expected_wh: Tuple[int, int],
                       palette: List[str]) -> Tuple[bool, List[str]]:
    """模型手写 SVG 是否合格（可解析/尺寸一致/色板内）；不合格给出原因。"""
    reasons: List[str] = []
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError as exc:
        return False, [f"无法读取: {exc}"]
    if parse_svg_structure(text) is None:
        reasons.append("SVG 无法解析为合法 XML")
    actual = _detect_svg_dims(text)
    if actual is not None and actual != expected_wh:
        reasons.append(f"实际尺寸 {list(actual)} 与声明 {list(expected_wh)} 不符")
    if palette:
        illegal = {c.upper() for c in _HEX_RE.findall(text)} - {c.upper() for c in palette}
        if illegal:
            reasons.append(f"色板外颜色: {sorted(illegal)}")
    return not reasons, reasons


def wav_item_qualifies(path: Path, duration_sec: float) -> Tuple[bool, List[str]]:
    """模型手写 WAV 是否合格（可解码/时长偏差 ≤0.5s/不削波）。"""
    try:
        with wave.open(str(path), "rb") as wf:
            rate, n_frames, width, channels = (
                wf.getframerate(), wf.getnframes(), wf.getsampwidth(), wf.getnchannels())
            raw = wf.readframes(n_frames)
    except Exception as exc:
        return False, [f"WAV 解码失败: {exc}"]
    reasons: List[str] = []
    actual = n_frames / float(rate) if rate > 0 else 0.0
    if abs(actual - duration_sec) > 0.5:
        reasons.append(f"实际时长 {actual:.2f}s 与声明 {duration_sec:.2f}s 偏差过大")
    if width == 2 and len(raw) >= 2:
        peak = max(abs(s) for s in struct.unpack(f"<{len(raw) // 2}h", raw))
        if peak >= 32767:
            reasons.append(f"峰值削波: {peak}")
    return not reasons, reasons


def synthesize_single_asset(
    item: Dict[str, Any],
    *,
    kind: str,
    workdir: Path,
    palette: Optional[List[str]] = None,
) -> Path:
    """只合成单项资产并写盘（item 须已规范化 file/size_px 或 duration_sec）。

    ART 按 item 的结构化 state（缺省从 asset_id/intent 推断）生成可辨构图；
    返回写出的文件路径。供 materialize_assets 逐项调用，也可单独调用补单项。
    """
    rel_file = str(item["file"])
    out_path = workdir / rel_file
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if kind == "ART":
        w, h = _parse_size_px(item.get("size_px"))
        out_path.write_bytes(synthesize_svg_bytes(
            asset_id=str(item.get("asset_id") or "ASSET"),
            width=w, height=h,
            palette=list(palette or DEFAULT_PALETTE),
            label=str(item.get("name") or item.get("asset_id") or "ASSET"),
            kind=str(item.get("kind") or "sprite"),
            intent=str(item.get("intent") or item.get("desc") or ""),
            pivot_px=_parse_pivot_px(item.get("pivot_px"), w, h),
            state=infer_art_state(item),
        ))
    elif kind == "AUD":
        try:
            dur = float(item.get("duration_sec") or 1.2)
        except (TypeError, ValueError):
            dur = 1.2
        intent = str(item.get("intent") or "")
        hz = [float(x) for x in re.findall(r"(\d+(?:\.\d+)?)\s*Hz", intent)]
        per = re.search(r"(\d+(?:\.\d+)?)\s*秒周期", intent)
        if len(hz) >= 2 and per:
            data = synthesize_wav_bytes(duration_sec=dur, freq_hz=min(hz),
                                        freq_end_hz=max(hz),
                                        drift_period_sec=float(per.group(1)))
        else:
            seed = int(hashlib.sha256(str(item.get("asset_id") or "").encode()).hexdigest()[:4], 16)
            data = synthesize_wav_bytes(duration_sec=dur, freq_hz=330.0 + (seed % 440))
        out_path.write_bytes(data)
    else:
        raise OrchestratorError("ERR_ASSET_SYNTH", f"未知资产工种: {kind}")
    return out_path


def materialize_assets(
    *,
    kind: str,
    ctx: Dict[str, Any],
    workdir: Path,
    manifest: ArtifactManifest,
) -> ArtifactManifest:
    """Normalize index.yaml and deterministically synthesize binary/vector assets for ART/AUD."""
    if kind not in ("ART", "AUD"):
        return manifest

    scopes = list(ctx.get("writable_paths") or [])
    if not scopes:
        raise OrchestratorError("ERR_ASSET_SYNTH", f"{kind} 任务缺少 writable_paths，无法合成资产。")
    base_scope = scopes[0].replace("\\", "/").rstrip("/") + "/"
    req = ctx.get("requirement") or {}
    req_id = str(req.get("req_id") or ctx.get("task_id") or "ASSET")
    slug = req_id.lower()
    idx_rel = f"{base_scope}index.yaml"
    idx_path = workdir / idx_rel
    if not idx_path.is_file():
        raise OrchestratorError("ERR_ASSET_SYNTH", f"模型未产出必需的意图清单: {idx_rel}")

    try:
        raw_data = yaml.safe_load(idx_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise OrchestratorError("ERR_ASSET_SYNTH", f"意图清单 YAML 解析失败 ({idx_rel}): {exc}") from exc

    if isinstance(raw_data, dict):
        items = raw_data.get("items") or raw_data.get("assets") or raw_data.get("entries")
    elif isinstance(raw_data, list):
        items = raw_data
    else:
        items = None
    if not isinstance(items, list) or not items:
        raise OrchestratorError("ERR_ASSET_SYNTH", f"意图清单 {idx_rel} 缺少非空 items 列表。")

    produced: Dict[str, Path] = {}
    gc = ctx.get("discipline_global_constraints") or {}

    if kind == "ART":
        palette_map = gc.get("color_palette") or {}
        palette = [str(v).upper() for v in palette_map.values()] if isinstance(palette_map, dict) else list(DEFAULT_PALETTE)
        reuse_group = req.get("reuse_group")
        default_base_frame = f"{slug.upper()}-BASE"
        if reuse_group:
            # Prefer upstream reuse reference base_frame_id if present
            for ref in ctx.get("reuse_references") or []:
                if isinstance(ref, dict) and ref.get("base_frame_id"):
                    default_base_frame = str(ref["base_frame_id"])
                    break
        default_wh = _parse_size_px(req.get("deliverable_spec") or "", (128, 128))
        prepared: List[Dict[str, Any]] = []
        for idx, entry in enumerate(items, start=1):
            if not isinstance(entry, dict):
                continue
            item = dict(entry)
            asset_id = str(item.get("asset_id") or f"{req_id}-A{idx:02d}")
            item["asset_id"] = asset_id
            item["req_id"] = req_id
            w, h = _parse_size_px(item.get("size_px"), default_wh)
            item["size_px"] = [w, h]
            item.setdefault("kind", "sprite")
            item.setdefault("source_route", "procedural")
            if reuse_group and not item.get("base_frame_id"):
                item["base_frame_id"] = default_base_frame
            state = infer_art_state(item)
            if state:
                item["state"] = state
            declared_rel = _normalize_rel_path(str(item.get("file") or ""), base_scope, f"{slug}_{idx:02d}.svg")
            if not is_path_allowed(declared_rel, scopes):
                raise OrchestratorError("ERR_ASSET_SYNTH", f"合成美术路径越界: {declared_rel}")
            # 逐项：模型已产文件合格则保留，缺失/不合格只合成该项。
            kept = False
            declared_path = workdir / declared_rel
            if declared_path.is_file() and declared_path.suffix.lower() in _ART_KEEP_SUFFIXES:
                if declared_path.suffix.lower() == ".svg":
                    kept, _ = svg_item_qualifies(declared_path, (w, h), palette)
                else:
                    kept = True  # 位图尺寸/色板由 L1 ART.SIZE/PALETTE 与 L2 预览审
            if kept:
                item["file"] = declared_rel
                prepared.append({"item": item, "rel": declared_rel, "path": declared_path, "kept": True})
                continue
            rel_file = declared_rel
            if not rel_file.lower().endswith(".svg"):
                rel_file = f"{base_scope}{Path(rel_file).stem}.svg"
            item["file"] = rel_file
            out_path = synthesize_single_asset(item, kind="ART", workdir=workdir, palette=palette)
            prepared.append({"item": item, "rel": rel_file, "path": out_path, "kept": False})

        # 同组不同 state 结构差异门（与 L1 ART.STATE.STRUCT_DIFF 同一量化）：
        # 模型件与同组另一 state 同构（仅改尺寸/色）时，只重合成该模型件。
        for _ in range(2):
            gate_items = [
                {
                    "asset_id": pr["item"]["asset_id"],
                    "state": pr["item"].get("state"),
                    "file": pr["rel"],
                    "group": reuse_group or pr["item"].get("base_frame_id") or req_id,
                    "svg_text": pr["path"].read_text(encoding="utf-8", errors="ignore")
                    if pr["rel"].lower().endswith(".svg") and pr["path"].is_file() else "",
                }
                for pr in prepared
            ]
            gate = evaluate_art_state_pairs(gate_items)
            if not gate["applicable"] or gate["passed"]:
                break
            resynthesized = False
            by_id = {pr["item"]["asset_id"]: pr for pr in prepared}
            for failure in gate["failures"]:
                victims = [by_id[aid] for aid in failure["asset_ids"]
                           if aid in by_id and by_id[aid]["kept"]
                           and by_id[aid]["rel"].lower().endswith(".svg")]
                if not victims:
                    continue
                victim = victims[-1]
                victim["path"] = synthesize_single_asset(
                    victim["item"], kind="ART", workdir=workdir, palette=palette)
                victim["kept"] = False
                resynthesized = True
            if not resynthesized:
                break

        normalized_items = [pr["item"] for pr in prepared]
        for pr in prepared:
            produced[pr["rel"]] = pr["path"]
        idx_path.write_text(
            yaml.safe_dump({"items": normalized_items}, allow_unicode=True, sort_keys=False),
            encoding="utf-8",
            newline="\n",
        )
        produced[idx_rel] = idx_path

    elif kind == "AUD":
        required_events = [str(e) for e in (req.get("trigger_event_ids") or []) if str(e).strip()]
        normalized_items = []
        covered_events = set()
        for idx, entry in enumerate(items, start=1):
            if not isinstance(entry, dict):
                continue
            item = dict(entry)
            asset_id = str(item.get("asset_id") or f"{req_id}-S{idx:02d}")
            item["asset_id"] = asset_id
            item["req_id"] = req_id
            item.setdefault("kind", "sfx")
            try:
                dur = float(item.get("duration_sec") or 1.2)
            except (TypeError, ValueError):
                dur = 1.2
            if dur > 8.0:
                item.setdefault("target_loop_sec", round(dur, 2))
                dur = 8.0
            dur = max(0.2, min(8.0, round(dur, 2)))
            item["duration_sec"] = dur
            binds = dict(item.get("binds") or {}) if isinstance(item.get("binds"), dict) else {}
            et = binds.get("event_trigger")
            if isinstance(et, str) and et.strip():
                binds["event_trigger"] = {"event_id": et.strip()}
                covered_events.add(et.strip())
            elif isinstance(et, dict) and et.get("event_id"):
                ev_id = str(et["event_id"]).strip()
                binds["event_trigger"] = {"event_id": ev_id}
                covered_events.add(ev_id)
            item["binds"] = binds
            rel_file = _normalize_rel_path(str(item.get("file") or ""), base_scope, f"{slug}_{idx:02d}.wav")
            if not rel_file.lower().endswith(".wav"):
                rel_file = f"{base_scope}{Path(rel_file).stem}.wav"
            if not is_path_allowed(rel_file, scopes):
                raise OrchestratorError("ERR_ASSET_SYNTH", f"合成音频路径越界: {rel_file}")
            item["file"] = rel_file
            out_path = workdir / rel_file
            out_path.parent.mkdir(parents=True, exist_ok=True)
            freq = 330.0 + ((idx * 110) % 440)
            intent = str(item.get("intent") or "")
            hz = [float(x) for x in re.findall(r"(\d+(?:\.\d+)?)\s*Hz", intent)]
            per = re.search(r"(\d+(?:\.\d+)?)\s*秒周期", intent)
            if len(hz) >= 2 and per:
                out_path.write_bytes(synthesize_wav_bytes(duration_sec=dur, freq_hz=min(hz), freq_end_hz=max(hz), drift_period_sec=float(per.group(1))))
            else:
                out_path.write_bytes(synthesize_wav_bytes(duration_sec=dur, freq_hz=freq))
            produced[rel_file] = out_path
            normalized_items.append(item)

        # Auto-bind any missing trigger_event_ids so L1 event coverage succeeds deterministically
        missing_events = [ev for ev in required_events if ev not in covered_events]
        for offset, ev in enumerate(missing_events):
            if offset < len(normalized_items) and not normalized_items[offset]["binds"].get("event_trigger"):
                normalized_items[offset]["binds"]["event_trigger"] = {"event_id": ev}
            else:
                idx = len(normalized_items) + 1
                asset_id = f"{req_id}-S{idx:02d}"
                rel_file = f"{base_scope}{slug}_{idx:02d}.wav"
                out_path = workdir / rel_file
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_bytes(synthesize_wav_bytes(duration_sec=1.0, freq_hz=440.0 + offset * 60.0))
                produced[rel_file] = out_path
                normalized_items.append(
                    {
                        "asset_id": asset_id,
                        "req_id": req_id,
                        "file": rel_file,
                        "kind": "sfx",
                        "duration_sec": 1.0,
                        "binds": {"event_trigger": {"event_id": ev}},
                    }
                )

        idx_path.write_text(
            yaml.safe_dump({"items": normalized_items}, allow_unicode=True, sort_keys=False),
            encoding="utf-8",
            newline="\n",
        )
        produced[idx_rel] = idx_path

    # Rebuild manifest entries from the actually written/kept files.
    # 逐项口径下 materialize_assets 可无条件调用：模型其它产物（未被 index
    # 引用或未被合成覆盖的文件）保留在 manifest 中，不因合成而丢失。
    entries: List[ArtifactFile] = []
    for rel, fpath in sorted(produced.items()):
        entries.append(
            ArtifactFile(
                path=rel,
                sha256=compute_file_sha256(fpath),
                source_route="procedural",
            )
        )
    for af in manifest.files:
        if af.path in produced:
            continue
        existing = workdir / af.path
        if existing.is_file():
            entries.append(
                ArtifactFile(
                    path=af.path,
                    sha256=compute_file_sha256(existing),
                    source_route=af.source_route,
                )
            )
    return ArtifactManifest(
        task_id=manifest.task_id,
        attempt=manifest.attempt,
        files=entries,
        summary=f"{manifest.summary} [asset_synth:{kind}]".strip(),
        api_calls=manifest.api_calls,
        cost=manifest.cost,
    )


def materialize_missing_assets(
    *,
    kind: str,
    ctx: Dict[str, Any],
    workdir: Path,
    manifest: ArtifactManifest,
    missing_paths: Optional[List[str]] = None,
) -> ArtifactManifest:
    """逐项补齐入口（ai.py 接线点）：只合成缺失/不合格项，合格模型件保留。

    missing_paths 仅作提示（调用方已知的缺失声明路径）；实际逐项判定以
    index.yaml 声明为准（存在/可解析/尺寸/色板/state 结构差异门），
    因此同构件即使文件存在也会被重合成。等价于 materialize_assets，
    后者本身已是逐项 keep-or-synth 且可无条件调用。
    """
    return materialize_assets(kind=kind, ctx=ctx, workdir=workdir, manifest=manifest)
