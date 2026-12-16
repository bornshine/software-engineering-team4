#!/usr/bin/env python3
"""Command-line bridge for controlling Godot through the Godot AI MCP plugin.

本脚本是「本系统控制 Godot 软件」的独立工具入口：
- 只连接用户自行安装的 Godot AI MCP（addons/godot_ai），绝不安装/配置任何 MCP；
- 未安装 MCP 或未连接 Godot 编辑器时返回稳定错误码，不假裝可操作。

Examples:
  python plugins/engines/godot4-2d/mcp_bridge.py status --project workspace/xiyou/game
  python plugins/engines/godot4-2d/mcp_bridge.py sessions
  python plugins/engines/godot4-2d/mcp_bridge.py launch --project D:/MyGodotGame --wait 60
  python plugins/engines/godot4-2d/mcp_bridge.py call editor_state
  python plugins/engines/godot4-2d/mcp_bridge.py call script_create --args '{"path":"res://src/demo.gd","content":"extends Node\\n"}'
"""

from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path
import sys
from typing import Any, Dict

PLUGIN_DIR = Path(__file__).resolve().parent
REPO_ROOT = PLUGIN_DIR.parents[2]
if str(REPO_ROOT) not in sys.path and (REPO_ROOT / "engine_plugins").is_dir():
    sys.path.insert(0, str(REPO_ROOT))


def _load_plugin_module():
    mod_name = "_se_godot4_plugin_module"
    existing = sys.modules.get(mod_name)
    if existing is not None:
        return existing
    plugin_path = PLUGIN_DIR / "plugin.py"
    spec = importlib.util.spec_from_file_location(mod_name, str(plugin_path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载 Godot 插件: {plugin_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


def _emit(payload: Dict[str, Any], *, exit_code: int = 0) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    print(text)
    raise SystemExit(exit_code)


def _error_payload(exc: Exception) -> Dict[str, Any]:
    code = getattr(exc, "code", "BRIDGE_ERROR")
    message = getattr(exc, "message", str(exc))
    details = getattr(exc, "details", {})
    return {"ok": False, "error": {"code": code, "message": message, "details": details}}


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description="Godot AI MCP control bridge (never installs MCP)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="Show Godot engine + Godot AI MCP availability")
    p_status.add_argument("--project", type=Path, default=None, help="Optional Godot project dir to check addon status")

    p_sessions = sub.add_parser("sessions", help="List connected Godot editor sessions via Godot AI MCP")

    p_call = sub.add_parser("call", help="Call any Godot AI MCP tool")
    p_call.add_argument("tool", help="MCP tool name, e.g. editor_state / script_create / scene_get_hierarchy")
    p_call.add_argument("--args", default="{}", help="JSON object passed as tool arguments")
    p_call.add_argument("--args-file", type=Path, default=None, help="Read tool arguments JSON object from a UTF-8 file")
    p_call.add_argument("--session", default="", help="Optional session_id to include")

    p_launch = sub.add_parser("launch", help="Launch Godot editor for a project that already has Godot AI MCP installed/enabled")
    p_launch.add_argument("--project", type=Path, required=True, help="Godot project directory (must contain project.godot)")
    p_launch.add_argument("--wait", type=float, default=60.0, help="Seconds to wait for MCP editor session")

    p_state = sub.add_parser("editor-state", help="Read current Godot editor state via MCP")
    p_state.add_argument("--session", default="")

    args = parser.parse_args(argv)
    try:
        module = _load_plugin_module()
    except Exception as exc:  # pragma: no cover - import failure
        _emit({"ok": False, "error": {"code": "PLUGIN_LOAD_FAILED", "message": str(exc), "details": {}}}, exit_code=1)
    plugin = module.Godot4Plugin()

    try:
        if args.command == "status":
            status = plugin.mcp_status(args.project)
            _emit({"ok": True, "status": status}, exit_code=0 if status.get("operable") else 1)
        elif args.command == "sessions":
            sessions = plugin.mcp_list_sessions()
            _emit({"ok": True, "count": len(sessions), "sessions": sessions})
        elif args.command == "editor-state":
            result = plugin.get_editor_state(args.session)
            _emit({"ok": True, "result": result})
        elif args.command == "call":
            raw_args = args.args or "{}"
            if args.args_file is not None:
                try:
                    raw_args = Path(args.args_file).read_text(encoding="utf-8")
                except OSError as exc:
                    _emit({"ok": False, "error": {"code": "INVALID_ARGS", "message": f"无法读取 --args-file: {exc}", "details": {}}}, exit_code=1)
            try:
                tool_args = json.loads(raw_args)
            except json.JSONDecodeError as exc:
                _emit({"ok": False, "error": {"code": "INVALID_ARGS", "message": f"--args/--args-file 不是合法 JSON: {exc}", "details": {}}}, exit_code=1)
            if not isinstance(tool_args, dict):
                _emit({"ok": False, "error": {"code": "INVALID_ARGS", "message": "--args 必须是 JSON 对象。", "details": {}}}, exit_code=1)
            if args.session:
                tool_args.setdefault("session_id", args.session)
            result = plugin.mcp_call(args.tool, tool_args)
            _emit({"ok": True, "result": result})
        elif args.command == "launch":
            result = plugin.launch_editor(args.project, wait_seconds=args.wait)
            _emit({"ok": True, "result": result})
    except Exception as exc:
        _emit(_error_payload(exc), exit_code=1)


if __name__ == "__main__":
    main()
