"""orchestrator/descoping.py — L2 减重（task descoping）引擎，schema `descoping/v1`。

业务背景
--------
执行层（L3）时间不够时通过 E12 `schedule_pressure_report` 上报
`{available_hours, estimated_remaining_hours, item_states?, velocity?, note?, ...}`；
本模块在 L2 编排层对"尚未开工"的任务做"降质量 / 降范围等级"（不删任务，契约仍须满足），
把工时省出来留给游戏核心部分。执行层（L3）本身暂不改：减重只通过两层输出落地——

1. ``duration_overrides()`` → ``cpm.compute_cpm(..., duration_overrides=...)``：降档后工时折减、重算关键路径；
2. ``quality_directives()`` → E1 顶层 ``quality_directives``：给执行层的质量指令（tier / substeps / acceptance_focus / quality_contract）。

审查口径（.team/report_review.md C4/C5/T6/T7/T11）
-------------------------------------------------
- 仅"尚未开工"任务可减：L2 状态 ∈ {PENDING, READY} 且（报告提供 item_states 时）L3 item 状态为 QUEUED；
  报告 item_states 未列出的任务视为 QUEUED（未开工）；报告没提供 item_states 时仅按 L2 状态判定。
- TECH / INTEG / QA_FINAL（以及任何 ``XINTEG-`` 前缀的跨模块联调任务）永不减重；P0 永不减重（自动/人工均 FORBIDDEN）。
- core 模块任务最多降到 Q2（``protect_core_below``，默认 Q2）；P2 的 Q3→Q2、Q2→Q1 可 AUTO；
  P1 任何降档、任何 Q0 均需人工审批（HUMAN）；Q0 仅限非 core 的 P1/P2，且受 ``max_q0_ratio`` 配额约束（向上取整至少 1）。
- 配额：离开 Q3 的生产任务数（唯一 task 数）/ 全部生产任务数 ≤ ``max_descoped_ratio``（默认 0.35）；
  每任务最多 ``max_steps_per_task``（默认 2）步；总步数 ≤ 生产任务数 × ``max_steps_per_task``。
- 迭代到稳定：每应用一步都用新 duration 重算 CPM；收益 = 重算后的关键路径时长差值（cp_before - cp_after）。
  只降非关键路径任务可能零收益；多条并行关键路径时单步也可能零收益，但持续迭代后合并收益才会显现，
  因此按候选顺序继续评估/应用，直到缺口填平或没有可选项。
- 自动动作仍填不平 → 把 HUMAN 候选按确定性顺序模拟合并为 pending 提案（不应用）：
  若批准可填平 → ``awaiting_approval``；全部可选项都算上仍不够 → ``cannot_meet``。
- Q0 不删任务：保留接口契约与可运行最小占位，quality_contract 显式标注 CONTRACT_PRESERVED。
- 优雅降级：旧式 L3 报告只有 capacity / paused / active_freezes → status="invalid_report"，不做任何减重。
- ``plan_descoping`` 是纯函数：不修改 session / architecture / report / state 入参，不写盘；
  approve/reject 同样只返回新 state（不写盘，由调用方 save_state）。

关于 Q0 可达性（契约推论，重要）
--------------------------------
档位按相邻档逐档下降，每档 1 步：Q3→Q2（1 步）→Q1（2 步）→Q0（3 步）。默认 ``max_steps_per_task=2`` 时
Q3 出发的任务无法在本策略下到达 Q0；要启用 Q0 请把 ``max_steps_per_task`` 设为 ≥3（或 state 中任务已处于
较低档且已用步数 < 上限）。Q0 始终只出现在 HUMAN 候选里，仍需人工批准。

关于 outcome 的 gap 字段
-------------------------
- ``gap_before_hours = estimated_remaining_hours - available_hours``；
- ``gap_after_hours``：仅计算已实际应用的 AUTO 步骤后的缺口 = estimated - cp_gain(auto) - available；
- ``residual_gap_hours``（= ``projected_gap_after_hours``）：把 pending 提案也视为已批准后的剩余缺口；
  无 pending 时等于 ``gap_after_hours``。``cannot_meet`` / ``awaiting_approval`` 用它判断是否填平。
"""

from __future__ import annotations

import copy
import json
import math
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from .cpm import compute_cpm
from .state_store import atomic_write_text, utc_now_iso

SCHEMA_VERSION = "descoping/v1"
QUALITY_DIRECTIVES_SCHEMA_VERSION = "quality-directives/v1"

TIERS = ("Q3", "Q2", "Q1", "Q0")
TIER_INDEX = {tier: idx for idx, tier in enumerate(TIERS)}

# 不可被 config 放宽的硬保护（protected_kinds 只能追加，不能移除这些）
HARD_PROTECTED_KINDS = ("TECH", "INTEG", "QA_FINAL")
XINTEG_PREFIX = "XINTEG-"

# 只有这两个 L2 状态算"尚未开工"
STARTABLE_STATES = ("PENDING", "READY")

# L3 item_states 中视为"未开工"的唯一状态；其他（EXECUTING/SUBMITTED/SCREENING/APPROVED/...）一律视为已开工/已终结
L3_NOT_STARTED_STATE = "QUEUED"

DEFAULT_POLICY: Dict[str, Any] = {
    "enabled": True,
    "factors": {"Q3": 1.0, "Q2": 0.8, "Q1": 0.55, "Q0": 0.25},
    "max_descoped_ratio": 0.35,
    "max_q0_ratio": 0.1,
    "max_steps_per_task": 2,
    "auto_priorities": ["P2"],
    "q0_requires_human": True,
    "protect_core_below": "Q2",  # core 模块任务不得低于 Q2
    "protected_kinds": ["TECH", "INTEG", "QA_FINAL"],
    "tier_notes": {
        "Q3": "完整质量",
        "Q2": "降广度：保留全部必做验收项，缩减次要 polish/数量/表现，工时系数 0.8",
        "Q1": "最小可玩：仅核心验收项 + 简化表现，工时系数 0.55",
        "Q0": "存根/占位：保接口契约、可运行，内容最小占位（CONTRACT_PRESERVED），工时系数 0.25",
    },
}

_POLICY_KEYS = set(DEFAULT_POLICY.keys())
_CONFIG_POLICY_KEYS = ("descoping", "task_descoping", "descoping_policy")

# 候选顺序：P2 非 core → P1 非 core → P2 core → P1 core；其它（不应出现）排最后
_RANK_P2_NONCORE = 0
_RANK_P1_NONCORE = 1
_RANK_P2_CORE = 2
_RANK_P1_CORE = 3
_RANK_OTHER = 4

_Q3_CONTRACT = "完整质量：按原始任务契约与全部验收项执行。"
_Q2_CONTRACT = "降广度（Q2）：任务仍存在、接口契约与全部必做验收项保持不变；缩减次要 polish、次要数量与表现层内容。"
_Q1_CONTRACT = "最小可玩（Q1）：任务仍存在、接口契约保持不变；仅保留核心验收项并简化表现，次要验收项可简化或省略。"
_Q0_CONTRACT = (
    "存根/占位（Q0）：任务与接口契约不得删除；保留可运行的最小占位（可 import / 可调用 / 可运行），"
    "内容最小化并显式标注占位/未完成（CONTRACT_PRESERVED）。"
)


# ---------------------------------------------------------------------------
# 基础小工具
# ---------------------------------------------------------------------------


def _now(now: Optional[str]) -> str:
    if isinstance(now, str) and now.strip():
        return now.strip()
    return utc_now_iso()


def _enum_str(value: Any) -> str:
    """枚举 / 字符串 → str（兼容 Enum.value）。"""
    if value is None:
        return ""
    if hasattr(value, "value") and not isinstance(value, (dict, list, tuple, set)):
        value = value.value
    return str(value)


def _field(obj: Any, name: str, default: Any = None) -> Any:
    """dict 或对象统一取字段（对象缺字段返回 default，不抛异常）。"""
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    try:
        return getattr(obj, name, default)
    except Exception:  # pragma: no cover - 防御异常属性
        return default


def _to_float(value: Any) -> Optional[float]:
    """宽松数值解析（用于 architecture 工时）；bool / 非有限值 / 非法字符串 → None。"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        out = float(value)
    elif isinstance(value, str):
        try:
            out = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    if not math.isfinite(out):
        return None
    return out


def _strict_number(value: Any) -> Optional[float]:
    """严格数值（用于 report）：只接受 int/float（非 bool）且有限。"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        out = float(value)
        return out if math.isfinite(out) else None
    return None


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("true", "1", "yes", "y", "core"):
            return True
        if text in ("false", "0", "no", "n", ""):
            return False
    return default


def _deep_merge(base: Mapping[str, Any], override: Mapping[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = copy.deepcopy(dict(base))
    for key, value in dict(override).items():
        if isinstance(value, Mapping) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


# ---------------------------------------------------------------------------
# 策略（policy）
# ---------------------------------------------------------------------------


def _normalize_policy(policy: Mapping[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = copy.deepcopy(dict(policy))

    out["enabled"] = _as_bool(out.get("enabled"), True)

    # 工时系数：四档必须齐全、非负有限；非法回退默认值
    raw_factors = out.get("factors") if isinstance(out.get("factors"), Mapping) else {}
    factors: Dict[str, float] = {}
    for tier in TIERS:
        value = _to_float(raw_factors.get(tier))
        if value is None or value < 0:
            value = float(DEFAULT_POLICY["factors"][tier])
        factors[tier] = round(float(value), 6)
    out["factors"] = factors

    # 比例：限制在 [0, 1]
    for key in ("max_descoped_ratio", "max_q0_ratio"):
        value = _to_float(out.get(key))
        if value is None:
            value = float(DEFAULT_POLICY[key])
        out[key] = round(max(0.0, min(1.0, float(value))), 6)

    # 每任务最大步数：非负整数；非法回退默认值
    raw_steps = out.get("max_steps_per_task")
    steps: Optional[int] = None
    if not isinstance(raw_steps, bool) and isinstance(raw_steps, (int, float)):
        if float(raw_steps).is_integer() and raw_steps >= 0:
            steps = int(raw_steps)
    out["max_steps_per_task"] = int(DEFAULT_POLICY["max_steps_per_task"]) if steps is None else steps

    # 自动授权优先级：硬规则——只有 P2 允许自动；P1/P0 任何降档都必须人工。
    # config 的 auto_priorities 只能收紧（如 [] 关闭自动），不能把 P1/P0 放宽为自动。
    raw_auto = out.get("auto_priorities")
    if isinstance(raw_auto, str):
        raw_auto = [raw_auto]
    if not isinstance(raw_auto, (list, tuple, set)):
        raw_auto = list(DEFAULT_POLICY["auto_priorities"])
    auto = sorted({str(p).strip().upper() for p in raw_auto if str(p).strip()} & {"P2"})
    out["auto_priorities"] = auto

    # 硬规则：Q0 一律人工（不可通过 config 放宽）
    out["q0_requires_human"] = True

    floor = str(out.get("protect_core_below") or "Q2").strip().upper()
    if floor not in TIERS:
        floor = "Q2"
    out["protect_core_below"] = floor

    raw_kinds = out.get("protected_kinds")
    if isinstance(raw_kinds, str):
        raw_kinds = [raw_kinds]
    if not isinstance(raw_kinds, (list, tuple, set)):
        raw_kinds = list(DEFAULT_POLICY["protected_kinds"])
    kinds = {str(k).strip().upper() for k in raw_kinds if str(k).strip()} | set(HARD_PROTECTED_KINDS)
    out["protected_kinds"] = sorted(kinds)

    notes = copy.deepcopy(DEFAULT_POLICY["tier_notes"])
    raw_notes = out.get("tier_notes")
    if isinstance(raw_notes, Mapping):
        for tier in TIERS:
            if isinstance(raw_notes.get(tier), str) and raw_notes.get(tier).strip():
                notes[tier] = raw_notes[tier]
    out["tier_notes"] = notes
    return out


def policy_from_config(config: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """从完整 runtime config 或 descoping 子块/策略本身解析减重策略，并与 DEFAULT_POLICY 深合并。

    兼容形态：
    - ``None`` → 默认策略；
    - ``{"descoping": {...}, ...}``（完整 runtime config，顶层 descoping 子块）；
    - ``{"orchestrator": {"descoping": {...}}}`` / ``{"runtime": {...}}`` / ``{"orchestrator_runtime": {...}}`` 嵌套；
    - ``{"factors": ..., "max_descoped_ratio": ...}``（descoping 子块或策略本身，含任一策略键即识别）。
    """
    override: Optional[Mapping[str, Any]] = None
    if isinstance(config, Mapping):
        for key in _CONFIG_POLICY_KEYS:
            sub = config.get(key)
            if isinstance(sub, Mapping):
                override = sub
                break
        if override is None:
            for nest in ("orchestrator", "runtime", "orchestrator_runtime", "orchestrator_config"):
                sub = config.get(nest)
                if isinstance(sub, Mapping):
                    for key in _CONFIG_POLICY_KEYS:
                        inner = sub.get(key)
                        if isinstance(inner, Mapping):
                            override = inner
                            break
                if override is not None:
                    break
        if override is None and any(key in config for key in _POLICY_KEYS):
            override = config
    merged = _deep_merge(DEFAULT_POLICY, override or {})
    return _normalize_policy(merged)


def _policy_or_default(policy: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    if policy is None:
        return policy_from_config(None)
    if isinstance(policy, Mapping):
        return policy_from_config(policy)
    return policy_from_config(None)


# ---------------------------------------------------------------------------
# state 读写
# ---------------------------------------------------------------------------


def _state_path(state_root: Any, project_id: str) -> Path:
    root = Path(state_root)
    clean = str(project_id or "").strip()
    if not clean or "/" in clean or "\\" in clean or ".." in clean or clean in (".", ".."):
        raise ValueError(f"非法 project_id: {project_id!r}")
    return root / clean / "descoping_state.json"


def _empty_summary() -> Dict[str, Any]:
    return {"descoped_count": 0, "descoped_ratio": 0.0, "pending_count": 0, "q0_count": 0}


def empty_state(project_id: str, spec_version: Optional[str] = None) -> Dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "project_id": str(project_id or ""),
        "spec_version": spec_version,
        "seq": 0,
        "tiers": {},
        "proposals": [],
        "history": [],
        "last_outcome": None,
        "summary": _empty_summary(),
        # 基准工时快照 {task_id: estimate_hours}：真实 arch-plan/v1 的 tasks 不带 estimate_hours 时，
        # duration_overrides()/cpm 覆盖仍可回退到 plan 时从 session.tasks 记录下的基准工时。
        "baselines": {},
        "production_task_ids": [],
        "production_count": 0,
        "quota_max": 0,
        "q0_cap": 0,
    }


def _rec_tier(rec: Any) -> str:
    """从 tiers[tid] 记录（dict / 字符串 / 非法）解析当前档，默认 Q3。"""
    if isinstance(rec, dict):
        tier = str(rec.get("tier") or "Q3").strip().upper()
        return tier if tier in TIERS else "Q3"
    if isinstance(rec, str):
        tier = rec.strip().upper()
        return tier if tier in TIERS else "Q3"
    return "Q3"


def _rec_steps(rec: Any, tier: str) -> int:
    """已用降档步数：优先显式 steps，否则按 from→tier 的档位差推导。"""
    if isinstance(rec, dict):
        raw = rec.get("steps")
        if not isinstance(raw, bool) and isinstance(raw, (int, float)) and float(raw).is_integer() and raw >= 0:
            return int(raw)
    tier_idx = TIER_INDEX.get(tier, 0)
    frm = _rec_from(rec, tier)
    return max(0, tier_idx - TIER_INDEX.get(frm, 0))


def _valid_from(raw_from: Any, tier: str) -> bool:
    """from 是否是相对目标/当前档 tier 合法的原始档：必须是更高档（索引更小），或同为 Q3。"""
    if not isinstance(raw_from, str) or raw_from not in TIERS or tier not in TIERS:
        return False
    if raw_from == tier:
        return tier == "Q3"
    return TIER_INDEX[raw_from] < TIER_INDEX[tier]


def _rec_from(rec: Any, tier: str) -> str:
    """原始档（from）：优先显式 from，其次按 steps 推导，最后 Q3。"""
    if isinstance(rec, dict):
        raw_from = str(rec.get("from") or "").strip().upper()
        if _valid_from(raw_from, tier):
            return raw_from
        raw_steps = rec.get("steps")
        if (
            not isinstance(raw_steps, bool)
            and isinstance(raw_steps, (int, float))
            and float(raw_steps).is_integer()
            and raw_steps >= 0
        ):
            idx = TIER_INDEX.get(tier, 0) - int(raw_steps)
            idx = max(0, min(TIER_INDEX.get(tier, 0), idx))
            return TIERS[idx]
    return "Q3"


def _normalize_state(raw: Any, project_id: str = "") -> Dict[str, Any]:
    """把（可能来自旧版本/手工构造/残缺的）state 归一为完整结构；不修改入参。"""
    base = empty_state(project_id)
    if not isinstance(raw, dict):
        return base
    out: Dict[str, Any] = copy.deepcopy(raw)
    out["schema_version"] = str(out.get("schema_version") or SCHEMA_VERSION)
    out["project_id"] = str(raw.get("project_id") or project_id or "")
    out.setdefault("spec_version", None)

    raw_seq = raw.get("seq")
    seq = 0
    if not isinstance(raw_seq, bool):
        try:
            seq = int(raw_seq or 0)
        except (TypeError, ValueError):
            seq = 0
    out["seq"] = max(0, seq)

    tiers: Dict[str, Dict[str, Any]] = {}
    raw_tiers = raw.get("tiers")
    if isinstance(raw_tiers, dict):
        for tid, rec in raw_tiers.items():
            if not isinstance(tid, str) or not tid:
                continue
            tier = _rec_tier(rec)
            if rec is None:
                continue
            # 只保留已降档（tier != Q3）记录；Q3 即"完整质量"，无需存 tiers
            if tier == "Q3":
                continue
            nrec: Dict[str, Any] = copy.deepcopy(rec) if isinstance(rec, dict) else {}
            nrec["tier"] = tier
            nrec["from"] = _rec_from(rec, tier)
            nrec["steps"] = _rec_steps(rec, tier)
            if not isinstance(nrec.get("authorization"), str) or nrec.get("authorization") not in ("auto", "human"):
                nrec["authorization"] = "auto" if tier != "Q3" else "human"
            nrec.setdefault("updated_at", None)
            # 注意：不主动补 proposal_id 键——auto 降档记录带 proposal_id=None，人工降档记录带提案号；
            # 载入的旧记录缺该键时保持原样，避免 invalid_report 等"不改任何"路径改写入参的等价形态。
            tiers[tid] = nrec
    out["tiers"] = tiers

    raw_props = raw.get("proposals")
    props: List[Dict[str, Any]] = []
    if isinstance(raw_props, list):
        for p in raw_props:
            if not isinstance(p, dict):
                continue
            nprop = copy.deepcopy(p)
            pid = str(nprop.get("proposal_id") or "")
            nprop["proposal_id"] = pid
            if nprop.get("status") not in ("pending", "approved", "rejected", "superseded"):
                nprop["status"] = "pending"
            if not isinstance(nprop.get("changes"), list):
                nprop["changes"] = []
            nprop.setdefault("created_at", None)
            nprop.setdefault("report", {})
            nprop.setdefault("outcome", {})
            nprop.setdefault("decision", None)
            props.append(nprop)
    out["proposals"] = props

    raw_hist = raw.get("history")
    out["history"] = copy.deepcopy(raw_hist) if isinstance(raw_hist, list) else []

    raw_bases = raw.get("baselines")
    bases: Dict[str, float] = {}
    if isinstance(raw_bases, dict):
        for tid, val in raw_bases.items():
            num = _to_float(val)
            if num is not None and str(tid):
                bases[str(tid)] = round(max(0.0, num), 2)
    out["baselines"] = bases

    if "last_outcome" not in out:
        out["last_outcome"] = None
    if not isinstance(out.get("summary"), dict):
        out["summary"] = _empty_summary()
    return out


def load_state(state_root: Any, project_id: str) -> Dict[str, Any]:
    """读取 ``<state_root>/<project_id>/descoping_state.json``；不存在 / 坏 JSON / 非对象 → empty_state。"""
    path = _state_path(state_root, project_id)
    try:
        if not path.is_file():
            return empty_state(project_id)
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        return empty_state(project_id)
    if not isinstance(raw, dict):
        return empty_state(project_id)
    return _normalize_state(raw, project_id)


def save_state(state_root: Any, project_id: str, state: dict) -> None:
    """原子写入 ``<state_root>/<project_id>/descoping_state.json``（tmp + fsync + os.replace）。"""
    if not isinstance(state, dict):
        raise TypeError("descoping state 必须是 dict")
    path = _state_path(state_root, project_id)
    payload = json.dumps(state, ensure_ascii=False, indent=2) + "\n"
    atomic_write_text(path, payload)


# ---------------------------------------------------------------------------
# architecture / session 解析
# ---------------------------------------------------------------------------


def _arch_modules(architecture: Any) -> Dict[str, Dict[str, Any]]:
    raw = _field(architecture, "modules")
    out: Dict[str, Dict[str, Any]] = {}
    if isinstance(raw, dict):
        for key, value in raw.items():
            if not isinstance(value, dict):
                continue
            mid = str(value.get("module_id") or value.get("id") or value.get("name") or key)
            out[mid] = value
    elif isinstance(raw, (list, tuple)):
        for item in raw:
            if not isinstance(item, dict):
                continue
            mid = item.get("module_id") or item.get("id") or item.get("name")
            if mid:
                out[str(mid)] = item
    return out


def _arch_tasks(architecture: Any) -> Dict[str, Dict[str, Any]]:
    raw = _field(architecture, "tasks")
    out: Dict[str, Dict[str, Any]] = {}
    if isinstance(raw, dict):
        for key, value in raw.items():
            if not isinstance(value, dict):
                continue
            tid = str(value.get("task_id") or value.get("id") or key)
            out[tid] = value
    elif isinstance(raw, (list, tuple)):
        for item in raw:
            if not isinstance(item, dict):
                continue
            tid = item.get("task_id") or item.get("id")
            if tid:
                out[str(tid)] = item
    return out


def _arch_index(architecture: Any) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Dict[str, Any]], Dict[str, str]]:
    """返回 (modules_by_id, arch_tasks_by_id, task_id→module_id)。兼容 tasks/modules 为 list 或 dict、任务内嵌于模块。"""
    modules = _arch_modules(architecture)
    arch_tasks = _arch_tasks(architecture)
    module_of: Dict[str, str] = {}
    for mid, mod in modules.items():
        nested = mod.get("tasks")
        if isinstance(nested, (list, tuple)):
            for item in nested:
                if not isinstance(item, dict):
                    continue
                tid = item.get("task_id") or item.get("id")
                if not tid:
                    continue
                tid_s = str(tid)
                module_of.setdefault(tid_s, mid)
                merged = dict(item)
                merged.setdefault("module_id", mid)
                arch_tasks.setdefault(tid_s, merged)
        tids = mod.get("task_ids")
        if isinstance(tids, (list, tuple)):
            for tid in tids:
                if isinstance(tid, str) and tid:
                    module_of.setdefault(tid, mid)
    return modules, arch_tasks, module_of


def _module_id_for(tid: str, arch_task: Mapping[str, Any], module_of: Mapping[str, str]) -> str:
    mid = _field(arch_task, "module_id") or _field(arch_task, "module") or module_of.get(tid)
    return str(mid) if mid is not None else ""


def _session_tasks(session: Any) -> Dict[str, Any]:
    raw = _field(session, "tasks")
    if isinstance(raw, dict):
        return {str(k): v for k, v in raw.items() if v is not None}
    if isinstance(raw, (list, tuple)):
        out: Dict[str, Any] = {}
        for task in raw:
            tid = _field(task, "task_id")
            if tid:
                out[str(tid)] = task
        return out
    return {}


# 调度字段：compute_cpm 会把 es/ef/ls/... 写回传入的 TaskRecord 对象。为保持 plan_descoping 的"纯函数"语义
# （不改 session），调用前快照这些字段、调用后原样恢复。
_SCHEDULE_FIELDS = (
    "es",
    "ef",
    "ls",
    "lf",
    "slack",
    "is_critical",
    "on_main_critical_path",
    "resource_wait_hours",
)
_MISSING = object()


def _snapshot_task_schedule(tasks: Any) -> List[Tuple[Any, Dict[str, Any]]]:
    snaps: List[Tuple[Any, Dict[str, Any]]] = []
    items = tasks.values() if isinstance(tasks, Mapping) else (tasks or [])
    for task in items:
        if task is None:
            continue
        snap: Dict[str, Any] = {}
        for fname in _SCHEDULE_FIELDS:
            try:
                snap[fname] = getattr(task, fname)
            except Exception:
                snap[fname] = _MISSING
        snaps.append((task, snap))
    return snaps


def _restore_task_schedule(snaps: Any) -> None:
    for task, snap in snaps or []:
        for fname, value in snap.items():
            try:
                if value is _MISSING:
                    try:
                        delattr(task, fname)
                    except Exception:
                        pass
                else:
                    setattr(task, fname, value)
            except Exception:
                pass


def _lead_pillars(session: Any, architecture: Any) -> List[str]:
    raw = _field(session, "lead_pillars")
    if isinstance(raw, (list, tuple)) and raw:
        return [str(x) for x in raw]
    if isinstance(architecture, Mapping):
        raw2 = architecture.get("lead_pillars")
        if isinstance(raw2, (list, tuple)):
            return [str(x) for x in raw2]
    return []


def _state_tiers(state: Any) -> Dict[str, Any]:
    if isinstance(state, Mapping) and isinstance(state.get("tiers"), Mapping):
        return dict(state["tiers"])
    return {}


def _hard_protected(tid: str, kind: str, policy: Mapping[str, Any]) -> Tuple[bool, str]:
    """(是否硬保护, 原因)。TECH/INTEG/QA_FINAL/XINTEG 以及 policy.protected_kinds 永不减重。"""
    if str(tid).upper().startswith(XINTEG_PREFIX):
        return True, f"XINTEG 跨模块联调任务（{tid}）永不减重"
    kind_u = str(kind or "").strip().upper()
    protected = {str(k).strip().upper() for k in (policy.get("protected_kinds") or [])} | set(HARD_PROTECTED_KINDS)
    if kind_u and kind_u in protected:
        return True, f"受保护工种 {kind_u} 永不减重"
    return False, ""


def _candidate_rank(priority: str, core: bool) -> int:
    if priority == "P2":
        return _RANK_P2_CORE if core else _RANK_P2_NONCORE
    if priority == "P1":
        return _RANK_P1_CORE if core else _RANK_P1_NONCORE
    return _RANK_OTHER


def _quality_contract(tier: str, *, core: bool = False, note: str = "") -> str:
    base = {"Q3": _Q3_CONTRACT, "Q2": _Q2_CONTRACT, "Q1": _Q1_CONTRACT, "Q0": _Q0_CONTRACT}.get(tier, _Q3_CONTRACT)
    if core and tier == "Q2":
        base = "降广度（Q2，core 模块保护档，最低只能到 Q2）：保留全部必做验收项与核心表现，仅允许次要 polish/数量/表现缩减；接口契约不变。"
    text = base
    if note and note not in text:
        text = f"{text}（档位说明：{note}）"
    return text


def _tier_instruction(tier: str) -> str:
    if tier == "Q2":
        return "按原 substeps 全部执行但按 Q2 降广度要求精简次要 polish/数量/表现；acceptance_focus 中标注为必做的验收项全部仍须通过。"
    if tier == "Q1":
        return "只实现核心 substeps 与核心验收项，标注可简化/可裁剪的次要项允许简化；acceptance_focus 中核心项必须通过。"
    if tier == "Q0":
        return "仅实现可运行的最小占位以保住接口契约（可 import / 可调用 / 可运行），不要求完整内容；acceptance_focus 只验证契约存在与可运行（CONTRACT_PRESERVED）。"
    return "按原始完整质量执行。"


def _item_text(item: Any) -> str:
    if isinstance(item, str):
        return item.strip()
    if isinstance(item, Mapping):
        for key in ("text", "title", "description", "name", "step", "content", "item"):
            value = item.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        try:
            return json.dumps(item, ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError):
            return str(item).strip()
    if item is None:
        return ""
    return str(item).strip()


def _tier_substeps(substeps: Iterable[Any], tier: str, task_id: str = "", title: str = "") -> List[str]:
    items = [_item_text(s) for s in (substeps or [])]
    items = [s for s in items if s]
    if not items:
        if tier == "Q0":
            return [
                f"[Q0 存根占位/仅保契约] {task_id or '任务'}{('（' + title + '）') if title else ''}：保留接口契约，提供可运行的最小占位实现（CONTRACT_PRESERVED）。"
            ]
        return []
    out: List[str] = []
    total = len(items)
    half = max(1, (total + 1) // 2)
    for idx, text in enumerate(items):
        if tier == "Q2":
            out.append(f"[Q2 降广度] {text}")
        elif tier == "Q1":
            if idx < half:
                out.append(f"[Q1 最小可玩·核心必做] {text}")
            else:
                out.append(f"[Q1 简化/可裁剪] {text}")
        elif tier == "Q0":
            if idx == 0:
                out.append(f"[Q0 存根占位/仅保契约] {text}（以可运行最小占位保住契约，CONTRACT_PRESERVED）")
            else:
                out.append(f"[Q0 可省略/仅保接口说明] {text}")
        else:
            out.append(f"[{tier}] {text}")
    return out


def _tier_acceptance(items: Iterable[Any], tier: str, *, core: bool = False) -> List[str]:
    texts = [_item_text(a) for a in (items or [])]
    texts = [s for s in texts if s]
    if not texts:
        if tier == "Q0":
            return ["[Q0 最低校验] 任务存在且接口契约不变；占位实现可运行 / 可导入（CONTRACT_PRESERVED）"]
        return []
    out: List[str] = []
    total = len(texts)
    half = max(1, (total + 1) // 2)
    for idx, text in enumerate(texts):
        if tier == "Q2":
            out.append(f"[Q2 必做·保留] {text}")
        elif tier == "Q1":
            if idx < half:
                out.append(f"[Q1 核心必做] {text}")
            else:
                out.append(f"[Q1 次要·可简化] {text}")
        elif tier == "Q0":
            out.append(f"[Q0 最低校验·契约/可运行] {text}（内容可占位，CONTRACT_PRESERVED）")
        else:
            out.append(text)
    return out


# ---------------------------------------------------------------------------
# 对外：档位 / 工时 / 质量指令
# ---------------------------------------------------------------------------


def task_tier(state: Any, task_id: str) -> str:
    """任务当前档位，默认 Q3。"""
    tiers = _state_tiers(state)
    return _rec_tier(tiers.get(task_id))


def duration_overrides(
    architecture: Any, state: Any, policy: Optional[Mapping[str, Any]] = None
) -> Dict[str, float]:
    """返回 {task_id: effective_hours} 供 cpm.compute_cpm(duration_overrides=...) 使用。

    只对 tiers 中已降档（tier != Q3）的任务按 factor 覆盖；未降档任务不返回（cpm 回退到原 estimate_hours）。
    基准工时取 architecture["tasks"][*]["estimate_hours"]；缺失（或非数值）的任务不产生 override。
    覆盖值是"有效工时"（estimate 的替代），cpm 仍会按旧语义追加 delay_hours。
    """
    pol = _policy_or_default(policy)
    tiers = _state_tiers(state)
    _, arch_tasks, _ = _arch_index(architecture)
    base_hours: Dict[str, float] = {}
    for tid, task in arch_tasks.items():
        hours = _to_float(_field(task, "estimate_hours"))
        if hours is not None:
            base_hours[tid] = hours
    # 回退：真实 arch-plan/v1 的 tasks 条目不含 estimate_hours（工时在 session.tasks 上）。
    # plan_descoping 已把基准工时快照进 state["baselines"]，这里在 arch 缺失时回退使用，
    # 保证 engine._duration_overrides(arch, state) 能算出覆盖值；arch 自带 estimate_hours 时始终优先。
    state_bases = state.get("baselines") if isinstance(state, Mapping) else None
    if isinstance(state_bases, Mapping):
        for tid in tiers:
            tid_s = str(tid)
            if tid_s in base_hours:
                continue
            hours = _to_float(state_bases.get(tid_s))
            if hours is None:
                hours = _to_float(state_bases.get(tid))
            if hours is not None:
                base_hours[tid_s] = hours
    out: Dict[str, float] = {}
    for tid, rec in tiers.items():
        tier = _rec_tier(rec)
        if tier == "Q3":
            continue
        if tid not in base_hours:
            continue
        out[str(tid)] = round(max(0.0, base_hours[tid] * float(pol["factors"][tier])), 2)
    return out


def quality_directives(
    architecture: Any,
    state: Any,
    policy: Optional[Mapping[str, Any]] = None,
    *,
    task_ids: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """生成给执行层（E1）的质量指令，schema `quality-directives/v1`。

    只列被降档（tier != Q3）的任务；task_ids 给定时只保留其中被降档的任务。
    substeps / acceptance_focus 从 architecture["tasks"] 取并加 tier 提示；未列出的任务按 Q3 完整质量执行。
    """
    pol = _policy_or_default(policy)
    tiers = _state_tiers(state)
    modules, arch_tasks, module_of = _arch_index(architecture)
    wanted = {str(t) for t in task_ids} if task_ids is not None else None

    out_tiers: Dict[str, Dict[str, Any]] = {}
    for tid, rec in tiers.items():
        tid_s = str(tid)
        if wanted is not None and tid_s not in wanted:
            continue
        tier = _rec_tier(rec)
        if tier == "Q3":
            continue
        from_tier = _rec_from(rec, tier)
        at = arch_tasks.get(tid_s) or {}
        mid = _module_id_for(tid_s, at, module_of)
        mod = modules.get(mid) or {}
        core = _as_bool(mod.get("core"), False) if mod else False
        priority = _enum_str(_field(at, "priority") or "").strip().upper()
        kind = _enum_str(_field(at, "kind") or "").strip().upper()
        title = str(_field(at, "title") or tid_s)
        note = str(pol["tier_notes"].get(tier) or "")
        factors = pol["factors"]
        raw_substeps = _field(at, "substeps")
        raw_acceptance = _field(at, "acceptance_focus")
        if raw_acceptance is None:
            raw_acceptance = _field(at, "acceptance")
        out_tiers[tid_s] = {
            "tier": tier,
            "from": from_tier,
            "factor": factors[tier],
            "factor_from": factors.get(from_tier, 1.0),
            "quality_contract": _quality_contract(tier, core=core, note=note),
            "substeps": _tier_substeps(raw_substeps if isinstance(raw_substeps, (list, tuple)) else [], tier, tid_s, title),
            "acceptance_focus": _tier_acceptance(raw_acceptance if isinstance(raw_acceptance, (list, tuple)) else [], tier, core=core),
            "instructions": _tier_instruction(tier),
            "task_id": tid_s,
            "title": title,
            "module_id": mid,
            "priority": priority,
            "core": core,
            "kind": kind,
            "note": note,
            "steps": _rec_steps(rec, tier),
            "authorization": rec.get("authorization") if isinstance(rec, dict) else None,
        }

    by_tier = {"Q2": 0, "Q1": 0, "Q0": 0}
    for entry in out_tiers.values():
        by_tier[entry["tier"]] = by_tier.get(entry["tier"], 0) + 1
    return {
        "schema_version": QUALITY_DIRECTIVES_SCHEMA_VERSION,
        "tiers": out_tiers,
        "summary": {
            "total": len(out_tiers),
            "descoped_tasks": len(out_tiers),
            "by_tier": by_tier,
            "task_ids": sorted(out_tiers.keys()),
            "architecture_tasks_known": bool(arch_tasks),
            "filtered_by_task_ids": wanted is not None,
        },
        "notes": (
            "仅列已降档（tier != Q3）的任务；未列出的任务按 Q3 完整质量执行。"
            "减重不删任务、不删契约：任务仍存在且契约仍须满足；Q0 为存根/占位（CONTRACT_PRESERVED），不是删除。"
            "substeps/acceptance_focus 由 architecture 原项加 tier 提示生成：Q2 保留全部必做验收项；Q1 仅核心项必做；Q0 仅保契约与可运行。"
        ),
        "tier_notes": copy.deepcopy(pol["tier_notes"]),
        "policy": {
            "factors": copy.deepcopy(pol["factors"]),
            "protect_core_below": pol["protect_core_below"],
            "q0_requires_human": pol["q0_requires_human"],
        },
    }


# ---------------------------------------------------------------------------
# 规划器内部实现
# ---------------------------------------------------------------------------


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_report(report: Any) -> Tuple[Optional[float], Optional[float], Optional[Dict[str, Any]], List[str]]:
    """校验 E12 调度压力报告。返回 (available, estimated, item_states, errors)。

    旧式报告（只有 capacity / paused / active_freezes，没有 available_hours / estimated_remaining_hours）
    信息不足：errors 非空，由 plan_descoping 返回 status="invalid_report"（不抛异常、不改任何 tiers）。
    """
    errors: List[str] = []
    if not isinstance(report, dict):
        return None, None, None, [f"report 必须是对象/dict（实际 {type(report).__name__}）"]

    has_available = "available_hours" in report and report.get("available_hours") is not None
    has_estimated = "estimated_remaining_hours" in report and report.get("estimated_remaining_hours") is not None
    available: Optional[float] = None
    estimated: Optional[float] = None

    if not has_available:
        errors.append(
            "缺少 available_hours：旧式/信息不足报告（仅 capacity/paused/active_freezes 等）不自动减重，等待 L3 提供更完整的 schedule_pressure_report"
        )
    else:
        available = _strict_number(report.get("available_hours"))
        if available is None:
            errors.append("available_hours 必须是有限数值（number）")
        elif available <= 0:
            errors.append("available_hours 必须 > 0（可用工时为 0 或负数无法据此减重）")
            available = None

    if not has_estimated:
        errors.append("缺少 estimated_remaining_hours：无法判断剩余工作量缺口，不自动减重")
    else:
        estimated = _strict_number(report.get("estimated_remaining_hours"))
        if estimated is None:
            errors.append("estimated_remaining_hours 必须是有限数值（number）")
        elif estimated < 0:
            errors.append("estimated_remaining_hours 必须 >= 0")
            estimated = None

    item_states: Optional[Dict[str, Any]] = None
    raw_items = report.get("item_states")
    if raw_items is not None:
        if isinstance(raw_items, dict):
            item_states = {str(k): v for k, v in raw_items.items()}
        else:
            errors.append("item_states 必须为 {task_id: 状态} 对象（可省略）")

    return available, estimated, item_states, errors


def _norm_item_state(value: Any) -> str:
    text = _enum_str(value).strip().upper()
    return text or L3_NOT_STARTED_STATE


class _Planner:
    """一次 plan_descoping 调用的内部规划器：持有任务元数据、配额、CPM 缓存与授权评估。"""

    def __init__(
        self,
        session_tasks: Dict[str, Any],
        architecture: Any,
        policy: Dict[str, Any],
        lead_pillars: List[str],
        item_states: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.session_tasks = session_tasks
        self.architecture = architecture
        self.policy = policy
        self.lead_pillars = list(lead_pillars or [])
        self.item_states = item_states
        self.meta = self._build_meta()
        self.production_ids = sorted(
            tid for tid, m in self.meta.items() if not _hard_protected(tid, m["kind"], policy)[0]
        )
        self._cache: Dict[Any, Dict[str, Any]] = {}

    # -- 元数据 ---------------------------------------------------------

    def _build_meta(self) -> Dict[str, Dict[str, Any]]:
        modules, arch_tasks, module_of = _arch_index(self.architecture)
        meta: Dict[str, Dict[str, Any]] = {}
        for tid, task in self.session_tasks.items():
            tid_s = str(tid)
            at = arch_tasks.get(tid_s) or {}
            mid = _module_id_for(tid_s, at, module_of)
            if not mid:
                mid = str(_field(task, "module_id") or _field(task, "gdd_ref") or "")
            mod = modules.get(mid) or {}
            kind = _enum_str(_field(at, "kind") or _field(task, "kind")).strip().upper()
            priority = _enum_str(_field(at, "priority") or _field(task, "priority") or "P0").strip().upper() or "P0"
            title = str(_field(at, "title") or _field(task, "title") or tid_s)
            base = _to_float(_field(at, "estimate_hours"))
            if base is None:
                # 真实 arch-plan/v1 的 tasks 不带 estimate_hours（基准工时在 session.tasks 上）→ 回退。
                base = _to_float(_field(task, "estimate_hours"))
            core_raw = mod.get("core") if mod else None
            if core_raw is None and mod:
                core_raw = mod.get("is_core")
            meta[tid_s] = {
                "task_id": tid_s,
                "title": title,
                "kind": kind,
                "priority": priority,
                "module_id": mid,
                "module_known": bool(mod),
                "core": _as_bool(core_raw, False) if mod else False,
                "pillar": str(mod.get("pillar") or _field(at, "pillar") or ""),
                "base_hours": base,
                "l2_state": _enum_str(_field(task, "state")).strip().upper(),
                "arch_task": at,
            }
        return meta

    # -- 配额 / 统计 -----------------------------------------------------

    def quota_info(self) -> Dict[str, Any]:
        pc = len(self.production_ids)
        ratio = float(self.policy["max_descoped_ratio"])
        q0_ratio = float(self.policy["max_q0_ratio"])
        max_steps = int(self.policy["max_steps_per_task"])
        quota_max = int(math.floor(ratio * pc + 1e-9)) if pc > 0 else 0
        quota_max = max(0, min(pc, quota_max))
        q0_cap = max(1, int(math.ceil(q0_ratio * pc - 1e-9))) if pc > 0 else 0
        q0_cap = max(0, min(pc, q0_cap))
        return {
            "production_count": pc,
            "quota_max": quota_max,
            "q0_cap": q0_cap,
            "q0_ratio": q0_ratio,
            "ratio": ratio,
            "max_steps_per_task": max_steps,
            "total_step_cap": pc * max_steps,
        }

    def counts(self, tiers: Mapping[str, Any]) -> Dict[str, int]:
        descoped = 0
        q0 = 0
        steps = 0
        for tid in self.production_ids:
            rec = tiers.get(tid)
            tier = _rec_tier(rec)
            if tier != "Q3":
                descoped += 1
            if tier == "Q0":
                q0 += 1
            steps += _rec_steps(rec, tier)
        return {"descoped": descoped, "q0": q0, "steps_used": steps}

    # -- 工时 / CPM ------------------------------------------------------

    def overrides_for(self, tiers: Mapping[str, Any]) -> Dict[str, float]:
        factors = self.policy["factors"]
        out: Dict[str, float] = {}
        for tid, rec in (tiers or {}).items():
            tier = _rec_tier(rec)
            if tier == "Q3":
                continue
            m = self.meta.get(str(tid))
            if not m or m.get("base_hours") is None:
                continue
            out[str(tid)] = round(max(0.0, float(m["base_hours"]) * float(factors[tier])), 2)
        return out

    def bundle(self, overrides: Mapping[str, float]) -> Dict[str, Any]:
        """对当前 session 任务深拷贝后重算 CPM（带缓存）；返回 cp / total / critical / slack。"""
        key = tuple(sorted((str(k), round(float(v), 4)) for k, v in (overrides or {}).items()))
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        tasks = [copy.deepcopy(t) for t in self.session_tasks.values()]
        if not tasks:
            info: Dict[str, Any] = {"cp": 0.0, "total": 0.0, "critical": set(), "slack": {}, "main_path": []}
        else:
            summary = compute_cpm(
                tasks,
                self.lead_pillars,
                duration_overrides={str(k): float(v) for k, v in (overrides or {}).items()},
            )
            info = {
                "cp": round(float(summary.cp_length_hours), 2),
                "total": round(float(summary.total_all_hours), 2),
                "critical": {t.task_id for t in tasks if getattr(t, "is_critical", False)},
                "slack": {t.task_id: round(float(getattr(t, "slack", 0.0) or 0.0), 2) for t in tasks},
                "main_path": list(summary.main_path or []),
            }
        self._cache[key] = info
        return info

    # -- 授权评估 --------------------------------------------------------

    def evaluate(self, tid: str, tiers: Mapping[str, Any], counts: Mapping[str, int]) -> Dict[str, Any]:
        """评估"该任务再降一档"的授权。返回 {kind: eligible|forbidden, to_tier, authorization, reason, rank}。"""
        m = self.meta.get(tid)
        cur_tier = _rec_tier(tiers.get(tid))

        def forbidden(to_tier: Optional[str], reason: str) -> Dict[str, Any]:
            return {"kind": "forbidden", "to_tier": to_tier, "authorization": None, "reason": reason, "rank": _RANK_OTHER}

        if m is None:
            return forbidden(None, "任务不在当前 session.tasks 中")
        if cur_tier == "Q0":
            return forbidden("Q0", "已处于最低档 Q0，无可再降")
        to_tier = TIERS[TIER_INDEX[cur_tier] + 1]

        hard, hreason = _hard_protected(tid, m["kind"], self.policy)
        if hard:
            return forbidden(to_tier, hreason)

        if m["priority"] == "P0":
            return forbidden(to_tier, "P0 任务不可减重（任何降档均禁止）")
        if m["priority"] not in ("P1", "P2"):
            return forbidden(to_tier, f"优先级 {m['priority'] or '未知'} 不在可减重范围（仅 P1/P2）")

        # 只减尚未开工：L2 侧状态必须是 PENDING / READY
        if m["l2_state"] not in STARTABLE_STATES:
            return forbidden(
                to_tier,
                f"L2 状态 {m['l2_state'] or '未知'} 非尚未开工（仅 PENDING/READY 可减重；RUNNING/WAITING_VERIFY/WAITING_DECISION/SUCCEEDED/FAILED 等一律不可减）",
            )
        # 只减尚未开工：L3 item 状态（报告提供 item_states 时）必须是 QUEUED；未列出视为 QUEUED
        if self.item_states is not None:
            l3_state = _norm_item_state(self.item_states.get(tid, L3_NOT_STARTED_STATE))
            if l3_state != L3_NOT_STARTED_STATE:
                return forbidden(
                    to_tier,
                    f"执行层 item 状态为 {l3_state}（非 QUEUED），已开工/已终结任务不可减重",
                )

        base = m.get("base_hours")
        if base is None or float(base) <= 0:
            return forbidden(to_tier, "architecture 缺少有效的 estimate_hours（缺失或 ≤ 0），无法计算减重工时")

        # core 模块任务最多降到 protect_core_below（默认 Q2）
        if m["core"]:
            floor = self.policy["protect_core_below"]
            if TIER_INDEX[to_tier] > TIER_INDEX[floor]:
                return forbidden(
                    to_tier,
                    f"core 模块 {m['module_id'] or '?'} 的任务最多降到 {floor}（protect_core_below），目标 {to_tier} 被禁止",
                )

        qi = self.quota_info()
        max_steps = int(self.policy["max_steps_per_task"])
        used_steps = _rec_steps(tiers.get(tid), cur_tier)
        if used_steps + 1 > max_steps:
            return forbidden(
                to_tier,
                f"已达每任务最大降档步数 max_steps_per_task={max_steps}（已降 {used_steps} 档）",
            )
        if counts["steps_used"] + 1 > qi["total_step_cap"]:
            return forbidden(
                to_tier,
                f"已达总降档步数上限 {qi['total_step_cap']}（生产任务数 {qi['production_count']} × 每任务 {max_steps} 步）",
            )

        # 配额：离开 Q3 的生产任务唯一数 ≤ floor(max_descoped_ratio * 生产任务数)
        if cur_tier == "Q3" and counts["descoped"] + 1 > qi["quota_max"]:
            return forbidden(
                to_tier,
                f"减重配额已满：已离开 Q3 的生产任务 {counts['descoped']}/{qi['quota_max']}（max_descoped_ratio={qi['ratio']} × 生产任务数 {qi['production_count']}，向下取整）",
            )
        # Q0 配额：累计 Q0 数 ≤ max(1, ceil(max_q0_ratio * 生产任务数))
        if to_tier == "Q0" and counts["q0"] + 1 > qi["q0_cap"]:
            return forbidden(
                to_tier,
                f"Q0 累计配额已满：{counts['q0']}/{qi['q0_cap']}（max_q0_ratio={qi['q0_ratio']} × 生产任务数 {qi['production_count']}，向上取整至少 1）",
            )

        # 授权矩阵：Q0 一律 HUMAN；P2 自动；P1 人工
        if to_tier == "Q0" and self.policy.get("q0_requires_human", True):
            auth = "human"
        elif m["priority"] in self.policy["auto_priorities"]:
            auth = "auto"
        else:
            auth = "human"
        return {
            "kind": "eligible",
            "to_tier": to_tier,
            "authorization": auth,
            "reason": "",
            "rank": _candidate_rank(m["priority"], bool(m["core"])),
        }

    def build_change(
        self,
        tid: str,
        cur_tier: str,
        to_tier: str,
        authorization: str,
        cp_gain: float,
        gap_now: float,
        tiers: Mapping[str, Any],
    ) -> Dict[str, Any]:
        m = self.meta[tid]
        base = float(m["base_hours"])
        factors = self.policy["factors"]
        hours_before = round(base * float(factors[cur_tier]), 2)
        hours_after = round(base * float(factors[to_tier]), 2)
        steps_before = _rec_steps(tiers.get(tid), cur_tier)
        reason = _change_reason(
            priority=m["priority"],
            core=bool(m["core"]),
            module_id=m["module_id"],
            cur_tier=cur_tier,
            to_tier=to_tier,
            hours_before=hours_before,
            hours_after=hours_after,
            cp_gain=cp_gain,
            gap_now=gap_now,
            authorization=authorization,
        )
        return {
            "task_id": tid,
            "title": m["title"],
            "module_id": m["module_id"],
            "priority": m["priority"],
            "core": bool(m["core"]),
            "kind": m["kind"],
            "pillar": m["pillar"],
            "from_tier": cur_tier,
            "to_tier": to_tier,
            # 别名：兼容 engine._descoping_event_payload 读取的 from/to/cp_gain_hours 键
            "from": cur_tier,
            "to": to_tier,
            "authorization": authorization,
            "factor": factors[to_tier],
            "factor_from": factors[cur_tier],
            "base_hours": round(base, 2),
            "hours_before": hours_before,
            "hours_after": hours_after,
            "saved_hours": round(hours_before - hours_after, 2),
            "cp_gain_estimate_hours": round(cp_gain, 2),
            "cp_gain_hours": round(cp_gain, 2),
            "steps_before": steps_before,
            "steps_after": steps_before + 1,
            "quality_contract": _quality_contract(
                to_tier, core=bool(m["core"]), note=str(self.policy["tier_notes"].get(to_tier) or "")
            ),
            "reason": reason,
        }


def _change_reason(
    *,
    priority: str,
    core: bool,
    module_id: str,
    cur_tier: str,
    to_tier: str,
    hours_before: float,
    hours_after: float,
    cp_gain: float,
    gap_now: float,
    authorization: str,
) -> str:
    scope = f"core 模块 {module_id or '?'}" if core else f"非 core 模块 {module_id or '?'}"
    head = f"{priority} {scope}任务"
    if authorization == "auto":
        action = f"P2 自动降档 {cur_tier}→{to_tier}"
    elif to_tier == "Q0":
        action = f"Q0 存根/占位一律需人工审批：{cur_tier}→{to_tier}"
    elif core:
        action = f"core 任务受保护（最低 {to_tier if to_tier == 'Q2' else 'Q2'}），{cur_tier}→{to_tier} 需人工审批"
    else:
        action = f"{priority} 任务非自动档，{cur_tier}→{to_tier} 需人工审批"
    if cp_gain > 0:
        gain_txt = f"重算后关键路径缩短 {cp_gain:.2f}h"
    else:
        gain_txt = "当前非关键路径/并行路径未缩短（关键路径 0.00h），继续迭代"
    return (
        f"{head}：{action}；工时 {hours_before:.2f}→{hours_after:.2f}h（省 {hours_before - hours_after:.2f}h），"
        f"{gain_txt}；降档前缺口 {max(0.0, gap_now):.2f}h。"
    )


def _apply_tier(tiers: Dict[str, Any], change: Mapping[str, Any], at: str, proposal_id: Optional[str] = None) -> None:
    """把一条 change 写入（模拟或实际）tiers；保留原始 from，累计 steps。"""
    tid = str(change["task_id"])
    to_tier = str(change["to_tier"])
    prev = tiers.get(tid)
    prev_tier = _rec_tier(prev)
    steps = _rec_steps(prev, prev_tier) + 1
    rec: Dict[str, Any] = copy.deepcopy(prev) if isinstance(prev, dict) else {}
    raw_from = str(rec.get("from") or "").strip().upper()
    if _valid_from(raw_from, to_tier):
        from_tier = raw_from
    else:
        from_tier = str(change.get("from_tier") or "Q3").strip().upper()
        if not _valid_from(from_tier, to_tier):
            from_tier = "Q3"
    rec.update(
        {
            "tier": to_tier,
            "from": from_tier,
            "steps": steps,
            "authorization": str(change.get("authorization") or "human"),
            "updated_at": at,
        }
    )
    if proposal_id is not None:
        rec["proposal_id"] = str(proposal_id)
    else:
        rec.setdefault("proposal_id", None)
    tiers[tid] = rec


def _pick_best(
    planner: _Planner,
    tiers: Mapping[str, Any],
    counts: Mapping[str, int],
    overrides_cur: Mapping[str, float],
    cp_cur: float,
    bundle_cur: Mapping[str, Any],
    authorization: str,
) -> Optional[Dict[str, Any]]:
    """在当前（实际或模拟）状态上评估所有可行动作并选最优。

    选择键：``(tier_class, rank, -marginal, slack, -saved, task_id)``
    - ``tier_class=0``：本步能缩短关键路径（marginal > 0）；同档内严格按候选顺序 rank
      （P2 非 core → P1 非 core → P2 core → P1 core），再按边际收益大者优先；
    - ``tier_class=1``：单步边际为 0 **但任务当前在关键路径上**（多条并行关键路径时，单步只缩短其中
      一条不会立即降低总工期，需要成组降档后才能体现收益；按序继续迭代即可解锁）；
    - ``tier_class=2``：非关键路径且零边际——降它永远不会缩短关键路径，只会消耗配额与质量，不纳入
      自动/人工候选（避免"P2 非关键填充任务"吃掉配额导致关键 P1 候选被配额拦截）。
    """
    factors = planner.policy["factors"]
    best: Optional[Dict[str, Any]] = None
    allowed_auths = ("auto", "human") if authorization == "human" else (authorization,)
    for tid in planner.production_ids:
        ev = planner.evaluate(tid, tiers, counts)
        if ev["kind"] != "eligible" or ev["authorization"] not in allowed_auths:
            continue
        cur_tier = _rec_tier(tiers.get(tid))
        to_tier = ev["to_tier"]
        m = planner.meta[tid]
        base = float(m["base_hours"])
        cand_overrides = dict(overrides_cur)
        cand_overrides[tid] = round(max(0.0, base * float(factors[to_tier])), 2)
        cand_bundle = planner.bundle(cand_overrides)
        marginal = round(max(0.0, cp_cur - cand_bundle["cp"]), 2)
        hours_before = round(base * float(factors[cur_tier]), 2)
        hours_after = round(base * float(factors[to_tier]), 2)
        is_critical = tid in bundle_cur["critical"]
        slack = float(bundle_cur["slack"].get(tid, 0.0) or 0.0)
        if marginal > 0:
            tier_class = 0
        elif is_critical or slack <= 1e-6:
            tier_class = 1
        else:
            continue  # 非关键路径且零边际：不消耗配额/质量
        key = (
            tier_class,
            ev["rank"],
            -marginal,
            round(slack, 2),
            -round(max(0.0, hours_before - hours_after), 2),
            tid,
        )
        if best is None or key < best["key"]:
            best = {
                "key": key,
                "tid": tid,
                "cur_tier": cur_tier,
                "to_tier": to_tier,
                "marginal": marginal,
                "tier_class": tier_class,
                "overrides": cand_overrides,
                "bundle": cand_bundle,
            }
    return best


def _collect_forbidden(planner: _Planner, tiers: Mapping[str, Any], counts: Mapping[str, int]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for tid in sorted(planner.meta):
        ev = planner.evaluate(tid, tiers, counts)
        if ev["kind"] == "forbidden":
            m = planner.meta[tid]
            out.append(
                {
                    "task_id": tid,
                    "title": m["title"],
                    "priority": m["priority"],
                    "core": bool(m["core"]),
                    "kind": m["kind"],
                    "to_tier": ev["to_tier"],
                    "reason": ev["reason"],
                }
            )
    return out


def _supersede_pending(
    work: Dict[str, Any], at: str, *, superseded_by: Optional[str] = None, reason: str = "被新提案取代"
) -> List[str]:
    changed: List[str] = []
    for prop in work.get("proposals") or []:
        if not isinstance(prop, dict):
            continue
        if prop.get("status") != "pending":
            continue
        if superseded_by and prop.get("proposal_id") == superseded_by:
            continue
        prop["status"] = "superseded"
        task_ids = [
            str(c.get("task_id"))
            for c in (prop.get("changes") or [])
            if isinstance(c, dict) and c.get("task_id")
        ]
        prop["decision"] = {
            "decision": "superseded",
            "at": at,
            "decided_at": at,
            "reviewer": "system",
            "approved_task_ids": [],
            "rejected_task_ids": task_ids,
            "reason": reason,
            "superseded_by": superseded_by,
        }
        if prop.get("proposal_id"):
            changed.append(str(prop["proposal_id"]))
    return changed


def _next_seq(work: Dict[str, Any]) -> int:
    max_seen = 0
    for prop in work.get("proposals") or []:
        if not isinstance(prop, dict):
            continue
        match = re.match(r"^PROP-(\d+)$", str(prop.get("proposal_id") or ""))
        if match:
            max_seen = max(max_seen, int(match.group(1)))
    raw_seq = work.get("seq")
    try:
        seq = int(raw_seq or 0)
    except (TypeError, ValueError):
        seq = 0
    return max(seq, max_seen) + 1


def _compact_outcome(outcome: Mapping[str, Any]) -> Dict[str, Any]:
    """写入 history / proposal.outcome 的精简快照（去掉 report_echo / proposal / forbidden 明细）。"""
    keep = (
        "schema_version",
        "status",
        "errors",
        "gap_before_hours",
        "gap_after_hours",
        "residual_gap_hours",
        "projected_gap_after_hours",
        "need_gain_hours",
        "cp_before_hours",
        "cp_after_hours",
        "cp_gain_hours",
        "projected_cp_after_hours",
        "projected_cp_gain_hours",
        "total_hours_before",
        "total_hours_after",
        "total_saved_hours",
        "projected_total_hours_after",
        "projected_total_saved_hours",
        "available_hours",
        "estimated_remaining_hours",
        "applied",
        "pending",
        "proposal_id",
        "descoped_count",
        "descoped_ratio",
        "q0_count",
        "projected_descoped_count",
        "projected_q0_count",
        "quota_max",
        "q0_cap",
        "production_count",
        "max_steps_per_task",
        "total_step_cap",
        "steps_used",
        "message",
        "decided_at",
        "project_id",
    )
    out: Dict[str, Any] = {key: copy.deepcopy(outcome[key]) for key in keep if key in outcome}
    out["forbidden_count"] = len(outcome.get("forbidden") or [])
    return out


def _make_outcome(
    *,
    status: str,
    project_id: str,
    gap_before: float,
    gap_after: float,
    residual_gap: float,
    projected_gap: float,
    cp_before: float,
    cp_after: float,
    projected_cp: float,
    total_before: float,
    total_after: float,
    projected_total: float,
    available: float,
    estimated: float,
    applied: List[Dict[str, Any]],
    pending: List[Dict[str, Any]],
    forbidden: List[Dict[str, Any]],
    proposal: Optional[Dict[str, Any]],
    proposal_id: Optional[str],
    counts: Mapping[str, int],
    projected_counts: Mapping[str, int],
    quota: Mapping[str, Any],
    policy: Mapping[str, Any],
    message: str,
    report: Any,
    at: str,
    effective_estimated: Optional[float] = None,
    errors: Optional[List[str]] = None,
) -> Dict[str, Any]:
    pc = int(quota.get("production_count") or 0)
    descoped = int(counts.get("descoped") or 0)
    return {
        "schema_version": SCHEMA_VERSION,
        "status": status,
        "project_id": project_id,
        "errors": list(errors or []),
        "gap_before_hours": round(float(gap_before), 2),
        "gap_after_hours": round(float(gap_after), 2),
        "residual_gap_hours": round(float(residual_gap), 2),
        "projected_gap_after_hours": round(float(projected_gap), 2),
        "need_gain_hours": round(max(0.0, float(gap_before)), 2),
        "cp_before_hours": round(float(cp_before), 2),
        "cp_after_hours": round(float(cp_after), 2),
        "cp_gain_hours": round(float(cp_before) - float(cp_after), 2),
        "projected_cp_after_hours": round(float(projected_cp), 2),
        "projected_cp_gain_hours": round(float(cp_before) - float(projected_cp), 2),
        "cp_gain_with_pending_hours": round(float(cp_before) - float(projected_cp), 2),
        "total_hours_before": round(float(total_before), 2),
        "total_hours_after": round(float(total_after), 2),
        "total_saved_hours": round(float(total_before) - float(total_after), 2),
        "projected_total_hours_after": round(float(projected_total), 2),
        "projected_total_saved_hours": round(float(total_before) - float(projected_total), 2),
        "available_hours": round(float(available), 2),
        "estimated_remaining_hours": round(float(estimated), 2),
        "estimated_effective_hours": round(
            float(effective_estimated if effective_estimated is not None else estimated), 2
        ),
        "applied": copy.deepcopy(applied),
        "pending": copy.deepcopy(pending),
        "forbidden": copy.deepcopy(forbidden),
        "proposal": copy.deepcopy(proposal) if proposal is not None else None,
        "proposal_id": proposal_id,
        "descoped_count": descoped,
        "descoped_ratio": round(descoped / pc, 4) if pc > 0 else 0.0,
        "q0_count": int(counts.get("q0") or 0),
        "projected_descoped_count": int(projected_counts.get("descoped") or 0),
        "projected_q0_count": int(projected_counts.get("q0") or 0),
        "quota_max": int(quota.get("quota_max") or 0),
        "q0_cap": int(quota.get("q0_cap") or 0),
        "q0_max": int(quota.get("q0_cap") or 0),
        "production_count": pc,
        "max_steps_per_task": int(quota.get("max_steps_per_task") or 0),
        "total_step_cap": int(quota.get("total_step_cap") or 0),
        "steps_used": int(counts.get("steps_used") or 0),
        "policy": copy.deepcopy(dict(policy)),
        "message": message,
        "report_echo": copy.deepcopy(report),
        "report_valid": status != "invalid_report",
        "decided_at": at,
    }


def _append_stale_estimate_note(
    outcome: Dict[str, Any], estimated: float, cp_before: float, available: float
) -> None:
    """estimated 明显高于 L2 关键路径（多为状态已降档后 L3 仍报旧估计）时，在摘要末尾注明缺口口径。"""
    if estimated > cp_before + 0.005:
        gap_report = round(estimated - available, 2)
        gap_eff = round(cp_before - available, 2)
        note = (
            f"（注：L3 报告预计剩余 {estimated:.2f}h 高于当前档位下 L2 关键路径 {cp_before:.2f}h，"
            f"按 L2 关键路径口径计算缺口：有效预计 {cp_before:.2f}h − 可用 {available:.2f}h = {gap_eff:.2f}h；"
            f"报告原值缺口为 {gap_report:.2f}h）"
        )
        outcome["message"] = str(outcome.get("message") or "") + note


def _refresh_summary(state: Dict[str, Any], at: Optional[str] = None) -> None:
    """按 tiers / proposals 重算 state.summary（descoped_count / ratio / pending_count / q0_count）。"""
    tiers = state.get("tiers") if isinstance(state.get("tiers"), dict) else {}
    ids = state.get("production_task_ids")
    if isinstance(ids, list) and "production_count" in state:
        universe = [str(t) for t in ids]
        pc_raw = state.get("production_count")
        pc = int(pc_raw) if _is_int(pc_raw) and pc_raw >= 0 else len(universe)
    else:
        universe = list(tiers.keys())
        pc = len(universe)

    descoped = 0
    q0 = 0
    tier_counts = {"Q2": 0, "Q1": 0, "Q0": 0}
    for tid in universe:
        tier = _rec_tier(tiers.get(tid))
        if tier != "Q3":
            descoped += 1
            tier_counts[tier] = tier_counts.get(tier, 0) + 1
        if tier == "Q0":
            q0 += 1

    pending_ids: set[str] = set()
    pending_steps = 0
    for prop in state.get("proposals") or []:
        if not isinstance(prop, dict) or prop.get("status") != "pending":
            continue
        for change in prop.get("changes") or []:
            if isinstance(change, dict) and change.get("task_id"):
                pending_ids.add(str(change["task_id"]))
                pending_steps += 1

    summary: Dict[str, Any] = {
        "descoped_count": descoped,
        "descoped_ratio": round(descoped / pc, 4) if pc > 0 else 0.0,
        "pending_count": len(pending_ids),
        "pending_step_count": pending_steps,
        "q0_count": q0,
        "tier_counts": tier_counts,
        "production_count": pc,
        "updated_at": at,
    }
    if _is_int(state.get("quota_max")):
        summary["quota_max"] = state.get("quota_max")
    if _is_int(state.get("q0_cap")):
        summary["q0_cap"] = state.get("q0_cap")
    state["summary"] = summary


# ---------------------------------------------------------------------------
# 对外：规划入口（纯函数）
# ---------------------------------------------------------------------------


def plan_descoping(
    session: Any,
    architecture: Any,
    report: Any,
    *,
    config: Optional[Mapping[str, Any]] = None,
    state: Optional[Dict[str, Any]] = None,
    now: Optional[str] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """根据调度压力报告规划减重，返回 (new_state, outcome)。纯函数：不改 session、不写盘。

    见模块 docstring。状态流转：
    - invalid_report：旧式/非法报告 → 不做任何减重（tiers/proposals 原样，仅记录 last_outcome）。
    - within_budget：有效缺口 ≤ 0 → 不改档位；旧 pending 提案标记 superseded。
    - auto_resolved：AUTO 步骤（P2 Q3→Q2、Q2→Q1）迭代填平缺口 → 应用并记录 applied。
    - awaiting_approval：AUTO 后仍不足，但合并 HUMAN 候选为 pending 提案后预计可填平。
    - cannot_meet：AUTO + 全部 HUMAN 候选（pending 提案）仍填不平 → 需扩容/延期/缩范围/人工决策。
    - 策略 enabled=false 且有缺口 → cannot_meet（不降档、不建提案）。

    缺口口径：`target = min(estimated_remaining_hours, cp_before)`（L3 报告与 L2 关键路径通常一致；
    若状态中已有降档而 L3 仍报旧值 → estimated > cp_before，以 L2 已降档后的关键路径为准，避免同一份陈旧报告
    反复加码降档；若 estimated < cp_before 则尊重 L3 的乐观估计）。有效缺口 gap = target - available；
    每步 auto/human 后用新 duration 重算 CPM，按 `gap_now = gap - (cp_before - cp_cur)` 继续迭代
    （只降非关键路径任务不会缩短关键路径 → 继续找能缩短关键路径的候选，直到填平或无候选）。

    `session` / `architecture` / `report` / `state` 都不会被修改（compute_cpm 写回调度字段的部分会在返回前恢复）。
    """
    sched_snap = _snapshot_task_schedule(_session_tasks(session))
    try:
        return _plan_descoping_impl(
            session,
            architecture,
            report,
            config=config,
            state=state,
            now=now,
        )
    finally:
        _restore_task_schedule(sched_snap)


def _plan_descoping_impl(
    session: Any,
    architecture: Any,
    report: Any,
    *,
    config: Optional[Mapping[str, Any]] = None,
    state: Optional[Dict[str, Any]] = None,
    now: Optional[str] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """plan_descoping 的实现体（由 plan_descoping 负责快照/恢复 session 任务调度字段）。"""
    at = _now(now)
    policy = policy_from_config(config)
    session_tasks = _session_tasks(session)
    project_id = str(_field(session, "project_id") or (state or {}).get("project_id") or "") if isinstance(state, dict) else str(_field(session, "project_id") or "")
    spec_version = _field(session, "spec_version")
    spec_text = str(spec_version) if spec_version is not None else None

    raw_state = state if isinstance(state, dict) else None
    work = _normalize_state(copy.deepcopy(raw_state), project_id) if raw_state is not None else empty_state(project_id, spec_text)
    if project_id:
        work["project_id"] = project_id
    if spec_text and not work.get("spec_version"):
        work["spec_version"] = spec_text

    available_v, estimated_v, item_states, errors = _validate_report(report)
    planner = _Planner(session_tasks, architecture, policy, _lead_pillars(session, architecture), item_states=item_states)
    # 基准工时快照（供 arch 缺 estimate_hours 时 duration_overrides 回退；纯函数：只写入返回的 work）。
    baselines: Dict[str, float] = {}
    for _tid, _meta in planner.meta.items():
        if _meta.get("base_hours") is not None:
            baselines[_tid] = round(float(_meta["base_hours"]), 2)
    if baselines:
        work["baselines"] = baselines
    qi = planner.quota_info()
    tiers = work["tiers"]
    base_bundle = planner.bundle(planner.overrides_for(tiers))
    cp_before = float(base_bundle["cp"])
    total_before = float(base_bundle["total"])
    counts_before = planner.counts(tiers)

    # ---- 1) 报告非法/信息不足：不抛异常、不改任何 tiers/proposals ----
    if errors:
        avail_num = float(available_v) if available_v is not None else 0.0
        est_num = float(estimated_v) if estimated_v is not None else 0.0
        gap_num = round(est_num - avail_num, 2) if (available_v is not None and estimated_v is not None) else 0.0
        message = (
            "减重未执行（invalid_report）："
            + "；".join(errors)
            + "。未修改任何任务档位或提案；继续按原计划执行，等待 L3 提供含 available_hours / estimated_remaining_hours 的完整 schedule_pressure_report。"
        )
        outcome = _make_outcome(
            status="invalid_report",
            project_id=project_id,
            gap_before=gap_num,
            gap_after=gap_num,
            residual_gap=gap_num,
            projected_gap=gap_num,
            cp_before=cp_before,
            cp_after=cp_before,
            projected_cp=cp_before,
            total_before=total_before,
            total_after=total_before,
            projected_total=total_before,
            available=avail_num,
            estimated=est_num,
            applied=[],
            pending=[],
            forbidden=[],
            proposal=None,
            proposal_id=None,
            counts=counts_before,
            projected_counts=counts_before,
            quota=qi,
            policy=policy,
            message=message,
            report=report,
            at=at,
            errors=errors,
        )
        work["last_outcome"] = copy.deepcopy(outcome)
        return work, outcome

    available = float(available_v)  # type: ignore[arg-type]
    estimated = float(estimated_v)  # type: ignore[arg-type]
    work["production_task_ids"] = list(planner.production_ids)
    work["production_count"] = len(planner.production_ids)
    work["quota_max"] = qi["quota_max"]
    work["q0_cap"] = qi["q0_cap"]

    # 清理历史残留 tiers（任务已不在本会话/架构中，例如重建 session 或换了项目）
    arch_ids = set(_arch_tasks(architecture))
    for _tid in [t for t in list(tiers.keys()) if t not in session_tasks and t not in arch_ids]:
        tiers.pop(_tid, None)

    # 缺口口径：见 plan_descoping docstring（estimated > cp_before 视为陈旧/非工期估计，以 L2 关键路径为准）
    target_estimated = min(estimated, cp_before)
    gap_before = round(target_estimated - available, 2)
    need_target = gap_before

    # ---- 2) 时间充足：不改档位 ----
    if gap_before <= 0:
        superseded = _supersede_pending(work, at, reason="最新报告显示时间已充足（within_budget），待审批提案自动失效")
        counts = planner.counts(tiers)
        message = (
            f"时间充足（within_budget）：预计剩余 {estimated:.2f}h ≤ 可用 {available:.2f}h（缺口 {gap_before:.2f}h），无需减重；"
            f"当前已减重生产任务 {counts['descoped']}/{qi['quota_max']}（已处降档 {counts['descoped']} 个）。"
        )
        if superseded:
            message += f" 旧待审批提案 {', '.join(superseded)} 已自动失效（superseded）。"
        outcome = _make_outcome(
            status="within_budget",
            project_id=project_id,
            gap_before=gap_before,
            gap_after=gap_before,
            residual_gap=gap_before,
            projected_gap=gap_before,
            cp_before=cp_before,
            cp_after=cp_before,
            projected_cp=cp_before,
            total_before=total_before,
            total_after=total_before,
            projected_total=total_before,
            available=available,
            estimated=estimated,
            effective_estimated=target_estimated,
            applied=[],
            pending=[],
            forbidden=[],
            proposal=None,
            proposal_id=None,
            counts=counts,
            projected_counts=counts,
            quota=qi,
            policy=policy,
            message=message,
            report=report,
            at=at,
            errors=[],
        )
        _append_stale_estimate_note(outcome, estimated, cp_before, available)
        _refresh_summary(work, at)
        work["last_outcome"] = copy.deepcopy(outcome)
        return work, outcome

    # ---- 2b) 策略关闭（enabled=false）：不自动减重、不建提案；有缺口时按 cannot_meet 上报 ----
    if not bool(policy.get("enabled", True)):
        superseded = _supersede_pending(work, at, reason="减重策略未启用（enabled=false），待审批提案自动失效")
        counts = planner.counts(tiers)
        message = (
            f"减重策略未启用（enabled=false，cannot_meet）：未做任何降档；当前缺口 {gap_before:.2f}h"
            f"（预计剩余 {estimated:.2f}h，可用 {available:.2f}h）。已离开 Q3 生产任务 {counts['descoped']}/{qi['quota_max']}；"
            f"如需减重请在 descoping 配置中启用 enabled，或扩容/延期/缩小范围。"
        )
        if superseded:
            message += f" 旧待审批提案 {', '.join(superseded)} 已自动失效（superseded）。"
        outcome = _make_outcome(
            status="cannot_meet",
            project_id=project_id,
            gap_before=gap_before,
            gap_after=gap_before,
            residual_gap=gap_before,
            projected_gap=gap_before,
            cp_before=cp_before,
            cp_after=cp_before,
            projected_cp=cp_before,
            total_before=total_before,
            total_after=total_before,
            projected_total=total_before,
            available=available,
            estimated=estimated,
            effective_estimated=target_estimated,
            applied=[],
            pending=[],
            forbidden=[],
            proposal=None,
            proposal_id=None,
            counts=counts,
            projected_counts=counts,
            quota=qi,
            policy=policy,
            message=message,
            report=report,
            at=at,
            errors=[],
        )
        _append_stale_estimate_note(outcome, estimated, cp_before, available)
        _refresh_summary(work, at)
        work["last_outcome"] = copy.deepcopy(outcome)
        return work, outcome

    # ---- 3) AUTO 阶段：迭代应用自动步骤，每步重算 CPM ----
    overrides_cur = planner.overrides_for(tiers)
    bundle_cur = planner.bundle(overrides_cur)
    cp_cur = float(bundle_cur["cp"])
    total_cur = float(bundle_cur["total"])
    counts = planner.counts(tiers)
    applied: List[Dict[str, Any]] = []
    applied_tids: List[str] = []
    max_iters = int(qi["total_step_cap"])
    iterations = 0
    best_auto_snap = (
        copy.deepcopy(tiers),
        list(applied),
        list(applied_tids),
        dict(overrides_cur),
        bundle_cur,
        cp_cur,
        total_cur,
        dict(counts),
    )
    while iterations < max_iters:
        gap_now = round(need_target - (cp_before - cp_cur), 2)
        if gap_now <= 0:
            break
        best = _pick_best(planner, tiers, counts, overrides_cur, cp_cur, bundle_cur, "auto")
        if best is None:
            break
        change = planner.build_change(
            best["tid"], best["cur_tier"], best["to_tier"], "auto", best["marginal"], gap_now, tiers
        )
        _apply_tier(tiers, change, at)
        applied.append(change)
        applied_tids.append(best["tid"])
        overrides_cur = best["overrides"]
        bundle_cur = best["bundle"]
        cp_cur = float(bundle_cur["cp"])
        total_cur = float(bundle_cur["total"])
        counts = planner.counts(tiers)
        if cp_cur < best_auto_snap[5] - 1e-6:
            best_auto_snap = (
                copy.deepcopy(tiers),
                list(applied),
                list(applied_tids),
                dict(overrides_cur),
                bundle_cur,
                cp_cur,
                total_cur,
                dict(counts),
            )
        iterations += 1
    # Roll back trailing zero-CP-gain tier_class=1 steps that never unlocked a CP drop.
    if len(applied) > len(best_auto_snap[1]):
        tiers, applied, applied_tids, overrides_cur, bundle_cur, cp_cur, total_cur, counts = best_auto_snap
        work["tiers"] = tiers

    cp_gain_auto = round(cp_before - cp_cur, 2)
    gap_after_auto = round(need_target - cp_gain_auto, 2)
    total_saved_auto = round(total_before - total_cur, 2)

    # ---- 4) HUMAN 阶段：在模拟状态上按候选顺序合并 pending（不应用到真实 tiers） ----
    pending_changes: List[Dict[str, Any]] = []
    sim_tiers: Dict[str, Any] = copy.deepcopy(tiers)
    sim_counts = planner.counts(sim_tiers)
    cp_sim = cp_cur
    total_sim = total_cur
    bundle_sim = bundle_cur
    overrides_sim = dict(overrides_cur)
    if gap_after_auto > 0:
        best_sim_snap = (
            copy.deepcopy(sim_tiers),
            list(pending_changes),
            dict(overrides_sim),
            bundle_sim,
            cp_sim,
            total_sim,
            dict(sim_counts),
        )
        sim_iters = 0
        while sim_iters < max_iters:
            gap_now = round(need_target - (cp_before - cp_sim), 2)
            if gap_now <= 0:
                break
            best = _pick_best(planner, sim_tiers, sim_counts, overrides_sim, cp_sim, bundle_sim, "human")
            if best is None:
                break
            change = planner.build_change(
                best["tid"], best["cur_tier"], best["to_tier"], "human", best["marginal"], gap_now, sim_tiers
            )
            _apply_tier(sim_tiers, change, at)
            pending_changes.append(change)
            overrides_sim = best["overrides"]
            bundle_sim = best["bundle"]
            cp_sim = float(bundle_sim["cp"])
            total_sim = float(bundle_sim["total"])
            sim_counts = planner.counts(sim_tiers)
            if cp_sim < best_sim_snap[4] - 1e-6:
                best_sim_snap = (
                    copy.deepcopy(sim_tiers),
                    list(pending_changes),
                    dict(overrides_sim),
                    bundle_sim,
                    cp_sim,
                    total_sim,
                    dict(sim_counts),
                )
            sim_iters += 1
        if len(pending_changes) > len(best_sim_snap[1]):
            sim_tiers, pending_changes, overrides_sim, bundle_sim, cp_sim, total_sim, sim_counts = best_sim_snap

    projected_cp = cp_sim
    projected_total = total_sim
    residual_gap = round(need_target - (cp_before - projected_cp), 2)
    projected_gain = round(cp_before - projected_cp, 2)

    # ---- 5) 状态机 ----
    existing_pending = [
        p for p in work["proposals"] if isinstance(p, dict) and p.get("status") == "pending"
    ]
    pending_sig = [(c["task_id"], c["from_tier"], c["to_tier"]) for c in pending_changes]
    reused: Optional[Dict[str, Any]] = None
    if pending_sig and len(existing_pending) == 1:
        ep = existing_pending[0]
        old_sig = [
            (str(c.get("task_id")), c.get("from_tier"), c.get("to_tier"))
            for c in (ep.get("changes") or [])
            if isinstance(c, dict)
        ]
        if old_sig == pending_sig and ep.get("status") == "pending":
            reused = ep

    if gap_after_auto <= 0:
        status = "auto_resolved"
    elif not pending_changes:
        status = "cannot_meet"
    elif residual_gap <= 0:
        status = "awaiting_approval"
    else:
        status = "cannot_meet"

    # 末尾评估 forbidden：实际状态（auto_resolved / 无 pending）或模拟终态（有 pending）
    if pending_changes:
        forbidden = _collect_forbidden(planner, sim_tiers, sim_counts)
    else:
        forbidden = _collect_forbidden(planner, tiers, counts)

    # 构造中文摘要
    applied_task_count = len(set(applied_tids))
    pending_task_count = len({c["task_id"] for c in pending_changes})
    reused_pid = str(reused.get("proposal_id") or "") if reused is not None else ""
    if status == "auto_resolved":
        message = (
            f"自动减重完成（auto_resolved）：自动应用 {len(applied)} 步（{applied_task_count} 个 P2 任务），"
            f"关键路径 {cp_before:.2f}h→{cp_cur:.2f}h（缩短 {cp_gain_auto:.2f}h），总工时 {total_before:.2f}h→{total_cur:.2f}h（省 {total_saved_auto:.2f}h）；"
            f"缺口 {gap_before:.2f}h→{gap_after_auto:.2f}h，已填平。已离开 Q3 生产任务 {counts['descoped']}/{qi['quota_max']}。"
        )
    elif status == "awaiting_approval":
        message = (
            f"自动减重后仍缺 {gap_after_auto:.2f}h（awaiting_approval）：已自动应用 {len(applied)} 步（{applied_task_count} 个 P2 任务），"
            f"关键路径 {cp_before:.2f}h→{cp_cur:.2f}h；另有 {len(pending_changes)} 步人工候选（{pending_task_count} 个任务，见提案 {reused_pid or 'PROP-待定'}）待审批，"
            f"全部批准后关键路径 {cp_before:.2f}h→{projected_cp:.2f}h（缩短 {projected_gain:.2f}h），缺口 {gap_before:.2f}h→{residual_gap:.2f}h，可填平；P1/core 降档与 Q0 均须人工批准。"
        )
    elif pending_changes:
        message = (
            f"无法仅靠减重填平（cannot_meet）：自动应用 {len(applied)} 步后缺口 {gap_after_auto:.2f}h；"
            f"即使批准全部 {len(pending_changes)} 步人工候选（{pending_task_count} 个任务），关键路径 {cp_before:.2f}h→{projected_cp:.2f}h，仍缺 {residual_gap:.2f}h（需缩短 {gap_before:.2f}h）。"
            f"已离开 Q3 生产任务 {counts['descoped']}/{qi['quota_max']}，Q0 {counts['q0']}/{qi['q0_cap']}；需扩容、延期、缩小范围或人工决策。"
        )
    else:
        message = (
            f"无法填平（cannot_meet）：自动应用 {len(applied)} 步后关键路径 {cp_before:.2f}h→{cp_cur:.2f}h（缩短 {cp_gain_auto:.2f}h），"
            f"缺口 {gap_before:.2f}h→{gap_after_auto:.2f}h；没有可用的人工候选（{len(forbidden)} 项被禁止/配额拦截）。已离开 Q3 生产任务 {counts['descoped']}/{qi['quota_max']}；需扩容、延期、缩小范围或人工决策。"
        )

    # 先构造（尚无 proposal 的）outcome，再落提案/历史，保证 proposal.outcome 为精简快照
    outcome = _make_outcome(
        status=status,
        project_id=project_id,
        gap_before=gap_before,
        gap_after=gap_after_auto,
        residual_gap=residual_gap,
        projected_gap=residual_gap,
        cp_before=cp_before,
        cp_after=cp_cur,
        projected_cp=projected_cp,
        total_before=total_before,
        total_after=total_cur,
        projected_total=projected_total,
        available=available,
        estimated=estimated,
        effective_estimated=target_estimated,
        applied=applied,
        pending=pending_changes,
        forbidden=forbidden,
        proposal=None,
        proposal_id=None,
        counts=counts,
        projected_counts=sim_counts,
        quota=qi,
        policy=policy,
        message=message,
        report=report,
        at=at,
        errors=[],
    )

    new_proposal_created = False
    proposal_obj: Optional[Dict[str, Any]] = None
    if pending_changes:
        if reused is not None:
            proposal_obj = copy.deepcopy(reused)
            pid = str(proposal_obj.get("proposal_id") or "")
        else:
            pid = f"PROP-{_next_seq(work):04d}"
            work["seq"] = max(int(work.get("seq") or 0), int(pid.split("-")[1]))
            # 旧 pending 提案作废
            _supersede_pending(work, at, superseded_by=pid, reason="被新提案取代（同一次规划产生了新的候选集合）")
            outcome["proposal_id"] = pid
            compact = _compact_outcome(outcome)
            proposal_obj = {
                "proposal_id": pid,
                "status": "pending",
                "created_at": at,
                "project_id": project_id,
                "report": copy.deepcopy(report),
                "changes": copy.deepcopy(pending_changes),
                "outcome": compact,
                "decision": None,
                "gap_before_hours": gap_before,
                "gap_after_auto_hours": gap_after_auto,
                "projected_gap_after_hours": residual_gap,
                "cp_before_hours": cp_before,
                "cp_after_auto_hours": cp_cur,
                "projected_cp_after_hours": projected_cp,
                "pending_cp_gain_hours": projected_gain,
                "quota_max": qi["quota_max"],
                "q0_cap": qi["q0_cap"],
                "production_count": qi["production_count"],
            }
            work["proposals"].append(proposal_obj)
            new_proposal_created = True
        outcome["proposal_id"] = pid
        outcome["proposal"] = copy.deepcopy(proposal_obj)
        outcome["reused_proposal"] = reused is not None
        # 修正摘要里的提案号（pending 阶段的占位文本只出现在 awaiting_approval 分支）
        if "PROP-待定" in outcome["message"]:
            outcome["message"] = outcome["message"].replace("PROP-待定", pid)
    elif status == "auto_resolved":
        _supersede_pending(work, at, reason="自动减重已填平缺口（auto_resolved），旧待审批提案不再需要")
    elif status == "cannot_meet":
        _supersede_pending(work, at, reason="最新计划没有待审批候选（cannot_meet），旧待审批提案失效")

    compact_final = _compact_outcome(outcome)
    if applied_tids:
        work["history"].append(
            {"at": at, "kind": "auto", "tasks": list(applied_tids), "outcome": copy.deepcopy(compact_final)}
        )
    if new_proposal_created and proposal_obj is not None:
        work["history"].append(
            {
                "at": at,
                "kind": "proposal",
                "tasks": list(dict.fromkeys(c["task_id"] for c in pending_changes)),
                "proposal_id": proposal_obj.get("proposal_id"),
                "outcome": copy.deepcopy(compact_final),
            }
        )

    _append_stale_estimate_note(outcome, estimated, cp_before, available)
    _refresh_summary(work, at)
    work["last_outcome"] = copy.deepcopy(outcome)
    return work, outcome


# ---------------------------------------------------------------------------
# 对外：人工审批
# ---------------------------------------------------------------------------


def _find_proposal(work: Mapping[str, Any], proposal_id: Any) -> Optional[Dict[str, Any]]:
    pid = str(proposal_id or "")
    for prop in work.get("proposals") or []:
        if isinstance(prop, dict) and str(prop.get("proposal_id") or "") == pid:
            return prop
    return None


def _not_found_outcome(work: Mapping[str, Any], proposal_id: Any, at: str, action: str) -> Dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "status": "not_found",
        "action": action,
        "proposal_id": str(proposal_id or ""),
        "proposal_status": None,
        "applied": [],
        "rejected": [],
        "approved_task_ids": [],
        "rejected_task_ids": [],
        "not_found_task_ids": [],
        "reviewer": None,
        "decided_at": at,
        "message": f"未找到提案 {proposal_id}（{action} 未执行）。",
        "errors": [f"proposal_not_found: {proposal_id}"],
        "summary": copy.deepcopy(work.get("summary") or _empty_summary()),
    }


def _not_pending_outcome(work: Mapping[str, Any], prop: Mapping[str, Any], at: str, action: str) -> Dict[str, Any]:
    pid = str(prop.get("proposal_id") or "")
    status = str(prop.get("status") or "")
    return {
        "schema_version": SCHEMA_VERSION,
        "status": "not_pending",
        "action": action,
        "proposal_id": pid,
        "proposal_status": status,
        "applied": [],
        "rejected": [],
        "approved_task_ids": [],
        "rejected_task_ids": [],
        "not_found_task_ids": [],
        "reviewer": None,
        "decided_at": at,
        "message": f"提案 {pid} 当前状态为 {status}，不是 pending，不能重复 {action}；未做任何变更。",
        "errors": [f"proposal_not_pending: {pid} status={status}"],
        "summary": copy.deepcopy(work.get("summary") or _empty_summary()),
    }


def approve_proposal(
    state: Dict[str, Any],
    proposal_id: str,
    *,
    task_ids: Optional[List[str]] = None,
    reviewer: str = "human_director",
    now: Optional[str] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """人工批准提案：只应用被选中的 task（默认全部）；返回 (new_state, outcome)，不写盘。

    - 未找到 → status="not_found"；提案非 pending → status="not_pending"；两者均不改 state。
    - 选中且可应用 → 更新 tiers（tier/from/steps/authorization="human"/proposal_id/updated_at），
      提案 status="approved"（全部应用）或 "approved"（部分应用；未选中项记录 rejected_task_ids）。
    - task_ids 为空或全部无效/过期 → 不应用任何变更，提案标记 rejected，outcome status 仍为 "approved"（applied=[]）。
    - 提案中 from_tier 与当前 tier 不一致的变更视为过期（stale），跳过并记入 rejected。
    """
    at = _now(now)
    raw = state if isinstance(state, dict) else {}
    project_id = str(raw.get("project_id") or "")
    work = _normalize_state(copy.deepcopy(raw), project_id)
    prop = _find_proposal(work, proposal_id)
    if prop is None:
        return work, _not_found_outcome(work, proposal_id, at, "approve")
    pid = str(prop.get("proposal_id") or proposal_id)
    if prop.get("status") != "pending":
        return work, _not_pending_outcome(work, prop, at, "approve")

    changes = [c for c in (prop.get("changes") or []) if isinstance(c, dict) and c.get("task_id")]
    changes_by_tid: Dict[str, List[Dict[str, Any]]] = {}
    ordered_tids: List[str] = []
    for change in changes:
        tid = str(change["task_id"])
        if tid not in changes_by_tid:
            changes_by_tid[tid] = []
            ordered_tids.append(tid)
        changes_by_tid[tid].append(change)

    not_found_ids: List[str] = []
    if task_ids is None:
        requested = list(ordered_tids)
    else:
        requested = []
        seen: set[str] = set()
        for raw_tid in task_ids:
            tid = str(raw_tid)
            if tid in seen:
                continue
            seen.add(tid)
            if tid in changes_by_tid:
                requested.append(tid)
            else:
                not_found_ids.append(tid)
    selected = set(requested)
    unselected = [tid for tid in ordered_tids if tid not in selected]

    tiers = work["tiers"]
    applied_entries: List[Dict[str, Any]] = []
    rejected_entries: List[Dict[str, Any]] = []
    stale_entries: List[Dict[str, Any]] = []
    applied_tids: List[str] = []
    rejected_tids: List[str] = []
    for tid in ordered_tids:
        task_changes = changes_by_tid[tid]
        if tid not in selected:
            rejected_entries.append(
                {
                    "task_id": tid,
                    "from_tier": task_changes[0].get("from_tier"),
                    "to_tier": task_changes[-1].get("to_tier"),
                    "steps": len(task_changes),
                    "reason": "未被审批选中（task_ids 未包含），保持原档",
                }
            )
            rejected_tids.append(tid)
            continue
        # 同一任务在提案里可能连续降多档（如 P1: Q3→Q2→Q1，或 P2 到 Q0 的 Q1→Q0）：
        # 必须按提案顺序把该任务的全部 change 依次应用到 tiers 上（每步校验 from_tier 与当前档一致）。
        applied_here = 0
        for change in task_changes:
            current_tier = _rec_tier(tiers.get(tid))
            expected_from = str(change.get("from_tier") or "")
            if expected_from != current_tier:
                stale_entries.append(
                    {
                        "task_id": tid,
                        "from_tier": expected_from,
                        "to_tier": change.get("to_tier"),
                        "expected_from_tier": expected_from,
                        "current_tier": current_tier,
                        "reason": "提案已过期：当前档位与 change.from_tier 不一致，跳过",
                    }
                )
                continue
            _apply_tier(tiers, change, at, proposal_id=pid)
            entry = copy.deepcopy(change)
            entry["authorization"] = "human"
            entry["applied_at"] = at
            entry["proposal_id"] = pid
            applied_entries.append(entry)
            applied_here += 1
        if applied_here:
            applied_tids.append(tid)
        if applied_here < len(task_changes):
            rejected_entries.append(
                {
                    "task_id": tid,
                    "from_tier": task_changes[0].get("from_tier"),
                    "to_tier": task_changes[-1].get("to_tier"),
                    "steps": len(task_changes) - applied_here,
                    "reason": "提案部分过期：当前档位与 change.from_tier 不一致，未应用的步骤已跳过",
                }
            )
            if applied_here == 0:
                rejected_tids.append(tid)
    rejected_ids = rejected_tids
    decision = {
        "decision": "approved" if applied_entries else "rejected",
        "at": at,
        "decided_at": at,
        "reviewer": str(reviewer or "human_director"),
        "requested_task_ids": requested,
        "approved_task_ids": applied_tids,
        "rejected_task_ids": rejected_ids,
        "not_found_task_ids": not_found_ids,
        "rejected": copy.deepcopy(rejected_entries),
        "stale": copy.deepcopy(stale_entries),
        "note": "部分批准：仅应用 approved_task_ids；未选中项保持原档并标记为 rejected。" if (applied_entries and rejected_ids) else "",
    }
    prop["status"] = "approved" if applied_entries else "rejected"
    prop["decision"] = decision
    prop["decided_at"] = at
    prop["reviewer"] = decision["reviewer"]

    if applied_entries:
        message = (
            f"提案 {pid} 已批准（reviewer={decision['reviewer']}）：应用 {len(applied_entries)} 步 / {len(applied_tids)} 个任务"
            f"（{', '.join(applied_tids)}）"
        )
        if rejected_ids:
            message += f"；未应用 {len(rejected_ids)} 项（{', '.join(rejected_ids)}）"
        message += "。"
    else:
        message = f"提案 {pid} 未应用任何变更（未选中有效任务或均已过期），提案标记为 rejected。"

    outcome: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "status": "approved",
        "action": "approve",
        "proposal_id": pid,
        "proposal_status": prop["status"],
        "proposal": copy.deepcopy(prop),
        "applied": applied_entries,
        "rejected": rejected_entries,
        "stale": stale_entries,
        "approved_task_ids": applied_tids,
        "rejected_task_ids": rejected_ids,
        "not_found_task_ids": not_found_ids,
        "reviewer": decision["reviewer"],
        "decided_at": at,
        "message": message,
        "errors": [],
    }

    compact = {
        "schema_version": SCHEMA_VERSION,
        "status": "approved",
        "proposal_id": pid,
        "proposal_status": prop["status"],
        "applied": copy.deepcopy(applied_entries),
        "rejected": copy.deepcopy(rejected_entries),
        "approved_task_ids": applied_tids,
        "rejected_task_ids": rejected_ids,
        "reviewer": decision["reviewer"],
        "decided_at": at,
        "message": message,
    }
    work["history"].append(
        {
            "at": at,
            "kind": "approval",
            "proposal_id": pid,
            "tasks": list(applied_tids),
            "outcome": copy.deepcopy(compact),
        }
    )
    if rejected_ids:
        work["history"].append(
            {
                "at": at,
                "kind": "rejection",
                "proposal_id": pid,
                "tasks": list(rejected_ids),
                "outcome": {
                    "status": "rejected",
                    "proposal_id": pid,
                    "rejected_task_ids": list(rejected_ids),
                    "reason": "未被审批选中或提案已过期",
                    "decided_at": at,
                },
            }
        )
    _refresh_summary(work, at)
    outcome["summary"] = copy.deepcopy(work["summary"])
    work["last_outcome"] = copy.deepcopy(outcome)
    return work, outcome


def reject_proposal(
    state: Dict[str, Any],
    proposal_id: str,
    *,
    reviewer: str = "human_director",
    now: Optional[str] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """人工拒绝提案：不应用任何变更，提案 status="rejected"；返回 (new_state, outcome)，不写盘。"""
    at = _now(now)
    raw = state if isinstance(state, dict) else {}
    project_id = str(raw.get("project_id") or "")
    work = _normalize_state(copy.deepcopy(raw), project_id)
    prop = _find_proposal(work, proposal_id)
    if prop is None:
        return work, _not_found_outcome(work, proposal_id, at, "reject")
    pid = str(prop.get("proposal_id") or proposal_id)
    if prop.get("status") != "pending":
        return work, _not_pending_outcome(work, prop, at, "reject")

    changes = [c for c in (prop.get("changes") or []) if isinstance(c, dict) and c.get("task_id")]
    task_ids = list(dict.fromkeys(str(c["task_id"]) for c in changes))
    decision = {
        "decision": "rejected",
        "at": at,
        "decided_at": at,
        "reviewer": str(reviewer or "human_director"),
        "requested_task_ids": task_ids,
        "approved_task_ids": [],
        "rejected_task_ids": task_ids,
        "not_found_task_ids": [],
        "note": "人工拒绝：所有候选保持原档，不降档。",
    }
    prop["status"] = "rejected"
    prop["decision"] = decision
    prop["decided_at"] = at
    prop["reviewer"] = decision["reviewer"]

    message = (
        f"提案 {pid} 已拒绝（reviewer={decision['reviewer']}）：{len(task_ids)} 个候选任务均不降档，保持原档；"
        f"剩余时间缺口需另行处理（扩容/延期/缩小范围/重新规划）。"
    )
    outcome: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "status": "rejected",
        "action": "reject",
        "proposal_id": pid,
        "proposal_status": "rejected",
        "proposal": copy.deepcopy(prop),
        "applied": [],
        "rejected": [{"task_id": tid, "reason": "人工拒绝提案"} for tid in task_ids],
        "approved_task_ids": [],
        "rejected_task_ids": task_ids,
        "not_found_task_ids": [],
        "reviewer": decision["reviewer"],
        "decided_at": at,
        "message": message,
        "errors": [],
    }
    compact = {
        "schema_version": SCHEMA_VERSION,
        "status": "rejected",
        "proposal_id": pid,
        "proposal_status": "rejected",
        "approved_task_ids": [],
        "rejected_task_ids": task_ids,
        "reviewer": decision["reviewer"],
        "decided_at": at,
        "message": message,
    }
    work["history"].append(
        {
            "at": at,
            "kind": "rejection",
            "proposal_id": str(prop.get("proposal_id") or ""),
            "tasks": list(task_ids),
            "outcome": copy.deepcopy(compact),
        }
    )
    _refresh_summary(work, at)
    outcome["summary"] = copy.deepcopy(work["summary"])
    work["last_outcome"] = copy.deepcopy(outcome)
    return work, outcome


__all__ = [
    "SCHEMA_VERSION",
    "QUALITY_DIRECTIVES_SCHEMA_VERSION",
    "TIERS",
    "DEFAULT_POLICY",
    "policy_from_config",
    "empty_state",
    "load_state",
    "save_state",
    "task_tier",
    "duration_overrides",
    "quality_directives",
    "plan_descoping",
    "approve_proposal",
    "reject_proposal",
]
