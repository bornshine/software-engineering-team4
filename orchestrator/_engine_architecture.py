"""Internal mixin for ``orchestrator.engine``: Architecture planning, backfill, XINTEG activation, descoping, and project bootstrap/upgrade mixin."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from se_contracts.protocol import IntegrationError
from se_contracts.schemas import (
    BudgetState,
    HandoffBundle,
    OrchestratorError,
    ProjectState,
    SessionState,
    TaskStatus,
)

from ._engine_helpers import _eng
from .architecture_planner import ArchitecturePlanResult

_REPLAN_LOCKED_REASON = (
    "项目已批准验收场景或已派发任务至执行层，不能中途重写已锁定的任务图；"
    "当前架构图可直接正常推进，请前往「03 执行产出」继续制作。"
)
_REPLAN_LOCKED_TASK_STATES = frozenset(
    {
        TaskStatus.RUNNING,
        TaskStatus.SUCCEEDED,
        TaskStatus.WAITING_DECISION,
        TaskStatus.FAILED,
    }
)


class _EngineArchitectureMixin:
    """Architecture planning, backfill, XINTEG activation, descoping, and project bootstrap/upgrade mixin."""

    def _architecture_path(self, project_id: str) -> Path:
        return self.store.project_dir(project_id) / "architecture_plan.json"

    def _architecture_record(self, project_id: str) -> Optional[Dict[str, Any]]:
        return _eng().load_architecture(self._architecture_path(project_id))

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
        if _eng().is_backfill_plan(plan):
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
        if plan is not None and not _eng().is_backfill_plan(plan):
            return {"plan": plan, "meta": meta or {}, "backfill": False}
        if plan is not None and _eng().is_backfill_plan(plan) and self._backfill_plan_is_fresh(plan, session):
            return {"plan": plan, "meta": meta or {}, "backfill": True}
        if not self._session_has_plannable_tasks(session):
            return None
        try:
            bundle = self._get_bundle(session)
        except Exception:
            bundle = None
        result = _eng().build_backfill_architecture(session, bundle)
        result.meta["spec_version"] = session.spec_version
        result.meta["project_id"] = project_id
        if persist:
            _eng().save_architecture(self._architecture_path(project_id), result)
        return {"plan": result.plan, "meta": result.meta, "backfill": True}

    def _arch_registry_mode(self) -> str:
        try:
            return str(self.arch_registry.get_arch_spec().get("effective_mode") or "off")
        except Exception:
            return "off"

    def _replan_lock_reason_locked(self, session: SessionState) -> Optional[str]:
        """Return a human-readable lock reason if task-graph replanning is unsafe.

        Replanning rewrites task IDs/XINTEG checkpoints and resets undispatched
        E1 state, so it must be refused once any group has been dispatched, G2
        scenarios have been approved/frozen, or any task has entered active or
        terminal execution.  Must be called with ``self._lock`` held.
        """
        e1_path = self._e1_e8_state_path(session.project_id)
        if e1_path.is_file():
            try:
                e1_data = json.loads(e1_path.read_text(encoding="utf-8"))
            except Exception:
                e1_data = {}
            if isinstance(e1_data, dict) and e1_data.get("spec_version") == session.spec_version:
                if bool(e1_data.get("dispatched")):
                    return _REPLAN_LOCKED_REASON
                published = (e1_data.get("plan") or {}).get("published_plan") or {}
                if _eng().approved_scenario_files(published) is not None:
                    return _REPLAN_LOCKED_REASON
        for task in session.tasks.values():
            if task.state in _REPLAN_LOCKED_TASK_STATES:
                return _REPLAN_LOCKED_REASON
        return None

    def get_architecture_status(self, project_id: str) -> Dict[str, Any]:
        """Planning/display state contract consumed by the studio UI (``planning`` key).

        Shape: ``{status, planning, architecture_enabled, can_generate, can_replan,
        error, backfill_mode, source, fallback_reason, model, provider, mode,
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
            replan_blocked_reason = self._replan_lock_reason_locked(session)
            base: Dict[str, Any] = {
                "status": "missing",
                "planning": False,
                "architecture_enabled": bool(reg_enabled or tasks_exist),
                "can_generate": bool(tasks_exist or reg_enabled),
                "can_replan": replan_blocked_reason is None,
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
        """Ensure a displayable modular architecture exists, or replan when ``force=True``.

        - ``force=False``: idempotent status probe; legacy projects without an
          architecture plan receive a display-only backfill cached on disk.
        - ``force=True``: contract-safe replanning.  Refuses to mutate task IDs
          when E1 dispatch or G2 scenario approval has already locked the graph
          (returning ``replan_blocked=True, can_replan=False``).  Before lock,
          runs ``_plan_and_compile_architecture`` outside ``self._lock`` and
          atomically replaces ``architecture_plan.json``, session tasks/edges,
          CPM, and undispatched E1 state.  Legacy projects with
          ``dag_architect.mode == "off"`` remain idempotent visual-only backfill.
        """
        if not force:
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
                    run["started_at"] = run.get("started_at") or _eng().utc_now_iso()
                    run["finished_at"] = _eng().utc_now_iso()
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
                    run["started_at"] = run.get("started_at") or _eng().utc_now_iso()
                    run["finished_at"] = _eng().utc_now_iso()
                    run["error"] = "当前项目尚无任务基线，无法生成模块化架构；请先完成项目初始化。"
                return self.get_architecture_status(project_id)

        with self._lock:
            session = self._load_session(project_id)
            spec = session.spec_version
            run = self._arch_runs.setdefault(project_id, {})
            blocked_reason = self._replan_lock_reason_locked(session)
            if blocked_reason is not None:
                return {
                    **self.get_architecture_status(project_id),
                    "replan_blocked": True,
                    "replan_blocked_reason": blocked_reason,
                    "can_replan": False,
                }
            if run.get("status") == "planning":
                return self.get_architecture_status(project_id)
            cfg_mode = str(_eng().normalize_arch_config(self.config).get("mode") or "off").lower()
            arch_mode_on = bool(self.arch_registry.can_generate() and cfg_mode != "off")
            if not arch_mode_on:
                if self._session_has_plannable_tasks(session):
                    run["status"] = "ready"
                    run["started_at"] = run.get("started_at") or _eng().utc_now_iso()
                    run["finished_at"] = _eng().utc_now_iso()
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
            if not self._session_has_plannable_tasks(session):
                run["status"] = "failed"
                run["started_at"] = run.get("started_at") or _eng().utc_now_iso()
                run["finished_at"] = _eng().utc_now_iso()
                run["error"] = "当前项目尚无任务基线，无法生成模块化架构；请先完成项目初始化。"
                return self.get_architecture_status(project_id)
            bundle = self._get_bundle(session)
            engine_plugin_id = getattr(session.tech_profile, "engine_plugin_id", None)
            baseline_graph = _eng().build_task_graph(bundle, engine_plugin_id=engine_plugin_id)
            _eng().apply_estimates(baseline_graph.tasks, self.config)
            run["status"] = "planning"
            run["started_at"] = _eng().utc_now_iso()
            run["finished_at"] = None
            run["error"] = None

        replan_exc: Optional[Exception] = None
        arch_result: Optional[ArchitecturePlanResult] = None
        try:
            arch_result = self._plan_and_compile_architecture(
                bundle, baseline_graph, engine_plugin_id=engine_plugin_id, persist=False
            )
        except Exception as exc:
            replan_exc = exc

        with self._lock:
            session = self._load_session(project_id)
            run = self._arch_runs.setdefault(project_id, {})
            if replan_exc is not None:
                err_msg = self.guard.redact_text(str(replan_exc))
                run["status"] = "failed"
                run["finished_at"] = _eng().utc_now_iso()
                run["error"] = err_msg
                return {
                    **self.get_architecture_status(project_id),
                    "status": "failed",
                    "planning": False,
                    "error": err_msg,
                    "replan_error": err_msg,
                    "replanned": False,
                    "replan_blocked": False,
                }
            if arch_result is None:
                run["status"] = "ready"
                run["finished_at"] = _eng().utc_now_iso()
                run["error"] = None
                return {
                    **self.get_architecture_status(project_id),
                    "replanned": False,
                    "replan_blocked": False,
                }
            blocked_now = self._replan_lock_reason_locked(session)
            if blocked_now is not None:
                run["status"] = (
                    "ready" if self._get_architecture(project_id, session.spec_version) is not None else "failed"
                )
                run["finished_at"] = _eng().utc_now_iso()
                run["error"] = None
                return {
                    **self.get_architecture_status(project_id),
                    "replanned": False,
                    "replan_blocked": True,
                    "replan_blocked_reason": blocked_now,
                    "can_replan": False,
                }
            _eng().apply_estimates(baseline_graph.tasks, self.config)
            _eng().save_architecture(self._architecture_path(project_id), arch_result)
            session.tasks = {t.task_id: t for t in baseline_graph.tasks}
            session.edges = [
                [dep, t.task_id]
                for t in baseline_graph.tasks
                for dep in t.depends_on
                if dep in session.tasks
            ]
            self._refresh_dependencies_locked(session)
            self._refresh_cpm_locked(session)
            e1_path = self._e1_e8_state_path(project_id)
            if e1_path.is_file():
                e1_path.unlink(missing_ok=True)
            self._load_e1_e8_state(session, bundle)
            self.store.save_session(session)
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
                    "replanned": True,
                },
            )
            run["status"] = "ready"
            run["finished_at"] = _eng().utc_now_iso()
            run["error"] = None
            return {
                **self.get_architecture_status(project_id),
                "replanned": True,
                "replan_blocked": False,
            }

    def _descoping_state(self, project_id: str, spec_version: Optional[str] = None) -> Dict[str, Any]:
        # descoping.load_state/save_state resolve paths as
        # ``<state_root>/<project_id>/descoping_state.json``; pass the store's state root
        # (NOT project_dir, which would nest the project id twice and never be found).
        try:
            state = _eng().descoping_mod.load_state(self.store.state_root, project_id)
        except Exception:
            state = _eng().descoping_mod.empty_state(project_id, spec_version)
        if spec_version and state.get("spec_version") and state.get("spec_version") != spec_version:
            state = _eng().descoping_mod.empty_state(project_id, spec_version)
        return state

    def _save_descoping_state(self, project_id: str, state: Dict[str, Any]) -> None:
        safe = self.guard.redact_obj(state)
        _eng().descoping_mod.save_state(self.store.state_root, project_id, safe)

    def _duration_overrides(self, project_id: str, spec_version: Optional[str] = None) -> Dict[str, float]:
        arch = self._get_architecture(project_id, spec_version)
        if not arch:
            return {}
        try:
            return _eng().descoping_mod.duration_overrides(arch, self._descoping_state(project_id, spec_version))
        except Exception:
            return {}

    def _refresh_cpm_locked(self, session: SessionState) -> None:
        session.cpm = _eng().compute_cpm(
            list(session.tasks.values()),
            session.lead_pillars,
            duration_overrides=self._duration_overrides(session.project_id, session.spec_version),
        )

    def _plan_and_compile_architecture(
        self,
        bundle: HandoffBundle,
        graph: Any,
        *,
        engine_plugin_id: Optional[str] = None,
        persist: bool = True,
    ) -> Optional[ArchitecturePlanResult]:
        """Run the LLM architect (or deterministic fallback) and refine the baseline graph.

        Returns None when ``dag_architect.mode == "off"`` (legacy behaviour preserved).
        """
        cfg = _eng().normalize_arch_config(self.config)
        if str(cfg.get("mode") or "off").lower() == "off":
            return None
        planner_cfg = self.arch_registry.get_planner_config()
        if str(planner_cfg.get("mode") or "off").lower() == "off":
            planner_cfg = dict(cfg)
        spec = self.arch_registry.get_arch_spec()
        arch_client = _eng().build_architect_client(spec)
        result = _eng().plan_architecture(
            bundle,
            {t.task_id: t for t in graph.tasks},
            config=planner_cfg,
            client=arch_client,
            is_mock=self.is_mock_mode(),
        )
        compiled = _eng().compile_architecture(
            bundle, {t.task_id: t for t in graph.tasks}, result.plan, engine_plugin_id=engine_plugin_id
        )
        ordered = [compiled[t.task_id] for t in graph.tasks] + [
            compiled[nid] for nid in _eng().xintegr_node_ids(result.plan) if nid in compiled
        ]
        # keep any baseline task that is not in the plan (defensive; normally only XINTEG is added)
        seen = {t.task_id for t in ordered}
        ordered.extend(t for tid, t in compiled.items() if tid not in seen)
        graph.tasks = ordered
        result.meta["spec_version"] = bundle.manifest.spec_version
        result.meta["project_id"] = bundle.manifest.project_id
        if persist:
            _eng().save_architecture(self._architecture_path(bundle.manifest.project_id), result)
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
                _eng().logger.warning("XINTEG 暂停激活，E1 状态读取失败 [project=%s error=%s]",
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
        new_state, outcome = _eng().descoping_mod.plan_descoping(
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
            new_state, outcome = _eng().descoping_mod.plan_descoping(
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
                new_state, outcome = _eng().descoping_mod.approve_proposal(
                    state, proposal_id, task_ids=task_ids, reviewer=reviewer
                )
                event_type = "DESCOPING_APPROVED"
            else:
                new_state, outcome = _eng().descoping_mod.reject_proposal(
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
        bundle = _eng().load_handoff_bundle(handoff_dir)
        if auxiliary_mode is None:
            if strict_auxiliary is not None:
                auxiliary_mode = "strict" if strict_auxiliary else "compat"
            else:
                auxiliary_mode = str(self.config.get("ingest", {}).get("auxiliary_files", "compat"))
        with self._lock:
            existing = self.store.load_session(bundle.manifest.project_id)
            validation = _eng().validate_handoff_bundle(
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
        tech_profile = _eng().propose_tech_profile(
            bundle,
            engine_plugin_id=engine_plugin_id,
            selection_source=("handoff_preferred" if engine_plugin_id else None),
        )
        # 正式 P0 运行时联调任务始终进入 L2 图/E1 计划：L2-1 要求 L2 与 L3
        # 在两种 integration_owner 下都持有同形的 INTEG-RUNTIME 任务；
        # integration_owner 只决定合流/E8 归属，不决定该任务是否存在。
        # （L3 侧 execution owner 用 runtime_task，legacy 用 build_task，ID/写域/
        # 依赖一致；见 se_contracts.integ_runtime_contract 与 tests/test_l2_runtime_integration。）
        graph = _eng().build_task_graph(bundle, engine_plugin_id=tech_profile.engine_plugin_id)
        _eng().apply_estimates(graph.tasks, self.config)
        arch_result = self._plan_and_compile_architecture(
            bundle, graph, engine_plugin_id=tech_profile.engine_plugin_id
        )
        if arch_result is not None:
            _eng().apply_estimates(graph.tasks, self.config)
        cpm = _eng().compute_cpm(graph.tasks, bundle.manifest.lead_pillars)
        se_contract, contract_warns = _eng().build_state_events_contract(bundle)
        asset_contract = _eng().build_asset_schemas_contract()
        budget_cfg = self.config.get("budget", {})

        resolved_name = _eng().resolve_project_display_name(
            bundle.manifest.project_id,
            manifest=bundle.manifest,
            handoff_dir=Path(bundle.source_dir),
            master_gdd_markdown=bundle.master_gdd_markdown,
            base_dir=self.base_dir,
        )
        session = SessionState(
            project_id=bundle.manifest.project_id,
            project_name=resolved_name,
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
            canon_hashes={e.canon_id: _eng().stable_json_sha256(e.model_dump()) for e in bundle.canon_registry.entries},
            adr_hashes={a.adr_id: _eng().stable_json_sha256(a.model_dump()) for a in bundle.adr_records},
            warnings=[*warnings, *contract_warns],
        )

        self.workspace_mgr.ensure_project_workspace(session)
        session.project_state = _eng().transition_project_state(session.project_state, ProjectState.AWAITING_TECH_CONFIRM)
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
        resolved_name = _eng().resolve_project_display_name(
            bundle.manifest.project_id,
            manifest=bundle.manifest,
            handoff_dir=Path(bundle.source_dir),
            master_gdd_markdown=bundle.master_gdd_markdown,
            base_dir=self.base_dir,
        )
        if resolved_name and (not session.project_name or session.project_name == session.project_id):
            session.project_name = resolved_name
        # 契约注册表口径修正后旧会话仍存旧派生 ID（如 IN_IN_PRESS_2）：
        # 恢复时按当前口径重建，显式 ID 原样登记，场景/生产者口径对齐。
        rebuilt, _warns = _eng().build_state_events_contract(bundle, session.state_events)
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
            _eng().check_delta_workspace(self.workspace_mgr, session)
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

        report, _ = _eng().reconcile_delta_upgrade(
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
        upgraded_name = _eng().resolve_project_display_name(
            new_bundle.manifest.project_id,
            manifest=new_bundle.manifest,
            handoff_dir=Path(new_bundle.source_dir),
            master_gdd_markdown=new_bundle.master_gdd_markdown,
            base_dir=self.base_dir,
        )
        if upgraded_name and (not session.project_name or upgraded_name != session.project_id):
            session.project_name = upgraded_name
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
