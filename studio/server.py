from __future__ import annotations

from se_llm.http_limits import MAX_BRIDGE_BYTES, read_body
import copy
import json
import logging
import mimetypes
import os
import re
import shutil
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
from http.client import HTTPConnection, HTTPSConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Type
from urllib.parse import quote, unquote, urlparse, urlsplit

from deliberation.engine import DeliberationEngine
from deliberation.schemas import DeliberationError, DeltaRfcInput
from deliberation.server import DeliberationRequestHandler
from engine_plugins.contracts import PluginValidationError
from engine_plugins.registry import get_engine_plugin_registry
from execution_plane.server import (
    ExecutionRequestHandler,
    StandaloneExecutionRuntime,
    is_local_operator,
)
from orchestrator.engine import OrchestratorEngine
from orchestrator.server import OrchestratorRequestHandler, discover_fixtures
from se_contracts.model_pool import PoolModeError
from se_contracts.schemas import OrchestratorError

logger = logging.getLogger("studio.server")

_DISCONNECT_ERRORS = (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)
_MAX_REQUEST_BODY_BYTES = 16 * 1024 * 1024
_EXECUTION_PROXY_TIMEOUT_SEC = 120.0
_EXECUTION_LONG_PROXY_TIMEOUT_SEC = 240.0
_L3_LINK_CACHE_TTL_SEC = 15.0
_L3_LINK_CACHE_LOCK = threading.Lock()
_L3_LINK_CACHE: Dict[Tuple[str, str], Tuple[float, Dict[str, Any]]] = {}
_PROJECT_DELETE_BUSY_MESSAGE = "该项目当前有任务正在运行，请先停止或暂停后再删除。"
_EXECUTION_LONG_ACTION_SUFFIXES = (
    "/execution/autorun",
    "/execution/autorun_chain",
    "/execution/submit",
    "/execution/candidate",
    "/execution/deliver",
    "/execution/receive",
    "/execution/activate",
    "/execution/declare_complete",
    "/execution/run_qa_final",
    "/execution/accept_total",
    "/execution/reject_total",
    "/execution/ai-settings/test",
)


def _resolve_execution_proxy_timeout(srv: Any, method: str, raw_path: str) -> float:
    path_only = urlsplit(raw_path).path.rstrip("/")
    is_long = method == "POST" and any(path_only.endswith(sfx) for sfx in _EXECUTION_LONG_ACTION_SUFFIXES)
    attr = "execution_long_proxy_timeout" if is_long else "execution_proxy_timeout"
    default = _EXECUTION_LONG_PROXY_TIMEOUT_SEC if is_long else _EXECUTION_PROXY_TIMEOUT_SEC
    raw_val = getattr(srv, attr, None)
    try:
        val = float(raw_val) if raw_val is not None else default
        return val if val > 0 else default
    except (TypeError, ValueError):
        return default


def _orchestrator_dispatch_prefers_async(o_eng: Any) -> bool:
    """Return True when the orchestrator is live (non-mock) and supports async dispatch.

    ``OrchestratorEngine`` does NOT expose a top-level ``force_mock`` instance attribute
    (only the constructor arg plus ``is_mock_mode()`` / ``qa_registry.force_mock``).
    The old ``getattr(o_eng, "force_mock", True)`` fallback was therefore always True
    and silently forced every live Studio handoff into blocking synchronous dispatch,
    defeating the 202 control-job flow. Resolve the real mode first.
    """
    is_mock_mode = getattr(o_eng, "is_mock_mode", None)
    if callable(is_mock_mode):
        try:
            return not bool(is_mock_mode())
        except Exception as exc:  # pragma: no cover - defensive for malformed configs
            logger.warning("Failed to resolve orchestrator mock mode via is_mock_mode(): %s", exc)
    qa_registry = getattr(o_eng, "qa_registry", None)
    if qa_registry is not None and hasattr(qa_registry, "force_mock"):
        try:
            return not bool(qa_registry.force_mock)
        except Exception as exc:  # pragma: no cover
            logger.warning("Failed to read qa_registry.force_mock: %s", exc)
    # Lightweight test doubles / legacy objects may still provide only force_mock.
    force_mock = getattr(o_eng, "force_mock", None)
    if force_mock is not None:
        return not bool(force_mock)
    return False


def _is_event_stream_content_type(value: Any) -> bool:
    return str(value or "").strip().lower().startswith("text/event-stream")


def _is_event_stream_path(raw_path: Any) -> bool:
    try:
        path_only = urlsplit(str(raw_path or "")).path
    except ValueError:
        return False
    return path_only.rstrip("/").endswith("/events/stream")


def _roster_agent_is_mock(agent: Any) -> bool:
    if not isinstance(agent, dict):
        return False
    return (
        str(agent.get("adapter") or "").strip().lower() == "mock"
        or str(agent.get("provider") or "").strip().lower() == "mock"
    )


def _merge_roster_preserve_live(incoming: Any, existing: Any) -> Any:
    """Merge a freshly expanded roster without overwriting live roles with mock.

    Model-pool expansion can legitimately produce mock placeholders (offline /
    single-model degradation); syncing that over an already-configured live L3
    project would silently downgrade it. Only mock-over-live is guarded here;
    explicit live updates still replace existing live roles.
    """
    if not isinstance(incoming, dict) or not isinstance(existing, dict):
        return copy.deepcopy(incoming)
    merged = copy.deepcopy(incoming)

    def _pick(in_agent: Any, ex_agent: Any) -> Any:
        if (
            isinstance(ex_agent, dict)
            and not _roster_agent_is_mock(ex_agent)
            and _roster_agent_is_mock(in_agent)
        ):
            return copy.deepcopy(ex_agent)
        return copy.deepcopy(in_agent)

    ex_producers = {
        str(a.get("id")): a
        for a in (existing.get("producers") or [])
        if isinstance(a, dict) and a.get("id")
    }
    if isinstance(merged.get("producers"), list):
        merged["producers"] = [
            _pick(a, ex_producers.get(str(a.get("id"))))
            if isinstance(a, dict) else a
            for a in merged["producers"]
        ]
    ex_reviewers = existing.get("reviewers") if isinstance(existing.get("reviewers"), dict) else {}
    if isinstance(merged.get("reviewers"), dict):
        merged["reviewers"] = {
            k: _pick(v, ex_reviewers.get(k))
            for k, v in merged["reviewers"].items()
        }
    for role in ("dispatch", "merge", "total_qa"):
        if role in merged:
            merged[role] = _pick(merged.get(role), existing.get(role))
    # Never flip a live project's mode to mock because incoming roles were mock.
    ex_mode = str(existing.get("pool_mode") or existing.get("mode") or "").strip().lower()
    in_mode = str(merged.get("pool_mode") or merged.get("mode") or "").strip().lower()
    if ex_mode in ("live", "api") and in_mode == "mock":
        merged["mode"] = "api"
        merged["pool_mode"] = "live"
    return merged


STUDIO_STATIC = {
    "/": "index.html",
    "/index.html": "index.html",
    "/theme.css": "theme.css",
    "/styles.css": "styles.css",
    "/app.js": "app.js",
    "/agent_chat.js": "agent_chat.js",
}


class _MountedServerView:
    """Lightweight per-request server facade so existing L1/L2 handlers run unmodified."""

    def __init__(self, parent: "StudioHTTPServer", engine: Any, frontend_dir: Path) -> None:
        self._parent = parent
        self.engine = engine
        self.frontend_dir = frontend_dir.resolve()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._parent, name)


class _RequestBodyError(ValueError):
    """Structured error for malformed or oversized HTTP request bodies."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def _parse_content_length(headers: Any, *, max_bytes: int = _MAX_REQUEST_BODY_BYTES) -> int:
    raw = str(headers.get("Content-Length", "") or "").strip()
    if not raw:
        return 0
    try:
        length = int(raw)
    except (TypeError, ValueError) as exc:
        raise _RequestBodyError(400, "ERR_BAD_CONTENT_LENGTH", "Content-Length 非法。") from exc
    if length < 0:
        raise _RequestBodyError(400, "ERR_BAD_CONTENT_LENGTH", "Content-Length 不能为负数。")
    if length > max_bytes:
        raise _RequestBodyError(
            413,
            "ERR_PAYLOAD_TOO_LARGE",
            f"请求体超过上限（{max_bytes // (1024 * 1024)} MiB）。",
        )
    return length


def _parse_exec_endpoint(execution_url: str) -> Tuple[str, str, int, str]:
    """Parse execution server URL into (scheme, host, port, origin) supporting http/https."""
    raw = str(execution_url or "").strip()
    if not raw:
        raise ValueError("执行层 URL 为空。")
    if "://" not in raw:
        raw = f"http://{raw}"
    parsed = urlsplit(raw)
    scheme = (parsed.scheme or "http").lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"不支持的执行层协议: {scheme}")
    host = parsed.hostname or "127.0.0.1"
    default_port = 443 if scheme == "https" else 80
    port = parsed.port if parsed.port is not None else default_port
    host_fmt = f"[{host}]" if ":" in host and not host.startswith("[") else host
    origin = f"{scheme}://{host_fmt}" if port == default_port else f"{scheme}://{host_fmt}:{port}"
    return scheme, host, port, origin


def _open_exec_connection(execution_url: str, timeout: float = 15.0) -> Tuple[HTTPConnection, str]:
    scheme, host, port, origin = _parse_exec_endpoint(execution_url)
    conn_cls = HTTPSConnection if scheme == "https" else HTTPConnection
    return conn_cls(host, port, timeout=timeout), origin


def _fetch_l3_json(execution_url: str, path: str, timeout: float = 1.5) -> Dict[str, Any]:
    conn, _origin = _open_exec_connection(execution_url, timeout=timeout)
    try:
        conn.request("GET", path, headers={"Accept": "application/json"})
        resp = conn.getresponse()
        raw = read_body(resp, timeout, MAX_BRIDGE_BYTES)
    finally:
        conn.close()
    if resp.status != 200:
        raise RuntimeError(f"HTTP {resp.status}")
    data = json.loads(raw.decode("utf-8"))
    return data if isinstance(data, dict) else {}


def _first_sync_error(last_sync: Optional[Dict[str, Any]]) -> Optional[str]:
    errors = (last_sync or {}).get("errors") or []
    if not errors:
        return None
    first = errors[0]
    if isinstance(first, dict):
        return str(first.get("reason") or first.get("file") or first)
    return str(first)


def _valid_project_id(value: Any) -> bool:
    pid = str(value or "")
    return bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", pid)) and ".." not in pid


def _delete_status_for_error(exc: Any) -> int:
    code = str(getattr(exc, "code", "") or "")
    if code in ("ERR_PROJECT_NOT_FOUND", "ERR_NOT_FOUND", "ERR_TASK_NOT_FOUND", "ERR_JOB_NOT_FOUND"):
        return 404
    if code in ("ERR_EXEC_CONFLICT", "ERR_JOB_CONFLICT", "ERR_AUTORUN_BUSY"):
        return 409
    if code in ("ERR_FORBIDDEN", "ERR_PATH_NOT_ALLOWED", "ERR_AUTH_REQUIRED"):
        return 403
    return 400


def _force_rmtree(path: Path) -> None:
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


def _safe_delete_dir_within(root: Path, target: Path, warnings: List[str]) -> bool:
    root_resolved = Path(root).resolve()
    target_resolved = Path(target).resolve()
    if target_resolved == root_resolved or not target_resolved.is_relative_to(root_resolved):
        warnings.append(f"跳过越界删除路径: {target_resolved.as_posix()}")
        return False
    if not target_resolved.exists():
        return False
    try:
        _force_rmtree(target_resolved)
    except Exception as exc:
        warnings.append(f"清理目录失败 {target_resolved.as_posix()}: {exc}")
    if target_resolved.exists():
        warnings.append(f"目录仍残留，可能被文件占用: {target_resolved.as_posix()}")
    return True


class StudioHTTPServer(ThreadingHTTPServer):
    """
    统一双层可视化工作台服务器：
    - 单端口同时承载第一层（讨论层 /deliberation/）与第二层（编排与执行层 /orchestrator/）；
    - 共享实时 WorkerRegistry，使模型配置中心修改立即生效于第二层编排引擎；
    - 提供 /api/studio/* 跨层联动桥接接口（一键送入编排、CR 一键回流 Delta RFC、跨层状态总览）。
    """

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: Tuple[str, int],
        deliberation_engine: DeliberationEngine,
        orchestrator_engine: OrchestratorEngine,
        *,
        studio_frontend_dir: Path,
        deliberation_frontend_dir: Path,
        orchestrator_frontend_dir: Path,
        execution_url: Optional[str] = None,
        execution_runtime: Optional[StandaloneExecutionRuntime] = None,
    ) -> None:
        self.deliberation_engine = deliberation_engine
        self.orchestrator_engine = orchestrator_engine
        # L2 exposes a composite orchestrator registry with BOTH orchestrator-side model
        # roles (independent QA verifier + DAG architect); production AI roster lives
        # exclusively in L3 execution_plane.
        self.deliberation_engine._orch_registry = self.orchestrator_engine.orchestrator_registry
        self.execution_url = (execution_url or "").strip().rstrip("/") or None
        self.execution_runtime = execution_runtime
        from execution_plane.autorun_jobs import AutorunJobs

        self.autorun_jobs = AutorunJobs()
        # Last successful per-project L3 live summary. A transient L3 timeout or
        # disconnect falls back to this cache (marked stale=True) instead of
        # silently zeroing busy/executing/merged counters in /api/studio/status.
        self._l3_live_summary_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
        self._l3_live_summary_cache_lock = threading.Lock()
        self.studio_frontend_dir = studio_frontend_dir.resolve()
        self.deliberation_frontend_dir = deliberation_frontend_dir.resolve()
        self.orchestrator_frontend_dir = orchestrator_frontend_dir.resolve()
        super().__init__(server_address, StudioRequestHandler)

    def handle_error(self, request: Any, client_address: Any) -> None:
        """客户端中途断开（keep-alive RST / 浏览器关闭）属正常现象，不污染错误日志。"""
        exc = sys.exc_info()[1]
        if isinstance(exc, _DISCONNECT_ERRORS):
            logger.debug("studio client disconnected %s: %s", client_address, exc)
            return
        super().handle_error(request, client_address)


class StudioRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, code: int, data: Any) -> None:
        body = (json.dumps(data, ensure_ascii=False) + "\n").encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except _DISCONNECT_ERRORS as exc:
            # 只捕获客户端断连异常，不改变正常响应行为。
            logger.debug("studio client disconnected while sending json: %s", exc)

    def _send_error_json(
        self,
        code: int,
        err_code: str,
        message: str,
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        try:
            from se_contracts.error_catalog import error_payload_fields

            payload = {"error_code": err_code, "message": message, "details": details or {}}
            payload.update(error_payload_fields(err_code, message, details or {}))
            self._send_json(code, payload)
        except _DISCONNECT_ERRORS as exc:
            logger.debug("studio client disconnected while sending error json: %s", exc)

    def _send_redirect(self, location: str) -> None:
        self.send_response(HTTPStatus.FOUND)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _read_json(self) -> Dict[str, Any]:
        length = _parse_content_length(self.headers, max_bytes=_MAX_REQUEST_BODY_BYTES)
        if length <= 0:
            return {}
        raw = self.rfile.read(length).decode("utf-8")
        if not raw.strip():
            return {}
        try:
            obj = json.loads(raw)
            return obj if isinstance(obj, dict) else {}
        except Exception as exc:
            raise _RequestBodyError(400, "ERR_BAD_JSON", f"JSON 解析失败: {exc}") from exc

    def _drain_small_body(self) -> None:
        """在提前拒绝请求时读完小请求体，避免 Windows 关闭连接时 RST 丢弃 405/403 响应。"""
        try:
            length = int(self.headers.get("Content-Length", "0") or 0)
        except (TypeError, ValueError):
            return
        if 0 < length <= 1024 * 1024:
            try:
                self.rfile.read(length)
            except OSError:
                pass

    def _serve_studio_static(self, path: str) -> bool:
        if path == "/favicon.ico":
            self.send_response(HTTPStatus.NO_CONTENT)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return True
        fname = STUDIO_STATIC.get(path)
        if not fname:
            return False
        fpath = self.server.studio_frontend_dir / fname  # type: ignore[attr-defined]
        if not fpath.exists():
            self._send_error_json(404, "ERR_NOT_FOUND", f"静态资源不存在: {fname}")
            return True
        data = fpath.read_bytes()
        ctype, _ = mimetypes.guess_type(fpath.name)
        if fpath.suffix.lower() in (".js", ".mjs"):
            ctype = "application/javascript"
        elif fpath.suffix.lower() == ".css":
            ctype = "text/css"
        elif fpath.suffix.lower() == ".html":
            ctype = "text/html"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", f"{ctype or 'text/plain'}; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)
        return True

    def _delegate(
        self,
        handler_cls: Type[BaseHTTPRequestHandler],
        method: str,
        prefix: str,
        engine: Any,
        frontend_dir: Path,
    ) -> None:
        parsed = urlparse(self.path)
        raw_sub = parsed.path[len(prefix) :] or "/"
        if not raw_sub.startswith("/"):
            raw_sub = "/" + raw_sub
        if parsed.query:
            raw_sub = f"{raw_sub}?{parsed.query}"

        sub = handler_cls.__new__(handler_cls)
        sub.request = self.request
        sub.client_address = self.client_address
        sub.server = _MountedServerView(self.server, engine, frontend_dir)  # type: ignore[arg-type]
        sub.rfile = self.rfile
        sub.wfile = self.wfile
        sub.headers = self.headers
        sub.command = self.command
        sub.request_version = self.request_version
        sub.requestline = self.requestline
        sub.close_connection = self.close_connection
        sub.path = raw_sub

        getattr(sub, method)()
        self.close_connection = sub.close_connection

    def _build_execution_link(self, o_eng: OrchestratorEngine) -> Dict[str, Any]:
        srv: StudioHTTPServer = self.server  # type: ignore[assignment]
        l2_channel = o_eng._channel_status()
        l2_projects: List[Dict[str, Any]] = []
        for item in o_eng.list_projects():
            pid = item["project_id"]
            pname = item.get("project_name") or pid
            spec_v = str(item.get("spec_version") or "")
            try:
                rt_map = getattr(o_eng, "_runtime_status", None)
                rt_st = rt_map.get(pid, {}) if isinstance(rt_map, dict) else {}
                last_sync = o_eng._last_sync_summary(pid, spec_v) if hasattr(o_eng, "_last_sync_summary") else None
                l2_projects.append({
                    "project_id": pid,
                    "project_name": pname,
                    "spec_version": spec_v,
                    "channel": l2_channel,
                    "confirmed": (l2_channel or {}).get("confirmed", 0),
                    "pending": (l2_channel or {}).get("pending", 0),
                    "last_sync": last_sync,
                    "last_error": rt_st.get("last_error"),
                })
            except Exception as exc:
                l2_projects.append({"project_id": pid, "project_name": pname, "error": str(exc)})
        proxy = srv.execution_url
        l3: Dict[str, Any] = {
            "available": False,
            "proxy_configured": bool(proxy),
            "proxy_url": proxy,
            "projects": [],
            "error": None,
        }
        if proxy:
            try:
                listing = _fetch_l3_json(proxy, "/api/projects")
                pids = [str(p.get("project_id")) for p in listing.get("projects") or [] if p.get("project_id")]
                now = time.monotonic()
                cached_rows: Dict[str, Dict[str, Any]] = {}
                stale_pids: List[str] = []
                with _L3_LINK_CACHE_LOCK:
                    for pid in pids:
                        entry = _L3_LINK_CACHE.get((proxy, pid))
                        if entry and (now - entry[0]) < _L3_LINK_CACHE_TTL_SEC:
                            cached_rows[pid] = entry[1]
                        else:
                            stale_pids.append(pid)

                def _fetch_one_l3_link(pid: str) -> Tuple[str, Dict[str, Any]]:
                    try:
                        snap = _fetch_l3_json(proxy, f"/api/projects/{quote(pid, safe='')}/execution")
                        remote = snap.get("remote") or {}
                        outbox = remote.get("outbox") or {}
                        last_sync = remote.get("last_sync")
                        return pid, {
                            "project_id": snap.get("project_id"),
                            "project_name": snap.get("project_name") or snap.get("project_id"),
                            "spec_version": snap.get("spec_version"),
                            "remote_role": snap.get("remote_role"),
                            "worker_mode": snap.get("worker_mode"),
                            "channel_mode": remote.get("mode"),
                            "channel": remote or None,
                            "confirmed": outbox.get("confirmed", 0),
                            "pending": outbox.get("pending", 0),
                            "last_sync": last_sync,
                            "last_error": _first_sync_error(last_sync),
                        }
                    except Exception as exc:
                        return pid, {"project_id": pid, "error": str(exc)}

                if stale_pids:
                    with ThreadPoolExecutor(max_workers=min(4, len(stale_pids))) as pool:
                        for pid, row in pool.map(_fetch_one_l3_link, stale_pids):
                            cached_rows[pid] = row
                            if "error" not in row:
                                with _L3_LINK_CACHE_LOCK:
                                    _L3_LINK_CACHE[(proxy, pid)] = (now, row)

                for pid in pids:
                    if pid in cached_rows:
                        l3["projects"].append(cached_rows[pid])
                l3["available"] = True
            except Exception as exc:
                l3["error"] = str(exc)
        l2_errors: List[str] = []
        for row in l2_projects:
            if row.get("last_error"):
                err = row["last_error"]
                l2_errors.append(str(err.get("message") if isinstance(err, dict) else err))
            sync_err = _first_sync_error(row.get("last_sync"))
            if sync_err:
                l2_errors.append(sync_err)
        if not l2_channel.get("connected") and l2_channel.get("reason"):
            l2_errors.append(str(l2_channel["reason"]))
        l3_errors: List[str] = []
        if l3.get("error"):
            l3_errors.append(str(l3["error"]))
        for row in l3.get("projects") or []:
            if row.get("last_error"):
                l3_errors.append(str(row["last_error"]))
            if row.get("error"):
                l3_errors.append(str(row["error"]))
        return {
            "proxy": {
                "configured": bool(proxy),
                "url": proxy,
                "note": "共享目录模式下 HTTP 仅代理页面与接口，HTTP 桥模式下由协议端点传输 E1/E8。",
            },
            "event_transport": {
                "l2": {
                    "channel_mode": l2_channel.get("mode"),
                    "connected": bool(l2_channel.get("connected") and (l2_channel.get("mode") != "http" or l3["available"])),
                    "channel": l2_channel,
                    "projects": l2_projects,
                    "last_errors": l2_errors[:5],
                },
                "l3": {
                    **l3,
                    "last_errors": l3_errors[:5],
                },
                "mode": l2_channel.get("mode"),
                "connected": bool(l2_channel.get("connected") and (l2_channel.get("mode") != "http" or l3["available"])),
                "confirmed": l2_channel.get("confirmed", 0),
                "pending": l2_channel.get("pending", 0),
                "last_errors": (l2_errors + l3_errors)[:5],
            },
        }

    def _normalize_l3_live_summary(self, pid: str, ls: Dict[str, Any]) -> Dict[str, Any]:
        integ = ls.get("integration") if isinstance(ls.get("integration"), dict) else {}
        fd = integ.get("final_delivery") if isinstance(integ.get("final_delivery"), dict) else {}
        qa = integ.get("qa_final") if isinstance(integ.get("qa_final"), dict) else {}
        release_tag = integ.get("release_tag") or fd.get("release_tag") or None
        raw_state = integ.get("state")
        if raw_state:
            state = str(raw_state)
        elif release_tag or qa.get("release_eligible") is True:
            state = "RELEASED"
        else:
            state = "COLLECTING"
        pending_raw = ls.get("pending_reviews")
        executing_raw = ls.get("executing")
        pending_count = len(pending_raw) if isinstance(pending_raw, list) else int(pending_raw or 0)
        executing_count = len(executing_raw) if isinstance(executing_raw, list) else int(executing_raw or 0)
        return {
            "project_id": str(ls.get("project_id") or pid),
            "project_name": str(ls.get("project_name") or pid),
            "spec_version": ls.get("spec_version"),
            "present": True,
            "state": state,
            "total_groups": int(ls.get("total_groups") or 0),
            "merged_groups": int(ls.get("merged_groups") or 0),
            "total_tasks": int(ls.get("total_tasks") or 0),
            "approved_tasks": int(ls.get("approved_tasks") or 0),
            "pending_reviews": pending_count,
            "executing_count": executing_count,
            "busy": bool(ls.get("busy")),
            "release_tag": release_tag,
        }

    def _summarize_l3_snapshot(
        self, pid: str, snap: Dict[str, Any], active_autoruns: Sequence[Dict[str, Any]]
    ) -> Dict[str, Any]:
        groups_map = snap.get("groups") or {}
        plan_groups = (snap.get("plan") or {}).get("groups") or []
        total_groups = len(plan_groups) or len(groups_map)
        integ = snap.get("integration") if isinstance(snap.get("integration"), dict) else {}
        integ_counts = integ.get("counts") if isinstance(integ.get("counts"), dict) else {}
        merged_groups = int(integ_counts.get("merged") or 0)
        if merged_groups == 0:
            merged_groups = sum(
                1
                for g in groups_map.values()
                if isinstance(g, dict)
                and str((g.get("delivery") or {}).get("status") or "") in ("MILESTONE_ACTIVE", "MERGED")
            )
        total_tasks = 0
        approved_tasks = 0
        executing_count = 0
        pending_reviews = 0
        for g in groups_map.values():
            if not isinstance(g, dict):
                continue
            deliv = g.get("delivery")
            pr = g.get("pending_review")
            for it in (g.get("items") or {}).values():
                if not isinstance(it, dict):
                    continue
                total_tasks += 1
                st = str(it.get("state") or "")
                if st == "APPROVED":
                    approved_tasks += 1
                elif st == "EXECUTING":
                    executing_count += 1
                elif st == "PENDING_GOD" and not deliv and not pr:
                    pending_reviews += 1
        if executing_count == 0 and active_autoruns:
            executing_count = len(active_autoruns)
        fd = integ.get("final_delivery") if isinstance(integ.get("final_delivery"), dict) else {}
        qa = integ.get("qa_final") if isinstance(integ.get("qa_final"), dict) else {}
        release_tag = integ.get("release_tag") or fd.get("release_tag") or None
        raw_state = integ.get("state")
        if raw_state:
            state = str(raw_state)
        elif release_tag or qa.get("release_eligible") is True:
            state = "RELEASED"
        else:
            state = "COLLECTING"
        return {
            "project_id": str(snap.get("project_id") or pid),
            "project_name": str(snap.get("project_name") or pid),
            "spec_version": snap.get("spec_version"),
            "present": True,
            "state": state,
            "total_groups": total_groups,
            "merged_groups": merged_groups,
            "total_tasks": total_tasks,
            "approved_tasks": approved_tasks,
            "pending_reviews": pending_reviews,
            "executing_count": executing_count,
            "busy": bool(active_autoruns or executing_count > 0),
            "release_tag": release_tag,
        }

    def _collect_l3_live_summaries(self, pids: Sequence[str], *, l3_connected: bool) -> Dict[str, Dict[str, Any]]:
        srv: StudioHTTPServer = self.server  # type: ignore[assignment]
        unique_pids = [str(p) for p in dict.fromkeys(pids) if p]
        cache = getattr(srv, "_l3_live_summary_cache", None)
        cache_lock = getattr(srv, "_l3_live_summary_cache_lock", None)
        if not isinstance(cache, dict):
            cache = {}
            try:
                setattr(srv, "_l3_live_summary_cache", cache)
            except Exception:
                pass
        if cache_lock is None:
            cache_lock = threading.Lock()
            try:
                setattr(srv, "_l3_live_summary_cache_lock", cache_lock)
            except Exception:
                pass

        def _cache_put(pid: str, row: Dict[str, Any]) -> None:
            with cache_lock:
                cache[pid] = (time.time(), dict(row))

        def _cache_stale(pid: str) -> Optional[Dict[str, Any]]:
            with cache_lock:
                entry = cache.get(pid)
                if entry is None:
                    return None
                row = dict(entry[1])
            row["stale"] = True
            return row

        def _cache_drop(pid: str) -> None:
            with cache_lock:
                cache.pop(pid, None)

        def _cache_prune(known_pids: Sequence[str]) -> None:
            known = set(known_pids)
            with cache_lock:
                for key in [k for k in cache if k not in known]:
                    cache.pop(key, None)

        if not unique_pids:
            _cache_prune(())
            return {}
        summaries: Dict[str, Dict[str, Any]] = {}
        if srv.execution_runtime is not None:
            rt = srv.execution_runtime
            for pid in unique_pids:
                try:
                    if hasattr(rt, "get_live_status_snapshot"):
                        snap = rt.get_live_status_snapshot(pid)
                    else:
                        snap = rt.get_snapshot(pid)
                    active_autoruns = rt.active_autoruns_for(pid) if hasattr(rt, "active_autoruns_for") else []
                    row = self._summarize_l3_snapshot(pid, snap, active_autoruns)
                    row["stale"] = False
                    summaries[pid] = row
                    _cache_put(pid, row)
                except Exception as exc:
                    logger.debug("Failed to collect in-process L3 live summary [project=%s]: %s", pid, exc)
                    fallback = _cache_stale(pid)
                    if fallback is not None:
                        summaries[pid] = fallback
            _cache_prune(unique_pids)
            return summaries
        if srv.execution_url and l3_connected:
            exec_url = srv.execution_url

            def _fetch_one(pid: str) -> Tuple[str, Optional[Dict[str, Any]]]:
                try:
                    path = f"/execution/api/projects/{quote(pid, safe='')}/live-status"
                    ls = _fetch_l3_json(exec_url, path, timeout=3.5)
                    row = self._normalize_l3_live_summary(pid, ls)
                    row["stale"] = False
                    _cache_put(pid, row)
                    return pid, row
                except Exception as exc:
                    logger.debug("Failed to collect HTTP L3 live summary [project=%s]: %s", pid, exc)
                    status_match = re.search(r"HTTP\s+(\d{3})", str(exc))
                    if status_match and status_match.group(1) == "404":
                        # Project no longer exists on L3: drop any cached
                        # summary so deleted projects never leave a zombie row.
                        _cache_drop(pid)
                        return pid, None
                    fallback = _cache_stale(pid)
                    if fallback is not None:
                        return pid, fallback
                    return pid, None

            with ThreadPoolExecutor(max_workers=min(4, len(unique_pids))) as pool:
                for pid, row in pool.map(_fetch_one, unique_pids):
                    if row is not None:
                        summaries[pid] = row
            _cache_prune(unique_pids)
        return summaries

    def _build_studio_status(self) -> Dict[str, Any]:
        srv: StudioHTTPServer = self.server  # type: ignore[assignment]
        d_eng = srv.deliberation_engine
        o_eng = srv.orchestrator_engine

        l1_items: List[Dict[str, Any]] = []
        l1_map: Dict[str, Dict[str, Any]] = {}
        for item in d_eng.list_projects():
            pid = item["project_id"]
            sess = d_eng.store.load_session(pid)
            frozen_dir = sess.frozen_handoff_dir if sess else ""
            frozen_sha = sess.frozen_canonical_sha256 if sess else ""
            has_frozen = bool(frozen_dir and Path(frozen_dir).exists())
            enriched = {
                **item,
                "frozen_handoff_dir": frozen_dir,
                "frozen_canonical_sha256": frozen_sha,
                "has_frozen_bundle": has_frozen,
            }
            l1_items.append(enriched)
            l1_map[pid] = enriched

        l2_items: List[Dict[str, Any]] = []
        l2_map: Dict[str, Dict[str, Any]] = {}
        for item in o_eng.list_projects():
            pid = item["project_id"]
            try:
                sess = o_eng.get_session(pid)
                tasks = list(sess.tasks.values())
                waiting_tasks = sum(1 for t in tasks if t.state.value == "WAITING_DECISION")
                proj_gate = 1 if sess.project_state.value in ("AWAITING_TECH_CONFIRM", "AWAITING_RELEASE") else 0
                enriched = {
                    **item,
                    "project_state": sess.project_state.value,
                    "spec_version": sess.spec_version,
                    "parent_version": sess.parent_version,
                    "canonical_sha256": sess.canonical_sha256,
                    "progress_cp": sess.cpm.progress_cp,
                    "progress_all": sess.cpm.progress_all,
                    "pending_gates": waiting_tasks + proj_gate,
                    "change_requests": [cr.model_dump(mode="json") for cr in sess.change_requests],
                }
            except Exception:
                enriched = dict(item)
            l2_items.append(enriched)
            l2_map[pid] = enriched

        l3_projects: List[str] = []
        l3_connected = False
        execution_mock: Optional[bool] = None
        execution_mode: Optional[str] = None
        if srv.execution_runtime is not None:
            l3_connected = True
            l3_projects = srv.execution_runtime.list_projects()
            execution_mode = srv.execution_runtime.effective_mode()
        elif srv.execution_url:
            l3_connected, l3_projects, _force_mock, execution_mode = self._probe_execution_health(srv.execution_url)
        if execution_mode == "mock":
            execution_mock = True
        elif execution_mode == "live":
            execution_mock = False
        elif execution_mode == "mixed":
            execution_mock = None

        l3_summaries = self._collect_l3_live_summaries(l3_projects, l3_connected=l3_connected)
        l3_set = set(l3_projects)

        all_pids = list(dict.fromkeys([*l1_map.keys(), *l2_map.keys(), *l3_projects]))
        links: List[Dict[str, Any]] = []
        for pid in all_pids:
            l1 = l1_map.get(pid)
            l2 = l2_map.get(pid)
            l3_present = pid in l3_set
            l3_info = l3_summaries.get(pid)
            l1_stage = l1["stage"] if l1 else None
            l1_ver = l1["spec_version"] if l1 else None
            l1_frozen_dir = l1["frozen_handoff_dir"] if l1 else ""
            l1_has_frozen = bool(l1 and l1.get("has_frozen_bundle"))
            l2_state = l2.get("project_state") if l2 else None
            l2_ver = l2.get("spec_version") if l2 else None

            l1_has_snap = False
            if l2_ver:
                l1_has_snap = d_eng.store.load_tree_snapshot_session(pid, l2_ver) is not None
            elif l1_ver:
                l1_has_snap = d_eng.store.load_tree_snapshot_session(pid, l1_ver) is not None

            if l1 and l2:
                if l1_stage == "FROZEN" and l1_has_frozen and l1_ver != l2_ver:
                    sync_status = "UPGRADE_AVAILABLE"
                elif l1_stage == "FROZEN" and l1_ver == l2_ver:
                    sync_status = "ALIGNED"
                else:
                    sync_status = "L1_IN_PROGRESS"
            elif l1:
                sync_status = "READY_TO_PUSH" if (l1_stage == "FROZEN" and l1_has_frozen) else "L1_IN_PROGRESS"
            elif l2:
                sync_status = "L2_ONLY"
            else:
                sync_status = "L3_ONLY"

            l3_total_groups = int(l3_info.get("total_groups", 0)) if l3_info else 0
            l3_merged_groups = int(l3_info.get("merged_groups", 0)) if l3_info else 0
            l3_total_tasks = int(l3_info.get("total_tasks", 0)) if l3_info else 0
            l3_approved_tasks = int(l3_info.get("approved_tasks", 0)) if l3_info else 0
            if l3_present and l3_total_groups > 0:
                unified_progress_pct = min(100, round(l3_merged_groups / l3_total_groups * 100))
                unified_progress_label = f"已完成 {l3_merged_groups}/{l3_total_groups} 组 ({unified_progress_pct}%)"
            elif l3_present and l3_total_tasks > 0:
                unified_progress_pct = min(100, round(l3_approved_tasks / l3_total_tasks * 100))
                unified_progress_label = f"已通过 {l3_approved_tasks}/{l3_total_tasks} 任务 ({unified_progress_pct}%)"
            elif l2:
                unified_progress_pct = min(100, round(float(l2.get("progress_cp") or 0.0)))
                unified_progress_label = f"排程 {unified_progress_pct}%"
            else:
                unified_progress_pct = 0
                unified_progress_label = "策划中" if l1_stage != "FROZEN" else "待送入制作"

            project_name = (
                (l1.get("project_name") if l1 else None)
                or (l2.get("project_name") if l2 else None)
                or (l3_info.get("project_name") if l3_info else None)
                or pid
            )

            links.append(
                {
                    "project_id": pid,
                    "project_name": project_name,
                    "l1_stage": l1_stage,
                    "l1_version": l1_ver,
                    "l1_frozen_dir": l1_frozen_dir or None,
                    "l1_has_frozen_bundle": l1_has_frozen,
                    "l1_has_snapshot": l1_has_snap,
                    "l2_state": l2_state,
                    "l2_version": l2_ver,
                    "l2_progress_cp": l2.get("progress_cp", 0.0) if l2 else 0.0,
                    "l2_pending_gates": l2.get("pending_gates", 0) if l2 else 0,
                    "l2_change_requests": l2.get("change_requests", []) if l2 else [],
                    "sync_status": sync_status,
                    "in_l1": bool(l1),
                    "in_l2": bool(l2),
                    "in_l3": bool(l3_present),
                    "l3_present": bool(l3_present),
                    "l3_state": l3_info.get("state") if l3_info else None,
                    "l3_total_groups": l3_total_groups,
                    "l3_merged_groups": l3_merged_groups,
                    "l3_total_tasks": l3_total_tasks,
                    "l3_approved_tasks": l3_approved_tasks,
                    "l3_pending_reviews": int(l3_info.get("pending_reviews", 0)) if l3_info else 0,
                    "l3_executing": int(l3_info.get("executing_count", 0)) if l3_info else 0,
                    "l3_busy": bool(l3_info.get("busy", False)) if l3_info else False,
                    "l3_release_tag": l3_info.get("release_tag") if l3_info else None,
                    "unified_progress_pct": unified_progress_pct,
                    "unified_progress_label": unified_progress_label,
                }
            )

        handoff_root = o_eng._resolve_root(o_eng.config.get("handoff_root", "handoff/"))

        plugin_reg = get_engine_plugin_registry(o_eng.base_dir)
        plugin_list = plugin_reg.list_plugins(enabled_only=True)
        pool_models = [
            m for m in d_eng.model_pool.models
            if m.get("enabled") and m.get("available", True) and m.get("modality", "chat") == "chat"
        ]

        deliberation_mode = "mock" if d_eng.is_mock_mode() else "live"
        orchestrator_mode = "mock" if o_eng.is_mock_mode() else "live"
        layer_modes = [deliberation_mode, orchestrator_mode]
        if execution_mode in ("live", "mock", "mixed"):
            layer_modes.append(execution_mode)
        has_mock = any(mode in ("mock", "mixed") for mode in layer_modes)
        has_live = any(mode in ("live", "mixed") for mode in layer_modes)
        if layer_modes and has_mock and not has_live:
            overall_mode = "mock"
        elif layer_modes and has_live and not has_mock:
            overall_mode = "live"
        elif layer_modes:
            overall_mode = "mixed"
        else:
            overall_mode = "live"
        default_plugin_obj = plugin_reg.get(plugin_reg.default_plugin_id)
        default_plugin_name = (
            getattr(getattr(default_plugin_obj, "manifest", None), "name", None)
            or plugin_reg.default_plugin_id
        )
        return {
            "mode": overall_mode,
            "deliberation_mock": d_eng.is_mock_mode(),
            "orchestrator_mock": o_eng.is_mock_mode(),
            "execution_mock": execution_mock,
            "deliberation_mode": deliberation_mode,
            "orchestrator_mode": orchestrator_mode,
            "execution_mode": execution_mode,
            "deliberation": {"projects": l1_items, "count": len(l1_items)},
            "orchestrator": {
                "projects": l2_items,
                "fixtures": discover_fixtures(o_eng.base_dir, handoff_root=handoff_root),
                "count": len(l2_items),
            },
            "execution": {
                "connected": l3_connected,
                "projects": l3_projects,
                "project_summaries": l3_summaries,
                "count": len(l3_projects),
                "url": srv.execution_url or ("in-process" if srv.execution_runtime is not None else None),
            },
            "unified_project_count": len(links),
            "models_summary": {
                "enabled_count": len(pool_models),
                "has_live_models": bool(pool_models),
                "strategy": d_eng.model_pool.strategy,
            },
            "engine_plugins_summary": {
                "default_plugin_id": plugin_reg.default_plugin_id,
                "default_plugin_name": default_plugin_name,
                "enabled_count": len(plugin_list),
            },
            "links": links,
            "execution_link": self._build_execution_link(o_eng),
        }

    def _probe_execution_projects(self, execution_url: str) -> Tuple[bool, List[str]]:
        ok, projects, _force_mock, _mode = self._probe_execution_health(execution_url)
        return ok, projects

    def _probe_execution_health(
        self, execution_url: str
    ) -> Tuple[bool, List[str], Optional[bool], Optional[str]]:
        conn, _origin = _open_exec_connection(execution_url, timeout=1.5)
        try:
            conn.request("GET", "/api/health")
            resp = conn.getresponse()
            raw = read_body(resp, 1.5, MAX_BRIDGE_BYTES)
            if resp.status != 200:
                return False, [], None, None
            data = json.loads(raw.decode("utf-8"))
            projs = data.get("projects") if isinstance(data, dict) else []
            fm = data.get("force_mock") if isinstance(data, dict) else None
            force_mock = bool(fm) if isinstance(fm, bool) else None
            raw_mode = (
                str(data.get("effective_mode") or data.get("mode") or "").strip().lower()
                if isinstance(data, dict)
                else ""
            )
            if raw_mode in ("live", "mock", "mixed"):
                execution_mode: Optional[str] = raw_mode
            elif raw_mode in ("api", "real"):
                execution_mode = "live"
            else:
                execution_mode = None
            if execution_mode is None and force_mock is not None:
                execution_mode = "mock" if force_mock else "live"
            return (
                True,
                [str(x) for x in projs] if isinstance(projs, list) else [],
                force_mock,
                execution_mode,
            )
        except Exception:
            return False, [], None, None
        finally:
            conn.close()

    def _execution_runtime_force_mock(self) -> Optional[bool]:
        srv: StudioHTTPServer = self.server  # type: ignore[assignment]
        if srv.execution_runtime is not None:
            return bool(srv.execution_runtime.service.force_mock)
        if srv.execution_url:
            _, _, fm, _mode = self._probe_execution_health(srv.execution_url)
            return fm
        return None

    def _load_handoff_in_execution_detailed(
        self, target_dir: Path, *, engine_plugin_id: Optional[str] = None
    ) -> Tuple[bool, str]:
        srv: StudioHTTPServer = self.server  # type: ignore[assignment]
        if srv.execution_runtime is not None:
            try:
                srv.execution_runtime.load_handoff(
                    target_dir,
                    engine_plugin_id=engine_plugin_id,
                    selection_source="studio_handoff",
                )
                return True, ""
            except Exception as exc:
                err_detail = f"{type(exc).__name__}: {exc}"[:400]
                logger.warning(
                    "Failed to load handoff into in-process execution runtime [dir=%s]: %s",
                    target_dir,
                    err_detail,
                )
                return False, err_detail
        if srv.execution_url:
            conn = None
            try:
                conn, origin = _open_exec_connection(srv.execution_url, timeout=15)
                payload = json.dumps(
                    {
                        "handoff_dir": str(target_dir.resolve()),
                        "engine_plugin_id": engine_plugin_id,
                        "engine_selection_source": "studio_handoff",
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
                conn.request(
                    "POST",
                    "/execution/api/projects/load",
                    body=payload,
                    headers={"Content-Type": "application/json", "Origin": origin},
                )
                resp = conn.getresponse()
                raw_body = read_body(resp, 15, MAX_BRIDGE_BYTES)
                if resp.status == 200:
                    return True, ""
                body_snip = raw_body.decode("utf-8", errors="replace").strip()[:300]
                err_detail = f"HTTP {resp.status}: {body_snip}" if body_snip else f"HTTP {resp.status}"
                logger.warning(
                    "Failed to load handoff into execution service [url=%s dir=%s]: %s",
                    srv.execution_url,
                    target_dir,
                    err_detail,
                )
                return False, err_detail
            except Exception as exc:
                err_detail = f"{type(exc).__name__}: {exc}"[:400]
                logger.warning(
                    "Exception loading handoff into execution service [url=%s dir=%s]: %s",
                    srv.execution_url,
                    target_dir,
                    err_detail,
                )
                return False, err_detail
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
        return False, ""

    def _load_handoff_in_execution(self, target_dir: Path, *, engine_plugin_id: Optional[str] = None) -> bool:
        ok, _err = self._load_handoff_in_execution_detailed(target_dir, engine_plugin_id=engine_plugin_id)
        return ok

    def _sync_default_execution_roster_over_http(
        self,
        execution_url: str,
        roster: Dict[str, Any],
        *,
        actor: str = "system_pool_sync",
        reason: str = "studio_pool_sync",
    ) -> Tuple[bool, str]:
        conn, origin = _open_exec_connection(execution_url, timeout=15)
        payload = json.dumps(
            {"roster": roster, "actor": actor, "reason": reason},
            ensure_ascii=False,
        ).encode("utf-8")
        try:
            conn.request(
                "POST",
                "/execution/api/ai-settings/default",
                body=payload,
                headers={"Content-Type": "application/json", "Origin": origin},
            )
            resp = conn.getresponse()
            raw = read_body(resp, 15, MAX_BRIDGE_BYTES)
            if resp.status == 200:
                return True, ""
            detail = raw.decode("utf-8", errors="replace").strip()[:300]
            return False, f"POST /api/ai-settings/default HTTP {resp.status}: {detail}"
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}"[:400]
        finally:
            conn.close()

    @staticmethod
    def _is_hard_locked_mock(registry: Any) -> bool:
        """判断某层是否为「显式 --mock / test_mode」硬锁（持久化偏好不算硬锁）。"""
        resolver = getattr(registry, "mode_resolution", None)
        if not callable(resolver):
            return False
        try:
            resolution = resolver()
        except Exception:
            return False
        source = str(getattr(resolution, "source", "") or "")
        return source.endswith("hard_constraint") and str(getattr(resolution, "mode", "")) == "mock"

    def _layer_mode_snapshot(self) -> Dict[str, Any]:
        """收集三层当前的真实模式锁，供模型库/模型池同步时统一判定。"""
        srv: StudioHTTPServer = self.server  # type: ignore[assignment]
        d_eng = srv.deliberation_engine
        o_eng = srv.orchestrator_engine
        l3_force_mock = self._execution_runtime_force_mock()
        return {
            "has_live": bool(d_eng.model_pool.has_enabled_live_models()),
            "l1_mock": bool(d_eng.is_mock_mode()),
            "l1_locked": self._is_hard_locked_mock(d_eng.registry),
            "l2_mock": bool(o_eng.is_mock_mode()),
            "l2_locked": self._is_hard_locked_mock(o_eng.qa_registry),
            "l3_force_mock": l3_force_mock,
            # L3 只有进程级 --mock / test_mode 才写 force_mock，因此为 True 即硬锁。
            "l3_locked": l3_force_mock is True,
        }

    @staticmethod
    def _resolve_roster_mode(force_mock: Optional[bool], snapshot: Dict[str, Any]) -> Dict[str, Any]:
        """统一模式判定：显式 --mock / test_mode 硬锁永远不能被 force_mock=false 翻转。

        两层语义必须分开，否则会把不该 mock 的层一起拖成 mock：

        - ``effective_mock``：L1/L2 的真实生效模式。由请求值、是否有 live 模型、L1 模型源
          以及 **L1/L2 自身的硬锁** 决定；L3 的锁不影响 L1/L2 判定。
        - ``roster_mode``：下发给 L3 的 roster 模式。L3 被 --mock 锁住时必须是 mock，
          避免用 api roster 反向污染 mock 执行层。
        """
        has_live = bool(snapshot.get("has_live"))
        l1_mock = bool(snapshot.get("l1_mock"))
        l1_locked = bool(snapshot.get("l1_locked"))
        l2_locked = bool(snapshot.get("l2_locked"))
        l3_locked = bool(snapshot.get("l3_locked", snapshot.get("l3_force_mock") is True))
        requested = None if force_mock is None else bool(force_mock)
        upper_locked = bool(l1_locked or l2_locked)
        if requested is None:
            effective_mock = bool((not has_live) or l1_mock)
        else:
            effective_mock = bool(requested or (not has_live) or l1_mock)
        if requested is False and upper_locked:
            # 请求 live 但 L1/L2 是硬锁：保持 mock，绝不静默翻转。
            effective_mock = True
        roster_mock = bool(effective_mock or l3_locked)
        return {
            "requested": requested,
            "effective_mock": effective_mock,
            "roster_mode": "mock" if roster_mock else "api",
            "l1_mock": l1_mock,
            "l1_locked": l1_locked,
            "l2_locked": l2_locked,
            "l3_locked_mock": l3_locked,
            "layer_override": bool(requested is False and upper_locked),
            "l3_only_lock": bool(l3_locked and not upper_locked and not effective_mock),
        }

    def _handle_probe_model_pool(self, body: Dict[str, Any]) -> Dict[str, Any]:
        srv: StudioHTTPServer = self.server  # type: ignore[assignment]
        d_eng = srv.deliberation_engine
        only_unprobed = bool(body.get("only_unprobed", False))
        has_include_failed = "include_failed" in body
        if only_unprobed or has_include_failed:
            req_ids = body.get("model_ids") if isinstance(body.get("model_ids"), list) else None
            try:
                api_timeout = max(5, min(60, int(body.get("api_timeout_sec") or 18)))
            except (TypeError, ValueError):
                api_timeout = 18
            try:
                cli_timeout = max(10, min(90, int(body.get("cli_timeout_sec") or 35)))
            except (TypeError, ValueError):
                cli_timeout = 35
            snap = d_eng.model_pool.probe_enabled_models(
                only_unprobed=only_unprobed,
                include_failed=bool(body.get("include_failed", True)),
                model_ids=req_ids,
                disable_failed=bool(body.get("disable_failed", False)),
                api_timeout_sec=api_timeout,
                cli_timeout_sec=cli_timeout,
            )
        else:
            snap = d_eng.probe_model_pool(body)

        if bool(body.get("apply_after", False)):
            try:
                d_eng.apply_model_pool({"layers": ["deliberation"]})
            except Exception as exc:
                logger.debug("probe L1 apply skipped: %s", exc)
            snap["sync"] = self._sync_pool_to_l2_and_l3(
                project_id=str(body.get("project_id") or "").strip(),
            )
        return snap

    def _handle_failover_model_pool(self, body: Dict[str, Any]) -> Dict[str, Any]:
        srv: StudioHTTPServer = self.server  # type: ignore[assignment]
        d_eng = srv.deliberation_engine
        project_id = str(body.get("project_id") or "").strip()
        failed_model = str(body.get("failed_model") or "").strip()
        failed_model_id = str(body.get("failed_model_id") or "").strip()
        role_key = str(body.get("role_key") or "").strip()
        error_message = str(body.get("error_message") or "").strip()
        retry_group_id = str(body.get("retry_group_id") or "").strip()
        verify_probe = bool(body.get("verify_probe", True))
        try:
            max_probe_tries = max(1, min(12, int(body.get("max_probe_tries") or 5)))
        except (TypeError, ValueError):
            max_probe_tries = 5
        try:
            api_timeout_sec = max(5, min(60, int(body.get("api_timeout_sec") or 18)))
        except (TypeError, ValueError):
            api_timeout_sec = 18
        try:
            cli_timeout_sec = max(10, min(90, int(body.get("cli_timeout_sec") or 35)))
        except (TypeError, ValueError):
            cli_timeout_sec = 35

        failover_res = d_eng.model_pool.failover_failed_model(
            failed_model=failed_model,
            failed_model_id=failed_model_id,
            role_key=role_key,
            error_message=error_message,
            verify_probe=verify_probe,
            max_probe_tries=max_probe_tries,
            api_timeout_sec=api_timeout_sec,
            cli_timeout_sec=cli_timeout_sec,
        )
        # 同步到 L1 讨论层、L2 编排层与 L3 执行层
        try:
            d_eng.apply_model_pool({"layers": ["deliberation"]})
        except Exception as exc:
            logger.debug("failover L1 apply skipped: %s", exc)
        sync_res = self._sync_pool_to_l2_and_l3(project_id=project_id)

        # Resolve live-operation permission: explicit caller override wins; otherwise
        # only a local same-origin JSON request may drive live AI (mirrors L3 handler).
        raw_allow_live = body.get("allow_live")
        if isinstance(raw_allow_live, bool):
            allow_live = raw_allow_live
        else:
            has_client = bool(getattr(self, "client_address", None))
            has_headers = getattr(self, "headers", None) is not None
            if has_client and has_headers:
                try:
                    allow_live = bool(is_local_operator(self)) and (
                        self.headers.get_content_type() == "application/json"
                    )
                except Exception:
                    allow_live = False
            else:
                # Direct handler-invocation tests without HTTP context.
                allow_live = True

        autorun_res: Optional[Dict[str, Any]] = None
        if retry_group_id and project_id and failover_res.get("switched"):
            ar_body = {
                "group_id": retry_group_id,
                "approve_pending": bool(body.get("approve_pending", False)),
                "max_workers": int(body.get("max_workers") or 2),
                "reset_retries": True,
            }
            project_paused = False
            if srv.execution_runtime is not None:
                try:
                    rt = srv.execution_runtime
                    getter = getattr(rt, "get_snapshot", None)
                    if not callable(getter):
                        getter = getattr(rt, "get_live_status_snapshot", None)
                    if callable(getter):
                        snap = getter(project_id)
                        project_paused = bool(
                            isinstance(snap, dict) and snap.get("paused") is True
                        )
                except Exception as exc:
                    logger.debug("failover paused check skipped: %s", exc)
            elif srv.execution_url:
                try:
                    live = _fetch_l3_json(
                        srv.execution_url,
                        f"/execution/api/projects/{quote(project_id, safe='')}/live-status",
                        timeout=5.0,
                    )
                    project_paused = bool(
                        isinstance(live, dict) and live.get("paused") is True
                    )
                except Exception as exc:
                    logger.debug("failover paused check over HTTP skipped: %s", exc)
            if project_paused:
                autorun_res = {
                    "accepted": False,
                    "reason": "paused",
                    "message": "已切换健康模型，但项目处于暂停态，请先点击「▶ 恢复执行」后继续。",
                }
            elif srv.execution_runtime is not None:
                try:
                    jobs = (
                        getattr(srv.execution_runtime, "autorun_jobs", None)
                        or getattr(srv, "autorun_jobs", None)
                    )
                    if jobs is None:
                        from execution_plane.autorun_jobs import AutorunJobs

                        jobs = AutorunJobs()
                        try:
                            srv.execution_runtime.autorun_jobs = jobs
                        except Exception:
                            pass
                    status_code, ticket = jobs.submit(
                        srv.execution_runtime.autorun_group,
                        project_id,
                        group_id=retry_group_id,
                        approve_pending=ar_body["approve_pending"],
                        allow_live=allow_live,
                        max_workers=ar_body["max_workers"],
                        reset_retries=True,
                        _job_kind="group",
                        _job_group_id=retry_group_id,
                    )
                    autorun_res = dict(ticket or {})
                    autorun_res["accepted"] = status_code == 202
                    autorun_res["status_code"] = status_code
                    if status_code == 202:
                        autorun_res.setdefault("status", "queued")
                        try:
                            srv.execution_runtime.invalidate_snapshot_cache(project_id)
                        except Exception:
                            pass
                    else:
                        autorun_res.setdefault(
                            "error",
                            autorun_res.get("error_code") or f"HTTP {status_code}",
                        )
                        autorun_res.setdefault("status", "rejected")
                except Exception as exc:
                    autorun_res = {
                        "accepted": False,
                        "status": "rejected",
                        "error": str(exc),
                        "error_code": getattr(exc, "code", None) or "ERR_AUTORUN_INTERNAL",
                    }
            elif srv.execution_url:
                conn, origin = _open_exec_connection(srv.execution_url, timeout=15)
                try:
                    ar_body["allow_live"] = allow_live
                    conn.request(
                        "POST",
                        f"/execution/api/projects/{quote(project_id, safe='')}/execution/autorun",
                        body=json.dumps(ar_body, ensure_ascii=False).encode("utf-8"),
                        headers={"Content-Type": "application/json", "Origin": origin},
                    )
                    resp = conn.getresponse()
                    raw = read_body(resp, 15, MAX_BRIDGE_BYTES)
                    parsed: Any = {}
                    if raw:
                        try:
                            parsed = json.loads(raw.decode("utf-8"))
                        except ValueError:
                            parsed = {"raw": raw.decode("utf-8", errors="replace")[:500]}
                    autorun_res = dict(parsed) if isinstance(parsed, dict) else {"data": parsed}
                    accepted_http = resp.status in (200, 202) and not autorun_res.get("error_code")
                    autorun_res["accepted"] = accepted_http
                    autorun_res["status_code"] = resp.status
                    if accepted_http:
                        autorun_res.setdefault("status", "queued")
                    else:
                        autorun_res.setdefault(
                            "error",
                            autorun_res.get("error_code")
                            or autorun_res.get("message")
                            or f"HTTP {resp.status}",
                        )
                        autorun_res.setdefault("status", "rejected")
                except Exception as exc:
                    autorun_res = {
                        "accepted": False,
                        "status": "rejected",
                        "error": str(exc),
                    }
                finally:
                    conn.close()
        return {
            "ok": bool(failover_res.get("switched")),
            "failover": failover_res,
            "sync": sync_res,
            "autorun": autorun_res,
        }

    def _sync_pool_to_l2_and_l3(self, *, project_id: str = "", force_mock: Optional[bool] = None) -> Dict[str, Any]:
        srv: StudioHTTPServer = self.server  # type: ignore[assignment]
        d_eng = srv.deliberation_engine
        o_eng = srv.orchestrator_engine

        resolved = self._resolve_roster_mode(force_mock, self._layer_mode_snapshot())
        effective_mock = bool(resolved["effective_mock"])
        exec_mode = str(resolved["roster_mode"])
        explicit_request = resolved.get("requested")
        preserve_live_roles = not bool(resolved.get("l3_locked_mock"))
        errors: List[Dict[str, Any]] = []
        failed_layers: set[str] = set()

        orch_agents = d_eng.model_pool.expand_orchestrator_workers()
        # Fan out to both orchestrator model slots (QA verifier + DAG architect).
        # Only an explicit caller request may persist the pool mode preference;
        # derived effective_mock must not be written into _qa/_architect/_runtime JSON.
        orch_payload: Dict[str, Any] = {"agents": orch_agents}
        if explicit_request is not None:
            orch_payload["force_mock"] = bool(explicit_request)
        elif any(_roster_agent_is_mock(a) for a in orch_agents):
            orch_payload["force_mock"] = True
            orch_payload["persist_mode"] = False
        try:
            o_eng.orchestrator_registry.apply_settings(orch_payload)
        except Exception as exc:
            logger.warning("Failed to sync orchestrator models: %s", exc)
            errors.append({
                "layer": "orchestrator",
                "project": "",
                "reason": f"{type(exc).__name__}: {exc}"[:400],
            })
            failed_layers.add("orchestrator")

        updated_l3: List[str] = []
        default_roster: Optional[Dict[str, Any]] = None
        forbid_mock_fallback = exec_mode != "mock"
        try:
            default_roster = d_eng.model_pool.expand_execution_roster(
                mode=exec_mode,
                forbid_mock_fallback=forbid_mock_fallback,
            )
        except Exception as exc:
            logger.warning("Failed to expand L3 roster: %s", exc)
            errors.append({
                "layer": "execution",
                "project": "",
                "reason": f"{type(exc).__name__}: {exc}"[:400],
            })
            failed_layers.add("execution")

        if default_roster is not None:
            if srv.execution_runtime is not None:
                try:
                    res = srv.execution_runtime.set_default_roster(
                        default_roster,
                        actor="system_pool_sync",
                        reason="studio_pool_sync",
                    )
                    updated_l3 = list(res.get("updated_projects") or [])
                except Exception as exc:
                    logger.warning("Failed to set default L3 roster: %s", exc)
                    errors.append({
                        "layer": "execution",
                        "project": "",
                        "reason": f"{type(exc).__name__}: {exc}"[:400],
                    })
                    failed_layers.add("execution")
            elif srv.execution_url:
                ok, err = self._sync_default_execution_roster_over_http(
                    srv.execution_url,
                    default_roster,
                    actor="system_pool_sync",
                    reason="studio_pool_sync",
                )
                if not ok:
                    errors.append({
                        "layer": "execution",
                        "project": "",
                        "reason": err[:400],
                    })
                    failed_layers.add("execution")
                l3_pids = self._list_execution_projects_over_http(srv.execution_url)
                o_pids = [p["project_id"] for p in o_eng.list_projects()]
                target_pids = [project_id] if project_id else sorted(set(l3_pids) | set(o_pids))
                for pid in target_pids:
                    ok, err = self._sync_execution_ai_over_http(
                        srv.execution_url,
                        pid,
                        lambda r, _m=exec_mode, _f=forbid_mock_fallback: d_eng.model_pool.expand_execution_roster(
                            r, mode=_m, forbid_mock_fallback=_f
                        ),
                        actor="system_pool_sync",
                        reason="studio_pool_sync",
                        preserve_live=preserve_live_roles,
                    )
                    if ok:
                        updated_l3.append(pid)
                    else:
                        errors.append({
                            "layer": "execution",
                            "project": pid,
                            "reason": err[:400],
                        })
                        failed_layers.add("execution")
        result = {
            "ok": not errors,
            "errors": errors,
            "failed_layers": sorted(failed_layers),
            "orchestrator": len(orch_agents),
            "execution_mode": exec_mode,
            "execution_effective_mode": "mock" if exec_mode == "mock" else "live",
            "execution_projects": updated_l3,
        }
        if resolved["l3_locked_mock"] and not effective_mock:
            result["mode_mismatch"] = (
                "L1/L2 已切换为真实 API 模式，但 L3 执行层仍以 --mock (force_mock=true) 运行；"
                "请去掉 --mock 重启 L3 后再同步，避免 mock 空壳混入生产链路。"
            )
        return result

    def _handle_handoff_to_orchestrator(self, body: Dict[str, Any]) -> Dict[str, Any]:
        srv: StudioHTTPServer = self.server  # type: ignore[assignment]
        d_eng = srv.deliberation_engine
        o_eng = srv.orchestrator_engine

        project_id = str(body.get("project_id", "")).strip()
        raw_dir = str(body.get("handoff_dir", "")).strip()
        force_new = bool(body.get("force_new_project", False))
        auto_start = bool(body.get("auto_start", False))
        req_engine_plugin = str(body.get("engine_plugin_id") or "").strip() or None

        target_dir: Optional[Path] = None
        if raw_dir:
            cand = Path(raw_dir)
            target_dir = cand if cand.is_absolute() else (o_eng.base_dir / cand)
        elif project_id:
            d_sess = d_eng.get_session(project_id)
            if not d_sess.frozen_handoff_dir:
                raise DeliberationError(
                    "ERR_NOT_FROZEN",
                    f"项目 {project_id} 尚未完成 Step 5 定稿冻结，请先点击「确认定稿并导出」。",
                )
            target_dir = Path(d_sess.frozen_handoff_dir)
            if not req_engine_plugin and d_sess.boundary and d_sess.boundary.preferred_engine_plugin:
                req_engine_plugin = d_sess.boundary.preferred_engine_plugin
        else:
            raise OrchestratorError("ERR_SCHEMA_INVALID", "缺少 project_id 或 handoff_dir 参数。")

        if not req_engine_plugin and project_id:
            try:
                d_sess_hint = d_eng.store.load_session(project_id)
                if d_sess_hint and d_sess_hint.boundary and d_sess_hint.boundary.preferred_engine_plugin:
                    req_engine_plugin = d_sess_hint.boundary.preferred_engine_plugin
            except Exception as exc:
                logger.warning("Failed to read preferred_engine_plugin hint [project=%s]: %s", project_id, exc)

        if not target_dir.exists():
            raise OrchestratorError("ERR_HANDOFF_NOT_FOUND", f"交接包目录不存在: {target_dir.as_posix()}")
        target_dir = target_dir.resolve()
        allowed_roots = [
            (o_eng.base_dir / "handoff").resolve(),
            (o_eng.base_dir / "fixtures" / "handoff").resolve(),
        ]
        o_cfg = o_eng.config if isinstance(o_eng.config, dict) else {}
        for raw_root in [o_cfg.get("handoff_root"), *((o_cfg.get("server") or {}).get("allowed_handoff_roots") or [])]:
            if not raw_root:
                continue
            root_path = Path(str(raw_root)).expanduser()
            if not root_path.is_absolute():
                root_path = o_eng.base_dir / root_path
            allowed_roots.append(root_path.resolve())
        if project_id:
            try:
                d_sess_allow = d_eng.store.load_session(project_id)
                if d_sess_allow and d_sess_allow.frozen_handoff_dir:
                    allowed_roots.append(Path(d_sess_allow.frozen_handoff_dir).resolve())
            except Exception as exc:
                logger.warning("Failed to resolve frozen_handoff_dir root [project=%s]: %s", project_id, exc)
        if not any(target_dir.is_relative_to(root) for root in allowed_roots):
            raise OrchestratorError("ERR_PATH_NOT_ALLOWED", f"handoff_dir 超出允许根目录范围: {target_dir.as_posix()}")

        # 模式一致性守卫：L1 真实模型已启用时，禁止把 L2/L3 热切成 live 却让 L3 继续以 --mock 产出空壳。
        if d_eng.model_pool.has_enabled_live_models() and not d_eng.is_mock_mode():
            l3_force_mock = self._execution_runtime_force_mock()
            if l3_force_mock is True:
                raise OrchestratorError(
                    "ERR_MODE_MISMATCH",
                    "L1 处于真实模型模式，但 L3 执行层仍以 --mock (force_mock=true) 启动，"
                    "直接交接会产出 mock 空壳并与 L2 真实 QA 错配；请去掉 --mock 重启 L3 服务后重试。",
                    {"deliberation_live": True, "execution_force_mock": True},
                )

        o_sess, load_mode = o_eng.load_project(
            target_dir,
            force_new_project=force_new,
            auxiliary_mode=body.get("auxiliary_mode"),
            engine_plugin_id=req_engine_plugin,
        )

        # 同步加载交接包到第三层执行层（透传 L2 已确定的引擎插件），并把当前模型池热同步到 L2 & L3
        chosen_engine = (
            o_sess.tech_profile.engine_plugin_id
            if o_sess.tech_profile is not None
            else req_engine_plugin
        )
        l3_configured = bool(srv.execution_runtime is not None or srv.execution_url)
        l3_loaded, l3_error = self._load_handoff_in_execution_detailed(
            target_dir, engine_plugin_id=chosen_engine
        )
        if auto_start and l3_configured and not l3_loaded:
            raise OrchestratorError(
                "ERR_L3_HANDOFF_LOAD_FAILED",
                f"交接包加载到执行层失败：{l3_error or '执行层未确认接收'}",
                {"project_id": o_sess.project_id, "l3_error": l3_error},
            )
        model_sync: Dict[str, Any] = {}
        if d_eng.model_pool.has_enabled_live_models() and not d_eng.is_mock_mode():
            model_sync = self._sync_pool_to_l2_and_l3(project_id=o_sess.project_id, force_mock=False)

        auto_started = False
        dispatched_groups: List[str] = []
        dispatch_job_id: Optional[str] = None
        dispatch_status: Optional[str] = None
        scenario_approval_required = False
        manifest_sha256: Optional[str] = None
        dispatch_blockers: List[Any] = []
        scenario_authoring_errors: List[Any] = []
        if auto_start:
            if o_sess.project_state.value == "AWAITING_TECH_CONFIRM":
                g1_body: Dict[str, Any] = {"actor": "human_director", "note": "从策划定稿一键启动编排"}
                if req_engine_plugin:
                    g1_body["engine_plugin_id"] = req_engine_plugin
                o_sess = o_eng.apply_gate_decision(o_sess.project_id, "G1", g1_body)
            if o_sess.project_state.value == "RUNNING":
                async_pref = body.get("async_dispatch")
                job_runner = getattr(o_eng, "job_runner", None)
                use_async = bool(
                    job_runner is not None
                    and (
                        async_pref is True
                        or (async_pref is None and _orchestrator_dispatch_prefers_async(o_eng))
                    )
                )
                if use_async:
                    job = job_runner.submit(o_sess.project_id, "dispatch", {})
                    dispatch_job_id = job.get("job_id")
                    dispatch_status = job.get("status")
                    o_sess = o_eng.get_session(o_sess.project_id)
                    auto_started = True
                else:
                    disp = o_eng.dispatch_ready_groups(o_sess.project_id)
                    dispatched_groups = list(disp.get("dispatched_groups") or [])
                    scenario_approval_required = bool(disp.get("scenario_approval_required"))
                    manifest_sha256 = disp.get("manifest_sha256")
                    dispatch_blockers = list(
                        disp.get("dispatch_blockers") or disp.get("blocked_groups") or []
                    )
                    scenario_authoring_errors = list(disp.get("scenario_authoring_errors") or [])
                    o_sess = o_eng.get_session(o_sess.project_id)
                    auto_started = bool(dispatched_groups) and not scenario_approval_required

        engine_sel = None
        if o_sess.tech_profile is not None:
            engine_sel = {
                "engine_plugin_id": o_sess.tech_profile.engine_plugin_id,
                "selection_source": o_sess.tech_profile.engine_selection_source,
                "selection_reason": o_sess.tech_profile.engine_selection_reason,
            }
        return {
            "load_mode": load_mode,
            "project_id": o_sess.project_id,
            "spec_version": o_sess.spec_version,
            "handoff_dir": target_dir.as_posix(),
            "l3_loaded": l3_loaded,
            "l3_configured": l3_configured,
            "l3_error": l3_error or None,
            "auto_started": auto_started,
            "dispatched_groups": dispatched_groups,
            "dispatch_job_id": dispatch_job_id,
            "dispatch_status": dispatch_status,
            "scenario_approval_required": scenario_approval_required,
            "manifest_sha256": manifest_sha256,
            "dispatch_blockers": dispatch_blockers,
            "scenario_authoring_errors": scenario_authoring_errors,
            "model_sync": model_sync,
            "engine_selection": engine_sel,
            "session": o_sess.model_dump(mode="json"),
        }

    def _handle_cr_to_deliberation(self, body: Dict[str, Any]) -> Dict[str, Any]:
        srv: StudioHTTPServer = self.server  # type: ignore[assignment]
        d_eng = srv.deliberation_engine
        o_eng = srv.orchestrator_engine

        project_id = str(body.get("project_id", "")).strip()
        if not project_id:
            raise OrchestratorError("ERR_SCHEMA_INVALID", "缺少 project_id 参数。")

        trigger_source = str(body.get("trigger_source", "playtest_feedback")).strip() or "playtest_feedback"
        impacted_req_ids = [str(x).strip() for x in body.get("impacted_req_ids", []) if str(x).strip()]
        problem_statement = str(body.get("problem_statement", "")).strip()
        requested_delta = str(body.get("requested_delta", "")).strip()
        delta_tier = str(body.get("delta_tier", "TIER_A_LOCAL_TUNING")).strip() or "TIER_A_LOCAL_TUNING"
        auto_submit = bool(body.get("auto_submit", False))
        v2_optional_keys = (
            "escalation_context",
            "proven_capabilities",
            "unachievable_or_conflicting",
            "capability_boundary",
            "l2_adjustment_history",
            "recommended_l1_options",
        )
        is_v2 = (
            str(body.get("schema_version") or "").strip() == "change_request/v2"
            or trigger_source in ("l1_contradiction_ccr", "verification_escalation")
            or any(body.get(k) is not None for k in v2_optional_keys)
        )

        if is_v2:
            v2_payload: Dict[str, Any] = {
                "trigger_source": trigger_source,
                "impacted_req_ids": impacted_req_ids,
                "problem_statement": problem_statement,
                "requested_delta": requested_delta,
            }
            for k in v2_optional_keys:
                if body.get(k) is not None:
                    v2_payload[k] = body.get(k)
            cr_dict = o_eng.export_change_request_v2(project_id, v2_payload)["change_request"]
            if body.get("proven_capabilities") is not None and isinstance(body.get("proven_capabilities"), list):
                cr_dict = {**cr_dict, "proven_capabilities": list(body["proven_capabilities"])}
            base_spec_version = str(cr_dict.get("base_spec_version") or "")
            prefill_rfc: Dict[str, Any] = {
                "schema_version": "change_request/v2",
                "request_id": cr_dict["request_id"],
                "project_id": project_id,
                "base_spec_version": base_spec_version,
                "trigger_source": cr_dict["trigger_source"],
                "delta_tier": delta_tier,
                "impacted_req_ids": list(cr_dict.get("impacted_req_ids") or []),
                "problem_statement": cr_dict.get("problem_statement") or "",
                "requested_delta": cr_dict.get("requested_delta") or "",
                "escalation_context": cr_dict.get("escalation_context"),
                "proven_capabilities": list(cr_dict.get("proven_capabilities") or []),
                "unachievable_or_conflicting": list(cr_dict.get("unachievable_or_conflicting") or []),
                "capability_boundary": cr_dict.get("capability_boundary"),
                "l2_adjustment_history": list(cr_dict.get("l2_adjustment_history") or []),
                "recommended_l1_options": list(cr_dict.get("recommended_l1_options") or []),
            }
        else:
            cr = o_eng.create_change_request(
                project_id,
                trigger_source=trigger_source,
                impacted_req_ids=impacted_req_ids,
                problem_statement=problem_statement,
                requested_delta=requested_delta,
            )
            cr_dict = cr.model_dump(mode="json")
            base_spec_version = cr.base_spec_version
            prefill_rfc = {
                "request_id": cr.request_id,
                "project_id": project_id,
                "base_spec_version": base_spec_version,
                "trigger_source": cr.trigger_source,
                "delta_tier": delta_tier,
                "impacted_req_ids": list(cr.impacted_req_ids),
                "problem_statement": cr.problem_statement,
                "requested_delta": cr.requested_delta,
            }

        has_snapshot = d_eng.store.load_tree_snapshot_session(project_id, base_spec_version) is not None

        submitted = False
        d_sess_payload: Optional[Dict[str, Any]] = None
        if auto_submit and has_snapshot:
            rfc = DeltaRfcInput.model_validate(prefill_rfc)
            d_sess = d_eng.submit_delta_rfc(rfc)
            submitted = True
            d_sess_payload = d_sess.model_dump(mode="json")

        return {
            "change_request": cr_dict,
            "has_deliberation_snapshot": has_snapshot,
            "submitted": submitted,
            "deliberation_session": d_sess_payload,
            "prefill_rfc": prefill_rfc,
        }

    def _proxy_to_execution(self, method: str) -> None:
        srv: StudioHTTPServer = self.server  # type: ignore[assignment]
        if srv.execution_url:
            headers = {
                name: self.headers[name]
                for name in ("Accept", "Content-Type", "Origin", "Last-Event-ID", "Range", "If-Range")
                if name in self.headers
            }
            body = None
            if method == "POST":
                length = _parse_content_length(self.headers, max_bytes=_MAX_REQUEST_BODY_BYTES)
                body = self.rfile.read(length) if length > 0 else b""
            timeout_sec = _resolve_execution_proxy_timeout(srv, method, self.path)
            conn, _origin = _open_exec_connection(srv.execution_url, timeout=timeout_sec)
            response_started = False
            try:
                conn.request(method, self.path, body=body, headers=headers)
                resp = conn.getresponse()
                content_type = resp.getheader("Content-Type") or ""
                content_length = resp.getheader("Content-Length")
                is_event_stream = _is_event_stream_content_type(content_type) or (
                    resp.status == HTTPStatus.OK and _is_event_stream_path(self.path)
                )
                # SSE / close-delimited responses have no Content-Length; the proxy must
                # close the downstream connection after forwarding so EventSource observes
                # EOF and reconnects (L3 caps each SSE stream at ~180s), while ordinary
                # JSON responses keep Content-Length + keep-alive unchanged.
                close_delimited = not str(content_length or "").strip()
                if is_event_stream or close_delimited:
                    self.close_connection = True
                response_started = True
                self.send_response(resp.status)
                for name in ("Content-Type", "Content-Length", "Content-Range", "Cache-Control", "Location", "Content-Security-Policy", "Accept-Ranges", "Content-Disposition", "X-Content-Type-Options"):
                    val = resp.getheader(name)
                    if val:
                        self.send_header(name, val)
                if is_event_stream or close_delimited:
                    self.send_header("Connection", "close")
                self.end_headers()
                if is_event_stream:
                    import queue as _queue

                    chunk_q: "_queue.Queue[Tuple[str, Any]]" = _queue.Queue()

                    def _forward_reader() -> None:
                        try:
                            while True:
                                data = resp.read1(65536)
                                if not data:
                                    break
                                chunk_q.put(("data", data))
                        except BaseException as exc:  # noqa: BLE001 - forwarded to main thread
                            chunk_q.put(("error", exc))
                        finally:
                            chunk_q.put(("eof", None))

                    threading.Thread(
                        target=_forward_reader,
                        daemon=True,
                        name="studio-sse-proxy",
                    ).start()
                    while True:
                        try:
                            kind, payload = chunk_q.get(timeout=15.0)
                        except _queue.Empty:
                            # Keep long-lived SSE connections alive through proxies
                            # that idle-timeout silent streams.
                            try:
                                self.wfile.write(b": keepalive\n\n")
                                self.wfile.flush()
                            except _DISCONNECT_ERRORS:
                                self.close_connection = True
                                break
                            continue
                        if kind == "eof":
                            break
                        if kind == "error":
                            raise payload
                        self.wfile.write(payload)
                        self.wfile.flush()
                else:
                    while chunk := resp.read1(65536):
                        self.wfile.write(chunk)
                        self.wfile.flush()
            except _DISCONNECT_ERRORS as exc:
                logger.debug("studio proxy client disconnected: %s", exc)
                self.close_connection = True
            except (TimeoutError, socket.timeout):
                if response_started:
                    self.close_connection = True
                    logger.debug("studio proxy upstream timed out after response started: %s", srv.execution_url)
                else:
                    try:
                        self._send_error_json(
                            504,
                            "ERR_EXEC_TIMEOUT",
                            f"独立第三层执行服务响应超时（>{int(timeout_sec)}s），任务可能仍在后台继续执行，请稍后刷新查看进度: {srv.execution_url}",
                        )
                    except _DISCONNECT_ERRORS as exc:
                        logger.debug("studio proxy client disconnected: %s", exc)
            except (HTTPException, OSError):
                if response_started:
                    self.close_connection = True
                    logger.debug("studio proxy upstream error after response started: %s", srv.execution_url)
                else:
                    try:
                        self._send_error_json(502, "ERR_EXEC_UNAVAILABLE", f"独立第三层执行服务不可达: {srv.execution_url}")
                    except _DISCONNECT_ERRORS as exc:
                        logger.debug("studio proxy client disconnected: %s", exc)
            finally:
                conn.close()
            return
        if srv.execution_runtime is not None:
            sub = ExecutionRequestHandler.__new__(ExecutionRequestHandler)
            sub.request = self.request
            sub.client_address = self.client_address
            sub.server = _MountedServerView(srv, srv.execution_runtime, srv.orchestrator_frontend_dir)  # type: ignore[arg-type]
            sub.server.runtime = srv.execution_runtime  # type: ignore[attr-defined]
            sub.rfile = self.rfile
            sub.wfile = self.wfile
            sub.headers = self.headers
            sub.command = self.command
            sub.request_version = self.request_version
            sub.requestline = self.requestline
            sub.close_connection = self.close_connection
            sub.path = self.path
            try:
                getattr(sub, f"do_{method}")()
            finally:
                # Mounted L3 handlers (e.g. SSE stream) set close_connection on the
                # sub-handler after writing "Connection: close". Propagate it back so
                # the outer Studio keep-alive handler actually closes the socket and
                # the browser EventSource receives EOF; plain JSON stays keep-alive.
                self.close_connection = bool(getattr(sub, "close_connection", self.close_connection))
            return
        self._send_error_json(
            503,
            "ERR_EXEC_UNAVAILABLE",
            "第三层执行层已独立部署，请先启动 execution_app.py 并在启动 Studio 时传入 --execution-url。",
        )

    def _sync_execution_ai_over_http(
        self,
        execution_url: str,
        project_id: str,
        expand_fn: Any,
        *,
        actor: str = "system_pool_sync",
        reason: str = "studio_pool_sync",
        preserve_live: bool = True,
    ) -> Tuple[bool, str]:
        route = f"/execution/api/projects/{quote(project_id, safe='')}/execution/ai-settings"
        conn, origin = _open_exec_connection(execution_url, timeout=15)
        try:
            conn.request("GET", route, headers={"Origin": origin})
            resp = conn.getresponse()
            raw = read_body(resp, 15, MAX_BRIDGE_BYTES)
            if resp.status != 200:
                detail = raw.decode("utf-8", errors="replace").strip()[:300]
                return False, f"GET {route} HTTP {resp.status}: {detail}"
            try:
                cur = json.loads(raw.decode("utf-8"))
            except ValueError as exc:
                return False, f"GET {route} invalid JSON: {exc}"
            try:
                new_roster = expand_fn(cur.get("roster"))
            except Exception as exc:
                return False, f"expand roster failed: {type(exc).__name__}: {exc}"[:400]
            if preserve_live:
                new_roster = _merge_roster_preserve_live(new_roster, cur.get("roster"))
            payload = json.dumps(
                {
                    "revision": cur["revision"],
                    "roster": new_roster,
                    "actor": actor,
                    "reason": reason,
                },
                ensure_ascii=False,
            ).encode("utf-8")
            conn.request(
                "POST",
                route,
                body=payload,
                headers={"Content-Type": "application/json", "Origin": origin},
            )
            post_resp = conn.getresponse()
            post_raw = read_body(post_resp, 15, MAX_BRIDGE_BYTES)
            if post_resp.status == 200:
                return True, ""
            detail = post_raw.decode("utf-8", errors="replace").strip()[:300]
            return False, f"POST {route} HTTP {post_resp.status}: {detail}"
        except (HTTPException, OSError, ValueError, KeyError) as exc:
            return False, f"{type(exc).__name__}: {exc}"[:400]
        finally:
            conn.close()

    def _handle_apply_model_library(self, body: Dict[str, Any]) -> Dict[str, Any]:
        srv: StudioHTTPServer = self.server  # type: ignore[assignment]
        d_eng = srv.deliberation_engine
        o_eng = srv.orchestrator_engine

        if (
            body.get("preset_id")
            or body.get("slots")
            or body.get("active_preset")
            or "visual_craft" in body
            or body.get("clear_visual_craft")
        ):
            d_eng.update_model_library(
                {
                    k: v
                    for k, v in body.items()
                    if k in ("preset_id", "active_preset", "slots", "visual_craft", "clear_visual_craft")
                }
            )

        raw_layers = body.get("layers")
        layers = [str(x) for x in raw_layers] if isinstance(raw_layers, list) and raw_layers else [
            "deliberation",
            "orchestrator",
            "execution",
        ]
        force_mock = body.get("force_mock")
        applied = d_eng.apply_model_library(layers=layers, force_mock=force_mock)

        if "execution" in layers:
            # 与 _sync_pool_to_l2_and_l3 共用同一套判定：显式 --mock / test_mode 是硬锁，
            # 请求里的 force_mock=false 不得把 mock 层翻转成 live，也不得下发 api roster。
            resolved = self._resolve_roster_mode(force_mock, self._layer_mode_snapshot())
            effective_mock = bool(resolved["effective_mock"])
            exec_mode = str(resolved["roster_mode"])
            req_pid = str(body.get("project_id") or "").strip()
            target_pids = [req_pid] if req_pid else [p["project_id"] for p in o_eng.list_projects()]
            updated_projects: List[str] = []
            execution_errors: List[Dict[str, Any]] = []
            forbid_mock_fallback = exec_mode != "mock"
            preserve_live_roles = not bool(resolved.get("l3_locked_mock"))
            for pid in target_pids:
                err_msg = ""
                if srv.execution_runtime is not None:
                    try:
                        cur = srv.execution_runtime.ai_settings(pid)
                        new_roster = d_eng.model_library.expand_execution_roster(
                            cur.get("roster"),
                            mode=exec_mode,
                            forbid_mock_fallback=forbid_mock_fallback,
                        )
                        if preserve_live_roles:
                            new_roster = _merge_roster_preserve_live(new_roster, cur.get("roster"))
                        srv.execution_runtime.ai_settings(
                            pid,
                            {
                                "revision": cur["revision"],
                                "roster": new_roster,
                                "actor": "system_pool_sync",
                                "reason": "apply_model_library",
                            },
                        )
                        updated_projects.append(pid)
                        continue
                    except Exception as exc:
                        logger.warning("Failed to expand L3 roster [project=%s]: %s", pid, exc)
                        err_msg = f"{type(exc).__name__}: {exc}"[:400]
                if srv.execution_url:
                    ok, http_err = self._sync_execution_ai_over_http(
                        srv.execution_url,
                        pid,
                        lambda r, _m=exec_mode, _f=forbid_mock_fallback: d_eng.model_library.expand_execution_roster(
                            r, mode=_m, forbid_mock_fallback=_f
                        ),
                        actor="system_pool_sync",
                        reason="apply_model_library",
                        preserve_live=preserve_live_roles,
                    )
                    if ok:
                        updated_projects.append(pid)
                        continue
                    err_msg = f"{err_msg}; http: {http_err}" if err_msg else http_err
                if err_msg:
                    execution_errors.append({
                        "layer": "execution",
                        "project": pid,
                        "reason": err_msg[:600],
                    })
            applied["execution_projects"] = updated_projects
            applied["execution_errors"] = execution_errors
            if execution_errors:
                applied["execution_ok"] = False
            applied["execution_mode"] = exec_mode
            applied["execution_effective_mode"] = "mock" if exec_mode == "mock" else "live"
            applied["mode_locked"] = bool(resolved["layer_override"] or resolved["l3_locked_mock"])
            applied["mode_locks"] = {
                "l1_mock": bool(resolved["l1_mock"]),
                "l1_hard_locked": bool(resolved["l1_locked"]),
                "l2_hard_locked": bool(resolved["l2_locked"]),
                "l3_force_mock": bool(resolved["l3_locked_mock"]),
                "requested_force_mock": resolved["requested"],
            }
            if resolved["layer_override"]:
                applied["mode_notice"] = {
                    "error_code": "ERR_MODEL_POOL_MODE_CONFLICT",
                    "message": (
                        "请求要求 live，但 L1/L2 以 --mock / test_mode 硬锁启动，已保持 mock；"
                        "请去掉 --mock 重启后再切换真实模式。"
                    ),
                    "details": {
                        "requested": "live",
                        "applied": "mock",
                        "l1_hard_locked": resolved["l1_locked"],
                        "l2_hard_locked": resolved["l2_locked"],
                    },
                }
            if resolved["l3_only_lock"]:
                applied["mode_mismatch"] = (
                    "L1/L2 已应用真实模型，但 L3 执行层仍以 --mock 运行，模型库不会真正生效。"
                )

        return {"library": d_eng.get_model_library(), "applied": applied}

    def _handle_update_visual_craft(self, body: Dict[str, Any]) -> Dict[str, Any]:
        """Save or clear the optional advanced ``visual_craft`` override (secret-free echo)."""
        from model_library import validate_visual_craft_override

        srv: StudioHTTPServer = self.server  # type: ignore[assignment]
        d_eng = srv.deliberation_engine
        payload = body if isinstance(body, dict) else {}
        clear_req = bool(payload.get("clear_visual_craft"))
        vc_input = payload.get("visual_craft")
        model_id = str(payload.get("model_id") or "").strip()

        if clear_req or ("visual_craft" in payload and vc_input in (None, "", {})):
            d_eng.update_model_library({"clear_visual_craft": True})
        else:
            spec_to_save: Any = vc_input
            if spec_to_save is None and model_id:
                found = next(
                    (
                        m
                        for m in (getattr(d_eng.model_pool, "models", None) or [])
                        if isinstance(m, dict) and str(m.get("id") or "") == model_id
                    ),
                    None,
                )
                if found is None:
                    raise PoolModeError(
                        "ERR_VISUAL_CRAFT_INVALID",
                        f"在模型池中未找到指定模型：{model_id}",
                        {"field": "model_id", "model_id": model_id},
                    )
                spec_to_save = {
                    "adapter": found.get("adapter") or "api",
                    "provider": found.get("provider") or "",
                    "runtime": found.get("runtime") or "",
                    "model": found.get("model") or "",
                    "api_base": found.get("api_base") or "",
                    "api_key_env": found.get("api_key_env") or "",
                    **({"api_key": found["api_key"]} if found.get("api_key") else {}),
                }
            checked = validate_visual_craft_override(spec_to_save)
            if not checked.get("ok"):
                err_code = str(checked.get("error_code") or "ERR_VISUAL_CRAFT_INVALID")
                errs = checked.get("errors") or ["visual_craft 覆写配置不合法。"]
                raise PoolModeError(
                    err_code,
                    str(errs[0]),
                    checked.get("details") if isinstance(checked.get("details"), dict) else {"errors": errs},
                )
            d_eng.update_model_library({"visual_craft": spec_to_save})

        lib_snap = d_eng.get_model_library()
        return {
            "ok": True,
            "library": lib_snap,
            "visual_craft": lib_snap.get("visual_craft"),
            "visual_craft_resolved": lib_snap.get("visual_craft_resolved"),
        }

    def _list_execution_projects_over_http(self, execution_url: str) -> List[str]:
        conn, origin = _open_exec_connection(execution_url, timeout=5)
        try:
            conn.request("GET", "/execution/api/projects", headers={"Origin": origin})
            resp = conn.getresponse()
            raw = read_body(resp, 5, MAX_BRIDGE_BYTES)
            if resp.status != 200:
                return []
            data = json.loads(raw.decode("utf-8"))
            out: List[str] = []
            for p in data.get("projects") or []:
                if isinstance(p, str) and p.strip():
                    out.append(p.strip())
                elif isinstance(p, dict) and p.get("project_id"):
                    out.append(str(p["project_id"]).strip())
            return out
        except (HTTPException, OSError, ValueError):
            return []
        finally:
            conn.close()

    def _pick_live_l3_project_id(self, pids: List[str], preferred_pid: str = "") -> Optional[str]:
        if not pids:
            return None
        clean_pref = str(preferred_pid or "").strip()
        if clean_pref and clean_pref in pids:
            return clean_pref
        srv: StudioHTTPServer = self.server  # type: ignore[assignment]
        try:
            for item in srv.orchestrator_engine.list_projects():
                pid = str((item or {}).get("project_id") or "").strip()
                if pid and pid in pids:
                    return pid
        except Exception:
            pass
        try:
            for item in srv.deliberation_engine.list_projects():
                pid = str((item or {}).get("project_id") or "").strip()
                if pid and pid in pids:
                    return pid
        except Exception:
            pass
        return pids[0]

    def _collect_live_applied_models(self, preferred_project_id: str = "") -> Dict[str, Any]:
        """读取三层当前真正热生效中的运行模型（用于前端如实核对，杜绝模型中心与实际执行脱节）。"""
        srv: StudioHTTPServer = self.server  # type: ignore[assignment]
        l1_map: Dict[str, str] = {}
        try:
            l1_snap = srv.deliberation_engine.registry.get_settings_snapshot()
            for a in l1_snap.get("agents") or []:
                k = str(a.get("key") or "")
                if not k:
                    continue
                if a.get("adapter") == "mock":
                    l1_map[k] = "mock"
                else:
                    prov = str(a.get("provider") or a.get("runtime") or "")
                    mod = str(a.get("model") or "")
                    l1_map[k] = f"{prov} · {mod}" if mod else prov
        except Exception as exc:
            logger.debug("Failed to snapshot L1 model settings: %s", exc)
        l2_qa = ""
        l2_arch = ""
        try:
            qa = srv.orchestrator_engine.qa_registry.get_qa_spec()
            if isinstance(qa, dict):
                if qa.get("mode") == "mock" or qa.get("adapter") == "mock":
                    l2_qa = "mock"
                else:
                    prov = str(qa.get("provider") or qa.get("runtime") or "")
                    mod = str(qa.get("model") or "")
                    l2_qa = f"{prov} · {mod}" if mod else prov
        except Exception as exc:
            logger.debug("Failed to snapshot L2 QA model settings: %s", exc)
        try:
            arch = srv.orchestrator_engine.arch_registry.get_arch_spec()
            if isinstance(arch, dict):
                if str(arch.get("mode") or "") == "mock" or arch.get("adapter") == "mock":
                    l2_arch = "mock"
                else:
                    prov = str(arch.get("provider") or arch.get("runtime") or "")
                    mod = str(arch.get("model") or "")
                    l2_arch = f"{prov} · {mod}" if mod else prov
        except Exception as exc:
            logger.debug("Failed to snapshot L2 architect model settings: %s", exc)
        l3_map: Dict[str, str] = {}
        try:
            roster = None
            if srv.execution_runtime is not None:
                pids = srv.execution_runtime.list_projects()
                target_pid = self._pick_live_l3_project_id(pids, preferred_project_id)
                if target_pid:
                    roster = srv.execution_runtime.ai_settings(target_pid).get("roster")
                elif hasattr(srv.execution_runtime, "default_ai_settings"):
                    roster = srv.execution_runtime.default_ai_settings().get("roster")
            elif srv.execution_url:
                pids = self._list_execution_projects_over_http(srv.execution_url)
                target_pid = self._pick_live_l3_project_id(pids, preferred_project_id)
                conn, origin = _open_exec_connection(srv.execution_url, timeout=5)
                try:
                    ai_path = (
                        f"/execution/api/projects/{quote(target_pid, safe='')}/execution/ai-settings"
                        if target_pid
                        else "/execution/api/ai-settings/default"
                    )
                    conn.request("GET", ai_path, headers={"Origin": origin})
                    resp = conn.getresponse()
                    raw = read_body(resp, 5, MAX_BRIDGE_BYTES)
                    if resp.status == 200:
                        roster = json.loads(raw.decode("utf-8")).get("roster")
                finally:
                    conn.close()
            if isinstance(roster, dict):
                def _fmt(spec: Any) -> str:
                    if not isinstance(spec, dict):
                        return ""
                    if spec.get("adapter") == "mock":
                        return "mock"
                    p = str(spec.get("provider") or "")
                    m = str(spec.get("model") or "")
                    return f"{p} · {m}" if m else p

                for p in roster.get("producers") or []:
                    if isinstance(p, dict) and p.get("discipline"):
                        l3_map[f"exec::producer:{p['discipline']}"] = _fmt(p)
                for disc, rev in (roster.get("reviewers") or {}).items():
                    l3_map[f"exec::reviewer:{disc}"] = _fmt(rev)
                l3_map["exec::dispatch"] = _fmt(roster.get("dispatch"))
                l3_map["exec::merge"] = _fmt(roster.get("merge"))
                if roster.get("total_qa") is not None:
                    l3_map["exec::total_qa"] = _fmt(roster.get("total_qa"))
        except Exception as exc:
            logger.debug("Failed to snapshot L3 model settings: %s", exc)
        return {
            "deliberation": l1_map,
            "orchestrator_qa": l2_qa,
            "orchestrator_arch": l2_arch,
            "orchestrator": {
                "orch::ROLE_QA_INTEG": l2_qa,
                "orch::ROLE_DAG_ARCHITECT": l2_arch,
            },
            "execution": l3_map,
        }

    def _handle_apply_model_pool(self, body: Dict[str, Any]) -> Dict[str, Any]:
        srv: StudioHTTPServer = self.server  # type: ignore[assignment]
        d_eng = srv.deliberation_engine
        snap = d_eng.apply_model_pool(body)
        # Pass through the caller's explicit force_mock request only; the derived
        # effective_mock (e.g. empty pool) must not be persisted as a mock preference.
        explicit_force_mock = body.get("force_mock")
        l23 = self._sync_pool_to_l2_and_l3(
            project_id=str(body.get("project_id") or "").strip(),
            force_mock=explicit_force_mock,
        )
        snap["applied"] = {**(snap.get("applied") or {}), **l23}
        snap["live_applied"] = self._collect_live_applied_models()
        try:
            snap["model_library"] = d_eng.get_model_library()
        except Exception as exc:
            logger.debug("Failed to attach model_library snapshot after apply_model_pool: %s", exc)
        return snap

    def _handle_engine_plugins_get(self, *, probe_env: bool = True) -> Dict[str, Any]:
        srv: StudioHTTPServer = self.server  # type: ignore[assignment]
        reg = get_engine_plugin_registry(srv.orchestrator_engine.base_dir)
        return reg.get_snapshot(probe_env=probe_env)

    def _handle_engine_plugins_configure(self, body: Dict[str, Any]) -> Dict[str, Any]:
        srv: StudioHTTPServer = self.server  # type: ignore[assignment]
        reg = get_engine_plugin_registry(srv.orchestrator_engine.base_dir)
        action = str(body.get("action") or "").strip().lower()
        pid = str(body.get("plugin_id") or "").strip().lower()
        if action == "set_default":
            return reg.set_default(pid)
        if action == "set_enabled":
            return reg.set_enabled(pid, bool(body.get("enabled", True)))
        raise PluginValidationError("ERR_PLUGIN_ACTION", f"不支持的插件操作: {action}")

    def _handle_engine_plugins_scaffold(self, body: Dict[str, Any]) -> Dict[str, Any]:
        srv: StudioHTTPServer = self.server  # type: ignore[assignment]
        reg = get_engine_plugin_registry(srv.orchestrator_engine.base_dir)
        return reg.scaffold_plugin(
            str(body.get("plugin_id") or ""),
            name=str(body.get("name") or ""),
            engine_family=str(body.get("engine_family") or "custom"),
            author=str(body.get("author") or "team-developer"),
            default_platform=str(body.get("default_platform") or "desktop"),
            default_language=str(body.get("default_language") or "gdscript"),
            default_render=str(body.get("default_render") or "2d"),
        )

    def _delete_execution_project_over_http(
        self, execution_url: str, project_id: str, *, timeout: float = 30.0
    ) -> Dict[str, Any]:
        conn, origin = _open_exec_connection(execution_url, timeout=timeout)
        try:
            conn.request(
                "DELETE",
                f"/api/projects/{project_id}",
                headers={"Origin": origin, "Accept": "application/json"},
            )
            resp = conn.getresponse()
            raw = read_body(resp, timeout, MAX_BRIDGE_BYTES)
        finally:
            conn.close()
        try:
            data = json.loads(raw.decode("utf-8")) if raw.strip() else {}
        except Exception:
            data = {}
        if not isinstance(data, dict):
            data = {}
        if resp.status == 200:
            return data
        if resp.status == 404:
            return {
                "ok": True,
                "project_id": project_id,
                "deleted": False,
                "warnings": [],
            }
        if resp.status == 409:
            raise OrchestratorError(
                "ERR_EXEC_CONFLICT",
                str(data.get("message") or _PROJECT_DELETE_BUSY_MESSAGE),
                data.get("details") if isinstance(data.get("details"), dict) else {"project_id": project_id},
            )
        if resp.status == 400:
            raise OrchestratorError(
                "ERR_SCHEMA_INVALID",
                str(data.get("message") or f"执行层拒绝非法 project_id: {project_id!r}"),
                data.get("details") if isinstance(data.get("details"), dict) else {"project_id": project_id},
            )
        if resp.status == 403:
            raise OrchestratorError(
                "ERR_FORBIDDEN",
                str(data.get("message") or "执行层拒绝该删除请求。"),
                data.get("details") if isinstance(data.get("details"), dict) else {},
            )
        detail = str(data.get("message") or data.get("error_code") or "").strip()
        raise RuntimeError(f"执行层删除项目失败: HTTP {resp.status}" + (f" {detail}" if detail else ""))

    def _invalidate_project_caches(self, project_id: str) -> None:
        with _L3_LINK_CACHE_LOCK:
            for key in [k for k in _L3_LINK_CACHE if len(k) > 1 and k[1] == project_id]:
                _L3_LINK_CACHE.pop(key, None)
        srv = getattr(self, "server", None)
        live_cache = getattr(srv, "_l3_live_summary_cache", None)
        if isinstance(live_cache, dict):
            live_lock = getattr(srv, "_l3_live_summary_cache_lock", None)
            if live_lock is not None:
                with live_lock:
                    live_cache.pop(project_id, None)
            else:
                live_cache.pop(project_id, None)

    def _handle_delete_project(self, project_id: str) -> Dict[str, Any]:
        srv: StudioHTTPServer = self.server  # type: ignore[assignment]
        d_eng = srv.deliberation_engine
        o_eng = srv.orchestrator_engine
        warnings: List[str] = []
        deleted: Dict[str, bool] = {
            "deliberation": False,
            "orchestrator": False,
            "execution": False,
            "handoff": False,
        }

        # 先做 L2 运行态预检，避免删除 L3 后才发现 L2 忙而留下半删现场。
        l2_busy_fn = getattr(o_eng, "is_project_busy", None)
        if callable(l2_busy_fn) and l2_busy_fn(project_id):
            raise OrchestratorError(
                "ERR_EXEC_CONFLICT",
                _PROJECT_DELETE_BUSY_MESSAGE,
                {"project_id": project_id, "layer": "orchestrator"},
            )

        # 1) L3 最先执行删除：其内部先做 busy 检查（409 直接中止，L1/L2 数据不动）。
        if srv.execution_runtime is not None:
            rt = srv.execution_runtime
            delete_fn = getattr(rt, "delete_project", None)
            if callable(delete_fn):
                res = delete_fn(project_id)
                if isinstance(res, dict):
                    deleted["execution"] = bool(res.get("deleted"))
                    warnings.extend(str(w) for w in (res.get("warnings") or []))
            else:
                busy = False
                busy_fn = getattr(rt, "active_autoruns_for", None)
                if callable(busy_fn) and busy_fn(project_id):
                    busy = True
                live_fn = getattr(rt, "get_live_status_snapshot", None)
                if not busy and callable(live_fn):
                    try:
                        live_snap = live_fn(project_id)
                        if isinstance(live_snap, dict) and live_snap.get("busy") is True:
                            busy = True
                    except Exception:
                        pass
                if busy:
                    raise OrchestratorError(
                        "ERR_EXEC_CONFLICT",
                        _PROJECT_DELETE_BUSY_MESSAGE,
                        {"project_id": project_id, "layer": "execution"},
                    )
                warnings.append("执行层运行时未实现项目删除接口，已跳过。")
        elif srv.execution_url:
            try:
                res = self._delete_execution_project_over_http(srv.execution_url, project_id)
                deleted["execution"] = bool(res.get("deleted"))
                warnings.extend(str(w) for w in (res.get("warnings") or []))
            except OrchestratorError:
                raise
            except Exception as exc:
                warnings.append(f"执行层项目删除失败，已跳过: {exc}")

        # 2) L2 编排层删除
        l2_result = o_eng.delete_project(project_id)
        if isinstance(l2_result, dict):
            deleted["orchestrator"] = bool(l2_result.get("deleted"))
            warnings.extend(str(w) for w in (l2_result.get("warnings") or []))

        # 3) L1 策划层删除
        l1_result = d_eng.delete_project(project_id)
        if isinstance(l1_result, dict):
            deleted["deliberation"] = bool(l1_result.get("deleted"))
            warnings.extend(str(w) for w in (l1_result.get("warnings") or []))

        # 4) handoff/{project_id} 安全删除（校验在 handoff 根目录内）
        handoff_roots: List[Path] = []
        cfg = o_eng.config if isinstance(o_eng.config, dict) else {}
        for raw_root in (cfg.get("handoff_root", "handoff/"), getattr(d_eng, "handoff_root", None)):
            if not raw_root:
                continue
            try:
                root_path = Path(raw_root).expanduser()
                if not root_path.is_absolute():
                    root_path = o_eng.base_dir / root_path
                resolved = root_path.resolve()
                if resolved not in handoff_roots:
                    handoff_roots.append(resolved)
            except Exception as exc:
                warnings.append(f"无法解析 handoff 根目录 {raw_root!r}: {exc}")
        for root in handoff_roots:
            target = root / project_id
            if _safe_delete_dir_within(root, target, warnings):
                deleted["handoff"] = True

        if not any(deleted.values()):
            raise OrchestratorError(
                "ERR_PROJECT_NOT_FOUND",
                f"未找到项目: {project_id}",
                {"project_id": project_id},
            )
        self._invalidate_project_caches(project_id)
        return {
            "ok": True,
            "project_id": project_id,
            "deleted": deleted,
            "warnings": warnings,
        }

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        srv: StudioHTTPServer = self.server  # type: ignore[assignment]

        try:
            if path == "/deliberation":
                self._send_redirect("/deliberation/")
                return
            if path == "/orchestrator":
                self._send_redirect("/orchestrator/")
                return
            if path in {"/architecture", "/architecture/"}:
                target = "/orchestrator/architecture.html"
                if parsed.query:
                    target = f"{target}?{parsed.query}"
                self._send_redirect(target)
                return
            if path in {"/execution", "/screen"}:
                self._send_redirect(path + "/")
                return

            if path.startswith(("/execution/", "/screen/")):
                self._proxy_to_execution("GET")
                return

            if path.startswith("/deliberation/"):
                self._delegate(
                    DeliberationRequestHandler,
                    "do_GET",
                    "/deliberation",
                    srv.deliberation_engine,
                    srv.deliberation_frontend_dir,
                )
                return

            if path.startswith("/orchestrator/"):
                self._delegate(
                    OrchestratorRequestHandler,
                    "do_GET",
                    "/orchestrator",
                    srv.orchestrator_engine,
                    srv.orchestrator_frontend_dir,
                )
                return

            if self._serve_studio_static(path):
                return

            if path == "/api/studio/status":
                self._send_json(200, self._build_studio_status())
                return

            if path == "/api/studio/model-library":
                self._send_json(200, srv.deliberation_engine.get_model_library())
                return

            if path == "/api/studio/model-pool":
                from urllib.parse import parse_qs

                qs = parse_qs(parsed.query)
                do_refresh = (qs.get("refresh") or ["0"])[0] in ("1", "true", "yes")
                preferred_pid = (qs.get("project_id") or [""])[0].strip()
                snap = srv.deliberation_engine.get_model_pool(refresh=do_refresh)
                snap["live_applied"] = self._collect_live_applied_models(preferred_project_id=preferred_pid)
                try:
                    snap["model_library"] = srv.deliberation_engine.get_model_library()
                except Exception as exc:
                    logger.debug("Failed to attach model_library snapshot to model-pool: %s", exc)
                self._send_json(200, snap)
                return

            if path == "/api/studio/engine-plugins":
                from urllib.parse import parse_qs

                qs = parse_qs(parsed.query)
                probe_env = (qs.get("probe") or ["1"])[0] not in ("0", "false", "no")
                self._send_json(200, self._handle_engine_plugins_get(probe_env=probe_env))
                return

            self._send_error_json(404, "ERR_NOT_FOUND", f"未找到路由: {path}")
        except (DeliberationError, OrchestratorError, PluginValidationError, PoolModeError) as exc:
            self._send_error_json(400, exc.code, exc.message, exc.details)
        except Exception as exc:
            self._send_error_json(500, "ERR_INTERNAL", str(exc))

    def do_DELETE(self) -> None:
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        srv: StudioHTTPServer = self.server  # type: ignore[assignment]

        try:
            if not is_local_operator(self):
                self._send_error_json(403, "ERR_FORBIDDEN", "仅允许本机同源请求删除项目。")
                return
            if path.startswith("/deliberation/"):
                self._delegate(
                    DeliberationRequestHandler,
                    "do_DELETE",
                    "/deliberation",
                    srv.deliberation_engine,
                    srv.deliberation_frontend_dir,
                )
                return
            if path.startswith("/orchestrator/"):
                self._delegate(
                    OrchestratorRequestHandler,
                    "do_DELETE",
                    "/orchestrator",
                    srv.orchestrator_engine,
                    srv.orchestrator_frontend_dir,
                )
                return
            m = re.fullmatch(r"/api/studio/projects/(.+)", path)
            if not m:
                self._send_error_json(404, "ERR_NOT_FOUND", f"未找到路由: {path}")
                return
            project_id = m.group(1)
            if not _valid_project_id(project_id):
                self._send_error_json(400, "ERR_SCHEMA_INVALID", f"非法 project_id: {project_id!r}")
                return
            self._send_json(200, self._handle_delete_project(project_id))
        except (DeliberationError, OrchestratorError, PluginValidationError) as exc:
            self._send_error_json(_delete_status_for_error(exc), exc.code, exc.message, exc.details)
        except Exception as exc:
            self._send_error_json(500, "ERR_INTERNAL", str(exc))

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        srv: StudioHTTPServer = self.server  # type: ignore[assignment]

        try:
            if path == "/screen" or path.startswith("/screen/"):
                self._drain_small_body()
                self._send_error_json(405, "ERR_READ_ONLY", "执行大屏为只读入口。")
                return
            if path.startswith("/execution/"):
                self._proxy_to_execution("POST")
                return
            if path.startswith("/deliberation/"):
                self._delegate(
                    DeliberationRequestHandler,
                    "do_POST",
                    "/deliberation",
                    srv.deliberation_engine,
                    srv.deliberation_frontend_dir,
                )
                return

            if path.startswith("/orchestrator/"):
                self._delegate(
                    OrchestratorRequestHandler,
                    "do_POST",
                    "/orchestrator",
                    srv.orchestrator_engine,
                    srv.orchestrator_frontend_dir,
                )
                return

            m_delete = re.fullmatch(r"/api/studio/projects/(.+)/delete", path)
            if m_delete:
                self._drain_small_body()
                if not is_local_operator(self):
                    self._send_error_json(403, "ERR_FORBIDDEN", "仅允许本机同源请求删除项目。")
                    return
                project_id = m_delete.group(1)
                if not _valid_project_id(project_id):
                    self._send_error_json(400, "ERR_SCHEMA_INVALID", f"非法 project_id: {project_id!r}")
                    return
                try:
                    self._send_json(200, self._handle_delete_project(project_id))
                except (DeliberationError, OrchestratorError, PluginValidationError) as exc:
                    self._send_error_json(_delete_status_for_error(exc), exc.code, exc.message, exc.details)
                return

            body = self._read_json()

            if path == "/api/studio/handoff-to-orchestrator":
                self._send_json(200, self._handle_handoff_to_orchestrator(body))
                return

            if path == "/api/studio/cr-to-deliberation":
                self._send_json(200, self._handle_cr_to_deliberation(body))
                return

            if path == "/api/studio/model-library/apply":
                self._send_json(200, self._handle_apply_model_library(body))
                return

            if path == "/api/studio/model-library/visual-craft":
                self._send_json(200, self._handle_update_visual_craft(body))
                return

            if path == "/api/studio/model-pool/refresh":
                self._send_json(200, srv.deliberation_engine.refresh_model_pool(body))
                return

            if path == "/api/studio/model-pool/preview":
                self._send_json(200, srv.deliberation_engine.preview_model_pool(body))
                return

            if path == "/api/studio/model-pool/apply":
                self._send_json(200, self._handle_apply_model_pool(body))
                return

            if path == "/api/studio/model-pool/test":
                self._send_json(200, srv.deliberation_engine.test_agent_connection(body))
                return

            if path == "/api/studio/model-pool/probe":
                self._send_json(200, self._handle_probe_model_pool(body))
                return

            if path == "/api/studio/model-pool/failover":
                self._send_json(200, self._handle_failover_model_pool(body))
                return

            if path == "/api/studio/engine-plugins/reload":
                reg = get_engine_plugin_registry(srv.orchestrator_engine.base_dir)
                reg.reload()
                self._send_json(200, reg.get_snapshot(probe_env=True))
                return

            if path == "/api/studio/engine-plugins/configure":
                self._send_json(200, self._handle_engine_plugins_configure(body))
                return

            if path == "/api/studio/engine-plugins/scaffold":
                self._send_json(200, self._handle_engine_plugins_scaffold(body))
                return

            self._send_error_json(404, "ERR_NOT_FOUND", f"未找到接口: {path}")
        except _RequestBodyError as exc:
            self._send_error_json(exc.status, exc.code, exc.message)
        except (DeliberationError, OrchestratorError, PluginValidationError, PoolModeError) as exc:
            self._send_error_json(400, exc.code, exc.message, exc.details)
        except ValueError as exc:
            self._send_error_json(400, "ERR_BAD_REQUEST", str(exc))
        except Exception as exc:
            self._send_error_json(500, "ERR_INTERNAL", str(exc))
