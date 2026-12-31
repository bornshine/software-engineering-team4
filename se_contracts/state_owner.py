"""Process-level state-root exclusivity and crash-safe filesystem helpers."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import logging
import os
from pathlib import Path
import shutil
import stat
import tempfile
import time
from typing import Optional

logger = logging.getLogger(__name__)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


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


def atomic_write_text(path: Path, text: str) -> None:
    """Write text atomically (same-dir temp file -> flush -> fsync -> os.replace)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        _replace_with_retry(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def _handle_remove_readonly(func, path_str, _exc):
    try:
        os.chmod(path_str, stat.S_IWRITE | stat.S_IREAD)
        func(path_str)
    except Exception:
        pass


def force_rmtree(path: Path) -> None:
    if not path.exists():
        return
    for _ in range(3):
        try:
            shutil.rmtree(path, onerror=_handle_remove_readonly)
            return
        except OSError:
            time.sleep(0.05)
    shutil.rmtree(path, ignore_errors=True)


_TEMP_CLEANUP_RETRY_DELAYS = (0.05, 0.1, 0.2)


def cleanup_temp_dir(path, *, delay_sec: float = 0.05, retries: int = 3) -> bool:
    """Best-effort temp-dir cleanup that never raises on transient Windows locks.

    Windows may still hold a handle on a CLI working directory for a few moments
    after the child process exits (WinError 32).  A cleanup failure must never
    destroy an already successful CLI AI result, so retry a few times with
    exponential delays, clear read-only attributes, then downgrade the final
    failure to a warning log.
    """
    target = Path(path)
    if not target.exists():
        return True
    delays = _TEMP_CLEANUP_RETRY_DELAYS[: max(1, int(retries))]
    last_exc: Optional[BaseException] = None
    for idx, backoff in enumerate(delays):
        try:
            shutil.rmtree(target, onerror=_handle_remove_readonly)
            return True
        except OSError as exc:
            last_exc = exc
            if idx < len(delays) - 1:
                time.sleep(max(delay_sec, backoff))
    logger.warning(
        "临时目录清理失败（已忽略，不中断已完成的调用）: %s (%s)",
        target,
        last_exc,
    )
    return False


@contextmanager
def safe_temp_dir(prefix: str = "se-tmp-", *, dir: Optional[str] = None):
    """Create a temporary directory whose cleanup is fault-tolerant.

    Yields the directory path as ``str`` just like ``TemporaryDirectory``;
    cleanup errors (e.g. Windows WinError 32) are logged and swallowed.
    """
    folder = Path(tempfile.mkdtemp(prefix=prefix, dir=dir))
    try:
        yield str(folder)
    finally:
        cleanup_temp_dir(folder)


@contextmanager
def own_state_root(path: Path):
    """Keep one writable server process per state root directory."""
    path.mkdir(parents=True, exist_ok=True)
    with (path / "server.lock").open("a+b") as handle:
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise SystemExit(f"状态目录已被另一个服务占用：{path}") from exc
        yield
