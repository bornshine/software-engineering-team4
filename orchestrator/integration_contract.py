"""Orchestrator-side handoff contract v2 descriptor (pure decoupled L2 <-> L3)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

from se_contracts.check_registry import CHECK_VERSION, build_project_check_config
from se_contracts.hashing import stable_json_sha256
from se_contracts.protocol import INTERFACE_VERSION_V3, MAX_MESSAGE_BYTES, PROTOCOL_V2
from se_contracts.schemas import HandoffBundle, SessionState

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


def resolve_integration_policy(config: Dict[str, Any]) -> Dict[str, Any]:
    override = config.get("execution_integration")
    if isinstance(override, dict):
        return _deep_merge(DEFAULT_INTEGRATION_POLICY, override)
    return _deep_merge(DEFAULT_INTEGRATION_POLICY, {})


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
