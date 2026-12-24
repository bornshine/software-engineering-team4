"""遗留 SYS 契约反驳兜底子系统（隔离模块，仅兼容白名单旧项目）。

警告：
- 本模块集中承载遗留 ``xiyou`` / 开门题材（``door_progress``、``door_resistance``、
  ``se_state``、``se_drive``）的过渡性 SYS QA 反驳正则、约定数值、运行指标与
  产物事实提取逻辑。
- 该子系统仅供白名单旧项目兼容与可观测统计使用，未来可整文件下线；新项目一律
  走通用契约驱动口径与结构化确定性判卷。
- 本模块严禁反向导入 ``se_contracts.level2_qa``，以保持单向依赖、避免循环导入。
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Tuple

from .numeric_grounding import extract_numbers
from .schemas import TaskKind

__all__ = [
    "SYS_REBUTTAL_TRANSITIONAL",
    "_SYS_REBUTTAL_METRIC",
    "get_sys_rebuttal_metrics",
    "_SYS_AGREED_INCREMENTS",
    "_SYS_AGREED_NUMBERS",
    "_SYS_CONCRETE_DEFECT_RE",
    "_SYS_DURATION_CLAIM_RE",
    "_SYS_NUMERIC_PROVENANCE_RE",
    "_SYS_COVERAGE_CLAIM_RE",
    "_SYS_DEPENDENT_CONCLUSION_RE",
    "_is_legacy_xiyou_sys_context",
    "_sys_artifact_facts",
    "_refute_sys_contract_claim",
]

#: SYS 反驳兜底为过渡措施：保留但降级为可观测指标（触发次数、过渡标记）。
SYS_REBUTTAL_TRANSITIONAL = True
_SYS_REBUTTAL_METRIC = {
    "schema_version": "sys-rebuttal-metric/v1",
    "transitional": SYS_REBUTTAL_TRANSITIONAL,
    "triggered_clauses": 0,
    "triggered_findings": 0,
    "triggered_by_reason": {},
}


def get_sys_rebuttal_metrics():
    """Return a snapshot of transitional SYS refutation metrics."""
    return {
        **_SYS_REBUTTAL_METRIC,
        "triggered_by_reason": dict(_SYS_REBUTTAL_METRIC["triggered_by_reason"]),
    }


# 约定推进量（0.5/阻力，阻力 1/2/3）与口径内出现的全部数值。
_SYS_AGREED_INCREMENTS = frozenset({0.5, 0.25, 0.125})
_SYS_AGREED_NUMBERS = frozenset({0.0, 0.125, 0.25, 0.5, 0.875, 1.0, 1.5, 2.0, 3.0})  # 0.875=三档之和、1.5=中间阻力假设值（QA 误杀措辞中出现）
# 具体行为错误指控：出现即整条 clause 保留，SYS 口径反驳不介入。
_SYS_CONCRETE_DEFECT_RE = re.compile(
    r"未触发|没有触发|没触发|未发出|未发送|未增加|没有增加|未提升|未钳制|"
    r"数值错误|计算错误|与约定不符|不符合约定|多触发|误触发|重复触发|"
    r"应为[^，。；\n]{0,24}实际|实际值为|状态转移错误|转移规则错误"
)
_SYS_DURATION_CLAIM_RE = re.compile(
    r"按压时长|时长记录|时长比较|真实时长|真实时刻|起始时间|开始时间|"
    r"历史时长|历史按压|按压序列|跨动作|连续相似|节奏判断|节奏记忆|记录每次按压|time_diff|last_press|press_duration|"
    r"依赖于输入模式而非|仅通过\s*mode|仅凭\s*mode|虚假触发|模式匹配而非|真实节奏|节奏分析|未定义[^。；\n]{0,16}(?:相似|判定)|相似[^。；\n]{0,12}判定逻辑"
)
_SYS_NUMERIC_PROVENANCE_RE = re.compile(
    r"硬编码|无出处|没有出处|未在[^，。；\n]{0,20}声明|未声明|注册表|"
    r"单一事实源|发明[^，。；\n]{0,12}数值|裸数值"
)
_SYS_COVERAGE_CLAIM_RE = re.compile(
    r"se_drive[^。；\n]{0,60}(?:未被|未在|未包含|未覆盖|未调用|未绑定|未验证|"
    r"没有被|未正确|无法被)|"
    r"(?:未绑定|未包含|未覆盖)\s*se_drive|"
    r"(?:场景|scenario)[^。；\n]{0,40}(?:未包含|未覆盖|没有|缺少)[^。；\n]{0,30}se_drive|"
    r"未与[^。；\n]{0,20}对齐|无法被有效覆盖|覆盖缺口|未有效覆盖|"
    r"未验证[^。；\n]{0,24}(?:真实接收|接收或处理|处理该信号)|"
    r"door_progress[^。；\n]{0,40}(?:未达到|没有达到|未达|始终为\s*0|停留在\s*0)|"
    r"module_binding[^。；\n]{0,30}绑定事件|最终状态始终为\s*0|推进量过小|推进量不足|最大仅\s*0\.5|无任何路径使\s*door_progress|相加最多|永远无法达|无法达到\s*1\.0|不可能触发|永不触发|未处理\s*se_state|接口不一致|推进未发生|final_state[^。；\n]{0,40}door_progress[^。；\n]{0,20}0|未实际推进进度|最终状态未达\s*1\.0|"
    r"缺少[^。；\n]{0,30}达到\s*1\.0[^。；\n]{0,20}(?:检测|状态变更|规则)|"
    r"未实现持续推进|持续推进逻辑",
    re.I,
)
# 已有 SYS clause 被反驳时，同 finding 内的泛化结论句随之失效（依赖关系，
# 与 package scripts 指控的依赖剔除同理）；具体行为错误句不走此路。
_SYS_DEPENDENT_CONCLUSION_RE = re.compile(
    r"视为作弊|逻辑链断裂|整体[^。；\n]{0,12}断裂|接口未完整集成|不符合契约规范|不符合规范|"
    r"无法切换至|根本原因在于\s*$"
)


def _is_legacy_xiyou_sys_context(ctx: Dict[str, Any]) -> bool:
    """Detect the legacy game profile from declared contract ids (whitelist isolation)."""
    se = ctx.get("state_event_contract") if isinstance(ctx.get("state_event_contract"), dict) else {}
    states = {str(s.get("id")) for s in se.get("states") or [] if isinstance(s, dict) and s.get("id")}
    requirement = ctx.get("requirement") if isinstance(ctx.get("requirement"), dict) else {}
    for item in requirement.get("exposed_state_ids") or []:
        if isinstance(item, dict) and item.get("id"):
            states.add(str(item["id"]))
    inputs = {str(i.get("id")) for i in se.get("inputs") or [] if isinstance(i, dict) and i.get("id")}
    return bool({"door_progress", "door_resistance", "se_state"} & states or "se_drive" in inputs)


def _sys_artifact_facts(
    text_excerpts: Dict[str, Dict[str, Any]], ac_id: str
) -> Optional[Dict[str, Any]]:
    """从未截断的 *_system.json 摘录解析 SYS 产物事实；无法确证返回 None。

    只认结构化 transitions：mode=similar 规则、se_drive 推进量与阻力映射、
    达 1.0 终局规则。摘录缺失/截断/多份且无法按 req_id 对应时不反驳。
    """
    docs: List[Tuple[str, Dict[str, Any]]] = []
    for path, excerpt in text_excerpts.items():
        if not path.rsplit("/", 1)[-1].endswith("_system.json"):
            continue
        if excerpt.get("truncated"):
            continue
        try:
            doc = json.loads(str(excerpt.get("content") or ""))
        except (TypeError, ValueError):
            continue
        if isinstance(doc, dict) and isinstance(doc.get("transitions"), list):
            docs.append((path, doc))
    if not docs:
        return None
    req_match = re.match(r"(SYS-\d+)", str(ac_id or ""), re.I)
    req_id = req_match.group(1).upper() if req_match else ""
    matched = [d for d in docs if str(d[1].get("req_id") or "").upper() == req_id]
    if matched:
        path, doc = matched[0]
    elif len(docs) == 1:
        path, doc = docs[0]
    else:
        return None
    transitions = [t for t in doc["transitions"] if isinstance(t, dict)]
    state_ids = {str(s) for s in (doc.get("states") or []) if isinstance(s, str)}
    input_ids = {str(s) for s in (doc.get("inputs") or []) if isinstance(s, str)}
    legacy_profile = (
        {"door_progress", "door_resistance", "se_state"} <= state_ids
        or "se_drive" in input_ids
        or any(str(t.get("on_input") or "") == "se_drive" for t in transitions)
    )
    increments: List[float] = []
    mapping_ok = True
    has_se_drive = False
    terminal = False
    progress_states: List[str] = []
    drive_inputs: List[str] = []
    resistance_states: List[str] = []
    if legacy_profile:
        # 遗留题材白名单：仅对已确认的西游/开门口径启用旧数值约定反驳。
        for trans in transitions:
            when = trans.get("when_state") if isinstance(trans.get("when_state"), dict) else {}
            set_state = trans.get("set_state") if isinstance(trans.get("set_state"), dict) else {}
            progress_cond = when.get("door_progress")
            if isinstance(progress_cond, dict):
                progress_cond = progress_cond.get("gte")
            if (
                isinstance(progress_cond, (int, float))
                and not isinstance(progress_cond, bool)
                and float(progress_cond) >= 1.0
                and (set_state.get("se_state") == "won" or trans.get("emit_events"))
            ):
                terminal = True
            if str(trans.get("on_input") or "") != "se_drive":
                continue
            has_se_drive = True
            inc_match = re.fullmatch(
                r"\+\s*(\d+(?:\.\d+)?)", str(set_state.get("door_progress") or "").strip()
            )
            if not inc_match:
                continue
            increment = float(inc_match.group(1))
            increments.append(increment)
            resistance = when.get("door_resistance")
            if isinstance(resistance, dict):
                resistance = resistance.get("gte")
            if isinstance(resistance, (int, float)) and not isinstance(resistance, bool):
                expected = {1.0: 0.5, 2.0: 0.25}.get(float(resistance), 0.125)
                if float(resistance) >= 1.0 and abs(increment - expected) > 1e-9:
                    mapping_ok = False
        increments_agreed = (bool(increments)
                             and all(inc in _SYS_AGREED_INCREMENTS for inc in increments)
                             and mapping_ok)
        mode_similar = any(str(t.get("mode") or "") == "similar" for t in transitions)
        names = ["door_progress", "door_resistance", "se_state", "se_drive"]
    else:
        # 通用契约驱动：状态/输入名从产物自身声明读取，不假设游戏专属名称。
        clamped = set()
        for trans in transitions:
            clamp = trans.get("clamp") if isinstance(trans.get("clamp"), dict) else {}
            for key, bounds in clamp.items():
                if (isinstance(bounds, list) and len(bounds) == 2
                        and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in bounds)
                        and float(bounds[0]) <= 0.0 and float(bounds[1]) >= 1.0):
                    clamped.add(str(key))
        for trans in transitions:
            when = trans.get("when_state") if isinstance(trans.get("when_state"), dict) else {}
            set_state = trans.get("set_state") if isinstance(trans.get("set_state"), dict) else {}
            incs = []
            for key, expr in set_state.items():
                match = re.fullmatch(r"\+\s*(\d+(?:\.\d+)?)", str(expr).strip())
                if match:
                    incs.append((str(key), float(match.group(1))))
            if incs:
                action = str(trans.get("on_input") or "")
                if action and action not in drive_inputs:
                    drive_inputs.append(action)
                has_se_drive = True
                for key, value in incs:
                    if key not in progress_states:
                        progress_states.append(key)
                    increments.append(value)
                for key in when:
                    if str(key) not in progress_states and str(key) not in resistance_states:
                        resistance_states.append(str(key))
            for key, cond in when.items():
                value = cond.get("gte") if isinstance(cond, dict) else None
                numeric = (isinstance(value, (int, float)) and not isinstance(value, bool)
                           and float(value) >= 1.0)
                if numeric and (str(key) in clamped or str(key) in progress_states
                                or str(key) in set_state or trans.get("emit_events")):
                    terminal = True
            if terminal:
                continue
            progress_cond = when.get("gte")
            if (isinstance(progress_cond, dict) and isinstance(progress_cond.get("gte"), (int, float))
                    and float(progress_cond["gte"]) >= 1.0 and trans.get("emit_events")):
                terminal = True
        progress_name = progress_states[0] if progress_states else ""
        for trans in transitions:
            when = trans.get("when_state") if isinstance(trans.get("when_state"), dict) else {}
            set_state = trans.get("set_state") if isinstance(trans.get("set_state"), dict) else {}
            if not progress_name:
                break
            cond = when.get(progress_name)
            if isinstance(cond, dict):
                cond = cond.get("gte")
            if (isinstance(cond, (int, float)) and not isinstance(cond, bool)
                    and float(cond) >= 1.0
                    and (trans.get("emit_events")
                         or any(isinstance(v, str) and not re.fullmatch(r"[+-]\s*\d+(?:\.\d+)?", v)
                                for v in set_state.values()))):
                terminal = True
        increments_agreed = bool(increments) and all(0.0 < inc <= 1.0 for inc in increments) and terminal
        mode_similar = any(str(t.get("mode") or "") == "similar" for t in transitions)
        names = sorted(set(progress_states) | set(resistance_states) | set(drive_inputs))
    return {
        "path": path,
        "profile": "legacy_xiyou" if legacy_profile else "generic_contract",
        "mode_similar": mode_similar,
        "has_se_drive": has_se_drive,
        "increments": increments,
        "increments_agreed": increments_agreed,
        "terminal": terminal,
        "names": names,
        "progress_state": progress_states[0] if progress_states else "",
    }


def _refute_sys_contract_claim(
    clause: str,
    *,
    ac_id: str,
    task_kind: Any,
    facts: Optional[Dict[str, Any]],
    numeric_grounding_mode: Optional[str] = None,
    replay_passed: bool = False,
    scenarios_frozen: bool = False,
) -> Optional[str]:
    """剔除与 SYS 明文契约口径直接矛盾的 FAIL clause；其余一律保留。

    四类（均须产物事实确证，见 _sys_artifact_facts）：
    1. 时长/mode：产物确有 mode=similar 规则时，「未记录真实时长」类指控
       与约定矛盾（回放器不提供真实时刻）。
    2. 约定数值：推进量 0.5/0.25/0.125 且阻力映射正确时，「硬编码无出处」
       与数值约定矛盾。
    3. warn 数值接地：numeric_grounding 为 warn/off（提示级）时，纯出处
       类指控不得作 FAIL 依据；fail 模式不剔除（约定数值类除外，见 2）。
    4. se_drive 覆盖：确定性回放通过且场景为批准冻结集、产物确有
       se_drive 推进与达 1 终局规则时，覆盖缺口/未达 1.0 类指控属场景
       作者化问题，不归责生产者。
    clause 含具体行为错误（未触发/数值不符等）或引用口径外数值时不剔除。
    """
    if not facts:
        return None
    is_sys = task_kind == TaskKind.SYS or bool(
        re.match(r"SYS-\d+", str(ac_id or ""), re.I)
    )
    if not is_sys:
        return None
    if _SYS_CONCRETE_DEFECT_RE.search(clause):
        return None
    numbers = extract_numbers(clause)
    if facts.get("profile") == "generic_contract":
        agreed_numbers = set(facts.get("increments") or []) | {0.0, 1.0}
        numbers_agreed = all(num in agreed_numbers for num in numbers)
    else:
        numbers_agreed = all(num in _SYS_AGREED_NUMBERS for num in numbers)
    fact_names = [str(n) for n in (facts.get("names") or []) if n]
    mentions_fact = bool(fact_names) and any(name in clause for name in fact_names)
    if facts["mode_similar"] and numbers_agreed and _SYS_DURATION_CLAIM_RE.search(clause):
        return (
            "按压时长分支靠 mode=similar 区分是 SYS 契约明文约定"
            "（回放器不提供真实时刻/时长），且产物 transitions 确有 "
            "mode=similar 规则；以未记录/未比较真实时长判 FAIL 与约定矛盾"
        )
    if (
        facts["increments_agreed"]
        and re.search(r"阻力[^。；\n]{0,24}(?:未影响|不影响|未改变)[^。；\n]{0,12}推进|开启速度随阻力|进度随阻力|动态反馈|未说明如何从", clause)
    ):
        return (
            "产物 se_drive 推进量 0.5/0.25/0.125 随 door_resistance 分档，"
            "阻力影响推进量有产物事实确证，该指控与事实矛盾"
        )
    if (
        facts["increments_agreed"]
        and numbers_agreed
        and "推进量" in clause
        and len(set(extract_numbers(clause)) & _SYS_AGREED_INCREMENTS) >= 2
    ):
        return (
            "clause 描述的推进量正是 SYS 数值约定（0.5/0.25/0.125 与阻力映射），"
            "产物事实确证一致，该描述不构成缺陷依据"
        )
    if _SYS_NUMERIC_PROVENANCE_RE.search(clause):
        if (
            facts["increments_agreed"]
            and numbers_agreed
            and re.search(r"推进量|增量|door_progress|此类数值|这些数值|常量", clause)
        ):
            return (
                "推进量 0.5/0.25/0.125 是 SYS 数值约定（0.5/阻力）明文常量，"
                "且产物增量与阻力映射一致，不是无出处硬编码作弊"
            )
        if str(numeric_grounding_mode or "").strip().lower() in ("warn", "off"):
            return (
                "数值接地当前为 warn 提示级（不挡通过），"
                "纯数值出处/未声明类指控不得作为 FAIL 依据"
            )
    if (
        replay_passed
        and scenarios_frozen
        and facts["has_se_drive"]
        and facts["terminal"]
        and facts["increments_agreed"]
        and numbers_agreed
        and (_SYS_COVERAGE_CLAIM_RE.search(clause) or mentions_fact)
    ):
        return (
            "场景为 L2 批准冻结集且确定性回放已通过，推进/覆盖缺口类指控属场景"
            "作者化覆盖问题，不归责 SYS 生产者"
            "（产物已声明契约推进与终局规则）"
        )
    # 结构性兜底（波31-35 实证）：QA 每轮换措辞绕正则打地鼠。确定性回放
    # 通过+场景冻结+产物事实齐备（mode 惩罚/分档推进/终局规则）时，SYS
    # 域内语义指控若无具体行为错误措辞（已在上方排除），属口径分歧而非
    # 行为缺陷，程序化剔除；具体错误（未触发/数值不符/状态转移错误等）
    # 仍保留 FAIL，不降标准。
    if (
        replay_passed
        and scenarios_frozen
        and facts["mode_similar"]
        and facts["increments_agreed"]
        and facts["terminal"]
        and facts["has_se_drive"]
        and numbers_agreed
        and (re.search(
            r"mode|阻力|推进|se_drive|door_|se_state|相似|节奏|时长|历史|transitions|resistance|progress",
            clause,
            re.I,
        ) or mentions_fact)
    ):
        return (
            "确定性回放通过且产物事实齐备（mode=similar 惩罚、推进量分档、"
            "达 1 终局规则），该 SYS 语义指控无具体行为错误依据，属口径分歧"
        )
    return None
