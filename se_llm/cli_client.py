"""Shared local CLI runtime discovery, JSON extraction, and headless invocation."""

from __future__ import annotations

from dataclasses import dataclass
from se_llm.http_limits import read_body
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
from typing import Any, Dict, List, Optional

GENERIC_MODEL_PLACEHOLDERS = {
    "",
    "default",
    "auto",
    "strong-creative",
    "strong-engineering",
    "strong-spec-analyst",
    "strong-writing",
    "strong-visual-spec",
    "strong-audio-spec",
    "heterogeneous-reasoning",
    "fast-reasoning",
    "creative-a",
    "creative-b",
    "creative-c",
    "mock-v1",
    "mock-v2.1",
}

RUNTIME_EXE_CANDIDATES: Dict[str, List[str]] = {
    "agy-cli": ["agy.exe", "agy.EXE", "agy.cmd", "agy.bat", "agy"],
    "gemini-cli": ["gemini.cmd", "gemini.exe", "gemini.bat", "gemini"],
    "claude-cli": ["claude.cmd", "claude.exe", "claude.bat", "claude"],
    "codex-cli": ["codex.exe", "codex.cmd", "codex.bat", "codex"],
}

RUNTIME_DEFAULT_ENV_KEYS: Dict[str, List[str]] = {
    "agy-cli": ["GEMINI_API_KEY", "GOOGLE_API_KEY"],
    "gemini-cli": [
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "GOOGLE_GENAI_USE_VERTEXAI",
        "GOOGLE_GENAI_USE_GCA",
        "GOOGLE_CLOUD_PROJECT",
    ],
    "claude-cli": ["ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN"],
    "codex-cli": ["OPENAI_API_KEY", "OPENAI_BASE_URL", "CODEX_API_KEY"],
}


def resolve_cli_executable(runtime: str) -> Optional[str]:
    """Cross-platform CLI executable lookup (prefers .exe/.cmd/.bat on Windows)."""
    candidates = RUNTIME_EXE_CANDIDATES.get(runtime)
    if candidates is None:
        candidates = [f"{runtime}.exe", f"{runtime}.cmd", f"{runtime}.bat", runtime] if os.name == "nt" else [runtime]
    elif os.name != "nt":
        base = runtime.replace("-cli", "")
        candidates = [base, runtime]

    for name in candidates:
        found = shutil.which(name)
        if found:
            return found
    return None


def detect_local_magpie() -> Dict[str, Any]:
    """Probe local Magpie proxy gateway (timeout <= 0.5s, bypass system proxy)."""
    import urllib.request

    exe = shutil.which("magpie.com") or shutil.which("magpie.exe") or shutil.which("magpie")
    base_url = (os.environ.get("MAGPIE_BASE_URL") or "http://127.0.0.1:3425/v1").strip().rstrip("/")
    info: Dict[str, Any] = {
        "installed": bool(exe),
        "path": exe or "",
        "running": False,
        "api_base": base_url,
        "models": [],
    }
    try:
        key = os.environ.get("MAGPIE_API_KEY", "").strip() or "magpie"
        req = urllib.request.Request(
            f"{base_url}/models",
            headers={"Authorization": f"Bearer {key}"},
            method="GET",
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=0.5) as resp:
            raw = json.loads(read_body(resp, 0.5).decode("utf-8"))
        data = raw.get("data") if isinstance(raw, dict) else []
        if isinstance(data, list):
            info["running"] = True
            info["models"] = [str(m.get("id", "")) for m in data if isinstance(m, dict) and m.get("id")]
    except Exception:
        pass
    return info


def detect_local_runtimes() -> Dict[str, Any]:
    """Detect locally installed agent CLIs, Magpie gateway, and API key presence (booleans only)."""
    clis: List[Dict[str, Any]] = []
    for rt in ("agy-cli", "gemini-cli", "claude-cli", "codex-cli"):
        exe = resolve_cli_executable(rt)
        clis.append({"runtime": rt, "installed": bool(exe), "path": exe or ""})
    env_keys = [
        "MAGPIE_API_KEY",
        "MAGPIE_BASE_URL",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "DEEPSEEK_API_KEY",
        "OPENAI_BASE_URL",
    ]
    env_status = {k: bool(os.environ.get(k, "").strip()) for k in env_keys}
    return {"clis": clis, "env_keys": env_status, "magpie": detect_local_magpie()}


def extract_json_object(raw_text: str) -> Dict[str, Any]:
    """Robustly extract a JSON object from model/CLI text (handles fences, control chars, and largest outer span)."""
    text = (raw_text or "").strip()
    if not text:
        raise ValueError("返回内容为空")

    for strict_mode in (True, False):
        try:
            parsed = json.loads(text, strict=strict_mode)
            return parsed if isinstance(parsed, dict) else {"result": parsed}
        except Exception:
            pass

    if "```" in text:
        parts = text.split("```")
        for part in parts[1::2]:
            candidate = part.strip()
            if candidate.lower().startswith("json"):
                candidate = candidate[4:].strip()
            for strict_mode in (True, False):
                try:
                    parsed = json.loads(candidate, strict=strict_mode)
                    return parsed if isinstance(parsed, dict) else {"result": parsed}
                except Exception:
                    continue

    best_obj: Optional[Dict[str, Any]] = None
    best_span = -1
    first_brace = text.find("{")
    starts_with_object = first_brace >= 0 and not text[:first_brace].strip()
    for strict_mode in (True, False):
        decoder = json.JSONDecoder(strict=strict_mode)
        if starts_with_object:
            # When the text begins directly with '{', a failed decode at index 0
            # means the top-level JSON object is broken or truncated (e.g. hit
            # max_tokens). Never skip past index 0 to silently return an inner
            # child object from inside the unclosed outer JSON.
            try:
                obj, _end = decoder.raw_decode(text, first_brace)
                if isinstance(obj, dict):
                    return obj
            except Exception:
                continue
            continue
        for idx, ch in enumerate(text):
            if ch != "{":
                continue
            try:
                obj, end = decoder.raw_decode(text, idx)
                if isinstance(obj, dict):
                    span = end - idx
                    if span > best_span:
                        best_span = span
                        best_obj = obj
                        if span >= int(len(text) * 0.9):
                            return best_obj
            except Exception:
                continue
        if best_obj is not None:
            return best_obj
    raise ValueError(f"未在输出中解析到合法 JSON 对象：{text[:180]}")


def build_cli_env(
    runtime: str,
    allowlist: Optional[List[str]] = None,
    *,
    inline_api_key: str = "",
    api_key_env: str = "",
) -> Dict[str, str]:
    base_keys = [
        "PATH",
        "PATHEXT",
        "SystemRoot",
        "WINDIR",
        "COMSPEC",
        "TEMP",
        "TMP",
        "HOME",
        "USERPROFILE",
        "HOMEDRIVE",
        "HOMEPATH",
        "APPDATA",
        "LOCALAPPDATA",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
        "LANG",
        "LC_ALL",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
        "SSL_CERT_FILE",
        "NODE_EXTRA_CA_CERTS",
    ]
    extra_keys = list(RUNTIME_DEFAULT_ENV_KEYS.get(runtime, []))
    if api_key_env:
        extra_keys.append(api_key_env)

    env: Dict[str, str] = {}
    for k in [*base_keys, *(allowlist or []), *extra_keys]:
        if k in os.environ:
            env[k] = os.environ[k]

    if inline_api_key:
        target_env = api_key_env or (extra_keys[0] if extra_keys else "OPENAI_API_KEY")
        env[target_env] = inline_api_key
    return env


CLI_COMPACT_JSON_THRESHOLD_BYTES = 12 * 1024


def serialize_cli_payload(
    user_payload: Any,
    *,
    compact_threshold_bytes: int = CLI_COMPACT_JSON_THRESHOLD_BYTES,
) -> str:
    """Serialize CLI input payload to JSON; switch to compact encoding above threshold."""
    compact = json.dumps(user_payload, ensure_ascii=False, separators=(",", ":"))
    if len(compact.encode("utf-8")) > compact_threshold_bytes:
        return compact
    pretty = json.dumps(user_payload, ensure_ascii=False, indent=2)
    if len(pretty.encode("utf-8")) > compact_threshold_bytes:
        return compact
    return pretty


@dataclass
class CliCallResult:
    ok: bool
    payload: Optional[Dict[str, Any]] = None
    raw_text: str = ""
    error_message: str = ""
    provider: str = ""
    model: str = ""
    calls_used: int = 1
    runtime_sec: float = 0.0


class CliLlmClient:
    """Headless JSON-mode CLI caller shared by L1 deliberation, L2 QA, and L3 execution."""

    def __init__(
        self,
        *,
        runtime: str = "gemini-cli",
        model: str = "",
        env_allowlist: Optional[List[str]] = None,
        api_key_env: str = "",
        api_key: Optional[str] = None,
    ) -> None:
        self.runtime = runtime
        self.provider = runtime
        self.model = model
        self.env_allowlist = env_allowlist or list(RUNTIME_DEFAULT_ENV_KEYS.get(runtime, ["OPENAI_API_KEY"]))
        self.api_key_env = api_key_env
        self._inline_api_key = (api_key or "").strip()

    def _clean_model(self) -> str:
        m = self.model.strip()
        return "" if (m in GENERIC_MODEL_PLACEHOLDERS or m == self.runtime) else m

    def _build_command(
        self,
        exe: str,
        *,
        codex_out_file: Optional[Path] = None,
        structured_only: bool = False,
        agy_prompt: Optional[str] = None,
        agy_prompt_file: Optional[Path] = None,
        timeout_sec: int = 180,
    ) -> List[str]:
        use_model = self._clean_model()
        if self.runtime == "agy-cli":
            cmd = [
                exe,
                "--output-format",
                "text",
                "--disable-slash-commands",
                "--print-timeout",
                f"{max(15, int(timeout_sec))}s",
            ]
            if agy_prompt_file is not None:
                cmd.extend([
                    "--add-dir",
                    str(agy_prompt_file.parent),
                    "--dangerously-skip-permissions",
                ])
            if use_model:
                cmd.extend(["--model", use_model])
            cmd.extend(["-p", agy_prompt or ""])
            return cmd
        if self.runtime == "gemini-cli":
            return [
                exe,
                *(["-m", use_model] if use_model else []),
                "-p",
                "",
                "-o",
                "text",
                *(["--approval-mode", "default"] if structured_only else []),
            ]
        if self.runtime == "claude-cli":
            return [
                exe,
                "-p",
                "--output-format",
                "text",
                "--no-session-persistence",
                *(["--tools", "", "--disallowedTools", "mcp__*"] if structured_only else []),
                *(["--model", use_model] if use_model else []),
            ]
        if self.runtime == "codex-cli":
            cmd = [exe, "exec", "--ephemeral", "-s", "read-only"]
            if structured_only:
                cmd.append("--skip-git-repo-check")
            if codex_out_file is not None:
                cmd.extend(["-o", str(codex_out_file)])
            if use_model:
                cmd.extend(["-m", use_model])
            cmd.append("-")
            return cmd
        return [exe]

    def invoke(
        self,
        task_kind: str,
        system_prompt: str,
        user_payload: Dict[str, Any],
        *,
        timeout_sec: int = 180,
        cwd: Optional[str] = None,
    ) -> CliCallResult:
        started = time.perf_counter()
        exe = resolve_cli_executable(self.runtime)
        if exe is None:
            return CliCallResult(
                ok=False,
                error_message=f"本机未检测到 CLI '{self.runtime}'，请安装或切回其他可用 CLI / API / Mock。",
                provider=self.provider,
                model=self.model or "default",
                calls_used=0,
                runtime_sec=round(time.perf_counter() - started, 4),
            )

        codex_out: Optional[Path] = None
        agy_prompt_file: Optional[Path] = None
        if self.runtime == "codex-cli":
            fd, tmp_name = tempfile.mkstemp(prefix="se_codex_", suffix=".txt")
            os.close(fd)
            codex_out = Path(tmp_name)

        payload_json = serialize_cli_payload(user_payload)
        prompt = (
            f"{system_prompt}\n\n"
            "请严格只输出一个合法 JSON 对象，不要输出额外解释文字或 Markdown 围栏。\n"
            f"输入载荷:\n{payload_json}\n"
        )
        agy_prompt_arg: Optional[str] = None
        stdin_payload: Optional[str] = prompt
        if self.runtime == "agy-cli":
            stdin_payload = None
            if len(prompt) > 22000:
                tmp_dir = cwd if cwd and Path(cwd).is_dir() else None
                fd, tmp_p = tempfile.mkstemp(dir=tmp_dir, prefix="se_agy_prompt_", suffix=".txt")
                os.close(fd)
                agy_prompt_file = Path(tmp_p)
                agy_prompt_file.write_text(prompt, encoding="utf-8")
                agy_prompt_arg = (
                    f"Read the complete instructions and input payload from {agy_prompt_file} "
                    "and reply ONLY with the required raw JSON object."
                )
            else:
                agy_prompt_arg = prompt

        cmd = self._build_command(
            exe,
            codex_out_file=codex_out,
            structured_only=cwd is not None,
            agy_prompt=agy_prompt_arg,
            agy_prompt_file=agy_prompt_file,
            timeout_sec=timeout_sec,
        )
        env = build_cli_env(
            self.runtime,
            self.env_allowlist,
            inline_api_key=self._inline_api_key,
            api_key_env=self.api_key_env,
        )

        try:
            proc = subprocess.Popen(
                cmd,
                cwd=cwd,
                env=env,
                stdin=subprocess.PIPE if stdin_payload is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            try:
                stdout, stderr = proc.communicate(input=stdin_payload, timeout=timeout_sec)
            except subprocess.TimeoutExpired:
                if os.name == "nt":
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
                else:
                    proc.kill()
                proc.communicate()
                return CliCallResult(
                    ok=False,
                    error_message=f"CLI ({self.runtime}) 调用超时 ({timeout_sec}s)，已清理子进程。",
                    provider=self.provider,
                    model=self.model or "default",
                    runtime_sec=round(time.perf_counter() - started, 4),
                )

            out_text = stdout
            if codex_out is not None and codex_out.exists():
                file_text = codex_out.read_text(encoding="utf-8", errors="replace").strip()
                if file_text:
                    out_text = file_text

            if proc.returncode != 0:
                err_msg = (stderr or stdout or "").strip()
                lines = [ln.strip() for ln in err_msg.splitlines() if ln.strip()]
                brief = " | ".join(lines[:3])[:260] if lines else f"exit={proc.returncode}"
                return CliCallResult(
                    ok=False,
                    error_message=f"{self.runtime} 执行失败：{brief}",
                    provider=self.provider,
                    model=self.model or "default",
                    runtime_sec=round(time.perf_counter() - started, 4),
                )

            parsed = extract_json_object(out_text)
            return CliCallResult(
                ok=True,
                payload=parsed,
                raw_text=out_text,
                provider=self.provider,
                model=self.model or "default",
                runtime_sec=round(time.perf_counter() - started, 4),
            )
        except Exception as exc:
            return CliCallResult(
                ok=False,
                error_message=f"{self.runtime} 响应解析失败 ({task_kind})：{exc}",
                provider=self.provider,
                model=self.model or "default",
                runtime_sec=round(time.perf_counter() - started, 4),
            )
        finally:
            if codex_out is not None:
                try:
                    codex_out.unlink(missing_ok=True)
                except Exception:
                    pass
            if agy_prompt_file is not None:
                try:
                    agy_prompt_file.unlink(missing_ok=True)
                except Exception:
                    pass
