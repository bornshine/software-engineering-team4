"""Compile a frozen handoff's acceptance intent without inventing measurements."""

import re
from copy import deepcopy
from decimal import Decimal
from uuid import UUID

from .hashing import stable_json_sha256
from .schemas import OrchestratorError
from .write_scope import get_scenario_dir


CONTRACT_SCHEMA = "acceptance-contract/v1"
_SOURCE_ID = re.compile(r"^\[([\w-]+-AC\d+)\]\s*")
_STRENGTH = re.compile(r"^\[(HARD|ADVISORY|TARGET(?:\s+range=[^\]]+)?)\]\s*", re.I)
_RANGE = re.compile(r"(-?\d+(?:\.\d+)?)\s*~\s*(-?\d+(?:\.\d+)?)")
_NUMBER = re.compile(r"(?<![A-Za-z0-9_])-?\d+(?:\.\d+)?(?![A-Za-z0-9_])")


def compile_contract(task_entries, deliverables, registry, approval, *, handoff_version):
    tasks = {}
    for entry in task_entries:
        req_id = entry["req_id"]
        requirement = deliverables.get(req_id)
        items = []
        path = f"{get_scenario_dir(req_id)}index.yaml" if entry["kind"] == "SYS" and req_id else None
        if path not in approval["files"]:
            path = None
        for index, source_text in enumerate(getattr(requirement, "acceptance_criteria", ()), 1):
            ac_id = f"{req_id}-AC{index}"
            source_id = ac_id
            statement = source_text.strip()
            label = "HARD"
            for prefix in (_SOURCE_ID, _STRENGTH, _SOURCE_ID):
                match = prefix.match(statement)
                if match is not None:
                    if prefix is _SOURCE_ID:
                        source_id = match[1]
                    else:
                        label = match[1]
                    statement = statement[match.end():]
            strength = label.split()[0].upper()
            # Preserve ordered replay aliases; explicit upstream IDs are provenance.
            check_ref = {"check_config_sha256": registry["check_config_sha256"]}
            if path:
                check_ref.update(scenario_path=path, scenario_sha256=approval["files"][path]["sha256"],
                                 scenario_ac_id=ac_id)
            bounds = _RANGE.fullmatch(label.split("=", 1)[1]) if "=" in label else None
            items.append({
                "ac_id": ac_id, "source_req_id": req_id, "source_ac_id": source_id,
                "source_text": source_text, "observable_statement": statement or source_text,
                "strength": strength,
                "range": list(bounds.groups()) if bounds else None,
                "check_type": "replay_scenario" if path else "qa_rubric",
                "check_ref": check_ref,
                "evidence_required": ["candidate_artifacts", "independent_qa"] + (["approved_replay"] if path else []),
                "translation_note": ("Approved replay and independent artifact review." if path
                                     else "Independent review against candidate artifacts."),
            })
        if items:
            tasks[entry["task_id"]] = items
    return {"schema_version": CONTRACT_SCHEMA, "version": 1, "handoff_version": handoff_version,
            "tasks": tasks, "change_log": []}


def contract_context(published_plan, task_id):
    acceptance = (published_plan or {}).get("acceptance") or {}
    basis = acceptance.get("acceptance_basis") or {}
    contract = basis.get("acceptance_contract")
    if contract is None:
        return {}
    items = deepcopy(contract["tasks"].get(task_id, []))
    result = {
        "acceptance_contract_version": contract["version"],
        "acceptance_contract_sha256": stable_json_sha256(contract),
        "acceptance_basis_sha256": acceptance["acceptance_basis_sha256"],
        "acceptance_items": items,
    }
    if items:
        result["acceptance_criteria"] = [
            {"ac_id": item["ac_id"], "text": item["observable_statement"], "strength": item["strength"]}
            for item in items
        ]
    mode = frozen_numeric_grounding_mode(published_plan)
    if mode is not None:
        result["numeric_grounding_mode"] = mode
    return result


def frozen_numeric_grounding_mode(published_plan):
    basis = ((published_plan or {}).get("acceptance") or {}).get("acceptance_basis") or {}
    rule = next((entry for entry in basis.get("deterministic_checks") or []
                 if entry.get("id") == "SYS.NUMERIC.GROUNDING" and entry.get("applicable")), None)
    return rule["thresholds"]["mode"] if rule else None


def validate_change_request(request, plan, task_id):
    """Validate the proposal against the current criterion and published basis."""
    def fail(reason):
        raise OrchestratorError("ERR_CRITERIA_CHANGE_REQUEST", reason)

    compiled = contract_context(plan, task_id)
    if not isinstance(request, dict) or not compiled.get("acceptance_items"):
        fail("CCR 需要当前发布计划内的编译验收项。")
    try:
        request_id = str(UUID(request.get("request_id", "")))
    except (ValueError, TypeError, AttributeError):
        fail("CCR request_id 必须为 UUID。")
    if request["request_id"] != request_id or request.get("task_id") != task_id:
        fail("CCR 任务或请求编号无效。")
    for key in ("acceptance_basis_sha256", "acceptance_contract_sha256"):
        if request.get(key) != compiled[key]:
            fail("CCR 引用了旧验收依据。")
    item = next((item for item in compiled["acceptance_items"] if item["ac_id"] == request.get("ac_id")), None)
    if item is None or any(request.get(key) != item[key] for key in ("source_req_id", "source_ac_id")):
        fail("CCR 验收项或 L1 来源不匹配。")
    if request.get("original_standard") != item["observable_statement"]:
        fail("CCR 原标准与冻结契约不符。")
    if request.get("change_type") not in {
            "CLARIFY", "TIGHTEN", "EQUIVALENT_MEASUREMENT", "IN_ENVELOPE_TARGET",
            "RELAX_OUT_OF_ENVELOPE", "L1_CHANGE"}:
        fail("CCR 变更类型无效。")
    for key in ("proposed_standard", "replacement_verification", "preserved_invariants",
                "risk_and_impact", "reproduction"):
        value = request.get(key)
        if not isinstance(value, str) or not value.strip() or len(value) > 4000:
            fail(f"CCR 需要有效的 {key}。")
    for key in ("attempt", "attempt_count"):
        if type(request.get(key)) is not int or request[key] < 1:
            fail(f"CCR 需要正整数 {key}。")
    tried = request.get("attempted_solutions")
    if (not isinstance(tried, list) or not 1 <= len(tried) <= 20
            or any(not isinstance(value, str) or not value.strip() or len(value) > 1000 for value in tried)):
        fail("CCR 需要列出已尝试方案。")
    evidence = request.get("evidence")
    if (not isinstance(evidence, list) or not 1 <= len(evidence) <= 20
            or any(not isinstance(ref, dict) or set(ref) != {"check_id", "path", "sha256"}
                   or not isinstance(ref["check_id"], str) or not ref["check_id"].strip()
                   or not isinstance(ref["path"], str) or not ref["path"].strip()
                   or not isinstance(ref["sha256"], str) or re.fullmatch("[0-9a-f]{64}", ref["sha256"]) is None
                   for ref in evidence)):
        fail("CCR 缺少检查 ID、证据路径或产物摘要。")
    return item


def normalize_envelope_policy(raw):
    policy = raw if isinstance(raw, dict) else {}
    kinds = policy.get("task_kinds")
    kinds = sorted(set(kinds) & {"ART", "AUD", "NAR", "SYS"}) if (
        isinstance(kinds, list) and all(isinstance(kind, str) for kind in kinds)) else []
    cap = policy.get("max_auto_approvals", 2)
    cap = cap if type(cap) is int and 0 <= cap <= 2 else 0
    return {"policy_id": "L2_ENVELOPE_POLICY/v1",
            "enabled": policy.get("enabled") is True and bool(kinds) and cap > 0,
            "task_kinds": kinds, "max_auto_approvals": cap}


def check_envelope(plan, request, item, task_kind):
    """Identify a mechanically provable target change within the frozen policy."""
    basis = plan["acceptance"]["acceptance_basis"]
    policy = basis.get("envelope_policy") or {}
    if not policy.get("enabled") or task_kind not in policy["task_kinds"]:
        return "policy_disabled"
    contract = basis["acceptance_contract"]
    if sum(change.get("task_id") == request["task_id"]
           for change in contract["change_log"]) >= policy["max_auto_approvals"]:
        return "approval_limit"
    if item["strength"] == "HARD":
        return "hard_criterion"
    if item["check_type"] != "qa_rubric":
        return "protected_measurement"
    if request["change_type"] != "IN_ENVELOPE_TARGET" or item["strength"] != "TARGET" or not item["range"]:
        return "requires_independent_review"
    before, after = item["observable_statement"], request["proposed_standard"]
    old, new = list(_NUMBER.finditer(before)), list(_NUMBER.finditer(after))
    if len(old) != 1 or len(new) != 1 or (
            before[:old[0].start()], before[old[0].end():]) != (after[:new[0].start()], after[new[0].end():]):
        return "measurement_changed"
    lo, hi = map(Decimal, item["range"])
    if not lo <= Decimal(new[0][0]) <= hi:
        return "target_outside_range"
    if Decimal(new[0][0]) == Decimal(old[0][0]):
        return "unchanged"
    return "target_in_envelope"
