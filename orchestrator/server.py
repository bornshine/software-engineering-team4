from __future__ import annotations

import json
import mimetypes
import queue
import re
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import count
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

from .engine import OrchestratorEngine
from .schemas import OrchestratorError

STATIC_MAP = {
    "/": "index.html",
    "/index.html": "index.html",
    "/styles.css": "styles.css",
    "/app.js": "app.js",
    "/execution.js": "execution.js",
    "/execution-checks.js": "execution-checks.js",
    "/screen/index.html": "screen.html",
    "/screen/screen.js": "screen.js",
    "/screen/styles.css": "styles.css",
}


def is_local_operator(handler) -> bool:
    host = handler.headers.get("Host", "")
    origin = handler.headers.get("Origin")
    try:
        local_host = urlparse(f"//{host}").hostname in {"localhost", "127.0.0.1", "::1"}
    except ValueError:
        return False
    return (handler.client_address[0] in {"127.0.0.1", "::1"} and local_host
            and (not origin or origin in {f"http://{host}", f"https://{host}"})
            and handler.headers.get("Sec-Fetch-Site") not in {"cross-site", "same-site"})


def _scan_handoff_root(
    root: Path,
    base_dir: Path,
    *,
    source: str,
    prefix: str,
) -> List[Dict[str, str]]:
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
    seen_paths: set[str] = set()
    live_root = handoff_root if handoff_root is not None else (base_dir / "handoff")
    for item in _scan_handoff_root(live_root, base_dir, source="deliberation", prefix="[讨论层产出] "):
        if item["path"] not in seen_paths:
            seen_paths.add(item["path"])
            out.append(item)
    fix_root = base_dir / "fixtures" / "handoff"
    for item in _scan_handoff_root(fix_root, base_dir, source="fixture", prefix="[内置夹具] "):
        if item["path"] not in seen_paths:
            seen_paths.add(item["path"])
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
        if length > 1024 * 1024:
            raise OrchestratorError("ERR_SCHEMA_INVALID", "JSON 请求超过大小上限。")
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
        if not fpath.exists():
            self._send_error_json(404, "ERR_NOT_FOUND", f"静态资源不存在: {fname}")
            return True
        data = fpath.read_bytes()
        ctype, _ = mimetypes.guess_type(fpath.name)
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", f"{ctype or 'text/plain'}; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
        return True

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        qs = parse_qs(parsed.query)
        engine: OrchestratorEngine = self.server.engine  # type: ignore[attr-defined]

        try:
            if path == "/screen/":
                self._handle_static("/screen/index.html")
                return
            if path == "/screen/api/projects":
                self._send_json(200, engine.list_execution_screen_projects())
                return
            m = re.fullmatch(r"/screen/api/projects/([^/]+)", path)
            if m:
                self._send_json(200, engine.get_execution_screen(m[1]))
                return
            m = re.fullmatch(r"/api/projects/([^/]+)/execution/ai-settings", path)
            if m:
                self._send_json(200, engine.execution_ai_settings(m[1]))
                return
            m = re.fullmatch(r"/api/projects/([^/]+)/execution/checks", path)
            if m:
                self._send_json(200, engine.get_execution_check_index(m[1]))
                return
            if self._handle_static(path):
                return

            if path == "/api/settings/workers":
                self._send_json(200, engine.get_worker_settings())
                return

            if path == "/api/projects":
                handoff_root = engine._resolve_root(engine.config.get("handoff_root", "handoff/"))
                self._send_json(
                    200,
                    {
                        "projects": engine.list_projects(),
                        "fixtures": discover_fixtures(engine.base_dir, handoff_root=handoff_root),
                        "mock_mode": engine.is_mock_mode(),
                        "concurrency": engine.config.get("concurrency", {}),
                    },
                )
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution(?:/(events)(/stream)?)?", path)
            if m:
                pid, events, stream = m.groups()
                if stream:
                    self._serve_execution_sse(pid, qs)
                elif events:
                    since = self._event_cursor(qs)
                    self._send_json(200, {"events": engine.execution.read_events(engine.get_session(pid), since)})
                else:
                    self._send_json(200, engine.get_execution(pid))
                return

            m = re.match(r"^/api/projects/([^/]+)/session$", path)
            if m:
                pid = m.group(1)
                sess = engine.get_session(pid)
                self._send_json(
                    200,
                    {
                        "session": sess.model_dump(mode="json"),
                        "mock_mode": engine.is_mock_mode(),
                        "concurrency": engine.config.get("concurrency", {}),
                        "events_tail": engine.store.read_events(pid, max(0, sess.last_event_seq - 60)),
                    },
                )
                return

            m = re.match(r"^/api/projects/([^/]+)/handoff-contract$", path)
            if m:
                pid = m.group(1)
                self._send_json(200, engine.get_execution_handoff_contract(pid))
                return

            m = re.match(r"^/api/projects/([^/]+)/baseline$", path)
            if m:
                pid = m.group(1)
                self._send_json(200, engine.get_project_baseline(pid))
                return

            m = re.match(r"^/api/projects/([^/]+)/checks/config$", path)
            if m:
                pid = m.group(1)
                persist = (qs.get("persist") or ["false"])[0].lower() in ("1", "true", "yes")
                self._send_json(200, engine.get_project_check_config(pid, persist=persist))
                return

            m = re.match(r"^/api/projects/([^/]+)/evidence$", path)
            if m:
                pid = m.group(1)
                self._send_json(200, engine.get_project_evidence(pid))
                return

            m = re.match(r"^/api/projects/([^/]+)/runtime-status$", path)
            if m:
                pid = m.group(1)
                self._send_json(200, engine.get_runtime_status(pid))
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/control-jobs", path)
            if m:
                pid = m.group(1)
                self._send_json(200, {"jobs": engine.job_runner.list_jobs(pid)})
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/control-jobs/([^/]+)", path)
            if m:
                pid, job_id = m.groups()
                self._send_json(200, {"job": engine.job_runner.get_job(pid, job_id)})
                return

            m = re.match(r"^/api/projects/([^/]+)/graph$", path)
            if m:
                pid = m.group(1)
                sess = engine.get_session(pid)
                self._send_json(
                    200,
                    {
                        "project_id": pid,
                        "spec_version": sess.spec_version,
                        "project_state": sess.project_state.value,
                        "tasks": [t.model_dump(mode="json") for t in sess.tasks.values()],
                        "edges": sess.edges,
                        "cpm": sess.cpm.model_dump(mode="json"),
                    },
                )
                return

            m = re.match(r"^/api/projects/([^/]+)/tasks/([^/]+)$", path)
            if m:
                pid, tid = m.group(1), m.group(2)
                self._send_json(200, engine.get_task_detail(pid, tid))
                return

            m = re.match(r"^/api/projects/([^/]+)/trace/([^/]+)$", path)
            if m:
                pid, tid = m.group(1), m.group(2)
                self._send_json(200, engine.build_task_trace(pid, tid))
                return

            m = re.match(r"^/api/projects/([^/]+)/events$", path)
            if m:
                pid = m.group(1)
                since = int((qs.get("since_seq") or ["0"])[0])
                self._send_json(200, {"events": engine.store.read_events(pid, since)})
                return

            m = re.match(r"^/api/projects/([^/]+)/events/stream$", path)
            if m:
                pid = m.group(1)
                self._serve_sse(pid, qs)
                return

            self._send_error_json(404, "ERR_NOT_FOUND", f"未找到路由: {path}")
        except OrchestratorError as exc:
            status = 404 if exc.code in ("ERR_PROJECT_NOT_FOUND", "ERR_TASK_NOT_FOUND", "ERR_JOB_NOT_FOUND") else 400
            self._send_error_json(status, exc.code, exc.message, exc.details)
        except Exception as exc:
            self._send_error_json(500, "ERR_INTERNAL", str(exc))

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        engine: OrchestratorEngine = self.server.engine  # type: ignore[attr-defined]

        try:
            if path == "/screen" or path.startswith("/screen/"):
                self._send_error_json(405, "ERR_READ_ONLY", "执行大屏为只读入口。")
                return
            body = self._read_json_body()

            m = re.fullmatch(r"/api/projects/([^/]+)/execution/ai-settings(/test)?", path)
            if m:
                if not is_local_operator(self) or self.headers.get_content_type() != "application/json":
                    self._send_error_json(403, "ERR_EXEC_AI_LOCAL", "请在本机同源工作台操作执行 AI 配置。")
                    return
                try:
                    result = engine.test_execution_ai_connection(m[1], body) if m[2] else engine.execution_ai_settings(m[1], body)
                    self._send_json(200, result)
                except OrchestratorError as exc:
                    if exc.code != "ERR_EXEC_CONFLICT":
                        raise
                    self._send_error_json(409, exc.code, exc.message, exc.details)
                return

            if path == "/api/settings/workers":
                self._send_json(200, engine.update_worker_settings(body))
                return

            if path == "/api/settings/workers/test":
                self._send_json(200, engine.test_worker_connection(body))
                return

            if path == "/api/projects/load":
                raw_dir = str(body.get("handoff_dir", "")).strip()
                if not raw_dir:
                    raise OrchestratorError("ERR_SCHEMA_INVALID", "缺少 handoff_dir 参数。")
                cand = Path(raw_dir)
                target = cand if cand.is_absolute() else (engine.base_dir / cand)
                sess, mode = engine.load_project(
                    target,
                    force_new_project=bool(body.get("force_new_project", False)),
                    auxiliary_mode=body.get("auxiliary_mode"),
                )
                self._send_json(200, {"load_mode": mode, "session": sess.model_dump(mode="json")})
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution/([a-z]+)", path)
            if m:
                try:
                    result = engine.apply_execution_command(*m.groups(), body, allow_live=is_local_operator(self)
                                                            and self.headers.get_content_type() == "application/json")
                except OrchestratorError as exc:
                    if exc.code != "ERR_EXEC_CONFLICT":
                        raise
                    self._send_error_json(409, exc.code, exc.message, exc.details)
                else:
                    self._send_json(200, result)
                return

            m = re.match(r"^/api/projects/([^/]+)/gates/([^/]+)/decision$", path)
            if m:
                pid, gid = m.group(1), m.group(2)
                sess = engine.apply_gate_decision(
                    pid,
                    gid,
                    str(body.get("option", "")),
                    target=body.get("target"),
                    note=str(body.get("note", "")),
                    decided_by=str(body.get("decided_by", "human_director")),
                    payload=body.get("payload") or {},
                )
                self._send_json(200, {"session": sess.model_dump(mode="json")})
                return

            m = re.match(r"^/api/projects/([^/]+)/change-requests$", path)
            if m:
                pid = m.group(1)
                cr = engine.create_change_request(
                    pid,
                    trigger_source=str(body.get("trigger_source", "playtest_feedback")),
                    impacted_req_ids=list(body.get("impacted_req_ids", [])),
                    problem_statement=str(body.get("problem_statement", "")),
                    requested_delta=str(body.get("requested_delta", "")),
                )
                self._send_json(200, {"change_request": cr.model_dump(mode="json")})
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/control-jobs/([a-z_]+)", path)
            if m:
                pid, action = m.groups()
                try:
                    job = engine.job_runner.submit(pid, action, body)
                except OrchestratorError as exc:
                    if exc.code in ("ERR_JOB_CONFLICT", "ERR_EXEC_CONFLICT"):
                        self._send_error_json(409, exc.code, exc.message, exc.details)
                        return
                    raise
                self._send_json(202, {"job": job})
                return

            m = re.match(r"^/api/projects/([^/]+)/control/([^/]+)$", path)
            if m:
                pid, action = m.group(1), m.group(2)
                res = engine.control(pid, action)
                self._send_json(200, res)
                return

            m = re.match(r"^/api/projects/([^/]+)/wave$", path)
            if m:
                pid = m.group(1)
                dispatched = engine.run_wave(pid)
                sess = engine.get_session(pid)
                self._send_json(200, {"dispatched": dispatched, "session": sess.model_dump(mode="json")})
                return

            m = re.match(r"^/api/projects/([^/]+)/checks/build-smoke$", path)
            if m:
                pid = m.group(1)
                res = engine.run_project_build_smoke(
                    pid,
                    target_commit=body.get("target_commit"),
                    stage=str(body.get("stage") or "E8_RECEIPT"),
                    group_id=body.get("group_id"),
                    force_run=bool(body.get("force_run", False)),
                )
                self._send_json(200, res)
                return

            m = re.match(r"^/api/projects/([^/]+)/demo/inject$", path)
            if m:
                pid = m.group(1)
                tid = str(body.get("task_id", ""))
                faults = list(body.get("faults", []))
                sess = engine.inject_demo_fault(pid, tid, faults)
                self._send_json(200, {"demo_faults": sess.demo_faults})
                return

            self._send_error_json(404, "ERR_NOT_FOUND", f"未找到路由: {path}")
        except OrchestratorError as exc:
            status = 404 if exc.code in ("ERR_PROJECT_NOT_FOUND", "ERR_TASK_NOT_FOUND", "ERR_JOB_NOT_FOUND") else 400
            self._send_error_json(status, exc.code, exc.message, exc.details)
        except Exception as exc:
            self._send_error_json(500, "ERR_INTERNAL", str(exc))

    def _event_cursor(self, qs: Dict[str, List[str]]) -> int:
        value = self.headers.get("Last-Event-ID") or (qs.get("since_seq") or ["0"])[0]
        if not value.isascii() or not value.isdigit() or len(value) > 18:
            raise OrchestratorError("ERR_SCHEMA_INVALID", "事件游标无效。")
        return int(value)

    def _serve_execution_sse(self, project_id: str, qs: Dict[str, List[str]]) -> None:
        engine: OrchestratorEngine = self.server.engine  # type: ignore[attr-defined]
        session = engine.get_session(project_id)
        cursor = self._event_cursor(qs)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

        try:
            for tick in count():
                events = engine.execution.read_events(session, cursor)
                for event in events:
                    cursor = event["seq"]
                    data = json.dumps(event, ensure_ascii=False)
                    self.wfile.write(f"id: {cursor}\nevent: execution\ndata: {data}\n\n".encode("utf-8"))
                if not events and tick % 10 == 0:
                    self.wfile.write(b": keepalive\n\n")
                self.wfile.flush()
                time.sleep(1)
        except (ConnectionError, OSError):
            pass

    def _serve_sse(self, project_id: str, qs: Dict[str, List[str]]) -> None:
        engine: OrchestratorEngine = self.server.engine  # type: ignore[attr-defined]
        engine.get_session(project_id)

        last_hdr = self.headers.get("Last-Event-ID")
        since_seq = int(last_hdr) if last_hdr and last_hdr.isdigit() else int((qs.get("since_seq") or ["0"])[0])

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        q: queue.Queue[Dict[str, Any]] = queue.Queue()

        def _on_evt(evt: Dict[str, Any]) -> None:
            if evt.get("project_id") == project_id:
                q.put(evt)

        engine.subscribe_sse(_on_evt)
        try:
            for hist in engine.store.read_events(project_id, since_seq):
                chunk = f"id: {hist['seq']}\nevent: {hist['event_type']}\ndata: {json.dumps(hist, ensure_ascii=False)}\n\n"
                self.wfile.write(chunk.encode("utf-8"))
                since_seq = max(since_seq, int(hist["seq"]))
            self.wfile.flush()

            while True:
                try:
                    evt = q.get(timeout=15.0)
                    if int(evt.get("seq", 0)) <= since_seq:
                        continue
                    since_seq = int(evt["seq"])
                    chunk = f"id: {evt['seq']}\nevent: {evt['event_type']}\ndata: {json.dumps(evt, ensure_ascii=False)}\n\n"
                    self.wfile.write(chunk.encode("utf-8"))
                    self.wfile.flush()
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
        except Exception:
            pass
        finally:
            engine.unsubscribe_sse(_on_evt)
