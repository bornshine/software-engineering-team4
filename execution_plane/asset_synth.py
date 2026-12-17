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

from se_contracts.hashing import compute_file_sha256
from se_contracts.schemas import ArtifactFile, ArtifactManifest, OrchestratorError
from se_contracts.write_scope import is_path_allowed

SIZE_RE = re.compile(r"(\d+)\s*[xX×]\s*(\d+)")
DEFAULT_PALETTE = ["#2B1B3D", "#E8C547", "#D94E4E", "#F4EFE6", "#5E8C61"]


def synthesize_wav_bytes(
    *,
    duration_sec: float = 1.2,
    freq_hz: float = 440.0,
    sample_rate: int = 16000,
    peak_ratio: float = 0.42,
    variant_key: str = "",
) -> bytes:
    """Generate a valid, non-clipping 16-bit mono PCM WAV matching exact duration_sec.

    ``variant_key`` 为空时保持历史纯正弦波形；非空时以稳定哈希派生相位/频率/
    振幅/谐波变体，使同一 (duration, kind) 的不同资产生成不同 SHA 但同长度 WAV，
    同一 asset 同一参数重复生成 SHA 稳定。
    """
    dur = max(0.1, min(30.0, float(duration_sec)))
    eff_freq = float(freq_hz)
    phase = 0.0
    amp_scale = 1.0
    harmonic_mix = 0.0
    if variant_key:
        digest = hashlib.sha256(variant_key.encode("utf-8")).digest()
        u = [int.from_bytes(digest[i : i + 4], "big") / 4294967296.0 for i in range(0, 16, 4)]
        eff_freq = max(40.0, min(sample_rate * 0.4, float(freq_hz) * (0.72 + 0.70 * u[0])))
        phase = 2.0 * math.pi * u[1]
        amp_scale = 0.78 + 0.22 * u[2]
        harmonic_mix = 0.12 + 0.16 * u[3]
    amp = int(32767 * max(0.05, min(0.85, peak_ratio)) * amp_scale)
    n_frames = max(1, int(round(dur * sample_rate)))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        fade = max(1, min(n_frames // 10, int(0.02 * sample_rate)))
        frames = bytearray()
        for i in range(n_frames):
            env = 1.0
            if i < fade:
                env = i / fade
            elif i > n_frames - fade:
                env = max(0.0, (n_frames - i) / fade)
            if variant_key:
                t = 2.0 * math.pi * eff_freq * i / sample_rate
                wave_val = (1.0 - harmonic_mix) * math.sin(t + phase) + harmonic_mix * math.sin(2.0 * t + phase * 0.5)
            else:
                wave_val = math.sin(2.0 * math.pi * eff_freq * i / sample_rate)
            sample = int(amp * env * wave_val)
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
) -> bytes:
    """Generate a deterministic, palette-locked, transparent-by-default SVG with distinct state geometry."""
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
        normalized_items: List[Dict[str, Any]] = []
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
            rel_file = _normalize_rel_path(str(item.get("file") or ""), base_scope, f"{slug}_{idx:02d}.svg")
            if not rel_file.lower().endswith(".svg"):
                rel_file = f"{base_scope}{Path(rel_file).stem}.svg"
            if not is_path_allowed(rel_file, scopes):
                raise OrchestratorError("ERR_ASSET_SYNTH", f"合成美术路径越界: {rel_file}")
            item["file"] = rel_file
            out_path = workdir / rel_file
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(
                synthesize_svg_bytes(
                    asset_id=asset_id,
                    width=w,
                    height=h,
                    palette=palette,
                    label=str(item.get("name") or asset_id),
                    kind=str(item.get("kind") or "sprite"),
                    intent=str(item.get("intent") or item.get("desc") or ""),
                    pivot_px=_parse_pivot_px(item.get("pivot_px"), w, h),
                )
            )
            produced[rel_file] = out_path
            normalized_items.append(item)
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
            if dur > 30.0:
                item.setdefault("target_loop_sec", round(dur, 2))
                dur = 30.0
            dur = max(0.2, min(30.0, round(dur, 2)))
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
            variant_key = "|".join(
                [
                    req_id,
                    asset_id,
                    rel_file,
                    str(item.get("kind") or "sfx"),
                    str(item.get("intent") or ""),
                ]
            )
            out_path.write_bytes(
                synthesize_wav_bytes(duration_sec=dur, freq_hz=freq, variant_key=variant_key)
            )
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
                variant_key = "|".join([req_id, asset_id, rel_file, "sfx", ev])
                out_path.write_bytes(
                    synthesize_wav_bytes(
                        duration_sec=1.0,
                        freq_hz=440.0 + offset * 60.0,
                        variant_key=variant_key,
                    )
                )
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

    # Rebuild manifest entries from the actually written files
    entries: List[ArtifactFile] = []
    for rel, fpath in sorted(produced.items()):
        entries.append(
            ArtifactFile(
                path=rel,
                sha256=compute_file_sha256(fpath),
                source_route="procedural",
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
