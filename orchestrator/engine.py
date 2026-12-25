"""Pure L2 Orchestration Control Plane & Independent Verification Engine.

Strictly decoupled from L3 Execution Plane:
- ZERO production workers (no workers/ package, no WorkerRegistry, no production attempts/ worktrees).
- ZERO imports from execution_plane or deliberation.
- All production tasks — including TECH-001 (BOOTSTRAP group) and SYS/NAR/ART/AUD — are dispatched to L3
  via E1_DISPATCH over ExecutionChannel, received via E8_DELIVER, independently verified in isolated worktrees
  (L1 + scenario replay + deterministic module_binding.json + build/smoke + L2 independent QA), and merged
  to main only after human milestone approval.
- QA-FINAL runs via built-in `run_qa_final()` (zero Worker), archiving QA_FINAL_REPORT before G4 release.
"""

from __future__ import annotations
from se_contracts.release_plan import (
    GOVERNED_BASIS_SCHEMA_VERSION,
    approved_scenario_files, l3_task_edges, publish_plan, published_acceptance_evidence,
    require_frozen_context,
)
from se_contracts.seam_governance import (
    AcceptanceContractV1,
    SeamReceiptStatus,
)
from se_contracts.seam_runner import (
    audit_seam_receipt,
    l2_independent_rerun_hard_replay_seams,
)

from collections import deque
from copy import deepcopy
from functools import wraps
import json
import logging
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import traceback
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple
from uuid import uuid4
import yaml

from se_contracts.budget import BudgetGuard
from se_contracts.acceptance_contract import (
    apply_human_adjudication_plan,
    normalize_human_adjudication,
    DEFAULT_L1_RETRY_THRESHOLD,
    L1_ESCALATION_TRIGGER_SOURCE,
    apply_independent_review_plan,
    apply_withdrawal_plan,
    normalize_independent_review,
    require_human_signature,
)
from se_contracts.check_registry import build_project_check_config
from se_contracts.context import pack_task_context
from se_contracts.contracts_builder import (
    build_asset_schemas_contract,
    build_state_events_contract,
    propose_tech_profile,
)
from se_contracts.git_sandbox import GitSandbox
from se_contracts.handoff import load_handoff_bundle
from se_contracts.hashing import DELIVERY_INDEX_FIELDS, canonical_file_bytes, compute_file_sha256, delivery_index_matches, stable_json_sha256
from se_contracts.write_scope import get_scenario_dir
from se_contracts.integration import (
    ERR_INTEGRATION_OWNER_DISABLED,
    INTEGRATION_OWNER_EXECUTION,
    INTEGRATION_OWNER_ORCHESTRATOR,
)
from se_contracts.level1 import run_level1_checks
from se_contracts.protocol import IntegrationError, build_control_event_payload
from se_contracts.scenario_runner import (
    author_scenarios_for_sys,
    inspect_scenario_bundle,
    load_scenarios_from_dir,
    load_seam_scenarios_from_paths,
)
from se_contracts.schemas import (
    ArtifactFile,
    ArtifactManifest,
    BudgetState,
    DecisionKind,
    GateDecision,
    HandoffBundle,
    Level2Report,
    OrchestratorError,
    ProjectState,
    SessionState,
    TaskKind,
    TaskRecord,
    TaskStatus,
    TechProfile,
)
from se_contracts.state_owner import atomic_write_text, utc_now_iso

from .acceptance_compiler import (
    build_seam_constraints_for_task,
    compile_acceptance_contract,
)
from .change_request import build_and_export_change_request
from .contract_validator import validate_handoff_bundle
from .cpm import compute_cpm, dispatch_priority_key
from . import descoping as descoping_mod
from .architecture_compiler import compile_architecture, xintegr_node_ids
from .architecture_backfill import build_backfill_architecture, is_backfill_plan
from .architect_registry import (
    ArchitectModelRegistry,
    CompositeOrchestratorRegistry,
    build_architect_client,
)
from .architecture_planner import (
    ARCH_SCHEMA_VERSION,
    ArchitecturePlanResult,
    architecture_hash,
    build_architecture_directive,
    load_architecture,
    normalize_arch_config,
    plan_architecture,
    save_architecture,
)
from .dag_builder import build_task_graph, refresh_task_writable_paths
from .delegation_contract import (
    MERGE_AUDIT_RECEIPT_SCHEMA,
    build_delivery_directive,
    normalize_delegation_config,
    validate_merge_audit_receipt,
)
from .delta_reconciler import reconcile_delta_upgrade
from .e1_planner import build_e1_plan, group_is_ready, load_e1_templates
from .e8_receiver import check_delta_workspace, publish_e8_package, receive_e8_package
from .estimator import add_rework_delay, apply_estimates
from .execution_channel import (
    ExecutionChannel,
    HttpExecutionChannel,
    InMemoryExecutionChannel,
    SpoolExecutionChannel,
)
from .integration_contract import (
    build_handoff_contract_descriptor,
    resolve_integration_owner,
    resolve_integration_policy,
)
from .job_runner import OrchestrationJobRunner
from .pilot_profile import PILOT_WAITING, evaluate_pilot_gate
from .project_fsm import transition_project_state
from .state_store import StateStore
from .verifier.level2_qa import run_level2_qa, should_require_spot_check
from .verifier.qa_client import QaModelRegistry
from .workspace_manager import WorkspaceManager
from .deliverable_audit import audit_deliverable

logger = logging.getLogger("orchestrator.engine")

RETRYABLE_E8_FAILURE_CODES = {
    "E8_L2_QA_MODEL_FAILED",
    "E8_VERIFY_INTERNAL_ERROR",
    # 缺委托回执是传输/投影问题而非产物语义失败：不计返工收敛，
    # 由 L2 请求 L3 补发带回执的同一交付包（波48-60 TG-M03）。
    "DELEGATED_RECEIPT_REQUIRED",
}


class _ScenarioAuthoringRequired(Exception):
    """Internal sentinel: scenario authoring must run outside the project lock."""

    def __init__(
        self,
        *,
        project_id: str,
        workspace: Path,
        bundle: HandoffBundle,
        state_events: Any,
        qa_cfg: Any,
        is_mock_mode: bool,
        spec_version: str,
        items: List[Dict[str, Any]],
    ) -> None:
        super().__init__("scenario authoring required")
        self.project_id = project_id
        self.workspace = workspace
        self.bundle = bundle
        self.state_events = state_events
        self.qa_cfg = qa_cfg
        self.is_mock_mode = is_mock_mode
        self.spec_version = spec_version
        self.items = items


def _serialized_operation(name: str):
    """Reject concurrent long-running mutations for the same project."""

    def decorator(func):
        @wraps(func)
        def wrapper(self, project_id: str, *args: Any, **kwargs: Any):
            with self._lock:
                active = self._active_operations.get(project_id)
                if active:
                    raise OrchestratorError(
                        "ERR_EXEC_CONFLICT",
                        f"项目 {project_id} 正在执行 {active}，请等待其完成后再试。",
                        {"active_operation": active},
                    )
                self._active_operations[project_id] = name
            try:
                return func(self, project_id, *args, **kwargs)
            finally:
                with self._lock:
                    if self._active_operations.get(project_id) == name:
                        self._active_operations.pop(project_id, None)

        return wrapper

    return decorator


def _qa_report_has_not_run(report: Dict[str, Any]) -> bool:
    l1 = report.get("l1_report")
    if isinstance(l1, dict):
        records = l1.get("check_records")
        if isinstance(records, list) and any(
            isinstance(rec, dict) and rec.get("result") == "NOT_RUN" for rec in records
        ):
            return True
    build_smoke = report.get("build_smoke")
    return isinstance(build_smoke, dict) and build_smoke.get("result") == "NOT_RUN"


def _delivery_verification_mode(artifacts: Optional[Dict[str, Any]]) -> str:
    """从 E8 交付工件元数据判定生产口径：mock / real / 未知（空串）。

    只要组内存在 mock 生产的工件，整组一律按 mock 口径标记，绝不冒充真实验收。
    """
    modes: set[str] = set()
    if not isinstance(artifacts, dict):
        return ""
    for art in artifacts.values():
        if not isinstance(art, dict):
            continue
        vm = str(art.get("verification_mode") or "").strip().lower()
        if vm in ("mock", "real"):
            modes.add(vm)
        if str(art.get("worker_mode") or "").strip().lower() == "mock":
            modes.add("mock")
        producer = str(art.get("producer") or "").strip().lower()
        if producer in ("deterministic_mock", "l3_mock", "mock") or producer.endswith("_mock"):
            modes.add("mock")
    if "mock" in modes:
        return "mock"
    if modes == {"real"}:
        return "real"
    return ""


def _failure_rework_task_ids(evidence: Any, task_ids: Iterable[str]) -> List[str]:
    """Return the subset of *task_ids* that a TECH_REJECTED receipt asks to rework.

    v6.3: L2 E8 receipts carry ``failed_task_ids`` / ``l2_feedback`` so an
    authorization retry only resets the failed subset; already-approved items in
    the same group keep their state in L3 and are not re-produced.  Legacy or
    group-level failures (build/smoke/INTEG/contract) fall back to the whole group.
    """
    valid = [str(tid) for tid in task_ids]
    valid_set = set(valid)
    ids: Set[str] = set()
    if not isinstance(evidence, dict):
        return valid
    for key in ("failed_task_ids", "rework_task_ids"):
        raw = evidence.get(key)
        if isinstance(raw, (list, tuple, set)):
            for tid in raw:
                if str(tid) in valid_set:
                    ids.add(str(tid))
    for key in ("l2_feedback", "l2_failures", "failures", "l1"):
        raw = evidence.get(key)
        if isinstance(raw, dict):
            for tid, value in raw.items():
                if str(tid) not in valid_set:
                    continue
                if key == "l1" and isinstance(value, dict) and value.get("passed") is True:
                    continue
                if value:
                    ids.add(str(tid))
        elif isinstance(raw, (list, tuple)):
            for item in raw:
                text = str(item or "").strip()
                if text.startswith("[") and "]" in text:
                    tid = text[1:text.index("]")]
                    if tid in valid_set:
                        ids.add(tid)
    return [tid for tid in valid if tid in ids] or valid


def _l2_reports_from_receipt(receipt: Any) -> Optional[Dict[str, Any]]:
    """Extract L2 reports from either an accepted receipt or a rejected one.

    Accepted receipts keep ``l2_reports`` at the top level; rejected receipts
    carry them under ``failure.evidence.l2_reports``. The latter shape is what
    the next E8 round needs to reuse already-PASS sibling reviews.
    """
    if not isinstance(receipt, dict):
        return None
    reports = receipt.get("l2_reports")
    if not isinstance(reports, dict):
        failure = receipt.get("failure") if isinstance(receipt.get("failure"), dict) else {}
        evidence = failure.get("evidence") if isinstance(failure.get("evidence"), dict) else {}
        reports = evidence.get("l2_reports")
    return reports if isinstance(reports, dict) else None


# ---------------------------------------------------------------------------
# L2-6: 返工收敛（轮次上限 + 无进展检测）
#
# 计数与停滞判定完全落在编排层：groups 的返工轮次/历史持久化在 E8 sidecar
# （state["rework_convergence"][gid]；重新派发会整体替换 state["dispatched"][gid]，
# 故权威存档独立于收件记录），单任务尝试次数沿用已有的
# TaskRecord.attempts_failed；项目级停止原因与人工升级记录在
# state["last_escalation"]/state["escalations"] 与事件流中可查。
# 执行层协同边界：L2 只能通过既有 task_package_tech_result 回执（rework_task_ids /
# rework_stop）与 execution_control(PAUSE) 告知 L3 停止；L3 自身的 rework_generation
# 预算与 autorun 停止语义不在本层（见报告“残余风险”）。
# ---------------------------------------------------------------------------
DEFAULT_REWORK_MAX_ROUNDS = 3
DEFAULT_REWORK_NO_PROGRESS_ROUNDS = 2
REWORK_STOP_ROUNDS_EXHAUSTED = "REWORK_ROUNDS_EXHAUSTED"
REWORK_STOP_NO_PROGRESS = "REWORK_NO_PROGRESS"
REWORK_STOP_TASK_ATTEMPTS = "TASK_ATTEMPTS_EXHAUSTED"


# ---------------------------------------------------------------------------
# P1-2: reject_total 返工状态同步（L3 快照 -> L2 dispatched 一等状态）
#
# L3 reject_total 后组 delivery 撤销、子项回 QUEUED（blockers 非空），且组上
# 留有 rework_scope（返工范围，selective/legacy_full_reset）。L2 若仍把该组标
# MILESTONE_ACTIVE 等“已生效”状态，dispatch 永不重派（145-149 轮实证）。
# 同步判据刻意收紧防误伤（146 轮曾误伤已合流组）：integration 处于
# REWORK/COLLECTING、组无 delivery、blockers 非空、rework_scope.task_ids 与
# blockers 交集非空、且 L2 记录处于“已生效”类状态，四者缺一不动。
# COLLECTING 也纳入：一组改版先合入后 integration 先回 COLLECTING，其余被
# 打回组仍待返工，只认 REWORK 会漏同步；新重派的组状态为 DISPATCHED 不在
# 源状态集内，不会被打回 REWORK_REQUESTED 形成循环。rework_generation
# 已同步过的记录跳过，保证重复 sync 幂等。
# ---------------------------------------------------------------------------
REWORK_SYNC_SOURCE_STATUSES = frozenset({"MILESTONE_ACTIVE", "TECH_ACCEPTED", "DELIVERED"})
REWORK_SYNC_INTEGRATION_STATES = frozenset({"REWORK", "COLLECTING"})


def apply_l3_rework_sync(
    dispatched: Dict[str, Any],
    snap_groups: Any,
    *,
    integration_state: str,
    rework_generation: Any = None,
    synced_at: str = "",
) -> List[Dict[str, Any]]:
    """把 L3 reject_total 返工组同步为 L2 ``REWORK_REQUESTED``。

    就地修改 ``dispatched`` 中命中的记录，返回本次状态迁移列表
    ``[{group_id, task_ids, previous_status}]``；无迁移返回空列表。
    纯状态函数（不读盘/不发事件），供跨层契约测试直接覆盖。
    """
    if integration_state not in REWORK_SYNC_INTEGRATION_STATES:
        return []
    if not isinstance(dispatched, dict) or not isinstance(snap_groups, dict):
        return []
    generation = rework_generation if type(rework_generation) is int else None
    transitions: List[Dict[str, Any]] = []
    for gid, grp in sorted(snap_groups.items(), key=lambda item: str(item[0])):
        if not isinstance(grp, dict) or grp.get("delivery"):
            continue
        rec = dispatched.get(gid)
        if not isinstance(rec, dict):
            continue
        binding = rec.get("acceptance_binding")
        scope = (grp.get("release_rework_receipt") if binding else grp.get("rework_scope")) or {}
        if not isinstance(scope, dict):
            continue
        if binding and (any(scope.get(k) != v for k, v in binding.items())
                        or scope.get("authorization_id") != rec.get("authorization_id")
                        or scope.get("rework_generation") != generation
                        or not scope.get("rework_id")
                        or not scope.get("revoked_package_sha256")
                        or scope.get("revoked_package_sha256") !=
                            (rec.get("delivery_meta") or {}).get("package_sha256")):
            continue
        blockers = [str(b) for b in (grp.get("blockers") or []) if str(b)]
        scope_ids = [str(t) for t in (scope.get("task_ids") or []) if str(t)]
        task_ids = [t for t in scope_ids if t in blockers]
        if not blockers or not task_ids:
            continue
        if binding and not set(task_ids) <= set(rec.get("task_ids") or []):
            continue
        previous = str(rec.get("status") or "")
        if previous not in REWORK_SYNC_SOURCE_STATUSES:
            continue
        synced_generation = rec.get("rework_synced_generation")
        if generation is not None and type(synced_generation) is int \
                and synced_generation >= generation:
            continue
        rec["status"] = "REWORK_REQUESTED"
        rec["rework_task_ids"] = task_ids
        rec.pop("pending_event", None)
        rec["rework"] = {
            "source": "l3_reject_total",
            "integration_state": integration_state,
            "rework_generation": generation,
            "task_ids": list(task_ids),
            "previous_status": previous,
            "synced_at": synced_at,
            **({"release_rework_id": scope["rework_id"]} if binding else {}),
        }
        if generation is not None:
            rec["rework_synced_generation"] = generation
        transitions.append({
            "group_id": str(gid),
            "task_ids": list(task_ids),
            "previous_status": previous,
        })
    return transitions


def frozen_scenario_invalid(
    scenarios: Any,
    *,
    contract_inputs: Iterable[str],
    contract_events: Iterable[str],
    contract_states: Iterable[str] = (),
    event_mode_requirements: Optional[Dict[str, Any]] = None,
) -> bool:
    """P1-4: 已冻结场景是否客观无效（通用结构判据，无游戏专属标识符）。

    无效情形：动作引用契约外输入/注入事件；期望事件不在契约事件集内；
    期望/初始状态引用契约外 ``ST_*`` 状态；期望事件却无任何驱动动作
    （事件模式不完整，恒不可达）。“某事件须由特定 mode 动作触发”这类
    游戏专属规则不在引擎内写死，经项目配置
    ``scenario_migration.event_mode_requirements = {EVT_X: [mode, ...]}``
    注入（默认空，即不启用）。
    """
    inputs = {str(i) for i in contract_inputs}
    events = {str(e) for e in contract_events}
    states = {str(s) for s in contract_states}
    requirements = event_mode_requirements if isinstance(event_mode_requirements, dict) else {}
    for sc in scenarios or []:
        if not isinstance(sc, dict):
            continue
        actions = [
            act for step in (sc.get("steps") or []) if isinstance(step, dict)
            for act in (step.get("actions") or []) if isinstance(act, dict)
        ]
        for act in actions:
            if "input" in act and str(act["input"]) not in inputs:
                return True
            if "inject_event" in act and str(act["inject_event"]) not in events:
                return True
        expect = sc.get("expect") if isinstance(sc.get("expect"), dict) else {}
        expected_events = [str(e) for e in (expect.get("events_include") or [])]
        excluded_events = [str(e) for e in (expect.get("events_exclude") or [])]
        if any(e not in events for e in expected_events + excluded_events):
            return True
        if expected_events and not actions:
            return True
        for key in list((expect.get("final_state") or {}).keys()) \
                + list((sc.get("initial_state") or {}).keys()):
            if str(key).startswith("ST_") and states and str(key) not in states:
                return True
        modes = {str(a.get("mode")) for a in actions if a.get("mode")}
        for event_id, required_modes in requirements.items():
            if str(event_id) in expected_events:
                required = {str(m) for m in (required_modes or [])}
                if required and not (modes & required):
                    return True
    return False


def _rework_convergence_config(config: Optional[Dict[str, Any]]) -> Dict[str, int]:
    """读取返工收敛配置：``rework_convergence`` 或 ``policy.rework_convergence``。

    ``max_rounds``: 同一执行组允许的 E8 非基础设施类拒绝轮次上限（默认 3）。
    ``no_progress_rounds``: 连续多少轮“失败签名 + 失败任务文件内容”均无变化即停（默认 2）。
    """
    cfg = config if isinstance(config, dict) else {}
    raw = cfg.get("rework_convergence")
    if not isinstance(raw, dict):
        policy = cfg.get("policy")
        raw = policy.get("rework_convergence") if isinstance(policy, dict) else None
    raw = raw if isinstance(raw, dict) else {}

    def _clamp(key: str, default: int, lo: int, hi: int) -> int:
        try:
            val = int(raw.get(key, default))
        except (TypeError, ValueError):
            val = default
        return max(lo, min(hi, val))

    return {
        "max_rounds": _clamp("max_rounds", DEFAULT_REWORK_MAX_ROUNDS, 1, 100),
        "no_progress_rounds": _clamp("no_progress_rounds", DEFAULT_REWORK_NO_PROGRESS_ROUNDS, 1, 50),
    }


def _e8_failure_signature(
    evidence: Any, failed_task_ids: Iterable[str], failure_code: str
) -> Dict[str, Any]:
    """FAIL 的 AC / 任务 / 缺陷类型集合。只取结构化字段，不含证据文本等易变内容。"""
    ev = evidence if isinstance(evidence, dict) else {}
    failed = sorted({str(t) for t in (failed_task_ids or []) if str(t)})
    reports = ev.get("l2_reports") if isinstance(ev.get("l2_reports"), dict) else {}
    feedback = ev.get("l2_feedback") if isinstance(ev.get("l2_feedback"), dict) else {}
    tasks: Dict[str, Any] = {}
    for tid in failed:
        rep = reports.get(tid) if isinstance(reports.get(tid), dict) else {}
        findings = rep.get("findings") if isinstance(rep.get("findings"), list) else []
        ac_ids: Set[str] = set()
        defect_types: Set[str] = set()
        results: Set[str] = set()
        for item in findings:
            if not isinstance(item, dict):
                continue
            result = str(item.get("result") or "FAIL").upper()
            if result == "PASS":
                continue
            ac_ids.add(str(item.get("ac_id") or ""))
            defect_types.add(str(item.get("defect_type") or item.get("category") or ""))
            results.add(result)
        ac_ids.discard("")
        defect_types.discard("")
        entry: Dict[str, Any] = {
            "task_id": tid,
            "decision": str(rep.get("decision") or ""),
            "ac_ids": sorted(ac_ids),
            "defect_types": sorted(defect_types),
            "results": sorted(results),
        }
        if not entry["ac_ids"] and not entry["defect_types"]:
            # 无结构化 findings（L1/构建/冒烟或 L2 基础设施错误）时退回失败反馈摘要，
            # 至少保证同一失败消息重复出现时能被识别为“签名重复”。
            messages = feedback.get(tid) if isinstance(feedback.get(tid), list) else []
            normalized = sorted({" ".join(str(m).split()) for m in messages if str(m).strip()})
            entry["feedback_digest"] = stable_json_sha256(normalized) if normalized else ""
        tasks[tid] = entry
    return {"failure_code": str(failure_code or ""), "tasks": tasks}


def _e8_delivery_file_fingerprint(
    artifacts: Any, failed_task_ids: Iterable[str]
) -> Dict[str, Any]:
    """本轮交付物的文件集合 + 内容哈希。优先只看失败任务的文件（兄弟任务噪声不算进展）。"""
    arts = artifacts if isinstance(artifacts, dict) else {}
    failed = {str(t) for t in (failed_task_ids or []) if str(t)}

    def _collect(tids: Iterable[str]) -> Dict[str, str]:
        out: Dict[str, str] = {}
        for tid in sorted(set(tids)):
            art = arts.get(tid)
            if not isinstance(art, dict):
                continue
            files = art.get("files")
            if not isinstance(files, list):
                continue
            for item in files:
                if not isinstance(item, dict):
                    continue
                path = str(item.get("path") or "").replace("\\", "/")
                sha = str(item.get("sha256") or item.get("digest") or item.get("blob_sha256") or "")
                if path:
                    out[f"{tid}:{path}"] = sha
        return out

    files = _collect(failed)
    scope = "failed_tasks"
    if not files:
        files = _collect([str(k) for k in arts.keys()])
        scope = "all_tasks"
    return {"files": files, "scope": scope, "digest": stable_json_sha256(files)}


def _rework_convergence_overview(state: Any) -> Dict[str, Any]:
    """给 runtime_status / execution_overview 用的收敛视图（含停止原因与历史）。"""
    st = state if isinstance(state, dict) else {}
    dispatched = st.get("dispatched") if isinstance(st.get("dispatched"), dict) else {}
    # L2-6: 权威存档在顶层 state["rework_convergence"][gid]（dispatch 重新派发会整体
    # 替换 state["dispatched"][gid]）；这里兼容旧数据，回退读取收件记录上的字段。
    stored = st.get("rework_convergence") if isinstance(st.get("rework_convergence"), dict) else {}
    candidates: Dict[Any, Any] = {}
    for gid, conv in stored.items():
        if isinstance(conv, dict):
            candidates[gid] = conv
    for gid, rec in dispatched.items():
        if not isinstance(rec, dict) or gid in candidates:
            continue
        conv = rec.get("rework_convergence") if isinstance(rec.get("rework_convergence"), dict) else {}
        if conv:
            candidates[gid] = conv
    groups: Dict[str, Any] = {}
    for gid, conv in sorted(candidates.items(), key=lambda item: str(item[0])):
        rec = dispatched.get(gid) if isinstance(dispatched.get(gid), dict) else {}
        stop = conv.get("stop") if isinstance(conv.get("stop"), dict) else None
        if stop is None and isinstance(rec.get("rework_stop"), dict):
            stop = rec["rework_stop"]
        if not conv and not stop:
            continue
        groups[str(gid)] = {
            "round": int(conv.get("round") or 0),
            "max_rounds": conv.get("max_rounds"),
            "no_progress_rounds": conv.get("no_progress_rounds"),
            "stall_streak": int(conv.get("stall_streak") or 0),
            "stopped": bool(stop),
            "stop": stop if isinstance(stop, dict) else None,
            "history": list(conv.get("history") or [])[-20:],
        }
    return {
        "groups": groups,
        "stopped_groups": sorted(gid for gid, item in groups.items() if item.get("stopped")),
    }


def _mock_verified_groups(state: Dict[str, Any]) -> List[str]:
    """列出以 mock 回执被接收/生效的执行组。

    产物由 mock worker 生成时，即使事后把 L2 QA 切成 live，整条交付链也仍然是
    mock 产物；这类项目不得在 QA-FINAL 里被标成 ``verification_mode=real``。
    """
    out: List[str] = []
    dispatched = state.get("dispatched") if isinstance(state, dict) else None
    if not isinstance(dispatched, dict):
        return out
    for gid, rec in sorted(dispatched.items()):
        if not isinstance(rec, dict):
            continue
        if rec.get("status") not in ("TECH_ACCEPTED", "MILESTONE_ACTIVE"):
            continue
        receipt = rec.get("receipt") if isinstance(rec.get("receipt"), dict) else {}
        if (str(receipt.get("verification_mode") or "").strip().lower() == "mock"
                or receipt.get("self_check_mode") == "mock"):
            out.append(str(gid))
    return out


def _qa_report_non_real_checks(report: Dict[str, Any]) -> List[str]:
    """列出非真实/未通过的关键验收证据（scenario replay/build smoke/L2 QA）。"""
    issues: List[str] = []
    l1 = report.get("l1_report")
    records = l1.get("check_records") if isinstance(l1, dict) else None
    if isinstance(records, list):
        for rec in records:
            if not isinstance(rec, dict):
                continue
            cid = str(rec.get("check_id") or "")
            if cid.endswith("SCENARIO.REPLAY"):
                if rec.get("run_mode") != "REAL" or rec.get("result") != "PASS":
                    issues.append(f"{cid} 非真实通过（result={rec.get('result')}, run_mode={rec.get('run_mode')}）")
    bs = report.get("build_smoke")
    if not isinstance(bs, dict) or bs.get("result") != "PASS" or bs.get("run_mode") != "REAL":
        issues.append(
            f"build_smoke 非真实通过（result={(bs or {}).get('result') if isinstance(bs, dict) else None}, "
            f"run_mode={(bs or {}).get('run_mode') if isinstance(bs, dict) else None}）"
        )
    l2 = report.get("l2_report")
    if not isinstance(l2, dict) or l2.get("decision") != "PASS":
        issues.append("L2 QA 未通过")
    elif str(l2.get("reviewer_model") or "").lower().startswith("mock"):
        issues.append(f"L2 QA 为 Mock 审阅模型（{l2.get('reviewer_model')}）")
    return issues


class OrchestratorEngine:
    """Pure L2 Control & Independent Verification Engine."""

    def __init__(
        self,
        config: Optional[Dict[str, Any]] = None,
        *,
        base_dir: Optional[Path] = None,
        force_mock: bool = False,
        channel: Optional[ExecutionChannel] = None,
        integration_owner: Optional[str] = None,
    ) -> None:
        self.base_dir = (base_dir or Path.cwd()).resolve()
        self.config = config if config is not None else self._load_default_config()
        # 单写者开关（方案 §3.3/§11.3）：默认 execution（总合流器在执行层），
        # orchestrator 为 legacy 回滚。解析优先级：构造参数 > config 顶层
        # integration_owner > config.execution_integration.integration_owner
        # > 环境变量 SE_INTEGRATION_OWNER > 默认 execution。旧构造点不传参、
        # 旧 config 无此键时不报错，直接落默认 execution。
        try:
            self.integration_owner = resolve_integration_owner(self.config, explicit=integration_owner)
            # Keep config in sync so policy/descriptor builders that only
            # see config resolve the same owner as the constructor arg.
            self.config["integration_owner"] = self.integration_owner
        except ValueError as exc:
            raise OrchestratorError("ERR_SCHEMA_INVALID", str(exc)) from exc

        self.guard = BudgetGuard(self.config.get("safety", {}).get("redact_patterns"))
        state_root = self._resolve_root(self.config.get("state_root", ".orchestrator/"))
        workspace_root = self._resolve_root(self.config.get("workspace_root", "workspace/"))
        self.store = StateStore(state_root, self.guard)
        self.workspace_mgr = WorkspaceManager(workspace_root, self.store)
        self.qa_registry = QaModelRegistry(self.config, state_root=state_root, force_mock=force_mock)
        # v6.1: the DAG architect is a first-class orchestrator model role
        # (ROLE_DAG_ARCHITECT), selected from the unified model pool independently
        # of the QA verifier and of L3 execution workers.
        self.arch_registry = ArchitectModelRegistry(self.config, state_root=state_root, force_mock=force_mock)
        # v6.1: one hot-switchable orchestrator surface exposing BOTH model roles
        # (independent QA verifier + DAG architect) to the Studio model centre and
        # the L1 -> L2 model-library/pool sync.  QA and architect stay separate
        # registries/slots underneath so either can be switched independently.
        self.orchestrator_registry = CompositeOrchestratorRegistry(self.qa_registry, self.arch_registry)

        template_paths = list(self.config.get("execution_templates") or [])
        if self.config.get("execution_demo"):
            xiyou_tpl = str(self.base_dir / "examples" / "execution" / "xiyou.yaml")
            if xiyou_tpl not in template_paths and Path(xiyou_tpl).is_file():
                template_paths.append(xiyou_tpl)
        self.e1_templates = load_e1_templates(template_paths, self.base_dir) if template_paths else {}

        self.channel: ExecutionChannel = channel or self._init_channel(state_root)
        self._lock = threading.RLock()
        # Per-project scenario-authoring mutex. Held ONLY while authoring QA scenarios
        # (which can call an LLM for minutes); never while holding self._lock, so other
        # requests and health probes are not blocked. See dispatch_ready_groups().
        self._scenario_author_locks: Dict[str, threading.Lock] = {}
        self._scenario_author_locks_guard = threading.Lock()
        self._active_operations: Dict[str, str] = {}
        self._bundles: Dict[str, HandoffBundle] = {}
        self._sse_listeners: List[Callable[[Dict[str, Any]], None]] = []
        self._runtime_status: Dict[str, Dict[str, Any]] = {}
        self.job_runner = OrchestrationJobRunner(self, state_root / "orchestration_jobs")
        # v6.1: per-project architecture backfill/planning status (display-only legacy
        # backfill never touches execution state).  Guarded by self._lock.
        self._arch_runs: Dict[str, Dict[str, Any]] = {}

    def _init_channel(self, state_root: Path) -> ExecutionChannel:
        remote_cfg = self.config.get("execution_remote")
        if isinstance(remote_cfg, dict):
            return SpoolExecutionChannel(remote_cfg, self.base_dir)
        exec_url = str(self.config.get("execution_url") or "").strip()
        if exec_url:
            raw_shared = str(self.config.get("shared_blob_dir") or os.environ.get("SE_SHARED_BLOB_DIR") or "").strip()
            if raw_shared:
                shared_path = Path(raw_shared)
                if not shared_path.is_absolute():
                    shared_path = (self.base_dir / shared_path).resolve()
                return HttpExecutionChannel(exec_url, blob_root=shared_path, shared_blob_mode=True)
            return HttpExecutionChannel(exec_url, blob_root=state_root / "artifact_blobs", shared_blob_mode=False)
        return InMemoryExecutionChannel(blob_root=state_root / "artifact_blobs")

    def _resolve_root(self, raw: str) -> Path:
        p = Path(raw)
        return p.resolve() if p.is_absolute() else (self.base_dir / p).resolve()

    def _load_default_config(self) -> Dict[str, Any]:
        cfg_path = self.base_dir / "orchestrator_runtime.yaml"
        if cfg_path.exists():
            return yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        return {
            "state_root": ".orchestrator/",
            "workspace_root": "workspace/",
            "ingest": {"auxiliary_files": "compat"},
            "qa_verifier": {"mode": "mock", "vision": True, "timeout_sec": 180, "max_attempts": 2, "fallback_model": ""},
            "policy": {"max_attempts": 3, "human_spot_check": ["AUD"], "oversized_task_hours": 16},
            "budget": {"project_cost_cap": 50.0, "project_call_cap": 2000, "per_attempt_call_cap": 40},
            "estimation": {"mode": "baseline", "rework_ratio": 0.5},
            "test_mode": {"all_workers_mock": False},
        }

    # -----------------------------------------------------------------------
    # SSE, Runtime Status & L2 QA Model Settings
    # -----------------------------------------------------------------------

    def subscribe_sse(self, callback: Callable[[Dict[str, Any]], None]) -> None:
        with self._lock:
            self._sse_listeners.append(callback)

    def unsubscribe_sse(self, callback: Callable[[Dict[str, Any]], None]) -> None:
        with self._lock:
            self._sse_listeners = [cb for cb in self._sse_listeners if cb is not callback]

    def _emit(
        self,
        session: SessionState,
        event_type: str,
        *,
        task_id: Optional[str] = None,
        payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        ev = self.store.append_event(session, event_type, task_id=task_id, payload=payload)
        for cb in list(self._sse_listeners):
            try:
                cb(ev)
            except Exception as exc:
                logger.warning("SSE listener callback failed [event=%s]: %s", event_type, exc)
        return ev

    def _record_runtime_error(self, project_id: str, source: str, exc: BaseException) -> None:
        err_entry = {
            "at": utc_now_iso(),
            "source": source,
            "error_type": type(exc).__name__,
            "message": self.guard.redact_text(str(exc)),
            "traceback": self.guard.redact_text(traceback.format_exc()[-2000:]),
        }
        logger.error("Orchestrator runtime error [project=%s source=%s]: %s", project_id, source, err_entry["message"])
        with self._lock:
            st = self._runtime_status.setdefault(project_id, {"last_error": None, "error_count": 0, "recent_errors": []})
            st["last_error"] = err_entry
            st["error_count"] = int(st.get("error_count", 0)) + 1
            recent = list(st.get("recent_errors") or [])
            recent.append(err_entry)
            st["recent_errors"] = recent[-10:]
            sess = self.store.load_session(project_id)
            if sess is not None:
                self._emit(sess, "ORCHESTRATOR_ERROR", payload={"source": source, "message": err_entry["message"]})

    def _channel_status(self) -> Dict[str, Any]:
        try:
            return self.channel.status()
        except Exception as exc:
            return {
                "mode": self.channel.mode,
                "connected": False,
                "reason": self.guard.redact_text(str(exc)),
                "confirmed": 0,
                "pending": 0,
            }

    def _last_sync_summary(self, project_id: str, spec_version: str) -> Optional[Dict[str, Any]]:
        path = self._e1_e8_state_path(project_id)
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None
        if data.get("spec_version") != spec_version:
            return None
        return data.get("last_sync")

    def get_runtime_status(self, project_id: str) -> Dict[str, Any]:
        with self._lock:
            sess = self._load_session(project_id)
            st = self._runtime_status.get(project_id, {})
            channel = self._channel_status()
            try:
                conv_state = self._load_e1_e8_state(sess, self._get_bundle(sess))
            except Exception:
                conv_state = {}
            return {
                "project_id": project_id,
                "project_state": sess.project_state.value,
                "architecture": "pure_control_plane",
                "integration_owner": self.integration_owner,
                "channel_mode": self.channel.mode,
                "channel": channel,
                "last_sync": self._last_sync_summary(project_id, sess.spec_version),
                "last_error": st.get("last_error"),
                "error_count": int(st.get("error_count", 0)),
                "recent_errors": list(st.get("recent_errors") or []),
                "active_jobs": [
                    j for j in self.job_runner.list_jobs(project_id, limit=10) if j.get("status") in ("PENDING", "RUNNING")
                ],
                # L2-6: 返工收敛/终检失败的可查证据（停止原因、人工升级、最近一次终检结果）。
                "rework_convergence": _rework_convergence_overview(conv_state),
                "escalations": list(conv_state.get("escalations") or [])[-10:],
                "last_escalation": conv_state.get("last_escalation"),
                "qa_final_failure": conv_state.get("qa_final_failure"),
                "qa_final": conv_state.get("qa_final"),
                "l3_integration": conv_state.get("l3_integration"),
                "l3_completion": conv_state.get("l3_completion"),
            }

    def is_mock_mode(self) -> bool:
        return bool(self.qa_registry.force_mock or self.qa_registry.get_qa_spec().get("mode") == "mock")

    def _require_legacy_integration_owner(self, operation: str, group_id: Optional[str] = None) -> None:
        """owner=execution 时旧 E8 接收/生效/QA-FINAL 路径结构化禁用（不删代码）。

        与本类其他前置条件失败一致抛 OrchestratorError（code/message/details），
        code 用契约常量 ERR_INTEGRATION_OWNER_DISABLED；HTTP 层按 code 映射
        （orchestrator/server.py 未知 code 落 400，details 原样透传）。
        必须在任何状态读写之前调用，保证禁用时零写入。
        """
        if self.integration_owner == INTEGRATION_OWNER_ORCHESTRATOR:
            return
        details: Dict[str, Any] = {
            "integration_owner": self.integration_owner,
            "operation": operation,
            "legacy_hint": "如需回滚旧路径，显式设置 integration_owner=orchestrator（构造参数/config/SE_INTEGRATION_OWNER）。",
        }
        if group_id:
            details["group_id"] = group_id
        raise OrchestratorError(
            ERR_INTEGRATION_OWNER_DISABLED,
            f"总工程合流已归执行层总合流器（integration_owner={INTEGRATION_OWNER_EXECUTION}），"
            f"编排层旧路径 {operation} 已禁用；请在执行层提交总合流器。",
            details,
        )

    def _allow_mock_test_verification(self) -> bool:
        """仅显式测试开关允许测试链路接受 mock 回执；永不表示可验收通过/可发布。"""
        tm = self.config.get("test_mode") or {}
        return bool(tm.get("allow_mock_verification_for_tests"))

    def get_qa_model_settings(self) -> Dict[str, Any]:
        return self.qa_registry.get_settings_snapshot()

    def update_qa_model_settings(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return self.qa_registry.apply_settings(payload)

    def test_qa_model_connection(self, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return self.qa_registry.test_connection(payload)

    # v6.1: DAG architect (ROLE_DAG_ARCHITECT) model-settings accessors.  Kept
    # separate from QA accessors so existing QA-only callers keep their contract.
    def get_architect_model_settings(self) -> Dict[str, Any]:
        return self.arch_registry.get_settings_snapshot()

    def update_architect_model_settings(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return self.arch_registry.apply_settings(payload)

    def test_architect_model_connection(self, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return self.arch_registry.test_connection(payload)

    # -----------------------------------------------------------------------
    # E1/E8 Control Sidecar Persistence
    # -----------------------------------------------------------------------

    def _e1_e8_state_path(self, project_id: str) -> Path:
        return self.store.project_dir(project_id) / "e1_e8_state.json"

    def _load_e1_e8_state(self, session: SessionState, bundle: Optional[HandoffBundle] = None) -> Dict[str, Any]:
        path = self._e1_e8_state_path(session.project_id)
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("spec_version") == session.spec_version:
                return data
        b = bundle or self._get_bundle(session)
        tpl = self.e1_templates.get((session.project_id, session.spec_version))
        architecture = self._get_architecture(session.project_id, session.spec_version)
        plan = build_e1_plan(
            session,
            b,
            template=tpl,
            architecture=architecture,
            pilot_gate=self._pilot_gate_mode(),
        )
        if self.integration_owner == "execution":
            # acceptance_basis 绑定检查注册表/check_config 与逐任务 AC/场景源；
            # check_config 构建失败不阻断发布，basis 内显式记 unavailable 原因。
            try:
                check_config = build_project_check_config(
                    session, b, self.config, self.base_dir)
                check_config_error = None
            except Exception as exc:
                check_config, check_config_error = None, str(exc)
            gov_cfg = self._acceptance_governance_config()
            if gov_cfg.get("new_project_basis_version") == GOVERNED_BASIS_SCHEMA_VERSION:
                from se_contracts.check_registry import get_registered_numeric_probes

                contract = compile_acceptance_contract(
                    session, b, plan["groups"], architecture=architecture,
                    registered_numeric_probes=get_registered_numeric_probes(),
                )
                plan["published_plan"] = publish_plan(
                    session, {**plan, "task_edges": l3_task_edges(plan["task_edges"])},
                    bundle=b, check_config=check_config,
                    check_config_error=check_config_error,
                    acceptance_contract=contract,
                    seam_checkpoints=contract.seam_checkpoints,
                    trusted_seam_runner_digests=contract.trusted_seam_runner_digests)
            else:
                contract = None
                plan["published_plan"] = publish_plan(
                    session, {**plan, "task_edges": l3_task_edges(plan["task_edges"])},
                    bundle=b, check_config=check_config,
                    check_config_error=check_config_error)
        else:
            contract = None
        state = {
            "project_id": session.project_id,
            "spec_version": session.spec_version,
            "plan": plan,
            "dispatched": {},
            "pending_deliveries": {},
            "last_e12_report": None,
            "paused_by_control": False,
        }
        if contract is not None:
            state["acceptance_contract"] = contract.model_dump(mode="json")
        if isinstance(plan.get("published_plan"), dict):
            basis_now = ((plan["published_plan"].get("acceptance") or {}).get("acceptance_basis")) or {}
            if basis_now.get("schema_version"):
                state["basis_schema_version"] = str(basis_now["schema_version"])
        if architecture is not None:
            state["architecture_hash"] = plan.get("architecture_hash")
        self._save_e1_e8_state(session.project_id, state)
        return state

    def _save_e1_e8_state(self, project_id: str, state: Dict[str, Any]) -> None:
        safe = self.guard.redact_obj(state)
        atomic_write_text(self._e1_e8_state_path(project_id), json.dumps(safe, ensure_ascii=False, indent=2) + "\n")

    # -----------------------------------------------------------------------
    # v6: Architecture sidecar, descoping state and CPM overrides
    # -----------------------------------------------------------------------

    def _architecture_path(self, project_id: str) -> Path:
        return self.store.project_dir(project_id) / "architecture_plan.json"

    def _architecture_record(self, project_id: str) -> Optional[Dict[str, Any]]:
        return load_architecture(self._architecture_path(project_id))

    def _get_architecture(self, project_id: str, spec_version: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Return the executable arch-plan/v1 dict for this project/spec, or None.

        Legacy *display-only* backfill plans (``source=legacy_backfill``) are never
        returned here: every execution path (E1 grouping, XINTEG checkpoints,
        descoping, CPM overrides) must keep using the legacy task graph untouched.
        """
        rec = self._architecture_record(project_id)
        if not rec:
            return None
        plan = rec.get("plan")
        if not isinstance(plan, dict):
            return None
        if is_backfill_plan(plan):
            return None
        if spec_version is not None:
            rec_spec = str((rec.get("meta") or {}).get("spec_version") or "")
            if rec_spec and rec_spec != str(spec_version):
                return None
        return plan

    def _session_has_plannable_tasks(self, session: SessionState) -> bool:
        for task in session.tasks.values():
            kind = str(getattr(getattr(task, "kind", ""), "value", getattr(task, "kind", "")) or "").upper()
            tid = str(getattr(task, "task_id", "") or "").upper()
            if kind == "XINTEG" or tid.startswith("XINTEG-"):
                continue
            return True
        return False

    def _backfill_plan_is_fresh(self, plan: Dict[str, Any], session: SessionState) -> bool:
        plan_ids = {
            str(t.get("task_id"))
            for t in (plan.get("tasks") or [])
            if isinstance(t, dict) and t.get("task_id")
        }
        live_ids = {
            str(tid)
            for tid, task in session.tasks.items()
            if str(getattr(getattr(task, "kind", ""), "value", getattr(task, "kind", "")) or "").upper()
            not in ("XINTEG",)
            and not str(tid).upper().startswith("XINTEG-")
        }
        return plan_ids == live_ids

    def _get_architecture_display(
        self, project_id: str, spec_version: Optional[str] = None, *, persist: bool = False
    ) -> Optional[Dict[str, Any]]:
        """Return ``{plan, meta, backfill}`` for *visualisation* only.

        - Real arch-plan/v1 (LLM or deterministic) → returned as-is.
        - Legacy project without any arch plan → derived display-only backfill plan
          (``backfill=True``). Pure reads (GET topology / architecture / overview)
          must never write to the project state dir; only an explicit planning
          trigger (``persist=True`` from ``start_architecture_planning``) caches it.
        - Legacy backfill is rebuilt when the live task set changes.
        Must be called with ``self._lock`` held.
        """
        session = self.store.load_session(project_id)
        if session is None:
            return None
        rec = self._architecture_record(project_id) or {}
        plan = rec.get("plan") if isinstance(rec.get("plan"), dict) else None
        meta = rec.get("meta") if isinstance(rec.get("meta"), dict) else {}
        if plan is not None and spec_version is not None:
            rec_spec = str((meta or {}).get("spec_version") or "")
            if rec_spec and rec_spec != str(spec_version):
                plan = None
        if plan is not None and not is_backfill_plan(plan):
            return {"plan": plan, "meta": meta or {}, "backfill": False}
        if plan is not None and is_backfill_plan(plan) and self._backfill_plan_is_fresh(plan, session):
            return {"plan": plan, "meta": meta or {}, "backfill": True}
        if not self._session_has_plannable_tasks(session):
            return None
        try:
            bundle = self._get_bundle(session)
        except Exception:
            bundle = None
        result = build_backfill_architecture(session, bundle)
        result.meta["spec_version"] = session.spec_version
        result.meta["project_id"] = project_id
        if persist:
            save_architecture(self._architecture_path(project_id), result)
        return {"plan": result.plan, "meta": result.meta, "backfill": True}

    def _arch_registry_mode(self) -> str:
        try:
            return str(self.arch_registry.get_arch_spec().get("effective_mode") or "off")
        except Exception:
            return "off"

    def get_architecture_status(self, project_id: str) -> Dict[str, Any]:
        """Planning/display state contract consumed by the studio UI (``planning`` key).

        Shape: ``{status, planning, architecture_enabled, can_generate, error,
        backfill_mode, source, fallback_reason, model, provider, mode,
        started_at, finished_at}``.
        """
        with self._lock:
            session = self._load_session(project_id)
            spec = session.spec_version
            real = self._get_architecture(project_id, spec)
            run = dict(self._arch_runs.get(project_id) or {})
            tasks_exist = self._session_has_plannable_tasks(session)
            reg_enabled = bool(self.arch_registry.can_generate())
            reg_mode = self._arch_registry_mode()
            base: Dict[str, Any] = {
                "status": "missing",
                "planning": False,
                "architecture_enabled": bool(reg_enabled or tasks_exist),
                "can_generate": bool(tasks_exist or reg_enabled),
                "error": None,
                "backfill_mode": None,
                "source": None,
                "fallback_reason": None,
                "model": None,
                "provider": None,
                "mode": reg_mode if reg_enabled else "off",
                "started_at": run.get("started_at"),
                "finished_at": run.get("finished_at"),
            }
            if real is not None:
                rec_meta = (self._architecture_record(project_id) or {}).get("meta") or {}
                fallback = real.get("fallback_reason") or rec_meta.get("fallback_reason")
                base.update(
                    {
                        "status": "ready",
                        "planning": False,
                        "source": str(real.get("source") or rec_meta.get("source") or ""),
                        "fallback_reason": fallback,
                        "model": rec_meta.get("model"),
                        "provider": rec_meta.get("provider"),
                        "mode": "fallback" if fallback else ("mock" if str(rec_meta.get("model") or "").lower().startswith("mock") else "llm"),
                    }
                )
                return base
            display = self._get_architecture_display(project_id, spec)
            if display is not None and display.get("backfill"):
                dmeta = display.get("meta") or {}
                base.update(
                    {
                        "status": "ready",
                        "planning": False,
                        "backfill_mode": "visual_only",
                        "source": "legacy_backfill",
                        "fallback_reason": None,
                        "model": None,
                        "provider": None,
                        "mode": "backfill",
                        "started_at": run.get("started_at"),
                        "finished_at": run.get("finished_at") or dmeta.get("created_at"),
                    }
                )
                return base
            if run.get("status") == "planning":
                base.update({"status": "planning", "planning": True})
                return base
            if run.get("status") == "failed":
                base.update({"status": "failed", "error": run.get("error") or "架构规划失败"})
                return base
            if not tasks_exist and reg_enabled:
                # Planner is enabled but this project has no task baseline yet; the UI
                # shows a retry-able failure instead of silently falling back.
                base.update(
                    {
                        "status": "failed",
                        "planning": False,
                        "error": "当前项目尚无任务基线，无法生成模块化架构；请先完成项目初始化。",
                    }
                )
                return base
            return base

    def start_architecture_planning(self, project_id: str, *, force: bool = False) -> Dict[str, Any]:
        """Ensure a displayable modular architecture exists for ``project_id``.

        Legacy projects (tasks exist, no arch plan) get a synchronous, read-only
        backfill (fast: derived from existing tasks + GDD interaction matrix). Real
        LLM planning only happens when a project is initialised/imported in v6 mode
        (``_init_new_project``); it is never re-run against a live legacy session.
        Idempotent: repeated calls and ``force`` return the current status.
        """
        with self._lock:
            session = self._load_session(project_id)
            spec = session.spec_version
            run = self._arch_runs.setdefault(project_id, {})
            real = self._get_architecture(project_id, spec)
            if real is not None:
                return self.get_architecture_status(project_id)
            if run.get("status") == "planning":
                return self.get_architecture_status(project_id)
            if self._session_has_plannable_tasks(session):
                run["status"] = "ready"
                run["started_at"] = run.get("started_at") or utc_now_iso()
                run["finished_at"] = utc_now_iso()
                run["error"] = None
                try:
                    display = self._get_architecture_display(project_id, spec, persist=True)
                except Exception as exc:  # pragma: no cover - defensive
                    run["status"] = "failed"
                    run["error"] = self.guard.redact_text(str(exc))
                    return self.get_architecture_status(project_id)
                if display is None:
                    run["status"] = "failed"
                    run["error"] = "无法从当前任务与策划案回填模块化架构。"
                return self.get_architecture_status(project_id)
            if self.arch_registry.can_generate():
                run["status"] = "failed"
                run["started_at"] = run.get("started_at") or utc_now_iso()
                run["finished_at"] = utc_now_iso()
                run["error"] = "当前项目尚无任务基线，无法生成模块化架构；请先完成项目初始化。"
            return self.get_architecture_status(project_id)

    def _descoping_state(self, project_id: str, spec_version: Optional[str] = None) -> Dict[str, Any]:
        # descoping.load_state/save_state resolve paths as
        # ``<state_root>/<project_id>/descoping_state.json``; pass the store's state root
        # (NOT project_dir, which would nest the project id twice and never be found).
        try:
            state = descoping_mod.load_state(self.store.state_root, project_id)
        except Exception:
            state = descoping_mod.empty_state(project_id, spec_version)
        if spec_version and state.get("spec_version") and state.get("spec_version") != spec_version:
            state = descoping_mod.empty_state(project_id, spec_version)
        return state

    def _save_descoping_state(self, project_id: str, state: Dict[str, Any]) -> None:
        safe = self.guard.redact_obj(state)
        descoping_mod.save_state(self.store.state_root, project_id, safe)

    def _duration_overrides(self, project_id: str, spec_version: Optional[str] = None) -> Dict[str, float]:
        arch = self._get_architecture(project_id, spec_version)
        if not arch:
            return {}
        try:
            return descoping_mod.duration_overrides(arch, self._descoping_state(project_id, spec_version))
        except Exception:
            return {}

    def _refresh_cpm_locked(self, session: SessionState) -> None:
        session.cpm = compute_cpm(
            list(session.tasks.values()),
            session.lead_pillars,
            duration_overrides=self._duration_overrides(session.project_id, session.spec_version),
        )

    def _plan_and_compile_architecture(
        self, bundle: HandoffBundle, graph: Any, *, engine_plugin_id: Optional[str] = None
    ) -> Optional[ArchitecturePlanResult]:
        """Run the LLM architect (or deterministic fallback) and refine the baseline graph.

        Returns None when ``dag_architect.mode == "off"`` (legacy behaviour preserved).
        """
        cfg = normalize_arch_config(self.config)
        if str(cfg.get("mode") or "off").lower() == "off":
            return None
        planner_cfg = self.arch_registry.get_planner_config()
        if str(planner_cfg.get("mode") or "off").lower() == "off":
            planner_cfg = dict(cfg)
        spec = self.arch_registry.get_arch_spec()
        arch_client = build_architect_client(spec)
        result = plan_architecture(
            bundle,
            {t.task_id: t for t in graph.tasks},
            config=planner_cfg,
            client=arch_client,
            is_mock=self.is_mock_mode(),
        )
        compiled = compile_architecture(
            bundle, {t.task_id: t for t in graph.tasks}, result.plan, engine_plugin_id=engine_plugin_id
        )
        ordered = [compiled[t.task_id] for t in graph.tasks] + [
            compiled[nid] for nid in xintegr_node_ids(result.plan) if nid in compiled
        ]
        # keep any baseline task that is not in the plan (defensive; normally only XINTEG is added)
        seen = {t.task_id for t in ordered}
        ordered.extend(t for tid, t in compiled.items() if tid not in seen)
        graph.tasks = ordered
        result.meta["spec_version"] = bundle.manifest.spec_version
        result.meta["project_id"] = bundle.manifest.project_id
        save_architecture(self._architecture_path(bundle.manifest.project_id), result)
        return result

    @staticmethod
    def _delegated_xintegr_receipt_evidence(
        nid: str,
        triggers: Sequence[str],
        e1_state: Dict[str, Any],
    ) -> Optional[List[Dict[str, Any]]]:
        """Verify audited MILESTONE_ACTIVE delegated receipts prove ``V6.XINTEG.<nid>.*`` PASS.

        Returns structured evidence records only when every plan group covering
        ``triggers`` is ``MILESTONE_ACTIVE`` with an audited ``delegated_receipt``
        (``verdict == TECH_ACCEPTED``) and at least one matching ``V6.XINTEG.<nid>``
        check exists with 100% ``PASS`` status (zero failures).  Never rubber-stamps.
        """
        plan_groups = (e1_state.get("plan") or {}).get("groups") or {}
        dispatched = e1_state.get("dispatched") or {}
        trigger_set = {str(t) for t in triggers if t}
        if not trigger_set or not isinstance(plan_groups, dict) or not isinstance(dispatched, dict):
            return None
        covering_gids = [
            str(gid)
            for gid, entry in plan_groups.items()
            if isinstance(entry, dict) and trigger_set.intersection(str(t) for t in (entry.get("task_ids") or []))
        ]
        if not covering_gids:
            return None
        prefix = f"V6.XINTEG.{nid}."
        exact = f"V6.XINTEG.{nid}"
        matched: List[Dict[str, Any]] = []
        for gid in sorted(covering_gids):
            rec = dispatched.get(gid)
            if not isinstance(rec, dict) or rec.get("status") != "MILESTONE_ACTIVE":
                return None
            rcpt = rec.get("receipt")
            if not isinstance(rcpt, dict):
                return None
            if str(rcpt.get("verdict") or "") != "TECH_ACCEPTED":
                return None
            if str(rcpt.get("verification_mode") or "") != "delegated_receipt":
                return None
            checks = rcpt.get("verification")
            if not isinstance(checks, list):
                checks = (rcpt.get("verification_summary") or {}).get("checks") or []
            for item in checks:
                if not isinstance(item, dict):
                    continue
                cname = str(item.get("name") or item.get("check_id") or "")
                if cname != exact and not cname.startswith(prefix):
                    continue
                status = str(item.get("status") or item.get("result") or "").upper()
                if status != "PASS":
                    return None
                matched.append(
                    {
                        "group_id": gid,
                        "check": cname,
                        "status": "PASS",
                        "evidence_ref": item.get("evidence_ref"),
                    }
                )
        return matched if matched else None

    def _activate_xintegr_locked(
        self,
        session: SessionState,
        merged_commit: Optional[str] = None,
        *,
        e1_state: Optional[Dict[str, Any]] = None,
    ) -> List[str]:
        """Mark XINTEG coordination checkpoints satisfied once verified.

        For projects with ``seam_checkpoints`` / ``seam_contract`` (when
        ``executable_xinteg_enabled`` is active):
        - Compiled seam checkpoints (e.g. ``XINTEG-STATIC-01``) are NEVER activated
          here; they stay PENDING until audited via ``audit_and_project_seam_receipts``.
        - Architecture-planner per-module XINTEG nodes (e.g. ``XINTEG-M01-M04``) are
          NOT rubber-stamped either; they are projected only when all covering groups
          are ``MILESTONE_ACTIVE`` with audited ``delegated_receipt`` evidence proving
          real ``V6.XINTEG.<nid>.*`` checks passed (0 failures).
        """
        gov_cfg = self._acceptance_governance_config()
        has_seams = False
        seam_cp_ids: set = set()
        loaded_e1: Optional[Dict[str, Any]] = e1_state if isinstance(e1_state, dict) else None
        if gov_cfg.get("executable_xinteg_enabled"):
            try:
                if loaded_e1 is None:
                    e1_path = self._e1_e8_state_path(session.project_id)
                    loaded_e1 = json.loads(e1_path.read_text(encoding="utf-8"))
                if loaded_e1.get("spec_version") != session.spec_version:
                    raise ValueError("E1 spec_version mismatch")
                pub = (loaded_e1.get("plan") or {}).get("published_plan") or {}
                basis = ((pub.get("acceptance") or {}).get("acceptance_basis") or {})
                raw_cps = pub.get("seam_checkpoints") or basis.get("seam_checkpoints") or []
                seam_cp_ids = {
                    str(cp.get("checkpoint_id"))
                    for cp in raw_cps
                    if isinstance(cp, dict) and cp.get("checkpoint_id")
                }
                has_seams = bool(seam_cp_ids or basis.get("seam_contract"))
            except Exception as exc:
                logger.warning("XINTEG 暂停激活，E1 状态读取失败 [project=%s error=%s]",
                               session.project_id, type(exc).__name__)
                return []
        arch = self._get_architecture(session.project_id, session.spec_version)
        if not arch:
            return []
        nodes = {str(x.get("node_id")): x for x in arch.get("xintegr", []) if x.get("node_id")}
        activated: List[str] = []
        changed = True
        while changed:
            changed = False
            for nid, node in nodes.items():
                if has_seams and nid in seam_cp_ids:
                    continue
                task = session.tasks.get(nid)
                if task is None or task.state in (TaskStatus.SUCCEEDED, TaskStatus.SKIPPED):
                    continue
                triggers = [str(t) for t in node.get("trigger_task_ids", [])]
                if not triggers:
                    continue
                ok = all(
                    tid in session.tasks
                    and (
                        session.tasks[tid].state == TaskStatus.SUCCEEDED
                        or (session.tasks[tid].state == TaskStatus.SKIPPED and session.tasks[tid].skip.waiver is True)
                    )
                    for tid in triggers
                )
                if not ok:
                    continue
                receipt_evidence: Optional[List[Dict[str, Any]]] = None
                if has_seams:
                    if loaded_e1 is None:
                        continue
                    receipt_evidence = self._delegated_xintegr_receipt_evidence(nid, triggers, loaded_e1)
                    if not receipt_evidence:
                        continue
                evidence = [
                    {
                        "task_id": tid,
                        "last_commit": session.tasks[tid].last_commit,
                        "state": session.tasks[tid].state.value,
                    }
                    for tid in triggers
                ]
                task.state = TaskStatus.SUCCEEDED
                task.last_commit = merged_commit or task.last_commit
                payload = {
                    "node_id": nid,
                    "title": node.get("title"),
                    "module_ids": node.get("module_ids", []),
                    "trigger_task_ids": triggers,
                    "checks": node.get("checks", []),
                    "evidence": evidence,
                    "verification_mode": "delegated_xintegr_receipt" if receipt_evidence else "checkpoint",
                    "verified_by": "orchestrator_receipt_audit" if receipt_evidence else "orchestrator",
                }
                if receipt_evidence:
                    payload["receipt_checks"] = receipt_evidence
                self._emit(session, "XINTEG_VERIFIED", task_id=nid, payload=payload)
                activated.append(nid)
                changed = True
        return activated

    # -----------------------------------------------------------------------
    # v6: workload descoping (减重) — proposal / approval / rejection
    # -----------------------------------------------------------------------

    def _descoping_event_payload(self, outcome: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "status": outcome.get("status"),
            "proposal_id": outcome.get("proposal_id"),
            "gap_before_hours": outcome.get("gap_before_hours"),
            "gap_after_hours": outcome.get("gap_after_hours"),
            "residual_gap_hours": outcome.get("residual_gap_hours"),
            "available_hours": outcome.get("available_hours"),
            "estimated_remaining_hours": outcome.get("estimated_remaining_hours"),
            "cp_after_hours": outcome.get("cp_after_hours"),
            "applied": [
                {k: item.get(k) for k in ("task_id", "from", "to", "from_tier", "to_tier", "reason", "cp_gain_hours")}
                for item in (outcome.get("applied") or [])
            ],
            "pending_count": len(outcome.get("pending") or []),
            "message": outcome.get("message"),
        }

    def _maybe_auto_descope_locked(self, session: SessionState, report: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Trigger descoping planning from an E12 report carrying scheduling-pressure numbers."""
        architecture = self._get_architecture(session.project_id, session.spec_version)
        if architecture is None:
            return None
        available = report.get("available_hours")
        estimated = report.get("estimated_remaining_hours")
        if not isinstance(available, (int, float)) or isinstance(available, bool):
            return None
        if not isinstance(estimated, (int, float)) or isinstance(estimated, bool):
            return None
        state = self._descoping_state(session.project_id, session.spec_version)
        new_state, outcome = descoping_mod.plan_descoping(
            session, architecture, report, config=self.config, state=state
        )
        self._save_descoping_state(session.project_id, new_state)
        if outcome.get("status") not in ("within_budget", "invalid_report"):
            self._emit(session, "DESCOPING_PLANNED", payload=self._descoping_event_payload(outcome))
        self._refresh_cpm_locked(session)
        return outcome

    def request_descoping(self, project_id: str, report: Dict[str, Any]) -> Dict[str, Any]:
        """Plan workload descoping for a time-pressure report (from L3 or the human director)."""
        with self._lock:
            session = self._load_session(project_id)
            architecture = self._get_architecture(project_id, session.spec_version)
            if architecture is None:
                raise OrchestratorError("ERR_ARCH_DISABLED", "该项目未启用架构计划（arch-plan/v1），不能进行减重规划。")
            if not isinstance(report, dict):
                raise OrchestratorError("ERR_SCHEMA_INVALID", "减重压力报告必须是 JSON 对象。")
            state = self._descoping_state(project_id, session.spec_version)
            new_state, outcome = descoping_mod.plan_descoping(
                session, architecture, report, config=self.config, state=state
            )
            self._save_descoping_state(project_id, new_state)
            self._emit(session, "DESCOPING_PLANNED", payload=self._descoping_event_payload(outcome))
            self._refresh_cpm_locked(session)
            self.store.save_session(session)
            pending = [p for p in new_state.get("proposals", []) if isinstance(p, dict) and p.get("status") == "pending"]
            return {
                "outcome": outcome,
                "pending_proposals": pending,
                "summary": new_state.get("summary"),
                "tiers": new_state.get("tiers"),
            }

    def get_descoping(self, project_id: str) -> Dict[str, Any]:
        with self._lock:
            session = self._load_session(project_id)
            state = self._descoping_state(project_id, session.spec_version)
            pending = [p for p in state.get("proposals", []) if isinstance(p, dict) and p.get("status") == "pending"]
            return {
                "project_id": project_id,
                "spec_version": session.spec_version,
                "architecture_enabled": self._get_architecture(project_id, session.spec_version) is not None,
                "state": state,
                "pending_proposals": pending,
                "summary": state.get("summary"),
            }

    def get_architecture(self, project_id: str) -> Dict[str, Any]:
        """Return the module architecture plan (real arch plan, or legacy backfill for display)."""
        with self._lock:
            session = self._load_session(project_id)
            real = self._get_architecture(project_id, session.spec_version)
            display = self._get_architecture_display(project_id, session.spec_version)
            if display is None:
                return {
                    "project_id": project_id,
                    "spec_version": session.spec_version,
                    "enabled": False,
                    "executable": False,
                    "backfill": False,
                    "plan": None,
                    "meta": None,
                }
            plan = display["plan"]
            backfill = bool(display.get("backfill"))
            return {
                "project_id": project_id,
                "spec_version": session.spec_version,
                "enabled": True,
                "executable": real is not None,
                "backfill": backfill,
                "backfill_mode": "visual_only" if backfill else None,
                "plan": plan,
                "meta": display.get("meta") or {},
            }

    def decide_descoping(
        self,
        project_id: str,
        proposal_id: str,
        *,
        approve: bool,
        task_ids: Optional[List[str]] = None,
        reviewer: str = "human_director",
    ) -> Dict[str, Any]:
        with self._lock:
            session = self._load_session(project_id)
            architecture = self._get_architecture(project_id, session.spec_version)
            if architecture is None:
                raise OrchestratorError("ERR_ARCH_DISABLED", "该项目未启用架构计划（arch-plan/v1），不能审批减重提案。")
            state = self._descoping_state(project_id, session.spec_version)
            if approve:
                new_state, outcome = descoping_mod.approve_proposal(
                    state, proposal_id, task_ids=task_ids, reviewer=reviewer
                )
                event_type = "DESCOPING_APPROVED"
            else:
                new_state, outcome = descoping_mod.reject_proposal(
                    state, proposal_id, reviewer=reviewer
                )
                event_type = "DESCOPING_REJECTED"
            self._save_descoping_state(project_id, new_state)
            self._emit(session, event_type, payload=self._descoping_event_payload(outcome))
            self._refresh_cpm_locked(session)
            self.store.save_session(session)
            pending = [p for p in new_state.get("proposals", []) if isinstance(p, dict) and p.get("status") == "pending"]
            return {
                "outcome": outcome,
                "pending_proposals": pending,
                "summary": new_state.get("summary"),
                "tiers": new_state.get("tiers"),
            }

    # -----------------------------------------------------------------------
    # Project Queries, Contracts, Baseline & Evidence
    # -----------------------------------------------------------------------

    def list_projects(self) -> List[Dict[str, Any]]:
        with self._lock:
            out: List[Dict[str, Any]] = []
            for pid in self.store.list_project_ids():
                sess = self.store.load_session(pid)
                if sess is not None:
                    out.append(
                        {
                            "project_id": sess.project_id,
                            "spec_version": sess.spec_version,
                            "project_state": sess.project_state.value,
                            "scope_tier": sess.scope_tier,
                            "cp_progress": sess.cpm.progress_cp,
                            "overall_progress": sess.cpm.progress_all,
                            "task_count": len(sess.tasks),
                        }
                    )
            return out

    def _load_session(self, project_id: str) -> SessionState:
        sess = self.store.load_session(project_id)
        if sess is None:
            raise OrchestratorError("ERR_PROJECT_NOT_FOUND", f"项目不存在: {project_id}")
        return sess

    def get_session(self, project_id: str) -> SessionState:
        with self._lock:
            return self._load_session(project_id)

    def _get_bundle(self, session: SessionState) -> HandoffBundle:
        key = f"{session.project_id}@{session.spec_version}:{session.canonical_sha256}"
        if key not in self._bundles:
            self._bundles[key] = load_handoff_bundle(Path(session.handoff_dir))
        return self._bundles[key]

    def get_execution_overview(self, project_id: str) -> Dict[str, Any]:
        with self._lock:
            session = self._load_session(project_id)
            bundle = self._get_bundle(session)
            state = self._load_e1_e8_state(session, bundle)
            arch_display = self._get_architecture_display(project_id, session.spec_version)
            arch_rec = arch_display["plan"] if arch_display is not None else None
            arch_is_backfill = bool(arch_display.get("backfill")) if arch_display is not None else False
            desc_state = self._descoping_state(project_id, session.spec_version)
            architecture_view = None
            if arch_rec is not None:
                plan = arch_rec
                arch_meta = arch_display.get("meta") or {}
                architecture_view = {
                    "enabled": True,
                    "executable": not arch_is_backfill,
                    "backfill": arch_is_backfill,
                    "backfill_mode": "visual_only" if arch_is_backfill else None,
                    "schema_version": plan.get("schema_version"),
                    "architecture_hash": plan.get("architecture_hash"),
                    "meta": arch_meta,
                    "module_count": len(plan.get("modules") or []),
                    "task_count": len(plan.get("tasks") or []),
                    "cross_link_count": len(plan.get("cross_links") or []),
                    "xintegr_count": len(plan.get("xintegr") or []),
                    "modules": [
                        {
                            "module_id": m.get("module_id"),
                            "name": m.get("name") or m.get("title"),
                            "kind": m.get("kind") or ("backfill" if arch_is_backfill else None),
                            "task_ids": list(m.get("task_ids") or []),
                        }
                        for m in (plan.get("modules") or [])
                    ],
                }
            pending_desc = [
                p for p in (desc_state.get("proposals") or []) if isinstance(p, dict) and p.get("status") == "pending"
            ]
            verified_sr = dict(state.get("verified_seam_receipts") or {})
            latest_sr = dict(state.get("latest_seam_receipts") or {})
            merged_sr: Dict[str, Dict[str, Any]] = {}
            for _cp_id, _rec in verified_sr.items():
                if isinstance(_rec, dict):
                    merged_sr[_cp_id] = dict(_rec)
            for _cp_id, _rec in latest_sr.items():
                if isinstance(_rec, dict):
                    merged_sr[_cp_id] = dict(_rec)
            seam_diags: Dict[str, Dict[str, Any]] = {}
            if any(str(r.get("status") or "").upper() in ("FAILED", "FAIL") for r in merged_sr.values()):
                from .fault_localizer import diagnose_failure as _diagnose_seam_failure
                _gov_cfg = self._acceptance_governance_config()
                for _cp_id, _rec in merged_sr.items():
                    if str(_rec.get("status") or "").upper() in ("FAILED", "FAIL"):
                        seam_diags[_cp_id] = _diagnose_seam_failure(
                            scope_id=_cp_id,
                            session=session,
                            bundle=bundle,
                            e1_state=state,
                            seam_receipt=_rec,
                            auto_reopen_high_confidence_only=bool(
                                _gov_cfg.get("auto_reopen_high_confidence_only", False)
                            ),
                        )
            return {
                "project_id": session.project_id,
                "spec_version": session.spec_version,
                "project_state": session.project_state.value,
                "channel_mode": self.channel.mode,
                "channel": self._channel_status(),
                "last_sync": state.get("last_sync"),
                "plan": state["plan"],
                "dispatched": state["dispatched"],
                "pending_deliveries": sorted(state["pending_deliveries"].keys()),
                "last_e12_report": state.get("last_e12_report"),
                "paused_by_control": bool(state.get("paused_by_control")),
                # L2-6: 返工收敛停止原因 / 人工升级记录 / 终检失败记录。
                "rework_convergence": _rework_convergence_overview(state),
                "escalations": list(state.get("escalations") or [])[-10:],
                "last_escalation": state.get("last_escalation"),
                "qa_final_failure": state.get("qa_final_failure"),
                "qa_final": state.get("qa_final"),
                "l3_integration": state.get("l3_integration"),
                "l3_completion": state.get("l3_completion"),
                "seam_receipts": merged_sr,
                "seam_diagnoses": seam_diags,
                "architecture": architecture_view,
                "descoping": {
                    "summary": desc_state.get("summary"),
                    "pending_count": len(pending_desc),
                    "pending_proposals": [
                        {
                            "proposal_id": p.get("proposal_id"),
                            "status": p.get("status"),
                            "candidate_count": len(p.get("candidates") or p.get("items") or []),
                        }
                        for p in pending_desc
                    ],
                    "tiers": desc_state.get("tiers") or {},
                },
            }

    def _delegation_config(self) -> Dict[str, Any]:
        return normalize_delegation_config(self.config)

    def _verify_delegated_git_ground_truth(
        self, project_id: str, receipt: Dict[str, Any], *, spec_version: Optional[str] = None,
        target_branch: Optional[str] = None
    ) -> Tuple[bool, str]:
        """Deterministic git audit of an execution-layer receipt (commit/tree/base/branch reachability)."""
        commit = str(receipt.get("git_commit_sha") or "")
        tree = str(receipt.get("git_tree_sha") or "")
        base = str(receipt.get("integration_base") or "")
        branch = target_branch or str(receipt.get("target_branch") or "main")
        if not (commit and tree and base):
            return False, "回执缺少 git_commit_sha / git_tree_sha / integration_base"
        try:
            root = self.config.get("delegated_git_root")
            if root and spec_version:
                total_root = (self.base_dir / root).resolve()
                repo = (total_root / project_id / spec_version / "repo").resolve()
                if not repo.is_relative_to(total_root):
                    return False, "执行层合流仓库路径越界"
                git = GitSandbox(repo)
            else:
                git = self.workspace_mgr.git_for(project_id)
            repo_dir = git.repo_dir
        except Exception as exc:  # pragma: no cover - defensive
            return False, f"无法定位项目 Git 沙箱: {exc}"
        if not (repo_dir / ".git").is_dir():
            return False, "项目 Git 沙箱不存在，无法核验执行层自报的合流提交"

        def run(args: List[str]) -> Tuple[bool, str]:
            try:
                ok, out = git._run_git(args)
            except Exception as exc:  # pragma: no cover - defensive
                return False, str(exc)
            return bool(ok), str(out or "").strip()

        ok, _ = run(["cat-file", "-e", f"{commit}^{{commit}}"])
        if not ok:
            return False, f"git_commit_sha 不存在于项目仓库: {commit}"
        ok, actual_tree = run(["rev-parse", f"{commit}^{{tree}}"])
        if not ok or actual_tree != tree:
            return False, "git_tree_sha 与执行层提交的真实 tree 不一致"
        ok, _ = run(["merge-base", "--is-ancestor", base, commit])
        if not ok:
            return False, "integration_base 不是执行层提交的祖先（历史被改写或基线不符）"
        target_ref = f"refs/heads/{branch}"
        ok, _ = run(["rev-parse", "--verify", target_ref])
        if not ok:
            return False, f"目标分支不存在: {branch}"
        ok, _ = run(["merge-base", "--is-ancestor", commit, target_ref])
        if not ok:
            return False, f"执行层声称合流的提交尚未进入目标分支 {branch}"
        return True, ""

    def _delegated_receipt_from_delivery(
        self,
        session: SessionState,
        group_id: str,
        group_entry: Dict[str, Any],
        dispatch_rec: Dict[str, Any],
        delivery_payload: Dict[str, Any],
        artifacts: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Validate ``merge_audit_receipt`` + evidence + git ground truth and build an E8 receipt.

        Raises OrchestratorError("ERR_EXEC_CONFLICT", ...) when the receipt is present but invalid.
        """
        raw = delivery_payload.get("merge_audit_receipt")
        evidence = delivery_payload.get("verification_evidence")
        result = validate_merge_audit_receipt(
            raw,
            group_id=group_id,
            authorization_id=str(dispatch_rec.get("authorization_id") or ""),
            revision_seq=dispatch_rec.get("revision_seq", 0),
            task_ids=list(group_entry.get("task_ids") or []),
            group_kind=str(group_entry.get("group_kind") or "production"),
            baseline=delivery_payload.get("integration_base") or delivery_payload.get("baseline"),
            manifest_sha256=delivery_payload.get("manifest_sha256"),
            candidate_id=delivery_payload.get("candidate_id"),
            verification_evidence=evidence,
            config=self.config,
        )
        if not result["valid"]:
            raise OrchestratorError(
                "ERR_EXEC_CONFLICT",
                "委托回执校验失败: " + "; ".join(result["errors"][:8]),
                {"receipt_errors": result["errors"]},
            )
        rc = result["receipt"]
        git_ok, git_err = self._verify_delegated_git_ground_truth(session.project_id, rc, spec_version=session.spec_version)
        if not git_ok:
            raise OrchestratorError("ERR_EXEC_CONFLICT", f"委托回执 Git 核验失败: {git_err}", {"git_error": git_err})
        tree_files: Dict[str, str] = {}
        for _tid, art in (artifacts or {}).items():
            if not isinstance(art, dict):
                continue
            for f in art.get("files") or []:
                if isinstance(f, dict) and isinstance(f.get("path"), str) and isinstance(f.get("sha256"), str):
                    tree_files[f["path"]] = f["sha256"]
        checks = rc["verification_summary"].get("checks") or []
        return {
            "verdict": "TECH_ACCEPTED",
            "verification_mode": "delegated_receipt",
            "self_verified": True,
            "group_id": group_id,
            "candidate_id": rc["candidate_id"],
            "package_sha256": delivery_payload.get("package_sha256"),
            "manifest_sha256": delivery_payload.get("manifest_sha256"),
            "baseline": delivery_payload.get("baseline"),
            "candidate_commit": rc["git_commit_sha"],
            "candidate_tree": rc["git_tree_sha"],
            "integration_base": rc["integration_base"],
            "target_branch": rc["target_branch"],
            "merged_by": rc["merged_by"],
            "merged_at": rc["merged_at"],
            "git_commit_sha": rc["git_commit_sha"],
            "git_tree_sha": rc["git_tree_sha"],
            "tree_files": tree_files,
            "merge_revision": delivery_payload.get("merge_revision"),
            "verification": [
                {
                    "name": c.get("name"),
                    "status": c.get("status"),
                    "evidence_ref": c.get("evidence_ref"),
                    "source": "execution_layer",
                }
                for c in checks
            ],
            "verification_summary": rc["verification_summary"],
            "merge_audit_receipt": rc,
            "evidence_sha256": rc["evidence_sha256"],
            "artifact_manifest_sha256": rc["artifact_manifest_sha256"],
            "accepted_at": utc_now_iso(),
            "release_eligible": True,
            "verification_notes": ["delegated_receipt_audited", "l2_e8_build_and_merge_skipped"],
        }

    def _git_head_and_tree(self, project_id: str) -> Tuple[Optional[str], Optional[str], Optional[str], bool]:
        git = self.workspace_mgr.git_for(project_id)
        if not (git.repo_dir / ".git").is_dir():
            return None, None, None, False
        ok_b, branch = git._run_git(["symbolic-ref", "--short", "HEAD"])
        ok_h, head = git._run_git(["rev-parse", "HEAD"])
        ok_t, tree = git._run_git(["rev-parse", "HEAD^{tree}"])
        ok_s, status_out = git._run_git(["status", "--porcelain", "--untracked-files=all"])
        return (
            branch.strip() if ok_b else None,
            head.strip() if ok_h else None,
            tree.strip() if ok_t else None,
            bool(ok_s and not status_out.strip()),
        )

    def get_project_baseline(self, project_id: str) -> Dict[str, Any]:
        with self._lock:
            session = self._load_session(project_id)
            branch, head, tree, clean = self._git_head_and_tree(project_id)
            tech_task = session.tasks.get("TECH-001")
            tech_commit = tech_task.last_commit if tech_task else None
            integ_base_sha = stable_json_sha256(
                {
                    "canonical_sha256": session.canonical_sha256,
                    "contracts": session.contract_sha256,
                    "tech_base": tech_commit,
                }
            )
            main_ws = self.workspace_mgr.main_workspace(project_id)
            contract_paths = ("contracts/tech_profile.yaml", "contracts/state_events.json", "contracts/asset_schemas.json")
            generated_paths = tuple(
                f"game/src/generated/{n}.json" for n in ("narrative_index", "art_index", "audio_index", "modules_registry")
            )
            contract_files_map = {
                p: (compute_file_sha256(main_ws / p) if (main_ws / p).is_file() else None) for p in contract_paths
            }
            return {
                "schema_version": "project_baseline/v2",
                "project_id": session.project_id,
                "spec_version": session.spec_version,
                "branch": branch,
                "git_branch": branch,
                "head_commit": head,
                "git_head": head,
                "head_tree": tree,
                "working_tree_clean": clean,
                "is_clean": clean,
                "isolated_import_ready": bool(branch == "main" and clean and head),
                "tech_commit": tech_commit,
                "integration_baseline_sha256": integ_base_sha,
                "contract_files": contract_files_map,
                "contracts_files": contract_files_map,
                "generated_files": {
                    p: (compute_file_sha256(main_ws / p) if (main_ws / p).is_file() else None) for p in generated_paths
                },
            }

    def get_project_check_config(self, project_id: str, *, persist: bool = False) -> Dict[str, Any]:
        with self._lock:
            session = self._load_session(project_id)
            bundle = self._get_bundle(session)
            cfg = build_project_check_config(session, bundle, self.config, self.base_dir)
            if persist:
                self.store.write_evidence_json(project_id, "CHECK_CONFIG", f"project_check_config_{session.spec_version}.json", cfg)
            return cfg

    def get_execution_handoff_contract(self, project_id: str) -> Dict[str, Any]:
        with self._lock:
            session = self._load_session(project_id)
            bundle = self._get_bundle(session)
            overview = self.get_execution_overview(project_id)
            baseline = self.get_project_baseline(project_id)
            return build_handoff_contract_descriptor(session, bundle, overview, baseline, self.config, self.base_dir)

    def run_project_build_smoke(
        self,
        project_id: str,
        *,
        target_commit: Optional[str] = None,
        stage: str = "E8_RECEIPT",
        group_id: Optional[str] = None,
        force_run: bool = False,
    ) -> Dict[str, Any]:
        with self._lock:
            session = self._load_session(project_id)
            _, head, head_tree, _ = self._git_head_and_tree(project_id)
            commit_ref = target_commit or head or "HEAD"
            is_mock = self.is_mock_mode()
            target_id = group_id or (target_commit[:12] if target_commit else "HEAD")

        with self.workspace_mgr.isolated_checkout(project_id, commit_ref, prefix="smoke-") as checkout_dir:
            ok, rec, log_rel = self.workspace_mgr.run_build_and_smoke(
                session,
                target_dir=checkout_dir,
                stage=stage,
                target_id=target_id,
                attempt=1,
                is_mock_mode=is_mock,
                force_run=force_run,
                candidate_commit=commit_ref,
                candidate_tree=head_tree,
                integration_base=head,
            )

        archive_stage = stage if stage in ("E8_RECEIPT", "QA_FINAL_REPORT") else "E8_RECEIPT"
        evidence_rel = self.store.write_evidence_json(
            project_id,
            archive_stage,
            f"build_smoke_{target_id}.json",
            {
                "ok": ok,
                "record": rec.model_dump(mode="json"),
                "log_path": log_rel,
                "target_commit": commit_ref,
            },
        )
        return {
            "ok": ok,
            "record": rec.model_dump(mode="json"),
            "log_path": log_rel,
            "evidence_path": evidence_rel,
        }

    def get_project_evidence(self, project_id: str) -> Dict[str, Any]:
        with self._lock:
            session = self._load_session(project_id)
            qa_report = None
            if session.qa_final_report_ref:
                qpath = self.store.project_dir(project_id) / session.qa_final_report_ref
                if qpath.is_file():
                    qa_report = json.loads(qpath.read_text(encoding="utf-8"))
            files_map = self.store.list_evidence_files(project_id)
            return {
                "project_id": project_id,
                "spec_version": session.spec_version,
                "qa_final_report_ref": session.qa_final_report_ref,
                "qa_final_report": qa_report,
                "evidence": files_map,
                "artifacts": files_map,
            }

    # -----------------------------------------------------------------------
    # Phase A / B / C: Load, Resume & Delta Upgrade
    # -----------------------------------------------------------------------

    def load_project(
        self,
        handoff_dir: Path,
        *,
        force_new_project: bool = False,
        auxiliary_mode: Optional[str] = None,
        strict_auxiliary: Optional[bool] = None,
        engine_plugin_id: Optional[str] = None,
    ) -> Tuple[SessionState, str]:
        handoff_dir = handoff_dir.resolve()
        bundle = load_handoff_bundle(handoff_dir)
        if auxiliary_mode is None:
            if strict_auxiliary is not None:
                auxiliary_mode = "strict" if strict_auxiliary else "compat"
            else:
                auxiliary_mode = str(self.config.get("ingest", {}).get("auxiliary_files", "compat"))
        with self._lock:
            existing = self.store.load_session(bundle.manifest.project_id)
            validation = validate_handoff_bundle(
                bundle,
                auxiliary_mode=auxiliary_mode,
                existing_session=existing,
                force_new_project=force_new_project,
            )
            key = f"{bundle.manifest.project_id}@{bundle.manifest.spec_version}:{bundle.manifest.canonical_sha256}"
            self._bundles[key] = bundle

            if validation.load_mode == "NEW":
                if force_new_project and existing is not None:
                    self.store.reset_project(bundle.manifest.project_id)
                    if hasattr(self.channel, "reset_cursor"):
                        self.channel.reset_cursor(bundle.manifest.project_id)
                return self._init_new_project(bundle, validation.warnings, engine_plugin_id=engine_plugin_id), "NEW"
            if validation.load_mode == "RESUME":
                assert existing is not None
                return self._recover_existing_session(existing, bundle), "RESUME"
            assert existing is not None
            return self._upgrade_existing_session(existing, bundle, validation.warnings), "UPGRADE"

    def _init_new_project(
        self,
        bundle: HandoffBundle,
        warnings: List[str],
        *,
        engine_plugin_id: Optional[str] = None,
    ) -> SessionState:
        # 先确定 TechProfile（含引擎选型），再按该引擎生成任务图写域；
        # 否则显式选型（如 html5-web/godot4-2d）会被注册中心默认写域覆盖。
        tech_profile = propose_tech_profile(
            bundle,
            engine_plugin_id=engine_plugin_id,
            selection_source=("handoff_preferred" if engine_plugin_id else None),
        )
        # 正式 P0 运行时联调任务始终进入 L2 图/E1 计划：L2-1 要求 L2 与 L3
        # 在两种 integration_owner 下都持有同形的 INTEG-RUNTIME 任务；
        # integration_owner 只决定合流/E8 归属，不决定该任务是否存在。
        # （L3 侧 execution owner 用 runtime_task，legacy 用 build_task，ID/写域/
        # 依赖一致；见 se_contracts.integ_runtime_contract 与 tests/test_l2_runtime_integration。）
        graph = build_task_graph(bundle, engine_plugin_id=tech_profile.engine_plugin_id)
        apply_estimates(graph.tasks, self.config)
        arch_result = self._plan_and_compile_architecture(
            bundle, graph, engine_plugin_id=tech_profile.engine_plugin_id
        )
        if arch_result is not None:
            apply_estimates(graph.tasks, self.config)
        cpm = compute_cpm(graph.tasks, bundle.manifest.lead_pillars)
        se_contract, contract_warns = build_state_events_contract(bundle)
        asset_contract = build_asset_schemas_contract()
        budget_cfg = self.config.get("budget", {})

        session = SessionState(
            project_id=bundle.manifest.project_id,
            spec_version=bundle.manifest.spec_version,
            parent_version=bundle.manifest.parent_version,
            handoff_dir=str(bundle.source_dir),
            canonical_sha256=bundle.manifest.canonical_sha256,
            scope_tier=bundle.manifest.scope_tier,
            lead_pillars=list(bundle.manifest.lead_pillars),
            project_state=ProjectState.LOADED,
            tech_profile=tech_profile,
            state_events=se_contract,
            asset_schemas=asset_contract,
            tasks={t.task_id: t for t in graph.tasks},
            edges=graph.edges,
            cpm=cpm,
            budget=BudgetState(
                cost_cap=float(budget_cfg.get("project_cost_cap", 50.0)),
                calls_cap=int(budget_cfg.get("project_call_cap", 2000)),
                per_attempt_call_cap=int(budget_cfg.get("per_attempt_call_cap", 40)),
            ),
            global_constraints_hashes=dict(bundle.global_constraints_hashes),
            canon_hashes={e.canon_id: stable_json_sha256(e.model_dump()) for e in bundle.canon_registry.entries},
            adr_hashes={a.adr_id: stable_json_sha256(a.model_dump()) for a in bundle.adr_records},
            warnings=[*warnings, *contract_warns],
        )

        self.workspace_mgr.ensure_project_workspace(session)
        session.project_state = transition_project_state(session.project_state, ProjectState.AWAITING_TECH_CONFIRM)
        self.store.save_session(session)
        self._load_e1_e8_state(session, bundle)
        self._emit(
            session,
            "PROJECT_LOADED",
            payload={
                "spec_version": session.spec_version,
                "task_count": len(session.tasks),
                "total_hours": session.cpm.total_all_hours,
                "critical_path": session.cpm.main_path,
            },
        )
        if arch_result is not None:
            plan = arch_result.plan
            self._emit(
                session,
                "ARCHITECTURE_PLANNED",
                payload={
                    "source": arch_result.source,
                    "model": arch_result.meta.get("model"),
                    "module_count": len(plan.get("modules", [])),
                    "task_count": len(plan.get("tasks", [])),
                    "cross_link_count": len(plan.get("cross_links", [])),
                    "xintegr_count": len(plan.get("xintegr", [])),
                    "architecture_hash": arch_result.meta.get("plan_hash"),
                    "fallback_reason": arch_result.meta.get("fallback_reason"),
                },
            )
        return session

    def _recover_existing_session(self, session: SessionState, bundle: HandoffBundle) -> SessionState:
        self.workspace_mgr.cleanup_all_verify_worktrees(session.project_id)
        session.handoff_dir = str(bundle.source_dir)
        # 契约注册表口径修正后旧会话仍存旧派生 ID（如 IN_IN_PRESS_2）：
        # 恢复时按当前口径重建，显式 ID 原样登记，场景/生产者口径对齐。
        rebuilt, _warns = build_state_events_contract(bundle, session.state_events)
        if rebuilt.model_dump() != (session.state_events.model_dump()
                                    if session.state_events else None):
            session.state_events = rebuilt
            session.warnings.append("state_events 契约已按当前注册表口径重建（输入 ID 迁移）")
        self.store.save_session(session)
        self._emit(session, "SESSION_RECOVERED", payload={"spec_version": session.spec_version})
        return session

    def _upgrade_existing_session(
        self,
        session: SessionState,
        new_bundle: HandoffBundle,
        warnings: List[str],
    ) -> SessionState:
        try:
            check_delta_workspace(self.workspace_mgr, session)
        except IntegrationError as exc:
            raise OrchestratorError("ERR_EXEC_CONFLICT", str(exc), exc.evidence) from exc

        old_bundle = self._get_bundle(session)
        old_state = self._load_e1_e8_state(session, old_bundle)

        # A1 (v2.4 §7.2): build verified_scopes & seam closure metadata when seam contract is active.
        _delta_verified_scopes: Optional[Dict[str, str]] = None
        _delta_seam_checkpoints: Optional[List[Dict[str, Any]]] = None
        _delta_seam_clauses: Optional[List[Dict[str, Any]]] = None
        _raw_seam_contract = self._get_acceptance_contract_raw(old_state) or (
            (((old_state.get("plan") or {}).get("published_plan") or {}).get("acceptance") or {})
            .get("acceptance_basis", {})
            .get("seam_contract")
        )
        if isinstance(_raw_seam_contract, dict) and _raw_seam_contract.get("seam_clauses") is not None:
            _dispatched = old_state.get("dispatched") or {}
            _plan_groups = (old_state.get("plan") or {}).get("groups") or {}
            _v_receipts = old_state.get("verified_seam_receipts") or {}
            _seam_groups: Set[str] = set()
            for _cp_rec in _v_receipts.values():
                if isinstance(_cp_rec, dict) and _cp_rec.get("status") == "PASS":
                    for _gid in (_cp_rec.get("group_revisions") or {}).keys():
                        _seam_groups.add(str(_gid))
            _t2g: Dict[str, str] = {}
            for _gid, _entry in _plan_groups.items():
                if isinstance(_entry, dict):
                    for _tid in _entry.get("task_ids") or []:
                        _t2g[str(_tid)] = str(_gid)
            _delta_verified_scopes = {}
            for _tid, _task in (session.tasks or {}).items():
                if _task.state != TaskStatus.SUCCEEDED:
                    continue
                _gid = _t2g.get(_tid)
                _dst = str((_dispatched.get(_gid) or {}).get("status") or "") if _gid else ""
                if _gid and _gid in _seam_groups and _dst == "MILESTONE_ACTIVE":
                    _delta_verified_scopes[_tid] = "seam_verified"
                elif _dst == "MILESTONE_ACTIVE":
                    _delta_verified_scopes[_tid] = "solo_and_merged"
                else:
                    _delta_verified_scopes[_tid] = "solo_only"
            _delta_seam_checkpoints = list(_raw_seam_contract.get("seam_checkpoints") or [])
            _delta_seam_clauses = list(_raw_seam_contract.get("seam_clauses") or [])

        # Notify L3 to drain in-flight tasks for the old spec via E1_CONTROL(REVOKE_SPEC)
        self._send_execution_control(
            session.project_id,
            session.spec_version,
            action="REVOKE_SPEC",
            reason=f"Delta upgrade {session.spec_version} -> {new_bundle.manifest.spec_version}",
            decided_by="orchestrator",
            target_spec_version=session.spec_version,
        )

        report, _ = reconcile_delta_upgrade(
            session,
            old_bundle,
            new_bundle,
            config=self.config,
            store=self.store,
            workspace_mgr=self.workspace_mgr,
            aux_warnings=warnings,
            verified_scopes=_delta_verified_scopes,
            seam_checkpoints=_delta_seam_checkpoints,
            seam_clauses=_delta_seam_clauses,
        )
        for gid in list((old_state.get("dispatched") or {}).keys()):
            self._release_group_budget_reservation(session, old_state, gid)
        self.store.save_session(session)

        # Rebuild E1 plan for the new spec version
        self._load_e1_e8_state(session, new_bundle)
        self._emit(
            session,
            "DELTA_UPGRADE_APPLIED",
            payload={
                "from_version": report.from_version,
                "to_version": report.to_version,
                "tier": report.delta_tier,
                "reused_count": len(report.reused_ids),
                "dirty_count": len(report.dirty_ids),
            },
        )
        return session

    # -----------------------------------------------------------------------
    # Gates G1 ~ G4
    # -----------------------------------------------------------------------

    def _send_execution_control(
        self,
        project_id: str,
        spec_version: str,
        *,
        action: str,
        reason: str = "",
        decided_by: str = "orchestrator",
        target_spec_version: Optional[str] = None,
        target_group_ids: Optional[Iterable[str]] = None,
        target_task_ids: Optional[Iterable[str]] = None,
        budget_remaining: Optional[Dict[str, Any]] = None,
        attachment: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Send an L3 control instruction with a fixed protocol issuer.

        The envelope ``emitted_by`` is always ``"orchestrator"`` because L3
        enforces that only the orchestrator may issue control instructions.
        The human decision-maker stays auditable in ``payload.decided_by``.
        """
        payload = build_control_event_payload(
            action=action,
            reason=reason,
            target_spec_version=target_spec_version,
            target_group_ids=target_group_ids,
            target_task_ids=target_task_ids,
            budget_remaining=budget_remaining,
        )
        payload["decided_by"] = str(decided_by or "orchestrator")
        return self.channel.send_event(
            project_id,
            spec_version,
            "execution_control",
            payload,
            attachment=attachment,
            actor="orchestrator",
        )

    def apply_gate_decision(self, project_id: str, gate: str, body: Dict[str, Any]) -> SessionState:
        gate_u = gate.upper()
        raw_action = str(body.get("action") or body.get("option") or "rework")
        if (gate_u == "G4" and self.integration_owner == "execution"
                and (raw_action != "reject_tasks" or not self.is_mock_mode())):
            return self._apply_execution_g4(project_id, body)
        if gate_u == "G2" and raw_action == "rewrite_scenario":
            # Rewriting a QA acceptance scenario may call a slow authoring LLM. Author outside the
            # project lock, then re-acquire it for the state transition / E1 bookkeeping.
            return self._apply_g2_rewrite_scenario(project_id, body)
        nested_payload = body.get("payload") if isinstance(body.get("payload"), dict) else {}
        auto_dispatch = gate_u == "G1" and bool(body.get("auto_dispatch") or nested_payload.get("auto_dispatch"))
        session = self._apply_gate_decision_locked(project_id, gate, body)
        if auto_dispatch:
            # Dispatch outside the gate-decision lock so slow scenario authoring does not block
            # other requests on this project (dispatch_ready_groups acquires its own lock).
            try:
                self.dispatch_ready_groups(project_id)
                session = self._load_session(project_id)
            except Exception as exc:
                self._record_runtime_error(project_id, "g1_auto_dispatch", exc)
        return session

    def _apply_execution_g4(self, project_id, body):
        session = self._load_session(project_id)
        request = getattr(self.channel, "_request", None)
        if self.channel.mode != "http" or not callable(request):
            self._require_legacy_integration_owner("G4")
        nested = body.get("payload") if isinstance(body.get("payload"), dict) else {}
        action = str(body.get("action") or body.get("option") or "approve_release")
        actor = str(body.get("actor") or nested.get("actor") or "").strip()
        audit_id = str(body.get("audit_id") or nested.get("audit_id") or "").strip()
        if not actor or not audit_id:
            raise OrchestratorError("ERR_SCHEMA_INVALID", "G4 需要批准人和审计编号。")
        command = {"spec_version": session.spec_version, "actor": actor, "audit_id": audit_id,
                   "command_id": stable_json_sha256([session.spec_version, action, audit_id])}
        if action in {"approve_release", "sign_release"}:
            endpoint = "accept_total"
        elif action == "reject_tasks":
            endpoint = "reject_total"
            command["reason"] = str(body.get("note") or nested.get("note") or "")
            command["rejected_task_ids"] = list(body.get("task_ids") or nested.get("task_ids") or [])
            if not command["rejected_task_ids"]:
                raise OrchestratorError("ERR_SCHEMA_INVALID", "G4 退回需要指定任务。")
        else:
            raise OrchestratorError("ERR_GATE_INVALID_ACTION", f"不支持的 G4 动作: {action}")
        response = request("POST", f"/projects/{project_id}/execution/{endpoint}", command)
        result = response.get("integration_action") or {}
        if result.get("status") not in {"RELEASED", "REWORK"}:
            raise OrchestratorError("ERR_EXEC_CONFLICT", "L3 未完成 G4 操作。", result)
        self.sync_execution(project_id)
        return self._load_session(project_id)

    def _apply_gate_decision_locked(self, project_id: str, gate: str, body: Dict[str, Any]) -> SessionState:
        gate = gate.upper()
        with self._lock:
            session = self._load_session(project_id)
            bundle = self._get_bundle(session)
            actor = str(body.get("actor") or "human_director")
            note = str(body.get("note") or "")

            if gate == "G2" and body.get("action") == "approve_scenarios":
                return self._approve_scenarios(session, bundle, actor, note, body.get("manifest_sha256"))

            if gate == "G1":
                if session.project_state != ProjectState.AWAITING_TECH_CONFIRM:
                    raise OrchestratorError("ERR_GATE_INVALID_STATE", f"当前项目状态 {session.project_state.value} 不能执行 G1 确认。")
                nested_payload = body.get("payload") if isinstance(body.get("payload"), dict) else {}
                raw_tp = body.get("tech_profile") if isinstance(body.get("tech_profile"), dict) else nested_payload.get("tech_profile")
                req_plugin_id = str(
                    body.get("engine_plugin_id")
                    or (raw_tp.get("engine_plugin_id") if isinstance(raw_tp, dict) else "")
                    or ""
                ).strip()
                base_tp = session.tech_profile
                old_engine_plugin_id = str(getattr(base_tp, "engine_plugin_id", "") or "").strip() if base_tp is not None else ""
                # P1-3: 引擎缺失明确报错，不默认 web-canvas-ts/HTML。
                if base_tp is None and not req_plugin_id:
                    raise OrchestratorError(
                        "ERR_ENGINE_PLUGIN_MISSING",
                        "G1 确认缺少引擎信息：项目无 tech_profile 且请求未指定 "
                        "engine_plugin_id；请显式选择引擎插件。")
                if req_plugin_id and (base_tp is None or req_plugin_id != getattr(base_tp, "engine_plugin_id", "")):
                    base_tp = propose_tech_profile(
                        bundle,
                        engine_plugin_id=req_plugin_id,
                        engine_config=(raw_tp.get("engine_config") if isinstance(raw_tp, dict) else None),
                        selection_source="g1_explicit_request",
                    )
                if isinstance(raw_tp, dict):
                    merged = {**base_tp.model_dump(mode="json"), **raw_tp}
                    if req_plugin_id:
                        merged["engine_plugin_id"] = req_plugin_id
                        if not raw_tp.get("engine_selection_source") or raw_tp.get("engine_selection_source") in (
                            "auto_builtin_fallback",
                            "legacy_default",
                        ):
                            merged["engine_selection_source"] = "g1_explicit_request"
                            merged["engine_selection_reason"] = f"G1 显式指定引擎插件 {req_plugin_id}"
                    session.tech_profile = TechProfile.model_validate(merged)
                else:
                    session.tech_profile = base_tp
                cur_source = str(getattr(session.tech_profile, "engine_selection_source", "") or "").strip()
                if cur_source in ("", "auto_builtin_fallback", "legacy_default"):
                    confirmed_eid = str(getattr(session.tech_profile, "engine_plugin_id", "") or "").strip()
                    if not confirmed_eid:
                        raise OrchestratorError(
                            "ERR_ENGINE_PLUGIN_MISSING",
                            "G1 确认的 tech_profile 缺少 engine_plugin_id；"
                            "请显式选择引擎插件，不默认 HTML。")
                    session.tech_profile.engine_selection_source = "g1_explicit_request"
                    session.tech_profile.engine_selection_reason = (
                        f"G1 显式指定引擎插件 {req_plugin_id}"
                        if req_plugin_id
                        else f"G1 人工确认引擎插件 {confirmed_eid}"
                    )
                if not str(getattr(session.tech_profile, "engine_plugin_id", "") or "").strip():
                    raise OrchestratorError(
                        "ERR_ENGINE_PLUGIN_MISSING",
                        "G1 确认的 tech_profile 缺少 engine_plugin_id；"
                        "请显式选择引擎插件，不默认 HTML。")
                session.tech_profile.confirmed_at = utc_now_iso()
                session.tech_profile.confirmed_by = actor
                self.workspace_mgr.write_contracts_to_main(session)
                main_ws = self.workspace_mgr.main_workspace(project_id)
                for fname in ("tech_profile.yaml", "state_events.json", "asset_schemas.json"):
                    fp = main_ws / "contracts" / fname
                    if fp.is_file():
                        session.contract_sha256[fname] = compute_file_sha256(fp)
                git = self.workspace_mgr.git_for(project_id)
                commit, sync_ok = git.commit_all(
                    f"[{session.spec_version}] G1: confirm tech profile and lock contracts",
                    spec_version=session.spec_version,
                )
                if not sync_ok:
                    session.git_sync_pending = True
                if commit:
                    session.git_commits.append(commit)
                session.project_state = transition_project_state(session.project_state, ProjectState.RUNNING)
                new_engine_plugin_id = str(getattr(session.tech_profile, "engine_plugin_id", "") or "").strip()
                engine_changed = bool(old_engine_plugin_id and new_engine_plugin_id and new_engine_plugin_id != old_engine_plugin_id)
                if engine_changed:
                    refresh_task_writable_paths(session.tasks, new_engine_plugin_id)
                self._refresh_dependencies_locked(session)
                session.gate_decisions.append(
                    GateDecision(gate_id="G1", target=project_id, option="APPROVE_TECH_PROFILE", note=note, decided_by=actor, decided_at=utc_now_iso())
                )
                if engine_changed:
                    e1_path = self._e1_e8_state_path(project_id)
                    if e1_path.is_file():
                        try:
                            prior_e1 = json.loads(e1_path.read_text(encoding="utf-8"))
                        except Exception:
                            prior_e1 = {}
                        if not prior_e1.get("dispatched"):
                            e1_path.unlink(missing_ok=True)
                self._load_e1_e8_state(session, bundle)
                self.store.save_session(session)
                self._emit(
                    session,
                    "GATE_G1_CONFIRMED",
                    payload={
                        "actor": actor,
                        "project_state": "RUNNING",
                        "engine_plugin_id": session.tech_profile.engine_plugin_id,
                        "engine_selection_source": session.tech_profile.engine_selection_source,
                        "engine_selection_reason": session.tech_profile.engine_selection_reason,
                    },
                )
                return session

            if gate == "G2":
                task_id = str(body.get("task_id") or body.get("target") or "")
                raw_action = str(body.get("action") or body.get("option") or "rework")
                action_alias = {
                    "retry_with_guidance": "rework",
                    "reject": "rework",
                    "reject_dispute": "rework",
                    "reject_upstream": "rework",
                    "undo_skip": "rework",
                    "approve": "approve_spot_check",
                    "skip_with_waiver": "skip_waive",
                    "skip_and_block": "skip_block",
                }
                action = action_alias.get(raw_action, raw_action)
                task = session.tasks.get(task_id)
                if task is None:
                    raise OrchestratorError("ERR_TASK_NOT_FOUND", f"未找到任务: {task_id}")
                if action in ("rework", "retry"):
                    if task.state not in (TaskStatus.FAILED, TaskStatus.WAITING_DECISION, TaskStatus.BLOCKED, TaskStatus.SKIPPED):
                        raise OrchestratorError(
                            "ERR_GATE_INVALID_STATE",
                            f"任务 {task_id} 当前状态 {task.state.value} 不能发起返工/重试。",
                        )
                    guidance = str(body.get("guidance") or note or "G2 人工裁定返工")
                    task.guidance_notes.append(guidance)
                    task.state = TaskStatus.READY
                    task.decision_kind = None
                    task.attempts_failed = 0
                    task.attempt_epoch += 1
                    add_rework_delay(task, self.config)
                    self._send_execution_control(
                        project_id,
                        session.spec_version,
                        action="REWORK_TASK",
                        reason=guidance,
                        decided_by=actor,
                        target_task_ids=[task_id],
                    )
                elif action == "approve_spot_check":
                    if task.decision_kind != DecisionKind.SPOT_CHECK:
                        raise OrchestratorError("ERR_GATE_INVALID_STATE", f"任务 {task_id} 未处于抽检挂起状态。")
                    task.decision_kind = None
                    task.state = TaskStatus.SUCCEEDED
                elif action in ("skip_waive", "skip_block"):
                    task.state = TaskStatus.SKIPPED
                    task.skip.waiver = (action == "skip_waive")
                    task.decision_kind = None
                else:
                    raise OrchestratorError("ERR_GATE_INVALID_ACTION", f"不支持的 G2 动作: {action}")

                if action in ("rework", "retry", "rewrite_scenario"):
                    state = self._load_e1_e8_state(session, bundle)
                    changed_group = False
                    for gid, group_entry in state["plan"]["groups"].items():
                        if task_id not in (group_entry.get("task_ids") or []):
                            continue
                        rec = state["dispatched"].get(gid)
                        # L2-6: 人工 G2 retry 为该组重新授予收敛预算（保留历史与升级记录）。
                        if self._reset_rework_convergence_budget(state, group_id=gid):
                            changed_group = True
                        if rec and rec.get("status") != "MILESTONE_ACTIVE":
                            rec["status"] = "REWORK_REQUESTED"
                            rec["revoked_at"] = utc_now_iso()
                            rec.pop("pending_event", None)  # revoked: never resend persisted pending event
                            state["pending_deliveries"].pop(gid, None)
                            self._release_group_budget_reservation(session, state, gid)
                            changed_group = True
                    if session.project_state == ProjectState.BLOCKED:
                        # 人工已对受阻任务给出 G2 处置：解除项目级 BLOCKED，恢复自动编排。
                        session.project_state = transition_project_state(session.project_state, ProjectState.RUNNING)
                        changed_group = True
                    if changed_group:
                        self._save_e1_e8_state(project_id, state)

                self._refresh_dependencies_locked(session)
                self._refresh_cpm_locked(session)
                session.gate_decisions.append(
                    GateDecision(gate_id="G2", target=task_id, option=action, note=note, decided_by=actor, decided_at=utc_now_iso())
                )
                self.store.save_session(session)
                self._emit(session, "GATE_G2_DECIDED", task_id=task_id, payload={"action": action, "actor": actor})
                return session

            if gate == "G3":
                nested = body.get("payload") if isinstance(body.get("payload"), dict) else {}
                task_id = str(body.get("task_id") or body.get("target") or "")
                if task_id and task_id not in session.tasks:
                    raise OrchestratorError("ERR_TASK_NOT_FOUND", f"未找到任务: {task_id}")
                summary = str(body.get("summary") or nested.get("problem_statement") or note or "E8 独立验收发现需求缺陷")
                requested_delta = str(body.get("requested_delta") or nested.get("requested_delta") or summary)
                affected = list(body.get("affected_req_ids") or ([task_id] if task_id else []))
                raw_source = str(body.get("trigger_source") or nested.get("trigger_source") or "playtest_feedback")
                valid_sources = {
                    "playtest_feedback", "visual_first_frame", "scope_cut", "new_chapter",
                    L1_ESCALATION_TRIGGER_SOURCE,
                }
                trigger_source = raw_source if raw_source in valid_sources else "playtest_feedback"
                cr = build_and_export_change_request(
                    session,
                    self.store,
                    trigger_source=trigger_source,
                    impacted_req_ids=affected,
                    problem_statement=summary,
                    requested_delta=requested_delta,
                )
                session.gate_decisions.append(
                    GateDecision(gate_id="G3", target=task_id or project_id, option="EXPORT_CR", note=cr.request_id, decided_by=actor, decided_at=utc_now_iso())
                )
                self.store.save_session(session)
                self._emit(session, "GATE_G3_CR_EXPORTED", task_id=task_id or None, payload={"request_id": cr.request_id})
                return session

            if gate == "G4":
                if session.project_state != ProjectState.AWAITING_RELEASE:
                    raise OrchestratorError("ERR_GATE_INVALID_STATE", f"当前状态 {session.project_state.value} 不能执行 G4 封版门禁。")
                nested = body.get("payload") if isinstance(body.get("payload"), dict) else {}
                raw_action = str(body.get("action") or body.get("option") or "approve_release")
                action = "approve_release" if raw_action == "sign_release" else raw_action
                if action == "approve_release":
                    qa_task = session.tasks.get("QA-FINAL")
                    if not qa_task or qa_task.state != TaskStatus.SUCCEEDED:
                        raise OrchestratorError("ERR_GATE_NOT_READY", "QA-FINAL 尚未通过，禁止 G4 封版签字。")
                    report_ref = session.qa_final_report_ref
                    if not report_ref:
                        raise OrchestratorError("ERR_GATE_NOT_READY", "缺少 QA-FINAL 验收报告，禁止 G4 封版签字。")
                    project_root = self.store.project_dir(project_id).resolve()
                    report_path = (project_root / report_ref).resolve()
                    if not report_path.is_relative_to(project_root) or not report_path.is_file():
                        raise OrchestratorError("ERR_GATE_NOT_READY", "QA-FINAL 验收报告不存在或路径非法。")
                    qa_report = json.loads(report_path.read_text(encoding="utf-8"))
                    _, report_head, report_tree, clean = self._git_head_and_tree(project_id)
                    if not clean or not report_head:
                        raise OrchestratorError("ERR_GATE_NOT_READY", "主工程工作区不干净或无法读取 HEAD，禁止 G4 封版。")
                    if (
                        qa_report.get("passed") is not True
                        or qa_report.get("project_id") != project_id
                        or qa_report.get("spec_version") != session.spec_version
                        or qa_report.get("head_commit") != report_head
                        or qa_report.get("head_tree") != report_tree
                        or qa_task.last_commit != report_head
                    ):
                        raise OrchestratorError("ERR_GATE_NOT_READY", "QA-FINAL 验收报告未绑定当前主工程版本，请重新验收。")
                    verification_mode = qa_report.get("verification_mode")
                    release_blockers = qa_report.get("release_blockers") or []
                    if verification_mode != "real" or release_blockers:
                        raise OrchestratorError(
                            "ERR_RELEASE_REQUIRES_REAL_VERIFICATION",
                            "G4 封版必须基于真实验收报告（verification_mode=real），Mock/仿真验收禁止发布。",
                            {
                                "verification_mode": verification_mode,
                                "release_blockers": release_blockers,
                            },
                        )
                    if _qa_report_has_not_run(qa_report):
                        raise OrchestratorError("ERR_GATE_NOT_READY", "生产验收报告必须来自真实检查且不得包含 NOT_RUN。")
                    non_real = _qa_report_non_real_checks(qa_report)
                    if non_real:
                        raise OrchestratorError(
                            "ERR_GATE_NOT_READY",
                            "生产验收报告包含非真实/未通过检查，禁止封版: " + "; ".join(non_real[:4]),
                            {"issues": non_real},
                        )
                    if qa_report.get("release_eligible") is not True:
                        reasons = qa_report.get("blocking_reasons") or ["验收报告未标记为可发布（release_eligible 非 true）"]
                        raise OrchestratorError(
                            "ERR_GATE_NOT_READY",
                            "QA-FINAL 报告标记为不可发布（release_eligible=false）: " + "; ".join(str(x) for x in reasons[:4]),
                            {"blocking_reasons": reasons},
                        )
                    audit = qa_report.get("deliverable_audit")
                    if not isinstance(audit, dict) or audit.get("passed") is not True:
                        errs = (audit or {}).get("errors") if isinstance(audit, dict) else ["缺少交付物审计"]
                        raise OrchestratorError(
                            "ERR_GATE_NOT_READY",
                            "交付物真实性审计未通过，禁止封版: " + "; ".join(str(x) for x in (errs or [])[:4]),
                            {"deliverable_audit": audit},
                        )
                    engine_sel = qa_report.get("engine_selection")
                    if not isinstance(engine_sel, dict) or engine_sel.get("valid") is not True:
                        raise OrchestratorError(
                            "ERR_GATE_NOT_READY",
                            "引擎插件选型不可追溯或未显式确认，禁止封版。",
                            {"engine_selection": engine_sel},
                        )
                    state = self._load_e1_e8_state(session, bundle)
                    upstream_mock = _mock_verified_groups(state)
                    if upstream_mock:
                        raise OrchestratorError(
                            "ERR_RELEASE_REQUIRES_REAL_VERIFICATION",
                            "存在以 Mock 回执接收/生效的执行组，禁止封版: " + ", ".join(upstream_mock[:4]),
                            {"verification_mode": "mock", "mock_groups": upstream_mock},
                        )
                    unmerged = []
                    for gid, grp in state["plan"]["groups"].items():
                        if (state["dispatched"].get(gid) or {}).get("status") == "MILESTONE_ACTIVE":
                            continue
                        grp_tasks = [session.tasks[tid] for tid in grp.get("task_ids", []) if tid in session.tasks]
                        if grp_tasks and all(
                            t.state == TaskStatus.SKIPPED and t.skip.waiver is True for t in grp_tasks
                        ):
                            continue
                        unmerged.append(gid)
                    if unmerged:
                        raise OrchestratorError("ERR_GATE_NOT_READY", f"存在尚未生效的执行组，禁止 G4 封版: {unmerged}")
                    git = self.workspace_mgr.git_for(project_id)
                    tag_name = f"spec/{session.spec_version}"
                    git.tag_release(tag_name)
                    session.project_state = transition_project_state(session.project_state, ProjectState.RELEASED)
                    session.gate_decisions.append(
                        GateDecision(gate_id="G4", target=project_id, option="APPROVE_RELEASE", note=tag_name, decided_by=actor, decided_at=utc_now_iso())
                    )
                    self.store.save_session(session)
                    self._emit(session, "GATE_G4_RELEASED", payload={"tag": tag_name, "actor": actor})
                    return session

                if action == "reject_tasks":
                    rejected_ids = list(body.get("task_ids") or nested.get("task_ids") or [])
                    if not rejected_ids:
                        raise OrchestratorError("ERR_SCHEMA_INVALID", "G4 退回必须指定至少一个 task_ids。")
                    closure = self._downstream_closure(session, set(rejected_ids))
                    state = self._load_e1_e8_state(session, bundle)
                    affected_groups = [
                        gid
                        for gid, grp in state["plan"]["groups"].items()
                        if closure.intersection(grp["task_ids"])
                    ]
                    for tid in closure:
                        t = session.tasks.get(tid)
                        if t is not None:
                            t.state = TaskStatus.READY if tid in rejected_ids else TaskStatus.PENDING
                            t.decision_kind = None
                            t.attempts_failed = 0
                            t.attempt_epoch += 1
                    for gid in affected_groups:
                        rec = state["dispatched"].get(gid)
                        if rec:
                            rec["status"] = "REWORK_REQUESTED"
                            rec["revoked_at"] = utc_now_iso()
                            rec.pop("pending_event", None)  # revoked: never resend persisted pending event
                            state["pending_deliveries"].pop(gid, None)
                            self._release_group_budget_reservation(session, state, gid)
                    self._save_e1_e8_state(project_id, state)
                    session.qa_final_report_ref = None
                    session.project_state = transition_project_state(session.project_state, ProjectState.RUNNING)
                    self._send_execution_control(
                        project_id,
                        session.spec_version,
                        action="REWORK_TASK",
                        reason=note or "G4 封版审阅退回返工",
                        decided_by=actor,
                        target_group_ids=affected_groups,
                        target_task_ids=sorted(closure),
                    )
                    self._refresh_dependencies_locked(session)
                    self._refresh_cpm_locked(session)
                    session.gate_decisions.append(
                        GateDecision(gate_id="G4", target=project_id, option="REJECT_TASKS", note=note, decided_by=actor, decided_at=utc_now_iso())
                    )
                    self.store.save_session(session)
                    self._emit(
                        session,
                        "GATE_G4_REJECTED",
                        payload={"rejected_ids": rejected_ids, "affected_groups": affected_groups, "actor": actor},
                    )
                    return session
                raise OrchestratorError("ERR_GATE_INVALID_ACTION", f"不支持的 G4 动作: {action}")

            raise OrchestratorError("ERR_GATE_UNKNOWN", f"未知门禁: {gate}")

    def _apply_g2_rewrite_scenario(self, project_id: str, body: Dict[str, Any]) -> SessionState:
        """G2 ``rewrite_scenario``: author the revised QA scenario outside the project lock."""
        actor = str(body.get("actor") or "human_director")
        note = str(body.get("note") or "")
        task_id = str(body.get("task_id") or body.get("target") or "")

        # Phase 1 (locked): validate and snapshot inputs for the authoring call.
        with self._lock:
            session = self._load_session(project_id)
            bundle = self._get_bundle(session)
            state = self._load_e1_e8_state(session, bundle)
            if (self.integration_owner == "execution" and state["dispatched"]
                    and approved_scenario_files(state["plan"].get("published_plan")) is not None):
                raise OrchestratorError("ERR_ACCEPTANCE_BATCH_ACTIVE", "已派发的场景保持固定，请通过新需求版本重新批准。")
            task = session.tasks.get(task_id)
            if task is None:
                raise OrchestratorError("ERR_TASK_NOT_FOUND", f"未找到任务: {task_id}")
            if task.kind != TaskKind.SYS or not task.req_id:
                raise OrchestratorError("ERR_GATE_INVALID_STATE", "仅系统任务支持重写独立验收场景。")
            req_id = task.req_id
            sys_item = next(d for d in bundle.system_requirements.stage_deliverables if d.req_id == req_id)
            assert session.state_events is not None
            state_events = session.state_events
            qa_cfg = self.qa_registry.get_qa_spec()
            is_mock_mode = self.is_mock_mode()
            spec_version = session.spec_version
            handoff_sha256 = session.canonical_sha256

        # Phase 2 (no project/global lock): slow authoring LLM / deterministic fallback.
        force_revision_note = note or "G2 人工裁定重写验收场景"
        with self._scenario_author_lock_for(project_id), TemporaryDirectory(prefix="se-g2-scenarios-") as directory:
            sc_errors: List[str] = []
            _sc_specs, sc_rels = author_scenarios_for_sys(
                bundle,
                sys_item,
                state_events,
                Path(directory),
                spec_version=spec_version,
                is_mock_mode=is_mock_mode,
                qa_config=qa_cfg,
                force_revision_note=force_revision_note,
                error_out=sc_errors,
            )
            revised_files = {path: canonical_file_bytes(Path(directory) / path).decode("utf-8") for path in sc_rels}

        # Phase 3 (locked): apply the G2 decision against fresh state.
        with self._lock:
            session = self._load_session(project_id)
            bundle = self._get_bundle(session)
            if (session.spec_version, session.canonical_sha256) != (spec_version, handoff_sha256):
                raise OrchestratorError("ERR_ACCEPTANCE_CONTEXT_DRIFT", "场景作者化期间需求已变化。")
            state = self._load_e1_e8_state(session, bundle)
            if (self.integration_owner == "execution" and state["dispatched"]
                    and approved_scenario_files(state["plan"].get("published_plan")) is not None):
                raise OrchestratorError("ERR_ACCEPTANCE_BATCH_ACTIVE", "场景作者化期间已有正式派发授权。")
            task = session.tasks.get(task_id)
            if task is None:
                raise OrchestratorError("ERR_TASK_NOT_FOUND", f"未找到任务: {task_id}")
            if sc_errors:
                self._emit(
                    session,
                    "SCENARIO_AUTHOR_FALLBACK",
                    task_id=task_id,
                    payload={"errors": sc_errors, "fallback": "deterministic_revision"},
                )
            root = self.workspace_mgr.main_workspace(project_id)
            for path, content in revised_files.items():
                target = root / path
                target.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_text(target, content)
            task.scenario_paths = sc_rels
            task.decision_kind = None
            task.state = TaskStatus.READY
            git = self.workspace_mgr.git_for(project_id)
            c, _ = git.commit_all(
                f"[{session.spec_version}] G2 rewrite scenarios for {task.req_id}", spec_version=session.spec_version
            )
            if c:
                session.git_commits.append(c)
            changed_group = False
            for gid, group_entry in state["plan"]["groups"].items():
                if task_id not in (group_entry.get("task_ids") or []):
                    continue
                rec = state["dispatched"].get(gid)
                if rec and rec.get("status") != "MILESTONE_ACTIVE":
                    rec["status"] = "REWORK_REQUESTED"
                    rec["revoked_at"] = utc_now_iso()
                    rec.pop("pending_event", None)  # revoked: never resend persisted pending event
                    state["pending_deliveries"].pop(gid, None)
                    self._release_group_budget_reservation(session, state, gid)
                    changed_group = True
            if changed_group:
                self._save_e1_e8_state(project_id, state)
            self._refresh_dependencies_locked(session)
            self._refresh_cpm_locked(session)
            session.gate_decisions.append(
                GateDecision(
                    gate_id="G2",
                    target=task_id,
                    option="rewrite_scenario",
                    note=note,
                    decided_by=actor,
                    decided_at=utc_now_iso(),
                )
            )
            self.store.save_session(session)
            self._emit(session, "GATE_G2_DECIDED", task_id=task_id, payload={"action": "rewrite_scenario", "actor": actor})
            return session

    # -----------------------------------------------------------------------
    # Pure Control Plane: E1 Dispatch -> Sync -> E8 Receive -> Milestone Activate -> QA-FINAL
    # -----------------------------------------------------------------------

    def _max_attempts(self) -> int:
        policy = self.config.get("policy") if isinstance(self.config, dict) else {}
        try:
            return max(1, int((policy or {}).get("max_attempts", 3)))
        except (TypeError, ValueError):
            return 3

    def _pilot_gate_mode(self) -> str:
        """Operator switch for the vertical-slice expansion gate (R-02).

        The gate is ON by default (``"auto"``) for architecture plans that carry a
        ``pilot_profile``. Only an explicit configuration value ``off``
        (``dag_architect.pilot_gate=off``; legacy alias ``architecture.pilot_gate``)
        disables it; LLM/plan output can never turn the gate off.
        """
        cfg = self.config if isinstance(self.config, dict) else {}
        raw: Any = None
        for key in ("dag_architect", "architecture"):
            block = cfg.get(key)
            if isinstance(block, dict) and block.get("pilot_gate") is not None:
                raw = block.get("pilot_gate")
                break
        if raw is None:
            return "auto"
        val = str(getattr(raw, "value", raw)).strip().lower()
        return "off" if val in ("off", "false", "0", "disabled", "none") else "auto"

    def _acceptance_governance_config(self) -> Dict[str, Any]:
        """Read ``acceptance_governance`` config (defaults to legacy v2 when absent)."""
        cfg = self.config if isinstance(self.config, dict) else {}
        block = cfg.get("acceptance_governance")
        if not isinstance(block, dict):
            return {
                "new_project_basis_version": "acceptance-basis/v2",
                "executable_xinteg_enabled": False,
                "max_seam_rework_attempts": 2,
                "auto_reopen_high_confidence_only": False,
            }
        return {
            "new_project_basis_version": str(block.get("new_project_basis_version") or "acceptance-basis/v2"),
            "executable_xinteg_enabled": bool(block.get("executable_xinteg_enabled", False)),
            "max_seam_rework_attempts": max(1, int(block.get("max_seam_rework_attempts", 2))),
            "auto_reopen_high_confidence_only": bool(block.get("auto_reopen_high_confidence_only", False)),
        }

    def prepare_seam_scenarios_for_project(
        self,
        project_id: str,
        *,
        checkpoint_id: str = "XINTEG-REPLAY-01",
    ) -> Dict[str, Any]:
        """Author ``seam_scenario/v1`` files for ``system_interaction_matrix`` clauses (A1)."""
        from se_contracts.check_registry import get_registered_numeric_probes
        from se_contracts.scenario_runner import author_seam_scenarios_for_matrix

        with self._lock:
            session = self._load_session(project_id)
            bundle = self._get_bundle(session)
            state = self._load_e1_e8_state(session, bundle)
            contract = self._load_acceptance_contract(state)
            plan_groups = (state.get("plan") or {}).get("groups") or {}
            arch = self._get_architecture(project_id, session.spec_version)
            if contract is None:
                contract = compile_acceptance_contract(
                    session,
                    bundle,
                    plan_groups,
                    architecture=arch,
                    registered_numeric_probes=get_registered_numeric_probes(),
                )
            workdir = self.workspace_mgr.main_workspace(project_id)
            qa_cfg = self.qa_registry.get_qa_spec()
            state_events = session.state_events
            is_mock = self.is_mock_mode()
            contract_rev = contract.contract_revision
        # Author LLM seam scenarios outside self._lock to avoid blocking the engine.
        with self._scenario_author_lock_for(project_id):
            active = author_seam_scenarios_for_matrix(
                workdir,
                bundle,
                contract,
                state_events,
                checkpoint_id=checkpoint_id,
                qa_config=qa_cfg,
                is_mock_mode=is_mock,
            )
        with self._lock:
            session = self._load_session(project_id)
            bundle = self._get_bundle(session)
            state = self._load_e1_e8_state(session, bundle)
            plan_groups = (state.get("plan") or {}).get("groups") or {}
            arch = self._get_architecture(project_id, session.spec_version)
            latest_contract = self._load_acceptance_contract(state) or contract
            if active:
                latest_contract = compile_acceptance_contract(
                    session,
                    bundle,
                    plan_groups,
                    architecture=arch,
                    registered_numeric_probes=get_registered_numeric_probes(),
                    active_seam_scenarios=active,
                    contract_revision=max(latest_contract.contract_revision, contract_rev),
                )
            state["acceptance_contract"] = latest_contract.model_dump(mode="json")
            self._save_e1_e8_state(project_id, state)
            return {
                "project_id": project_id,
                "active_seam_scenarios": active,
                "contract_revision": latest_contract.contract_revision,
            }

    @staticmethod
    def _effective_basis_schema_version(state: Dict[str, Any]) -> str:
        published = ((state.get("plan") or {}).get("published_plan")) or {}
        basis = (published.get("acceptance") or {}).get("acceptance_basis") or {}
        if isinstance(basis, dict) and basis.get("schema_version"):
            return str(basis["schema_version"])
        return str(state.get("basis_schema_version") or "acceptance-basis/v2")

    @staticmethod
    def _build_criteria_fidelity_summary(e1_state: Dict[str, Any]) -> Dict[str, Any]:
        """Summarize the single authoritative ``criteria_change_requests`` ledger."""
        auth_reqs = e1_state.get("criteria_change_requests")
        auth_values = [v for v in auth_reqs.values() if isinstance(v, dict)] if isinstance(auth_reqs, dict) else []
        pending_requests = sum(
            1 for v in auth_values if str(v.get("status") or "") in ("AWAITING_DECISION", "APPROVED_PENDING_SCENARIO_G2")
        )
        approved_requests = sum(1 for v in auth_values if str(v.get("status") or "") == "APPROVED")
        auto_approved_requests = sum(
            1
            for v in auth_values
            if str(v.get("status") or "") == "APPROVED"
            and (
                str(v.get("approval_mode") or "").lower() == "auto"
                or bool(v.get("auto_approver"))
                or str((v.get("decision") or {}).get("approval_mode") or "").lower() == "auto"
                or bool((v.get("decision") or {}).get("auto_approver"))
            )
        )
        withdrawn_requests = sum(1 for v in auth_values if str(v.get("status") or "") == "WITHDRAWN")
        rejected_requests = sum(1 for v in auth_values if str(v.get("status") or "") == "REJECTED")
        resolved_requests = sum(1 for v in auth_values if str(v.get("status") or "") == "RESOLVED")
        published = ((e1_state.get("plan") or {}).get("published_plan") or {})
        pub_contract = ((published.get("acceptance") or {}).get("acceptance_basis") or {}).get("acceptance_contract")
        raw_change_log = pub_contract.get("change_log") if isinstance(pub_contract, dict) else None
        change_log_count = len(raw_change_log) if isinstance(raw_change_log, (list, dict)) else 0
        return {
            "total_requests": len(auth_values),
            "pending_requests": pending_requests,
            "approved_requests": approved_requests,
            "auto_approved_requests": auto_approved_requests,
            "withdrawn_requests": withdrawn_requests,
            "rejected_requests": rejected_requests,
            "resolved_requests": resolved_requests,
            "change_log_count": change_log_count,
        }

    def get_acceptance_contract(self, project_id: str) -> Dict[str, Any]:
        """Read-only acceptance contract & seam governance summary."""
        with self._lock:
            session = self._load_session(project_id)
            bundle = self._get_bundle(session)
            state = self._load_e1_e8_state(session, bundle)
            published = (state.get("plan") or {}).get("published_plan") or {}
            basis = (published.get("acceptance") or {}).get("acceptance_basis") or {}
            task_contract = basis.get("acceptance_contract") or state.get("acceptance_contract")
            seam_contract = self._get_acceptance_contract_raw(state) or basis.get("seam_contract")
            return {
                "project_id": project_id,
                "spec_version": session.spec_version,
                "basis_schema_version": self._effective_basis_schema_version(state),
                "acceptance_contract": task_contract or seam_contract,
                "seam_contract": seam_contract,
                "g2_reapproval_required": bool(state.get("g2_reapproval_required", False)),
                "fidelity_summary": self._build_criteria_fidelity_summary(state),
            }

    def get_seam_receipts(self, project_id: str) -> Dict[str, Any]:
        """Read-only seam receipts + ``FaultLocalizer`` diagnoses for failed checkpoints (A2)."""
        from .fault_localizer import diagnose_failure

        with self._lock:
            session = self._load_session(project_id)
            bundle = self._get_bundle(session)
            state = self._load_e1_e8_state(session, bundle)
            gov_cfg = self._acceptance_governance_config()
            verified = dict(state.get("verified_seam_receipts") or {})
            latest = dict(state.get("latest_seam_receipts") or {})
            merged_receipts: Dict[str, Dict[str, Any]] = {}
            for cp_id, rec in verified.items():
                if isinstance(rec, dict):
                    merged_receipts[cp_id] = dict(rec)
            for cp_id, rec in latest.items():
                if isinstance(rec, dict):
                    merged_receipts[cp_id] = dict(rec)
            diagnoses: Dict[str, Dict[str, Any]] = {}
            for cp_id, rec in merged_receipts.items():
                if str(rec.get("status") or "").upper() in ("FAILED", "FAIL"):
                    diagnoses[cp_id] = diagnose_failure(
                        scope_id=cp_id,
                        session=session,
                        bundle=bundle,
                        e1_state=state,
                        seam_receipt=rec,
                        auto_reopen_high_confidence_only=bool(gov_cfg.get("auto_reopen_high_confidence_only", False)),
                    )
            return {
                "project_id": project_id,
                "spec_version": session.spec_version,
                "basis_schema_version": self._effective_basis_schema_version(state),
                "receipts": merged_receipts,
                "verified_seam_receipts": verified,
                "diagnoses": diagnoses,
            }

    def export_change_request_v2(self, project_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Manual ``change_request/v2`` export carrying proven capabilities & failure evidence (A0b/A2)."""
        from .change_request import build_and_export_change_request_v2

        with self._lock:
            session = self._load_session(project_id)
            bundle = self._get_bundle(session)
            state = self._load_e1_e8_state(session, bundle)
            receipts = list((state.get("latest_seam_receipts") or {}).values())
            for cp_id, vrec in (state.get("verified_seam_receipts") or {}).items():
                if not any(isinstance(r, dict) and r.get("checkpoint_id") == cp_id for r in receipts):
                    receipts.append(vrec)
            cr = build_and_export_change_request_v2(
                session,
                self.store,
                impacted_req_ids=list(payload.get("impacted_req_ids") or payload.get("affected_req_ids") or []),
                problem_statement=str(payload.get("problem_statement") or payload.get("summary") or "验证升级变更请求"),
                requested_delta=str(payload.get("requested_delta") or payload.get("summary") or "请基于能力边界做最小修订"),
                trigger_source=str(payload.get("trigger_source") or "verification_escalation"),
                e1_state=state,
                seam_receipts=receipts,
                escalation_context=payload.get("escalation_context"),
                unachievable_or_conflicting=payload.get("unachievable_or_conflicting"),
                capability_boundary=payload.get("capability_boundary"),
                l2_adjustment_history=payload.get("l2_adjustment_history"),
                recommended_l1_options=payload.get("recommended_l1_options"),
            )
            self.store.save_session(session)
            return {"change_request": cr.model_dump(mode="json")}

    def get_criteria_change_governance_summary(self, project_id: str) -> Dict[str, Any]:
        """Single authoritative CCR fidelity summary & published contract change_log."""
        with self._lock:
            session = self._load_session(project_id)
            bundle = self._get_bundle(session)
            state = self._load_e1_e8_state(session, bundle)
            published = (state.get("plan") or {}).get("published_plan") or {}
            pub_contract = ((published.get("acceptance") or {}).get("acceptance_basis") or {}).get("acceptance_contract")
            raw_log = pub_contract.get("change_log") if isinstance(pub_contract, dict) else None
            change_log = list(raw_log) if isinstance(raw_log, list) else (list(raw_log.values()) if isinstance(raw_log, dict) else [])
            revision = None
            if isinstance(pub_contract, dict):
                revision = pub_contract.get("revision") if pub_contract.get("revision") is not None else pub_contract.get("contract_revision")
            if revision is None:
                compiled = self._get_acceptance_contract_raw(state)
                if isinstance(compiled, dict):
                    revision = compiled.get("contract_revision")
            return {
                "fidelity_summary": self._build_criteria_fidelity_summary(state),
                "change_log": change_log,
                "acceptance_contract_revision": revision,
            }

    @staticmethod
    def _get_acceptance_contract_raw(state: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Single read entrypoint; falls back to legacy ``seam_acceptance_contract`` key on old state."""
        raw = state.get("acceptance_contract") or state.get("seam_acceptance_contract")
        return raw if isinstance(raw, dict) else None

    @staticmethod
    def _load_acceptance_contract(state: Dict[str, Any]) -> Optional[AcceptanceContractV1]:
        raw = OrchestratorEngine._get_acceptance_contract_raw(state)
        if not isinstance(raw, dict):
            return None
        try:
            return AcceptanceContractV1.model_validate(raw)
        except Exception:
            return None

    def _audit_and_project_seam_receipts_locked(
        self,
        session: SessionState,
        state: Dict[str, Any],
        seam_receipts: List[Dict[str, Any]],
        *,
        head_tree_sha256: str,
        expected_group_revisions: Optional[Dict[str, int]] = None,
        require_real: bool = True,
    ) -> Dict[str, Any]:
        """Inner locked implementation of L2 Layer 1 + Layer 2 seam receipt audit."""
        published = (state.get("plan") or {}).get("published_plan") or {}
        acceptance = published.get("acceptance") or {}
        basis = acceptance.get("acceptance_basis") or {}
        basis_sha = str(acceptance.get("acceptance_basis_sha256") or "")
        trusted = list(basis.get("trusted_seam_runner_digests") or [])
        checkpoints = {
            str(cp.get("checkpoint_id")): cp
            for cp in (published.get("seam_checkpoints") or basis.get("seam_checkpoints") or [])
            if isinstance(cp, dict) and cp.get("checkpoint_id")
        }
        seam_clauses = list((((basis.get("seam_contract") or basis.get("acceptance_contract")) or {}).get("seam_clauses")) or [])
        approved_files = ((basis.get("scenario_approval") or {}).get("files")) or {}
        approved_scenario_digests: Dict[str, str] = {}
        if isinstance(approved_files, dict):
            for _rel, _meta in approved_files.items():
                if isinstance(_meta, dict) and _meta.get("sha256"):
                    _norm = str(_rel or "").replace("\\", "/").lstrip("./")
                    approved_scenario_digests[_norm] = str(_meta["sha256"])
        accepted: List[str] = []
        rejected: List[Dict[str, Any]] = []
        for raw in seam_receipts or []:
            if not isinstance(raw, dict):
                continue
            cp_id = str(raw.get("checkpoint_id") or "")
            if cp_id:
                state.setdefault("latest_seam_receipts", {})[cp_id] = dict(raw)
            cp = checkpoints.get(cp_id)
            if cp is None:
                rejected.append({"checkpoint_id": cp_id, "code": "ERR_SEAM_RECEIPT_INCOMPLETE",
                                 "errors": [f"未知接缝检查点：{cp_id}"]})
                continue
            ok, err_code, errs = audit_seam_receipt(
                raw,
                checkpoint=cp,
                seam_clauses=seam_clauses,
                trusted_seam_runner_digests=trusted,
                expected_head_tree=head_tree_sha256,
                expected_basis_sha256=basis_sha,
                expected_group_revisions=expected_group_revisions,
                approved_scenario_digests=approved_scenario_digests or None,
                require_real=require_real,
            )
            if not ok:
                rejected.append({"checkpoint_id": cp_id, "code": err_code, "errors": errs})
                self._emit(session, "SEAM_RECEIPT_REJECTED", payload={
                    "checkpoint_id": cp_id, "code": err_code, "errors": errs,
                })
                continue
            accepted.append(cp_id)
            state.setdefault("verified_seam_receipts", {})[cp_id] = {
                "receipt_id": raw.get("receipt_id"),
                "head_tree_sha256": head_tree_sha256,
                "runner_env_digest": raw.get("runner_env_digest"),
                "seam_runner_code_digest": raw.get("seam_runner_code_digest"),
                "group_revisions": dict(raw.get("group_revisions") or {}),
                "status": SeamReceiptStatus.PASS.value,
                "verified_at": raw.get("verified_at"),
            }
            task = session.tasks.get(cp_id)
            if task is not None:
                task.state = TaskStatus.SUCCEEDED
                task.last_commit = str(raw.get("head_commit") or task.last_commit or "")
            self._emit(session, "XINTEG_VERIFIED", task_id=cp_id, payload={
                "node_id": cp_id,
                "receipt_id": raw.get("receipt_id"),
                "head_tree_sha256": head_tree_sha256,
                "seam_runner_code_digest": raw.get("seam_runner_code_digest"),
                "verification_mode": "seam_receipt_audited",
                "verified_by": "orchestrator_audit",
            })
        return {"accepted": accepted, "rejected": rejected}

    def audit_and_project_seam_receipts(
        self,
        project_id: str,
        seam_receipts: List[Dict[str, Any]],
        *,
        head_tree_sha256: str,
        expected_group_revisions: Optional[Dict[str, int]] = None,
        require_real: bool = True,
    ) -> Dict[str, Any]:
        """L2 Layer 1 + Layer 2 audit of L3-reported seam receipts and XINTEG projection."""
        with self._lock:
            session = self._load_session(project_id)
            state = self._load_e1_e8_state(session)
            result = self._audit_and_project_seam_receipts_locked(
                session,
                state,
                seam_receipts,
                head_tree_sha256=head_tree_sha256,
                expected_group_revisions=expected_group_revisions,
                require_real=require_real,
            )
            self._save_e1_e8_state(project_id, state)
            self.store.save_session(session)
            return result


    def _pilot_gate_snapshot(
        self,
        session: SessionState,
        state: Dict[str, Any],
        architecture: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Evaluate the expansion gate for a loaded E1/E8 state (read-only)."""
        plan = state.get("plan") if isinstance(state, dict) else {}
        plan = plan if isinstance(plan, dict) else {}
        plan_groups = plan.get("groups") if isinstance(plan.get("groups"), dict) else {}
        pilot = plan.get("pilot") if isinstance(plan.get("pilot"), dict) else None
        profile = architecture.get("pilot_profile") if isinstance(architecture, dict) else None
        tasks = getattr(session, "tasks", {}) or {}
        task_states: Dict[str, str] = {}
        task_decisions: Dict[str, Optional[str]] = {}
        task_hours: Dict[str, float] = {}
        task_attempts: Dict[str, int] = {}
        task_waived: Dict[str, bool] = {}
        for tid, task in tasks.items():
            key = str(tid)
            task_states[key] = str(getattr(getattr(task, "state", None), "value", getattr(task, "state", "")) or "PENDING")
            dk = getattr(task, "decision_kind", None)
            if dk is not None:
                task_decisions[key] = str(getattr(dk, "value", dk))
            try:
                task_hours[key] = float(getattr(task, "estimate_hours", 0.0) or 0.0)
            except (TypeError, ValueError):
                task_hours[key] = 0.0
            try:
                task_attempts[key] = int(getattr(task, "attempts_failed", 0) or 0)
            except (TypeError, ValueError):
                task_attempts[key] = 0
            skip = getattr(task, "skip", None)
            task_waived[key] = bool(getattr(skip, "waiver", False))
        # 已核验的生效回执可覆盖回填重交付的 WAITING_VERIFY 投影；保留
        # 明确的任务失败或待裁决状态。
        for gid, entry in plan_groups.items():
            dispatch = (state.get("dispatched") or {}).get(gid) or {}
            if dispatch.get("status") == "MILESTONE_ACTIVE" and dispatch.get("receipt"):
                for tid in (entry or {}).get("task_ids") or []:
                    if task_states.get(tid) == "WAITING_VERIFY":
                        task_states[tid] = "SUCCEEDED"
        group_kinds = {
            str(gid): str((entry or {}).get("group_kind") or "production")
            for gid, entry in plan_groups.items()
            if isinstance(entry, dict)
        }
        expansion = pilot.get("expansion_group_ids") if isinstance(pilot, dict) else None
        return evaluate_pilot_gate(
            profile if isinstance(profile, dict) else None,
            pilot,
            all_group_ids=[str(g) for g in plan_groups],
            group_kinds=group_kinds,
            dispatched=state.get("dispatched") if isinstance(state.get("dispatched"), dict) else {},
            task_states=task_states,
            task_decisions=task_decisions,
            task_hours=task_hours,
            task_attempts=task_attempts,
            task_waived=task_waived,
            expansion_group_ids=expansion if isinstance(expansion, list) and expansion else None,
        )

    def get_pilot_gate(self, project_id: str) -> Dict[str, Any]:
        """Read-only expansion-gate snapshot for a project (API / tests / UI)."""
        with self._lock:
            session = self._load_session(project_id)
            bundle = self._get_bundle(session)
            state = self._load_e1_e8_state(session, bundle)
            architecture = self._get_architecture(project_id, session.spec_version)
            return self._pilot_gate_snapshot(session, state, architecture)

    def _task_satisfied(self, task: Optional[TaskRecord]) -> bool:
        if task is None:
            return False
        return task.state == TaskStatus.SUCCEEDED or (
            task.state == TaskStatus.SKIPPED and task.skip.waiver is True
        )

    def _budget_usage_exhausted(self, budget: BudgetState) -> Tuple[bool, str]:
        if budget.cost_cap > 0 and budget.cost_used >= budget.cost_cap:
            return True, f"项目费用已达上限 ({budget.cost_used:.4f} / {budget.cost_cap:.4f})"
        if budget.calls_cap > 0 and budget.calls_used >= budget.calls_cap:
            return True, f"模型调用次数已达上限 ({budget.calls_used} / {budget.calls_cap})"
        return False, ""

    def _release_group_budget_reservation(
        self, session: SessionState, state: Dict[str, Any], group_id: str
    ) -> None:
        rec = (state.get("dispatched") or {}).get(group_id) or {}
        reserved = rec.get("budget_reserved") or {}
        if not reserved or reserved.get("settled"):
            return
        self.guard.settle_dispatch(
            session.budget,
            reserved_calls=int(reserved.get("calls", 0) or 0),
            reserved_cost=float(reserved.get("cost", 0.0) or 0.0),
        )
        reserved["settled"] = True

    def dispatch_ready_groups(self, project_id: str, *, group_id: Optional[str] = None) -> Dict[str, Any]:
        """Lock QA acceptance scenarios for SYS tasks, then issue E1_DISPATCH authorizations to L3.

        Direct Python callers keep the synchronous contract (all ready groups dispatched before
        returning). Scenario authoring is the only phase that may run outside ``self._lock``:
        missing scenarios surface through an internal sentinel, are authored under a per-project
        authoring mutex, then the locked pass is re-entered so the dispatch decision is always
        recomputed against fresh session/state.
        """
        authored: Dict[str, Dict[str, Any]] = {}
        while True:
            try:
                result = self._dispatch_ready_groups_locked(project_id, group_id=group_id, authored=authored)
                failures = [res["failure"] for res in authored.values() if "failure" in res]
                if failures:
                    result["scenario_authoring_errors"] = failures
                    for failure in failures:
                        result.setdefault("dispatch_blockers", {}).setdefault(
                            failure["group_id"], {"stage": "scenario_authoring"}
                        ).setdefault("failures", []).append(failure)
                return result
            except _ScenarioAuthoringRequired as need:
                self._author_scenarios_for_dispatch(need, authored)

    def _scenario_author_lock_for(self, project_id: str) -> threading.Lock:
        with self._scenario_author_locks_guard:
            lock = self._scenario_author_locks.get(project_id)
            if lock is None:
                lock = threading.Lock()
                self._scenario_author_locks[project_id] = lock
            return lock

    def _scenario_approval_files(self, session, bundle, groups):
        root = self.workspace_mgr.main_workspace(session.project_id)
        reqs = {d.req_id: d for d in bundle.system_requirements.stage_deliverables}
        files = {}
        with TemporaryDirectory(prefix="se-approve-scenarios-") as directory:
            staging = Path(directory)
            for tid in sorted({tid for entry in groups.values() for tid in entry["task_ids"]}):
                task = session.tasks[tid]
                if task.kind != TaskKind.SYS or not task.req_id:
                    continue
                rel = f"{get_scenario_dir(task.req_id)}index.yaml"
                target = staging / rel
                try:
                    content = canonical_file_bytes(root / rel)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(content)
                    inspection = inspect_scenario_bundle(
                        staging, reqs[task.req_id], session.state_events, spec_version=session.spec_version)
                except (FileNotFoundError, UnicodeError) as exc:
                    raise OrchestratorError("ERR_ACCEPTANCE_SCENARIO_MISSING", f"{tid} 缺少有效场景。") from exc
                if not inspection["fresh"] or not inspection["scenarios"]:
                    raise OrchestratorError("ERR_ACCEPTANCE_SCENARIO_MISSING", f"{tid} 缺少有效场景。")
                files[rel] = {"content": content.decode("utf-8"), "sha256": compute_file_sha256(target)}
        # A0b-1: include required non-deferred seam_scenario/v1 files in G2 approval manifest.
        e1_path = self._e1_e8_state_path(session.project_id)
        if e1_path.is_file():
            try:
                e1_data = json.loads(e1_path.read_text(encoding="utf-8"))
                contract_raw = (
                    self._get_acceptance_contract_raw(e1_data)
                    or (
                        (((e1_data.get("plan") or {}).get("published_plan") or {}).get("acceptance") or {})
                        .get("acceptance_basis", {})
                        .get("seam_contract")
                    )
                )
            except Exception:
                contract_raw = None
            if isinstance(contract_raw, dict):
                for sc in contract_raw.get("seam_clauses") or []:
                    if (
                        not isinstance(sc, dict)
                        or sc.get("seam_tier") != "replay_scenario"
                        or sc.get("required", True) is False
                        or sc.get("deferred_reason")
                    ):
                        continue
                    for raw_rel in sc.get("scenario_paths") or []:
                        rel = str(raw_rel or "").replace("\\", "/").lstrip("./")
                        if not rel or rel in files:
                            continue
                        try:
                            content = canonical_file_bytes(root / rel)
                            load_seam_scenarios_from_paths(
                                root, [rel], checkpoint_id=str(sc.get("checkpoint_id") or "") or None
                            )
                        except Exception as exc:
                            raise OrchestratorError(
                                "ERR_ACCEPTANCE_SCENARIO_MISSING",
                                f"接缝条款 {sc.get('seam_id')} 缺少有效接缝场景 {rel}：{exc}",
                            ) from exc
                        files[rel] = {
                            "content": content.decode("utf-8"),
                            "sha256": compute_file_sha256(root / rel),
                        }
        return files

    def _approve_scenarios(self, session, bundle, actor, note, manifest_sha256):
        state = self._load_e1_e8_state(session, bundle)
        plan = state["plan"]
        files = self._scenario_approval_files(session, bundle, plan["groups"])
        if manifest_sha256 != stable_json_sha256(files):
            raise OrchestratorError("ERR_ACCEPTANCE_SCENARIO_DRIFT", "审批摘要与当前场景不一致。")
        old_plan = plan.get("published_plan") or {}
        existing = approved_scenario_files(old_plan)
        # 接缝摘要、检查点和可信运行器同源恢复，已冻结但丢字段的计划也须重发。
        basis = old_plan.get("acceptance", {}).get("acceptance_basis", {})
        seam = basis.get("seam_contract")
        checkpoints = basis.get("seam_checkpoints")
        digests = basis.get("trusted_seam_runner_digests")
        compiled = self._load_acceptance_contract(state)
        restore_seams = not (seam and checkpoints and digests) and bool(
            compiled or seam or checkpoints or digests or old_plan.get("seam_checkpoints")
            or self._acceptance_governance_config().get("new_project_basis_version")
            == GOVERNED_BASIS_SCHEMA_VERSION)
        check_config = build_project_check_config(session, bundle, self.config, self.base_dir)
        evidence = published_acceptance_evidence(plan.get("published_plan")) or {}
        pending_scenario = [
            (rid, entry) for rid, entry in (state.get("criteria_change_requests") or {}).items()
            if isinstance(entry, dict)
            and entry.get("status") == "APPROVED_PENDING_SCENARIO_G2"]
        if (existing == files and evidence.get("check_config_sha256") == check_config["config_sha256"]
                and evidence.get("handoff_sha256") == session.canonical_sha256
                and not pending_scenario and not restore_seams
                and (not seam or old_plan.get("seam_checkpoints") == checkpoints)):
            return session
        # 旧批次迁移：计划从未冻结（existing 为 None）但已有派发时，允许
        # 一次性批准当前场景并记录 supersedes 链；已冻结计划变更场景仍须
        # 新需求版本（批次内判据不可漂移）。旧组回执靠 audit_backfill 按
        # 冻结场景复验重建，不静默沿用旧绑定。
        # 场景内容不变（existing==files）时也允许重冻结：检查配置口径
        # 修正后 basis 须更新，场景判据本身未漂移，supersedes 链续记。
        # 冻结场景引用当前契约外输入（旧注册表派生 ID bug）时判据客观无效，
        # 允许纠正迁移：新场景须经著写校验，旧组靠 audit_backfill 复验。
        # P1-4: 通用结构判据（契约外引用/事件模式不完整），游戏专属的
        # “事件须由特定 mode 触发”规则经项目配置注入，引擎不写死标识符。
        _migration_cfg = self.config.get("scenario_migration") if isinstance(self.config, dict) else None
        _event_mode_requirements = (
            _migration_cfg.get("event_mode_requirements")
            if isinstance(_migration_cfg, dict) else None
        )
        _existing_invalid = False
        if existing:
            _se = session.state_events
            for _f in existing.values():
                _scenarios = (yaml.safe_load(_f["content"]) or {}).get("scenarios", [])
                if frozen_scenario_invalid(
                    _scenarios,
                    contract_inputs={i.id for i in _se.inputs} if _se else set(),
                    contract_events={e.id for e in _se.events} if _se else set(),
                    contract_states={st.id for st in _se.states} if _se else set(),
                    event_mode_requirements=_event_mode_requirements,
                ):
                    _existing_invalid = True
                    break
        _pending_allowed_paths: Set[str] = set()
        if pending_scenario and isinstance(existing, dict):
            for _rid, _entry in pending_scenario:
                _req = _entry.get("request") if isinstance(_entry.get("request"), dict) else {}
                _tid = str(_req.get("task_id") or "")
                _task = session.tasks.get(_tid)
                if _task is not None and _task.req_id:
                    _pending_allowed_paths.add(f"{get_scenario_dir(_task.req_id)}index.yaml")
            for _rel in set(existing) | set(files):
                if _rel in _pending_allowed_paths:
                    continue
                if existing.get(_rel) != files.get(_rel):
                    from se_contracts.write_scope import is_seam_scenario_path
                    if not is_seam_scenario_path(_rel):
                        raise OrchestratorError(
                            "ERR_ACCEPTANCE_BATCH_ACTIVE",
                            f"待冻结 CCR 仅允许修改相关场景文件，拒绝无关变更：{_rel}",
                        )
        migrating = bool(state["dispatched"]) and (
            existing is None or existing == files or _existing_invalid or bool(pending_scenario))
        if state["dispatched"] and not migrating:
            raise OrchestratorError(
                "ERR_ACCEPTANCE_BATCH_ACTIVE", "已有派发授权，请通过新需求版本重新批准并验收。")
        plan["revision_seq"] += 1
        approval = {"version": plan["revision_seq"], "approved_by": actor, "approved_at": utc_now_iso(),
                    "manifest_sha256": manifest_sha256, "files": files}
        if migrating:
            approval["supersedes_plan_sha256"] = old_plan.get("plan_sha256")
            approval["migrated_dispatched_groups"] = sorted(state["dispatched"])
        seam_args = {}
        if restore_seams:
            if compiled is None:
                from se_contracts.check_registry import get_registered_numeric_probes

                compiled = compile_acceptance_contract(
                    session, bundle, plan["groups"],
                    architecture=self._get_architecture(session.project_id, session.spec_version),
                    registered_numeric_probes=get_registered_numeric_probes(),
                )
                state["acceptance_contract"] = compiled.model_dump(mode="json")
            if seam and seam.get("contract_sha256") != compiled.contract_sha256():
                raise OrchestratorError("ERR_ACCEPTANCE_CONTRACT_DRIFT", "无法按原接缝契约恢复检查点和运行器摘要。")
            seam = compiled.summary()
            checkpoints = compiled.seam_checkpoints
            digests = compiled.trusted_seam_runner_digests
        elif (
            compiled is not None
            and isinstance(seam, dict)
            and compiled.contract_revision > int(seam.get("contract_revision") or 0)
        ):
            seam = compiled.summary()
            checkpoints = compiled.seam_checkpoints
            digests = compiled.trusted_seam_runner_digests
        if seam:
            seam_args = dict(acceptance_contract=seam, seam_checkpoints=checkpoints,
                             trusted_seam_runner_digests=digests)
        old_contract = basis.get("acceptance_contract")
        compile_intent = not migrating or bool(old_contract)
        migration = None
        if compile_intent and old_contract:
            migration = {
                "actor": actor, "signature": manifest_sha256,
                "reason": "G2 场景冻结迁移重发布：保留验收契约变更链并追加 MIGRATION_REPUBLISH",
                "at": approval["approved_at"],
            }
        plan["published_plan"] = publish_plan(
            session, {**plan, "task_edges": l3_task_edges(plan["task_edges"])}, bundle=bundle,
            check_config=check_config,
            scenario_approval=approval,
            compile_intent=compile_intent,
            envelope_policy=(self.config.get("envelope_policy") or {}).get(session.project_id),
            previous_contract=old_contract if compile_intent else None,
            migration=migration, **seam_args)
        published_now = plan["published_plan"]
        _basis_final = ((published_now.get("acceptance") or {}).get("acceptance_basis")) or {}
        if isinstance(_basis_final, dict) and _basis_final.get("schema_version"):
            state["basis_schema_version"] = str(_basis_final["schema_version"])
        state["g2_reapproval_required"] = False
        for rid, entry in pending_scenario:
            adj = entry.get("adjudication") or {}
            decision_record = {
                **(entry.get("decision") or {}),
                "effective_via": "g2_scenario_refreeze",
                "g2_manifest_sha256": manifest_sha256,
                "plan_sha256_after": published_now["plan_sha256"],
                "acceptance_basis_sha256_after":
                    published_now["acceptance"]["acceptance_basis_sha256"],
                "refrozen_at": approval["approved_at"],
            }
            entry.update(
                status="APPROVED", decision=decision_record,
                approval_mode="human_adjudication",
                requires_scenario_refreeze=False,
                effective_via="g2_scenario_refreeze",
                plan_sha256_after=published_now["plan_sha256"],
                acceptance_basis_sha256_after=
                    published_now["acceptance"]["acceptance_basis_sha256"],
                g2_manifest_sha256=manifest_sha256)
            state.setdefault("scenario_refreeze_decisions", {})[rid] = deepcopy(
                decision_record)
            request = entry.get("request") if isinstance(entry.get("request"), dict) else {}
            gid = entry.get("group_id")
            grant = (state.get("dispatched") or {}).get(gid)
            if grant is not None:
                grant.update(status="REWORK_REQUESTED",
                             rework_task_ids=[request.get("task_id")],
                             criteria_change_id=rid)
                grant.pop("pending_event", None)
                state.setdefault("pending_deliveries", {}).pop(gid, None)
                self._release_group_budget_reservation(session, state, gid)
            _req_tid = request.get("task_id")
            if _req_tid and _req_tid in session.tasks:
                _rt = session.tasks[_req_tid]
                if _rt.state in (TaskStatus.RUNNING, TaskStatus.WAITING_VERIFY, TaskStatus.SUCCEEDED):
                    _rt.state = TaskStatus.FAILED
            self._emit(session, "CRITERIA_CHANGE_ADJUDICATED", payload={
                "request_id": rid, "decision": "APPROVE",
                "effective_via": "g2_scenario_refreeze",
                "actor": adj.get("actor") or decision_record.get("actor"),
                "plan_sha256": published_now["plan_sha256"],
            })
            self._send_execution_control(
                session.project_id, session.spec_version,
                action="APPROVE_CRITERIA_CHANGE",
                decided_by=adj.get("actor") or "human_director",
                reason=adj.get("reason") or "G2 场景重新冻结后生效",
                attachment={"criteria_change_decision": decision_record})
        state["pending_scenario_adjudications"] = {
            rid: rec for rid, rec in (state.get("pending_scenario_adjudications") or {}).items()
            if rid not in {e[0] for e in pending_scenario}}
        self._save_e1_e8_state(session.project_id, state)
        session.gate_decisions.append(GateDecision(
            gate_id="G2", target=session.project_id, option="approve_scenarios",
            note=note, decided_by=actor, decided_at=approval["approved_at"]))
        self.store.save_session(session)
        self._emit(session, "ACCEPTANCE_SCENARIOS_APPROVED", payload={
            "manifest_sha256": manifest_sha256, "plan_version": plan["revision_seq"], "actor": actor})
        if migrating:
            # L3 已接单旧计划：同步迁移指令，L3 校验 supersedes 链后采用
            # 新 published_plan（组/任务边不变），否则新派单与合流全被拒。
            self._send_execution_control(
                session.project_id, session.spec_version,
                action="ADOPT_PLAN_MIGRATION",
                reason="旧批次场景冻结迁移：批准当前场景，组与任务边不变",
                decided_by=actor,
                attachment={"published_plan": plan["published_plan"]})
        return session

    def _author_scenarios_for_dispatch(
        self, need: "_ScenarioAuthoringRequired", authored: Dict[str, Dict[str, Any]]
    ) -> None:
        """Author missing QA scenarios WITHOUT holding the project lock.

        Only the per-project authoring mutex is held, which serializes concurrent scenario
        authors for the same project without blocking unrelated reads/health requests. The
        project lock is re-acquired briefly to re-check current files and to persist results.
        """
        project_id = need.project_id
        with self._scenario_author_lock_for(project_id):
            with self._lock:
                still_missing: List[Dict[str, Any]] = []
                for item in need.items:
                    if item["task_id"] in authored:
                        continue
                    # Another author (or a previous pass of this call) already wrote these scenarios.
                    # L2-3: only a bundle whose meta spec_version matches the current
                    # session is fresh; stale scenarios still need re-authoring.
                    inspection = inspect_scenario_bundle(
                        need.workspace,
                        item["sys_item"],
                        need.state_events,
                        spec_version=need.spec_version,
                    )
                    if inspection["fresh"] and inspection["scenarios"]:
                        continue
                    still_missing.append(item)
                if not still_missing:
                    return
            results: List[Dict[str, Any]] = []
            author_exc: Optional[BaseException] = None
            try:
                for item in still_missing:
                    sc_errors: List[str] = []
                    try:
                        sc_specs, sc_rels = author_scenarios_for_sys(
                            need.bundle,
                            item["sys_item"],
                            need.state_events,
                            need.workspace,
                            spec_version=need.spec_version,
                            is_mock_mode=need.is_mock_mode,
                            qa_config=need.qa_cfg,
                            error_out=sc_errors,
                        )
                    except Exception as exc:
                        tid = item["task_id"]
                        failure = {
                            "group_id": item["group_id"],
                            "task_id": tid,
                            "req_id": item["req_id"],
                            "spec_version": need.spec_version,
                            "code": exc.code if isinstance(exc, OrchestratorError) else type(exc).__name__,
                            "message": exc.message if isinstance(exc, OrchestratorError) else str(exc),
                            "errors": sc_errors,
                        }
                        authored[tid] = {"failure": failure}
                        with self._lock:
                            self._emit(self._load_session(project_id), "SCENARIO_AUTHOR_FAILED",
                                       task_id=tid, payload=failure)
                        continue
                    results.append(
                        {
                            "task_id": item["task_id"],
                            "specs": sc_specs,
                            "rels": sc_rels,
                            "errors": sc_errors,
                            "reason": str(item.get("reason") or ""),
                        }
                    )
            except BaseException as exc:  # persist completed work, then propagate as before
                author_exc = exc
            finally:
                if results:
                    with self._lock:
                        session = self._load_session(project_id)
                        for res in results:
                            tid = res["task_id"]
                            task = session.tasks.get(tid)
                            if task is not None:
                                task.scenario_paths = res["rels"]
                            if res["errors"]:
                                self._emit(
                                    session,
                                    "SCENARIO_AUTHOR_FALLBACK",
                                    task_id=tid,
                                    payload={"errors": res["errors"], "fallback": "deterministic"},
                                )
                            self._emit(
                                session,
                                "SCENARIO_AUTHORED",
                                task_id=tid,
                                payload={
                                    "paths": res["rels"],
                                    "count": len(res["specs"]),
                                    "refresh_reason": res.get("reason") or "",
                                },
                            )
                            authored[tid] = res
                        self.store.save_session(session)
                        git = self.workspace_mgr.git_for(project_id)
                        c_sc, ok_sc = git.commit_all(
                            f"[{session.spec_version}] scenarios: lock independent QA scenarios before E1",
                            spec_version=session.spec_version,
                        )
                        if not ok_sc:
                            session.git_sync_pending = True
                        if c_sc:
                            session.git_commits.append(c_sc)
                        self.store.save_session(session)
            if author_exc is not None:
                raise author_exc

    def _dispatch_ready_groups_locked(
        self, project_id: str, *, group_id: Optional[str], authored: Dict[str, Dict[str, Any]]
    ) -> Dict[str, Any]:
        with self._lock:
            session = self._load_session(project_id)
            if session.project_state != ProjectState.RUNNING:
                raise OrchestratorError("ERR_PROJECT_NOT_RUNNING", f"项目处于 {session.project_state.value}，无法派发 E1。")
            bundle = self._get_bundle(session)
            state = self._load_e1_e8_state(session, bundle)
            # 第 8 项：已落盘的待发事件（发送后回包丢失/进程中断）必须能重送，
            # 不受新派单预算守卫拦截——其预算预留已在首次发送前持久化。
            pending_gids = {
                gid
                for gid, rec in state["dispatched"].items()
                if rec.get("status") == "DISPATCH_PENDING"
                and isinstance(rec.get("pending_event"), dict)
                and gid in state["plan"]["groups"]
                and (not group_id or gid == group_id)
            }
            ok_budget, budget_reason = self.guard.can_dispatch(session.budget)
            budget_blocked = not ok_budget
            if budget_blocked and not pending_gids:
                exhausted, exhaustion_reason = self._budget_usage_exhausted(session.budget)
                if exhausted:
                    session.project_state = transition_project_state(session.project_state, ProjectState.PAUSED)
                    self._send_execution_control(
                        project_id,
                        session.spec_version,
                        action="PAUSE",
                        reason=exhaustion_reason,
                        decided_by="orchestrator",
                    )
                    self.store.save_session(session)
                    self._emit(session, "BUDGET_EXHAUSTED", payload={"reason": exhaustion_reason})
                    return {"dispatched_groups": [], "paused": True, "reason": exhaustion_reason}
                # 剩余预算已被在途组预留，暂停新派单但不要把项目误判为预算耗尽。
                return {"dispatched_groups": [], "paused": False, "reason": budget_reason}

            if state.get("paused_by_control"):
                return {"dispatched_groups": [], "paused": True}

            self._refresh_dependencies_locked(session)
            if self._activate_xintegr_locked(session, e1_state=state):
                self._refresh_dependencies_locked(session)
                self.store.save_session(session)
            plan_groups = state["plan"]["groups"]
            architecture = self._get_architecture(project_id, session.spec_version)
            desc_state = self._descoping_state(project_id, session.spec_version) if architecture is not None else None
            active_groups = {
                gid for gid, rec in state["dispatched"].items() if rec.get("status") == "MILESTONE_ACTIVE"
            }
            # R-02 vertical slice gate: until the pilot slice passes its exit criteria,
            # expansion groups MUST NOT receive new dispatch authorization through
            # this normal entry. Already-emitted pending events are re-sent below
            # (authorization already exists) so work in flight is never stranded.
            pilot_gate = self._pilot_gate_snapshot(session, state, architecture)
            pilot_blocked_gids: set = set()
            if pilot_gate is not None and not pilot_gate.get("allowed"):
                pilot_blocked_gids = {str(g) for g in (pilot_gate.get("blocked_groups") or [])}

            blockers: Dict[str, Any] = {}
            candidates: List[Dict[str, Any]] = []
            for gid, entry in sorted(plan_groups.items()):
                if group_id and gid != group_id:
                    continue
                if gid in pending_gids:
                    # 待发重送：授权已发出（或可能已发出），任务状态已是 RUNNING，
                    # 不再走就绪/尝试次数检查，原样重送落盘的待发事件。
                    candidates.append(entry)
                    continue
                # Failed tasks block their entire group for this invocation only.
                if any("failure" in authored.get(tid, {}) for tid in entry["task_ids"]):
                    continue
                if gid in pilot_blocked_gids:
                    blockers[gid] = {"stage": "pilot", "reason": pilot_gate.get("reason")}
                    # 扩面组在切片通过前不获得授权（不是隐藏：返回明确状态/停因）。
                    continue
                if budget_blocked:
                    blockers[gid] = {"stage": "budget", "reason": budget_reason}
                    continue
                cur = state["dispatched"].get(gid)
                if cur and cur.get("status") not in ("TECH_REJECTED", "REWORK_REQUESTED"):
                    continue
                rework_ids = set(cur.get("rework_task_ids") or []) if cur else set()
                if group_is_ready(session, entry, active_groups, rework_ids=rework_ids or None,
                                  replaces_inflight=bool(cur and cur.get("criteria_change_id"))):
                    max_attempts = self._max_attempts()
                    if any(
                        (session.tasks.get(tid) is not None)
                        and session.tasks[tid].attempts_failed >= max_attempts
                        for tid in (rework_ids or entry["task_ids"])
                    ):
                        blockers[gid] = {"stage": "attempts", "limit": max_attempts,
                                         "attempts": {t: session.tasks[t].attempts_failed for t in entry["task_ids"]}}
                        continue
                    candidates.append(entry)
                else:
                    blockers[gid] = {
                        "stage": "readiness",
                        "missing_active_groups": sorted(set(entry.get("depends_on", [])) - active_groups),
                        "task_states": {t: session.tasks[t].state.value if t in session.tasks else "MISSING"
                                        for t in entry["task_ids"]},
                    }

            # 正式未冻结批次（新批次或旧批次迁移）即使暂无就绪候选，也要
            # 先著写场景并返回批准提案，否则批准入口永远等不到（联调组
            # 就绪时才暴露，届时合流已被冻结门拦死）。
            _formal_unfrozen = (self.integration_owner == "execution"
                                and not self.is_mock_mode()
                                and approved_scenario_files(
                                    state["plan"].get("published_plan")) is None)
            if not candidates and not _formal_unfrozen:
                result: Dict[str, Any] = {"dispatched_groups": []}
                if blockers:
                    result["dispatch_blockers"] = blockers
                if pilot_gate is not None and not pilot_gate.get("allowed"):
                    result.update(
                        {
                            "status": pilot_gate.get("status"),
                            "reason": pilot_gate.get("reason"),
                            "blocked_groups": sorted(pilot_blocked_gids),
                            "pilot_gate": pilot_gate,
                        }
                    )
                return result

            # v6: CPM-aware dispatch order (lowest slack first) when the architecture plan is active.
            if architecture is not None:
                def _group_priority(entry: Dict[str, Any]) -> Any:
                    keys = [
                        dispatch_priority_key(session.tasks[tid], session.lead_pillars)
                        for tid in entry["task_ids"]
                        if tid in session.tasks
                    ]
                    return (min(keys) if keys else (1e9, 9, 99, entry["group_id"]), entry["group_id"])

                candidates.sort(key=_group_priority)

            # Lock-independent QA scenarios must exist on main for SYS tasks in candidates before
            # dispatching E1. Detection happens here under the lock; actual authoring (possibly a
            # slow LLM call) happens outside it via the _ScenarioAuthoringRequired sentinel.
            qa_cfg = self.qa_registry.get_qa_spec()
            scenario_map: Dict[str, List[Dict[str, Any]]] = {}
            missing_authoring: List[Dict[str, Any]] = []
            formal = self.integration_owner == "execution" and not self.is_mock_mode()
            published = state["plan"].get("published_plan")
            frozen = approved_scenario_files(published) if formal else None
            if frozen is not None:
                require_frozen_context(published, session, bundle)
                local_check_config = build_project_check_config(session, bundle, self.config, self.base_dir)
                basis = published_acceptance_evidence(published)
                if local_check_config["config_sha256"] != basis["check_config_sha256"]:
                    raise OrchestratorError("ERR_ACCEPTANCE_CHECK_DRIFT", "检查配置已变更，请重新批准验收版本。")
            author_groups = plan_groups.values() if formal and frozen is None else candidates
            for entry in author_groups:
                if entry["group_id"] in pending_gids:
                    continue  # 待发事件内容已锁定，重送不重新著场景
                for tid in entry["task_ids"]:
                    task = session.tasks[tid]
                    if task.kind == TaskKind.SYS and task.req_id:
                        if frozen is not None:
                            rel = f"{get_scenario_dir(task.req_id)}index.yaml"
                            scenario_map[tid] = yaml.safe_load(frozen[rel]["content"])["scenarios"]
                            continue
                        main_root = self.workspace_mgr.main_workspace(project_id)
                        sys_item = next(
                            d for d in bundle.system_requirements.stage_deliverables if d.req_id == task.req_id
                        )
                        assert session.state_events is not None
                        # L2-3: a scenario bundle written for an older --spec-version is
                        # stale and must be re-authored (coverage-grounded) before E1.
                        inspection = inspect_scenario_bundle(
                            main_root,
                            sys_item,
                            session.state_events,
                            spec_version=session.spec_version,
                        )
                        existing_sc = inspection["scenarios"] if inspection["fresh"] else []
                        if existing_sc:
                            scenario_map[tid] = [s.model_dump(mode="json") for s in existing_sc]
                        elif tid in authored and "specs" in authored[tid]:
                            # Already authored earlier in this call but nothing landed on disk:
                            # reuse the returned specs instead of invoking the LLM again.
                            task.scenario_paths = authored[tid]["rels"]
                            scenario_map[tid] = [s.model_dump(mode="json") for s in authored[tid]["specs"]]
                        elif tid not in authored:
                            missing_authoring.append(
                                {
                                    "group_id": entry["group_id"],
                                    "task_id": tid,
                                    "req_id": task.req_id,
                                    "sys_item": sys_item,
                                    "reason": inspection["reason"],
                                }
                            )
            if missing_authoring:
                assert session.state_events is not None
                raise _ScenarioAuthoringRequired(
                    project_id=project_id,
                    workspace=self.workspace_mgr.main_workspace(project_id),
                    bundle=bundle,
                    state_events=session.state_events,
                    qa_cfg=qa_cfg,
                    is_mock_mode=self.is_mock_mode(),
                    spec_version=session.spec_version,
                    items=missing_authoring,
                )

            if formal and frozen is None:
                if any("failure" in result for result in authored.values()):
                    return {"dispatched_groups": [], "paused": False, "scenario_approval_required": True}
                files = self._scenario_approval_files(session, bundle, plan_groups)
                return {"dispatched_groups": [], "paused": False, "scenario_approval_required": True,
                        "manifest_sha256": stable_json_sha256(files),
                        "scenario_files": {path: file["sha256"] for path, file in files.items()},
                        "dispatch_blockers": blockers}

            _, head_commit, _, _ = self._git_head_and_tree(project_id)
            dispatched_ids: List[str] = []
            budget_limited = budget_blocked
            budget_limit_reason = budget_reason if budget_blocked else ""

            dispatch_errors = []

            def send_pending(record):
                pending = record["pending_event"]
                try:
                    self.channel.send_event(
                        project_id, session.spec_version, "group_dispatched",
                        pending["payload"], attachment=pending.get("attachment") or {},
                        event_id=pending["event_id"], emitted_at=pending.get("emitted_at"),
                    )
                except Exception as exc:
                    error = self.guard.redact_obj({
                        "group_id": record["group_id"], "event_id": pending["event_id"],
                        "authorization_id": record["authorization_id"], "at": utc_now_iso(),
                        "code": getattr(exc, "code", type(exc).__name__),
                        "message": str(exc)[:1000], "retryable": True,
                        "http_status": exc.details.get("http_status") if isinstance(exc, OrchestratorError) else None,
                    })
                    record["last_dispatch_error"] = error
                    dispatch_errors.append(error)
                    self._save_e1_e8_state(project_id, state)
                    self._emit(session, "E1_GROUP_DISPATCH_FAILED", payload=error)
                    return False
                record.pop("last_dispatch_error", None)
                return True

            for idx, entry in enumerate(candidates):
                if entry["group_id"] in pending_gids:
                    # 重送落盘的待发事件：复用事件 ID 与授权 ID，不重复预留预算。
                    # 执行层已接单时按 event_id/授权判重，未接单时正常建单。
                    gid = entry["group_id"]
                    rec = state["dispatched"][gid]
                    # v6.3 selective rework: a resent rework dispatch must not
                    # flip already-approved siblings back to RUNNING.
                    resent_rework_ids = set(rec.get("rework_task_ids") or [])
                    for tid in entry["task_ids"]:
                        if resent_rework_ids and tid not in resent_rework_ids:
                            continue
                        if tid in session.tasks:
                            session.tasks[tid].state = TaskStatus.RUNNING
                    if not send_pending(rec):
                        continue
                    rec["status"] = "DISPATCHED"
                    rec.pop("pending_event", None)
                    rec["resent_at"] = utc_now_iso()
                    dispatched_ids.append(gid)
                    self._emit(
                        session,
                        "E1_GROUP_DISPATCHED",
                        payload={"group_id": gid, "group_kind": entry.get("group_kind"), "task_ids": entry["task_ids"], "authorization_id": rec.get("authorization_id"), "resent": True},
                    )
                    self._save_e1_e8_state(project_id, state)
                    self.store.save_session(session)
                    continue
                candidates_left = max(1, len(candidates) - idx)
                if session.budget.calls_cap > 0:
                    calls_left = session.budget.calls_cap - session.budget.calls_used - session.budget.calls_reserved
                else:
                    calls_left = 2000
                if session.budget.cost_cap > 0:
                    cost_left = round(
                        session.budget.cost_cap - session.budget.cost_used - session.budget.cost_reserved, 6
                    )
                else:
                    cost_left = 50.0
                if calls_left <= 0 or cost_left <= 0:
                    budget_limited = True
                    budget_limit_reason = "项目剩余预算已被在途任务预留"
                    break
                slice_calls = max(1, int(calls_left) // candidates_left)
                slice_cost = round(float(cost_left) / candidates_left, 6)
                ok_reserve, reserve_reason = self.guard.reserve_dispatch(
                    session.budget, est_calls=slice_calls, est_cost=slice_cost
                )
                if not ok_reserve:
                    budget_limited = True
                    budget_limit_reason = reserve_reason
                    break
                gid = entry["group_id"]
                auth_id = str(uuid4())
                task_contexts: Dict[str, Any] = {}
                write_scopes: Dict[str, List[str]] = {}
                prev_rec = state["dispatched"].get(entry["group_id"]) or {}
                rework_ids = set(prev_rec.get("rework_task_ids") or [])
                prev_l2_reports = _l2_reports_from_receipt(prev_rec.get("receipt"))
                if not prev_l2_reports:
                    prev_l2_reports = prev_rec.get("previous_l2_reports")
                for tid in entry["task_ids"]:
                    task = session.tasks[tid]
                    policy = (entry.get("item_policies") or {}).get(tid) or {}
                    scope = list(policy.get("write_scope") or task.writable_paths)
                    write_scopes[tid] = scope
                    active_seam_contract = self._load_acceptance_contract(state)
                    seam_constraints = build_seam_constraints_for_task(
                        active_seam_contract, tid, group_id=gid
                    )
                    ctx = pack_task_context(session, bundle, task, scenario_payloads=scenario_map.get(tid, []),
                                            published_plan=state["plan"].get("published_plan"),
                                            seam_constraints_readonly=seam_constraints or None)
                    ctx["writable_paths"] = scope
                    task_contexts[tid] = ctx
                    # v6.3: only the failed subset is re-produced; already-approved
                    # items remain WAITING_VERIFY and keep their artifacts in L3.
                    if not rework_ids or tid in rework_ids:
                        task.state = TaskStatus.RUNNING

                budget_slice = {
                    "calls_cap": slice_calls,
                    "cost_cap": slice_cost,
                    "per_attempt_call_cap": session.budget.per_attempt_call_cap,
                }
                manifest_payload = {
                    "authorization_id": auth_id,
                    "revision_seq": state["plan"]["revision_seq"],
                    "groups": [entry],
                }
                e1_payload = {
                    "group_id": gid,
                    "group_kind": entry.get("group_kind", "production"),
                    "authorization_id": auth_id,
                    "revision_seq": state["plan"]["revision_seq"],
                    "manifest": manifest_payload,
                    "budget_slice": budget_slice,
                    "reuse_groups": entry.get("reuse_groups", []),
                }
                arch_directive = quality_directives = None
                if architecture is not None and desc_state is not None:
                    arch_directive = build_architecture_directive(architecture, entry["task_ids"])
                    quality_directives = descoping_mod.quality_directives(
                        architecture, desc_state, task_ids=list(entry["task_ids"])
                    )
                    e1_payload["architecture_directive"] = arch_directive
                    e1_payload["quality_directives"] = quality_directives
                if architecture is not None or self._delegation_config()["mode"] == "delegated":
                    e1_payload["delivery_directive"] = build_delivery_directive(
                        group_id=gid,
                        group_kind=str(entry.get("group_kind", "production")),
                        task_ids=list(entry["task_ids"]),
                        spec_version=session.spec_version,
                        spec_commit=str(head_commit or ""),
                        architecture_directive=arch_directive,
                        quality_directives=quality_directives,
                        config=self.config,
                    )
                    e1_payload["capabilities"] = ["delivery-directive/v1"]
                    if arch_directive is not None:
                        e1_payload["capabilities"][:0] = ["arch-directive/v1", "quality-directives/v1"]
                if rework_ids:
                    prev_evidence = (
                        ((prev_rec.get("receipt") or {}).get("failure") or {}).get("evidence") or {}
                        if isinstance(prev_rec.get("receipt"), dict)
                        else {}
                    )
                    e1_payload["rework_directive"] = {
                        "task_ids": sorted(rework_ids),
                        "failed_task_ids": sorted(rework_ids),
                        "l2_feedback": (
                            prev_rec.get("rework_feedback")
                            or prev_evidence.get("l2_feedback")
                            or {}
                        ),
                    }
                    if (prev_rec.get("rework") or {}).get("release_rework_id"):
                        e1_payload["rework_directive"].update(
                            release_rework_id=prev_rec["rework"]["release_rework_id"],
                            previous_authorization_id=prev_rec["authorization_id"],
                            rework_generation=prev_rec["rework"]["rework_generation"],
                        )
                    if prev_rec.get("criteria_change_id"):
                        e1_payload["rework_directive"]["criteria_change_id"] = prev_rec["criteria_change_id"]
                tech_commit = None if entry.get("group_kind") == "bootstrap" else (
                    session.tasks["TECH-001"].last_commit if "TECH-001" in session.tasks and session.tasks["TECH-001"].last_commit else head_commit
                )
                ext_tasks: Dict[str, Any] = {}
                for ext_id in entry.get("external_tasks") or []:
                    et = session.tasks.get(ext_id)
                    if et and et.last_commit:
                        ext_tasks[ext_id] = {
                            "commit": et.last_commit,
                            "artifacts": [a.model_dump(mode="json") for a in et.artifacts],
                        }
                attachment = {
                    "handoff_dir": session.handoff_dir,
                    "engine_plugin_id": (
                        session.tech_profile.engine_plugin_id if session.tech_profile is not None else None
                    ),
                    "engine_selection_source": (
                        session.tech_profile.engine_selection_source if session.tech_profile is not None else None
                    ),
                    "baseline": stable_json_sha256(
                        {
                            "canonical_sha256": session.canonical_sha256,
                            "contracts": session.contract_sha256,
                            "tech_base": tech_commit,
                        }
                    ),
                    "head_commit": head_commit,
                    "tech_commit": tech_commit,
                    "external_tasks": ext_tasks,
                    "write_scopes": write_scopes,
                    "task_contexts": task_contexts,
                }
                if state["plan"].get("published_plan"):
                    attachment["published_plan"] = state["plan"]["published_plan"]
                elif state["plan"].get("architecture_hash"):
                    production = {
                        group_id: {"gdd_ref": group["gdd_ref"], "task_ids": group["task_ids"]}
                        for group_id, group in state["plan"]["groups"].items()
                        if group["group_kind"] == "production"
                    }
                    attachment["grouping_projection"] = {
                        "groups": production,
                        "task_edges": {
                            tid: state["plan"]["task_edges"][tid]
                            for group in production.values() for tid in group["task_ids"]
                        },
                    }
                # 第 8 项：按任务组先持久化待发事件（含事件 ID、授权 ID、
                # 整封 payload/attachment 与预算预留），再发送。回包丢失或
                # 后续组出错时，磁盘上已有记录，重送复用同一事件/授权，
                # 执行层判重而非拒绝新授权；逐组落盘，不再批量保存。
                event_id = str(uuid4())
                emitted_at = utc_now_iso()
                record = {
                    "group_id": gid,
                    "group_kind": entry.get("group_kind", "production"),
                    "gdd_ref": entry.get("gdd_ref"),
                    "architecture_module_id": entry.get("architecture_module_id"),
                    "authorization_id": auth_id,
                    "event_id": event_id,
                    "revision_seq": state["plan"]["revision_seq"],
                    **({"acceptance_binding": {
                        "plan_sha256": attachment["published_plan"]["plan_sha256"],
                        "acceptance_basis_sha256":
                            attachment["published_plan"]["acceptance"]["acceptance_basis_sha256"],
                    }} if (attachment.get("published_plan", {}).get("acceptance", {}).get(
                        "acceptance_basis", {}).get("acceptance_contract")) else {}),
                    "status": "DISPATCH_PENDING",
                    "dispatched_at": emitted_at,
                    "budget_slice": budget_slice,
                    "budget_reserved": {
                        "calls": slice_calls,
                        "cost": slice_cost,
                        "settled": False,
                    },
                    "baseline": attachment["baseline"],
                    "task_ids": list(entry["task_ids"]),
                    **({"rework_task_ids": sorted(rework_ids)} if rework_ids else {}),
                    **(
                        {"previous_l2_reports": prev_l2_reports}
                        if isinstance(prev_l2_reports, dict) and prev_l2_reports
                        else {}
                    ),
                    "pending_event": {
                        "event_id": event_id,
                        "emitted_at": emitted_at,
                        "payload": e1_payload,
                        "attachment": attachment,
                    },
                }
                state["dispatched"][gid] = record
                self._save_e1_e8_state(project_id, state)
                self.store.save_session(session)
                # 发送异常时无法区分「未送达」与「已接单但回包丢失」：
                # 保留 DISPATCH_PENDING 与预算预留，下次派发原样重送，
                # 不释放预留、不换新授权。
                if not send_pending(record):
                    continue
                record["status"] = "DISPATCHED"
                record.pop("pending_event", None)
                dispatched_ids.append(gid)
                self._emit(
                    session,
                    "E1_GROUP_DISPATCHED",
                    payload={"group_id": gid, "group_kind": entry.get("group_kind"), "task_ids": entry["task_ids"], "authorization_id": auth_id},
                )
                self._save_e1_e8_state(project_id, state)
                self.store.save_session(session)

            self._save_e1_e8_state(project_id, state)
            self.store.save_session(session)
            result: Dict[str, Any] = {"dispatched_groups": dispatched_ids}
            if blockers:
                result["dispatch_blockers"] = blockers
            if dispatch_errors:
                result["dispatch_errors"] = dispatch_errors
            if budget_limited:
                result.update({"budget_limited": True, "budget_reason": budget_limit_reason, "reason": budget_limit_reason})
            if pilot_gate is not None and not pilot_gate.get("allowed"):
                result["status"] = pilot_gate.get("status")
                result["reason"] = pilot_gate.get("reason")
                result["blocked_groups"] = sorted(pilot_blocked_gids)
                result["pilot_gate"] = pilot_gate
            return result

    def _reject_incoming_message(
        self,
        project_id: str,
        spec_version: str,
        msg_or_id: Any,
        reason: str,
    ) -> bool:
        """Persistently quarantine a protocol-valid but business-invalid L3 message."""
        event = msg_or_id.get("event") if isinstance(msg_or_id, dict) else None
        event_id = (
            (event.get("event_id") if isinstance(event, dict) else None)
            or (msg_or_id.get("event_id") if isinstance(msg_or_id, dict) else None)
            or (msg_or_id if isinstance(msg_or_id, str) else None)
        )
        if not event_id:
            return False
        reject = getattr(self.channel, "reject_incoming", None)
        if callable(reject):
            try:
                reject(project_id, spec_version, msg_or_id, reason)
                return True
            except Exception as exc:
                logger.warning(
                    "reject_incoming failed [project=%s event=%s]: %s",
                    project_id,
                    event_id,
                    exc,
                )
        request_fn = getattr(self.channel, "_request", None)
        mark_fn = getattr(self.channel, "_mark_acked", None)
        if callable(request_fn):
            try:
                request_fn(
                    "POST",
                    f"/projects/{project_id}/execution/protocol/reject",
                    {"event_id": event_id, "reason": reason[:500]},
                )
                if callable(mark_fn):
                    sequence = msg_or_id.get("sequence") if isinstance(msg_or_id, dict) else None
                    mark_fn(project_id, spec_version, event_id, sequence if type(sequence) is int else None)
                return True
            except Exception as exc:
                logger.warning(
                    "protocol/reject RPC failed [project=%s event=%s]: %s",
                    project_id,
                    event_id,
                    exc,
                )
        # Fail-closed: never fall back to ack_incoming when rejection fails,
        # otherwise a business-invalid L3 message would be silently dropped.
        logger.warning(
            "Unable to quarantine rejected L3 message [project=%s event=%s]; leaving un-acked",
            project_id,
            event_id,
        )
        return False

    def sync_execution(self, project_id: str) -> Dict[str, Any]:
        """Poll E8/E12, then auto-redispatch groups bounced by reject_total (P1-2).

        Redispatch runs outside the sync lock: dispatch may author scenarios
        (slow LLM call) and must not hold ``self._lock`` across it. A group
        that cannot redispatch yet (project not RUNNING, budget, readiness)
        is recorded in ``rework_redispatched`` instead of failing the sync;
        its REWORK_REQUESTED state stays for the next dispatch pass.
        """
        result = self._sync_execution_locked(project_id)
        rework_groups = [str(g) for g in (result.get("rework_groups") or [])]
        for gid in (result.get("recovery_redispatch_groups") or []):
            if gid not in rework_groups:
                rework_groups.append(gid)
        if rework_groups:
            redispatched: Dict[str, Any] = {}
            for gid in rework_groups:
                try:
                    outcome = self.dispatch_ready_groups(project_id, group_id=gid)
                    redispatched[gid] = {
                        "dispatched_groups": outcome.get("dispatched_groups") or [],
                        "dispatch_blockers": outcome.get("dispatch_blockers") or {},
                        "dispatch_errors": outcome.get("dispatch_errors") or [],
                    }
                except OrchestratorError as exc:
                    redispatched[gid] = {"error": exc.code, "message": exc.message}
                except Exception as exc:  # 重派失败不拖垮已完成的同步
                    redispatched[gid] = {"error": type(exc).__name__, "message": str(exc)}
            result["rework_redispatched"] = redispatched
        return result

    def _sync_execution_locked(self, project_id: str) -> Dict[str, Any]:
        """Poll incoming E8 deliveries & E12 status reports from ExecutionChannel."""
        with self._lock:
            session = self._load_session(project_id)
            bundle = self._get_bundle(session)
            state = self._load_e1_e8_state(session, bundle)
            messages, errors = self.channel.poll_incoming(project_id, session.spec_version)
            seen_ids: Dict[str, str] = state.setdefault("seen_event_ids", {})
            rejected_messages: Dict[str, Dict[str, Any]] = state.setdefault("rejected_messages", {})
            received_deliveries: List[str] = []
            ignored_deliveries: List[str] = []
            received_reports = 0
            duplicates = 0

            # 协议层已隔离的毒消息：记录审计并通知 L3 持久标记 rejected，避免反复拉取。
            for perr in list(errors):
                if isinstance(perr, dict) and perr.get("rejected") and perr.get("event_id"):
                    peid = str(perr["event_id"])
                    rejected_messages.setdefault(
                        peid,
                        {"reason": str(perr.get("reason") or "协议校验失败"), "at": utc_now_iso()},
                    )
                    self._reject_incoming_message(
                        project_id, session.spec_version, peid, str(perr.get("reason") or "协议校验失败")
                    )

            def _reject_business(msg: Dict[str, Any], eid: str, digest: str, reason: str) -> None:
                errors.append({"event_id": eid, "reason": reason, "rejected": True})
                if eid:
                    rejected_messages[eid] = {"digest": digest, "reason": reason, "at": utc_now_iso()}
                self._reject_incoming_message(project_id, session.spec_version, msg, reason)

            buffered_seam_batches: List[Tuple[str, str, List[Any]]] = []
            for msg in messages:
                ev = msg["event"]
                eid = str(ev.get("event_id") or "")
                digest = str(msg.get("digest") or stable_json_sha256(ev))
                if eid and eid in seen_ids:
                    if seen_ids[eid] != digest:
                        _reject_business(msg, eid, digest, "远程消息 ID 已绑定其他内容")
                        continue
                    duplicates += 1
                    self.channel.ack_incoming(project_id, session.spec_version, msg)
                    continue

                etype = ev["event_type"]
                payload = ev["payload"]
                attachment = msg.get("attachment") or {}
                if etype == "task_package_delivered":
                    gid = str(payload.get("group_id") or "")
                    disp = state["dispatched"].get(gid)
                    if gid not in state["plan"]["groups"] or not disp:
                        _reject_business(msg, eid, digest, f"未知或未派发的执行组: {gid}")
                        continue
                    if not payload.get("authorization_id") or payload.get("authorization_id") != disp.get("authorization_id"):
                        _reject_business(msg, eid, digest, "E8 交付 authorization_id 与派单授权不匹配")
                        continue
                    binding = disp.get("acceptance_binding")
                    if binding and (payload.get("revision_seq") != disp["revision_seq"]
                                    or any(payload.get(k) != v for k, v in binding.items())):
                        _reject_business(msg, eid, digest, "E8 交付验收依据或计划版本与派单不匹配")
                        continue
                    if payload.get("pending_criteria_changes"):
                        state.setdefault("l3_delivery_pending_criteria_changes", {})[gid] = deepcopy(
                            payload.get("pending_criteria_changes"))
                    arts = attachment.get("artifacts") or {}
                    try:
                        import hashlib
                        from se_contracts.protocol import decode_artifact_entry

                        if not isinstance(arts, dict) or not arts:
                            raise ValueError("E8 交付缺少 artifacts 附件")
                        for tid, art in arts.items():
                            for fentry in art.get("files") or []:
                                raw = decode_artifact_entry(fentry, blob_store=self.channel.blob_store)
                                if hashlib.sha256(raw).hexdigest() != str(fentry.get("sha256") or ""):
                                    raise ValueError(f"交付文件摘要损坏: {fentry.get('path')}")
                        # Require and verify the complete candidate package index.
                        required_pkg = (*DELIVERY_INDEX_FIELDS, "package_sha256")
                        missing_pkg = [k for k in required_pkg if k not in payload]
                        if missing_pkg:
                            raise ValueError(f"E8 交付缺少候选包字段: {missing_pkg}")
                        if not delivery_index_matches(payload):
                            raise ValueError("E8 交付 package_sha256 校验失败")
                        if "package_revision" in payload and (
                                type(payload["package_revision"]) is not int or payload["package_revision"] < 0):
                            raise ValueError("E8 交付 package_revision 无效")
                    except Exception as exc:
                        _reject_business(msg, eid, digest, str(exc))
                        continue

                    previous = disp.get("delivery_meta") or {}
                    revision = payload.get("package_revision", 0)
                    if (payload["package_sha256"] == previous.get("package_sha256")
                            or (previous.get("package_sha256") and "package_revision" in payload
                                and revision <= previous.get("package_revision", -1))):
                        # Receipt re-issue for the same package (manifest
                        # binding repair, wave51-60 TG-M03): the pending
                        # payload may lack merge_audit_receipt while the
                        # re-emitted delivery carries it.  Refresh the
                        # pending payload instead of dedup-swallowing it.
                        pending = state["pending_deliveries"].get(gid) or {}
                        old_payload = pending.get("delivery_payload") or {}
                        if (disp.get("status") not in ("MILESTONE_ACTIVE", "TECH_ACCEPTED", "REWORK_REQUESTED")
                                and bool(pending)
                                and payload.get("merge_audit_receipt")
                                and not old_payload.get("merge_audit_receipt")):
                            state["pending_deliveries"][gid] = {
                                "delivery_payload": payload,
                                "artifacts": arts,
                                "received_at": utc_now_iso(),
                            }
                            disp["status"] = "DELIVERED"
                            received_deliveries.append(gid)
                            self._emit(session, "E8_DELIVERY_RECEIVED",
                                       payload={"group_id": gid,
                                                "receipt_reissued": True})
                            if eid:
                                seen_ids[eid] = digest
                            self._save_e1_e8_state(project_id, state)
                            self.channel.ack_incoming(
                                project_id, session.spec_version, msg)
                            continue
                        ignored_deliveries.append(gid)
                        if eid:
                            seen_ids[eid] = digest
                        self._save_e1_e8_state(project_id, state)
                        self.channel.ack_incoming(project_id, session.spec_version, msg)
                        continue
                    # 缺回执补发例外：L2 主动请求补发的同一候选包
                    # （带回执）不是新返工，rework_stop 不得拦截，
                    # 否则补发链在 sync 处被自己拒收（波65-67 实证）。
                    _resend_req = disp.get("receipt_resend_requested") or {}
                    _is_requested_resend = (
                        _resend_req.get("package_sha256") == payload.get("package_sha256")
                        and _resend_req.get("candidate_id") == payload.get("candidate_id")
                        and bool(payload.get("merge_audit_receipt")))
                    if disp.get("rework_stop") and not _is_requested_resend:
                        _reject_business(msg, eid, digest, "E8 返工已停止，须由 L2 重新授权")
                        continue
                    if disp.get("status") in ("MILESTONE_ACTIVE", "REWORK_REQUESTED"):
                        ignored_deliveries.append(gid)
                        if eid:
                            seen_ids[eid] = digest
                        self._save_e1_e8_state(project_id, state)
                        self.channel.ack_incoming(project_id, session.spec_version, msg)
                        continue
                    if previous and disp.get("receipt"):
                        disp.setdefault("previous_receipts", []).append(disp.pop("receipt"))
                    state["pending_deliveries"][gid] = {
                        "delivery_payload": payload,
                        "artifacts": arts,
                        "received_at": utc_now_iso(),
                    }
                    disp["status"] = "DELIVERED"
                    disp.pop("pending_event", None)
                    disp["delivery_meta"] = {
                        "candidate_id": payload.get("candidate_id"),
                        "package_sha256": payload.get("package_sha256"),
                        "manifest_sha256": payload.get("manifest_sha256"),
                        "baseline": payload.get("baseline"),
                        "package_revision": revision,
                    }
                    for tid in state["plan"]["groups"][gid]["task_ids"]:
                        if tid in session.tasks:
                            session.tasks[tid].state = TaskStatus.WAITING_VERIFY
                    received_deliveries.append(gid)
                    self._emit(session, "E8_DELIVERY_RECEIVED", payload={"group_id": gid})
                elif etype == "execution_integration_receipt":
                    expected = (state["plan"].get("published_plan") or {}).get("plan_sha256")
                    if (ev["emitted_by"] != "execution" or not expected
                            or payload.get("project_id") != project_id
                            or payload.get("spec_version") != session.spec_version
                            or (payload.get("plan") or {}).get("graph_sha256") != expected
                            or type(payload.get("serial")) is not int or payload["serial"] <= 0):
                        _reject_business(msg, eid, digest, "总工程对账回执与当前发布计划或会话不符")
                        continue
                    prior = state.get("last_l3_integration_receipt") or {}
                    if ((prior.get("plan") or {}).get("graph_sha256") != expected
                            or payload["serial"] > prior.get("serial", 0)):
                        state["last_l3_integration_receipt"] = payload
                elif etype == "criteria_change_request":
                    from se_contracts.acceptance_contract import (
                        advance_acceptance_plan, check_envelope, validate_change_request,
                    )

                    request = payload.get("request")
                    gid = payload.get("group_id")
                    grant = state["dispatched"].get(gid) or {}
                    binding = grant.get("acceptance_binding") or {}
                    task_id = request.get("task_id") if isinstance(request, dict) else None
                    try:
                        if (ev["emitted_by"] != "execution" or not binding
                                or payload.get("authorization_id") != grant.get("authorization_id")
                                or payload.get("revision_seq") != grant.get("revision_seq")
                                or any(payload.get(k) != v for k, v in binding.items())
                                or task_id not in (grant.get("task_ids") or [])
                                or payload.get("request_sha256") != stable_json_sha256(request)):
                            raise ValueError("CCR 当前授权或证据摘要不匹配")
                        published = state["plan"].get("published_plan")
                        grant_plan = published
                        if binding["plan_sha256"] != published["plan_sha256"]:
                            grant_plan = (state.get("acceptance_plan_history") or {}).get(binding["plan_sha256"])
                        item = validate_change_request(request, grant_plan, task_id)
                        # L2 独立回查 L3 随 CCR 上报的产物摘要与失败检查快照，防止只验请求形状。
                        if "evidence_files" in payload or "failed_checks" in payload:
                            known_files = payload.get("evidence_files")
                            known_failed = payload.get("failed_checks")
                            if not isinstance(known_files, dict) or not isinstance(known_failed, list):
                                raise ValueError("CCR 证据快照格式无效")
                            failed_set = {str(c) for c in known_failed}
                            for ref in request.get("evidence") or []:
                                if (known_files.get(ref.get("path")) != ref.get("sha256")
                                        or ref.get("check_id") not in failed_set):
                                    raise ValueError(
                                        "CCR 证据与 L3 上报的文件摘要或失败检查不符")
                        requests = state.setdefault("criteria_change_requests", {})
                        prior = requests.get(request["request_id"])
                        if prior is not None and any(prior.get(k) != payload.get(k) for k in (
                                "request_sha256", "authorization_id", "group_id")):
                            raise ValueError("CCR 请求 ID 已绑定其他内容")
                        if prior is None:
                            task = session.tasks[task_id]
                            received_at = utc_now_iso()
                            finding = (check_envelope(published, request, item, task.kind.value)
                                       if grant_plan is published else "stale_basis")
                            record = {**payload, "status": "AWAITING_DECISION",
                                      "base_spec_version": session.spec_version,
                                      "received_at": received_at, "envelope_check": finding}
                            if (finding == "target_in_envelope"
                                    and session.project_state == ProjectState.RUNNING
                                    and grant.get("status") == "DISPATCHED"
                                    and gid not in state["pending_deliveries"]):
                                advanced = advance_acceptance_plan(
                                    published, request, task.kind.value, at=received_at,
                                    group_id=gid, authorization_id=grant["authorization_id"])
                                state.setdefault("acceptance_plan_history", {})[published["plan_sha256"]] = published
                                state["plan"].update(published_plan=advanced, revision_seq=advanced["plan_version"])
                                self._release_group_budget_reservation(session, state, gid)
                                grant.update(status="REWORK_REQUESTED", rework_task_ids=[task_id],
                                             criteria_change_id=request["request_id"])
                                grant.pop("pending_event", None)
                                task.state = TaskStatus.FAILED
                                record.update(status="APPROVED", auto_approver="L2_ENVELOPE_POLICY/v1",
                                              plan_sha256_after=advanced["plan_sha256"],
                                              acceptance_basis_sha256_after=
                                                  advanced["acceptance"]["acceptance_basis_sha256"])
                            requests[request["request_id"]] = record
                        self._maybe_escalate_l1_contradiction(
                            session, state, request["request_id"])
                    except (ValueError, OrchestratorError) as exc:
                        _reject_business(msg, eid, digest, str(exc))
                        continue
                elif etype == "execution_status_report":
                    state["last_e12_report"] = payload
                    received_reports += 1
                    # Reconcile L3 reported usage if provided
                    rep_budget = (payload.get("capacity") or {}).get("budget") or {}
                    reported_calls = int(rep_budget.get("calls_used") or 0)
                    reported_cost = float(rep_budget.get("cost_used") or 0.0)
                    if reported_calls > session.budget.calls_used:
                        session.budget.calls_used = reported_calls
                    if reported_cost > session.budget.cost_used:
                        session.budget.cost_used = round(reported_cost, 6)
                    exhausted, reason = self._budget_usage_exhausted(session.budget)
                    if exhausted and session.project_state == ProjectState.RUNNING:
                        session.project_state = transition_project_state(session.project_state, ProjectState.PAUSED)
                        self._send_execution_control(
                            project_id,
                            session.spec_version,
                            action="PAUSE",
                            reason=reason,
                            decided_by="orchestrator",
                        )
                        self._emit(session, "BUDGET_EXHAUSTED", payload={"reason": reason})
                    # Buffer E12 seam_receipts until after _sync_l3_integration_qa_state refreshes authoritative head_tree.
                    if isinstance(payload.get("seam_receipts"), list) and payload["seam_receipts"]:
                        buffered_seam_batches.append((
                            eid,
                            str(payload.get("head_tree") or ""),
                            list(payload["seam_receipts"]),
                        ))
                    try:
                        desc_outcome = self._maybe_auto_descope_locked(session, payload)
                        if desc_outcome is not None:
                            state["last_descoping_outcome"] = {
                                "status": desc_outcome.get("status"),
                                "proposal_id": desc_outcome.get("proposal_id"),
                                "applied_count": len(desc_outcome.get("applied") or []),
                                "pending_count": len(desc_outcome.get("pending") or []),
                                "gap_before_hours": desc_outcome.get("gap_before_hours"),
                                "gap_after_hours": desc_outcome.get("gap_after_hours"),
                                "residual_gap_hours": desc_outcome.get("residual_gap_hours"),
                                "available_hours": desc_outcome.get("available_hours"),
                                "estimated_remaining_hours": desc_outcome.get("estimated_remaining_hours"),
                                "message": desc_outcome.get("message"),
                            }
                    except Exception as exc:
                        errors.append({"event_id": eid, "reason": f"减重规划失败: {exc}"})
                if eid:
                    seen_ids[eid] = digest
                self._save_e1_e8_state(project_id, state)
                self.store.save_session(session)
                try:
                    self.channel.ack_incoming(project_id, session.spec_version, msg)
                except Exception as exc:
                    errors.append({"event_id": eid, "reason": f"ACK 落盘失败: {exc}"})

            for _rid, _entry in list((state.get("criteria_change_requests") or {}).items()):
                if (isinstance(_entry, dict)
                        and _entry.get("status") == "AWAITING_DECISION"
                        and isinstance(_entry.get("request"), dict)
                        and _entry["request"].get("change_type") == "L1_CHANGE"):
                    try:
                        self._maybe_escalate_l1_contradiction(session, state, _rid)
                    except Exception as exc:
                        errors.append({"reason": f"L1 矛盾回流评估失败: {exc}"})
            if self._reconcile_l1_criteria_changes(session, state):
                self._save_e1_e8_state(project_id, state)
            self._save_e1_e8_state(project_id, state)
            self.store.save_session(session)
            # 同一校验器消费共享目录的签名回执或 HTTP 快照。
            l3_qa_sync = None
            _prev_rework = state.get("l3_rework_sync") or {}
            _rework_marker_before = (_prev_rework.get("synced_at"),
                                     tuple(_prev_rework.get("groups") or []),
                                     _prev_rework.get("rework_generation"))
            try:
                l3_qa_sync = self._sync_l3_integration_qa_state(project_id, session, state)
            except Exception as exc:  # 快照同步失败绝不影响投递/回执同步主流程
                logger.warning("L3 QA 状态同步失败 [project=%s]: %s", project_id, exc)
            if buffered_seam_batches:
                auth_tree_fallback = str(
                    (state.get("l3_integration") or {}).get("head_tree")
                    or state.get("last_authoritative_head_tree")
                    or ((state.get("last_l3_integration_receipt") or {}).get("integration") or {}).get("head_tree")
                    or ""
                )
                for _b_eid, _b_tree, _b_receipts in buffered_seam_batches:
                    try:
                        _eff_tree = _b_tree or auth_tree_fallback
                        if not _eff_tree:
                            raise ValueError("缺少权威 head_tree，拒绝以自报回执树哈希自证。")
                        state["last_seam_audit"] = self._audit_and_project_seam_receipts_locked(
                            session,
                            state,
                            _b_receipts,
                            head_tree_sha256=_eff_tree,
                            require_real=not self.is_mock_mode(),
                        )
                    except Exception as exc:
                        errors.append({"event_id": _b_eid, "reason": f"接缝回执审计失败: {exc}"})
                self._save_e1_e8_state(project_id, state)
                self.store.save_session(session)
            if l3_qa_sync is not None and l3_qa_sync.get("changed"):
                self._save_e1_e8_state(project_id, state)
            confirmed, pending = (
                self.channel.outbox_status()
                if hasattr(self.channel, "outbox_status")
                else (0, 0)
            )
            result = {
                "received": len(received_deliveries) + received_reports,
                "duplicates": duplicates,
                "confirmed": confirmed,
                "pending": pending,
                "received_deliveries": received_deliveries,
                "ignored_deliveries": ignored_deliveries,
                "integration_owner": self.integration_owner,
                "received_status_reports": received_reports,
                "rejected_count": len(rejected_messages),
                "errors": errors,
            }
            if l3_qa_sync is not None:
                result["project_state"] = session.project_state.value
                result["l3_qa_sync"] = l3_qa_sync
                result["l3_projection_issues"] = state.get("l3_projection_issues") or {}
                result["projection_recovery"] = l3_qa_sync.get("projection_recovery") or []
                result["recovery_redispatch_groups"] = (
                    l3_qa_sync.get("recovery_redispatch_groups") or [])
            _rework_sync = state.get("l3_rework_sync") or {}
            _rework_marker_after = (_rework_sync.get("synced_at"),
                                    tuple(_rework_sync.get("groups") or []),
                                    _rework_sync.get("rework_generation"))
            if _rework_sync.get("synced_at") and _rework_marker_after != _rework_marker_before:
                result["rework_groups"] = list(_rework_sync.get("groups") or [])
            criteria_rework = [gid for gid, grant in state["dispatched"].items()
                               if ((grant.get("criteria_change_id") and grant.get("status") == "REWORK_REQUESTED")
                                   or ((grant.get("pending_event") or {}).get("payload") or {}).get(
                                       "rework_directive", {}).get("criteria_change_id"))]
            if criteria_rework:
                result["rework_groups"] = sorted(set(result.get("rework_groups", ())) | set(criteria_rework))
            state["last_sync"] = {
                "at": utc_now_iso(),
                "received": result["received"],
                "duplicates": duplicates,
                "confirmed": confirmed,
                "pending": pending,
                "ignored_deliveries": ignored_deliveries,
                "integration_owner": self.integration_owner,
                "errors": errors,
            }
            self._save_e1_e8_state(project_id, state)
            return result

    def criteria_change_requests(self, project_id: str) -> Dict[str, Any]:
        with self._lock:
            session = self._load_session(project_id)
            state = self._load_e1_e8_state(session)
            if self._reconcile_l1_criteria_changes(session, state):
                self._save_e1_e8_state(project_id, state)
                self.store.save_session(session)
            return dict(state.get("criteria_change_requests") or {})

    def _reconcile_l1_criteria_changes(self, session: SessionState, state: Dict[str, Any]) -> bool:
        """Close L1_CHANGE CCRs when their Delta RFC is approved/rejected or L1 revises."""
        changed = False
        outcomes = state.get("l1_delta_rfc_outcomes") or {}
        for rid, entry in list((state.get("criteria_change_requests") or {}).items()):
            if not isinstance(entry, dict):
                continue
            request = entry.get("request") if isinstance(entry.get("request"), dict) else {}
            if (request.get("change_type") != "L1_CHANGE"
                    or entry.get("status") not in ("AWAITING_DECISION", "APPROVED_PENDING_SCENARIO_G2")):
                continue
            escalation = entry.get("delta_rfc_change_request") or {}
            cr_id = escalation.get("change_request_id")
            outcome = outcomes.get(cr_id) if cr_id else None
            if isinstance(outcome, dict):
                if outcome.get("decision") == "APPROVE":
                    handoff_version = str(outcome.get("new_spec_version") or session.spec_version)
                    entry.update(
                        status="RESOLVED",
                        resolution={
                            "outcome": "DELTA_RFC_APPROVED",
                            "change_request_id": cr_id,
                            "handoff_version": handoff_version,
                            "actor": outcome.get("actor") or "",
                            "reason": outcome.get("reason") or "",
                            "resolved_at": outcome.get("recorded_at") or utc_now_iso(),
                        },
                        resolved_by_l1=True,
                    )
                    entry.pop("decision", None)
                    self._emit(session, "CRITERIA_CHANGE_RESOLVED_BY_DELTA_RFC", payload={
                        "request_id": rid, "change_request_id": cr_id,
                        "handoff_version": handoff_version,
                    })
                    changed = True
                elif outcome.get("decision") == "REJECT":
                    decision = {
                        "request_id": rid, "group_id": entry.get("group_id"),
                        "authorization_id": entry.get("authorization_id"),
                        "request_sha256": entry.get("request_sha256"),
                        "actor": outcome.get("actor") or "delta_rfc",
                        "reason": outcome.get("reason") or "Delta RFC 驳回",
                        "decided_at": outcome.get("recorded_at") or utc_now_iso(),
                        "resolution": "DELTA_RFC_REJECTED",
                        "change_request_id": cr_id,
                    }
                    entry.update(status="REJECTED", decision=decision,
                                 resolution={"outcome": "DELTA_RFC_REJECTED",
                                             "change_request_id": cr_id})
                    self._emit(session, "CRITERIA_CHANGE_REJECTED_BY_DELTA_RFC", payload={
                        "request_id": rid, "change_request_id": cr_id})
                    changed = True
            elif (entry.get("base_spec_version")
                    and entry.get("base_spec_version") != session.spec_version):
                entry.update(
                    status="RESOLVED",
                    resolution={
                        "outcome": "DELTA_RFC_APPROVED",
                        "handoff_version": session.spec_version,
                        "previous_handoff_version": entry.get("base_spec_version"),
                        "resolved_at": utc_now_iso(),
                        "auto_detected": True,
                    },
                    resolved_by_l1=True,
                )
                self._emit(session, "CRITERIA_CHANGE_RESOLVED_BY_DELTA_RFC", payload={
                    "request_id": rid, "change_request_id": cr_id,
                    "handoff_version": session.spec_version,
                })
                changed = True
        return changed

    def record_delta_rfc_outcome(
        self, project_id: str, change_request_id: str, *,
        decision: str, new_spec_version: str = "", actor: str = "", reason: str = "",
    ) -> Dict[str, Any]:
        """Record L1 Delta RFC approval/rejection and close linked L1_CHANGE CCRs."""
        if decision not in {"APPROVE", "REJECT"}:
            raise OrchestratorError("ERR_SCHEMA_INVALID", "Delta RFC 结论必须是 APPROVE 或 REJECT。")
        with self._lock:
            session = self._load_session(project_id)
            state = self._load_e1_e8_state(session)
            outcome = {
                "change_request_id": change_request_id, "decision": decision,
                "new_spec_version": new_spec_version or session.spec_version,
                "actor": actor or "", "reason": reason or "",
                "recorded_at": utc_now_iso(),
            }
            state.setdefault("l1_delta_rfc_outcomes", {})[change_request_id] = outcome
            changed = self._reconcile_l1_criteria_changes(session, state)
            self._save_e1_e8_state(project_id, state)
            self.store.save_session(session)
            self._emit(session, "DELTA_RFC_OUTCOME_RECORDED", payload=outcome)
            entries = {rid: entry for rid, entry in (state.get("criteria_change_requests") or {}).items()
                       if isinstance(entry, dict)
                       and (entry.get("delta_rfc_change_request") or {}).get("change_request_id")
                       == change_request_id}
            return {"outcome": outcome, "reconciled": changed,
                    "criteria_change_requests": deepcopy(entries)}

    def _l1_retry_threshold(self, project_id: str) -> int:
        raw = self.config.get("l1_escalation") if isinstance(self.config, dict) else None
        if isinstance(raw, dict) and isinstance(raw.get(project_id), dict):
            cfg = raw[project_id]
        elif isinstance(raw, dict):
            cfg = raw
        else:
            cfg = {}
        value = cfg.get("retry_threshold", cfg.get("default_retry_threshold",
                                                    DEFAULT_L1_RETRY_THRESHOLD))
        if type(value) is not int or not 1 <= value <= 50:
            return DEFAULT_L1_RETRY_THRESHOLD
        return value

    def _maybe_escalate_l1_contradiction(
        self, session: SessionState, state: Dict[str, Any], request_id: str
    ) -> Optional[Dict[str, Any]]:
        entry = (state.get("criteria_change_requests") or {}).get(request_id)
        if not isinstance(entry, dict):
            return None
        request = entry.get("request") if isinstance(entry.get("request"), dict) else {}
        if (entry.get("status") != "AWAITING_DECISION"
                or request.get("change_type") != "L1_CHANGE"):
            return entry.get("delta_rfc_change_request")
        if entry.get("delta_rfc_change_request"):
            return entry["delta_rfc_change_request"]
        task_id = str(request.get("task_id") or "")
        task = session.tasks.get(task_id)
        if task is None:
            return None
        threshold = self._l1_retry_threshold(session.project_id)
        try:
            observed = max(int(request.get("attempt_count") or 0),
                           int(getattr(task, "attempts_failed", 0) or 0))
        except (TypeError, ValueError):
            observed = 0
        if observed < threshold:
            return None
        evidence = deepcopy(request.get("evidence") if isinstance(request.get("evidence"), list) else [])
        evidence_sha = stable_json_sha256(evidence)
        dedupe_key = stable_json_sha256({
            "task_id": task_id, "ac_id": request.get("ac_id"),
            "source_req_id": request.get("source_req_id"),
            "source_ac_id": request.get("source_ac_id"),
            "original_standard": request.get("original_standard"),
            "proposed_standard": request.get("proposed_standard"),
        })
        dedupe = state.setdefault("l1_delta_rfc_dedupe", {})
        escalations = state.setdefault("l1_delta_rfc_escalations", {})
        now = utc_now_iso()
        reason = (
            f"L1 验收意图矛盾（CCR {request_id}，任务 {task_id} / {request.get('ac_id')} "
            f"已尝试 {observed} 次，达到阈值 {threshold}）：{request.get('reproduction') or ''}"
        ).strip()
        prior_id = dedupe.get(dedupe_key)
        if prior_id:
            record = {
                "change_request_id": prior_id,
                "trigger_source": L1_ESCALATION_TRIGGER_SOURCE,
                "deduped": True,
                "threshold": threshold,
                "observed_retries": observed,
                "trigger_reason": reason,
                "evidence": evidence,
                "evidence_sha256": evidence_sha,
                "task_id": task_id,
                "ac_id": request.get("ac_id"),
                "source_req_id": request.get("source_req_id"),
                "source_ac_id": request.get("source_ac_id"),
                "ccr_request_id": request_id,
                "human_l1_approval_required": True,
                "recorded_at": now,
            }
            escalations[request_id] = record
            entry["delta_rfc_change_request"] = record
            entry["l1_human_approval_required"] = True
            self._emit(session, "CRITERIA_CHANGE_ESCALATION_DEDUPED", payload={
                "request_id": request_id, "change_request_id": prior_id,
                "dedupe_key": dedupe_key,
            })
            return record
        audit = {
            "trigger_reason": reason,
            "evidence": evidence,
            "evidence_sha256": evidence_sha,
            "threshold": threshold,
            "observed_retries": observed,
            "ccr_request_id": request_id,
            "task_id": task_id,
            "ac_id": request.get("ac_id"),
            "source_req_id": request.get("source_req_id"),
            "source_ac_id": request.get("source_ac_id"),
            "human_l1_approval_required": True,
        }
        cr = build_and_export_change_request(
            session,
            self.store,
            trigger_source=L1_ESCALATION_TRIGGER_SOURCE,
            impacted_req_ids=[str(request.get("source_req_id") or task.req_id or task_id)],
            problem_statement=reason,
            requested_delta=(
                f"{request.get('proposed_standard')}"
                f"（等价/替代验证：{request.get('replacement_verification')}）"
            ),
            audit_metadata=audit,
        )
        record = {
            **audit,
            "change_request_id": cr.request_id,
            "trigger_source": L1_ESCALATION_TRIGGER_SOURCE,
            "processed_at": now,
        }
        dedupe[dedupe_key] = cr.request_id
        escalations[request_id] = record
        entry["delta_rfc_change_request"] = record
        entry["l1_human_approval_required"] = True
        self._emit(session, "CRITERIA_CHANGE_ESCALATED_L1", payload=record)
        return record

    def _independent_reviewers_for(self, project_id: str) -> Optional[Set[str]]:
        raw = self.config.get("independent_reviewers") if isinstance(self.config, dict) else None
        if isinstance(raw, dict):
            raw = raw.get(project_id)
        if raw is None:
            return None
        if not isinstance(raw, list) or any(
                not isinstance(item, str) or not item.strip() for item in raw):
            raise OrchestratorError(
                "ERR_CONFIG_INVALID", "independent_reviewers 必须是独立复核主体名单。")
        return {item.strip().lower() for item in raw}

    def adjudicate_criteria_change(
        self, project_id: str, request_id: str, *,
        actor: str = "", signature: str = "", decision: str = "", reason: str = "",
        request_sha256: str = "", expected_plan_sha256: str = "",
        expected_acceptance_basis_sha256: str = "", authorization_id: str = "",
        group_id: str = "", approval_mode: str = "", auto_approver: str = "",
    ) -> Dict[str, Any]:
        """Human-signed general CCR adjudication (approve/reject, sealed to request digest)."""
        with self._lock:
            session = self._load_session(project_id)
            bundle = self._get_bundle(session)
            state = self._load_e1_e8_state(session, bundle)
            entry = (state.get("criteria_change_requests") or {}).get(request_id)
            if not isinstance(entry, dict):
                raise OrchestratorError("ERR_CRITERIA_ADJUDICATION_STALE", "找不到此 CCR。")
            if entry.get("status") != "AWAITING_DECISION":
                raise OrchestratorError(
                    "ERR_CRITERIA_ADJUDICATION_STALE", "该 CCR 已有决议，旧裁决不得复用。")
            plan = (state.get("plan") or {}).get("published_plan")
            if not isinstance(plan, dict):
                raise OrchestratorError("ERR_CRITERIA_ADJUDICATION_STALE", "缺少当前发布计划。")
            grant = (state.get("dispatched") or {}).get(entry.get("group_id")) or {}
            binding = grant.get("acceptance_binding") or {}
            if (grant.get("authorization_id") != entry.get("authorization_id")
                    or binding.get("plan_sha256") != plan.get("plan_sha256")
                    or binding.get("acceptance_basis_sha256")
                    != (plan.get("acceptance") or {}).get("acceptance_basis_sha256")):
                raise OrchestratorError(
                    "ERR_CRITERIA_ADJUDICATION_STALE", "裁决依据或派单授权与当前计划不一致。")
            if group_id and group_id != entry.get("group_id"):
                raise OrchestratorError(
                    "ERR_CRITERIA_ADJUDICATION_UNAUTHORIZED", "裁决未绑定受影响任务组。")
            if authorization_id and authorization_id != grant.get("authorization_id"):
                raise OrchestratorError(
                    "ERR_CRITERIA_ADJUDICATION_UNAUTHORIZED", "裁决未绑定当前组授权。")
            request = entry.get("request") if isinstance(entry.get("request"), dict) else {}
            task_id = str(request.get("task_id") or "")
            task = session.tasks.get(task_id)
            if task is None:
                raise OrchestratorError("ERR_CRITERIA_ADJUDICATION_STALE", "CCR 指向的任务不存在。")
            if not entry.get("envelope_check"):
                from se_contracts.acceptance_contract import check_envelope, validate_change_request

                item = validate_change_request(request, plan, task_id)
                entry["envelope_check"] = check_envelope(plan, request, item, task.kind.value)
            at = utc_now_iso()
            adjudication = {
                "actor": actor, "signature": signature, "decision": decision,
                "reason": reason, "request_sha256": request_sha256,
                "expected_plan_sha256": expected_plan_sha256 or plan.get("plan_sha256"),
                "expected_acceptance_basis_sha256": expected_acceptance_basis_sha256
                    or (plan.get("acceptance") or {}).get("acceptance_basis_sha256"),
                "approval_mode": approval_mode, "auto_approver": auto_approver,
            }
            _item, record = normalize_human_adjudication(
                plan, request, adjudication, task.kind.value, task_id=task_id,
                group_id=entry["group_id"], at=at, approval_mode=approval_mode,
                auto_approver=auto_approver)
            if record["decision"] == "REJECT":
                decision_record = {
                    "request_id": request_id, "group_id": entry["group_id"],
                    "authorization_id": entry["authorization_id"],
                    "request_sha256": entry["request_sha256"],
                    "actor": record["actor"], "signature": record["signature"],
                    "reason": record["reason"], "decided_at": at,
                    "adjudication": deepcopy(record),
                    "approval_mode": "human_adjudication",
                }
                entry.update(status="REJECTED", adjudication=record,
                             decision=decision_record)
                state.setdefault("criteria_change_adjudications", {})[request_id] = deepcopy(record)
                self._save_e1_e8_state(project_id, state)
                self.store.save_session(session)
                self._send_execution_control(
                    project_id, session.spec_version, action="REJECT_CRITERIA_CHANGE",
                    decided_by=record["actor"], reason=record["reason"],
                    attachment={"criteria_change_decision": decision_record})
                self._emit(session, "CRITERIA_CHANGE_ADJUDICATED", payload={
                    "request_id": request_id, "decision": "REJECT",
                    "actor": record["actor"], "request_sha256": record["request_sha256"],
                })
                return {"request_id": request_id, "status": "REJECTED",
                        "adjudication": record, "decision": decision_record}
            if record["requires_scenario_refreeze"]:
                decision_record = {
                    "request_id": request_id, "group_id": entry["group_id"],
                    "authorization_id": entry["authorization_id"],
                    "request_sha256": entry["request_sha256"],
                    "actor": record["actor"], "signature": record["signature"],
                    "reason": record["reason"], "decided_at": at,
                    "adjudication": deepcopy(record),
                    "approval_mode": "human_adjudication",
                    "effective_via": "g2_scenario_refreeze",
                }
                entry.update(status="APPROVED_PENDING_SCENARIO_G2",
                             adjudication=record, decision=decision_record,
                             requires_scenario_refreeze=True)
                state.setdefault("criteria_change_adjudications", {})[request_id] = deepcopy(record)
                state.setdefault("pending_scenario_adjudications", {})[request_id] = deepcopy(
                    decision_record)
                self._save_e1_e8_state(project_id, state)
                self.store.save_session(session)
                self._emit(session, "CRITERIA_CHANGE_ADJUDICATED", payload={
                    "request_id": request_id,
                    "decision": "APPROVE_PENDING_SCENARIO_G2",
                    "actor": record["actor"],
                    "request_sha256": record["request_sha256"],
                })
                return {"request_id": request_id,
                        "status": "APPROVED_PENDING_SCENARIO_G2",
                        "adjudication": record, "decision": decision_record}
            advanced = apply_human_adjudication_plan(
                plan, request, adjudication, task.kind.value, at=at,
                group_id=entry["group_id"], authorization_id=grant["authorization_id"],
                approval_mode=approval_mode, auto_approver=auto_approver)
            change_entry = advanced["acceptance"]["acceptance_basis"][
                "acceptance_contract"]["change_log"][-1]
            state.setdefault("acceptance_plan_history", {})[plan["plan_sha256"]] = plan
            state["plan"].update(published_plan=advanced, revision_seq=advanced["plan_version"])
            self._release_group_budget_reservation(session, state, entry["group_id"])
            grant.update(status="REWORK_REQUESTED", rework_task_ids=[task_id],
                         criteria_change_id=request_id)
            grant.pop("pending_event", None)
            state.setdefault("pending_deliveries", {}).pop(entry["group_id"], None)
            task.state = TaskStatus.FAILED
            out_of_envelope = request.get("change_type") == "RELAX_OUT_OF_ENVELOPE"
            decision_record = {
                "request_id": request_id, "group_id": entry["group_id"],
                "authorization_id": entry["authorization_id"],
                "request_sha256": entry["request_sha256"],
                "actor": record["actor"], "signature": record["signature"],
                "reason": record["reason"], "decided_at": at,
                "adjudication": deepcopy(record),
                "approval_mode": "human_adjudication",
                "out_of_envelope_human_approved": out_of_envelope,
                "reauthorization_required": out_of_envelope,
                "old_acceptance_invalidated": out_of_envelope,
            }
            state.setdefault("criteria_change_adjudications", {})[request_id] = deepcopy(record)
            entry.update(
                status="APPROVED", adjudication=record, decision=decision_record,
                approved_by=record["actor"], approval_mode="human_adjudication",
                out_of_envelope_human_approved=out_of_envelope,
                reauthorization_required=out_of_envelope,
                plan_sha256_after=advanced["plan_sha256"],
                acceptance_basis_sha256_after=
                    advanced["acceptance"]["acceptance_basis_sha256"],
                change_log_entry=deepcopy(change_entry))
            if out_of_envelope:
                entry["reauthorization"] = {
                    "required": True, "group_id": entry["group_id"],
                    "plan_sha256_after": advanced["plan_sha256"],
                    "old_acceptance_invalidated": True,
                }
                grant["criteria_reauthorization_required"] = True
            self._save_e1_e8_state(project_id, state)
            self.store.save_session(session)
            self._send_execution_control(
                project_id, session.spec_version, action="APPROVE_CRITERIA_CHANGE",
                decided_by=record["actor"], reason=record["reason"],
                attachment={"criteria_change_decision": decision_record})
            self._emit(session, "CRITERIA_CHANGE_ADJUDICATED", payload={
                "request_id": request_id, "decision": "APPROVE",
                "actor": record["actor"], "request_sha256": record["request_sha256"],
                "plan_sha256": advanced["plan_sha256"],
                "plan_version": advanced["plan_version"],
                "out_of_envelope_human_approved": out_of_envelope,
            })
            return {
                "request_id": request_id, "status": "APPROVED",
                "adjudication": record, "decision": decision_record,
                "plan_sha256": advanced["plan_sha256"],
                "plan_version": advanced["plan_version"],
                "acceptance_basis_sha256":
                    advanced["acceptance"]["acceptance_basis_sha256"],
            }

    def review_criteria_change(
        self, project_id: str, request_id: str, review: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Independent review verdict for a CCR currently marked requires_independent_review."""
        if not isinstance(review, dict):
            raise OrchestratorError("ERR_CRITERIA_REVIEW_INVALID", "复核请求体无效。")
        with self._lock:
            session = self._load_session(project_id)
            bundle = self._get_bundle(session)
            state = self._load_e1_e8_state(session, bundle)
            entry = (state.get("criteria_change_requests") or {}).get(request_id)
            if not isinstance(entry, dict):
                raise OrchestratorError("ERR_CRITERIA_REVIEW_STALE", "找不到此 CCR。")
            if entry.get("status") != "AWAITING_DECISION":
                raise OrchestratorError(
                    "ERR_CRITERIA_REVIEW_STALE", "该 CCR 已有决议，旧裁决不得复用。")
            if entry.get("envelope_check") != "requires_independent_review":
                raise OrchestratorError(
                    "ERR_CRITERIA_REVIEW_OUT_OF_SCOPE",
                    f"该 CCR 不在独立复核范围: {entry.get('envelope_check')}。")
            plan = (state.get("plan") or {}).get("published_plan")
            if not isinstance(plan, dict):
                raise OrchestratorError("ERR_CRITERIA_REVIEW_STALE", "缺少当前发布计划。")
            grant = (state.get("dispatched") or {}).get(entry.get("group_id")) or {}
            binding = grant.get("acceptance_binding") or {}
            if (grant.get("authorization_id") != entry.get("authorization_id")
                    or binding.get("plan_sha256") != plan.get("plan_sha256")
                    or binding.get("acceptance_basis_sha256")
                    != (plan.get("acceptance") or {}).get("acceptance_basis_sha256")):
                raise OrchestratorError(
                    "ERR_CRITERIA_REVIEW_STALE", "复核依据或派单授权与当前计划不一致。")
            request = entry.get("request") if isinstance(entry.get("request"), dict) else {}
            task_id = str(request.get("task_id") or "")
            task = session.tasks.get(task_id)
            if task is None:
                raise OrchestratorError("ERR_CRITERIA_REVIEW_STALE", "CCR 指向的任务不存在。")
            reviewer = review.get("reviewer")
            allowed = self._independent_reviewers_for(project_id)
            reviewer_key = reviewer.strip().lower() if isinstance(reviewer, str) else ""
            if not allowed:
                self._emit(session, "CRITERIA_REVIEW_UNCONFIGURED", payload={
                    "project_id": project_id, "request_id": request_id,
                    "reason": "independent_reviewers_unconfigured",
                    "message": "未配置独立复核主体名单，已禁用独立复核批准。",
                })
                raise OrchestratorError(
                    "ERR_CRITERIA_REVIEW_UNAUTHORIZED",
                    "未配置 independent_reviewers 独立复核名单，已禁用独立复核批准。")
            if reviewer_key not in allowed:
                raise OrchestratorError(
                    "ERR_CRITERIA_REVIEW_UNAUTHORIZED", "复核主体不在独立复核名单。")
            if reviewer_key and any(
                    reviewer_key == str(tid).lower()
                    for tid in (grant.get("task_ids") or [entry.get("request", {}).get("task_id")])):
                raise OrchestratorError(
                    "ERR_CRITERIA_REVIEW_UNAUTHORIZED", "执行组成员不能复核自己的 CCR。")
            at = utc_now_iso()
            _item, record = normalize_independent_review(
                plan, request, review, task.kind.value, task_id=task_id,
                group_id=entry["group_id"], at=at)
            if record["decision"] == "REJECT":
                decision = {
                    "request_id": request_id, "group_id": entry["group_id"],
                    "authorization_id": entry["authorization_id"],
                    "request_sha256": entry["request_sha256"],
                    "actor": record["reviewer"], "reason": record["reason"],
                    "decided_at": at, "review": deepcopy(record),
                }
                entry.update(status="REJECTED", review=record, decision=decision)
                state.setdefault("independent_review_decisions", {})[request_id] = deepcopy(record)
                self._save_e1_e8_state(project_id, state)
                self.store.save_session(session)
                self._send_execution_control(
                    project_id, session.spec_version, action="REJECT_CRITERIA_CHANGE",
                    decided_by=record["reviewer"], reason=record["reason"],
                    attachment={"criteria_change_decision": decision})
                self._emit(session, "CRITERIA_CHANGE_REVIEWED", payload={
                    "request_id": request_id, "decision": "REJECT",
                    "reviewer": record["reviewer"],
                    "plan_sha256": plan["plan_sha256"],
                    "acceptance_basis_sha256":
                        plan["acceptance"]["acceptance_basis_sha256"],
                })
                return {"request_id": request_id, "status": "REJECTED", "review": record}
            advanced = apply_independent_review_plan(
                plan, request, review, task.kind.value, at=at,
                group_id=entry["group_id"], authorization_id=grant["authorization_id"])
            change_entry = advanced["acceptance"]["acceptance_basis"][
                "acceptance_contract"]["change_log"][-1]
            record = change_entry["review"]
            state.setdefault("acceptance_plan_history", {})[plan["plan_sha256"]] = plan
            state["plan"].update(published_plan=advanced, revision_seq=advanced["plan_version"])
            self._release_group_budget_reservation(session, state, entry["group_id"])
            grant.update(status="REWORK_REQUESTED", rework_task_ids=[task_id],
                         criteria_change_id=request_id)
            grant.pop("pending_event", None)
            state.setdefault("pending_deliveries", {}).pop(entry["group_id"], None)
            task.state = TaskStatus.FAILED
            state.setdefault("independent_review_decisions", {})[request_id] = deepcopy(record)
            entry.update(
                status="APPROVED", review=record,
                approved_by=record["reviewer"], approval_mode="independent_review",
                plan_sha256_after=advanced["plan_sha256"],
                acceptance_basis_sha256_after=
                    advanced["acceptance"]["acceptance_basis_sha256"])
            self._save_e1_e8_state(project_id, state)
            self.store.save_session(session)
            self._emit(session, "CRITERIA_CHANGE_REVIEWED", payload={
                "request_id": request_id, "decision": "APPROVE",
                "reviewer": record["reviewer"],
                "plan_sha256": advanced["plan_sha256"],
                "acceptance_basis_sha256":
                    advanced["acceptance"]["acceptance_basis_sha256"],
            })
            return {
                "request_id": request_id, "status": "APPROVED", "review": record,
                "plan_sha256": advanced["plan_sha256"],
                "plan_version": advanced["plan_version"],
                "acceptance_basis_sha256":
                    advanced["acceptance"]["acceptance_basis_sha256"],
            }

    def withdraw_criteria_change(
        self,
        project_id: str,
        request_id: str,
        *,
        actor: str = "",
        signature: str = "",
        reason: str = "",
        expected_plan_sha256: str = "",
        expected_acceptance_basis_sha256: str = "",
        authorization_id: str = "",
        group_id: str = "",
        approval_mode: str = "",
        auto_approver: str = "",
    ) -> Dict[str, Any]:
        """Human-signed versioned withdrawal of a change that has already taken effect."""
        require_human_signature(
            actor, signature, action="版本化撤回",
            code="ERR_CRITERIA_WITHDRAWAL_SIGNATURE",
            approval_mode=approval_mode, auto_approver=auto_approver)
        if not isinstance(reason, str) or not reason.strip():
            raise OrchestratorError("ERR_CRITERIA_WITHDRAWAL_INVALID", "撤回需要有效理由。")
        with self._lock:
            session = self._load_session(project_id)
            bundle = self._get_bundle(session)
            state = self._load_e1_e8_state(session, bundle)
            entry = (state.get("criteria_change_requests") or {}).get(request_id)
            if not isinstance(entry, dict):
                raise OrchestratorError("ERR_CRITERIA_WITHDRAWAL_STALE", "找不到已批准 CCR。")
            if entry.get("status") == "WITHDRAWN" or entry.get("withdrawal"):
                raise OrchestratorError("ERR_CRITERIA_WITHDRAWAL_STALE", "该变更已经撤回。")
            if entry.get("status") != "APPROVED":
                raise OrchestratorError("ERR_CRITERIA_WITHDRAWAL_STALE", "只有已生效变更可撤回。")
            plan = (state.get("plan") or {}).get("published_plan")
            if not isinstance(plan, dict):
                raise OrchestratorError("ERR_CRITERIA_WITHDRAWAL_INVALID", "缺少当前发布计划。")
            acceptance = plan.get("acceptance") or {}
            if (expected_plan_sha256 != plan.get("plan_sha256")
                    or expected_acceptance_basis_sha256
                    != acceptance.get("acceptance_basis_sha256")):
                raise OrchestratorError(
                    "ERR_CRITERIA_WITHDRAWAL_STALE", "撤回引用了旧计划或旧验收依据。")
            if (entry.get("plan_sha256_after")
                    and entry["plan_sha256_after"] != plan.get("plan_sha256")):
                raise OrchestratorError(
                    "ERR_CRITERIA_WITHDRAWAL_STALE", "目标变更已非当前生效版本，须按当前依据重新裁决。")
            if not group_id or group_id != entry.get("group_id"):
                raise OrchestratorError(
                    "ERR_CRITERIA_WITHDRAWAL_UNAUTHORIZED", "撤回未绑定受影响任务组。")
            grant = (state.get("dispatched") or {}).get(group_id) or {}
            if not authorization_id or authorization_id != grant.get("authorization_id"):
                raise OrchestratorError(
                    "ERR_CRITERIA_WITHDRAWAL_UNAUTHORIZED", "撤回未绑定当前组授权。")
            request = entry.get("request") if isinstance(entry.get("request"), dict) else {}
            task_id = str(request.get("task_id") or "")
            ac_id = str(request.get("ac_id") or "")
            if not task_id or not ac_id:
                raise OrchestratorError("ERR_CRITERIA_WITHDRAWAL_INVALID", "CCR 缺少任务或验收项。")
            withdrawal_id = str(uuid4())
            at = utc_now_iso()
            advanced = apply_withdrawal_plan(
                plan, withdrawal_id=withdrawal_id, withdraws_change_id=request_id,
                task_id=task_id, group_id=group_id, ac_id=ac_id,
                authorization_id=authorization_id, at=at, actor=actor,
                signature=signature, reason=reason,
                expected_previous_plan_sha256=plan["plan_sha256"],
                expected_previous_basis_sha256=acceptance["acceptance_basis_sha256"])
            change_entry = advanced["acceptance"]["acceptance_basis"][
                "acceptance_contract"]["change_log"][-1]
            state.setdefault("acceptance_plan_history", {})[plan["plan_sha256"]] = plan
            state["plan"].update(published_plan=advanced, revision_seq=advanced["plan_version"])
            self._release_group_budget_reservation(session, state, group_id)
            grant.update(status="REWORK_REQUESTED", rework_task_ids=[task_id],
                         criteria_change_id=withdrawal_id)
            grant.pop("pending_event", None)
            state.setdefault("pending_deliveries", {}).pop(group_id, None)
            task = session.tasks.get(task_id)
            if task is not None:
                task.state = TaskStatus.FAILED
            withdrawal_record = {
                **change_entry,
                "plan_sha256_after": advanced["plan_sha256"],
                "acceptance_basis_sha256_after":
                    advanced["acceptance"]["acceptance_basis_sha256"],
                "authority": "human_signed",
            }
            entry.update(status="WITHDRAWN", withdrawal=withdrawal_record)
            state.setdefault("criteria_change_withdrawals", {})[withdrawal_id] = withdrawal_record
            self._save_e1_e8_state(project_id, state)
            self.store.save_session(session)
            self._emit(session, "CRITERIA_CHANGE_WITHDRAWN", payload={
                "request_id": request_id, "withdrawal_id": withdrawal_id,
                "actor": change_entry["actor"], "group_id": group_id,
                "authorization_id": authorization_id,
                "plan_sha256": advanced["plan_sha256"],
                "acceptance_basis_sha256":
                    advanced["acceptance"]["acceptance_basis_sha256"],
                "human_signed": True,
            })
            return {
                "request_id": request_id, "status": "WITHDRAWN",
                "withdrawal": withdrawal_record,
                "plan_sha256": advanced["plan_sha256"],
                "plan_version": advanced["plan_version"],
                "acceptance_basis_sha256":
                    advanced["acceptance"]["acceptance_basis_sha256"],
            }

    def reject_criteria_change(self, project_id: str, request_id: str, actor: str, reason: str) -> Dict[str, Any]:
        if not actor or not reason:
            raise OrchestratorError("ERR_SCHEMA_INVALID", "CCR 裁决需要签名和理由。")
        with self._lock:
            session = self._load_session(project_id)
            state = self._load_e1_e8_state(session)
            entry = (state.get("criteria_change_requests") or {}).get(request_id)
            if entry is None:
                raise OrchestratorError("ERR_SCHEMA_INVALID", "找不到此 CCR。")
            prior = entry.get("decision")
            if entry.get("status") == "APPROVED":
                raise OrchestratorError("ERR_EXEC_CONFLICT", "已生效的调标须走版本化撤回。")
            if prior and (prior["actor"], prior["reason"]) != (actor, reason):
                raise OrchestratorError("ERR_EXEC_CONFLICT", "CCR 已有其他决议。")
            decision = prior or {"request_id": request_id, "group_id": entry["group_id"],
                                 "authorization_id": entry["authorization_id"],
                                 "request_sha256": entry["request_sha256"],
                                 "actor": actor, "reason": reason, "decided_at": utc_now_iso()}
            entry.update(status="REJECTED", decision=decision)
            self._save_e1_e8_state(project_id, state)
            # Retrying the same decision resends the same immutable content.
            self._send_execution_control(
                project_id, session.spec_version, action="REJECT_CRITERIA_CHANGE",
                decided_by=actor, reason=reason, attachment={"criteria_change_decision": decision})
            return entry

    def _project_l3_completion(
        self, project_id: str, session: SessionState, state: Dict[str, Any],
        integration: Dict[str, Any], qa: Optional[Dict[str, Any]],
        summary: Dict[str, Any], now_iso: str,
    ) -> Dict[str, Any]:
        """把 L3 完成态投影回 L2（只读投影 + 报告引用，L3 报告为完成权威）。"""
        integ_state = str(integration.get("state") or "")
        target = (ProjectState.RELEASED if integ_state == "RELEASED"
                  else ProjectState.AWAITING_RELEASE)
        delivery = integration.get("final_delivery") \
            if isinstance(integration.get("final_delivery"), dict) else {}
        full_report = delivery.get("qa_final_report") \
            if isinstance(delivery.get("qa_final_report"), dict) else {}
        qa = qa or {}
        head_commit = qa.get("head_commit") or full_report.get("head_commit") \
            or integration.get("head_commit")
        head_tree = qa.get("head_tree") or full_report.get("head_tree") \
            or integration.get("head_tree")
        evidence = full_report.get("acceptance_evidence") \
            if isinstance(full_report.get("acceptance_evidence"), dict) else {}
        acceptance_evidence = {
            "plan_sha256": qa.get("plan_sha256") or full_report.get("plan_sha256")
                           or evidence.get("plan_sha256"),
            "acceptance_basis_sha256": qa.get("acceptance_basis_sha256")
                or full_report.get("acceptance_basis_sha256")
                or evidence.get("acceptance_basis_sha256"),
            "check_config_sha256": qa.get("check_config_sha256")
                or evidence.get("check_config_sha256"),
            "check_version": qa.get("check_version") or full_report.get("check_version")
                             or evidence.get("check_version"),
            "legacy_plan": evidence.get("legacy_plan"),
        }
        local_evidence = published_acceptance_evidence(
            ((state.get("plan") or {}).get("published_plan")))
        if local_evidence:
            acceptance_evidence["local_plan_sha256"] = local_evidence.get("plan_sha256")
            acceptance_evidence["local_acceptance_basis_sha256"] = \
                local_evidence.get("acceptance_basis_sha256")
            acceptance_evidence["acceptance_basis_matches_local_plan"] = bool(
                acceptance_evidence["acceptance_basis_sha256"]
                and acceptance_evidence["acceptance_basis_sha256"]
                == local_evidence.get("acceptance_basis_sha256"))
        dedup = stable_json_sha256({
            "state": integ_state, "head_commit": head_commit, "head_tree": head_tree,
            "verified_at": qa.get("verified_at") or full_report.get("verified_at"),
            "rework_generation": qa.get("rework_generation")
                                 if qa.get("rework_generation") is not None
                                 else full_report.get("rework_generation"),
            "release_tag": delivery.get("release_tag"),
            "acceptance_basis_sha256": acceptance_evidence["acceptance_basis_sha256"],
        })
        previous = state.get("l3_completion") \
            if isinstance(state.get("l3_completion"), dict) else {}
        if previous.get("dedup") == dedup and session.project_state == target:
            state["l3_integration"] = {**summary, "qa_final_passed": True,
                                       "completion_projected": True}
            return {"changed": False, "failed": False, "completed": True,
                    "state": integ_state, "qa_final_passed": True,
                    "project_state": session.project_state.value, "dedup": dedup}
        eligible = (ProjectState.RUNNING, ProjectState.PAUSED, ProjectState.QA_FAILED,
                    ProjectState.AWAITING_RELEASE, ProjectState.RELEASED)
        ignored_reason = None
        if session.project_state not in eligible:
            # 人工终态/增量中（BLOCKED/APPLYING_DELTA 等）：只记录投影不抢状态。
            ignored_reason = "l2_state_" + session.project_state.value
        elif session.project_state == ProjectState.RELEASED and target != ProjectState.RELEASED:
            ignored_reason = "l2_already_released"
        if ignored_reason:
            return {"changed": False, "state": integ_state, "ignored_reason": ignored_reason,
                    "project_state": session.project_state.value}
        # A0b-1 (v2.4 R4-4 & R5-5): mandatory L2 local independent re-run of HARD
        # replay_scenario seams before projecting RELEASED when seam checkpoints exist.
        local_pub = (state.get("plan") or {}).get("published_plan") or {}
        local_basis = ((local_pub.get("acceptance") or {}).get("acceptance_basis") or {})
        has_local_seams = bool(local_pub.get("seam_checkpoints") or local_basis.get("seam_checkpoints") or local_basis.get("seam_contract"))
        if target == ProjectState.RELEASED and has_local_seams:
            l3_receipts = (integration.get("seam_receipts") or delivery.get("seam_receipts")
                           or qa.get("seam_receipts") or full_report.get("seam_receipts") or [])
            harness = getattr(getattr(session, "tech_profile", None), "runtime_harness", None) or {}
            rerun_ok, rerun_err_code, rerun_detail = l2_independent_rerun_hard_replay_seams(
                project_id=project_id,
                spec_version=session.spec_version,
                delivery={**delivery, "head_tree": head_tree or delivery.get("head_tree")},
                published_plan=local_pub,
                l3_seam_receipts=l3_receipts,
                session=session,
                bundle=self._get_bundle(session),
                replay_cmd=str(harness.get("scenario_replay") or "").strip() or None,
                blob_store=getattr(self.channel, "blob_store", None),
            )
            if not rerun_ok:
                state["l2_seam_rerun_disagreement"] = {
                    "at": now_iso,
                    "error_code": rerun_err_code,
                    "detail": rerun_detail,
                }
                self._emit(session, "L2_SEAM_RERUN_DISAGREEMENT", payload={
                    "error_code": rerun_err_code,
                    "detail": rerun_detail,
                })
                self._save_e1_e8_state(project_id, state)
                return {
                    "changed": False,
                    "failed": True,
                    "rejected": True,
                    "error_code": rerun_err_code,
                    "detail": rerun_detail,
                    "project_state": session.project_state.value,
                }
            state["l2_seam_rerun_passed"] = {
                "at": now_iso,
                "checked_checkpoints": rerun_detail.get("checked_checkpoints") or [],
            }
        report_payload = {
            **full_report,
            "schema_version": full_report.get("schema_version") or qa.get("schema_version"),
            "project_id": project_id,
            "spec_version": session.spec_version,
            "head_commit": head_commit,
            "head_tree": head_tree,
            "passed": True,
            "release_eligible": qa.get("release_eligible",
                                       full_report.get("release_eligible")),
            "verification_mode": qa.get("verification_mode")
                                 or full_report.get("verification_mode"),
            "blocking_reasons": list(qa.get("blocking_reasons")
                                     or full_report.get("blocking_reasons") or []),
            "release_blockers": list(qa.get("release_blockers")
                                     or full_report.get("release_blockers") or []),
            "verified_at": qa.get("verified_at") or full_report.get("verified_at"),
            "source": "l3_execution_snapshot",
            "integration_state": integ_state,
            "release_tag": delivery.get("release_tag"),
            "acceptance_evidence": acceptance_evidence,
            "acceptance_basis_sha256": acceptance_evidence["acceptance_basis_sha256"],
            "plan_sha256": acceptance_evidence["plan_sha256"],
        }
        report_ref = self.store.write_evidence_json(
            project_id, "QA_FINAL_REPORT",
            f"qa_final_{session.spec_version}_{dedup[:12]}.json", report_payload)
        projection: Dict[str, Any] = {
            "passed": True,
            "completed": True,
            "source": "l3_execution_snapshot",
            "integration_state": integ_state,
            "project_state": target.value,
            "report_ref": report_ref,
            "head_commit": head_commit,
            "head_tree": head_tree,
            "verified_at": report_payload["verified_at"],
            "rework_generation": qa.get("rework_generation")
                                 if qa.get("rework_generation") is not None
                                 else full_report.get("rework_generation"),
            "release_tag": delivery.get("release_tag"),
            "acceptance_evidence": acceptance_evidence,
            "acceptance_basis_sha256": acceptance_evidence["acceptance_basis_sha256"],
            "plan_sha256": acceptance_evidence["plan_sha256"],
            "dedup": dedup,
            "synced_at": now_iso,
        }
        if previous and previous.get("dedup") != dedup:
            state.setdefault("l3_completion_history", []).append(previous)
        state["l3_completion"] = projection
        state["qa_final"] = {**projection, "blocking_reasons": []}
        state["l3_integration"] = {**summary, "qa_final_passed": True,
                                   "completion_projected": True,
                                   "l3_completion": projection}
        state.pop("qa_final_failure", None)
        # 状态链逐级走 FSM：PAUSED->RUNNING->AWAITING_RELEASE->RELEASED。
        chain = []
        if session.project_state == ProjectState.PAUSED:
            chain.append(ProjectState.RUNNING)
        if target in (ProjectState.AWAITING_RELEASE, ProjectState.RELEASED) \
                and session.project_state != ProjectState.AWAITING_RELEASE \
                and session.project_state != ProjectState.RELEASED:
            chain.append(ProjectState.AWAITING_RELEASE)
        if target == ProjectState.RELEASED \
                and session.project_state != ProjectState.RELEASED:
            chain.append(ProjectState.RELEASED)
        for step in chain:
            session.project_state = transition_project_state(session.project_state, step)
        qa_task = session.tasks.get("QA-FINAL")
        if qa_task is not None:
            qa_task.state = TaskStatus.SUCCEEDED
            if head_commit:
                qa_task.last_commit = head_commit
        session.qa_final_report_ref = report_ref
        self.store.save_session(session)
        self._save_e1_e8_state(project_id, state)
        self._emit(session, "QA_FINAL_PASSED", task_id="QA-FINAL", payload={
            "passed": True, "source": "l3_execution_snapshot",
            "integration_state": integ_state,
            "project_state": session.project_state.value,
            "report_ref": report_ref, "head_commit": head_commit,
            "acceptance_basis_sha256": acceptance_evidence["acceptance_basis_sha256"],
            "plan_sha256": acceptance_evidence["plan_sha256"],
        })
        self._emit(session, "PROJECT_STATE_CHANGED", payload={
            "project_state": session.project_state.value,
            "reason": "l3_qa_final_passed" if target == ProjectState.AWAITING_RELEASE
                      else "l3_released",
            "source": "l3_execution_snapshot",
        })
        return {"changed": True, "failed": False, "completed": True,
                "state": integ_state, "qa_final_passed": True,
                "project_state": session.project_state.value,
                "report_ref": report_ref, "dedup": dedup}

    PROJECTION_RECOVERY_LIMIT = 2

    @staticmethod
    def _projection_artifacts_digest(group):
        items = group.get("items") if isinstance(group.get("items"), dict) else {}
        snapshot = {}
        for tid, item in sorted(items.items()):
            versions = item.get("versions") if isinstance(item, dict) else None
            last = versions[-1] if isinstance(versions, list) and versions else {}
            snapshot[tid] = (last or {}).get("sha256") if isinstance(last, dict) else None
        return stable_json_sha256(snapshot), set(items)

    def _projection_receipt_verified(self, gid, grant, snap_group, state):
        """Validate an upstream receipt with existing receipt audit; return (changed, valid, digest)."""
        delivery = snap_group.get("delivery") if isinstance(snap_group.get("delivery"), dict) else {}
        receipt = snap_group.get("upstream_receipt") or delivery.get("merge_audit_receipt")
        evidence = (snap_group.get("upstream_receipt_evidence")
                    or delivery.get("verification_evidence"))
        if not isinstance(receipt, dict):
            return False, False, None
        try:
            audit = validate_merge_audit_receipt(
                receipt,
                group_id=gid,
                authorization_id=str(receipt.get("authorization_id") or grant.get("authorization_id") or ""),
                revision_seq=receipt.get("revision_seq"),
                task_ids=receipt.get("task_ids") or grant.get("task_ids") or [],
                verification_evidence=evidence,
            )
        except Exception:
            return False, False, None
        if not audit.get("valid"):
            return False, False, None
        digest = stable_json_sha256(audit["receipt"])
        previous = (state.get("l3_projection_receipts") or {}).get(gid)
        return digest != previous, True, digest

    def _recover_l3_projection_issues(self, session, state, issues, snap_groups, snap, now_iso):
        """检测→告警→限次自动恢复→审计；越界或超限升级人工。"""
        result = {"changed": False, "audit": [], "redispatch_groups": []}
        alerts = state.setdefault("l3_projection_alerts", {})
        baselines = state.setdefault("l3_projection_baselines", {})
        attempts = state.setdefault("projection_recovery_attempts", {})
        escalations = state.setdefault("projection_escalations", {})
        audit_log = state.setdefault("projection_recovery_audit", [])
        receipts = state.setdefault("l3_projection_receipts", {})
        for gid, issue in sorted((issues or {}).items()):
            reason = str(issue.get("reason") or "")
            key = f"{gid}:{reason}"
            alert_marker = stable_json_sha256(issue)
            if (alerts.get(key) or {}).get("marker") != alert_marker:
                alerts[key] = {"group_id": gid, "reason": reason, "marker": alert_marker,
                               "at": now_iso, "issue": deepcopy(issue)}
                result["changed"] = True
                try:
                    self._emit(session, "L3_PROJECTION_ISSUE_DETECTED", payload={
                        "group_id": gid, "issue": deepcopy(issue), "key": key})
                except Exception as exc:
                    logger.warning("Failed to emit L3_PROJECTION_ISSUE_DETECTED [group=%s]: %s", gid, exc)
            grant = (state.get("dispatched") or {}).get(gid)
            snap_group = snap_groups.get(gid) if isinstance(snap_groups, dict) else None
            if not isinstance(grant, dict) or not isinstance(snap_group, dict):
                continue
            if (grant.get("projection_escalations") or {}).get(key):
                continue
            count = int(attempts.get(key, 0))
            if count >= self.PROJECTION_RECOVERY_LIMIT:
                escalations[key] = {
                    "group_id": gid, "reason": reason, "attempts": count,
                    "escalated_at": now_iso, "human_required": True,
                    "action": "suspended_pending_human",
                }
                grant.setdefault("projection_escalations", {})[key] = deepcopy(escalations[key])
                result["changed"] = True
                try:
                    self._emit(session, "L3_PROJECTION_ESCALATED", payload=escalations[key])
                except Exception as exc:
                    logger.warning("Failed to emit L3_PROJECTION_ESCALATED [group=%s]: %s", gid, exc)
                continue
            artifacts_digest, task_ids = self._projection_artifacts_digest(snap_group)
            baseline = baselines.get(gid)
            if baseline is None:
                baselines[gid] = {"artifacts_sha256": artifacts_digest,
                                  "task_ids": sorted(task_ids), "recorded_at": now_iso}
                artifacts_unchanged = not (snap_group.get("delivery") or {})
                result["changed"] = True
            else:
                artifacts_unchanged = baseline.get("artifacts_sha256") == artifacts_digest
            expected_tasks = {str(t) for t in (grant.get("task_ids") or [])}
            scope_unchanged = bool(expected_tasks) and set(task_ids) == expected_tasks
            action = None
            before = deepcopy(issue)
            escalated_reason = None
            if reason == "activation_not_projected":
                delivery = snap_group.get("delivery") or {}
                receipt = grant.get("receipt") if isinstance(grant.get("receipt"), dict) else {}
                activation_approved = (receipt.get("verdict") == "TECH_ACCEPTED"
                                       and bool(grant.get("approved_by") or grant.get("activated_at")))
                if (delivery.get("status") == "MILESTONE_ACTIVE" and scope_unchanged
                        and activation_approved):
                    action = "project_activation"
                    before_status = grant.get("status")
                    grant.update(status="MILESTONE_ACTIVE", rejected_at=None)
                    grant["activation_projection"] = {
                        "package_sha256": delivery.get("package_sha256"),
                        "milestone_id": delivery.get("milestone_id"),
                        "projected_at": now_iso,
                        "source": "l3_projection_snapshot",
                    }
                    before = {"status": before_status, **before}
                elif not activation_approved:
                    escalated_reason = "activation_requires_e8_human_activation"
                else:
                    escalated_reason = "activation_projection_out_of_bounds"
            elif reason in {"authorization_drift", "upstream_receipt_drift"}:
                changed, valid, digest = self._projection_receipt_verified(
                    gid, grant, snap_group, state)
                if not valid:
                    escalated_reason = "upstream_receipt_unverifiable"
                elif not changed:
                    escalated_reason = "upstream_receipt_unchanged"
                elif not artifacts_unchanged:
                    escalated_reason = "artifacts_changed"
                elif not scope_unchanged:
                    escalated_reason = "authorization_scope_changed"
                else:
                    action = "resign_or_redispatch_same_scope"
                    receipts[gid] = digest
                    before = {"status": grant.get("status"),
                              "authorization_id": grant.get("authorization_id"),
                              "task_ids": sorted(expected_tasks)}
                    grant.update(status="REWORK_REQUESTED",
                                 rework_task_ids=sorted(expected_tasks),
                                 projection_resign_reason=reason)
                    grant.pop("pending_event", None)
                    state.setdefault("pending_deliveries", {}).pop(gid, None)
                    self._release_group_budget_reservation(session, state, gid)
                    for _tid in expected_tasks:
                        _t = session.tasks.get(_tid)
                        if _t is not None and _t.state in (TaskStatus.RUNNING, TaskStatus.WAITING_VERIFY):
                            _t.state = TaskStatus.FAILED
                    self.store.save_session(session)
                    grants = grant.setdefault("projection_recovery", {})
                    grants[key] = {"action": action, "at": now_iso,
                                   "actor": "system_auto_recovery"}
                    result["redispatch_groups"].append(gid)
            elif reason == "baseline_drift":
                changed, valid, digest = self._projection_receipt_verified(
                    gid, grant, snap_group, state)
                if valid and changed and artifacts_unchanged and scope_unchanged:
                    action = "auto_rebind_projection_baseline"
                    receipts[gid] = digest
                    before = {"baseline_sha256": grant.get("baseline_sha256")}
                    grant["baseline_sha256"] = stable_json_sha256({
                        "plan_sha256": (snap.get("plan") or {}).get("graph_sha256"),
                        "group_id": gid, "artifacts_sha256": artifacts_digest})
                    grant["baseline_auto_rebound"] = {"at": now_iso,
                                                      "source": "upstream_receipt_verified"}
                else:
                    escalated_reason = ("artifacts_changed" if not artifacts_unchanged
                                        else "scope_changed" if not scope_unchanged
                                        else "upstream_receipt_unverifiable_or_unchanged")
            else:
                escalated_reason = "unhandled_projection_issue"
            if action is None and escalated_reason:
                record = {
                    "group_id": gid, "reason": reason, "attempt": count,
                    "escalated_at": now_iso, "human_required": True,
                    "action": "escalate_human", "detail": escalated_reason,
                    "actor": "system_auto_recovery",
                }
                escalations[key] = record
                grant.setdefault("projection_escalations", {})[key] = deepcopy(record)
                audit_log.append(record)
                result["audit"].append(record)
                result["changed"] = True
                try:
                    self._emit(session, "L3_PROJECTION_ESCALATED", payload=record)
                except Exception as exc:
                    logger.warning("Failed to emit L3_PROJECTION_ESCALATED [group=%s]: %s", gid, exc)
                continue
            if action is None:
                continue
            attempts[key] = count + 1
            record = {
                "group_id": gid, "reason": reason, "attempt": count + 1,
                "action": action, "actor": "system_auto_recovery",
                "at": now_iso, "before": before,
                "after": {"reason": reason, "artifacts_sha256": artifacts_digest},
                "issue_key": key,
            }
            audit_log.append(record)
            result["audit"].append(record)
            result["changed"] = True
            try:
                self._emit(session, "L3_PROJECTION_AUTO_RECOVERED", payload=record)
            except Exception as exc:
                logger.warning("Failed to emit L3_PROJECTION_AUTO_RECOVERED [group=%s]: %s", gid, exc)
        return result

    def _sync_l3_integration_qa_state(
        self, project_id: str, session: SessionState, state: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        """L2-6 + P0 完成权威: integration_owner=execution 时以 L3 终检报告为准同步 L2 状态。

        HTTP 提供只读快照，共享目录使用有序签名回执；不可达或旧执行层返回 None。
        不改变 sync 的既有结果。失败：L3 QA-FINAL FAILED 回流 COLLECTING/REWORK 时把
        L2 从 RUNNING/PAUSED 转入 QA_FAILED 并产生人工升级事件；同一失败（dedup 相同）
        只升级一次，人工 resume/G2 后记为已确认（ack），新失败轮次才再触发。
        完成：L3 passed 且进入 AWAITING_TOTAL_ACCEPTANCE 时把 L2 投影为
        AWAITING_RELEASE，L3 RELEASED 时投影为 RELEASED，并保存只读完成投影
        （state["l3_completion"]）与 QA-FINAL 报告引用（evidence 文件 +
        session.qa_final_report_ref），含 acceptance_basis 证据与本地发布计划
        的一致性标记——正式路径不再等待 legacy run_qa_final 的 AWAITING_RELEASE。
        仅 passed=True 但 L3 仍 COLLECTING（未达完成态）不投影，避免假完成。
        """
        if self.integration_owner != "execution":
            return None
        request = getattr(self.channel, "_request", None)
        if callable(request) and getattr(self.channel, "mode", "") == "http":
            try:
                snap = request("GET", f"/projects/{project_id}/execution")
            except Exception:
                return None
        else:
            snap = state.get("last_l3_integration_receipt")
        if not isinstance(snap, dict):
            return None
        if str(snap.get("spec_version") or "") != str(session.spec_version):
            return None
        if snap.get("project_id", project_id) != project_id:
            return None
        integration = snap.get("integration") if isinstance(snap.get("integration"), dict) else {}
        if not integration:
            return None
        owner = str(integration.get("owner") or snap.get("integration_owner") or "").strip().lower()
        if owner != "execution":
            return None
        qa = integration.get("qa_final") if isinstance(integration.get("qa_final"), dict) else None
        integ_state = str(integration.get("state") or "")
        now_iso = utc_now_iso()
        summary: Dict[str, Any] = {
            "owner": owner,
            "state": integ_state,
            "head_commit": integration.get("head_commit"),
            "head_commit_short": integration.get("head_commit_short"),
            "head_tree": integration.get("head_tree"),
            "synced_at": now_iso,
            "qa_final": qa,
            "spec_version": session.spec_version,
        }
        if integration.get("head_tree"):
            state["last_authoritative_head_tree"] = str(integration["head_tree"])
        published = (state.get("plan") or {}).get("published_plan")
        local = published_acceptance_evidence(published) or {}
        generation = (qa or {}).get("rework_generation")
        verified_at = (qa or {}).get("verified_at")
        previous = state.get("l3_qa_cursor") or {}
        projected = state.get("l3_completion") or {}
        plan_sha = ((snap.get("plan") or {}).get("graph_sha256"))
        current_generation = integration.get("rework_generation")
        projection_issues = {}
        snap_groups = snap.get("groups") if isinstance(snap.get("groups"), dict) else {}
        for gid, group in snap_groups.items():
            if not isinstance(group, dict):
                continue
            grant = state["dispatched"].get(gid) or {}
            delivery = group.get("delivery") or {}
            observed_auth = (group.get("manifest") or {}).get("authorization_id")
            expected_auth = grant.get("authorization_id")
            if expected_auth and observed_auth and expected_auth != observed_auth:
                projection_issues[gid] = {"reason": "authorization_drift",
                                          "expected_authorization_id": expected_auth,
                                          "observed_authorization_id": observed_auth}
            elif delivery.get("status") == "MILESTONE_ACTIVE" and grant.get("status") != "MILESTONE_ACTIVE":
                projection_issues[gid] = {"reason": "activation_not_projected",
                                          "package_sha256": delivery.get("package_sha256")}
            elif group.get("authorization_blocker"):
                projection_issues[gid] = {"reason": group["authorization_blocker"]}
        state["l3_projection_issues"] = projection_issues
        recovery = self._recover_l3_projection_issues(
            session, state, projection_issues, snap_groups, snap, now_iso)
        if recovery.get("changed"):
            self._save_e1_e8_state(project_id, state)
        if recovery.get("redispatch_groups"):
            summary["recovery_redispatch_groups"] = recovery["redispatch_groups"]
        if recovery.get("audit"):
            summary["projection_recovery"] = recovery["audit"]
        _recovery_meta = {
            "projection_recovery": list(summary.get("projection_recovery") or []),
            "recovery_redispatch_groups": list(summary.get("recovery_redispatch_groups") or []),
        }
        if approved_scenario_files(published) is not None:
            if plan_sha != local.get("plan_sha256"):
                return {"changed": False, "state": integ_state, "ignored_reason": "execution_plan_drift",
                        "expected_plan_sha256": local.get("plan_sha256"), "observed_plan_sha256": plan_sha,
                        **_recovery_meta}
            projection_identity = state.get("l3_reconciliation") or {}
            if (projection_identity.get("plan_sha256") == plan_sha
                    and type(current_generation) is int
                    and current_generation < projection_identity["generation"]):
                return {"changed": False, "state": integ_state, "ignored_reason": "stale_execution_snapshot",
                        **_recovery_meta}
            if type(current_generation) is int:
                state["l3_reconciliation"] = {"plan_sha256": plan_sha, "generation": current_generation}
        if (session.project_state == ProjectState.AWAITING_RELEASE
                and integ_state in {"REWORK", "COLLECTING", "QA_FINAL_RUNNING"}
                and approved_scenario_files(published) is not None
                and plan_sha == projected.get("plan_sha256") == local.get("plan_sha256")
                and type(current_generation) is int
                and current_generation > projected.get("rework_generation", current_generation)):
            state.setdefault("l3_completion_history", []).append(projected)
            state.pop("l3_completion", None)
            state.pop("qa_final", None)
            session.qa_final_report_ref = None
            session.tasks["QA-FINAL"].state = TaskStatus.PENDING
            session.project_state = transition_project_state(session.project_state, ProjectState.RUNNING)
            self.store.save_session(session)
            state["l3_integration"] = summary
            self._emit(session, "PROJECT_STATE_CHANGED", payload={
                "project_state": session.project_state.value, "reason": "l3_release_rework"})
            if qa is None or generation != current_generation:
                return {"changed": True, "failed": False, "state": integ_state,
                        "project_state": session.project_state.value, **_recovery_meta}
        # P1-2: reject_total 打回事件作为一等状态同步到 L2 dispatched
        # （REWORK_REQUESTED + rework 记录），判据见 apply_l3_rework_sync。
        # 同步结果记入 state["l3_rework_sync"] 并发事件，sync_execution
        # 据此在锁外自动重派被打回组，不再靠人工发现后手动 dispatch。
        _rework_transitions = apply_l3_rework_sync(
            state["dispatched"],
            snap_groups,
            integration_state=integ_state,
            rework_generation=current_generation,
            synced_at=now_iso,
        )
        if _rework_transitions:
            for _tr in _rework_transitions:
                for _tid in _tr["task_ids"]:
                    if _tid in session.tasks:
                        session.tasks[_tid].state = TaskStatus.FAILED
                self._emit(session, "GROUP_REWORK_SYNCED", payload={
                    "group_id": _tr["group_id"],
                    "task_ids": _tr["task_ids"],
                    "previous_status": _tr["previous_status"],
                    "integration_state": integ_state,
                    "rework_generation": current_generation
                    if type(current_generation) is int else None,
                    "source": "l3_reject_total",
                })
            state["l3_rework_sync"] = {
                "groups": [t["group_id"] for t in _rework_transitions],
                "transitions": _rework_transitions,
                "integration_state": integ_state,
                "rework_generation": current_generation
                if type(current_generation) is int else None,
                "synced_at": now_iso,
            }
            summary["rework_groups"] = [t["group_id"] for t in _rework_transitions]
            self.store.save_session(session)
            self._save_e1_e8_state(project_id, state)
        ignored = None
        if (qa is None or qa.get("verification_mode") != "real"
                or approved_scenario_files(published) is None):
            ignored = "formal_qa_report_required"
        elif not self.is_mock_mode() and local.get("check_config_sha256") != build_project_check_config(
                session, self._get_bundle(session), self.config, self.base_dir)["config_sha256"]:
            ignored = "check_config_drift"
        elif (any(qa.get(key) != local.get(key) for key in (
                    "plan_sha256", "plan_version", "acceptance_basis_sha256", "check_config_sha256"))
                or local.get("handoff_sha256") != session.canonical_sha256
                or qa.get("head_commit") != integration.get("head_commit")
                or qa.get("head_tree") != integration.get("head_tree")
                or type(generation) is not int or generation != qa.get("current_rework_generation")
                or generation != current_generation
                or not verified_at):
            ignored = "qa_evidence_drift"
        elif (previous.get("plan_sha256") == local["plan_sha256"]
                and (generation, verified_at) < (previous["generation"], previous["verified_at"])):
            ignored = "stale_qa_report"
        elif qa.get("passed") is True and integ_state in ("AWAITING_TOTAL_ACCEPTANCE", "RELEASED"):
            delivery = integration.get("final_delivery") or {}
            full_report = delivery.get("qa_final_report") or {}
            release_receipt = delivery.get("release_receipt") or {}
            if (qa.get("release_eligible") is not True or full_report.get("passed") is not True
                    or any(full_report.get(key) != qa.get(key) for key in (
                        "plan_sha256", "acceptance_basis_sha256", "head_commit", "head_tree",
                        "rework_generation", "verified_at"))
                    or (integ_state == "RELEASED" and (
                        not delivery.get("release_tag")
                        or delivery["release_tag"] != release_receipt.get("release_tag")
                        or release_receipt.get("qa_final_sha256") != stable_json_sha256(full_report)
                        or any(release_receipt.get(key) != qa.get(key) for key in (
                            "plan_sha256", "acceptance_basis_sha256", "head_commit", "head_tree",
                            "rework_generation"))))):
                ignored = "completion_receipt_invalid"
        if ignored:
            return {"changed": False, "state": integ_state, "ignored_reason": ignored, **_recovery_meta}
        state["l3_qa_cursor"] = {"plan_sha256": local["plan_sha256"], "generation": generation,
                                 "verified_at": verified_at}
        if qa is None or qa.get("passed") is not False:
            # P0 完成态回写：passed + L3 完成态（待总验收/已发布）才投影，
            # 单纯 passed 但仍 COLLECTING 保持旧行为（不假完成）。
            if integ_state in ("AWAITING_TOTAL_ACCEPTANCE", "RELEASED") and qa.get("passed") is True:
                _comp = self._project_l3_completion(
                    project_id, session, state, integration, qa, summary, now_iso)
                if isinstance(_comp, dict):
                    return {**_comp, **_recovery_meta}
                return _comp
            state["l3_integration"] = {
                **summary,
                "qa_final_passed": qa.get("passed") if isinstance(qa, dict) else None,
            }
            return {
                "changed": False,
                "failed": False,
                "state": integ_state,
                "qa_final_passed": qa.get("passed") if isinstance(qa, dict) else None,
                **_recovery_meta,
            }

        blocking = [str(x) for x in (qa.get("blocking_reasons") or [])]
        dedup = stable_json_sha256(
            {
                "state": integ_state,
                "head_commit": qa.get("head_commit") or integration.get("head_commit"),
                "head_tree": qa.get("head_tree") or integration.get("head_tree"),
                "verified_at": qa.get("verified_at"),
                "rework_generation": qa.get("rework_generation"),
                "blocking": blocking,
                "release_blockers": list(qa.get("release_blockers") or []),
            }
        )
        # 人工已对“同一失败”做过 resume/G2：不把人工恢复后的 RUNNING/PAUSED 立即打回 QA_FAILED。
        if session.project_state in (ProjectState.RUNNING, ProjectState.PAUSED) and state.get("l3_qa_failure_ack") == dedup:
            state["l3_integration"] = {**summary, "qa_final_failed": True, "acknowledged": True}
            return {
                "changed": False,
                "failed": True,
                "state": integ_state,
                "qa_final_passed": False,
                "acknowledged": True,
                **_recovery_meta,
            }
        if session.project_state == ProjectState.QA_FAILED and state.get("l3_qa_failure_notified") == dedup:
            state["l3_integration"] = {**summary, "qa_final_failed": True}
            return {"changed": False, "failed": True, "state": integ_state, "qa_final_passed": False, **_recovery_meta}
        if session.project_state == ProjectState.AWAITING_RELEASE and integ_state in {"COLLECTING", "REWORK"}:
            if projected.get("verified_at") and verified_at > projected["verified_at"]:
                state.setdefault("l3_completion_history", []).append(projected)
                state.pop("l3_completion", None)
                session.qa_final_report_ref = None
                session.project_state = transition_project_state(session.project_state, ProjectState.RUNNING)
        if session.project_state not in (ProjectState.RUNNING, ProjectState.PAUSED, ProjectState.QA_FAILED):
            # 已给出人工终态（BLOCKED/RELEASED/AWAITING_RELEASE/APPLYING_DELTA）：只记录证据不改状态。
            state["l3_integration"] = {**summary, "qa_final_failed": True}
            return {
                "changed": False,
                "failed": True,
                "state": integ_state,
                "qa_final_passed": False,
                "ignored_reason": "l2_state_" + session.project_state.value,
                **_recovery_meta,
            }
        if session.project_state != ProjectState.QA_FAILED:
            session.project_state = transition_project_state(session.project_state, ProjectState.QA_FAILED)
        failure_record: Dict[str, Any] = {
            "passed": False,
            "reason": "qa_final_failed_in_execution_plane",
            "detail": (
                "执行层终检（QA-FINAL）未通过，L3 已回流 COLLECTING/返工；"
                "L2 转入 QA_FAILED 等待人工裁定：" + (", ".join(blocking) or "unknown")
            ),
            "source": "l3_execution_snapshot",
            "integration_state": integ_state,
            "report_ref": None,
            "qa_final": qa,
            "blocking_reasons": blocking,
            "release_blockers": list(qa.get("release_blockers") or []),
            "head_commit": qa.get("head_commit") or integration.get("head_commit"),
            "verified_at": qa.get("verified_at"),
            "rework_generation": qa.get("rework_generation"),
            "detected_at": now_iso,
            "project_state": session.project_state.value,
            "requires_human": True,
            "dedup": dedup,
        }
        state["qa_final_failure"] = failure_record
        state["qa_final"] = failure_record
        state["l3_qa_failure_notified"] = dedup
        state["l3_integration"] = {**summary, "qa_final_failed": True}
        escalations = state.get("escalations")
        if not isinstance(escalations, list):
            escalations = []
            state["escalations"] = escalations
        esc = {
            "kind": "qa_final_failure",
            "reason": failure_record["reason"],
            "source": "l3_execution_snapshot",
            "detail": failure_record["detail"],
            "blocking_reasons": blocking,
            "release_blockers": failure_record["release_blockers"],
            "integration_state": integ_state,
            "head_commit": failure_record["head_commit"],
            "verified_at": failure_record["verified_at"],
            "project_state": session.project_state.value,
            "requires_human": True,
            "at": now_iso,
        }
        escalations.append(esc)
        del escalations[:-20]
        state["last_escalation"] = esc
        self.store.save_session(session)
        self._save_e1_e8_state(project_id, state)
        self._emit(
            session,
            "QA_FINAL_FAILED",
            task_id="QA-FINAL",
            payload={
                "passed": False,
                "reason": failure_record["reason"],
                "source": "l3_execution_snapshot",
                "integration_state": integ_state,
                "project_state": session.project_state.value,
                "blocking_reasons": blocking,
                "release_blockers": failure_record["release_blockers"],
                "head_commit": failure_record["head_commit"],
                "verified_at": failure_record["verified_at"],
                "requires_human": True,
            },
        )
        self._emit(
            session,
            "HUMAN_ESCALATION_REQUIRED",
            task_id="QA-FINAL",
            payload={
                "kind": "qa_final_failure",
                "reason": failure_record["reason"],
                "source": "l3_execution_snapshot",
                "detail": failure_record["detail"],
                "integration_state": integ_state,
                "blocking_reasons": blocking,
                "project_state": session.project_state.value,
                "requires_human": True,
            },
        )
        self._emit(
            session,
            "PROJECT_STATE_CHANGED",
            payload={
                "project_state": session.project_state.value,
                "reason": "qa_final_failed",
                "source": "l3_execution_snapshot",
                "requires_human": True,
            },
        )
        return {
            "changed": True,
            "failed": True,
            "state": integ_state,
            "qa_final_passed": False,
            "project_state": session.project_state.value,
            "dedup": dedup,
            **_recovery_meta,
        }

    # ------------------------------------------------------------------
    # L2-6: 返工收敛计划 / 停止落地 / 人工升级事件
    # ------------------------------------------------------------------
    def _plan_rework_convergence(
        self,
        *,
        session: SessionState,
        rec_entry: Dict[str, Any],
        group_entry: Dict[str, Any],
        evidence: Dict[str, Any],
        artifacts: Optional[Dict[str, Any]],
        failure_code: str,
        failed_task_ids: List[str],
        max_attempts: int,
        cfg: Dict[str, int],
        group_id: str,
        now_iso: str,
    ) -> Dict[str, Any]:
        """记录一轮非基础设施类返工拒绝，判定是否停止（轮次上限 / 无进展 / 单任务穷尽）。"""
        max_rounds = int(cfg.get("max_rounds") or DEFAULT_REWORK_MAX_ROUNDS)
        no_progress_rounds = int(cfg.get("no_progress_rounds") or DEFAULT_REWORK_NO_PROGRESS_ROUNDS)
        conv = rec_entry.get("rework_convergence")
        if not isinstance(conv, dict):
            conv = {"round": 0, "history": [], "stall_streak": 0, "stopped": False, "budget_generation": 1}
            rec_entry["rework_convergence"] = conv
        if not isinstance(conv.get("history"), list):
            conv["history"] = []
        failed_sorted = sorted({str(t) for t in (failed_task_ids or []) if str(t)})
        existing_stop = conv.get("stop") if isinstance(conv.get("stop"), dict) else None
        if existing_stop is None and isinstance(rec_entry.get("rework_stop"), dict):
            existing_stop = rec_entry["rework_stop"]
        if conv.get("stopped") or existing_stop is not None:
            # 已停止后重复收到的旧交付不再计数、不再重复升级。
            stop = dict(existing_stop or {})
            stop.setdefault("stop_code", REWORK_STOP_TASK_ATTEMPTS)
            stop.setdefault("reason", "max_attempts")
            stop["already_stopped"] = True
            round_now = int(conv.get("round") or 0)
            return {
                "round": round_now,
                "summary": {
                    "round": round_now,
                    "max_rounds": max_rounds,
                    "no_progress_rounds": no_progress_rounds,
                    "stall_streak": int(conv.get("stall_streak") or 0),
                    "progress": False,
                    "failure_code": failure_code,
                    "failed_task_ids": failed_sorted,
                    "stopped": True,
                    "stop_code": stop.get("stop_code"),
                    "stop_reason": stop.get("reason"),
                    "detail": stop.get("detail"),
                    "already_stopped": True,
                },
                "stop": stop,
                "already_stopped": True,
            }

        round_no = int(conv.get("round") or 0) + 1
        signature = _e8_failure_signature(evidence, failed_sorted, failure_code)
        signature_digest = stable_json_sha256(signature)
        fingerprint = _e8_delivery_file_fingerprint(artifacts, failed_sorted)
        files = fingerprint["files"]
        files_digest = fingerprint["digest"]
        file_scope = fingerprint["scope"]
        prev = conv.get("previous") if isinstance(conv.get("previous"), dict) else None
        prev_files = conv.get("last_files") if isinstance(conv.get("last_files"), dict) else {}
        changed_files: List[str] = []
        if prev is not None:
            changed_files = [
                key for key in sorted(set(files) | set(prev_files))
                if files.get(key) != prev_files.get(key)
            ]
        same_failure = bool(prev is not None and prev.get("signature_digest") == signature_digest)
        same_files = bool(
            prev is not None
            and prev.get("files_digest") == files_digest
            and prev.get("file_scope") == file_scope
        )
        progress = True if prev is None else not (same_failure and same_files)
        prev_streak = int(conv.get("stall_streak") or 0)
        stall_streak = 0 if progress else prev_streak + 1
        existing_failed = [tid for tid in failed_sorted if tid in session.tasks]
        exhausted = bool(existing_failed) and all(
            (session.tasks[tid].attempts_failed + 1) >= max(1, int(max_attempts))
            for tid in existing_failed
        )

        stop: Optional[Dict[str, Any]] = None
        if round_no >= max_rounds:
            stop = {
                "stop_code": REWORK_STOP_ROUNDS_EXHAUSTED,
                "reason": "max_rounds",
                "block_project": True,
                "detail": (
                    f"执行组 {group_id} 返工已达轮次上限 {round_no}/{max_rounds}"
                    f"（失败码 {failure_code or 'unknown'}），停止自动返工并升级人工裁定。"
                ),
            }
        elif stall_streak >= no_progress_rounds:
            stop = {
                "stop_code": REWORK_STOP_NO_PROGRESS,
                "reason": "no_progress",
                "block_project": True,
                "detail": (
                    f"执行组 {group_id} 连续 {stall_streak} 轮返工无实质进展"
                    f"（失败签名与失败任务文件内容均未变化；第 {round_no} 轮，失败码 {failure_code or 'unknown'}），"
                    "停止自动返工并升级人工裁定。"
                ),
            }
        elif exhausted:
            stop = {
                "stop_code": REWORK_STOP_TASK_ATTEMPTS,
                "reason": "max_attempts",
                "block_project": False,
                "detail": (
                    f"执行组 {group_id} 的失败任务已达单任务尝试上限（max_attempts={max_attempts}，"
                    f"第 {round_no} 轮，失败码 {failure_code or 'unknown'}），停止自动返工，等待人工裁定。"
                ),
            }

        history = list(conv.get("history") or [])
        history.append(
            {
                "round": round_no,
                "failure_code": failure_code,
                "failed_task_ids": failed_sorted,
                "signature": signature,
                "signature_digest": signature_digest,
                "files_digest": files_digest,
                "file_scope": file_scope,
                "changed_files": changed_files[:50],
                "changed_files_total": len(changed_files),
                "progress": progress,
                "stall_streak": stall_streak,
                "at": now_iso,
                "stopped": stop is not None,
                "stop_code": (stop or {}).get("stop_code"),
                "stop_reason": (stop or {}).get("reason"),
            }
        )
        conv["history"] = history[-20:]
        conv["round"] = round_no
        conv["stall_streak"] = stall_streak
        conv["max_rounds"] = max_rounds
        conv["no_progress_rounds"] = no_progress_rounds
        conv["previous"] = {
            "signature_digest": signature_digest,
            "files_digest": files_digest,
            "file_scope": file_scope,
        }
        conv["last_files"] = files
        conv["updated_at"] = now_iso

        if stop is not None:
            will_block = bool(stop.get("block_project")) and session.project_state in (
                ProjectState.RUNNING,
                ProjectState.PAUSED,
            )
            stop.update(
                {
                    "block_project": will_block,
                    "project_state": ProjectState.BLOCKED.value if will_block else session.project_state.value,
                    "group_id": group_id,
                    "round": round_no,
                    "max_rounds": max_rounds,
                    "no_progress_rounds": no_progress_rounds,
                    "stall_streak": stall_streak,
                    "failure_code": failure_code,
                    "failed_task_ids": failed_sorted,
                    "task_ids": list(rec_entry.get("task_ids") or group_entry.get("task_ids") or []),
                    "signature_digest": signature_digest,
                    "files_digest": files_digest,
                    "changed_files": changed_files[:50],
                    "changed_files_total": len(changed_files),
                    "at": now_iso,
                    "already_stopped": False,
                }
            )
            conv["stopped"] = True
            conv["stop"] = stop
            rec_entry["rework_stop"] = stop
        else:
            conv["stopped"] = False
            conv.pop("stop", None)
            rec_entry.pop("rework_stop", None)

        return {
            "round": round_no,
            "summary": {
                "round": round_no,
                "max_rounds": max_rounds,
                "no_progress_rounds": no_progress_rounds,
                "stall_streak": stall_streak,
                "progress": progress,
                "failure_code": failure_code,
                "failed_task_ids": failed_sorted,
                "failure_signature_digest": signature_digest,
                "files_digest": files_digest,
                "file_scope": file_scope,
                "changed_files": changed_files[:50],
                "changed_files_total": len(changed_files),
                "stopped": stop is not None,
                "stop_code": (stop or {}).get("stop_code"),
                "stop_reason": (stop or {}).get("reason"),
                "detail": (stop or {}).get("detail") or "",
            },
            "stop": stop,
            "already_stopped": False,
        }

    def _finalize_rework_convergence_stop(
        self,
        project_id: str,
        session: SessionState,
        state: Dict[str, Any],
        group_id: str,
        stop: Dict[str, Any],
        evidence_rel: Optional[str],
    ) -> None:
        """落地停止：BLOCKED 终态（组级停止）、持久升级记录、向 L3 发 PAUSE 意图。"""
        rec = state["dispatched"].get(group_id)
        conv: Any = None
        if isinstance(rec, dict):
            rec.pop("rework_task_ids", None)
            rec.pop("rework_feedback", None)
            conv = rec.get("rework_convergence")
            if isinstance(conv, dict):
                conv["stop"] = stop
                if stop.get("block_project"):
                    conv["project_state"] = ProjectState.BLOCKED.value
            rec["rework_stop"] = stop
        conv_store = state.get("rework_convergence")
        if not isinstance(conv_store, dict):
            conv_store = {}
            state["rework_convergence"] = conv_store
        if isinstance(conv, dict):
            conv_store[group_id] = conv
        elif isinstance(conv_store.get(group_id), dict):
            conv_store[group_id]["stop"] = stop
            if stop.get("block_project"):
                conv_store[group_id]["project_state"] = ProjectState.BLOCKED.value
        if stop.get("block_project") and session.project_state in (ProjectState.RUNNING, ProjectState.PAUSED):
            session.project_state = transition_project_state(session.project_state, ProjectState.BLOCKED)
            stop["project_state"] = session.project_state.value
        escalations = state.get("escalations")
        if not isinstance(escalations, list):
            escalations = []
            state["escalations"] = escalations
        record = {
            "kind": "rework_convergence",
            "group_id": group_id,
            "stop_code": stop.get("stop_code"),
            "reason": stop.get("reason"),
            "detail": stop.get("detail"),
            "round": stop.get("round"),
            "max_rounds": stop.get("max_rounds"),
            "no_progress_rounds": stop.get("no_progress_rounds"),
            "stall_streak": stop.get("stall_streak"),
            "failed_task_ids": list(stop.get("failed_task_ids") or []),
            "project_state": session.project_state.value,
            "evidence_path": evidence_rel,
            "at": stop.get("at") or utc_now_iso(),
            "requires_human": True,
        }
        escalations.append(record)
        del escalations[:-20]
        state["last_escalation"] = record
        if stop.get("block_project"):
            try:
                self._send_execution_control(
                    project_id,
                    session.spec_version,
                    action="PAUSE",
                    reason=f"返工收敛停止[{stop.get('stop_code')}]: {stop.get('detail')}",
                    decided_by="orchestrator",
                )
            except Exception as exc:  # 控制消息发送失败不能回滚已决定的停止状态
                errors = state.get("control_errors")
                if not isinstance(errors, list):
                    errors = []
                    state["control_errors"] = errors
                errors.append(
                    {
                        "at": utc_now_iso(),
                        "action": "PAUSE",
                        "reason": "rework_convergence_stop",
                        "error": self.guard.redact_text(str(exc))[:300],
                    }
                )
                del errors[:-20:]

    def _reset_rework_convergence_budget(self, state: Dict[str, Any], *, group_id: Optional[str] = None) -> bool:
        """人工 resume / G2 retry 后重置收敛预算（保留 history 与 escalations 供审计）。"""
        changed = False
        seen: set = set()
        conv_store = state.get("rework_convergence") if isinstance(state.get("rework_convergence"), dict) else {}
        dispatched = state.get("dispatched") if isinstance(state.get("dispatched"), dict) else {}
        if group_id is not None:
            gids = [group_id]
        else:
            gids = sorted(set(dispatched) | set(conv_store), key=str)
        for gid in gids:
            rec = dispatched.get(gid) if isinstance(dispatched.get(gid), dict) else {}
            for conv in (rec.get("rework_convergence"), conv_store.get(gid)):
                if not isinstance(conv, dict) or id(conv) in seen:
                    continue
                seen.add(id(conv))
                conv["round"] = 0
                conv["stall_streak"] = 0
                conv["stopped"] = False
                conv["budget_generation"] = int(conv.get("budget_generation") or 1) + 1
                conv["resumed_at"] = utc_now_iso()
                for _k in ("stop", "previous", "last_files", "project_state"):
                    conv.pop(_k, None)
                changed = True
            if rec.get("rework_stop") is not None:
                rec.pop("rework_stop", None)
                changed = True
        return changed

    def _emit_rework_convergence_events(
        self, session: SessionState, stop: Dict[str, Any], evidence_rel: Optional[str]
    ) -> None:
        """人工升级事件：返工停止原因、升级请求、BLOCKED 状态迁移（SSE 监听者同样收到）。"""
        payload = {
            "group_id": stop.get("group_id"),
            "stop_code": stop.get("stop_code"),
            "reason": stop.get("reason"),
            "detail": stop.get("detail"),
            "round": stop.get("round"),
            "max_rounds": stop.get("max_rounds"),
            "no_progress_rounds": stop.get("no_progress_rounds"),
            "stall_streak": stop.get("stall_streak"),
            "failure_code": stop.get("failure_code"),
            "failed_task_ids": stop.get("failed_task_ids") or [],
            "signature_digest": stop.get("signature_digest"),
            "files_digest": stop.get("files_digest"),
            "changed_files": stop.get("changed_files") or [],
            "changed_files_total": stop.get("changed_files_total"),
            "project_state": session.project_state.value,
            "requires_human": True,
            "evidence_path": evidence_rel,
        }
        self._emit(session, "REWORK_CONVERGENCE_STOPPED", payload=payload)
        self._emit(
            session,
            "HUMAN_ESCALATION_REQUIRED",
            payload={"kind": "rework_convergence", **payload},
        )
        if stop.get("block_project"):
            self._emit(
                session,
                "PROJECT_STATE_CHANGED",
                payload={
                    "project_state": session.project_state.value,
                    "reason": stop.get("stop_code"),
                    "group_id": stop.get("group_id"),
                    "requires_human": True,
                },
            )

    @_serialized_operation("e8_receive")
    def receive_e8_package(
        self,
        project_id: str,
        group_id: str,
        *,
        delivery_payload: Optional[Dict[str, Any]] = None,
        artifacts: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Run L2 independent E8 technical reception (isolated worktree -> L1 -> build/smoke -> L2 QA).

        When L3 owns the merge, E8 audits the delegated receipt and returns
        a technical rejection for deliveries that lack a valid receipt.
        The orchestrator owner can still run the legacy rebuild and merge.
        """
        with self._lock:
            session = self._load_session(project_id)
            bundle = self._get_bundle(session)
            state = self._load_e1_e8_state(session, bundle)
            group_entry = state["plan"]["groups"].get(group_id)
            if group_entry is None:
                raise OrchestratorError("ERR_EXEC_CONFLICT", f"未知执行组: {group_id}")
            dispatch_rec = state["dispatched"].get(group_id)
            if not dispatch_rec:
                raise OrchestratorError("ERR_EXEC_CONFLICT", f"执行组 {group_id} 尚未派发，不能接收 E8 交付。")
            if dispatch_rec.get("status") == "REWORK_REQUESTED":
                raise OrchestratorError(
                    "ERR_EXEC_CONFLICT",
                    f"执行组 {group_id} 已进入 REWORK_REQUESTED（待重新授权/派发），拒绝接收旧授权交付。",
                )
            if dispatch_rec.get("status") == "MILESTONE_ACTIVE":
                receipt = dispatch_rec.get("receipt")
                if receipt and (delivery_payload is None or (
                        isinstance(delivery_payload, dict)
                        and receipt.get("package_sha256") == delivery_payload.get("package_sha256"))):
                    return receipt
                raise OrchestratorError("ERR_EXEC_CONFLICT", f"执行组 {group_id} 已生效，不能重新接收旧交付。")
            previous_l2_reports = _l2_reports_from_receipt(dispatch_rec.get("receipt"))
            if not previous_l2_reports:
                previous_l2_reports = dispatch_rec.get("previous_l2_reports")
            if delivery_payload is None or artifacts is None:
                pending = state["pending_deliveries"].get(group_id)
                if not pending:
                    delegation = self._delegation_config()
                    if delegation["mode"] != "delegated":
                        # 旧式 E8 接收才受 integration_owner 门禁；委托模式下
                        # pending 为空只是「回执尚未同步到 L2」（总合流未合流/
                        # 被拒时执行层不发 task_package_delivered），与
                        # l2_keeps_e8_gate 无关（该开关只决定无回执时能否走
                        # L2 旧门兜底，且仅 owner=orchestrator 时成立）。
                        # 此前默认 l2_keeps_e8_gate=True 会在此误报旧路径禁用，
                        # 掩盖总合流拒收的真实原因。
                        self._require_legacy_integration_owner("receive_e8_package", group_id)
                    raise OrchestratorError(
                        "ERR_EXEC_CONFLICT",
                        f"执行组 {group_id} 尚未收到 E8 交付包：pending_deliveries 为空，"
                        "委托回执未同步到 L2（先 sync_execution；若总合流已拒收，"
                        "执行层不会发出 task_package_delivered，需先走返工/裁决）。",
                        {
                            "group_id": group_id,
                            "integration_owner": self.integration_owner,
                            "delegation_mode": delegation["mode"],
                            "l2_keeps_e8_gate": delegation["l2_keeps_e8_gate"],
                            "pending_deliveries": sorted(state["pending_deliveries"].keys()),
                        },
                    )
                delivery_payload = pending["delivery_payload"]
                artifacts = pending["artifacts"]
            if not isinstance(delivery_payload, dict) or not isinstance(artifacts, dict):
                raise OrchestratorError("ERR_SCHEMA_INVALID", "E8 交付负载格式无效。")
            if delivery_payload.get("group_id") != group_id:
                raise OrchestratorError("ERR_EXEC_CONFLICT", "E8 交付 group_id 与接收执行组不匹配。")
            auth_id = str(delivery_payload.get("authorization_id") or "")
            expected_auth = str(dispatch_rec.get("authorization_id") or "")
            if not auth_id or auth_id != expected_auth:
                raise OrchestratorError("ERR_EXEC_CONFLICT", "E8 交付 authorization_id 与派单授权不匹配。")
            binding = dispatch_rec.get("acceptance_binding")
            if binding and (delivery_payload.get("revision_seq") != dispatch_rec["revision_seq"]
                            or any(delivery_payload.get(k) != v for k, v in binding.items())):
                raise OrchestratorError("ERR_EXEC_CONFLICT", "E8 交付验收依据或计划版本与派单不匹配。")
            required_pkg = (*DELIVERY_INDEX_FIELDS, "package_sha256")
            missing_pkg = [k for k in required_pkg if k not in delivery_payload]
            if missing_pkg:
                raise OrchestratorError("ERR_EXEC_CONFLICT", f"E8 交付缺少候选包字段: {missing_pkg}")
            if not delivery_index_matches(delivery_payload):
                raise OrchestratorError("ERR_EXEC_CONFLICT", "E8 交付 package_sha256 校验失败。")
            spec_version = session.spec_version
            package_sha256 = delivery_payload["package_sha256"]
            current_digest = (dispatch_rec.get("delivery_meta") or {}).get("package_sha256")
            if current_digest and current_digest != package_sha256:
                raise OrchestratorError("ERR_EXEC_CONFLICT", "E8 交付已被新的候选包替换。")
            qa_cfg = self.qa_registry.get_qa_spec()
            is_mock = self.is_mock_mode()
            policy = resolve_integration_policy(self.config)
            require_real_e8 = bool(policy.get("checks", {}).get("require_real_e8", False))
            enforce_e8_audit = bool(policy.get("checks", {}).get("deliverable_audit_at_e8", False))
            delivery_mode = _delivery_verification_mode(artifacts)
            # QA 模型配置为 mock 不再连带关闭真实构建/冒烟验收（仅显式测试模式可跳过）。
            # 但若交付物本身明确标记为 MockWorker 产出（MOCK PRODUCED / verification_mode=mock），
            # --mock 调试链路使用 mock 口径接收：回执固定 verification_mode=mock、release_eligible=false，
            # G4 仍拒绝发布；真实模式（非 mock）始终遵循配置，不泄漏该豁免。
            if is_mock and delivery_mode == "mock":
                require_real_e8 = False
            elif is_mock and not self._allow_mock_test_verification():
                require_real_e8 = True

        # v6 delegated delivery: L3 self-verifies + merges + commits and returns merge_audit_receipt.
        # L2 audits the receipt (binding + evidence digest + git ground truth) and skips rebuild/merge.
        delegation_cfg = self._delegation_config()
        delegated_receipt: Optional[Dict[str, Any]] = None
        delegated_error: Optional[str] = None
        delegated_error_code = ""
        if delegation_cfg["mode"] == "delegated":
            raw_receipt = delivery_payload.get("merge_audit_receipt")
            delegation = delivery_payload.get("delegation")
            if (raw_receipt is None and isinstance(delegation, dict)
                    and delegation.get("receipt_status") == "remint_failed"):
                delegated_error = "执行层补发时重铸 merge_audit_receipt 失败"
                delegated_error_code = "DELEGATED_RECEIPT_REMINT_FAILED"
            elif raw_receipt is not None:
                evidence = delivery_payload.get("verification_evidence")
                mock_audit = delivery_mode == "mock" or (
                    isinstance(evidence, dict) and evidence.get("verification_mode") == "mock"
                )
                if mock_audit and not (is_mock and self._allow_mock_test_verification()):
                    delegated_error = "委托回执不能用于 mock 产出交付"
                    delegated_error_code = "DELEGATED_RECEIPT_INVALID"
                else:
                    try:
                        delegated_receipt = self._delegated_receipt_from_delivery(
                            session, group_id, group_entry, dispatch_rec, delivery_payload, artifacts
                        )
                        if mock_audit:
                            delegated_receipt.update(release_eligible=False, self_check_mode="mock")
                    except OrchestratorError as exc:
                        delegated_error = str(getattr(exc, "message", exc))
                        delegated_error_code = "DELEGATED_RECEIPT_INVALID"
            elif self.integration_owner == INTEGRATION_OWNER_EXECUTION or (
                not delegation_cfg["l2_keeps_e8_gate"] and delegation_cfg.get("require_receipt", True)
            ):
                delegated_error = "当前配置要求执行层提供 merge_audit_receipt 与 verification_evidence"
                delegated_error_code = "DELEGATED_RECEIPT_REQUIRED"

        if self.integration_owner == INTEGRATION_OWNER_EXECUTION and delegation_cfg["mode"] != "delegated":
            delegated_error = "当前合流归执行层，旧式 E8 接收需要配置 integration_owner=orchestrator"
            delegated_error_code = ERR_INTEGRATION_OWNER_DISABLED

        # Run isolated worktree verification outside lock
        if delegated_receipt is not None:
            receipt = delegated_receipt
        elif delegated_error is not None:
            receipt = {
                "verdict": "TECH_REJECTED",
                "group_id": group_id,
                "candidate_id": delivery_payload.get("candidate_id"),
                "package_sha256": delivery_payload.get("package_sha256"),
                "failure": {
                    "code": delegated_error_code or "DELEGATED_RECEIPT_INVALID",
                    "detail": delegated_error,
                    "evidence": {"delegation_mode": delegation_cfg["mode"]},
                },
            }
            if delegated_error_code == "DELEGATED_RECEIPT_REMINT_FAILED":
                receipt["failure"]["evidence"]["receipt_errors"] = delegation.get("receipt_errors") or []
            elif delegated_error_code == "DELEGATED_RECEIPT_REQUIRED":
                # 拒收方最清楚缺什么：显式请求 L3 补发同一候选包并
                # 带上 merge_audit_receipt + verification_evidence。
                # L3 收到后清 v6_delivered_emitted_for 标记，reconcile
                # 即补发；L2 侧同时清 delivery_meta（见下方落盘段），
                # 使补发包按新交付刷新 pending，不被同包去重吞掉。
                receipt["retryable"] = True
                receipt["resend_request"] = {
                    "kind": "merge_audit_receipt",
                    "group_id": group_id,
                    "candidate_id": delivery_payload.get("candidate_id"),
                    "package_sha256": delivery_payload.get("package_sha256"),
                    "reason": "DELEGATED_RECEIPT_REQUIRED",
                }
                receipt["failure"]["evidence"]["resend_request"] = receipt["resend_request"]
        else:
            try:
                receipt = receive_e8_package(
                    self.workspace_mgr,
                    session,
                    bundle,
                    group_entry=group_entry,
                    delivery_payload=delivery_payload,
                    artifacts=artifacts,
                    blob_store=self.channel.blob_store,
                    qa_config=qa_cfg,
                    is_mock_mode=is_mock,
                    require_real_e8=require_real_e8,
                    enforce_deliverable_audit=enforce_e8_audit,
                    previous_l2_reports=previous_l2_reports if isinstance(previous_l2_reports, dict) else None,
                    published_plan=(state.get("plan") or {}).get("published_plan"),
                )
            except IntegrationError as exc:
                receipt = {
                    "verdict": "TECH_REJECTED",
                    "group_id": group_id,
                    "candidate_id": delivery_payload.get("candidate_id"),
                    "package_sha256": delivery_payload.get("package_sha256"),
                    "failure": {"code": exc.code, "detail": str(exc), "evidence": exc.evidence},
                }
            except Exception as exc:
                self._record_runtime_error(project_id, "e8_receive", exc)
                receipt = {
                    "verdict": "TECH_REJECTED",
                    "group_id": group_id,
                    "candidate_id": delivery_payload.get("candidate_id"),
                    "package_sha256": delivery_payload.get("package_sha256"),
                    "failure": {
                        "code": "E8_VERIFY_INTERNAL_ERROR",
                        "detail": self.guard.redact_text(str(exc)),
                        "evidence": {"error_type": type(exc).__name__},
                    },
                    "retryable": True,
                }

        with self._lock:
            session = self._load_session(project_id)
            if session.spec_version != spec_version:
                raise OrchestratorError("ERR_EXEC_CONFLICT", "E8 验收期间需求版本已变化。")
            bundle = self._get_bundle(session)
            state = self._load_e1_e8_state(session, bundle)
            rec_entry = state["dispatched"].get(group_id) or {}
            current_digest = (rec_entry.get("delivery_meta") or {}).get("package_sha256")
            if rec_entry.get("authorization_id") != auth_id or (current_digest and current_digest != package_sha256):
                raise OrchestratorError("ERR_EXEC_CONFLICT", "E8 验收期间派单授权或候选包已变化。")
            existing_receipt = rec_entry.get("receipt") or {}
            if (existing_receipt.get("package_sha256") == package_sha256
                    and existing_receipt.get("verdict") == "TECH_ACCEPTED"
                    and receipt.get("verdict") == "TECH_ACCEPTED"
                    and existing_receipt.get("integration_base") == receipt.get("integration_base")):
                return existing_receipt
            # L2-6: 收敛状态以顶层 state["rework_convergence"][gid] 为权威存档——dispatch 重新派发
            # 会整体替换 state["dispatched"][gid] 记录，计数/停止标记不能只挂在收件记录上。
            conv_store = state.get("rework_convergence")
            if not isinstance(conv_store, dict):
                conv_store = {}
                state["rework_convergence"] = conv_store
            stored_conv = conv_store.get(group_id)
            if isinstance(stored_conv, dict):
                rec_entry["rework_convergence"] = stored_conv
                if isinstance(stored_conv.get("stop"), dict):
                    rec_entry["rework_stop"] = stored_conv["stop"]
            elif isinstance(rec_entry.get("rework_convergence"), dict):
                conv_store[group_id] = rec_entry["rework_convergence"]
            verdict = receipt["verdict"]
            if delivery_mode == "mock" and verdict == "TECH_ACCEPTED" and delegated_receipt is None:
                # Mock 产出必须如实标记为 mock 验收，永远不可发布（G4 将据此拒绝）。
                receipt["verification_mode"] = "mock"
                receipt["release_eligible"] = False
                receipt["verification_notes"] = ["mock_produced_artifacts"]
            now_iso = utc_now_iso()
            dmeta = rec_entry.get("delivery_meta") or {}
            receipt["status"] = verdict
            receipt.setdefault("authorization_id", rec_entry.get("authorization_id"))
            receipt.setdefault("revision_seq", rec_entry.get("revision_seq", state["plan"]["revision_seq"]))
            # manifest/baseline 以本次实际接收的 delivery_payload 为准，
            # dmeta 兜底：缺回执拒收会清 delivery_meta，二次拒收回执
            # 若丢这两字段，L3 绑定校验直接拒收补发请求（波62 实证）。
            for _k in ("manifest_sha256", "baseline"):
                if delivery_payload.get(_k) is not None:
                    receipt.setdefault(_k, delivery_payload[_k])
                elif dmeta.get(_k) is not None:
                    receipt.setdefault(_k, dmeta[_k])
            receipt.setdefault("managed_outputs", {})
            if verdict == "TECH_ACCEPTED":
                receipt.setdefault("accepted_at", now_iso)
            else:
                receipt.setdefault("rejected_at", now_iso)
            # L2-6: 先计入本轮返工并判定收敛（轮次上限 / 无进展 / 单任务穷尽），
            # 结果写入 receipt 后再落 E8_RECEIPT 证据，保证证据与回执一致。
            conv_plan: Optional[Dict[str, Any]] = None
            conv_stop: Optional[Dict[str, Any]] = None
            conv_already_stopped = False
            failure: Dict[str, Any] = {}
            failure_code = ""
            retryable_infra = False
            if verdict == "TECH_REJECTED":
                failure = receipt.get("failure") if isinstance(receipt.get("failure"), dict) else {}
                failure_code = str(failure.get("code") or "")
                retryable_infra = bool(receipt.get("retryable")) or failure_code in RETRYABLE_E8_FAILURE_CODES
                if not retryable_infra:
                    evidence_obj = failure.get("evidence") if isinstance(failure.get("evidence"), dict) else {}
                    conv_plan = self._plan_rework_convergence(
                        session=session,
                        rec_entry=rec_entry,
                        group_entry=group_entry,
                        evidence=evidence_obj,
                        artifacts=artifacts,
                        failure_code=failure_code,
                        failed_task_ids=_failure_rework_task_ids(evidence_obj, group_entry["task_ids"]),
                        max_attempts=self._max_attempts(),
                        cfg=_rework_convergence_config(self.config),
                        group_id=group_id,
                        now_iso=now_iso,
                    )
                    conv_stop = conv_plan.get("stop") if isinstance(conv_plan, dict) else None
                    conv_already_stopped = bool(conv_plan.get("already_stopped")) if isinstance(conv_plan, dict) else False
                    receipt["rework_convergence"] = conv_plan["summary"]
                    if isinstance(rec_entry.get("rework_convergence"), dict):
                        state.setdefault("rework_convergence", {})[group_id] = rec_entry["rework_convergence"]
                    if conv_stop is not None:
                        receipt["rework_stop"] = conv_stop
                        if conv_stop.get("block_project"):
                            receipt["project_state"] = ProjectState.BLOCKED.value
            evidence_rel = self.store.write_evidence_json(
                project_id, "E8_RECEIPT", f"e8_{group_id}_{package_sha256[:12]}_{verdict.lower()}.json", receipt
            )
            receipt["evidence_path"] = evidence_rel
            rec_entry["status"] = verdict
            rec_entry["receipt"] = receipt
            rec_entry["candidate_commit"] = receipt.get("candidate_commit")
            rec_entry["integration_base"] = receipt.get("integration_base")
            if (receipt.get("failure") or {}).get("code") == "DELEGATED_RECEIPT_REQUIRED":
                # 清 delivery_meta 并留补发请求记录：L3 补发的同包
                # （带回执）到达时 sync 按新交付刷新 pending，而非被
                # package_sha256 去重吞掉（波55-60 补发链断点）。
                rec_entry.pop("delivery_meta", None)
                rec_entry["receipt_resend_requested"] = {
                    **(receipt.get("resend_request") or {}),
                    "requested_at": now_iso,
                }
            elif (receipt.get("failure") or {}).get("code") == "DELEGATED_RECEIPT_REMINT_FAILED":
                rec_entry.pop("receipt_resend_requested", None)
            # Keep pending_deliveries until MILESTONE_ACTIVE so operator can re-run receive after dirty/base drift!

            if verdict == "TECH_REJECTED":
                failure = receipt.get("failure") if isinstance(receipt.get("failure"), dict) else {}
                failure_code = str(failure.get("code") or "")
                retryable_infra = bool(receipt.get("retryable")) or failure_code in RETRYABLE_E8_FAILURE_CODES
                if retryable_infra:
                    receipt["retryable"] = True
                    for tid in group_entry["task_ids"]:
                        task = session.tasks.get(tid)
                        if task is not None and task.state in (TaskStatus.WAITING_VERIFY, TaskStatus.RUNNING):
                            task.state = TaskStatus.WAITING_VERIFY
                    rec_entry["retryable_failure"] = {"code": failure_code, "at": now_iso}
                    event_type = "E8_L2_QA_MODEL_FAILED" if failure_code == "E8_L2_QA_MODEL_FAILED" else "E8_TECH_RETRYABLE_ERROR"
                    evidence = failure.get("evidence") if isinstance(failure.get("evidence"), dict) else {}
                    self._emit(
                        session,
                        event_type,
                        payload={
                            "group_id": group_id,
                            "error_code": failure_code,
                            "detail": str(failure.get("detail") or "")[:1000],
                            "l2_errors": evidence.get("l2_errors") or {},
                            "retryable": True,
                        },
                    )
                else:
                    max_attempts = self._max_attempts()
                    evidence = failure.get("evidence") if isinstance(failure.get("evidence"), dict) else {}
                    failed_ids = set(_failure_rework_task_ids(evidence, group_entry["task_ids"]))
                    rec_entry["rework_task_ids"] = [tid for tid in group_entry["task_ids"] if tid in failed_ids]
                    rec_entry["rework_feedback"] = (
                        evidence.get("l2_feedback") if isinstance(evidence.get("l2_feedback"), dict) else {}
                    )
                    for tid in group_entry["task_ids"]:
                        if tid in session.tasks:
                            task = session.tasks[tid]
                            if tid in failed_ids:
                                task.attempts_failed += 1
                                if conv_stop is not None or task.attempts_failed >= max_attempts:
                                    task.state = TaskStatus.WAITING_DECISION
                                    task.decision_kind = DecisionKind.RETRY_EXHAUSTED
                                else:
                                    task.state = TaskStatus.FAILED
                                    add_rework_delay(task, self.config)
                            else:
                                # v6.3: preserve approved siblings inside this authorization;
                                # L3 keeps their artifacts and only re-produces failed_ids.
                                task.state = TaskStatus.WAITING_VERIFY
                    if conv_stop is not None:
                        # 收敛停止：不再下发可自动重试的失败任务范围，失败任务挂起等人工裁定。
                        rec_entry.pop("rework_task_ids", None)
                        rec_entry.pop("rework_feedback", None)
            elif verdict == "SUSPENDED_REQ_DEFECT":
                for item in receipt.get("requirement_defects") or []:
                    tid = item["task_id"]
                    if tid in session.tasks:
                        session.tasks[tid].state = TaskStatus.WAITING_DECISION
                        session.tasks[tid].decision_kind = DecisionKind.REQUIREMENT_DEFECT
            else:
                # A new accepted receipt supersedes any previous partial-rework scope.
                rec_entry.pop("receipt_resend_requested", None)
                rec_entry.pop("rework_task_ids", None)
                rec_entry.pop("rework_feedback", None)
                # 已验收的组结束本轮返工收敛周期（后续 delta 重新计预算）。
                rec_entry.pop("rework_stop", None)
                rec_entry.pop("rework_convergence", None)
                if isinstance(state.get("rework_convergence"), dict):
                    state["rework_convergence"].pop(group_id, None)
                # Check if any task in this group requires human SPOT_CHECK
                for tid in group_entry["task_ids"]:
                    t = session.tasks.get(tid)
                    if t and should_require_spot_check(t.kind, self.config):
                        t.state = TaskStatus.WAITING_DECISION
                        t.decision_kind = DecisionKind.SPOT_CHECK
                    elif t:
                        t.state = TaskStatus.WAITING_VERIFY

            self._release_group_budget_reservation(session, state, group_id)
            if conv_stop is not None and not conv_already_stopped:
                self._finalize_rework_convergence_stop(
                    project_id, session, state, group_id, conv_stop, evidence_rel
                )
            self.channel.send_event(project_id, session.spec_version, "task_package_tech_result", receipt, actor="orchestrator")
            self._save_e1_e8_state(project_id, state)
            self._refresh_cpm_locked(session)
            self.store.save_session(session)
            if conv_stop is not None and not conv_already_stopped:
                self._emit_rework_convergence_events(session, conv_stop, evidence_rel)
            self._emit(session, f"E8_{verdict}", payload={"group_id": group_id, "evidence_path": evidence_rel})
            return receipt

    def activate_milestone(
        self,
        project_id: str,
        group_id: str,
        *,
        integration_commit: Optional[str] = None,
        integration_base: Optional[str] = None,
        actor: str = "human_director",
    ) -> Dict[str, Any]:
        """Human milestone approval: fast-forward main, mark tasks SUCCEEDED, unlock downstream & INTEG.

        Legacy publish/merge activation only runs when
        integration_owner=orchestrator; under owner=execution a
        delegated_receipt milestone may still activate (git ground-truth
        re-audit only, no publish/merge), anything else raises
        ERR_INTEGRATION_OWNER_DISABLED.
        """
        with self._lock:
            session = self._load_session(project_id)
            bundle = self._get_bundle(session)
            state = self._load_e1_e8_state(session, bundle)
            rec_entry = state["dispatched"].get(group_id)
            if self.integration_owner != INTEGRATION_OWNER_ORCHESTRATOR and not (
                rec_entry
                and rec_entry.get("status") == "TECH_ACCEPTED"
                and str((rec_entry.get("receipt") or {}).get("verification_mode") or "")
                == "delegated_receipt"
            ):
                self._require_legacy_integration_owner(
                    "activate_milestone", group_id
                )
            if not rec_entry or rec_entry.get("status") != "TECH_ACCEPTED":
                raise OrchestratorError("ERR_EXEC_CONFLICT", f"执行组 {group_id} 尚未通过 E8 技术接收，无法生效。")
            group_entry = state["plan"]["groups"].get(group_id) or {}
            receipt = rec_entry["receipt"]
            if str(receipt.get("verification_mode") or "") != "delegated_receipt":
                self._require_legacy_integration_owner("activate_milestone", group_id)
            if (
                receipt.get("verification_mode") == "mock" or receipt.get("self_check_mode") == "mock"
            ) and not (self._allow_mock_test_verification() or self.is_mock_mode()):
                raise OrchestratorError(
                    "ERR_EXEC_CONFLICT",
                    "当前非显式测试模式，Mock 模式的 E8 回执不可生效，请以真实验收重新接收。",
                )
            # 人工抽检门禁：组内存在待抽检任务时禁止直接生效，必须先经 G2 显式放行。
            pending_spot = [
                tid
                for tid in group_entry.get("task_ids", [])
                if tid in session.tasks
                and session.tasks[tid].state == TaskStatus.WAITING_DECISION
                and session.tasks[tid].decision_kind == DecisionKind.SPOT_CHECK
            ]
            if pending_spot:
                raise OrchestratorError(
                    "ERR_GATE_NOT_READY",
                    f"执行组 {group_id} 有待人工抽检任务 {pending_spot}，需先经 G2 approve_spot_check 放行后才能生效。",
                    {"group_id": group_id, "pending_spot_check": pending_spot},
                )
            if integration_commit and receipt.get("candidate_commit") != integration_commit:
                raise OrchestratorError("ERR_EXEC_CONFLICT", "候选提交哈希与技术回执不符。")
            if integration_base and receipt.get("integration_base") != integration_base:
                raise OrchestratorError("ERR_EXEC_CONFLICT", "集成基线与技术回执不符。")

            if str(receipt.get("verification_mode") or "") == "delegated_receipt":
                # v6: execution layer already merged & committed; L2 only re-audits git ground truth
                # and never re-runs publish/merge for delegated deliveries.
                git_ok, git_err = self._verify_delegated_git_ground_truth(project_id, receipt, spec_version=session.spec_version)
                if not git_ok:
                    raise OrchestratorError("ERR_EXEC_CONFLICT", f"委托交付 Git 复核失败: {git_err}", {"git_error": git_err})
                merged_commit = str(receipt.get("git_commit_sha") or receipt.get("candidate_commit") or "")
            else:
                try:
                    merged_commit = publish_e8_package(self.workspace_mgr, session, receipt)
                except IntegrationError as exc:
                    raise OrchestratorError("ERR_EXEC_CONFLICT", str(exc), exc.evidence) from exc

            self._release_group_budget_reservation(session, state, group_id)
            rec_entry["status"] = "MILESTONE_ACTIVE"
            rec_entry["activated_at"] = utc_now_iso()
            rec_entry["approved_by"] = actor
            state["pending_deliveries"].pop(group_id, None)

            group_entry = state["plan"]["groups"][group_id]
            tree_files = receipt.get("tree_files") or {}
            for tid in group_entry["task_ids"]:
                t = session.tasks.get(tid)
                if t is not None:
                    t.state = TaskStatus.SUCCEEDED
                    t.decision_kind = None
                    t.last_commit = merged_commit
                    t.artifacts = [
                        ArtifactFile(path=p, sha256=sha)
                        for p, sha in sorted(tree_files.items())
                        if any(p.startswith(w.rstrip("/") + "/") or p == w.rstrip("/") for w in t.writable_paths)
                    ]

            # Option 2B: when ALL groups for a GDD module are MILESTONE_ACTIVE, mark INTEG-<gdd_ref> SUCCEEDED!
            gdd_ref = group_entry.get("gdd_ref")
            if group_entry.get("group_kind") != "bootstrap" and gdd_ref:
                mod_groups = [
                    gid
                    for gid, g in state["plan"]["groups"].items()
                    if g.get("group_kind") != "bootstrap" and g.get("gdd_ref") == gdd_ref
                ]
                if mod_groups and all((state["dispatched"].get(mg) or {}).get("status") == "MILESTONE_ACTIVE" for mg in mod_groups):
                    integ_task = session.tasks.get(f"INTEG-{gdd_ref}")
                    if integ_task is not None:
                        integ_task.state = TaskStatus.SUCCEEDED
                        integ_task.last_commit = merged_commit
                        binding_rel = f"game/src/modules/{gdd_ref.lower()}/module_binding.json"
                        if binding_rel in tree_files:
                            integ_task.artifacts = [ArtifactFile(path=binding_rel, sha256=tree_files[binding_rel])]

            self._refresh_dependencies_locked(session)
            xintegr_activated = self._activate_xintegr_locked(session, merged_commit, e1_state=state)
            if xintegr_activated:
                self._refresh_dependencies_locked(session)
            self._refresh_cpm_locked(session)
            milestone_payload = {
                "group_id": group_id,
                "authorization_id": rec_entry.get("authorization_id"),
                "revision_seq": rec_entry.get("revision_seq", state["plan"]["revision_seq"]),
                "status": "MILESTONE_ACTIVE",
                "milestone_id": group_entry["checkpoint"],
                "candidate_id": receipt.get("candidate_id"),
                "package_sha256": receipt.get("package_sha256"),
                "manifest_sha256": receipt.get("manifest_sha256"),
                "baseline": receipt.get("baseline"),
                "candidate_commit": merged_commit,
                "candidate_tree": receipt.get("candidate_tree"),
                "integration_base": receipt["integration_base"],
                "verification": receipt.get("verification", []),
                "accepted_at": receipt.get("accepted_at"),
                "tree_files": receipt.get("tree_files", {}),
                "managed_outputs": receipt.get("managed_outputs", {}),
                "check_version": receipt.get("check_version"),
                "activated_at": rec_entry["activated_at"],
                "approved_by": actor,
                "audit_id": f"milestone-{group_id}-{rec_entry['activated_at']}",
                "xintegr_activated": xintegr_activated,
            }
            self.channel.send_event(project_id, session.spec_version, "project_review_result", milestone_payload, actor=actor)
            self._save_e1_e8_state(project_id, state)
            self.store.save_session(session)
            self._emit(session, "E8_MILESTONE_ACTIVE", payload=milestone_payload)
            return milestone_payload

    @_serialized_operation("qa_final")
    def run_qa_final(self, project_id: str) -> Dict[str, Any]:
        """Independent L2 QA-FINAL verifier (zero Worker!): full-project L1 + build/smoke + L2 QA -> AWAITING_RELEASE.

        Legacy path: only runs when integration_owner=orchestrator (see
        receive_e8_package); otherwise raises ERR_INTEGRATION_OWNER_DISABLED.
        """
        self._require_legacy_integration_owner("run_qa_final")
        with self._lock:
            session = self._load_session(project_id)
            if session.project_state not in (ProjectState.RUNNING, ProjectState.QA_FAILED):
                raise OrchestratorError("ERR_PROJECT_NOT_RUNNING", f"项目状态为 {session.project_state.value}，无法执行 QA-FINAL。")
            qa_task = session.tasks.get("QA-FINAL")
            if qa_task is None:
                raise OrchestratorError("ERR_TASK_NOT_FOUND", "项目缺少 QA-FINAL 节点。")
            unmet = [
                dep for dep in qa_task.depends_on if not self._task_satisfied(session.tasks.get(dep))
            ]
            if unmet:
                raise OrchestratorError("ERR_QA_FINAL_NOT_READY", f"前置模块联调尚未全部完成: {unmet}")
            bundle = self._get_bundle(session)
            _, head_commit, head_tree, _ = self._git_head_and_tree(project_id)
            qa_cfg = self.qa_registry.get_qa_spec()
            is_mock = self.is_mock_mode()
            # 上游执行组若是以 mock 回执接收/生效的，整条交付链就是 mock 产物：
            # 即使此刻 L2 QA 已切到 live，QA-FINAL 也必须如实标记为 mock 且不可发布。
            e1e8_state = self._load_e1_e8_state(session, bundle)
            mock_groups = _mock_verified_groups(e1e8_state)
            qa_published_plan = (e1e8_state.get("plan") or {}).get("published_plan")
            qa_task.state = TaskStatus.WAITING_VERIFY
            self.store.save_session(session)

        # Execute full-project verification on a clean read-only checkout of main
        l2_error: Optional[Dict[str, Any]] = None
        deliverable_audit: Dict[str, Any] = {}
        reviewed_files: List[str] = []
        with self.workspace_mgr.isolated_checkout(project_id, head_commit or "HEAD", prefix="qafinal-") as checkout_dir:
            manifest = ArtifactManifest(task_id="QA-FINAL", attempt=1, files=[])
            from se_contracts.acceptance_contract import frozen_numeric_grounding_mode

            l1_rep = run_level1_checks(
                session,
                bundle,
                qa_task,
                manifest,
                checkout_dir,
                [],
                is_mock_mode=is_mock,
                numeric_grounding_mode=frozen_numeric_grounding_mode(qa_published_plan),
            )
            bs_ok, bs_rec, bs_log = self.workspace_mgr.run_build_and_smoke(
                session,
                target_dir=checkout_dir,
                stage="QA_FINAL_REPORT",
                target_id="QA-FINAL",
                attempt=1,
                is_mock_mode=is_mock,
                candidate_commit=head_commit,
                candidate_tree=head_tree,
                integration_base=head_commit,
            )
            reviewed_files = sorted(
                p.relative_to(checkout_dir).as_posix()
                for p in checkout_dir.rglob("*")
                if p.is_file()
                and p.parts
                and p.relative_to(checkout_dir).parts[0] in ("game", "contracts")
                and ".git" not in p.parts
            )
            deliverable_audit = audit_deliverable(session, checkout_dir)
            qa_ctx = pack_task_context(session, bundle, qa_task, published_plan=qa_published_plan)
            try:
                l2_rep = run_level2_qa(
                    qa_task,
                    qa_ctx,
                    l1_rep,
                    bundle,
                    checkout_dir,
                    changed_files=reviewed_files,
                    is_mock_mode=is_mock,
                    qa_config=qa_cfg,
                )
            except Exception as exc:
                l2_error = {
                    "error_code": getattr(exc, "code", type(exc).__name__),
                    "message": self.guard.redact_text(getattr(exc, "message", str(exc))),
                    "details": self.guard.redact_obj(getattr(exc, "details", {}) or {}),
                }
                logger.warning("QA-FINAL L2 model call failed [project=%s]: %s", project_id, l2_error["message"])
                l2_rep = Level2Report(
                    decision="FAIL",
                    reviewer_model=str(qa_cfg.get("model") or "l2-qa"),
                    findings=[],
                    notes=f"L2 QA 模型调用失败：{l2_error['message']}",
                )

        verification_mode = "mock" if (is_mock or mock_groups) else "real"
        blocking_reasons: List[str] = []
        release_blockers: List[str] = []
        verification_notes: List[str] = []

        def _mark_mock_only(reason: str) -> None:
            # Mock/非真实证据：在 --mock 调试模式下只影响 release_eligible，不阻断调试用 passed；
            # 真实模式（或 live 编排混入 mock 上游）仍作为 passed 阻断项，避免假绿。
            if is_mock:
                release_blockers.append(reason)
            else:
                blocking_reasons.append(reason)

        if not l1_rep.passed:
            blocking_reasons.append("l1_checks_failed")
        if not bs_ok:
            blocking_reasons.append("build_smoke_failed")
        if l2_rep.decision != "PASS":
            blocking_reasons.append("l2_qa_not_passed")
        if is_mock:
            release_blockers.append("mock_mode_not_release_eligible")
            verification_notes.append("mock_mode_debug_verification: passed 仅用于设计者调试，不可发布")
        if mock_groups:
            _mark_mock_only(
                "upstream_mock_verification:" + ",".join(sorted(mock_groups)[:4])
            )
        if any(rec.result == "NOT_RUN" for rec in l1_rep.check_records):
            blocking_reasons.append("l1_check_not_run")
        if l1_rep.manual_required:
            blocking_reasons.append(
                "l1_manual_required:" + ",".join(str(x) for x in l1_rep.manual_required[:3])
            )
        scenario_records = [
            rec for rec in l1_rep.check_records if str(rec.check_id).endswith("SCENARIO.REPLAY")
        ]
        for rec in scenario_records:
            if rec.result == "NOT_APPLICABLE":
                verification_notes.append(f"scenario_replay_not_applicable:{rec.check_id}")
                continue
            if rec.run_mode != "REAL" or rec.result != "PASS":
                _mark_mock_only(
                    f"scenario_replay_not_real:{rec.check_id}:{rec.result}/{rec.run_mode}"
                )
        if bs_rec.result != "PASS" or bs_rec.run_mode != "REAL":
            _mark_mock_only(f"build_smoke_not_real:{bs_rec.result}/{bs_rec.run_mode}")
        if str(l2_rep.reviewer_model or "").lower().startswith("mock"):
            _mark_mock_only("l2_qa_mock_reviewer")
        if not reviewed_files or len(reviewed_files) == 0:
            blocking_reasons.append("l2_qa_reviewed_zero_files")
        for err in deliverable_audit.get("errors") or []:
            blocking_reasons.append(f"deliverable:{err}")
        profile = session.tech_profile
        engine_selection = {
            "engine_plugin_id": getattr(profile, "engine_plugin_id", None),
            "source": getattr(profile, "engine_selection_source", None),
            "reason": getattr(profile, "engine_selection_reason", None),
            "valid": bool(
                profile is not None
                and getattr(profile, "engine_plugin_id", None)
                and getattr(profile, "engine_selection_source", None)
                not in (None, "", "auto_builtin_fallback", "legacy_default")
                and deliverable_audit.get("checks", {}).get("engine_plugin_registered") is True
            ),
        }
        if not engine_selection["valid"]:
            blocking_reasons.append("engine_selection_not_traceable")
        passed = bool(
            l1_rep.passed
            and bs_ok
            and l2_rep.decision == "PASS"
            and not blocking_reasons
        )
        release_eligible = bool(
            passed and verification_mode == "real" and not release_blockers
        )
        report_payload = {
            "schema_version": "qa_final_report/v2",
            "project_id": project_id,
            "spec_version": session.spec_version,
            "head_commit": head_commit,
            "head_tree": head_tree,
            "passed": passed,
            "release_eligible": release_eligible,
            "blocking_reasons": blocking_reasons,
            "release_blockers": release_blockers,
            "verification_notes": verification_notes,
            "verification_mode": verification_mode,
            "upstream_mock_groups": sorted(mock_groups),
            "e7_e8_cannot_replace_qa_final_or_g4": True,
            "l1_report": l1_rep.model_dump(mode="json"),
            "build_smoke": bs_rec.model_dump(mode="json"),
            "build_smoke_log_path": bs_log,
            "l2_report": l2_rep.model_dump(mode="json"),
            "l2_reviewed_files_count": len(reviewed_files),
            "deliverable_audit": deliverable_audit,
            "engine_selection": engine_selection,
            "verified_at": utc_now_iso(),
        }
        if l2_error is not None:
            report_payload["l2_error"] = l2_error

        with self._lock:
            session = self._load_session(project_id)
            qa_task = session.tasks["QA-FINAL"]
            _, current_head, current_tree, clean = self._git_head_and_tree(project_id)
            if passed and (
                not clean
                or current_head != head_commit
                or current_tree != head_tree
            ):
                passed = False
                report_payload["passed"] = False
                report_payload["release_eligible"] = False
                report_payload["blocking_reasons"] = [*blocking_reasons, "main_changed_or_dirty_during_qa_final"]
                report_payload["stale_reason"] = "main_changed_or_dirty_during_qa_final"
            report_ref = self.store.write_evidence_json(
                project_id, "QA_FINAL_REPORT", f"qa_final_{session.spec_version}.json", report_payload
            )
            session.qa_final_report_ref = report_ref
            state = self._load_e1_e8_state(session, bundle)
            qa_state = state.get("qa_final") if isinstance(state.get("qa_final"), dict) else {}
            state["qa_final"] = qa_state
            if passed:
                qa_task.state = TaskStatus.SUCCEEDED
                qa_task.last_commit = head_commit
                session.project_state = transition_project_state(session.project_state, ProjectState.AWAITING_RELEASE)
                qa_state.clear()
                qa_state.update(
                    {
                        "passed": True,
                        "report_ref": report_ref,
                        "blocking_reasons": [],
                        "at": utc_now_iso(),
                    }
                )
                state.pop("qa_final_failure", None)
            else:
                qa_task.state = TaskStatus.FAILED
                qa_task.attempts_failed += 1
                # L2-6: 终检失败是显式项目终态，不再停留 RUNNING；人工 resume / G2 retry / 重跑 QA-FINAL 获得新预算。
                if session.project_state in (ProjectState.RUNNING, ProjectState.PAUSED, ProjectState.QA_FAILED):
                    session.project_state = transition_project_state(session.project_state, ProjectState.QA_FAILED)
                failed_at = utc_now_iso()
                failure_record: Dict[str, Any] = {
                    "passed": False,
                    "reason": "qa_final_failed",
                    "detail": "QA-FINAL 未通过：" + (", ".join(report_payload.get("blocking_reasons", [])) or "unknown"),
                    "report_ref": report_ref,
                    "blocking_reasons": list(report_payload.get("blocking_reasons", [])),
                    "l2_error": l2_error,
                    "failed_at": failed_at,
                    "project_state": session.project_state.value,
                    "requires_human": True,
                }
                qa_state.clear()
                qa_state.update(failure_record)
                state["qa_final_failure"] = failure_record
                escalations = state.get("escalations")
                if not isinstance(escalations, list):
                    escalations = []
                    state["escalations"] = escalations
                esc = {
                    "kind": "qa_final_failure",
                    "reason": "qa_final_failed",
                    "detail": failure_record["detail"],
                    "blocking_reasons": failure_record["blocking_reasons"],
                    "report_ref": report_ref,
                    "l2_error": l2_error,
                    "project_state": session.project_state.value,
                    "requires_human": True,
                    "at": failed_at,
                }
                escalations.append(esc)
                del escalations[:-20]
                state["last_escalation"] = esc
            self._save_e1_e8_state(project_id, state)
            self._refresh_cpm_locked(session)
            self.store.save_session(session)
            if l2_error is not None:
                self._emit(
                    session,
                    "QA_FINAL_L2_MODEL_FAILED",
                    task_id="QA-FINAL",
                    payload={"error": l2_error, "report_ref": report_ref},
                )
            if not passed:
                self._emit(
                    session,
                    "QA_FINAL_FAILED",
                    task_id="QA-FINAL",
                    payload={
                        "passed": False,
                        "reason": "qa_final_failed",
                        "report_ref": report_ref,
                        "project_state": session.project_state.value,
                        "blocking_reasons": report_payload.get("blocking_reasons", []),
                        "requires_human": True,
                    },
                )
                self._emit(
                    session,
                    "HUMAN_ESCALATION_REQUIRED",
                    task_id="QA-FINAL",
                    payload={
                        "kind": "qa_final_failure",
                        "reason": "qa_final_failed",
                        "detail": "QA-FINAL 未通过：" + (", ".join(report_payload.get("blocking_reasons", [])) or "unknown"),
                        "report_ref": report_ref,
                        "blocking_reasons": report_payload.get("blocking_reasons", []),
                        "project_state": session.project_state.value,
                        "requires_human": True,
                    },
                )
            self._emit(
                session,
                "QA_FINAL_COMPLETED",
                task_id="QA-FINAL",
                payload={
                    "passed": passed,
                    "report_ref": report_ref,
                    "project_state": session.project_state.value,
                    "blocking_reasons": report_payload.get("blocking_reasons", []),
                    **({"l2_error": l2_error} if l2_error is not None else {}),
                },
            )
            self._emit(
                session,
                "PROJECT_STATE_CHANGED",
                payload={
                    "project_state": session.project_state.value,
                    "reason": "qa_final_passed" if passed else "qa_final_failed",
                },
            )
            result: Dict[str, Any] = {
                "passed": passed,
                "release_eligible": report_payload["release_eligible"],
                "verification_mode": verification_mode,
                "report_ref": report_ref,
                "project_state": session.project_state.value,
                "report": report_payload,
            }
            if l2_error is not None:
                result["l2_error"] = l2_error
            return result

    def control(self, project_id: str, action: str, *, actor: str = "human_director") -> Dict[str, Any]:
        if action == "step":
            # Never hold the project lock across dispatch: missing SYS scenarios may need a slow
            # scenario-authoring LLM call, which dispatch_ready_groups() runs outside self._lock.
            dispatched = self.dispatch_ready_groups(project_id)
            synced = self.sync_execution(project_id)
            qa_res = None
            with self._lock:
                session = self._load_session(project_id)
                qa_task = session.tasks.get("QA-FINAL")
                qa_ready = (
                    self.integration_owner == INTEGRATION_OWNER_ORCHESTRATOR
                    and session.project_state == ProjectState.RUNNING
                    and qa_task is not None
                    and qa_task.state in (TaskStatus.PENDING, TaskStatus.READY)
                    and all(self._task_satisfied(session.tasks.get(d)) for d in qa_task.depends_on)
                )
            if qa_ready:
                qa_res = self.run_qa_final(project_id)
            with self._lock:
                project_state = self._load_session(project_id).project_state.value
            return {
                "project_state": project_state,
                "dispatched": dispatched,
                "synced": synced,
                "qa_final": qa_res,
            }
        with self._lock:
            session = self._load_session(project_id)
            bundle = self._get_bundle(session)
            state = self._load_e1_e8_state(session, bundle)

            if action == "pause":
                if session.project_state == ProjectState.RUNNING:
                    session.project_state = transition_project_state(session.project_state, ProjectState.PAUSED)
                state["paused_by_control"] = True
                self._save_e1_e8_state(project_id, state)
                self._send_execution_control(
                    project_id,
                    session.spec_version,
                    action="PAUSE",
                    reason="人类导演手动暂停",
                    decided_by=actor,
                )
                self.store.save_session(session)
                self._emit(session, "PROJECT_STATE_CHANGED", payload={"project_state": session.project_state.value})
                return {"project_state": session.project_state.value}

            if action == "resume":
                was_state = session.project_state
                if session.project_state in (ProjectState.PAUSED, ProjectState.BLOCKED, ProjectState.QA_FAILED):
                    if session.project_state == ProjectState.BLOCKED:
                        # L2-6: 人工 resume 解阻并授予新一轮返工预算；历史/升级记录保留可查，
                        # 被挂起的失败任务仍需人工 G2 retry 才会重新进入自动返工。
                        self._reset_rework_convergence_budget(state)
                    session.project_state = transition_project_state(session.project_state, ProjectState.RUNNING)
                if was_state == ProjectState.QA_FAILED:
                    state.pop("qa_final_failure", None)
                    if state.get("l3_qa_failure_notified"):
                        # 人工已确认这次执行层终检失败：下一次 sync 不再把 RUNNING 立刻打回 QA_FAILED。
                        state["l3_qa_failure_ack"] = state.get("l3_qa_failure_notified")
                state["paused_by_control"] = False
                self._save_e1_e8_state(project_id, state)
                self._send_execution_control(
                    project_id,
                    session.spec_version,
                    action="RESUME",
                    reason="恢复编排派单",
                    decided_by=actor,
                )
                self.store.save_session(session)
                self._emit(session, "PROJECT_STATE_CHANGED", payload={"project_state": session.project_state.value})
                return {"project_state": session.project_state.value}

            if action == "cancel_running":
                self._send_execution_control(
                    project_id,
                    session.spec_version,
                    action="REVOKE_SPEC",
                    reason="取消所有在途执行任务",
                    decided_by=actor,
                )
                for gid, rec in state["dispatched"].items():
                    group_entry = state["plan"]["groups"].get(gid) or {}
                    in_flight = any(
                        tid in session.tasks
                        and session.tasks[tid].state in (TaskStatus.RUNNING, TaskStatus.WAITING_VERIFY)
                        for tid in (group_entry.get("task_ids") or [])
                    )
                    if rec.get("status") != "MILESTONE_ACTIVE" and in_flight:
                        rec["status"] = "REWORK_REQUESTED"
                        rec["revoked_at"] = utc_now_iso()
                        # A revoked dispatch must never be resent from its
                        # persisted pending event (item 8 x item 4).
                        rec.pop("pending_event", None)
                        state["pending_deliveries"].pop(gid, None)
                        self._release_group_budget_reservation(session, state, gid)
                for t in session.tasks.values():
                    if t.state in (TaskStatus.RUNNING, TaskStatus.WAITING_VERIFY):
                        t.state = TaskStatus.READY
                self._save_e1_e8_state(project_id, state)
                self.store.save_session(session)
                self._emit(session, "RUNNING_TASKS_CANCELLED", payload={})
                return {"project_state": session.project_state.value}

            raise OrchestratorError("ERR_CONTROL_INVALID", f"不支持的控制动作: {action}")

    def create_change_request(
        self,
        project_id: str,
        *,
        trigger_source: str = "playtest_feedback",
        impacted_req_ids: Optional[List[str]] = None,
        problem_statement: str = "",
        requested_delta: str = "",
    ):
        with self._lock:
            session = self._load_session(project_id)
            cr = build_and_export_change_request(
                session,
                self.store,
                trigger_source=trigger_source,
                impacted_req_ids=list(impacted_req_ids or []),
                problem_statement=problem_statement or "变更请求",
                requested_delta=requested_delta or problem_statement or "按反馈微调",
            )
            self.store.save_session(session)
            return cr

    # -----------------------------------------------------------------------
    # Dependency Graph & Trace Helpers
    # -----------------------------------------------------------------------

    def _refresh_dependencies_locked(self, session: SessionState) -> None:
        for t in session.tasks.values():
            if t.state != TaskStatus.PENDING:
                continue
            deps = [session.tasks[d] for d in t.depends_on if d in session.tasks]
            if any(d.state == TaskStatus.SKIPPED and d.skip.waiver is False for d in deps):
                t.state = TaskStatus.BLOCKED
                continue
            if all(d.state == TaskStatus.SUCCEEDED or (d.state == TaskStatus.SKIPPED and d.skip.waiver is True) for d in deps):
                t.state = TaskStatus.READY

    def _downstream_closure(self, session: SessionState, seeds: Set[str]) -> Set[str]:
        children: Dict[str, List[str]] = {}
        for t in session.tasks.values():
            for dep in t.depends_on:
                children.setdefault(dep, []).append(t.task_id)
        visited = set(seeds)
        q = deque(seeds)
        while q:
            cur = q.popleft()
            for nxt in children.get(cur, []):
                if nxt not in visited:
                    visited.add(nxt)
                    q.append(nxt)
        return visited

    def build_task_trace(self, project_id: str, task_id: str) -> Dict[str, Any]:
        with self._lock:
            session = self._load_session(project_id)
            task = session.tasks.get(task_id)
            if task is None:
                raise OrchestratorError("ERR_TASK_NOT_FOUND", f"未找到任务: {task_id}")
            return {
                "task_id": task.task_id,
                "kind": task.kind.value,
                "state": task.state.value,
                "req_id": task.req_id,
                "gdd_ref": task.gdd_ref,
                "depends_on": list(task.depends_on),
                "writable_paths": list(task.writable_paths),
                "last_commit": task.last_commit,
                "artifacts": [a.model_dump(mode="json") for a in task.artifacts],
            }

    def get_task_detail(self, project_id: str, task_id: str) -> Dict[str, Any]:
        with self._lock:
            session = self._load_session(project_id)
            task = session.tasks.get(task_id)
            if task is None:
                raise OrchestratorError("ERR_TASK_NOT_FOUND", f"未找到任务: {task_id}")
            return {
                "task": task.model_dump(mode="json"),
                "trace": self.build_task_trace(project_id, task_id),
            }
