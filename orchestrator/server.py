"""Pure L2 Orchestrator HTTP REST & SSE Control Plane Server (zero L3 item-level routes)."""

from __future__ import annotations

import hashlib
import hmac
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import count
import json
import mimetypes
import os
from pathlib import Path
import queue
import re
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse, urlsplit

from se_contracts.handoff import resolve_project_display_name
from se_contracts.schemas import SAFE_IDENTIFIER_RE, OrchestratorError

from .engine import OrchestratorEngine
from .topology import build_project_topology

LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
MAX_REQUEST_BODY_BYTES = 16 * 1024 * 1024
STATIC_MAP = {
    "/": "index.html",
    "/index.html": "index.html",
    "/architecture": "architecture.html",
    "/architecture/": "architecture.html",
    "/architecture.html": "architecture.html",
    "/architecture.css": "architecture.css",
    "/architecture.js": "architecture.js",
    "/workflow_dag.js": "workflow_dag.js",
    "/styles.css": "styles.css",
    "/app.js": "app.js",
    "/execution.js": "execution.js",
    "/execution-checks.js": "execution-checks.js",
}


def is_local_operator(handler: BaseHTTPRequestHandler) -> bool:
    client = handler.client_address[0] if handler.client_address else ""
    if client not in LOCAL_HOSTS:
        return False
    origin = handler.headers.get("Origin")
    if origin:
        parsed = urlsplit(origin)
        if parsed.scheme != "http" or parsed.hostname not in LOCAL_HOSTS:
            return False
    return True


def api_token_from_engine(engine: Any) -> str:
    config = getattr(engine, "config", None) or {}
    server_cfg = config.get("server") if isinstance(config, dict) else {}
    env_name = str((server_cfg or {}).get("api_token_env") or "ORCHESTRATOR_API_TOKEN")
    # 与协议层 protocol_key_from_env 对齐：显式配置名 -> ORCHESTRATOR_API_TOKEN -> SE_ORCHESTRATOR_KEY -> SE_EXECUTION_KEY
    candidates = [env_name, "ORCHESTRATOR_API_TOKEN", "SE_ORCHESTRATOR_KEY", "SE_EXECUTION_KEY"]
    for name in dict.fromkeys(candidates):
        if not name:
            continue
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return ""


def request_is_authorized(handler: BaseHTTPRequestHandler, engine: Any) -> bool:
    """Local same-origin requests are trusted; remote requests need a configured API token."""
    if is_local_operator(handler):
        return True
    token = api_token_from_engine(engine)
    if not token:
        return False
    auth = handler.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        presented = auth[7:].strip()
    else:
        presented = handler.headers.get("X-API-Token", "").strip()
    return bool(presented) and hmac.compare_digest(presented, token)


def _read_pending_scenario_files(engine: OrchestratorEngine, project_id: str) -> Dict[str, Any]:
    """Read-only preview of pending G2 scenario files under game/tests/scenarios/."""
    engine.get_session(project_id)
    workspace = engine.workspace_mgr.main_workspace(project_id).resolve()
    raw_root = workspace / "game" / "tests" / "scenarios"
    if raw_root.is_symlink():
        return {"project_id": project_id, "files": []}
    scenarios_root = raw_root.resolve()
    if not scenarios_root.is_relative_to(workspace) or not scenarios_root.exists() or not scenarios_root.is_dir():
        return {"project_id": project_id, "files": []}

    allowed_exts = {".yaml", ".yml", ".json"}
    max_files = 30
    max_chars = 32768
    entries: List[Tuple[str, Path]] = []
    for candidate in scenarios_root.rglob("*"):
        if candidate.is_symlink():
            continue
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if not resolved.is_file() or not resolved.is_relative_to(scenarios_root):
            continue
        if resolved.suffix.lower() not in allowed_exts:
            continue
        rel_posix = resolved.relative_to(workspace).as_posix()
        entries.append((rel_posix, resolved))

    entries.sort(key=lambda item: item[0])
    files: List[Dict[str, Any]] = []
    for rel_posix, resolved in entries[:max_files]:
        try:
            raw = resolved.read_bytes()
        except OSError:
            continue
        sha256 = hashlib.sha256(raw).hexdigest()
        text = raw.decode("utf-8", errors="replace")
        truncated = len(text) > max_chars
        if truncated:
            text = text[:max_chars]
        files.append(
            {
                "path": rel_posix,
                "content": text,
                "sha256": sha256,
                "truncated": truncated,
            }
        )
    return {"project_id": project_id, "files": files}


def _decode_validated_path(raw_path: str) -> str:
    """URL-decode and reject traversal/illegal characters in HTTP paths."""
    path = unquote(raw_path or "")
    if "\\" in path or ":" in path or any(ord(ch) < 32 for ch in path):
        raise OrchestratorError("ERR_INVALID_PATH", "请求路径包含非法字符。")
    parts = path.split("/")
    if any(part in (".", "..") for part in parts):
        raise OrchestratorError("ERR_INVALID_PATH", "请求路径禁止包含 . 或 .. 段。")
    m_pid = re.match(r"^/api/projects/([^/]+)", path)
    if m_pid and not SAFE_IDENTIFIER_RE.fullmatch(m_pid.group(1)):
        raise OrchestratorError("ERR_INVALID_PROJECT_ID", "非法 project_id。")
    return path


def _scan_handoff_root(root: Path, base_dir: Path, *, source: str, prefix: str) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    if not root.exists():
        return out
    for proj_dir in sorted(root.iterdir()):
        if not proj_dir.is_dir():
            continue
        for ver_dir in sorted(proj_dir.iterdir()):
            if ver_dir.is_dir() and (ver_dir / "manifest.json").exists():
                resolved = ver_dir.resolve()
                try:
                    rel_path = resolved.relative_to(base_dir.resolve()).as_posix()
                except ValueError:
                    rel_path = resolved.as_posix()
                display_name = resolve_project_display_name(
                    proj_dir.name,
                    handoff_dir=resolved,
                    base_dir=base_dir,
                )
                out.append(
                    {
                        "label": f"{prefix}{display_name} ({ver_dir.name})",
                        "project_id": proj_dir.name,
                        "project_name": display_name,
                        "spec_version": ver_dir.name,
                        "path": rel_path,
                        "source": source,
                    }
                )
    return out


def discover_fixtures(base_dir: Path, handoff_root: Optional[Path] = None) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    seen: set[str] = set()
    live_root = handoff_root if handoff_root is not None else (base_dir / "handoff")
    for item in _scan_handoff_root(live_root, base_dir, source="deliberation", prefix="[讨论层产出] "):
        if item["path"] not in seen:
            seen.add(item["path"])
            out.append(item)
    fix_root = base_dir / "fixtures" / "handoff"
    for item in _scan_handoff_root(fix_root, base_dir, source="fixture", prefix="[内置夹具] "):
        if item["path"] not in seen:
            seen.add(item["path"])
            out.append(item)
    return out


class OrchestratorHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: Tuple[str, int], engine: OrchestratorEngine, frontend_dir: Path) -> None:
        host = str(server_address[0] or "")
        if host not in LOCAL_HOSTS and not api_token_from_engine(engine):
            raise ValueError(
                "非本机回环地址启动编排器时必须配置 API Token（ORCHESTRATOR_API_TOKEN / SE_ORCHESTRATOR_KEY / SE_EXECUTION_KEY）。"
            )
        self.engine = engine
        self.frontend_dir = frontend_dir.resolve()
        super().__init__(server_address, OrchestratorRequestHandler)


class OrchestratorRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, code: int, data: Any) -> None:
        body = (json.dumps(data, ensure_ascii=False) + "\n").encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_error_json(self, code: int, err_code: str, message: str, details: Optional[Dict[str, Any]] = None) -> None:
        from se_contracts.error_catalog import error_payload_fields

        payload = {"error_code": err_code, "message": message, "details": details or {}}
        payload.update(error_payload_fields(err_code, message, details or {}))
        self._send_json(code, payload)

    def _read_json_body(self) -> Dict[str, Any]:
        raw_length = self.headers.get("Content-Length", "0") or 0
        try:
            length = int(raw_length)
        except (TypeError, ValueError) as exc:
            self.close_connection = True
            raise OrchestratorError("ERR_SCHEMA_INVALID", "Content-Length 非法。") from exc
        if length < 0:
            self.close_connection = True
            raise OrchestratorError("ERR_SCHEMA_INVALID", "Content-Length 不能为负数。")
        if length > MAX_REQUEST_BODY_BYTES:
            self.close_connection = True
            raise OrchestratorError(
                "ERR_REQUEST_TOO_LARGE",
                f"请求体过大（{length} 字节，上限 {MAX_REQUEST_BODY_BYTES} 字节）。",
            )
        if length <= 0:
            return {}
        try:
            raw = self.rfile.read(length).decode("utf-8")
            if not raw.strip():
                return {}
            obj = json.loads(raw)
            return obj if isinstance(obj, dict) else {}
        except Exception as exc:
            raise OrchestratorError("ERR_SCHEMA_INVALID", f"请求体 JSON 解析失败: {exc}") from exc

    def _drain_small_body(self) -> None:
        """在拒绝请求前读掉已发送的小请求体，避免 Windows 下关闭连接时触发 RST 丢弃响应。"""
        try:
            length = int(self.headers.get("Content-Length", "0") or 0)
        except (TypeError, ValueError):
            return
        if length <= 0 or length > 1024 * 1024:
            return
        try:
            self.connection.settimeout(1.0)
            self.rfile.read(length)
        except OSError:
            pass

    def _handle_static(self, path: str) -> bool:
        if path == "/favicon.ico":
            self.send_response(HTTPStatus.NO_CONTENT)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return True
        fname = STATIC_MAP.get(path)
        if not fname:
            return False
        fpath = self.server.frontend_dir / fname  # type: ignore[attr-defined]
        if not fpath.is_file():
            self._send_error_json(404, "ERR_NOT_FOUND", f"静态资源不存在: {fname}")
            return True
        data = fpath.read_bytes()
        ctype, _ = mimetypes.guess_type(fpath.name)
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", f"{ctype or 'text/plain'}; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)
        return True

    def _stream_events(self, project_id: str, engine: OrchestratorEngine, since_seq: int) -> None:
        engine.get_session(project_id)
        self.close_connection = True
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

        q: queue.Queue[Dict[str, Any]] = queue.Queue(maxsize=256)

        def _on_ev(ev: Dict[str, Any]) -> None:
            if ev.get("project_id") != project_id:
                return
            try:
                q.put_nowait(ev)
            except queue.Full:
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait(ev)
                except queue.Full:
                    pass

        last_sent_seq = int(since_seq or 0)
        engine.subscribe_sse(_on_ev)
        try:
            for old in engine.store.read_events(project_id, since_seq=since_seq):
                old_seq = int(old.get("seq", 0) or 0)
                if old_seq > last_sent_seq:
                    last_sent_seq = old_seq
                chunk = f"id: {old_seq}\nevent: {old.get('event_type', 'message')}\ndata: {json.dumps(old, ensure_ascii=False)}\n\n"
                self.wfile.write(chunk.encode("utf-8"))
            self.wfile.flush()
            while True:
                try:
                    ev = q.get(timeout=15.0)
                    ev_seq = int(ev.get("seq", 0) or 0)
                    if ev_seq and ev_seq <= last_sent_seq:
                        continue
                    if ev_seq > last_sent_seq:
                        last_sent_seq = ev_seq
                    chunk = f"id: {ev_seq}\nevent: {ev.get('event_type', 'message')}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"
                    self.wfile.write(chunk.encode("utf-8"))
                except queue.Empty:
                    self.wfile.write(b": heartbeat\n\n")
                self.wfile.flush()
        except Exception:
            # Headers already committed (200 OK text/event-stream); never emit HTTP 500 JSON into stream body.
            pass
        finally:
            engine.unsubscribe_sse(_on_ev)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)
        engine: OrchestratorEngine = self.server.engine  # type: ignore[attr-defined]

        try:
            path = _decode_validated_path(parsed.path)
            if path == "/api/health":
                self._send_json(200, {"ok": True, "layer": "orchestrator_control_plane", "channel_mode": engine.channel.mode})
                return
            if self._handle_static(path):
                return
            if path == "/api/error-catalog":
                from se_contracts.error_catalog import list_error_catalog

                self._send_json(200, list_error_catalog())
                return

            if not request_is_authorized(self, engine):
                self.close_connection = True
                self._send_error_json(403, "ERR_AUTH_REQUIRED", "远程访问需要有效的 API Token。")
                return

            if path == "/api/settings/qa-model":
                self._send_json(200, engine.get_qa_model_settings())
                return

            if path == "/api/settings/architect-model":
                self._send_json(200, engine.get_architect_model_settings())
                return

            if path == "/api/engine-plugins":
                from engine_plugins.registry import get_engine_plugin_registry

                self._send_json(200, get_engine_plugin_registry(engine.base_dir).get_snapshot(probe_env=False))
                return

            if path == "/api/projects":
                handoff_root = engine._resolve_root(engine.config.get("handoff_root", "handoff/"))
                self._send_json(
                    200,
                    {
                        "projects": engine.list_projects(),
                        "fixtures": discover_fixtures(engine.base_dir, handoff_root=handoff_root),
                        "mock_mode": engine.is_mock_mode(),
                        "architecture": "pure_control_plane",
                        "channel_mode": engine.channel.mode,
                    },
                )
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/session", path)
            if m:
                self._send_json(200, {"session": engine.get_session(m.group(1)).model_dump(mode="json")})
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/graph", path)
            if m:
                sess = engine.get_session(m.group(1))
                self._send_json(
                    200,
                    {
                        "project_id": sess.project_id,
                        "spec_version": sess.spec_version,
                        "project_state": sess.project_state.value,
                        "tasks": {k: v.model_dump(mode="json") for k, v in sess.tasks.items()},
                        "edges": sess.edges,
                        "cpm": sess.cpm.model_dump(mode="json"),
                    },
                )
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/tasks/([^/]+)", path)
            if m:
                self._send_json(200, engine.get_task_detail(m.group(1), m.group(2)))
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/trace/([^/]+)", path)
            if m:
                self._send_json(200, engine.build_task_trace(m.group(1), m.group(2)))
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution", path)
            if m:
                self._send_json(200, engine.get_execution_overview(m.group(1)))
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/topology", path)
            if m:
                pid = m.group(1)
                session = engine.get_session(pid)
                overview = engine.get_execution_overview(pid)
                try:
                    bundle = engine._get_bundle(session)
                except Exception:
                    bundle = None
                spec_version = getattr(session, "spec_version", None)
                # v6.1: topology is a visualisation surface, so it reads the *display*
                # plan (real architecture OR read-only legacy backfill).  Execution
                # paths keep using _get_architecture (real plans only).
                arch_display = engine._get_architecture_display(pid, spec_version)
                arch_plan = arch_display.get("plan") if arch_display is not None else None
                is_backfill = bool(arch_display.get("backfill")) if arch_display is not None else False
                desc_state = (
                    engine._descoping_state(pid, spec_version)
                    if arch_plan is not None and not is_backfill
                    else None
                )
                topo = build_project_topology(
                    session,
                    bundle,
                    overview,
                    architecture=arch_plan,
                    descoping=desc_state,
                )
                # Sibling key: polling/auto-plan contract consumed by the architecture
                # view (pending → planning → ready/failed, visual_only backfill, retry).
                topo["planning"] = engine.get_architecture_status(pid)
                self._send_json(200, topo)
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/architecture", path)
            if m:
                self._send_json(200, engine.get_architecture(m.group(1)))
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/descoping", path)
            if m:
                self._send_json(200, engine.get_descoping(m.group(1)))
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/acceptance-contract", path)
            if m:
                self._send_json(200, engine.get_acceptance_contract(m.group(1)))
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/seam-receipts", path)
            if m:
                self._send_json(200, engine.get_seam_receipts(m.group(1)))
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/scenarios/pending", path)
            if m:
                self._send_json(200, _read_pending_scenario_files(engine, m.group(1)))
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/handoff-contract", path)
            requests = re.fullmatch(r"/api/projects/([^/]+)/execution/criteria-change-requests", path)
            if requests:
                pid = requests.group(1)
                payload: Dict[str, Any] = {"requests": engine.criteria_change_requests(pid)}
                summary_fn = getattr(engine, "get_criteria_change_governance_summary", None)
                if callable(summary_fn):
                    extra = summary_fn(pid)
                    if isinstance(extra, dict):
                        payload.update(extra)
                self._send_json(200, payload)
                return
            if m:
                self._send_json(200, engine.get_execution_handoff_contract(m.group(1)))
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/baseline", path)
            if m:
                self._send_json(200, engine.get_project_baseline(m.group(1)))
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/checks/config", path)
            if m:
                self._send_json(200, engine.get_project_check_config(m.group(1), persist=False))
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/evidence", path)
            if m:
                self._send_json(200, engine.get_project_evidence(m.group(1)))
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/runtime-status", path)
            if m:
                self._send_json(200, engine.get_runtime_status(m.group(1)))
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/control-jobs", path)
            if m:
                self._send_json(200, {"jobs": engine.job_runner.list_jobs(m.group(1))})
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/control-jobs/([^/]+)", path)
            if m:
                self._send_json(200, engine.job_runner.get_job(m.group(1), m.group(2)))
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/events", path)
            if m:
                raw_since = (qs.get("since_seq") or ["0"])[0]
                try:
                    since = int(raw_since or 0)
                except (TypeError, ValueError) as exc:
                    raise OrchestratorError("ERR_SCHEMA_INVALID", f"since_seq 参数须为整数: {raw_since!r}") from exc
                self._send_json(200, {"events": engine.store.read_events(m.group(1), since_seq=since)})
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/events/stream", path)
            if m:
                last_id = self.headers.get("Last-Event-ID") or (qs.get("since_seq") or ["0"])[0]
                try:
                    since_stream = int(last_id or 0)
                except (TypeError, ValueError) as exc:
                    raise OrchestratorError("ERR_SCHEMA_INVALID", f"since_seq/Last-Event-ID 须为整数: {last_id!r}") from exc
                self._stream_events(m.group(1), engine, since_stream)
                return

            self._send_error_json(404, "ERR_NOT_FOUND", f"未找到编排器接口: {path}")
        except OrchestratorError as exc:
            if exc.code == "ERR_REQUEST_TOO_LARGE":
                status = 413
            elif exc.code == "ERR_PATH_NOT_ALLOWED":
                status = 403
            else:
                status = 404 if exc.code in ("ERR_PROJECT_NOT_FOUND", "ERR_TASK_NOT_FOUND", "ERR_JOB_NOT_FOUND") else 409 if exc.code in ("ERR_EXEC_CONFLICT", "ERR_JOB_CONFLICT") else 400
            self._send_error_json(status, exc.code, exc.message, exc.details)
        except Exception as exc:
            self._send_error_json(500, "ERR_INTERNAL", str(exc))

    def do_DELETE(self) -> None:
        parsed = urlparse(self.path)
        engine: OrchestratorEngine = self.server.engine  # type: ignore[attr-defined]
        try:
            if not is_local_operator(self):
                self.close_connection = True
                self._send_error_json(403, "ERR_FORBIDDEN", "仅允许本机同源请求删除项目。")
                return
            path = unquote(parsed.path)
            m = re.fullmatch(r"/api/projects/(.+)", path)
            if not m:
                self._send_error_json(404, "ERR_NOT_FOUND", f"未找到编排器接口: {path}")
                return
            project_id = m.group(1)
            if "\\" in project_id or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", project_id) or ".." in project_id:
                self._send_error_json(400, "ERR_SCHEMA_INVALID", f"非法 project_id: {project_id!r}")
                return
            self._send_json(200, engine.delete_project(project_id))
        except OrchestratorError as exc:
            if exc.code == "ERR_REQUEST_TOO_LARGE":
                status = 413
            elif exc.code == "ERR_PATH_NOT_ALLOWED":
                status = 403
            else:
                status = 404 if exc.code in ("ERR_PROJECT_NOT_FOUND", "ERR_TASK_NOT_FOUND", "ERR_JOB_NOT_FOUND") else 409 if exc.code in ("ERR_EXEC_CONFLICT", "ERR_JOB_CONFLICT") else 400
            self._send_error_json(status, exc.code, exc.message, exc.details)
        except Exception as exc:
            self._send_error_json(500, "ERR_INTERNAL", str(exc))

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        engine: OrchestratorEngine = self.server.engine  # type: ignore[attr-defined]

        try:
            path = _decode_validated_path(parsed.path)
            if not request_is_authorized(self, engine):
                self.close_connection = True
                self._send_error_json(403, "ERR_AUTH_REQUIRED", "远程访问需要有效的 API Token。")
                self._drain_small_body()
                return
            content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if content_type != "application/json":
                self.close_connection = True
                self._send_error_json(415, "ERR_UNSUPPORTED_MEDIA_TYPE", "POST 请求必须使用 application/json。")
                self._drain_small_body()
                return
            body = self._read_json_body()

            if path == "/api/settings/qa-model":
                self._send_json(200, engine.update_qa_model_settings(body))
                return
            if path == "/api/settings/qa-model/test":
                self._send_json(200, engine.test_qa_model_connection(body))
                return

            if path == "/api/settings/architect-model":
                self._send_json(200, engine.update_architect_model_settings(body))
                return
            if path == "/api/settings/architect-model/test":
                self._send_json(200, engine.test_architect_model_connection(body))
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/architecture/plan", path)
            if m:
                # Ensure/refresh the modular architecture for the project.  Legacy
                # projects get a synchronous display-only backfill; v6 projects are
                # planned at initialisation and this call is an idempotent status probe.
                self._send_json(
                    200,
                    engine.start_architecture_planning(m.group(1), force=bool(body.get("force", False))),
                )
                return

            if path == "/api/projects/load":
                hdir = body.get("handoff_dir")
                if not hdir or not isinstance(hdir, str):
                    raise OrchestratorError("ERR_SCHEMA_INVALID", "缺少 handoff_dir 参数。")
                target = Path(hdir).expanduser()
                if not target.is_absolute():
                    target = engine.base_dir / target
                target = target.resolve()
                allowed_roots = [engine.base_dir.resolve()]
                configured_root = engine.config.get("handoff_root") if isinstance(engine.config, dict) else None
                if configured_root:
                    allowed_roots.append(engine._resolve_root(configured_root).resolve())
                server_cfg = engine.config.get("server") if isinstance(engine.config, dict) else {}
                for extra_root in (server_cfg or {}).get("allowed_handoff_roots") or []:
                    extra = Path(str(extra_root)).expanduser()
                    if not extra.is_absolute():
                        extra = engine.base_dir / extra
                    allowed_roots.append(extra.resolve())
                if not any(target.is_relative_to(root) for root in allowed_roots):
                    raise OrchestratorError("ERR_PATH_NOT_ALLOWED", f"handoff_dir 不在允许的根目录内: {target}")
                sess, load_mode = engine.load_project(
                    target,
                    force_new_project=bool(body.get("force_new_project", False)),
                    auxiliary_mode=body.get("auxiliary_mode"),
                    strict_auxiliary=body.get("strict_auxiliary"),
                    engine_plugin_id=(str(body.get("engine_plugin_id") or "").strip() or None),
                )
                self._send_json(200, {"load_mode": load_mode, "session": sess.model_dump(mode="json")})
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/gates/(G[1-4])/decision", path)
            if m:
                sess = engine.apply_gate_decision(m.group(1), m.group(2), body)
                self._send_json(200, sess.model_dump(mode="json"))
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/change-requests/([^/]+)/outcome", path)
            if m:
                self._send_json(200, engine.record_delta_rfc_outcome(
                    m.group(1), m.group(2),
                    decision=str(body.get("decision") or "").strip().upper(),
                    new_spec_version=str(body.get("new_spec_version") or "").strip(),
                    actor=str(body.get("actor") or "").strip(),
                    reason=str(body.get("reason") or "").strip()))
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/change-requests", path)
            if m:
                if body.get("schema_version") == "change_request/v2":
                    self._send_json(200, engine.export_change_request_v2(m.group(1), body))
                    return
                raw_req_ids = body.get("impacted_req_ids")
                if raw_req_ids is None:
                    raw_req_ids = body.get("affected_req_ids")
                if raw_req_ids is None:
                    impacted_req_ids = []
                elif isinstance(raw_req_ids, list):
                    impacted_req_ids = [str(x) for x in raw_req_ids]
                else:
                    raise OrchestratorError("ERR_SCHEMA_INVALID", "impacted_req_ids/affected_req_ids 须为数组。")
                cr = engine.create_change_request(
                    m.group(1),
                    trigger_source=str(body.get("trigger_source") or "playtest_feedback"),
                    impacted_req_ids=impacted_req_ids,
                    problem_statement=str(body.get("problem_statement") or body.get("summary") or "变更请求"),
                    requested_delta=str(body.get("requested_delta") or body.get("summary") or "按反馈微调"),
                )
                self._send_json(200, {"change_request": cr.model_dump(mode="json")})
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/change-requests/v2", path)
            if m:
                self._send_json(200, engine.export_change_request_v2(m.group(1), body))
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/control/([a-z_]+)", path)
            if m:
                self._send_json(200, engine.control(m.group(1), m.group(2)))
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/control-jobs/([a-z_]+)", path)
            if m:
                job = engine.job_runner.submit(m.group(1), m.group(2), body)
                self._send_json(202, job)
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution/dispatch", path)
            if m:
                # Async by contract: enqueue on the engine job runner and return 202 + job_id.
                # Scenario authoring / dispatch can make slow LLM calls, so the HTTP request must
                # never execute it synchronously. Poll GET .../control-jobs/<job_id> for completion.
                job = engine.job_runner.submit(m.group(1), "dispatch", body)
                self._send_json(202, job)
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution/sync", path)
            if m:
                self._send_json(200, engine.sync_execution(m.group(1)))
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution/criteria-change-requests/([^/]+)/adjudicate", path)
            if m:
                self._send_json(200, engine.adjudicate_criteria_change(
                    m.group(1), m.group(2),
                    actor=str(body.get("actor") or "").strip(),
                    signature=str(body.get("signature") or ""),
                    decision=str(body.get("decision") or "").strip(),
                    reason=str(body.get("reason") or "").strip(),
                    request_sha256=str(body.get("request_sha256") or "").strip(),
                    expected_plan_sha256=str(body.get("expected_plan_sha256") or "").strip(),
                    expected_acceptance_basis_sha256=str(
                        body.get("expected_acceptance_basis_sha256") or "").strip(),
                    authorization_id=str(body.get("authorization_id") or "").strip(),
                    group_id=str(body.get("group_id") or "").strip(),
                    approval_mode=str(body.get("approval_mode") or "").strip(),
                    auto_approver=str(body.get("auto_approver") or "").strip(),
                ))
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution/criteria-change-requests/([^/]+)/reject", path)
            if m:
                self._send_json(200, engine.reject_criteria_change(
                    m.group(1), m.group(2), str(body.get("actor") or "").strip(),
                    str(body.get("reason") or "").strip()))
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution/criteria-change-requests/([^/]+)/withdraw", path)
            if m:
                self._send_json(200, engine.withdraw_criteria_change(
                    m.group(1), m.group(2),
                    actor=str(body.get("actor") or "").strip(),
                    signature=str(body.get("signature") or ""),
                    reason=str(body.get("reason") or "").strip(),
                    expected_plan_sha256=str(body.get("expected_plan_sha256") or "").strip(),
                    expected_acceptance_basis_sha256=str(
                        body.get("expected_acceptance_basis_sha256") or "").strip(),
                    authorization_id=str(body.get("authorization_id") or "").strip(),
                    group_id=str(body.get("group_id") or "").strip(),
                    approval_mode=str(body.get("approval_mode") or "").strip(),
                    auto_approver=str(body.get("auto_approver") or "").strip(),
                ))
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution/criteria-change-requests/([^/]+)/review", path)
            if m:
                review = body.get("review") if isinstance(body.get("review"), dict) else body
                self._send_json(200, engine.review_criteria_change(
                    m.group(1), m.group(2), review))
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution/receive", path)
            if m:
                gid = str(body.get("group_id") or "")
                if not gid:
                    raise OrchestratorError("ERR_SCHEMA_INVALID", "receive 缺少 group_id。")
                self._send_json(
                    200,
                    engine.receive_e8_package(
                        m.group(1),
                        gid,
                        delivery_payload=body.get("delivery_payload"),
                        artifacts=body.get("artifacts"),
                    ),
                )
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution/activate", path)
            if m:
                gid = str(body.get("group_id") or "")
                if not gid:
                    raise OrchestratorError("ERR_SCHEMA_INVALID", "activate 缺少 group_id。")
                self._send_json(
                    200,
                    engine.activate_milestone(
                        m.group(1),
                        gid,
                        integration_commit=body.get("integration_commit"),
                        integration_base=body.get("integration_base"),
                        actor=str(body.get("actor") or "human_director"),
                    ),
                )
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/qa-final", path)
            if m:
                self._send_json(200, engine.run_qa_final(m.group(1)))
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/descoping", path)
            if m:
                report = body.get("report") if isinstance(body.get("report"), dict) else body
                self._send_json(200, engine.request_descoping(m.group(1), report))
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/descoping/decide", path)
            if m:
                proposal_id = str(body.get("proposal_id") or "")
                if not proposal_id:
                    raise OrchestratorError("ERR_SCHEMA_INVALID", "decide 缺少 proposal_id。")
                task_ids = body.get("task_ids")
                if task_ids is not None and not isinstance(task_ids, list):
                    raise OrchestratorError("ERR_SCHEMA_INVALID", "task_ids 必须是数组。")
                self._send_json(
                    200,
                    engine.decide_descoping(
                        m.group(1),
                        proposal_id,
                        approve=bool(body.get("approve", True)),
                        task_ids=[str(t) for t in task_ids] if task_ids is not None else None,
                        reviewer=str(body.get("reviewer") or "human_director"),
                    ),
                )
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/checks/build-smoke", path)
            if m:
                res = engine.run_project_build_smoke(
                    m.group(1),
                    target_commit=body.get("target_commit"),
                    stage=str(body.get("stage") or "E8_RECEIPT"),
                    group_id=body.get("group_id"),
                    force_run=bool(body.get("force_run", False)),
                )
                self._send_json(200, res)
                return

            self._send_error_json(404, "ERR_NOT_FOUND", f"未找到编排器接口: {path}")
        except OrchestratorError as exc:
            if exc.code == "ERR_REQUEST_TOO_LARGE":
                status = 413
            elif exc.code == "ERR_PATH_NOT_ALLOWED":
                status = 403
            else:
                status = 404 if exc.code in ("ERR_PROJECT_NOT_FOUND", "ERR_TASK_NOT_FOUND", "ERR_JOB_NOT_FOUND") else 409 if exc.code in ("ERR_EXEC_CONFLICT", "ERR_JOB_CONFLICT") else 400
            self._send_error_json(status, exc.code, exc.message, exc.details)
        except Exception as exc:
            self._send_error_json(500, "ERR_INTERNAL", str(exc))
