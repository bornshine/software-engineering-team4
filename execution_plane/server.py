"""Standalone L3 Execution Plane runtime and HTTP/SSE server (zero orchestrator imports)."""

from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse, urlsplit
import yaml

from se_contracts.budget import BudgetGuard
from se_contracts.check_registry import build_project_check_config
from se_contracts.contracts_builder import (
    build_asset_schemas_contract,
    build_state_events_contract,
    get_task_writable_paths,
    propose_tech_profile,
)
from se_contracts.handoff import load_handoff_bundle
from se_contracts.hashing import stable_json_sha256
from se_contracts.schemas import (
    AssetSchemasContract,
    BudgetState,
    HandoffBundle,
    OrchestratorError,
    ProjectState,
    SessionState,
    StateEventsContract,
    TaskKind,
    TaskRecord,
    TaskStatus,
    TechProfile,
)
from se_contracts.write_scope import get_scenario_dir

from .config import load_templates
from .remote import ExecutionSpool, HttpProtocolRemote
from .service import ExecutionService

LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
STATIC_MAP = {
    "/": "index.html",
    "/index.html": "index.html",
    "/styles.css": "styles.css",
    "/app.js": "app.js",
    "/execution.js": "execution.js",
    "/execution-checks.js": "execution-checks.js",
    "/screen.html": "screen.html",
    "/screen.js": "screen.js",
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


def _build_local_session_from_bundle(bundle: HandoffBundle, handoff_dir: Path, config: Dict[str, Any]) -> SessionState:
    """Build a standalone L3 mirror SessionState directly from an immutable L1 handoff bundle."""
    tasks: Dict[str, TaskRecord] = {}
    tasks["TECH-001"] = TaskRecord(
        task_id="TECH-001",
        title="技术定型与共享契约骨架",
        kind=TaskKind.TECH,
        dev_stage="DEV_STAGE_1",
        role="ROLE_TECH_LEAD",
        priority="P0",
        depends_on=[],
        writable_paths=get_task_writable_paths(TaskKind.TECH),
    )
    mod_children: Dict[str, List[str]] = {m.gdd_id: [] for m in bundle.gdd_index.modules}

    def _add(req_id: str, title: str, kind: TaskKind, role: str, gdd_ref: str, priority: str, reuse: Optional[str] = None) -> None:
        scopes = get_task_writable_paths(kind, req_id=req_id)
        tasks[req_id] = TaskRecord(
            task_id=req_id,
            title=title,
            kind=kind,
            dev_stage="DEV_STAGE_2",
            role=role,
            req_id=req_id,
            gdd_ref=gdd_ref,
            priority=priority,
            reuse_group=reuse,
            depends_on=["TECH-001"],
            writable_paths=scopes,
            scenario_paths=[f"{get_scenario_dir(req_id)}index.yaml"] if kind == TaskKind.SYS else [],
        )
        if gdd_ref in mod_children:
            mod_children[gdd_ref].append(req_id)

    for s in bundle.system_requirements.stage_deliverables:
        _add(s.req_id, s.title, TaskKind.SYS, "ROLE_SYS_DEV", s.linked_gdd_ref, s.priority)
    for n in bundle.narrative_requirements.stage_deliverables:
        _add(n.req_id, n.title, TaskKind.NAR, "ROLE_NARRATIVE", n.linked_gdd_ref, n.priority)
    for a in bundle.art_requirements.stage_deliverables:
        _add(a.req_id, a.title, TaskKind.ART, "ROLE_ART_2D", a.linked_gdd_ref, a.priority, a.reuse_group)
    for au in bundle.audio_requirements.stage_deliverables:
        _add(au.req_id, au.title, TaskKind.AUD, "ROLE_AUDIO", au.linked_gdd_ref, au.priority)

    integ_ids: List[str] = []
    for mod in bundle.gdd_index.modules:
        iid = f"INTEG-{mod.gdd_id}"
        tasks[iid] = TaskRecord(
            task_id=iid,
            title=f"{mod.title} · 模块联调",
            kind=TaskKind.INTEG,
            dev_stage="DEV_STAGE_3",
            role="ROLE_TECH_LEAD",
            gdd_ref=mod.gdd_id,
            priority=mod.priority,
            depends_on=mod_children.get(mod.gdd_id) or ["TECH-001"],
            writable_paths=[f"game/src/modules/{mod.gdd_id.lower()}/", f"game/tests/integration/{mod.gdd_id.lower()}/"],
        )
        integ_ids.append(iid)
    tasks["QA-FINAL"] = TaskRecord(
        task_id="QA-FINAL",
        title="全链路封版终验",
        kind=TaskKind.QA_FINAL,
        dev_stage="DEV_STAGE_4",
        role="ROLE_QA_INTEG",
        priority="P0",
        depends_on=integ_ids or ["TECH-001"],
        writable_paths=[],
    )

    tech_profile = propose_tech_profile(bundle)
    se_contract, _ = build_state_events_contract(bundle)
    asset_contract = build_asset_schemas_contract()
    budget_cfg = config.get("budget", {})
    return SessionState(
        project_id=bundle.manifest.project_id,
        spec_version=bundle.manifest.spec_version,
        parent_version=bundle.manifest.parent_version,
        scope_tier=bundle.manifest.scope_tier,
        lead_pillars=list(bundle.manifest.lead_pillars),
        handoff_dir=str(handoff_dir.resolve()),
        canonical_sha256=bundle.manifest.canonical_sha256,
        project_state=ProjectState.RUNNING,
        tech_profile=tech_profile,
        state_events=se_contract,
        asset_schemas=asset_contract,
        contract_sha256={
            "tech_profile.yaml": stable_json_sha256(tech_profile.model_dump(mode="json", exclude={"confirmed_at", "confirmed_by"})),
            "state_events.json": stable_json_sha256(se_contract.model_dump(mode="json")),
            "asset_schemas.json": stable_json_sha256(asset_contract.model_dump(mode="json")),
        },
        tasks=tasks,
        budget=BudgetState(
            cost_cap=float(budget_cfg.get("project_cost_cap", 50.0)),
            calls_cap=int(budget_cfg.get("project_call_cap", 2000)),
            per_attempt_call_cap=int(budget_cfg.get("per_attempt_call_cap", 40)),
        ),
    )


class StandaloneExecutionRuntime:
    """Self-contained L3 runtime process managing its own SQLite, AI Roster, and protocol spool."""

    def __init__(self, config: Dict[str, Any], *, base_dir: Path, force_mock: bool = False) -> None:
        self.base_dir = base_dir.resolve()
        self.config = dict(config or {})
        raw_state = Path(self.config.get("state_root", ".execution_plane/"))
        self.state_root = raw_state if raw_state.is_absolute() else (self.base_dir / raw_state).resolve()
        self.state_root.mkdir(parents=True, exist_ok=True)
        self.guard = BudgetGuard(self.config.get("safety", {}).get("redact_patterns"))

        template_paths = list(self.config.get("execution_templates") or [])
        if self.config.get("execution_demo"):
            default_tpl = str(self.base_dir / "examples" / "execution" / "xiyou.yaml")
            if default_tpl not in template_paths and Path(default_tpl).is_file():
                template_paths.append(default_tpl)
        templates = load_templates(template_paths, self.base_dir) if template_paths else {}
        remote_cfg = self.config.get("execution_remote")
        if remote_cfg:
            remote = ExecutionSpool(remote_cfg, self.base_dir)
        elif self.config.get("execution_http_bridge"):
            raw_shared = str(self.config.get("shared_blob_dir") or os.environ.get("SE_SHARED_BLOB_DIR") or "").strip()
            if raw_shared:
                shared_path = Path(raw_shared)
                if not shared_path.is_absolute():
                    shared_path = (self.base_dir / shared_path).resolve()
                remote = HttpProtocolRemote(self.state_root, blob_root=shared_path, shared_blob_mode=True)
            else:
                remote = HttpProtocolRemote(self.state_root)
        else:
            remote = None

        self.service = ExecutionService(
            self.state_root,
            workspace_mgr=None,
            templates=templates,
            freeze_hours=int(self.config.get("execution_freeze_hours", 72)),
            capacity=self.config.get("execution_capacity"),
            remote=remote,
            force_mock=bool(force_mock or self.config.get("test_mode", {}).get("all_workers_mock", False)),
            e8_adapter=None,
            guard=self.guard,
        )
        self._lock = threading.RLock()
        self._sessions: Dict[str, SessionState] = {}
        self._bundles: Dict[str, HandoffBundle] = {}
        self._default_roster_path = self.state_root / "_default_ai_roster.json"
        self._default_roster: Optional[Dict[str, Any]] = self._load_default_roster()

    def _load_default_roster(self) -> Optional[Dict[str, Any]]:
        if not self._default_roster_path.is_file():
            return None
        try:
            raw = json.loads(self._default_roster_path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else None
        except Exception:
            return None

    def set_default_roster(self, roster: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            self._default_roster = dict(roster)
            tmp = self._default_roster_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._default_roster, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            tmp.replace(self._default_roster_path)
            updated: List[str] = []
            for pid in list(self._sessions.keys()):
                try:
                    cur = self.ai_settings(pid)
                    self.ai_settings(pid, {"revision": cur["revision"], "roster": self._default_roster})
                    updated.append(pid)
                except Exception:
                    pass
            return {"updated_projects": updated, "mode": self._default_roster.get("mode", "mock")}

    def load_handoff(self, handoff_dir: Path) -> SessionState:
        bundle = load_handoff_bundle(handoff_dir.resolve())
        with self._lock:
            session = _build_local_session_from_bundle(bundle, handoff_dir, self.config)
            self._bundles[session.project_id] = bundle
            self._sessions[session.project_id] = session
            if self._default_roster is not None and not self.service.force_mock:
                try:
                    cur = self.service.ai_settings(session)
                    if cur.get("revision", 0) == 0:
                        self.service.ai_settings(
                            session,
                            {"revision": cur["revision"], "roster": self._default_roster},
                        )
                except Exception:
                    pass
            return session

    def list_projects(self) -> List[str]:
        with self._lock:
            return sorted(self._sessions.keys())

    def _require_project(self, project_id: str) -> Tuple[SessionState, HandoffBundle]:
        session = self._sessions.get(project_id)
        bundle = self._bundles.get(project_id)
        if session is None or bundle is None:
            raise OrchestratorError("ERR_PROJECT_NOT_FOUND", f"执行层未加载项目: {project_id}")
        return session, bundle

    def get_snapshot(self, project_id: str) -> Dict[str, Any]:
        with self._lock:
            session, bundle = self._require_project(project_id)
            return self.service.snapshot(session, bundle)

    def get_screen(self, project_id: str) -> Dict[str, Any]:
        with self._lock:
            session, bundle = self._require_project(project_id)
            return self.service.screen_snapshot(session, bundle)

    def get_check_index(self, project_id: str) -> Dict[str, Any]:
        with self._lock:
            session, bundle = self._require_project(project_id)
            cfg = build_project_check_config(session, bundle, self.config, self.base_dir)
            return {"production": False, "config": cfg}

    def ai_settings(self, project_id: str, body: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        with self._lock:
            session, _ = self._require_project(project_id)
            return self.service.ai_settings(session, body)

    def test_ai_connection(self, project_id: str, body: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            self._require_project(project_id)
        return self.service.ai_runner.test_connection(body, force_mock=self.service.force_mock)

    def apply_command(self, project_id: str, action: str, body: Dict[str, Any], *, allow_live: bool = True) -> Dict[str, Any]:
        with self._lock:
            session, bundle = self._require_project(project_id)

        def _on_usage(calls: int, cost: float) -> None:
            with self._lock:
                self.guard.record_usage(session.budget, calls=calls, cost=cost)

        return self.service.execute_command(session, bundle, action, body, allow_live=allow_live, on_usage=_on_usage)

    def autorun_group(
        self,
        project_id: str,
        *,
        group_id: Optional[str] = None,
        approve_pending: bool = True,
        allow_live: bool = True,
    ) -> Dict[str, Any]:
        """自动驱动执行层已授权组走完 claim -> submit -> (可选 approve) -> candidate -> deliver。"""
        from uuid import uuid4

        snap = self.get_snapshot(project_id)
        spec_version = snap["spec_version"]
        target_gid = group_id
        if not target_gid:
            # 优先选取尚未交付且可变的已授权组
            for gid, grp in (snap.get("groups") or {}).items():
                if grp.get("mutable") and not grp.get("delivery"):
                    target_gid = gid
                    break
        if not target_gid:
            # 若暂无已授权组但有可本地派发的组，尝试先 dispatch
            ready_entry = next((g for g in (snap.get("plan", {}).get("groups") or []) if g.get("can_dispatch")), None)
            if ready_entry:
                snap = self.apply_command(
                    project_id,
                    "dispatch",
                    {
                        "spec_version": spec_version,
                        "group_id": ready_entry["group_id"],
                        "plan_revision": snap["plan"]["revision_seq"],
                        "command_id": str(uuid4()),
                    },
                    allow_live=allow_live,
                )
                target_gid = ready_entry["group_id"]
        if not target_gid or target_gid not in (snap.get("groups") or {}):
            return {"snapshot": snap, "steps": [], "group_id": target_gid, "delivered": False}

        steps: List[Dict[str, Any]] = []
        for _round in range(60):
            grp = snap["groups"].get(target_gid)
            if not grp or not grp.get("mutable") or grp.get("delivery"):
                break
            auth_id = grp["manifest"]["authorization_id"]
            progressed = False

            for tid, item in grp["items"].items():
                if item.get("can_claim"):
                    snap = self.apply_command(
                        project_id,
                        "claim",
                        {
                            "spec_version": spec_version,
                            "group_id": target_gid,
                            "authorization_id": auth_id,
                            "task_id": tid,
                            "expected_revision": item["state_revision"],
                            "command_id": str(uuid4()),
                        },
                        allow_live=allow_live,
                    )
                    steps.append({"action": "claim", "task_id": tid})
                    progressed = True
                    break
                if item.get("state") == "EXECUTING" and item.get("claim"):
                    snap = self.apply_command(
                        project_id,
                        "submit",
                        {
                            "spec_version": spec_version,
                            "group_id": target_gid,
                            "authorization_id": auth_id,
                            "task_id": tid,
                            "expected_revision": item["state_revision"],
                            "generation": item["claim"]["generation"],
                            "claim_token": item["claim"]["token"],
                            "command_id": str(uuid4()),
                        },
                        allow_live=allow_live,
                    )
                    steps.append({"action": "submit", "task_id": tid})
                    progressed = True
                    break
                if approve_pending and item.get("state") == "PENDING_GOD" and item.get("artifact"):
                    snap = self.apply_command(
                        project_id,
                        "approve",
                        {
                            "spec_version": spec_version,
                            "group_id": target_gid,
                            "authorization_id": auth_id,
                            "task_id": tid,
                            "expected_revision": item["state_revision"],
                            "artifact_version": item["artifact"]["version"],
                            "sha256": item["artifact"]["sha256"],
                            "reason": "一键自动推进审核通过",
                            "command_id": str(uuid4()),
                        },
                        allow_live=allow_live,
                    )
                    steps.append({"action": "approve", "task_id": tid})
                    progressed = True
                    break

            if progressed:
                continue

            if not grp.get("candidate") and not grp.get("blockers"):
                snap = self.apply_command(
                    project_id,
                    "candidate",
                    {
                        "spec_version": spec_version,
                        "group_id": target_gid,
                        "authorization_id": auth_id,
                        "expected_revision": grp["state_revision"],
                        "command_id": str(uuid4()),
                    },
                    allow_live=allow_live,
                )
                steps.append({"action": "candidate", "group_id": target_gid})
                continue

            if grp.get("candidate") and not grp.get("delivery"):
                snap = self.apply_command(
                    project_id,
                    "deliver",
                    {
                        "spec_version": spec_version,
                        "group_id": target_gid,
                        "authorization_id": auth_id,
                        "expected_revision": grp["state_revision"],
                        "candidate_id": grp["candidate"]["candidate_id"],
                        "package_sha256": grp["candidate"]["package_sha256"],
                        "command_id": str(uuid4()),
                    },
                    allow_live=allow_live,
                )
                steps.append({"action": "deliver", "group_id": target_gid})
                break

            break

        delivered = bool((snap.get("groups") or {}).get(target_gid, {}).get("delivery"))
        return {"snapshot": snap, "steps": steps, "group_id": target_gid, "delivered": delivered}

    def list_events(self, project_id: str, since_seq: int = 0) -> List[Dict[str, Any]]:
        with self._lock:
            session, _ = self._require_project(project_id)
            return self.service.read_events(session, since_seq)

    def get_artifact_file(
        self,
        project_id: str,
        *,
        group_id: str,
        task_id: str,
        rel_path: str,
        version: Optional[int] = None,
    ) -> Tuple[bytes, str]:
        with self._lock:
            session, _ = self._require_project(project_id)
            return self.service.read_artifact_file(
                session,
                group_id=group_id,
                task_id=task_id,
                rel_path=rel_path,
                version=version,
            )

    def emit_status_report(self, project_id: str) -> Dict[str, Any]:
        with self._lock:
            session, bundle = self._require_project(project_id)
            return self.service.emit_status_report(session, bundle)

    def poll_protocol(self, project_id: str, after_seq: int = 0, limit: int = 100) -> Dict[str, Any]:
        with self._lock:
            session, bundle = self._require_project(project_id)
            messages = self.service.poll_protocol_events(session, after_seq=after_seq, limit=limit)
            return {"messages": messages}

    def receive_protocol(self, project_id: str, event: Any, attachment: Any) -> Dict[str, Any]:
        with self._lock:
            existing = self._sessions.get(project_id)
            ev_spec = event.get("spec_version") if isinstance(event, dict) else None
            if (existing is None or (ev_spec and existing.spec_version != ev_spec)) and isinstance(attachment, dict):
                raw_hdir = attachment.get("handoff_dir")
                if isinstance(raw_hdir, str) and raw_hdir.strip():
                    hpath = Path(raw_hdir).resolve()
                    if hpath.is_dir() and (hpath / "manifest.json").is_file():
                        loaded = self.load_handoff(hpath)
                        if loaded.project_id != project_id:
                            raise OrchestratorError(
                                "ERR_EXEC_CONFLICT",
                                f"E1 派单附带的 handoff 项目 ID ({loaded.project_id}) 与目标项目 ({project_id}) 不一致。",
                            )
            session, bundle = self._require_project(project_id)
            return self.service.receive_protocol_event(session, bundle, event, attachment)

    def ack_protocol(self, project_id: str, event_id: Any) -> Dict[str, Any]:
        with self._lock:
            session, _bundle = self._require_project(project_id)
            return self.service.ack_protocol_event(session, event_id)


class ExecutionHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: Tuple[str, int],
        runtime: StandaloneExecutionRuntime,
        frontend_dir: Path,
    ) -> None:
        self.runtime = runtime
        self.frontend_dir = frontend_dir.resolve()
        super().__init__(server_address, ExecutionRequestHandler)


class ExecutionRequestHandler(BaseHTTPRequestHandler):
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
            raise OrchestratorError("ERR_SCHEMA_INVALID", f"JSON 解析失败: {exc}") from exc

    def _strip_prefix(self, path: str) -> Tuple[str, bool]:
        if path == "/execution":
            return "/", False
        if path.startswith("/execution/"):
            return path[len("/execution") :], False
        if path == "/screen" or path.startswith("/screen/"):
            return path, True
        return path, False

    def _serve_static(self, rel: str, is_screen: bool) -> bool:
        if is_screen and rel in ("/screen", "/screen/"):
            fname = "screen.html"
        elif is_screen and rel.startswith("/screen/"):
            fname = STATIC_MAP.get("/" + rel[len("/screen/") :])
        else:
            fname = STATIC_MAP.get(rel)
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

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        raw_path = unquote(parsed.path)
        qs = parse_qs(parsed.query)
        rt: StandaloneExecutionRuntime = self.server.runtime  # type: ignore[attr-defined]

        try:
            if raw_path == "/api/health":
                remote = rt.service.remote
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "layer": "execution_plane",
                        "projects": rt.list_projects(),
                        "shared_blob_mode": bool(getattr(remote, "shared_blob_mode", False)),
                        "blob_root": str(remote.blob_store.root) if getattr(remote, "blob_store", None) else None,
                    },
                )
                return
            if raw_path in ("/", "/execution", "/screen"):
                self.send_response(302)
                self.send_header("Location", "/screen/" if raw_path == "/screen" else "/execution/")
                self.end_headers()
                return

            path, is_screen = self._strip_prefix(raw_path)

            if path == "/screen/api/projects" or path == "/api/screen/projects":
                self._send_json(200, {"projects": rt.list_projects()})
                return
            m = re.fullmatch(r"(?:/screen)?/api/screen/projects/([^/]+)", path) or re.fullmatch(
                r"/screen/api/projects/([^/]+)", path
            )
            if m:
                self._send_json(200, rt.get_screen(m.group(1)))
                return

            if path == "/api/projects":
                self._send_json(200, {"projects": [{"project_id": pid} for pid in rt.list_projects()]})
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution", path)
            if m:
                self._send_json(200, rt.get_snapshot(m.group(1)))
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution/ai-settings", path)
            if m:
                self._send_json(200, rt.ai_settings(m.group(1)))
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution/artifact-file", path)
            if m:
                gid = (qs.get("group_id") or [""])[0]
                tid = (qs.get("task_id") or [""])[0]
                rel_file = (qs.get("path") or [""])[0]
                ver_raw = (qs.get("version") or [""])[0]
                ver = int(ver_raw) if ver_raw.isdigit() else None
                if not gid or not tid or not rel_file:
                    self._send_error_json(400, "ERR_SCHEMA_INVALID", "缺少 group_id / task_id / path 参数。")
                    return
                raw, mime = rt.get_artifact_file(
                    m.group(1),
                    group_id=gid,
                    task_id=tid,
                    rel_path=rel_file,
                    version=ver,
                )
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Accept-Ranges", "bytes")
                if mime.startswith("image/svg+xml"):
                    self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; sandbox")
                elif mime.startswith("text/html"):
                    self.send_header("Content-Security-Policy", "sandbox allow-scripts")
                self.end_headers()
                self.wfile.write(raw)
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution/checks", path)
            if m:
                self._send_json(200, rt.get_check_index(m.group(1)))
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution/events/stream", path)
            if m:
                pid = m.group(1)
                since = int(self.headers.get("Last-Event-ID") or (qs.get("since_seq") or ["0"])[0] or 0)
                rt._require_project(pid)
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                cursor = since
                try:
                    for _ in range(120):
                        evs = rt.list_events(pid, since_seq=cursor)
                        if evs:
                            for ev in evs:
                                seq = int(ev.get("seq", cursor))
                                cursor = max(cursor, seq)
                                chunk = f"id: {seq}\nevent: execution\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"
                                self.wfile.write(chunk.encode("utf-8"))
                            self.wfile.flush()
                        else:
                            self.wfile.write(b": keepalive\n\n")
                            self.wfile.flush()
                        time.sleep(1.5)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution/events", path)
            if m:
                since = int((qs.get("since_seq") or ["0"])[0])
                self._send_json(200, {"events": rt.list_events(m.group(1), since_seq=since)})
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution/protocol/poll", path)
            if m:
                if not is_local_operator(self):
                    self._send_error_json(403, "ERR_FORBIDDEN", "仅允许本机编排器轮询执行层协议消息。")
                    return
                after_seq = int((qs.get("after_seq") or ["0"])[0])
                limit = int((qs.get("limit") or ["100"])[0])
                self._send_json(200, rt.poll_protocol(m.group(1), after_seq=after_seq, limit=limit))
                return

            if self._serve_static(path, is_screen):
                return

            self._send_error_json(404, "ERR_NOT_FOUND", f"未找到执行层接口: {raw_path}")
        except OrchestratorError as exc:
            status = 404 if exc.code == "ERR_PROJECT_NOT_FOUND" else 409 if exc.code == "ERR_EXEC_CONFLICT" else 400
            self._send_error_json(status, exc.code, exc.message, exc.details)
        except Exception as exc:
            self._send_error_json(500, "ERR_INTERNAL", str(exc))

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        raw_path = unquote(parsed.path)
        rt: StandaloneExecutionRuntime = self.server.runtime  # type: ignore[attr-defined]

        if raw_path == "/screen" or raw_path.startswith("/screen/"):
            # Drain request body before replying 405 to prevent TCP RST (WinError 10053) on Windows
            try:
                length = int(self.headers.get("Content-Length", "0") or "0")
                if length > 0:
                    self.rfile.read(min(length, 1024 * 1024))
            except Exception:
                pass
            self._send_error_json(405, "ERR_READ_ONLY", "执行大屏为只读入口。")
            return

        path, _ = self._strip_prefix(raw_path)
        try:
            body = self._read_json_body()
            if path == "/api/ai-settings/default":
                if not is_local_operator(self) or self.headers.get_content_type() != "application/json":
                    self._send_error_json(403, "ERR_FORBIDDEN", "仅允许本机同源 JSON 请求修改默认执行层 AI 配置。")
                    return
                roster = body.get("roster")
                if not isinstance(roster, dict):
                    raise OrchestratorError("ERR_SCHEMA_INVALID", "缺少 roster 参数。")
                self._send_json(200, rt.set_default_roster(roster))
                return

            if path == "/api/projects/load":
                hdir = body.get("handoff_dir")
                if not hdir:
                    raise OrchestratorError("ERR_SCHEMA_INVALID", "缺少 handoff_dir 参数。")
                sess = rt.load_handoff(Path(str(hdir)))
                self._send_json(200, {"project_id": sess.project_id, "spec_version": sess.spec_version})
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution/autorun", path)
            if m:
                allow_live = is_local_operator(self) and self.headers.get_content_type() == "application/json"
                res = rt.autorun_group(
                    m.group(1),
                    group_id=body.get("group_id"),
                    approve_pending=bool(body.get("approve_pending", True)),
                    allow_live=allow_live,
                )
                self._send_json(200, res)
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution/protocol/(send|ack)", path)
            if m:
                if not is_local_operator(self) or self.headers.get_content_type() != "application/json":
                    self._send_error_json(403, "ERR_FORBIDDEN", "仅允许本机同源 JSON 协议桥请求。")
                    return
                if m.group(2) == "send":
                    if not isinstance(body.get("event"), dict) or not isinstance(body.get("attachment"), dict):
                        raise OrchestratorError("ERR_SCHEMA_INVALID", "协议消息缺少 event/attachment。")
                    res = rt.receive_protocol(m.group(1), body["event"], body["attachment"])
                else:
                    res = rt.ack_protocol(m.group(1), body.get("event_id"))
                self._send_json(200, res)
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution/ai-settings(/test)?", path)
            if m:
                if not is_local_operator(self) or self.headers.get_content_type() != "application/json":
                    self._send_error_json(403, "ERR_FORBIDDEN", "仅允许本机同源 JSON 请求修改执行层 AI 配置。")
                    return
                res = rt.test_ai_connection(m.group(1), body) if m.group(2) else rt.ai_settings(m.group(1), body)
                self._send_json(200, res)
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution/status-report", path)
            if m:
                self._send_json(200, rt.emit_status_report(m.group(1)))
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution/([a-z]+)", path)
            if m:
                allow_live = is_local_operator(self) and self.headers.get_content_type() == "application/json"
                res = rt.apply_command(m.group(1), m.group(2), body, allow_live=allow_live)
                self._send_json(200, res)
                return

            self._send_error_json(404, "ERR_NOT_FOUND", f"未找到执行层接口: {raw_path}")
        except OrchestratorError as exc:
            status = 404 if exc.code == "ERR_PROJECT_NOT_FOUND" else 409 if exc.code == "ERR_EXEC_CONFLICT" else 400
            self._send_error_json(status, exc.code, exc.message, exc.details)
        except Exception as exc:
            self._send_error_json(500, "ERR_INTERNAL", str(exc))
