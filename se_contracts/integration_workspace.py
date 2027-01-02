"""Shared integration workspace manager (sunk from orchestrator/workspace_manager.py).

Pure verification & main Git workspace management (zero production attempt workspaces).
Constructor takes plain roots plus an evidence-log callback so neither the orchestrator
StateStore nor any single layer owns this infrastructure; the orchestrator shim adapts
the legacy ``WorkspaceManager(workspace_root, store)`` call shape.

Responsibilities:
1. Main project sandbox Git repository (`workspace/<project_id>/`).
2. Read-only / candidate isolated `git worktree` checkouts for E8 technical reception,
   build+smoke, and QA-FINAL (never used for L3 production!).
3. Authoritative contract persistence (`contracts/`), deterministic shared index generation
   (`game/src/generated/*.json`), and deterministic module binding registration
   (`game/src/modules/<gdd_slug>/module_binding.json`, Option 2B).
4. Deprecated task tombstoning (`archive/<spec_version>/`) and build+smoke execution with logs.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple
import uuid
import yaml

from .check_registry import CHECK_VERSION
from .hashing import compute_file_sha256
from .integ_runtime_contract import (
    GROUP_ID as INTEG_RUNTIME_GROUP_ID,
    TASK_ID as INTEG_RUNTIME_TASK_ID,
    is_integ_task as is_runtime_integ_task,
)
from .process_runner import run_configured_command
from .schemas import (
    SAFE_IDENTIFIER_RE,
    CheckEvidenceRecord,
    GitCommitEntry,
    OrchestratorError,
    SessionState,
    TaskKind,
    TaskStatus,
)
from .state_owner import atomic_write_text, force_rmtree
from .write_scope import get_scenario_dir, is_path_allowed


def _safe_log_token(value: Any) -> str:
    return "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in str(value or ""))


def legacy_build_smoke_log_filename(stage: str, target_id: str, attempt: int = 1) -> str:
    """旧版日志名（``<stage>_<target>_attempt<N>_build_smoke.log``），仅供读取兼容/回退。"""
    return f"{str(stage).lower()}_{_safe_log_token(target_id)}_attempt{max(1, int(attempt))}_build_smoke.log"


def build_smoke_log_filename(
    stage: str,
    target_id: str,
    attempt: int = 1,
    *,
    now: Optional[datetime] = None,
    nonce: Optional[str] = None,
) -> str:
    """生成唯一的构建/冒烟日志名（attempt + UTC 时间戳 + 短随机串），不再恒为 attempt1 覆盖。"""
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%S%fZ")
    token = nonce or uuid.uuid4().hex[:8]
    return (
        f"{str(stage).lower()}_{_safe_log_token(target_id)}"
        f"_attempt{max(1, int(attempt))}_{stamp}_{token}_build_smoke.log"
    )

from .git_sandbox import GitSandbox

__all__ = [
    "WorkspaceManager",
    "IntegrationWorkspace",
    "_format_smoke_failure_summary",
    "group_smoke_req_ids",
    "SMOKE_SCOPE_ISOLATION_TOKEN",
    "SYS_TASK_ID_RE",
]

logger = logging.getLogger(__name__)

# E8 冒烟作用域（SE_SMOKE_REQ_IDS）单一事实源：
# - `SYS-*` 任务 -> 该组 SYS 任务的 req_id；
# - `TG-INTEG-RUNTIME` / 含 `INTEG-RUNTIME` 任务的联调组 -> `INTEG-RUNTIME` +
#   已声明/已合入的 SYS req_id；
# - bootstrap（TECH-001）或纯资产组（ART/AUD/NAR）没有 SYS/INTEG 任务时，
#   绝不返回空列表（空列表会退化为全量冒烟并误跑下游 `tests/integration/`），
#   而是返回该组任务 ID 列表或安全哨兵作为显式隔离令牌。
SYS_TASK_ID_RE = re.compile(r"^SYS-\d{3}$")
SMOKE_SCOPE_ISOLATION_TOKEN = "SMOKE-SCOPE-ISOLATED"


def _task_is_sys(task_id: str, task: Any) -> bool:
    if SYS_TASK_ID_RE.fullmatch(task_id):
        return True
    return getattr(task, "kind", None) == TaskKind.SYS


def _task_is_integ(task_id: str, task: Any) -> bool:
    if is_runtime_integ_task(task_id) or task_id == INTEG_RUNTIME_TASK_ID:
        return True
    return getattr(task, "kind", None) == TaskKind.INTEG


def group_smoke_req_ids(session: Any, group_entry: Optional[Dict[str, Any]]) -> List[str]:
    """Return the single-source smoke scope (``SE_SMOKE_REQ_IDS``) for one group.

    Shared by L2 (``orchestrator/e8_receiver.py``) and L3
    (``execution_plane/total_verify.py``) so both layers always pass the same
    scope to ``WorkspaceManager.run_build_and_smoke``:

    - SYS groups -> the group's SYS ``req_id`` list (uppercased, deduped);
    - ``TG-INTEG-RUNTIME`` (or any group containing an INTEG task) ->
      ``["INTEG-RUNTIME", *declared/merged SYS req_ids]``;
    - bootstrap / pure asset groups with no SYS/INTEG task -> their task ID
      list (e.g. ``["TECH-001"]``) or a safe isolation sentinel, never an
      empty list.  Empty ``smoke_req_ids`` would be treated as "no scope" and
      run the whole tree, including downstream ``tests/integration/``.

    ``QA-FINAL`` full-project verification never uses this helper; callers
    must pass ``smoke_req_ids=None`` there to keep full coverage.
    """
    entry = group_entry if isinstance(group_entry, dict) else {}
    task_ids = [str(t).strip() for t in (entry.get("task_ids") or []) if str(t).strip()]
    tasks_map = getattr(session, "tasks", None) if session is not None else None
    if not isinstance(tasks_map, dict):
        tasks_map = {}

    sys_req_ids: List[str] = []
    seen_req: set[str] = set()

    def _add_sys_req(raw_task_id: Any, task: Any) -> None:
        req_id = str(getattr(task, "req_id", None) or raw_task_id or "").strip().upper()
        if req_id and req_id not in seen_req:
            seen_req.add(req_id)
            sys_req_ids.append(req_id)

    has_integ = str(entry.get("group_id") or "").strip() == INTEG_RUNTIME_GROUP_ID
    for tid in task_ids:
        task = tasks_map.get(tid)
        if _task_is_integ(tid, task):
            has_integ = True
            continue
        if _task_is_sys(tid, task):
            _add_sys_req(tid, task)

    if has_integ:
        # Include SYS req ids declared in the session (merged or declared), so
        # the integration group's smoke covers the system tests it depends on.
        for tid in sorted(str(t) for t in tasks_map):
            task = tasks_map.get(tid)
            if _task_is_sys(tid, task):
                _add_sys_req(tid, task)
        return [INTEG_RUNTIME_TASK_ID, *sorted(sys_req_ids)]

    if sys_req_ids:
        return sys_req_ids

    tokens: List[str] = []
    seen_tokens: set[str] = set()
    for tid in task_ids:
        clean = tid.upper()
        if clean and clean not in seen_tokens:
            seen_tokens.add(clean)
            tokens.append(clean)
    if tokens:
        return tokens
    return [SMOKE_SCOPE_ISOLATION_TOKEN]

_SMOKE_NOISE_RE = re.compile(
    r"(?:^\s*npm notice\b|"
    r"^\s*\(node:\d+\)\s+(?:ExperimentalWarning|DeprecationWarning|\[DEP\d+\]):|"
    r"^\s*\(Use\s+[`'\"]?node\s+--trace-(?:warnings|deprecation)\b)",
    re.I,
)
_SMOKE_SIGNAL_TOKENS: Tuple[str, ...] = (
    "✖",
    "failing tests",
    "AssertionError",
    "SyntaxError",
    "TypeError",
    "ReferenceError",
    "ERR_ASSERTION",
    "Error:",
    "FAILED",
    "Expected",
    "actual",
    "expected",
    "at ",
)


def _format_smoke_failure_summary(
    label: str,
    returncode: Optional[int],
    stdout: str,
    stderr: str,
    limit: int = 4000,
) -> str:
    """Build a concise smoke/build failure summary that strips Node warning noise
    and preserves exact failing lines (plus tail context) within ``limit`` chars."""
    prefix = f"{label} exit={returncode}: "
    body_budget = max(80, int(limit) - len(prefix))

    def _clip_keep_edges(line: str, cap: int) -> str:
        if len(line) <= cap:
            return line
        marker = "..."
        budget = max(0, cap - len(marker))
        head = budget // 3
        tail = budget - head
        return line[:head] + marker + (line[-tail:] if tail > 0 else "")

    raw_lines: List[str] = []
    for chunk in (stderr or "", stdout or ""):
        for ln in chunk.splitlines():
            stripped = ln.strip()
            if not stripped:
                continue
            if _SMOKE_NOISE_RE.search(ln):
                continue
            raw_lines.append(stripped)

    if not raw_lines:
        fallback = "\n".join(x for x in ((stderr or "").strip(), (stdout or "").strip()) if x).strip()
        return (prefix + fallback)[:limit]

    signal_lines: List[str] = []
    seen_signal_idx: set[int] = set()
    for idx, ln in enumerate(raw_lines):
        if any(tok in ln for tok in _SMOKE_SIGNAL_TOKENS):
            if idx not in seen_signal_idx:
                signal_lines.append(ln)
                seen_signal_idx.add(idx)

    tail_lines = raw_lines[-8:]

    parts: List[str] = []
    used = 0
    included_idx: set[int] = set()
    if signal_lines:
        sig_budget = body_budget if len(tail_lines) == 0 else int(body_budget * 0.68)
        signal_indices = sorted(seen_signal_idx)
        for idx, ln in zip(signal_indices, signal_lines):
            # Avoid duplicating huge lines that blow out the entire budget
            piece = _clip_keep_edges(ln, max(80, min(3800, sig_budget)))
            add_len = len(piece) + (1 if parts else 0)
            if used + add_len > sig_budget:
                break
            parts.append(piece)
            included_idx.add(idx)
            used += add_len

    # Append tail lines not already included (preserve tail over noisy head)
    tail_indices = list(range(max(0, len(raw_lines) - len(tail_lines)), len(raw_lines)))
    tail_add: List[str] = []
    rem = body_budget - used - (5 if parts else 0)
    if rem > 40:
        for idx in reversed(tail_indices):
            if idx in included_idx:
                continue
            ln = raw_lines[idx]
            piece = _clip_keep_edges(ln, min(2000, max(280, body_budget)))
            add_len = len(piece) + (1 if tail_add else 0)
            if add_len > rem:
                if not tail_add and rem > 30:
                    tail_add.append(piece[-rem:])
                break
            tail_add.append(piece)
            included_idx.add(idx)
            rem -= add_len
        tail_add.reverse()

    if parts and tail_add:
        body = "\n".join(parts) + "\n...\n" + "\n".join(tail_add)
    elif parts:
        body = "\n".join(parts)
    else:
        body = "\n".join(tail_lines)
        if len(body) > body_budget:
            body = "..." + body[-(body_budget - 3):]

    summary = prefix + body
    if len(summary) > limit:
        summary = summary[: limit - 3] + "..."
    return summary

# Evidence log callback: (project_id, filename, log_text) -> relative log path.
EvidenceLogWriter = Callable[[str, str, str], str]


def _safe_identifier(value: str, field: str = "identifier") -> str:
    """校验 project_id/spec_version/req_id/gdd_ref 等标识符，禁止目录穿越字符。"""
    if not isinstance(value, str) or not SAFE_IDENTIFIER_RE.fullmatch(value) or ".." in value:
        raise OrchestratorError(
            "ERR_PATH_TRAVERSAL",
            f"{field} 非法或包含路径穿越字符: {value!r}",
            {"field": field, "value": value},
        )
    return value


def _contained_child(root: Path, *parts: str, field: str = "path") -> Path:
    """拼接路径并做 resolve() containment 检查，结果必须严格位于 root 之下。"""
    root_resolved = root.resolve()
    target = root_resolved.joinpath(*parts).resolve()
    if target == root_resolved or not target.is_relative_to(root_resolved):
        raise OrchestratorError(
            "ERR_PATH_TRAVERSAL",
            f"{field} 解析后越出允许根目录: {target}",
            {"field": field, "root": root_resolved.as_posix(), "target": target.as_posix()},
        )
    return target


def _safe_relative_parts(rel: str, field: str = "relative_path") -> Tuple[str, ...]:
    """校验安全相对路径并返回路径分段（禁止绝对路径、盘符、反斜杠、'..'、控制字符）。"""
    if not isinstance(rel, str) or not rel:
        raise OrchestratorError("ERR_PATH_TRAVERSAL", f"{field} 不能为空。", {"field": field})
    if "\\" in rel or ":" in rel or rel.startswith("/") or any(ord(ch) < 32 for ch in rel):
        raise OrchestratorError(
            "ERR_PATH_TRAVERSAL",
            f"{field} 必须为安全相对 POSIX 路径: {rel!r}",
            {"field": field, "value": rel},
        )
    parts = PurePosixPath(rel.rstrip("/")).parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise OrchestratorError(
            "ERR_PATH_TRAVERSAL",
            f"{field} 包含非法路径片段: {rel!r}",
            {"field": field, "value": rel},
        )
    return parts


def _snapshot_tree(root: Path) -> Dict[str, str]:
    """Compute canonical SHA-256 snapshot for all files under root excluding .git."""
    snap: Dict[str, str] = {}
    if not root.exists():
        return snap
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(root).as_posix()
        if rel == ".git" or rel.startswith(".git/"):
            continue
        snap[rel] = compute_file_sha256(p)
    return snap


class WorkspaceManager:
    """L2 Main Git workspace & isolated verification checkout controller."""

    def __init__(
        self,
        workspace_root: Path,
        state_root: Path,
        evidence_log_writer: Optional[EvidenceLogWriter] = None,
    ) -> None:
        self.workspace_root = Path(workspace_root).resolve()
        self.workspace_root.mkdir(parents=True, exist_ok=True)
        self.state_root = Path(state_root).resolve()
        self.state_root.mkdir(parents=True, exist_ok=True)
        self.evidence_log_writer: EvidenceLogWriter = evidence_log_writer or self._default_evidence_log_writer

    def _default_evidence_log_writer(self, project_id: str, filename: str, log_text: str) -> str:
        """Fallback evidence writer mirroring the legacy StateStore layout (no redaction).

        Callers with a redacting guard (orchestrator StateStore, execution service)
        should pass their own ``evidence_log_writer``.
        """
        pid = _safe_identifier(project_id, "project_id")
        rel = Path("evidence") / "logs" / filename
        dest = _contained_child(self.state_root, pid, "evidence", "logs", filename, field="evidence_log")
        atomic_write_text(dest, log_text)
        return rel.as_posix()

    def main_workspace(self, project_id: str) -> Path:
        pid = _safe_identifier(project_id, "project_id")
        return _contained_child(self.workspace_root, pid, field="project_id")

    def verification_root(self, project_id: str) -> Path:
        pid = _safe_identifier(project_id, "project_id")
        state_project = _contained_child(self.state_root, pid, field="project_id")
        root = _contained_child(state_project, "verify_worktrees", field="verify_worktrees")
        root.mkdir(parents=True, exist_ok=True)
        return root

    def git_for(self, project_id: str) -> GitSandbox:
        return GitSandbox(self.main_workspace(project_id))

    def ensure_project_workspace(self, session: SessionState) -> Optional[GitCommitEntry]:
        git = self.git_for(session.project_id)
        init_commit = git.ensure_initialized(session.project_id, session.spec_version)
        if init_commit is not None:
            session.git_commits.append(init_commit)
        return init_commit

    def cleanup_all_verify_worktrees(self, project_id: str) -> int:
        pid = _safe_identifier(project_id, "project_id")
        state_project = _contained_child(self.state_root, pid, field="project_id")
        root = _contained_child(state_project, "verify_worktrees", field="verify_worktrees")
        if not root.exists():
            return 0
        git = self.git_for(project_id)
        cleaned = 0
        for entry in list(root.iterdir()):
            if entry.is_dir():
                git.remove_worktree(entry)
                cleaned += 1
        force_rmtree(root)
        return cleaned

    @contextmanager
    def isolated_checkout(self, project_id: str, commit_ref: str = "HEAD", *, prefix: str = "verify-") -> Iterator[Path]:
        """Context manager creating a temporary isolated git worktree for verification/E8/QA-FINAL."""
        git = self.git_for(project_id)
        vroot = self.verification_root(project_id)
        with TemporaryDirectory(prefix=prefix, dir=vroot) as temp:
            workdir = Path(temp) / "wt"
            if not git.create_worktree(workdir, commit_ref):
                shutil.copytree(self.main_workspace(project_id), workdir, ignore=shutil.ignore_patterns(".git"))
                try:
                    yield workdir
                finally:
                    force_rmtree(workdir)
                return
            try:
                yield workdir
            finally:
                git.remove_worktree(workdir)

    def sync_scenarios_to_main(self, project_id: str, req_id: str, source_root: Path) -> List[str]:
        """Copy QA-authored independent acceptance scenarios into main game/tests/scenarios/<req_id>/."""
        rid = _safe_identifier(req_id, "req_id")
        rel_dir = get_scenario_dir(req_id)
        parts = _safe_relative_parts(rel_dir, "scenario_dir")
        src = _contained_child(source_root, *parts, field="scenario_source")
        dst = _contained_child(self.main_workspace(project_id), *parts, field="scenario_dst")
        if not src.exists():
            return []
        if dst.exists():
            force_rmtree(dst)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(src, dst)
        return [f"{rel_dir}{p.name}" for p in sorted(dst.glob("*")) if p.is_file()]

    def write_deterministic_module_binding(
        self,
        session: SessionState,
        gdd_ref: str,
        *,
        workspace: Optional[Path] = None,
    ) -> str:
        """Option 2B: deterministically register module_binding.json without invoking any LLM worker."""
        gref = _safe_identifier(gdd_ref, "gdd_ref")
        target_ws = workspace or self.main_workspace(session.project_id)
        self._assert_workspace_contained(target_ws)
        slug = gref.lower()
        rel = f"game/src/modules/{slug}/module_binding.json"
        target = _contained_child(target_ws, *_safe_relative_parts(rel), field="module_binding")
        events = [e.id for e in (session.state_events.events if session.state_events else [])]
        children = sorted(
            t.task_id
            for t in session.tasks.values()
            if t.gdd_ref == gref and t.kind in (TaskKind.SYS, TaskKind.NAR, TaskKind.ART, TaskKind.AUD)
        )
        payload = {
            "gdd_id": gref,
            "spec_version": session.spec_version,
            "bound_events": events,
            "children": children,
            "generated_by": "orchestrator_deterministic_registry",
        }
        atomic_write_text(target, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        return rel

    def regenerate_shared_generated_files(self, session: SessionState, *, workspace: Optional[Path] = None) -> None:
        """Deterministically aggregate per-task indices into game/src/generated/*.json."""
        main_ws = workspace or self.main_workspace(session.project_id)
        self._assert_workspace_contained(main_ws)
        gen_dir = _contained_child(main_ws, "game", "src", "generated", field="generated_dir")
        gen_dir.mkdir(parents=True, exist_ok=True)

        def _collect_yaml_indices(base_rel: str, key: str) -> List[Any]:
            base = main_ws / base_rel
            items: List[Any] = []
            if not base.exists():
                return items
            for sub in sorted(base.iterdir()):
                if not sub.is_dir():
                    continue
                for fname in ("index.yaml", "index.json"):
                    idx_file = sub / fname
                    if idx_file.exists():
                        data = yaml.safe_load(idx_file.read_text(encoding="utf-8")) or {}
                        entries = data.get(key) if isinstance(data, dict) else data
                        if isinstance(entries, list):
                            items.extend(entries)
                        break
            return items

        narrative_lines = _collect_yaml_indices("game/data/narrative", "items")
        art_assets = _collect_yaml_indices("game/assets/art", "items")
        audio_assets = _collect_yaml_indices("game/assets/audio", "items")

        modules: List[Dict[str, Any]] = []
        for task in sorted(session.tasks.values(), key=lambda t: t.task_id):
            if task.kind == TaskKind.INTEG and task.gdd_ref:
                try:
                    mod_slug = _safe_identifier(task.gdd_ref, "gdd_ref").lower()
                except OrchestratorError:
                    continue
                binding_path = _contained_child(
                    main_ws, "game", "src", "modules", mod_slug, "module_binding.json", field="module_binding"
                )
                if task.state == TaskStatus.SUCCEEDED or binding_path.is_file():
                    modules.append(
                        {
                            "gdd_id": task.gdd_ref,
                            "task_id": task.task_id,
                            "module_dir": f"game/src/modules/{mod_slug}/",
                        }
                    )

        atomic_write_text(
            gen_dir / "narrative_index.json",
            json.dumps({"items": narrative_lines}, ensure_ascii=False, indent=2) + "\n",
        )
        atomic_write_text(
            gen_dir / "art_index.json",
            json.dumps({"items": art_assets}, ensure_ascii=False, indent=2) + "\n",
        )
        atomic_write_text(
            gen_dir / "audio_index.json",
            json.dumps({"items": audio_assets}, ensure_ascii=False, indent=2) + "\n",
        )
        atomic_write_text(
            gen_dir / "modules_registry.json",
            json.dumps({"modules": modules}, ensure_ascii=False, indent=2) + "\n",
        )

    def write_contracts_to_main(self, session: SessionState, *, workspace: Optional[Path] = None) -> None:
        """Persist authoritative tech_profile / state_events / asset_schemas under contracts/."""
        main_ws = workspace or self.main_workspace(session.project_id)
        self._assert_workspace_contained(main_ws)
        cdir = _contained_child(main_ws, "contracts", field="contracts_dir")
        cdir.mkdir(parents=True, exist_ok=True)
        atomic_write_text(
            cdir / "tech_profile.yaml",
            yaml.safe_dump(session.tech_profile.model_dump(mode="json"), allow_unicode=True, sort_keys=False),
        )
        if session.state_events is not None:
            atomic_write_text(
                cdir / "state_events.json",
                json.dumps(session.state_events.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n",
            )
        if session.asset_schemas is not None:
            atomic_write_text(
                cdir / "asset_schemas.json",
                json.dumps(session.asset_schemas.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n",
            )

    def run_build_and_smoke(
        self,
        session: SessionState,
        *,
        target_dir: Path,
        stage: str,
        target_id: str,
        attempt: int = 1,
        is_mock_mode: bool = True,
        force_run: bool = False,
        candidate_commit: Optional[str] = None,
        candidate_tree: Optional[str] = None,
        integration_base: Optional[str] = None,
        timeout_sec: int = 120,
        require_both: bool = False,
        smoke_req_ids: Optional[List[str]] = None,
    ) -> Tuple[bool, CheckEvidenceRecord, Optional[str]]:
        """Execute check #24 INTEG.BUILD.SMOKE and archive full logs.

        ``smoke_req_ids`` 非空时，仅给 smoke 子进程注入 ``SE_SMOKE_REQ_IDS``
        （逗号分隔的 req 白名单），让冒烟只跑本执行组负责的系统场景；
        build 命令与未传该参数的调用方行为保持不变（new-SE v6.2）。
        """
        harness = session.tech_profile.runtime_harness or {}
        build_cmd = str(harness.get("build") or "").strip()
        smoke_cmd = str(harness.get("smoke") or harness.get("unit_test") or "").strip()
        smoke_req_scope: List[str] = []
        for raw in smoke_req_ids or []:
            clean = str(raw or "").strip()
            if clean and clean not in smoke_req_scope:
                smoke_req_scope.append(clean)
        target_info: Dict[str, Any] = {
            "project_id": session.project_id,
            "spec_version": session.spec_version,
            "stage": stage,
            "target_id": target_id,
            "attempt": attempt,
            **({"integration_base": integration_base} if integration_base else {}),
            **({"candidate_commit": candidate_commit} if candidate_commit else {}),
            **({"candidate_tree": candidate_tree} if candidate_tree else {}),
            **({"smoke_req_ids": list(smoke_req_scope)} if smoke_req_scope else {}),
        }

        if is_mock_mode and not force_run:
            rec = CheckEvidenceRecord(
                check_id="INTEG.BUILD.SMOKE",
                target=target_info,
                result="NOT_RUN",
                evidence={
                    "reason": "mock_mode_skipped_real_build_smoke",
                    "build_cmd": build_cmd,
                    "smoke_cmd": smoke_cmd,
                },
                check_version=CHECK_VERSION,
                run_mode="NONE",
            )
            return True, rec, None

        if (not build_cmd and not smoke_cmd) or (require_both and not (build_cmd and smoke_cmd)):
            rec = CheckEvidenceRecord(
                check_id="INTEG.BUILD.SMOKE",
                target=target_info,
                result="NOT_RUN",
                evidence={"reason": "build_or_smoke_command_missing", "build_cmd": build_cmd, "smoke_cmd": smoke_cmd},
                check_version=CHECK_VERSION,
                run_mode="NONE",
            )
            return False, rec, None

        run_cwd = target_dir
        if (target_dir / "game" / "package.json").is_file() and not (target_dir / "package.json").is_file():
            run_cwd = target_dir / "game"

        if not force_run and not (run_cwd / "package.json").is_file() and (
            build_cmd.startswith("npm ") or smoke_cmd.startswith("npm ")
        ):
            rec = CheckEvidenceRecord(
                check_id="INTEG.BUILD.SMOKE",
                target=target_info,
                result="NOT_RUN",
                evidence={
                    "reason": "package_json_not_found_for_npm_command",
                    "checked_dir": run_cwd.as_posix(),
                    "build_cmd": build_cmd,
                    "smoke_cmd": smoke_cmd,
                },
                check_version=CHECK_VERSION,
                run_mode="NONE",
            )
            return False, rec, None

        steps: List[Tuple[str, str]] = []
        pkg_file = run_cwd / "package.json"
        if pkg_file.is_file() and not (run_cwd / "node_modules").exists():
            try:
                pkg_meta = json.loads(pkg_file.read_text(encoding="utf-8"))
                has_deps = isinstance(pkg_meta, dict) and bool(pkg_meta.get("dependencies") or pkg_meta.get("devDependencies"))
            except Exception:
                has_deps = False
            if has_deps:
                has_lockfile = (
                    (run_cwd / "package-lock.json").is_file()
                    or (run_cwd / "npm-shrinkwrap.json").is_file()
                )
                if has_lockfile:
                    steps.append(("npm_install", "npm ci --no-audit --no-fund"))
                else:
                    logger.warning(
                        "缺少 package-lock.json / npm-shrinkwrap.json，回退执行 npm install: %s",
                        run_cwd.as_posix(),
                    )
                    steps.append(("npm_install", "npm install --no-audit --no-fund"))
        if build_cmd:
            steps.append(("build", build_cmd))
        if smoke_cmd:
            steps.append(("smoke", smoke_cmd))

        log_chunks: List[str] = [
            f"# INTEG.BUILD.SMOKE stage={stage} target={target_id} attempt={attempt}",
            f"# cwd={run_cwd.as_posix()}",
        ]
        exit_codes: Dict[str, Optional[int]] = {}
        ok_all = True
        fail_summary = ""

        for label, cmd in steps:
            try:
                step_env = None
                if label == "smoke" and smoke_req_scope:
                    step_env = dict(os.environ)
                    step_env["SE_SMOKE_REQ_IDS"] = ",".join(smoke_req_scope)
                proc = run_configured_command(
                    cmd,
                    cwd=run_cwd,
                    timeout=timeout_sec,
                    env=step_env,
                )
                exit_codes[label] = proc.returncode
                log_chunks.append(
                    f"\n=== {label.upper()} (exit={proc.returncode}) ===\nCMD: {cmd}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
                )
                if proc.returncode != 0:
                    ok_all = False
                    fail_summary = _format_smoke_failure_summary(
                        label,
                        proc.returncode,
                        proc.stdout or "",
                        proc.stderr or "",
                        limit=4000,
                    )
                    break
                if "godot" in cmd.lower():
                    # Godot 4 --headless --editor --quit 在存在 GDScript Parse Error 时仍可能返回 exit 0，
                    # 必须与 godot_release_entry 保持同口径拦截脚本编译/加载错误，禁止坏脚本漏进 QA-FINAL。
                    combined_out = "\n".join(x for x in (proc.stderr or "", proc.stdout or "") if x)
                    script_err_lines = [
                        ln.strip()
                        for ln in combined_out.splitlines()
                        if any(tok in ln for tok in ("SCRIPT ERROR", "Parse Error", "Failed to load script"))
                    ]
                    if script_err_lines:
                        ok_all = False
                        fail_summary = f"{label} godot script error: {' | '.join(script_err_lines[:4])[:400]}"
                        break
            except subprocess.TimeoutExpired:
                exit_codes[label] = None
                ok_all = False
                fail_summary = f"{label} timeout after {timeout_sec}s"
                log_chunks.append(f"\n=== {label.upper()} (TIMEOUT {timeout_sec}s) ===\nCMD: {cmd}")
                break
            except Exception as exc:
                exit_codes[label] = None
                ok_all = False
                fail_summary = f"{label} error: {exc}"
                log_chunks.append(f"\n=== {label.upper()} (ERROR) ===\nCMD: {cmd}\n{exc}")
                break

        # 每次执行独立落盘：旧命名恒为 attempt1 导致总合流/QA-FINAL 多次运行
        # 互相覆盖，无法追溯上一轮失败证据（INV-7）。旧日志文件仍保留可读。
        log_name = build_smoke_log_filename(stage, target_id, attempt)
        log_rel = self.evidence_log_writer(session.project_id, log_name, "\n".join(log_chunks) + "\n")

        rec = CheckEvidenceRecord(
            check_id="INTEG.BUILD.SMOKE",
            target=target_info,
            result="PASS" if ok_all else "FAIL",
            evidence={
                "cwd": run_cwd.relative_to(target_dir).as_posix() if run_cwd != target_dir else ".",
                "build_and_smoke_commands": {"build": build_cmd, "smoke": smoke_cmd},
                "exit_codes": exit_codes,
                "build_and_smoke_log_path": log_rel,
                **({"smoke_req_ids": list(smoke_req_scope)} if smoke_req_scope else {}),
                **({"error": fail_summary} if fail_summary else {}),
            },
            check_version=CHECK_VERSION,
            run_mode="REAL",
        )
        return ok_all, rec, log_rel
    def archive_deprecated_task(
        self,
        session: SessionState,
        req_id: str,
        writable_paths: List[str],
        to_version: str,
    ) -> Tuple[Optional[str], Optional[GitCommitEntry]]:
        """Move deprecated requirement directories to archive/<spec_version>/ and commit."""
        rid = _safe_identifier(req_id, "req_id")
        version = _safe_identifier(to_version, "to_version")
        main_ws = self.main_workspace(session.project_id)
        arch_root = _contained_child(main_ws, "archive", version, field="archive_root")
        moved_any = False
        for rel_dir in writable_paths:
            parts = _safe_relative_parts(rel_dir, "writable_path")
            src = _contained_child(main_ws, *parts, field="deprecated_src")
            if src.exists():
                dst = _contained_child(arch_root, *parts, field="archive_dst")
                dst.parent.mkdir(parents=True, exist_ok=True)
                if dst.exists():
                    force_rmtree(dst)
                shutil.move(str(src), str(dst))
                moved_any = True

        self.regenerate_shared_generated_files(session)
        git = self.git_for(session.project_id)
        commit, sync_ok = git.commit_all(
            f"[{version}] deprecate {rid}",
            task_id=rid,
            spec_version=version,
        )
        if not sync_ok:
            session.git_sync_pending = True
        return (f"archive/{version}" if moved_any else None), commit

    def _assert_workspace_contained(self, workspace: Path) -> Path:
        """验证工作区（主工作区或 state_root 下的隔离 worktree）位于允许根目录之下。"""
        resolved = workspace.resolve()
        roots = [self.workspace_root.resolve(), self.state_root.resolve()]
        if not any(resolved.is_relative_to(root) and resolved != root for root in roots):
            raise OrchestratorError(
                "ERR_PATH_TRAVERSAL",
                f"工作区路径越出允许根目录: {resolved}",
                {"workspace": resolved.as_posix(), "roots": [r.as_posix() for r in roots]},
            )
        return resolved


# Descriptive alias for the total-merger integration workspace (same class).
IntegrationWorkspace = WorkspaceManager
