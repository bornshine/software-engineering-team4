from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..handoff_loader import compute_file_sha256
from ..schemas import ArtifactFile, ArtifactManifest
from .base import WorkerResult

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
    "mock-v1",
}

RUNTIME_EXE_CANDIDATES: Dict[str, List[str]] = {
    "gemini-cli": ["gemini.cmd", "gemini.exe", "gemini.bat", "gemini"],
    "claude-cli": ["claude.cmd", "claude.exe", "claude.bat", "claude"],
    "codex-cli": ["codex.exe", "codex.cmd", "codex.bat", "codex"],
}

RUNTIME_DEFAULT_ENV_KEYS: Dict[str, List[str]] = {
    "gemini-cli": ["GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_GENAI_USE_GCA", "GOOGLE_CLOUD_PROJECT"],
    "claude-cli": ["ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN"],
    "codex-cli": ["OPENAI_API_KEY", "OPENAI_BASE_URL", "CODEX_API_KEY"],
}


def resolve_cli_executable(runtime: str) -> Optional[str]:
    """跨平台解析本地 CLI 可执行文件（Windows 下优先 .exe/.cmd/.bat，避免误触无后缀脚本报错）。"""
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
    """轻量探测本机 Magpie 反代网关是否已安装及运行（绕过系统代理，超时 ≤0.5s，绝不阻塞）。"""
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
            raw = json.loads(resp.read().decode("utf-8"))
        data = raw.get("data") if isinstance(raw, dict) else []
        if isinstance(data, list):
            info["running"] = True
            info["models"] = [str(m.get("id", "")) for m in data if isinstance(m, dict) and m.get("id")]
    except Exception:
        pass
    return info


def detect_local_runtimes() -> Dict[str, Any]:
    """探测本机已安装的 CLI、Magpie 网关与常见 API 密钥环境变量状态（绝不返回密钥明文）。"""
    clis: List[Dict[str, Any]] = []
    for rt in ("gemini-cli", "claude-cli", "codex-cli"):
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
    return {
        "clis": clis,
        "env_keys": {k: bool(os.environ.get(k, "").strip()) for k in env_keys},
        "magpie": detect_local_magpie(),
    }


def extract_json_object(raw_text: str) -> Dict[str, Any]:
    """健壮提取 JSON 对象（兼容代码围栏、未转义控制字符与前后日志输出，优先取最大跨度顶层对象）。"""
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
            cand = part.strip()
            if cand.lower().startswith("json"):
                cand = cand[4:].strip()
            for strict_mode in (True, False):
                try:
                    parsed = json.loads(cand, strict=strict_mode)
                    return parsed if isinstance(parsed, dict) else {"result": parsed}
                except Exception:
                    continue
    best_obj: Optional[Dict[str, Any]] = None
    best_span = -1
    for strict_mode in (True, False):
        decoder = json.JSONDecoder(strict=strict_mode)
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
                        # 若已覆盖文本主体（>=90%），立即返回避免重复扫描内部子对象
                        if span >= int(len(text) * 0.9):
                            return best_obj
            except Exception:
                continue
        if best_obj is not None:
            return best_obj
    raise ValueError(f"未在输出中解析到合法 JSON 对象：{text[:180]}")


def _build_restricted_env(
    runtime: str,
    allowlist: List[str],
    *,
    inline_api_key: str = "",
    api_key_env: str = "",
) -> Dict[str, str]:
    """§7.5 白名单注入 CLI 运行环境变量：保留本机登录态与代理变量，按白名单注入目标密钥。"""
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
    extra = list(RUNTIME_DEFAULT_ENV_KEYS.get(runtime, []))
    if api_key_env:
        extra.append(api_key_env)
    env: Dict[str, str] = {}
    for k in [*base_keys, *allowlist, *extra]:
        if k in os.environ:
            env[k] = os.environ[k]
    if inline_api_key:
        target = api_key_env or (extra[0] if extra else "OPENAI_API_KEY")
        env[target] = inline_api_key
    return env


class CliWorker:
    """
    §7.4 原厂 Agent CLI Worker（codex-cli / claude-cli / gemini-cli）：
    - 支持每角色独立指定 runtime 与 model，支持 Windows .cmd/.exe 跨平台调用；
    - 在隔离尝试工作区 workdir 中以独立子进程启动 + 超时强杀整棵进程树。
    """

    mode = "cli"

    def __init__(
        self,
        role: str,
        *,
        runtime: str = "codex-cli",
        model: str = "",
        env_allowlist: Optional[List[str]] = None,
        api_key_env: str = "",
        api_key: Optional[str] = None,
    ) -> None:
        self.role = role
        self.runtime = runtime
        self.provider = runtime
        self.model = model
        self.env_allowlist = env_allowlist or list(RUNTIME_DEFAULT_ENV_KEYS.get(runtime, ["OPENAI_API_KEY"]))
        self.api_key_env = api_key_env
        self._inline_api_key = (api_key or "").strip()

    def _clean_model(self) -> str:
        m = self.model.strip()
        return "" if m in GENERIC_MODEL_PLACEHOLDERS else m

    def _build_command(self, exe: str, *, read_only: bool = False, codex_out_file: Optional[Path] = None) -> List[str]:
        use_model = self._clean_model()
        if self.runtime == "gemini-cli":
            return [exe, *(["-m", use_model] if use_model else []), "-p", "", "-o", "text"]
        if self.runtime == "claude-cli":
            return [
                exe,
                "-p",
                "--output-format",
                "text",
                "--no-session-persistence",
                *(["--model", use_model] if use_model else []),
            ]
        if self.runtime == "codex-cli":
            sandbox_mode = "read-only" if read_only else "workspace-write"
            cmd = [exe, "exec", "--ephemeral", "-s", sandbox_mode]
            if codex_out_file is not None:
                cmd.extend(["-o", str(codex_out_file)])
            if use_model:
                cmd.extend(["-m", use_model])
            cmd.append("-")
            return cmd
        return [exe]

    def ping(self, *, timeout_sec: int = 35) -> Dict[str, Any]:
        """实时连通性探活（只读无副作用）。"""
        started = time.perf_counter()
        exe = resolve_cli_executable(self.runtime)
        if exe is None:
            return {
                "ok": False,
                "mode": "cli",
                "provider": self.runtime,
                "model": self.model or "default",
                "latency_sec": round(time.perf_counter() - started, 4),
                "reply": "",
                "error_message": f"本机未检测到 CLI '{self.runtime}'，请安装或切回其他可用 CLI / API / Mock。",
            }

        codex_out: Optional[Path] = None
        if self.runtime == "codex-cli":
            fd, tmp_name = tempfile.mkstemp(prefix="orch_codex_ping_", suffix=".txt")
            os.close(fd)
            codex_out = Path(tmp_name)

        cmd = self._build_command(exe, read_only=True, codex_out_file=codex_out)
        env = _build_restricted_env(
            self.runtime,
            self.env_allowlist,
            inline_api_key=self._inline_api_key,
            api_key_env=self.api_key_env,
        )
        try:
            proc = subprocess.Popen(
                cmd,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            try:
                stdout, stderr = proc.communicate(
                    input='你是连接测试助手。严格只输出 JSON：{"ping":"ok"}，不要输出其他字符。\n',
                    timeout=timeout_sec,
                )
            except subprocess.TimeoutExpired:
                if os.name == "nt":
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
                else:
                    proc.kill()
                proc.communicate()
                return {
                    "ok": False,
                    "mode": "cli",
                    "provider": self.runtime,
                    "model": self.model or "default",
                    "latency_sec": round(time.perf_counter() - started, 4),
                    "reply": "",
                    "error_message": f"{self.runtime} 连接超时 ({timeout_sec}s)",
                }

            out_text = stdout
            if codex_out is not None and codex_out.exists():
                ft = codex_out.read_text(encoding="utf-8", errors="replace").strip()
                if ft:
                    out_text = ft

            if proc.returncode != 0:
                lines = [ln.strip() for ln in (stderr or stdout or "").splitlines() if ln.strip()]
                brief = " | ".join(lines[:3])[:260] if lines else f"exit={proc.returncode}"
                return {
                    "ok": False,
                    "mode": "cli",
                    "provider": self.runtime,
                    "model": self.model or "default",
                    "latency_sec": round(time.perf_counter() - started, 4),
                    "reply": "",
                    "error_message": f"{self.runtime} 执行失败：{brief}",
                }

            parsed = extract_json_object(out_text)
            return {
                "ok": True,
                "mode": "cli",
                "provider": self.runtime,
                "model": self.model or "default",
                "latency_sec": round(time.perf_counter() - started, 4),
                "reply": json.dumps(parsed, ensure_ascii=False)[:120],
                "error_message": "",
            }
        except Exception as exc:
            return {
                "ok": False,
                "mode": "cli",
                "provider": self.runtime,
                "model": self.model or "default",
                "latency_sec": round(time.perf_counter() - started, 4),
                "reply": "",
                "error_message": f"{self.runtime} 测试异常：{exc}",
            }
        finally:
            if codex_out is not None:
                try:
                    codex_out.unlink(missing_ok=True)
                except Exception:
                    pass

    def run(self, ctx: Dict[str, Any], workdir: Path, timeout_sec: int) -> WorkerResult:
        started = time.perf_counter()
        prompt_path = workdir / ".task_prompt.json"
        prompt_path.write_text(json.dumps(ctx, ensure_ascii=False, indent=2), encoding="utf-8")

        exe = resolve_cli_executable(self.runtime)
        if exe is None:
            if prompt_path.exists():
                prompt_path.unlink()
            return WorkerResult(
                ok=False,
                error_message=f"未安装原厂 CLI '{self.runtime}'，请在「模型配置」切换可用 CLI / API / Mock。",
                runtime_sec=round(time.perf_counter() - started, 4),
            )

        cmd = self._build_command(exe, read_only=False)
        env = _build_restricted_env(
            self.runtime,
            self.env_allowlist,
            inline_api_key=self._inline_api_key,
            api_key_env=self.api_key_env,
        )
        try:
            popen_kwargs: Dict[str, Any] = {
                "cwd": str(workdir),
                "env": env,
                "stdin": subprocess.PIPE,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
            }
            if os.name != "nt":
                popen_kwargs["start_new_session"] = True
            proc = subprocess.Popen(cmd, **popen_kwargs)
            prompt_text = (
                f"请严格按 .task_prompt.json 完成任务 {ctx['task_id']}，仅修改允许目录 {ctx['writable_paths']}。\n"
            )
            try:
                stdout, stderr = proc.communicate(input=prompt_text, timeout=timeout_sec)
            except subprocess.TimeoutExpired:
                if os.name == "nt":
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
                else:
                    try:
                        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                    except Exception:
                        proc.kill()
                proc.communicate()
                return WorkerResult(
                    ok=False,
                    timed_out=True,
                    error_message=f"CLI 进程超时 ({timeout_sec}s) 已强杀进程树",
                    api_calls=1,
                    cost=0.1,
                    runtime_sec=round(time.perf_counter() - started, 4),
                )
            finally:
                if prompt_path.exists():
                    prompt_path.unlink()

            if proc.returncode != 0:
                return WorkerResult(
                    ok=False,
                    error_message=f"CLI 执行失败 (exit={proc.returncode}): {(stderr or stdout)[:400]}",
                    api_calls=1,
                    cost=0.1,
                    runtime_sec=round(time.perf_counter() - started, 4),
                )

            # 自动扫描 CLI 在允许独占目录内真实落盘的产物文件并计算 SHA-256
            scanned_files: List[ArtifactFile] = []
            seen_rel: set[str] = set()
            root_res = workdir.resolve()
            for prefix in ctx.get("writable_paths", []):
                norm_pref = str(prefix).replace("\\", "/").lstrip("/")
                target = (root_res / norm_pref).resolve()
                if not target.is_relative_to(root_res) or not target.exists():
                    continue
                candidates = [target] if target.is_file() else sorted(p for p in target.rglob("*") if p.is_file())
                for fpath in candidates:
                    rel = fpath.relative_to(root_res).as_posix()
                    if rel == ".git" or rel.startswith(".git/") or rel in seen_rel:
                        continue
                    seen_rel.add(rel)
                    scanned_files.append(ArtifactFile(path=rel, sha256=compute_file_sha256(fpath)))

            return WorkerResult(
                ok=True,
                manifest=ArtifactManifest(
                    task_id=ctx["task_id"],
                    attempt=int(ctx.get("attempt", 1)),
                    files=scanned_files,
                    summary=f"CLI ({self.runtime}/{self.model or 'default'}) 完成任务: {stdout.strip()[:200]}",
                    api_calls=1,
                    cost=0.1,
                ),
                api_calls=1,
                cost=0.1,
                runtime_sec=round(time.perf_counter() - started, 4),
            )
        except Exception as exc:
            if prompt_path.exists():
                prompt_path.unlink()
            return WorkerResult(
                ok=False,
                error_message=f"CLI 调用异常: {exc}",
                runtime_sec=round(time.perf_counter() - started, 4),
            )
