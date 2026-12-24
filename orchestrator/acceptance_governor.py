"""Acceptance Governor, 0-Token Envelope Guard, Shadow Mode & Revoke (Stage B2).

Implements ``docs/12_21_l2_acceptance_governance_and_integration_escalation.md`` v2.4 §6 & §9:

- ``evaluate_ccr_envelope(...)`` enforces ALL 7 deterministic hard guards (§6.2).
- Shadow Mode (default ON) records ``shadow_recommendation`` while ALWAYS returning
  ``REQUIRES_HUMAN`` until all 5 quantitative B3 exit criteria pass AND the owner
  records written sign-off.
- Zero exceptions for ``HARD``, ``INTEGRATION_CONFLICT_DESCOPING``, ``Q0``, or ``in_band``.
- ``propose_conflict_descoping(...)`` wraps ``orchestrator.descoping`` preserving
  ``q0_requires_human=True`` (human-approval-only proposals).
- ``submit_ccr`` / ``decide_ccr`` / ``revoke_adjustment`` / ``build_fidelity_summary``
  manage ``AWAITING_CCR_DECISION`` locking, contract revision bumping, old basis
  invalidation, and one-click human rollback.

Note (2026-12-24 Stage-1 consolidation):
  Parallel HTTP routes under ``/api/projects/<id>/ccrs`` and
  ``/acceptance-contract/changes/<id>/revoke`` have been removed. All HTTP CCR
  operations are unified under ``/api/projects/<id>/execution/criteria-change-requests``.
  This module remains the pure envelope/shadow/exit-gate evaluation library.
"""

from __future__ import annotations

import copy
from typing import Any, Dict, List, Optional, Sequence, Tuple

from se_contracts.seam_governance import (
    AcceptanceContractV1,
    CCRDecision,
    ContractAdjustmentRecord,
    CriteriaChangeRequest,
    TaskAcceptanceClause,
)
from se_contracts.hashing import stable_json_sha256

from .descoping import plan_descoping, policy_from_config
from .state_store import utc_now_iso

DEFAULT_ENVELOPE_POLICY: Dict[str, Any] = {
    "enabled": False,
    "shadow_mode": True,
    "policy_id": "L2_ENVELOPE_POLICY/v1",
    "max_auto_adjustments_per_scope": 2,
    "max_project_auto_adjustments": 4,
    "max_target_step_ratio": 0.5,
    "allow_free_clarify_once_per_clause": True,
    "allow_hard_auto_modification": False,   # hard-locked False
    "allow_auto_conflict_descoping": False,  # hard-locked False
    "q0_requires_human": True,               # hard-locked True (aligns with descoping.py:240)
}

B3_REQUIRED_SAMPLE_COUNT = 50
B3_PILOT_SAMPLE_COUNT = 20
B3_MIN_AGREEMENT_RATE = 0.90


def normalize_envelope_policy(raw_policy: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Normalize envelope policy while hard-locking governance safety flags."""
    merged = copy.deepcopy(DEFAULT_ENVELOPE_POLICY)
    if isinstance(raw_policy, dict):
        for k, v in raw_policy.items():
            merged[k] = copy.deepcopy(v)
    # Hard safety locks (cannot be relaxed via config).
    merged["allow_hard_auto_modification"] = False
    merged["allow_auto_conflict_descoping"] = False
    merged["q0_requires_human"] = True
    merged["max_auto_adjustments_per_scope"] = max(
        0, min(int(merged.get("max_auto_adjustments_per_scope", 2) or 0), 2)
    )
    merged["max_project_auto_adjustments"] = max(
        0, int(merged.get("max_project_auto_adjustments", 4) or 0)
    )
    ratio_raw = merged.get("max_target_step_ratio", 0.5)
    ratio = 0.5 if ratio_raw is None else float(ratio_raw)
    merged["max_target_step_ratio"] = max(0.0, min(ratio, 0.5))
    return merged


def _find_clause(contract: AcceptanceContractV1, clause_id: str) -> Optional[TaskAcceptanceClause]:
    for tc in contract.task_clauses:
        if tc.clause_id == clause_id:
            return tc
    return None


def _compute_allowed_step_value(clause: TaskAcceptanceClause, max_step_ratio: float) -> Optional[float]:
    spec = clause.target_spec
    if spec is None or spec.authorized_envelope is None or spec.active_threshold is None:
        return None
    if spec.direction == "upper_bound":
        remaining = spec.authorized_envelope.max - spec.active_threshold
        if remaining <= 0:
            return None
        return round(spec.active_threshold + remaining * max_step_ratio, 6)
    if spec.direction == "lower_bound":
        remaining = spec.active_threshold - spec.authorized_envelope.min
        if remaining <= 0:
            return None
        return round(spec.active_threshold - remaining * max_step_ratio, 6)
    return None


def _evaluate_policy_eligibility(
    ccr: CriteriaChangeRequest,
    clause: Optional[TaskAcceptanceClause],
    policy: Dict[str, Any],
    *,
    session_auto_adjustments_used: int,
    approved_alias_table: Optional[Dict[str, Dict[str, Any]]] = None,
    mutates_g2_scenario_bytes: bool = False,
) -> Tuple[bool, int, List[str], Optional[float]]:
    """Run deterministic Guards 2–7 and return ``(eligible, quota_cost, reasons, suggested_value)``."""
    reasons: List[str] = []
    if clause is None:
        return False, 0, ["clause_not_found_in_task_clauses"], None

    if mutates_g2_scenario_bytes:
        return False, 0, ["cannot_modify_g2_frozen_scenario_bytes"], None

    ctype = ccr.change_type
    # Guard 2: zero-exception permission matrix locks
    if clause.strength == "HARD" or ctype == "HARD_REVISION":
        return False, 0, ["hard_clause_modification_always_requires_human"], None
    if ctype == "INTEGRATION_CONFLICT_DESCOPING":
        return False, 0, ["conflict_descoping_always_requires_human"], None
    if ctype == "DESCOPING_Q0":
        return False, 0, ["q0_descoping_always_requires_human"], None

    max_per_scope = int(policy["max_auto_adjustments_per_scope"])
    max_project = int(policy["max_project_auto_adjustments"])
    max_step_ratio = float(policy["max_target_step_ratio"])

    if ctype == "CLARIFY":
        free_allowed = bool(policy.get("allow_free_clarify_once_per_clause", True))
        if free_allowed and not clause.clarify_free_used:
            return True, 0, ["eligible_free_clarify_once"], None
        quota_cost = 1
        if clause.adjustment_count >= max_per_scope:
            reasons.append("per_scope_auto_adjustment_cap_reached")
        if session_auto_adjustments_used >= max_project:
            reasons.append("project_auto_adjustment_cap_reached")
        return (not reasons), quota_cost, (reasons or ["eligible_clarify_with_quota"]), None

    # Guards 3, 4, 5 require dual cap headroom.
    if clause.adjustment_count >= max_per_scope:
        return False, 0, ["per_scope_auto_adjustment_cap_reached"], None
    if session_auto_adjustments_used >= max_project:
        return False, 0, ["project_auto_adjustment_cap_reached"], None

    if ctype == "TRIM_ADVISORY":
        if clause.strength != "ADVISORY":
            return False, 0, ["trim_advisory_requires_advisory_strength"], None
        return True, 1, ["eligible_trim_advisory"], None

    if ctype == "EQUIVALENT_MEASUREMENT":
        if clause.strength != "TARGET":
            return False, 0, ["equivalent_measurement_auto_only_for_target"], None
        table = approved_alias_table or {}
        alias_id = str(ccr.alias_id or "").strip()
        entry = table.get(alias_id) if alias_id else None
        if not isinstance(entry, dict) or not entry.get("human_approved") or not entry.get("version"):
            return False, 0, ["alias_not_in_human_approved_versioned_table"], None
        if entry.get("preserves_coverage") is not True:
            return False, 0, ["alias_does_not_preserve_coverage"], None
        return True, 1, ["eligible_approved_equivalent_alias"], None

    if ctype == "IN_ENVELOPE_TARGET":
        if clause.strength != "TARGET":
            return False, 0, ["in_envelope_target_requires_target_strength"], None
        spec = clause.target_spec
        if spec is None or not spec.auto_adjustable:
            return False, 0, [f"target_not_auto_adjustable:{getattr(spec, 'auto_adjustable_reason', 'missing')}"], None
        if spec.direction == "in_band":
            return False, 0, ["in_band_not_supported_in_v1"], None
        if spec.authorized_envelope is None or spec.active_threshold is None:
            return False, 0, ["missing_envelope_or_active_threshold"], None
        step_cap = _compute_allowed_step_value(clause, max_step_ratio)
        if step_cap is None:
            return False, 0, ["envelope_slack_exhausted"], None
        proposed = ccr.proposed_threshold
        if proposed is None:
            proposed = step_cap
        if not (spec.authorized_envelope.min <= float(proposed) <= spec.authorized_envelope.max):
            return False, 0, ["proposed_threshold_outside_authorized_envelope"], None
        if spec.direction == "upper_bound":
            if float(proposed) < spec.active_threshold:
                return False, 0, ["proposal_tightens_not_relaxes"], None
            if float(proposed) > step_cap + 1e-9:
                return False, 0, [f"exceeds_max_step_ratio:{proposed}>{step_cap}"], None
        else:
            if float(proposed) > spec.active_threshold:
                return False, 0, ["proposal_tightens_not_relaxes"], None
            if float(proposed) < step_cap - 1e-9:
                return False, 0, [f"exceeds_max_step_ratio:{proposed}<{step_cap}"], None
        return True, 1, ["eligible_in_envelope_target_step"], float(proposed)

    return False, 0, [f"unsupported_change_type:{ctype}"], None


def evaluate_ccr_envelope(
    ccr: CriteriaChangeRequest,
    contract: AcceptanceContractV1,
    raw_policy: Optional[Dict[str, Any]] = None,
    *,
    session_auto_adjustments_used: int = 0,
    approved_alias_table: Optional[Dict[str, Dict[str, Any]]] = None,
    b3_exit_gate_passed: bool = False,
    mutates_g2_scenario_bytes: bool = False,
) -> Dict[str, Any]:
    """Evaluate all 7 deterministic guards of the L2 0-Token Envelope Guard (§6.2)."""
    policy = normalize_envelope_policy(raw_policy)
    clause = _find_clause(contract, ccr.clause_id)
    eligible, quota_cost, reasons, suggested_value = _evaluate_policy_eligibility(
        ccr,
        clause,
        policy,
        session_auto_adjustments_used=session_auto_adjustments_used,
        approved_alias_table=approved_alias_table,
        mutates_g2_scenario_bytes=mutates_g2_scenario_bytes,
    )
    shadow_recommendation = "AUTO_ADJUST" if eligible else "REQUIRES_HUMAN"

    # Guard 1: Shadow Mode / disabled / B3 exit gate not passed -> ALWAYS REQUIRES_HUMAN.
    if not policy.get("enabled") or policy.get("shadow_mode") or not b3_exit_gate_passed:
        gate_reason = (
            "shadow_mode_active"
            if policy.get("shadow_mode")
            else ("envelope_policy_disabled" if not policy.get("enabled") else "b3_exit_gate_not_passed")
        )
        return {
            "outcome": "REQUIRES_HUMAN",
            "auto_approved": False,
            "approved_by": None,
            "auto_approver": None,
            "shadow_recommendation": shadow_recommendation,
            "eligible_if_live": eligible,
            "quota_cost": quota_cost,
            "suggested_threshold": suggested_value,
            "reasons": [gate_reason, *reasons],
        }

    if not eligible:
        return {
            "outcome": "REQUIRES_HUMAN",
            "auto_approved": False,
            "approved_by": None,
            "auto_approver": None,
            "shadow_recommendation": shadow_recommendation,
            "eligible_if_live": False,
            "quota_cost": 0,
            "suggested_threshold": None,
            "reasons": reasons,
        }

    return {
        "outcome": "AUTO_APPROVED",
        "auto_approved": True,
        "approved_by": "auto_approver",
        "auto_approver": str(policy.get("policy_id") or "L2_ENVELOPE_POLICY/v1"),
        "shadow_recommendation": shadow_recommendation,
        "eligible_if_live": True,
        "quota_cost": quota_cost,
        "suggested_threshold": suggested_value,
        "reasons": reasons,
    }


def propose_conflict_descoping(
    session: Any,
    architecture: Optional[Dict[str, Any]],
    *,
    conflicting_task_ids: Sequence[str],
    descoping_config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Generate a HUMAN-approval-only conflict descoping proposal (never auto-applies).

    Strictly preserves ``descoping.py:240`` ``q0_requires_human=True``.
    """
    policy = policy_from_config(descoping_config)
    # Conflict descoping NEVER auto-applies in v1.
    policy["auto_priorities"] = []
    policy["q0_requires_human"] = True
    pseudo_report = {
        "available_hours": 0.0,
        "estimated_remaining_hours": max(1.0, float(len(conflicting_task_ids) or 1)),
        "note": f"integration_conflict_descoping:{','.join(sorted(set(str(x) for x in conflicting_task_ids)))}",
    }
    new_state, outcome = plan_descoping(
        session, architecture or {}, pseudo_report, config={"descoping": policy}
    )
    return {
        "schema_version": "conflict_descoping_proposal/v1",
        "auto_applied": False,
        "requires_human": True,
        "q0_requires_human": True,
        "conflicting_task_ids": sorted(set(str(x) for x in conflicting_task_ids)),
        "state": new_state,
        "plan": outcome,
    }


def evaluate_shadow_mode_exit_gate(
    shadow_records: Sequence[Dict[str, Any]],
    *,
    owner_signoff: Optional[Dict[str, Any]] = None,
    incident_count: int = 0,
) -> Dict[str, Any]:
    """Evaluate all 5 quantitative B3 exit criteria (v2.4 §9 Stage B3).

    - ``N >= 50`` real CCR shadow samples (notes ``N >= 20`` as non-statistical pilot only)
    - agreement rate ``>= 90%`` (denominator = ALL shadow CCR decisions)
    - false relaxation rate ``== 0%`` (denominator = ALL shadow AUTO_ADJUST recommendations)
    - ``incident_count == 0``
    - written owner signoff with ``approved_by``, ``approved_at``, ``audit_report_ref``
    """
    records = [r for r in (shadow_records or []) if isinstance(r, dict) and r.get("human_outcome")]
    total = len(records)
    agreed = 0
    shadow_relax_count = 0
    false_relaxations = 0

    for rec in records:
        s_rec = str(rec.get("shadow_recommendation") or "").upper()
        h_out = str(rec.get("human_outcome") or "").upper()
        human_approved = h_out in ("HUMAN_APPROVED", "AUTO_APPROVED", "APPROVE", "APPROVED")
        if s_rec == "AUTO_ADJUST":
            shadow_relax_count += 1
            if human_approved:
                agreed += 1
            else:
                false_relaxations += 1
        else:
            if not human_approved:
                agreed += 1

    agreement_rate = (agreed / total) if total > 0 else 0.0
    false_relax_rate = (false_relaxations / shadow_relax_count) if shadow_relax_count > 0 else 0.0
    signoff_ok = bool(
        isinstance(owner_signoff, dict)
        and str(owner_signoff.get("approved_by") or "").strip()
        and str(owner_signoff.get("approved_at") or "").strip()
        and str(owner_signoff.get("audit_report_ref") or "").strip()
    )
    blockers: List[str] = []
    if total < B3_REQUIRED_SAMPLE_COUNT:
        blockers.append(f"样本量不足：{total} < {B3_REQUIRED_SAMPLE_COUNT}")
    if agreement_rate < B3_MIN_AGREEMENT_RATE:
        blockers.append(f"一致率不足：{agreement_rate:.2%} < {B3_MIN_AGREEMENT_RATE:.0%}")
    if false_relax_rate > 0.0:
        blockers.append(f"存在误放宽：{false_relaxations}/{shadow_relax_count} ({false_relax_rate:.2%})")
    if int(incident_count) != 0:
        blockers.append(f"存在未解决治理事故：{incident_count}")
    if not signoff_ok:
        blockers.append("缺少负责人书面签批（approved_by/approved_at/audit_report_ref）。")

    return {
        "passed": not blockers,
        "sample_count": total,
        "pilot_threshold_20_met": total >= B3_PILOT_SAMPLE_COUNT,
        "pilot_threshold_note": "N>=20 仅为试运行经验门槛，非统计保证；正式开启须 N>=50。",
        "agreement_rate": round(agreement_rate, 6),
        "shadow_relax_count": shadow_relax_count,
        "false_relaxation_count": false_relaxations,
        "false_relaxation_rate": round(false_relax_rate, 6),
        "incident_count": int(incident_count),
        "owner_signoff_valid": signoff_ok,
        "blockers": blockers,
    }


# ---------------------------------------------------------------------------
# Stateful CCR lifecycle helpers (persisted inside e1_state["ccr_governance"])
# ---------------------------------------------------------------------------


def _ensure_gov_state(e1_state: Dict[str, Any]) -> Dict[str, Any]:
    gov = e1_state.setdefault("ccr_governance", {})
    gov.setdefault("ccrs", {})
    gov.setdefault("decisions", {})
    gov.setdefault("adjustments", [])
    gov.setdefault("shadow_records", [])
    gov.setdefault("locked_scopes", {})  # scope_id -> ccr_id (AWAITING_CCR_DECISION)
    gov.setdefault("project_auto_adjustments_used", 0)
    gov.setdefault("incident_count", 0)
    return gov


def submit_ccr(
    e1_state: Dict[str, Any],
    contract: AcceptanceContractV1,
    ccr: CriteriaChangeRequest,
    *,
    raw_policy: Optional[Dict[str, Any]] = None,
    approved_alias_table: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Register a CCR, lock ``scope_id`` in ``AWAITING_CCR_DECISION``, and record shadow evaluation."""
    gov = _ensure_gov_state(e1_state)
    ccr_data = ccr.model_copy(
        update={"status": "AWAITING_CCR_DECISION", "created_at": ccr.created_at or utc_now_iso()}
    )
    eval_res = evaluate_ccr_envelope(
        ccr_data,
        contract,
        raw_policy,
        session_auto_adjustments_used=int(gov.get("project_auto_adjustments_used", 0) or 0),
        approved_alias_table=approved_alias_table,
        b3_exit_gate_passed=False,
    )
    gov["ccrs"][ccr_data.ccr_id] = ccr_data.model_dump(mode="json")
    gov["locked_scopes"][ccr_data.scope_id] = ccr_data.ccr_id
    gov["decisions"][ccr_data.ccr_id] = {
        "schema_version": "ccr_decision/v1",
        "ccr_id": ccr_data.ccr_id,
        "outcome": "REQUIRES_HUMAN",
        "approved_by": "",
        "auto_approver": None,
        "shadow_recommendation": eval_res["shadow_recommendation"],
        "reason": "; ".join(eval_res["reasons"]),
        "decided_at": "",
    }
    return {"ccr": gov["ccrs"][ccr_data.ccr_id], "evaluation": eval_res, "locked_scope": ccr_data.scope_id}


def decide_ccr(
    e1_state: Dict[str, Any],
    contract: AcceptanceContractV1,
    ccr_id: str,
    *,
    approve: bool,
    actor: str = "human_director",
    reason: str = "",
    new_threshold: Optional[float] = None,
    use_auto_policy: bool = False,
    raw_policy: Optional[Dict[str, Any]] = None,
    b3_exit_gate_passed: bool = False,
    approved_alias_table: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Tuple[AcceptanceContractV1, CCRDecision, Optional[ContractAdjustmentRecord]]:
    """Decide a pending CCR, bumping ``contract_revision`` and unlocking the scope on resolution."""
    gov = _ensure_gov_state(e1_state)
    raw_ccr = gov["ccrs"].get(ccr_id)
    if not isinstance(raw_ccr, dict):
        raise KeyError(f"未找到 CCR：{ccr_id}")
    ccr = CriteriaChangeRequest.model_validate(raw_ccr)
    if ccr.status != "AWAITING_CCR_DECISION":
        raise ValueError(f"CCR {ccr_id} 已处于终态 {ccr.status}，不能重复裁决。")
    prev_dec = gov["decisions"].get(ccr_id) or {}
    shadow_rec = str(prev_dec.get("shadow_recommendation") or "REQUIRES_HUMAN")

    if use_auto_policy:
        eval_ccr = (
            ccr.model_copy(update={"proposed_threshold": float(new_threshold)})
            if new_threshold is not None
            else ccr
        )
        eval_res = evaluate_ccr_envelope(
            eval_ccr,
            contract,
            raw_policy,
            session_auto_adjustments_used=int(gov.get("project_auto_adjustments_used", 0) or 0),
            approved_alias_table=approved_alias_table,
            b3_exit_gate_passed=b3_exit_gate_passed,
        )
        if not eval_res["auto_approved"]:
            dec = CCRDecision(
                ccr_id=ccr_id,
                outcome="REQUIRES_HUMAN",
                approved_by="",
                shadow_recommendation=eval_res["shadow_recommendation"],
                reason="; ".join(eval_res["reasons"]),
                decided_at=utc_now_iso(),
            )
            gov["decisions"][ccr_id] = dec.model_dump(mode="json")
            return contract, dec, None
        approve = True
        approved_by = "auto_approver"
        auto_approver = eval_res["auto_approver"]
        quota_cost = int(eval_res["quota_cost"])
        target_val = eval_res["suggested_threshold"]
        outcome = "AUTO_APPROVED"
    else:
        approved_by = str(actor or "human_director")
        auto_approver = None
        quota_cost = 0
        target_val = new_threshold if new_threshold is not None else ccr.proposed_threshold
        outcome = "HUMAN_APPROVED" if approve else "REJECTED"
        gov["shadow_records"].append(
            {
                "ccr_id": ccr_id,
                "shadow_recommendation": shadow_rec,
                "human_outcome": outcome,
                "decided_by": approved_by,
                "decided_at": utc_now_iso(),
            }
        )

    # Update scope lock only after marking this CCR resolved below (handle concurrent CCRs).
    adj_record: Optional[ContractAdjustmentRecord] = None
    updated_contract = contract
    new_basis_sha: Optional[str] = None
    change_id: Optional[str] = None

    if approve:
        updated_dict = contract.model_dump(mode="json")
        updated_dict["contract_revision"] = int(contract.contract_revision) + 1
        prev_val: Dict[str, Any] = {}
        new_val: Dict[str, Any] = {}
        for tc in updated_dict["task_clauses"]:
            if tc["clause_id"] != ccr.clause_id:
                continue
            if ccr.change_type == "CLARIFY":
                prev_val = {"clarify_free_used": tc.get("clarify_free_used", False)}
                tc["clarify_free_used"] = True
                if quota_cost > 0:
                    tc["adjustment_count"] = int(tc.get("adjustment_count", 0)) + quota_cost
                new_val = {"clarify_free_used": True, "adjustment_count": tc["adjustment_count"]}
            elif ccr.change_type == "TRIM_ADVISORY":
                prev_val = {"status": tc.get("status", "ACTIVE")}
                tc["status"] = "WAIVED"
                if quota_cost > 0:
                    tc["adjustment_count"] = int(tc.get("adjustment_count", 0)) + quota_cost
                new_val = {"status": "WAIVED"}
            elif ccr.change_type == "IN_ENVELOPE_TARGET" and isinstance(tc.get("target_spec"), dict):
                prev_val = {"active_threshold": tc["target_spec"].get("active_threshold")}
                if target_val is not None:
                    tc["target_spec"]["active_threshold"] = float(target_val)
                if quota_cost > 0:
                    tc["adjustment_count"] = int(tc.get("adjustment_count", 0)) + quota_cost
                new_val = {"active_threshold": tc["target_spec"].get("active_threshold")}
            else:
                prev_val = {"status": tc.get("status", "ACTIVE")}
                if quota_cost > 0:
                    tc["adjustment_count"] = int(tc.get("adjustment_count", 0)) + quota_cost
                new_val = {"note": reason or ccr.reason, "adjustment_count": int(tc.get("adjustment_count", 0))}
            break

        updated_contract = AcceptanceContractV1.model_validate(updated_dict)
        if outcome == "AUTO_APPROVED" and quota_cost > 0:
            gov["project_auto_adjustments_used"] = int(gov.get("project_auto_adjustments_used", 0)) + quota_cost
        change_id = f"CHG-{len(gov['adjustments']) + 1:03d}"
        adj_record = ContractAdjustmentRecord(
            change_id=change_id,
            ccr_id=ccr_id,
            clause_id=ccr.clause_id,
            change_type=ccr.change_type,
            approved_by=approved_by,
            auto_approver=auto_approver,
            previous_value=prev_val,
            new_value=new_val,
            quota_consumed=quota_cost,
            contract_revision_after=updated_contract.contract_revision,
            created_at=utc_now_iso(),
        )
        gov["adjustments"].append(adj_record.model_dump(mode="json"))
        contract_dump = updated_contract.model_dump(mode="json")
        e1_state["acceptance_contract"] = contract_dump
        e1_state["seam_acceptance_contract"] = contract_dump
        new_basis_sha = stable_json_sha256(
            {"contract_sha256": updated_contract.contract_sha256(), "revision": updated_contract.contract_revision}
        )
        # Invalidate old acceptance_basis_sha256 cached verification snapshots.
        e1_state["invalidated_basis_sha256"] = e1_state.get("active_basis_sha256")
        e1_state["active_basis_sha256"] = new_basis_sha
        gov["ccrs"][ccr_id]["status"] = "APPROVED"
    else:
        gov["ccrs"][ccr_id]["status"] = "REJECTED"

    remaining_pending = [
        other_id
        for other_id, other_raw in (gov.get("ccrs") or {}).items()
        if other_id != ccr_id
        and isinstance(other_raw, dict)
        and other_raw.get("scope_id") == ccr.scope_id
        and other_raw.get("status") == "AWAITING_CCR_DECISION"
    ]
    if remaining_pending:
        gov["locked_scopes"][ccr.scope_id] = sorted(remaining_pending)[0]
    elif gov["locked_scopes"].get(ccr.scope_id) == ccr_id or ccr.scope_id in gov["locked_scopes"]:
        gov["locked_scopes"].pop(ccr.scope_id, None)

    decision = CCRDecision(
        ccr_id=ccr_id,
        outcome=outcome,  # type: ignore[arg-type]
        approved_by=approved_by,
        auto_approver=auto_approver,
        new_contract_revision=updated_contract.contract_revision if approve else None,
        new_acceptance_basis_sha256=new_basis_sha,
        change_id=change_id,
        shadow_recommendation=shadow_rec,
        reason=reason,
        decided_at=utc_now_iso(),
    )
    gov["decisions"][ccr_id] = decision.model_dump(mode="json")
    return updated_contract, decision, adj_record


def revoke_adjustment(
    e1_state: Dict[str, Any],
    contract: AcceptanceContractV1,
    change_id: str,
    *,
    actor: str = "human_director",
) -> Tuple[AcceptanceContractV1, Dict[str, Any]]:
    """One-click human rollback of a previously applied adjustment (Stage B2)."""
    gov = _ensure_gov_state(e1_state)
    target_adj: Optional[Dict[str, Any]] = None
    for item in gov["adjustments"]:
        if isinstance(item, dict) and item.get("change_id") == change_id:
            target_adj = item
            break
    if target_adj is None:
        raise KeyError(f"未找到调整记录：{change_id}")
    if target_adj.get("revoked"):
        return contract, target_adj

    updated_dict = contract.model_dump(mode="json")
    updated_dict["contract_revision"] = int(contract.contract_revision) + 1
    prev = target_adj.get("previous_value") or {}
    for tc in updated_dict["task_clauses"]:
        if tc["clause_id"] != target_adj.get("clause_id"):
            continue
        if "active_threshold" in prev and isinstance(tc.get("target_spec"), dict):
            tc["target_spec"]["active_threshold"] = prev["active_threshold"]
        if "status" in prev:
            tc["status"] = prev["status"]
        if "clarify_free_used" in prev:
            tc["clarify_free_used"] = prev["clarify_free_used"]
        break

    updated_contract = AcceptanceContractV1.model_validate(updated_dict)
    target_adj["revoked"] = True
    target_adj["revoked_by"] = str(actor or "human_director")
    target_adj["revoked_at"] = utc_now_iso()
    if target_adj.get("ccr_id") in gov["ccrs"]:
        gov["ccrs"][target_adj["ccr_id"]]["status"] = "REVOKED"
    contract_dump = updated_contract.model_dump(mode="json")
    e1_state["acceptance_contract"] = contract_dump
    e1_state["seam_acceptance_contract"] = contract_dump
    e1_state["invalidated_basis_sha256"] = e1_state.get("active_basis_sha256")
    e1_state["active_basis_sha256"] = stable_json_sha256(
        {"contract_sha256": updated_contract.contract_sha256(), "revision": updated_contract.contract_revision}
    )
    return updated_contract, target_adj


def build_fidelity_summary(e1_state: Dict[str, Any], *, raw_policy: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Build acceptance fidelity & quota usage summary for G4 / QA_FINAL_REPORT.

    Reads the single authoritative ``criteria_change_requests`` ledger and published
    ``acceptance_contract.change_log`` alongside any legacy envelope helper state.
    """
    gov = _ensure_gov_state(e1_state)
    policy = normalize_envelope_policy(raw_policy)
    adjustments = list(gov.get("adjustments") or [])
    active_auto = [a for a in adjustments if a.get("auto_approver") and not a.get("revoked")]
    active_human = [a for a in adjustments if not a.get("auto_approver") and not a.get("revoked")]
    revoked = [a for a in adjustments if a.get("revoked")]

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
        "policy_id": policy["policy_id"],
        "shadow_mode": bool(policy["shadow_mode"]),
        "envelope_enabled": bool(policy["enabled"]),
        "total_requests": len(auth_values),
        "pending_requests": pending_requests,
        "approved_requests": approved_requests,
        "auto_approved_requests": auto_approved_requests,
        "withdrawn_requests": withdrawn_requests,
        "rejected_requests": rejected_requests,
        "resolved_requests": resolved_requests,
        "change_log_count": change_log_count,
        "project_auto_adjustments_used": int(gov.get("project_auto_adjustments_used", 0) or 0),
        "max_project_auto_adjustments": int(policy["max_project_auto_adjustments"]),
        "active_auto_adjustments": len(active_auto),
        "active_human_adjustments": len(active_human),
        "revoked_adjustments": len(revoked),
        "locked_scopes": dict(gov.get("locked_scopes") or {}),
        "shadow_exit_gate": evaluate_shadow_mode_exit_gate(
            gov.get("shadow_records") or [],
            owner_signoff=gov.get("b3_owner_signoff") or (raw_policy or {}).get("b3_owner_signoff"),
            incident_count=int(gov.get("incident_count", 0) or 0),
        ),
    }
