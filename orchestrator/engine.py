from __future__ import annotations

import logging
import shutil
import threading
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, as_completed, wait
from graphlib import TopologicalSorter
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
import yaml

logger = logging.getLogger("orchestrator.engine")

from .budget_guard import BudgetGuard
from .change_request import build_and_export_change_request
from .check_registry import build_project_check_config
from .context_packer import pack_task_context
from .contract_validator import validate_handoff_bundle
from .cpm import KIND_ORDER, compute_cpm, dispatch_priority_key
from .dag_builder import build_task_graph
from .delta_reconciler import reconcile_delta_upgrade
from .estimator import add_rework_delay, apply_estimates, clamp_agent_estimate
from .execution import ExecutionService
from .execution_ai import Calls, Model, ProjectWorkers, validate_model_settings
from .execution_config import load_templates
from .execution_evidence import run_e8_checks
from .execution_integration import IntegrationError
from .execution_remote import ExecutionSpool
from .handoff_loader import compute_file_sha256, load_handoff_bundle, stable_json_sha256
from .integration_contract import build_handoff_contract_descriptor, resolve_integration_policy
from .job_runner import OrchestrationJobRunner
from .project_fsm import transition_project_state
from .schemas import (
    ArtifactFile,
    ArtifactManifest,
    BudgetState,
    ChangeRequest,
    DecisionKind,
    DeltaReport,
    GateDecision,
    GitCommitEntry,
    HandoffBundle,
    OrchestratorError,
    ProjectState,
    SessionState,
    TaskAttemptRecord,
    TaskKind,
    TaskRecord,
    TaskStatus,
    TechProfile,
    VerifyReport,
)
from .state_store import StateStore, force_rmtree, utc_now_iso
from .tech_bootstrap import (
    build_asset_schemas_contract,
    build_state_events_contract,
    get_scenario_dir,
    propose_tech_profile,
)
from .verifier import (
    author_scenarios_for_sys,
    run_level1_checks,
    run_level2_qa,
    should_require_spot_check,
)
from .verifier.scenario_runner import load_scenarios_from_dir
from .workers import ApiWorker, CliWorker, MockWorker, WorkerAdapter, WorkerRegistry, WorkerResult
from .workspace_manager import AttemptWorkspace, WorkspaceManager


class OrchestratorEngine:
    """
    第二层编排器核心控制引擎：
    - 统一管理多项目运行态（StateStore）与沙箱 Git 工作区（WorkspaceManager）；
    - 贯彻双层状态机（7 态项目状态 + 9 态任务状态）、四处零绕过人类门禁、并发槽 + C-1 串行约束；
    - 并发在线程池执行 Worker，主循环单线程按 task_id 字典序验收与合并提交；
    - 支持实时 SSE 事件回调与 Delta RFC 增量热重排。
    """

    def __init__(
        self,
        config: Optional[Dict[str, Any]] = None,
        *,
        base_dir: Optional[Path] = None,
        force_mock: bool = False,
        worker_overrides: Optional[Dict[str, WorkerAdapter]] = None,
    ) -> None:
        self.base_dir = (base_dir or Path.cwd()).resolve()
        self.config: Dict[str, Any] = config or self._load_default_config()
        if force_mock:
            self.config.setdefault("test_mode", {})["all_workers_mock"] = True

        state_root = self._resolve_root(self.config.get("state_root", ".orchestrator/"))
        ws_root = self._resolve_root(self.config.get("workspace_root", "workspace/"))
        redact_patterns = self.config.get("safety", {}).get("redact_patterns")

        self.guard = BudgetGuard(redact_patterns)
        self.store = StateStore(state_root, self.guard)
        self.workspace_mgr = WorkspaceManager(ws_root, self.store)
        template_paths = self.config.get("execution_templates", [])
        if self.config.get("execution_demo", False) and not template_paths:
            template_paths = ["examples/execution/xiyou.yaml"]
        remote = None
        if "execution_remote" in self.config:
            if not force_mock or worker_overrides:
                raise ValueError("execution_remote requires --mock without worker overrides")
            if not {"state_root", "workspace_root"} <= self.config.keys():
                raise ValueError("execution_remote requires explicit state_root and workspace_root")
            remote = ExecutionSpool(self.config["execution_remote"], self.base_dir)
        integ_policy = resolve_integration_policy(self.config)
        default_freeze = integ_policy["non_blocking_params"]["freeze_timeout_hours"]
        require_real_e8 = integ_policy["checks"].get("require_real_e8", False)
        if type(require_real_e8) is not bool or (require_real_e8 and remote):
            raise ValueError("execution_integration.checks.require_real_e8 requires a boolean and a local execution instance")
        self.execution = ExecutionService(state_root, self.workspace_mgr, templates=load_templates(template_paths, self.base_dir),
                                          freeze_hours=self.config.get("execution_freeze_hours", default_freeze),
                                          capacity=self.config.get("execution_capacity"), remote=remote,
                                          e8_check_config=self._e8_check_config if require_real_e8 else None,
                                          force_mock=self.config.get("test_mode", {}).get("all_workers_mock", False))
        self.worker_overrides: Dict[str, WorkerAdapter] = worker_overrides or {}
        self.worker_registry = WorkerRegistry(
            self.config,
            force_mock=force_mock,
            settings_path=state_root / "_runtime_settings.json",
        )

        self._lock = threading.RLock()
        self._execution_workers = ProjectWorkers()
        self._execution_ai_inflight = {}
        self._bundles: Dict[str, HandoffBundle] = {}
        self._sse_listeners: List[Callable[[Dict[str, Any]], None]] = []
        self._auto_threads: Dict[str, threading.Event] = {}
        self._runtime_status: Dict[str, Dict[str, Any]] = {}
        self.job_runner = OrchestrationJobRunner(self, state_root / "orchestration_jobs")

    def _resolve_root(self, raw: str) -> Path:
        p = Path(raw)
        return p if p.is_absolute() else (self.base_dir / p)

    def _load_default_config(self) -> Dict[str, Any]:
        cfg_file = self.base_dir / "orchestrator_runtime.yaml"
        if cfg_file.exists():
            return yaml.safe_load(cfg_file.read_text(encoding="utf-8")) or {}
        return {
            "state_root": ".orchestrator/",
            "workspace_root": "workspace/",
            "ingest": {"auxiliary_files": "compat"},
            "concurrency": {
                "ROLE_TECH_LEAD": 1,
                "ROLE_SYS_DEV": 2,
                "ROLE_NARRATIVE": 1,
                "ROLE_ART_2D": 2,
                "ROLE_AUDIO": 1,
                "ROLE_QA_INTEG": 2,
            },
            "policy": {"max_attempts": 3, "human_spot_check": ["AUD"], "oversized_task_hours": 16},
            "budget": {"project_cost_cap": 50.0, "project_call_cap": 2000, "per_attempt_call_cap": 40},
            "estimation": {"mode": "baseline", "rework_ratio": 0.5},
            "test_mode": {"all_workers_mock": True},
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
        evt = self.store.append_event(session, event_type, task_id=task_id, payload=payload)
        for cb in list(self._sse_listeners):
            try:
                cb(evt)
            except Exception as exc:
                logger.warning("SSE listener callback failed for project=%s event=%s: %s", session.project_id, event_type, exc, exc_info=True)
        return evt

    def _record_runtime_error(self, project_id: str, source: str, exc: BaseException) -> None:
        """记录后台调度或运行期异常至独立内存侧车与事件流，绝不修改 SessionState Schema。"""
        logger.exception("Orchestrator runtime error [project=%s source=%s]: %s", project_id, source, exc)
        err_entry = {
            "source": source,
            "error_type": type(exc).__name__,
            "message": str(exc),
            "occurred_at": utc_now_iso(),
        }
        with self._lock:
            prev = self._runtime_status.get(project_id) or {"error_count": 0}
            self._runtime_status[project_id] = {
                "project_id": project_id,
                "status": "ERROR",
                "error_count": int(prev.get("error_count", 0)) + 1,
                "last_error": err_entry,
                "updated_at": err_entry["occurred_at"],
            }
            try:
                sess = self.store.load_session(project_id)
                if sess is not None:
                    self._emit(sess, "ORCHESTRATOR_ERROR", payload=err_entry)
                    self.store.save_session(sess)
            except Exception as emit_exc:
                logger.error("Failed to emit ORCHESTRATOR_ERROR for project=%s: %s", project_id, emit_exc)

    def get_runtime_status(self, project_id: str) -> Dict[str, Any]:
        """读取独立运行态侧车（不写入 session_state.json，不影响交接描述符摘要）。"""
        with self._lock:
            self._load_session(project_id)
            ev = self._auto_threads.get(project_id)
            auto_running = bool(ev is not None and not ev.is_set())
            sidecar = self._runtime_status.get(project_id)
            return {
                "project_id": project_id,
                "status": sidecar["status"] if sidecar else "OK",
                "auto_running": auto_running,
                "error_count": int(sidecar.get("error_count", 0)) if sidecar else 0,
                "last_error": sidecar.get("last_error") if sidecar else None,
                "updated_at": sidecar.get("updated_at") if sidecar else None,
            }

    def _resolve_max_attempts(self, kind: Optional[TaskKind] = None) -> int:
        policy = self.config.get("policy", {})
        default_max = int(policy.get("max_attempts", 3))
        if kind is None:
            return default_max
        by_kind = policy.get("max_attempts_by_kind")
        if isinstance(by_kind, dict) and kind.value in by_kind:
            return max(1, int(by_kind[kind.value]))
        return default_max

    def _live_qa_config(self) -> Dict[str, Any]:
        qa_cfg = dict(self.config.get("workers", {}).get("ROLE_QA_INTEG", {}))
        qa_cfg.update(self.worker_registry.get_role_spec("ROLE_QA_INTEG"))
        return qa_cfg

    def is_mock_mode(self) -> bool:
        return bool(self.worker_registry.force_mock)

    def get_worker_settings(self) -> Dict[str, Any]:
        return self.worker_registry.get_settings_snapshot()

    def update_worker_settings(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            if self.execution.remote:
                raise OrchestratorError("ERR_EXEC_CONFLICT", "E1/E8 远程试点固定使用 Mock Worker。")
            snap = self.worker_registry.apply_settings(payload)
            self.config.setdefault("test_mode", {})["all_workers_mock"] = self.worker_registry.force_mock
            return snap

    def test_worker_connection(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if self.execution.remote:
            raise OrchestratorError("ERR_EXEC_CONFLICT", "E1/E8 远程试点禁用外部 Worker 连通性测试。")
        return self.worker_registry.test_connection(payload)

    def list_projects(self) -> List[Dict[str, Any]]:
        with self._lock:
            out: List[Dict[str, Any]] = []
            for pid in self.store.list_project_ids():
                sess = self.store.load_session(pid)
                if sess is not None:
                    self._sync_execution(sess, recovery_only=True)
                    out.append({
                        "project_id": sess.project_id,
                        "spec_version": sess.spec_version,
                        "project_state": sess.project_state.value,
                        "scope_tier": sess.scope_tier,
                        "progress_cp": sess.cpm.progress_cp,
                        "progress_all": sess.cpm.progress_all,
                    })
            return out

    def _load_session(self, project_id: str) -> SessionState:
        sess = self.store.load_session(project_id)
        if sess is None:
            raise OrchestratorError("ERR_PROJECT_NOT_FOUND", f"项目 {project_id} 尚未加载。")
        return sess

    def get_session(self, project_id: str) -> SessionState:
        with self._lock:
            sess = self._load_session(project_id)
            self._sync_execution(sess, recovery_only=True)
            return sess

    def get_execution(self, project_id: str) -> Dict[str, Any]:
        with self._lock:
            session = self._load_session(project_id)
            self._sync_execution(session)
            return self.execution.snapshot(session, self._get_bundle(session))

    def execution_ai_settings(self, project_id: str, body=None):
        with self._lock:
            return self.execution.ai_settings(self._load_session(project_id), body)

    def test_execution_ai_connection(self, project_id, body):
        with self._lock:
            self._load_session(project_id)
        spec = validate_model_settings(Model, body)
        if spec.adapter == "mock":
            return {"ok": True, "message": "Mock 模式可用。"}
        if self.execution.force_mock:
            raise OrchestratorError("ERR_EXEC_AI_CONFIG", "固定 Mock 实例仅支持 Mock 连接检查。")
        response = Calls(self.guard).call(spec, '只返回 JSON 对象 {"ping":"ok"}。', {})
        if response.get("ping") != "ok":
            raise OrchestratorError("ERR_EXEC_AI_RESPONSE", "已连接，但模型未返回预期响应。")
        return {"ok": True, "message": "连接成功。"}

    def list_execution_screen_projects(self):
        with self._lock:
            return self.store.list_project_ids()

    def get_execution_screen(self, project_id):
        with self._lock:
            session = self._load_session(project_id)
            snapshot = self.execution.snapshot(session, self._get_bundle(session))
        groups = snapshot["groups"]
        return {
            "project_id": project_id, "spec_version": snapshot["spec_version"],
            "worker_mode": snapshot["worker_mode"], "last_event_seq": snapshot["last_event_seq"],
            "plan_revision": snapshot["plan"]["revision_seq"],
            "groups": [{"group_id": entry["group_id"], "status": entry["status"], "depends_on": entry["depends_on"],
                        "total": entry["expected_items"],
                        "progress": groups.get(entry["group_id"], {}).get("progress", [])}
                       for entry in snapshot["plan"]["groups"]],
        }

    def get_execution_check_index(self, project_id):
        with self._lock:
            session = self._load_session(project_id)
            config = self._e8_check_config(session, self._get_bundle(session))
            return {"production": bool(self.execution.e8_check_config), "config": config}

    def apply_execution_command(self, project_id: str, action: str, body: Dict[str, Any], *, allow_live=True) -> Dict[str, Any]:
        with self._lock:
            session = self._load_session(project_id)
            self._sync_execution(session)
            bundle = self._get_bundle(session)
            if action == "sync":
                return self.execution.sync_remote(session, bundle)
            result = self.execution.command(session, bundle, action, body,
                                            prepare_e8=action == "receive" and self.execution.e8_check_config is not None,
                                            prepare_ai=action in {"dispatch", "submit", "candidate"})
            if action == "activate":
                self._sync_execution(session)
                return {**self.execution.snapshot(session, bundle), "replayed": result["replayed"]}
            prepared = result.get("prepared_ai")
            if prepared:
                if not allow_live:
                    raise OrchestratorError("ERR_EXEC_AI_LOCAL", "真实执行 AI 操作仅供本机同源工作台使用。")
                budget = session.budget.model_copy(update={name: prepared["budget"][name] for name in type(session.budget).model_fields})
                group = prepared.get("group", {})
                key = (project_id, action, group.get("group_id"), prepared.get("item", {}).get("task_id"))
                if key in self._execution_ai_inflight:
                    raise OrchestratorError("ERR_EXEC_CONFLICT", "此执行操作正在调用模型，请稍后刷新。")
                roster = prepared["roster"]
                if action == "submit":
                    discipline = prepared["item"]["discipline"]
                    needed = int(any(agent.discipline == discipline and agent.adapter != "mock" for agent in roster.producers))
                    needed += int(roster.reviewers[discipline].adapter != "mock")
                else:
                    needed = int((roster.dispatch if action == "dispatch" else roster.merge).adapter != "mock")
                pending = sum(count for entry, count in self._execution_ai_inflight.items() if entry[0] == project_id)
                allowed, reason = self.guard.can_dispatch(budget, pending_calls=pending + needed)
                if not allowed or (budget.per_attempt_call_cap and needed > budget.per_attempt_call_cap):
                    raise OrchestratorError("ERR_EXEC_CONFLICT", reason or "单次尝试的调用预算不足。")
                self._execution_ai_inflight[key] = needed
            elif "prepared_e8" not in result:
                return result

        if prepared:
            calls = Calls(self.guard)
            try:
                checked = self._run_execution_ai(session, bundle, action, prepared, calls)
                with self._lock:
                    current = self._load_session(project_id)
                    self._sync_execution(current)
                    return self.execution.command(current, self._get_bundle(current), action, body, checked_ai=checked)
            finally:
                with self._lock:
                    self._execution_ai_inflight.pop(key, None)
                    if calls.count:
                        current = self.store.load_session(project_id)
                        if current:
                            self.guard.record_usage(current.budget, calls=calls.count, cost=calls.cost)
                            self.store.save_session(current)

        # This call owns an isolated checkout, with neither the engine lock nor
        # the execution transaction held while project commands run.
        try:
            checked = run_e8_checks(self.workspace_mgr, session, bundle, result["prepared_e8"],
                                    result["target"], result["check_config"])
        except IntegrationError as exc:
            checked = exc
        except (OSError, ValueError, OrchestratorError) as exc:
            checked = IntegrationError("E8_CHECK_IO", str(exc))
        with self._lock:
            current = self._load_session(project_id)
            self._sync_execution(current)
            return self.execution.command(current, self._get_bundle(current), action, body, checked_e8=checked)

    def _run_execution_ai(self, session, bundle, action, prepared, calls):
        roster = prepared["roster"]
        project = session.project_id
        if action == "submit":
            item = prepared["item"]
            kind = item["discipline"]
            preferred = prepared["group"].get("dispatch_ai", {}).get("assignments", {}).get(item["task_id"])
            agent, slot = self._execution_workers.reserve(project, roster, kind, preferred)
            try:
                artifact = self.execution._produce(
                    session, bundle, prepared["group"], item, prepared["budget"], agent=agent,
                    reviewer=roster.reviewers[kind], calls=calls,
                    review_lock=self._execution_workers.role(project, f"review:{kind}"),
                )
            finally:
                slot.release()
            return {"artifact": artifact, "input_sha256": prepared["input_sha256"]}

        if action == "dispatch":
            if roster.dispatch.adapter == "mock":
                first = prepared["groups"][0]
                result = {"group_id": first["group_id"], "reason": "Mock 分派选择首个就绪组。", "assignments": {
                    task["task_id"]: next(agent.id for agent in roster.producers if agent.discipline == task["discipline"])
                    for task in first["tasks"]}}
            else:
                with self._execution_workers.role(project, "dispatch"):
                    result = calls.call(roster.dispatch, '从符合规则的候选执行组中选一个，将该组每项任务分配给同工种执行 AI。'
                                        '返回 {"group_id":"...","reason":"...","assignments":{"任务 ID":"执行 AI ID"}}。',
                                        {"project_id": project, "spec_version": session.spec_version, "groups": prepared["groups"],
                                         "producers": [{"id": agent.id, "discipline": agent.discipline} for agent in roster.producers]})
            group_id = result.get("group_id")
            chosen = next((group for group in prepared["groups"] if group_id == group["group_id"]), None)
            if not chosen:
                raise OrchestratorError("ERR_EXEC_AI_RESPONSE", "分派 AI 选择了未授权的执行组。")
            assignments = result.get("assignments")
            disciplines = {agent.id: agent.discipline for agent in roster.producers}
            if (not isinstance(assignments, dict) or assignments.keys() != {task["task_id"] for task in chosen["tasks"]}
                    or any(not isinstance(assignments[task["task_id"]], str)
                           or disciplines.get(assignments[task["task_id"]]) != task["discipline"] for task in chosen["tasks"])):
                raise OrchestratorError("ERR_EXEC_AI_RESPONSE", "分派 AI 必须为每项任务选择同工种执行 AI。")
            return {"group_id": group_id, "plan_pin": prepared["plan_pin"],
                    "decision": {"model": roster.dispatch.model or roster.dispatch.provider, "reason": calls.note(result.get("reason")), "assignments": assignments}}

        group = prepared["group"]
        inputs = {tid: {"depends_on": item["depends_on"], "files": prepared["package"]["items"][tid]["files"]}
                  for tid, item in group["items"].items()}
        if roster.merge.adapter == "mock":
            graph = {tid: item["depends_on"] for tid, item in inputs.items()}
            result = {"order": list(TopologicalSorter(graph).static_order()), "summary": "Mock 合流按子项依赖排列。"}
        else:
            with self._execution_workers.role(project, "merge"):
                result = calls.call(roster.merge, '为全部已批子项生成符合依赖的集成顺序和对接说明。'
                                    '返回 {"order":["子项 ID"],"summary":"对接说明"}。禁止添加子项或修改产物。',
                                    {"group_id": group["group_id"], "items": inputs, "bindings": prepared["package"]["bindings"]})
        order = result.get("order")
        if (not isinstance(order, list) or len(order) != len(inputs)
                or any(not isinstance(tid, str) or tid not in inputs for tid in order) or len(set(order)) != len(order)):
            raise OrchestratorError("ERR_EXEC_AI_RESPONSE", "合流 AI 必须列出全部已批子项，每项一次。")
        positions = {tid: index for index, tid in enumerate(order)}
        if any(positions[dep] >= positions[tid] for tid in order for dep in inputs[tid]["depends_on"]):
            raise OrchestratorError("ERR_EXEC_AI_RESPONSE", "合流 AI 的执行顺序违反依赖。")
        return {"package_sha256": prepared["package_sha256"],
                "merge_ai": {"model": roster.merge.model or roster.merge.provider, "order": order, "summary": calls.note(result.get("summary"))}}

    def _e8_check_config(self, session, bundle):
        return build_project_check_config(session, bundle if bundle is not None else self._get_bundle(session),
                                          self.config, self.base_dir)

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
            ok_s and not status_out.strip(),
        )

    def get_project_baseline(self, project_id: str) -> Dict[str, Any]:
        """返回可隔离导入的工程工作区、Git 基线、契约摘要与已生效回执（联调清单 §一.2）。"""
        with self._lock:
            session = self._load_session(project_id)
            self._sync_execution(session, recovery_only=True)
            main_ws = self.workspace_mgr.main_workspace(project_id)
            branch, head, tree, is_clean = self._git_head_and_tree(project_id)
            tech_task = session.tasks.get("TECH-001")
            tech_commit = tech_task.last_commit if tech_task else None
            integ_base_sha = stable_json_sha256({
                "canonical_sha256": session.canonical_sha256,
                "contracts": session.contract_sha256,
                "tech_base": tech_commit,
            })

            def _file_digests(rel_paths: Tuple[str, ...]) -> Dict[str, Optional[str]]:
                out: Dict[str, Optional[str]] = {}
                for rel in rel_paths:
                    fpath = main_ws / rel
                    out[rel] = compute_file_sha256(fpath) if fpath.is_file() else None
                return out

            contract_files = _file_digests((
                "contracts/tech_profile.yaml",
                "contracts/state_events.json",
                "contracts/asset_schemas.json",
            ))
            generated_files = _file_digests((
                "game/src/generated/narrative_index.json",
                "game/src/generated/art_index.json",
                "game/src/generated/audio_index.json",
                "game/src/generated/modules_registry.json",
            ))

            active_receipts: Dict[str, Dict[str, Any]] = {}
            if self.execution.remote_role(session) != "execution":
                _, active_groups = self.execution.reconcile(session, recovery_only=True)
                for grp in active_groups:
                    deliv = grp.get("delivery") or {}
                    active_receipts[grp["group_id"]] = {
                        "checkpoint": grp.get("checkpoint"),
                        "milestone_id": deliv.get("milestone_id"),
                        "candidate_commit": deliv.get("candidate_commit"),
                        "candidate_tree": deliv.get("candidate_tree"),
                        "package_sha256": deliv.get("package_sha256"),
                        "activated_at": deliv.get("activated_at"),
                    }

            return {
                "project_id": session.project_id,
                "spec_version": session.spec_version,
                "workspace_path": main_ws.as_posix(),
                "git_branch": branch,
                "git_head": head,
                "git_tree": tree,
                "is_clean": is_clean,
                "isolated_import_ready": bool(branch == "main" and head and is_clean and tech_commit),
                "tech_commit": tech_commit,
                "integration_baseline_sha256": integ_base_sha,
                "contracts_files": contract_files,
                "generated_files": generated_files,
                "active_receipts": active_receipts,
            }

    def get_project_check_config(self, project_id: str, *, persist: bool = False) -> Dict[str, Any]:
        """返回基于 27 项注册表的项目检查配置、阈值、构建/冒烟命令、场景来源及证据归档位置（联调清单 §一.3）。"""
        with self._lock:
            session = self._load_session(project_id)
            bundle = self._get_bundle(session)
            cfg = build_project_check_config(session, bundle, self.config, self.base_dir)
            if persist:
                rel = self.store.write_evidence_json(
                    project_id,
                    "",
                    f"check_config_{session.spec_version}.json",
                    cfg,
                )
                cfg = {**cfg, "archived_path": rel}
            return cfg

    def get_execution_handoff_contract(self, project_id: str) -> Dict[str, Any]:
        """返回编排层面向执行层的完整联调契约描述（签发权、项目输入、写域上限、基线、27项检查、传输与治理策略）。"""
        with self._lock:
            session = self._load_session(project_id)
            self._sync_execution(session)
            bundle = self._get_bundle(session)
            exec_snap = self.execution.snapshot(session, bundle)
            baseline = self.get_project_baseline(project_id)
            return build_handoff_contract_descriptor(
                session,
                bundle,
                exec_snap,
                baseline,
                self.config,
                self.base_dir,
            )

    def run_project_build_smoke(
        self,
        project_id: str,
        *,
        target_commit: Optional[str] = None,
        stage: str = "E8_RECEIPT",
        group_id: Optional[str] = None,
        force_run: bool = False,
    ) -> Dict[str, Any]:
        """
        针对指定候选提交（隔离 worktree，子进程阶段释放引擎锁，不污染 main）或当前工程基线执行 24 项 INTEG.BUILD.SMOKE，
        保存构建与冒烟完整日志并归档结构化 CheckEvidenceRecord（联调清单 §一.3、§三）。
        """
        from tempfile import TemporaryDirectory

        if target_commit:
            with self._lock:
                session = self._load_session(project_id)
                if self.execution.remote_role(session) == "execution":
                    raise OrchestratorError("ERR_EXEC_CONFLICT", "执行端不能运行编排层构建与冒烟接收检查。")
                git = self.workspace_mgr.git_for(project_id)
                _, head, _, _ = self._git_head_and_tree(project_id)
                target_id = group_id or target_commit[:12]
                ok_c, resolved_commit = git._run_git(["rev-parse", "--verify", f"{target_commit}^{{commit}}"])
                if not ok_c:
                    raise OrchestratorError("ERR_GIT_TARGET_INVALID", f"找不到目标候选提交: {target_commit}")
                resolved_commit = resolved_commit.strip()
                ok_t, resolved_tree = git._run_git(["rev-parse", f"{resolved_commit}^{{tree}}"])
                resolved_tree = resolved_tree.strip() if ok_t else None
                attempt_root = self.workspace_mgr.attempts_root(project_id)
                attempt_root.mkdir(parents=True, exist_ok=True)
                session_snap = session.model_copy(deep=True)
                mock_mode = self.is_mock_mode()

            # 隔离 worktree 内的构建/冒烟耗时子进程完全在锁外执行，不阻塞状态查询与执行层接口
            with TemporaryDirectory(prefix="build-smoke-", dir=attempt_root) as tmp_dir:
                workdir = Path(tmp_dir) / "candidate"
                with self._lock:
                    created = git.create_worktree(workdir, resolved_commit)
                if not created:
                    raise OrchestratorError("ERR_WORKTREE_CREATE", f"无法为提交 {resolved_commit} 创建隔离构建工作树。")
                try:
                    ok, record, log_rel = self.workspace_mgr.run_build_and_smoke(
                        session_snap,
                        target_dir=workdir,
                        stage=stage,
                        target_id=target_id,
                        attempt=1,
                        is_mock_mode=mock_mode,
                        force_run=force_run,
                        candidate_commit=resolved_commit,
                        candidate_tree=resolved_tree,
                        integration_base=head,
                    )
                finally:
                    with self._lock:
                        git.remove_worktree(workdir)

            with self._lock:
                session = self._load_session(project_id)
                safe_id = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in target_id)
                archive_stage = stage if stage in ("E8_RECEIPT", "QA_FINAL_REPORT") else "E8_RECEIPT"
                evidence_rel = self.store.write_evidence_json(
                    project_id,
                    archive_stage,
                    f"build_smoke_{safe_id}.json",
                    record.model_dump(mode="json"),
                )
                self._emit(
                    session,
                    "BUILD_SMOKE_RECORDED",
                    payload={
                        "stage": archive_stage,
                        "target_id": target_id,
                        "result": record.result,
                        "run_mode": record.run_mode,
                        "evidence_path": evidence_rel,
                        "log_path": log_rel,
                    },
                )
                self.store.save_session(session)
                return {
                    "ok": ok,
                    "record": record.model_dump(mode="json"),
                    "evidence_path": evidence_rel,
                    "log_path": log_rel,
                }

        # 未指定 target_commit 时直接作用于主工作区，持锁避免与 E8 receive/activate 的 _clean_main 竞态
        with self._lock:
            session = self._load_session(project_id)
            if self.execution.remote_role(session) == "execution":
                raise OrchestratorError("ERR_EXEC_CONFLICT", "执行端不能运行编排层构建与冒烟接收检查。")
            _, head, head_tree, _ = self._git_head_and_tree(project_id)
            target_id = group_id or session.project_id
            ok, record, log_rel = self.workspace_mgr.run_build_and_smoke(
                session,
                target_dir=self.workspace_mgr.main_workspace(project_id),
                stage=stage,
                target_id=target_id,
                attempt=1,
                is_mock_mode=self.is_mock_mode(),
                force_run=force_run,
                candidate_commit=head,
                candidate_tree=head_tree,
                integration_base=head,
            )
            safe_id = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in target_id)
            archive_stage = stage if stage in ("E8_RECEIPT", "QA_FINAL_REPORT") else "E8_RECEIPT"
            evidence_rel = self.store.write_evidence_json(
                project_id,
                archive_stage,
                f"build_smoke_{safe_id}.json",
                record.model_dump(mode="json"),
            )
            self._emit(
                session,
                "BUILD_SMOKE_RECORDED",
                payload={
                    "stage": archive_stage,
                    "target_id": target_id,
                    "result": record.result,
                    "run_mode": record.run_mode,
                    "evidence_path": evidence_rel,
                    "log_path": log_rel,
                },
            )
            self.store.save_session(session)
            return {
                "ok": ok,
                "record": record.model_dump(mode="json"),
                "evidence_path": evidence_rel,
                "log_path": log_rel,
            }

    def get_project_evidence(self, project_id: str) -> Dict[str, Any]:
        """查询本项目已归档的检查配置、E8 技术证据、QA-FINAL 封版报告及构建冒烟日志。"""
        with self._lock:
            session = self._load_session(project_id)
            files = self.store.list_evidence_files(project_id)
            qa_report = None
            if session.qa_final_report_ref:
                qpath = self.store.project_dir(project_id) / session.qa_final_report_ref
                if qpath.is_file():
                    import json as _json
                    qa_report = _json.loads(qpath.read_text(encoding="utf-8"))
            return {
                "project_id": session.project_id,
                "spec_version": session.spec_version,
                "qa_final_report_ref": session.qa_final_report_ref,
                "qa_final_report": qa_report,
                "files": files,
            }

    def _sync_execution(self, session: SessionState, *, recovery_only: bool = False) -> Set[str]:
        if self.execution.remote_role(session) == "execution":
            # Only the orchestrator projects accepted commits into its engineering DAG.
            return set()
        self._recover_release_rework(session)
        configured = session.project_id in self.execution.template_projects
        bundle = self._get_bundle(session) if not recovery_only and (configured or session.parent_version) else None
        owned, groups = self.execution.reconcile(session, bundle, recovery_only=recovery_only)
        changed = False
        for group in groups:
            receipt = group["delivery"]
            commit = receipt["candidate_commit"]
            for item in group["items"].values():
                if item.get("derived"):
                    continue
                task = session.tasks[item["source_task_id"]]
                if task.state == TaskStatus.SUCCEEDED and task.last_commit == commit:
                    continue
                task.state = TaskStatus.SUCCEEDED
                task.last_commit = commit
                task.produced_in_version = session.spec_version
                task.artifacts = [
                    ArtifactFile(path=file["path"], sha256=file["sha256"])
                    for file in item["versions"][-1]["files"]
                ]
                changed = True
            if not any(entry.commit_hash == commit for entry in session.git_commits):
                session.git_commits.append(GitCommitEntry(
                    commit_hash=commit, spec_version=session.spec_version, task_id=group["group_id"],
                    message=f'Execution package {group["group_id"]}', timestamp=receipt["activated_at"],
                ))
                changed = True
        if changed:
            self._refresh_dependencies_locked(session)
            session.cpm = compute_cpm(list(session.tasks.values()), session.lead_pillars,
                                      concurrency=self.config.get("concurrency", {}))
            self.store.save_session(session)
        return owned

    def _recover_release_rework(self, session: SessionState) -> None:
        if session.project_state != ProjectState.AWAITING_RELEASE:
            return
        rework = self.execution.pending_release_rework(session)
        if rework is not None:
            self._apply_release_rework(session, rework)

    def _apply_release_rework(self, session: SessionState, rework: Dict[str, Any]) -> None:
        self._reset_release_tasks(session, rework["task_ids"])
        for tid in rework["source_ids"]:
            task = session.tasks[tid]
            task.last_commit = None
            task.artifacts = []
            task.produced_in_version = None
        session.qa_final_report_ref = None
        session.project_state = transition_project_state(session.project_state, ProjectState.RUNNING)
        session.gate_decisions.append(GateDecision(
            gate_id="G4", target=session.project_id, option="reject_tasks", note=rework["note"],
            decided_by=rework["decided_by"], decided_at=rework["decided_at"],
            payload={**rework["payload"], "execution_rework_id": rework["rework_id"]},
        ))
        session.cpm = compute_cpm(list(session.tasks.values()), session.lead_pillars,
                                  concurrency=self.config.get("concurrency", {}),
                                  baseline_cp_length=session.cpm.baseline_cp_length_hours)
        self._emit(session, "HUMAN_DECISION", payload={"gate_id": "G4", "option": "reject_tasks",
                   "note": rework["note"], "execution_rework_id": rework["rework_id"]})
        self.store.save_session(session)

    @staticmethod
    def _reset_release_tasks(session: SessionState, task_ids) -> None:
        for tid in sorted(task_ids):
            task = session.tasks[tid]
            task.state = TaskStatus.PENDING
            task.attempts_failed = 0
            task.delay_hours = 0.0
            task.attempt_epoch += 1

    def _get_bundle(self, session: SessionState) -> HandoffBundle:
        if session.project_id in self._bundles:
            b = self._bundles[session.project_id]
            if b.manifest.spec_version == session.spec_version:
                return b
        aux_mode = self.config.get("ingest", {}).get("auxiliary_files", "compat")
        archived = self.store.project_dir(session.project_id) / "handoffs" / session.spec_version
        src = archived if archived.exists() else Path(session.handoff_dir)
        bundle = load_handoff_bundle(src, auxiliary_mode=aux_mode)
        self._bundles[session.project_id] = bundle
        return bundle

    # -----------------------------------------------------------------------
    # Phase A: 加载、校验、断点恢复与增量升版
    # -----------------------------------------------------------------------

    def load_project(
        self,
        handoff_dir: Path,
        *,
        force_new_project: bool = False,
        auxiliary_mode: Optional[str] = None,
        require_execution_template: bool = False,
    ) -> Tuple[SessionState, str]:
        with self._lock:
            aux_mode = auxiliary_mode or self.config.get("ingest", {}).get("auxiliary_files", "compat")
            bundle = load_handoff_bundle(handoff_dir, auxiliary_mode=aux_mode)
            pid = bundle.manifest.project_id
            if self.execution.remote:
                self.execution.remote.match((pid, bundle.manifest.spec_version))
                if force_new_project or bundle.manifest.parent_version:
                    raise OrchestratorError("ERR_EXEC_CONFLICT", "远程试点仅加载独立初始规格。重置或换版须停止旧通道。")
            if require_execution_template and (pid, bundle.manifest.spec_version) not in self.execution.templates:
                raise OrchestratorError("ERR_EXEC_CONFIG", "显式加载的交接包与执行模板的项目或规格不匹配。")
            existing = None if force_new_project else self.store.load_session(pid)

            val = validate_handoff_bundle(
                bundle,
                auxiliary_mode=aux_mode,
                existing_session=existing,
                force_new_project=force_new_project,
            )

            if val.load_mode == "NEW":
                if pid in self.execution.template_projects:
                    self.execution.preflight_template(bundle, build_task_graph(bundle))
                if force_new_project:
                    self.stop_auto_run(pid)
                    self.execution.reset_project(pid)
                    force_rmtree(self.store.project_dir(pid))
                    force_rmtree(self.workspace_mgr.main_workspace(pid))
                return self._init_new_project(bundle, val.warnings), "NEW"

            assert existing is not None
            if val.load_mode == "RESUME":
                self._sync_execution(existing)
                session = self._recover_existing_session(existing, bundle, val.warnings)
                return session, "RESUME"

            # UPGRADE
            old_bundle = self._get_bundle(existing)
            session = self._upgrade_existing_session(existing, old_bundle, bundle, val.warnings)
            return session, "UPGRADE"

    def _init_new_project(self, bundle: HandoffBundle, warnings: List[str]) -> SessionState:
        m = bundle.manifest
        graph = build_task_graph(bundle)
        apply_estimates(graph.tasks, self.config)

        concurrency = self.config.get("concurrency", {})
        cpm_summary = compute_cpm(graph.tasks, m.lead_pillars, concurrency=concurrency)
        tech_prop = propose_tech_profile(bundle)
        state_events, _ = build_state_events_contract(bundle)
        asset_schemas = build_asset_schemas_contract()

        budget_cfg = self.config.get("budget", {})
        budget = BudgetState(
            cost_cap=float(budget_cfg.get("project_cost_cap", 50.0)),
            calls_cap=int(budget_cfg.get("project_call_cap", 2000)),
            per_attempt_call_cap=int(budget_cfg.get("per_attempt_call_cap", 40)),
        )

        canon_hashes = {
            c.canon_id: stable_json_sha256(c.model_dump(mode="json")) for c in bundle.canon_registry.entries
        }
        adr_hashes = {a.adr_id: stable_json_sha256(a.model_dump(mode="json")) for a in bundle.adr_records}

        session = SessionState(
            project_id=m.project_id,
            spec_version=m.spec_version,
            parent_version=m.parent_version,
            canonical_sha256=m.canonical_sha256,
            scope_tier=m.scope_tier,
            lead_pillars=list(m.lead_pillars),
            derived_pillars=list(m.derived_pillars),
            project_state=ProjectState.LOADED,
            handoff_dir=bundle.source_dir,
            tech_profile=tech_prop,
            state_events=state_events,
            asset_schemas=asset_schemas,
            contract_sha256={
                "state_events": state_events.contract_sha256,
                "asset_schemas": asset_schemas.contract_sha256,
            },
            tasks={t.task_id: t for t in graph.tasks},
            edges=graph.edges,
            budget=budget,
            cpm=cpm_summary,
            warnings=list(warnings),
            global_constraints_hashes=dict(bundle.global_constraints_hashes),
            canon_hashes=canon_hashes,
            adr_hashes=adr_hashes,
        )

        self.store.archive_handoff_copy(m.project_id, m.spec_version, Path(bundle.source_dir))
        self.workspace_mgr.ensure_project_workspace(session)
        self._emit(
            session,
            "HANDOFF_ACCEPTED",
            payload={"spec_version": m.spec_version, "canonical_sha256": m.canonical_sha256},
        )
        for w in warnings:
            if w.startswith("WARN_UNHASHED_AUXILIARY_FILE"):
                self._emit(session, "WARN_UNHASHED_AUXILIARY_FILE", payload={"message": w})
        self._emit(
            session,
            "GRAPH_BUILT",
            payload={"node_count": len(graph.tasks), "edge_count": len(graph.edges)},
        )
        session.project_state = transition_project_state(session.project_state, ProjectState.AWAITING_TECH_CONFIRM)
        self._emit(
            session,
            "PROJECT_STATE_CHANGED",
            payload={"project_state": session.project_state.value},
        )
        self._emit(session, "TECH_PROFILE_PROPOSED", payload=tech_prop.model_dump(mode="json"))
        self.store.save_session(session)
        self._bundles[m.project_id] = bundle
        return session

    def _recover_existing_session(
        self, session: SessionState, bundle: HandoffBundle, warnings: List[str]
    ) -> SessionState:
        """§4.3 断点续跑：RUNNING / WAITING_VERIFY 回退为 READY（不计失败），清理残留尝试工作区与预留预算。"""
        session.budget.cost_reserved = 0.0
        session.budget.calls_reserved = 0
        cleaned = self.workspace_mgr.cleanup_all_attempts(session.project_id)
        for task in sorted(session.tasks.values(), key=lambda t: t.task_id):
            if task.state in (TaskStatus.RUNNING, TaskStatus.WAITING_VERIFY):
                task.state = TaskStatus.READY
                self._emit(
                    session,
                    "ATTEMPT_CANCELED",
                    task_id=task.task_id,
                    payload={"reason": "crash_recovery", "attempts_failed_unchanged": task.attempts_failed},
                )
        for w in warnings:
            if w not in session.warnings:
                session.warnings.append(w)
        self._emit(
            session,
            "HANDOFF_ACCEPTED",
            payload={"mode": "RESUME", "cleaned_worktrees": cleaned},
        )
        self.store.save_session(session)
        self._bundles[session.project_id] = bundle
        return session

    def _upgrade_existing_session(
        self,
        session: SessionState,
        old_bundle: HandoffBundle,
        new_bundle: HandoffBundle,
        warnings: List[str],
    ) -> SessionState:
        draft = self.execution.validate_delta(session, new_bundle, build_task_graph(new_bundle))
        self._sync_execution(session)
        reaccept = self.execution.delta_reacceptance(session, draft)
        self.stop_auto_run(session.project_id)
        self.store.archive_handoff_copy(
            session.project_id, new_bundle.manifest.spec_version, Path(new_bundle.source_dir)
        )
        reconcile_delta_upgrade(
            session,
            old_bundle,
            new_bundle,
            config=self.config,
            store=self.store,
            workspace_mgr=self.workspace_mgr,
            aux_warnings=warnings,
            execution_reaccept=reaccept,
        )
        self._bundles[session.project_id] = new_bundle
        return session

    # -----------------------------------------------------------------------
    # 第十一章：四处人类门禁（G1 ~ G4，零绕过）
    # -----------------------------------------------------------------------

    def apply_gate_decision(
        self,
        project_id: str,
        gate_id: str,
        option: str,
        *,
        target: Optional[str] = None,
        note: str = "",
        decided_by: str = "human_director",
        payload: Optional[Dict[str, Any]] = None,
    ) -> SessionState:
        with self._lock:
            session = self.get_session(project_id)
            if self.execution.remote_role(session) == "execution":
                raise OrchestratorError("ERR_EXEC_CONFLICT", "执行端不能操作编排门禁。")
            bundle = self._get_bundle(session)
            payload = payload or {}

            if gate_id == "G1":
                if session.project_state != ProjectState.AWAITING_TECH_CONFIRM:
                    raise OrchestratorError(
                        "ERR_GATE_NOT_READY",
                        f"项目当前状态 {session.project_state.value} 不允许操作 G1。",
                    )
                old_profile_hash = stable_json_sha256(
                    session.tech_profile.model_dump(exclude={"confirmed_by", "confirmed_at"})
                )
                edited = payload.get("tech_profile")
                if isinstance(edited, dict):
                    merged = session.tech_profile.model_dump()
                    for k in ("platform", "language", "render", "data_format", "runtime_harness"):
                        if k in edited:
                            merged[k] = edited[k]
                    session.tech_profile = TechProfile.model_validate(merged)

                session.tech_profile.confirmed_by = decided_by
                session.tech_profile.confirmed_at = utc_now_iso()
                new_profile_hash = stable_json_sha256(
                    session.tech_profile.model_dump(exclude={"confirmed_by", "confirmed_at"})
                )

                # 若 Tier C 升版期间人类修改了技术档案，TECH-001 与全部下游重新判脏
                if session.delta_history and session.delta_history[-1].delta_tier == "TIER_C_CORE_PIVOT":
                    if old_profile_hash != new_profile_hash:
                        for t in session.tasks.values():
                            t.state = TaskStatus.PENDING
                            t.attempt_epoch += 1
                            t.delta_tag = "DIRTY_RERUN"

                state_events, _ = build_state_events_contract(bundle, session.state_events)
                asset_schemas = build_asset_schemas_contract()
                session.state_events = state_events
                session.asset_schemas = asset_schemas
                session.contract_sha256 = {
                    "state_events": state_events.contract_sha256,
                    "asset_schemas": asset_schemas.contract_sha256,
                }
                self.workspace_mgr.write_contracts_to_main(session)
                git_g1 = self.workspace_mgr.git_for(project_id)
                c_g1, ok_g1 = git_g1.commit_all(
                    f"[{session.spec_version}] G1: lock tech_profile and shared contracts",
                    spec_version=session.spec_version,
                )
                if not ok_g1:
                    session.git_sync_pending = True
                if c_g1:
                    session.git_commits.append(c_g1)

                session.gate_decisions.append(
                    GateDecision(
                        gate_id="G1",
                        target=project_id,
                        option=option or "confirm",
                        note=note,
                        decided_by=decided_by,
                        decided_at=utc_now_iso(),
                        payload=payload,
                    )
                )
                session.project_state = transition_project_state(session.project_state, ProjectState.RUNNING)
                self._emit(
                    session,
                    "HUMAN_DECISION",
                    payload={"gate_id": "G1", "option": option, "decided_by": decided_by, "note": note},
                )
                self._emit(
                    session,
                    "PROJECT_STATE_CHANGED",
                    payload={"project_state": session.project_state.value},
                )
                self._refresh_dependencies_locked(session)
                self.store.save_session(session)
                return session

            if gate_id == "G2":
                task_id = target or ""
                task = session.tasks.get(task_id)
                if task is None:
                    raise OrchestratorError("ERR_TASK_NOT_FOUND", f"未找到任务 {task_id}")
                owned_ids = self._sync_execution(session)
                if option == "undo_skip":
                    if task_id in owned_ids:
                        raise OrchestratorError("ERR_EXEC_CONFLICT", f"任务 {task_id} 已由执行层接管，不能通过编排 G2 操作跳过状态。")
                    if task.state != TaskStatus.SKIPPED:
                        raise OrchestratorError("ERR_GATE_NOT_READY", f"任务 {task_id} 不处于 SKIPPED 状态。")
                    task.state = TaskStatus.READY
                    task.skip.waiver = None
                    task.skip.reason = ""
                    # 解除仅因前置阻塞而被标为 BLOCKED 的下游
                    self._unblock_downstream_if_ready_locked(session)
                else:
                    if task.state != TaskStatus.WAITING_DECISION:
                        raise OrchestratorError(
                            "ERR_GATE_NOT_READY",
                            f"任务 {task_id} 当前状态 {task.state.value}，无法执行 G2。",
                        )
                    kind = task.decision_kind
                    if option in ("skip_with_waiver", "skip_and_block"):
                        if task_id in owned_ids:
                            raise OrchestratorError("ERR_EXEC_CONFLICT", f"任务 {task_id} 已由执行层接管，不能通过编排 G2 直接跳过。")
                        waiver = option == "skip_with_waiver"
                        task.state = TaskStatus.SKIPPED
                        task.decision_kind = None
                        task.skip.waiver = waiver
                        task.skip.reason = note or ("豁免放行" if waiver else "阻断下游跳过")
                        self._refresh_dependencies_locked(session)
                    elif option == "reject_upstream":
                        # 联调/终验反打上游已入库零件返工：将指定上游零件连同下游闭包一起打回 PENDING 并注入故障上下文
                        raw_up = payload.get("upstream_task_ids")
                        if isinstance(raw_up, str):
                            upstream_ids = [s.strip() for s in raw_up.split(",") if s.strip()]
                        elif isinstance(raw_up, list):
                            upstream_ids = [str(s).strip() for s in raw_up if str(s).strip()]
                        else:
                            upstream_ids = list(task.suspect_upstream_ids)
                        if not upstream_ids:
                            raise OrchestratorError(
                                "ERR_SCHEMA_INVALID",
                                "G2 反打上游必须指定至少一个 upstream_task_ids。",
                                {"task_id": task_id},
                            )
                        ancestors = self._ancestors_of(session, task_id)
                        invalid_ids = [uid for uid in upstream_ids if uid not in session.tasks or uid not in ancestors]
                        if invalid_ids:
                            raise OrchestratorError(
                                "ERR_INVALID_UPSTREAM_TARGET",
                                f"反打目标 {invalid_ids} 不是任务 {task_id} 的合法上游依赖。",
                                {"task_id": task_id, "invalid": invalid_ids, "valid_ancestors": sorted(ancestors)},
                            )
                        closure = self._downstream_closure(session, set(upstream_ids))
                        exec_conflicts = sorted(
                            (owned_ids & closure)
                            | ({"TECH-001"} if "TECH-001" in upstream_ids and owned_ids else set())
                        )
                        if exec_conflicts:
                            raise OrchestratorError(
                                "ERR_EXEC_CONFLICT",
                                f"反打目标涉及执行层已接管任务或执行基线 {exec_conflicts}，不能由编排 G2 直接重置，请走执行层里程碑打回或 G4 封版退回流程。",
                                {"task_id": task_id, "owned_conflicts": exec_conflicts},
                            )
                        feedback_text = note.strip() or f"下游 {task_id} 联调发现接口或产物缺陷，请按最新反馈修复。"
                        for cid in sorted(closure):
                            ct = session.tasks.get(cid)
                            if not ct:
                                continue
                            ct.state = TaskStatus.PENDING
                            ct.decision_kind = None
                            ct.attempts_failed = 0
                            ct.delay_hours = 0.0
                            ct.attempt_epoch += 1
                            ct.suspect_upstream_ids = []
                            self._clear_staged(project_id, cid)
                            if cid in upstream_ids:
                                ct.guidance_notes.append(f"[G2 联调反打自 {task_id}] {feedback_text}")
                        self._refresh_dependencies_locked(session)
                        self._emit(
                            session,
                            "UPSTREAM_REJECTED",
                            task_id=task_id,
                            payload={
                                "upstream_task_ids": sorted(set(upstream_ids)),
                                "reset_closure": sorted(closure),
                                "note": feedback_text,
                            },
                        )
                        payload = {**payload, "upstream_task_ids": sorted(set(upstream_ids)), "reset_closure": sorted(closure)}
                    elif kind == DecisionKind.SCENARIO_DISPUTE:
                        if option == "rewrite_scenario":
                            # 场景有误：QA 重写场景，不计作者尝试次数
                            sys_item = next(
                                d for d in bundle.system_requirements.stage_deliverables if d.req_id == task.req_id
                            )
                            qa_cfg = self._live_qa_config()
                            _, rels = author_scenarios_for_sys(
                                bundle,
                                sys_item,
                                session.state_events,  # type: ignore[arg-type]
                                self.workspace_mgr.main_workspace(project_id),
                                force_revision_note=note or "依据 G2 争议裁决重写验收场景",
                                is_mock_mode=self.is_mock_mode(),
                                qa_config=qa_cfg,
                            )
                            task.scenario_paths = rels
                            git_sc = self.workspace_mgr.git_for(project_id)
                            c_sc, ok_sc = git_sc.commit_all(
                                f"[{session.spec_version}] scenarios: rewrite for {task.req_id}",
                                task_id=task.task_id,
                                spec_version=session.spec_version,
                            )
                            if not ok_sc:
                                session.git_sync_pending = True
                            if c_sc:
                                session.git_commits.append(c_sc)
                            self._emit(
                                session,
                                "SCENARIO_AUTHORED",
                                task_id=task.task_id,
                                payload={"rewritten": True, "paths": rels},
                            )
                        else:
                            if note:
                                task.guidance_notes.append(f"[G2 争议裁决] {note}")
                        task.state = TaskStatus.READY
                        task.decision_kind = None
                    elif kind == DecisionKind.SPOT_CHECK:
                        if option == "approve":
                            self._finalize_spot_check_approval_locked(session, task)
                        else:
                            # 否决抽检：按实现缺陷重做
                            task.attempts_failed += 1
                            add_rework_delay(task, self.config)
                            if note:
                                task.guidance_notes.append(f"[G2 人工抽检否决] {note}")
                            self._clear_staged(project_id, task.task_id)
                            max_att = self._resolve_max_attempts(task.kind)
                            if task.attempts_failed >= max_att:
                                task.state = TaskStatus.WAITING_DECISION
                                task.decision_kind = DecisionKind.RETRY_EXHAUSTED
                            else:
                                task.state = TaskStatus.READY
                                task.decision_kind = None
                    else:
                        # RETRY_EXHAUSTED 或其他：retry_with_guidance / reassign_mode
                        if note:
                            task.guidance_notes.append(f"[G2 人工指导] {note}")
                        if payload.get("override_worker_mode"):
                            task.override_worker_mode = str(payload["override_worker_mode"])
                        task.attempts_failed = 0
                        task.state = TaskStatus.READY
                        task.decision_kind = None

                session.gate_decisions.append(
                    GateDecision(
                        gate_id="G2",
                        target=task_id,
                        decision_kind=task.decision_kind.value if task.decision_kind else option,
                        option=option,
                        note=note,
                        decided_by=decided_by,
                        decided_at=utc_now_iso(),
                        payload=payload,
                    )
                )
                self._emit(
                    session,
                    "HUMAN_DECISION",
                    task_id=task_id,
                    payload={"gate_id": "G2", "option": option, "note": note},
                )
                session.cpm = compute_cpm(
                    list(session.tasks.values()),
                    session.lead_pillars,
                    concurrency=self.config.get("concurrency", {}),
                    baseline_cp_length=session.cpm.baseline_cp_length_hours,
                )
                self.store.save_session(session)
                return session

            if gate_id == "G3":
                task_id = target or ""
                task = session.tasks.get(task_id)
                if task is None:
                    raise OrchestratorError("ERR_TASK_NOT_FOUND", f"未找到任务 {task_id}")
                if option == "reject_defect":
                    # 驳回需求缺陷结论，改按实现缺陷重做
                    if note:
                        task.guidance_notes.append(f"[G3 驳回需求缺陷] {note}")
                    task.state = TaskStatus.READY
                    task.decision_kind = None
                else:
                    # 默认提交/导出 change_request.yaml
                    impacted = payload.get("impacted_req_ids") or ([task.req_id] if task.req_id else [task_id])
                    cr = build_and_export_change_request(
                        session,
                        self.store,
                        trigger_source=str(payload.get("trigger_source", "playtest_feedback")),
                        impacted_req_ids=list(impacted),
                        problem_statement=str(payload.get("problem_statement", note or "下游验收发现需求问题")),
                        requested_delta=str(payload.get("requested_delta", note or "请第一层按问题陈述调整需求")),
                    )
                    payload = {**payload, "request_id": cr.request_id}

                session.gate_decisions.append(
                    GateDecision(
                        gate_id="G3",
                        target=task_id,
                        decision_kind=DecisionKind.REQUIREMENT_DEFECT.value,
                        option=option,
                        note=note,
                        decided_by=decided_by,
                        decided_at=utc_now_iso(),
                        payload=payload,
                    )
                )
                self._emit(
                    session,
                    "HUMAN_DECISION",
                    task_id=task_id,
                    payload={"gate_id": "G3", "option": option, "note": note},
                )
                self.store.save_session(session)
                return session

            if gate_id == "G4":
                if session.project_state != ProjectState.AWAITING_RELEASE:
                    raise OrchestratorError(
                        "ERR_GATE_NOT_READY",
                        f"项目当前状态 {session.project_state.value} 尚未到达终验待封版阶段。",
                    )
                if option == "reject_tasks":
                    reject_ids = payload.get("task_ids")
                    if not isinstance(reject_ids, list) or not reject_ids or any(
                        not isinstance(tid, str) or tid not in session.tasks for tid in reject_ids
                    ):
                        raise OrchestratorError("ERR_SCHEMA_INVALID", "G4 退回必须指定至少一个有效的 task_id。")
                    rework = self.execution.reject_release(session, set(reject_ids), decided_by, note, payload)
                    if rework is not None:
                        self._apply_release_rework(session, rework)
                        return session
                    self._reset_release_tasks(session, self._downstream_closure(session, set(reject_ids)))
                    session.qa_final_report_ref = None
                    session.project_state = transition_project_state(session.project_state, ProjectState.RUNNING)
                else:
                    # 封版签字并打版本标签 spec/<spec_version>（E7/E8/里程碑生效不可替代 QA-FINAL 与 G4）
                    owned_ids = self._sync_execution(session)
                    qa_task = session.tasks.get("QA-FINAL")
                    if qa_task is None or qa_task.state != TaskStatus.SUCCEEDED:
                        raise OrchestratorError("ERR_GATE_NOT_READY", "QA-FINAL 尚未通过，禁止 G4 封版签字。")
                    unready_owned = sorted(
                        tid for tid in owned_ids
                        if tid in session.tasks
                        and not (
                            session.tasks[tid].state == TaskStatus.SUCCEEDED
                            or (session.tasks[tid].state == TaskStatus.SKIPPED and session.tasks[tid].skip.waiver is True)
                        )
                    )
                    if unready_owned:
                        raise OrchestratorError(
                            "ERR_GATE_NOT_READY",
                            f"执行层接管任务 {unready_owned} 尚未完成 E8 生效回执，不能封版。",
                            {"unready_execution_tasks": unready_owned},
                        )
                    _, rel_commit, rel_tree, _ = self._git_head_and_tree(project_id)
                    git = self.workspace_mgr.git_for(project_id)
                    tag_name, sync_ok = git.tag_release(session.spec_version)
                    if not sync_ok:
                        session.git_sync_pending = True
                    session.project_state = transition_project_state(session.project_state, ProjectState.RELEASED)
                    self._emit(
                        session,
                        "RELEASE_SIGNED",
                        payload={
                            "spec_version": session.spec_version,
                            "tag": tag_name,
                            "release_candidate_commit": rel_commit,
                            "release_candidate_tree": rel_tree,
                            "qa_final_report_ref": session.qa_final_report_ref,
                            "manual_required": session.manual_required_items,
                            "waived_tasks": session.cpm.waived_tasks,
                            "warnings": session.warnings,
                        },
                    )

                session.gate_decisions.append(
                    GateDecision(
                        gate_id="G4",
                        target=project_id,
                        option=option or "sign_release",
                        note=note,
                        decided_by=decided_by,
                        decided_at=utc_now_iso(),
                        payload=payload,
                    )
                )
                self._emit(
                    session,
                    "HUMAN_DECISION",
                    payload={"gate_id": "G4", "option": option, "note": note},
                )
                session.cpm = compute_cpm(
                    list(session.tasks.values()),
                    session.lead_pillars,
                    concurrency=self.config.get("concurrency", {}),
                    baseline_cp_length=session.cpm.baseline_cp_length_hours,
                )
                self.store.save_session(session)
                return session

            raise OrchestratorError("ERR_SCHEMA_INVALID", f"未知门禁编号: {gate_id}")

    def create_change_request(
        self,
        project_id: str,
        *,
        trigger_source: str,
        impacted_req_ids: List[str],
        problem_statement: str,
        requested_delta: str,
    ) -> ChangeRequest:
        with self._lock:
            session = self.get_session(project_id)
            if self.execution.remote_role(session) == "execution":
                raise OrchestratorError("ERR_EXEC_CONFLICT", "执行端不能发起编排层变更单。")
            cr = build_and_export_change_request(
                session,
                self.store,
                trigger_source=trigger_source,
                impacted_req_ids=impacted_req_ids,
                problem_statement=problem_statement,
                requested_delta=requested_delta,
            )
            self.store.save_session(session)
            return cr

    # -----------------------------------------------------------------------
    # 第十二章：调度控制与主循环
    # -----------------------------------------------------------------------

    def control(self, project_id: str, action: str) -> Dict[str, Any]:
        with self._lock:
            session = self.get_session(project_id)
            if self.execution.remote_role(session) == "execution":
                raise OrchestratorError("ERR_EXEC_CONFLICT", "执行端不能操作编排调度控制。")
            if action == "pause":
                self.stop_auto_run(project_id)
                if session.project_state == ProjectState.RUNNING:
                    session.project_state = transition_project_state(session.project_state, ProjectState.PAUSED)
                    self._emit(session, "PROJECT_STATE_CHANGED", payload={"project_state": "PAUSED"})
                    self.store.save_session(session)
                return {"project_state": session.project_state.value}

            if action == "cancel_running":
                if session.project_state != ProjectState.PAUSED:
                    raise OrchestratorError("ERR_CONTROL_INVALID", "仅可在 PAUSED 状态下执行 cancel_running。")
                canceled = []
                for t in sorted(session.tasks.values(), key=lambda x: x.task_id):
                    if t.state == TaskStatus.RUNNING:
                        t.state = TaskStatus.READY
                        canceled.append(t.task_id)
                        self._emit(
                            session,
                            "ATTEMPT_CANCELED",
                            task_id=t.task_id,
                            payload={"reason": "manual_cancel_running"},
                        )
                session.budget.cost_reserved = 0.0
                session.budget.calls_reserved = 0
                self.workspace_mgr.cleanup_all_attempts(project_id)
                self.store.save_session(session)
                return {"project_state": session.project_state.value, "canceled": canceled}

            if action == "resume":
                if session.project_state == ProjectState.PAUSED:
                    session.project_state = transition_project_state(session.project_state, ProjectState.RUNNING)
                    self._emit(session, "PROJECT_STATE_CHANGED", payload={"project_state": "RUNNING"})
                    self.store.save_session(session)
                return {"project_state": session.project_state.value}

            if action == "step":
                if session.project_state not in (ProjectState.PAUSED, ProjectState.RUNNING):
                    raise OrchestratorError(
                        "ERR_CONTROL_INVALID",
                        f"项目处于 {session.project_state.value}，无法单步 step。",
                    )
                was_paused = session.project_state == ProjectState.PAUSED
                if was_paused:
                    session.project_state = transition_project_state(session.project_state, ProjectState.RUNNING)
                dispatched = self.run_wave(project_id, max_tasks=1)
                session = self.get_session(project_id)
                if session.project_state == ProjectState.RUNNING:
                    session.project_state = transition_project_state(session.project_state, ProjectState.PAUSED)
                    self._emit(session, "PROJECT_STATE_CHANGED", payload={"project_state": "PAUSED"})
                    self.store.save_session(session)
                return {"project_state": session.project_state.value, "stepped_tasks": dispatched}

            if action == "auto_start":
                self.start_auto_run(project_id)
                return {"project_state": session.project_state.value, "auto_running": True}

            raise OrchestratorError("ERR_CONTROL_INVALID", f"未知控制命令: {action}")

    def start_auto_run(self, project_id: str) -> None:
        """
        持续非阻塞流式并发调度流水线（消除木桶效应）：
        - 任意一个 Worker 一完成（FIRST_COMPLETED），立刻持锁验收、合并入库、刷新下游并补派新任务；
        - 快任务无需苦等同波次的慢任务结束即可释放槽位与推进下游。
        """
        with self._lock:
            session = self._load_session(project_id)
            if self.execution.remote_role(session) == "execution":
                raise OrchestratorError("ERR_EXEC_CONFLICT", "执行端不能启动编排自动调度。")
            self.stop_auto_run(project_id)
            stop_ev = threading.Event()
            self._auto_threads[project_id] = stop_ev

        def _loop() -> None:
            timeout_map = self.config.get("workers", {})
            max_pool = max(2, sum(max(1, int(v)) for v in self.config.get("concurrency", {}).values()) or 6)
            active_futs: Dict[Future[WorkerResult], Tuple[str, AttemptWorkspace, Dict[str, Any], str, int, int, float]] = {}

            with ThreadPoolExecutor(max_workers=max_pool) as pool:
                def _dispatch_ready_locked() -> None:
                    sess = self.get_session(project_id)
                    execution_owned = self._sync_execution(sess)
                    if sess.project_state != ProjectState.RUNNING:
                        return
                    bundle = self._get_bundle(sess)
                    newly_prepared = self._select_and_prepare_tasks_locked(
                        sess, bundle, execution_owned=execution_owned
                    )
                    for new_tid, prep in newly_prepared.items():
                        a_ws, t_ctx, c_rel, a_no, r_calls, r_cost = prep
                        task = sess.tasks[new_tid]
                        adapter = self._resolve_worker(task)
                        t_sec = int(timeout_map.get(task.role, {}).get("timeout_sec", 300))
                        new_fut = pool.submit(adapter.run, t_ctx, a_ws.attempt_dir, t_sec)
                        active_futs[new_fut] = (new_tid, a_ws, t_ctx, c_rel, a_no, r_calls, r_cost)

                try:
                    while not stop_ev.is_set():
                        # 1. 持锁检查是否可补派新任务到当前空闲槽位
                        with self._lock:
                            _dispatch_ready_locked()

                        if not active_futs:
                            break

                        # 2. 非阻塞流式等待：只要任意 1 个 Worker 完成立即收割并补槽
                        done, _ = wait(list(active_futs.keys()), timeout=0.35, return_when=FIRST_COMPLETED)
                        if not done:
                            continue

                        for fut in done:
                            tid, attempt_ws, ctx, ctx_rel, attempt_no, res_calls, res_cost = active_futs.pop(fut)
                            try:
                                wres = fut.result()
                            except Exception as exc:
                                wres = WorkerResult(ok=False, error_message=str(exc))

                            self._settle_worker_result(
                                project_id,
                                tid,
                                attempt_ws,
                                ctx,
                                ctx_rel,
                                attempt_no,
                                wres,
                                reserved_calls=res_calls,
                                reserved_cost=res_cost,
                                refresh=True,
                            )
                            # 每收割 1 个任务立刻把释放的槽位补满，不必等同批其他任务 commit 结束
                            if not stop_ev.is_set():
                                with self._lock:
                                    _dispatch_ready_locked()
                except Exception as exc:
                    self._record_runtime_error(project_id, "auto_run_loop", exc)
                finally:
                    # 若被 stop_ev / 暂停中止，等待已在途的 worker 结束并统一结清预算与工作区，避免预留泄漏
                    for fut in as_completed(list(active_futs.keys())):
                        tid, attempt_ws, ctx, ctx_rel, attempt_no, res_calls, res_cost = active_futs.pop(fut)
                        try:
                            wres = fut.result()
                        except Exception as exc:
                            wres = WorkerResult(ok=False, error_message=str(exc))
                        try:
                            self._settle_worker_result(
                                project_id,
                                tid,
                                attempt_ws,
                                ctx,
                                ctx_rel,
                                attempt_no,
                                wres,
                                reserved_calls=res_calls,
                                reserved_cost=res_cost,
                                refresh=True,
                            )
                        except Exception as drain_exc:
                            self._record_runtime_error(project_id, "auto_run_drain", drain_exc)
                    with self._lock:
                        if self._auto_threads.get(project_id) is stop_ev:
                            self._auto_threads.pop(project_id, None)

        t = threading.Thread(target=_loop, daemon=True, name=f"orch-auto-{project_id}")
        t.start()

    def stop_auto_run(self, project_id: str) -> None:
        ev = self._auto_threads.pop(project_id, None)
        if ev:
            ev.set()

    def run_until_settled(self, project_id: str, max_waves: int = 30) -> SessionState:
        """持续推进调度波次直到无可执行任务或进入等待门禁/暂停/待封版（多用于自动化测试）。"""
        for _ in range(max_waves):
            sess = self.get_session(project_id)
            if sess.project_state != ProjectState.RUNNING:
                return sess
            dispatched = self.run_wave(project_id)
            if not dispatched:
                return self.get_session(project_id)
        return self.get_session(project_id)

    def _select_and_prepare_tasks_locked(
        self,
        session: SessionState,
        bundle: HandoffBundle,
        *,
        max_tasks: Optional[int] = None,
        execution_owned: Optional[Set[str]] = None,
    ) -> Dict[str, Tuple[AttemptWorkspace, Dict[str, Any], str, int, int, float]]:
        """持锁执行：依赖解锁 -> 四级优先级排序 -> 并发槽与 C-1 过滤 -> 预算预扣 -> 独立场景锁死 -> 准备 worktree 与最小上下文。"""
        project_id = session.project_id
        owned_ids = execution_owned if execution_owned is not None else self._sync_execution(session)
        self._refresh_dependencies_locked(session)

        qa_final = session.tasks.get("QA-FINAL")
        if qa_final and qa_final.state == TaskStatus.SUCCEEDED:
            session.project_state = transition_project_state(
                session.project_state, ProjectState.AWAITING_RELEASE
            )
            self._emit(session, "PROJECT_STATE_CHANGED", payload={"project_state": "AWAITING_RELEASE"})
            self.store.save_session(session)
            return {}

        ready_tasks = [
            t for t in session.tasks.values()
            if t.state == TaskStatus.READY and t.task_id not in owned_ids
        ]
        if not ready_tasks:
            self.store.save_session(session)
            return {}

        ready_tasks.sort(key=lambda t: dispatch_priority_key(t, session.lead_pillars))

        concurrency_cfg = self.config.get("concurrency", {})
        running_counts: Dict[str, int] = {}
        active_reuse_groups: Set[str] = set()
        for t in session.tasks.values():
            if t.state == TaskStatus.RUNNING:
                running_counts[t.role] = running_counts.get(t.role, 0) + 1
                if t.reuse_group:
                    active_reuse_groups.add(t.reuse_group)

        est_reserve_cost = float(self.config.get("budget", {}).get("reserve_cost_per_dispatch", 0.02))
        est_reserve_calls = int(self.config.get("budget", {}).get("reserve_calls_per_dispatch", 1))
        selected: List[Tuple[TaskRecord, int, float]] = []

        for cand in ready_tasks:
            if max_tasks is not None and len(selected) >= max_tasks:
                break
            cap = max(1, int(concurrency_cfg.get(cand.role, 1)))
            used = running_counts.get(cand.role, 0)
            if used >= cap:
                continue
            if cand.reuse_group and cand.reuse_group in active_reuse_groups:
                continue

            # 预算预扣：防止并发多任务同时击穿项目上限
            ok_budget, budget_reason = self.guard.reserve_dispatch(
                session.budget,
                est_calls=est_reserve_calls,
                est_cost=est_reserve_cost,
            )
            if not ok_budget:
                if not selected:
                    session.project_state = transition_project_state(session.project_state, ProjectState.PAUSED)
                    self._emit(session, "BUDGET_EXHAUSTED", payload={"reason": budget_reason})
                    self._emit(session, "PROJECT_STATE_CHANGED", payload={"project_state": "PAUSED"})
                    self.store.save_session(session)
                    return {}
                # 已有部分任务在配额内预留成功，其余任务留待结算后再看剩余预算
                break

            running_counts[cand.role] = used + 1
            if cand.reuse_group:
                active_reuse_groups.add(cand.reuse_group)
            selected.append((cand, est_reserve_calls, est_reserve_cost))

        if not selected:
            self.store.save_session(session)
            return {}

        # 为尚未编写独立验收场景的 SYS 任务锁死场景并提交主干
        scenario_map: Dict[str, List[Dict[str, Any]]] = {}
        authored_any = False
        qa_cfg = self._live_qa_config()
        for task, _, _ in selected:
            if task.kind == TaskKind.SYS and task.req_id:
                existing_scenarios = load_scenarios_from_dir(
                    self.workspace_mgr.main_workspace(project_id), task.req_id
                )
                if not existing_scenarios:
                    sys_item = next(
                        d for d in bundle.system_requirements.stage_deliverables if d.req_id == task.req_id
                    )
                    assert session.state_events is not None
                    sc_specs, sc_rels = author_scenarios_for_sys(
                        bundle,
                        sys_item,
                        session.state_events,
                        self.workspace_mgr.main_workspace(project_id),
                        is_mock_mode=self.is_mock_mode(),
                        qa_config=qa_cfg,
                    )
                    task.scenario_paths = sc_rels
                    authored_any = True
                    self._emit(
                        session,
                        "SCENARIO_AUTHORED",
                        task_id=task.task_id,
                        payload={"paths": sc_rels, "count": len(sc_specs)},
                    )
                    existing_scenarios = sc_specs
                scenario_map[task.task_id] = [s.model_dump(mode="json") for s in existing_scenarios]

        if authored_any:
            git_sc = self.workspace_mgr.git_for(project_id)
            c_sc, ok_sc = git_sc.commit_all(
                f"[{session.spec_version}] scenarios: lock QA acceptance scenarios",
                spec_version=session.spec_version,
            )
            if not ok_sc:
                session.git_sync_pending = True
            if c_sc:
                session.git_commits.append(c_sc)

        prepared: Dict[str, Tuple[AttemptWorkspace, Dict[str, Any], str, int, int, float]] = {}
        for task, res_calls, res_cost in selected:
            task.state = TaskStatus.RUNNING
            task.next_attempt_seq += 1
            attempt_no = task.next_attempt_seq - 1
            if attempt_no < 1:
                attempt_no = 1
                task.next_attempt_seq = 2

            scenario_payloads: List[Dict[str, Any]] = list(scenario_map.get(task.task_id, []))
            if task.kind in (TaskKind.INTEG, TaskKind.QA_FINAL):
                for tid_other, other in sorted(session.tasks.items()):
                    if other.kind == TaskKind.SYS and other.req_id:
                        if task.kind == TaskKind.QA_FINAL or tid_other in task.depends_on:
                            scs = load_scenarios_from_dir(
                                self.workspace_mgr.main_workspace(project_id), other.req_id
                            )
                            scenario_payloads.extend(s.model_dump(mode="json") for s in scs)

            attempt_ws = self.workspace_mgr.create_attempt_workspace(project_id, task.task_id, attempt_no)
            ctx = pack_task_context(session, bundle, task, scenario_payloads=scenario_payloads)
            ctx["attempt"] = attempt_no
            ctx_rel = self.store.write_context(project_id, task.task_id, attempt_no, ctx)

            self._emit(
                session,
                "WORKER_STARTED",
                task_id=task.task_id,
                payload={"attempt": attempt_no, "role": task.role, "context_path": ctx_rel},
            )
            prepared[task.task_id] = (attempt_ws, ctx, ctx_rel, attempt_no, res_calls, res_cost)

        self.store.save_session(session)
        return prepared

    def _pre_verify_l1_locked(
        self,
        session: SessionState,
        bundle: HandoffBundle,
        tid: str,
        attempt_ws: AttemptWorkspace,
        ctx: Dict[str, Any],
        ctx_rel: str,
        attempt_no: int,
        wres: WorkerResult,
        *,
        max_attempts: int,
        reserved_calls: int = 0,
        reserved_cost: float = 0.0,
    ) -> Tuple[bool, Optional[Tuple[TaskRecord, List[str], Any, Dict[str, Any], bool, int]]]:
        """持锁阶段 1：预算核销 -> 越界校验 -> 场景争议 -> L1 确定性检查；通过后返回 L2 审阅输入以便锁外运行 L2。"""
        project_id = session.project_id
        task = session.tasks.get(tid)
        if task is None:
            self.guard.settle_dispatch(
                session.budget,
                reserved_calls=reserved_calls,
                reserved_cost=reserved_cost,
                actual_calls=wres.api_calls,
                actual_cost=wres.cost,
            )
            self.workspace_mgr.cleanup_attempt_workspace(project_id, attempt_ws)
            return False, None

        # 若在途期间已被 cancel_running / Delta 排空取消，只核销资源并清理工作区，绝不污染新状态
        if task.state != TaskStatus.RUNNING:
            self.guard.settle_dispatch(
                session.budget,
                reserved_calls=reserved_calls,
                reserved_cost=reserved_cost,
                actual_calls=wres.api_calls,
                actual_cost=wres.cost,
            )
            self.workspace_mgr.cleanup_attempt_workspace(project_id, attempt_ws)
            return False, None

        task.actual_runtime_sec = round(task.actual_runtime_sec + wres.runtime_sec, 4)

        # 释放预扣并按真实消耗入账，超限立即拒绝产出入库 (O16)
        within_budget = self.guard.settle_dispatch(
            session.budget,
            reserved_calls=reserved_calls,
            reserved_cost=reserved_cost,
            actual_calls=wres.api_calls,
            actual_cost=wres.cost,
        )
        if not within_budget:
            task.state = TaskStatus.READY
            self.workspace_mgr.cleanup_attempt_workspace(project_id, attempt_ws)
            return True, None

        self._emit(
            session,
            "WORKER_FINISHED",
            task_id=tid,
            payload={"attempt": attempt_no, "ok": wres.ok, "runtime_sec": wres.runtime_sec},
        )

        if not wres.ok or wres.manifest is None:
            self._record_attempt_failure_locked(
                session,
                task,
                attempt_no,
                attempt_ws,
                ctx_rel,
                reason=wres.error_message or "Worker 执行失败",
                max_attempts=max_attempts,
            )
            return False, None

        manifest = wres.manifest
        iso_ok, changed_files, violations, patch_rel = self.workspace_mgr.detect_and_check_changes(
            project_id, task, attempt_no, attempt_ws
        )
        if not iso_ok:
            self._emit(
                session,
                "WRITE_VIOLATION",
                task_id=tid,
                payload={"attempt": attempt_no, "violations": violations, "patch_path": patch_rel},
            )
            self._record_attempt_failure_locked(
                session,
                task,
                attempt_no,
                attempt_ws,
                ctx_rel,
                reason=f"越界写入被拦截: {violations}",
                max_attempts=max_attempts,
                patch_rel=patch_rel,
            )
            return False, None

        if manifest.scenario_dispute:
            self.workspace_mgr.cleanup_attempt_workspace(project_id, attempt_ws)
            task.state = TaskStatus.WAITING_DECISION
            task.decision_kind = DecisionKind.SCENARIO_DISPUTE
            task.history.append(
                TaskAttemptRecord(
                    attempt=attempt_no,
                    epoch=task.attempt_epoch,
                    result="SCENARIO_DISPUTE",
                    context_path=ctx_rel,
                    runtime_sec=wres.runtime_sec,
                    summary=str(manifest.scenario_dispute.get("reason", "场景争议")),
                    timestamp=utc_now_iso(),
                )
            )
            self._emit(
                session,
                "TASK_STATE_CHANGED",
                task_id=tid,
                payload={"state": task.state.value, "decision_kind": DecisionKind.SCENARIO_DISPUTE.value},
            )
            return False, None

        task.state = TaskStatus.WAITING_VERIFY

        # Level 1 确定性检查（真实模式下自动透传 runtime_harness 回放测试桩，并绑定目标提交/树）
        _, head_commit, head_tree, _ = self._git_head_and_tree(project_id)
        target_meta = {
            **({"candidate_commit": head_commit} if head_commit else {}),
            **({"candidate_tree": head_tree} if head_tree else {}),
            **({"integration_base": head_commit} if head_commit and task.kind in (TaskKind.INTEG, TaskKind.QA_FINAL) else {}),
        }
        l1 = run_level1_checks(
            session,
            bundle,
            task,
            manifest,
            attempt_ws.attempt_dir,
            changed_files,
            is_mock_mode=self.is_mock_mode(),
            target_meta=target_meta,
        )
        self._emit(
            session,
            "VERIFY_L1_DONE",
            task_id=tid,
            payload={"attempt": attempt_no, "passed": l1.passed, "failed": l1.failed_checks},
        )
        if not l1.passed:
            vrep = VerifyReport(
                task_id=tid,
                attempt=attempt_no,
                level1=l1,
                level2=None,
                created_at=utc_now_iso(),
            )
            rep_rel = self.store.write_report(project_id, tid, attempt_no, vrep.model_dump(mode="json"))
            patch_rel = self.workspace_mgr.save_failed_patch(
                project_id, tid, attempt_no, changed_files, "; ".join(l1.failed_checks)
            )
            self._record_attempt_failure_locked(
                session,
                task,
                attempt_no,
                attempt_ws,
                ctx_rel,
                reason="; ".join(l1.failed_checks),
                max_attempts=max_attempts,
                report_rel=rep_rel,
                patch_rel=patch_rel,
            )
            return False, None

        qa_cfg = dict(self.config.get("workers", {}).get("ROLE_QA_INTEG", {}))
        qa_cfg.update(self.worker_registry.get_role_spec("ROLE_QA_INTEG"))
        return False, (task.model_copy(deep=True), changed_files, l1, qa_cfg, self.is_mock_mode(), task.attempt_epoch)

    def _post_verify_l2_and_merge_locked(
        self,
        session: SessionState,
        bundle: HandoffBundle,
        tid: str,
        attempt_ws: AttemptWorkspace,
        ctx: Dict[str, Any],
        ctx_rel: str,
        attempt_no: int,
        wres: WorkerResult,
        changed_files: List[str],
        l1: Any,
        l2: Any,
        *,
        max_attempts: int,
        expected_epoch: int,
    ) -> bool:
        """持锁阶段 2：校验任务未被中途排空/取消 -> 归档 L2 报告 -> 主线程串行合并入库。"""
        project_id = session.project_id
        task = session.tasks.get(tid)
        if task is None or task.state != TaskStatus.WAITING_VERIFY or task.attempt_epoch != expected_epoch:
            self.workspace_mgr.cleanup_attempt_workspace(project_id, attempt_ws)
            return False
        assert wres.manifest is not None
        manifest = wres.manifest

        self._emit(
            session,
            "VERIFY_L2_DONE",
            task_id=tid,
            payload={"attempt": attempt_no, "decision": l2.decision},
        )
        vrep = VerifyReport(
            task_id=tid,
            attempt=attempt_no,
            level1=l1,
            level2=l2,
            created_at=utc_now_iso(),
        )
        rep_rel = self.store.write_report(project_id, tid, attempt_no, vrep.model_dump(mode="json"))

        if l2.decision == "FAIL":
            req_defects = [f for f in l2.findings if f.result == "FAIL" and f.defect_type == "REQUIREMENT_DEFECT"]
            if req_defects:
                self.workspace_mgr.cleanup_attempt_workspace(project_id, attempt_ws)
                task.state = TaskStatus.WAITING_DECISION
                task.decision_kind = DecisionKind.REQUIREMENT_DEFECT
                task.history.append(
                    TaskAttemptRecord(
                        attempt=attempt_no,
                        epoch=task.attempt_epoch,
                        result="REQUIREMENT_DEFECT",
                        report_path=rep_rel,
                        context_path=ctx_rel,
                        runtime_sec=wres.runtime_sec,
                        summary=req_defects[0].evidence,
                        timestamp=utc_now_iso(),
                    )
                )
                self._emit(
                    session,
                    "TASK_STATE_CHANGED",
                    task_id=tid,
                    payload={"state": task.state.value, "decision_kind": DecisionKind.REQUIREMENT_DEFECT.value},
                )
                return False

            suspect_ups: List[str] = []
            for f in l2.findings:
                if f.result == "FAIL" and f.suspect_upstream_task_id and f.suspect_upstream_task_id not in suspect_ups:
                    suspect_ups.append(f.suspect_upstream_task_id)

            patch_rel = self.workspace_mgr.save_failed_patch(
                project_id, tid, attempt_no, changed_files, l2.notes or "L2 FAIL"
            )
            reason = "; ".join(f.evidence for f in l2.findings if f.result == "FAIL") or "L2 审阅不通过"
            if suspect_ups and task.kind in (TaskKind.INTEG, TaskKind.QA_FINAL):
                self.workspace_mgr.cleanup_attempt_workspace(project_id, attempt_ws)
                task.suspect_upstream_ids = suspect_ups
                task.attempts_failed += 1
                add_rework_delay(task, self.config)
                task.state = TaskStatus.WAITING_DECISION
                task.decision_kind = DecisionKind.RETRY_EXHAUSTED
                task.history.append(
                    TaskAttemptRecord(
                        attempt=attempt_no,
                        epoch=task.attempt_epoch,
                        result="UPSTREAM_SUSPECT",
                        report_path=rep_rel,
                        context_path=ctx_rel,
                        patch_path=patch_rel,
                        runtime_sec=wres.runtime_sec,
                        summary=reason,
                        timestamp=utc_now_iso(),
                    )
                )
                self._emit(
                    session,
                    "TASK_STATE_CHANGED",
                    task_id=tid,
                    payload={
                        "state": task.state.value,
                        "decision_kind": DecisionKind.RETRY_EXHAUSTED.value,
                        "suspect_upstream_ids": suspect_ups,
                    },
                )
                return False

            self._record_attempt_failure_locked(
                session,
                task,
                attempt_no,
                attempt_ws,
                ctx_rel,
                reason=reason,
                max_attempts=max_attempts,
                report_rel=rep_rel,
                patch_rel=patch_rel,
            )
            return False

        if should_require_spot_check(task.kind, self.config) and "skip_spot_check" not in ctx["injected_faults"]:
            self._stage_files_for_spot_check(project_id, tid, attempt_ws.attempt_dir, changed_files)
            self.workspace_mgr.cleanup_attempt_workspace(project_id, attempt_ws)
            task.state = TaskStatus.WAITING_DECISION
            task.decision_kind = DecisionKind.SPOT_CHECK
            task.artifacts = list(manifest.files)
            task.history.append(
                TaskAttemptRecord(
                    attempt=attempt_no,
                    epoch=task.attempt_epoch,
                    result="SPOT_CHECK",
                    report_path=rep_rel,
                    context_path=ctx_rel,
                    runtime_sec=wres.runtime_sec,
                    summary=manifest.summary,
                    timestamp=utc_now_iso(),
                )
            )
            self._emit(
                session,
                "TASK_STATE_CHANGED",
                task_id=tid,
                payload={"state": task.state.value, "decision_kind": DecisionKind.SPOT_CHECK.value},
            )
            return False

        sim_break = "merge_build_break" in ctx.get("injected_faults", [])
        mres = self.workspace_mgr.merge_and_commit_task(
            session,
            task,
            attempt_no,
            attempt_ws,
            changed_files,
            is_mock_mode=self.is_mock_mode(),
            simulate_merge_break=sim_break,
        )
        if not mres.ok:
            self._record_attempt_failure_locked(
                session,
                task,
                attempt_no,
                attempt_ws,
                ctx_rel,
                reason=mres.error_reason,
                max_attempts=max_attempts,
                report_rel=rep_rel,
            )
            return False

        self.workspace_mgr.cleanup_attempt_workspace(project_id, attempt_ws)
        task.state = TaskStatus.SUCCEEDED
        task.decision_kind = None
        task.suspect_upstream_ids = []
        task.artifacts = list(manifest.files)
        task.produced_in_version = session.spec_version
        task.delta_tag = None
        if mres.commit:
            task.last_commit = mres.commit.commit_hash
            session.git_commits.append(mres.commit)
        if task.kind == TaskKind.QA_FINAL:
            if l1.manual_required:
                session.manual_required_items = list(l1.manual_required)
            _, rel_commit, rel_tree, _ = self._git_head_and_tree(project_id)
            check_cfg = build_project_check_config(session, bundle, self.config, self.base_dir)
            qa_records = [r.model_dump(mode="json") for r in l1.check_records]
            if mres.build_smoke_record is not None:
                qa_records.append(mres.build_smoke_record.model_dump(mode="json"))
            qa_archive = {
                "schema_version": "qa_final_report/v1",
                "project_id": session.project_id,
                "spec_version": session.spec_version,
                "attempt": attempt_no,
                "release_candidate_commit": rel_commit,
                "release_candidate_tree": rel_tree,
                "project_check_config_sha256": check_cfg["config_sha256"],
                "qa_verdict": "PASS",
                "verify_report_ref": rep_rel,
                "build_smoke_log_path": mres.build_smoke_log_path,
                "check_records": qa_records,
                "manual_required_items": list(session.manual_required_items),
                "waived_tasks": list(session.cpm.waived_tasks),
                "warnings": list(session.warnings),
                "g4_authority": {
                    "approver": "human_director",
                    "retains_release_and_reject": True,
                    "e7_e8_cannot_replace_qa_final_or_g4": True,
                },
                "created_at": utc_now_iso(),
            }
            session.qa_final_report_ref = self.store.write_evidence_json(
                project_id,
                "QA_FINAL_REPORT",
                f"{session.spec_version}_attempt{attempt_no}.json",
                qa_archive,
            )
        task.history.append(
            TaskAttemptRecord(
                attempt=attempt_no,
                epoch=task.attempt_epoch,
                result="SUCCEEDED",
                report_path=rep_rel,
                context_path=ctx_rel,
                runtime_sec=wres.runtime_sec,
                summary=manifest.summary,
                timestamp=utc_now_iso(),
            )
        )
        self._emit(
            session,
            "MERGE_APPLIED",
            task_id=tid,
            payload={"attempt": attempt_no, "commit": task.last_commit, "files": len(changed_files)},
        )
        self._emit(
            session,
            "TASK_STATE_CHANGED",
            task_id=tid,
            payload={"state": TaskStatus.SUCCEEDED.value},
        )
        return False

    def _settle_worker_result(
        self,
        project_id: str,
        tid: str,
        attempt_ws: AttemptWorkspace,
        ctx: Dict[str, Any],
        ctx_rel: str,
        attempt_no: int,
        wres: WorkerResult,
        *,
        reserved_calls: int = 0,
        reserved_cost: float = 0.0,
        refresh: bool = True,
    ) -> bool:
        """
        三段式结算：持锁 L1 机械检查 -> 锁外执行可能耗时 90s 的 L2 独立 QA 网络审阅 -> 持锁合并提交。
        主工作区改动仍在锁内串行完成，杜绝与执行层 E8 receive/activate 的主干竞争。
        """
        with self._lock:
            sess = self.get_session(project_id)
            task_obj = sess.tasks.get(tid)
            max_attempts = self._resolve_max_attempts(task_obj.kind if task_obj else None)
            bundle = self._get_bundle(sess)
            budget_exceeded, l2_input = self._pre_verify_l1_locked(
                sess,
                bundle,
                tid,
                attempt_ws,
                ctx,
                ctx_rel,
                attempt_no,
                wres,
                max_attempts=max_attempts,
                reserved_calls=reserved_calls,
                reserved_cost=reserved_cost,
            )
            if l2_input is None:
                if refresh:
                    self._post_settlement_refresh_locked(sess, budget_exceeded=budget_exceeded)
                else:
                    self.store.save_session(sess)
                return budget_exceeded
            self.store.save_session(sess)

        task_snap, changed_files, l1, qa_cfg, mock_mode, expected_epoch = l2_input
        try:
            l2 = run_level2_qa(
                task_snap,
                ctx,
                l1,
                bundle,
                attempt_ws.attempt_dir,
                changed_files=changed_files,
                is_mock_mode=mock_mode,
                qa_config=qa_cfg,
            )
        except Exception as exc:
            with self._lock:
                sess = self.get_session(project_id)
                cur = sess.tasks.get(tid)
                if cur is not None and cur.state == TaskStatus.WAITING_VERIFY and cur.attempt_epoch == expected_epoch:
                    cur.state = TaskStatus.READY
                    cur.guidance_notes.append(f"L2 QA 审阅异常（已恢复为 READY 可重试）: {exc}")
                    self.store.save_session(sess)
            raise

        with self._lock:
            sess = self.get_session(project_id)
            bundle = self._get_bundle(sess)
            be = self._post_verify_l2_and_merge_locked(
                sess,
                bundle,
                tid,
                attempt_ws,
                ctx,
                ctx_rel,
                attempt_no,
                wres,
                changed_files,
                l1,
                l2,
                max_attempts=max_attempts,
                expected_epoch=expected_epoch,
            )
            if refresh:
                self._post_settlement_refresh_locked(sess, budget_exceeded=be)
            else:
                self.store.save_session(sess)
            return be

    def _finalize_worker_result_locked(
        self,
        session: SessionState,
        bundle: HandoffBundle,
        tid: str,
        attempt_ws: AttemptWorkspace,
        ctx: Dict[str, Any],
        ctx_rel: str,
        attempt_no: int,
        wres: WorkerResult,
        *,
        max_attempts: int,
        reserved_calls: int = 0,
        reserved_cost: float = 0.0,
    ) -> bool:
        """兼容保留单锁结算入口，内部复用 _pre_verify_l1_locked + run_level2_qa + _post_verify_l2_and_merge_locked。"""
        budget_exceeded, l2_input = self._pre_verify_l1_locked(
            session,
            bundle,
            tid,
            attempt_ws,
            ctx,
            ctx_rel,
            attempt_no,
            wres,
            max_attempts=max_attempts,
            reserved_calls=reserved_calls,
            reserved_cost=reserved_cost,
        )
        if l2_input is None:
            return budget_exceeded
        task_snap, changed_files, l1, qa_cfg, mock_mode, expected_epoch = l2_input
        try:
            l2 = run_level2_qa(
                task_snap,
                ctx,
                l1,
                bundle,
                attempt_ws.attempt_dir,
                changed_files=changed_files,
                is_mock_mode=mock_mode,
                qa_config=qa_cfg,
            )
        except Exception as exc:
            cur = session.tasks.get(tid)
            if cur is not None and cur.state == TaskStatus.WAITING_VERIFY and cur.attempt_epoch == expected_epoch:
                cur.state = TaskStatus.READY
                cur.guidance_notes.append(f"L2 QA 审阅异常（已恢复为 READY 可重试）: {exc}")
                self.store.save_session(session)
            raise
        return self._post_verify_l2_and_merge_locked(
            session,
            bundle,
            tid,
            attempt_ws,
            ctx,
            ctx_rel,
            attempt_no,
            wres,
            changed_files,
            l1,
            l2,
            max_attempts=max_attempts,
            expected_epoch=expected_epoch,
        )

    def _post_settlement_refresh_locked(self, session: SessionState, *, budget_exceeded: bool = False) -> None:
        if budget_exceeded and session.project_state == ProjectState.RUNNING:
            session.project_state = transition_project_state(session.project_state, ProjectState.PAUSED)
            self._emit(
                session,
                "BUDGET_EXHAUSTED",
                payload={"cost": session.budget.cost_used, "calls": session.budget.calls_used},
            )
            self._emit(session, "PROJECT_STATE_CHANGED", payload={"project_state": ProjectState.PAUSED.value})

        self._refresh_dependencies_locked(session)
        if session.tasks.get("QA-FINAL") and session.tasks["QA-FINAL"].state == TaskStatus.SUCCEEDED:
            if session.project_state == ProjectState.RUNNING:
                session.project_state = transition_project_state(
                    session.project_state, ProjectState.AWAITING_RELEASE
                )
                self._emit(session, "PROJECT_STATE_CHANGED", payload={"project_state": "AWAITING_RELEASE"})

        session.cpm = compute_cpm(
            list(session.tasks.values()),
            session.lead_pillars,
            concurrency=self.config.get("concurrency", {}),
            baseline_cp_length=session.cpm.baseline_cp_length_hours,
        )
        self.store.save_session(session)

    def run_wave(
        self,
        project_id: str,
        *,
        max_tasks: Optional[int] = None,
        stream_complete: Optional[bool] = None,
    ) -> List[str]:
        """
        §7.2 调度循环的一轮执行：
        - stream_complete=True（真实模式默认）：as_completed 完成即立刻持锁验收、合并并推送 SSE，消除快慢任务木桶等待；
        - stream_complete=False（Mock 模式默认）：波次结束后按 task_id 字典序确定性提交，保证单测逐字节可复现。
        """
        with self._lock:
            session = self._load_session(project_id)
            if self.execution.remote_role(session) == "execution":
                raise OrchestratorError("ERR_EXEC_CONFLICT", "执行端不能运行编排调度。")
            execution_owned = self._sync_execution(session)
            if session.project_state != ProjectState.RUNNING:
                return []
            bundle = self._get_bundle(session)
            prepared = self._select_and_prepare_tasks_locked(
                session,
                bundle,
                max_tasks=max_tasks,
                execution_owned=execution_owned,
            )
            if not prepared:
                return []
            task_snapshots = [(tid, session.tasks[tid]) for tid in prepared]

        use_stream = (not self.is_mock_mode()) if stream_complete is None else bool(stream_complete)
        timeout_map = self.config.get("workers", {})
        completion_order: List[str] = []

        with ThreadPoolExecutor(max_workers=max(1, len(prepared))) as pool:
            fut_to_tid: Dict[Future[WorkerResult], str] = {}
            for tid, task_snap in task_snapshots:
                attempt_ws, ctx, _, _, _, _ = prepared[tid]
                adapter = self._resolve_worker(task_snap)
                timeout_sec = int(timeout_map.get(task_snap.role, {}).get("timeout_sec", 300))
                fut = pool.submit(adapter.run, ctx, attempt_ws.attempt_dir, timeout_sec)
                fut_to_tid[fut] = tid

            if use_stream:
                for fut in as_completed(fut_to_tid):
                    tid = fut_to_tid[fut]
                    try:
                        wres = fut.result()
                    except Exception as exc:
                        wres = WorkerResult(ok=False, error_message=str(exc))
                    attempt_ws, ctx, ctx_rel, attempt_no, res_calls, res_cost = prepared[tid]
                    self._settle_worker_result(
                        project_id,
                        tid,
                        attempt_ws,
                        ctx,
                        ctx_rel,
                        attempt_no,
                        wres,
                        reserved_calls=res_calls,
                        reserved_cost=res_cost,
                        refresh=True,
                    )
                    completion_order.append(tid)
                return completion_order

            worker_results: Dict[str, WorkerResult] = {}
            for fut, tid in fut_to_tid.items():
                try:
                    worker_results[tid] = fut.result()
                except Exception as exc:
                    worker_results[tid] = WorkerResult(ok=False, error_message=str(exc))

        budget_exceeded = False
        for tid in sorted(prepared.keys()):
            attempt_ws, ctx, ctx_rel, attempt_no, res_calls, res_cost = prepared[tid]
            be = self._settle_worker_result(
                project_id,
                tid,
                attempt_ws,
                ctx,
                ctx_rel,
                attempt_no,
                worker_results[tid],
                reserved_calls=res_calls,
                reserved_cost=res_cost,
                refresh=False,
            )
            if be:
                budget_exceeded = True
        with self._lock:
            session = self.get_session(project_id)
            self._post_settlement_refresh_locked(session, budget_exceeded=budget_exceeded)
            return sorted(prepared.keys())

    # -----------------------------------------------------------------------
    # 内部辅助方法
    # -----------------------------------------------------------------------

    def _resolve_worker(self, task: TaskRecord) -> WorkerAdapter:
        if task.task_id in self.worker_overrides:
            return self.worker_overrides[task.task_id]
        if task.role in self.worker_overrides:
            return self.worker_overrides[task.role]
        return self.worker_registry.build_worker(task.role, override_mode=task.override_worker_mode)

    def _record_attempt_failure_locked(
        self,
        session: SessionState,
        task: TaskRecord,
        attempt_no: int,
        attempt_ws: AttemptWorkspace,
        ctx_rel: str,
        *,
        reason: str,
        max_attempts: int,
        report_rel: Optional[str] = None,
        patch_rel: Optional[str] = None,
    ) -> None:
        self.workspace_mgr.cleanup_attempt_workspace(session.project_id, attempt_ws)
        task.state = TaskStatus.FAILED
        task.attempts_failed += 1
        add_rework_delay(task, self.config)
        task.history.append(
            TaskAttemptRecord(
                attempt=attempt_no,
                epoch=task.attempt_epoch,
                result="FAILED",
                report_path=report_rel,
                context_path=ctx_rel,
                patch_path=patch_rel,
                summary=reason,
                timestamp=utc_now_iso(),
            )
        )
        self._emit(
            session,
            "TASK_STATE_CHANGED",
            task_id=task.task_id,
            payload={"state": TaskStatus.FAILED.value, "attempts_failed": task.attempts_failed, "reason": reason},
        )
        if task.attempts_failed >= max_attempts:
            task.state = TaskStatus.WAITING_DECISION
            task.decision_kind = DecisionKind.RETRY_EXHAUSTED
            self._emit(
                session,
                "TASK_STATE_CHANGED",
                task_id=task.task_id,
                payload={"state": task.state.value, "decision_kind": DecisionKind.RETRY_EXHAUSTED.value},
            )
        else:
            task.state = TaskStatus.READY
            self._emit(
                session,
                "TASK_STATE_CHANGED",
                task_id=task.task_id,
                payload={"state": TaskStatus.READY.value, "reason": "auto_retry"},
            )

    def _stage_files_for_spot_check(
        self, project_id: str, task_id: str, attempt_dir: Path, changed_files: List[str]
    ) -> None:
        staged = self.store.project_dir(project_id) / "staged" / task_id
        if staged.exists():
            force_rmtree(staged)
        staged.mkdir(parents=True, exist_ok=True)
        for rel in changed_files:
            src = attempt_dir / rel
            if src.exists() and src.is_file():
                dst = staged / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)

    def _clear_staged(self, project_id: str, task_id: str) -> None:
        staged = self.store.project_dir(project_id) / "staged" / task_id
        force_rmtree(staged)

    def _finalize_spot_check_approval_locked(self, session: SessionState, task: TaskRecord) -> None:
        staged = self.store.project_dir(session.project_id) / "staged" / task.task_id
        main_ws = self.workspace_mgr.main_workspace(session.project_id)
        if staged.exists():
            for p in staged.rglob("*"):
                if p.is_file():
                    rel = p.relative_to(staged)
                    dst = main_ws / rel
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(p, dst)
        task.state = TaskStatus.SUCCEEDED
        task.decision_kind = None
        task.produced_in_version = session.spec_version
        self.workspace_mgr.regenerate_shared_generated_files(session)
        git = self.workspace_mgr.git_for(session.project_id)
        commit, sync_ok = git.commit_all(
            f"[{session.spec_version}] {task.task_id}: {task.title} (spot-check approved)",
            task_id=task.task_id,
            spec_version=session.spec_version,
        )
        if not sync_ok:
            session.git_sync_pending = True
        if commit:
            task.last_commit = commit.commit_hash
            session.git_commits.append(commit)
        self._clear_staged(session.project_id, task.task_id)
        self._emit(
            session,
            "MERGE_APPLIED",
            task_id=task.task_id,
            payload={"commit": task.last_commit, "spot_check_approved": True},
        )
        self._emit(
            session,
            "TASK_STATE_CHANGED",
            task_id=task.task_id,
            payload={"state": TaskStatus.SUCCEEDED.value, "spot_check_approved": True},
        )
        self._refresh_dependencies_locked(session)

    def _refresh_dependencies_locked(self, session: SessionState) -> None:
        """按拓扑逐层把前置已满足的 PENDING 解锁为 READY，被非豁免 SKIPPED/BLOCKED 阻断的置为 BLOCKED。"""
        changed = True
        while changed:
            changed = False
            for t in sorted(session.tasks.values(), key=lambda x: (KIND_ORDER[x.kind], x.task_id)):
                if t.state not in (TaskStatus.PENDING, TaskStatus.BLOCKED):
                    continue
                preds = [session.tasks[d] for d in t.depends_on if d in session.tasks]
                has_blocker = any(
                    p.state == TaskStatus.BLOCKED or (p.state == TaskStatus.SKIPPED and p.skip.waiver is False)
                    for p in preds
                )
                all_satisfied = all(
                    p.state == TaskStatus.SUCCEEDED or (p.state == TaskStatus.SKIPPED and p.skip.waiver is True)
                    for p in preds
                )
                if has_blocker and t.state != TaskStatus.BLOCKED:
                    t.state = TaskStatus.BLOCKED
                    changed = True
                elif not has_blocker and t.state == TaskStatus.BLOCKED:
                    t.state = TaskStatus.READY if all_satisfied else TaskStatus.PENDING
                    changed = True
                elif all_satisfied and t.state == TaskStatus.PENDING:
                    t.state = TaskStatus.READY
                    changed = True

    def _unblock_downstream_if_ready_locked(self, session: SessionState) -> None:
        self._refresh_dependencies_locked(session)

    def _ancestors_of(self, session: SessionState, target_id: str) -> Set[str]:
        """计算 DAG 中 target_id 的全部传递上游祖先集合（不含自身）。"""
        rev_adj: Dict[str, List[str]] = {}
        for src, dst in session.edges:
            rev_adj.setdefault(dst, []).append(src)
        visited: Set[str] = set()
        q = list(rev_adj.get(target_id, []))
        while q:
            curr = q.pop(0)
            if curr not in visited:
                visited.add(curr)
                q.extend(rev_adj.get(curr, []))
        return visited

    def _downstream_closure(self, session: SessionState, seeds: Set[str]) -> Set[str]:
        adj: Dict[str, List[str]] = {}
        for src, dst in session.edges:
            adj.setdefault(src, []).append(dst)
        visited = set(seeds)
        q = list(seeds)
        while q:
            curr = q.pop(0)
            for nxt in adj.get(curr, []):
                if nxt not in visited:
                    visited.add(nxt)
                    q.append(nxt)
        return visited

    def build_task_trace(self, project_id: str, task_id: str) -> Dict[str, Any]:
        """§12.1 全链血缘：任务 -> req_id -> GDD-Mxx -> ST_*/EVT_*/IN_* -> CANON/ADR -> Git 提交。"""
        with self._lock:
            session = self.get_session(project_id)
            bundle = self._get_bundle(session)
            task = session.tasks.get(task_id)
            if task is None:
                raise OrchestratorError("ERR_TASK_NOT_FOUND", f"未找到任务 {task_id}")

            gdd = next((m.model_dump(mode="json") for m in bundle.gdd_index.modules if m.gdd_id == task.gdd_ref), None)
            states: List[str] = []
            events: List[str] = []
            inputs: List[str] = []
            canons: List[str] = []
            if session.state_events:
                ref_key = task.req_id or ""
                states = [s.id for s in session.state_events.states if ref_key in s.referenced_by]
                events = [e.id for e in session.state_events.events if ref_key in e.referenced_by]
                inputs = [i.id for i in session.state_events.inputs if i.req_id == ref_key]

            for n in bundle.narrative_requirements.stage_deliverables:
                if n.req_id == task.req_id:
                    canons = list(n.canon_refs)

            adr_ids = [
                a.adr_id
                for a in bundle.adr_records
                if (task.req_id and task.req_id in a.impacted_refs) or (task.gdd_ref and task.gdd_ref in a.impacted_refs)
            ]
            commits = [c.model_dump(mode="json") for c in session.git_commits if c.task_id == task_id]
            return {
                "task_id": task_id,
                "req_id": task.req_id,
                "gdd_module": gdd,
                "state_ids": states,
                "event_ids": events,
                "input_ids": inputs,
                "canon_refs": canons,
                "adr_refs": adr_ids,
                "produced_in_version": task.produced_in_version,
                "last_commit": task.last_commit,
                "commits": commits,
                "artifacts": [a.model_dump(mode="json") for a in task.artifacts],
            }

    def get_task_detail(self, project_id: str, task_id: str) -> Dict[str, Any]:
        with self._lock:
            session = self.get_session(project_id)
            task = session.tasks.get(task_id)
            if task is None:
                raise OrchestratorError("ERR_TASK_NOT_FOUND", f"未找到任务 {task_id}")

            pdir = self.store.project_dir(project_id)
            latest_context = None
            latest_report = None
            for rec in reversed(task.history):
                if not latest_context and rec.context_path and (pdir / rec.context_path).exists():
                    latest_context = (pdir / rec.context_path).read_text(encoding="utf-8")
                if not latest_report and rec.report_path and (pdir / rec.report_path).exists():
                    latest_report = (pdir / rec.report_path).read_text(encoding="utf-8")
            # 若尚无 history 但已写过 context
            if latest_context is None:
                cands = sorted((pdir / "contexts" / task_id).glob("*/task_context.json")) if (pdir / "contexts" / task_id).exists() else []
                if cands:
                    latest_context = cands[-1].read_text(encoding="utf-8")

            scenarios = []
            if task.req_id:
                main_ws = self.workspace_mgr.main_workspace(project_id)
                sc_file = main_ws / get_scenario_dir(task.req_id) / "index.yaml"
                if sc_file.exists():
                    scenarios = (yaml.safe_load(sc_file.read_text(encoding="utf-8")) or {}).get("scenarios", [])

            return {
                "task": task.model_dump(mode="json"),
                "latest_context": latest_context,
                "latest_report": latest_report,
                "scenarios": scenarios,
                "trace": self.build_task_trace(project_id, task_id),
            }

    def inject_demo_fault(self, project_id: str, task_id: str, faults: List[str]) -> SessionState:
        """供测试及可视化界面注入演示故障（如 write_violation / req_defect_valid / fail_once 等）。"""
        with self._lock:
            session = self.get_session(project_id)
            if (self.execution.remote or not self.worker_registry.get_settings_snapshot()["force_mock"]
                    or self.execution.ai_settings(session)["effective_mode"] == "api"):
                raise OrchestratorError("ERR_EXEC_CONFLICT", "故障注入仅在隔离的 Mock 演示中可用。")
            if task_id not in session.tasks:
                raise OrchestratorError("ERR_TASK_NOT_FOUND", f"未找到任务 {task_id}")
            if faults:
                session.demo_faults[task_id] = list(faults)
            else:
                session.demo_faults.pop(task_id, None)
            self.store.save_session(session)
            return session
