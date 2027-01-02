"""统一视觉风格契约（visual_style_contract/v1，Item 46 Phase 1A 单一事实源）。

本模块只做确定性、0-Token 的编译与派生：
- 从 L1 ``art_requirements.global_constraints`` 提取 ``palette_tokens`` /
  ``render_mode`` / 布局与动效约束，按通用题材特征补全中性默认值；
- 用 WCAG 相对亮度公式校验/校准色板对比度（不依赖任何 LLM 或外部库）；
- 确定性编译 ``compile_visual_style_contract``，并生成 HTML 主题变量
  ``render_theme_tokens_css`` 与 Godot 主题常量 ``render_godot_theme_tokens_gd``；
- 为上下文打包提供 ``compact_visual_style_contract`` 与
  ``summarize_art_global_constraints``（有界压缩，防止上下文膨胀）。

全部默认值均为中性低饱和色板/通用 2D 规范，不含任何单项目硬编码。
"""

from __future__ import annotations

import copy
import json
import math
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .limits import (
    ART_GLOBAL_CONSTRAINTS_SUMMARY_CHARS,
    ART_GLOBAL_CONSTRAINTS_VALUE_CHARS,
    VISUAL_CONTRAST_LARGE_TEXT_MIN_PERMILLE,
    VISUAL_CONTRAST_NORMAL_TEXT_MIN_PERMILLE,
    VISUAL_CONTRAST_UI_CONTROL_MIN_PERMILLE,
    VISUAL_CONTRACT_CONTEXT_CHARS,
    VISUAL_PALETTE_ADJUST_ITERATIONS,
    VISUAL_THEME_RATIONALE_CHARS,
    clip_head_tail,
)
from .schemas import (
    RENDER_MODES,
    VISUAL_DEFAULT_ASSET_ROLE_RULES,
    VISUAL_DEFAULT_CONTRAST_BASELINE,
    VISUAL_DEFAULT_LAYER_Z_ORDER,
    VISUAL_DEFAULT_LAYOUT_SPEC,
    VISUAL_DEFAULT_MOTION_FEEDBACK,
    VISUAL_DEFAULT_PALETTE_TOKENS,
    VISUAL_DEFAULT_TYPOGRAPHY,
    VISUAL_PALETTE_TOKEN_KEYS,
    VISUAL_STYLE_CONTRACT_SCHEMA_VERSION,
    VisualStyleContract,
)

_HEX_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")

_RENDER_MODE_RATIONALE = {
    "procedural_vector": (
        "抽象/几何/仪表/街机/极简题材以高质量程序化矢量渲染为主，"
        "只保留少量高完成度装饰矢量资产。"
    ),
    "raster_sprite": (
        "具象角色/场景/绘本/卡牌题材以透明底精灵与背景图为主，"
        "按角色图层与生命周期对齐绘制。"
    ),
    "hybrid": (
        "混合题材：Hero 角色/场景交给精灵图，HUD/网格/动效交给程序化矢量渲染。"
    ),
}

_PALETTE_KEY_SYNONYMS = {
    "page_bg": ("page_bg", "page_background", "primary_bg", "base_bg", "bg", "background"),
    "stage_bg": ("stage_bg", "stage_background", "canvas_bg", "board_bg", "playfield_bg"),
    "surface_card": ("surface_card", "card_bg", "surface", "panel_bg"),
    "surface_border": ("surface_border", "border", "border_color", "outline"),
    "ink_primary": (
        "ink_primary", "ink_structural", "text_primary", "primary_text",
        "fg", "foreground", "ink",
    ),
    "ink_muted": ("ink_muted", "text_muted", "secondary_text", "subtext", "muted"),
    "accent_primary": (
        "accent_primary", "accent", "accent_signal", "primary_accent",
    ),
    "accent_secondary": (
        "accent_secondary", "secondary_accent", "secondary", "tint",
    ),
    "accent_highlight": ("accent_highlight", "highlight", "glow"),
    "accent_danger": ("accent_danger", "danger", "alert_accent", "error_accent"),
    "grid_line": ("grid_line", "grid", "grid_color", "line_grid"),
}

_LIST_PALETTE_ORDER = (
    "page_bg", "ink_primary", "accent_primary", "accent_secondary",
    "accent_highlight", "accent_danger", "surface_card", "surface_border",
    "grid_line", "stage_bg", "ink_muted",
)


def normalize_hex_color(value: Any) -> Optional[str]:
    """Return upper-case ``#RRGGBB`` or None for invalid input."""
    text = str(value or "").strip()
    if not _HEX_RE.fullmatch(text):
        return None
    return text.upper()


def _hex_to_rgb(hex_color: str) -> Tuple[int, int, int]:
    text = normalize_hex_color(hex_color)
    if text is None:
        raise ValueError(f"非法十六进制颜色: {hex_color!r}")
    return int(text[1:3], 16), int(text[3:5], 16), int(text[5:7], 16)


def _rgb_to_hex(rgb: Sequence[float]) -> str:
    r, g, b = (max(0, min(255, int(round(float(v))))) for v in rgb[:3])
    return f"#{r:02X}{g:02X}{b:02X}"


def _linearize_channel(channel: float) -> float:
    c = channel / 255.0
    if c <= 0.03928:
        return c / 12.92
    return ((c + 0.055) / 1.055) ** 2.4


def wcag_relative_luminance(hex_color: str) -> float:
    """WCAG 2.x relative luminance for a #RRGGBB color."""
    r, g, b = _hex_to_rgb(hex_color)
    return (
        0.2126 * _linearize_channel(r)
        + 0.7152 * _linearize_channel(g)
        + 0.0722 * _linearize_channel(b)
    )


def wcag_contrast_ratio(hex_fg: str, hex_bg: str) -> float:
    """WCAG contrast ratio between two #RRGGBB colors (1.0 .. 21.0)."""
    lum_fg = wcag_relative_luminance(hex_fg)
    lum_bg = wcag_relative_luminance(hex_bg)
    lighter = max(lum_fg, lum_bg)
    darker = min(lum_fg, lum_bg)
    return (lighter + 0.05) / (darker + 0.05)


def _baseline_from_ratio_defaults(contrast_baseline: Any = None) -> Dict[str, float]:
    baseline = dict(VISUAL_DEFAULT_CONTRAST_BASELINE)
    if isinstance(contrast_baseline, dict):
        for key in baseline:
            try:
                value = float(contrast_baseline.get(key, baseline[key]))
            except (TypeError, ValueError):
                continue
            if math.isfinite(value) and value > 0:
                baseline[key] = value
    return baseline


def _required_contrast_pairs(baseline: Dict[str, float]) -> List[Tuple[str, str, float, str]]:
    normal = float(baseline["normal_text_min_ratio"])
    large = float(baseline["large_text_min_ratio"])
    ui = float(baseline["ui_control_min_ratio"])
    pairs: List[Tuple[str, str, float, str]] = []
    for bg_key in ("page_bg", "stage_bg", "surface_card"):
        pairs.append(("ink_primary", bg_key, normal, "normal_text"))
    pairs.append(("ink_muted", "page_bg", large, "muted_text"))
    pairs.append(("ink_muted", "surface_card", large, "muted_text"))
    for fg_key in ("accent_primary", "accent_danger"):
        for bg_key in ("page_bg", "stage_bg", "surface_card"):
            pairs.append((fg_key, bg_key, ui, "ui_control"))
    return pairs


def _blend_color(hex_color: str, target: Tuple[int, int, int], t: float) -> str:
    r, g, b = _hex_to_rgb(hex_color)
    return _rgb_to_hex(
        (
            r + (target[0] - r) * t,
            g + (target[1] - g) * t,
            b + (target[2] - b) * t,
        )
    )


def _calibrate_foreground(
    fg: str,
    pairs: Sequence[Tuple[str, str, float, str]],
    palette: Dict[str, str],
) -> Tuple[str, List[Dict[str, Any]]]:
    """Push foreground toward black/white until all required pairs pass."""
    adjustments: List[Dict[str, Any]] = []
    current = fg
    bg_lums = []
    for _fg_key, bg_key, _min_ratio, _kind in pairs:
        bg = palette.get(bg_key)
        if bg:
            bg_lums.append(wcag_relative_luminance(bg))
    target = (0, 0, 0) if (sum(bg_lums) / len(bg_lums) if bg_lums else 1.0) > 0.5 else (255, 255, 255)
    steps = int(VISUAL_PALETTE_ADJUST_ITERATIONS)
    for step in range(1, steps + 1):
        candidate = _blend_color(fg, target, step / float(steps))
        if all(
            wcag_contrast_ratio(candidate, palette[bg_key]) + 1e-6 >= min_ratio
            for _fg_key, bg_key, min_ratio, _kind in pairs
            if bg_key in palette
        ):
            adjustments.append(
                {
                    "from": fg,
                    "to": candidate,
                    "iterations": step,
                    "target": _rgb_to_hex(target),
                }
            )
            current = candidate
            break
    return current, adjustments


def validate_and_normalize_palette(
    palette_tokens: Any,
    contrast_baseline: Any = None,
) -> Dict[str, Any]:
    """Validate/normalize the 11 standard palette tokens and repair contrast.

    Returns a dict:
    - ``ok``: True when the *calibrated* palette is valid and meets baseline;
    - ``palette_tokens``: normalized upper-case ``#RRGGBB`` mapping for all 11 keys;
    - ``violations``: every detected schema / WCAG contrast violation (pre-fix);
    - ``adjustments``: deterministic contrast calibration actions applied;
    - ``auto_calibrated``: whether any token color was calibrated;
    - ``contrast_baseline``: effective numeric baseline.
    """
    baseline = _baseline_from_ratio_defaults(contrast_baseline)
    violations: List[Dict[str, Any]] = []
    palette: Dict[str, str] = dict(VISUAL_DEFAULT_PALETTE_TOKENS)

    if not isinstance(palette_tokens, dict):
        if palette_tokens is not None:
            violations.append(
                {
                    "code": "palette_not_mapping",
                    "message": "palette_tokens 必须是包含标准色板键的对象。",
                }
            )
        raw: Dict[str, Any] = {}
    else:
        raw = dict(palette_tokens)

    for key in VISUAL_PALETTE_TOKEN_KEYS:
        if key not in raw or str(raw.get(key) or "").strip() == "":
            if raw:
                violations.append(
                    {
                        "code": "missing_palette_token",
                        "token": key,
                        "message": f"palette_tokens 缺少标准色板键 {key}。",
                    }
                )
            palette[key] = str(VISUAL_DEFAULT_PALETTE_TOKENS[key]).upper()
            continue
        normalized = normalize_hex_color(raw.get(key))
        if normalized is None:
            violations.append(
                {
                    "code": "invalid_hex",
                    "token": key,
                    "value": str(raw.get(key)),
                    "message": f"palette_tokens.{key} 不是合法 #RRGGBB：{raw.get(key)!r}。",
                }
            )
            palette[key] = str(VISUAL_DEFAULT_PALETTE_TOKENS[key]).upper()
        else:
            palette[key] = normalized

    pairs = _required_contrast_pairs(baseline)
    for fg_key, bg_key, min_ratio, kind in pairs:
        ratio = wcag_contrast_ratio(palette[fg_key], palette[bg_key])
        if ratio + 1e-6 < min_ratio:
            violations.append(
                {
                    "code": "contrast_below_baseline",
                    "token": fg_key,
                    "pair": f"{fg_key}_on_{bg_key}",
                    "foreground": palette[fg_key],
                    "background": palette[bg_key],
                    "ratio": round(ratio, 4),
                    "min_ratio": min_ratio,
                    "kind": kind,
                    "message": (
                        f"palette_tokens.{fg_key} 与 {bg_key} 对比度仅 "
                        f"{ratio:.2f}:1，低于基线 {min_ratio:.2f}:1。"
                    ),
                }
            )

    adjustments: List[Dict[str, Any]] = []
    for fg_key in ("ink_primary", "ink_muted", "accent_primary", "accent_danger"):
        failing_pairs = [p for p in pairs if p[0] == fg_key]
        if not failing_pairs:
            continue
        if not any(
            wcag_contrast_ratio(palette[fg_key], palette[bg_key]) + 1e-6 < min_ratio
            for _fg, bg_key, min_ratio, _kind in failing_pairs
        ):
            continue
        new_color, token_adjustments = _calibrate_foreground(
            palette[fg_key], failing_pairs, palette
        )
        if new_color != palette[fg_key]:
            adjustments.append(
                {
                    "token": fg_key,
                    "from": palette[fg_key],
                    "to": new_color,
                    "steps": token_adjustments,
                }
            )
            palette[fg_key] = new_color

    final_ok = True
    for fg_key, bg_key, min_ratio, _kind in pairs:
        if wcag_contrast_ratio(palette[fg_key], palette[bg_key]) + 1e-6 < min_ratio:
            final_ok = False
    schema_ok = not any(
        v.get("code") in ("invalid_hex", "missing_palette_token", "palette_not_mapping")
        for v in violations
    )
    return {
        "ok": bool(schema_ok and final_ok),
        "palette_tokens": palette,
        "violations": violations,
        "adjustments": adjustments,
        "auto_calibrated": bool(adjustments),
        "contrast_baseline": baseline,
    }


def _extract_constraints(art_global_constraints: Any) -> Dict[str, Any]:
    if art_global_constraints is None:
        return {}
    if isinstance(art_global_constraints, dict):
        return art_global_constraints
    nested = getattr(art_global_constraints, "global_constraints", None)
    if isinstance(nested, dict):
        return nested
    return {}


def _palette_candidate(constraints: Dict[str, Any]) -> Any:
    for key in ("palette_tokens", "color_palette", "palette"):
        value = constraints.get(key)
        if isinstance(value, dict) and value:
            return value
        if isinstance(value, (list, tuple)) and value:
            return list(value)
    return None


def _normalize_palette_candidate(candidate: Any) -> Dict[str, Any]:
    if candidate is None:
        return {}
    if isinstance(candidate, dict):
        mapped: Dict[str, Any] = {}
        unassigned: List[Any] = []
        for raw_key, raw_value in candidate.items():
            key_norm = str(raw_key or "").strip().lower()
            matched = None
            for token, synonyms in _PALETTE_KEY_SYNONYMS.items():
                if key_norm == token or key_norm in synonyms:
                    matched = token
                    break
            if matched is None:
                for token, synonyms in _PALETTE_KEY_SYNONYMS.items():
                    if any(syn in key_norm for syn in synonyms if len(syn) > 2):
                        matched = token
                        break
            if matched and matched not in mapped:
                mapped[matched] = raw_value
            else:
                unassigned.append(raw_value)
        for token in _LIST_PALETTE_ORDER:
            if token not in mapped and unassigned:
                mapped[token] = unassigned.pop(0)
        return mapped
    if isinstance(candidate, (list, tuple)):
        mapped = {}
        for idx, token in enumerate(_LIST_PALETTE_ORDER):
            if idx < len(candidate):
                mapped[token] = candidate[idx]
        return mapped
    return {}


def _parse_resolution(raw: Any) -> Optional[List[int]]:
    if isinstance(raw, (list, tuple)) and len(raw) == 2:
        try:
            w, h = int(raw[0]), int(raw[1])
            if w > 0 and h > 0:
                return [w, h]
        except (TypeError, ValueError):
            return None
    if isinstance(raw, str):
        m = re.search(r"(\d{2,5})\s*[xX×]\s*(\d{2,5})", raw)
        if m:
            w, h = int(m.group(1)), int(m.group(2))
            if w > 0 and h > 0:
                return [w, h]
    return None


def _aspect_ratio_text(resolution: Sequence[int]) -> str:
    try:
        w, h = int(resolution[0]), int(resolution[1])
    except (TypeError, ValueError, IndexError):
        return "16:9"
    if w <= 0 or h <= 0:
        return "16:9"
    g = math.gcd(w, h)
    return f"{w // g}:{h // g}"


def compile_visual_style_contract(
    art_global_constraints: Any,
    gdd_summary: Any = None,
    engine: Any = None,
) -> Dict[str, Any]:
    """Compile the single visual style contract from L1 art constraints.

    Deterministic, 0-Token, backward compatible: missing/empty constraints yield
    a neutral high-contrast default contract with ``compiled_from_defaults=True``.
    ``engine`` is accepted for parity/future engine-specific defaults; it does
    not add single-project behavior.
    """
    del engine  # Engine-agnostic contract; kept in signature for callers.
    constraints = _extract_constraints(art_global_constraints)
    summary = gdd_summary if isinstance(gdd_summary, dict) else {}

    candidate = _palette_candidate(constraints)
    palette_input = _normalize_palette_candidate(candidate)
    baseline_input = constraints.get("contrast_baseline")
    normalized = validate_and_normalize_palette(
        palette_input if candidate is not None else {},
        baseline_input,
    )
    palette_tokens = dict(normalized["palette_tokens"])
    contrast_baseline = dict(normalized["contrast_baseline"])

    render_mode_raw = str(constraints.get("render_mode") or "").strip().lower()
    render_mode = render_mode_raw if render_mode_raw in RENDER_MODES else "procedural_vector"
    rationale = str(constraints.get("render_mode_rationale") or "").strip()
    if not rationale:
        rationale = _RENDER_MODE_RATIONALE[render_mode]

    layout = copy.deepcopy(VISUAL_DEFAULT_LAYOUT_SPEC)
    layout_overrides = constraints.get("layout_spec") if isinstance(constraints.get("layout_spec"), dict) else {}
    for key in (
        "stage_aspect_ratio",
        "chrome_mode",
        "forbid_raw_engine_tokens_in_visible_ui",
        "max_persistent_hud_elements",
    ):
        if key in layout_overrides:
            layout[key] = layout_overrides[key]
    if isinstance(layout_overrides.get("reference_resolution"), (list, tuple)):
        parsed = _parse_resolution(layout_overrides.get("reference_resolution"))
        if parsed:
            layout["reference_resolution"] = parsed
    if isinstance(layout_overrides.get("safe_zones"), dict):
        layout["safe_zones"] = copy.deepcopy(layout_overrides["safe_zones"])

    summary_resolution = _parse_resolution(
        summary.get("reference_resolution")
        or summary.get("min_supported_resolution")
        or constraints.get("reference_resolution")
        or constraints.get("min_supported_resolution")
    )
    if summary_resolution and "reference_resolution" not in layout_overrides:
        layout["reference_resolution"] = summary_resolution
    if (
        "stage_aspect_ratio" not in layout_overrides
        and not layout_overrides.get("reference_resolution")
    ):
        summary_ratio = str(
            summary.get("base_aspect_ratio")
            or constraints.get("base_aspect_ratio")
            or ""
        ).strip()
        if summary_ratio:
            layout["stage_aspect_ratio"] = summary_ratio
        elif summary_resolution:
            layout["stage_aspect_ratio"] = _aspect_ratio_text(layout["reference_resolution"])
    if not isinstance(layout.get("reference_resolution"), list) or len(layout["reference_resolution"]) != 2:
        layout["reference_resolution"] = list(VISUAL_DEFAULT_LAYOUT_SPEC["reference_resolution"])
    if not isinstance(layout.get("safe_zones"), dict):
        layout["safe_zones"] = copy.deepcopy(VISUAL_DEFAULT_LAYOUT_SPEC["safe_zones"])
    if not isinstance(layout.get("chrome_mode"), str) or not layout["chrome_mode"].strip():
        layout["chrome_mode"] = "minimal_integrated"
    layout["forbid_raw_engine_tokens_in_visible_ui"] = bool(
        layout.get("forbid_raw_engine_tokens_in_visible_ui", True)
    )
    try:
        layout["max_persistent_hud_elements"] = max(
            1, int(layout.get("max_persistent_hud_elements", 4))
        )
    except (TypeError, ValueError):
        layout["max_persistent_hud_elements"] = 4

    typography = copy.deepcopy(VISUAL_DEFAULT_TYPOGRAPHY)
    if isinstance(constraints.get("typography"), dict):
        for key in ("font_stack", "mono_stack"):
            if isinstance(constraints["typography"].get(key), str) and constraints["typography"][key].strip():
                typography[key] = constraints["typography"][key]
        for key in ("title_px", "hud_px", "caption_px"):
            try:
                val = int(constraints["typography"].get(key, typography[key]))
                if val > 0:
                    typography[key] = val
            except (TypeError, ValueError):
                continue

    layer_z_order = constraints.get("layer_z_order")
    if not isinstance(layer_z_order, list) or not all(isinstance(x, str) and x.strip() for x in layer_z_order):
        layer_z_order = list(VISUAL_DEFAULT_LAYER_Z_ORDER)

    asset_role_rules = copy.deepcopy(VISUAL_DEFAULT_ASSET_ROLE_RULES)
    if isinstance(constraints.get("asset_role_rules"), dict):
        for role, rule in constraints["asset_role_rules"].items():
            if not isinstance(role, str) or not isinstance(rule, dict):
                continue
            base = dict(asset_role_rules.get(role) or {})
            for key in ("layer", "fit", "lifecycle"):
                if isinstance(rule.get(key), str) and rule[key].strip():
                    base[key] = rule[key]
            if base and all(base.get(k) for k in ("layer", "fit", "lifecycle")):
                asset_role_rules[role] = base

    motion_feedback = copy.deepcopy(VISUAL_DEFAULT_MOTION_FEEDBACK)
    if isinstance(constraints.get("motion_feedback"), dict):
        overrides = constraints["motion_feedback"]
        for key in ("positive_ms", "negative_ms"):
            val = overrides.get(key)
            if (
                isinstance(val, (list, tuple))
                and len(val) == 2
                and all(isinstance(x, (int, float)) for x in val)
            ):
                motion_feedback[key] = [int(val[0]), int(val[1])]
        try:
            alpha = float(overrides.get("screen_flash_max_alpha", motion_feedback["screen_flash_max_alpha"]))
            if math.isfinite(alpha) and 0.0 <= alpha <= 1.0:
                motion_feedback["screen_flash_max_alpha"] = alpha
        except (TypeError, ValueError):
            pass

    recognized_inputs = any(
        key in constraints
        for key in (
            "palette_tokens", "color_palette", "palette", "render_mode",
            "layout_spec", "typography", "layer_z_order", "asset_role_rules",
            "motion_feedback", "contrast_baseline",
        )
    )
    payload: Dict[str, Any] = {
        "schema_version": VISUAL_STYLE_CONTRACT_SCHEMA_VERSION,
        "render_mode": render_mode,
        "render_mode_rationale": rationale,
        "palette_tokens": palette_tokens,
        "contrast_baseline": contrast_baseline,
        "layout_spec": layout,
        "typography": typography,
        "layer_z_order": layer_z_order,
        "asset_role_rules": asset_role_rules,
        "motion_feedback": motion_feedback,
        "compiled_from_defaults": not recognized_inputs,
    }
    if normalized["violations"] or normalized["adjustments"]:
        payload["contrast_audit"] = {
            "violations": copy.deepcopy(normalized["violations"]),
            "adjustments": copy.deepcopy(normalized["adjustments"]),
            "auto_calibrated": bool(normalized["auto_calibrated"]),
        }
    model = VisualStyleContract.model_validate(payload)
    return model.model_dump(mode="json", exclude_none=True)


def compact_visual_style_contract(
    contract: Any,
    max_chars: Optional[int] = None,
) -> Dict[str, Any]:
    """Return a bounded compact copy suitable for task contexts (< 2KB)."""
    if not isinstance(contract, dict):
        contract = compile_visual_style_contract(None)
    limit = int(max_chars) if max_chars is not None else int(VISUAL_CONTRACT_CONTEXT_CHARS)
    compact = copy.deepcopy(contract)
    compact.pop("contrast_audit", None)
    rationale = str(compact.get("render_mode_rationale") or "")
    compact["render_mode_rationale"] = clip_head_tail(
        rationale, int(VISUAL_THEME_RATIONALE_CHARS)
    )
    if len(json.dumps(compact, ensure_ascii=False, separators=(",", ":"))) <= limit:
        return compact
    # Still over budget: keep contract semantics but drop non-essential extras
    # in a deterministic order.
    for key in ("typography", "asset_role_rules", "motion_feedback"):
        compact.pop(key, None)
        if len(json.dumps(compact, ensure_ascii=False, separators=(",", ":"))) <= limit:
            break
    return compact


def summarize_art_global_constraints(
    art_global_constraints: Any,
    max_chars: Optional[int] = None,
) -> Dict[str, Any]:
    """Build a bounded, human-readable summary of art global constraints."""
    constraints = _extract_constraints(art_global_constraints)
    if not constraints:
        return {}
    limit = (
        int(max_chars)
        if max_chars is not None
        else int(ART_GLOBAL_CONSTRAINTS_SUMMARY_CHARS)
    )
    value_limit = int(ART_GLOBAL_CONSTRAINTS_VALUE_CHARS)
    priority_keys = (
        "visual_theme",
        "visual_direction",
        "feedback_language",
        "no_obstruction_rule",
        "screen_focus",
        "camera_framing",
        "render_mode",
    )
    ordered_keys = [k for k in priority_keys if k in constraints]
    ordered_keys.extend(
        sorted(k for k in constraints if k not in priority_keys and k not in (
            "palette_tokens", "color_palette", "palette", "contrast_baseline",
            "layout_spec", "typography", "layer_z_order", "asset_role_rules",
            "motion_feedback", "style_reference_images",
        ))
    )
    summary: Dict[str, Any] = {}
    for key in ordered_keys:
        value = constraints.get(key)
        if isinstance(value, str):
            text = " ".join(value.split())
            if not text:
                continue
            summary[key] = clip_head_tail(text, value_limit)
        elif isinstance(value, (list, tuple)):
            parts = [
                " ".join(str(item).split())
                for item in value[:6]
                if isinstance(item, (str, int, float)) and str(item).strip()
            ]
            if parts:
                summary[key] = clip_head_tail("；".join(parts), value_limit)
        elif isinstance(value, bool):
            summary[key] = value
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            summary[key] = value
        if len(json.dumps(summary, ensure_ascii=False, separators=(",", ":"))) > limit:
            summary.pop(key, None)
            if key in priority_keys:
                continue
            break
    return summary


def render_theme_tokens_css(contract: Any) -> str:
    """Deterministically render ``game/styles/theme_tokens.css``."""
    if not isinstance(contract, dict):
        contract = compile_visual_style_contract(contract)
    palette = contract.get("palette_tokens") if isinstance(contract.get("palette_tokens"), dict) else {}
    typography = contract.get("typography") if isinstance(contract.get("typography"), dict) else {}
    render_mode = str(contract.get("render_mode") or "procedural_vector")
    lines = [
        "/* Generated from visual_style_contract/v1 (deterministic 0-Token theme tokens). */",
        f"/* render_mode: {render_mode}; managed read-only platform theme file. */",
        ":root {",
    ]
    for key in VISUAL_PALETTE_TOKEN_KEYS:
        value = normalize_hex_color(palette.get(key)) or str(VISUAL_DEFAULT_PALETTE_TOKENS[key]).upper()
        css_name = key.replace("_", "-")
        lines.append(f"  --se-{css_name}: {value};")
    font_stack = str(typography.get("font_stack") or VISUAL_DEFAULT_TYPOGRAPHY["font_stack"])
    mono_stack = str(typography.get("mono_stack") or VISUAL_DEFAULT_TYPOGRAPHY["mono_stack"])
    lines.append(f"  --se-font-ui: {font_stack};")
    lines.append(f"  --se-font-mono: {mono_stack};")
    for key, default in (("title_px", 20), ("hud_px", 16), ("caption_px", 13)):
        try:
            px = int(typography.get(key, default))
        except (TypeError, ValueError):
            px = default
        lines.append(f"  --se-{key.replace('_', '-')}: {px}px;")
    lines.append("}")
    return "\n".join(lines) + "\n"


def render_godot_theme_tokens_gd(contract: Any) -> str:
    """Deterministically render ``game/resources/theme_tokens.gd`` constants."""
    if not isinstance(contract, dict):
        contract = compile_visual_style_contract(contract)
    palette = contract.get("palette_tokens") if isinstance(contract.get("palette_tokens"), dict) else {}
    render_mode = str(contract.get("render_mode") or "procedural_vector")
    lines = [
        "# Generated from visual_style_contract/v1 (deterministic 0-Token theme tokens).",
        "extends RefCounted",
        "class_name ThemeTokens",
        "",
        f'const SCHEMA_VERSION := "{VISUAL_STYLE_CONTRACT_SCHEMA_VERSION}"',
        f'const RENDER_MODE := "{render_mode}"',
        "",
    ]
    for key in VISUAL_PALETTE_TOKEN_KEYS:
        value = normalize_hex_color(palette.get(key)) or str(VISUAL_DEFAULT_PALETTE_TOKENS[key]).upper()
        const_name = f"COLOR_{key.upper()}"
        lines.append(f'const {const_name} := Color("{value}")')
    stage_bg = normalize_hex_color(palette.get("stage_bg")) or str(VISUAL_DEFAULT_PALETTE_TOKENS["stage_bg"]).upper()
    lines.append("")
    lines.append(f'const STAGE_BG := Color("{stage_bg}")')
    lines.append("const DEFAULT_CLEAR_COLOR := STAGE_BG")
    lines.append("")
    return "\n".join(lines)


__all__ = [
    "compact_visual_style_contract",
    "compile_visual_style_contract",
    "normalize_hex_color",
    "render_godot_theme_tokens_gd",
    "render_theme_tokens_css",
    "summarize_art_global_constraints",
    "validate_and_normalize_palette",
    "wcag_contrast_ratio",
    "wcag_relative_luminance",
]
