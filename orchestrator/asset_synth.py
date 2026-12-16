from __future__ import annotations

import math
import re
import struct
import wave
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple
import yaml

from .handoff_loader import compute_file_sha256
from .schemas import ArtifactFile


DEFAULT_PALETTE = ["#1E1B18", "#C8A96B", "#8C3B2B", "#D9D2C5", "#3A4E5C"]
_HEX_RE = re.compile(r"#[0-9A-Fa-f]{6}\b")
_SIZE_STR_RE = re.compile(r"(\d+)\s*[xX×,]\s*(\d+)")
_ITEM_LIST_ALIASES = ("items", "assets", "art_assets", "audio_assets", "deliverables", "cues", "layers", "entries")
_SVG_W_RE = re.compile(r'\bwidth\s*=\s*"([0-9]+(?:\.[0-9]+)?)(?:px)?"')
_SVG_H_RE = re.compile(r'\bheight\s*=\s*"([0-9]+(?:\.[0-9]+)?)(?:px)?"')


def _parse_size_px(raw_size: Any) -> Tuple[int, int]:
    if isinstance(raw_size, (list, tuple)) and len(raw_size) == 2:
        try:
            return max(16, min(4096, int(raw_size[0]))), max(16, min(4096, int(raw_size[1])))
        except (TypeError, ValueError):
            pass
    elif isinstance(raw_size, dict):
        w = raw_size.get("width", raw_size.get("w"))
        h = raw_size.get("height", raw_size.get("h"))
        if w is not None and h is not None:
            try:
                return max(16, min(4096, int(w))), max(16, min(4096, int(h)))
            except (TypeError, ValueError):
                pass
    elif isinstance(raw_size, str):
        m = _SIZE_STR_RE.search(raw_size)
        if m:
            return max(16, min(4096, int(m.group(1)))), max(16, min(4096, int(m.group(2))))
    return 256, 256


def _extract_items_from_raw(raw_data: Dict[str, Any]) -> List[Dict[str, Any]]:
    for key in _ITEM_LIST_ALIASES:
        val = raw_data.get(key)
        if isinstance(val, list) and any(isinstance(x, dict) for x in val):
            return [dict(x) for x in val if isinstance(x, dict)]
    return []


def _existing_svg_is_compliant(path: Path, expected_w: int, expected_h: int, palette: List[str]) -> bool:
    if not path.is_file() or path.suffix.lower() != ".svg":
        return False
    try:
        txt = path.read_text(encoding="utf-8")
    except Exception:
        return False
    if "<svg" not in txt or "</svg>" not in txt:
        return False
    mw = _SVG_W_RE.search(txt)
    mh = _SVG_H_RE.search(txt)
    if not mw or not mh:
        return False
    if int(round(float(mw.group(1)))) != expected_w or int(round(float(mh.group(1)))) != expected_h:
        return False
    pal_set = {c.upper() for c in palette}
    used = {c.upper() for c in _HEX_RE.findall(txt)}
    if used and not used.issubset(pal_set):
        return False
    return True


def _extract_palette(ctx: Dict[str, Any]) -> List[str]:
    gc = ctx.get("discipline_global_constraints") or {}
    raw_pal = gc.get("color_palette")
    colors: List[str] = []
    if isinstance(raw_pal, dict):
        for v in raw_pal.values():
            s = str(v).strip().upper()
            if s.startswith("#") and len(s) == 7:
                colors.append(s)
    elif isinstance(raw_pal, list):
        for v in raw_pal:
            s = str(v).strip().upper()
            if s.startswith("#") and len(s) == 7:
                colors.append(s)
    return colors or list(DEFAULT_PALETTE)


def _normalize_asset_relpath(raw_file: str, base_dir_rel: str, fallback_name: str, default_ext: str) -> str:
    prefix = base_dir_rel.rstrip("/") + "/"
    cleaned = str(raw_file or "").replace("\\", "/").strip().lstrip("/")
    if not cleaned:
        cleaned = f"{prefix}{fallback_name}{default_ext}"
    elif not cleaned.startswith(prefix):
        leaf = Path(cleaned).name or f"{fallback_name}{default_ext}"
        cleaned = f"{prefix}{leaf}"
    if not Path(cleaned).suffix:
        cleaned = f"{cleaned}{default_ext}"
    return cleaned


def _render_procedural_svg(
    asset_id: str,
    width: int,
    height: int,
    palette: List[str],
    variant_idx: int,
    *,
    kind: str = "sprite",
    intent: str = "",
    pivot_px: Optional[Tuple[int, int]] = None,
    layer_alphas: Optional[Tuple[float, float, float]] = None,
) -> str:
    """生成透明底（背景类除外）、严格遵循色板、精确枢轴与形态区分编码的语义化矢量代理 SVG。"""
    bg = palette[0]
    primary = palette[min(1, len(palette) - 1)]
    accent = palette[min(2, len(palette) - 1)] if len(palette) > 2 else primary
    highlight = palette[variant_idx % len(palette)]
    low_meta = f"{asset_id} {kind} {intent}".lower()
    is_bg = any(k in low_meta for k in ("background", "backdrop", "scene_bg", "sky"))
    is_off = any(k in low_meta for k in ("_off", "off_", "broken", "outline", "ember", "inactive", "extinguish", "熄灯", "暗"))
    is_rewind = any(k in low_meta for k in ("rewind", "pilot", "lock", "warn", "alert", "cooldown", "回档", "锁定"))
    is_burst = any(k in low_meta for k in ("dispel", "hit", "burst", "impact", "flash", "resolve", "shock", "pulse", "驱散", "命中", "爆裂"))
    is_trail = any(k in low_meta for k in ("trail", "afterimage", "ghost", "残影", "拖尾"))
    is_beam = any(k in low_meta for k in ("beam", "cone", "light", "volume", "flare", "ray"))
    is_ui = any(k in low_meta for k in ("ui", "icon", "hud", "badge", "indicator", "frame", "panel"))

    px = pivot_px[0] if pivot_px else max(8, int(width * 0.08))
    py = pivot_px[1] if pivot_px else (height // 2)
    px = max(0, min(width, px))
    py = max(0, min(height, py))
    a_outer, a_mid, a_core = layer_alphas or (0.20, 0.42, 0.78)

    safe_comment = f"{asset_id} | kind={kind} | pivot=({px},{py})".replace("--", "-")
    lines = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">',
        f"  <!-- {safe_comment} -->",
    ]
    if is_bg:
        lines.append(f'  <rect x="0" y="0" width="{width}" height="{height}" fill="{bg}" />')
        horizon = int(height * 0.62)
        lines.append(f'  <rect x="0" y="{horizon}" width="{width}" height="{max(1, height - horizon)}" fill="{primary}" opacity="0.28" />')
    elif is_off:
        # 熄灯/断开态：空心虚线轮廓 + 零星余烬点（与实心光柱明显形态区分，非纯色差）
        lines.append(
            f'  <polygon points="{px},{max(2, py - max(4, height // 24))} {int(width * 0.85)},{max(4, int(height * 0.18))} '
            f'{int(width * 0.85)},{min(height - 4, int(height * 0.82))} {px},{min(height - 2, py + max(4, height // 24))}" '
            f'fill="none" stroke="{accent}" stroke-width="2" stroke-dasharray="14 10" opacity="0.65" />'
        )
        r_dot = max(3, min(width, height) // 48)
        for frac_x, frac_y in ((0.22, 0.56), (0.38, 0.68), (0.55, 0.74), (0.70, 0.62)):
            lines.append(
                f'  <circle cx="{int(width * frac_x)}" cy="{int(height * frac_y)}" r="{r_dot}" fill="{accent}" opacity="0.72" />'
            )
        lines.append(f'  <circle cx="{px}" cy="{py}" r="{max(4, min(width, height) // 32)}" fill="none" stroke="{accent}" stroke-width="2" stroke-dasharray="5 4" />')
    elif is_rewind:
        # 回档/锁定态：双环警示灯标 + 十字准星（独立几何形态，严禁复用实心光锥）
        r_out = max(10, min(width, height) // 3)
        r_in = max(5, r_out // 2)
        lines.append(f'  <circle cx="{px}" cy="{py}" r="{r_out}" fill="none" stroke="{accent}" stroke-width="3" stroke-dasharray="10 6" opacity="0.85" />')
        lines.append(f'  <circle cx="{px}" cy="{py}" r="{r_in}" fill="{primary}" fill-opacity="0.35" stroke="{primary}" stroke-width="2" />')
        lines.append(f'  <line x1="{max(0, px - r_out)}" y1="{py}" x2="{min(width, px + r_out)}" y2="{py}" stroke="{accent}" stroke-width="2" />')
        lines.append(f'  <line x1="{px}" y1="{max(0, py - r_out)}" x2="{px}" y2="{min(height, py + r_out)}" stroke="{accent}" stroke-width="2" />')
        lines.append(f'  <circle cx="{px}" cy="{py}" r="{max(3, r_in // 3)}" fill="{accent}" />')
    elif is_burst:
        # 驱散/命中反馈：径向扩散冲击环 + 星芒射线（与常态光锥明显形态区分）
        cx, cy = width // 2, height // 2
        r_ring = max(12, int(min(width, height) * 0.36))
        r_mid = max(8, int(min(width, height) * 0.22))
        lines.append(f'  <circle cx="{cx}" cy="{cy}" r="{r_ring}" fill="none" stroke="{primary}" stroke-width="4" stroke-dasharray="16 8" opacity="0.72" />')
        lines.append(f'  <circle cx="{cx}" cy="{cy}" r="{r_mid}" fill="{accent}" fill-opacity="0.32" stroke="{accent}" stroke-width="2" />')
        for deg in range(0, 360, 45):
            rad = math.radians(deg)
            x1, y1 = int(cx + math.cos(rad) * (r_mid * 0.6)), int(cy + math.sin(rad) * (r_mid * 0.6))
            x2, y2 = int(cx + math.cos(rad) * (r_ring * 1.15)), int(cy + math.sin(rad) * (r_ring * 1.15))
            lines.append(f'  <line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="{highlight}" stroke-width="3" opacity="0.88" />')
        lines.append(f'  <circle cx="{cx}" cy="{cy}" r="{max(4, r_mid // 3)}" fill="{highlight}" opacity="0.95" />')
    elif is_trail:
        # 拖尾/残影态：多段渐隐弧形条带
        for idx_s, (sx, op) in enumerate(((0.18, 0.14), (0.42, 0.24), (0.68, 0.36))):
            x0 = max(px, int(width * sx))
            lines.append(
                f'  <path d="M {px} {py} Q {x0} {int(height * (0.28 + idx_s * 0.08))} {width} {int(height * (0.18 + idx_s * 0.12))}" '
                f'fill="none" stroke="{primary}" stroke-width="{max(2, 6 - idx_s)}" opacity="{op}" />'
            )
    elif is_beam:
        # 亮灯/光束态：围绕精确 pivot(px,py) 向 +X 展开三层实心体积光锥（外柔/中层/亮芯）
        lines.append(
            f'  <polygon points="{px},{max(0, py - max(4, height // 32))} {width},{max(4, int(height * 0.06))} '
            f'{width},{min(height - 4, int(height * 0.94))} {px},{min(height, py + max(4, height // 32))}" '
            f'fill="{primary}" opacity="{a_outer:.2f}" />'
        )
        lines.append(
            f'  <polygon points="{px},{max(0, py - max(3, height // 48))} {width},{int(height * 0.24)} '
            f'{width},{int(height * 0.76)} {px},{min(height, py + max(3, height // 48))}" '
            f'fill="{primary}" opacity="{a_mid:.2f}" />'
        )
        lines.append(
            f'  <polygon points="{px},{max(0, py - max(2, height // 96))} {width},{int(height * 0.42)} '
            f'{width},{int(height * 0.58)} {px},{min(height, py + max(2, height // 96))}" '
            f'fill="{highlight}" opacity="{a_core:.2f}" />'
        )
        lines.append(f'  <circle cx="{px}" cy="{py}" r="{max(4, min(width, height) // 24)}" fill="{highlight}" opacity="0.90" />')
    elif is_ui:
        pad = max(4, min(width, height) // 12)
        lines.append(
            f'  <rect x="{pad}" y="{pad}" width="{max(1, width - pad * 2)}" height="{max(1, height - pad * 2)}" '
            f'rx="{max(2, pad // 2)}" fill="{bg}" fill-opacity="0.72" stroke="{primary}" stroke-width="2" />'
        )
        lines.append(
            f'  <line x1="{pad * 2}" y1="{height // 2}" x2="{max(pad * 2 + 1, width - pad * 2)}" y2="{height // 2}" '
            f'stroke="{accent}" stroke-width="3" />'
        )
    else:
        cx, cy = width // 2, height // 2
        rx, ry = max(8, int(width * 0.34)), max(8, int(height * 0.34))
        lines.append(f'  <ellipse cx="{cx}" cy="{cy}" rx="{rx}" ry="{ry}" fill="{primary}" opacity="0.28" />')
        lines.append(
            f'  <polygon points="{cx},{max(4, cy - ry)} {min(width - 4, cx + rx)},{cy} '
            f'{cx},{min(height - 4, cy + ry)} {max(4, cx - rx)},{cy}" '
            f'fill="{highlight}" fill-opacity="0.68" stroke="{accent}" stroke-width="2" />'
        )
        lines.append(f'  <circle cx="{cx}" cy="{cy}" r="{max(3, min(rx, ry) // 3)}" fill="{accent}" />')
    lines.append("</svg>\n")
    return "\n".join(lines)


def _write_procedural_wav(dest: Path, duration_sec: float, freq_hz: float = 330.0) -> None:
    sample_rate = 22050
    dur = max(0.15, min(float(duration_sec), 30.0))
    n_frames = max(1, int(round(sample_rate * dur)))
    peak_amp = int(32767 * 0.42)  # 严格不削波（峰值约 13762 << 32767）
    fade_len = min(int(sample_rate * 0.03), n_frames // 4)
    buf = bytearray()
    for i in range(n_frames):
        env = 1.0
        if fade_len > 0:
            if i < fade_len:
                env = i / float(fade_len)
            elif i > n_frames - fade_len:
                env = max(0.0, (n_frames - i) / float(fade_len))
        val = math.sin(2.0 * math.pi * freq_hz * (i / float(sample_rate))) * 0.75 + math.sin(
            2.0 * math.pi * (freq_hz * 1.5) * (i / float(sample_rate))
        ) * 0.25
        sample = max(-32000, min(32000, int(round(peak_amp * env * val))))
        buf.extend(struct.pack("<h", sample))
    dest.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(dest), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(buf))


def materialize_assets(
    ctx: Dict[str, Any],
    workdir: Path,
    existing_files: List[ArtifactFile],
) -> List[ArtifactFile]:
    """
    §4.1 确定性资产合成器：
    - 仅作用于 ART / AUD 任务；
    - 规范化模型产出的 index.yaml（裸文件名补全、缺 size_px/duration_sec/base_frame_id/事件绑定补齐）；
    - 用确定性合成器生成色板合规 SVG 与无削波 16-bit PCM WAV，彻底杜绝文本模型手写二进制失败。
    """
    kind = str(ctx.get("kind") or "").upper()
    if kind not in ("ART", "AUD"):
        return existing_files

    req = ctx.get("requirement") or {}
    req_id = str(req.get("req_id") or ctx.get("task_id") or "").strip()
    if not req_id:
        return existing_files
    slug = req_id.lower()
    sub = "art" if kind == "ART" else "audio"
    base_dir_rel = f"game/assets/{sub}/{slug}"
    idx_rel = f"{base_dir_rel}/index.yaml"
    root_res = workdir.resolve()
    idx_path = root_res / idx_rel

    # 查找模型可能写入的 index.yaml 或 index.json
    if not idx_path.exists():
        alt_json = root_res / f"{base_dir_rel}/index.json"
        if alt_json.exists():
            raw_data = yaml.safe_load(alt_json.read_text(encoding="utf-8")) or {}
        else:
            raw_data = {}
    else:
        raw_data = yaml.safe_load(idx_path.read_text(encoding="utf-8")) or {}

    if not isinstance(raw_data, dict):
        raw_data = {}
    items: List[Dict[str, Any]] = _extract_items_from_raw(raw_data)
    # 清除别名字典键（如 assets / audio_assets / deliverables），避免与规范化后的 items 发生自相矛盾
    for alias_key in _ITEM_LIST_ALIASES:
        if alias_key != "items" and alias_key in raw_data:
            raw_data.pop(alias_key, None)

    if not items:
        if kind == "ART":
            items = [
                {
                    "asset_id": f"{req_id}-A01",
                    "req_id": req_id,
                    "file": f"{base_dir_rel}/{slug}_01.svg",
                    "kind": "sprite",
                    "size_px": [256, 256],
                }
            ]
        else:
            items = [
                {
                    "asset_id": f"{req_id}-S01",
                    "req_id": req_id,
                    "file": f"{base_dir_rel}/{slug}_01.wav",
                    "kind": "sfx",
                    "duration_sec": 1.5,
                }
            ]

    synthesized_paths: List[str] = []
    if kind == "ART":
        palette = _extract_palette(ctx)
        reuse_group = str(req.get("reuse_group") or "").strip()
        canonical_base_frame = f"{reuse_group}-base" if reuse_group else ""
        if reuse_group:
            for it in items:
                if it.get("base_frame_id"):
                    canonical_base_frame = str(it["base_frame_id"]).strip()
                    break

        for idx, it in enumerate(items, start=1):
            it["req_id"] = req_id
            it["asset_id"] = str(it.get("asset_id") or it.get("id") or f"{req_id}-A{idx:02d}")
            it["kind"] = str(it.get("kind") or it.get("type") or "sprite")
            w, h = _parse_size_px(it.get("size_px") or it.get("size") or it.get("dimensions"))
            it["size_px"] = [w, h]
            if reuse_group:
                it["base_frame_id"] = canonical_base_frame

            raw_file = str(it.get("file") or it.get("path") or "")
            rel = _normalize_asset_relpath(raw_file, base_dir_rel, f"{slug}_{idx:02d}", ".svg")
            # 统一输出合规矢量 SVG（若模型已写出尺寸与色板完全合规的 SVG 则保留，否则确定性合成）
            dest = (root_res / rel).resolve()
            if not dest.is_relative_to(root_res):
                rel = f"{base_dir_rel}/{slug}_{idx:02d}.svg"
                dest = (root_res / rel).resolve()
            if dest.suffix.lower() != ".svg":
                rel = str(Path(rel).with_suffix(".svg")).replace("\\", "/")
                dest = (root_res / rel).resolve()
            it["file"] = rel
            if not _existing_svg_is_compliant(dest, w, h, palette):
                dest.parent.mkdir(parents=True, exist_ok=True)
                intent_text = str(it.get("intent") or it.get("description") or it.get("role") or "")
                pivot_val: Optional[Tuple[int, int]] = None
                raw_piv = it.get("pivot_px")
                if isinstance(raw_piv, (list, tuple)) and len(raw_piv) == 2:
                    try:
                        pivot_val = (int(raw_piv[0]), int(raw_piv[1]))
                    except (TypeError, ValueError):
                        pivot_val = None
                layer_alphas_val: Optional[Tuple[float, float, float]] = None
                rc = raw_data.get("render_contract") if isinstance(raw_data.get("render_contract"), dict) else {}
                pla = rc.get("peak_layer_alpha") if isinstance(rc.get("peak_layer_alpha"), dict) else None
                if pla:
                    try:
                        vals = [float(pla[k]) for k in ("outer", "middle", "core") if k in pla]
                        if len(vals) == 3:
                            layer_alphas_val = (vals[0], vals[1], vals[2])
                    except (TypeError, ValueError):
                        layer_alphas_val = None
                dest.write_text(
                    _render_procedural_svg(
                        it["asset_id"],
                        w,
                        h,
                        palette,
                        idx,
                        kind=it["kind"],
                        intent=intent_text,
                        pivot_px=pivot_val,
                        layer_alphas=layer_alphas_val,
                    ),
                    encoding="utf-8",
                    newline="\n",
                )
            synthesized_paths.append(rel)

    else:  # AUD
        req_events = [str(e).strip() for e in (req.get("trigger_event_ids") or []) if str(e).strip()]
        covered: Set[str] = set()
        for idx, it in enumerate(items, start=1):
            it["req_id"] = req_id
            it["asset_id"] = str(it.get("asset_id") or it.get("id") or f"{req_id}-S{idx:02d}")
            it["kind"] = str(it.get("kind") or it.get("type") or "sfx")
            raw_dur = it.get("duration_sec", it.get("duration", 1.5))
            try:
                orig_dur = float(raw_dur)
                if not math.isfinite(orig_dur) or orig_dur <= 0:
                    orig_dur = 1.5
            except (TypeError, ValueError):
                orig_dur = 1.5
            dur = round(max(0.2, min(orig_dur, 8.0)), 3)
            if orig_dur > 8.0:
                it["target_loop_sec"] = round(orig_dur, 3)
            it["duration_sec"] = dur

            raw_file = str(it.get("file") or it.get("path") or "")
            rel = _normalize_asset_relpath(raw_file, base_dir_rel, f"{slug}_{idx:02d}", ".wav")
            dest = (root_res / rel).resolve()
            if not dest.is_relative_to(root_res) or dest.suffix.lower() != ".wav":
                rel = f"{base_dir_rel}/{slug}_{idx:02d}.wav"
                dest = (root_res / rel).resolve()
            it["file"] = rel
            _write_procedural_wav(dest, dur, freq_hz=220.0 + (idx % 12) * 45.0)
            synthesized_paths.append(rel)

            binds = it.get("binds")
            if isinstance(binds, dict):
                et = binds.get("event_trigger")
                if isinstance(et, dict) and et.get("event_id"):
                    covered.add(str(et["event_id"]))

        # 若需求声明了 trigger_event_ids 但 index 未覆盖全，补齐绑定并合成对应 WAV
        missing_events = [ev for ev in req_events if ev not in covered]
        for ev in missing_events:
            # 优先挂到尚无 event_trigger 的条目上；否则追加一条新条目
            free_slot = next(
                (it for it in items if not (isinstance(it.get("binds"), dict) and isinstance(it["binds"].get("event_trigger"), dict) and it["binds"]["event_trigger"].get("event_id"))),
                None,
            )
            if free_slot is not None:
                binds = dict(free_slot.get("binds") or {})
                binds["event_trigger"] = {"event_id": ev}
                free_slot["binds"] = binds
            else:
                idx = len(items) + 1
                rel = f"{base_dir_rel}/{slug}_{idx:02d}.wav"
                dest = (root_res / rel).resolve()
                _write_procedural_wav(dest, 1.2, freq_hz=260.0 + idx * 55.0)
                synthesized_paths.append(rel)
                items.append(
                    {
                        "asset_id": f"{req_id}-S{idx:02d}",
                        "req_id": req_id,
                        "file": rel,
                        "kind": "sfx",
                        "duration_sec": 1.2,
                        "binds": {"event_trigger": {"event_id": ev}},
                    }
                )

    raw_data["req_id"] = req_id
    raw_data["items"] = items
    idx_path.parent.mkdir(parents=True, exist_ok=True)
    idx_path.write_text(yaml.safe_dump(raw_data, allow_unicode=True, sort_keys=False), encoding="utf-8", newline="\n")

    # 汇总最终落盘清单（过滤掉已替换的坏文件名，确保每个声明文件存在且 SHA-256 精确）
    by_path: Dict[str, ArtifactFile] = {}
    for af in existing_files:
        p = root_res / af.path
        if p.exists() and p.is_file():
            by_path[af.path] = ArtifactFile(path=af.path, sha256=compute_file_sha256(p))
    for rel in [idx_rel, *synthesized_paths]:
        p = root_res / rel
        if p.exists() and p.is_file():
            by_path[rel] = ArtifactFile(path=rel, sha256=compute_file_sha256(p))
    return [by_path[k] for k in sorted(by_path.keys())]
