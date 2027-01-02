"""Pure L2 E8 Technical Receiver, Verifier, and Fast-Forward Publisher.

Replaces orchestrator/execution_integration.py & execution_evidence.py with zero production workers:
- Decodes both inline base64 and ArtifactBlobStore external refs (breaking 16 MiB limit).
- Supports BOOTSTRAP (TECH-001) groups (Option 1A) + authoritative scenario_replay.mjs injection (Option 4A).
- Deterministically generates game/src/generated/*.json and module_binding.json (Option 2B, zero MockWorker!).
- Runs item-level + module-level L1 checks, scenario replay, optional real build+smoke (works in remote mode too!),
  and independent L2 QA review with 3-way verdict:
    TECH_ACCEPTED / TECH_REJECTED / SUSPENDED_REQ_DEFECT (-> G3 CR back to L1).
- Fast-forwards main branch strictly after human milestone approval.
"""

from __future__ import annotations

from base64 import b64decode
import copy
from datetime import datetime, timezone
import hashlib
import logging
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
from typing import Any, Dict, List, Optional, Tuple

from se_contracts.context import pack_task_context
from se_contracts.integ_runtime_contract import (
    enrich_context as enrich_integ_context,
    is_integ_task as is_runtime_integ_task,
)
from se_contracts.hashing import TEXT_SUFFIXES, canonical_content_bytes, compute_file_sha256, stable_json_sha256
from se_contracts.integration_workspace import (
    group_smoke_req_ids as _group_smoke_req_ids,
    WorkspaceManager,
    _snapshot_tree,
)
from se_contracts import level2_qa as l2_qa
from se_contracts.harness_bootstrap import inject_authoritative_replay_harness
from se_contracts.level1 import run_level1_checks
from se_contracts.level2_qa import run_level2_qa
from se_contracts.protocol import ArtifactBlobStore, IntegrationError, decode_artifact_entry
from se_contracts.scenario_runner import load_scenarios_from_dir, refresh_authoritative_replay_harness
from se_contracts.schemas import ArtifactFile, ArtifactManifest, HandoffBundle, OrchestratorError, SessionState, TaskKind
from se_contracts.write_scope import is_path_allowed

CONTRACT_PATHS = ("contracts/tech_profile.yaml", "contracts/state_events.json", "contracts/asset_schemas.json")
GENERATED_PATHS = tuple(
    f"game/src/generated/{name}.json" for name in ("narrative_index", "art_index", "audio_index", "modules_registry")
)
TREE_CHECK_VERSION = "orchestrator-e8/v4"
logger = logging.getLogger("orchestrator.e8_receiver")

# E8 冒烟作用域：单一事实源在 se_contracts.integration_workspace.group_smoke_req_ids
# （本模块经 _group_smoke_req_ids 别名直接复用，避免 L2/L3 双份漂移）。
MANAGED_SMOKE_TOOL_RELS = ("game/tools/run_smoke_tests.mjs", "game/tools/build_check.mjs")
BUILD_CACHE_RELS = (
    "game/.godot",
    ".godot",
    "game/node_modules",
    "node_modules",
    "game/package-lock.json",
)


def _cleanup_build_caches(workdir: Path) -> List[str]:
    """Remove transient engine/dependency caches before staging the candidate tree.

    L2 build/smoke may generate Godot editor caches or npm install artifacts; they
    must never be committed as producer files or leak into downstream receipts.
    """
    removed: List[str] = []
    root = Path(workdir)
    for rel in BUILD_CACHE_RELS:
        target = root / rel
        try:
            if target.is_symlink() or target.is_file():
                target.unlink()
                removed.append(rel)
            elif target.is_dir():
                shutil.rmtree(target, ignore_errors=True)
                removed.append(rel)
        except OSError as exc:
            logger.warning("清理构建缓存失败 [%s]: %s", rel, exc)
    return removed


def _inject_bootstrap_harness(
    manager,
    session: SessionState,
    workdir: Path,
    bundle: Any = None,
) -> List[str]:
    """Bootstrap injection order: plugin harness first, then authoritative contracts.

    ``inject_authoritative_replay_harness`` may upgrade runtime_harness (e.g. Godot
    CLI path or engine replay command); writing contracts first would persist the
    stale pre-injection profile into contracts/tech_profile.yaml.
    """
    visual_contract = None
    if bundle is not None:
        from se_contracts.visual_contract import compile_visual_style_contract

        art_gc = getattr(
            getattr(bundle, "art_requirements", None), "global_constraints", None
        )
        gdd_summary: Dict[str, Any] = {}
        try:
            gdd_summary["scope_tier"] = getattr(bundle.manifest, "scope_tier", "")
            sys_gc = getattr(bundle.system_requirements, "global_constraints", {}) or {}
            nfr = sys_gc.get("non_functional_targets", {}) if isinstance(sys_gc, dict) else {}
            if isinstance(nfr, dict):
                for key in ("min_supported_resolution", "base_aspect_ratio"):
                    if key in nfr:
                        gdd_summary[key] = nfr[key]
        except Exception:
            gdd_summary = {}
        visual_contract = compile_visual_style_contract(
            art_gc,
            gdd_summary=gdd_summary,
            engine=getattr(getattr(session, "tech_profile", None), "engine_plugin_id", None),
        )
    try:
        if visual_contract is not None:
            harness_files = inject_authoritative_replay_harness(
                session, workdir, visual_style_contract=visual_contract
            )
        else:
            harness_files = inject_authoritative_replay_harness(session, workdir)
    except TypeError:
        harness_files = inject_authoritative_replay_harness(session, workdir)
    manager.write_contracts_to_main(session, workspace=workdir)
    return list(harness_files or [])


def _git(git, args, *, cwd=None) -> str:
    ok, output = git._run_git(args, cwd=cwd)
    if not ok:
        raise IntegrationError("GIT_ERROR", output or "项目沙箱 Git 操作失败。")
    return output


def _git_bytes(git, args) -> bytes:
    try:
        result = subprocess.run(["git", *args], cwd=git.repo_dir, capture_output=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise IntegrationError("GIT_ERROR", str(exc)) from exc
    if result.returncode:
        raise IntegrationError("GIT_ERROR", result.stderr.decode("utf-8", errors="replace").strip())
    return result.stdout


def _blob_digest(git, commit: str, path: str) -> Optional[str]:
    entry = _git_bytes(git, ["--literal-pathspecs", "ls-tree", "-z", commit, "--", path])
    if not entry:
        return None
    metadata, _, name = entry.rstrip(b"\x00").partition(b"\t")
    mode, kind, oid = metadata.split()
    if name != path.encode("utf-8") or kind != b"blob" or mode not in (b"100644", b"100755"):
        return None
    raw = _git_bytes(git, ["cat-file", "blob", oid.decode("ascii")])
    try:
        return hashlib.sha256(canonical_content_bytes(Path(path), raw)).hexdigest()
    except UnicodeDecodeError:
        return None


def _main_head(git) -> str:
    if not (git.repo_dir / ".git").is_dir():
        raise IntegrationError("PROJECT_REPO", "独立的本地项目 Git 沙箱不存在。")
    if Path(_git(git, ["rev-parse", "--show-toplevel"])).resolve() != git.repo_dir:
        raise IntegrationError("PROJECT_REPO", "当前 Git 根目录与项目沙箱不一致。")
    if _git(git, ["symbolic-ref", "--short", "HEAD"]) != "main":
        raise IntegrationError("PROJECT_BRANCH", "项目沙箱须检出本地 main。")
    return _git(git, ["rev-parse", "HEAD"])


def _clean_main(git) -> str:
    head = _main_head(git)
    dirty = _git(git, ["status", "--porcelain", "--untracked-files=all"])
    if dirty:
        raise IntegrationError("PROJECT_DIRTY", "主工程存在本地改动，请先处理再重试。", {"git_status": dirty})
    return head


def _checked_target(root: Path, path: str, scope: List[str]) -> Path:
    target = root / path
    if not is_path_allowed(path, scope) or not target.resolve().is_relative_to(root.resolve()):
        raise IntegrationError("WRITE_SCOPE", f"文件超出写域：{path}")
    for node in (target, *target.parents):
        if node == root:
            break
        is_junction = getattr(node, "is_junction", None)
        if node.is_symlink() or (callable(is_junction) and is_junction()):
            raise IntegrationError("PATH_LINK", f"集成路径包含链接：{path}")
    return target


def _refresh_managed_smoke_harness(session: SessionState, workdir: Path) -> List[str]:
    """把候选 workdir 的受管冒烟/构建脚本刷新为当前引擎插件模板。

    与 ``refresh_authoritative_replay_harness`` 配套：E8 候选树基于 main 创建，
    可能仍带 bootstrap 时期注入的旧模板（旧版冒烟脚本不支持按 req 作用域过滤）。
    插件不可用或模板缺失时静默跳过，不改变 E8 判定口径。
    """
    engine_plugin_id = str(getattr(session.tech_profile, "engine_plugin_id", "") or "").strip()
    if not engine_plugin_id:
        # P1-3: 引擎缺失明确留痕，不静默按 HTML 冒烟脚本处理。
        logger.warning("E8 冒烟脚本刷新跳过：项目缺少引擎信息 "
                       "(tech_profile.engine_plugin_id)，未默认 HTML 模板")
        return []
    try:
        from engine_plugins.registry import get_engine_plugin_registry

        plugin = get_engine_plugin_registry().resolve(engine_plugin_id)
    except Exception as exc:  # 插件不可用不阻断 E8，由交付物审计单独判定
        logger.warning("E8 冒烟脚本刷新跳过（插件不可用 %s）: %s", engine_plugin_id, exc)
        return []
    # 插件实例由注册中心以文件路径动态加载（模块未必登记在 sys.modules），
    # 这里通过类方法的 globals 取插件模块里的受管工具模板常量。
    plugin_globals = getattr(getattr(type(plugin), "inject_harness", None), "__globals__", {}) or {}
    tool_files = plugin_globals.get("TOOL_FILES")
    if not isinstance(tool_files, dict):
        return []
    refreshed: List[str] = []
    for rel in MANAGED_SMOKE_TOOL_RELS:
        text = tool_files.get(rel)
        if not isinstance(text, str) or not text.strip():
            continue
        target = workdir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="\n")
        refreshed.append(rel)
    return refreshed


def _l2_cache_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _l2_cache_text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _l2_cache_meta(
    qa_config: Dict[str, Any], *, is_mock_mode: bool, allow_config_bound_reuse: bool
) -> Dict[str, Any]:
    """Collect the version/runtime binding that invalidates L2 reuse.

    - prompt revision: explicit qa_prompt_version/prompt_version declaration or
      the built-in constant, plus the actual sha256 of the built prompt;
    - rule revision: explicit qa_rule_version/rule_version declaration or the
      built-in constant, plus a digest of the bound rule implementation source;
    - runtime identity: qa_runtime_version / deployment_id / effective_model
      declared by the caller. Live reuse is conservative when all are absent
      (unless an explicit legacy opt-in is passed).
    """
    cfg = qa_config if isinstance(qa_config, dict) else {}
    route = l2_qa.resolve_l2_qa_route(cfg, is_mock_mode=bool(is_mock_mode))
    runtime_version = _l2_cache_text(cfg.get("qa_runtime_version")) or _l2_cache_text(cfg.get("runtime_version"))
    deployment_id = _l2_cache_text(cfg.get("qa_deployment_id")) or _l2_cache_text(cfg.get("deployment_id"))
    declared_effective_model = _l2_cache_text(cfg.get("effective_model")) or _l2_cache_text(
        cfg.get("effective_qa_model")
    )
    runtime_identity_present = bool(runtime_version or deployment_id or declared_effective_model)
    cache_eligible = bool(is_mock_mode or runtime_identity_present or allow_config_bound_reuse)
    expected_effective_model = (
        "" if is_mock_mode else (declared_effective_model or str(route.get("model") or ""))
    )
    api_base = l2_qa._redact_l2_qa_text(str(route.get("api_base") or ""))
    vision_enabled = bool(route.get("vision_enabled")) and not bool(is_mock_mode)
    return {
        "prompt_version": l2_qa.get_l2_prompt_version(cfg),
        "rule_version": l2_qa.get_l2_rule_version(cfg),
        "rule_impl_digest": l2_qa.get_l2_rule_implementation_digest(),
        "runtime_version": runtime_version,
        "deployment_id": deployment_id,
        "declared_effective_model": declared_effective_model,
        "expected_effective_model": expected_effective_model,
        "runtime_identity_present": runtime_identity_present,
        "cache_eligible": cache_eligible,
        "vision_enabled": vision_enabled,
        "runtime": {
            "eligible": cache_eligible,
            "runtime_identity_present": runtime_identity_present,
            "runtime_version": runtime_version,
            "deployment_id": deployment_id,
            "declared_effective_model": declared_effective_model,
            "expected_effective_model": expected_effective_model,
            "configured_model": str(route.get("model") or ""),
            "fallback_model": str(route.get("fallback_model") or ""),
            "provider": str(route.get("provider") or ""),
            "api_base": api_base,
            "vision_enabled": vision_enabled,
        },
    }


def _l2_source_receipt(
    group_entry: Dict[str, Any], review_provenance: Optional[Dict[str, Any]]
) -> Dict[str, str]:
    """Credential-free source receipt metadata for an L2 review report.

    The E8 delivery receipt itself is produced after L2, so there is no E8
    receipt id yet at review time. We bind the stable identifiers available at
    intake: authorization id, group id, candidate id, package/manifest hashes.
    Only allowlisted scalar fields are copied (never arbitrary payload data).
    """
    raw = review_provenance if isinstance(review_provenance, dict) else {}
    receipt: Dict[str, str] = {"origin": "receive_e8_package" if raw else "run_l2_group_reviews"}
    for key in ("group_id", "candidate_id", "package_sha256", "authorization_id", "manifest_sha256"):
        value = raw.get(key)
        if value is None and key == "group_id":
            value = group_entry.get("group_id")
        text = _l2_cache_text(value)
        if text:
            receipt[key] = l2_qa._redact_l2_qa_text(text)[:256]
    return receipt


def _l2_source_receipt_id(receipt: Dict[str, str]) -> str:
    return "l2-src-" + stable_json_sha256(receipt)[:20]


def _l2_source_report_id(source_receipt_id: str, task_id: str, review_key: str) -> str:
    return "l2-report-" + stable_json_sha256(
        {"source_receipt_id": source_receipt_id, "task_id": task_id, "review_key": review_key}
    )[:24]


_L2_KEY_CONTEXT_FIELDS = (
    "spec_version",
    "requirement",
    "discipline_global_constraints",
    "gdd_module",
    "state_event_contract",
    "asset_schema",
    "canon_entries",
    "adr_entries",
    "reference_images",
    "reuse_references",
    "upstream_artifacts",
    "scenarios_readonly",
    "tech_profile_excerpt",
    "writable_paths",
    "output_contract",
    "acceptance_criteria",
    "previous_failures",
    "guidance_notes",
    "injected_faults",
    "understanding_echo",
    "system_interaction_matrix",
)


def _l2_task_context_snapshot(task: Any, t_ctx: Dict[str, Any]) -> Dict[str, Any]:
    """Stable QA-visible/task context for the cache key.

    Excludes volatile attempt counters and remaining-budget/limits so that
    unchanged work can still be reused across E8 rounds, while any change to
    acceptance criteria, requirement, canon/ADR, guidance, contracts or other
    substantive task context invalidates reuse.
    """
    snapshot: Dict[str, Any] = {
        key: t_ctx[key] for key in _L2_KEY_CONTEXT_FIELDS if key in t_ctx
    }
    snapshot["task"] = {
        "task_id": task.task_id,
        "title": task.title,
        "kind": task.kind.value if hasattr(task.kind, "value") else task.kind,
        "role": task.role,
        "req_id": task.req_id,
        "gdd_ref": task.gdd_ref,
        "reuse_group": task.reuse_group,
        "depends_on": list(task.depends_on),
        "writable_paths": list(task.writable_paths),
        "scenario_paths": list(task.scenario_paths),
        "guidance_notes": list(task.guidance_notes),
    }
    return snapshot


def _l2_previous_report_reusable(
    previous_report: Any,
    review_key: str,
    *,
    is_mock_mode: bool,
    expected_effective_model: str,
    prompt_version: str,
    rule_version: str,
    prompt_digest: str,
    rule_impl_digest: str,
    task_context_digest: str,
    runtime_version: str,
    deployment_id: str,
    runtime_identity_present: bool,
    allow_config_bound_reuse: bool = False,
) -> Tuple[bool, str]:
    """Decide whether a previous L2 report can be reused.

    The review_key already binds inputs/config/versions. This second gate
    validates the audit trail and the effective-model selection, and refuses
    reuse when the prior report lacks source/version provenance or when live
    runtime identity was never declared.
    """
    if not isinstance(previous_report, dict):
        return False, "missing_previous_report"
    decision = str(previous_report.get("decision") or "")
    if decision != "PASS":
        return False, f"previous_decision_{decision or 'missing'}"
    if previous_report.get("review_key") != review_key:
        return False, "review_key_mismatch"
    if not is_mock_mode and not runtime_identity_present and not allow_config_bound_reuse:
        return False, "missing_runtime_identity"
    audit = previous_report.get("review_audit")
    if not isinstance(audit, dict):
        return False, "missing_review_audit"
    if audit.get("schema_version") != l2_qa.L2_QA_CACHE_SCHEMA_VERSION:
        return False, "audit_schema_mismatch"
    source_report_id = str(audit.get("source_report_id") or "").strip()
    source_receipt_id = str(audit.get("source_receipt_id") or "").strip()
    receipt = audit.get("source_receipt")
    if (
        not source_report_id
        or not source_receipt_id
        or not isinstance(receipt, dict)
        or not str(receipt.get("origin") or "").strip()
    ):
        return False, "missing_source_audit"
    reviewed_at = str(audit.get("reviewed_at") or "").strip()
    if not reviewed_at:
        return False, "missing_reviewed_at"
    try:
        parsed_reviewed_at = datetime.fromisoformat(reviewed_at.replace("Z", "+00:00"))
    except ValueError:
        return False, "invalid_reviewed_at"
    if parsed_reviewed_at.tzinfo is None:
        return False, "missing_reviewed_at_timezone"
    prev_effective = str(
        audit.get("effective_model") or previous_report.get("reviewer_model") or ""
    ).strip()
    if not prev_effective:
        return False, "missing_effective_model"
    if str(audit.get("prompt_version") or "") != prompt_version:
        return False, "prompt_version_mismatch"
    if str(audit.get("rule_version") or "") != rule_version:
        return False, "rule_version_mismatch"
    if str(audit.get("prompt_digest") or "") != prompt_digest:
        return False, "prompt_digest_mismatch"
    if str(audit.get("rule_impl_digest") or "") != rule_impl_digest:
        return False, "rule_impl_digest_mismatch"
    if str(audit.get("task_context_digest") or "") != task_context_digest:
        return False, "task_context_digest_mismatch"
    if not is_mock_mode:
        if str(audit.get("runtime_version") or "") != runtime_version:
            return False, "runtime_version_mismatch"
        if str(audit.get("deployment_id") or "") != deployment_id:
            return False, "deployment_id_mismatch"
        if expected_effective_model and prev_effective != expected_effective_model:
            return False, "effective_model_changed"
    return True, "unchanged"


def run_l2_group_reviews(
    session: SessionState,
    bundle: HandoffBundle,
    group_entry: Dict[str, Any],
    artifacts: Dict[str, Dict[str, Any]],
    workdir: Path,
    l1_reports: Dict[str, Any],
    *,
    is_mock_mode: bool,
    qa_config: Dict[str, Any],
    extra_review_files: Optional[List[str]] = None,
    previous_l2_reports: Optional[Dict[str, Any]] = None,
    review_provenance: Optional[Dict[str, Any]] = None,
    allow_config_bound_reuse: bool = False,
    published_plan: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Run independent L2 QA for each delivered task, isolating per-task model failures.

    A single QA model timeout/failure records a structured error for that task and
    leaves the remaining tasks' review reports intact so callers can retry later.
    extra_review_files 是注入/编排生成的受管文件（如 bootstrap harness 注入的
    game/tools/*.mjs 与改写后的 game/package.json），必须一并纳入 L2 审阅文件清单，
    否则 QA 看到的 workdir（package.json scripts）与 changed_files 不一致。

    R-04: reuse is a per-task cache keyed on everything the reviewer saw
    (declared files, L1, extra managed files, sanitized qa_config, prompt/rule
    versions and implementations, runtime/deployment/effective-model binding,
    acceptance/task context via the actual built prompt). Only a prior PASS with
    a matching key and an intact audit trail is reused; any other task reruns.
    """
    from se_contracts.schemas import Level1Report

    l2_reports: Dict[str, Any] = {}
    l2_errors: Dict[str, Any] = {}
    req_defect_findings: List[Dict[str, Any]] = []
    l2_failures: List[str] = []
    # v6.3: structured per-task rework feedback so L3 only re-produces the failed
    # subset instead of discarding already-approved items in the same authorization.
    l2_feedback: Dict[str, List[str]] = {}
    l2_reused: List[str] = []
    cache_decisions: Dict[str, Dict[str, Any]] = {}
    cross_scope_upstream_findings: List[Dict[str, Any]] = []
    group_task_ids = {str(t) for t in (group_entry.get("task_ids") or [])}
    current_group_id = str(group_entry.get("group_id") or "")
    group_write_scope = l2_qa.l2_group_write_scope(session, group_entry)
    package_changed_paths = l2_qa.l2_package_changed_paths(artifacts)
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
        "readonly_managed_paths": sorted(
            extra_review_set - set(package_changed_paths)
        ),
    }
    # R-04: per-task reuse when everything the reviewer saw/depended on is
    # unchanged. The key binds declared files, L1, extra managed files, the
    # sanitized QA config, the actual built prompt, prompt/rule versions and rule
    # implementation, and the declared runtime/deployment/effective-model route.
    # A missing or mismatching key/audit -> rerun the real review.
    qa_cfg = qa_config if isinstance(qa_config, dict) else {}
    cache_meta = _l2_cache_meta(
        qa_cfg,
        is_mock_mode=bool(is_mock_mode),
        allow_config_bound_reuse=bool(allow_config_bound_reuse),
    )
    sanitized_qa_config = l2_qa.sanitize_l2_qa_config(qa_cfg)
    source_receipt = _l2_source_receipt(group_entry, review_provenance)
    source_receipt_id = _l2_source_receipt_id(source_receipt)
    vision_enabled = bool(cache_meta.get("vision_enabled"))
    extra_digest: Dict[str, str] = {}
    for rel in extra_review_files or []:
        norm_rel = str(rel).replace("\\", "/")
        if norm_rel and norm_rel not in extra_digest and (workdir / norm_rel).is_file():
            extra_digest[norm_rel] = compute_file_sha256(workdir / norm_rel)

    def _feedback_bucket(tid: str) -> List[str]:
        return l2_feedback.setdefault(tid, [])

    for tid in sorted(group_entry.get("task_ids") or []):
        task = session.tasks.get(tid)
        if task is None or tid not in artifacts:
            continue
        t_files = [str(f["path"]) for f in (artifacts[tid].get("files") or [])]
        for rel in extra_review_files or []:
            norm_rel = str(rel).replace("\\", "/")
            if norm_rel and norm_rel not in t_files and (workdir / norm_rel).is_file():
                t_files.append(norm_rel)
        t_l1_data = l1_reports.get(tid)
        if not t_l1_data:
            continue
        previous_report = (previous_l2_reports or {}).get(tid)
        review_key = ""
        t_ctx = None
        prompt_digest = ""
        cache_miss_reason = ""
        try:
            t_ctx = pack_task_context(session, bundle, task, published_plan=published_plan)
            if is_runtime_integ_task(task.task_id):
                # L2 QA 与 L3 生产/审校同口径：INTEG-RUNTIME 需要真实联调需求/AC/
                # 契约面（含 system_req_ids），否则 rule_runtime 装配与真实声明
                # 加载门会因缺少声明集合被静默放宽。
                t_ctx = enrich_integ_context(t_ctx, session, bundle)
            l1_model = Level1Report.model_validate(t_l1_data)
            prompt_messages = l2_qa.build_l2_review_messages(
                task,
                t_ctx,
                l1_model,
                workdir,
                t_files,
                vision_enabled=vision_enabled,
                # L2-4: 完整候选清单随 payload 下发给组级 QA（与摘录文件同一清单）。
                candidate_files=list(t_files),
                bundle=bundle,
            )
            prompt_digest = stable_json_sha256(prompt_messages)
            context_digest = stable_json_sha256(_l2_task_context_snapshot(task, t_ctx))
            review_key = stable_json_sha256(
                {
                    "cache_schema": l2_qa.L2_QA_CACHE_SCHEMA_VERSION,
                    "task_id": tid,
                    "files": sorted(
                        (str(f.get("path") or ""), str(f.get("sha256") or ""))
                        for f in (artifacts[tid].get("files") or [])
                        if isinstance(f, dict)
                    ),
                    "l1": t_l1_data,
                    "extra": extra_digest,
                    "qa_config": sanitized_qa_config,
                    "is_mock_mode": bool(is_mock_mode),
                    "prompt": {
                        "version": cache_meta["prompt_version"],
                        "digest": prompt_digest,
                    },
                    "context": {
                        "digest": context_digest,
                    },
                    "rules": {
                        "version": cache_meta["rule_version"],
                        "impl_digest": cache_meta["rule_impl_digest"],
                    },
                    "runtime": cache_meta["runtime"],
                }
            )
            reusable, reuse_reason = _l2_previous_report_reusable(
                previous_report,
                review_key,
                is_mock_mode=bool(is_mock_mode),
                expected_effective_model=cache_meta["expected_effective_model"],
                prompt_version=cache_meta["prompt_version"],
                rule_version=cache_meta["rule_version"],
                prompt_digest=prompt_digest,
                rule_impl_digest=cache_meta["rule_impl_digest"],
                task_context_digest=context_digest,
                runtime_version=cache_meta["runtime_version"],
                deployment_id=cache_meta["deployment_id"],
                runtime_identity_present=cache_meta["runtime_identity_present"],
                allow_config_bound_reuse=bool(allow_config_bound_reuse),
            )
            if reusable:
                now_iso = _l2_cache_now_iso()
                cached = copy.deepcopy(previous_report)
                previous_audit = dict(cached.get("review_audit") or {})
                previous_audit["cache_status"] = "reused"
                previous_audit["reused_at"] = now_iso
                try:
                    previous_audit["reuse_count"] = int(previous_audit.get("reuse_count") or 0) + 1
                except (TypeError, ValueError):
                    previous_audit["reuse_count"] = 1
                cached["review_audit"] = previous_audit
                cached["reused"] = True
                cached["reused_at"] = now_iso
                # Keep the ORIGINAL review time/effective model/versions/source;
                # only cache_status/reused_at/reuse_count describe this reuse.
                cached["reviewed_at"] = previous_audit.get("reviewed_at")
                cached["effective_model"] = previous_audit.get("effective_model")
                cached["source_report_id"] = previous_audit.get("source_report_id")
                cached["prompt_version"] = previous_audit.get("prompt_version")
                cached["rule_version"] = previous_audit.get("rule_version")
                l2_reports[tid] = cached
                l2_reused.append(tid)
                cache_decisions[tid] = {
                    "cache_hit": True,
                    "reason": reuse_reason,
                    "review_key": review_key,
                    "source_report_id": previous_audit.get("source_report_id"),
                    "reviewed_at": previous_audit.get("reviewed_at"),
                    "effective_model": previous_audit.get("effective_model"),
                }
                continue
            # Distinguish "no prior review set at all" (first review) from
            # "a prior review set exists but this task is absent from it".
            cache_miss_reason = (
                "fresh_review" if not previous_l2_reports else reuse_reason
            )
            l2_rep = run_level2_qa(
                task,
                t_ctx,
                l1_model,
                bundle,
                workdir,
                changed_files=t_files,
                candidate_files=list(t_files),
                raise_on_invalid_checks=True,
                is_mock_mode=is_mock_mode,
                qa_config=qa_config or {},
                review_scope=review_scope,
            )
        except Exception as exc:
            if isinstance(exc, OrchestratorError):
                error_code = exc.code
                message = exc.message
                details = exc.details
            else:
                error_code = "ERR_L2_QA_MODEL_FAILED"
                message = str(exc)
                details = {}
            error_entry = {
                "task_id": tid,
                "error_code": error_code,
                "category": "qa_transport_error",
                "error_type": type(exc).__name__,
                "message": message[:1000],
                "details": details if isinstance(details, dict) else {},
                "model": (qa_config or {}).get("model"),
            }
            l2_errors[tid] = error_entry
            error_review_key = review_key or stable_json_sha256(
                {
                    "task_id": tid,
                    "cache_schema": l2_qa.L2_QA_CACHE_SCHEMA_VERSION,
                    "prompt_build_failed": True,
                    "is_mock_mode": bool(is_mock_mode),
                }
            )
            l2_reports[tid] = {
                "decision": "ERROR",
                "reviewer_model": str((qa_config or {}).get("model") or "l2-qa"),
                "findings": [],
                "notes": f"L2 QA 模型调用失败：{message}",
                "error": error_entry,
                "review_key": error_review_key,
                "reused": False,
            }
            cache_decisions[tid] = {
                "cache_hit": False,
                "reason": cache_miss_reason or "review_error",
                "review_key": error_review_key,
            }
            logger.warning("E8 L2 QA model call failed [task=%s]: %s", tid, message[:300])
            continue
        report_entry = l2_rep.model_dump(mode="json")
        report_entry["review_key"] = review_key
        report_entry["reused"] = False
        reviewed_at = _l2_cache_now_iso()
        source_report_id = _l2_source_report_id(source_receipt_id, tid, review_key)
        effective_model = str(
            report_entry.get("reviewer_model") or cache_meta["expected_effective_model"] or ""
        )
        review_audit = {
            "schema_version": l2_qa.L2_QA_CACHE_SCHEMA_VERSION,
            "cache_status": "fresh",
            "review_key": review_key,
            "source_report_id": source_report_id,
            "source_receipt_id": source_receipt_id,
            "source_receipt": dict(source_receipt),
            "reviewed_at": reviewed_at,
            "effective_model": effective_model,
            "configured_model": cache_meta["runtime"]["configured_model"],
            "fallback_model": cache_meta["runtime"]["fallback_model"],
            "declared_effective_model": cache_meta["declared_effective_model"] or None,
            "runtime_version": cache_meta["runtime_version"] or None,
            "deployment_id": cache_meta["deployment_id"] or None,
            "prompt_version": cache_meta["prompt_version"],
            "rule_version": cache_meta["rule_version"],
            "prompt_digest": prompt_digest,
            "task_context_digest": context_digest,
            "rule_impl_digest": cache_meta["rule_impl_digest"],
            "cache_eligible": cache_meta["cache_eligible"],
            "runtime_identity_present": cache_meta["runtime_identity_present"],
            "is_mock_mode": bool(is_mock_mode),
        }
        report_entry["review_audit"] = review_audit
        report_entry["reviewed_at"] = reviewed_at
        report_entry["effective_model"] = effective_model
        report_entry["source_report_id"] = source_report_id
        report_entry["prompt_version"] = cache_meta["prompt_version"]
        report_entry["rule_version"] = cache_meta["rule_version"]
        l2_reports[tid] = report_entry
        cache_decisions[tid] = {
            "cache_hit": False,
            "reason": cache_miss_reason or "fresh_review",
            "review_key": review_key,
            "source_report_id": source_report_id,
            "reviewed_at": reviewed_at,
            "effective_model": effective_model,
            "prompt_digest": prompt_digest,
            "rule_impl_digest": cache_meta["rule_impl_digest"],
        }
        if l2_rep.decision != "PASS":
            failed_findings = [f for f in l2_rep.findings if f.result == "FAIL"]
            blocking_failed: List[Any] = []
            scoped_records: List[Dict[str, Any]] = []
            task_has_req_defect = False
            if not failed_findings:
                l2_failures.append(f"[{tid}] L2 QA 判定失败：{l2_rep.notes or l2_rep.decision}")
                _feedback_bucket(tid).append(f"L2 QA 判定失败：{l2_rep.notes or l2_rep.decision}")
            for finding in failed_findings:
                if finding.defect_type == "REQUIREMENT_DEFECT" or getattr(finding, "category", None) == "REQUIREMENT_DEFECT":
                    req_defect_findings.append(
                        {"task_id": tid, "finding": finding.model_dump(mode="json")}
                    )
                    task_has_req_defect = True
                    continue
                classification = l2_qa.classify_single_package_l2_finding(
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
                    l2_qa.mark_report_finding_cross_scope(report_entry, finding, record)
                    continue
                blocking_failed.append(finding)
            for finding in blocking_failed:
                # v6.3: keep the legacy "[TID] ..." wire form (L3's existing
                # parser routes it to the right item) but append fix_hint so
                # the producer actually receives the actionable advice, not
                # just the symptom evidence.
                legacy_text = finding.evidence or finding.fix_hint or finding.ac_id
                if finding.fix_hint and finding.fix_hint != legacy_text:
                    legacy_text = f"{legacy_text}；修复建议：{finding.fix_hint}"
                l2_failures.append(f"[{tid}] {legacy_text}")
                parts: List[str] = []
                if getattr(finding, "ac_id", None):
                    parts.append(f"验收项 {finding.ac_id}")
                if getattr(finding, "fix_hint", None):
                    parts.append(f"修复建议：{finding.fix_hint}")
                if getattr(finding, "evidence", None):
                    parts.append(f"证据：{finding.evidence}")
                message = "；".join(parts) or "L2 QA 未通过，请按验收标准修复。"
                bucket = _feedback_bucket(tid)
                if message not in bucket:
                    bucket.append(message)
            if scoped_records:
                report_entry["cross_scope_upstream_findings"] = scoped_records
                if blocking_failed or task_has_req_defect:
                    report_entry["blocking_decision"] = "FAIL"
                else:
                    report_entry["original_decision"] = l2_rep.decision
                    report_entry["decision"] = "PASS"
                    report_entry["blocking_decision"] = "PASS"
    return {
        "reports": l2_reports,
        "errors": l2_errors,
        "requirement_defects": req_defect_findings,
        "failures": l2_failures,
        "cross_scope_upstream_findings": cross_scope_upstream_findings,
        "feedback": {tid: msgs for tid, msgs in sorted(l2_feedback.items()) if msgs},
        "reused_task_ids": sorted(l2_reused),
        "cache_decisions": cache_decisions,
    }


def _decode_file_bytes(entry: Dict[str, Any], blob_store: Optional[ArtifactBlobStore]) -> bytes:
    if "text" in entry and entry["text"] is not None:
        return entry["text"].encode("utf-8")
    if "content_b64" in entry or "storage_ref" in entry:
        return decode_artifact_entry(entry, blob_store=blob_store)
    if "base64" in entry and entry["base64"] is not None:
        return b64decode(entry["base64"])
    raise IntegrationError("FILE_DIGEST", f"制品缺少内容或外部引用：{entry.get('path')}")


def _verify_candidate_files(git, commit: str, expected: Dict[str, str]) -> None:
    for path, sha in sorted(expected.items()):
        actual = _blob_digest(git, commit, path)
        if actual != sha:
            raise IntegrationError(
                "CANDIDATE_FILE_DIGEST",
                f"候选提交缺少文件或摘要不符：{path}",
                {"path": path, "expected": sha, "actual": actual},
            )


def check_delta_workspace(manager: WorkspaceManager, session: SessionState) -> None:
    _clean_main(manager.git_for(session.project_id))


def receive_e8_package(
    manager: WorkspaceManager,
    session: SessionState,
    bundle: HandoffBundle,
    *,
    group_entry: Dict[str, Any],
    delivery_payload: Dict[str, Any],
    artifacts: Dict[str, Dict[str, Any]],
    blob_store: Optional[ArtifactBlobStore] = None,
    qa_config: Optional[Dict[str, Any]] = None,
    is_mock_mode: bool = True,
    require_real_e8: bool = False,
    enforce_deliverable_audit: bool = False,
    previous_l2_reports: Optional[Dict[str, Any]] = None,
    published_plan: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Import an E8 delivery into an isolated candidate worktree and run L1 + build/smoke + L2 QA.

    Returns a structured receipt with `verdict` in {"TECH_ACCEPTED", "TECH_REJECTED", "SUSPENDED_REQ_DEFECT"}.
    """
    git = manager.git_for(session.project_id)
    base = _clean_main(git)
    group_id = group_entry["group_id"]
    group_kind = group_entry.get("group_kind", "production")
    gdd_ref = group_entry.get("gdd_ref", "")
    candidate_id = str(delivery_payload.get("candidate_id") or f"cand-{group_id}")
    package_sha = str(delivery_payload.get("package_sha256") or "")

    vroot = manager.verification_root(session.project_id)
    with TemporaryDirectory(prefix="e8-cand-", dir=vroot) as temp:
        workdir = Path(temp) / "candidate"
        if not git.create_worktree(workdir, base):
            raise IntegrationError("WORKTREE_CREATE", "无法创建基于工程 HEAD 的隔离候选工作树。")
        try:
            imported_paths: List[str] = []
            expected_files: Dict[str, str] = {}
            managed_outputs: Dict[str, str] = {}
            l1_reports: Dict[str, Any] = {}
            l2_reports: Dict[str, Any] = {}
            req_defect_findings: List[Dict[str, Any]] = []
            l1_failures: List[str] = []
            l2_failures: List[str] = []
            # 0. 刷新受管权威回放器模板（bootstrap 与 production 全组别生效）。
            # 候选 workdir 基于 main 创建，可能仍带有旧 bootstrap 注入的历史模板；
            # 必须在 L1 回放之前刷新，且刷新结果纳入 managed_outputs/changed_files，
            # 保证 QA 看到的 workdir 与 L1 一致、候选提交随后可把新模板带回 main。
            refreshed_harness = refresh_authoritative_replay_harness(
                workdir, (getattr(session.tech_profile, "runtime_harness", None) or {}).get("scenario_replay", "")
            )
            if refreshed_harness:
                hsha = compute_file_sha256(workdir / refreshed_harness)
                expected_files[refreshed_harness] = hsha
                managed_outputs[refreshed_harness] = hsha
                refreshed_path = workdir / refreshed_harness
                for sibling_name in ("rule_runtime.mjs", "rule_runtime.gd"):
                    sibling_fp = refreshed_path.with_name(sibling_name)
                    if sibling_fp.is_file() and not sibling_fp.is_symlink():
                        sibling_rel = sibling_fp.relative_to(workdir).as_posix()
                        sibling_sha = compute_file_sha256(sibling_fp)
                        expected_files[sibling_rel] = sibling_sha
                        managed_outputs[sibling_rel] = sibling_sha
            # 0b. 同步刷新受管冒烟/构建脚本（旧 bootstrap 模板不支持按 req 作用域过滤）。
            for rel in _refresh_managed_smoke_harness(session, workdir):
                tsha = compute_file_sha256(workdir / rel)
                expected_files[rel] = tsha
                managed_outputs[rel] = tsha

            policies = group_entry.get("item_policies") or {}
            expected_ids = set(group_entry.get("task_ids") or [])
            landing_sources: Dict[str, str] = {}
            for source_tid, policy in policies.items():
                if str((policy or {}).get("landing") or "none").lower() == "required":
                    landing_id = f"SYS-LND-{source_tid}"
                    expected_ids.add(landing_id)
                    landing_sources[landing_id] = str(source_tid)
            actual_ids = set(artifacts)
            if actual_ids != expected_ids:
                missing = sorted(expected_ids - actual_ids)
                extra = sorted(actual_ids - expected_ids)
                raise IntegrationError(
                    "E8_TASK_SET_MISMATCH",
                    "E8 交付项集合与派单授权不一致。",
                    {"missing": missing, "extra": extra},
                )

            # 1. Import and hash-verify every delivered file within its authorized write scope
            seen_paths: set[str] = set()
            for tid, artifact in sorted(artifacts.items()):
                task = session.tasks.get(tid)
                policy = policies.get(tid)
                if not isinstance(artifact, dict):
                    raise IntegrationError("E8_ARTIFACT_INVALID", f"交付项 {tid} 不是有效工件对象。")
                artifact_id = artifact.get("artifact_id")
                if artifact_id is not None and artifact_id != tid:
                    raise IntegrationError(
                        "E8_ARTIFACT_ID",
                        f"交付项 {tid} 的 artifact_id 不匹配。",
                        {"expected": tid, "actual": artifact_id},
                    )
                files = artifact.get("files")
                if not isinstance(files, list) or not files:
                    raise IntegrationError("E8_ARTIFACT_INVALID", f"交付项 {tid} 缺少文件清单。")
                file_hashes: Dict[str, str] = {}
                for entry in files:
                    if not isinstance(entry, dict) or not entry.get("path") or not entry.get("sha256"):
                        raise IntegrationError("E8_ARTIFACT_INVALID", f"交付项 {tid} 的文件条目缺少 path/sha256。")
                    file_hashes[str(entry["path"])] = str(entry["sha256"])
                declared_sha = artifact.get("sha256")
                if declared_sha is not None and declared_sha != stable_json_sha256(file_hashes):
                    raise IntegrationError(
                        "E8_ARTIFACT_DIGEST",
                        f"交付项 {tid} 的工件摘要不符。",
                        {"expected": stable_json_sha256(file_hashes), "actual": declared_sha},
                    )
                if tid in landing_sources:
                    scope = [f"game/data/landings/{landing_sources[tid].lower()}/"]
                elif task is not None:
                    scope = list((policy or {}).get("write_scope") or task.writable_paths)
                else:
                    raise IntegrationError("E8_TASK_SET_MISMATCH", f"交付项不属于派单任务: {tid}")
                manifest_files: List[ArtifactFile] = []
                for entry in files:
                    raw_path = str(entry["path"])
                    norm_path = PurePosixPath(raw_path.replace("\\", "/")).as_posix()
                    if "\\" in raw_path or raw_path != norm_path or norm_path.startswith(("/", "../")) or norm_path in ("", "."):
                        raise IntegrationError("E8_PATH_NOT_CANONICAL", f"交付文件路径未规范化：{raw_path}")
                    path = norm_path
                    expected_sha = str(entry["sha256"])
                    if path in seen_paths:
                        raise IntegrationError("E8_DUPLICATE_PATH", f"多个交付项声明了同一路径：{path}")
                    seen_paths.add(path)
                    raw = _decode_file_bytes(entry, blob_store)
                    target = _checked_target(workdir, path, scope)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(raw)
                    actual_sha = compute_file_sha256(target)
                    if actual_sha != expected_sha:
                        raise IntegrationError(
                            "FILE_DIGEST",
                            f"导入文件摘要不符：{path}",
                            {"path": path, "expected": expected_sha, "actual": actual_sha},
                        )
                    imported_paths.append(path)
                    expected_files[path] = actual_sha
                    manifest_files.append(ArtifactFile(path=path, sha256=actual_sha))

                # 2. Run authoritative L1 deterministic check for each source task
                if task is not None:
                    manifest = ArtifactManifest(
                        task_id=task.task_id,
                        attempt=int(artifact.get("version") or 1),
                        files=manifest_files,
                    )
                    from se_contracts.acceptance_contract import frozen_numeric_grounding_mode

                    l1 = run_level1_checks(
                        session,
                        bundle,
                        task,
                        manifest,
                        workdir,
                        [f.path for f in manifest_files],
                        is_mock_mode=(is_mock_mode and not require_real_e8),
                        numeric_grounding_mode=frozen_numeric_grounding_mode(published_plan),
                    )
                    l1_reports[tid] = l1.model_dump(mode="json")
                    if not l1.passed:
                        l1_failures.extend(f"[{tid}] {msg}" for msg in l1.failed_checks)

            if l1_failures:
                raise IntegrationError("E8_L1_FAILED", "; ".join(l1_failures[:5]), {"failures": l1_failures, "l1": l1_reports})

            # 3. For BOOTSTRAP (TECH-001): ensure contracts/ and inject authoritative scenario_replay.mjs (Option 4A)
            if group_kind == "bootstrap":
                # 先注入插件 harness（可能升级 tech_profile.runtime_harness），再写 contracts。
                harness_files = _inject_bootstrap_harness(manager, session, workdir, bundle)
                for rel in (*CONTRACT_PATHS, *harness_files):
                    fp = workdir / rel
                    if fp.is_file():
                        sha = compute_file_sha256(fp)
                        expected_files[rel] = sha
                        managed_outputs[rel] = sha
            elif gdd_ref:
                # 4. Option 2B: deterministically write module_binding.json & regenerate shared game/src/generated/*.json
                binding_rel = manager.write_deterministic_module_binding(session, gdd_ref, workspace=workdir)
                bsha = compute_file_sha256(workdir / binding_rel)
                expected_files[binding_rel] = bsha
                managed_outputs[binding_rel] = bsha
            # else: 非模块组（如 TG-INTEG-RUNTIME，group_kind=integration,
            # gdd_ref=None）没有模块绑定文件；其产物是跨模块运行时集成包，
            # 只做 L1/E8 校验与共享生成文件重建，不伪造 module_binding。

            manager.regenerate_shared_generated_files(session, workspace=workdir)
            for rel in GENERATED_PATHS:
                fp = workdir / rel
                if not fp.is_file():
                    raise IntegrationError("REQUIRED_OUTPUT", f"缺少编排生成的共享汇总文件：{rel}")
                gsha = compute_file_sha256(fp)
                expected_files[rel] = gsha
                managed_outputs[rel] = gsha

            # 注入/编排生成的受管文件也是 L2 QA 实际审阅的 workdir 快照的一部分。
            # 将它们纳入 L1 报告的 changed_files 与 L2 QA 文件清单，避免 QA 看到
            # 改写后的 package.json scripts 却拿不到对应 tools/*.mjs 而误判“悬空脚本”。
            review_extra_files = sorted(managed_outputs.keys())
            for tid in group_entry.get("task_ids") or []:
                rep = l1_reports.get(tid)
                if not isinstance(rep, dict):
                    continue
                details = dict(rep.get("details") or {})
                merged_files = list(details.get("changed_files") or [])
                added_managed = [rel for rel in review_extra_files if rel not in merged_files]
                for rel in added_managed:
                    merged_files.append(rel)
                details["changed_files"] = merged_files
                if added_managed:
                    details["managed_injection_files"] = added_managed
                rep["details"] = details

            # 5. For production groups, run INTEG L1 check over the deterministic module_binding.json
            if group_kind != "bootstrap" and gdd_ref:
                import re as _re

                if not _re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", str(gdd_ref)) or ".." in str(gdd_ref):
                    raise IntegrationError("PATH_TRAVERSAL", f"非法 gdd_ref: {gdd_ref!r}")
                integ_task = session.tasks.get(f"INTEG-{gdd_ref}")
                if integ_task is not None:
                    binding_rel = f"game/src/modules/{str(gdd_ref).lower()}/module_binding.json"
                    binding_manifest = ArtifactManifest(
                        task_id=integ_task.task_id,
                        attempt=1,
                        files=[ArtifactFile(path=binding_rel, sha256=expected_files[binding_rel])],
                    )
                    integ_l1 = run_level1_checks(
                        session,
                        bundle,
                        integ_task,
                        binding_manifest,
                        workdir,
                        [binding_rel],
                        is_mock_mode=(is_mock_mode and not require_real_e8),
                        run_integ_replay=True,
                    )
                    l1_reports[integ_task.task_id] = integ_l1.model_dump(mode="json")
                    if not integ_l1.passed:
                        raise IntegrationError(
                            "INTEG_L1_FAILED",
                            "; ".join(integ_l1.failed_checks[:5]),
                            {"integ_l1": integ_l1.model_dump(mode="json")},
                        )

            # 6. Run build + smoke (honors require_real_e8 in BOTH local and remote modes!)
            # 冒烟按执行组作用域过滤（与 L3 共用 group_smoke_req_ids 单一事实源）：
            # M01 只跑 SYS-001 的场景；bootstrap/纯资产组使用显式非空隔离令牌，
            # 严格跳过尚未生产的下游 tests/integration/。
            smoke_req_ids = _group_smoke_req_ids(session, group_entry)
            bs_ok, bs_rec, bs_log = manager.run_build_and_smoke(
                session,
                target_dir=workdir,
                stage="E8_RECEIPT",
                target_id=group_id,
                attempt=1,
                is_mock_mode=(is_mock_mode and not require_real_e8),
                force_run=require_real_e8,
                integration_base=base,
                require_both=require_real_e8,
                smoke_req_ids=smoke_req_ids,
            )
            if bs_rec.result == "NOT_RUN" and not is_mock_mode:
                raise IntegrationError(
                    "E8_BUILD_SMOKE_NOT_RUN",
                    "生产模式要求实际执行构建与冒烟，不能以 NOT_RUN 通过 E8 技术接收。",
                    {"build_smoke": bs_rec.model_dump(mode="json"), "log_path": bs_log},
                )
            if require_real_e8 and (not bs_ok or bs_rec.result != "PASS" or bs_rec.run_mode != "REAL"):
                raise IntegrationError(
                    "E8_BUILD_SMOKE_FAILED",
                    f"正式 E8 构建冒烟未通过 ({bs_rec.result}/{bs_rec.run_mode})",
                    {"build_smoke": bs_rec.model_dump(mode="json"), "log_path": bs_log},
                )
            if not bs_ok:
                raise IntegrationError(
                    "E8_BUILD_SMOKE_FAILED",
                    f"E8 构建冒烟失败: {bs_rec.evidence.get('error', '')}",
                    {"build_smoke": bs_rec.model_dump(mode="json"), "log_path": bs_log},
                )

            # 6b. 交付物真实性审计（可选开关；生产 yaml 默认开启，拒绝空壳/占位脚本）
            deliverable_audit: Dict[str, Any] = {}
            if enforce_deliverable_audit:
                from se_contracts.deliverable_audit import audit_deliverable

                deliverable_audit = audit_deliverable(session, workdir)
                if not deliverable_audit.get("passed"):
                    raise IntegrationError(
                        "E8_DELIVERABLE_AUDIT_FAILED",
                        "交付物真实性审计未通过: " + "; ".join(str(e) for e in (deliverable_audit.get("errors") or [])[:4]),
                        {"deliverable_audit": deliverable_audit},
                    )

            # 7. Independent L2 QA review (with O-6 REQUIREMENT_DEFECT -> G3 routing!)
            l2_review = run_l2_group_reviews(
                session,
                bundle,
                group_entry,
                artifacts,
                workdir,
                l1_reports,
                is_mock_mode=is_mock_mode,
                qa_config=qa_config or {},
                extra_review_files=review_extra_files,
                previous_l2_reports=previous_l2_reports,
                published_plan=published_plan,
                review_provenance={
                    "group_id": group_id,
                    "candidate_id": candidate_id,
                    "package_sha256": package_sha,
                    "authorization_id": str(delivery_payload.get("authorization_id") or ""),
                    "manifest_sha256": str(delivery_payload.get("manifest_sha256") or ""),
                },
            )
            l2_reports = l2_review["reports"]
            l2_errors = l2_review["errors"]
            req_defect_findings = l2_review["requirement_defects"]
            l2_failures = l2_review["failures"]
            l2_feedback = l2_review.get("feedback") or {}
            l2_reused_task_ids = list(l2_review.get("reused_task_ids") or [])
            l2_cache_decisions = l2_review.get("cache_decisions") or {}
            l2_cross_scope = list(l2_review.get("cross_scope_upstream_findings") or [])
            failed_task_ids = sorted(l2_feedback)

            if req_defect_findings:
                # O-6 Iron Rule: do NOT reject back to L3 rework loop; suspend and escalate to G3!
                suspended = {
                    "verdict": "SUSPENDED_REQ_DEFECT",
                    "group_id": group_id,
                    "candidate_id": candidate_id,
                    "package_sha256": package_sha,
                    "integration_base": base,
                    "requirement_defects": req_defect_findings,
                    "l1_reports": l1_reports,
                    "l2_reports": l2_reports,
                    "reused_task_ids": l2_reused_task_ids,
                    "l2_cache_decisions": l2_cache_decisions,
                    "build_smoke": bs_rec.model_dump(mode="json"),
                    "check_version": TREE_CHECK_VERSION,
                }
                if l2_errors:
                    suspended["l2_errors"] = l2_errors
                return suspended

            if l2_errors and not l2_failures:
                first_errors = "; ".join(
                    f"[{tid}] L2 QA 模型调用失败: {entry['message']}"
                    for tid, entry in sorted(l2_errors.items())[:3]
                )
                raise IntegrationError(
                    "E8_L2_QA_MODEL_FAILED",
                    first_errors,
                    {
                        "l2_errors": l2_errors,
                        "l2_reports": l2_reports,
                        "reused_task_ids": l2_reused_task_ids,
                        "l2_cache_decisions": l2_cache_decisions,
                        "l2_failures": l2_failures,
                        "l2_feedback": l2_feedback,
                        "failed_task_ids": failed_task_ids,
                        "failures": list(l2_failures),
                        **(
                            {"cross_scope_upstream_findings": l2_cross_scope}
                            if l2_cross_scope else {}
                        ),
                        "retryable": True,
                    },
                )

            if l2_failures or l2_errors:
                failures = list(l2_failures)
                raise IntegrationError(
                    "E8_L2_QA_FAILED",
                    "; ".join(failures[:5]),
                    {
                        "l2_failures": failures,
                        "l2_reports": l2_reports,
                        "reused_task_ids": l2_reused_task_ids,
                        "l2_cache_decisions": l2_cache_decisions,
                        "cross_scope_upstream_findings": l2_cross_scope,
                        "l2_errors": l2_errors,
                        "l2_feedback": l2_feedback,
                        "failed_task_ids": failed_task_ids,
                        # v6.3: base L3's _extract_e8_failure_feedback reads
                        # evidence["failures"]; emitting the legacy-compatible key
                        # lets per-task feedback flow without touching L3.
                        "failures": failures,
                    },
                )

            # 8. Commit isolated candidate tree & pin git ref (main remains untouched!)
            if _clean_main(git) != base:
                raise IntegrationError("BASE_CHANGED", "技术接收期间工程 HEAD 已变化，请重新接收。")
            _cleanup_build_caches(workdir)
            git._run_git(["config", "core.autocrlf", "false"])
            stage_paths = ["game", *CONTRACT_PATHS] if group_kind == "bootstrap" else ["game"]
            _git(git, ["add", "-A", "--", *stage_paths], cwd=workdir)
            _git(
                git,
                ["commit", "--allow-empty", "-m", f"[{session.spec_version}] E8 candidate {group_id} {package_sha[:12]}"],
                cwd=workdir,
            )
            commit = _git(git, ["rev-parse", "HEAD"], cwd=workdir)
            tree = _git(git, ["rev-parse", "HEAD^{tree}"], cwd=workdir)
            _verify_candidate_files(git, commit, expected_files)
            candidate_ref = f"refs/exec-candidates/{candidate_id}-{base}"
            _git(git, ["update-ref", candidate_ref, commit])

            bs_dump = bs_rec.model_dump(mode="json")
            bs_dump.setdefault("detail", str(bs_rec.evidence.get("note") or bs_rec.result))
            # 验证模式口径：只要进程处于 mock 模式或 L2 组审阅为 mock reviewer，回执必须如实标 mock；
            # 绝不因 require_real_e8 强制了真实 L1/构建冒烟而把 mock 进程的回执改标 real。
            l2_reviewer_mock = any(
                "mock" in str((rep or {}).get("reviewer_model") or "").lower()
                for rep in l2_reports.values()
                if isinstance(rep, dict)
            )
            verification_mode = "mock" if (is_mock_mode or l2_reviewer_mock) else "real"
            checks = [
                {"check_id": "PACKAGE.DIGEST.v1", "result": "PASS", "detail": f"核验导入 {len(imported_paths)} 个文件"},
                {"check_id": "PACKAGE.GIT_TREE.v2", "result": "PASS", "detail": f"锁定候选树 {len(expected_files)} 文件"},
                bs_dump,
            ]
            return {
                "verdict": "TECH_ACCEPTED",
                "group_id": group_id,
                "candidate_id": candidate_id,
                "package_sha256": package_sha,
                "integration_base": base,
                "candidate_commit": commit,
                "candidate_tree": tree,
                "tree_files": expected_files,
                "managed_outputs": managed_outputs,
                "verification": checks,
                "l1_reports": l1_reports,
                "l2_reports": l2_reports,
                "reused_task_ids": l2_reused_task_ids,
                "l2_cache_decisions": l2_cache_decisions,
                "cross_scope_upstream_findings": l2_cross_scope,
                "build_smoke": bs_rec.model_dump(mode="json"),
                "build_smoke_log_path": bs_log,
                "deliverable_audit": deliverable_audit,
                "check_version": TREE_CHECK_VERSION,
                "verification_mode": verification_mode,
            }
        finally:
            git.remove_worktree(workdir)


def publish_e8_package(manager: WorkspaceManager, session: SessionState, receipt: Dict[str, Any]) -> str:
    """Fast-forward local main branch to the verified E8 candidate commit after human approval."""
    git = manager.git_for(session.project_id)
    head = _main_head(git)
    commit = receipt["candidate_commit"]
    base = receipt["integration_base"]
    if _git(git, ["rev-parse", f"{commit}^"]) != base or _git(git, ["rev-parse", f"{commit}^{{tree}}"]) != receipt["candidate_tree"]:
        raise IntegrationError("CANDIDATE_CHANGED", "冻结候选提交与技术回执不符。")
    _verify_candidate_files(git, commit, receipt.get("tree_files") or {})
    already_merged, _ = git._run_git(["merge-base", "--is-ancestor", commit, head])
    if already_merged:
        return commit
    head = _clean_main(git)
    if head != base:
        raise IntegrationError("BASE_CHANGED", "工程 HEAD 已变化，请重新技术接收后再批准。", {"expected": base, "actual": head})
    _git(git, ["merge", "--ff-only", "--no-overwrite-ignore", commit])
    if _git(git, ["rev-parse", "HEAD"]) != commit:
        raise IntegrationError("MERGE_VERIFY", "工程 HEAD 与候选提交不一致。")
    return commit
