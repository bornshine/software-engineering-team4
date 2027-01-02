from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence
import yaml

from se_contracts.schemas import ChangeRequest, SessionState, TaskStatus
from .state_store import StateStore


def build_proven_capabilities(
    session: SessionState,
    *,
    e1_state: Optional[Dict[str, Any]] = None,
    seam_receipts: Optional[Sequence[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Build structured ``proven_capabilities`` distinguishing solo/merged/seam_verified."""
    dispatched = (e1_state or {}).get("dispatched") or {}
    plan_groups = ((e1_state or {}).get("plan") or {}).get("groups") or {}
    task_to_group: Dict[str, str] = {}
    for gid, entry in plan_groups.items():
        if isinstance(entry, dict):
            for tid in entry.get("task_ids") or []:
                task_to_group[str(tid)] = str(gid)

    seam_verified_groups: set[str] = set()
    seam_evidence_by_group: Dict[str, str] = {}
    for rec in seam_receipts or []:
        if not isinstance(rec, dict) or rec.get("status") != "PASS":
            continue
        rid = str(rec.get("receipt_id") or "")
        for gid in (rec.get("group_revisions") or {}).keys():
            seam_verified_groups.add(str(gid))
            seam_evidence_by_group.setdefault(str(gid), f"receipt:{rid}")

    out: List[Dict[str, Any]] = []
    for tid, task in sorted((session.tasks or {}).items()):
        if not task.req_id or task.state != TaskStatus.SUCCEEDED:
            continue
        gid = task_to_group.get(tid)
        disp_status = str((dispatched.get(gid) or {}).get("status") or "") if gid else ""
        if gid and gid in seam_verified_groups and disp_status == "MILESTONE_ACTIVE":
            scope = "seam_verified"
            ev_ref = seam_evidence_by_group.get(gid)
        elif disp_status == "MILESTONE_ACTIVE":
            scope = "solo_and_merged"
            ev_ref = f"group:{gid}"
        else:
            scope = "solo_only"
            ev_ref = f"task:{tid}"
        out.append(
            {
                "req_id": task.req_id,
                "group_id": gid,
                "verified_scope": scope,
                "summary": task.title,
                "evidence_ref": ev_ref,
            }
        )
    return out


def build_and_export_change_request_v2(
    session: SessionState,
    store: StateStore,
    *,
    impacted_req_ids: List[str],
    problem_statement: str,
    requested_delta: str,
    trigger_source: str = "verification_escalation",
    e1_state: Optional[Dict[str, Any]] = None,
    seam_receipts: Optional[Sequence[Dict[str, Any]]] = None,
    escalation_context: Optional[Dict[str, Any]] = None,
    unachievable_or_conflicting: Optional[List[Dict[str, Any]]] = None,
    capability_boundary: Optional[Dict[str, Any]] = None,
    l2_adjustment_history: Optional[List[Dict[str, Any]]] = None,
    recommended_l1_options: Optional[List[Dict[str, Any]]] = None,
) -> ChangeRequest:
    """Export a ``change_request/v2`` carrying proven capabilities & failure evidence."""
    date_tag = datetime.now(timezone.utc).strftime("%Y%m%d")
    seq_no = len(session.change_requests) + 1
    request_id = f"CR-{date_tag}-{seq_no:02d}"

    proven = build_proven_capabilities(
        session, e1_state=e1_state, seam_receipts=seam_receipts
    )
    unachievable = list(unachievable_or_conflicting or [])
    if not unachievable:
        for rec in seam_receipts or []:
            if not isinstance(rec, dict) or rec.get("status") != "FAILED":
                continue
            failed_checks = [
                str(cr.get("check_id") or "")
                for cr in (rec.get("check_records") or [])
                if isinstance(cr, dict) and cr.get("result") == "FAIL"
            ]
            unachievable.append(
                {
                    "checkpoint_id": rec.get("checkpoint_id"),
                    "failure_stage": "seam_integration",
                    "failed_check_ids": failed_checks,
                    "attribution_confidence": "LOW",
                    "evidence_summary": f"接缝检查点 {rec.get('checkpoint_id')} 回执 FAILED。",
                }
            )
        if not unachievable:
            for rid in impacted_req_ids:
                task = session.tasks.get(rid)
                if task and task.state in (TaskStatus.FAILED, TaskStatus.WAITING_DECISION):
                    unachievable.append(
                        {
                            "source_req_id": rid,
                            "failure_stage": "task_verification",
                            "involved_tasks": [rid],
                            "failed_check_ids": [],
                            "attribution_confidence": "LOW",
                            "evidence_summary": f"任务 {rid} 状态 {task.state.value}。",
                        }
                    )

    cr = ChangeRequest(
        schema_version="change_request/v2",
        request_id=request_id,
        project_id=session.project_id,
        base_spec_version=session.spec_version,
        trigger_source=trigger_source,  # type: ignore[arg-type]
        impacted_req_ids=list(impacted_req_ids),
        problem_statement=problem_statement.strip(),
        requested_delta=requested_delta.strip(),
        escalation_context=escalation_context,
        proven_capabilities=proven,
        unachievable_or_conflicting=unachievable,
        capability_boundary=capability_boundary,
        l2_adjustment_history=list(l2_adjustment_history or []),
        recommended_l1_options=list(recommended_l1_options or []),
    )
    yaml_text = yaml.safe_dump(cr.model_dump(mode="json"), allow_unicode=True, sort_keys=False)
    out_path = store.write_change_request(session.project_id, request_id, yaml_text)

    session.change_requests.append(cr)
    for rid in impacted_req_ids:
        task = session.tasks.get(rid)
        if task and task.state != TaskStatus.SUCCEEDED:
            task.state = TaskStatus.BLOCKED
            task.decision_kind = None

    store.append_event(
        session,
        "CHANGE_REQUEST_EXPORTED",
        payload={
            "schema_version": "change_request/v2",
            "request_id": request_id,
            "trigger_source": trigger_source,
            "impacted_req_ids": impacted_req_ids,
            "path": out_path.as_posix(),
        },
    )
    return cr


def build_and_export_change_request(
    session: SessionState,
    store: StateStore,
    *,
    trigger_source: str,
    impacted_req_ids: List[str],
    problem_statement: str,
    requested_delta: str,
    audit_metadata: Optional[Dict[str, Any]] = None,
) -> ChangeRequest:
    """
    §9.1：按契约第四章 Schema 生成并导出 change_request.yaml 供第一层 Delta RFC 消费；
    同时将关联未完成任务置为 BLOCKED，等待新版本交接包到达。
    """
    date_tag = datetime.now(timezone.utc).strftime("%Y%m%d")
    seq_no = len(session.change_requests) + 1
    request_id = f"CR-{date_tag}-{seq_no:02d}"

    cr = ChangeRequest(
        request_id=request_id,
        project_id=session.project_id,
        base_spec_version=session.spec_version,
        trigger_source=trigger_source,  # type: ignore[arg-type]
        impacted_req_ids=list(impacted_req_ids),
        problem_statement=problem_statement.strip(),
        requested_delta=requested_delta.strip(),
    )
    yaml_text = yaml.safe_dump(cr.model_dump(mode="json"), allow_unicode=True, sort_keys=False)
    out_path = store.write_change_request(session.project_id, request_id, yaml_text)

    session.change_requests.append(cr)
    for rid in impacted_req_ids:
        task = session.tasks.get(rid)
        if task and task.state != TaskStatus.SUCCEEDED:
            task.state = TaskStatus.BLOCKED
            task.decision_kind = None

    store.append_event(
        session,
        "CHANGE_REQUEST_EXPORTED",
        payload={
            "request_id": request_id,
            "trigger_source": trigger_source,
            "impacted_req_ids": impacted_req_ids,
            "path": out_path.as_posix(),
            **({"audit": audit_metadata} if audit_metadata else {}),
        },
    )
    return cr
