"""Internal shared helpers, constants, and facade lookup for ``orchestrator.engine``."""

from __future__ import annotations

from functools import wraps
import logging
from pathlib import Path
import sys
from typing import Any, Dict, Iterable, List, Optional, Set

from se_contracts.hashing import stable_json_sha256
from se_contracts.schemas import HandoffBundle, OrchestratorError, TaskStatus


def _eng():
    """Return the ``orchestrator.engine`` facade module dynamically for monkeypatch safety."""
    mod = sys.modules.get("orchestrator.engine")
    if mod is not None:
        return mod
    import orchestrator.engine as engine_mod
    return engine_mod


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


def is_l3_reject_total_rework(record: Any) -> bool:
    """Whether a dispatched record is a pending l3_reject_total rework group.

    A mixed group can contain both rejected tasks and already-approved
    ``SUCCEEDED`` siblings; callers use this predicate to treat the record as a
    re-dispatch candidate rather than requiring every sibling to be retryable.
    """
    if not isinstance(record, dict):
        return False
    if str(record.get("status") or "") != "REWORK_REQUESTED":
        return False
    rework = record.get("rework") if isinstance(record.get("rework"), dict) else {}
    return rework.get("source") == "l3_reject_total" or bool(record.get("rework_task_ids"))


def heal_pending_rework_tasks(
    session: Any,
    dispatched: Dict[str, Any],
    group_ids: Optional[Iterable[str]] = None,
) -> Dict[str, List[str]]:
    """Normalize named rework tasks back to READY for pending rework groups.

    ``reject_total`` rework tasks may be left in stale states (``FAILED`` from
    older code, ``RUNNING``/``WAITING_VERIFY``/``SUCCEEDED`` from a previously
    dispatched group whose receipt was revoked) and block readiness.  Only tasks
    explicitly named by the group's ``rework_task_ids`` (or its
    ``rework.task_ids``) are normalized; approved siblings and unrelated tasks
    are untouched.
    """
    changed: Dict[str, List[str]] = {}
    if not isinstance(dispatched, dict):
        return changed
    tasks = getattr(session, "tasks", None) or {}
    if not isinstance(tasks, dict):
        return changed
    stale_states = {
        TaskStatus.FAILED,
        TaskStatus.RUNNING,
        TaskStatus.WAITING_VERIFY,
        TaskStatus.PENDING,
        TaskStatus.SUCCEEDED,
        TaskStatus.BLOCKED,
        TaskStatus.WAITING_DECISION,
    }
    wanted = {str(g) for g in group_ids} if group_ids is not None else None
    for gid, rec in dispatched.items():
        if not isinstance(rec, dict):
            continue
        if wanted is not None and str(gid) not in wanted:
            continue
        if not is_l3_reject_total_rework(rec):
            continue
        rework = rec.get("rework") if isinstance(rec.get("rework"), dict) else {}
        rework_ids = [str(t) for t in (rec.get("rework_task_ids") or []) if str(t)]
        if not rework_ids:
            rework_ids = [str(t) for t in (rework.get("task_ids") or []) if str(t)]
        healed: List[str] = []
        for tid in rework_ids:
            task = tasks.get(tid)
            if task is not None and getattr(task, "state", None) in stale_states:
                task.state = TaskStatus.READY
                healed.append(tid)
        if healed:
            changed[str(gid)] = healed
    return changed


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
        previous = str(rec.get("status") or "")
        is_rejected_resend = bool(binding) and previous == "DISPATCH_REJECTED"
        if binding:
            if any(scope.get(k) != v for k, v in binding.items()):
                continue
            if not str(scope.get("rework_id") or "").strip():
                continue
            scope_gen = scope.get("rework_generation")
            if type(scope_gen) is not int:
                continue
            if generation is not None and scope_gen != generation:
                continue
            last_meta = (
                rec.get("last_delivery_meta")
                if isinstance(rec.get("last_delivery_meta"), dict)
                else {}
            )
            delivery_meta = (
                rec.get("delivery_meta")
                if isinstance(rec.get("delivery_meta"), dict)
                else {}
            )
            scope_auth = str(scope.get("authorization_id") or "")
            if is_rejected_resend:
                # A failed re-dispatch never landed at L3, so L2 overwrote its
                # authorization_id with the rejected one while L3 still holds the
                # revocation receipt for the previously accepted auth.  The
                # receipt is bound to the current plan/basis + valid rework id
                # and generation, so accept it and remember which auth L3 honors.
                if not scope_auth:
                    continue
                accepted_refs = {
                    str(v) for v in (
                        rec.get("accepted_authorization_id"),
                        rec.get("rework_previous_authorization_id"),
                        last_meta.get("authorization_id"),
                    ) if v
                }
                if accepted_refs and scope_auth not in accepted_refs:
                    continue
                meta_pkg = (
                    last_meta.get("package_sha256")
                    or delivery_meta.get("package_sha256")
                )
                revoked_pkg = scope.get("revoked_package_sha256")
                if meta_pkg and revoked_pkg and meta_pkg != revoked_pkg:
                    continue
            else:
                allowed_auths = {
                    str(v) for v in (
                        rec.get("authorization_id"),
                        rec.get("accepted_authorization_id"),
                        rec.get("rework_previous_authorization_id"),
                        last_meta.get("authorization_id"),
                    ) if v
                }
                if scope_auth not in allowed_auths:
                    continue
                if not scope.get("revoked_package_sha256"):
                    continue
                meta_pkg = (
                    delivery_meta.get("package_sha256")
                    or last_meta.get("package_sha256")
                )
                if scope.get("revoked_package_sha256") != meta_pkg:
                    continue
        blockers = [str(b) for b in (grp.get("blockers") or []) if str(b)]
        scope_ids = [str(t) for t in (scope.get("task_ids") or []) if str(t)]
        task_ids = [t for t in scope_ids if t in blockers]
        if not blockers or not task_ids:
            continue
        if binding and not set(task_ids) <= set(rec.get("task_ids") or []):
            continue
        if not is_rejected_resend and previous not in REWORK_SYNC_SOURCE_STATUSES:
            continue
        synced_generation = rec.get("rework_synced_generation")
        if generation is not None and type(synced_generation) is int \
                and synced_generation >= generation:
            continue
        rec["status"] = "REWORK_REQUESTED"
        rec["rework_task_ids"] = task_ids
        rec.pop("pending_event", None)
        rework_entry = {
            "source": "l3_reject_total",
            "integration_state": integration_state,
            "rework_generation": generation,
            "task_ids": list(task_ids),
            "previous_status": previous,
            "synced_at": synced_at,
            **({"release_rework_id": scope["rework_id"]} if binding else {}),
        }
        if binding and str(scope.get("authorization_id") or ""):
            # Remember the authorization L3 actually accepted (the revocation
            # receipt binds it) so the next E1 rework_directive carries the
            # previous_authorization_id L3 validates.
            rework_entry["previous_authorization_id"] = scope["authorization_id"]
            rec["rework_previous_authorization_id"] = scope["authorization_id"]
        rec["rework"] = rework_entry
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
