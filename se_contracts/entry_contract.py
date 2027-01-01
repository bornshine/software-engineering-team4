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
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Union

from .limits import (
    DEFAULT_BROWSER_REPEAT_WAIT_MS,
    MAX_BROWSER_CASE_TIMEOUT_SEC,
    MAX_BROWSER_STEP_REPEAT,
    MAX_BROWSER_STEP_WAIT_MS,
)

ENTRY_CONTRACT_VERSION = "real-entry/v1"

#: 入口状态词表（HTML data-game-state 与 Godot se_state 共用）。
#: 新产物只允许精确取这 5 个值，禁止拼 ``:后缀``；业务阶段（如 day1/night）
#: 统一另写 ``data-game-phase``（HTML）或 ``se_phase``（Godot）。
ENTRY_STATES = ("ready", "playing", "paused", "won", "lost")
ENTRY_INITIAL_STATE = "playing"
ENTRY_TERMINAL_STATES = ("won", "lost")

#: 入口初始状态单一事实源（跨 TECH 脚手架 / replay 测试 / INTEG AC 提示 /
#: release html_cases 共用）：从 handoff state_events 与已合入的 SYS 声明
#: ``initial_state`` 派生。以下别名表是通用状态机阶段词映射，不含任何项目特判。
_STATE_TOKEN_ALIASES: Dict[str, str] = {
    "READY": "ready",
    "IDLE": "ready",
    "BOOT": "ready",
    "MENU": "ready",
    "TITLE": "ready",
    "START": "ready",
    "WAITING": "ready",
    "STANDBY": "ready",
    "PLAYING": "playing",
    "ACTIVE": "playing",
    "RUNNING": "playing",
    "IN_PROGRESS": "playing",
    "GAMEPLAY": "playing",
    "PAUSED": "paused",
    "PAUSE": "paused",
    "HOLD": "paused",
    "WON": "won",
    "WIN": "won",
    "WINNER": "won",
    "VICTORY": "won",
    "SUCCESS": "won",
    "SUCCESSFUL": "won",
    "SUCCEEDED": "won",
    "CLEAR": "won",
    "CLEARED": "won",
    "COMPLETE": "won",
    "COMPLETED": "won",
    "FINISH": "won",
    "FINISHED": "won",
    "LOST": "lost",
    "LOSE": "lost",
    "LOSS": "lost",
    "DEFEAT": "lost",
    "DEFEATED": "lost",
    "FAIL": "lost",
    "FAILED": "lost",
    "FAILURE": "lost",
    "GAME_OVER": "lost",
    "GAMEOVER": "lost",
    "DEAD": "lost",
    "DIED": "lost",
    "KILLED": "lost",
}
ENTRY_PHASE_TOKEN_ALIASES = _STATE_TOKEN_ALIASES
_EXACT_PHASE_KEYS = frozenset({
    "entry_state", "entrystate", "st_game_state", "game_state",
    "st_game_phase", "game_phase", "se_state", "st_phase", "phase", "state",
})
_PHASE_SUFFIX_RE = re.compile(r"(?:^|_)(?:PHASE|STATE|STATUS)$", re.IGNORECASE)
_ENUM_VALUE_TYPE_RE = re.compile(
    r"^\s*enum\s*\((.*)\)\s*$", re.IGNORECASE | re.DOTALL)

#: 派生 HTML 浏览器用例默认最大重复点击次数（统一引用 se_contracts/limits.py）。
#: 真实多击玩法（先开始 + 连续命中 N 次）需要重复动作；到终局即停，不会向终局后
#: 继续点击。release_contract.BrowserStep.repeat 上限与之一致。
HTML_CASE_MAX_REPEAT_CLICKS = MAX_BROWSER_STEP_REPEAT

HTML_START_TESTID = "game-start"
HTML_STATE_TESTID = "game-state"
HTML_STATE_ATTRIBUTE = "data-game-state"
HTML_PHASE_ATTRIBUTE = "data-game-phase"
HTML_START_SELECTOR = f'[data-testid="{HTML_START_TESTID}"]'
HTML_STATE_SELECTOR = f'[data-testid="{HTML_STATE_TESTID}"]'

#: 多步重复点击到终局的唯一权威口径（发布门、TECH/INTEG 提示与 AC 共用）。
HTML_REPEAT_TO_TERMINAL_REQUIREMENT = (
    f"多步点击到终局口径：若入口初值到终局需要多次点击，"
    f"'{HTML_START_TESTID}' 入口按钮必须可重复点击，且从入口初值开始"
    f"重复点击该按钮（发布门最多派生 {HTML_CASE_MAX_REPEAT_CLICKS} 次，"
    f"命中终局即停）必须在 ≤{HTML_CASE_MAX_REPEAT_CLICKS} 次内通过真实核心"
    f"玩法/规则运行时推进到项目 SYS/state_events 声明的终局枚举 {HTML_STATE_TESTID} "
    "的 won/lost（任一已声明终局命中即停并通过；次数上限内仍停留在非终局，"
    "例如因脱靶扣光资源后重置循环，则失败）；"
    "不得硬写/伪造终局状态，也不得因脱靶扣光资源后重置循环导致在次数"
    f"上限内仍未到终局；每次点击后必须同步更新 {HTML_STATE_ATTRIBUTE}。"
    f"时序口径：发布门按发布合同步骤真实执行有界等待并持续泵事件"
    f"（步骤 wait_before_ms 先等待再动作、wait_ms 为每击间隔/动作后等待，"
    f"单步等待上限 {MAX_BROWSER_STEP_WAIT_MS}ms，浏览器用例总超时上限 "
    f"{MAX_BROWSER_CASE_TIMEOUT_SEC}s；派生用例未显式声明节奏时通用默认每击间隔 "
    f"{DEFAULT_BROWSER_REPEAT_WAIT_MS}ms）；实时玩法须在 G2 冻结场景包顶层 "
    "entry_playback（wait_before_ms/wait_ms/initial_wait_before_ms/max_repeat）"
    "或运营发布合同步骤 wait_ms/wait_before_ms 显式声明节奏，"
    "禁止用高频连击脱靶重置或硬写状态代替真实节奏。"
)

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


def map_phase_token_to_entry_state(value: object) -> Optional[str]:
    """把契约/SYS 声明的阶段词映射到入口状态枚举（READY→ready 等）。

    通用别名 + 前缀段匹配（``LOST_BURST`` → ``lost``、``PLAYING:1`` →
    ``playing``）；无法映射返回 ``None``，绝不猜测项目专有语义。
    """
    if not isinstance(value, str):
        return None
    token = value.strip().upper()
    if not token:
        return None
    token = token.split(":", 1)[0].strip()
    if token in _STATE_TOKEN_ALIASES:
        return _STATE_TOKEN_ALIASES[token]
    head = re.split(r"[^A-Z0-9]+", token)[0] if token else ""
    if head in _STATE_TOKEN_ALIASES:
        return _STATE_TOKEN_ALIASES[head]
    return None


def enum_tokens_from_value_type(value_type: object) -> List[str]:
    """解析 ``enum(A|B|C)`` 值类型为有序词表（无枚举返回空列表）。"""
    match = _ENUM_VALUE_TYPE_RE.match(str(value_type or ""))
    if not match:
        return []
    return [part.strip() for part in re.split(r"[|,]", match.group(1)) if part.strip()]


def _phase_key_rank(key: object) -> int:
    low = str(key or "").strip().lower()
    if not low:
        return 9
    if low in _EXACT_PHASE_KEYS:
        return 0
    if _PHASE_SUFFIX_RE.search(low):
        return 1
    if any(marker in low for marker in ("phase", "state", "status")):
        return 2
    if "mode" in low:
        return 3
    return 9


def _ranked_phase_items(mapping: Mapping) -> List[tuple]:
    indexed = list(enumerate(mapping.items()))
    indexed.sort(key=lambda item: (_phase_key_rank(item[1][0]), item[0]))
    return [pair for _idx, pair in indexed]


def _entry_attr(item: Any, key: str, default: Any = None) -> Any:
    if isinstance(item, Mapping):
        return item.get(key, default)
    return getattr(item, key, default)


def _state_entries(source: Any) -> List[Any]:
    """把 StateEventsContract / state_events.json / 状态列表统一为条目列表。"""
    if source is None:
        return []
    if hasattr(source, "model_dump"):
        try:
            source = source.model_dump(mode="json")
        except Exception:
            pass
    if isinstance(source, Mapping):
        states = source.get("states")
        if isinstance(states, (list, tuple)):
            return list(states)
        if "id" in source or "value_type" in source:
            return [source]
        return []
    if isinstance(source, (list, tuple)):
        return [item for item in source if isinstance(item, Mapping) or hasattr(item, "id")]
    return []


def _declaration_payloads(declarations: Any) -> List[Mapping]:
    """把 SYS 声明（dict / JSON 文本 / 路径 / {路径:文本} 映射）解析成 dict 列表。"""
    if declarations is None:
        return []
    if isinstance(declarations, Mapping):
        if any(k in declarations for k in (
                "initial_state", "initial", "transitions", "system_id", "req_id",
                "schema_version", "states")):
            items: List[Any] = [declarations]
        else:
            items = list(declarations.values())
    elif isinstance(declarations, (str, bytes, Path)):
        items = [declarations]
    else:
        try:
            items = list(declarations)
        except TypeError:
            items = [declarations]
    payloads: List[Mapping] = []
    for item in items:
        if hasattr(item, "model_dump"):
            try:
                item = item.model_dump(mode="json")
            except Exception:
                continue
        if isinstance(item, bytes):
            item = item.decode("utf-8", errors="replace")
        if isinstance(item, Path):
            try:
                item = item.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
        if isinstance(item, str):
            text = item.strip()
            if not text:
                continue
            if text.startswith("{") or text.startswith("["):
                try:
                    parsed = json.loads(text)
                except ValueError:
                    continue
                item = parsed
            else:
                try:
                    path = Path(text)
                    if path.is_file():
                        item = json.loads(path.read_text(encoding="utf-8", errors="replace"))
                    else:
                        continue
                except (OSError, ValueError):
                    continue
        if isinstance(item, Mapping):
            payloads.append(item)
    return payloads


def _mapped_state_from_mapping(
    mapping: Mapping, *, allow_non_phase: bool = False
) -> Optional[str]:
    for key, value in _ranked_phase_items(mapping):
        rank = _phase_key_rank(key)
        if rank >= 9 and not allow_non_phase:
            continue
        mapped = map_phase_token_to_entry_state(value)
        if mapped:
            return mapped
    return None


def derive_entry_initial_state(
    *,
    state_events: Any = None,
    system_declarations: Any = None,
    initial_state_dicts: Optional[Iterable[Mapping]] = None,
    default: str = ENTRY_INITIAL_STATE,
) -> str:
    """派生入口初始 ``data-game-state`` / ``se_state``（单一事实源）。

    优先级（高→低）：
    1. SYS 声明 ``*_system.json`` 的 ``initial_state``（运行时权威）；
    2. 冻结场景 ``initial_state`` 等显式状态初值字典；
    3. handoff ``state_events.json`` 中 phase 类状态的显式默认值/初值；
    4. handoff ``state_events.json`` 中 phase 类枚举的首个可映射词；
    5. ``default``（无任何声明时保持现状 ``playing``：与既有脚手架、
       Godot 入口契约及发布门默认用例兼容，避免在无声明时改动历史行为）。
    """
    for payload in _declaration_payloads(system_declarations):
        for key in ("initial_state", "initial"):
            initial = payload.get(key)
            if isinstance(initial, Mapping):
                mapped = _mapped_state_from_mapping(initial)
                if mapped:
                    return mapped
    for initial in (initial_state_dicts or []):
        if isinstance(initial, Mapping):
            mapped = _mapped_state_from_mapping(initial)
            if mapped:
                return mapped
    entries = _state_entries(state_events)
    ranked_entries = []
    for index, entry in enumerate(entries):
        sid = str(_entry_attr(entry, "id", "") or "")
        ranked_entries.append((_phase_key_rank(sid), index, entry))
    ranked_entries.sort(key=lambda item: (item[0], item[1]))
    for rank, _index, entry in ranked_entries:
        if rank >= 9:
            continue
        for field in ("default", "initial", "initial_value"):
            value = _entry_attr(entry, field)
            mapped = map_phase_token_to_entry_state(value)
            if mapped:
                return mapped
    for rank, _index, entry in ranked_entries:
        if rank >= 9:
            continue
        tokens = enum_tokens_from_value_type(_entry_attr(entry, "value_type"))
        if not tokens:
            enum_field = _entry_attr(entry, "enum")
            if isinstance(enum_field, (list, tuple)):
                tokens = [str(t) for t in enum_field]
        for token in tokens:
            mapped = map_phase_token_to_entry_state(token)
            if mapped:
                return mapped
    return default if is_legal_entry_state(default, allow_suffix=False) else ENTRY_INITIAL_STATE


def derive_entry_terminal_state(
    *,
    state_events: Any = None,
    default: Optional[str] = None,
) -> Optional[str]:
    """从 state_events phase 枚举派生入口终局状态（``won``/``lost``）。"""
    terminal_states = derive_entry_terminal_states(state_events=state_events)
    if terminal_states:
        return terminal_states[0]
    return default


def _terminal_from_values(values: Any) -> List[str]:
    found: List[str] = []
    for value in values if isinstance(values, (list, tuple, set)) else [values]:
        mapped = map_phase_token_to_entry_state(value)
        if mapped in ENTRY_TERMINAL_STATES and mapped not in found:
            found.append(mapped)
    return found


def _terminal_from_phase_mapping(mapping: Any) -> List[str]:
    found: List[str] = []
    if not isinstance(mapping, Mapping):
        return found
    for key, value in mapping.items():
        if _phase_key_rank(key) >= 9 and not any(
            marker in str(key or "").lower() for marker in ("phase", "state", "status")
        ):
            continue
        for mapped in _terminal_from_values(value):
            if mapped not in found:
                found.append(mapped)
    return found


def derive_entry_terminal_states(
    *,
    state_events: Any = None,
    system_declarations: Any = None,
) -> List[str]:
    """从 state_events 与 SYS 声明派生游戏声明的全部终局枚举（won/lost）。

    与 :func:`derive_entry_terminal_state`（只取单个主终局，兼容旧调用）
    不同，这里返回项目真实声明的终局集合，供多步重复点击用例在任一已声明
    终局（won 或 lost）到达即停并通过；未声明终局返回空列表。
    """
    found: List[str] = []

    def _add(values: List[str]) -> None:
        for value in values:
            if value in ENTRY_TERMINAL_STATES and value not in found:
                found.append(value)

    if state_events is not None:
        payload = state_events
        if hasattr(payload, "model_dump"):
            try:
                payload = payload.model_dump(mode="json")
            except Exception:
                payload = None
        if isinstance(payload, Mapping):
            for key in ("terminal_states", "terminal_state"):
                if key in payload:
                    _add(_terminal_from_values(payload.get(key)))
        entries = _state_entries(state_events)
        ranked = []
        for index, entry in enumerate(entries):
            sid = str(_entry_attr(entry, "id", "") or "")
            ranked.append((_phase_key_rank(sid), index, entry))
        ranked.sort(key=lambda item: (item[0], item[1]))
        for rank, _index, entry in ranked:
            if rank >= 9:
                continue
            tokens = enum_tokens_from_value_type(_entry_attr(entry, "value_type"))
            if not tokens:
                enum_field = _entry_attr(entry, "enum")
                if isinstance(enum_field, (list, tuple)):
                    tokens = [str(t) for t in enum_field]
            _add(_terminal_from_values(tokens))

    for declaration in _declaration_payloads(system_declarations):
        for key in ("terminal_states", "terminal_state"):
            if key in declaration:
                _add(_terminal_from_values(declaration.get(key)))
        _add(_terminal_from_phase_mapping(declaration.get("initial_state")))
        transitions = declaration.get("transitions")
        if isinstance(transitions, Mapping):
            transitions = list(transitions.values())
        for transition in transitions if isinstance(transitions, (list, tuple)) else []:
            if not isinstance(transition, Mapping):
                continue
            for key in ("set_state", "set", "assign"):
                _add(_terminal_from_phase_mapping(transition.get(key)))
    return [state for state in ENTRY_TERMINAL_STATES if state in found]


def _playback_int(value: Any, *, key: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"entry_playback.{key} 必须是整数")
    if isinstance(value, float):
        if not value.is_integer():
            raise ValueError(f"entry_playback.{key} 必须是整数")
        value = int(value)
    iv = int(value)
    if iv < minimum or iv > maximum:
        raise ValueError(f"entry_playback.{key} 超出范围 {minimum}..{maximum}: {iv}")
    return iv


_ENTRY_PLAYBACK_ALIASES = {
    "wait_ms": "wait_ms",
    "repeat_wait_ms": "wait_ms",
    "wait_before_ms": "wait_before_ms",
    "repeat_wait_before_ms": "wait_before_ms",
    "initial_wait_before_ms": "initial_wait_before_ms",
    "max_repeat": "max_repeat",
    "repeat": "max_repeat",
}


def normalize_entry_playback(raw: Any) -> Dict[str, int]:
    """Normalize explicit entry playback timing declaration (fail-closed on invalid values)."""
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ValueError("entry_playback 必须是对象映射")
    out: Dict[str, int] = {}
    for raw_key, value in raw.items():
        key = _ENTRY_PLAYBACK_ALIASES.get(str(raw_key or "").strip().lower())
        if key is None or value is None:
            continue
        if key in ("wait_ms", "wait_before_ms", "initial_wait_before_ms"):
            parsed = _playback_int(
                value, key=key, minimum=0, maximum=MAX_BROWSER_STEP_WAIT_MS
            )
        else:
            parsed = _playback_int(
                value, key=key, minimum=1, maximum=MAX_BROWSER_STEP_REPEAT
            )
        if key in out and out[key] != parsed:
            raise ValueError(
                f"entry_playback.{key} 声明冲突: {out[key]} vs {parsed}"
            )
        out[key] = parsed
    return out


def _merge_entry_playback(base: Dict[str, int], extra: Dict[str, int]) -> Dict[str, int]:
    merged = dict(base)
    for key, value in extra.items():
        if key in merged and merged[key] != value:
            raise ValueError(
                f"entry_playback.{key} 多来源声明冲突: {merged[key]} vs {value}"
            )
        merged[key] = value
    return merged


def derive_entry_playback(
    *,
    state_events: Any = None,
    system_declarations: Any = None,
    scenario_playbacks: Optional[Iterable[Any]] = None,
) -> Dict[str, int]:
    """Collect explicit entry playback timing from state_events/SYS/scenario declarations.

    只有显式声明的 ``entry_playback`` 会返回；未声明返回空字典，由调用方决定
    是否使用通用默认节奏。多来源冲突或越界 fail-closed 抛 ``ValueError``。
    """
    merged: Dict[str, int] = {}
    if state_events is not None:
        payload = state_events
        if hasattr(payload, "model_dump"):
            try:
                payload = payload.model_dump(mode="json")
            except Exception:
                payload = None
        if isinstance(payload, Mapping) and payload.get("entry_playback") is not None:
            merged = _merge_entry_playback(
                merged, normalize_entry_playback(payload.get("entry_playback"))
            )
    for declaration in _declaration_payloads(system_declarations):
        if declaration.get("entry_playback") is not None:
            merged = _merge_entry_playback(
                merged, normalize_entry_playback(declaration.get("entry_playback"))
            )
    if isinstance(scenario_playbacks, Mapping):
        scenario_playbacks = [scenario_playbacks]
    for raw in scenario_playbacks or []:
        merged = _merge_entry_playback(merged, normalize_entry_playback(raw))
    return merged


def derive_entry_states(
    *,
    state_events: Any = None,
    system_declarations: Any = None,
    initial_state_dicts: Optional[Iterable[Mapping]] = None,
) -> Dict[str, Optional[str]]:
    """一次派生入口初值/终局（供发布合同、脚手架与提示词共用）。"""
    initial = derive_entry_initial_state(
        state_events=state_events,
        system_declarations=system_declarations,
        initial_state_dicts=initial_state_dicts,
    )
    terminal = derive_entry_terminal_state(state_events=state_events)
    if terminal is None and initial in ENTRY_TERMINAL_STATES:
        terminal = "lost" if initial == "won" else "won"
    return {"initial": initial, "terminal": terminal}


def _html_click_step(
    step_id: str,
    before: str,
    after: str,
    *,
    outcome: Optional[str] = None,
    repeat: int = 1,
    stop_when_after: bool = False,
    wait_ms: int = 0,
    wait_before_ms: int = 0,
    after_any: Optional[Sequence[str]] = None,
) -> Dict[str, object]:
    step: Dict[str, object] = {
        "id": step_id,
        "click": HTML_START_SELECTOR,
        "selector": HTML_STATE_SELECTOR,
        "attribute": HTML_STATE_ATTRIBUTE,
        "before": before,
        "after": after,
    }
    if repeat and int(repeat) > 1:
        step["repeat"] = int(repeat)
    if stop_when_after:
        step["stop_when_after"] = True
    if wait_ms:
        step["wait_ms"] = int(wait_ms)
    if wait_before_ms:
        step["wait_before_ms"] = int(wait_before_ms)
    accepted = [str(s) for s in (after_any or []) if str(s)]
    if len(accepted) > 1:
        step["after_any"] = accepted
    if outcome:
        step["outcome"] = outcome
    return step


def default_html_cases(
    initial_state: str = ENTRY_INITIAL_STATE,
    *,
    terminal_state: str = "won",
    outcome: str = "win",
) -> List[Dict[str, object]]:
    """发布合同 ``html_cases`` 的契约对齐默认值（深拷贝，调用方可自由改）。

    与契约同源生成，不由产物 DOM 反推：点击 ``game-start`` 入口，
    断言 ``game-state`` 节点的 ``data-game-state`` 由 ``playing``
    变为终局 ``won``。核心玩法需多次点击推进的游戏，运营审批时按
    同一选择器把步骤展开为多步即可，不得改用产物自创选择器。
    本函数只生成候选默认值；写入发布合同仍走运营审批，不自动注入
    （自动注入会改变合同 identity 并绕过人工关口）。
    """
    before = initial_state if is_legal_entry_state(initial_state, allow_suffix=False) else ENTRY_INITIAL_STATE
    after = terminal_state if terminal_state in ENTRY_TERMINAL_STATES else "won"
    if after == before:
        before, after = ENTRY_INITIAL_STATE, ("won" if ENTRY_INITIAL_STATE != "won" else "lost")
    return copy.deepcopy([
        {
            "id": "real-entry-outcome",
            "steps": [
                _html_click_step(
                    "click-game-start", before, after, outcome=outcome,
                )
            ],
        }
    ])


def derive_html_entry_cases(
    *,
    state_events: Any = None,
    system_declarations: Any = None,
    scenario_initial_states: Optional[Iterable[Mapping]] = None,
    initial_state: Optional[str] = None,
    terminal_state: Optional[str] = None,
    intermediate_state: Optional[str] = None,
    max_clicks: Optional[int] = None,
    playback: Optional[Mapping[str, Any]] = None,
    scenario_playbacks: Optional[Iterable[Any]] = None,
) -> List[Dict[str, object]]:
    """从项目契约/场景派生 HTML 发布入口浏览器用例。

    支持“先开始一次 + 重复点击直至终局”的多步动作序列（``repeat`` +
    ``stop_when_after`` + ``after_any`` 终局集合 + 有界 ``wait_ms`` /
    ``wait_before_ms`` 节奏）；无法派生（无明确初值/终局或初值等于终局）时
    回退旧默认 :func:`default_html_cases`，不放宽任何验收门。

    派生多步用例时，生产者必须满足 :data:`HTML_REPEAT_TO_TERMINAL_REQUIREMENT`：
    入口按钮可重复点击，且从入口初值以真实规则运行时最多重复
    ``HTML_CASE_MAX_REPEAT_CLICKS`` 次内推进到项目声明的任一终局 won/lost
    （禁止硬写状态）。显式节奏来自 ``entry_playback`` 声明（G2 冻结场景包或
    SYS/state_events）或运营发布合同步骤字段；未声明时使用通用默认每击间隔
    ``DEFAULT_BROWSER_REPEAT_WAIT_MS``，不写死任何项目数值。
    """
    initial = initial_state
    if not is_legal_entry_state(initial, allow_suffix=False):
        initial = derive_entry_initial_state(
            state_events=state_events,
            system_declarations=system_declarations,
            initial_state_dicts=scenario_initial_states,
        )
    terminal = terminal_state if terminal_state in ENTRY_TERMINAL_STATES else None
    if terminal is None:
        terminal = derive_entry_terminal_state(state_events=state_events)
    declared_terminals = derive_entry_terminal_states(
        state_events=state_events,
        system_declarations=system_declarations,
    )
    if terminal is None and declared_terminals:
        terminal = declared_terminals[0]
    if not is_legal_entry_state(initial, allow_suffix=False) or terminal is None:
        return default_html_cases()
    if terminal == initial:
        return default_html_cases()
    accepted_set = set(declared_terminals) | {terminal}
    accepted_terminals = [s for s in ENTRY_TERMINAL_STATES if s in accepted_set]
    outcome = "win" if terminal == "won" else "loss"
    timing: Dict[str, int] = {}
    if state_events is not None or system_declarations or scenario_playbacks:
        timing = derive_entry_playback(
            state_events=state_events,
            system_declarations=system_declarations,
            scenario_playbacks=scenario_playbacks,
        )
    if playback is not None:
        timing = _merge_entry_playback(timing, normalize_entry_playback(playback))
    repeat_wait_ms = int(timing.get("wait_ms", DEFAULT_BROWSER_REPEAT_WAIT_MS))
    repeat_wait_before_ms = int(timing.get("wait_before_ms", 0))
    initial_wait_before_ms = int(timing.get("initial_wait_before_ms", 0))
    clicks = int(max_clicks or timing.get("max_repeat") or HTML_CASE_MAX_REPEAT_CLICKS)
    clicks = max(1, min(HTML_CASE_MAX_REPEAT_CLICKS, clicks))
    after_any = accepted_terminals if len(accepted_terminals) > 1 else None
    steps: List[Dict[str, object]] = []
    mid = intermediate_state if is_legal_entry_state(intermediate_state, allow_suffix=False) else None
    if mid and mid not in (initial, terminal):
        steps.append(_html_click_step(
            "click-game-start", initial, mid,
            wait_before_ms=initial_wait_before_ms,
        ))
        steps.append(_html_click_step(
            "repeat-game-start-outcome", mid, terminal,
            outcome=outcome, repeat=clicks, stop_when_after=True,
            wait_ms=repeat_wait_ms, wait_before_ms=repeat_wait_before_ms,
            after_any=after_any,
        ))
    else:
        merged_initial_before = max(initial_wait_before_ms, repeat_wait_before_ms)
        steps.append(_html_click_step(
            "click-game-start-outcome", initial, terminal,
            outcome=outcome, repeat=clicks, stop_when_after=clicks > 1,
            wait_ms=repeat_wait_ms, wait_before_ms=merged_initial_before,
            after_any=after_any,
        ))
    return [{"id": "real-entry-outcome", "steps": steps}]


def html_entry_contract_prompt(initial_state: Optional[str] = None) -> str:
    """HTML 生产者（TECH 骨架 / INTEG 联调）强制入口契约提示词。"""
    expected_initial = (
        initial_state
        if is_legal_entry_state(initial_state, allow_suffix=False)
        else ENTRY_INITIAL_STATE
    )
    return (
        f"【真实入口契约 {ENTRY_CONTRACT_VERSION}（发布硬门，缺一不可）】"
        f'game/index.html 必须含可点击主入口 <button data-testid="{HTML_START_TESTID}" '
        'type="button">开始</button>（真实可见、有尺寸、玩家可点，禁止隐藏或占位）'
        f'与状态节点 <output data-testid="{HTML_STATE_TESTID}" '
        f'{HTML_STATE_ATTRIBUTE}="{expected_initial}"></output>；'
        f"{HTML_STATE_ATTRIBUTE} 只允许精确取 {'/'.join(ENTRY_STATES)} 这 5 个值"
        f"（禁止拼接 :后缀），初始值必须精确为 {expected_initial}"
        "（入口初始状态从项目契约派生：SYS 声明 *_system.json 的 initial_state "
        "或 handoff state_events.json 的 phase 枚举/默认值，READY/IDLE/BOOT→ready、"
        "PLAYING/ACTIVE→playing、PAUSED→paused、WON→won、LOST→lost；"
        f"无任何声明时默认 {ENTRY_INITIAL_STATE}），每次状态变化必须同步更新"
        "该属性（如 stateNode.dataset.gameState = nextState），到达终局时必须精确为 "
        f"{'/'.join(ENTRY_TERMINAL_STATES)}。"
        f"严禁把 day/night 等业务阶段名或 :后缀直接写入 {HTML_STATE_ATTRIBUTE}："
        f"业务阶段统一另写 {HTML_PHASE_ATTRIBUTE}（如 "
        f'<output {HTML_PHASE_ATTRIBUTE}="day1">），{HTML_STATE_ATTRIBUTE} 只表达'
        f"上述精确状态；首次渲染后必须保持 {expected_initial} 直到核心玩法真实推进到新状态。"
        "状态初始化合并优先级：以 *_system.json 声明 initial_state 为准，"
        "脚手架/契约注册表默认值不得覆盖 SYS 声明初值。"
        f"点击 {HTML_START_TESTID} 必须驱动真实核心玩法推进（禁止只翻状态造假，"
        "禁止点击处理里不读状态/不调核心逻辑直接硬写终局字面量）；"
        "若核心玩法需多次点击推进，保持该按钮可重复点击并在每次点击后更新状态。"
        + HTML_REPEAT_TO_TERMINAL_REQUIREMENT
        + f"发布门将用真实浏览器点击 {HTML_START_SELECTOR} 并断言 "
        f"{HTML_STATE_SELECTOR} 的 {HTML_STATE_ATTRIBUTE} 由 {expected_initial} 变为项目声明的终局 "
        "won/lost（任一已声明终局命中即通过，仍须经真实核心规则推进）；"
        "不得改用自创 id/选择器替代上述 testid，联调时也不得删除或改名这两个节点。"
    )


def godot_entry_contract_prompt(initial_state: Optional[str] = None) -> str:
    """Godot 生产者（TECH 骨架 / INTEG 联调）强制入口契约提示词。"""
    expected_initial = (
        initial_state
        if is_legal_entry_state(initial_state, allow_suffix=False)
        else ENTRY_INITIAL_STATE
    )
    return (
        f"【真实入口契约 {ENTRY_CONTRACT_VERSION}（发布硬门，缺一不可）】"
        "主场景根节点脚本必须暴露 var se_state: String（或 func se_get_state() -> String）"
        f"作为当前可观测状态，取值只允许精确为 {'/'.join(ENTRY_STATES)} 这 5 个值"
        f"（禁止拼接 :后缀），初始值必须精确为 {expected_initial}"
        "（由 SYS 声明 initial_state / state_events phase 派生，无声明默认 playing），"
        "到达终局时必须精确为 "
        f"{'/'.join(ENTRY_TERMINAL_STATES)}；业务阶段（如 day1/night）统一另写 "
        f"var se_phase: String（或 {GODOT_PHASE_MEMBER} 字段），禁止写入 se_state；"
        "并暴露 func se_drive(action: String) -> void 执行命名核心交互，"
        "必须驱动真实玩法逻辑使 se_state 随之变化（禁止只翻状态变量造假）。"
        "状态初始化合并优先级：以 *_system.json 声明 initial_state 为准，"
        "脚手架/默认值不得覆盖 SYS 声明初值。"
        "发布门将无头导入工程、实例化主场景、逐步调用 se_drive 并断言 "
        f"se_state 由 {expected_initial} 变为 won；联调时不得删除或改名 se_state/se_drive。"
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


_HTML_SCRIPT_BLOCK_RE = re.compile(r"(?is)<script\b[^>]*>.*?</script>")


def _static_state_node_info(html: str, testid: str):
    """Return (attrs, normalized_text) of a statically authored state node.

    Inline ``<script>`` blocks are stripped first so JS-created markup is not
    mistaken for the static DOM; missing integration is handled by the
    dynamic-creation checks. Returns ``None`` when no static node exists.
    """
    clean = _HTML_SCRIPT_BLOCK_RE.sub("", html or "")
    match = re.search(
        r"<([A-Za-z][\w-]*)\b([^>]*\bdata-testid\s*=\s*[\"']"
        + re.escape(testid) + r"[\"'][^>]*)>",
        clean,
        re.IGNORECASE,
    )
    if not match:
        return None
    tag, attrs = match.group(1), match.group(2)
    rest = clean[match.end():]
    close = re.search(r"</" + re.escape(tag) + r"\s*>", rest, re.IGNORECASE)
    raw_text = rest[:close.start()] if close else ""
    text = re.sub(r"(?is)<!--.*?-->", "", raw_text)
    text = re.sub(r"<[^>]+>", "", text)
    return attrs, " ".join(text.split())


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
    initial_state: Optional[str] = None,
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
    explicit_initial = (
        initial_state
        if is_legal_entry_state(initial_state, allow_suffix=False)
        else None
    )
    if explicit_initial is not None:
        expected_initial = explicit_initial
        initial_is_determined = True
    else:
        expected_initial, initial_is_determined = (
            _derive_initial_from_source_status(files, source)
        )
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
            f'{HTML_STATE_ATTRIBUTE}="{expected_initial}"></output>。')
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
            f'{HTML_STATE_ATTRIBUTE}="{expected_initial}"></output>，'
            "状态变化时同步更新该属性；canvas 内部状态发布门观测不到。")
    # 2b) 静态 index.html 的初值必须与派生初值一致：仅脚本里出现期望字面量不够，
    # 静态属性/非空显示文本是浏览器加载前及动态接线前的真实入口初值。
    static_state = (
        _static_state_node_info(index, HTML_STATE_TESTID)
        if index and initial_is_determined else None
    )
    if static_state is not None:
        state_attrs, state_text = static_state

        def _matches_initial(value: Optional[str]) -> bool:
            if value is None:
                return False
            value = value.strip()
            if value == expected_initial:
                return True
            return bool(
                allow_suffix
                and value.split(":", 1)[0].strip() == expected_initial
            )

        attr_match = re.search(
            r"\b" + re.escape(HTML_STATE_ATTRIBUTE) + r"\s*=\s*[\"']([^\"']*)[\"']",
            state_attrs,
            re.IGNORECASE,
        )
        actual_attr = attr_match.group(1) if attr_match else None
        if actual_attr is None or not actual_attr.strip():
            errors.append(
                f"入口静态初值缺失：game/index.html 的状态节点缺 "
                f"{HTML_STATE_ATTRIBUTE} 属性，必须静态写入由 SYS 声明 "
                f"initial_state / state_events 派生的入口初值 {expected_initial!r}"
                f'（<output data-testid="{HTML_STATE_TESTID}" '
                f'{HTML_STATE_ATTRIBUTE}="{expected_initial}"></output>）。')
        elif not _matches_initial(actual_attr):
            errors.append(
                f"入口静态初值与契约派生初值不一致：game/index.html 的状态节点静态 "
                f"{HTML_STATE_ATTRIBUTE}={actual_attr!r}，但由 SYS 声明 "
                f"initial_state / state_events 派生的入口初值为 {expected_initial!r}；"
                f"请把 index.html 静态属性改为 "
                f'{HTML_STATE_ATTRIBUTE}="{expected_initial}"，不得让浏览器从错误'
                "初值启动后再由脚本覆盖。")
        if state_text and not _matches_initial(state_text):
            errors.append(
                f"入口静态显示文本初值与契约派生初值不一致：game/index.html 的状态节点"
                f"静态文本为 {state_text!r}，但派生入口初值为 {expected_initial!r}；"
                f"请把初始显示文本改为 {expected_initial!r} 并与 "
                f"{HTML_STATE_ATTRIBUTE} 同步。")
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
        playing_evidence = expected_initial in literals or (
            dynamic and re.search(r"[\"'`]" + re.escape(expected_initial) + r"[\"'`]", script_all))
    else:
        playing_evidence = expected_initial in literals or (
            dynamic and re.search(
                r"[\"'`]" + re.escape(expected_initial) + r"(?::[^\"'`]*)?[\"'`]", script_all))
    if not playing_evidence:
        errors.append(
            f"缺初始状态 {expected_initial!r}：状态节点初始 "
            f"{HTML_STATE_ATTRIBUTE}=\"{expected_initial}\"（由 state_events / SYS 声明 "
            "initial_state 派生；无声明默认 playing），发布门点击前先断言该状态。")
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


def _derive_initial_from_source(files: Mapping[str, str], source: Any) -> str:
    """从待检产物/工作区的 state_events 与 SYS 声明派生入口初始状态。"""
    return _derive_initial_from_source_status(files, source)[0]


def _derive_initial_from_source_status(
    files: Mapping[str, str], source: Any
) -> tuple[str, bool]:
    """Return (derived_initial_state, declaration_determined).

    ``declaration_determined`` is True only when a phase state declaration in
    state_events or a SYS ``initial_state`` actually provides the initial value
    (not merely the no-declaration fallback default).
    """
    state_events: Any = None
    declarations: List[str] = []
    for rel, text in files.items():
        norm = rel.replace("\\", "/").lower()
        if norm.endswith("contracts/state_events.json"):
            try:
                state_events = json.loads(text)
            except ValueError:
                pass
        elif norm.endswith("_system.json") and "/systems/" in f"/{norm}":
            declarations.append(text)
    if state_events is None:
        try:
            root = Path(source) if not isinstance(source, Mapping) else None
            if root is not None:
                for base in (root, root / "game"):
                    candidate = base / "contracts" / "state_events.json"
                    if candidate.is_file():
                        try:
                            state_events = json.loads(candidate.read_text(
                                encoding="utf-8", errors="replace"))
                        except (OSError, ValueError):
                            pass
                        break
                if not declarations:
                    sys_root = root / "game" / "src" / "systems"
                    if sys_root.is_dir():
                        for path in sorted(sys_root.glob("*/*_system.json")):
                            try:
                                declarations.append(path.read_text(
                                    encoding="utf-8", errors="replace"))
                            except OSError:
                                continue
        except (OSError, TypeError, ValueError):
            pass
    derived = derive_entry_initial_state(
        state_events=state_events,
        system_declarations=declarations or None,
        default=ENTRY_INITIAL_STATE,
    )
    determined = False
    for payload in _declaration_payloads(declarations or None):
        for key in ("initial_state", "initial"):
            initial = payload.get(key)
            if isinstance(initial, Mapping) and _mapped_state_from_mapping(initial):
                determined = True
                break
        if determined:
            break
    if not determined and state_events is not None:
        entries = _state_entries(state_events)
        for entry in entries:
            sid = str(_entry_attr(entry, "id", "") or "")
            if _phase_key_rank(sid) >= 9:
                continue
            for field in ("default", "initial", "initial_value"):
                if map_phase_token_to_entry_state(_entry_attr(entry, field)):
                    determined = True
                    break
            if determined:
                break
            tokens = enum_tokens_from_value_type(_entry_attr(entry, "value_type"))
            if not tokens:
                enum_field = _entry_attr(entry, "enum")
                if isinstance(enum_field, (list, tuple)):
                    tokens = [str(t) for t in enum_field]
            if any(map_phase_token_to_entry_state(tok) for tok in tokens):
                determined = True
                break
    return derived, determined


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
    initial_state: Optional[str] = None,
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
    if is_legal_entry_state(initial_state, allow_suffix=False):
        expected_initial = str(initial_state)
    else:
        state_events_payload: Any = None
        for rel, text in files.items():
            norm = rel.replace("\\", "/").lower()
            if norm.endswith("contracts/state_events.json"):
                try:
                    state_events_payload = json.loads(text)
                except ValueError:
                    pass
        if state_events_payload is None:
            try:
                root = Path(source) if not isinstance(source, Mapping) else None
                if root is not None:
                    for base in (root, root / "game"):
                        candidate = base / "contracts" / "state_events.json"
                        if candidate.is_file():
                            try:
                                state_events_payload = json.loads(candidate.read_text(
                                    encoding="utf-8", errors="replace"))
                            except (OSError, ValueError):
                                pass
                            break
            except (OSError, TypeError, ValueError):
                pass
        expected_initial = derive_entry_initial_state(
            state_events=state_events_payload,
            system_declarations=declaration_json or None,
            default=ENTRY_INITIAL_STATE,
        )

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
        playing_pattern = r"[\"'`]" + re.escape(expected_initial) + r"[\"'`]"
    else:
        playing_pattern = (
            r"[\"'`]" + re.escape(expected_initial) + r"(?::[^\"'`]*)?[\"'`]")
    if has_state and not re.search(playing_pattern, script_all):
        errors.append(
            f'缺初始状态 "{expected_initial}"：se_state 初始必须为 "{expected_initial}"'
            "（由 SYS 声明 initial_state / state_events phase 派生，无声明默认 playing），"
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
