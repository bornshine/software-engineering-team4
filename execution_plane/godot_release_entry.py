"""Exercise the shipped Godot entry headlessly (real main scene, real input drive).

Producer contract (what the shipped game must expose on its main-scene root
node; the plugin skeleton in ``plugins/engines/godot4-2d`` already does):

- ``var se_state: String`` — current observable game state, e.g. ``"playing"``
  initially and a terminal value such as ``"won"`` / ``"lost"`` at game end.
  A ``func se_get_state() -> String`` method is accepted instead.
- ``func se_drive(action: String) -> void`` — apply one named core
  interaction (the equivalent of the player input that action names, e.g.
  ``"finish"``, ``"move_left"``, ``"confirm"``).  It must drive the real game
  logic, not just flip ``se_state``: the release gate only proves the entry
  is playable end-to-end, scenario replay proves the rules.

This is the Godot half of real-entry/v1 (see
``se_contracts.entry_contract``); a deterministic pre-check scans the
shipped scripts for ``se_state``/``se_drive`` and fails fast with
contract-pointing errors before the engine is even launched.

The gate copies ``game/`` to a temp dir (the checkout is never dirtied),
imports the project headlessly, then runs an injected harness that
instantiates the configured main scene, asserts each approved step's
``before`` state, drives the action, waits frames, and asserts ``after``.
At least one case must end in a terminal ``win``/``loss`` outcome; that is
enforced by ``release_contract.ReleaseContract``.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from tempfile import TemporaryDirectory
from typing import Any, Dict, List, Optional, Tuple
from tempfile import mkdtemp

from engine_plugins.contracts import VisualCaptureBundle, VisualFrameRecord
from se_contracts.entry_contract import (
    check_godot_entry_contract,
    format_entry_contract_errors,
)
from se_contracts import limits as _limits
from se_contracts.visual_checks import analyze_png_bytes

HARNESS_REL = "tools/se_release_entry.gd"
_MARKER = "SE_GODOT_ENTRY "
_SCRIPT_ERROR_TOKENS = ("SCRIPT ERROR", "Parse Error", "Failed to load script")

HARNESS_GD = r'''extends SceneTree
## Injected by execution_plane.godot_release_entry into a temp copy only.
## Drives the real main scene through the approved release-entry cases.

var _errors: Array = []
var _results: Array = []

func _read_state(inst: Object) -> String:
	if inst.has_method("se_get_state"):
		return str(inst.call("se_get_state"))
	if "se_state" in inst:
		return str(inst.get("se_state"))
	return ""

func _has_state(inst: Object) -> bool:
	return inst.has_method("se_get_state") or ("se_state" in inst)

func _wait_frames(count: int) -> void:
	for i in range(count):
		await process_frame

func _run() -> void:
	var args := OS.get_cmdline_user_args()
	if args.is_empty():
		_errors.append("缺少 release-entry cases 文件参数")
		_finish()
		return
	var parsed = JSON.parse_string(FileAccess.get_file_as_string(str(args[0])))
	if typeof(parsed) != TYPE_ARRAY:
		_errors.append("release-entry cases 不是 JSON 数组")
		_finish()
		return
	var main_scene := str(ProjectSettings.get_setting("application/run/main_scene", ""))
	if main_scene == "":
		_errors.append("project.godot 未配置 application/run/main_scene")
		_finish()
		return
	var packed = load(main_scene)
	if packed == null or not (packed is PackedScene):
		_errors.append("无法加载主场景 %s" % main_scene)
		_finish()
		return
	for case_data in parsed:
		if typeof(case_data) != TYPE_DICTIONARY:
			continue
		var case_id := str(case_data.get("id", ""))
		var inst: Node = (packed as PackedScene).instantiate()
		root.add_child(inst)
		await _wait_frames(3)
		if not _has_state(inst):
			_errors.append("主场景根节点未暴露 se_state 属性或 se_get_state() 方法（真实入口契约 real-entry/v1：根节点脚本须有 var se_state: String = \"playing\"，终局为 won/lost）")
		if not inst.has_method("se_drive"):
			_errors.append("主场景根节点未暴露 se_drive(action) 方法（真实入口契约 real-entry/v1：根节点脚本须有 func se_drive(action: String) -> void 驱动真实玩法更新 se_state）")
		var steps = case_data.get("steps", [])
		if typeof(steps) == TYPE_ARRAY:
			for step in steps:
				if typeof(step) != TYPE_DICTIONARY:
					continue
				var step_id := str(step.get("id", ""))
				var before := _read_state(inst)
				if before != str(step.get("before", "")):
					_errors.append("步骤 %s 输入前 se_state 期望 %s，实际 %s（真实入口契约 real-entry/v1：初始状态须为 playing）" % [step_id, str(step.get("before", "")), before])
				if inst.has_method("se_drive"):
					inst.call("se_drive", str(step.get("action", "")))
				await _wait_frames(5)
				var after := _read_state(inst)
				if after != str(step.get("after", "")):
					_errors.append("步骤 %s 输入后 se_state 期望 %s，实际 %s（真实入口契约 real-entry/v1：se_drive 须驱动真实玩法使 se_state 到达终局 won/lost）" % [step_id, str(step.get("after", "")), after])
				_results.append({
					"case": case_id,
					"step": step_id,
					"outcome": step.get("outcome"),
					"observed_before": before,
					"observed_after": after,
				})
		root.remove_child(inst)
		inst.free()
		await _wait_frames(2)
	_finish()

func _finish() -> void:
	print("SE_GODOT_ENTRY " + JSON.stringify({
		"passed": _errors.is_empty(),
		"errors": _errors,
		"steps": _results,
	}))
	quit(0 if _errors.is_empty() else 1)

func _init() -> void:
	_run.call_deferred()
'''


VISUAL_CAPTURE_REL = "tools/se_visual_capture.gd"
VISUAL_CAPTURE_MARKER = "SE_GODOT_VISUAL_CAPTURE "
VISUAL_CAPTURE_TELEMETRY_FILENAME = "se_godot_visual_telemetry.json"
GODOT_TERMINAL_STATES = frozenset({
    "won", "win", "lost", "lose", "victory", "defeat",
    "game_over", "complete", "completed", "failed",
})

VISUAL_CAPTURE_GD_TEMPLATE = r'''extends SceneTree
## Injected by execution_plane.godot_release_entry into a temp copy only.
## Offscreen GL Compatibility keyframe capture (never uses --headless / Dummy).

var _errors: Array = []
var _frames: Array = []
var _out_dir: String = ""
var _frame_index: int = 0
var _max_text_chars: int = __TEXT_MAX__
var _max_nodes: int = __NODE_MAX__
var _max_texts: int = __TEXT_COUNT_MAX__
var _settle_frames: int = __SETTLE_FRAMES__
var _action_frames: int = __ACTION_FRAMES__
var _stable_ms: float = __STABLE_MS__
var _max_frames: int = __MAX_FRAMES__

func _read_state(inst: Object) -> String:
	if inst.has_method("se_get_state"):
		return str(inst.call("se_get_state"))
	if "se_state" in inst:
		return str(inst.get("se_state"))
	return ""

func _is_terminal(state: String) -> bool:
	return state.to_lower() in __TERMINAL_STATES__

func _wait_frames(count: int) -> void:
	for i in range(max(1, count)):
		await process_frame

func _collect_texts(node: Node, out: Array, counter: Array) -> void:
	if counter[0] >= _max_texts:
		return
	if node is Control and node.is_visible_in_tree():
		var text_value := ""
		if "text" in node:
			text_value = str(node.get("text"))
		if text_value.strip_edges() != "":
			var rect: Rect2 = node.get_global_rect()
			var color_hex := "#FFFFFF"
			var font_size := 16
			var c: Color = node.get_theme_color("font_color")
			color_hex = "#" + c.to_html(false).to_upper()
			font_size = int(node.get_theme_font_size("font_size"))
			out.append({
				"tag": node.get_class(),
				"selector": str(node.name),
				"text": text_value.substr(0, _max_text_chars),
				"color": color_hex,
				"fontSize": font_size,
				"rect": {
					"x": rect.position.x,
					"y": rect.position.y,
					"width": rect.size.x,
					"height": rect.size.y,
				},
				"clipped": false,
			})
			counter[0] += 1
	for child in node.get_children():
		if counter[0] >= _max_texts:
			return
		_collect_texts(child, out, counter)

func _collect_nodes(node: Node, out: Array, counter: Array) -> void:
	if counter[0] >= _max_nodes:
		return
	var visible := true
	if node is CanvasItem:
		visible = node.is_visible_in_tree()
	out.append({"name": str(node.name), "class": node.get_class(), "visible": visible})
	counter[0] += 1
	for child in node.get_children():
		if counter[0] >= _max_nodes:
			return
		_collect_nodes(child, out, counter)

func _clear_color_hex() -> String:
	var raw = ProjectSettings.get_setting(
		"rendering/environment/defaults/default_clear_color", Color("#10151c")
	)
	if raw is Color:
		return "#" + (raw as Color).to_html(false).to_upper()
	return "#10151C"

func _capture(label: String, inst: Object) -> void:
	if _frames.size() >= _max_frames:
		return
	await process_frame
	await RenderingServer.frame_post_draw
	var img: Image = root.get_texture().get_image()
	if img == null:
		_errors.append("无法读取 Viewport 截帧: " + label)
		return
	_frame_index += 1
	var filename := "%02d_%s.png" % [_frame_index, label]
	var out_path := _out_dir.path_join(filename)
	var err: int = img.save_png(out_path)
	if err != OK:
		_errors.append("保存 PNG 失败(%s): %s" % [label, str(err)])
		return
	var texts: Array = []
	var text_counter: Array = [0]
	_collect_texts(root, texts, text_counter)
	var nodes: Array = []
	var node_counter: Array = [0]
	_collect_nodes(root, nodes, node_counter)
	_frames.append({
		"state": label,
		"file": filename,
		"actual_state": _read_state(inst),
		"width": img.get_width(),
		"height": img.get_height(),
		"texts": texts,
		"nodes": nodes,
		"page_background_color": _clear_color_hex(),
	})

func _read_actions(args: Array) -> Array:
	var default_actions := ["finish"]
	if args.size() < 2:
		return default_actions
	var raw := FileAccess.get_file_as_string(str(args[1]))
	if raw.strip_edges() == "":
		return default_actions
	var parsed = JSON.parse_string(raw)
	if typeof(parsed) != TYPE_ARRAY:
		return default_actions
	var out: Array = []
	for item in parsed:
		var action := str(item).strip_edges()
		if action != "" and not out.has(action):
			out.append(action)
	return out if not out.is_empty() else default_actions

func _run() -> void:
	var args := OS.get_cmdline_user_args()
	if args.is_empty():
		_errors.append("缺少输出目录参数")
		_finish()
		return
	_out_dir = str(args[0])
	var main_scene := str(ProjectSettings.get_setting("application/run/main_scene", ""))
	if main_scene == "":
		_errors.append("project.godot 未配置 application/run/main_scene")
		_finish()
		return
	var packed = load(main_scene)
	if packed == null or not (packed is PackedScene):
		_errors.append("无法加载主场景 %s" % main_scene)
		_finish()
		return
	root.size = Vector2i(__VW__, __VH__)
	await _wait_frames(2)
	var inst: Node = (packed as PackedScene).instantiate()
	root.add_child(inst)
	await _wait_frames(_settle_frames)
	await _capture("ready", inst)
	await create_timer(maxf(0.01, _stable_ms / 1000.0)).timeout
	await _wait_frames(1)
	await _capture("playing", inst)
	var actions := _read_actions(args)
	var terminal_captured := false
	for raw_action in actions:
		var action := str(raw_action)
		if action == "":
			continue
		if inst.has_method("se_drive"):
			inst.call("se_drive", action)
		await _wait_frames(_action_frames)
		var state := _read_state(inst)
		if _is_terminal(state):
			await _capture("terminal", inst)
			terminal_captured = true
			break
	if not terminal_captured:
		await _capture("terminal", inst)
	_finish()

func _finish() -> void:
	var viewport_size := root.size
	var payload := {
		"engine": "godot4-2d",
		"viewport": {"width": viewport_size.x, "height": viewport_size.y},
		"clear_color": _clear_color_hex(),
		"frames": _frames,
		"errors": _errors,
		"passed": _errors.is_empty() and _frames.size() > 0,
	}
	if _out_dir != "":
		var telemetry_path := _out_dir.path_join("__TELEMETRY_FILE__")
		var f := FileAccess.open(telemetry_path, FileAccess.WRITE)
		if f != null:
			f.store_string(JSON.stringify(payload, "  "))
			f.close()
		else:
			_errors.append("无法写入遥测 JSON: " + telemetry_path)
	print("__MARKER__" + JSON.stringify({
		"passed": _errors.is_empty() and _frames.size() > 0,
		"frames": _frames.size(),
		"errors": _errors,
	}))
	quit(0 if (_errors.is_empty() and _frames.size() > 0) else 1)

func _init() -> void:
	_run.call_deferred()
'''


def _godot_executable(configured=None):
    candidates = []
    if configured:
        candidates.append(configured)
    for key in ("GODOT_BIN", "GODOT4_BIN", "GODOT_EXECUTABLE"):
        if os.environ.get(key):
            candidates.append(os.environ[key])
    for name in ("godot4", "godot"):
        if path := shutil.which(name):
            candidates.append(path)
    tools_dir = Path.home() / "workspace" / "tools" / "godot"
    if tools_dir.is_dir():
        candidates.extend(
            str(p) for p in sorted(tools_dir.glob("Godot_*"))
            if p.is_file() and os.access(p, os.X_OK)
        )
    for candidate in candidates:
        path = Path(str(candidate)).expanduser()
        if not path.is_file():
            if configured and str(candidate) == str(configured):
                raise RuntimeError(f"审批指定的 Godot 可执行文件不存在: {configured}")
            continue
        try:
            proc = subprocess.run(
                [str(path), "--headless", "--version"], capture_output=True,
                text=True, encoding="utf-8", errors="replace", timeout=15,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        version = (proc.stdout or proc.stderr or "").strip().splitlines()
        version = version[0].strip() if version else ""
        if version.startswith("4."):
            return str(path), version
        if configured and str(candidate) == str(configured):
            raise RuntimeError(f"审批指定的 Godot 版本不是 4.x: {version or '未知'}")
    raise RuntimeError(
        "未找到可用于真实入口验收的 Godot 4 可执行文件"
        "（设置 GODOT_BIN 或在发布契约中指定 godot_executable）。"
    )


def _run_godot(executable, args, *, timeout, env):
    try:
        return subprocess.run(
            [executable, "--headless", *args], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout, env=env,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"Godot 真实入口验收超时（{timeout}s）: {' '.join(args)}") from exc
    except OSError as exc:
        raise RuntimeError(f"Godot 真实入口验收启动失败: {exc}") from exc


def _check_script_errors(label, proc):
    output = f"{proc.stdout or ''}\n{proc.stderr or ''}"
    hits = [token for token in _SCRIPT_ERROR_TOKENS if token in output]
    if hits:
        detail = next(
            (line.strip() for line in output.splitlines()
             if any(token in line for token in hits)),
            hits[0],
        )
        raise RuntimeError(f"Godot {label} 出现脚本错误: {detail[:300]}")


def run_godot_entry(checkout, checks, *, godot_executable=None):
    """Run approved Godot entry cases; return completed steps like the HTML gate.

    ``checks`` are ``release_contract.GodotCase`` objects (duck-typed).
    Raises RuntimeError/AssertionError on any failure; never passes silently.
    """
    root = Path(checkout) / "game"
    if not (root / "project.godot").is_file():
        raise RuntimeError("总工程缺少真实 Godot 入口 game/project.godot。")
    if not checks:
        raise RuntimeError("Godot 真实入口验收缺少审批用例（godot_cases 为空）。")
    # F18：确定性预检 se_state/se_drive 契约面，缺失时不启动引擎
    # 就给出可执行错误；预检通过仍须无头实跑主场景（不降标准）。
    contract_errors = check_godot_entry_contract(checkout)
    if contract_errors:
        raise AssertionError(format_entry_contract_errors(contract_errors))
    executable, _version = _godot_executable(godot_executable)
    cases = [
        {
            "id": case.id,
            "steps": [
                {"id": step.id, "action": step.action, "before": step.before,
                 "after": step.after, "outcome": step.outcome}
                for step in case.steps
            ],
        }
        for case in checks
    ]
    with TemporaryDirectory(prefix="se-release-godot-", ignore_cleanup_errors=True) as temp:
        temp_root = Path(temp)
        project = temp_root / "game"
        shutil.copytree(
            root, project,
            ignore=shutil.ignore_patterns(".godot", "__pycache__"),
        )
        harness = project / HARNESS_REL
        harness.parent.mkdir(parents=True, exist_ok=True)
        harness.write_text(HARNESS_GD, encoding="utf-8")
        cases_file = temp_root / "cases.json"
        cases_file.write_text(json.dumps(cases, ensure_ascii=False), encoding="utf-8")
        env = dict(os.environ)
        env["XDG_DATA_HOME"] = str(temp_root / "xdg-data")
        env["XDG_CONFIG_HOME"] = str(temp_root / "xdg-config")

        imported = _run_godot(
            executable, ["--path", str(project), "--editor", "--quit"],
            timeout=180, env=env,
        )
        _check_script_errors("无头导入", imported)
        if imported.returncode != 0:
            detail = (imported.stderr or imported.stdout or "").strip()[-300:]
            raise RuntimeError(f"Godot 无头导入失败（exit={imported.returncode}）: {detail}")

        proc = _run_godot(
            executable,
            ["--no-header", "--path", str(project),
             "--script", f"res://{HARNESS_REL}", "--", str(cases_file)],
            timeout=120, env=env,
        )
        _check_script_errors("主场景运行", proc)
        payload = None
        for line in (proc.stdout or "").splitlines():
            if line.startswith(_MARKER):
                try:
                    payload = json.loads(line[len(_MARKER):])
                except ValueError:
                    payload = None
        if payload is None:
            detail = (proc.stderr or proc.stdout or "").strip()[-300:]
            raise RuntimeError(
                f"Godot 真实入口未返回验收结果（exit={proc.returncode}）: {detail}"
            )
        if proc.returncode != 0 or not payload.get("passed"):
            errors = payload.get("errors") or ["Godot 真实入口断言失败"]
            raise AssertionError("；".join(str(e) for e in errors))
        # Re-verify against the approved contract; do not trust the harness.
        observed = payload.get("steps") or []
        expected = [
            (case["id"], step) for case in cases for step in case["steps"]
        ]
        if len(observed) != len(expected):
            raise AssertionError("Godot 真实入口返回的步骤数与审批用例不符。")
        completed = []
        for (case_id, step), got in zip(expected, observed):
            if (
                got.get("case") != case_id or got.get("step") != step["id"]
                or got.get("observed_before") != step["before"]
                or got.get("observed_after") != step["after"]
                or got.get("outcome") != step["outcome"]
            ):
                raise AssertionError(
                    f"Godot 真实入口步骤 {case_id}/{step['id']} 观测状态与审批契约不符。"
                )
            completed.append(
                {"case": case_id, "step": step["id"], "outcome": step["outcome"]}
            )
        return completed


# ---------------------------------------------------------------------------
# Item 46 Phase 3A: offscreen GL Compatibility Godot 4 keyframe capture
# ---------------------------------------------------------------------------


def _visual_capture_gd_text() -> str:
    """Render the capture driver GDScript with all limits injected from limits.py."""
    terminal = "[" + ", ".join(f'"{s}"' for s in sorted(GODOT_TERMINAL_STATES)) + "]"
    replacements = {
        "__TEXT_MAX__": str(int(_limits.GODOT_VISUAL_CAPTURE_TEXT_CHARS)),
        "__NODE_MAX__": str(int(_limits.GODOT_VISUAL_CAPTURE_MAX_NODES)),
        "__TEXT_COUNT_MAX__": str(int(_limits.GODOT_VISUAL_CAPTURE_MAX_TEXTS)),
        "__SETTLE_FRAMES__": str(int(_limits.GODOT_VISUAL_CAPTURE_SETTLE_FRAMES)),
        "__ACTION_FRAMES__": str(int(_limits.GODOT_VISUAL_CAPTURE_ACTION_SETTLE_FRAMES)),
        "__STABLE_MS__": str(int(_limits.GODOT_VISUAL_CAPTURE_STABLE_MS)),
        "__MAX_FRAMES__": str(int(_limits.GODOT_VISUAL_CAPTURE_MAX_FRAMES)),
        "__TERMINAL_STATES__": terminal,
        "__VW__": str(int(_limits.VISUAL_CAPTURE_VIEWPORT_WIDTH)),
        "__VH__": str(int(_limits.VISUAL_CAPTURE_VIEWPORT_HEIGHT)),
        "__TELEMETRY_FILE__": VISUAL_CAPTURE_TELEMETRY_FILENAME,
        "__MARKER__": VISUAL_CAPTURE_MARKER,
    }
    text = VISUAL_CAPTURE_GD_TEMPLATE
    for key, value in replacements.items():
        text = text.replace(key, value)
    return text


def _scan_top_level_godot_dir(base: Path) -> List[str]:
    found: List[str] = []
    try:
        if not base.is_dir():
            return found
        with os.scandir(base) as entries:
            for entry in entries:
                name = entry.name.lower()
                if not name.startswith(("godot_v4", "godot4")):
                    continue
                if entry.is_dir():
                    try:
                        with os.scandir(entry.path) as inner:
                            exes = [
                                item.path for item in inner
                                if item.is_file() and item.name.lower().endswith(".exe")
                            ]
                    except OSError:
                        continue
                    console = [p for p in exes if "console" in Path(p).name.lower()]
                    found.extend(console or exes)
                elif entry.is_file() and name.endswith(".exe"):
                    found.append(entry.path)
    except OSError:
        pass
    return found


def _windows_godot_capture_candidates() -> List[str]:
    if os.name != "nt":
        return []
    out: List[str] = []
    for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ":
        out.extend(_scan_top_level_godot_dir(Path(f"{letter}:/")))
    for env_key in ("ProgramFiles", "ProgramFiles(x86)"):
        base = os.environ.get(env_key)
        if base:
            out.extend(_scan_top_level_godot_dir(Path(base)))
    return out


def _godot_executable_version(path: str) -> str:
    """Read Godot version WITHOUT passing --headless (capture must avoid Dummy)."""
    try:
        proc = subprocess.run(
            [str(path), "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    lines = (proc.stdout or proc.stderr or "").strip().splitlines()
    return lines[0].strip() if lines else ""


def _find_godot_capture_executable(configured=None) -> Tuple[Optional[str], str]:
    """Resolve a Godot 4 executable for offscreen capture; honest skip reason otherwise."""
    if configured:
        path = Path(str(configured)).expanduser()
        if not path.is_file():
            return None, "configured_godot_not_found"
        version = _godot_executable_version(str(path))
        if version.startswith("4."):
            return str(path), version
        return None, "configured_godot_not_godot4"
    candidates: List[str] = []
    for key in ("GODOT_BIN", "GODOT4_BIN", "GODOT_EXECUTABLE"):
        value = os.environ.get(key)
        if value:
            candidates.append(value)
    for name in ("godot4", "godot"):
        path = shutil.which(name)
        if path:
            candidates.append(path)
    tools_dir = Path.home() / "workspace" / "tools" / "godot"
    if tools_dir.is_dir():
        try:
            candidates.extend(
                str(p) for p in sorted(tools_dir.glob("Godot_*"))
                if p.is_file()
            )
        except OSError:
            pass
    candidates.extend(_windows_godot_capture_candidates())
    seen = set()
    for candidate in candidates:
        text = str(candidate or "").strip()
        if not text or text in seen:
            continue
        seen.add(text)
        path = Path(text).expanduser()
        if not path.is_file():
            continue
        version = _godot_executable_version(str(path))
        if version.startswith("4."):
            return str(path), version
    return None, "godot_not_installed"


def build_godot_visual_capture_command(
    executable: str,
    project_dir: Any,
    output_dir: Any,
    *,
    platform_name: Optional[str] = None,
    has_display: bool = True,
    has_xvfb: bool = False,
    actions_file: Any = None,
) -> List[str]:
    """Build the GL Compatibility capture command. Never emits ``--headless``."""
    plat = str(platform_name or sys.platform).lower()
    prefix: List[str] = []
    if not plat.startswith("win") and not has_display:
        if not has_xvfb:
            return []
        prefix = ["xvfb-run", "-a"]
    width = int(_limits.VISUAL_CAPTURE_VIEWPORT_WIDTH)
    height = int(_limits.VISUAL_CAPTURE_VIEWPORT_HEIGHT)
    cmd = [
        *prefix,
        str(executable),
        "--rendering-method", "gl_compatibility",
        "--windowed",
        "--position", "-32000,-32000",
        "--resolution", f"{width}x{height}",
        "--no-header",
        "--path", str(project_dir),
        "--script", f"res://{VISUAL_CAPTURE_REL}",
        "--",
        str(output_dir),
    ]
    if actions_file is not None:
        cmd.append(str(actions_file))
    return cmd


def _extract_godot_capture_actions(contract: Any) -> List[str]:
    cases: Any = None
    if isinstance(contract, dict):
        cases = contract.get("godot_cases")
    elif contract is not None:
        cases = getattr(contract, "godot_cases", None)
    actions: List[str] = []
    if isinstance(cases, list) and cases:
        first = cases[0]
        steps = first.get("steps") if isinstance(first, dict) else getattr(first, "steps", None)
        if isinstance(steps, list):
            for step in steps:
                action = (
                    step.get("action") if isinstance(step, dict) else getattr(step, "action", None)
                )
                text = str(action or "").strip()
                if text and text not in actions:
                    actions.append(text)
    if not actions:
        actions = ["finish"]
    return actions[: int(_limits.GODOT_VISUAL_CAPTURE_MAX_ACTIONS)]


def _resolve_godot_project_root(workspace: Any) -> Optional[Path]:
    base = Path(workspace)
    if (base / "game" / "project.godot").is_file():
        return base / "game"
    if (base / "project.godot").is_file():
        return base
    return None


def _godot_capture_skip_bundle(
    skip_reason: str,
    *,
    warnings: Optional[List[str]] = None,
    elapsed_ms: float = 0.0,
) -> VisualCaptureBundle:
    return VisualCaptureBundle(
        engine="godot4-2d",
        captured=False,
        skip_reason=str(skip_reason),
        frames=[],
        viewport={
            "width": int(_limits.VISUAL_CAPTURE_VIEWPORT_WIDTH),
            "height": int(_limits.VISUAL_CAPTURE_VIEWPORT_HEIGHT),
        },
        elapsed_ms=round(float(elapsed_ms), 2),
        warnings=list(warnings or []),
    )


def capture_godot_visual_frames(
    workspace: Any,
    *,
    contract: Any = None,
    visual_style_contract: Any = None,
    output_dir: Any = None,
    timeout_sec: Optional[float] = None,
    godot_executable: Optional[str] = None,
) -> VisualCaptureBundle:
    """Capture real Godot 4 keyframes via offscreen GL Compatibility rendering.

    Never uses ``--headless`` (Dummy renderer yields black frames). Any missing engine,
    display context, timeout, missing PNG, or all-black/zero-byte PNG returns an honest
    ``captured=False`` bundle instead of fabricating a green result.
    """
    started = time.monotonic()
    warnings: List[str] = []
    try:
        project_root = _resolve_godot_project_root(workspace)
        if project_root is None:
            return _godot_capture_skip_bundle(
                "missing_project", warnings=["game/project.godot 不存在"],
                elapsed_ms=(time.monotonic() - started) * 1000.0,
            )
        executable, exe_note = _find_godot_capture_executable(godot_executable)
        if not executable:
            return _godot_capture_skip_bundle(
                exe_note or "godot_not_installed",
                warnings=["未找到 Godot 4 可执行文件，无法离屏截帧"],
                elapsed_ms=(time.monotonic() - started) * 1000.0,
            )
        out_path = (
            Path(output_dir)
            if output_dir is not None
            else Path(mkdtemp(prefix="se-godot-visual-"))
        )
        out_path.mkdir(parents=True, exist_ok=True)
        telemetry_path = out_path / VISUAL_CAPTURE_TELEMETRY_FILENAME
        try:
            if telemetry_path.is_file():
                telemetry_path.unlink()
        except OSError:
            pass
        timeout_value = (
            float(_limits.GODOT_VISUAL_CAPTURE_TIMEOUT_SEC)
            if timeout_sec is None
            else float(timeout_sec)
        )
        timeout_value = max(1.0, timeout_value)
        with TemporaryDirectory(
            prefix="se-godot-visual-capture-", ignore_cleanup_errors=True
        ) as temp:
            temp_root = Path(temp)
            project_copy = temp_root / "game"
            shutil.copytree(
                project_root,
                project_copy,
                ignore=shutil.ignore_patterns(".godot", "__pycache__"),
            )
            driver = project_copy / VISUAL_CAPTURE_REL
            driver.parent.mkdir(parents=True, exist_ok=True)
            driver.write_text(_visual_capture_gd_text(), encoding="utf-8")
            actions = _extract_godot_capture_actions(contract)
            actions_file = temp_root / "capture_actions.json"
            actions_file.write_text(
                json.dumps(actions, ensure_ascii=False), encoding="utf-8"
            )
            plat = sys.platform
            has_display = True if plat.lower().startswith("win") else bool(
                os.environ.get("DISPLAY")
            )
            has_xvfb = bool(shutil.which("xvfb-run")) if not plat.lower().startswith("win") else False
            cmd = build_godot_visual_capture_command(
                executable,
                project_copy,
                out_path.resolve(),
                platform_name=plat,
                has_display=has_display,
                has_xvfb=has_xvfb,
                actions_file=actions_file,
            )
            if not cmd:
                return _godot_capture_skip_bundle(
                    "no_gpu_or_display",
                    warnings=["当前环境无图形显示与 xvfb-run，无法离屏 GL 渲染"],
                    elapsed_ms=(time.monotonic() - started) * 1000.0,
                )
            env = dict(os.environ)
            env["XDG_DATA_HOME"] = str(temp_root / "xdg-data")
            env["XDG_CONFIG_HOME"] = str(temp_root / "xdg-config")
            env.setdefault("GODOT_SILENCE_ROOT_WARNING", "1")
            try:
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout_value,
                    env=env,
                )
            except subprocess.TimeoutExpired:
                return _godot_capture_skip_bundle(
                    "capture_timeout",
                    warnings=[f"Godot 离屏截帧超时（{timeout_value}s）"],
                    elapsed_ms=(time.monotonic() - started) * 1000.0,
                )
            except OSError as exc:
                return _godot_capture_skip_bundle(
                    "capture_launch_failed",
                    warnings=[f"Godot 离屏截帧启动失败: {exc}"],
                    elapsed_ms=(time.monotonic() - started) * 1000.0,
                )
            combined = f"{proc.stdout or ''}\n{proc.stderr or ''}"
            script_errors = [tok for tok in _SCRIPT_ERROR_TOKENS if tok in combined]
            if script_errors:
                warnings.append(
                    _limits.clip_head_tail(
                        "Godot 截帧脚本错误: " + "; ".join(script_errors),
                        int(_limits.GODOT_VISUAL_CAPTURE_LOG_CHARS),
                    )
                )
            if not telemetry_path.is_file():
                tail = _limits.clip_head_tail(
                    (proc.stderr or proc.stdout or "").strip(),
                    int(_limits.GODOT_VISUAL_CAPTURE_LOG_CHARS),
                )
                return _godot_capture_skip_bundle(
                    f"telemetry_missing_exit_{proc.returncode}",
                    warnings=[*warnings, tail] if tail else warnings,
                    elapsed_ms=(time.monotonic() - started) * 1000.0,
                )
            telemetry = json.loads(telemetry_path.read_text(encoding="utf-8"))
            if not isinstance(telemetry, dict):
                return _godot_capture_skip_bundle(
                    "telemetry_invalid",
                    warnings=warnings,
                    elapsed_ms=(time.monotonic() - started) * 1000.0,
                )
            tele_errors = [
                _limits.clip_head_tail(str(e), int(_limits.GODOT_VISUAL_CAPTURE_TEXT_CHARS))
                for e in (telemetry.get("errors") or [])
            ]
            if proc.returncode != 0 or not telemetry.get("passed") or tele_errors:
                return _godot_capture_skip_bundle(
                    f"capture_failed_exit_{proc.returncode}",
                    warnings=[*warnings, *tele_errors],
                    elapsed_ms=(time.monotonic() - started) * 1000.0,
                )
            raw_frames = telemetry.get("frames")
            if not isinstance(raw_frames, list) or not raw_frames:
                return _godot_capture_skip_bundle(
                    "no_frames",
                    warnings=[*warnings, "Godot 截帧遥测未包含任何关键帧"],
                    elapsed_ms=(time.monotonic() - started) * 1000.0,
                )
            max_frames = int(_limits.GODOT_VISUAL_CAPTURE_MAX_FRAMES)
            min_png_bytes = int(_limits.GODOT_VISUAL_CAPTURE_MIN_PNG_BYTES)
            out_root = out_path.resolve()
            records: List[VisualFrameRecord] = []
            viewport_meta = telemetry.get("viewport") if isinstance(telemetry.get("viewport"), dict) else {}
            viewport_w = int(viewport_meta.get("width") or 0)
            viewport_h = int(viewport_meta.get("height") or 0)
            for item in raw_frames[:max_frames]:
                if not isinstance(item, dict):
                    continue
                state = str(item.get("state") or "frame").strip() or "frame"
                file_name = str(item.get("file") or "").strip()
                if not file_name:
                    return _godot_capture_skip_bundle(
                        f"frame_file_missing:{state}",
                        warnings=warnings,
                        elapsed_ms=(time.monotonic() - started) * 1000.0,
                    )
                candidate = Path(file_name)
                if not candidate.is_absolute():
                    candidate = out_path / candidate
                try:
                    resolved = candidate.resolve()
                    resolved.relative_to(out_root)
                except (OSError, ValueError):
                    return _godot_capture_skip_bundle(
                        f"frame_path_invalid:{state}",
                        warnings=warnings,
                        elapsed_ms=(time.monotonic() - started) * 1000.0,
                    )
                if not resolved.is_file():
                    return _godot_capture_skip_bundle(
                        f"frame_missing:{state}",
                        warnings=warnings,
                        elapsed_ms=(time.monotonic() - started) * 1000.0,
                    )
                png_bytes = resolved.read_bytes()
                # Decode first: a legitimate synthetic PNG (e.g. a 16x16 all-black
                # probe) can be smaller than ``min_png_bytes`` yet still be a valid
                # image that must fail for being black rather than "empty". Only
                # undecodable tiny/zero-byte files report ``frame_too_small_or_empty``.
                try:
                    stats = analyze_png_bytes(png_bytes)
                except Exception as exc:
                    if len(png_bytes) < min_png_bytes:
                        return _godot_capture_skip_bundle(
                            f"frame_too_small_or_empty:{state}",
                            warnings=warnings,
                            elapsed_ms=(time.monotonic() - started) * 1000.0,
                        )
                    return _godot_capture_skip_bundle(
                        f"frame_png_invalid:{state}",
                        warnings=[*warnings, f"PNG 解码失败: {type(exc).__name__}: {exc}"],
                        elapsed_ms=(time.monotonic() - started) * 1000.0,
                    )
                dominant = str(stats.get("dominant_color") or "").upper()
                mean_lum = float(stats.get("mean_luminance") or 0.0)
                non_bg = float(stats.get("non_bg_ratio") or 0.0)
                if (dominant == "#000000" and non_bg <= 0.0) or mean_lum <= 0.0:
                    return _godot_capture_skip_bundle(
                        f"blank_or_black_frame:{state}",
                        warnings=[*warnings, "检测到全黑/纯黑零内容关键帧"],
                        elapsed_ms=(time.monotonic() - started) * 1000.0,
                    )
                width = int(stats.get("image_width") or item.get("width") or 0)
                height = int(stats.get("image_height") or item.get("height") or 0)
                if viewport_w <= 0 or viewport_h <= 0:
                    viewport_w, viewport_h = width, height
                texts_raw = item.get("texts") if isinstance(item.get("texts"), list) else []
                texts: List[Dict[str, Any]] = []
                controls: List[Dict[str, Any]] = []
                for t in texts_raw[: int(_limits.GODOT_VISUAL_CAPTURE_MAX_TEXTS)]:
                    if not isinstance(t, dict):
                        continue
                    entry = dict(t)
                    texts.append(entry)
                    if str(entry.get("tag") or "").lower() == "button":
                        controls.append({
                            "tag": entry.get("tag"),
                            "selector": entry.get("selector"),
                            "label": entry.get("text"),
                            "rect": entry.get("rect"),
                            "visible": True,
                        })
                nodes_raw = item.get("nodes") if isinstance(item.get("nodes"), list) else []
                page_bg = str(
                    item.get("page_background_color")
                    or telemetry.get("clear_color")
                    or "#10151C"
                )
                if not page_bg.startswith("#"):
                    page_bg = "#10151C"
                dom = {
                    "viewport": {"width": viewport_w, "height": viewport_h},
                    "pageBackgroundColor": page_bg,
                    "stageRect": {
                        "x": 0, "y": 0, "width": width, "height": height,
                    },
                    "game_state": str(item.get("actual_state") or ""),
                    "engine": "godot4-2d",
                    "texts": texts,
                    "controls": controls,
                    "background_regions": [],
                    "nodes": nodes_raw[: int(_limits.GODOT_VISUAL_CAPTURE_MAX_NODES)],
                }
                sha256 = hashlib.sha256(png_bytes).hexdigest()
                records.append(
                    VisualFrameRecord(
                        state=state,
                        path=str(resolved),
                        width=width,
                        height=height,
                        sha256=sha256,
                        dom_telemetry=dom,
                        drawn_assets=[],
                        canvas_stats=stats,
                    )
                )
            if not records:
                return _godot_capture_skip_bundle(
                    "no_frames",
                    warnings=warnings,
                    elapsed_ms=(time.monotonic() - started) * 1000.0,
                )
            return VisualCaptureBundle(
                engine="godot4-2d",
                captured=True,
                skip_reason="",
                frames=records,
                viewport={
                    "width": viewport_w or int(_limits.VISUAL_CAPTURE_VIEWPORT_WIDTH),
                    "height": viewport_h or int(_limits.VISUAL_CAPTURE_VIEWPORT_HEIGHT),
                },
                elapsed_ms=round((time.monotonic() - started) * 1000.0, 2),
                warnings=warnings,
            )
    except Exception as exc:
        return _godot_capture_skip_bundle(
            f"capture_error:{type(exc).__name__}",
            warnings=[*warnings, _limits.clip_head_tail(
                f"{type(exc).__name__}: {exc}",
                int(_limits.GODOT_VISUAL_CAPTURE_LOG_CHARS),
            )],
            elapsed_ms=(time.monotonic() - started) * 1000.0,
        )
