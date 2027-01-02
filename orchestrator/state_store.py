from __future__ import annotations

import json
import logging
import os
import shutil
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from uuid import uuid4

from se_contracts.budget import BudgetGuard
from se_contracts.schemas import OrchestratorError, SAFE_IDENTIFIER_RE, SessionState


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


_REPLACE_RETRY_ATTEMPTS = 8
_REPLACE_RETRY_BASE_SEC = 0.01


def _replace_with_retry(src: Path, dst: Path) -> None:
    """os.replace with exponential backoff for transient Windows PermissionError / WinError 5, 32."""
    for attempt in range(_REPLACE_RETRY_ATTEMPTS):
        try:
            os.replace(src, dst)
            return
        except OSError as exc:
            is_retryable = isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in (5, 32)
            if not is_retryable or attempt == _REPLACE_RETRY_ATTEMPTS - 1:
                raise
            time.sleep(_REPLACE_RETRY_BASE_SEC * (2 ** min(attempt, 5)))


def atomic_write_text(path: Path, content: str) -> None:
    """同目录临时文件 -> flush + fsync -> os.replace 原子落盘（§10.1）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}.{uuid4().hex}")
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        _replace_with_retry(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def force_rmtree(path: Path) -> None:
    """兼容 Windows 只读文件（如 .git 对象）的目录清理。

    Python 3.12+ 使用 ``onexc``，3.11 及更早只接受 ``onerror``；这里做版本兼容，
    否则 ``force_new_project`` 重载会因 TypeError 直接 500。
    """
    if not path.exists():
        return

    def _on_exc(func: Any, target: str, exc: BaseException) -> None:
        try:
            os.chmod(target, 0o700)
            func(target)
        except Exception:
            pass

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_on_exc)
    else:
        shutil.rmtree(path, onerror=lambda func, target, exc_info: _on_exc(func, target, exc_info[1]))


class StateStore:
    """§10.1 持久化与审计管理器：单文件 session_state.json + 只追加脱敏 events.jsonl。"""

    def __init__(self, state_root: Path, guard: Optional[BudgetGuard] = None) -> None:
        self.state_root = state_root.resolve()
        self.state_root.mkdir(parents=True, exist_ok=True)
        self.guard = guard or BudgetGuard()
        self._lock = threading.RLock()
        self._seq_cache: Dict[str, int] = {}

    def _last_event_seq_on_disk(self, project_id: str) -> int:
        cached = self._seq_cache.get(project_id, 0)
        epath = self.events_file(project_id)
        if not epath.exists():
            return cached
        max_seq = cached
        try:
            for line in epath.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                try:
                    seq = int(json.loads(line).get("seq", 0))
                except Exception:
                    continue
                if seq > max_seq:
                    max_seq = seq
        except OSError:
            pass
        self._seq_cache[project_id] = max_seq
        return max_seq

    def project_dir(self, project_id: str) -> Path:
        clean = str(project_id or "")
        if not SAFE_IDENTIFIER_RE.fullmatch(clean) or ".." in clean:
            raise OrchestratorError("ERR_PATH_TRAVERSAL", f"非法 project_id: {clean!r}")
        root = self.state_root.resolve()
        target = (root / clean).resolve()
        if not target.is_relative_to(root):
            raise OrchestratorError("ERR_PATH_TRAVERSAL", f"project_id 越出状态目录: {clean!r}")
        return target

    def state_file(self, project_id: str) -> Path:
        return self.project_dir(project_id) / "session_state.json"

    def events_file(self, project_id: str) -> Path:
        return self.project_dir(project_id) / "events.jsonl"

    def list_project_ids(self) -> List[str]:
        if not self.state_root.exists():
            return []
        ids: List[str] = []
        for entry in sorted(self.state_root.iterdir()):
            if entry.is_dir() and (entry / "session_state.json").exists():
                ids.append(entry.name)
        return ids

    def load_session(self, project_id: str) -> Optional[SessionState]:
        fpath = self.state_file(project_id)
        if not fpath.exists():
            return None
        data = json.loads(fpath.read_text(encoding="utf-8"))
        return SessionState.model_validate(data)

    def save_session(self, session: SessionState) -> None:
        with self._lock:
            payload = self.guard.redact_obj(session.model_dump(mode="json"))
            atomic_write_text(
                self.state_file(session.project_id),
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            )

    def append_event(
        self,
        session: SessionState,
        event_type: str,
        *,
        task_id: Optional[str] = None,
        payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            # 以事件日志实际最大 seq 为下界，杜绝进程重启/未落盘 session 复用 seq。
            next_seq = max(int(session.last_event_seq or 0), self._last_event_seq_on_disk(session.project_id)) + 1
            session.last_event_seq = next_seq
            evt = {
                "seq": next_seq,
                "event_type": event_type,
                "project_id": session.project_id,
                "task_id": task_id,
                "spec_version": session.spec_version,
                "payload": self.guard.redact_obj(payload or {}),
                "occurred_at": utc_now_iso(),
            }
            epath = self.events_file(session.project_id)
            epath.parent.mkdir(parents=True, exist_ok=True)
            with open(epath, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(evt, ensure_ascii=False) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            self._seq_cache[session.project_id] = next_seq
            # 与事件日志同一临界区持久化 last_event_seq，修复 save→emit 导致的 seq 重复。
            self.save_session(session)
            return evt

    def read_events(self, project_id: str, since_seq: int = 0) -> List[Dict[str, Any]]:
        with self._lock:
            epath = self.events_file(project_id)
            if not epath.exists():
                return []
            events: List[Dict[str, Any]] = []
            for line in epath.read_text(encoding="utf-8", errors="replace").splitlines():
                if not line.strip():
                    continue
                try:
                    item = json.loads(line)
                except (json.JSONDecodeError, ValueError, TypeError) as exc:
                    logging.getLogger("orchestrator.state_store").warning(
                        "Skipping corrupt event line in %s: %s", epath, exc
                    )
                    continue
                if isinstance(item, dict) and int(item.get("seq", 0) or 0) > since_seq:
                    events.append(item)
            return events

    def delete_project(self, project_id: str) -> Dict[str, Any]:
        """安全删除整个项目状态目录（幂等；不存在返回 deleted=False）。"""
        target = self.project_dir(project_id)
        existed = target.exists()
        warnings: List[str] = []
        if existed:
            try:
                force_rmtree(target)
            except Exception as exc:
                warnings.append(f"清理目录失败 {target.as_posix()}: {exc}")
            if target.exists():
                warnings.append(f"目录仍残留，可能被占用: {target.as_posix()}")
        with self._lock:
            self._seq_cache.pop(project_id, None)
        return {"deleted": existed, "warnings": warnings}

    def reset_project(self, project_id: str) -> None:
        """清理项目持久化状态（force_new_project 重载时使用）。

        删除 session_state.json / events.jsonl 以及证据、上下文、报告等派生目录，
        保留 handoffs/ 归档以维持历史可追溯。清理后同时重置事件序号缓存，
        避免新项目复用旧 seq。
        """
        with self._lock:
            target = self.project_dir(project_id)
            if not target.exists():
                self._seq_cache.pop(project_id, None)
                return
            for name in (
                "session_state.json",
                "events.jsonl",
                "e1_e8_state.json",
                "qa_final_report.json",
                "architecture_plan.json",
                "descoping_state.json",
            ):
                fpath = target / name
                if fpath.exists():
                    try:
                        fpath.unlink()
                    except OSError:
                        pass
            for sub in ("evidence", "contexts", "reports", "patches", "change_requests"):
                subdir = target / sub
                if subdir.exists():
                    force_rmtree(subdir)
            self._seq_cache.pop(project_id, None)

    def archive_handoff_copy(self, project_id: str, spec_version: str, source_dir: Path) -> Path:
        dest = self.project_dir(project_id) / "handoffs" / spec_version
        if not dest.exists():
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(source_dir, dest)
        return dest

    def write_context(self, project_id: str, task_id: str, attempt: int, ctx_dict: Dict[str, Any]) -> str:
        rel = Path("contexts") / task_id / str(attempt) / "task_context.json"
        dest = self.project_dir(project_id) / rel
        safe = self.guard.redact_obj(ctx_dict)
        atomic_write_text(dest, json.dumps(safe, ensure_ascii=False, indent=2) + "\n")
        return rel.as_posix()

    def write_report(self, project_id: str, task_id: str, attempt: int, report_dict: Dict[str, Any]) -> str:
        rel = Path("reports") / task_id / str(attempt) / "verify_report.json"
        dest = self.project_dir(project_id) / rel
        safe = self.guard.redact_obj(report_dict)
        atomic_write_text(dest, json.dumps(safe, ensure_ascii=False, indent=2) + "\n")
        return rel.as_posix()

    def write_patch(self, project_id: str, task_id: str, attempt: int, patch_text: str) -> str:
        rel = Path("patches") / task_id / f"{attempt}.patch"
        dest = self.project_dir(project_id) / rel
        atomic_write_text(dest, self.guard.redact_text(patch_text))
        return rel.as_posix()

    def write_change_request(self, project_id: str, request_id: str, yaml_text: str) -> Path:
        dest = self.project_dir(project_id) / "change_requests" / f"{request_id}.yaml"
        atomic_write_text(dest, yaml_text)
        return dest

    def write_evidence_json(self, project_id: str, stage: str, filename: str, data: Dict[str, Any]) -> str:
        rel = Path("evidence") / stage / filename
        dest = self.project_dir(project_id) / rel
        safe = self.guard.redact_obj(data)
        atomic_write_text(dest, json.dumps(safe, ensure_ascii=False, indent=2) + "\n")
        return rel.as_posix()

    def write_evidence_log(self, project_id: str, filename: str, log_text: str) -> str:
        rel = Path("evidence") / "logs" / filename
        dest = self.project_dir(project_id) / rel
        atomic_write_text(dest, self.guard.redact_text(log_text))
        return rel.as_posix()

    def list_evidence_files(self, project_id: str) -> Dict[str, List[str]]:
        ev_root = self.project_dir(project_id) / "evidence"
        out: Dict[str, List[str]] = {"config": [], "E8_RECEIPT": [], "QA_FINAL_REPORT": [], "logs": [], "other": []}
        if not ev_root.exists():
            return out
        for p in sorted(ev_root.rglob("*")):
            if not p.is_file():
                continue
            rel = p.relative_to(self.project_dir(project_id)).as_posix()
            parts = p.relative_to(ev_root).parts
            if len(parts) == 1 and parts[0].startswith("check_config"):
                out["config"].append(rel)
            elif parts and parts[0] in ("E8_RECEIPT", "QA_FINAL_REPORT", "logs"):
                out[parts[0]].append(rel)
            else:
                out["other"].append(rel)
        return out
