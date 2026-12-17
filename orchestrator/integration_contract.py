"""Orchestrator-side handoff contract v2 descriptor (pure decoupled L2 <-> L3).

Integration owner (bornshinenew scheme §3.3/§11.3): exactly one writer owns
the total-project baseline. Default ``integration_owner="execution"`` -- the
execution-plane total merger receives packages, fast-forwards the total
project and runs QA-FINAL; the orchestrator E8 receive/activate/QA-FINAL
path is legacy-only. ``integration_owner="orchestrator"`` restores the legacy
wording below verbatim (rollback / legacy tests). Resolution order:
explicit argument (engine constructor) > ``config["integration_owner"]`` >
``config["execution_integration"]["integration_owner"]`` > env
``SE_INTEGRATION_OWNER`` > default ``"execution"``.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from se_contracts.check_registry import CHECK_VERSION, build_project_check_config
from se_contracts.hashing import stable_json_sha256
from se_contracts.integration import (
    DEFAULT_INTEGRATION_OWNER,
    INTEGRATION_OWNER_EXECUTION,
    INTEGRATION_OWNER_ORCHESTRATOR,
    INTEGRATION_OWNERS,
)
from se_contracts.protocol import INTERFACE_VERSION_V3, MAX_MESSAGE_BYTES, PROTOCOL_V2
from se_contracts.schemas import HandoffBundle, SessionState

#: Env override for the integration owner (whole-process legacy switch,
#: e.g. running the stock test suite in legacy mode).
INTEGRATION_OWNER_ENV = "SE_INTEGRATION_OWNER"

#: Owner-derived policy wording when the execution-plane total merger owns
#: integration. Applied after the config deep-merge so the owner switch is
#: authoritative for these keys (a stale config override cannot resurrect
#: dual-write wording). Requirement defects suspend and escalate to god
#: (lower-the-bar / abandon), never a G3 CR (scheme §5.2.6).
_EXECUTION_OWNER_POLICY: Dict[str, Any] = {
    "integration_owner": INTEGRATION_OWNER_EXECUTION,
    "architecture": {
        "integration_owner": INTEGRATION_OWNER_EXECUTION,
        "integ_registration_owner": "execution_total_merger",
        "qa_final_executor": "execution_total_merger",
    },
    "authority": {
        "e8_tech_receive_issuer": "execution_total_merger",
        "e8_milestone_activation_issuer": "execution_total_merger",
        "integ_verifier": "execution_total_merger",
        "qa_final_executor": "execution_total_merger",
    },
    "lifecycle": {
        "requirement_defect_routing": "total_merge_suspended_req_defect_escalates_to_god",
        "module_split_policy": {
            "shared_generated_owner": "execution_total_merger",
        },
    },
}

DEFAULT_INTEGRATION_POLICY: Dict[str, Any] = {
    "architecture": {
        "mode": "strict_decoupled_control_and_execution_planes",
        "orchestrator_produces_game_artifacts": False,
        "tech_bootstrap_owner": "execution_bootstrap_group",
        "integ_registration_owner": "orchestrator_deterministic_registry",
        "qa_final_executor": "orchestrator_builtin_verifier",
    },
    "authority": {
        "e1_dispatch_issuer": "orchestrator",
        "e1_control_issuer": "orchestrator",
        "e8_tech_receive_issuer": "orchestrator",
        "e8_milestone_activation_issuer": "orchestrator",
        "e8_milestone_approver": "human_director",
        "integ_verifier": "orchestrator",
        "qa_final_executor": "orchestrator",
        "g4_approver": "human_director",
        "g4_retains_release_and_reject": True,
    },
    "transport": {
        "mode": "decoupled_spool_or_http_with_artifact_blob_store",
        "protocol": PROTOCOL_V2,
        "interface_version": INTERFACE_VERSION_V3,
        "artifact_delivery": "content_addressed_blob_ref_with_inline_fallback",
        "max_message_bytes": MAX_MESSAGE_BYTES,
        "auth_and_keys": {
            "mechanism": "directional_hmac_sha256_env_vars",
            "key_rotation_days": 30,
        },
        "ack_semantics": {
            "persist_before_ack": True,
            "idempotent_once_only": True,
            "reject_and_audit_conflicting_event_id": True,
        },
    },
    "lifecycle": {
        "remote_live_ai_enabled": True,
        "remote_real_e8_enabled": True,
        "remote_delta_upgrade": "e1_control_revoke_spec_and_reissue",
        "post_delivery_rework": "e1_control_rework_task_preserves_git_history",
        "requirement_defect_routing": "e8_suspended_req_defect_escalates_to_g3_cr",
        "module_split_policy": {
            "multi_group_per_gdd_module_v2": True,
            "pure_non_system_groups_allowed": True,
            "shared_generated_owner": "orchestrator",
            "integ_trigger_when_split": "after_all_module_subgroups_milestone_active",
        },
    },
    "non_blocking_params": {
        "pending_review_reminder_hours": 48,
        "rework_dispute_window_minutes": 30,
        "freeze_timeout_hours": 72,
    },
    "checks": {
        "registry_path": "docs/execution_checks.v1.yaml",
        "check_version": CHECK_VERSION,
        "evidence_archive_subdir": "evidence",
        "audio_duration_tolerance_sec": 0.5,
        "audio_clip_peak_16bit": 32767,
        "require_real_e8": False,
    },
}


def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def resolve_integration_owner(
    config: Optional[Dict[str, Any]] = None,
    *,
    explicit: Optional[str] = None,
) -> str:
    """Resolve the single-writer integration owner (see module docstring).

    Raises ValueError on an explicitly configured value outside
    ``INTEGRATION_OWNERS`` -- fail fast instead of silently dual-writing.
    Absent everywhere -> ``DEFAULT_INTEGRATION_OWNER`` ("execution"), so old
    construction points and old configs keep working unchanged.
    """
    cfg = config if isinstance(config, dict) else {}
    nested = cfg.get("execution_integration")
    candidates = (
        ("integration_owner argument", explicit),
        ("config.integration_owner", cfg.get("integration_owner")),
        (
            "config.execution_integration.integration_owner",
            nested.get("integration_owner") if isinstance(nested, dict) else None,
        ),
        (f"env {INTEGRATION_OWNER_ENV}", os.environ.get(INTEGRATION_OWNER_ENV)),
    )
    for source, raw in candidates:
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            continue
        owner = str(raw).strip().lower()
        if owner not in INTEGRATION_OWNERS:
            raise ValueError(
                f"integration_owner 配置无效（来源 {source}）: {raw!r}，"
                f"只许 {sorted(INTEGRATION_OWNERS)}。"
            )
        return owner
    return DEFAULT_INTEGRATION_OWNER


def resolve_integration_policy(config: Dict[str, Any]) -> Dict[str, Any]:
    override = config.get("execution_integration")
    if isinstance(override, dict):
        policy = _deep_merge(DEFAULT_INTEGRATION_POLICY, override)
    else:
        policy = _deep_merge(DEFAULT_INTEGRATION_POLICY, {})
    # The owner switch itself is not part of the policy wording: never leak a
    # raw config echo of it into the descriptor.
    policy.pop("integration_owner", None)
    if resolve_integration_owner(config) == INTEGRATION_OWNER_ORCHESTRATOR:
        # Legacy rollback: wording byte-identical to the pre-switch policy.
        return policy
    return _deep_merge(policy, _EXECUTION_OWNER_POLICY)


def build_handoff_contract_descriptor(
    session: SessionState,
    bundle: HandoffBundle,
    execution_overview: Dict[str, Any],
    baseline_info: Dict[str, Any],
    config: Dict[str, Any],
    base_dir: Path,
) -> Dict[str, Any]:
    """Build deterministic orchestrator-to-execution v2 contract descriptor."""
    policy = resolve_integration_policy(config)
    check_config = build_project_check_config(session, bundle, config, base_dir)

    plan = execution_overview.get("plan", {})
    groups_map = plan.get("groups", {})
    dispatched = execution_overview.get("dispatched", {})

    group_mappings: List[Dict[str, Any]] = []
    for gid, entry in sorted(groups_map.items()):
        live = dispatched.get(gid) or {}
        group_mappings.append(
            {
                "group_id": gid,
                "group_kind": entry.get("group_kind", "production"),
                "gdd_ref": entry.get("gdd_ref"),
                "checkpoint": entry.get("checkpoint"),
                "task_ids": list(entry.get("task_ids", [])),
                "depends_on": list(entry.get("depends_on", [])),
                "disciplines_present": list(entry.get("disciplines_present", [])),
                "reuse_groups": list(entry.get("reuse_groups", [])),
                "status": live.get("status", "PENDING"),
                "candidate_commit": live.get("candidate_commit"),
                "milestone_active": live.get("status") == "MILESTONE_ACTIVE",
            }
        )

    write_ceilings = {
        tid: list(t.writable_paths)
        for tid, t in sorted(session.tasks.items())
        if t.writable_paths
    }

    descriptor: Dict[str, Any] = {
        "schema_version": "orchestrator_execution_handoff/v2",
        "project_id": session.project_id,
        "spec_version": session.spec_version,
        "parent_version": session.parent_version,
        "project_state": session.project_state.value,
        "canonical_sha256": session.canonical_sha256,
        "plan_graph_sha256": plan.get("graph_sha256"),
        "baseline": baseline_info,
        "policy": policy,
        "write_scope_ceilings": write_ceilings,
        "group_mappings": group_mappings,
        "check_config_sha256": check_config["config_sha256"],
        "check_count": len(check_config["checks"]),
    }
    descriptor["descriptor_sha256"] = stable_json_sha256(descriptor)
    return descriptor
