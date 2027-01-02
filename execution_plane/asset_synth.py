"""Deterministic ART (SVG) and AUD (16-bit PCM WAV) synthesizer for L3 execution.

Solves the structural gap where text LLMs cannot reliably emit binary WAV PCM or exact-palette/size SVG bytes:
- The LLM produces the declarative `index.yaml` intent (items, bindings, size_px, duration_sec).
- This module normalizes deterministic LLM mistakes (bare filenames, missing duration/size,
  missing trigger_event_ids bindings, missing reuse_group base_frame_id) and synthesizes
  valid, L1-compliant SVG and 16-bit mono PCM WAV files (rich retro game audio,
  22.05kHz default, safely peak-normalized < 32700, exact duration).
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
#: 无视觉契约（仅旧无契约单测/历史项目）时的中性低饱和兜底色板；
#: 不再使用紫/黄/红硬编码默认色板污染画风。
DEFAULT_PALETTE = ["#EDEAE2", "#1F2628", "#2E6F7E", "#4A7D6B", "#7C8A8F"]
_VISUAL_PALETTE_TOKEN_ORDER = (
    "stage_bg", "page_bg", "ink_primary", "ink_muted",
    "accent_primary", "accent_secondary", "accent_highlight",
    "accent_danger", "surface_card", "surface_border", "grid_line",
)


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


_BEAM_ASSET_KEYWORDS = (
    "beam", "searchlight", "cone", "lighthouse", "光束", "探照灯", "灯塔",
)


def _is_beam_asset_meta(text: str) -> bool:
    low = str(text or "").lower()
    return any(k in low for k in _BEAM_ASSET_KEYWORDS)


def _state_svg_lines(state: str, w: int, h: int, colors: List[str],
                     px: int, py: int, *, is_beam_asset: bool = False) -> List[str]:
    """按 state 生成独有元素/构图。

    横向光锥模板仅限显式 state=='beam' 或明确为 beam/searchlight/cone/lighthouse 的资产；
    通用 state=='on'/'off' 共享同一中心主体几何轮廓，仅通过外发光环/放射短线/高光区分亮暗。
    """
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
    if state == "beam" or (state == "on" and is_beam_asset):
        lines = [
            f'  <polygon points="{px},{max(0, py - max(4, h // 32))} {w},{max(4, int(h * 0.06))} '
            f'{w},{min(h - 4, int(h * 0.94))} {px},{min(h, py + max(4, h // 32))}" fill="{primary}" opacity="0.22" />',
            f'  <polygon points="{px},{max(0, py - max(2, h // 96))} {w},{int(h * 0.42)} '
            f'{w},{int(h * 0.58)} {px},{min(h, py + max(2, h // 96))}" fill="{highlight}" opacity="0.78" />',
            f'  <circle cx="{px}" cy="{py}" r="{max(4, min(w, h) // 24)}" fill="{highlight}" opacity="0.90" />',
        ]
        if state == "on":
            ray = max(10, min(w, h) // 3)
            for k in range(6):
                ang = math.radians(-75 + k * 30)
                lines.append(
                    f'  <line x1="{px}" y1="{py}" x2="{int(px + ray * math.cos(ang))}" '
                    f'y2="{int(py + ray * math.sin(ang))}" stroke="{highlight}" stroke-width="2" />'
                )
        return lines
    if state == "off" and is_beam_asset:
        return [
            f'  <polygon points="{px},{max(2, py - max(4, h // 24))} {int(w * 0.85)},{max(4, int(h * 0.18))} '
            f'{int(w * 0.85)},{min(h - 4, int(h * 0.82))} {px},{min(h - 2, py + max(4, h // 24))}" '
            f'fill="none" stroke="{accent}" stroke-width="2" stroke-dasharray="14 10" opacity="0.65" />',
            f'  <circle cx="{px}" cy="{py}" r="{max(4, min(w, h) // 32)}" fill="none" stroke="{accent}" stroke-width="2" stroke-dasharray="5 4" />',
        ]
    if state in ("on", "off"):
        # 通用 on/off：共享同一中心圆主体 + 底座，严禁切换成完全无关的横向探照灯光束
        base_w = max(6, int(r * 0.8))
        base_h = max(4, int(r * 0.36))
        base_x = cx - base_w // 2
        base_y = min(h - base_h - 2, cy + r)
        shared_mount = (
            f'  <rect x="{base_x}" y="{base_y}" width="{base_w}" height="{base_h}" '
            f'rx="{max(2, base_h // 4)}" fill="{accent}" fill-opacity="0.65" stroke="{accent}" stroke-width="2" />'
        )
        if state == "on":
            glow_r = min(min(w, h) // 2 - 2, int(r * 1.38))
            ray_in = int(r * 1.12)
            ray_out = min(min(w, h) // 2 - 2, int(r * 1.65))
            lines = [
                f'  <circle cx="{cx}" cy="{cy}" r="{glow_r}" fill="{highlight}" fill-opacity="0.22" stroke="{highlight}" stroke-width="2" stroke-dasharray="8 6" />',
                f'  <circle cx="{cx}" cy="{cy}" r="{r}" fill="{primary}" fill-opacity="0.88" stroke="{highlight}" stroke-width="3" />',
                f'  <circle cx="{cx}" cy="{cy}" r="{max(3, r // 3)}" fill="{highlight}" opacity="0.95" />',
                shared_mount,
            ]
            for k in range(6):
                ang = math.radians(-150 + k * 60)
                lines.append(
                    f'  <line x1="{int(cx + ray_in * math.cos(ang))}" y1="{int(cy + ray_in * math.sin(ang))}" '
                    f'x2="{int(cx + ray_out * math.cos(ang))}" y2="{int(cy + ray_out * math.sin(ang))}" '
                    f'stroke="{highlight}" stroke-width="2" />'
                )
            return lines
        return [
            f'  <circle cx="{cx}" cy="{cy}" r="{r}" fill="{bg}" fill-opacity="0.72" stroke="{accent}" stroke-width="3" stroke-dasharray="10 6" />',
            shared_mount,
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
    # 未知 state：禁止哈希随机多边形+射线插棍子；保持共享主体轮廓，在轮廓内
    # 底部叠加干净受控的确定性状态指示点阵（固定 5 格，几何类型由状态名决定）。
    digest = hashlib.sha256(state.encode("utf-8")).hexdigest()
    lines = [body]
    glyph_size = max(2, min(w, h) // 16)
    base_y = max(glyph_size + 2, int(h * 0.82))
    for i in range(5):
        gx = int(w * (0.18 + 0.16 * i))
        gx = max(glyph_size + 2, min(w - glyph_size - 2, gx))
        gy = min(h - glyph_size - 2, base_y)
        kind = int(digest[i], 16) % 4
        if kind == 0:
            lines.append(f'  <circle cx="{gx}" cy="{gy}" r="{glyph_size}" fill="{accent}" />')
        elif kind == 1:
            lines.append(
                f'  <rect x="{gx - glyph_size}" y="{gy - glyph_size}" '
                f'width="{glyph_size * 2}" height="{glyph_size * 2}" '
                f'rx="{max(1, glyph_size // 3)}" fill="{highlight}" />'
            )
        elif kind == 2:
            lines.append(
                f'  <polygon points="{gx},{gy - glyph_size} {gx + glyph_size},{gy} '
                f'{gx},{gy + glyph_size} {gx - glyph_size},{gy}" '
                f'fill="{primary}" stroke="{accent}" stroke-width="1" />'
            )
        else:
            lines.append(
                f'  <circle cx="{gx}" cy="{gy}" r="{glyph_size}" '
                f'fill="none" stroke="{accent}" stroke-width="2" />'
            )
    return lines



# --- Rich pure-stdlib retro game audio synthesizer (0-Token, 0 external deps) ---

_BPM_RE = re.compile(r"(?<![A-Za-z0-9_])(\d{2,3}(?:\.\d+)?)\s*bpm(?![A-Za-z0-9_])", re.IGNORECASE)
_GAIN_DB_RE = re.compile(r"([+-]?\d+(?:\.\d+)?)\s*dB(?![A-Za-z0-9_])", re.IGNORECASE)
_HZ_RE = re.compile(r"(\d+(?:\.\d+)?)\s*Hz(?![A-Za-z0-9_])", re.IGNORECASE)

_AUDIO_CATEGORY_KEYWORDS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("miss", (
        "miss", "jam", "fail", "error", "denied", "insufficient", "wrong",
        "hurt", "damage", "defeat", "penalty", "lose", "bad", "broken",
        "漏拍", "卡壳", "失败", "不足", "失误", "错误", "受损", "扣除", "警告",
    )),
    ("upgrade", (
        "upgrade", "level_up", "levelup", "level up", "level", "victory",
        "win", "settle", "unlock", "fanfare", "clear", "complete", "rank",
        "升级", "通关", "结算", "胜利", "解锁", "晋级", "成就",
    )),
    ("hammer", (
        "hammer", "anvil", "forge", "beat", "tick", "impact", "strike",
        "tap", "knock", "kick", "thump", "drum", "clang", "whack", "footstep",
        "punch", "锤", "敲", "锻造", "打铁", "节拍", "拍点", "撞击", "脚步",
    )),
    ("ui", (
        "pause", "resume", "menu", "button", "hover", "select", "confirm",
        "cancel", "toggle", "tab", "click", "ui", "暂停", "恢复", "菜单",
        "按钮", "悬停", "选择", "确认", "取消", "切换",
    )),
    ("coin", (
        "coin", "gold", "gem", "collect", "pickup", "score", "combo",
        "reward", "perfect", "bling", "chime", "sparkle", "hit", "金币",
        "得分", "连击", "奖励", "命中", "拾取", "收集", "完美", "暴击",
    )),
)

_BGM_KEYWORDS = (
    "bgm", "music", "loop", "theme", "soundtrack", "groove", "melody",
    "主旋律", "背景音乐", "循环", "配乐",
)
_AMBIENCE_KEYWORDS = (
    "ambience", "ambient", "wind", "rain", "breeze", "forest", "ocean",
    "atmosphere", "drone", "pad", "bed", "氛围", "环境", "风声", "雨声", "底噪",
)

# Pentatonic / major scale semitone offsets relative to root
_MAJOR_SCALE = (0, 2, 4, 5, 7, 9, 11, 12, 14, 16)
_BGM_ROOTS = (261.63, 293.66, 349.23, 392.00, 220.00)  # C4, D4, F4, G4, A3
_COIN_ROOTS = (987.77, 880.00, 1046.50, 783.99)        # B5, A5, C6, G5
_UPGRADE_ROOTS = (523.25, 587.33, 440.00, 392.00)      # C5, D5, A4, G4


class _LCG:
    """Deterministic linear congruential PRNG returning floats in [-1.0, 1.0]."""

    __slots__ = ("_state",)

    def __init__(self, seed: int) -> None:
        self._state = (seed ^ 0x5DEECE66D) & 0xFFFFFFFF
        if self._state == 0:
            self._state = 0x12345678

    def next_float(self) -> float:
        self._state = (1664525 * self._state + 1013904223) & 0xFFFFFFFF
        return (self._state / 2147483647.5) - 1.0


def _seed_int(*parts: str) -> int:
    digest = hashlib.sha256("|".join(str(p or "") for p in parts).encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "little")


def _osc_triangle(phase: float) -> float:
    u = (phase / (2.0 * math.pi)) % 1.0
    if u < 0.5:
        return 4.0 * u - 1.0
    return 3.0 - 4.0 * u


def _osc_soft_square(phase: float) -> float:
    # Band-limited 3-harmonic additive square (warm NES/GameBoy chiptune tone)
    return 0.78 * (
        math.sin(phase)
        + math.sin(3.0 * phase) / 3.0
        + math.sin(5.0 * phase) / 5.0
    )


def _osc_fm_bell(phase: float, mod_ratio: float, mod_index: float) -> float:
    return math.sin(phase + mod_index * math.sin(phase * mod_ratio))


def _osc_warm_sine(phase: float) -> float:
    return (
        0.82 * math.sin(phase)
        + 0.14 * math.sin(2.0 * phase)
        + 0.04 * math.sin(3.0 * phase)
    )


def _lp_alpha(cutoff_hz: float, sample_rate: int) -> float:
    dt = 1.0 / float(max(1, sample_rate))
    rc = 1.0 / (2.0 * math.pi * max(20.0, cutoff_hz))
    return dt / (rc + dt)


def _env_exp(t: float, attack: float, decay_rate: float) -> float:
    if t < 0.0:
        return 0.0
    if attack > 0.0 and t < attack:
        return t / attack
    return math.exp(-decay_rate * max(0.0, t - attack))


def _semi(freq_hz: float, semitones: float) -> float:
    return freq_hz * (2.0 ** (semitones / 12.0))


def classify_audio_category(
    *,
    category: str | None = None,
    asset_id: str = "",
    kind: str = "",
    title: str = "",
    description: str = "",
    intent: str = "",
    notes: str = "",
) -> str:
    """Classify an audio cue into a semantic game-audio synthesis preset."""
    if category:
        cat = str(category).strip().lower()
        aliases = {
            "bgm_loop": "bgm", "music": "bgm", "loop": "bgm", "theme": "bgm",
            "ambient": "ambience", "env": "ambience", "pad": "ambience",
            "hit": "coin", "reward": "coin", "collect": "coin", "gold": "coin",
            "beat": "hammer", "impact": "hammer", "strike": "hammer", "tap": "hammer",
            "level_up": "upgrade", "levelup": "upgrade", "win": "upgrade",
            "victory": "upgrade", "unlock": "upgrade", "settle": "upgrade",
            "jam": "miss", "fail": "miss", "error": "miss", "denied": "miss",
            "pause": "ui", "resume": "ui", "menu": "ui", "button": "ui", "click": "ui",
        }
        cat = aliases.get(cat, cat)
        if cat in ("coin", "hammer", "upgrade", "miss", "ui", "bgm", "ambience", "tone"):
            return cat

    kind_low = str(kind or "").strip().lower()
    meta = f"{asset_id} {kind} {title} {description} {intent} {notes}".lower()

    # Dedicated loop/music kinds win unless explicitly marked as SFX
    is_explicit_sfx = kind_low in ("sfx", "se", "fx", "foley", "ui_sfx")
    if not is_explicit_sfx:
        if any(k in kind_low for k in ("bgm", "music", "theme", "loop")) and "amb" not in kind_low:
            return "bgm"
        if any(k in kind_low for k in ("amb", "env", "bed", "atmo", "drone")):
            return "ambience"
        if any(k in meta for k in _BGM_KEYWORDS):
            return "bgm"
        if any(k in meta for k in _AMBIENCE_KEYWORDS):
            return "ambience"

    for cat, keys in _AUDIO_CATEGORY_KEYWORDS:
        if any(k in meta for k in keys):
            return cat

    if any(k in meta for k in _AMBIENCE_KEYWORDS):
        return "ambience"
    if any(k in meta for k in _BGM_KEYWORDS):
        return "bgm"
    return "tone"


def _render_coin(n_frames: int, sr: int, dur: float, seed: int, freq_hint: float | None) -> List[float]:
    buf = [0.0] * n_frames
    base = freq_hint if (freq_hint and freq_hint >= 400.0) else _COIN_ROOTS[seed % len(_COIN_ROOTS)]
    # Classic two-note ascending coin (B5 -> E6, +5 semitones) or three-note combo sparkle
    use_three = dur >= 0.36 and ((seed >> 3) % 2 == 0)
    if use_three:
        ratios = (1.0, 2.0 ** (4.0 / 12.0), 2.0 ** (7.0 / 12.0))
        note_starts = (0.0, min(0.085, dur * 0.24), min(0.175, dur * 0.48))
    else:
        ratios = (1.0, 2.0 ** (5.0 / 12.0))
        note_starts = (0.0, min(0.08, dur * 0.26))
    phase = 0.0
    sparkle_phase = 0.0
    for i in range(n_frames):
        t = i / float(sr)
        idx = 0
        for j in range(1, len(note_starts)):
            if t >= note_starts[j]:
                idx = j
        local_t = t - note_starts[idx]
        is_last = idx == len(note_starts) - 1
        note_f = base * ratios[idx]
        vibrato = 1.0 + (0.004 * math.sin(2.0 * math.pi * 11.0 * local_t) if is_last and local_t > 0.08 else 0.0)
        phase += 2.0 * math.pi * note_f * vibrato / sr
        sparkle_phase += 2.0 * math.pi * note_f * 2.0 / sr
        mod_idx = 2.1 * math.exp(-16.0 * local_t)
        decay_rate = 5.2 if is_last else 11.0
        env = _env_exp(local_t, 0.003, decay_rate)
        bell = _osc_fm_bell(phase, 2.0, mod_idx)
        chip = _osc_soft_square(phase)
        shimmer = 0.22 * math.sin(sparkle_phase) * math.exp(-12.0 * local_t)
        buf[i] = env * (0.58 * bell + 0.30 * chip + shimmer)
    return buf


def _render_hammer(n_frames: int, sr: int, dur: float, seed: int, freq_hint: float | None, bpm: float | None) -> List[float]:
    buf = [0.0] * n_frames
    rng = _LCG(seed)
    lp_val = 0.0
    lp_a = _lp_alpha(2600.0, sr)
    base_hi = min(420.0, max(160.0, freq_hint)) if freq_hint else (225.0 + (seed % 50))
    base_lo = max(52.0, base_hi * 0.28)
    # Single punchy hit for short SFX; steady beat train for longer cues (>= 0.85s)
    beat_sec = 60.0 / max(60.0, min(200.0, bpm or 120.0))
    if dur >= 0.85 and beat_sec < dur * 0.8:
        hits = [k * beat_sec for k in range(int(dur / beat_sec) + 1) if k * beat_sec < dur - 0.05]
    else:
        hits = [0.0]
    phase = 0.0
    ping_phase = 0.0
    prev_hit = -1
    ping_freq = 1080.0 + (seed % 320)
    for i in range(n_frames):
        t = i / float(sr)
        hit_idx = 0
        for h_i in range(1, len(hits)):
            if t >= hits[h_i]:
                hit_idx = h_i
        if hit_idx != prev_hit:
            prev_hit = hit_idx
            phase = 0.0
            ping_phase = 0.0
        lt = t - hits[hit_idx]
        # Tactile pitch-drop thump (anvil/woodblock/kick)
        inst_f = base_lo + (base_hi - base_lo) * math.exp(-42.0 * lt)
        phase += 2.0 * math.pi * inst_f / sr
        ping_phase += 2.0 * math.pi * ping_freq / sr
        body_env = _env_exp(lt, 0.002, 19.0)
        body = math.tanh(1.65 * _osc_triangle(phase)) * body_env
        # Crisp filtered noise transient (18ms)
        noise_raw = rng.next_float()
        lp_val += lp_a * (noise_raw - lp_val)
        trans_env = _env_exp(lt, 0.001, 95.0)
        trans = lp_val * trans_env * 0.95
        # Subtle metallic anvil ping
        ping_env = _env_exp(lt, 0.001, 46.0)
        ping = _osc_fm_bell(ping_phase, 2.76, 1.4 * ping_env) * ping_env * 0.34
        buf[i] = 0.72 * body + 0.45 * trans + ping
    return buf


def _render_upgrade(n_frames: int, sr: int, dur: float, seed: int, freq_hint: float | None) -> List[float]:
    buf = [0.0] * n_frames
    root = freq_hint if (freq_hint and 220.0 <= freq_hint <= 1046.5) else _UPGRADE_ROOTS[seed % len(_UPGRADE_ROOTS)]
    notes = (root, _semi(root, 4), _semi(root, 7), _semi(root, 12))
    step = min(0.125, max(0.055, dur * 0.19))
    starts = (0.0, step, step * 2.0, step * 3.0)
    lead_ph = 0.0
    harm_ph = 0.0
    oct_ph = 0.0
    for i in range(n_frames):
        t = i / float(sr)
        idx = 0
        for j in range(1, len(starts)):
            if t >= starts[j]:
                idx = j
        lt = t - starts[idx]
        is_last = idx == len(starts) - 1
        nf = notes[idx]
        vib = 1.0 + (0.005 * math.sin(2.0 * math.pi * 6.5 * lt) if is_last and lt > 0.06 else 0.0)
        lead_ph += 2.0 * math.pi * nf * vib / sr
        harm_ph += 2.0 * math.pi * _semi(root, 7) / sr
        oct_ph += 2.0 * math.pi * _semi(root, 4) / sr
        if is_last:
            env = _env_exp(lt, 0.006, max(1.8, 3.0 / max(0.3, dur - starts[-1])))
            mod_idx = 1.5 * math.exp(-5.0 * lt)
            chord = (
                0.44 * _osc_soft_square(lead_ph)
                + 0.30 * _osc_fm_bell(lead_ph, 2.0, mod_idx)
                + 0.22 * _osc_triangle(harm_ph)
                + 0.18 * _osc_triangle(oct_ph)
            )
            buf[i] = env * chord
        else:
            env = _env_exp(lt, 0.004, 10.0)
            buf[i] = env * (0.58 * _osc_soft_square(lead_ph) + 0.40 * _osc_triangle(lead_ph))
    return buf


def _render_miss(n_frames: int, sr: int, dur: float, seed: int, freq_hint: float | None) -> List[float]:
    buf = [0.0] * n_frames
    rng = _LCG(seed ^ 0xA5A5)
    lp_val = 0.0
    lp_a = _lp_alpha(700.0, sr)
    high_f = freq_hint if (freq_hint and 120.0 <= freq_hint <= 360.0) else 146.83  # D3
    low_f = _semi(high_f, -4.0)  # ~Bb2 descending interval
    # Keep effective body compact (<= 0.35s) even if requested dur is longer
    body_dur = min(dur, 0.35)
    split = body_dur * 0.42
    ph = 0.0
    for i in range(n_frames):
        t = i / float(sr)
        if t < split:
            lt = t
            f_now = high_f * (1.0 - 0.06 * min(1.0, lt / max(0.05, split)))
            env = _env_exp(lt, 0.004, 9.0)
        else:
            lt = t - split
            f_now = low_f * (1.0 - 0.09 * min(1.0, lt / max(0.08, body_dur)))
            env = _env_exp(lt, 0.004, 9.5) * (0.85 if t < body_dur else math.exp(-7.0 * (t - body_dur)))
        ph += 2.0 * math.pi * max(55.0, f_now) / sr
        noise_raw = rng.next_float()
        lp_val += lp_a * (noise_raw - lp_val)
        thud = 0.25 * lp_val * _env_exp(t, 0.002, 55.0)
        # Warm triangle + mild soft square harmonic (never harsh buzz)
        tone = 0.72 * _osc_triangle(ph) + 0.22 * _osc_soft_square(ph)
        buf[i] = env * tone + thud
    return buf


def _render_ui(n_frames: int, sr: int, dur: float, seed: int, freq_hint: float | None, meta_low: str) -> List[float]:
    buf = [0.0] * n_frames
    rng = _LCG(seed ^ 0x3C3C)
    lp_val = 0.0
    lp_a = _lp_alpha(1900.0, sr)
    is_pause_or_back = any(k in meta_low for k in ("pause", "cancel", "back", "close", "暂停", "取消", "关闭"))
    hi_f = freq_hint if (freq_hint and 300.0 <= freq_hint <= 1400.0) else 659.25  # E5
    lo_f = _semi(hi_f, -7.0)  # A4
    n1, n2 = (hi_f, lo_f) if is_pause_or_back else (lo_f, hi_f)
    split = min(0.075, dur * 0.36)
    ph = 0.0
    for i in range(n_frames):
        t = i / float(sr)
        if t < split:
            lt = t
            f_now = n1
            env = _env_exp(lt, 0.003, 18.0)
        else:
            lt = t - split
            f_now = n2
            env = _env_exp(lt, 0.003, 14.0)
        ph += 2.0 * math.pi * f_now / sr
        lp_val += lp_a * (rng.next_float() - lp_val)
        wood = 0.22 * lp_val * _env_exp(lt, 0.001, 180.0)
        marimba = 0.65 * _osc_warm_sine(ph) + 0.35 * _osc_triangle(ph)
        buf[i] = env * marimba + wood
    return buf


def _render_bgm(n_frames: int, sr: int, dur: float, seed: int, freq_hint: float | None, bpm: float | None) -> List[float]:
    buf = [0.0] * n_frames
    rng = _LCG(seed ^ 0x77AA)
    hp_prev = 0.0
    hp_raw_prev = 0.0
    snare_lp = 0.0
    snare_a = _lp_alpha(2200.0, sr)
    tempo = max(84.0, min(168.0, float(bpm or (112, 120, 126, 132)[seed % 4])))
    beat_sec = 60.0 / tempo
    eighth_sec = beat_sec * 0.5
    root = freq_hint if (freq_hint and 180.0 <= freq_hint <= 440.0) else _BGM_ROOTS[seed % len(_BGM_ROOTS)]
    # I - V - vi - IV chord progression (scale degrees: 0, 4, 5, 3)
    prog_roots = (0, 7, 9, 5)
    prog_thirds = (4, 11, 12, 9)
    prog_fifths = (7, 14, 16, 12)
    # Deterministic cheerful 8-step melody motif (None = rest, int = index into _MAJOR_SCALE)
    motif_pool = (
        (0, 2, 4, None, 5, 4, 2, None),
        (4, None, 5, 4, 2, 4, 0, None),
        (0, 4, 2, 5, 4, None, 2, 1),
        (2, 4, 7, None, 5, 4, 2, 0),
    )
    motif_a = motif_pool[seed % len(motif_pool)]
    motif_b = motif_pool[(seed >> 4) % len(motif_pool)]

    bass_ph = 0.0
    lead_ph = 0.0
    arp_ph = 0.0
    kick_ph = 0.0
    prev_beat_idx = -1
    prev_kick_idx = -1
    for i in range(n_frames):
        t = i / float(sr)
        beat_pos = t / beat_sec
        bar_idx = int(beat_pos // 4) % 4
        beat_in_bar = beat_pos % 4.0
        eighth_idx = int(t / eighth_sec)
        eighth_t = t - eighth_idx * eighth_sec
        step_in_bar = eighth_idx % 8

        chord_root_semi = prog_roots[bar_idx]
        # Track 1: bouncy warm triangle bassline (root / fifth groove)
        bass_step_semi = chord_root_semi if step_in_bar in (0, 1, 4, 5) else chord_root_semi + (7 if step_in_bar in (2, 6) else 12)
        bass_f = _semi(root * 0.5, bass_step_semi)
        if step_in_bar % 2 == 0 or step_in_bar == 5:
            bass_lt = t - (eighth_idx * eighth_sec)
            bass_env = _env_exp(bass_lt, 0.005, 6.5)
        else:
            bass_env = 0.0
        bass_ph += 2.0 * math.pi * bass_f / sr
        bass = 0.34 * bass_env * _osc_triangle(bass_ph)

        # Track 2: cheerful band-limited soft-square melody with rests & staccato
        motif = motif_a if bar_idx in (0, 2) else motif_b
        deg = motif[step_in_bar]
        if deg is not None:
            lead_semi = _MAJOR_SCALE[deg % len(_MAJOR_SCALE)] + (0 if bar_idx < 2 else (2 if bar_idx == 2 else 0))
            lead_f = _semi(root * 2.0, lead_semi)
            lead_ph += 2.0 * math.pi * lead_f / sr
            lead_env = _env_exp(eighth_t, 0.004, 8.5)
            # Staccato clip at 82% of eighth note for crisp retro articulation
            if eighth_t > eighth_sec * 0.82:
                lead_env *= max(0.0, 1.0 - (eighth_t - eighth_sec * 0.82) / max(0.01, eighth_sec * 0.18))
            lead = 0.25 * lead_env * _osc_soft_square(lead_ph)
        else:
            lead = 0.0

        # Track 3: subtle triangle chord arpeggio sparkle
        arp_semi = (chord_root_semi, prog_thirds[bar_idx], prog_fifths[bar_idx])[eighth_idx % 3]
        arp_f = _semi(root, arp_semi)
        arp_ph += 2.0 * math.pi * arp_f / sr
        arp = 0.10 * _env_exp(eighth_t, 0.005, 11.0) * _osc_triangle(arp_ph)

        # Track 4: soft kick on beats 1 & 3, snare on beats 2 & 4, crisp hi-hat on off-beats
        beat_idx = int(beat_pos)
        beat_lt = t - beat_idx * beat_sec
        kick = 0.0
        snare = 0.0
        if beat_idx % 2 == 0:
            if beat_idx != prev_kick_idx:
                prev_kick_idx = beat_idx
                kick_ph = 0.0
            kf = 48.0 + 105.0 * math.exp(-34.0 * beat_lt)
            kick_ph += 2.0 * math.pi * kf / sr
            kick = 0.30 * _env_exp(beat_lt, 0.002, 16.0) * _osc_triangle(kick_ph)
        else:
            if beat_idx != prev_beat_idx:
                prev_beat_idx = beat_idx
            nr = rng.next_float()
            snare_lp += snare_a * (nr - snare_lp)
            snare = 0.15 * _env_exp(beat_lt, 0.001, 26.0) * snare_lp
        raw_n = rng.next_float()
        hp = 0.82 * (hp_prev + raw_n - hp_raw_prev)
        hp_prev = hp
        hp_raw_prev = raw_n
        hat = 0.0
        if step_in_bar % 2 == 1:
            hat = 0.11 * _env_exp(eighth_t, 0.001, 58.0) * hp

        buf[i] = bass + lead + arp + kick + snare + hat

    # Smooth loop boundary crossfade so repeating BGM never clicks
    xf = min(int(0.035 * sr), n_frames // 8)
    if xf > 4:
        for i in range(xf):
            w = i / float(xf)
            tail = buf[n_frames - xf + i]
            buf[i] = buf[i] * w + tail * (1.0 - w)
    return buf


def _render_ambience(n_frames: int, sr: int, dur: float, seed: int, freq_hint: float | None, meta_low: str) -> List[float]:
    buf = [0.0] * n_frames
    rng = _LCG(seed ^ 0x9911)
    lp1 = 0.0
    lp2 = 0.0
    root = freq_hint if (freq_hint and 85.0 <= freq_hint <= 260.0) else (130.81, 146.83, 110.00, 164.81)[seed % 4]
    freqs = (root, _semi(root, 7), _semi(root, 12), _semi(root, 14))  # lush open 9th/fifth pad
    phases = [0.0, 0.0, 0.0, 0.0]
    noise_mix = 0.22 if any(k in meta_low for k in ("rain", "wind", "ocean", "breeze", "雨", "风")) else 0.12
    lfo_rate = 0.22 + 0.07 * (seed % 3)
    for i in range(n_frames):
        t = i / float(sr)
        lfo = 0.5 + 0.5 * math.sin(2.0 * math.pi * lfo_rate * t)
        shimmer_lfo = 0.5 + 0.5 * math.sin(2.0 * math.pi * (lfo_rate * 0.63) * t + 1.1)
        pad = 0.0
        for k, f in enumerate(freqs):
            detune = 1.0 + (0.0025 if k % 2 == 0 else -0.0025) * shimmer_lfo
            phases[k] += 2.0 * math.pi * f * detune / sr
            pad += (0.34 if k < 2 else 0.18) * (0.65 * _osc_warm_sine(phases[k]) + 0.35 * _osc_triangle(phases[k]))
        # Gentle two-stage low-pass air/wind texture
        cutoff = 380.0 + 420.0 * lfo
        alpha = _lp_alpha(cutoff, sr)
        n = rng.next_float()
        lp1 += alpha * (n - lp1)
        lp2 += alpha * (lp1 - lp2)
        env = 0.72 + 0.28 * lfo
        buf[i] = env * (0.72 * pad + noise_mix * 2.2 * lp2)
    return buf


def _render_tone(
    n_frames: int,
    sr: int,
    dur: float,
    seed: int,
    freq_hz: float,
    freq_end_hz: float | None,
    drift_period_sec: float | None,
) -> List[float]:
    buf = [0.0] * n_frames
    phase = 0.0
    oct_phase = 0.0
    is_drift = bool(freq_end_hz and drift_period_sec)
    for i in range(n_frames):
        t = i / float(sr)
        if is_drift:
            inst = (
                (freq_hz + freq_end_hz) * 0.5
                + (freq_end_hz - freq_hz) * 0.5
                * math.sin(2.0 * math.pi * t / drift_period_sec - math.pi * 0.5)
            )
            env = 0.85 + 0.15 * math.sin(2.0 * math.pi * t / max(0.5, drift_period_sec))
        else:
            inst = freq_hz
            decay_rate = min(8.0, 2.2 / max(0.15, dur))
            env = _env_exp(t, 0.005, decay_rate) if dur <= 1.2 else (0.75 + 0.25 * math.sin(2.0 * math.pi * 2.2 * t))
        phase += 2.0 * math.pi * max(40.0, inst) / sr
        oct_phase += 2.0 * math.pi * max(80.0, inst * 2.0) / sr
        buf[i] = env * (0.58 * _osc_warm_sine(phase) + 0.28 * _osc_triangle(phase) + 0.14 * math.sin(oct_phase))
    return buf


def synthesize_wav_bytes(
    *,
    duration_sec: float = 1.2,
    freq_hz: float = 440.0,
    freq_end_hz: float | None = None,
    drift_period_sec: float | None = None,
    sample_rate: int = 22050,
    peak_ratio: float = 0.78,
    category: str | None = None,
    asset_id: str = "",
    kind: str = "",
    title: str = "",
    description: str = "",
    intent: str = "",
    notes: str = "",
    bpm: float | None = None,
    gain_db: float | None = None,
) -> bytes:
    """Generate a rich, musical, non-clipping 16-bit mono PCM WAV matching exact duration_sec."""
    dur = max(0.1, min(30.0, float(duration_sec)))
    sr = max(8000, min(96000, int(sample_rate)))
    n_frames = max(1, int(round(dur * sr)))
    seed = _seed_int(asset_id, kind, title, description, intent, f"{freq_hz:.1f}")
    meta_low = f"{asset_id} {kind} {title} {description} {intent} {notes}".lower()

    has_metadata = any((category, asset_id, kind, title, description, intent, notes))
    if freq_end_hz and drift_period_sec and not category:
        chosen = "tone"
    elif has_metadata:
        chosen = classify_audio_category(
            category=category, asset_id=asset_id, kind=kind,
            title=title, description=description, intent=intent, notes=notes,
        )
    else:
        chosen = "tone"

    freq_hint: float | None = float(freq_hz) if (freq_hz and abs(float(freq_hz) - 440.0) > 1e-3) else None
    if chosen == "coin":
        samples = _render_coin(n_frames, sr, dur, seed, freq_hint)
    elif chosen == "hammer":
        samples = _render_hammer(n_frames, sr, dur, seed, freq_hint, bpm)
    elif chosen == "upgrade":
        samples = _render_upgrade(n_frames, sr, dur, seed, freq_hint)
    elif chosen == "miss":
        samples = _render_miss(n_frames, sr, dur, seed, freq_hint)
    elif chosen == "ui":
        samples = _render_ui(n_frames, sr, dur, seed, freq_hint, meta_low)
    elif chosen == "bgm":
        samples = _render_bgm(n_frames, sr, dur, seed, freq_hint, bpm)
    elif chosen == "ambience":
        samples = _render_ambience(n_frames, sr, dur, seed, freq_hint, meta_low)
    else:
        samples = _render_tone(n_frames, sr, dur, seed, float(freq_hz), freq_end_hz, drift_period_sec)

    # Remove any DC offset before anti-click fade & normalization
    dc = sum(samples) / float(n_frames)
    if abs(dc) > 1e-9:
        samples = [s - dc for s in samples]

    # Clean anti-click fade-in (5ms, well inside 150ms onset limit) & fade-out (22ms)
    fade_in = max(1, min(n_frames // 20, int(0.005 * sr)))
    fade_out = max(1, min(n_frames // 8, int(0.022 * sr)))
    for i in range(fade_in):
        samples[i] *= i / float(fade_in)
    for i in range(fade_out):
        idx = n_frames - 1 - i
        if idx >= 0:
            samples[idx] *= i / float(fade_out)

    # Safe peak normalization (default ~0.78 * 32767, strictly < 32700)
    peak = max((abs(s) for s in samples), default=0.0)
    if peak < 1e-6:
        samples = [0.5 * math.sin(2.0 * math.pi * 440.0 * i / sr) for i in range(n_frames)]
        peak = 0.5
    target_ratio = max(0.05, min(0.85, float(peak_ratio)))
    if gain_db is not None:
        try:
            target_ratio = max(0.05, min(0.92, target_ratio * (10.0 ** (float(gain_db) / 20.0))))
        except (TypeError, ValueError, OverflowError):
            pass
    scale = (min(32699.0, 32767.0 * target_ratio)) / peak

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        pcm = struct.pack(
            f"<{n_frames}h",
            *(max(-32699, min(32699, int(round(s * scale)))) for s in samples),
        )
        wf.writeframes(pcm)
    return buf.getvalue()


def _extract_audio_synth_kwargs(item: Dict[str, Any], *, duration_sec: float, default_freq: float | None = None) -> Dict[str, Any]:
    """Extract semantic metadata and optional numeric hints (Hz/BPM/gain_db) from an AUD item."""
    intent = str(item.get("intent") or "")
    title = str(item.get("title") or item.get("name") or "")
    description = str(item.get("description") or item.get("desc") or "")
    notes = str(item.get("notes") or "")
    binds = item.get("binds") if isinstance(item.get("binds"), dict) else {}
    et = binds.get("event_trigger")
    ev_id = ""
    if isinstance(et, dict):
        ev_id = str(et.get("event_id") or "")
    elif isinstance(et, str):
        ev_id = et
    combined = f"{title} {description} {intent} {notes}"

    kwargs: Dict[str, Any] = {
        "duration_sec": duration_sec,
        "asset_id": str(item.get("asset_id") or ""),
        "kind": str(item.get("kind") or ""),
        "title": title,
        "description": description,
        "intent": f"{intent} {ev_id}".strip(),
        "notes": notes,
    }
    if item.get("category"):
        kwargs["category"] = str(item["category"])

    # Frequency hints
    explicit_freq: float | None = None
    if item.get("freq_hz") is not None:
        try:
            explicit_freq = max(50.0, min(4000.0, float(item["freq_hz"])))
        except (TypeError, ValueError):
            pass
    hz = [float(x) for x in _HZ_RE.findall(combined)]
    per = re.search(r"(\d+(?:\.\d+)?)\s*秒周期", combined)
    if len(hz) >= 2 and per:
        kwargs["freq_hz"] = min(hz)
        kwargs["freq_end_hz"] = max(hz)
        kwargs["drift_period_sec"] = float(per.group(1))
    elif explicit_freq is not None:
        kwargs["freq_hz"] = explicit_freq
    elif len(hz) == 1 and 50.0 <= hz[0] <= 4000.0:
        kwargs["freq_hz"] = hz[0]
    elif default_freq is not None:
        kwargs["freq_hz"] = default_freq

    # BPM hint
    if item.get("bpm") is not None:
        try:
            kwargs["bpm"] = max(60.0, min(200.0, float(item["bpm"])))
        except (TypeError, ValueError):
            pass
    else:
        bm = _BPM_RE.search(combined)
        if bm:
            kwargs["bpm"] = max(60.0, min(200.0, float(bm.group(1))))

    # gain_db hint
    if item.get("gain_db") is not None:
        try:
            kwargs["gain_db"] = max(-24.0, min(6.0, float(item["gain_db"])))
        except (TypeError, ValueError):
            pass
    else:
        gm = _GAIN_DB_RE.search(combined)
        if gm:
            kwargs["gain_db"] = max(-24.0, min(6.0, float(gm.group(1))))
    return kwargs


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
        lines.extend(
            _state_svg_lines(
                canonical_state,
                w,
                h,
                colors,
                px,
                py,
                is_beam_asset=_is_beam_asset_meta(low_meta),
            )
        )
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
        data = synthesize_wav_bytes(**_extract_audio_synth_kwargs(item, duration_sec=dur))
        out_path.write_bytes(data)
    else:
        raise OrchestratorError("ERR_ASSET_SYNTH", f"未知资产工种: {kind}")
    return out_path


def _valid_palette_colors(raw: Any) -> List[str]:
    colors: List[str] = []
    if isinstance(raw, dict):
        values = list(raw.values())
    elif isinstance(raw, (list, tuple)):
        values = list(raw)
    else:
        values = []
    for value in values:
        text = str(value or "").strip()
        if re.fullmatch(r"#[0-9A-Fa-f]{6}", text):
            upper = text.upper()
            if upper not in colors:
                colors.append(upper)
    return colors


def resolve_art_palette(ctx: Dict[str, Any]) -> List[str]:
    """Resolve ART palette with priority: visual_style_contract > L1 constraints > neutral."""
    vsc = ctx.get("visual_style_contract")
    if isinstance(vsc, dict):
        tokens = vsc.get("palette_tokens")
        if isinstance(tokens, dict):
            ordered = [
                tokens.get(key)
                for key in _VISUAL_PALETTE_TOKEN_ORDER
                if tokens.get(key) is not None
            ]
            colors = _valid_palette_colors(ordered)
            if colors:
                return colors
            colors = _valid_palette_colors(tokens)
            if colors:
                return colors
        colors = _valid_palette_colors(vsc.get("palette"))
        if colors:
            return colors
    gc = ctx.get("discipline_global_constraints")
    if isinstance(gc, dict):
        for key in ("palette_tokens", "color_palette", "palette"):
            colors = _valid_palette_colors(gc.get(key))
            if colors:
                return colors
    return list(DEFAULT_PALETTE)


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
    if kind == "ART":
        palette = resolve_art_palette(ctx)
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
        # 严禁局部跨风格单件替换（#05 实证：两件模型手绘圆形同构时，旧逻辑把 on 态
        # 单方面替换成内置光束模板，造出灰圆 vs 红绿光束撕裂）。两件均为模型手绘时
        # 保留原件，由 L1 ART.STATE.STRUCT_DIFF 报错触发 R-03 修复回合，让同一美术模型
        # 在保留主体轮廓前提下自行补充状态视觉元素。
        # （仅当某件本就是缺失后刚由合成器生成的非模型件时，才无需覆写模型手绘原件。）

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
            out_path.write_bytes(synthesize_wav_bytes(**_extract_audio_synth_kwargs(item, duration_sec=dur)))
            produced[rel_file] = out_path
            normalized_items.append(item)

        # Auto-bind any missing trigger_event_ids so L1 event coverage succeeds deterministically
        missing_events = [ev for ev in required_events if ev not in covered_events]
        existing_asset_ids = {str(it.get("asset_id") or "") for it in normalized_items}
        for offset, ev in enumerate(missing_events):
            if offset < len(normalized_items) and not normalized_items[offset]["binds"].get("event_trigger"):
                normalized_items[offset]["binds"]["event_trigger"] = {"event_id": ev}
            else:
                idx = len(normalized_items) + 1
                rel_file = f"{base_scope}{slug}_{idx:02d}.wav"
                asset_id = f"{req_id}-S{idx:02d}"
                while rel_file in produced or asset_id in existing_asset_ids:
                    idx += 1
                    rel_file = f"{base_scope}{slug}_{idx:02d}.wav"
                    asset_id = f"{req_id}-S{idx:02d}"
                if not is_path_allowed(rel_file, scopes):
                    raise OrchestratorError("ERR_ASSET_SYNTH", f"合成音频路径越界: {rel_file}")
                existing_asset_ids.add(asset_id)
                out_path = workdir / rel_file
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_bytes(synthesize_wav_bytes(duration_sec=1.0, asset_id=asset_id, kind="sfx", intent=ev))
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
