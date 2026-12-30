"""Shared constants, guarded L1/replay helpers, E8 feedback extractors, and status projections for ExecutionService."""

from __future__ import annotations

import base64
import json
import logging
import re
from typing import Optional

from se_contracts.hashing import stable_json_sha256
from se_contracts.schemas import OrchestratorError, ProjectState, TaskKind, TaskStatus

from .ai import MAX_CALL_TIMEOUT
from .artifacts import artifact_bytes, is_text_path
from ._service_prompts import _svc

#: 领取租约必须覆盖「生产模型调用 + 验收模型调用」的最坏耗时，
#: 否则 submit 在模型返回后复核 claim 时会误报「领取凭证已过期」。
CLAIM_SECONDS = max(720, MAX_CALL_TIMEOUT * 2 + 60)
MUTABLE_PROJECT_STATES = {ProjectState.RUNNING, ProjectState.PAUSED, ProjectState.AWAITING_RELEASE}
logger = logging.getLogger("execution_plane.service")
#: Project-level total-merger command actions (scheme §7).  These are human /
#: execution-side operations; they are never granted to the orchestrator
#: remote role (entry point undecided, permission table unchanged there).
TOTAL_ACTIONS = frozenset(
    {"declare_complete", "run_qa_final", "accept_total", "reject_total", "set_expected_groups"}
)
#: Raised (not in-band) merger errors that must surface as command conflicts
#: rather than tech-rejections with rework adjudication.
TOTAL_RAISED_CONFLICT_CODES = frozenset(
    {"TOTAL_STATE_CONFLICT", "TOTAL_PACKAGE_NOT_FOUND", "INTEGRATION_OWNER_DISABLED",
     "TOTAL_NOT_COMPLETE", "TOTAL_DIRTY_PACKAGES", "TOTAL_QA_FINAL_NOT_PASSED",
     "TOTAL_MOCK_NOT_RELEASABLE", "TOTAL_QA_CONFIG_UNAVAILABLE"}
)


def require(condition, message):
    if not condition:
        raise OrchestratorError("ERR_EXEC_CONFLICT", message)



def run_level1_checks_guarded(
    session,
    bundle,
    task,
    manifest,
    workdir,
    changed_files,
    *,
    is_mock_mode: bool,
    published_plan=None,
):
    """Run L1 checks and turn deterministic-checker crashes into structured retryable errors.

    ``TypeError: unhashable type: 'dict'`` 这类异常来自检查器自身（模型把 ``inputs`` 写成
    对象数组触发，real-e2e 证据 346），不是可读的验收结论：必须包成 ``OrchestratorError``
    并带 ``details.reason=l1_check_internal_error``，让上层记录清楚且允许重试，
    而不是冒泡成 ``error_code=TypeError`` 的裸异常。
    """
    try:
        from se_contracts.acceptance_contract import frozen_numeric_grounding_mode

        return _svc().run_level1_checks(
            session,
            bundle,
            task,
            manifest,
            workdir,
            changed_files,
            is_mock_mode=is_mock_mode,
            numeric_grounding_mode=frozen_numeric_grounding_mode(published_plan),
        )
    except OrchestratorError:
        raise
    except Exception as exc:  # 确定性检查内部错误：不掩盖，但必须结构化
        logger.warning(
            "L1 check internal error [project=%s task=%s mock=%s]: %s: %s",
            getattr(session, "project_id", ""),
            getattr(task, "task_id", ""),
            is_mock_mode,
            type(exc).__name__,
            exc,
        )
        raise OrchestratorError(
            "ERR_EXEC_L1_INTERNAL",
            f"L1 确定性检查内部错误（{type(exc).__name__}）：{exc}",
            {
                "reason": "l1_check_internal_error",
                "retryable": True,
                "task_id": getattr(task, "task_id", ""),
                "check_phase": "level1",
                "is_mock_mode": is_mock_mode,
                "error_type": type(exc).__name__,
                "error_message": str(exc)[:500],
                "changed_files": list(changed_files)[:50],
            },
        ) from exc


def _stage_sys_scenarios(session, bundle, task, root, *, published_plan=None, require_approved=False):
    """Stage the plan's immutable scenarios in the L1 sandbox."""
    if task.kind != TaskKind.SYS or not task.req_id:
        return []
    if require_approved or _svc().approved_scenario_files(published_plan) is not None:
        approved = _svc().require_frozen_context(published_plan, session, bundle)
        _svc().stage_approved_scenarios(root, approved, [task.req_id])
        return _svc().load_scenarios_from_dir(root, task.req_id)
    req = next((r for r in bundle.system_requirements.stage_deliverables
                if r.req_id == task.req_id), None)
    if req is None:
        return []
    scenarios, _ = _svc().author_scenarios_for_sys(
        bundle, req, _svc().sys_contract_for_checks(session, bundle), root)
    return scenarios


def stage_l1_replay_harness(session, task, workdir) -> Optional[str]:
    """L3 生产沙箱的 SYS 任务：把权威回放器补进本次一次性工作目录。

    SYS 写域只有 ``game/src/systems/<req>/``，生产沙箱里不存在 ``game/tools/scenario_replay.mjs``；
    真实口径的 L1 回放会因此永远「找不到脚本」。这里补齐的是 E8 也会注入的同一份权威模板，
    语义不变、只写进一次性 sandbox（不进入产物清单，也不触碰候选树）。
    """
    if task.kind != TaskKind.SYS or session.tech_profile is None:
        return None
    replay_cmd = (session.tech_profile.runtime_harness or {}).get("scenario_replay")
    if not replay_cmd:
        return None
    try:
        return _svc().stage_authoritative_replay_harness(workdir, str(replay_cmd))
    except Exception as exc:  # 补齐失败不影响判定口径，交给回放命令自身报错
        logger.warning("L1 回放器补齐失败 [task=%s]: %s", task.task_id, exc)
        return None


def _sys_qa_findings(failure):
    evidence = (failure or {}).get("evidence") or {}
    if not isinstance(evidence, dict):
        return
    for message in evidence.get("l2_failures") or []:
        match = _E8_TASK_PREFIX_RE.match(message) if isinstance(message, str) else None
        if match and match.group(1).startswith("SYS-"):
            yield match.group(1), message
    for entry in evidence.get("findings") or []:
        if not isinstance(entry, dict):
            continue
        tid, finding = entry.get("task_id"), entry.get("finding")
        if not isinstance(tid, str) or not tid.startswith("SYS-") or not finding:
            continue
        if isinstance(finding, dict) and (
            finding.get("cross_scope_upstream")
            or finding.get("non_blocking_cross_scope")
        ):
            continue
        if isinstance(finding, dict) and finding.get("result") == "PASS":
            continue
        yield tid, "QA finding 原文：" + json.dumps(finding, ensure_ascii=False)



def _feedback_list(value) -> list:
    """Normalize persisted item feedback into list[str] (legacy data may be a plain str)."""
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    if isinstance(value, (list, tuple)):
        out = []
        for entry in value:
            if isinstance(entry, str):
                text = entry.strip()
                if text:
                    out.append(text)
            elif isinstance(entry, dict):
                text = entry.get("reason") or entry.get("detail")
                if not text:
                    text = json.dumps(entry, ensure_ascii=False)
                out.append(str(text))
            elif entry is not None:
                out.append(str(entry))
        return out
    return [str(value)]


def _feedback_text(value) -> str:
    return "；".join(_feedback_list(value))


L1_FAILURE_FEEDBACK_MAX_CHARS = 1500


def _check_failure_reason(check, limit: int = L1_FAILURE_FEEDBACK_MAX_CHARS) -> str:
    """提取 L1 FAIL 检查的具体失败原因：优先 evidence.failed_checks，缺失时退回 detail。"""
    if not isinstance(check, dict):
        return ""
    evidence = check.get("evidence")
    failed = evidence.get("failed_checks") if isinstance(evidence, dict) else None
    if isinstance(failed, (list, tuple)):
        parts = [str(item).strip() for item in failed if str(item).strip()]
        if parts:
            text = " · ".join(parts)
            return text if len(text) <= limit else text[: max(0, limit - 1)] + "…"
    # detail 已由各自检查器限长（如 AI.REVIEW.v1 经 calls.note）；原样保留，避免截掉失败要点。
    return str(check.get("detail") or "").strip()


_E8_TASK_PREFIX_RE = re.compile(r"^\[([A-Za-z0-9][A-Za-z0-9._-]{0,63})\]\s*(.*)$")


def _extract_e8_failure_feedback(group: dict, failure: dict) -> tuple[dict[str, list[str]], list[str]]:
    """Extract structured per-task and group-level rework feedback from an L2 E8 TECH_REJECTED failure."""
    if not isinstance(failure, dict):
        return {}, []
    code = str(failure.get("code") or "TECH_REJECTED").strip()
    detail = str(failure.get("detail") or "").strip()
    evidence = failure.get("evidence") if isinstance(failure.get("evidence"), dict) else {}

    items = group.get("items") or {}
    source_to_tids: dict[str, list[str]] = {}
    for tid, item in items.items():
        if not isinstance(item, dict):
            continue
        source_to_tids.setdefault(str(tid), []).append(str(tid))
        src = item.get("source_task_id")
        if src and str(src) != str(tid) and not item.get("derived"):
            source_to_tids.setdefault(str(src), []).append(str(tid))

    by_task: dict[str, list[str]] = {}
    group_level: list[str] = []

    def _fmt(msg: str) -> str:
        clean = str(msg or "").strip()
        if not clean:
            return ""
        prefix = f"[L2 E8 验收拒收 {code}]"
        return clean if clean.startswith(prefix) else f"{prefix} {clean}"

    def _add_task(tid_key: str, msg: str) -> bool:
        formatted = _fmt(msg)
        if not formatted:
            return False
        targets = source_to_tids.get(tid_key)
        if not targets:
            return False
        for target_tid in targets:
            bucket = by_task.setdefault(target_tid, [])
            if formatted not in bucket:
                bucket.append(formatted)
        return True

    def _add_group(msg: str) -> None:
        formatted = _fmt(msg)
        if formatted and formatted not in group_level:
            group_level.append(formatted)

    # 1. Per-task L1 reports (evidence.l1)
    l1_map = evidence.get("l1")
    if isinstance(l1_map, dict):
        for tid_key, rep in l1_map.items():
            if not isinstance(rep, dict) or rep.get("passed") is True:
                continue
            for chk_msg in rep.get("failed_checks") or []:
                if not _add_task(str(tid_key), str(chk_msg)):
                    _add_group(f"[{tid_key}] {chk_msg}")

    # 2. Flat failures list (e.g. "[TECH-001] ...")
    raw_failures = evidence.get("failures")
    if isinstance(raw_failures, list):
        for entry in raw_failures:
            raw_text = str(entry or "").strip()
            if not raw_text:
                continue
            m = _E8_TASK_PREFIX_RE.match(raw_text)
            if m and _add_task(m.group(1), m.group(2) or raw_text):
                continue
            _add_group(raw_text)

    # 3. Deliverable audit errors
    audit = evidence.get("deliverable_audit")
    if isinstance(audit, dict):
        for err in audit.get("errors") or []:
            _add_group(str(err))

    # 4. Build / smoke errors
    bs = evidence.get("build_smoke")
    if isinstance(bs, dict):
        bs_ev = bs.get("evidence") if isinstance(bs.get("evidence"), dict) else {}
        bs_err = str(bs_ev.get("error") or bs.get("detail") or "").strip()
        if bs_err:
            _add_group(f"构建/冒烟失败: {bs_err}")

    # 5. INTEG L1 failures
    integ_l1 = evidence.get("integ_l1")
    if isinstance(integ_l1, dict):
        for err in integ_l1.get("failed_checks") or []:
            _add_group(str(err))

    for tid, finding in _sys_qa_findings(failure):
        _add_task(tid, finding)

    # 6. Fallback to top-level detail
    if not by_task and not group_level and detail:
        m = _E8_TASK_PREFIX_RE.match(detail)
        if not (m and _add_task(m.group(1), m.group(2) or detail)):
            _add_group(detail)

    return by_task, group_level


def _inject_e8_failure_feedback(group: dict, failure: dict) -> set[str]:
    """Write structured L2 E8 rejection details into the affected L3 items' feedback lists."""
    by_task, group_level = _extract_e8_failure_feedback(group, failure)
    items = group.get("items") or {}
    updated: set[str] = set()

    for tid, msgs in by_task.items():
        item = items.get(tid)
        if isinstance(item, dict) and msgs:
            item["feedback"] = list(msgs)
            updated.add(tid)

    if group_level:
        for tid, item in items.items():
            if not isinstance(item, dict) or item.get("derived"):
                continue
            if tid in updated:
                existing = list(item.get("feedback") or [])
                for msg in group_level:
                    if msg not in existing:
                        existing.append(msg)
                item["feedback"] = existing
            else:
                item["feedback"] = list(group_level)
                updated.add(tid)

    return updated


def _roster_mode(roster) -> str:
    """Normalize roster mode to unified L3 vocabulary: 'live' | 'mock' (legacy 'api' => 'live')."""
    getter = getattr(roster, "effective_mode", None)
    if callable(getter):
        try:
            mode = str(getter()).strip().lower()
            if mode in ("live", "mock"):
                return mode
        except Exception as exc:
            logger.debug("Failed to read roster effective_mode: %s", exc)
    raw = str(getattr(roster, "mode", "") or "").strip().lower()
    return "mock" if raw == "mock" else "live"


def _roster_is_live(roster) -> bool:
    return _roster_mode(roster) == "live"


def integration_baseline(session, *, is_bootstrap: bool = False):
    tech = session.tasks.get("TECH-001")
    return stable_json_sha256({
        "canonical_sha256": session.canonical_sha256,
        "contracts": session.contract_sha256,
        "tech_base": None if is_bootstrap else (tech.last_commit if tech else None),
    })


def dispatch_blocker(session, *, allow_bootstrap: bool = False):
    if session.project_state != ProjectState.RUNNING:
        return "resume" if session.project_state == ProjectState.PAUSED else "project_gate"
    if allow_bootstrap:
        return None if session.state_events else "project_gate"
    tech = session.tasks.get("TECH-001")
    if not (tech and tech.state == TaskStatus.SUCCEEDED and tech.last_commit and session.state_events):
        return "tech_task"
    return None


def progress(group):
    rows = []
    for discipline in group["manifest"]["groups"][0]["disciplines_present"]:
        items = [item for item in group["items"].values() if item["discipline"] == discipline]
        rows.append({
            "discipline": discipline,
            "total": len(items),
            "approved": sum(item["state"] == "APPROVED" for item in items),
            "objective": sum(item["state"] == "APPROVED" and not human_review(item) and discipline == "system" for item in items),
            "pending": sum(item["state"] == "PENDING_GOD" for item in items),
            "missing": sum(item["state"] == "QUEUED" for item in items),
            "executing": sum(item["state"] == "EXECUTING" for item in items),
            "blocked": sum(item["state"] in {"REJECTED_BY_GOD", "SCREEN_REJECTED", "WAITING_DISPOSITION"} for item in items),
            "waived": 0,
            "auto_approved": sum(item["state"] == "APPROVED" and not human_review(item) and discipline != "system" for item in items),
        })
    return rows


def blockers(group):
    return [item["task_id"] for item in group["items"].values() if item["state"] != "APPROVED"]


def human_review(item):
    return item["rigidity"] == "RIGID" or item.get("sampled", False)


def group_disciplines(entry):
    return entry.get("disciplines_present", ["system", "narrative"])


def _check_audit_summary(check: dict) -> dict:
    """把一条检查压缩成修复审计里的摘要（保留结论/原因/失败清单，不复制整份 L1 证据）。"""
    view = {"check_id": check.get("check_id"), "result": check.get("result")}
    detail = check.get("detail")
    if isinstance(detail, str) and detail:
        view["detail"] = detail[:400]
    evidence = check.get("evidence")
    if isinstance(evidence, dict):
        failed = evidence.get("failed_checks")
        if isinstance(failed, list) and failed:
            view["failed_checks"] = failed[:20]
    return view


def _repair_input_file(entry: dict) -> dict:
    """把授权修复的基版本文件整理为模型输入：文本给 content，二进制给 base64（附路径与摘要）。"""
    payload = {"path": entry["path"], "sha256": entry["sha256"], "bytes": entry.get("bytes")}
    raw = artifact_bytes(entry)
    if not is_text_path(entry["path"]):
        payload["base64"] = base64.b64encode(raw).decode("ascii")
        return payload
    try:
        payload["content"] = raw.decode("utf-8")
    except UnicodeDecodeError:
        payload["base64"] = base64.b64encode(raw).decode("ascii")
    return payload

