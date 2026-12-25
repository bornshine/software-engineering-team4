"""真实入口契约（real-entry/v1）：稳定可观测的发布入口约定，单一事实源。

背景（12_20 API 测试报告 F18）：发布合同 ``html_cases`` 是运营手写的占位
猜测（``click #start-button`` / ``observe #game-state``），而真实产物
``game/index.html`` 只有 canvas/#hud/data-input 按钮、``main.js`` 没有
playing/won 状态字面量，QA-FINAL 真实入口门因此必然失败、未 RELEASED。
根源是生产者与发布门之间没有事先约定的稳定入口/观测面。

本模块把约定写成契约，供三方共用同一口径，禁止各写一份：

- 生产者提示词（``se_contracts.context`` 的 TECH/INTEG 段）引用
  :func:`html_entry_contract_prompt` / :func:`godot_entry_contract_prompt`；
- 发布合同默认值由 :func:`default_html_cases` 生成（与契约对齐，
  不由产物 DOM 反推；仍须经运营审批写入发布合同，不自动注入）；
- 确定性检查 :func:`check_html_entry_contract` /
  :func:`check_godot_entry_contract` 扫描产物源码，缺入口/缺状态节点/
  状态值不合法时给出可执行的修复错误，发布门据此 fail-fast 并指向契约。

契约本体：

HTML（html5-web / web-canvas-ts）
    - 可点击主入口：``<button data-testid="game-start" type="button">``
      真实可见、有尺寸、玩家可点；点击必须驱动真实核心玩法推进，
      禁止只翻状态造假，禁止隐藏/占位。
    - 状态节点：``<output data-testid="game-state"
      data-game-state="playing"></output>``；``data-game-state`` 只能取
      :data:`ENTRY_STATES`（可带 ``:`` 后缀，如 ``playing:1``），初始
      必须 ``playing``，每次状态变化同步更新该属性，终局为
      ``won``/``lost``。
    - 不得改用自创 id/选择器替代上述 testid。

Godot（godot4-2d）
    - 主场景根节点脚本暴露 ``var se_state: String``（或
      ``func se_get_state() -> String``），取值同上，初始 ``playing``，
      终局 ``won``/``lost``；
    - ``func se_drive(action: String) -> void`` 执行命名核心交互，
      必须驱动真实玩法逻辑使 ``se_state`` 随之变化。

确定性检查只证明契约面存在且状态词表合法，不证明玩法真实；
真实浏览器点击 / Godot 无头运行的入口门仍是发布证据，不可替代。
"""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Dict, List, Mapping, Union

ENTRY_CONTRACT_VERSION = "real-entry/v1"

#: 入口状态词表（HTML data-game-state 与 Godot se_state 共用）。
#: 新产物只允许精确取这 5 个值，禁止拼 ``:后缀``；业务阶段（如 day1/night）
#: 统一另写 ``data-game-phase``（HTML）或 ``se_phase``（Godot）。
ENTRY_STATES = ("ready", "playing", "paused", "won", "lost")
ENTRY_INITIAL_STATE = "playing"
ENTRY_TERMINAL_STATES = ("won", "lost")

HTML_START_TESTID = "game-start"
HTML_STATE_TESTID = "game-state"
HTML_STATE_ATTRIBUTE = "data-game-state"
HTML_PHASE_ATTRIBUTE = "data-game-phase"
HTML_START_SELECTOR = f'[data-testid="{HTML_START_TESTID}"]'
HTML_STATE_SELECTOR = f'[data-testid="{HTML_STATE_TESTID}"]'

GODOT_STATE_MEMBER = "se_state"
GODOT_STATE_GETTER = "se_get_state"
GODOT_DRIVE_METHOD = "se_drive"
GODOT_PHASE_MEMBER = "se_phase"


def is_legal_entry_state(value: object, *, allow_suffix: bool = True) -> bool:
    """状态值是否合法。

    ``allow_suffix=True``（缺省）向后兼容历史测试与旧产物：允许
    ``playing:1`` 式后缀（冒号前必须在词表内）；``allow_suffix=False``
    要求精确等于 :data:`ENTRY_STATES` 之一（新产物与严格静态门口径）。
    """
    if not isinstance(value, str) or not value:
        return False
    if allow_suffix:
        return value.split(":", 1)[0] in ENTRY_STATES
    return value in ENTRY_STATES


def default_html_cases() -> List[Dict[str, object]]:
    """发布合同 ``html_cases`` 的契约对齐默认值（深拷贝，调用方可自由改）。

    与契约同源生成，不由产物 DOM 反推：点击 ``game-start`` 入口，
    断言 ``game-state`` 节点的 ``data-game-state`` 由 ``playing``
    变为终局 ``won``。核心玩法需多次点击推进的游戏，运营审批时按
    同一选择器把步骤展开为多步即可，不得改用产物自创选择器。
    本函数只生成候选默认值；写入发布合同仍走运营审批，不自动注入
    （自动注入会改变合同 identity 并绕过人工关口）。
    """
    return copy.deepcopy([
        {
            "id": "real-entry-outcome",
            "steps": [
                {
                    "id": "click-game-start",
                    "click": HTML_START_SELECTOR,
                    "selector": HTML_STATE_SELECTOR,
                    "attribute": HTML_STATE_ATTRIBUTE,
                    "before": ENTRY_INITIAL_STATE,
                    "after": "won",
                    "outcome": "win",
                }
            ],
        }
    ])


def html_entry_contract_prompt() -> str:
    """HTML 生产者（TECH 骨架 / INTEG 联调）强制入口契约提示词。"""
    return (
        f"【真实入口契约 {ENTRY_CONTRACT_VERSION}（发布硬门，缺一不可）】"
        f'game/index.html 必须含可点击主入口 <button data-testid="{HTML_START_TESTID}" '
        'type="button">开始</button>（真实可见、有尺寸、玩家可点，禁止隐藏或占位）'
        f'与状态节点 <output data-testid="{HTML_STATE_TESTID}" '
        f'{HTML_STATE_ATTRIBUTE}="{ENTRY_INITIAL_STATE}"></output>；'
        f"{HTML_STATE_ATTRIBUTE} 只允许精确取 {'/'.join(ENTRY_STATES)} 这 5 个值"
        "（禁止拼接 :后缀），初始必须精确为 playing，每次状态变化必须同步更新"
        "该属性（如 stateNode.dataset.gameState = nextState），到达终局时必须精确为 "
        f"{'/'.join(ENTRY_TERMINAL_STATES)}。"
        f"严禁把 day/night 等业务阶段名或 :后缀直接写入 {HTML_STATE_ATTRIBUTE}："
        f"业务阶段统一另写 {HTML_PHASE_ATTRIBUTE}（如 "
        f'<output {HTML_PHASE_ATTRIBUTE}="day1">），{HTML_STATE_ATTRIBUTE} 只表达'
        "上述精确状态；首次渲染后必须保持 playing 直到核心玩法真实推进到新状态。"
        f"点击 {HTML_START_TESTID} 必须驱动真实核心玩法推进（禁止只翻状态造假，"
        "禁止点击处理里不读状态/不调核心逻辑直接硬写终局字面量）；"
        "若核心玩法需多次点击推进，保持该按钮可重复点击并在每次点击后更新状态。"
        f"发布门将用真实浏览器点击 {HTML_START_SELECTOR} 并断言 "
        f"{HTML_STATE_SELECTOR} 的 {HTML_STATE_ATTRIBUTE} 由 playing 变为 won；"
        "不得改用自创 id/选择器替代上述 testid，联调时也不得删除或改名这两个节点。"
    )


def godot_entry_contract_prompt() -> str:
    """Godot 生产者（TECH 骨架 / INTEG 联调）强制入口契约提示词。"""
    return (
        f"【真实入口契约 {ENTRY_CONTRACT_VERSION}（发布硬门，缺一不可）】"
        "主场景根节点脚本必须暴露 var se_state: String（或 func se_get_state() -> String）"
        f"作为当前可观测状态，取值只允许精确为 {'/'.join(ENTRY_STATES)} 这 5 个值"
        "（禁止拼接 :后缀），初始必须精确为 playing，到达终局时必须精确为 "
        f"{'/'.join(ENTRY_TERMINAL_STATES)}；业务阶段（如 day1/night）统一另写 "
        f"var se_phase: String（或 {GODOT_PHASE_MEMBER} 字段），禁止写入 se_state；"
        "并暴露 func se_drive(action: String) -> void 执行命名核心交互，"
        "必须驱动真实玩法逻辑使 se_state 随之变化（禁止只翻状态变量造假）。"
        "发布门将无头导入工程、实例化主场景、逐步调用 se_drive 并断言 "
        "se_state 由 playing 变为 won；联调时不得删除或改名 se_state/se_drive。"
    )


def entry_contract_prompt(engine_plugin_id: object = None) -> str:
    """按引擎取入口契约提示词；引擎未知时两套都给（INTEG 兜底）。"""
    engine = str(engine_plugin_id or "").strip().lower()
    if "godot" in engine:
        return godot_entry_contract_prompt()
    if engine:
        return html_entry_contract_prompt()
    return html_entry_contract_prompt() + godot_entry_contract_prompt()


# ---------------------------------------------------------------------------
# 确定性检查：扫描产物源码，错误信息可直接照着修
# ---------------------------------------------------------------------------

SourceLike = Union[Mapping[str, str], str, Path]

_SKIP_DIR_PARTS = {"node_modules", ".godot", "__pycache__", "tests", "test"}
_TEXT_SUFFIXES = {".html", ".htm", ".js", ".mjs", ".ts", ".tsx", ".gd", ".json"}


def _collect_files(source: SourceLike) -> Dict[str, str]:
    """把 mapping 或目录（checkout 根或 game/ 本身）收成 {posix路径: 文本}。

    测试目录与生成目录不算产物证据：testid 只出现在测试里不等于
    游戏入口实现了契约。
    """
    files: Dict[str, str] = {}
    if isinstance(source, Mapping):
        items = [(str(k).replace("\\", "/"), str(v)) for k, v in source.items()]
    else:
        root = Path(source)
        game = root / "game"
        base = game if game.is_dir() else root
        items = []
        if base.is_dir():
            for path in sorted(base.rglob("*")):
                if not path.is_file() or path.suffix.lower() not in _TEXT_SUFFIXES:
                    continue
                rel = path.relative_to(base).as_posix()
                try:
                    items.append((f"game/{rel}", path.read_text(
                        encoding="utf-8", errors="replace")))
                except OSError:
                    continue
    for rel, text in items:
        parts = [p for p in rel.split("/") if p not in ("", ".")]
        if any(part in _SKIP_DIR_PARTS for part in parts[:-1]):
            continue
        if parts and (".test." in parts[-1] or parts[-1].endswith("_test.gd")):
            continue
        files["/".join(parts)] = text
    return files


def _tag_with_testid(html: str, testid: str):
    """返回带指定 data-testid 的开标签 (tag, attrs文本)，找不到返回 None。"""
    pattern = re.compile(
        r"<([A-Za-z][\w-]*)\b([^>]*\bdata-testid\s*=\s*[\"']"
        + re.escape(testid) + r"[\"'][^>]*)>",
        re.IGNORECASE,
    )
    match = pattern.search(html)
    return (match.group(1).lower(), match.group(2)) if match else None


def _js_creates_testid(script: str, testid: str) -> bool:
    """脚本是否动态创建带该 testid 的节点（setAttribute/dataset/innerHTML）。"""
    quoted = r"[\"'`]" + re.escape(testid) + r"[\"'`]"
    return bool(
        re.search(r"setAttribute\(\s*[\"']data-testid[\"']\s*,\s*" + quoted, script)
        or re.search(r"\.dataset\.testid\s*=\s*" + quoted, script)
        # innerHTML 造节点须带标签上下文；querySelector('[data-testid=...]')
        # 只是引用选择器，不算创建了节点（F18 误判教训）。
        or re.search(r"<[A-Za-z][^>]*data-testid\s*=\s*[\"']"
                     + re.escape(testid) + r"[\"']", script)
    )


def _state_literal_assignments(script: str) -> List[str]:
    """脚本里给 data-game-state 赋的字面量（dataset.gameState/setAttribute）。"""
    values = re.findall(
        r"\.dataset\.gameState\s*=\s*[\"'`]([^\"'`]+)[\"'`]", script)
    values += re.findall(
        r"setAttribute\(\s*[\"']data-game-state[\"']\s*,\s*[\"'`]([^\"'`]+)[\"'`]",
        script)
    return values


def _has_dynamic_state_setter(script: str) -> bool:
    return bool(
        re.search(r"\.dataset\.gameState\s*=", script)
        or re.search(r"setAttribute\(\s*[\"']data-game-state[\"']\s*,", script)
    )


def _click_handler_bodies(script: str) -> List[str]:
    """提取 addEventListener('click', ...) 回调的 {...} 函数体（轻量括号配对）。"""
    bodies: List[str] = []
    for match in re.finditer(r"addEventListener\(\s*[\"']click[\"']\s*,", script):
        tail = script[match.end():]
        brace = tail.find("{")
        if brace == -1 or brace > 400:
            continue
        depth = 0
        end = -1
        for idx in range(brace, len(tail)):
            if tail[idx] == "{":
                depth += 1
            elif tail[idx] == "}":
                depth -= 1
                if depth == 0:
                    end = idx
                    break
        if end > brace:
            bodies.append(tail[brace + 1:end])
    return bodies


def _direct_terminal_shortcut(script: str) -> bool:
    """检测“点击处理未读状态/未调核心、直接硬写 dataset.gameState='won'”的空壳造假。"""
    direct_patterns = (
        r"(?:[A-Za-z_$][\w$]*\s*\.\s*)?dataset\.gameState\s*=\s*"
        r"[\"'`](?:won|lost)[\"'`]\s*;?",
        r"(?:[A-Za-z_$][\w$]*\s*\.\s*)?setAttribute\(\s*[\"']data-game-state[\"']\s*,\s*"
        r"[\"'`](?:won|lost)[\"'`]\s*\)\s*;?",
    )
    for body in _click_handler_bodies(script):
        cleaned = re.sub(r"//[^\n]*|/\*.*?\*/", "", body, flags=re.S).strip()
        if not cleaned:
            continue
        matched_any = False
        remainder = cleaned
        for pattern in direct_patterns:
            remainder, count = re.subn(pattern, "", remainder)
            if count:
                matched_any = True
        if matched_any and not remainder.strip(" ;\n\t{}"):
            return True
    return False


def _godot_direct_terminal_shortcut(script: str) -> bool:
    """检测 se_drive 函数体只直接写 se_state = "won"/"lost"（无真实逻辑）。"""
    match = re.search(
        r"(?ms)^\s*func\s+se_drive\s*\([^)]*\)[^:\n]*:\s*\n(.*?)(?=^\s*(?:static\s+)?func\s|\Z)",
        script,
    )
    if not match:
        return False
    body_lines: List[str] = []
    for line in match.group(1).splitlines():
        cleaned = line.split("#", 1)[0].strip()
        if cleaned:
            body_lines.append(cleaned)
    if not body_lines:
        return False
    return all(
        re.fullmatch(r"se_state\s*=\s*[\"'](?:won|lost)[\"']", line)
        for line in body_lines
    )


def check_html_entry_contract(
    source: SourceLike,
    *,
    strict_exact_state: bool = False,
    strict_anti_cheat: bool = False,
) -> List[str]:
    """确定性检查 HTML 产物是否满足真实入口契约；返回错误列表（空=通过）。

    ``source`` 可为 {路径: 文本} 映射，或 checkout 根 / game 目录。
    每条错误都点名缺哪个 testid/属性/状态值并给出修复写法。
    ``strict_exact_state=True`` 启用新产物口径：``data-game-state`` 只允许
    精确 5 值，拒绝 ``:后缀``，业务阶段另写 ``data-game-phase``。
    ``strict_anti_cheat=True`` 额外拦截“点击处理直接硬写终局字面量”的空壳造假。
    """
    files = _collect_files(source)
    errors: List[str] = []
    allow_suffix = not strict_exact_state
    html_files = {p: t for p, t in files.items()
                  if p.lower().endswith((".html", ".htm"))}
    script_files = {p: t for p, t in files.items()
                    if p.lower().endswith((".js", ".mjs", ".ts", ".tsx"))}
    index = next((t for p, t in html_files.items()
                  if p.endswith("index.html")), "")
    if not index:
        errors.append(
            "缺真实入口页 game/index.html：发布门从该页进入，"
            f'页面须含 <button data-testid="{HTML_START_TESTID}" type="button"> 与 '
            f'<output data-testid="{HTML_STATE_TESTID}" '
            f'{HTML_STATE_ATTRIBUTE}="{ENTRY_INITIAL_STATE}"></output>。')
    html_all = "\n".join(html_files.values())
    # 内联 <script> 与外部脚本同等对待：接线/状态更新可写在任一处。
    script_all = "\n".join([*script_files.values(), html_all])

    # 1) 可点击主入口
    start_tag = _tag_with_testid(html_all, HTML_START_TESTID)
    start_created = _js_creates_testid(script_all, HTML_START_TESTID)
    if start_tag is None and not start_created:
        errors.append(
            f'缺可点击主入口 data-testid="{HTML_START_TESTID}"：在 game/index.html '
            f'加入真实可见的 <button data-testid="{HTML_START_TESTID}" '
            'type="button">开始</button> 并接线到真实核心玩法；'
            "自创 id（如 #start-button）不能替代契约 testid。")
    elif start_tag is not None:
        tag, attrs = start_tag
        clickable = (
            tag in ("button", "a", "input")
            or re.search(r"role\s*=\s*[\"']button[\"']", attrs)
            or "onclick" in attrs
        )
        if not clickable:
            errors.append(
                f'data-testid="{HTML_START_TESTID}" 挂在不可点击的 <{tag}> 上：'
                '改用 <button type="button">（或 role="button" 并接线 click），'
                "发布门用真实指针点击该节点。")
    wired = bool(
        re.search(r"addEventListener\(\s*[\"']click[\"']", script_all)
        or re.search(r"\.onclick\s*=", script_all)
        or (start_tag is not None and "onclick" in start_tag[1])
    )
    if (start_tag is not None or start_created) and not wired:
        errors.append(
            f'入口 data-testid="{HTML_START_TESTID}" 未接线：脚本须为其注册 '
            "click 处理并驱动真实核心玩法推进（禁止只翻状态造假）。")

    # 2) 状态节点与 data-game-state
    state_tag = _tag_with_testid(html_all, HTML_STATE_TESTID)
    if state_tag is None and not _js_creates_testid(script_all, HTML_STATE_TESTID):
        errors.append(
            f'缺状态节点 data-testid="{HTML_STATE_TESTID}"：在 game/index.html '
            f'加入 <output data-testid="{HTML_STATE_TESTID}" '
            f'{HTML_STATE_ATTRIBUTE}="{ENTRY_INITIAL_STATE}"></output>，'
            "状态变化时同步更新该属性；canvas 内部状态发布门观测不到。")
    initial_values = re.findall(
        r"data-game-state\s*=\s*[\"']([^\"']*)[\"']", html_all)
    assigned_values = _state_literal_assignments(script_all)
    for value in [*initial_values, *assigned_values]:
        if not is_legal_entry_state(value, allow_suffix=allow_suffix):
            if strict_exact_state:
                errors.append(
                    f"{HTML_STATE_ATTRIBUTE} 状态值不合法：{value!r}，新产物只允许精确取 "
                    f"{'/'.join(ENTRY_STATES)}（禁止 :后缀）；业务阶段统一另写 "
                    f"{HTML_PHASE_ATTRIBUTE} 属性（如 day1/night），不得写入 "
                    f"{HTML_STATE_ATTRIBUTE}。")
            else:
                errors.append(
                    f"{HTML_STATE_ATTRIBUTE} 状态值不合法：{value!r}，只能取 "
                    f"{'/'.join(ENTRY_STATES)}（可带 :后缀如 playing:1）。")
    dynamic = _has_dynamic_state_setter(script_all)
    if not dynamic:
        errors.append(
            f"状态节点从不更新：脚本须在状态变化时写 {HTML_STATE_ATTRIBUTE}"
            "（如 stateNode.dataset.gameState = nextState），"
            f"终局写 {'/'.join(ENTRY_TERMINAL_STATES)}；静态属性过不了入口门。")
    literals = set(initial_values) | set(assigned_values)
    if strict_exact_state:
        playing_evidence = ENTRY_INITIAL_STATE in literals or (
            dynamic and re.search(r"[\"'`]playing[\"'`]", script_all))
    else:
        playing_evidence = ENTRY_INITIAL_STATE in literals or (
            dynamic and re.search(r"[\"'`]playing(?::[^\"'`]*)?[\"'`]", script_all))
    if not playing_evidence:
        errors.append(
            f"缺初始状态 {ENTRY_INITIAL_STATE!r}：状态节点初始 "
            f'{HTML_STATE_ATTRIBUTE}="{ENTRY_INITIAL_STATE}"，'
            "发布门点击前先断言该状态。")
    if strict_exact_state:
        terminal_evidence = any(v in ENTRY_TERMINAL_STATES for v in literals) or (
            dynamic and re.search(r"[\"'`](?:won|lost)[\"'`]", script_all))
    else:
        terminal_evidence = any(
            is_legal_entry_state(v) and v.split(":", 1)[0] in ENTRY_TERMINAL_STATES
            for v in literals
        ) or (dynamic and re.search(r"[\"'`](?:won|lost)(?::[^\"'`]*)?[\"'`]", script_all))
    if not terminal_evidence:
        errors.append(
            "缺终局状态 won/lost：核心玩法到达终局时脚本须把 "
            f"{HTML_STATE_ATTRIBUTE} 写为 won（或 lost），"
            "发布门以终局断言证明游戏可玩到结局。")
    if strict_anti_cheat and _direct_terminal_shortcut(script_all):
        errors.append(
            "疑似空壳造假：game-start 点击处理未读取任何游戏状态/未调用核心逻辑，"
            "直接硬写 dataset.gameState='won'/'lost'；点击必须驱动真实核心玩法推进。")
    return errors


# ---------------------------------------------------------------------------
# Godot 终局证据：字面量直写，或 se_state 由共享状态 ST_GAME_STATE 派生
# 且系统声明 JSON 的 set_state 能把 ST_GAME_STATE 置为 won/lost（batch2
# 形态：终局值只在声明里，脚本里没有 "won" 字面量，旧检查误判缺终局）。
# ---------------------------------------------------------------------------

def _strip_gd_comments(script: str) -> str:
    """去掉 GDScript 注释（保留字符串），注释里的状态词不算证据。"""
    out, i, n = [], 0, len(script)
    while i < n:
        ch = script[i]
        if ch in "\"'":
            quote = ch * 3 if script.startswith(ch * 3, i) else ch
            end = i + len(quote)
            while end < n:
                if script[end] == "\\" and len(quote) == 1:
                    end += 2
                    continue
                if script.startswith(quote, end):
                    end += len(quote)
                    break
                end += 1
            out.append(script[i:end])
            i = end
        elif ch == "#":
            while i < n and script[i] != "\n":
                i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _assignment_rhs(code: str, match_end: int) -> str:
    """取赋值号后到本语句结束（括号配平的换行不算结束）的 RHS 文本。"""
    depth, i = 0, match_end
    while i < len(code):
        ch = code[i]
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth = max(0, depth - 1)
        elif ch == "\n" and depth == 0:
            break
        i += 1
    return code[match_end:i]


_SHARED_GAME_STATE_RE = re.compile(
    r"""(?:\.get\s*\(\s*&?[\"']ST_GAME_STATE[\"']"""
    r"""|\[\s*&?[\"']ST_GAME_STATE[\"']\s*\])""")
_TERMINAL_LITERAL_RE = re.compile(r"""[\"'](?:won|lost)(?::[^\"']*)?[\"']""")
_GD_FUNC_HEADER_RE = re.compile(
    r"^\s*(?:static\s+)?func\s+([A-Za-z_]\w*)\s*\(", re.MULTILINE)
_GD_VAR_ASSIGN_RE = re.compile(
    r"^\s*var\s+([A-Za-z_]\w*)(?:\s*:\s*[^=\n]+)?\s*(?<![=!<>+\-*/])=(?!=)(.*)$",
    re.DOTALL)
_GD_PLAIN_ASSIGN_RE = re.compile(
    r"^\s*(?:self\.)?([A-Za-z_]\w*)\s*(?<![=!<>+\-*/])=(?!=)(.*)$",
    re.DOTALL)
_GD_SE_STATE_ASSIGN_RE = re.compile(
    r"\b(?:self\.)?se_state\b[^=\n]*(?<![=!<>+\-*/])=(?!=)(.*)$",
    re.DOTALL)


def _split_gd_blocks(code: str) -> List[tuple[str, str]]:
    """按顶层/类内 func 边界切分 GDScript 文本，返回 (func_name, body) 列表。"""
    matches = list(_GD_FUNC_HEADER_RE.finditer(code))
    if not matches:
        return [("", code)]
    blocks: List[tuple[str, str]] = []
    if matches[0].start() > 0:
        blocks.append(("", code[:matches[0].start()]))
    for idx, match in enumerate(matches):
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(code)
        blocks.append((match.group(1), code[match.end():end]))
    return blocks


def _iter_gd_statements(body: str) -> List[str]:
    """按括号配平规则合并多行逻辑语句。"""
    stmts: List[str] = []
    buf: List[str] = []
    depth = 0
    for line in body.splitlines():
        buf.append(line)
        for ch in line:
            if ch in "([{":
                depth += 1
            elif ch in ")]}":
                depth = max(0, depth - 1)
        if depth == 0:
            joined = "\n".join(buf)
            if joined.strip():
                stmts.append(joined)
            buf = []
    if buf:
        joined = "\n".join(buf)
        if joined.strip():
            stmts.append(joined)
    return stmts


def _expr_reads_shared_state(
    expr: str, getters: set[str], local_vars: set[str]
) -> bool:
    if _SHARED_GAME_STATE_RE.search(expr):
        return True
    if getters and any(
        re.search(rf"\b{re.escape(name)}\s*\(", expr) for name in getters
    ):
        return True
    if local_vars and any(
        re.search(rf"\b{re.escape(var)}\b", expr) for var in local_vars
    ):
        return True
    return False


def _se_state_derived_from_shared(code: str) -> bool:
    """se_state 是否由共享状态 ST_GAME_STATE 派生（直接、经模块 getter 或局部中间变量）。"""
    blocks = _split_gd_blocks(code)
    getters: set[str] = set()
    # 有界不动点（最多 4 跳）：识别真正 return 了 ST_GAME_STATE 的辅助 getter 方法
    # （例如 runtime_core.gd 的 func get_se_state() -> String: return str(shared_state.get("ST_GAME_STATE", ...))）。
    for _ in range(4):
        added = False
        for fname, body in blocks:
            if not fname or fname in getters:
                continue
            local_vars: set[str] = set()
            for stmt in _iter_gd_statements(body):
                m_var = _GD_VAR_ASSIGN_RE.match(stmt) or _GD_PLAIN_ASSIGN_RE.match(stmt)
                if m_var:
                    vname, rhs = m_var.group(1), m_var.group(2)
                    if vname != "se_state":
                        if _expr_reads_shared_state(rhs, getters, local_vars):
                            local_vars.add(vname)
                        else:
                            local_vars.discard(vname)
                m_ret = re.search(r"\breturn\b(.*)$", stmt, re.DOTALL)
                if m_ret and _expr_reads_shared_state(
                    m_ret.group(1), getters, local_vars
                ):
                    getters.add(fname)
                    added = True
                    break
        if not added:
            break

    for fname, body in blocks:
        local_vars = set()
        for stmt in _iter_gd_statements(body):
            m_se = _GD_SE_STATE_ASSIGN_RE.search(stmt)
            if m_se and _expr_reads_shared_state(
                m_se.group(1), getters, local_vars
            ):
                return True
            if fname == "se_get_state":
                m_ret = re.search(r"\breturn\b(.*)$", stmt, re.DOTALL)
                if m_ret and _expr_reads_shared_state(
                    m_ret.group(1), getters, local_vars
                ):
                    return True
            m_var = _GD_VAR_ASSIGN_RE.match(stmt) or _GD_PLAIN_ASSIGN_RE.match(stmt)
            if m_var:
                vname, rhs = m_var.group(1), m_var.group(2)
                if vname != "se_state":
                    if _expr_reads_shared_state(rhs, getters, local_vars):
                        local_vars.add(vname)
                    else:
                        local_vars.discard(vname)
    return False


def _declared_terminal_set_state(json_texts) -> bool:
    """系统声明 JSON 里是否有 set_state 把 ST_GAME_STATE 置为 won/lost。

    须真解析 JSON 并核对 set_state 映射：注释/字符串里提及 won、
    when_state 匹配 won、其它状态键置 won 都不算终局证据。
    """
    def walk(node) -> bool:
        if isinstance(node, dict):
            set_state = node.get("set_state")
            if isinstance(set_state, dict):
                value = set_state.get("ST_GAME_STATE")
                if isinstance(value, str) and \
                        value.split(":", 1)[0] in ENTRY_TERMINAL_STATES:
                    return True
            return any(walk(v) for v in node.values())
        if isinstance(node, list):
            return any(walk(v) for v in node)
        return False

    for text in json_texts:
        try:
            if walk(json.loads(text)):
                return True
        except (ValueError, TypeError):
            continue
    return False


def _gd_terminal_literal_evidence(code: str) -> bool:
    """脚本直写终局：se_state 赋值 RHS / return / se_state 键映射含 won/lost。

    仅注释（已剥离）或无关字符串提及 won 不算证据。
    """
    for match in re.finditer(r"\bse_state\b[^=\n]*=(?!=)", code):
        if _TERMINAL_LITERAL_RE.search(_assignment_rhs(code, match.end())):
            return True
    if re.search(r"\breturn\s+[\"'](?:won|lost)(?::[^\"']*)?[\"']", code):
        return True
    return bool(re.search(
        r"""[\"']se_state[\"']\s*:\s*[\"'](?:won|lost)(?::[^\"']*)?[\"']""",
        code))


def check_godot_entry_contract(
    source: SourceLike,
    *,
    strict_exact_state: bool = False,
    strict_anti_cheat: bool = False,
) -> List[str]:
    """确定性检查 Godot 产物是否暴露 se_state/se_drive；返回错误列表。

    ``source`` 可为 {路径: 文本} 映射，或 checkout 根 / game 目录。
    只查契约面存在性与状态词表；根节点挂载与真实推进由无头入口门证明。
    ``strict_exact_state=True`` 拒绝给 se_state 拼 ``:后缀``，业务阶段写 se_phase。
    """
    files = _collect_files(source)
    errors: List[str] = []
    allow_suffix = not strict_exact_state
    gd_files = {p: t for p, t in files.items() if p.lower().endswith(".gd")}
    # tools/ 下是平台回放/单测工具，其中的 se_drive 字样不算游戏实现。
    game_gd = {p: t for p, t in gd_files.items()
               if "/tools/" not in f"/{p}" and not p.startswith("tools/")}
    script_all = _strip_gd_comments("\n".join(game_gd.values()))
    # 系统声明 JSON（终局 set_state 证据）；tools/ 下同脚本一样不算产物。
    declaration_json = [
        t for p, t in files.items()
        if p.lower().endswith(".json")
        and "/tools/" not in f"/{p}" and not p.startswith("tools/")
    ]

    has_state = bool(
        re.search(r"^\s*(?:@export\s+)?var\s+se_state\b", script_all, re.MULTILINE)
        or re.search(r"^\s*func\s+se_get_state\s*\(", script_all, re.MULTILINE)
    )
    if not has_state:
        errors.append(
            "缺可观测状态 se_state：主场景根节点脚本须暴露 "
            'var se_state: String = "playing"（或 func se_get_state() -> String），'
            "发布门据此断言 playing→won；联调时不得删除或改名。")
    if not re.search(r"^\s*func\s+se_drive\s*\(", script_all, re.MULTILINE):
        errors.append(
            "缺核心交互入口 se_drive：主场景根节点脚本须暴露 "
            "func se_drive(action: String) -> void，执行命名核心交互并驱动"
            "真实玩法逻辑更新 se_state（禁止只翻状态变量造假）。")
    # 值限定同行：宽松 [^"']* 会跨字符串边界吞入整段代码误判
    # 不合法（2026-12-21 波80 真跑实证）；同行非法值仍被捕获校验。
    initial = re.findall(
        r"var\s+se_state\b[^=\n]*=\s*[\"']([^\"'\n]*)[\"']", script_all)
    assigned = re.findall(r"\bse_state\s*=\s*[\"']([^\"'\n]*)[\"']", script_all)
    for value in [*initial, *assigned]:
        if not is_legal_entry_state(value, allow_suffix=allow_suffix):
            if strict_exact_state:
                errors.append(
                    f"se_state 状态值不合法：{value!r}，新产物只允许精确取 "
                    f"{'/'.join(ENTRY_STATES)}（禁止 :后缀）；业务阶段统一另写 "
                    f"{GODOT_PHASE_MEMBER}（var se_phase: String）。")
            else:
                errors.append(
                    f"se_state 状态值不合法：{value!r}，只能取 "
                    f"{'/'.join(ENTRY_STATES)}（可带 :后缀如 playing:1）。")
    if strict_exact_state:
        playing_pattern = r"[\"'`]playing[\"'`]"
    else:
        playing_pattern = r"[\"'`]playing(?::[^\"'`]*)?[\"'`]"
    if has_state and not re.search(playing_pattern, script_all):
        errors.append(
            '缺初始状态 "playing"：se_state 初始必须为 "playing"，'
            "发布门驱动前先断言该状态。")
    terminal_evidence = _gd_terminal_literal_evidence(script_all) or (
        _se_state_derived_from_shared(script_all)
        and _declared_terminal_set_state(declaration_json)
    )
    if has_state and not terminal_evidence:
        errors.append(
            '缺终局状态 won/lost：核心玩法到达终局时 se_state 必须为 "won"'
            '（或 "lost"；或 se_state 由 ST_GAME_STATE 派生且系统声明 '
            'set_state 含 {"ST_GAME_STATE": "won"}），'
            '发布门以终局断言证明游戏可玩到结局。')
    if strict_anti_cheat and _godot_direct_terminal_shortcut(script_all):
        errors.append(
            "疑似空壳造假：se_drive 函数只直接写 se_state = \"won\"/\"lost\"，"
            "未驱动真实核心玩法逻辑；须按输入/规则推进状态再更新 se_state。")
    return errors


def format_entry_contract_errors(errors: List[str]) -> str:
    """把检查错误拼成指向契约的单行消息（发布门失败信息用）。"""
    return f"真实入口契约 {ENTRY_CONTRACT_VERSION} 不满足：" + "；".join(errors)
