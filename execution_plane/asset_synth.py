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
        for i in range(n_frames):
            env = 1.0
            if i < fade:
                env = i / fade
            elif i > n_frames - fade:
                env = max(0.0, (n_frames - i) / fade)
            sample = int(amp * env * math.sin(2.0 * math.pi * freq_hz * i / sample_rate))
            sample = max(-32766, min(32766, sample))
            frames.extend(struct.pack("<h", sample))
        wf.writeframes(bytes(frames))
    return buf.getvalue()


def synthesize_svg_bytes(
    *,
    asset_id: str,
    width: int,
    height: int,
    palette: List[str],
    label: str = "",
) -> bytes:
    """Generate a deterministic, palette-locked SVG with exact width/height."""
    w = max(8, int(width))
    h = max(8, int(height))
    colors = [c.upper() for c in palette if re.fullmatch(r"#[0-9A-Fa-f]{6}", str(c).strip())] or list(DEFAULT_PALETTE)
    seed = int(hashlib.sha256(asset_id.encode("utf-8")).hexdigest()[:8], 16)
    bg = colors[seed % len(colors)]
    fg = colors[(seed + 1) % len(colors)]
    accent = colors[(seed + 2) % len(colors)]
    safe_label = re.sub(r"[<>&\"']", "", (label or asset_id))[:32]
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 {w} {h}">'
        f'<rect width="{w}" height="{h}" fill="{bg}"/>'
        f'<rect x="{max(2, w // 12)}" y="{max(2, h // 12)}" width="{max(4, w - w // 6)}" '
        f'height="{max(4, h - h // 6)}" rx="{max(2, min(w, h) // 16)}" fill="{fg}" stroke="{accent}" stroke-width="2"/>'
        f'<circle cx="{w // 2}" cy="{h // 2}" r="{max(3, min(w, h) // 5)}" fill="{accent}"/>'
        f'<title>{safe_label}</title>'
        f"</svg>\n"
    )
    return svg.encode("utf-8")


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

    items = raw_data.get("items") if isinstance(raw_data, dict) else (raw_data if isinstance(raw_data, list) else None)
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
            dur = max(0.2, min(15.0, round(dur, 2)))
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
