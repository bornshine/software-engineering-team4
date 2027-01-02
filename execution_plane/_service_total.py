"""Total-merger wiring, two-phase total commands, v6 delegated delivery, and total rework mixin."""

from __future__ import annotations

import copy
import inspect
import json
import logging
import re
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Any, Optional
from uuid import uuid4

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
    MACHINE_FAILURE_CODES,
    TOTAL_EVENT_SOURCE,
    TOTAL_INTEGRATION_EVENTS,
    IntegrationSnapshot,
)
from se_contracts.protocol import IntegrationError
from se_contracts.rework_ledger import (
    append_round as _append_rework_ledger_round,
    summarize_failure as _summarize_rework_failure,
)
from se_contracts.schemas import OrchestratorError

from .integ_runtime import (
    existing_system_declaration_texts as _integ_existing_declaration_texts,
    existing_system_declarations as _integ_existing_declarations,
)
from .rework import (
    TOTAL_MERGE_SCOPE,
    active_freezes,
    total_rejection_constraint_entry,
)
from ._service_helpers import (
    MUTABLE_PROJECT_STATES,
    TOTAL_RAISED_CONFLICT_CODES,
    blockers,
    progress,
    require,
)
from ._service_prompts import _svc
from ._service_produce import emit_execution_stage_progress

logger = logging.getLogger("execution_plane.service")


def _emit_total_stage(
    stage: str,
    stage_label: str,
    *,
    project_id: Optional[str] = None,
    group_id: Optional[str] = None,
    **extra: Any,
) -> None:
    emit_execution_stage_progress(
        stage=stage,
        stage_label=stage_label,
        project_id=project_id,
        current_group_id=(str(group_id).strip() if isinstance(group_id, str) and group_id.strip() else group_id) or None,
        **extra,
    )


QA_FINAL_REWORK_CHECKLIST_TITLE = (
    "【终检 QA-FINAL 必须同时满足的整改清单（严禁在单组返修中漏改）】"
)
QA_FINAL_REWORK_CHECKLIST_LIMIT = 64000
QA_FINAL_REWORK_CHECKLIST_FINDINGS_MAX = 12
QA_FINAL_REWORK_CHECKLIST_REASON_LIMIT = 2000
QA_FINAL_REWORK_CHECKLIST_DETAIL_LIMIT = 1000
QA_FINAL_REWORK_CHECKLIST_FIX_LIMIT = 700
QA_FINAL_REWORK_CHECKLIST_PATH_LIMIT = 240
QA_FINAL_REWORK_CHECKLIST_CATEGORY_LIMIT = 80
QA_FINAL_REWORK_CHECKLIST_RELEASE_GATE_REASON_LIMIT = 240
QA_FINAL_REWORK_CHECKLIST_RELEASE_GATE_DETAIL_LIMIT = 1200
QA_FINAL_REWORK_CHECKLIST_RELEASE_GATE_STEP_LIMIT = 120


def _clip_checklist_text(value, limit):
    text = str(value if value is not None else "").strip()
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


def _compact_checklist_finding(finding):
    return {
        "ac_id": _clip_checklist_text(finding.get("ac_id"), 80),
        "category": _clip_checklist_text(
            finding.get("category")
            or finding.get("failure_category")
            or finding.get("defect_type"),
            QA_FINAL_REWORK_CHECKLIST_CATEGORY_LIMIT,
        ),
        "path": _clip_checklist_text(
            finding.get("path")
            or finding.get("failing_symbol_or_path")
            or finding.get("file"),
            QA_FINAL_REWORK_CHECKLIST_PATH_LIMIT,
        ),
        "detail": _clip_checklist_text(
            finding.get("detail")
            or finding.get("evidence")
            or finding.get("reason")
            or finding.get("message"),
            QA_FINAL_REWORK_CHECKLIST_DETAIL_LIMIT,
        ),
        "suggested_fix": _clip_checklist_text(
            finding.get("suggested_fix")
            or finding.get("fix_hint")
            or finding.get("suggestion"),
            QA_FINAL_REWORK_CHECKLIST_FIX_LIMIT,
        ),
    }


def _compact_release_gate_error(value):
    """Compact a QA-FINAL ``release_gate_error`` report field for checklist use."""
    if isinstance(value, str):
        text = _clip_checklist_text(value, QA_FINAL_REWORK_CHECKLIST_RELEASE_GATE_DETAIL_LIMIT)
        if not text:
            return None
        return {
            "reason": _clip_checklist_text(
                value, QA_FINAL_REWORK_CHECKLIST_RELEASE_GATE_REASON_LIMIT
            ),
            "detail": text,
        }
    if not isinstance(value, dict):
        return None
    reason = value.get("reason") or value.get("code") or value.get("error") or ""
    detail = value.get("detail") or value.get("message") or value.get("error") or ""
    evidence = value.get("evidence") if isinstance(value.get("evidence"), dict) else {}
    step = (
        value.get("failed_step") or value.get("step") or value.get("stage")
        or evidence.get("failed_step") or evidence.get("stage") or ""
    )
    if not (reason or detail or step):
        return None
    compact = {
        "reason": _clip_checklist_text(
            reason, QA_FINAL_REWORK_CHECKLIST_RELEASE_GATE_REASON_LIMIT
        ),
        "detail": _clip_checklist_text(
            detail, QA_FINAL_REWORK_CHECKLIST_RELEASE_GATE_DETAIL_LIMIT
        ),
    }
    if step:
        compact["step"] = _clip_checklist_text(
            step, QA_FINAL_REWORK_CHECKLIST_RELEASE_GATE_STEP_LIMIT
        )
    return compact


def _render_qa_final_rework_checklist(checklist):
    lines = [
        f"QA-FINAL 终检打回代次：rework_generation={checklist.get('rework_generation')}",
        f"打回原因：{checklist.get('reason') or '（未填写）'}",
    ]
    release_gate_error = checklist.get("release_gate_error")
    if isinstance(release_gate_error, dict) and (
        release_gate_error.get("reason")
        or release_gate_error.get("detail")
        or release_gate_error.get("step")
    ):
        gate_line = (
            "终检前置门失败（release_gate/real_entry）：原因="
            + str(release_gate_error.get("reason") or "未标注")
        )
        if release_gate_error.get("step"):
            gate_line += "；步骤=" + str(release_gate_error.get("step"))
        if release_gate_error.get("detail"):
            gate_line += "；详情=" + str(release_gate_error.get("detail"))
        lines.append(gate_line)
    findings = checklist.get("l2_findings") or []
    if findings:
        lines.append("本组终检整改项（必须逐条同时满足，严禁在单组返修中漏改）：")
        for index, finding in enumerate(findings, 1):
            if not isinstance(finding, dict):
                continue
            parts = [f"{index}."]
            if finding.get("ac_id"):
                parts.append(f"[{finding['ac_id']}]")
            if finding.get("category"):
                parts.append(f"[{finding['category']}]")
            if finding.get("path"):
                parts.append(f"({finding['path']})")
            if finding.get("detail"):
                parts.append(str(finding["detail"]))
            if finding.get("suggested_fix"):
                parts.append(f"建议：{finding['suggested_fix']}")
            lines.append(" ".join(parts))
    return "\n".join(lines)


def build_qa_final_rework_checklist(
    group_id,
    generation,
    reason,
    findings,
    *,
    limit=QA_FINAL_REWORK_CHECKLIST_LIMIT,
    release_gate_error=None,
):
    """Build one bounded (<= ``limit`` chars JSON) QA-FINAL rework checklist.

    Keeps the current group's ``l2_findings`` summary plus generation/reason so
    the requirement survives later single-group rejection feedback overwrites
    and L2 re-dispatch. All text is derived from the current QA report only
    (no project-specific hardcoding).
    """
    checklist = {
        "rework_generation": generation if type(generation) is int else None,
        "reason": _clip_checklist_text(
            reason, QA_FINAL_REWORK_CHECKLIST_REASON_LIMIT
        ),
        "group_id": str(group_id or ""),
        "l2_findings": [
            _compact_checklist_finding(finding)
            for finding in (findings or [])
            if isinstance(finding, dict)
        ][:QA_FINAL_REWORK_CHECKLIST_FINDINGS_MAX],
    }
    compact_gate = _compact_release_gate_error(release_gate_error)
    if compact_gate:
        checklist["release_gate_error"] = compact_gate
    checklist["text"] = _render_qa_final_rework_checklist(checklist)
    while len(json.dumps(checklist, ensure_ascii=False)) > limit:
        findings_list = checklist["l2_findings"]
        if len(findings_list) > 1:
            findings_list.pop()
            checklist["text"] = _render_qa_final_rework_checklist(checklist)
            continue
        if findings_list:
            target = findings_list[0]
            shrunk = False
            for key in ("detail", "suggested_fix", "path", "category", "ac_id"):
                value = str(target.get(key) or "")
                if len(value) > 24:
                    target[key] = value[: max(16, len(value) // 2)] + "…"
                    shrunk = True
                    break
            if shrunk:
                checklist["text"] = _render_qa_final_rework_checklist(checklist)
                continue
            findings_list.clear()
            checklist["text"] = _render_qa_final_rework_checklist(checklist)
            continue
        if len(str(checklist.get("reason") or "")) > 32:
            checklist["reason"] = _clip_checklist_text(
                checklist["reason"], len(checklist["reason"]) // 2
            )
            checklist["text"] = _render_qa_final_rework_checklist(checklist)
            continue
        gate = checklist.get("release_gate_error")
        if isinstance(gate, dict):
            shrunk_gate = False
            for key in ("detail", "reason", "step"):
                value = str(gate.get(key) or "")
                if len(value) > 24:
                    gate[key] = value[: max(16, len(value) // 2)] + "…"
                    shrunk_gate = True
                    break
            if shrunk_gate:
                checklist["text"] = _render_qa_final_rework_checklist(checklist)
                continue
        text = str(checklist.get("text") or "")
        overflow = len(json.dumps(checklist, ensure_ascii=False)) - limit
        cut = max(0, len(text) - overflow - 4)
        if cut < len(text):
            checklist["text"] = text[:cut] + "…"
            if len(json.dumps(checklist, ensure_ascii=False)) <= limit:
                break
        checklist.pop("text", None)
        break
    if len(json.dumps(checklist, ensure_ascii=False)) > limit:
        checklist.pop("text", None)
    return checklist


_TOTAL_REWORK_REF_LINE_RE = re.compile(r"(?::\d+){1,2}$")


def _normalize_total_rework_ref(value):
    """Normalize a rework evidence path before ``evidence_catalog`` lookup.

    Generic repo-relative normalization shared with the other layers: strips
    ``res://`` (re-adding ``game/`` for Godot paths), ``./``, ``::symbol`` and
    ``:line[:col]`` suffixes and normalizes backslashes.
    """
    text = str(value or "").strip().strip("`'\"")
    if not text:
        return ""
    had_res = text.lower().startswith("res://")
    if had_res:
        text = text[6:]
    text = text.replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    text = text.lstrip("/")
    if "::" in text:
        text = text.split("::", 1)[0]
    text = _TOTAL_REWORK_REF_LINE_RE.sub("", text)
    text = text.strip()
    if had_res and text and not text.startswith("game/"):
        text = "game/" + text
    return text


class _ServiceTotalMixin:
    """Total-merger integration, lock-free two-phase commands, and v6 delegated delivery."""

    def _get_total_merger(self, *, required=False):
        """Return the total merger, constructing it lazily on first use.

        Lazy construction keeps ``execution_plane`` importable and the legacy
        flows runnable before ``total_merger.py`` lands; in that window
        ``snapshot.integration.available`` is False and deliver records a
        pending submission instead of pretending the package was queued.
        """
        if self.integration_owner != INTEGRATION_OWNER_EXECUTION:
            return None
        with self._total_merger_lock:
            if self._total_merger is not None:
                return self._total_merger
            if self._total_merger_unavailable:
                if required:
                    raise OrchestratorError(
                        "ERR_EXEC_CONFIG",
                        "总合流器模块（execution_plane/total_merger.py）尚未交付，无法运行总合流。",
                    )
                return None
            try:
                from .total_merger import TotalMerger
            except ImportError:
                self._total_merger_unavailable = True
                if required:
                    raise OrchestratorError(
                        "ERR_EXEC_CONFIG",
                        "总合流器模块（execution_plane/total_merger.py）尚未交付，无法运行总合流。",
                    )
                return None
            self._total_merger = self._construct_total_merger(TotalMerger)
            return self._total_merger

    def _construct_total_merger(self, merger_cls):
        kwargs = {
            "require_human_approval": self.total_merge_require_human_approval,
            "qa_config_provider": self.total_qa_config,
            "evidence_log_writer": self.write_total_evidence_log,
            "blob_store": getattr(self.remote, "blob_store", None) if self.remote else None,
            "event_sink": self.record_total_event,
            "deliverable_auditor": self._deliverable_auditor(),
        }
        return merger_cls(self.state_root, **self._filter_kwargs(merger_cls, kwargs))

    @staticmethod
    def _deliverable_auditor():
        try:
            from se_contracts.deliverable_audit import audit_deliverable
        except ImportError:
            return None
        return audit_deliverable

    @staticmethod
    def _filter_kwargs(callable_obj, kwargs):
        """Keep only kwargs the callee accepts (frozen-interface tolerance)."""
        try:
            params = inspect.signature(callable_obj).parameters
        except (TypeError, ValueError):
            return kwargs
        if any(param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values()):
            return kwargs
        return {name: value for name, value in kwargs.items() if name in params}

    def _call_merger(self, merger, method, *args, **kwargs):
        fn = getattr(merger, method)
        return fn(*args, **self._filter_kwargs(fn, kwargs))

    def total_merger_available(self) -> bool:
        return self._get_total_merger() is not None

    def _integ_existing_declaration_paths(self, session):
        """总工程 head 真实存在的 *_system.json 清单；不可知返回 None。

        联调静态门的声明加载要求只针对真实存在的声明：handoff 有 SYS
        需求但声明从未生产/合流时（batch2 SYS-002），要求加载不存在的
        文件会让 INTEG 永远无法通过。清单只能取总工程树——候选包禁写
        *_system.json，按候选清单过滤会整门误放行。merger/repo 不可用
        时返回 None，静态门保持旧口径全要求（fail-closed）。
        """
        merger = self._get_total_merger()
        if merger is None:
            return None
        try:
            repo = merger.repo_path(session.project_id, session.spec_version)
        except Exception:
            return None
        return _integ_existing_declarations(repo)

    def _integ_existing_declaration_texts(self, session):
        """总工程 head 真实存在的 *_system.json 原文映射，供联调静态门校验 ST_GAME_STATE 派生终局。"""
        merger = self._get_total_merger()
        if merger is None:
            return {}
        try:
            repo = merger.repo_path(session.project_id, session.spec_version)
        except Exception:
            return {}
        return _integ_existing_declaration_texts(repo)

    def release_plan(self, project_id, spec_version):
        with closing(self._connect()) as db:
            return self._load(db, (project_id, spec_version))

    @staticmethod
    def _require_not_paused_or_revoked(plan, what="接单/领取/提交"):
        """Pause/revoke gate shared by dispatch, claim and submit (item 4).

        PAUSE/REVOKE_SPEC only recorded flags before; the claim path never
        read them, so a paused plan still issued work and a revoked
        authorization could claim the next generation.
        """
        plan = plan or {}
        require(not plan.get("revoked"),
                f"授权已被编排器撤销（REVOKE_SPEC），旧授权不能再{what}。")
        require(not plan.get("paused_by_orchestrator"),
                f"编排器已暂停派单（PAUSE），暂停期间不能{what}："
                f"{plan.get('pause_reason') or '编排器暂停派单'}")

    def _queue_total_rework_invalidation(self, key, reason, rework_id=None):
        with self._pending_rework_lock:
            self._pending_rework_invalidations.append((key, reason, rework_id))

    def _flush_total_rework_invalidations(self):
        """Apply queued rework invalidations to the total merger.

        Must run outside any service DB transaction.  Failures keep the
        entry queued for the next flush (conservative: the release gate
        stays blocked by the plan-side rework until it lands).
        """
        with self._pending_rework_lock:
            pending, self._pending_rework_invalidations = (
                self._pending_rework_invalidations, [])
        if not pending:
            return
        merger = self._get_total_merger()
        if merger is None or not hasattr(merger, "invalidate_for_rework"):
            return
        failed = []
        for key, reason, rework_id in pending:
            try:
                merger.invalidate_for_rework(
                    key[0], key[1], reason=reason, rework_id=rework_id)
            except Exception:  # noqa: BLE001 - retry on next flush
                logger.exception("total rework invalidation failed for %s", key)
                failed.append((key, reason, rework_id))
        if failed:
            with self._pending_rework_lock:
                self._pending_rework_invalidations = (
                    failed + self._pending_rework_invalidations)

    def total_qa_config(self, *args, **kwargs) -> dict:
        """qa_config_provider for the total merger (flexible call shape).

        Accepts ``()``, ``(project_id)``, ``(project_id, spec_version)`` or
        keyword forms; falls back to the project of the merger call currently
        running on this thread, then to roster defaults.  Key material is
        referenced by environment-variable name only (see Roster).
        """
        project_id = kwargs.get("project_id")
        if not project_id and args and isinstance(args[0], str):
            project_id = args[0]
        if not project_id:
            key = getattr(self._total_event_local, "key", None)
            project_id = key[0] if key else None
        roster = getattr(self, "default_roster", None) or _svc().Roster.defaults()
        if project_id:
            try:
                with closing(self._connect()) as db:
                    roster = self._roster(db, project_id)[1]
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning("total_qa roster load failed [project=%s]: %s", project_id, exc)
        return roster.total_qa_config(force_mock=self.force_mock)

    def write_total_evidence_log(self, project_id, filename, log_text) -> str:
        """Evidence log writer with guard redaction (WorkspaceManager shape)."""
        safe_project = re.sub(r"[^A-Za-z0-9._-]", "_", str(project_id or "project")) or "project"
        safe_name = Path(str(filename or "evidence.log")).name or "evidence.log"
        dest = self.state_root / safe_project / "evidence" / "logs" / safe_name
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(dest.suffix + ".tmp")
        tmp.write_text(self.guard.redact_text(str(log_text)), encoding="utf-8")
        tmp.replace(dest)
        return f"evidence/logs/{safe_name}"

    def record_total_event(self, *args, **kwargs):
        """event_sink for the total merger: persist to execution_events.

        Accepts a single event dict, ``(event_type, payload)`` or keyword
        forms.  Events are buffered while a merger call is in flight on this
        thread (the merger may hold its own DB transaction) and flushed by
        the service in its command transaction; outside a merger call they
        are written directly.  Total-integration events never enter the
        remote outbox (enforced in ``_emit``).
        """
        event_type, payload, key = self._normalize_total_event(args, kwargs)
        if not event_type:
            return None
        payload = dict(payload or {})
        actor = str(payload.pop("actor", None) or payload.pop("emitted_by", None) or TOTAL_EVENT_SOURCE)
        buffer = getattr(self._total_event_local, "buffer", None)
        if buffer is not None:
            buffer.append((key, event_type, payload, actor))
            return None
        if key is None:
            return None
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            return self._emit(db, key, None, event_type, payload,
                              source=TOTAL_EVENT_SOURCE, actor=actor)

    def _normalize_total_event(self, args, kwargs):
        event_type = kwargs.get("event_type") or kwargs.get("type")
        payload = kwargs.get("payload") if isinstance(kwargs.get("payload"), dict) else None
        project_id = kwargs.get("project_id")
        spec_version = kwargs.get("spec_version")
        if args and isinstance(args[0], dict):
            event = args[0]
            event_type = event_type or event.get("event_type") or event.get("type")
            if payload is None:
                payload = event.get("payload") if isinstance(event.get("payload"), dict) else {
                    name: value for name, value in event.items()
                    if name not in {"event_type", "type", "project_id", "spec_version", "source"}
                }
            project_id = project_id or event.get("project_id")
            spec_version = spec_version or event.get("spec_version")
        elif args and isinstance(args[0], str):
            event_type = event_type or args[0]
            if payload is None and len(args) > 1 and isinstance(args[1], dict):
                payload = args[1]
        key = None
        if project_id and spec_version:
            key = (str(project_id), str(spec_version))
        else:
            key = getattr(self._total_event_local, "key", None)
        return (str(event_type) if event_type else None), (payload or {}), key

    def _run_merger_call(self, key, fn):
        """Run one merger call, buffering its sink events for phase-C flush."""
        local = self._total_event_local
        previous_key = getattr(local, "key", None)
        previous_buffer = getattr(local, "buffer", None)
        buffer: list = []
        local.key = key
        local.buffer = buffer
        try:
            result = fn()
        finally:
            local.key = previous_key
            local.buffer = previous_buffer
        return result, buffer

    def _flush_total_events(self, db, key, buffer, *, skip_types=()):
        """Write buffered sink events; return the set of event types written."""
        written = set()
        for event_key, event_type, payload, actor in buffer or []:
            if event_type in skip_types:
                continue
            self._emit(db, event_key or key, None, event_type, payload,
                       source=TOTAL_EVENT_SOURCE, actor=actor)
            written.add(event_type)
        return written

    @staticmethod
    def _dto_dict(value) -> dict:
        if value is None:
            return {}
        if isinstance(value, dict):
            return copy.deepcopy(value)
        dump = getattr(value, "model_dump", None)
        if callable(dump):
            return dump(mode="json")
        return dict(getattr(value, "__dict__", {}) or {})

    def _total_group_entry(self, plan, group) -> dict:
        from .total_adapter import build_group_entry
        return build_group_entry(
            plan, group,
            configured_target_branch=self.delegation_target_branch,
        )

    def _total_artifacts(self, group, session, bundle) -> dict:
        from .total_adapter import build_artifacts
        artifacts = build_artifacts(group)
        for tid, artifact in artifacts.items():
            item = group["items"][tid]
            if not item.get("derived"):
                task = session.tasks.get(item.get("source_task_id", tid))
                _svc()._normalize_sys_artifact(task, bundle, artifact, getattr(self.remote, "blob_store", None), session=session)
        return artifacts

    @staticmethod
    def _total_plan_groups(plan) -> dict:
        from .total_adapter import build_plan_groups
        return build_plan_groups(plan)

    def _submit_total_package(self, merger, key, plan, group, session, bundle, *, submitted_by=TOTAL_EVENT_SOURCE):
        candidate = group["candidate"]
        return self._call_merger(
            merger, "submit_package", key[0], key[1], group["group_id"],
            candidate["package_sha256"], candidate.get("candidate_id"),
            submitted_by=submitted_by,
            group_entry=self._total_group_entry(plan, group),
            artifacts=self._total_artifacts(group, session, bundle),
            session=session, bundle=bundle,
            plan_groups=self._total_plan_groups(plan),
        )

    def _run_total_merge(self, merger, key, plan, group, session, bundle):
        candidate = group["candidate"]
        return self._call_merger(
            merger, "run_merge", key[0], key[1], group["group_id"],
            candidate["package_sha256"],
            group_entry=self._total_group_entry(plan, group),
            artifacts=self._total_artifacts(group, session, bundle),
            session=session, bundle=bundle,
            plan_groups=self._total_plan_groups(plan),
        )

    def _integration_projection(self, db, key) -> dict:
        merger = self._get_total_merger()
        projection = None
        error = None
        if merger is not None:
            try:
                projection = dict(merger.snapshot_projection(key[0], key[1]) or {})
            except Exception as exc:  # snapshot must never break on projection
                logger.warning("total merger snapshot_projection failed: %s", exc)
                error = str(exc)
        if projection is None:
            projection = IntegrationSnapshot(owner=self.integration_owner).to_projection()
        projection.setdefault("owner", self.integration_owner)
        projection["available"] = merger is not None
        projection["require_human_approval"] = self.total_merge_require_human_approval
        if error:
            projection["projection_error"] = error
        projection["recent_events"] = self._recent_total_events(db, key)
        return projection

    def _recent_total_events(self, db, key, limit=10) -> list:
        rows = db.execute(
            "SELECT seq, event FROM execution_events WHERE project_id=? AND spec_version=? "
            "ORDER BY seq DESC LIMIT 80", key,
        ).fetchall()
        events = []
        for seq, encoded in rows:
            try:
                event = json.loads(encoded)
            except (TypeError, ValueError):
                continue
            if event.get("event_type") not in TOTAL_INTEGRATION_EVENTS:
                continue
            payload = event.get("payload") or {}
            events.append({
                "seq": seq,
                "type": event.get("event_type"),
                "group_id": payload.get("group_id"),
                "status": payload.get("status"),
                "code": payload.get("code"),
                "at": event.get("emitted_at"),
            })
            if len(events) >= limit:
                break
        return events

    def _command_row(self, db, key, command_id):
        return db.execute(
            "SELECT fingerprint, status, result, owner, updated_at FROM execution_commands"
            " WHERE project_id=? AND spec_version=? AND command_id=?",
            (*key, command_id),
        ).fetchone()

    def _replayed_total(self, db, key, session, bundle, row):
        replayed = {**self._snapshot(db, key, session, bundle), "replayed": True}
        if row is not None and row[2]:
            try:
                replayed["integration_action"] = json.loads(row[2])
            except ValueError:
                pass
        return replayed

    def _total_command(self, session, bundle, action, body, key, role, command_id, signature):
        require(self.integration_owner == INTEGRATION_OWNER_EXECUTION,
                "当前 integration_owner=orchestrator，总合流操作已禁用（legacy 路径）。")
        require(role == "execution" or session.project_state in MUTABLE_PROJECT_STATES,
                "当前编排状态不允许修改执行组。")
        is_group_action = action in {"deliver", "receive", "activate"}
        owner = uuid4().hex
        deadline = time.time() + max(1.0, float(self.command_wait_seconds))
        stale_after = max(0.1, float(self.command_stale_seconds))

        # ---- Phase A: validate + register command BEFORE any external call ----
        # 第 7 项：旧逻辑外部调用完成后才登记，同 command_id 并发会重复
        # 触发 QA/合流。现在校验通过即在同一事务登记 in_progress；
        # 并发重复方等待登记方完成并复用其落盘结果，最多一次外部调用。
        while True:
            wait_for_owner = False
            with closing(self._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                previous = self._command_row(db, key, command_id)
                if previous:
                    require(previous[0] == signature, "此命令编号已用于另一操作。")
                    if previous[1] == "completed":
                        return self._replayed_total(db, key, session, bundle, previous)
                    updated_at = previous[4] or 0
                    if time.time() - updated_at < stale_after:
                        wait_for_owner = True
                if not wait_for_owner:
                    plan = self._load(db, key)
                    draft = self._draft(session, bundle, plan)
                    require(not plan or plan["graph_sha256"] == draft["graph_sha256"],
                            "任务图已变化，拒绝修改已发布计划。")
                    if plan:
                        plan.setdefault("task_edges", draft["task_edges"])
                        plan.setdefault("overlays", draft["overlays"])
                    if action == "deliver":
                        self._require_not_paused_or_revoked(plan, "提交任务包")
                    validation_plan = (plan or draft) if action == "set_expected_groups" else plan
                    captured = self._validate_total_action(session, validation_plan, action, body, role)
                    if action == "set_expected_groups" and plan is None:
                        # Make the validated draft visible to the merger's plan provider.
                        self._require_unowned_tasks(session, draft["groups"].values())
                        plan = {**draft, "dispatched": {}}
                        self._save(db, key, plan)
                    plan_snapshot = copy.deepcopy(plan) if plan else None
                    group_snapshot = copy.deepcopy(captured.get("group")) if captured.get("group") else None
                    stored_result = None
                    if previous is None:
                        db.execute(
                            "INSERT INTO execution_commands(project_id,spec_version,command_id,"
                            "fingerprint,status,owner,updated_at) VALUES (?,?,?,?,?,?,?)",
                            (*key, command_id, signature, "in_progress", owner, time.time()),
                        )
                    else:
                        # 登记方心跳停滞（进程已死）才接管；external_done
                        # 带已落盘的外部结果，接管只补投影、不重跑 QA。
                        if previous[1] == "external_done" and previous[2]:
                            try:
                                stored_result = json.loads(previous[2])
                            except ValueError:
                                stored_result = None
                        cursor = db.execute(
                            "UPDATE execution_commands SET owner=?, updated_at=?, status=?"
                            " WHERE project_id=? AND spec_version=? AND command_id=?"
                            " AND owner IS ? AND updated_at IS ?",
                            (owner, time.time(),
                             "external_done" if stored_result is not None else "in_progress",
                             *key, command_id, previous[3], previous[4]),
                        )
                        wait_for_owner = cursor.rowcount != 1
            if not wait_for_owner:
                break
            # 并发重复方：轮询登记行，完成则复用结果，消失/停滞则重试登记。
            while True:
                if time.time() > deadline:
                    raise OrchestratorError(
                        "ERR_EXEC_CONFLICT", "同一命令正在执行中，请稍后重试。")
                time.sleep(0.05)
                with closing(self._connect()) as db, db:
                    db.execute("BEGIN")
                    row = self._command_row(db, key, command_id)
                    if row is not None and row[1] == "completed":
                        require(row[0] == signature, "此命令编号已用于另一操作。")
                        return self._replayed_total(db, key, session, bundle, row)
                if row is None or time.time() - (row[4] or 0) >= stale_after:
                    break

        heartbeat_stop = threading.Event()

        def _heartbeat():
            interval = min(30.0, max(0.05, stale_after / 3))
            while not heartbeat_stop.wait(interval):
                try:
                    with closing(self._connect()) as db, db:
                        db.execute(
                            "UPDATE execution_commands SET updated_at=?"
                            " WHERE project_id=? AND spec_version=? AND command_id=? AND owner=?",
                            (time.time(), *key, command_id, owner),
                        )
                except Exception as exc:
                    logger.warning("Command heartbeat update failed [command=%s]: %s", command_id, exc)

        heartbeat = threading.Thread(target=_heartbeat, daemon=True,
                                     name=f"exec-command-{command_id[:8]}")
        heartbeat.start()
        external_done = stored_result is not None
        try:
            # ---- Phase B: merger call (no service transaction held) ----
            buffer: list = []
            if stored_result is not None:
                result = stored_result
            else:
                merger = self._get_total_merger(required=action != "deliver")
                result = {"action": action}
                if action == "deliver" and merger is None:
                    result.update(status="PENDING_MERGER_UNAVAILABLE",
                                  total_package_status="QUEUED")
                elif is_group_action:
                    result, buffer = self._run_merger_call(
                        key, lambda: self._total_group_phase_b(
                            merger, key, plan_snapshot, group_snapshot,
                            session, bundle, action, body, captured))
                else:
                    result, buffer = self._run_merger_call(
                        key, lambda: self._total_project_phase_b(
                            merger, key, plan_snapshot, session, bundle, action, captured))
                # 外部结果先落盘再做投影：投影前中断时同 command_id
                # 重试/接管直接复用该结果，不重复计费调用 QA。
                with closing(self._connect()) as db, db:
                    db.execute("BEGIN IMMEDIATE")
                    db.execute(
                        "UPDATE execution_commands SET status='external_done', result=?,"
                        " updated_at=? WHERE project_id=? AND spec_version=?"
                        " AND command_id=? AND owner=?",
                        (json.dumps(result, ensure_ascii=False, default=str),
                         time.time(), *key, command_id, owner),
                    )
                external_done = True

            # ---- Phase C: apply projection + complete the command record ----
            with closing(self._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                row = self._command_row(db, key, command_id)
                if row is not None and row[1] == "completed" and row[3] != owner:
                    return self._replayed_total(db, key, session, bundle, row)
                require(row is not None and row[3] == owner,
                        "命令登记已被接管，请刷新后重试。")
                plan = self._load(db, key)
                if plan:
                    plan.setdefault("task_edges", draft["task_edges"])
                    plan.setdefault("overlays", draft["overlays"])
                written = self._flush_total_events(db, key, buffer)
                if is_group_action:
                    self._apply_total_group_result(db, key, plan, session, action, body, captured, result, written)
                else:
                    self._apply_total_project_result(db, key, plan, action, captured, result, written)
                # 项目级 total 命令不走 _report_capacity，在此补每条 command
                # 后的调度压力检查（组级已在 _apply_total_group_result 内
                # 检查过，同签名节流保证不重复发）。
                self._maybe_emit_schedule_pressure(
                    db, key, session, plan, trigger="command"
                )
                if plan:
                    self._save(db, key, plan)
                db.execute(
                    "UPDATE execution_commands SET status='completed', result=?, updated_at=?"
                    " WHERE project_id=? AND spec_version=? AND command_id=? AND owner=?",
                    (json.dumps(result, ensure_ascii=False, default=str),
                     time.time(), *key, command_id, owner),
                )
                return {**self._snapshot(db, key, session, bundle),
                        "replayed": False, "integration_action": result}
        except BaseException:
            # 外部未完成：释放登记，允许同 command_id 重试（等待方随即
            # 可接管）。外部已完成但投影失败：保留 external_done 并置
            # 为停滞，等待方/重试立即接管补投影、不重跑外部调用。
            try:
                with closing(self._connect()) as db, db:
                    db.execute("BEGIN IMMEDIATE")
                    if external_done:
                        db.execute(
                            "UPDATE execution_commands SET updated_at=0"
                            " WHERE project_id=? AND spec_version=? AND command_id=?"
                            " AND owner=? AND status='external_done'",
                            (*key, command_id, owner),
                        )
                    else:
                        db.execute(
                            "DELETE FROM execution_commands WHERE project_id=?"
                            " AND spec_version=? AND command_id=? AND owner=?"
                            " AND status='in_progress'",
                            (*key, command_id, owner),
                        )
            except Exception as exc:
                logger.warning("Failed to record failed command state [command=%s]: %s", command_id, exc)
            raise
        finally:
            heartbeat_stop.set()

    def _validate_total_action(self, session, plan, action, body, role) -> dict:
        captured: dict = {}
        if action in {"deliver", "receive", "activate"}:
            authorization = body.get("authorization_id")
            group = next((item for item in (plan or {}).get("dispatched", {}).values()
                          if item["manifest"]["authorization_id"] == authorization), None) if plan else None
            require(group is not None, "请先派发执行组。")
            require(body.get("group_id", group["group_id"]) == group["group_id"], "执行组授权与目标不一致。")
            require(not group.get("abandoned"), "执行组已放弃。")
            require(not group.get("rework_stop"), "该授权的返工已停止，等待编排层重新派发。")
            require(not group.get("pending_review"), "请先确认待裁决的打回记录。")
            # CCR 挂起只阻塞相关任务 claim/submit，不冻结整组交付/接收/生效。
            require(not group.get("release_rework_receipt"), "等待 L2 返工新授权。")
            require(self._baseline_matches(session, group), "技术契约或基线已变化，当前执行组已锁定。")
            active = self._confirmed_active(session, plan)
            missing = self._group_waiting(session, plan["groups"][group["group_id"]], active)
            require(not missing, "执行组仍等待前置生效：" + "、".join(missing))
            if role:
                upstream_matches = self._upstream_matches(group, active)
                if not upstream_matches and action in {"receive", "activate"}:
                    delivery = group.get("delivery") or {}
                    merger = self._get_total_merger()
                    upstream_matches = (
                        delivery.get("status") == "MILESTONE_ACTIVE"
                        and delivery.get("package_sha256") == body.get("package_sha256")
                        and hasattr(merger, "package_status")
                        and merger.package_status(session.project_id, session.spec_version,
                                                  group["group_id"], delivery["package_sha256"]) == "DIRTY")
                if not upstream_matches and action in {"deliver", "receive", "activate"}:
                    upstream_matches = self._try_auto_renew_expired_authorization(
                        session, plan, group, active)
                require(upstream_matches, "上游生效回执已改变，远程授权已过期。")
            require(not any(group["group_id"] in block["affected_groups"] for block in active_freezes(plan)),
                    "执行组处于冻结状态。")
            revision = body.get("expected_revision")
            require(type(revision) is int and group["state_revision"] == revision,
                    "执行组已变化，请刷新后重试。")
            candidate, delivery = group["candidate"], group["delivery"]
            require(candidate and candidate["candidate_id"] == body.get("candidate_id")
                    and candidate["package_sha256"] == body.get("package_sha256"),
                    "候选包版本或摘要已变化。")
            try:
                package_ok = self._candidate_matches(group, candidate)
            except OrchestratorError:
                # Tampered artifact (hash mismatch etc.): do not hard-stop at
                # deliver; let total merger verify/reject with evidence so
                # adjudication can map the failure to the item (scheme §6).
                package_ok = False
                captured["package_tampered"] = True
            require(package_ok or action in {"deliver", "receive"},
                    "候选包资格已变化。")
            if action == "deliver":
                require(not delivery or delivery.get("package_sha256") == candidate["package_sha256"],
                        "任务包已交付（不同版本）。")
                captured["already_delivered"] = bool(delivery)
            elif action == "receive":
                require(delivery and delivery["status"] in {"DELIVERED", "TECH_REJECTED", "MILESTONE_ACTIVE"},
                        "需要先交付总合流器，或既有退回待重跑合流。")
                captured["already_merged"] = bool(delivery and delivery["status"] == "MILESTONE_ACTIVE")
            else:  # activate
                require(delivery and delivery["status"] in {"TECH_ACCEPTED", "MILESTONE_ACTIVE"},
                        "总合流验证通过后才可确认生效。")
                if body.get("integration_commit") is not None:
                    require(delivery.get("candidate_commit") == body.get("integration_commit"),
                            "总合流回执版本已变化。")
                if body.get("integration_base") is not None:
                    require(delivery.get("integration_base") == body.get("integration_base"),
                            "总合流回执版本已变化。")
                if delivery["status"] == "TECH_ACCEPTED":
                    require(body.get("integration_commit") and body.get("integration_base"),
                            "activate 需要回执 integration_commit 与 integration_base。")
                    approver = str(body.get("approved_by") or body.get("actor") or "").strip()
                    audit_id = str(body.get("audit_id") or "").strip()
                    require(bool(approver) and bool(audit_id),
                            "activate 需要显式人工批准 actor/approved_by 与 audit_id，禁止自动写 human_director。")
                    captured.update(approved_by=approver, audit_id=audit_id)
            captured.update(group=group, group_id=group["group_id"],
                            candidate_id=candidate["candidate_id"],
                            package_sha256=candidate["package_sha256"],
                            expected_revision=revision)
            return captured

        actor = str(body.get("declared_by") or body.get("approved_by") or body.get("rejected_by")
                    or body.get("triggered_by") or body.get("actor") or "").strip()
        if action == "declare_complete":
            require(bool(actor), "declare_complete 需要 declared_by。")
            captured.update(declared_by=actor, audit_id=str(body.get("audit_id") or "").strip() or None,
                            note=str(body.get("note") or ""))
        elif action == "run_qa_final":
            captured.update(triggered_by=actor or "human_director",
                            audit_id=str(body.get("audit_id") or "").strip() or None)
        elif action == "accept_total":
            audit_id = str(body.get("audit_id") or "").strip()
            require(bool(actor) and bool(audit_id), "accept_total 需要 approved_by 与 audit_id。")
            captured.update(approved_by=actor, audit_id=audit_id, note=str(body.get("note") or ""))
        elif action == "reject_total":
            audit_id = str(body.get("audit_id") or "").strip()
            reason = str(body.get("reason") or "").strip()
            require(bool(actor) and bool(audit_id), "reject_total 需要 rejected_by 与 audit_id。")
            require(0 < len(reason) <= 2000, "reject_total 需要填写打回原因（最多 2000 字）。")
            captured.update(rejected_by=actor, audit_id=audit_id, reason=reason,
                            evidence=body.get("evidence"),
                            rejected_task_ids=body.get("rejected_task_ids"),
                            rejected_group_ids=body.get("rejected_group_ids"))
            captured["rejected_tasks"] = self._resolve_reject_total_tasks(plan, captured)
        elif action == "set_expected_groups":
            expected = body.get("expected_groups")
            require(isinstance(expected, list) and bool(expected)
                    and all(isinstance(gid, str) and gid.strip() for gid in expected)
                    and len(set(expected)) == len(expected),
                    "expected_groups 必须是非空且无重复的组 ID 数组。")
            current = plan or {}
            published = current.get("published_plan") or current
            planned_groups = set(published.get("groups") or {})
            supplied = set(expected)
            if supplied != planned_groups or supplied != set(current.get("groups") or {}):
                raise OrchestratorError(
                    "ERR_EXEC_CONFLICT", "交付组清单必须与执行计划一致。",
                    {"missing_expected": sorted(planned_groups - supplied),
                     "unexpected_groups": sorted(supplied - planned_groups)})
            captured.update(expected_groups=list(expected), actor=actor or "human_director")
        return captured

    @staticmethod
    def _resolve_reject_total_tasks(plan, captured) -> set:
        """Which source tasks the total-acceptance bounce reopens (判责 input)."""
        groups = (plan or {}).get("groups", {})
        dispatched = (plan or {}).get("dispatched", {})
        task_ids = captured.get("rejected_task_ids")
        group_ids = captured.get("rejected_group_ids")
        acceptance = ((plan or {}).get("published_plan") or {}).get("acceptance") or {}
        compiled = bool((acceptance.get("acceptance_basis") or {}).get("acceptance_contract"))
        if compiled:
            if not (task_ids or group_ids):
                raise OrchestratorError("ERR_EXEC_CONFLICT", "请核对证据并明确要返工的执行组或任务。",
                                        {"reason": "attribution_required"})
            require(task_ids is None or isinstance(task_ids, list), "rejected_task_ids 必须是任务 ID 数组。")
            require(group_ids is None or isinstance(group_ids, list), "rejected_group_ids 必须是执行组 ID 数组。")
            require(not (task_ids and group_ids), "请用一种范围明确此次返工。")
        if isinstance(task_ids, list) and task_ids:
            known = {tid for group in dispatched.values() for tid in (group.get("items") or {})}
            known.update(tid for gid in dispatched if gid in groups for tid in groups[gid]["task_ids"])
            require(all(isinstance(tid, str) and (not compiled or tid in known) for tid in task_ids),
                    "rejected_task_ids 必须引用已派发的任务。")
            return set(task_ids)
        if isinstance(group_ids, list) and group_ids:
            require(all(isinstance(gid, str) and gid in groups and (not compiled or gid in dispatched)
                        for gid in group_ids),
                    "rejected_group_ids 含未知执行组。")
            return {tid for gid in group_ids for tid in groups[gid]["task_ids"]}
        merged = [gid for gid, group in dispatched.items()
                  if group.get("delivery") and group["delivery"].get("status") == "MILESTONE_ACTIVE"]
        targets = merged or list(dispatched)
        return {tid for gid in targets if gid in groups for tid in groups[gid]["task_ids"]}

    @staticmethod
    def _integration_error_details(exc: IntegrationError) -> dict:
        """Preserve legacy keys while surfacing structured integration blockers for API/UI."""
        evidence = dict(exc.evidence) if isinstance(exc.evidence, dict) else {}
        raw_message = str(exc)
        details = {
            "code": exc.code,
            "integration_code": exc.code,
            "message": raw_message,
            "evidence": evidence,
        }
        if isinstance(evidence.get("blockers"), dict):
            details["blockers"] = dict(evidence["blockers"])
        missing_expected = evidence.get("missing_expected_groups")
        if missing_expected is None:
            missing_expected = evidence.get("missing_expected")
        if isinstance(missing_expected, (list, tuple)):
            details["missing_expected_groups"] = list(missing_expected)
        for key in (
            "blocking_groups",
            "blocking_checkpoints",
            "reason",
            "group_id",
            "candidate_commit",
            "release_blockers",
            "state",
            "merged_count",
        ):
            if key in evidence and evidence[key] is not None:
                details[key] = evidence[key]
        return details

    @staticmethod
    def _integration_error_message(exc: IntegrationError) -> str:
        base = str(exc).strip() or str(exc.code or "总合流执行冲突")
        evidence = exc.evidence if isinstance(exc.evidence, dict) else {}
        extras = []
        blockers_map = evidence.get("blockers")
        if isinstance(blockers_map, dict) and blockers_map:
            parts = []
            for b_key, b_vals in blockers_map.items():
                if isinstance(b_vals, (list, tuple)) and b_vals:
                    parts.append(f"{b_key}({', '.join(str(v) for v in b_vals)})")
                else:
                    parts.append(str(b_key))
            if parts:
                summary = "; ".join(parts)
                if summary not in base:
                    extras.append(f"blockers={summary}")
        missing_expected = evidence.get("missing_expected_groups")
        if missing_expected is None:
            missing_expected = evidence.get("missing_expected")
        if isinstance(missing_expected, (list, tuple)) and missing_expected:
            missing_str = ", ".join(str(g) for g in missing_expected)
            if missing_str not in base:
                extras.append(f"missing_expected_groups=[{missing_str}]")
        reason = evidence.get("reason")
        if reason and str(reason) not in base:
            extras.append(f"reason={reason}")
        if not extras:
            return base
        return f"{base} [{' | '.join(extras)}]"

    def _total_group_phase_b(self, merger, key, plan, group, session, bundle, action, body, captured) -> dict:
        try:
            if action == "deliver":
                ref = self._submit_total_package(merger, key, plan, group, session, bundle,
                                                 submitted_by=str(body.get("actor") or "human_director"))
                ref_dict = self._dto_dict(ref)
                return {"action": action, "status": str(ref_dict.get("status") or "QUEUED"),
                        "total_package_status": str(ref_dict.get("status") or "QUEUED"),
                        "package": ref_dict}
            # DIRTY 下游包：组 delivery 仍 MILESTONE_ACTIVE，但总包已被上游
            # 改版标脏，receive/activate 必须走 run_merge 复验清脏，不能被
            # already_merged 幂等短路（否则 DIRTY 永无服务层复验入口，
            # QA-FINAL 永远 TOTAL_DIRTY_PACKAGES）。
            dirty_reverify = False
            if action in ("receive", "activate") and hasattr(merger, "package_status"):
                dirty_reverify = merger.package_status(
                    key[0], key[1], group["group_id"],
                    captured["package_sha256"]) == "DIRTY"
            if not dirty_reverify and action == "activate" and (
                    group.get("delivery") or {}).get("status") == "MILESTONE_ACTIVE":
                return {"action": action, "status": "MERGED", "already_merged": True}
            if not dirty_reverify and (captured.get("already_merged") or (
                    action == "deliver" and captured.get("already_delivered")
                    and (group.get("delivery") or {}).get("status") == "MILESTONE_ACTIVE")):
                return {"action": action, "status": "MERGED", "already_merged": True}
            # Ensure registration (crash recovery / pending submission), then merge.
            self._submit_total_package(merger, key, plan, group, session, bundle)
            if action == "receive" or dirty_reverify:
                _emit_total_stage(
                    "total_merging",
                    "正在合入总工程并运行构建冒烟/接缝/L2 验收",
                    project_id=key[0],
                    group_id=(group.get("group_id") if isinstance(group, dict) else None),
                )
                receipt = self._run_total_merge(merger, key, plan, group, session, bundle)
            else:
                receipt = self._call_merger(
                    merger, "approve_merge", key[0], key[1], group["group_id"],
                    captured["package_sha256"], approved_by=captured["approved_by"],
                    audit_id=captured["audit_id"])
            receipt_dict = self._dto_dict(receipt)
            return {"action": action, "status": str(receipt_dict.get("status") or ""),
                    "verdict": receipt_dict.get("verdict"), "receipt": receipt_dict}
        except IntegrationError as exc:
            if exc.code in MACHINE_FAILURE_CODES:
                # Machine-class: no adjudication, no warning, delivery stays
                # retryable (scheme §6).
                return {"action": action, "status": "MACHINE_FAILURE", "machine_failure": True,
                        "failure": {"code": exc.code, "detail": str(exc), "evidence": exc.evidence}}
            if exc.code in TOTAL_RAISED_CONFLICT_CODES:
                raise OrchestratorError(
                    "ERR_EXEC_CONFLICT",
                    self._integration_error_message(exc),
                    self._integration_error_details(exc),
                ) from exc
            return {"action": action, "status": "REJECTED", "verdict": "TECH_REJECTED",
                    "receipt": {"status": "REJECTED", "verdict": "TECH_REJECTED",
                                "failure": {"code": exc.code, "detail": str(exc),
                                            "evidence": exc.evidence}}}

    def _total_project_phase_b(self, merger, key, plan, session, bundle, action, captured) -> dict:
        try:
            if action == "declare_complete":
                snapshot = self._call_merger(merger, "declare_complete", key[0], key[1],
                                             declared_by=captured["declared_by"])
                return {"action": action, "status": "DECLARED",
                        "integration": self._dto_dict(snapshot)}
            if action == "set_expected_groups":
                snapshot = self._call_merger(merger, "set_expected_groups", key[0], key[1],
                                             captured["expected_groups"])
                return {"action": action, "status": "EXPECTED_GROUPS_SET",
                        "expected_groups": captured["expected_groups"],
                        "integration": self._dto_dict(snapshot)}
            if action == "run_qa_final":
                _emit_total_stage(
                    "total_merging",
                    "正在合入总工程并运行构建冒烟/接缝/L2 验收",
                    project_id=key[0],
                )
                report = self._call_merger(merger, "run_qa_final", key[0], key[1],
                                           triggered_by=captured["triggered_by"],
                                           session=session, bundle=bundle)
                report_dict = self._dto_dict(report)
                return {"action": action, "status": "PASSED" if report_dict.get("passed") else "FAILED",
                        "qa_final": {name: report_dict.get(name) for name in (
                            "passed", "release_eligible", "verification_mode", "head_commit",
                            "head_tree", "blocking_reasons", "release_blockers", "verified_at")}}
            if action == "accept_total":
                _emit_total_stage(
                    "total_merging",
                    "正在合入总工程并运行构建冒烟/接缝/L2 验收",
                    project_id=key[0],
                )
                delivery = self._call_merger(merger, "accept_total", key[0], key[1],
                                             approved_by=captured["approved_by"],
                                             audit_id=captured["audit_id"])
                return {"action": action, "status": "RELEASED",
                        "final_delivery": self._dto_dict(delivery)}
            # reject_total: record total-level rejection, then reopen groups
            # through the existing reject_release adjudication path.
            snapshot = self._call_merger(merger, "reject_total", key[0], key[1],
                                         rejected_by=captured["rejected_by"],
                                         reason=captured["reason"], audit_id=captured["audit_id"])
            payload = {"source": "total_acceptance", "reason": captured["reason"],
                       "evidence": captured.get("evidence"), "audit_id": captured["audit_id"]}
            # Explicit adjudication (rejected_task_ids/group_ids) reopens
            # only the named groups; downstream merged packages go DIRTY
            # on revision merge and clear by reverify, not re-production.
            # No explicit scope keeps the conservative full closure.
            scoped = bool(captured.get("rejected_task_ids")
                          or captured.get("rejected_group_ids"))
            snapshot_dict = self._dto_dict(snapshot)
            rework = self.reject_release(session, set(captured["rejected_tasks"]),
                                         captured["rejected_by"], captured["reason"], payload,
                                         scoped=scoped,
                                         integration_generation=snapshot_dict.get("rework_generation"))
            return {"action": action, "status": "REWORK",
                    "integration": snapshot_dict,
                    "rework": ({"rework_id": rework["rework_id"],
                                "affected_groups": rework["affected_groups"],
                                "task_ids": rework["task_ids"]} if rework else None)}
        except IntegrationError as exc:
            raise OrchestratorError(
                "ERR_EXEC_CONFLICT",
                self._integration_error_message(exc),
                self._integration_error_details(exc),
            ) from exc

    def _apply_total_group_result(self, db, key, plan, session, action, body, captured, result, written):
        require(plan is not None, "执行计划已变化，请刷新后重试。")
        group = plan["dispatched"].get(captured["group_id"])
        require(group is not None and group["candidate"]
                and group["candidate"]["package_sha256"] == captured["package_sha256"]
                and group["state_revision"] == captured["expected_revision"],
                "执行组已变化，请刷新后重试。")
        if not any(group["group_id"] in block["affected_groups"] for block in active_freezes(plan)):
            self._pin_upstream(group, self._confirmed_active(session, plan))
        before = progress(group)
        candidate = group["candidate"]
        summary = {"group_id": group["group_id"], "candidate_id": candidate["candidate_id"],
                   "package_sha256": candidate["package_sha256"], "status": result.get("status")}
        revision_bumped = False
        if action == "deliver":
            previous_marker = (group.get("delivery") or {}).get("v6_delivered_emitted_for")
            group["delivery"] = {**candidate, "status": "DELIVERED", "delivered_at": _svc().utc_now_iso(),
                                 "total_package_status": result.get("total_package_status") or "QUEUED",
                                 "total_submission": ("pending_merger_unavailable"
                                                      if result.get("status") == "PENDING_MERGER_UNAVAILABLE"
                                                      else "pending_machine_failure"
                                                      if result.get("machine_failure")
                                                      else "submitted")}
            if previous_marker:
                group["delivery"]["v6_delivered_emitted_for"] = previous_marker
            package = result.get("package") or {}
            if package.get("status") == "MERGED":
                # submit_package returns only the ref; pull the stored
                # receipt so a delegated audit receipt is not lost when
                # the package merged before this deliver call.
                merger = self._get_total_merger()
                stored = None
                if merger is not None and hasattr(merger, "package_receipt"):
                    stored = merger.package_receipt(
                        key[0], key[1], group["group_id"], candidate["package_sha256"]
                    )
                self._apply_merged_delivery(group, stored or package)
            if EVENT_TOTAL_PACKAGE_SUBMITTED not in written:
                self._emit(db, key, group, EVENT_TOTAL_PACKAGE_SUBMITTED,
                           {**summary, "pending_merger_unavailable":
                            result.get("status") == "PENDING_MERGER_UNAVAILABLE"},
                           source=TOTAL_EVENT_SOURCE,
                           actor=str(body.get("actor") or "human_director"))
        elif result.get("machine_failure"):
            delivery = group["delivery"]
            delivery["total_last_machine_failure"] = {**(result.get("failure") or {}),
                                                      "at": _svc().utc_now_iso()}
            if EVENT_TOTAL_MERGE_REJECTED not in written:
                self._emit(db, key, group, EVENT_TOTAL_MERGE_REJECTED,
                           {**summary, "machine_failure": True,
                            "code": (result.get("failure") or {}).get("code")},
                           source=TOTAL_EVENT_SOURCE, actor=TOTAL_EVENT_SOURCE)
        elif result.get("already_merged"):
            pass  # idempotent activate in auto mode
        else:
            revision_bumped = self._apply_total_receipt(
                db, key, plan, group, session, result.get("receipt") or {}, summary, written)
        # v6 delivered timing: legacy/refused at deliver, delegated only
        # after merge+receipt (see _emit_v6_delivered).  No-op otherwise.
        self._emit_v6_delivered(db, key, group, session)
        if not revision_bumped:
            group["state_revision"] += 1
        for row in progress(group):
            if row not in before:
                group["snapshot_seq"] += 1
                self._emit(db, key, group, "part_completed", {**row, "snapshot_seq": group["snapshot_seq"]})
        self._report_capacity(db, key, plan, self._capacity(db, session, plan), group, session=session)

    @staticmethod
    def _preserve_legacy_package_revision(group):
        # The merger overwrites merge_revision with its own revision counter.
        candidate = group.get("candidate") or {}
        if "merge_revision" in candidate:
            group["delivery"]["package_index_merge_revision"] = candidate["merge_revision"]

    def _apply_merged_delivery(self, group, receipt):
        self._preserve_legacy_package_revision(group)
        delivery = group["delivery"]
        for field in ("candidate_commit", "candidate_tree", "integration_base", "verification",
                      "tree_files", "managed_outputs", "check_version", "verification_mode",
                      "merge_revision", "merge_audit_receipt", "verification_evidence",
                      "delegation"):
            if receipt.get(field) is not None:
                delivery[field] = receipt[field]
        merged_at = receipt.get("merged_at") or _svc().utc_now_iso()
        delivery.update(status="MILESTONE_ACTIVE", milestone_id=group["checkpoint"],
                        merged_at=merged_at, accepted_at=merged_at, activated_at=merged_at,
                        total_package_status="MERGED", total_submission="submitted")
        delivery.pop("promotion_pending", None)
        delivery.pop("failure", None)

    def _last_delivered_lacked_receipt(self, db, key, group) -> bool:
        """True when the last emitted delivery for this package carried
        no merge_audit_receipt but the delivery now has one (receipt
        re-issue after manifest-binding repair): L2 pending payload is
        stale and must be refreshed by a re-emission."""
        delivery = group.get("delivery") or {}
        if (not delivery.get("merge_audit_receipt")
                or (delivery.get("delegation") or {}).get("receipt_status") == "remint_failed"):
            return False
        try:
            rows = db.execute(
                "SELECT event FROM execution_remote_outbox "
                "WHERE project_id=? AND spec_version=? ORDER BY seq DESC LIMIT 50",
                key).fetchall()
        except Exception:
            return False
        for (raw,) in rows:
            try:
                event = json.loads(raw)
            except Exception:
                continue
            if event.get("event_type") != "task_package_delivered":
                continue
            payload = event.get("payload") or {}
            if payload.get("group_id") != group.get("group_id"):
                continue
            if payload.get("package_sha256") != delivery.get("package_sha256"):
                return False
            return not payload.get("merge_audit_receipt")
        return False

    def _ensure_reminted_target(self, session, receipt):
        # Initial mint failure also skips TotalMerger's local delivery ref update.
        # A later group may already have advanced the ref. Never rewind it.
        git = self._get_total_merger(required=True)._git(session.project_id, session.spec_version)
        ref = "refs/heads/" + receipt["target_branch"]
        commit = receipt["git_commit_sha"]
        found, old = git._run_git(["rev-parse", "--verify", ref])
        if found:
            old = old.strip()
            if git._run_git(["merge-base", "--is-ancestor", commit, old])[0]:
                return
            if not git._run_git(["merge-base", "--is-ancestor", old, commit])[0]:
                raise ValueError(f"重铸回执的候选提交与目标分支 {ref} 已分叉")
        ok, detail = git._run_git(["update-ref", ref, commit, old if found else "0" * 40])
        if not ok:
            raise ValueError(f"重铸回执时更新本地目标分支失败: {detail}")

    def _emit_v6_delivered(self, db, key, group, session):
        """Emit task_package_delivered for a v6 group, once per package.

        Legacy/refused groups emit at deliver time. Delegated groups emit
        after merge with the audit receipt and evidence, or with details
        of the receipt error for L2 to handle.
        The event lands in execution_events and, when a remote channel
        owns the key, in the remote outbox (ROUTES execution ->
        task_package_delivered); the receipt is also on
        group.delivery in the snapshot.  Non-v6 groups never emit here
        (legacy total-merger flow unchanged).
        """
        v6 = group.get("v6")
        delivery = group.get("delivery") or {}
        if not v6 or not delivery:
            return False
        from .total_adapter import is_delegated, validate_merge_audit_receipt
        # Config may have been fixed between dispatch and merge.
        from .total_adapter import resolve_delegation
        policy = resolve_delegation(v6, self.delegation_target_branch)
        delegated = is_delegated({**v6, "delegation": policy})
        marker = delivery.get("v6_delivered_emitted_for")
        if marker == delivery.get("package_sha256") and not (
                delegated
                and ((delivery.get("delegation") or {}).get("receipt_status")
                     == "invalid_not_emitted"
                     or self._last_delivered_lacked_receipt(db, key, group))):
            # Already emitted with a valid receipt.  An invalid-receipt
            # emission may be re-emitted once the receipt is re-minted
            # (manifest-binding repair below); L2 deduplicates by
            # candidate/package identity.
            return False
        payload = {**delivery, "delegation": {
            "effective_mode": policy.get("effective_mode"),
            "target_branch": policy.get("target_branch"),
            "directive_target_branch": policy.get("directive_target_branch"),
            "refused": bool(policy.get("refused")),
            "refusal_code": policy.get("refusal_code"),
            "refusal_reason": policy.get("refusal_reason"),
        }}
        if delegated:
            receipt = delivery.get("merge_audit_receipt")
            evidence = delivery.get("verification_evidence")
            if delivery.get("status") != "MILESTONE_ACTIVE":
                return False  # wait for merge; red self-check -> REWORK, no delivery
            merged_tree_files: dict = {}
            merged_commit = str(delivery.get("candidate_commit") or "").strip()
            if merged_commit:
                try:
                    merger = self._get_total_merger()
                    if merger is not None and hasattr(merger, "_git"):
                        from .total_verify import tree_files_of_commit

                        merged_tree_files = tree_files_of_commit(
                            merger._git(session.project_id, session.spec_version),
                            merged_commit,
                        )
                except Exception:
                    merged_tree_files = {}
            if not merged_tree_files:
                raw_delivery_tf = delivery.get("tree_files")
                if isinstance(raw_delivery_tf, dict):
                    merged_tree_files = {
                        str(path): str(sha)
                        for path, sha in raw_delivery_tf.items()
                        if isinstance(path, str) and path
                        and isinstance(sha, str) and sha
                    }
            raw_managed = delivery.get("managed_outputs")
            if isinstance(raw_managed, dict):
                managed_outputs_list = sorted(
                    str(path) for path in raw_managed.keys() if str(path)
                )
            elif isinstance(raw_managed, (list, tuple, set)):
                managed_outputs_list = sorted(
                    {str(path) for path in raw_managed if str(path)}
                )
            else:
                managed_outputs_list = []
            if merged_tree_files:
                delivery["tree_files"] = dict(merged_tree_files)
            if managed_outputs_list:
                delivery["managed_outputs"] = list(managed_outputs_list)
            audit = validate_merge_audit_receipt(
                receipt, evidence, group_id=group["group_id"],
                authorization_id=group["manifest"]["authorization_id"],
                revision_seq=group["manifest"]["revision_seq"],
                task_ids=sorted({item["source_task_id"] for item in group["items"].values()}),
                candidate_id=delivery.get("candidate_id"),
                manifest_sha256=delivery.get("manifest_sha256"),
                target_branch=policy["target_branch"],
            )
            resend = bool(delivery.get("receipt_resend_requested_at"))
            manifest_drift = (
                isinstance(receipt, dict) and isinstance(evidence, dict)
                and audit["errors"] == ["artifact_manifest_sha256 与交付 manifest_sha256 不一致"]
                and delivery.get("manifest_sha256")
            )
            # Only an explicit resend may repair failures beyond manifest drift.
            if not audit["valid"] and (resend or manifest_drift):
                from .total_adapter import build_merge_audit_receipt
                try:
                    if not isinstance(evidence, dict):
                        raise ValueError("verification_evidence 缺失或格式错误")
                    receipt = build_merge_audit_receipt(
                        v6={**v6, "delegation": policy,
                            "authorization_id": group["manifest"]["authorization_id"],
                            "revision_seq": group["manifest"]["revision_seq"],
                            "artifact_manifest_sha256": delivery.get("manifest_sha256")},
                        group_id=group["group_id"],
                        candidate_id=delivery.get("candidate_id"),
                        task_ids=sorted({item["source_task_id"]
                                         for item in group["items"].values()}),
                        integration_base=delivery.get("integration_base") or "",
                        git_commit_sha=delivery.get("candidate_commit") or "",
                        git_tree_sha=delivery.get("candidate_tree") or "",
                        merged_at=delivery.get("merged_at") or _svc().utc_now_iso(),
                        verification_evidence=evidence,
                        tree_files=merged_tree_files,
                        managed_outputs=managed_outputs_list,
                    )
                    audit = validate_merge_audit_receipt(
                        receipt, evidence, group_id=group["group_id"],
                        authorization_id=group["manifest"]["authorization_id"],
                        revision_seq=group["manifest"]["revision_seq"],
                        task_ids=sorted({item["source_task_id"]
                                         for item in group["items"].values()}),
                        candidate_id=delivery.get("candidate_id"),
                        manifest_sha256=delivery.get("manifest_sha256"),
                        target_branch=policy["target_branch"],
                    )
                    if audit["valid"]:
                        if resend and not delivery.get("merge_audit_receipt"):
                            self._ensure_reminted_target(session, receipt)
                        delivery["merge_audit_receipt"] = receipt
                        delivery.pop("v6_delivered_emitted_for", None)
                        delivery["delegation"] = {
                            **(delivery.get("delegation") or {}),
                            "receipt_status": "generated",
                            "receipt_reminted": "manifest_binding" if manifest_drift else "resend",
                        }
                except ValueError as exc:
                    if resend:
                        audit = {"valid": False, "errors": [str(exc) or "回执重铸失败"]}
            if not audit["valid"]:
                # Let L2 issue a technical rejection or use its configured legacy E8 gate.
                payload.pop("merge_audit_receipt", None)
                payload.pop("verification_evidence", None)
                payload["delegation"]["receipt_status"] = "remint_failed" if resend else "invalid_not_emitted"
                merge_policy = delivery.get("delegation") or {}
                receipt_error = merge_policy.get("receipt_error")
                payload["delegation"]["receipt_errors"] = [receipt_error] if receipt_error and not resend else audit["errors"]
            else:
                # Align the receipt sent to L2 with the real post-merge commit
                # tree hashes + managed-output list (never pre-merge artifact
                # hashes such as game/package.json before harness injection).
                receipt = {
                    **receipt,
                    "tree_files": dict(merged_tree_files),
                    "managed_outputs": list(managed_outputs_list),
                }
                delivery["merge_audit_receipt"] = receipt
                payload["merge_audit_receipt"] = receipt
                payload["verification_evidence"] = evidence
                payload["delegation"]["receipt_status"] = "generated"
                if (delivery.get("delegation") or {}).get("receipt_reminted"):
                    payload["delegation"]["receipt_reminted"] = \
                        delivery["delegation"]["receipt_reminted"]
        else:
            payload.pop("merge_audit_receipt", None)
            payload.pop("verification_evidence", None)
            payload["delegation"]["receipt_status"] = "none_legacy_e8"
        payload.pop("v6_delivered_emitted_for", None)
        pending_ccrs = self._pending_criteria_changes(group)
        if pending_ccrs:
            payload["pending_criteria_changes"] = pending_ccrs
        attachment = None
        if self.remote_role(session):
            raw_artifacts = {tid: item["versions"][-1]
                             for tid, item in group["items"].items() if item.get("versions")}
            if getattr(self.remote, "blob_store", None) is not None:
                raw_artifacts = _svc().externalize_package_artifacts(
                    {"items": raw_artifacts},
                    self.remote.blob_store,
                    force_external=bool(getattr(self.remote, "shared_blob_mode", False)),
                )["items"]
            attachment = {"artifacts": raw_artifacts}
        self._emit(db, key, group, "task_package_delivered", payload,
                   actor="human_director", attachment=attachment)
        delivery["v6_delivered_emitted_for"] = delivery.get("package_sha256")
        delivery["delegation"] = payload["delegation"]
        return True

    def _apply_total_receipt(self, db, key, plan, group, session, receipt, summary, written) -> bool:
        """Project a MergeReceipt onto delivery; True if revision already bumped."""
        delivery = group["delivery"]
        status = str(receipt.get("status") or "")
        self._preserve_legacy_package_revision(group)
        for field in ("candidate_commit", "candidate_tree", "integration_base", "verification",
                      "tree_files", "managed_outputs", "check_version", "verification_mode",
                      "merge_revision", "merge_audit_receipt", "verification_evidence",
                      "delegation"):
            if receipt.get(field) is not None:
                delivery[field] = receipt[field]
        delivery["total_package_status"] = status
        delivery["total_submission"] = "submitted"
        if status == "MERGED":
            self._apply_merged_delivery(group, receipt)
            if EVENT_TOTAL_MERGE_VERIFIED not in written:
                self._emit(db, key, group, EVENT_TOTAL_MERGE_VERIFIED, summary,
                           source=TOTAL_EVENT_SOURCE, actor=TOTAL_EVENT_SOURCE)
            if EVENT_TOTAL_PACKAGE_MERGED not in written:
                self._emit(db, key, group, EVENT_TOTAL_PACKAGE_MERGED,
                           {**summary, "candidate_commit": delivery.get("candidate_commit")},
                           source=TOTAL_EVENT_SOURCE, actor=TOTAL_EVENT_SOURCE)
            return False
        if receipt.get("promotion_pending") or (status == "VERIFYING"
                                               and receipt.get("verdict") == "TECH_ACCEPTED"):
            delivery.update(status="TECH_ACCEPTED",
                            promotion_pending={"kind": "total_merge",
                                               "candidate_commit": delivery.get("candidate_commit"),
                                               "integration_base": delivery.get("integration_base"),
                                               "requested_at": _svc().utc_now_iso()})
            delivery.pop("failure", None)
            if EVENT_TOTAL_MERGE_VERIFIED not in written:
                self._emit(db, key, group, EVENT_TOTAL_MERGE_VERIFIED,
                           {**summary, "promotion_pending": True},
                           source=TOTAL_EVENT_SOURCE, actor=TOTAL_EVENT_SOURCE)
            return False
        failure = receipt.get("failure") or {"code": "TOTAL_MERGE_REJECTED", "detail": "", "evidence": {}}
        if isinstance(failure, dict):
            failure = {"code": str(failure.get("code") or "TOTAL_MERGE_REJECTED"),
                       "detail": str(failure.get("detail") or ""),
                       "evidence": failure.get("evidence") or {}}
        delivery.update(status="TECH_REJECTED", failure=failure, rejected_at=_svc().utc_now_iso())
        delivery.pop("promotion_pending", None)
        group["last_total_rejection"] = {"status": status, "failure": failure,
                                         "package_sha256": delivery["package_sha256"],
                                         "rejected_at": delivery["rejected_at"]}
        try:
            ledger_entry = total_rejection_constraint_entry(failure)
            _append_rework_ledger_round(group, **ledger_entry)
            candidate_items = (group.get("candidate") or {}).get("items") or {}
            if len(candidate_items) == 1:
                only_tid = next(iter(candidate_items))
                only_item = (group.get("items") or {}).get(only_tid)
                if isinstance(only_item, dict):
                    _append_rework_ledger_round(only_item, **ledger_entry)
        except Exception:
            logger.exception("append total rejection constraint ledger failed")
        if EVENT_TOTAL_MERGE_REJECTED not in written:
            self._emit(db, key, group, EVENT_TOTAL_MERGE_REJECTED,
                       {**summary, "code": failure["code"]},
                       source=TOTAL_EVENT_SOURCE, actor=TOTAL_EVENT_SOURCE)
        if status == "SUSPENDED_REQ_DEFECT":
            # Requirement defect: suspend and escalate to god (lower the bar /
            # abandon).  No CR, no automatic adjudication of producers.
            evidence = failure.get("evidence") if isinstance(failure.get("evidence"), dict) else {}
            delivery["requirement_defects"] = evidence.get("requirement_defects") or evidence
            return False
        # Artifact-class rejection: automatic adjudication proposal reusing
        # the _rework_action mechanism (confidence >= 0.6 auto, else god).
        proposal = self._total_rework_proposal(group, receipt, failure)
        self._rework_action(db, key, plan, group, session, "total_reject", proposal)
        return True

    def _total_rework_proposal(self, group, receipt, failure) -> dict:
        catalog = _svc().evidence_catalog(group)
        candidate_items = group["candidate"]["items"]
        refs: list = []

        def collect(value, depth=0):
            if depth > 6 or len(refs) >= 60:
                return
            if isinstance(value, dict):
                for name, item in value.items():
                    if name in {"l1_reports", "l2_reports", "l1_report", "l2_report",
                                "integ_l1", "check_records",
                                "cross_scope_upstream_findings",
                                "upstream_observations"}:
                        continue  # nested reports / cross-scope upstream audit are not current-group rework targets
                    if name in {"path", "file", "check_id", "evidence_ref", "ref",
                                "task_id", "item_id", "suspect_upstream_task_id",
                                "failing_symbol_or_path"} \
                        and isinstance(item, str) and item:
                        refs.append(item)
                    elif name in {"paths", "files", "check_ids", "evidence_refs", "failed_checks",
                                  "failed_task_ids", "failed_items"} \
                            and isinstance(item, list):
                        refs.extend(ref for ref in item if isinstance(ref, str) and ref)
                    else:
                        collect(item, depth + 1)
            elif isinstance(value, list):
                for item in value:
                    # 仅采集失败项的归责线索；PASS 项也会带 task_id，若一并收集会
                    # 让多个 item scope 并存，提案退化为 ASK_GOD 并卡死自动返工。
                    if isinstance(item, dict):
                        finding = item.get("finding")
                        result = item.get("result")
                        found_result = finding.get("result") if isinstance(finding, dict) else None
                        if str(result or "").strip().upper() in {"PASS", "PASSED", "OK"}:
                            continue
                        if str(found_result or "").strip().upper() in {"PASS", "PASSED", "OK"}:
                            continue
                    collect(item, depth + 1)

        collect(failure.get("evidence") or {})
        for check in receipt.get("verification") or []:
            if isinstance(check, dict) and str(check.get("result") or "").upper() in {"FAIL", "FAILED", "REJECTED"}:
                collect(check)
        mapped = []
        for ref in dict.fromkeys(refs):
            norm_ref = _normalize_total_rework_ref(ref)
            lookup_keys = [key for key in (norm_ref, ref) if key]
            catalog_hit = next(
                (key for key in dict.fromkeys(lookup_keys) if key in catalog),
                None,
            )
            if catalog_hit is not None:
                mapped.append((ref, catalog[catalog_hit]))
            elif ref in candidate_items:
                mapped.append((ref, ("item", ref)))
            elif "/generated/" in ref or ref.endswith("module_binding.json") or ref == ".se-total.json":
                mapped.append((ref, (TOTAL_MERGE_SCOPE, None)))
        detail_text = str(failure.get("detail") or "")
        if not mapped and detail_text:
            for tid in candidate_items:
                if f"[{tid}]" in detail_text:
                    mapped.append((tid, ("item", tid)))
        scopes = {(scope, task_id) for _ref, (scope, task_id) in mapped}
        item_scopes = {s for s in scopes if s[0] == "item"}
        if len(item_scopes) == 1 and scopes - item_scopes <= {(TOTAL_MERGE_SCOPE, None)}:
            scopes = item_scopes
        code = str(failure.get("code") or "")
        single_item_tid = None
        if len(candidate_items) == 1:
            single_item_tid = next(iter(candidate_items))
        if not scopes and single_item_tid is not None:
            # A single-task group (e.g. the dedicated INTEG-RUNTIME group) has
            # only one reworkable target: when the failure evidence carries no
            # whitelisted path/task attribution (build smoke, real entry, build
            # overwrite, or L2 QA text-only failures), attribute it to that
            # sole task instead of stalling at 0.4 / ASK_GOD.
            scope, task_id = "item", single_item_tid
            evidence = mapped[0][0] if mapped else (refs[0] if refs else (code or None))
            confidence = 0.85
        elif len(scopes) == 1:
            scope, task_id = next(iter(scopes))
            evidence = next(ref for ref, target in mapped if target == (scope, task_id))
            confidence = 0.95
        elif not scopes and ("BINDING" in code or "GENERATED" in code):
            scope, task_id, evidence, confidence = TOTAL_MERGE_SCOPE, None, "PACKAGE.BINDINGS.v1", 0.8
        else:
            scope, task_id = None, None
            evidence = mapped[0][0] if mapped else (refs[0] if refs else code or None)
            confidence = 0.4
        reason = (failure.get("detail") or code or "总合流验证未通过").strip()[:4096]
        return {
            "expected_revision": group["state_revision"],
            "reason": reason or "总合流验证未通过",
            "candidate_id": group["candidate"]["candidate_id"],
            "package_sha256": group["candidate"]["package_sha256"],
            "scope": scope,
            "target_task_id": task_id,
            "evidence": evidence[:512] if isinstance(evidence, str) else None,
            "confidence": confidence,
            "failure_code": code,
            "actor": "deterministic_mock",
        }

    def _record_qa_final_rework_checklists(self, plan, captured, result):
        """Persist the QA-FINAL rework checklist on every reopened item.

        Called for ``reject_total`` in phase C after ``reject_release`` has
        reopened the affected groups. The checklist lives in its own field
        (``qa_final_rework_checklist``) so later single-group rejection
        feedback overwrites and L2 re-authorizations cannot erase it.
        """
        dispatched = (plan or {}).get("dispatched")
        if not isinstance(dispatched, dict) or not dispatched:
            return
        integration = result.get("integration") if isinstance(result, dict) else None
        integration = integration if isinstance(integration, dict) else {}
        qa = integration.get("qa_final") if isinstance(integration.get("qa_final"), dict) else {}
        if not qa and isinstance(result, dict) and isinstance(result.get("qa_final"), dict):
            qa = result["qa_final"]
        raw_findings = qa.get("l2_findings") if isinstance(qa.get("l2_findings"), list) else []
        release_gate_error = qa.get("release_gate_error")
        if not release_gate_error:
            qa_report = integration.get("qa_final_report")
            if isinstance(qa_report, dict):
                release_gate_error = qa_report.get("release_gate_error")
        if not release_gate_error and isinstance(result, dict):
            result_qa = result.get("qa_final")
            if isinstance(result_qa, dict):
                release_gate_error = result_qa.get("release_gate_error")
            if not release_gate_error:
                release_gate_error = result.get("release_gate_error")
        rework = result.get("rework") if isinstance(result, dict) else None
        rework = rework if isinstance(rework, dict) else {}
        generation = integration.get("rework_generation")
        if type(generation) is not int:
            generation = rework.get("rework_generation")
        if type(generation) is not int:
            generation = (plan or {}).get("rework_generation")
        reason = str(captured.get("reason") or "").strip()
        if not reason:
            reason = str(rework.get("note") or "").strip()
        affected_groups = {
            str(gid) for gid in (rework.get("affected_groups") or []) if str(gid)
        }
        affected_ids = {
            str(tid) for tid in (rework.get("task_ids") or []) if str(tid)
        } | {
            str(tid) for tid in (captured.get("rejected_tasks") or []) if str(tid)
        }
        for gid, group in dispatched.items():
            if not isinstance(group, dict):
                continue
            if affected_groups and str(gid) not in affected_groups:
                continue
            items = group.get("items") if isinstance(group.get("items"), dict) else {}
            source_ids = {
                str(item.get("source_task_id") or item.get("task_id") or tid)
                for tid, item in items.items()
                if isinstance(item, dict)
            }
            group_findings = []
            for finding in raw_findings:
                if not isinstance(finding, dict):
                    continue
                if str(finding.get("group_id") or "") == str(gid):
                    group_findings.append(finding)
                elif (
                    not finding.get("group_id")
                    and str(finding.get("suspect_upstream_task_id") or "") in source_ids
                ):
                    group_findings.append(finding)
            targets = []
            for tid, item in items.items():
                if not isinstance(item, dict):
                    continue
                if item.get("state") in {"WAITING_DISPOSITION", "ABANDONED"}:
                    continue
                source_id = str(item.get("source_task_id") or item.get("task_id") or tid)
                if (
                    not affected_ids
                    or str(tid) in affected_ids
                    or source_id in affected_ids
                ):
                    targets.append(item)
            if not targets:
                continue
            checklist = build_qa_final_rework_checklist(
                gid,
                generation,
                reason,
                group_findings,
                release_gate_error=release_gate_error,
            )
            qa_summary = _summarize_rework_failure({
                "code": "QA_FINAL_REJECT",
                "detail": reason,
                "evidence": {
                    "l2_findings": group_findings,
                    "release_gate_error": release_gate_error,
                },
            })
            ledger_entry = {
                "kind": "qa_final",
                "failure_category": qa_summary.get("failure_category")
                or "QA_FINAL_REJECT",
                "failed_tests": qa_summary.get("failed_tests") or [],
                "passed_tests": qa_summary.get("passed_tests") or [],
                "assertion_summary": (
                    qa_summary.get("assertion_summary") or reason or ""
                ),
            }
            for item in targets:
                item["qa_final_rework_checklist"] = copy.deepcopy(checklist)
                _append_rework_ledger_round(
                    item,
                    round_no=generation if type(generation) is int else None,
                    **ledger_entry,
                )

    @staticmethod
    def _clear_qa_final_rework_checklists(plan):
        """Drop persisted QA-FINAL checklists once a fresh QA-FINAL passes."""
        dispatched = (plan or {}).get("dispatched")
        if not isinstance(dispatched, dict):
            return
        for group in dispatched.values():
            if not isinstance(group, dict):
                continue
            items = group.get("items")
            if not isinstance(items, dict):
                continue
            for item in items.values():
                if isinstance(item, dict):
                    item.pop("qa_final_rework_checklist", None)

    def _apply_total_project_result(self, db, key, plan, action, captured, result, written):
        event_by_action = {
            "declare_complete": EVENT_TOTAL_COMPLETION_DECLARED,
            "run_qa_final": EVENT_QA_FINAL_COMPLETED,
            "accept_total": EVENT_TOTAL_ACCEPTED,
            "reject_total": EVENT_TOTAL_REJECTED,
        }
        event_type = event_by_action.get(action)
        actor = (captured.get("declared_by") or captured.get("approved_by")
                 or captured.get("rejected_by") or captured.get("triggered_by")
                 or captured.get("actor") or "human_director")
        if action == "set_expected_groups":
            self._emit(db, key, None, "total_expected_groups_set",
                       {"expected_groups": captured.get("expected_groups")},
                       source=TOTAL_EVENT_SOURCE, actor=actor)
        elif event_type and event_type not in written:
            payload = {"status": result.get("status")}
            if action == "reject_total":
                payload.update(reason=captured.get("reason"), audit_id=captured.get("audit_id"))
            if action == "accept_total":
                payload.update(audit_id=captured.get("audit_id"))
            self._emit(db, key, None, event_type, payload,
                       source=TOTAL_EVENT_SOURCE, actor=actor)
        if action == "reject_total":
            self._record_qa_final_rework_checklists(plan, captured, result)
        elif action == "run_qa_final":
            qa_result = result.get("qa_final") if isinstance(result, dict) else None
            if (
                (isinstance(qa_result, dict) and qa_result.get("passed") is True)
                or (isinstance(result, dict) and result.get("status") == "PASSED")
            ):
                self._clear_qa_final_rework_checklists(plan)
        if (event_type and self.remote and self.remote.role == "execution"
                and self._remote_owns_key(key)
                and not getattr(self.remote, "http_bridge", False)):
            published = (plan or {}).get("published_plan") or {}
            if ((published.get("acceptance") or {}).get("acceptance_basis") or {}).get("acceptance_contract"):
                projection = self._integration_projection(db, key)
                if not projection.get("available") or projection.get("projection_error"):
                    raise OrchestratorError("ERR_EXEC_CONFLICT", "无法生成总工程对账回执，请重试命令。")
                serial = db.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM execution_events").fetchone()[0]
                groups = {
                    gid: {"delivery": {field: group["delivery"].get(field)
                                       for field in ("status", "package_sha256")} if group.get("delivery") else None,
                          "blockers": blockers(group),
                          "manifest": {"authorization_id": group["manifest"]["authorization_id"]},
                          "release_rework_receipt": group.get("release_rework_receipt")}
                    for gid, group in plan["dispatched"].items()
                }
                # The plan and candidate evidence are independently checked by L2.
                self._emit(db, key, None, "execution_integration_receipt", {
                    "serial": serial, "project_id": key[0], "spec_version": key[1],
                    "plan": {"graph_sha256": published["plan_sha256"]},
                    "integration": projection, "groups": groups,
                })
