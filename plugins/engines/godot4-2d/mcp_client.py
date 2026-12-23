"""Minimal Godot AI MCP client (streamable HTTP) for the Godot engine plugin.

产品约束：
- 本模块只负责**发现并连接**用户自行安装的 Godot AI（godot_ai）MCP 插件；
- 绝不下载、安装、启用或配置任何 MCP 插件 / MCP 服务器；
- 未检测到 MCP 时抛出明确错误码，由插件如实呈现「未安装 / 不可操作」。

Godot AI MCP 服务由 Godot 编辑器中的 ``addons/godot_ai`` 插件自动启动，
默认在 ``127.0.0.1:<port>/mcp`` 提供 streamable HTTP MCP 接口；鉴权令牌写在
本机能力文件 ``godot-ai/capabilities/http-<port>.json`` 中（``http`` 字段），
请求头需携带 ``Authorization: Bearer <token>`` 与 ``Mcp-Session-Id``。
"""

from __future__ import annotations

from se_llm.http_limits import read_body
import json
import os
from pathlib import Path
import re
import sys
import threading
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple
import urllib.error
import urllib.request

MCP_PROTOCOL_VERSION = "2025-03-26"
CLIENT_INFO = {"name": "se-team4-godot-engine-plugin", "version": "1.0.0"}
MCP_ADDON_CANDIDATES = ("godot_ai",)


class GodotMcpError(Exception):
    """Structured MCP / Godot AI plugin error with a stable machine-readable code."""

    def __init__(self, code: str, message: str, details: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


class _SessionExpired(Exception):
    """Internal: streamable HTTP session expired; caller should re-initialize."""


@dataclass
class GodotMcpEndpoint:
    http_port: int
    token: str
    websocket_token: str = ""
    instance_nonce: str = ""
    capability_file: str = ""

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.http_port}/mcp"


def _capability_dirs() -> List[Path]:
    dirs: List[Path] = []
    env_override = os.environ.get("GODOT_AI_CAPABILITY_DIR", "").strip()
    if env_override:
        # 与 Godot AI 自身的 GODOT_AI_CAPABILITY_DIR 语义一致：显式指定时只查该目录（便于隔离测试与自定义部署）
        return [Path(env_override).expanduser()]
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA", "").strip()
        base = Path(local) if local else Path.home() / "AppData" / "Local"
        dirs.append(base / "godot-ai" / "capabilities")
    elif sys.platform == "darwin":
        dirs.append(Path.home() / "Library" / "Application Support" / "godot-ai" / "capabilities")
        dirs.append(Path.home() / "Library" / "Caches" / "godot-ai" / "capabilities")
    else:
        xdg_cache = os.environ.get("XDG_CACHE_HOME", "").strip()
        cache_root = Path(xdg_cache) if xdg_cache else Path.home() / ".cache"
        dirs.append(cache_root / "godot-ai" / "capabilities")
    # Deduplicate while preserving order
    out: List[Path] = []
    seen: set[str] = set()
    for d in dirs:
        key = str(d).lower()
        if key not in seen:
            seen.add(key)
            out.append(d)
    return out


def discover_endpoints() -> List[GodotMcpEndpoint]:
    """Scan local Godot AI capability files (read-only). Never installs anything."""
    endpoints: List[GodotMcpEndpoint] = []
    seen_ports: set[int] = set()
    for directory in _capability_dirs():
        try:
            if not directory.is_dir():
                continue
            files = sorted(directory.glob("http-*.json"))
        except OSError:
            continue
        for fpath in files:
            match = re.fullmatch(r"http-(\d+)\.json", fpath.name)
            if not match:
                continue
            port = int(match.group(1))
            if port in seen_ports:
                continue
            try:
                raw = json.loads(fpath.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(raw, dict):
                continue
            token = str(raw.get("http") or "").strip()
            if not token:
                continue
            seen_ports.add(port)
            endpoints.append(
                GodotMcpEndpoint(
                    http_port=port,
                    token=token,
                    websocket_token=str(raw.get("websocket") or ""),
                    instance_nonce=str(raw.get("instance_nonce") or ""),
                    capability_file=str(fpath),
                )
            )
    return endpoints


def parse_mcp_messages(raw: str, content_type: str = "") -> List[Dict[str, Any]]:
    """Parse either application/json or text/event-stream MCP responses."""
    messages: List[Dict[str, Any]] = []
    text = (raw or "").strip()
    if not text:
        return messages
    lowered_type = (content_type or "").lower()
    looks_sse = (
        "text/event-stream" in lowered_type
        or text.startswith("event:")
        or text.startswith("data:")
        or "\ndata:" in text
    )
    if not looks_sse:
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                return [m for m in parsed if isinstance(m, dict)]
            if isinstance(parsed, dict):
                return [parsed]
        except json.JSONDecodeError:
            pass
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("data:"):
            continue
        payload = stripped[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            obj = json.loads(payload)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, list):
            messages.extend(m for m in obj if isinstance(m, dict))
        elif isinstance(obj, dict):
            messages.append(obj)
    return messages


class GodotAiMcpClient:
    """Streamable HTTP MCP client for a running Godot AI server."""

    def __init__(self, endpoint: GodotMcpEndpoint, *, timeout: float = 10.0) -> None:
        self.endpoint = endpoint
        self.timeout = float(timeout)
        self.session_id: Optional[str] = None
        self.server_info: Dict[str, Any] = {}
        self.protocol_version: str = MCP_PROTOCOL_VERSION
        self._next_id = 0
        self._lock = threading.RLock()
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _post(self, payload: Dict[str, Any], *, notification: bool = False) -> Tuple[int, str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {self.endpoint.token}",
        }
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        req = urllib.request.Request(
            self.endpoint.url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                raw = read_body(resp, self.timeout).decode("utf-8", errors="replace")
                sid = resp.headers.get("Mcp-Session-Id") or resp.headers.get("mcp-session-id")
                if sid:
                    self.session_id = sid
                return resp.status, raw, resp.headers.get("Content-Type", "")
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = read_body(exc, 5, 65536).decode("utf-8", errors="replace")
            except Exception:
                pass
            if exc.code == 401:
                raise GodotMcpError(
                    "MCP_AUTH_FAILED",
                    "Godot AI MCP 服务拒绝了鉴权令牌（服务可能已重启或能力文件已过期），请刷新后重试。",
                    {"endpoint": self.endpoint.url, "status": 401},
                ) from None
            if exc.code in (400, 404) and ("session" in body.lower() or notification):
                raise _SessionExpired() from None
            raise GodotMcpError(
                "MCP_HTTP_ERROR",
                f"Godot AI MCP 请求失败（HTTP {exc.code}）：{body[:300]}",
                {"endpoint": self.endpoint.url, "status": exc.code, "body": body[:1000]},
            ) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise GodotMcpError(
                "MCP_SERVER_UNREACHABLE",
                f"无法连接 Godot AI MCP 服务 {self.endpoint.url}：{exc}",
                {"endpoint": self.endpoint.url},
            ) from None

    def initialize(self, *, timeout: Optional[float] = None) -> Dict[str, Any]:
        old_timeout = self.timeout
        if timeout is not None:
            self.timeout = float(timeout)
        try:
            with self._lock:
                self.session_id = None
                self._next_id = 1
                payload = {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": MCP_PROTOCOL_VERSION,
                        "capabilities": {},
                        "clientInfo": CLIENT_INFO,
                    },
                }
                _, raw, ctype = self._post(payload)
                result = None
                for msg in parse_mcp_messages(raw, ctype):
                    if msg.get("id") == 1 and isinstance(msg.get("result"), dict):
                        result = msg["result"]
                    elif "error" in msg and msg.get("id") == 1:
                        raise GodotMcpError(
                            "MCP_PROTOCOL_ERROR",
                            f"Godot AI MCP initialize 失败：{msg['error']}",
                            {"endpoint": self.endpoint.url},
                        )
                if result is None:
                    raise GodotMcpError(
                        "MCP_PROTOCOL_ERROR",
                        "Godot AI MCP initialize 响应缺少 result。",
                        {"endpoint": self.endpoint.url, "raw": raw[:500]},
                    )
                self.server_info = dict(result.get("serverInfo") or {})
                if result.get("protocolVersion"):
                    self.protocol_version = str(result["protocolVersion"])
                self._post({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}, notification=True)
                return result
        finally:
            self.timeout = old_timeout

    def _ensure_session(self) -> None:
        if not self.session_id:
            self.initialize()

    def list_tools(self) -> List[Dict[str, Any]]:
        with self._lock:
            for _attempt in range(2):
                try:
                    self._ensure_session()
                except _SessionExpired:
                    self.session_id = None
                    continue
                self._next_id += 1
                rid = self._next_id
                try:
                    _, raw, ctype = self._post({"jsonrpc": "2.0", "id": rid, "method": "tools/list", "params": {}})
                except _SessionExpired:
                    self.session_id = None
                    continue
                for msg in parse_mcp_messages(raw, ctype):
                    if msg.get("id") != rid:
                        continue
                    if "error" in msg:
                        raise GodotMcpError("MCP_TOOL_ERROR", f"tools/list 失败：{msg['error']}", {"raw_error": msg["error"]})
                    result = msg.get("result") or {}
                    return [t for t in result.get("tools", []) if isinstance(t, dict)]
                raise GodotMcpError("MCP_PROTOCOL_ERROR", "tools/list 响应缺少 JSON-RPC 结果。", {"raw": raw[:500]})
        raise GodotMcpError("MCP_PROTOCOL_ERROR", "tools/list 多次会话过期，无法完成请求。")

    def call_tool(self, name: str, arguments: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        args = dict(arguments or {})
        with self._lock:
            for _attempt in range(2):
                try:
                    self._ensure_session()
                except _SessionExpired:
                    self.session_id = None
                    continue
                self._next_id += 1
                rid = self._next_id
                payload = {"jsonrpc": "2.0", "id": rid, "method": "tools/call", "params": {"name": name, "arguments": args}}
                try:
                    _, raw, ctype = self._post(payload)
                except _SessionExpired:
                    self.session_id = None
                    continue
                messages = parse_mcp_messages(raw, ctype)
                for msg in messages:
                    if msg.get("id") != rid:
                        continue
                    if "error" in msg:
                        err = msg["error"]
                        message = err.get("message") if isinstance(err, dict) else str(err)
                        raise GodotMcpError(
                            "MCP_TOOL_ERROR",
                            f"Godot AI MCP 工具 {name} 调用失败：{message}",
                            {"tool": name, "rpc_error": err},
                        )
                    result = msg.get("result") or {}
                    texts: List[str] = []
                    image_count = 0
                    for item in result.get("content") or []:
                        if not isinstance(item, dict):
                            continue
                        if item.get("type") == "text":
                            texts.append(str(item.get("text") or ""))
                        elif item.get("type") == "image":
                            image_count += 1
                    joined = "\n".join(t for t in texts if t.strip()).strip()
                    structured = result.get("structuredContent")
                    parsed_data: Any = structured
                    if parsed_data is None and joined:
                        try:
                            parsed_data = json.loads(joined)
                        except Exception:
                            parsed_data = None
                    is_error = bool(result.get("isError"))
                    out = {
                        "ok": not is_error,
                        "tool": name,
                        "text": joined,
                        "data": parsed_data,
                        "is_error": is_error,
                        "images": image_count,
                        "server_info": dict(self.server_info),
                        "endpoint": self.endpoint.url,
                    }
                    if is_error:
                        upper = joined.upper()
                        if any(tok in upper for tok in ("PLUGIN_DISCONNECTED", "NO_ACTIVE_SESSION", "NO ACTIVE GODOT SESSION", "NO SESSIONS")):
                            raise GodotMcpError(
                                "MCP_EDITOR_NOT_CONNECTED",
                                "Godot AI MCP 已连接但当前没有已连接的 Godot 编辑器会话；请先在 Godot 编辑器中打开项目并启用 Godot AI 插件。",
                                {"tool": name, "result": out},
                            )
                        raise GodotMcpError(
                            "MCP_TOOL_ERROR",
                            joined or f"Godot AI MCP 工具 {name} 返回错误。",
                            {"tool": name, "result": out},
                        )
                    return out
                raise GodotMcpError(
                    "MCP_PROTOCOL_ERROR",
                    f"Godot AI MCP 工具 {name} 响应缺少 JSON-RPC 结果。",
                    {"tool": name, "raw": raw[:500]},
                )
        raise GodotMcpError("MCP_PROTOCOL_ERROR", f"Godot AI MCP 工具 {name} 多次会话过期，无法完成请求。")

    def list_sessions(self) -> List[Dict[str, Any]]:
        result = self.call_tool("session_manage", {"op": "list"})
        data = result.get("data")
        if not isinstance(data, dict):
            try:
                data = json.loads(result.get("text") or "")
            except Exception:
                data = {}
        sessions = data.get("sessions") if isinstance(data, dict) else None
        if isinstance(sessions, list):
            return [s for s in sessions if isinstance(s, dict)]
        return []


def probe_servers(*, timeout: float = 1.5) -> Dict[str, Any]:
    """Probe all local Godot AI MCP endpoints without mutating anything."""
    endpoints = discover_endpoints()
    reachable: List[Dict[str, Any]] = []
    errors: List[Dict[str, str]] = []
    for ep in endpoints:
        client = GodotAiMcpClient(ep, timeout=timeout)
        try:
            client.initialize(timeout=timeout)
            sessions = client.list_sessions()
            reachable.append({"endpoint": ep, "client": client, "sessions": sessions, "server_info": dict(client.server_info)})
        except GodotMcpError as exc:
            errors.append({"endpoint": ep.url, "code": exc.code, "message": exc.message})
        except Exception as exc:  # pragma: no cover - defensive
            errors.append({"endpoint": ep.url, "code": "MCP_PROBE_ERROR", "message": str(exc)})
    chosen: Optional[Dict[str, Any]] = None
    for item in reachable:
        if item["sessions"]:
            chosen = item
            break
    if chosen is None and reachable:
        chosen = reachable[0]
    return {
        "endpoints": endpoints,
        "reachable": reachable,
        "errors": errors,
        "server_running": bool(reachable),
        "editor_connected": bool(chosen and chosen["sessions"]),
        "sessions": list(chosen["sessions"]) if chosen else [],
        "chosen": chosen,
        "installed": bool(endpoints) or bool(reachable),
    }


def make_client_for_best_endpoint(*, timeout: float = 10.0) -> Tuple[GodotAiMcpClient, List[Dict[str, Any]]]:
    """Return an initialized client for the best reachable endpoint, or raise GodotMcpError."""
    endpoints = discover_endpoints()
    if not endpoints:
        raise GodotMcpError(
            "MCP_NOT_INSTALLED",
            "未检测到 Godot AI MCP 插件运行记录（未安装，或未在 Godot 编辑器中启用 Godot AI 插件）。"
            "本插件必须经 Godot AI MCP 控制 Godot，未安装 MCP 时无法操作；且本插件不会代为安装 MCP。",
            {"searched_dirs": [str(d) for d in _capability_dirs()]},
        )
    reachable: List[Tuple[Dict[str, Any], GodotAiMcpClient, List[Dict[str, Any]]]] = []
    errors: List[Dict[str, str]] = []
    for ep in endpoints:
        client = GodotAiMcpClient(ep, timeout=min(float(timeout), 2.0))
        try:
            client.initialize(timeout=min(float(timeout), 2.0))
            sessions = client.list_sessions()
            reachable.append(({"endpoint": ep}, client, sessions))
        except GodotMcpError as exc:
            errors.append({"endpoint": ep.url, "code": exc.code, "message": exc.message})
    if not reachable:
        raise GodotMcpError(
            "MCP_SERVER_UNREACHABLE",
            "检测到 Godot AI MCP 能力文件，但 MCP 服务当前不可达；请在 Godot 编辑器中启用 Godot AI 插件并等待服务启动后重试。",
            {"errors": errors, "endpoints": [ep.url for ep in endpoints]},
        )
    with_session = [item for item in reachable if item[2]]
    if with_session:
        _, client, sessions = with_session[0]
        client.timeout = timeout
        return client, sessions
    _, client, sessions = reachable[0]
    client.timeout = timeout
    return client, sessions


def detect_project_mcp_addon(project_dir: Path) -> Dict[str, Any]:
    """Read-only check whether a Godot project has the Godot AI MCP addon installed & enabled."""
    project_dir = Path(project_dir)
    project_file = project_dir / "project.godot"
    result: Dict[str, Any] = {
        "project_dir": str(project_dir),
        "project_godot_exists": project_file.is_file(),
        "addon_installed": False,
        "addon_enabled": False,
        "addon_name": "",
        "addon_dir": "",
        "plugin_cfg": "",
    }
    try:
        project_text = project_file.read_text(encoding="utf-8", errors="ignore") if project_file.is_file() else ""
    except OSError:
        project_text = ""
    for name in MCP_ADDON_CANDIDATES:
        addon_dir = project_dir / "addons" / name
        cfg = addon_dir / "plugin.cfg"
        if cfg.is_file():
            result["addon_installed"] = True
            result["addon_name"] = name
            result["addon_dir"] = str(addon_dir)
            result["plugin_cfg"] = str(cfg)
            enabled_ref = f"res://addons/{name}/plugin.cfg"
            result["addon_enabled"] = bool(re.search(r"\[editor_plugins\]", project_text)) and (enabled_ref in project_text)
            break
    return result
