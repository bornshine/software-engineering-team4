"""Safe subprocess execution helper for configured replay/build/smoke commands.

Prefers ``shell=False`` by tokenizing commands that contain no shell control
operators and resolving the executable via ``shutil.which`` (so ``npm`` /
``npx`` resolve to ``*.cmd`` cleanly on Windows).  Only falls back to
``shell=True`` with an explicit warning when a configured command genuinely
uses shell chaining, pipes, or redirection.
"""

from __future__ import annotations

import logging
import os
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

_SHELL_META_TOKENS: Tuple[str, ...] = ("&&", "||", "|", ";", ">", "<", "\n", "\r", "`")


def _has_shell_metacharacters(cmd: str) -> bool:
    """Return True if ``cmd`` uses shell chaining, pipes, or redirection outside quotes."""
    in_quote: Optional[str] = None
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if in_quote:
            if ch == in_quote:
                in_quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            in_quote = ch
            i += 1
            continue
        for tok in _SHELL_META_TOKENS:
            if cmd.startswith(tok, i):
                return True
        i += 1
    return False


def _tokenize_command(cmd: str) -> Optional[List[str]]:
    """Split a simple command line into argv tokens without losing Windows backslashes."""
    try:
        tokens = shlex.split(cmd, posix=(os.name != "nt"))
    except ValueError:
        return None
    if not tokens:
        return None
    cleaned: List[str] = []
    for tok in tokens:
        if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ('"', "'"):
            cleaned.append(tok[1:-1])
        else:
            cleaned.append(tok)
    exe = shutil.which(cleaned[0])
    if exe:
        cleaned[0] = exe
    elif os.name == "nt" and not Path(cleaned[0]).is_file():
        return None
    return cleaned


def run_configured_command(
    cmd: str,
    *,
    cwd: Path,
    timeout: float,
    env: Optional[Dict[str, str]] = None,
) -> subprocess.CompletedProcess[str]:
    """Execute a configured build/smoke/replay command, preferring ``shell=False``."""
    cmd_str = str(cmd or "").strip()
    if not cmd_str:
        raise ValueError("配置命令为空")
    use_shell = _has_shell_metacharacters(cmd_str)
    argv: Optional[List[str]] = None
    if not use_shell:
        argv = _tokenize_command(cmd_str)
        if argv is None:
            use_shell = True
    if use_shell:
        logger.warning("Configured command requires shell=True fallback: %s", cmd_str[:160])
    return subprocess.run(
        cmd_str if use_shell else argv,
        shell=use_shell,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=env,
    )
