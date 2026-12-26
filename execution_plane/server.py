"""Standalone L3 Execution Plane runtime and HTTP/SSE server (zero orchestrator imports)."""

from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait as futures_wait
import json
import logging
import mimetypes
import os
from pathlib import Path
import re
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse, urlsplit
import yaml

from se_contracts.budget import BudgetGuard
from se_contracts.check_registry import build_project_check_config
from se_contracts.contracts_builder import (
    build_asset_schemas_contract,
    build_state_events_contract,
    get_task_writable_paths,
    propose_tech_profile,
)
from se_contracts.handoff import load_handoff_bundle, resolve_project_display_name
from se_contracts.hashing import stable_json_sha256
from se_contracts.schemas import (
    SAFE_IDENTIFIER_RE,
    AssetSchemasContract,
    BudgetState,
    HandoffBundle,
    OrchestratorError,
    ProjectState,
    SessionState,
    StateEventsContract,
    TaskKind,
    TaskRecord,
    TaskStatus,
    TechProfile,
)
from se_contracts.write_scope import get_scenario_dir

from .config import load_templates
from .integ_runtime import build_task as _build_integ_runtime_task
from se_contracts.release_plan import runtime_task
from .remote import ExecutionSpool, HttpProtocolRemote
from .service import ExecutionService

logger = logging.getLogger("execution_plane.server")
_DISCONNECT_ERRORS = (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)
_AUTORUN_LOCK_REGISTRY_GUARD = threading.Lock()
# R-01 跨组链式自动推进的默认终态/重放缓存上限（详见 docs/r01_autorun_chain.md）。
# 链式自动推进只把「已激活」视为可继续的终态；TECH_ACCEPTED / DELIVERED 仍处于
# 人工激活门或 L2 交接边界，TECH_REJECTED 是失败终态，均不可配置为可继续终态。
_AUTORUN_CHAIN_TERMINAL_STATUSES = ("MILESTONE_ACTIVE",)
_AUTORUN_CHAIN_REPLAY_LIMIT = 64


def _autorun_chain_clock() -> float:
    """单调时钟（秒）。测试可替换本函数以验证时间预算。"""
    # perf_counter() has sub-microsecond resolution on Windows, whereas
    # time.monotonic() can stay on the same tick for consecutive calls and
    # make tiny positive budgets non-deterministic.
    return time.perf_counter()

LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
STATIC_MAP = {
    "/": "index.html",
    "/index.html": "index.html",
    "/styles.css": "styles.css",
    "/app.js": "app.js",
    "/workflow_dag.js": "workflow_dag.js",
    "/execution.js": "execution.js",
    "/execution-checks.js": "execution-checks.js",
    "/screen.html": "screen.html",
    "/screen.js": "screen.js",
}


def is_local_operator(handler: BaseHTTPRequestHandler) -> bool:
    client = handler.client_address[0] if handler.client_address else ""
    if client not in LOCAL_HOSTS:
        return False
    origin = handler.headers.get("Origin")
    if origin:
        parsed = urlsplit(origin)
        if parsed.scheme != "http" or parsed.hostname not in LOCAL_HOSTS:
            return False
    return True


def _build_local_session_from_bundle(
    bundle: HandoffBundle,
    handoff_dir: Path,
    config: Dict[str, Any],
    *,
    engine_plugin_id: Optional[str] = None,
    selection_source: Optional[str] = None,
    base_dir: Optional[Path] = None,
) -> SessionState:
    """Build a standalone L3 mirror SessionState directly from an immutable L1 handoff bundle."""
    if isinstance(engine_plugin_id, str):
        engine_plugin_id = engine_plugin_id.strip().lower() or None
    tasks: Dict[str, TaskRecord] = {}
    tasks["TECH-001"] = TaskRecord(
        task_id="TECH-001",
        title="技术定型与共享契约骨架",
        kind=TaskKind.TECH,
        dev_stage="DEV_STAGE_1",
        role="ROLE_TECH_LEAD",
        priority="P0",
        depends_on=[],
        writable_paths=get_task_writable_paths(TaskKind.TECH, engine_plugin_id=engine_plugin_id),
    )
    mod_children: Dict[str, List[str]] = {m.gdd_id: [] for m in bundle.gdd_index.modules}

    def _add(req_id: str, title: str, kind: TaskKind, role: str, gdd_ref: str, priority: str, reuse: Optional[str] = None) -> None:
        scopes = get_task_writable_paths(kind, req_id=req_id, engine_plugin_id=engine_plugin_id)
        tasks[req_id] = TaskRecord(
            task_id=req_id,
            title=title,
            kind=kind,
            dev_stage="DEV_STAGE_2",
            role=role,
            req_id=req_id,
            gdd_ref=gdd_ref,
            priority=priority,
            reuse_group=reuse,
            depends_on=["TECH-001"],
            writable_paths=scopes,
            scenario_paths=[f"{get_scenario_dir(req_id)}index.yaml"] if kind == TaskKind.SYS else [],
        )
        if gdd_ref in mod_children:
            mod_children[gdd_ref].append(req_id)

    for s in bundle.system_requirements.stage_deliverables:
        _add(s.req_id, s.title, TaskKind.SYS, "ROLE_SYS_DEV", s.linked_gdd_ref, s.priority)
    for n in bundle.narrative_requirements.stage_deliverables:
        _add(n.req_id, n.title, TaskKind.NAR, "ROLE_NARRATIVE", n.linked_gdd_ref, n.priority)
    for a in bundle.art_requirements.stage_deliverables:
        _add(a.req_id, a.title, TaskKind.ART, "ROLE_ART_2D", a.linked_gdd_ref, a.priority, a.reuse_group)
    for au in bundle.audio_requirements.stage_deliverables:
        _add(au.req_id, au.title, TaskKind.AUD, "ROLE_AUDIO", au.linked_gdd_ref, au.priority)

    integ_ids: List[str] = []
    for mod in bundle.gdd_index.modules:
        iid = f"INTEG-{mod.gdd_id}"
        tasks[iid] = TaskRecord(
            task_id=iid,
            title=f"{mod.title} · 模块联调",
            kind=TaskKind.INTEG,
            dev_stage="DEV_STAGE_3",
            role="ROLE_TECH_LEAD",
            gdd_ref=mod.gdd_id,
            priority=mod.priority,
            depends_on=mod_children.get(mod.gdd_id) or ["TECH-001"],
            writable_paths=[f"game/src/modules/{mod.gdd_id.lower()}/", f"game/tests/integration/{mod.gdd_id.lower()}/"],
        )
        integ_ids.append(iid)
    # 正式运行时联调任务：依赖全部生产任务，TG-INTEG-RUNTIME 组承载；
    # INTEG-<module> 控制面节点保持原样（见 integ_runtime 模块说明）。
    production_ids = [tid for children in mod_children.values() for tid in children]
    if config.get("integration_owner") == "execution":
        task = runtime_task(production_ids, engine=engine_plugin_id)
        tasks[task.task_id] = task
        integ_ids.append(task.task_id)
    elif production_ids:
        integ_task = _build_integ_runtime_task(production_ids, engine=engine_plugin_id)
        tasks[integ_task.task_id] = integ_task
    tasks["QA-FINAL"] = TaskRecord(
        task_id="QA-FINAL",
        title="全链路封版终验",
        kind=TaskKind.QA_FINAL,
        dev_stage="DEV_STAGE_4",
        role="ROLE_QA_INTEG",
        priority="P0",
        depends_on=integ_ids or ["TECH-001"],
        writable_paths=[],
    )

    tech_profile = propose_tech_profile(
        bundle,
        engine_plugin_id=engine_plugin_id,
        selection_source=selection_source or ("l3_handoff_explicit" if engine_plugin_id else "l3_registry_default"),
    )
    se_contract, _ = build_state_events_contract(bundle)
    asset_contract = build_asset_schemas_contract()
    budget_cfg = config.get("budget", {})
    display_name = resolve_project_display_name(
        bundle.manifest.project_id,
        manifest=bundle.manifest,
        handoff_dir=handoff_dir,
        master_gdd_markdown=bundle.master_gdd_markdown,
        base_dir=base_dir,
    )
    return SessionState(
        project_id=bundle.manifest.project_id,
        project_name=display_name,
        spec_version=bundle.manifest.spec_version,
        parent_version=bundle.manifest.parent_version,
        scope_tier=bundle.manifest.scope_tier,
        lead_pillars=list(bundle.manifest.lead_pillars),
        handoff_dir=str(handoff_dir.resolve()),
        canonical_sha256=bundle.manifest.canonical_sha256,
        project_state=ProjectState.RUNNING,
        tech_profile=tech_profile,
        state_events=se_contract,
        asset_schemas=asset_contract,
        contract_sha256={
            "tech_profile.yaml": stable_json_sha256(tech_profile.model_dump(mode="json", exclude={"confirmed_at", "confirmed_by"})),
            "state_events.json": stable_json_sha256(se_contract.model_dump(mode="json")),
            "asset_schemas.json": stable_json_sha256(asset_contract.model_dump(mode="json")),
        },
        tasks=tasks,
        budget=BudgetState(
            cost_cap=float(budget_cfg.get("project_cost_cap", 50.0)),
            calls_cap=int(budget_cfg.get("project_call_cap", 2000)),
            per_attempt_call_cap=int(budget_cfg.get("per_attempt_call_cap", 40)),
        ),
    )


class StandaloneExecutionRuntime:
    """Self-contained L3 runtime process managing its own SQLite, AI Roster, and protocol spool."""

    def __init__(self, config: Dict[str, Any], *, base_dir: Path, force_mock: bool = False) -> None:
        self.base_dir = base_dir.resolve()
        self.config = dict(config or {})
        raw_state = Path(self.config.get("state_root", ".execution_plane/"))
        self.state_root = raw_state if raw_state.is_absolute() else (self.base_dir / raw_state).resolve()
        self.state_root.mkdir(parents=True, exist_ok=True)
        self.guard = BudgetGuard(self.config.get("safety", {}).get("redact_patterns"))

        template_paths = list(self.config.get("execution_templates") or [])
        if self.config.get("execution_demo"):
            default_tpl = str(self.base_dir / "examples" / "execution" / "xiyou.yaml")
            if default_tpl not in template_paths and Path(default_tpl).is_file():
                template_paths.append(default_tpl)
        templates = load_templates(template_paths, self.base_dir) if template_paths else {}
        remote_cfg = self.config.get("execution_remote")
        if remote_cfg:
            remote = ExecutionSpool(remote_cfg, self.base_dir)
        elif self.config.get("execution_http_bridge"):
            raw_shared = str(self.config.get("shared_blob_dir") or os.environ.get("SE_SHARED_BLOB_DIR") or "").strip()
            if raw_shared:
                shared_path = Path(raw_shared)
                if not shared_path.is_absolute():
                    shared_path = (self.base_dir / shared_path).resolve()
                remote = HttpProtocolRemote(self.state_root, blob_root=shared_path, shared_blob_mode=True)
            else:
                remote = HttpProtocolRemote(self.state_root)
        else:
            remote = None

        self.integration_owner = self._integration_config()[0]
        self.total_merge_require_human_approval = self._integration_config()[1]
        self._pending_total_events: list = []
        total_merger = self._build_total_merger(remote)
        self.service = ExecutionService(
            self.state_root,
            workspace_mgr=None,
            templates=templates,
            freeze_hours=int(self.config.get("execution_freeze_hours", 72)),
            capacity=self.config.get("execution_capacity"),
            remote=remote,
            force_mock=bool(force_mock or self.config.get("test_mode", {}).get("all_workers_mock", False)),
            e8_adapter=None,
            guard=self.guard,
            review_excerpt_limit=self._review_budget_config()["file_char_limit"],
            review_total_budget=self._review_budget_config()["total_char_limit"],
            repair_policy=self.config.get("execution_repair"),
            total_merger=total_merger,
            integration_owner=self.integration_owner,
            total_merge_require_human_approval=self.total_merge_require_human_approval,
            delegation_target_branch=self._delegation_target_branch(),
            # E12 调度压力可用工时（顶层配置键 schedule_available_hours；
            # 缺省 None 时 service 再看 SE_SCHEDULE_AVAILABLE_HOURS，
            # 都没有则状态报告保持旧式无压力字段）。
            schedule_available_hours=self.config.get("schedule_available_hours"),
        )
        for event_args, event_kwargs in self._pending_total_events:
            self.service.record_total_event(*event_args, **event_kwargs)
        self._pending_total_events = []
        self._lock = threading.RLock()
        self._autorun_locks: Dict[str, threading.Lock] = {}
        self._autorun_chain_replays: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._sessions: Dict[str, SessionState] = {}
        self._bundles: Dict[str, HandoffBundle] = {}
        self._default_roster_path = self.state_root / "_default_ai_roster.json"
        self._default_roster: Optional[Dict[str, Any]] = self._load_default_roster()
        self._loaded_projects_path = self.state_root / "_loaded_projects.json"
        # 第 10 项：启动恢复已加载项目时 load_handoff 内做启动对账；
        # 之后定期对账处理到期冻结与投影提升（间隔可配，0 关闭）。
        self._reconcile_stop = threading.Event()
        self._reconcile_thread: Optional[threading.Thread] = None
        self._restore_persisted_projects()
        self._start_periodic_reconcile()

    def _reconcile_interval_seconds(self) -> float:
        raw = (self.config or {}).get("execution_reconcile_interval_seconds", 300)
        try:
            return float(raw)
        except (TypeError, ValueError):
            return 300.0

    def _start_periodic_reconcile(self) -> None:
        interval = self._reconcile_interval_seconds()
        if interval <= 0:
            return

        def _loop() -> None:
            while not self._reconcile_stop.wait(interval):
                try:
                    self.run_periodic_reconcile()
                except Exception:
                    logger.exception("periodic execution reconcile failed")

        self._reconcile_thread = threading.Thread(
            target=_loop, daemon=True, name="l3-periodic-reconcile")
        self._reconcile_thread.start()

    def run_periodic_reconcile(self) -> Dict[str, Any]:
        """One periodic tick: due freezes + merged-projection promotion.

        Heavy total-merger reconcile runs at startup (load_handoff); ticks
        only promote projections by package digest and freeze due items.
        """
        with self._lock:
            projects = [(self._sessions[pid], self._bundles[pid])
                        for pid in sorted(self._sessions) if pid in self._bundles]
        reconciled, errors = [], []
        for session, bundle in projects:
            try:
                self.service.reconcile(session, bundle, recovery_only=True,
                                       merger_reconcile=False)
                reconciled.append(session.project_id)
            except Exception as exc:
                errors.append({"project_id": session.project_id,
                               "error": str(exc)})
                logger.warning("periodic reconcile failed [project=%s]: %s",
                               session.project_id, exc)
        return {"reconciled": reconciled, "errors": errors}

    def close(self) -> None:
        """Stop the periodic reconcile thread (daemon; safe to call twice)."""
        stop = getattr(self, "_reconcile_stop", None)
        if stop is not None:
            stop.set()

    def _restore_persisted_projects(self) -> None:
        if not self._loaded_projects_path.is_file():
            return
        try:
            raw = json.loads(self._loaded_projects_path.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(raw, dict):
            return
        for _pid, meta in raw.items():
            if not isinstance(meta, dict):
                continue
            hdir_raw = meta.get("handoff_dir")
            if not isinstance(hdir_raw, str) or not hdir_raw.strip():
                continue
            hdir = Path(hdir_raw)
            if not hdir.is_dir() or not (hdir / "manifest.json").is_file():
                continue
            try:
                self.load_handoff(
                    hdir,
                    engine_plugin_id=meta.get("engine_plugin_id") or None,
                    selection_source=meta.get("selection_source") or None,
                    _persist=False,
                )
            except Exception:
                continue

    def _save_persisted_projects(self) -> None:
        try:
            data: Dict[str, Any] = {}
            if self._loaded_projects_path.is_file():
                existing = json.loads(self._loaded_projects_path.read_text(encoding="utf-8"))
                if isinstance(existing, dict):
                    data.update(existing)
            for pid, sess in self._sessions.items():
                data[pid] = {
                    "handoff_dir": sess.handoff_dir,
                    "engine_plugin_id": sess.tech_profile.engine_plugin_id,
                    "selection_source": sess.tech_profile.engine_selection_source,
                }
            tmp = self._loaded_projects_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            tmp.replace(self._loaded_projects_path)
        except Exception as exc:
            logger.warning("Failed to persist loaded_projects.json: %s", exc)

    def _integration_config(self) -> Tuple[str, bool]:
        """integration_owner / total_merge_require_human_approval from config.

        Top-level keys win; a nested ``total_integration`` mapping
        (``owner`` / ``require_human_approval``) is also accepted.
        Defaults: owner=execution, human approval off (scheme §2).
        """
        cfg = self.config if isinstance(self.config, dict) else {}
        nested = cfg.get("total_integration") if isinstance(cfg.get("total_integration"), dict) else {}
        owner = str(cfg.get("integration_owner") or nested.get("owner") or "execution").strip().lower()
        if owner not in {"execution", "orchestrator"}:
            raise ValueError(f"integration_owner must be execution or orchestrator, got {owner!r}")
        require_human = cfg.get("total_merge_require_human_approval",
                                nested.get("require_human_approval", False))
        return owner, bool(require_human)

    def _delegation_target_branch(self):
        """Return the configured delegated target branch, if present.

        Config: top-level ``delegation_target_branch``, nested
        ``total_integration.delegation_target_branch`` or
        ``delegation.target_branch``; env SE_DELEGATION_TARGET_BRANCH
        is honoured by ExecutionService when this returns None.
        """
        cfg = self.config if isinstance(self.config, dict) else {}
        nested = cfg.get("total_integration") if isinstance(cfg.get("total_integration"), dict) else {}
        delegation = cfg.get("delegation") if isinstance(cfg.get("delegation"), dict) else {}
        value = (
            cfg.get("delegation_target_branch")
            or nested.get("delegation_target_branch")
            or delegation.get("target_branch")
        )
        return str(value).strip() if value else None

    def _build_total_merger(self, remote):
        """Construct the total merger for injection into the service.

        Returns None while owner=orchestrator (legacy) or while
        ``execution_plane/total_merger.py`` has not landed yet; the service
        then records pending submissions and reports
        ``integration.available=False`` instead of failing construction.
        QA config / evidence / events delegate to the service once it exists
        (late binding), so roster edits take effect without a restart.
        """
        if self.integration_owner != "execution":
            return None
        try:
            from .total_merger import TotalMerger
        except ImportError:
            logger.warning("total_merger module not available yet; total merge pending")
            return None
        return TotalMerger(
            self.state_root,
            require_human_approval=self.total_merge_require_human_approval,
            qa_config_provider=self._total_qa_config,
            evidence_log_writer=self._write_total_evidence_log,
            blob_store=getattr(remote, "blob_store", None) if remote else None,
            event_sink=self._total_event_sink,
            release_contracts=self.config.get("total_release_contracts"),
            release_plan_provider=lambda project, spec: self.service.release_plan(project, spec),
            require_published_plan=True,
            check_config_provider=lambda session, bundle: build_project_check_config(
                session, bundle, self.config, self.base_dir),
            # T5：接缝静态检查点真实执行 build+smoke（复用 WorkspaceManager.run_build_and_smoke），
            # 不再因未注入 runner 而跳过构建冒烟（AGENTS.md §8.2 fail-open）。
            seam_build_smoke_runner=self._seam_build_smoke_runner,
        )

    def _seam_build_smoke_runner(self, workdir) -> Dict[str, Any]:
        """SEAM.BUILD_AND_ENTRY_STATIC 使用的真实 build/smoke 执行器。

        从隔离 checkout 的 ``contracts/tech_profile.yaml`` 读取 ``runtime_harness``
        并复用 ``WorkspaceManager.run_build_and_smoke`` 实跑构建与冒烟（run_mode=REAL）；
        任何缺失/异常都返回 FAIL（不静默放行）。runner 签名仅接收 workdir，project/spec
        从 TotalMerger 的 total_integration 目录布局解析。
        """
        from types import SimpleNamespace

        from se_contracts.integration_workspace import WorkspaceManager
        from se_contracts.schemas import TechProfile

        try:
            workdir = Path(workdir)
            total_root = (self.state_root / "total_integration").resolve()
            rel_parts: Tuple[str, ...] = ()
            try:
                rel_parts = workdir.resolve().relative_to(total_root).parts
            except Exception:
                rel_parts = ()
            project_id = rel_parts[0] if len(rel_parts) > 0 else "seam-project"
            spec_version = rel_parts[1] if len(rel_parts) > 1 else "seam-spec"
            profile_path = workdir / "contracts" / "tech_profile.yaml"
            if not profile_path.is_file():
                return {"result": "FAIL", "run_mode": "NONE",
                        "reason": "seam build/smoke: 缺少 contracts/tech_profile.yaml"}
            raw_profile = yaml.safe_load(profile_path.read_text(encoding="utf-8")) or {}
            profile = TechProfile.model_validate(raw_profile)
            if not (profile.runtime_harness or {}).get("build") and not (
                    profile.runtime_harness or {}).get("smoke"):
                return {"result": "FAIL", "run_mode": "NONE",
                        "reason": "seam build/smoke: tech_profile.runtime_harness 未声明 build/smoke 命令"}
            sess = SimpleNamespace(
                project_id=project_id, spec_version=spec_version, tech_profile=profile)
            manager = WorkspaceManager(
                total_root, self.state_root, evidence_log_writer=self._write_total_evidence_log)
            ok, rec, log_path = manager.run_build_and_smoke(
                sess, target_dir=workdir, stage="SEAM", target_id="BUILD_ENTRY_STATIC",
                attempt=1, is_mock_mode=False, force_run=True, timeout_sec=180)
            result = str(getattr(rec, "result", "") or ("PASS" if ok else "FAIL")).upper()
            evidence = getattr(rec, "evidence", None)
            if not isinstance(evidence, dict):
                model_dump = getattr(rec, "model_dump", None)
                evidence = (model_dump(mode="json") if callable(model_dump) else {}).get("evidence") or {}
            return {
                "result": result if result in {"PASS", "FAIL"} else "FAIL",
                "run_mode": str(getattr(rec, "run_mode", "") or "NONE"),
                "reason": str(evidence.get("error") or evidence.get("reason") or ""),
                "command": str(evidence.get("build_and_smoke_commands") or ""),
                "log_path": log_path or "",
            }
        except Exception as exc:
            return {"result": "FAIL", "run_mode": "NONE",
                    "reason": f"seam build/smoke runner error: {exc}"}

    def _total_qa_config(self, *args, **kwargs) -> Dict[str, Any]:
        service = getattr(self, "service", None)
        if service is not None:
            return service.total_qa_config(*args, **kwargs)
        # Pre-service construction window only: never hand out a usable
        # mock config -- the merger refuses this blocked marker instead of
        # silently producing mock QA evidence.
        return {
            "role": "total_qa", "mode": "mock", "pool_mode": "live",
            "effective_mode": "mock", "adapter": "mock", "provider": "mock",
            "mock_blocked_in_live": True,
            "blocked_reason": "执行层服务尚未就绪，total_qa 配置不可用；拒绝回落 mock 证据。",
        }

    def _write_total_evidence_log(self, project_id, filename, log_text) -> str:
        service = getattr(self, "service", None)
        if service is not None:
            return service.write_total_evidence_log(project_id, filename, log_text)
        safe_project = re.sub(r"[^A-Za-z0-9._-]", "_", str(project_id or "project")) or "project"
        safe_name = Path(str(filename or "evidence.log")).name or "evidence.log"
        dest = self.state_root / safe_project / "evidence" / "logs" / safe_name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(self.guard.redact_text(str(log_text)), encoding="utf-8")
        return f"evidence/logs/{safe_name}"

    def _total_event_sink(self, *args, **kwargs):
        service = getattr(self, "service", None)
        if service is not None:
            return service.record_total_event(*args, **kwargs)
        self._pending_total_events.append((args, kwargs))
        return None

    def _load_default_roster(self) -> Optional[Dict[str, Any]]:
        if not self._default_roster_path.is_file():
            return None
        try:
            raw = json.loads(self._default_roster_path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else None
        except Exception:
            return None

    def _autorun_max_item_retries(self) -> int:
        """读取 autorun 对同一子项连续失败的自动重试上限（默认 3，可用配置覆盖）。"""
        cfg = self.config if isinstance(self.config, dict) else {}
        candidates: List[Any] = []
        for key in ("execution_autorun", "autorun"):
            section = cfg.get(key)
            if isinstance(section, dict):
                candidates.extend([section.get("max_item_retries"), section.get("max_retries")])
        candidates.extend([cfg.get("execution_autorun_max_item_retries"), cfg.get("autorun_max_item_retries")])
        for raw in candidates:
            if raw is None:
                continue
            try:
                value = int(raw)
            except (TypeError, ValueError):
                continue
            if value >= 0:
                return value
        return 3

    def _autorun_auto_approve(self, approve_pending: Optional[bool]) -> Tuple[bool, Optional[str]]:
        """解析 autorun 是否可自动通过待批件/重开阻塞（清单第 12 项）。

        默认关闭：待批件保留待人工审批。只有显式授权才开启——
        1) 调用方显式传 approve_pending=True（HTTP body 同名字段，如前端
           「⚡ 自动通过」按钮），来源记 explicit_request:approve_pending；
        2) 未传（None）时查显式配置：execution_autorun.auto_approve_pending
           / autorun.auto_approve_pending / execution_autorun_auto_approve_pending
           / autorun_auto_approve_pending / 环境变量
           SE_EXEC_AUTORUN_AUTO_APPROVE_PENDING，来源记命中的配置键名。
        返回 (enabled, approval_source)；source 随 approve/retryround
        命令写入审计，区分 auto 与 human_director。
        """
        if approve_pending is not None:
            if not isinstance(approve_pending, bool):
                raise OrchestratorError(
                    "ERR_SCHEMA_INVALID", "approve_pending 必须是布尔值。")
            return approve_pending, ("explicit_request:approve_pending" if approve_pending else None)
        cfg = self.config if isinstance(self.config, dict) else {}
        candidates: List[Tuple[Any, str]] = []
        for key in ("execution_autorun", "autorun"):
            section = cfg.get(key)
            if isinstance(section, dict):
                candidates.append((section.get("auto_approve_pending"),
                                   f"config:{key}.auto_approve_pending"))
        candidates.extend([
            (cfg.get("execution_autorun_auto_approve_pending"),
             "config:execution_autorun_auto_approve_pending"),
            (cfg.get("autorun_auto_approve_pending"),
             "config:autorun_auto_approve_pending"),
            (os.environ.get("SE_EXEC_AUTORUN_AUTO_APPROVE_PENDING"),
             "env:SE_EXEC_AUTORUN_AUTO_APPROVE_PENDING"),
        ])
        for raw, source in candidates:
            if raw is None:
                continue
            if isinstance(raw, bool):
                enabled = raw
            elif isinstance(raw, str):
                enabled = raw.strip().lower() in {"1", "true", "yes", "on"}
            elif isinstance(raw, (int, float)):
                enabled = raw != 0
            else:
                continue
            return enabled, (source if enabled else None)
        return False, None

    def _autorun_max_workers(self, override: Optional[Any] = None) -> int:
        """读取 autorun 并行 worker 数：显式参数 > 配置 > 环境变量 SE_EXEC_AUTORUN_WORKERS > 默认 4。"""
        cfg = self.config if isinstance(self.config, dict) else {}
        candidates: List[Any] = []
        if override is not None:
            candidates.append(override)
        for key in ("execution_autorun", "autorun"):
            section = cfg.get(key)
            if isinstance(section, dict):
                candidates.extend([section.get("max_workers"), section.get("workers")])
        candidates.extend([
            cfg.get("execution_autorun_max_workers"),
            cfg.get("execution_autorun_workers"),
            cfg.get("autorun_max_workers"),
            cfg.get("autorun_workers"),
            os.environ.get("SE_EXEC_AUTORUN_WORKERS"),
        ])
        for raw in candidates:
            if raw is None or isinstance(raw, bool):
                continue
            try:
                value = int(raw)
            except (TypeError, ValueError):
                continue
            if value >= 1:
                return min(value, 32)
        return 4

    def _autorun_chain_policy(
        self,
        *,
        max_groups: Optional[Any] = None,
        max_errors: Optional[Any] = None,
        max_duration_sec: Optional[Any] = None,
        approve_pending: Optional[bool] = None,
        max_workers: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """解析 R-01 跨组链式自动推进的保守策略（默认不越过任何人工门）。

        - max_groups（默认 3）：单次调用最多开始驱动多少个组（含失败组）。
        - max_errors（默认 1）：累计失败/错误熔断阈值；默认首个错误即停。
        - max_duration_sec（默认 1800；0 表示不限）：组间检查的总时长预算。
        - allowed_integration_owners（默认 execution/orchestrator）：不在其中则
          以 unsupported_owner 拒绝推进。
        - terminal_statuses（默认各 owner 仅 MILESTONE_ACTIVE）：只有到达本 owner
          允许终态的组才自动继续；TECH_REJECTED 永远熔断，不可配为终态。
        - approve_pending 复用 `_autorun_auto_approve`：默认关闭，仅显式请求、
          显式配置或环境变量授权时开启，并保留真实 approval_source 审计。

        配置读取顺序：显式参数 > config["execution_autorun_chain"][key] >
        config["execution_autorun_chain_<key>"] > 对应环境变量（仅数值项）> 默认。
        策略不合法时抛 OrchestratorError(ERR_SCHEMA_INVALID)，不会静默放宽。
        """
        cfg = self.config if isinstance(self.config, dict) else {}
        section = cfg.get("execution_autorun_chain")
        section = section if isinstance(section, dict) else {}

        def _pick(key: str, explicit: Any, env: Optional[str] = None) -> Any:
            if explicit is not None:
                return explicit
            raw = section.get(key)
            if raw is not None:
                return raw
            top = cfg.get(f"execution_autorun_chain_{key}")
            if top is not None:
                return top
            if env:
                env_raw = os.environ.get(env)
                if env_raw is not None:
                    return env_raw
            return None

        def _as_int(raw: Any, name: str, minimum: int) -> int:
            if isinstance(raw, bool) or raw is None:
                raise OrchestratorError("ERR_SCHEMA_INVALID", f"{name} 必须为整数（>= {minimum}）。")
            try:
                value = int(raw)
            except (TypeError, ValueError) as exc:
                raise OrchestratorError("ERR_SCHEMA_INVALID", f"{name} 必须为整数（>= {minimum}）。") from exc
            if isinstance(raw, float) and raw != value:
                raise OrchestratorError("ERR_SCHEMA_INVALID", f"{name} 必须为整数（>= {minimum}）。")
            if value < minimum:
                raise OrchestratorError("ERR_SCHEMA_INVALID", f"{name} 必须 >= {minimum}。")
            return value

        raw_groups = _pick("max_groups", max_groups, "SE_EXEC_AUTORUN_CHAIN_MAX_GROUPS")
        groups_value = 3 if raw_groups is None else _as_int(raw_groups, "max_groups", 1)
        raw_errors = _pick("max_errors", max_errors, "SE_EXEC_AUTORUN_CHAIN_MAX_ERRORS")
        errors_value = 1 if raw_errors is None else _as_int(raw_errors, "max_errors", 1)
        raw_duration = _pick("max_duration_sec", max_duration_sec, "SE_EXEC_AUTORUN_CHAIN_MAX_DURATION_SEC")
        if raw_duration is None:
            duration_value = 1800.0
        else:
            if isinstance(raw_duration, bool):
                raise OrchestratorError("ERR_SCHEMA_INVALID", "max_duration_sec 必须为 >= 0 的数值（0 表示不限）。")
            try:
                duration_value = float(raw_duration)
            except (TypeError, ValueError) as exc:
                raise OrchestratorError("ERR_SCHEMA_INVALID", "max_duration_sec 必须为 >= 0 的数值（0 表示不限）。") from exc
            if not (duration_value == duration_value) or duration_value in (float("inf"), float("-inf")) or duration_value < 0:
                raise OrchestratorError("ERR_SCHEMA_INVALID", "max_duration_sec 必须为 >= 0 的有限数值（0 表示不限）。")

        raw_owners = section.get(
            "allowed_integration_owners",
            cfg.get("execution_autorun_chain_allowed_integration_owners"),
        )
        if raw_owners is None:
            owners = ["execution", "orchestrator"]
        else:
            if isinstance(raw_owners, str):
                raw_owners = [part.strip() for part in raw_owners.split(",") if part.strip()]
            if not isinstance(raw_owners, (list, tuple)) or not raw_owners:
                raise OrchestratorError("ERR_SCHEMA_INVALID", "allowed_integration_owners 必须为非空列表。")
            owners = []
            for item in raw_owners:
                if not isinstance(item, str) or item not in ("execution", "orchestrator"):
                    raise OrchestratorError(
                        "ERR_SCHEMA_INVALID", "allowed_integration_owners 仅支持 execution/orchestrator。")
                if item not in owners:
                    owners.append(item)

        default_terminal = {"execution": ["MILESTONE_ACTIVE"], "orchestrator": ["MILESTONE_ACTIVE"]}
        raw_terminal = section.get(
            "terminal_statuses",
            cfg.get("execution_autorun_chain_terminal_statuses"),
        )
        if raw_terminal is None:
            terminal = {key: list(value) for key, value in default_terminal.items()}
        elif isinstance(raw_terminal, (list, tuple)):
            terminal = {key: list(raw_terminal) for key in ("execution", "orchestrator")}
        elif isinstance(raw_terminal, dict):
            unknown_owners = [key for key in raw_terminal if key not in ("execution", "orchestrator")]
            if unknown_owners:
                raise OrchestratorError(
                    "ERR_SCHEMA_INVALID",
                    f"terminal_statuses 含未知 owner：{', '.join(map(str, unknown_owners))}。")
            terminal = {
                key: list(raw_terminal.get(key, default_terminal[key]))
                for key in ("execution", "orchestrator")
            }
        else:
            raise OrchestratorError(
                "ERR_SCHEMA_INVALID", "terminal_statuses 必须为 owner->状态列表 的映射或状态列表。")
        for owner_key, statuses in terminal.items():
            if not isinstance(statuses, (list, tuple)) or not statuses:
                raise OrchestratorError(
                    "ERR_SCHEMA_INVALID", f"terminal_statuses[{owner_key}] 必须为非空状态列表。")
            for status in statuses:
                if status not in _AUTORUN_CHAIN_TERMINAL_STATUSES:
                    raise OrchestratorError(
                        "ERR_SCHEMA_INVALID",
                        f"terminal_statuses[{owner_key}] 含不支持的状态 {status!r}；"
                        f"仅允许 {', '.join(_AUTORUN_CHAIN_TERMINAL_STATUSES)}（TECH_REJECTED 永远熔断）。")
            if len(set(statuses)) != len(statuses):
                raise OrchestratorError(
                    "ERR_SCHEMA_INVALID", f"terminal_statuses[{owner_key}] 不可含重复状态。")
            terminal[owner_key] = list(statuses)

        approved, approval_source = self._autorun_auto_approve(approve_pending)
        workers = self._autorun_max_workers(max_workers)
        return {
            "max_groups": groups_value,
            "max_errors": errors_value,
            "max_duration_sec": duration_value,
            "allowed_integration_owners": owners,
            "terminal_statuses": terminal,
            "approve_pending": approved,
            "approval_source": approval_source,
            "max_workers": workers,
        }

    def _autorun_discipline_caps(self, project_id: str, workers: int) -> Optional[Dict[str, int]]:
        """返回每个工种生产者池可并发 submit 的上限；无生产者锁约束（mock/假服务）时返回 None。

        ``ProjectWorkers.reserve`` 对同一工种的每个执行 AI 使用非阻塞锁，超出并发会被拒绝为
        ``ERR_EXEC_CONFLICT``。因此并行调度必须按 roster 中该工种生产者数量限流，避免自相冲突。
        """
        try:
            if getattr(self.apply_command, "__func__", None) is not StandaloneExecutionRuntime.apply_command:
                return None
            svc = getattr(self, "service", None)
            if not isinstance(svc, ExecutionService):
                return None
            if getattr(svc.execute_command, "__func__", None) is not ExecutionService.execute_command:
                return None
            if bool(getattr(svc, "force_mock", False)):
                return None
            with self._lock:
                session, _bundle = self._require_project(project_id)
            settings = svc.ai_settings(session)
            roster = settings.get("roster") if isinstance(settings, dict) else None
            if not isinstance(roster, dict):
                return None
            if str(roster.get("effective_mode") or "").strip().lower() != "live":
                return None
            counts: Dict[str, int] = {}
            for agent in roster.get("producers") or []:
                if not isinstance(agent, dict):
                    continue
                discipline = str(agent.get("discipline") or "").strip()
                if discipline:
                    counts[discipline] = counts.get(discipline, 0) + 1
            if not counts:
                return None
            return {disc: max(1, count) for disc, count in counts.items()}
        except Exception:
            return None

    @staticmethod
    def _autorun_slot_key(discipline: str, caps: Optional[Dict[str, int]]) -> str:
        if not caps:
            return "_all"
        if caps.get(discipline):
            return discipline
        if discipline == "tech" and caps.get("system"):
            # ProjectWorkers.reserve 在无 tech 生产者时回退到 system 生产者池。
            return "system"
        return discipline

    def _review_budget_config(self) -> Dict[str, int]:
        """AI.REVIEW.v1 文本摘录预算（默认 32000/文件、160000 总计，可通过 execution_review 或 execution_autorun 覆盖）。"""
        from .artifacts import REVIEW_FILE_TEXT_LIMIT, REVIEW_TOTAL_TEXT_BUDGET

        file_limit = REVIEW_FILE_TEXT_LIMIT
        total_limit = REVIEW_TOTAL_TEXT_BUDGET
        cfg = self.config if isinstance(self.config, dict) else {}
        sections = []
        for key in ("execution_review", "execution_autorun", "autorun"):
            section = cfg.get(key)
            if isinstance(section, dict):
                sections.append(section)
        candidates_file: List[Any] = []
        candidates_total: List[Any] = []
        for section in sections:
            candidates_file.extend([
                section.get("file_char_limit"),
                section.get("excerpt_chars"),
                section.get("review_file_char_limit"),
                section.get("review_excerpt_chars"),
            ])
            candidates_total.extend([
                section.get("total_char_limit"),
                section.get("total_budget"),
                section.get("review_total_char_limit"),
                section.get("review_total_budget"),
            ])
        candidates_file.extend([
            cfg.get("execution_review_file_chars"),
            cfg.get("review_excerpt_chars"),
        ])
        candidates_total.extend([
            cfg.get("execution_review_total_chars"),
            cfg.get("review_total_chars"),
        ])
        for raw, target in ((candidates_file, "file"), (candidates_total, "total")):
            for value in raw:
                if value is None:
                    continue
                try:
                    parsed = int(value)
                except (TypeError, ValueError):
                    continue
                if parsed < 1:
                    continue
                if target == "file":
                    file_limit = parsed
                else:
                    total_limit = parsed
                break
        return {"file_char_limit": file_limit, "total_char_limit": total_limit}

    def set_default_roster(self, roster: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            self._default_roster = dict(roster)
            tmp = self._default_roster_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._default_roster, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            tmp.replace(self._default_roster_path)
            updated: List[str] = []
            for pid in list(self._sessions.keys()):
                try:
                    cur = self.ai_settings(pid)
                    self.ai_settings(pid, {"revision": cur["revision"], "roster": self._default_roster})
                    updated.append(pid)
                except Exception as exc:
                    logger.warning("Failed to propagate default roster [project=%s]: %s", pid, exc)
            raw_mode = str(
                self._default_roster.get("pool_mode") or self._default_roster.get("mode") or "live"
            ).strip().lower()
            return {"updated_projects": updated, "mode": "mock" if raw_mode == "mock" else "live"}

    def effective_mode(self) -> str:
        """Effective L3 mode for status output: 'mock' | 'live' | 'mixed'."""
        if self.service.force_mock:
            return "mock"
        with self._lock:
            pids = sorted(self._sessions.keys())
            default_roster = dict(self._default_roster) if isinstance(self._default_roster, dict) else None
        modes: set[str] = set()
        for pid in pids:
            try:
                mode = str(self.ai_settings(pid).get("effective_mode") or "").strip().lower()
                if mode in ("live", "mock"):
                    modes.add(mode)
            except Exception:
                continue
        if not modes:
            raw = str(
                (default_roster or {}).get("pool_mode")
                or (default_roster or {}).get("mode")
                or "live"
            ).strip().lower()
            modes.add("mock" if raw == "mock" else "live")
        if modes == {"mock"}:
            return "mock"
        if modes == {"live"}:
            return "live"
        return "mixed"

    def load_handoff(
        self,
        handoff_dir: Path,
        *,
        engine_plugin_id: Optional[str] = None,
        selection_source: Optional[str] = None,
        _persist: bool = True,
    ) -> SessionState:
        from se_contracts.contract_validator import validate_handoff_for_execution

        auxiliary_mode = str((self.config or {}).get("ingest", {}).get("auxiliary_files", "compat"))
        bundle = validate_handoff_for_execution(handoff_dir.resolve(), auxiliary_mode=auxiliary_mode)
        with self._lock:
            session = _build_local_session_from_bundle(
                bundle,
                handoff_dir,
                self.config,
                engine_plugin_id=engine_plugin_id,
                selection_source=selection_source,
                base_dir=self.base_dir,
            )
            self._bundles[session.project_id] = bundle
            self._sessions[session.project_id] = session
            if _persist:
                self._save_persisted_projects()
            if self._default_roster is not None and not self.service.force_mock:
                try:
                    cur = self.service.ai_settings(session)
                    if cur.get("revision", 0) == 0:
                        self.service.ai_settings(
                            session,
                            {"revision": cur["revision"], "roster": self._default_roster},
                        )
                except Exception as exc:
                    logger.warning("Failed to apply default roster on load [project=%s]: %s", session.project_id, exc)
            # 第 10 项启动对账：合流成功后、状态投影写入前中断的，
            # 按交付包摘要恢复投影且不重复合流；到期冻结一并处理。
            # 无已落盘计划时 service.reconcile 直接返回，不误建总工程。
            try:
                self.service.reconcile(session, bundle, recovery_only=True)
            except Exception:
                logger.exception(
                    "startup execution reconcile failed [project=%s]",
                    session.project_id)
            return session

    def list_projects(self) -> List[str]:
        with self._lock:
            return sorted(self._sessions.keys())

    def list_project_items(self) -> List[Dict[str, str]]:
        with self._lock:
            items: List[Dict[str, str]] = []
            for pid in sorted(self._sessions.keys()):
                sess = self._sessions[pid]
                name = str(getattr(sess, "project_name", "") or "").strip()
                if not name or name == pid:
                    name = resolve_project_display_name(
                        pid,
                        handoff_dir=Path(sess.handoff_dir) if getattr(sess, "handoff_dir", None) else None,
                        base_dir=self.base_dir,
                    )
                    if name:
                        sess.project_name = name
                items.append({"project_id": pid, "project_name": name or pid})
            return items

    def _require_project(self, project_id: str) -> Tuple[SessionState, HandoffBundle]:
        session = self._sessions.get(project_id)
        bundle = self._bundles.get(project_id)
        if session is None or bundle is None:
            raise OrchestratorError("ERR_PROJECT_NOT_FOUND", f"执行层未加载项目: {project_id}")
        return session, bundle

    def _project_refs(self, project_id: str) -> Tuple[SessionState, HandoffBundle]:
        """F9：短暂持锁取引用；只读调用在锁外执行，不被 autorun 写路径阻塞。"""
        with self._lock:
            return self._require_project(project_id)

    def get_snapshot(self, project_id: str) -> Dict[str, Any]:
        session, bundle = self._project_refs(project_id)
        return self.service.snapshot(session, bundle)

    def get_screen(self, project_id: str) -> Dict[str, Any]:
        session, bundle = self._project_refs(project_id)
        return self.service.screen_snapshot(session, bundle)

    def get_check_index(self, project_id: str) -> Dict[str, Any]:
        session, bundle = self._project_refs(project_id)
        cfg = build_project_check_config(session, bundle, self.config, self.base_dir)
        return {"production": False, "config": cfg}

    def ai_settings(self, project_id: str, body: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        session, _ = self._project_refs(project_id)
        if body is None:  # 只读不拿写锁
            return self.service.ai_settings(session, None)
        with self._lock:  # 写 roster 仍串行化
            return self.service.ai_settings(session, body)

    def health_snapshot(self) -> Dict[str, Any]:
        """F9：/api/health 快路径——不拿 _lock、不查 DB、不逐项目读 roster。

        autorun 长生产/总合流期间 health 必须秒回；mode 用默认 roster
        口径近似（精确 effective_mode 仍可经状态接口查）。
        """
        projects = sorted(list(self._sessions.keys()))
        if self.service.force_mock:
            mode = "mock"
        else:
            raw = str((self._default_roster or {}).get("pool_mode")
                      or (self._default_roster or {}).get("mode")
                      or "live").strip().lower() \
                if isinstance(self._default_roster, dict) else "live"
            mode = "mock" if raw == "mock" else "live"
        return {"projects": projects, "mode": mode}

    def test_ai_connection(self, project_id: str, body: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            self._require_project(project_id)
        return self.service.ai_runner.test_connection(body, force_mock=self.service.force_mock)

    def apply_command(self, project_id: str, action: str, body: Dict[str, Any], *, allow_live: bool = True) -> Dict[str, Any]:
        with self._lock:
            session, bundle = self._require_project(project_id)

        def _on_usage(calls: int, cost: float) -> None:
            with self._lock:
                self.service.record_usage(
                    session, calls=calls, cost=cost,
                    authorization_id=body.get("authorization_id"),
                )

        return self.service.execute_command(session, bundle, action, body, allow_live=allow_live, on_usage=_on_usage)

    def _autorun_project_lock(self, project_id: str) -> threading.Lock:
        """同一项目同一时刻只允许一个 autorun 驱动，避免并发 claim/重复提交。"""
        guard = getattr(self, "_lock", None) or _AUTORUN_LOCK_REGISTRY_GUARD
        with guard:
            locks = getattr(self, "_autorun_locks", None)
            if locks is None:
                locks = {}
                self._autorun_locks = locks
            lock = locks.get(project_id)
            if lock is None:
                lock = threading.Lock()
                locks[project_id] = lock
            return lock

    def autorun_group(
        self,
        project_id: str,
        *,
        group_id: Optional[str] = None,
        approve_pending: Optional[bool] = None,
        allow_live: bool = True,
        max_workers: Optional[int] = None,
        reset_retries: bool = False,
    ) -> Dict[str, Any]:
        with self._autorun_project_lock(project_id):
            return self._autorun_group_impl(
                project_id,
                group_id=group_id,
                approve_pending=approve_pending,
                allow_live=allow_live,
                max_workers=max_workers,
                reset_retries=reset_retries,
            )

    def autorun_chain(
        self,
        project_id: str,
        *,
        max_groups: Optional[Any] = None,
        max_errors: Optional[Any] = None,
        max_duration_sec: Optional[Any] = None,
        approve_pending: Optional[bool] = None,
        allow_live: bool = True,
        max_workers: Optional[int] = None,
        command_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """R-01：显式、可审计、可停止的跨组链式自动推进（opt-in）。

        与 `autorun_group` 的区别：按执行计划顺序，从第一个已授权/就绪组开始，
        收尾后继续驱动下一可推进组，直到所有计划组到达允许终态或触发停因。
        单组 `autorun_group` 的默认行为不变；本方法只编排既有单组实现，不重写
        单组执行，也不越过 L2 人工抽检/激活门。同一项目同一时刻只允许一个
        驱动（复用项目锁），故一次只有一个组处于活动推进。

        幂等：提供 command_id 时，同一 (project_id, command_id) 重送返回首次
        结果（replayed=True）且不重复授权/交付；不提供时仅依赖状态幂等——
        已到终态的组、待人工门/激活/拒收/暂停/撤销状态不会产生新的授权或交付。
        重放缓存仅驻留进程内（最多 64 条）；进程重启后用新 command_id 重试即可，
        状态幂等仍保证不会重复授权或交付。策略与返回结构见 docs/r01_autorun_chain.md。
        """
        if command_id is not None:
            if not isinstance(command_id, str) or not command_id.strip() or len(command_id) > 200:
                raise OrchestratorError("ERR_SCHEMA_INVALID", "command_id 必须为非空字符串（<=200 字符）。")
            command_id = command_id.strip()
        with self._autorun_project_lock(project_id):
            return self._autorun_chain_impl(
                project_id,
                max_groups=max_groups,
                max_errors=max_errors,
                max_duration_sec=max_duration_sec,
                approve_pending=approve_pending,
                allow_live=allow_live,
                max_workers=max_workers,
                command_id=command_id,
            )

    def _autorun_group_impl(
        self,
        project_id: str,
        *,
        group_id: Optional[str] = None,
        approve_pending: Optional[bool] = None,
        allow_live: bool = True,
        max_workers: Optional[int] = None,
        reset_retries: bool = False,
    ) -> Dict[str, Any]:
        """自动驱动已授权组走完 claim -> submit -> (可选 approve) -> candidate -> deliver -> 总合流 receive。

        owner=execution 且总合流器可用时，deliver 后自动 receive 到
        MERGED / TECH_ACCEPTED(待人工批准) / TECH_REJECTED(判责) 为止；
        机器类失败保持 DELIVERED，下一次 autorun 可重试 receive。

        approve_pending 缺省 None：自动通过待批件/重开阻塞默认关闭，
        待批件保留待人工审批；只有显式传 True 或显式配置
        execution_autorun.auto_approve_pending 等开启时才自动审批，
        且审计记 auto_approver + 授权来源（见 _autorun_auto_approve）。
        """
        from uuid import uuid4

        approve_pending, approval_source = self._autorun_auto_approve(approve_pending)
        workers = self._autorun_max_workers(max_workers)
        errors: List[Dict[str, Any]] = []
        failed_tasks: set[str] = set()
        retry_blocked_tasks: set[str] = set()
        stopped_reason: Optional[str] = None
        max_item_retries = self._autorun_max_item_retries()
        state_lock = threading.RLock()

        def _rebuild_sys(item, retries_used):
            # One bounded strategy change after ordinary retries, including resumed groups.
            task_id = str(item.get("task_id") or "")
            return (max_item_retries > 0 and retries_used == max_item_retries
                    and item.get("state") == "SCREEN_REJECTED"
                    and item.get("discipline") == "system"
                    and task_id.startswith("SYS-") and not task_id.startswith("SYS-LND-"))

        def _is_retryable_failure(item: Dict[str, Any]) -> bool:
            # 按 retryable 决定是否自动重试（清单第 11 项）：机器初审
            # 打回可重做；AI 调用失败只在 last_ai_error.retryable 时
            # 才算可重试，不可重试错误不消耗 autorun 重试次数。
            state = item.get("state")
            if state == "SCREEN_REJECTED":
                return True
            last_error = item.get("last_ai_error")
            return (
                state in {"QUEUED", "REJECTED_BY_GOD"}
                and isinstance(last_error, dict)
                and bool(last_error.get("retryable"))
            )

        def _capture_error(action_name: str, exc: BaseException, task_id: Optional[str] = None) -> None:
            error_code = exc.code if isinstance(exc, OrchestratorError) else type(exc).__name__
            message = exc.message if isinstance(exc, OrchestratorError) else str(exc)
            entry: Dict[str, Any] = {"action": action_name, "error_code": error_code, "message": message}
            if task_id:
                entry["task_id"] = task_id
            if isinstance(exc, OrchestratorError) and exc.details:
                entry["details"] = exc.details
            with state_lock:
                errors.append(entry)
            logger.warning(
                "L3 autorun step failed [project=%s group=%s action=%s task=%s error=%s]: %s",
                project_id,
                group_id,
                action_name,
                task_id,
                error_code,
                message[:300],
            )

        snap = self.get_snapshot(project_id)
        spec_version = snap["spec_version"]
        target_gid = group_id
        if not target_gid:
            # 优先选取尚未交付且可变的已授权组
            for gid, grp in (snap.get("groups") or {}).items():
                if grp.get("mutable") and not grp.get("delivery"):
                    target_gid = gid
                    break
        if not target_gid:
            # 若暂无已授权组但有可本地派发的组，尝试先 dispatch
            ready_entry = next((g for g in (snap.get("plan", {}).get("groups") or []) if g.get("can_dispatch")), None)
            if ready_entry:
                try:
                    snap = self.apply_command(
                        project_id,
                        "dispatch",
                        {
                            "spec_version": spec_version,
                            "group_id": ready_entry["group_id"],
                            "plan_revision": snap["plan"]["revision_seq"],
                            "command_id": str(uuid4()),
                        },
                        allow_live=allow_live,
                    )
                except Exception as exc:
                    _capture_error("dispatch", exc)
                    return {
                        "snapshot": snap,
                        "steps": [],
                        "group_id": ready_entry["group_id"],
                        "delivered": False,
                        "errors": errors,
                        "stopped_reason": stopped_reason,
                    }
                target_gid = ready_entry["group_id"]
        if not target_gid or target_gid not in (snap.get("groups") or {}):
            return {"snapshot": snap, "steps": [], "group_id": target_gid, "delivered": False, "errors": errors,
                    "stopped_reason": stopped_reason}

        if reset_retries:
            with self._lock:
                sess_for_reset, _ = self._require_project(project_id)
                self.service.reset_autorun_retries(sess_for_reset, target_gid)
            snap = self.get_snapshot(project_id)

        steps: List[Dict[str, Any]] = []

        def _autorun_total_merge(record_step) -> None:
            nonlocal snap, stopped_reason
            service = getattr(self, "service", None)
            if service is None or getattr(service, "integration_owner", None) != "execution":
                return
            try:
                if not service.total_merger_available():
                    return
            except Exception:
                return
            snap = self.get_snapshot(project_id)
            grp = (snap.get("groups") or {}).get(target_gid) or {}
            delivery = grp.get("delivery") or {}
            dirty = False
            if delivery.get("status") == "MILESTONE_ACTIVE" and grp.get("candidate"):
                merger = service._get_total_merger()
                dirty = bool(merger is not None and hasattr(merger, "package_status")
                             and merger.package_status(project_id, spec_version, target_gid,
                                                       grp["candidate"]["package_sha256"]) == "DIRTY")
            if (delivery.get("status") != "DELIVERED" and not dirty) or not grp.get("candidate"):
                return
            try:
                snap = self.apply_command(
                    project_id,
                    "receive",
                    {
                        "spec_version": spec_version,
                        "group_id": target_gid,
                        "authorization_id": grp["manifest"]["authorization_id"],
                        "expected_revision": grp["state_revision"],
                        "candidate_id": grp["candidate"]["candidate_id"],
                        "package_sha256": grp["candidate"]["package_sha256"],
                        "command_id": str(uuid4()),
                    },
                    allow_live=allow_live,
                )
                record_step({"action": "receive", "group_id": target_gid})
            except Exception as exc:
                _capture_error("receive", exc)
                snap = self.get_snapshot(project_id)
                return
            grp = (snap.get("groups") or {}).get(target_gid) or {}
            status = (grp.get("delivery") or {}).get("status")
            if status == "TECH_REJECTED":
                stopped_reason = "总合流退回，已生成判责提案，等待返工或上帝裁决。"
            elif status == "TECH_ACCEPTED":
                stopped_reason = "总合流验证通过，等待人工批准生效（activate）。"

        _initial_grp = (snap.get("groups") or {}).get(target_gid) or {}
        if (_initial_grp.get("delivery") or {}).get("status") in ("DELIVERED", "MILESTONE_ACTIVE"):
            _autorun_total_merge(lambda step: steps.append(step))
            delivered = bool((snap.get("groups") or {}).get(target_gid, {}).get("delivery"))
            return {
                "snapshot": snap,
                "steps": steps,
                "group_id": target_gid,
                "delivered": delivered,
                "errors": errors,
                "stopped_reason": stopped_reason,
            }
        if workers <= 1:
            # 兼容旧行为：SE_EXEC_AUTORUN_WORKERS=1 或 max_workers=1 时保持逐项串行。
            for _round in range(120):
                grp = snap["groups"].get(target_gid)
                if not grp or not grp.get("mutable") or grp.get("delivery"):
                    break
                auth_id = grp["manifest"]["authorization_id"]
                progressed = False

                for tid, item in grp["items"].items():
                    if tid in failed_tasks or tid in retry_blocked_tasks:
                        continue
                    if approve_pending and item.get("state") == "WAITING_DISPOSITION" and item.get("blocking") \
                            and item["blocking"].get("kind") not in ("convergence_gate", "no_verdict"):
                        try:
                            snap = self.apply_command(
                                project_id,
                                "retryround",
                                {
                                    "spec_version": spec_version,
                                    "group_id": target_gid,
                                    "authorization_id": auth_id,
                                    "task_id": tid,
                                    "expected_revision": grp["state_revision"],
                                    "block_id": item["blocking"]["block_id"],
                                    "reason": "用户触发自动通过并交付，开启新一轮重做",
                                    "approval_mode": "auto",
                                    "approval_source": approval_source,
                                    "command_id": str(uuid4()),
                                },
                                allow_live=allow_live,
                            )
                            steps.append({"action": "retryround", "task_id": tid, "approval_mode": "auto", "approval_source": approval_source})
                        except Exception as exc:
                            _capture_error("retryround", exc, tid)
                            failed_tasks.add(tid)
                            snap = self.get_snapshot(project_id)
                        progressed = True
                        break
                    if item.get("can_claim"):
                        retry_failure = _is_retryable_failure(item)
                        retries_used = int(item.get("autorun_retry_count") or 0)
                        if retry_failure and retries_used >= max_item_retries and not _rebuild_sys(item, retries_used):
                            retry_blocked_tasks.add(tid)
                            stopped_reason = (
                                f"子项 {tid} 连续失败已达自动重试上限 {max_item_retries}，"
                                "已停止自动 claim，等待人工/G2 介入。"
                            )
                            logger.warning(
                                "L3 autorun stopped retrying item [project=%s group=%s task=%s retries=%s]",
                                project_id, target_gid, tid, retries_used,
                            )
                            continue
                        claim_body: Dict[str, Any] = {
                            "spec_version": spec_version,
                            "group_id": target_gid,
                            "authorization_id": auth_id,
                            "task_id": tid,
                            "expected_revision": item["state_revision"],
                            "command_id": str(uuid4()),
                        }
                        if retry_failure:
                            claim_body["autorun_retry"] = True
                            if _rebuild_sys(item, retries_used):
                                claim_body["rebuild_sys"] = True
                        try:
                            snap = self.apply_command(
                                project_id,
                                "claim",
                                claim_body,
                                allow_live=allow_live,
                            )
                            steps.append({"action": "claim", "task_id": tid})
                        except Exception as exc:
                            _capture_error("claim", exc, tid)
                            failed_tasks.add(tid)
                            snap = self.get_snapshot(project_id)
                        progressed = True
                        break
                    if item.get("state") == "EXECUTING" and item.get("claim"):
                        try:
                            snap = self.apply_command(
                                project_id,
                                "submit",
                                {
                                    "spec_version": spec_version,
                                    "group_id": target_gid,
                                    "authorization_id": auth_id,
                                    "task_id": tid,
                                    "expected_revision": item["state_revision"],
                                    "generation": item["claim"]["generation"],
                                    "claim_token": item["claim"]["token"],
                                    "command_id": str(uuid4()),
                                },
                                allow_live=allow_live,
                            )
                            steps.append({"action": "submit", "task_id": tid})
                        except Exception as exc:
                            _capture_error("submit", exc, tid)
                            failed_tasks.add(tid)
                            snap = self.get_snapshot(project_id)
                        progressed = True
                        break
                    if approve_pending and item.get("state") == "PENDING_GOD" and item.get("artifact"):
                        try:
                            snap = self.apply_command(
                                project_id,
                                "approve",
                                {
                                    "spec_version": spec_version,
                                    "group_id": target_gid,
                                    "authorization_id": auth_id,
                                    "task_id": tid,
                                    "expected_revision": item["state_revision"],
                                    "artifact_version": item["artifact"]["version"],
                                    "sha256": item["artifact"]["sha256"],
                                    "reason": "一键自动推进审核通过",
                                    "approval_mode": "auto",
                                    "approval_source": approval_source,
                                    "command_id": str(uuid4()),
                                },
                                allow_live=allow_live,
                            )
                            steps.append({"action": "approve", "task_id": tid, "approval_mode": "auto", "approval_source": approval_source})
                        except Exception as exc:
                            _capture_error("approve", exc, tid)
                            failed_tasks.add(tid)
                            snap = self.get_snapshot(project_id)
                        progressed = True
                        break

                if progressed:
                    continue

                if not grp.get("candidate") and not grp.get("blockers"):
                    try:
                        snap = self.apply_command(
                            project_id,
                            "candidate",
                            {
                                "spec_version": spec_version,
                                "group_id": target_gid,
                                "authorization_id": auth_id,
                                "expected_revision": grp["state_revision"],
                                "command_id": str(uuid4()),
                            },
                            allow_live=allow_live,
                        )
                        steps.append({"action": "candidate", "group_id": target_gid})
                    except Exception as exc:
                        _capture_error("candidate", exc)
                        break
                    continue

                if grp.get("candidate") and not grp.get("delivery"):
                    try:
                        snap = self.apply_command(
                            project_id,
                            "deliver",
                            {
                                "spec_version": spec_version,
                                "group_id": target_gid,
                                "authorization_id": auth_id,
                                "expected_revision": grp["state_revision"],
                                "candidate_id": grp["candidate"]["candidate_id"],
                                "package_sha256": grp["candidate"]["package_sha256"],
                                "command_id": str(uuid4()),
                            },
                            allow_live=allow_live,
                        )
                        steps.append({"action": "deliver", "group_id": target_gid})
                        _autorun_total_merge(lambda step: steps.append(step))
                    except Exception as exc:
                        _capture_error("deliver", exc)
                    break

                break
        else:
            # 依赖感知并行：主循环扫描可 claim 子项，claim+submit(+approve) 在 worker 线程执行；
            # 每次有任务完成后重新扫描（submit/approve 可能解锁下游依赖）。
            def _record_step(step: Dict[str, Any]) -> None:
                with state_lock:
                    steps.append(step)

            def _mark_failed(task_id: str) -> None:
                with state_lock:
                    failed_tasks.add(task_id)

            def _run_item(
                task_id: str,
                claim_body: Optional[Dict[str, Any]],
                submit_body: Optional[Dict[str, Any]],
                auth_id: str,
            ) -> None:
                try:
                    snap_local: Optional[Dict[str, Any]] = None
                    if claim_body is not None:
                        try:
                            snap_local = self.apply_command(project_id, "claim", claim_body, allow_live=allow_live)
                            _record_step({"action": "claim", "task_id": task_id})
                        except Exception as exc:
                            _capture_error("claim", exc, task_id)
                            _mark_failed(task_id)
                            return
                        grp_local = (snap_local.get("groups") or {}).get(target_gid) or {}
                        item = (grp_local.get("items") or {}).get(task_id)
                        if not item or item.get("state") != "EXECUTING" or not item.get("claim"):
                            return
                        submit_body = {
                            "spec_version": spec_version,
                            "group_id": target_gid,
                            "authorization_id": auth_id,
                            "task_id": task_id,
                            "expected_revision": item["state_revision"],
                            "generation": item["claim"]["generation"],
                            "claim_token": item["claim"]["token"],
                            "command_id": str(uuid4()),
                        }
                    if submit_body is None:
                        return
                    try:
                        snap_local = self.apply_command(project_id, "submit", submit_body, allow_live=allow_live)
                        _record_step({"action": "submit", "task_id": task_id})
                    except Exception as exc:
                        _capture_error("submit", exc, task_id)
                        _mark_failed(task_id)
                        return
                    if not approve_pending:
                        return
                    grp_local = (snap_local.get("groups") or {}).get(target_gid) or {}
                    item = (grp_local.get("items") or {}).get(task_id)
                    if item and item.get("state") == "PENDING_GOD" and item.get("artifact"):
                        try:
                            self.apply_command(
                                project_id,
                                "approve",
                                {
                                    "spec_version": spec_version,
                                    "group_id": target_gid,
                                    "authorization_id": auth_id,
                                    "task_id": task_id,
                                    "expected_revision": item["state_revision"],
                                    "artifact_version": item["artifact"]["version"],
                                    "sha256": item["artifact"]["sha256"],
                                    "reason": "一键自动推进审核通过",
                                    "approval_mode": "auto",
                                    "approval_source": approval_source,
                                    "command_id": str(uuid4()),
                                },
                                allow_live=allow_live,
                            )
                            _record_step({"action": "approve", "task_id": task_id, "approval_mode": "auto", "approval_source": approval_source})
                        except Exception as exc:
                            _capture_error("approve", exc, task_id)
                            _mark_failed(task_id)
                except Exception as exc:  # pragma: no cover - 兜底：worker 异常不拖垮其他在途子项
                    _capture_error("submit", exc, task_id)
                    _mark_failed(task_id)

            discipline_caps = self._autorun_discipline_caps(project_id, workers)
            in_flight: Dict[str, Tuple[Future, str]] = {}
            slot_in_flight: Dict[str, int] = {}
            max_rounds = max(240, 60 * workers)

            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="l3-autorun") as pool:
                for _round in range(max_rounds):
                    # 回收已完成任务，释放 worker/工种槽位
                    for task_id in list(in_flight):
                        fut, slot = in_flight[task_id]
                        if not fut.done():
                            continue
                        del in_flight[task_id]
                        slot_in_flight[slot] = max(0, slot_in_flight.get(slot, 0) - 1)
                        try:
                            fut.result()
                        except Exception as exc:  # pragma: no cover - worker 已自行捕获
                            _capture_error("submit", exc, task_id)
                            _mark_failed(task_id)

                    snap = self.get_snapshot(project_id)
                    grp = snap["groups"].get(target_gid)
                    if not grp or not grp.get("mutable") or grp.get("delivery"):
                        break
                    auth_id = grp["manifest"]["authorization_id"]
                    with state_lock:
                        failed_now = set(failed_tasks)
                        blocked_now = set(retry_blocked_tasks)

                    # 1) 待批件快速 approve / WAITING_DISPOSITION 自动开启新轮（不触发模型调用，主线程串行即可）
                    approved_any = False
                    if approve_pending:
                        for tid, item in list(grp["items"].items()):
                            if tid in in_flight or tid in failed_now:
                                continue
                            if item.get("state") == "WAITING_DISPOSITION" and item.get("blocking") \
                                    and item["blocking"].get("kind") not in ("convergence_gate", "no_verdict"):
                                try:
                                    self.apply_command(
                                        project_id,
                                        "retryround",
                                        {
                                            "spec_version": spec_version,
                                            "group_id": target_gid,
                                            "authorization_id": auth_id,
                                            "task_id": tid,
                                            "expected_revision": grp["state_revision"],
                                            "block_id": item["blocking"]["block_id"],
                                            "reason": "用户触发自动通过并交付，开启新一轮重做",
                                            "approval_mode": "auto",
                                            "approval_source": approval_source,
                                            "command_id": str(uuid4()),
                                        },
                                        allow_live=allow_live,
                                    )
                                    _record_step({"action": "retryround", "task_id": tid, "approval_mode": "auto", "approval_source": approval_source})
                                except Exception as exc:
                                    _capture_error("retryround", exc, tid)
                                    _mark_failed(tid)
                                approved_any = True
                                break
                            if item.get("state") == "PENDING_GOD" and item.get("artifact"):
                                try:
                                    self.apply_command(
                                        project_id,
                                        "approve",
                                        {
                                            "spec_version": spec_version,
                                            "group_id": target_gid,
                                            "authorization_id": auth_id,
                                            "task_id": tid,
                                            "expected_revision": item["state_revision"],
                                            "artifact_version": item["artifact"]["version"],
                                            "sha256": item["artifact"]["sha256"],
                                            "reason": "一键自动推进审核通过",
                                            "approval_mode": "auto",
                                            "approval_source": approval_source,
                                            "command_id": str(uuid4()),
                                        },
                                        allow_live=allow_live,
                                    )
                                    _record_step({"action": "approve", "task_id": tid, "approval_mode": "auto", "approval_source": approval_source})
                                except Exception as exc:
                                    _capture_error("approve", exc, tid)
                                    _mark_failed(tid)
                                approved_any = True
                                break
                    if approved_any:
                        continue

                    # 2) 扫描可 claim / 已在执行中的子项，按 worker 与工种生产者上限派发任务
                    for tid, item in list(grp["items"].items()):
                        if len(in_flight) >= workers:
                            break
                        if tid in in_flight or tid in failed_now or tid in blocked_now:
                            continue
                        discipline = str(item.get("discipline") or "system")
                        slot = self._autorun_slot_key(discipline, discipline_caps)
                        slot_cap = workers if discipline_caps is None else max(1, int(discipline_caps.get(slot, 1)))
                        if slot_in_flight.get(slot, 0) >= slot_cap:
                            continue
                        if item.get("can_claim"):
                            retry_failure = _is_retryable_failure(item)
                            retries_used = int(item.get("autorun_retry_count") or 0)
                            if retry_failure and retries_used >= max_item_retries and not _rebuild_sys(item, retries_used):
                                with state_lock:
                                    retry_blocked_tasks.add(tid)
                                    stopped_reason = (
                                        f"子项 {tid} 连续失败已达自动重试上限 {max_item_retries}，"
                                        "已停止自动 claim，等待人工/G2 介入。"
                                    )
                                logger.warning(
                                    "L3 autorun stopped retrying item [project=%s group=%s task=%s retries=%s]",
                                    project_id, target_gid, tid, retries_used,
                                )
                                continue
                            claim_body: Dict[str, Any] = {
                                "spec_version": spec_version,
                                "group_id": target_gid,
                                "authorization_id": auth_id,
                                "task_id": tid,
                                "expected_revision": item["state_revision"],
                                "command_id": str(uuid4()),
                            }
                            if retry_failure:
                                claim_body["autorun_retry"] = True
                                if _rebuild_sys(item, retries_used):
                                    claim_body["rebuild_sys"] = True
                            fut = pool.submit(_run_item, tid, claim_body, None, auth_id)
                            in_flight[tid] = (fut, slot)
                            slot_in_flight[slot] = slot_in_flight.get(slot, 0) + 1
                            continue
                        if item.get("state") == "EXECUTING" and item.get("claim"):
                            submit_body = {
                                "spec_version": spec_version,
                                "group_id": target_gid,
                                "authorization_id": auth_id,
                                "task_id": tid,
                                "expected_revision": item["state_revision"],
                                "generation": item["claim"]["generation"],
                                "claim_token": item["claim"]["token"],
                                "command_id": str(uuid4()),
                            }
                            fut = pool.submit(_run_item, tid, None, submit_body, auth_id)
                            in_flight[tid] = (fut, slot)
                            slot_in_flight[slot] = slot_in_flight.get(slot, 0) + 1

                    if in_flight:
                        futures_wait(
                            [fut for fut, _slot in in_flight.values()],
                            return_when=FIRST_COMPLETED,
                        )
                        continue

                    # 3) 无在途任务且无可派发子项：尝试合流 / 交付
                    if not grp.get("candidate") and not grp.get("blockers"):
                        try:
                            self.apply_command(
                                project_id,
                                "candidate",
                                {
                                    "spec_version": spec_version,
                                    "group_id": target_gid,
                                    "authorization_id": auth_id,
                                    "expected_revision": grp["state_revision"],
                                    "command_id": str(uuid4()),
                                },
                                allow_live=allow_live,
                            )
                            _record_step({"action": "candidate", "group_id": target_gid})
                        except Exception as exc:
                            _capture_error("candidate", exc)
                            break
                        continue

                    if grp.get("candidate") and not grp.get("delivery"):
                        try:
                            self.apply_command(
                                project_id,
                                "deliver",
                                {
                                    "spec_version": spec_version,
                                    "group_id": target_gid,
                                    "authorization_id": auth_id,
                                    "expected_revision": grp["state_revision"],
                                    "candidate_id": grp["candidate"]["candidate_id"],
                                    "package_sha256": grp["candidate"]["package_sha256"],
                                    "command_id": str(uuid4()),
                                },
                                allow_live=allow_live,
                            )
                            _record_step({"action": "deliver", "group_id": target_gid})
                            _autorun_total_merge(_record_step)
                        except Exception as exc:
                            _capture_error("deliver", exc)
                        break
                    break

            snap = self.get_snapshot(project_id)

        if stopped_reason is None:
            final_grp0 = (snap.get("groups") or {}).get(target_gid) or {}
            parked = [
                tid for tid, item in (final_grp0.get("items") or {}).items()
                if item.get("state") == "WAITING_DISPOSITION"
                and (item.get("blocking") or {}).get("kind") in ("convergence_gate", "no_verdict")
            ]
            if parked:
                stopped_reason = (
                    f"收敛硬闸/NO_VERDICT 挂起待人工裁决：{', '.join(sorted(parked))}"
                    "（自动审批不得重开，已停止自动推进该子项）。"
                )
        if not approve_pending and stopped_reason is None:
            final_grp = (snap.get("groups") or {}).get(target_gid) or {}
            pending = [
                tid for tid, item in (final_grp.get("items") or {}).items()
                if item.get("state") == "PENDING_GOD"
                or (item.get("state") == "WAITING_DISPOSITION" and item.get("blocking"))
            ]
            if pending:
                stopped_reason = (
                    f"待人工审批/处置：{', '.join(sorted(pending))}"
                    "（自动审批未显式开启，approve_pending/config 均未授权）。"
                )
        delivered = bool((snap.get("groups") or {}).get(target_gid, {}).get("delivery"))
        return {
            "snapshot": snap,
            "steps": steps,
            "group_id": target_gid,
            "delivered": delivered,
            "errors": errors,
            "stopped_reason": stopped_reason,
        }

    def _autorun_chain_impl(
        self,
        project_id: str,
        *,
        max_groups: Optional[Any] = None,
        max_errors: Optional[Any] = None,
        max_duration_sec: Optional[Any] = None,
        approve_pending: Optional[bool] = None,
        allow_live: bool = True,
        max_workers: Optional[int] = None,
        command_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """R-01 链式自动推进实现；调用方必须已持有 `_autorun_project_lock`。

        只编排既有 `_autorun_group_impl`：每个组仍走 dispatch -> claim -> submit
        -> (可选 approve) -> candidate -> deliver -> receive 的原路径与全部安全
        控制（暂停/撤销闸门、幂等 command_id、写域、审计）。本函数仅负责：
        组间预算/错误熔断、按 owner 终态决定是否继续、遇到人工门/激活门/拒收
        立即停止，以及把结果整理成可恢复的结构化记录。
        """
        from uuid import uuid4

        cache = getattr(self, "_autorun_chain_replays", None)
        replay_key = (project_id, command_id) if command_id else None
        if replay_key is not None and isinstance(cache, dict) and replay_key in cache:
            cached = cache[replay_key]
            return {**json.loads(json.dumps(cached)), "replayed": True}

        policy = self._autorun_chain_policy(
            max_groups=max_groups,
            max_errors=max_errors,
            max_duration_sec=max_duration_sec,
            approve_pending=approve_pending,
            max_workers=max_workers,
        )
        limit_groups = policy["max_groups"]
        limit_errors = policy["max_errors"]
        limit_duration = policy["max_duration_sec"]
        allowed_owners = policy["allowed_integration_owners"]
        terminal_map = policy["terminal_statuses"]
        workers = policy["max_workers"]
        started_wall = time.time()
        started_clock = _autorun_chain_clock()
        groups_out: List[Dict[str, Any]] = []
        all_steps: List[Dict[str, Any]] = []
        all_errors: List[Dict[str, Any]] = []
        attempted: set[str] = set()
        groups_driven = 0
        error_count = 0
        stop_code: Optional[str] = None
        stop_detail: Optional[str] = None
        owner: Optional[str] = None
        snap: Optional[Dict[str, Any]] = None

        def _iso(ts: float) -> str:
            return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))

        def _stop(code: str, detail: str) -> None:
            nonlocal stop_code, stop_detail
            if stop_code is None:
                stop_code, stop_detail = code, detail

        def _exc_entry(action_name: str, exc: BaseException, gid: Optional[str]) -> Dict[str, Any]:
            error_code = exc.code if isinstance(exc, OrchestratorError) else type(exc).__name__
            message = exc.message if isinstance(exc, OrchestratorError) else str(exc)
            entry: Dict[str, Any] = {"action": action_name, "error_code": error_code, "message": message}
            if gid:
                entry["group_id"] = gid
            if isinstance(exc, OrchestratorError) and exc.details:
                entry["details"] = exc.details
            return entry

        def _ids(values: Any) -> List[str]:
            out: List[str] = []
            for value in values or []:
                if isinstance(value, dict):
                    for key in ("group_id", "milestone_id", "block_id", "task_id", "reason", "code", "message"):
                        if value.get(key):
                            out.append(str(value[key]))
                            break
                    else:
                        out.append(json.dumps(value, ensure_ascii=False, sort_keys=True)[:80])
                else:
                    out.append(str(value))
            return out

        def _pending_items(grp: Dict[str, Any]) -> List[str]:
            return sorted(
                tid for tid, item in (grp.get("items") or {}).items()
                if item.get("state") == "PENDING_GOD"
                or (item.get("state") == "WAITING_DISPOSITION" and item.get("blocking"))
            )

        def _delivery_gate(grp: Dict[str, Any], owner_name: str) -> Tuple[str, Optional[str], Optional[str]]:
            """按 owner/终态策略判定一个已派发组能否继续（R-01 策略核心）。"""
            gid = grp.get("group_id")
            status = (grp.get("delivery") or {}).get("status")
            terminal = terminal_map.get(owner_name, [])
            if status in terminal:
                return "completed", None, None
            if status == "TECH_REJECTED":
                return "tech_rejected", "tech_rejected", (
                    f"组 {gid} 总合流退回 TECH_REJECTED；链式立即熔断，不再派发后续组，等待返工或人工裁决。")
            if status == "TECH_ACCEPTED":
                return "waiting_activation", "waiting_activation", (
                    f"组 {gid} 技术验收通过（TECH_ACCEPTED）但尚未激活为 MILESTONE_ACTIVE，"
                    "等待人工批准/激活门；链式不自动过门，也不派发依赖其激活的下游组。")
            if status == "MILESTONE_ACTIVE":
                return "terminal_status_not_allowed", "terminal_status_not_allowed", (
                    f"组 {gid} 已达到 MILESTONE_ACTIVE，但当前策略 terminal_statuses 未允许继续推进。")
            if status == "DELIVERED":
                if owner_name == "execution":
                    if grp.get("mutable"):
                        return "resumable", None, None
                    return "error", "error", (
                        f"组 {gid} 已交付（DELIVERED）但未到达允许终态且已不可变，无法继续推进。")
                return "waiting_activation", "waiting_activation", (
                    f"组 {gid} 已交付（DELIVERED）；integration_owner={owner_name} 时由编排层/L2 负责合流与激活，"
                    "链式在 L2 激活门/跨层边界停下，不伪造跨组闭环。")
            if status:
                return "error", "error", f"组 {gid} 交付状态 {status} 未被链式策略识别，停止。"
            # 总合流退回（TECH_REJECTED）后服务端会清空 delivery/candidate 并把子项置为
            # REJECTED_BY_GOD 等待返工/上帝裁决；拒收事实保留在 last_total_rejection。
            # 这是显式的失败终态，链式必须熔断，不能把空 delivery 当作“未开始”继续空转。
            last_rejection = grp.get("last_total_rejection")
            if isinstance(last_rejection, dict) and not grp.get("candidate") and not status:
                failure = last_rejection.get("failure") if isinstance(last_rejection.get("failure"), dict) else {}
                reason = str(failure.get("detail") or last_rejection.get("status") or "等待返工或人工裁决")
                code = str(failure.get("code") or "TOTAL_MERGE_REJECTED")
                return "tech_rejected", "tech_rejected", (
                    f"组 {gid} 总合流退回 TECH_REJECTED（{code}：{reason}）；"
                    "链式立即熔断，不再派发后续组，等待返工或人工裁决。")
            pending = _pending_items(grp)
            if pending:
                return "waiting_manual_approval", "waiting_manual_approval", (
                    f"组 {gid} 存在待人工审批/处置子项：{', '.join(pending)}"
                    "（自动审批未显式授权）；链式停住，不越过人工门。")
            return "incomplete", None, None

        try:
            while True:
                snap = self.get_snapshot(project_id)
                owner = snap.get("integration_owner") or getattr(getattr(self, "service", None), "integration_owner", None)
                plan = snap.get("plan") or {}
                entries = plan.get("groups") or []
                groups = snap.get("groups") or {}

                # 0) 安全闸门：暂停/撤销/未授权 owner 在每次驱动前都检查（含组间）。
                if snap.get("paused"):
                    _stop("paused", "项目已被暂停（paused_by_orchestrator），链式停止；恢复后可用新的 command_id 继续。")
                    break
                if snap.get("authorization_revoked"):
                    _stop("authorization_revoked", "项目授权已被撤销（revoked），链式立即停止；不自动重新授权或派发。")
                    break
                if owner not in allowed_owners:
                    _stop(
                        "unsupported_owner",
                        f"integration_owner={owner!r} 不在 allowed_integration_owners={allowed_owners} 中，链式拒绝推进。",
                    )
                    break

                # 1) 预检已派发组：允许终态跳过；遇到拒收/激活门/不允许终态/错误则停。
                gate_stop: Optional[Tuple[str, str]] = None
                resumable_gid: Optional[str] = None
                for entry in entries:
                    gid = entry.get("group_id")
                    grp = groups.get(gid)
                    if not grp:
                        continue
                    outcome, code, detail = _delivery_gate(grp, owner)
                    if outcome in ("completed", "incomplete"):
                        continue
                    if outcome == "resumable":
                        if resumable_gid is None:
                            resumable_gid = gid
                        continue
                    gate_stop = (code or "error", detail or f"组 {gid} 状态异常。")
                    break
                if gate_stop is not None:
                    _stop(*gate_stop)
                    break

                # 2) 选下一组：先续跑遗留 DELIVERED（execution owner 的 receive 重试），
                #    再按计划顺序选第一个 can_dispatch 的未派发就绪组；一次只推进一个组。
                candidate_gid: Optional[str] = None
                candidate_mode: Optional[str] = None
                if resumable_gid is not None and resumable_gid not in attempted:
                    candidate_gid, candidate_mode = resumable_gid, "resume"
                if candidate_gid is None:
                    for entry in entries:
                        gid = entry.get("group_id")
                        if not gid or gid in groups or gid in attempted:
                            continue
                        if entry.get("can_dispatch"):
                            candidate_gid, candidate_mode = gid, "dispatch"
                            break
                if candidate_gid is None:
                    if resumable_gid is not None and resumable_gid in attempted:
                        _stop(
                            "error",
                            f"组 {resumable_gid} 本次已重试总合流但仍停留在 DELIVERED，链式停止以免死循环。",
                        )
                    break

                # 3) 预算（组间检查）：时间预算与组数预算都只在还有可推进组时触发。
                if limit_duration > 0 and (_autorun_chain_clock() - started_clock) >= limit_duration:
                    _stop(
                        "budget_exhausted",
                        f"已达到时长预算 max_duration_sec={limit_duration}，下一候选组 {candidate_gid} 未推进；"
                        "可用新的 command_id 继续。",
                    )
                    break
                if groups_driven >= limit_groups:
                    _stop(
                        "max_groups_exceeded",
                        f"已达到组数预算 max_groups={limit_groups}，下一候选组 {candidate_gid} 未推进；"
                        "可用新的 command_id 或提高预算继续。",
                    )
                    break

                gid = candidate_gid
                attempted.add(gid)
                groups_driven += 1
                group_record: Dict[str, Any] = {
                    "sequence": len(groups_out) + 1,
                    "group_id": gid,
                    "mode": candidate_mode,
                    "outcome": "error",
                    "delivery_status": None,
                    "steps": [],
                    "errors": [],
                    "stopped_reason": None,
                    "delivered": False,
                }
                res: Dict[str, Any] = {"steps": [], "errors": [], "stopped_reason": None, "delivered": False}
                dispatch_failed = False
                if candidate_mode == "dispatch":
                    try:
                        self.apply_command(
                            project_id,
                            "dispatch",
                            {
                                "spec_version": snap["spec_version"],
                                "group_id": gid,
                                "plan_revision": snap["plan"]["revision_seq"],
                                "command_id": str(uuid4()),
                            },
                            allow_live=allow_live,
                        )
                    except Exception as exc:
                        entry_err = _exc_entry("dispatch", exc, gid)
                        res = {"steps": [], "errors": [entry_err], "stopped_reason": f"派发失败：{entry_err['message']}",
                               "delivered": False}
                        dispatch_failed = True
                if not dispatch_failed:
                    try:
                        # 原样传 approve_pending，让单组实现重新解析并保留真实 approval_source 审计。
                        res = self._autorun_group_impl(
                            project_id,
                            group_id=gid,
                            approve_pending=approve_pending,
                            allow_live=allow_live,
                            max_workers=workers,
                            reset_retries=False,
                        )
                    except Exception as exc:
                        entry_err = _exc_entry("autorun_group", exc, gid)
                        res = {"steps": [], "errors": [entry_err],
                               "stopped_reason": f"执行组异常：{entry_err['message']}", "delivered": False}

                # 以权威快照重新读取该组终态，不信任单组返回的 delivered 布尔（拒收也 delivered=True）。
                snap = self.get_snapshot(project_id)
                grp = (snap.get("groups") or {}).get(gid) or {}
                raw_steps = list(res.get("steps") or [])
                for st in raw_steps:
                    item = dict(st)
                    item.setdefault("group_id", gid)
                    group_record["steps"].append(item)
                    all_steps.append(item)
                raw_errors: List[Dict[str, Any]] = []
                for err_item in res.get("errors") or []:
                    item = dict(err_item)
                    item.setdefault("group_id", gid)
                    raw_errors.append(item)
                all_errors.extend(raw_errors)
                group_record["errors"] = raw_errors
                legacy_stop = res.get("stopped_reason")
                group_record["stopped_reason"] = legacy_stop
                group_record["delivered"] = bool(res.get("delivered"))
                delivery_status = ((grp.get("delivery") or {}).get("status")) if grp else None
                group_record["delivery_status"] = delivery_status

                if grp:
                    outcome, code, detail = _delivery_gate(grp, owner)
                else:
                    outcome, code, detail = "error", "error", f"组 {gid} 未出现在执行计划中（dispatch 可能失败）。"
                if outcome == "resumable":
                    outcome, code, detail = "error", "error", (
                        f"组 {gid} 仍停留在 DELIVERED，未能在本次调用内完成总合流，链式停止。")
                if outcome == "incomplete":
                    if raw_errors:
                        outcome, code, detail = "error", "error", (
                            f"组 {gid} 未完成交付：{legacy_stop or '存在执行错误'}（errors={len(raw_errors)}）。")
                    elif legacy_stop:
                        # 例如子项连续失败达到自动重试上限（等待人工/G2 介入）——按错误熔断，
                        # 不伪称人工审批门；待批件已由 _delivery_gate 归为 waiting_manual_approval。
                        outcome, code, detail = "error", "error", f"组 {gid} 未完成交付：{legacy_stop}"
                    else:
                        outcome, code, detail = "error", "error", f"组 {gid} 未完成交付且无明确停因，链式停止以免空转。"

                error_count += len(raw_errors)
                if outcome == "error" and not raw_errors:
                    error_count += 1
                group_record["outcome"] = outcome
                if outcome == "tech_rejected" and isinstance(grp.get("last_total_rejection"), dict):
                    # 结构化保留拒收原因（code/detail/evidence/package_sha256），便于调用方恢复与审计。
                    group_record["rejection"] = grp["last_total_rejection"]
                if outcome != "completed" and not group_record["stopped_reason"]:
                    group_record["stopped_reason"] = detail
                groups_out.append(group_record)

                if outcome == "error":
                    if error_count >= limit_errors:
                        _stop(
                            "error",
                            f"累计错误达到熔断阈值 max_errors={limit_errors}（累计 {error_count} 个）；"
                            f"最后错误组 {gid}：{detail}",
                        )
                        break
                    continue
                if outcome != "completed":
                    _stop(code or outcome, detail or f"组 {gid} 停在 {outcome}。")
                    break
                # 组到达允许终态；若过程中累计错误已达阈值，先熔断再考虑下一组。
                if error_count >= limit_errors:
                    _stop(
                        "error",
                        f"组 {gid} 已到允许终态，但累计错误达到熔断阈值 max_errors={limit_errors}"
                        f"（累计 {error_count} 个），停止推进下一组。",
                    )
                    break
        except Exception as exc:
            entry_err = _exc_entry("autorun_chain", exc, None)
            all_errors.append(entry_err)
            error_count += 1
            _stop("error", f"链式推进异常中止：{entry_err['message']}")

        try:
            snap = self.get_snapshot(project_id)
        except Exception as exc:
            if stop_code is None:
                entry_err = _exc_entry("snapshot", exc, None)
                all_errors.append(entry_err)
                error_count += 1
                _stop("error", f"无法读取最终快照：{entry_err['message']}")
            if snap is None:
                snap = {"project_id": project_id, "spec_version": "", "groups": {}, "plan": {"groups": []}}

        if stop_code is None:
            entries = (snap.get("plan") or {}).get("groups") or []
            groups = snap.get("groups") or {}
            owner_now = snap.get("integration_owner") or owner
            owner_terminal = set(terminal_map.get(owner_now or "", []))
            remaining: List[Dict[str, Any]] = []
            for entry in entries:
                gid = entry.get("group_id")
                grp = groups.get(gid)
                if grp is None:
                    remaining.append({"group_id": gid, "entry": entry})
                    continue
                status = (grp.get("delivery") or {}).get("status")
                if status in owner_terminal or status == "TECH_REJECTED":
                    continue
                remaining.append({"group_id": gid, "entry": entry, "grp": grp})
            error_records = [rec for rec in groups_out if rec.get("outcome") == "error"]
            if not entries and not groups:
                plan_error = (snap.get("plan") or {}).get("error")
                _stop(
                    "dependency_blocked",
                    "没有可推进的执行计划（plan 为空" + (f"：{plan_error}" if plan_error else "") + "）。",
                )
            elif not remaining:
                if error_records:
                    last_err = error_records[-1]
                    _stop(
                        "error",
                        f"链式推进结束：前面组出现错误（最后错误组 {last_err.get('group_id')}），详见 errors/groups。",
                    )
                else:
                    _stop(
                        "completed",
                        f"链式推进完成：共驱动 {groups_driven} 组、累计 {len(all_steps)} 步，"
                        "所有计划组均已达到允许终态。",
                    )
            elif error_records:
                last_err = error_records[-1]
                _stop(
                    "error",
                    f"链式推进结束：存在错误组（最后错误组 {last_err.get('group_id')}），"
                    f"且仍有 {len(remaining)} 个组未推进。",
                )
            else:
                parts: List[str] = []
                for item in remaining:
                    gid = item["group_id"]
                    entry = item["entry"]
                    grp = item.get("grp") or {}
                    bits: List[str] = []
                    blockers = entry.get("blockers") or grp.get("blockers") or []
                    if blockers:
                        bits.append("blockers=" + ",".join(_ids(blockers)))
                    if entry.get("freeze_reasons"):
                        bits.append("freeze=" + ",".join(_ids(entry.get("freeze_reasons"))))
                    if entry.get("capacity_wait"):
                        bits.append("capacity_wait=" + ",".join(_ids(entry.get("capacity_wait"))))
                    if entry.get("ownership_blocker"):
                        bits.append("ownership_blocked")
                    if grp.get("delivery") and not bits:
                        bits.append(f"delivery={((grp.get('delivery') or {}).get('status'))}")
                    if not bits:
                        bits.append(f"status={entry.get('status')}")
                    parts.append(f"{gid}[{'; '.join(bits)}]")
                dispatch_blocker_text = snap.get("dispatch_blocker")
                if isinstance(dispatch_blocker_text, dict):
                    parts.append("dispatch_blocker=" + str(
                        dispatch_blocker_text.get("message") or dispatch_blocker_text.get("code") or dispatch_blocker_text))
                elif dispatch_blocker_text:
                    parts.append(f"dispatch_blocker={dispatch_blocker_text}")
                _stop(
                    "dependency_blocked",
                    "剩余组暂不可推进（依赖未解锁/被冻结/容量或归属受阻）：" + "；".join(parts),
                )

        finished_wall = time.time()
        elapsed = max(0.0, _autorun_chain_clock() - started_clock)
        result: Dict[str, Any] = {
            "project_id": project_id,
            "command_id": command_id,
            "status": stop_code,
            "completed": stop_code == "completed",
            "stopped_reason": stop_code,
            "stop_detail": stop_detail,
            "policy": policy,
            "budget": {
                "max_groups": limit_groups,
                "groups_driven": groups_driven,
                "max_errors": limit_errors,
                "errors": error_count,
                "max_duration_sec": limit_duration,
                "elapsed_sec": round(elapsed, 3),
            },
            "groups": groups_out,
            "steps": all_steps,
            "errors": all_errors,
            # 整链语义：只有所有已派发组都到达允许终态（status=completed）才为 True；
            # 中途被人工门/激活门/拒收/错误/预算截停时，即使前面的组已交付也为 False。
            "delivered": stop_code == "completed",
            "replayed": False,
            "started_at": _iso(started_wall),
            "finished_at": _iso(finished_wall),
            "snapshot": snap,
        }
        if replay_key is not None:
            if not isinstance(cache, dict):
                cache = {}
                self._autorun_chain_replays = cache
            cache[replay_key] = json.loads(json.dumps(result))
            while len(cache) > _AUTORUN_CHAIN_REPLAY_LIMIT:
                oldest = next(iter(cache))
                if oldest == replay_key:
                    break
                cache.pop(oldest, None)
        return result

    def list_events(self, project_id: str, since_seq: int = 0) -> List[Dict[str, Any]]:
        session, _ = self._project_refs(project_id)
        return self.service.read_events(session, since_seq)

    def get_artifact_file(
        self,
        project_id: str,
        *,
        group_id: str,
        task_id: str,
        rel_path: str,
        version: Optional[int] = None,
    ) -> Tuple[bytes, str]:
        session, _ = self._project_refs(project_id)
        return self.service.read_artifact_file(
            session,
            group_id=group_id,
            task_id=task_id,
            rel_path=rel_path,
            version=version,
        )

    def emit_status_report(
        self,
        project_id: str,
        available_hours: Any = None,
        note: Any = None,
        force: Any = False,
    ) -> Dict[str, Any]:
        """Trigger an E12 status report; return a summary of what was sent.

        ``available_hours`` / ``note`` / ``force`` come from the request
        body.  Type errors raise ``ERR_SCHEMA_INVALID`` (HTTP 400);
        a missing ``available_hours`` falls back to the service config.
        """
        if note is not None and not isinstance(note, str):
            raise OrchestratorError("ERR_SCHEMA_INVALID", "note 必须是字符串。")
        if not isinstance(force, bool):
            raise OrchestratorError("ERR_SCHEMA_INVALID", "force 必须是布尔值。")
        with self._lock:
            session, bundle = self._require_project(project_id)
            try:
                report = self.service.emit_status_report(
                    session, bundle,
                    available_hours=available_hours, note=note, force=force,
                )
            except ValueError as exc:
                raise OrchestratorError("ERR_SCHEMA_INVALID", str(exc)) from exc
        summary: Dict[str, Any] = {
            "project_id": report["project_id"],
            "spec_version": report["spec_version"],
            "reported_at": report["reported_at"],
            "capacity": report["capacity"],
            "paused": report["paused"],
            "active_freezes": report["active_freezes"],
            "pressure_included": report["pressure_included"],
            "pressure_suppressed": report["pressure_suppressed"],
        }
        if report["pressure_included"]:
            summary.update(
                available_hours=report["available_hours"],
                estimated_remaining_hours=report["estimated_remaining_hours"],
                item_states=report["item_states"],
                velocity=report["velocity"],
                note=report["note"],
            )
        return summary

    def poll_protocol(self, project_id: str, after_seq: int = 0, limit: int = 100) -> Dict[str, Any]:
        session, bundle = self._project_refs(project_id)
        return self.service.poll_protocol_events(session, after_seq=after_seq, limit=limit)

    def reject_protocol(self, project_id: str, event_id: Any, reason: Any = "") -> Dict[str, Any]:
        with self._lock:
            session, _bundle = self._require_project(project_id)
            return self.service.reject_protocol_event(session, event_id, str(reason or ""))

    def receive_protocol(self, project_id: str, event: Any, attachment: Any) -> Dict[str, Any]:
        with self._lock:
            existing = self._sessions.get(project_id)
            ev_spec = event.get("spec_version") if isinstance(event, dict) else None
            if (existing is None or (ev_spec and existing.spec_version != ev_spec)) and isinstance(attachment, dict):
                raw_hdir = attachment.get("handoff_dir")
                if isinstance(raw_hdir, str) and raw_hdir.strip():
                    hpath = Path(raw_hdir).expanduser()
                    if not hpath.is_absolute():
                        hpath = self.base_dir / hpath
                    hpath = hpath.resolve()
                    allowed_roots = [
                        (self.base_dir / "handoff").resolve(),
                        (self.base_dir / "fixtures" / "handoff").resolve(),
                    ]
                    cfg = self.config if isinstance(self.config, dict) else {}
                    for raw_root in [cfg.get("handoff_root"), *((cfg.get("server") or {}).get("allowed_handoff_roots") or [])]:
                        if not raw_root:
                            continue
                        root_path = Path(str(raw_root)).expanduser()
                        if not root_path.is_absolute():
                            root_path = self.base_dir / root_path
                        allowed_roots.append(root_path.resolve())
                    if not any(hpath.is_relative_to(root) for root in allowed_roots):
                        raise OrchestratorError("ERR_PATH_NOT_ALLOWED", "E1 派单附件 handoff_dir 超出允许的根目录范围。")
                    if hpath.is_dir() and (hpath / "manifest.json").is_file():
                        loaded = self.load_handoff(
                            hpath,
                            engine_plugin_id=(
                                attachment.get("engine_plugin_id")
                                or (event.get("payload", {}) if isinstance(event, dict) else {}).get("engine_plugin_id")
                            ),
                            selection_source=(
                                attachment.get("engine_selection_source")
                                or ("l3_e1_attachment" if attachment.get("engine_plugin_id") else None)
                            ),
                        )
                        if loaded.project_id != project_id:
                            raise OrchestratorError(
                                "ERR_EXEC_CONFLICT",
                                f"E1 派单附带的 handoff 项目 ID ({loaded.project_id}) 与目标项目 ({project_id}) 不一致。",
                            )
        session, bundle = self._project_refs(project_id)
        # F9：receive 可能跨总合流/模型长调用，锁外执行；并发由 service
        # 侧 DB 事务与协议序号校验串行化，只读接口不再被它阻塞。
        return self.service.receive_protocol_event(session, bundle, event, attachment)

    def ack_protocol(self, project_id: str, event_id: Any) -> Dict[str, Any]:
        with self._lock:
            session, _bundle = self._require_project(project_id)
            return self.service.ack_protocol_event(session, event_id)


class ExecutionHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: Tuple[str, int],
        runtime: StandaloneExecutionRuntime,
        frontend_dir: Path,
    ) -> None:
        from .autorun_jobs import AutorunJobs
        self.autorun_jobs = AutorunJobs()
        self.runtime = runtime
        self.frontend_dir = frontend_dir.resolve()
        super().__init__(server_address, ExecutionRequestHandler)

    def handle_error(self, request: Any, client_address: Any) -> None:
        """客户端中途断开（keep-alive RST / 浏览器关闭）属正常现象，不污染错误日志。"""
        exc = sys.exc_info()[1]
        if isinstance(exc, _DISCONNECT_ERRORS):
            logger.debug("execution client disconnected %s: %s", client_address, exc)
            return
        super().handle_error(request, client_address)


class ExecutionRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, code: int, data: Any) -> None:
        body = (json.dumps(data, ensure_ascii=False) + "\n").encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except _DISCONNECT_ERRORS as exc:
            # 只捕获客户端断连异常，不改变正常响应行为。
            logger.debug("execution client disconnected while sending json: %s", exc)

    def _send_error_json(self, code: int, err_code: str, message: str, details: Optional[Dict[str, Any]] = None) -> None:
        try:
            self._send_json(code, {"error_code": err_code, "message": message, "details": details or {}})
        except _DISCONNECT_ERRORS as exc:
            logger.debug("execution client disconnected while sending error json: %s", exc)

    def _read_json_body(self) -> Dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length", "0") or 0)
        except (TypeError, ValueError) as exc:
            raise OrchestratorError("ERR_SCHEMA_INVALID", f"Content-Length 非法: {exc}") from exc
        if length < 0:
            raise OrchestratorError("ERR_SCHEMA_INVALID", "Content-Length 不可为负数")
        if length > 16 * 1024 * 1024:
            raise OrchestratorError("ERR_REQUEST_TOO_LARGE", "请求体超过 16MiB 上限")
        if length == 0:
            return {}
        raw = self.rfile.read(length).decode("utf-8")
        if not raw.strip():
            return {}
        try:
            obj = json.loads(raw)
            return obj if isinstance(obj, dict) else {}
        except Exception as exc:
            raise OrchestratorError("ERR_SCHEMA_INVALID", f"JSON 解析失败: {exc}") from exc

    def _validated_path(self, raw_path: str) -> str:
        if "\\" in raw_path or ":" in raw_path or any(ord(ch) < 32 for ch in raw_path):
            raise OrchestratorError("ERR_INVALID_PATH", "请求路径包含非法字符。")
        parts = raw_path.split("/")
        if any(part in (".", "..") for part in parts):
            raise OrchestratorError("ERR_INVALID_PATH", "请求路径禁止包含 . 或 .. 段。")
        m_pid = re.match(r"^/api/projects/([^/]+)", raw_path)
        if m_pid and not SAFE_IDENTIFIER_RE.fullmatch(m_pid.group(1)):
            raise OrchestratorError("ERR_INVALID_PROJECT_ID", "非法 project_id。")
        return raw_path

    def _strip_prefix(self, path: str) -> Tuple[str, bool]:
        if path == "/execution":
            return "/", False
        if path.startswith("/execution/"):
            return path[len("/execution") :], False
        if path == "/screen" or path.startswith("/screen/"):
            return path, True
        return path, False

    def _serve_static(self, rel: str, is_screen: bool) -> bool:
        if is_screen and rel in ("/screen", "/screen/"):
            fname = "screen.html"
        elif is_screen and rel.startswith("/screen/"):
            fname = STATIC_MAP.get("/" + rel[len("/screen/") :])
        else:
            fname = STATIC_MAP.get(rel)
        if not fname:
            return False
        fpath = self.server.frontend_dir / fname  # type: ignore[attr-defined]
        if not fpath.is_file():
            self._send_error_json(404, "ERR_NOT_FOUND", f"静态资源不存在: {fname}")
            return True
        data = fpath.read_bytes()
        ctype, _ = mimetypes.guess_type(fpath.name)
        try:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", f"{ctype or 'text/plain'}; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
        except _DISCONNECT_ERRORS as exc:
            logger.debug("execution client disconnected while serving static: %s", exc)
        return True

    def _playwindow(self, path: str) -> None:
        from .playwindow import discover_packages, resolve_file
        import shutil

        packages = discover_packages()
        if path == "/api/playwindow/packages":
            self._send_json(200, {"packages": [p.metadata() for p in packages.values()]})
            return
        package_id, _, relative = path[len("/playwindow/"):].partition("/")
        try:
            package = packages[package_id]
            file, mime = resolve_file(package, relative)
            stream = file.open("rb")
        except (KeyError, ValueError, OSError, RuntimeError):
            self._send_error_json(404, "ERR_PLAYWINDOW_FILE", "试玩文件不存在")
            return
        with stream:
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(file.stat().st_size))
            self.send_header("Cache-Control", "no-store")
            if package.kind == "godot-web":
                self.send_header("Cross-Origin-Opener-Policy", "same-origin")
                self.send_header("Cross-Origin-Embedder-Policy", "require-corp")
            elif self.headers.get("Origin") == "null":
                # Sandbox without allow-same-origin uses an opaque origin for ES modules.
                self.send_header("Access-Control-Allow-Origin", "null")
            self.end_headers()
            shutil.copyfileobj(stream, self.wfile)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        raw_path = unquote(parsed.path)
        qs = parse_qs(parsed.query)
        rt: StandaloneExecutionRuntime = self.server.runtime  # type: ignore[attr-defined]

        try:
            play_path, _ = self._strip_prefix(raw_path)
            if play_path == "/api/playwindow/packages" or play_path.startswith("/playwindow/"):
                self._playwindow(play_path)
                return
            raw_path = self._validated_path(raw_path)
            m = re.fullmatch(r"/api/projects/([^/]+)/execution/jobs/([a-f0-9]{32})", self._strip_prefix(raw_path)[0])
            if m:
                job = self.server.autorun_jobs.get(*m.groups())
                if job is None:
                    self._send_error_json(404, "ERR_JOB_NOT_FOUND", "任务不存在或已过期。")
                else:
                    self._send_json(200, job)
                return
            if raw_path == "/api/health":
                remote = rt.service.remote
                force_mock = bool(rt.service.force_mock)
                health = rt.health_snapshot()
                effective_mode = health["mode"]
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "layer": "execution_plane",
                        "projects": health["projects"],
                        "force_mock": force_mock,
                        "mode": effective_mode,
                        "effective_mode": effective_mode,
                        "shared_blob_mode": bool(getattr(remote, "shared_blob_mode", False)),
                        "blob_root": str(remote.blob_store.root) if getattr(remote, "blob_store", None) else None,
                    },
                )
                return
            if raw_path in ("/", "/execution", "/screen"):
                self.send_response(302)
                self.send_header("Location", "/screen/" if raw_path == "/screen" else "/execution/")
                self.end_headers()
                return

            path, is_screen = self._strip_prefix(raw_path)

            if path == "/screen/api/projects" or path == "/api/screen/projects":
                self._send_json(200, {"projects": rt.list_projects(), "project_items": rt.list_project_items()})
                return
            m = re.fullmatch(r"(?:/screen)?/api/screen/projects/([^/]+)", path) or re.fullmatch(
                r"/screen/api/projects/([^/]+)", path
            )
            if m:
                self._send_json(200, rt.get_screen(m.group(1)))
                return

            if path == "/api/projects":
                self._send_json(200, {"projects": rt.list_project_items()})
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution", path)
            if m:
                self._send_json(200, rt.get_snapshot(m.group(1)))
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution/ai-settings", path)
            if m:
                self._send_json(200, rt.ai_settings(m.group(1)))
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution/artifact-file", path)
            if m:
                gid = (qs.get("group_id") or [""])[0]
                tid = (qs.get("task_id") or [""])[0]
                rel_file = (qs.get("path") or [""])[0]
                ver_raw = (qs.get("version") or [""])[0]
                ver = int(ver_raw) if ver_raw.isdigit() else None
                if not gid or not tid or not rel_file:
                    self._send_error_json(400, "ERR_SCHEMA_INVALID", "缺少 group_id / task_id / path 参数。")
                    return
                raw, mime = rt.get_artifact_file(
                    m.group(1),
                    group_id=gid,
                    task_id=tid,
                    rel_path=rel_file,
                    version=ver,
                )
                try:
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", mime)
                    self.send_header("Content-Length", str(len(raw)))
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Accept-Ranges", "bytes")
                    if mime.startswith("image/svg+xml"):
                        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; sandbox")
                    elif mime.startswith("text/html"):
                        self.send_header("Content-Security-Policy", "sandbox allow-scripts")
                    self.end_headers()
                    self.wfile.write(raw)
                except _DISCONNECT_ERRORS as exc:
                    logger.debug("execution client disconnected while sending artifact: %s", exc)
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution/checks", path)
            if m:
                self._send_json(200, rt.get_check_index(m.group(1)))
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution/events/stream", path)
            if m:
                pid = m.group(1)
                since = int(self.headers.get("Last-Event-ID") or (qs.get("since_seq") or ["0"])[0] or 0)
                rt._require_project(pid)
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                cursor = since
                try:
                    for _ in range(120):
                        evs = rt.list_events(pid, since_seq=cursor)
                        if evs:
                            for ev in evs:
                                seq = int(ev.get("seq", cursor))
                                cursor = max(cursor, seq)
                                chunk = f"id: {seq}\nevent: execution\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"
                                self.wfile.write(chunk.encode("utf-8"))
                            self.wfile.flush()
                        else:
                            self.wfile.write(b": keepalive\n\n")
                            self.wfile.flush()
                        time.sleep(1.5)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution/events", path)
            if m:
                since = int((qs.get("since_seq") or ["0"])[0])
                self._send_json(200, {"events": rt.list_events(m.group(1), since_seq=since)})
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution/protocol/poll", path)
            if m:
                if not is_local_operator(self):
                    self._send_error_json(403, "ERR_FORBIDDEN", "仅允许本机编排器轮询执行层协议消息。")
                    return
                after_seq = int((qs.get("after_seq") or ["0"])[0])
                limit = int((qs.get("limit") or ["100"])[0])
                self._send_json(200, rt.poll_protocol(m.group(1), after_seq=after_seq, limit=limit))
                return

            if self._serve_static(path, is_screen):
                return

            self._send_error_json(404, "ERR_NOT_FOUND", f"未找到执行层接口: {raw_path}")
        except OrchestratorError as exc:
            status = (
                404 if exc.code == "ERR_PROJECT_NOT_FOUND"
                else 409 if exc.code == "ERR_EXEC_CONFLICT"
                else 413 if exc.code in ("ERR_REQUEST_TOO_LARGE", "ERR_PAYLOAD_TOO_LARGE")
                else 403 if exc.code in ("ERR_PATH_NOT_ALLOWED", "ERR_FORBIDDEN")
                else 400
            )
            self._send_error_json(status, exc.code, exc.message, exc.details)
        except Exception as exc:
            self._send_error_json(500, "ERR_INTERNAL", str(exc))

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        raw_path = unquote(parsed.path)
        rt: StandaloneExecutionRuntime = self.server.runtime  # type: ignore[attr-defined]

        if raw_path == "/screen" or raw_path.startswith("/screen/"):
            # Drain request body before replying 405 to prevent TCP RST (WinError 10053) on Windows
            try:
                length = int(self.headers.get("Content-Length", "0") or "0")
                if length > 0:
                    self.rfile.read(min(length, 1024 * 1024))
            except Exception:
                pass
            self._send_error_json(405, "ERR_READ_ONLY", "执行大屏为只读入口。")
            return

        path, _ = self._strip_prefix(raw_path)
        try:
            raw_path = self._validated_path(raw_path)
            path, _ = self._strip_prefix(raw_path)
            body = self._read_json_body()
            if path == "/api/ai-settings/default":
                if not is_local_operator(self) or self.headers.get_content_type() != "application/json":
                    self._send_error_json(403, "ERR_FORBIDDEN", "仅允许本机同源 JSON 请求修改默认执行层 AI 配置。")
                    return
                roster = body.get("roster")
                if not isinstance(roster, dict):
                    raise OrchestratorError("ERR_SCHEMA_INVALID", "缺少 roster 参数。")
                self._send_json(200, rt.set_default_roster(roster))
                return

            if path == "/api/projects/load":
                if not is_local_operator(self) or self.headers.get_content_type() != "application/json":
                    self._send_error_json(403, "ERR_FORBIDDEN", "仅允许本机同源 JSON 请求加载交接包。")
                    return
                hdir = body.get("handoff_dir")
                if not hdir or not isinstance(hdir, str):
                    raise OrchestratorError("ERR_SCHEMA_INVALID", "缺少 handoff_dir 参数。")
                target = Path(hdir).expanduser()
                if not target.is_absolute():
                    target = rt.base_dir / target
                target = target.resolve()
                allowed_roots = [
                    (rt.base_dir / "handoff").resolve(),
                    (rt.base_dir / "fixtures" / "handoff").resolve(),
                ]
                cfg = rt.config if isinstance(rt.config, dict) else {}
                for raw_root in [cfg.get("handoff_root"), *((cfg.get("server") or {}).get("allowed_handoff_roots") or [])]:
                    if not raw_root:
                        continue
                    root_path = Path(str(raw_root)).expanduser()
                    if not root_path.is_absolute():
                        root_path = rt.base_dir / root_path
                    allowed_roots.append(root_path.resolve())
                if not any(target.is_relative_to(root) for root in allowed_roots):
                    self._send_error_json(403, "ERR_PATH_NOT_ALLOWED", "handoff_dir 超出允许的根目录范围。")
                    return
                if not target.is_dir() or not (target / "manifest.json").is_file():
                    raise OrchestratorError("ERR_HANDOFF_NOT_FOUND", "handoff_dir 不存在或缺少 manifest.json。")
                req_engine = str(body.get("engine_plugin_id") or "").strip().lower() or None
                sel_source = str(body.get("engine_selection_source") or "").strip() or None
                sess = rt.load_handoff(
                    target,
                    engine_plugin_id=req_engine,
                    selection_source=sel_source,
                )
                self._send_json(
                    200,
                    {
                        "project_id": sess.project_id,
                        "spec_version": sess.spec_version,
                        "engine_plugin_id": sess.tech_profile.engine_plugin_id if sess.tech_profile else None,
                        "engine_selection_source": sess.tech_profile.engine_selection_source if sess.tech_profile else None,
                    },
                )
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution/autorun", path)
            if m:
                allow_live = is_local_operator(self) and self.headers.get_content_type() == "application/json"
                status, res = self.server.autorun_jobs.submit(
                    rt.autorun_group,
                    m.group(1),
                    group_id=body.get("group_id"),
                    approve_pending=body.get("approve_pending"),
                    allow_live=allow_live,
                    max_workers=body.get("max_workers"),
                    reset_retries=bool(body.get("reset_retries", False)),
                )
                self._send_json(status, res)
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution/autorun_chain", path)
            if m:
                allow_live = is_local_operator(self) and self.headers.get_content_type() == "application/json"
                status, res = self.server.autorun_jobs.submit(
                    rt.autorun_chain,
                    m.group(1),
                    max_groups=body.get("max_groups"),
                    max_errors=body.get("max_errors"),
                    max_duration_sec=body.get("max_duration_sec"),
                    approve_pending=body.get("approve_pending"),
                    allow_live=allow_live,
                    max_workers=body.get("max_workers"),
                    command_id=body.get("command_id"),
                )
                self._send_json(status, res)
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution/protocol/(send|ack|reject)", path)
            if m:
                if not is_local_operator(self) or self.headers.get_content_type() != "application/json":
                    self._send_error_json(403, "ERR_FORBIDDEN", "仅允许本机同源 JSON 协议桥请求。")
                    return
                if m.group(2) == "send":
                    if not isinstance(body.get("event"), dict) or not isinstance(body.get("attachment"), dict):
                        raise OrchestratorError("ERR_SCHEMA_INVALID", "协议消息缺少 event/attachment。")
                    res = rt.receive_protocol(m.group(1), body["event"], body["attachment"])
                elif m.group(2) == "reject":
                    res = rt.reject_protocol(m.group(1), body.get("event_id"), body.get("reason", ""))
                else:
                    res = rt.ack_protocol(m.group(1), body.get("event_id"))
                self._send_json(200, res)
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution/ai-settings(/test)?", path)
            if m:
                if not is_local_operator(self) or self.headers.get_content_type() != "application/json":
                    self._send_error_json(403, "ERR_FORBIDDEN", "仅允许本机同源 JSON 请求修改执行层 AI 配置。")
                    return
                res = rt.test_ai_connection(m.group(1), body) if m.group(2) else rt.ai_settings(m.group(1), body)
                self._send_json(200, res)
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution/status-report", path)
            if m:
                if not is_local_operator(self) or self.headers.get_content_type() != "application/json":
                    self._send_error_json(403, "ERR_FORBIDDEN", "仅允许本机同源 JSON 请求触发状态报告。")
                    return
                # body 可选字段：available_hours（>0 数值，缺省用 service
                # 配置）、note（字符串）、force（布尔，绕 1h 节流不绕
                # 60s 同签名去重）。空 body = 旧行为。
                res = rt.emit_status_report(
                    m.group(1),
                    available_hours=body.get("available_hours"),
                    note=body.get("note"),
                    force=body.get("force", False),
                )
                self._send_json(200, res)
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution/([a-z_]+)", path)
            if m:
                allow_live = is_local_operator(self) and self.headers.get_content_type() == "application/json"
                if m.group(2) in {"dead_letters", "replay_dead_letter"} and not allow_live:
                    self._send_error_json(403, "ERR_FORBIDDEN", "仅允许本机同源 JSON 请求。")
                    return
                res = rt.apply_command(m.group(1), m.group(2), body, allow_live=allow_live)
                is_qa_failed = (
                    m.group(2) == "run_qa_final"
                    and isinstance(res, dict)
                    and (
                        res.get("status") == "FAILED"
                        or (
                            isinstance(res.get("integration_action"), dict)
                            and res["integration_action"].get("status") == "FAILED"
                        )
                    )
                )
                self._send_json(422 if (isinstance(res, dict) and (res.get("degraded") or is_qa_failed)) else 200, res)
                return

            self._send_error_json(404, "ERR_NOT_FOUND", f"未找到执行层接口: {raw_path}")
        except OrchestratorError as exc:
            status = (
                404 if exc.code == "ERR_PROJECT_NOT_FOUND"
                else 409 if exc.code == "ERR_EXEC_CONFLICT"
                else 413 if exc.code in ("ERR_REQUEST_TOO_LARGE", "ERR_PAYLOAD_TOO_LARGE")
                else 403 if exc.code in ("ERR_PATH_NOT_ALLOWED", "ERR_FORBIDDEN")
                else 400
            )
            self._send_error_json(status, exc.code, exc.message, exc.details)
        except Exception as exc:
            self._send_error_json(500, "ERR_INTERNAL", str(exc))
