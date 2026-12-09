"""Orchestrator-side handoff contract, authority matrix, and production integration policy."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

from .check_registry import CHECK_VERSION, build_project_check_config
from .handoff_loader import stable_json_sha256
from .schemas import HandoffBundle, SessionState

DEFAULT_INTEGRATION_POLICY: Dict[str, Any] = {
    "authority": {
        "e1_dispatch_issuer": "orchestrator",
        "e8_tech_receive_issuer": "orchestrator",
        "e8_milestone_activation_issuer": "orchestrator",
        "e8_milestone_approver": "human_director",
        "integ_executor": "orchestrator",
        "qa_final_executor": "orchestrator",
        "g4_approver": "human_director",
        "g4_retains_release_and_reject": True,
    },
    "transport": {
        "mode": "controlled_shared_directory",
        "protocol": "exec-e1-e8-spool/v1",
        "interface_version": "exec-v2",
        "sync_trigger": "request_triggered",
        "max_message_bytes": 16 * 1024 * 1024,
        "max_file_bytes": 16 * 1024 * 1024,
        "retention_hours": 168,
        "replay_window_hours": 72,
        "retry_policy": {"max_attempts": 5, "backoff_base_sec": 2},
        "alert_owner": {
            "dispatch_and_receive": "orchestrator",
            "ack_timeout": "orchestrator",
            "worker_claim_and_submit": "execution",
        },
        "auth_and_keys": {
            "pilot_mechanism": "directional_hmac_sha256_env_vars",
            "key_rotation_days": 30,
            "production_cross_host_requirement": "per_role_identity_tls_and_kms_rotation",
            "artifact_confidentiality": "restricted_dir_acl_in_pilot_tls_encryption_required_in_cross_host_prod",
        },
        "ack_semantics": {
            "persist_before_ack": True,
            "idempotent_once_only": True,
            "reject_and_audit_conflicting_event_id": True,
        },
    },
    "lifecycle": {
        "authorization_rotation": "stop_old_channel_and_reissue_on_new_channel_for_remote_pilot",
        "same_spec_replan": "cas_by_plan_revision_and_graph_sha256_same_process_only",
        "spec_upgrade_delta": "formal_delta_rfc_clean_git_required_old_receipts_audit_only",
        "post_delivery_rework": "g4_reject_tasks_or_milestone_reject_preserves_git_history_and_revokes_old_receipt",
        "module_split_policy": {
            "single_group_per_gdd_module_v1": True,
            "shared_generated_owner": "orchestrator",
            "integ_trigger_when_split": "after_all_module_subpackages_accepted",
            "dependency_release_condition": "all_upstream_subpackages_milestone_active",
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
    execution_snapshot: Dict[str, Any],
    baseline_info: Dict[str, Any],
    config: Dict[str, Any],
    base_dir: Path,
) -> Dict[str, Any]:
    """
    Build the complete orchestrator-to-execution production handoff descriptor
    aligned with the 2026-12-08 handoff checklist (Sections I, II, III).
    """
    policy = resolve_integration_policy(config)
    check_config = build_project_check_config(session, bundle, config, base_dir)

    plan = execution_snapshot.get("plan", {})
    dispatched = execution_snapshot.get("groups", {})

    group_mappings: List[Dict[str, Any]] = []
    for entry in plan.get("groups", []):
        gid = entry["group_id"]
        live_group = dispatched.get(gid)
        delivery = (live_group or {}).get("delivery")
        group_mappings.append({
            "group_id": gid,
            "gdd_ref": entry.get("gdd_ref"),
            "checkpoint": entry.get("checkpoint"),
            "business_milestones": list(entry.get("business_milestones", [])),
            "task_ids": list(entry.get("task_ids", [])),
            "depends_on": list(entry.get("depends_on", [])),
            "external_tasks": list(entry.get("external_tasks", [])),
            "status": entry.get("status"),
            "authorization_id": (live_group or {}).get("manifest", {}).get("authorization_id"),
            "manifest_revision_seq": (live_group or {}).get("manifest", {}).get("revision_seq"),
            "verified_upstream_receipts": (live_group or {}).get("upstream", {}),
            "delivery_status": (delivery or {}).get("status"),
            "candidate_commit": (delivery or {}).get("candidate_commit"),
            "package_sha256": (delivery or {}).get("package_sha256"),
        })

    tech_task = session.tasks.get("TECH-001")
    project_input = {
        "project_id": session.project_id,
        "spec_version": session.spec_version,
        "parent_version": session.parent_version,
        "canonical_sha256": session.canonical_sha256,
        "project_state": session.project_state.value,
        "task_graph": {
            "graph_sha256": plan.get("graph_sha256"),
            "plan_revision_seq": plan.get("revision_seq", 0),
            "node_count": len(session.tasks),
            "edge_count": len(session.edges),
            "edges": session.edges,
            "source_tasks": [
                {
                    "task_id": t.task_id,
                    "kind": t.kind.value,
                    "req_id": t.req_id,
                    "gdd_ref": t.gdd_ref,
                    "depends_on": list(t.depends_on),
                    "state": t.state.value,
                    "write_scope_ceiling": list(t.writable_paths),
                }
                for t in sorted(session.tasks.values(), key=lambda x: x.task_id)
            ],
        },
        "technical_contracts": {
            "tech_profile_ref": session.tech_profile_ref,
            "tech_profile_sha256": stable_json_sha256(
                session.tech_profile.model_dump(mode="json", exclude={"confirmed_at", "confirmed_by"})
            ),
            "tech_profile": session.tech_profile.model_dump(mode="json"),
            "contract_sha256": dict(session.contract_sha256),
            "tech_base_commit": tech_task.last_commit if tech_task else None,
            "integration_baseline_sha256": baseline_info.get("integration_baseline_sha256"),
        },
        "source_write_scope_ceilings": {
            tid: list(task.writable_paths)
            for tid, task in sorted(session.tasks.items())
        },
        "group_checkpoint_mapping": group_mappings,
    }

    descriptor = {
        "schema_version": "orchestrator_execution_handoff/v1",
        "project_id": session.project_id,
        "spec_version": session.spec_version,
        "remote_role": execution_snapshot.get("remote_role"),
        "authority_matrix": policy["authority"],
        "project_input": project_input,
        "workspace_baseline": baseline_info,
        "project_check_config": check_config,
        "transport_and_ack_policy": policy["transport"],
        "lifecycle_and_revocation": policy["lifecycle"],
        "non_blocking_params": policy["non_blocking_params"],
        "acceptance_sequence": {
            "round_1": "mock_e1_auth_e8_delivery_durable_ack_once_only_and_main_merge_gate",
            "round_2": "xiyou_project_verification_single_task_integ_qa_final_replay_and_build_smoke_logs",
            "out_of_scope_for_this_round": ["real_execution_ai", "independent_acceptance_ai", "external_billing"],
        },
    }
    descriptor["descriptor_sha256"] = stable_json_sha256(descriptor)
    return descriptor
