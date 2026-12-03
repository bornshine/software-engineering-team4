from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from typing import Any, Dict, List, Optional

from .base import AdapterResponse


def _restricted_env(allowlist: List[str]) -> Dict[str, str]:
    base_keys = ["PATH", "SystemRoot", "COMSPEC", "TEMP", "TMP", "HOME", "USERPROFILE", "LANG"]
    env: Dict[str, str] = {}
    for k in [*base_keys, *allowlist]:
        if k in os.environ:
            env[k] = os.environ[k]
    return env


class CliRuntimeAdapter:
    """原厂原生 Agent CLI 热插拔底座（claude-cli / codex-cli / gemini-cli）。"""

    mode = "cli"

    def __init__(
        self,
        role: str,
        *,
        runtime: str = "codex-cli",
        model: str = "strong-engineering",
        env_allowlist: Optional[List[str]] = None,
    ) -> None:
        self.role = role
        self.runtime = runtime
        self.provider = runtime
        self.model = model
        self.env_allowlist = env_allowlist or ["OPENAI_API_KEY"]

    def _command(self) -> List[str]:
        generic_placeholders = {"", "strong-creative", "strong-engineering", "strong-spec-analyst", "mock-v2.1"}
        use_model = self.model.strip() if self.model.strip() not in generic_placeholders else ""
        if self.runtime == "codex-cli":
            return ["codex", "exec", *(["-m", use_model] if use_model else []), "-"]
        if self.runtime == "claude-cli":
            return ["claude", *(["--model", use_model] if use_model else []), "-p"]
        if self.runtime == "gemini-cli":
            return ["gemini", *(["-m", use_model] if use_model else []), "-p"]
        return [self.runtime]

    def invoke(
        self,
        task_kind: str,
        system_prompt: str,
        user_payload: Dict[str, Any],
        *,
        timeout_sec: int = 180,
    ) -> AdapterResponse:
        started = time.perf_counter()
        cmd = self._command()
        if shutil.which(cmd[0]) is None:
            return AdapterResponse(
                ok=False,
                error_message=f"未安装原生 CLI '{cmd[0]}'（{self.runtime}），请安装或切换至 --mock / api 模式。",
                provider=self.provider,
                model=self.model,
                calls_used=0,
                runtime_sec=round(time.perf_counter() - started, 4),
            )

        prompt = (
            f"{system_prompt}\n\n"
            "请严格只输出合法 JSON 对象，不要输出 Markdown 代码围栏或额外说明。\n"
            f"输入载荷:\n{json.dumps(user_payload, ensure_ascii=False, indent=2)}\n"
        )
        try:
            proc = subprocess.Popen(
                cmd,
                env=_restricted_env(self.env_allowlist),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            try:
                stdout, stderr = proc.communicate(input=prompt, timeout=timeout_sec)
            except subprocess.TimeoutExpired:
                if os.name == "nt":
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
                else:
                    proc.kill()
                proc.communicate()
                return AdapterResponse(
                    ok=False,
                    error_message=f"CLI ({self.runtime}) 超时 ({timeout_sec}s) 已终止进程树。",
                    provider=self.provider,
                    model=self.model,
                    runtime_sec=round(time.perf_counter() - started, 4),
                )
            if proc.returncode != 0:
                return AdapterResponse(
                    ok=False,
                    error_message=f"CLI 执行失败 (exit={proc.returncode}): {stderr[:300]}",
                    provider=self.provider,
                    model=self.model,
                    runtime_sec=round(time.perf_counter() - started, 4),
                )
            text = stdout.strip()
            if text.startswith("```"):
                lines = text.splitlines()
                text = "\n".join(lines[1:-1] if lines and lines[-1].strip() == "```" else lines[1:]).strip()
            parsed = json.loads(text)
            return AdapterResponse(
                ok=True,
                payload=parsed if isinstance(parsed, dict) else {"result": parsed},
                raw_text=stdout,
                provider=self.provider,
                model=self.model,
                runtime_sec=round(time.perf_counter() - started, 4),
            )
        except Exception as exc:
            return AdapterResponse(
                ok=False,
                error_message=f"CLI 响应解析失败 ({self.runtime}/{task_kind}): {exc}",
                provider=self.provider,
                model=self.model,
                runtime_sec=round(time.perf_counter() - started, 4),
            )
