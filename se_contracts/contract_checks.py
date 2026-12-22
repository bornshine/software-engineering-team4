"""Deterministic consumption of compiled acceptance-contract clauses.

Task 4 (contract as execution source of truth):
- Check registry / measurement evidence is applied to each contract item and a
  verdict is written back per item (``contract-strength-eval/v1``).
- Strength semantics: HARD failure blocks, TARGET is judged numerically against
  its frozen ``range``, ADVISORY failure is recorded as a non-blocking advisory.
- Deterministic evidence (checks, replay, numeric measurements) takes priority
  over the QA self-report when the two conflict.
"""

from __future__ import annotations

from copy import copy
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional

STRENGTH_EVAL_SCHEMA = "contract-strength-eval/v1"
_DETERMINISTIC_STATUSES = {"PASS", "FAIL"}
_FINDING_FIELDS = ("ac_id", "result", "defect_type", "evidence", "requirement_quote",
                   "fix_hint", "suspect_upstream_task_id")
VERDICT_OWNER_DETERMINISTIC = "deterministic"
VERDICT_OWNER_QA_RUBRIC = "qa_rubric"


def item_verdict_owner(item: Dict[str, Any]) -> str:
    """判卷条款裁决权归属（T4）。

    新契约显式带 ``verdict_owner``；旧契约 / 旧迁移链缺失该字段时按现有
    ``check_type`` / ``uncompiled`` / ``measurement`` 推断，不改写旧字典。
    """
    if not isinstance(item, dict):
        return VERDICT_OWNER_QA_RUBRIC
    explicit = str(item.get("verdict_owner") or "").strip()
    if explicit in (VERDICT_OWNER_DETERMINISTIC, VERDICT_OWNER_QA_RUBRIC):
        return explicit
    if item.get("uncompiled"):
        return VERDICT_OWNER_QA_RUBRIC
    check_type = str(item.get("check_type") or "")
    if check_type in ("deterministic", "replay_scenario"):
        return VERDICT_OWNER_DETERMINISTIC
    strength = str(item.get("strength") or "").upper()
    measurement = item.get("measurement") if isinstance(item.get("measurement"), dict) else {}
    if strength == "TARGET" and (
        _item_range(item) is not None or measurement.get("kind") == "numeric_range"
    ):
        return VERDICT_OWNER_DETERMINISTIC
    return VERDICT_OWNER_QA_RUBRIC


def _number(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and value.strip():
        try:
            return float(value)
        except ValueError:
            return None
    return None


def _decimal(value: Any) -> Optional[Decimal]:
    number = _number(value)
    if number is None:
        return None
    try:
        return Decimal(str(number))
    except (InvalidOperation, ValueError):
        return None


def _index_evidence(evidence: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    evidence = evidence if isinstance(evidence, dict) else {}
    checks_by_id: Dict[str, Dict[str, Any]] = {}
    checks_by_ac: Dict[str, List[Dict[str, Any]]] = {}
    raw_checks = evidence.get("checks") or evidence.get("check_results") or []
    records: List[Dict[str, Any]] = []
    if isinstance(raw_checks, dict):
        for check_id, value in raw_checks.items():
            if isinstance(value, dict):
                records.append({"check_id": check_id, **value})
            else:
                records.append({"check_id": check_id, "result": value})
    elif isinstance(raw_checks, list):
        records = [item for item in raw_checks if isinstance(item, dict)]
    for record in records:
        check_id = str(record.get("check_id") or "").strip()
        result = str(record.get("result") or "").strip().upper()
        normalized = {**record, "check_id": check_id, "result": result or "NOT_RUN"}
        if check_id:
            checks_by_id[check_id] = normalized
        for key in ("ac_id", "source_ac_id"):
            value = str(record.get(key) or "").strip()
            if value:
                checks_by_ac.setdefault(value, []).append(normalized)

    measurements: Dict[str, float] = {}
    raw_measurements = evidence.get("measurements") or {}
    if isinstance(raw_measurements, dict):
        for key, value in raw_measurements.items():
            number = _number(value.get("value") if isinstance(value, dict) else value)
            if number is not None:
                measurements[str(key)] = number
    elif isinstance(raw_measurements, list):
        for entry in raw_measurements:
            if not isinstance(entry, dict):
                continue
            number = _number(entry.get("value", entry.get("measured_value", entry.get("measured"))))
            if number is None:
                continue
            for key in ("ac_id", "source_ac_id", "check_id"):
                value = str(entry.get(key) or "").strip()
                if value:
                    measurements[value] = number

    replays: Dict[str, Dict[str, Any]] = {}
    raw_replays = evidence.get("replays") or evidence.get("scenario_replays") or {}
    if isinstance(raw_replays, dict):
        for key, value in raw_replays.items():
            if isinstance(value, dict):
                replays[str(key)] = value
            else:
                replays[str(key)] = {"passed": bool(value)}
    elif isinstance(raw_replays, list):
        for entry in raw_replays:
            if not isinstance(entry, dict):
                continue
            passed = bool(entry.get("passed"))
            payload = {**entry, "passed": passed}
            for key in ("ac_id", "source_ac_id", "scenario_ac_id", "req_id"):
                value = str(entry.get(key) or "").strip()
                if value:
                    replays.setdefault(value, payload)
    return {
        "checks_by_id": checks_by_id,
        "checks_by_ac": checks_by_ac,
        "measurements": measurements,
        "replays": replays,
    }


def _item_range(item: Dict[str, Any]) -> Optional[Dict[str, Decimal]]:
    thresholds = item.get("thresholds") if isinstance(item.get("thresholds"), dict) else {}
    lo = _decimal(thresholds.get("min"))
    hi = _decimal(thresholds.get("max"))
    if lo is None or hi is None:
        raw_range = item.get("range")
        if isinstance(raw_range, (list, tuple)) and len(raw_range) == 2:
            lo, hi = _decimal(raw_range[0]), _decimal(raw_range[1])
    measurement = item.get("measurement") if isinstance(item.get("measurement"), dict) else {}
    if lo is None or hi is None:
        lo, hi = _decimal(measurement.get("min")), _decimal(measurement.get("max"))
    if lo is None or hi is None or lo > hi:
        return None
    return {"min": lo, "max": hi}


def _lookup_measurement(item: Dict[str, Any], index: Dict[str, Any], check_id: Optional[str]) -> tuple[Optional[float], Optional[str]]:
    measurements = index["measurements"]
    for key in (item.get("ac_id"), item.get("source_ac_id")):
        if isinstance(key, str) and key in measurements:
            return measurements[key], "measurement"
    checks: List[Dict[str, Any]] = []
    for key in (item.get("ac_id"), item.get("source_ac_id")):
        if isinstance(key, str):
            checks.extend(index["checks_by_ac"].get(key, []))
    if check_id and check_id in index["checks_by_id"]:
        checks.append(index["checks_by_id"][check_id])
    for record in checks:
        for key in ("measured_value", "measured"):
            number = _number(record.get(key))
            if number is not None:
                return number, "deterministic_check"
    return None, None


def _lookup_check(item: Dict[str, Any], index: Dict[str, Any], check_id: Optional[str]) -> Optional[Dict[str, Any]]:
    for key in (item.get("ac_id"), item.get("source_ac_id")):
        if isinstance(key, str) and index["checks_by_ac"].get(key):
            return index["checks_by_ac"][key][0]
    if check_id and check_id in index["checks_by_id"]:
        return index["checks_by_id"][check_id]
    return None


def _lookup_replay(item: Dict[str, Any], index: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    replays = index["replays"]
    for key in (item.get("ac_id"), item.get("source_ac_id")):
        if isinstance(key, str) and key in replays:
            return replays[key]
    req_id = str(item.get("source_req_id") or "").strip()
    if req_id and req_id in replays:
        return replays[req_id]
    return None


def evaluate_contract_items(items: Any, evidence: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Evaluate compiled contract items against deterministic evidence."""
    index = _index_evidence(evidence)
    verdicts: List[Dict[str, Any]] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        ac_id = str(item.get("ac_id") or "")
        source_ac_id = str(item.get("source_ac_id") or "")
        strength = str(item.get("strength") or "HARD").upper()
        measurement = item.get("measurement") if isinstance(item.get("measurement"), dict) else {}
        check_id = item.get("check_id") or (item.get("check_ref") or {}).get("check_id")
        check_id = str(check_id) if check_id else None
        check_type = str(item.get("check_type") or "")
        uncompiled = bool(item.get("uncompiled"))
        verdict_owner = item_verdict_owner(item)
        bounds = _item_range(item)
        status = "QA_RUBRIC"
        source = "qa_rubric"
        detail = ""
        measured: Optional[float] = None
        range_payload = {"min": float(bounds["min"]), "max": float(bounds["max"])} if bounds else None

        if verdict_owner == VERDICT_OWNER_QA_RUBRIC:
            # 语义/未编译条款完全由独立 QA 裁决，程序不做确定性伪覆盖。
            if uncompiled:
                status, source, detail = "UNCOMPILED", "uncompiled", str(item.get("uncompiled_reason") or "")
            else:
                status, source = "QA_RUBRIC", "qa_rubric"
        elif strength == "TARGET":
            if bounds is not None:
                measured, source = _lookup_measurement(item, index, check_id)
                if measured is None:
                    status, source, detail = "NO_MEASUREMENT", "no_deterministic_measurement", (
                        "TARGET 缺少可用的确定性测量值，按未测量记录，由 QA 语义评审兜底。")
                else:
                    value = Decimal(str(measured))
                    in_range = bounds["min"] <= value <= bounds["max"]
                    status = "PASS" if in_range else "FAIL"
                    source = "numeric_range"
                    detail = (
                        f"{ac_id} TARGET 实测 {measured} 在 range [{bounds['min']}, {bounds['max']}] 内，判定 PASS。"
                        if in_range else
                        f"{ac_id} TARGET 实测 {measured} 超出 range [{bounds['min']}, {bounds['max']}]，判定 FAIL。"
                    )
            elif uncompiled:
                status, source, detail = "UNCOMPILED", "uncompiled", str(item.get("uncompiled_reason") or "")
            else:
                status, source = "QA_RUBRIC", "qa_rubric"
        elif check_type == "replay_scenario" or measurement.get("kind") == "scenario_replay":
            replay = _lookup_replay(item, index)
            if replay is not None:
                passed = bool(replay.get("passed"))
                status = "PASS" if passed else "FAIL"
                source = "scenario_replay"
                errors = replay.get("errors") or []
                detail = (f"{ac_id} 场景回放通过。" if passed
                          else f"{ac_id} 场景回放失败：{'; '.join(str(e) for e in errors)[:500]}")
            else:
                status, source, detail = "NOT_RUN", "scenario_replay", "尚无批准场景回放确定性证据。"
        elif check_id and check_id != "TARGET.RANGE.MEASUREMENT" and not uncompiled:
            record = _lookup_check(item, index, check_id)
            if record is not None:
                result = str(record.get("result") or "NOT_RUN").upper()
                status = result if result in _DETERMINISTIC_STATUSES else "NOT_RUN"
                source = "deterministic_check"
                detail = str(record.get("detail") or record.get("evidence") or f"{check_id} -> {result}")[:500]
            else:
                status, source, detail = "NOT_RUN", "deterministic_check", f"确定性检查 {check_id} 尚未提供结果。"
        elif uncompiled:
            status, source, detail = "UNCOMPILED", "uncompiled", str(item.get("uncompiled_reason") or "")
        else:
            status, source = "QA_RUBRIC", "qa_rubric"

        deterministic = (
            verdict_owner == VERDICT_OWNER_DETERMINISTIC
            and status in _DETERMINISTIC_STATUSES
            and source in ("numeric_range", "deterministic_check", "scenario_replay")
        )
        advisory = strength == "ADVISORY"
        advisory_failure = advisory and status == "FAIL"
        if advisory_failure:
            status = "ADVISORY_FAIL"
        blocking = (not advisory) and strength in ("HARD", "TARGET") and status == "FAIL"
        verdicts.append({
            "ac_id": ac_id, "source_ac_id": source_ac_id, "strength": strength,
            "check_id": check_id, "status": status, "source": source,
            "verdict_owner": verdict_owner,
            "deterministic": deterministic, "blocking": blocking,
            "advisory": advisory, "advisory_failure": advisory_failure,
            "measured": measured, "range": range_payload,
            "uncompiled": uncompiled, "detail": detail,
        })

    blocking_failures = [v for v in verdicts if v["blocking"]]
    advisory_findings = [v for v in verdicts if v["advisory_failure"]]
    # 确定性落地：只统计具备确定性判定能力的 HARD/TARGET 条款；无法编译成语义
    # 评审的 rubric 项不阻塞该门，但仍显式标 uncompiled 交 QA 语义评审。
    determinable = [v for v in verdicts
                    if v["strength"] in ("HARD", "TARGET") and not v["uncompiled"]]
    if any(v["deterministic"] for v in determinable):
        deterministic_landed = all(v["deterministic"] and v["status"] == "PASS" for v in determinable)
    elif determinable:
        deterministic_landed = False
    else:
        deterministic_landed = False
    return {
        "schema_version": STRENGTH_EVAL_SCHEMA,
        "verdicts": verdicts,
        "blocking_failures": blocking_failures,
        "advisory_findings": advisory_findings,
        "uncompiled": [v for v in verdicts if v["uncompiled"]],
        "deterministic_requirement_landed": deterministic_landed,
        "overall": "FAIL" if blocking_failures else "PASS",
    }


def _replace_finding(finding: Any, **updates: Any) -> Any:
    if hasattr(finding, "model_copy"):
        return finding.model_copy(update=updates)
    clone = copy(finding)
    for key, value in updates.items():
        setattr(clone, key, value)
    return clone


class _FindingFactory:
    def __init__(self, cls: Any = None):
        self.cls = cls

    def make(self, ac_id: str, result: str, evidence: str, fix_hint: str = "") -> Any:
        if self.cls is not None:
            return self.cls(ac_id=ac_id, result=result, defect_type="IMPLEMENTATION" if result == "FAIL" else None,
                            evidence=evidence, fix_hint=fix_hint)
        return type("Finding", (), {
            "ac_id": ac_id, "result": result,
            "defect_type": "IMPLEMENTATION" if result == "FAIL" else None,
            "evidence": evidence, "requirement_quote": None,
            "fix_hint": fix_hint, "suspect_upstream_task_id": None,
        })()


def apply_contract_strength(
    items: Any,
    findings: List[Any],
    decision: str,
    evidence: Optional[Dict[str, Any]] = None,
    *,
    finding_cls: Any = None,
) -> Dict[str, Any]:
    """Apply compiled strength rules and deterministic evidence to QA findings.

    * ADVISORY never blocks: QA FAIL becomes an advisory finding record.
    * HARD/TARGET deterministic FAIL forces a blocking FAIL finding.
    * Deterministic PASS overrides a QA self-report FAIL (numeric range / check).
    """
    evaluation = evaluate_contract_items(items, evidence)
    by_ac = {v["ac_id"]: v for v in evaluation["verdicts"] if v.get("ac_id")}
    factory = _FindingFactory(finding_cls)
    out_findings = list(findings or [])
    advisory_records: List[Dict[str, Any]] = list(evaluation["advisory_findings"])
    overrides: List[Dict[str, Any]] = []

    # 1) ADVISORY: QA FAIL is downgraded to a recorded advisory finding.
    advisory_qa_failed: set[str] = set()
    for idx, finding in enumerate(out_findings):
        verdict = by_ac.get(str(getattr(finding, "ac_id", "")))
        if verdict and verdict["strength"] == "ADVISORY" and str(getattr(finding, "result", "")) == "FAIL":
            advisory_qa_failed.add(verdict["ac_id"])
            advisory_records.append({"ac_id": verdict["ac_id"], "source": "qa_finding",
                                     "evidence": str(getattr(finding, "evidence", ""))[:500]})
            out_findings[idx] = _replace_finding(
                finding, result="PASS", defect_type=None,
                evidence="[ADVISORY 非阻塞，记录为 advisory finding] " + str(getattr(finding, "evidence", "")),
            )
    original_fail_count = sum(1 for f in out_findings
                              if str(getattr(f, "result", "")) == "FAIL")

    # 2) Apply deterministic verdicts per item (仅 deterministic 归属条款).
    for verdict in evaluation["verdicts"]:
        ac_id = verdict["ac_id"]
        if not ac_id or verdict["strength"] == "ADVISORY":
            continue
        if verdict.get("verdict_owner") != VERDICT_OWNER_DETERMINISTIC:
            continue
        matching = [f for f in out_findings if str(getattr(f, "ac_id", "")) == ac_id]
        if verdict["deterministic"] and verdict["status"] == "FAIL":
            if not any(str(getattr(f, "result", "")) == "FAIL" for f in matching):
                out_findings.append(factory.make(
                    ac_id, "FAIL", "[确定性证据] " + verdict["detail"],
                    "按契约项要求的确定性检查/数值范围修复后重交。"))
        elif verdict["deterministic"] and verdict["status"] == "PASS":
            for idx, finding in enumerate(out_findings):
                if (str(getattr(finding, "ac_id", "")) == ac_id
                        and str(getattr(finding, "result", "")) == "FAIL"):
                    overrides.append({
                        "ac_id": ac_id, "source": verdict["source"],
                        "verdict_owner": verdict.get("verdict_owner"),
                        "deterministic_status": verdict["status"],
                        "qa_excerpt": str(getattr(finding, "evidence", ""))[:300],
                    })
                    out_findings[idx] = _replace_finding(
                        finding, result="PASS", defect_type=None,
                        evidence="[确定性证据优先覆盖 QA 自述] " + verdict["detail"]
                                 + "；QA 原述：" + str(getattr(finding, "evidence", ""))[:300],
                    )
    # 3) Backfill per-item verdict with QA self-report for auditability.
    for verdict in evaluation["verdicts"]:
        ac_id = verdict["ac_id"]
        qa_results = [str(getattr(f, "result", "")) for f in out_findings
                      if str(getattr(f, "ac_id", "")) == ac_id]
        verdict["qa_results"] = qa_results
        if verdict["strength"] == "ADVISORY":
            if verdict["advisory_failure"] or ac_id in advisory_qa_failed or "FAIL" in qa_results:
                verdict["advisory_failure"] = True
                verdict["effective_result"] = "ADVISORY_FAIL"
            else:
                verdict["effective_result"] = "ADVISORY_PASS"
        elif verdict["status"] == "FAIL":
            verdict["effective_result"] = "FAIL"
        elif verdict["status"] == "PASS":
            verdict["effective_result"] = "PASS"
        else:
            verdict["effective_result"] = "FAIL" if "FAIL" in qa_results else (
                "PASS" if "PASS" in qa_results else "NO_VERDICT")
        verdict["deterministic_overridden_qa"] = any(o["ac_id"] == ac_id for o in overrides)

    remaining_fail = any(str(getattr(f, "result", "")) == "FAIL" for f in out_findings)
    if remaining_fail or evaluation["blocking_failures"]:
        final_decision = "FAIL"
    elif (decision == "FAIL" and (advisory_qa_failed or overrides)
          and (len(overrides) + len(advisory_qa_failed) >= original_fail_count)):
        # QA 的 FAIL 结论完全建立在被确定性证据覆盖或被判为非阻塞 ADVISORY 的自述上。
        final_decision = "PASS"
    else:
        final_decision = decision if decision in ("PASS", "FAIL") else (
            "FAIL" if remaining_fail else "PASS")
    return {
        "schema_version": STRENGTH_EVAL_SCHEMA,
        "decision": final_decision,
        "findings": out_findings,
        "verdicts": evaluation["verdicts"],
        "advisory_findings": advisory_records,
        "deterministic_overrides": overrides,
        "blocking_failures": evaluation["blocking_failures"],
        "uncompiled": evaluation["uncompiled"],
        "deterministic_requirement_landed": evaluation["deterministic_requirement_landed"],
    }


def verdict_requires_qa(verdict: Dict[str, Any]) -> bool:
    if verdict.get("verdict_owner") == VERDICT_OWNER_QA_RUBRIC:
        return True
    return verdict["status"] in ("NO_MEASUREMENT", "NOT_RUN", "QA_RUBRIC", "UNCOMPILED")


def contract_strength_summary(result: Dict[str, Any]) -> Dict[str, Any]:
    """Compact, JSON-serialisable audit summary for L2 QA notes."""
    return {
        "schema_version": result.get("schema_version"),
        "verdicts": [
            {key: v.get(key) for key in (
                "ac_id", "source_ac_id", "strength", "check_id", "verdict_owner", "status", "source",
                "deterministic", "blocking", "advisory_failure", "measured", "range",
                "qa_results", "effective_result", "deterministic_overridden_qa", "detail")}
            for v in result.get("verdicts") or []
        ],
        "advisory_findings": result.get("advisory_findings") or [],
        "deterministic_overrides": result.get("deterministic_overrides") or [],
        "uncompiled": [v.get("ac_id") for v in result.get("uncompiled") or []],
        "deterministic_requirement_landed": result.get("deterministic_requirement_landed"),
    }


def collect_contract_evidence(ctx: Dict[str, Any], l1_details: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Gather deterministic evidence supplied by context / L1 report."""
    evidence: Dict[str, Any] = {"checks": [], "measurements": {}, "replays": {}}
    sources = [l1_details if isinstance(l1_details, dict) else {}, ctx if isinstance(ctx, dict) else {}]
    for source in sources:
        raw = source.get("contract_evidence")
        if isinstance(raw, dict):
            for key in ("checks", "check_results"):
                value = raw.get(key)
                if isinstance(value, dict):
                    evidence["checks"].extend(
                        {"check_id": cid, **val} if isinstance(val, dict) else {"check_id": cid, "result": val}
                        for cid, val in value.items())
                elif isinstance(value, list):
                    evidence["checks"].extend(v for v in value if isinstance(v, dict))
            for key in ("measurements",):
                value = raw.get(key)
                if isinstance(value, dict):
                    evidence["measurements"].update(value)
                elif isinstance(value, list):
                    for entry in value:
                        if isinstance(entry, dict):
                            pass
                    # keep list form for the evaluator
                    evidence.setdefault("measurements_list", []).extend(value)
            replays = raw.get("replays") or raw.get("scenario_replays")
            if isinstance(replays, dict):
                evidence["replays"].update(replays)
            elif isinstance(replays, list):
                evidence.setdefault("replays_list", []).extend(replays)
        checks = source.get("contract_check_results")
        if isinstance(checks, dict):
            evidence["checks"].extend(
                {"check_id": cid, **val} if isinstance(val, dict) else {"check_id": cid, "result": val}
                for cid, val in checks.items())
        elif isinstance(checks, list):
            evidence["checks"].extend(v for v in checks if isinstance(v, dict))
        measurements = source.get("contract_measurements")
        if isinstance(measurements, dict):
            evidence["measurements"].update(measurements)
    if evidence.get("measurements_list"):
        merged = dict(evidence["measurements"])
        for entry in evidence["measurements_list"]:
            if not isinstance(entry, dict):
                continue
            number = _number(entry.get("value", entry.get("measured_value", entry.get("measured"))))
            if number is None:
                continue
            for key in ("ac_id", "source_ac_id", "check_id"):
                value = str(entry.get(key) or "").strip()
                if value:
                    merged[value] = number
        evidence["measurements"] = merged
        evidence.pop("measurements_list", None)
    if evidence.get("replays_list"):
        replays = dict(evidence["replays"])
        for entry in evidence["replays_list"]:
            if not isinstance(entry, dict):
                continue
            payload = {**entry, "passed": bool(entry.get("passed"))}
            for key in ("ac_id", "source_ac_id", "scenario_ac_id", "req_id"):
                value = str(entry.get(key) or "").strip()
                if value:
                    replays.setdefault(value, payload)
        evidence["replays"] = replays
        evidence.pop("replays_list", None)
    return evidence
