from __future__ import annotations

import io
import math
import re
import struct
import wave
import xml.etree.ElementTree as ET
from pathlib import Path

from app.models.engine import AssetPluginInfo
from app.plugins.base import AssetProviderPlugin

_SVG_PRIMITIVES = frozenset(
    {"path", "rect", "circle", "ellipse", "polygon", "polyline", "line", "text"}
)
_SCRIPT_TAG_RE = re.compile(r"<\s*script\b", re.IGNORECASE)
_VIEWBOX_SPLIT_RE = re.compile(r"[\s,]+")

_SAMPLE_RATE = 22050
_SAMPLE_WIDTH = 2
_MAX_PCM16 = 32767

_WAV_PRESETS = (
    "click",
    "jump",
    "hit",
    "coin",
    "shoot",
    "shield",
    "victory",
    "defeat",
    "ambient",
)


def _local_tag(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[-1].lower()
    if ":" in tag:
        return tag.rsplit(":", 1)[-1].lower()
    return tag.lower()


def _clamp_sample(value: float) -> int:
    if value > 1.0:
        value = 1.0
    elif value < -1.0:
        value = -1.0
    return int(round(value * _MAX_PCM16))


def _triangle(phase: float) -> float:
    frac = phase - math.floor(phase)
    return 4.0 * abs(frac - 0.5) - 1.0


def _square(phase: float, duty: float = 0.5) -> float:
    frac = phase - math.floor(phase)
    return 1.0 if frac < duty else -1.0


def _det_noise(index: int) -> float:
    """Deterministic pseudo-noise in [-1, 1] with zero external RNG state."""
    x = math.sin(index * 12.9898 + 78.233) * 43758.5453
    return (x - math.floor(x)) * 2.0 - 1.0


class SvgAssetProvider(AssetProviderPlugin):
    """Built-in SVG vector asset validator (XML, viewBox, >=1 primitive, no <script>)."""

    def info(self) -> AssetPluginInfo:
        return AssetPluginInfo(
            plugin_id="svg_vector",
            display_name="SVG 矢量资产校验",
            kind="svg_vector",
            enabled=True,
            description="校验 SVG XML 合法性、有效 viewBox、非空可见矢量图元，并拒绝 <script> 注入。",
        )

    @staticmethod
    def validate_svg_markup(svg_text: str) -> tuple[bool, list[str]]:
        errors: list[str] = []
        if not isinstance(svg_text, str):
            return False, ["SVG 内容必须为字符串。"]

        cleaned = svg_text.lstrip("\ufeff").strip()
        if not cleaned:
            return False, ["SVG 内容为空。"]

        if _SCRIPT_TAG_RE.search(cleaned):
            errors.append("SVG 安全拦截：禁止包含 <script> 标签。")

        try:
            root = ET.fromstring(cleaned)
        except ET.ParseError as exc:
            errors.append(f"SVG XML 解析失败：{exc}")
            return False, errors

        root_name = _local_tag(root.tag)
        if not root_name.endswith("svg"):
            errors.append(f"SVG 根节点非法：期望以 svg 结尾，实际为 <{root_name}>。")

        view_box = (root.attrib.get("viewBox") or root.attrib.get("viewbox") or "").strip()
        if not view_box:
            errors.append("SVG 缺少非空 viewBox 属性。")
        else:
            parts = [p for p in _VIEWBOX_SPLIT_RE.split(view_box) if p]
            if len(parts) != 4:
                errors.append(f"SVG viewBox 格式无效：需要 4 个数字，实际为 '{view_box}'。")
            else:
                try:
                    _x, _y, width, height = (float(p) for p in parts)
                    if not all(math.isfinite(v) for v in (_x, _y, width, height)):
                        errors.append("SVG viewBox 包含非有限数值。")
                    elif width <= 0 or height <= 0:
                        errors.append(
                            f"SVG viewBox 宽高必须大于 0，实际为 width={width}, height={height}。"
                        )
                except ValueError:
                    errors.append(f"SVG viewBox 包含非数字值：'{view_box}'。")

        primitive_count = 0
        has_script_node = False
        for elem in root.iter():
            name = _local_tag(elem.tag)
            if name == "script":
                has_script_node = True
            elif name in _SVG_PRIMITIVES:
                primitive_count += 1

        if has_script_node and not any("<script>" in e for e in errors):
            errors.append("SVG 安全拦截：检测到 <script> 节点。")

        if primitive_count < 1:
            errors.append(
                "SVG 缺少可见矢量图元（至少包含 path/rect/circle/ellipse/polygon/polyline/line/text 之一）。"
            )

        return (len(errors) == 0), errors

    def validate_asset(self, path: Path) -> tuple[bool, list[str]]:
        if not path.exists() or not path.is_file():
            return False, [f"SVG 文件不存在：{path}"]
        if path.suffix.lower() != ".svg":
            return False, [f"文件扩展名不是 .svg：{path.name}"]
        try:
            text = path.read_text(encoding="utf-8")
        except Exception as exc:
            return False, [f"读取 SVG 文件失败：{exc}"]
        return self.validate_svg_markup(text)


class WavSynthAssetProvider(AssetProviderPlugin):
    """0-token pure-Python 22.05 kHz 16-bit mono PCM WAV synthesizer and validator."""

    PRESETS: tuple[str, ...] = _WAV_PRESETS

    def info(self) -> AssetPluginInfo:
        return AssetPluginInfo(
            plugin_id="wav_synth",
            display_name="0-Token WAV 音效合成与校验",
            kind="wav_synth",
            enabled=True,
            description=(
                "纯 Python 零 Token 合成 22.05kHz 16-bit 单声道 PCM WAV 复古音效，"
                "并校验 RIFF/WAVE 头、采样率与非静音波形。"
            ),
        )

    @staticmethod
    def synthesize_wav_bytes(
        preset: str = "click",
        duration_sec: float = 0.25,
        freq_hz: float = 440.0,
        gain: float = 1.0,
    ) -> bytes:
        kind = (preset or "click").strip().lower()
        dur = max(0.04, min(5.0, float(duration_sec)))
        base_freq = max(55.0, min(6000.0, float(freq_hz)))
        volume = max(0.0, min(1.0, float(gain)))
        total_frames = max(1, int(round(_SAMPLE_RATE * dur)))

        samples: list[int] = []
        phase = 0.0
        phase2 = 0.0
        two_pi = 2.0 * math.pi

        for i in range(total_frames):
            t = i / _SAMPLE_RATE
            u = i / max(1, total_frames - 1)

            if kind == "click":
                freq = base_freq * (1.8 - 0.9 * u)
                phase += freq / _SAMPLE_RATE
                env = math.exp(-28.0 * u)
                sig = (0.75 * math.sin(two_pi * phase) + 0.25 * _det_noise(i)) * env * 0.85

            elif kind == "jump":
                freq = base_freq * (0.65 + 1.15 * (u**0.7))
                phase += freq / _SAMPLE_RATE
                env = min(1.0, u / 0.04) * math.exp(-2.8 * u)
                sig = (0.6 * _triangle(phase) + 0.4 * math.sin(two_pi * phase)) * env * 0.8

            elif kind == "hit":
                freq = max(45.0, base_freq * (0.85 * math.exp(-4.5 * u) + 0.15))
                phase += freq / _SAMPLE_RATE
                env = math.exp(-7.5 * u)
                sig = (0.55 * _square(phase, 0.35) + 0.45 * _det_noise(i)) * env * 0.85

            elif kind == "coin":
                freq = base_freq * (1.0 if u < 0.38 else 1.4983)
                phase += freq / _SAMPLE_RATE
                phase2 += (freq * 2.0) / _SAMPLE_RATE
                step_u = u / 0.38 if u < 0.38 else (u - 0.38) / 0.62
                env = min(1.0, step_u / 0.05) * math.exp(-3.6 * step_u)
                sig = (0.75 * math.sin(two_pi * phase) + 0.25 * math.sin(two_pi * phase2)) * env * 0.82

            elif kind == "shoot":
                freq = max(80.0, base_freq * (2.6 * math.exp(-5.0 * u) + 0.25))
                phase += freq / _SAMPLE_RATE
                env = min(1.0, u / 0.02) * math.exp(-5.2 * u)
                sig = (0.65 * _square(phase, 0.25) + 0.35 * _det_noise(i) * (1.0 - u)) * env * 0.72

            elif kind == "shield":
                freq = base_freq * (0.9 + 0.12 * math.sin(two_pi * 6.0 * t))
                phase += freq / _SAMPLE_RATE
                phase2 += (freq * 1.503) / _SAMPLE_RATE
                attack = min(1.0, u / 0.12)
                release = min(1.0, (1.0 - u) / 0.2)
                env = attack * release
                sig = (0.5 * math.sin(two_pi * phase) + 0.5 * _triangle(phase2)) * env * 0.78

            elif kind == "victory":
                # Ascending major arpeggio: root -> major 3rd -> 5th -> octave
                ratios = (1.0, 1.2599, 1.4983, 2.0)
                idx = min(3, int(u * 4.0))
                local_u = (u * 4.0) - idx
                freq = base_freq * ratios[idx]
                phase += freq / _SAMPLE_RATE
                phase2 += (freq * 0.5) / _SAMPLE_RATE
                env = min(1.0, local_u / 0.06) * math.exp(-2.1 * local_u)
                sig = (0.7 * math.sin(two_pi * phase) + 0.3 * _triangle(phase2)) * env * 0.84

            elif kind == "defeat":
                # Descending minor motif
                ratios = (1.0, 0.8909, 0.7492)
                idx = min(2, int(u * 3.0))
                local_u = (u * 3.0) - idx
                freq = base_freq * ratios[idx] * (1.0 - 0.06 * local_u)
                phase += freq / _SAMPLE_RATE
                env = min(1.0, local_u / 0.05) * math.exp(-1.9 * local_u)
                sig = (0.65 * _triangle(phase) + 0.35 * _square(phase, 0.5)) * env * 0.7

            elif kind == "ambient":
                lfo = 0.72 + 0.28 * math.sin(two_pi * 2.2 * t)
                phase += (base_freq * 0.5) / _SAMPLE_RATE
                phase2 += (base_freq * 0.7492) / _SAMPLE_RATE
                attack = min(1.0, u / 0.18)
                release = min(1.0, (1.0 - u) / 0.18)
                env = attack * release * lfo
                sig = (0.55 * math.sin(two_pi * phase) + 0.45 * math.sin(two_pi * phase2)) * env * 0.65

            else:
                phase += base_freq / _SAMPLE_RATE
                env = min(1.0, u / 0.05) * math.exp(-3.0 * u)
                sig = math.sin(two_pi * phase) * env * 0.8

            samples.append(_clamp_sample(sig * volume))

        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(_SAMPLE_WIDTH)
            wf.setframerate(_SAMPLE_RATE)
            wf.writeframes(struct.pack(f"<{len(samples)}h", *samples))
        return buf.getvalue()

    @staticmethod
    def validate_wav_bytes(data: bytes) -> tuple[bool, list[str]]:
        errors: list[str] = []
        if not isinstance(data, (bytes, bytearray)) or len(data) < 44:
            return False, ["WAV 数据过短或不是合法字节流。"]

        raw = bytes(data)
        if raw[:4] != b"RIFF" or raw[8:12] != b"WAVE":
            errors.append("WAV 文件头非法：缺少 RIFF/WAVE 标识。")
            return False, errors

        try:
            with wave.open(io.BytesIO(raw), "rb") as wf:
                channels = wf.getnchannels()
                sampwidth = wf.getsampwidth()
                framerate = wf.getframerate()
                nframes = wf.getnframes()
                frames = wf.readframes(nframes)
        except Exception as exc:
            errors.append(f"WAV 解析失败：{exc}")
            return False, errors

        if channels < 1:
            errors.append("WAV 声道数无效。")
        if framerate < 8000:
            errors.append(f"WAV 采样率过低：{framerate}Hz（至少 8000Hz）。")
        if nframes <= 0 or not frames:
            errors.append("WAV 音频帧数为 0。")
            return False, errors

        non_silent = False
        if sampwidth == 2 and len(frames) >= 2:
            count = len(frames) // 2
            values = struct.unpack(f"<{count}h", frames[: count * 2])
            non_silent = any(v != 0 for v in values)
        elif sampwidth == 1:
            non_silent = any(b != 128 for b in frames)
        elif sampwidth == 4 and len(frames) >= 4:
            count = len(frames) // 4
            values = struct.unpack(f"<{count}i", frames[: count * 4])
            non_silent = any(v != 0 for v in values)
        else:
            non_silent = any(b != 0 for b in frames)

        if not non_silent:
            errors.append("WAV 音频为全静音。")

        return (len(errors) == 0), errors

    def validate_asset(self, path: Path) -> tuple[bool, list[str]]:
        if not path.exists() or not path.is_file():
            return False, [f"WAV 文件不存在：{path}"]
        if path.suffix.lower() != ".wav":
            return False, [f"文件扩展名不是 .wav：{path.name}"]
        try:
            data = path.read_bytes()
        except Exception as exc:
            return False, [f"读取 WAV 文件失败：{exc}"]
        return self.validate_wav_bytes(data)


class ReservedImageGenSlot(AssetProviderPlugin):
    """Reserved disabled slot for future raster image-generation plugins."""

    def info(self) -> AssetPluginInfo:
        return AssetPluginInfo(
            plugin_id="image_gen_slot",
            display_name="生图模型插件槽位（预留）",
            kind="image_gen_slot",
            enabled=False,
            description="预留的未来生图扩展槽位；当前阶段默认停用，美术资产优先采用 SVG 矢量。",
        )

    def validate_asset(self, path: Path) -> tuple[bool, list[str]]:
        return False, ["image_gen_slot 扩展槽位当前未启用，请使用 SVG 矢量资产。"]
