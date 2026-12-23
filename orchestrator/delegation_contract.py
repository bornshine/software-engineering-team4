"""Delivery directive: what the execution layer is asked to own when v6 architecture mode is on.

v6 moves *delivery responsibility* to the execution layer: self-verification, merging the
candidate into the integration branch and committing (入库).  The orchestrator keeps the
independent QA gate (E8) until the execution layer declares the delegation capabilities;
this module only builds the machine-readable directive placed at the top level of E1.

Compatibility: ``execution_plane`` v2 validates only known payload keys for
``group_dispatched`` and ignores extra top-level keys (see
``execution_plane/service.py`` handler ``kind == "group_dispatched"``), so adding this
block does not break the current execution layer.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, Iterable, List, Mapping, Optional

from se_contracts.hashing import stable_json_sha256

from .integration_contract import INTEGRATION_OWNER_ORCHESTRATOR, resolve_integration_owner

DELIVERY_DIRECTIVE_SCHEMA = "delivery-directive/v1"
MERGE_AUDIT_RECEIPT_SCHEMA = "merge-audit-receipt/v1"
DELEGATION_CAPABILITIES = ("self_verify", "self_merge", "self_commit")
LEGACY_EXECUTOR_CAPABILITIES = ("e1_e8_verify", "l3_candidate_only")
_HEX40 = re.compile(r"^[0-9a-f]{40}$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
REQUIRED_RECEIPT_FIELDS = (
    "candidate_id",
    "group_id",
    "authorization_id",
    "revision_seq",
    "integration_base",
    "git_commit_sha",
    "git_tree_sha",
    "target_branch",
    "merged_by",
    "merged_at",
    "task_ids",
    "verification_summary",
    "evidence_sha256",
    "artifact_manifest_sha256",
)


def evidence_sha256(evidence: Any) -> str:
    """Canonical digest the execution layer must publish as receipt.evidence_sha256."""
    return stable_json_sha256(evidence)


def validate_merge_audit_receipt(
    receipt: Any,
    *,
    group_id: str,
    authorization_id: str,
    revision_seq: Any,
    task_ids: Iterable[str],
    group_kind: str = "production",
    baseline: Optional[str] = None,
    manifest_sha256: Optional[str] = None,
    candidate_id: Optional[str] = None,
    verification_evidence: Any = None,
    config: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Audit an execution-layer ``merge_audit_receipt`` (no trust: binding + evidence checks).

    Returns ``{"valid": bool, "errors": [...], "receipt": normalized|None}``.  Git ground-truth
    (commit/tree/base/target-branch reachability) is verified by the orchestrator separately.
    """
    cfg = normalize_delegation_config(config)
    errors: List[str] = []

    def err(msg: str) -> None:
        errors.append(msg)

    if not isinstance(receipt, Mapping):
        return {"valid": False, "errors": ["merge_audit_receipt 必须是对象"], "receipt": None}
    missing = [k for k in REQUIRED_RECEIPT_FIELDS if k not in receipt]
    if missing:
        err(f"缺少必填字段: {missing}")
    r = dict(receipt)

    def nonempty_str(key: str) -> str:
        value = r.get(key)
        if not isinstance(value, str) or not value.strip():
            err(f"{key} 必须是非空字符串")
            return ""
        return value.strip()

    for key in ("candidate_id", "group_id", "authorization_id", "integration_base",
                "git_commit_sha", "git_tree_sha", "target_branch", "merged_by", "merged_at",
                "evidence_sha256", "artifact_manifest_sha256"):
        nonempty_str(key)

    if r.get("group_id") != group_id:
        err(f"group_id 不匹配: {r.get('group_id')!r} != {group_id!r}")
    if r.get("authorization_id") != authorization_id:
        err("authorization_id 与派单授权不匹配")
    if type(r.get("revision_seq")) is not int or r.get("revision_seq") != revision_seq:
        err(f"revision_seq 与派单修订不一致: {r.get('revision_seq')!r} != {revision_seq!r}")
    if r.get("target_branch") != cfg["target_branch"]:
        err(f"target_branch 与委托配置不一致: {r.get('target_branch')!r} != {cfg['target_branch']!r}")

    expected_tasks = [str(t) for t in task_ids]
    got_tasks = r.get("task_ids")
    if not isinstance(got_tasks, list) or not all(isinstance(t, str) for t in got_tasks) or len(set(got_tasks)) != len(got_tasks):
        err("task_ids 必须是无重复字符串列表")
    elif set(got_tasks) != set(expected_tasks):
        err(f"task_ids 与执行组不一致: {sorted(got_tasks)} != {sorted(expected_tasks)}")

    for key in ("git_commit_sha", "git_tree_sha", "integration_base"):
        value = r.get(key)
        if isinstance(value, str) and value and not _HEX40.match(value):
            err(f"{key} 必须是 40 位小写十六进制提交/树哈希")
    for key in ("evidence_sha256", "artifact_manifest_sha256"):
        value = r.get(key)
        if isinstance(value, str) and value and not _HEX64.match(value):
            err(f"{key} 必须是 64 位小写十六进制 sha256")

    if candidate_id is not None and r.get("candidate_id") != candidate_id:
        err("candidate_id 与交付 payload 不一致")
    if baseline is not None and r.get("integration_base") != baseline:
        err("integration_base 与交付 baseline 不一致")
    if manifest_sha256 is not None and r.get("artifact_manifest_sha256") != manifest_sha256:
        err("artifact_manifest_sha256 与交付 manifest_sha256 不一致")

    summary = r.get("verification_summary")
    checks: List[Dict[str, Any]] = []
    if not isinstance(summary, Mapping):
        err("verification_summary 必须是对象")
    else:
        nums = {}
        for key in ("total", "passed", "failed", "skipped"):
            value = summary.get(key)
            if type(value) is not int or value < 0:
                err(f"verification_summary.{key} 必须是非负整数")
            else:
                nums[key] = value
        raw_checks = summary.get("checks")
        if not isinstance(raw_checks, list) or not raw_checks:
            err("verification_summary.checks 必须是非空列表")
        else:
            for i, chk in enumerate(raw_checks):
                if not isinstance(chk, Mapping):
                    err(f"verification_summary.checks[{i}] 必须是对象")
                    continue
                name = chk.get("name")
                status = chk.get("status")
                ref = chk.get("evidence_ref")
                if not isinstance(name, str) or not name.strip():
                    err(f"verification_summary.checks[{i}].name 必须非空")
                if status != "PASS":
                    err(f"verification_summary.checks[{i}].status 必须为 PASS（实际 {status!r}）")
                if not isinstance(ref, str) or not ref.strip():
                    err(f"verification_summary.checks[{i}].evidence_ref 必须非空")
                checks.append(dict(chk))
            if len(nums) == 4:
                if nums["failed"] != 0:
                    err("存在失败的自检项，不能以委托回执交付")
                if nums["passed"] < 1:
                    err("verification_summary.passed 必须 >= 1")
                if nums["total"] != nums["passed"] + nums["failed"] + nums["skipped"]:
                    err("verification_summary.total 与 passed+failed+skipped 不一致")
                if nums["total"] != len(raw_checks):
                    err("verification_summary.total 与 checks 数量不一致")
                if nums["skipped"] != 0:
                    err("委托回执不允许 skipped > 0（自检项必须全部实际执行）")

    if not isinstance(verification_evidence, Mapping):
        err("交付 payload 必须携带 verification_evidence 对象用于复核 evidence_sha256")
    else:
        if verification_evidence.get("checks") != checks:
            err("verification_evidence.checks 与回执 verification_summary.checks 不一致")
        e_group = verification_evidence.get("group_id")
        if e_group is not None and e_group != group_id:
            err("verification_evidence.group_id 与执行组不一致")
        if isinstance(r.get("evidence_sha256"), str) and _HEX64.match(r["evidence_sha256"]):
            try:
                actual = evidence_sha256(verification_evidence)
            except Exception as exc:  # pragma: no cover - defensive
                err(f"verification_evidence 无法规范化哈希: {exc}")
            else:
                if actual != r["evidence_sha256"]:
                    err("evidence_sha256 与 verification_evidence 摘要不一致")

    if errors:
        return {"valid": False, "errors": errors, "receipt": None}
    r["schema_version"] = MERGE_AUDIT_RECEIPT_SCHEMA
    return {"valid": True, "errors": [], "receipt": r}


def normalize_delegation_config(config: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    block: Mapping[str, Any] = {}
    if isinstance(config, Mapping):
        raw = config.get("delegation")
        if isinstance(raw, Mapping):
            block = raw
        elif "delegation" in config:
            logging.warning("delegation 配置须为对象")
    flags = {"l2_keeps_e8_gate", "require_receipt", "allow_l2_rework_on_failure"}
    strings = {"mode", "commit_author_email", "commit_message_template"}
    for key, value in block.items():
        if key not in flags | strings | {"target_branch"}:
            logging.warning("未知 delegation 配置键 %s", key)
        elif ((key in flags and not isinstance(value, bool))
              or (key in strings and (not isinstance(value, str) or not value.strip()))):
            logging.warning("delegation.%s 配置值非法", key)
    branch = block.get("target_branch", "main")
    if (not isinstance(branch, str) or not branch or branch in {"@", "HEAD"}
            or branch.startswith("-") or branch.endswith(".") or ".." in branch or "@{" in branch
            or re.search(r"[\x00-\x20\x7f~^:?*\[\\]", branch)
            or any(not part or part.startswith(".") or part.endswith(".lock") for part in branch.split("/"))):
        logging.warning("delegation.target_branch 非法")
        raise ValueError("delegation.target_branch 非法")
    mode = str(block.get("mode") or "delegated").lower()
    if mode not in ("delegated", "legacy"):
        logging.warning("delegation.mode 非法，使用 delegated")
        mode = "delegated"
    return {
        "mode": mode,
        # Whether L2 keeps running the independent E8 verification/merge gate this round.
        # True = current behaviour (safe fallback); delegated mode is negotiated dynamically
        # through merge_audit_receipt + executor capabilities in a later L3 release.
        "l2_keeps_e8_gate": bool(block.get("l2_keeps_e8_gate", True)),
        "target_branch": branch,
        "commit_author_email": str(block.get("commit_author_email") or "execution@local"),
        "commit_message_template": str(
            block.get("commit_message_template") or "[{spec_version}] {group_id}: {summary}"
        ),
        "require_receipt": bool(block.get("require_receipt", True)),
        "allow_l2_rework_on_failure": bool(block.get("allow_l2_rework_on_failure", True)),
    }


def build_delivery_directive(
    *,
    group_id: str,
    group_kind: str,
    task_ids: list[str],
    spec_version: str,
    spec_commit: str,
    architecture_directive: Optional[Mapping[str, Any]] = None,
    quality_directives: Optional[Mapping[str, Any]] = None,
    config: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Return the delivery directive attached to E1 top level (schema delivery-directive/v1)."""
    cfg = normalize_delegation_config(config)
    l2_fallback = cfg["l2_keeps_e8_gate"] and resolve_integration_owner(config) == INTEGRATION_OWNER_ORCHESTRATOR
    modules = [str(m) for m in (architecture_directive or {}).get("module_ids") or []]
    xintegr = [str(x.get("node_id")) for x in (architecture_directive or {}).get("xintegr_targets") or []]
    return {
        "schema_version": DELIVERY_DIRECTIVE_SCHEMA,
        "group_id": group_id,
        "group_kind": group_kind,
        "spec_version": spec_version,
        "spec_commit": spec_commit,
        "mode": cfg["mode"],
        "module_ids": modules,
        "task_ids": list(task_ids),
        "delegation": {
            "owner": "execution_layer",
            "capabilities_required": list(DELEGATION_CAPABILITIES),
            "capabilities_legacy": list(LEGACY_EXECUTOR_CAPABILITIES),
            "posture": (
                "execution layer self-verifies, merges into the target branch and commits; "
                "L2 audits the merge_audit_receipt (binding + evidence digest + git ground truth) "
                "and skips rebuild/merge when it is valid. L2 can use the legacy E8 gate "
                "without a receipt when it owns integration and l2_keeps_e8_gate is enabled."
                if cfg["mode"] == "delegated"
                else "legacy E1/E8: execution layer returns candidate artifacts, L2 verifies and merges"
            ),
            "l2_keeps_e8_gate": cfg["l2_keeps_e8_gate"],
            "fallback_without_receipt": "run L2 legacy E8 gate" if l2_fallback else "reject delivery (DELEGATED_RECEIPT_REQUIRED)",
        },
        "responsibilities": {
            "self_check": {
                "required": True,
                "must_run": [
                    "task-level L1 / build / smoke on the candidate tree",
                    "each task's acceptance_focus (see architecture_directive.tasks[*].acceptance_focus)",
                    "quality directives of the tasks in this group (see quality_directives.tiers)",
                ],
                "must_report": ["checks[*].name", "checks[*].status", "checks[*].evidence_ref"],
                "failure_policy": "do not deliver a red candidate; report REWORK_NEEDED with failed checks",
            },
            "merge": {
                "required": True,
                "target_branch": cfg["target_branch"],
                "integration_base": spec_commit,
                "strategy": "fast-forward or merge commit from candidate tree; resolve conflicts inside the module write scopes only",
                "conflict_policy": "stop and report MERGE_CONFLICT with conflicting paths; never force-push",
                "must_not_merge": ["other groups' unfinished modules", "files outside task writable_paths"],
            },
            "commit": {
                "required": True,
                "author": cfg["commit_author_email"],
                "message_template": cfg["commit_message_template"],
                "must_include": ["group_id", "module_ids", "task_ids", "candidate_tree_sha", "verification_evidence_sha256"],
            },
            "receipt": {
                "required": cfg["require_receipt"],
                "schema_version": MERGE_AUDIT_RECEIPT_SCHEMA,
                "transport": (
                    "task_package_delivered payload additive fields `merge_audit_receipt` (object) "
                    "and `verification_evidence` (object with the same checks list)"
                ),
                "fields": list(REQUIRED_RECEIPT_FIELDS),
                "verification_summary_items": ["total", "passed", "failed", "skipped", "checks"],
                "checks_item_fields": ["name", "status", "evidence_ref"],
                "evidence_binding": (
                    "evidence_sha256 = sha256(canonical JSON of verification_evidence); "
                    "verification_evidence.checks must equal verification_summary.checks; "
                    "every check status must be PASS; skipped must be 0"
                ),
                "git_ground_truth": (
                    "L2 verifies git_commit_sha exists in the project sandbox, git_tree_sha equals its tree, "
                    "integration_base is an ancestor of it, and the commit is reachable from target_branch"
                ),
                "on_missing_receipt": (
                    "L2 treats the delivery as legacy candidate and keeps the E8 gate"
                    if l2_fallback
                    else "L2 rejects the delivery (DELEGATED_RECEIPT_REQUIRED)"
                ),
            },
        },
        "coordination": {
            "cross_module_tasks": xintegr,
            "note": "cross-module integration checkpoints (XINTEG) are listed per group; the execution layer should keep the interfaces declared in architecture_directive.cross_module_links stable until those checkpoints pass",
        },
        "compat": {
            "legacy_execution_layer": (
                "execution_plane v2 ignores unknown top-level E1 keys; it keeps returning candidate artifacts, "
                "and L2 keeps the E8 independent verification/merge path (safe fallback)"
            ),
            "delegated_execution_layer": (
                "expected from L3 v3: implement the responsibilities above and return merge_audit_receipt"
            ),
        },
    }


__all__ = [
    "DELIVERY_DIRECTIVE_SCHEMA",
    "MERGE_AUDIT_RECEIPT_SCHEMA",
    "DELEGATION_CAPABILITIES",
    "REQUIRED_RECEIPT_FIELDS",
    "evidence_sha256",
    "normalize_delegation_config",
    "build_delivery_directive",
    "validate_merge_audit_receipt",
]
