from __future__ import annotations

import json
import mimetypes
from http import HTTPStatus
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Type
from urllib.parse import unquote, urlparse, urlsplit

from deliberation.engine import DeliberationEngine
from deliberation.schemas import DeliberationError, DeltaRfcInput
from deliberation.server import DeliberationRequestHandler
from engine_plugins.contracts import PluginValidationError
from engine_plugins.registry import get_engine_plugin_registry
from execution_plane.server import ExecutionRequestHandler, StandaloneExecutionRuntime
from orchestrator.engine import OrchestratorEngine
from orchestrator.schemas import OrchestratorError
from orchestrator.server import OrchestratorRequestHandler, discover_fixtures

STUDIO_STATIC = {
    "/": "index.html",
    "/index.html": "index.html",
    "/theme.css": "theme.css",
    "/styles.css": "styles.css",
    "/app.js": "app.js",
}


class _MountedServerView:
    """Lightweight per-request server facade so existing L1/L2 handlers run unmodified."""

    def __init__(self, parent: "StudioHTTPServer", engine: Any, frontend_dir: Path) -> None:
        self._parent = parent
        self.engine = engine
        self.frontend_dir = frontend_dir.resolve()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._parent, name)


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
        # L2 only exposes its QA-only registry; production AI roster lives exclusively in L3 execution_plane.
        self.deliberation_engine._orch_registry = self.orchestrator_engine.qa_registry
        self.execution_url = (execution_url or "").strip().rstrip("/") or None
        self.execution_runtime = execution_runtime
        self.studio_frontend_dir = studio_frontend_dir.resolve()
        self.deliberation_frontend_dir = deliberation_frontend_dir.resolve()
        self.orchestrator_frontend_dir = orchestrator_frontend_dir.resolve()
        super().__init__(server_address, StudioRequestHandler)


class StudioRequestHandler(BaseHTTPRequestHandler):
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

    def _send_error_json(
        self,
        code: int,
        err_code: str,
        message: str,
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        self._send_json(code, {"error_code": err_code, "message": message, "details": details or {}})

    def _send_redirect(self, location: str) -> None:
        self.send_response(HTTPStatus.FOUND)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _read_json(self) -> Dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length", "0") or 0)
        except (TypeError, ValueError) as exc:
            raise ValueError("Content-Length 非法。") from exc
        if length <= 0:
            return {}
        raw = self.rfile.read(length).decode("utf-8")
        if not raw.strip():
            return {}
        try:
            obj = json.loads(raw)
            return obj if isinstance(obj, dict) else {}
        except Exception as exc:
            raise ValueError(f"JSON 解析失败: {exc}") from exc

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

        all_pids = list(dict.fromkeys([*l1_map.keys(), *l2_map.keys()]))
        links: List[Dict[str, Any]] = []
        for pid in all_pids:
            l1 = l1_map.get(pid)
            l2 = l2_map.get(pid)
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
            else:
                sync_status = "L2_ONLY"

            links.append(
                {
                    "project_id": pid,
                    "project_name": (l1.get("project_name") if l1 else None) or pid,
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
                }
            )

        handoff_root = o_eng._resolve_root(o_eng.config.get("handoff_root", "handoff/"))
        l3_projects: List[str] = []
        l3_connected = False
        if srv.execution_runtime is not None:
            l3_connected = True
            l3_projects = srv.execution_runtime.list_projects()
        elif srv.execution_url:
            l3_connected, l3_projects = self._probe_execution_projects(srv.execution_url)

        plugin_reg = get_engine_plugin_registry(o_eng.base_dir)
        plugin_list = plugin_reg.list_plugins(enabled_only=True)
        pool_models = [
            m for m in d_eng.model_pool.models
            if m.get("enabled") and m.get("available", True) and m.get("modality", "chat") == "chat"
        ]

        return {
            "mode": "mock" if (d_eng.is_mock_mode() and o_eng.is_mock_mode()) else "live",
            "deliberation_mock": d_eng.is_mock_mode(),
            "orchestrator_mock": o_eng.is_mock_mode(),
            "deliberation": {"projects": l1_items, "count": len(l1_items)},
            "orchestrator": {
                "projects": l2_items,
                "fixtures": discover_fixtures(o_eng.base_dir, handoff_root=handoff_root),
                "count": len(l2_items),
            },
            "execution": {
                "connected": l3_connected,
                "projects": l3_projects,
                "count": len(l3_projects),
                "url": srv.execution_url or ("in-process" if srv.execution_runtime is not None else None),
            },
            "models_summary": {
                "enabled_count": len(pool_models),
                "has_live_models": bool(pool_models),
                "strategy": d_eng.model_pool.strategy,
            },
            "engine_plugins_summary": {
                "default_plugin_id": plugin_reg.default_plugin_id,
                "enabled_count": len(plugin_list),
            },
            "links": links,
        }

    def _probe_execution_projects(self, execution_url: str) -> Tuple[bool, List[str]]:
        parsed = urlsplit(execution_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 8081
        conn = HTTPConnection(host, port, timeout=1.5)
        try:
            conn.request("GET", "/api/health")
            resp = conn.getresponse()
            raw = resp.read()
            if resp.status != 200:
                return False, []
            data = json.loads(raw.decode("utf-8"))
            projs = data.get("projects") if isinstance(data, dict) else []
            return True, [str(x) for x in projs] if isinstance(projs, list) else []
        except Exception:
            return False, []
        finally:
            conn.close()

    def _load_handoff_in_execution(self, target_dir: Path) -> bool:
        srv: StudioHTTPServer = self.server  # type: ignore[assignment]
        if srv.execution_runtime is not None:
            try:
                srv.execution_runtime.load_handoff(target_dir)
                return True
            except Exception:
                return False
        if srv.execution_url:
            parsed = urlsplit(srv.execution_url)
            host = parsed.hostname or "127.0.0.1"
            port = parsed.port or 8081
            origin = f"http://{host}:{port}"
            payload = json.dumps({"handoff_dir": str(target_dir.resolve())}, ensure_ascii=False).encode("utf-8")
            conn = HTTPConnection(host, port, timeout=15)
            try:
                conn.request(
                    "POST",
                    "/execution/api/projects/load",
                    body=payload,
                    headers={"Content-Type": "application/json", "Origin": origin},
                )
                resp = conn.getresponse()
                resp.read()
                return resp.status == 200
            except Exception:
                return False
            finally:
                conn.close()
        return False

    def _sync_default_execution_roster_over_http(self, execution_url: str, roster: Dict[str, Any]) -> bool:
        parsed = urlsplit(execution_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 8081
        origin = f"http://{host}:{port}"
        payload = json.dumps({"roster": roster}, ensure_ascii=False).encode("utf-8")
        conn = HTTPConnection(host, port, timeout=15)
        try:
            conn.request(
                "POST",
                "/execution/api/ai-settings/default",
                body=payload,
                headers={"Content-Type": "application/json", "Origin": origin},
            )
            resp = conn.getresponse()
            resp.read()
            return resp.status == 200
        except Exception:
            return False
        finally:
            conn.close()

    def _sync_pool_to_l2_and_l3(self, *, project_id: str = "", force_mock: Optional[bool] = None) -> Dict[str, Any]:
        srv: StudioHTTPServer = self.server  # type: ignore[assignment]
        d_eng = srv.deliberation_engine
        o_eng = srv.orchestrator_engine

        has_live = d_eng.model_pool.has_enabled_live_models()
        effective_mock = bool(force_mock) if force_mock is not None else (not has_live or d_eng.is_mock_mode())
        if not has_live:
            effective_mock = True
        exec_mode = "mock" if effective_mock else "api"

        orch_agents = d_eng.model_pool.expand_orchestrator_workers()
        o_eng.qa_registry.apply_settings({"agents": orch_agents, "force_mock": effective_mock})

        default_roster = d_eng.model_pool.expand_execution_roster(mode=exec_mode)
        updated_l3: List[str] = []
        if srv.execution_runtime is not None:
            try:
                res = srv.execution_runtime.set_default_roster(default_roster)
                updated_l3 = list(res.get("updated_projects") or [])
            except Exception:
                pass
        elif srv.execution_url:
            self._sync_default_execution_roster_over_http(srv.execution_url, default_roster)
            target_pids = [project_id] if project_id else [p["project_id"] for p in o_eng.list_projects()]
            for pid in target_pids:
                if self._sync_execution_ai_over_http(
                    srv.execution_url,
                    pid,
                    lambda r, _m=exec_mode: d_eng.model_pool.expand_execution_roster(r, mode=_m),
                ):
                    updated_l3.append(pid)
        return {
            "orchestrator": len(orch_agents),
            "execution_mode": exec_mode,
            "execution_projects": updated_l3,
        }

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
            except Exception:
                pass

        if not target_dir.exists():
            raise OrchestratorError("ERR_HANDOFF_NOT_FOUND", f"交接包目录不存在: {target_dir.as_posix()}")

        o_sess, load_mode = o_eng.load_project(
            target_dir,
            force_new_project=force_new,
            auxiliary_mode=body.get("auxiliary_mode"),
            engine_plugin_id=req_engine_plugin,
        )

        # 同步加载交接包到第三层执行层，并把当前模型池热同步到 L2 & L3
        l3_loaded = self._load_handoff_in_execution(target_dir)
        model_sync: Dict[str, Any] = {}
        if d_eng.model_pool.has_enabled_live_models() and not d_eng.is_mock_mode():
            model_sync = self._sync_pool_to_l2_and_l3(project_id=o_sess.project_id, force_mock=False)

        auto_started = False
        dispatched_groups: List[str] = []
        if auto_start:
            if o_sess.project_state.value == "AWAITING_TECH_CONFIRM":
                g1_body: Dict[str, Any] = {"actor": "human_director", "note": "从策划定稿一键启动编排"}
                if req_engine_plugin:
                    g1_body["engine_plugin_id"] = req_engine_plugin
                o_sess = o_eng.apply_gate_decision(o_sess.project_id, "G1", g1_body)
            if o_sess.project_state.value == "RUNNING":
                disp = o_eng.dispatch_ready_groups(o_sess.project_id)
                dispatched_groups = list(disp.get("dispatched_groups") or [])
                o_sess = o_eng.get_session(o_sess.project_id)
                auto_started = True

        return {
            "load_mode": load_mode,
            "project_id": o_sess.project_id,
            "spec_version": o_sess.spec_version,
            "handoff_dir": target_dir.as_posix(),
            "l3_loaded": l3_loaded,
            "auto_started": auto_started,
            "dispatched_groups": dispatched_groups,
            "model_sync": model_sync,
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

        cr = o_eng.create_change_request(
            project_id,
            trigger_source=trigger_source,
            impacted_req_ids=impacted_req_ids,
            problem_statement=problem_statement,
            requested_delta=requested_delta,
        )

        has_snapshot = d_eng.store.load_tree_snapshot_session(project_id, cr.base_spec_version) is not None
        prefill_rfc = {
            "request_id": cr.request_id,
            "project_id": project_id,
            "base_spec_version": cr.base_spec_version,
            "trigger_source": cr.trigger_source,
            "delta_tier": delta_tier,
            "impacted_req_ids": list(cr.impacted_req_ids),
            "problem_statement": cr.problem_statement,
            "requested_delta": cr.requested_delta,
        }

        submitted = False
        d_sess_payload: Optional[Dict[str, Any]] = None
        if auto_submit and has_snapshot:
            rfc = DeltaRfcInput.model_validate(prefill_rfc)
            d_sess = d_eng.submit_delta_rfc(rfc)
            submitted = True
            d_sess_payload = d_sess.model_dump(mode="json")

        return {
            "change_request": cr.model_dump(mode="json"),
            "has_deliberation_snapshot": has_snapshot,
            "submitted": submitted,
            "deliberation_session": d_sess_payload,
            "prefill_rfc": prefill_rfc,
        }

    def _proxy_to_execution(self, method: str) -> None:
        srv: StudioHTTPServer = self.server  # type: ignore[assignment]
        if srv.execution_url:
            parsed = urlsplit(srv.execution_url)
            host = parsed.hostname or "127.0.0.1"
            port = parsed.port or 8081
            headers = {
                name: self.headers[name]
                for name in ("Accept", "Content-Type", "Origin", "Last-Event-ID")
                if name in self.headers
            }
            body = None
            if method == "POST":
                length = int(self.headers.get("Content-Length", "0") or 0)
                body = self.rfile.read(length) if length > 0 else b""
            conn = HTTPConnection(host, port, timeout=120)
            try:
                conn.request(method, self.path, body=body, headers=headers)
                resp = conn.getresponse()
                self.send_response(resp.status)
                for name in ("Content-Type", "Content-Length", "Cache-Control", "Location", "Content-Security-Policy", "Accept-Ranges", "Content-Disposition"):
                    val = resp.getheader(name)
                    if val:
                        self.send_header(name, val)
                self.end_headers()
                while chunk := resp.read1(65536):
                    self.wfile.write(chunk)
                    self.wfile.flush()
            except (HTTPException, OSError):
                self._send_error_json(502, "ERR_EXEC_UNAVAILABLE", f"独立第三层执行服务不可达: {srv.execution_url}")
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
            getattr(sub, f"do_{method}")()
            return
        self._send_error_json(
            503,
            "ERR_EXEC_UNAVAILABLE",
            "第三层执行层已独立部署，请先启动 execution_app.py 并在启动 Studio 时传入 --execution-url。",
        )

    def _sync_execution_ai_over_http(self, execution_url: str, project_id: str, expand_fn: Any) -> bool:
        parsed = urlsplit(execution_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 8081
        route = f"/execution/api/projects/{project_id}/execution/ai-settings"
        origin = f"http://{host}:{port}"
        conn = HTTPConnection(host, port, timeout=15)
        try:
            conn.request("GET", route, headers={"Origin": origin})
            resp = conn.getresponse()
            raw = resp.read()
            if resp.status != 200:
                return False
            cur = json.loads(raw.decode("utf-8"))
            new_roster = expand_fn(cur.get("roster"))
            payload = json.dumps({"revision": cur["revision"], "roster": new_roster}, ensure_ascii=False).encode("utf-8")
            conn.request(
                "POST",
                route,
                body=payload,
                headers={"Content-Type": "application/json", "Origin": origin},
            )
            post_resp = conn.getresponse()
            post_resp.read()
            return post_resp.status == 200
        except (HTTPException, OSError, ValueError, KeyError):
            return False
        finally:
            conn.close()

    def _handle_apply_model_library(self, body: Dict[str, Any]) -> Dict[str, Any]:
        srv: StudioHTTPServer = self.server  # type: ignore[assignment]
        d_eng = srv.deliberation_engine
        o_eng = srv.orchestrator_engine

        if body.get("preset_id") or body.get("slots") or body.get("active_preset"):
            d_eng.update_model_library(
                {k: v for k, v in body.items() if k in ("preset_id", "active_preset", "slots")}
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
            exec_mode = "mock" if force_mock is True else "api"
            req_pid = str(body.get("project_id") or "").strip()
            target_pids = [req_pid] if req_pid else [p["project_id"] for p in o_eng.list_projects()]
            updated_projects: List[str] = []
            for pid in target_pids:
                if srv.execution_runtime is not None:
                    try:
                        cur = srv.execution_runtime.ai_settings(pid)
                        new_roster = d_eng.model_library.expand_execution_roster(
                            cur.get("roster"),
                            mode=exec_mode,
                        )
                        srv.execution_runtime.ai_settings(pid, {"revision": cur["revision"], "roster": new_roster})
                        updated_projects.append(pid)
                        continue
                    except Exception:
                        pass
                if srv.execution_url:
                    if self._sync_execution_ai_over_http(
                        srv.execution_url,
                        pid,
                        lambda r, _m=exec_mode: d_eng.model_library.expand_execution_roster(r, mode=_m),
                    ):
                        updated_projects.append(pid)
            applied["execution_projects"] = updated_projects

        return {"library": d_eng.get_model_library(), "applied": applied}

    def _handle_apply_model_pool(self, body: Dict[str, Any]) -> Dict[str, Any]:
        srv: StudioHTTPServer = self.server  # type: ignore[assignment]
        d_eng = srv.deliberation_engine
        snap = d_eng.apply_model_pool(body)
        effective_mock = bool((snap.get("applied") or {}).get("effective_mock", False))
        l23 = self._sync_pool_to_l2_and_l3(
            project_id=str(body.get("project_id") or "").strip(),
            force_mock=effective_mock,
        )
        snap["applied"] = {**(snap.get("applied") or {}), **l23}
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

            if path == "/api/studio/model-pool":
                from urllib.parse import parse_qs

                qs = parse_qs(parsed.query)
                do_refresh = (qs.get("refresh") or ["0"])[0] in ("1", "true", "yes")
                self._send_json(200, srv.deliberation_engine.get_model_pool(refresh=do_refresh))
                return

            if path == "/api/studio/engine-plugins":
                from urllib.parse import parse_qs

                qs = parse_qs(parsed.query)
                probe_env = (qs.get("probe") or ["1"])[0] not in ("0", "false", "no")
                self._send_json(200, self._handle_engine_plugins_get(probe_env=probe_env))
                return

            self._send_error_json(404, "ERR_NOT_FOUND", f"未找到路由: {path}")
        except (DeliberationError, OrchestratorError, PluginValidationError) as exc:
            self._send_error_json(400, exc.code, exc.message, exc.details)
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

            if path == "/api/studio/model-pool/refresh":
                self._send_json(200, srv.deliberation_engine.refresh_model_pool(body))
                return

            if path == "/api/studio/model-pool/apply":
                self._send_json(200, self._handle_apply_model_pool(body))
                return

            if path == "/api/studio/model-pool/test":
                self._send_json(200, srv.deliberation_engine.test_agent_connection(body))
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
        except (DeliberationError, OrchestratorError, PluginValidationError) as exc:
            self._send_error_json(400, exc.code, exc.message, exc.details)
        except ValueError as exc:
            self._send_error_json(400, "ERR_BAD_REQUEST", str(exc))
        except Exception as exc:
            self._send_error_json(500, "ERR_INTERNAL", str(exc))
