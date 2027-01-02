from __future__ import annotations

import hashlib
import inspect
import json
import re
import uuid
import copy
from collections import defaultdict, deque
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.config import Settings
from app.db import Database, utc_now_iso
from app.errors import WorkbenchError
from app.events import EventBus
from app.models.engine import BuildVerifyResult
from app.models.l1 import FrozenPlanBundle, HighlightAnchor, L1ApplyRevisionRequest, L1State, RequirementItem, SkeletonModule
from app.models.l2 import (
    AcceptanceScenario,
    AdjudicationCase,
    AdjudicationOption,
    AdjudicationTrigger,
    AudioAssetContractItem,
    ControlledRevisionOrder,
    ExportedInterface,
    L2AdjudicationDecideRequest,
    L2ControlRequest,
    L2GateEngineRequest,
    L2GatePlanRequest,
    L2OpenAdjudicationRequest,
    L2SliceInspectRequest,
    L2State,
    ReuseLedgerItem,
    MicroTweakOrder,
    RevisionRecord,
    ScopeGuardDecision,
    SituationSnapshot,
    SliceInspectRecord,
    TaskGraphEdge,
    TaskGraphNode,
    TaskSpec,
    TimeScheduleSummary,
    WaveTaskPackage,
)
from app.models.l3 import L3State, MergeAndVerifyReceipt
from app.services.audio_contract import (
    audio_kind_for_id,
    build_audio_contract,
)
from app.services.governance import (
    authorize_budget,
    available_adjudication_options,
    budget_context,
    compute_impact_preview,
    compute_plan_fingerprint,
    ensure_budget_ledger,
    eligible_adjudication_cut_ids,
    init_budget_ledger,
    is_authoritative_merged_receipt,
    is_technical_adjudication,
    project_open_adjudication_options,
    project_budget_blocked,
    resolve_superseded_technical_adjudications,
    sync_budget_ledger,
)
from app.services.l1_engine import _revision_structural_intent, compute_canonical_sha256
from app.services.locks import LockManager
from app.services.projects import ProjectService
from app.services.runtime_acceptance import (
    runtime_assertion_issue,
    runtime_scenario_has_invalid_expectation,
)
from app.services.task_context import build_task_minimal_context

PILOT_GATE_LOCKED_KINDS = frozenset({"feature_slice", "integration_check", "final_release"})
AUTO_SPLIT_THRESHOLD_MINUTES = 12.0
EXCLUDED_SNAPSHOT_FILES = frozenset({"manifest.json", "canonical_sha256.txt"})

OUT_OF_SCOPE_KEYWORDS = (
    "新增模块",
    "新模块",
    "重做玩法",
    "改成3d",
    "改成 3d",
    "换类型",
    "多人联机",
    "联机对战",
    "剧情重写",
    "重写剧情",
    "加新关卡",
    "新增关卡",
    "改胜负规则",
    "改核心机制",
    "颠覆",
    "重做架构",
    "换引擎",
    "加存档系统",
    "改成开放世界",
)

NEGATION_PREFIX_PATTERNS = (
    re.compile(r"反例为\s*[^；;。,.，]*"),
    re.compile(r"不需要存档[^；;。,.，]*"),
    re.compile(r"不需要\s*[^；;。,.，]*"),
    re.compile(r"无需\s*[^；;。,.，]*"),
    re.compile(r"禁止\s*[^；;。,.，]*"),
    re.compile(r"不得\s*[^；;。,.，]*"),
    re.compile(r"不能\s*[^；;。,.，]*"),
    re.compile(r"不要\s*[^；;。,.，]*"),
    re.compile(r"排除\s*[^；;。,.，]*"),
)

COMPARISON_RE = re.compile(
    r"([A-Za-z_\u4e00-\u9fa5][A-Za-z0-9_\u4e00-\u9fa5]{0,24})\s*(>=|<=|==|>|<|=)\s*(-?\d+(?:\.\d+)?)"
)

DISCIPLINE_KEYWORDS: dict[str, tuple[str, ...]] = {
    "art": (
        "配色", "颜色", "暖色", "冷色", "美术", "画风", "立绘", "图标", "精灵",
        "造型", "背景", "界面", "视觉", "svg", "线条", "亮度", "对比度", "色调", "外观", "主角",
    ),
    "audio": (
        "音效", "声音", "配乐", "音乐", "音量", "鼓点", "wav", "清脆", "低沉", "音频", "提示音",
    ),
    "narrative": (
        "文案", "台词", "对话", "文字", "幽默", "语气", "标题", "旁白", "提示语", "措辞", "字幕", "对白",
    ),
    "system": (
        "手感", "打击反馈", "速度", "数值", "难度", "判定", "冷却", "按键", "碰撞", "物理", "逻辑", "代码", "加速", "减速", "规则", "机制", "分数", "血量",
    ),
}


class _ScenarioListPayload(BaseModel):
    scenarios: list[AcceptanceScenario] = Field(default_factory=list)


class _ScopeGuardPayload(BaseModel):
    in_scope: bool
    reason: str
    target_disciplines: list[str] = Field(default_factory=list)
    est_rework_minutes: float = 1.5


class _PlanSliceProposal(BaseModel):
    node_id: str = ""
    title: str = ""
    kind: Literal["pilot_slice", "feature_slice"] = "feature_slice"
    module_ids: list[str] = Field(default_factory=list)
    req_ids: list[str] = Field(default_factory=list)
    highlight_anchor_id: str = ""
    depends_on: list[str] = Field(default_factory=list)
    base_minutes: float = 2.5
    rationale: str = ""


class _PlanDAGLLMOutput(BaseModel):
    slices: list[_PlanSliceProposal] = Field(default_factory=list)
    rationale: str = ""


class _AdjudicationOptionText(BaseModel):
    option_id: Literal["A_workaround", "B_revise_spec", "C_scope_tradeoff"]
    title: str = ""
    description: str = ""
    tradeoff_note: str = ""
    keeps: str = ""
    loses: str = ""


class _AdjudicationPlanLLMOutput(BaseModel):
    rationale: str = ""
    options: list[_AdjudicationOptionText] = Field(default_factory=list)
    cut_node_ids: list[str] = Field(default_factory=list)


class _UiCopyFinalizeLLMOutput(BaseModel):
    interaction_copy: list[dict[str, Any]] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# 0-Token Pure Helpers (exported for direct unit testing & reuse)
# ---------------------------------------------------------------------------


def compute_snapshot_canonical_sha256(snapshot_dir: Path) -> str:
    """Compute canonical SHA-256 over all managed files in snapshot_dir.

    Delegates directly to L1's canonical SHA-256 implementation so L1 freeze and
    L2 handshake share 100% identical deterministic digest calculation.
    """
    return compute_canonical_sha256(snapshot_dir)


def validate_dag_kahn(
    nodes: list[TaskGraphNode],
    edges: list[TaskGraphEdge],
) -> tuple[bool, list[str]]:
    """0-token DAG validator using Kahn topological sort.

    Explicitly checks duplicate node IDs FIRST so ID collisions are never
    misreported as dependency cycles (Chapter 7.2C #8).
    """
    errors: list[str] = []
    seen_ids: set[str] = set()
    dup_ids: list[str] = []
    for node in nodes:
        if node.node_id in seen_ids:
            if node.node_id not in dup_ids:
                dup_ids.append(node.node_id)
        else:
            seen_ids.add(node.node_id)

    if dup_ids:
        errors.append(f"检测到重复节点编号（非依赖环路）：{', '.join(dup_ids)}")
        return False, errors

    node_ids = seen_ids
    adj: dict[str, list[str]] = {nid: [] for nid in node_ids}
    in_degree: dict[str, int] = {nid: 0 for nid in node_ids}
    self_loops: list[str] = []
    unknown_edges: list[str] = []
    seen_edges: set[tuple[str, str]] = set()

    for edge in edges:
        if edge.source not in node_ids or edge.target not in node_ids:
            unknown_edges.append(f"{edge.source} -> {edge.target}")
            continue
        if edge.source == edge.target:
            self_loops.append(edge.source)
            continue
        pair = (edge.source, edge.target)
        if pair in seen_edges:
            continue
        seen_edges.add(pair)
        adj[edge.source].append(edge.target)
        in_degree[edge.target] += 1

    if unknown_edges:
        errors.append(f"检测到指向未知节点的依赖边：{', '.join(unknown_edges)}")
    if self_loops:
        errors.append(f"检测到真实依赖环路（自环）：{', '.join(sorted(set(self_loops)))}")

    queue: deque[str] = deque(sorted(nid for nid, deg in in_degree.items() if deg == 0))
    visited_count = 0
    while queue:
        cur = queue.popleft()
        visited_count += 1
        for nxt in adj[cur]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                queue.append(nxt)

    if visited_count < len(node_ids):
        cycle_nodes = sorted(nid for nid, deg in in_degree.items() if deg > 0)
        errors.append(f"检测到真实依赖环路：涉及节点 {', '.join(cycle_nodes)}")

    return len(errors) == 0, errors


def _node_parallel_duration(node: TaskGraphNode) -> float:
    if not node.tasks:
        return round(max(0.0, node.base_minutes), 2)
    ests = [max(0.05, t.est_minutes) for t in node.tasks]
    peak = max(ests)
    others = sum(ests) - peak
    # Parallel execution inside a slice adds modest coordination overhead per extra task.
    return round(peak + 0.15 * others, 2)


def _cpm_pass(
    active_ids: list[str],
    durations: dict[str, float],
    edges: list[TaskGraphEdge],
) -> tuple[dict[str, float], dict[str, float], dict[str, float], dict[str, float], float]:
    active_set = set(active_ids)
    succ: dict[str, list[str]] = {nid: [] for nid in active_ids}
    pred: dict[str, list[str]] = {nid: [] for nid in active_ids}
    in_deg: dict[str, int] = {nid: 0 for nid in active_ids}
    seen_edges: set[tuple[str, str]] = set()

    for edge in edges:
        if edge.source in active_set and edge.target in active_set and edge.source != edge.target:
            pair = (edge.source, edge.target)
            if pair in seen_edges:
                continue
            seen_edges.add(pair)
            succ[edge.source].append(edge.target)
            pred[edge.target].append(edge.source)
            in_deg[edge.target] += 1

    queue: deque[str] = deque(sorted(nid for nid, d in in_deg.items() if d == 0))
    topo: list[str] = []
    while queue:
        cur = queue.popleft()
        topo.append(cur)
        for nxt in succ[cur]:
            in_deg[nxt] -= 1
            if in_deg[nxt] == 0:
                queue.append(nxt)

    if len(topo) < len(active_ids):
        raise WorkbenchError(
            "L2_DAG_INVALID",
            meaning="CPM 排期计算发现任务图存在依赖环路。",
        )

    es: dict[str, float] = {}
    ee: dict[str, float] = {}
    for nid in topo:
        start = max((ee[p] for p in pred[nid]), default=0.0)
        es[nid] = round(start, 2)
        ee[nid] = round(start + durations[nid], 2)

    makespan = round(max(ee.values(), default=0.0), 2)
    ls: dict[str, float] = {}
    le: dict[str, float] = {}
    for nid in reversed(topo):
        end = min((ls[s] for s in succ[nid]), default=makespan)
        le[nid] = round(end, 2)
        ls[nid] = round(end - durations[nid], 2)

    return es, ee, ls, le, makespan


def _downstream_fanout(
    active_ids: list[str],
    edges: list[TaskGraphEdge],
) -> dict[str, int]:
    active_set = set(active_ids)
    succ: dict[str, list[str]] = {nid: [] for nid in active_ids}
    for edge in edges:
        if edge.source in active_set and edge.target in active_set and edge.source != edge.target:
            succ[edge.source].append(edge.target)
    fanout: dict[str, int] = {}
    for nid in active_ids:
        visited: set[str] = set()
        stack = list(succ[nid])
        while stack:
            cur = stack.pop()
            if cur in visited:
                continue
            visited.add(cur)
            stack.extend(succ[cur])
        fanout[nid] = len(visited)
    return fanout


def compute_cpm_schedule(
    nodes: list[TaskGraphNode],
    edges: list[TaskGraphEdge],
    *,
    time_budget_minutes: float,
    elapsed_minutes: float,
    slot_calibrations: dict[str, tuple[float, float]],
) -> TimeScheduleSummary:
    """Compute calibrated task durations and CPM schedule (Chapter 3.4).

    Updates node est_minutes, earliest_start, earliest_end, slack_minutes,
    is_critical, and priority_rank in place.
    """
    calibration_notes: list[str] = []
    used_slots: set[str] = set()

    for node in nodes:
        for task in node.tasks:
            lat_raw, rew_raw = slot_calibrations.get(task.slot, (1.0, 0.0))
            lat = max(0.3, min(5.0, float(lat_raw)))
            rew = max(0.0, min(3.0, float(rew_raw)))
            task.est_minutes = round(max(0.05, task.base_minutes * lat * (1.0 + rew)), 2)
            if task.slot != "deterministic" and (abs(lat - 1.0) > 1e-3 or abs(rew) > 1e-3):
                used_slots.add(task.slot)
        node.est_minutes = _node_parallel_duration(node)

    for slot in sorted(used_slots):
        lat_raw, rew_raw = slot_calibrations[slot]
        calibration_notes.append(
            f"槽位 {slot} 校准：延迟系数 {lat_raw:.2f}×，预期返工 +{rew_raw * 100:.0f}%"
        )

    active_nodes = [n for n in nodes if n.status != "cut"]
    active_ids = [n.node_id for n in active_nodes]
    active_durations = {n.node_id: n.est_minutes for n in active_nodes}

    es, ee, ls, _le, total_critical = _cpm_pass(active_ids, active_durations, edges)
    fanout = _downstream_fanout(active_ids, edges)

    # Reset cut nodes cleanly so stale schedule metadata doesn't leak.
    for node in nodes:
        if node.status == "cut":
            node.earliest_start = 0.0
            node.earliest_end = 0.0
            node.slack_minutes = 999.0
            node.is_critical = False
            node.priority_rank = 999

    for node in active_nodes:
        nid = node.node_id
        node.earliest_start = es[nid]
        node.earliest_end = ee[nid]
        node.slack_minutes = round(max(0.0, ls[nid] - es[nid]), 2)
        node.is_critical = node.slack_minutes <= 1e-4

    # Priority order: critical path first -> min slack -> max downstream fanout.
    ranked = sorted(
        active_nodes,
        key=lambda n: (not n.is_critical, n.slack_minutes, -fanout.get(n.node_id, 0), n.wave_index, n.node_id),
    )
    for idx, node in enumerate(ranked, start=1):
        node.priority_rank = idx

    critical_path_ids = [
        n.node_id
        for n in sorted(
            (n for n in active_nodes if n.is_critical),
            key=lambda n: (n.earliest_start, n.wave_index, n.node_id),
        )
    ]

    # Remaining CPM counts ONLY non-merged, non-cut nodes.
    remaining_nodes = [n for n in active_nodes if n.status != "merged"]
    if remaining_nodes:
        rem_ids = [n.node_id for n in remaining_nodes]
        rem_durations = {n.node_id: n.est_minutes for n in remaining_nodes}
        _res, _ree, _rls, _rle, remaining_critical = _cpm_pass(rem_ids, rem_durations, edges)
    else:
        remaining_critical = 0.0

    elapsed_clean = round(max(0.0, elapsed_minutes), 2)
    margin = round(time_budget_minutes - (elapsed_clean + remaining_critical), 2)
    over_budget = (elapsed_clean + remaining_critical) > time_budget_minutes

    return TimeScheduleSummary(
        time_budget_minutes=round(time_budget_minutes, 2),
        elapsed_minutes=elapsed_clean,
        estimated_total_minutes=round(total_critical, 2),
        estimated_remaining_minutes=round(remaining_critical, 2),
        budget_margin_minutes=margin,
        over_budget=over_budget,
        critical_path_node_ids=critical_path_ids,
        calibration_notes=calibration_notes,
    )


def _strip_negation_phrases(text: str) -> tuple[str, list[str]]:
    """Strip negation phrases so they are never misclassified as required positive assertions."""
    stripped_clauses: list[str] = []
    cleaned = text
    for pattern in NEGATION_PREFIX_PATTERNS:
        for match in pattern.findall(cleaned):
            clause = match.strip()
            if clause:
                stripped_clauses.append(clause)
        cleaned = pattern.sub(" ", cleaned)
    cleaned = re.sub(r"[；;]+", "；", cleaned).strip(" ；;，,。")
    return cleaned, stripped_clauses


def _check_numeric_bounds(assertions: list[str]) -> list[str]:
    issues: list[str] = []
    bounds: dict[str, list[tuple[str, float]]] = defaultdict(list)
    for text in assertions:
        for metric, op, num_str in COMPARISON_RE.findall(text):
            try:
                val = float(num_str)
            except ValueError:
                issues.append(f"数值比较表达式无法解析：{metric} {op} {num_str}")
                continue
            bounds[metric].append((op, val))

    for metric, items in bounds.items():
        low: tuple[float, bool] | None = None  # (val, inclusive)
        high: tuple[float, bool] | None = None
        for op, val in items:
            if op in (">=", ">"):
                inc = op == ">="
                if low is None or val > low[0] or (val == low[0] and not inc and low[1]):
                    low = (val, inc)
            elif op in ("<=", "<"):
                inc = op == "<="
                if high is None or val < high[0] or (val == high[0] and not inc and high[1]):
                    high = (val, inc)
            elif op in ("=", "=="):
                if low is None or val > low[0]:
                    low = (val, True)
                if high is None or val < high[0]:
                    high = (val, True)
        if low is not None and high is not None:
            if low[0] > high[0] or (low[0] == high[0] and (not low[1] or not high[1])):
                issues.append(
                    f"指标「{metric}」数值断言自相矛盾：下界 {low[0]} 与上界 {high[0]} 无交集"
                )
    return issues


def self_check_acceptance_scenarios(
    scenarios: list[AcceptanceScenario],
    req_texts: list[str],
) -> list[AcceptanceScenario]:
    """0-token acceptance scenario self-checker (Chapter 7.2C #9).

    - Forbids empty steps.
    - Supports numeric comparison operators (>, <, >=, <=, =, ==).
    - Supports negative event exclusions (forbidden_events).
    - Strips negation phrases ('反例为', '不需要存档', '无需', '禁止', etc.).
    - Detects self-contradictions and conflicts with forbidden requirement clauses.
    """
    req_forbidden_tokens: list[str] = []
    for raw_req in req_texts:
        _, negs = _strip_negation_phrases(raw_req)
        for neg in negs:
            core = re.sub(r"^(反例为|不需要存档|不需要|无需|禁止|不得|不能|不要|排除)\s*", "", neg).strip()
            if len(core) >= 2:
                req_forbidden_tokens.append(core)

    checked: list[AcceptanceScenario] = []
    for scenario in scenarios:
        notes: list[str] = list(scenario.self_check_notes)
        passed = True

        non_empty_steps = [s.strip() for s in scenario.steps if s and s.strip()]
        if not non_empty_steps:
            passed = False
            notes.append("阻断：操作步骤为空，禁止进入门禁 2 考卷。")

        positive_assertions: list[str] = []
        extracted_forbidden: list[str] = [e.strip() for e in scenario.forbidden_events if e and e.strip()]

        for raw in scenario.assertions:
            text = (raw or "").strip()
            if not text:
                passed = False
                notes.append("阻断：存在空断言条款。")
                continue
            cleaned, stripped = _strip_negation_phrases(text)
            if stripped:
                notes.append(f"已剥离否定表述（不计入正向必测）：{' / '.join(stripped)}")
                for s in stripped:
                    if s not in extracted_forbidden:
                        extracted_forbidden.append(s)
            if cleaned:
                positive_assertions.append(cleaned)

        if not positive_assertions and not extracted_forbidden:
            passed = False
            notes.append("阻断：缺少有效的正向断言或负向事件排除条件。")

        # Numeric comparison validation & contradiction detection.
        numeric_issues = _check_numeric_bounds(positive_assertions)
        for issue in numeric_issues:
            passed = False
            notes.append(f"阻断：{issue}")

        # Validate operator completeness (e.g., dangling ">=" with no RHS number).
        for assertion in positive_assertions:
            if re.search(r"(>=|<=|>|<)\s*$", assertion):
                passed = False
                notes.append(f"阻断：比较运算符缺少右侧数值：{assertion}")

        # Runtime assertions are executed by the browser comparator against
        # literal JSON values.  A symbolic constant name in ``expected`` is a
        # contract defect, not a candidate failure; reject it before freezing.
        for index, step in enumerate(scenario.runtime_steps or [], start=1):
            if getattr(step, "op", "") != "assert":
                continue
            issue = runtime_assertion_issue(step)
            if issue:
                passed = False
                notes.append(
                    f"阻断：运行验收第 {index} 步断言「{step.path}」无法直接执行：{issue}。"
                )

        # Positive assertion vs explicit forbidden_events contradiction.
        for forb in scenario.forbidden_events:
            f_clean = forb.strip()
            if not f_clean:
                continue
            for pos in positive_assertions:
                if f_clean in pos:
                    passed = False
                    notes.append(f"阻断：正向断言「{pos}」与禁止事件「{f_clean}」相互矛盾。")

        # Positive assertion vs requirement-level negated/forbidden clauses.
        for token in req_forbidden_tokens:
            for pos in positive_assertions:
                if token in pos:
                    passed = False
                    notes.append(f"阻断：正向断言「{pos}」与需求否定约束「{token}」冲突。")

        checked.append(
            scenario.model_copy(
                update={
                    "steps": non_empty_steps,
                    "forbidden_events": list(dict.fromkeys(extracted_forbidden)),
                    "self_check_passed": passed,
                    "self_check_notes": notes,
                }
            )
        )
    return checked


def compute_transitive_dirty_nodes(
    seed_node_ids: set[str],
    nodes: list[TaskGraphNode],
    edges: list[TaskGraphEdge],
) -> tuple[list[str], list[str]]:
    """Compute exact downstream transitive closure for incremental dirtying.

    Returns (dirty_node_ids, reused_merged_node_ids).
    """
    node_map = {n.node_id: n for n in nodes}
    succ: dict[str, list[str]] = defaultdict(list)
    for edge in edges:
        if edge.source in node_map and edge.target in node_map:
            succ[edge.source].append(edge.target)

    visited: set[str] = set()
    queue: deque[str] = deque(nid for nid in seed_node_ids if nid in node_map)
    while queue:
        cur = queue.popleft()
        if cur in visited:
            continue
        visited.add(cur)
        for nxt in succ.get(cur, ()):
            if nxt not in visited:
                queue.append(nxt)

    dirty_node_ids = [
        n.node_id
        for n in sorted(nodes, key=lambda item: (item.wave_index, item.node_id))
        if n.node_id in visited and n.status != "cut"
    ]
    dirty_set = set(dirty_node_ids)
    reused_merged_node_ids = [
        n.node_id
        for n in sorted(nodes, key=lambda item: (item.wave_index, item.node_id))
        if n.status == "merged" and n.node_id not in dirty_set
    ]
    return dirty_node_ids, reused_merged_node_ids


def _is_shared_manifest_scope(path: str) -> bool:
    norm = path.replace("\\", "/").strip().lower()
    return norm == "asset_manifest.json" or norm.endswith("/asset_manifest.json")


def _normalize_scope(path: str) -> str:
    return path.replace("\\", "/").strip().lstrip("./").lower()


def _audio_write_scopes(scopes: list[str], asset_ids: list[str]) -> list[str]:
    if len(scopes) != 1 or len(asset_ids) <= 1:
        return scopes
    anchor = scopes[0].replace("\\", "/")
    if not anchor.lower().endswith(".wav") or any(char in anchor for char in "*?["):
        return scopes
    return [
        scopes[0],
        *(
            f"{anchor[:-4]}/{index:02d}-{re.sub(r'[^a-zA-Z0-9_-]', '_', asset_id)}.wav"
            for index, asset_id in enumerate(asset_ids[1:], start=2)
        ),
    ]


def _art_write_scopes(scopes: list[str], asset_ids: list[str]) -> list[str]:
    """Expand one legacy SVG scope into per-asset scopes (CON-04 path ownership).

    A slice-level art task can carry several logical asset ids (for example
    ART-001 declares both a hero and a target node).  Leaving them all on the
    single requirement path makes every asset overwrite the same file, which
    the manifest conflict guard rejects.  The first asset keeps the legacy
    anchor path; the remaining assets get unique namespaced paths under it.
    """
    if len(scopes) != 1 or len(asset_ids) <= 1:
        return scopes
    anchor = scopes[0].replace("\\", "/")
    if not anchor.lower().endswith(".svg") or any(char in anchor for char in "*?["):
        return scopes
    return [
        scopes[0],
        *(
            f"{anchor[:-4]}/{index:02d}-{re.sub(r'[^a-zA-Z0-9_-]', '_', asset_id)}.svg"
            for index, asset_id in enumerate(asset_ids[1:], start=2)
        ),
    ]


# ---------------------------------------------------------------------------
# L2 Engine
# ---------------------------------------------------------------------------


class L2Engine:
    """L2 Production Scheduling, Vertical Slice Control, Scope Guard & 4-in-1 Adjudication."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        event_bus: EventBus,
        locks: LockManager,
        projects: ProjectService,
        llm_client: Any,
        pool: Any,
        plugins: Any,
        l1_engine: Any,
    ) -> None:
        self.settings = settings
        self.db = db
        self.event_bus = event_bus
        self.locks = locks
        self.projects = projects
        self.llm_client = llm_client
        self.pool = pool
        self.plugins = plugins
        self.l1_engine = l1_engine

    # ---- Reads ----

    def _latest_acceptance_inspection(
        self, l2: L2State, receipt: MergeAndVerifyReceipt,
    ) -> SliceInspectRecord | None:
        """Find the positive human inspection bound to this exact merged artifact."""
        receipt_version = int(receipt.artifact_version or receipt.snapshot_version or 0)
        receipt_fingerprint = receipt.workspace_fingerprint or ""
        for record in reversed(l2.slice_inspections):
            if record.group_id != receipt.group_id or record.stale:
                continue
            if record.action not in ("approve", "skip", "switch_direct"):
                continue
            if receipt_version and record.snapshot_version != receipt_version:
                continue
            if (
                receipt_fingerprint
                and record.snapshot_fingerprint
                and record.snapshot_fingerprint != receipt_fingerprint
            ):
                continue
            return record
        return None

    def _resolve_superseded_technical_cases(
        self,
        project_id: str,
        l2: L2State,
        l3: Any,
        *,
        extra_receipts: list[MergeAndVerifyReceipt] | None = None,
    ) -> list[AdjudicationCase]:
        """Reconcile technical cases already superseded by successful execution.

        This is deliberately driven by receipts and frozen-spec identity, not by
        project/node names or timestamps inferred from UI state.
        """
        receipts = list(l3.receipts)
        known_ids = {receipt.receipt_id for receipt in receipts if receipt.receipt_id}
        for receipt in extra_receipts or []:
            if not receipt.receipt_id or receipt.receipt_id not in known_ids:
                receipts.append(receipt)
                if receipt.receipt_id:
                    known_ids.add(receipt.receipt_id)
        resolved = resolve_superseded_technical_adjudications(l2, receipts)
        changed: list[AdjudicationCase] = [case for case, _receipt in resolved]
        resolved_ids = {case.case_id for case in changed}
        for case, receipt in resolved:
            self.event_bus.emit_event(
                project_id=project_id,
                layer="l2",
                kind="adjudication_auto_resolved",
                actor="L2 状态核销",
                title="技术裁决已自动核销",
                message=case.decision_note,
                payload={
                    "case_id": case.case_id,
                    "trigger": case.trigger,
                    "target_group_id": case.target_group_id,
                    "receipt_id": receipt.receipt_id,
                    "artifact_version": receipt.artifact_version,
                    "workspace_fingerprint": receipt.workspace_fingerprint,
                },
            )
        # Docked slices become mergeable before the human inspects them. When
        # that inspection later arrives, append bound evidence to the already
        # auto-resolved case (idempotently) without changing its resolution.
        for case in l2.adjudication_cases:
            if case.status != "resolved" or case.decided_by != "L2 自动核销":
                continue
            if "人工验收记录" in (case.decision_note or ""):
                continue
            for receipt in reversed(receipts):
                if receipt.group_id != case.target_group_id:
                    continue
                if not is_authoritative_merged_receipt(receipt, l2.spec_version):
                    continue
                inspection = self._latest_acceptance_inspection(l2, receipt)
                if inspection is None:
                    continue
                case.decision_note = (
                    f"{case.decision_note} 人工验收记录 {inspection.record_id}"
                    f"（{inspection.action}，版本 v{inspection.snapshot_version}）。"
                )
                case.last_updated_at = utc_now_iso()
                if case.case_id not in resolved_ids:
                    changed.append(case)
                self.event_bus.emit_event(
                    project_id=project_id,
                    layer="l2",
                    kind="adjudication_reconciliation_evidence",
                    actor="L2 状态核销",
                    title="技术裁决核销已关联人工复验",
                    message=case.decision_note,
                    payload={
                        "case_id": case.case_id,
                        "target_group_id": case.target_group_id,
                        "receipt_id": receipt.receipt_id,
                        "inspection_record_id": inspection.record_id,
                    },
                )
                break
        return changed

    def reconcile_superseded_technical_adjudications(self, project_id: str) -> L2State:
        """Self-heal stored L2 state left behind by an already successful L3 run."""
        _, _, l2, l3 = self.projects.load_all(project_id)
        resolved = self._resolve_superseded_technical_cases(project_id, l2, l3)
        if not resolved:
            return l2
        if l2.status == "AWAITING_ADJUDICATION" and not any(
            case.status == "open" for case in l2.adjudication_cases
        ):
            if any(node.status == "awaiting_inspect" for node in l2.nodes):
                l2.status = "AWAITING_SLICE_INSPECT"
            else:
                l2.status = "AWAITING_RELEASE" if self._all_active_merged(l2) else "RUNNING"
        return self.projects.save_l2(project_id, l2, expected_revision=l2.revision)

    def _reconcile_shared_art_ownership_state(
        self,
        project_id: str,
        l2: L2State,
        l3: L3State,
        bundle: Any,
        *,
        now: str | None = None,
    ) -> L2State:
        """Persist global art-asset ownership before contracts are dispatched.

        A duplicate created by an older planner is repaired by making the
        already materialised owner authoritative, removing the reused ID and
        its conflicting scope from later editable art tasks, then refreezing
        only the changed slice contracts. Re-running is a no-op.
        """
        if bundle is None:
            return l2
        removed = self._normalize_shared_art_asset_ownership(l2.nodes)
        if not removed:
            return l2
        changed_ids = {item["reused_by_node_id"] for item in removed}
        reconciled_at = now or utc_now_iso()
        self._freeze_slice_contracts(
            l2,
            bundle,
            now=reconciled_at,
            registered_audio=self._project_audio_paths(project_id, l3),
            node_ids=changed_ids,
        )
        l2 = self.projects.save_l2(
            project_id, l2, current_layer="l2", expected_revision=l2.revision
        )
        contract_versions = {
            node.node_id: int((node.slice_contract or {}).get("contract_version") or 0)
            for node in l2.nodes if node.node_id in changed_ids
        }
        self.event_bus.emit_event(
            project_id=project_id,
            layer="l2",
            kind="l2_shared_asset_ownership_reconciled",
            actor="L2 资产归属核验器",
            title="跨切片复用资产已归并到唯一产出切片",
            message=(
                "同一资产 ID 只保留一个冻结产出路径；后续切片按登记路径复用，"
                "不再重复写入或改名。"
            ),
            payload={"reused_assets": removed, "contract_versions": contract_versions},
        )
        return l2

    def _reconcile_unresolved_runtime_expectations(
        self,
        project_id: str,
        l2: L2State,
        l3: L3State,
        bundle: Any,
        *,
        now: str | None = None,
    ) -> L2State:
        """Heal stale runtime scenarios whose expected values are not literals.

        Runtime assertions compare the browser snapshot with the frozen JSON
        value directly; they cannot evaluate a JavaScript constant name.  A
        contract containing such a symbolic ``expected`` is therefore a
        planning/freezing defect.  Re-running a candidate can never satisfy it.
        Remove only those unrunnable runtime steps, keep the human-readable
        steps and assertions for review, and re-freeze the affected slice
        contracts so a fresh dispatch cannot inherit the broken assertion.
        """
        if bundle is None:
            return l2
        removed: list[dict[str, Any]] = []
        affected_ids: set[str] = set()
        for scenario in l2.acceptance_scenarios:
            invalid_steps: list[dict[str, Any]] = []
            for index, step in enumerate(scenario.runtime_steps or [], start=1):
                issue = runtime_assertion_issue(step)
                if issue:
                    invalid_steps.append(
                        {
                            "index": index,
                            "path": str(getattr(step, "path", "") or ""),
                            "comparison": str(getattr(step, "comparison", "") or ""),
                            "expected": getattr(step, "expected", None),
                            "issue": issue,
                        }
                    )
            if not invalid_steps:
                continue
            removed.append(
                {
                    "scenario_id": scenario.scenario_id,
                    "title": scenario.title,
                    "invalid_steps": invalid_steps,
                }
            )
            scenario.runtime_steps = []
            message = (
                "运行验收断言包含未解析的符号或非数值期望，自动运行验收已撤回；"
                "请将条款与冻结比较值确认为具体字面量，或改为人工/QA 验收。"
            )
            if message not in scenario.self_check_notes:
                scenario.self_check_notes.append(message)
            target_req_ids = set(scenario.target_req_ids or [])
            for node in l2.nodes:
                node_req_ids = set(node.req_ids)
                for task in node.tasks:
                    node_req_ids.update(task.req_ids or [])
                if target_req_ids and target_req_ids & node_req_ids:
                    affected_ids.add(node.node_id)
        # Defense in depth: also detect a previously frozen copy that no longer
        # matches (or predates) the healed top-level scenario list.
        for node in l2.nodes:
            for row in (node.slice_contract or {}).get("runtime_scenarios") or []:
                try:
                    frozen_scenario = AcceptanceScenario.model_validate(row)
                except Exception:
                    continue
                if any(
                    runtime_assertion_issue(step)
                    for step in frozen_scenario.runtime_steps or []
                ):
                    affected_ids.add(node.node_id)
                    break
        if not removed and not affected_ids:
            return l2
        reconciled_at = now or utc_now_iso()
        if affected_ids:
            self._freeze_slice_contracts(
                l2,
                bundle,
                now=reconciled_at,
                registered_audio=self._project_audio_paths(project_id, l3),
                node_ids=affected_ids,
            )
        l2 = self.projects.save_l2(
            project_id, l2, current_layer="l2", expected_revision=l2.revision
        )
        self.event_bus.emit_event(
            project_id=project_id,
            layer="l2",
            kind="l2_unresolved_runtime_expectations_reconciled",
            actor="L2 运行验收条款核验器",
            title="已撤回不可执行的符号期望并重冻受影响切片契约",
            message=(
                "运行验收期望值必须是可由浏览器直接比较的具体字面量；"
                "未解析的源码常量不再下发，也不再作为候选返工证据。"
            ),
            payload={
                "scenarios": removed,
                "affected_node_ids": sorted(affected_ids),
            },
        )
        return l2

    def reconcile_before_dispatch(self, project_id: str) -> L2State:
        """Return the authoritative, self-healed L2 state before any dispatch."""
        return self.get_state(project_id)

    def get_state(self, project_id: str) -> L2State:
        _, l1, l2, l3 = self.projects.load_all(project_id)
        # ST-02: an approved plan is the only valid basis for RUNNING. Legacy
        # rows that were forced back to RUNNING without gate-2 approval heal to
        # the approval gate instead of letting execution bypass the human gate.
        if (
            l2.status in ("RUNNING", "PAUSED")
            and l2.nodes
            and not l2.plan_approved_at
            and not l2.plan_approval_spec_version
        ):
            l2.status = "AWAITING_PLAN_APPROVAL"
            l2 = self.projects.save_l2(project_id, l2, expected_revision=l2.revision)
        # A poll can arrive after L3 finished a retry whose writeback was lost or
        # persisted before this rule existed. Reconcile before projecting state.
        l2 = self.reconcile_superseded_technical_adjudications(project_id)
        # Older plans could freeze the same SVG asset under two slices with
        # different local write scopes. That is a planning conflict, not an
        # art-rework loop: heal it once at the authoritative source.
        if l1.frozen_bundle is not None:
            l2 = self._reconcile_shared_art_ownership_state(
                project_id, l2, l3, l1.frozen_bundle
            )
            l2 = self._reconcile_unresolved_runtime_expectations(
                project_id, l2, l3, l1.frozen_bundle
            )
        project_open_adjudication_options(l2, l1.frozen_bundle, l3.receipts)
        return l2

    # ---- 0-Token Handshake Security Check ----

    def handshake_from_l1(self, project_id: str) -> L2State:
        _, l1, l2, _ = self.projects.load_all(project_id)
        notes: list[str] = []

        if l1.stage != "FROZEN" or l1.frozen_bundle is None:
            raise WorkbenchError(
                "L2_HANDSHAKE_FAILED",
                meaning="L1 策划案尚未签字冻结，禁止交接至 L2。",
                details={"l1_stage": l1.stage},
            )
        bundle = l1.frozen_bundle
        if bundle.project_id != project_id:
            raise WorkbenchError(
                "L2_HANDSHAKE_FAILED",
                meaning="冻结策划包所属项目与当前项目不一致。",
                details={"bundle_project_id": bundle.project_id, "project_id": project_id},
            )
        if not bundle.signed_by.strip():
            raise WorkbenchError(
                "L2_HANDSHAKE_FAILED",
                meaning="冻结策划包缺少人类导演签字记录。",
            )
        notes.append(f"导演签字已核验：{bundle.signed_by}")

        anchor_count = len(bundle.highlight_anchors)
        if not (2 <= anchor_count <= 4):
            raise WorkbenchError(
                "L2_HANDSHAKE_FAILED",
                meaning=f"核心亮点锚点数量须为 2–4 个，当前为 {anchor_count} 个。",
                details={"highlight_anchor_count": anchor_count},
            )
        notes.append(f"亮点锚点核验通过：{anchor_count} 处")

        # Cross-discipline asset ownership check: an asset_id declared by both
        # art and audio requirements would create two output files (SVG + WAV)
        # under one logical id, breaking L3 manifest merge and naming checks.
        art_asset_ids = {
            str(aid).strip()
            for req in bundle.art_requirements
            for aid in list(getattr(req, "asset_ids", None) or [])
            if str(aid).strip()
        }
        audio_asset_ids = {
            str(aid).strip()
            for req in bundle.audio_requirements
            for aid in list(getattr(req, "asset_ids", None) or [])
            if str(aid).strip()
        }
        asset_conflicts = sorted(art_asset_ids & audio_asset_ids)
        if asset_conflicts:
            raise WorkbenchError(
                "L2_HANDSHAKE_FAILED",
                layer="l2",
                meaning=(
                    "冻结策划包存在跨工种资产 ID 冲突："
                    + ", ".join(asset_conflicts)
                    + " 同时被美术需求与音频需求声明，SVG 与 WAV 输出路径会冲突；"
                    "请回到 L1 受控升版修正 asset_ids 后再送入 L2。"
                ),
                details={"asset_conflicts": asset_conflicts},
            )
        notes.append("跨工种资产 ID 所有权核验通过：美术表与音频表无重叠")

        snapshot_dir = Path(bundle.snapshot_dir)
        if not snapshot_dir.exists() or not snapshot_dir.is_dir():
            raise WorkbenchError(
                "L2_HANDSHAKE_FAILED",
                meaning=f"冻结快照目录不存在：{bundle.snapshot_dir}",
            )
        recomputed = compute_snapshot_canonical_sha256(snapshot_dir)
        if not bundle.canonical_sha256 or recomputed != bundle.canonical_sha256:
            raise WorkbenchError(
                "L2_HANDSHAKE_FAILED",
                meaning="冻结策划包规范化 SHA-256 哈希校验不匹配，可能已被篡改。",
                details={
                    "expected": bundle.canonical_sha256,
                    "recomputed": recomputed,
                },
            )
        notes.append(f"规范化 SHA-256 核验一致：{recomputed[:12]}…")

        l2.status = "AWAITING_ENGINE"
        l2.spec_version = bundle.spec_version
        l2.spec_sha256 = recomputed
        l2.handshake_passed = True
        l2.handshake_notes = notes
        self.event_bus.emit_event(
            project_id=project_id,
            layer="l2",
            kind="handshake_passed",
            actor="L2 交接安检器",
            title="L1 冻结策划包交接安检通过",
            message=f"版本 {bundle.spec_version} 已通过签字、亮点锚点与规范化哈希校验，请前往门禁 1 选定交付引擎。",
            payload={"spec_version": bundle.spec_version, "sha256": recomputed},
        )
        return self.projects.save_l2(
            project_id, l2, current_layer="l2", expected_revision=l2.revision
        )

    # ---- Gate 1: Engine Selection ----

    def select_engine(self, project_id: str, req: L2GateEngineRequest) -> L2State:
        _, l1, l2, _ = self.projects.load_all(project_id)
        if l1.frozen_bundle is None or not l2.handshake_passed:
            raise WorkbenchError(
                "L2_HANDSHAKE_FAILED",
                meaning="请先完成 L1 冻结策划包的交接安检，再选择交付引擎。",
            )
        if l2.status not in ("AWAITING_ENGINE", "PLANNING", "AWAITING_PLAN_APPROVAL"):
            raise WorkbenchError(
                "INVALID_STATE",
                layer="l2",
                meaning=f"当前状态 {l2.status} 不允许更改交付引擎。",
            )
        try:
            plugin = self.plugins.get_engine(req.engine_id)
            detection = self.plugins.detect_engine(req.engine_id)
        except WorkbenchError:
            raise
        except Exception as exc:
            raise WorkbenchError(
                "ENGINE_PLUGIN_ERROR",
                meaning=f"无法加载或探测引擎插件「{req.engine_id}」：{exc}",
                details={"engine_id": req.engine_id},
            ) from exc

        display_name = getattr(plugin.manifest(), "display_name", req.engine_id)
        if detection.ready:
            det_note = f"{display_name} 已就绪"
            if detection.cli_version:
                det_note += f"（{detection.cli_version}）"
            if detection.mcp_required and detection.mcp_note:
                det_note += f" · {detection.mcp_note}"
        else:
            issues = "；".join(detection.issues) if detection.issues else "本机环境未就绪"
            det_note = f"{display_name} 环境提示：{issues}"
            if detection.mcp_note:
                det_note += f" · {detection.mcp_note}"

        l2.selected_engine = req.engine_id
        l2.engine_detection_note = det_note
        l2.status = "PLANNING"
        self.event_bus.emit_event(
            project_id=project_id,
            layer="l2",
            kind="engine_selected",
            actor="门禁 1",
            title=f"已选定交付引擎：{display_name}",
            message=det_note,
            payload={"engine_id": req.engine_id, "ready": detection.ready},
        )
        return self.projects.save_l2(
            project_id, l2, current_layer="l2", expected_revision=l2.revision
        )

    # ---- Vertical Slice DAG Planning + CPM + Scenarios ----

    async def generate_plan(self, project_id: str) -> L2State:
        async with self.locks.exclusive_job(
            project_id=project_id,
            layer="l2",
            operation="垂直切片排期规划",
            actor="L2 架构师",
        ):
            row, l1, l2, l3 = self.projects.load_all(project_id)
            if l1.frozen_bundle is None or not l2.handshake_passed:
                raise WorkbenchError("L2_HANDSHAKE_FAILED", meaning="请先通过 L1 冻结包交接安检。")
            if not l2.selected_engine:
                raise WorkbenchError("INVALID_STATE", layer="l2", meaning="请先在门禁 1 选择交付引擎。")
            if l2.status not in ("PLANNING", "AWAITING_PLAN_APPROVAL", "AWAITING_ADJUDICATION"):
                raise WorkbenchError(
                    "INVALID_STATE",
                    layer="l2",
                    meaning=f"当前状态 {l2.status} 不允许重新生成排期。",
                )

            bundle = l1.frozen_bundle
            try:
                plugin = self.plugins.get_engine(l2.selected_engine)
            except WorkbenchError:
                raise
            except Exception as exc:
                raise WorkbenchError(
                    "ENGINE_PLUGIN_ERROR",
                    meaning=f"引擎插件「{l2.selected_engine}」不可用：{exc}",
                ) from exc

            self.event_bus.emit_stream_delta(
                project_id,
                layer="l2",
                track="dag",
                label="正在构建垂直切片任务图与写域白名单",
                progress=0.25,
                active_actor="L2 架构师",
            )

            slot_calibrations = self._load_slot_calibrations()
            if row["execution_mode"] == "real":
                nodes, edges = await self._build_slice_dag_with_architect(
                    project_id=project_id,
                    row=row,
                    bundle=bundle,
                    plugin=plugin,
                    slot_calibrations=slot_calibrations,
                )
            else:
                nodes, edges = self._build_vertical_slice_dag(
                    bundle, plugin, slot_calibrations
                )

            # Preserve previously frozen slice contracts so an unchanged slice
            # keeps its contract_version/digest/frozen_at across plan rebuilds.
            old_slice_contracts = {
                n.node_id: copy.deepcopy(n.slice_contract)
                for n in l2.nodes
                if isinstance(n.slice_contract, dict)
            }
            # Asset IDs are global manifest keys. Keep one canonical producer
            # across all slices; later slices reuse it by registered path.
            self._normalize_shared_art_asset_ownership(nodes, old_slice_contracts)
            # Verify zero unauthorized write scope overlap (except shared asset_manifest.json).
            self._verify_exclusive_write_scopes(nodes)

            # Verify DAG integrity with Kahn topological sort.
            dag_ok, dag_errors = validate_dag_kahn(nodes, edges)
            if not dag_ok:
                raise WorkbenchError(
                    "L2_DAG_INVALID",
                    meaning="；".join(dag_errors),
                    details={"errors": dag_errors},
                )

            self.event_bus.emit_stream_delta(
                project_id,
                layer="l2",
                track="cpm",
                label="正在执行真实时间成本 CPM 排期校准",
                progress=0.55,
                active_actor="L2 CPM 排期器",
            )

            time_budget = float(bundle.hard_constraints.time_budget_minutes or row["time_budget_minutes"])
            schedule = compute_cpm_schedule(
                nodes,
                edges,
                time_budget_minutes=time_budget,
                elapsed_minutes=0.0,
                slot_calibrations=slot_calibrations,
            )
            self._assign_task_model_routing(nodes)

            self.event_bus.emit_stream_delta(
                project_id,
                layer="l2",
                track="scenarios",
                label="正在生成并自检验收场景考卷",
                progress=0.80,
                active_actor="独立审校",
            )

            scenarios = await self._generate_acceptance_scenarios(
                project_id=project_id,
                execution_mode=row["execution_mode"],
                bundle=bundle,
            )
            all_req_texts = self._collect_req_texts(bundle)
            checked_scenarios = self_check_acceptance_scenarios(scenarios, all_req_texts)
            # L2 copy finalization: after program requirements/modules/interfaces
            # are planned, finalize each slice's complete player-visible UI copy
            # table and freeze it into the slice contract before any L3 code.
            await self._finalize_slice_ui_copy_tables(
                project_id=project_id,
                row=row,
                bundle=bundle,
                nodes=nodes,
            )

            l2.nodes = nodes
            l2.edges = edges
            l2.schedule = schedule
            l2.acceptance_scenarios = checked_scenarios
            l2.pilot_gate_passed = False
            # REV-04 / REV-05 / ST-02: every node and task is bound to the spec
            # version (and revision, when present) it was planned from.
            self._bind_plan_sources(l2, bundle)
            # Freeze deterministic slice contracts for every planned node;
            # unchanged slices reuse the previous frozen contract verbatim.
            self._freeze_slice_contracts(
                l2,
                bundle,
                now=utc_now_iso(),
                previous_contracts=old_slice_contracts,
                registered_audio=self._project_audio_paths(project_id, l3),
            )
            # ST-02: regenerating a plan always invalidates any previous gate-2 approval
            # and any earlier human decision bound to the old plan snapshot.
            if l2.plan_approved_at or l2.plan_approved_by or l2.plan_approval_spec_version:
                l2.plan_approved_at = ""
                l2.plan_approved_by = ""
                l2.plan_approval_spec_version = ""
                l2.auto_approved_plan = False
            self.projects.invalidate_decisions(
                project_id,
                gates=["plan_approval"],
                reason="排期规划已重新生成，旧审批失效",
            )
            # BUD-01/02: one unified ledger. A fresh plan resets the spend ledger.
            init_budget_ledger(l2, time_budget)
            l2.budget.original_budget_minutes = time_budget
            sync_budget_ledger(l2, time_budget, event_kind="initial", source="plan_generated")

            if schedule.over_budget:
                over_amount = round(-schedule.budget_margin_minutes, 2)
                await self._open_adjudication_case(
                    project_id=project_id,
                    l2=l2,
                    trigger="time_budget_overrun",
                    title="预计总耗时超出时间预算",
                    problem_statement=(
                        f"经模型池实测校准后，关键路径预计需 {schedule.estimated_total_minutes:.1f} 分钟，"
                        f"超出时间预算 {time_budget:.1f} 分钟（超期 {over_amount:.1f} 分钟）。"
                    ),
                    target_group_id=self._pick_overrun_target_group(l2.nodes),
                    time_budget_minutes=time_budget,
                )
            else:
                l2.status = "AWAITING_PLAN_APPROVAL"
                self.event_bus.emit_event(
                    project_id=project_id,
                    layer="l2",
                    kind="plan_ready",
                    actor="L2 排期器",
                    title="垂直切片排期与验收考卷已就绪",
                    message=(
                        f"共拆解 {len(nodes)} 个垂直切片节点，关键路径预计 {schedule.estimated_total_minutes:.1f} 分钟"
                        f"（预算 {time_budget:.1f} 分钟，余量 {schedule.budget_margin_minutes:.1f} 分钟）。"
                        "请前往门禁 2 审批。"
                    ),
                    payload={
                        "node_count": len(nodes),
                        "estimated_total_minutes": schedule.estimated_total_minutes,
                        "budget_margin_minutes": schedule.budget_margin_minutes,
                        "scenario_count": len(checked_scenarios),
                        "budget": l2.budget.model_dump(mode="json"),
                    },
                )

            self.event_bus.emit_stream_delta(
                project_id,
                layer="l2",
                track="dag",
                label="排期规划已完成",
                progress=1.0,
                active_actor="L2 排期器",
            )
            return self.projects.save_l2(
                project_id, l2, current_layer="l2", expected_revision=l2.revision
            )

    # ---- Gate 2: Approve Plan ----

    def approve_plan(self, project_id: str, req: L2GatePlanRequest) -> L2State:
        row, l1, l2, l3 = self.projects.load_all(project_id)
        if req.expected_revision is not None and l2.revision != req.expected_revision:
            raise WorkbenchError(
                "STATE_CONFLICT",
                layer="l2",
                meaning=f"排期审批版本已变化（期望 revision={req.expected_revision}，实际 {l2.revision}），已拒绝过期审批。",
                details={"layer": "l2", "expected": req.expected_revision, "actual": l2.revision},
            )
        if l2.status != "AWAITING_PLAN_APPROVAL":
            raise WorkbenchError(
                "INVALID_STATE",
                layer="l2",
                meaning=f"当前状态 {l2.status} 无法执行门禁 2 排期批准。",
            )
        plan_fp = compute_plan_fingerprint(l2)
        if not req.approved:
            decision = self.projects.record_decision(
                project_id,
                gate="plan_approval",
                action="rejected",
                target_kind="project",
                target_id=project_id,
                object_version=plan_fp,
                object_fingerprint=plan_fp,
                spec_version=l2.spec_version,
                note=req.note or "人类未批准当前排期方案",
                actor=req.actor,
                client_request_id=req.client_request_id,
            )
            self.event_bus.emit_event(
                project_id=project_id,
                layer="l2",
                kind="plan_rejected",
                actor="门禁 2",
                title="排期规划待调整",
                message="人类未批准当前排期方案，项目保持在待审批状态。",
                payload={"decision_id": decision.decision_id, "plan_fingerprint": plan_fp},
            )
            return l2

        l2.slice_inspect_mode = req.slice_inspect_mode
        l2.auto_approved_plan = req.auto_approve_audit
        time_budget = float(row["time_budget_minutes"])
        # BUD-03: gate-2 approval of a concrete plan is an explicit budget
        # confirmation for that plan's projected total. The original budget
        # stays recorded; the extra authorization is traceable.
        sync_budget_ledger(l2, time_budget)
        limit = l2.budget.effective_authorized()
        if limit is not None and l2.budget.estimated_total_minutes > limit:
            authorize_budget(
                l2,
                time_budget,
                target_total_minutes=l2.budget.estimated_total_minutes,
                note=f"门禁 2 批准排期并确认预计总耗时 {l2.budget.estimated_total_minutes:.1f} 分钟",
                option_id="plan_approval",
                source="gate_plan",
            )
            sync_budget_ledger(l2, time_budget)
        decision = self.projects.record_decision(
            project_id,
            gate="plan_approval",
            action="approved",
            target_kind="project",
            target_id=project_id,
            object_version=plan_fp,
            object_fingerprint=plan_fp,
            spec_version=l2.spec_version,
            note=req.note or f"批准排期（检验模式：{req.slice_inspect_mode}）",
            actor=req.actor,
            client_request_id=req.client_request_id,
        )
        l2.plan_approved_at = utc_now_iso()
        l2.plan_approved_by = req.actor or "人类导演"
        l2.plan_approval_spec_version = l2.spec_version
        # Slice freeze point: ensure every node carries a frozen slice_contract
        # (legacy plans without one get contract_version=1 at approval time;
        # unchanged slices reuse their previously frozen contract).
        if l1.frozen_bundle is not None:
            self._normalize_shared_art_asset_ownership(l2.nodes)
            self._freeze_slice_contracts(
                l2, l1.frozen_bundle, now=l2.plan_approved_at,
                registered_audio=self._project_audio_paths(project_id, l3),
            )

        # Strictly unlock ONLY Wave 0 foundation; keep Wave 2+ locked behind pilot slice gate.
        for node in l2.nodes:
            if node.kind == "foundation" and node.status == "pending":
                node.status = "ready"
        l2.status = "RUNNING"

        if l3.status == "IDLE":
            l3.status = "READY"
        l3.engine_id = l2.selected_engine
        l2 = self.projects.save_plan_approval(
            project_id,
            l2,
            l3,
            expected_l2_revision=l2.revision,
            expected_l3_revision=l3.revision,
        )

        mode_label = "亮点切片停靠模式" if req.slice_inspect_mode == "dock_on_highlight" else "免检直通模式"
        audit_note = "（已记录为自动放行）" if req.auto_approve_audit else ""
        self.event_bus.emit_event(
            project_id=project_id,
            layer="l2",
            kind="plan_approved",
            actor="门禁 2",
            title="排期已批准，启动 Wave 0 技术底座",
            message=f"已启用「{mode_label}」{audit_note}。Wave 2+ 扩展切片将在最小可玩切片通过后解锁。",
            payload={
                "slice_inspect_mode": req.slice_inspect_mode,
                "auto_approved_plan": req.auto_approve_audit,
                "decision_id": decision.decision_id,
                "plan_fingerprint": plan_fp,
                "spec_version": l2.spec_version,
                "budget": l2.budget.model_dump(mode="json"),
            },
        )
        return l2

    # ---- Runtime Controls ----

    async def control(self, project_id: str, req: L2ControlRequest) -> L2State:
        row, _, l2, l3 = self.projects.load_all(project_id)
        base_revision = l2.revision
        # CON-06: an identical retry (same client_request_id) must return the
        # original success result even if its expected_revision is now stale.
        if req.client_request_id:
            existing = self.projects.find_decision_by_request(project_id, req.client_request_id)
            if existing is not None:
                return l2
        if req.expected_revision is not None and l2.revision != req.expected_revision:
            raise WorkbenchError(
                "STATE_CONFLICT",
                layer="l2",
                meaning=f"控制指令基于过期版本（期望 revision={req.expected_revision}，实际 {l2.revision}），请刷新后重试。",
                details={"layer": "l2", "expected": req.expected_revision, "actual": l2.revision},
            )
        time_budget = float(row["time_budget_minutes"])
        if req.action == "pause":
            if l2.status == "RUNNING":
                l2.status = "PAUSED"
                l2.pause_requested = True
                decision = self.projects.record_decision(
                    project_id,
                    gate="control",
                    action="pause",
                    target_kind="project",
                    target_id=project_id,
                    object_version=str(l2.revision),
                    spec_version=l2.spec_version,
                    note=req.note or "人工暂停波次调度",
                    actor=req.actor,
                    client_request_id=req.client_request_id,
                )
                self.event_bus.emit_event(
                    project_id=project_id,
                    layer="l2",
                    kind="paused",
                    actor="控制台",
                    title="已暂停 L2 波次调度",
                    message="不再派发新波次，在途短任务安全落地。",
                    payload={"decision_id": decision.decision_id, "pause_requested": True},
                )
            elif l2.status != "PAUSED":
                raise WorkbenchError(
                    "INVALID_STATE",
                    layer="l2",
                    meaning=f"当前状态 {l2.status} 无法暂停。",
                )
        elif req.action == "resume":
            if any(c.status == "open" for c in l2.adjudication_cases):
                raise WorkbenchError(
                    "L2_ADJUDICATION_REQUIRED",
                    meaning="存在未拍板的紧急裁决案件，请先完成裁决再恢复调度。",
                )
            l2.pause_requested = False
            if project_budget_blocked(l2, time_budget):
                # BUD-03: never resume past a safe point into an unauthorized overrun.
                l2.status = "AWAITING_ADJUDICATION"
                open_case = await self._ensure_budget_adjudication(project_id, l2, time_budget)
                # Persist the new pending case + status BEFORE raising so the
                # GUI can show the adjudication room (BUD-03 / BUD-04).
                self.projects.save_l2(project_id, l2, expected_revision=base_revision)
                raise WorkbenchError(
                    "BUDGET_AUTH_REQUIRED",
                    layer="l2",
                    meaning=f"预计总耗时 {l2.budget.estimated_total_minutes:.1f} 分钟已超出当前授权预算，须人类拍板预算方案后才能继续。",
                    details={
                        "budget": budget_context(l2, time_budget).model_dump(mode="json"),
                        "case_id": open_case.case_id,
                        "adjudication_case_id": open_case.case_id,
                        "status": "AWAITING_ADJUDICATION",
                    },
                )
            if l2.status == "PAUSED":
                l2.status = "RUNNING"
                decision = self.projects.record_decision(
                    project_id,
                    gate="control",
                    action="resume",
                    target_kind="project",
                    target_id=project_id,
                    object_version=str(l2.revision),
                    spec_version=l2.spec_version,
                    note=req.note or "人工恢复波次调度",
                    actor=req.actor,
                    client_request_id=req.client_request_id,
                )
                self.event_bus.emit_event(
                    project_id=project_id,
                    layer="l2",
                    kind="resumed",
                    actor="控制台",
                    title="已恢复 L2 波次调度",
                    message="继续按关键路径优先级派发就绪切片。",
                    payload={"decision_id": decision.decision_id},
                )
            elif l2.status != "RUNNING":
                raise WorkbenchError(
                    "INVALID_STATE",
                    layer="l2",
                    meaning=f"当前状态 {l2.status} 无法恢复。",
                )
        elif req.action == "set_inspect_mode":
            if req.slice_inspect_mode is None:
                raise WorkbenchError(
                    "VALIDATION_ERROR",
                    meaning="切换切片检验模式必须提供 slice_inspect_mode 参数。",
                )
            l2.slice_inspect_mode = req.slice_inspect_mode
            released: list[str] = []
            if req.slice_inspect_mode == "direct_passthrough" and l2.status == "AWAITING_SLICE_INSPECT":
                released = self._release_all_docked_slices(
                    project_id=project_id,
                    l2=l2,
                    l3=l3,
                    action="switch_direct",
                    actor=req.actor or "人类导演",
                    note=req.note or "切换为免检直通并放行停靠切片",
                    client_request_id=req.client_request_id,
                )
                self._recompute_schedule(l2, time_budget)
                l2.status = "AWAITING_RELEASE" if self._all_active_merged(l2) else "RUNNING"
            self.projects.record_decision(
                project_id,
                gate="rework",
                action="set_inspect_mode",
                target_kind="project",
                target_id=project_id,
                object_version=str(l2.revision),
                spec_version=l2.spec_version,
                note=req.note or f"切换切片检验模式为 {req.slice_inspect_mode}",
                actor=req.actor,
                client_request_id=req.client_request_id,
            )
            mode_label = "亮点切片停靠模式" if req.slice_inspect_mode == "dock_on_highlight" else "免检直通模式"
            extra = f"，已自动放行停靠切片：{', '.join(released)}" if released else ""
            self.event_bus.emit_event(
                project_id=project_id,
                layer="l2",
                kind="inspect_mode_changed",
                actor="控制台",
                title=f"切片检验模式切换为：{mode_label}",
                message=f"后续波次将按新模式执行{extra}。",
                payload={"slice_inspect_mode": req.slice_inspect_mode, "released": released},
            )
        return self.projects.save_l2(project_id, l2, expected_revision=base_revision)

    # ---- Coarse-Grained Highlight Slice Inspection & 2-Stage Scope Guard ----

    async def inspect_slice(
        self,
        project_id: str,
        group_id: str,
        req: L2SliceInspectRequest,
    ) -> L2State:
        row, l1, l2, l3 = self.projects.load_all(project_id)
        base_revision = l2.revision
        base_l3_revision = l3.revision
        # CON-06: an identical retry (same client_request_id) must return the
        # original success result even if its expected_revision is now stale.
        if req.client_request_id:
            existing = self.projects.find_decision_by_request(project_id, req.client_request_id)
            if existing is not None:
                if (
                    existing.gate == "slice_inspect"
                    and existing.target_id == group_id
                    and existing.action == req.action
                ):
                    return l2
                raise WorkbenchError(
                    "IDEMPOTENCY_CONFLICT",
                    layer="l2",
                    meaning="同一 client_request_id 已用于不同的切片检验请求，拒绝重复使用。",
                    details={"client_request_id": req.client_request_id},
                )
        if req.expected_revision is not None and l2.revision != req.expected_revision:
            raise WorkbenchError(
                "STATE_CONFLICT",
                layer="l2",
                meaning=f"切片检验基于过期版本（期望 revision={req.expected_revision}，实际 {l2.revision}），请刷新后重试。",
                details={"layer": "l2", "expected": req.expected_revision, "actual": l2.revision},
            )
        node = self._require_node(l2, group_id)
        if node.kind not in ("pilot_slice", "feature_slice"):
            raise WorkbenchError(
                "INVALID_STATE",
                layer="l2",
                meaning="人工切片检验仅允许在大粒度垂直切片（最小可玩切片 / 扩展功能切片）上执行，绝不下沉到单文件。",
                details={"group_id": group_id, "kind": node.kind},
            )
        if node.stale and req.action != "micro_tweak":
            raise WorkbenchError(
                "STALE_OBJECT",
                layer="l2",
                meaning=f"切片「{node.title}」已因规格/方案变化而过期：{node.stale_reason or '旧产物不可再验收'}。请基于最新版本重新执行并复核。",
                details={"group_id": node.node_id, "stale_reason": node.stale_reason},
            )
        time_budget = float(row["time_budget_minutes"])
        snapshot_version = int(l3.artifact_version)
        snapshot_fingerprint = l3.workspace_fingerprint
        snapshot_candidate_id = self._latest_candidate_id(l3, node.node_id)
        if req.snapshot_version and int(req.snapshot_version) != snapshot_version:
            raise WorkbenchError(
                "STALE_OBJECT",
                layer="l2",
                meaning=f"检验快照版本已变化（期望 v{req.snapshot_version}，当前 v{snapshot_version}），请刷新后重新检验。",
                details={"expected_snapshot_version": req.snapshot_version, "actual_snapshot_version": snapshot_version},
            )
        if req.snapshot_fingerprint and req.snapshot_fingerprint != snapshot_fingerprint:
            raise WorkbenchError(
                "STALE_OBJECT",
                layer="l2",
                meaning="切片工作区指纹已变化，当前检验基于旧快照，已拒绝应用。",
                details={"expected_snapshot_fingerprint": req.snapshot_fingerprint, "actual_snapshot_fingerprint": snapshot_fingerprint},
            )

        if req.action in ("approve", "skip", "switch_direct", "reject"):
            # HUM-02 / HUM-03: an inspection decision must bind to the current
            # merged candidate snapshot (version + preview fingerprint).  Missing
            # or stale bindings are rejected without touching any state.
            if not req.snapshot_version or not (req.snapshot_fingerprint or "").strip():
                raise WorkbenchError(
                    "VALIDATION_ERROR",
                    layer="l2",
                    meaning="人工切片检验必须绑定当前合流候选快照的版本与预览指纹（snapshot_version + snapshot_fingerprint），请刷新后重试。",
                    details={
                        "group_id": node.node_id,
                        "actual_snapshot_version": snapshot_version,
                        "actual_snapshot_fingerprint": snapshot_fingerprint,
                    },
                )
            if req.action == "reject" and not (req.note or "").strip():
                raise WorkbenchError(
                    "VALIDATION_ERROR",
                    layer="l2",
                    meaning="退回重做必须填写具体意见（反馈将原样进入返工任务与验收依据）。",
                    details={"group_id": node.node_id, "action": "reject"},
                )
            if node.status != "awaiting_inspect":
                raise WorkbenchError(
                    "INVALID_STATE",
                    layer="l2",
                    meaning=f"切片「{node.title}」当前状态为 {node.status}，仅处于待检验（awaiting_inspect）时才能执行 {req.action}。",
                    details={"group_id": node.node_id, "status": node.status, "action": req.action},
                )
            now = utc_now_iso()
            decision = None
            record = None
            if req.action != "reject":
                decision = self.projects.record_decision(
                    project_id,
                    gate="slice_inspect",
                    action=req.action,
                    target_kind="slice",
                    target_id=node.node_id,
                    object_version=str(snapshot_version),
                    object_fingerprint=snapshot_fingerprint,
                    spec_version=l2.spec_version,
                    note=req.note,
                    actor=req.actor,
                    client_request_id=req.client_request_id,
                )
                record_note = req.note
                if req.action == "skip" and not (record_note or "").strip():
                    record_note = "人类选择跳过"
                elif req.action == "switch_direct" and not (record_note or "").strip():
                    record_note = "一键切换为免检直通并放行当前切片"
                elif req.action == "approve" and not (record_note or "").strip():
                    record_note = "人类确认通过"
                record = SliceInspectRecord(
                    record_id=f"insp_{uuid.uuid4().hex[:8]}",
                    group_id=node.node_id,
                    anchor_id=node.highlight_anchor_id,
                    action=req.action,
                    note=record_note,
                    created_at=now,
                    action_id=decision.decision_id,
                    actor=req.actor,
                    snapshot_version=snapshot_version,
                    snapshot_fingerprint=snapshot_fingerprint,
                    snapshot_candidate_id=snapshot_candidate_id,
                    decision_id=decision.decision_id,
                    hint_presented=req.hint_presented,
                    hint_text=node.player_check_hint,
                )
            if req.action in ("approve", "skip", "switch_direct"):
                node.status = "merged"
                node.stale = False
                node.stale_reason = ""
                node.human_decision_at = now
                node.human_decision_actor = req.actor or "人类导演"
                node.merged_artifact_version = snapshot_version
                node.merged_candidate_id = snapshot_candidate_id
                node.merged_candidate_fingerprint = self._latest_candidate_fingerprint(l3, node.node_id)
                node.merged_candidate_version = int(l3.artifact_version) + 1
                if req.action == "skip":
                    node.human_outcome = "skipped"
                elif req.action == "switch_direct":
                    node.human_outcome = "direct"
                else:
                    node.human_outcome = "approved"
                if node.is_pilot_slice:
                    l2.pilot_gate_passed = True
                released: list[str] = []
                if req.action == "switch_direct":
                    l2.slice_inspect_mode = "direct_passthrough"
                    released = self._release_all_docked_slices(
                        project_id=project_id,
                        l2=l2,
                        l3=l3,
                        action="switch_direct",
                        actor=req.actor or "人类导演",
                        note=req.note or "一键切换为免检直通并放行当前切片",
                    )
                self._unlock_ready_nodes(l2)
                l2.slice_inspections.append(record)
                self._resolve_superseded_technical_cases(project_id, l2, l3)
                self._recompute_schedule(l2, time_budget)
                sync_budget_ledger(l2, time_budget, event_kind="checkpoint", source=f"slice_inspect:{req.action}")
                emitted_kind = "slice_inspected"
                emitted_title = f"切片「{node.title}」已{'通过' if req.action == 'approve' else ('跳过' if req.action == 'skip' else '切换直通并放行')}"
                if project_budget_blocked(l2, time_budget):
                    await self._ensure_budget_adjudication(project_id, l2, time_budget)
                previous_status = l2.status
                if any(c.status == "open" for c in l2.adjudication_cases):
                    l2.status = "AWAITING_ADJUDICATION"
                elif any(n.status == "awaiting_inspect" for n in l2.nodes):
                    l2.status = "AWAITING_SLICE_INSPECT"
                else:
                    l2.status = "AWAITING_RELEASE" if self._all_active_merged(l2) else "RUNNING"
                if previous_status == "PAUSED":
                    # ST-02: human inspection never resumes a paused pipeline.
                    l2.status = "PAUSED"
                self.event_bus.emit_event(
                    project_id=project_id,
                    layer="l2",
                    kind=emitted_kind,
                    actor="人类检验",
                    title=emitted_title,
                    message=(
                        f"已放行停靠切片（{', '.join(dict.fromkeys(released))}），流水线继续自动推进。"
                        if req.action == "switch_direct" and released
                        else "已解锁符合依赖条件且通过闸门的后续波次。"
                    ),
                    payload={
                        "group_id": node.node_id,
                        "action": req.action,
                        "pilot_gate_passed": l2.pilot_gate_passed,
                        "decision_id": decision.decision_id,
                        "artifact_version": snapshot_version,
                        "spec_version": l2.spec_version,
                    },
                )
                return self.projects.save_l2(project_id, l2, expected_revision=base_revision)

            # reject -> 人类检验未通过，要求局部返工
            node.status = "dirty"
            node.execution_mode = "standard"
            node.open_tweak_order_id = ""
            node.human_outcome = "rejected"
            node.human_decision_at = now
            node.human_decision_actor = req.actor or "人类导演"
            # HUM-05: keep the human's original Chinese feedback verbatim.
            node.last_review_feedback = req.note
            # ST-05: rejecting a slice invalidates its old approvals and every
            # downstream deliverable computed from it.  Propagate BEFORE
            # recording the fresh reject decision so the old approvals on this
            # node are invalidated while the human's new rejection stays valid.
            self._propagate_staleness(
                project_id=project_id,
                l2=l2,
                l3=l3,
                seed_node_ids={node.node_id},
                reason=f"切片「{node.title}」被人工退回返工：{req.note.strip()[:80]}",
                now=now,
            )
            decision = self.projects.record_decision(
                project_id,
                gate="slice_inspect",
                action="reject",
                target_kind="slice",
                target_id=node.node_id,
                object_version=str(snapshot_version),
                object_fingerprint=snapshot_fingerprint,
                spec_version=l2.spec_version,
                note=req.note,
                actor=req.actor,
                client_request_id=req.client_request_id,
            )
            record = SliceInspectRecord(
                record_id=f"insp_{uuid.uuid4().hex[:8]}",
                group_id=node.node_id,
                anchor_id=node.highlight_anchor_id,
                action="reject",
                note=req.note,
                created_at=now,
                action_id=decision.decision_id,
                actor=req.actor,
                snapshot_version=snapshot_version,
                snapshot_fingerprint=snapshot_fingerprint,
                snapshot_candidate_id=snapshot_candidate_id,
                decision_id=decision.decision_id,
                hint_presented=req.hint_presented,
                hint_text=node.player_check_hint,
            )
            node.human_decision_at = now
            node.human_decision_actor = req.actor or "人类导演"
            l2.slice_inspections.append(record)
            self._recompute_schedule(l2, time_budget)
            sync_budget_ledger(l2, time_budget, event_kind="checkpoint", source="slice_inspect:reject")
            if project_budget_blocked(l2, time_budget):
                await self._ensure_budget_adjudication(project_id, l2, time_budget)
            previous_status = l2.status
            if any(c.status == "open" for c in l2.adjudication_cases):
                l2.status = "AWAITING_ADJUDICATION"
            elif any(n.status == "awaiting_inspect" for n in l2.nodes):
                l2.status = "AWAITING_SLICE_INSPECT"
            else:
                l2.status = "AWAITING_RELEASE" if self._all_active_merged(l2) else "RUNNING"
            if previous_status == "PAUSED":
                l2.status = "PAUSED"
            self.event_bus.emit_event(
                project_id=project_id,
                layer="l2",
                kind="slice_rework_requested",
                actor="人类检验",
                title=f"切片「{node.title}」被退回返工",
                message=f"返工要求：{node.last_review_feedback}",
                payload={
                    "group_id": node.node_id,
                    "action": "reject",
                    "decision_id": decision.decision_id,
                    "snapshot_version": snapshot_version,
                },
            )
            # CON-05: downstream stale marks on L3 task records are committed in
            # the same DB transaction as the L2 rework state.
            saved_l2, _saved_l3 = self.projects.save_l2_l3_transaction(
                project_id,
                l2,
                l3,
                current_layer="l2",
                expected_l2_revision=base_revision,
                expected_l3_revision=base_l3_revision,
            )
            return saved_l2

        # micro_tweak -> 2-Stage Scope Guard + scoped MicroTweakOrder (TWK-01..04)
        tweak_text = req.tweak_request.strip()
        if not tweak_text:
            raise WorkbenchError(
                "VALIDATION_ERROR",
                layer="l2",
                meaning="发起单切片微调时请填写具体调整要求。",
            )
        bundle = l1.frozen_bundle
        decision_guard = await self._evaluate_scope_guard(
            project_id=project_id,
            execution_mode=row["execution_mode"],
            tweak_text=tweak_text,
            node=node,
            bundle=bundle,
            l2=l2,
            time_budget_minutes=time_budget,
        )
        if decision_guard.in_scope:
            # Validate explicit scope targets against the slice's authorized task scopes.
            allowed_disciplines = sorted({t.discipline for t in node.tasks})
            requested_disciplines = sorted({d for d in (req.target_disciplines or []) if d}) or sorted(
                {d for d in decision_guard.target_disciplines if d}
            )
            # TWK-02 / TWK-03: a micro-tweak must target an explicit, single
            # discipline that really belongs to the current slice; ambiguous or
            # multi-discipline requests are rejected instead of dirtying everything.
            unknown_disciplines = [d for d in requested_disciplines if d not in allowed_disciplines]
            if unknown_disciplines:
                raise WorkbenchError(
                    "VALIDATION_ERROR",
                    layer="l2",
                    meaning=f"目标工种 {unknown_disciplines} 不在切片「{node.title}」的现有任务范围内（允许：{allowed_disciplines}）。",
                    details={"group_id": node.node_id, "allowed_disciplines": allowed_disciplines},
                )
            if not requested_disciplines:
                raise WorkbenchError(
                    "VALIDATION_ERROR",
                    layer="l2",
                    meaning="无法确定微调的目标工种，请明确指定 target_disciplines 后再提交微调单。",
                    details={"group_id": node.node_id, "allowed_disciplines": allowed_disciplines},
                )
            if len(requested_disciplines) > 1:
                raise WorkbenchError(
                    "VALIDATION_ERROR",
                    layer="l2",
                    meaning=(
                        f"一次微调单只允许作用于单一目标工种（本次命中：{', '.join(requested_disciplines)}），"
                        "牵扯多工种的改动请拆分为独立微调单，或升级紧急裁决室。"
                    ),
                    details={"group_id": node.node_id, "target_disciplines": requested_disciplines},
                )
            tasks = [t for t in node.tasks if t.discipline in requested_disciplines]
            if not tasks:
                raise WorkbenchError(
                    "VALIDATION_ERROR",
                    layer="l2",
                    meaning=f"目标工种 {requested_disciplines} 在切片「{node.title}」内没有可微调的任务。",
                    details={"group_id": node.node_id, "allowed_disciplines": allowed_disciplines},
                )
            if not (req.target_files or req.target_asset_ids or req.target_disciplines) and not any(
                kw.lower() in tweak_text.lower() for kws in DISCIPLINE_KEYWORDS.values() for kw in kws
            ):
                raise WorkbenchError(
                    "VALIDATION_ERROR",
                    layer="l2",
                    meaning="微调要求过于含糊，无法确定目标工种/资产/文件范围，请明确指定调整对象。",
                    details={"group_id": node.node_id, "allowed_disciplines": allowed_disciplines},
                )
            target_disciplines = sorted({t.discipline for t in tasks})
            write_scopes: list[str] = []
            for t in tasks:
                for sc in t.write_scopes:
                    if sc not in write_scopes:
                        write_scopes.append(sc)
            if req.target_files:
                bad_files = [f for f in req.target_files if not self._scope_covers(f, write_scopes)]
                if bad_files:
                    raise WorkbenchError(
                        "VALIDATION_ERROR",
                        layer="l2",
                        meaning=f"请求微调的文件超出切片「{node.title}」的写入范围：{', '.join(bad_files)}。",
                        details={"invalid_files": bad_files, "allowed_scopes": write_scopes},
                    )
                target_files = list(dict.fromkeys(req.target_files))
            else:
                target_files = []
            allowed_assets = set(node.asset_ids)
            for t in tasks:
                allowed_assets.update(t.asset_ids)
            if req.target_asset_ids:
                bad_assets = [a for a in req.target_asset_ids if a not in allowed_assets]
                if bad_assets:
                    raise WorkbenchError(
                        "VALIDATION_ERROR",
                        layer="l2",
                        meaning=f"请求微调的资产不属于切片「{node.title}」：{', '.join(bad_assets)}。",
                        details={"invalid_assets": bad_assets, "allowed_assets": sorted(allowed_assets)},
                    )
                target_assets = list(dict.fromkeys(req.target_asset_ids))
            else:
                # TWK-02: never silently fall back to every asset of the slice —
                # bind the order to the assets of the targeted tasks only.
                target_assets = sorted({a for t in tasks for a in t.asset_ids})

        if decision_guard.in_scope:
            # ST-05: invalidate the slice's OLD approvals and every downstream
            # deliverable computed from it BEFORE recording the fresh tweak
            # decision, so the new human decision itself stays valid.
            self._propagate_staleness(
                project_id=project_id,
                l2=l2,
                l3=l3,
                seed_node_ids={node.node_id},
                reason=f"切片「{node.title}」微调：{decision_guard.reason}",
                # TWK-01/ST-05: only the targeted tasks of this slice are stale;
                # the other tasks keep their deliverables and approvals.
                l3_only_tasks={node.node_id: {t.task_id for t in tasks}},
            )
        human_decision = self.projects.record_decision(
            project_id,
            gate="slice_inspect",
            action="micro_tweak",
            target_kind="slice",
            target_id=node.node_id,
            object_version=str(snapshot_version),
            object_fingerprint=snapshot_fingerprint,
            spec_version=l2.spec_version,
            # TWK-06: the human's raw requirement is always kept verbatim as the
            # decision record note (never replaced by a free-form note).
            note=tweak_text,
            actor=req.actor,
            client_request_id=req.client_request_id,
        )
        l2.slice_inspections.append(
            SliceInspectRecord(
                record_id=f"insp_{uuid.uuid4().hex[:8]}",
                group_id=node.node_id,
                anchor_id=node.highlight_anchor_id,
                action="micro_tweak",
                note=tweak_text,
                scope_guard=decision_guard,
                created_at=utc_now_iso(),
                action_id=human_decision.decision_id,
                actor=req.actor,
                snapshot_version=snapshot_version,
                snapshot_fingerprint=snapshot_fingerprint,
                snapshot_candidate_id=snapshot_candidate_id,
                decision_id=human_decision.decision_id,
                hint_presented=req.hint_presented,
                hint_text=node.player_check_hint,
            )
        )

        if not decision_guard.in_scope:
            # 越界微调被拦截，升级到紧急裁决室；不创建可执行订单。
            await self._open_adjudication_case(
                project_id=project_id,
                l2=l2,
                trigger="scope_guard_violation",
                title=f"切片微调越界：{node.title}",
                problem_statement=f"微调请求「{tweak_text}」未通过 Scope Guard：{decision_guard.reason}",
                target_group_id=node.node_id,
                time_budget_minutes=time_budget,
            )
            return self.projects.save_l2(project_id, l2, expected_revision=base_revision)

        order = MicroTweakOrder(
            order_id=f"tw_{uuid.uuid4().hex[:10]}",
            project_id=project_id,
            group_id=node.node_id,
            requirement_id=f"twreq_{uuid.uuid4().hex[:10]}",
            raw_requirement=tweak_text,
            spec_version=l2.spec_version,
            revision_id=l2.current_revision_id,
            snapshot_version=snapshot_version,
            snapshot_fingerprint=snapshot_fingerprint,
            snapshot_candidate_id=snapshot_candidate_id,
            target_disciplines=target_disciplines,
            target_task_ids=[t.task_id for t in tasks],
            target_asset_ids=target_assets,
            target_files=target_files,
            write_scopes=write_scopes,
            reason=decision_guard.reason,
            actor=req.actor or "人类导演",
            status="issued",
            created_at=utc_now_iso(),
            decision_id=human_decision.decision_id,
        )
        l2.micro_tweak_orders.append(order)
        # TWK-06: raw requirement is merged (verbatim, untruncated) into the
        # targeted tasks' generation prompt summary and review/acceptance basis,
        # while the original acceptance clauses are preserved.
        tweak_clause = f"微调要求（{order.order_id}）：{tweak_text}"
        for t in tasks:
            t.requirement_summary = self._append_requirement_note(
                t.requirement_summary, f"[微调要求 {order.order_id}] {tweak_text}"
            )
            if tweak_clause not in t.acceptance_clauses:
                t.acceptance_clauses = [*t.acceptance_clauses, tweak_clause]
            t.requirement_source = f"micro_tweak:{order.order_id}"
            t.source_spec_version = l2.spec_version
            t.source_revision_id = l2.current_revision_id
            t.execution_mode = "micro_tweak"
        # The raw tweak requirement and its clause are part of the frozen slice
        # contract: the digest/version must change with this substantive edit.
        node.slice_contract = self._freeze_slice_contract(
            l2, node, bundle, node.tasks, order.created_at,
            self._project_audio_paths(project_id, l3),
        )
        node.status = "dirty"
        node.execution_mode = "micro_tweak"
        node.open_tweak_order_id = order.order_id
        node.last_review_feedback = ""
        node.human_outcome = "none"
        node.human_decision_at = ""
        node.human_decision_actor = ""
        if node.is_pilot_slice:
            l2.pilot_gate_passed = False
        self._recompute_schedule(l2, time_budget)
        sync_budget_ledger(
            l2,
            time_budget,
            event_kind="checkpoint",
            source="slice_micro_tweak",
            note=f"微调订单 {order.order_id}：{decision_guard.reason}",
        )
        if project_budget_blocked(l2, time_budget):
            await self._ensure_budget_adjudication(project_id, l2, time_budget)
        if any(c.status == "open" for c in l2.adjudication_cases):
            l2.status = "AWAITING_ADJUDICATION"
        elif any(n.status == "awaiting_inspect" for n in l2.nodes):
            l2.status = "AWAITING_SLICE_INSPECT"
        elif l2.status == "PAUSED":
            l2.status = "PAUSED"
        else:
            l2.status = "RUNNING"
        code_note = (
            "程序代码零返工，仅按原 asset_id 热替换。"
            if "system" not in decision_guard.target_disciplines
            else "仅限当前切片局部返工，未受影响任务保留。"
        )
        self.event_bus.emit_event(
            project_id=project_id,
            layer="l2",
            kind="slice_micro_tweak_accepted",
            actor="Scope Guard",
            title=f"微调已放行：{node.title}",
            message=(
                f"目标工种：{', '.join(decision_guard.target_disciplines)}（预计 +{decision_guard.est_rework_minutes:.1f} 分钟）。{code_note}"
            ),
            payload={
                "group_id": node.node_id,
                "target_disciplines": decision_guard.target_disciplines,
                "est_rework_minutes": decision_guard.est_rework_minutes,
                "order_id": order.order_id,
                "decision_id": human_decision.decision_id,
            },
        )
        saved_l2, _saved_l3 = self.projects.save_l2_l3_transaction(
            project_id,
            l2,
            l3,
            current_layer="l2",
            expected_l2_revision=base_revision,
            expected_l3_revision=base_l3_revision,
        )
        return saved_l2

    @staticmethod
    def _scope_covers(rel_path: str, patterns: list[str]) -> bool:
        import fnmatch as _fnmatch

        norm = rel_path.replace("\\", "/").strip()
        while norm.startswith("./"):
            norm = norm[2:]
        if not norm or norm.startswith("/") or ".." in norm.split("/"):
            return False
        for raw in patterns:
            pat = raw.replace("\\", "/").strip()
            if pat.endswith("/**"):
                prefix = pat[:-3].rstrip("/")
                if norm == prefix or norm.startswith(prefix + "/"):
                    return True
            elif pat.endswith("/"):
                if norm.startswith(pat):
                    return True
            elif _fnmatch.fnmatch(norm, pat) or norm == pat:
                return True
        return False

    @staticmethod
    def _latest_candidate_id(l3: Any, group_id: str) -> str:
        best: tuple[int, str] = (0, "")
        tasks = l3.tasks.values() if isinstance(l3.tasks, dict) else l3.tasks
        for rec in tasks:
            if rec.group_id != group_id:
                continue
            ver = int(getattr(rec, "candidate_version", 0) or 0)
            cid = str(getattr(rec, "candidate_id", "") or "")
            if cid and ver >= best[0]:
                best = (ver, cid)
        if best[1]:
            return best[1]
        return ""

    @staticmethod
    def _latest_candidate_fingerprint(l3: Any, group_id: str) -> str:
        best: tuple[int, str] = (0, "")
        tasks = l3.tasks.values() if isinstance(l3.tasks, dict) else l3.tasks
        for rec in tasks:
            if rec.group_id != group_id:
                continue
            ver = int(getattr(rec, "candidate_version", 0) or 0)
            fp = str(getattr(rec, "candidate_fingerprint", "") or getattr(rec, "approved_candidate_fingerprint", "") or "")
            if fp and ver >= best[0]:
                best = (ver, fp)
        return best[1]

    # ---- 4-in-1 Emergency Adjudication Room ----

    async def open_adjudication(
        self,
        project_id: str,
        req: L2OpenAdjudicationRequest,
    ) -> L2State:
        async with self.locks.exclusive_job(
            project_id=project_id,
            layer="l2",
            operation="发起紧急裁决",
            actor="紧急裁决室",
        ):
            row, l1, l2, l3 = self.projects.load_all(project_id)
            base_revision = l2.revision
            time_budget = float(row["time_budget_minutes"])
            if req.client_request_id and self.projects.find_decision_by_request(project_id, req.client_request_id) is not None:
                project_open_adjudication_options(l2, l1.frozen_bundle, l3.receipts)
                return l2
            if req.expected_revision is not None and int(req.expected_revision) != int(l2.revision):
                raise WorkbenchError("STATE_CONFLICT", layer="l2", meaning="项目状态已变化，请刷新后重试。")
            # HUM-05 / BUD-06: the project only ever holds ONE open adjudication.
            if any(c.status == "open" for c in l2.adjudication_cases):
                l2.status = "AWAITING_ADJUDICATION"
                if project_budget_blocked(l2, time_budget):
                    await self._ensure_budget_adjudication(project_id, l2, time_budget)
                project_open_adjudication_options(l2, l1.frozen_bundle, l3.receipts)
                return self.projects.save_l2(project_id, l2, expected_revision=base_revision)
            await self._open_adjudication_case(
                project_id=project_id,
                l2=l2,
                trigger=req.trigger,
                title=req.title,
                problem_statement=req.problem_statement,
                target_group_id=req.target_group_id,
                time_budget_minutes=time_budget,
            )
            l2.status = "AWAITING_ADJUDICATION"
            self.projects.record_decision(
                project_id,
                gate="adjudication",
                action="opened",
                target_kind="project",
                target_id=project_id,
                spec_version=l2.spec_version,
                note=req.problem_statement,
                actor="紧急裁决室",
                client_request_id=req.client_request_id,
            )
            return self.projects.save_l2(project_id, l2, expected_revision=base_revision)

    async def decide_adjudication(
        self,
        project_id: str,
        case_id: str,
        req: L2AdjudicationDecideRequest,
    ) -> L2State:
        async with self.locks.exclusive_job(
            project_id=project_id,
            layer="l2",
            operation="应用紧急裁决",
            actor=req.director_name or "紧急裁决室",
        ):
            return await self._apply_adjudication_decision(project_id, case_id, req)

    async def _apply_adjudication_decision(
        self,
        project_id: str,
        case_id: str,
        req: L2AdjudicationDecideRequest,
    ) -> L2State:
        row, l1, l2, l3 = self.projects.load_all(project_id)
        base_revision = l2.revision
        base_l3_revision = l3.revision
        time_budget = float(row["time_budget_minutes"])
        project_open_adjudication_options(l2, l1.frozen_bundle, l3.receipts)
        # CON-06: identical retry with the same client_request_id returns the
        # original result even when expected_revision is stale after the commit.
        if req.client_request_id:
            existing = self.projects.find_decision_by_request(project_id, req.client_request_id)
            if existing is not None:
                return l2
        if req.expected_revision is not None and int(req.expected_revision) != int(l2.revision):
            raise WorkbenchError("STATE_CONFLICT", layer="l2", meaning="项目状态已变化，请刷新后重试。")
        case = next((c for c in l2.adjudication_cases if c.case_id == case_id), None)
        if case is None:
            raise WorkbenchError("INVALID_STATE", layer="l2", meaning=f"未找到紧急裁决案件 {case_id}。")
        if case.status != "open":
            raise WorkbenchError("INVALID_STATE", layer="l2", meaning=f"裁决案件 {case_id} 已完成处理，不能重复拍板。")
        option = next((o for o in case.options if o.option_id == req.option_id), None)
        if option is None:
            raise WorkbenchError("VALIDATION_ERROR", layer="l2", meaning=f"无效的裁决方案编号：{req.option_id}")
        note = req.decision_note.strip()

        # HUM-06 / BUD-05: no silent assumption of budget or revision text.
        if req.option_id == "D_add_budget" and not req.unlimited:
            if req.authorized_extra_minutes is None or req.authorized_extra_minutes <= 0:
                raise WorkbenchError(
                    "VALIDATION_ERROR",
                    layer="l2",
                    meaning="方案 D 必须由人类明确填写大于 0 的追加预算（authorized_extra_minutes），或勾选不限额（unlimited）。",
                )
        if req.option_id in ("B_revise_spec", "C_scope_tradeoff") and not note:
            raise WorkbenchError(
                "VALIDATION_ERROR",
                layer="l2",
                meaning="受控改案必须在裁决批注中写明修订要求和验收标准。",
            )

        node_map = {n.node_id: n for n in l2.nodes}
        now = utc_now_iso()
        plan_was_approved = bool(l2.plan_approved_at or l2.plan_approval_spec_version)
        stale_reason = f"裁决 {case_id} 选择 {req.option_id}：需按新范围/新版本重做或复审。"
        touched_node_ids: set[str] = set()
        l3_dirty_node_ids: set[str] = set()
        decision_action = req.option_id
        revision_event: dict[str, Any] | None = None
        decision_invalidations: dict[str, str] = {}

        if req.option_id == "A_workaround":
            for nid in option.dirty_node_ids:
                node = node_map.get(nid)
                if node is None or node.status == "cut":
                    continue
                node.status = "dirty"
                if option.workaround_mode:
                    node.requirement_summary = self._append_requirement_note(
                        node.requirement_summary, f"[绕行方案] {note or option.description}"
                    )
                    node.human_outcome = "workaround"
                node.human_decision_at = now
                node.human_decision_actor = req.director_name
                touched_node_ids.add(nid)
                l3_dirty_node_ids.add(nid)

        elif req.option_id in ("B_revise_spec", "C_scope_tradeoff"):
            revision_note = note
            if req.option_id == "C_scope_tradeoff":
                # The selected cut list is already authorized separately.
                # Pass only the director's concrete revision to L1.
                for nid in option.cut_node_ids:
                    node = node_map.get(nid)
                    if node is None:
                        continue
                    node.status = "cut"
                    touched_node_ids.add(nid)
                    l3_dirty_node_ids.add(nid)
            prev_l1_for_rollback = l1.model_copy(deep=True)
            prev_snapshot_for_rollback = (
                l1.frozen_bundle.snapshot_dir if l1.frozen_bundle else ""
            )
            target = node_map.get(case.target_group_id)
            affected_req_ids: list[str] = []
            if target is not None:
                known_req_ids = self._bundle_reqs_by_id(l1.frozen_bundle)
                for rid in target.req_ids:
                    if rid in known_req_ids and rid not in affected_req_ids:
                        affected_req_ids.append(rid)
            if not affected_req_ids:
                raise WorkbenchError(
                    "VALIDATION_ERROR",
                    layer="l2",
                    meaning="目标切片没有可修订的需求条目，无法执行受控改案。",
                )
            (
                rev_result,
                bundle,
                scenarios,
                dirty_ids,
                reused_merged_ids,
                task_updates,
                order,
            ) = await self._apply_controlled_revision_to_l2(
                project_id=project_id,
                row=row,
                l1=l1,
                l2=l2,
                case=case,
                target=target,
                affected_req_ids=affected_req_ids,
                note=revision_note,
                actor=req.director_name,
                now=now,
            )
            new_version = bundle.spec_version
            new_sha = bundle.canonical_sha256
            revision_id = f"rev_{case.case_id}_{new_version}"
            # The revision succeeded in L1 and every downstream validation passed:
            # commit the new L2 state in one consistent step.
            order.status = "applied"
            order.applied_at = now
            case.revision_order = order
            old_version = l2.spec_version or (l1.frozen_bundle.spec_version if l1.frozen_bundle else "")
            old_sha = l2.spec_sha256 or (l1.frozen_bundle.canonical_sha256 if l1.frozen_bundle else "")
            l2.spec_version = new_version
            l2.spec_sha256 = new_sha
            l2.acceptance_scenarios = scenarios
            registered_audio = self._project_audio_paths(project_id, l3)
            if not plan_was_approved:
                l2.plan_approved_at = ""
                l2.plan_approved_by = ""
                l2.plan_approval_spec_version = ""
                l2.auto_approved_plan = False
            for nid in dirty_ids:
                node = node_map.get(nid)
                if node is None or node.status == "cut":
                    continue
                tasks = task_updates.get(nid)
                if tasks:
                    node.tasks = tasks
                for t in node.tasks:
                    t.source_spec_version = new_version
                    t.source_revision_id = revision_id
                node.source_spec_version = new_version
                node.source_revision_id = revision_id
                # REV-04: refresh the node requirement summary from the new bundle
                # so downstream prompts/tests see the new requirement text in full.
                self._refresh_node_requirement_summary(node, bundle)
                if node.status in ("merged", "awaiting_inspect", "blocked"):
                    node.status = "dirty"
                elif node.status in ("ready",):
                    node.status = "dirty"
                node.stale = True
                node.stale_reason = stale_reason
                node.stale_since = node.stale_since or now
                # REV-08: a spec revision only means new requirements take
                # effect; any earlier human approval/acceptance of this node
                # must not be carried over as a pass for the changed work.
                node.human_outcome = "none"
                node.human_decision_at = ""
                node.human_decision_actor = ""
                node.last_review_feedback = ""
                node.merged_artifact_version = 0
                node.merged_candidate_id = ""
                node.merged_candidate_fingerprint = ""
                node.merged_candidate_version = 0
                if node.kind == "pilot_slice":
                    l2.pilot_gate_passed = False
                touched_node_ids.add(nid)
                l3_dirty_node_ids.add(nid)
            # Revision may rebuild art tasks from L1 references. Re-apply the
            # global single-producer rule before freezing, then freeze every
            # dirty/affected node against the new spec/revision.
            normalized_reuse = self._normalize_shared_art_asset_ownership(l2.nodes)
            refreeze_ids = {
                nid for nid in (
                    set(dirty_ids) | {item["reused_by_node_id"] for item in normalized_reuse}
                )
                if nid in node_map and node_map[nid].status != "cut"
            }
            for item in normalized_reuse:
                l3_dirty_node_ids.add(item["reused_by_node_id"])
                touched_node_ids.add(item["reused_by_node_id"])
            for nid in refreeze_ids:
                node = node_map[nid]
                node.slice_contract = self._freeze_slice_contract(
                    l2, node, bundle, node.tasks, now, registered_audio,
                )
            # Affected merged nodes are re-executed; untouched merged nodes stay merged.
            self._mark_l3_records_stale(l3, l3_dirty_node_ids, stale_reason, now)
            if l3_dirty_node_ids:
                l3.spec_version = new_version
                l3.revision_id = revision_id
            revision_reason = f"受控改案升至 {new_version}：{revision_note[:80]}"
            for decision in self.projects.list_decisions(project_id):
                if decision.invalidated:
                    continue
                if decision.gate == "plan_approval":
                    decision_invalidations[decision.decision_id] = f"{revision_reason}，旧排期批准失效"
                elif (
                    decision.gate in ("slice_inspect", "manual_review")
                    and decision.target_id in l3_dirty_node_ids
                    or decision.gate == "gate_release" and l3_dirty_node_ids
                ):
                    decision_invalidations[decision.decision_id] = revision_reason
            invalidated_ids = list(decision_invalidations)
            saved_minutes = round(sum(node_map[nid].est_minutes for nid in reused_merged_ids if nid in node_map), 2)
            preserved = [n.node_id for n in l2.nodes if n.status == "merged" and n.node_id not in set(dirty_ids)]
            affected_tasks = [t.task_id for nid in dirty_ids if nid in node_map for t in node_map[nid].tasks]
            diff_summary = [
                f"策划包版本 {old_version} -> {new_version}",
                f"受影响需求：{', '.join(affected_req_ids)}",
                f"受影响节点：{', '.join(dirty_ids) or '无'}",
                f"复用已合流切片：{', '.join(reused_merged_ids) or '无'}",
            ]
            revision_record = RevisionRecord(
                    revision_id=revision_id,
                    project_id=project_id,
                    previous_spec_version=old_version,
                    new_spec_version=new_version,
                    previous_spec_sha256=old_sha,
                    new_spec_sha256=new_sha,
                    reason=revision_note,
                    diff_summary=diff_summary,
                    affected_req_ids=list(affected_req_ids),
                    affected_node_ids=list(dirty_ids),
                    affected_task_ids=affected_tasks,
                    affected_asset_ids=[],
                    preserved_deliverables=preserved,
                    invalidated_decisions=invalidated_ids,
                    invalidated_scope=[f"spec:{old_version}->{new_version}", *sorted(l3_dirty_node_ids)],
                    reestimated_total_minutes=0.0,
                    elapsed_minutes_before=round(sum(n.actual_minutes for n in l2.nodes), 2),
                    case_id=case.case_id,
                    actor=req.director_name,
                    status="applied",
                    applied_at=now,
            )
            order.revision_id = revision_record.revision_id
            l2.current_revision_id = revision_record.revision_id
            l2.revisions.append(revision_record)
            l2.reuse_ledger.append(
                ReuseLedgerItem(
                    spec_version=new_version,
                    adjudication_case_id=case.case_id,
                    dirty_node_ids=list(dirty_ids),
                    reused_node_ids=list(reused_merged_ids),
                    saved_minutes=saved_minutes,
                    created_at=now,
                )
            )
            # REV-07/CON-05: emit only after the cross-layer commit succeeds.
            revision_event = {
                "old_version": old_version,
                "new_version": new_version,
                "case_id": case.case_id,
                "affected_req_ids": list(affected_req_ids),
                "dirty_ids": list(dirty_ids),
                "reused_merged_ids": list(reused_merged_ids),
                "invalidated_ids": list(invalidated_ids),
            }

        elif req.option_id == "D_add_budget":
            ledger = ensure_budget_ledger(l2, time_budget)
            authorize_budget(
                l2,
                time_budget,
                extra_minutes=req.authorized_extra_minutes,
                unlimited=bool(req.unlimited),
                note=note,
                case_id=case.case_id,
                option_id=req.option_id,
                source=f"adjudication:{case.case_id}",
            )
            sync_budget_ledger(l2, time_budget)
            blocked_node = node_map.get(case.target_group_id)
            if case.trigger == "l3_circuit_breaker" and blocked_node and blocked_node.status == "blocked":
                blocked_node.status = "dirty"
                touched_node_ids.add(blocked_node.node_id)

        # BUD-02 / BUD-04 / BUD-05: for A/B/C the human chose an option whose
        # quantified bill already states the projected total and the authorized
        # total (``new_authorized_minutes``). Recording that real amount is a
        # single decision, not a silent re-ask; anything beyond the displayed
        # bill still requires a fresh explicit human decision below.
        if (
            req.option_id in ("A_workaround", "B_revise_spec", "C_scope_tradeoff")
            and option.new_authorized_minutes is not None
            and not req.unlimited
            and not (revision_event is not None and not plan_was_approved)
        ):
            ledger_now = ensure_budget_ledger(l2, time_budget)
            sync_budget_ledger(l2, time_budget)
            limit_now = ledger_now.effective_authorized()
            target_total = float(option.new_authorized_minutes)
            if limit_now is not None and target_total > limit_now:
                authorize_budget(
                    l2,
                    time_budget,
                    target_total_minutes=target_total,
                    note=(
                        f"裁决 {case.case_id} 选择 {req.option_id}：按所选项账单授权总耗时至 "
                        f"{target_total:.1f} 分钟（预计新增 "
                        f"{max(0.0, target_total - (limit_now or 0.0)):.1f} 分钟）。"
                    ),
                    case_id=case.case_id,
                    option_id=req.option_id,
                    source=f"adjudication:{case.case_id}",
                )
                sync_budget_ledger(l2, time_budget)

        case.status = "resolved"
        case.chosen_option_id = req.option_id
        case.decision_note = note
        case.resolved_at = now
        case.last_updated_at = now
        case.decided_by = req.director_name

        decision = self.projects.record_decision(
            project_id,
            gate="adjudication",
            action=decision_action,
            target_kind="project",
            target_id=project_id,
            object_version=l2.spec_version,
            spec_version=l2.spec_version,
            note=note,
            actor=req.director_name,
            client_request_id=req.client_request_id,
            persist=revision_event is None,
        )
        case.decision_id = decision.decision_id

        if l3.status != "IDLE" and req.option_id not in ("D_add_budget", "E_pause_or_stop"):
            self._unlock_ready_nodes(l2)
        self._recompute_schedule(l2, time_budget)
        sync_budget_ledger(l2, time_budget)

        budget_blocked = project_budget_blocked(l2, time_budget) and req.option_id != "E_pause_or_stop"
        if req.option_id == "E_pause_or_stop":
            l2.status = "PAUSED"
        elif revision_event is not None and not plan_was_approved:
            # BUD-06 / ST-02: the revised plan is a new plan. It returns to the
            # plan approval gate (which shows the new projection and confirms
            # the budget as part of approval) instead of stacking another
            # same-reason budget case on top of a fresh decision.
            l2.status = "AWAITING_PLAN_APPROVAL"
        elif budget_blocked:
            # Recorded authorizations (if any) still do not cover the projected
            # total: stay frozen and require a new explicit human decision
            # (BUD-05: never auto-grant more minutes).
            await self._ensure_budget_adjudication(project_id, l2, time_budget)
        elif any(c.status == "open" for c in l2.adjudication_cases):
            l2.status = "AWAITING_ADJUDICATION"
        elif self._all_active_merged(l2):
            l2.status = "AWAITING_RELEASE"
        elif not plan_was_approved and l3.status == "IDLE":
            l2.status = "AWAITING_PLAN_APPROVAL"
        else:
            l2.status = "RUNNING"

        decision_summary = f"案件「{case.title}」已按 {req.option_id} 执行。"
        if revision_event is not None and l2.reuse_ledger:
            ledger_item = l2.reuse_ledger[-1]
            decision_summary += (
                f"已受控升版至 {l2.spec_version}，复用 {len(ledger_item.reused_node_ids)} 个已合流切片，"
                f"节省 {ledger_item.saved_minutes:.1f} 分钟。"
            )
        if req.option_id == "D_add_budget":
            led = ensure_budget_ledger(l2, time_budget)
            decision_summary += (
                f"已追加授权：当前授权 {'不限时' if led.unlimited_authorized else f'{led.effective_authorized() or 0.0:.1f} 分钟'}。"
            )
        if req.option_id == "E_pause_or_stop":
            decision_summary += "已暂停全部新波次派发，已合流产物与工作区检查点完整保留。"
        if l2.status == "AWAITING_PLAN_APPROVAL":
            decision_summary += "新版策划包/排期需经人类在门禁 2 再次批准后才能继续。"
        elif l2.status == "RUNNING":
            decision_summary += "已恢复波次调度。"
        elif l2.status == "AWAITING_ADJUDICATION":
            decision_summary += "仍存在未批准的时间超支，已继续冻结并开启新裁决。"

        # CON-05: A/B/C cross-layer stale marks (and revision version) are
        # committed together with L2 in one DB transaction.
        cross_layer = revision_event is not None or bool(l3_dirty_node_ids) and req.option_id in (
            "A_workaround",
            "B_revise_spec",
            "C_scope_tradeoff",
        )
        try:
            if cross_layer:
                saved_l2, _saved_l3 = self.projects.save_l2_l3_transaction(
                    project_id,
                    l2,
                    l3,
                    current_layer="l3",
                    expected_l2_revision=base_revision,
                    expected_l3_revision=base_l3_revision,
                    decision=decision if revision_event is not None else None,
                    decision_invalidations=decision_invalidations,
                )
            else:
                saved_l2 = self.projects.save_l2(
                    project_id, l2, expected_revision=base_revision
                )
        except Exception:
            # REV-07: the final commit failed -> the frozen L1 bundle must not
            # advance ahead of L2; roll it back so the case can be retried.
            if revision_event is not None:
                self._restore_l1_after_failed_revision(
                    project_id, prev_l1_for_rollback, prev_snapshot_for_rollback
                )
            raise
        if revision_event is not None:
            self.event_bus.emit_event(
                project_id=project_id,
                layer="l2",
                kind="controlled_revision_applied",
                actor="紧急裁决室",
                title=f"受控改案已生效：{revision_event['old_version']} -> {revision_event['new_version']}",
                message=(
                    f"受控改案单 {revision_event['case_id']} 已应用：受影响需求 "
                    f"{len(revision_event['affected_req_ids'])} 项，"
                    f"标脏节点 {len(revision_event['dirty_ids'])} 个，"
                    f"复用已合流切片 {len(revision_event['reused_merged_ids'])} 个。"
                ),
                payload={
                    "case_id": revision_event["case_id"],
                    "previous_spec_version": revision_event["old_version"],
                    "spec_version": revision_event["new_version"],
                    "affected_req_ids": revision_event["affected_req_ids"],
                    "dirty_node_ids": revision_event["dirty_ids"],
                    "reused_node_ids": revision_event["reused_merged_ids"],
                    "invalidated_decision_ids": revision_event["invalidated_ids"],
                },
            )
        self.event_bus.emit_event(
            project_id=project_id,
            layer="l2",
            kind="adjudication_resolved",
            actor=req.director_name,
            title=f"裁决已拍板：{option.title}",
            message=decision_summary,
            payload={
                "case_id": case.case_id,
                "chosen_option_id": req.option_id,
                "spec_version": saved_l2.spec_version,
                "decision_id": decision.decision_id,
                "dirty_node_ids": sorted(touched_node_ids),
            },
        )
        return saved_l2

    @staticmethod
    def _append_requirement_note(summary: str, note: str) -> str:
        if not note:
            return summary
        if note in summary:
            return summary
        return f"{summary}\n{note}" if summary else note

    def _record_micro_tweak_results(
        self, l2: L2State, node: Any, receipt: Any, l3: Any
    ) -> None:
        """TWK-07/TWK-08: bind fulfilled micro-tweak orders to the new candidate.

        Only a merge receipt that lists the order proves it was executed against
        the current snapshot; only then does the order become ``applied`` with a
        traceable resulting candidate.  Issuing an order never counts as done.
        """
        merged_ids = [
            str(oid)
            for oid in (getattr(receipt, "micro_tweak_order_ids", []) or [])
            if oid
        ]
        if not merged_ids:
            return
        l3_tasks = l3.tasks.values() if isinstance(l3.tasks, dict) else l3.tasks
        merged_id_set = set(getattr(receipt, "merged_candidate_ids", []) or [])
        best_cid = str(next(iter(merged_id_set), "") or "")
        best_ver = 0
        best_fp = ""
        for rec in l3_tasks:
            cid = str(getattr(rec, "candidate_id", "") or "")
            if not cid or (merged_id_set and cid not in merged_id_set):
                continue
            ver = int(getattr(rec, "candidate_version", 0) or 0)
            if ver >= best_ver:
                best_ver = ver
                best_cid = cid
                best_fp = str(getattr(rec, "candidate_fingerprint", "") or "")
        if not best_cid:
            best_cid = self._latest_candidate_id(l3, node.node_id)
        if not best_ver and getattr(receipt, "task_versions", None):
            best_ver = max(int(v) for v in receipt.task_versions.values())
        if not best_ver:
            best_ver = int(
                getattr(receipt, "artifact_version", 0)
                or getattr(receipt, "snapshot_version", 0)
                or 1
            )
        fp = (
            best_fp
            or node.merged_candidate_fingerprint
            or getattr(receipt, "workspace_fingerprint", "")
            or self._latest_candidate_fingerprint(l3, node.node_id)
        )
        now = getattr(receipt, "completed_at", "") or utc_now_iso()
        for order in l2.micro_tweak_orders:
            if order.order_id not in merged_ids:
                continue
            order.status = "applied"
            order.result_classification = "changed_in_scope"
            order.result_summary = (
                f"微调单已在新的合流回执中履行，产出候选 {best_cid or '（无候选 ID）'}（r{best_ver}），"
                "必须重新人工验收后才算通过。"
            )
            order.resulting_candidate_id = best_cid
            order.resulting_candidate_version = best_ver
            order.resulting_candidate_fingerprint = fp
            order.completed_at = now
            if order.order_id not in l2.applied_micro_tweak_order_ids:
                l2.applied_micro_tweak_order_ids.append(order.order_id)
        if node.open_tweak_order_id in merged_ids:
            node.open_tweak_order_id = ""
            node.execution_mode = "standard"

    @staticmethod
    def _mark_l3_records_stale(
        l3: Any,
        node_ids: set[str],
        reason: str,
        now: str,
        only_tasks: dict[str, set[str]] | None = None,
    ) -> None:
        if l3 is None or not node_ids:
            return
        for rec in l3.tasks.values():
            if rec.group_id in node_ids and rec.status != "pending":
                if only_tasks and rec.group_id in only_tasks and rec.task_id not in only_tasks[rec.group_id]:
                    continue
                rec.stale = True
                rec.stale_reason = reason
                rec.stale_since = rec.stale_since or now
                if rec.review_status in ("approved", "awaiting"):
                    rec.review_status = "stale"

    def _restore_l1_after_failed_revision(self, project_id: str, prev_l1: Any, prev_snapshot_dir: str) -> None:
        """Rollback the L1 frozen bundle when a controlled revision fails downstream."""
        try:
            current_row, current_l1, _, _ = self.projects.load_all(project_id)
            current_snapshot = current_l1.frozen_bundle.snapshot_dir if current_l1.frozen_bundle else ""
            # Only restore when the failed attempt actually changed the persisted L1.
            if current_l1.frozen_bundle is not None:
                cur_ver = current_l1.frozen_bundle.spec_version
                prev_ver = prev_l1.frozen_bundle.spec_version if prev_l1.frozen_bundle else ""
                cur_sha = current_l1.frozen_bundle.canonical_sha256
                prev_sha = prev_l1.frozen_bundle.canonical_sha256 if prev_l1.frozen_bundle else ""
                if cur_ver != prev_ver or cur_sha != prev_sha:
                    self.projects.save_l1(
                        project_id,
                        prev_l1,
                        current_layer="l2",
                        expected_revision=current_l1.revision,
                    )
                    if current_snapshot and current_snapshot != prev_snapshot_dir:
                        import shutil

                        shutil.rmtree(current_snapshot, ignore_errors=True)
        except Exception:  # pragma: no cover - best effort rollback
            pass

    async def _apply_controlled_revision_to_l2(
        self,
        *,
        project_id: str,
        row: dict[str, Any],
        l1: Any,
        l2: L2State,
        case: AdjudicationCase,
        target: TaskGraphNode | None,
        affected_req_ids: list[str],
        note: str,
        actor: str,
        now: str,
    ) -> tuple[Any, Any, list[AcceptanceScenario], list[str], list[str], dict[str, list[TaskSpec] | None], ControlledRevisionOrder]:
        """REV-01..07: apply a controlled revision atomically with rollback.

        L1 stays the single source of truth for the frozen plan bundle. If any
        L2-side validation (requirement unchanged, scenario self-check, task
        re-derivation, write-scope exclusivity) fails, the L1 snapshot is rolled
        back and no partial new-version state is left behind.
        """
        node_map = {n.node_id: n for n in l2.nodes}
        base_version = l2.spec_version or (l1.frozen_bundle.spec_version if l1.frozen_bundle else "v1.0.0")
        prev_sha = l2.spec_sha256 or (l1.frozen_bundle.canonical_sha256 if l1.frozen_bundle else "")
        prev_l1 = l1.model_copy(deep=True)
        prev_snapshot_dir = l1.frozen_bundle.snapshot_dir if l1.frozen_bundle else ""
        order = ControlledRevisionOrder(
            adjudication_case_id=case.case_id,
            base_spec_version=base_version,
            previous_spec_version=base_version,
            trigger=case.trigger,
            problem_statement=case.problem_statement,
            revision_requirement=note,
            affected_req_ids=list(affected_req_ids),
            situation_summary=(
                f"已完成 {case.snapshot.completed_slices}/{case.snapshot.total_slices} 切片，"
                f"已耗时 {case.snapshot.elapsed_minutes:.1f} 分钟，"
                f"可复用 {len(case.snapshot.reusable_merged_slices)} 个切片。"
            ),
            issued_at=now,
            actor=actor,
            base_spec_sha256=prev_sha,
        )
        l1_req = L1ApplyRevisionRequest(
            adjudication_case_id=case.case_id,
            base_spec_version=base_version,
            revision_summary=note,
            revision_requirement=note,
            raw_requirement=note,
            affected_req_ids=list(affected_req_ids),
            director_name=actor,
        )
        rev_result = None
        try:
            rev_result = self.l1_engine.apply_controlled_revision(project_id, l1_req)
            if inspect.isawaitable(rev_result):
                rev_result = await rev_result
        except WorkbenchError:
            self._restore_l1_after_failed_revision(project_id, prev_l1, prev_snapshot_dir)
            raise
        except Exception as exc:
            self._restore_l1_after_failed_revision(project_id, prev_l1, prev_snapshot_dir)
            raise WorkbenchError(
                "L2_REVISION_FAILED", layer="l2", meaning=f"受控改案失败，已回滚策划包版本：{exc}"
            ) from exc
        if rev_result is None or getattr(rev_result, "frozen_bundle", None) is None:
            self._restore_l1_after_failed_revision(project_id, prev_l1, prev_snapshot_dir)
            raise WorkbenchError("L2_REVISION_FAILED", layer="l2", meaning="受控改案未生成新的封存策划包，已回滚。")
        bundle = rev_result.frozen_bundle
        new_version = bundle.spec_version
        new_sha = bundle.canonical_sha256
        try:
            if new_version == base_version or (prev_sha and new_sha == prev_sha):
                raise WorkbenchError(
                    "L2_REVISION_REJECTED",
                    layer="l2",
                    meaning="模型没有修改任何可受理的需求标题、描述或验收标准，本次裁决未提交。",
                    action="请在批注中写清要改的需求、具体改法和改完后的验收标准。"
                    f"本次可修订的需求编号为 {'、'.join(affected_req_ids)}。",
                    details={
                        "reason": "no_effective_change",
                        "adjudication_case_id": case.case_id,
                        "target_group_id": case.target_group_id,
                        "affected_req_ids": affected_req_ids,
                        "base_spec_version": base_version,
                    },
                )
            # REV-03: the new version is immutable and no longer equals the old one.
            raw_scenarios = await self._generate_acceptance_scenarios(
                project_id=project_id,
                execution_mode=row["execution_mode"],
                bundle=bundle,
            )
            scenarios = self._ensure_revision_scenario_coverage(bundle, list(raw_scenarios), affected_req_ids)
            scenarios = self_check_acceptance_scenarios(scenarios, self._collect_req_texts(bundle))
            if any(not s.self_check_passed for s in scenarios):
                raise WorkbenchError(
                    "L2_REVISION_REJECTED",
                    layer="l2",
                    meaning="改案后的验收场景自检未通过，已拒绝本次受控改案并回滚策划包。",
                )
            seed_ids: set[str] = set()
            if target is not None and target.node_id in node_map:
                seed_ids.add(target.node_id)
            req_set = set(affected_req_ids)
            for node in l2.nodes:
                if set(node.req_ids) & req_set:
                    seed_ids.add(node.node_id)
            dirty_ids, reused_merged_ids = compute_transitive_dirty_nodes(seed_ids, l2.nodes, l2.edges)
            task_updates = self._rebuild_tasks_for_revision(
                bundle, l2, dirty_ids, new_version, f"rev_{case.case_id}_{new_version}"
            )
            temp_nodes = [n.model_copy(deep=True) for n in l2.nodes]
            temp_map = {n.node_id: n for n in temp_nodes}
            for nid, tasks in task_updates.items():
                if nid in temp_map and tasks:
                    temp_map[nid].tasks = tasks
            self._verify_exclusive_write_scopes(temp_nodes)
        except WorkbenchError:
            self._restore_l1_after_failed_revision(project_id, prev_l1, prev_snapshot_dir)
            raise
        except Exception as exc:
            self._restore_l1_after_failed_revision(project_id, prev_l1, prev_snapshot_dir)
            raise WorkbenchError(
                "L2_REVISION_FAILED", layer="l2", meaning=f"受控改案应用失败，已回滚策划包版本：{exc}"
            ) from exc
        return rev_result, bundle, scenarios, dirty_ids, reused_merged_ids, task_updates, order

    def _ensure_revision_scenario_coverage(
        self,
        bundle: Any,
        scenarios: list[AcceptanceScenario],
        affected_req_ids: list[str],
    ) -> list[AcceptanceScenario]:
        """REV-05: every revised requirement must be covered by a re-acceptance scenario."""
        req_by_id: dict[str, Any] = {}
        for group in (
            getattr(bundle, "system_requirements", []),
            getattr(bundle, "scene_requirements", []),
            getattr(bundle, "art_requirements", []),
            getattr(bundle, "audio_requirements", []),
        ):
            for r in group:
                req_by_id[r.req_id] = r
        covered = {rid for scn in scenarios for rid in scn.target_req_ids}
        existing_ids = {scn.scenario_id for scn in scenarios}
        for rid in affected_req_ids:
            if rid in covered:
                continue
            r = req_by_id.get(rid)
            if r is None:
                raise WorkbenchError(
                    "L2_REVISION_REJECTED",
                    layer="l2",
                    meaning=f"改案后的策划包缺少受影响需求 {rid}，无法重新生成验收考卷。",
                )
            sid = f"scn_rev_{rid}"
            k = 1
            while sid in existing_ids:
                k += 1
                sid = f"scn_rev_{rid}_{k}"
            existing_ids.add(sid)
            criteria = (getattr(r, "acceptance_criteria", "") or "").strip() or "满足修订后的验收标准"
            title = getattr(r, "title", rid)
            scenarios.append(
                AcceptanceScenario(
                    scenario_id=sid,
                    title=f"修订验收 · {title}",
                    target_req_ids=[rid],
                    steps=[
                        "启动游戏并进入与修订需求直接相关的玩法路径",
                        f"逐条核对修订需求：{title}",
                        "在不触发任何硬禁忌的前提下完成至少一次完整核心循环",
                    ],
                    assertions=[
                        f"必须满足：{criteria}",
                        "帧率 fps >= 30",
                        "错误数 error_count == 0",
                    ],
                    forbidden_events=[f"违反修订需求：{title}"],
                )
            )
        return scenarios

    def _rebuild_tasks_for_revision(
        self,
        bundle: Any,
        l2: L2State,
        dirty_ids: list[str],
        new_version: str,
        revision_id: str,
    ) -> dict[str, list[TaskSpec] | None]:
        """REV-04: re-derive tasks of affected slices from the new bundle.

        Unaffected nodes are not touched; sub-slices ({id}_a/_b) keep their own
        task ids and only their affected disciplines' specs are refreshed.
        """
        plugin = self.plugins.get_engine(l2.selected_engine) if l2.selected_engine else None
        slot_calibrations = self._load_slot_calibrations()
        audio_contract = build_audio_contract(bundle)
        req_by_id: dict[str, Any] = {}
        for group in (
            getattr(bundle, "system_requirements", []),
            getattr(bundle, "scene_requirements", []),
            getattr(bundle, "art_requirements", []),
            getattr(bundle, "audio_requirements", []),
        ):
            for r in group:
                req_by_id[r.req_id] = r
        module_by_id = {m.module_id: m for m in bundle.modules}
        node_map = {n.node_id: n for n in l2.nodes}
        updates: dict[str, list[TaskSpec] | None] = {}
        for nid in dirty_ids:
            node = node_map.get(nid)
            if node is None or node.status == "cut" or node.kind not in ("pilot_slice", "feature_slice"):
                continue
            missing = [rid for rid in node.req_ids if rid not in req_by_id]
            if missing:
                raise WorkbenchError(
                    "L2_REVISION_REJECTED",
                    layer="l2",
                    meaning=f"切片 {nid} 引用的需求在新版策划包中不存在：{', '.join(missing)}",
                )
            reqs = [req_by_id[rid] for rid in node.req_ids if rid in req_by_id]
            mods = [module_by_id[mid] for mid in node.module_ids if mid in module_by_id]
            rebuilt = self._build_tasks_for_slice(
                group_id=nid,
                modules=mods,
                reqs=reqs,
                plugin=plugin,
                slot_calibrations=slot_calibrations,
                default_title_prefix=node.title,
                audio_contract=audio_contract,
                copywriting=getattr(bundle, "copywriting", None),
                source_spec_version=new_version,
                source_revision_id=revision_id,
            )
            old_by_disc = {t.discipline: t for t in node.tasks}
            final_tasks: list[TaskSpec] = []
            if old_by_disc:
                for t in rebuilt:
                    old = old_by_disc.get(t.discipline)
                    if old is None:
                        continue
                    final_tasks.append(
                        t.model_copy(update={"task_id": old.task_id, "group_id": nid})
                    )
            else:
                final_tasks = list(rebuilt)
            if final_tasks:
                updates[nid] = final_tasks
        return updates

    # ---- Smoke Verify ----

    def smoke_verify(self, project_id: str) -> BuildVerifyResult:
        _, _, l2, l3 = self.projects.load_all(project_id)
        if not l2.selected_engine:
            raise WorkbenchError("INVALID_STATE", layer="l2", meaning="尚未选择交付引擎，无法执行构建冒烟校验。")
        plugin = self.plugins.get_engine(l2.selected_engine)
        workspace = Path(l3.workspace_dir) if l3.workspace_dir else (self.settings.workspaces_dir / project_id)
        executable = [
            scenario for scenario in l2.acceptance_scenarios
            if not runtime_scenario_has_invalid_expectation(scenario)
        ]
        return plugin.verify_build_and_replay(workspace, executable)

    # ---- Cross-layer methods for L3 ----

    def next_ready_wave_packages(self, project_id: str) -> list[WaveTaskPackage]:
        row, l1, l2, l3 = self.projects.load_all(project_id)
        if l2.status != "RUNNING":
            return []

        node_map = {n.node_id: n for n in l2.nodes}
        incoming: dict[str, list[str]] = defaultdict(list)
        for edge in l2.edges:
            if edge.source in node_map and edge.target in node_map:
                incoming[edge.target].append(edge.source)

        pilot_unlocked = self._is_pilot_gate_satisfied(l2)
        ready_nodes: list[TaskGraphNode] = []
        for node in l2.nodes:
            if node.status not in ("ready", "dirty"):
                continue
            # Pilot Slice Hard Gate: strictly block Wave 2+ until pilot slice passes.
            if node.kind in PILOT_GATE_LOCKED_KINDS and not pilot_unlocked:
                continue
            deps = incoming.get(node.node_id, [])
            if all(node_map[d].status in ("merged", "cut") for d in deps):
                ready_nodes.append(node)

        ready_nodes.sort(key=lambda n: (n.priority_rank, n.wave_index, n.node_id))
        workspace = self._project_workspace(project_id, l3)
        registered = self._registered_audio_paths(workspace)
        available_ids = {aid for aid, path in registered.items() if (workspace / path).is_file()}
        claimed_ids: set[str] = set()
        packages: list[WaveTaskPackage] = []
        for node in ready_nodes:
            package = self._build_package_from_state(row, l1, l2, node, registered)
            audio_ids = {item["asset_id"] for item in (package.slice_contract or {}).get("audio_assets", [])}
            needs_registration = audio_ids - available_ids
            # Sandboxes are forked before any merge. Only one of the ready
            # packages may produce a missing shared asset in this batch.
            if needs_registration & claimed_ids:
                continue
            claimed_ids.update(needs_registration)
            packages.append(package)
        return packages

    def build_wave_task_package(self, project_id: str, group_id: str) -> WaveTaskPackage:
        row, l1, l2, l3 = self.projects.load_all(project_id)
        node = self._require_node(l2, group_id)
        return self._build_package_from_state(row, l1, l2, node, self._project_audio_paths(project_id, l3))

    def _bind_merged_candidate(
        self,
        node: TaskGraphNode,
        receipt: MergeAndVerifyReceipt,
        l3_loaded: Any,
    ) -> None:
        """CON-05: bind a merged (or docked awaiting-inspect) node to the exact
        artifact version and candidate produced by this merge receipt."""
        node.merged_artifact_version = int(
            receipt.artifact_version or receipt.snapshot_version or l3_loaded.artifact_version or 0
        )
        merged_id_set = set(receipt.merged_candidate_ids)
        best_rec: Any = None
        best_ver = -1
        l3_tasks = (
            l3_loaded.tasks.values()
            if isinstance(l3_loaded.tasks, dict)
            else l3_loaded.tasks
        )
        for rec in l3_tasks:
            if getattr(rec, "group_id", "") != node.node_id:
                continue
            rec_id = str(getattr(rec, "candidate_id", "") or "")
            if merged_id_set and rec_id and rec_id not in merged_id_set:
                continue
            ver = int(getattr(rec, "candidate_version", 0) or 0)
            if ver >= best_ver:
                best_ver = ver
                best_rec = rec
        if best_rec is not None and getattr(best_rec, "candidate_id", ""):
            node.merged_candidate_id = str(best_rec.candidate_id)
        elif receipt.merged_candidate_ids:
            node.merged_candidate_id = str(receipt.merged_candidate_ids[0])
        else:
            node.merged_candidate_id = self._latest_candidate_id(l3_loaded, node.node_id)
        fingerprint = ""
        if best_rec is not None:
            fingerprint = str(
                getattr(best_rec, "candidate_fingerprint", "")
                or getattr(best_rec, "approved_candidate_fingerprint", "")
                or ""
            )
        node.merged_candidate_fingerprint = (
            fingerprint
            or receipt.workspace_fingerprint
            or l3_loaded.workspace_fingerprint
            or self._latest_candidate_fingerprint(l3_loaded, node.node_id)
        )
        if best_rec is not None and int(getattr(best_rec, "candidate_version", 0) or 0) > 0:
            node.merged_candidate_version = int(best_rec.candidate_version)
        elif receipt.task_versions:
            node.merged_candidate_version = max(
                int(v) for v in receipt.task_versions.values()
            )
        else:
            node.merged_candidate_version = int(
                l3_loaded.artifact_version or receipt.snapshot_version or 0
            )

    async def ingest_l3_receipt(
        self,
        project_id: str,
        receipt: MergeAndVerifyReceipt,
        *,
        persist: bool = True,
    ) -> L2State:
        row, l1, l2, l3_loaded = self.projects.load_all(project_id)
        receipt_key = self._receipt_dedup_key(receipt)
        if receipt_key in l2.applied_receipt_ids:
            # Idempotency (CON-06): the same receipt may arrive twice (the atomic
            # merge commit already applied it inside the L3 transaction, and the
            # caller may re-submit it). Re-applying would double-count elapsed
            # minutes and re-open budget adjudications.
            return l2
        node = self._require_node(l2, receipt.group_id)
        node.actual_minutes = round(node.actual_minutes + max(0.0, receipt.actual_minutes), 2)
        time_budget = float(row["time_budget_minutes"])
        previous_schedule = l2.schedule

        if receipt.circuit_breaker_tripped or (
            receipt.independent_qa is not None and receipt.independent_qa.spec_defect_suspected
        ):
            node.status = "blocked"
            err_summary = (
                receipt.error_summary
                or (receipt.independent_qa.summary if receipt.independent_qa else "")
                or "L3 连续同错触发熔断或疑为策划案本身缺陷"
            )
            self._recompute_schedule(l2, time_budget)
            pending = next(
                (case for case in l2.adjudication_cases if case.status == "open"
                 and case.trigger == "l3_circuit_breaker" and case.target_group_id == node.node_id),
                None,
            )
            if pending:
                pending.problem_statement = pending.snapshot.error_summary = err_summary
                pending.options = available_adjudication_options(l2, pending, l1.frozen_bundle, receipt)
                pending.last_updated_at = utc_now_iso()
                l2.status = "AWAITING_ADJUDICATION"
            else:
                await self._open_adjudication_case(
                    project_id=project_id,
                    l2=l2,
                    trigger="l3_circuit_breaker",
                    title=f"执行熔断：{node.title}",
                    problem_statement=err_summary,
                    target_group_id=node.node_id,
                    time_budget_minutes=time_budget,
                    failure_receipt=receipt,
                )
            # BUD-03/06: checkpoint after a failed slice; a budget shock is
            # merged into the already-open case rather than asked twice.
            sync_budget_ledger(
                l2, time_budget, event_kind="checkpoint", source=f"receipt_failed:{node.node_id}"
            )
            if project_budget_blocked(l2, time_budget):
                await self._ensure_budget_adjudication(project_id, l2, time_budget)
            l2.applied_receipt_ids.append(receipt_key)
            return (
                self.projects.save_l2(project_id, l2, expected_revision=l2.revision)
                if persist
                else l2
            )

        if receipt.merged:
            # A technically blocked implementation is superseded only by a
            # later, spec-matched merge that passed every hard check and QA.
            # The human slice inspection (when docked) is linked as evidence
            # separately below; no synthetic user option is recorded here.
            self._resolve_superseded_technical_cases(
                project_id, l2, l3_loaded, extra_receipts=[receipt]
            )
            self._record_micro_tweak_results(l2, node, receipt, l3_loaded)
            # CON-05: bind merged_artifact_version / merged_candidate_* for BOTH
            # the docked awaiting-inspect path and the plain merged path.
            self._bind_merged_candidate(node, receipt, l3_loaded)
            if node.is_human_inspect_anchor and l2.slice_inspect_mode == "dock_on_highlight":
                node.status = "awaiting_inspect"
                # A freshly merged candidate supersedes any earlier stale state
                # left by a micro-tweak/rework propagation (TWK/ST-05).
                node.stale = False
                node.stale_reason = ""
                node.stale_since = ""
                if l2.status != "PAUSED":
                    l2.status = "AWAITING_SLICE_INSPECT"
                self._recompute_schedule(l2, time_budget)
                self.event_bus.emit_event(
                    project_id=project_id,
                    layer="l2",
                    kind="slice_docked_for_inspect",
                    actor="L2 切片闸门",
                    title=f"亮点切片已停靠待检：{node.highlight_anchor_title or node.title}",
                    message=node.player_check_hint or "请预览试玩或实物后选择通过、跳过、切免检或提出限域微调。",
                    payload={"group_id": node.node_id, "anchor_id": node.highlight_anchor_id},
                )
                l2.applied_receipt_ids.append(receipt_key)
                sync_budget_ledger(
                    l2, time_budget, event_kind="checkpoint", source=f"receipt_merged:{node.node_id}"
                )
                if project_budget_blocked(l2, time_budget):
                    await self._ensure_budget_adjudication(project_id, l2, time_budget)
                return (
                    self.projects.save_l2(project_id, l2, expected_revision=l2.revision)
                    if persist
                    else l2
                )

            node.status = "merged"
            node.stale = False
            node.stale_reason = ""
            node.stale_since = ""
            if node.is_pilot_slice:
                l2.pilot_gate_passed = True
            self._unlock_ready_nodes(l2)
            self._recompute_schedule(l2, time_budget)
            # BUD-03: checkpoint on every successful merge; BUD-02: an overrun
            # inside the authorized budget is only a warning (no case opened).
            sync_budget_ledger(
                l2, time_budget, event_kind="checkpoint", source=f"receipt_merged:{node.node_id}"
            )

            if node.kind == "final_release" or self._all_active_merged(l2):
                l2.status = "AWAITING_RELEASE"
                self.event_bus.emit_event(
                    project_id=project_id,
                    layer="l2",
                    kind="ready_for_release",
                    actor="L2 调度中心",
                    title="全部必需切片已合流，进入门禁 4 待封版",
                    message="请前往试玩窗亲自体验并决定正式封版或打回指定模块返工。",
                )
            elif project_budget_blocked(l2, time_budget):
                # BUD-05: only re-ask when the projected total exceeds the latest
                # explicit authorization (a fresh, quantified reason).
                await self._ensure_budget_adjudication(project_id, l2, time_budget)
            elif any(case.status == "open" for case in l2.adjudication_cases):
                l2.status = "AWAITING_ADJUDICATION"
            elif l2.status != "PAUSED":
                l2.status = "RUNNING"
                self.event_bus.emit_event(
                    project_id=project_id,
                    layer="l2",
                    kind="receipt_merged",
                    actor="L2 调度中心",
                    title=f"切片合流完成：{node.title}",
                    message=f"实测耗时 {receipt.actual_minutes:.1f} 分钟，剩余关键路径 {l2.schedule.estimated_remaining_minutes:.1f} 分钟。",
                    payload={"group_id": node.node_id, "wave_index": receipt.wave_index},
                )
        else:
            node.status = "dirty"
            # ST-05: a failed/rejected slice is a real modification: propagate
            # staleness to downstream dependents and invalidate their old
            # human approvals / quality conclusions.
            self._propagate_staleness(
                project_id=project_id,
                l2=l2,
                l3=self.projects.load_all(project_id)[3],
                seed_node_ids={node.node_id},
                reason=f"切片「{node.title}」未通过合流校验，需返工：{receipt.error_summary or '未通过自动校验'}",
            )
            if receipt.is_technical_block:
                # The scheduler must not pick this up as ordinary dirty work.
                node.status = "blocked"
            self._recompute_schedule(l2, time_budget)
            sync_budget_ledger(
                l2, time_budget, event_kind="checkpoint", source=f"receipt_failed:{node.node_id}"
            )
            if project_budget_blocked(l2, time_budget):
                await self._ensure_budget_adjudication(project_id, l2, time_budget)
            self.event_bus.emit_event(
                project_id=project_id,
                layer="l2",
                kind="receipt_technical_block" if receipt.is_technical_block else "receipt_rework_needed",
                actor="L2 调度中心",
                title=f"切片技术阻塞：{node.title}" if receipt.is_technical_block else f"切片待返工：{node.title}",
                message=receipt.error_summary or "未通过本轮合流校验，已标记待返工。",
                payload={"group_id": node.node_id},
            )

        l2.applied_receipt_ids.append(receipt_key)
        return (
            self.projects.save_l2(project_id, l2, expected_revision=l2.revision)
            if persist
            else l2
        )

    # ---- Internal helpers ----

    @staticmethod
    def _receipt_dedup_key(receipt: MergeAndVerifyReceipt) -> str:
        rid = (receipt.receipt_id or "").strip()
        if rid:
            return rid
        return (
            f"{receipt.group_id}:{receipt.transaction_id}:"
            f"{receipt.snapshot_version}:{receipt.completed_at}"
        )

    def _require_node(self, l2: L2State, group_id: str) -> TaskGraphNode:
        node = next((n for n in l2.nodes if n.node_id == group_id), None)
        if node is None:
            raise WorkbenchError(
                "INVALID_STATE",
                layer="l2",
                meaning=f"任务图中不存在切片节点「{group_id}」。",
                details={"group_id": group_id},
            )
        return node

    def _load_slot_calibrations(self) -> dict[str, tuple[float, float]]:
        calibrations: dict[str, tuple[float, float]] = {"deterministic": (1.0, 0.0)}
        for slot in ("architect", "creative_review", "system_code", "content_design", "independent_qa", "fast_utility"):
            try:
                lat, rew = self.pool.get_slot_calibration(slot)
                calibrations[slot] = (float(lat), float(rew))
            except Exception:
                calibrations[slot] = (1.0, 0.0)
        return calibrations

    def _is_pilot_gate_satisfied(self, l2: L2State) -> bool:
        if not l2.pilot_gate_passed:
            return False
        pilot_nodes = [n for n in l2.nodes if n.is_pilot_slice and n.status != "cut"]
        return all(n.status == "merged" for n in pilot_nodes)

    def _all_active_merged(self, l2: L2State) -> bool:
        active = [n for n in l2.nodes if n.status != "cut"]
        return bool(active) and all(n.status == "merged" for n in active)

    def _unlock_ready_nodes(self, l2: L2State) -> None:
        node_map = {n.node_id: n for n in l2.nodes}
        incoming: dict[str, list[str]] = defaultdict(list)
        for edge in l2.edges:
            if edge.source in node_map and edge.target in node_map:
                incoming[edge.target].append(edge.source)
        pilot_ok = self._is_pilot_gate_satisfied(l2)
        for node in l2.nodes:
            if node.status != "pending":
                continue
            if node.kind in PILOT_GATE_LOCKED_KINDS and not pilot_ok:
                continue
            deps = incoming.get(node.node_id, [])
            if all(node_map[d].status in ("merged", "cut") for d in deps):
                node.status = "ready"

    def _propagate_staleness(
        self,
        *,
        project_id: str,
        l2: L2State,
        l3: Any,
        seed_node_ids: set[str],
        reason: str,
        now: str | None = None,
        preserve_decision_ids: set[str] | None = None,
        l3_only_tasks: dict[str, set[str]] | None = None,
    ) -> list[str]:
        """ST-05: unified stale-propagation for every effective modification.

        Marks the modified nodes and all transitive downstream nodes stale (and
        dirty when they already hold deliverables), invalidates the human
        decisions that approved those affected deliverables, and invalidates any
        project-level final release gate. Unrelated nodes keep their state,
        deliverables and approvals.
        """
        if not seed_node_ids:
            return []
        now = now or utc_now_iso()
        dirty_ids, _reused = compute_transitive_dirty_nodes(set(seed_node_ids), l2.nodes, l2.edges)
        dirty_set = set(dirty_ids)
        if not dirty_set:
            return []
        preserve_ids = {d for d in (preserve_decision_ids or set()) if d}
        preserve_nodes: set[str] = set()
        if preserve_ids:
            for rec in l2.slice_inspections:
                rec_ids = {getattr(rec, "decision_id", ""), getattr(rec, "action_id", "")}
                if rec_ids & preserve_ids:
                    preserve_nodes.add(rec.group_id)
            for case in l2.adjudication_cases:
                if getattr(case, "decision_id", "") in preserve_ids and case.target_group_id:
                    preserve_nodes.add(case.target_group_id)

        invalidated: list[str] = []
        inv_targets = sorted(dirty_set - preserve_nodes)
        if inv_targets:
            invalidated.extend(
                self.projects.invalidate_decisions(
                    project_id,
                    reason=reason,
                    gates=["slice_inspect", "manual_review"],
                    target_kinds=["slice"],
                    target_ids=inv_targets,
                )
            )

        # Any effective change after release invalidates the final release gate.
        invalidated.extend(
            self.projects.invalidate_decisions(
                project_id,
                reason=reason,
                gates=["gate_release"],
            )
        )

        for node in l2.nodes:
            if node.node_id not in dirty_set:
                continue
            node.stale = True
            node.stale_reason = reason
            node.stale_since = node.stale_since or now
            if node.status in ("merged", "awaiting_inspect", "blocked", "ready"):
                node.status = "dirty"
        # ST-05: historical slice inspection approvals on the affected nodes are
        # marked stale (except decisions being recorded by this same change).
        for rec in l2.slice_inspections:
            if rec.group_id not in dirty_set:
                continue
            rec_ids = {getattr(rec, "decision_id", ""), getattr(rec, "action_id", "")}
            if rec_ids & preserve_ids:
                continue
            rec.stale = True
            rec.invalidated_reason = reason
        self._mark_l3_records_stale(l3, dirty_set, reason, now, only_tasks=l3_only_tasks)
        return list(dict.fromkeys(invalidated))

    def _release_all_docked_slices(
        self,
        *,
        project_id: str,
        l2: L2State,
        l3: Any,
        action: str,
        actor: str = "人类导演",
        note: str = "",
        client_request_id: str = "",
    ) -> list[str]:
        """Explicitly release every docked slice under the direct-pass mode.

        Each released slice gets its own human decision record bound to the
        current merged candidate snapshot (HUM-02/07/ST-03), never a silent
        status flip.
        """
        released: list[str] = []
        now = utc_now_iso()
        snapshot_version = int(l3.artifact_version)
        snapshot_fingerprint = l3.workspace_fingerprint
        for node in l2.nodes:
            if node.status != "awaiting_inspect":
                continue
            snapshot_candidate_id = self._latest_candidate_id(l3, node.node_id)
            decision = self.projects.record_decision(
                project_id,
                gate="slice_inspect",
                action="switch_direct",
                target_kind="slice",
                target_id=node.node_id,
                object_version=str(snapshot_version),
                object_fingerprint=snapshot_fingerprint,
                spec_version=l2.spec_version,
                note=note or "切换免检直通自动放行",
                actor=actor,
                client_request_id=(f"{client_request_id}:{node.node_id}" if client_request_id else ""),
            )
            node.status = "merged"
            node.stale = False
            node.stale_reason = ""
            node.human_outcome = "direct"
            node.human_decision_at = now
            node.human_decision_actor = actor or "人类导演"
            node.merged_artifact_version = snapshot_version
            node.merged_candidate_id = snapshot_candidate_id
            node.merged_candidate_fingerprint = self._latest_candidate_fingerprint(l3, node.node_id)
            node.merged_candidate_version = int(l3.artifact_version) + 1
            if node.is_pilot_slice:
                l2.pilot_gate_passed = True
            released.append(node.node_id)
            l2.slice_inspections.append(
                SliceInspectRecord(
                    record_id=f"insp_{uuid.uuid4().hex[:8]}",
                    group_id=node.node_id,
                    anchor_id=node.highlight_anchor_id,
                    action="switch_direct",
                    note=note or "切换免检直通自动放行",
                    created_at=now,
                    action_id=decision.decision_id,
                    actor=actor,
                    snapshot_version=snapshot_version,
                    snapshot_fingerprint=snapshot_fingerprint,
                    snapshot_candidate_id=snapshot_candidate_id,
                    decision_id=decision.decision_id,
                    hint_text=node.player_check_hint,
                )
            )
        self._unlock_ready_nodes(l2)
        return released

    def _recompute_schedule(self, l2: L2State, time_budget_minutes: float) -> TimeScheduleSummary:
        elapsed = round(sum(n.actual_minutes for n in l2.nodes), 2)
        calibrations = self._load_slot_calibrations()
        schedule = compute_cpm_schedule(
            l2.nodes,
            l2.edges,
            time_budget_minutes=time_budget_minutes,
            elapsed_minutes=elapsed,
            slot_calibrations=calibrations,
        )
        self._assign_task_model_routing(l2.nodes)
        l2.schedule = schedule
        return schedule

    def _assign_task_model_routing(self, nodes: list[TaskGraphNode]) -> None:
        """§3.4 model routing linkage: critical-path tasks prefer the pool's
        highest first-pass-rate model; non-critical branches prefer the
        lowest-latency eligible model. Never mutates the global slot binding."""
        pool = getattr(self, "pool", None)
        entries: dict[str, Any] = {}
        stats: dict[str, Any] = {}
        qa_model_id = ""
        try:
            cfg = pool.get_config() if pool is not None and hasattr(pool, "get_config") else None
            if cfg is not None and getattr(cfg, "cross_family_isolated", False):
                qa_model_id = str(
                    getattr(getattr(cfg, "slots", None), "independent_qa", "") or ""
                )
            for entry in list(getattr(cfg, "entries", []) or []):
                if getattr(entry, "enabled", False) and getattr(
                    entry, "key_present", False
                ):
                    entries[str(entry.model_id)] = entry
            if pool is not None and hasattr(pool, "get_stats"):
                for item in list(pool.get_stats() or []):
                    stats[str(getattr(item, "model_id", ""))] = item
        except Exception:
            entries, stats = {}, {}
        for node in nodes:
            if node.status == "cut":
                continue
            tier = "critical" if node.is_critical else "normal"
            for task in node.tasks:
                task.routing_tier = tier
                if task.slot == "deterministic" or not entries:
                    task.routed_model_id = ""
                    continue
                capable = [
                    entry
                    for entry in entries.values()
                    if not getattr(entry, "capabilities", None)
                    or task.slot in list(getattr(entry, "capabilities", []) or [])
                ]
                if (
                    qa_model_id
                    and task.slot != "independent_qa"
                    and getattr(cfg, "cross_family_isolated", False)
                ):
                    capable = [
                        entry
                        for entry in capable
                        if str(getattr(entry, "model_id", "") or "") != qa_model_id
                    ]
                if not capable:
                    task.routed_model_id = ""
                    continue

                def _first_pass(entry: Any) -> float:
                    stat = stats.get(str(entry.model_id))
                    if stat is None:
                        return -1.0
                    return float(getattr(stat, "first_pass_rate", 0.0) or 0.0)

                def _latency(entry: Any) -> float:
                    stat = stats.get(str(entry.model_id))
                    if stat is None or int(getattr(stat, "total_calls", 0) or 0) <= 0:
                        return float("inf")
                    return float(getattr(stat, "avg_latency_sec", 0.0) or 0.0)

                if tier == "critical":
                    chosen = max(
                        capable,
                        key=lambda e: (
                            _first_pass(e),
                            -_latency(e),
                            int(getattr(e, "quality_tier", 0) or 0),
                            int(getattr(e, "speed_tier", 0) or 0),
                            str(e.model_id),
                        ),
                    )
                else:
                    chosen = min(
                        capable,
                        key=lambda e: (
                            _latency(e),
                            -_first_pass(e),
                            -int(getattr(e, "speed_tier", 0) or 0),
                            int(getattr(e, "quality_tier", 0) or 0),
                            str(e.model_id),
                        ),
                    )
                task.routed_model_id = str(chosen.model_id)

    def _pick_overrun_target_group(self, nodes: list[TaskGraphNode]) -> str:
        candidates = [
            n for n in nodes if n.kind == "feature_slice" and n.status not in ("cut", "merged")
        ]
        if candidates:
            non_core = [n for n in candidates if not n.is_core]
            chosen = non_core[0] if non_core else candidates[-1]
            return chosen.node_id
        for n in nodes:
            if n.status not in ("cut", "merged"):
                return n.node_id
        return nodes[0].node_id if nodes else ""

    @staticmethod
    def _summarize_requirements(reqs: list[Any]) -> str:
        """REV-04: full requirement text for downstream prompts, never truncated."""
        parts: list[str] = []
        for r in reqs:
            title = getattr(r, "title", "") or ""
            desc = getattr(r, "description", "") or ""
            part = f"{title}：{desc}" if title else desc
            if part.strip():
                parts.append(part.strip())
        return "\n".join(parts)

    @staticmethod
    def _bundle_reqs_by_id(bundle: Any) -> dict[str, Any]:
        req_by_id: dict[str, Any] = {}
        for group in (
            getattr(bundle, "system_requirements", []),
            getattr(bundle, "scene_requirements", []),
            getattr(bundle, "art_requirements", []),
            getattr(bundle, "audio_requirements", []),
        ):
            for r in group:
                req_by_id[r.req_id] = r
        return req_by_id

    def _bind_plan_sources(self, l2: L2State, bundle: Any) -> None:
        req_by_id = self._bundle_reqs_by_id(bundle)
        for node in l2.nodes:
            node.source_spec_version = bundle.spec_version
            node.source_revision_id = l2.current_revision_id
            reqs = [req_by_id[rid] for rid in node.req_ids if rid in req_by_id]
            if reqs:
                node.requirement_summary = self._summarize_requirements(reqs)
            for t in node.tasks:
                t.source_spec_version = bundle.spec_version
                t.source_revision_id = l2.current_revision_id
                t.requirement_source = "bundle"

    def _refresh_node_requirement_summary(self, node: TaskGraphNode, bundle: Any) -> None:
        """REV-04: refresh node summary from the new frozen bundle."""
        req_by_id = self._bundle_reqs_by_id(bundle)
        reqs = [req_by_id[rid] for rid in node.req_ids if rid in req_by_id]
        if reqs:
            node.requirement_summary = self._summarize_requirements(reqs)

    def _get_scopes(
        self,
        plugin: Any,
        discipline: str,
        req_id: str,
        module_id: str,
    ) -> list[str]:
        raw = plugin.get_write_scopes(discipline, req_id, module_id)
        return list(dict.fromkeys(str(p).replace("\\", "/").strip() for p in raw if str(p).strip()))

    def _build_interface_for_module(self, module: SkeletonModule, language_ext: str = "js") -> ExportedInterface:
        return ExportedInterface(
            module_id=module.module_id,
            file_path=f"src/modules/{module.module_id}.{language_ext}",
            exports=[f"init_{module.module_id}", f"update_{module.module_id}", f"render_{module.module_id}"],
            events=[f"{module.module_id}:ready", f"{module.module_id}:state_changed"],
        )

    def _build_tasks_for_slice(
        self,
        *,
        group_id: str,
        modules: list[SkeletonModule],
        reqs: list[RequirementItem],
        plugin: Any,
        slot_calibrations: dict[str, tuple[float, float]],
        default_title_prefix: str,
        audio_contract: list[AudioAssetContractItem] | None = None,
        copywriting: Any = None,
        source_spec_version: str = "",
        source_revision_id: str = "",
    ) -> list[TaskSpec]:
        contract_items = list(audio_contract or [])
        sys_reqs = [r for r in reqs if r.category in ("system", "scene")]
        art_reqs = [r for r in reqs if r.category == "art"]
        audio_reqs = [r for r in reqs if r.category == "audio"]
        mod_ids = [m.module_id for m in modules] or ["core"]
        primary_mod = mod_ids[0]

        def _make_task(
            discipline: str,
            suffix: str,
            title: str,
            slot: str,
            matched_reqs: list[RequirementItem],
            base_minutes: float,
        ) -> TaskSpec:
            req_ids = [r.req_id for r in matched_reqs]
            asset_ids: list[str] = []
            clauses: list[str] = []
            summaries: list[str] = []
            scopes: list[str] = []
            for r in matched_reqs:
                asset_ids.extend(r.asset_ids)
                if r.acceptance_criteria.strip():
                    clauses.append(r.acceptance_criteria.strip())
                # REV-04: never truncate requirement text; the new revision
                # requirement must reach downstream task prompts in full.
                summaries.append(f"{r.title}: {r.description}")
            if not scopes:
                base_req_id = req_ids[0] if req_ids else f"{group_id}_{suffix}"
                scopes = self._get_scopes(plugin, discipline, base_req_id, primary_mod)
            if not asset_ids and discipline == "art":
                asset_ids = [f"svg_{group_id}_{primary_mod}"]
            elif not asset_ids and discipline == "audio":
                asset_ids = [f"sfx_{group_id}_{primary_mod}"]
            if discipline == "audio" and contract_items:
                # Every slice receives the complete registered audio contract.
                # Program/narrative generators therefore always find their
                # referenced cue in the sandbox manifest, including cross-module
                # cues such as sfx_alarm_pulse and deterministic assist cues.
                asset_ids = [item.asset_id for item in contract_items]
            if not clauses:
                clauses = [f"{title} 满足冻结策划案硬约束且可被独立校验"]
            unique_asset_ids = list(dict.fromkeys(asset_ids))
            if discipline == "audio":
                scopes = _audio_write_scopes(scopes, unique_asset_ids)
            elif discipline == "art":
                scopes = _art_write_scopes(scopes, unique_asset_ids)
            lat, rew = slot_calibrations.get(slot, (1.0, 0.0))
            est = round(max(0.1, base_minutes * max(0.3, min(5.0, lat)) * (1.0 + max(0.0, min(3.0, rew)))), 2)
            return TaskSpec(
                task_id=f"{group_id}_{suffix}",
                group_id=group_id,
                discipline=discipline,  # type: ignore[arg-type]
                title=title,
                slot=slot,
                req_ids=req_ids,
                requirement_summary="；".join(summaries) if summaries else f"{default_title_prefix} - {title}",
                write_scopes=list(dict.fromkeys(scopes)),
                asset_ids=unique_asset_ids,
                acceptance_clauses=list(dict.fromkeys(clauses)),
                base_minutes=base_minutes,
                est_minutes=est,
                source_spec_version=source_spec_version,
                source_revision_id=source_revision_id,
                requirement_source="bundle",
            )

        def _make_narrative_task() -> TaskSpec:
            roster = list(getattr(copywriting, "character_roster", None) or [])
            dialogues = list(getattr(copywriting, "scene_dialogues", None) or [])
            narration = str(getattr(copywriting, "narration_briefing", "") or "").strip()
            ui_hints = list(getattr(copywriting, "ui_hints", None) or [])
            parts: list[str] = []
            if roster:
                parts.append("角色名册：" + json.dumps(roster, ensure_ascii=False))
            if dialogues:
                parts.append("场景对白：" + json.dumps(dialogues, ensure_ascii=False))
            if narration:
                parts.append("旁白简报：" + narration)
            if ui_hints:
                hint_lines: list[str] = []
                for hint in ui_hints:
                    if isinstance(hint, dict):
                        hint_id = str(
                            hint.get("key") or hint.get("id") or ""
                        ).strip()
                        loc = str(hint.get("location") or hint.get("scene") or "").strip()
                        text = str(
                            hint.get("text") or hint.get("hint") or hint.get("copy") or ""
                        ).strip()
                        note = str(hint.get("note") or "").strip()
                        merged = "：".join(x for x in (loc, text) if x)
                        if note:
                            merged = f"{merged}（{note}）" if merged else note
                        if merged:
                            hint_lines.append(
                                f"[{hint_id}] {merged}" if hint_id else merged
                            )
                    elif str(hint).strip():
                        hint_lines.append(str(hint).strip())
                if hint_lines:
                    parts.append(
                        "界面提示文案（请转写为 hud_hints 的键→单行字符串，不要嵌套对象）："
                        + "；".join(hint_lines)
                    )
            title = f"{default_title_prefix}·叙事文案数据"
            summary = (
                f"{default_title_prefix}·叙事文案数据：请通读以下冻结文案依据，为本切片产出结构化叙事文案 JSON。\n"
                + "\n".join(parts)
                if parts
                else f"{default_title_prefix} - {title}"
            )
            clauses = [
                "叙事文案 JSON 必须合法可解析，且包含 characters、briefings、hud_hints、interaction_copy、ending_copy 字段并可供程序读取。",
                "角色名册、场景对白、旁白简报与冻结策划案及文案包保持一致，不得偏离已确认的人物与语气。",
            ]
            if ui_hints:
                clauses.append("界面提示与交互文案必须逐字覆盖冻结文案包中的界面提示条目，不得自创别名或改写含义。")
            scopes = self._get_scopes(
                plugin, "narrative", f"{group_id}_narrative", primary_mod
            )
            if not scopes:
                scopes = [f"data/narrative/{group_id}_narrative.json"]
            lat, rew = slot_calibrations.get("content_design", (1.0, 0.0))
            est = round(
                max(
                    0.1,
                    1.2
                    * max(0.3, min(5.0, lat))
                    * (1.0 + max(0.0, min(3.0, rew))),
                ),
                2,
            )
            return TaskSpec(
                task_id=f"{group_id}_narrative",
                group_id=group_id,
                discipline="narrative",
                title=title,
                slot="content_design",
                req_ids=[],
                requirement_summary=summary,
                write_scopes=list(dict.fromkeys(scopes)),
                asset_ids=[],
                acceptance_clauses=clauses,
                base_minutes=1.2,
                est_minutes=est,
                source_spec_version=source_spec_version,
                source_revision_id=source_revision_id,
                requirement_source="bundle",
            )

        return [
            _make_task("system", "system", f"{default_title_prefix}·程序系统", "system_code", sys_reqs, 3.0),
            _make_task("art", "art", f"{default_title_prefix}·SVG 矢量美术", "content_design", art_reqs, 2.0),
            _make_task("audio", "audio", f"{default_title_prefix}·WAV 音效合成", "deterministic", audio_reqs, 0.8),
            _make_narrative_task(),
        ]

    def _split_oversized_slice(
        self,
        node: TaskGraphNode,
        threshold: float = AUTO_SPLIT_THRESHOLD_MINUTES,
    ) -> list[TaskGraphNode]:
        """Auto-split a feature slice whose calibrated est_minutes exceeds threshold."""
        if _node_parallel_duration(node) <= threshold or len(node.tasks) < 2:
            return [node]
        mid = len(node.tasks) // 2
        part_a_tasks = node.tasks[:mid]
        part_b_tasks = node.tasks[mid:]
        child_a_id = f"{node.node_id}_a"
        child_b_id = f"{node.node_id}_b"

        for t in part_a_tasks:
            t.group_id = child_a_id
        for t in part_b_tasks:
            t.group_id = child_b_id

        child_a = TaskGraphNode(
            node_id=child_a_id,
            title=f"{node.title}（子切片 A）",
            kind="feature_slice",
            wave_index=node.wave_index,
            module_ids=node.module_ids,
            req_ids=list(dict.fromkeys(rid for t in part_a_tasks for rid in t.req_ids)),
            is_human_inspect_anchor=False,
            highlight_anchor_id=node.highlight_anchor_id,
            highlight_anchor_title=node.highlight_anchor_title,
            player_check_hint="",
            is_core=node.is_core,
            tasks=part_a_tasks,
            exported_interfaces=node.exported_interfaces,
            asset_ids=list(dict.fromkeys(aid for t in part_a_tasks for aid in t.asset_ids)),
            base_minutes=round(sum(t.base_minutes for t in part_a_tasks) / max(1, len(part_a_tasks)), 2),
        )
        child_b = TaskGraphNode(
            node_id=child_b_id,
            title=f"{node.title}（子切片 B）",
            kind="feature_slice",
            wave_index=node.wave_index + 1,
            module_ids=node.module_ids,
            req_ids=list(dict.fromkeys(rid for t in part_b_tasks for rid in t.req_ids)),
            is_human_inspect_anchor=node.is_human_inspect_anchor,
            highlight_anchor_id=node.highlight_anchor_id,
            highlight_anchor_title=node.highlight_anchor_title,
            player_check_hint=node.player_check_hint,
            is_core=node.is_core,
            tasks=part_b_tasks,
            exported_interfaces=node.exported_interfaces,
            asset_ids=list(dict.fromkeys(aid for t in part_b_tasks for aid in t.asset_ids)),
            base_minutes=round(sum(t.base_minutes for t in part_b_tasks) / max(1, len(part_b_tasks)), 2),
        )
        return [child_a, child_b]

    @staticmethod
    def _seed_ui_copy_table(bundle: Any) -> list[dict[str, Any]]:
        cw = getattr(bundle, "copywriting", None) if bundle is not None else None
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        for source in (
            list(getattr(cw, "interaction_copy", None) or []),
            list(getattr(cw, "ui_hints", None) or []),
        ):
            for item in source:
                if not isinstance(item, dict):
                    continue
                key = str(item.get("key") or item.get("id") or "").strip()
                text = str(
                    item.get("text") or item.get("hint") or item.get("copy") or ""
                ).strip()
                if not key or not text or key in seen:
                    continue
                seen.add(key)
                items.append(
                    {
                        "key": key,
                        "text": text,
                        "context": str(
                            item.get("context")
                            or item.get("trigger")
                            or item.get("location")
                            or item.get("note")
                            or ""
                        ).strip(),
                    }
                )
        return items

    async def _finalize_slice_ui_copy_tables(
        self,
        *,
        project_id: str,
        row: dict[str, Any],
        bundle: Any,
        nodes: list[TaskGraphNode],
    ) -> None:
        """Finalize and freeze per-slice UI copy AFTER program contract planning.

        Real mode uses the content/copy slot to reconcile L1's initial copy
        table with the slice's program requirements/modules/interfaces and
        produce the complete player-visible UI text table; L3 code can only
        reference this frozen table. Mock mode deterministically projects the
        L1 table.
        """
        seed = self._seed_ui_copy_table(bundle)
        req_by_id: dict[str, Any] = {}
        for group in (
            getattr(bundle, "system_requirements", []),
            getattr(bundle, "scene_requirements", []),
            getattr(bundle, "art_requirements", []),
            getattr(bundle, "audio_requirements", []),
        ):
            for r in list(group or []):
                req_by_id[str(getattr(r, "req_id", ""))] = r
        module_by_id = {
            str(getattr(m, "module_id", "")): m
            for m in list(getattr(bundle, "modules", None) or [])
        }
        real_mode = str(row.get("execution_mode") or "mock") == "real"
        for node in nodes:
            if not any(getattr(t, "discipline", "") == "narrative" for t in node.tasks):
                continue
            if not real_mode:
                node.ui_interaction_copy = copy.deepcopy(seed)
                continue
            slice_reqs = [
                req_by_id[rid].model_dump(mode="json")
                for rid in node.req_ids
                if rid in req_by_id
            ]
            if not slice_reqs:
                slice_reqs = [
                    r.model_dump(mode="json")
                    for r in list(getattr(bundle, "system_requirements", None) or [])
                ]
            material = {
                "project_name": row.get("project_name", ""),
                "slice_id": node.node_id,
                "slice_title": node.title,
                "slice_kind": node.kind,
                "requirements": slice_reqs,
                "modules": [
                    module_by_id[mid].model_dump(mode="json")
                    for mid in node.module_ids
                    if mid in module_by_id
                ],
                "program_interfaces": [
                    i.model_dump(mode="json") for i in node.exported_interfaces
                ],
                "tasks": [
                    {
                        "task_id": t.task_id,
                        "discipline": t.discipline,
                        "title": t.title,
                        "requirement_summary": t.requirement_summary,
                        "acceptance_clauses": list(t.acceptance_clauses or []),
                    }
                    for t in node.tasks
                ],
                "l1_seed_interaction_copy": seed,
            }
            system_prompt = (
                "你是游策工作台的 UI 文案接口定稿师。此阶段的程序接口/模块/状态需求已经确定，"
                "你要在程序契约之后、代码生成之前，定稿本切片全部玩家可见 UI 文案表 interaction_copy："
                "[{key,text,context}]。必须遵守："
                "1）逐字保留 l1_seed_interaction_copy 中的全部 key（不得删除或改名；文案可做一致润色）；"
                "2）根据本切片需求和界面状态补齐玩家能看到的按钮文字、引导、操作反馈和错误提示。"
                "只有实际显示文字的场景才需要文案键，内部动作、状态及事件标识不进入文案表；"
                "3）每个 key 必须是小写 snake_case 且唯一，text 为可直接展示的最终中文文案（不得占位/TODO/待定），"
                "context 写明触发界面/状态/所属模块；"
                "4）这些 key 与 text 将随切片契约冻结，后续程序模块只能逐字引用本表，禁止再发明新文案键。"
            )
            base_prompt = (
                "切片程序契约与初始文案依据：\n"
                + json.dumps(material, ensure_ascii=False)
            )
            seed_map = {
                str(item["key"]): str(item.get("text") or "")
                for item in seed
                if item.get("key")
            }
            errors: list[str] = []
            for attempt in range(2):
                prompt = base_prompt
                if errors:
                    prompt += (
                        "\n\n【上一轮 UI 文案表未通过 0-Token 校验，请修正后重新输出完整表】\n"
                        + "\n".join(f"- {e}" for e in errors)
                    )
                try:
                    payload, _meta = await self.llm_client.invoke_structured(
                        slot="content_design",
                        schema=_UiCopyFinalizeLLMOutput,
                        system_prompt=system_prompt,
                        user_prompt=prompt,
                        project_id=project_id,
                    )
                except WorkbenchError as err:
                    self.projects.record_model_failure_attention(
                        project_id, layer="l2", slot="content_design", error=err
                    )
                    raise
                out = (
                    payload
                    if isinstance(payload, _UiCopyFinalizeLLMOutput)
                    else _UiCopyFinalizeLLMOutput.model_validate(payload)
                )
                errors = []
                items: list[dict[str, Any]] = []
                seen: set[str] = set()
                for item in out.interaction_copy:
                    if not isinstance(item, dict):
                        continue
                    key = str(item.get("key") or "").strip()
                    text = str(item.get("text") or "").strip()
                    if not key or not self._CONTRACT_SNAKE_RE.match(key):
                        errors.append(f"文案键格式非法：{key or '（空）'}（需小写 snake_case）")
                        continue
                    if key in seen:
                        errors.append(f"文案键重复：{key}")
                        continue
                    if not text:
                        errors.append(f"文案键 {key} 缺少 text")
                        continue
                    seen.add(key)
                    items.append(
                        {
                            "key": key,
                            "text": text,
                            "context": str(item.get("context") or "").strip(),
                        }
                    )
                missing_seed = [k for k in seed_map if k not in seen]
                if missing_seed:
                    errors.append(f"缺少 L1 冻结种子文案键：{', '.join(missing_seed)}")
                if not items:
                    errors.append("interaction_copy 不能为空")
                if not errors:
                    node.ui_interaction_copy = items
                    break
            else:
                raise WorkbenchError(
                    "L2_UI_COPY_TABLE_INVALID",
                    layer="l2",
                    meaning="L2 定稿 UI 交互文案表连续 2 轮未通过校验：" + "；".join(errors)[:300],
                    details={"node_id": node.node_id, "errors": errors},
                )

    async def _build_slice_dag_with_architect(
        self,
        *,
        project_id: str,
        row: dict[str, Any],
        bundle: FrozenPlanBundle,
        plugin: Any,
        slot_calibrations: dict[str, tuple[float, float]],
    ) -> tuple[list[TaskGraphNode], list[TaskGraphEdge]]:
        """M2 vertical-slice architect (LLM + 0-Token validation loop).

        Real API mode never silently degrades to the legacy mechanical splitter:
        the architect must produce a validated vertical-slice DAG and failed
        validation is fed back for up to three attempts.
        """
        manifest = plugin.manifest()
        all_reqs = (
            list(bundle.system_requirements)
            + list(bundle.scene_requirements)
            + list(bundle.art_requirements)
            + list(bundle.audio_requirements)
        )
        material = {
            "project_name": row.get("project_name", ""),
            "idea_text": row.get("idea_text", ""),
            "spec_version": bundle.spec_version,
            "pitch_10s": bundle.pitch_10s,
            "experience_beats": [
                beat.model_dump(mode="json") for beat in bundle.experience_beats
            ],
            "modules": [
                {
                    "module_id": module.module_id,
                    "name": module.name,
                    "summary": module.summary,
                    "interaction_contract": module.interaction_contract,
                    "depends_on": list(module.depends_on),
                }
                for module in bundle.modules
            ],
            "highlight_anchors": [
                {
                    "anchor_id": anchor.anchor_id,
                    "title": anchor.title,
                    "kind": anchor.kind,
                    "related_module_ids": list(anchor.related_module_ids),
                    "player_check_hint": anchor.player_check_hint,
                }
                for anchor in bundle.highlight_anchors
            ],
            "requirements": [
                {
                    "req_id": req.req_id,
                    "category": req.category,
                    "module_id": req.module_id,
                    "title": req.title,
                    "description": req.description,
                }
                for req in all_reqs
            ],
            "engine": {
                "plugin_id": getattr(manifest, "plugin_id", ""),
                "display_name": getattr(manifest, "display_name", ""),
                "language": getattr(manifest, "language", ""),
                "supported_assets": list(getattr(manifest, "supported_assets", []) or []),
            },
            "time_budget_minutes": float(
                bundle.hard_constraints.time_budget_minutes
                or row.get("time_budget_minutes")
                or 30.0
            ),
            "slot_calibrations": {
                slot: {
                    "latency_factor": round(float(lat), 3),
                    "rework_factor": round(float(rew), 3),
                }
                for slot, (lat, rew) in slot_calibrations.items()
            },
        }
        system_prompt = (
            "你是游策工作台的 L2 垂直切片架构师。请把冻结策划包拆成一棵「垂直可玩切片」任务图："
            "必须且只能有 1 个覆盖核心闭环的 pilot_slice（系统会为每个切片自动派生程序/SVG美术/音频/文案 4 个工种任务，"
            "严禁按工种横切成互不相通的孤岛），其余为若干 feature_slice，按玩法模块垂直打包。"
            "硬约束：所有 modules 与 requirements 必须恰好被分配一次（不得遗漏、重复或编造编号）；"
            "每个切片给出 node_id、title、kind、module_ids、req_ids、highlight_anchor_id、depends_on；"
            "pilot_slice 必须映射 kind=core_loop 的亮点锚点并包含其关联模块；"
            "feature_slice 默认依赖 pilot_slice，可按需增加对其它切片的依赖，depends_on 不得成环；"
            "按给出估算让单个切片的内部并行耗时不超过 12 分钟，超过则继续拆分为更小的垂直切片；"
            "不要输出 foundation/integration/final 节点（系统会按 0-Token 规则自动追加）。"
            "只输出严格合法 JSON，禁止编造不存在的模块/需求/锚点编号。"
        )
        base_prompt = "冻结策划包、引擎能力与校准参数：\n" + json.dumps(material, ensure_ascii=False)
        errors: list[str] = []
        last_errors: list[str] = []
        for attempt in range(3):
            user_prompt = base_prompt
            if errors:
                user_prompt += (
                    "\n\n【上一轮拆图未通过 0-Token 校验，请逐条修正后重新输出完整拆图】\n"
                    + "\n".join(f"- {item}" for item in errors)
                )
            try:
                payload, _meta = await self.llm_client.invoke_structured(
                    slot="architect",
                    schema=_PlanDAGLLMOutput,
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    project_id=project_id,
                )
            except WorkbenchError as err:
                self.projects.record_model_failure_attention(
                    project_id, layer="l2", slot="architect", error=err
                )
                raise
            output = (
                payload
                if isinstance(payload, _PlanDAGLLMOutput)
                else _PlanDAGLLMOutput.model_validate(payload)
            )
            nodes, edges, errors, normalized = self._validate_and_build_architect_dag(
                bundle=bundle,
                plugin=plugin,
                slot_calibrations=slot_calibrations,
                output=output,
            )
            if not errors and nodes is not None and edges is not None:
                self.event_bus.emit_event(
                    project_id=project_id,
                    layer="l2",
                    kind="plan_architect_accepted",
                    actor="L2 架构师",
                    title="架构师 AI 垂直切片拆图通过 0-Token 校验",
                    message=f"已拆解 {len(nodes)} 个任务图节点：{normalized}",
                    payload={
                        "attempts": attempt + 1,
                        "node_ids": [node.node_id for node in nodes],
                        "rationale": output.rationale[:500],
                    },
                )
                return nodes, edges
            last_errors = list(errors)
            self.event_bus.emit_event(
                project_id=project_id,
                layer="l2",
                kind="plan_architect_validation_failed",
                actor="L2 架构师",
                title=f"架构师 AI 拆图未通过 0-Token 校验（第 {attempt + 1} 轮）",
                message="；".join(errors)[:500],
                payload={"attempt": attempt + 1, "errors": errors},
            )
        raise WorkbenchError(
            "L2_PLAN_INVALID",
            layer="l2",
            meaning=(
                "架构师 AI 拆图连续 3 轮未通过 0-Token 校验（拓扑/覆盖/写域/锚点），"
                "拒绝静默退化为机械模板：" + "；".join(last_errors)[:300]
            ),
            action="请检查模型输出或模型池状态后重新生成排期。",
            details={"errors": last_errors},
        )

    def _validate_and_build_architect_dag(
        self,
        *,
        bundle: FrozenPlanBundle,
        plugin: Any,
        slot_calibrations: dict[str, tuple[float, float]],
        output: _PlanDAGLLMOutput,
    ) -> tuple[list[TaskGraphNode] | None, list[TaskGraphEdge] | None, list[str], str]:
        """0-Token validation + deterministic expansion of the architect DAG."""
        errors: list[str] = []
        all_reqs = (
            list(bundle.system_requirements)
            + list(bundle.scene_requirements)
            + list(bundle.art_requirements)
            + list(bundle.audio_requirements)
        )
        req_by_id = {req.req_id: req for req in all_reqs}
        mod_by_id = {module.module_id: module for module in bundle.modules}
        anchors_by_id = {anchor.anchor_id: anchor for anchor in bundle.highlight_anchors}
        reserved = {
            "grp_foundation",
            "grp_integration",
            "grp_final_release",
        }
        if not output.slices:
            return None, None, ["slices 为空：至少需要 1 个 pilot_slice"], ""

        proposals: list[tuple[str, _PlanSliceProposal]] = []
        used_ids: set[str] = set()
        for idx, item in enumerate(output.slices, start=1):
            raw_id = re.sub(r"[^a-zA-Z0-9_]", "_", (item.node_id or "").strip().lower()).strip("_")
            if len(raw_id) > 48:
                raw_id = raw_id[:48].rstrip("_")
            candidate = raw_id
            if not candidate or candidate in reserved or candidate in used_ids:
                candidate = f"grp_slice_{idx}"
                suffix = 2
                while candidate in used_ids or candidate in reserved:
                    candidate = f"grp_slice_{idx}_{suffix}"
                    suffix += 1
            used_ids.add(candidate)
            proposals.append((candidate, item))
            if item.kind not in ("pilot_slice", "feature_slice"):
                errors.append(f"{candidate} 的 kind 非法：{item.kind}")
            if not item.title.strip():
                errors.append(f"{candidate} 缺少 title")

        pilot_items = [(nid, item) for nid, item in proposals if item.kind == "pilot_slice"]
        if len(pilot_items) != 1:
            errors.append(f"必须且只能有 1 个 pilot_slice，当前 {len(pilot_items)} 个")

        module_owner: dict[str, str] = {}
        req_owner: dict[str, str] = {}
        for nid, item in proposals:
            for raw in item.module_ids:
                mid = str(raw).strip()
                if mid not in mod_by_id:
                    errors.append(f"{nid} 引用了未知模块 {mid}")
                    continue
                if mid in module_owner:
                    errors.append(f"模块 {mid} 被重复分配到 {module_owner[mid]} 与 {nid}")
                    continue
                module_owner[mid] = nid
            for raw in item.req_ids:
                rid = str(raw).strip()
                if rid not in req_by_id:
                    errors.append(f"{nid} 引用了未知需求 {rid}")
                    continue
                if rid in req_owner:
                    errors.append(f"需求 {rid} 被重复分配到 {req_owner[rid]} 与 {nid}")
                    continue
                req_owner[rid] = nid
            anchor_id = item.highlight_anchor_id.strip()
            if anchor_id and anchor_id not in anchors_by_id:
                errors.append(f"{nid} 引用了未知亮点锚点 {anchor_id}")

        missing_modules = [mid for mid in mod_by_id if mid not in module_owner]
        if missing_modules:
            errors.append(f"以下模块未被任何切片覆盖：{missing_modules}")
        missing_reqs = [rid for rid in req_by_id if rid not in req_owner]
        if missing_reqs:
            errors.append(f"以下需求未被任何切片覆盖：{missing_reqs[:24]}")

        core_anchor = next(
            (a for a in bundle.highlight_anchors if a.kind == "core_loop"),
            None,
        )
        if len(pilot_items) == 1:
            pilot_id, pilot_item = pilot_items[0]
            if core_anchor is not None:
                if pilot_item.highlight_anchor_id.strip() != core_anchor.anchor_id:
                    errors.append(
                        f"pilot_slice ({pilot_id}) 必须映射 kind=core_loop 的亮点锚点 "
                        f"{core_anchor.anchor_id}（当前 {pilot_item.highlight_anchor_id or '空'}）"
                    )
                missing_pilot_mods = [
                    mid
                    for mid in core_anchor.related_module_ids
                    if mid in mod_by_id and mid not in set(pilot_item.module_ids)
                ]
                if missing_pilot_mods:
                    errors.append(
                        f"pilot_slice 必须包含核心亮点锚点关联模块：{missing_pilot_mods}"
                    )
            if pilot_item.depends_on:
                errors.append("pilot_slice 不应依赖其它切片（foundation 依赖由系统自动追加）")

        id_set = {nid for nid, _ in proposals}
        dep_map: dict[str, list[str]] = {}
        for nid, item in proposals:
            deps: list[str] = []
            for raw in item.depends_on:
                dep = str(raw).strip()
                if dep not in id_set:
                    errors.append(f"{nid} 的 depends_on 引用了未知切片 {dep}")
                    continue
                if dep == nid:
                    errors.append(f"{nid} 不能依赖自身")
                    continue
                if dep not in deps:
                    deps.append(dep)
            dep_map[nid] = deps

        if errors:
            return None, None, errors, ""

        manifest = plugin.manifest()
        lang_ext = "gd" if "gd" in str(getattr(manifest, "language", "")).lower() else "js"
        audio_contract = build_audio_contract(bundle)
        pilot_id = pilot_items[0][0]

        # Ensure feature slices depend on the pilot unless explicitly chained.
        for nid, item in proposals:
            if item.kind == "feature_slice" and pilot_id not in dep_map[nid]:
                dep_map[nid] = [pilot_id, *dep_map[nid]]

        nodes: list[TaskGraphNode] = []
        edges: list[TaskGraphEdge] = []
        foundation_task = TaskSpec(
            task_id="grp_foundation_scaffold",
            group_id="grp_foundation",
            discipline="foundation",
            title="引擎底座脚手架与资产加载器",
            slot="deterministic",
            req_ids=[],
            requirement_summary="0-Token 注入基础工程结构、统一运行时与空 asset_manifest.json",
            write_scopes=self._get_scopes(plugin, "foundation", "foundation", "core"),
            asset_ids=[],
            acceptance_clauses=["工程入口与 asset_manifest.json 合法存在且无语法错误"],
            base_minutes=1.0,
            est_minutes=1.0,
        )
        nodes.append(
            TaskGraphNode(
                node_id="grp_foundation",
                title="技术底座（Wave 0）",
                kind="foundation",
                wave_index=0,
                is_core=True,
                base_minutes=1.0,
                tasks=[foundation_task],
            )
        )

        slice_nodes: dict[str, TaskGraphNode] = {}
        for nid, item in proposals:
            mods = [mod_by_id[mid] for mid in item.module_ids]
            reqs = [req_by_id[rid] for rid in item.req_ids]
            anchor = anchors_by_id.get(item.highlight_anchor_id.strip())
            is_pilot = item.kind == "pilot_slice"
            title = item.title.strip() or (
                anchor.title if anchor is not None else f"垂直切片 {nid}"
            )
            tasks = self._build_tasks_for_slice(
                group_id=nid,
                modules=mods,
                reqs=reqs,
                plugin=plugin,
                slot_calibrations=slot_calibrations,
                default_title_prefix=title,
                audio_contract=audio_contract,
                copywriting=getattr(bundle, "copywriting", None),
            )
            node = TaskGraphNode(
                node_id=nid,
                title=title,
                kind=item.kind,
                wave_index=1 if is_pilot else 2,
                module_ids=[m.module_id for m in mods],
                req_ids=[r.req_id for r in reqs],
                is_pilot_slice=is_pilot,
                is_human_inspect_anchor=bool(anchor),
                highlight_anchor_id=anchor.anchor_id if anchor is not None else "",
                highlight_anchor_title=anchor.title if anchor is not None else "",
                player_check_hint=(
                    anchor.player_check_hint if anchor is not None else ""
                ),
                is_core=bool(is_pilot or anchor is not None),
                base_minutes=round(max(0.5, float(item.base_minutes or 2.5)), 2),
                tasks=tasks,
                exported_interfaces=[
                    self._build_interface_for_module(m, lang_ext) for m in mods
                ],
                asset_ids=list(
                    dict.fromkeys(aid for t in tasks for aid in t.asset_ids)
                ),
            )
            # Evaluate the architect split gate on the design-time base budget.
            # Dynamic slot calibration (latency/rework factors) is applied to
            # task.est_minutes for CPM scheduling/budget warnings, but must not
            # make the 12-minute split gate mathematically unsatisfiable: every
            # vertical slice carries the same four disciplines, so multiplying
            # fixed per-discipline base minutes by max calibration factors would
            # reject every possible split forever.
            base_parallel_est = 0.0
            if tasks:
                base_ests = [max(0.05, task.base_minutes) for task in tasks]
                base_peak = max(base_ests)
                base_parallel_est = round(
                    base_peak + 0.15 * (sum(base_ests) - base_peak), 2
                )
            if base_parallel_est > AUTO_SPLIT_THRESHOLD_MINUTES:
                errors.append(
                    f"切片 {nid} 预计并行耗时 {base_parallel_est} 分钟超过阈值 "
                    f"{AUTO_SPLIT_THRESHOLD_MINUTES} 分钟，请继续拆分为更小的垂直切片"
                )
            slice_nodes[nid] = node
            nodes.append(node)
        if errors:
            return None, None, errors, ""

        for nid, item in proposals:
            deps = dep_map.get(nid) or []
            if not deps:
                deps = ["grp_foundation"]
            for dep in deps:
                edges.append(
                    TaskGraphEdge(
                        source=dep,
                        target=nid,
                        reason="architect_dependency",
                    )
                )
        if not any(
            edge.source == "grp_foundation" and edge.target == pilot_id
            for edge in edges
        ):
            edges.append(
                TaskGraphEdge(
                    source="grp_foundation",
                    target=pilot_id,
                    reason="foundation_to_pilot",
                )
            )
        # Integration/final are appended deterministically (0-Token).
        leaf_ids = [
            nid
            for nid in slice_nodes
            if not any(nid in deps for deps in dep_map.values())
        ] or [pilot_id]
        feature_waves = []
        integration_node = TaskGraphNode(
            node_id="grp_integration",
            title="跨模块联调核验",
            kind="integration_check",
            wave_index=2,
            is_core=True,
            base_minutes=1.0,
            tasks=[
                TaskSpec(
                    task_id="grp_integration_check",
                    group_id="grp_integration",
                    discipline="foundation",
                    title="跨模块接口与资产闭合核验",
                    slot="deterministic",
                    req_ids=[],
                    requirement_summary="0-Token 检查全部模块导出/导入闭合与 asset_manifest.json 完整性",
                    write_scopes=[],
                    asset_ids=[],
                    acceptance_clauses=["零缺失导出函数、零未注册 asset_id、静态入口完整"],
                    base_minutes=1.0,
                    est_minutes=1.0,
                )
            ],
        )
        nodes.append(integration_node)
        for leaf_id in leaf_ids:
            edges.append(
                TaskGraphEdge(
                    source=leaf_id,
                    target="grp_integration",
                    reason="slice_to_integration",
                )
            )
        final_node = TaskGraphNode(
            node_id="grp_final_release",
            title="总终验与封版门禁",
            kind="final_release",
            wave_index=3,
            is_core=True,
            base_minutes=2.0,
            tasks=[
                TaskSpec(
                    task_id="grp_final_release_qa",
                    group_id="grp_final_release",
                    discipline="system",
                    title="无头引擎硬门与独立总终验",
                    slot="independent_qa",
                    req_ids=[r.req_id for r in bundle.system_requirements[:3]],
                    requirement_summary="执行真实引擎无头入口运行硬门与单次跨家族独立总终验",
                    write_scopes=[],
                    asset_ids=[],
                    acceptance_clauses=[
                        "零控制台报错、画布非纯色空白、可推进结局且独立终验通过"
                    ],
                    base_minutes=2.0,
                    est_minutes=2.0,
                )
            ],
        )
        nodes.append(final_node)
        edges.append(
            TaskGraphEdge(
                source="grp_integration",
                target="grp_final_release",
                reason="integration_to_final",
            )
        )

        # Topological wave assignment (foundation 0, then longest path depth).
        node_map = {node.node_id: node for node in nodes}
        incoming: dict[str, list[str]] = defaultdict(list)
        for edge in edges:
            incoming[edge.target].append(edge.source)
        depth: dict[str, int] = {"grp_foundation": 0}
        pending = [node.node_id for node in nodes if node.node_id != "grp_foundation"]
        guard = 0
        while pending and guard <= len(nodes) * 2:
            guard += 1
            progressed = False
            for nid in list(pending):
                deps = [d for d in incoming.get(nid, []) if d in node_map]
                if all(d in depth for d in deps):
                    depth[nid] = max((depth[d] + 1 for d in deps), default=1)
                    pending.remove(nid)
                    progressed = True
            if not progressed:
                break
        for node in nodes:
            if node.node_id in depth:
                node.wave_index = depth[node.node_id]
        feature_waves = [
            slice_nodes[nid].wave_index for nid in slice_nodes if not slice_nodes[nid].is_pilot_slice
        ]
        integration_node.wave_index = max([1, *feature_waves]) + 1
        final_node.wave_index = integration_node.wave_index + 1

        dag_ok, dag_errors = validate_dag_kahn(nodes, edges)
        if not dag_ok:
            return None, None, dag_errors, ""
        try:
            self._verify_exclusive_write_scopes(nodes)
        except WorkbenchError as exc:
            return None, None, [str(exc.envelope.meaning)], ""
        summary = ", ".join(f"{node.node_id}({node.kind})" for node in nodes)
        return nodes, edges, [], summary

    def _build_vertical_slice_dag(
        self,
        bundle: FrozenPlanBundle,
        plugin: Any,
        slot_calibrations: dict[str, tuple[float, float]],
    ) -> tuple[list[TaskGraphNode], list[TaskGraphEdge]]:
        manifest = plugin.manifest()
        lang_ext = "gd" if "gd" in str(getattr(manifest, "language", "")).lower() else "js"
        all_reqs = (
            list(bundle.system_requirements)
            + list(bundle.scene_requirements)
            + list(bundle.art_requirements)
            + list(bundle.audio_requirements)
        )
        module_map = {m.module_id: m for m in bundle.modules}
        audio_contract = build_audio_contract(bundle)
        nodes: list[TaskGraphNode] = []
        edges: list[TaskGraphEdge] = []

        # 1. Wave 0: Foundation (0-token scaffold)
        foundation_task = TaskSpec(
            task_id="grp_foundation_scaffold",
            group_id="grp_foundation",
            discipline="foundation",
            title="引擎底座脚手架与资产加载器",
            slot="deterministic",
            req_ids=[],
            requirement_summary="0-Token 注入基础工程结构、统一运行时与空 asset_manifest.json",
            write_scopes=self._get_scopes(plugin, "foundation", "foundation", "core"),
            asset_ids=[],
            acceptance_clauses=["工程入口与 asset_manifest.json 合法存在且无语法错误"],
            base_minutes=1.0,
            est_minutes=1.0,
        )
        foundation_node = TaskGraphNode(
            node_id="grp_foundation",
            title="技术底座（Wave 0）",
            kind="foundation",
            wave_index=0,
            is_core=True,
            base_minutes=1.0,
            tasks=[foundation_task],
        )
        nodes.append(foundation_node)

        # 2. Wave 1: Pilot Slice (mapped to core_loop highlight anchor)
        core_anchor: HighlightAnchor | None = next(
            (a for a in bundle.highlight_anchors if a.kind == "core_loop"),
            bundle.highlight_anchors[0] if bundle.highlight_anchors else None,
        )
        pilot_mod_ids: list[str] = []
        if core_anchor and core_anchor.related_module_ids:
            pilot_mod_ids = [mid for mid in core_anchor.related_module_ids if mid in module_map]
        if not pilot_mod_ids and bundle.modules:
            pilot_mod_ids = [bundle.modules[0].module_id]
        pilot_mods = [module_map[mid] for mid in pilot_mod_ids if mid in module_map]
        pilot_reqs = [r for r in all_reqs if r.module_id in pilot_mod_ids] if pilot_mod_ids else all_reqs[:4]

        pilot_tasks = self._build_tasks_for_slice(
            group_id="grp_pilot_slice",
            modules=pilot_mods,
            reqs=pilot_reqs,
            plugin=plugin,
            slot_calibrations=slot_calibrations,
            default_title_prefix="最小可玩切片",
            audio_contract=audio_contract,
            copywriting=getattr(bundle, "copywriting", None),
        )
        pilot_node = TaskGraphNode(
            node_id="grp_pilot_slice",
            title=core_anchor.title if core_anchor else "最小可玩垂直切片",
            kind="pilot_slice",
            wave_index=1,
            module_ids=pilot_mod_ids,
            req_ids=list(dict.fromkeys(r.req_id for r in pilot_reqs)),
            is_pilot_slice=True,
            is_human_inspect_anchor=True,
            highlight_anchor_id=core_anchor.anchor_id if core_anchor else "",
            highlight_anchor_title=core_anchor.title if core_anchor else "核心玩法闭环",
            player_check_hint=core_anchor.player_check_hint if core_anchor else "验证核心闭环可操作、有反馈、无报错。",
            is_core=True,
            base_minutes=3.0,
            tasks=pilot_tasks,
            exported_interfaces=[self._build_interface_for_module(m, lang_ext) for m in pilot_mods],
            asset_ids=list(dict.fromkeys(aid for t in pilot_tasks for aid in t.asset_ids)),
        )
        nodes.append(pilot_node)
        edges.append(TaskGraphEdge(source="grp_foundation", target="grp_pilot_slice", reason="foundation_to_pilot"))

        # 3. Wave 2+: 1–2 Feature Slices (mapped to remaining highlight anchors)
        remaining_anchors = [
            a for a in bundle.highlight_anchors if core_anchor is None or a.anchor_id != core_anchor.anchor_id
        ]
        remaining_mods = [m for m in bundle.modules if m.module_id not in pilot_mod_ids]
        assigned_req_ids = {r.req_id for r in pilot_reqs}
        remaining_reqs = [r for r in all_reqs if r.req_id not in assigned_req_ids]

        slice_specs: list[tuple[str, list[SkeletonModule], list[RequirementItem], HighlightAnchor | None, bool]] = []
        if remaining_mods or remaining_anchors:
            # Bucket into 1–2 balanced slices.
            if len(remaining_mods) >= 2:
                mid = (len(remaining_mods) + 1) // 2
                mod_groups = [remaining_mods[:mid], remaining_mods[mid:]]
            elif remaining_mods:
                mod_groups = [remaining_mods]
            else:
                mod_groups = [[]]

            for idx, mgroup in enumerate(mod_groups):
                anchor = remaining_anchors[idx] if idx < len(remaining_anchors) else None
                mids = {m.module_id for m in mgroup}
                if mids:
                    g_reqs = [r for r in remaining_reqs if r.module_id in mids]
                else:
                    g_reqs = remaining_reqs if idx == 0 else []
                is_core_slice = idx == 0 and len(mod_groups) == 1
                slice_specs.append((f"grp_feature_slice_{idx + 1}", mgroup, g_reqs, anchor, is_core_slice))
        else:
            slice_specs.append(("grp_feature_slice_1", [], remaining_reqs, None, False))

        feature_leaf_ids: list[str] = []
        max_feature_wave = 2
        for idx, (gid, mgroup, g_reqs, anchor, is_core_slice) in enumerate(slice_specs):
            f_title = anchor.title if anchor else f"扩展功能切片 {idx + 1}"
            f_tasks = self._build_tasks_for_slice(
                group_id=gid,
                modules=mgroup,
                reqs=g_reqs,
                plugin=plugin,
                slot_calibrations=slot_calibrations,
                default_title_prefix=f_title,
                audio_contract=audio_contract,
                copywriting=getattr(bundle, "copywriting", None),
            )
            f_node = TaskGraphNode(
                node_id=gid,
                title=f_title,
                kind="feature_slice",
                wave_index=2,
                module_ids=[m.module_id for m in mgroup],
                req_ids=list(dict.fromkeys(r.req_id for r in g_reqs)),
                is_pilot_slice=False,
                is_human_inspect_anchor=anchor is not None,
                highlight_anchor_id=anchor.anchor_id if anchor else "",
                highlight_anchor_title=anchor.title if anchor else "",
                player_check_hint=anchor.player_check_hint if anchor else "",
                is_core=is_core_slice,
                base_minutes=2.5,
                tasks=f_tasks,
                exported_interfaces=[self._build_interface_for_module(m, lang_ext) for m in mgroup],
                asset_ids=list(dict.fromkeys(aid for t in f_tasks for aid in t.asset_ids)),
            )
            split_children = self._split_oversized_slice(f_node)
            if len(split_children) == 1:
                nodes.append(f_node)
                edges.append(TaskGraphEdge(source="grp_pilot_slice", target=f_node.node_id, reason="pilot_gate"))
                feature_leaf_ids.append(f_node.node_id)
                max_feature_wave = max(max_feature_wave, f_node.wave_index)
            else:
                child_a, child_b = split_children
                nodes.extend([child_a, child_b])
                edges.append(TaskGraphEdge(source="grp_pilot_slice", target=child_a.node_id, reason="pilot_gate"))
                edges.append(TaskGraphEdge(source=child_a.node_id, target=child_b.node_id, reason="auto_split_sequence"))
                feature_leaf_ids.append(child_b.node_id)
                max_feature_wave = max(max_feature_wave, child_b.wave_index)

        # 4. Integration Check (0-token read-only cross-module closure)
        int_wave = max_feature_wave + 1
        int_task = TaskSpec(
            task_id="grp_integration_check",
            group_id="grp_integration",
            discipline="foundation",
            title="跨模块接口与资产闭合核验",
            slot="deterministic",
            req_ids=[],
            requirement_summary="0-Token 检查全部模块导出/导入闭合与 asset_manifest.json 完整性",
            write_scopes=[],
            asset_ids=[],
            acceptance_clauses=["零缺失导出函数、零未注册 asset_id、静态入口完整"],
            base_minutes=1.0,
            est_minutes=1.0,
        )
        nodes.append(
            TaskGraphNode(
                node_id="grp_integration",
                title="跨模块联调核验",
                kind="integration_check",
                wave_index=int_wave,
                is_core=True,
                base_minutes=1.0,
                tasks=[int_task],
            )
        )
        for leaf_id in feature_leaf_ids:
            edges.append(TaskGraphEdge(source=leaf_id, target="grp_integration", reason="slice_to_integration"))

        # 5. Final Release (read-only headless hard gate + independent QA)
        final_wave = int_wave + 1
        final_task = TaskSpec(
            task_id="grp_final_release_qa",
            group_id="grp_final_release",
            discipline="system",
            title="无头引擎硬门与独立总终验",
            slot="independent_qa",
            req_ids=[r.req_id for r in bundle.system_requirements[:3]],
            requirement_summary="执行真实引擎无头入口运行硬门与单次跨家族独立总终验",
            write_scopes=[],
            asset_ids=[],
            acceptance_clauses=["零控制台报错、画布非纯色空白、可推进结局且独立终验通过"],
            base_minutes=2.0,
            est_minutes=2.0,
        )
        nodes.append(
            TaskGraphNode(
                node_id="grp_final_release",
                title="总终验与封版门禁",
                kind="final_release",
                wave_index=final_wave,
                is_core=True,
                base_minutes=2.0,
                tasks=[final_task],
            )
        )
        edges.append(TaskGraphEdge(source="grp_integration", target="grp_final_release", reason="integration_to_final"))

        return nodes, edges

    def _verify_exclusive_write_scopes(self, nodes: list[TaskGraphNode]) -> None:
        owner: dict[str, str] = {}
        overlaps: list[str] = []
        for node in nodes:
            for task in node.tasks:
                for raw_scope in task.write_scopes:
                    if _is_shared_manifest_scope(raw_scope):
                        continue
                    norm = _normalize_scope(raw_scope)
                    if not norm:
                        continue
                    if norm in owner and owner[norm] != task.task_id:
                        overlaps.append(f"{raw_scope} ({owner[norm]} ↔ {task.task_id})")
                    else:
                        owner[norm] = task.task_id
        if overlaps:
            raise WorkbenchError(
                "L2_DAG_INVALID",
                meaning=f"检测到任务独占写域冲突：{', '.join(overlaps)}",
                details={"overlaps": overlaps},
            )

    def _collect_req_texts(self, bundle: FrozenPlanBundle) -> list[str]:
        items = (
            list(bundle.system_requirements)
            + list(bundle.scene_requirements)
            + list(bundle.art_requirements)
            + list(bundle.audio_requirements)
        )
        texts = [f"{r.title}：{r.description}。验收：{r.acceptance_criteria}" for r in items]
        for taboo in bundle.hard_constraints.taboos:
            if taboo.strip():
                texts.append(f"禁止 {taboo.strip()}")
        return texts

    async def _generate_acceptance_scenarios(
        self,
        *,
        project_id: str,
        execution_mode: str,
        bundle: FrozenPlanBundle,
    ) -> list[AcceptanceScenario]:
        if execution_mode == "real":
            # Real mode NEVER silently falls back to hardcoded templates.
            try:
                payload, _meta = await self.llm_client.invoke_structured(
                    slot="independent_qa",
                    schema=_ScenarioListPayload,
                    system_prompt=(
                        "你是游策工作台独立审校官。请基于冻结策划包生成 3-5 条可执行的游戏验收场景，"
                        "每条必须包含非空 steps、可验证的 assertions（支持 >=, <=, >, <）与 forbidden_events。"
                        "条款明确给出可观测行为时，在 runtime_steps 里以 act、tick、assert 写出输入、时间和结果，"
                        "场景仅关联同一玩法切片的需求。assert 的 path 对应真实游戏状态，尽量覆盖边界条件。"
                        "每项 assert 填写 requirement_id 和 acceptance_criteria 中对应的逐字原文 criterion。"
                        "不同场景从初始状态运行。"
                        "只编写冻结条款已明确支持的比较值和动作，不猜测次数、阈值或允许误差。"
                        "含义有歧义或需要主观试听的条款，在人工步骤写清待确认点，runtime_steps 留空。"
                    ),
                    user_prompt=json.dumps(
                        {
                            "spec_version": bundle.spec_version,
                            "pitch_10s": bundle.pitch_10s,
                            "experience_beats": [b.model_dump() for b in bundle.experience_beats],
                            "highlight_anchors": [a.model_dump() for a in bundle.highlight_anchors],
                            "taboos": bundle.hard_constraints.taboos,
                            # REV-06: the whole current bundle is used, never a
                            # truncated slice that would hide new requirements.
                            "system_requirements": [r.model_dump() for r in bundle.system_requirements],
                            "scene_requirements": [r.model_dump() for r in bundle.scene_requirements],
                            "art_requirements": [r.model_dump() for r in bundle.art_requirements],
                            "audio_requirements": [r.model_dump() for r in bundle.audio_requirements],
                        },
                        ensure_ascii=False,
                    ),
                    project_id=project_id,
                )
            except WorkbenchError as err:
                self.projects.record_model_failure_attention(
                    project_id, layer="l2", slot="independent_qa", error=err
                )
                raise
            scenarios = self._filter_scenarios_to_bundle(list(payload.scenarios), bundle)
            requirements = self._bundle_reqs_by_id(bundle)
            for scenario in scenarios:
                assertions = [step for step in scenario.runtime_steps if step.op == "assert"]
                if not scenario.runtime_steps:
                    continue
                runtime_issues = [
                    runtime_assertion_issue(step) for step in assertions
                ]
                invalid = not assertions or any(
                    step.requirement_id not in scenario.target_req_ids
                    or step.requirement_id not in requirements
                    or " ".join(step.criterion.split()) not in
                       " ".join(requirements[step.requirement_id].acceptance_criteria.split())
                    or (type(step.expected) in (int, float) and not any(
                        float(number) == step.expected
                        for number in re.findall(r"(?<![\w.])-?\d+(?:\.\d+)?", step.criterion, flags=re.ASCII)
                    ))
                    for step in assertions
                ) or any(runtime_issues)
                if invalid:
                    scenario.runtime_steps = []
                    if any(runtime_issues):
                        scenario.self_check_notes.append(
                            "运行验收期望值含未解析符号或类型不匹配，已退出自动验收；"
                            "需确认条款与比较值并冻结为具体字面量后再转为自动验收。"
                        )
                    else:
                        scenario.self_check_notes.append("实测断言依据不足，需确认条款与比较值后再转为自动验收。")
            return scenarios

        # Mock mode: deterministic scenarios directly derived from frozen bundle.
        scenarios: list[AcceptanceScenario] = []
        forbidden_base = ["控制台报错", "未捕获异常", "画布纯色空白"]
        for t in bundle.hard_constraints.taboos:
            if t.strip():
                forbidden_base.append(t.strip())

        for idx, anchor in enumerate(bundle.highlight_anchors[:3], start=1):
            related_reqs = [
                r.req_id
                for r in bundle.system_requirements
                if r.module_id in anchor.related_module_ids
            ]
            # REV-06: assertions carry the current version's acceptance criteria
            # for every linked requirement, not only the anchor hint.
            criteria_assertions = [
                f"[{r.req_id}] {r.acceptance_criteria.strip()}"
                for r in bundle.system_requirements
                if r.req_id in related_reqs and r.acceptance_criteria.strip()
            ]
            scenarios.append(
                AcceptanceScenario(
                    scenario_id=f"scn_{idx}_{anchor.anchor_id}",
                    title=f"验收场景 {idx} · {anchor.title}",
                    target_req_ids=related_reqs,
                    steps=[
                        "启动游戏入口并等待首帧渲染完成",
                        f"执行「{anchor.title}」对应的核心玩家操作",
                        "持续观察状态变化与界面反馈至少 3 秒",
                    ],
                    assertions=[
                        anchor.player_check_hint or f"「{anchor.title}」反馈清晰可见",
                        *criteria_assertions,
                        "fps >= 1",
                        "error_count <= 0",
                    ],
                    forbidden_events=list(forbidden_base),
                )
            )
        # Cover every remaining current requirement (system/scene/art/audio) with
        # its acceptance criteria so no new-version requirement is left without a
        # re-acceptance scenario after a controlled revision.
        covered = {rid for scn in scenarios for rid in scn.target_req_ids}
        all_reqs = [
            *bundle.system_requirements,
            *bundle.scene_requirements,
            *bundle.art_requirements,
            *bundle.audio_requirements,
        ]
        for r in all_reqs:
            if r.req_id in covered:
                continue
            criteria = (getattr(r, "acceptance_criteria", "") or "").strip() or "满足验收标准"
            scenarios.append(
                AcceptanceScenario(
                    scenario_id=f"scn_req_{r.req_id}",
                    title=f"验收场景 · {getattr(r, 'title', r.req_id)}",
                    target_req_ids=[r.req_id],
                    steps=[
                        "启动游戏入口并等待首帧渲染完成",
                        f"完成与需求「{getattr(r, 'title', r.req_id)}」对应的玩家操作路径",
                        "持续观察状态变化与界面反馈至少 3 秒",
                    ],
                    assertions=[
                        f"[{r.req_id}] {criteria}",
                        "fps >= 1",
                        "error_count <= 0",
                    ],
                    forbidden_events=list(forbidden_base),
                )
            )
            covered.add(r.req_id)
        if not scenarios:
            scenarios.append(
                AcceptanceScenario(
                    scenario_id="scn_1_core",
                    title="验收场景 1 · 核心可玩闭环",
                    target_req_ids=[r.req_id for r in bundle.system_requirements[:2]],
                    steps=["打开游戏入口", "完成一次核心操作交互", "触发结算界面"],
                    assertions=["画布非空白且有可见反馈", "score >= 0"],
                    forbidden_events=list(forbidden_base),
                )
            )
        return self._filter_scenarios_to_bundle(scenarios, bundle)

    @staticmethod
    def _filter_scenarios_to_bundle(
        scenarios: list[AcceptanceScenario],
        bundle: FrozenPlanBundle,
    ) -> list[AcceptanceScenario]:
        """REV-06: drop references to requirements absent from the current bundle.

        A scenario that only referred to removed (old-version) requirements is
        discarded so old-version-only scenarios cannot survive a revision.
        """
        current_ids = {
            r.req_id
            for group in (
                getattr(bundle, "system_requirements", []),
                getattr(bundle, "scene_requirements", []),
                getattr(bundle, "art_requirements", []),
                getattr(bundle, "audio_requirements", []),
            )
            for r in group
        }
        filtered: list[AcceptanceScenario] = []
        for scn in scenarios:
            target_ids = list(scn.target_req_ids)
            kept = [rid for rid in target_ids if rid in current_ids]
            if target_ids and not kept:
                continue
            if kept != target_ids:
                scn = scn.model_copy(update={"target_req_ids": kept})
            filtered.append(scn)
        return filtered

    async def _evaluate_scope_guard(
        self,
        *,
        project_id: str,
        execution_mode: str,
        tweak_text: str,
        node: TaskGraphNode,
        bundle: FrozenPlanBundle | None,
        l2: L2State,
        time_budget_minutes: float,
    ) -> ScopeGuardDecision:
        low_text = tweak_text.lower()
        # Stage 1: 0-token hard bounds.
        hit_keyword = next((kw for kw in OUT_OF_SCOPE_KEYWORDS if kw.lower() in low_text), None)
        if hit_keyword:
            return ScopeGuardDecision(
                in_scope=False,
                stage1_passed=False,
                stage2_passed=False,
                reason=f"命中越界意图「{hit_keyword}」，属于需修订策划案的大改动。",
                target_disciplines=[],
                est_rework_minutes=8.0,
            )

        if bundle is not None:
            for taboo in bundle.hard_constraints.taboos:
                t_clean = taboo.strip()
                if t_clean and t_clean.lower() in low_text:
                    return ScopeGuardDecision(
                        in_scope=False,
                        stage1_passed=False,
                        stage2_passed=False,
                        reason=f"触碰冻结策划案禁忌条款「{t_clean}」。",
                        target_disciplines=[],
                        est_rework_minutes=6.0,
                    )

        # Deterministic discipline classification.
        matched_disciplines: list[str] = []
        for disc, kws in DISCIPLINE_KEYWORDS.items():
            if any(kw.lower() in low_text for kw in kws):
                matched_disciplines.append(disc)
        if not matched_disciplines:
            matched_disciplines = ["art"]

        est_rework = 2.5 if "system" in matched_disciplines else 1.2
        elapsed = sum(n.actual_minutes for n in l2.nodes)
        rem = l2.schedule.estimated_remaining_minutes if l2.schedule else 0.0
        # BUD-01/BUD-02: judge against the single authoritative ledger limit
        # (latest human-authorized total), not the raw original budget.
        ensure_budget_ledger(l2, time_budget_minutes)
        sync_budget_ledger(l2, time_budget_minutes)
        limit = l2.budget.effective_authorized()
        if limit is not None and (elapsed + rem + est_rework) > limit:
            return ScopeGuardDecision(
                in_scope=False,
                stage1_passed=False,
                stage2_passed=False,
                reason=(
                    f"预计返工 +{est_rework:.1f} 分钟将超出当前已授权总预算 {limit:.1f} 分钟"
                    f"（原始预算 {time_budget_minutes:.1f} 分钟），需升级紧急裁决室权衡。"
                ),
                target_disciplines=matched_disciplines,
                est_rework_minutes=est_rework,
            )

        # Stage 2: fast_utility semantic check in real mode; deterministic in mock mode.
        if execution_mode == "real":
            try:
                verdict, _meta = await self.llm_client.invoke_structured(
                    slot="fast_utility",
                    schema=_ScopeGuardPayload,
                    system_prompt=(
                        "你是 L2 Scope Guard 语义复核官。判断玩家的微调诉求是否仍在冻结策划案允许的"
                        "单切片局部微调范围内，并返回需要热返工的工种（art/audio/narrative/system）。"
                    ),
                    user_prompt=json.dumps(
                        {
                            "slice_title": node.title,
                            "tweak_request": tweak_text,
                            "art_style_lock": bundle.hard_constraints.art_style_lock if bundle else "",
                            "taboos": bundle.hard_constraints.taboos if bundle else [],
                            "heuristic_disciplines": matched_disciplines,
                        },
                        ensure_ascii=False,
                    ),
                    project_id=project_id,
                )
            except WorkbenchError as err:
                self.projects.record_model_failure_attention(
                    project_id, layer="l2", slot="fast_utility", error=err
                )
                raise
            valid_discs = [d for d in verdict.target_disciplines if d in ("art", "audio", "narrative", "system")]
            return ScopeGuardDecision(
                in_scope=verdict.in_scope,
                stage1_passed=True,
                stage2_passed=verdict.in_scope,
                reason=verdict.reason,
                target_disciplines=valid_discs or matched_disciplines,
                est_rework_minutes=round(max(0.5, verdict.est_rework_minutes), 2),
            )

        return ScopeGuardDecision(
            in_scope=True,
            stage1_passed=True,
            stage2_passed=True,
            reason="符合单切片局部热微调边界，未改变核心规则与模块结构。",
            target_disciplines=matched_disciplines,
            est_rework_minutes=est_rework,
        )

    async def _generate_adjudication_plan_with_architect(
        self,
        *,
        project_id: str,
        trigger: AdjudicationTrigger,
        title: str,
        problem_statement: str,
        snapshot: SituationSnapshot,
        target_group_id: str,
        nodes: list[TaskGraphNode],
        eligible_cut_ids: list[str],
        reusable_ids: list[str],
        a_delta: float,
        b_delta: float,
        base_projected: float,
        limit_floor: float,
        elapsed: float,
    ) -> _AdjudicationPlanLLMOutput:
        material = {
            "trigger": trigger,
            "case_title": title,
            "problem_statement": problem_statement,
            "target_group_id": target_group_id,
            "situation_snapshot": snapshot.model_dump(mode="json"),
            "eligible_cut_node_ids": eligible_cut_ids,
            "reusable_node_ids": reusable_ids,
            "estimates": {
                "a_delta_minutes": a_delta,
                "b_delta_minutes": b_delta,
                "base_projected_minutes": base_projected,
                "authorized_minutes": limit_floor,
                "elapsed_minutes": elapsed,
            },
            "nodes": [
                {
                    "node_id": node.node_id,
                    "title": node.title,
                    "kind": node.kind,
                    "status": node.status,
                    "is_core": node.is_core,
                    "est_minutes": node.est_minutes,
                    "module_ids": list(node.module_ids),
                }
                for node in nodes
                if node.status != "cut"
            ],
        }
        system_prompt = (
            "你是游策工作台的 L2 架构师，负责在紧急裁决室中统筹生成 3 套带时间账单的量化方案："
            "A_workaround（保工期绕行，不改冻结策划案）、B_revise_spec（定向修订策划案并受控升版，"
            "仅标脏受影响切片、未变切片复用）、C_scope_tradeoff（执行与 B 相同的定向修订，同时裁剪非核心支线）。"
            "必须恰好输出 A_workaround / B_revise_spec / C_scope_tradeoff 各 1 个选项，每项完整填写"
            " title、description、tradeoff_note、keeps、loses，写清预计投入、保住什么、失去或降级什么、是否需要重新验收。"
            "cut_node_ids 只能从 eligible_cut_node_ids 中选择；当存在可裁节点时方案 C 至少选择一个，否则留空。"
            "不得编造不存在的节点或需求编号，不得把未经批准的投入写成已授权；只输出严格合法 JSON。"
        )
        base_prompt = "当前项目态势与 0-Token 量化账单：\n" + json.dumps(material, ensure_ascii=False)
        errors: list[str] = []
        last_errors: list[str] = []
        for attempt in range(3):
            user_prompt = base_prompt
            if errors:
                user_prompt += (
                    "\n\n【上一轮裁决方案未通过 0-Token 校验，请逐条修正后重新输出完整 3 套方案】\n"
                    + "\n".join(f"- {item}" for item in errors)
                )
            payload, _meta = await self.llm_client.invoke_structured(
                slot="architect",
                schema=_AdjudicationPlanLLMOutput,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                project_id=project_id,
            )
            output = (
                payload
                if isinstance(payload, _AdjudicationPlanLLMOutput)
                else _AdjudicationPlanLLMOutput.model_validate(payload)
            )
            errors = self._validate_adjudication_plan_output(output, eligible_cut_ids)
            if not errors:
                self.event_bus.emit_event(
                    project_id=project_id,
                    layer="l2",
                    kind="adjudication_architect_plan_generated",
                    actor="L2 架构师",
                    title="架构师 AI 生成 3 套时间账单裁决方案",
                    message=(output.rationale or "已生成方案 A/B/C 并等待人类拍板")[:500],
                    payload={
                        "attempts": attempt + 1,
                        "option_ids": [item.option_id for item in output.options],
                        "cut_node_ids": output.cut_node_ids,
                    },
                )
                return output
            last_errors = list(errors)
            self.event_bus.emit_event(
                project_id=project_id,
                layer="l2",
                kind="adjudication_architect_plan_validation_failed",
                actor="L2 架构师",
                title=f"架构师 AI 裁决方案未通过 0-Token 校验（第 {attempt + 1} 轮）",
                message="；".join(errors)[:500],
                payload={"attempt": attempt + 1, "errors": errors},
            )
        raise WorkbenchError(
            "L2_ADJUDICATION_PLAN_INVALID",
            layer="l2",
            meaning=(
                "架构师 AI 连续 3 轮未通过裁决方案 0-Token 校验："
                + "；".join(last_errors)[:300]
            ),
            details={"errors": last_errors},
        )

    @staticmethod
    def _validate_adjudication_plan_output(
        output: _AdjudicationPlanLLMOutput,
        eligible_cut_ids: list[str],
    ) -> list[str]:
        errors: list[str] = []
        expected = {"A_workaround", "B_revise_spec", "C_scope_tradeoff"}
        ids = [item.option_id for item in output.options]
        if len(output.options) != 3 or set(ids) != expected or len(set(ids)) != 3:
            errors.append(
                "options 必须恰好包含 A_workaround / B_revise_spec / C_scope_tradeoff 各 1 个"
            )
        for item in output.options:
            for field in ("title", "description", "tradeoff_note", "keeps", "loses"):
                if not str(getattr(item, field, "") or "").strip():
                    errors.append(f"{item.option_id} 缺少 {field}")
        cut_ids = list(dict.fromkeys(cid.strip() for cid in output.cut_node_ids if cid.strip()))
        invalid = [cid for cid in cut_ids if cid not in set(eligible_cut_ids)]
        if invalid:
            errors.append(f"cut_node_ids 包含不可裁剪节点：{invalid}")
        if eligible_cut_ids and not cut_ids:
            errors.append("当前存在可裁非核心支线，方案 C 必须在 cut_node_ids 中至少选择一个合法节点")
        return errors

    async def _open_adjudication_case(
        self,
        *,
        project_id: str,
        l2: L2State,
        trigger: AdjudicationTrigger,
        title: str,
        problem_statement: str,
        target_group_id: str,
        time_budget_minutes: float = 0.0,
        failure_receipt: MergeAndVerifyReceipt | None = None,
    ) -> AdjudicationCase:
        # Step 1: Freeze dispatch immediately.
        l2.status = "AWAITING_ADJUDICATION"

        node_map = {n.node_id: n for n in l2.nodes}
        active_nodes = [n for n in l2.nodes if n.status != "cut"]
        completed_count = sum(1 for n in active_nodes if n.status == "merged")
        elapsed = round(sum(n.actual_minutes for n in l2.nodes), 2)
        rem_critical = l2.schedule.estimated_remaining_minutes if l2.schedule else 0.0
        margin = l2.schedule.budget_margin_minutes if l2.schedule else 0.0
        ledger = ensure_budget_ledger(l2, time_budget_minutes)
        ledger = sync_budget_ledger(l2, time_budget_minutes)
        base_projected = round(ledger.estimated_total_minutes, 2)
        limit_now = ledger.effective_authorized()
        limit_floor = float(limit_now) if limit_now is not None else base_projected

        resolved_target = target_group_id if target_group_id in node_map else self._pick_overrun_target_group(l2.nodes)
        seed_ids = {resolved_target} if resolved_target and resolved_target in node_map else set()
        dirty_ids, reusable_ids = compute_transitive_dirty_nodes(seed_ids, l2.nodes, l2.edges)

        row_meta, l1, _, l3 = self.projects.load_all(project_id)
        if failure_receipt is None and trigger in ("l3_circuit_breaker", "time_budget_overrun"):
            failure_receipt = next((
                receipt for receipt in reversed(l3.receipts)
                if receipt.group_id == resolved_target and receipt.receipt_kind != "placeholder"
            ), None)
        target = node_map.get(resolved_target)
        technical = is_technical_adjudication(trigger, target, failure_receipt)
        structural_request = trigger in ("player_revision_request", "scope_guard_violation") and bool(
            _revision_structural_intent(problem_statement)
        )
        can_revise = bool(
            not technical and not structural_request and target and target.status != "cut"
            and self._bundle_reqs_by_id(l1.frozen_bundle).keys() & set(target.req_ids)
        )
        cut_candidates = eligible_adjudication_cut_ids(l2, resolved_target) if can_revise else set()
        eligible_cut_ids = [node.node_id for node in l2.nodes if node.node_id in cut_candidates]
        cut_node_ids = eligible_cut_ids[-1:]
        cut_saved = round(sum(node_map[nid].est_minutes for nid in cut_node_ids if nid in node_map), 2)

        target_est = node_map[resolved_target].est_minutes if resolved_target in node_map else 2.0
        dirty_est = sum(node_map[nid].est_minutes for nid in dirty_ids if nid in node_map)

        a_delta = round(max(0.5, target_est) if technical else max(1.0, min(3.0, target_est * 0.4)), 1)
        b_delta = round(max(2.0, dirty_est * 0.75 + 1.5), 1)
        c_delta = round(b_delta - cut_saved, 1)

        a_projected = round(max(base_projected + a_delta, elapsed), 2)
        b_projected = round(max(base_projected + b_delta, elapsed), 2)
        c_projected = round(max(base_projected + b_delta - cut_saved, elapsed), 2)
        overrun_now = round(max(0.0, base_projected - limit_floor), 2)

        reusable_for_a = [
            n.node_id for n in l2.nodes if n.status == "merged" and n.node_id not in seed_ids
        ]
        # Step 2: Situation Snapshot.
        snapshot = SituationSnapshot(
            completed_slices=completed_count,
            total_slices=len(active_nodes),
            elapsed_minutes=elapsed,
            remaining_critical_minutes=rem_critical,
            budget_margin_minutes=margin,
            reusable_merged_slices=reusable_ids,
            blocked_group_id=resolved_target,
            error_summary=problem_statement,
        )

        if row_meta.get("execution_mode") == "real" and eligible_cut_ids:
            try:
                ai_plan = await self._generate_adjudication_plan_with_architect(
                    project_id=project_id,
                    trigger=trigger,
                    title=title,
                    problem_statement=problem_statement,
                    snapshot=snapshot,
                    target_group_id=resolved_target,
                    nodes=l2.nodes,
                    eligible_cut_ids=eligible_cut_ids,
                    reusable_ids=list(reusable_ids),
                    a_delta=a_delta,
                    b_delta=b_delta,
                    base_projected=base_projected,
                    limit_floor=limit_floor,
                    elapsed=elapsed,
                )
            except WorkbenchError as error:
                self.event_bus.emit_event(
                    project_id=project_id, layer="l2", kind="adjudication_architect_plan_unavailable",
                    actor="紧急裁决室", title="使用已校验的支线清单生成裁决",
                    message=error.meaning, payload={"cut_node_ids": cut_node_ids},
                )
            else:
                cut_node_ids = list(dict.fromkeys(cid.strip() for cid in ai_plan.cut_node_ids if cid.strip()))
                cut_saved = round(sum(node_map[nid].est_minutes for nid in cut_node_ids), 2)
                c_delta = round(b_delta - cut_saved, 1)
                c_projected = round(max(base_projected + b_delta - cut_saved, elapsed), 2)

        # Render the actions implemented by the decision handler. The model can
        # rank eligible cuts, but its prose cannot authorize additional actions.
        budget_involved = limit_now is not None and (overrun_now > 0 or trigger == "time_budget_overrun")
        classic_options = [
            AdjudicationOption(
                option_id="A_workaround",
                title="方案 A · 按现行策划重做",
                description="按现行冻结契约重新派发并验收此切片。",
                delta_minutes=a_delta,
                dirty_node_ids=sorted(seed_ids),
                reusable_node_ids=reusable_for_a,
                cut_node_ids=[],
                tradeoff_note="重新验收该切片，改动须符合现行冻结契约。",
                keeps="冻结策划案及其他已合流切片",
                loses="投入本次重做的时间",
                requires_reacceptance=True,
                projected_total_minutes=a_projected,
                new_authorized_minutes=round(max(limit_floor, a_projected), 2) if limit_now is not None else None,
                workaround_mode=True,
            ),
            AdjudicationOption(
                option_id="B_revise_spec",
                title="方案 B · 定向修订策划案",
                description="按裁决批注修订目标切片已冻结需求的标题、描述或验收标准。修订验证通过后升版并重新验收受影响切片。",
                delta_minutes=b_delta,
                dirty_node_ids=dirty_ids,
                reusable_node_ids=reusable_ids,
                cut_node_ids=[],
                tradeoff_note=f"预计新增 {b_delta:.1f} 分钟，批注需明确改法与验收标准。",
                keeps="未受影响的已合流切片",
                loses="新增修订与返工耗时，需复核受影响的方案与产物",
                requires_reacceptance=True,
                projected_total_minutes=b_projected,
                new_authorized_minutes=round(max(limit_floor, b_projected), 2) if limit_now is not None else None,
            ),
            AdjudicationOption(
                option_id="C_scope_tradeoff",
                title="方案 C · 修订并裁减支线",
                description="按批注执行方案 B 的受控修订，同时裁减列出的非核心支线。修订与裁减一起提交。",
                delta_minutes=c_delta,
                dirty_node_ids=dirty_ids,
                reusable_node_ids=reusable_ids,
                cut_node_ids=cut_node_ids,
                tradeoff_note=f"裁减支线预计节省 {cut_saved:.1f} 分钟，批注需明确改法与验收标准。",
                keeps="核心交付及未受影响的已合流切片",
                loses=f"裁减非核心范围：{', '.join(cut_node_ids)}",
                requires_reacceptance=True,
                projected_total_minutes=c_projected,
                new_authorized_minutes=round(max(limit_floor, c_projected), 2) if limit_now is not None else None,
            ),
        ]
        budget_options = [
            AdjudicationOption(
                option_id="D_add_budget",
                title="方案 D · 追加预算继续",
                description=(
                    "由人类追加预算授权覆盖预计超支后按现行计划继续。"
                    if overrun_now > 0 else "由人类明确追加分钟数或设为不限时，继续按现行计划执行。"
                ),
                delta_minutes=round(max(overrun_now, 0.0), 2),
                dirty_node_ids=[],
                reusable_node_ids=[n.node_id for n in l2.nodes if n.status == "merged"],
                cut_node_ids=[],
                tradeoff_note=(
                    f"当前预计总耗时 {base_projected:.1f} 分钟，已授权 {limit_floor:.1f} 分钟，"
                    f"超出 {overrun_now:.1f} 分钟。"
                    if overrun_now > 0 else "当前预计工期在授权内。追加预算会提高可投入的上限。"
                ),
                keeps="原计划范围、质量目标与全部已合流切片",
                loses="总耗时与成本上升（需追加预算授权）",
                requires_reacceptance=False,
                projected_total_minutes=base_projected,
                new_authorized_minutes=base_projected if overrun_now > 0 else None,
            ),
            AdjudicationOption(
                option_id="E_pause_or_stop",
                title="方案 E · 暂停派发",
                description=(
                    "立即暂停全部新波次派发，保留当前已合流交付物与工作区，以便稍后恢复。"
                ),
                delta_minutes=0.0,
                dirty_node_ids=[],
                reusable_node_ids=[n.node_id for n in l2.nodes if n.status == "merged"],
                cut_node_ids=[],
                tradeoff_note="不新增成本，但暂停推进与交付时间；已合流产物与工作区检查点完整保留。",
                keeps="已合流产物、工作区与可恢复检查点",
                loses="暂停期间的推进与交付时间",
                requires_reacceptance=True,
                projected_total_minutes=base_projected,
                new_authorized_minutes=None,
            ),
        ]
        options = (classic_options if can_revise else classic_options[:1]) + (
            budget_options if budget_involved else budget_options[1:]
        )

        case = AdjudicationCase(
            case_id=f"adj_{uuid.uuid4().hex[:8]}",
            trigger=trigger,
            title=title,
            problem_statement=problem_statement,
            target_group_id=resolved_target,
            status="open",
            snapshot=snapshot,
            options=options,
            created_at=utc_now_iso(),
            budget=budget_context(l2, time_budget_minutes),
            budget_scope="project",
            merged_node_ids=[n.node_id for n in l2.nodes if n.status == "merged"],
            authorized_at_open_minutes=limit_now,
            projected_total_at_open_minutes=base_projected,
            last_updated_at=utc_now_iso(),
            budget_inquiry_reason=(problem_statement if budget_involved else ""),
            previous_authorization_minutes=(float(limit_now) if limit_now is not None else None),
            new_gap_minutes=round(max(0.0, overrun_now), 2),
            budget_updates=(
                [
                    f"初次询问：预计总耗时 {base_projected:.1f} 分钟，已授权 {limit_floor:.1f} 分钟，"
                    f"差额 {overrun_now:.1f} 分钟。"
                ]
                if budget_involved
                else []
            ),
        )
        case.options = available_adjudication_options(l2, case, l1.frozen_bundle, failure_receipt)
        l2.adjudication_cases.append(case)
        self.event_bus.emit_event(
            project_id=project_id,
            layer="l2",
            kind="adjudication_opened",
            actor="紧急裁决室",
            title=f"已开启 L2 紧急裁决：{title}",
            message=f"已冻结新波次派发，当前有 {len(case.options)} 套可执行方案。",
            payload={
                "case_id": case.case_id,
                "trigger": trigger,
                "target_group_id": resolved_target,
                "option_count": len(case.options),
                "budget": case.budget.model_dump(mode="json"),
            },
        )
        return case

    async def _ensure_budget_adjudication(
        self,
        project_id: str,
        l2: L2State,
        time_budget_minutes: float,
    ) -> AdjudicationCase:
        """Open (or merge into) the single project-scope unapproved-overrun case.

        BUD-04/05/06: only one open case exists at a time; a second budget shock
        while a case is open is merged into it as updated facts/options instead
        of stacking another question. A fresh case is opened only with a fresh
        reason: the projected total exceeds the latest explicit authorization.
        """
        l2.status = "AWAITING_ADJUDICATION"
        ledger = sync_budget_ledger(l2, time_budget_minutes, event_kind="overrun", source="budget_guard")
        limit = ledger.effective_authorized()
        limit_val = float(limit) if limit is not None else 0.0
        projected = round(ledger.estimated_total_minutes, 2)
        over = round(max(0.0, projected - limit_val), 2)
        open_case = next((c for c in l2.adjudication_cases if c.status == "open"), None)
        if open_case is not None:
            self._merge_budget_into_open_case(
                l2, open_case, projected=projected, limit_val=limit_val, over=over,
                time_budget_minutes=time_budget_minutes,
            )
            return open_case
        resolved = [c for c in l2.adjudication_cases if c.status == "resolved"]
        parent_id = resolved[-1].case_id if resolved else ""
        parent_note = ""
        if resolved:
            parent_note = (
                f" 上一次裁决（{parent_id}）选择 {resolved[-1].chosen_option_id} 后，"
                "最新预计总耗时仍超过已授权额度。"
            )
        case = await self._open_adjudication_case(
            project_id=project_id,
            l2=l2,
            trigger="time_budget_overrun",
            title="预计总耗时超出时间预算",
            problem_statement=(
                f"当前预计总耗时 {projected:.1f} 分钟超过当前授权预算 {limit_val:.1f} 分钟"
                f"（超出约 {over:.1f} 分钟），已冻结后续波次待人类拍板。{parent_note}"
            ),
            target_group_id="",
            time_budget_minutes=time_budget_minutes,
        )
        case.parent_case_id = parent_id
        case.budget_inquiry_reason = (
            f"预计总耗时 {projected:.1f} 分钟超过最近一次授权 {limit_val:.1f} 分钟，"
            f"本次需新增授权 {over:.1f} 分钟。"
        )
        case.previous_authorization_minutes = float(limit) if limit is not None else None
        case.new_gap_minutes = over
        case.budget_updates.append(
            f"再次询问的新理由：预计总耗时 {projected:.1f} 分钟 > 最近授权 {limit_val:.1f} 分钟"
            f"（新增需授权额度 {over:.1f} 分钟）。"
        )
        l2.status = "AWAITING_ADJUDICATION"
        return case

    def _merge_budget_into_open_case(
        self,
        l2: L2State,
        case: AdjudicationCase,
        *,
        projected: float,
        limit_val: float,
        over: float,
        time_budget_minutes: float,
    ) -> None:
        """BUD-06: merge newer budget facts and real choices into the open case."""
        stamp = utc_now_iso()
        entry = (
            f"[{stamp}] 预算更新：预计总耗时 {projected:.1f} 分钟，已授权 {limit_val:.1f} 分钟，"
            f"需追加授权 {over:.1f} 分钟。"
        )
        case.budget_updates.append(entry)
        case.budget = budget_context(l2, time_budget_minutes)
        case.budget_inquiry_reason = (
            f"预计总耗时 {projected:.1f} 分钟超过当前授权 {limit_val:.1f} 分钟，"
            f"本次需追加授权 {over:.1f} 分钟。"
        )
        case.previous_authorization_minutes = float(limit_val)
        case.new_gap_minutes = over
        case.last_updated_at = stamp
        d_option = next((o for o in case.options if o.option_id == "D_add_budget"), None)
        if d_option is None:
            merged_ids = [n.node_id for n in l2.nodes if n.status == "merged"]
            d_option = AdjudicationOption(
                option_id="D_add_budget",
                title="方案 D · 追加预算继续",
                description="保持原策划案与范围不变，由人类追加预算授权覆盖当前预计超支后继续按计划执行。",
                delta_minutes=round(max(over, 0.0), 2),
                dirty_node_ids=[],
                reusable_node_ids=merged_ids,
                cut_node_ids=[],
                tradeoff_note="",
                keeps="原计划范围、质量目标与全部已合流切片",
                loses="总耗时与成本上升（需追加预算授权）",
                requires_reacceptance=False,
                projected_total_minutes=projected,
                new_authorized_minutes=round(max(limit_val, projected), 2),
            )
            case.options.append(d_option)
        d_option.projected_total_minutes = projected
        d_option.delta_minutes = round(max(over, 0.0), 2)
        d_option.new_authorized_minutes = round(max(limit_val, projected), 2)
        d_option.tradeoff_note = (
            f"当前预计总耗时 {projected:.1f} 分钟，已授权 {limit_val:.1f} 分钟，超出 {over:.1f} 分钟；"
            "追加授权后不裁范围、不降质量，但总耗时与成本上升。"
        )
        e_option = next((o for o in case.options if o.option_id == "E_pause_or_stop"), None)
        if e_option is None:
            e_option = AdjudicationOption(
                option_id="E_pause_or_stop",
                title="方案 E · 暂停派发",
                description="立即暂停全部新波次派发，保留当前已合流交付物与工作区，以便稍后恢复。",
                delta_minutes=0.0,
                dirty_node_ids=[],
                reusable_node_ids=[n.node_id for n in l2.nodes if n.status == "merged"],
                cut_node_ids=[],
                tradeoff_note="不新增成本，但暂停推进与交付时间；已合流产物与工作区检查点完整保留。",
                keeps="已合流产物、工作区与可恢复检查点",
                loses="暂停期间的推进与交付时间",
                requires_reacceptance=True,
                projected_total_minutes=projected,
                new_authorized_minutes=None,
            )
            case.options.append(e_option)
        e_option.projected_total_minutes = projected

    # ------------------------------------------------------------------
    # Frozen slice contract (single source of truth for L3 prompts + QA)
    # ------------------------------------------------------------------
    _CONTRACT_NUMERIC_RE = re.compile(
        r"(?<![A-Za-z0-9_])([A-Za-z_][A-Za-z0-9_]*)\s*(>=|<=|==|!=|>|<|≥|≤)\s*"
        r"(-?\d+(?:\.\d+)?)\s*(分钟|秒|毫秒|次|个|颗|张|条|波|星|%|分|帧|像素|px|ms|s)?"
    )
    _CONTRACT_SNAKE_RE = re.compile(r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$")

    @classmethod
    def _contract_numeric_entries(cls, text: str, source: str) -> list[dict[str, str]]:
        entries: list[dict[str, str]] = []
        for m in cls._CONTRACT_NUMERIC_RE.finditer(text or ""):
            entries.append(
                {
                    "name": m.group(1),
                    "value": m.group(3),
                    "unit": m.group(4) or "",
                    "source": source,
                }
            )
        return entries

    @staticmethod
    def _contract_asset_path(
        scopes: list[str],
        index: int,
        count: int,
        ext: str,
        default_stem: str,
        default_dir: str,
    ) -> str:
        ext_l = ext.lower()
        norm = [str(s).replace("\\", "/").strip() for s in (scopes or [])]
        exact = [
            s
            for s in norm
            if s.lower().endswith(ext_l) and "*" not in s and "?" not in s
        ]
        if exact:
            if len(exact) == count and 0 <= index < count:
                return exact[index]
            return exact[0]
        wildcard = [s for s in norm if s.lower().endswith(ext_l)]
        if wildcard:
            return wildcard[0].replace("*", default_stem).replace("?", default_stem)
        clean = re.sub(r"[^A-Za-z0-9_.-]", "_", default_stem) or "asset"
        return f"{default_dir}/{clean}{ext_l}"

    @classmethod
    def _normalize_shared_art_asset_ownership(
        cls,
        nodes: list[TaskGraphNode],
        previous_contracts: dict[str, Any] | None = None,
    ) -> list[dict[str, str]]:
        """Keep one producer for every art asset across the whole plan.

        L1 may legitimately reference an existing asset from several slices
        (for example a shared character or animation).  Asset IDs are global
        manifest keys, so an already materialised slice (or, for a new plan,
        the earliest planned slice) is the sole art producer of that ID.
        Later slices reuse the registered file by reference and must not list
        the same asset ID in their own art task: their independent legacy
        write scopes would otherwise freeze a second, contradictory path and
        turn a planning conflict into endless art "naming" rework.

        Mutates only editable nodes' art tasks and returns the removed
        duplicate claims (used for audit events and contract refreezing).
        """
        prior_by_node = previous_contracts or {}
        claims: list[dict[str, Any]] = []
        for node in nodes:
            if node.status == "cut":
                continue
            prior = prior_by_node.get(node.node_id)
            if not isinstance(prior, dict):
                prior = node.slice_contract if isinstance(node.slice_contract, dict) else {}
            contract_paths: dict[str, str] = {}
            for entry in prior.get("file_assets") or []:
                if not isinstance(entry, dict) or entry.get("kind") != "svg":
                    continue
                aid = str(entry.get("asset_id") or "").strip()
                path = str(entry.get("path") or "").replace("\\", "/").strip()
                if aid and path:
                    contract_paths.setdefault(aid, path)
            for task in node.tasks:
                if task.discipline != "art":
                    continue
                ids = list(dict.fromkeys(str(aid) for aid in (task.asset_ids or []) if str(aid).strip()))
                for index, aid in enumerate(ids):
                    path = contract_paths.get(aid) or cls._contract_asset_path(
                        task.write_scopes, index, len(ids), ".svg", aid, "assets/svg"
                    )
                    claims.append(
                        {
                            "node": node,
                            "task": task,
                            "asset_id": aid,
                            "path": path,
                            "had_prior_claim": aid in contract_paths,
                            "index": index,
                        }
                    )

        by_asset: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for claim in claims:
            by_asset[claim["asset_id"]].append(claim)

        removed: list[dict[str, str]] = []
        emptied_tasks: set[tuple[str, str]] = set()
        for aid in sorted(by_asset):
            group = by_asset[aid]
            if len(group) <= 1:
                continue
            group.sort(
                key=lambda claim: (
                    # Committed slices keep the path recorded in the global
                    # manifest. Dirty slices retain their earlier path ahead
                    # of brand-new slices; a fresh plan simply uses DAG order.
                    0
                    if claim["node"].status in ("merged", "awaiting_inspect")
                    else 1
                    if claim["node"].status == "dirty"
                    else 2,
                    0 if claim["had_prior_claim"] else 1,
                    int(claim["node"].wave_index or 0),
                    claim["node"].node_id,
                    claim["task"].task_id,
                )
            )
            owner = group[0]
            for claim in group[1:]:
                node = claim["node"]
                task = claim["task"]
                # Already materialised slices cannot be rewritten in place;
                # their evidence is immutable. A genuine double-merge is left
                # for explicit reconciliation instead of silently editing it.
                if node.status in ("merged", "awaiting_inspect"):
                    continue
                if aid not in task.asset_ids:
                    continue
                remaining_ids = [item for item in task.asset_ids if item != aid]
                task.asset_ids = remaining_ids
                removed_scope = _normalize_scope(claim["path"])
                # One SVG requirement may bundle several asset IDs into one
                # file. Keep the write scope while any remaining asset owned by
                # this task still maps to that same file.
                remaining_paths = {
                    _normalize_scope(other["path"])
                    for other in claims
                    if other["task"] is task
                    and other["asset_id"] in remaining_ids
                }
                if removed_scope not in remaining_paths:
                    task.write_scopes = [
                        scope for scope in task.write_scopes
                        if _normalize_scope(scope) != removed_scope
                    ]
                task.minimal_context = {}
                if not task.asset_ids:
                    emptied_tasks.add((node.node_id, task.task_id))
                removed.append(
                    {
                        "asset_id": aid,
                        "path": claim["path"],
                        "owner_node_id": owner["node"].node_id,
                        "owner_path": str(owner["path"]),
                        "reused_by_node_id": node.node_id,
                        "reused_by_task_id": task.task_id,
                    }
                )
        if emptied_tasks:
            for node in nodes:
                if any(nid == node.node_id for nid, _ in emptied_tasks):
                    drop_ids = {tid for nid, tid in emptied_tasks if nid == node.node_id}
                    node.tasks = [task for task in node.tasks if task.task_id not in drop_ids]
        return removed

    @staticmethod
    def _slice_contract_digest(contract: dict[str, Any]) -> str:
        payload = {k: v for k, v in contract.items() if k != "digest"}
        raw = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    @classmethod
    def _slice_contract_content_digest(cls, contract: dict[str, Any]) -> str:
        content = {
            k: v
            for k, v in contract.items()
            if k not in ("contract_version", "digest", "frozen_at")
        }
        return cls._slice_contract_digest(content)

    @classmethod
    def _copy_key_referrers(cls, key: str, tasks: list[TaskSpec]) -> str:
        pat = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(key)}(?![A-Za-z0-9_])")
        refs: list[str] = []
        for t in tasks:
            text = " ".join(
                [
                    t.title or "",
                    t.requirement_summary or "",
                    *(t.acceptance_clauses or []),
                ]
            )
            if pat.search(text):
                refs.append(t.task_id)
        if not refs:
            refs = [t.task_id for t in tasks if t.discipline == "narrative"]
        if not refs:
            refs = [t.task_id for t in tasks]
        return ",".join(sorted(dict.fromkeys(refs)))

    def _project_workspace(self, project_id: str, l3: Any) -> Path:
        return Path(l3.workspace_dir) if l3.workspace_dir else self.settings.workspaces_dir / project_id

    def _project_audio_paths(self, project_id: str, l3: Any) -> dict[str, str]:
        return self._registered_audio_paths(self._project_workspace(project_id, l3))

    @staticmethod
    def _registered_audio_paths(workspace: Path) -> dict[str, str]:
        # The committed manifest preserves paths from earlier versions of the
        # workbench, even when a file has to be restored at its original path.
        try:
            manifest = json.loads((workspace / "asset_manifest.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        assets = manifest.get("assets") if isinstance(manifest, dict) else None
        paths: dict[str, str] = {}
        counts: dict[str, int] = defaultdict(int)
        for asset_id, entry in (assets.items() if isinstance(assets, dict) else ()):
            if not isinstance(entry, dict) or entry.get("kind") != "wav":
                continue
            path = str(entry.get("path") or "").replace("\\", "/")
            if (
                PurePosixPath(path).suffix.lower() == ".wav"
                and not any(char in path for char in ":*?[]")
                and all(part not in ("", ".", "..") for part in path.split("/"))
            ):
                paths[asset_id] = path
                counts[path.casefold()] += 1
        return {aid: path for aid, path in paths.items() if counts[path.casefold()] == 1}

    @staticmethod
    def _project_audio_path(asset_id: str, registered_audio: dict[str, str]) -> str:
        if asset_id in registered_audio:
            return registered_audio[asset_id]
        # Keep filenames short for Windows sandbox and snapshot nesting. Hash
        # the original ID so case and punctuation never turn into aliases.
        digest = hashlib.sha256(asset_id.encode("utf-8")).hexdigest()[:24]
        return f"assets/audio/shared/{digest}.wav"

    @staticmethod
    def _effective_audio_task_ids(task: TaskSpec, audio_contract: list[AudioAssetContractItem]) -> list[str]:
        ids = list(dict.fromkeys(task.asset_ids or []))
        planned = [item.asset_id for item in audio_contract]
        if planned and set(ids).issubset(planned):
            # Upgrade persisted plans that still carry a slice-local subset.
            return planned
        return ids

    def _build_slice_contract_content(
        self,
        l2: L2State,
        node: TaskGraphNode,
        bundle: Any,
        tasks: list[TaskSpec],
        registered_audio: dict[str, str],
    ) -> dict[str, Any]:
        req_by_id = self._bundle_reqs_by_id(bundle) if bundle is not None else {}
        reqs = [req_by_id[rid] for rid in node.req_ids if rid in req_by_id]
        audio_contract = build_audio_contract(bundle) if bundle is not None else []
        audio_map = {item.asset_id: item for item in audio_contract}
        ordered_tasks = sorted(tasks or [], key=lambda t: t.task_id)

        audio_assets: list[dict[str, str]] = []
        seen_audio_ids: set[str] = set()
        file_assets: list[dict[str, str]] = []
        for task in ordered_tasks:
            if task.discipline == "audio":
                for aid in self._effective_audio_task_ids(task, audio_contract):
                    if aid in seen_audio_ids:
                        continue
                    seen_audio_ids.add(aid)
                    path = self._project_audio_path(aid, registered_audio)
                    item = audio_map.get(aid)
                    audio_assets.append(
                        {
                            "asset_id": aid,
                            "path": path,
                            "kind": item.kind if item is not None else audio_kind_for_id(aid),
                            "label": item.label if item is not None else task.title,
                        }
                    )
            elif task.discipline in ("art", "narrative"):
                if task.discipline == "art":
                    ext, kind, default_dir = ".svg", "svg", "assets/svg"
                else:
                    ext, kind, default_dir = ".json", "narrative", "data"
                ids = list(dict.fromkeys(task.asset_ids or []))
                if not ids and task.discipline == "narrative":
                    ids = ["copy_" + re.sub(r"[^A-Za-z0-9_]", "_", task.task_id)]
                if not ids:
                    ids = [f"svg_{task.task_id}"]
                label = task.title
                if task.discipline == "art" and task.req_ids:
                    r0 = req_by_id.get(task.req_ids[0])
                    if r0 is not None and str(getattr(r0, "title", "") or "").strip():
                        label = str(r0.title)
                for idx, aid in enumerate(ids):
                    path = self._contract_asset_path(
                        task.write_scopes, idx, len(ids), ext, aid, default_dir
                    )
                    file_assets.append(
                        {"asset_id": aid, "path": path, "kind": kind, "label": label}
                    )
        audio_assets.sort(key=lambda e: (e["asset_id"], e["path"]))
        file_assets.sort(key=lambda e: (e["asset_id"], e["path"]))
        numeric_seen: set[tuple[str, str, str]] = set()
        numeric: list[dict[str, str]] = []

        def _add_numeric(entries: list[dict[str, str]]) -> None:
            for e in entries:
                key = (e["name"], e["value"], e["unit"])
                if key in numeric_seen:
                    continue
                numeric_seen.add(key)
                numeric.append(e)

        for r in reqs:
            rtext = " ".join(
                str(getattr(r, fld, "") or "")
                for fld in ("title", "description", "acceptance_criteria")
            )
            _add_numeric(
                self._contract_numeric_entries(rtext, str(getattr(r, "req_id", "")))
            )
        for task in ordered_tasks:
            ttext = "；".join(task.acceptance_clauses or [])
            _add_numeric(self._contract_numeric_entries(ttext, task.task_id))
        frozen_constants = list(
            getattr(bundle, "numeric_constants", None) or []
        ) if bundle is not None else []
        for item in frozen_constants:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            raw_val = item.get("value")
            value = "" if raw_val is None else str(raw_val).strip()
            if not name or not value:
                continue
            _add_numeric(
                [
                    {
                        "name": name,
                        "value": value,
                        "unit": str(item.get("unit") or "").strip(),
                        "source": str(item.get("source") or "frozen_l1").strip(),
                    }
                ]
            )
        numeric.sort(key=lambda e: (e["name"], e["value"], e["source"]))
        # Only finalized player-facing copy enters the frozen registry.
        # Requirements can also mention internal actions and event IDs.
        copywriting = getattr(bundle, "copywriting", None)
        table = node.ui_interaction_copy or getattr(copywriting, "interaction_copy", None) or []
        copy_by_key: dict[str, str] = {}
        if any(task.discipline == "narrative" for task in ordered_tasks):
            for item in table:
                if not isinstance(item, dict):
                    continue
                key = str(item.get("key") or item.get("id") or "").strip()
                text = item.get("text")
                if self._CONTRACT_SNAKE_RE.fullmatch(key) and isinstance(text, str) and text.strip():
                    copy_by_key.setdefault(key, text)
        copy_entries = [
            {
                "key": key,
                "referenced_by": self._copy_key_referrers(key, ordered_tasks),
                "text": copy_by_key[key],
            }
            for key in sorted(copy_by_key)
        ]

        clauses: list[dict[str, str]] = []
        for task in ordered_tasks:
            for idx, raw_text in enumerate(task.acceptance_clauses or [], start=1):
                text = str(raw_text).strip()
                if not text:
                    continue
                clauses.append(
                    {
                        "id": f"ac_{task.task_id}_{idx}",
                        "discipline": task.discipline,
                        "text": text,
                    }
                )

        runtime_scenarios: list[dict[str, Any]] = []
        if l2.selected_engine in ("html5_canvas", "html5_web") and any(task.discipline == "system" for task in ordered_tasks):
            existing = node.slice_contract or {}
            if node.source_spec_version and node.source_spec_version != l2.spec_version and existing:
                runtime_scenarios = [
                    row for row in (existing.get("runtime_scenarios") or [])
                    if not runtime_scenario_has_invalid_expectation(row)
                ]
            else:
                req_ids = {rid for task in ordered_tasks for rid in task.req_ids} | set(node.req_ids)
                runtime_scenarios = [
                    scenario.model_dump(mode="json")
                    for scenario in l2.acceptance_scenarios
                    if scenario.self_check_passed and scenario.target_req_ids
                    and set(scenario.target_req_ids).issubset(req_ids)
                    and not runtime_scenario_has_invalid_expectation(scenario)
                    and any(step.op == "assert" for step in scenario.runtime_steps)
                ]

        return {
            "group_id": node.node_id,
            "spec_version": node.source_spec_version
            or l2.spec_version
            or (bundle.spec_version if bundle is not None else "v1.0.0"),
            "revision_id": node.source_revision_id or l2.current_revision_id or "",
            "audio_assets": audio_assets,
            "copy_keys": copy_entries,
            "numeric_constants": numeric,
            "file_assets": file_assets,
            "acceptance_clauses": clauses,
            **({"runtime_scenarios": runtime_scenarios} if runtime_scenarios else {}),
        }

    def _freeze_slice_contract(
        self,
        l2: L2State,
        node: TaskGraphNode,
        bundle: Any,
        tasks: list[TaskSpec],
        now: str,
        registered_audio: dict[str, str],
    ) -> dict[str, Any]:
        content = self._build_slice_contract_content(l2, node, bundle, tasks, registered_audio)
        content_digest = self._slice_contract_digest(content)
        existing = node.slice_contract if isinstance(node.slice_contract, dict) else None
        if existing:
            try:
                existing_self_ok = existing.get("digest") == self._slice_contract_digest(
                    existing
                )
            except Exception:
                existing_self_ok = False
            if (
                existing_self_ok
                and self._slice_contract_content_digest(existing) == content_digest
            ):
                return copy.deepcopy(existing)
        version = 1
        if existing:
            try:
                version = max(1, int(existing.get("contract_version") or 0) + 1)
            except (TypeError, ValueError):
                version = 1
        frozen_at = now or (
            str(existing.get("frozen_at") or "") if existing else ""
        )
        contract: dict[str, Any] = {
            "contract_version": version,
            **content,
            "frozen_at": frozen_at,
        }
        contract["digest"] = self._slice_contract_digest(contract)
        return contract

    def _freeze_slice_contracts(
        self,
        l2: L2State,
        bundle: Any,
        *,
        now: str,
        registered_audio: dict[str, str],
        node_ids: set[str] | None = None,
        previous_contracts: dict[str, Any] | None = None,
    ) -> None:
        for node in l2.nodes:
            if node_ids is not None and node.node_id not in node_ids:
                continue
            if previous_contracts is not None:
                prev = previous_contracts.get(node.node_id)
                node.slice_contract = copy.deepcopy(prev) if isinstance(prev, dict) else None
            node.slice_contract = self._freeze_slice_contract(
                l2, node, bundle, node.tasks, now, registered_audio,
            )

    def _resolve_slice_contract(
        self,
        l2: L2State,
        node: TaskGraphNode,
        bundle: Any,
        tasks: list[TaskSpec],
        registered_audio: dict[str, str],
    ) -> dict[str, Any]:
        existing = node.slice_contract or {}
        frozen_at = str(existing.get("frozen_at") or l2.plan_approved_at or bundle.signed_at or "")
        return self._freeze_slice_contract(l2, node, bundle, tasks, frozen_at, registered_audio)

    def _build_package_from_state(
        self,
        row: dict[str, Any],
        l1: L1State,
        l2: L2State,
        node: TaskGraphNode,
        registered_audio: dict[str, str],
    ) -> WaveTaskPackage:
        bundle = l1.frozen_bundle
        if bundle is not None:
            hc = bundle.hard_constraints
            taboo_str = "、".join(hc.taboos) if hc.taboos else "无"
            hc_summary = (
                f"模式:{hc.mode} | 时长:{hc.session_duration} | 画风:{hc.art_style_lock or '自由'} | "
                f"禁忌:{taboo_str} | 预算:{hc.time_budget_minutes:.0f}分钟"
            )
        else:
            hc_summary = f"预算:{float(row['time_budget_minutes']):.0f}分钟"

        node_map = {n.node_id: n for n in l2.nodes}
        adjacent_ids: set[str] = set()
        for edge in l2.edges:
            if edge.target == node.node_id and edge.source in node_map:
                adjacent_ids.add(edge.source)
            elif edge.source == node.node_id and edge.target in node_map:
                adjacent_ids.add(edge.target)

        adjacent_interfaces: list[ExportedInterface] = []
        seen_mods: set[str] = set()
        # The task package's interface table must first describe this slice's
        # own module contracts (program/system tasks must implement and call
        # these exports), then the neighbouring node interfaces it integrates with.
        for iface in node.exported_interfaces:
            if iface.module_id not in seen_mods:
                seen_mods.add(iface.module_id)
                adjacent_interfaces.append(iface)
        for aid in sorted(adjacent_ids):
            for iface in node_map[aid].exported_interfaces:
                if iface.module_id not in seen_mods:
                    seen_mods.add(iface.module_id)
                    adjacent_interfaces.append(iface)

        audio_contract = build_audio_contract(bundle) if bundle is not None else []
        tasks: list[TaskSpec] = []
        for task in node.tasks:
            if task.discipline != "audio":
                tasks.append(task)
                continue
            effective_ids = self._effective_audio_task_ids(task, audio_contract)
            scopes = list(task.write_scopes)
            if bundle is not None and effective_ids:
                scopes = [scope for scope in scopes if not scope.lower().endswith(".wav")]
                scopes.extend(self._project_audio_path(aid, registered_audio) for aid in effective_ids)
            tasks.append(
                task.model_copy(
                    update={
                        "asset_ids": effective_ids,
                        "write_scopes": scopes,
                    }
                )
            )
        asset_ids = list(dict.fromkeys(a for t in tasks for a in t.asset_ids))
        write_scopes = list(dict.fromkeys(s for t in tasks for s in t.write_scopes))
        acceptance_clauses = list(dict.fromkeys(c for t in node.tasks for c in t.acceptance_clauses))
        # Only the package that actually carries the deterministic audio task
        # owns the audio contract.  Foundation/integration packages must not be
        # asked to materialize WAVs before the audio-producing slice runs.
        package_audio_contract = (
            audio_contract if any(t.discipline == "audio" for t in tasks) else []
        )
        slice_contract: dict[str, Any] | None = None
        if bundle is not None:
            slice_contract = self._resolve_slice_contract(l2, node, bundle, tasks, registered_audio)
        # M4 minimal-context trimmer (0-Token): attach each task's own
        # branch-local contract slice. Complete contract remains in the package
        # for L3 deterministic gates and whole-slice QA.
        if slice_contract is not None:
            tasks = [
                task.model_copy(
                    update={
                        "minimal_context": build_task_minimal_context(
                            slice_contract, task
                        )
                    }
                )
                for task in tasks
            ]

        engine_manifest = None
        if l2.selected_engine:
            try:
                plugin = self.plugins.get_engine(l2.selected_engine)
                engine_manifest = plugin.manifest()
            except Exception:
                engine_manifest = None
        return WaveTaskPackage(
            project_id=row["project_id"],
            # The package must declare the version the node's own tasks were
            # derived from (and that its frozen slice_contract was bound to).
            # Unaffected nodes keep their original tasks/state across a
            # controlled revision, so after an unrelated revision their
            # packages legitimately still carry the older source version; a
            # dirty/rederived node carries the new revision id.  Package and
            # contract use the exact same derivation so L3's binding check
            # (L3_SLICE_CONTRACT_MISMATCH) cannot drift.
            spec_version=node.source_spec_version
            or l2.spec_version
            or (bundle.spec_version if bundle else "v1.0.0"),
            source_revision_id=node.source_revision_id or l2.current_revision_id or "",
            engine_id=l2.selected_engine,
            module_format=(
                getattr(engine_manifest, "module_format", "") or ""
            )
            if engine_manifest is not None
            else "",
            code_convention=(
                engine_manifest.program_code_convention_text()
                if engine_manifest is not None
                else ""
            ),
            group_id=node.node_id,
            title=node.title,
            kind=node.kind,
            wave_index=node.wave_index,
            is_pilot_slice=node.is_pilot_slice,
            is_human_inspect_anchor=node.is_human_inspect_anchor,
            highlight_anchor_id=node.highlight_anchor_id,
            est_minutes=node.est_minutes,
            hard_constraints_summary=hc_summary,
            tasks=tasks,
            adjacent_interfaces=adjacent_interfaces,
            asset_ids=asset_ids,
            write_scopes=write_scopes,
            acceptance_clauses=acceptance_clauses,
            audio_contract=package_audio_contract,
            slice_contract=slice_contract,
        )
