"""8 项 0-Token L1 确定性视觉硬门与纯标准库 PNG 解析（Item 46 Phase 1B）。

设计约束：
- 零新增外部强依赖：本机有 Pillow 时优先用 Pillow 加速像素统计，否则自动回退
  到本文件内置的纯 Python PNG（zlib/struct）解码与像素统计；
- 所有阈值/上限均登记在 ``se_contracts/limits.py``；
- 8 项检查全部输出结构化 ``check_records``，可离线运行、秒级执行。
"""

from __future__ import annotations

import base64
import io
import json
import os
import re
import struct
import zlib
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from pydantic import BaseModel, ConfigDict, Field

from . import limits
from .schemas import VISUAL_DEFAULT_CONTRAST_BASELINE, VISUAL_PALETTE_TOKEN_KEYS
from .visual_contract import normalize_hex_color, wcag_contrast_ratio, wcag_relative_luminance

try:  # Pillow 仅作为可选加速后端；缺失时自动走纯 Python 兜底。
    from PIL import Image as _PILImage  # type: ignore
    from PIL import ImageChops as _PILImageChops  # type: ignore
    from PIL import ImageStat as _PILImageStat  # type: ignore
except Exception:  # pragma: no cover - 环境中没有 Pillow 时走纯标准库路径
    _PILImage = None
    _PILImageChops = None
    _PILImageStat = None

VISUAL_L1_REPORT_SCHEMA_VERSION = "visual_l1_report/v1"
VISUAL_GATE_V1_ENV = "SE_VISUAL_GATE_V1"

VISUAL_CHECK_ORDER: Tuple[str, ...] = (
    "VIS.NON_BLANK",
    "VIS.CONTRAST_WCAG",
    "VIS.ASPECT_AND_SCALE",
    "VIS.TRANSIENT_LEAK",
    "VIS.STATE_VISUAL_DIFF",
    "VIS.NO_OVERLAP_OR_CLIP",
    "VIS.PALETTE_COHERENCE",
    "VIS.NO_RAW_ENGINE_TOKENS",
)

_PNG_SIG = b"\x89PNG\r\n\x1a\n"
_CSS_RGB_RE = re.compile(
    r"rgba?\(\s*([0-9.]+)\s*,\s*([0-9.]+)\s*,\s*([0-9.]+)(?:\s*,\s*([0-9.]+))?\s*\)",
    re.IGNORECASE,
)
_HEX_COLOR_RE = re.compile(r"^#([0-9A-Fa-f]{6})$")
_RAW_SYMBOL_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:ST|EVT|IN)_[A-Z0-9][A-Za-z0-9_]*(?![A-Za-z0-9_])"
)
_RAW_MISC_RE = re.compile(r"(?<![A-Za-z0-9_])(?:TODO|undefined|NaN)(?![A-Za-z0-9_])")
_RAW_STATE_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:READY|PLAYING|WON|LOST)(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_TRANSIENT_KEYWORDS = (
    "flash", "stamp", "transient", "burst", "hit", "miss", "pulse",
)


class VisualL1CheckRecord(BaseModel):
    model_config = ConfigDict(extra="allow")

    check_id: str
    passed: bool
    severity: str = "BLOCKING"
    metrics: Dict[str, Any] = Field(default_factory=dict)
    violations: List[Dict[str, Any]] = Field(default_factory=list)
    skipped: bool = False
    detail: str = ""


class VisualL1Report(BaseModel):
    model_config = ConfigDict(extra="allow")

    schema_version: str = VISUAL_L1_REPORT_SCHEMA_VERSION
    captured: bool = False
    skip_reason: str = ""
    passed: bool = False
    failed_checks: List[str] = Field(default_factory=list)
    check_records: List[VisualL1CheckRecord] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)

    def record(self, check_id: str) -> Optional[VisualL1CheckRecord]:
        for item in self.check_records:
            if item.check_id == check_id:
                return item
        return None


def visual_gate_v1_enabled() -> bool:
    """Feature switch: default ON; explicit 0/false/off disables."""
    raw = os.environ.get(VISUAL_GATE_V1_ENV)
    if raw is None:
        return True
    return str(raw).strip().lower() not in ("0", "false", "off", "no", "disabled")


def _as_dict(value: Any) -> Dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        try:
            data = dump(mode="json")
            return data if isinstance(data, dict) else {}
        except TypeError:
            try:
                data = dump()
                return data if isinstance(data, dict) else {}
            except Exception:
                return {}
    return {}


# ---------------------------------------------------------------------------
# PNG 编解码（优先 Pillow，缺失时纯 Python zlib/struct 兜底）
# ---------------------------------------------------------------------------

def encode_png_rgba(width: int, height: int, rgba: bytes) -> bytes:
    """Encode RGBA8 pixels into a valid PNG (pure standard library)."""
    w = max(1, int(width))
    h = max(1, int(height))
    raw = bytearray()
    stride = w * 4
    for y in range(h):
        raw.append(0)
        raw.extend(rgba[y * stride:(y + 1) * stride])

    def _chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)
    return (
        _PNG_SIG
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(bytes(raw), 6))
        + _chunk(b"IEND", b"")
    )


def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def _decode_png_pure(data: bytes) -> Tuple[int, int, bytes]:
    if not data.startswith(_PNG_SIG):
        raise ValueError("not_a_png")
    pos = len(_PNG_SIG)
    width = height = bit_depth = color_type = interlace = 0
    idat_parts: List[bytes] = []
    palette: List[Tuple[int, int, int]] = []
    trns = b""
    while pos + 8 <= len(data):
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        tag = data[pos + 4:pos + 8]
        payload = data[pos + 8:pos + 8 + length]
        pos += 12 + length
        if tag == b"IHDR":
            width, height, bit_depth, color_type, _comp, _filter, interlace = struct.unpack(
                ">IIBBBBB", payload
            )
        elif tag == b"PLTE":
            palette = [
                (payload[i], payload[i + 1], payload[i + 2])
                for i in range(0, len(payload) - 2, 3)
            ]
        elif tag == b"tRNS":
            trns = payload
        elif tag == b"IDAT":
            idat_parts.append(payload)
        elif tag == b"IEND":
            break
    if width <= 0 or height <= 0:
        raise ValueError("invalid_png_dimensions")
    if bit_depth != 8 or interlace != 0:
        raise ValueError("unsupported_png_format")
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(color_type)
    if channels is None:
        raise ValueError("unsupported_png_color_type")
    raw = zlib.decompress(b"".join(idat_parts))
    stride = width * channels
    rows: List[bytearray] = []
    prev = bytearray(stride)
    offset = 0
    for _y in range(height):
        if offset + 1 + stride > len(raw):
            raise ValueError("truncated_png_scanline")
        ftype = raw[offset]
        offset += 1
        line = bytearray(raw[offset:offset + stride])
        offset += stride
        if ftype == 1:
            for i in range(channels, stride):
                line[i] = (line[i] + line[i - channels]) & 0xFF
        elif ftype == 2:
            for i in range(stride):
                line[i] = (line[i] + prev[i]) & 0xFF
        elif ftype == 3:
            for i in range(stride):
                left = line[i - channels] if i >= channels else 0
                line[i] = (line[i] + ((left + prev[i]) >> 1)) & 0xFF
        elif ftype == 4:
            for i in range(stride):
                left = line[i - channels] if i >= channels else 0
                up = prev[i]
                upleft = prev[i - channels] if i >= channels else 0
                line[i] = (line[i] + _paeth(left, up, upleft)) & 0xFF
        elif ftype != 0:
            raise ValueError("unsupported_png_filter")
        rows.append(line)
        prev = line
    out = bytearray(width * height * 4)
    o = 0
    for row in rows:
        if color_type == 6:
            out[o:o + width * 4] = row
            o += width * 4
            continue
        if color_type == 2:
            for x in range(width):
                base = x * 3
                out[o:o + 4] = bytes((row[base], row[base + 1], row[base + 2], 255))
                o += 4
            continue
        if color_type == 0:
            for x in range(width):
                g = row[x]
                out[o:o + 4] = bytes((g, g, g, 255))
                o += 4
            continue
        if color_type == 4:
            for x in range(width):
                g = row[x * 2]
                out[o:o + 4] = bytes((g, g, g, row[x * 2 + 1]))
                o += 4
            continue
        if color_type == 3:
            for x in range(width):
                idx = row[x]
                if idx < len(palette):
                    r, g, b = palette[idx]
                else:
                    r = g = b = 0
                alpha = trns[idx] if idx < len(trns) else 255
                out[o:o + 4] = bytes((r, g, b, alpha))
                o += 4
    return width, height, bytes(out)


def decode_png_rgba(data: bytes, *, prefer_pillow: bool = True) -> Tuple[int, int, bytes]:
    """Decode PNG bytes into ``(width, height, rgba_bytes)``."""
    if prefer_pillow and _PILImage is not None:
        try:
            with _PILImage.open(io.BytesIO(data)) as im:
                converted = im.convert("RGBA")
                return converted.width, converted.height, converted.tobytes()
        except Exception:
            pass
    return _decode_png_pure(data)


class _LoadedImage:
    """Thin wrapper over either a Pillow RGBA image or raw RGBA bytes."""

    def __init__(self, *, pil: Any = None, width: int = 0, height: int = 0, rgba: bytes = b"") -> None:
        self.pil = pil
        self.width = int(pil.width if pil is not None else width)
        self.height = int(pil.height if pil is not None else height)
        self.rgba = rgba


def _load_image_from_bytes(data: bytes, *, prefer_pillow: bool) -> _LoadedImage:
    if prefer_pillow and _PILImage is not None:
        try:
            with _PILImage.open(io.BytesIO(data)) as im:
                converted = im.convert("RGBA")
                copied = converted.copy()
                return _LoadedImage(pil=copied)
        except Exception:
            pass
    width, height, rgba = _decode_png_pure(data)
    return _LoadedImage(width=width, height=height, rgba=rgba)


def _load_frame_image(frame: Dict[str, Any], cache: Dict[str, Optional[_LoadedImage]], prefer_pillow: bool) -> Optional[_LoadedImage]:
    key = str(frame.get("path") or "")
    if key and key in cache:
        return cache[key]
    data: Optional[bytes] = None
    if key:
        path = Path(key)
        try:
            if path.is_file():
                data = path.read_bytes()
        except OSError:
            data = None
    if data is None and frame.get("png_base64"):
        try:
            data = base64.b64decode(str(frame.get("png_base64")))
        except Exception:
            data = None
    loaded: Optional[_LoadedImage] = None
    if data:
        try:
            loaded = _load_image_from_bytes(data, prefer_pillow=prefer_pillow)
        except Exception:
            loaded = None
    if key:
        cache[key] = loaded
    return loaded


def _resolve_stage_crop(
    stage_rect: Any,
    viewport: Any,
    image_width: int,
    image_height: int,
) -> Tuple[int, int, int, int]:
    rect = _extract_rect(stage_rect)
    if rect is None or rect[2] <= 0 or rect[3] <= 0:
        return 0, 0, image_width, image_height
    x, y, w, h = rect
    vp = viewport if isinstance(viewport, dict) else {}
    vw = float(vp.get("width") or vp.get("w") or image_width or 1)
    vh = float(vp.get("height") or vp.get("h") or image_height or 1)
    scale_x = float(image_width) / max(1.0, vw)
    scale_y = float(image_height) / max(1.0, vh)
    x0 = max(0, min(image_width - 1, int(round(x * scale_x))))
    y0 = max(0, min(image_height - 1, int(round(y * scale_y))))
    x1 = max(x0 + 1, min(image_width, int(round((x + w) * scale_x))))
    y1 = max(y0 + 1, min(image_height, int(round((y + h) * scale_y))))
    return x0, y0, x1 - x0, y1 - y0


def _rgb_to_hex(rgb: Sequence[int]) -> str:
    r, g, b = (max(0, min(255, int(v))) for v in rgb[:3])
    return f"#{r:02X}{g:02X}{b:02X}"


def _image_stats(
    image: _LoadedImage,
    crop: Tuple[int, int, int, int],
    *,
    color_tolerance: Optional[int] = None,
) -> Dict[str, Any]:
    tol = int(color_tolerance if color_tolerance is not None else limits.VISUAL_NON_BLANK_COLOR_TOLERANCE)
    x, y, w, h = crop
    pixel_count = max(1, w * h)
    if image.pil is not None:
        crop_img = image.pil.crop((x, y, x + w, y + h)).convert("RGB")
        colors = crop_img.getcolors(maxcolors=min(pixel_count, 65536))
        if colors is None:
            sample = crop_img.resize((min(w, 120), min(h, 120)))
            sample_colors = sample.getcolors(maxcolors=min(sample.width * sample.height, 65536)) or []
            colors = sample_colors
        if not colors:
            dominant = (0, 0, 0)
        else:
            dominant = max(colors, key=lambda item: item[0])[1]
        dominant_hex = _rgb_to_hex(dominant)
        solid = _PILImage.new("RGB", (w, h), dominant)
        diff = _PILImageChops.difference(crop_img, solid)
        r, g, b = diff.split()
        merged = _PILImageChops.lighter(_PILImageChops.lighter(r, g), b)
        mask = merged.point(lambda v: 255 if v > tol else 0)
        non_bg = mask.histogram()[255]
        non_bg_ratio = float(non_bg) / float(pixel_count)
        luminance = _PILImageStat.Stat(crop_img.convert("L")).mean[0] / 255.0
        return {
            "width": w,
            "height": h,
            "pixel_count": pixel_count,
            "non_bg_ratio": round(non_bg_ratio, 6),
            "dominant_color": dominant_hex,
            "mean_luminance": round(float(luminance), 6),
        }
    # Pure Python fallback.
    stride = image.width * 4
    counts: Dict[Tuple[int, int, int], int] = {}
    for py in range(y, y + h):
        row_off = py * stride
        for px in range(x, x + w):
            idx = row_off + px * 4
            key = (image.rgba[idx], image.rgba[idx + 1], image.rgba[idx + 2])
            counts[key] = counts.get(key, 0) + 1
    dominant = max(counts.items(), key=lambda item: item[1])[0] if counts else (0, 0, 0)
    dr, dg, db = dominant
    non_bg = 0
    lum_sum = 0.0
    for py in range(y, y + h):
        row_off = py * stride
        for px in range(x, x + w):
            idx = row_off + px * 4
            r0, g0, b0 = image.rgba[idx], image.rgba[idx + 1], image.rgba[idx + 2]
            if max(abs(r0 - dr), abs(g0 - dg), abs(b0 - db)) > tol:
                non_bg += 1
            lum_sum += 0.2126 * r0 + 0.7152 * g0 + 0.0722 * b0
    return {
        "width": w,
        "height": h,
        "pixel_count": pixel_count,
        "non_bg_ratio": round(float(non_bg) / float(pixel_count), 6),
        "dominant_color": _rgb_to_hex(dominant),
        "mean_luminance": round((lum_sum / pixel_count) / 255.0, 6),
    }


def _image_diff_ratio(
    image_a: _LoadedImage,
    crop_a: Tuple[int, int, int, int],
    image_b: _LoadedImage,
    crop_b: Tuple[int, int, int, int],
    *,
    tolerance: int = 12,
) -> float:
    w = max(1, min(crop_a[2], crop_b[2]))
    h = max(1, min(crop_a[3], crop_b[3]))
    xa, ya = crop_a[0], crop_a[1]
    xb, yb = crop_b[0], crop_b[1]
    if image_a.pil is not None and image_b.pil is not None:
        ca = image_a.pil.crop((xa, ya, xa + w, ya + h)).convert("RGB")
        cb = image_b.pil.crop((xb, yb, xb + w, yb + h)).convert("RGB")
        diff = _PILImageChops.difference(ca, cb)
        r, g, b = diff.split()
        merged = _PILImageChops.lighter(_PILImageChops.lighter(r, g), b)
        mask = merged.point(lambda v: 255 if v > tolerance else 0)
        changed = mask.histogram()[255]
        return float(changed) / float(max(1, w * h))
    stride_a = image_a.width * 4
    stride_b = image_b.width * 4
    changed = 0
    for row in range(h):
        off_a = (ya + row) * stride_a + xa * 4
        off_b = (yb + row) * stride_b + xb * 4
        for col in range(w):
            ia = off_a + col * 4
            ib = off_b + col * 4
            if max(
                abs(image_a.rgba[ia] - image_b.rgba[ib]),
                abs(image_a.rgba[ia + 1] - image_b.rgba[ib + 1]),
                abs(image_a.rgba[ia + 2] - image_b.rgba[ib + 2]),
            ) > tolerance:
                changed += 1
    return float(changed) / float(max(1, w * h))


def analyze_png_bytes(
    data: bytes,
    stage_rect: Any = None,
    viewport: Any = None,
    *,
    prefer_pillow: bool = True,
    color_tolerance: Optional[int] = None,
) -> Dict[str, Any]:
    """Analyze a PNG screenshot: crop stage rect and return pixel statistics."""
    image = _load_image_from_bytes(data, prefer_pillow=prefer_pillow)
    crop = _resolve_stage_crop(stage_rect, viewport, image.width, image.height)
    stats = _image_stats(image, crop, color_tolerance=color_tolerance)
    stats["image_width"] = image.width
    stats["image_height"] = image.height
    stats["crop_rect"] = list(crop)
    stats["stage_rect"] = list(crop)
    return stats


def analyze_png_data_url(
    data_url: Any,
    *,
    prefer_pillow: bool = True,
) -> Optional[Dict[str, Any]]:
    """Analyze a ``data:image/png;base64,...`` URL (canvas.toDataURL)."""
    text = str(data_url or "")
    if not text.startswith("data:image/png"):
        return None
    _head, _, payload = text.partition(",")
    if not payload:
        return None
    try:
        raw = base64.b64decode(payload)
    except Exception:
        return None
    try:
        return analyze_png_bytes(
            raw, None, None, prefer_pillow=prefer_pillow
        )
    except Exception:
        return None


# ---------------------------------------------------------------------------
# DOM telemetry helpers
# ---------------------------------------------------------------------------

def _parse_color(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    hex_norm = normalize_hex_color(text)
    if hex_norm:
        return hex_norm
    if len(text) == 4 and text.startswith("#"):
        expanded = "#" + "".join(ch * 2 for ch in text[1:])
        return normalize_hex_color(expanded)
    m = _CSS_RGB_RE.fullmatch(text)
    if m:
        try:
            r, g, b = (int(round(float(m.group(i)))) for i in (1, 2, 3))
            alpha = float(m.group(4)) if m.group(4) is not None else 1.0
        except (TypeError, ValueError):
            return None
        if alpha <= 0.0:
            return None
        return _rgb_to_hex((r, g, b))
    return None


def _extract_rect(raw: Any) -> Optional[Tuple[float, float, float, float]]:
    if not isinstance(raw, dict):
        return None
    if all(k in raw for k in ("left", "top", "right", "bottom")):
        try:
            left = float(raw["left"])
            top = float(raw["top"])
            right = float(raw["right"])
            bottom = float(raw["bottom"])
            return left, top, max(0.0, right - left), max(0.0, bottom - top)
        except (TypeError, ValueError):
            return None
    nested = raw.get("rect") if isinstance(raw.get("rect"), dict) else raw
    try:
        x = float(nested.get("x", nested.get("left", 0)) or 0)
        y = float(nested.get("y", nested.get("top", 0)) or 0)
        w = float(nested.get("width", nested.get("w", 0)) or 0)
        h = float(nested.get("height", nested.get("h", 0)) or 0)
    except (TypeError, ValueError):
        return None
    return x, y, w, h


def _text_visible(item: Dict[str, Any]) -> bool:
    if not isinstance(item, dict):
        return False
    if item.get("hidden") or item.get("sr_only") or item.get("srOnly") or item.get("aria_hidden"):
        return False
    if item.get("visible") is False:
        return False
    return True


def _frame_state(frame: Dict[str, Any]) -> str:
    return str(frame.get("state") or "").strip().lower()


def _frame_dom(frame: Dict[str, Any]) -> Dict[str, Any]:
    dom = frame.get("dom_telemetry")
    return dom if isinstance(dom, dict) else {}


def _frame_drawn_assets(frame: Dict[str, Any]) -> List[Dict[str, Any]]:
    raw = frame.get("drawn_assets")
    if not isinstance(raw, list):
        raw = _frame_dom(frame).get("drawn_assets")
    if not isinstance(raw, list):
        return []
    return [dict(item) for item in raw if isinstance(item, dict)]


def _normalize_drawn_asset(item: Dict[str, Any]) -> Dict[str, Any]:
    def _num(*keys: str) -> float:
        for key in keys:
            if item.get(key) is None:
                continue
            try:
                return float(item.get(key))
            except (TypeError, ValueError):
                continue
        return 0.0

    file_rel = str(item.get("file") or item.get("src") or item.get("path") or "").strip()
    asset_id = str(item.get("id") or item.get("asset_id") or "").strip()
    if not asset_id and file_rel:
        asset_id = file_rel.replace("\\", "/").rsplit("/", 1)[-1].rsplit(".", 1)[0]
    layer = str(item.get("layer") or "core_entities").strip().lower()
    lifecycle = str(item.get("lifecycle") or item.get("life_cycle") or "").strip().lower()
    return {
        "id": asset_id,
        "file": file_rel,
        "basename": file_rel.replace("\\", "/").rsplit("/", 1)[-1].lower(),
        "stem": file_rel.replace("\\", "/").rsplit("/", 1)[-1].rsplit(".", 1)[0].lower(),
        "naturalW": _num("naturalW", "natural_w", "naturalWidth", "natW"),
        "naturalH": _num("naturalH", "natural_h", "naturalHeight", "natH"),
        "drawnW": _num("drawnW", "drawn_w", "width"),
        "drawnH": _num("drawnH", "drawn_h", "height"),
        "layer": layer,
        "lifecycle": lifecycle,
        "aspectDistortion": item.get("aspectDistortion"),
    }


def _record(
    check_id: str,
    passed: bool,
    metrics: Optional[Dict[str, Any]] = None,
    violations: Optional[List[Dict[str, Any]]] = None,
    *,
    skipped: bool = False,
    detail: str = "",
) -> VisualL1CheckRecord:
    return VisualL1CheckRecord(
        check_id=check_id,
        passed=bool(passed),
        severity="BLOCKING",
        metrics=dict(metrics or {}),
        violations=list(violations or []),
        skipped=bool(skipped),
        detail=detail,
    )


class _CheckContext:
    def __init__(
        self,
        bundle: Dict[str, Any],
        frames: List[Dict[str, Any]],
        contract: Dict[str, Any],
        art_index: Any,
        *,
        prefer_pillow: bool,
    ) -> None:
        self.bundle = bundle
        self.frames = frames
        self.contract = contract
        self.art_index = art_index
        self.prefer_pillow = prefer_pillow
        self._images: Dict[str, Optional[_LoadedImage]] = {}
        self._crops: Dict[int, Tuple[int, int, int, int]] = {}

    def image(self, frame: Dict[str, Any]) -> Optional[_LoadedImage]:
        return _load_frame_image(frame, self._images, self.prefer_pillow)

    def viewport(self, frame: Optional[Dict[str, Any]] = None) -> Tuple[float, float]:
        candidates: List[Dict[str, Any]] = []
        if frame is not None:
            candidates.append(_frame_dom(frame))
        candidates.append(self.bundle.get("viewport") if isinstance(self.bundle.get("viewport"), dict) else {})
        for vp in candidates:
            if not isinstance(vp, dict):
                continue
            try:
                w = float(vp.get("width") or vp.get("w") or 0)
                h = float(vp.get("height") or vp.get("h") or 0)
            except (TypeError, ValueError):
                continue
            if w > 0 and h > 0:
                return w, h
        return (
            float(limits.VISUAL_CAPTURE_VIEWPORT_WIDTH),
            float(limits.VISUAL_CAPTURE_VIEWPORT_HEIGHT),
        )

    def crop(self, frame: Dict[str, Any], image: _LoadedImage) -> Tuple[int, int, int, int]:
        key = id(frame)
        if key in self._crops:
            return self._crops[key]
        dom = _frame_dom(frame)
        stage_rect = dom.get("stage_rect")
        if not isinstance(stage_rect, dict):
            canvas_stats = frame.get("canvas_stats") if isinstance(frame.get("canvas_stats"), dict) else {}
            stage_rect = canvas_stats.get("stage_rect")
        vw, vh = self.viewport(frame)
        crop = _resolve_stage_crop(
            stage_rect, {"width": vw, "height": vh}, image.width, image.height
        )
        self._crops[key] = crop
        return crop


def _evaluate_non_blank(ctx: _CheckContext) -> VisualL1CheckRecord:
    min_ratio = float(limits.VISUAL_NON_BLANK_MIN_RATIO_PERMILLE) / 1000.0
    max_ratio = float(limits.VISUAL_NON_BLANK_MAX_RATIO_PERMILLE) / 1000.0
    violations: List[Dict[str, Any]] = []
    per_frame: List[Dict[str, Any]] = []
    if not ctx.frames:
        return _record(
            "VIS.NON_BLANK", False, {"frames": []},
            [{"code": "no_frames", "message": "没有可评估的关键帧。"}],
        )
    for frame in ctx.frames:
        state = str(frame.get("state") or "")
        image = ctx.image(frame)
        stats: Optional[Dict[str, Any]] = None
        if image is not None:
            stats = _image_stats(image, ctx.crop(frame, image))
        elif isinstance(frame.get("canvas_stats"), dict) and "non_bg_ratio" in frame["canvas_stats"]:
            stats = dict(frame["canvas_stats"])
        if stats is None:
            violations.append({"state": state, "code": "pixel_unavailable"})
            continue
        ratio = float(stats.get("non_bg_ratio", 0.0))
        per_frame.append({
            "state": state,
            "non_bg_ratio": round(ratio, 6),
            "dominant_color": stats.get("dominant_color"),
            "width": stats.get("width"),
            "height": stats.get("height"),
        })
        if ratio < min_ratio or ratio > max_ratio:
            violations.append({
                "state": state,
                "code": "blank_or_solid_stage",
                "non_bg_ratio": round(ratio, 6),
                "min_ratio": min_ratio,
                "max_ratio": max_ratio,
            })
    return _record(
        "VIS.NON_BLANK",
        not violations,
        {"frames": per_frame, "min_ratio": min_ratio, "max_ratio": max_ratio},
        violations,
    )


def _evaluate_contrast(ctx: _CheckContext) -> VisualL1CheckRecord:
    baseline = ctx.contract.get("contrast_baseline") if isinstance(ctx.contract.get("contrast_baseline"), dict) else {}
    try:
        normal_min = float(baseline.get("normal_text_min_ratio", VISUAL_DEFAULT_CONTRAST_BASELINE["normal_text_min_ratio"]))
    except (TypeError, ValueError):
        normal_min = 4.5
    try:
        large_min = float(baseline.get("large_text_min_ratio", VISUAL_DEFAULT_CONTRAST_BASELINE["large_text_min_ratio"]))
    except (TypeError, ValueError):
        large_min = 3.0
    violations: List[Dict[str, Any]] = []
    checked = 0
    min_ratio_seen: Optional[float] = None
    for frame in ctx.frames:
        state = str(frame.get("state") or "")
        dom = _frame_dom(frame)
        page_bg = _parse_color(dom.get("pageBackgroundColor") or dom.get("page_background")) or "#FFFFFF"
        for item in dom.get("texts") or []:
            if not isinstance(item, dict) or not _text_visible(item):
                continue
            text = " ".join(str(item.get("text") or "").split())
            if not text:
                continue
            fg = _parse_color(item.get("color"))
            bg = _parse_color(
                item.get("effectiveBackgroundColor")
                or item.get("effective_background_color")
                or item.get("backgroundColor")
                or item.get("background_color")
            ) or page_bg
            if not fg or not bg:
                continue
            try:
                ratio = wcag_contrast_ratio(fg, bg)
            except ValueError:
                continue
            checked += 1
            if min_ratio_seen is None or ratio < min_ratio_seen:
                min_ratio_seen = ratio
            try:
                font_px = float(item.get("fontSize", item.get("font_size", 0)) or 0)
            except (TypeError, ValueError):
                font_px = 0.0
            weight_raw = str(item.get("fontWeight", item.get("font_weight", "")) or "").strip().lower()
            try:
                weight_num = int(float(weight_raw))
            except (TypeError, ValueError):
                weight_num = 700 if weight_raw in ("bold", "bolder") else 400
            large = (
                font_px >= float(limits.VISUAL_LARGE_TEXT_MIN_PX)
                or (
                    font_px >= float(limits.VISUAL_LARGE_TEXT_BOLD_MIN_PX)
                    and weight_num >= 700
                )
            )
            required = large_min if large else normal_min
            if ratio + 1e-6 < required:
                violations.append({
                    "state": state,
                    "code": "contrast_below_wcag",
                    "tag": item.get("tag") or item.get("selector") or "",
                    "selector": item.get("selector") or item.get("tag") or "",
                    "text": text[:120],
                    "color": fg,
                    "background": bg,
                    "ratio": round(ratio, 4),
                    "required": required,
                    "font_size": font_px,
                    "font_weight": weight_num,
                })
    return _record(
        "VIS.CONTRAST_WCAG",
        not violations if ctx.frames else False,
        {
            "checked_texts": checked,
            "min_ratio_seen": round(min_ratio_seen, 4) if min_ratio_seen is not None else None,
            "normal_text_min_ratio": normal_min,
            "large_text_min_ratio": large_min,
        },
        violations if ctx.frames else violations + [{"code": "no_frames"}],
    )


def _evaluate_aspect(ctx: _CheckContext) -> VisualL1CheckRecord:
    max_distortion = float(limits.VISUAL_ASPECT_MAX_DISTORTION_PERMILLE) / 1000.0
    min_px = float(limits.VISUAL_DRAWN_MIN_PX)
    violations: List[Dict[str, Any]] = []
    assets: List[Dict[str, Any]] = []
    seen = set()
    max_seen = 0.0
    for frame in ctx.frames:
        state = str(frame.get("state") or "")
        for raw in _frame_drawn_assets(frame):
            asset = _normalize_drawn_asset(raw)
            key = (
                asset["id"], asset["file"], asset["naturalW"], asset["naturalH"],
                asset["drawnW"], asset["drawnH"], asset["layer"],
            )
            if key in seen:
                continue
            seen.add(key)
            assets.append(asset)
            dw, dh = asset["drawnW"], asset["drawnH"]
            if dw < min_px or dh < min_px:
                violations.append({
                    "state": state,
                    "asset_id": asset["id"],
                    "file": asset["file"],
                    "code": "drawn_size_too_small",
                    "drawnW": dw,
                    "drawnH": dh,
                    "min_px": min_px,
                })
            nw, nh = asset["naturalW"], asset["naturalH"]
            if asset["layer"] != "background" and nw > 0 and nh > 0 and dw > 0 and dh > 0:
                nat_ratio = nw / nh
                drawn_ratio = dw / dh
                distortion = max(drawn_ratio / nat_ratio, nat_ratio / drawn_ratio)
                max_seen = max(max_seen, distortion)
                if distortion > max_distortion + 1e-6:
                    violations.append({
                        "state": state,
                        "asset_id": asset["id"],
                        "file": asset["file"],
                        "code": "aspect_distortion",
                        "natural": [nw, nh],
                        "drawn": [dw, dh],
                        "distortion": round(distortion, 4),
                        "max_distortion": max_distortion,
                    })
    return _record(
        "VIS.ASPECT_AND_SCALE",
        not violations,
        {
            "drawn_assets_count": len(assets),
            "max_distortion": round(max_seen, 4),
            "max_allowed": max_distortion,
            "min_px": min_px,
        },
        violations,
    )


def _art_index_items(art_index: Any) -> List[Dict[str, Any]]:
    if isinstance(art_index, list):
        return [item for item in art_index if isinstance(item, dict)]
    if isinstance(art_index, dict):
        for key in ("items", "assets", "entries", "art_assets"):
            value = art_index.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
            if isinstance(value, dict):
                rows: List[Dict[str, Any]] = []
                for item_key, item_value in value.items():
                    if isinstance(item_value, dict):
                        row = dict(item_value)
                        row.setdefault("id", item_key)
                        rows.append(row)
                if rows:
                    return rows
    return []


def _transient_asset_keys(art_index: Any) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for item in _art_index_items(art_index):
        lifecycle = str(item.get("lifecycle") or item.get("life_cycle") or "").strip().lower()
        has_binds = bool(item.get("binds") or item.get("when"))
        semantic = " ".join(str(v) for v in (
            item.get("variant"), item.get("state"), item.get("kind"),
            item.get("role"), item.get("asset_id"), item.get("id"),
            item.get("name"), item.get("file"), item.get("intent"),
        ) if v).lower()
        keyword_hit = next((kw for kw in _TRANSIENT_KEYWORDS if kw in semantic), "")
        transient = lifecycle == "event_transient" or (not has_binds and bool(keyword_hit))
        if not transient:
            continue
        file_rel = str(item.get("file") or item.get("path") or "").replace("\\", "/")
        rows.append({
            "id": str(item.get("asset_id") or item.get("id") or "").strip(),
            "file": file_rel,
            "basename": file_rel.rsplit("/", 1)[-1].lower(),
            "stem": file_rel.rsplit("/", 1)[-1].rsplit(".", 1)[0].lower(),
            "variant": str(item.get("variant") or ""),
            "lifecycle": lifecycle or "inferred_transient",
            "keyword": keyword_hit,
        })
    return rows


def _evaluate_transient(ctx: _CheckContext) -> VisualL1CheckRecord:
    transient = _transient_asset_keys(ctx.art_index)
    transient_ids = {row["id"].lower() for row in transient if row["id"]}
    transient_basenames = {row["basename"] for row in transient if row["basename"]}
    transient_stems = {row["stem"] for row in transient if row["stem"]}
    violations: List[Dict[str, Any]] = []
    if not ctx.frames:
        return _record(
            "VIS.TRANSIENT_LEAK", False, {"transient_assets": transient},
            [{"code": "no_frames"}],
        )
    ready_frame = next(
        (f for f in ctx.frames if _frame_state(f) == "ready"),
        ctx.frames[0],
    )
    state = str(ready_frame.get("state") or "ready")
    drawn_count = 0
    for raw in _frame_drawn_assets(ready_frame):
        asset = _normalize_drawn_asset(raw)
        drawn_count += 1
        id_low = asset["id"].lower()
        lifecycle = asset["lifecycle"]
        matched = (
            lifecycle == "event_transient"
            or (id_low and id_low in transient_ids)
            or (asset["basename"] and asset["basename"] in transient_basenames)
            or (asset["stem"] and asset["stem"] in transient_stems)
        )
        if matched:
            violations.append({
                "state": state,
                "code": "transient_asset_on_ready_frame",
                "asset_id": asset["id"],
                "file": asset["file"],
                "lifecycle": lifecycle,
            })
    return _record(
        "VIS.TRANSIENT_LEAK",
        not violations,
        {
            "ready_state": state,
            "transient_assets_count": len(transient),
            "drawn_assets_on_ready": drawn_count,
            "transient_ids": sorted(transient_ids)[:20],
        },
        violations,
    )


def _evaluate_state_diff(ctx: _CheckContext) -> VisualL1CheckRecord:
    min_ratio = float(limits.VISUAL_STATE_DIFF_MIN_RATIO_PERMILLE) / 1000.0
    tolerance = int(limits.VISUAL_STATE_DIFF_TOLERANCE)
    by_state: Dict[str, Dict[str, Any]] = {}
    for frame in ctx.frames:
        state = _frame_state(frame)
        if state and state not in by_state:
            by_state[state] = frame
    pairs: List[Tuple[str, str]] = []
    violations: List[Dict[str, Any]] = []
    if "ready" not in by_state or "playing" not in by_state:
        missing = [s for s in ("ready", "playing") if s not in by_state]
        violations.append({"code": "missing_state_frame", "missing": missing})
    else:
        pairs.append(("ready", "playing"))
    for optional in ("feedback", "terminal"):
        if "playing" in by_state and optional in by_state:
            pairs.append(("playing", optional))
    metrics_pairs: List[Dict[str, Any]] = []
    for first, second in pairs:
        frame_a = by_state[first]
        frame_b = by_state[second]
        image_a = ctx.image(frame_a)
        image_b = ctx.image(frame_b)
        if image_a is None or image_b is None:
            violations.append({
                "pair": f"{first}->{second}",
                "code": "pixel_unavailable",
            })
            continue
        crop_a = ctx.crop(frame_a, image_a)
        crop_b = ctx.crop(frame_b, image_b)
        ratio = _image_diff_ratio(
            image_a, crop_a, image_b, crop_b, tolerance=tolerance
        )
        metrics_pairs.append({
            "pair": f"{first}->{second}",
            "changed_ratio": round(ratio, 6),
            "min_ratio": min_ratio,
        })
        if ratio + 1e-6 < min_ratio:
            violations.append({
                "pair": f"{first}->{second}",
                "code": "state_visual_diff_too_small",
                "changed_ratio": round(ratio, 6),
                "min_ratio": min_ratio,
            })
    return _record(
        "VIS.STATE_VISUAL_DIFF",
        not violations,
        {"pairs": metrics_pairs, "min_ratio": min_ratio, "tolerance": tolerance},
        violations,
    )


def _evaluate_overlap_clip(ctx: _CheckContext) -> VisualL1CheckRecord:
    tolerance = float(limits.VISUAL_CLIP_OVERFLOW_TOLERANCE_PX)
    violations: List[Dict[str, Any]] = []
    controls_checked = 0
    texts_checked = 0
    max_iou = 0.0
    for frame in ctx.frames:
        state = str(frame.get("state") or "")
        dom = _frame_dom(frame)
        vw, vh = ctx.viewport(frame)
        rects: List[Tuple[str, Tuple[float, float, float, float]]] = []
        for idx, item in enumerate(dom.get("controls") or []):
            if not isinstance(item, dict) or not _text_visible(item):
                continue
            rect = _extract_rect(item)
            if rect is None:
                continue
            controls_checked += 1
            label = str(item.get("label") or item.get("text") or item.get("selector") or f"control#{idx}")
            x, y, w, h = rect
            if w <= 0 or h <= 0:
                violations.append({
                    "state": state, "code": "control_no_size", "label": label,
                    "rect": [x, y, w, h],
                })
                continue
            if (
                x < -tolerance or y < -tolerance
                or x + w > vw + tolerance or y + h > vh + tolerance
            ):
                violations.append({
                    "state": state, "code": "control_out_of_viewport", "label": label,
                    "rect": [round(x, 2), round(y, 2), round(w, 2), round(h, 2)],
                    "viewport": [vw, vh],
                })
            rects.append((label, (x, y, x + w, y + h)))
        for i in range(len(rects)):
            label_a, (ax1, ay1, ax2, ay2) = rects[i]
            area_a = max(0.0, ax2 - ax1) * max(0.0, ay2 - ay1)
            for j in range(i + 1, len(rects)):
                label_b, (bx1, by1, bx2, by2) = rects[j]
                area_b = max(0.0, bx2 - bx1) * max(0.0, by2 - by1)
                inter_w = min(ax2, bx2) - max(ax1, bx1)
                inter_h = min(ay2, by2) - max(ay1, by1)
                if inter_w <= 0 or inter_h <= 0:
                    continue
                inter = inter_w * inter_h
                union = area_a + area_b - inter
                if union <= 0:
                    continue
                iou = inter / union
                max_iou = max(max_iou, iou)
                if iou > 0:
                    violations.append({
                        "state": state,
                        "code": "controls_overlap",
                        "a": label_a,
                        "b": label_b,
                        "iou": round(iou, 4),
                    })
        for item in dom.get("texts") or []:
            if not isinstance(item, dict) or not _text_visible(item):
                continue
            text_value = " ".join(str(item.get("text") or "").split())
            if not text_value:
                continue
            texts_checked += 1
            clipped = bool(
                item.get("clipped")
                or item.get("overflow")
                or item.get("text_truncated")
            )
            rect = _extract_rect(item)
            offscreen = False
            if rect is not None:
                x, y, w, h = rect
                if w > 0 and h > 0 and (
                    x < -tolerance or y < -tolerance
                    or x + w > vw + tolerance or y + h > vh + tolerance
                ):
                    offscreen = True
            if clipped or offscreen:
                violations.append({
                    "state": state,
                    "code": "text_clipped_or_overflow",
                    "text": text_value[:120],
                    "clipped": clipped,
                    "offscreen": offscreen,
                })
    return _record(
        "VIS.NO_OVERLAP_OR_CLIP",
        not violations,
        {
            "controls_checked": controls_checked,
            "texts_checked": texts_checked,
            "max_iou": round(max_iou, 4),
        },
        violations,
    )


def _evaluate_palette(ctx: _CheckContext) -> VisualL1CheckRecord:
    palette = ctx.contract.get("palette_tokens") if isinstance(ctx.contract.get("palette_tokens"), dict) else {}
    if not palette:
        return _record(
            "VIS.PALETTE_COHERENCE", True,
            {"skipped": True, "reason": "visual_style_contract.palette_tokens_missing"},
            [], skipped=True,
        )
    page_bg = _parse_color(palette.get("page_bg") or palette.get("stage_bg"))
    if not page_bg:
        return _record(
            "VIS.PALETTE_COHERENCE", True,
            {"skipped": True, "reason": "contract_page_bg_unparseable"},
            [], skipped=True,
        )
    theme_lum = wcag_relative_luminance(page_bg)
    light_theme = theme_lum > 0.5
    dark_max = float(limits.VISUAL_PALETTE_DARK_LUMINANCE_MAX_PERMILLE) / 1000.0
    light_min = float(limits.VISUAL_PALETTE_LIGHT_LUMINANCE_MIN_PERMILLE) / 1000.0
    area_min = float(limits.VISUAL_PALETTE_UNEXPECTED_AREA_RATIO_PERMILLE) / 1000.0
    chrome_width_min = float(limits.VISUAL_PALETTE_CHROME_MIN_WIDTH_RATIO_PERMILLE) / 1000.0
    chrome_y_max = float(limits.VISUAL_PALETTE_CHROME_MAX_Y_RATIO_PERMILLE) / 1000.0
    chrome_height_min = float(limits.VISUAL_PALETTE_CHROME_MIN_HEIGHT_PX)
    allowed = {
        normalized
        for key in VISUAL_PALETTE_TOKEN_KEYS
        for normalized in [_parse_color(palette.get(key))]
        if normalized
    }
    violations: List[Dict[str, Any]] = []
    checked = 0
    seen = set()
    for frame in ctx.frames:
        state = str(frame.get("state") or "")
        dom = _frame_dom(frame)
        vw, vh = ctx.viewport(frame)
        page_color = _parse_color(dom.get("pageBackgroundColor") or dom.get("page_background"))
        if page_color and page_color not in allowed:
            lum = wcag_relative_luminance(page_color)
            if (light_theme and lum <= dark_max) or ((not light_theme) and lum >= light_min):
                key = ("page", page_color)
                if key not in seen:
                    seen.add(key)
                    checked += 1
                    violations.append({
                        "state": state,
                        "code": "page_background_opposite_polarity",
                        "selector": "body",
                        "color": page_color,
                        "area_ratio": 1.0,
                    })
        for region in dom.get("background_regions") or []:
            if not isinstance(region, dict):
                continue
            color = _parse_color(region.get("color") or region.get("backgroundColor"))
            if not color or color in allowed:
                continue
            dedupe_key = (str(region.get("selector") or region.get("tag") or ""), color, state)
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            checked += 1
            lum = wcag_relative_luminance(color)
            if light_theme:
                suspicious = lum <= dark_max
            else:
                suspicious = lum >= light_min
            if not suspicious:
                continue
            rect = _extract_rect(region)
            if rect is not None:
                x, y, w, h = rect
                clipped_w = max(0.0, min(vw, x + w) - max(0.0, x))
                clipped_h = max(0.0, min(vh, y + h) - max(0.0, y))
                area_ratio = (clipped_w * clipped_h) / max(1.0, vw * vh)
                width_ratio = clipped_w / max(1.0, vw)
                top_ratio = max(0.0, y) / max(1.0, vh)
            else:
                try:
                    area_ratio = float(region.get("area_ratio", 0.0))
                except (TypeError, ValueError):
                    area_ratio = 0.0
                width_ratio = float(region.get("width_ratio", 0.0))
                top_ratio = float(region.get("top_ratio", 1.0))
                h = float(region.get("height", 0.0) or 0.0)
            top_chrome = (
                top_ratio <= chrome_y_max
                and width_ratio >= chrome_width_min
                and h >= chrome_height_min
            )
            if area_ratio >= area_min or top_chrome:
                violations.append({
                    "state": state,
                    "code": "opposite_polarity_unexpected_color",
                    "selector": region.get("selector") or region.get("tag") or "",
                    "color": color,
                    "area_ratio": round(area_ratio, 4),
                    "top_chrome": bool(top_chrome),
                    "theme_polarity": "light" if light_theme else "dark",
                })
    return _record(
        "VIS.PALETTE_COHERENCE",
        not violations,
        {
            "theme_polarity": "light" if light_theme else "dark",
            "page_bg": page_bg,
            "checked_regions": checked,
            "allowed_color_count": len(allowed),
            "unexpected_area_ratio_threshold": area_min,
        },
        violations,
    )


def _evaluate_raw_tokens(ctx: _CheckContext) -> VisualL1CheckRecord:
    layout = ctx.contract.get("layout_spec") if isinstance(ctx.contract.get("layout_spec"), dict) else {}
    forbid_states = bool(layout.get("forbid_raw_engine_tokens_in_visible_ui", True))
    violations: List[Dict[str, Any]] = []
    checked = 0
    if not ctx.frames:
        return _record("VIS.NO_RAW_ENGINE_TOKENS", False, {}, [{"code": "no_frames"}])
    for frame in ctx.frames:
        state = str(frame.get("state") or "")
        dom = _frame_dom(frame)
        for item in dom.get("texts") or []:
            if not isinstance(item, dict) or not _text_visible(item):
                continue
            text = " ".join(str(item.get("text") or "").split())
            if not text:
                continue
            checked += 1
            for m in _RAW_SYMBOL_RE.finditer(text):
                violations.append({
                    "state": state, "code": "raw_contract_symbol",
                    "token": m.group(0), "text": text[:120],
                })
            for m in _RAW_MISC_RE.finditer(text):
                violations.append({
                    "state": state, "code": "raw_debug_token",
                    "token": m.group(0), "text": text[:120],
                })
            if forbid_states:
                for m in _RAW_STATE_RE.finditer(text):
                    violations.append({
                        "state": state, "code": "raw_engine_state_token",
                        "token": m.group(0), "text": text[:120],
                    })
    return _record(
        "VIS.NO_RAW_ENGINE_TOKENS",
        not violations,
        {"checked_texts": checked, "forbid_raw_engine_state_tokens": forbid_states},
        violations,
    )


def evaluate_visual_l1_checks(
    capture_bundle: Any,
    visual_style_contract: Any = None,
    art_index: Any = None,
    *,
    prefer_pillow: bool = True,
) -> VisualL1Report:
    """Run all 8 deterministic visual L1 checks against a capture bundle."""
    bundle = _as_dict(capture_bundle)
    contract = _as_dict(visual_style_contract)
    raw_frames = bundle.get("frames") if isinstance(bundle.get("frames"), list) else []
    frames = [_as_dict(frame) for frame in raw_frames if frame is not None]
    captured = bool(bundle.get("captured", bool(frames)))
    skip_reason = str(bundle.get("skip_reason") or "")
    warnings_raw = bundle.get("warnings")
    warnings = [str(w) for w in warnings_raw] if isinstance(warnings_raw, list) else []
    if not captured or not frames:
        records = [
            _record(
                check_id, False,
                {"captured": False, "skip_reason": skip_reason or "no_frames"},
                [{"code": "capture_unavailable", "skip_reason": skip_reason or "no_frames"}],
            )
            for check_id in VISUAL_CHECK_ORDER
        ]
        return VisualL1Report(
            captured=False,
            skip_reason=skip_reason or "no_frames",
            passed=False,
            failed_checks=list(VISUAL_CHECK_ORDER),
            check_records=records,
            warnings=warnings,
        )
    ctx = _CheckContext(
        bundle, frames, contract, art_index, prefer_pillow=prefer_pillow
    )
    evaluators = (
        ("VIS.NON_BLANK", _evaluate_non_blank),
        ("VIS.CONTRAST_WCAG", _evaluate_contrast),
        ("VIS.ASPECT_AND_SCALE", _evaluate_aspect),
        ("VIS.TRANSIENT_LEAK", _evaluate_transient),
        ("VIS.STATE_VISUAL_DIFF", _evaluate_state_diff),
        ("VIS.NO_OVERLAP_OR_CLIP", _evaluate_overlap_clip),
        ("VIS.PALETTE_COHERENCE", _evaluate_palette),
        ("VIS.NO_RAW_ENGINE_TOKENS", _evaluate_raw_tokens),
    )
    records: List[VisualL1CheckRecord] = []
    for check_id, fn in evaluators:
        try:
            records.append(fn(ctx))
        except Exception as exc:  # 单检查异常不得拖垮整个报告
            records.append(
                _record(
                    check_id, False,
                    {"error": f"{type(exc).__name__}: {exc}"},
                    [{"code": "evaluator_error", "detail": f"{type(exc).__name__}: {exc}"}],
                )
            )
    failed = [rec.check_id for rec in records if not rec.passed]
    return VisualL1Report(
        captured=True,
        skip_reason=skip_reason,
        passed=not failed,
        failed_checks=failed,
        check_records=records,
        warnings=warnings,
    )


def should_block_qa_final_visual(
    visual_report: Any,
    *,
    verification_mode: str = "real",
    legacy_plan: bool = False,
) -> bool:
    """QA-FINAL blocking decision for L1 visual gate (legacy/mock safe)."""
    if str(verification_mode or "").lower() != "real":
        return False
    if legacy_plan:
        return False
    data = _as_dict(visual_report)
    if not data:
        return False
    if data.get("enabled") is False:
        return False
    if not data.get("explicit_contract"):
        return False
    if not data.get("captured"):
        return False
    failed = data.get("failed_checks")
    if isinstance(failed, list) and failed:
        return True
    if not isinstance(failed, list):
        checks = data.get("check_records") or (data.get("checks") or {}).get("check_records") or []
        if isinstance(checks, list):
            return any(
                isinstance(item, dict) and item.get("passed") is False
                for item in checks
            )
    return False


__all__ = [
    "VISUAL_CHECK_ORDER",
    "VISUAL_GATE_V1_ENV",
    "VISUAL_L1_REPORT_SCHEMA_VERSION",
    "VisualL1CheckRecord",
    "VisualL1Report",
    "analyze_png_bytes",
    "analyze_png_data_url",
    "decode_png_rgba",
    "encode_png_rgba",
    "evaluate_visual_l1_checks",
    "should_block_qa_final_visual",
    "visual_gate_v1_enabled",
]
