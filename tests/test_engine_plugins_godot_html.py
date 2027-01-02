"""Tests for the Godot 4 (Godot AI MCP) / HTML5 execution-plane engine plugins and auto-selection."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import engine_plugins.registry as registry_module
from engine_plugins.registry import EnginePluginRegistry
from orchestrator.engine import OrchestratorEngine
from se_contracts.handoff import load_handoff_bundle
from se_contracts.schemas import SessionState

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_V1 = REPO_ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"


class _FakeMcpState:
    def __init__(self, token: str, sessions=None) -> None:
        self.token = token
        self.sessions = list(sessions or [])
        self.session_id = "fake-mcp-session-001"
        self.requests = []


class _FakeMcpHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # noqa: A003 - silence test server logs
        return

    def _send_json(self, code: int, obj) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _send_sse(self, obj, sid: str = "") -> None:
        raw = ("event: message\ndata: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(raw)))
        if sid:
            self.send_header("Mcp-Session-Id", sid)
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self) -> None:  # noqa: N802 - stdlib hook
        state: _FakeMcpState = self.server.mcp_state  # type: ignore[attr-defined]
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8") if length else ""
        body = json.loads(raw) if raw else {}
        state.requests.append(
            {
                "path": self.path,
                "auth": self.headers.get("Authorization"),
                "sid": self.headers.get("Mcp-Session-Id"),
                "body": body,
            }
        )
        if self.headers.get("Authorization") != f"Bearer {state.token}":
            self._send_json(401, {"error": {"code": "TRANSPORT_AUTH_REQUIRED", "message": "auth required"}})
            return
        if self.path != "/mcp":
            self._send_json(404, {"error": "not found"})
            return
        method = body.get("method")
        rid = body.get("id")
        if method == "initialize":
            self._send_sse(
                {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "Godot AI", "version": "4.4.2"},
                    },
                },
                sid=state.session_id,
            )
            return
        if method == "notifications/initialized":
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.headers.get("Mcp-Session-Id") != state.session_id:
            self._send_json(400, {"error": {"code": "BAD_SESSION", "message": "session expired"}})
            return
        if method == "tools/list":
            self._send_sse(
                {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {"tools": [{"name": "session_manage"}, {"name": "editor_state"}, {"name": "script_create"}]},
                }
            )
            return
        if method == "tools/call":
            params = body.get("params") or {}
            name = params.get("name")
            arguments = params.get("arguments") or {}
            if name == "session_manage":
                payload = {"sessions": state.sessions, "count": len(state.sessions)}
                result = {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}], "isError": False}
            elif name == "editor_state":
                if not state.sessions:
                    result = {
                        "content": [
                            {
                                "type": "text",
                                "text": "PLUGIN_DISCONNECTED: No active Godot session is connected to this MCP server.",
                            }
                        ],
                        "isError": True,
                    }
                else:
                    result = {
                        "content": [{"type": "text", "text": json.dumps({"readiness": "ready", "project_name": "fake"})}],
                        "isError": False,
                    }
            else:
                result = {
                    "content": [{"type": "text", "text": json.dumps({"echo_tool": name, "args": arguments}, ensure_ascii=False)}],
                    "isError": False,
                }
            self._send_sse({"jsonrpc": "2.0", "id": rid, "result": result})
            return
        self._send_json(400, {"error": {"code": "BAD_METHOD", "message": str(method)}})


class EnginePluginGodotHtmlTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="engine-plugin-test-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self._old_global = getattr(registry_module, "_GLOBAL_REGISTRY", None)
        # 隔离宿主机 Godot 环境变量，避免本机 GODOT_BIN 等干扰探测与选优断言
        self._old_godot_env = {
            key: os.environ.get(key)
            for key in ("GODOT_BIN", "GODOT4_BIN", "GODOT_EXECUTABLE")
        }
        for key in self._old_godot_env:
            os.environ.pop(key, None)

        def _restore_godot_env():
            for key, value in self._old_godot_env.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

        self.addCleanup(_restore_godot_env)
        # 隔离 Godot AI MCP 能力目录，避免测试受本机 MCP 运行状态影响（按需求用 GODOT_AI_CAPABILITY_DIR）
        self.cap_dir = self.tmp / "godot-ai" / "capabilities"
        self.cap_dir.mkdir(parents=True, exist_ok=True)
        self._old_cap_dir = os.environ.get("GODOT_AI_CAPABILITY_DIR")
        os.environ["GODOT_AI_CAPABILITY_DIR"] = str(self.cap_dir)

        def _restore_env():
            if self._old_cap_dir is None:
                os.environ.pop("GODOT_AI_CAPABILITY_DIR", None)
            else:
                os.environ["GODOT_AI_CAPABILITY_DIR"] = self._old_cap_dir

        self.addCleanup(_restore_env)
        self.registry = EnginePluginRegistry(
            base_dir=REPO_ROOT,
            settings_path=self.tmp / "engine_plugins.json",
            auto_discover=True,
        )
        registry_module._GLOBAL_REGISTRY = self.registry
        self.addCleanup(self._restore_global)

    def _restore_global(self) -> None:
        registry_module._GLOBAL_REGISTRY = self._old_global

    def _dummy_session(self, tp):
        return SessionState(
            project_id="demo-game",
            spec_version="v1.0.0",
            canonical_sha256="0" * 64,
            scope_tier="micro_2d",
            handoff_dir=str(FIXTURE_V1),
            tech_profile=tp,
        )

    def _start_fake_mcp(self, token: str, sessions=None):
        state = _FakeMcpState(token, sessions=sessions)
        server = ThreadingHTTPServer(("127.0.0.1", 0), _FakeMcpHandler)
        server.mcp_state = state  # type: ignore[attr-defined]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server, thread, state

    def _write_capability(self, port: int, token: str) -> Path:
        cap = {
            "version": 1,
            "http": token,
            "websocket": "7a9e6d563c85973d8af516602679eff0897e41acd5e7ca8d39e2769448700350",
            "instance_nonce": "ea07ea67613c4a66976f68afa23bd345",
        }
        path = self.cap_dir / f"http-{port}.json"
        path.write_text(json.dumps(cap), encoding="utf-8")
        return path

    def _load_godot_plugin_module(self, name: str = "_test_godot_plugin_module"):
        path = REPO_ROOT / "plugins" / "engines" / "godot4-2d" / "plugin.py"
        spec = importlib.util.spec_from_file_location(name, path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_01_discovery_isolates_and_ships_two_execution_plugins(self) -> None:
        snap = self.registry.get_snapshot(probe_env=False)
        self.assertEqual(snap["load_errors"], [])
        ids = {p["plugin_id"]: p for p in snap["plugins"]}
        self.assertIn("web-canvas-ts", ids)
        self.assertIn("godot4-2d", ids)
        self.assertIn("html5-web", ids)
        self.assertFalse(ids["godot4-2d"]["enabled"])
        self.assertFalse(ids["html5-web"]["enabled"])
        self.assertEqual(snap["default_plugin_id"], "web-canvas-ts")
        self.assertEqual(snap["selection_mode"], "auto")
        godot_manifest = ids["godot4-2d"]["manifest"]
        self.assertEqual(godot_manifest["engine_family"], "godot")
        self.assertEqual(godot_manifest["integration_mode"], "godot_ai_mcp")
        self.assertTrue(godot_manifest["mcp_required"])
        self.assertFalse(godot_manifest["mcp_install_managed"])
        self.assertEqual(ids["html5-web"]["manifest"]["engine_family"], "web")
        self.assertIn("Godot", godot_manifest["name"])
        self.assertIn("HTML5", ids["html5-web"]["manifest"]["name"])

    def test_02_godot_plugin_profile_harness_and_validation(self) -> None:
        bundle = load_handoff_bundle(FIXTURE_V1)
        plugin = self.registry.resolve("godot4-2d")
        manifest = plugin.manifest()
        self.assertEqual(manifest.plugin_id, "godot4-2d")
        self.assertEqual(manifest.default_language, "gdscript")
        self.assertEqual(manifest.default_render, "godot_2d")
        self.assertTrue(manifest.capabilities.headless_replay)
        # 必须经用户自行安装的 Godot AI MCP 控制；本平台不代装/不配置 MCP
        self.assertEqual(manifest.integration_mode, "godot_ai_mcp")
        self.assertTrue(manifest.mcp_required)
        self.assertFalse(manifest.mcp_install_managed)
        self.assertEqual(manifest.mcp_plugin, "Godot AI (addons/godot_ai)")

        env = plugin.detect_environment()
        self.assertIn("Godot", env.tool_name)
        self.assertEqual(env.integration_mode, "godot_ai_mcp")
        self.assertTrue(env.mcp_required)
        self.assertFalse(env.mcp_installed)
        self.assertFalse(env.mcp_server_running)
        self.assertFalse(env.mcp_editor_connected)
        self.assertIn("MCP", env.mcp_note)
        self.assertIn("godot-ai-mcp", env.missing_tools)
        # 没有 MCP 时整体不可操作（即使本机装了 Godot）
        self.assertFalse(env.detected)

        tp = plugin.build_tech_profile(bundle)
        self.assertEqual(tp.engine_plugin_id, "godot4-2d")
        self.assertEqual(tp.language, "gdscript")
        self.assertEqual(tp.render, "godot_2d")
        self.assertEqual(tp.data_format, "json")
        self.assertEqual(tp.engine_config.get("control_channel"), "godot_ai_mcp")
        self.assertTrue(tp.engine_config.get("mcp_required"))
        self.assertFalse(tp.engine_config.get("mcp_install_managed"))
        self.assertIn("scenario_replay.gd", tp.runtime_harness["scenario_replay"])
        self.assertIn("--no-header", tp.runtime_harness["scenario_replay"])
        for key in ("build", "unit_test", "perf_probe", "save_load_roundtrip", "render_preview"):
            self.assertTrue(tp.runtime_harness.get(key), key)

        session = self._dummy_session(tp)
        ws = self.tmp / "godot_ws"
        files = plugin.inject_harness(session, ws)
        self.assertIn("game/project.godot", files)
        self.assertIn("game/src/main.gd", files)
        self.assertIn("game/tools/scenario_replay.gd", files)
        self.assertIn("game/package.json", files)
        self.assertIn("config_version=5", (ws / "game" / "project.godot").read_text(encoding="utf-8"))
        self.assertIn("[gd_scene", (ws / "game" / "scenes" / "main.tscn").read_text(encoding="utf-8"))
        self.assertIn("extends SceneTree", (ws / "game" / "tools" / "scenario_replay.gd").read_text(encoding="utf-8"))
        self.assertIn("extends Node2D", (ws / "game" / "src" / "main.gd").read_text(encoding="utf-8"))
        # 不安装/不写入任何 MCP 插件、autoload 或配置文件（MCP 由用户自行安装启用）
        self.assertFalse((ws / "addons").exists())
        self.assertFalse((ws / ".mcp.json").exists())
        self.assertNotIn("_mcp_game_helper", (ws / "game" / "project.godot").read_text(encoding="utf-8"))
        self.assertNotIn("godot_ai", (ws / "game" / "project.godot").read_text(encoding="utf-8"))

        # 再次注入保持幂等且不覆盖已自定义的 main.gd
        (ws / "game" / "src" / "main.gd").write_text("extends Node2D\n# custom gameplay\n", encoding="utf-8")
        plugin.inject_harness(session, ws)
        self.assertIn("custom gameplay", (ws / "game" / "src" / "main.gd").read_text(encoding="utf-8"))

        file_bytes = {
            p.relative_to(ws).as_posix(): p.read_bytes()
            for p in ws.rglob("*")
            if p.is_file()
        }
        self.assertEqual(plugin.validate_artifact_files("TECH", file_bytes, ws), [])
        bad = dict(file_bytes)
        bad["game/src/broken.gd"] = b"this is not gdscript"
        bad["game/data/bad.json"] = b"{not json"
        bad["game/bad.tscn"] = b"not a scene"
        errors = plugin.validate_artifact_files("TECH", bad, ws)
        self.assertTrue(any("broken.gd" in e for e in errors), errors)
        self.assertTrue(any("bad.json" in e for e in errors), errors)
        self.assertTrue(any("bad.tscn" in e for e in errors), errors)
        with_mcp = dict(file_bytes)
        with_mcp["game/project.godot"] = (
            '[application]\nconfig/name="x"\n[autoload]\n_mcp_game_helper="*res://addons/godot_ai/runtime/game_helper.gd"\n'
        ).encode("utf-8")
        mcp_errors = plugin.validate_artifact_files("TECH", with_mcp, ws)
        self.assertTrue(any("MCP" in e for e in mcp_errors), mcp_errors)

        addon = plugin.get_execution_prompt_addon("SYS", tp)
        self.assertIn("Godot", addon)
        self.assertIn("gdscript", addon.lower())
        self.assertIn("MCP", addon)

    def test_03_html5_plugin_profile_harness_validation_and_node_tools(self) -> None:
        bundle = load_handoff_bundle(FIXTURE_V1)
        plugin = self.registry.resolve("html5-web")
        manifest = plugin.manifest()
        self.assertEqual(manifest.plugin_id, "html5-web")
        self.assertEqual(manifest.engine_family, "web")
        self.assertEqual(manifest.default_language, "javascript")
        self.assertEqual(manifest.default_render, "html5_canvas")

        env = plugin.detect_environment()
        self.assertIn("HTML5", env.tool_name)

        tp = plugin.build_tech_profile(bundle)
        self.assertEqual(tp.engine_plugin_id, "html5-web")
        self.assertEqual(tp.platform, "web")
        self.assertEqual(tp.language, "javascript")
        self.assertEqual(tp.render, "html5_canvas")
        self.assertEqual(tp.runtime_harness["scenario_replay"], "node tools/scenario_replay.mjs {scenario_file}")
        for key in ("build", "unit_test", "perf_probe", "save_load_roundtrip", "render_preview"):
            self.assertTrue(tp.runtime_harness.get(key), key)

        session = self._dummy_session(tp)
        ws = self.tmp / "html_ws"
        files = plugin.inject_harness(session, ws)
        for rel in (
            "game/index.html",
            "game/src/main.js",
            "game/styles.css",
            "game/package.json",
            "game/tools/scenario_replay.mjs",
            "game/tools/build_check.mjs",
            "game/tools/run_smoke_tests.mjs",
            "game/tools/serve.mjs",
        ):
            self.assertIn(rel, files)
            self.assertTrue((ws / rel).is_file(), rel)
        pkg = json.loads((ws / "game" / "package.json").read_text(encoding="utf-8"))
        self.assertEqual(pkg["type"], "module")
        self.assertEqual(pkg["scripts"]["replay"], "node tools/scenario_replay.mjs")

        file_bytes = {
            p.relative_to(ws).as_posix(): p.read_bytes()
            for p in ws.rglob("*")
            if p.is_file()
        }
        self.assertEqual(plugin.validate_artifact_files("TECH", file_bytes, ws), [])
        bad = dict(file_bytes)
        bad["game/broken.html"] = b"plain text without html tag"
        bad["game/data/bad.json"] = b"{not json"
        errors = plugin.validate_artifact_files("TECH", bad, ws)
        self.assertTrue(any("broken.html" in e for e in errors), errors)
        self.assertTrue(any("bad.json" in e for e in errors), errors)

        node = shutil.which("node.exe") or shutil.which("node")
        if node:
            game_dir = ws / "game"
            # 真实构建检查与真实冒烟：必须实际执行并返回显式 passed=true。
            for cmd in (
                [node, "tools/build_check.mjs"],
                [node, "tools/run_smoke_tests.mjs"],
            ):
                proc = subprocess.run(
                    cmd,
                    cwd=str(game_dir),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=30,
                )
                self.assertEqual(proc.returncode, 0, f"{cmd}: {proc.stdout}\n{proc.stderr}")
                payload = json.loads(proc.stdout.strip().splitlines()[-1])
                self.assertIs(payload.get("passed"), True, payload)
                self.assertEqual(payload.get("engine"), "html5-web", payload)

            # 性能/存读档在骨架未提供真实钩子时必须显式 NOT_RUN，绝不能被当成真实通过。
            for cmd in (
                [node, "tools/perf_probe.mjs", "--fps", "60", "--seconds", "2"],
                [node, "tools/save_load_check.mjs"],
            ):
                proc = subprocess.run(
                    cmd,
                    cwd=str(game_dir),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=30,
                )
                self.assertEqual(proc.returncode, 0, f"{cmd}: {proc.stdout}\n{proc.stderr}")
                payload = json.loads(proc.stdout.strip().splitlines()[-1])
                self.assertEqual(payload.get("result"), "NOT_RUN", payload)
                self.assertEqual(payload.get("run_mode"), "NONE", payload)
                self.assertIs(payload.get("unsupported"), True, payload)
                # NOT_RUN 不得同时声明 passed=true，否则外部会误以为真实通过。
                self.assertIsNot(
                    payload.get("passed"),
                    True,
                    f"NOT_RUN 结果不得报告 passed=true: {payload}",
                )

            sys_dir = game_dir / "src" / "systems" / "sys-001"
            sys_dir.mkdir(parents=True, exist_ok=True)
            (sys_dir / "sys-001_system.json").write_text(
                json.dumps(
                    {
                        "req_id": "SYS-001",
                        "inputs": ["IN_A"],
                        "transitions": [
                            {"on_input": "IN_A", "set_state": {"ST_X": 1}, "emit_events": ["EVT_X"]}
                        ],
                    }
                ),
                encoding="utf-8",
            )
            scenario = {
                "schema_version": "scenario/v1",
                "scenario_id": "SYS-001-S01",
                "req_id": "SYS-001",
                "covers": ["SYS-001-AC1"],
                "initial_state": {"ST_X": 0},
                "steps": [{"frame": 1, "actions": [{"input": "IN_A"}]}],
                "expect": {"final_state": {"ST_X": 1}, "events_include": ["EVT_X"]},
            }
            scen_file = self.tmp / "scenario.json"
            scen_file.write_text(json.dumps(scenario), encoding="utf-8")
            proc = subprocess.run(
                [node, "tools/scenario_replay.mjs", str(scen_file)],
                cwd=str(game_dir),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            result = json.loads(proc.stdout.strip().splitlines()[-1])
            self.assertIs(result["passed"], True, result)
            self.assertEqual(result["scenario_id"], "SYS-001-S01")
            self.assertEqual(result["covers"], ["SYS-001-AC1"])
            self.assertEqual(result["final_state"], {"ST_X": 1}, result)
            self.assertIn("EVT_X", result["emitted_events"], result)

            # 期望不匹配时必须真实失败，而不是恒绿。
            bad_scenario = dict(scenario)
            bad_scenario["scenario_id"] = "SYS-001-S02"
            bad_scenario["expect"] = {"final_state": {"ST_X": 99}, "events_include": ["EVT_X"]}
            bad_file = self.tmp / "scenario_bad.json"
            bad_file.write_text(json.dumps(bad_scenario), encoding="utf-8")
            proc_bad = subprocess.run(
                [node, "tools/scenario_replay.mjs", str(bad_file)],
                cwd=str(game_dir),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
            self.assertEqual(proc_bad.returncode, 0, proc_bad.stderr)
            bad_result = json.loads(proc_bad.stdout.strip().splitlines()[-1])
            self.assertIs(bad_result["passed"], False, bad_result)
            self.assertTrue(bad_result["errors"], bad_result)

    def test_03b_html5_perf_and_save_load_real_hooks_pass_and_fail_honestly(self) -> None:
        """提供真实 perf_probe/save_load 钩子后必须走 REAL 执行，且失败要真实失败。"""
        node = shutil.which("node.exe") or shutil.which("node")
        if not node:
            self.skipTest("需要本机 Node.js 才能执行 html5-web 非功能钩子")
        bundle = load_handoff_bundle(FIXTURE_V1)
        plugin = self.registry.resolve("html5-web")
        tp = plugin.build_tech_profile(bundle)
        ws = self.tmp / "html_ws_real_hooks"
        plugin.inject_harness(self._dummy_session(tp), ws)
        game_dir = ws / "game"

        perf_hook = game_dir / "src" / "perf_probe.mjs"
        perf_hook.write_text(
            "export function runPerfProbe() { return { passed: true, worst_frame_ms: 4.2 }; }\n",
            encoding="utf-8",
        )
        proc = subprocess.run(
            [node, "tools/perf_probe.mjs", "--fps", "60", "--seconds", "2"],
            cwd=str(game_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, f"{proc.stdout}\n{proc.stderr}")
        payload = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(payload.get("result"), "PASS", payload)
        self.assertEqual(payload.get("run_mode"), "REAL", payload)
        self.assertIs(payload.get("passed"), True, payload)
        self.assertEqual(payload.get("worst_frame_ms"), 4.2, payload)

        perf_hook.write_text(
            "export function runPerfProbe() { return { passed: false, worst_frame_ms: 99.9 }; }\n",
            encoding="utf-8",
        )
        proc_fail = subprocess.run(
            [node, "tools/perf_probe.mjs", "--fps", "60", "--seconds", "2"],
            cwd=str(game_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        self.assertNotEqual(proc_fail.returncode, 0, proc_fail.stdout)
        failed = json.loads(proc_fail.stdout.strip().splitlines()[-1])
        self.assertEqual(failed.get("result"), "FAIL", failed)
        self.assertEqual(failed.get("run_mode"), "REAL", failed)
        self.assertIs(failed.get("passed"), False, failed)

        save_hook = game_dir / "src" / "save_load.mjs"
        save_hook.write_text(
            "export function saveState(s) { return JSON.stringify(s); }\n"
            "export function loadState(t) { return JSON.parse(t); }\n",
            encoding="utf-8",
        )
        proc_sl = subprocess.run(
            [node, "tools/save_load_check.mjs"],
            cwd=str(game_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        self.assertEqual(proc_sl.returncode, 0, f"{proc_sl.stdout}\n{proc_sl.stderr}")
        sl_payload = json.loads(proc_sl.stdout.strip().splitlines()[-1])
        self.assertEqual(sl_payload.get("result"), "PASS", sl_payload)
        self.assertEqual(sl_payload.get("run_mode"), "REAL", sl_payload)
        self.assertIs(sl_payload.get("passed"), True, sl_payload)

        # 损坏的往返实现必须失败。
        save_hook.write_text(
            "export function saveState(s) { return JSON.stringify({ ...s, state: { broken: true } }); }\n"
            "export function loadState(t) { return JSON.parse(t); }\n",
            encoding="utf-8",
        )
        proc_sl_bad = subprocess.run(
            [node, "tools/save_load_check.mjs"],
            cwd=str(game_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        self.assertNotEqual(proc_sl_bad.returncode, 0, proc_sl_bad.stdout)
        sl_bad = json.loads(proc_sl_bad.stdout.strip().splitlines()[-1])
        self.assertEqual(sl_bad.get("result"), "FAIL", sl_bad)
        self.assertEqual(sl_bad.get("run_mode"), "REAL", sl_bad)
        self.assertIs(sl_bad.get("passed"), False, sl_bad)

    def test_03c_html_family_plugins_delegate_capture_visual_frames(self) -> None:
        """HTML 家族插件必须把关键帧采集委托给共享 CDP 采集器，并透传引擎与视觉合同。"""
        sentinel = object()
        for plugin_id in ("html5-web", "web-canvas-ts"):
            plugin = self.registry.resolve(plugin_id)
            self.assertIsNotNone(plugin, plugin_id)
            out_dir = self.tmp / f"visual_out_{plugin_id}"
            with patch(
                "execution_plane.html_release_entry.capture_html_visual_bundle",
                return_value=sentinel,
            ) as captured:
                result = plugin.capture_visual_frames(
                    self.tmp / "ws",
                    contract={"render_mode": "procedural_vector"},
                    output_dir=out_dir,
                    timeout_sec=12,
                )
            self.assertIs(result, sentinel)
            self.assertEqual(captured.call_count, 1)
            kwargs = captured.call_args.kwargs
            self.assertEqual(kwargs.get("engine"), plugin_id)
            self.assertEqual(
                kwargs.get("visual_style_contract"),
                {"render_mode": "procedural_vector"},
            )
            self.assertIsNone(kwargs.get("contract"))
            self.assertEqual(kwargs.get("timeout_sec"), 12)

            # 发布合同字典（非视觉合同）必须走 contract 参数，而非视觉合同。
            release_contract = {"schema_version": "release_contract/v1", "browser_cases": []}
            with patch(
                "execution_plane.html_release_entry.capture_html_visual_bundle",
                return_value=sentinel,
            ) as captured_release:
                plugin.capture_visual_frames(
                    self.tmp / "ws",
                    contract=release_contract,
                    output_dir=out_dir,
                    timeout_sec=6,
                )
            kwargs = captured_release.call_args.kwargs
            self.assertEqual(kwargs.get("engine"), plugin_id)
            self.assertEqual(kwargs.get("contract"), release_contract)
            self.assertIsNone(kwargs.get("visual_style_contract"))

    def test_03d_godot_plugin_delegates_capture_visual_frames(self) -> None:
        """Godot 插件必须把离屏关键帧采集委托给共享 GL Compatibility 采集器。"""
        plugin = self.registry.resolve("godot4-2d")
        self.assertIsNotNone(plugin)
        sentinel = object()
        out_dir = self.tmp / "visual_out_godot"
        with patch(
            "execution_plane.godot_release_entry.capture_godot_visual_frames",
            return_value=sentinel,
        ) as captured:
            result = plugin.capture_visual_frames(
                self.tmp / "ws_godot",
                contract={"render_mode": "procedural_vector"},
                output_dir=out_dir,
                timeout_sec=12,
            )
        self.assertIs(result, sentinel)
        self.assertEqual(captured.call_count, 1)
        args, kwargs = captured.call_args
        self.assertEqual(str(args[0]), str(self.tmp / "ws_godot"))
        self.assertEqual(
            kwargs.get("visual_style_contract"),
            {"render_mode": "procedural_vector"},
        )
        self.assertIsNone(kwargs.get("contract"))
        self.assertEqual(kwargs.get("timeout_sec"), 12)
        self.assertEqual(str(kwargs.get("output_dir")), str(out_dir))

    def test_04_enabling_plugin_auto_selects_tech_stack_for_new_projects(self) -> None:
        snap = self.registry.set_enabled("godot4-2d", True)
        self.assertEqual(snap["default_plugin_id"], "godot4-2d")
        self.assertEqual(snap["selection_mode"], "explicit")
        obs_engine = OrchestratorEngine(
            {"state_root": str(self.tmp / "orch_state"), "workspace_root": str(self.tmp / "orch_ws")},
            base_dir=REPO_ROOT,
            force_mock=True,
        )
        session, mode = obs_engine.load_project(FIXTURE_V1)
        self.assertEqual(mode, "NEW")
        self.assertEqual(session.tech_profile.engine_plugin_id, "godot4-2d")
        self.assertEqual(session.tech_profile.language, "gdscript")
        confirmed = obs_engine.apply_gate_decision(session.project_id, "G1", {"note": "godot"})
        self.assertEqual(confirmed.tech_profile.engine_plugin_id, "godot4-2d")
        main_ws = obs_engine.workspace_mgr.main_workspace(session.project_id)
        self.assertIn("engine_plugin_id: godot4-2d", (main_ws / "contracts" / "tech_profile.yaml").read_text(encoding="utf-8"))

        snap = self.registry.set_enabled("html5-web", True)
        self.assertEqual(snap["default_plugin_id"], "html5-web")
        obs_engine2 = OrchestratorEngine(
            {"state_root": str(self.tmp / "orch_state2"), "workspace_root": str(self.tmp / "orch_ws2")},
            base_dir=REPO_ROOT,
            force_mock=True,
        )
        session2, _ = obs_engine2.load_project(FIXTURE_V1)
        self.assertEqual(session2.tech_profile.engine_plugin_id, "html5-web")
        self.assertEqual(session2.tech_profile.render, "html5_canvas")

        snap = self.registry.set_enabled("html5-web", False)
        self.assertEqual(snap["default_plugin_id"], "godot4-2d")
        snap = self.registry.set_enabled("godot4-2d", False)
        self.assertEqual(snap["default_plugin_id"], "web-canvas-ts")
        self.assertIsNone(self.registry.get("godot4-2d"))

        self.registry.set_enabled("html5-web", True)
        reg2 = EnginePluginRegistry(base_dir=REPO_ROOT, settings_path=self.tmp / "engine_plugins.json")
        ids = {p["plugin_id"]: p for p in reg2.get_snapshot(probe_env=False)["plugins"]}
        self.assertEqual(reg2.default_plugin_id, "html5-web")
        self.assertTrue(ids["html5-web"]["enabled"])
        self.assertFalse(ids["godot4-2d"]["enabled"])

    def test_05_godot_mcp_client_status_sessions_calls_and_errors(self) -> None:
        plugin = self.registry.resolve("godot4-2d")
        module = self._load_godot_plugin_module()
        # 1) 未安装 MCP：状态如实返回未安装，控制调用报 MCP_NOT_INSTALLED，且绝不自行创建 MCP 文件
        empty_status = plugin.mcp_status()
        self.assertFalse(empty_status["installed"])
        self.assertFalse(empty_status["server_running"])
        self.assertFalse(empty_status["editor_connected"])
        self.assertFalse(empty_status["operable"])
        self.assertTrue(empty_status["mcp_required"])
        self.assertFalse(empty_status["mcp_install_managed"])
        self.assertEqual(list(self.cap_dir.glob("http-*.json")), [])
        with self.assertRaises(Exception) as ctx_missing:
            plugin.mcp_list_sessions()
        self.assertEqual(getattr(ctx_missing.exception, "code", ""), "MCP_NOT_INSTALLED")

        # 2) 假 Godot AI MCP 服务（无编辑器会话）：可握手、可列会话，但控制工具报 MCP_EDITOR_NOT_CONNECTED
        server, _thread, state = self._start_fake_mcp("tok-valid-001", sessions=[])
        port = server.server_port
        self._write_capability(port, "tok-valid-001")
        status = plugin.mcp_status()
        self.assertTrue(status["installed"])
        self.assertTrue(status["server_running"])
        self.assertFalse(status["editor_connected"])
        self.assertEqual(status["endpoint"], f"http://127.0.0.1:{port}/mcp")
        self.assertEqual(plugin.mcp_list_sessions(), [])
        with self.assertRaises(Exception) as ctx_nosession:
            plugin.get_editor_state()
        self.assertEqual(getattr(ctx_nosession.exception, "code", ""), "MCP_EDITOR_NOT_CONNECTED")
        self.assertTrue(any(req["auth"] == "Bearer tok-valid-001" for req in state.requests))

        # 3) 有编辑器会话：会话可见，任意 MCP 工具可调用并解析返回数据
        state.sessions.append(
            {
                "session_id": "fake-game@1234567890abcdef",
                "name": "fake-game",
                "project_path": "C:/tmp/fake-game/",
                "editor_pid": 4321,
            }
        )
        plugin._reset_mcp_client()
        sessions = plugin.mcp_list_sessions()
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]["session_id"], "fake-game@1234567890abcdef")
        status2 = plugin.mcp_status()
        self.assertTrue(status2["editor_connected"])
        self.assertEqual(status2["sessions"][0]["name"], "fake-game")
        created = plugin.mcp_call("script_create", {"path": "res://src/demo.gd", "content": "extends Node\n"})
        self.assertTrue(created["ok"])
        self.assertEqual(created["data"]["echo_tool"], "script_create")
        self.assertEqual(created["data"]["args"]["path"], "res://src/demo.gd")
        editor_state = plugin.get_editor_state()
        self.assertEqual(editor_state["data"]["readiness"], "ready")

        # 4) 错误令牌：服务不可用（401），状态如实反映服务不可达；控制调用失败
        server2, _thread2, _state2 = self._start_fake_mcp("tok-other-002")
        for stale in self.cap_dir.glob("http-*.json"):
            stale.unlink()
        self._write_capability(server2.server_port, "tok-wrong-003")
        plugin._reset_mcp_client()
        status3 = plugin.mcp_status()
        self.assertTrue(status3["installed"])
        self.assertFalse(status3["server_running"])
        with self.assertRaises(Exception) as ctx_auth:
            plugin.mcp_list_sessions()
        self.assertIn(getattr(ctx_auth.exception, "code", ""), {"MCP_SERVER_UNREACHABLE", "MCP_AUTH_FAILED"})

    def test_06_godot_detection_real_machine_env_override_ranking_and_missing(self) -> None:
        plugin = self.registry.resolve("godot4-2d")
        module = self._load_godot_plugin_module("_test_godot_plugin_module_detect")
        # 1) 本机引擎探测（隔离 MCP 目录）：能识别本机 Godot 4 CLI；但没有 MCP 时整体为不可操作
        candidates = module._discover_godot_candidates()
        real_status = plugin.detect_environment(force=True)
        selected = module._select_godot_install(None, candidates)
        if selected.get("detected"):
            self.assertTrue(real_status.executable_path, real_status.model_dump_json())
            self.assertTrue(real_status.version.startswith("4."), real_status.version)
            selected_exe = Path(selected["exe"])
            console_available = selected_exe.name.lower().endswith("_console.exe")
            if not console_available and selected_exe.name.lower().endswith(".exe"):
                sibling = selected_exe.with_name(selected_exe.name[:-4] + "_console.exe")
                try:
                    console_available = sibling.is_file()
                except OSError:
                    console_available = False
            if os.name == "nt" and console_available:
                self.assertTrue(real_status.executable_path.lower().endswith("_console.exe"), real_status.executable_path)
            self.assertFalse(real_status.detected)
            self.assertFalse(real_status.mcp_installed)
            self.assertIn("godot-ai-mcp", real_status.missing_tools)
            self.assertIn("MCP", real_status.notes)
        else:
            self.assertEqual(real_status.executable_path, "")
            self.assertFalse(real_status.detected)

        # 2) 同一台机器，如果 MCP 服务与编辑器会话存在 → 环境整体可用
        server, _thread, state = self._start_fake_mcp(
            "tok-detection",
            sessions=[{"session_id": "demo@abcdef0123456789", "name": "demo", "project_path": "C:/demo/"}],
        )
        self._write_capability(server.server_port, "tok-detection")
        with_mcp = plugin.detect_environment(force=True)
        self.assertTrue(with_mcp.mcp_installed)
        self.assertTrue(with_mcp.mcp_server_running)
        self.assertTrue(with_mcp.mcp_editor_connected)
        self.assertEqual(with_mcp.mcp_sessions, 1)
        self.assertEqual(with_mcp.mcp_endpoint, f"http://127.0.0.1:{server.server_port}/mcp")
        self.assertTrue(with_mcp.mcp_required)
        self.assertIn("Godot AI MCP", with_mcp.notes)
        if candidates:
            self.assertTrue(with_mcp.detected, with_mcp.model_dump_json())
        for cap in self.cap_dir.glob("http-*.json"):
            cap.unlink()

        # 3) 文件名版本排序：多版本并存时选择更高版本
        fake_dir = self.tmp / "fake_godot_versions"
        fake_dir.mkdir()
        old = fake_dir / "Godot_v4.5.1-stable_win64_console.exe"
        new = fake_dir / "Godot_v4.7.2-stable_win64_console.exe"
        old.write_bytes(b"")
        new.write_bytes(b"")
        selected = module._select_godot_install(None, [old, new])
        self.assertTrue(selected["detected"])
        self.assertIn("4.7.2", selected["version"])
        self.assertEqual(Path(selected["exe"]).name, new.name)

        # 4) GODOT_BIN 显式覆盖最高优先，且指向主程序时自动优先使用同目录 console 包装器
        override_dir = self.tmp / "override_godot"
        override_dir.mkdir()
        main_exe = override_dir / "Godot_v4.9.9-stable_win64.exe"
        console_exe = override_dir / "Godot_v4.9.9-stable_win64_console.exe"
        main_exe.write_bytes(b"")
        console_exe.write_bytes(b"")
        with patch.object(module, "_is_windows", return_value=True), \
                patch.dict(os.environ, {"GODOT_BIN": str(main_exe)}):
            overridden = module.Godot4Plugin().detect_environment(force=True)
        self.assertTrue(overridden.executable_path.lower().endswith("_console.exe"), overridden.executable_path)

        self.assertEqual(Path(overridden.executable_path), console_exe.resolve())
        self.assertIn("4.9.9", overridden.version)
        self.assertFalse(overridden.detected)  # 没有 MCP 仍不可操作

        # 5) Godot 与 MCP 均未安装：如实返回未安装与安装指引（不假装修复/安装 MCP）
        fresh_module = self._load_godot_plugin_module("_test_godot_plugin_module_missing")
        with patch.object(fresh_module, "_resolve_env_override", return_value=None), patch.object(
            fresh_module, "_discover_godot_candidates", return_value=[]
        ):
            missing = fresh_module.Godot4Plugin().detect_environment(force=True)
        self.assertFalse(missing.detected)
        self.assertEqual(missing.missing_tools, ["godot", "godot-ai-mcp"])
        self.assertIn("Godot 4", missing.install_hint)
        self.assertIn("MCP", missing.install_hint)
        self.assertFalse(missing.mcp_installed)
        self.assertIn("未检测到 Godot 4", missing.notes)
        self.assertIn("未检测到 Godot AI MCP", missing.notes)

    def test_10_godot_exe_filtering_and_console_ranking(self) -> None:
        module = self._load_godot_plugin_module("_test_godot_plugin_module_filtering")
        exe_dir = self.tmp / "win_filter"
        exe_dir.mkdir(parents=True, exist_ok=True)
        good_main = exe_dir / "Godot_v4.7.2-stable_win64.exe"
        good_console = exe_dir / "Godot_v4.7.2-stable_win64_console.exe"
        installer = exe_dir / "GodotInstaller.exe"
        uninstaller = exe_dir / "Godot_uninstall.exe"
        mcp = exe_dir / "godot-ai-mcp.exe"
        for path in (good_main, good_console, installer, uninstaller, mcp):
            path.write_bytes(b"")
        with patch.object(module, "_is_windows", return_value=True):
            self.assertTrue(module._looks_like_godot_exe(good_main))
            self.assertTrue(module._looks_like_godot_exe(good_console))
            self.assertFalse(module._looks_like_godot_exe(installer))
            self.assertFalse(module._looks_like_godot_exe(uninstaller))
            self.assertFalse(module._looks_like_godot_exe(mcp))

        # 同版本优先选择 _console.exe（即使其路径更长，console 优先级也必须先于路径长度 tie-breaker）
        main_only_dir = self.tmp / "a"
        console_dir = self.tmp / "b" / "nested_console_dir"
        main_only_dir.mkdir(parents=True)
        console_dir.mkdir(parents=True)
        main_exe = main_only_dir / "Godot_v4.7.2-stable_win64.exe"
        console_exe = console_dir / "Godot_v4.7.2-stable_win64_console.exe"
        main_exe.write_bytes(b"")
        console_exe.write_bytes(b"")
        with patch.object(module, "_probe_version", return_value=""), patch.object(
            module, "_is_windows", return_value=True
        ):
            selected = module._select_godot_install(None, [main_exe, console_exe])
        self.assertTrue(selected["detected"], selected)
        self.assertEqual(Path(selected["exe"]), console_exe.resolve())
        self.assertTrue(selected["exe"].lower().endswith("_console.exe"), selected["exe"])

    def test_07_real_godot_cli_build_smoke_and_scenario_replay(self) -> None:
        plugin = self.registry.resolve("godot4-2d")
        env = plugin.detect_environment(force=True)
        if not env.executable_path:
            self.skipTest("本机未检测到 Godot 4 CLI")
        bundle = load_handoff_bundle(FIXTURE_V1)
        tp = plugin.build_tech_profile(bundle)
        self.assertIn(Path(env.executable_path).name, tp.runtime_harness["unit_test"])
        session = self._dummy_session(tp)
        ws = self.tmp / "godot_real_ws"
        plugin.inject_harness(session, ws)
        game_dir = ws / "game"
        for key in ("build", "unit_test"):
            cmd = tp.runtime_harness[key]
            proc = subprocess.run(cmd, shell=True, cwd=str(ws), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180)
            self.assertEqual(proc.returncode, 0, f"{key} failed: {proc.stdout}\n{proc.stderr}")
        sys_dir = game_dir / "src" / "systems" / "sys-001"
        sys_dir.mkdir(parents=True, exist_ok=True)
        (sys_dir / "sys-001_system.json").write_text(
            json.dumps(
                {
                    "req_id": "SYS-001",
                    "inputs": ["IN_A"],
                    "initial_state": {"ST_X": 2, "phase": "playing"},
                    "transitions": [
                        {
                            "on_input": "IN_A",
                            "set_state": {"ST_X": "+1"},
                            "clamp": {"ST_X": [0, 3]},
                        },
                        {
                            "when_state": {"ST_X": {"gte": 1, "lt": 2}},
                            "emit_events": ["EVT_X"],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        from se_contracts.scenario_runner import run_scenarios_replay_with_evidence
        from se_contracts.schemas import ScenarioExpect, ScenarioSpec, ScenarioStep

        scenario = ScenarioSpec(
            scenario_id="SYS-001-S01",
            req_id="SYS-001",
            covers=["SYS-001-AC1"],
            initial_state={"ST_X": 0},
            steps=[ScenarioStep(frame=1, actions=[{"inject_event": "EVT_IN"}, {"input": "IN_A"}])],
            expect=ScenarioExpect(final_state={"ST_X": 1, "phase": "playing"},
                                  events_include=["EVT_X"], events_exclude=["EVT_IN"]),
        )
        ok, errs, ev = run_scenarios_replay_with_evidence(
            [scenario],
            ws,
            "SYS-001",
            replay_cmd=tp.runtime_harness["scenario_replay"],
            is_mock_mode=False,
        )
        self.assertTrue(ok, errs)
        self.assertEqual(ev["run_mode"], "REAL", ev)
        self.assertTrue(ev["per_scenario_results"][0]["passed"], ev)

    def test_08_launch_editor_requires_user_installed_mcp_and_never_installs(self) -> None:
        plugin = self.registry.resolve("godot4-2d")
        proj = self.tmp / "client_godot_project"
        proj.mkdir()
        project_text = 'config_version=5\n\n[application]\nconfig/name="client-proj"\nrun/main_scene="res://main.tscn"\n'
        (proj / "project.godot").write_text(project_text, encoding="utf-8")

        # 1) 项目未安装 Godot AI MCP 插件：launch_editor 必须拒绝，且不能替用户创建 addons/ 或修改 project.godot
        with self.assertRaises(Exception) as ctx_missing:
            plugin.launch_editor(proj, wait_seconds=1)
        self.assertEqual(getattr(ctx_missing.exception, "code", ""), "MCP_NOT_INSTALLED")
        self.assertFalse((proj / "addons").exists())
        self.assertFalse((proj / ".mcp.json").exists())
        self.assertEqual((proj / "project.godot").read_text(encoding="utf-8"), project_text)
        inspected = plugin.inspect_project_mcp(proj)
        self.assertFalse(inspected["addon_installed"])
        self.assertFalse(inspected["addon_enabled"])

        # 2) 仅存在 addon 目录但未在 project.godot [editor_plugins] 启用：拒绝启动且不代用户启用
        addon_dir = proj / "addons" / "godot_ai"
        addon_dir.mkdir(parents=True)
        (addon_dir / "plugin.cfg").write_text('[plugin]\nname="Godot AI"\nscript="plugin.gd"\n', encoding="utf-8")
        with self.assertRaises(Exception) as ctx_disabled:
            plugin.launch_editor(proj, wait_seconds=1)
        self.assertEqual(getattr(ctx_disabled.exception, "code", ""), "MCP_NOT_ENABLED")
        self.assertEqual((proj / "project.godot").read_text(encoding="utf-8"), project_text)
        status_with_project = plugin.mcp_status(proj)
        self.assertIn("project", status_with_project)
        self.assertFalse(status_with_project["project_mcp_ready"])

        # 3) 用户已自行启用 MCP 插件：只读检查识别为已就绪（不修改文件）
        enabled_text = project_text + '\n[editor_plugins]\nenabled=PackedStringArray("res://addons/godot_ai/plugin.cfg")\n'
        (proj / "project.godot").write_text(enabled_text, encoding="utf-8")
        inspected_ready = plugin.inspect_project_mcp(proj)
        self.assertTrue(inspected_ready["addon_installed"])
        self.assertTrue(inspected_ready["addon_enabled"])
        self.assertTrue(plugin.mcp_status(proj)["project_mcp_ready"])
        self.assertEqual((proj / "project.godot").read_text(encoding="utf-8"), enabled_text)

    def test_09_real_godot_ai_mcp_if_running(self) -> None:
        # 真实本机 Godot AI MCP（若正在运行）：验证能发现并握手；未运行时跳过
        plugin = self.registry.resolve("godot4-2d")
        with patch.dict(os.environ, {"GODOT_AI_CAPABILITY_DIR": ""}):
            status = plugin.mcp_status()
            if not status["server_running"]:
                self.skipTest("本机未运行 Godot AI MCP 服务")
            self.assertTrue(status["installed"])
            self.assertTrue(status["mcp_required"])
            self.assertFalse(status["mcp_install_managed"])
            self.assertTrue(status["endpoint"].endswith("/mcp"))
            try:
                sessions = plugin.mcp_list_sessions()
            except Exception as exc:
                # 外部 MCP 服务可能在并行任务中启停/会话过期；这是环境抖动而非本仓库逻辑失败。
                self.skipTest(f"本机 Godot AI MCP 会话瞬态不可用: {exc}")
            self.assertIsInstance(sessions, list)


if __name__ == "__main__":
    unittest.main()
