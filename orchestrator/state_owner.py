"""Keep one writable orchestration server per state root."""

from contextlib import contextmanager
from pathlib import Path
import os


@contextmanager
def own_state_root(path: Path):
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
            raise SystemExit(f"状态目录已被另一个 Studio 或编排服务占用：{path}") from exc
        yield
