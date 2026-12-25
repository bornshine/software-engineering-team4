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

import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

from se_contracts.entry_contract import (
    check_godot_entry_contract,
    format_entry_contract_errors,
)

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
