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
import math
import os
from pathlib import Path
import re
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
from se_contracts.handoff import load_handoff_bundle, resolve_project_display_name
from se_contracts.hashing import DELIVERY_INDEX_FIELDS, canonical_file_bytes, compute_file_sha256, delivery_index_matches, stable_json_sha256
from se_contracts.write_scope import get_scenario_dir, is_path_allowed
from se_contracts.integration import (
    ERR_INTEGRATION_OWNER_DISABLED,
    INTEGRATION_OWNER_EXECUTION,
    INTEGRATION_OWNER_ORCHESTRATOR,
)
from se_contracts.level1 import run_level1_checks
from se_contracts.level2_qa import run_level2_qa, should_require_spot_check
from se_contracts.model_pool import is_banned_model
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
from se_contracts.integration_workspace import WorkspaceManager
from se_contracts.deliverable_audit import audit_deliverable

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
from .e1_planner import build_e1_plan, group_is_ready, is_task_reused_or_waived, load_e1_templates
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
from .state_store import StateStore, force_rmtree
from .verifier.qa_client import QaModelRegistry

from ._engine_helpers import (
    DEFAULT_REWORK_MAX_ROUNDS,
    DEFAULT_REWORK_NO_PROGRESS_ROUNDS,
    RETRYABLE_E8_FAILURE_CODES,
    REWORK_STOP_NO_PROGRESS,
    REWORK_STOP_ROUNDS_EXHAUSTED,
    REWORK_STOP_TASK_ATTEMPTS,
    REWORK_SYNC_INTEGRATION_STATES,
    REWORK_SYNC_SOURCE_STATUSES,
    _ScenarioAuthoringRequired,
    _delivery_verification_mode,
    _e8_delivery_file_fingerprint,
    _e8_failure_signature,
    _failure_rework_task_ids,
    _l2_reports_from_receipt,
    _mock_verified_groups,
    _qa_report_has_not_run,
    _qa_report_non_real_checks,
    _rework_convergence_config,
    _rework_convergence_overview,
    _serialized_operation,
    apply_l3_rework_sync,
    frozen_scenario_invalid,
    logger,
)
from ._engine_architecture import _EngineArchitectureMixin
from ._engine_ccr import _EngineCcrMixin
from ._engine_dispatch import _EngineDispatchMixin
from ._engine_gates import _EngineGatesMixin
from ._engine_projection import _EngineProjectionMixin
from ._engine_reception import _EngineReceptionMixin


class OrchestratorEngine(
    _EngineArchitectureMixin,
    _EngineGatesMixin,
    _EngineDispatchMixin,
    _EngineCcrMixin,
    _EngineProjectionMixin,
    _EngineReceptionMixin,
):
    """Pure L2 Control & Independent Verification Engine."""

    PROJECTION_RECOVERY_LIMIT = 2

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
        self.workspace_mgr = WorkspaceManager(workspace_root, state_root, self.store.write_evidence_log)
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
            default_tpl = str(self.base_dir / "examples" / "execution" / "template.yaml")
            if default_tpl not in template_paths and Path(default_tpl).is_file():
                template_paths.append(default_tpl)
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
        self._target_dev_hours: Dict[str, Optional[float]] = {}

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
                "prestart_readiness": self.get_prestart_readiness(sess),
                "target_dev_hours": self._get_target_dev_hours_locked(sess, conv_state),
            }

    def is_mock_mode(self) -> bool:
        return bool(self.qa_registry.force_mock or self.qa_registry.get_qa_spec().get("mode") == "mock")

    @staticmethod
    def _coerce_dev_hours(raw: Any) -> Optional[float]:
        if raw is None or isinstance(raw, bool):
            return None
        try:
            val = float(raw)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(val) or val < 1.0 or val > 2000.0:
            return None
        return val

    @classmethod
    def _extract_target_dev_hours_from_bundle(cls, bundle: Optional[HandoffBundle]) -> Optional[float]:
        """Extract project target_dev_hours (1..2000) from a HandoffBundle if declared."""
        if bundle is None:
            return None
        sys_req = getattr(bundle, "system_requirements", None)
        gc = getattr(sys_req, "global_constraints", None) if sys_req is not None else None
        if isinstance(gc, dict):
            val = cls._coerce_dev_hours(gc.get("target_dev_hours"))
            if val is not None:
                return val
        gdd_idx = getattr(bundle, "gdd_index", None)
        if gdd_idx is not None:
            pacing = getattr(gdd_idx, "pacing_summary", None)
            if not isinstance(pacing, dict):
                extras = getattr(gdd_idx, "model_extra", None)
                if isinstance(extras, dict):
                    pacing = extras.get("pacing_summary")
                    val = cls._coerce_dev_hours(extras.get("target_dev_hours"))
                    if val is not None:
                        return val
            if isinstance(pacing, dict):
                val = cls._coerce_dev_hours(pacing.get("target_dev_hours"))
                if val is not None:
                    return val
        md = str(getattr(bundle, "master_gdd_markdown", "") or "")
        if md:
            for pat in (
                r"\*\*规定工期\*\*[：:]\s*`?(\d+(?:\.\d+)?)\s*(?:小时|h\b)",
                r"(?:项目规定时间|规定工期)[：:\s]*`?(\d+(?:\.\d+)?)\s*(?:小时|h\b)",
            ):
                m = re.search(pat, md, flags=re.IGNORECASE)
                if m:
                    val = cls._coerce_dev_hours(m.group(1))
                    if val is not None:
                        return val
        return None

    def _get_target_dev_hours_locked(
        self, session: SessionState, state: Optional[Dict[str, Any]] = None
    ) -> Optional[float]:
        pid = session.project_id
        if pid in self._target_dev_hours:
            return self._target_dev_hours[pid]
        if isinstance(state, dict) and "target_dev_hours" in state:
            val = self._coerce_dev_hours(state.get("target_dev_hours"))
            self._target_dev_hours[pid] = val
            return val
        try:
            bundle = self._get_bundle(session)
        except Exception:
            bundle = None
        val = self._extract_target_dev_hours_from_bundle(bundle)
        self._target_dev_hours[pid] = val
        return val

    def get_target_dev_hours(self, project_id: str) -> Optional[float]:
        with self._lock:
            session = self._load_session(project_id)
            try:
                state = self._load_e1_e8_state(session)
            except Exception:
                state = None
            return self._get_target_dev_hours_locked(session, state)

    def _check_tech_stack_selected(self, session: SessionState) -> Tuple[bool, str, Optional[str]]:
        tp = getattr(session, "tech_profile", None)
        engine_plugin_id = str(getattr(tp, "engine_plugin_id", "") or "").strip() or None
        if session.project_state == ProjectState.AWAITING_TECH_CONFIRM or not engine_plugin_id:
            return (
                False,
                "尚未选定游戏引擎技术栈（HTML5 Web / Godot 4），请先确认技术栈后再开始制作。",
                engine_plugin_id,
            )
        return (True, "", engine_plugin_id)

    def _check_live_model_readiness(self) -> Tuple[bool, str]:
        """Verify live-mode AI model slots are configured and not banned.

        Always returns ``(True, "")`` in mock/offline mode so mock unit tests are unaffected.
        """
        if (
            self.is_mock_mode()
            or getattr(self, "force_mock", False)
            or bool((self.config.get("test_mode") or {}).get("all_workers_mock"))
        ):
            return (True, "")
        try:
            qa_spec = self.qa_registry.get_qa_spec()
        except Exception:
            qa_spec = {}
        qa_mode = str(qa_spec.get("mode") or "").lower()
        qa_model = str(qa_spec.get("model") or "").strip()
        if not qa_model or qa_mode == "mock" or qa_model.lower().startswith("mock"):
            return (False, "尚未配置可用的 AI 模型，请先在「模型中心」完成模型配置与连通性测通后再开始。")
        if is_banned_model(qa_model):
            return (False, f"当前模型「{qa_model}」已被禁用，请先在「模型中心」更换其他可用模型后再开始。")
        try:
            arch_spec = self.arch_registry.get_arch_spec()
        except Exception:
            arch_spec = {}
        if str(arch_spec.get("effective_mode") or "").lower() == "api":
            arch_model = str(arch_spec.get("model") or "").strip()
            if not arch_model or arch_model.lower().startswith("mock"):
                return (False, "尚未配置可用的 AI 模型，请先在「模型中心」完成模型配置与连通性测通后再开始。")
            if is_banned_model(arch_model):
                return (False, f"当前架构师模型「{arch_model}」已被禁用，请先在「模型中心」更换其他可用模型后再开始。")
        return (True, "")

    def get_prestart_readiness(self, session: SessionState) -> Dict[str, Any]:
        engine_selected, engine_reason, engine_plugin_id = self._check_tech_stack_selected(session)
        model_configured, model_reason = self._check_live_model_readiness()
        blocking_reasons: List[str] = []
        if not engine_selected and engine_reason:
            blocking_reasons.append(engine_reason)
        if not model_configured and model_reason:
            blocking_reasons.append(model_reason)
        return {
            "ready": bool(engine_selected and model_configured),
            "engine_selected": engine_selected,
            "engine_plugin_id": engine_plugin_id,
            "model_configured": model_configured,
            "mock_mode": self.is_mock_mode(),
            "blocking_reasons": blocking_reasons,
        }

    def get_session_snapshot(self, project_id: str) -> Dict[str, Any]:
        with self._lock:
            session = self._load_session(project_id)
            try:
                state = self._load_e1_e8_state(session)
            except Exception:
                state = None
            return {
                "session": session.model_dump(mode="json"),
                "prestart_readiness": self.get_prestart_readiness(session),
                "target_dev_hours": self._get_target_dev_hours_locked(session, state),
                "mock_mode": self.is_mock_mode(),
            }

    def load_project(
        self,
        handoff_dir: Path,
        *,
        force_new_project: bool = False,
        auxiliary_mode: Optional[str] = None,
        strict_auxiliary: Optional[bool] = None,
        engine_plugin_id: Optional[str] = None,
    ) -> Tuple[SessionState, str]:
        sess, load_mode = super().load_project(
            handoff_dir,
            force_new_project=force_new_project,
            auxiliary_mode=auxiliary_mode,
            strict_auxiliary=strict_auxiliary,
            engine_plugin_id=engine_plugin_id,
        )
        with self._lock:
            try:
                bundle = self._get_bundle(sess)
            except Exception:
                bundle = None
            hours = self._extract_target_dev_hours_from_bundle(bundle)
            self._target_dev_hours[sess.project_id] = hours
            if hours is not None:
                try:
                    state = self._load_e1_e8_state(sess, bundle)
                    if state.get("target_dev_hours") != hours:
                        state["target_dev_hours"] = hours
                        self._save_e1_e8_state(sess.project_id, state)
                except Exception:
                    pass
        return sess, load_mode

    def _assert_prestart_ready_locked(self, session: SessionState) -> None:
        engine_selected, engine_reason, _engine_plugin_id = self._check_tech_stack_selected(session)
        if not engine_selected:
            raise OrchestratorError("ERR_ENGINE_NOT_SELECTED", engine_reason)
        model_configured, model_reason = self._check_live_model_readiness()
        if not model_configured:
            raise OrchestratorError("ERR_MODEL_NOT_CONFIGURED", model_reason)

    def dispatch_ready_groups(self, project_id: str, *, group_id: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            session = self._load_session(project_id)
            self._assert_prestart_ready_locked(session)
        return super().dispatch_ready_groups(project_id, group_id=group_id)

    def prepare_scenarios(self, project_id: str) -> Dict[str, Any]:
        """Prepare G2 acceptance scenarios after enforcing mandatory pre-start gates."""
        return self.dispatch_ready_groups(project_id)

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

    def get_architect_model_settings(self) -> Dict[str, Any]:
        return self.arch_registry.get_settings_snapshot()

    def update_architect_model_settings(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return self.arch_registry.apply_settings(payload)

    def test_architect_model_connection(self, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return self.arch_registry.test_connection(payload)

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

    def _resolve_session_display_name(self, sess: SessionState) -> str:
        cur = str(getattr(sess, "project_name", "") or "").strip()
        if cur and cur != sess.project_id:
            return cur
        hdir = Path(sess.handoff_dir) if getattr(sess, "handoff_dir", None) else None
        resolved = resolve_project_display_name(
            sess.project_id,
            handoff_dir=hdir,
            base_dir=self.base_dir,
        )
        if resolved and resolved != cur:
            sess.project_name = resolved
        return resolved or sess.project_id

    def list_projects(self) -> List[Dict[str, Any]]:
        with self._lock:
            out: List[Dict[str, Any]] = []
            for pid in self.store.list_project_ids():
                sess = self.store.load_session(pid)
                if sess is not None:
                    out.append(
                        {
                            "project_id": sess.project_id,
                            "project_name": self._resolve_session_display_name(sess),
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
        self._resolve_session_display_name(sess)
        return sess

    def get_session(self, project_id: str) -> SessionState:
        with self._lock:
            return self._load_session(project_id)

    def is_project_busy(self, project_id: str) -> bool:
        """项目是否存在运行中的控制作业 / 活跃操作 / 架构规划。"""
        pid = str(project_id or "")
        with self._lock:
            if self._active_operations.get(pid):
                return True
            run = self._arch_runs.get(pid) or {}
            if str(run.get("status") or "") == "planning":
                return True
        job_runner = getattr(self, "job_runner", None)
        if job_runner is not None and hasattr(job_runner, "active_jobs_for"):
            if job_runner.active_jobs_for(pid):
                return True
        return False

    def delete_project(self, project_id: str) -> Dict[str, Any]:
        """安全删除 L2 编排层项目状态、会话缓存与工作区（幂等）。"""
        pid = str(project_id or "")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", pid) or ".." in pid:
            raise OrchestratorError(
                "ERR_SCHEMA_INVALID",
                f"非法 project_id: {project_id!r}",
                {"project_id": pid},
            )
        with self._lock:
            if self.is_project_busy(pid):
                details: Dict[str, Any] = {"project_id": pid}
                active = self._active_operations.get(pid)
                if active:
                    details["active_operation"] = active
                raise OrchestratorError(
                    "ERR_EXEC_CONFLICT",
                    "该项目当前有任务正在运行，请先停止或暂停后再删除。",
                    details,
                )
            store_dir = self.store.project_dir(pid)
            workspace_dir = None
            try:
                workspace_dir = self.workspace_mgr.main_workspace(pid) if self.workspace_mgr is not None else None
            except Exception:
                workspace_dir = None
            job_root = getattr(getattr(self, "job_runner", None), "_jobs_root", None)
            job_dir = (Path(job_root) / pid) if job_root is not None else None
            cache_existed = (
                any(str(k).startswith(f"{pid}@") for k in self._bundles)
                or pid in self._runtime_status
                or pid in self._arch_runs
                or pid in self._target_dev_hours
                or bool(self._active_operations.get(pid))
            )
            existed = (
                store_dir.exists()
                or cache_existed
                or bool(workspace_dir is not None and workspace_dir.exists())
                or bool(job_dir is not None and job_dir.exists())
            )
            for key in [k for k in self._bundles if str(k).startswith(f"{pid}@")]:
                self._bundles.pop(key, None)
            self._runtime_status.pop(pid, None)
            self._arch_runs.pop(pid, None)
            self._target_dev_hours.pop(pid, None)
            self._active_operations.pop(pid, None)
            with self._scenario_author_locks_guard:
                self._scenario_author_locks.pop(pid, None)
            self.store._seq_cache.pop(pid, None)
            jr = getattr(self, "job_runner", None)
            if jr is not None and hasattr(jr, "purge_project"):
                jr.purge_project(pid)
        warnings: List[str] = []
        state_result = self.store.delete_project(pid)
        warnings.extend(state_result.get("warnings") or [])
        if job_dir is not None and job_root is not None and job_dir.exists():
            job_root_resolved = Path(job_root).resolve()
            target = job_dir.resolve()
            if target != job_root_resolved and target.is_relative_to(job_root_resolved):
                try:
                    force_rmtree(target)
                except Exception as exc:
                    warnings.append(f"清理作业目录失败: {exc}")
                if target.exists():
                    warnings.append(f"作业目录仍残留: {target.as_posix()}")
            else:
                warnings.append(f"跳过越界作业目录: {target.as_posix()}")
        if workspace_dir is not None and workspace_dir.exists() and self.workspace_mgr is not None:
            ws_root = self.workspace_mgr.workspace_root.resolve()
            target = workspace_dir.resolve()
            if target != ws_root and target.is_relative_to(ws_root):
                try:
                    force_rmtree(target)
                except Exception as exc:
                    warnings.append(f"清理工作区失败: {exc}")
                if target.exists():
                    warnings.append(f"工作区仍残留: {target.as_posix()}")
            else:
                warnings.append(f"跳过越界工作区: {target.as_posix()}")
        return {
            "ok": True,
            "project_id": pid,
            "deleted": bool(existed),
            "warnings": warnings,
        }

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
                "project_name": self._resolve_session_display_name(session),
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
                "prestart_readiness": self.get_prestart_readiness(session),
                "target_dev_hours": self._get_target_dev_hours_locked(session, state),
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
                "project_name": self._resolve_session_display_name(session),
                "spec_version": session.spec_version,
                "qa_final_report_ref": session.qa_final_report_ref,
                "qa_final_report": qa_report,
                "evidence": files_map,
                "artifacts": files_map,
            }

    def _auto_settle_delegated_deliveries(
        self, project_id: str, *, actor: str = "human_director"
    ) -> Dict[str, Any]:
        """Auto-audit and activate L3-merged delegated deliveries under execution ownership.

        When ``integration_owner == "execution"`` and delegation mode is ``delegated``,
        L3 has already verified and merged the package and sent ``merge_audit_receipt``.
        The UI hides legacy L2 receive/activate buttons in this mode, so ``control("step")``
        must settle audited delegated receipts to release budget and unlock downstream waves.
        """
        summary: Dict[str, Any] = {
            "received_groups": [],
            "activated_groups": [],
            "pending_spot_check": [],
            "errors": [],
        }
        if self.integration_owner != INTEGRATION_OWNER_EXECUTION:
            return summary
        delegation_cfg = self._delegation_config()
        if delegation_cfg.get("mode") != "delegated":
            return summary

        with self._lock:
            session = self._load_session(project_id)
            bundle = self._get_bundle(session)
            state = self._load_e1_e8_state(session, bundle)
            dispatched = state.get("dispatched") or {}
            pending = state.get("pending_deliveries") or {}
            to_receive: List[str] = []
            already_accepted: List[str] = []
            for gid, p_rec in pending.items():
                payload = (p_rec or {}).get("delivery_payload") if isinstance(p_rec, dict) else None
                d_rec = dispatched.get(gid) or {}
                if (
                    isinstance(payload, dict)
                    and payload.get("merge_audit_receipt")
                    and d_rec.get("status") not in ("MILESTONE_ACTIVE", "TECH_ACCEPTED")
                ):
                    to_receive.append(gid)
            for gid, d_rec in dispatched.items():
                if (
                    isinstance(d_rec, dict)
                    and d_rec.get("status") == "TECH_ACCEPTED"
                    and str((d_rec.get("receipt") or {}).get("verification_mode") or "") == "delegated_receipt"
                ):
                    already_accepted.append(gid)

        to_activate: List[str] = list(already_accepted)
        for gid in to_receive:
            try:
                rec = self.receive_e8_package(project_id, gid)
                summary["received_groups"].append(gid)
                if isinstance(rec, dict) and rec.get("verdict") == "TECH_ACCEPTED":
                    if gid not in to_activate:
                        to_activate.append(gid)
                elif isinstance(rec, dict) and rec.get("verdict") == "TECH_REJECTED":
                    fail_detail = (rec.get("failure") or {}).get("detail") or "E8 委托回执校验未通过"
                    summary["errors"].append({"group_id": gid, "stage": "receive", "error": str(fail_detail)})
            except Exception as exc:
                summary["errors"].append({"group_id": gid, "stage": "receive", "error": str(exc)})

        for gid in to_activate:
            try:
                self.activate_milestone(project_id, gid, actor=actor)
                summary["activated_groups"].append(gid)
            except OrchestratorError as exc:
                if exc.code == "ERR_GATE_NOT_READY":
                    summary["pending_spot_check"].append(gid)
                else:
                    summary["errors"].append({"group_id": gid, "stage": "activate", "error": str(exc)})
            except Exception as exc:
                summary["errors"].append({"group_id": gid, "stage": "activate", "error": str(exc)})

        return summary

    def control(self, project_id: str, action: str, *, actor: str = "human_director") -> Dict[str, Any]:
        if action == "step":
            # Never hold the project lock across dispatch: missing SYS scenarios may need a slow
            # scenario-authoring LLM call, which dispatch_ready_groups() runs outside self._lock.
            # Sync E8 deliveries & settle delegated L3-merged receipts BEFORE dispatching, so a
            # freshly merged group immediately releases budget & unlocks the next wave.
            synced = self.sync_execution(project_id)
            settled = self._auto_settle_delegated_deliveries(project_id, actor=actor)
            if settled["activated_groups"]:
                try:
                    synced = self.sync_execution(project_id)
                except Exception as exc:
                    logger.warning("Post-settle sync_execution failed [project=%s]: %s", project_id, exc)
            dispatched = self.dispatch_ready_groups(project_id)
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
                "settled": settled,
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
                # 停止当前仅回收在途 claim 并写入可恢复暂停标记（CANCEL_INFLIGHT），
                # 绝不误发永久作废同版本的 REVOKE_SPEC（后者仅供 Delta 升版 v1→v2 使用）。
                self._send_execution_control(
                    project_id,
                    session.spec_version,
                    action="CANCEL_INFLIGHT",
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
                    reserved = rec.get("budget_reserved") or {}
                    has_unsettled_reservation = bool(reserved) and not reserved.get("settled")
                    status_in_flight = str(rec.get("status") or "") in (
                        "DISPATCH_PENDING", "DISPATCHED", "DELIVERED",
                    )
                    if rec.get("status") != "MILESTONE_ACTIVE" and (in_flight or status_in_flight):
                        rec["status"] = "REWORK_REQUESTED"
                        rec["revoked_at"] = utc_now_iso()
                        # A revoked dispatch must never be resent from its
                        # persisted pending event (item 8 x item 4).
                        rec.pop("pending_event", None)
                        state.setdefault("pending_deliveries", {}).pop(gid, None)
                        self._release_group_budget_reservation(session, state, gid)
                    elif rec.get("status") != "MILESTONE_ACTIVE" and has_unsettled_reservation:
                        # 取消运行中任务时，非活跃组只要仍占用未结算预留即释放，
                        # 不再受限于组内是否有 RUNNING/WAITING_VERIFY 任务。
                        self._release_group_budget_reservation(session, state, gid)
                for t in session.tasks.values():
                    if t.state in (TaskStatus.RUNNING, TaskStatus.WAITING_VERIFY):
                        t.state = TaskStatus.READY
                self._save_e1_e8_state(project_id, state)
                self.store.save_session(session)
                self._emit(session, "RUNNING_TASKS_CANCELLED", payload={})
                return {"project_state": session.project_state.value}

            raise OrchestratorError("ERR_CONTROL_INVALID", f"不支持的控制动作: {action}")

    def activate_milestone(self, project_id: str, group_id: str, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        """激活里程碑并在 E8_MILESTONE_ACTIVE 后清理/结清历史投影升级残留。"""
        result = super().activate_milestone(project_id, group_id, *args, **kwargs)
        try:
            with self._lock:
                session = self._load_session(project_id)
                bundle = self._get_bundle(session)
                state = self._load_e1_e8_state(session, bundle)
                if self._resolve_projection_escalations_locked(
                    session, state, str(group_id), utc_now_iso()
                ):
                    self._save_e1_e8_state(project_id, state)
        except Exception as exc:  # 清理失败不影响已成功的里程碑激活
            logger.warning(
                "Failed to resolve projection escalations after activation [project=%s group=%s]: %s",
                project_id, group_id, exc,
            )
        return result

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
