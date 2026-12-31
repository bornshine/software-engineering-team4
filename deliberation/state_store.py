from __future__ import annotations

import json
import os
import queue
import shutil
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence
import yaml

from .schemas import DeliberationError, DeliberationSession


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


_MAX_LIVE_BUFFER_CHANNELS = 64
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


def force_rmtree(path: Path) -> None:
    """递归删除目录，Windows 下先清只读位再重试（兼容 Python 3.11/3.12+）。"""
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


def atomic_write_text(path: Path, text: str) -> None:
    """临时文件 → fsync → os.replace 原子写入，统一 UTF-8 无 BOM + LF 换行。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}.{threading.get_ident()}")
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(normalized)
            fh.flush()
            os.fsync(fh.fileno())
        _replace_with_retry(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def atomic_write_json(path: Path, data: Any) -> None:
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def atomic_write_yaml(path: Path, data: Any) -> None:
    text = yaml.safe_dump(data, allow_unicode=True, sort_keys=False, width=120)
    atomic_write_text(path, text)


class DeliberationStateStore:
    """
    第一层讨论层持久化与审计存储：
    - .deliberation/<project_id>/session.json      唯一运行态事实源（原子写）
    - .deliberation/<project_id>/events.jsonl      只追加审计事件流 + SSE 广播
    - .deliberation/<project_id>/<spec_version>/   版本级私有树源码快照（支撑 Delta RFC）
    - .deliberation/memory/                        跨项目外部长期记忆（Canon / ADR 归档）
    """

    def __init__(self, state_root: Path, memory_root: Path) -> None:
        self.state_root = state_root.resolve()
        self.memory_root = memory_root.resolve()
        self.state_root.mkdir(parents=True, exist_ok=True)
        self.memory_root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._subscribers: Dict[str, List[queue.Queue[Dict[str, Any]]]] = {}
        self._live_lock = threading.RLock()
        self._chat_io_lock = threading.RLock()
        self._live_subscribers: Dict[str, List[queue.Queue[Dict[str, Any]]]] = {}
        self._live_buffers: Dict[str, List[Dict[str, Any]]] = {}

    @staticmethod
    def _safe_id(value: str, label: str) -> str:
        import re as _re

        clean = str(value or "")
        if not _re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", clean) or ".." in clean:
            raise DeliberationError("ERR_PATH_TRAVERSAL", f"非法 {label}: {clean!r}")
        return clean

    def project_dir(self, project_id: str) -> Path:
        clean = self._safe_id(project_id, "project_id")
        root = self.state_root.resolve()
        target = (root / clean).resolve()
        if not target.is_relative_to(root):
            raise DeliberationError("ERR_PATH_TRAVERSAL", f"project_id 越出状态目录: {project_id!r}")
        return target

    def session_path(self, project_id: str) -> Path:
        return self.project_dir(project_id) / "session.json"

    def events_path(self, project_id: str) -> Path:
        return self.project_dir(project_id) / "events.jsonl"

    def snapshot_dir(self, project_id: str, spec_version: str) -> Path:
        clean_proj = self._safe_id(project_id, "project_id")
        clean_spec = self._safe_id(spec_version, "spec_version")
        root = self.project_dir(clean_proj).resolve()
        target = (root / "snapshots" / clean_spec).resolve()
        if not target.is_relative_to(root):
            raise DeliberationError("ERR_PATH_TRAVERSAL", f"snapshot 路径越界: {project_id!r}/{spec_version!r}")
        return target

    def list_project_ids(self) -> List[str]:
        out: List[str] = []
        if not self.state_root.exists():
            return out
        for p in sorted(self.state_root.iterdir()):
            if p.is_dir() and (p / "session.json").exists():
                out.append(p.name)
        return out

    def delete_project(self, project_id: str) -> Dict[str, Any]:
        """安全删除单个项目的状态目录、外部记忆目录与相关内存订阅/缓冲。

        - 目标路径必须严格位于 state_root / memory_root 内；
        - 项目不存在时幂等返回 deleted=False（不报错）；
        - 删除失败写入 warnings，避免局部文件占用阻断整次清理。
        """
        clean = self._safe_id(project_id, "project_id")
        state_root = self.state_root.resolve()
        memory_root = self.memory_root.resolve()
        targets = [
            (state_root, (state_root / clean).resolve()),
            (memory_root, (memory_root / clean).resolve()),
        ]
        existed = False
        warnings: List[str] = []
        for root, target in targets:
            if target == root or not target.is_relative_to(root):
                warnings.append(f"跳过越界路径: {target.as_posix()}")
                continue
            if not target.exists():
                continue
            existed = True
            try:
                force_rmtree(target)
            except Exception as exc:
                warnings.append(f"清理目录失败 {target.as_posix()}: {exc}")
            if target.exists():
                warnings.append(f"目录仍残留，可能被占用: {target.as_posix()}")
        with self._lock:
            self._subscribers.pop(clean, None)
        with self._live_lock:
            for channel in (clean, f"project:{clean}"):
                self._live_buffers.pop(channel, None)
                self._live_subscribers.pop(channel, None)
        return {"deleted": existed, "warnings": warnings}

    def load_session(self, project_id: str) -> Optional[DeliberationSession]:
        spath = self.session_path(project_id)
        if not spath.exists():
            return None
        raw = json.loads(spath.read_text(encoding="utf-8"))
        return DeliberationSession.model_validate(raw)

    def save_session(self, session: DeliberationSession) -> None:
        with self._lock:
            session.updated_at = utc_now_iso()
            if not session.created_at:
                session.created_at = session.updated_at
            atomic_write_json(self.session_path(session.project_id), session.model_dump(mode="json"))

    def append_event(
        self,
        session: DeliberationSession,
        event_type: str,
        *,
        payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            epath = self.events_path(session.project_id)
            epath.parent.mkdir(parents=True, exist_ok=True)
            disk_max = 0
            if epath.exists():
                try:
                    for line in epath.read_text(encoding="utf-8").splitlines():
                        if not line.strip():
                            continue
                        try:
                            disk_max = max(disk_max, int(json.loads(line).get("seq", 0)))
                        except Exception:
                            continue
                except OSError:
                    disk_max = 0
            next_seq = max(int(session.last_event_seq or 0), disk_max) + 1
            session.last_event_seq = next_seq
            ev = {
                "seq": next_seq,
                "event_type": event_type,
                "project_id": session.project_id,
                "spec_version": session.spec_version,
                "stage": session.stage.value,
                "payload": payload or {},
                "occurred_at": utc_now_iso(),
            }
            with open(epath, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(ev, ensure_ascii=False) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            # 事件与 last_event_seq 同临界区落盘，避免 append 后崩溃/重载复用 seq。
            self.save_session(session)
            for q in list(self._subscribers.get(session.project_id, [])):
                try:
                    q.put_nowait(ev)
                except queue.Full:
                    pass
            return ev

    def read_events(self, project_id: str, *, after_seq: int = 0) -> List[Dict[str, Any]]:
        epath = self.events_path(project_id)
        if not epath.exists():
            return []
        events: List[Dict[str, Any]] = []
        for line in epath.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            ev = json.loads(line)
            if int(ev.get("seq", 0)) > after_seq:
                events.append(ev)
        return events

    def subscribe(self, project_id: str) -> queue.Queue[Dict[str, Any]]:
        q: queue.Queue[Dict[str, Any]] = queue.Queue(maxsize=256)
        with self._lock:
            self._subscribers.setdefault(project_id, []).append(q)
        return q

    def unsubscribe(self, project_id: str, q: queue.Queue[Dict[str, Any]]) -> None:
        with self._lock:
            subs = self._subscribers.get(project_id)
            if not subs:
                return
            if q in subs:
                subs.remove(q)
            if not subs:
                self._subscribers.pop(project_id, None)

    # ---- 实时 AI 讨论室广播与聊天记录持久化（支持按 stream_id 或 project_id 订阅） ----
    def discussion_path(self, project_id: str) -> Path:
        return self.project_dir(project_id) / "discussion_chat.jsonl"

    def subscribe_live(self, channel: str) -> queue.Queue[Dict[str, Any]]:
        q: queue.Queue[Dict[str, Any]] = queue.Queue(maxsize=512)
        with self._live_lock:
            self._live_subscribers.setdefault(channel, []).append(q)
        return q

    def unsubscribe_live(self, channel: str, q: queue.Queue[Dict[str, Any]]) -> None:
        with self._live_lock:
            subs = self._live_subscribers.get(channel)
            if not subs:
                return
            if q in subs:
                subs.remove(q)
            if not subs:
                self._live_subscribers.pop(channel, None)

    def broadcast_live(
        self,
        channels: Sequence[str],
        msg: Dict[str, Any],
        *,
        persist_project_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        payload = {
            "id": msg.get("id") or f"msg-{int(datetime.now(timezone.utc).timestamp() * 1000)}-{threading.get_ident()}",
            "kind": msg.get("kind", "message"),
            "step": msg.get("step", ""),
            "speaker_key": msg.get("speaker_key", "lead_designer"),
            "speaker_name": msg.get("speaker_name", "主策划"),
            "suit": msg.get("suit", "★"),
            "model": msg.get("model", ""),
            "text": msg.get("text", ""),
            "tag": msg.get("tag", ""),
            "project_id": persist_project_id or msg.get("project_id") or "",
            "occurred_at": msg.get("occurred_at") or utc_now_iso(),
        }
        with self._live_lock:
            delivered_queues: set[int] = set()
            for ch in channels:
                if not ch:
                    continue
                if payload["kind"] in ("message", "phase"):
                    if ch in self._live_buffers:
                        buf = self._live_buffers.pop(ch)
                    else:
                        if len(self._live_buffers) >= _MAX_LIVE_BUFFER_CHANNELS:
                            evict_key = next(
                                (k for k in self._live_buffers if not self._live_subscribers.get(k)),
                                next(iter(self._live_buffers)),
                            )
                            self._live_buffers.pop(evict_key, None)
                        buf = []
                    buf.append(payload)
                    if len(buf) > 120:
                        del buf[: len(buf) - 120]
                    self._live_buffers[ch] = buf
                for q in list(self._live_subscribers.get(ch, [])):
                    if id(q) in delivered_queues:
                        continue
                    delivered_queues.add(id(q))
                    try:
                        q.put_nowait(payload)
                    except queue.Full:
                        pass
        if persist_project_id and payload["kind"] in ("message", "phase"):
            # 四位评审并行发言时串行化文件追加，避免并发 open("a") 写丢行
            with self._chat_io_lock:
                try:
                    dpath = self.discussion_path(persist_project_id)
                    dpath.parent.mkdir(parents=True, exist_ok=True)
                    with open(dpath, "a", encoding="utf-8", newline="\n") as fh:
                        fh.write(json.dumps(payload, ensure_ascii=False) + "\n")
                        fh.flush()
                except Exception:
                    pass
        return payload

    def read_discussion_chat(self, project_id: str) -> List[Dict[str, Any]]:
        dpath = self.discussion_path(project_id)
        if not dpath.exists():
            return []
        items: List[Dict[str, Any]] = []
        for line in dpath.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                items.append(json.loads(line))
            except Exception:
                continue
        return items

    # ---- Step 5C：持久化树源码快照 & 跨项目外部长期记忆 ----
    def save_tree_snapshot(self, session: DeliberationSession) -> Path:
        """持久化 .deliberation/<project_id>/snapshots/<spec_version>/ 供 Delta RFC 精确重入。"""
        sdir = self.snapshot_dir(session.project_id, session.spec_version)
        nodes_dir = sdir / "nodes"
        nodes_dir.mkdir(parents=True, exist_ok=True)
        if session.boundary is not None:
            atomic_write_yaml(sdir / "step0_boundary.yaml", session.boundary.model_dump(mode="json"))
        if session.step2.frozen_skeleton is not None:
            atomic_write_yaml(
                sdir / "frozen_game_tree_skeleton.yaml",
                session.step2.frozen_skeleton.model_dump(mode="json"),
            )
        for sys_id, fill in sorted(session.step3.system_fills.items()):
            atomic_write_yaml(nodes_dir / f"SYSTEMS_{sys_id}.yaml", fill.model_dump(mode="json"))
        for scene_id, fill in sorted(session.step3.world_fills.items()):
            atomic_write_yaml(nodes_dir / f"WORLD_{scene_id}.yaml", fill.model_dump(mode="json"))
        atomic_write_yaml(
            sdir / "system_interaction_matrix.yaml",
            [r.model_dump(mode="json") for r in session.step3.system_interaction_matrix],
        )
        atomic_write_json(sdir / "session_frozen_snapshot.json", session.model_dump(mode="json"))
        return sdir

    def load_tree_snapshot_session(self, project_id: str, spec_version: str) -> Optional[DeliberationSession]:
        snap_file = self.snapshot_dir(project_id, spec_version) / "session_frozen_snapshot.json"
        if not snap_file.exists():
            return None
        return DeliberationSession.model_validate(json.loads(snap_file.read_text(encoding="utf-8")))

    def writeback_external_memory(self, session: DeliberationSession) -> None:
        """Step 5C：增量回写外部长期记忆（Canon Registry & ADR 归档）。"""
        proj_mem = self.memory_root / session.project_id
        proj_mem.mkdir(parents=True, exist_ok=True)
        atomic_write_yaml(
            proj_mem / "canon_registry.yaml",
            {
                "schema_version": "canon_registry/v1",
                "project_id": session.project_id,
                "entries": [c.model_dump(mode="json") for c in session.canon_entries],
            },
        )
        adr_dir = proj_mem / "adr"
        adr_dir.mkdir(parents=True, exist_ok=True)
        for adr in session.adr_entries:
            atomic_write_yaml(adr_dir / f"{adr.adr_id}.yaml", adr.model_dump(mode="json"))
