"""Compile a frozen handoff's acceptance intent without inventing measurements."""

import re
from copy import deepcopy
from decimal import Decimal
from typing import Any, Dict, List, Optional
from uuid import UUID, uuid4

from .hashing import stable_json_sha256
from .schemas import OrchestratorError
from .write_scope import get_scenario_dir


CONTRACT_SCHEMA = "acceptance-contract/v1"
L1_ESCALATION_TRIGGER_SOURCE = "l1_contradiction_ccr"
DEFAULT_L1_RETRY_THRESHOLD = 2
AUTOMATED_IDENTITIES = {
    "l2_envelope_policy/v1", "orchestrator", "execution", "auto", "auto_approver", "system",
}
REVIEW_DECISIONS = {"APPROVE", "REJECT"}
REVIEW_ROLES = {"independent_qa", "human_director"}
_SOURCE_ID = re.compile(r"^\[([\w-]+-AC\d+)\]\s*")
_STRENGTH = re.compile(r"^\[(HARD|ADVISORY|TARGET(?:\s+range=[^\]]+)?)\]\s*", re.I)
_RANGE = re.compile(r"(-?\d+(?:\.\d+)?)\s*~\s*(-?\d+(?:\.\d+)?)")
_NUMBER = re.compile(r"(?<![A-Za-z0-9_])-?\d+(?:\.\d+)?(?![A-Za-z0-9_])")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


#: 可执行条款编译：L1 意图 -> 注册表检查 ID 的确定性映射（契约/注册表驱动，无游戏专属词）。
_CHECK_HINTS = {
    "NAR": (
        ("NAR.TEXT.LENGTH", re.compile(r"(?:不超过|≤|<=|字以内|上限|字数|字符数|长度|max[_ ]?chars)", re.I)),
        ("NAR.TEXT.FORBIDDEN", re.compile(r"(?:禁用|禁止出现|不得出现|禁用词|禁用字面|forbidden)", re.I)),
        ("NAR.INDEX.COVERAGE", re.compile(r"(?:index\.yaml|索引|逐条覆盖|覆盖.*(?:事件|状态)|trigger_event_ids|linked_state_ids)", re.I)),
    ),
    "ART": (
        ("ART.PALETTE", re.compile(r"(?:色板|配色|palette|十六进制|#[0-9a-f]{6})", re.I)),
        ("ART.FORMAT", re.compile(r"(?:格式|svg|png|jpe?g|webp|decode|可解码)", re.I)),
        ("ART.SIZE", re.compile(r"(?:尺寸|分辨率|像素|\d+\s*[x×]\s*\d+|\bpx\b|size_px)", re.I)),
        ("ART.REUSE.DECLARED", re.compile(r"(?:复用组|reuse_group|base_frame_id|基础帧)", re.I)),
        ("ART.STATE.STRUCT_DIFF", re.compile(r"(?:状态差异|状态可辨|结构差异|不同\s*state|state\s*variant)", re.I)),
    ),
    "AUD": (
        ("AUD.CLIP", re.compile(r"(?:削波|clipping|峰值|peak|32767)", re.I)),
        ("AUD.DURATION", re.compile(r"(?:时长|秒|duration|seconds?|length|循环长度)", re.I)),
        ("AUD.DECODE", re.compile(r"(?:wav|pcm|可解码|decode|可播放|16-bit)", re.I)),
    ),
    "SYS": (
        ("SYS.NUMERIC.GROUNDING", re.compile(r"(?:数值接地|数值出处|裸数值|grounding|硬编码数值)", re.I)),
    ),
}
_TARGET_MEASUREMENT_CHECK_ID = "TARGET.RANGE.MEASUREMENT"
_UNCOMPILED_REASON = "semantic_intent_no_deterministic_check"
VERDICT_OWNER_DETERMINISTIC = "deterministic"
VERDICT_OWNER_QA_RUBRIC = "qa_rubric"

#: 可注册检验匹配器表（T4）：外部/插件可经 ``register_check_matcher`` 追加
#: 自定义 ``task_kind -> check_id`` 匹配规则，不必改本文件硬编码。数值越小
#: 优先级越高；同优先级按注册先后。内置规则按 ``_CHECK_HINTS`` 顺序注册
#: 为 priority=100，向后兼容既有 statement 映射结果。
_CHECK_MATCHER_REGISTRY: Dict[str, List[Dict[str, Any]]] = {}
_CHECK_MATCHER_SEQ = 0


def register_check_matcher(task_kind: str, check_id: str, matcher: Any, *, priority: int = 100) -> Dict[str, Any]:
    """注册一个检验匹配器（regex 或 callable(statement)->bool）。

    返回注册记录（含 task_kind/check_id/priority）；相同 (task_kind, check_id)
    的重复注册按新条目生效（优先级更高或同优先级后来者覆盖）。无效输入抛 ValueError。
    """
    global _CHECK_MATCHER_SEQ
    kind = str(task_kind or "").strip().upper()
    cid = str(check_id or "").strip()
    if not kind or not cid:
        raise ValueError("register_check_matcher 需要非空 task_kind 与 check_id。")
    if matcher is None:
        raise ValueError("register_check_matcher 需要 matcher（regex 或 callable）。")
    if isinstance(matcher, str):
        matcher = re.compile(matcher, re.I)
    if not (hasattr(matcher, "search") or callable(matcher)):
        raise ValueError("matcher 必须是已编译/字符串 regex 或 callable(statement)->bool。")
    try:
        prio = int(priority)
    except (TypeError, ValueError) as exc:
        raise ValueError("priority 必须为整数。") from exc
    _CHECK_MATCHER_SEQ += 1
    entry = {
        "task_kind": kind,
        "check_id": cid,
        "matcher": matcher,
        "priority": prio,
        "order": _CHECK_MATCHER_SEQ,
    }
    _CHECK_MATCHER_REGISTRY.setdefault(kind, []).append(entry)
    return {k: entry[k] for k in ("task_kind", "check_id", "priority")}


def list_check_matchers(task_kind: Optional[str] = None) -> List[Dict[str, Any]]:
    """列出已注册匹配器（按生效优先级排序）：[{task_kind, check_id, priority}]。"""
    kinds = [str(task_kind).strip().upper()] if task_kind else sorted(_CHECK_MATCHER_REGISTRY)
    out: List[Dict[str, Any]] = []
    for kind in kinds:
        entries = sorted(
            _CHECK_MATCHER_REGISTRY.get(kind) or [],
            key=lambda e: (e["priority"], e["order"]),
        )
        for entry in entries:
            out.append({"task_kind": entry["task_kind"], "check_id": entry["check_id"],
                        "priority": entry["priority"]})
    return out


def _matcher_matches(matcher: Any, statement: str) -> bool:
    if hasattr(matcher, "search"):
        return bool(matcher.search(statement))
    try:
        return bool(matcher(statement))
    except Exception:
        return False


for _kind, _rules in _CHECK_HINTS.items():
    for _check_id, _pattern in _rules:
        register_check_matcher(_kind, _check_id, _pattern, priority=100)


def resolve_check_id(task_kind, statement):
    """Map an acceptance criterion to a real check-registry id (None when semantic only).

    按注册表（内置 + 动态注册）优先级依次匹配；匹配逻辑不再硬编码 if/elif。
    """
    kind = str(task_kind or "").upper()
    text = str(statement or "")
    entries = sorted(_CHECK_MATCHER_REGISTRY.get(kind) or [],
                     key=lambda e: (e["priority"], e["order"]))
    for entry in entries:
        if _matcher_matches(entry["matcher"], text):
            return entry["check_id"]
    return None


def _measurement_unit(statement):
    text = str(statement or "")
    if re.search(r"毫秒|\bms\b", text, re.I):
        return "ms"
    if re.search(r"秒|\bs\b|seconds?|duration|length", text, re.I):
        return "s"
    if re.search(r"字|字符|chars?", text, re.I):
        return "chars"
    if re.search(r"像素|\bpx\b", text, re.I):
        return "px"
    return "count"


def _compile_execution_fields(*, kind, strength, statement, path, check_ref, bounds):
    """Compile an acceptance item into an executable clause with structured evidence."""
    check_id = None
    thresholds = None
    evidence_spec = [{"source": "candidate_artifacts", "fields": ["path", "sha256"]}]
    warnings = []
    check_type = "qa_rubric"
    if path:
        check_type = "replay_scenario"
        check_id = "SYS.SCENARIO.REPLAY"
        check_ref["check_id"] = check_id
        measurement = {"kind": "scenario_replay", "scenario_path": path, "check_id": check_id}
        evidence_spec.append({"source": "approved_replay", "fields": ["scenario_id", "passed", "errors"]})
    elif strength == "TARGET":
        if bounds is not None:
            lo, hi = (float(Decimal(bounds.group(1))), float(Decimal(bounds.group(2))))
            thresholds = {"min": lo, "max": hi, "unit": _measurement_unit(statement)}
            resolved = resolve_check_id(kind, statement)
            check_id = resolved or _TARGET_MEASUREMENT_CHECK_ID
            check_ref["check_id"] = check_id
            measurement = {"kind": "numeric_range", "check_id": check_id, "min": lo, "max": hi,
                           "measured_field": "measured_value", "inclusive": True}
            evidence_spec.append({"source": "deterministic_check", "fields": ["check_id", "measured_value", "result"]})
        else:
            measurement = {"kind": "uncompiled", "reason": "target_missing_numeric_range"}
            warnings.append("target_missing_numeric_range")
    else:
        resolved = resolve_check_id(kind, statement)
        if resolved:
            check_type = "deterministic"
            check_id = resolved
            check_ref["check_id"] = check_id
            measurement = {"kind": "deterministic_check", "check_id": resolved}
            evidence_spec.append({"source": "deterministic_check", "fields": ["check_id", "result", "evidence"]})
        else:
            measurement = {"kind": "semantic_rubric", "reason": _UNCOMPILED_REASON}
            warnings.append(_UNCOMPILED_REASON)
    evidence_spec.append({"source": "independent_qa", "fields": ["ac_id", "result", "evidence"]})
    uncompiled = bool(warnings)
    if strength == "TARGET" and uncompiled:
        measurement = {"kind": "uncompiled", "reason": warnings[0]}
    # T4 裁决权归属：绑了确定性检查/批准回放/带明确 range 的 TARGET 条款
    # 由确定性证据裁决（deterministic）；uncompiled/纯语义条款由独立 QA
    # 按 rubric 语义评审（qa_rubric），两者绝不互相伪装覆盖。
    if uncompiled:
        verdict_owner = VERDICT_OWNER_QA_RUBRIC
    elif path or (strength == "TARGET" and bounds is not None) or (
            check_type == "deterministic" and bool(check_id)):
        verdict_owner = VERDICT_OWNER_DETERMINISTIC
    else:
        verdict_owner = VERDICT_OWNER_QA_RUBRIC
    return {
        "check_type": check_type,
        "check_id": check_id,
        "verdict_owner": verdict_owner,
        "thresholds": thresholds,
        "measurement": measurement,
        "evidence_spec": evidence_spec,
        "compiled": not uncompiled,
        "uncompiled": uncompiled,
        "uncompiled_code": warnings[0] if warnings else None,
        "uncompiled_reason": (
            "TARGET 缺少可解析的数值 range，无法编译为数值判定条款。" if strength == "TARGET" and uncompiled
            else ("无法映射到确定性检查器，保留语义评审并显式标注未编译。" if uncompiled else None)
        ),
    }


def compile_contract(task_entries, deliverables, registry, approval, *, handoff_version):
    tasks = {}
    compile_warnings = []
    for entry in task_entries:
        req_id = entry["req_id"]
        requirement = deliverables.get(req_id)
        items = []
        kind = entry["kind"]
        path = f"{get_scenario_dir(req_id)}index.yaml" if kind == "SYS" and req_id else None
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
            observable = statement or source_text
            compiled = _compile_execution_fields(
                kind=kind, strength=strength, statement=observable,
                path=path, check_ref=check_ref, bounds=bounds,
            )
            item = {
                "ac_id": ac_id, "source_req_id": req_id, "source_ac_id": source_id,
                "source_text": source_text, "observable_statement": observable,
                "strength": strength,
                "range": list(bounds.groups()) if bounds else None,
                "check_type": compiled.pop("check_type"),
                "check_ref": check_ref,
                "evidence_required": ["candidate_artifacts", "independent_qa"] + (["approved_replay"] if path else []),
                "translation_note": ("Approved replay and independent artifact review." if path
                                     else "Independent review against candidate artifacts."),
                **compiled,
            }
            if item["uncompiled"]:
                compile_warnings.append({
                    "task_id": entry["task_id"], "ac_id": ac_id, "strength": strength,
                    "code": item["uncompiled_code"], "message": item["uncompiled_reason"],
                })
            items.append(item)
        if items:
            tasks[entry["task_id"]] = items
    return {"schema_version": CONTRACT_SCHEMA, "version": 1, "handoff_version": handoff_version,
            "tasks": tasks, "change_log": [], "compile_warnings": compile_warnings}


MIGRATION_REPUBLISH_KIND = "MIGRATION_REPUBLISH"
_TASK_CHANGE_KINDS = {"in_envelope_target", "independent_review",
                      "human_adjudication"}


def _replay_previous_statements(previous, fresh_item, tid, ac_id):
    """Replay the recorded change chain over the fresh L1 clause; return effective text."""
    statement = fresh_item["observable_statement"]
    changes = previous.get("change_log") or []
    by_id = {entry.get("change_id"): entry for entry in changes if isinstance(entry, dict)}
    for change in changes:
        if not isinstance(change, dict):
            return None
        kind = change.get("kind")
        if change.get("task_id") not in (None, tid) or change.get("ac_id") not in (None, ac_id):
            continue
        if kind == "withdrawal":
            withdrew = by_id.get(change.get("withdraws_change_id")) or {}
            request = withdrew.get("request") or {}
            if statement != request.get("proposed_standard"):
                return None
            statement = change.get("restored_statement")
        elif kind in _TASK_CHANGE_KINDS or kind in (None, ""):
            request = change.get("request")
            if not isinstance(request, dict):
                return None
            if request.get("ac_id") != ac_id or request.get("task_id") != tid:
                continue
            if statement != request.get("original_standard"):
                return None
            statement = request.get("proposed_standard")
        elif kind == MIGRATION_REPUBLISH_KIND:
            continue
        else:
            return None
    return statement


def republish_contract(fresh, previous, *, actor, signature, reason, at,
                       scenario_approval=None, change_id=None):
    """Re-publish a compiled contract without dropping the historical change chain."""
    require_human_signature(actor, signature, action="契约迁移重发布",
                            code="ERR_CONTRACT_MIGRATION_SIGNATURE")
    if (not isinstance(reason, str) or not reason.strip() or len(reason) > 2000
            or not isinstance(at, str) or not at.strip()):
        raise OrchestratorError("ERR_CONTRACT_MIGRATION_INVALID", "迁移重发布缺少原因或时间。")
    if (not isinstance(previous, dict) or previous.get("schema_version") != CONTRACT_SCHEMA
            or type(previous.get("version")) is not int or previous.get("version") < 1
            or not isinstance(previous.get("change_log"), list)):
        raise OrchestratorError("ERR_CONTRACT_MIGRATION_INVALID", "旧契约缺少有效变更链。")
    old_tasks = previous.get("tasks") or {}
    new_tasks = fresh.get("tasks") or {}
    if set(old_tasks) != set(new_tasks):
        raise OrchestratorError("ERR_ACCEPTANCE_CONTRACT_L1_DRIFT",
                                "L1 原文任务集合与已冻结契约不一致，须人工裁决后再重发布。")
    merged = {}
    for tid in sorted(fresh["tasks"]):
        old_items = old_tasks.get(tid) or []
        new_items = new_tasks.get(tid) or []
        old_by_ac = {item.get("ac_id"): item for item in old_items}
        new_by_ac = {item.get("ac_id"): item for item in new_items}
        if list(old_by_ac) != list(new_by_ac):
            raise OrchestratorError("ERR_ACCEPTANCE_CONTRACT_L1_DRIFT",
                                    f"L1 原文验收项与已冻结契约不一致: {tid}。")
        replayed = []
        for item in new_items:
            ac_id = item["ac_id"]
            old_item = old_by_ac[ac_id]
            for key in ("source_text", "strength", "range", "source_req_id",
                        "source_ac_id", "check_type"):
                if old_item.get(key) != item.get(key):
                    raise OrchestratorError(
                        "ERR_ACCEPTANCE_CONTRACT_L1_DRIFT",
                        f"L1 原文条款与已冻结契约不一致: {tid}/{ac_id} ({key})。")
            effective = _replay_previous_statements(previous, item, tid, ac_id)
            if effective != old_item.get("observable_statement"):
                raise OrchestratorError(
                    "ERR_ACCEPTANCE_CONTRACT_L1_DRIFT",
                    f"L1 原文条款与已冻结契约不一致，须人工裁决: {tid}/{ac_id}。")
            published_item = deepcopy(item)
            published_item["observable_statement"] = old_item["observable_statement"]
            replayed.append(published_item)
        merged[tid] = replayed
    try:
        change_id = change_id or str(uuid4())
        if str(UUID(str(change_id))) != change_id:
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        raise OrchestratorError("ERR_CONTRACT_MIGRATION_INVALID", "迁移变更编号必须为 UUID。")
    entry = {
        "kind": MIGRATION_REPUBLISH_KIND,
        "change_id": change_id,
        "at": at.strip(),
        "actor": actor.strip(),
        "signature": signature.strip(),
        "reason": reason.strip(),
        "previous_contract_version": previous["version"],
        "previous_contract_sha256": stable_json_sha256(previous),
        "previous_handoff_version": previous.get("handoff_version"),
        "handoff_version": fresh.get("handoff_version"),
        "differences": [],
    }
    if isinstance(scenario_approval, dict):
        entry["scenario_approval"] = deepcopy(scenario_approval)
    return {
        "schema_version": CONTRACT_SCHEMA,
        "version": previous["version"] + 1,
        "handoff_version": fresh.get("handoff_version"),
        "tasks": merged,
        "change_log": deepcopy(previous["change_log"]) + [entry],
        "compile_warnings": deepcopy(fresh.get("compile_warnings") or []),
    }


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
        "acceptance_contract_compile_warnings": deepcopy(contract.get("compile_warnings") or []),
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


def _seal_plan(advanced):
    acceptance = advanced["acceptance"]
    basis = acceptance["acceptance_basis"]
    contract = basis["acceptance_contract"]
    basis["acceptance_contract_sha256"] = stable_json_sha256(contract)
    approval = basis.get("scenario_approval")
    if isinstance(approval, dict):
        approval["version"] = advanced["plan_version"]
    acceptance["acceptance_basis_sha256"] = stable_json_sha256(basis)
    advanced["plan_sha256"] = stable_json_sha256(
        {k: v for k, v in advanced.items() if k != "plan_sha256"})
    return advanced


def _plan_invariants(plan):
    acceptance = plan["acceptance"]
    basis = acceptance["acceptance_basis"]
    approval = basis.get("scenario_approval")
    return {
        "groups": deepcopy(plan.get("groups")),
        "task_edges": deepcopy(plan.get("task_edges")),
        "scenario_files": deepcopy(approval.get("files") if isinstance(approval, dict) else None),
        "scenario_actor": deepcopy(approval.get("approved_by") if isinstance(approval, dict) else None),
        "deterministic_checks": deepcopy(basis.get("deterministic_checks")),
        "group_rules": deepcopy(basis.get("group_rules")),
        "task_acceptance": deepcopy(basis.get("task_acceptance")),
    }


def _human_identity(value):
    return (isinstance(value, str) and bool(value.strip()) and len(value) <= 120
            and value.strip().lower() not in AUTOMATED_IDENTITIES)


def require_human_signature(actor, signature, *, action, code,
                            approval_mode="", auto_approver=""):
    mode = str(approval_mode or "").strip().lower()
    if (str(auto_approver or "").strip()
            or mode in {"auto", "auto_approver", "automatic", "l2_envelope_policy/v1"}):
        raise OrchestratorError(code, f"{action}只能由人工签名发起，不接受自动审批主体。")
    if not _human_identity(actor) or not isinstance(signature, str) or not signature.strip() \
            or len(signature) > 512:
        raise OrchestratorError(code, f"{action}缺少有效人工 actor 或签名。")
    if signature.strip().lower() in AUTOMATED_IDENTITIES:
        raise OrchestratorError(code, f"{action}签名不能指向自动主体。")


def _valid_review_evidence(evidence):
    if not isinstance(evidence, list) or not 1 <= len(evidence) <= 20:
        return False
    for ref in evidence:
        if not isinstance(ref, dict) or not set(ref) <= {"check_id", "path", "sha256"}:
            return False
        if "check_id" in ref and (not isinstance(ref["check_id"], str) or not ref["check_id"].strip()):
            return False
        if (not isinstance(ref.get("path"), str) or not ref["path"].strip()
                or len(ref["path"]) > 500):
            return False
        if not isinstance(ref.get("sha256"), str) or _SHA256.fullmatch(ref["sha256"]) is None:
            return False
    return True


def normalize_independent_review(plan, request, review, task_kind, *, task_id, group_id, at):
    """Validate an independent review verdict against the current frozen basis."""
    def fail(code, reason):
        raise OrchestratorError(code, reason)

    if not isinstance(plan, dict) or not isinstance(plan.get("acceptance"), dict):
        fail("ERR_CRITERIA_REVIEW_STALE", "缺少当前发布计划。")
    basis = plan["acceptance"].get("acceptance_basis") or {}
    if not isinstance(basis.get("acceptance_contract"), dict):
        fail("ERR_CRITERIA_REVIEW_STALE", "当前计划没有可复核的验收契约。")
    item = validate_change_request(request, plan, task_id)
    if not isinstance(review, dict):
        fail("ERR_CRITERIA_REVIEW_UNAUTHORIZED", "复核缺少复核主体。")
    reviewer = review.get("reviewer")
    role = review.get("reviewer_role")
    if not _human_identity(reviewer) or role not in REVIEW_ROLES:
        fail("ERR_CRITERIA_REVIEW_UNAUTHORIZED", "复核主体或角色无独立复核权限。")
    reviewer_key = reviewer.strip().lower()
    if reviewer_key in {task_id.lower(), group_id.lower(), item["ac_id"].lower(),
                        item["source_req_id"].lower(), item["source_ac_id"].lower()}:
        fail("ERR_CRITERIA_REVIEW_UNAUTHORIZED", "复核主体不能是被复核任务、组或来源本身。")
    if "plan_sha256" in review or "acceptance_basis_sha256" in review:
        expected_plan = review.get("plan_sha256")
        expected_basis = review.get("acceptance_basis_sha256")
    else:
        expected_plan = review.get("expected_plan_sha256")
        expected_basis = review.get("expected_acceptance_basis_sha256")
    if (expected_plan != plan.get("plan_sha256")
            or expected_basis != plan["acceptance"].get("acceptance_basis_sha256")):
        fail("ERR_CRITERIA_REVIEW_STALE", "复核所绑定的计划或验收依据已过期，不得复用旧裁决。")
    expected_scope = {"task_id": task_id, "group_id": group_id, "ac_id": item["ac_id"]}
    if review.get("scope") != expected_scope:
        fail("ERR_CRITERIA_REVIEW_OUT_OF_SCOPE", "复核范围越界或与 CCR 任务/组/验收项不符。")
    decision = review.get("decision", review.get("conclusion"))
    if decision not in REVIEW_DECISIONS:
        fail("ERR_CRITERIA_REVIEW_INVALID", "复核结论必须是 APPROVE 或 REJECT。")
    reason = review.get("reason")
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 2000:
        fail("ERR_CRITERIA_REVIEW_INVALID", "复核需要有效结论理由。")
    evidence = review.get("evidence")
    if decision == "REJECT" and (evidence is None or evidence == []):
        evidence = []
    elif not _valid_review_evidence(evidence):
        fail("ERR_CRITERIA_REVIEW_EVIDENCE", "复核缺少完整证据路径与摘要。")
    if not isinstance(at, str) or not at.strip():
        fail("ERR_CRITERIA_REVIEW_INVALID", "复核缺少裁决时间。")
    if request.get("change_type") != "EQUIVALENT_MEASUREMENT":
        fail("ERR_CRITERIA_REVIEW_REQUIRES_APPROVAL",
             "仅 EQUIVALENT_MEASUREMENT 可走独立复核裁决；其他类型须走既有 G2/L1 人工审批。")
    check_ref = item.get("check_ref") or {}
    if (item.get("strength") == "HARD" or item.get("check_type") != "qa_rubric"
            or check_ref.get("scenario_path")):
        fail("ERR_CRITERIA_REVIEW_REQUIRES_APPROVAL",
             "涉及硬指标、非 rubric 检查或批准场景字节的复核须走既有 G2 审批路径。")
    finding = check_envelope(plan, request, item, task_kind)
    if finding == "approval_limit":
        fail("ERR_CRITERIA_REVIEW_REQUIRES_APPROVAL",
             "自动批准次数已达上限，须转人工/L1 复核。")
    if finding != "requires_independent_review":
        fail("ERR_CRITERIA_REVIEW_OUT_OF_SCOPE",
             f"该 CCR 不处于独立复核范围: {finding}。")
    if decision == "APPROVE" and request.get("proposed_standard") == item.get("observable_statement"):
        fail("ERR_CRITERIA_REVIEW_INVALID", "复核批准未产生等价测量替换。")
    return item, {
        "reviewer": reviewer.strip(),
        "reviewer_role": role,
        "decision": decision,
        "evidence": deepcopy(evidence),
        "scope": deepcopy(expected_scope),
        "reason": reason.strip(),
        "plan_sha256": plan["plan_sha256"],
        "plan_version": plan["plan_version"],
        "acceptance_basis_sha256": plan["acceptance"]["acceptance_basis_sha256"],
        "acceptance_contract_sha256": basis.get("acceptance_contract_sha256"),
        "request_sha256": stable_json_sha256(request),
        "evidence_sha256": stable_json_sha256(evidence),
        "reviewed_at": at,
    }


ADJUDICATION_DECISIONS = {"APPROVE", "REJECT"}
ADJUDICATION_HUMAN_TYPES = {
    "CLARIFY", "TIGHTEN", "RELAX_OUT_OF_ENVELOPE", "IN_ENVELOPE_TARGET",
    "EQUIVALENT_MEASUREMENT",
}
_HARD_RELAXATION_TYPES = {"RELAX_OUT_OF_ENVELOPE", "IN_ENVELOPE_TARGET",
                          "EQUIVALENT_MEASUREMENT", "L1_CHANGE"}


def normalize_human_adjudication(plan, request, adjudication, task_kind, *,
                                 task_id, group_id, at, approval_mode="", auto_approver=""):
    """Validate a human-signed CCR adjudication bound to request digest and plan basis."""
    def fail(code, reason):
        raise OrchestratorError(code, reason)

    item = validate_change_request(request, plan, task_id)
    if not isinstance(adjudication, dict):
        fail("ERR_CRITERIA_ADJUDICATION_INVALID", "CCR 人工裁决请求体无效。")
    actor = str(adjudication.get("actor") or "").strip()
    signature = str(adjudication.get("signature") or "")
    require_human_signature(
        actor, signature, action="CCR 人工裁决",
        code="ERR_CRITERIA_ADJUDICATION_SIGNATURE",
        approval_mode=str(adjudication.get("approval_mode") or approval_mode or ""),
        auto_approver=str(adjudication.get("auto_approver") or auto_approver or ""))
    decision = adjudication.get("decision")
    if decision not in ADJUDICATION_DECISIONS:
        fail("ERR_CRITERIA_ADJUDICATION_INVALID", "CCR 人工裁决结论必须是 APPROVE 或 REJECT。")
    reason = adjudication.get("reason")
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 2000:
        fail("ERR_CRITERIA_ADJUDICATION_INVALID", "CCR 人工裁决需要有效理由。")
    expected_plan = adjudication.get("expected_plan_sha256", adjudication.get("plan_sha256"))
    expected_basis = adjudication.get(
        "expected_acceptance_basis_sha256", adjudication.get("acceptance_basis_sha256"))
    if (expected_plan != plan.get("plan_sha256")
            or expected_basis != plan["acceptance"].get("acceptance_basis_sha256")):
        fail("ERR_CRITERIA_ADJUDICATION_STALE", "人工裁决绑定的计划或验收依据已过期。")
    request_sha256 = stable_json_sha256(request)
    if not isinstance(adjudication.get("request_sha256"), str) or not adjudication["request_sha256"].strip():
        fail("ERR_CRITERIA_ADJUDICATION_DIGEST", "人工裁决必须显式绑定 request_sha256。")
    if adjudication["request_sha256"] != request_sha256:
        fail("ERR_CRITERIA_ADJUDICATION_DIGEST", "人工签名绑定的被裁决内容摘要不符。")
    if not isinstance(at, str) or not at.strip():
        fail("ERR_CRITERIA_ADJUDICATION_INVALID", "人工裁决缺少时间。")
    binding_sha256 = stable_json_sha256({
        "request_sha256": request_sha256, "plan_sha256": plan["plan_sha256"],
        "acceptance_basis_sha256": plan["acceptance"]["acceptance_basis_sha256"],
        "decision": decision, "actor": actor, "signature": signature.strip(),
        "reason": reason.strip(),
    })
    check_ref = item.get("check_ref") or {}
    scenario_bound = (item.get("check_type") == "replay_scenario"
                      or bool(check_ref.get("scenario_path"))
                      or str(task_kind or "").upper() == "SYS")
    if decision == "APPROVE":
        change_type = request.get("change_type")
        if change_type == "L1_CHANGE":
            fail("ERR_CRITERIA_ADJUDICATION_L1_REQUIRED",
                 "L1_CHANGE 只能经 Delta RFC 升版 L1 后关闭，不能由 CCR 人工裁决直接批准。")
        if change_type not in ADJUDICATION_HUMAN_TYPES:
            fail("ERR_CRITERIA_ADJUDICATION_INVALID", f"不支持的 CCR 人工裁决类型: {change_type}。")
        if item.get("strength") == "HARD" and change_type in _HARD_RELAXATION_TYPES:
            fail("ERR_CRITERIA_ADJUDICATION_HARD_RELAXATION",
                 "HARD 条款不得由任何人工裁决放宽，只能驳回或经 Delta RFC 修改 L1。")
        if (item.get("strength") == "HARD" and change_type != "TIGHTEN"
                and request.get("proposed_standard") != item.get("observable_statement")):
            fail("ERR_CRITERIA_ADJUDICATION_HARD_RELAXATION",
                 "HARD 条款的标准替换视同放宽，须经 Delta RFC 修改 L1。")
        if request.get("proposed_standard") == item.get("observable_statement"):
            fail("ERR_CRITERIA_ADJUDICATION_INVALID", "人工裁决批准未产生验收标准变化。")
    return item, {
        "actor": actor, "signature": signature.strip(), "decision": decision,
        "reason": reason.strip(), "request_sha256": request_sha256,
        "binding_sha256": binding_sha256, "task_id": task_id, "group_id": group_id,
        "ac_id": request.get("ac_id"), "task_kind": str(task_kind or ""),
        "change_type": request.get("change_type"),
        "requires_scenario_refreeze": scenario_bound,
        "at": at.strip(), "plan_version": plan["plan_version"],
        "plan_sha256": plan["plan_sha256"],
        "acceptance_basis_sha256": plan["acceptance"]["acceptance_basis_sha256"],
        "acceptance_contract_sha256":
            plan["acceptance"]["acceptance_basis"].get("acceptance_contract_sha256"),
    }


def _append_human_adjudication(plan, request, record, *, at, group_id,
                               authorization_id, task_kind):
    if record["requires_scenario_refreeze"]:
        raise OrchestratorError(
            "ERR_CRITERIA_ADJUDICATION_REQUIRES_G2_REFREEZE",
            "SYS/场景类 CCR 人工批准后须重新冻结场景（G2）才生效，不得绕过场景审批。")
    task_id = request["task_id"]
    before = _plan_invariants(plan)
    advanced = deepcopy(plan)
    advanced["plan_version"] += 1
    acceptance = advanced["acceptance"]
    basis = acceptance["acceptance_basis"]
    contract = basis["acceptance_contract"]
    target = next(item for item in contract["tasks"][task_id] if item["ac_id"] == request["ac_id"])
    target["observable_statement"] = request["proposed_standard"]
    contract["version"] += 1
    contract["change_log"].append({
        "kind": "human_adjudication",
        "change_id": request["request_id"],
        "task_id": task_id,
        "group_id": group_id,
        "ac_id": request["ac_id"],
        "authorization_id": authorization_id,
        "task_kind": str(task_kind or ""),
        "at": at.strip(),
        "actor": record["actor"],
        "signature": record["signature"],
        "decision": "APPROVE",
        "reason": record["reason"],
        "request_sha256": record["request_sha256"],
        "adjudication_binding_sha256": record["binding_sha256"],
        "change_type": request["change_type"],
        "out_of_envelope_human_approved": request["change_type"] == "RELAX_OUT_OF_ENVELOPE",
        "requires_scenario_refreeze": False,
        "previous_plan_sha256": plan["plan_sha256"],
        "previous_basis_sha256": acceptance["acceptance_basis_sha256"],
        "request": deepcopy(request),
        "approved_by": record["actor"],
        "approval_mode": "human_adjudication",
    })
    advanced = _seal_plan(advanced)
    if _plan_invariants(advanced) != before:
        raise OrchestratorError("ERR_CRITERIA_ADJUDICATION_INVALID",
                                "人工裁决改变了范围、批准场景或硬门。")
    return advanced


def apply_human_adjudication_plan(plan, request, adjudication, task_kind, *,
                                  at, group_id, authorization_id, approval_mode="",
                                  auto_approver=""):
    """Apply a human-signed approval of a non-HARD-relaxing CCR."""
    task_id = request.get("task_id") if isinstance(request, dict) else None
    item, record = normalize_human_adjudication(
        plan, request, adjudication, task_kind, task_id=task_id,
        group_id=group_id, at=at, approval_mode=approval_mode, auto_approver=auto_approver)
    if record["decision"] != "APPROVE":
        raise OrchestratorError("ERR_CRITERIA_ADJUDICATION_INVALID",
                                "驳回决议不产生契约升版。")
    return _append_human_adjudication(
        plan, request, record, at=at, group_id=group_id,
        authorization_id=authorization_id, task_kind=task_kind)


def advance_acceptance_plan(plan, request, task_kind, *, at, group_id, authorization_id):
    """Advance only a verified rubric target. Keep the approval and release scope pinned."""
    task_id = request["task_id"]
    item = validate_change_request(request, plan, task_id)
    result = check_envelope(plan, request, item, task_kind)
    if result != "target_in_envelope":
        raise OrchestratorError("ERR_CRITERIA_CHANGE_REQUEST", f"CCR 须转独立裁决: {result}。")
    groups = plan["groups"]
    if group_id not in groups or task_id not in groups[group_id]["task_ids"] or not authorization_id or not at:
        raise OrchestratorError("ERR_CRITERIA_CHANGE_REQUEST", "CCR 缺少原派单的任务组、授权或时间。")
    advanced = deepcopy(plan)
    advanced["plan_version"] += 1
    acceptance = advanced["acceptance"]
    basis = acceptance["acceptance_basis"]
    contract = basis["acceptance_contract"]
    if any(change["change_id"] == request["request_id"] for change in contract["change_log"]):
        raise OrchestratorError("ERR_CRITERIA_CHANGE_REQUEST", "CCR 已经批准。")
    target = next(item for item in contract["tasks"][task_id] if item["ac_id"] == request["ac_id"])
    target["observable_statement"] = request["proposed_standard"]
    contract["version"] += 1
    contract["change_log"].append({
        "change_id": request["request_id"], "task_id": task_id, "group_id": group_id,
        "authorization_id": authorization_id, "task_kind": task_kind, "at": at,
        "auto_approver": "L2_ENVELOPE_POLICY/v1", "policy_id": basis["envelope_policy"]["policy_id"],
        "source_req_id": target["source_req_id"], "source_ac_id": target["source_ac_id"],
        "previous_plan_sha256": plan["plan_sha256"],
        "previous_basis_sha256": acceptance["acceptance_basis_sha256"],
        "request": deepcopy(request),
    })
    return _seal_plan(advanced)


def apply_independent_review_plan(plan, request, review, task_kind, *, at, group_id,
                                  authorization_id):
    """Apply an approved EQUIVALENT_MEASUREMENT verdict; never edit scenarios or hard gates."""
    task_id = request.get("task_id") if isinstance(request, dict) else None
    if not isinstance(task_id, str):
        raise OrchestratorError("ERR_CRITERIA_CHANGE_REQUEST", "CCR 缺少任务 ID。")
    basis = plan["acceptance"]["acceptance_basis"]
    contract = basis["acceptance_contract"]
    group = (plan.get("groups") or {}).get(group_id)
    if (not isinstance(group, dict) or task_id not in (group.get("task_ids") or [])
            or not authorization_id or not isinstance(at, str) or not at.strip()):
        raise OrchestratorError("ERR_CRITERIA_CHANGE_REQUEST", "复核升版缺少原派单的任务组或授权。")
    if isinstance(request, dict) and (
            any(change.get("change_id") == request.get("request_id")
                for change in contract["change_log"])
            or any(change.get("kind") == "withdrawal"
                   and change.get("withdraws_change_id") == request.get("request_id")
                   for change in contract["change_log"])):
        raise OrchestratorError("ERR_CRITERIA_REVIEW_STALE", "该 CCR 已有生效决议。")
    item, record = normalize_independent_review(
        plan, request, review, task_kind, task_id=task_id, group_id=group_id, at=at)
    if record["decision"] != "APPROVE":
        raise OrchestratorError("ERR_CRITERIA_REVIEW_INVALID", "复核拒绝不产生契约升版。")
    before = _plan_invariants(plan)
    advanced = deepcopy(plan)
    advanced["plan_version"] += 1
    acceptance = advanced["acceptance"]
    basis = acceptance["acceptance_basis"]
    contract = basis["acceptance_contract"]
    target = next(item for item in contract["tasks"][task_id] if item["ac_id"] == request["ac_id"])
    target["observable_statement"] = request["proposed_standard"]
    contract["version"] += 1
    contract["change_log"].append({
        "kind": "independent_review",
        "change_id": request["request_id"],
        "task_id": task_id,
        "group_id": group_id,
        "ac_id": request["ac_id"],
        "authorization_id": authorization_id,
        "task_kind": task_kind,
        "at": at,
        "source_req_id": target["source_req_id"],
        "source_ac_id": target["source_ac_id"],
        "previous_plan_sha256": plan["plan_sha256"],
        "previous_basis_sha256": acceptance["acceptance_basis_sha256"],
        "request": deepcopy(request),
        "review": deepcopy(record),
        "approved_by": record["reviewer"],
        "approval_mode": "independent_review",
    })
    advanced = _seal_plan(advanced)
    if _plan_invariants(advanced) != before:
        raise OrchestratorError("ERR_CRITERIA_REVIEW_REQUIRES_APPROVAL",
                                "复核升版改变了范围、批准场景或硬门，须走既有审批路径。")
    return advanced


def apply_withdrawal_plan(plan, *, withdrawal_id, withdraws_change_id, task_id, group_id,
                          ac_id, authorization_id, at, actor, signature, reason,
                          expected_previous_plan_sha256=None,
                          expected_previous_basis_sha256=None):
    """Append a human-signed versioned withdrawal reverting one approved change."""
    require_human_signature(actor, signature, action="版本化撤回",
                            code="ERR_CRITERIA_WITHDRAWAL_SIGNATURE")
    try:
        if str(UUID(str(withdrawal_id))) != withdrawal_id:
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        raise OrchestratorError("ERR_CRITERIA_WITHDRAWAL_INVALID", "撤回编号必须为 UUID。")
    if (not isinstance(reason, str) or not reason.strip() or len(reason) > 2000
            or not isinstance(at, str) or not at.strip()
            or not isinstance(authorization_id, str) or not authorization_id.strip()
            or not isinstance(group_id, str) or not group_id.strip()
            or not isinstance(task_id, str) or not task_id.strip()
            or not isinstance(ac_id, str) or not ac_id.strip()):
        raise OrchestratorError("ERR_CRITERIA_WITHDRAWAL_INVALID", "撤回缺少理由、时间或授权绑定。")
    if not isinstance(plan, dict) or not isinstance(plan.get("acceptance"), dict):
        raise OrchestratorError("ERR_CRITERIA_WITHDRAWAL_INVALID", "缺少当前发布计划。")
    acceptance = plan["acceptance"]
    basis = acceptance.get("acceptance_basis") or {}
    contract = basis.get("acceptance_contract")
    if not isinstance(contract, dict) or contract.get("schema_version") != CONTRACT_SCHEMA:
        raise OrchestratorError("ERR_CRITERIA_WITHDRAWAL_INVALID", "当前计划缺少可撤回的验收契约。")
    if ((expected_previous_plan_sha256 is not None
         and expected_previous_plan_sha256 != plan.get("plan_sha256"))
            or (expected_previous_basis_sha256 is not None
                and expected_previous_basis_sha256 != acceptance.get("acceptance_basis_sha256"))):
        raise OrchestratorError("ERR_CRITERIA_WITHDRAWAL_STALE",
                                "撤回引用了旧计划或旧验收依据，拒绝重放。")
    changes = contract.get("change_log")
    if not isinstance(changes, list):
        raise OrchestratorError("ERR_CRITERIA_WITHDRAWAL_INVALID", "变更日志无效。")
    if any(entry.get("change_id") == withdrawal_id for entry in changes):
        raise OrchestratorError("ERR_CRITERIA_WITHDRAWAL_INVALID", "撤回编号已存在。")
    target_change = next(
        (entry for entry in changes if entry.get("change_id") == withdraws_change_id), None)
    if target_change is None or target_change.get("kind") == "withdrawal":
        raise OrchestratorError("ERR_CRITERIA_WITHDRAWAL_STALE", "找不到可撤回的已批准变更。")
    if any(entry.get("kind") == "withdrawal"
           and entry.get("withdraws_change_id") == withdraws_change_id for entry in changes):
        raise OrchestratorError("ERR_CRITERIA_WITHDRAWAL_STALE", "该变更已被撤回。")
    if target_change.get("kind") not in (None, "", "in_envelope_target", "independent_review"):
        raise OrchestratorError("ERR_CRITERIA_WITHDRAWAL_REQUIRES_APPROVAL",
                                "该变更类型撤回须走人工发布审批路径。")
    target_request = target_change.get("request") if isinstance(target_change, dict) else None
    if (not isinstance(target_request, dict)
            or target_change.get("task_id") != task_id
            or target_change.get("group_id") != group_id
            or target_request.get("ac_id") != ac_id):
        raise OrchestratorError("ERR_CRITERIA_WITHDRAWAL_REQUIRES_APPROVAL",
                                "撤回改变任务/组/验收范围，须走人工发布审批路径。")
    items = (contract.get("tasks") or {}).get(task_id) or []
    target = next((item for item in items if item.get("ac_id") == ac_id), None)
    if target is None or target.get("observable_statement") != target_request.get("proposed_standard"):
        raise OrchestratorError("ERR_CRITERIA_WITHDRAWAL_STALE",
                                "目标验收项已变化，不能按旧依据撤回。")
    check_ref = target.get("check_ref") or {}
    if (target.get("strength") == "HARD" or target.get("check_type") != "qa_rubric"
            or check_ref.get("scenario_path")):
        raise OrchestratorError("ERR_CRITERIA_WITHDRAWAL_REQUIRES_APPROVAL",
                                "撤回涉及硬指标或批准场景字节，须走人工发布审批路径。")
    if (target_request.get("source_req_id") != target.get("source_req_id")
            or target_request.get("source_ac_id") != target.get("source_ac_id")):
        raise OrchestratorError("ERR_CRITERIA_WITHDRAWAL_STALE", "撤回来源追溯与当前契约不符。")
    restored = target_request.get("original_standard")
    if (not isinstance(restored, str) or not restored.strip()
            or restored == target.get("observable_statement")):
        raise OrchestratorError("ERR_CRITERIA_WITHDRAWAL_STALE", "撤回后的标准无效或未发生变化。")
    before = _plan_invariants(plan)
    advanced = deepcopy(plan)
    advanced["plan_version"] += 1
    acceptance = advanced["acceptance"]
    basis = acceptance["acceptance_basis"]
    contract = basis["acceptance_contract"]
    target = next(item for item in contract["tasks"][task_id] if item["ac_id"] == ac_id)
    target["observable_statement"] = restored
    contract["version"] += 1
    contract["change_log"].append({
        "kind": "withdrawal",
        "change_id": withdrawal_id,
        "withdraws_change_id": withdraws_change_id,
        "task_id": task_id,
        "group_id": group_id,
        "ac_id": ac_id,
        "authorization_id": authorization_id.strip(),
        "at": at.strip(),
        "actor": actor.strip(),
        "signature": signature.strip(),
        "reason": reason.strip(),
        "previous_plan_sha256": plan["plan_sha256"],
        "previous_basis_sha256": acceptance["acceptance_basis_sha256"],
        "restored_statement": restored,
    })
    advanced = _seal_plan(advanced)
    if _plan_invariants(advanced) != before:
        raise OrchestratorError("ERR_CRITERIA_WITHDRAWAL_REQUIRES_APPROVAL",
                                "撤回改变了范围、批准场景或硬门，须走人工发布审批路径。")
    return advanced


def apply_recorded_acceptance_change(plan, change, task_kind):
    """Replay one recorded change-log entry deterministically from the frozen chain."""
    if not isinstance(change, dict):
        raise OrchestratorError("ERR_CRITERIA_CHANGE_REQUEST", "变更日志条目无效。")
    kind = change.get("kind")
    if kind in (None, "", "in_envelope_target"):
        advanced = advance_acceptance_plan(
            plan, change["request"], task_kind, at=change["at"],
            group_id=change["group_id"], authorization_id=change["authorization_id"])
    elif kind == "independent_review":
        advanced = apply_independent_review_plan(
            plan, change["request"], change["review"], task_kind, at=change["at"],
            group_id=change["group_id"], authorization_id=change["authorization_id"])
    elif kind == "withdrawal":
        advanced = apply_withdrawal_plan(
            plan, withdrawal_id=change["change_id"],
            withdraws_change_id=change["withdraws_change_id"], task_id=change["task_id"],
            group_id=change["group_id"], ac_id=change["ac_id"],
            authorization_id=change["authorization_id"], at=change["at"],
            actor=change["actor"], signature=change["signature"], reason=change["reason"],
            expected_previous_plan_sha256=change.get("previous_plan_sha256"),
            expected_previous_basis_sha256=change.get("previous_basis_sha256"))
    elif kind == "human_adjudication":
        adjudication = {
            "actor": change["actor"], "signature": change["signature"],
            "decision": change["decision"], "reason": change["reason"],
            "request_sha256": change["request_sha256"],
            "expected_plan_sha256": change["previous_plan_sha256"],
            "expected_acceptance_basis_sha256": change["previous_basis_sha256"],
        }
        _item, record = normalize_human_adjudication(
            plan, change["request"], adjudication, change.get("task_kind") or "",
            task_id=change["task_id"], group_id=change["group_id"],
            at=change["at"])
        advanced = _append_human_adjudication(
            plan, change["request"], record, at=change["at"],
            group_id=change["group_id"], authorization_id=change["authorization_id"],
            task_kind=change.get("task_kind") or "")
    elif kind == MIGRATION_REPUBLISH_KIND:
        require_human_signature(change.get("actor"), change.get("signature"),
                                action="契约迁移重发布",
                                code="ERR_CONTRACT_MIGRATION_SIGNATURE")
        if (not isinstance(change.get("reason"), str) or not change["reason"].strip()
                or not isinstance(change.get("at"), str) or not change["at"].strip()
                or type(change.get("previous_contract_version")) is not int):
            raise OrchestratorError("ERR_CONTRACT_MIGRATION_INVALID", "迁移重发布记录无效。")
        advanced = deepcopy(plan)
        advanced["plan_version"] += 1
        contract = advanced["acceptance"]["acceptance_basis"]["acceptance_contract"]
        if contract.get("version") != change["previous_contract_version"]:
            raise OrchestratorError("ERR_CONTRACT_MIGRATION_INVALID", "迁移重发布版本不连续。")
        contract["version"] = change["previous_contract_version"] + 1
        if "handoff_version" in change:
            contract["handoff_version"] = change["handoff_version"]
        if isinstance(change.get("scenario_approval"), dict):
            advanced["acceptance"]["acceptance_basis"]["scenario_approval"] = deepcopy(
                change["scenario_approval"])
        contract["change_log"].append(deepcopy(change))
        advanced = _seal_plan(advanced)
    else:
        raise OrchestratorError("ERR_CRITERIA_CHANGE_REQUEST",
                                f"未知验收变更类型: {kind}。")
    recomputed = advanced["acceptance"]["acceptance_basis"]["acceptance_contract"]["change_log"][-1]
    if recomputed != change:
        raise OrchestratorError("ERR_CRITERIA_CHANGE_REQUEST", "变更日志条目与重算结果不一致。")
    return advanced


def validated_predecessors(plan, original_contract, tasks):
    """Reconstruct the original plan and replay all changes before trusting the chain."""
    current = plan["acceptance"]["acceptance_basis"]["acceptance_contract"]
    changes = current.get("change_log")
    if not isinstance(changes, list) or len(changes) > 8 * max(1, len(tasks)):
        raise ValueError("Invalid contract change log.")
    if not changes:
        if current != original_contract:
            raise ValueError("Compiled criteria differ from source.")
        return []
    replay = deepcopy(plan)
    replay["plan_version"] -= len(changes)
    if replay["plan_version"] < 1:
        raise ValueError("Invalid contract origin version.")
    acceptance = replay["acceptance"]
    basis = acceptance["acceptance_basis"]
    basis["acceptance_contract"] = deepcopy(original_contract)
    basis["scenario_approval"]["version"] = replay["plan_version"]
    basis["acceptance_contract_sha256"] = stable_json_sha256(original_contract)
    acceptance["acceptance_basis_sha256"] = stable_json_sha256(basis)
    replay["plan_sha256"] = stable_json_sha256({k: v for k, v in replay.items() if k != "plan_sha256"})
    predecessors = []
    for change in changes:
        kind = None
        if change.get("kind") != MIGRATION_REPUBLISH_KIND:
            task = tasks[change["task_id"]]
            kind = getattr(task.kind, "value", task.kind)
        predecessors.append(replay["plan_sha256"])
        replay = apply_recorded_acceptance_change(replay, change, kind)
    if replay != plan:
        raise ValueError("Contract audit chain does not match the published plan.")
    return predecessors
