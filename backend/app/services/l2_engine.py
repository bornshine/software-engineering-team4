from __future__ import annotations

import hashlib
import inspect
import json
import re
import uuid
from collections import defaultdict, deque
from pathlib import Path
from typing import Any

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
    ScopeGuardDecision,
    SituationSnapshot,
    SliceInspectRecord,
    TaskGraphEdge,
    TaskGraphNode,
    TaskSpec,
    TimeScheduleSummary,
    WaveTaskPackage,
)
from app.models.l3 import MergeAndVerifyReceipt
from app.services.l1_engine import compute_canonical_sha256
from app.services.locks import LockManager
from app.services.projects import ProjectService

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
        notes: list[str] = []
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

    def get_state(self, project_id: str) -> L2State:
        _, _, l2, _ = self.projects.load_all(project_id)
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
        return self.projects.save_l2(project_id, l2, current_layer="l2")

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
        return self.projects.save_l2(project_id, l2, current_layer="l2")

    # ---- Vertical Slice DAG Planning + CPM + Scenarios ----

    async def generate_plan(self, project_id: str) -> L2State:
        async with self.locks.exclusive_job(
            project_id=project_id,
            layer="l2",
            operation="垂直切片排期规划",
            actor="L2 架构师",
        ):
            row, l1, l2, _ = self.projects.load_all(project_id)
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
            nodes, edges = self._build_vertical_slice_dag(bundle, plugin, slot_calibrations)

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

            l2.nodes = nodes
            l2.edges = edges
            l2.schedule = schedule
            l2.acceptance_scenarios = checked_scenarios
            l2.pilot_gate_passed = False

            if schedule.over_budget:
                over_amount = round(-schedule.budget_margin_minutes, 2)
                self._open_adjudication_case(
                    project_id=project_id,
                    l2=l2,
                    trigger="time_budget_overrun",
                    title="预计总耗时超出时间预算",
                    problem_statement=(
                        f"经模型池实测校准后，关键路径预计需 {schedule.estimated_total_minutes:.1f} 分钟，"
                        f"超出时间预算 {time_budget:.1f} 分钟（超期 {over_amount:.1f} 分钟）。"
                    ),
                    target_group_id=self._pick_overrun_target_group(l2.nodes),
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
            return self.projects.save_l2(project_id, l2, current_layer="l2")

    # ---- Gate 2: Approve Plan ----

    def approve_plan(self, project_id: str, req: L2GatePlanRequest) -> L2State:
        _, _, l2, l3 = self.projects.load_all(project_id)
        if l2.status != "AWAITING_PLAN_APPROVAL":
            raise WorkbenchError(
                "INVALID_STATE",
                layer="l2",
                meaning=f"当前状态 {l2.status} 无法执行门禁 2 排期批准。",
            )
        if not req.approved:
            self.event_bus.emit_event(
                project_id=project_id,
                layer="l2",
                kind="plan_rejected",
                actor="门禁 2",
                title="排期规划待调整",
                message="人类未批准当前排期方案，项目保持在待审批状态。",
            )
            return l2

        l2.slice_inspect_mode = req.slice_inspect_mode
        l2.auto_approved_plan = req.auto_approve_audit

        # Strictly unlock ONLY Wave 0 foundation; keep Wave 2+ locked behind pilot slice gate.
        for node in l2.nodes:
            if node.kind == "foundation" and node.status == "pending":
                node.status = "ready"
        l2.status = "RUNNING"

        if l3.status == "IDLE":
            l3.status = "READY"
        l3.engine_id = l2.selected_engine
        self.projects.save_l3(project_id, l3)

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
            },
        )
        return self.projects.save_l2(project_id, l2, current_layer="l2")

    # ---- Runtime Controls ----

    def control(self, project_id: str, req: L2ControlRequest) -> L2State:
        row, _, l2, _ = self.projects.load_all(project_id)
        if req.action == "pause":
            if l2.status == "RUNNING":
                l2.status = "PAUSED"
                self.event_bus.emit_event(
                    project_id=project_id,
                    layer="l2",
                    kind="paused",
                    actor="控制台",
                    title="已暂停 L2 波次调度",
                    message="不再派发新波次，在途短任务安全落地。",
                )
            elif l2.status != "PAUSED":
                raise WorkbenchError(
                    "INVALID_STATE",
                    layer="l2",
                    meaning=f"当前状态 {l2.status} 无法暂停。",
                )
        elif req.action == "resume":
            if l2.status == "AWAITING_ADJUDICATION":
                raise WorkbenchError(
                    "L2_ADJUDICATION_REQUIRED",
                    meaning="存在未拍板的紧急裁决案件，请先完成裁决再恢复调度。",
                )
            if l2.status == "PAUSED":
                l2.status = "RUNNING"
                self.event_bus.emit_event(
                    project_id=project_id,
                    layer="l2",
                    kind="resumed",
                    actor="控制台",
                    title="已恢复 L2 波次调度",
                    message="继续按关键路径优先级派发就绪切片。",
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
                released = self._release_all_docked_slices(l2, action="switch_direct")
                self._recompute_schedule(l2, float(row["time_budget_minutes"]))
                l2.status = "AWAITING_RELEASE" if self._all_active_merged(l2) else "RUNNING"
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
        return self.projects.save_l2(project_id, l2)

    # ---- Coarse-Grained Highlight Slice Inspection & 2-Stage Scope Guard ----

    async def inspect_slice(
        self,
        project_id: str,
        group_id: str,
        req: L2SliceInspectRequest,
    ) -> L2State:
        row, l1, l2, _ = self.projects.load_all(project_id)
        node = self._require_node(l2, group_id)
        if node.kind not in ("pilot_slice", "feature_slice"):
            raise WorkbenchError(
                "INVALID_STATE",
                layer="l2",
                meaning="人工切片检验仅允许在大粒度垂直切片（最小可玩切片 / 扩展功能切片）上执行，绝不下沉到单文件。",
                details={"group_id": group_id, "kind": node.kind},
            )

        if req.action in ("approve", "skip"):
            node.status = "merged"
            if node.is_pilot_slice:
                l2.pilot_gate_passed = True
            self._unlock_ready_nodes(l2)
            l2.slice_inspections.append(
                SliceInspectRecord(
                    record_id=f"insp_{uuid.uuid4().hex[:8]}",
                    group_id=node.node_id,
                    anchor_id=node.highlight_anchor_id,
                    action=req.action,
                    note="人类确认通过" if req.action == "approve" else "人类选择跳过",
                    created_at=utc_now_iso(),
                )
            )
            self._recompute_schedule(l2, float(row["time_budget_minutes"]))
            if not any(n.status == "awaiting_inspect" for n in l2.nodes):
                l2.status = "AWAITING_RELEASE" if self._all_active_merged(l2) else "RUNNING"
            self.event_bus.emit_event(
                project_id=project_id,
                layer="l2",
                kind="slice_inspected",
                actor="人类检验",
                title=f"切片「{node.title}」已{'通过' if req.action == 'approve' else '跳过'}",
                message="已解锁符合依赖条件且通过闸门的后续波次。",
                payload={"group_id": node.node_id, "action": req.action, "pilot_gate_passed": l2.pilot_gate_passed},
            )
            return self.projects.save_l2(project_id, l2)

        if req.action == "switch_direct":
            l2.slice_inspect_mode = "direct_passthrough"
            node.status = "merged"
            if node.is_pilot_slice:
                l2.pilot_gate_passed = True
            released = [node.node_id] + self._release_all_docked_slices(l2, action="switch_direct")
            self._unlock_ready_nodes(l2)
            l2.slice_inspections.append(
                SliceInspectRecord(
                    record_id=f"insp_{uuid.uuid4().hex[:8]}",
                    group_id=node.node_id,
                    anchor_id=node.highlight_anchor_id,
                    action="switch_direct",
                    note="一键切换为免检直通并放行当前切片",
                    created_at=utc_now_iso(),
                )
            )
            self._recompute_schedule(l2, float(row["time_budget_minutes"]))
            l2.status = "AWAITING_RELEASE" if self._all_active_merged(l2) else "RUNNING"
            self.event_bus.emit_event(
                project_id=project_id,
                layer="l2",
                kind="inspect_mode_changed",
                actor="人类检验",
                title="已切换为免检直通模式",
                message=f"已放行停靠切片（{', '.join(dict.fromkeys(released))}），流水线继续自动推进。",
            )
            return self.projects.save_l2(project_id, l2)

        # micro_tweak -> 2-Stage Scope Guard
        tweak_text = req.tweak_request.strip()
        if not tweak_text:
            raise WorkbenchError(
                "VALIDATION_ERROR",
                layer="l2",
                meaning="发起单切片微调时请填写具体调整要求。",
            )
        bundle = l1.frozen_bundle
        decision = await self._evaluate_scope_guard(
            project_id=project_id,
            execution_mode=row["execution_mode"],
            tweak_text=tweak_text,
            node=node,
            bundle=bundle,
            l2=l2,
            time_budget_minutes=float(row["time_budget_minutes"]),
        )
        l2.slice_inspections.append(
            SliceInspectRecord(
                record_id=f"insp_{uuid.uuid4().hex[:8]}",
                group_id=node.node_id,
                anchor_id=node.highlight_anchor_id,
                action="micro_tweak",
                note=tweak_text,
                scope_guard=decision,
                created_at=utc_now_iso(),
            )
        )

        if decision.in_scope:
            node.status = "dirty"
            if not any(n.status == "awaiting_inspect" for n in l2.nodes):
                l2.status = "RUNNING"
            code_note = (
                "程序代码零返工，仅按原 asset_id 热替换。"
                if "system" not in decision.target_disciplines
                else "仅限当前切片局部返工。"
            )
            self.event_bus.emit_event(
                project_id=project_id,
                layer="l2",
                kind="slice_micro_tweak_accepted",
                actor="Scope Guard",
                title=f"微调已放行：{node.title}",
                message=(
                    f"目标工种：{', '.join(decision.target_disciplines)}（预计 +{decision.est_rework_minutes:.1f} 分钟）。{code_note}"
                ),
                payload={
                    "group_id": node.node_id,
                    "target_disciplines": decision.target_disciplines,
                    "est_rework_minutes": decision.est_rework_minutes,
                },
            )
        else:
            self._open_adjudication_case(
                project_id=project_id,
                l2=l2,
                trigger="scope_guard_violation",
                title=f"切片微调越界：{node.title}",
                problem_statement=f"微调请求「{tweak_text}」未通过 Scope Guard：{decision.reason}",
                target_group_id=node.node_id,
            )

        return self.projects.save_l2(project_id, l2)

    # ---- 4-in-1 Emergency Adjudication Room ----

    async def open_adjudication(
        self,
        project_id: str,
        req: L2OpenAdjudicationRequest,
    ) -> L2State:
        _, _, l2, _ = self.projects.load_all(project_id)
        self._open_adjudication_case(
            project_id=project_id,
            l2=l2,
            trigger=req.trigger,
            title=req.title,
            problem_statement=req.problem_statement,
            target_group_id=req.target_group_id,
        )
        return self.projects.save_l2(project_id, l2)

    async def decide_adjudication(
        self,
        project_id: str,
        case_id: str,
        req: L2AdjudicationDecideRequest,
    ) -> L2State:
        row, l1, l2, _ = self.projects.load_all(project_id)
        case = next((c for c in l2.adjudication_cases if c.case_id == case_id), None)
        if case is None:
            raise WorkbenchError(
                "INVALID_STATE",
                layer="l2",
                meaning=f"未找到紧急裁决案件 {case_id}。",
            )
        if case.status != "open":
            raise WorkbenchError(
                "INVALID_STATE",
                layer="l2",
                meaning=f"裁决案件 {case_id} 已处理完成。",
            )
        option = next((o for o in case.options if o.option_id == req.option_id), None)
        if option is None:
            raise WorkbenchError(
                "VALIDATION_ERROR",
                layer="l2",
                meaning=f"无效的裁决方案编号：{req.option_id}",
            )

        node_map = {n.node_id: n for n in l2.nodes}
        now = utc_now_iso()

        if req.option_id == "A_workaround":
            for nid in option.dirty_node_ids:
                node = node_map.get(nid)
                if node is not None and node.status != "cut":
                    node.status = "dirty" if node.status in ("merged", "awaiting_inspect", "blocked") else "ready"
        elif req.option_id == "C_scope_tradeoff":
            for nid in option.cut_node_ids:
                node = node_map.get(nid)
                if node is not None:
                    node.status = "cut"
            target = node_map.get(case.target_group_id)
            if target is not None and target.status != "cut":
                target.status = "dirty" if target.status in ("merged", "awaiting_inspect", "blocked") else "ready"
        elif req.option_id == "B_revise_spec":
            affected_req_ids: list[str] = []
            for nid in option.dirty_node_ids:
                node = node_map.get(nid)
                if node is not None:
                    for rid in node.req_ids:
                        if rid not in affected_req_ids:
                            affected_req_ids.append(rid)

            base_version = l2.spec_version or (l1.frozen_bundle.spec_version if l1.frozen_bundle else "v1.0.0")
            order = ControlledRevisionOrder(
                adjudication_case_id=case.case_id,
                base_spec_version=base_version,
                trigger=case.trigger,
                problem_statement=case.problem_statement,
                revision_requirement=req.decision_note.strip() or option.description,
                affected_req_ids=affected_req_ids,
                situation_summary=(
                    f"已完成 {case.snapshot.completed_slices}/{case.snapshot.total_slices} 切片，"
                    f"已耗时 {case.snapshot.elapsed_minutes:.1f} 分钟，"
                    f"可复用 {len(case.snapshot.reusable_merged_slices)} 个切片。"
                ),
                issued_at=now,
            )
            case.revision_order = order

            l1_req = L1ApplyRevisionRequest(
                adjudication_case_id=case.case_id,
                base_spec_version=base_version,
                revision_summary=order.revision_requirement,
                affected_req_ids=affected_req_ids,
                director_name=req.director_name,
            )
            rev_result = self.l1_engine.apply_controlled_revision(project_id, l1_req)
            if inspect.isawaitable(rev_result):
                rev_result = await rev_result

            if rev_result is not None and getattr(rev_result, "frozen_bundle", None) is not None:
                l2.spec_version = rev_result.frozen_bundle.spec_version
                l2.spec_sha256 = rev_result.frozen_bundle.canonical_sha256

            seed_ids: set[str] = set()
            if case.target_group_id and case.target_group_id in node_map:
                seed_ids.add(case.target_group_id)
            req_set = set(affected_req_ids)
            if req_set:
                for node in l2.nodes:
                    if set(node.req_ids) & req_set:
                        seed_ids.add(node.node_id)
            if not seed_ids:
                seed_ids.update(option.dirty_node_ids)

            dirty_ids, reused_merged_ids = compute_transitive_dirty_nodes(seed_ids, l2.nodes, l2.edges)
            for nid in dirty_ids:
                node = node_map.get(nid)
                if node is not None and node.status in ("merged", "awaiting_inspect", "blocked"):
                    node.status = "dirty"
            # Untouched merged nodes remain 100% preserved with status == "merged".
            saved_minutes = round(
                sum(node_map[nid].est_minutes for nid in reused_merged_ids if nid in node_map),
                2,
            )
            l2.reuse_ledger.append(
                ReuseLedgerItem(
                    spec_version=l2.spec_version,
                    adjudication_case_id=case.case_id,
                    dirty_node_ids=dirty_ids,
                    reused_node_ids=reused_merged_ids,
                    saved_minutes=saved_minutes,
                    created_at=now,
                )
            )

        case.status = "resolved"
        case.chosen_option_id = req.option_id
        case.decision_note = req.decision_note.strip()
        case.resolved_at = now

        self._unlock_ready_nodes(l2)
        self._recompute_schedule(l2, float(row["time_budget_minutes"]))

        if any(c.status == "open" for c in l2.adjudication_cases):
            l2.status = "AWAITING_ADJUDICATION"
        elif self._all_active_merged(l2):
            l2.status = "AWAITING_RELEASE"
        else:
            l2.status = "RUNNING"

        self.event_bus.emit_event(
            project_id=project_id,
            layer="l2",
            kind="adjudication_resolved",
            actor="紧急裁决室",
            title=f"裁决已拍板：{option.title}",
            message=(
                f"案件「{case.title}」已按 {req.option_id} 执行。"
                + (
                    f"已受控升版至 {l2.spec_version}，复用 {len(l2.reuse_ledger[-1].reused_node_ids)} 个已合流切片，"
                    f"节省 {l2.reuse_ledger[-1].saved_minutes:.1f} 分钟。"
                    if req.option_id == "B_revise_spec" and l2.reuse_ledger
                    else f"已恢复调度状态为 {l2.status}。"
                )
            ),
            payload={
                "case_id": case.case_id,
                "chosen_option_id": req.option_id,
                "spec_version": l2.spec_version,
            },
        )
        return self.projects.save_l2(project_id, l2)

    # ---- Smoke Verify ----

    def smoke_verify(self, project_id: str) -> BuildVerifyResult:
        _, _, l2, l3 = self.projects.load_all(project_id)
        if not l2.selected_engine:
            raise WorkbenchError("INVALID_STATE", layer="l2", meaning="尚未选择交付引擎，无法执行构建冒烟校验。")
        plugin = self.plugins.get_engine(l2.selected_engine)
        workspace = Path(l3.workspace_dir) if l3.workspace_dir else (self.settings.workspaces_dir / project_id)
        return plugin.verify_build_and_replay(workspace, l2.acceptance_scenarios)

    # ---- Cross-layer methods for L3 ----

    def next_ready_wave_packages(self, project_id: str) -> list[WaveTaskPackage]:
        row, l1, l2, _ = self.projects.load_all(project_id)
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
        return [self._build_package_from_state(row, l1, l2, node) for node in ready_nodes]

    def build_wave_task_package(self, project_id: str, group_id: str) -> WaveTaskPackage:
        row, l1, l2, _ = self.projects.load_all(project_id)
        node = self._require_node(l2, group_id)
        return self._build_package_from_state(row, l1, l2, node)

    async def ingest_l3_receipt(
        self,
        project_id: str,
        receipt: MergeAndVerifyReceipt,
    ) -> L2State:
        row, _, l2, _ = self.projects.load_all(project_id)
        node = self._require_node(l2, receipt.group_id)
        node.actual_minutes = round(node.actual_minutes + max(0.0, receipt.actual_minutes), 2)
        time_budget = float(row["time_budget_minutes"])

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
            self._open_adjudication_case(
                project_id=project_id,
                l2=l2,
                trigger="l3_circuit_breaker",
                title=f"执行熔断：{node.title}",
                problem_statement=err_summary,
                target_group_id=node.node_id,
            )
            return self.projects.save_l2(project_id, l2)

        if receipt.merged:
            if node.is_human_inspect_anchor and l2.slice_inspect_mode == "dock_on_highlight":
                node.status = "awaiting_inspect"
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
                return self.projects.save_l2(project_id, l2)

            node.status = "merged"
            if node.is_pilot_slice:
                l2.pilot_gate_passed = True
            self._unlock_ready_nodes(l2)
            self._recompute_schedule(l2, time_budget)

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
            elif (
                l2.schedule is not None
                and l2.schedule.over_budget
                and not any(c.status == "open" for c in l2.adjudication_cases)
            ):
                self._open_adjudication_case(
                    project_id=project_id,
                    l2=l2,
                    trigger="time_budget_overrun",
                    title="执行期时间成本超出总预算",
                    problem_statement=(
                        f"已耗时 {l2.schedule.elapsed_minutes:.1f} 分钟 + 剩余关键路径 "
                        f"{l2.schedule.estimated_remaining_minutes:.1f} 分钟 > 预算 {time_budget:.1f} 分钟。"
                    ),
                    target_group_id=self._pick_overrun_target_group(l2.nodes),
                )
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
            self._recompute_schedule(l2, time_budget)
            self.event_bus.emit_event(
                project_id=project_id,
                layer="l2",
                kind="receipt_rework_needed",
                actor="L2 调度中心",
                title=f"切片待返工：{node.title}",
                message=receipt.error_summary or "未通过本轮合流校验，已标记待返工。",
                payload={"group_id": node.node_id},
            )

        return self.projects.save_l2(project_id, l2)

    # ---- Internal helpers ----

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

    def _release_all_docked_slices(self, l2: L2State, *, action: str) -> list[str]:
        released: list[str] = []
        for node in l2.nodes:
            if node.status == "awaiting_inspect":
                node.status = "merged"
                if node.is_pilot_slice:
                    l2.pilot_gate_passed = True
                released.append(node.node_id)
                l2.slice_inspections.append(
                    SliceInspectRecord(
                        record_id=f"insp_{uuid.uuid4().hex[:8]}",
                        group_id=node.node_id,
                        anchor_id=node.highlight_anchor_id,
                        action=action,  # type: ignore[arg-type]
                        note="切换免检直通自动放行",
                        created_at=utc_now_iso(),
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
        l2.schedule = schedule
        return schedule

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
    ) -> list[TaskSpec]:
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
                summaries.append(f"{r.title}: {r.description[:80]}")
            if not scopes:
                base_req_id = req_ids[0] if req_ids else f"{group_id}_{suffix}"
                scopes = self._get_scopes(plugin, discipline, base_req_id, primary_mod)
            if not asset_ids and discipline == "art":
                asset_ids = [f"svg_{group_id}_{primary_mod}"]
            elif not asset_ids and discipline == "audio":
                asset_ids = [f"sfx_{group_id}_{primary_mod}"]
            if not clauses:
                clauses = [f"{title} 满足冻结策划案硬约束且可被独立校验"]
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
                asset_ids=list(dict.fromkeys(asset_ids)),
                acceptance_clauses=list(dict.fromkeys(clauses)),
                base_minutes=base_minutes,
                est_minutes=est,
            )

        return [
            _make_task("system", "system", f"{default_title_prefix}·程序系统", "system_code", sys_reqs, 3.0),
            _make_task("art", "art", f"{default_title_prefix}·SVG 矢量美术", "content_design", art_reqs, 2.0),
            _make_task("audio", "audio", f"{default_title_prefix}·WAV 音效合成", "deterministic", audio_reqs, 0.8),
            _make_task("narrative", "narrative", f"{default_title_prefix}·叙事文案数据", "content_design", [], 1.2),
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
                    ),
                    user_prompt=json.dumps(
                        {
                            "pitch_10s": bundle.pitch_10s,
                            "experience_beats": [b.model_dump() for b in bundle.experience_beats],
                            "highlight_anchors": [a.model_dump() for a in bundle.highlight_anchors],
                            "taboos": bundle.hard_constraints.taboos,
                            "system_requirements": [r.model_dump() for r in bundle.system_requirements[:8]],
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
            return payload.scenarios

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
                        "fps >= 1",
                        "error_count <= 0",
                    ],
                    forbidden_events=list(forbidden_base),
                )
            )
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
        return scenarios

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
        if (elapsed + rem + est_rework) > time_budget_minutes:
            return ScopeGuardDecision(
                in_scope=False,
                stage1_passed=False,
                stage2_passed=False,
                reason=(
                    f"预计返工 +{est_rework:.1f} 分钟将冲破总时间预算 {time_budget_minutes:.1f} 分钟，"
                    "需升级紧急裁决室权衡。"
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

    def _open_adjudication_case(
        self,
        *,
        project_id: str,
        l2: L2State,
        trigger: AdjudicationTrigger,
        title: str,
        problem_statement: str,
        target_group_id: str,
    ) -> AdjudicationCase:
        # Step 1: Freeze dispatch immediately.
        l2.status = "AWAITING_ADJUDICATION"

        node_map = {n.node_id: n for n in l2.nodes}
        active_nodes = [n for n in l2.nodes if n.status != "cut"]
        completed_count = sum(1 for n in active_nodes if n.status == "merged")
        elapsed = round(sum(n.actual_minutes for n in l2.nodes), 2)
        rem_critical = l2.schedule.estimated_remaining_minutes if l2.schedule else 0.0
        margin = l2.schedule.budget_margin_minutes if l2.schedule else 0.0

        resolved_target = target_group_id if target_group_id in node_map else self._pick_overrun_target_group(l2.nodes)
        seed_ids = {resolved_target} if resolved_target and resolved_target in node_map else set()
        dirty_ids, reusable_ids = compute_transitive_dirty_nodes(seed_ids, l2.nodes, l2.edges)

        # Candidate cut nodes for Option C (prefer non-core, non-merged feature slices).
        cut_candidates = [
            n
            for n in l2.nodes
            if n.kind == "feature_slice" and n.status not in ("cut", "merged") and not n.is_core
        ]
        if not cut_candidates:
            cut_candidates = [
                n for n in l2.nodes if n.kind == "feature_slice" and n.status not in ("cut", "merged")
            ]
        cut_node_ids = [cut_candidates[-1].node_id] if cut_candidates else []
        cut_saved = round(sum(node_map[nid].est_minutes for nid in cut_node_ids if nid in node_map), 2)

        target_est = node_map[resolved_target].est_minutes if resolved_target in node_map else 2.0
        dirty_est = sum(node_map[nid].est_minutes for nid in dirty_ids if nid in node_map)

        a_delta = round(max(1.0, min(3.0, target_est * 0.4)), 1)
        b_delta = round(max(2.0, dirty_est * 0.75 + 1.5), 1)
        c_delta = round(b_delta - cut_saved, 1)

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

        # Step 3: 3 quantified time-bill options.
        options = [
            AdjudicationOption(
                option_id="A_workaround",
                title="方案 A · 保工期绕行",
                description="不改动冻结策划案，通过现有参数与表现层微调逼近诉求。",
                delta_minutes=a_delta,
                dirty_node_ids=sorted(seed_ids),
                reusable_node_ids=reusable_for_a,
                cut_node_ids=[],
                tradeoff_note="改动最小、不升版，但可能仅实现部分理想效果。",
            ),
            AdjudicationOption(
                option_id="B_revise_spec",
                title="方案 B · 定向修订策划案",
                description="签发受控改案单升版至 v1.x，仅标脏依赖受影响切片，未变已合流切片 100% 复用。",
                delta_minutes=b_delta,
                dirty_node_ids=dirty_ids,
                reusable_node_ids=reusable_ids,
                cut_node_ids=[],
                tradeoff_note=f"精准满足诉求并保证策划案一致，预计新增 {b_delta:.1f} 分钟。",
            ),
            AdjudicationOption(
                option_id="C_scope_tradeoff",
                title="方案 C · 置换减重保总期",
                description="采纳本次调整的同时，裁减非核心支线切片以守住总时间预算。",
                delta_minutes=c_delta,
                dirty_node_ids=sorted(seed_ids),
                reusable_node_ids=reusable_ids,
                cut_node_ids=cut_node_ids,
                tradeoff_note=(
                    f"裁剪 {', '.join(cut_node_ids)} 可节省 {cut_saved:.1f} 分钟以保护总工期。"
                    if cut_node_ids
                    else "当前无更多可裁支线，可按最小改动压减表现细节。"
                ),
            ),
        ]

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
        )
        l2.adjudication_cases.append(case)
        self.event_bus.emit_event(
            project_id=project_id,
            layer="l2",
            kind="adjudication_opened",
            actor="紧急裁决室",
            title=f"已开启 L2 紧急裁决：{title}",
            message="已冻结新波次派发并生成 3 套时间账单方案，请拍板决定。",
            payload={"case_id": case.case_id, "trigger": trigger, "target_group_id": resolved_target},
        )
        return case

    def _build_package_from_state(
        self,
        row: dict[str, Any],
        l1: L1State,
        l2: L2State,
        node: TaskGraphNode,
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
        for aid in sorted(adjacent_ids):
            for iface in node_map[aid].exported_interfaces:
                if iface.module_id not in seen_mods:
                    seen_mods.add(iface.module_id)
                    adjacent_interfaces.append(iface)

        asset_ids = list(dict.fromkeys(a for t in node.tasks for a in t.asset_ids))
        write_scopes = list(dict.fromkeys(s for t in node.tasks for s in t.write_scopes))
        acceptance_clauses = list(dict.fromkeys(c for t in node.tasks for c in t.acceptance_clauses))

        return WaveTaskPackage(
            project_id=row["project_id"],
            spec_version=l2.spec_version or (bundle.spec_version if bundle else "v1.0.0"),
            engine_id=l2.selected_engine,
            group_id=node.node_id,
            title=node.title,
            kind=node.kind,
            wave_index=node.wave_index,
            is_pilot_slice=node.is_pilot_slice,
            is_human_inspect_anchor=node.is_human_inspect_anchor,
            highlight_anchor_id=node.highlight_anchor_id,
            est_minutes=node.est_minutes,
            hard_constraints_summary=hc_summary,
            tasks=node.tasks,
            adjacent_interfaces=adjacent_interfaces,
            asset_ids=asset_ids,
            write_scopes=write_scopes,
            acceptance_clauses=acceptance_clauses,
        )
