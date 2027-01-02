"""Verification pipeline for the total merger (scheme §3.2/§5.2, implementer B).

Migrated and adapted from the legacy orchestrator E8 receiver
(``orchestrator/e8_receiver.py`` receive/publish segments, read-only reference;
this module never imports ``orchestrator`` -- the static layer guard in
``tests/test_decoupled_architecture.py`` test_01 keeps that true). All shared
infrastructure comes from the sunk ``se_contracts`` pieces:

- ``se_contracts.integration_workspace.WorkspaceManager`` -- deterministic
  module_binding / generated indices, contracts persistence, build+smoke.
  Adaptation: the manager is constructed with
  ``workspace_root=<state_root>/total_integration`` and
  ``state_root=<state_root>`` so its ``_assert_workspace_contained`` accepts
  the total-project verify worktrees; repo operations themselves go through
  ``se_contracts.git_sandbox.GitSandbox`` bound directly to
  ``<state_root>/total_integration/<project>/<spec>/repo`` (the manager's
  ``git_for``/``main_workspace`` layout is the orchestrator's and is not used).
- ``se_contracts.harness_bootstrap`` -- BOOTSTRAP replay-harness injection.
- ``se_contracts.level1`` / ``se_contracts.level2_qa`` -- per-task L1 (+INTEG
  L1) and independent QA with the three-way verdict.
- ``se_contracts.scenario_runner.refresh_authoritative_replay_harness``.

Differences from legacy E8 receive, by design:

- Input is the execution-local candidate (group_entry + artifacts dict)
  instead of a delivery attachment; blob-store file references still resolve.
- The candidate commit also carries ``.se-total.json`` (merge manifest) and,
  for revision packages, deletions of the superseded package's exclusive
  files; staging is ``git add -A`` over the whole worktree instead of the
  legacy ``game``/``contracts`` pathspec so deletions and the manifest land.
- Candidate ref is the contract's ``refs/total-candidates/<group>/<sha12>``.
- Artifact-class failures return a structured outcome (never raise);
  machine-class failures (``MACHINE_FAILURE_CODES``) raise IntegrationError
  so the caller can requeue and retry. Requirement defects return the
  SUSPENDED_REQ_DEFECT outcome -- no CR is emitted (scheme §5.2.6).
- Missing session/bundle snapshots are replaced by a clearly-marked synthetic
  minimal context so L1/L2 still run deterministically instead of being
  skipped; evidence records ``synthetic_context`` when that happens.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
from urllib.parse import unquote
from base64 import b64decode
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Dict, List, Optional, Sequence, Tuple

from se_contracts.acceptance_contract import frozen_numeric_grounding_mode
from se_contracts.context import CONTRACT_ID_PATTERN, pack_task_context
from se_contracts.contracts_builder import build_state_events_contract
from se_contracts.git_sandbox import GitSandbox
from se_contracts.harness_bootstrap import inject_authoritative_replay_harness
from se_contracts.tech_scaffold import (
    derive_scaffold_initial_state,
    refresh_managed_scaffold_files,
)
from se_contracts.hashing import canonical_content_bytes, compute_file_sha256, stable_json_sha256
from se_contracts.integration import (
    ERR_BASE_CHANGED,
    ERR_CANDIDATE_CHANGED,
    ERR_GIT_ERROR,
    ERR_MERGE_VERIFY,
    ERR_PROJECT_DIRTY,
    ERR_REQUIREMENT_DEFECT,
    ERR_WORKTREE_CREATE,
    MACHINE_FAILURE_CODES,
    TOTAL_MANIFEST_FILENAME,
    IntegrationError,
    PackageFailure,
    candidate_ref_for,
)
from se_contracts.integration_workspace import WorkspaceManager, group_smoke_req_ids
from se_contracts.level1 import run_level1_checks
from se_contracts.level2_qa import (
    classify_single_package_l2_finding,
    run_level2_qa,
)
from se_contracts.protocol import ArtifactBlobStore, decode_artifact_entry
from se_contracts.scenario_runner import (
    author_scenarios_for_sys,
    inspect_scenario_bundle,
    refresh_authoritative_replay_harness,
)
from se_contracts.schemas import (
    SAFE_IDENTIFIER_RE,
    ArtifactFile,
    ArtifactManifest,
    HandoffBundle,
    Level1Report,
    OrchestratorError,
    SessionState,
    TaskKind,
    TaskRecord,
    TaskStatus,
)
from se_contracts.write_scope import is_path_allowed

from .integ_runtime import (
    GROUP_ID as INTEG_GROUP_ID,
    enrich_context as _enrich_integ_context,
    existing_system_declaration_texts as _integ_existing_declaration_texts,
    existing_system_declarations as _integ_existing_declarations,
    is_integ_task,
    static_violations as _integ_static_violations,
    system_declarations_for as _integ_system_declarations,
    write_scope_for as _integ_write_scope,
)
from .total_adapter import (
    build_verification_evidence,
    check_symbol_guard,
    collect_contract_symbols,
    collect_xintegr_checks,
    contract_symbol_regex,
    evaluate_xintegr_check,
    filter_truncated_symbols,
    is_delegated,
    scan_tree_for_symbols,
)

_CONTRACT_SYMBOL_RE = contract_symbol_regex(CONTRACT_ID_PATTERN)

__all__ = [
    "CONTRACT_PATHS",
    "GENERATED_PATHS",
    "VerifyOutcome",
    "is_mock_qa_config",
    "run_git",
    "main_head",
    "clean_head",
    "head_tree",
    "is_ancestor",
    "verify_candidate_files",
    "tree_files_of_commit",
    "ensure_session",
    "ensure_bundle",
    "ensure_task",
    "verify_package",
    "publish_candidate",
    "approved_scenario_scope",
    "run_integ_preflight_build_smoke",
    "PREFLIGHT_BUILD_SMOKE_CHECK_ID",
]

logger = logging.getLogger("execution_plane.total_verify")

CONTRACT_PATHS = (
    "contracts/tech_profile.yaml",
    "contracts/state_events.json",
    "contracts/asset_schemas.json",
)
PREFLIGHT_BUILD_SMOKE_CHECK_ID = "INTEG.BUILD.SMOKE.v1"
_PREFLIGHT_BUILD_SMOKE_SCHEMA = "integ_preflight_build_smoke/v1"
GENERATED_PATHS = tuple(
    f"game/src/generated/{name}.json"
    for name in ("narrative_index", "art_index", "audio_index", "modules_registry")
)

_SAFE_GDD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


# ---------------------------------------------------------------------------
# QA config / verification mode
# ---------------------------------------------------------------------------


def _lean_verify_enabled() -> bool:
    return str(os.environ.get("SE_EXEC_LEAN_VERIFY") or "").strip().lower() in (
        "1", "true", "yes", "on",
    )


def _group_qa_final_rework_checklists(
    group_entry: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    raw = (group_entry or {}).get("qa_final_rework_checklists")
    if not isinstance(raw, dict):
        return {}
    return {
        str(tid): checklist
        for tid, checklist in raw.items()
        if checklist
    }


def _qa_final_rework_checklist_text(checklist: Any) -> str:
    if not checklist:
        return ""
    if isinstance(checklist, str):
        return checklist.strip()
    if isinstance(checklist, dict):
        text = checklist.get("text")
        if isinstance(text, str) and text.strip():
            return text.strip()
        try:
            return json.dumps(checklist, ensure_ascii=False)
        except Exception:
            return str(checklist)
    return str(checklist).strip()


def _lean_verify_allowed(
    group_entry: Optional[Dict[str, Any]],
    *,
    has_integ_task: bool,
    is_mock: bool,
) -> bool:
    """Lean fast-track is forbidden for groups holding a QA-FINAL checklist."""
    if not _lean_verify_enabled():
        return False
    if has_integ_task or is_mock:
        return False
    if _group_qa_final_rework_checklists(group_entry):
        return False
    return True


def is_mock_qa_config(qa_config: Optional[Dict[str, Any]]) -> bool:
    """True when qa_config is absent or any field marks it as mock.

    A config naming a real adapter/model is real; anything else (None, empty,
    adapter/provider/runtime/model containing "mock", or any of
    mode/pool_mode/effective_mode="mock") is mock evidence and must be
    labelled verification_mode="mock" (anti false-green, scheme §11.2).
    Every mock marker is checked independently: a real-looking model name
    must not launder a mock adapter/provider/pool into "real" evidence.
    """
    if not qa_config or not isinstance(qa_config, dict):
        return True
    for key in ("mode", "pool_mode", "effective_mode"):
        if str(qa_config.get(key) or "").strip().lower() == "mock":
            return True
    markers = [
        str(qa_config.get(key) or "").strip().lower()
        for key in ("adapter", "provider", "runtime", "model")
    ]
    if any("mock" in marker for marker in markers):
        return True
    if any(markers):
        return False
    return True


# ---------------------------------------------------------------------------
# Git helpers (adapted from e8_receiver publish/receive segments)
# ---------------------------------------------------------------------------


def run_git(git: GitSandbox, args: Sequence[str], *, cwd: Optional[Path] = None) -> str:
    ok, output = git._run_git(list(args), cwd=cwd)
    if not ok:
        raise IntegrationError(ERR_GIT_ERROR, output or "总工程 Git 操作失败。", {"args": list(args)})
    return output


def _git_bytes(git: GitSandbox, args: Sequence[str]) -> bytes:
    try:
        result = subprocess.run(
            ["git", *args], cwd=git.repo_dir, capture_output=True, timeout=15
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise IntegrationError(ERR_GIT_ERROR, str(exc)) from exc
    if result.returncode:
        raise IntegrationError(
            ERR_GIT_ERROR, result.stderr.decode("utf-8", errors="replace").strip()
        )
    return result.stdout


def _blob_digest(git: GitSandbox, commit: str, path: str) -> Optional[str]:
    entry = _git_bytes(git, ["--literal-pathspecs", "ls-tree", "-z", commit, "--", path])
    if not entry:
        return None
    metadata, _, name = entry.rstrip(b"\x00").partition(b"\t")
    parts = metadata.split()
    if len(parts) != 3:
        return None
    mode, kind, oid = parts
    if name != path.encode("utf-8") or kind != b"blob" or mode not in (b"100644", b"100755"):
        return None
    raw = _git_bytes(git, ["cat-file", "blob", oid.decode("ascii")])
    try:
        return hashlib.sha256(canonical_content_bytes(Path(path), raw)).hexdigest()
    except UnicodeDecodeError:
        return None


def main_head(git: GitSandbox) -> str:
    if not (git.repo_dir / ".git").exists():
        raise IntegrationError(ERR_GIT_ERROR, "总工程 Git 仓库不存在。", {"repo": str(git.repo_dir)})
    if Path(run_git(git, ["rev-parse", "--show-toplevel"])).resolve() != git.repo_dir:
        raise IntegrationError(ERR_GIT_ERROR, "当前 Git 根目录与总工程仓库不一致。")
    branch = run_git(git, ["symbolic-ref", "--short", "HEAD"])
    if branch != "main":
        raise IntegrationError(ERR_GIT_ERROR, f"总工程仓库须检出 main，当前为 {branch}。")
    return run_git(git, ["rev-parse", "HEAD"])


def clean_head(git: GitSandbox) -> str:
    head = main_head(git)
    dirty = run_git(git, ["status", "--porcelain", "--untracked-files=all"])
    if dirty:
        raise IntegrationError(
            ERR_PROJECT_DIRTY, "总工程存在本地改动，请先处理再重试。", {"git_status": dirty}
        )
    return head


def head_tree(git: GitSandbox, commit: Optional[str] = None) -> str:
    return run_git(git, ["rev-parse", f"{commit or 'HEAD'}^{{tree}}"])


def is_ancestor(git: GitSandbox, commit: str, ref: str = "HEAD") -> bool:
    ok, _ = git._run_git(["merge-base", "--is-ancestor", commit, ref])
    return ok


def verify_candidate_files(git: GitSandbox, commit: str, expected: Dict[str, str]) -> None:
    windows_paths: Dict[str, List[str]] = {}
    if os.name == "nt" and expected:
        raw = _git_bytes(git, ["ls-tree", "-r", "--name-only", "-z", commit])
        for name in raw.decode("utf-8", errors="surrogateescape").split("\x00"):
            if name:
                windows_paths.setdefault(name.casefold(), []).append(name)
    for path, sha in sorted(expected.items()):
        matches = windows_paths.get(path.casefold(), [path])
        actual = _blob_digest(git, commit, matches[0]) if len(matches) == 1 else None
        if actual != sha:
            raise IntegrationError(
                ERR_CANDIDATE_CHANGED,
                f"候选提交缺少文件或摘要不符：{path}",
                {"path": path, "expected": sha, "actual": actual,
                 "path_matches": matches, "check_id": "PACKAGE.GIT_TREE"},
            )


def tree_files_of_commit(git: GitSandbox, commit: str) -> Dict[str, str]:
    """path -> canonical sha256 for every blob in a commit tree."""
    raw = _git_bytes(git, ["ls-tree", "-r", "-z", commit])
    files: Dict[str, str] = {}
    for entry in raw.split(b"\x00"):
        if not entry:
            continue
        metadata, _, name = entry.partition(b"\t")
        parts = metadata.split()
        if len(parts) != 3 or parts[1] != b"blob":
            continue
        path = name.decode("utf-8", errors="replace")
        digest = _blob_digest(git, commit, path)
        if digest is not None:
            files[path] = digest
    return files


# ---------------------------------------------------------------------------
# Synthetic session / bundle / task context (only when caller gave none)
# ---------------------------------------------------------------------------


def _contract_suffix(req_id: str) -> str:
    return re.sub(r"[^A-Z0-9]", "_", str(req_id).upper()) or "TOTAL"


def _safe_id(value: Any, fallback: str) -> str:
    text = str(value or "")
    if SAFE_IDENTIFIER_RE.fullmatch(text) and ".." not in text:
        return text
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "-", text).strip("._-")[:64]
    if cleaned and SAFE_IDENTIFIER_RE.fullmatch(cleaned) and ".." not in cleaned:
        return cleaned
    return fallback


def ensure_task(
    session: SessionState,
    task_id: str,
    *,
    group_entry: Optional[Dict[str, Any]] = None,
    artifact: Optional[Dict[str, Any]] = None,
) -> TaskRecord:
    """Return session's task, synthesising a minimal one when absent.

    Synthetic writable_paths come from the group item policy when present,
    else from the artifact's own file directories (noted as synthetic context
    in evidence by the caller); with a real session this never triggers.
    """
    task = session.tasks.get(task_id)
    if task is not None:
        return task
    group_entry = group_entry or {}
    group_kind = str(group_entry.get("group_kind") or "")
    if task_id == "QA-FINAL":
        kind = TaskKind.QA_FINAL
    elif task_id.startswith("INTEG-"):
        kind = TaskKind.INTEG
    elif group_kind == "bootstrap" or task_id.startswith("TECH"):
        kind = TaskKind.TECH
    else:
        kind = TaskKind.SYS
    policy = (group_entry.get("item_policies") or {}).get(task_id) or {}
    scope = [str(p) for p in (policy.get("write_scope") or []) if p]
    if not scope and artifact:
        dirs = set()
        for entry in artifact.get("files") or []:
            path = str((entry or {}).get("path") or "")
            if "/" in path:
                dirs.add(path.rsplit("/", 1)[0] + "/")
            elif path:
                dirs.add(path)
        scope = sorted(dirs)
    if not scope:
        scope = ["game/"]
    gdd_ref = group_entry.get("gdd_ref") or None
    if task_id.startswith("INTEG-"):
        gdd_ref = task_id[len("INTEG-"):] or gdd_ref
    task = TaskRecord(
        task_id=task_id,
        title=f"total-merger synthetic task {task_id}",
        kind=kind,
        dev_stage="DEV_STAGE_1",
        role="total_merger",
        req_id=_safe_id(task_id, "REQ-TOTAL") if kind == TaskKind.SYS else None,
        gdd_ref=_safe_id(gdd_ref, "GDD-TOTAL") if gdd_ref else None,
        depends_on=[str(t) for t in (group_entry.get("task_ids") or []) if t != task_id]
        if kind == TaskKind.INTEG
        else [],
        state=TaskStatus.READY,
        writable_paths=scope,
    )
    session.tasks[task_id] = task
    return task


def ensure_session(
    project_id: str,
    spec_version: str,
    session: Optional[SessionState],
    *,
    group_entry: Optional[Dict[str, Any]] = None,
    artifacts: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Tuple[SessionState, bool]:
    """Return (session, synthetic). Real sessions pass through untouched."""
    if session is not None:
        return session, False
    synthetic = SessionState(
        project_id=_safe_id(project_id, "total-project"),
        spec_version=_safe_id(spec_version, "v1"),
        canonical_sha256="0" * 64,
        scope_tier="total-merger",
        handoff_dir="",
    )
    group_entry = group_entry or {}
    artifacts = artifacts or {}
    for task_id in group_entry.get("task_ids") or list(artifacts):
        ensure_task(synthetic, str(task_id), group_entry=group_entry, artifact=artifacts.get(str(task_id)))
    gdd_ref = group_entry.get("gdd_ref")
    if gdd_ref and str(group_entry.get("group_kind") or "") != "bootstrap":
        ensure_task(synthetic, f"INTEG-{gdd_ref}", group_entry=group_entry)
    return synthetic, True


def ensure_bundle(
    project_id: str,
    spec_version: str,
    bundle: Optional[HandoffBundle],
    session: SessionState,
) -> Tuple[HandoffBundle, bool]:
    """Return (bundle, synthetic). Synthetic bundle carries one system
    deliverable per SYS task in the session so context packing and mock QA
    have acceptance criteria to review against."""
    if bundle is not None:
        return bundle, False
    pid = _safe_id(project_id, "total-project")
    spec = _safe_id(spec_version, "v1")
    deliverables = []
    for task in sorted(session.tasks.values(), key=lambda t: t.task_id):
        if task.kind == TaskKind.SYS and task.req_id:
            deliverables.append(
                {
                    "req_id": task.req_id,
                    "title": task.title or task.task_id,
                    "linked_gdd_ref": task.gdd_ref or "GDD-TOTAL",
                    "inputs": ["total merge synthetic input"],
                    "business_rules": [f"{task.task_id} 产物须满足总合流验证（合成上下文）。"],
                    "exposed_state_ids": [
                        {"id": f"ST_{_contract_suffix(task.req_id)}_READY",
                         "value_type": "int", "meaning": "synthetic ready flag"}
                    ],
                    "emitted_event_ids": [
                        {"id": f"EVT_{_contract_suffix(task.req_id)}_READY",
                         "meaning": "synthetic ready event"}
                    ],
                    "acceptance_criteria": [f"{task.task_id} 交付文件完整且通过 L1 检查。"],
                }
            )
    if not deliverables:
        deliverables.append(
            {
                "req_id": "REQ-TOTAL",
                "title": "total merger synthetic deliverable",
                "linked_gdd_ref": "GDD-TOTAL",
                "business_rules": ["总工程产物须完整可运行（合成上下文）。"],
                "acceptance_criteria": ["总工程文件完整且通过终检。"],
            }
        )
    synthetic = HandoffBundle.model_validate(
        {
            "source_dir": "",
            "manifest": {
                "contract_version": "total-merger-synthetic/v1",
                "canonical_sha256": "0" * 64,
                "project_id": pid,
                "spec_version": spec,
                "scope_tier": "total-merger",
                "lead_pillars": [],
                "derived_pillars": [],
                "approval_signature": {"status": "synthetic"},
                "interceptors_passed": {
                    "linked_gdd_ref_integrity": True,
                    "system_no_how_blacklist_clean": True,
                    "cross_table_state_event_closed": True,
                    "feasibility_cold_reader_audit": True,
                },
                "files": [],
            },
            "master_gdd_markdown": "",
            "gdd_index": {
                "schema_version": "total-merger-synthetic/v1",
                "source_document": "",
                "modules": [],
            },
            "system_requirements": {
                "schema_version": "total-merger-synthetic/v1",
                "discipline": "system",
                "milestone_scope": "total-merger",
                "global_constraints": {},
                "stage_deliverables": deliverables,
            },
            "narrative_requirements": {
                "schema_version": "total-merger-synthetic/v1",
                "discipline": "narrative",
                "milestone_scope": "total-merger",
                "global_constraints": {},
                "stage_deliverables": [],
            },
            "art_requirements": {
                "schema_version": "total-merger-synthetic/v1",
                "discipline": "art",
                "milestone_scope": "total-merger",
                "global_constraints": {},
                "stage_deliverables": [],
            },
            "audio_requirements": {
                "schema_version": "total-merger-synthetic/v1",
                "discipline": "audio",
                "milestone_scope": "total-merger",
                "global_constraints": {},
                "stage_deliverables": [],
            },
            "raw_searchable_texts": [
                text
                for d in deliverables
                for text in [*d.get("business_rules", []), *d.get("acceptance_criteria", [])]
            ],
            "canon_registry": {
                "schema_version": "total-merger-synthetic/v1",
                "project_id": pid,
                "entries": [],
            },
        }
    )
    return synthetic, True


# ---------------------------------------------------------------------------
# Package landing + verification
# ---------------------------------------------------------------------------


@dataclass
class VerifyOutcome:
    verdict: str  # TECH_ACCEPTED | TECH_REJECTED | SUSPENDED_REQ_DEFECT
    integration_base: Optional[str] = None
    candidate_commit: Optional[str] = None
    candidate_tree: Optional[str] = None
    tree_files: Dict[str, str] = field(default_factory=dict)
    managed_outputs: List[str] = field(default_factory=list)
    verification: List[Dict[str, Any]] = field(default_factory=list)
    verification_mode: str = "mock"
    l1_reports: Dict[str, Any] = field(default_factory=dict)
    l2_reports: Dict[str, Any] = field(default_factory=dict)
    build_smoke: Dict[str, Any] = field(default_factory=dict)
    build_smoke_log_path: Optional[str] = None
    requirement_defects: List[Dict[str, Any]] = field(default_factory=list)
    failure: Optional[PackageFailure] = None
    synthetic_context: bool = False
    landed_files: List[str] = field(default_factory=list)
    #: v6 delegated self-check evidence (built pre-commit so the commit
    #: message can carry its sha); None outside delegated mode.
    delegation_evidence: Optional[Dict[str, Any]] = None
    delegation_evidence_sha256: Optional[str] = None
    #: Single-package L2 QA cross-scope upstream observations (audit only;
    #: never blocking for the current group).
    cross_scope_upstream_findings: List[Dict[str, Any]] = field(default_factory=list)


def _checked_target(root: Path, path: str, scope: List[str]) -> Path:
    target = root / path
    if not is_path_allowed(path, scope) or not target.resolve().is_relative_to(root.resolve()):
        raise IntegrationError(
            "WRITE_SCOPE", f"文件超出写域：{path}",
            {"path": path, "check_id": "FILE.WRITE_SCOPE", "write_scope": scope},
        )
    for node in (target, *target.parents):
        if node == root:
            break
        is_junction = getattr(node, "is_junction", None)
        if node.is_symlink() or (callable(is_junction) and is_junction()):
            raise IntegrationError(
                "PATH_LINK", f"集成路径包含链接：{path}",
                {"path": path, "check_id": "FILE.WRITE_SCOPE"},
            )
    return target


def _decode_file_bytes(entry: Dict[str, Any], blob_store: Optional[ArtifactBlobStore]) -> bytes:
    if "text" in entry and entry["text"] is not None:
        return str(entry["text"]).encode("utf-8")
    if "content_b64" in entry or "storage_ref" in entry:
        return decode_artifact_entry(entry, blob_store=blob_store)
    if "base64" in entry and entry["base64"] is not None:
        return b64decode(entry["base64"])
    raise IntegrationError(
        "FILE_DIGEST", f"制品缺少内容或外部引用：{entry.get('path')}",
        {"path": entry.get("path"), "check_id": "FILE.HASH"},
    )


def _validate_bindings(
    artifacts: Dict[str, Dict[str, Any]], group_entry: Dict[str, Any]
) -> None:
    """Landing/binding cross-checks (adapted from service landing validation).

    Tolerant shape-wise: bindings may be absent; when present each must be a
    dict, a named source_task_id must belong to the group/artifacts, and any
    references must match the source artifact's declared files exactly.
    """
    known = set(artifacts) | {str(t) for t in (group_entry.get("task_ids") or [])}
    for tid, artifact in sorted(artifacts.items()):
        bindings = artifact.get("bindings")
        if bindings is None:
            continue
        if not isinstance(bindings, list):
            raise IntegrationError(
                "E8_BINDINGS_INVALID", f"交付项 {tid} 的 bindings 不是列表。",
                {"task_id": tid, "check_id": "MERGE.BINDINGS.CLOSED"},
            )
        for binding in bindings:
            if not isinstance(binding, dict):
                raise IntegrationError(
                    "E8_BINDINGS_INVALID", f"交付项 {tid} 的 binding 不是对象。",
                    {"task_id": tid, "check_id": "MERGE.BINDINGS.CLOSED"},
                )
            source = binding.get("source_task_id")
            if source is not None and str(source) not in known:
                raise IntegrationError(
                    "E8_BINDINGS_INVALID",
                    f"交付项 {tid} 的 binding 来源不在本组：{source}",
                    {"task_id": tid, "source_task_id": source, "check_id": "MERGE.BINDINGS.CLOSED"},
                )
            references = binding.get("references")
            if references is not None and source is not None and str(source) in artifacts:
                source_files = {
                    str(f.get("path")): str(f.get("sha256"))
                    for f in (artifacts[str(source)].get("files") or [])
                    if isinstance(f, dict)
                }
                for ref in references if isinstance(references, list) else []:
                    if not isinstance(ref, dict):
                        continue
                    path, sha = str(ref.get("path")), str(ref.get("sha256"))
                    if source_files.get(path) != sha:
                        raise IntegrationError(
                            "E8_BINDINGS_INVALID",
                            f"交付项 {tid} 的 binding 引用与源件不符：{path}",
                            {"task_id": tid, "path": path, "check_id": "MERGE.BINDINGS.CLOSED"},
                        )


def _sys_impl_present(workdir: Path, task: Any) -> bool:
    """Return whether a SYS task's real implementation (not scaffold) is in workdir.

    The handoff baseline ships placeholder ``*_system.json`` files with
    ``status: contract_declared`` and no transitions.  Existence checks alone
    therefore treat every SYS task as merged, which wrongly pulls unmerged
    SYS deps into INTEG replay (and fails for missing approved scenarios).
    """
    for rel in (task.writable_paths or []):
        raw = str(rel).strip()
        if not raw:
            continue
        target = workdir / raw.rstrip("/")
        if not target.exists():
            continue
        candidates = [target] if target.is_file() else [
            p for p in target.rglob("*.json") if p.is_file()
        ]
        for fp in candidates:
            try:
                data = json.loads(fp.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            transitions = data.get("transitions")
            if isinstance(transitions, list) and transitions:
                return True
            status = str(data.get("status") or "").strip()
            if status and status != "contract_declared":
                return True
    return False


def _ensure_scenarios(
    workdir: Path,
    session: SessionState,
    bundle: HandoffBundle,
    group_entry: Dict[str, Any],
    *,
    is_mock: bool,
    qa_config: Optional[Dict[str, Any]],
) -> List[str]:
    """Lock independent QA scenarios for the group's SYS tasks in the worktree.

    Legacy flow authored scenarios onto orchestrator main at dispatch time
    (engine.dispatch_ready_groups); the total repo has no such step, so the
    merger authors them deterministically (mock) / via QA config (real) into
    the candidate worktree before L1, as managed outputs. Existing scenario
    files already in the total head are reused untouched.
    """
    authored: List[str] = []
    task_ids = list(group_entry.get("task_ids") or [])
    # Also lock scenarios for this module's INTEG SYS deps whose impl is
    # already in the total repo (merged earlier) but scenario is missing.
    gdd_ref = str(group_entry.get("gdd_ref") or "")
    integ = session.tasks.get(f"INTEG-{gdd_ref}") if gdd_ref else None
    if integ is not None:
        for dep_id in integ.depends_on:
            dep = session.tasks.get(dep_id)
            if dep is not None and dep.kind == TaskKind.SYS and dep_id not in task_ids:
                task_ids.append(dep_id)
    for tid in task_ids:
        task = session.tasks.get(str(tid))
        if task is None or task.kind != TaskKind.SYS or not task.req_id:
            continue
        sys_item = next(
            (d for d in bundle.system_requirements.stage_deliverables if d.req_id == task.req_id),
            None,
        )
        if sys_item is None:
            continue  # L1 will fail honestly: no requirement to author against
        if session.state_events is None:
            session.state_events, _ = build_state_events_contract(bundle)
        try:
            inspection = inspect_scenario_bundle(
                workdir, sys_item, session.state_events,
                spec_version=session.spec_version,
            )
        except Exception as exc:
            raise IntegrationError(
                "E8_SCENARIO_INVALID", f"{task.req_id} 场景索引无效：{exc}",
                {"task_id": task.task_id, "check_id": "SYS.SCENARIO.REPLAY"},
            ) from exc
        if inspection["fresh"]:
            # L2-3: 仅复用政策版本/指纹/覆盖均一致的场景；旧 v1 或需求变更
            # 的场景一律按当前契约重新生成，不能永久继承弱场景。
            continue
        if str(tid) not in {str(t) for t in (group_entry.get("task_ids") or [])}:
            # Module SYS not merged yet (impl absent): INTEG replay is
            # scoped out below; do not author scenarios for absent impl.
            if not _sys_impl_present(workdir, task):
                continue
        errors: List[str] = []
        try:
            _specs, rels = author_scenarios_for_sys(
                bundle, sys_item, session.state_events, workdir,
                spec_version=session.spec_version,
                is_mock_mode=is_mock, qa_config=qa_config, error_out=errors,
            )
        except OrchestratorError as exc:
            raise IntegrationError(
                "E8_SCENARIO_AUTHOR_FAILED",
                f"{task.req_id} 独立验收场景生成失败：{exc.message}",
                {"task_id": task.task_id, "check_id": "SYS.SCENARIO.REPLAY",
                 "orchestrator_code": exc.code, **(exc.details or {})},
            ) from exc
        task.scenario_paths = list(rels)
        authored.extend(rels)
    return authored


def approved_scenario_scope(
    workdir: Path,
    session: SessionState,
    group_entry: Dict[str, Any],
    approved_scenarios: Dict[str, Any],
) -> Dict[str, Any]:
    """P0-2: req_ids whose approved scenarios may be staged for this group.

    Scope is deliberately narrow (the previous ``req_ids=None`` staging
    injected *every* approved scenario into every candidate tree, which
    polluted e.g. the bootstrap/TECH candidate with unrelated SYS scenario
    files and broke its delegated-receipt/E8 sync):

    - SYS tasks belonging to this group;
    - SYS dependencies of this module's INTEG task whose implementation is
      already present (merged earlier or in this package) -- the F6 INTEG
      scope-staging behaviour, unchanged;
    - for the runtime-integration group, SYS tasks whose implementation is
      already present in the tree (its replay surface);
    - plus any approved scenario file that *already exists* in the tree
      with a stale digest (replace-stale only: an existing expired file is
      refreshed to the approved content so receipt binding does not fail
      with a digest mismatch, but no unrelated scenario is newly added).

    Empty scope (e.g. bootstrap/TECH with no SYS task and no stale file
    already in the tree) means: stage nothing.  That is a defined,
    successful outcome -- scenarios enter the tree with their owning SYS
    group (or a later INTEG replay group), never via bootstrap.
    """
    group_task_ids = [str(t) for t in (group_entry.get("task_ids") or [])]
    scoped: List[str] = []

    def _add_req(task: Any) -> None:
        req_id = str(getattr(task, "req_id", "") or "")
        if req_id and req_id not in scoped:
            scoped.append(req_id)

    for tid in group_task_ids:
        task = session.tasks.get(tid)
        if task is not None and task.kind == TaskKind.SYS:
            _add_req(task)
    gdd_ref = str(group_entry.get("gdd_ref") or "")
    integ = session.tasks.get(f"INTEG-{gdd_ref}") if gdd_ref else None
    if integ is not None:
        for dep_id in integ.depends_on:
            dep = session.tasks.get(dep_id)
            if dep is None or dep.kind != TaskKind.SYS:
                continue
            if dep_id in group_task_ids or _sys_impl_present(workdir, dep):
                _add_req(dep)
    if str(group_entry.get("group_id") or "") == INTEG_GROUP_ID or any(
        is_integ_task(tid) for tid in group_task_ids
    ):
        for task in session.tasks.values():
            if task.kind == TaskKind.SYS and _sys_impl_present(workdir, task):
                _add_req(task)
    stale: List[str] = []
    unrelated: List[str] = []
    for rel in sorted(approved_scenarios or {}):
        req_id = rel.split("/")[-2].upper() if "/" in rel else ""
        if req_id in scoped:
            continue
        target = workdir / rel
        approved_sha = str((approved_scenarios.get(rel) or {}).get("sha256") or "")
        if target.is_file() and approved_sha and compute_file_sha256(target) != approved_sha:
            # Existing-but-expired: replace only, never add new files.
            if req_id and req_id not in stale:
                stale.append(req_id)
        else:
            unrelated.append(rel)
    return {
        "req_ids": sorted({*scoped, *stale}),
        "scoped_req_ids": sorted(scoped),
        "stale_replace_req_ids": sorted(stale),
        "skipped_unrelated_scenarios": unrelated,
    }


def _pack_context_safe(
    session: SessionState, bundle: HandoffBundle, task: TaskRecord, *, published_plan=None
) -> Dict[str, Any]:
    try:
        ctx = pack_task_context(session, bundle, task, published_plan=published_plan)
    except Exception as exc:  # synthetic/mismatched bundle: keep QA runnable
        if published_plan is not None:
            raise
        logger.warning("pack_task_context failed for %s: %s", task.task_id, exc)
        ctx = {
            "task_id": task.task_id,
            "acceptance_criteria": [
                {"ac_id": f"{task.task_id}-AC1", "text": f"{task.task_id} 交付完整且通过检查。"}
            ],
            "injected_faults": list(session.demo_faults.get(task.task_id, [])),
            "synthetic_context": True,
        }
    if is_integ_task(task.task_id):
        # L2 QA 与生产/审校同口径：联调 AC/需求面注入（pack 对无 req_id 的
        # SYS 不产这些面）。
        _enrich_integ_context(ctx, session, bundle)
    ctx.setdefault("attempt", 1)
    ctx.setdefault("injected_faults", list(session.demo_faults.get(task.task_id, [])))
    return ctx


def _l2_group_write_scope(session: SessionState, group_entry: Dict[str, Any]) -> List[str]:
    """Authoritative write-scope union for one package group (mirrors landing)."""
    task_ids = [str(t) for t in (group_entry.get("task_ids") or [])]
    policies = group_entry.get("item_policies")
    policies = policies if isinstance(policies, dict) else {}
    engine = getattr(getattr(session, "tech_profile", None), "engine_plugin_id", None)
    tasks = getattr(session, "tasks", None)
    tasks = tasks if isinstance(tasks, dict) else {}
    scopes: List[str] = []

    def _add(raw: Any) -> None:
        if isinstance(raw, str):
            text = raw.strip()
            if text:
                scopes.append(text)
        elif isinstance(raw, (list, tuple)):
            for item in raw:
                if isinstance(item, str) and item.strip():
                    scopes.append(item.strip())

    for tid in task_ids:
        policy = policies.get(tid) if isinstance(policies.get(tid), dict) else {}
        if str(policy.get("landing") or "none").lower() == "required":
            _add(f"game/data/landings/{tid.lower()}/")
        if is_integ_task(tid):
            _add(_integ_write_scope(engine))
            continue
        task = tasks.get(tid)
        if task is not None:
            raw_scope = policy.get("write_scope") or getattr(task, "writable_paths", None)
            _add(raw_scope)
        elif policy:
            _add(policy.get("write_scope") or policy.get("writable_paths"))
    return list(dict.fromkeys(scopes))


def _l2_package_changed_paths(artifacts: Dict[str, Dict[str, Any]]) -> List[str]:
    """Paths declared by this package's own artifacts (excludes managed outputs)."""
    changed: List[str] = []
    seen: set = set()
    for artifact in (artifacts or {}).values():
        if not isinstance(artifact, dict):
            continue
        for entry in artifact.get("files") or []:
            if not isinstance(entry, dict) or not entry.get("path"):
                continue
            path = str(entry["path"]).replace("\\", "/").strip()
            while path.startswith("./"):
                path = path[2:]
            path = path.lstrip("/")
            if path and path not in seen:
                seen.add(path)
                changed.append(path)
    return sorted(changed)


def _mark_report_finding_cross_scope(
    report_entry: Dict[str, Any], finding: Any, record: Dict[str, Any]
) -> None:
    """Annotate the serialized QA finding as non-blocking cross-scope audit."""
    findings = report_entry.get("findings")
    if not isinstance(findings, list):
        return
    target_ac = str(getattr(finding, "ac_id", "") or "")
    target_ev = str(getattr(finding, "evidence", "") or "")
    target_path = str(getattr(finding, "failing_symbol_or_path", "") or "")
    matched = False
    for fd in findings:
        if not isinstance(fd, dict) or fd.get("cross_scope_upstream"):
            continue
        if str(fd.get("result") or "").upper() != "FAIL":
            continue
        if (
            str(fd.get("ac_id") or "") == target_ac
            and str(fd.get("evidence") or "") == target_ev
            and str(fd.get("failing_symbol_or_path") or "") == target_path
        ):
            matched = True
        if not matched:
            continue
        fd["cross_scope_upstream"] = True
        fd["non_blocking_cross_scope"] = True
        fd["owner_group_id"] = record.get("owner_group_id")
        fd["failing_path"] = record.get("failing_path")
        if record.get("suspect_upstream_task_id"):
            fd["suspect_upstream_task_id"] = record["suspect_upstream_task_id"]
        return
    # Fallback: match by ac_id + failing path, then first unmarked FAIL AC.
    for fd in findings:
        if not isinstance(fd, dict) or fd.get("cross_scope_upstream"):
            continue
        if str(fd.get("result") or "").upper() != "FAIL":
            continue
        if (
            str(fd.get("ac_id") or "") == target_ac
            and str(fd.get("failing_symbol_or_path") or "") == target_path
        ):
            matched = True
            break
    if not matched:
        for fd in findings:
            if not isinstance(fd, dict) or fd.get("cross_scope_upstream"):
                continue
            if str(fd.get("result") or "").upper() != "FAIL":
                continue
            if str(fd.get("ac_id") or "") == target_ac:
                break
        else:
            return
    fd["cross_scope_upstream"] = True
    fd["non_blocking_cross_scope"] = True
    fd["owner_group_id"] = record.get("owner_group_id")
    fd["failing_path"] = record.get("failing_path")
    if record.get("suspect_upstream_task_id"):
        fd["suspect_upstream_task_id"] = record["suspect_upstream_task_id"]


def run_l2_group_reviews(
    session: SessionState,
    bundle: HandoffBundle,
    group_entry: Dict[str, Any],
    artifacts: Dict[str, Dict[str, Any]],
    workdir: Path,
    l1_reports: Dict[str, Any],
    *,
    is_mock_mode: bool,
    qa_config: Optional[Dict[str, Any]],
    extra_review_files: Optional[List[str]] = None,
    approved_scenarios: Optional[Dict[str, Any]] = None,
    published_plan: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Independent QA per delivered task (migrated from e8_receiver).

    Per-task model failures are isolated into ``errors`` so the caller can
    classify them machine-class (retryable) instead of rejecting the package.
    """
    l2_reports: Dict[str, Any] = {}
    l2_errors: Dict[str, Any] = {}
    req_defect_findings: List[Dict[str, Any]] = []
    l2_failures: List[str] = []
    cross_scope_upstream_findings: List[Dict[str, Any]] = []
    group_task_ids = {str(t) for t in (group_entry.get("task_ids") or [])}
    current_group_id = str(group_entry.get("group_id") or "")
    group_write_scope = _l2_group_write_scope(session, group_entry)
    package_changed_paths = _l2_package_changed_paths(artifacts)
    extra_review_set = {
        str(rel).replace("\\", "/").strip()
        for rel in (extra_review_files or [])
        if str(rel or "").strip()
    }
    review_scope = {
        "review_mode": "single_package",
        "group_id": current_group_id or None,
        "task_ids": sorted(group_task_ids),
        "write_scope": list(group_write_scope),
        "changed_paths": list(package_changed_paths),
        "readonly_managed_paths": sorted(extra_review_set - set(package_changed_paths)),
    }
    qa_final_checklists = _group_qa_final_rework_checklists(group_entry)
    for tid in sorted(str(t) for t in (group_entry.get("task_ids") or [])):
        task = session.tasks.get(tid)
        if task is None or tid not in artifacts:
            continue
        t_files = [str(f["path"]) for f in (artifacts[tid].get("files") or []) if isinstance(f, dict)]
        for rel in extra_review_files or []:
            norm_rel = str(rel).replace("\\", "/")
            if norm_rel and norm_rel not in t_files and (workdir / norm_rel).is_file():
                t_files.append(norm_rel)
        t_l1_data = l1_reports.get(tid)
        if not t_l1_data:
            continue
        try:
            t_ctx = _pack_context_safe(session, bundle, task, published_plan=published_plan)
            qa_final_checklist_text = _qa_final_rework_checklist_text(
                qa_final_checklists.get(tid)
            )
            if qa_final_checklist_text:
                t_ctx["qa_final_rework_checklist"] = qa_final_checklist_text
            l2_rep = run_level2_qa(
                task,
                t_ctx,
                Level1Report.model_validate(t_l1_data),
                bundle,
                workdir,
                changed_files=t_files,
                is_mock_mode=is_mock_mode,
                qa_config=qa_config or {},
                # 批准冻结场景集在场时，se_drive 覆盖缺口不归责生产者
                # （L2 程序化复核据此 + 确定性回放通过剔除该类 clause）。
                approved_scenarios_frozen=bool(approved_scenarios),
                review_scope=review_scope,
            )
        except Exception as exc:
            if isinstance(exc, OrchestratorError):
                error_code, message, details = exc.code, exc.message, exc.details
            else:
                error_code, message, details = "ERR_L2_QA_MODEL_FAILED", str(exc), {}
            error_entry = {
                "task_id": tid,
                "error_code": error_code,
                "error_type": type(exc).__name__,
                "message": message[:1000],
                "details": details if isinstance(details, dict) else {},
                "model": (qa_config or {}).get("model"),
                "check_id": "L2.QA",
            }
            l2_errors[tid] = error_entry
            l2_reports[tid] = {
                "decision": "ERROR",
                "reviewer_model": str((qa_config or {}).get("model") or "l2-qa"),
                "findings": [],
                "notes": f"L2 QA 模型调用失败：{message}",
                "error": error_entry,
            }
            logger.warning("total-merge L2 QA failed [task=%s]: %s", tid, message[:300])
            continue
        report_entry = {
            **l2_rep.model_dump(mode="json"),
            **{key: t_ctx[key] for key in ("acceptance_basis_sha256", "acceptance_contract_sha256")
               if key in t_ctx},
        }
        l2_reports[tid] = report_entry
        if l2_rep.decision != "PASS":
            # 只把 result=FAIL 的 finding 计为 failure（与 e8_receiver 同口径）。
            # grounding 复核把全部 clause 被反驳的 finding 转 PASS、evidence
            # 留剔除记录作审计；若不按 result 过滤，剔除记录本身会被当成
            # l2_failure 误杀整组（2026-12-21 TG-M05 SYS-002 现场）。
            failed_findings = [f for f in l2_rep.findings if f.result == "FAIL"]
            blocking_failed: List[Any] = []
            scoped_records: List[Dict[str, Any]] = []
            for finding in failed_findings:
                if finding.defect_type == "REQUIREMENT_DEFECT" or getattr(finding, "category", None) == "REQUIREMENT_DEFECT":
                    req_defect_findings.append(
                        {"task_id": tid, "finding": finding.model_dump(mode="json")}
                    )
                    continue
                classification = classify_single_package_l2_finding(
                    finding,
                    workdir=workdir,
                    group_write_scope=group_write_scope,
                    package_changed_paths=package_changed_paths,
                    group_task_ids=group_task_ids,
                    current_group_id=current_group_id or None,
                    published_plan=published_plan,
                )
                if classification.get("cross_scope_upstream"):
                    record = {
                        "task_id": tid,
                        **(classification.get("record") or {}),
                    }
                    cross_scope_upstream_findings.append(record)
                    scoped_records.append(record)
                    _mark_report_finding_cross_scope(report_entry, finding, record)
                    continue
                blocking_failed.append(finding)
            if not failed_findings:
                # decision=FAIL 却无 FAIL finding（模型判定不一致）：仍记一条
                # 通用 failure，不放行假绿。
                l2_failures.append(f"[{tid}] L2 QA 判定失败：{l2_rep.notes or l2_rep.decision}")
            for finding in blocking_failed:
                l2_failures.append(f"[{tid}] {finding.evidence or finding.fix_hint or finding.ac_id}")
            if scoped_records:
                report_entry["cross_scope_upstream_findings"] = scoped_records
                task_has_req_defect = any(
                    item.get("task_id") == tid for item in req_defect_findings
                )
                if blocking_failed or task_has_req_defect:
                    report_entry["blocking_decision"] = "FAIL"
                else:
                    # All QA FAIL findings for this task were cross-scope
                    # upstream observations: the effective single-package
                    # verdict is PASS while raw decision + findings stay in
                    # cross_scope_upstream_findings for audit.
                    report_entry["original_decision"] = l2_rep.decision
                    report_entry["decision"] = "PASS"
                    report_entry["blocking_decision"] = "PASS"
    return {
        "reports": l2_reports,
        "errors": l2_errors,
        "requirement_defects": req_defect_findings,
        "failures": l2_failures,
        "cross_scope_upstream_findings": cross_scope_upstream_findings,
    }


def _failure_from_error(exc: IntegrationError, outcome: VerifyOutcome) -> PackageFailure:
    evidence: Dict[str, Any] = dict(exc.evidence or {})
    evidence.setdefault("check_id", evidence.get("check_id") or exc.code)
    # Adjudication evidence: keep findings / failures / paths verbatim.
    if outcome.l1_reports and "l1" not in evidence and "l1_reports" not in evidence:
        evidence["l1_reports"] = outcome.l1_reports
    if outcome.l2_reports and "l2_reports" not in evidence:
        evidence["l2_reports"] = outcome.l2_reports
    if outcome.requirement_defects:
        evidence.setdefault("requirement_defects", outcome.requirement_defects)
    return PackageFailure(
        code=exc.code,
        detail=str(exc),
        evidence=evidence,
        retryable=exc.code in MACHINE_FAILURE_CODES,
        machine_failure=exc.code in MACHINE_FAILURE_CODES,
    )


_FAILED_FILE_TOKEN_RE = re.compile(
    r"(?P<path>(?:file:///)?(?:[A-Za-z]:[\\/]|/)?"
    r"(?:[A-Za-z0-9_.\-@+~]+[\\/])*"
    r"[A-Za-z0-9_.\-@+~]+\.(?:mjs|cjs|js|jsx|ts|tsx|gd|py|json|ya?ml|html?|"
    r"css|scss|sh|toml|godot|tscn|tres|vue|svelte|rs|java|cs|go|cpp|cc|c|h|hpp|rb|php|lua))"
    r"(?![A-Za-z0-9_\-]|\.[A-Za-z0-9])",
    re.IGNORECASE,
)
_INTERNAL_VERIFY_PATH_RE = re.compile(
    r"(?:file:///)?(?:[A-Za-z]:[\\/]|/)[^\s\"'<>]*?[\\/]verify_worktrees[\\/]"
    r"[^\s\"'<>/\\]+[\\/](?:[^\s\"'<>]*?[\\/])?candidate[\\/]",
    re.IGNORECASE,
)
_INTERNAL_PREFLIGHT_PATH_RE = re.compile(
    r"(?:file:///)?(?:[A-Za-z]:[\\/]|/)[^\s\"'<>]*?[\\/]integ-preflight-"
    r"[^\s\"'<>/\\]+[\\/](?:[^\s\"'<>]*?[\\/])?candidate[\\/]",
    re.IGNORECASE,
)


def sanitize_internal_build_paths(text: Any, workdir: Optional[Path] = None) -> str:
    """Strip platform-internal worktree paths from build/test output before feedback."""
    value = str(text or "")
    if not value:
        return value
    prefixes = []
    if workdir is not None:
        try:
            wd = Path(workdir)
            for raw in (wd.as_posix(), str(wd), str(wd).replace("\\", "/")):
                if raw:
                    prefixes.extend([raw, f"file:///{raw}", f"file://{raw}"])
        except Exception:
            prefixes = []
    for prefix in sorted(set(prefixes), key=len, reverse=True):
        value = value.replace(prefix + "/", "").replace(prefix + "\\", "").replace(prefix, "")
    value = _INTERNAL_VERIFY_PATH_RE.sub("", value)
    value = _INTERNAL_PREFLIGHT_PATH_RE.sub("", value)
    value = re.sub(r'(?:(?<=[\s"\'(\[])|^)/(?=game/)', "", value)
    return value


def _normalize_failed_path_token(raw: Any) -> str:
    text = unquote(str(raw or "").strip().strip("`'\"()[]{},"))
    text = text.replace("\\", "/")
    low = text.lower()
    if low.startswith("file:///"):
        text = unquote(text[8:])
    elif low.startswith("file://"):
        text = unquote(text[7:])
    text = re.sub(r"^[A-Za-z]:/", "", text)
    while text.startswith("./"):
        text = text[2:]
    text = text.lstrip("/")
    text = re.sub(r"/{2,}", "/", text)
    return text.strip()


def match_failed_candidate_path(raw: Any, candidate_paths: Sequence[str]) -> Optional[str]:
    """Match one raw output path to a candidate artifact path; null when ambiguous/unknown."""
    normalized = _normalize_failed_path_token(raw)
    if not normalized:
        return None
    known: List[str] = []
    for path in candidate_paths or []:
        norm = _normalize_failed_path_token(path)
        if norm and norm not in known:
            known.append(norm)
    known_set = set(known)
    if normalized in known_set:
        return normalized
    hits: List[str] = []
    for path in known:
        path_no_game = path[5:] if path.startswith("game/") else None
        if (
            normalized.endswith("/" + path)
            or (path_no_game and (
                normalized == path_no_game
                or normalized.endswith("/" + path_no_game)
            ))
        ):
            hits.append(path)
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        longest = max(len(hit) for hit in hits)
        unique_longest = [hit for hit in hits if len(hit) == longest]
        if len(unique_longest) == 1:
            return unique_longest[0]
        return None
    if "/" not in normalized:
        base_hits = [path for path in known if path.rsplit("/", 1)[-1] == normalized]
        if len(base_hits) == 1:
            return base_hits[0]
    return None


_JSON_PASS_ENTRY_RE = re.compile(
    r'\{[^{}]*"(?:passed)"\s*:\s*true[^{}]*\}|'
    r'\{[^{}]*"status"\s*:\s*"passed"[^{}]*\}',
    re.IGNORECASE,
)
_PASS_LINE_PATTERNS = (
    re.compile(r"^\s*ok\s+\d+\b", re.IGNORECASE),
    re.compile(r"\[passed\]", re.IGNORECASE),
    re.compile(r"[✓✔]"),
    re.compile(r'"passed"\s*:\s*true', re.IGNORECASE),
    re.compile(r'"status"\s*:\s*"passed"', re.IGNORECASE),
    re.compile(r"^\s*PASS(?:ED)?\b"),
)
_FAILURE_LINE_RE = re.compile(
    r"(?:"
    r"\bnot ok\b|\bfailed\b|\bfailure\b|\bfail\b|\bfailures?\b|"
    r"\berrors?\b|\bstderr\b|\bexception\b|\btraceback\b|\bassert(?:ion)?\b|"
    r"parse error|script error|✖|失败|错误|"
    r"(?:^|\s)at\s+(?:file:///|[A-Za-z]:[\\/]|/|\.{1,2}/|[^ \t]+[/.])|"
    r'^\s*File\s+"'
    r")",
    re.IGNORECASE,
)


def _add_candidate_match(
    raw: Any, candidate_paths: Sequence[str], found: List[str]
) -> None:
    token = str(raw or "").strip()
    if not token:
        return
    if token.lower().startswith("res://"):
        token = "game/" + token[6:]
    mapped = match_failed_candidate_path(token, candidate_paths)
    if mapped and mapped not in found:
        found.append(mapped)


def _scan_text_for_candidate_paths(
    text: Any, candidate_paths: Sequence[str], found: List[str]
) -> None:
    scan = re.sub(r"res://", "game/", str(text or ""), flags=re.IGNORECASE)
    for match in _FAILED_FILE_TOKEN_RE.finditer(scan):
        mapped = match_failed_candidate_path(match.group("path"), candidate_paths)
        if mapped and mapped not in found:
            found.append(mapped)


def _iter_json_dict_spans(text: str) -> List[Tuple[Dict[str, Any], int, int]]:
    """Find top-level JSON objects embedded in arbitrary test/build output."""
    spans: List[Tuple[Dict[str, Any], int, int]] = []
    decoder = json.JSONDecoder()
    idx = 0
    attempts = 0
    length = len(text)
    while idx < length and attempts < 4000:
        pos = text.find("{", idx)
        if pos < 0:
            break
        attempts += 1
        try:
            obj, end = decoder.raw_decode(text, pos)
        except ValueError:
            idx = pos + 1
            continue
        if isinstance(obj, dict):
            spans.append((obj, pos, end))
            idx = max(end, pos + 1)
        else:
            idx = pos + 1
    return spans


def _collect_structured_failed_paths(
    node: Any,
    candidate_paths: Sequence[str],
    found: List[str],
    depth: int = 0,
) -> None:
    if depth > 4:
        return
    if isinstance(node, dict):
        looks_like_test_payload = any(
            key in node for key in ("test_results", "results", "errors", "passed")
        )
        if looks_like_test_payload:
            test_results = node.get("test_results")
            if isinstance(test_results, list):
                for item in test_results:
                    if isinstance(item, dict) and item.get("passed") is False:
                        _add_candidate_match(
                            item.get("file") or item.get("path"), candidate_paths, found
                        )
            results = node.get("results")
            if isinstance(results, list):
                for item in results:
                    if not isinstance(item, dict):
                        continue
                    status = str(item.get("status") or "").strip().lower()
                    if status and status != "passed":
                        _add_candidate_match(
                            item.get("path") or item.get("file"), candidate_paths, found
                        )
            errors = node.get("errors")
            if isinstance(errors, list):
                for item in errors:
                    if isinstance(item, str):
                        _scan_text_for_candidate_paths(item, candidate_paths, found)
                    elif isinstance(item, dict):
                        _scan_text_for_candidate_paths(
                            json.dumps(item, ensure_ascii=False), candidate_paths, found
                        )
            elif isinstance(errors, str):
                _scan_text_for_candidate_paths(errors, candidate_paths, found)
        for value in node.values():
            if isinstance(value, (dict, list)):
                _collect_structured_failed_paths(value, candidate_paths, found, depth + 1)
    elif isinstance(node, list):
        for item in node:
            if isinstance(item, (dict, list)):
                _collect_structured_failed_paths(item, candidate_paths, found, depth + 1)


def _blank_span(text: str, start: int, end: int) -> str:
    removed = text[start:end]
    return "".join("\n" if ch == "\n" else " " for ch in removed)


def _strip_json_array_field(text: str, field_name: str) -> str:
    """Remove a JSON ``"<field_name>": [...]`` block (balanced brackets)."""
    pattern = re.compile(r'"%s"\s*:\s*\[' % re.escape(field_name), re.IGNORECASE)
    out: List[str] = []
    pos = 0
    for match in pattern.finditer(text):
        if match.start() < pos:
            continue
        out.append(text[pos:match.start()])
        idx = match.end()
        depth = 1
        in_string = False
        escaped = False
        while idx < len(text) and depth > 0:
            ch = text[idx]
            if in_string:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_string = False
            else:
                if ch == '"':
                    in_string = True
                elif ch == "[":
                    depth += 1
                elif ch == "]":
                    depth -= 1
            idx += 1
        block = _blank_span(text, match.start(), idx)
        out.append(block)
        pos = idx
    out.append(text[pos:])
    return "".join(out)


def extract_failed_candidate_files(
    output_text: Any, candidate_paths: Sequence[str]
) -> List[str]:
    """Extract candidate file paths referenced by Node/pytest/Godot/generic build output.

    Two-stage parser (item 45 / 2e):

    1. Structured JSON first: only ``test_results`` entries with
       ``passed is False`` and Godot ``results`` entries with
       ``status != "passed"`` (plus ``errors`` stacks) may contribute candidate
       paths; ``passed: true`` entries are never collected.
    2. Fallback text scan: strip JSON test_results/results blocks and explicit
       PASS lines, then scan only failure blocks (``not ok`` / ``FAILED`` /
       ``Error:`` / stack ``at ...``) for candidate paths.

    Fail-safe: unknown/ambiguous/non-candidate failures return an empty list.
    """
    text = str(output_text or "")
    if not text.strip():
        return []
    spans = _iter_json_dict_spans(text)
    structured: List[str] = []
    for obj, _start, _end in spans:
        _collect_structured_failed_paths(obj, candidate_paths, structured, depth=0)
    if structured:
        return structured

    residual = text
    # Blank parsed JSON payloads so pass entries cannot leak into the fallback.
    for _obj, start, end in sorted(spans, key=lambda item: item[1], reverse=True):
        residual = (
            residual[:start]
            + _blank_span(residual, start, end)
            + residual[end:]
        )
    # Also drop structurally truncated JSON arrays (unparseable payloads).
    for field in ("test_results", "results"):
        residual = _strip_json_array_field(residual, field)
    residual = _JSON_PASS_ENTRY_RE.sub(" ", residual)

    found: List[str] = []
    for line in residual.splitlines():
        if not line.strip():
            continue
        if any(pattern.search(line) for pattern in _PASS_LINE_PATTERNS):
            continue
        if not _FAILURE_LINE_RE.search(line):
            continue
        _scan_text_for_candidate_paths(line, candidate_paths, found)
    return found


def _preflight_candidate_files_digest(artifacts: Dict[str, Any]) -> Dict[str, Dict[str, str]]:
    digest: Dict[str, Dict[str, str]] = {}
    if not isinstance(artifacts, dict):
        return digest
    for tid, artifact in sorted(artifacts.items()):
        if not isinstance(artifact, dict):
            continue
        mapping: Dict[str, str] = {}
        for entry in artifact.get("files") or []:
            if isinstance(entry, dict) and entry.get("path"):
                mapping[str(entry["path"])] = str(entry.get("sha256") or "")
        digest[str(tid)] = mapping
    return digest


def _preflight_build_smoke_key(
    base: str,
    group_entry: Optional[Dict[str, Any]],
    artifacts: Dict[str, Any],
    session: SessionState,
    published_plan: Optional[Dict[str, Any]],
    remove_paths: Optional[Sequence[str]] = None,
) -> str:
    harness = getattr(getattr(session, "tech_profile", None), "runtime_harness", None) or {}
    scenarios: Dict[str, str] = {}
    if isinstance(published_plan, dict):
        try:
            from se_contracts.release_plan import approved_scenario_files

            files = approved_scenario_files(published_plan)
            if isinstance(files, dict):
                scenarios = {
                    str(rel): str(
                        (entry or {}).get("sha256")
                        if isinstance(entry, dict)
                        else (entry or "")
                    )
                    for rel, entry in files.items()
                }
        except Exception:
            scenarios = {}
    return stable_json_sha256(
        {
            "schema": _PREFLIGHT_BUILD_SMOKE_SCHEMA,
            "base": str(base or ""),
            "group_id": str((group_entry or {}).get("group_id") or ""),
            "candidate_files": _preflight_candidate_files_digest(artifacts),
            "build": str(harness.get("build") or "").strip(),
            "smoke": str(harness.get("smoke") or harness.get("unit_test") or "").strip(),
            "engine": str(
                getattr(getattr(session, "tech_profile", None), "engine_plugin_id", "")
                or ""
            ).strip().lower(),
            "scenario_sha256": stable_json_sha256(scenarios),
            "remove_paths": sorted(
                str(path).replace("\\", "/")
                for path in (remove_paths or [])
                if str(path or "").strip()
            ),
        }
    )


def _reusable_preflight_build_smoke(
    artifacts: Dict[str, Any],
    base: str,
    session: SessionState,
    group_entry: Optional[Dict[str, Any]],
    published_plan: Optional[Dict[str, Any]],
    remove_paths: Optional[Sequence[str]] = None,
) -> Optional[Dict[str, Any]]:
    """Return verified preflight evidence only when candidate/base/config all match."""
    if not isinstance(artifacts, dict):
        return None
    expected_key = _preflight_build_smoke_key(
        base, group_entry, artifacts, session, published_plan, remove_paths
    )
    for artifact in artifacts.values():
        if not isinstance(artifact, dict):
            continue
        checks = artifact.get("checks")
        if not isinstance(checks, list):
            continue
        for check in reversed(checks):
            if not isinstance(check, dict):
                continue
            cid = str(check.get("check_id") or "").strip().upper()
            if cid not in {PREFLIGHT_BUILD_SMOKE_CHECK_ID.upper(), "INTEG.BUILD.SMOKE"}:
                continue
            if str(check.get("result") or "").strip().upper() != "PASS":
                continue
            evidence = check.get("evidence")
            if not isinstance(evidence, dict):
                continue
            if str(evidence.get("schema") or "") != _PREFLIGHT_BUILD_SMOKE_SCHEMA:
                continue
            if str(evidence.get("preflight_key") or "") != expected_key:
                continue
            if str(evidence.get("integration_base") or "") != str(base or ""):
                continue
            build_smoke = evidence.get("build_smoke")
            if not isinstance(build_smoke, dict):
                continue
            if str(build_smoke.get("result") or "").strip().upper() != "PASS":
                continue
            if evidence.get("overwritten_files"):
                continue
            return copy.deepcopy(evidence)
    return None


def run_integ_preflight_build_smoke(
    manager: WorkspaceManager,
    git: GitSandbox,
    verify_root: Path,
    session: SessionState,
    bundle: HandoffBundle,
    *,
    group_entry: Dict[str, Any],
    artifacts: Dict[str, Any],
    blob_store: Optional[ArtifactBlobStore] = None,
    published_plan: Optional[Dict[str, Any]] = None,
    attempt: int = 1,
    remove_paths: Optional[Sequence[str]] = None,
) -> Optional[Dict[str, Any]]:
    """Run the total-merger INTEG.BUILD.SMOKE helper before APPROVED/candidate_ready.

    Uses the exact same ``WorkspaceManager.run_build_and_smoke`` execution path
    (build + smoke commands, log archive, exit-code evidence, overwrite guard)
    on an isolated worktree of total clean HEAD overlaid with the candidate.
    The returned check evidence is keyed by base commit + candidate file
    digests + build/smoke commands + scenario digest so total merge can safely
    reuse it as depth defense instead of rerunning identical commands.
    """
    group_id = str((group_entry or {}).get("group_id") or "")
    base = clean_head(git)
    verify_root = Path(verify_root)
    verify_root.mkdir(parents=True, exist_ok=True)
    files_digest = _preflight_candidate_files_digest(artifacts)
    key = _preflight_build_smoke_key(
        base, group_entry, artifacts, session, published_plan, remove_paths
    )
    with TemporaryDirectory(
        prefix="integ-preflight-", dir=verify_root, ignore_cleanup_errors=True
    ) as temp:
        workdir = Path(temp) / "candidate"
        if not git.create_worktree(workdir, base):
            raise IntegrationError(
                ERR_WORKTREE_CREATE,
                "无法创建 INTEG 预检隔离工作树。",
                {"group_id": group_id, "integration_base": base},
            )
        try:
            removed: List[str] = []
            for raw_rel in remove_paths or []:
                rel = str(raw_rel or "").replace("\\", "/")
                if not rel or rel.startswith("/") or ".." in rel.split("/"):
                    continue
                target = workdir / rel
                if target.is_file() and not target.is_symlink():
                    target.unlink()
                    removed.append(rel)
            replay_cmd = (
                getattr(getattr(session, "tech_profile", None), "runtime_harness", None)
                or {}
            ).get("scenario_replay", "")
            refresh_authoritative_replay_harness(workdir, replay_cmd)
            refresh_managed_scaffold_files(
                workdir, initial_state=derive_scaffold_initial_state(session)
            )
            approved_scenarios = None
            if isinstance(published_plan, dict):
                from se_contracts.release_plan import approved_scenario_files

                approved_scenarios = approved_scenario_files(published_plan)
            if approved_scenarios:
                from se_contracts.release_plan import stage_approved_scenarios

                scope = approved_scenario_scope(
                    workdir, session, group_entry, approved_scenarios
                )
                try:
                    stage_approved_scenarios(
                        workdir, approved_scenarios, scope["req_ids"], replace_stale=True
                    )
                except OrchestratorError as exc:
                    raise IntegrationError(
                        "INTEG_PREFLIGHT_SCENARIO",
                        exc.message,
                        {
                            "check_id": PREFLIGHT_BUILD_SMOKE_CHECK_ID,
                            **(exc.details or {}),
                        },
                    ) from exc
            expected_candidate: Dict[str, str] = {}
            policies = (group_entry or {}).get("item_policies") or {}
            engine = getattr(getattr(session, "tech_profile", None), "engine_plugin_id", None)
            for tid, artifact in sorted(artifacts.items()):
                if not isinstance(artifact, dict):
                    continue
                task = session.tasks.get(tid)
                policy = policies.get(tid) or {}
                if task is not None and is_integ_task(tid):
                    scope_paths = _integ_write_scope(engine)
                elif task is not None:
                    scope_paths = list(policy.get("write_scope") or task.writable_paths)
                else:
                    scope_paths = list(policy.get("write_scope") or _integ_write_scope(engine))
                for entry in artifact.get("files") or []:
                    if (
                        not isinstance(entry, dict)
                        or not entry.get("path")
                        or not entry.get("sha256")
                    ):
                        raise IntegrationError(
                            "E8_ARTIFACT_INVALID",
                            f"交付项 {tid} 文件条目缺少 path/sha256。",
                            {"task_id": tid, "check_id": PREFLIGHT_BUILD_SMOKE_CHECK_ID},
                        )
                    raw = _decode_file_bytes(entry, blob_store)
                    rel = str(entry["path"])
                    target = _checked_target(workdir, rel, scope_paths)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(raw)
                    actual = compute_file_sha256(target)
                    if actual != str(entry["sha256"]):
                        raise IntegrationError(
                            "FILE_DIGEST",
                            f"导入文件摘要不符：{rel}",
                            {
                                "path": rel,
                                "task_id": tid,
                                "check_id": PREFLIGHT_BUILD_SMOKE_CHECK_ID,
                            },
                        )
                    expected_candidate[rel] = actual
            manager.regenerate_shared_generated_files(session, workspace=workdir)
            bs_attempt = max(
                1,
                int(
                    (group_entry or {}).get("rework_generation")
                    or (group_entry or {}).get("attempt")
                    or attempt
                    or 1
                ),
            )
            bs_ok, bs_rec, bs_log = manager.run_build_and_smoke(
                session,
                target_dir=workdir,
                stage="INTEG_PREFLIGHT",
                target_id=group_id,
                attempt=bs_attempt,
                is_mock_mode=False,
                force_run=True,
                integration_base=base,
                require_both=True,
                smoke_req_ids=group_smoke_req_ids(session, group_entry),
            )
            overwritten: List[Any] = []
            guard_error = ""
            try:
                _guard_candidate_files_after_build(workdir, expected_candidate, {})
            except IntegrationError as exc:
                ev = dict(exc.evidence or {})
                overwritten = list(ev.get("overwritten_files") or [])
                guard_error = str(exc)
            bs_dump = bs_rec.model_dump(mode="json")
            bs_dump.setdefault("detail", str(bs_rec.evidence.get("note") or bs_rec.result))
            bs_dump.setdefault("evidence", dict(bs_rec.evidence))
            if isinstance(bs_dump.get("detail"), str):
                bs_dump["detail"] = sanitize_internal_build_paths(bs_dump["detail"], workdir)
            if isinstance(bs_dump.get("evidence"), dict):
                for field_name in ("error", "stdout", "stderr"):
                    if isinstance(bs_dump["evidence"].get(field_name), str):
                        bs_dump["evidence"][field_name] = sanitize_internal_build_paths(
                            bs_dump["evidence"][field_name], workdir
                        )
            ok = bool(bs_ok) and not guard_error
            err_text = ""
            if not bs_ok:
                err_text = str(
                    bs_rec.evidence.get("error") or bs_rec.detail or bs_rec.result or ""
                ).strip()
            err_text = sanitize_internal_build_paths(err_text, workdir)
            if guard_error:
                guard_error = sanitize_internal_build_paths(guard_error, workdir)
                err_text = (err_text + "；" if err_text else "") + guard_error
            detail = (
                "INTEG 联调期 build+smoke 预检通过（与总合流 INTEG.BUILD.SMOKE 同源共享 helper）"
                if ok
                else f"INTEG 联调期 build+smoke 预检失败：{err_text or '构建/测试失败'}"
            )
            candidate_paths = sorted(
                {
                    path
                    for files in files_digest.values()
                    for path in files
                }
            )
            failure_text = "\n".join(
                [
                    str(detail or ""),
                    str((bs_dump.get("evidence") or {}).get("error") or ""),
                    str((bs_dump.get("evidence") or {}).get("stdout") or ""),
                    str((bs_dump.get("evidence") or {}).get("stderr") or ""),
                    str(guard_error or ""),
                ]
            )
            failed_files = (
                []
                if ok
                else extract_failed_candidate_files(failure_text, candidate_paths)
            )
            evidence = {
                "schema": _PREFLIGHT_BUILD_SMOKE_SCHEMA,
                "preflight_key": key,
                "integration_base": base,
                "candidate_files": files_digest,
                "files": list(failed_files),
                "failed_files": list(failed_files),
                "target_files": list(failed_files),
                "build_smoke": bs_dump,
                "build_smoke_log_path": bs_log,
                "build_and_smoke_commands": dict(
                    bs_rec.evidence.get("build_and_smoke_commands") or {}
                ),
                **({"remove_paths": removed} if removed else {}),
                **({"overwritten_files": overwritten} if overwritten else {}),
            }
            check = {
                "check_id": PREFLIGHT_BUILD_SMOKE_CHECK_ID,
                "result": "PASS" if ok else "FAIL",
                "detail": detail,
                "evidence": evidence,
                "files": list(failed_files),
                "target_files": list(failed_files),
            }
            return {
                "ok": ok,
                "check": check,
                "build_smoke": bs_dump,
                "log_path": bs_log,
                "base": base,
                "preflight_key": key,
            }
        except IntegrationError as exc:
            if exc.code == ERR_WORKTREE_CREATE:
                raise
            ev = dict(exc.evidence or {})
            for ev_key, value in list(ev.items()):
                if isinstance(value, str):
                    ev[ev_key] = sanitize_internal_build_paths(value)
            detail = sanitize_internal_build_paths(
                f"INTEG 联调期 build+smoke 预检失败：{exc}"
            )
            candidate_paths = sorted(
                {path for files in files_digest.values() for path in files}
            )
            failed_files = extract_failed_candidate_files(
                detail + "\n" + json.dumps(ev, ensure_ascii=False), candidate_paths
            )
            evidence = {
                "schema": _PREFLIGHT_BUILD_SMOKE_SCHEMA,
                "preflight_key": key,
                "integration_base": base,
                "candidate_files": files_digest,
                "files": list(failed_files),
                "failed_files": list(failed_files),
                "target_files": list(failed_files),
                "error": detail,
                **ev,
            }
            return {
                "ok": False,
                "check": {
                    "check_id": PREFLIGHT_BUILD_SMOKE_CHECK_ID,
                    "result": "FAIL",
                    "detail": detail,
                    "evidence": evidence,
                    "files": list(failed_files),
                    "target_files": list(failed_files),
                },
                "build_smoke": None,
                "log_path": None,
                "base": base,
            }
        finally:
            git.remove_worktree(workdir)


def verify_package(
    manager: WorkspaceManager,
    git: GitSandbox,
    verify_root: Path,
    session: SessionState,
    bundle: HandoffBundle,
    *,
    group_entry: Dict[str, Any],
    artifacts: Dict[str, Dict[str, Any]],
    package_sha256: str,
    candidate_id: Optional[str] = None,
    qa_config: Optional[Dict[str, Any]] = None,
    blob_store: Optional[ArtifactBlobStore] = None,
    manifest_payload: Optional[Dict[str, Any]] = None,
    remove_paths: Optional[Sequence[str]] = None,
    synthetic_context: bool = False,
    approved_scenarios: Optional[Dict[str, Any]] = None,
    published_plan: Optional[Dict[str, Any]] = None,
) -> VerifyOutcome:
    """Land one package on an isolated worktree of total head and verify it.

    Returns TECH_ACCEPTED (candidate commit pinned at the deterministic ref,
    total head untouched -- fast-forward is publish_candidate's job),
    TECH_REJECTED, or SUSPENDED_REQ_DEFECT. Raises IntegrationError only for
    machine-class failures.
    """
    group_id = str(group_entry.get("group_id") or "")
    group_kind = str(group_entry.get("group_kind") or "production").lower()
    gdd_ref = str(group_entry.get("gdd_ref") or "")
    is_mock = is_mock_qa_config(qa_config)
    outcome = VerifyOutcome(
        verdict="TECH_REJECTED",
        verification_mode="mock" if is_mock else "real",
        synthetic_context=synthetic_context,
    )
    base = clean_head(git)  # PROJECT_DIRTY / GIT_ERROR are machine-class
    outcome.integration_base = base
    verify_root.mkdir(parents=True, exist_ok=True)
    # Windows 上 Godot 退出后 .godot/editor 偶发文件句柄滞后释放，触发 WinError 145；
    # 忽略临时目录收尾清理误差，避免把已完成的校验/QA 结果误打成机器异常 OSError。
    with TemporaryDirectory(prefix="total-cand-", dir=verify_root, ignore_cleanup_errors=True) as temp:
        workdir = Path(temp) / "candidate"
        if not git.create_worktree(workdir, base):
            raise IntegrationError(
                ERR_WORKTREE_CREATE, "无法创建基于总工程 HEAD 的隔离候选工作树。",
                {"group_id": group_id, "integration_base": base},
            )
        try:
            _verify_in_worktree(
                manager, git, workdir, base, session, bundle,
                group_entry=group_entry, artifacts=artifacts,
                package_sha256=package_sha256, candidate_id=candidate_id,
                qa_config=qa_config, blob_store=blob_store,
                manifest_payload=manifest_payload, remove_paths=remove_paths,
                is_mock=is_mock, outcome=outcome,
                approved_scenarios=approved_scenarios,
                published_plan=published_plan,
            )
        except IntegrationError as exc:
            if exc.code in MACHINE_FAILURE_CODES:
                raise
            outcome.verdict = "TECH_REJECTED"
            outcome.failure = _failure_from_error(exc, outcome)
            outcome.verification.append(
                {
                    "check_id": str((exc.evidence or {}).get("check_id") or exc.code),
                    "result": "FAIL",
                    "detail": str(exc),
                    "evidence": dict(exc.evidence or {}),
                }
            )
        except OrchestratorError as exc:
            # Engine-plugin / IO style orchestrator errors are machine-class;
            # anything else is reported in-band as an artifact rejection.
            if "PLUGIN" in exc.code or "IO" in exc.code:
                raise IntegrationError(
                    "INTEG_IO", exc.message,
                    {"orchestrator_code": exc.code, **(exc.details or {})},
                ) from exc
            outcome.verdict = "TECH_REJECTED"
            outcome.failure = PackageFailure(
                code=exc.code, detail=exc.message,
                evidence={"check_id": exc.code, **(exc.details or {})},
            )
            outcome.verification.append(
                {"check_id": exc.code, "result": "FAIL", "detail": exc.message,
                 "evidence": dict(exc.details or {})}
            )
        finally:
            git.remove_worktree(workdir)
    return outcome


_PLATFORM_MANAGED_RUNTIME_RELS = (
    "game/tools/rule_runtime.mjs",
    "game/tools/rule_runtime.gd",
    "game/src/platform/rule_runtime.mjs",
    "game/src/platform/html5_media_runtime.mjs",
)
_PLATFORM_MANAGED_PATH_PREFIXES = ("game/src/platform/",)


def _register_managed_file(
    workdir: Path,
    rel: str,
    expected_files: Dict[str, str],
    managed_outputs: Dict[str, str],
) -> None:
    fp = workdir / rel
    if fp.is_file() and not fp.is_symlink():
        sha = compute_file_sha256(fp)
        expected_files[rel] = sha
        managed_outputs[rel] = sha


def _normalize_rel_path(rel: Any) -> str:
    return str(rel or "").replace("\\", "/").lstrip("./")


def _is_platform_managed_path(rel: Any) -> bool:
    norm = _normalize_rel_path(rel)
    return norm in {_normalize_rel_path(p) for p in _PLATFORM_MANAGED_RUNTIME_RELS} or any(
        norm.startswith(prefix) for prefix in _PLATFORM_MANAGED_PATH_PREFIXES
    )


def _guard_candidate_files_after_build(
    workdir: Path,
    expected_files: Dict[str, str],
    managed_outputs: Dict[str, str],
) -> None:
    """Fail fast if the build step mutated/removed any non-managed candidate file."""
    managed_rel = {_normalize_rel_path(rel) for rel in managed_outputs}
    overwritten: List[Dict[str, Any]] = []
    for rel, expected_sha in sorted(expected_files.items()):
        norm = _normalize_rel_path(rel)
        if norm in managed_rel or _is_platform_managed_path(rel):
            continue
        target = workdir / rel
        actual_sha = (
            compute_file_sha256(target)
            if target.is_file() and not target.is_symlink()
            else None
        )
        if actual_sha != expected_sha:
            overwritten.append({
                "path": rel,
                "expected_sha256": expected_sha,
                "actual_sha256": actual_sha,
            })
    if not overwritten:
        return
    path_list = "、".join(str(item["path"]) for item in overwritten[:8])
    diff_lines = "；".join(
        f"{item['path']} 期望 sha256={item['expected_sha256']}，构建后={item['actual_sha256'] or '文件缺失'}"
        for item in overwritten[:8]
    )
    raise IntegrationError(
        "E8_BUILD_OVERWROTE_CANDIDATE",
        "构建步骤覆写了任务提交的候选文件："
        f"{path_list}。原因：构建脚本覆写了任务提交的候选文件，建议检查构建脚本与源码/构建产物归属。"
        f"哈希差异：{diff_lines}。",
        {"stage": "build_smoke", "overwritten_files": overwritten},
    )


def _cleanup_build_artifacts(
    workdir: Path,
    expected_files: Dict[str, str],
    managed_outputs: Dict[str, str],
) -> None:
    """Remove unmanaged build/dependency caches before ``git add -A``."""
    declared = {
        _normalize_rel_path(rel) for rel in (*expected_files.keys(), *managed_outputs.keys())
    }
    for rel_dir in ("game/node_modules", "node_modules"):
        prefix = rel_dir + "/"
        if any(path == rel_dir or path.startswith(prefix) for path in declared):
            continue
        target = workdir / rel_dir
        if target.is_symlink():
            target.unlink(missing_ok=True)
        elif target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
    lock_rel = "game/package-lock.json"
    if lock_rel not in declared:
        lock_path = workdir / lock_rel
        if lock_path.is_file() or lock_path.is_symlink():
            lock_path.unlink(missing_ok=True)


def _verify_in_worktree(
    manager: WorkspaceManager,
    git: GitSandbox,
    workdir: Path,
    base: str,
    session: SessionState,
    bundle: HandoffBundle,
    *,
    group_entry: Dict[str, Any],
    artifacts: Dict[str, Dict[str, Any]],
    package_sha256: str,
    candidate_id: Optional[str],
    qa_config: Optional[Dict[str, Any]],
    blob_store: Optional[ArtifactBlobStore],
    manifest_payload: Optional[Dict[str, Any]],
    remove_paths: Optional[Sequence[str]],
    is_mock: bool,
    outcome: VerifyOutcome,
    approved_scenarios: Optional[Dict[str, Any]] = None,
    published_plan: Optional[Dict[str, Any]] = None,
) -> None:
    group_id = str(group_entry.get("group_id") or "")
    group_kind = str(group_entry.get("group_kind") or "production").lower()
    gdd_ref = str(group_entry.get("gdd_ref") or "")
    imported_paths: List[str] = []
    expected_files: Dict[str, str] = {}
    managed_outputs: Dict[str, str] = {}
    l1_failures: List[str] = []

    # 0. Revision replacement: drop the superseded package's exclusive files
    #    before landing the new ones (never rewrite history, scheme §5.3).
    removed: List[str] = []
    for rel in remove_paths or []:
        rel = str(rel).replace("\\", "/")
        if not rel or rel.startswith("/") or ".." in rel.split("/"):
            continue
        target = workdir / rel
        if target.is_file() and not target.is_symlink():
            target.unlink()
            removed.append(rel)
    if removed:
        outcome.verification.append(
            {"check_id": "TOTAL.REVISION.REMOVE", "result": "PASS",
             "detail": f"删除旧包独有文件 {len(removed)} 个",
             "evidence": {"removed_paths": removed}}
        )

    # 1. Refresh authoritative replay template (bootstrap + production alike).
    refreshed = refresh_authoritative_replay_harness(
        workdir, (getattr(session.tech_profile, "runtime_harness", None) or {}).get("scenario_replay", "")
    )
    if refreshed:
        refreshed_path = workdir / refreshed
        _register_managed_file(workdir, refreshed, expected_files, managed_outputs)
        for sibling_name in ("rule_runtime.mjs", "rule_runtime.gd"):
            sibling_fp = refreshed_path.with_name(sibling_name)
            if sibling_fp.is_file() and not sibling_fp.is_symlink():
                sibling_rel = sibling_fp.relative_to(workdir).as_posix()
                _register_managed_file(workdir, sibling_rel, expected_files, managed_outputs)
    # 1b. 框架受管文件保护刷新（所有组别生效）：旧版 tests/replay.test.mjs /
    # tools/build.mjs 命中已知历史模板哈希时刷新为当前权威模板并纳入受管输出，
    # 使既有项目在下一次总合流即受益；AI/用户改写过的文件绝不覆盖。
    for scaffold_rel in refresh_managed_scaffold_files(
        workdir,
        initial_state=derive_scaffold_initial_state(session),
    ):
        _register_managed_file(workdir, scaffold_rel, expected_files, managed_outputs)

    # 2. Task-set + bindings validation.
    policies = group_entry.get("item_policies") or {}
    expected_ids = {str(t) for t in (group_entry.get("task_ids") or [])}
    landing_sources: Dict[str, str] = {}
    for source_tid, policy in policies.items():
        if str((policy or {}).get("landing") or "none").lower() == "required":
            landing_id = f"SYS-LND-{source_tid}"
            expected_ids.add(landing_id)
            landing_sources[landing_id] = str(source_tid)
    for artifact_id in artifacts:
        if str(artifact_id).startswith("SYS-LND-"):
            source = str(artifact_id)[len("SYS-LND-"):]
            if source in expected_ids and str(artifact_id) not in expected_ids:
                expected_ids.add(str(artifact_id))
                landing_sources[str(artifact_id)] = source
    if not expected_ids:
        expected_ids = set(artifacts)
    actual_ids = set(artifacts)
    if actual_ids != expected_ids:
        raise IntegrationError(
            "E8_TASK_SET_MISMATCH",
            "交付项集合与派单授权不一致。",
            {
                "missing": sorted(expected_ids - actual_ids),
                "extra": sorted(actual_ids - expected_ids),
                "check_id": "PACKAGE.TASK_SET",
            },
        )
    _validate_bindings(artifacts, group_entry)

    # 2b. Lock independent QA scenarios for SYS tasks (managed outputs).
    scenario_scope: Optional[Dict[str, Any]] = None
    if approved_scenarios is None:
        authored_scenarios = _ensure_scenarios(
            workdir, session, bundle, group_entry, is_mock=is_mock, qa_config=qa_config)
    else:
        from se_contracts.release_plan import stage_approved_scenarios
        # P0-2 按组作用域收窄：只注入本组 SYS / INTEG 已合入依赖的已批准
        # 场景，外加替换树中已存在的过期场景文件；不新增无关场景。
        # bootstrap 等无 SYS 组作用域为空 => 不注入（定义语义，见
        # approved_scenario_scope），场景随所属 SYS 组进入总工程。
        scenario_scope = approved_scenario_scope(
            workdir, session, group_entry, approved_scenarios)
        authored_scenarios = stage_approved_scenarios(
            workdir, approved_scenarios, scenario_scope["req_ids"],
            replace_stale=True)
    for rel in authored_scenarios:
        fp = workdir / rel
        if fp.is_file():
            sha = compute_file_sha256(fp)
            expected_files[rel] = sha
            managed_outputs[rel] = sha
    if authored_scenarios or scenario_scope is not None:
        evidence: Dict[str, Any] = {"scenario_files": authored_scenarios}
        if scenario_scope is not None:
            evidence.update({
                "scoped_req_ids": scenario_scope["scoped_req_ids"],
                "stale_replace_req_ids": scenario_scope["stale_replace_req_ids"],
                "skipped_unrelated_count": len(
                    scenario_scope["skipped_unrelated_scenarios"]),
            })
        outcome.verification.append(
            {"check_id": "TOTAL.SCENARIOS", "result": "PASS",
             "detail": (f"锁定独立验收场景 {len(authored_scenarios)} 个文件"
                        if authored_scenarios else
                        "本组场景作用域为空，不注入已批准场景（bootstrap 语义）"),
             "evidence": evidence}
        )

    # 3. Land + hash-verify every file inside its write scope; per-task L1.
    seen_paths: set = set()
    for tid, artifact in sorted(artifacts.items()):
        if not isinstance(artifact, dict):
            raise IntegrationError(
                "E8_ARTIFACT_INVALID", f"交付项 {tid} 不是有效工件对象。",
                {"task_id": tid, "check_id": "PACKAGE.DIGEST"},
            )
        artifact_id = artifact.get("artifact_id")
        if artifact_id is not None and artifact_id != tid:
            raise IntegrationError(
                "E8_ARTIFACT_ID", f"交付项 {tid} 的 artifact_id 不匹配。",
                {"task_id": tid, "expected": tid, "actual": artifact_id, "check_id": "PACKAGE.DIGEST"},
            )
        files = artifact.get("files")
        if not isinstance(files, list) or not files:
            raise IntegrationError(
                "E8_ARTIFACT_INVALID", f"交付项 {tid} 缺少文件清单。",
                {"task_id": tid, "check_id": "PACKAGE.DIGEST"},
            )
        file_hashes: Dict[str, str] = {}
        for entry in files:
            if not isinstance(entry, dict) or not entry.get("path") or not entry.get("sha256"):
                raise IntegrationError(
                    "E8_ARTIFACT_INVALID", f"交付项 {tid} 的文件条目缺少 path/sha256。",
                    {"task_id": tid, "check_id": "PACKAGE.DIGEST"},
                )
            file_hashes[str(entry["path"])] = str(entry["sha256"])
        declared_sha = artifact.get("sha256")
        if declared_sha is not None and declared_sha != stable_json_sha256(file_hashes):
            raise IntegrationError(
                "E8_ARTIFACT_DIGEST", f"交付项 {tid} 的工件摘要不符。",
                {"task_id": tid, "expected": stable_json_sha256(file_hashes),
                 "actual": declared_sha, "check_id": "PACKAGE.DIGEST"},
            )
        task = session.tasks.get(tid)
        policy = policies.get(tid)
        if tid in landing_sources:
            scope = [f"game/data/landings/{landing_sources[tid].lower()}/"]
        elif task is not None and is_integ_task(tid):
            # 联调写域按引擎定版：任务记录/计划 policy 可能仍带 HTML 写域，
            # Godot 联调文件落盘与 L1 写域检查必须同用 Godot 写域。
            scope = _integ_write_scope(
                getattr(session.tech_profile, "engine_plugin_id", None))
            task = task.model_copy(update={"writable_paths": scope})
        elif task is not None:
            scope = list((policy or {}).get("write_scope") or task.writable_paths)
        else:
            raise IntegrationError(
                "E8_TASK_SET_MISMATCH", f"交付项不属于派单任务: {tid}",
                {"task_id": tid, "check_id": "PACKAGE.TASK_SET"},
            )
        manifest_files: List[ArtifactFile] = []
        for entry in files:
            path = str(entry["path"])
            expected_sha = str(entry["sha256"])
            path_key = path.casefold() if os.name == "nt" else path
            if path_key in seen_paths:
                raise IntegrationError(
                    "E8_DUPLICATE_PATH", f"多个交付项声明了同一路径：{path}",
                    {"path": path, "task_id": tid, "check_id": "PACKAGE.DIGEST"},
                )
            seen_paths.add(path_key)
            raw = _decode_file_bytes(entry, blob_store)
            target = _checked_target(workdir, path, scope)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
            actual_sha = compute_file_sha256(target)
            if actual_sha != expected_sha:
                raise IntegrationError(
                    "FILE_DIGEST", f"导入文件摘要不符：{path}",
                    {"path": path, "task_id": tid, "expected": expected_sha,
                     "actual": actual_sha, "check_id": "FILE.HASH"},
                )
            imported_paths.append(path)
            expected_files[path] = actual_sha
            manifest_files.append(ArtifactFile(path=path, sha256=actual_sha))

        if task is not None:
            manifest = ArtifactManifest(
                task_id=task.task_id,
                attempt=int(artifact.get("version") or 1),
                files=manifest_files,
            )
            l1 = run_level1_checks(
                session, bundle, task, manifest, workdir,
                [f.path for f in manifest_files],
                is_mock_mode=is_mock,
                numeric_grounding_mode=frozen_numeric_grounding_mode(published_plan),
            )
            outcome.l1_reports[tid] = l1.model_dump(mode="json")
            if not l1.passed:
                l1_failures.extend(f"[{tid}] {msg}" for msg in l1.failed_checks)

    outcome.landed_files = list(imported_paths)
    outcome.verification.append(
        {"check_id": "PACKAGE.DIGEST", "result": "PASS",
         "detail": f"核验导入 {len(imported_paths)} 个文件",
         "evidence": {"files": imported_paths, "synthetic_context": outcome.synthetic_context}}
    )
    if l1_failures:
        raise IntegrationError(
            "E8_L1_FAILED", "; ".join(l1_failures[:10]),
            {"failures": l1_failures, "l1": outcome.l1_reports, "check_id": "L1"},
        )
    outcome.verification.append(
        {"check_id": "L1", "result": "PASS",
         "detail": f"逐任务 L1 通过（{len(outcome.l1_reports)} 项）",
         "evidence": {"task_ids": sorted(outcome.l1_reports)}}
    )

    # 3b. 正式联调包确定性静态门（全文扫描落盘文件，不依赖模型审阅）：
    # 必备入口、无 SKELETON/placeholder 残留、index 引用、精确写域。
    if group_id == INTEG_GROUP_ID:
        landed = []
        for rel in imported_paths:
            fp = workdir / rel
            landed.append({
                "path": rel,
                "text": fp.read_text(encoding="utf-8", errors="replace")
                if fp.is_file() else "",
            })
        # workdir 是总工程 base + 候选落盘的合流树：声明加载只要求其中
        # 真实存在的 *_system.json；handoff 有 SYS 需求但声明未生产/合流
        # 时豁免并以 warnings 留痕（候选包本身禁写声明，不能按 landed 过滤）。
        static_warnings: List[str] = []
        violations = _integ_static_violations(
            landed,
            system_declarations=_integ_system_declarations(session, bundle),
            engine=getattr(session.tech_profile, "engine_plugin_id", None),
            existing_paths=_integ_existing_declarations(workdir),
            existing_declaration_texts=_integ_existing_declaration_texts(workdir),
            warnings=static_warnings,
        )
        if violations:
            raise IntegrationError(
                "E8_INTEG_RUNTIME_STATIC", "; ".join(violations[:10]),
                {"violations": violations, "warnings": static_warnings,
                 "check_id": "INTEG.RUNTIME.STATIC"},
            )
        outcome.verification.append(
            {"check_id": "INTEG.RUNTIME.STATIC", "result": "PASS",
             "detail": "联调静态门通过（必备文件/无骨架残留/入口引用/写域/集成测试真实声明）"
             + ("；告警：" + "；".join(static_warnings) if static_warnings else ""),
             "evidence": {"files": sorted(imported_paths),
                          "warnings": static_warnings}}
        )

    # 4. BOOTSTRAP harness injection / production module binding + generated.
    if group_kind == "bootstrap":
        harness_files = inject_authoritative_replay_harness(session, workdir)
        manager.write_contracts_to_main(session, workspace=workdir)
        for rel in (*CONTRACT_PATHS, *harness_files, *_PLATFORM_MANAGED_RUNTIME_RELS):
            _register_managed_file(workdir, rel, expected_files, managed_outputs)
    elif gdd_ref:
        if not _SAFE_GDD_RE.fullmatch(gdd_ref) or ".." in gdd_ref:
            raise IntegrationError(
                "PATH_TRAVERSAL", f"非法 gdd_ref: {gdd_ref!r}",
                {"gdd_ref": gdd_ref, "check_id": "MERGE.BINDINGS.CLOSED"},
            )
        binding_rel = manager.write_deterministic_module_binding(session, gdd_ref, workspace=workdir)
        sha = compute_file_sha256(workdir / binding_rel)
        expected_files[binding_rel] = sha
        managed_outputs[binding_rel] = sha

    manager.regenerate_shared_generated_files(session, workspace=workdir)
    for rel in GENERATED_PATHS:
        fp = workdir / rel
        if not fp.is_file():
            raise IntegrationError(
                "REQUIRED_OUTPUT", f"缺少生成的共享汇总文件：{rel}",
                {"path": rel, "check_id": "MERGE.GENERATED"},
            )
        sha = compute_file_sha256(fp)
        expected_files[rel] = sha
        managed_outputs[rel] = sha
    outcome.verification.append(
        {"check_id": "MERGE.GENERATED", "result": "PASS",
         "detail": f"对接件生成 {len(managed_outputs)} 个受管文件",
         "evidence": {"managed_outputs": sorted(managed_outputs)}}
    )

    review_extra_files = sorted(managed_outputs)
    for tid in group_entry.get("task_ids") or []:
        rep = outcome.l1_reports.get(str(tid))
        if not isinstance(rep, dict):
            continue
        details = dict(rep.get("details") or {})
        merged_files = list(details.get("changed_files") or [])
        added = [rel for rel in review_extra_files if rel not in merged_files]
        details["changed_files"] = [*merged_files, *added]
        if added:
            details["managed_injection_files"] = added
        rep["details"] = details

    # 5. INTEG L1 over the deterministic module binding (production groups).
    if group_kind != "bootstrap" and gdd_ref:
        integ_task = session.tasks.get(f"INTEG-{gdd_ref}")
        if integ_task is not None:
            binding_rel = f"game/src/modules/{gdd_ref.lower()}/module_binding.json"
            binding_manifest = ArtifactManifest(
                task_id=integ_task.task_id, attempt=1,
                files=[ArtifactFile(path=binding_rel, sha256=expected_files[binding_rel])],
            )
            # Scope INTEG replay to SYS tasks actually present in the total
            # repo (current package or previously merged).  A module group
            # merging before its CORE sibling must not fail on the absent
            # SYS impl; skipped deps are recorded, not silently passed.
            scoped_session = session.model_copy(deep=True)
            scoped_integ = scoped_session.tasks[integ_task.task_id]
            kept_deps, skipped_deps = [], []
            for dep_id in scoped_integ.depends_on:
                dep = scoped_session.tasks.get(dep_id)
                if dep is None or dep.kind != TaskKind.SYS:
                    kept_deps.append(dep_id)
                    continue
                present = (dep_id in {str(t) for t in (group_entry.get("task_ids") or [])}
                           or _sys_impl_present(workdir, dep))
                (kept_deps if present else skipped_deps).append(dep_id)
            scoped_integ.depends_on = kept_deps
            integ_l1 = run_level1_checks(
                scoped_session, bundle, scoped_integ, binding_manifest, workdir,
                [binding_rel], is_mock_mode=is_mock, run_integ_replay=True,
            )
            if skipped_deps:
                outcome.verification.append(
                    {"check_id": "INTEG.SCOPE", "result": "PASS",
                     "detail": f"INTEG 复跑范围限于已合入 SYS，未合入跳过 {skipped_deps}",
                     "evidence": {"skipped_sys_tasks": skipped_deps, "gdd_ref": gdd_ref}})
            outcome.l1_reports[integ_task.task_id] = integ_l1.model_dump(mode="json")
            if not integ_l1.passed:
                raise IntegrationError(
                    "INTEG_L1_FAILED", "; ".join(integ_l1.failed_checks[:10]),
                    {"integ_l1": integ_l1.model_dump(mode="json"), "check_id": "INTEG.L1"},
                )
            outcome.verification.append(
                {"check_id": "INTEG.L1", "result": "PASS",
                 "detail": f"INTEG-{gdd_ref} L1 通过", "evidence": {"gdd_ref": gdd_ref}}
            )

    # 6. Build + smoke (mock config: NOT_RUN is recorded, never faked PASS).
    # Delegated delivery (v6) is the exception: the receipt requires every
    # self-check to have actually run (skipped=0), so build/smoke are
    # forced to execute for real even when QA is mock -- a NOT_RUN entry
    # can never be laundered into a PASS check.
    v6 = group_entry.get("v6") if isinstance(group_entry.get("v6"), dict) else {}
    delegated = is_delegated(v6)
    _smoke_attempt = max(
        1, int(group_entry.get("rework_generation") or group_entry.get("attempt") or 1)
    )
    reusable_preflight = None
    if not is_mock:
        reusable_preflight = _reusable_preflight_build_smoke(
            artifacts, base, session, group_entry, published_plan, remove_paths
        )
    if reusable_preflight is not None:
        outcome.build_smoke = copy.deepcopy(reusable_preflight["build_smoke"])
        outcome.build_smoke_log_path = reusable_preflight.get("build_smoke_log_path")
        bs_dump = dict(outcome.build_smoke)
        bs_dump.setdefault(
            "detail", str((outcome.build_smoke.get("evidence") or {}).get("note") or "PASS")
        )
        bs_dump.setdefault(
            "evidence", dict(outcome.build_smoke.get("evidence") or {})
        )
        bs_dump["preflight_reused"] = True
        outcome.verification.append(bs_dump)
    else:
        bs_ok, bs_rec, bs_log = manager.run_build_and_smoke(
            session, target_dir=workdir, stage="TOTAL_MERGE", target_id=group_id,
            attempt=_smoke_attempt, is_mock_mode=is_mock, force_run=delegated or not is_mock,
            integration_base=base, require_both=delegated or not is_mock,
            smoke_req_ids=group_smoke_req_ids(session, group_entry),
        )
        outcome.build_smoke = bs_rec.model_dump(mode="json")
        outcome.build_smoke_log_path = bs_log
        bs_dump = dict(outcome.build_smoke)
        bs_dump.setdefault("detail", str(bs_rec.evidence.get("note") or bs_rec.result))
        bs_dump.setdefault("evidence", dict(bs_rec.evidence))
        outcome.verification.append(bs_dump)
        if (delegated or not is_mock) and bs_rec.result == "NOT_RUN":
            raise IntegrationError(
                "E8_BUILD_SMOKE_NOT_RUN",
                "真实模式要求实际执行构建与冒烟，不能以 NOT_RUN 通过总合流。",
                {"build_smoke": outcome.build_smoke, "log_path": bs_log, "check_id": "INTEG.BUILD.SMOKE"},
            )
        if not bs_ok:
            raise IntegrationError(
                "E8_BUILD_SMOKE_FAILED",
                f"构建冒烟失败: {bs_rec.evidence.get('error', '')}",
                {"build_smoke": outcome.build_smoke, "log_path": bs_log, "check_id": "INTEG.BUILD.SMOKE"},
            )
    # 6b. Build-step overwrite guard: candidate files must not be silently
    # rewritten/deleted by legacy build scripts before L2 independently
    # reviews the (otherwise stale) code.
    _guard_candidate_files_after_build(workdir, expected_files, managed_outputs)

    # 7. Independent QA (three-way verdict; requirement defect suspends).
    # In lean fast-track mode (SE_EXEC_LEAN_VERIFY=1), non-INTEG groups that
    # already passed all 0-Token deterministic L1/replay/INTEG.L1/build-smoke
    # gates skip redundant per-package text-LLM QA; heavy independent QA and
    # real playable browser/engine checks stay enforced on TG-INTEG-RUNTIME & QA-FINAL.
    has_integ_task = any(is_integ_task(str(tid)) for tid in (group_entry.get("task_ids") or []))
    if _lean_verify_allowed(group_entry, has_integ_task=has_integ_task, is_mock=is_mock):
        lean_reports: Dict[str, Dict[str, Any]] = {}
        for tid in sorted(str(t) for t in (group_entry.get("task_ids") or [])):
            if tid.startswith("SYS-LND-"):
                continue
            lean_reports[tid] = {
                "task_id": tid,
                "decision": "PASS",
                "verdict": "PASS",
                "reviewer_model": "deterministic-lean-gate",
                "summary": "精简确定性快检通过（L1/回放/构建冒烟已 PASS；重型独立 QA 保留于 INTEG-RUNTIME 与 QA-FINAL）。",
                "findings": [],
                "defects": [],
                "lean_fasttrack": True,
            }
        outcome.l2_reports = lean_reports
        outcome.requirement_defects = []
        outcome.verification.append(
            {"check_id": "L2.QA", "result": "PASS",
             "detail": f"精简确定性快检通过（{len(lean_reports)} 项，跳过单组重复纯文本 QA；终检保留于 INTEG-RUNTIME 与 QA-FINAL）",
             "evidence": {"task_ids": sorted(lean_reports), "lean_fasttrack": True}}
        )
    else:
        l2_review = run_l2_group_reviews(
            session, bundle, group_entry, artifacts, workdir, outcome.l1_reports,
            is_mock_mode=is_mock, qa_config=qa_config,
            extra_review_files=review_extra_files,
            approved_scenarios=approved_scenarios,
            published_plan=published_plan,
        )
        outcome.l2_reports = l2_review["reports"]
        outcome.requirement_defects = l2_review["requirement_defects"]
        cross_scope_findings = list(
            l2_review.get("cross_scope_upstream_findings") or []
        )
        outcome.cross_scope_upstream_findings = cross_scope_findings
        if outcome.requirement_defects:
            outcome.verdict = "SUSPENDED_REQ_DEFECT"
            req_evidence = {
                "check_id": "L2.QA",
                "requirement_defects": outcome.requirement_defects,
                "findings": [d.get("finding") for d in outcome.requirement_defects],
                "l2_reports": outcome.l2_reports,
                "l1_reports": outcome.l1_reports,
            }
            if cross_scope_findings:
                req_evidence["cross_scope_upstream_findings"] = cross_scope_findings
            outcome.failure = PackageFailure(
                code=ERR_REQUIREMENT_DEFECT,
                detail="独立 QA 判定需求缺陷，挂起报上帝裁决（降低标准/放弃该件），不发 CR。",
                evidence=req_evidence,
            )
            outcome.verification.append(
                {"check_id": "L2.QA", "result": "FAIL",
                 "detail": "需求缺陷挂起（SUSPENDED_REQ_DEFECT）",
                 "evidence": {"requirement_defects": outcome.requirement_defects}}
            )
            outcome.managed_outputs = sorted(managed_outputs)
            outcome.tree_files = dict(expected_files)
            return
        if l2_review["errors"] and not l2_review["failures"]:
            retryable = all(entry["details"].get("retryable") is not False
                            for entry in l2_review["errors"].values())
            first = "; ".join(
                f"[{tid}] L2 QA 模型调用失败: {entry['message']}"
                for tid, entry in sorted(l2_review["errors"].items())[:3]
            )
            model_evidence: Dict[str, Any] = {
                "l2_errors": l2_review["errors"], "l2_reports": outcome.l2_reports,
                "retryable": retryable, "check_id": "L2.QA",
            }
            if cross_scope_findings:
                model_evidence["cross_scope_upstream_findings"] = cross_scope_findings
            raise IntegrationError(
                "E8_L2_QA_MODEL_FAILED", first, model_evidence,
            )
        if l2_review["failures"] or l2_review["errors"]:
            failures = list(l2_review["failures"])
            failures.extend(
                f"[{tid}] L2 QA 模型调用失败: {entry['message']}"
                for tid, entry in sorted(l2_review["errors"].items())
            )
            findings = [
                {"task_id": tid, "finding": finding}
                for tid, rep in outcome.l2_reports.items()
                for finding in (rep.get("findings") or [])
                if not (isinstance(finding, dict) and finding.get("cross_scope_upstream"))
            ]
            fail_evidence: Dict[str, Any] = {
                "l2_failures": failures, "findings": findings,
                "l2_reports": outcome.l2_reports, "l2_errors": l2_review["errors"],
                "check_id": "L2.QA",
            }
            if cross_scope_findings:
                fail_evidence["cross_scope_upstream_findings"] = cross_scope_findings
            raise IntegrationError(
                "E8_L2_QA_FAILED", "; ".join(failures[:10]),
                fail_evidence,
            )
        pass_evidence: Dict[str, Any] = {"task_ids": sorted(outcome.l2_reports)}
        pass_detail = (
            f"独立 QA 通过（{len(outcome.l2_reports)} 项，"
            f"mode={'mock' if is_mock else 'real'}）"
        )
        if cross_scope_findings:
            pass_evidence["cross_scope_upstream_findings"] = cross_scope_findings
            pass_detail += (
                f"；跨写域上游观察 {len(cross_scope_findings)} 条已分流"
                "（不阻断当前组，保留审计）"
            )
        outcome.verification.append(
            {"check_id": "L2.QA", "result": "PASS",
             "detail": pass_detail,
             "evidence": pass_evidence}
        )

    # 7b. v6 deterministic self-checks on the candidate tree: contract
    # symbol guardrail (cross_module_links.symbols must not be deleted or
    # renamed before XINTEG) + xintegr_targets.checks.  Keep manual review items
    # in evidence only, including for legacy deliveries.
    symbol_guard: Dict[str, Any] = {"symbols": [], "failures": [], "passed": True}
    xintegr_results: List[Dict[str, Any]] = []
    if v6:
        guarded = [entry["symbol"] for entry in collect_contract_symbols(v6)]
        # Authoritative contract symbols come ONLY from session.state_events
        # (states/events/inputs). Never seed this with plan/guarded symbols:
        # a dirty or truncated plan symbol (e.g. EVT_W) must not legitimize
        # itself as a declared contract identifier.
        known_contract_symbols: set[str] = set()
        se_contract = getattr(session, "state_events", None)
        if se_contract is not None:
            for item_s in getattr(se_contract, "states", None) or []:
                if getattr(item_s, "id", None):
                    known_contract_symbols.add(str(item_s.id))
            for item_e in getattr(se_contract, "events", None) or []:
                if getattr(item_e, "id", None):
                    known_contract_symbols.add(str(item_e.id))
            for item_i in getattr(se_contract, "inputs", None) or []:
                if getattr(item_i, "id", None):
                    known_contract_symbols.add(str(item_i.id))
        xintegr_raw = collect_xintegr_checks(v6)
        wanted = set(guarded)
        for item in xintegr_raw:
            if isinstance(item["raw"], str):
                found_syms = filter_truncated_symbols(
                    _CONTRACT_SYMBOL_RE.findall(str(item["raw"])),
                    known_contract_symbols or None,
                )
                wanted.update(found_syms)
            elif isinstance(item["raw"], dict) and item["raw"].get("symbol"):
                wanted.add(str(item["raw"]["symbol"]))
        candidate_paths = scan_tree_for_symbols(workdir, sorted(wanted))
        base_symbols = set()
        for symbol in guarded:
            ok, _out = git._run_git(
                ["grep", "-I", "-l", "-w", "-F", symbol, base, "--"]
            )
            if ok:
                base_symbols.add(symbol)
        symbol_guard = check_symbol_guard(
            v6, candidate_paths=candidate_paths, base_symbols=base_symbols,
            group_task_ids=group_entry.get("task_ids") or [],
            known_contract_symbols=(
                known_contract_symbols if se_contract is not None else None
            ),
        )
        guard_evidence = {"symbols": symbol_guard["symbols"]}
        guard_detail = (
            f"契约符号护栏通过（{len(symbol_guard['symbols'])} 个符号）"
            if symbol_guard["passed"]
            else "契约符号被删除/改名："
            + "、".join(f["symbol"] for f in symbol_guard["failures"])
        )
        if symbol_guard.get("plan_symbol_defect"):
            undeclared = symbol_guard.get("undeclared_guarded_symbols") or []
            suspected = symbol_guard.get("suspected_prefix_matches") or {}
            remediation = (
                "缺失的契约守卫符号不在权威契约 session.state_events 中（可能是旧计划脏符号或"
                "被截断的前缀，如 EVT_W）；请通过 L2 升版（G2）刷新计划后重试，"
                "严禁在产物中添加假别名或猜测放行。"
            )
            guard_evidence.update({
                "plan_symbol_defect": True,
                "undeclared_guarded_symbols": list(undeclared),
                "suspected_prefix_matches": dict(suspected),
                "remediation": remediation,
            })
            if not symbol_guard["passed"]:
                guard_detail += (
                    f"；缺失符号 {'、'.join(undeclared)} 不在权威契约 session.state_events 中"
                    "（疑似计划脏符号/截断前缀）。" + remediation
                )
        outcome.verification.append({
            "check_id": "V6.SYMBOL_GUARD",
            "result": "PASS" if symbol_guard["passed"] else "FAIL",
            "detail": guard_detail,
            "evidence": guard_evidence,
        })
        for item in xintegr_raw:
            result = evaluate_xintegr_check(
                item["raw"], root=workdir, candidate_paths=candidate_paths,
                known_symbols=known_contract_symbols or None,
            )
            result = {"node_id": item["node_id"], **result}
            xintegr_results.append(result)
            if result["status"] == "REVIEW_REQUIRED":
                result["check_id"] = f"V6.XINTEG.{item['node_id']}.{item['index'] + 1}"
                guard_evidence.setdefault("xintegr_reviews", []).append(result)
                continue
            outcome.verification.append({
                "check_id": f"V6.XINTEG.{item['node_id']}.{item['index'] + 1}",
                "result": result["status"],
                "detail": f"{result['name']}：{result['detail']}",
                "evidence": {"node_id": item["node_id"],
                             "executable": result["executable"],
                             "evidence_ref": result["evidence_ref"]},
            })
        v6_failures = [
            entry for entry in outcome.verification
            if str(entry.get("check_id", "")).startswith("V6.")
            and entry.get("result") != "PASS"
        ]
        if v6_failures:
            v6_evidence: Dict[str, Any] = {
                "check_id": v6_failures[0].get("check_id"),
                "delegation_error": "REWORK_NEEDED",
                "failed_checks": [
                    {"name": f.get("check_id"), "status": "FAIL",
                     "detail": f.get("detail")}
                    for f in v6_failures
                ],
                "symbol_guard": symbol_guard,
                "xintegr": xintegr_results,
            }
            if symbol_guard.get("plan_symbol_defect"):
                v6_evidence.update({
                    "plan_symbol_defect": True,
                    "undeclared_guarded_symbols": list(
                        symbol_guard.get("undeclared_guarded_symbols") or []
                    ),
                    "suspected_prefix_matches": dict(
                        symbol_guard.get("suspected_prefix_matches") or {}
                    ),
                })
            raise IntegrationError(
                "V6_SELF_CHECK_FAILED",
                "v6 自检未通过（REWORK_NEEDED，不交付、不生成回执）："
                + "；".join(str(f.get("detail")) for f in v6_failures[:10]),
                v6_evidence,
            )

    # 8. Merge manifest + candidate commit pinned at the deterministic ref.
    if manifest_payload is not None:
        manifest_path = workdir / TOTAL_MANIFEST_FILENAME
        manifest_path.write_text(
            json.dumps(manifest_payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        sha = compute_file_sha256(manifest_path)
        expected_files[TOTAL_MANIFEST_FILENAME] = sha
        managed_outputs[TOTAL_MANIFEST_FILENAME] = sha

    # 清理 Godot 等引擎在 BUILD.SMOKE / 回放期间产生的临时编辑缓存（.godot/），
    # 绝不纳入候选提交树，同时规避 Windows 下 .godot/editor/*.sample-folding-*.cfg 超长路径报错。
    for cache_dir in (workdir / "game" / ".godot", workdir / ".godot"):
        if cache_dir.is_dir():
            shutil.rmtree(cache_dir, ignore_errors=True)
    _cleanup_build_artifacts(workdir, expected_files, managed_outputs)
    if clean_head(git) != base:
        raise IntegrationError(
            ERR_BASE_CHANGED, "验证期间总工程 HEAD 已变化，请重新合流。",
            {"expected": base, "check_id": "PACKAGE.GIT_TREE"},
        )
    git._run_git(["config", "core.autocrlf", "false"])
    git._run_git(["config", "core.longpaths", "true"])
    run_git(git, ["add", "-A"], cwd=workdir)
    l2_reviewer_mock = any(
        "mock" in str((rep or {}).get("reviewer_model") or "").lower()
        for rep in outcome.l2_reports.values()
        if isinstance(rep, dict)
    )
    outcome.verification_mode = "mock" if (is_mock or l2_reviewer_mock) else "real"
    if delegated:
        # Delegated commit alignment (delivery-directive/v1): author
        # execution@local, message from the directive template carrying
        # group/module/task/candidate_tree_sha/evidence sha.  The tree
        # sha is fixed by write-tree before the commit exists, so the
        # verification evidence (and its sha) can be built first and
        # bound into the commit message without circularity.
        tree = run_git(git, ["write-tree"], cwd=workdir)
        outcome.verification.append(
            {"check_id": "PACKAGE.GIT_TREE", "result": "PASS",
             "detail": f"锁定候选树 {len(expected_files)} 文件",
             "evidence": {"candidate_tree": tree,
                          "candidate_ref": candidate_ref_for(group_id, package_sha256)}}
        )
        evidence = build_verification_evidence(
            v6=v6, group_id=group_id, candidate_id=candidate_id,
            task_ids=group_entry.get("task_ids") or [],
            verification=outcome.verification,
            verification_mode=outcome.verification_mode,
            integration_base=base, candidate_tree_sha=tree,
            symbol_guard=symbol_guard, xintegr_results=xintegr_results,
        )
        outcome.delegation_evidence = evidence
        outcome.delegation_evidence_sha256 = stable_json_sha256(evidence)
        policy = v6.get("delegation") or {}
        author = str(policy.get("commit_author") or "execution@local")
        template = str(policy.get("commit_message_template")
                       or "[{spec_version}] {group_id}: {summary}")
        summary = f"total-merge {group_id} {str(package_sha256)[:12]}"
        try:
            subject = template.format(
                spec_version=session.spec_version, group_id=group_id,
                summary=summary,
            )
        except (KeyError, IndexError, ValueError):
            subject = f"[{session.spec_version}] {group_id}: {summary}"
        message = (
            f"{subject}\n\n"
            f"group_id={group_id}\n"
            f"module_ids={','.join(v6.get('module_ids') or [])}\n"
            f"task_ids={','.join(str(t) for t in group_entry.get('task_ids') or [])}\n"
            f"candidate_tree_sha={tree}\n"
            f"verification_evidence_sha256={outcome.delegation_evidence_sha256}\n"
            f"target_branch={policy.get('target_branch')}\n"
        )
        run_git(
            git,
            ["-c", "user.name=SE Execution", "-c", f"user.email={author}",
             "commit", "--allow-empty", f"--author=SE Execution <{author}>",
             "-m", message],
            cwd=workdir,
        )
    else:
        run_git(
            git,
            ["commit", "--allow-empty", "-m",
             f"[{session.spec_version}] total-merge {group_id} {str(package_sha256)[:12]}"],
            cwd=workdir,
        )
    commit = run_git(git, ["rev-parse", "HEAD"], cwd=workdir)
    tree = run_git(git, ["rev-parse", "HEAD^{tree}"], cwd=workdir)
    verify_candidate_files(git, commit, expected_files)
    run_git(git, ["update-ref", candidate_ref_for(group_id, package_sha256), commit])

    outcome.verdict = "TECH_ACCEPTED"
    outcome.candidate_commit = commit
    outcome.candidate_tree = tree
    outcome.tree_files = dict(expected_files)
    outcome.managed_outputs = sorted(managed_outputs)
    if not delegated:
        outcome.verification.append(
            {"check_id": "PACKAGE.GIT_TREE", "result": "PASS",
             "detail": f"锁定候选树 {len(expected_files)} 文件",
             "evidence": {"candidate_commit": commit, "candidate_tree": tree,
                          "candidate_ref": candidate_ref_for(group_id, package_sha256)}}
        )


def publish_candidate(
    git: GitSandbox,
    *,
    candidate_commit: str,
    candidate_tree: str,
    integration_base: str,
    tree_files: Optional[Dict[str, str]] = None,
) -> str:
    """Fast-forward total main to a verified candidate (publish segment).

    Idempotent when the candidate is already an ancestor of head. Raises
    CANDIDATE_CHANGED / BASE_CHANGED / MERGE_VERIFY (artifact-class, in-band
    for the caller) and GIT_ERROR / PROJECT_DIRTY (machine-class).
    """
    head = main_head(git)
    parent = run_git(git, ["rev-parse", f"{candidate_commit}^"])
    tree = run_git(git, ["rev-parse", f"{candidate_commit}^{{tree}}"])
    if parent != integration_base or tree != candidate_tree:
        raise IntegrationError(
            ERR_CANDIDATE_CHANGED, "冻结候选提交与验证回执不符。",
            {"candidate_commit": candidate_commit, "expected_base": integration_base,
             "actual_parent": parent, "expected_tree": candidate_tree, "actual_tree": tree,
             "check_id": "PACKAGE.GIT_TREE"},
        )
    verify_candidate_files(git, candidate_commit, tree_files or {})
    if is_ancestor(git, candidate_commit, head):
        return candidate_commit
    head = clean_head(git)
    if head != integration_base:
        raise IntegrationError(
            ERR_BASE_CHANGED, "总工程 HEAD 已变化，请重新验证后再快进。",
            {"expected": integration_base, "actual": head, "check_id": "PACKAGE.GIT_TREE"},
        )
    run_git(git, ["merge", "--ff-only", "--no-overwrite-ignore", candidate_commit])
    if run_git(git, ["rev-parse", "HEAD"]) != candidate_commit:
        raise IntegrationError(
            ERR_MERGE_VERIFY, "总工程 HEAD 与候选提交不一致。",
            {"candidate_commit": candidate_commit, "check_id": "PACKAGE.GIT_TREE"},
        )
    return candidate_commit
