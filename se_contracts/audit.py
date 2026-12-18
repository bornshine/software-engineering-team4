"""Shared A-3 policy. Only the local signing account can confer a waiver.

A digest carried *inside* an untrusted package can be recomputed by its sender.
Keep a receipt for the complete approved manifest outside the import directory.
"""
import hashlib
import json
from pathlib import Path

from .schemas import Manifest


def fingerprint(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def _receipt(manifest):
    return Path.home() / ".se-contracts" / "audit-approvals" / fingerprint(manifest.model_dump(mode="json"))


def record_approval(manifest: Manifest):
    receipt = _receipt(manifest)
    receipt.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    receipt.touch(mode=0o600)


def interceptors_accepted(manifest: Manifest) -> bool:
    checks = manifest.interceptors_passed.model_dump()
    override = manifest.human_audit_override
    if override is None:
        return all(value is not False for value in checks.values())

    sig = manifest.approval_signature
    report = override.report
    if (not _receipt(manifest).is_file()
            or override.approved_by != sig.approved_by or override.approved_at != sig.approved_at
            or override.canonical_sha256 != manifest.canonical_sha256
            or override.report_sha256 != fingerprint(report)
            or report.get("passed") is not False or report.get("fuse_tripped_for_human") is not True):
        return False
    blockers = [i for i in report["issues"] if i["severity"] == "BLOCKING"]
    if (not blockers or any(i["layer"] != "4B_EXPERIENCE" for i in blockers)
            or override.issue_ids != [i["issue_id"] for i in blockers]):
        return False
    # Only the aggregate 4B flag can be false. All mechanical results,
    # including slot completeness (not present on legacy manifests), must pass.
    original = report["mechanical_checks"]
    return (original == dict(checks, five_slots_complete=True)
            and checks.pop("feasibility_cold_reader_audit") is False
            and all(checks.values()))
