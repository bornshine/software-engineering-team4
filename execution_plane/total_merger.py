"""Total-task merger state machine (scheme §3.2/§5/§6/§8, implementer B).

The execution plane's single writer of the total-project baseline
(``<state_root>/total_integration/<project_id>/<spec_version>/repo``, branch
``main``; verify worktrees in the sibling ``verify_worktrees/``). Small task
packages that passed god's first-level acceptance are merged incrementally:
candidate worktree -> deterministic connectors -> L1/INTEG/build-smoke/
independent QA (``total_verify``) -> fast-forward, or bounced whole with
adjudication evidence (total head untouched). Completion is dual-channel
(expected-groups manifest fully MERGED, or god's ``declare_complete``), then
QA-FINAL runs here and the complete game goes to god's total acceptance
(``accept_total`` -> RELEASED + ``release/<spec_version>`` tag, or
``reject_total`` -> REWORK and revised packages re-merge as replacements).

Interface is the coordinator-frozen B/C surface (superset of
``se_contracts.integration.TotalMergerProtocol``); semantics follow that
protocol's docstrings plus the frozen conventions:

- ``submit_package`` persists the full payload (group_entry / artifacts /
  plan_groups / session / bundle JSON) so ``run_merge`` after a restart needs
  only ``(project_id, spec_version, group_id, package_sha256)``.
- Artifact-class failure is in-band (REJECTED / SUSPENDED_REQ_DEFECT receipt,
  ``failure.evidence`` carries check_id, failing paths and findings verbatim
  for rework adjudication); machine-class failure raises IntegrationError,
  requeues the package and bumps ``attempt``. Requirement defects suspend
  for god (lower-the-bar / abandon), never emit a CR.
- ``require_human_approval=True`` holds a verified candidate at
  promotion_pending until ``approve_merge``; default auto fast-forwards.
- Mock is a unit-test/debug double only. ``accept_total`` requires a
  real-API QA-FINAL report (passed, verification_mode="real",
  release_eligible=True) to reach RELEASED + tag; mock evidence parks at
  AWAITING_TOTAL_ACCEPTANCE and accept is refused with
  ERR_TOTAL_MOCK_NOT_RELEASABLE. A live pool whose total_qa slot is still
  mock is refused at merge/QA-FINAL time (ERR_TOTAL_QA_CONFIG_UNAVAILABLE)
  instead of silently falling back to mock evidence.
- Revision packages replace in a new commit (old exclusive files deleted,
  connectors regenerated, full verification); the old package becomes
  SUPERSEDED and merged downstream groups (depends_on closure) go DIRTY
  until ``run_merge`` re-verifies them against the new head (no re-landing
  commit, no duplicate merge).

WorkspaceManager adaptation: constructed once with
``workspace_root=<state_root>/total_integration`` / ``state_root=<state_root>``
so its contained-workspace checks accept total verify worktrees; git work
goes through ``GitSandbox`` bound to the repo path directly (see
``total_verify`` module docstring). Evidence-log writing is passed through
unchanged (C injects the redacting writer).
"""

from __future__ import annotations

from copy import deepcopy
from fnmatch import fnmatchcase
import json
import logging
import re
import sqlite3
import threading
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

import yaml

from se_contracts.entry_contract import (
    ENTRY_INITIAL_STATE,
    default_html_cases,
    derive_entry_initial_state,
    derive_entry_terminal_state,
    derive_html_entry_cases,
    map_phase_token_to_entry_state,
    normalize_entry_playback,
)
from se_contracts.seam_governance import (
    STATIC_PREVIEW_ID,
    STATIC_SEAM_CHECKPOINT_ID,
    ERR_SEAM_RECEIPTS_MISSING_OR_FAILED,
    ERR_SEAM_REWORK_LIMIT_REACHED,
    SeamReceiptStatus,
    compute_runner_env_digest,
)
from se_contracts.contracts_builder import build_asset_schemas_contract, build_state_events_contract
from se_contracts.git_sandbox import GitSandbox
from se_contracts.hashing import stable_json_sha256
from se_contracts.integration import (
    CHECK_VERSION,
    ERR_BASE_CHANGED,
    ERR_TOTAL_DIRTY_PACKAGES,
    ERR_TOTAL_MOCK_NOT_RELEASABLE,
    ERR_TOTAL_NOT_COMPLETE,
    ERR_TOTAL_PACKAGE_NOT_FOUND,
    ERR_TOTAL_QA_CONFIG_UNAVAILABLE,
    ERR_TOTAL_QA_FINAL_NOT_PASSED,
    ERR_TOTAL_STATE_CONFLICT,
    ERR_WORKTREE_CREATE,
    EVENT_QA_FINAL_COMPLETED,
    EVENT_SEAM_REWORK_LIMIT,
    EVENT_SEAM_VERIFY_FAILED,
    EVENT_SEAM_VERIFY_PASSED,
    EVENT_TOTAL_ACCEPTED,
    EVENT_TOTAL_COMPLETION_DECLARED,
    EVENT_TOTAL_MERGE_REJECTED,
    EVENT_TOTAL_MERGE_VERIFIED,
    EVENT_TOTAL_PACKAGE_MERGED,
    EVENT_TOTAL_PACKAGE_SUBMITTED,
    EVENT_TOTAL_PACKAGE_SUPERSEDED,
    EVENT_TOTAL_REJECTED,
    MACHINE_FAILURE_CODES,
    TOTAL_EVENT_SOURCE,
    TOTAL_MANIFEST_FILENAME,
    candidate_ref_for,
    CompletionMode,
    CompletionRecord,
    FinalDelivery,
    IntegrationError,
    IntegrationSnapshot,
    MergeReceipt,
    PackageCounts,
    PackageFailure,
    PackageReceiptIndexEntry,
    QaFinalReport,
    TotalIntegrationState,
    TotalPackageRef,
    TotalPackageStatus,
    release_tag_for,
    short_commit,
)
from se_contracts.integration_workspace import WorkspaceManager
from se_contracts.level1 import run_level1_checks
from se_contracts.level2_qa import run_level2_qa, run_visual_vlm_review
from se_contracts.schemas import (
    SAFE_IDENTIFIER_RE,
    ArtifactManifest,
    HandoffBundle,
    Level2Report,
    OrchestratorError,
    SessionState,
    StateEventsContract,
    TaskKind,
)
from se_contracts.seam_runner import (
    pack_tree_archive,
    run_seam_checkpoint,
    seam_runner_code_digest,
)

from .total_adapter import (
    build_merge_audit_receipt,
    is_delegated,
    validate_merge_audit_receipt,
)
from .total_store import TotalStore, utc_now_iso
from .total_verify import (
    GENERATED_PATHS,
    VerifyOutcome,
    _blob_digest,
    _git_bytes,
    _pack_context_safe,
    clean_head,
    ensure_bundle,
    ensure_session,
    ensure_task,
    head_tree,
    is_ancestor,
    is_mock_qa_config,
    main_head,
    publish_candidate,
    run_git,
    tree_files_of_commit,
    verify_package,
)
from .release_evidence import (
    build_candidate_receipt, build_withdrawal_receipt, create_verified_tag, optional_withdrawal_paths,
    previous_writers, verify_release_history, verify_scenario_binding,
    GODOT_ENTRY_ENGINE, HTML_ENTRY_ENGINES, RELEASE_ENTRY_ENGINES,
    run_release_entry, verify_entry_evidence,
)
from .release_contract import AUTO_RELEASE_CONTRACT_SOURCE, ReleaseContract
from .html_release_entry import run_html_entry
from se_contracts.release_plan import (
    approved_scenario_files, published_acceptance_evidence, require_frozen_context)
from se_contracts.write_scope import get_scenario_dir
from se_contracts.write_scope import is_path_allowed

__all__ = [
    "TotalMerger",
    "derive_auto_release_contract",
    "derive_godot_entry_cases",
    "synthesize_default_release_contract",
]

logger = logging.getLogger("execution_plane.total_merger")


from ._merger_helpers import (
    _BLOCKING_STATUSES,
    _EVIDENCE_DRIFT_ERRORS,
    _INTERFACE_PATH_MARKERS,
    _SHA_RE,
    _SYMBOL_RE,
    _TRANSPORT_MARKERS,
    _TRANSPORT_REASONS,
    QA_VERDICT_NO_VERDICT,
    QA_VERDICT_PASS,
    QA_VERDICT_REJECT,
    _backfill_exception_is_machine_failure,
    _backfill_outcome_is_machine_failure,
    _coerce_bundle,
    _coerce_session,
    _delegated_evidence_ref_drift_only,
    _validate_id,
    _validate_sha,
    early_cutoff_decision,
    interface_surface,
    is_qa_transport_error,
    qa_final_verdict,
    scenario_replay_outcomes,
)
from ._merger_git import _TotalMergerGitMixin
from ._merger_verify import _TotalMergerVerifyMixin
from ._merger_qa_final import _TotalMergerQaFinalMixin


def synthesize_default_release_contract(
    project_id: str,
    spec_version: str,
    published_plan: Optional[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Synthesize a draft release-contract dict from an authoritative L2 plan.

    Extracts ``required_groups``, ``optional_groups``, ``engine``,
    ``plan_sha256``, and (when frozen) ``scenario_files``/``scenario_sha256``.
    Callers must still attach verified release-entry cases (``html_cases`` /
    ``godot_cases``) before validating with ``ReleaseContract``; this helper
    does not bypass ``TotalMerger._release_contract``.
    """
    if not project_id or not spec_version or not isinstance(published_plan, dict):
        return None
    groups = published_plan.get("groups")
    if not isinstance(groups, dict) or not groups:
        return None
    plan_sha256 = str(published_plan.get("plan_sha256") or "").strip()
    acceptance = published_plan.get("acceptance")
    engine = (
        str(acceptance.get("engine") or "").strip().lower()
        if isinstance(acceptance, dict)
        else ""
    )
    if not plan_sha256 or not engine:
        return None
    required_groups = sorted(
        str(gid) for gid, entry in groups.items()
        if isinstance(entry, dict) and bool(entry.get("required"))
    )
    optional_groups = sorted(
        str(gid) for gid, entry in groups.items()
        if isinstance(entry, dict) and not bool(entry.get("required"))
    )
    if not required_groups:
        return None
    scenario_files: Dict[str, str] = {}
    try:
        frozen = approved_scenario_files(published_plan)
        if isinstance(frozen, dict):
            for rel, entry in frozen.items():
                if isinstance(entry, dict):
                    digest = entry.get("sha256")
                    if isinstance(digest, str) and digest:
                        scenario_files[str(rel)] = digest
                elif isinstance(entry, str) and entry:
                    scenario_files[str(rel)] = entry
    except Exception:
        scenario_files = {}
    return {
        "project_id": str(project_id),
        "spec_version": str(spec_version),
        "approval_id": f"auto-{project_id}-{spec_version}"[:128],
        "plan_sha256": plan_sha256,
        "scenario_files": scenario_files,
        "scenario_sha256": stable_json_sha256(scenario_files),
        "required_groups": required_groups,
        "optional_groups": optional_groups,
        "engine": engine,
    }


_AUTO_RELEASE_CONTRACT_SOURCE = AUTO_RELEASE_CONTRACT_SOURCE
#: 优先从这些 state_events 状态 ID 取可观测状态词表（se_state 优先于游戏阶段）。
_PHASE_STATE_ID_PRIORITY = (
    "se_state", "st_se_state", "game_state", "st_game_state",
    "game_phase", "st_game_phase", "st_phase",
    "game_status", "st_game_status", "st_status",
)
_WIN_STATE_RE = re.compile(
    r"^(?:WON|WIN|WINNER|VICTORY|SUCCESS(?:FUL)?|SUCCEEDED|CLEAR(?:ED)?|COMPLETE(?:D)?|FINISH(?:ED)?)(?:_|$)",
    re.IGNORECASE,
)
_LOSS_STATE_RE = re.compile(
    r"^(?:LOST|LOSE|LOSS|DEFEAT(?:ED)?|FAIL(?:ED|URE)?|GAME_?OVER|DEAD|DIE(?:D)?|KILL(?:ED)?)(?:_|$)",
    re.IGNORECASE,
)
_END_STATE_RE = re.compile(
    r"^(?:END(?:ED)?|OVER|TERMINAT(?:E|ED)|STOP(?:PED)?|CLOSED)(?:_|$)",
    re.IGNORECASE,
)
_SCENARIO_PHASE_KEY_RE = re.compile(r"(?:^|_)(?:PHASE|STATE|STATUS)$", re.IGNORECASE)


def _enum_state_tokens(value_type: Any) -> List[str]:
    """Parse ``enum(A|B|C)`` value_type into ordered tokens."""
    match = re.match(r"^\s*enum\s*\((.*)\)\s*$", str(value_type or ""), re.IGNORECASE | re.DOTALL)
    if not match:
        return []
    return [part.strip() for part in re.split(r"[|,]", match.group(1)) if part.strip()]


def _state_contract_payload(state_events: Any) -> Optional[Dict[str, Any]]:
    if state_events is None:
        return None
    if hasattr(state_events, "model_dump"):
        try:
            state_events = state_events.model_dump(mode="json")
        except Exception:
            return None
    return state_events if isinstance(state_events, dict) else None


def _phase_tokens_from_state_events(state_events: Any) -> List[str]:
    """Extract observable game phase/terminal tokens from state_events.json."""
    payload = _state_contract_payload(state_events)
    if not payload:
        return []
    states = payload.get("states")
    if not isinstance(states, list):
        return []
    ranked: List[Tuple[int, int, List[str]]] = []
    for index, state in enumerate(states):
        if not isinstance(state, dict):
            continue
        state_id = str(state.get("id") or "").strip()
        values = _enum_state_tokens(state.get("value_type"))
        if not state_id or not values:
            continue
        low_id = state_id.lower()
        if low_id in _PHASE_STATE_ID_PRIORITY:
            rank = _PHASE_STATE_ID_PRIORITY.index(low_id)
        elif any(marker in low_id for marker in ("phase", "state", "status")):
            rank = len(_PHASE_STATE_ID_PRIORITY)
        else:
            continue
        ranked.append((rank, index, values))
    tokens: List[str] = []
    for _rank, _index, values in sorted(ranked, key=lambda item: (item[0], item[1])):
        tokens.extend(values)
    return tokens


def _scenario_entry_plans(files: Any) -> Tuple[List[str], List[Dict[str, Any]]]:
    """Parse approved frozen scenario YAML for phase tokens and simple entry plans."""
    tokens: List[str] = []
    plans: List[Dict[str, Any]] = []
    if not isinstance(files, dict):
        return tokens, plans
    for rel in sorted(files):
        entry = files.get(rel)
        content = entry.get("content") if isinstance(entry, dict) else None
        if not isinstance(content, str):
            continue
        try:
            doc = yaml.safe_load(content)
        except Exception:
            continue
        if not isinstance(doc, dict):
            continue
        scenarios = doc.get("scenarios")
        if not isinstance(scenarios, list):
            continue
        for scenario in scenarios:
            if not isinstance(scenario, dict):
                continue
            initial_state = scenario.get("initial_state")
            initial_phase: Optional[str] = None
            initial_pure_phase = False
            if isinstance(initial_state, dict):
                phase_items = [
                    (str(k), str(v).strip())
                    for k, v in initial_state.items()
                    if isinstance(v, str) and v.strip()
                    and (str(k).lower() in _PHASE_STATE_ID_PRIORITY
                         or _SCENARIO_PHASE_KEY_RE.search(str(k).upper()))
                ]
                if phase_items:
                    initial_phase = phase_items[0][1]
                initial_pure_phase = len(initial_state) == 1 and len(phase_items) == 1
            final_phase: Optional[str] = None
            state_dicts: List[Any] = [initial_state]
            final_expect = scenario.get("expect")
            if isinstance(final_expect, dict):
                final_state = final_expect.get("final_state")
                state_dicts.append(final_state)
                if isinstance(final_state, dict):
                    for key, value in final_state.items():
                        if (isinstance(value, str) and value.strip()
                                and (str(key).lower() in _PHASE_STATE_ID_PRIORITY
                                     or _SCENARIO_PHASE_KEY_RE.search(str(key).upper()))):
                            final_phase = value.strip()
                            break
            actions: List[Tuple[str, str]] = []
            complex_actions = False
            for step in scenario.get("steps") or []:
                if not isinstance(step, dict):
                    continue
                step_expect = step.get("expect")
                if isinstance(step_expect, dict):
                    state_dicts.append(step_expect.get("final_state"))
                for action in step.get("actions") or []:
                    if not isinstance(action, dict):
                        complex_actions = True
                        continue
                    if action.get("inject_event") or not action.get("input"):
                        complex_actions = True
                        continue
                    actions.append((str(action.get("input")).strip(),
                                    str(action.get("mode") or "").strip()))
            for state_dict in state_dicts:
                if not isinstance(state_dict, dict):
                    continue
                for key, value in state_dict.items():
                    if not isinstance(value, str) or not value.strip():
                        continue
                    key_text = str(key).strip()
                    if key_text.lower() in _PHASE_STATE_ID_PRIORITY or _SCENARIO_PHASE_KEY_RE.search(key_text.upper()):
                        tokens.append(value.strip())
            if initial_phase and final_phase:
                plans.append({
                    "initial": initial_phase,
                    "final": final_phase,
                    "initial_pure_phase": initial_pure_phase,
                    "actions": actions,
                    "complex_actions": complex_actions,
                })
    return tokens, plans


def _scenario_entry_playbacks(files: Any) -> List[Dict[str, Any]]:
    """Extract G2-approved scenario bundle top-level ``entry_playback`` timing declarations."""
    playbacks: List[Dict[str, Any]] = []
    if not isinstance(files, dict):
        return playbacks
    for rel in sorted(files):
        entry = files.get(rel)
        content = entry.get("content") if isinstance(entry, dict) else None
        if not isinstance(content, str):
            continue
        try:
            doc = yaml.safe_load(content)
        except Exception:
            continue
        if not isinstance(doc, dict) or doc.get("entry_playback") is None:
            continue
        # Validate eagerly so invalid approved timing fails contract derivation closed.
        normalize_entry_playback(doc.get("entry_playback"))
        playbacks.append(doc["entry_playback"])
    return playbacks


def _unique_tokens(tokens: Sequence[str]) -> List[str]:
    seen: Set[str] = set()
    out: List[str] = []
    for token in tokens:
        text = str(token or "").strip()
        if not text:
            continue
        folded = text.casefold()
        if folded in seen:
            continue
        seen.add(folded)
        out.append(text)
    return out


def _is_terminal_state_token(token: str) -> bool:
    text = str(token or "").strip()
    return bool(_WIN_STATE_RE.match(text) or _LOSS_STATE_RE.match(text) or _END_STATE_RE.match(text))


def _godot_state_value(token: str) -> Optional[str]:
    """Map a state_events/scenario phase token to the observable se_state value.

    Standard entry-contract values are matched case-insensitively (so a state
    contract that actually declares PLAYING/WON/... yields ``playing``/``won``);
    other projects keep their own declared names, lower-cased, instead of
    having standard literals forced onto a game that does not use them.
    """
    text = str(token or "").strip()
    if not text:
        return None
    return text.lower()[:128]


def derive_godot_entry_cases(
    published_plan: Optional[Dict[str, Any]],
    frozen_scenarios: Optional[Dict[str, Any]],
    *,
    state_events: Any = None,
) -> Optional[List[Dict[str, Any]]]:
    """Derive a generic Godot release-entry case from project state contract + scenarios.

    No game-specific state literal is hard-coded: the before/after states come
    from the project's ``contracts/state_events.json`` phase enum and approved
    scenario states.  ``se_drive("finish")`` is the real-entry/v1 completion
    alias (mandatory for Godot INTEG products) that drives a real transition
    sequence to the project's terminal state.  Projects without any derivable
    terminal state remain fail-closed (``None`` -> explicit contract required).
    """
    scenario_tokens, scenario_plans = _scenario_entry_plans(frozen_scenarios)
    tokens = _unique_tokens(
        _phase_tokens_from_state_events(state_events) + scenario_tokens
    )
    if not tokens:
        return None
    initial_token: Optional[str] = None
    for token in tokens:
        if token.strip().lower() == ENTRY_INITIAL_STATE:
            initial_token = token
            break
    if initial_token is None:
        for token in tokens:
            if not _is_terminal_state_token(token):
                initial_token = token
                break
    if initial_token is None:
        return None
    terminal_token: Optional[str] = None
    outcome: Optional[str] = None
    for pattern, candidate_outcome in (
        (_WIN_STATE_RE, "win"),
        (_LOSS_STATE_RE, "loss"),
        (_END_STATE_RE, "win"),
    ):
        for token in tokens:
            if pattern.match(token.strip()):
                terminal_token = token
                outcome = candidate_outcome
                break
        if terminal_token is not None:
            break
    if terminal_token is None or outcome is None:
        return None
    before = _godot_state_value(initial_token)
    after = _godot_state_value(terminal_token)
    if not before or not after or before == after:
        return None
    # Prefer a real scenario action only when that scenario starts from a
    # pure phase initial state and reaches the derived terminal phase in one
    # simple input action; otherwise use the real-entry/v1 ``finish`` alias
    # (mandatory for Godot INTEG products, which drives the real transition
    # sequence internally).
    action = "finish"
    for plan_item in scenario_plans:
        if (
            plan_item.get("initial", "").casefold() != initial_token.casefold()
            or plan_item.get("final", "").casefold() != terminal_token.casefold()
            or not plan_item.get("initial_pure_phase")
            or plan_item.get("complex_actions")
        ):
            continue
        actions = plan_item.get("actions") or []
        if len(actions) != 1:
            continue
        input_id, mode = actions[0]
        candidate = f"{input_id}:{mode}" if mode else input_id
        if input_id and 1 <= len(candidate) <= 128:
            action = candidate
            break
    return [{
        "id": "auto-derived-outcome",
        "steps": [{
            "id": "auto-drive-finish",
            "action": action,
            "before": before,
            "after": after,
            "outcome": outcome,
        }],
    }]


def derive_auto_release_contract(
    project_id: str,
    spec_version: str,
    plan: Optional[Dict[str, Any]],
    *,
    state_events: Any = None,
    system_declarations: Any = None,
) -> Optional[ReleaseContract]:
    """Deterministically derive a ReleaseContract from an approved frozen plan.

    Only an authoritative, non-revoked ``published_plan`` with human-approved
    G2 frozen scenarios is eligible.  Explicit startup ``total_release_contracts``
    remain the highest-priority authority and are validated separately; this
    helper never reads HTTP request bodies or file contents outside the plan's
    approved scenario manifest and the project state event contract.
    """
    if not project_id or not spec_version or not isinstance(plan, dict):
        return None
    if plan.get("revoked"):
        return None
    published = plan.get("published_plan")
    if not isinstance(published, dict):
        return None
    frozen = approved_scenario_files(published)
    if frozen is None:
        return None
    base = synthesize_default_release_contract(project_id, spec_version, published)
    if not isinstance(base, dict):
        return None
    plan_sha256 = str(published.get("plan_sha256") or "").strip()
    if not plan_sha256:
        return None
    if plan.get("graph_sha256") and plan.get("graph_sha256") != plan_sha256:
        return None
    plan_groups = plan.get("groups")
    expected_group_set = set(base.get("required_groups") or []) | set(base.get("optional_groups") or [])
    if isinstance(plan_groups, dict) and plan_groups and set(plan_groups) != expected_group_set:
        return None
    scenario_files: Dict[str, str] = {}
    for rel, entry in frozen.items():
        if isinstance(entry, dict) and isinstance(entry.get("sha256"), str):
            scenario_files[str(rel)] = entry["sha256"]
        elif isinstance(entry, str):
            scenario_files[str(rel)] = entry
        else:
            return None
    base["scenario_files"] = scenario_files
    base["scenario_sha256"] = stable_json_sha256(scenario_files)
    base["approval_id"] = f"auto-g2-{plan_sha256[:12]}"[:128]
    base["contract_source"] = _AUTO_RELEASE_CONTRACT_SOURCE
    engine = str(base.get("engine") or "").strip().lower()
    if engine == GODOT_ENTRY_ENGINE:
        cases = derive_godot_entry_cases(published, frozen, state_events=state_events)
        if not cases:
            return None
        base["html_cases"] = []
        base["godot_cases"] = cases
    elif engine in HTML_ENTRY_ENGINES:
        _scenario_tokens, scenario_plans = _scenario_entry_plans(frozen)
        initial_entry = derive_entry_initial_state(
            state_events=state_events,
            system_declarations=system_declarations,
            initial_state_dicts=None,
        )
        terminal_entry = derive_entry_terminal_state(state_events=state_events)
        if state_events is None and not system_declarations:
            for plan_item in scenario_plans:
                mapped_initial = map_phase_token_to_entry_state(plan_item.get("initial"))
                if mapped_initial:
                    initial_entry = mapped_initial
                    break
        if terminal_entry is None:
            mapped_finals = [
                map_phase_token_to_entry_state(plan_item.get("final"))
                for plan_item in scenario_plans
            ]
            for wanted in ("won", "lost"):
                if wanted in mapped_finals:
                    terminal_entry = wanted
                    break
        intermediate_entry = None
        for plan_item in scenario_plans:
            init_entry = map_phase_token_to_entry_state(plan_item.get("initial"))
            final_entry = map_phase_token_to_entry_state(plan_item.get("final"))
            if (
                init_entry == initial_entry
                and final_entry
                and final_entry not in (initial_entry, terminal_entry)
            ):
                intermediate_entry = final_entry
                break
        try:
            base["html_cases"] = derive_html_entry_cases(
                state_events=state_events,
                system_declarations=system_declarations,
                initial_state=initial_entry,
                terminal_state=terminal_entry,
                intermediate_state=intermediate_entry,
                scenario_playbacks=_scenario_entry_playbacks(frozen),
            )
        except ValueError as exc:
            logger.warning(
                "auto release-contract html_cases derivation rejected invalid entry playback "
                "[project=%s spec=%s]: %s",
                project_id,
                spec_version,
                exc,
            )
            return None
        base["godot_cases"] = []
    else:
        return None
    try:
        contract = ReleaseContract.model_validate(base)
    except ValueError:
        return None
    if contract.plan_sha256 != plan_sha256:
        return None
    if plan.get("graph_sha256") and plan.get("graph_sha256") != contract.plan_sha256:
        return None
    if isinstance(plan_groups, dict) and plan_groups and set(plan_groups) != set(
        contract.required_groups + contract.optional_groups
    ):
        return None
    return contract


_L2_FINDINGS_MAX = 25
_L2_NOTES_MAX = 10
_L2_NOTE_CHARS = 300
_L2_SUMMARY_CHARS = 600
_ENTRY_FILE_RE = re.compile(
    r"^(?:game/)?(?:src/main\.[^/]+|scenes/main\.[^/]+|project\.godot)$"
)


def _projection_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (dict, list)):
        try:
            return json.dumps(value, ensure_ascii=False)
        except Exception:
            return str(value)
    return str(value)


def _projection_norm_rel(value: Any) -> str:
    text = _projection_text(value).strip().replace("\\", "/")
    had_res = text.lower().startswith("res://")
    if had_res:
        text = text[6:]
    while text.startswith("./"):
        text = text[2:]
    text = text.lstrip("/")
    # Strip GDScript/JS symbol and line suffixes: `path.gd::_render_hud`,
    # `path.gd:12`, `path.gd:12:4`.
    if "::" in text:
        text = text.split("::", 1)[0]
    text = re.sub(r":\d+(?::\d+)?$", "", text)
    text = text.strip()
    if had_res and text and not text.startswith("game/"):
        text = "game/" + text
    return text


def _projection_notes(value: Any) -> List[str]:
    items: List[str] = []
    if isinstance(value, (list, tuple)):
        for entry in value:
            text = _projection_text(entry).strip()
            if text:
                items.append(text)
    elif isinstance(value, str):
        text = value.strip()
        if text:
            lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            if len(lines) > 1:
                items = lines
            else:
                items = [
                    part.strip()
                    for part in re.split(r"\s+(?=\d+[\)\.、]\s*)", text)
                    if part.strip()
                ]
    elif value is not None:
        text = _projection_text(value).strip()
        if text:
            items = [text]
    return [item[:_L2_NOTE_CHARS] for item in items[:_L2_NOTES_MAX]]


def _projection_clip(value: Any, limit: int) -> str:
    return _projection_text(value).strip()[:limit]


def _projection_package_paths(source: Any) -> List[str]:
    paths: List[str] = []
    if not isinstance(source, dict):
        return paths
    for key in ("tree_files", "files"):
        value = source.get(key)
        if isinstance(value, dict):
            paths.extend(str(k) for k in value if str(k).strip())
        elif isinstance(value, list):
            for entry in value:
                if isinstance(entry, str) and entry.strip():
                    paths.append(entry)
                elif isinstance(entry, dict):
                    path = entry.get("path") or entry.get("file")
                    if isinstance(path, str) and path.strip():
                        paths.append(path)
    return paths


def _projection_package_scopes(source: Any) -> List[str]:
    if not isinstance(source, dict):
        return []
    raw = source.get("write_scope") or source.get("writable_paths")
    if isinstance(raw, str):
        return [raw] if raw.strip() else []
    if isinstance(raw, dict):
        return [str(k) for k in raw if str(k).strip()]
    if isinstance(raw, (list, tuple)):
        return [str(x) for x in raw if isinstance(x, str) and x.strip()]
    return []


def _projection_db_path(merger: Any) -> Optional[Path]:
    store = getattr(merger, "store", None)
    db_path = getattr(store, "db_path", None)
    if db_path is None:
        return None
    try:
        path = Path(db_path)
    except Exception:
        return None
    return path if path.is_file() else None


def _projection_ro_packages(db_path: Path, project_id: str, spec_version: str) -> List[Dict[str, Any]]:
    if not db_path.is_file():
        return []
    try:
        conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT * FROM total_packages WHERE project_id=? AND spec_version=?"
                " ORDER BY submitted_at, rowid",
                (project_id, spec_version),
            ).fetchall()
        finally:
            conn.close()
    except Exception:
        return []
    packages: List[Dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        for column in ("receipt", "failure", "payload"):
            value = item.get(column)
            if isinstance(value, str):
                try:
                    item[column] = json.loads(value)
                except Exception:
                    item[column] = {}
        packages.append(item)
    return packages


def _projection_ro_plan(db_path: Path, project_id: str, spec_version: str) -> Dict[str, Any]:
    if not db_path.is_file():
        return {}
    try:
        conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        try:
            row = conn.execute(
                "SELECT state FROM execution_plans WHERE project_id=? AND spec_version=?"
                " ORDER BY rowid DESC LIMIT 1",
                (project_id, spec_version),
            ).fetchone()
        finally:
            conn.close()
    except Exception:
        return {}
    if not row:
        return {}
    raw = row[0]
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            return {}
    return raw if isinstance(raw, dict) else {}


def _build_projection_context(
    merger: Any,
    row: Dict[str, Any],
    project_id: str,
    spec_version: str,
) -> Dict[str, Any]:
    """Collect plan scopes and merged-package file ownership without writes."""
    plan: Dict[str, Any] = {}
    try:
        plan = merger._current_plan(project_id, spec_version) or {}
    except Exception:
        plan = {}
    if not isinstance(plan, dict):
        plan = {}
    pub = plan.get("published_plan") if isinstance(plan.get("published_plan"), dict) else None
    db_path = _projection_db_path(merger)
    if (not isinstance(pub, dict) or not isinstance(pub.get("groups"), dict) or not pub.get("groups")) and db_path:
        state = _projection_ro_plan(db_path, project_id, spec_version)
        if isinstance(state.get("published_plan"), dict):
            pub = state["published_plan"]
        if not plan:
            plan = state
    plan_groups: Dict[str, Any] = {}
    if isinstance(pub, dict) and isinstance(pub.get("groups"), dict):
        plan_groups = pub["groups"]
    elif isinstance(plan.get("groups"), dict):
        plan_groups = plan["groups"]

    packages: List[Dict[str, Any]] = []
    store = getattr(merger, "store", None)
    if store is not None and hasattr(store, "list_packages"):
        try:
            listed = store.list_packages(project_id, spec_version)
            if isinstance(listed, list):
                packages = [p for p in listed if isinstance(p, dict)]
        except Exception:
            packages = []
    if not packages and db_path:
        packages = _projection_ro_packages(db_path, project_id, spec_version)

    known_order: List[str] = []
    seen_groups: Set[str] = set()

    def add_group(gid: Any) -> None:
        value = str(gid or "").strip()
        if value and value not in seen_groups:
            seen_groups.add(value)
            known_order.append(value)

    for gid in plan_groups:
        add_group(gid)
    for pkg in packages:
        add_group(pkg.get("group_id"))
    expected = row.get("expected_groups")
    if isinstance(expected, str):
        try:
            expected = json.loads(expected)
        except Exception:
            expected = []
    if isinstance(expected, list):
        for gid in expected:
            add_group(gid)

    scope_entries: List[Tuple[str, str]] = []
    seen_scopes: Set[Tuple[str, str]] = set()
    group_kind: Dict[str, str] = {}
    task_to_groups: Dict[str, Set[str]] = {}
    task_ci_to_groups: Dict[str, Set[str]] = {}
    gdd_to_groups: Dict[str, Set[str]] = {}
    gdd_ci_to_groups: Dict[str, Set[str]] = {}

    def add_scope(raw_scope: Any, gid: str) -> None:
        norm = _projection_norm_rel(raw_scope)
        if not norm or not gid:
            return
        key = (norm, gid)
        if key not in seen_scopes:
            seen_scopes.add(key)
            scope_entries.append(key)

    def add_task_alias(alias: Any, gid: str) -> None:
        text = str(alias or "").strip()
        if not text or not gid:
            return
        task_to_groups.setdefault(text, set()).add(gid)
        task_ci_to_groups.setdefault(text.casefold(), set()).add(gid)

    def add_gdd_alias(alias: Any, gid: str) -> None:
        text = str(alias or "").strip()
        if not text or not gid:
            return
        gdd_to_groups.setdefault(text, set()).add(gid)
        gdd_ci_to_groups.setdefault(text.casefold(), set()).add(gid)

    def consume_group_meta(entry: Any, fallback_gid: str = "") -> None:
        if not isinstance(entry, dict):
            return
        gid = str(entry.get("group_id") or fallback_gid or "").strip()
        if not gid:
            return
        add_group(gid)
        kind = str(entry.get("group_kind") or "").strip().lower()
        if kind:
            group_kind[gid] = kind
        add_gdd_alias(entry.get("gdd_ref"), gid)
        for tid in entry.get("task_ids") or []:
            add_task_alias(tid, gid)
        policies = entry.get("item_policies") if isinstance(entry.get("item_policies"), dict) else {}
        for tid, policy in policies.items():
            if not isinstance(policy, dict):
                continue
            add_task_alias(policy.get("task_id") or tid, gid)
            scopes = policy.get("write_scope") or policy.get("writable_paths") or []
            if isinstance(scopes, str):
                scopes = [scopes]
            for sc in scopes if isinstance(scopes, list) else []:
                add_scope(sc, gid)
        tasks_obj = entry.get("tasks")
        if isinstance(tasks_obj, dict):
            for tid, task in tasks_obj.items():
                if not isinstance(task, dict):
                    continue
                add_task_alias(task.get("task_id") or tid, gid)
                add_task_alias(task.get("req_id"), gid)
                scopes = task.get("write_scope") or task.get("writable_paths") or []
                if isinstance(scopes, str):
                    scopes = [scopes]
                for sc in scopes if isinstance(scopes, list) else []:
                    add_scope(sc, gid)

    for key, entry in plan_groups.items():
        consume_group_meta(entry, fallback_gid=str(key))

    merged_indices = [
        idx for idx, pkg in enumerate(packages)
        if str(pkg.get("status") or "").strip().upper() == "MERGED"
    ]
    owner_indices = set(merged_indices) if merged_indices else set(range(len(packages)))
    package_file_owners: Dict[str, List[Tuple[int, str]]] = {}

    for idx, pkg in enumerate(packages):
        gid = str(pkg.get("group_id") or "").strip()
        if not gid:
            continue
        add_group(gid)
        receipt = pkg.get("receipt") if isinstance(pkg.get("receipt"), dict) else {}
        payload = pkg.get("payload") if isinstance(pkg.get("payload"), dict) else {}
        group_entry = payload.get("group_entry") if isinstance(payload.get("group_entry"), dict) else {}
        consume_group_meta(group_entry, fallback_gid=gid)
        session = payload.get("session") if isinstance(payload.get("session"), dict) else {}
        session_tasks = session.get("tasks") if isinstance(session.get("tasks"), dict) else {}
        declared_tids = set()
        for tid in (group_entry.get("task_ids") or []):
            declared_tids.add(str(tid))
        if isinstance(group_entry.get("item_policies"), dict):
            declared_tids.update(str(k) for k in group_entry["item_policies"].keys())
        for tid in declared_tids:
            add_task_alias(tid, gid)
            task = session_tasks.get(tid)
            if isinstance(task, dict):
                add_task_alias(task.get("task_id") or tid, gid)
                add_task_alias(task.get("req_id"), gid)
                add_gdd_alias(task.get("gdd_ref") or task.get("gdd_id"), gid)
        for raw in (*_projection_package_scopes(pkg), *_projection_package_scopes(receipt)):
            add_scope(raw, gid)
        if idx in owner_indices:
            paths = [
                *_projection_package_paths(receipt),
                *_projection_package_paths(pkg),
            ]
            artifacts = payload.get("artifacts") if isinstance(payload.get("artifacts"), dict) else {}
            for artifact in artifacts.values():
                if isinstance(artifact, dict):
                    paths.extend(_projection_package_paths({"files": artifact.get("files")}))
            for raw in paths:
                norm = _projection_norm_rel(raw)
                if norm:
                    package_file_owners.setdefault(norm, []).append((idx, gid))

    order_index = {gid: idx for idx, gid in enumerate(known_order)}
    valid_groups = set(known_order)

    def is_skeleton_group(gid: str) -> bool:
        kind = str(group_kind.get(gid) or "").strip().lower()
        return kind in {"bootstrap", "tech", "scaffold", "foundation"}

    def sort_groups(values: Any) -> List[str]:
        out: List[str] = []
        for gid in values or []:
            value = str(gid or "").strip()
            if value in valid_groups and value not in out:
                out.append(value)
        out.sort(key=lambda g: (order_index.get(g, 10 ** 9), g))
        return out

    def rank_groups(values: Any) -> List[str]:
        """Stable ranking: non-skeleton implementation owners first."""
        out = sort_groups(values)
        out.sort(key=lambda g: (
            1 if is_skeleton_group(g) else 0,
            order_index.get(g, 10 ** 9),
            g,
        ))
        return out

    return {
        "known_order": known_order,
        "order_index": order_index,
        "valid_groups": valid_groups,
        "scope_entries": scope_entries,
        "group_kind": group_kind,
        "task_to_groups": task_to_groups,
        "task_ci_to_groups": task_ci_to_groups,
        "gdd_to_groups": gdd_to_groups,
        "gdd_ci_to_groups": gdd_ci_to_groups,
        "package_file_owners": package_file_owners,
        "sort_groups": sort_groups,
        "rank_groups": rank_groups,
        "is_skeleton_group": is_skeleton_group,
    }


def _projection_group_owns_path(gid: str, path: str, ctx: Dict[str, Any]) -> bool:
    """True when ``gid`` has the normalized ``path`` inside its write domain."""
    if not gid or not path:
        return False
    for scope, owner in ctx["scope_entries"]:
        if owner != gid:
            continue
        if "*" in scope or "?" in scope:
            if fnmatchcase(path, scope):
                return True
            continue
        if path == scope:
            return True
        base = scope.rstrip("/")
        if base and path.startswith(base + "/"):
            return True
    for _idx, owner in ctx["package_file_owners"].get(path) or []:
        if owner == gid:
            return True
    return False


def _match_projection_path_groups(path: str, ctx: Dict[str, Any]) -> List[str]:
    if not path:
        return []
    scope_entries = ctx["scope_entries"]
    rank_groups = ctx["rank_groups"]
    is_skeleton_group = ctx["is_skeleton_group"]
    exact_groups: Set[str] = set()
    best_exact = -1
    prefix_groups: Set[str] = set()
    best_prefix = -1
    for scope, gid in scope_entries:
        if "*" in scope or "?" in scope:
            if fnmatchcase(path, scope):
                score = 95
                if score > best_exact:
                    best_exact, exact_groups = score, {gid}
                elif score == best_exact:
                    exact_groups.add(gid)
            continue
        if path == scope:
            score = 100
            if score > best_exact:
                best_exact, exact_groups = score, {gid}
            elif score == best_exact:
                exact_groups.add(gid)
            continue
        base = scope.rstrip("/")
        if base and path.startswith(base + "/"):
            score = 50 + len(scope)
            if score > best_prefix:
                best_prefix, prefix_groups = score, {gid}
            elif score == best_prefix:
                prefix_groups.add(gid)
    candidates: Set[str] = set(exact_groups) if exact_groups else set()
    owners = ctx["package_file_owners"].get(path) or []
    latest_by_group: Dict[str, int] = {}
    for idx, gid in owners:
        if gid not in latest_by_group or idx > latest_by_group[gid]:
            latest_by_group[gid] = idx
    if owners:
        max_idx = max(idx for idx, _gid in owners)
        candidates.update(gid for idx, gid in owners if idx == max_idx)
    if not candidates and prefix_groups:
        candidates.update(prefix_groups)
    # Generic integration entry fallback (never hardcodes a project/group name).
    if not candidates and _ENTRY_FILE_RE.match(path):
        integration = [
            gid for gid in ctx["known_order"]
            if ctx["group_kind"].get(gid) == "integration"
        ]
        if integration:
            candidates.update(integration)
    if not candidates:
        return []
    return sorted(
        (gid for gid in candidates if gid in ctx["valid_groups"]),
        key=lambda gid: (
            1 if is_skeleton_group(gid) else 0,
            -(latest_by_group.get(gid, -1)),
            ctx["order_index"].get(gid, 10 ** 9),
            gid,
        ),
    )


def _match_projection_suspect_groups(suspect: Any, ctx: Dict[str, Any]) -> List[str]:
    text = str(suspect or "").strip()
    if not text:
        return []
    sort_groups = ctx["sort_groups"]
    if text in ctx["valid_groups"]:
        return [text]
    for mapping, ci_mapping in (
        (ctx["task_to_groups"], ctx["task_ci_to_groups"]),
        (ctx["gdd_to_groups"], ctx["gdd_ci_to_groups"]),
    ):
        if text in mapping:
            groups = sort_groups(mapping[text])
            if groups:
                return groups
        groups = sort_groups(ci_mapping.get(text.casefold(), set()))
        if groups:
            return groups
    return []


def _normalize_projection_l2_findings(
    raw_report: Dict[str, Any],
    raw_l2: Dict[str, Any],
    qa_summary: Dict[str, Any],
    ctx: Dict[str, Any],
) -> Tuple[List[Dict[str, Any]], List[str]]:
    raw_findings: Any = None
    for candidate in (
        raw_l2.get("findings"),
        raw_report.get("l2_findings"),
        qa_summary.get("l2_findings"),
    ):
        if isinstance(candidate, list):
            raw_findings = candidate
            break
    if not isinstance(raw_findings, list):
        return [], []
    rank_groups = ctx["rank_groups"]
    findings: List[Dict[str, Any]] = []
    suggested: Set[str] = set()
    for entry in raw_findings:
        if len(findings) >= _L2_FINDINGS_MAX:
            break
        if not isinstance(entry, dict):
            continue
        if str(entry.get("result") or "").strip().upper() in {"PASS", "PASSED", "OK"}:
            continue
        path = _projection_norm_rel(
            entry.get("path")
            or entry.get("failing_symbol_or_path")
            or entry.get("file")
            or entry.get("symbol")
        )
        suspect = str(
            entry.get("suspect_upstream_task_id")
            or entry.get("upstream_task_id")
            or entry.get("task_id")
            or ""
        ).strip()
        suspect_groups = (
            _match_projection_suspect_groups(suspect, ctx) if suspect else []
        )
        path_groups = _match_projection_path_groups(path, ctx)
        matched: List[str] = []
        if suspect_groups:
            if not path:
                # No path evidence: trust the explicit suspect task mapping.
                matched = list(suspect_groups)
            else:
                owning = [
                    gid for gid in suspect_groups
                    if _projection_group_owns_path(gid, path, ctx)
                ]
                if owning:
                    # Priority 1: suspect task + its own write domain.
                    matched = owning
                elif path_groups:
                    # Suspect has no write authority over this path: follow the
                    # path to the group that really owns it.
                    matched = list(path_groups)
                else:
                    # Unknown/unmapped path with a valid suspect mapping.
                    matched = list(suspect_groups)
        else:
            matched = list(path_groups)
        if not matched:
            existing_gid = str(entry.get("group_id") or "").strip()
            if existing_gid in ctx["valid_groups"]:
                matched = [existing_gid]
        matched = rank_groups(matched)
        group_id = matched[0] if matched else ""
        suggested.update(matched)
        detail_raw = (
            entry.get("detail")
            if entry.get("detail") not in (None, "")
            else (
                entry.get("evidence")
                if entry.get("evidence") not in (None, "")
                else (entry.get("reason") or entry.get("message") or entry.get("summary") or "")
            )
        )
        evidence_raw = entry.get("evidence") if "evidence" in entry else detail_raw
        suggested_fix = (
            entry.get("suggested_fix")
            or entry.get("fix_hint")
            or entry.get("suggestion")
            or entry.get("recommended_fix")
            or ""
        )
        findings.append({
            "ac_id": str(entry.get("ac_id") or entry.get("acceptance_id") or entry.get("ac") or ""),
            "category": str(
                entry.get("category")
                or entry.get("failure_category")
                or entry.get("defect_type")
                or entry.get("type")
                or ""
            ),
            "severity": str(
                entry.get("severity")
                or entry.get("defect_type")
                or entry.get("level")
                or ""
            ),
            "path": path,
            "detail": _projection_text(detail_raw),
            "evidence": evidence_raw if evidence_raw is not None else "",
            "suggested_fix": _projection_text(suggested_fix),
            "suspect_upstream_task_id": suspect,
            "group_id": group_id,
        })
    return findings, rank_groups(suggested)


class TotalMerger(_TotalMergerGitMixin, _TotalMergerVerifyMixin, _TotalMergerQaFinalMixin):
    """Single-writer total-project merger; see module docstring."""

    def __init__(
        self,
        state_root,
        *,
        db_path=None,
        require_human_approval: bool = False,
        qa_config: Optional[Dict[str, Any]] = None,
        qa_config_provider: Optional[Callable[[], Optional[Dict[str, Any]]]] = None,
        evidence_log_writer: Optional[Callable[[str, str, str], str]] = None,
        blob_store=None,
        event_sink: Optional[Callable[[str, str, str, Dict[str, Any]], None]] = None,
        deliverable_auditor: Optional[Callable[[SessionState, Path], Dict[str, Any]]] = None,
        release_contracts=None,
        release_plan_provider=None,
        require_published_plan=False,
        check_config_provider=None,
        machine_failure_retries=1,
        max_seam_rework_attempts=2,
        seam_env_provider=None,
        seam_build_smoke_runner=None,
        visual_polish_runner: Optional[Callable[..., Dict[str, Any]]] = None,
    ) -> None:
        self.state_root = Path(state_root).resolve()
        self.state_root.mkdir(parents=True, exist_ok=True)
        self.total_root = self.state_root / "total_integration"
        self.total_root.mkdir(parents=True, exist_ok=True)
        self.store = TotalStore(Path(db_path) if db_path else self.state_root / "execution.sqlite3")
        self.require_human_approval = bool(require_human_approval)
        self.qa_config = qa_config
        self.qa_config_provider = qa_config_provider
        self.blob_store = blob_store
        self.event_sink = event_sink
        self.deliverable_auditor = deliverable_auditor
        self.release_contracts = deepcopy(release_contracts if release_contracts is not None else [])
        self.release_plan_provider = release_plan_provider
        self.require_published_plan = require_published_plan
        self.check_config_provider = check_config_provider
        # 机器失败（L2 QA 模型失败/工作树等）有界自动重触发次数：包回
        # QUEUED 后无人再调 run_merge 是 HTML 真跑的死等点，故在同一次
        # run_merge 内重试；默认 1 次额外尝试，耗尽仍抛机器失败、包保持
        # QUEUED 可由运营再次 receive 重触发。设 0 关闭。
        self.machine_failure_retries = max(0, int(machine_failure_retries))
        self.max_seam_rework_attempts = max(1, int(max_seam_rework_attempts))
        self.seam_env_provider = seam_env_provider
        self.seam_build_smoke_runner = seam_build_smoke_runner
        # Phase 3A: optional controlled VISUAL-POLISH stage runner. Default None keeps
        # every existing TotalMerger/QA-FINAL test and production path unchanged.
        self.visual_polish_runner = visual_polish_runner
        # Manager only supplies connector generation / contracts / build-smoke;
        # its workspace layout is not used (GitSandbox binds the repo directly).
        self._manager = WorkspaceManager(
            self.total_root, self.state_root, evidence_log_writer=evidence_log_writer
        )
        self._locks: Dict[Tuple[str, str], threading.RLock] = {}
        self._locks_guard = threading.Lock()

    def _lock_for(self, project_id: str, spec_version: str) -> threading.RLock:
        key = (project_id, spec_version)
        with self._locks_guard:
            return self._locks.setdefault(key, threading.RLock())

    def forget_project(self, project_id: str) -> None:
        """清理项目级内存锁缓存（SQLite 行与磁盘目录由服务/运行时删除）。"""
        with self._locks_guard:
            for key in [k for k in self._locks if isinstance(k, tuple) and k and k[0] == project_id]:
                self._locks.pop(key, None)

    def _base_dir(self, project_id: str, spec_version: str) -> Path:
        return self.total_root / project_id / spec_version

    def repo_path(self, project_id: str, spec_version: str) -> Path:
        _validate_id(project_id, "project_id")
        _validate_id(spec_version, "spec_version")
        return self._base_dir(project_id, spec_version) / "repo"

    def write_scope_base(self, project_id, spec_version, scope):
        git = self._git(project_id, spec_version)
        if not (git.repo_dir / ".git").exists():
            return {}
        head = main_head(git)
        paths = _git_bytes(git, ["ls-tree", "-r", "--name-only", "-z", head]).decode("utf-8")
        return {path: _blob_digest(git, head, path) for path in paths.split("\x00")
                if path and is_path_allowed(path, scope)}

    def _project_state_events(self, project_id, spec_version, plan=None):
        """Read the project's state_events contract for auto contract derivation."""
        for container in (
            plan if isinstance(plan, dict) else None,
            (plan or {}).get("published_plan") if isinstance(plan, dict) else None,
        ):
            if isinstance(container, dict) and container.get("state_events") is not None:
                return container.get("state_events")
        try:
            path = self.repo_path(project_id, spec_version) / "contracts" / "state_events.json"
        except Exception:
            return None
        if path.is_file():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
        # 旧工程/尚未落盘 contracts 文件时，回退到已提交包 payload 中的真实会话契约。
        try:
            for row in reversed(self.store.list_packages(project_id, spec_version)):
                payload = row.get("payload") if isinstance(row, dict) else None
                if not isinstance(payload, dict):
                    continue
                session = payload.get("session")
                if isinstance(session, dict) and session.get("state_events"):
                    return session["state_events"]
        except Exception:
            pass
        return None

    def _auto_derive_release_contract(self, project_id, spec_version, *, plan=None):
        """Derive a generic contract only from an approved frozen published plan."""
        if plan is None:
            plan = self._current_plan(project_id, spec_version)
        try:
            state_events = self._project_state_events(project_id, spec_version, plan)
            declarations = []
            try:
                systems_root = self.repo_path(project_id, spec_version) / "game" / "src" / "systems"
                if systems_root.is_dir():
                    for path in sorted(systems_root.glob("*/*_system.json")):
                        try:
                            parsed = json.loads(path.read_text(encoding="utf-8"))
                        except (OSError, ValueError):
                            continue
                        if isinstance(parsed, dict):
                            declarations.append(parsed)
            except Exception:
                declarations = []
            return derive_auto_release_contract(
                project_id, spec_version, plan, state_events=state_events,
                system_declarations=declarations or None,
            )
        except Exception as exc:
            logger.warning(
                "auto release-contract derivation failed [project=%s spec=%s]: %s",
                project_id, spec_version, exc,
            )
            return None

    def _release_contract(self, project_id, spec_version, *, required=True, plan=None):
        if not isinstance(self.release_contracts, list):
            raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "发布审批配置必须为列表。")
        options = [item for item in self.release_contracts if isinstance(item, dict)
                   and (item.get("project_id"), item.get("spec_version")) == (project_id, spec_version)]
        if len(options) > 1:
            raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "必须有唯一的运营审批发布配置。",
                                   {"reason": "release_contract_missing_or_ambiguous"})
        if not options:
            auto = self._auto_derive_release_contract(project_id, spec_version, plan=plan)
            if auto is not None:
                return auto
            if not required:
                return None
            raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "必须有唯一的运营审批发布配置。",
                                   {"reason": "release_contract_missing_or_ambiguous"})
        try:
            contract = ReleaseContract.model_validate(options[0])
        except ValueError as exc:
            raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "运营审批发布配置无效。",
                                   {"reason": "release_contract_invalid", "validation": str(exc)}) from exc
        if plan is None:
            plan = self._current_plan(project_id, spec_version)
        published = plan.get("published_plan")
        if self.require_published_plan and not published:
            raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "正式发布须有 L2 发布的权威计划。",
                                   {"reason": "published_plan_missing"})
        if published:
            authoritative = published["groups"]
            required_groups = [gid for gid, entry in authoritative.items() if entry["required"]]
            optional_groups = [gid for gid, entry in authoritative.items() if not entry["required"]]
            if (set(contract.required_groups) != set(required_groups)
                    or set(contract.optional_groups) != set(optional_groups)
                    or contract.engine != published["acceptance"]["engine"]):
                raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "运营审批与 L2 分组或引擎冲突。",
                                       {"reason": "release_plan_changed"})
        groups = set(contract.required_groups + contract.optional_groups)
        if published and plan.get("acceptance_revisions") and plan.get("graph_sha256") != contract.plan_sha256:
            revisions = plan["acceptance_revisions"]
            current = plan["graph_sha256"]
            approved = contract.plan_sha256
            cursor = approved
            predecessors = []
            for revision in revisions:
                if revision["from_plan_sha256"] == cursor:
                    predecessors.append(cursor)
                    cursor = revision["to_plan_sha256"]
            if predecessors and cursor == current == published.get("plan_sha256"):
                contract = contract.model_copy(update={
                    "plan_sha256": current,
                    "superseded_plan_sha256s": sorted(set(contract.superseded_plan_sha256s) | set(predecessors)),
                })
        if (not plan or plan.get("revoked") or plan.get("graph_sha256") != contract.plan_sha256
                or set(plan.get("groups") or {}) != groups):
            raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "审批配置与当前执行计划不一致。",
                                   {"reason": "release_plan_changed", "approved_plan": contract.plan_sha256,
                                    "current_plan": (plan or {}).get("graph_sha256")})
        return contract

    def _acceptance_evidence(self, project_id, spec_version):
        return published_acceptance_evidence(
            self._current_plan(project_id, spec_version).get("published_plan"))

    def _frozen_scenarios(self, project_id, spec_version, session, bundle, synthetic):
        published = self._current_plan(project_id, spec_version).get("published_plan")
        if synthetic:
            raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "正式验收需要真实交接上下文。",
                                   {"reason": "synthetic_context"})
        try:
            files = require_frozen_context(published, session, bundle)
            if self.check_config_provider is not None:
                current = self.check_config_provider(session, bundle)
                evidence = published_acceptance_evidence(published)
                basis = published["acceptance"]["acceptance_basis"]
                if (current["config_sha256"] != evidence["check_config_sha256"]
                        or (evidence.get("acceptance_contract_sha256")
                            and current["checks"] != basis["deterministic_checks"])):
                    raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "检查配置已偏离验收计划。",
                                           {"reason": "check_config_drift"})
            return files
        except OrchestratorError as exc:
            raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, exc.message,
                                   {"reason": exc.code}) from exc

    def _effective_scenario_contract(self, project_id, spec_version, contract):
        published = self._current_plan(project_id, spec_version).get("published_plan")
        files = approved_scenario_files(published)
        if files is None:
            raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "缺少 L2 批准的验收场景。",
                                   {"reason": "approved_scenarios_missing"})
        approved = {path: file["sha256"] for path, file in files.items()}
        if contract.scenario_files and contract.scenario_files != approved:
            raise IntegrationError(ERR_TOTAL_QA_FINAL_NOT_PASSED, "运营场景清单与 L2 批准物冲突。",
                                   {"reason": "scenario_contract_drift"})
        return contract.model_copy(update={
            "scenario_files": approved, "scenario_sha256": stable_json_sha256(approved),
        })

    def _bind_acceptance_receipt(self, receipt, contract, project_id, spec_version, outcome):
        receipt["release_binding"] = contract.identity
        receipt["acceptance_basis_sha256"] = self._acceptance_evidence(project_id, spec_version)["acceptance_basis_sha256"]
        receipt["task_evidence_sha256"] = stable_json_sha256({
            "l1": outcome.l1_reports, "l2": outcome.l2_reports,
        })
        receipt.pop("receipt_sha256", None)
        receipt["receipt_sha256"] = stable_json_sha256(receipt)

    def _run_with_machine_retry(self, fn):
        """机器类失败有界重触发：fn 抛 MACHINE_FAILURE_CODES 时重试。

        包在 _verify_and_merge 内已回 QUEUED 并 bump attempt；重试即再次
        验证同一包（L2 QA 模型瞬时失败可自愈）。非机器失败不重试。
        """
        retries = 0
        while True:
            try:
                return fn()
            except IntegrationError as exc:
                if exc.code not in MACHINE_FAILURE_CODES or retries >= self.machine_failure_retries:
                    raise
                retries += 1
                logger.warning(
                    "total merge machine failure %s, auto-retry %s/%s",
                    exc.code, retries, self.machine_failure_retries)

    def _verify_root(self, project_id: str, spec_version: str) -> Path:
        return self._base_dir(project_id, spec_version) / "verify_worktrees"

    def _git(self, project_id: str, spec_version: str) -> GitSandbox:
        return GitSandbox(self.repo_path(project_id, spec_version))

    def _qa_config(self, project_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Resolve QA config, refusing any live->mock silent fallback.

        Provider failure raises (never falls back to a static/absent config
        that would quietly become mock evidence), and a config that declares
        a live pool while marking QA as mock (unconfigured mock total_qa
        slot) is refused outright. Explicit mock -- no config at all (unit
        tests constructing the merger directly) or a config declaring
        pool_mode=mock -- stays allowed and is labelled mock downstream.
        """
        if self.qa_config_provider is not None:
            try:
                if project_id:
                    try:
                        config = self.qa_config_provider(project_id)
                    except TypeError:
                        config = self.qa_config_provider()
                else:
                    config = self.qa_config_provider()
            except IntegrationError:
                raise
            except Exception as exc:
                raise IntegrationError(
                    ERR_TOTAL_QA_CONFIG_UNAVAILABLE,
                    f"total_qa 配置读取失败，拒绝回落 mock 证据：{exc}",
                    {"reason": "qa_config_provider_failed"},
                ) from exc
        else:
            config = self.qa_config
        if isinstance(config, dict) and config:
            pool_mode = str(config.get("pool_mode") or "").strip().lower()
            if config.get("mock_blocked_in_live") or (
                pool_mode == "live" and is_mock_qa_config(config)
            ):
                raise IntegrationError(
                    ERR_TOTAL_QA_CONFIG_UNAVAILABLE,
                    str(config.get("blocked_reason") or "")
                    or "live 模式下 total_qa 仍为 mock（未配置真实 QA）；"
                    "请为 total_qa 配置真实 API 后再合流/终检，mock 证据不可发布。",
                    {"reason": "mock_total_qa_in_live", "pool_mode": pool_mode or "live",
                     "adapter": config.get("adapter"), "model": config.get("model")},
                )
        return config

    def _emit(self, project_id: str, spec_version: str, event_type: str, payload: Dict[str, Any]) -> None:
        body = {"source": TOTAL_EVENT_SOURCE, **payload}
        try:
            self.store.add_event(project_id, spec_version, event_type, body, source=TOTAL_EVENT_SOURCE)
        except Exception as exc:
            logger.warning("total event persist failed (%s): %s", event_type, exc)
        if self.event_sink is not None:
            try:
                self.event_sink(project_id, spec_version, event_type, body)
            except Exception as exc:
                logger.warning("total event_sink failed (%s): %s", event_type, exc)

    # -- projections / queries ---------------------------------------------------------------

    def _snapshot(self, project_id: str, spec_version: str) -> IntegrationSnapshot:
        row = self.store.get_integration(project_id, spec_version)
        if row is None:
            return IntegrationSnapshot()
        packages = self.store.list_packages(project_id, spec_version)
        counts = PackageCounts()
        for pkg in packages:
            field_name = {
                "QUEUED": "queued", "VERIFYING": "verifying", "MERGED": "merged",
                "REJECTED": "rejected", "SUSPENDED_REQ_DEFECT": "suspended_req_defect",
                "SUPERSEDED": "superseded", "DIRTY": "dirty",
            }.get(pkg["status"])
            if field_name:
                setattr(counts, field_name, getattr(counts, field_name) + 1)
        expected = row.get("expected_groups")
        latest = self._latest_by_group(packages)
        expected_merged = sum(
            1 for g in (expected or [])
            if (latest.get(g) or {}).get("status") == TotalPackageStatus.MERGED.value
        )
        completion = None
        if isinstance(row.get("completion"), dict):
            try:
                completion = CompletionRecord.model_validate(row["completion"])
            except Exception:
                completion = None
        qa_summary = self._project_qa_summary(row)
        head_commit = row.get("head_commit")
        delivery = None
        if row.get("state") in (
            TotalIntegrationState.AWAITING_TOTAL_ACCEPTANCE.value,
            TotalIntegrationState.RELEASED.value,
        ):
            delivery = self.final_delivery(project_id, spec_version)
        cur_tree = str(row.get("head_tree") or "")
        seam_receipts = (
            self.store.list_seam_receipts(project_id, spec_version, head_tree_sha256=cur_tree)
            if cur_tree else []
        )
        package_summaries = [
            {
                "group_id": gid,
                "status": pkg.get("status"),
                "package_sha256": pkg.get("package_sha256"),
                "merge_revision": int(pkg.get("merge_revision") or 0),
                "promotion_pending": bool(pkg.get("promotion_pending")),
                "attempt": int(pkg.get("attempt") or 0),
                "merged_at": pkg.get("merged_at"),
                "failure": pkg.get("failure"),
            }
            for gid, pkg in sorted(latest.items())
        ]
        comp_blockers: Dict[str, List[str]] = {}
        missing_expected: List[str] = []
        if row.get("state") != TotalIntegrationState.RELEASED.value:
            try:
                comp_blockers, missing_expected, _ = self._completion_blockers(project_id, spec_version)
            except Exception as exc:
                logger.warning(
                    "total_merger._snapshot completion_blockers failed [project=%s spec=%s]: %s",
                    project_id,
                    spec_version,
                    exc,
                )
                comp_blockers = {"INTERNAL_ERROR": [str(exc)[:200]]}
                missing_expected = []
        return IntegrationSnapshot(
            state=TotalIntegrationState(row.get("state") or "COLLECTING"),
            rework_generation=self._rework_generation(row),
            head_commit=head_commit,
            head_commit_short=short_commit(head_commit),
            head_tree=row.get("head_tree"),
            counts=counts,
            expected_groups=list(expected) if expected is not None else None,
            expected_merged=expected_merged,
            expected_total=len(expected or []),
            completion=completion,
            qa_final=qa_summary,
            final_delivery=delivery,
            seam_receipts=seam_receipts,
            completion_blockers=comp_blockers,
            missing_expected_groups=missing_expected,
            packages=package_summaries,
        )

    def _project_qa_summary(self, row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Compact qa_final projection shared by full and lightweight snapshots."""
        raw_report = row.get("qa_final_report")
        if not isinstance(raw_report, dict):
            return None
        try:
            qa_summary = QaFinalReport.model_validate(raw_report).summary()
            # 摘要投影带上验收证据引用，L2 完成投影据此与本地计划对齐。
            raw_evidence = raw_report.get("acceptance_evidence") \
                if isinstance(raw_report.get("acceptance_evidence"), dict) else {}
            raw_l2 = raw_report.get("l2_report")
            if not isinstance(raw_l2, dict):
                raw_l2 = raw_report.get("l2_qa") if isinstance(raw_report.get("l2_qa"), dict) else {}
            project_id = str(row.get("project_id") or raw_report.get("project_id") or "").strip()
            spec_version = str(row.get("spec_version") or raw_report.get("spec_version") or "").strip()
            reviewer_model_raw = (
                raw_report.get("reviewer_model")
                or raw_l2.get("reviewer_model")
                or raw_report.get("l2_reviewer_model")
            )
            reviewer_model = (
                str(reviewer_model_raw).strip() if reviewer_model_raw is not None else None
            ) or None
            l2_decision_raw = (
                raw_report.get("l2_decision")
                or raw_l2.get("decision")
                or raw_l2.get("verdict")
            )
            l2_decision = (
                str(l2_decision_raw).strip() if l2_decision_raw is not None else None
            ) or None
            l2_summary_src = (
                raw_report.get("l2_summary")
                if raw_report.get("l2_summary") not in (None, "")
                else (
                    raw_l2.get("summary")
                    or raw_l2.get("headline")
                    or raw_report.get("verdict_reason")
                    or ""
                )
            )
            l2_summary = _projection_clip(l2_summary_src, _L2_SUMMARY_CHARS)
            notes_src = (
                raw_report.get("l2_notes")
                if raw_report.get("l2_notes") is not None
                else (
                    raw_l2.get("notes")
                    if raw_l2.get("notes") is not None
                    else qa_summary.get("l2_notes")
                )
            )
            l2_notes = _projection_notes(notes_src)
            try:
                ctx = _build_projection_context(
                    self, row, project_id, spec_version
                )
                l2_findings, suggested_reject_groups = _normalize_projection_l2_findings(
                    raw_report, raw_l2, qa_summary, ctx
                )
            except Exception as exc:
                logger.warning(
                    "qa_final l2 projection attribution failed [project=%s spec=%s]: %s",
                    project_id, spec_version, exc,
                )
                l2_findings, suggested_reject_groups = [], []
            qa_summary.update({
                # F19/P0-4: three-state verdict + gate detail in the
                # projection; stale marks a retained pre-rework audit
                # snapshot (reject_total no longer clears the report).
                "verdict": raw_report.get("verdict") or (
                    QA_VERDICT_PASS if raw_report.get("passed")
                    else QA_VERDICT_REJECT),
                "verdict_reason": raw_report.get("verdict_reason"),
                "retryable": bool(raw_report.get("retryable")),
                "l2_qa_executed": raw_report.get("l2_qa_executed"),
                "l2_error": raw_report.get("l2_error"),
                "release_gate_error": raw_report.get("release_gate_error"),
                "stale": int(raw_report.get("rework_generation") or 0)
                    != self._rework_generation(row),
                "current_rework_generation": self._rework_generation(row),
                "plan_version": raw_evidence.get("plan_version"),
                "check_version": raw_report.get("check_version"),
                "plan_sha256": raw_report.get("plan_sha256") or raw_evidence.get("plan_sha256"),
                "acceptance_basis_sha256": raw_report.get("acceptance_basis_sha256")
                    or raw_evidence.get("acceptance_basis_sha256"),
                "check_config_sha256": raw_report.get("check_config_sha256")
                    or raw_evidence.get("check_config_sha256"),
                "legacy_plan": raw_evidence.get("legacy_plan"),
                "reviewer_model": reviewer_model,
                "l2_decision": l2_decision,
                "l2_summary": l2_summary,
                "l2_notes": l2_notes,
                "l2_findings": l2_findings,
                "suggested_reject_groups": suggested_reject_groups,
            })
            return qa_summary
        except Exception:
            return None

    def light_integration_projection(self, project_id: str, spec_version: str) -> Dict[str, Any]:
        """Minimal integration fields needed by ``/live-status`` compact summary.

        The lightweight execution snapshot deliberately omits heavy package/scanner
        detail; this fills in the small scalar fields so the live-status payload is
        identical whether the runtime served a light or full snapshot.
        """
        try:
            _validate_id(project_id, "project_id")
            _validate_id(spec_version, "spec_version")
        except IntegrationError:
            return {}
        row = self.store.get_integration(project_id, spec_version)
        if not row:
            return {}
        state = str(row.get("state") or TotalIntegrationState.COLLECTING.value)
        head_commit = row.get("head_commit")
        delivery = None
        if state in (
            TotalIntegrationState.AWAITING_TOTAL_ACCEPTANCE.value,
            TotalIntegrationState.RELEASED.value,
        ):
            try:
                fd = self.final_delivery(project_id, spec_version)
            except Exception:
                fd = None
            if fd is not None:
                delivery = fd.model_dump(mode="json")
        return {
            "state": state,
            "head_commit": head_commit,
            "head_commit_short": short_commit(head_commit),
            "qa_final": self._project_qa_summary(row),
            "final_delivery": delivery,
        }

    def snapshot_projection(self, project_id: str, spec_version: str) -> Dict[str, Any]:
        try:
            _validate_id(project_id, "project_id")
            _validate_id(spec_version, "spec_version")
        except IntegrationError:
            return IntegrationSnapshot().to_projection()
        with self._lock_for(project_id, spec_version):
            return self._snapshot(project_id, spec_version).to_projection()

    def recent_events(self, project_id: str, spec_version: str, limit: int = 20) -> List[Dict[str, Any]]:
        _validate_id(project_id, "project_id")
        _validate_id(spec_version, "spec_version")
        return self.store.list_events(project_id, spec_version, limit=limit)

    def merged_groups(self, project_id: str, spec_version: str) -> Set[str]:
        _validate_id(project_id, "project_id")
        _validate_id(spec_version, "spec_version")
        return {
            r["group_id"]
            for r in self.store.list_packages(project_id, spec_version)
            if r["status"] == TotalPackageStatus.MERGED.value
        }

    def is_merged(self, project_id: str, spec_version: str, group_id: str) -> bool:
        return group_id in self.merged_groups(project_id, spec_version)

    def package_status(
        self, project_id: str, spec_version: str, group_id: str,
        package_sha256: Optional[str] = None,
    ) -> Optional[str]:
        """Stored total-package status (MERGED/DIRTY/...), if the row exists.

        The receipt dict is not updated when a merged package is dirtied by
        an upstream revision, so callers that must distinguish MERGED from
        DIRTY (service-layer reverify routing) read the row status here.
        """
        _validate_id(project_id, "project_id")
        _validate_id(spec_version, "spec_version")
        _validate_id(group_id, "group_id")
        if package_sha256:
            row = self.store.get_package(project_id, spec_version, group_id, package_sha256)
        else:
            row = self.store.find_package(project_id, spec_version, group_id)
        return str(row["status"]) if row else None

    def package_receipt(
        self, project_id: str, spec_version: str, group_id: str,
        package_sha256: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Stored MergeReceipt dict (incl. v6 audit receipt extras), if any."""
        _validate_id(project_id, "project_id")
        _validate_id(spec_version, "spec_version")
        _validate_id(group_id, "group_id")
        if package_sha256:
            row = self.store.get_package(project_id, spec_version, group_id, package_sha256)
        else:
            row = self.store.find_package(project_id, spec_version, group_id)
        if not row or not isinstance(row.get("receipt"), dict):
            return None
        return dict(row["receipt"])

    def head_commit(self, project_id: str, spec_version: str) -> Optional[str]:
        _validate_id(project_id, "project_id")
        _validate_id(spec_version, "spec_version")
        with self._lock_for(project_id, spec_version):
            head, _tree = self._sync_head(project_id, spec_version)
            if head:
                return head
            row = self.store.get_integration(project_id, spec_version)
            return row.get("head_commit") if row else None
