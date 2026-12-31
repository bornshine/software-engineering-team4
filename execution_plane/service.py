"""Persist the local execution pilot beside the orchestrator project session."""

from __future__ import annotations

import base64
import copy
import hashlib
import inspect
import json
import logging
import os
import re
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Optional, Tuple
from uuid import UUID, uuid4

from se_contracts.budget import BudgetGuard
from se_contracts.context import (
    BOOTSTRAP_SKELETON_REVIEW_NOTE,
    BOOTSTRAP_SKELETON_REVIEW_SCOPE,
    pack_task_context,
    scenario_prompt_section,
    skeleton_review_context,
    sys_contract_for_checks,
    godot_tech_criteria,
)
from se_contracts.integration import (
    EVENT_QA_FINAL_COMPLETED,
    EVENT_TOTAL_ACCEPTED,
    EVENT_TOTAL_COMPLETION_DECLARED,
    EVENT_TOTAL_MERGE_REJECTED,
    EVENT_TOTAL_MERGE_VERIFIED,
    EVENT_TOTAL_PACKAGE_MERGED,
    EVENT_TOTAL_PACKAGE_SUBMITTED,
    EVENT_TOTAL_REJECTED,
    INTEGRATION_OWNER_EXECUTION,
    INTEGRATION_OWNER_ORCHESTRATOR,
    INTEGRATION_OWNERS,
    MACHINE_FAILURE_CODES,
    TOTAL_EVENT_SOURCE,
    TOTAL_INTEGRATION_EVENTS,
    IntegrationSnapshot,
)
from se_contracts.hashing import (
    canonical_content_bytes,
    delivery_index_matches,
    delivery_index_sha256,
    canonical_file_bytes,
    compute_file_sha256,
    stable_json_sha256,
)
from se_contracts.level1 import run_level1_checks
from se_contracts.protocol import (
    IntegrationError,
    externalize_package_artifacts,
    sign_event_envelope,
)
from se_contracts.scenario_runner import author_scenarios_for_sys, load_scenarios_from_dir, stage_authoritative_replay_harness
from se_contracts.schemas import (
    ArtifactFile,
    ArtifactManifest,
    OrchestratorError,
    ProjectState,
    TaskKind,
    TaskStatus,
)
from se_contracts.state_owner import utc_now_iso
from se_contracts.write_scope import intersect_write_scopes, is_path_allowed

from .ai import (
    MAX_CALL_TIMEOUT,
    NOTE_MAX_CHARS,
    Calls,
    ExecutionAiRunner,
    RepairPatchRejected,
    Roster,
    apply_repair_patch,
    materialize,
    prioritize_failure_text,
    validated_roster,
)
from .artifacts import (
    REVIEW_FILE_TEXT_LIMIT,
    REVIEW_TOTAL_TEXT_BUDGET,
    artifact_bytes,
    artifact_file,
    artifact_preview,
    is_text_path,
    review_text_excerpts,
)
from .capacity import DEFAULT_LIMITS, capacity_reasons, capacity_signature, capacity_snapshot
from .config import DISCIPLINES
from .integ_runtime import (
    collect_reference as _collect_integ_reference,
    enrich_context as _enrich_integ_context,
    existing_system_declaration_texts as _integ_existing_declaration_texts,
    existing_system_declarations as _integ_existing_declarations,
    integ_params as _integ_params,
    is_integ_task,
    plan_extension_added_groups,
    produce_rules_for as _integ_produce_rules,
    review_note_for as _integ_review_note,
    scope_override_for as _integ_scope_override,
    static_violations as _integ_static_violations,
    system_declarations_for as _integ_system_declarations,
    write_scope_for as _integ_write_scope,
)
from .mock_producer import MockWorker, mock_output_paths
from .repair import (
    REPAIR_INSTRUCTIONS,
    calls_count,
    localize_repair_scope,
    normalize_repair_policy,
    repair_budget_stop,
    repair_escalation,
    repair_failure_check,
    repair_pass_check,
    repair_round_cost,
    STOP_REASON_TEXT,
)
from .plan import build_execution_plan, group_blockers
from se_contracts.release_plan import (
    adopt_published_plan_graph, approved_scenario_files, is_xintegr_task, l3_task_edges,
    require_frozen_context,
    stage_approved_scenarios,
)
from .remote import ROUTES
from .revision import artifact_input, edit_overlay, fingerprint_items, source_input
from .schedule_pressure import (
    build_schedule_pressure,
    schedule_pressure_signature,
    validate_available_hours,
)
from .rework import (
    CONFIDENCE_THRESHOLD,
    CONVERGENCE_FINGERPRINT_THRESHOLD,
    NO_VERDICT_MAX_MACHINE_RETRIES,
    VERDICT_NO_VERDICT,
    VERDICT_PASS,
    VERDICT_REJECT,
    classify_machine_failure,
    convergence_gate,
    failure_fingerprint,
    REWORK_SCOPES,
    TOTAL_MERGE_SCOPE,
    WARNING_LEVELS,
    active_freezes,
    downstream,
    evidence_catalog,
    impacted,
    normalize_scope,
    release_rework,
)


from ._service_prompts import (
    ART_PRODUCTION_PROMPT,
    BOOTSTRAP_REVIEW_INSTRUCTIONS,
    BOOTSTRAP_TECH_PRODUCE_RULES,
    GODOT_SYS_PRODUCE_RULES,
    GODOT_SYS_REVIEW_RULES,
    GODOT_SYS_RULES,
    GODOT_TECH_PRODUCE_RULES,
    INTERFACE_VERSION,
    REVIEW_INSTRUCTIONS,
    SCHEDULE_PRESSURE_FORCE_DEDUP_SECONDS,
    SCHEDULE_PRESSURE_THROTTLE_SECONDS,
    SYS_DECLARATIVE_REVIEW_BOUNDARY,
    SYS_PRODUCE_RULES,
    SYS_REVIEW_RULES,
    _TECH_COMMON_RULES,
    _add_godot_metadata,
    _audio_prompt,
    _normalize_sys_artifact,
    _normalize_sys_bytes,
    _normalize_sys_inputs,
    _sys_input_ids,
    _sys_input_prompt,
    contract_acceptance_prompt,
)
from ._service_helpers import (
    CLAIM_SECONDS,
    L1_FAILURE_FEEDBACK_MAX_CHARS,
    MUTABLE_PROJECT_STATES,
    TOTAL_ACTIONS,
    TOTAL_RAISED_CONFLICT_CODES,
    _E8_TASK_PREFIX_RE,
    _check_audit_summary,
    _check_failure_reason,
    _extract_e8_failure_feedback,
    _feedback_list,
    _feedback_text,
    _inject_e8_failure_feedback,
    _repair_input_file,
    _roster_is_live,
    _roster_mode,
    _stage_sys_scenarios,
    _sys_qa_findings,
    blockers,
    dispatch_blocker,
    group_disciplines,
    human_review,
    integration_baseline,
    logger,
    progress,
    require,
    run_level1_checks_guarded,
    stage_l1_replay_harness,
)
from ._service_state import _ServiceStateMixin
from ._service_remote import _ServiceRemoteMixin
from ._service_total import _ServiceTotalMixin
from ._service_dispatch import _ServiceDispatchMixin
from ._service_review import _ServiceReviewMixin
from ._service_produce import _INTERNAL_RUNTIME_ERROR_TYPES, _ServiceProduceMixin


class ExecutionService(
    _ServiceStateMixin,
    _ServiceRemoteMixin,
    _ServiceTotalMixin,
    _ServiceDispatchMixin,
    _ServiceReviewMixin,
    _ServiceProduceMixin,
):
    def __init__(self, state_root: Path, workspace_mgr=None, *, templates=None, freeze_hours=72, capacity=None, remote=None,
                 e8_check_config=None, force_mock=False, e8_adapter=None, guard=None,
                 review_excerpt_limit=None, review_total_budget=None,
                 total_merger=None, integration_owner=INTEGRATION_OWNER_EXECUTION,
                 total_merge_require_human_approval=False,
                 delegation_target_branch=None, schedule_available_hours=None,
                 repair_policy=None, autorun_max_item_retries=3):
        state_root.mkdir(parents=True, exist_ok=True)
        self.state_root = Path(state_root)
        self.database = state_root / "execution.sqlite3"
        self.workspace_mgr = workspace_mgr
        # Deprecated: the same-process E8 adapter was never
        # injected in production; receive/activate now run the total merger
        # when integration_owner="execution".  The parameter is retained so
        # external construction points do not break, and the legacy path is
        # still used verbatim when integration_owner="orchestrator".
        self.e8_adapter = e8_adapter
        if integration_owner not in INTEGRATION_OWNERS:
            raise ValueError(f"integration_owner must be one of {sorted(INTEGRATION_OWNERS)}")
        self.integration_owner = integration_owner
        self.total_merge_require_human_approval = bool(total_merge_require_human_approval)
        # Delegated delivery requires an explicit supported target branch.
        # Standalone deployments can also set SE_DELEGATION_TARGET_BRANCH.
        self.delegation_target_branch = (
            str(delegation_target_branch).strip()
            if delegation_target_branch
            else (os.environ.get("SE_DELEGATION_TARGET_BRANCH") or "").strip() or None
        )
        self._total_merger = total_merger
        self._total_merger_unavailable = False
        self._total_merger_lock = threading.RLock()
        # 第 7 项：total 命令在外部调用（合流/QA）前事务登记。并发同
        # command_id 等待登记方完成并复用其结果；登记方靠心跳续期，
        # 心跳停滞超过 stale 秒视为进程已死，等待方才可接管重跑。
        self.command_wait_seconds = 3600.0
        self.command_stale_seconds = 180.0
        # Rework invalidations for the total merger (fix412 item 6), queued
        # while a service transaction holds the DB write lock and flushed
        # after commit (the merger store shares the same SQLite file).
        self._pending_rework_invalidations: list = []
        self._pending_rework_lock = threading.Lock()
        self._total_event_local = threading.local()
        self.guard = guard or (workspace_mgr.store.guard if workspace_mgr is not None else BudgetGuard())
        self.ai_runner = ExecutionAiRunner(self.guard)
        # 并发 autorun worker 共享同一 service/session：连接初始化（PRAGMA/DDL）与预算读写需串行化。
        self._connect_lock = threading.RLock()
        self._budget_lock = threading.RLock()
        self.remote = remote
        # Remote dual-process mode is NO LONGER forced to mock: L3 can run its live AI Roster independently!
        self.force_mock = bool(force_mock)
        self.e8_check_config = e8_check_config
        self.templates = templates or {}
        self.template_projects = {project for project, _ in self.templates}
        self.freeze_seconds = freeze_hours * 3600
        self.review_excerpt_limit = self._positive_int(
            review_excerpt_limit, REVIEW_FILE_TEXT_LIMIT, "review_excerpt_limit"
        )
        self.review_total_budget = self._positive_int(
            review_total_budget, REVIEW_TOTAL_TEXT_BUDGET, "review_total_budget"
        )
        # R-03 受限修复回合：策略（运行时配置 execution_repair）缺省开启，显式 enabled=false 可关；
        # 非法配置在构造期 fail fast，避免带着拼错的策略静默禁用修复。
        self.repair_policy = normalize_repair_policy(repair_policy)
        self.autorun_max_item_retries = max(0, int(autorun_max_item_retries))
        # E12 调度压力：可用工时配置。优先级 显式参数 > 环境变量
        # SE_SCHEDULE_AVAILABLE_HOURS > 未配置（None）。未配置时状态报告
        # 只发旧字段（capacity/paused/active_freezes），不带压力字段，
        # 自动触发也不发；配置了非法值则构造期直接报错（fail fast，
        # 与 capacity 校验同口径），避免带着错误工时去驱动 L2 减重。
        if schedule_available_hours is None:
            raw_available = (os.environ.get("SE_SCHEDULE_AVAILABLE_HOURS") or "").strip()
            if raw_available:
                try:
                    schedule_available_hours = float(raw_available)
                except ValueError as exc:
                    raise ValueError(
                        f"SE_SCHEDULE_AVAILABLE_HOURS 必须是 > 0 的数值，收到 {raw_available!r}"
                    ) from exc
        self.schedule_available_hours = (
            None if schedule_available_hours is None
            else validate_available_hours(schedule_available_hours)
        )
        # 压力报告节流状态：内存为进程内权威副本，plan["schedule_pressure_report"]
        # 为落盘副本（重启后恢复）；两者取 sent_at 较新者。键 (project_id, spec_version)。
        self._schedule_pressure_sent = {}
        self._schedule_pressure_lock = threading.Lock()
        self.capacity_limits = {**DEFAULT_LIMITS, **(capacity or {})}
        for name, limit in self.capacity_limits.items():
            if name not in {*DEFAULT_LIMITS, *DISCIPLINES.values(), "pending_review"}:
                raise ValueError(f"Unsupported execution_capacity option: {name}")
            if limit is None and name == "pending_review":
                continue
            if type(limit) is not int or limit < 1:
                raise ValueError(f"execution_capacity.{name} must be a positive integer")

    @staticmethod
    def _positive_int(value, default, name):
        if value is None:
            return int(default)
        try:
            parsed = int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{name} must be a positive integer") from exc
        if parsed < 1:
            raise ValueError(f"{name} must be a positive integer")
        return parsed

    def _connect(self):
        with self._connect_lock:
            return self._connect_unlocked()

    def _connect_unlocked(self):
        # v6.7 hardening: autorun workers submit concurrently and each submit is a
        # two-phase command (prepare transaction -> live AI outside the lock ->
        # commit transaction). The in-process lock-order inversion that used to
        # make a worker wait out the busy timeout is fixed in record_usage (which
        # now takes the SQLite write lock before _budget_lock, the same order as
        # _capacity). Keep a 30s busy timeout as a defensive bound for external
        # SQLite contenders/checkpoint activity; it cannot change state semantics.
        db = sqlite3.connect(self.database, timeout=30.0)
        db.execute("PRAGMA busy_timeout=30000")
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript("""
            CREATE TABLE IF NOT EXISTS execution_groups (
                project_id TEXT, spec_version TEXT, state TEXT NOT NULL,
                PRIMARY KEY (project_id, spec_version)
            );
            CREATE TABLE IF NOT EXISTS execution_plans (
                project_id TEXT, spec_version TEXT, state TEXT NOT NULL,
                PRIMARY KEY (project_id, spec_version)
            );
            CREATE TABLE IF NOT EXISTS execution_events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id TEXT, spec_version TEXT, event TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS execution_event_lookup
                ON execution_events(project_id, spec_version, seq);
            CREATE TABLE IF NOT EXISTS execution_commands (
                project_id TEXT, spec_version TEXT, command_id TEXT, fingerprint TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'completed', result TEXT,
                owner TEXT, updated_at REAL,
                PRIMARY KEY (project_id, spec_version, command_id)
            );
            CREATE TABLE IF NOT EXISTS execution_usage (
                project_id TEXT, spec_version TEXT, authorization_id TEXT NOT NULL DEFAULT '',
                calls_used INTEGER NOT NULL DEFAULT 0, cost_used REAL NOT NULL DEFAULT 0,
                calls_cap INTEGER, cost_cap REAL, updated_at REAL,
                PRIMARY KEY (project_id, spec_version, authorization_id)
            );
            CREATE TABLE IF NOT EXISTS execution_ai_settings (
                project_id TEXT PRIMARY KEY, revision INTEGER NOT NULL, roster TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS execution_ai_audit (
                project_id TEXT, revision INTEGER, changed_at TEXT NOT NULL, roster TEXT NOT NULL,
                PRIMARY KEY (project_id, revision)
            );
        """)
        # 旧库 execution_commands 只有指纹列：补命令登记状态列（旧行
        # 默认 completed，与原「已执行」语义一致）。
        for ddl in (
            "ALTER TABLE execution_commands ADD COLUMN status TEXT NOT NULL DEFAULT 'completed'",
            "ALTER TABLE execution_commands ADD COLUMN result TEXT",
            "ALTER TABLE execution_commands ADD COLUMN owner TEXT",
            "ALTER TABLE execution_commands ADD COLUMN updated_at REAL",
            "ALTER TABLE execution_usage ADD COLUMN non_billable_calls INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE execution_usage ADD COLUMN failure_counts TEXT NOT NULL DEFAULT '{}'",
            "ALTER TABLE execution_ai_audit ADD COLUMN change_meta TEXT NOT NULL DEFAULT '{}'",
        ):
            try:
                db.execute(ddl)
            except sqlite3.OperationalError:
                pass
        if self.remote:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS execution_remote_inbox (
                    project_id TEXT, spec_version TEXT, event_id TEXT, digest TEXT NOT NULL,
                    PRIMARY KEY (project_id, spec_version, event_id)
                );
                CREATE TABLE IF NOT EXISTS execution_remote_outbox (
                    seq INTEGER PRIMARY KEY, project_id TEXT, spec_version TEXT, event TEXT NOT NULL,
                    attachment TEXT NOT NULL, acknowledged INTEGER NOT NULL DEFAULT 0,
                    rejected INTEGER NOT NULL DEFAULT 0, reject_reason TEXT
                );
                CREATE TABLE IF NOT EXISTS execution_remote_binding (
                    slot INTEGER PRIMARY KEY CHECK(slot=1), binding TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS execution_dead_letters (
                    project_id TEXT, spec_version TEXT, file TEXT, fingerprint TEXT,
                    reason TEXT, failed_at TEXT, attempts INTEGER,
                    PRIMARY KEY (project_id, spec_version, file)
                );
                CREATE TABLE IF NOT EXISTS execution_remote_sync (
                    project_id TEXT, spec_version TEXT, synced_at TEXT NOT NULL,
                    received INTEGER NOT NULL, duplicates INTEGER NOT NULL,
                    confirmed INTEGER NOT NULL, pending INTEGER NOT NULL,
                    errors TEXT NOT NULL,
                    PRIMARY KEY (project_id, spec_version)
                );
            """)
            # 兼容已存在的 SQLite outbox（旧库没有 rejected/reject_reason 列）。
            for ddl in (
                "ALTER TABLE execution_remote_outbox ADD COLUMN rejected INTEGER NOT NULL DEFAULT 0",
                "ALTER TABLE execution_remote_outbox ADD COLUMN reject_reason TEXT",
            ):
                try:
                    db.execute(ddl)
                except sqlite3.OperationalError:
                    pass
            bound = db.execute("SELECT binding FROM execution_remote_binding WHERE slot=1").fetchone()
            if bound is not None:
                stored = bound
            else:
                if (db.execute("SELECT 1 FROM execution_plans LIMIT 1").fetchone()
                        or db.execute("SELECT 1 FROM execution_groups LIMIT 1").fetchone()):
                    # The HTTP bridge is an additive transport for an existing local
                    # execution project; the fixed spool pilot still requires a
                    # dedicated state directory because its binding is immutable.
                    if not getattr(self.remote, "http_bridge", False):
                        db.close()
                        raise ValueError("Use a fresh execution state directory for the remote pilot")
                with db:
                    db.execute("INSERT OR IGNORE INTO execution_remote_binding VALUES (1,?)", (json.dumps(self.remote.binding()),))
                stored = db.execute("SELECT binding FROM execution_remote_binding WHERE slot=1").fetchone()
            if json.loads(stored[0]) != self.remote.binding():
                db.close()
                raise ValueError("execution_remote requires a separate state directory per role and project/spec")
        elif db.execute("SELECT 1 FROM sqlite_master WHERE name='execution_remote_binding'").fetchone():
            db.close()
            raise ValueError("A remote execution state directory cannot switch to same-process mode")
        return db

    @staticmethod
    def _roster(db, project_id):
        row = db.execute("SELECT revision, roster FROM execution_ai_settings WHERE project_id=?", (project_id,)).fetchone()
        return (row[0], Roster.model_validate_json(row[1])) if row else (0, Roster.defaults())

    @staticmethod
    def _claim_live(item, now):
        claim = item.get("claim")
        return isinstance(claim, dict) and float(claim.get("expires_at") or 0) > now

    @classmethod
    def _item_inflight(cls, item, now):
        """统一在途判据：EXECUTING 仅在租约仍有效时算在途，过期残留自动释放。"""
        if item.get("state") == "EXECUTING":
            return cls._claim_live(item, now)
        return cls._claim_live(item, now)

    def _inflight_tasks_for_project(self, db, project_id: str) -> list[dict]:
        """L3-10: 检测该项目当前是否有执行中（EXECUTING / 有效租约 / 进行中 AI 调用）的子项。

        与 _can_claim 统一过期判据：EXECUTING 但 claim 过期的崩溃残留不再永久锁 roster，
        自动释放回 QUEUED 并写审计；同一问题自动恢复超过 2 次则挂起升级人工。
        """
        active: list[dict] = []
        now = time.time()
        rows = db.execute(
            "SELECT spec_version, state FROM execution_plans WHERE project_id=?",
            (project_id,),
        ).fetchall()
        for spec_version, raw in rows:
            try:
                plan = json.loads(raw)
            except Exception:
                continue
            dirty = False
            audit = plan.setdefault("roster_recovery_audit", [])
            attempts = plan.setdefault("roster_recovery_attempts", {})
            escalations = plan.setdefault("roster_recovery_escalations", {})
            for gid, group in (plan.get("dispatched") or {}).items():
                for tid, item in (group.get("items") or {}).items():
                    stale_exec = (item.get("state") == "EXECUTING"
                                  and not self._claim_live(item, now))
                    if stale_exec:
                        key = f"{gid}:{tid}:stale_executing"
                        if key in escalations:
                            active.append({
                                "spec_version": spec_version, "group_id": gid,
                                "task_id": tid, "state": "EXECUTING_ESCALATED",
                                "reason": "roster_recovery_limit_exceeded",
                            })
                            continue
                        count = int(attempts.get(key, 0))
                        if count >= 2:
                            escalations[key] = {
                                "group_id": gid, "task_id": tid, "attempts": count,
                                "reason": "roster_recovery_limit_exceeded",
                                "human_required": True, "at": utc_now_iso(),
                            }
                            audit.append({"actor": "system_auto_recovery",
                                          "action": "escalate_human",
                                          "reason": "stale_executing_over_limit",
                                          "group_id": gid, "task_id": tid,
                                          "at": utc_now_iso()})
                            dirty = True
                            active.append({
                                "spec_version": spec_version, "group_id": gid,
                                "task_id": tid, "state": "EXECUTING_ESCALATED",
                                "reason": "roster_recovery_limit_exceeded",
                            })
                            continue
                        before = {"state": item.get("state"), "claim": item.get("claim")}
                        item["state"] = "QUEUED"
                        item["claim"] = None
                        item["state_revision"] = int(item.get("state_revision") or 0) + 1
                        attempts[key] = count + 1
                        audit.append({
                            "actor": "system_auto_recovery",
                            "action": "release_stale_executing",
                            "reason": "claim_expired_executing_residue",
                            "group_id": gid, "task_id": tid,
                            "attempt": count + 1, "before": before,
                            "after": {"state": "QUEUED", "claim": None},
                            "at": utc_now_iso(),
                        })
                        dirty = True
                        continue
                    if self._item_inflight(item, now):
                        active.append({
                            "spec_version": spec_version,
                            "group_id": gid,
                            "task_id": tid,
                            "state": item.get("state"),
                        })
            if dirty:
                db.execute(
                    "UPDATE execution_plans SET state=? WHERE project_id=? AND spec_version=?",
                    (json.dumps(plan, ensure_ascii=False), project_id, spec_version),
                )
        with self.ai_runner._lock:
            for inflight_key in self.ai_runner._inflight:
                if inflight_key[0] == project_id:
                    entry = {
                        "spec_version": None,
                        "group_id": inflight_key[2],
                        "task_id": inflight_key[3],
                        "state": f"INFLIGHT:{inflight_key[1]}",
                    }
                    if not any(
                        a["group_id"] == entry["group_id"] and a["task_id"] == entry["task_id"]
                        for a in active
                    ):
                        active.append(entry)
        return active

    def ai_settings(self, session, body=None):
        with closing(self._connect()) as db, db:
            if body is not None:
                db.execute("BEGIN IMMEDIATE")
            revision, roster = self._roster(db, session.project_id)
            active_tasks = self._inflight_tasks_for_project(db, session.project_id)
            if body is not None:
                require(type(body.get("revision")) is int and body["revision"] == revision,
                        "执行 AI 配置已变化，请重新载入。")
                forced = bool(body.get("force", False))
                change_reason = str(body.get("reason") or "").strip()
                change_actor = str(body.get("actor") or "human_director").strip() or "human_director"
                if active_tasks and not forced:
                    raise OrchestratorError(
                        "ERR_EXEC_CONFLICT",
                        "存在执行中的任务子项，运行中默认锁定 AI 模型配置；如需强行变更请显式传入 force=true 与变更原因。",
                        {
                            "reason": "roster_locked_inflight",
                            "revision": revision,
                            "active_tasks": active_tasks,
                        },
                    )
                if active_tasks and forced and not change_reason:
                    raise OrchestratorError(
                        "ERR_EXEC_CONFLICT",
                        "运行中强制变更 AI 模型配置必须填写非空变更原因（reason）。",
                        {
                            "reason": "roster_force_reason_required",
                            "revision": revision,
                            "active_tasks": active_tasks,
                        },
                    )
                replacement = validated_roster(body.get("roster"))
                replacement.keep_existing_keys(roster)
                roster = replacement
                revision += 1
                encoded = roster.model_dump_json()
                change_meta = {
                    "actor": change_actor[:128],
                    "reason": change_reason[:500],
                    "forced_during_inflight": bool(active_tasks and forced),
                    "active_tasks": active_tasks if active_tasks else [],
                }
                db.execute("INSERT OR REPLACE INTO execution_ai_settings VALUES (?,?,?)",
                           (session.project_id, revision, encoded))
                db.execute(
                    "INSERT INTO execution_ai_audit(project_id, revision, changed_at, roster, change_meta) VALUES (?,?,?,?,?)",
                    (session.project_id, revision, utc_now_iso(),
                     json.dumps(roster.public_settings(), ensure_ascii=False),
                     json.dumps(change_meta, ensure_ascii=False)),
                )
            effective_mode = "mock" if self.force_mock else _roster_mode(roster)
            return {"revision": revision, "roster": roster.public_settings(),
                    "saved_keys": [role for role, agent in roster.models().items() if agent.api_key],
                    "force_mock": self.force_mock, "effective_mode": effective_mode,
                    "roster_locked": bool(active_tasks), "active_tasks": active_tasks}

    def command(self, session, bundle, action, body, *, prepare_e8=False, checked_e8=None,
                prepare_ai=False, checked_ai=None):
        # Flush queued rework invalidations before (so accept_total sees the
        # bumped generation) and after (rework decided by this command).
        self._flush_total_rework_invalidations()
        try:
            return self._command_impl(
                session, bundle, action, body, prepare_e8=prepare_e8,
                checked_e8=checked_e8, prepare_ai=prepare_ai, checked_ai=checked_ai)
        finally:
            self._flush_total_rework_invalidations()

    def _command_impl(self, session, bundle, action, body, *, prepare_e8=False, checked_e8=None,
                      prepare_ai=False, checked_ai=None):
        key = (session.project_id, session.spec_version)
        role = self.remote_role(session)
        if role:
            # Orchestrator permission table is unchanged (entry undecided).
            # Execution role gains local total-merge operations only while
            # integration_owner="execution"; total actions are human /
            # execution-side operations, never orchestrator-role operations.
            if role == "orchestrator":
                allowed = {"dispatch", "receive", "activate"}
            else:
                allowed = {"claim", "submit", "approve", "reject", "revoke", "candidate", "deliver",
                           "criteria_change_request"}
                if self.integration_owner == INTEGRATION_OWNER_EXECUTION:
                    allowed |= {"receive", "activate", *TOTAL_ACTIONS,
                                "rejectpackage", "rejectmilestone", "resolve", "rebind_baseline",
                                "retryround", "abandongroup",
                                "reset_autorun_retries", "restore_version"}
            require(action in allowed, "此操作不属于当前 E1/E8 试点角色。")
        command_id = body.get("command_id")
        require(isinstance(command_id, str) and 0 < len(command_id) <= 128, "需要有效的 command_id。")
        require(body.get("spec_version") == key[1], "规格版本已变化，请刷新后再操作。")
        signature = stable_json_sha256({"action": action, "body": body})
        if action in TOTAL_ACTIONS or (
                self.integration_owner == INTEGRATION_OWNER_EXECUTION
                and action in {"deliver", "receive", "activate"}):
            return self._total_command(session, bundle, action, body, key, role,
                                       command_id, signature)
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute(
                "SELECT fingerprint FROM execution_commands WHERE project_id=? AND spec_version=? AND command_id=?",
                (*key, command_id),
            ).fetchone()
            if previous:
                require(previous[0] == signature, "此命令编号已用于另一操作。")
                return {**self._snapshot(db, key, session, bundle), "replayed": True}

            roster = self._roster(db, key[0])[1] if prepare_ai and not self.force_mock else None
            live = roster is not None and _roster_is_live(roster)

            plan = self._load(db, key)
            before_capacity = self._capacity(db, session, plan)
            draft = self._draft(session, bundle, plan)
            require(not plan or plan["graph_sha256"] == draft["graph_sha256"],
                    "任务图已变化，拒绝修改已发布计划。")
            if plan:
                plan.setdefault("task_edges", draft["task_edges"])
                plan.setdefault("overlays", draft["overlays"])
                if not plan.get("template") and draft.get("template"):
                    plan.update(groups=draft["groups"], template=draft["template"], max_items=draft["max_items"])
            if action == "replan":
                require(plan and session.project_state in (ProjectState.RUNNING, ProjectState.PAUSED),
                        "请先派发至少一个执行组，运行期才可重排。")
                plan = self._replan(db, key, session, bundle, plan, draft, body)
                self._save(db, key, plan)
                db.execute("INSERT INTO execution_commands(project_id,spec_version,command_id,fingerprint) VALUES (?,?,?,?)", (*key, command_id, signature))
                return {**self._snapshot(db, key, session, bundle), "replayed": False}
            if action == "dispatch":
                if plan and not plan.get("revoked") and plan.get("paused_by_cancel_inflight"):
                    plan["paused_by_orchestrator"] = False
                    plan.pop("pause_reason", None)
                    plan.pop("paused_by_cancel_inflight", None)
                self._require_not_paused_or_revoked(plan, "派发/接单")
                entry_hint = draft["groups"].get(body.get("group_id")) if body.get("group_id") else None
                dispatched_now = (plan or {}).get("dispatched", {})
                allow_boot = (
                    (entry_hint is not None and entry_hint.get("group_kind") == "bootstrap")
                    or any(g.get("group_kind") == "bootstrap"
                           and (g["group_id"] not in dispatched_now
                                or self._redispatchable_group(dispatched_now.get(g["group_id"])))
                           for g in draft["groups"].values())
                )
                self._sync_bootstrap_tech(session, plan, bundle)
                require(dispatch_blocker(session, allow_bootstrap=allow_boot) is None, "请先通过 G1、完成 TECH-001 并恢复编排。")
                if plan is None:
                    require(bool(draft["groups"]), "没有授权的可执行组。")
                    self._require_unowned_tasks(session, draft["groups"].values())
                    plan = {**draft, "dispatched": {}}
                require(plan["revision_seq"] == body.get("plan_revision", plan["revision_seq"]), "执行计划版本已变化。")
                if checked_ai:
                    require((plan["revision_seq"], plan["graph_sha256"]) == checked_ai["plan_pin"], "执行计划已变化，请重新分派。")
                active = self._confirmed_active(session, plan)
                gid = checked_ai["group_id"] if checked_ai is not None else body.get("group_id")
                freezes = {gid for block in active_freezes(plan) for gid in block["affected_groups"]}
                if gid is None:
                    eligible = [entry for entry in plan["groups"].values()
                                if (entry["group_id"] not in plan["dispatched"]
                                    or self._redispatchable_group(plan["dispatched"].get(entry["group_id"])))
                                and entry["group_id"] not in freezes and not group_blockers(session, entry, active)]
                    if eligible:
                        unowned = [entry for entry in eligible if not self._ownership_blocker(session, [entry])]
                        if not unowned:
                            self._require_unowned_tasks(session, eligible)
                        gid = next((entry["group_id"] for entry in unowned
                                    if not capacity_reasons(before_capacity, group_disciplines(entry))), unowned[0]["group_id"])
                entry = plan["groups"].get(gid) if isinstance(gid, str) else None
                existing_group = plan["dispatched"].get(gid) if entry is not None else None
                require(entry is not None and (existing_group is None or self._redispatchable_group(existing_group)),
                        "执行组不存在、尚未就绪或已派发。")
                self._require_unowned_tasks(session, [entry])
                waiting = capacity_reasons(before_capacity, group_disciplines(entry))
                require(not waiting, "容量背压：" + "、".join(waiting))
                missing = group_blockers(session, entry, active)
                require(not missing, "执行组仍等待前置生效：" + "、".join(missing))
                require(gid not in freezes, "执行组处于冻结状态。")
                if live:
                    roster.ensure_ready()
                    eligible = [candidate for candidate in plan["groups"].values()
                                if (body.get("group_id") is None or candidate["group_id"] == gid)
                                and candidate["group_id"] not in freezes
                                and (candidate["group_id"] not in plan["dispatched"]
                                     or self._redispatchable_group(plan["dispatched"].get(candidate["group_id"])))
                                and not self._ownership_blocker(session, [candidate])
                                and not group_blockers(session, candidate, active)
                                and not capacity_reasons(before_capacity, group_disciplines(candidate))]
                    return {"prepared_ai": {"roster": roster, "groups": [
                        {**{field: candidate[field] for field in ("group_id", "depends_on", "checkpoint")},
                         "tasks": [{"task_id": tid, "title": session.tasks[tid].title,
                                    "discipline": DISCIPLINES[session.tasks[tid].kind]} for tid in candidate["task_ids"]]}
                        for candidate in eligible], "budget": before_capacity["budget"],
                        "plan_pin": (plan["revision_seq"], plan["graph_sha256"])}}
                group = self._dispatch(session, bundle, plan, entry, active)
                self._carry_delta(db, key, session, bundle, plan, group)
                if existing_group is not None:
                    self._apply_rework_carryover(
                        group, existing_group, body.get("rework_directive")
                    )
                # Local dispatch may carry the same v6 directives an E1
                # would (coordinator-constructed delegated runs); absent
                # directives leave the legacy path untouched.
                from .total_adapter import parse_e1_directives
                v6 = self._apply_v6_directives(
                    group, parse_e1_directives(body), session
                )
                plan["dispatched"][gid] = group
                before = []
                attachment = self._grant_fields(session, group, entry) if role else None
                metadata = {"dispatch_ai": checked_ai["decision"]} if checked_ai else {}
                group.update(metadata)
                dispatch_payload = {"manifest": group["manifest"], **metadata}
                if v6:
                    for field in ("architecture_directive", "quality_directives",
                                  "delivery_directive", "capabilities", "plan_version"):
                        if v6.get(field) is not None:
                            dispatch_payload[field] = v6[field]
                self._emit(db, key, group, "group_dispatched", dispatch_payload, "orchestrator", "orchestrator",
                           attachment=attachment)
            else:
                authorization = body.get("authorization_id")
                group = next((item for item in plan["dispatched"].values()
                              if item["manifest"]["authorization_id"] == authorization), None) if plan else None
                require(group is not None or plan is None, "执行组授权已变化，请刷新后重试。")
                require(group is not None, "请先派发执行组。")
                if action in {"claim", "submit"}:
                    self._require_not_paused_or_revoked(
                        plan, "领取" if action == "claim" else "提交")
                require(body.get("group_id", group["group_id"]) == group["group_id"], "执行组授权与目标不一致。")
                if role == "execution" and self.integration_owner != INTEGRATION_OWNER_EXECUTION:
                    require(not group["delivery"], "远程交付已锁定，试点不支持交付后的撤回或返工。")
                require(role == "execution" or session.project_state in MUTABLE_PROJECT_STATES, "当前编排状态不允许修改执行组。")
                require(not group.get("abandoned"), "执行组已放弃。")
                require(not group.get("rework_stop"), "该授权的返工已停止，等待编排层重新派发。")
                rebind = action == "rebind_baseline" or (action == "resolve" and "confirm_rebind" in body)
                if rebind:
                    if group.get("remote_context_sha256") or group.get("v2_remote_grant"):
                        require(role == "execution" and self.integration_owner == INTEGRATION_OWNER_EXECUTION,
                                "远程授权重绑需要在负责集成的执行端确认。")
                    require(not self._baseline_matches(session, group), "基线已匹配，无需重绑。")
                else:
                    require(self._baseline_matches(session, group),
                            "技术契约或基线已变化，请运营确认后重绑基线（待裁决时随 resolve 确认）。")
                active = self._confirmed_active(session, plan)
                missing = self._group_waiting(session, plan["groups"][group["group_id"]], active)
                require(not missing, "执行组仍等待前置生效：" + "、".join(missing))
                if role:
                    if not self._upstream_matches(group, active):
                        # Auto-renewal is only for undelivered work waiting on a
                        # predecessor receipt. Once a package was delivered/merged,
                        # upstream drift must remain a hard drift (rework/reissue),
                        # never a silent re-pin of the old package to a new upstream.
                        if not group.get("delivery"):
                            self._try_auto_renew_expired_authorization(
                                session, plan, group, active, db=db, key=key)
                    require(self._upstream_matches(group, active),
                            "上游生效回执已改变，远程授权已过期。")
                else:
                    self._pin_upstream(group, active)
                require(not any(group["group_id"] in block["affected_groups"] for block in active_freezes(plan)),
                        "执行组处于冻结状态。")
                before = progress(group)
                if action in {"claim", "submit", "approve", "candidate", "restore_version"}:
                    pending_task_id = body.get("task_id")
                    require(not (pending_task_id
                                 and self._criteria_change_pending(group, pending_task_id)),
                            "验收标准变更请求等待 L2 裁决。")
                    require(not group.get("release_rework_receipt"), "等待 L2 返工新授权。")
                if rebind:
                    self._rebind_baseline(db, key, session, group, action, body)
                if action == "rebind_baseline":
                    self._invalidate_candidate(db, key, group)
                    group["state_revision"] += 1
                elif action == "criteria_change_request":
                    require(role == "execution", "CCR 需要已连接编排层的正式执行通道。")
                    self._submit_criteria_change_request(db, key, plan, group, body)
                elif action in {"claim", "submit", "approve", "reject", "revoke"}:
                    if action == "claim":
                        tid = body.get("task_id")
                        item = group["items"].get(tid) if isinstance(tid, str) else None
                        if item:
                            waiting = capacity_reasons(before_capacity, (item["discipline"],))
                            require(not waiting, "容量背压：" + "、".join(waiting))
                    pending = self._item_action(db, key, plan, group, session, bundle, action, body,
                                                roster=roster if live else None, checked_ai=checked_ai)
                    if pending:
                        return {"prepared_ai": pending}
                elif action == "reset_autorun_retries":
                    self._reset_autorun_retries(db, key, group, body)
                elif action == "restore_version":
                    self._restore_version(db, key, plan, group, session, bundle, body)
                elif action in {"rejectpackage", "rejectmilestone", "resolve", "retryround", "abandongroup"}:
                    self._rework_action(db, key, plan, group, session, action, body)
                else:
                    prepared = self._group_action(db, key, plan, group, session, bundle, action, body,
                                                  prepare_e8=prepare_e8, checked_e8=checked_e8,
                                                  roster=roster if live and action == "candidate" else None,
                                                  checked_ai=checked_ai)
                    if prepared is not None:
                        return prepared

            after = progress(group)
            for row in after:
                if row not in before:
                    group["snapshot_seq"] += 1
                    self._emit(db, key, group, "part_completed", {**row, "snapshot_seq": group["snapshot_seq"]})
            updated_capacity = self._capacity(db, session, plan)
            self._report_capacity(db, key, plan, updated_capacity, group, session=session)
            self._save(db, key, plan)
            db.execute("INSERT INTO execution_commands(project_id,spec_version,command_id,fingerprint) VALUES (?,?,?,?)", (*key, command_id, signature))
            return {**self._snapshot(db, key, session, bundle), "replayed": False}

    def execute_command(self, session, bundle, action: str, body: dict, *, allow_live: bool = True, on_usage=None) -> dict:
        """Run an L3 command end-to-end (including lock-free live AI Roster calls)."""
        if action == "rebind_baseline" or (action == "resolve" and "confirm_rebind" in body):
            require(allow_live, "仅允许本机同源运营操作重绑基线。")
        if action in {"dead_letters", "replay_dead_letter"}:
            require(allow_live, "仅允许本机操作死信。")
            if action == "dead_letters":
                return {"dead_letters": self.dead_letters(session)}
            require(isinstance(body.get("file"), str), "缺少死信文件名。")
            return self.sync_remote(session, bundle, replay_file=body["file"])
        if action == "sync":
            return self.sync_remote(session, bundle)
        if action in {"receive", "run_qa_final"} and not allow_live and not self.force_mock:
            # A live total_qa slot spends real API budget during merge/QA;
            # same local-operator gate as other live AI operations.
            with closing(self._connect()) as db:
                roster = self._roster(db, session.project_id)[1]
            if roster.total_qa.adapter != "mock" and roster.mode != "mock":
                raise OrchestratorError("ERR_EXEC_AI_LOCAL", "真实总合流 QA 操作仅供本机同源工作台使用。")
        result = self.command(
            session,
            bundle,
            action,
            body,
            prepare_ai=action in {"dispatch", "submit", "candidate"},
        )
        prepared = result.get("prepared_ai")
        if not prepared:
            return result
        if not allow_live:
            raise OrchestratorError("ERR_EXEC_AI_LOCAL", "真实执行 AI 操作仅供本机同源工作台使用。")
        with self._budget_lock:
            budget = session.budget.model_copy(
                update={name: prepared["budget"][name] for name in type(session.budget).model_fields}
            )
        key = self.ai_runner.reserve_inflight(session.project_id, action, prepared, budget)
        calls = Calls(self.guard)
        if action == "submit":
            # 长模型调用期间续租 claim：否则 45-90s 的调用 + 验收调用一旦超过
            # CLAIM_SECONDS，submit 复核时会把「自身超时」误判成「被他人抢占」。
            calls.heartbeat = lambda: self._renew_claim(session, body)
        try:
            try:
                checked = self.ai_runner.run_prepared(self._produce, session, bundle, action, prepared, calls)
            except Exception as exc:
                self._record_ai_failure(session, bundle, action, body, calls, exc)
                if (
                    not isinstance(exc, OrchestratorError)
                    and isinstance(exc, _INTERNAL_RUNTIME_ERROR_TYPES)
                ):
                    safe_detail = self.guard.redact_text(str(exc))[:300]
                    raise OrchestratorError(
                        "ERR_INTERNAL_RUNTIME",
                        f"执行层内部运行时异常（{type(exc).__name__}）：{safe_detail}。"
                        "已挂起当前子项待人工处理；该错误属于代码缺陷，未打回生产者。",
                        {
                            "reason": "internal_runtime_error",
                            "error_type": type(exc).__name__,
                            "retryable": False,
                            "error_class": "internal",
                        },
                    ) from exc
                raise
            return self.command(session, bundle, action, body, checked_ai=checked)
        finally:
            self.ai_runner.release_inflight(key)
            billable = getattr(calls, "billable_calls", calls.count)
            non_billable = int(getattr(calls, "non_billable_count", 0) or 0)
            failure_counts = dict(getattr(calls, "failed_attempts_by_reason", None) or {})
            if billable or calls.cost or non_billable:
                if on_usage is not None:
                    on_usage(billable, calls.cost)
                    if non_billable or failure_counts:
                        self.record_usage(
                            session, calls=0, cost=0.0,
                            authorization_id=body.get("authorization_id"),
                            non_billable_calls=non_billable,
                            failure_counts=failure_counts,
                        )
                else:
                    # 无回调时服务自己落盘用量，避免直调 execute_command
                    # 的用量只留在会话内存、重启归零（第 9 项）。
                    self.record_usage(
                        session, calls=billable, cost=calls.cost,
                        authorization_id=body.get("authorization_id"),
                        non_billable_calls=non_billable,
                        failure_counts=failure_counts,
                    )

    def record_usage(self, session, *, calls: int, cost: float,
                     authorization_id=None, non_billable_calls: int = 0,
                     failure_counts: dict | None = None) -> bool:
        """累计模型调用消耗：按授权持久化 + 同步会话内存镜像。

        持久化行以 (project, spec, authorization_id) 为键；无授权上下文
        （如 dispatch AI）记在项目级 '' 行。重启/会话重建后 _capacity
        从 execution_usage 恢复已用与 E1 切片上限，第二次调用仍被拒。
        L3-10：非计费重试（429/连接失败/零内容超时/参数兼容重建）单独记入
        non_billable_calls 与 failure_counts，不扣 calls_used 配额。
        """
        calls = max(0, int(calls))
        non_billable_calls = max(0, int(non_billable_calls))
        cost = round(max(0.0, float(cost)), 6)
        key = (session.project_id, session.spec_version)
        auth_key = str(authorization_id or "")
        # Do the SQLite write before taking _budget_lock: command transactions
        # hold the DB write lock and then acquire _budget_lock in _capacity(),
        # so taking _budget_lock first here would invert the lock order and
        # deadlock under parallel autorun with live models.
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            existing_failures = {}
            if failure_counts:
                row = db.execute(
                    "SELECT failure_counts FROM execution_usage WHERE project_id=? AND spec_version=? AND authorization_id=?",
                    (*key, auth_key),
                ).fetchone()
                if row and row[0]:
                    try:
                        parsed = json.loads(row[0])
                        if isinstance(parsed, dict):
                            existing_failures = {str(k): int(v) for k, v in parsed.items()}
                    except Exception:
                        existing_failures = {}
                for reason, cnt in failure_counts.items():
                    rkey = str(reason)
                    existing_failures[rkey] = existing_failures.get(rkey, 0) + max(0, int(cnt))
            failure_json = json.dumps(existing_failures, ensure_ascii=False)
            db.execute(
                "INSERT INTO execution_usage(project_id,spec_version,authorization_id,"
                "calls_used,cost_used,non_billable_calls,failure_counts,updated_at) VALUES (?,?,?,?,?,?,?,?)"
                " ON CONFLICT(project_id,spec_version,authorization_id) DO UPDATE SET"
                " calls_used=calls_used+excluded.calls_used,"
                " cost_used=ROUND(cost_used+excluded.cost_used,6),"
                " non_billable_calls=non_billable_calls+excluded.non_billable_calls,"
                " failure_counts=CASE WHEN excluded.failure_counts='{}' THEN execution_usage.failure_counts ELSE excluded.failure_counts END,"
                " updated_at=excluded.updated_at",
                (*key, auth_key, calls, cost, non_billable_calls, failure_json, time.time()),
            )
            effective = self._effective_budget_session(db, session)
        with self._budget_lock:
            # 会话镜像照旧累加；容量口径取 max(会话, 持久化)，两边同增
            # 不双算，会话重建后由持久化兜底（见 _effective_budget_session）。
            if calls or cost:
                self.guard.record_usage(session.budget, calls=calls, cost=cost)
            ok, _ = self.guard.can_dispatch(effective.budget)
            return ok

    # ------------------------------------------------------------------
    # 项目删除（L3 执行面）：SQLite 精准清理 + 内存缓存清理
    # ------------------------------------------------------------------
    @staticmethod
    def _quote_sql_ident(name: str) -> str:
        return '"' + str(name).replace('"', '""') + '"'

    @staticmethod
    def _valid_delete_project_id(project_id: str) -> bool:
        return bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", project_id or "")) and ".." not in (project_id or "")

    def _project_db_paths(self) -> list[Path]:
        paths: list[Path] = []
        try:
            paths.append(Path(self.database))
        except Exception:
            pass
        merger = getattr(self, "_total_merger", None)
        store = getattr(merger, "store", None) if merger is not None else None
        db_path = getattr(store, "db_path", None) if store is not None else None
        if db_path is not None:
            paths.append(Path(db_path))
        unique: list[Path] = []
        seen: set[str] = set()
        for path in paths:
            key = str(path.resolve())
            if key not in seen:
                seen.add(key)
                unique.append(path)
        return unique

    @staticmethod
    def _collect_plan_tags(plan: Any) -> set[str]:
        tags: set[str] = set()
        if not isinstance(plan, dict):
            return tags
        for tid in (plan.get("tasks") or {}):
            tags.add(str(tid))
        for gid, group in (plan.get("dispatched") or {}).items():
            tags.add(str(gid))
            if isinstance(group, dict):
                for tid in (group.get("items") or {}):
                    tags.add(str(tid))
        for gid, group in (plan.get("groups") or {}).items():
            tags.add(str(gid))
            if isinstance(group, dict):
                for tid in (group.get("task_ids") or []):
                    tags.add(str(tid))
        return tags

    def _delete_project_sqlite_rows(self, project_id: str) -> Tuple[dict, set[str]]:
        """只读核查所有含 project_id 列的表，在事务内按 project_id 精准删除。"""
        counts: dict = {}
        tags: set[str] = set()
        for db_path in self._project_db_paths():
            resolved = db_path.resolve()
            if not resolved.is_file():
                continue
            conn = sqlite3.connect(str(resolved), timeout=30.0)
            try:
                conn.execute("PRAGMA busy_timeout=30000")
                conn.execute("BEGIN IMMEDIATE")
                tables = [
                    str(row[0])
                    for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                    ).fetchall()
                ]
                for table in tables:
                    cols = [
                        str(row[1])
                        for row in conn.execute(
                            f"PRAGMA table_info({self._quote_sql_ident(table)})"
                        ).fetchall()
                    ]
                    if "project_id" not in cols:
                        continue
                    if table == "execution_plans":
                        try:
                            for (raw_state,) in conn.execute(
                                "SELECT state FROM execution_plans WHERE project_id=?",
                                (project_id,),
                            ).fetchall():
                                tags.update(self._collect_plan_tags(json.loads(raw_state)))
                        except Exception:
                            pass
                    cur = conn.execute(
                        f"DELETE FROM {self._quote_sql_ident(table)} WHERE project_id=?",
                        (project_id,),
                    )
                    deleted_n = max(0, int(cur.rowcount or 0))
                    if deleted_n:
                        counts[f"{resolved.name}:{table}"] = deleted_n
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return counts, tags

    def delete_project(self, project_id: str, *, project_tags: Optional[set[str]] = None) -> dict:
        """删除 L3 项目持久化与内存缓存（幂等；SQLite 只删除含 project_id 列的行）。"""
        pid = str(project_id or "")
        if not self._valid_delete_project_id(pid):
            raise OrchestratorError(
                "ERR_SCHEMA_INVALID",
                f"非法 project_id: {project_id!r}",
                {"project_id": pid},
            )
        row_counts, db_tags = self._delete_project_sqlite_rows(pid)
        total_rows = sum(int(v or 0) for v in row_counts.values())
        tags = {str(t) for t in (project_tags or set()) if str(t or "").strip()} | db_tags
        for attr in ("_plan_usage_cache", "_save_gens", "_schedule_pressure_sent"):
            cache = getattr(self, attr, None)
            if isinstance(cache, dict):
                for key in list(cache.keys()):
                    if key == pid or (isinstance(key, tuple) and key and key[0] == pid):
                        cache.pop(key, None)
        pending = getattr(self, "_pending_rework_invalidations", None)
        if isinstance(pending, list):
            self._pending_rework_invalidations = [
                item
                for item in pending
                if not (
                    isinstance(item, tuple)
                    and item
                    and isinstance(item[0], tuple)
                    and item[0]
                    and item[0][0] == pid
                )
            ]
        ai_runner = getattr(self, "ai_runner", None)
        if ai_runner is not None and hasattr(ai_runner, "forget_project"):
            ai_runner.forget_project(pid)
        merger = getattr(self, "_total_merger", None)
        if merger is not None and hasattr(merger, "forget_project"):
            merger.forget_project(pid)
        if tags:
            try:
                from .ai import _SHARED_CIRCUIT_BREAKER

                if hasattr(_SHARED_CIRCUIT_BREAKER, "discard_task_keys"):
                    _SHARED_CIRCUIT_BREAKER.discard_task_keys(tags)
            except Exception:
                pass
        return {
            "deleted_rows": row_counts,
            "total_rows_deleted": total_rows,
            "existed_in_db": total_rows > 0,
            "databases": [str(p.resolve()) for p in self._project_db_paths()],
            "warnings": [],
        }
