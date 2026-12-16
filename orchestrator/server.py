"""Pure L2 Orchestrator HTTP REST & SSE Control Plane Server (zero L3 item-level routes)."""

from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import count
import json
import mimetypes
from pathlib import Path
import queue
import re
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse, urlsplit

from se_contracts.schemas import OrchestratorError

from .engine import OrchestratorEngine

LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
STATIC_MAP = {
    "/": "index.html",
    "/index.html": "index.html",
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
                out.append(
                    {
                        "label": f"{prefix}{proj_dir.name} ({ver_dir.name})",
                        "project_id": proj_dir.name,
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
        self._send_json(code, {"error_code": err_code, "message": message, "details": details or {}})

    def _read_json_body(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length).decode("utf-8")
        if not raw.strip():
            return {}
        try:
            obj = json.loads(raw)
            return obj if isinstance(obj, dict) else {}
        except Exception as exc:
            raise OrchestratorError("ERR_SCHEMA_INVALID", f"请求体 JSON 解析失败: {exc}") from exc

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
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        q: queue.Queue[Dict[str, Any]] = queue.Queue()

        def _on_ev(ev: Dict[str, Any]) -> None:
            if ev.get("project_id") == project_id:
                q.put(ev)

        engine.subscribe_sse(_on_ev)
        try:
            for old in engine.store.read_events(project_id, since_seq=since_seq):
                chunk = f"id: {old.get('seq', 0)}\nevent: {old.get('event_type', 'message')}\ndata: {json.dumps(old, ensure_ascii=False)}\n\n"
                self.wfile.write(chunk.encode("utf-8"))
            self.wfile.flush()
            while True:
                try:
                    ev = q.get(timeout=15.0)
                    chunk = f"id: {ev.get('seq', 0)}\nevent: {ev.get('event_type', 'message')}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"
                    self.wfile.write(chunk.encode("utf-8"))
                except queue.Empty:
                    self.wfile.write(b": heartbeat\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            engine.unsubscribe_sse(_on_ev)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        qs = parse_qs(parsed.query)
        engine: OrchestratorEngine = self.server.engine  # type: ignore[attr-defined]

        try:
            if path == "/api/health":
                self._send_json(200, {"ok": True, "layer": "orchestrator_control_plane", "channel_mode": engine.channel.mode})
                return
            if self._handle_static(path):
                return

            if path == "/api/settings/qa-model":
                self._send_json(200, engine.get_qa_model_settings())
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

            m = re.fullmatch(r"/api/projects/([^/]+)/handoff-contract", path)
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
                since = int((qs.get("since_seq") or ["0"])[0])
                self._send_json(200, {"events": engine.store.read_events(m.group(1), since_seq=since)})
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/events/stream", path)
            if m:
                last_id = self.headers.get("Last-Event-ID") or (qs.get("since_seq") or ["0"])[0]
                self._stream_events(m.group(1), engine, int(last_id or 0))
                return

            self._send_error_json(404, "ERR_NOT_FOUND", f"未找到编排器接口: {path}")
        except OrchestratorError as exc:
            status = 404 if exc.code in ("ERR_PROJECT_NOT_FOUND", "ERR_TASK_NOT_FOUND", "ERR_JOB_NOT_FOUND") else 409 if exc.code in ("ERR_EXEC_CONFLICT", "ERR_JOB_CONFLICT") else 400
            self._send_error_json(status, exc.code, exc.message, exc.details)
        except Exception as exc:
            self._send_error_json(500, "ERR_INTERNAL", str(exc))

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        engine: OrchestratorEngine = self.server.engine  # type: ignore[attr-defined]

        try:
            body = self._read_json_body()

            if path == "/api/settings/qa-model":
                self._send_json(200, engine.update_qa_model_settings(body))
                return
            if path == "/api/settings/qa-model/test":
                self._send_json(200, engine.test_qa_model_connection(body))
                return

            if path == "/api/projects/load":
                hdir = body.get("handoff_dir")
                if not hdir:
                    raise OrchestratorError("ERR_SCHEMA_INVALID", "缺少 handoff_dir 参数。")
                target = Path(str(hdir))
                if not target.is_absolute():
                    target = (engine.base_dir / target).resolve()
                sess, load_mode = engine.load_project(
                    target,
                    force_new_project=bool(body.get("force_new_project", False)),
                    auxiliary_mode=body.get("auxiliary_mode"),
                    strict_auxiliary=body.get("strict_auxiliary"),
                )
                self._send_json(200, {"load_mode": load_mode, "session": sess.model_dump(mode="json")})
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/gates/(G[1-4])/decision", path)
            if m:
                sess = engine.apply_gate_decision(m.group(1), m.group(2), body)
                self._send_json(200, sess.model_dump(mode="json"))
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/change-requests", path)
            if m:
                cr = engine.create_change_request(
                    m.group(1),
                    trigger_source=str(body.get("trigger_source") or "playtest_feedback"),
                    impacted_req_ids=list(body.get("impacted_req_ids") or body.get("affected_req_ids") or []),
                    problem_statement=str(body.get("problem_statement") or body.get("summary") or "变更请求"),
                    requested_delta=str(body.get("requested_delta") or body.get("summary") or "按反馈微调"),
                )
                self._send_json(200, {"change_request": cr.model_dump(mode="json")})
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
                self._send_json(200, engine.dispatch_ready_groups(m.group(1), group_id=body.get("group_id")))
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution/sync", path)
            if m:
                self._send_json(200, engine.sync_execution(m.group(1)))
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
            status = 404 if exc.code in ("ERR_PROJECT_NOT_FOUND", "ERR_TASK_NOT_FOUND", "ERR_JOB_NOT_FOUND") else 409 if exc.code in ("ERR_EXEC_CONFLICT", "ERR_JOB_CONFLICT") else 400
            self._send_error_json(status, exc.code, exc.message, exc.details)
        except Exception as exc:
            self._send_error_json(500, "ERR_INTERNAL", str(exc))
