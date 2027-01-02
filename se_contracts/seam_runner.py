"""Trusted static seam verification runner and L2 deterministic receipt auditor.

Implements Milestone A0a-3 (``docs/12_21_l2_acceptance_governance_and_integration_escalation.md`` v2.4 §4.1–§4.4):

- ``seam_runner_code_digest()`` computes a canonical UTF-8 LF-normalized SHA-256 of this module
  so L2 can verify the receipt came from a trusted installed runner (never from game-repo scripts).
- ``run_seam_symbol_closure(...)`` reuses ``CONTRACT_ID_PATTERN`` / ``find_unknown_contract_ids``
  from ``se_contracts.context`` across the merged tree and generated contract JSONs.
- ``run_seam_build_and_entry_static(...)`` ONLY reuses/runs ``build_smoke`` (keyed by
  ``runner_env_digest``) and static ``check_html_entry_contract`` / ``check_godot_entry_contract``.
  It NEVER runs the full release entry gate (``run_html_entry`` / ``run_godot_entry``).
- ``audit_seam_receipt(...)`` performs L2 Layer 1 (trusted digest) and Layer 2 (completeness,
  registry check, zero FAIL/NOT_RUN, REAL mode, group revisions, scenario digests) verification.

Layer isolation: imports only stdlib and ``se_contracts.*``.
"""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import tarfile
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import yaml

from .seam_governance import (
    STATIC_PREVIEW_ID,
    STATIC_SEAM_CHECKPOINT_ID,
    ERR_L2_SEAM_RERUN_DISAGREEMENT,
    ERR_SEAM_RECEIPT_INCOMPLETE,
    ERR_SEAM_RUNNER_DIGEST_UNTRUSTED,
    ERR_SEAM_SCENARIO_DIGEST_MISMATCH,
    SEAM_ASSET_INDEX_BINDING_CHECK_ID,
    SEAM_BUILD_ENTRY_STATIC_CHECK_ID,
    SEAM_REPLAY_CROSS_MODULE_CHECK_ID,
    SEAM_SYMBOL_CLOSURE_CHECK_ID,
    SeamCheckRecord,
    SeamReceiptStatus,
    SeamVerifyReceipt,
    make_seam_receipt_id,
)
from .check_registry import CHECK_VERSION, is_registered_seam_check
from .context import (
    contract_id_whitelist,
    find_unknown_contract_ids,
    flatten_contract_ids,
    sys_contract_for_checks,
)
from .entry_contract import check_godot_entry_contract, check_html_entry_contract
from .hashing import compute_file_sha256
from .protocol import ArtifactBlobStore
from .scenario_runner import (
    load_frozen_scenario_modes,
    load_seam_scenarios_from_paths,
    run_seam_scenarios_replay,
)

_SKIP_DIR_PARTS = {"node_modules", ".godot", "__pycache__", "tests", "test", ".git"}
_SCAN_SUFFIXES = {".json", ".ts", ".js", ".mjs", ".py", ".gd", ".cs", ".yaml", ".yml"}
#: Platform-managed runtime/harness files (same authoritative set as
#: execution_plane/total_verify.py::_PLATFORM_MANAGED_RUNTIME_RELS and
#: execution_plane/release_evidence.py::_PLATFORM_MANAGED_HARNESS_PATHS).
#: They are injected/refreshed by the platform and may legitimately reference
#: engine/platform internals; symbol-closure must not treat them as business
#: source (and must still scan every real business source file).
_PLATFORM_MANAGED_RELS = frozenset({
    "game/tools/scenario_replay.gd",
    "game/tools/scenario_replay.mjs",
    "game/tools/rule_runtime.gd",
    "game/tools/rule_runtime.mjs",
    "game/src/platform/rule_runtime.mjs",
    "game/src/platform/html5_media_runtime.mjs",
})
_PLATFORM_MANAGED_PREFIXES = ("game/src/platform/",)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def seam_runner_code_digest() -> str:
    """Canonical SHA-256 of this trusted module (CRLF normalized to LF)."""
    raw = Path(__file__).read_bytes().replace(b"\r\n", b"\n")
    return hashlib.sha256(raw).hexdigest()


def _iter_merged_code_files(workdir: Path, engine_plugin_id: str) -> List[Path]:
    game_dir = workdir / "game"
    roots = [game_dir / "src"]
    if "godot" in str(engine_plugin_id or "").lower():
        roots.append(game_dir / "scripts")
    files: List[Path] = []
    seen: set[Path] = set()
    for root in roots:
        if not root.is_dir():
            continue
        for p in sorted(root.rglob("*")):
            if not p.is_file() or p.suffix.lower() not in _SCAN_SUFFIXES:
                continue
            rel_parts = set(p.relative_to(game_dir).parts)
            if rel_parts & _SKIP_DIR_PARTS:
                continue
            try:
                rel_posix = p.relative_to(workdir).as_posix()
            except ValueError:
                rel_posix = p.relative_to(game_dir).as_posix()
            if rel_posix in _PLATFORM_MANAGED_RELS or any(
                rel_posix.startswith(prefix) for prefix in _PLATFORM_MANAGED_PREFIXES
            ):
                continue
            if p not in seen:
                seen.add(p)
                files.append(p)
    return files


def _check_generated_contract_conflicts(workdir: Path) -> List[Dict[str, Any]]:
    gen_dir = workdir / "game" / "src" / "generated"
    if not gen_dir.is_dir():
        return []
    conflicts: List[Dict[str, Any]] = []
    seen_ids: Dict[str, Tuple[str, Any]] = {}
    for p in sorted(gen_dir.glob("*.json")):
        rel = p.relative_to(workdir).as_posix()
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception as exc:
            conflicts.append({"path": rel, "error": f"invalid_json: {exc}"})
            continue
        if not isinstance(data, dict):
            continue
        for section in ("states", "events", "inputs"):
            items = data.get(section)
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict) or not item.get("id"):
                    continue
                ident = str(item["id"])
                if ident in seen_ids:
                    prev_rel, prev_val = seen_ids[ident]
                    if prev_val != item:
                        conflicts.append(
                            {
                                "identifier": ident,
                                "section": section,
                                "paths": [prev_rel, rel],
                                "error": "conflicting_definition",
                            }
                        )
                else:
                    seen_ids[ident] = (rel, item)
    return conflicts


def run_seam_symbol_closure(
    workdir: Path,
    session: Any,
    bundle: Any,
    *,
    seam_id: str,
    pending_reqs: Optional[set[str]] = None,
    run_mode: str = "REAL",
) -> SeamCheckRecord:
    """Cross-module symbol closure scan over the merged tree (reuses CONTRACT.ID.CLOSED)."""
    workdir = Path(workdir)
    engine_id = str(
        getattr(getattr(session, "tech_profile", None), "engine_plugin_id", "") or ""
    )
    effective_contract = sys_contract_for_checks(session, bundle)
    allowed_ids = flatten_contract_ids(contract_id_whitelist(effective_contract))

    pending_ids = set()
    for item in getattr(getattr(bundle, "system_requirements", None), "stage_deliverables", []) or []:
        if item.req_id in (pending_reqs or ()):
            pending_ids.update(d.id for d in item.exposed_state_ids + item.emitted_event_ids)
            pending_ids.update(i for i in item.inputs if i.startswith("IN_"))
    effective_allowed = allowed_ids | pending_ids
    frozen_scenario_modes = load_frozen_scenario_modes(workdir) - effective_allowed
    unknown_ids: List[Dict[str, str]] = []
    exempt_hits: set[str] = set()
    files = _iter_merged_code_files(workdir, engine_id)
    for p in files:
        rel = p.relative_to(workdir).as_posix()
        content = p.read_text(encoding="utf-8", errors="ignore")
        for ident in sorted(set(find_unknown_contract_ids(content, effective_allowed))):
            if ident in frozen_scenario_modes:
                exempt_hits.add(ident)
                continue
            unknown_ids.append({"path": rel, "identifier": ident})

    contract_conflicts = _check_generated_contract_conflicts(workdir)
    passed = not unknown_ids and not contract_conflicts
    return SeamCheckRecord(
        seam_id=seam_id,
        check_id=SEAM_SYMBOL_CLOSURE_CHECK_ID,
        check_version=CHECK_VERSION,
        run_mode=run_mode,  # type: ignore[arg-type]
        result="PASS" if passed else "FAIL",
        evidence={
            "contract_sha256": effective_contract.contract_sha256,
            "namespaces": ["ST_", "EVT_", "IN_"],
            "checked_files": len(files),
            "unknown_ids": unknown_ids,
            "exempt_scenario_modes": sorted(exempt_hits),
            **({"pending": sorted(pending_ids)} if pending_reqs else {}),
            "contract_conflicts": contract_conflicts,
        },
    )


def _extract_asset_entry_paths(data: Any) -> List[str]:
    paths: List[str] = []
    if isinstance(data, dict):
        for key in ("res_path", "path", "file", "src", "asset_path"):
            val = data.get(key)
            if isinstance(val, str) and val.strip():
                paths.append(val.strip())
        for val in data.values():
            if isinstance(val, (dict, list)):
                paths.extend(_extract_asset_entry_paths(val))
    elif isinstance(data, list):
        for item in data:
            paths.extend(_extract_asset_entry_paths(item))
    return paths


def _resolve_safe_asset_path(workdir: Path, index_path: Path, raw_ref: str) -> Tuple[Optional[Path], Optional[str]]:
    """Resolve an asset entry relative to ``index_path.parent``, ``workdir/game``, or ``workdir``.

    Supports Godot ``res://...`` URIs mapped to ``workdir/game/...``.
    Rejects absolute paths, drive letters, and ``..`` traversal outside ``workdir``.
    """
    ref = str(raw_ref or "").strip().replace("\\", "/")
    if not ref:
        return None, "empty_asset_path"
    is_res_uri = ref.startswith("res://")
    if is_res_uri:
        ref = ref[len("res://"):].lstrip("/")
        if not ref:
            return None, "empty_asset_path"
    if ref.startswith("/") or ":" in ref or ".." in Path(ref).parts:
        return None, f"unsafe_asset_path:{raw_ref}"
    root = workdir.resolve()
    if is_res_uri:
        candidates = [(root / "game" / ref).resolve()]
    else:
        candidates = [
            (index_path.parent / ref).resolve(),
            (root / "game" / ref).resolve(),
            (root / ref).resolve(),
        ]
    for cand in candidates:
        if not cand.is_relative_to(root):
            return None, f"asset_path_escape:{raw_ref}"
    for cand in candidates:
        if cand.is_file():
            return cand, None
    return candidates[0], f"missing_asset_file:{raw_ref}"


def run_seam_asset_index_binding(
    workdir: Path,
    session: Any,
    bundle: Any,
    *,
    seam_id: str,
    pending_reqs: Optional[set[str]] = None,
    run_mode: str = "REAL",
) -> SeamCheckRecord:
    """Deterministic static scan verifying narrative/art/audio asset bindings & index files (A1).

    Checks:
    1. Every ``linked_state_ids`` / ``trigger_event_ids`` referenced by narrative/art/audio
       deliverables exists in the effective ``ST_*/EVT_*/IN_*`` contract whitelist.
    2. Every ``game/assets/**/index.json`` / ``manifest.json`` parses cleanly and all declared
       asset paths stay inside ``workdir``, exist on disk, and have non-zero size.
    3. When a discipline has bound deliverables and an asset directory exists, it must contain
       at least one non-empty asset file or valid index entry.
    """
    workdir = Path(workdir).resolve()
    effective_contract = sys_contract_for_checks(session, bundle)
    allowed_ids = flatten_contract_ids(contract_id_whitelist(effective_contract))

    missing_refs: List[Dict[str, str]] = []
    bound_disciplines: set[str] = set()
    disc_map = {
        "narrative_requirements": "narrative",
        "art_requirements": "art",
        "audio_requirements": "audio",
    }
    for attr, disc in disc_map.items():
        table = getattr(bundle, attr, None)
        for item in getattr(table, "stage_deliverables", None) or []:
            req_id = str(getattr(item, "req_id", "") or "")
            if req_id in (pending_reqs or ()):
                continue
            linked_states = [str(x) for x in (getattr(item, "linked_state_ids", None) or []) if x]
            trigger_events = [str(x) for x in (getattr(item, "trigger_event_ids", None) or []) if x]
            if linked_states or trigger_events:
                bound_disciplines.add(disc)
            for ident in linked_states + trigger_events:
                if ident not in allowed_ids:
                    missing_refs.append(
                        {
                            "kind": "unknown_contract_id",
                            "discipline": disc,
                            "req_id": req_id,
                            "identifier": ident,
                        }
                    )

    assets_root = workdir / "game" / "assets"
    generated_root = workdir / "game" / "src" / "generated"
    index_names = ("index.json", "manifest.json", "index.yaml", "index.yml")
    index_files: List[Path] = []
    if assets_root.is_dir():
        index_files.extend(
            p
            for p in assets_root.rglob("*")
            if p.is_file() and p.name.lower() in index_names
        )
    if generated_root.is_dir():
        index_files.extend(
            p
            for p in generated_root.iterdir()
            if p.is_file() and p.name.lower().endswith("_index.json")
        )
    index_files = sorted(set(index_files))

    checked_indexes: List[str] = []
    checked_asset_files = 0
    for idx_path in index_files:
        rel_idx = idx_path.relative_to(workdir).as_posix()
        checked_indexes.append(rel_idx)
        is_yaml = idx_path.suffix.lower() in (".yaml", ".yml")
        try:
            raw_text = idx_path.read_text(encoding="utf-8")
            data = yaml.safe_load(raw_text) if is_yaml else json.loads(raw_text)
        except Exception as exc:
            missing_refs.append(
                {
                    "kind": "invalid_index_yaml" if is_yaml else "invalid_index_json",
                    "index": rel_idx,
                    "error": str(exc),
                }
            )
            continue
        for raw_ref in _extract_asset_entry_paths(data):
            resolved, err = _resolve_safe_asset_path(workdir, idx_path, raw_ref)
            if err is not None:
                missing_refs.append(
                    {
                        "kind": err.split(":", 1)[0],
                        "index": rel_idx,
                        "path": raw_ref,
                    }
                )
                continue
            assert resolved is not None
            checked_asset_files += 1
            if resolved.stat().st_size <= 0:
                missing_refs.append(
                    {
                        "kind": "empty_asset_file",
                        "index": rel_idx,
                        "path": raw_ref,
                    }
                )

    for disc in sorted(bound_disciplines):
        disc_dir = assets_root / disc
        if disc_dir.is_dir():
            non_empty = [
                p
                for p in disc_dir.rglob("*")
                if p.is_file() and p.name.lower() not in index_names and p.stat().st_size > 0
            ]
            if not non_empty:
                missing_refs.append(
                    {
                        "kind": "empty_discipline_assets",
                        "discipline": disc,
                        "path": disc_dir.relative_to(workdir).as_posix(),
                    }
                )
        elif not checked_indexes:
            missing_refs.append(
                {
                    "kind": "missing_asset_index",
                    "discipline": disc,
                    "path": (Path("game") / "assets" / disc).as_posix(),
                }
            )

    pending = [r for r in missing_refs if pending_reqs and r["kind"] == "missing_asset_file"]
    missing_refs = [r for r in missing_refs if r not in pending]
    passed = not missing_refs
    return SeamCheckRecord(
        seam_id=seam_id,
        check_id=SEAM_ASSET_INDEX_BINDING_CHECK_ID,
        check_version=CHECK_VERSION,
        run_mode=run_mode,  # type: ignore[arg-type]
        result="PASS" if passed else "FAIL",
        evidence={
            "contract_sha256": effective_contract.contract_sha256,
            "bound_disciplines": sorted(bound_disciplines),
            "checked_indexes": checked_indexes,
            "checked_asset_files": checked_asset_files,
            "missing_refs": missing_refs,
            **({"pending": pending} if pending_reqs else {}),
        },
    )


def run_seam_build_and_entry_static(
    workdir: Path,
    session: Any,
    *,
    seam_id: str,
    engine_plugin_id: Optional[str] = None,
    current_runner_env_digest: str,
    cached_build_smoke: Optional[Dict[str, Any]] = None,
    build_smoke_runner: Optional[Callable[[Path], Dict[str, Any]]] = None,
    run_mode: str = "REAL",
) -> SeamCheckRecord:
    """Build-smoke reuse + static ``real-entry/v1`` contract check ONLY.

    Strictly avoids running full release entry gates (``run_html_entry`` / ``run_godot_entry``).
    """
    workdir = Path(workdir)
    engine = str(
        engine_plugin_id
        or getattr(getattr(session, "tech_profile", None), "engine_plugin_id", "")
        or ""
    ).strip().lower()

    build_smoke_source = "not_configured"
    build_smoke_result = "PASS"
    build_smoke_detail: Dict[str, Any] = {}

    # Reuse cached build_smoke ONLY when runner_env_digest matches exactly.
    if (
        isinstance(cached_build_smoke, dict)
        and cached_build_smoke.get("runner_env_digest") == current_runner_env_digest
        and cached_build_smoke.get("result") == "PASS"
        and cached_build_smoke.get("run_mode") == "REAL"
    ):
        build_smoke_source = "reused_cache"
        build_smoke_result = "PASS"
        build_smoke_detail = {"cached_runner_env_digest": current_runner_env_digest}
    elif build_smoke_runner is not None:
        build_smoke_source = "executed"
        bs = build_smoke_runner(workdir) or {}
        build_smoke_result = str(bs.get("result") or "FAIL").upper()
        build_smoke_detail = {
            k: v for k, v in bs.items() if k in ("result", "run_mode", "reason", "command")
        }

    # Static entry contract preflight ONLY (never run_*_entry!).
    if "godot" in engine:
        entry_errors = list(check_godot_entry_contract(workdir))
        entry_kind = "godot_static"
    else:
        entry_errors = list(check_html_entry_contract(workdir))
        entry_kind = "html_static"

    passed = (build_smoke_result == "PASS") and not entry_errors
    return SeamCheckRecord(
        seam_id=seam_id,
        check_id=SEAM_BUILD_ENTRY_STATIC_CHECK_ID,
        check_version=CHECK_VERSION,
        run_mode=run_mode,  # type: ignore[arg-type]
        result="PASS" if passed else "FAIL",
        evidence={
            "engine": engine or "html",
            "entry_check_kind": entry_kind,
            "full_release_entry_executed": False,
            "build_smoke_source": build_smoke_source,
            "build_smoke_result": build_smoke_result,
            "build_smoke_detail": build_smoke_detail,
            "entry_errors": entry_errors,
            "runner_env_digest": current_runner_env_digest,
        },
    )


def run_seam_replay_cross_module(
    workdir: Path,
    *,
    seam_id: str,
    checkpoint_id: str,
    scenario_paths: Sequence[str],
    approved_scenario_digests: Optional[Dict[str, str]] = None,
    replay_cmd: Optional[str] = None,
) -> Tuple[SeamCheckRecord, Dict[str, str]]:
    """Execute G2-approved ``seam_scenario/v1`` replay scenarios for one seam clause."""
    workdir = Path(workdir).resolve()
    try:
        scenarios, digests = load_seam_scenarios_from_paths(
            workdir, scenario_paths, checkpoint_id=checkpoint_id
        )
    except Exception as exc:
        return (
            SeamCheckRecord(
                seam_id=seam_id,
                check_id=SEAM_REPLAY_CROSS_MODULE_CHECK_ID,
                check_version=CHECK_VERSION,
                run_mode="NONE",
                result="FAIL",
                evidence={"error_code": ERR_SEAM_SCENARIO_DIGEST_MISMATCH, "errors": [str(exc)]},
            ),
            {},
        )

    if approved_scenario_digests is not None:
        mismatches: List[str] = []
        for raw_p in scenario_paths:
            rel = str(raw_p or "").replace("\\", "/").lstrip("./")
            expected_sha = approved_scenario_digests.get(rel)
            actual_sha = digests.get(rel)
            if not expected_sha or actual_sha != expected_sha:
                mismatches.append(f"{rel}: got={actual_sha} expected={expected_sha}")
        if mismatches:
            return (
                SeamCheckRecord(
                    seam_id=seam_id,
                    check_id=SEAM_REPLAY_CROSS_MODULE_CHECK_ID,
                    check_version=CHECK_VERSION,
                    run_mode="NONE",
                    result="FAIL",
                    evidence={
                        "error_code": ERR_SEAM_SCENARIO_DIGEST_MISMATCH,
                        "mismatches": mismatches,
                    },
                ),
                digests,
            )

    matched = [sc for sc in scenarios if seam_id in sc.covers]
    if not matched:
        return (
            SeamCheckRecord(
                seam_id=seam_id,
                check_id=SEAM_REPLAY_CROSS_MODULE_CHECK_ID,
                check_version=CHECK_VERSION,
                run_mode="NONE",
                result="FAIL",
                evidence={"errors": [f"接缝场景未覆盖 seam_id={seam_id}"]},
            ),
            digests,
        )

    passed, errors, detail = run_seam_scenarios_replay(matched, workdir, replay_cmd=replay_cmd)
    run_mode = str(detail.get("run_mode") or "NONE")
    return (
        SeamCheckRecord(
            seam_id=seam_id,
            check_id=SEAM_REPLAY_CROSS_MODULE_CHECK_ID,
            check_version=CHECK_VERSION,
            run_mode=run_mode,  # type: ignore[arg-type]
            result="PASS" if passed else "FAIL",
            evidence={
                "scenario_digests": digests,
                "scenario_ids": detail.get("scenario_ids") or [],
                "results": detail.get("results") or [],
                "errors": errors,
            },
        ),
        digests,
    )


def _safe_extract_tar(tar_bytes: bytes, dest_dir: Path) -> None:
    """Safely extract a tar archive blocking absolute paths, '..', symlinks, and devices."""
    dest_root = Path(dest_dir).resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:*") as tf:
        for member in tf.getmembers():
            name = member.name.replace("\\", "/")
            if not name or name.startswith("/") or ".." in Path(name).parts or ":" in name:
                raise ValueError(f"拒绝不安全的归档成员路径：{member.name!r}")
            if member.issym() or member.islnk() or member.isdev():
                raise ValueError(f"拒绝归档内的符号链接/硬链接/设备文件：{member.name!r}")
            target = (dest_root / name).resolve()
            if not target.is_relative_to(dest_root) and target != dest_root:
                raise ValueError(f"归档成员越界：{member.name!r}")
        tf.extractall(path=dest_root, filter="data")


def pack_tree_archive(repo_dir: Path, head_commit: str, blob_store: ArtifactBlobStore) -> Tuple[str, str]:
    """Deterministically pack ``head_commit`` into ``ArtifactBlobStore`` via ``git archive``."""
    proc = subprocess.run(
        ["git", "archive", "--format=tar", str(head_commit)],
        cwd=str(repo_dir),
        capture_output=True,
        check=True,
        timeout=120,
    )
    meta = blob_store.put_bytes(proc.stdout)
    return str(meta["storage_ref"]), str(meta["sha256"])


def extract_tree_from_delivery(
    delivery: Dict[str, Any],
    dest_dir: Path,
    *,
    blob_store: Optional[ArtifactBlobStore] = None,
    prefer_archive: bool = False,
) -> Tuple[Path, str]:
    """Extract final tree into L2's isolated directory (local checkout or remote archive).

    Verifies ``tree_archive_sha256`` (archive mode) or ``git rev-parse <commit>^{tree}``
    (local mode) against ``delivery['head_tree']``.
    """
    expected_tree = str(delivery.get("head_tree") or "")
    archive_ref = delivery.get("tree_archive_ref")
    archive_sha = delivery.get("tree_archive_sha256")
    repo_raw = str(delivery.get("repo_path") or "")
    head_commit = str(delivery.get("head_commit") or "")
    repo_path = Path(repo_raw) if repo_raw else None

    use_archive = bool(archive_ref and blob_store is not None) and (
        prefer_archive or repo_path is None or not (repo_path / ".git").exists()
    )
    if use_archive:
        assert blob_store is not None
        tar_bytes = blob_store.get_bytes(str(archive_ref), expected_sha256=archive_sha)
        _safe_extract_tar(tar_bytes, dest_dir)
        return Path(dest_dir), expected_tree

    if repo_path is None or not (repo_path / ".git").exists() or not head_commit:
        raise ValueError("无法从 FinalDelivery 获取最终树（缺少本地 Git 仓库或 tree_archive_ref）。")
    actual_tree = subprocess.run(
        ["git", "rev-parse", f"{head_commit}^{{tree}}"],
        cwd=str(repo_path),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
        timeout=60,
    ).stdout.strip()
    if expected_tree and actual_tree != expected_tree:
        raise ValueError(
            f"FinalDelivery head_tree 不匹配：git={actual_tree} expected={expected_tree}"
        )
    proc = subprocess.run(
        ["git", "archive", "--format=tar", head_commit],
        cwd=str(repo_path),
        capture_output=True,
        check=True,
        timeout=120,
    )
    _safe_extract_tar(proc.stdout, dest_dir)
    return Path(dest_dir), actual_tree


def run_seam_checkpoint(
    workdir: Path,
    *,
    project_id: str,
    spec_version: str,
    checkpoint: Dict[str, Any],
    seam_clauses: Sequence[Dict[str, Any]],
    head_commit: str,
    head_tree_sha256: str,
    acceptance_basis_sha256: str,
    runner_env_digest: str,
    session: Any,
    bundle: Any,
    group_revisions: Optional[Dict[str, int]] = None,
    cached_build_smoke: Optional[Dict[str, Any]] = None,
    build_smoke_runner: Optional[Callable[[Path], Dict[str, Any]]] = None,
    approved_scenario_digests: Optional[Dict[str, str]] = None,
    replay_cmd: Optional[str] = None,
    attempt: int = 1,
    rework_attempt: int = 0,
    pending_reqs: Optional[set[str]] = None,
    run_mode: str = "REAL",
) -> SeamVerifyReceipt:
    """Execute all active seam clauses belonging to one checkpoint and return a frozen receipt."""
    checkpoint_id = str(checkpoint.get("checkpoint_id") or "")
    if checkpoint_id != STATIC_PREVIEW_ID or checkpoint.get("required", True):
        pending_reqs = None
    wanted_ids = set(str(x) for x in (checkpoint.get("seam_clause_ids") or []))
    records: List[SeamCheckRecord] = []
    collected_digests: Dict[str, str] = {}
    engine_id = str(
        getattr(getattr(session, "tech_profile", None), "engine_plugin_id", "") or ""
    )

    for clause in seam_clauses:
        seam_id = str(clause.get("seam_id") or "")
        if wanted_ids and seam_id not in wanted_ids:
            continue
        if clause.get("deferred_reason"):
            continue
        check_id = str(clause.get("check_id") or "")
        if check_id == SEAM_SYMBOL_CLOSURE_CHECK_ID:
            records.append(
                run_seam_symbol_closure(
                    workdir, session, bundle, seam_id=seam_id, run_mode=run_mode, pending_reqs=pending_reqs
                )
            )
        elif check_id == SEAM_BUILD_ENTRY_STATIC_CHECK_ID:
            records.append(
                run_seam_build_and_entry_static(
                    workdir,
                    session,
                    seam_id=seam_id,
                    engine_plugin_id=engine_id,
                    current_runner_env_digest=runner_env_digest,
                    cached_build_smoke=cached_build_smoke,
                    build_smoke_runner=build_smoke_runner,
                    run_mode=run_mode,
                )
            )
        elif check_id == SEAM_ASSET_INDEX_BINDING_CHECK_ID:
            records.append(
                run_seam_asset_index_binding(
                    workdir, session, bundle, seam_id=seam_id, run_mode=run_mode, pending_reqs=pending_reqs
                )
            )
        elif check_id == SEAM_REPLAY_CROSS_MODULE_CHECK_ID:
            rec, sc_digests = run_seam_replay_cross_module(
                workdir,
                seam_id=seam_id,
                checkpoint_id=checkpoint_id,
                scenario_paths=list(clause.get("scenario_paths") or []),
                approved_scenario_digests=approved_scenario_digests,
                replay_cmd=replay_cmd,
            )
            records.append(rec)
            collected_digests.update(sc_digests)
        else:
            records.append(
                SeamCheckRecord(
                    seam_id=seam_id,
                    check_id=check_id,
                    check_version=CHECK_VERSION,
                    run_mode="NONE",
                    result="NOT_RUN",
                    evidence={"reason": f"unsupported_check_in_seam_runner:{check_id}"},
                )
            )

    all_pass = bool(records) and all(r.result == "PASS" for r in records)
    receipt_id = make_seam_receipt_id(
        project_id,
        spec_version,
        checkpoint_id,
        head_tree_sha256,
        acceptance_basis_sha256,
        runner_env_digest,
    )
    return SeamVerifyReceipt(
        receipt_id=receipt_id,
        project_id=project_id,
        spec_version=spec_version,
        checkpoint_id=checkpoint_id,
        head_commit=head_commit,
        head_tree_sha256=head_tree_sha256,
        acceptance_basis_sha256=acceptance_basis_sha256,
        runner_env_digest=runner_env_digest,
        seam_runner_code_digest=seam_runner_code_digest(),
        group_revisions=dict(group_revisions or {}),
        scenario_digests=collected_digests,
        status=SeamReceiptStatus.PASS if all_pass else SeamReceiptStatus.FAILED,
        verdict="PASS" if all_pass else "FAIL",
        attempt=int(attempt),
        rework_attempt=int(rework_attempt),
        check_records=records,
        evidence_archive_path=f"seam_evidence/{receipt_id}.json",
        verified_at=_utc_now_iso(),
    )


def l2_independent_rerun_hard_replay_seams(
    *,
    project_id: str,
    spec_version: str,
    delivery: Dict[str, Any],
    published_plan: Dict[str, Any],
    l3_seam_receipts: Sequence[Dict[str, Any]],
    session: Any,
    bundle: Any,
    replay_cmd: Optional[str] = None,
    blob_store: Optional[ArtifactBlobStore] = None,
    prefer_archive: bool = False,
) -> Tuple[bool, Optional[str], Dict[str, Any]]:
    """Mandatory L2 Layer 3 local independent re-run of HARD ``replay_scenario`` seams (v2.4 R4-4 & R5-5).

    Extracts the final tree into L2's own temp directory (never calls L3),
    stages ONLY L2's G2-frozen seam scenario bytes, and executes L2's own
    ``se_contracts.seam_runner`` module. Disagreement with L3 ``PASS`` rejects
    ``RELEASED`` projection with ``ERR_L2_SEAM_RERUN_DISAGREEMENT``.
    """
    acceptance = (published_plan or {}).get("acceptance") or {}
    basis = acceptance.get("acceptance_basis") or {}
    basis_sha = str(acceptance.get("acceptance_basis_sha256") or "")
    seam_clauses = list(
        ((basis.get("seam_contract") or basis.get("acceptance_contract") or {}).get("seam_clauses")) or []
    )
    checkpoints = list(
        (published_plan or {}).get("seam_checkpoints") or basis.get("seam_checkpoints") or []
    )
    clause_by_id = {str(c.get("seam_id") or ""): c for c in seam_clauses if isinstance(c, dict)}

    hard_replay_cps: List[Dict[str, Any]] = []
    for cp in checkpoints:
        if not isinstance(cp, dict) or not cp.get("checkpoint_id"):
            continue
        wanted = [str(cid) for cid in (cp.get("seam_clause_ids") or [])]
        cp_clauses = [clause_by_id[cid] for cid in wanted if cid in clause_by_id]
        if any(
            c.get("seam_tier") == "replay_scenario"
            and c.get("strength") == "HARD"
            and c.get("required", True) is not False
            and not c.get("deferred_reason")
            for c in cp_clauses
        ):
            hard_replay_cps.append(cp)

    def finish(detail):
        # Legacy bases have no preview. Layered plans must prove the full scan
        # independently of whether they also contain a HARD replay.
        by_id = {cp["checkpoint_id"]: cp for cp in checkpoints if isinstance(cp, dict) and cp.get("checkpoint_id")}
        if STATIC_PREVIEW_ID in by_id:
            full = by_id.get(STATIC_SEAM_CHECKPOINT_ID) or {}
            groups = set(full.get("trigger_groups") or [])
            for row in l3_seam_receipts or []:
                if not isinstance(row, dict) or row.get("checkpoint_id") != STATIC_SEAM_CHECKPOINT_ID:
                    continue
                if not groups or not groups.issubset(row.get("group_revisions") or {}):
                    continue
                ok, _, _ = audit_seam_receipt(
                    row, checkpoint=full, seam_clauses=seam_clauses,
                    trusted_seam_runner_digests=basis.get("trusted_seam_runner_digests") or [],
                    expected_head_tree=delivery.get("head_tree"), expected_basis_sha256=basis_sha,
                )
                if ok:
                    break
            else:
                return False, ERR_SEAM_RECEIPT_INCOMPLETE, {"checkpoint_id": STATIC_SEAM_CHECKPOINT_ID}
        return True, None, detail

    if not hard_replay_cps:
        return finish({"checked_checkpoints": []})

    local_digest = seam_runner_code_digest()
    trusted = {str(d) for d in (basis.get("trusted_seam_runner_digests") or []) if d}
    if trusted and local_digest not in trusted:
        return False, ERR_SEAM_RUNNER_DIGEST_UNTRUSTED, {
            "local_seam_runner_code_digest": local_digest,
            "trusted_seam_runner_digests": sorted(trusted),
        }

    frozen_files = ((basis.get("scenario_approval") or {}).get("files")) or {}
    l3_by_cp = {
        str(r.get("checkpoint_id") or ""): r
        for r in (l3_seam_receipts or [])
        if isinstance(r, dict)
    }

    checked: List[str] = []
    l2_receipts: List[Dict[str, Any]] = []
    with TemporaryDirectory(prefix="l2_seam_rerun_") as tmp_dir:
        checkout = Path(tmp_dir)
        try:
            _, actual_tree = extract_tree_from_delivery(
                delivery, checkout, blob_store=blob_store, prefer_archive=prefer_archive
            )
        except Exception as exc:
            return False, ERR_L2_SEAM_RERUN_DISAGREEMENT, {
                "error": f"L2 独立取树失败：{exc}",
            }

        approved_digests: Dict[str, str] = {}
        for cp in hard_replay_cps:
            cp_id = str(cp["checkpoint_id"])
            cp_clauses = [
                clause_by_id[str(cid)]
                for cid in (cp.get("seam_clause_ids") or [])
                if str(cid) in clause_by_id
            ]
            # Stage ONLY L2's G2-frozen scenario bytes into the isolated checkout.
            for cl in cp_clauses:
                if cl.get("seam_tier") != "replay_scenario" or cl.get("deferred_reason"):
                    continue
                for raw_rel in cl.get("scenario_paths") or []:
                    rel = str(raw_rel or "").replace("\\", "/").lstrip("./")
                    entry = frozen_files.get(rel)
                    if not isinstance(entry, dict) or not isinstance(entry.get("content"), str):
                        return False, ERR_SEAM_SCENARIO_DIGEST_MISMATCH, {
                            "checkpoint_id": cp_id,
                            "error": f"L2 本地缺少 G2 冻结接缝场景：{rel}",
                        }
                    target = checkout / rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(entry["content"].encode("utf-8"))
                    approved_digests[rel] = compute_file_sha256(target)

            l3_rec = l3_by_cp.get(cp_id) or {}
            l2_rec = run_seam_checkpoint(
                checkout,
                project_id=project_id,
                spec_version=spec_version,
                checkpoint=cp,
                seam_clauses=seam_clauses,
                head_commit=str(delivery.get("head_commit") or ""),
                head_tree_sha256=actual_tree or str(delivery.get("head_tree") or ""),
                acceptance_basis_sha256=basis_sha,
                runner_env_digest=str(l3_rec.get("runner_env_digest") or "l2-independent"),
                session=session,
                bundle=bundle,
                approved_scenario_digests=approved_digests,
                replay_cmd=replay_cmd,
                run_mode="REAL",
            )
            checked.append(cp_id)
            l2_dict = l2_rec.model_dump(mode="json")
            l2_receipts.append(l2_dict)
            if l2_rec.status != SeamReceiptStatus.PASS:
                return False, ERR_L2_SEAM_RERUN_DISAGREEMENT, {
                    "checkpoint_id": cp_id,
                    "l3_receipt": l3_rec,
                    "l2_receipt": l2_dict,
                }

    return finish({"checked_checkpoints": checked, "l2_receipts": l2_receipts})


def audit_seam_receipt(
    receipt: SeamVerifyReceipt | Dict[str, Any],
    *,
    checkpoint: Dict[str, Any],
    seam_clauses: Sequence[Dict[str, Any]],
    trusted_seam_runner_digests: Sequence[str],
    expected_head_tree: str,
    expected_basis_sha256: str,
    expected_runner_env_digest: Optional[str] = None,
    expected_group_revisions: Optional[Dict[str, int]] = None,
    approved_scenario_digests: Optional[Dict[str, str]] = None,
    require_real: bool = True,
) -> Tuple[bool, Optional[str], List[str]]:
    """L2 Layer 1 + Layer 2 deterministic anti-self-attestation audit.

    Returns ``(ok, error_code, errors)``.
    """
    raw = (
        receipt.model_dump(mode="json")
        if isinstance(receipt, SeamVerifyReceipt)
        else dict(receipt or {})
    )
    errors: List[str] = []

    # Layer 1: trusted seam_runner code digest allowlist.
    runner_digest = str(raw.get("seam_runner_code_digest") or "")
    trusted = {str(d) for d in (trusted_seam_runner_digests or []) if d}
    if not runner_digest or runner_digest not in trusted:
        return (
            False,
            ERR_SEAM_RUNNER_DIGEST_UNTRUSTED,
            [
                f"seam_runner_code_digest ({runner_digest[:12] or 'missing'}) "
                "不在 acceptance_basis/v3.trusted_seam_runner_digests 允许列表中。"
            ],
        )

    # Layer 2: binding, completeness, registry, REAL mode, scenario digests.
    if str(raw.get("head_tree_sha256") or "") != str(expected_head_tree or ""):
        errors.append(
            f"head_tree_sha256 不匹配：got={raw.get('head_tree_sha256')} expected={expected_head_tree}"
        )
    if str(raw.get("acceptance_basis_sha256") or "") != str(expected_basis_sha256 or ""):
        errors.append(
            f"acceptance_basis_sha256 不匹配：got={raw.get('acceptance_basis_sha256')} expected={expected_basis_sha256}"
        )
    if expected_runner_env_digest and str(raw.get("runner_env_digest") or "") != expected_runner_env_digest:
        errors.append(
            f"runner_env_digest 不匹配：got={raw.get('runner_env_digest')} expected={expected_runner_env_digest}"
        )
    if expected_group_revisions is not None:
        got_revs = raw.get("group_revisions") or {}
        for gid, rev in expected_group_revisions.items():
            if int(got_revs.get(gid, -1)) != int(rev):
                errors.append(
                    f"group_revisions[{gid}] 不匹配：got={got_revs.get(gid)} expected={rev}"
                )

    if str(raw.get("status") or "") != SeamReceiptStatus.PASS.value or str(raw.get("verdict") or "") != "PASS":
        errors.append(
            f"回执结论非 PASS：status={raw.get('status')} verdict={raw.get('verdict')}"
        )

    if approved_scenario_digests is not None:
        got_sc = raw.get("scenario_digests") or {}
        for path, expected_sha in approved_scenario_digests.items():
            actual_sha = got_sc.get(path)
            if actual_sha != expected_sha:
                return (
                    False,
                    ERR_SEAM_SCENARIO_DIGEST_MISMATCH,
                    [
                        f"场景字节摘要不一致 {path}：got={actual_sha} expected={expected_sha}"
                    ],
                )

    records = raw.get("check_records")
    if not isinstance(records, list):
        return False, ERR_SEAM_RECEIPT_INCOMPLETE, ["check_records 缺失或格式非法。"]

    wanted_clause_ids = {str(x) for x in (checkpoint.get("seam_clause_ids") or [])}
    required_clauses = [
        c
        for c in seam_clauses
        if (not wanted_clause_ids or str(c.get("seam_id") or "") in wanted_clause_ids)
        and not c.get("deferred_reason")
        and c.get("required", True) is not False
    ]

    records_by_seam: Dict[str, List[Dict[str, Any]]] = {}
    for rec in records:
        if not isinstance(rec, dict):
            errors.append("check_records 含非对象条目。")
            continue
        cid = str(rec.get("check_id") or "")
        sid = str(rec.get("seam_id") or "")
        if not is_registered_seam_check(cid):
            errors.append(f"check_id 未在注册表登记：{cid}")
        if rec.get("result") != "PASS":
            errors.append(f"接缝检查 {sid}/{cid} 结果非 PASS：{rec.get('result')}")
        if require_real and rec.get("run_mode") != "REAL":
            errors.append(f"真跑模式下接缝检查 {sid}/{cid} run_mode={rec.get('run_mode')}（要求 REAL）。")
        records_by_seam.setdefault(sid, []).append(rec)

    for clause in required_clauses:
        sid = str(clause.get("seam_id") or "")
        if sid not in records_by_seam:
            errors.append(f"check_records 漏覆盖必需接缝条款：{sid}")

    if errors:
        return False, ERR_SEAM_RECEIPT_INCOMPLETE, errors
    return True, None, []
