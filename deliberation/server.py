from __future__ import annotations

import json
import mimetypes
import queue
import re
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.parse import unquote, urlparse

from se_contracts.schemas import SAFE_IDENTIFIER_RE
from se_contracts.error_catalog import error_payload_fields, list_error_catalog

from .engine import DeliberationEngine
from .schemas import DeliberationError, DeltaRfcInput, Step0FormInput

_MAX_REQUEST_BODY_BYTES = 16 * 1024 * 1024
_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}

STATIC_FILES = {
    "/": "index.html",
    "/index.html": "index.html",
    "/styles.css": "styles.css",
    "/app.js": "app.js",
}


def _is_local_operator(handler: BaseHTTPRequestHandler) -> bool:
    client = handler.client_address[0] if handler.client_address else ""
    if client not in _LOCAL_HOSTS:
        return False
    origin = handler.headers.get("Origin")
    if origin:
        from urllib.parse import urlsplit

        parsed = urlsplit(origin)
        if parsed.scheme != "http" or parsed.hostname not in _LOCAL_HOSTS:
            return False
    return True


class DeliberationHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: Tuple[str, int], engine: DeliberationEngine, frontend_dir: Path) -> None:
        self.engine = engine
        self.frontend_dir = frontend_dir.resolve()
        super().__init__(server_address, DeliberationRequestHandler)


class DeliberationRequestHandler(BaseHTTPRequestHandler):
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
        payload = {"error_code": err_code, "message": message, "details": details or {}}
        payload.update(error_payload_fields(err_code, message, details or {}))
        self._send_json(code, payload)

    def _read_json(self) -> Dict[str, Any]:
        raw_cl = str(self.headers.get("Content-Length", "") or "").strip()
        if not raw_cl:
            length = 0
        else:
            try:
                length = int(raw_cl)
            except (TypeError, ValueError) as exc:
                raise DeliberationError(
                    "ERR_BAD_CONTENT_LENGTH",
                    "Content-Length 非法。",
                    {"http_status": 400},
                ) from exc
        if length < 0:
            raise DeliberationError(
                "ERR_BAD_CONTENT_LENGTH",
                "Content-Length 不能为负数。",
                {"http_status": 400},
            )
        if length > _MAX_REQUEST_BODY_BYTES:
            raise DeliberationError(
                "ERR_PAYLOAD_TOO_LARGE",
                f"请求体超过上限（{_MAX_REQUEST_BODY_BYTES // (1024 * 1024)} MiB）。",
                {"http_status": 413},
            )
        if length == 0:
            return {}
        raw = self.rfile.read(length).decode("utf-8")
        if not raw.strip():
            return {}
        try:
            obj = json.loads(raw)
            return obj if isinstance(obj, dict) else {}
        except Exception as exc:
            raise DeliberationError("ERR_BAD_JSON", f"JSON 解析失败: {exc}") from exc

    def _decode_validated_path(self, raw_path: str) -> str:
        """URL 解码后显式拒绝反斜杠、'..'、绝对路径/盘符、控制字符与非法项目 ID。"""
        path = unquote(raw_path)
        if not path.startswith("/"):
            raise DeliberationError("ERR_INVALID_PATH", "非法请求路径。", {"path": path})
        if "\\" in path or any(ord(ch) < 32 for ch in path):
            raise DeliberationError(
                "ERR_INVALID_PATH",
                "请求路径包含反斜杠或控制字符，已拒绝。",
                {"path": path},
            )
        for segment in path.split("/"):
            if segment in (".", "..") or ":" in segment:
                raise DeliberationError(
                    "ERR_INVALID_PATH",
                    "请求路径包含路径穿越片段或盘符，已拒绝。",
                    {"path": path},
                )
        if path.startswith("/api/projects/"):
            rest = path[len("/api/projects/"):]
            if rest:
                project_id = rest.split("/", 1)[0]
                if not SAFE_IDENTIFIER_RE.fullmatch(project_id) or ".." in project_id:
                    raise DeliberationError(
                        "ERR_INVALID_PROJECT_ID",
                        "项目 ID 非法，已拒绝。",
                        {"project_id": project_id},
                    )
        return path

    def _serve_static(self, path: str) -> bool:
        if path == "/favicon.ico":
            self.send_response(HTTPStatus.NO_CONTENT)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return True
        fname = STATIC_FILES.get(path)
        if not fname:
            return False
        fpath = self.server.frontend_dir / fname  # type: ignore[attr-defined]
        if not fpath.exists():
            self._send_error_json(404, "ERR_NOT_FOUND", f"静态文件不存在: {fname}")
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

    def _handle_sse(self, project_id: str) -> None:
        engine: DeliberationEngine = self.server.engine  # type: ignore[attr-defined]
        last_id = int(self.headers.get("Last-Event-ID", "0") or 0)
        self.close_connection = True
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

        q = engine.store.subscribe(project_id)
        try:
            for ev in engine.store.read_events(project_id, after_seq=last_id):
                chunk = f"id: {ev['seq']}\nevent: {ev['event_type']}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"
                self.wfile.write(chunk.encode("utf-8"))
            self.wfile.flush()
            while True:
                try:
                    ev = q.get(timeout=15)
                    chunk = f"id: {ev['seq']}\nevent: {ev['event_type']}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"
                    self.wfile.write(chunk.encode("utf-8"))
                    self.wfile.flush()
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
        except Exception:
            pass
        finally:
            engine.store.unsubscribe(project_id, q)

    def _handle_live_sse(self, channel: str) -> None:
        engine: DeliberationEngine = self.server.engine  # type: ignore[attr-defined]
        self.close_connection = True
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

        q = engine.store.subscribe_live(channel)
        try:
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            while True:
                try:
                    msg = q.get(timeout=15)
                    chunk = f"event: {msg.get('kind', 'message')}\ndata: {json.dumps(msg, ensure_ascii=False)}\n\n"
                    self.wfile.write(chunk.encode("utf-8"))
                    self.wfile.flush()
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
        except Exception:
            pass
        finally:
            engine.store.unsubscribe_live(channel, q)

    def _session_response(self, engine: DeliberationEngine, project_id: str) -> Dict[str, Any]:
        from .design_boards import build_design_boards
        from .plain_language import build_reader_payload

        sess = engine.get_session(project_id)
        return {
            "session": sess.model_dump(mode="json"),
            "director_review": engine.step5_get_review(project_id),
            "reader": build_reader_payload(sess),
            "design_boards": build_design_boards(sess),
        }

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        engine: DeliberationEngine = self.server.engine  # type: ignore[attr-defined]

        try:
            path = self._decode_validated_path(parsed.path)
            m_pid = re.match(r"^/api/projects/([^/]+)", path)
            if m_pid and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", m_pid.group(1)):
                self._send_error_json(400, "ERR_PROJECT_ID_INVALID", "非法 project_id（仅允许字母数字、下划线和连字符）。")
                return
            if self._serve_static(path):
                return
            if path == "/api/live/stream":
                from urllib.parse import parse_qs

                qs = parse_qs(parsed.query)
                channel = (qs.get("channel") or ["default"])[0]
                self._handle_live_sse(channel)
                return
            if path == "/api/meta":
                self._send_json(200, engine.get_meta())
                return
            if path == "/api/error-catalog":
                self._send_json(200, list_error_catalog())
                return
            if path == "/api/settings/agents":
                self._send_json(200, engine.get_agent_settings())
                return
            if path == "/api/settings/orchestrator-workers":
                self._send_json(200, engine.get_orchestrator_worker_settings())
                return
            if path == "/api/settings/model-pool":
                from urllib.parse import parse_qs
                qs = parse_qs(parsed.query)
                do_refresh = (qs.get("refresh") or ["0"])[0] in ("1", "true", "yes")
                self._send_json(200, engine.get_model_pool(refresh=do_refresh))
                return
            if path == "/api/settings/model-library":
                self._send_json(200, engine.get_model_library())
                return
            if path == "/api/projects":
                self._send_json(200, {"projects": engine.list_projects()})
                return

            m = re.match(r"^/api/projects/([^/]+)$", path)
            if m:
                resp_payload = self._session_response(engine, m.group(1))
                engine.warm_step1_prefetch(m.group(1))
                self._send_json(200, resp_payload)
                return

            m = re.match(r"^/api/projects/([^/]+)/events$", path)
            if m:
                self._send_json(200, {"events": engine.store.read_events(m.group(1))})
                return

            m = re.match(r"^/api/projects/([^/]+)/discussion$", path)
            if m:
                self._send_json(200, {"messages": engine.get_discussion_history(m.group(1))})
                return

            m = re.match(r"^/api/projects/([^/]+)/events/stream$", path)
            if m:
                self._handle_sse(m.group(1))
                return

            m = re.match(r"^/api/projects/([^/]+)/step3/progress$", path)
            if m:
                self._send_json(200, engine.get_step3_progress(m.group(1)))
                return

            m = re.match(r"^/api/projects/([^/]+)/handoff-files$", path)
            if m:
                self._send_json(200, {"files": engine.list_handoff_files(m.group(1))})
                return

            self._send_error_json(404, "ERR_NOT_FOUND", f"未知路径: {path}")
        except DeliberationError as exc:
            status_code = int(exc.details.get("http_status", 400)) if isinstance(exc.details, dict) else 400
            self._send_error_json(status_code, exc.code, exc.message, exc.details)
        except Exception as exc:
            self._send_error_json(500, "ERR_INTERNAL", str(exc))

    def do_DELETE(self) -> None:
        parsed = urlparse(self.path)
        engine: DeliberationEngine = self.server.engine  # type: ignore[attr-defined]
        try:
            if not _is_local_operator(self):
                self._send_error_json(403, "ERR_FORBIDDEN", "仅允许本机同源请求删除项目。")
                return
            path = unquote(parsed.path)
            m = re.fullmatch(r"/api/projects/(.+)", path)
            if not m:
                self._send_error_json(404, "ERR_NOT_FOUND", f"未知路径: {path}")
                return
            project_id = m.group(1)
            if "\\" in project_id or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", project_id) or ".." in project_id:
                self._send_error_json(400, "ERR_SCHEMA_INVALID", f"非法 project_id: {project_id!r}")
                return
            self._send_json(200, engine.delete_project(project_id))
        except DeliberationError as exc:
            status = 400
            if exc.code == "ERR_PROJECT_NOT_FOUND":
                status = 404
            elif exc.code == "ERR_EXEC_CONFLICT":
                status = 409
            elif exc.code == "ERR_FORBIDDEN":
                status = 403
            self._send_error_json(status, exc.code, exc.message, exc.details)
        except Exception as exc:
            self._send_error_json(500, "ERR_INTERNAL", str(exc))

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        engine: DeliberationEngine = self.server.engine  # type: ignore[attr-defined]

        try:
            path = self._decode_validated_path(parsed.path)
            m_pid = re.match(r"^/api/projects/([^/]+)", path)
            if m_pid and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", m_pid.group(1)):
                self._send_error_json(400, "ERR_PROJECT_ID_INVALID", "非法 project_id（仅允许字母数字、下划线和连字符）。")
                return
            body = self._read_json()
            stream_id = (self.headers.get("X-Stream-Id") or "").strip() or None

            if path == "/api/settings/agents":
                updated = engine.update_agent_settings(body)
                self._send_json(200, updated)
                return

            if path == "/api/settings/agents/test":
                result = engine.test_agent_connection(body)
                self._send_json(200, result)
                return

            if path == "/api/settings/orchestrator-workers":
                self._send_json(200, engine.update_orchestrator_worker_settings(body))
                return

            if path == "/api/settings/orchestrator-workers/test":
                self._send_json(200, engine.test_orchestrator_worker_connection(body))
                return

            if path == "/api/settings/model-pool/apply":
                self._send_json(200, engine.apply_model_pool(body))
                return

            if path in ("/api/settings/model-pool/sync-gateway", "/api/settings/model-pool/refresh"):
                self._send_json(200, engine.refresh_model_pool(body))
                return

            if path == "/api/settings/model-library":
                self._send_json(200, engine.update_model_library(body))
                return

            if path == "/api/settings/model-library/apply":
                if (
                    body.get("preset_id")
                    or body.get("slots")
                    or body.get("active_preset")
                    or "visual_craft" in body
                    or body.get("clear_visual_craft")
                ):
                    engine.update_model_library(
                        {
                            k: v
                            for k, v in body.items()
                            if k in ("preset_id", "active_preset", "slots", "visual_craft", "clear_visual_craft")
                        }
                    )
                applied = engine.apply_model_library(
                    layers=body.get("layers"),
                    force_mock=body.get("force_mock"),
                )
                self._send_json(200, {"library": engine.get_model_library(), "applied": applied})
                return

            if path == "/api/projects":
                form = Step0FormInput.model_validate(body)
                sess = engine.create_project(form, stream_id=stream_id)
                self._send_json(200, self._session_response(engine, sess.project_id))
                return

            m = re.match(r"^/api/projects/([^/]+)/step1/switch-pillar$", path)
            if m:
                sess = engine.step1_switch_pillar(m.group(1), pillar=body.get("pillar", "gameplay"))
                self._send_json(200, self._session_response(engine, sess.project_id))
                return

            m = re.match(r"^/api/projects/([^/]+)/step1/tray/add$", path)
            if m:
                sess = engine.step1_tray_add(
                    m.group(1),
                    card_id=str(body.get("card_id", "")),
                    deal_next=bool(body.get("deal_next", False)),
                )
                self._send_json(200, self._session_response(engine, sess.project_id))
                return

            m = re.match(r"^/api/projects/([^/]+)/step1/tray/remove$", path)
            if m:
                sess = engine.step1_tray_remove(m.group(1), card_id=str(body.get("card_id", "")))
                self._send_json(200, self._session_response(engine, sess.project_id))
                return

            m = re.match(r"^/api/projects/([^/]+)/step1/tray/fuse$", path)
            if m:
                sess, res = engine.step1_tray_fuse(
                    m.group(1),
                    card_ids=[str(x) for x in body.get("card_ids", [])],
                    primary_card_id=body.get("primary_card_id") or None,
                    stream_id=stream_id,
                )
                resp = self._session_response(engine, sess.project_id)
                resp["fusion_result"] = res.model_dump(mode="json")
                self._send_json(200, resp)
                return

            m = re.match(r"^/api/projects/([^/]+)/step1/tray/commit$", path)
            if m:
                sess = engine.step1_tray_commit(
                    m.group(1),
                    card_ids=[str(x) for x in body.get("card_ids", [])],
                    next_pillar=body.get("next_pillar") or None,
                    primary_card_id=body.get("primary_card_id") or None,
                    stream_id=stream_id,
                )
                self._send_json(200, self._session_response(engine, sess.project_id))
                return

            m = re.match(r"^/api/projects/([^/]+)/step1/reroll$", path)
            if m:
                sess = engine.step1_reroll(m.group(1), stream_id=stream_id)
                self._send_json(200, self._session_response(engine, sess.project_id))
                return

            m = re.match(r"^/api/projects/([^/]+)/step1/unlock-pillar$", path)
            if m:
                sess = engine.step1_unlock_pillar(
                    m.group(1),
                    target_index=int(body.get("target_index", 0)),
                )
                self._send_json(200, self._session_response(engine, sess.project_id))
                return

            m = re.match(r"^/api/projects/([^/]+)/step1/unlock-pillar1$", path)
            if m:
                sess = engine.step1_unlock_pillar1(m.group(1))
                self._send_json(200, self._session_response(engine, sess.project_id))
                return

            m = re.match(r"^/api/projects/([^/]+)/step1/fuse$", path)
            if m:
                sess, res = engine.step1_check_fusion(
                    m.group(1),
                    main_card_id=str(body.get("main_card_id", "")),
                    sub_card_ids=[str(x) for x in body.get("sub_card_ids", [])],
                )
                resp = self._session_response(engine, sess.project_id)
                resp["fusion_result"] = res.model_dump(mode="json")
                self._send_json(200, resp)
                return

            m = re.match(r"^/api/projects/([^/]+)/step1/confirm$", path)
            if m:
                sess = engine.step1_confirm_pillar(
                    m.group(1),
                    confirmed_constraints=body.get("confirmed_constraints"),
                )
                self._send_json(200, self._session_response(engine, sess.project_id))
                return

            m = re.match(r"^/api/projects/([^/]+)/step2/pile-a$", path)
            if m:
                sess = engine.step2_decide_pile_a(
                    m.group(1),
                    proposal_id=str(body.get("proposal_id", "")),
                    action=str(body.get("action", "ACCEPT")),
                    lead_note=str(body.get("lead_note", "")),
                )
                self._send_json(200, self._session_response(engine, sess.project_id))
                return

            m = re.match(r"^/api/projects/([^/]+)/alignment$", path)
            if m:
                sess = engine.step2_set_pitch_alignment(
                    m.group(1),
                    action=str(body.get("action", "confirm")),
                    feedback=str(body.get("feedback", "")),
                )
                self._send_json(200, self._session_response(engine, sess.project_id))
                return

            m = re.match(r"^/api/projects/([^/]+)/human-notes$", path)
            if m:
                sess = engine.add_human_note(
                    m.group(1),
                    text=str(body.get("text", "")),
                    target=str(body.get("target", "general")),
                )
                self._send_json(200, self._session_response(engine, sess.project_id))
                return

            m = re.match(r"^/api/projects/([^/]+)/human-notes/([^/]+)/delete$", path)
            if m:
                sess = engine.delete_human_note(m.group(1), m.group(2))
                self._send_json(200, self._session_response(engine, sess.project_id))
                return

            m = re.match(r"^/api/projects/([^/]+)/step2/retry-draft$", path)
            if m:
                sess = engine.step2_retry_draft(m.group(1), stream_id=stream_id)
                self._send_json(200, self._session_response(engine, sess.project_id))
                return

            m = re.match(r"^/api/projects/([^/]+)/step2/retry-review$", path)
            if m:
                role = str(body.get("reviewer_role") or body.get("role") or "")
                sess = engine.step2_retry_reviewer(m.group(1), reviewer_role=role, stream_id=stream_id)
                self._send_json(200, self._session_response(engine, sess.project_id))
                return

            m = re.match(r"^/api/projects/([^/]+)/step2/pile-b$", path)
            if m:
                sess = engine.step2_resolve_pile_b(
                    m.group(1),
                    conflict_id=str(body.get("conflict_id", "")),
                    preferred_exit=str(body.get("preferred_exit", "COMPROMISE_THIRD_WAY")),
                    human_choice=body.get("human_choice"),
                    direct_side=body.get("direct_side"),
                    custom_decision=body.get("custom_decision"),
                    stream_id=stream_id,
                )
                self._send_json(200, self._session_response(engine, sess.project_id))
                return

            m = re.match(r"^/api/projects/([^/]+)/step2/merge$", path)
            if m:
                sess = engine.step2_merge_and_verify(m.group(1), stream_id=stream_id)
                self._send_json(200, self._session_response(engine, sess.project_id))
                return

            m = re.match(r"^/api/projects/([^/]+)/step3/fill$", path)
            if m:
                if bool(body.get("async")):
                    prog = engine.start_step3_tree_fill_async(m.group(1), stream_id=stream_id)
                    self._send_json(202, {"accepted": True, "progress": prog})
                else:
                    sess = engine.step3_run_tree_fill(m.group(1), stream_id=stream_id)
                    self._send_json(200, self._session_response(engine, sess.project_id))
                return

            m = re.match(r"^/api/projects/([^/]+)/step4/audit$", path)
            if m:
                sess, report = engine.step4_run_audit(m.group(1), stream_id=stream_id)
                resp = self._session_response(engine, sess.project_id)
                resp["audit_report"] = report.model_dump(mode="json")
                self._send_json(200, resp)
                return

            m = re.match(r"^/api/projects/([^/]+)/step4/auto-fix$", path)
            if m:
                sess, report = engine.step4_auto_fix(m.group(1), stream_id=stream_id)
                resp = self._session_response(engine, sess.project_id)
                resp["audit_report"] = report.model_dump(mode="json")
                self._send_json(200, resp)
                return

            m = re.match(r"^/api/projects/([^/]+)/step4/patch$", path)
            if m:
                sess, report = engine.step4_patch_node(
                    m.group(1),
                    tree_path=str(body.get("tree_path", "")),
                    field_updates=dict(body.get("field_updates", {})),
                )
                resp = self._session_response(engine, sess.project_id)
                resp["audit_report"] = report.model_dump(mode="json")
                self._send_json(200, resp)
                return

            m = re.match(r"^/api/projects/([^/]+)/step5/adopt-spark$", path)
            if m:
                sess = engine.step5_toggle_spark(
                    m.group(1),
                    idea_id=str(body.get("idea_id", "")),
                    adopted=bool(body.get("adopted", True)),
                )
                self._send_json(200, self._session_response(engine, sess.project_id))
                return

            m = re.match(r"^/api/projects/([^/]+)/step5/freeze$", path)
            if m:
                sess, out_dir, sha = engine.step5_freeze_handoff(
                    m.group(1),
                    approved_by=str(body.get("approved_by", "human_director")),
                    note=str(body.get("note", "")),
                )
                resp = self._session_response(engine, sess.project_id)
                resp["handoff_dir"] = out_dir.as_posix()
                resp["canonical_sha256"] = sha
                self._send_json(200, resp)
                return

            m = re.match(r"^/api/projects/([^/]+)/delta-rfc$", path)
            if m:
                payload = dict(body)
                payload["project_id"] = m.group(1)
                rfc = DeltaRfcInput.model_validate(payload)
                sess = engine.submit_delta_rfc(rfc)
                self._send_json(200, self._session_response(engine, sess.project_id))
                return

            self._send_error_json(404, "ERR_NOT_FOUND", f"未知接口: {path}")
        except DeliberationError as exc:
            self._send_error_json(400, exc.code, exc.message, exc.details)
        except Exception as exc:
            self._send_error_json(400, "ERR_REQUEST_FAILED", str(exc))
