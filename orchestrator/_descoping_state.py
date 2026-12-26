"""Internal policy, state I/O, architecture indexing, and directive helpers for ``orchestrator.descoping``."""

from __future__ import annotations

import copy
import json
import math
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from .state_store import atomic_write_text, utc_now_iso


def _descoping_mod():
    mod = sys.modules.get("orchestrator.descoping")
    if mod is not None:
        return mod
    return sys.modules[__name__]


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


def _now(now: Optional[str]) -> str:
    if isinstance(now, str) and now.strip():
        return now.strip()
    return _descoping_mod().utc_now_iso()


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


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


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
    _descoping_mod().atomic_write_text(path, payload)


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
