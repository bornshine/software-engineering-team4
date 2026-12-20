from __future__ import annotations

"""白板设计图：把 L1 当前讨论结果画成静态 SVG，给人类一眼看到「最后大概长什么样」。

特点：
- 纯确定性 Python 生成（0 Token、无生图依赖、mock 可用），每次随 session 内容实时刷新；
- 三张白板：概念总览 / 首屏画面线框 / 核心循环与场景路线；
- 人类写下的想法与修改意见（session.human_notes）会作为便签画在图上，便于对照和继续修改；
- 输出只用方框、线条、色块、短句和批注，不堆砌玩家看不懂的系统代号。
"""

import html
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .plain_language import humanize_text, short_text

_FONT = "'Microsoft YaHei', 'PingFang SC', 'Noto Sans CJK SC', 'Segoe UI', sans-serif"
_INK = "#1f2328"
_SOFT_INK = "#5b6470"
_PAPER = "#f7f3e8"
_PAPER_2 = "#fffdf6"
_RED = "#b42318"
_BLUE = "#2f5d8a"
_GREEN = "#2f6b45"
_LINE = "#c9c0ae"
_STICKY = ["#f7e3a1", "#cfe3f2", "#dbeacb", "#f3d2c4"]


def _esc(value: Any) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def _units(text: str) -> float:
    total = 0.0
    for ch in str(text or ""):
        total += 2.0 if ord(ch) > 127 else 1.05
    return total


def _wrap(text: Any, max_units: float, max_lines: int = 4, ellipsis: str = "…") -> List[str]:
    """按显示宽度折行（中文约 2 单位），保留可读短句。"""
    raw = str(text if text is not None else "").replace("\r", "").strip()
    if not raw:
        return []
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
        if cur_w + w > max_units and cur:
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
        lines = [raw[: max(1, int(max_units / 2))]]
    # 判断是否还有剩余被截断内容
    consumed = sum(len(line) for line in lines)
    joined_len = sum(1 for _ in "".join(lines))
    if consumed + joined_len < len(raw.replace("\n", "")) and ellipsis:
        if lines[-1].endswith(ellipsis):
            pass
        else:
            while _units(lines[-1] + ellipsis) > max_units and len(lines[-1]) > 1:
                lines[-1] = lines[-1][:-1]
            lines[-1] = lines[-1] + ellipsis
    return lines


def _text(
    x: float,
    y: float,
    content: Any,
    *,
    size: int = 18,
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
    lh = line_height or size * 1.45
    tspans = []
    for i, line in enumerate(lines):
        dy = "0" if i == 0 else f"{lh:.1f}"
        tspans.append(f'<tspan x="{x:.1f}" dy="{dy}">{_esc(line)}</tspan>')
    style = f'font-family:{_FONT};font-size:{size}px;font-weight:{weight};fill:{color}'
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
    sw: float = 2,
    rx: float = 14,
    dash: Optional[str] = None,
    opacity: float = 1.0,
) -> str:
    attrs = f'dasharray="{dash}"' if dash else ""
    return (
        f'<rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h:.1f}" rx="{rx}" ry="{rx}" '
        f'fill="{fill}" fill-opacity="{opacity}" stroke="{stroke}" stroke-width="{sw}" {attrs}/>'
    )


def _line(x1: float, y1: float, x2: float, y2: float, *, stroke: str = _INK, sw: float = 2, dash: Optional[str] = None) -> str:
    d = f'dasharray="{dash}"' if dash else ""
    return f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" stroke="{stroke}" stroke-width="{sw}" stroke-linecap="round" {d}/>'


def _arrow(x1: float, y1: float, x2: float, y2: float, marker: str, *, stroke: str = _INK, sw: float = 2.2, dash: Optional[str] = None) -> str:
    d = f'dasharray="{dash}"' if dash else ""
    return (
        f'<path d="M {x1:.1f} {y1:.1f} L {x2:.1f} {y2:.1f}" fill="none" stroke="{stroke}" '
        f'stroke-width="{sw}" stroke-linecap="round" marker-end="url(#{marker})" {d}/>'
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
    size: int = 15,
    max_lines: int = 3,
    stamp: str = "",
) -> str:
    parts = [
        f'<g filter="url(#shadow)">',
        _box(x, y, w, h, fill=color, stroke="#b59b5c", sw=1.4, rx=4),
        f'<rect x="{x + w - 34:.1f}" y="{y - 8:.1f}" width="34" height="14" fill="#fff8dc" fill-opacity="0.85" rx="2"/>',
        _text(x + 14, y + 27, title, size=14, color="#6b4b1e", weight=700),
    ]
    lines = _wrap(text, max(18, (w - 28) / (size * 0.92)), max_lines)
    if not lines:
        lines = ["（还没有写下补充）"]
    body_start_y = y + 27 + (26 if stamp else 18)
    lh = size * 1.42
    for i, line in enumerate(lines):
        parts.append(_text(x + 14, body_start_y + i * lh, line, size=size, color="#41351f"))
    if stamp:
        parts.append(_text(x + w - 14, y + h - 12, stamp, size=12, color="#8a6a2a", anchor="end"))
    parts.append("</g>")
    return "".join(parts)


def _svg_doc(board_id: str, title: str, subtitle: str, width: int, height: int, body: str) -> str:
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" width="100%" '
        f'role="img" aria-label="{_esc(title)}" style="background:{_PAPER};display:block;border-radius:12px;">'
        f"<title>{_esc(title)}</title>"
        "<defs>"
        f'<marker id="arrow-{board_id}" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">'
        f'<path d="M 0 0 L 10 5 L 0 10 z" fill="{_INK}"/></marker>'
        f'<marker id="redarrow-{board_id}" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">'
        f'<path d="M 0 0 L 10 5 L 0 10 z" fill="{_RED}"/></marker>'
        f'<filter id="shadow" x="-10%" y="-10%" width="125%" height="135%">'
        '<feDropShadow dx="0" dy="3" stdDeviation="3" flood-color="#3b3320" flood-opacity="0.18"/></filter>'
        '<pattern id="dots" width="26" height="26" patternUnits="userSpaceOnUse">'
        f'<circle cx="2" cy="2" r="1" fill="#d9d0be" opacity="0.75"/></pattern>'
        "</defs>"
        f'<rect x="0" y="0" width="{width}" height="{height}" fill="{_PAPER}"/>'
        f'<rect x="0" y="0" width="{width}" height="{height}" fill="url(#dots)"/>'
        f'<rect x="14" y="14" width="{width - 28}" height="{height - 28}" rx="16" fill="none" stroke="#d5ccb9" stroke-width="2" stroke-dasharray="10 8"/>'
        "<header>"
        + _text(36, 54, title, size=27, weight=800, color=_INK)
        + _text(36, 80, subtitle, size=14, color=_SOFT_INK)
        + f'<line x1="36" y1="94" x2="{width - 36}" y2="94" stroke="{_LINE}" stroke-width="1.5" stroke-dasharray="5 6"/>'
        + "</header>"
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


def _pillar_line(st: Any) -> Tuple[str, str]:
    if st is None:
        return "待定", "还没轮到这一维度，先在前面把方向定下来。"
    fusion = getattr(st, "fusion_check", None)
    locked_cards = getattr(st, "locked_cards", None) or []
    if locked_cards:
        title = " + ".join(str(getattr(c, "title", "") or "") for c in locked_cards[:2])
        pitch = getattr(fusion, "synthesized_pitch", "") if fusion else ""
        if not pitch:
            pitch = str(getattr(st, "locked_summary", "") or "")
        return title or "已锁定", pitch or "这一维度已经定调，等待进入整体方案。"
    if fusion is not None:
        return str(getattr(fusion, "synthesized_title", "") or "融合定调预览"), str(getattr(fusion, "synthesized_pitch", "") or "")
    cards = getattr(st, "tray_cards", None) or getattr(st, "cards", None) or []
    if cards:
        return "正在选牌", "已抽到：" + "、".join(str(getattr(c, "title", "") or "") for c in cards[:3])
    return "待抽牌", "等待人类挑出这一维度最想要的方向。"


def _pitch(session: Any, skel: Any) -> str:
    if skel is not None:
        p = str(getattr(getattr(skel, "root", None), "ten_sec_store_pitch", "") or "").strip()
        if p:
            return humanize_text(p)
    for st in getattr(session, "pillar_states", None) or []:
        fusion = getattr(st, "fusion_check", None)
        if fusion and str(getattr(fusion, "synthesized_pitch", "") or "").strip():
            return humanize_text(str(fusion.synthesized_pitch))
    boundary = getattr(session, "boundary", None)
    seed = str(getattr(boundary, "seed_idea", "") or "").strip() if boundary else ""
    if seed:
        return humanize_text(short_text(seed, 140))
    return "还没有写下游戏想法。"


def _core_loop(session: Any, skel: Any) -> str:
    if skel is not None:
        loop = str(getattr(skel, "core_loop_overview", "") or "").strip()
        if loop:
            return humanize_text(loop)
    for st in getattr(session, "pillar_states", None) or []:
        fusion = getattr(st, "fusion_check", None)
        if fusion and str(getattr(fusion, "synthesized_pitch", "") or "").strip():
            return humanize_text(str(fusion.synthesized_pitch))
    return "选牌 → 融合定调 → 冻结双主干树 → 展开系统/场景需求 → 体验体检 → 定稿交接。"


def _copy_sample(session: Any) -> Dict[str, Any]:
    """取 Step 3 已生成的文案（场景标题 / 第一句对白 / 界面提示）做首屏线框中的示例。"""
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
            out["scene"] = ln.replace("【场景标题】", "").strip()
            mode = ""
        elif ln.startswith("【开场简报／旁白】") or ln.startswith("【开场简报/旁白】"):
            out["narration"] = ln.split("】", 1)[-1].strip()
            mode = ""
        elif ln.startswith("【角色对白】"):
            mode = "dialogue"
        elif ln.startswith("【界面与提示文案】"):
            mode = "ui"
        elif ln.startswith("【"):
            mode = ""
        elif ln.startswith("- "):
            body = ln[2:].strip()
            if mode == "dialogue" and not out["dialogue"] and body:
                out["dialogue"] = body
            elif mode == "ui" and not out["ui"] and body:
                out["ui"] = body
    if not out["dialogue"] and out["narration"]:
        out["dialogue"] = out["narration"]
    return out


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


def _board_concept(session: Any, skel: Any) -> Dict[str, Any]:
    W, H = 1180, 800
    b_id = "concept"
    parts: List[str] = []
    parts.append(_box(36, 108, W - 72, 104, fill="#fff8e8", stroke="#d8c79e", sw=2))
    parts.append(_text(54, 138, "一句话说清这是什么游戏", size=14, color=_BLUE, weight=700))
    parts.append(_text(54, 168, _pitch(session, skel), size=21, color=_INK, weight=700, max_units=84, max_lines=2))

    # 四维度定调
    titles = [("gameplay", "玩法", "◆", _BLUE), ("narrative", "叙事", "✦", _RED), ("art", "美术", "◈", _GREEN), ("audio", "音频", "♪", "#7b5a9a")]
    states = _pillar_states(session)
    col_w = (W - 72 - 3 * 16) / 4
    for i, (key, zh, suit, color) in enumerate(titles):
        x = 36 + i * (col_w + 16)
        y = 230
        st = states.get(key)
        head, body = _pillar_line(st)
        parts.append(_box(x, y, col_w, 228, fill=_PAPER_2, stroke=color, sw=1.8, rx=12))
        parts.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{col_w:.1f}" height="42" rx="12" fill="{color}" fill-opacity="0.12"/>')
        parts.append(_text(x + 16, y + 28, f"{suit} {zh}", size=19, weight=800, color=color))
        parts.append(_text(x + 16, y + 72, head, size=17, weight=700, color=_INK, max_units=(col_w - 32) / 9.5, max_lines=2))
        parts.append(_text(x + 16, y + 124, body, size=14, color=_SOFT_INK, max_units=(col_w - 32) / 7.6, max_lines=5, line_height=20))

    # 核心循环
    parts.append(_box(36, 478, 720, 158, fill=_PAPER_2, stroke=_LINE, sw=2))
    parts.append(_text(56, 508, "一局怎么走（核心循环）", size=17, weight=800, color=_INK))
    parts.append(_text(56, 538, _core_loop(session, skel), size=16, color="#333a42", max_units=82, max_lines=3, line_height=25))
    parts.append(_text(56, 614, "先让玩家看懂局势，再做选择，立刻看到后果。", size=14, color=_BLUE, italic=True))

    # 硬规则小便签
    parts.append(_box(776, 478, 368, 158, fill="#eef4ee", stroke="#b9cdb8", sw=1.8))
    parts.append(_text(794, 508, "白板上的硬规矩", size=17, weight=800, color=_GREEN))
    rules = [
        "只留此刻判断/行动必需的信息",
        "同屏只突出一个行动焦点，短词优先",
        "关键判定 / 读条永不被遮挡",
        "看不懂、用不上的信息一律删掉",
    ]
    ry = 536
    for r in rules:
        parts.append(_text(794, ry, "• " + r, size=13.5, color="#33473a", max_units=46, max_lines=1))
        ry += 24

    # 导演批注便签
    notes = _notes(session, limit=2)
    ny = 652
    if not notes:
        parts.append(_sticky_note(36, ny, 340, 110, "导演批注", "还没有写下补充。点页面上的「我想说」，随时写下新想法或要改的地方。", color=_STICKY[0], max_lines=3))
    else:
        for i, (nid, text, stamp) in enumerate(notes[:1]):
            parts.append(_sticky_note(36, ny, 340, 110, f"导演批注 · {nid}", text, color=_STICKY[i % len(_STICKY)], max_lines=3, stamp=stamp))
    parts.append(_box(396, 652, 748, 110, fill="#fbf9f1", stroke="#d7cdb8", dash="7 5"))
    parts.append(_text(416, 682, "怎么继续改这张图", size=15, weight=700, color=_BLUE))
    parts.append(_text(416, 708, "在「我想说」里写下想改的地方（例如主角设定、玩法重心、界面感觉、画面气质）。L1 会在下一步融合 / 合稿 / 重出设计图时照你的话调整，旧版本仍可对照。", size=14, color=_SOFT_INK, max_units=76, max_lines=2, line_height=21))

    subtitle = f"概念总览 · 根据当前 L1 讨论实时生成 · {_stage_zh(getattr(session, 'stage', ''))}"
    return {"id": b_id, "title": "白板设计图 · 概念总览", "subtitle": subtitle, "width": W, "height": H,
            "svg": _svg_doc(b_id, "白板设计图 · 概念总览", subtitle, W, H, "".join(parts))}


def _board_screen(session: Any, skel: Any) -> Dict[str, Any]:
    W, H = 1180, 820
    b_id = "screen"
    parts: List[str] = []
    copy = _copy_sample(session)
    # 画面主角 / 当前玩法卡
    states = _pillar_states(session)
    gp = states.get("gameplay")
    gp_head, _ = _pillar_line(gp)
    scene_title = copy.get("scene") or ""
    if not scene_title and skel is not None:
        leaves = [l for r in (getattr(skel, "world_regions", None) or []) for l in (getattr(r, "leaves", None) or [])]
        if leaves:
            scene_title = str(getattr(leaves[0], "title", "") or "")
    if not scene_title:
        scene_title = gp_head or "首屏画面方向"
    dialogue = copy.get("dialogue") or copy.get("narration") or "（台词待 Step 3 文案补齐）"
    ui_tip = copy.get("ui") or "目标提示：看清局势，完成目标"
    if "：" in ui_tip:
        ui_tip = ui_tip.split("：", 1)[1]
    ui_tip = short_text(humanize_text(ui_tip), 18)

    # 白板屏幕外框
    parts.append(_box(56, 112, 812, 612, fill="#e9e2d2", stroke=_INK, sw=2.4, rx=18))
    parts.append(_box(72, 128, 780, 580, fill="#fffdf7", stroke="#8f8878", sw=1.6, rx=10))
    # 顶栏（纯图标 HUD）
    parts.append(_box(96, 150, 732, 50, fill="#f1ecdf", stroke="#bdb5a3", sw=1.3, rx=10, dash="6 4"))
    for i in range(4):
        ix = 118 + i * 42
        parts.append(f'<rect x="{ix}" y="162" width="26" height="26" rx="7" fill="none" stroke="{_INK}" stroke-width="2"/>')
        parts.append(_text(ix + 13, 185, ["◇", "✦", "◈", "♪"][i], size=16, color=_INK, anchor="middle", weight=700))
    parts.append(_text(404, 182, "顶栏：纯图标，只放此刻必须看的少量状态", size=15, color=_SOFT_INK, anchor="middle"))
    parts.append(f'<rect x="714" y="162" width="92" height="26" rx="13" fill="none" stroke="{_RED}" stroke-width="2" stroke-dasharray="4 3"/>')
    parts.append(_text(760, 181, "暂 / 续", size=13, color=_RED, anchor="middle", weight=700))

    # 主画面草图区
    parts.append(_box(96, 216, 536, 316, fill="#fbf7ec", stroke="#b8b09e", sw=1.5, rx=10))
    parts.append(_text(116, 246, "核心画面（白板示意）", size=15, weight=700, color=_BLUE))
    parts.append(_text(116, 280, scene_title, size=24, weight=800, color=_INK, max_units=26, max_lines=2))
    _head, gp_body = _pillar_line(gp)
    parts.append(_text(116, 340, gp_body or "玩家在这一屏主要做什么：观察局势 → 做出关键判断 → 承担后果。", size=15, color="#3c444d", max_units=42, max_lines=3, line_height=22))
    # 简单角色/场景剪影
    parts.append(f'<circle cx="166" cy="438" r="24" fill="#3d4650" opacity="0.82"/>')
    parts.append(f'<rect x="128" y="462" width="76" height="50" rx="18" fill="#3d4650" opacity="0.82"/>')
    parts.append(_text(166, 532, "主角 / 核心操作", size=13, color=_SOFT_INK, anchor="middle"))
    parts.append(f'<rect x="416" y="398" width="128" height="90" rx="10" fill="none" stroke="{_INK}" stroke-width="2.2" stroke-dasharray="8 5"/>')
    parts.append(_text(480, 436, "关键判定区", size=16, weight=700, color=_INK, anchor="middle"))
    parts.append(_text(480, 462, "读条 / 时机", size=14, color=_SOFT_INK, anchor="middle"))
    parts.append(_arrow(200, 440, 408, 440, f"arrow-{b_id}", stroke=_INK, sw=2.4))
    parts.append(_text(304, 428, "玩家操作 → 即时反馈", size=14, color=_INK, anchor="middle", weight=700))
    # 侧边Tab提示
    parts.append(_box(654, 216, 174, 316, fill="#f4f0e4", stroke="#bdb5a3", sw=1.4, rx=10, dash="6 4"))
    parts.append(_text(672, 246, "战法卷轴 / 提示（Tab）", size=14, weight=700, color=_BLUE))
    for j, label in enumerate(["① 怎么走", "② 怎么判断", "③ 失败原因", "④ 再来一局"]):
        parts.append(_box(672, 266 + j * 56, 138, 40, fill="#fffdf7", stroke="#d4ccb9", sw=1.2, rx=8))
        parts.append(_text(686, 292 + j * 56, label, size=14, color="#333a42"))
    parts.append(_text(672, 506, "机制收进卷轴，不铺满战场", size=12.5, color=_SOFT_INK, max_units=18, max_lines=2))

    # 底部教学 / 简报 / 对白
    parts.append(_box(96, 552, 732, 132, fill="#f7f2e6", stroke="#bdb5a3", sw=1.4, rx=10))
    parts.append(_box(114, 570, 330, 42, fill="#fffdf7", stroke=_BLUE, sw=1.4, rx=21))
    parts.append(_text(132, 597, f"目标 / 教学：{ui_tip}", size=15, color=_BLUE, weight=700, max_units=34))
    parts.append(_text(462, 590, "角色对白（极短句）", size=13, color=_SOFT_INK, weight=700))
    parts.append(_box(462, 600, 348, 36, fill="#fffdf7", stroke="#cfc6b4", sw=1.2, rx=8))
    parts.append(_text(476, 625, dialogue, size=16, color=_INK, max_units=34, max_lines=1))
    parts.append(_text(114, 654, "同一时间只教一个新操作；简报 / 旁白 / 提示都按精简硬规则来，宁少勿多。", size=14, color=_SOFT_INK, max_units=60))

    # 右侧批注箭头
    ann = [
        ("① 关键判定 / 读条区", "永远不被浮字、批注、印章、转场或装饰遮挡。", 294),
        ("② 同屏信息预算", "只留玩家此刻做判断必需的内容；同一屏一个行动焦点。", 432),
        ("③ 目标 / 教学提示", "图标或短词说清，不出现系统代号与玩家看不懂的解释。", 570),
        ("④ 角色对白", "短句、有画面感、带说话人；不把规则说明写成台词。", 690),
    ]
    for label, desc, yy in ann:
        parts.append(_box(892, yy, 250, 100, fill="#fff7f5", stroke=_RED, sw=1.5, rx=10, dash="6 4"))
        parts.append(_text(910, yy + 26, label, size=15, weight=800, color=_RED))
        parts.append(_text(910, yy + 54, desc, size=13.5, color="#5c2a24", max_units=30, max_lines=3, line_height=19))
    parts.append(_arrow(888, 344, 640, 344, f"redarrow-{b_id}", stroke=_RED, sw=2, dash="5 4"))
    parts.append(_arrow(888, 482, 650, 482, f"redarrow-{b_id}", stroke=_RED, sw=2, dash="5 4"))
    parts.append(_arrow(888, 620, 436, 592, f"redarrow-{b_id}", stroke=_RED, sw=2, dash="5 4"))
    parts.append(_arrow(888, 736, 810, 640, f"redarrow-{b_id}", stroke=_RED, sw=2, dash="5 4"))

    # 左下角导演批注
    notes = _notes(session, limit=1)
    if notes:
        nid, text, stamp = notes[0]
        parts.append(_sticky_note(56, 738, 440, 66, f"导演批注 · {nid}", text, color=_STICKY[1], max_lines=1, stamp=stamp))
    else:
        parts.append(_text(56, 764, "画面仅为白板草图，用来看结构 / 信息层级和气质；想改什么，随时点「我想说」。", size=13.5, color=_SOFT_INK, max_units=68))

    subtitle = f"首屏 / 核心画面线框 · 白板草图 · {_stage_zh(getattr(session, 'stage', ''))}"
    return {"id": b_id, "title": "白板设计图 · 首屏画面线框", "subtitle": subtitle, "width": W, "height": H,
            "svg": _svg_doc(b_id, "白板设计图 · 首屏画面线框", subtitle, W, H, "".join(parts))}


def _loop_steps(loop_text: str) -> List[str]:
    raw = humanize_text(loop_text or "")
    chunks: List[str] = []
    for sep in ("→", "，", "；", "\n"):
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


def _shorten(text: str, n: int) -> str:
    t = str(text or "").strip()
    return t if len(t) <= n else t[: n - 1] + "…"


def _board_flow(session: Any, skel: Any) -> Dict[str, Any]:
    W, H = 1180, 820
    b_id = "flow"
    parts: List[str] = []
    loop = _core_loop(session, skel)
    steps = _loop_steps(loop)
    n = len(steps)
    gap = 24
    box_w = (W - 72 - (n - 1) * gap) / n
    for i, step in enumerate(steps):
        x = 36 + i * (box_w + gap)
        parts.append(_box(x, 118, box_w, 82, fill=["#eef4ee", "#fff8e8", "#f2ecf8", "#eaf2f8", "#fdf0ec"][i % 5], stroke=_LINE, sw=1.8, rx=12))
        parts.append(_text(x + box_w / 2, 150, f"0{i + 1} · {step}", size=16, weight=800, color=_INK, anchor="middle", max_units=(box_w - 20) / 8.5, max_lines=2))
        if i < n - 1:
            parts.append(_arrow(x + box_w + 4, 158, x + box_w + gap - 5, 158, f"arrow-{b_id}", sw=2.4))

    # 场景路线
    regions = list(getattr(skel, "world_regions", None) or []) if skel is not None else []
    if regions:
        regions = regions[:4]
        rgap = 22
        rw = (W - 72 - (len(regions) - 1) * rgap) / len(regions)
        top_y = 244
        for ri, region in enumerate(regions):
            x = 36 + ri * (rw + rgap)
            leaves = list(getattr(region, "leaves", None) or [])
            parts.append(_box(x, top_y, rw, 436, fill=_PAPER_2, stroke=_BLUE, sw=1.8, rx=14))
            parts.append(f'<rect x="{x:.1f}" y="{top_y:.1f}" width="{rw:.1f}" height="44" rx="14" fill="{_BLUE}" fill-opacity="0.1"/>')
            parts.append(_text(x + 16, top_y + 29, f"区域 {ri + 1} · {getattr(region, 'title', '') or '未命名区域'}", size=17, weight=800, color=_BLUE, max_units=(rw - 32) / 9.5, max_lines=1))
            leaf_count = max(len(leaves), 1)
            area_y = top_y + 58
            area_h = 360
            cell_h = max(46, min(96, (area_h - (leaf_count - 1) * 12) / leaf_count))
            for li, leaf in enumerate(leaves):
                ly = area_y + li * (cell_h + 12)
                parts.append(_box(x + 14, ly, rw - 28, cell_h, fill="#fbf9f1", stroke="#cfc6b4", sw=1.4, rx=10))
                sid = str(getattr(leaf, "scene_id", "") or "")
                wf = (getattr(getattr(session, "step3", None), "world_fills", None) or {}).get(sid)
                beat = ""
                if wf is not None and getattr(wf, "emotion_beats", None):
                    beat = str(wf.emotion_beats[0])
                if not beat:
                    beat = str(getattr(leaf, "delta_brief", "") or "")
                title = str(getattr(leaf, "title", "") or f"场景 {li + 1}")
                parts.append(_text(x + 26, ly + 25, f"{li + 1}. {title}", size=14.5, weight=700, color=_INK, max_units=(rw - 52) / 7.5, max_lines=1))
                if cell_h >= 64 and beat:
                    parts.append(_text(x + 26, ly + 46, humanize_text(beat), size=12.5, color=_SOFT_INK, max_units=(rw - 52) / 6.8, max_lines=max(1, int((cell_h - 36) / 18))))
            if ri < len(regions) - 1:
                parts.append(_arrow(x + rw + 4, top_y + 220, x + rw + rgap - 5, top_y + 220, f"arrow-{b_id}", sw=2.4))
        # 底部胜负 / 重开提示
        parts.append(_box(36, 700, 730, 78, fill="#fbf4ef", stroke="#d8b7a8", sw=1.5, rx=12))
        parts.append(_text(54, 728, "输赢都要说人话", size=16, weight=800, color=_RED))
        parts.append(_text(54, 756, "失败时指出错在哪一步（不是含糊说运气）；结算与重开流程短、清楚、能马上再来一局。", size=14, color="#5c3a2e", max_units=62, max_lines=2, line_height=20))
    else:
        # Step 1 尚无骨架：画卡片融合路线
        parts.append(_box(36, 244, W - 72, 440, fill=_PAPER_2, stroke=_LINE, sw=1.8, rx=14))
        parts.append(_text(56, 282, "目前还在第 1 步选牌 / 融合阶段", size=18, weight=800, color=_INK))
        states = _pillar_states(session)
        px = 56
        for key, zh, color in [("gameplay", "玩法", _BLUE), ("narrative", "叙事", _RED), ("art", "美术", _GREEN), ("audio", "音频", "#7b5a9a")]:
            st = states.get(key)
            head, body = _pillar_line(st)
            parts.append(_box(px, 316, 250, 190, fill="#fbf9f1", stroke=color, sw=1.7, rx=12))
            parts.append(_text(px + 16, 348, zh, size=18, weight=800, color=color))
            parts.append(_text(px + 16, 382, head, size=15.5, weight=700, color=_INK, max_units=17, max_lines=2))
            parts.append(_text(px + 16, 428, body, size=13.5, color=_SOFT_INK, max_units=19, max_lines=4, line_height=19))
            px += 274
        parts.append(_text(56, 566, "两张以上卡融合后，人类可以随时写下新想法（「我想说」）；L1 会带着你的话重新融合，并刷新右边的白板设计图。", size=15, color=_SOFT_INK, max_units=90, max_lines=2, line_height=23))
        parts.append(_arrow(W - 110, 530, W - 110, 620, f"arrow-{b_id}", sw=2.4))
        parts.append(_box(W - 250, 632, 214, 46, fill="#fff8e8", stroke="#d8c79e", sw=1.6, rx=10))
        parts.append(_text(W - 143, 661, "进入 Step 2 骨架评审 →", size=14, weight=700, color=_INK, anchor="middle"))

    notes = _notes(session, limit=1)
    if notes:
        nid, text, stamp = notes[0]
        parts.append(_sticky_note(786, 700, 358, 78, f"导演批注 · {nid}", text, color=_STICKY[0], max_lines=1, stamp=stamp))
    else:
        parts.append(_box(786, 700, 358, 78, fill="#fbf9f1", stroke="#d7cdb8", dash="6 4", rx=10))
        parts.append(_text(804, 728, "没有批注时，这张图就是当前方案的路线图。", size=14, color=_SOFT_INK, max_units=36, max_lines=1))
        parts.append(_text(804, 754, "想改路线？在「我想说」里写下你的想法。", size=14, color=_BLUE, weight=700, max_units=36, max_lines=1))

    subtitle = f"核心循环与场景路线 · 白板设计图 · {_stage_zh(getattr(session, 'stage', ''))}"
    return {"id": b_id, "title": "白板设计图 · 核心循环与场景路线", "subtitle": subtitle, "width": W, "height": H,
            "svg": _svg_doc(b_id, "白板设计图 · 核心循环与场景路线", subtitle, W, H, "".join(parts))}


def build_design_boards(session: Any) -> List[Dict[str, Any]]:
    """根据当前会话生成三张白板设计图（静态 SVG 字符串）。"""
    skel = _skel(session)
    return [
        _board_concept(session, skel),
        _board_screen(session, skel),
        _board_flow(session, skel),
    ]
