"""Versioned acceptance-scenario coverage policy (L2-3).

The replay engine only proves that *the scenarios it was given* pass.  This
module defines what "enough scenarios" means for a SYS requirement: every AC,
positive and negative paths, numeric boundaries, phase/day progression, the
settlement branch and save/load round-trips when the requirement asks for
them.  It also computes a fingerprint so stale scenario bundles (old policy,
old contract/requirements, old spec version) are regenerated before dispatch
and before the total merger replays them.

The policy is deliberately data-driven: keywords and ranges come from the
requirement text and state/event contract, not from project-specific state
names.  It is separate from ``validate_scenarios`` (schema/tautology checks)
so existing callers that validate hand-written single-AC scenarios keep
working; bundle-level callers use :func:`assert_scenario_coverage` or
:func:`inspect_scenario_bundle`.
"""

from __future__ import annotations

import math
import os
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import yaml

from .hashing import stable_json_sha256
from .schemas import (
    OrchestratorError,
    ScenarioSpec,
    StateEventsContract,
    SystemDeliverable,
)
from .write_scope import get_scenario_dir

SCENARIO_BUNDLE_SCHEMA = "scenario_bundle/v2"
SCENARIO_POLICY_VERSION = "scenario-policy/v1"

_NEGATIVE_HINTS = (
    "不得", "禁止", "不触发", "不进入", "不再", "抑制", "无效", "不递增",
    "不溢出", "不暴露", "不允许", "不可", "不能", "不重置", "不改变", "未触发",
)
_PHASE_HINTS = ("阶段切换", "日切", "昼夜", "进入次日", "跨日", "回合切换")
_SETTLEMENT_HINTS = ("终局", "结算", "第七日", "第7日", "第 7 日", "结局分支")
_SAVE_LOAD_HINTS = ("存读档", "存档", "读档", "save/load", "save-load", "saveload")
_SAVE_LOAD_NEGATION_RE = re.compile(
    r"(?:无|没有|不含|不包含|不支持|无需|不涉及|不新增|不提供|不得|禁止|严禁|不可|不能|不要|非|免|\bno\b|\bwithout\b|\bforbid\w*|\bdisable\w*)",
    re.I,
)
_COUNTEREXAMPLE_RE = re.compile(r"(?:反例|负面示例|错误示例|禁止示例|counterexample)\s*(?:[:：为是]|包括)?.*$", re.I)
_MONOTONIC_INC_RE = re.compile(r"单向|不可逆|只增不减|单调递增|绝不回退|不回退|不递减|monotonic|non-decreasing", re.I)
_DAY_RE = re.compile(r"第\s*([零一二三四五六七八九十百\d]+)\s*日")
_RANGE_RE = re.compile(r"(-?\d+)\s*(?:\.\.|~|～|至|-)\s*(-?\d+)")

_CN_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
              "六": 6, "七": 7, "八": 8, "九": 9}


def _as_dict(value: Any) -> Dict[str, Any]:
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    return dict(value or {})


def _literal_state_equal(a: Any, b: Any) -> bool:
    """状态初值/终值字面比较：严格区分 bool 与数值，数值容差 1e-9。"""
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return math.isfinite(a) and math.isfinite(b) and abs(a - b) < 1e-9
    return a == b


def _cn_number(text: str) -> Optional[int]:
    text = text.strip()
    if not text:
        return None
    if text.isdigit():
        return int(text)
    if "百" in text:
        left, _, right = text.partition("百")
        hundreds = _CN_DIGITS.get(left or "一", 1)
        rest = _cn_number(right) if right else 0
        return hundreds * 100 + (rest or 0)
    if "十" in text:
        left, _, right = text.partition("十")
        tens = _CN_DIGITS.get(left, 1) if left else 1
        ones = _CN_DIGITS.get(right, 0) if right else 0
        return tens * 10 + ones
    if len(text) == 1:
        return _CN_DIGITS.get(text)
    total = 0
    for ch in text:
        if ch not in _CN_DIGITS:
            return None
        total = total * 10 + _CN_DIGITS[ch]
    return total


def _req_inputs(sys_item: SystemDeliverable, contract: StateEventsContract) -> List[Any]:
    req_id = sys_item.req_id
    return [i for i in contract.inputs if getattr(i, "req_id", None) == req_id]


def _req_text(sys_item: SystemDeliverable, contract: StateEventsContract) -> str:
    parts: List[str] = [sys_item.title]
    parts.extend(sys_item.business_rules or [])
    parts.extend(sys_item.edge_cases or [])
    parts.extend(sys_item.acceptance_criteria or [])
    for st in sys_item.exposed_state_ids or []:
        parts.extend([str(getattr(st, "value_type", "")), str(getattr(st, "meaning", ""))])
    for inp in _req_inputs(sys_item, contract):
        parts.append(str(getattr(inp, "source_text", "")))
    return "\n".join(str(p) for p in parts if p)


def state_bounds(sys_item: SystemDeliverable) -> Dict[str, Tuple[int, int]]:
    """Extract numeric closed ranges from declared state value types/meanings."""
    bounds: Dict[str, Tuple[int, int]] = {}
    for st in sys_item.exposed_state_ids or []:
        for text in (str(getattr(st, "value_type", "")), str(getattr(st, "meaning", ""))):
            match = _RANGE_RE.search(text)
            if match:
                try:
                    lo, hi = int(match.group(1)), int(match.group(2))
                except ValueError:
                    continue
                if lo <= hi:
                    bounds[str(st.id)] = (lo, hi)
                break
    return bounds


def _phase_input_ids(sys_item: SystemDeliverable, contract: StateEventsContract) -> Set[str]:
    ids: Set[str] = set()
    for inp in _req_inputs(sys_item, contract):
        text = str(getattr(inp, "source_text", "")) + " " + str(getattr(inp, "id", ""))
        if any(h in text for h in _PHASE_HINTS) or _DAY_RE.search(text):
            ids.add(str(inp.id))
    return ids


def _requires_save_load(text: str) -> bool:
    """Return True only when a positive (non-negated, non-counterexample) clause asks for save/load."""
    for raw_clause in re.split(r"[\n。；;]+", text or ""):
        clause = _COUNTEREXAMPLE_RE.sub("", raw_clause).strip()
        if not clause:
            continue
        low = clause.lower()
        if not any(h in low for h in _SAVE_LOAD_HINTS):
            continue
        if _SAVE_LOAD_NEGATION_RE.search(clause):
            continue
        return True
    return False


def _monotonic_increasing_states(sys_item: SystemDeliverable) -> Set[str]:
    """Identify bounded numeric states whose spec declares them monotonic non-decreasing."""
    mono: Set[str] = set()
    rules_text = "\n".join(str(r) for r in (sys_item.business_rules or []) + (sys_item.acceptance_criteria or []))
    for st in sys_item.exposed_state_ids or []:
        st_id = str(getattr(st, "id", "") or "")
        if not st_id:
            continue
        meaning = str(getattr(st, "meaning", "") or "")
        if _MONOTONIC_INC_RE.search(meaning):
            mono.add(st_id)
            continue
        for line in rules_text.splitlines():
            if st_id in line and _MONOTONIC_INC_RE.search(line):
                mono.add(st_id)
                break
    return mono


def is_scenario_lean_mode() -> bool:
    """Return True when SE_SCENARIO_LEAN_MODE relaxes verbose boundary/phase/settlement checks."""
    return os.environ.get("SE_SCENARIO_LEAN_MODE", "").strip().lower() in ("1", "true", "yes")


def derive_coverage_requirements(sys_item: SystemDeliverable, contract: StateEventsContract) -> Dict[str, Any]:
    text = _req_text(sys_item, contract)
    days_seen: List[int] = []
    for raw in _DAY_RE.findall(text):
        num = _cn_number(raw)
        if num is not None:
            days_seen.append(num)
    phase_ids = _phase_input_ids(sys_item, contract)
    bounds = state_bounds(sys_item)
    lean = is_scenario_lean_mode()
    # 只有契约真的暴露了“推进阶段/日”的输入，才能由场景驱动跨日推进；
    # 仅有“进入次日”等结果性措辞（如 SYS-001 的触发条件）不能凭空要求
    # 场景执行一个不存在的输入，否则是策略误报而不是实现缺陷。
    phase_required = (not lean) and bool(phase_ids)
    settlement_required = phase_required and any(h in text for h in _SETTLEMENT_HINTS)
    return {
        "policy_version": SCENARIO_POLICY_VERSION,
        "lean_mode": lean,
        "ac_ids": [f"{sys_item.req_id}-AC{i}" for i in range(1, len(sys_item.acceptance_criteria) + 1)],
        "positive_required": True,
        "negative_required": any(h in text for h in _NEGATIVE_HINTS),
        "boundary_required": (not lean) and bool(bounds),
        "state_bounds": {k: list(v) for k, v in bounds.items()},
        "phase_required": phase_required,
        "phase_input_ids": sorted(phase_ids),
        "required_days": max(days_seen) if days_seen else (1 if phase_ids else 0),
        "settlement_required": settlement_required,
        "save_load_required": (not lean) and _requires_save_load(text),
    }


def _iter_actions(sc: ScenarioSpec) -> Iterable[Dict[str, Any]]:
    for step in sc.steps or []:
        for act in step.actions or []:
            yield act


def _has_input(sc: ScenarioSpec) -> bool:
    return any(bool(str(act.get("input") or "").strip()) for act in _iter_actions(sc))


def _expected_positive(sc: ScenarioSpec) -> bool:
    return bool(sc.expect.final_state or sc.expect.events_include)


def _is_negative(sc: ScenarioSpec) -> bool:
    # A negative path must both drive the implementation with an input and ban
    # an event/outcome; a bare ban with no action proves nothing.
    return any(
        bool(str(e or "").strip()) for e in (sc.expect.events_exclude or [])
    ) and _has_input(sc)


def _save_load_ok(sc: ScenarioSpec) -> bool:
    saved: Set[str] = set()
    loaded: Set[str] = set()
    for act in _iter_actions(sc):
        op = str(act.get("op") or "").strip().lower()
        slot = str(act.get("slot") or "").strip()
        if not slot:
            continue
        if op == "save":
            saved.add(slot)
        elif op == "load" and slot in saved:
            loaded.add(slot)
    return bool(loaded) and _has_input(sc)


def _tautology_risk(sc: ScenarioSpec) -> bool:
    """Cheap structural detection of circular or empty-step assertions (full check lives in runner)."""
    actions = list(_iter_actions(sc))
    if not actions:
        return True
    injected = {
        str(a.get("inject_event") or "").strip()
        for a in actions
        if str(a.get("inject_event") or "").strip()
    }
    expected_events = [
        str(ev or "").strip()
        for ev in (sc.expect.events_include or [])
        if str(ev or "").strip()
    ]
    excluded_events = [
        str(ev or "").strip()
        for ev in (sc.expect.events_exclude or [])
        if str(ev or "").strip()
    ]
    if expected_events and all(ev in injected for ev in expected_events):
        return True
    changed = [
        k
        for k, v in (sc.expect.final_state or {}).items()
        if k not in (sc.initial_state or {})
        or not _literal_state_equal((sc.initial_state or {}).get(k), v)
    ]
    is_input_negative = bool(excluded_events) and _has_input(sc)
    if not expected_events and not changed and not is_input_negative:
        return True
    if changed and injected and not _has_input(sc):
        return True
    return False


def build_coverage(scenarios: Sequence[ScenarioSpec], sys_item: SystemDeliverable,
                   contract: StateEventsContract) -> Dict[str, Any]:
    """Return a deterministic coverage report + structured gaps for one SYS requirement."""
    reqs = derive_coverage_requirements(sys_item, contract)
    req_id = sys_item.req_id
    bounds = state_bounds(sys_item)
    monotonic_inc = _monotonic_increasing_states(sys_item)
    phase_ids = set(reqs["phase_input_ids"])
    days = int(reqs["required_days"] or 0)

    covered_acs: Set[str] = set()
    positive = False
    negative = False
    low_hit: Set[str] = set()
    high_hit: Set[str] = set()
    max_phase_actions = 0
    settlement_hit = False
    save_load_hit = False
    tautology_risks: List[str] = []

    for sc in scenarios:
        if sc.req_id != req_id:
            continue
        covered_acs.update(sc.covers)
        if _tautology_risk(sc):
            tautology_risks.append(sc.scenario_id)
        has_input = _has_input(sc)
        if has_input and _expected_positive(sc):
            positive = True
        if _is_negative(sc):
            negative = True
        for st_id, (lo, hi) in bounds.items():
            if st_id in (sc.expect.final_state or {}):
                try:
                    final_val = float(sc.expect.final_state[st_id])
                except (TypeError, ValueError):
                    continue
                if final_val == lo:
                    low_hit.add(st_id)
                if final_val == hi:
                    high_hit.add(st_id)
                if st_id in monotonic_inc and has_input and not _tautology_risk(sc):
                    init_raw = (sc.initial_state or {}).get(st_id)
                    try:
                        if init_raw is not None and float(init_raw) == lo and final_val > lo:
                            low_hit.add(st_id)
                    except (TypeError, ValueError):
                        pass
        phase_actions = sum(
            1 for step in (sc.steps or []) for act in (step.actions or [])
            if str(act.get("input") or "") in phase_ids
        )
        max_phase_actions = max(max_phase_actions, phase_actions)
        if phase_actions >= max(days, 1) and (sc.expect.final_state or sc.expect.events_include) and has_input:
            settlement_hit = True
        if _save_load_ok(sc):
            save_load_hit = True

    expected_acs = set(reqs["ac_ids"])
    gaps: List[Dict[str, Any]] = []

    def gap(category: str, message: str, **extra: Any) -> None:
        gaps.append({"category": category, "message": message, **extra})

    missing_acs = sorted(expected_acs - covered_acs)
    if missing_acs:
        gap("ac_coverage", f"验收条款未被场景覆盖: {missing_acs}", missing_ac_ids=missing_acs, applicable=True)
    if reqs["positive_required"] and not positive:
        gap("positive", "缺少由 input 驱动且带正向断言的场景（禁止 inject 回显/空跑）。", applicable=True)
    if reqs["negative_required"] and not negative:
        gap("negative", "需求声明了禁止/抑制/边界不触发规则，但没有带 input 驱动且断言 events_exclude 的反向场景。", applicable=True)
    lean_mode = bool(reqs.get("lean_mode"))
    boundary_applicable = not lean_mode
    for st_id, (lo, hi) in bounds.items():
        if lo not in [None] and st_id not in low_hit and lo != hi:
            gap(
                "boundary_low",
                f"状态 {st_id} 缺少终值到达下界 {lo} 的边界场景。" if boundary_applicable else f"精简模式豁免：状态 {st_id} 下界 {lo}",
                state_id=st_id,
                bound=lo,
                applicable=boundary_applicable,
            )
        if st_id not in high_hit and lo != hi:
            gap(
                "boundary_high",
                f"状态 {st_id} 缺少终值到达上界 {hi} 的边界场景。" if boundary_applicable else f"精简模式豁免：状态 {st_id} 上界 {hi}",
                state_id=st_id,
                bound=hi,
                applicable=boundary_applicable,
            )
    if reqs["phase_required"] and max_phase_actions < max(days, 1):
        gap("phase_day", f"缺少跨 {max(days, 1)} 个日切/阶段切换动作的推进场景（当前最大 {max_phase_actions} 次）。",
            required_days=max(days, 1), max_phase_actions=max_phase_actions, applicable=True)
    if reqs["settlement_required"] and not settlement_hit:
        gap("settlement", f"缺少满 {max(days, 1)} 日推进并断言终局/结算结果的场景。", applicable=True)
    if reqs["save_load_required"] and not save_load_hit:
        gap("save_load", "需求要求存读档一致性，但缺少带 input、先 save 后 load 同 slot 且断言终态的场景。", applicable=True)
    for cat in ("negative", "phase_day", "settlement", "save_load"):
        if not any(g["category"] == cat for g in gaps) and not reqs.get(
            {"negative": "negative_required", "phase_day": "phase_required",
             "settlement": "settlement_required", "save_load": "save_load_required"}[cat]
        ):
            msg = "精简模式豁免（SE_SCENARIO_LEAN_MODE）" if lean_mode and cat in ("phase_day", "settlement", "save_load") else "不适用（需求未声明）"
            gaps.append({"category": cat, "message": msg, "applicable": False})

    blocking_gaps = [g for g in gaps if g.get("applicable", True)]
    report = {
        "req_id": req_id,
        "policy_version": SCENARIO_POLICY_VERSION,
        "status": "complete" if not blocking_gaps else "gaps",
        "requirements": reqs,
        "covered": {
            "ac_ids": sorted(covered_acs & expected_acs),
            "positive": positive,
            "negative": negative,
            "boundary_low": sorted(low_hit),
            "boundary_high": sorted(high_hit),
            "max_phase_actions": max_phase_actions,
            "settlement": settlement_hit,
            "save_load": save_load_hit,
        },
        "tautology_risks": tautology_risks,
        "gaps": gaps,
    }
    return report


def assert_scenario_coverage(scenarios: Sequence[ScenarioSpec], sys_item: SystemDeliverable,
                             contract: StateEventsContract) -> Dict[str, Any]:
    report = build_coverage(scenarios, sys_item, contract)
    blocking = [g for g in report["gaps"] if g.get("applicable", True)]
    if blocking or report["tautology_risks"]:
        details = [g["message"] for g in blocking]
        if report["tautology_risks"]:
            details.append(f"恒真/空跑风险场景: {report['tautology_risks']}")
        raise OrchestratorError(
            "ERR_SCENARIO_COVERAGE_GAP",
            f"系统任务 {sys_item.req_id} 的验收场景覆盖不足: " + "；".join(details),
            {"req_id": sys_item.req_id, "coverage": report},
        )
    return report


def compute_scenario_fingerprint(sys_item: SystemDeliverable, contract: StateEventsContract, *,
                                 spec_version: str = "") -> str:
    contract_dict = _as_dict(contract)
    relevant_contract = {
        "states": contract_dict.get("states", []),
        "events": contract_dict.get("events", []),
        "inputs": contract_dict.get("inputs", []),
    }
    return stable_json_sha256({
        "policy_version": SCENARIO_POLICY_VERSION,
        "req_id": sys_item.req_id,
        "spec_version": str(spec_version or ""),
        "requirements": _as_dict(sys_item),
        "contract": relevant_contract,
    })


def _bundle_path(root: Path, req_id: str) -> Path:
    return Path(root) / get_scenario_dir(req_id) / "index.yaml"


def read_scenario_bundle(root: Path, req_id: str) -> Tuple[List[ScenarioSpec], Dict[str, Any], str]:
    """Read bundle metadata + scenarios without deciding freshness. Returns (scenarios, meta, error)."""
    idx = _bundle_path(root, req_id)
    if not idx.exists():
        return [], {}, "missing"
    try:
        data = yaml.safe_load(idx.read_text(encoding="utf-8")) or {}
    except Exception as exc:  # malformed YAML is a stale bundle, regenerate rather than crash dispatch
        return [], {}, f"malformed:{type(exc).__name__}"
    if not isinstance(data, dict) or not isinstance(data.get("scenarios"), list):
        return [], {}, "invalid_bundle"
    try:
        scenarios = [ScenarioSpec.model_validate(item) for item in data.get("scenarios", [])]
    except Exception as exc:
        return [], {}, f"invalid_scenario_schema:{type(exc).__name__}"
    meta = {k: data.get(k) for k in ("schema_version", "req_id", "spec_version", "policy_version",
                                     "fingerprint", "revision_note", "coverage")}
    return scenarios, meta, ""


def inspect_scenario_bundle(root: Path, sys_item: SystemDeliverable, contract: StateEventsContract, *,
                            spec_version: str = "") -> Dict[str, Any]:
    """Check schema version, identity, policy/requirements fingerprint and coverage.

    ``fresh=False`` with a machine ``reason`` means callers must re-author before
    dispatch/replay instead of reusing old or weak scenarios.
    """
    scenarios, meta, error = read_scenario_bundle(root, sys_item.req_id)
    expected_fp = compute_scenario_fingerprint(sys_item, contract, spec_version=spec_version)
    result: Dict[str, Any] = {
        "fresh": False,
        "reason": "",
        "scenarios": scenarios,
        "meta": meta,
        "expected_fingerprint": expected_fp,
        "coverage": None,
        "existing": bool(scenarios),
    }
    if error:
        result["reason"] = error
        return result
    if meta.get("schema_version") != SCENARIO_BUNDLE_SCHEMA:
        result["reason"] = "outdated_schema_version"
        return result
    if str(meta.get("req_id") or "") != sys_item.req_id:
        result["reason"] = "req_id_mismatch"
        return result
    if meta.get("policy_version") != SCENARIO_POLICY_VERSION:
        result["reason"] = "policy_version_mismatch"
        return result
    if str(meta.get("fingerprint") or "") != expected_fp:
        result["reason"] = "fingerprint_mismatch"
        return result
    report = build_coverage(scenarios, sys_item, contract)
    result["coverage"] = report
    if any(g.get("applicable", True) for g in report["gaps"]) or report["tautology_risks"]:
        result["reason"] = "coverage_gap"
        return result
    result["fresh"] = True
    result["reason"] = "fresh"
    return result
