"""Live local model & CLI discovery (zero hardcoded phantom models).

Probes actually running local gateways (Magpie, Ollama, LM Studio, custom OpenAI-compat
endpoints) and locally installed coding-agent CLIs (Claude CLI, Codex CLI, Gemini CLI)
in parallel with short timeouts and loopback proxy bypass.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from se_llm.http_limits import read_body
import json
import os
import shutil
import subprocess
from typing import Any, Dict, List, Optional, Tuple
import urllib.error
import urllib.parse
import urllib.request

from .cli_client import RUNTIME_DEFAULT_ENV_KEYS, resolve_cli_executable
from .http_client import DEFAULT_MAGPIE_API_BASE, is_loopback_url

CLI_METADATA: Dict[str, Dict[str, Any]] = {
    "agy-cli": {
        "label": "Antigravity (agy) CLI",
        "vendor": "google",
        "api_key_env": "GEMINI_API_KEY",
        "tags": ["fast", "architect", "code", "gameplay", "creative", "art", "vision", "review"],
        "description": "本机安装的 Antigravity (agy) CLI，内置 Gemini 等多档模型，可无头直连调用",
    },
    "claude-cli": {
        "label": "Claude CLI (本地)",
        "vendor": "anthropic",
        "api_key_env": "ANTHROPIC_API_KEY",
        "tags": ["architect", "code", "gameplay", "narrative", "creative", "review"],
        "description": "本机安装的 Claude Code CLI，擅长全局架构、叙事写作与代码工程",
    },
    "codex-cli": {
        "label": "Codex CLI (本地)",
        "vendor": "openai",
        "api_key_env": "OPENAI_API_KEY",
        "tags": ["architect", "code", "gameplay", "review"],
        "description": "本机安装的 OpenAI Codex CLI，擅长系统契约、代码实现与逻辑判官",
    },
    "gemini-cli": {
        "label": "Gemini CLI (本地)",
        "vendor": "google",
        "api_key_env": "GEMINI_API_KEY",
        "tags": ["fast", "architect", "creative", "art", "vision", "review"],
        "description": "本机安装的 Gemini CLI，擅长多模态视觉理解、发散创意与跨厂商异构审校",
    },
}

DEFAULT_OLLAMA_HOST = "http://127.0.0.1:11434"
DEFAULT_LMSTUDIO_BASE = "http://127.0.0.1:1234/v1"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _http_get_json(url: str, *, headers: Optional[Dict[str, str]] = None, timeout: float = 0.8) -> Tuple[bool, Any, str]:
    req = urllib.request.Request(url, headers=headers or {}, method="GET")
    try:
        if is_loopback_url(url):
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=timeout) as resp:
                raw = read_body(resp, timeout).decode("utf-8", errors="replace")
        else:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = read_body(resp, timeout).decode("utf-8", errors="replace")
        return True, json.loads(raw), ""
    except urllib.error.HTTPError as exc:
        return False, None, f"HTTP {exc.code}"
    except Exception as exc:
        return False, None, str(exc)


def _extract_openai_model_ids(raw: Any) -> List[str]:
    if not isinstance(raw, dict):
        return []
    data = raw.get("data")
    if not isinstance(data, list):
        return []
    out: List[str] = []
    seen: set[str] = set()
    for item in data:
        if isinstance(item, dict) and item.get("id"):
            mid = str(item["id"]).strip()
            if mid and mid not in seen:
                seen.add(mid)
                out.append(mid)
        elif isinstance(item, str) and item.strip() and item.strip() not in seen:
            seen.add(item.strip())
            out.append(item.strip())
    return out


def probe_magpie_gateway(api_base: Optional[str] = None, *, timeout: float = 0.8) -> Dict[str, Any]:
    """Probe local Magpie proxy gateway; returns running=False and empty models if closed."""
    exe = shutil.which("magpie.com") or shutil.which("magpie.exe") or shutil.which("magpie")
    base_url = (api_base or os.environ.get("MAGPIE_BASE_URL") or DEFAULT_MAGPIE_API_BASE).strip().rstrip("/")
    key = os.environ.get("MAGPIE_API_KEY", "").strip() or "magpie"
    ok, raw, err = _http_get_json(
        f"{base_url}/models",
        headers={"Authorization": f"Bearer {key}"},
        timeout=timeout,
    )
    models = _extract_openai_model_ids(raw) if ok else []
    running = bool(ok and isinstance(raw, dict) and isinstance(raw.get("data"), list))
    return {
        "id": "magpie",
        "name": "Magpie 本地反代网关",
        "kind": "gateway",
        "provider": "magpie",
        "endpoint": base_url,
        "api_base": base_url,
        "api_key_env": "MAGPIE_API_KEY",
        "installed": bool(exe),
        "path": exe or "",
        "running": running,
        "models": models,
        "model_count": len(models),
        "error": "" if running else (err or "未启动"),
    }


def probe_ollama(host: Optional[str] = None, *, timeout: float = 0.8) -> Dict[str, Any]:
    """Probe local Ollama daemon via /api/tags (with /v1/models fallback)."""
    exe = shutil.which("ollama.exe") or shutil.which("ollama")
    raw_host = (host or os.environ.get("OLLAMA_HOST") or DEFAULT_OLLAMA_HOST).strip().rstrip("/")
    if not raw_host.startswith(("http://", "https://")):
        raw_host = f"http://{raw_host}"
    api_base = f"{raw_host}/v1"

    ok, raw, err = _http_get_json(f"{raw_host}/api/tags", timeout=timeout)
    models: List[str] = []
    running = False
    if ok and isinstance(raw, dict) and isinstance(raw.get("models"), list):
        running = True
        for item in raw["models"]:
            if isinstance(item, dict):
                name = str(item.get("name") or item.get("model") or "").strip()
                if name and name not in models:
                    models.append(name)
    else:
        ok2, raw2, err2 = _http_get_json(f"{api_base}/models", timeout=timeout)
        if ok2 and isinstance(raw2, dict) and isinstance(raw2.get("data"), list):
            running = True
            models = _extract_openai_model_ids(raw2)
        else:
            err = err or err2

    return {
        "id": "ollama",
        "name": "Ollama 本地模型服务",
        "kind": "gateway",
        "provider": "compatible",
        "endpoint": api_base,
        "api_base": api_base,
        "api_key_env": "OLLAMA_API_KEY",
        "installed": bool(exe),
        "path": exe or "",
        "running": running,
        "models": models,
        "model_count": len(models),
        "error": "" if running else (err or "未启动"),
    }


def probe_lmstudio(api_base: Optional[str] = None, *, timeout: float = 0.8) -> Dict[str, Any]:
    """Probe local LM Studio OpenAI-compatible server."""
    base_url = (api_base or os.environ.get("LMSTUDIO_BASE_URL") or DEFAULT_LMSTUDIO_BASE).strip().rstrip("/")
    ok, raw, err = _http_get_json(f"{base_url}/models", timeout=timeout)
    models = _extract_openai_model_ids(raw) if ok else []
    running = bool(ok and isinstance(raw, dict) and isinstance(raw.get("data"), list))
    return {
        "id": "lmstudio",
        "name": "LM Studio 本地服务",
        "kind": "gateway",
        "provider": "compatible",
        "endpoint": base_url,
        "api_base": base_url,
        "api_key_env": "OPENAI_API_KEY",
        "installed": running,
        "path": "",
        "running": running,
        "models": models,
        "model_count": len(models),
        "error": "" if running else (err or "未启动"),
    }


def probe_openai_compat_endpoint(
    endpoint: str,
    *,
    source_id: Optional[str] = None,
    name: Optional[str] = None,
    api_key: str = "",
    api_key_env: str = "OPENAI_API_KEY",
    timeout: float = 1.0,
) -> Dict[str, Any]:
    """Probe any custom OpenAI-compatible gateway URL (e.g. CLIProxyAPI / vLLM / OneAPI)."""
    base_url = endpoint.strip().rstrip("/")
    if not base_url.endswith("/v1"):
        probe_url = f"{base_url}/v1/models"
        resolved_base = f"{base_url}/v1"
    else:
        probe_url = f"{base_url}/models"
        resolved_base = base_url

    key = api_key.strip() or os.environ.get(api_key_env, "").strip() or ("local" if is_loopback_url(resolved_base) else "")
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    ok, raw, err = _http_get_json(probe_url, headers=headers, timeout=timeout)
    if not ok and probe_url.endswith("/v1/models"):
        ok2, raw2, err2 = _http_get_json(f"{base_url}/models", headers=headers, timeout=timeout)
        if ok2:
            ok, raw, err = ok2, raw2, err2
            resolved_base = base_url
    models = _extract_openai_model_ids(raw) if ok else []
    running = bool(ok and isinstance(raw, dict) and isinstance(raw.get("data"), list))
    parsed = urllib.parse.urlparse(resolved_base)
    host_tag = f"{parsed.hostname or 'custom'}:{parsed.port or (443 if parsed.scheme == 'https' else 80)}"
    return {
        "id": source_id or f"custom:{host_tag}",
        "name": name or f"自定义本地网关 ({host_tag})",
        "kind": "gateway",
        "provider": "compatible",
        "endpoint": resolved_base,
        "api_base": resolved_base,
        "api_key_env": api_key_env,
        "installed": running,
        "path": "",
        "running": running,
        "models": models,
        "model_count": len(models),
        "error": "" if running else (err or "连接失败"),
    }


def _probe_agy_models(exe: str, *, timeout: float = 15.0) -> List[Tuple[str, str]]:
    """Query `agy models` to discover actual models available in the user's agy CLI account."""
    try:
        proc = subprocess.run(
            [exe, "models"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        if proc.returncode != 0:
            return []
        out: List[Tuple[str, str]] = []
        seen: set[str] = set()
        for raw_line in (proc.stdout or "").splitlines():
            line = raw_line.strip()
            if not line or line.lower().startswith("fetching"):
                continue
            if "\t" in line:
                mid, disp = line.split("\t", 1)
                mid, disp = mid.strip(), disp.strip()
            else:
                parts = line.split(None, 1)
                mid = parts[0].strip()
                disp = parts[1].strip() if len(parts) > 1 else mid
            if mid and " " not in mid and mid not in seen:
                seen.add(mid)
                out.append((mid, disp or mid))
        return out
    except Exception:
        return []


def probe_local_clis() -> List[Dict[str, Any]]:
    """Detect locally installed coding-agent CLIs that can be invoked directly."""
    out: List[Dict[str, Any]] = []
    for rt in ("agy-cli", "claude-cli", "codex-cli", "gemini-cli"):
        exe = resolve_cli_executable(rt)
        meta = CLI_METADATA[rt]
        env_present = any(bool(os.environ.get(k, "").strip()) for k in RUNTIME_DEFAULT_ENV_KEYS.get(rt, []))
        cli_models: List[Tuple[str, str]] = []
        if exe and rt == "agy-cli":
            cli_models = _probe_agy_models(exe)
        out.append(
            {
                "id": f"cli:{rt}",
                "runtime": rt,
                "name": meta["label"],
                "kind": "cli",
                "provider": rt,
                "vendor": meta["vendor"],
                "api_key_env": meta["api_key_env"],
                "installed": bool(exe),
                "running": bool(exe),
                "path": exe or "",
                "env_configured": env_present,
                "tags": list(meta["tags"]),
                "description": meta["description"],
                "models": [{"id": mid, "label": disp} for mid, disp in cli_models],
                "model_count": len(cli_models) if cli_models else (1 if exe else 0),
                "error": "" if exe else "未在 PATH 中找到可执行文件",
            }
        )
    return out


def discover_local_ecosystem(
    *,
    custom_endpoints: Optional[List[str]] = None,
    timeout: float = 0.8,
    probe_clis: bool = True,
) -> Dict[str, Any]:
    """Scan all local model gateways and CLIs concurrently; zero phantom defaults.

    probe_clis=False 时完全跳过本地 CLI 探测（真实测评默认由 ModelPoolStore 过滤，
    此开关用于连探测开销都不想付的场景）。
    """
    extra_urls: List[str] = []
    seen_urls: set[str] = set()
    known_bases = {
        (os.environ.get("MAGPIE_BASE_URL") or DEFAULT_MAGPIE_API_BASE).strip().rstrip("/"),
        f"{(os.environ.get('OLLAMA_HOST') or DEFAULT_OLLAMA_HOST).strip().rstrip('/')}/v1",
        (os.environ.get("LMSTUDIO_BASE_URL") or DEFAULT_LMSTUDIO_BASE).strip().rstrip("/"),
    }
    env_openai_base = (os.environ.get("OPENAI_BASE_URL") or "").strip().rstrip("/")
    if env_openai_base and is_loopback_url(env_openai_base) and env_openai_base not in known_bases:
        extra_urls.append(env_openai_base)
        seen_urls.add(env_openai_base)
    for raw_ep in custom_endpoints or []:
        ep = str(raw_ep or "").strip().rstrip("/")
        if ep and ep not in seen_urls and ep not in known_bases:
            extra_urls.append(ep)
            seen_urls.add(ep)

    with ThreadPoolExecutor(max_workers=6, thread_name_prefix="local-model-probe") as pool:
        fut_magpie = pool.submit(probe_magpie_gateway, None, timeout=timeout)
        fut_ollama = pool.submit(probe_ollama, None, timeout=timeout)
        fut_lmstudio = pool.submit(probe_lmstudio, None, timeout=timeout)
        fut_clis = pool.submit(probe_local_clis) if probe_clis else None
        fut_extras = [pool.submit(probe_openai_compat_endpoint, ep, timeout=max(timeout, 1.0)) for ep in extra_urls]

        magpie = fut_magpie.result()
        ollama = fut_ollama.result()
        lmstudio = fut_lmstudio.result()
        clis = fut_clis.result() if fut_clis is not None else []
        extras = [f.result() for f in fut_extras]

    sources: List[Dict[str, Any]] = [magpie, ollama, lmstudio, *extras, *clis]

    env_keys = [
        "MAGPIE_API_KEY",
        "MAGPIE_BASE_URL",
        "OLLAMA_HOST",
        "LMSTUDIO_BASE_URL",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "DEEPSEEK_API_KEY",
        "OPENAI_BASE_URL",
    ]
    env_status = {k: bool(os.environ.get(k, "").strip()) for k in env_keys}

    discovered_entries: List[Dict[str, Any]] = []
    # 1. Discovered gateway models (ONLY from sources that are genuinely running!)
    for src in (magpie, ollama, lmstudio, *extras):
        if not src.get("running"):
            continue
        src_id = src["id"]
        provider = src["provider"]
        api_base = src["api_base"]
        api_key_env = src["api_key_env"]
        for mid in src.get("models") or []:
            discovered_entries.append(
                {
                    "id": f"{src_id}::{mid}",
                    "adapter": "api",
                    "provider": provider,
                    "runtime": "api",
                    "model": mid,
                    "api_base": api_base,
                    "api_key_env": api_key_env,
                    "api_key": "",
                    "source_id": src_id,
                    "source_name": src["name"],
                    "source_kind": "gateway",
                    "origin": "discovered",
                    "available": True,
                }
            )

    # 2. Discovered local CLIs (ONLY CLIs actually installed on PATH!)
    for cli in clis:
        if not cli.get("installed"):
            continue
        rt = cli["runtime"]
        sub_models = cli.get("models") or []
        if rt == "agy-cli" and sub_models:
            # 展开 agy CLI 实测可用的各档模型（如 Gemini 4 Neon / Carbon / Hydrogen 等）
            preferred_default_enabled = {
                "gemini-4-neon-high",
                "gemini-4-carbon-medium",
                "gemini-4-hydrogen-medium",
                "gemini-4-hydrogen-low",
                "gemini-helium-high",
                "gemini-helium-medium",
            }
            for sm in sub_models:
                mid = str(sm.get("id") or "").strip()
                disp = str(sm.get("label") or mid).strip()
                if not mid:
                    continue
                low_mid = mid.lower()
                vend = "anthropic" if "claude" in low_mid else "google"
                is_claude = vend == "anthropic"
                # 默认勾选推荐的 Gemini 档位；其余档位及 Claude 档位均列在池中由用户随时勾选
                default_on = (mid in preferred_default_enabled) and not is_claude
                discovered_entries.append(
                    {
                        "id": f"cli::agy-cli::{mid}",
                        "label": f"AGY · {disp}",
                        "adapter": "cli",
                        "provider": "agy-cli",
                        "runtime": "agy-cli",
                        "model": mid,
                        "api_base": "",
                        "api_key_env": cli["api_key_env"],
                        "api_key": "",
                        "vendor": vend,
                        "modality": "chat",
                        "free_priority": True,
                        "enabled": default_on,
                        "source_id": cli["id"],
                        "source_name": cli["name"],
                        "source_kind": "cli",
                        "origin": "discovered",
                        "available": True,
                        "cli_path": cli["path"],
                    }
                )
            continue
        discovered_entries.append(
            {
                "id": f"cli::{rt}",
                "label": cli["name"],
                "adapter": "cli",
                "provider": rt,
                "runtime": rt,
                "model": "",
                "api_base": "",
                "api_key_env": cli["api_key_env"],
                "api_key": "",
                "vendor": cli["vendor"],
                "modality": "chat",
                "tags": list(cli["tags"]),
                "free_priority": True,
                "source_id": cli["id"],
                "source_name": cli["name"],
                "source_kind": "cli",
                "origin": "discovered",
                "available": True,
                "cli_path": cli["path"],
            }
        )

    return {
        "scanned_at": _utc_now_iso(),
        "sources": sources,
        "discovered_models": discovered_entries,
        "magpie": {
            "installed": magpie["installed"],
            "path": magpie["path"],
            "running": magpie["running"],
            "api_base": magpie["api_base"],
            "models": magpie["models"],
        },
        "ollama": {
            "installed": ollama["installed"],
            "path": ollama["path"],
            "running": ollama["running"],
            "api_base": ollama["api_base"],
            "models": ollama["models"],
        },
        "lmstudio": {
            "running": lmstudio["running"],
            "api_base": lmstudio["api_base"],
            "models": lmstudio["models"],
        },
        "clis": [
            {"runtime": c["runtime"], "installed": c["installed"], "path": c["path"], "name": c["name"]}
            for c in clis
        ],
        "env_keys": env_status,
        "custom_endpoints": extra_urls,
    }
