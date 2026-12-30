from __future__ import annotations

"""白板设计图：把 L1 当前讨论结果画成低保真 UI 线框与场景动线 SVG，给人类一眼看到「最后大概长什么样」。

特点：
- 纯确定性 Python 生成（0 Token、无生图依赖、mock 可用），每次随 session 内容实时刷新；
- 三张白板：
  1. concept：概念总览、四支柱定调、环形核心循环图、重点模块分层与工期标识；
  2. screen：16:9 游戏视口低保真 UI 线框原型、顶栏 HUD 指标、核心判定区、底部操作/对白栏与引线批注；
  3. flow：宏观单局循环、分区域场景泳道动线图、微型画面缩略图与胜负出口；
- 人类写下的想法与修改意见（session.human_notes）会作为便签画在全部三张图上，便于对照和继续修改；
- 所有面向人的标签均经 plain_language 清洗，不泄露内部系统代号。
"""

import html
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .plain_language import build_reader_payload, humanize_text, short_text

_FONT = "'Microsoft YaHei', 'PingFang SC', 'Noto Sans CJK SC', 'Segoe UI', sans-serif"
_INK = "#1f2328"
_SOFT_INK = "#5b6470"
_MUTED = "#8c939e"
_PAPER = "#f7f3e8"
_PAPER_2 = "#fffdf6"
_RED = "#b42318"
_BLUE = "#2f5d8a"
_GREEN = "#2f6b45"
_PURPLE = "#7b5a9a"
_AMBER = "#b45309"
_AMBER_BG = "#fff8e8"
_SLATE = "#1e293b"
_SLATE_2 = "#334155"
_LINE = "#c9c0ae"
_STICKY = ["#f7e3a1", "#cfe3f2", "#dbeacb", "#f3d2c4"]

_RAW_CODE_SCRUB_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:ST|EVT|IN)_[A-Z0-9][A-Za-z0-9_]*(?![A-Za-z0-9_])|\b(?:GDD|SYS|RGN|SCN)-[A-Za-z0-9_-]+\b"
)

_SCOPE_ZH: Dict[str, str] = {
    "micro_2d": "微型 2D",
    "indie_stylized_2d": "风格化独立 2D",
    "indie_light_25d": "轻 2.5D",
}

_MILESTONE_ZH: Dict[str, str] = {
    "vertical_slice_act1": "首章垂直切片",
    "vertical_slice": "垂直切片",
    "prototype": "核心原型",
    "full_mvp": "完整 MVP",
    "mvp": "MVP",
    "demo": "试玩 Demo",
}

_ONBOARDING_ZH: Dict[str, str] = {
    "first_5min": "首 5 分钟",
    "early": "前期",
    "mid": "中期",
    "climax": "高潮",
}

_FOCUS_META: Dict[str, Tuple[str, str, str, float]] = {
    "ANCHOR": ("★ 重点", _RED, "#fdf0ec", 1.0),
    "FLOW": ("常规", _BLUE, "#eef4fa", 0.68),
    "UTILITY": ("辅助", _SOFT_INK, "#f2f3f5", 0.44),
}


def _esc(value: Any) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def _units(text: str) -> float:
    total = 0.0
    for ch in str(text or ""):
        total += 2.0 if ord(ch) > 127 else 1.05
    return total


def _wrap(text: Any, max_units: float, max_lines: int = 4, ellipsis: str = "…") -> List[str]:
    """按显示宽度折行（中文约 2 单位），保留可读短句并准确追加省略号。"""
    raw = str(text if text is not None else "").replace("\r", "").strip()
    if not raw:
        return []
    safe_units = max(6.0, float(max_units))
    lines: List[str] = []
    cur = ""
    cur_w = 0.0
    for ch in raw:
        if ch == "\n":
            lines.append(cur.rstrip())
            cur = ""
            cur_w = 0.0
            if len(lines) >= max_lines:
                break
            continue
        w = 2.0 if ord(ch) > 127 else 1.05
        if cur_w + w > safe_units and cur:
            lines.append(cur.rstrip())
            cur = ch
            cur_w = w
            if len(lines) >= max_lines:
                break
        else:
            cur += ch
            cur_w += w
    if len(lines) < max_lines and cur.strip():
        lines.append(cur.rstrip())
    if not lines:
        lines = [raw[: max(1, int(safe_units / 2))]]
    normalized_raw = "".join(raw.split("\n")).strip()
    consumed = sum(len(line) for line in lines)
    if consumed < len(normalized_raw) and ellipsis and not lines[-1].endswith(ellipsis):
        last = lines[-1]
        while _units(last + ellipsis) > safe_units and len(last) > 1:
            last = last[:-1]
        lines[-1] = last.rstrip("，、：: ") + ellipsis
    return lines


def _human(text: Any, tokens: Optional[Dict[str, str]] = None, fallback: str = "") -> str:
    """将任意文本清洗为面向人类的中文短句，并兜底剥除残留内部代号。"""
    raw = str(text if text is not None else "").strip()
    if not raw:
        return fallback
    cleaned = humanize_text(raw, tokens=tokens)
    cleaned = _RAW_CODE_SCRUB_RE.sub("", cleaned)
    cleaned = re.sub(r"[「」『』]{2,}", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ·—-、，")
    return cleaned or fallback


def _shorten(text: str, n: int) -> str:
    t = str(text or "").strip()
    return t if len(t) <= n else t[: max(1, n - 1)] + "…"


def _text(
    x: float,
    y: float,
    content: Any,
    *,
    size: int = 16,
    color: str = _INK,
    weight: int = 400,
    anchor: str = "start",
    line_height: Optional[float] = None,
    max_units: Optional[float] = None,
    max_lines: int = 1,
    italic: bool = False,
) -> str:
    lines = _wrap(content, max_units, max_lines) if max_units else [str(content or "")]
    if not lines:
        lines = [""]
    lh = line_height or size * 1.42
    tspans = []
    for i, line in enumerate(lines):
        dy = "0" if i == 0 else f"{lh:.1f}"
        tspans.append(f'<tspan x="{x:.1f}" dy="{dy}">{_esc(line)}</tspan>')
    style = f"font-family:{_FONT};font-size:{size}px;font-weight:{weight};fill:{color}"
    if italic:
        style += ";font-style:italic"
    return f'<text x="{x:.1f}" y="{y:.1f}" text-anchor="{anchor}" style="{style}">{"".join(tspans)}</text>'


def _box(
    x: float,
    y: float,
    w: float,
    h: float,
    *,
    fill: str = _PAPER_2,
    stroke: str = _LINE,
    sw: float = 2.0,
    rx: float = 12,
    dash: Optional[str] = None,
    opacity: float = 1.0,
    stroke_opacity: float = 1.0,
) -> str:
    attrs = f' stroke-dasharray="{dash}"' if dash else ""
    sa = f' stroke-opacity="{stroke_opacity:.2f}"' if stroke_opacity < 1.0 else ""
    return (
        f'<rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h:.1f}" rx="{rx:.1f}" ry="{rx:.1f}" '
        f'fill="{fill}" fill-opacity="{opacity:.2f}" stroke="{stroke}" stroke-width="{sw:.1f}"{sa}{attrs}/>'
    )


def _pill(
    x: float,
    y: float,
    w: float,
    h: float,
    label: str,
    *,
    fill: str = _PAPER_2,
    stroke: str = _LINE,
    text_color: str = _INK,
    size: int = 12,
    weight: int = 700,
    sw: float = 1.3,
    dash: Optional[str] = None,
) -> str:
    ty = y + h / 2 + size * 0.36
    return (
        _box(x, y, w, h, fill=fill, stroke=stroke, sw=sw, rx=h / 2, dash=dash)
        + _text(x + w / 2, ty, label, size=size, color=text_color, weight=weight, anchor="middle")
    )


def _line(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    *,
    stroke: str = _INK,
    sw: float = 2.0,
    dash: Optional[str] = None,
    opacity: float = 1.0,
) -> str:
    d = f' stroke-dasharray="{dash}"' if dash else ""
    op = f' stroke-opacity="{opacity:.2f}"' if opacity < 1.0 else ""
    return (
        f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" '
        f'stroke="{stroke}" stroke-width="{sw:.1f}" stroke-linecap="round"{op}{d}/>'
    )


def _arrow(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    marker: str,
    *,
    stroke: str = _INK,
    sw: float = 2.2,
    dash: Optional[str] = None,
) -> str:
    d = f' stroke-dasharray="{dash}"' if dash else ""
    return (
        f'<path d="M {x1:.1f} {y1:.1f} L {x2:.1f} {y2:.1f}" fill="none" stroke="{stroke}" '
        f'stroke-width="{sw:.1f}" stroke-linecap="round" marker-end="url(#{marker})"{d}/>'
    )


def _curved_arrow(
    path_d: str,
    marker: str,
    *,
    stroke: str = _INK,
    sw: float = 2.1,
    dash: Optional[str] = None,
    opacity: float = 1.0,
) -> str:
    d = f' stroke-dasharray="{dash}"' if dash else ""
    op = f' stroke-opacity="{opacity:.2f}"' if opacity < 1.0 else ""
    return (
        f'<path d="{path_d}" fill="none" stroke="{stroke}" stroke-width="{sw:.1f}" '
        f'stroke-linecap="round" stroke-linejoin="round" marker-end="url(#{marker})"{op}{d}/>'
    )


def _dot_anchor(x: float, y: float, color: str = _RED) -> str:
    return (
        f'<circle cx="{x:.1f}" cy="{y:.1f}" r="5.5" fill="#fffdf6" stroke="{color}" stroke-width="2"/>'
        f'<circle cx="{x:.1f}" cy="{y:.1f}" r="2.6" fill="{color}"/>'
    )


def _sticky_note(
    x: float,
    y: float,
    w: float,
    h: float,
    title: str,
    text: Any,
    *,
    color: str = _STICKY[0],
    size: int = 14,
    max_lines: int = 3,
    stamp: str = "",
) -> str:
    parts = [
        '<g filter="url(#shadow)">',
        _box(x, y, w, h, fill=color, stroke="#b59b5c", sw=1.4, rx=5),
        f'<rect x="{x + w - 40:.1f}" y="{y - 7:.1f}" width="34" height="13" fill="#fff8dc" fill-opacity="0.88" stroke="#d9c896" stroke-width="0.8" rx="2"/>',
        _text(x + 14, y + 23, title, size=13, color="#6b4b1e", weight=800),
    ]
    if stamp:
        parts.append(_text(x + w - 12, y + 23, stamp, size=11, color="#8a6a2a", anchor="end", weight=600))
    usable_units = max(16.0, (w - 28) / (size * 0.56))
    lines = _wrap(text, usable_units, max_lines)
    if not lines:
        lines = ["（还没有写下补充）"]
    body_start_y = y + 44
    lh = size * 1.4
    for i, line in enumerate(lines):
        if body_start_y + i * lh > y + h - 8:
            break
        parts.append(_text(x + 14, body_start_y + i * lh, line, size=size, color="#41351f"))
    parts.append("</g>")
    return "".join(parts)


def _svg_doc(board_id: str, title: str, subtitle: str, width: int, height: int, body: str) -> str:
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" width="100%" '
        f'role="img" aria-label="{_esc(title)}" style="background:{_PAPER};display:block;border-radius:12px;">'
        f"<title>{_esc(title)}</title>"
        "<defs>"
        f'<marker id="arrow-{board_id}" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="6.5" markerHeight="6.5" orient="auto-start-reverse">'
        f'<path d="M 0 0 L 10 5 L 0 10 z" fill="{_INK}"/></marker>'
        f'<marker id="bluearrow-{board_id}" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="6.5" markerHeight="6.5" orient="auto-start-reverse">'
        f'<path d="M 0 0 L 10 5 L 0 10 z" fill="{_BLUE}"/></marker>'
        f'<marker id="greenarrow-{board_id}" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="6.5" markerHeight="6.5" orient="auto-start-reverse">'
        f'<path d="M 0 0 L 10 5 L 0 10 z" fill="{_GREEN}"/></marker>'
        f'<marker id="redarrow-{board_id}" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="6.5" markerHeight="6.5" orient="auto-start-reverse">'
        f'<path d="M 0 0 L 10 5 L 0 10 z" fill="{_RED}"/></marker>'
        f'<marker id="amberarrow-{board_id}" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="6.5" markerHeight="6.5" orient="auto-start-reverse">'
        f'<path d="M 0 0 L 10 5 L 0 10 z" fill="{_AMBER}"/></marker>'
        '<filter id="shadow" x="-10%" y="-10%" width="125%" height="135%">'
        '<feDropShadow dx="0" dy="3" stdDeviation="3" flood-color="#3b3320" flood-opacity="0.16"/></filter>'
        '<filter id="device-shadow" x="-6%" y="-6%" width="116%" height="118%">'
        '<feDropShadow dx="0" dy="8" stdDeviation="8" flood-color="#0f172a" flood-opacity="0.22"/></filter>'
        '<pattern id="dots" width="26" height="26" patternUnits="userSpaceOnUse">'
        '<circle cx="2" cy="2" r="1" fill="#d9d0be" opacity="0.75"/></pattern>'
        '<pattern id="grid-fine" width="32" height="32" patternUnits="userSpaceOnUse">'
        '<path d="M 32 0 L 0 0 0 32" fill="none" stroke="#cbd5e1" stroke-width="0.6" opacity="0.42"/></pattern>'
        f'<linearGradient id="sky-grad-{board_id}" x1="0" y1="0" x2="0" y2="1">'
        '<stop offset="0%" stop-color="#e8eff7"/>'
        '<stop offset="56%" stop-color="#f8f5ec"/>'
        '<stop offset="100%" stop-color="#ebe4d3"/>'
        "</linearGradient>"
        "</defs>"
        f'<rect x="0" y="0" width="{width}" height="{height}" fill="{_PAPER}"/>'
        f'<rect x="0" y="0" width="{width}" height="{height}" fill="url(#dots)"/>'
        f'<rect x="14" y="14" width="{width - 28}" height="{height - 28}" rx="16" fill="none" stroke="#d5ccb9" stroke-width="2" stroke-dasharray="10 8"/>'
        "<g>"
        + _text(36, 52, title, size=26, weight=800, color=_INK)
        + _text(36, 78, subtitle, size=13.5, color=_SOFT_INK)
        + f'<line x1="36" y1="92" x2="{width - 36}" y2="92" stroke="{_LINE}" stroke-width="1.5" stroke-dasharray="5 6"/>'
        + "</g>"
        + body
        + "</svg>"
    )


def _skel(session: Any) -> Any:
    step2 = getattr(session, "step2", None)
    if not step2:
        return None
    return getattr(step2, "frozen_skeleton", None) or getattr(step2, "current_skeleton", None)


def _pillar_states(session: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for st in getattr(session, "pillar_states", None) or []:
        p = getattr(st, "pillar", None)
        if p:
            out[str(p)] = st
    return out


def _pillar_info(st: Any, tokens: Dict[str, str]) -> Tuple[str, str, str]:
    """返回 (标题, 短说明, 状态标签)。"""
    if st is None:
        return "待定", "还没轮到这一维度，先在前面把方向定下来。", "待定"
    fusion = getattr(st, "fusion_check", None)
    locked_cards = getattr(st, "locked_cards", None) or []
    if locked_cards:
        title = " + ".join(str(getattr(c, "title", "") or "") for c in locked_cards[:2])
        pitch = getattr(fusion, "synthesized_pitch", "") if fusion else ""
        if not pitch:
            pitch = str(getattr(st, "locked_summary", "") or "")
        return _human(title, tokens, "已锁定"), _human(pitch, tokens, "这一维度已经定调，等待进入整体方案。"), "已定调"
    if fusion is not None:
        return (
            _human(getattr(fusion, "synthesized_title", ""), tokens, "融合定调预览"),
            _human(getattr(fusion, "synthesized_pitch", ""), tokens, "已生成融合方向，等待确认。"),
            "待确认",
        )
    cards = getattr(st, "tray_cards", None) or getattr(st, "cards", None) or []
    if cards:
        sample = "、".join(str(getattr(c, "title", "") or "") for c in cards[:3])
        return "正在选牌", _human("已抽到：" + sample, tokens), "选牌中"
    return "待抽牌", "等待人类挑出这一维度最想要的方向。", "待抽牌"


def _pitch(session: Any, skel: Any, tokens: Dict[str, str]) -> str:
    if skel is not None:
        p = str(getattr(getattr(skel, "root", None), "ten_sec_store_pitch", "") or "").strip()
        if p:
            return _human(p, tokens)
    for st in getattr(session, "pillar_states", None) or []:
        fusion = getattr(st, "fusion_check", None)
        if fusion and str(getattr(fusion, "synthesized_pitch", "") or "").strip():
            return _human(str(fusion.synthesized_pitch), tokens)
    boundary = getattr(session, "boundary", None)
    seed = str(getattr(boundary, "seed_idea", "") or "").strip() if boundary else ""
    if seed:
        return _human(short_text(seed, 140), tokens)
    return "还没有写下游戏想法。"


def _core_loop(session: Any, skel: Any, tokens: Dict[str, str]) -> str:
    if skel is not None:
        loop = str(getattr(skel, "core_loop_overview", "") or "").strip()
        if loop:
            return _human(loop, tokens)
    for st in getattr(session, "pillar_states", None) or []:
        fusion = getattr(st, "fusion_check", None)
        if fusion and str(getattr(fusion, "synthesized_pitch", "") or "").strip():
            return _human(str(fusion.synthesized_pitch), tokens)
    return "观察局势 → 做出关键选择 → 看到即时反馈 → 结算并重开。"


def _loop_steps(loop_text: str) -> List[str]:
    raw = _human(loop_text or "")
    chunks: List[str] = []
    for sep in ("→", "->", "；", "，", "\n"):
        if sep in raw:
            chunks = [c.strip(" 。；，") for c in raw.split(sep)]
            break
    if not chunks:
        chunks = [raw]
    chunks = [c for c in chunks if c]
    if not chunks:
        chunks = ["观察局势", "做出判断", "承担后果", "重开再战"]
    if len(chunks) > 5:
        chunks = chunks[:4] + ["→".join(chunks[4:])]
    return [_shorten(c, 18) for c in chunks]


def _four_loop_beats(loop_text: str) -> List[str]:
    """把核心循环规整为 4 拍闭环节点（01 → 02 → 03 → 04 ↺）。"""
    steps = _loop_steps(loop_text)
    if len(steps) == 4:
        return steps
    if len(steps) > 4:
        return [steps[0], steps[1], steps[2], _shorten(" / ".join(steps[3:]), 18)]
    defaults = ["观察局势", "做出判断", "看到反馈", "结算重来"]
    out = list(steps)
    while len(out) < 4:
        out.append(defaults[len(out)])
    return out


def _format_hours(hours: Any) -> str:
    if hours is None:
        return ""
    try:
        val = float(hours)
    except (TypeError, ValueError):
        return ""
    if val <= 0:
        return ""
    return f"{int(val)}" if abs(val - round(val)) < 1e-6 else f"{val:.1f}"


def _scope_zh(scope: Any) -> str:
    key = str(scope or "").strip()
    return _SCOPE_ZH.get(key, key)


def _milestone_zh(milestone: Any) -> str:
    key = str(milestone or "").strip()
    return _MILESTONE_ZH.get(key, _human(key))


def _onboarding_zh(phase: Any) -> str:
    key = str(phase or "").strip()
    return _ONBOARDING_ZH.get(key, "常规")


def _copy_sample(session: Any, tokens: Dict[str, str]) -> Dict[str, str]:
    """取 Step 3 已生成的文案（场景标题 / 第一句对白 / 界面提示）做首屏线框示例。"""
    specs: List[str] = []
    reduced = getattr(getattr(session, "step3", None), "reduced_requirements", None) or {}
    narr_items = (reduced.get("narrative") or {}).get("stage_deliverables") or []
    for item in narr_items:
        rid = str(item.get("req_id", ""))
        if rid.startswith("NAR-COPY-") and rid != "NAR-COPY-GUIDE":
            specs.append(str(item.get("deliverable_spec", "") or ""))
    if not specs:
        for wf in (getattr(getattr(session, "step3", None), "world_fills", None) or {}).values():
            for d in getattr(wf, "deliverables", None) or []:
                rid = str(getattr(d, "req_id", ""))
                if rid.startswith("NAR-COPY-") and rid != "NAR-COPY-GUIDE":
                    specs.append(str(getattr(d, "deliverable_spec", "") or ""))
    out = {"scene": "", "dialogue": "", "ui": "", "narration": ""}
    if not specs:
        return out
    spec = specs[0]
    lines = [ln.strip() for ln in spec.splitlines() if ln.strip()]
    mode = ""
    for ln in lines:
        if ln.startswith("【场景标题】"):
            out["scene"] = _human(ln.replace("【场景标题】", "").strip(), tokens)
            mode = ""
        elif ln.startswith("【开场简报／旁白】") or ln.startswith("【开场简报/旁白】"):
            out["narration"] = _human(ln.split("】", 1)[-1].strip(), tokens)
            mode = ""
        elif ln.startswith("【角色对白】"):
            mode = "dialogue"
        elif ln.startswith("【界面与提示文案】"):
            mode = "ui"
        elif ln.startswith("【"):
            mode = ""
        elif ln.startswith("- "):
            body = _human(ln[2:].strip(), tokens)
            if mode == "dialogue" and not out["dialogue"] and body:
                out["dialogue"] = body
            elif mode == "ui" and not out["ui"] and body:
                out["ui"] = body
    if not out["dialogue"] and out["narration"]:
        out["dialogue"] = out["narration"]
    return out


def _hud_metrics(skel: Any, tokens: Dict[str, str]) -> List[Dict[str, Any]]:
    """从骨架状态表提取最多 4 个干净的 HUD 指标原型（绝不输出 ST_* 原码）。"""
    palette = [
        ("♥", _RED, 0.72, "bar"),
        ("◆", _AMBER, 0.56, "counter"),
        ("⏱", _BLUE, 0.64, "bar"),
        ("▲", _PURPLE, 0.42, "bar"),
    ]
    metrics: List[Dict[str, Any]] = []
    registry = getattr(skel, "symbol_registry", None) if skel is not None else None
    raw_states = list(getattr(registry, "states", None) or []) if registry is not None else []
    for st in raw_states:
        if len(metrics) >= 4:
            break
        raw_meaning = str(getattr(st, "meaning", "") or "").strip()
        raw_id = str(getattr(st, "id", "") or "").strip()
        # 优先取人话释义；若释义为空则用 tokens 映射后的结果
        label = _human(raw_meaning or tokens.get(raw_id, "") or raw_id, tokens)
        label = re.split(r"[；;。，,：:（(]", label)[0].strip()
        label = label.replace("是否", "").replace("当前", "").replace("状态", "").strip()
        if not label or len(label) < 1:
            continue
        label = _shorten(label, 5)
        if any(m["label"] == label for m in metrics):
            continue
        if any(k in label for k in ("血", "命", "心", "体", "存", "护")):
            glyph, color, fill, kind = "♥", _RED, 0.76, "bar"
        elif any(k in label for k in ("时", "秒", "倒", "局", "回", "限")):
            glyph, color, fill, kind = "⏱", _BLUE, 0.62, "bar"
        elif any(k in label for k in ("警", "暴", "险", "危", "压", "热", "疑")):
            glyph, color, fill, kind = "▲", _AMBER, 0.48, "bar"
        elif any(k in label for k in ("金", "钱", "币", "分", "章", "数", "粮", "票", "证")):
            glyph, color, fill, kind = "●", _GREEN, 0.0, "counter"
        else:
            glyph, color, fill, kind = palette[len(metrics) % len(palette)]
        metrics.append({"label": label, "glyph": glyph, "color": color, "fill": fill, "kind": kind})
    if not metrics:
        metrics = [
            {"label": "状态", "glyph": "♥", "color": _RED, "fill": 0.74, "kind": "bar"},
            {"label": "资源", "glyph": "●", "color": _AMBER, "fill": 0.0, "kind": "counter"},
            {"label": "节奏", "glyph": "⏱", "color": _BLUE, "fill": 0.6, "kind": "bar"},
        ]
    return metrics


def _action_labels(session: Any, skel: Any, tokens: Dict[str, str]) -> List[Tuple[str, str]]:
    """提取底部操作按钮文案：[(keycap, label), ...]。"""
    labels: List[str] = []
    if skel is not None:
        systems = sorted(
            list(getattr(skel, "systems", None) or []),
            key=lambda s: (0 if getattr(s, "focus_tier", "") == "ANCHOR" else 1, getattr(s, "priority", "P2")),
        )
        for sys_node in systems[:3]:
            t = _human(getattr(sys_node, "title", ""), tokens)
            t = re.split(r"[·—/（(]", t)[0].strip()
            if t:
                labels.append(_shorten(t, 6))
    if not labels:
        gp = _pillar_states(session).get("gameplay")
        if gp is not None:
            head, _body, _tag = _pillar_info(gp, tokens)
            if head and head not in ("待定", "待抽牌", "正在选牌"):
                labels.append(_shorten(head.split("+")[0].strip(), 6))
    defaults = ["主操作", "辅助 / 升级", "查看提示"]
    while len(labels) < 3:
        labels.append(defaults[len(labels)])
    keys = ["Space", "E", "Tab"]
    return [(keys[i], labels[i]) for i in range(3)]


def _win_fail_excerpts(session: Any, tokens: Dict[str, str]) -> Tuple[str, str]:
    """从 Step 3 系统填充中提取人话胜负出口。"""
    win_txt = ""
    fail_txt = ""
    step3 = getattr(session, "step3", None)
    sys_fills = getattr(step3, "system_fills", None) or {}
    items = sys_fills.values() if isinstance(sys_fills, dict) else sys_fills
    for sf in items:
        if not win_txt:
            w = _human(getattr(sf, "win_exit", ""), tokens)
            if w:
                win_txt = short_text(w, 42)
        if not fail_txt:
            f = _human(getattr(sf, "fail_exit", ""), tokens)
            if f:
                fail_txt = short_text(f, 42)
        if win_txt and fail_txt:
            break
    if not win_txt:
        win_txt = "达成核心目标后给出清晰反馈，进入通关结算并可继续挑战。"
    if not fail_txt:
        fail_txt = "直接指出错在哪一步，结算短促清楚，支持一键再来一局。"
    return win_txt, fail_txt


def _notes(session: Any, limit: int = 2) -> List[Tuple[str, str, str]]:
    notes = list(getattr(session, "human_notes", None) or [])
    out: List[Tuple[str, str, str]] = []
    for i, n in enumerate(notes[-limit:]):
        status = "已带入" if getattr(n, "status", "") == "APPLIED" else "待带入"
        applied_in = str(getattr(n, "applied_in", "") or "").strip()
        stamp = f"{status} · {applied_in}" if status == "已带入" and applied_in else status
        out.append((str(getattr(n, "note_id", "") or f"NOTE-{i + 1}"), str(getattr(n, "text", "") or ""), stamp))
    return out


def _stage_zh(stage: Any) -> str:
    val = str(getattr(stage, "value", stage) or "")
    if val.startswith("STEP1"):
        return "第 1 步 · 抽卡融合"
    if val.startswith("STEP2"):
        return "第 2 步 · 方案评审"
    if val.startswith("STEP3"):
        return "第 3 步 · 展开设计"
    if val.startswith("STEP4"):
        return "第 4 步 · 质量体检"
    if val.startswith("STEP5") or val == "FROZEN":
        return "第 5 步 · 确认定稿"
    return "方案构思"


def _micro_scene_glyph(x: float, y: float, idx: int, accent: str = _BLUE) -> str:
    """绘制 28×18 微型低保真画面缩略图标。"""
    g = [
        f'<g transform="translate({x:.1f},{y:.1f})">',
        '<rect x="0" y="0" width="28" height="18" rx="3" fill="#f3efe3" stroke="#9ca3af" stroke-width="1"/>',
    ]
    variant = idx % 4
    if variant == 0:
        g.append(f'<line x1="2" y1="12" x2="26" y2="12" stroke="{accent}" stroke-width="1" opacity="0.65"/>')
        g.append(f'<circle cx="9" cy="9" r="2.6" fill="{accent}"/>')
        g.append('<rect x="17" y="6" width="6" height="6" rx="1" fill="none" stroke="#6b7280" stroke-width="1"/>')
    elif variant == 1:
        g.append('<path d="M 1 13 L 8 7 L 14 11 L 20 6 L 27 13" fill="none" stroke="#94a3b8" stroke-width="1.1"/>')
        g.append(f'<circle cx="14" cy="12" r="2.2" fill="{accent}"/>')
    elif variant == 2:
        g.append('<rect x="3" y="3" width="22" height="3" rx="1" fill="#cbd5e1"/>')
        g.append(f'<rect x="4" y="8" width="9" height="7" rx="1.2" fill="{accent}" fill-opacity="0.28" stroke="{accent}" stroke-width="0.9"/>')
        g.append('<rect x="15" y="8" width="9" height="7" rx="1.2" fill="none" stroke="#64748b" stroke-width="0.9" stroke-dasharray="2 1"/>')
    else:
        g.append('<line x1="2" y1="14" x2="26" y2="14" stroke="#94a3b8" stroke-width="1"/>')
        g.append(f'<polygon points="14,3 20,12 8,12" fill="{accent}" fill-opacity="0.3" stroke="{accent}" stroke-width="1"/>')
    g.append("</g>")
    return "".join(g)


# ---------------------------------------------------------------------------
# Board 1 · 概念总览（四支柱 + 环形核心循环 + 重点模块分层 + 工期徽章）
# ---------------------------------------------------------------------------


def _board_concept(session: Any, skel: Any, tokens: Dict[str, str]) -> Dict[str, Any]:
    W, H = 1180, 820
    b_id = "concept"
    parts: List[str] = []

    boundary = getattr(session, "boundary", None)
    hours_str = _format_hours(getattr(boundary, "target_dev_hours", None) if boundary else None)
    scope_label = _scope_zh(getattr(boundary, "scope_tier", "") if boundary else "")
    milestone_label = _milestone_zh(getattr(skel, "milestone_scope", "") if skel is not None else "")

    # 1. 顶部一句话卖点横幅 + 工期/规模徽章
    parts.append(_box(36, 108, W - 72, 106, fill=_AMBER_BG, stroke="#d8c79e", sw=2.0, rx=14))
    parts.append(f'<rect x="36" y="108" width="7" height="106" rx="3.5" fill="{_AMBER}" fill-opacity="0.78"/>')
    parts.append(_text(58, 137, "一句话说清这是什么游戏", size=14, color=_BLUE, weight=800))

    badge_x = W - 52
    if milestone_label:
        bw = max(112.0, _units(milestone_label) * 7.2 + 46)
        badge_x -= bw
        parts.append(_pill(badge_x, 118, bw, 26, f"目标 · {milestone_label}", fill="#eef6ef", stroke="#9ec3a4", text_color=_GREEN, size=11.5))
        badge_x -= 10
    if scope_label:
        bw = max(112.0, _units(scope_label) * 7.2 + 46)
        badge_x -= bw
        parts.append(_pill(badge_x, 118, bw, 26, f"规模 · {scope_label}", fill="#eef4fa", stroke="#9bb8d4", text_color=_BLUE, size=11.5))
        badge_x -= 10
    if hours_str:
        hours_lbl = f"规定工期 · {hours_str} 小时"
        bw = max(136.0, _units(hours_lbl) * 7.2 + 24)
        badge_x -= bw
        parts.append(_pill(badge_x, 118, bw, 26, hours_lbl, fill="#fff2df", stroke="#d99b43", text_color=_AMBER, size=11.5))

    parts.append(
        _text(58, 169, _pitch(session, skel, tokens), size=20, color=_INK, weight=700, max_units=96, max_lines=2, line_height=28)
    )

    # 2. 四支柱身份卡片条
    pillars = [
        ("gameplay", "玩法", "◆", _BLUE, "#eef4fa"),
        ("narrative", "叙事", "✦", _RED, "#fdf0ec"),
        ("art", "美术", "◈", _GREEN, "#eef6ef"),
        ("audio", "音频", "♪", _PURPLE, "#f4eef8"),
    ]
    states = _pillar_states(session)
    col_w = (W - 72 - 3 * 16) / 4
    py = 232
    ph = 174
    for i, (key, zh, suit, color, tint) in enumerate(pillars):
        x = 36 + i * (col_w + 16)
        head, body, tag = _pillar_info(states.get(key), tokens)
        parts.append('<g filter="url(#shadow)">')
        parts.append(_box(x, py, col_w, ph, fill=_PAPER_2, stroke=color, sw=1.7, rx=12))
        parts.append(f'<path d="M {x + 12:.1f} {py:.1f} L {x + col_w - 12:.1f} {py:.1f} Q {x + col_w:.1f} {py:.1f} {x + col_w:.1f} {py + 12:.1f} L {x + col_w:.1f} {py + 38:.1f} L {x:.1f} {py + 38:.1f} L {x:.1f} {py + 12:.1f} Q {x:.1f} {py:.1f} {x + 12:.1f} {py:.1f} Z" fill="{tint}"/>')
        parts.append(_text(x + 14, py + 25, f"{suit} {zh}", size=16.5, weight=800, color=color))
        pill_fill = "#ffffff" if tag != "已定调" else color
        pill_text = color if tag != "已定调" else "#ffffff"
        parts.append(_pill(x + col_w - 68, py + 8, 56, 22, tag, fill=pill_fill, stroke=color, text_color=pill_text, size=10.5, sw=1.1))
        parts.append(_text(x + 14, py + 64, head, size=15.5, weight=800, color=_INK, max_units=(col_w - 28) / 8.2, max_lines=2, line_height=21))
        parts.append(_text(x + 14, py + 112, body, size=12.5, color=_SOFT_INK, max_units=(col_w - 28) / 6.7, max_lines=3, line_height=18))
        parts.append("</g>")

    # 3. 下半区双栏架构：左 = 2×2 环形核心循环图，右 = 模块重心分层 / 硬规矩
    zone_y = 424
    zone_h = 244
    left_w = 688
    right_x = 36 + left_w + 20
    right_w = W - 36 - right_x

    # 3A. 环形核心循环图
    parts.append(_box(36, zone_y, left_w, zone_h, fill=_PAPER_2, stroke=_LINE, sw=1.8, rx=14))
    parts.append(_text(56, zone_y + 30, "一局怎么走（核心循环闭环）", size=16.5, weight=800, color=_INK))
    parts.append(_pill(36 + left_w - 134, zone_y + 12, 114, 24, "↺ 持续循环", fill="#eef4fa", stroke="#9bb8d4", text_color=_BLUE, size=11))

    beats = _four_loop_beats(_core_loop(session, skel, tokens))
    beat_colors = [_BLUE, _GREEN, _AMBER, _PURPLE]
    beat_tints = ["#eef4fa", "#eef6ef", "#fff6e6", "#f4eef8"]
    nw, nh = 238, 66
    # 顺时针 2×2 坐标：01 左上 → 02 右上 → 03 右下 → 04 左下 → ↺ 01
    coords = [
        (68, zone_y + 58),
        (36 + left_w - 32 - nw, zone_y + 58),
        (36 + left_w - 32 - nw, zone_y + 154),
        (68, zone_y + 154),
    ]
    for i, beat in enumerate(beats):
        nx, ny = coords[i]
        c = beat_colors[i]
        parts.append(_box(nx, ny, nw, nh, fill=beat_tints[i], stroke=c, sw=1.8, rx=12))
        parts.append(f'<circle cx="{nx + 24:.1f}" cy="{ny + nh / 2:.1f}" r="14" fill="{c}"/>')
        parts.append(_text(nx + 24, ny + nh / 2 + 4.5, f"0{i + 1}", size=12, weight=800, color="#fffdf6", anchor="middle"))
        parts.append(_text(nx + 48, ny + 29, beat, size=13.5, weight=700, color=_INK, max_units=26, max_lines=2, line_height=18))

    # 顺时针曲线连接箭头
    cx_mid = 36 + left_w / 2
    cy_mid = zone_y + 139
    # 01 → 02
    parts.append(_curved_arrow(
        f"M {coords[0][0] + nw + 4:.1f} {coords[0][1] + nh / 2 - 4:.1f} Q {cx_mid:.1f} {coords[0][1] + 6:.1f} {coords[1][0] - 5:.1f} {coords[1][1] + nh / 2 - 4:.1f}",
        f"bluearrow-{b_id}", stroke=_BLUE, sw=2.3,
    ))
    # 02 → 03
    parts.append(_curved_arrow(
        f"M {coords[1][0] + nw - 20:.1f} {coords[1][1] + nh + 4:.1f} Q {coords[1][0] + nw + 6:.1f} {cy_mid:.1f} {coords[2][0] + nw - 20:.1f} {coords[2][1] - 5:.1f}",
        f"greenarrow-{b_id}", stroke=_GREEN, sw=2.3,
    ))
    # 03 → 04
    parts.append(_curved_arrow(
        f"M {coords[2][0] - 4:.1f} {coords[2][1] + nh / 2 + 4:.1f} Q {cx_mid:.1f} {coords[2][1] + nh - 4:.1f} {coords[3][0] + nw + 5:.1f} {coords[3][1] + nh / 2 + 4:.1f}",
        f"amberarrow-{b_id}", stroke=_AMBER, sw=2.3,
    ))
    # 04 ↺ 01（虚线回环箭头）
    parts.append(_curved_arrow(
        f"M {coords[3][0] + 20:.1f} {coords[3][1] - 4:.1f} Q {coords[3][0] - 10:.1f} {cy_mid:.1f} {coords[0][0] + 20:.1f} {coords[0][1] + nh + 5:.1f}",
        f"redarrow-{b_id}", stroke=_RED, sw=2.3, dash="6 4",
    ))
    # 中心闭环徽章
    parts.append(f'<circle cx="{cx_mid:.1f}" cy="{cy_mid:.1f}" r="23" fill="#fffdf6" stroke="{_LINE}" stroke-width="1.5" stroke-dasharray="4 3"/>')
    parts.append(_text(cx_mid, cy_mid - 2, "↺", size=17, weight=800, color=_RED, anchor="middle"))
    parts.append(_text(cx_mid, cy_mid + 12, "闭环", size=9.5, weight=700, color=_SOFT_INK, anchor="middle"))

    # 3B. 右栏：系统重点分层（ANCHOR vs FLOW）或 Step 1 硬规矩兜底
    systems = list(getattr(skel, "systems", None) or []) if skel is not None else []
    if systems:
        anchor_cnt = sum(1 for s in systems if getattr(s, "focus_tier", "") == "ANCHOR")
        flow_cnt = len(systems) - anchor_cnt
        parts.append(_box(right_x, zone_y, right_w, zone_h, fill=_PAPER_2, stroke=_LINE, sw=1.8, rx=14))
        parts.append(_text(right_x + 18, zone_y + 30, "模块重心分层", size=16.5, weight=800, color=_INK))
        parts.append(_pill(right_x + right_w - 150, zone_y + 12, 66, 22, f"★重点 {anchor_cnt}", fill="#fdf0ec", stroke="#e2a79e", text_color=_RED, size=10.5))
        parts.append(_pill(right_x + right_w - 78, zone_y + 12, 62, 22, f"常规 {flow_cnt}", fill="#eef4fa", stroke="#9bb8d4", text_color=_BLUE, size=10.5))

        ordered = sorted(
            systems,
            key=lambda s: (0 if getattr(s, "focus_tier", "") == "ANCHOR" else (1 if getattr(s, "focus_tier", "") == "FLOW" else 2), getattr(s, "priority", "P2")),
        )
        row_y = zone_y + 52
        for sys_node in ordered[:5]:
            tier = str(getattr(sys_node, "focus_tier", "FLOW") or "FLOW")
            lbl, col, bg, ratio = _FOCUS_META.get(tier, _FOCUS_META["FLOW"])
            title = _shorten(_human(getattr(sys_node, "title", ""), tokens, "未命名模块"), 13)
            phase = _onboarding_zh(getattr(sys_node, "onboarding_phase", "early"))
            parts.append(_box(right_x + 16, row_y, right_w - 32, 31, fill=bg, stroke=col, sw=1.0, rx=7, stroke_opacity=0.45))
            parts.append(_pill(right_x + 22, row_y + 6, 50, 19, lbl, fill="#fffdf6", stroke=col, text_color=col, size=9.5, sw=1.0))
            parts.append(_text(right_x + 80, row_y + 20, title, size=12, weight=700, color=_INK, max_units=20))
            # 小型优先级进度条
            bar_x = right_x + right_w - 134
            parts.append(f'<rect x="{bar_x:.1f}" y="{row_y + 12:.1f}" width="44" height="7" rx="3.5" fill="#e2e8f0"/>')
            parts.append(f'<rect x="{bar_x:.1f}" y="{row_y + 12:.1f}" width="{44 * ratio:.1f}" height="7" rx="3.5" fill="{col}"/>')
            parts.append(_text(right_x + right_w - 22, row_y + 19.5, phase, size=10.5, color=_SOFT_INK, anchor="end", weight=600))
            row_y += 35
        if len(ordered) > 5:
            parts.append(_text(right_x + right_w - 18, zone_y + zone_h - 10, f"另有 {len(ordered) - 5} 个扩展模块（见动线图）", size=11, color=_SOFT_INK, anchor="end"))
        else:
            parts.append(_text(right_x + 18, zone_y + zone_h - 10, "首 5 分钟只教核心重点，避免一股脑抛概念。", size=11, color=_BLUE, italic=True))
    else:
        parts.append(_box(right_x, zone_y, right_w, zone_h, fill="#eef4ee", stroke="#b9cdb8", sw=1.8, rx=14))
        parts.append(_text(right_x + 18, zone_y + 30, "白板上的硬规矩", size=16.5, weight=800, color=_GREEN))
        parts.append(_pill(right_x + right_w - 102, zone_y + 12, 86, 22, "精简优先", fill="#fffdf6", stroke="#9ec3a4", text_color=_GREEN, size=10.5))
        rules = [
            "只留此刻判断 / 行动必需的信息",
            "同屏只突出一个焦点，短词优先",
            "关键判定与读条永远不被遮挡",
            "看不懂、用不上的信息一律删掉",
        ]
        ry = zone_y + 66
        for r in rules:
            parts.append(f'<circle cx="{right_x + 28:.1f}" cy="{ry - 4:.1f}" r="9" fill="{_GREEN}" fill-opacity="0.18"/>')
            parts.append(_text(right_x + 28, ry, "✓", size=11, weight=800, color=_GREEN, anchor="middle"))
            parts.append(_text(right_x + 44, ry, r, size=13, color="#2e4033", max_units=42))
            ry += 38
        parts.append(_text(right_x + 18, zone_y + zone_h - 16, "进入第 2 步后，此处自动显示模块重点分层。", size=11.5, color=_SOFT_INK, italic=True))

    # 4. 底部：导演批注便签 + 操作提示条
    notes = _notes(session, limit=1)
    ny = 686
    nh_b = 104
    if not notes:
        parts.append(
            _sticky_note(
                36, ny, 388, nh_b,
                "导演批注",
                "还没有写下补充。点页面上的「我想说」，随时写下新想法或要改的地方。",
                color=_STICKY[0], size=13, max_lines=3,
            )
        )
    else:
        nid, text, stamp = notes[0]
        parts.append(
            _sticky_note(
                36, ny, 388, nh_b,
                f"导演批注 · {nid}",
                text,
                color=_STICKY[0], size=13, max_lines=3, stamp=stamp,
            )
        )

    parts.append(_box(444, ny, W - 480, nh_b, fill="#fbf9f1", stroke="#d7cdb8", sw=1.6, dash="7 5", rx=12))
    parts.append(_text(464, ny + 28, "怎么继续改这张图", size=15, weight=800, color=_BLUE))
    guide_steps = ["① 在「我想说」写下意见", "② 融合 / 合稿时自动吸收", "③ 实时刷新且保留旧版对照"]
    gx = 464
    for gs in guide_steps:
        gw = 206
        parts.append(_pill(gx, ny + 40, gw, 26, gs, fill="#fffdf6", stroke="#c9c0ae", text_color=_INK, size=11.5, sw=1.2))
        gx += gw + 14
    parts.append(_text(464, ny + 88, "你可以随时指定主角设定、玩法重心、节奏松紧或画面气质，L1 会在下一步按你的意见重写。", size=12.5, color=_SOFT_INK, max_units=96))

    subtitle = f"概念总览与核心循环 · 根据当前 L1 讨论实时生成 · {_stage_zh(getattr(session, 'stage', ''))}"
    return {
        "id": b_id,
        "title": "白板设计图 · 概念总览",
        "subtitle": subtitle,
        "width": W,
        "height": H,
        "svg": _svg_doc(b_id, "白板设计图 · 概念总览", subtitle, W, H, "".join(parts)),
    }


# ---------------------------------------------------------------------------
# Board 2 · 首屏 UI 线框原型（16:9 游戏视口 + 真实 HUD + 引线批注）
# ---------------------------------------------------------------------------


def _board_screen(session: Any, skel: Any, tokens: Dict[str, str]) -> Dict[str, Any]:
    W, H = 1180, 840
    b_id = "screen"
    parts: List[str] = []

    copy = _copy_sample(session, tokens)
    gp = _pillar_states(session).get("gameplay")
    gp_head, _gp_body, _gp_tag = _pillar_info(gp, tokens)

    scene_title = copy.get("scene") or ""
    if not scene_title and skel is not None:
        leaves = [lf for r in (getattr(skel, "world_regions", None) or []) for lf in (getattr(r, "leaves", None) or [])]
        if leaves:
            scene_title = _human(getattr(leaves[0], "title", ""), tokens)
    if not scene_title:
        scene_title = gp_head if gp_head not in ("待定", "待抽牌", "正在选牌") else "首屏核心场景"
    scene_title = _shorten(scene_title, 18)

    dialogue = copy.get("dialogue") or copy.get("narration") or "（短句对白将在 Step 3 补齐）"
    ui_tip = copy.get("ui") or "看清局势，完成当前目标"
    if "：" in ui_tip:
        ui_tip = ui_tip.split("：", 1)[1]
    ui_tip = short_text(_human(ui_tip, tokens), 18)

    hud_metrics = _hud_metrics(skel, tokens)
    actions = _action_labels(session, skel, tokens)

    # 1. 16:9 游戏视口外框（深色设备边框）
    bx, by, bw, bh = 40, 110, 804, 492
    vx, vy, vw, vh = 54, 144, 776, 436  # 776/436 ≈ 1.78 (16:9)

    parts.append('<g filter="url(#device-shadow)">')
    parts.append(_box(bx, by, bw, bh, fill=_SLATE, stroke="#0f172a", sw=2.2, rx=16))
    parts.append("</g>")
    # 窗口顶部标题栏
    parts.append(f'<circle cx="{bx + 22}" cy="{by + 17}" r="5" fill="#ef4444" fill-opacity="0.85"/>')
    parts.append(f'<circle cx="{bx + 39}" cy="{by + 17}" r="5" fill="#f59e0b" fill-opacity="0.85"/>')
    parts.append(f'<circle cx="{bx + 56}" cy="{by + 17}" r="5" fill="#22c55e" fill-opacity="0.85"/>')
    parts.append(_text(bx + bw / 2, by + 22, f"{scene_title}  ·  白板首屏线框", size=12, color="#cbd5e1", anchor="middle", weight=600))
    parts.append(_pill(bx + bw - 122, by + 7, 108, 20, "16:9 · 1280×720", fill=_SLATE_2, stroke="#475569", text_color="#e2e8f0", size=10, sw=1.0))

    # 视口底图（远景渐变 + 细网格 + 透视地面）
    parts.append(f'<rect x="{vx}" y="{vy}" width="{vw}" height="{vh}" rx="6" fill="url(#sky-grad-{b_id})"/>')
    parts.append(f'<rect x="{vx}" y="{vy}" width="{vw}" height="{vh}" rx="6" fill="url(#grid-fine)"/>')
    horizon_y = vy + 224
    # 远景山体/建筑极简剪影
    parts.append(
        f'<path d="M {vx} {horizon_y} L {vx + 84} {horizon_y - 44} L {vx + 168} {horizon_y - 16} '
        f'L {vx + 270} {horizon_y - 62} L {vx + 392} {horizon_y - 24} L {vx + 510} {horizon_y - 52} '
        f'L {vx + 640} {horizon_y - 18} L {vx + vw} {horizon_y - 36} L {vx + vw} {horizon_y} Z" '
        'fill="#cfd8e3" fill-opacity="0.45"/>'
    )
    # 透视地板线
    parts.append(_line(vx, horizon_y, vx + vw, horizon_y, stroke="#94a3b8", sw=1.2, opacity=0.65))
    vanish_x = vx + vw * 0.48
    for frac in (-1.2, -0.7, -0.25, 0.25, 0.7, 1.2):
        bottom_x = vanish_x + frac * 310
        clipped_x = max(vx + 6, min(vx + vw - 6, bottom_x))
        parts.append(_line(vanish_x, horizon_y, clipped_x, vy + vh - 96, stroke="#94a3b8", sw=0.9, dash="4 4", opacity=0.45))

    # 安全区虚线导框
    sx, sy, sw_s, sh_s = vx + 14, vy + 12, vw - 28, vh - 24
    parts.append(_box(sx, sy, sw_s, sh_s, fill="none", stroke="#64748b", sw=1.0, rx=8, dash="6 5", opacity=0.0, stroke_opacity=0.45))
    parts.append(_text(sx + 10, sy + sh_s - 6, "安全区", size=9.5, color="#64748b", weight=600))

    # 2. 顶栏 HUD Bar Wireframe
    hud_x, hud_y, hud_w, hud_h = vx + 22, vy + 20, vw - 44, 42
    parts.append(_box(hud_x, hud_y, hud_w, hud_h, fill="#fffdf6", stroke="#cbd5e1", sw=1.2, rx=10, opacity=0.92))
    mx = hud_x + 12
    pill_w = min(148.0, (hud_w - 130) / max(len(hud_metrics), 1) - 10)
    for m in hud_metrics:
        col = m["color"]
        parts.append(_box(mx, hud_y + 7, pill_w, 28, fill="#f8fafc", stroke=col, sw=1.2, rx=14, stroke_opacity=0.65))
        parts.append(f'<circle cx="{mx + 15:.1f}" cy="{hud_y + 21:.1f}" r="9" fill="{col}" fill-opacity="0.16"/>')
        parts.append(_text(mx + 15, hud_y + 25, m["glyph"], size=11, color=col, anchor="middle", weight=800))
        parts.append(_text(mx + 29, hud_y + 25, m["label"], size=11.5, color=_INK, weight=700, max_units=10))
        if m["kind"] == "bar":
            bar_x = mx + pill_w - 50
            parts.append(f'<rect x="{bar_x:.1f}" y="{hud_y + 17:.1f}" width="40" height="8" rx="4" fill="#e2e8f0"/>')
            parts.append(f'<rect x="{bar_x:.1f}" y="{hud_y + 17:.1f}" width="{40 * m["fill"]:.1f}" height="8" rx="4" fill="{col}"/>')
        else:
            parts.append(_pill(mx + pill_w - 42, hud_y + 12, 34, 18, "99", fill="#fffdf6", stroke="#cbd5e1", text_color=col, size=10, sw=1.0))
        mx += pill_w + 10

    # 顶栏右侧圆形静音与暂停按钮
    parts.append(f'<circle cx="{hud_x + hud_w - 58}" cy="{hud_y + 21}" r="13" fill="#f1f5f9" stroke="#64748b" stroke-width="1.3"/>')
    parts.append(_text(hud_x + hud_w - 58, hud_y + 25, "♪", size=12, color=_SLATE_2, anchor="middle", weight=700))
    parts.append(f'<circle cx="{hud_x + hud_w - 24}" cy="{hud_y + 21}" r="13" fill="#fef2f2" stroke="{_RED}" stroke-width="1.5"/>')
    parts.append(_text(hud_x + hud_w - 24, hud_y + 25, "⏸", size=11, color=_RED, anchor="middle", weight=800))

    # 3. 中央互动舞台：主角剪影 + 行动弧线 + 目标/关键判定区 + 右侧折叠抽屉
    # 主角区域
    px, py_c = vx + 166, vy + 218
    parts.append(f'<ellipse cx="{px}" cy="{py_c + 64}" rx="56" ry="15" fill="none" stroke="{_BLUE}" stroke-width="1.4" stroke-dasharray="5 4" opacity="0.7"/>')
    parts.append(f'<ellipse cx="{px}" cy="{py_c + 62}" rx="28" ry="8" fill="#1e293b" fill-opacity="0.18"/>')
    # 角色剪影（披风/躯干 + 头 + 姿态前指）
    parts.append(f'<path d="M {px - 22} {py_c + 56} L {px - 16} {py_c + 8} Q {px} {py_c - 6} {px + 18} {py_c + 8} L {px + 24} {py_c + 56} Z" fill="{_SLATE_2}"/>')
    parts.append(f'<circle cx="{px}" cy="{py_c - 12}" r="15" fill="{_SLATE}"/>')
    parts.append(f'<path d="M {px + 16} {py_c + 18} L {px + 38} {py_c + 10}" stroke="{_BLUE}" stroke-width="3.5" stroke-linecap="round"/>')
    parts.append(_pill(px - 34, py_c + 82, 68, 20, "主角 / 玩家", fill="#fffdf6", stroke=_BLUE, text_color=_BLUE, size=10, sw=1.1))

    # 目标 / 互动关键判定区
    tx, ty, tw, th = vx + 418, vy + 148, 208, 138
    parts.append(_box(tx, ty, tw, th, fill="#fffdf6", stroke=_RED, sw=2.0, rx=12, dash="7 5", opacity=0.72))
    # 四角取景准星
    parts.append(f'<path d="M {tx + 12} {ty + 22} L {tx + 12} {ty + 12} L {tx + 22} {ty + 12}" fill="none" stroke="{_RED}" stroke-width="2"/>')
    parts.append(f'<path d="M {tx + tw - 22} {ty + 12} L {tx + tw - 12} {ty + 12} L {tx + tw - 12} {ty + 22}" fill="none" stroke="{_RED}" stroke-width="2"/>')
    # 目标剪影几何体
    parts.append(f'<rect x="{tx + 72}" y="{ty + 24}" width="64" height="54" rx="10" fill="#cbd5e1" fill-opacity="0.55" stroke="#475569" stroke-width="1.5"/>')
    parts.append(f'<circle cx="{tx + 104}" cy="{ty + 51}" r="12" fill="none" stroke="{_RED}" stroke-width="1.6"/>')
    parts.append(f'<line x1="{tx + 86}" y1="{ty + 51}" x2="{tx + 122}" y2="{ty + 51}" stroke="{_RED}" stroke-width="1.1" stroke-dasharray="3 2"/>')
    # 关键判定时机条
    gx_b, gy_b, gw_b = tx + 22, ty + 90, tw - 44
    parts.append(f'<rect x="{gx_b}" y="{gy_b}" width="{gw_b}" height="14" rx="7" fill="#e2e8f0" stroke="#94a3b8" stroke-width="1"/>')
    parts.append(f'<rect x="{gx_b}" y="{gy_b}" width="{gw_b * 0.62:.1f}" height="14" rx="7" fill="{_AMBER}"/>')
    parts.append(f'<rect x="{gx_b + gw_b * 0.56:.1f}" y="{gy_b - 3}" width="18" height="20" rx="3" fill="{_RED}" fill-opacity="0.28" stroke="{_RED}" stroke-width="1.4"/>')
    parts.append(_text(tx + tw / 2, ty + 125, "关键判定 / 时机条（禁遮挡）", size=11, weight=800, color=_RED, anchor="middle"))

    # 曲线行动弧线（主角 → 目标区）
    primary_verb = actions[0][1]
    parts.append(
        _curved_arrow(
            f"M {px + 34} {py_c + 4} Q {(px + tx) / 2 + 12:.1f} {vy + 132} {tx - 8} {ty + 56}",
            f"bluearrow-{b_id}", stroke=_BLUE, sw=2.6,
        )
    )
    parts.append(_pill((px + tx) / 2 - 42, vy + 144, 108, 22, f"→ {primary_verb}", fill="#eef4fa", stroke=_BLUE, text_color=_BLUE, size=11, sw=1.2))

    # 右侧边缘可折叠快速抽屉 [Tab]
    dx, dy_d, dw, dh = vx + vw - 98, vy + 106, 84, 196
    parts.append(_box(dx - 24, dy_d + 68, 26, 52, fill="#e2e8f0", stroke="#64748b", sw=1.2, rx=6))
    parts.append(_text(dx - 11, dy_d + 98, "Tab", size=9.5, color=_SLATE_2, anchor="middle", weight=800))
    parts.append(_box(dx, dy_d, dw, dh, fill="#f8fafc", stroke="#94a3b8", sw=1.3, rx=10, opacity=0.92, dash="4 3"))
    parts.append(_text(dx + dw / 2, dy_d + 20, "速查栏", size=10.5, weight=800, color=_BLUE, anchor="middle"))
    for j, lbl in enumerate(["① 目标", "② 规则", "③ 复盘"]):
        sy_j = dy_d + 32 + j * 48
        parts.append(_box(dx + 10, sy_j, dw - 20, 38, fill="#fffdf6", stroke="#cbd5e1", sw=1.0, rx=7))
        parts.append(_text(dx + dw / 2, sy_j + 23, lbl, size=10.5, color=_SLATE_2, anchor="middle", weight=600))
    parts.append(_text(dx + dw / 2, dy_d + dh - 10, "默认收起", size=9.5, color=_MUTED, anchor="middle"))

    # 4. 底部操作栏 & 对白气泡 Dock
    dock_x, dock_y, dock_w, dock_h = vx + 22, vy + vh - 96, vw - 44, 78
    parts.append(_box(dock_x, dock_y, dock_w, dock_h, fill="#fffdf6", stroke="#cbd5e1", sw=1.3, rx=12, opacity=0.95))

    # 左侧：按键/主操作按钮组
    parts.append(_text(dock_x + 14, dock_y + 18, "操作 / 快捷栏", size=10, color=_MUTED, weight=700))
    btn_x = dock_x + 14
    for i, (keycap, lbl) in enumerate(actions):
        is_primary = i == 0
        btn_w = 104 if is_primary else 92
        btn_fill = _BLUE if is_primary else "#f1f5f9"
        btn_stroke = _BLUE if is_primary else "#94a3b8"
        btn_txt = "#fffdf6" if is_primary else _INK
        parts.append(_box(btn_x, dock_y + 26, btn_w, 40, fill=btn_fill, stroke=btn_stroke, sw=1.4, rx=9))
        parts.append(_pill(btn_x + 6, dock_y + 30, 34, 15, keycap, fill="#ffffff" if is_primary else "#e2e8f0", stroke=btn_stroke, text_color=_BLUE if is_primary else _SLATE_2, size=8.5, sw=0.8))
        parts.append(_text(btn_x + btn_w / 2, dock_y + 58, lbl, size=11, color=btn_txt, weight=800, anchor="middle", max_units=12))
        btn_x += btn_w + 8

    # 右侧：角色头像圆 + 对白气泡 + 短目标提示
    dlg_x = dock_x + 324
    dlg_w = dock_w - 338
    parts.append(f'<circle cx="{dlg_x + 22}" cy="{dock_y + 42}" r="18" fill="#e2e8f0" stroke="#64748b" stroke-width="1.3"/>')
    parts.append(f'<circle cx="{dlg_x + 22}" cy="{dock_y + 37}" r="6" fill="#64748b"/>')
    parts.append(f'<path d="M {dlg_x + 11} {dock_y + 54} Q {dlg_x + 22} {dock_y + 43} {dlg_x + 33} {dock_y + 54}" fill="#64748b"/>')
    # 气泡主体
    parts.append(_box(dlg_x + 48, dock_y + 11, dlg_w - 50, 34, fill="#f8fafc", stroke="#94a3b8", sw=1.1, rx=9))
    parts.append(f'<polygon points="{dlg_x + 48},{dock_y + 28} {dlg_x + 40},{dock_y + 34} {dlg_x + 48},{dock_y + 38}" fill="#f8fafc" stroke="#94a3b8" stroke-width="1.0"/>')
    parts.append(_text(dlg_x + 58, dock_y + 33, dialogue, size=12.5, color=_INK, max_units=44, max_lines=1))
    # 底部目标提示 pill
    parts.append(_pill(dlg_x + 48, dock_y + 50, min(dlg_w - 50, 290), 20, f"目标：{ui_tip}", fill="#eef4fa", stroke="#9bb8d4", text_color=_BLUE, size=10.5, sw=1.0))

    # 5. 视口下方：白板层级与信息预算图例 strip
    ly = 616
    parts.append(_box(40, ly, 804, 88, fill="#fbf9f1", stroke="#d5ccb9", sw=1.5, rx=12))
    parts.append(_text(58, ly + 26, "白板层级结构与同屏预算（低保真线框，不代表最终美术）", size=13.5, weight=800, color=_INK))
    layers = [
        ("背景层", "低饱和轮廓 + 透视网格", "#cbd5e1"),
        ("角色 / 互动层", "高对比剪影 + 判定框", _BLUE),
        ("HUD 固定层", "顶栏 ≤4 项 · 纯图标短词", _AMBER),
        ("临时提示层", "单句对白 · 用完即收", _RED),
    ]
    lx = 58
    for title_l, desc_l, col in layers:
        parts.append(_box(lx, ly + 38, 184, 38, fill="#fffdf6", stroke=col, sw=1.1, rx=8, stroke_opacity=0.6))
        parts.append(f'<rect x="{lx + 8}" y="{ly + 48}" width="10" height="18" rx="3" fill="{col}"/>')
        parts.append(_text(lx + 24, ly + 54, title_l, size=11.5, weight=800, color=_INK))
        parts.append(_text(lx + 24, ly + 69, desc_l, size=10, color=_SOFT_INK, max_units=26))
        lx += 196

    # 6. 右侧留白区：4 条带曲线引线与锚点圆的精准批注卡片
    annotations = [
        (
            "① 顶栏状态 HUD",
            "只放此刻决策必须看的少量图标/进度条，绝不堆长文字。",
            124,
            (hud_x + hud_w - 40, hud_y + 21),
            f"M 884 166 C 858 166, {hud_x + hud_w + 18:.1f} {hud_y + 21:.1f}, {hud_x + hud_w - 34:.1f} {hud_y + 21:.1f}",
            _BLUE,
        ),
        (
            "② 核心判定与安全区",
            "读条/时机条固定居中偏右，永远不被浮字、印章或转场遮挡。",
            274,
            (tx + tw, ty + 97),
            f"M 884 318 C 846 318, {tx + tw + 44:.1f} {ty + 97:.1f}, {tx + tw + 6:.1f} {ty + 97:.1f}",
            _RED,
        ),
        (
            "③ 底部主操作区",
            "突出 1 个主按键，辅助能力退后；键位与触控热区一眼分清。",
            428,
            (dock_x + 120, dock_y + 46),
            f"M 884 472 C 856 472, 856 594, 490 594 C 240 594, {dock_x + 120:.1f} 594, {dock_x + 120:.1f} {dock_y + 52:.1f}",
            _GREEN,
        ),
        (
            "④ 短句对白与目标提示",
            "角色头像 + 极短台词 + 一行目标胶囊，用完即隐不遮战场。",
            584,
            (dlg_x + dlg_w - 18, dock_y + 30),
            f"M 884 628 C 856 628, 862 {dock_y + 30:.1f}, {dlg_x + dlg_w - 12:.1f} {dock_y + 30:.1f}",
            _PURPLE,
        ),
    ]
    marker_for_color = {_BLUE: f"bluearrow-{b_id}", _RED: f"redarrow-{b_id}", _GREEN: f"greenarrow-{b_id}", _PURPLE: f"arrow-{b_id}"}
    for title_a, desc_a, ay, (ax, ay_t), path_d, col in annotations:
        parts.append(_box(886, ay, 258, 96, fill="#fffdf6", stroke=col, sw=1.5, rx=10, dash="6 4"))
        parts.append(_text(902, ay + 25, title_a, size=14, weight=800, color=col))
        parts.append(_text(902, ay + 50, desc_a, size=12, color=_SOFT_INK, max_units=36, max_lines=3, line_height=18))
        parts.append(_curved_arrow(path_d, marker_for_color[col], stroke=col, sw=1.9, dash="5 3"))
        parts.append(_dot_anchor(ax, ay_t, col))

    # 7. 底部导演批注便签 + 信息预算小卡
    notes = _notes(session, limit=1)
    ny = 720
    if notes:
        nid, text, stamp = notes[0]
        parts.append(_sticky_note(40, ny, 620, 92, f"导演批注 · {nid}", text, color=_STICKY[1], size=13.5, max_lines=2, stamp=stamp))
    else:
        parts.append(_sticky_note(40, ny, 620, 92, "导演批注", "画面仅为白板线框，用来核对布局与信息层级；想改布局或气质，随时点「我想说」。", color=_STICKY[1], size=13, max_lines=2))

    parts.append(_box(680, ny, 464, 92, fill="#eef4fa", stroke="#9bb8d4", sw=1.5, rx=12))
    parts.append(_text(700, ny + 26, "首屏信息预算检查", size=14, weight=800, color=_BLUE))
    parts.append(_pill(700, ny + 38, 130, 22, f"HUD 指标 {len(hud_metrics)}/4", fill="#fffdf6", stroke="#9bb8d4", text_color=_BLUE, size=10.5))
    parts.append(_pill(840, ny + 38, 130, 22, "主操作 1 个焦点", fill="#fffdf6", stroke="#9ec3a4", text_color=_GREEN, size=10.5))
    parts.append(_pill(980, ny + 38, 144, 22, "对白单句 ≤1 行", fill="#fffdf6", stroke="#d9b4a8", text_color=_RED, size=10.5))
    parts.append(_text(700, ny + 78, "不出现内部代号；多余说明收进右侧 [Tab] 速查栏。", size=11.5, color=_SOFT_INK))

    subtitle = f"首屏 / 核心画面低保真 16:9 线框 · 白板草图 · {_stage_zh(getattr(session, 'stage', ''))}"
    return {
        "id": b_id,
        "title": "白板设计图 · 首屏 UI 线框原型",
        "subtitle": subtitle,
        "width": W,
        "height": H,
        "svg": _svg_doc(b_id, "白板设计图 · 首屏 UI 线框原型", subtitle, W, H, "".join(parts)),
    }


# ---------------------------------------------------------------------------
# Board 3 · 关卡与场景动线图（宏观单局循环 + 区域泳道 + 缩略卡片 + 胜负出口）
# ---------------------------------------------------------------------------


def _board_flow(session: Any, skel: Any, tokens: Dict[str, str]) -> Dict[str, Any]:
    W, H = 1180, 840
    b_id = "flow"
    parts: List[str] = []

    loop_summary = _shorten(_core_loop(session, skel, tokens), 42)
    win_txt, fail_txt = _win_fail_excerpts(session, tokens)

    # 1. 顶部宏观单局循环 Ribbon + 「再来一局 ↺」回环曲线
    parts.append(_box(36, 108, W - 72, 112, fill="#fbf9f1", stroke=_LINE, sw=1.6, rx=14))
    parts.append(_text(54, 130, "宏观单局动线", size=13, weight=800, color=_BLUE))
    parts.append(_text(162, 130, f"核心循环：{loop_summary}", size=11.5, color=_SOFT_INK, max_units=112))

    macro = [
        ("开场进入", "交代唯一目标", _BLUE, "#eef4fa"),
        ("核心游玩循环", "判断 · 行动 · 反馈", _GREEN, "#eef6ef"),
        ("成长 / 休整", "调整策略与资源", _AMBER, "#fff6e6"),
        ("胜负结算", "直说结果与原因", _RED, "#fdf0ec"),
    ]
    mw, mh, mgap = 228, 42, 48
    mx0 = 56
    my0 = 140
    for i, (m_title, m_sub, col, bg) in enumerate(macro):
        mx = mx0 + i * (mw + mgap)
        parts.append(_box(mx, my0, mw, mh, fill=bg, stroke=col, sw=1.7, rx=21))
        parts.append(_text(mx + mw / 2, my0 + 18, f"0{i + 1} · {m_title}", size=13, weight=800, color=col, anchor="middle"))
        parts.append(_text(mx + mw / 2, my0 + 34, m_sub, size=10.5, color=_SOFT_INK, anchor="middle"))
        if i < len(macro) - 1:
            parts.append(_arrow(mx + mw + 4, my0 + mh / 2, mx + mw + mgap - 6, my0 + mh / 2, f"arrow-{b_id}", stroke=_INK, sw=2.2))

    # 底部虚线回环：「再来一局 ↺」
    end_x = mx0 + 3 * (mw + mgap) + mw / 2
    start_x = mx0 + mw / 2
    parts.append(
        _curved_arrow(
            f"M {end_x:.1f} {my0 + mh + 2:.1f} C {end_x:.1f} {my0 + mh + 34:.1f}, {start_x:.1f} {my0 + mh + 34:.1f}, {start_x:.1f} {my0 + mh + 5:.1f}",
            f"amberarrow-{b_id}", stroke=_AMBER, sw=2.0, dash="6 4",
        )
    )
    parts.append(_pill(W / 2 - 58, my0 + mh + 13, 116, 20, "再来一局 ↺", fill="#fff8e8", stroke="#d99b43", text_color=_AMBER, size=10.5, sw=1.1))

    # 2. 主画布：有 world_regions 画分区域泳道动线图；否则画 Step 1 四支柱汇聚流程图
    regions = list(getattr(skel, "world_regions", None) or []) if skel is not None else []
    if regions:
        regions = regions[:4]
        lane_colors = [_BLUE, _GREEN, _PURPLE, _AMBER]
        lane_tints = ["#eef4fa", "#eef6ef", "#f4eef8", "#fff6e6"]
        rgap = 28
        rw = (W - 72 - (len(regions) - 1) * rgap) / len(regions)
        top_y = 236
        lane_h = 360
        total_scenes = 0

        for ri, region in enumerate(regions):
            rx = 36 + ri * (rw + rgap)
            col = lane_colors[ri % len(lane_colors)]
            tint = lane_tints[ri % len(lane_tints)]
            leaves = list(getattr(region, "leaves", None) or [])
            total_scenes += len(leaves)

            # 泳道容器
            parts.append('<g filter="url(#shadow)">')
            parts.append(_box(rx, top_y, rw, lane_h, fill=_PAPER_2, stroke=col, sw=1.8, rx=14))
            parts.append("</g>")
            parts.append(
                f'<path d="M {rx + 14:.1f} {top_y:.1f} L {rx + rw - 14:.1f} {top_y:.1f} '
                f'Q {rx + rw:.1f} {top_y:.1f} {rx + rw:.1f} {top_y + 14:.1f} '
                f'L {rx + rw:.1f} {top_y + 52:.1f} L {rx:.1f} {top_y + 52:.1f} '
                f'L {rx:.1f} {top_y + 14:.1f} Q {rx:.1f} {top_y:.1f} {rx + 14:.1f} {top_y:.1f} Z" fill="{tint}"/>'
            )
            r_title = _human(getattr(region, "title", ""), tokens, f"区域 {ri + 1}")
            parts.append(_text(rx + 14, top_y + 23, f"区域 {ri + 1} · {r_title}", size=14.5, weight=800, color=col, max_units=(rw - 28) / 7.8))
            bgm_kit = _human(getattr(region, "region_bgm_summary", "") or getattr(region, "shared_kit_summary", ""), tokens, "通用场景套件与氛围音")
            parts.append(_text(rx + 14, top_y + 42, bgm_kit, size=10.5, color=_SOFT_INK, max_units=(rw - 28) / 5.7))

            # 泳道内微型场景卡片
            leaf_count = max(len(leaves), 1)
            inner_y = top_y + 64
            inner_h = lane_h - 78
            card_gap = 16
            card_h = max(56.0, min(90.0, (inner_h - (leaf_count - 1) * card_gap) / leaf_count))
            for li, leaf in enumerate(leaves):
                cy = inner_y + li * (card_h + card_gap)
                if cy + card_h > top_y + lane_h - 6:
                    break
                parts.append(_box(rx + 12, cy, rw - 24, card_h, fill="#fbf9f1", stroke="#cfc6b4", sw=1.3, rx=10))
                # 微型画面缩略图标
                parts.append(_micro_scene_glyph(rx + 20, cy + 10, ri * 3 + li, col))
                # 序号徽章 + 标题
                l_title = _human(getattr(leaf, "title", ""), tokens, f"场景 {li + 1}")
                parts.append(_text(rx + 54, cy + 23, f"{li + 1}. {l_title}", size=12.5, weight=800, color=_INK, max_units=(rw - 80) / 7.0))
                # 叙/美/音 工种状态点
                needs = getattr(leaf, "needs", None) or {}
                dx_n = rx + rw - 68
                for dk, d_lbl, d_col in [("narrative", "叙", _RED), ("art", "美", _GREEN), ("audio", "音", _PURPLE)]:
                    active = bool(needs.get(dk, True))
                    fill_d = d_col if active else "#e5e7eb"
                    txt_d = "#fffdf6" if active else "#9ca3af"
                    parts.append(f'<circle cx="{dx_n:.1f}" cy="{cy + card_h - 14:.1f}" r="8" fill="{fill_d}"/>')
                    parts.append(_text(dx_n, cy + card_h - 10.5, d_lbl, size=9, color=txt_d, anchor="middle", weight=700))
                    dx_n += 19
                # 情绪节拍或简报
                sid = str(getattr(leaf, "scene_id", "") or "")
                wf = (getattr(getattr(session, "step3", None), "world_fills", None) or {}).get(sid)
                beat = ""
                if wf is not None and getattr(wf, "emotion_beats", None):
                    beat = _human(wf.emotion_beats[0], tokens)
                if not beat:
                    beat = _human(getattr(leaf, "delta_brief", ""), tokens)
                if beat and card_h >= 60:
                    parts.append(_text(rx + 20, cy + 44, beat, size=10.5, color=_SOFT_INK, max_units=(rw - 92) / 5.7, max_lines=1))
                # 场景间垂直流向箭头
                if li < len(leaves) - 1 and cy + card_h + card_gap + 20 <= top_y + lane_h - 6:
                    mid_lx = rx + rw / 2
                    parts.append(_arrow(mid_lx, cy + card_h + 2, mid_lx, cy + card_h + card_gap - 3, f"arrow-{b_id}", stroke=col, sw=1.8))

            # 区域间曲线跨泳道转移箭头
            if ri < len(regions) - 1:
                x_from = rx + rw + 2
                x_to = rx + rw + rgap - 3
                y_mid = top_y + 188
                c_offset = -16 if ri % 2 == 0 else 16
                parts.append(
                    _curved_arrow(
                        f"M {x_from:.1f} {y_mid:.1f} C {x_from + rgap * 0.35:.1f} {y_mid + c_offset:.1f}, {x_to - rgap * 0.35:.1f} {y_mid - c_offset:.1f}, {x_to:.1f} {y_mid:.1f}",
                        f"bluearrow-{b_id}", stroke=col, sw=2.4,
                    )
                )

        # 泳道出口虚线连向通关/失败终局节点
        exit_y = 618
        exit_h = 84
        win_x, fail_x, info_x = 36, 418, 800
        parts.append(
            _curved_arrow(
                f"M {36 + rw / 2:.1f} {top_y + lane_h + 2:.1f} Q {36 + rw / 2:.1f} {exit_y - 10:.1f} {win_x + 170:.1f} {exit_y - 2:.1f}",
                f"greenarrow-{b_id}", stroke=_GREEN, sw=2.0, dash="5 4",
            )
        )
        parts.append(
            _curved_arrow(
                f"M {W - 36 - rw / 2:.1f} {top_y + lane_h + 2:.1f} Q {W - 36 - rw / 2:.1f} {exit_y - 10:.1f} {fail_x + 210:.1f} {exit_y - 2:.1f}",
                f"redarrow-{b_id}", stroke=_RED, sw=2.0, dash="5 4",
            )
        )

        # Victory 终局节点
        parts.append(_box(win_x, exit_y, 362, exit_h, fill="#eef6ef", stroke=_GREEN, sw=1.8, rx=12))
        parts.append(_text(win_x + 18, exit_y + 27, "★ 通关 / 胜出出口", size=14.5, weight=800, color=_GREEN))
        parts.append(_text(win_x + 18, exit_y + 52, win_txt, size=12, color="#254430", max_units=52, max_lines=2, line_height=17))

        # Failure 终局节点
        parts.append(_box(fail_x, exit_y, 362, exit_h, fill="#fdf0ec", stroke=_RED, sw=1.8, rx=12))
        parts.append(_text(fail_x + 18, exit_y + 27, "✕ 失败 / 复盘重来", size=14.5, weight=800, color=_RED))
        parts.append(_text(fail_x + 18, exit_y + 52, fail_txt, size=12, color="#5c2a24", max_units=52, max_lines=2, line_height=17))

        # 右侧规模速览节点
        parts.append(_box(info_x, exit_y, 344, exit_h, fill="#fbf9f1", stroke=_LINE, sw=1.5, rx=12))
        parts.append(_text(info_x + 18, exit_y + 27, "路线速览与重开", size=14, weight=800, color=_BLUE))
        parts.append(_pill(info_x + 18, exit_y + 40, 102, 24, f"{len(regions)} 个区域", fill="#eef4fa", stroke="#9bb8d4", text_color=_BLUE, size=11))
        parts.append(_pill(info_x + 128, exit_y + 40, 102, 24, f"{total_scenes} 个场景", fill="#eef6ef", stroke="#9ec3a4", text_color=_GREEN, size=11))
        parts.append(_pill(info_x + 238, exit_y + 40, 88, 24, "快速重来 ↺", fill="#fff8e8", stroke="#d99b43", text_color=_AMBER, size=10.5))
    else:
        # Step 1 兜底：四支柱汇聚流程图
        parts.append(_box(36, 236, W - 72, 466, fill=_PAPER_2, stroke=_LINE, sw=1.8, rx=14))
        parts.append(_text(58, 268, "第 1 步定调汇聚图（冻结骨架后自动展开为区域场景泳道）", size=16.5, weight=800, color=_INK))
        parts.append(_pill(W - 210, 248, 152, 24, "白板预览 · 汇聚中", fill="#fff8e8", stroke="#d99b43", text_color=_AMBER, size=11))

        states = _pillar_states(session)
        specs = [
            ("gameplay", "◆ 玩法", _BLUE, "#eef4fa"),
            ("narrative", "✦ 叙事", _RED, "#fdf0ec"),
            ("art", "◈ 美术", _GREEN, "#eef6ef"),
            ("audio", "♪ 音频", _PURPLE, "#f4eef8"),
        ]
        cw, cgap = 248, 24
        cx0 = (W - (4 * cw + 3 * cgap)) / 2
        hub_x, hub_y, hub_w, hub_h = W / 2 - 140, 492, 280, 62
        for i, (key, zh, col, tint) in enumerate(specs):
            px = cx0 + i * (cw + cgap)
            head, body, tag = _pillar_info(states.get(key), tokens)
            parts.append(_box(px, 294, cw, 146, fill=tint, stroke=col, sw=1.7, rx=12))
            parts.append(_text(px + 14, 322, zh, size=16, weight=800, color=col))
            parts.append(_pill(px + cw - 66, 306, 54, 20, tag, fill="#fffdf6", stroke=col, text_color=col, size=10, sw=1.0))
            parts.append(_text(px + 14, 352, head, size=14, weight=700, color=_INK, max_units=26, max_lines=2, line_height=19))
            parts.append(_text(px + 14, 396, body, size=11.5, color=_SOFT_INK, max_units=28, max_lines=2, line_height=17))
            # 汇聚曲线箭头 → 中心枢纽
            target_x = hub_x + 42 + i * ((hub_w - 84) / 3)
            parts.append(
                _curved_arrow(
                    f"M {px + cw / 2:.1f} 442 C {px + cw / 2:.1f} 468, {target_x:.1f} 464, {target_x:.1f} {hub_y - 4:.1f}",
                    f"arrow-{b_id}", stroke=col, sw=2.1,
                )
            )

        # 中央融合定调枢纽
        parts.append('<g filter="url(#shadow)">')
        parts.append(_box(hub_x, hub_y, hub_w, hub_h, fill="#fff8e8", stroke=_AMBER, sw=2.2, rx=31))
        parts.append("</g>")
        parts.append(_text(W / 2, hub_y + 28, "融合定调枢纽", size=16, weight=800, color=_AMBER, anchor="middle"))
        parts.append(_text(W / 2, hub_y + 47, "统一方向 · 吸收导演批注 · 核对冲突", size=11.5, color=_SOFT_INK, anchor="middle"))

        # 向下指向 Step 2 骨架评审
        parts.append(_arrow(W / 2, hub_y + hub_h + 2, W / 2, 608, f"bluearrow-{b_id}", stroke=_BLUE, sw=2.4))
        parts.append(_box(W / 2 - 150, 612, 300, 56, fill="#eef4fa", stroke=_BLUE, sw=2.0, rx=12))
        parts.append(_text(W / 2, 638, "Step 2 · 骨架评审", size=15.5, weight=800, color=_BLUE, anchor="middle"))
        parts.append(_text(W / 2, 657, "生成模块树、状态表与区域场景动线", size=11.5, color=_SOFT_INK, anchor="middle"))

        # 两侧预览虚线标签
        parts.append(_pill(W / 2 - 336, 626, 152, 26, "← 重点模块分层", fill="#fbf9f1", stroke=_LINE, text_color=_SOFT_INK, size=11, dash="5 3"))
        parts.append(_pill(W / 2 + 184, 626, 152, 26, "区域动线泳道 →", fill="#fbf9f1", stroke=_LINE, text_color=_SOFT_INK, size=11, dash="5 3"))

    # 3. 底部：图例说明 + 导演批注便签
    ny = 720
    parts.append(_box(36, ny, 624, 92, fill="#fbf9f1", stroke="#d5ccb9", sw=1.5, rx=12))
    parts.append(_text(56, ny + 28, "白板动线图例", size=14, weight=800, color=_INK))
    lx_d = 56
    for d_lbl, d_col, d_txt in [("叙", _RED, "需叙事文案"), ("美", _GREEN, "需美术画面"), ("音", _PURPLE, "需音频声景")]:
        parts.append(f'<circle cx="{lx_d + 10}" cy="{ny + 52}" r="9" fill="{d_col}"/>')
        parts.append(_text(lx_d + 10, ny + 56, d_lbl, size=10, color="#fffdf6", anchor="middle", weight=700))
        parts.append(_text(lx_d + 25, ny + 56, d_txt, size=12, color=_SOFT_INK))
        lx_d += 116
    parts.append(_pill(416, ny + 40, 224, 24, "虚线 = 条件分支 / 重开回环", fill="#fffdf6", stroke=_LINE, text_color=_SOFT_INK, size=10.5, dash="5 3"))
    parts.append(_text(56, ny + 79, "胜负出口与场景节拍随 L1 展开设计实时刷新，不代表最终数值。", size=11.5, color=_MUTED))

    notes = _notes(session, limit=1)
    if notes:
        nid, text, stamp = notes[0]
        parts.append(_sticky_note(680, ny, 464, 92, f"导演批注 · {nid}", text, color=_STICKY[2], size=13, max_lines=2, stamp=stamp))
    else:
        parts.append(_sticky_note(680, ny, 464, 92, "导演批注", "想调整关卡节奏、删减区域或改结局？点「我想说」写下意见。", color=_STICKY[2], size=13, max_lines=2))

    subtitle = f"关卡与场景动线拓扑 · 白板设计图 · {_stage_zh(getattr(session, 'stage', ''))}"
    return {
        "id": b_id,
        "title": "白板设计图 · 关卡与场景动线图",
        "subtitle": subtitle,
        "width": W,
        "height": H,
        "svg": _svg_doc(b_id, "白板设计图 · 关卡与场景动线图", subtitle, W, H, "".join(parts)),
    }


def build_design_boards(session: Any) -> List[Dict[str, Any]]:
    """根据当前会话生成三张白板设计图（纯确定性静态 SVG 字符串）。"""
    skel = _skel(session)
    reader = build_reader_payload(session)
    tokens: Dict[str, str] = reader.get("tokens") or {}
    return [
        _board_concept(session, skel, tokens),
        _board_screen(session, skel, tokens),
        _board_flow(session, skel, tokens),
    ]
