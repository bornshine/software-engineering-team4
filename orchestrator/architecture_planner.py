"""LLM-assisted architecture planner for orchestrator v6.

The planner turns the handoff bundle + deterministic baseline DAG into a finer
*architecture plan*: modules are finer than one-GDD-per-module, every production
task carries micro-steps (substeps) and acceptance focus, and cross-module
relationships are made explicit as soft ``cross_links`` / ``arbitration`` rules
and ``XINTEG-*`` integration checkpoints.

Design guarantees:
- Planning is pure L2: zero imports from ``execution_plane`` / ``deliberation``.
- ``off`` / ``deterministic`` mode never calls an LLM and is fully offline.
- LLM output is never trusted blindly: it is validated, repaired (bounded rounds)
  and, if still invalid, replaced by the deterministic baseline.
- ``plan_architecture`` never raises for LLM/network failures; it falls back and
  records the reason in ``meta``.
"""

from __future__ import annotations

import copy
import json
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from se_contracts.context import (
    CONTRACT_ID_PATTERN,
    contract_id_whitelist,
    flatten_contract_ids,
)
from se_contracts.contracts_builder import (
    build_state_events_contract,
    extract_explicit_input_id,
    is_requirement_input_id,
)
from se_contracts.dag import validate_dag_acyclic
from se_contracts.hashing import stable_json_sha256
from se_contracts.integ_runtime_contract import TASK_ID as RUNTIME_INTEG_TASK_ID
from se_contracts.model_pool import find_model_pool_path, normalize_model_bare_name
from se_contracts.schemas import (
    HandoffBundle,
    OrchestratorError,
    TaskKind,
    TaskRecord,
    TaskStatus,
)
from se_llm.http_client import (
    default_api_base_for_provider,
    default_api_key_env_for_provider,
    normalize_http_provider,
)
from orchestrator.pilot_profile import build_default_pilot_profile, validate_pilot_profile

PRODUCTION_KINDS = (TaskKind.SYS, TaskKind.NAR, TaskKind.ART, TaskKind.AUD)
ARCH_SCHEMA_VERSION = "arch-plan/v1"
DIRECTIVE_SCHEMA_VERSION = "arch-directive/v1"
XINTEG_PREFIX = "XINTEG-"
DEFAULT_STAGE = "DEV_STAGE_2"
DEFAULT_ROLE = "ROLE_DEV"

_MIXED_CASE_CONTRACT_SYMBOL_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:ST|EVT|IN)_[A-Z0-9][A-Za-z0-9_]*(?![A-Za-z0-9_])"
)
# Reuse se_contracts.context.CONTRACT_ID_PATTERN directly once it supports mixed-case
# identifiers (Wave 4 W4-1); keep the identical ASCII-bounded pattern as a safe bridge.
_TOKEN_RE = (
    CONTRACT_ID_PATTERN
    if "[A-Za-z0-9_]" in CONTRACT_ID_PATTERN.pattern.split("_", 1)[-1]
    else _MIXED_CASE_CONTRACT_SYMBOL_RE
)
_CONTRACT_PREFIX_RE = re.compile(r"^(?:ST|EVT|IN)_")
_MODULE_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,23}$")
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

MAX_SUBSTEPS = 6
MAX_ACCEPTANCE_FOCUS = 6
MAX_LINKS = 80
MAX_XINTEG = 12
MAX_RECOMMENDED_MODULES = 8
MAX_CHECKS = 10
MAX_SYMBOLS = 8

ARCHITECT_REASONING_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")


def normalize_reasoning_effort(value: Any) -> str:
    """Return a gateway-supported effort, or "" to preserve the client default."""
    effort = str(value or "").strip().lower()
    return effort if effort in ARCHITECT_REASONING_EFFORTS else ""


DEFAULT_ARCHITECT_CONFIG: Dict[str, Any] = {
    "mode": "off",  # off | deterministic | api | mock
    "enabled": False,
    "provider": "magpie",
    "runtime": "",
    "model": "auto/glm-5.4",
    "fallback_model": "",
    "api_base": "http://127.0.0.1:3425/v1",
    "api_key_env": "MAGPIE_API_KEY",
    "timeout_sec": 120.0,
    "stream": True,
    "max_tokens": 6144,
    "temperature": 0.2,
    "max_attempts": 1,
    "max_repair_rounds": 2,
    # 空值保持旧行为（glm→low，其他→客户端默认）；qwen4-max 等可显式设 none
    # 避免把 max_tokens 全部花在 reasoning 上返回空正文（2026-12-24 真跑）。
    "reasoning_effort": "",
    "fallback": "error",
    "record_plan": True,
    # R-02 扩面闸门：auto = 新架构计划一律携带 pilot_profile（最小垂直切片），扩面组必须等切片
    # 验收通过才可派发；off = 只保留 profile 计划数据、不阻断派发（旧项目/无 pilot 计划的
    # 行为始终不受影响）。由 engine 从配置 dag_architect.pilot_gate 读取
    # （兼容旧别名 architecture.pilot_gate）。
    "pilot_gate": "auto",
}


# ---------------------------------------------------------------------------
# small utilities
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _clean_text(value: Any, limit: int) -> str:
    if value is None:
        return ""
    text = " ".join(str(value).replace("\r", " ").replace("\n", " ").split())
    if len(text) <= limit:
        return text.strip()
    cut = limit
    # Avoid chopping ASCII identifiers (e.g. ST_DOOR_PROGRESS -> ST_DOOR_PR) in half.
    if cut > 0 and re.match(r"[A-Za-z0-9_]", text[cut - 1]) and re.match(r"[A-Za-z0-9_]", text[cut]):
        while cut > 0 and re.match(r"[A-Za-z0-9_]", text[cut - 1]):
            cut -= 1
    return (text[:cut] if cut > 0 else text[:limit]).rstrip(" ,，、;；:：").strip()


def _tokenize(text: Any) -> List[str]:
    if not text:
        return []
    return _TOKEN_RE.findall(str(text))


def _looks_like_contract_symbol(symbol: str) -> bool:
    return bool(symbol and _CONTRACT_PREFIX_RE.match(symbol))


def _extract_declared_symbols(text: Any, allowed: Set[str]) -> List[str]:
    """Extract full, case-sensitive declared contract identifiers from prose without truncation."""
    if not text or not allowed:
        return []
    raw = str(text)
    matches: List[Tuple[int, str]] = []
    seen: Set[str] = set()
    for m in _TOKEN_RE.finditer(raw):
        tok = m.group(0)
        if tok in allowed and tok not in seen:
            seen.add(tok)
            matches.append((m.start(), tok))
    # Also handle any valid declared ID that might not match the standard ST_/EVT_/IN_ shape
    # (e.g. explicit requirement input IDs), matching longest-first on ASCII word boundaries.
    for ident in sorted((a for a in allowed if a not in seen), key=len, reverse=True):
        pat = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(ident)}(?![A-Za-z0-9_])")
        m = pat.search(raw)
        if m is not None:
            seen.add(ident)
            matches.append((m.start(), ident))
    matches.sort(key=lambda pair: pair[0])
    return [tok for _, tok in matches]


def _validate_plan_symbol_list(
    raw_symbols: Sequence[Any],
    allowed: Set[str],
    *,
    owner_label: str,
    err_code: str,
    warn_code: str,
    errors: List[str],
    warnings: List[str],
    limit: int,
) -> List[str]:
    """Strictly validate link/XINTEG symbol membership against authoritative contract IDs.

    - Exact member of ``allowed`` -> kept (preserving exact casing).
    - Contract-shaped token (``ST_`` / ``EVT_`` / ``IN_``) NOT in ``allowed`` (including
      truncated or ambiguous prefixes like ``ST_M`` / ``EVT_W``) -> HARD error naming
      ``owner_label`` (``link_id`` / ``node_id``) and prefix candidates so LLM repair runs.
    - Non-contract prose/enum tokens (e.g. ``PLAYING``, ``ENDED``) -> warning & dropped.
    """
    syms: List[str] = []
    for raw_s in raw_symbols:
        ss = str(raw_s).strip()
        if not ss:
            continue
        if ss in allowed:
            if ss not in syms:
                syms.append(ss)
            continue
        if _looks_like_contract_symbol(ss):
            candidates = [k for k in sorted(allowed) if k.startswith(ss) and len(k) > len(ss)]
            if candidates:
                cand_text = ", ".join(candidates[:6])
                errors.append(
                    f"{err_code}: {owner_label} 包含疑似截断或歧义的契约符号 {ss!r}"
                    f"（权威候选: {cand_text}），必须使用完整声明 ID"
                )
            else:
                errors.append(
                    f"{err_code}: {owner_label} 引用了交接契约中未声明的符号 {ss!r}"
                )
        else:
            warnings.append(f"{warn_code}: {owner_label} 的非契约符号 {ss!r} 不在交接包契约中，已剔除")
    return syms[:limit]


def _id_list(value: Any) -> List[str]:
    """Normalise state/event collections (list[str] or model objects with .id)."""
    out: List[str] = []
    for item in value or []:
        if isinstance(item, str):
            out.append(item)
        else:
            ident = getattr(item, "id", None)
            if ident:
                out.append(str(ident))
    return out


def _deliverables_by_req(bundle: HandoffBundle) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for disc in ("system", "narrative", "art", "audio"):
        reqs = getattr(bundle, f"{disc}_requirements", None)
        if reqs is None:
            continue
        for d in getattr(reqs, "stage_deliverables", []) or []:
            rid = str(getattr(d, "req_id", "") or "")
            if rid:
                out[rid] = d
    return out


def _gdd_index(bundle: HandoffBundle) -> Dict[str, Any]:
    """Return {gdd_id: GddModule}; tolerates GddIndex model, list or dict shapes."""
    raw = getattr(bundle, "gdd_index", None)
    mods: Any = getattr(raw, "modules", None)
    if mods is None:
        if isinstance(raw, dict):
            mods = raw.get("modules", [])
        elif isinstance(raw, (list, tuple)):
            mods = raw
        else:
            mods = []
    return {str(getattr(g, "gdd_id", "")): g for g in (mods or []) if getattr(g, "gdd_id", None)}


def _production_tasks(baseline_graph: Dict[str, TaskRecord]) -> List[TaskRecord]:
    return sorted(
        [
            t for t in baseline_graph.values()
            if t.kind in PRODUCTION_KINDS and t.task_id != RUNTIME_INTEG_TASK_ID
        ],
        key=lambda t: t.task_id,
    )


def _task_module_map(tasks: Sequence[Dict[str, Any]]) -> Dict[str, str]:
    return {str(t["task_id"]): str(t["module_id"]) for t in tasks}


def _deliverable_tree_path(deliverable: Any) -> str:
    if deliverable is None:
        return ""
    raw = str(getattr(deliverable, "tree_path", "") or "").strip()
    return raw.replace("\\", "/").strip("/") if raw else ""


def _target_dev_hours(bundle: HandoffBundle) -> Optional[float]:
    candidates: List[Any] = []
    sys_reqs = getattr(bundle, "system_requirements", None)
    if sys_reqs is not None:
        candidates.append(getattr(sys_reqs, "target_dev_hours", None))
        gc = getattr(sys_reqs, "global_constraints", None)
        if isinstance(gc, dict):
            candidates.append(gc.get("target_dev_hours"))
    gdd_idx = getattr(bundle, "gdd_index", None)
    if gdd_idx is not None:
        candidates.append(getattr(gdd_idx, "target_dev_hours", None))
        ps = getattr(gdd_idx, "pacing_summary", None)
        if isinstance(ps, dict):
            candidates.append(ps.get("target_dev_hours"))
    manifest = getattr(bundle, "manifest", None)
    if manifest is not None:
        candidates.append(getattr(manifest, "target_dev_hours", None))
    for val in candidates:
        if type(val) in (int, float) and val > 0:
            return float(val)
        if isinstance(val, str):
            try:
                num = float(val.strip())
                if num > 0:
                    return num
            except ValueError:
                continue
    return None


def _find_model_pool_path() -> Optional[Path]:
    return find_model_pool_path(Path.cwd(), Path(__file__).resolve().parents[1])


def _split_oversized_modules(
    modules: List[Dict[str, Any]],
    tasks: Sequence[Dict[str, Any]],
    max_tasks: int = 6,
    *,
    tree_paths: Optional[Dict[str, str]] = None,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Split modules over the cohesion limit without dropping or inventing tasks.

    When tasks carry `tree_path`, split by cohesive scene/subtree leaves first so
    same-scene vertical slices (SYS/NAR/ART/AUD) stay together; only chunk if a
    single leaf exceeds `max_tasks`. When no task in an oversized module has a
    `tree_path`, fall back to legacy `by_kind` packing for backward compatibility.
    """
    if max_tasks < 1:
        raise ValueError("max_tasks must be positive")
    task_by_id = {str(t["task_id"]): t for t in tasks}
    used_ids = {str(m["module_id"]) for m in modules}
    result: List[Dict[str, Any]] = []
    warnings: List[str] = []

    def _tp_of(tid: str) -> str:
        raw = ""
        if tree_paths and tid in tree_paths:
            raw = str(tree_paths.get(tid) or "")
        if not raw:
            raw = str(task_by_id.get(tid, {}).get("tree_path") or "")
        return raw.strip().replace("\\", "/").strip("/")

    def new_id(seed: str) -> str:
        prefix = re.sub(r"[^A-Za-z0-9_-]", "-", seed)[:24] or "M"
        candidate = prefix
        seq = 2
        while candidate in used_ids:
            suffix = f"-{seq}"
            candidate = f"{prefix[:24 - len(suffix)]}{suffix}"
            seq += 1
        used_ids.add(candidate)
        return candidate

    for module in modules:
        task_ids = [str(t) for t in module.get("task_ids", [])]
        if len(task_ids) <= max_tasks:
            result.append(module)
            continue
        has_tree = any(_tp_of(tid) for tid in task_ids)
        chunks: List[List[str]] = []
        if has_tree:
            by_leaf: Dict[str, List[str]] = {}
            for tid in sorted(task_ids):
                tp = _tp_of(tid)
                leaf = tp.upper() if tp else "~UNSCOPED"
                by_leaf.setdefault(leaf, []).append(tid)
            for leaf_key in sorted(by_leaf):
                leaf_ids = sorted(by_leaf[leaf_key])
                chunks.extend(
                    leaf_ids[start:start + max_tasks]
                    for start in range(0, len(leaf_ids), max_tasks)
                )
            split_mode_label = "树路径垂直切片"
        else:
            by_kind: Dict[str, List[str]] = {}
            for tid in task_ids:
                kind = str(task_by_id.get(tid, {}).get("kind") or "OTHER")
                by_kind.setdefault(kind, []).append(tid)
            for kind_ids in by_kind.values():
                chunks.extend(
                    kind_ids[start:start + max_tasks]
                    for start in range(0, len(kind_ids), max_tasks)
                )
            split_mode_label = "工种"
        packed: List[List[str]] = []
        for chunk in chunks:
            if packed and len(packed[-1]) + len(chunk) <= max_tasks:
                packed[-1].extend(chunk)
            else:
                packed.append(list(chunk))
        split_ids: List[str] = []
        for index, group in enumerate(packed):
            if index == 0:
                owner = module
                owner["task_ids"] = sorted(group)
            else:
                owner = copy.deepcopy(module)
                owner["module_id"] = new_id(f"{module['module_id']}-{index + 1}")
                suffix = f"（拆分{index + 1}）"
                title = str(module.get("title") or module["module_id"])
                owner["title"] = (title[:max(0, 60 - len(suffix))] + suffix).strip()
                owner["task_ids"] = sorted(group)
            split_ids.append(owner["module_id"])
            for tid in group:
                task_by_id[tid]["module_id"] = owner["module_id"]
            result.append(owner)
        warnings.append(
            f"W_MODULE_SPLIT: 模块 {module['module_id']} 含 {len(task_ids)} 个任务（>{max_tasks}），"
            f"已按{split_mode_label}拆分为 {'、'.join(split_ids)}"
        )
    return result, warnings


def _allowed_symbols(bundle: HandoffBundle) -> Set[str]:
    """All authoritative contract identifiers declared in the handoff (exact case, no truncation)."""
    allowed: Set[str] = set()
    try:
        se_contract, _ = build_state_events_contract(bundle)
        allowed.update(flatten_contract_ids(contract_id_whitelist(se_contract)))
    except Exception:
        pass
    for disc in ("system", "narrative", "art", "audio"):
        reqs = getattr(bundle, f"{disc}_requirements", None)
        if reqs is None:
            continue
        for d in getattr(reqs, "stage_deliverables", []) or []:
            for field_name in (
                "exposed_state_ids",
                "emitted_event_ids",
                "linked_state_ids",
                "trigger_event_ids",
            ):
                for ident in _id_list(getattr(d, field_name, None)):
                    if ident:
                        allowed.add(ident)
            for raw_inp in getattr(d, "inputs", None) or []:
                text = str(raw_inp or "").strip()
                if not text:
                    continue
                if is_requirement_input_id(text):
                    allowed.add(text)
                    continue
                explicit_id = extract_explicit_input_id(text)
                if explicit_id:
                    allowed.add(explicit_id)
                    continue
                m = re.match(r"^\s*(IN_[A-Z0-9][A-Za-z0-9_]*)(?=\s*(?:[：:—–\-（(]|\s|$))", text)
                if m:
                    allowed.add(re.sub(r"^(?:IN_)+", "IN_", m.group(1)))
    return {s for s in allowed if s}


def _deliverable_symbols(deliverable: Any) -> Tuple[List[str], List[str]]:
    """Return (exposed, referenced) contract identifiers for a deliverable."""
    if deliverable is None:
        return [], []
    exposed: List[str] = []
    for field_name in ("exposed_state_ids", "emitted_event_ids"):
        exposed.extend(_id_list(getattr(deliverable, field_name, None)))
    referenced: List[str] = []
    for field_name in ("linked_state_ids", "trigger_event_ids"):
        referenced.extend(_id_list(getattr(deliverable, field_name, None)))
    # Deduplicate while keeping order.
    return list(dict.fromkeys(exposed)), list(dict.fromkeys(referenced))


def _interaction_rules(bundle: HandoffBundle) -> List[Dict[str, Any]]:
    matrix = getattr(bundle.system_requirements, "system_interaction_matrix", None) or []
    rules: List[Dict[str, Any]] = []
    for i, rule in enumerate(matrix):
        if isinstance(rule, dict):
            pair = rule.get("pair") or rule.get("participants") or []
            trigger = rule.get("concurrent_trigger", "")
            resolution = rule.get("resolution_rule", "")
        else:
            pair = getattr(rule, "pair", None) or getattr(rule, "participants", None) or []
            trigger = getattr(rule, "concurrent_trigger", "")
            resolution = getattr(rule, "resolution_rule", "")
        pair = [str(p) for p in pair if p]
        if len(pair) < 2:
            continue
        rules.append(
            {
                "index": i,
                "pair": pair[:2],
                "concurrent_trigger": _clean_text(trigger, 220),
                "resolution_rule": _clean_text(resolution, 320),
            }
        )
    return rules


# ---------------------------------------------------------------------------
# LLM context / prompts
# ---------------------------------------------------------------------------


def build_arch_context(bundle: HandoffBundle, baseline_graph: Dict[str, TaskRecord]) -> Dict[str, Any]:
    """Build the compact, self-contained JSON context handed to the planner LLM."""
    gdds = []
    for g in _gdd_index(bundle).values():
        gdds.append(
            {
                "gdd_id": str(g.gdd_id),
                "title": _clean_text(getattr(g, "title", ""), 80),
                "pillar": _clean_text(getattr(g, "pillar_origin", ""), 30),
                "priority": _clean_text(getattr(g, "priority", ""), 10),
                "focus_tier": _clean_text(getattr(g, "focus_tier", ""), 30),
                "summary": _clean_text(getattr(g, "summary", ""), 160),
                "core_rules": _clean_text(getattr(g, "core_rules", ""), 200),
                "acceptance_oracle": _clean_text(getattr(g, "acceptance_oracle", ""), 120),
                "win_exit": _clean_text(getattr(g, "win_exit", ""), 80),
            }
        )
    deliverables = _deliverables_by_req(bundle)
    tasks = []
    for t in _production_tasks(baseline_graph):
        d = deliverables.get(t.task_id)
        entry: Dict[str, Any] = {
            "task_id": t.task_id,
            "kind": t.kind.value,
            "title": _clean_text(t.title, 80),
            "gdd_ref": t.gdd_ref,
            "tree_path": _deliverable_tree_path(d) or None,
            "priority": t.priority,
            "reuse_group": t.reuse_group,
            "size_hint": _clean_text(getattr(d, "size_hint", ""), 8) or None,
            "acceptance_criteria": [
                _clean_text(x, 110) for x in (getattr(d, "acceptance_criteria", []) or [])[:4]
            ],
        }
        if d is not None:
            for field_name, limit, cap in (
                ("business_rules", 100, 2),
                ("edge_cases", 90, 1),
                ("deliverable_spec", 200, 1),
            ):
                val = getattr(d, field_name, None)
                if isinstance(val, list):
                    vals = [_clean_text(x, limit) for x in val[:cap]]
                    if vals:
                        entry[field_name] = vals
                elif val:
                    entry[field_name] = _clean_text(val, limit)
            exposed, referenced = _deliverable_symbols(d)
            if exposed:
                entry["exposed_state_ids"] = exposed[:10]
            if getattr(d, "emitted_event_ids", None):
                entry["emitted_event_ids"] = _id_list(getattr(d, "emitted_event_ids"))[:8]
            if referenced:
                entry["referenced_ids"] = referenced[:12]
        tasks.append(entry)
    lead_pillars = list(getattr(getattr(bundle, "manifest", None), "lead_pillars", []) or [])
    target_hours = _target_dev_hours(bundle)
    ctx_out: Dict[str, Any] = {
        "project_id": getattr(getattr(bundle, "manifest", None), "project_id", None),
        "spec_version": getattr(getattr(bundle, "manifest", None), "spec_version", None),
        "lead_pillars": lead_pillars,
        "gdds": gdds,
        "tasks": tasks,
        "interaction_rules": _interaction_rules(bundle),
        "counts": {
            "gdd_count": len(gdds),
            "task_count": len(tasks),
            "interaction_rule_count": len(_interaction_rules(bundle)),
        },
    }
    if target_hours is not None:
        ctx_out["target_dev_hours"] = target_hours
    return ctx_out


def min_modules_for(context: Dict[str, Any]) -> int:
    gdd_count = int(context.get("counts", {}).get("gdd_count", 0))
    task_count = int(context.get("counts", {}).get("task_count", 0))
    if task_count < 8 or gdd_count < 2:
        return max(2, gdd_count)
    return gdd_count + max(1, gdd_count // 3)


_ARCH_SYSTEM_PROMPT = """你是一名严谨的游戏制作软件架构师兼编排规划器（DAG Architect）。
你的唯一职责：阅读策划交接包（GDD、需求交付物、交互矩阵）后，输出一份“架构规划 JSON”，供编排层编译为可执行 DAG 与可视化拓扑。
你必须只输出一个合法 JSON 对象（不要 Markdown 代码块、不要解释文字）。

硬性规则（违反会被校验器拒绝并要求重画）：
1. 模块必须比“一个 GDD 一个模块”更细：把大模块拆成多个内聚子模块（每个子模块仍归属唯一 GDD），不得出现把整个项目拆成几个平行大模块、每个模块后面挂一大串任务的情况；单个模块最多 6 个任务，尽量 2~5 个。
2. 不得跨 GDD 移动需求：任务所属模块的 gdd_ref 必须等于该任务的 gdd_ref（上下文 tasks 中已给出）。
3. 所有生产任务必须且只能出现一次；不得新增、删除、改名、改类任务 ID。
4. 每个任务必须给出 2~4 条具体微步骤 substeps（可执行、可验收、贴合该任务验收标准；不是复述标题）与 1~3 条 acceptance_focus（验收重点，不得超出原验收标准）。
5. 跨模块关系必须显式表达：
   - cross_links：契约/数据/仲裁关联（from_task -> to_task，kind 为 contract 或 arbitration；symbols 必须是上下文中真实存在的状态/事件/输入 ID，如 ST_*、EVT_*、IN_*）。这是软关联，不参与调度。
   - arbitration：把 interaction_rules 中每条 pair 都落成一条裁决约束（participants 用原 pair；constraint 写清并发时谁优先、如何互斥）。
   - xintegr：跨模块联调检查点（node_id 以 XINTEG- 开头，trigger_task_ids 为跨模块联调涉及的任务，checks 为可验证的联调检查项）。凡是 interaction_rules 的 pair 分属不同模块、或跨模块 contract 关联，都必须有对应 XINTEG 覆盖其触发任务；XINTEG 是软检查点，不进入 E1 派发组。
6. 硬依赖克制：tasks[].depends_on 只写“真实数据/契约前置”（如 B 必须等 A 的产物才能开工），尽量少写跨模块硬依赖；能用 XINTEG + 软关联表达的就不要写成硬依赖。depends_on 只能引用已存在任务 ID；不得成环；不得形成模块级环（模块间硬依赖必须是无环 DAG）。
7. 不得把 TECH-001、INTEG-*、QA-FINAL 写进 modules/tasks；它们由编排层自动生成。
8. 所有输出用中文（ID/符号保持原样）。strategy_summary 用 2~3 句说明拆分策略、跨模块联调组织方式与关键路径取舍；risks 列出 2~4 条风险及缓解措施。
9. symbols 只能使用上下文中真实出现的契约符号，不得臆造。
10. pilot_profile（最小可玩垂直切片，先最小闭环、验收通过后再扩面）：选一条跨模块交互路径（通常一个 XINTEG 及其触发任务），声明切片模块与覆盖这些模块全部任务的依赖闭包 task_ids（必须包含全部前置依赖）；deliverables/budget/exit_criteria 必须与切片规模匹配，exit_criteria 的 require_* 不得关闭，policy.enforcement 固定为 gate、release 固定为 after_pilot_passed。未声明 pilot_profile 时校验器会按 XINTEG 自动推导一个确定性切片，不影响校验通过。
11. 可玩垂直切片内聚（按 tree_path / gdd_ref）：优先把同一场景/功能子树下的 SYS + NAR + ART + AUD 组织进同一个可玩垂直切片模块，禁止按工种横向撕裂成纯 ART / 纯 AUD 孤立组。
12. 树距离视觉一致性耦合：同一角色/场景子树下紧密耦合的美术资产，应通过 depends_on 依赖共享风格或角色锚点任务；不同关卡/敌人等远距子树保持解耦以利并行执行。
13. 工期预算动态定容：当上下文提供 target_dev_hours 时，据此动态调整切片数量与粒度（工期越紧，切片越少、核心可玩闭环越优先）。"""


def _arch_output_schema_text(context: Dict[str, Any]) -> str:
    return json.dumps(
        {
            "strategy_summary": "……",
            "modules": [
                {
                    "module_id": "M01",
                    "title": "模块名（体现子功能，如“控台输入与主流程”）",
                    "gdd_ref": "GDD-M01",
                    "pillar": "gameplay",
                    "priority": "P0",
                    "core": True,
                    "summary": "该子模块职责与边界（1~2 句）",
                    "task_ids": ["SYS-001"],
                }
            ],
            "tasks": [
                {
                    "task_id": "SYS-001",
                    "module_id": "M01",
                    "substeps": ["微步骤1", "微步骤2", "微步骤3"],
                    "acceptance_focus": ["验收重点1", "验收重点2"],
                    "rationale": "为什么放在这个子模块",
                    "depends_on": [],
                }
            ],
            "cross_links": [
                {
                    "link_id": "L-001",
                    "from_task": "SYS-001",
                    "to_task": "REQ-NARR-SCN001",
                    "kind": "contract",
                    "symbols": ["ST_TURN_INDEX"],
                    "rationale": "上游暴露契约、下游引用",
                }
            ],
            "arbitration": [
                {
                    "participants": ["SYS-001", "SYS-002"],
                    "constraint": "并发时谁优先、如何互斥",
                    "source": "system_interaction_matrix",
                }
            ],
            "xintegr": [
                {
                    "node_id": "XINTEG-M01-M03",
                    "title": "联调检查点标题",
                    "trigger_task_ids": ["SYS-001", "REQ-NARR-SCN001"],
                    "checks": ["联调检查项1", "联调检查项2"],
                    "symbols": ["ST_TURN_INDEX"],
                    "rationale": "为什么需要联调",
                }
            ],
            "pilot_profile": {
                "schema_version": "pilot-profile/v1",
                "pilot_id": "PILOT-M01-M03",
                "title": "最小可玩闭环（占位示例，按实际路径改写）",
                "modules": ["M01", "M03"],
                "task_ids": ["SYS-001", "REQ-NARR-SCN001"],
                "deliverables": [
                    {"module_id": "M01", "task_ids": ["SYS-001"]},
                    {"module_id": "M03", "task_ids": ["REQ-NARR-SCN001"]},
                ],
                "interaction_path": {"xintegr_ids": ["XINTEG-M01-M03"]},
                "budget": {"max_tasks": 2, "max_groups": 2, "max_hours": 8, "max_failed_attempts": 1},
                "exit_criteria": {
                    "require_groups_active": True,
                    "require_tasks_succeeded": True,
                    "require_xintegr_succeeded": True,
                    "require_deliverables_complete": True,
                },
            },
            "risks": [{"summary": "风险", "mitigation": "缓解措施"}],
        },
        ensure_ascii=False,
        indent=1,
    )


def build_arch_prompts(
    context: Dict[str, Any],
    *,
    previous_plan: Optional[Dict[str, Any]] = None,
    errors: Optional[List[str]] = None,
) -> Tuple[str, str]:
    """Build (system, user) prompts for the initial call or a repair round."""
    min_modules = min_modules_for(context)
    gdd_ids = [g["gdd_id"] for g in context.get("gdds", [])]
    base_rules = f"""
输出要求（架构规划 JSON，不要任何解释文字）：
- modules 数量至少 {min_modules} 个（= GDD 数 {len(gdd_ids)} + 额外拆分）；每个 GDD 至少 2 个子模块（如果该 GDD 的生产任务 >= 3）；单个模块 2~5 个任务为宜，不得超过 6 个。
- 必须按「垂直可玩切片（Vertical Playable Slice）」拆分子模块，**严禁按纯工种横切成“纯程序组 / 纯叙事组 / 纯美术组 / 纯音频组”孤岛**：
  - 每个切片模块应尽量打包同一玩法节点/场景下的紧密关联任务（例如把同一核心循环或同一场景的 SYS 系统 + 对应 ART 美术/UI + 对应 AUD 音效 + 对应 NAR 文案放进同一个切片模块，让每做完一个切片就是一段音画合一、人能直接试玩审核的完整体验）；
  - 优先把“最小可玩核心闭环”打成第 1 个切片（放入 pilot_profile），其余支线/进阶体验/结算润色按紧耦合度拆成后续独立切片，不同关卡/次要小怪之间弱耦合可并行推进；
  - 仅当某个跨全场的共享视觉板或全局 BGM 确实无法归入单一玩法切片时，才允许单独归为全局表现模块；模块标题要体现玩法/场景切片含义（如“M01 核心循环切片·杠杆拍击与主界面反馈”）。
- 所有 {context.get('counts', {}).get('task_count', 0)} 个任务必须覆盖且仅覆盖一次；每个任务给 2~3 条精炼 substeps（每条 <= 40 字）+ 1~2 条 acceptance_focus（每条 <= 45 字）+ 简短 rationale（<= 40 字）。
- 输出紧凑 JSON（避免多余缩进空行与冗长散文），确保完整输出不触发 max_tokens 截断。
- interaction_rules 共 {context.get('counts', {}).get('interaction_rule_count', 0)} 条：每条都要在 arbitration 中出现（participants 用原 pair）；若 pair 分属不同模块，必须被某个 xintegr 的 trigger_task_ids 覆盖这两个任务。
- 除交互矩阵外，上下文里 exposed_state_ids/emitted_event_ids 与 referenced_ids 有交集的跨模块任务对，也要有 cross_links（kind=contract）与覆盖它们的 xintegr。
- 跨模块软关联（cross_links/arbitration）不参与调度；硬依赖 depends_on 只写真实前置，跨模块硬依赖尽量 <= 3 条，且模块级不得成环。
- symbols 只能从上下文中的真实符号（ST_*、EVT_*、IN_* 等）选择，不得臆造。
- risks 给 2~4 条并带 mitigation；strategy_summary 说明模块拆分、跨模块联调、关键路径与减重余量考虑。
- 可选 pilot_profile：声明“先最小闭环、通过后再扩面”的垂直切片（一条跨模块交互路径 + 切片任务依赖闭包 + 交付清单/预算/退出标准）；不声明时校验器按 XINTEG 自动推导。声明后必须与 modules/tasks 自洽，否则按校验错误要求重画。
- 你必须在模块层就体现“模块之间有关联、可联调”：不要把四个平行大模块各自堆任务。
"""
    if previous_plan is None or not errors:
        user = (
            "请根据以下策划交接上下文设计架构规划 JSON。\n\n"
            "【交接上下文 context】\n"
            + json.dumps(context, ensure_ascii=False)
            + "\n\n【输出 JSON 结构示例（字段名必须一致；示例值仅为占位）】\n"
            + _arch_output_schema_text(context)
            + "\n\n"
            + base_rules
        )
        return _ARCH_SYSTEM_PROMPT, user
    user = (
        "你上一轮输出的架构规划 JSON 没有通过校验器。请根据错误清单完整修正并重新输出完整 JSON（不要只输出补丁、不要解释）。\n\n"
        "【交接上下文 context】\n"
        + json.dumps(context, ensure_ascii=False)
        + "\n\n【上一轮 JSON】\n"
        + json.dumps(previous_plan, ensure_ascii=False)
        + "\n\n【校验错误（必须逐条修复）】\n"
        + json.dumps(errors, ensure_ascii=False, indent=1)
        + "\n\n【输出要求】\n"
        + base_rules
    )
    return _ARCH_SYSTEM_PROMPT, user


# ---------------------------------------------------------------------------
# deterministic baseline
# ---------------------------------------------------------------------------


def _default_substeps(task: TaskRecord, deliverable: Any) -> List[str]:
    ac = [str(x) for x in (getattr(deliverable, "acceptance_criteria", []) or [])]
    title = _clean_text(task.title, 48)
    steps = [f"核对 {task.task_id} 的任务范围、依赖与写域，确认验收口径"]
    if ac:
        steps.append(f"按核心验收标准实现：{_clean_text(ac[0], 72)}")
        if len(ac) > 1:
            steps.append(f"补齐边界与次要验收项：{_clean_text(ac[1], 72)}")
    else:
        steps.append(f"实现「{title}」的核心内容")
    steps.append("执行自测/校验并整理交付物，确认满足验收标准")
    return steps[:4]


def _default_acceptance_focus(deliverable: Any) -> List[str]:
    ac = [str(x) for x in (getattr(deliverable, "acceptance_criteria", []) or [])]
    return [_clean_text(x, 90) for x in ac[:2] if _clean_text(x, 90)]


_DISCIPLINE_LABELS: Dict[str, str] = {
    "SYS": "系统机制",
    "NAR": "叙事与场景逻辑",
    "ART": "美术表现",
    "AUD": "音频表现",
}
_KIND_ORDER = ("SYS", "NAR", "ART", "AUD")


def _deterministic_module_slices(gdd_id: str, mod_tasks: List[TaskRecord]) -> List[Tuple[str, str]]:
    """Split one GDD's production tasks into >=2 cohesive sub-modules when it has >=3 tasks.

    Strategy: one module per discipline (SYS/NAR/ART/AUD) so cross-discipline contract links,
    arbitration and XINTEG checkpoints become cross-module relations; a single-discipline GDD
    with >=3 tasks is split by task groups (<=2 tasks each); any slice >4 tasks is chunked.
    Returns [(label, suffix)] in deterministic order.
    """
    by_kind: Dict[str, List[TaskRecord]] = {}
    for t in sorted(mod_tasks, key=lambda x: x.task_id):
        by_kind.setdefault(t.kind.value, []).append(t)
    kinds = [k for k in _KIND_ORDER if k in by_kind] + sorted(k for k in by_kind if k not in _KIND_ORDER)
    slices: List[Tuple[str, List[TaskRecord]]] = []
    for k in kinds:
        group = by_kind[k]
        label = _DISCIPLINE_LABELS.get(k, k)
        if len(group) > 6:
            # Chunk large single-discipline groups into balanced <=4-task slices.
            parts = (len(group) + 3) // 4
            size = (len(group) + parts - 1) // parts
            for i in range(0, len(group), size):
                slices.append((label, group[i : i + size]))
        else:
            slices.append((label, group))
    if len(slices) == 1 and len(mod_tasks) >= 3:
        # Single discipline with >=3 tasks: split into two balanced slices (each <=4).
        half = (len(mod_tasks) + 1) // 2
        ordered = sorted(mod_tasks, key=lambda x: x.task_id)
        slices = [(slices[0][0], ordered[:half]), (slices[0][0], ordered[half:])]
    if len(slices) >= 3 and all(len(group) == 1 for _, group in slices):
        # Every discipline had a single task: instead of many 1-task "modules", pair adjacent
        # disciplines into cohesive 2-task sub-modules so each module has real micro-tasks and
        # cross-discipline relations stay visible between modules.
        merged: List[Tuple[str, List[TaskRecord]]] = []
        ordered = [group[0] for _, group in slices]
        for i in range(0, len(ordered), 2):
            chunk = ordered[i : i + 2]
            label = "/".join(_DISCIPLINE_LABELS.get(t.kind.value, t.kind.value) for t in chunk)
            merged.append((label, chunk))
        slices = merged
    out: List[Tuple[str, str]] = []
    for label, group in slices:
        tids = [t.task_id for t in group]
        out.append((label, ",".join(tids)))
    return out


def deterministic_plan(bundle: HandoffBundle, baseline_graph: Dict[str, TaskRecord]) -> Dict[str, Any]:
    """Offline fallback: every GDD is split into finer sub-modules (by discipline), with
    micro-steps per task and cross-module links / arbitration / XINTEG derived from the bundle.

    This is deliberately NOT "one GDD = one module": the baseline must satisfy the same
    granularity and cross-module-relation expectations as an LLM plan so that a fallback is
    still a usable, reviewable architecture rather than a degraded coarse DAG.
    """
    deliverables = _deliverables_by_req(bundle)
    gdds = _gdd_index(bundle)
    lead_pillars = list(getattr(getattr(bundle, "manifest", None), "lead_pillars", []) or [])
    tasks = _production_tasks(baseline_graph)
    prod_ids = {t.task_id for t in tasks}

    modules: List[Dict[str, Any]] = []
    task_entries: List[Dict[str, Any]] = []
    seq = 0
    for gdd_id in sorted(gdds):
        g = gdds[gdd_id]
        mod_tasks = [t for t in tasks if t.gdd_ref == gdd_id]
        if not mod_tasks:
            continue
        slices = _deterministic_module_slices(gdd_id, mod_tasks)
        task_by_id = {t.task_id: t for t in mod_tasks}
        # Build module/task entries for each slice; label is display-only, module_id stays Mnn.
        multi = len(slices) > 1
        for label, tids_csv in slices:
            seq += 1
            mid = f"M{seq:02d}"
            slice_tids = [x for x in tids_csv.split(",") if x]
            gm = "、".join(slice_tids[:4]) + ("…" if len(slice_tids) > 4 else "")
            modules.append(
                {
                    "module_id": mid,
                    "title": _clean_text(f"{label}｜{g.title}", 56) or f"{gdd_id} {label}",
                    "gdd_ref": gdd_id,
                    "pillar": _clean_text(getattr(g, "pillar_origin", ""), 20),
                    "priority": _clean_text(getattr(g, "priority", "P2"), 8) or "P2",
                    "core": (getattr(g, "priority", "") == "P0") or (getattr(g, "pillar_origin", "") in lead_pillars),
                    "summary": _clean_text(
                        f"{gdd_id} 的「{label}」子模块，负责 {gm}；设计摘要：{getattr(g, 'summary', '') or '见 GDD 原文'}。",
                        160,
                    ),
                    "task_ids": list(slice_tids),
                }
            )
            for tid in slice_tids:
                t = task_by_id[tid]
                d = deliverables.get(tid)
                deps = sorted(set(t.depends_on) & (prod_ids | {"TECH-001"}))
                if "TECH-001" in baseline_graph and "TECH-001" not in deps:
                    deps = ["TECH-001"] + deps
                task_entries.append(
                    {
                        "task_id": tid,
                        "module_id": mid,
                        "kind": t.kind.value,
                        "title": _clean_text(t.title, 60),
                        "gdd_ref": t.gdd_ref,
                        "priority": t.priority,
                        "substeps": _default_substeps(t, d),
                        "acceptance_focus": _default_acceptance_focus(d),
                        "rationale": (
                            f"服务于「{_clean_text(getattr(g, 'title', gdd_id), 30)}」的「{label}」子模块"
                            f"（{gdd_id}，任务 {tid}）" + ("；与其他子模块的关系见 cross_links / XINTEG。" if multi else "。")
                        ),
                        "depends_on": deps,
                    }
                )

    task_modules = _task_module_map(task_entries)
    links, arbitration, xintegr, risks = _derive_relations(bundle, baseline_graph, modules, task_modules)
    plan: Dict[str, Any] = {
        "schema_version": ARCH_SCHEMA_VERSION,
        "source": "deterministic",
        "fallback_reason": None,
        "lead_pillars": lead_pillars,
        "strategy_summary": (
            "确定性基线：每个 GDD 按职责（系统机制/叙事与场景逻辑/美术表现/音频表现）拆分子模块，"
            "任务内以微步骤细化；跨子模块契约与交互裁决以软关联（cross_links/arbitration）与 "
            "XINTEG 联调检查点显式表达，硬依赖保持最小。"
        ),
        "modules": modules,
        "tasks": task_entries,
        "cross_links": links,
        "arbitration": arbitration,
        "xintegr": xintegr,
        "risks": risks,
    }
    # R-02：确定性基线与 LLM 计划一样，总是附带一个显式的最小垂直切片 profile
    # （选跨模块 XINTEG 交互路径 → 依赖闭包 → 交付清单/预算/退出标准），由编译器带到 E1。
    plan["pilot_profile"] = build_default_pilot_profile(plan, baseline_graph)
    return plan


# ---------------------------------------------------------------------------
# relation derivation (shared by deterministic + validator auto-supplement)
# ---------------------------------------------------------------------------


def _derive_relations(
    bundle: HandoffBundle,
    baseline_graph: Dict[str, TaskRecord],
    modules: Sequence[Dict[str, Any]],
    task_modules: Dict[str, str],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Derive contract links, arbitration rules and XINTEG checkpoints from bundle."""
    deliverables = _deliverables_by_req(bundle)
    task_by_id = {t.task_id: t for t in _production_tasks(baseline_graph)}
    module_by_id = {m["module_id"]: m for m in modules}
    allowed = _allowed_symbols(bundle)

    links: List[Dict[str, Any]] = []
    seen_link_keys: Set[Tuple[str, str, str]] = set()

    def add_link(entry: Dict[str, Any]) -> None:
        key = (entry["from_task"], entry["to_task"], entry["kind"])
        if key in seen_link_keys or entry["from_task"] == entry["to_task"]:
            return
        if len(links) >= MAX_LINKS:
            return
        seen_link_keys.add(key)
        entry["link_id"] = f"L-{len(links) + 1:03d}"
        links.append(entry)

    # --- contract links: task A exposes a symbol referenced by task B ---
    exposed_by: Dict[str, Set[str]] = {}
    referenced_by: Dict[str, Set[str]] = {}
    for tid, d in deliverables.items():
        if tid not in task_by_id:
            continue
        exp, ref = _deliverable_symbols(d)
        exposed_by[tid] = set(exp)
        referenced_by[tid] = set(ref)
    for a in sorted(exposed_by):
        for b in sorted(referenced_by):
            if a == b:
                continue
            shared = sorted(exposed_by[a] & referenced_by[b])
            if not shared:
                continue
            ma, mb = task_modules.get(a), task_modules.get(b)
            if not ma or not mb:
                continue
            add_link(
                {
                    "from_task": a,
                    "to_task": b,
                    "from_module": ma,
                    "to_module": mb,
                    "kind": "contract",
                    "symbols": [s for s in shared if s in allowed][:MAX_SYMBOLS],
                    "rationale": f"{a} 暴露的契约符号被 {b} 引用，联调时需核对可达性与一致性。",
                    "hard": False,
                    "auto": True,
                }
            )

    # --- interaction rules -> arbitration entries ---
    rules = _interaction_rules(bundle)
    arbitration: List[Dict[str, Any]] = []
    rule_pairs: Set[Tuple[str, str]] = set()
    for rule in rules:
        a, b = rule["pair"][0], rule["pair"][1]
        if a not in task_by_id or b not in task_by_id:
            continue
        pair = tuple(sorted((a, b)))
        if pair in rule_pairs:
            continue
        rule_pairs.add(pair)
        modules_for_pair = sorted({task_modules.get(a, ""), task_modules.get(b, "")} - {""})
        arbitration.append(
            {
                "participants": [a, b],
                "module_ids": modules_for_pair,
                "constraint": rule["resolution_rule"] or rule["concurrent_trigger"],
                "concurrent_trigger": rule["concurrent_trigger"],
                "source": "system_interaction_matrix",
            }
        )
        symbols = _extract_declared_symbols(rule["resolution_rule"], allowed)[:MAX_SYMBOLS]
        add_link(
            {
                "from_task": a,
                "to_task": b,
                "from_module": task_modules.get(a, ""),
                "to_module": task_modules.get(b, ""),
                "kind": "arbitration",
                "symbols": symbols,
                "rationale": _clean_text(rule["resolution_rule"], 240),
                "hard": False,
                "auto": True,
            }
        )

    # --- XINTEG checkpoints: merge needs per unordered module pair ---
    needs: Dict[Tuple[str, ...], Dict[str, Any]] = {}

    def need_for(mods: Iterable[str]) -> Dict[str, Any]:
        key = tuple(sorted(set(m for m in mods if m)))
        if key not in needs:
            needs[key] = {"module_ids": list(key), "triggers": set(), "symbols": set(), "checks": [], "rationale": []}
        return needs[key]

    for a, b in sorted(rule_pairs):
        ma, mb = task_modules.get(a, ""), task_modules.get(b, "")
        if not ma or not mb or ma == mb:
            continue
        need = need_for([ma, mb])
        need["triggers"].update({a, b})
        rule = next((r for r in rules if tuple(sorted(r["pair"][:2])) == (a, b)), None)
        text = rule["resolution_rule"] if rule else ""
        for s in _extract_declared_symbols(text, allowed):
            need["symbols"].add(s)
        if text:
            need["checks"].append(f"联调验证 {a} 与 {b} 的并发/裁决规则：{_clean_text(text, 320)}")
            need["rationale"].append(f"{a}×{b} 存在跨模块并发裁决约束")

    for link in list(links):
        if link["kind"] != "contract":
            continue
        ma, mb = link["from_module"], link["to_module"]
        if not ma or not mb or ma == mb:
            continue
        need = need_for([ma, mb])
        need["triggers"].update({link["from_task"], link["to_task"]})
        need["symbols"].update(link.get("symbols", []))
        need["checks"].append(
            f"联调验证 {link['from_task']} → {link['to_task']} 的契约符号可达且语义一致：{', '.join(link.get('symbols', [])[:4])}"
        )
        need["rationale"].append(f"{link['from_task']} 的契约被 {link['to_task']} 引用")

    xintegr: List[Dict[str, Any]] = []
    for key in sorted(needs):
        if len(key) < 2:
            continue
        need = needs[key]
        mod_ids = list(key)
        trigger = sorted(need["triggers"])
        titles = []
        gdd_refs: List[str] = []
        for m in mod_ids:
            meta = module_by_id.get(m, {})
            titles.append(_clean_text(meta.get("title", m), 20))
            if meta.get("gdd_ref"):
                gdd_refs.append(str(meta["gdd_ref"]))
        node_id = f"{XINTEG_PREFIX}{'-'.join(mod_ids)}"
        xintegr.append(
            {
                "node_id": node_id,
                "title": f"联调检查点：{' × '.join(titles)}",
                "module_ids": mod_ids,
                "trigger_task_ids": trigger,
                "gdd_refs": list(dict.fromkeys(gdd_refs)),
                "symbols": sorted(need["symbols"])[:MAX_SYMBOLS + 2],
                "checks": list(dict.fromkeys(need["checks"]))[:MAX_CHECKS],
                "rationale": "；".join(list(dict.fromkeys(need["rationale"]))[:3]),
            }
        )

    risks = [
        {
            "summary": "跨模块硬依赖过多会拉长关键路径并降低并行度",
            "mitigation": "cross_links/XINTEG 均为软关联；仅真实数据前置写入 depends_on，并在 CPM 复查关键路径。",
        },
        {
            "summary": "跨模块契约（状态/事件）语义漂移导致联调失败",
            "mitigation": "以 XINTEG 检查清单与 QA-FINAL 全量验收兜底；执行层 E1 指令显式携带关联任务与验收重点。",
        },
        {
            "summary": "时间压力下减重可能削弱非核心模块的跨模块表现",
            "mitigation": "核心模块与 TECH/INTEG/XINTEG/QA 不可减；非核心减重需人工审批，并保留验收底线（quality contract）。",
        },
    ]
    return links, arbitration, xintegr, risks


# ---------------------------------------------------------------------------
# validation + normalisation
# ---------------------------------------------------------------------------


def _group_cycle(modules: Sequence[Dict[str, Any]], tasks: Sequence[Dict[str, Any]]) -> List[str]:
    """Return cycle path of modules if module-level hard dependency graph has a cycle."""
    task_mod = {t["task_id"]: t["module_id"] for t in tasks}
    mod_ids = [m["module_id"] for m in modules]
    adj: Dict[str, Set[str]] = {m: set() for m in mod_ids}
    for t in tasks:
        owner = task_mod[t["task_id"]]
        for dep in t.get("depends_on", []):
            dep_mod = task_mod.get(dep)
            if dep_mod and dep_mod != owner:
                adj[dep_mod].add(owner)  # dep module must finish before owner module
    WHITE, GRAY, BLACK = 0, 1, 2
    color = {m: WHITE for m in mod_ids}
    stack: List[str] = []
    cycle: List[str] = []

    def dfs(u: str) -> bool:
        color[u] = GRAY
        stack.append(u)
        for v in sorted(adj.get(u, ())):
            if color.get(v) == GRAY:
                idx = stack.index(v)
                cycle.extend(stack[idx:] + [v])
                return True
            if color.get(v) == WHITE and dfs(v):
                return True
        stack.pop()
        color[u] = BLACK
        return False

    for m in sorted(mod_ids):
        if color[m] == WHITE and dfs(m):
            return cycle
    return []


def validate_and_normalize(
    plan: Any,
    bundle: HandoffBundle,
    baseline_graph: Dict[str, TaskRecord],
    *,
    source: str = "llm",
) -> Tuple[Dict[str, Any], List[str], List[str]]:
    """Validate an architecture plan; auto-fix safe issues; return (normalized, errors, warnings)."""
    errors: List[str] = []
    warnings: List[str] = []
    deliverables = _deliverables_by_req(bundle)
    gdds = _gdd_index(bundle)
    allowed = _allowed_symbols(bundle)
    prod = _production_tasks(baseline_graph)
    prod_ids = [t.task_id for t in prod]
    prod_set = set(prod_ids)
    task_meta = {t.task_id: t for t in prod}

    if not isinstance(plan, dict):
        return {}, ["E_SCHEMA: 输出必须是 JSON 对象"], warnings
    for candidate_key in ("plan", "architecture"):
        if "modules" not in plan and isinstance(plan.get(candidate_key), dict):
            plan = plan[candidate_key]
            break

    # ---------------- modules ----------------
    raw_modules = plan.get("modules")
    if not isinstance(raw_modules, list) or not raw_modules:
        return {}, ["E_SCHEMA: modules 必须是非空数组"], warnings
    modules: List[Dict[str, Any]] = []
    seen_mod_ids: Set[str] = set()
    for i, raw in enumerate(raw_modules):
        if not isinstance(raw, dict):
            errors.append(f"E_SCHEMA: modules[{i}] 不是对象")
            continue
        mid = str(raw.get("module_id") or "").strip()
        if not mid or not _MODULE_ID_RE.match(mid):
            errors.append(f"E_MODULE_ID: modules[{i}].module_id 非法或缺失: {mid!r}")
            continue
        if mid in seen_mod_ids:
            errors.append(f"E_MODULE_DUP: module_id 重复: {mid}")
            continue
        gdd_ref = str(raw.get("gdd_ref") or "").strip()
        if gdd_ref not in gdds:
            errors.append(f"E_MODULE_GDD: 模块 {mid} 的 gdd_ref 不存在: {gdd_ref!r}")
            continue
        seen_mod_ids.add(mid)
        modules.append(
            {
                "module_id": mid,
                "title": _clean_text(raw.get("title") or mid, 60) or mid,
                "gdd_ref": gdd_ref,
                "pillar": _clean_text(raw.get("pillar") or getattr(gdds[gdd_ref], "pillar_origin", ""), 24),
                "priority": _clean_text(raw.get("priority") or getattr(gdds[gdd_ref], "priority", "P2"), 8),
                "core": bool(raw.get("core", False)),
                "summary": _clean_text(raw.get("summary") or getattr(gdds[gdd_ref], "summary", ""), 160),
                "task_ids": [],
            }
        )
    mod_by_id = {m["module_id"]: m for m in modules}
    if not modules:
        errors.append("E_MODULES_EMPTY: 没有有效模块")
        return {}, errors, warnings

    def ensure_module_for_gdd(gdd_ref: str) -> Dict[str, Any]:
        """Repair an omitted GDD slice instead of dropping valid production tasks."""
        for existing in modules:
            if existing["gdd_ref"] == gdd_ref:
                return existing
        seq = len(modules) + 1
        while f"M{seq:02d}" in mod_by_id:
            seq += 1
        mid = f"M{seq:02d}"
        g = gdds[gdd_ref]
        priority = _clean_text(getattr(g, "priority", "P2"), 8) or "P2"
        created = {
            "module_id": mid,
            "title": _clean_text(f"{getattr(g, 'title', gdd_ref)}｜补全模块", 60) or f"{gdd_ref} 补全模块",
            "gdd_ref": gdd_ref,
            "pillar": _clean_text(getattr(g, "pillar_origin", ""), 24),
            "priority": priority,
            "core": priority == "P0",
            "summary": _clean_text(f"{gdd_ref} 的校验补全子模块，承接模型遗漏或放错位置的生产任务。", 160),
            "task_ids": [],
        }
        modules.append(created)
        mod_by_id[mid] = created
        return created

    # ---------------- tasks ----------------
    raw_tasks = plan.get("tasks")
    if not isinstance(raw_tasks, list) or not raw_tasks:
        return {}, errors + ["E_SCHEMA: tasks 必须是非空数组"], warnings
    tasks: List[Dict[str, Any]] = []
    seen_tids: Set[str] = set()
    for i, raw in enumerate(raw_tasks):
        if not isinstance(raw, dict):
            errors.append(f"E_SCHEMA: tasks[{i}] 不是对象")
            continue
        tid = str(raw.get("task_id") or "").strip()
        if tid not in prod_set:
            errors.append(f"E_UNKNOWN_TASK: tasks[{i}].task_id 不是生产任务: {tid!r}")
            continue
        if tid in seen_tids:
            errors.append(f"E_TASK_DUP: 任务重复出现: {tid}")
            continue
        seen_tids.add(tid)
        src = task_meta[tid]
        mid = str(raw.get("module_id") or "").strip()
        owner = mod_by_id.get(mid)
        if owner is None or owner["gdd_ref"] != src.gdd_ref:
            target_module = ensure_module_for_gdd(src.gdd_ref)
            warnings.append(
                f"W_TASK_MODULE_RELOCATED: 任务 {tid} 属于 {src.gdd_ref}，"
                f"已从 {mid or '空模块'} 移入同 GDD 的模块 {target_module['module_id']}"
            )
            mid = target_module["module_id"]
        # substeps
        raw_steps = raw.get("substeps")
        substeps: List[str] = []
        if isinstance(raw_steps, list):
            for s in raw_steps:
                text = _clean_text(s, 140)
                if text and text not in substeps:
                    substeps.append(text)
        if len(substeps) < 2:
            errors.append(f"E_SUBSTEPS: 任务 {tid} 需要至少 2 条具体 substeps（当前 {len(substeps)} 条）")
        if len(substeps) > MAX_SUBSTEPS:
            warnings.append(f"W_SUBSTEPS_TRIM: 任务 {tid} 的 substeps 超过 {MAX_SUBSTEPS} 条，已截断")
            substeps = substeps[:MAX_SUBSTEPS]
        focus_raw = raw.get("acceptance_focus")
        focus: List[str] = []
        if isinstance(focus_raw, list):
            for s in focus_raw:
                text = _clean_text(s, 100)
                if text and text not in focus:
                    focus.append(text)
        if len(focus) > MAX_ACCEPTANCE_FOCUS:
            focus = focus[:MAX_ACCEPTANCE_FOCUS]
        # depends_on
        deps_raw = raw.get("depends_on")
        deps: List[str] = []
        if isinstance(deps_raw, list):
            for d in deps_raw:
                ds = str(d).strip()
                if ds and ds not in deps:
                    deps.append(ds)
        bad_deps = [d for d in deps if d not in prod_set and d != "TECH-001"]
        if bad_deps:
            errors.append(f"E_UNKNOWN_DEP: 任务 {tid} 的 depends_on 引用未知任务: {bad_deps}")
            deps = [d for d in deps if d in prod_set or d == "TECH-001"]
        if tid in deps:
            errors.append(f"E_SELF_DEP: 任务 {tid} 依赖自身")
            deps = [d for d in deps if d != tid]
        if tid != "TECH-001" and "TECH-001" not in deps and "TECH-001" in baseline_graph:
            deps = ["TECH-001"] + deps
            warnings.append(f"W_AUTO_TECH: 任务 {tid} 未声明 TECH-001 前置，已自动补齐")
        tasks.append(
            {
                "task_id": tid,
                "module_id": mid,
                "kind": src.kind.value,
                "title": _clean_text(raw.get("title") or src.title, 80),
                "gdd_ref": src.gdd_ref,
                "priority": src.priority,
                "substeps": substeps,
                "acceptance_focus": focus[:MAX_ACCEPTANCE_FOCUS],
                "rationale": _clean_text(raw.get("rationale"), 160),
                "depends_on": sorted(set(deps)),
            }
        )

    # coverage
    missing = [tid for tid in prod_ids if tid not in seen_tids]
    if missing:
        for tid in missing:
            t = task_meta[tid]
            target_module = ensure_module_for_gdd(t.gdd_ref)
            d = deliverables.get(tid)
            deps = sorted(set(t.depends_on) & (prod_set | {"TECH-001"}))
            if "TECH-001" in baseline_graph and "TECH-001" not in deps:
                deps = ["TECH-001"] + deps
            tasks.append(
                {
                    "task_id": tid,
                    "module_id": target_module["module_id"],
                    "kind": t.kind.value,
                    "title": _clean_text(t.title, 80),
                    "gdd_ref": t.gdd_ref,
                    "priority": t.priority,
                    "substeps": _default_substeps(t, d),
                    "acceptance_focus": _default_acceptance_focus(d),
                    "rationale": "模型漏列该生产任务，已按基线依赖与交付验收标准补全。",
                    "depends_on": deps,
                }
            )
            seen_tids.add(tid)
            warnings.append(f"W_COVERAGE_AUTOFILL: 已补全模型遗漏的生产任务 {tid}（模块 {target_module['module_id']}）")
    dup_mods: Dict[str, List[str]] = {}
    for t in tasks:
        dup_mods.setdefault(t["module_id"], []).append(t["task_id"])
    for m in modules:
        declared = [str(x) for x in (m.get("task_ids") or [])] if isinstance(m.get("task_ids"), list) else []
        actual = sorted(dup_mods.get(m["module_id"], []))
        if declared and set(declared) != set(actual):
            warnings.append(f"W_MODULE_TASK_LIST: 模块 {m['module_id']} 的 task_ids 与 tasks[].module_id 不一致，已按 tasks 重建")
        m["task_ids"] = actual
    empty_mods = [m["module_id"] for m in modules if not m["task_ids"]]
    if empty_mods:
        warnings.append(f"W_EMPTY_MODULE: 模块 {empty_mods} 没有任务，已移除")
        modules = [m for m in modules if m["task_ids"]]
        mod_by_id = {m["module_id"]: m for m in modules}
        if not modules:
            return {}, errors + ["E_MODULES_EMPTY: 所有模块均为空"], warnings

    # Keep only tasks whose module still exists (none dropped when module has tasks).
    task_tree_paths = {
        tid: _deliverable_tree_path(deliverables.get(tid))
        for tid in prod_ids
        if _deliverable_tree_path(deliverables.get(tid))
    }
    modules, split_warnings = _split_oversized_modules(modules, tasks, tree_paths=task_tree_paths)
    warnings.extend(split_warnings)
    if len(modules) > MAX_RECOMMENDED_MODULES:
        warnings.append(
            f"W_TOO_MANY_MODULES: 当前拆分出 {len(modules)} 个模块（建议 ≤{MAX_RECOMMENDED_MODULES}），"
            "过多任务组会放大串联失败与限流风险，建议检查粒度"
        )
    mod_by_id = {m["module_id"]: m for m in modules}
    task_modules = _task_module_map(tasks)

    # task-level DAG acyclicity (production + TECH)
    tmp_tasks: Dict[str, TaskRecord] = {}
    for tid in prod_ids:
        t = baseline_graph[tid].model_copy(deep=True)
        t.depends_on = list(next((x["depends_on"] for x in tasks if x["task_id"] == tid), []))
        tmp_tasks[tid] = t
    if "TECH-001" in baseline_graph:
        tmp_tasks["TECH-001"] = baseline_graph["TECH-001"].model_copy(deep=True)
    try:
        validate_dag_acyclic(list(tmp_tasks.values()))
    except OrchestratorError as exc:
        errors.append(f"E_TASK_CYCLE: 任务级硬依赖成环: {exc}")
    except Exception as exc:  # pragma: no cover - defensive
        errors.append(f"E_TASK_CYCLE: 任务级硬依赖校验失败: {exc}")

    # group-level cycle pre-check (module hard dependency graph)
    cyc = _group_cycle(modules, tasks)
    if cyc:
        errors.append(f"E_GROUP_CYCLE: 模块级硬依赖成环（沿任务 depends_on 提升）: {' -> '.join(cyc)}")

    # ---------------- cross_links ----------------
    raw_links = plan.get("cross_links") if isinstance(plan.get("cross_links"), list) else []
    links: List[Dict[str, Any]] = []
    seen_lids: Set[str] = set()
    seen_link_sig: Set[Tuple[str, str, str]] = set()
    for i, raw in enumerate(raw_links):
        if not isinstance(raw, dict):
            warnings.append(f"W_LINK_SKIP: cross_links[{i}] 不是对象，已忽略")
            continue
        a = str(raw.get("from_task") or "").strip()
        b = str(raw.get("to_task") or "").strip()
        if a not in prod_set or b not in prod_set:
            errors.append(f"E_LINK_TASK: cross_links[{i}] 引用了未知任务: {a!r} -> {b!r}")
            continue
        if a == b:
            warnings.append(f"W_LINK_SELF: cross_links[{i}] 自关联已忽略")
            continue
        kind = str(raw.get("kind") or "contract").strip()
        if kind not in ("contract", "arbitration"):
            warnings.append(f"W_LINK_KIND: cross_links[{i}].kind={kind!r} 非法，已按 contract 处理")
            kind = "contract"
        sig = (a, b, kind)
        if sig in seen_link_sig:
            continue
        seen_link_sig.add(sig)
        lid = str(raw.get("link_id") or "").strip()
        if not lid or lid in seen_lids:
            seq = len(links) + 1
            lid = f"L-{seq:03d}"
            while lid in seen_lids:
                seq += 1
                lid = f"L-{seq:03d}"
        seen_lids.add(lid)
        raw_symbols = raw.get("symbols") if isinstance(raw.get("symbols"), list) else []
        syms = _validate_plan_symbol_list(
            raw_symbols,
            allowed,
            owner_label=f"cross_links {lid} ({a}->{b})",
            err_code="E_LINK_SYMBOL_INVALID",
            warn_code="W_LINK_SYMBOL",
            errors=errors,
            warnings=warnings,
            limit=MAX_SYMBOLS,
        )
        links.append(
            {
                "link_id": lid,
                "from_task": a,
                "to_task": b,
                "from_module": task_modules.get(a, ""),
                "to_module": task_modules.get(b, ""),
                "kind": kind,
                "symbols": syms,
                "rationale": _clean_text(raw.get("rationale"), 240),
                "hard": False,
            }
        )
    if len(links) > MAX_LINKS:
        warnings.append(f"W_LINKS_TRIM: cross_links 超过 {MAX_LINKS} 条，已截断")
        links = links[:MAX_LINKS]

    # ---------------- arbitration ----------------
    raw_arb = plan.get("arbitration") if isinstance(plan.get("arbitration"), list) else []
    arbitration: List[Dict[str, Any]] = []
    seen_pairs: Set[Tuple[str, ...]] = set()
    for i, raw in enumerate(raw_arb):
        if not isinstance(raw, dict):
            warnings.append(f"W_ARB_SKIP: arbitration[{i}] 不是对象，已忽略")
            continue
        parts = raw.get("participants") if isinstance(raw.get("participants"), list) else []
        parts = [str(p).strip() for p in parts if str(p).strip()]
        if len(parts) < 2 or any(p not in prod_set for p in parts):
            errors.append(f"E_ARB_PARTICIPANTS: arbitration[{i}].participants 非法或引用未知任务: {parts}")
            continue
        key = tuple(sorted(set(parts)))
        if key in seen_pairs:
            continue
        seen_pairs.add(key)
        constraint = _clean_text(raw.get("constraint"), 400)
        if not constraint:
            errors.append(f"E_ARB_CONSTRAINT: arbitration[{i}] 缺少 constraint")
            continue
        arbitration.append(
            {
                "participants": list(parts),
                "module_ids": sorted({task_modules.get(p, "") for p in parts} - {""}),
                "constraint": constraint,
                "source": _clean_text(raw.get("source") or "system_interaction_matrix", 60),
            }
        )

    # ---------------- xintegr ----------------
    raw_x = plan.get("xintegr") if isinstance(plan.get("xintegr"), list) else []
    xintegr: List[Dict[str, Any]] = []
    seen_xids: Set[str] = set()
    for i, raw in enumerate(raw_x):
        if not isinstance(raw, dict):
            warnings.append(f"W_XINTEG_SKIP: xintegr[{i}] 不是对象，已忽略")
            continue
        triggers_raw = raw.get("trigger_task_ids") if isinstance(raw.get("trigger_task_ids"), list) else []
        triggers = sorted({str(t).strip() for t in triggers_raw if str(t).strip() and str(t).strip() in prod_set})
        bad_triggers = [str(t) for t in triggers_raw if str(t).strip() not in prod_set]
        if bad_triggers:
            warnings.append(f"W_XINTEG_TRIGGER: xintegr[{i}] 引用了非生产任务 {bad_triggers}，已忽略")
        nid = str(raw.get("node_id") or "").strip()
        if not nid:
            nid = f"{XINTEG_PREFIX}{'-'.join(sorted({task_modules.get(t, '') for t in triggers} - {''}))}"
        if not nid.startswith(XINTEG_PREFIX):
            nid = f"{XINTEG_PREFIX}{nid}"
        if nid in seen_xids:
            errors.append(f"E_XINTEG_DUP: XINTEG node_id 重复: {nid}")
            continue
        if not triggers:
            errors.append(f"E_XINTEG_TRIGGER: xintegr[{i}] ({nid}) 没有合法的 trigger_task_ids")
            continue
        seen_xids.add(nid)
        mods_derived = sorted({task_modules.get(t, "") for t in triggers} - {""})
        raw_mods = raw.get("module_ids") if isinstance(raw.get("module_ids"), list) else []
        raw_mods = sorted({str(m) for m in raw_mods if str(m) in mod_by_id})
        if raw_mods and raw_mods != mods_derived:
            warnings.append(f"W_XINTEG_MODULE: {nid} 的 module_ids 与触发任务所属模块不一致，已按触发任务重算")
        raw_syms = raw.get("symbols") if isinstance(raw.get("symbols"), list) else []
        syms = _validate_plan_symbol_list(
            raw_syms,
            allowed,
            owner_label=f"xintegr {nid}",
            err_code="E_XINTEG_SYMBOL_INVALID",
            warn_code="W_XINTEG_SYMBOL",
            errors=errors,
            warnings=warnings,
            limit=MAX_SYMBOLS + 2,
        )
        checks_raw = raw.get("checks") if isinstance(raw.get("checks"), list) else []
        checks = [c for c in (_clean_text(x, 360) for x in checks_raw) if c][:MAX_CHECKS]
        gdd_refs = sorted({mod_by_id[m]["gdd_ref"] for m in mods_derived if m in mod_by_id})
        xintegr.append(
            {
                "node_id": nid,
                "title": _clean_text(raw.get("title") or f"联调检查点 {nid}", 80),
                "module_ids": mods_derived,
                "trigger_task_ids": triggers,
                "gdd_refs": gdd_refs,
                "symbols": syms,
                "checks": checks,
                "rationale": _clean_text(raw.get("rationale"), 200),
            }
        )

    # ---------------- auto-supplement derived relations ----------------
    derived_links, derived_arb, derived_x, _ = _derive_relations(bundle, baseline_graph, modules, task_modules)
    auto_notes: List[str] = []
    for d_arb in derived_arb:
        key = tuple(sorted(set(d_arb["participants"])))
        if key not in seen_pairs:
            arbitration.append(d_arb)
            seen_pairs.add(key)
            auto_notes.append(f"交互裁决 {list(key)}")
    for d_link in derived_links:
        sig = (d_link["from_task"], d_link["to_task"], d_link["kind"])
        if sig in seen_link_sig:
            # Keep existing LLM link; union missing symbols where allowed.
            for existing in links:
                if (existing["from_task"], existing["to_task"], existing["kind"]) == sig:
                    for s in d_link.get("symbols", []):
                        if s not in existing["symbols"] and len(existing["symbols"]) < MAX_SYMBOLS:
                            existing["symbols"].append(s)
                    break
            continue
        if len(links) >= MAX_LINKS:
            warnings.append("W_LINKS_TRIM: 自动补充的 cross_links 超出上限，已截断")
            break
        entry = dict(d_link)
        entry["link_id"] = f"L-{len(links) + 1:03d}"
        while entry["link_id"] in seen_lids:
            entry["link_id"] = f"L-{int(entry['link_id'].split('-')[1]) + 1:03d}"
        seen_lids.add(entry["link_id"])
        links.append(entry)
        seen_link_sig.add(sig)
        auto_notes.append(f"关联 {sig[0]}->{sig[1]}")

    for d_x in derived_x:
        existing = next(
            (x for x in xintegr if set(x["module_ids"]) == set(d_x["module_ids"])),
            None,
        )
        if existing is None:
            if len(xintegr) >= MAX_XINTEG:
                warnings.append(f"W_XINTEG_TRIM: 自动补充的 {d_x['node_id']} 超出上限 {MAX_XINTEG}，已跳过")
                continue
            item_x = dict(d_x)
            base_xid = str(item_x["node_id"])
            xid = base_xid
            suffix = 2
            while xid in seen_xids:
                xid = f"{base_xid}-{suffix}"
                suffix += 1
            item_x["node_id"] = xid
            seen_xids.add(xid)
            xintegr.append(item_x)
            auto_notes.append(f"XINTEG {xid}")
            continue
        # Merge: triggers must cover derived triggers; checks/symbols union.
        merged_triggers = sorted(set(existing["trigger_task_ids"]) | set(d_x["trigger_task_ids"]))
        if merged_triggers != existing["trigger_task_ids"]:
            existing["trigger_task_ids"] = merged_triggers
            existing["module_ids"] = sorted(
                {task_modules.get(t, "") for t in merged_triggers} - {""}
            )
            existing["gdd_refs"] = sorted(
                {mod_by_id[m]["gdd_ref"] for m in existing["module_ids"] if m in mod_by_id}
            )
            auto_notes.append(f"XINTEG {existing['node_id']} 触发任务补全")
        for c in d_x.get("checks", []):
            if c not in existing["checks"] and len(existing["checks"]) < MAX_CHECKS:
                existing["checks"].append(c)
        for s in d_x.get("symbols", []):
            if s not in existing["symbols"]:
                existing["symbols"].append(s)

    if auto_notes:
        warnings.append("W_AUTO_RELATIONS: 校验器自动补齐了缺失的跨模块关系: " + "；".join(auto_notes[:12]))

    # ---------------- risks / strategy ----------------
    raw_risks = plan.get("risks") if isinstance(plan.get("risks"), list) else []
    risks: List[Dict[str, str]] = []
    for raw in raw_risks[:6]:
        if isinstance(raw, dict):
            summary = _clean_text(raw.get("summary") or raw.get("risk"), 160)
            mitigation = _clean_text(raw.get("mitigation") or raw.get("solution"), 200)
            if summary:
                risks.append({"summary": summary, "mitigation": mitigation})
        elif isinstance(raw, str) and raw.strip():
            risks.append({"summary": _clean_text(raw, 160), "mitigation": ""})

    normalized: Dict[str, Any] = {
        "schema_version": ARCH_SCHEMA_VERSION,
        "source": source,
        "fallback_reason": None,
        "lead_pillars": list(getattr(getattr(bundle, "manifest", None), "lead_pillars", []) or []),
        "strategy_summary": _clean_text(plan.get("strategy_summary"), 600),
        "modules": modules,
        "tasks": tasks,
        "cross_links": links,
        "arbitration": arbitration,
        "xintegr": xintegr,
        "risks": risks,
    }
    # R-02：pilot_profile 走与 modules/tasks 同样的校验/修复通道。LLM 未声明时自动推导
    # （warning，不算错误）；声明了但引用不存在/不是依赖闭包/预算不足/弱化退出标准 → errors，
    # 触发既有修复轮或确定性回退。确定性基线总是自带合法 profile。
    pilot_raw = plan.get("pilot_profile") if isinstance(plan, dict) else None
    pilot_normalized, pilot_errors, pilot_warnings = validate_pilot_profile(
        pilot_raw, normalized, baseline_graph
    )
    errors.extend(pilot_errors)
    warnings.extend(pilot_warnings)
    normalized["pilot_profile"] = pilot_normalized
    return normalized, errors, warnings


def llm_quality_errors(normalized: Dict[str, Any], context: Dict[str, Any]) -> List[str]:
    """Extra quality gates applied only to LLM-produced plans (deterministic baseline is exempt)."""
    errs: List[str] = []
    modules = normalized.get("modules", [])
    tasks = normalized.get("tasks", [])
    min_modules = min_modules_for(context)
    if len(modules) < min_modules:
        errs.append(
            f"E_TOO_COARSE: 仅 {len(modules)} 个模块，粒度不足；至少需要 {min_modules} 个模块"
            f"（GDD 数 {context.get('counts', {}).get('gdd_count')}，需在每个 GDD 内继续拆分子模块）"
        )
    coarse = [
        f"{m['module_id']}({len(m['task_ids'])} tasks)"
        for m in modules
        if len(m["task_ids"]) > 6
    ]
    if coarse:
        errs.append(f"E_MODULE_TOO_LARGE: 以下模块任务过多（>6），请拆分为内聚子模块: {', '.join(coarse)}")
    gdd_counts: Dict[str, int] = {}
    for m in modules:
        gdd_counts[m["gdd_ref"]] = gdd_counts.get(m["gdd_ref"], 0) + 1
    for gdd in context.get("gdds", []):
        gid = gdd["gdd_id"]
        n_tasks = sum(1 for t in tasks if t.get("gdd_ref") == gid)
        if n_tasks >= 3 and gdd_counts.get(gid, 0) < 2:
            errs.append(
                f"E_GDD_NOT_SPLIT: {gid} 有 {n_tasks} 个任务但只对应 1 个模块；请按职责/流程继续拆分（每个任务 >=3 的 GDD 至少 2 个子模块）"
            )
    # soft cross-module relations must exist when the project has multiple GDDs
    cross = [l for l in normalized.get("cross_links", []) if l.get("from_module") and l.get("from_module") != l.get("to_module")]
    if len(context.get("gdds", [])) >= 2 and not cross:
        errs.append("E_NO_CROSS_LINKS: 未识别到任何跨模块软关联（cross_links），请补充跨模块契约/裁决关系")
    if len(context.get("gdds", [])) >= 2 and not normalized.get("xintegr"):
        errs.append("E_NO_XINTEG: 未给出任何跨模块联调检查点（xintegr）")
    return errs


# ---------------------------------------------------------------------------
# public planning entry point
# ---------------------------------------------------------------------------


@dataclass
class ArchitecturePlanResult:
    plan: Dict[str, Any]
    meta: Dict[str, Any] = field(default_factory=dict)

    @property
    def source(self) -> str:
        return str(self.meta.get("source") or self.plan.get("source") or "")

    def to_file_payload(self) -> Dict[str, Any]:
        return {
            "schema_version": "arch-plan-file/v1",
            "plan": self.plan,
            "meta": self.meta,
        }


def normalize_arch_config(config: Any) -> Dict[str, Any]:
    """Accept a dict / None and merge with provider-aware defaults (unknown keys ignored).

    Magpie keeps its local gateway defaults (``auto/glm-5.4`` / 3425 / ``MAGPIE_API_KEY``).
    For any other HTTP provider missing model/base/key_env we never leak those Magpie
    defaults: the model stays empty (caller raises a clear config error) and base/env
    resolve from the selected provider.
    """
    cfg = dict(DEFAULT_ARCHITECT_CONFIG)
    src = config if isinstance(config, dict) else getattr(config, "raw", None) or {}
    block = None
    if isinstance(src, dict):
        block = src.get("dag_architect") or src.get("dag_architect_config")
    if not isinstance(block, dict):
        # 已归一化的扁平配置（engine 传 planner_cfg=dict(cfg)）直接当 block
        block = src if isinstance(src, dict) and "mode" in src else {}
    block = dict(block) if isinstance(block, dict) else {}
    for key in DEFAULT_ARCHITECT_CONFIG:
        if key in block and block[key] is not None:
            cfg[key] = block[key]
    cfg["reasoning_effort"] = normalize_reasoning_effort(cfg.get("reasoning_effort"))
    if "api_key" in block and isinstance(block["api_key"], str) and block["api_key"].strip():
        cfg["api_key"] = block["api_key"].strip()
    cfg["mode"] = str(cfg.get("mode") or ("api" if cfg.get("enabled") else "off")).lower()
    cfg["enabled"] = bool(cfg.get("enabled")) and cfg["mode"] in ("api", "llm", "cli", "mock")
    adapter = "cli" if cfg["mode"] == "cli" else ("mock" if cfg["mode"] == "mock" else "api")
    raw_provider = str(cfg.get("provider") or "magpie").strip().lower()
    provider = raw_provider if adapter in ("cli", "mock") else normalize_http_provider(raw_provider)
    cfg["provider"] = provider
    block_model = str(block.get("model") or "").strip() if "model" in block else ""
    if block_model:
        cfg["model"] = block_model
    else:
        cfg["model"] = DEFAULT_ARCHITECT_CONFIG["model"] if provider == "magpie" else ""
    if "api_base" not in block or block.get("api_base") is None:
        cfg["api_base"] = "" if adapter in ("cli", "mock") else default_api_base_for_provider(provider)
    else:
        cfg["api_base"] = str(block.get("api_base") or "").strip()
    if "api_key_env" not in block or not str(block.get("api_key_env") or "").strip():
        cfg["api_key_env"] = default_api_key_env_for_provider(provider)
    else:
        cfg["api_key_env"] = str(block.get("api_key_env") or "").strip()
    return cfg


def _build_client(cfg: Dict[str, Any]):
    from se_llm import HttpLlmClient

    raw_provider = str(cfg.get("provider") or "magpie").strip().lower()
    provider = normalize_http_provider(raw_provider) if raw_provider else "magpie"
    model = str(cfg.get("model") or "").strip()
    if not model:
        if provider == "magpie":
            model = DEFAULT_ARCHITECT_CONFIG["model"]
        else:
            raise OrchestratorError(
                "ERR_CONFIG_INVALID",
                f"DAG 架构师配置错误：provider={provider} 未指定 model，拒绝兜底自动套用默认模型。",
                {"provider": provider, "model": "", "reason": "missing_model"},
            )
    api_key_env = str(cfg.get("api_key_env") or "").strip() or default_api_key_env_for_provider(provider)
    direct_key = str(cfg.get("api_key") or "").strip()
    effort = normalize_reasoning_effort(cfg.get("reasoning_effort"))
    if not effort and normalize_model_bare_name(model).startswith("glm"):
        effort = "low"
    return HttpLlmClient(
        provider=provider,
        model=model,
        api_base=str(cfg.get("api_base") or "").strip() or None,
        api_key_env=api_key_env,
        api_key=direct_key or os.environ.get(api_key_env) or None,
        max_retries=0,
        reasoning_effort=effort or None,
    )


def build_architecture_directive(plan: Dict[str, Any], group_task_ids: Sequence[str]) -> Dict[str, Any]:
    """Slice the plan down to the directive an E1 group should receive (no other group's noise)."""
    tids = set(group_task_ids)
    modules = {m["module_id"]: m for m in plan.get("modules", [])}
    tasks = [t for t in plan.get("tasks", []) if t["task_id"] in tids]
    mod_ids = sorted({t["module_id"] for t in tasks})
    links = [
        l
        for l in plan.get("cross_links", [])
        if l.get("from_task") in tids or l.get("to_task") in tids
    ]
    xintegr = []
    for x in plan.get("xintegr", []):
        touched = [tid for tid in x.get("trigger_task_ids", []) if tid in tids]
        if touched:
            entry = dict(x)
            entry["task_ids_in_group"] = touched
            xintegr.append(entry)
    arbitration = [
        a
        for a in plan.get("arbitration", [])
        if any(p in tids for p in a.get("participants", []))
    ]
    return {
        "schema_version": DIRECTIVE_SCHEMA_VERSION,
        "module_ids": mod_ids,
        "modules": [modules[m] for m in mod_ids if m in modules],
        "tasks": tasks,
        "cross_module_links": links,
        "xintegr_targets": xintegr,
        "arbitration": arbitration,
        "strategy_summary": plan.get("strategy_summary", ""),
        "lead_guardrails": [
            "substeps 是执行层的微步骤建议与验收重点，不改变任务 ID、写域或验收标准",
            "cross_links/arbitration 是软关联，不发生新的 E1 派发；XINTEG 由编排层按触发任务完成情况登记",
            "仅当执行层支持 arch-directive/v1 时才消费本指令；旧执行层可忽略本字段",
        ],
    }


def _llm_quality_meta(meta: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "mode": meta.get("mode"),
        "source": meta.get("source"),
        "model": meta.get("model"),
        "provider": meta.get("provider"),
        "attempts": meta.get("attempts", 0),
        "repaired": bool(meta.get("repaired", False)),
        "fallback_reason": meta.get("fallback_reason"),
        "errors": meta.get("errors", []),
        "warnings": meta.get("warnings", []),
    }


def plan_architecture(
    bundle: HandoffBundle,
    baseline_graph: Dict[str, TaskRecord],
    *,
    config: Any = None,
    client: Any = None,
    is_mock: bool = False,
    force_deterministic: bool = False,
) -> ArchitecturePlanResult:
    """Plan the architecture.

    In offline modes (``off`` / ``deterministic`` / ``mock``) returns the
    deterministic plan. In live ``api`` mode, silent fallback to the
    deterministic baseline is disabled by default (``fallback="error"``):
    raises ``OrchestratorError("ERR_ARCH_PLAN_FAILED", ...)`` unless the
    caller explicitly sets ``config={"fallback": "deterministic"}``.
    """
    started = time.monotonic()
    cfg = normalize_arch_config(config)
    mode = str(cfg["mode"])
    fallback_policy = str(cfg.get("fallback") or "error").strip().lower()
    client_was_injected = client is not None
    context = build_arch_context(bundle, baseline_graph)
    meta: Dict[str, Any] = {
        "schema_version": "arch-meta/v1",
        "mode": mode,
        "source": "deterministic",
        "model": None,
        "provider": None,
        "attempts": 0,
        "repaired": False,
        "fallback_reason": None,
        "errors": [],
        "warnings": [],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "cost": 0.0, "calls": 0},
        "latency_ms": 0,
        "created_at": _now_iso(),
    }

    def det(reason: Optional[str] = None, *, source: str = "deterministic") -> ArchitecturePlanResult:
        plan = deterministic_plan(bundle, baseline_graph)
        normalized, errors, warnings = validate_and_normalize(plan, bundle, baseline_graph, source=source)
        if errors:  # pragma: no cover - deterministic baseline must always validate
            raise OrchestratorError("ERR_ARCH_PLANNER", "确定性架构基线校验失败: " + "; ".join(errors))
        normalized["source"] = source
        normalized["fallback_reason"] = reason
        meta["source"] = source
        if reason:
            meta["fallback_reason"] = reason
        meta["warnings"] = list(dict.fromkeys(meta.get("warnings", []) + warnings))
        meta["plan_hash"] = stable_json_sha256(normalized)
        meta["latency_ms"] = int((time.monotonic() - started) * 1000)
        return ArchitecturePlanResult(plan=normalized, meta=meta)

    def fail_or_det(reason: str, *, err_list: Optional[List[str]] = None) -> ArchitecturePlanResult:
        clean_reason = _clean_text(reason, 500)
        if fallback_policy == "deterministic":
            return det(clean_reason, source="deterministic_fallback")
        meta["fallback_disabled"] = True
        meta["fallback_reason"] = clean_reason
        meta["latency_ms"] = int((time.monotonic() - started) * 1000)
        raise OrchestratorError(
            "ERR_ARCH_PLAN_FAILED",
            f"DAG 架构师建图失败（已禁用静默机械回退）：{clean_reason}",
            {
                "fallback_disabled": True,
                "errors": list(err_list if err_list is not None else meta.get("errors", [])),
                "model": meta.get("model"),
                "provider": meta.get("provider"),
                "attempts": meta.get("attempts", 0),
            },
        )

    llm_wanted = (
        bool(cfg.get("enabled"))
        and (mode in ("api", "llm", "cli", "mock"))
        and not force_deterministic
    )
    if not llm_wanted:
        if is_mock and mode == "off":
            meta["fallback_reason"] = None
        return det(None if mode == "deterministic" else "llm_disabled")

    if is_mock or mode == "mock":
        meta["fallback_reason"] = "mock_mode"
        return det("mock_mode", source="deterministic")

    if mode in ("api", "llm") and not str(cfg.get("model") or "").strip():
        provider = normalize_http_provider(cfg.get("provider") or "magpie")
        raise OrchestratorError(
            "ERR_CONFIG_INVALID",
            (
                f"DAG 架构师配置错误：provider={provider} 未指定 model，"
                "拒绝兜底自动套用 gpt-4o-mini / auto/glm-5.4 等默认模型。"
            ),
            {"provider": provider, "model": "", "reason": "missing_model"},
        )

    meta["model"] = str(cfg.get("model") or "")
    meta["provider"] = str(cfg.get("provider") or "")
    total_prompt = 0
    total_completion = 0
    total_cost = 0.0
    calls = 0
    errors: List[str] = []
    warnings_acc: List[str] = []
    max_repair = max(0, int(cfg.get("max_repair_rounds", 2)))
    max_attempts = max(1, int(cfg.get("max_attempts", 1)))
    try:
        if client is None:
            if mode == "cli":
                from .architect_registry import CliArchitectClient

                client = CliArchitectClient(cfg)
            else:
                from se_llm.http_client import is_loopback_url, resolve_provider_api_key

                provider_lc = str(cfg.get("provider") or "").strip().lower()
                api_base_str = str(cfg.get("api_base") or "").strip()
                direct_key = str(cfg.get("api_key") or "").strip()
                key_env = (
                    str(cfg.get("api_key_env") or "").strip()
                    or default_api_key_env_for_provider(provider_lc or "magpie")
                )
                is_local_no_key = provider_lc in ("magpie", "ollama", "lmstudio") or (
                    provider_lc == "compatible"
                    and bool(api_base_str)
                    and is_loopback_url(api_base_str)
                )
                resolved_key = resolve_provider_api_key(
                    provider_lc or "magpie",
                    api_key=direct_key,
                    api_key_env=key_env,
                    api_base=(api_base_str if provider_lc in ("magpie", "ollama", "lmstudio", "compatible") else ""),
                )
                if not resolved_key and not is_local_no_key:
                    raise OrchestratorError("ERR_ARCH_LLM", f"缺少 API Key 环境变量 {cfg.get('api_key_env')}")
                client = _build_client(cfg)
    except Exception as exc:
        meta["errors"] = [f"E_CLIENT: {exc}"]
        return fail_or_det(f"llm_unavailable: {exc}", err_list=meta["errors"])

    from se_llm.http_client import ModelJsonError, is_truncated_finish_reason
    from se_contracts.level2_qa import _redact_l2_qa_text

    previous_plan: Optional[Dict[str, Any]] = None
    last_errors: List[str] = []
    raw_max_tokens = cfg.get("max_tokens")
    try:
        parsed_max_tokens = int(raw_max_tokens) if raw_max_tokens is not None else 6144
    except (TypeError, ValueError):
        parsed_max_tokens = 6144
    # None / 0 / negative means "unset" -> use the safe default, never 512.
    current_max_tokens = 6144 if parsed_max_tokens <= 0 else max(512, parsed_max_tokens)
    fallback_model = str(cfg.get("fallback_model") or "").strip()
    fallback_switched = False
    pool_retries_used = 0
    for round_idx in range(max_repair + 1):
        sys_prompt, user_prompt = build_arch_prompts(context, previous_plan=previous_plan, errors=last_errors)
        raw: Any = None
        round_exc: Optional[str] = None
        parse_failed = False
        for attempt in range(max_attempts):
            meta["attempts"] = int(meta.get("attempts", 0)) + 1
            try:
                raw, pt, ct, cost = client.call_json(
                    sys_prompt,
                    user_prompt,
                    timeout_sec=float(cfg.get("timeout_sec", 120.0)),
                    temperature=float(cfg.get("temperature", 0.2)),
                    max_tokens=current_max_tokens,
                    max_attempts=1,
                    stream=bool(cfg.get("stream", True)),
                )
                calls += 1
                total_prompt += int(pt or 0)
                total_completion += int(ct or 0)
                total_cost += float(cost or 0.0)
                round_exc = None
                break
            except (ModelJsonError, json.JSONDecodeError) as exc:
                content = _redact_l2_qa_text(exc.doc if isinstance(exc, json.JSONDecodeError) else exc.content)
                finish_reason = getattr(exc, "finish_reason", None)
                meta.update(content_head=content[:180], finish_reason=finish_reason)
                parse_failed = True
                previous_plan = {"invalid_json_excerpt": content[:4000]}
                if is_truncated_finish_reason(finish_reason):
                    next_tokens = min(32768, max(current_max_tokens * 2, 32768))
                    if next_tokens > current_max_tokens:
                        warnings_acc.append(
                            f"W_ARCH_MAX_TOKENS_BUMP: 检测到 finish_reason={finish_reason}，"
                            f"下轮 max_tokens 由 {current_max_tokens} 提升至 {next_tokens}"
                        )
                        current_max_tokens = next_tokens
                    last_errors = [
                        f"E_TRUNCATED: 上轮输出达到 max_tokens 上限被截断（finish_reason={finish_reason}）。"
                        "请显著精简文案（每条 substeps/acceptance_focus <= 30 字、rationale <= 30 字，"
                        "输出紧凑无缩进 JSON），结合原始上下文重写完整架构 JSON。"
                    ]
                else:
                    last_errors = ["E_JSON: 上轮 JSON 无法解析，请结合原始上下文重写完整架构 JSON。"]
                errors.extend(last_errors)
                calls += 1
                break
            except Exception as exc:
                round_exc = f"{type(exc).__name__}: {exc}"
                raw = None
                if (
                    not fallback_switched
                    and mode != "cli"
                    and fallback_model
                    and fallback_model != str(meta.get("model") or "")
                ):
                    fallback_switched = True
                    fallback_cfg = {**cfg, "model": fallback_model}
                    try:
                        fallback_client = _build_client(fallback_cfg)
                        meta["attempts"] = int(meta.get("attempts", 0)) + 1
                        raw, pt, ct, cost = fallback_client.call_json(
                            sys_prompt,
                            user_prompt,
                            timeout_sec=float(cfg.get("timeout_sec", 120.0)),
                            temperature=float(cfg.get("temperature", 0.2)),
                            max_tokens=current_max_tokens,
                            max_attempts=1,
                            stream=bool(cfg.get("stream", True)),
                        )
                        client = fallback_client
                        meta["model"] = fallback_model
                        meta["fallback_model_used"] = fallback_model
                        warnings_acc.append(
                            f"W_ARCH_FALLBACK_MODEL: 主模型 {cfg.get('model')} 调用失败（{round_exc}），"
                            f"已切换备用架构模型 {fallback_model}"
                        )
                        calls += 1
                        total_prompt += int(pt or 0)
                        total_completion += int(ct or 0)
                        total_cost += float(cost or 0.0)
                        round_exc = None
                        break
                    except (ModelJsonError, json.JSONDecodeError) as fb_exc:
                        content = _redact_l2_qa_text(
                            fb_exc.doc if isinstance(fb_exc, json.JSONDecodeError) else fb_exc.content
                        )
                        finish_reason = getattr(fb_exc, "finish_reason", None)
                        meta["model"] = fallback_model
                        meta["fallback_model_used"] = fallback_model
                        meta.update(content_head=content[:180], finish_reason=finish_reason)
                        client = fallback_client
                        parse_failed = True
                        previous_plan = {"invalid_json_excerpt": content[:4000]}
                        last_errors = ["E_JSON: 备用模型 JSON 无法解析，请结合原始上下文重写完整架构 JSON。"]
                        errors.extend(last_errors)
                        calls += 1
                        break
                    except Exception as fb_exc:
                        round_exc = f"{round_exc}; fallback({fallback_model}): {type(fb_exc).__name__}: {fb_exc}"
                        raw = None
                if (
                    round_exc is not None
                    and not client_was_injected
                    and fallback_policy != "deterministic"
                    and mode == "api"
                    and pool_retries_used < 2
                ):
                    pool_path = _find_model_pool_path()
                    if pool_path is not None:
                        try:
                            from model_library import ModelPoolStore

                            pool_store = ModelPoolStore(pool_path, auto_discover=False)
                        except Exception as pool_exc:
                            warnings_acc.append(f"W_ARCH_POOL_LOAD_FAIL: {type(pool_exc).__name__}: {pool_exc}")
                            pool_store = None
                        while pool_store is not None and pool_retries_used < 2 and round_exc is not None:
                            pool_retries_used += 1
                            try:
                                fo = pool_store.failover_failed_model(
                                    failed_model=str(meta.get("model") or ""),
                                    role_key="orch::ROLE_DAG_ARCHITECT",
                                    error_message=round_exc,
                                    verify_probe=True,
                                )
                            except Exception as fo_exc:
                                warnings_acc.append(f"W_ARCH_POOL_FAILOVER_ERR: {type(fo_exc).__name__}: {fo_exc}")
                                break
                            if not fo.get("switched") or not fo.get("new_model"):
                                break
                            new_model_id = str(fo.get("new_model_id") or "")
                            new_entry = next(
                                (m for m in getattr(pool_store, "models", []) if str(m.get("id") or "") == new_model_id),
                                {},
                            )
                            retry_cfg = {
                                **cfg,
                                "model": str(fo["new_model"]),
                                "provider": str(fo.get("new_provider") or new_entry.get("provider") or cfg.get("provider") or ""),
                            }
                            if new_entry.get("api_base"):
                                retry_cfg["api_base"] = str(new_entry["api_base"])
                            if new_entry.get("api_key_env"):
                                retry_cfg["api_key_env"] = str(new_entry["api_key_env"])
                            if new_entry.get("api_key"):
                                retry_cfg["api_key"] = str(new_entry["api_key"])
                            try:
                                retry_client = _build_client(retry_cfg)
                                meta["attempts"] = int(meta.get("attempts", 0)) + 1
                                meta["model"] = str(retry_cfg["model"])
                                meta["provider"] = str(retry_cfg["provider"])
                                raw, pt, ct, cost = retry_client.call_json(
                                    sys_prompt,
                                    user_prompt,
                                    timeout_sec=float(cfg.get("timeout_sec", 120.0)),
                                    temperature=float(cfg.get("temperature", 0.2)),
                                    max_tokens=current_max_tokens,
                                    max_attempts=1,
                                    stream=bool(cfg.get("stream", True)),
                                )
                                client = retry_client
                                warnings_acc.append(
                                    f"W_ARCH_POOL_FAILOVER: 已通过模型池第 {pool_retries_used} 次切至 {retry_cfg['model']}"
                                )
                                calls += 1
                                total_prompt += int(pt or 0)
                                total_completion += int(ct or 0)
                                total_cost += float(cost or 0.0)
                                round_exc = None
                                break
                            except (ModelJsonError, json.JSONDecodeError) as fo_json_exc:
                                content = _redact_l2_qa_text(
                                    fo_json_exc.doc if isinstance(fo_json_exc, json.JSONDecodeError) else fo_json_exc.content
                                )
                                finish_reason = getattr(fo_json_exc, "finish_reason", None)
                                meta.update(content_head=content[:180], finish_reason=finish_reason)
                                client = retry_client
                                parse_failed = True
                                previous_plan = {"invalid_json_excerpt": content[:4000]}
                                last_errors = ["E_JSON: 模型池切换后 JSON 无法解析，请结合原始上下文重写完整架构 JSON。"]
                                errors.extend(last_errors)
                                calls += 1
                                round_exc = None
                                break
                            except Exception as fo_call_exc:
                                round_exc = f"{round_exc}; pool_failover({retry_cfg['model']}): {type(fo_call_exc).__name__}: {fo_call_exc}"
                                raw = None
                        if round_exc is None:
                            break
        if parse_failed:
            continue
        if round_exc is not None or raw is None:
            last_errors = [f"E_LLM_CALL: 第 {round_idx + 1} 轮模型调用失败: {round_exc or '空响应'}"]
            errors.extend(last_errors)
            # A transport/HTTP/timeout failure is not something a repair prompt can fix.
            # Retrying it as "repair rounds" would only multiply the wait (e.g. 3 x 240s
            # against a dead gateway), so fail over to the deterministic baseline now.
            # (Within a single round, `max_attempts` still controls retries.)
            break
        if (
            round_idx > 0
            and isinstance(raw, dict)
            and "pilot_profile" in raw
            and any(str(e).startswith("E_PILOT_") for e in last_errors)
        ):
            # A declared pilot slice that failed structural validation must not trap
            # repair rounds in repeated invalid task/module references.  Drop only that
            # derived R-02 view; validate_and_normalize then derives the deterministic
            # closed slice from the repaired module/task plan.
            raw = {k: v for k, v in raw.items() if k != "pilot_profile"}
            warnings_acc.append("W_PILOT_REPAIR_DERIVED: 无效的 pilot_profile 未沿用，改由确定性闭包推导")
        normalized, errs, warns = validate_and_normalize(raw, bundle, baseline_graph, source="llm")
        if not errs:
            errs = llm_quality_errors(normalized, context)
        warnings_acc.extend(warns)
        if not errs:
            source = "llm" if round_idx == 0 else "llm_repaired"
            normalized["source"] = source
            normalized["fallback_reason"] = None
            meta.update(
                {
                    "source": source,
                    "repaired": round_idx > 0,
                    "errors": errors,
                    "warnings": list(dict.fromkeys(warnings_acc)),
                    "usage": {
                        "prompt_tokens": total_prompt,
                        "completion_tokens": total_completion,
                        "cost": round(total_cost, 6),
                        "calls": calls,
                    },
                    "latency_ms": int((time.monotonic() - started) * 1000),
                    "plan_hash": stable_json_sha256(normalized),
                    "created_at": _now_iso(),
                }
            )
            return ArchitecturePlanResult(plan=normalized, meta=meta)
        last_errors = errs
        errors.extend([f"round{round_idx + 1}: {e}" for e in errs])
        previous_plan = raw if isinstance(raw, dict) else None

    meta["usage"] = {
        "prompt_tokens": total_prompt,
        "completion_tokens": total_completion,
        "cost": round(total_cost, 6),
        "calls": calls,
    }
    meta["errors"] = errors[:20]
    meta["warnings"] = list(dict.fromkeys(warnings_acc))
    if last_errors:
        prefix = "llm_call_failed: " if all(e.startswith("E_LLM_CALL") for e in last_errors) else "llm_validation_failed: "
        reason = prefix + "; ".join(last_errors[:6])
    else:
        reason = "llm_failed"
    return fail_or_det(reason, err_list=errors)


# ---------------------------------------------------------------------------
# persistence
# ---------------------------------------------------------------------------


def save_architecture(path: Path, result: ArchitecturePlanResult) -> None:
    from se_contracts.state_owner import atomic_write_text

    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(result.to_file_payload(), ensure_ascii=False, indent=2))


def load_architecture(path: Path) -> Optional[Dict[str, Any]]:
    """Return {'plan':..., 'meta':...} or None when missing/invalid."""
    try:
        if not Path(path).exists():
            return None
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        plan = data.get("plan")
        if not isinstance(plan, dict) or not isinstance(plan.get("modules"), list):
            return None
        return {"plan": plan, "meta": data.get("meta") or {}, "schema_version": data.get("schema_version")}
    except Exception:
        return None


def architecture_hash(plan: Dict[str, Any]) -> str:
    return stable_json_sha256(plan)
