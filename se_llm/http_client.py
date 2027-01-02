"""Shared stateless HTTP LLM transport (OpenAI-compat, DeepSeek, Google Gemini, Anthropic, Magpie)."""

from __future__ import annotations

from se_llm.http_limits import (
    DEFAULT_STREAM_EFFECTIVE_MAX_BYTES,
    DEFAULT_STREAM_WIRE_MAX_BYTES,
    gateway_slot,
    read_body,
    stream_effective_max_bytes,
    stream_wire_max_bytes,
)
import base64
import json
import logging
import math
import os
import re
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.client import HTTPException, IncompleteRead
from typing import Any, Callable, Dict, Optional, Tuple

from .cli_client import extract_json_object

logger = logging.getLogger(__name__)

DEFAULT_MAGPIE_API_BASE = "http://127.0.0.1:3425/v1"
DEFAULT_OPENAI_API_BASE = "https://api.openai.com/v1"
DEFAULT_DEEPSEEK_API_BASE = "https://api.deepseek.com/v1"
DEFAULT_GOOGLE_API_BASE = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_ANTHROPIC_API_BASE = "https://api.anthropic.com/v1"
DEFAULT_OLLAMA_API_BASE = "http://127.0.0.1:11434/v1"
DEFAULT_LMSTUDIO_API_BASE = "http://127.0.0.1:1234/v1"
# Hard ceiling on retry amplification so a mis-configured caller cannot multiply
# attempts across layers (shared transport must stay bounded).
MAX_HTTP_RETRIES = 4


def normalize_http_provider(provider: Any) -> str:
    """Normalize HTTP provider aliases (``gemini`` -> ``google``, ``claude`` -> ``anthropic``)."""
    prov = str(provider or "openai").strip().lower()
    if prov == "gemini":
        return "google"
    if prov == "claude":
        return "anthropic"
    return prov or "openai"


def default_api_key_env_for_provider(provider: Any) -> str:
    """Return the canonical API key env var name for any supported provider/CLI runtime."""
    p = str(provider or "").strip().lower()
    if p == "magpie":
        return "MAGPIE_API_KEY"
    if p in ("google", "gemini", "gemini-cli", "agy-cli"):
        return "GEMINI_API_KEY"
    if p in ("anthropic", "claude", "claude-cli"):
        return "ANTHROPIC_API_KEY"
    if p == "deepseek":
        return "DEEPSEEK_API_KEY"
    if p == "ollama":
        return "OLLAMA_API_KEY"
    return "OPENAI_API_KEY"


def default_api_base_for_provider(provider: Any) -> str:
    """Return the official/default base URL for an HTTP LLM provider (empty for custom ``compatible``)."""
    prov = normalize_http_provider(provider)
    if prov == "magpie":
        return (os.environ.get("MAGPIE_BASE_URL") or DEFAULT_MAGPIE_API_BASE).strip().rstrip("/")
    if prov == "google":
        return DEFAULT_GOOGLE_API_BASE
    if prov == "anthropic":
        return DEFAULT_ANTHROPIC_API_BASE
    if prov == "deepseek":
        return DEFAULT_DEEPSEEK_API_BASE
    if prov == "ollama":
        raw_host = (os.environ.get("OLLAMA_HOST") or "http://127.0.0.1:11434").strip().rstrip("/")
        if not raw_host.startswith(("http://", "https://")):
            raw_host = f"http://{raw_host}"
        return raw_host if raw_host.endswith("/v1") else f"{raw_host}/v1"
    if prov == "lmstudio":
        return (os.environ.get("LMSTUDIO_BASE_URL") or DEFAULT_LMSTUDIO_API_BASE).strip().rstrip("/")
    if prov == "compatible":
        return ""
    return (os.environ.get("OPENAI_BASE_URL") or DEFAULT_OPENAI_API_BASE).strip().rstrip("/")


_KNOWN_PROVIDER_DEFAULTS: Dict[str, Dict[str, Any]] = {
    "magpie": {
        "base": DEFAULT_MAGPIE_API_BASE,
        "envs": ("MAGPIE_API_KEY",),
    },
    "openai": {
        "base": DEFAULT_OPENAI_API_BASE,
        "envs": ("OPENAI_API_KEY",),
    },
    "deepseek": {
        "base": DEFAULT_DEEPSEEK_API_BASE,
        "envs": ("DEEPSEEK_API_KEY",),
    },
    "google": {
        "base": DEFAULT_GOOGLE_API_BASE,
        "envs": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    },
    "anthropic": {
        "base": DEFAULT_ANTHROPIC_API_BASE,
        "envs": ("ANTHROPIC_API_KEY",),
    },
    "ollama": {
        "base": DEFAULT_OLLAMA_API_BASE,
        "envs": ("OLLAMA_API_KEY",),
    },
    "lmstudio": {
        "base": DEFAULT_LMSTUDIO_API_BASE,
        "envs": ("OPENAI_API_KEY",),
    },
    "compatible": {
        "base": "",
        "envs": ("OPENAI_API_KEY",),
    },
}


def provider_default_api_bases(provider: Any) -> set[str]:
    """Return all canonical/current default API bases for one provider."""
    prov = normalize_http_provider(provider)
    out: set[str] = set()
    for candidate in (
        default_api_base_for_provider(prov),
        (_KNOWN_PROVIDER_DEFAULTS.get(prov) or {}).get("base", ""),
    ):
        base = str(candidate or "").strip().rstrip("/").lower()
        if base:
            out.add(base)
    return out


def _all_known_provider_default_bases() -> set[str]:
    out: set[str] = set()
    for prov in _KNOWN_PROVIDER_DEFAULTS:
        out.update(provider_default_api_bases(prov))
    return out


def is_foreign_provider_default_base(provider: Any, api_base: Any) -> bool:
    """True when ``api_base`` is another provider's known default (stale after provider switch)."""
    base = str(api_base or "").strip().rstrip("/").lower()
    if not base:
        return False
    return base in (_all_known_provider_default_bases() - provider_default_api_bases(provider))


def provider_default_api_key_envs(provider: Any) -> set[str]:
    """Return all default API-key environment variable names for one provider."""
    prov = normalize_http_provider(provider)
    envs = (_KNOWN_PROVIDER_DEFAULTS.get(prov) or {}).get("envs")
    if envs:
        return {str(name).strip().upper() for name in envs if str(name).strip()}
    return {default_api_key_env_for_provider(prov).strip().upper()}


def _all_known_provider_default_envs() -> set[str]:
    out: set[str] = set()
    for prov in _KNOWN_PROVIDER_DEFAULTS:
        out.update(provider_default_api_key_envs(prov))
    return out


def is_foreign_provider_default_env(provider: Any, api_key_env: Any) -> bool:
    """True when ``api_key_env`` is another provider's default env (e.g. MAGPIE_API_KEY after switch)."""
    env_name = str(api_key_env or "").strip().upper()
    if not env_name:
        return False
    return env_name in (_all_known_provider_default_envs() - provider_default_api_key_envs(provider))


_ENDPOINT_PARAM_CAPS_LOCK = threading.Lock()
_ENDPOINT_PARAM_CAPS: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
_ENDPOINT_PARAM_CAP_ALIASES: Tuple[Tuple[str, str], ...] = (
    ("no_rf", "no_response_format"),
    ("no_temp", "no_temperature"),
    ("no_reasoning", "no_reasoning_effort"),
    ("no_thinking", "no_thinking_param"),
)


def _expand_endpoint_cap_aliases(data: Dict[str, Any]) -> Dict[str, Any]:
    """Mirror short/long capability flag aliases so L1/L2/L3 share 400-discovered caps."""
    out = dict(data)
    for short_key, long_key in _ENDPOINT_PARAM_CAP_ALIASES:
        if short_key in out and long_key not in out:
            out[long_key] = out[short_key]
        elif long_key in out and short_key not in out:
            out[short_key] = out[long_key]
    return out


def _stream_options_cap_key(provider: Any, api_base: Any, model: Any) -> Tuple[str, str, str]:
    return (
        normalize_http_provider(provider),
        str(api_base or "").strip().rstrip("/").lower(),
        str(model or "").strip().lower(),
    )


def get_endpoint_param_caps(provider: Any, api_base: Any = "", model: Any = "") -> Dict[str, Any]:
    """Return a copy of cached 400-discovered parameter capabilities for an endpoint."""
    key = _stream_options_cap_key(provider, api_base, model)
    with _ENDPOINT_PARAM_CAPS_LOCK:
        entry = _ENDPOINT_PARAM_CAPS.get(key)
        return _expand_endpoint_cap_aliases(entry) if entry else {}


def update_endpoint_param_caps(
    provider: Any,
    api_base: Any = "",
    model: Any = "",
    **updates: Any,
) -> Dict[str, Any]:
    """Update cached parameter capability flags/limits for an endpoint and return the copy."""
    if not updates:
        return get_endpoint_param_caps(provider, api_base, model)
    expanded = _expand_endpoint_cap_aliases(updates)
    key = _stream_options_cap_key(provider, api_base, model)
    with _ENDPOINT_PARAM_CAPS_LOCK:
        entry = _ENDPOINT_PARAM_CAPS.setdefault(key, {})
        entry.update(expanded)
        return _expand_endpoint_cap_aliases(entry)


def reset_endpoint_param_caps() -> None:
    """Clear all cached endpoint parameter capabilities (primarily for tests)."""
    with _ENDPOINT_PARAM_CAPS_LOCK:
        _ENDPOINT_PARAM_CAPS.clear()


def stream_options_supported(provider: Any, api_base: Any = "", model: Any = "") -> bool:
    """Whether ``stream_options.include_usage`` has not been rejected for this endpoint."""
    key = _stream_options_cap_key(provider, api_base, model)
    with _ENDPOINT_PARAM_CAPS_LOCK:
        return not bool((_ENDPOINT_PARAM_CAPS.get(key) or {}).get("no_stream_options"))


def mark_stream_options_unsupported(provider: Any, api_base: Any = "", model: Any = "") -> None:
    """Cache that an endpoint rejected ``stream_options`` with HTTP 400 (retry without it)."""
    update_endpoint_param_caps(provider, api_base, model, no_stream_options=True)


def reset_stream_options_caps() -> None:
    """Clear cached stream_options capability (clears unified endpoint caps for test isolation)."""
    reset_endpoint_param_caps()


def _build_solid_color_png(width: int, height: int, rgb: Tuple[int, int, int]) -> bytes:
    """Build a deterministic solid-color 8-bit RGB PNG using only stdlib."""
    w = max(1, int(width))
    h = max(1, int(height))
    r, g, b = (max(0, min(255, int(v))) for v in rgb)
    row = b"\x00" + bytes((r, g, b)) * w
    raw = row * h

    def _chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + kind
            + data
            + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(raw, 9))
        + _chunk(b"IEND", b"")
    )


def _vision_probe_limits() -> Tuple[int, int, int]:
    """Read registered probe geometry/limits lazily from the shared limits module."""
    try:
        from se_contracts import limits as _limits

        return (
            int(_limits.VISION_PROBE_PNG_WIDTH),
            int(_limits.VISION_PROBE_PNG_HEIGHT),
            int(_limits.VISION_PROBE_RESPONSE_MAX_CHARS),
        )
    except Exception:
        return 16, 16, 300


_VISION_PROBE_EXPECTED_COLOR = "GREEN"
_VISION_PROBE_COLOR_WORDS: Tuple[str, ...] = ("RED", "GREEN", "BLUE")
_VISION_PROBE_RGB: Tuple[int, int, int] = (0, 200, 0)
_VISION_PROBE_PNG_BASE64 = base64.b64encode(
    _build_solid_color_png(16, 16, _VISION_PROBE_RGB)
).decode("ascii")
_VISION_PROBE_REFUSAL_PATTERNS: Tuple[str, ...] = (
    "看不到",
    "无法查看",
    "无法看到",
    "不能查看",
    "不能看到",
    "没有看到",
    "无法识别图片",
    "看不到图片",
    "cannot see",
    "can't see",
    "can not see",
    "unable to see",
    "unable to view",
    "cannot view",
    "can't view",
    "not able to see",
    "no image",
    "no picture",
    "doesn't have image",
    "does not have image",
    "text only",
    "纯文本",
)


def _extract_probe_response_text(parsed: Any, protocol: str) -> str:
    """Extract assistant text from OpenAI-compatible/Google/Anthropic responses."""
    if not isinstance(parsed, dict):
        return ""
    normalized = (
        parsed
        if protocol == "openai_compat"
        else normalize_llm_response_to_choices(parsed, protocol)
    )
    choices = normalized.get("choices") if isinstance(normalized, dict) else None
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return ""
    message = choices[0].get("message")
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "\n".join(parts)
    return ""


def _classify_vision_probe_answer(
    content: str, *, expected_color: str = _VISION_PROBE_EXPECTED_COLOR
) -> Tuple[bool, str]:
    """Validate that a 200 response actually identified the probe image color.

    A proxy that silently drops ``image_url`` may still answer HTTP 200; requiring the
    exact dominant color (and rejecting refusals / blank / multiple guesses) closes
    that false-positive hole while keeping transient failures out of ``no_vision``.
    """
    _w, _h, max_chars = _vision_probe_limits()
    try:
        from se_contracts import limits as _limits

        text = _limits.clip_head_tail(content, max_chars)
    except Exception:
        text = str(content or "")[:max_chars]
    low = text.strip().lower()
    if not low:
        return False, "empty_response"
    if any(pat in low for pat in _VISION_PROBE_REFUSAL_PATTERNS):
        return False, "refusal_no_vision"
    colors: set[str] = set()
    parsed_obj: Any = None
    if "{" in text and "}" in text:
        try:
            parsed_obj = extract_json_object(text)
        except Exception:
            parsed_obj = None
    if isinstance(parsed_obj, dict):
        raw_color = parsed_obj.get("color")
        if isinstance(raw_color, str):
            token = raw_color.strip().upper()
            if token in _VISION_PROBE_COLOR_WORDS:
                colors.add(token)
    if not colors:
        for match in re.findall(r"\b(red|green|blue)\b", low):
            colors.add(match.upper())
    if len(colors) != 1:
        return False, "ambiguous_or_no_color"
    observed = next(iter(colors))
    if observed != expected_color.upper():
        return False, f"wrong_color:{observed}"
    return True, "ok"

_VISION_UNSUPPORTED_PATTERNS: Tuple[str, ...] = (
    "image_url",
    "image input",
    "image_input",
    "images are not supported",
    "does not support image",
    "doesn't support image",
    "not support image",
    "not support vision",
    "does not support vision",
    "doesn't support vision",
    "vision is not supported",
    "vision not supported",
    "multimodal is not supported",
    "multimodal not supported",
    "does not support multimodal",
    "no vision",
    "unsupported content type",
    "invalid content type",
    "content must be a string",
    "expected a string",
    "invalid type: sequence",
    "inline_data",
    "unknown variant `image_url`",
    "image is not supported",
    "cannot process image",
)


def is_vision_unsupported_error(status_code: Optional[int], detail: str) -> bool:
    """Return True when an upstream HTTP 400/422/415/501 clearly rejects image/vision inputs.

    Avoids poisoning ``no_vision`` cache on transient 429/5xx, auth 401/403, or unrelated
    parameter rejections (``max_tokens`` / ``temperature`` / ``reasoning_effort``).
    """
    if status_code is not None and int(status_code) not in (400, 404, 415, 422, 501):
        return False
    low = str(detail or "").strip().lower()
    if not low:
        return False
    if any(pat in low for pat in _VISION_UNSUPPORTED_PATTERNS):
        return True
    if ("image" in low or "vision" in low or "multimodal" in low) and any(
        tok in low for tok in ("unsupported", "not support", "invalid", "unrecognized", "cannot", "only text")
    ):
        return True
    return False


def is_vision_marked_unsupported(provider: Any, api_base: Any = "", model: Any = "") -> bool:
    """Whether ``(provider, api_base, model)`` has been cached as ``no_vision=True``."""
    return bool(get_endpoint_param_caps(provider, api_base, model).get("no_vision"))


def get_cached_vision_capability(provider: Any, api_base: Any = "", model: Any = "") -> Optional[bool]:
    """Return cached vision capability: ``True`` / ``False`` / ``None`` (unknown)."""
    caps = get_endpoint_param_caps(provider, api_base, model)
    if caps.get("no_vision"):
        return False
    if "vision_supported" in caps:
        return bool(caps["vision_supported"])
    return None


def mark_vision_capability(
    provider: Any,
    api_base: Any = "",
    model: Any = "",
    *,
    supported: bool,
) -> Dict[str, Any]:
    """Persist ``vision_supported`` / ``no_vision`` into the shared endpoint capability cache."""
    flag = bool(supported)
    return update_endpoint_param_caps(
        provider,
        api_base,
        model,
        vision_supported=flag,
        no_vision=(not flag),
    )


def probe_vision_capability(
    endpoint_or_secret: Any = None,
    model: str = "",
    *,
    provider: str = "",
    api_base: str = "",
    api_key: str = "",
    api_key_env: str = "",
    timeout_sec: float = 15.0,
    use_cache: bool = True,
    opener: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Lightweight semantic solid-color PNG vision probe cached in ``_ENDPOINT_PARAM_CAPS``.

    Accepts either an endpoint/entry dict as ``endpoint_or_secret`` or explicit keyword args
    (``provider`` / ``api_base`` / ``api_key`` / ``model``). Runs through the exact same
    :func:`build_messages_http_request` protocol adapter used in production (OpenAI-compat,
    Google Gemini native, Anthropic native). Sends a deterministic 16x16 solid GREEN PNG
    and requires the answer to identify GREEN; HTTP 400/422 vision rejection **or** an
    HTTP 200 response that fails to identify the color (proxy silently dropping
    ``image_url``, blank answer, refusal, wrong color) caches ``no_vision=True`` and
    reports ``reason="vision_content_mismatch"``. Transient failures (429/5xx/timeout/
    missing key) leave capability unknown (``None``) without poisoning the cache.
    """
    cfg = endpoint_or_secret if isinstance(endpoint_or_secret, dict) else {}
    raw_str = endpoint_or_secret.strip() if isinstance(endpoint_or_secret, str) else ""
    eff_provider = normalize_http_provider(provider or cfg.get("provider") or "openai")
    eff_model = str(model or cfg.get("model") or "").strip()
    eff_base = str(api_base or cfg.get("api_base") or "").strip().rstrip("/")
    if not eff_base and raw_str.startswith(("http://", "https://")):
        eff_base = raw_str.rstrip("/")
    if not eff_base:
        eff_base = (default_api_base_for_provider(eff_provider) or DEFAULT_OPENAI_API_BASE).strip().rstrip("/")
    eff_key_env = str(api_key_env or cfg.get("api_key_env") or "").strip() or default_api_key_env_for_provider(eff_provider)
    inline_key = str(api_key or cfg.get("api_key") or "").strip()
    if not inline_key and raw_str and not raw_str.startswith(("http://", "https://")):
        inline_key = raw_str
    secret = resolve_provider_api_key(
        eff_provider,
        api_key=inline_key,
        api_key_env=eff_key_env,
        api_base=eff_base,
    )

    if use_cache and eff_model:
        cached = get_cached_vision_capability(eff_provider, eff_base, eff_model)
        if cached is not None:
            return {
                "ok": cached,
                "vision_supported": cached,
                "cached": True,
                "provider": eff_provider,
                "api_base": eff_base,
                "model": eff_model,
                "status": None,
                "reason": "cached",
            }

    if not eff_model or not secret:
        return {
            "ok": False,
            "vision_supported": None,
            "cached": False,
            "provider": eff_provider,
            "api_base": eff_base,
            "model": eff_model,
            "status": None,
            "reason": "missing_model_or_api_key",
        }

    probe_w, probe_h, _probe_chars = _vision_probe_limits()
    probe_png_b64 = (
        _VISION_PROBE_PNG_BASE64
        if (probe_w, probe_h) == (16, 16)
        else base64.b64encode(
            _build_solid_color_png(probe_w, probe_h, _VISION_PROBE_RGB)
        ).decode("ascii")
    )
    messages = [
        {
            "role": "system",
            "content": (
                "You are a vision-capable assistant. Look at the attached image and answer "
                "only with its dominant color name: RED, GREEN, or BLUE."
            ),
        },
        {
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": (
                        "Identify the solid color in this image. Reply with exactly one word: "
                        "RED, GREEN, or BLUE."
                    ),
                },
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:image/png;base64,{probe_png_b64}"},
                },
            ],
        },
    ]
    bounded_timeout = clamp_http_timeout(timeout_sec, default=15.0, minimum=2.0, maximum=60.0)
    req, protocol = build_messages_http_request(
        provider=eff_provider,
        model=eff_model,
        api_key=secret,
        messages=messages,
        api_base=eff_base,
        include_response_format=False,
        include_temperature=False,
        max_tokens=32,
        stream=False,
    )
    use_sem = opener is None and is_loopback_url(req.full_url)
    try:
        guard = (
            gateway_slot(lambda: get_local_gateway_semaphore(req.full_url), bounded_timeout)
            if use_sem
            else nullcontext()
        )
        with guard:
            if opener is not None:
                resp_cm = opener(req, timeout=bounded_timeout)
            else:
                resp_cm = open_http_request(req, timeout=bounded_timeout)
            with resp_cm as resp:
                body = read_body(resp, bounded_timeout, 65536)
        raw_text = body.decode("utf-8", errors="replace") if isinstance(body, (bytes, bytearray)) else str(body or "")
        parsed: Any = None
        if raw_text.strip():
            try:
                parsed = json.loads(raw_text)
            except ValueError:
                parsed = None
        if isinstance(parsed, dict) and parsed.get("error"):
            err_msg = _error_message_from_upstream(parsed.get("error"))
            if is_vision_unsupported_error(400, err_msg):
                mark_vision_capability(eff_provider, eff_base, eff_model, supported=False)
                return {
                    "ok": False,
                    "vision_supported": False,
                    "cached": False,
                    "provider": eff_provider,
                    "api_base": eff_base,
                    "model": eff_model,
                    "protocol": protocol,
                    "status": 400,
                    "reason": "vision_unsupported",
                    "detail": _preserve_error_tail(err_msg, 240),
                }
            return {
                "ok": False,
                "vision_supported": None,
                "cached": False,
                "provider": eff_provider,
                "api_base": eff_base,
                "model": eff_model,
                "protocol": protocol,
                "status": 200,
                "reason": "upstream_error",
                "detail": _preserve_error_tail(err_msg, 240),
            }
        answer_text = _extract_probe_response_text(parsed, protocol)
        matched, mismatch_reason = _classify_vision_probe_answer(
            answer_text, expected_color=_VISION_PROBE_EXPECTED_COLOR
        )
        if not matched:
            mark_vision_capability(eff_provider, eff_base, eff_model, supported=False)
            return {
                "ok": False,
                "vision_supported": False,
                "cached": False,
                "provider": eff_provider,
                "api_base": eff_base,
                "model": eff_model,
                "protocol": protocol,
                "status": 200,
                "reason": "vision_content_mismatch",
                "detail": mismatch_reason,
                "expected_color": _VISION_PROBE_EXPECTED_COLOR,
                "observed_color": "",
                "probe_image": {"width": probe_w, "height": probe_h},
            }
        mark_vision_capability(eff_provider, eff_base, eff_model, supported=True)
        return {
            "ok": True,
            "vision_supported": True,
            "cached": False,
            "provider": eff_provider,
            "api_base": eff_base,
            "model": eff_model,
            "protocol": protocol,
            "status": 200,
            "reason": "ok",
            "expected_color": _VISION_PROBE_EXPECTED_COLOR,
            "observed_color": _VISION_PROBE_EXPECTED_COLOR,
            "probe_image": {"width": probe_w, "height": probe_h},
        }
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = read_body(exc, 5, 65536).decode("utf-8", errors="replace")
        except Exception:
            pass
        try:
            exc.close()
        except Exception:
            pass
        if is_vision_unsupported_error(exc.code, detail or str(exc.reason)):
            mark_vision_capability(eff_provider, eff_base, eff_model, supported=False)
            return {
                "ok": False,
                "vision_supported": False,
                "cached": False,
                "provider": eff_provider,
                "api_base": eff_base,
                "model": eff_model,
                "protocol": protocol,
                "status": int(exc.code),
                "reason": "vision_unsupported",
                "detail": _preserve_error_tail(detail or str(exc.reason), 240),
            }
        return {
            "ok": False,
            "vision_supported": None,
            "cached": False,
            "provider": eff_provider,
            "api_base": eff_base,
            "model": eff_model,
            "protocol": protocol,
            "status": int(exc.code),
            "reason": "http_error",
            "detail": _preserve_error_tail(detail or str(exc.reason), 240),
        }
    except Exception as exc:
        return {
            "ok": False,
            "vision_supported": None,
            "cached": False,
            "provider": eff_provider,
            "api_base": eff_base,
            "model": eff_model,
            "protocol": protocol,
            "status": None,
            "reason": "transport_error",
            "detail": str(exc)[:240],
        }


REASONING_EFFORTS: Tuple[str, ...] = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
#: 默认推理字符护栏（共享传输层）：高速思考模型正常 30~90s 深度推理可达 4 万~10 万字符，
#: 36k 会误杀正常推理；默认提高到 120000，仍保留 stall/总时长/真正的失控兜底。
DEFAULT_STREAM_REASONING_GUARD_CHARS = 120000
#: 旧版 36k 基准口径（保留以兼容跨层调用方与既有单测），由
#: ``SE_EXEC_AI_REASONING_GUARD_CHARS`` 统一覆盖（0 表示关闭）。
DEFAULT_REASONING_GUARD_CHARS = 36000


def _reasoning_guard_chars_env_override() -> Optional[int]:
    """Read the cross-layer reasoning char guard override (empty/invalid -> None)."""
    raw = os.environ.get("SE_EXEC_AI_REASONING_GUARD_CHARS", "").strip()
    if raw == "":
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return max(0, value)


def default_reasoning_guard_chars() -> int:
    """Shared default reasoning char guard with unified env override semantics.

    Layers (L1 api_adapter / L2 level2_qa / L3 execution AI) should call this
    helper instead of hardcoding ``reasoning_guard_chars=36000``.
    """
    override = _reasoning_guard_chars_env_override()
    return DEFAULT_REASONING_GUARD_CHARS if override is None else override


_CLOUD_THINKING_PREFIXES: Tuple[str, ...] = (
    "deepseek-flash",
    "deepseek-v4",
    "deepseek-reasoner",
    "glm",
    "qwen3",
    "qwen4",
    "kimi-k2",
    "kimi-k3",
)


def normalize_reasoning_effort(value: Any) -> str:
    """Normalize a ``reasoning_effort`` value to ``REASONING_EFFORTS``, or ``""``."""
    effort = str(value or "").strip().lower()
    return effort if effort in REASONING_EFFORTS else ""


def _bare_model_name(model: Any) -> str:
    name = str(model or "").strip().lower()
    if "::" in name:
        name = name.rsplit("::", 1)[-1].strip()
    if "/" in name:
        name = name.rsplit("/", 1)[-1].strip()
    for prefix in ("free-", "auto-"):
        if name.startswith(prefix):
            name = name[len(prefix):]
    return name


def default_reasoning_effort_for_model(
    provider: str,
    model: str,
    api_base: str = "",
    *,
    env_var: str = "",
    fallback_default: str = "none",
    cloud_thinking_default: bool = False,
) -> str:
    """Pick a safe default ``reasoning_effort`` for an OpenAI-compat model.

    Precedence:
    1. Explicit ``env_var`` override (when set to a valid effort).
    2. GLM-family bare model names default to ``"low"`` (they reject ``"none"``).
    3. Local gateways (``magpie`` / ``ollama`` / ``lmstudio`` / loopback URL) default to ``fallback_default``.
    4. When ``cloud_thinking_default=True``, known cloud thinking families default to ``"none"``.
    5. Otherwise return ``""``.
    """
    if env_var:
        env_effort = normalize_reasoning_effort(os.environ.get(env_var, ""))
        if env_effort:
            return env_effort
    prov = normalize_http_provider(provider)
    bare = _bare_model_name(model)
    if bare.startswith("glm") or re.search(r"(?:^|[-_/:])glm", bare):
        return "low"
    is_local = prov in ("magpie", "ollama", "lmstudio") or (bool(api_base) and is_loopback_url(api_base))
    if is_local:
        return normalize_reasoning_effort(fallback_default)
    if cloud_thinking_default and any(bare.startswith(prefix) for prefix in _CLOUD_THINKING_PREFIXES):
        return "none"
    return ""


class SseStreamError(RuntimeError):
    """Raised when an upstream gateway returns a structured error (SSE chunk or JSON body)."""

    def __init__(self, message: str, payload: Any = None) -> None:
        super().__init__(message)
        self.payload = payload


def _error_message_from_upstream(error_obj: Any) -> str:
    if isinstance(error_obj, dict):
        for key in ("message", "detail", "msg", "error_description", "type", "code"):
            value = error_obj.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        try:
            return json.dumps(error_obj, ensure_ascii=False)
        except Exception:
            return str(error_obj)
    return str(error_obj or "").strip()


def _preserve_error_tail(text: str, limit: int = 1200) -> str:
    """Collapse whitespace and keep both head and tail of a long upstream error body."""
    raw = " ".join(str(text or "").split())
    if len(raw) <= limit:
        return raw
    head = max(1, limit // 3)
    tail = max(1, limit - head - 1)
    return raw[:head] + "…" + raw[-tail:]


_LOCAL_GATEWAY_LOCK = threading.Lock()
_LOCAL_GATEWAY_SEMS: Dict[Tuple[str, str, int], Tuple[int, threading.Semaphore]] = {}
MAX_PARAM_REBUILDS = 5


def is_loopback_url(url: str) -> bool:
    """Return True if URL points to a local loopback host (bypass system proxy + rate-limit)."""
    try:
        host = (urllib.parse.urlparse(url).hostname or "").strip().lower()
    except Exception:
        return False
    return host in {"127.0.0.1", "localhost", "::1"}


def _local_gateway_limit() -> int:
    raw = (
        os.environ.get("SE_LOCAL_GATEWAY_MAX_CONCURRENCY")
        or os.environ.get("MAGPIE_MAX_CONCURRENCY")
        or "2"
    ).strip()
    try:
        return max(1, int(raw))
    except ValueError:
        return 2


def _local_gateway_key(url: str) -> Tuple[str, str, int]:
    try:
        parsed = urllib.parse.urlparse(url or "")
    except Exception:
        return ("http", "127.0.0.1", 80)
    scheme = (parsed.scheme or "http").lower()
    host = (parsed.hostname or "127.0.0.1").lower()
    try:
        port = parsed.port
    except ValueError:
        port = None
    if port is None:
        port = 443 if scheme == "https" else 80
    return (scheme, host, int(port))


def get_local_gateway_semaphore(url: str = "") -> threading.Semaphore:
    """Concurrency semaphore scoped per local ``(scheme, host, port)`` gateway.

    Defaults to 2 via ``SE_LOCAL_GATEWAY_MAX_CONCURRENCY`` (falling back to
    ``MAGPIE_MAX_CONCURRENCY``).  Calling without ``url`` uses a shared default
    bucket for backwards compatibility.
    """
    limit = _local_gateway_limit()
    key = _local_gateway_key(url) if url else ("default", "default", 0)
    with _LOCAL_GATEWAY_LOCK:
        cached = _LOCAL_GATEWAY_SEMS.get(key)
        if cached is None or cached[0] != limit:
            sem = threading.Semaphore(limit)
            _LOCAL_GATEWAY_SEMS[key] = (limit, sem)
            return sem
        return cached[1]


def parse_max_tokens_limit_from_error(detail: str) -> Optional[int]:
    """Extract a provider-reported upper bound for ``max_tokens`` from an HTTP 400 body."""
    text = str(detail or "")
    if not text:
        return None
    patterns = (
        r"valid\s+range[^\[\n]{0,40}\[\s*\d+\s*,\s*(\d+)\s*\]",
        r"range[^\[\n]{0,40}\[\s*\d+\s*,\s*(\d+)\s*\]",
        r"between\s+\d+\s+and\s+(\d+)",
        r"max(?:[_-]?completion|[_-]?output)?[_-]?tokens?[^0-9]{0,40}(?:<=|less than or equal to|must not exceed|exceeds?|at most|up to)\D{0,12}(\d+)",
        r"max(?:completion|output)tokens?[^0-9]{0,40}(?:<=|less than or equal to|must not exceed|exceeds?|at most|up to)\D{0,12}(\d+)",
        r"(?:maximum|max)(?:\s+(?:value|allowed|supported|limit|output|tokens?)){0,3}\s*(?:is|of|:|=)?\s*(\d+)",
        r"(?:at most|up to|not exceed)\s+(\d+)",
    )
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            try:
                value = int(match.group(1))
            except (TypeError, ValueError):
                continue
            if 64 <= value <= 1_000_000:
                return value
    return None


def _is_local_free_endpoint(provider: str, api_base: str) -> bool:
    """Return True for local self-hosted inference providers with zero marginal API cost."""
    prov = normalize_http_provider(provider)
    if prov in ("ollama", "lmstudio"):
        return True
    if prov == "magpie" or not api_base or not is_loopback_url(api_base):
        return False
    try:
        port = urllib.parse.urlparse(api_base).port
    except Exception:
        return False
    return port in (11434, 1234)


def _get_response_socket(resp: Any) -> Any:
    """Best-effort extract underlying socket from urllib HTTPResponse."""
    fp = getattr(resp, "fp", None)
    if hasattr(fp, "fp"):
        fp = fp.fp
    raw = getattr(fp, "raw", None) or getattr(resp, "raw", None)
    return getattr(raw, "_sock", None)


@dataclass
class StreamReadResult:
    """Structured outcome returned by :func:`read_openai_stream`."""

    raw: Optional[Dict[str, Any]] = None
    content_chars: int = 0
    reasoning_chars: int = 0
    first_chunk_seconds: Optional[float] = None
    chunks: int = 0
    #: 解析到的 SSE ``data:`` 事件数（含无效/错误事件，不含 ``[DONE]``）。
    events: int = 0
    #: 原始 SSE 传输字节累加（所有行字节，含 JSON 信封/心跳注释）。
    wire_bytes: int = 0
    #: 解析后有效 ``content + reasoning`` 的 UTF-8 字节累加。
    effective_bytes: int = 0
    timed_out: bool = False
    too_large: bool = False
    #: 精确超限原因：``wire_limit_exceeded`` / ``effective_body_too_large``。
    limit_reason: str = ""
    finish_reason: Optional[str] = None
    saw_done: bool = False
    saw_finish_reason: bool = False
    stream_truncated: bool = False
    end_reason: str = ""
    reasoning_runaway: bool = False
    #: 仅在推理流内部检测到兜圈重复时置 True（仍归入 reasoning_runaway 早停）。
    reasoning_loop_detected: bool = False
    reasoning_only_seconds: Optional[float] = None
    reasoning_stalled: bool = False
    error_message: str = ""
    error_obj: Any = None


# ---------------------------------------------------------------------------
# 增量滑动窗口循环检测（兜圈思考早停）：保守启发式，绝不误杀多样化长链推理。
# ---------------------------------------------------------------------------
REASONING_LOOP_MIN_CHARS = 20000
REASONING_LOOP_CHECK_INCREMENT = 4000
REASONING_LOOP_SEGMENT_CHARS = 1000
REASONING_LOOP_SEGMENTS = 4
REASONING_LOOP_SHINGLE_K = 16
REASONING_LOOP_DUPLICATE_SIMILARITY = 0.85
REASONING_LOOP_LOW_DIVERSITY_RATIO = 0.45
_LONG_CHAR_RUN_RE = re.compile(r"(.)\1{31,}")
_WHITESPACE_RUN_RE = re.compile(r"\s+")


def _normalize_loop_text(text: str) -> str:
    """Lowercase + collapse whitespace and degenerate single-char padding runs."""
    raw = str(text or "").lower()
    # 合成测试/异常填充可能出现单字符超长重复（如 "r"*5000），不是真实兜圈推理；
    # 折叠成单字符避免误杀，同时保留正常自然语言复读结构供后续检测。
    raw = _LONG_CHAR_RUN_RE.sub(r"\1", raw)
    return _WHITESPACE_RUN_RE.sub(" ", raw).strip()


def _loop_shingles(segment: str) -> set:
    if len(segment) < REASONING_LOOP_SHINGLE_K:
        return {segment} if segment else set()
    return {
        segment[index:index + REASONING_LOOP_SHINGLE_K]
        for index in range(0, len(segment) - REASONING_LOOP_SHINGLE_K + 1)
    }


def detect_reasoning_loop(reasoning_text: str) -> bool:
    """Detect obvious repetitive/looping reasoning in the tail window.

    Uses 4 consecutive ~1000-char normalized segments. Flags a loop only when
    all/most segments are near-duplicates (cluster or 2-cycle) or when the
    window-wide new-information ratio is extremely low. Normal diverse
    chain-of-thought reasoning stays far below these conservative thresholds.
    """
    normalized = _normalize_loop_text(reasoning_text)
    window_chars = REASONING_LOOP_SEGMENT_CHARS * REASONING_LOOP_SEGMENTS
    if len(normalized) < window_chars:
        return False
    tail = normalized[-window_chars:]
    segments = [
        tail[index * REASONING_LOOP_SEGMENT_CHARS:(index + 1) * REASONING_LOOP_SEGMENT_CHARS]
        for index in range(REASONING_LOOP_SEGMENTS)
    ]
    shingles = [_loop_shingles(segment) for segment in segments]
    if any(not item for item in shingles):
        return False
    high_pairs: list = []
    for left in range(REASONING_LOOP_SEGMENTS):
        for right in range(left + 1, REASONING_LOOP_SEGMENTS):
            denominator = min(len(shingles[left]), len(shingles[right])) or 1
            similarity = len(shingles[left] & shingles[right]) / denominator
            if similarity >= REASONING_LOOP_DUPLICATE_SIMILARITY:
                high_pairs.append((left, right))
    # (a) ≥3 个段彼此近似重复（同一段落反复复读）。
    if len(high_pairs) >= 3:
        return True
    # (b) 两对不相交的近似重复（A/B 交替兜圈或 A/A + B/B）。
    for first_index, first_pair in enumerate(high_pairs):
        for second_pair in high_pairs[first_index + 1:]:
            if not (set(first_pair) & set(second_pair)):
                return True
    # (c) 整个窗口新信息率极低（大量重复片段）。
    total_shingles = sum(len(item) for item in shingles) or 1
    distinct = len(set().union(*shingles))
    return (distinct / total_shingles) <= REASONING_LOOP_LOW_DIVERSITY_RATIO


def read_openai_stream(
    resp: Any,
    *,
    idle_timeout_sec: float,
    deadline: Optional[float] = None,
    content_deadline: Optional[float] = None,
    max_bytes: Optional[int] = None,
    wire_max_bytes: Optional[int] = None,
    effective_max_bytes: Optional[int] = None,
    reasoning_guard_seconds: float = 0.0,
    reasoning_guard_chars: int = 0,
    reasoning_stall_seconds: float = 0.0,
    on_heartbeat: Optional[Callable[[], Any]] = None,
    clock: Callable[[], float] = time.monotonic,
    strict_mid_stream_json: bool = False,
    strict_choices_schema: bool = False,
    allow_incomplete_read: bool = True,
    plain_json_fallback: bool = True,
) -> StreamReadResult:
    """Unified SSE/JSON reader for OpenAI-compatible HTTP responses.

    Preserves ``reasoning_content`` separately from ``content``, enforces
    per-line idle timeouts + separate pre-content/content deadlines, guards
    against stalled or runaway reasoning-only streams, supports optional
    heartbeat callbacks, and falls back to ``read_body`` for simplified mocks
    without ``readline``.

    Budgets:
    - ``wire_max_bytes`` bounds raw bytes read off the wire (SSE envelope,
      comments, JSON framing); default 32 MB via
      ``SE_LLM_STREAM_WIRE_MAX_BYTES``.
    - ``effective_max_bytes`` bounds decoded ``content + reasoning`` UTF-8
      bytes; default 8 MB via ``SE_LLM_STREAM_EFFECTIVE_MAX_BYTES``.
    - Legacy callers that pass only ``max_bytes`` keep the original behavior:
      the value bounds both wire and effective bytes.
    """
    raw_idle = float(idle_timeout_sec) if idle_timeout_sec else 90.0
    idle_sec = max(0.1, raw_idle)
    stall_sec = max(0.0, float(reasoning_stall_seconds or 0.0))
    guard_sec = max(0.0, float(reasoning_guard_seconds or 0.0))
    guard_chars = max(0, int(reasoning_guard_chars or 0))

    def _resolve_budget(explicit: Optional[int], legacy: Optional[int], env_value: int) -> int:
        if explicit is not None:
            try:
                return max(0, int(explicit))
            except (TypeError, ValueError):
                pass
        if legacy is not None:
            try:
                return max(0, int(legacy))
            except (TypeError, ValueError):
                pass
        try:
            return max(1, int(env_value))
        except (TypeError, ValueError):
            return 1

    wire_limit = _resolve_budget(wire_max_bytes, max_bytes, stream_wire_max_bytes())
    effective_limit = _resolve_budget(
        effective_max_bytes, max_bytes, stream_effective_max_bytes()
    )
    started = clock()
    last_activity = started
    default_deadline = started + max(idle_sec * 4.0, 600.0)
    base_deadline = float(deadline) if deadline is not None else default_deadline
    if content_deadline is not None:
        active_content_deadline = float(content_deadline)
    elif deadline is not None:
        active_content_deadline = started + max((base_deadline - started) * 2.5, idle_sec * 4.0, 600.0)
    else:
        active_content_deadline = default_deadline

    outcome = StreamReadResult()
    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    plain_parts: list[bytes] = []
    is_plain: Optional[bool] = None
    finish_reason: Optional[str] = None
    usage: Optional[Dict[str, Any]] = None
    model_name = ""
    wire_bytes = 0
    effective_bytes = 0
    events = 0
    next_loop_check_at = REASONING_LOOP_MIN_CHARS
    reasoning_started: Optional[float] = None
    last_chunk_at: Optional[float] = None
    reasoning_chars_seen = 0
    last_heartbeat = 0.0

    sock = _get_response_socket(resp)
    applied_socket_timeout: Optional[float] = None

    def _arm_socket(timeout_value: float) -> None:
        nonlocal applied_socket_timeout
        if sock is None or timeout_value <= 0 or applied_socket_timeout == timeout_value:
            return
        if not hasattr(sock, "settimeout"):
            return
        try:
            sock.settimeout(float(timeout_value))
        except OSError:
            return
        applied_socket_timeout = timeout_value

    def _window_timeout(has_reasoning: bool, has_content: bool) -> float:
        if stall_sec > 0 and has_reasoning and not has_content:
            return min(idle_sec, stall_sec)
        return idle_sec

    cls_readline = getattr(type(resp), "readline", None)
    inst_dict = getattr(resp, "__dict__", {})
    is_mock_obj = type(resp).__module__.startswith("unittest.mock")
    has_readline = (
        ("readline" in inst_dict and callable(inst_dict["readline"]))
        or (not is_mock_obj and callable(cls_readline))
    )

    def _consume_line(raw_line: Any, *, allow_truncated_tail: bool, can_peek_eof: bool) -> bool:
        nonlocal wire_bytes, effective_bytes, events, next_loop_check_at
        nonlocal is_plain, model_name, usage, finish_reason
        nonlocal reasoning_started, last_chunk_at, reasoning_chars_seen, last_heartbeat
        if isinstance(raw_line, str):
            line_bytes = raw_line.encode("utf-8", errors="replace")
            item = raw_line.strip()
        else:
            line_bytes = bytes(raw_line)
            item = None
        wire_bytes += len(line_bytes)
        outcome.wire_bytes = wire_bytes
        if wire_limit > 0 and wire_bytes > wire_limit:
            outcome.too_large = True
            outcome.limit_reason = "wire_limit_exceeded"
            return True
        if item is None:
            item = line_bytes.decode("utf-8", errors="replace").strip()
        if not item:
            return False
        if is_plain is None:
            is_plain = plain_json_fallback and not item.startswith(("data:", "event:", "id:", ":"))
        if is_plain:
            plain_parts.append(line_bytes)
            return False
        if not item.startswith("data:"):
            return False
        data = item[5:].strip()
        if not data:
            return False
        if data == "[DONE]":
            outcome.saw_done = True
            return True
        events += 1
        outcome.events = events
        try:
            chunk = json.loads(data)
        except ValueError:
            if strict_mid_stream_json:
                if allow_truncated_tail and content_parts:
                    return True
                if content_parts and can_peek_eof and has_readline:
                    nxt = resp.readline(wire_limit + 1 if wire_limit > 0 else (1 << 62))
                    if not nxt:
                        return True
                raise
            return False
        if not isinstance(chunk, dict):
            if strict_choices_schema:
                raise ValueError(f"SSE 响应块格式错误：{chunk!r}"[:200])
            return False
        if chunk.get("error"):
            err_obj = chunk.get("error")
            outcome.error_obj = err_obj
            outcome.error_message = (_error_message_from_upstream(err_obj) or str(err_obj))[:1000]
            return True
        outcome.chunks += 1
        chunk_now = clock()
        if outcome.first_chunk_seconds is None:
            outcome.first_chunk_seconds = round(chunk_now - started, 3)
        # Only a parsed chunk refreshes the reasoning stall baseline.
        last_chunk_at = chunk_now
        if reasoning_started is None:
            reasoning_started = chunk_now
        if chunk.get("model"):
            model_name = str(chunk["model"])
        if isinstance(chunk.get("usage"), dict):
            usage = chunk["usage"]
        choices = chunk.get("choices")
        if choices:
            if not isinstance(choices, list) or not isinstance(choices[0], dict):
                if strict_choices_schema:
                    raise ValueError("SSE choices 格式错误")
            else:
                choice = choices[0]
                raw_delta = choice.get("delta")
                if raw_delta is None:
                    delta = choice.get("message")
                else:
                    delta = raw_delta
                if delta is not None and not isinstance(delta, dict):
                    if strict_choices_schema:
                        raise ValueError("SSE delta 格式错误")
                    delta = None
                if isinstance(delta, dict):
                    content = delta.get("content")
                    reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                    if isinstance(content, str) and content:
                        content_parts.append(content)
                        effective_bytes += len(content.encode("utf-8", errors="replace"))
                    if isinstance(reasoning, str) and reasoning:
                        reasoning_parts.append(reasoning)
                        reasoning_chars_seen += len(reasoning)
                        effective_bytes += len(reasoning.encode("utf-8", errors="replace"))
                    outcome.effective_bytes = effective_bytes
                    if effective_limit > 0 and effective_bytes > effective_limit:
                        outcome.too_large = True
                        outcome.limit_reason = "effective_body_too_large"
                        return True
                if choice.get("finish_reason"):
                    finish_reason = choice["finish_reason"]
                    outcome.saw_finish_reason = True
        if content_parts:
            reasoning_started = None
        elif reasoning_parts:
            if reasoning_chars_seen >= next_loop_check_at:
                next_loop_check_at = reasoning_chars_seen + REASONING_LOOP_CHECK_INCREMENT
                if detect_reasoning_loop("".join(reasoning_parts)[-16000:]):
                    outcome.reasoning_runaway = True
                    outcome.reasoning_loop_detected = True
                    outcome.content_chars = 0
                    outcome.reasoning_chars = reasoning_chars_seen
                    outcome.reasoning_stalled = False
                    outcome.reasoning_only_seconds = round(
                        clock() - (reasoning_started or started), 3
                    )
                    return True
            if guard_sec > 0 or guard_chars > 0 or stall_sec > 0:
                elapsed = clock() - (reasoning_started or started)
                outcome.reasoning_only_seconds = round(elapsed, 3)
                too_long = guard_sec > 0 and elapsed >= guard_sec
                too_many = guard_chars > 0 and reasoning_chars_seen >= guard_chars
                if too_long or too_many:
                    outcome.reasoning_runaway = True
                    outcome.content_chars = 0
                    outcome.reasoning_chars = reasoning_chars_seen
                    outcome.reasoning_stalled = False
                    return True
        if on_heartbeat is not None:
            beat = clock()
            if beat - last_heartbeat >= 15.0:
                last_heartbeat = beat
                try:
                    on_heartbeat()
                except Exception:
                    pass
        return False

    if has_readline:
        _arm_socket(_window_timeout(False, False))
        while True:
            now = clock()
            active_deadline = active_content_deadline if content_parts else base_deadline
            if now >= active_deadline or now - last_activity >= idle_sec:
                outcome.timed_out = True
                break
            _arm_socket(_window_timeout(bool(reasoning_parts), bool(content_parts)))
            if (
                reasoning_parts
                and not content_parts
                and stall_sec > 0
                and last_chunk_at is not None
                and now - last_chunk_at >= stall_sec
            ):
                outcome.reasoning_runaway = True
                outcome.reasoning_stalled = True
                outcome.reasoning_chars = reasoning_chars_seen
                outcome.reasoning_only_seconds = round(now - (reasoning_started or started), 3)
                break
            try:
                line = resp.readline(wire_limit + 1 if wire_limit > 0 else (1 << 62))
            except TimeoutError:
                timed_out_at = clock()
                if (
                    reasoning_parts
                    and not content_parts
                    and stall_sec > 0
                    and last_chunk_at is not None
                    and timed_out_at - last_chunk_at >= stall_sec
                ):
                    outcome.reasoning_runaway = True
                    outcome.reasoning_stalled = True
                    outcome.reasoning_chars = reasoning_chars_seen
                    outcome.reasoning_only_seconds = round(timed_out_at - (reasoning_started or started), 3)
                else:
                    outcome.timed_out = True
                break
            except IncompleteRead as exc:
                if not allow_incomplete_read:
                    raise
                if exc.partial:
                    parts = exc.partial.splitlines(keepends=True)
                    last_idx = len(parts) - 1
                    for idx, part in enumerate(parts):
                        if _consume_line(
                            part,
                            allow_truncated_tail=(idx == last_idx),
                            can_peek_eof=False,
                        ):
                            break
                elif not content_parts and not reasoning_parts and not plain_parts:
                    raise
                break
            except (OSError, HTTPException):
                break
            if not line:
                break
            if isinstance(line, (bytes, bytearray)):
                is_done_line = len(line) <= 32 and line.strip() == b"data: [DONE]"
            else:
                line_text = str(line)
                is_done_line = len(line_text) <= 32 and line_text.strip() == "data: [DONE]"
            if is_done_line:
                outcome.saw_done = True
                break
            now_after = clock()
            if now_after - last_activity >= idle_sec or now_after > active_deadline:
                outcome.timed_out = True
                break
            last_activity = now_after
            if _consume_line(line, allow_truncated_tail=False, can_peek_eof=True):
                break
    else:
        salvaged_incomplete = False
        try:
            raw_bytes = read_body(resp, idle_sec, wire_limit if wire_limit > 0 else (1 << 62))
        except IncompleteRead as exc:
            if not allow_incomplete_read or not exc.partial:
                raise
            raw_bytes = exc.partial
            salvaged_incomplete = True
        if not raw_bytes:
            return outcome
        parts = raw_bytes.splitlines(keepends=True)
        last_idx = len(parts) - 1
        for idx, part in enumerate(parts):
            if _consume_line(
                part,
                allow_truncated_tail=(salvaged_incomplete and idx == last_idx),
                can_peek_eof=False,
            ):
                break

    if is_plain:
        if outcome.timed_out or outcome.too_large:
            return outcome
        try:
            parsed = json.loads(b"".join(plain_parts).decode("utf-8", errors="replace"))
        except ValueError:
            outcome.raw = None
            return outcome
        if not isinstance(parsed, dict):
            outcome.raw = None
            return outcome
        outcome.raw = parsed
        if parsed.get("error") and not parsed.get("choices"):
            err_obj = parsed.get("error")
            outcome.error_obj = err_obj
            outcome.error_message = (_error_message_from_upstream(err_obj) or str(err_obj))[:1000]
            return outcome
        choices = parsed.get("choices") or []
        c_text: Any = None
        r_text: Any = None
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            c0 = choices[0]
            msg = c0.get("message") or c0.get("delta") or {}
            if isinstance(msg, dict):
                c_text = msg.get("content")
                r_text = msg.get("reasoning_content") or msg.get("reasoning")
                if isinstance(c_text, str):
                    outcome.content_chars = len(c_text)
                if isinstance(r_text, str):
                    outcome.reasoning_chars = len(r_text)
            if c0.get("finish_reason"):
                outcome.finish_reason = c0["finish_reason"]
                outcome.saw_finish_reason = True
        effective_bytes = (
            (len(c_text.encode("utf-8", errors="replace")) if isinstance(c_text, str) else 0)
            + (len(r_text.encode("utf-8", errors="replace")) if isinstance(r_text, str) else 0)
        )
        outcome.effective_bytes = effective_bytes
        if effective_limit > 0 and effective_bytes > effective_limit:
            outcome.too_large = True
            outcome.limit_reason = "effective_body_too_large"
            outcome.end_reason = "effective_body_too_large"
            return outcome
        if (
            (not isinstance(c_text, str) or not c_text)
            and isinstance(r_text, str)
            and outcome.reasoning_chars >= REASONING_LOOP_MIN_CHARS
            and detect_reasoning_loop(r_text[-16000:])
        ):
            outcome.reasoning_runaway = True
            outcome.reasoning_loop_detected = True
            outcome.end_reason = "reasoning_runaway"
            return outcome
        outcome.end_reason = "finish_reason" if outcome.saw_finish_reason else "json"
        outcome.raw["_stream_meta"] = {
            "saw_done": outcome.saw_done,
            "saw_finish_reason": outcome.saw_finish_reason,
            "truncated": outcome.stream_truncated,
            "end_reason": outcome.end_reason,
        }
        return outcome

    content = "".join(content_parts)
    reasoning = "".join(reasoning_parts)
    outcome.content_chars = len(content)
    outcome.reasoning_chars = len(reasoning)
    outcome.finish_reason = finish_reason
    if outcome.timed_out:
        outcome.end_reason = "timed_out"
    elif outcome.too_large:
        outcome.end_reason = outcome.limit_reason or "too_large"
    elif outcome.reasoning_runaway:
        outcome.end_reason = "reasoning_runaway"
    elif outcome.error_obj is not None:
        outcome.end_reason = "upstream_error"
    elif outcome.saw_done:
        outcome.end_reason = "done"
    elif outcome.saw_finish_reason:
        outcome.end_reason = "finish_reason"
    elif outcome.chunks == 0 and not content and not reasoning:
        outcome.end_reason = "empty"
    else:
        outcome.end_reason = "eof_unexpected"
    if (
        not outcome.timed_out
        and not outcome.too_large
        and not outcome.reasoning_runaway
        and outcome.error_obj is None
        and not outcome.saw_done
        and not outcome.saw_finish_reason
        and (content_parts or reasoning_parts or outcome.chunks > 0)
    ):
        outcome.stream_truncated = True
    if finish_reason:
        effective_finish = finish_reason
    elif outcome.stream_truncated:
        effective_finish = "incomplete"
    else:
        effective_finish = "stop"
    msg_obj: Dict[str, Any] = {"content": content}
    if reasoning:
        msg_obj["reasoning_content"] = reasoning
    choice_obj: Dict[str, Any] = {
        "finish_reason": effective_finish,
        "message": msg_obj,
    }
    if reasoning:
        choice_obj["reasoning_len"] = len(reasoning)
    outcome.raw = {
        "model": model_name,
        "choices": [choice_obj],
        "usage": usage or {},
        "_stream_meta": {
            "saw_done": outcome.saw_done,
            "saw_finish_reason": outcome.saw_finish_reason,
            "truncated": outcome.stream_truncated,
            "end_reason": outcome.end_reason,
        },
    }
    return outcome


def _read_sse_or_json_dict(
    resp: Any,
    timeout_sec: float,
    *,
    idle_timeout_sec: Optional[float] = None,
    reasoning_guard_seconds: float = 0.0,
    reasoning_guard_chars: int = DEFAULT_STREAM_REASONING_GUARD_CHARS,
    reasoning_stall_seconds: float = 45.0,
) -> Dict[str, Any]:
    """Read an OpenAI-compat response body as either SSE stream or plain JSON."""
    idle_sec = max(0.1, float(idle_timeout_sec if idle_timeout_sec is not None else (timeout_sec or 90.0)))
    outcome = read_openai_stream(
        resp,
        idle_timeout_sec=idle_sec,
        wire_max_bytes=stream_wire_max_bytes(),
        effective_max_bytes=stream_effective_max_bytes(),
        reasoning_guard_seconds=reasoning_guard_seconds,
        reasoning_guard_chars=reasoning_guard_chars,
        reasoning_stall_seconds=reasoning_stall_seconds,
    )
    if outcome.timed_out:
        raise TimeoutError("读取流式响应超时")
    if outcome.too_large:
        raise ConnectionError(
            f"响应体超过读取上限（{outcome.limit_reason or 'body_too_large'}："
            f"wire={outcome.wire_bytes}B, effective={outcome.effective_bytes}B, events={outcome.events}）"
        )
    if outcome.reasoning_runaway:
        raise TimeoutError("模型推理失控/停滞，未在限定窗口内产出内容")
    if outcome.error_message:
        if isinstance(outcome.raw, dict) and outcome.raw.get("error") and not outcome.raw.get("choices"):
            raise SseStreamError(f"上游网关返回错误响应：{outcome.error_message}", outcome.raw)
        raise SseStreamError(f"SSE stream error: {outcome.error_message}", outcome.error_obj)
    if isinstance(outcome.raw, dict) and outcome.raw.get("error") and not outcome.raw.get("choices"):
        err_obj = outcome.raw.get("error")
        message = _error_message_from_upstream(err_obj)
        raise SseStreamError(f"上游网关返回错误响应：{message or err_obj}", outcome.raw)
    if outcome.raw is None:
        raise ValueError("expected JSON object")
    return outcome.raw


def open_http_request(req: urllib.request.Request, *, timeout: float) -> Any:
    """Bypass system proxy on loopback URLs so local Windows proxy tools never hijack 127.0.0.1."""
    if is_loopback_url(req.full_url):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return opener.open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)


def is_retryable_http_error(exc: BaseException) -> bool:
    """429 / 5xx / transport failures are safe to retry with exponential backoff."""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code == 429 or 500 <= exc.code < 600
    return isinstance(exc, (urllib.error.URLError, TimeoutError, OSError))


def parse_retry_after(exc_or_header: Any) -> Optional[float]:
    """Parse HTTP ``Retry-After`` seconds or RFC HTTP-date into positive delay seconds."""
    if exc_or_header is None or isinstance(exc_or_header, bool):
        return None
    if isinstance(exc_or_header, (int, float)):
        val = float(exc_or_header)
        return val if math.isfinite(val) and val > 0 else None
    raw: Any
    if isinstance(exc_or_header, urllib.error.HTTPError) or hasattr(exc_or_header, "headers"):
        headers = getattr(exc_or_header, "headers", None)
        if headers is None or not hasattr(headers, "get"):
            return None
        raw = headers.get("Retry-After") or headers.get("retry-after")
    else:
        raw = exc_or_header
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        val = float(text)
    except ValueError:
        pass
    else:
        return val if math.isfinite(val) and val > 0 else None
    try:
        dt = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    delta = (dt - datetime.now(timezone.utc)).total_seconds()
    return delta if math.isfinite(delta) and delta > 0 else None


def compute_retry_delay(
    attempt: int,
    exc: Optional[BaseException] = None,
    *,
    base_sec: float = 2.0,
    max_sec: float = 30.0,
) -> float:
    """Compute bounded retry delay honoring ``Retry-After`` when present."""
    safe_base = max(0.0, float(base_sec))
    safe_max = max(0.0, float(max_sec))
    safe_attempt = max(0, int(attempt))
    exp_delay = safe_base * (2 ** safe_attempt)
    retry_after = parse_retry_after(exc) if exc is not None else None
    delay = max(exp_delay, retry_after) if retry_after is not None else exp_delay
    if safe_max <= 0.0:
        return 0.0
    return min(delay, safe_max)


def clamp_http_timeout(
    value: Any,
    default: float = 90.0,
    minimum: float = 5.0,
    maximum: float = 180.0,
) -> float:
    """Coerce a caller-supplied HTTP timeout into a sane, bounded float.

    Unparseable / missing / non-positive / non-finite values fall back to ``default``;
    everything else is clamped into ``[minimum, maximum]``. ``minimum``/``maximum`` are
    normalised so an inverted pair can never widen the caller's intent.
    """
    try:
        low = float(minimum)
        high = float(maximum)
    except (TypeError, ValueError):
        low, high = 5.0, 180.0
    if not math.isfinite(low):
        low = 5.0
    if not math.isfinite(high):
        high = 180.0
    if low > high:
        low, high = high, low
    try:
        fallback = float(default)
    except (TypeError, ValueError):
        fallback = 90.0
    if not math.isfinite(fallback) or fallback <= 0:
        fallback = 90.0
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return fallback
    if not math.isfinite(parsed) or parsed <= 0:
        return fallback
    if parsed < low:
        return low
    if parsed > high:
        return high
    return parsed


MODEL_PRICING_PER_1M: Dict[str, Tuple[float, float]] = {
    "hy4flash-free": (0.0, 0.0),
    "hy4flash": (0.15, 0.60),
    "hy4std": (0.60, 2.40),
    "deepseek-v4.1-flash": (0.15, 0.60),
    "deepseek-v4-pro": (0.55, 2.20),
    "glm-5.3-flash": (0.12, 0.42),
    "glm-5.4": (0.60, 2.40),
    "kimi-k3.1-pro": (0.60, 2.50),
    "minimax-m4": (0.30, 1.20),
    "gpt-4o": (2.5, 10.0),
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4.1": (2.0, 8.0),
    "gpt-4.1-mini": (0.4, 1.6),
    "o3": (2.0, 8.0),
    "claude-3-5-sonnet": (3.0, 15.0),
    "claude-sonnet-4": (3.0, 15.0),
    "claude-opus-4": (15.0, 75.0),
    "gemini-2.5-pro": (1.25, 10.0),
    "gemini-2.5-flash": (0.15, 0.60),
    "deepseek-chat": (0.27, 1.10),
    "deepseek-reasoner": (0.55, 2.19),
}


def extract_usage_and_cost(
    raw_resp: Dict[str, Any],
    protocol: str,
    model: str,
    *,
    provider: str = "",
    api_base: str = "",
    request_text: str = "",
    response_text: str = "",
) -> Tuple[int, int, float]:
    """Extract prompt/completion tokens and compute estimated USD cost across providers."""
    raw_resp = raw_resp if isinstance(raw_resp, dict) else {}
    prompt_tokens = 0
    completion_tokens = 0
    cached_tokens = 0

    if protocol == "google_native":
        meta = raw_resp.get("usageMetadata") or {}
        prompt_tokens = int(meta.get("promptTokenCount") or 0)
        completion_tokens = int(meta.get("candidatesTokenCount") or 0)
        cached_tokens = int(meta.get("cachedContentTokenCount") or 0)
    elif protocol == "anthropic_native":
        usage = raw_resp.get("usage") or {}
        prompt_tokens = int(usage.get("input_tokens") or 0)
        completion_tokens = int(usage.get("output_tokens") or 0)
        cached_tokens = int(usage.get("cache_read_input_tokens") or 0)
    else:
        usage = raw_resp.get("usage") or {}
        prompt_tokens = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
        completion_tokens = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
        details = usage.get("prompt_tokens_details") or {}
        if isinstance(details, dict):
            cached_tokens = int(details.get("cached_tokens") or 0)

    if prompt_tokens <= 0 and completion_tokens <= 0:
        # 网关未返回 usage（常见于未请求 stream_options.include_usage 的流式响应）：
        # 严禁伪造固定 $0.01 假计费；有文本时按 ~4 chars/token 估算，无文本则明确记 0。
        est_prompt = 0
        if str(request_text or "").strip():
            est_prompt = max(1, (len(str(request_text)) + 3) // 4)
        resp_text = str(response_text or "")
        if not resp_text:
            try:
                resp_text = extract_llm_content(raw_resp or {}, protocol) or ""
            except Exception:
                resp_text = ""
            if not resp_text:
                try:
                    choices = (raw_resp or {}).get("choices") or []
                    choice0 = choices[0] if choices and isinstance(choices[0], dict) else {}
                    msg = choice0.get("message") or choice0.get("delta") or {}
                    if isinstance(msg, dict):
                        resp_text = str(msg.get("reasoning_content") or msg.get("reasoning") or "")
                except Exception:
                    resp_text = ""
        est_completion = max(1, (len(resp_text) + 3) // 4) if resp_text else 0
        if est_prompt or est_completion:
            logger.warning(
                "LLM 响应缺少 usage，已按文本长度估算 token（prompt≈%s, completion≈%s, provider=%s, model=%s）",
                est_prompt,
                est_completion,
                provider or "unknown",
                model,
            )
            prompt_tokens, completion_tokens = est_prompt, est_completion
        else:
            logger.warning(
                "LLM 响应缺少 usage 且无文本可估算，成本按 0 记录（provider=%s, model=%s）",
                provider or "unknown",
                model,
            )
            return 0, 0, 0.0

    if _is_local_free_endpoint(provider, api_base):
        return prompt_tokens, completion_tokens, 0.0

    in_rate, out_rate = (2.0, 8.0)
    low_m = (model or "").lower()
    for prefix, rates in MODEL_PRICING_PER_1M.items():
        if prefix in low_m:
            in_rate, out_rate = rates
            break

    billable_in = max(0, prompt_tokens - cached_tokens)
    cost = (
        (billable_in * in_rate / 1_000_000.0)
        + (cached_tokens * in_rate * 0.25 / 1_000_000.0)
        + (completion_tokens * out_rate / 1_000_000.0)
    )
    return prompt_tokens, completion_tokens, round(cost, 6)


def resolve_provider_api_key(
    provider: str,
    *,
    api_key: str = "",
    api_key_env: str = "",
    api_base: str = "",
) -> str:
    prov = normalize_http_provider(provider)
    if api_key.strip():
        return api_key.strip()
    explicit_env = (api_key_env or "").strip()
    own_envs: Tuple[str, ...]
    if prov == "google":
        own_envs = ("GEMINI_API_KEY", "GOOGLE_API_KEY")
    elif prov == "magpie":
        own_envs = ("MAGPIE_API_KEY",)
    elif prov == "anthropic":
        own_envs = ("ANTHROPIC_API_KEY",)
    elif prov == "deepseek":
        own_envs = ("DEEPSEEK_API_KEY",)
    elif prov == "ollama":
        own_envs = ("OLLAMA_API_KEY",)
    elif prov in ("openai", "lmstudio", "compatible"):
        own_envs = ("OPENAI_API_KEY",)
    else:
        own_envs = (default_api_key_env_for_provider(prov),)
    all_default_envs = _all_known_provider_default_envs()
    explicit_env_upper = explicit_env.upper()
    explicit_is_foreign_default = (
        bool(explicit_env)
        and explicit_env_upper in all_default_envs
        and explicit_env_upper not in {name.upper() for name in own_envs}
    )
    candidates: list[str] = []
    if explicit_env and not explicit_is_foreign_default:
        candidates.append(explicit_env)
    for env_name in own_envs:
        if env_name not in candidates:
            candidates.append(env_name)
    if explicit_env and explicit_env not in candidates:
        # 显式指定了其它 provider 的默认变量名：优先当前 provider 默认 env；
        # 若当前默认 env 全部未配置，仍按显式环境变量名取值（保留合法自定义网关用法）。
        candidates.append(explicit_env)
    for env_name in candidates:
        value = os.environ.get(env_name, "").strip()
        if value:
            return value
    if prov == "magpie":
        return "magpie"
    if is_loopback_url(api_base):
        return "local"
    if prov in ("ollama", "lmstudio") and not api_base:
        return "local"
    return ""


def _parse_data_url_image(url: str) -> Optional[Tuple[str, str]]:
    """Parse ``data:<mime>;base64,<payload>`` into ``(mime_type, base64_data)``."""
    raw = str(url or "").strip()
    if not raw.startswith("data:") or ";base64," not in raw:
        return None
    header, b64 = raw[5:].split(";base64,", 1)
    mime = header.strip() or "image/png"
    data = b64.strip()
    if not data:
        return None
    return mime, data


def _extract_system_and_conversation(
    messages: Any,
) -> Tuple[str, list[Tuple[str, Any]]]:
    system_parts: list[str] = []
    conv: list[Tuple[str, Any]] = []
    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user").strip().lower()
        content = msg.get("content")
        if role == "system":
            if isinstance(content, list):
                text = "\n".join(
                    str(p.get("text") or "")
                    for p in content
                    if isinstance(p, dict) and p.get("type") == "text" and p.get("text")
                )
            else:
                text = str(content or "")
            if text.strip():
                system_parts.append(text.strip())
        else:
            norm_role = "assistant" if role in ("assistant", "model") else "user"
            conv.append((norm_role, content))
    return "\n\n".join(system_parts), conv


def _to_google_parts(content: Any) -> list[Dict[str, Any]]:
    if isinstance(content, list):
        parts: list[Dict[str, Any]] = []
        for item in content:
            if not isinstance(item, dict):
                continue
            itype = str(item.get("type") or "").strip().lower()
            if itype == "text":
                text = str(item.get("text") or "")
                if text:
                    parts.append({"text": text})
            elif itype == "image_url":
                img_obj = item.get("image_url")
                url = img_obj.get("url") if isinstance(img_obj, dict) else img_obj
                parsed = _parse_data_url_image(str(url or ""))
                if parsed is not None:
                    mime, b64 = parsed
                    parts.append({"inline_data": {"mime_type": mime, "data": b64}})
        return parts or [{"text": ""}]
    return [{"text": "" if content is None else str(content)}]


def _to_anthropic_content(content: Any) -> Any:
    if isinstance(content, list):
        blocks: list[Dict[str, Any]] = []
        for item in content:
            if not isinstance(item, dict):
                continue
            itype = str(item.get("type") or "").strip().lower()
            if itype == "text":
                text = str(item.get("text") or "")
                if text:
                    blocks.append({"type": "text", "text": text})
            elif itype == "image_url":
                img_obj = item.get("image_url")
                url = img_obj.get("url") if isinstance(img_obj, dict) else img_obj
                parsed = _parse_data_url_image(str(url or ""))
                if parsed is not None:
                    mime, b64 = parsed
                    blocks.append(
                        {
                            "type": "image",
                            "source": {"type": "base64", "media_type": mime, "data": b64},
                        }
                    )
        return blocks or [{"type": "text", "text": ""}]
    return "" if content is None else str(content)


def _merge_anthropic_content(first: Any, second: Any) -> Any:
    if isinstance(first, str) and isinstance(second, str):
        return f"{first}\n\n{second}" if first and second else (first or second)
    left = [{"type": "text", "text": first}] if isinstance(first, str) else list(first)
    right = [{"type": "text", "text": second}] if isinstance(second, str) else list(second)
    return left + right


def _is_native_google(prov: str, raw_base: str) -> bool:
    if normalize_http_provider(prov) != "google":
        return False
    base = (raw_base or "").strip().rstrip("/")
    low = base.lower()
    return not base or ("openai" not in low and not low.endswith("/chat/completions"))


def _is_native_anthropic(prov: str, raw_base: str) -> bool:
    if normalize_http_provider(prov) != "anthropic":
        return False
    base = (raw_base or "").strip().rstrip("/")
    low = base.lower()
    return not base or ("openai" not in low and not low.endswith("/chat/completions"))


def build_messages_http_request(
    *,
    provider: str,
    model: str,
    api_key: str,
    messages: list[Dict[str, Any]],
    api_base: str = "",
    include_response_format: bool = True,
    include_temperature: bool = True,
    reasoning_effort: Optional[str] = None,
    temperature: float = 0.2,
    max_tokens: Optional[int] = None,
    use_max_completion_tokens: bool = False,
    stream: bool = False,
    include_stream_options: bool = True,
) -> Tuple[urllib.request.Request, str]:
    """Build a provider-native or OpenAI-compatible HTTP request from OpenAI-shaped messages.

    Supports multi-turn conversations and ``image_url`` base64 data URI vision blocks
    across Google Gemini native (``:generateContent``), Anthropic native (``/v1/messages``),
    and OpenAI-compatible endpoints (OpenAI / DeepSeek / Magpie / Ollama / LM Studio / custom).
    """
    prov = normalize_http_provider(provider)
    raw_base = (api_base or "").strip().rstrip("/")
    # 0 / negative means "unset" (use provider default / omit the field); never
    # emit a literal max_tokens=0 which some providers interpret as 1 token.
    try:
        if max_tokens is not None and int(max_tokens) <= 0:
            max_tokens = None
    except (TypeError, ValueError):
        max_tokens = None

    if _is_native_google(prov, raw_base):
        base = raw_base or DEFAULT_GOOGLE_API_BASE
        clean_model = model[7:] if str(model).startswith("models/") else str(model)
        url = base if base.endswith(":generateContent") else f"{base}/models/{clean_model}:generateContent"
        prompt_sys, conv = _extract_system_and_conversation(messages)
        contents: list[Dict[str, Any]] = []
        for role, content in conv:
            g_role = "model" if role == "assistant" else "user"
            parts = _to_google_parts(content)
            if contents and contents[-1]["role"] == g_role:
                contents[-1]["parts"].extend(parts)
            else:
                contents.append({"role": g_role, "parts": parts})
        if not contents:
            contents = [{"role": "user", "parts": [{"text": ""}]}]
        gen_cfg: Dict[str, Any] = {}
        if include_temperature:
            gen_cfg["temperature"] = temperature
        if include_response_format:
            gen_cfg["responseMimeType"] = "application/json"
        if max_tokens:
            gen_cfg["maxOutputTokens"] = max_tokens
        payload_obj: Dict[str, Any] = {"contents": contents}
        if prompt_sys:
            payload_obj["systemInstruction"] = {"parts": [{"text": prompt_sys}]}
        if gen_cfg:
            payload_obj["generationConfig"] = gen_cfg
        body = json.dumps(payload_obj, ensure_ascii=False).encode("utf-8")
        return (
            urllib.request.Request(
                url,
                data=body,
                headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
                method="POST",
            ),
            "google_native",
        )

    if _is_native_anthropic(prov, raw_base):
        if not raw_base:
            url = f"{DEFAULT_ANTHROPIC_API_BASE}/messages"
        elif raw_base.endswith("/messages"):
            url = raw_base
        elif raw_base.endswith("/v1"):
            url = f"{raw_base}/messages"
        else:
            url = f"{raw_base}/v1/messages"
        prompt_sys, conv = _extract_system_and_conversation(messages)
        anth_messages: list[Dict[str, Any]] = []
        for role, content in conv:
            a_role = "assistant" if role == "assistant" else "user"
            a_content = _to_anthropic_content(content)
            if anth_messages and anth_messages[-1]["role"] == a_role:
                anth_messages[-1]["content"] = _merge_anthropic_content(anth_messages[-1]["content"], a_content)
            else:
                anth_messages.append({"role": a_role, "content": a_content})
        if not anth_messages:
            anth_messages = [{"role": "user", "content": ""}]
        elif anth_messages[0]["role"] != "user":
            anth_messages.insert(0, {"role": "user", "content": "请继续。"})
        system_text = prompt_sys
        if include_response_format:
            json_hint = "严格只输出合法 JSON 对象。"
            if json_hint not in system_text:
                system_text = f"{system_text}\n{json_hint}" if system_text else json_hint
        payload_obj = {
            "model": model,
            "max_tokens": max_tokens or 16384,
            "messages": anth_messages,
        }
        if include_temperature:
            payload_obj["temperature"] = temperature
        if system_text:
            payload_obj["system"] = system_text
        body = json.dumps(payload_obj, ensure_ascii=False).encode("utf-8")
        return (
            urllib.request.Request(
                url,
                data=body,
                headers={
                    "x-api-key": api_key,
                    "anthropic-version": "2023-06-01",
                    "Content-Type": "application/json",
                },
                method="POST",
            ),
            "anthropic_native",
        )

    base = raw_base or default_api_base_for_provider(prov) or DEFAULT_OPENAI_API_BASE
    base = base.rstrip("/")
    url = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
    req_payload: Dict[str, Any] = {
        "model": model,
        "messages": list(messages),
    }
    if reasoning_effort:
        req_payload["reasoning_effort"] = reasoning_effort
    if include_temperature:
        req_payload["temperature"] = temperature
    if max_tokens:
        if use_max_completion_tokens:
            req_payload["max_completion_tokens"] = max_tokens
        else:
            req_payload["max_tokens"] = max_tokens
    if include_response_format:
        req_payload["response_format"] = {"type": "json_object"}
    if stream:
        req_payload["stream"] = True
        if include_stream_options and stream_options_supported(prov, base, model):
            req_payload["stream_options"] = {"include_usage": True}
    body = json.dumps(req_payload, ensure_ascii=False).encode("utf-8")
    return (
        urllib.request.Request(
            url,
            data=body,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            method="POST",
        ),
        "openai_compat",
    )


def build_llm_http_request(
    *,
    provider: str,
    model: str,
    api_key: str,
    prompt_sys: str,
    prompt_user: str,
    api_base: str = "",
    include_response_format: bool = True,
    include_temperature: bool = True,
    reasoning_effort: Optional[str] = None,
    temperature: float = 0.2,
    max_tokens: Optional[int] = None,
    use_max_completion_tokens: bool = False,
    stream: bool = False,
    include_stream_options: bool = True,
) -> Tuple[urllib.request.Request, str]:
    return build_messages_http_request(
        provider=provider,
        model=model,
        api_key=api_key,
        messages=[
            {"role": "system", "content": prompt_sys},
            {"role": "user", "content": prompt_user},
        ],
        api_base=api_base,
        include_response_format=include_response_format,
        include_temperature=include_temperature,
        reasoning_effort=reasoning_effort,
        temperature=temperature,
        max_tokens=max_tokens,
        use_max_completion_tokens=use_max_completion_tokens,
        stream=stream,
        include_stream_options=include_stream_options,
    )


def extract_llm_content(raw: Dict[str, Any], protocol: str) -> str:
    if protocol == "google_native":
        cands = raw.get("candidates") or []
        cand = cands[0] if cands and isinstance(cands[0], dict) else {}
        parts = (cand.get("content") or {}).get("parts") or []
        return "".join(
            str(p.get("text", ""))
            for p in parts
            if isinstance(p, dict) and p.get("thought") is not True
        )
    if protocol == "anthropic_native":
        blocks = raw.get("content") or []
        return "".join(str(b.get("text", "")) for b in blocks if isinstance(b, dict) and b.get("type") == "text")
    choices = raw.get("choices") or []
    choice = choices[0] if choices and isinstance(choices[0], dict) else {}
    msg = choice.get("message") or {}
    content = msg.get("content")
    return "" if content is None else str(content)


def extract_llm_reasoning_length(raw: Dict[str, Any], protocol: str) -> int:
    if protocol == "google_native":
        cands = raw.get("candidates") or []
        cand = cands[0] if cands and isinstance(cands[0], dict) else {}
        parts = (cand.get("content") or {}).get("parts") or []
        return sum(
            len(str(p.get("text", "")))
            for p in parts
            if isinstance(p, dict) and p.get("thought") is True
        )
    if protocol == "anthropic_native":
        blocks = raw.get("content") or []
        return sum(
            len(str(b.get("thinking") or b.get("text") or ""))
            for b in blocks
            if isinstance(b, dict) and b.get("type") == "thinking"
        )
    choices = raw.get("choices") or []
    choice = choices[0] if choices and isinstance(choices[0], dict) else {}
    msg = choice.get("message") or {}
    return len(str(msg.get("reasoning_content") or msg.get("reasoning") or ""))


def extract_llm_finish_reason(raw: Dict[str, Any], protocol: str) -> Optional[str]:
    if protocol == "google_native":
        cands = raw.get("candidates") or []
        cand = cands[0] if cands and isinstance(cands[0], dict) else None
        return cand.get("finishReason") if isinstance(cand, dict) else None
    if protocol == "anthropic_native":
        return raw.get("stop_reason")
    choices = raw.get("choices") or []
    choice = choices[0] if choices and isinstance(choices[0], dict) else None
    return choice.get("finish_reason") if isinstance(choice, dict) else None


def is_truncated_finish_reason(finish_reason: Any) -> bool:
    return str(finish_reason or "").strip().lower() in {"length", "max_tokens"}


def normalize_llm_response_to_choices(raw: Dict[str, Any], protocol: str) -> Dict[str, Any]:
    """Normalize Google/Anthropic native JSON responses into OpenAI ``choices`` shape."""
    if protocol == "openai_compat":
        return raw
    content = extract_llm_content(raw, protocol)
    raw_finish = extract_llm_finish_reason(raw, protocol)
    if is_truncated_finish_reason(raw_finish):
        finish_reason = "length"
    elif raw_finish is None or str(raw_finish).strip().lower() in ("stop", "end_turn"):
        finish_reason = "stop"
    else:
        finish_reason = str(raw_finish).strip().lower()
    choice: Dict[str, Any] = {
        "message": {"content": content},
        "finish_reason": finish_reason,
    }
    reasoning_len = extract_llm_reasoning_length(raw, protocol)
    if reasoning_len:
        choice["reasoning_len"] = reasoning_len
    out: Dict[str, Any] = {"choices": [choice]}
    if raw.get("model") or raw.get("modelVersion"):
        out["model"] = str(raw.get("model") or raw.get("modelVersion"))
    if isinstance(raw.get("usage"), dict):
        out["usage"] = raw["usage"]
    elif isinstance(raw.get("usageMetadata"), dict):
        out["usageMetadata"] = raw["usageMetadata"]
    return out


def _parse_complete_json_object(raw_text: str) -> Dict[str, Any]:
    """Parse a complete top-level JSON object (optional outer code fence), never an inner fragment."""
    text = (raw_text or "").strip()
    if not text:
        raise ValueError("返回内容为空")
    candidates = [text]
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 2 and lines[-1].strip().startswith("```"):
            inner = "\n".join(lines[1:-1]).strip()
            if inner:
                candidates.append(inner)
    for candidate in candidates:
        for strict_mode in (True, False):
            try:
                parsed = json.loads(candidate, strict=strict_mode)
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                continue
    raise ValueError("输出被截断且无法作为完整 JSON 对象解析")


class ModelJsonError(ValueError):
    def __init__(self, content, finish_reason):
        super().__init__("模型输出无法解析为 JSON")
        self.content = content[:4000]
        self.finish_reason = finish_reason


class HttpLlmClient:
    """Stateless structured-JSON HTTP LLM client shared by L1, L2 QA/verifier, and L3 execution."""

    def __init__(
        self,
        *,
        provider: str = "openai",
        model: str = "gpt-4o-mini",
        api_base: Optional[str] = None,
        api_key_env: str = "OPENAI_API_KEY",
        api_key: Optional[str] = None,
        max_retries: int = 0,
        backoff_base_sec: float = 2.0,
        reasoning_effort: Optional[str] = None,
    ) -> None:
        self.provider = normalize_http_provider(provider)
        self.model = model
        self.reasoning_effort = reasoning_effort
        self.raw_api_base = (api_base or "").strip().rstrip("/")
        default_base = default_api_base_for_provider(self.provider) or DEFAULT_OPENAI_API_BASE
        self.api_base = (self.raw_api_base or default_base).rstrip("/")
        self.api_key_env = (api_key_env or "").strip() or default_api_key_env_for_provider(self.provider)
        self._inline_api_key = (api_key or "").strip()
        self.max_retries = min(max(0, int(max_retries)), MAX_HTTP_RETRIES)
        self.backoff_base_sec = max(0.0, float(backoff_base_sec))
        self.last_error: Optional[Dict[str, Any]] = None

    def _record_error(
        self,
        exc: BaseException,
        *,
        attempts: int,
        timeout_sec: float,
        status: Optional[int] = None,
        detail: str = "",
    ) -> None:
        """Remember the last transport failure (never includes credentials)."""
        if isinstance(exc, TimeoutError):
            reason = "timeout"
        elif isinstance(exc, urllib.error.HTTPError):
            reason = "http_error"
        elif isinstance(exc, urllib.error.URLError):
            reason = "timeout" if isinstance(exc.reason, TimeoutError) else "transport"
        elif isinstance(exc, OSError):
            reason = "transport"
        else:
            reason = type(exc).__name__
        entry: Dict[str, Any] = {
            "reason": reason,
            "attempts": int(attempts),
            "timeout_sec": float(timeout_sec),
            "provider": self.provider,
            "model": self.model,
            "error": str(exc)[:240],
        }
        if status is not None:
            entry["status"] = int(status)
        if detail:
            entry["upstream_message"] = _preserve_error_tail(detail)[:500]
        self.last_error = entry

    def resolve_api_key(self) -> str:
        return resolve_provider_api_key(
            self.provider,
            api_key=self._inline_api_key,
            api_key_env=self.api_key_env,
            api_base=self.raw_api_base or self.api_base,
        )

    def build_request(
        self,
        api_key: str,
        prompt_sys: str,
        prompt_user: str,
        *,
        include_response_format: bool = True,
        include_temperature: bool = True,
        include_reasoning: bool = True,
        temperature: float = 0.2,
        max_tokens: Optional[int] = None,
        use_max_completion_tokens: bool = False,
        stream: bool = False,
        include_stream_options: bool = True,
    ) -> Tuple[urllib.request.Request, str]:
        return build_llm_http_request(
            provider=self.provider,
            model=self.model,
            api_key=api_key,
            prompt_sys=prompt_sys,
            prompt_user=prompt_user,
            api_base=self.raw_api_base or (self.api_base if self.provider == "magpie" else ""),
            include_response_format=include_response_format,
            include_temperature=include_temperature,
            reasoning_effort=self.reasoning_effort if include_reasoning else None,
            temperature=temperature,
            max_tokens=max_tokens,
            use_max_completion_tokens=use_max_completion_tokens,
            stream=stream,
            include_stream_options=include_stream_options,
        )

    def extract_content(self, raw: Dict[str, Any], protocol: str) -> str:
        return extract_llm_content(raw, protocol)

    def call_json(
        self,
        prompt_sys: str,
        prompt_user: str,
        *,
        timeout_sec: float = 90.0,
        temperature: float = 0.2,
        max_tokens: Optional[int] = None,
        max_attempts: int = 1,
        stream: bool = False,
    ) -> Tuple[Dict[str, Any], int, int, float]:
        """Call the model and return ``(parsed_json, prompt_tokens, completion_tokens, cost)``.

        ``timeout_sec`` is clamped by :func:`clamp_http_timeout` and ``max_attempts`` is
        capped at ``MAX_HTTP_RETRIES + 1`` so retry amplification can never stack with the
        caller's own retry loop.
        """
        self.last_error = None
        bounded_timeout = clamp_http_timeout(timeout_sec)
        try:
            bounded_attempts = int(max_attempts)
        except (TypeError, ValueError):
            bounded_attempts = 1
        bounded_attempts = max(1, min(bounded_attempts, MAX_HTTP_RETRIES + 1))
        api_key = self.resolve_api_key()
        if not api_key:
            raise ValueError(f"未配置 API 密钥（环境变量 {self.api_key_env} 为空）。")
        caps = get_endpoint_param_caps(self.provider, self.api_base, self.model)
        include_rf = not bool(caps.get("no_response_format"))
        include_temp = not bool(caps.get("no_temperature"))
        include_reasoning = bool(self.reasoning_effort) and not bool(caps.get("no_reasoning_effort"))
        include_stream = bool(stream) and not bool(caps.get("no_stream"))
        include_stream_options = bool(include_stream) and not bool(caps.get("no_stream_options"))
        use_max_completion_tokens = bool(caps.get("use_max_completion_tokens"))
        effective_max_tokens = max_tokens
        try:
            if effective_max_tokens is not None and int(effective_max_tokens) <= 0:
                effective_max_tokens = None
        except (TypeError, ValueError):
            effective_max_tokens = None
        if caps.get("no_max_tokens"):
            effective_max_tokens = None
        elif effective_max_tokens is not None and caps.get("max_tokens_cap") is not None:
            try:
                cached_cap = int(caps["max_tokens_cap"])
            except (TypeError, ValueError):
                cached_cap = 0
            if cached_cap > 0 and cached_cap < effective_max_tokens:
                effective_max_tokens = cached_cap
        rebuilds = 0
        attempt = 0
        while True:
            req, protocol = self.build_request(
                api_key,
                prompt_sys,
                prompt_user,
                include_response_format=include_rf,
                include_temperature=include_temp,
                include_reasoning=include_reasoning,
                temperature=temperature,
                max_tokens=effective_max_tokens,
                use_max_completion_tokens=use_max_completion_tokens,
                stream=(include_stream and self.provider not in ("google", "anthropic")),
                include_stream_options=include_stream_options,
            )
            use_local_sem = is_loopback_url(req.full_url)
            try:
                guard = (
                    gateway_slot(lambda: get_local_gateway_semaphore(req.full_url), bounded_timeout)
                    if use_local_sem
                    else nullcontext()
                )
                with guard:
                    with open_http_request(req, timeout=bounded_timeout) as resp:
                        if include_stream and protocol == "openai_compat":
                            raw = _read_sse_or_json_dict(resp, bounded_timeout)
                        else:
                            raw = json.loads(read_body(resp, bounded_timeout).decode("utf-8"))
                content = self.extract_content(raw, protocol)
                finish_reason = extract_llm_finish_reason(raw, protocol)
                try:
                    if is_truncated_finish_reason(finish_reason):
                        parsed = _parse_complete_json_object(content)
                    else:
                        parsed = extract_json_object(content)
                except ValueError as exc:
                    raise ModelJsonError(content, finish_reason) from exc
                pt, ct, cost = extract_usage_and_cost(
                    raw,
                    protocol,
                    self.model,
                    provider=self.provider,
                    api_base=self.api_base,
                    request_text=f"{prompt_sys}\n{prompt_user}",
                )
                return parsed, pt, ct, cost
            except urllib.error.HTTPError as exc:
                detail = ""
                try:
                    detail = read_body(exc, 5, 65536).decode("utf-8", errors="replace")[:8192]
                except Exception:
                    pass
                if detail:
                    try:
                        setattr(exc, "_se_upstream_detail", detail)
                    except Exception:
                        pass
                try:
                    exc.close()
                except Exception:
                    pass
                low = detail.lower()
                rebuilt = False
                cap_updates: Dict[str, Any] = {}
                if exc.code == 400 and protocol == "openai_compat" and rebuilds < MAX_PARAM_REBUILDS:
                    mentions_temp = "temperature" in low
                    mentions_effort = "reasoning_effort" in low or ("reasoning" in low and "effort" in low)
                    mentions_max_completion = "max_completion_tokens" in low
                    mentions_max = "max_tokens" in low or mentions_max_completion or "max_output_tokens" in low
                    mentions_rf = any(k in low for k in ("response_format", "json_object", "structured"))
                    mentions_stream_options = any(
                        k in low
                        for k in ("stream_options", "streamoptions", "stream options", "include_usage", "include usage")
                    )
                    mentions_stream = "stream" in low
                    if mentions_max_completion and effective_max_tokens and not use_max_completion_tokens:
                        use_max_completion_tokens = True
                        cap_updates["use_max_completion_tokens"] = True
                        rebuilt = True
                    elif mentions_max and effective_max_tokens:
                        parsed_limit = parse_max_tokens_limit_from_error(detail)
                        if parsed_limit is not None and parsed_limit < effective_max_tokens:
                            effective_max_tokens = parsed_limit
                            cap_updates["max_tokens_cap"] = parsed_limit
                            rebuilt = True
                        else:
                            # 400 指明 max_tokens/max_output_tokens 但无可解析上限：移除该字段重建
                            effective_max_tokens = None
                            cap_updates["no_max_tokens"] = True
                            rebuilt = True
                    if include_reasoning and mentions_effort:
                        include_reasoning = False
                        cap_updates["no_reasoning_effort"] = True
                        rebuilt = True
                    if include_temp and mentions_temp:
                        include_temp = False
                        cap_updates["no_temperature"] = True
                        rebuilt = True
                    if include_rf and mentions_rf:
                        include_rf = False
                        cap_updates["no_response_format"] = True
                        rebuilt = True
                    if include_stream_options and mentions_stream_options:
                        include_stream_options = False
                        cap_updates["no_stream_options"] = True
                        mark_stream_options_unsupported(self.provider, self.api_base, self.model)
                        rebuilt = True
                    if include_stream and mentions_stream and not mentions_stream_options:
                        include_stream = False
                        cap_updates["no_stream"] = True
                        rebuilt = True
                elif exc.code == 400 and protocol == "google_native" and rebuilds < MAX_PARAM_REBUILDS:
                    if include_temp and "temperature" in low:
                        include_temp = False
                        cap_updates["no_temperature"] = True
                        rebuilt = True
                    if include_rf and any(k in low for k in ("responsemimetype", "response_mime_type", "json")):
                        include_rf = False
                        cap_updates["no_response_format"] = True
                        rebuilt = True
                    if effective_max_tokens and any(
                        k in low for k in ("maxoutputtokens", "max_output_tokens", "max_tokens")
                    ):
                        parsed_limit = parse_max_tokens_limit_from_error(detail)
                        if parsed_limit is not None and parsed_limit < effective_max_tokens:
                            effective_max_tokens = parsed_limit
                            cap_updates["max_tokens_cap"] = parsed_limit
                        else:
                            effective_max_tokens = None
                            cap_updates["no_max_tokens"] = True
                        rebuilt = True
                elif exc.code == 400 and protocol == "anthropic_native" and rebuilds < MAX_PARAM_REBUILDS:
                    if include_temp and "temperature" in low:
                        include_temp = False
                        cap_updates["no_temperature"] = True
                        rebuilt = True
                    if "max_tokens" in low:
                        base_limit = effective_max_tokens or 16384
                        parsed_limit = parse_max_tokens_limit_from_error(detail)
                        if parsed_limit is not None and parsed_limit < base_limit:
                            effective_max_tokens = parsed_limit
                            cap_updates["max_tokens_cap"] = parsed_limit
                            rebuilt = True
                if cap_updates:
                    update_endpoint_param_caps(self.provider, self.api_base, self.model, **cap_updates)
                if rebuilt:
                    rebuilds += 1
                    continue
                if is_retryable_http_error(exc) and attempt + 1 < bounded_attempts:
                    logger.warning(
                        "LLM HTTP %s (attempt %s/%s, timeout=%ss, model=%s)，准备重试",
                        exc.code,
                        attempt + 1,
                        bounded_attempts,
                        bounded_timeout,
                        self.model,
                    )
                    time.sleep(compute_retry_delay(attempt, exc, base_sec=self.backoff_base_sec, max_sec=30.0))
                    attempt += 1
                    continue
                self._record_error(
                    exc,
                    attempts=attempt + 1,
                    timeout_sec=bounded_timeout,
                    status=exc.code,
                    detail=detail,
                )
                raise
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                if is_retryable_http_error(exc) and attempt + 1 < bounded_attempts:
                    logger.warning(
                        "LLM 传输失败 %s (attempt %s/%s, timeout=%ss, model=%s)，准备重试",
                        type(exc).__name__,
                        attempt + 1,
                        bounded_attempts,
                        bounded_timeout,
                        self.model,
                    )
                    time.sleep(compute_retry_delay(attempt, exc, base_sec=self.backoff_base_sec, max_sec=30.0))
                    attempt += 1
                    continue
                self._record_error(exc, attempts=attempt + 1, timeout_sec=bounded_timeout)
                raise
        raise ValueError("模型网关未返回有效响应。")

    def ping(self, *, timeout_sec: float = 35.0) -> Dict[str, Any]:
        """Single-shot, bounded connection test (never retried, never > 60s)."""
        started = time.perf_counter()
        api_key = self.resolve_api_key()
        if not api_key:
            return {
                "ok": False,
                "mode": "api",
                "provider": self.provider,
                "model": self.model,
                "latency_sec": round(time.perf_counter() - started, 4),
                "reply": "",
                "error_message": f"未配置 API 密钥（环境变量 {self.api_key_env} 为空），请在模型配置中填入密钥或切换本地 CLI / Mock。",
            }
        try:
            parsed, _, _, _ = self.call_json(
                '你是连接测试助手。严格只输出 JSON：{"ping":"ok"}。',
                '{"ping":"hello"}',
                timeout_sec=clamp_http_timeout(timeout_sec, default=35.0, maximum=60.0),
                max_attempts=1,
            )
            return {
                "ok": True,
                "mode": "api",
                "provider": self.provider,
                "model": self.model,
                "latency_sec": round(time.perf_counter() - started, 4),
                "reply": json.dumps(parsed, ensure_ascii=False)[:120],
                "error_message": "",
            }
        except urllib.error.HTTPError as exc:
            full_detail = str(getattr(exc, "_se_upstream_detail", "") or "")[:8192]
            if not full_detail:
                try:
                    full_detail = read_body(exc, 5, 65536).decode("utf-8", errors="replace")[:8192]
                except Exception:
                    pass
            return {
                "ok": False,
                "mode": "api",
                "provider": self.provider,
                "model": self.model,
                "latency_sec": round(time.perf_counter() - started, 4),
                "reply": "",
                "error_message": f"HTTP {exc.code}: {_preserve_error_tail(full_detail) or exc.reason}",
                "upstream_status": int(exc.code),
                "error_detail": full_detail,
            }
        except Exception as exc:
            return {
                "ok": False,
                "mode": "api",
                "provider": self.provider,
                "model": self.model,
                "latency_sec": round(time.perf_counter() - started, 4),
                "reply": "",
                "error_message": str(exc),
            }
