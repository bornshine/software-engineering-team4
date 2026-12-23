"""Two-tier acceptance contract, frozen seam receipt interface, and L1 intent parser.

Implements Milestone A0a-0 and A0a-1 parsing/invariant foundations from
``docs/12_21_l2_acceptance_governance_and_integration_escalation.md`` (v2.4):

- Frozen error codes (6) and ``SeamReceiptStatus`` state machine (§4.4)
- Frozen ``SeamVerifyReceipt`` / ``SeamCheckRecord`` DTOs (`seam_verify_receipt/v1`)
- ``compute_runner_env_digest`` and ``make_seam_receipt_id``
- Zero-break L1 intent parser supporting ``[TARGET range=MIN~MAX target<=V]`` /
  ``[TARGET range=MIN~MAX target>=V]`` (and legacy formats without guessing)
- ``acceptance_contract/v1`` models and 6 0-Token compilation invariants (§3.4)

Layer isolation: imports only stdlib, pydantic, and ``se_contracts.*``.
"""

from __future__ import annotations

import re
from enum import Enum
from typing import AbstractSet, Any, Dict, List, Literal, Optional, Sequence, Set, Tuple

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .hashing import stable_json_sha256
from .schemas import ScenarioExpect, ScenarioStep

# ---------------------------------------------------------------------------
# Schema versions & constants
# ---------------------------------------------------------------------------

ACCEPTANCE_CONTRACT_SCHEMA_VERSION = "acceptance_contract/v1"
SEAM_VERIFY_RECEIPT_SCHEMA_VERSION = "seam_verify_receipt/v1"
SEAM_SCENARIO_SCHEMA_VERSION = "seam_scenario/v1"

SEAM_SYMBOL_CLOSURE_CHECK_ID = "SEAM.CONTRACT.SYMBOL_CLOSURE"
SEAM_BUILD_ENTRY_STATIC_CHECK_ID = "SEAM.BUILD_AND_ENTRY_STATIC"
SEAM_REPLAY_CROSS_MODULE_CHECK_ID = "SEAM.REPLAY.CROSS_MODULE"
SEAM_ASSET_INDEX_BINDING_CHECK_ID = "SEAM.ASSET.INDEX_BINDING"

# ---------------------------------------------------------------------------
# Frozen error codes (§4.4.3 — exact 6 codes)
# ---------------------------------------------------------------------------

ERR_SEAM_RECEIPTS_MISSING_OR_FAILED = "ERR_SEAM_RECEIPTS_MISSING_OR_FAILED"
ERR_SEAM_RUNNER_DIGEST_UNTRUSTED = "ERR_SEAM_RUNNER_DIGEST_UNTRUSTED"
ERR_SEAM_RECEIPT_INCOMPLETE = "ERR_SEAM_RECEIPT_INCOMPLETE"
ERR_SEAM_SCENARIO_DIGEST_MISMATCH = "ERR_SEAM_SCENARIO_DIGEST_MISMATCH"
ERR_L2_SEAM_RERUN_DISAGREEMENT = "ERR_L2_SEAM_RERUN_DISAGREEMENT"
ERR_SEAM_REWORK_LIMIT_REACHED = "ERR_SEAM_REWORK_LIMIT_REACHED"

SEAM_ERROR_CODES = frozenset(
    {
        ERR_SEAM_RECEIPTS_MISSING_OR_FAILED,
        ERR_SEAM_RUNNER_DIGEST_UNTRUSTED,
        ERR_SEAM_RECEIPT_INCOMPLETE,
        ERR_SEAM_SCENARIO_DIGEST_MISMATCH,
        ERR_L2_SEAM_RERUN_DISAGREEMENT,
        ERR_SEAM_REWORK_LIMIT_REACHED,
    }
)

# ---------------------------------------------------------------------------
# Seam receipt state machine (§4.4.2)
# ---------------------------------------------------------------------------


class SeamReceiptStatus(str, Enum):
    """Lifecycle status of one row in ``total_seam_receipts``."""

    PENDING = "PENDING"
    PASS = "PASS"
    FAILED = "FAILED"
    SUPERSEDED = "SUPERSEDED"


ALLOWED_SEAM_RECEIPT_TRANSITIONS: Dict[SeamReceiptStatus, frozenset[SeamReceiptStatus]] = {
    SeamReceiptStatus.PENDING: frozenset(
        {SeamReceiptStatus.PASS, SeamReceiptStatus.FAILED, SeamReceiptStatus.SUPERSEDED}
    ),
    SeamReceiptStatus.FAILED: frozenset(
        {SeamReceiptStatus.PENDING, SeamReceiptStatus.SUPERSEDED}
    ),
    SeamReceiptStatus.PASS: frozenset({SeamReceiptStatus.SUPERSEDED}),
    SeamReceiptStatus.SUPERSEDED: frozenset(),  # irreversible terminal state
}


def validate_seam_receipt_transition(
    current: SeamReceiptStatus | str,
    target: SeamReceiptStatus | str,
) -> SeamReceiptStatus:
    """Validate a ``SeamReceiptStatus`` state transition.

    Raises ``ValueError`` on unknown statuses or disallowed transitions
    (including any transition out of ``SUPERSEDED`` or ``PASS -> FAILED/PENDING``).
    """
    cur = current if isinstance(current, SeamReceiptStatus) else SeamReceiptStatus(str(current))
    tgt = target if isinstance(target, SeamReceiptStatus) else SeamReceiptStatus(str(target))
    if tgt not in ALLOWED_SEAM_RECEIPT_TRANSITIONS[cur]:
        raise ValueError(f"非法接缝回执状态迁移：{cur.value} -> {tgt.value}")
    return tgt


# ---------------------------------------------------------------------------
# Frozen SeamVerifyReceipt DTOs (§4.4.1)
# ---------------------------------------------------------------------------


class SeamCheckRecord(BaseModel):
    """Minimal schema for one check record inside a ``SeamVerifyReceipt``."""

    model_config = ConfigDict(extra="forbid")

    seam_id: str
    check_id: str
    check_version: str
    run_mode: Literal["REAL", "MOCK", "NONE"]
    result: Literal["PASS", "FAIL", "NOT_RUN", "NOT_APPLICABLE"]
    evidence: Dict[str, Any] = Field(default_factory=dict)


class SeamScenarioSpec(BaseModel):
    """Cross-module replay scenario schema (`seam_scenario/v1`, v2.4 R3-7).

    Kept separate from ``scenario/v1`` so single-``req_id`` loaders/filters
    (e.g. ``scenario_policy.py:224``) never drop or misclassify seam scenarios.
    """

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["seam_scenario/v1"] = SEAM_SCENARIO_SCHEMA_VERSION
    scenario_id: str
    checkpoint_id: str
    req_ids: List[str]
    covers: List[str]
    title: str = ""
    initial_state: Dict[str, Any] = Field(default_factory=dict)
    steps: List[ScenarioStep] = Field(default_factory=list)
    expect: ScenarioExpect
    # R4-6: reference acceptance_contract/v1.active_threshold instead of hardcoding values.
    threshold_ref: Optional[str] = None

    @field_validator("req_ids")
    @classmethod
    def _validate_req_ids(cls, value: List[str]) -> List[str]:
        cleaned = [str(x).strip() for x in (value or []) if str(x).strip()]
        if len(cleaned) < 2 or len(cleaned) != len(set(cleaned)):
            raise ValueError("seam_scenario/v1 的 req_ids 至少包含 2 个不重复的需求 ID。")
        return cleaned

    @field_validator("covers")
    @classmethod
    def _validate_covers(cls, value: List[str]) -> List[str]:
        cleaned = [str(x).strip() for x in (value or []) if str(x).strip()]
        if not cleaned or len(cleaned) != len(set(cleaned)):
            raise ValueError("seam_scenario/v1 的 covers 必须为非空且不重复的 seam_id 列表。")
        return cleaned


class SeamVerifyReceipt(BaseModel):
    """Frozen seam verification receipt (`seam_verify_receipt/v1`)."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["seam_verify_receipt/v1"] = SEAM_VERIFY_RECEIPT_SCHEMA_VERSION
    receipt_id: str
    project_id: str
    spec_version: str
    checkpoint_id: str
    head_commit: str
    head_tree_sha256: str
    acceptance_basis_sha256: str
    runner_env_digest: str
    seam_runner_code_digest: str
    group_revisions: Dict[str, int] = Field(default_factory=dict)
    scenario_digests: Dict[str, str] = Field(default_factory=dict)
    status: SeamReceiptStatus = SeamReceiptStatus.PENDING
    verdict: Optional[Literal["PASS", "FAIL", "PENDING"]] = None
    attempt: int = 1
    rework_attempt: int = 0
    check_records: List[SeamCheckRecord] = Field(default_factory=list)
    evidence_archive_path: Optional[str] = None
    verified_at: Optional[str] = None


def compute_runner_env_digest(
    *,
    seam_runner_code_digest: str,
    build_smoke_config_sha256: str,
    harness_template_version: str,
    engine_toolchain_version: str,
) -> str:
    """Deterministic digest covering runner code, build smoke config, harness, and toolchain."""
    return stable_json_sha256(
        {
            "seam_runner_code_digest": str(seam_runner_code_digest or ""),
            "build_smoke_config_sha256": str(build_smoke_config_sha256 or ""),
            "harness_template_version": str(harness_template_version or ""),
            "engine_toolchain_version": str(engine_toolchain_version or ""),
        }
    )


def make_seam_receipt_id(
    project_id: str,
    spec_version: str,
    checkpoint_id: str,
    head_tree_sha256: str,
    acceptance_basis_sha256: str,
    runner_env_digest: str,
) -> str:
    """Deterministic receipt ID derived from the 6-tuple ledger primary key."""
    digest = stable_json_sha256(
        {
            "project_id": project_id,
            "spec_version": spec_version,
            "checkpoint_id": checkpoint_id,
            "head_tree_sha256": head_tree_sha256,
            "acceptance_basis_sha256": acceptance_basis_sha256,
            "runner_env_digest": runner_env_digest,
        }
    )
    return f"seam-rec-{digest[:16]}"


# ---------------------------------------------------------------------------
# L1 acceptance intent parser & structured target_spec (§3.1, §3.2)
# ---------------------------------------------------------------------------

StrengthLiteral = Literal["HARD", "TARGET", "ADVISORY"]
DirectionLiteral = Literal["upper_bound", "lower_bound", "in_band"]
SeamTierLiteral = Literal["static_scan", "replay_scenario", "qa_rubric"]
ClauseCheckTypeLiteral = Literal["deterministic_script", "replay_scenario", "qa_rubric", "human_gate"]

_REQ_AC_PREFIX_RE = re.compile(r"^\[(?P<ac_id>[A-Za-z0-9_.-]+-AC\d+)\]\s*")
# Canonical form puts range= before target<= / target>= so legacy regex stays TARGET.
_STRENGTH_TAG_RE = re.compile(
    r"^\[(?P<kind>HARD|ADVISORY|TARGET)(?P<attrs>[^\]]*)\]\s*",
    re.IGNORECASE,
)
_RANGE_ATTR_RE = re.compile(
    r"\brange\s*=\s*(?P<range>[^\s\]]+)",
    re.IGNORECASE,
)
_TARGET_ATTR_RE = re.compile(
    r"\btarget\s*(?P<op><=|>=)\s*(?P<val>[^\s\]]+)",
    re.IGNORECASE,
)
_QTY_RE = re.compile(
    r"^(?P<num>-?\d+(?:\.\d+)?)\s*(?P<unit>[A-Za-z%]+)?$"
)


def _normalize_unit(raw_unit: Optional[str]) -> str:
    return str(raw_unit or "").strip().lower()


def _parse_quantity(raw: str) -> Optional[Tuple[float, str]]:
    m = _QTY_RE.match(str(raw or "").strip())
    if not m:
        return None
    try:
        value = float(m.group("num"))
    except ValueError:
        return None
    return value, _normalize_unit(m.group("unit"))


def _parse_range_pair(raw_range: str) -> Optional[Tuple[float, float, str]]:
    parts = str(raw_range or "").split("~")
    if len(parts) != 2:
        return None
    lo = _parse_quantity(parts[0])
    hi = _parse_quantity(parts[1])
    if lo is None or hi is None:
        return None
    lo_v, lo_u = lo
    hi_v, hi_u = hi
    if lo_u and hi_u and lo_u != hi_u:
        return None
    unit = lo_u or hi_u
    if lo_v > hi_v:
        return None
    return lo_v, hi_v, unit


class TargetEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    min: float
    max: float
    raw: str


class TargetMeasurement(BaseModel):
    model_config = ConfigDict(extra="forbid")

    probe_check_id: Optional[str] = None
    value_field: str = "evidence.measured_value"
    unit: Optional[str] = None


class TargetSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    direction: Optional[DirectionLiteral] = None
    unit: str = ""
    authorized_envelope: Optional[TargetEnvelope] = None
    initial_target: Optional[float] = None
    active_threshold: Optional[float] = None
    max_step_ratio: float = 0.5
    measurement: Optional[TargetMeasurement] = None
    auto_adjustable: bool = False
    auto_adjustable_reason: Optional[str] = None


class ParsedL1Intent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_req_id: str
    source_ac_id: str
    source_text: str
    statement: str
    strength: StrengthLiteral
    has_explicit_tag: bool
    range_raw: Optional[str] = None
    target_spec: Optional[TargetSpec] = None
    parse_errors: List[str] = Field(default_factory=list)


def parse_l1_acceptance_intent(
    raw_text: str,
    *,
    req_id: str,
    index: int = 1,
    measurement_probe_check_id: Optional[str] = None,
    registered_numeric_probes: AbstractSet[str] = frozenset(),
    in_band: bool = False,
) -> ParsedL1Intent:
    """Deterministically parse one L1 ``acceptance_criteria`` line into a structured intent.

    Rules (v2.4 §3.1, §3.2):
    - Untagged historical entries default conservatively to ``HARD``.
    - Canonical TARGET tag is ``[TARGET range=MIN~MAX target<=V]`` (or ``target>=V``).
    - Reversed ``[TARGET target<=V range=MIN~MAX]`` is defensively accepted.
    - Missing ``target<=`` / ``target>=`` NEVER guesses ``min`` or ``max``:
      ``initial_target=None``, ``active_threshold=None``, ``auto_adjustable=False``.
    - ``in_band`` is never auto-adjustable in v1.
    - ``auto_adjustable`` is ``True`` only when direction, bounds, unit, explicit
      initial_target (``min <= initial_target <= max``), and a registered numeric
      probe are all valid.
    """
    source_text = str(raw_text or "").strip()
    rest = source_text
    source_ac_id = f"{req_id}-AC{index}"
    pm = _REQ_AC_PREFIX_RE.match(rest)
    if pm:
        source_ac_id = pm.group("ac_id")
        rest = rest[pm.end() :].strip()

    tm = _STRENGTH_TAG_RE.match(rest)
    if not tm:
        return ParsedL1Intent(
            source_req_id=req_id,
            source_ac_id=source_ac_id,
            source_text=source_text,
            statement=rest,
            strength="HARD",
            has_explicit_tag=False,
        )

    strength: StrengthLiteral = tm.group("kind").upper()  # type: ignore[assignment]
    attrs = (tm.group("attrs") or "").strip()
    statement = rest[tm.end() :].strip()

    if strength != "TARGET":
        return ParsedL1Intent(
            source_req_id=req_id,
            source_ac_id=source_ac_id,
            source_text=source_text,
            statement=statement,
            strength=strength,
            has_explicit_tag=True,
        )

    parse_errors: List[str] = []
    # Normalize spaces around '=' so `[TARGET range = 0.5s~1.0s target <= 0.5s]` works.
    compact_attrs = re.sub(r"\s*=\s*", "=", attrs)
    compact_attrs = re.sub(r"\s*(<=|>=)\s*", r"\1", compact_attrs)
    rm = _RANGE_ATTR_RE.search(compact_attrs)
    tgm = _TARGET_ATTR_RE.search(compact_attrs)

    raw_range = rm.group("range").strip() if rm else None
    # Strip trailing accidental tokens if a legacy regex kept them inside range.
    if raw_range and "target" in raw_range.lower():
        raw_range = re.split(r"\s+", raw_range, maxsplit=1)[0].strip()

    envelope: Optional[TargetEnvelope] = None
    env_unit = ""
    if raw_range:
        parsed_rng = _parse_range_pair(raw_range)
        if parsed_rng is None:
            parse_errors.append(f"非法 range 区间或单位不一致: {raw_range}")
        else:
            lo_v, hi_v, env_unit = parsed_rng
            envelope = TargetEnvelope(min=lo_v, max=hi_v, raw=raw_range)

    direction: Optional[DirectionLiteral] = "in_band" if in_band else None
    initial_target: Optional[float] = None
    target_unit = ""
    if tgm:
        op = tgm.group("op")
        raw_val = tgm.group("val").strip()
        parsed_val = _parse_quantity(raw_val)
        if parsed_val is None:
            parse_errors.append(f"非法 target 数值: {raw_val}")
        else:
            initial_target, target_unit = parsed_val
            if not in_band:
                direction = "upper_bound" if op == "<=" else "lower_bound"

    # Cross-validate unit & envelope bounds without guessing missing target.
    if envelope is not None and initial_target is not None:
        if env_unit and target_unit and env_unit != target_unit:
            parse_errors.append(
                f"target 单位 ({target_unit}) 与 range 单位 ({env_unit}) 不一致。"
            )
        if not (envelope.min <= initial_target <= envelope.max):
            parse_errors.append(
                f"initial_target ({initial_target}) 越出 authorized_envelope "
                f"[{envelope.min}, {envelope.max}]。"
            )

    unit = env_unit or target_unit
    measurement: Optional[TargetMeasurement] = None
    if measurement_probe_check_id:
        measurement = TargetMeasurement(
            probe_check_id=measurement_probe_check_id,
            unit=unit or None,
        )

    active_threshold: Optional[float] = initial_target if not parse_errors else None
    auto_adjustable = False
    reason: Optional[str] = None
    if parse_errors:
        reason = "; ".join(parse_errors)
    elif in_band or direction == "in_band":
        reason = "in_band_not_supported_in_v1"
    elif envelope is None:
        reason = "missing_authorized_envelope"
    elif initial_target is None or direction is None:
        reason = "missing_explicit_initial_target"
    elif not measurement or not measurement.probe_check_id:
        reason = "missing_numeric_probe"
    elif measurement.probe_check_id not in registered_numeric_probes:
        reason = "unregistered_numeric_probe"
    else:
        auto_adjustable = True

    spec = TargetSpec(
        direction=direction,
        unit=unit,
        authorized_envelope=envelope,
        initial_target=initial_target,
        active_threshold=active_threshold,
        max_step_ratio=0.5,
        measurement=measurement,
        auto_adjustable=auto_adjustable,
        auto_adjustable_reason=reason,
    )
    return ParsedL1Intent(
        source_req_id=req_id,
        source_ac_id=source_ac_id,
        source_text=source_text,
        statement=statement,
        strength="TARGET",
        has_explicit_tag=True,
        range_raw=raw_range,
        target_spec=spec,
        parse_errors=parse_errors,
    )


# ---------------------------------------------------------------------------
# acceptance_contract/v1 models & 6 0-Token invariants (§3.3, §3.4)
# ---------------------------------------------------------------------------


class TaskAcceptanceClause(BaseModel):
    model_config = ConfigDict(extra="forbid")

    clause_id: str
    task_id: str
    source_req_id: str
    source_ac_id: str
    source_text: str
    observable_statement: str
    strength: StrengthLiteral
    target_spec: Optional[TargetSpec] = None
    check_type: ClauseCheckTypeLiteral
    registered_check_id: Optional[str] = None
    check_ref: Optional[str] = None
    evidence_required: List[str] = Field(default_factory=list)
    status: Literal["ACTIVE", "WAIVED", "SUPERSEDED"] = "ACTIVE"
    adjustment_count: int = 0
    clarify_free_used: bool = False


class SeamClause(BaseModel):
    model_config = ConfigDict(extra="forbid")

    seam_id: str
    checkpoint_id: str
    seam_tier: SeamTierLiteral
    source_req_ids: List[str] = Field(default_factory=list)
    source_text: str
    observable_statement: str
    strength: StrengthLiteral = "HARD"
    check_id: str
    scenario_paths: List[str] = Field(default_factory=list)
    required: bool = True
    deferred_reason: Optional[str] = None


STATIC_SEAM_CHECKPOINT_ID = "XINTEG-STATIC-01"
STATIC_PREVIEW_ID = "XINTEG-STATIC-PREVIEW"


class SeamCheckpointSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    checkpoint_id: str
    title: str
    trigger_groups: List[str] = Field(default_factory=list)
    seam_clause_ids: List[str] = Field(default_factory=list)
    required: bool = True
    source: Literal["handoff_derived", "architecture_plan"] = "handoff_derived"


class AcceptanceContractV1(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["acceptance_contract/v1"] = ACCEPTANCE_CONTRACT_SCHEMA_VERSION
    project_id: str
    spec_version: str
    contract_revision: int = 1
    handoff_sha256: str
    task_clauses: List[TaskAcceptanceClause] = Field(default_factory=list)
    seam_clauses: List[SeamClause] = Field(default_factory=list)
    seam_checkpoints: List[SeamCheckpointSpec] = Field(default_factory=list)
    trusted_seam_runner_digests: List[str] = Field(default_factory=list)

    def contract_sha256(self) -> str:
        return stable_json_sha256(self.model_dump(mode="json"))

    def summary(self) -> Dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "contract_revision": self.contract_revision,
            "contract_sha256": self.contract_sha256(),
            "task_clause_count": len(self.task_clauses),
            "seam_clause_count": len(self.seam_clauses),
            "seam_checkpoint_count": len(self.seam_checkpoints),
            "seam_clauses": [c.model_dump(mode="json") for c in self.seam_clauses],
        }


def _checkpoint_field(cp: SeamCheckpointSpec | Dict[str, Any], key: str, default: Any = None) -> Any:
    if isinstance(cp, dict):
        return cp.get(key, default)
    return getattr(cp, key, default)


def expected_entry_trigger_groups(plan_groups: Dict[str, Any]) -> List[str]:
    """Return the minimum groups that MUST trigger ``SEAM.BUILD_AND_ENTRY_STATIC`` (R5-4).

    Prefers explicit entry-producing groups (``TG-BOOTSTRAP-TECH`` and
    ``TG-INTEG-RUNTIME`` when present in ``plan_groups``); otherwise falls back
    to all required groups in ``plan_groups`` (or all groups if none flagged).
    """
    if not isinstance(plan_groups, dict) or not plan_groups:
        return []
    entry_candidates = [
        gid for gid in ("TG-BOOTSTRAP-TECH", "TG-INTEG-RUNTIME") if gid in plan_groups
    ]
    if entry_candidates:
        return sorted(entry_candidates)
    required = [
        gid
        for gid, grp in plan_groups.items()
        if isinstance(grp, dict) and grp.get("required") is True
    ]
    return sorted(required or plan_groups.keys())


def validate_entry_static_trigger_groups(
    checkpoint: SeamCheckpointSpec | Dict[str, Any],
    plan_groups: Dict[str, Any],
) -> List[str]:
    """Validate R5-4: ``SEAM.BUILD_AND_ENTRY_STATIC`` must include entry-producing groups."""
    errors: List[str] = []
    required_triggers = set(expected_entry_trigger_groups(plan_groups))
    actual_triggers = {
        str(g) for g in (_checkpoint_field(checkpoint, "trigger_groups", []) or [])
    }
    cp_id = str(_checkpoint_field(checkpoint, "checkpoint_id", ""))
    missing = sorted(required_triggers - actual_triggers)
    if missing:
        errors.append(
            f"检查点 {cp_id} 包含 {SEAM_BUILD_ENTRY_STATIC_CHECK_ID}，"
            f"但 trigger_groups 缺少入口生产组：{missing}"
        )
    return errors


def _iter_bundle_acs(bundle: Any) -> List[Tuple[str, int, str]]:
    """Yield ``(req_id, index, ac_text)`` across all 4 requirement tables."""
    out: List[Tuple[str, int, str]] = []
    if bundle is None:
        return out
    for attr in (
        "system_requirements",
        "narrative_requirements",
        "art_requirements",
        "audio_requirements",
    ):
        table = getattr(bundle, attr, None)
        for item in getattr(table, "stage_deliverables", None) or []:
            req_id = str(getattr(item, "req_id", "") or "")
            if not req_id:
                continue
            for idx, ac_text in enumerate(getattr(item, "acceptance_criteria", None) or [], start=1):
                txt = str(ac_text or "").strip()
                if txt:
                    out.append((req_id, idx, txt))
    return out


_STRENGTH_RANK = {"ADVISORY": 0, "TARGET": 1, "HARD": 2}


def validate_acceptance_contract_invariants(
    contract: AcceptanceContractV1,
    bundle: Any,
    plan_groups: Dict[str, Any],
    *,
    registered_numeric_probes: AbstractSet[str] = frozenset(),
    approved_seam_scenarios: Optional[Dict[str, str]] = None,
    enforce_approved_scenarios: bool = False,
) -> List[str]:
    """Check all 6 0-Token invariants from v2.4 §3.4. Returns list of errors."""
    errors: List[str] = []

    # Invariant 1 & 4: single-task AC coverage closure + strength never downgraded.
    clauses_by_source: Dict[Tuple[str, str], List[TaskAcceptanceClause]] = {}
    for tc in contract.task_clauses:
        clauses_by_source.setdefault((tc.source_req_id, tc.source_ac_id), []).append(tc)

    for req_id, idx, ac_text in _iter_bundle_acs(bundle):
        intent = parse_l1_acceptance_intent(ac_text, req_id=req_id, index=idx)
        matched = clauses_by_source.get((req_id, intent.source_ac_id), [])
        if not matched:
            errors.append(
                f"不变量1(覆盖闭合): L1 意图 {intent.source_ac_id} 未映射到任何 task_clauses。"
            )
            continue
        expected_rank = _STRENGTH_RANK[intent.strength]
        for clause in matched:
            if _STRENGTH_RANK[clause.strength] < expected_rank:
                errors.append(
                    f"不变量4(强度不降级): {clause.clause_id} 强度 {clause.strength} "
                    f"低于 L1 源强度 {intent.strength}。"
                )

    # Invariant 2 & 6: static seam coverage (independent of architect fallback) + entry triggers.
    static_check_ids = {
        sc.check_id for sc in contract.seam_clauses if sc.seam_tier == "static_scan"
    }
    for req_check in (SEAM_SYMBOL_CLOSURE_CHECK_ID, SEAM_BUILD_ENTRY_STATIC_CHECK_ID):
        if req_check not in static_check_ids:
            errors.append(f"不变量2(静态接缝闭合): 缺少必需静态接缝检查 {req_check}。")

    clause_by_id = {sc.seam_id: sc for sc in contract.seam_clauses}
    found_entry_cp = False
    for cp in contract.seam_checkpoints:
        cp_clauses = [clause_by_id[cid] for cid in cp.seam_clause_ids if cid in clause_by_id]
        if any(c.check_id == SEAM_BUILD_ENTRY_STATIC_CHECK_ID for c in cp_clauses):
            found_entry_cp = True
            for err in validate_entry_static_trigger_groups(cp, plan_groups):
                errors.append(f"不变量6(入口触发组): {err}")
    if SEAM_BUILD_ENTRY_STATIC_CHECK_ID in static_check_ids and not found_entry_cp:
        errors.append(
            f"不变量6(入口触发组): {SEAM_BUILD_ENTRY_STATIC_CHECK_ID} 未绑定到任何 seam_checkpoint。"
        )

    # Invariant 3: replay seams cannot pass without real scenarios (unless explicitly deferred).
    for sc in contract.seam_clauses:
        if sc.seam_tier != "replay_scenario":
            continue
        if sc.deferred_reason:
            continue
        if not sc.required:
            continue
        if not sc.scenario_paths:
            errors.append(
                f"不变量3(禁止空壳放行): 必需回放接缝 {sc.seam_id} 缺少 scenario_paths。"
            )
            continue
        if enforce_approved_scenarios:
            approved = approved_seam_scenarios or {}
            missing_sc = [p for p in sc.scenario_paths if p not in approved]
            if missing_sc:
                errors.append(
                    f"不变量3(禁止空壳放行): 回放接缝 {sc.seam_id} 缺少 G2 批准场景：{missing_sc}"
                )

    # Invariant 5: no auto_adjustable without explicit target, non-in_band, registered probe, in-envelope.
    for tc in contract.task_clauses:
        spec = tc.target_spec
        if spec is None:
            continue
        if spec.auto_adjustable:
            if spec.direction not in ("upper_bound", "lower_bound"):
                errors.append(
                    f"不变量5(包络与探针): {tc.clause_id} direction={spec.direction} 不允许自动调标。"
                )
            if spec.initial_target is None or spec.authorized_envelope is None or spec.active_threshold is None:
                errors.append(
                    f"不变量5(包络与探针): {tc.clause_id} 缺少显式 initial_target/envelope/active_threshold。"
                )
            else:
                if not (spec.authorized_envelope.min <= spec.active_threshold <= spec.authorized_envelope.max):
                    errors.append(
                        f"不变量5(包络与探针): {tc.clause_id} active_threshold="
                        f"{spec.active_threshold} 越出 [{spec.authorized_envelope.min}, {spec.authorized_envelope.max}]。"
                    )
            probe_id = spec.measurement.probe_check_id if spec.measurement else None
            if not probe_id or probe_id not in registered_numeric_probes:
                errors.append(
                    f"不变量5(包络与探针): {tc.clause_id} 未绑定已注册数值探针。"
                )
        elif spec.authorized_envelope is not None and spec.active_threshold is not None:
            if not (spec.authorized_envelope.min <= spec.active_threshold <= spec.authorized_envelope.max):
                errors.append(
                    f"不变量5(包络与探针): {tc.clause_id} active_threshold="
                    f"{spec.active_threshold} 越出 [{spec.authorized_envelope.min}, {spec.authorized_envelope.max}]。"
                )

    return errors


# ---------------------------------------------------------------------------
# Runtime threshold evaluation & threshold_ref lookup (v2.4 §3.2 / R4-6)
# ---------------------------------------------------------------------------


def evaluate_target_threshold(
    target_spec: Optional[TargetSpec],
    measured_value: float,
) -> Tuple[bool, str]:
    """Evaluate ``measured_value`` against ``target_spec.active_threshold``.

    Never guesses missing direction/threshold and rejects ``in_band`` in v1.
    Returns ``(passed, reason)``.
    """
    if target_spec is None:
        return False, "missing_target_spec"
    if target_spec.direction == "in_band":
        return False, "in_band_not_supported_in_v1"
    if target_spec.direction not in ("upper_bound", "lower_bound"):
        return False, "missing_direction"
    if target_spec.active_threshold is None:
        return False, "missing_active_threshold"
    try:
        actual = float(measured_value)
        threshold = float(target_spec.active_threshold)
    except (TypeError, ValueError):
        return False, "invalid_numeric_value"
    if target_spec.direction == "upper_bound":
        ok = actual <= threshold
        return ok, f"{actual} <= {threshold}" if ok else f"{actual} > {threshold}"
    ok = actual >= threshold
    return ok, f"{actual} >= {threshold}" if ok else f"{actual} < {threshold}"


def resolve_threshold_ref(
    contract: AcceptanceContractV1 | Dict[str, Any],
    threshold_ref: str,
) -> Optional[Tuple[TaskAcceptanceClause, float]]:
    """Resolve ``<clause_id>.active_threshold`` dynamically from ``acceptance_contract/v1``.

    Keeps G2-frozen ``seam_scenario/v1`` bytes decoupled from mutable thresholds (v2.4 R4-6).
    """
    ref = str(threshold_ref or "").strip()
    if not ref or not ref.endswith(".active_threshold"):
        return None
    clause_id = ref[: -len(".active_threshold")].strip()
    if not clause_id:
        return None
    parsed = (
        contract
        if isinstance(contract, AcceptanceContractV1)
        else AcceptanceContractV1.model_validate(contract)
    )
    for tc in parsed.task_clauses:
        if tc.clause_id == clause_id:
            if tc.target_spec is None or tc.target_spec.active_threshold is None:
                return None
            return tc, float(tc.target_spec.active_threshold)
    return None


# ---------------------------------------------------------------------------
# Stage B1: Structured error fingerprinting, CCR models & failure tracker
# (v2.4 §5.1 / R3-8 / R4-1 / R5-3)
# ---------------------------------------------------------------------------

VALID_FAILURE_CATEGORIES = frozenset(
    {
        "SCENARIO_ASSERT",
        "CONTRACT_SYMBOL",
        "WRITE_SCOPE",
        "BUILD_OR_IMPORT",
        "ENTRY_CONTRACT",
        "UI_OCCLUSION",
        "STATE_INDISTINCT",
        "AUDIO_TIMING_OR_CLIP",
        "NARRATIVE_TONE",
        "OTHER",
    }
)
VALID_DEFECT_TYPES = frozenset({"IMPLEMENTATION", "REQUIREMENT_DEFECT"})
_SYMBOL_OR_PATH_RE = re.compile(r"^[A-Za-z0-9_./:@#-]{1,180}$")

CCRChangeTypeLiteral = Literal[
    "CLARIFY",
    "EQUIVALENT_MEASUREMENT",
    "IN_ENVELOPE_TARGET",
    "TRIM_ADVISORY",
    "INTEGRATION_CONFLICT_DESCOPING",
    "DESCOPING_Q0",
    "HARD_REVISION",
]


def _normalize_defect_type(raw_defect_type: Optional[str]) -> str:
    val = str(raw_defect_type or "").strip().upper()
    if val in VALID_DEFECT_TYPES:
        return val
    return "UNKNOWN"


def compute_substantive_error_fingerprint(
    *,
    check_id: Optional[str],
    failure_category: Optional[str],
    failing_symbol_or_path: Optional[str],
    defect_type: Optional[str] = None,
) -> Dict[str, Any]:
    """Compute a non-free-text error fingerprint per v2.4 R4-1 & R5-3.

    Rules:
    - Auto-CCR counting is eligible ONLY when ``check_id``, ``failure_category``
      (hits the fixed 10-value enum), ``failing_symbol_or_path`` (single
      normalized symbol/path token without whitespace prose), AND ``defect_type``
      (hits ``IMPLEMENTATION | REQUIREMENT_DEFECT``) are ALL present and valid.
    - When ANY of those fields is missing or free-text, ``eligible_for_auto_ccr``
      is ``False``, ``fingerprint`` is ``None``, and only an audit-only
      ``audit_fingerprint = sha256(check_id, normalized_defect_type)`` is returned.
    """
    cid = str(check_id or "").strip()
    raw_cat = str(failure_category or "").strip().upper()
    cat_ok = raw_cat in VALID_FAILURE_CATEGORIES
    sym = str(failing_symbol_or_path or "").strip().replace("\\", "/")
    sym_ok = bool(sym and _SYMBOL_OR_PATH_RE.fullmatch(sym))
    norm_dt = _normalize_defect_type(defect_type)
    dt_ok = norm_dt in VALID_DEFECT_TYPES

    missing: List[str] = []
    if not cid:
        missing.append("check_id")
    if not cat_ok:
        missing.append("failure_category")
    if not sym_ok:
        missing.append("failing_symbol_or_path")
    if not dt_ok:
        missing.append("defect_type")

    audit_fp = stable_json_sha256(
        {"check_id": cid or "UNKNOWN", "defect_type": norm_dt}
    )
    if missing:
        return {
            "eligible_for_auto_ccr": False,
            "fingerprint": None,
            "audit_fingerprint": audit_fp,
            "normalized_defect_type": norm_dt,
            "missing_or_invalid_fields": missing,
        }
    fp = stable_json_sha256(
        {
            "check_id": cid,
            "failure_category": raw_cat,
            "failing_symbol_or_path": sym,
        }
    )
    return {
        "eligible_for_auto_ccr": True,
        "fingerprint": fp,
        "audit_fingerprint": audit_fp,
        "normalized_defect_type": norm_dt,
        "missing_or_invalid_fields": [],
    }


class CriteriaChangeRequest(BaseModel):
    """L3 -> L2 Criteria Change Request (`ccr/v1`, Stage B1)."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["ccr/v1"] = "ccr/v1"
    ccr_id: str
    project_id: str
    spec_version: str
    scope_id: str
    clause_id: str
    change_type: CCRChangeTypeLiteral
    reason: str
    error_fingerprint: Optional[str] = None
    substantive_fail_count: int = 0
    measured_value: Optional[float] = None
    proposed_threshold: Optional[float] = None
    alias_id: Optional[str] = None
    artifact_tree_sha256: Optional[str] = None
    evidence_refs: List[str] = Field(default_factory=list)
    status: Literal["AWAITING_CCR_DECISION", "APPROVED", "REJECTED", "ESCALATED_L1", "REVOKED"] = (
        "AWAITING_CCR_DECISION"
    )
    created_at: str = ""


class CCRDecision(BaseModel):
    """L2 -> L3 decision envelope for a CCR (`ccr_decision/v1`, Stage B1)."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["ccr_decision/v1"] = "ccr_decision/v1"
    ccr_id: str
    outcome: Literal["AUTO_APPROVED", "HUMAN_APPROVED", "REJECTED", "REQUIRES_HUMAN", "ESCALATED_L1"]
    approved_by: str
    auto_approver: Optional[str] = None
    new_contract_revision: Optional[int] = None
    new_acceptance_basis_sha256: Optional[str] = None
    change_id: Optional[str] = None
    shadow_recommendation: Optional[str] = None
    reason: str = ""
    decided_at: str = ""


class ContractAdjustmentRecord(BaseModel):
    """Auditable adjustment record supporting one-click human ``revoke`` (Stage B2)."""

    model_config = ConfigDict(extra="forbid")

    change_id: str
    ccr_id: str
    clause_id: str
    change_type: CCRChangeTypeLiteral
    approved_by: str
    auto_approver: Optional[str] = None
    previous_value: Dict[str, Any] = Field(default_factory=dict)
    new_value: Dict[str, Any] = Field(default_factory=dict)
    quota_consumed: int = 0
    contract_revision_after: int
    revoked: bool = False
    revoked_by: Optional[str] = None
    revoked_at: Optional[str] = None
    created_at: str = ""


class SubstantiveFailureTracker:
    """In-memory / serializable 3-tuple failure counter per v2.4 §5.1.

    - Counts substantive failures by ``(scope_id, clause_id, fingerprint)``.
    - Excludes ``INFRA`` / ``NO_VERDICT`` / transport retries.
    - Degraded findings missing any of ``(check_id, failure_category, failing_symbol_or_path, defect_type)``
      NEVER enter auto-CCR fingerprint counts; they only increment the clause-level
      ``>= 3`` human-triage fallback counter.
    - Triggers CCR when a structured fingerprint hits ``threshold`` (default 2) OR
      the same ``artifact_tree_sha256`` repeats twice on the same clause.
    - Clears only on real ``PASS`` or substantive revision.
    """

    def __init__(self, state: Optional[Dict[str, Any]] = None) -> None:
        raw = state if isinstance(state, dict) else {}
        self.fp_counts: Dict[str, int] = {str(k): int(v) for k, v in (raw.get("fp_counts") or {}).items()}
        self.clause_total_counts: Dict[str, int] = {
            str(k): int(v) for k, v in (raw.get("clause_total_counts") or {}).items()
        }
        self.last_tree_by_clause: Dict[str, str] = {
            str(k): str(v) for k, v in (raw.get("last_tree_by_clause") or {}).items()
        }
        self.audit_degraded: List[Dict[str, Any]] = list(raw.get("audit_degraded") or [])

    def to_dict(self) -> Dict[str, Any]:
        return {
            "fp_counts": dict(self.fp_counts),
            "clause_total_counts": dict(self.clause_total_counts),
            "last_tree_by_clause": dict(self.last_tree_by_clause),
            "audit_degraded": list(self.audit_degraded[-100:]),
        }

    def record_failure(
        self,
        *,
        scope_id: str,
        clause_id: str,
        check_id: Optional[str],
        failure_category: Optional[str],
        failing_symbol_or_path: Optional[str],
        defect_type: Optional[str] = None,
        artifact_tree_sha256: Optional[str] = None,
        is_infra: bool = False,
        ccr_threshold: int = 2,
        human_fallback_threshold: int = 3,
    ) -> Dict[str, Any]:
        if is_infra:
            return {
                "counted": False,
                "reason": "infra_excluded",
                "trigger_ccr": False,
                "force_human_triage": False,
            }
        fp_info = compute_substantive_error_fingerprint(
            check_id=check_id,
            failure_category=failure_category,
            failing_symbol_or_path=failing_symbol_or_path,
            defect_type=defect_type,
        )
        clause_key = f"{scope_id}::{clause_id}"
        self.clause_total_counts[clause_key] = self.clause_total_counts.get(clause_key, 0) + 1
        clause_total = self.clause_total_counts[clause_key]

        stalled_tree = False
        if artifact_tree_sha256:
            prev_tree = self.last_tree_by_clause.get(clause_key)
            if prev_tree and prev_tree == artifact_tree_sha256:
                stalled_tree = True
            self.last_tree_by_clause[clause_key] = artifact_tree_sha256

        fp_count = 0
        trigger_ccr = False
        if fp_info["eligible_for_auto_ccr"] and fp_info["fingerprint"]:
            fp_key = f"{clause_key}::{fp_info['fingerprint']}"
            self.fp_counts[fp_key] = self.fp_counts.get(fp_key, 0) + 1
            fp_count = self.fp_counts[fp_key]
            trigger_ccr = (fp_count >= int(ccr_threshold)) or stalled_tree
        else:
            self.audit_degraded.append(
                {
                    "scope_id": scope_id,
                    "clause_id": clause_id,
                    "audit_fingerprint": fp_info["audit_fingerprint"],
                    "missing_or_invalid_fields": fp_info["missing_or_invalid_fields"],
                }
            )
            trigger_ccr = False

        force_human = clause_total >= int(human_fallback_threshold)
        return {
            "counted": True,
            "eligible_for_auto_ccr": fp_info["eligible_for_auto_ccr"],
            "fingerprint": fp_info["fingerprint"],
            "audit_fingerprint": fp_info["audit_fingerprint"],
            "fingerprint_count": fp_count,
            "clause_total_count": clause_total,
            "stalled_tree": stalled_tree,
            "trigger_ccr": trigger_ccr,
            "force_human_triage": force_human,
            "missing_or_invalid_fields": fp_info["missing_or_invalid_fields"],
        }

    def clear_clause(self, *, scope_id: str, clause_id: str) -> None:
        """Reset counters ONLY after real PASS or substantive contract/L1 revision."""
        clause_key = f"{scope_id}::{clause_id}"
        prefix = f"{clause_key}::"
        self.fp_counts = {k: v for k, v in self.fp_counts.items() if not k.startswith(prefix)}
        self.clause_total_counts.pop(clause_key, None)
        self.last_tree_by_clause.pop(clause_key, None)
